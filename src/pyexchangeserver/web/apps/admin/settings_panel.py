"""``/admin/settings``: the editable settings with a pending state and a safe apply.

Saving stores values in ``server_setting`` after building a :class:`Config` from the proposal. A
stored value is *pending* until the running process uses it (:func:`adminops.settings.
pending_changes`). Apply stores the values now in force as ``settings_revert`` and asks the helper
to restart the server; the helper reverts if the server does not answer, and the page shows its
outcome from the helper's status. The allow-list is hot and has its own form."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from htpy import p
from sqlalchemy.orm import Session

from ....adminops import allowlist, audit, deployment, selfrestart, settings
from ....adminops.audit import Actor
from ....adminops.helperclient import HelperError
from ....config import ENV_PREFIX, Config
from ...core.render import html_response, redirect
from ..context import AppContext
from . import helper_access
from . import settings_views as views
from .gate import AdminGate, admin_state, harden, polled, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text

log = logging.getLogger(__name__)
RESTART_DELAY = 1.0


@dataclass
class SaveResult:
    errors: dict[str, str] = field(default_factory=dict)
    general: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.general


def locked_values(keys: tuple[str, ...] | list[str]) -> dict[str, str]:
    """The env file's value of every key the environment sets ("" for a secret: never shown)."""
    return {
        k: ("" if settings.EDITABLE[k].secret else os.environ[ENV_PREFIX + k])
        for k in keys
        if settings.env_locked(k)
    }


def save_settings(
    session: Session, form: Mapping[str, Any], keys: tuple[str, ...], *, actor: Actor
) -> SaveResult:
    """Store what the form changed among ``keys``, or nothing at all.

    Each value is normalised for its type, then the whole proposal is checked by building a
    :class:`Config` (:func:`settings.validate_overlay`); any error means nothing is written.
    A secret left empty stays as it is; its "remove" box clears it."""
    result = SaveResult()
    stored = {k: v for k, v in settings.read_overlay(session).items() if k in settings.EDITABLE}
    proposal = dict(stored)
    todo: list[tuple[str, str | None]] = []
    for key in keys:
        setting = settings.EDITABLE[key]
        if settings.env_locked(key):
            continue
        raw = text(form, f"s-{key}", 600)
        new: str | None
        if setting.secret and form.get(f"clear-{key}"):
            new = None
        elif setting.secret and not raw.strip():
            continue
        elif not raw.strip():
            new = None
        else:
            try:
                new = settings.normalize(setting, raw)
            except settings.SettingsError as error:
                result.errors[key] = str(error)
                continue
        if new == stored.get(key):
            continue
        todo.append((key, new))
        if new is None:
            proposal.pop(key, None)
        else:
            proposal[key] = new
    if result.errors or not todo:
        return result
    result.general = settings.validate_overlay(proposal)
    if result.general:
        return result
    for key, new in todo:
        settings.put(session, key, new or "", actor=actor, check=False)
        result.changed.append(key)
    return result


class Applier:
    """The safe apply, shared by the panels that change settings: store the values in force as the
    revert point and audit the apply (:meth:`prepare`, inside the caller's transaction), then ask
    the helper to restart (:meth:`schedule`, after the answer to the click has gone out)."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._tasks: set[asyncio.Task[None]] = set()

    def prepare(self, session: Session, who: Actor) -> list[str]:
        """The problems that stop an apply (empty: the revert point is stored and audited)."""
        errors = settings.validate_overlay(settings.read_overlay(session))
        if errors:
            return errors
        keys = [p.key for p in settings.pending_changes(session, self.config)]
        if not keys:
            return ["There is nothing to apply."]
        settings.snapshot_for_revert(session, settings.in_force(self.config))
        audit.record(
            session,
            action="settings-apply",
            actor=who.address,
            actor_id=who.id,
            ip=who.ip,
            detail={"settings": sorted(keys)},
        )
        return []

    def schedule(self) -> None:
        task = asyncio.get_running_loop().create_task(self._restart())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _restart(self) -> None:
        """The restart call. It kills this process, so it may never return: the outcome is read
        from the helper's status, or from the marker when the server restarted itself."""
        await asyncio.sleep(RESTART_DELAY)
        helper = await helper_access.probe()
        state_dir = deployment.state_dir()
        if not helper.present and helper.self_restart and state_dir is not None:
            # No helper (a container): record the marker and end the process; the supervisor's
            # restart policy starts it again; the next start confirms or reverts (selfrestart.py).
            selfrestart.request(state_dir)
            log.warning("settings apply: the server is restarting itself")
            selfrestart.end_process()
            return
        try:
            await helper_access.helper_client().restart_server()
        except HelperError as error:
            log.info("the restart call ended: %s", type(error).__name__)

    async def busy(self) -> bool:
        helper = await helper_access.probe()
        return bool(helper.restart and helper.restart.state == "running")


