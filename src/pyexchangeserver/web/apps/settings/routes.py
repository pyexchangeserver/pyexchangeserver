"""``/settings``: Signed-in browsers (list, sign one out, sign out all the others)."""

from __future__ import annotations

from aiohttp import web

from ...core.dbwork import DbWork
from ...core.render import Page, redirect, render_page
from ...core.sessions import delete_other_sessions, delete_user_session, session_of
from ...core.twostep import two_step_status
from .model import signed_in_browsers
from .views import settings_content


class SettingsRoutes:
    def __init__(self, dbwork: DbWork) -> None:
        self.dbwork = dbwork

    async def get_settings(self, request: web.Request) -> web.Response:
        info = session_of(request)
        browsers = await self.dbwork.read(
            signed_in_browsers, info.user_id, info.id_hash, key=info.id_hash
        )
        two_step = await self.dbwork.read(two_step_status, info.user_id, key=info.id_hash)
        page = Page(
            title="Settings - Webmail",
            content=settings_content(browsers, info.csrf_token, two_step),
        )
        return render_page(request, page)

    async def post_signout_one(self, request: web.Request) -> web.Response:
        """End one of this user's other sessions (a session id that is not theirs ends nothing)."""
        info = session_of(request)
        form = await request.post()
        target = form.get("session")
        if isinstance(target, str) and target and target != info.id_hash:
            await self.dbwork.write(delete_user_session, info.user_id, target, key=info.id_hash)
        return redirect(request, "/settings")

    async def post_signout_others(self, request: web.Request) -> web.Response:
        info = session_of(request)
        await self.dbwork.write(delete_other_sessions, info.user_id, info.id_hash, key=info.id_hash)
        return redirect(request, "/settings")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/settings", self.get_settings),
            web.post("/settings/browsers/signout", self.post_signout_one),
            web.post("/settings/browsers/signout-others", self.post_signout_others),
        ]
