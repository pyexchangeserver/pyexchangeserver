"""``/admin/domains``: the Domains panel.

The list, adding a domain (its row and DKIM key, live with no restart), removing one, the domain
page with its live DNS matrix, the zone export and the staged DKIM key change.

**The checker only ever sees a stored domain.** Every DNS route takes the id of a ``mail_domain``
row; the name, the mail host, the addresses and the resolvers are built from the row, the
wizard's answers and the config (:func:`.domains_model.build_spec`), never from the request.
Polling is rate limited per session so one open tab, or a hostile script, cannot turn the page
into a stream of DNS queries.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from aiohttp import web
from htpy import Node, p

from ....adminops import dkim, mailtest
from ....adminops import dnscheck as dc
from ...core.components.dnsmatrix import dns_matrix
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from . import domains_dmarc_views as dmarc_views
from . import domains_model, domains_views
from .domains_dmarc import DmarcReports, days_of
from .domains_mail import MailTests
from .gate import AdminState, admin_state, harden, polled, sensitive
from .pages import admin_fragment, admin_page
from .ui import notice_for
from .users import actor_of, text

log = logging.getLogger(__name__)

STYLES = ("css/dnsmatrix.css",)
SCRIPTS = ("js/copy.js",)

#: DNS polls one session may make in a window (a tab polls about 12 a minute).
POLL_LIMIT = 40
POLL_WINDOW = 60.0
MAX_TRACKED_SESSIONS = 2048


def default_checker() -> dc.DnsChecker:
    """The process's one checker (it holds the 15 s cache and the concurrency bound)."""
    return dc.DnsChecker(dc.DnsPythonResolver())


