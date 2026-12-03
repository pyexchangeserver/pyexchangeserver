"""The mail tests of the domain page: the inbound probe, the outbound test and
the port-25 preflight. The panel (:mod:`.domains`) owns the page; this module owns these three
cards and their routes. Nothing here takes an address, a host or a server from the request except
the one address the admin types for the outbound test, which :mod:`adminops.mailtest` validates.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from aiohttp import web
from htpy import Node
from sqlalchemy.orm import Session

from ....adminops import mailtest, probes
from ...core.render import redirect
from ...core.sessions import request_prefs
from . import domains_mail_views as views
from . import domains_views
from .domains_model import Inputs
from .gate import AdminState, admin_state, polled, sensitive
from .pages import admin_fragment
from .users import actor_of, text

if TYPE_CHECKING:
    from .domains import DomainsPanel

log = logging.getLogger(__name__)

#: Preflights one session may start a minute.
PREFLIGHT_LIMIT = 6


def tested_id(request: web.Request) -> int | None:
    raw = request.query.get("test", "")
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 12 else None


class MailTests:
    def __init__(self, panel: DomainsPanel) -> None:
        self.panel = panel
        self.dbwork = panel.dbwork
        #: The network step of the preflight (replaced by a test).
        self.preflight: Callable[[], Awaitable[mailtest.Preflight]] = mailtest.preflight_outbound25

    # -- the cards on the page --------------------------------------------------------------

    async def cards(
        self,
        request: web.Request,
        state: AdminState,
        inputs: Inputs,
        *,
        errors: dict[str, str] | None = None,
        typed_to: str = "",
        preflight: mailtest.Preflight | None = None,
    ) -> Node:
        errors = errors or {}
        prefs = request_prefs(request)
        probe = await self.dbwork.read(probes.current_probe, inputs.name, key=self.panel.key)
        wanted = tested_id(request)
        followed = (
            await self.dbwork.read(
                mailtest.delivery_status, wanted, inputs.name, key=self.panel.key
            )
            if wanted is not None
            else None
        )
        token = state.info.csrf_token
        return views.mail_tests_section(
            views.probe_card(
                inputs=inputs,
                probe=probe,
                csrf_token=token,
                zone=prefs.zone,
                clock=prefs.clock,
                error=errors.get("probe"),
            ),
            views.outbound_card(
                inputs=inputs,
                csrf_token=token,
                admin_address=state.info.address,
                followed=followed,
                error=errors.get("send"),
                typed=typed_to,
            ),
            views.preflight_card(
                inputs=inputs, csrf_token=token, result=preflight, error=errors.get("preflight")
            ),
        )

    # -- the inbound probe ------------------------------------------------------------------

    def _open(self, session: Session, name: str, created_by: str) -> int | None:
        probes.purge_expired(session)  # (expired ones go at the next open: no separate timer)
        try:
            return probes.open_probe(session, name, created_by).id
        except probes.ProbeAlreadyOpen:
            return None  # one open probe per domain: the page shows the one that is open
        except probes.ProbeError as error:
            raise web.HTTPNotFound from error

    async def post_probe(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        inputs = await self.panel.inputs(request)
        await request.post()
        await self.dbwork.write(self._open, inputs.name, state.info.address, key=self.panel.key)
        return redirect(request, f"{domains_views.domain_path(inputs.id)}#probe-card")

    async def get_probe(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.panel.allow_poll(state.info.id_hash):
            return self.panel.too_many()
        inputs = await self.panel.inputs(request)
        prefs = request_prefs(request)
        probe = await self.dbwork.read(probes.current_probe, inputs.name, key=self.panel.key)
        return admin_fragment(
            views.probe_card(
                inputs=inputs,
                probe=probe,
                csrf_token=state.info.csrf_token,
                zone=prefs.zone,
                clock=prefs.clock,
            )
        )

    # -- the outbound test ------------------------------------------------------------------

    async def post_send(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        inputs = await self.panel.inputs(request)
        form = await request.post()
        typed = text(form, "to", 400)
        sender_kind = text(form, "sender", 20)
        if state.info.mailbox_id is None:
            return await self._refused(request, "This account has no mailbox to send from.", typed)
        own_domain = state.info.address.rpartition("@")[2].lower() == inputs.name
        if sender_kind == "me" and own_domain:
            sender = state.info.address
        elif sender_kind in ("postmaster", ""):
            sender = f"postmaster@{inputs.name}"
        else:
            return await self._refused(request, "Choose where to send it from.", typed)
        mailbox_id = state.info.mailbox_id

        def queue(session):  # noqa: ANN001, ANN202
            try:
                return mailtest.queue_outbound_test(
                    session,
                    domain=inputs.name,
                    sender=sender,
                    recipient=typed,
                    mailbox_id=mailbox_id,
                    actor=actor_of(state),
                )
            except mailtest.MailTestError as error:
                session.rollback()
                return str(error)

        outcome = await self.dbwork.write(queue, key=self.panel.key)
        if isinstance(outcome, str):
            return await self._refused(request, outcome, typed)
        return redirect(
            request,
            f"{domains_views.domain_path(inputs.id)}?test={outcome}#outbound-card",
        )

    async def _refused(self, request: web.Request, message: str, typed: str) -> web.StreamResponse:
        return await self.panel.detail_page(
            request, status=422, mail_errors={"send": message}, typed_to=typed
        )

    async def get_delivery(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.panel.allow_poll(state.info.id_hash):
            return self.panel.too_many()
        inputs = await self.panel.inputs(request)
        raw = request.match_info.get("queue_id", "")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
            raise web.HTTPNotFound
        delivery = await self.dbwork.read(
            mailtest.delivery_status, int(raw), inputs.name, key=self.panel.key
        )
        if delivery is None:
            raise web.HTTPNotFound
        return admin_fragment(views.delivery_fragment(inputs, delivery))

    # -- the preflight ----------------------------------------------------------------------

    async def post_preflight(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        await self.panel.inputs(request)  # (404 for a domain that is not ours)
        await request.post()
        if not self.panel.allow_poll(f"preflight:{state.info.id_hash}", limit=PREFLIGHT_LIMIT):
            return await self.panel.detail_page(
                request,
                status=429,
                mail_errors={"preflight": "That was checked a moment ago. Wait a little."},
            )
        try:
            result = await self.preflight()
        except Exception:  # noqa: BLE001 - the check failing is a result, not a crash
            log.exception("the outbound port-25 check failed")
            result = mailtest.Preflight(False, reason="the check itself failed")
        return await self.panel.detail_page(request, preflight=result)

    # -- routes -----------------------------------------------------------------------------

    def routes(self) -> list[web.RouteDef]:
        one = f"{domains_views.DOMAINS_PATH}/{{domain_id}}"
        return [
            web.post(f"{one}/probe", self.post_probe),
            web.get(f"{one}/probe", polled(self.get_probe)),
            web.post(f"{one}/send-test", sensitive(self.post_send)),
            web.get(f"{one}/send-test/{{queue_id}}", polled(self.get_delivery)),
            web.post(f"{one}/preflight", self.post_preflight),
        ]