class SettingsPanel:
    def __init__(self, context: AppContext, gate: AdminGate, applier: Applier) -> None:
        self.dbwork = context.dbwork
        self.config = context.config
        self.gate = gate
        self.applier = applier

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
                k: v for k, v in settings.read_overlay(session).items() if k in settings.EDITABLE
            }
            return stored, settings.pending_changes(session, self.config)

        stored, pending = await self.dbwork.read(read, key="admin-settings")
        helper = await helper_access.probe()
        all_keys = [k for _, _, keys in views.GROUPS for k in keys]
        content = views.settings_content(
            csrf_token=state.info.csrf_token,
            stored=stored,
            running=settings.in_force(self.config),
            locked=locked_values(all_keys),
            pending=pending,
            helper_present=helper.can_restart,
            helper_problem=helper.problem,
            restart=helper.restart,
            allow_stored=stored.get(views.ALLOW_KEY, ""),
            allow_locked=os.environ.get(ENV_PREFIX + views.ALLOW_KEY),
            typed=typed,
            errors=errors,
            notice=notice,
            error=error,
        )
        return admin_page(request, "settings", content, status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, notice=notice_for(request.query.get("notice", "")))

    async def get_outcome(self, request: web.Request) -> web.StreamResponse:
        """The "last restart" card alone, for the page to poll while a restart runs."""
        admin_state(request)
        helper = await helper_access.probe()
        card = views.outcome_card(helper.restart, poll=True)
        response = html_response(card if card is not None else p[""])
        harden(response)
        return response

    async def post_save(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        keys = tuple(k for _, _, ks in views.GROUPS for k in ks)
        who = actor_of(state)
        result = await self.dbwork.write(
            lambda s: save_settings(s, form, keys, actor=who), key="admin-settings"
        )
        if not result.ok:
            typed = {k: text(form, f"s-{k}", 600) for k in keys if not settings.EDITABLE[k].secret}
            message = "; ".join(result.general) or "Some values need another look."
            return await self._page(
                request, error=message, typed=typed, errors=result.errors, status=422
            )
        return redirect(request, f"{views.SETTINGS_PATH}?notice=settings-saved")

    async def post_discard(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        who = actor_of(state)
        await self.dbwork.write(
            lambda s: settings.discard_pending(s, self.config, actor=who), key="admin-settings"
        )
        return redirect(request, f"{views.SETTINGS_PATH}?notice=settings-discarded")

    async def post_apply(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        who = actor_of(state)
        helper = await helper_access.probe()
        if not helper.can_restart:
            return await self._page(request, error=helper.problem, status=422)
        if helper.restart and helper.restart.state == "running":
            return await self._page(request, error="A restart is already in progress.", status=422)

        problems = await self.dbwork.write(
            lambda s: self.applier.prepare(s, who), key="admin-settings"
        )
        if problems:
            return await self._page(request, error="; ".join(problems), status=422)
        self.applier.schedule()
        return redirect(request, f"{views.SETTINGS_PATH}?notice=settings-applying")

    async def post_allow(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        raw = text(form, "allow", 500)
        who = actor_of(state)
        ip = state.ip

        def save(session: Session) -> str | None:
            try:
                value = allowlist.check_proposal(raw, ip) if raw.strip() else ""
                settings.put(session, views.ALLOW_KEY, value, actor=who)
            except settings.SettingsError as error:
                return str(error)
            return None

        refusal = await self.dbwork.write(save, key="admin-settings")
        if refusal is not None:
            return await self._page(request, error=refusal, status=422)
        self.gate.forget_allow_list()
        return redirect(request, f"{views.SETTINGS_PATH}?notice=allow-saved")

    def routes(self) -> list[web.RouteDef]:
        base = views.SETTINGS_PATH
        return [
            web.get(f"{base}/outcome", polled(self.get_outcome)),
            web.post(base, sensitive(self.post_save)),
            web.post(f"{base}/apply", sensitive(self.post_apply)),
            web.post(f"{base}/discard", sensitive(self.post_discard)),
            web.post(f"{base}/allow-list", sensitive(self.post_allow)),
        ]