def domain_id_of(request: web.Request) -> int:
    raw = request.match_info.get("domain_id", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise web.HTTPNotFound
    return int(raw)


class DomainsPanel:
    def __init__(
        self,
        context: AppContext,
        *,
        checker: dc.DnsChecker | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.dbwork = context.dbwork
        self.config = context.config
        self.context = context
        self.key = "admin-domains"
        self.mail = MailTests(self)
        self.dmarc = DmarcReports(self)
        self.checker = checker or default_checker()
        self.resolver = domains_model.resolve_host
        self.clock = clock or time.monotonic
        self._polls: dict[str, deque[float]] = {}

    # -- limits ----------------------------------------------------------------------------

    def allow_poll(self, session_key: str, limit: int | None = None) -> bool:
        """One more DNS poll for this session? (a sliding window, kept in memory)"""
        now = self.clock()
        if len(self._polls) > MAX_TRACKED_SESSIONS:
            self._polls = {k: v for k, v in self._polls.items() if v and now - v[-1] < POLL_WINDOW}
        hits = self._polls.setdefault(session_key, deque())
        while hits and now - hits[0] >= POLL_WINDOW:
            hits.popleft()
        if len(hits) >= (limit if limit is not None else POLL_LIMIT):
            return False
        hits.append(now)
        return True

    def too_many(self) -> web.Response:
        return web.Response(
            status=429, text="Too many checks. Wait a moment.", headers={"Retry-After": "30"}
        )

    # -- reading ---------------------------------------------------------------------------

    async def inputs(self, request: web.Request) -> domains_model.Inputs:
        found = await self.dbwork.read(
            domains_model.load_inputs, domain_id_of(request), self.config, key=self.key
        )
        if found is None:
            raise web.HTTPNotFound
        return found

    async def _spec(
        self, inputs: domains_model.Inputs, *, staged: bool = False
    ) -> dc.DomainSpec | None:
        build = partial(domains_model.build_spec, staged=staged, resolver=self.resolver)
        return await self.dbwork.compute(build, inputs, key=self.key)

    # -- the list --------------------------------------------------------------------------

    async def _list_page(
        self,
        request: web.Request,
        *,
        notice: str | None = None,
        error: str | None = None,
        typed: str = "",
        status: int = 200,
    ) -> web.StreamResponse:
        state = admin_state(request)
        rows = await self.dbwork.read(domains_model.list_domains, key=self.key)
        prefs = request_prefs(request)
        content = domains_views.list_content(
            rows=rows,
            csrf_token=state.info.csrf_token,
            zone=prefs.zone,
            clock=prefs.clock,
            notice=notice,
            error=error,
            typed=typed,
        )
        return admin_page(request, "domains", content, status=status)

    async def get_list(self, request: web.Request) -> web.StreamResponse:
        return await self._list_page(request, notice=notice_for(request.query.get("notice", "")))

    async def post_add(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        typed = text(form, "name", 400)
        outcome = await self.dbwork.write(
            lambda s: domains_model.add_domain(s, typed, actor=actor_of(state), config=self.config),
            key=self.key,
        )
        if not outcome.ok:
            return await self._list_page(request, error=outcome.message, typed=typed, status=422)
        await self._reload_signers()
        return redirect(
            request, f"{domains_views.domain_path(outcome.domain_id)}?notice=domain-added"
        )

    async def _reload_signers(self) -> None:
        try:
            await self.dbwork.compute(dkim.reload_active, key=self.key)
        except Exception:  # noqa: BLE001 - the commit stands; the next start loads the rows
            log.exception("the DKIM signers could not be reloaded after a change")

    # -- one domain ------------------------------------------------------------------------

    async def detail_page(
        self,
        request: web.Request,
        *,
        notice: str | None = None,
        error: str | None = None,
        remove_error: str | None = None,
        dkim_error: str | None = None,
        typed_selector: str = "",
        status: int = 200,
        mail_errors: dict[str, str] | None = None,
        typed_to: str = "",
        preflight: mailtest.Preflight | None = None,
        dmarc_error: str | None = None,
    ) -> web.StreamResponse:
        state = admin_state(request)
        inputs = await self.inputs(request)
        content = domains_views.detail_content(
            inputs=inputs,
            csrf_token=state.info.csrf_token,
            notice=notice,
            error=error,
            remove_error=remove_error,
            dkim_error=dkim_error,
            typed_selector=typed_selector,
            suggested_selector=domains_views.suggested_selector(datetime.now(UTC), inputs.selector),
            sections=await self._sections(
                request,
                state,
                inputs,
                mail_errors=mail_errors,
                typed_to=typed_to,
                preflight=preflight,
                dmarc_error=dmarc_error,
            ),
        )
        return admin_page(
            request,
            "domains",
            content,
            title=inputs.name,
            status=status,
            styles=STYLES,
            scripts=SCRIPTS,
        )

    async def _sections(
        self,
        request: web.Request,
        state: AdminState,
        inputs: domains_model.Inputs,
        *,
        mail_errors: dict[str, str] | None = None,
        typed_to: str = "",
        preflight: mailtest.Preflight | None = None,
        dmarc_error: str | None = None,
    ) -> list[Node]:
        """The cards between the DKIM card and the removal form (the mail tests, the reports)."""
        return [
            await self.mail.cards(
                request,
                state,
                inputs,
                errors=mail_errors,
                typed_to=typed_to,
                preflight=preflight,
            ),
            dmarc_views.no_mailbox_card(
                inputs=inputs, csrf_token=state.info.csrf_token, error=dmarc_error
            )
            if dmarc_error
            else dmarc_views.placeholder(inputs, days_of(request.query.get("days", ""))),
        ]

    async def get_detail(self, request: web.Request) -> web.StreamResponse:
        return await self.detail_page(request, notice=notice_for(request.query.get("notice", "")))

    async def get_matrix(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.allow_poll(state.info.id_hash):
            return self.too_many()
        inputs = await self.inputs(request)
        spec = await self._spec(inputs)
        if spec is None:
            return admin_fragment(p("#dns-matrix.admin-hint")["This domain has no usable key yet."])
        try:
            report = await self.checker.check(spec)
        except Exception:  # noqa: BLE001 - a check that blew up must not break the page
            log.exception("the DNS check of %s failed", inputs.name)
            return admin_fragment(
                p(
                    "#dns-matrix.admin-hint",
                    hx_get=domains_views.domain_path(inputs.id, "/matrix"),
                    hx_trigger=f"every {domains_views.POLL_SECONDS * 2}s",
                    hx_swap="outerHTML",
                )["The check could not run just now. Trying again shortly."]
            )
        required = [r for r in report.records if r.expected.required]
        right = sum(1 for r in required if r.verdict == dc.OK)
        mx_ok = any(r.expected.rtype == "MX" and r.verdict == dc.OK for r in report.records)
        if inputs.stored_checks != (right, len(required)) or inputs.stored_mx != mx_ok:
            await self.dbwork.write(
                domains_model.save_checks,
                inputs.id,
                right,
                len(required),
                mx_ok=mx_ok,
                key=self.key,
            )
        return admin_fragment(
            dns_matrix(
                report,
                poll_url=domains_views.domain_path(inputs.id, "/matrix"),
                zone_url=domains_views.domain_path(inputs.id, "/zone"),
                poll_seconds=domains_views.POLL_SECONDS,
            )
        )

    async def get_zone(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        inputs = await self.inputs(request)
        spec = await self._spec(inputs)
        if spec is None:
            raise web.HTTPNotFound
        body = dc.bind_zone(dc.expected_records(spec), spec.name)
        response = web.Response(
            text=body,
            content_type="text/plain",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{inputs.name}.zone.txt"'},
        )
        harden(response)
        return response

    # -- remove ----------------------------------------------------------------------------

    async def post_remove(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        domain_id = domain_id_of(request)
        form = await request.post()
        typed = text(form, "confirm_name", 400)
        outcome = await self.dbwork.write(
            lambda s: domains_model.remove_domain(
                s, domain_id, typed, actor=actor_of(state), config=self.config
            ),
            key=self.key,
        )
        if not outcome.ok:
            return await self.detail_page(request, remove_error=outcome.message, status=422)
        await self._reload_signers()
        return redirect(request, f"{domains_views.DOMAINS_PATH}?notice=domain-removed")

    # -- DKIM ------------------------------------------------------------------------------

    async def post_key_make(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        domain_id = domain_id_of(request)
        await request.post()
        outcome = await self.dbwork.write(
            lambda s: domains_model.make_key(
                s, domain_id, actor=actor_of(state), config=self.config
            ),
            key=self.key,
        )
        if not outcome.ok:
            return await self.detail_page(request, dkim_error=outcome.message, status=422)
        await self._reload_signers()
        return redirect(request, f"{domains_views.domain_path(domain_id)}?notice=dkim-made")

    async def post_stage(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        domain_id = domain_id_of(request)
        form = await request.post()
        typed = text(form, "selector", 100)
        outcome = await self.dbwork.write(
            lambda s: domains_model.stage_rotation(
                s, domain_id, typed, actor=actor_of(state), config=self.config
            ),
            key=self.key,
        )
        if not outcome.ok:
            return await self.detail_page(
                request, dkim_error=outcome.message, typed_selector=typed, status=422
            )
        return redirect(request, f"{domains_views.domain_path(domain_id)}?notice=dkim-staged")

    async def post_cancel(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        domain_id = domain_id_of(request)
        await request.post()
        outcome = await self.dbwork.write(
            lambda s: domains_model.cancel_rotation(
                s, domain_id, actor=actor_of(state), config=self.config
            ),
            key=self.key,
        )
        if not outcome.ok:
            return await self.detail_page(request, dkim_error=outcome.message, status=422)
        return redirect(request, f"{domains_views.domain_path(domain_id)}?notice=dkim-cancelled")

    async def _staged_result(
        self, inputs: domains_model.Inputs, *, force: bool
    ) -> dc.RecordResult | None:
        """The DKIM record of the staged key as the resolvers show it now."""
        spec = await self._spec(inputs, staged=True)
        if spec is None:
            return None
        report = await self.checker.check(spec, force=force)
        return next((r for r in report.records if r.expected.key == "dkim"), None)

    async def get_rotation(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.allow_poll(state.info.id_hash):
            return self.too_many()
        inputs = await self.inputs(request)
        if not inputs.next_selector:
            return admin_fragment(
                p("#dkim-rotation.admin-hint")["No key change is in progress for this domain."]
            )
        try:
            result = await self._staged_result(inputs, force=False)
        except Exception:  # noqa: BLE001
            log.exception("the check of the new key of %s failed", inputs.name)
            result = None
        return admin_fragment(
            domains_views.rotation_fragment(
                inputs=inputs, csrf_token=state.info.csrf_token, result=result
            )
        )

    async def post_switch(self, request: web.Request) -> web.StreamResponse:
        """Switch signing. The checks run again HERE: a page that says "ready" is not trusted."""
        state = admin_state(request)
        inputs = await self.inputs(request)
        await request.post()
        if not inputs.next_selector:
            return await self.detail_page(
                request, dkim_error="No key change is in progress.", status=422
            )
        try:
            result = await self._staged_result(inputs, force=True)
        except Exception:  # noqa: BLE001
            log.exception("the check of the new key of %s failed", inputs.name)
            result = None
        if not domains_views.rotation_ready(result):
            return await self.detail_page(
                request,
                dkim_error=(
                    "The new key does not show everywhere yet, so signing was not switched. "
                    "Publish its record, wait until every check is green, then try again."
                ),
                status=422,
            )
        outcome = await self.dbwork.write(
            lambda s: domains_model.switch_rotation(s, inputs.id, actor=actor_of(state)),
            key=self.key,
        )
        if not outcome.ok:
            return await self.detail_page(request, dkim_error=outcome.message, status=422)
        await self._reload_signers()
        return redirect(request, f"{domains_views.domain_path(inputs.id)}?notice=dkim-switched")

    # -- routes ----------------------------------------------------------------------------

    def routes(self) -> list[web.RouteDef]:
        base = domains_views.DOMAINS_PATH
        one = f"{base}/{{domain_id}}"
        return [
            web.post(base, sensitive(self.post_add)),
            web.get(one, self.get_detail),
            web.get(f"{one}/matrix", polled(self.get_matrix)),
            web.get(f"{one}/zone", self.get_zone),
            web.get(f"{one}/rotation", polled(self.get_rotation)),
            web.post(f"{one}/remove", sensitive(self.post_remove)),
            web.post(f"{one}/dkim/make", sensitive(self.post_key_make)),
            web.post(f"{one}/dkim/stage", sensitive(self.post_stage)),
            web.post(f"{one}/dkim/cancel", sensitive(self.post_cancel)),
            web.post(f"{one}/dkim/switch", sensitive(self.post_switch)),
            *self.mail.routes(),
            *self.dmarc.routes(),
        ]
