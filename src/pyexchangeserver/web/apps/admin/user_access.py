"""``/admin/users/{id}/access``: devices, sync, web sign-ins, two-step.

The logic is :mod:`adminops.access`; this module reads the form, runs it through ``dbwork`` and
answers with the page or a redirect to it. Every POST is ``@sensitive``.
"""

from __future__ import annotations

from collections.abc import Callable

from aiohttp import web
from sqlalchemy.orm import Session

from ....adminops import access, accounts, enrol
from ....adminops.audit import Actor
from ....store import Device, User
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from . import user_access_views as views
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text, user_id_of
from .users_model import REFUSALS, Outcome
from .users_views import USERS_PATH, user_path

MISSING = "That account does not exist."


def remove_device(session: Session, user_id: int, row: str, *, actor: Actor) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, MISSING)
    device = (
        session.get(Device, int(row)) if row.isascii() and row.isdigit() and len(row) < 12 else None
    )
    # Another account's device is "not set up" here, whatever its id.
    if device is None or device.user_id != user_id:
        return Outcome(False, "That device is not set up on this account (it may already be gone).")
    access.remove_device_rows(session, user, device_id=device.device_id, actor=actor)
    return Outcome(True, user_id=user_id)


def reset_sync(session: Session, user_id: int, *, actor: Actor) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, MISSING)
    try:
        access.reset_sync(session, user, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True, user_id=user_id)


def revoke_sessions(session: Session, user_id: int, *, actor: Actor) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, MISSING)
    try:
        access.revoke_web_sessions(session, user, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True, user_id=user_id)


def reset_two_step(session: Session, user_id: int, *, actor: Actor) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, MISSING)
    try:
        access.reset_two_step(session, user, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    # An admin cannot set two-step up again without a one-time code: it goes to the
    # admin who did the reset, once, on the answer page.
    code = enrol.issue(session, user, actor=actor) if enrol.required(session, user) else ""
    return Outcome(True, code, user_id=user_id)


class AccessPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def _page(
        self,
        request: web.Request,
        user_id: int,
        *,
        error: str | None = None,
        status: int = 200,
        enrol_code: str | None = None,
    ) -> web.StreamResponse:
        state = admin_state(request)

        def read(session: Session):  # noqa: ANN202
            return accounts.user_detail(session, user_id), access.list_devices(session, user_id)

        detail, devices = await self.dbwork.read(read, key="admin-users")
        if detail is None:
            raise web.HTTPNotFound
        prefs = request_prefs(request)
        content = views.access_content(
            detail=detail,
            devices=devices,
            csrf_token=state.info.csrf_token,
            is_self=detail.row.id == state.info.user_id,
            zone=prefs.zone,
            clock=prefs.clock,
            notice=notice_for(request.query.get("notice", "")),
            error=error,
            enrol_code=enrol_code,
        )
        return admin_page(request, "users", content, title="Access", status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, user_id_of(request))

    async def _act(
        self, request: web.Request, fn: Callable[..., Outcome], notice: str, *fields: str
    ) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        given = [text(form, name, 24) for name in fields]
        outcome = await self.dbwork.write(
            lambda s: fn(s, user_id, *given, actor=actor_of(state)), key="admin-users"
        )
        if not outcome.ok:
            return await self._page(request, user_id, error=outcome.message, status=422)
        return redirect(request, f"{user_path(user_id, '/access')}?notice={notice}")

    async def post_remove_device(self, request: web.Request) -> web.StreamResponse:
        return await self._act(request, remove_device, "device-removed", "device")

    async def post_reset_sync(self, request: web.Request) -> web.StreamResponse:
        return await self._act(request, reset_sync, "sync-reset")

    async def post_revoke(self, request: web.Request) -> web.StreamResponse:
        return await self._act(request, revoke_sessions, "sessions-revoked")

    async def post_two_step(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        outcome = await self.dbwork.write(
            lambda s: reset_two_step(s, user_id, actor=actor_of(state)), key="admin-users"
        )
        if not outcome.ok:
            return await self._page(request, user_id, error=outcome.message, status=422)
        if outcome.message:  # an admin: the code is shown here, once, and not in a URL
            return await self._page(request, user_id, enrol_code=outcome.message)
        return redirect(request, f"{user_path(user_id, '/access')}?notice=two-step-reset")

    def routes(self) -> list[web.RouteDef]:
        base = f"{USERS_PATH}/{{user_id}}/access"
        return [
            web.get(base, self.get_page),
            web.post(f"{base}/devices/remove", sensitive(self.post_remove_device)),
            web.post(f"{base}/reset-sync", sensitive(self.post_reset_sync)),
            web.post(f"{base}/sessions/revoke", sensitive(self.post_revoke)),
            web.post(f"{base}/two-step/reset", sensitive(self.post_two_step)),
        ]
