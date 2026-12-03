"""``/admin/admins``: who may use the admin. Grant from a picker of real accounts,
revoke, transfer; each is a sensitive action and writes one audit row (in ``adminops.roles``)."""

from __future__ import annotations

from aiohttp import web

from ...core.render import redirect
from ..context import AppContext
from . import admins_model, admins_views
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text


class AdminsPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def _page(
        self,
        request: web.Request,
        *,
        notice: str | None = None,
        error: str | None = None,
        status: int = 200,
    ) -> web.StreamResponse:
        state = admin_state(request)
        roster = await self.dbwork.read(admins_model.roster, key="admin-roles")
        content = admins_views.admins_content(
            admins=roster.admins,
            candidates=roster.candidates,
            csrf_token=state.info.csrf_token,
            viewer_id=state.info.user_id,
            notice=notice,
            error=error,
        )
        return admin_page(request, "admins", content, status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, notice=notice_for(request.query.get("notice", "")))

    async def _change(self, request: web.Request, change: str, notice: str) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        raw = text(form, "user_id", 40)
        fn = getattr(admins_model, change)
        outcome = await self.dbwork.write(
            lambda s: fn(s, raw, actor=actor_of(state)), key="admin-roles"
        )
        if not outcome.ok:
            return await self._page(request, error=outcome.message, status=422)
        if change == "transfer":
            return redirect(request, "/")  # the sender is no longer an admin
        return redirect(request, f"{admins_views.ADMINS_PATH}?notice={notice}")

    async def post_grant(self, request: web.Request) -> web.StreamResponse:
        return await self._change(request, "grant", "granted")

    async def post_revoke(self, request: web.Request) -> web.StreamResponse:
        return await self._change(request, "revoke", "revoked")

    async def post_transfer(self, request: web.Request) -> web.StreamResponse:
        return await self._change(request, "transfer", "transferred")

    def routes(self) -> list[web.RouteDef]:
        base = admins_views.ADMINS_PATH
        return [
            web.post(f"{base}/grant", sensitive(self.post_grant)),
            web.post(f"{base}/revoke", sensitive(self.post_revoke)),
            web.post(f"{base}/transfer", sensitive(self.post_transfer)),
        ]
