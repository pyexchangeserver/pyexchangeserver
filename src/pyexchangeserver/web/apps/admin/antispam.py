"""``/admin/antispam``: rspamd on or off through the helper, its status and statistics, and the
greylisting and HELO settings.

Turning rspamd on runs in the background (the helper's script can take minutes): the helper
starts it and returns the controller password, which is stored as the setting ``RSPAMD_PASSWORD``
(a secret, never shown) beside ``RSPAMD_URL`` fixed to the loopback address, and the safe apply of
the Settings panel (revert point, restart, automatic revert) takes it into use. Docker missing, the
helper absent and an env-file rspamd each get their plain words; an env-set rspamd is read-only."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass

from aiohttp import web
from htpy import p
from sqlalchemy.orm import Session

from ....adminops import settings
from ....adminops.audit import Actor
from ....adminops.helperclient import HelperRefused, HelperUnavailable
from ....rspamd import RspamdClient, RspamdStats
from ...core.render import html_response, redirect
from ..context import AppContext
from . import antispam_views as views
from . import helper_access
from . import settings_views as sv
from .gate import admin_state, harden, polled, sensitive
from .pages import admin_page
from .settings_panel import Applier, locked_values, save_settings
from .ui import notice_for
from .users import actor_of

log = logging.getLogger(__name__)
STATS_WAIT = 8.0


@dataclass
class Operation:
    state: str = "idle"  # idle | running | done | failed
    message: str = ""


class AntispamPanel:
    def __init__(self, context: AppContext, applier: Applier) -> None:
        self.dbwork = context.dbwork
        self.config = context.config
        self.applier = applier
        self.op = Operation()
        self._tasks: set[asyncio.Task[None]] = set()

    # -- the page ------------------------------------------------------------------------

    async def _stats(self) -> tuple[RspamdStats | None, bool]:
        client = RspamdClient.from_config(self.config)
        if client is None:
            return None, False
        try:
            return await asyncio.wait_for(client.stats(), STATS_WAIT), True
        except TimeoutError:
            return None, True

    async def _page(
        self,
        request: web.Request,
        *,
        notice: str | None = None,
        error: str | None = None,
        typed: Mapping[str, str] | None = None,
        errors: Mapping[str, str] | None = None,
        status: int = 200,
    ) -> web.StreamResponse:
        state = admin_state(request)

        def read(session: Session) -> tuple[dict[str, str], list[settings.Pending]]:
            stored = {
                k: v for k, v in settings.read_overlay(session).items() if k in settings.KNOWN
            }
            return stored, settings.pending_changes(session, self.config)

        stored, pending = await self.dbwork.read(read, key="admin-settings")
        helper = await helper_access.probe()
        stats, tried = await self._stats()
        st = helper.status
        busy = self.op.state == "running" or bool(
            st and st.restart and st.restart.state == "running"
        )
        content = views.antispam_content(
            csrf_token=state.info.csrf_token,
            status=views.status_card(
                csrf_token=state.info.csrf_token,
                running_url=self.config.rspamd_url,
                env_set=settings.env_locked("RSPAMD_URL"),
                managed="RSPAMD_URL" in stored,
                container=st.containers.get("rspamd", "") if st else "",
                helper_present=helper.present,
                helper_problem=helper.problem,
                docker=st.docker if st else None,
                busy=busy,
            ),
            operation=views.operation_card(self.op.state, self.op.message, poll=True),
            stats=views.stats_card(stats, reachable_tried=tried),
            pending=pending,
            helper_present=helper.present,
            helper_problem=helper.problem,
            restart_busy=busy,
            stored=stored,
            running=settings.in_force(self.config),
            locked=locked_values(list(sv.ANTISPAM_KEYS)),
            typed=typed,
            errors=errors,
            notice=notice,
            error=error,
        )
        return admin_page(request, "antispam", content, status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, notice=notice_for(request.query.get("notice", "")))

    async def get_progress(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        card = views.operation_card(self.op.state, self.op.message, poll=True)
        response = html_response(card if card is not None else p[""])
        harden(response)
        return response

    # -- the settings form ---------------------------------------------------------------

    async def post_settings(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        who = actor_of(state)
        result = await self.dbwork.write(
            lambda s: save_settings(s, form, sv.ANTISPAM_KEYS, actor=who), key="admin-settings"
        )
        if not result.ok:
            typed = {k: v for k in sv.ANTISPAM_KEYS if isinstance(v := form.get(f"s-{k}"), str)}
            message = "; ".join(result.general) or "Some values need another look."
            return await self._page(
                request, error=message, typed=typed, errors=result.errors, status=422
            )
        return redirect(request, f"{views.ANTISPAM_PATH}?notice=settings-saved")

    # -- on and off ----------------------------------------------------------------------

    async def _begin(self, request: web.Request, enable: bool) -> web.StreamResponse:
        state = admin_state(request)
        if settings.env_locked("RSPAMD_URL"):
            return await self._page(
                request, error="rspamd is set in the env file; change it there.", status=422
            )
        if self.op.state == "running" or await self.applier.busy():
            return await self._page(request, error="A change is already in progress.", status=422)
        helper = await helper_access.probe()
        if not helper.present:
            return await self._page(request, error=helper.problem, status=422)
        if enable and helper.status and not helper.status.docker:
            return await self._page(request, error=views.DOCKER_MISSING, status=422)
        who = actor_of(state)
        self.op = Operation("running", "Starting rspamd..." if enable else "Stopping rspamd...")
        task = asyncio.get_running_loop().create_task(self._run(enable, who))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return redirect(request, f"{views.ANTISPAM_PATH}?notice=antispam-working")

    async def _run(self, enable: bool, who: Actor) -> None:
        try:
            client = helper_access.helper_client()
            result = await (client.rspamd_enable() if enable else client.rspamd_disable())
            if result.docker_missing:
                self.op = Operation("failed", views.DOCKER_MISSING)
                return
            password = result.secret
            problems = await self.dbwork.write(
                lambda s: self._store(s, enable, password, who), key="admin-settings"
            )
            if problems:
                self.op = Operation("failed", "; ".join(problems))
                return
            self.applier.schedule()
            self.op = Operation(
                "done",
                "rspamd is running. The server is restarting to use it."
                if enable
                else "rspamd is stopped. The server is restarting without it.",
            )
        except HelperRefused as refused:
            self.op = Operation("failed", f"The helper said no ({refused.code}): {refused.message}")
        except HelperUnavailable:
            self.op = Operation("failed", helper_access.absent_words())
        except Exception:
            log.exception("turning rspamd %s failed", "on" if enable else "off")
            self.op = Operation("failed", "Something went wrong. See the Logs page.")

    def _store(self, session: Session, enable: bool, password: str | None, who: Actor) -> list[str]:
        if enable:
            settings.put_managed(session, "RSPAMD_URL", settings.RSPAMD_LOOPBACK_URL, actor=who)
            settings.put_managed(session, "RSPAMD_PASSWORD", password, actor=who)
        else:
            settings.put_managed(session, "RSPAMD_URL", None, actor=who)
            settings.put_managed(session, "RSPAMD_PASSWORD", None, actor=who)
        return self.applier.prepare(session, who)

    async def post_enable(self, request: web.Request) -> web.StreamResponse:
        return await self._begin(request, True)

    async def post_disable(self, request: web.Request) -> web.StreamResponse:
        return await self._begin(request, False)

    def routes(self) -> list[web.RouteDef]:
        base = views.ANTISPAM_PATH
        return [
            web.get(f"{base}/progress", polled(self.get_progress)),
            web.post(f"{base}/settings", sensitive(self.post_settings)),
            web.post(f"{base}/enable", sensitive(self.post_enable)),
            web.post(f"{base}/disable", sensitive(self.post_disable)),
        ]
