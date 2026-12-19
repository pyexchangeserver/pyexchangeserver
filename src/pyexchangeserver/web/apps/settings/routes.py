"""Account preferences and signed-in browsers."""

from __future__ import annotations

from aiohttp import web

from ...core.dbwork import DbWork
from ...core.prefs import week_start_choices
from ...core.render import Page, redirect, render_page
from ...core.sessions import delete_other_sessions, delete_user_session, session_of
from ...core.twostep import two_step_status
from .model import save_regional, signed_in_browsers
from .views import settings_content

NOT_SAVED = "Check your time zone, clock and first day. Nothing was saved."


class SettingsRoutes:
    def __init__(self, dbwork: DbWork) -> None:
        self.dbwork = dbwork

    async def get_settings(self, request: web.Request) -> web.Response:
        return await self._page(request)

    async def _page(self, request: web.Request, error: str = "") -> web.Response:
        info = session_of(request)
        browsers = await self.dbwork.read(
            signed_in_browsers, info.user_id, info.id_hash, key=info.id_hash
        )
        two_step = await self.dbwork.read(two_step_status, info.user_id, key=info.id_hash)
        page = Page(
            title="Settings - Webmail",
            content=settings_content(
                browsers,
                info.csrf_token,
                two_step,
                prefs=info.prefs,
                address=info.address,
                is_admin=info.is_admin,
                error=error,
                saved=not error and request.query.get("saved") == "regional",
            ),
            styles=("css/settings.css",),
        )
        return render_page(request, page, status=422 if error else 200)

    async def post_regional(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        zone, clock, week = (form.get(key) for key in ("timezone", "clock", "week_start"))
        if not isinstance(zone, str) or not isinstance(clock, str) or not isinstance(week, str):
            return await self._page(request, "Choose a time zone, clock and first day of the week.")
        # The days Calendar offers too, and a day stored before: another day would show no
        # choice there.
        if week not in {str(day) for day in week_start_choices(info.prefs.week_start)}:
            return await self._page(request, NOT_SAVED)
        try:
            await self.dbwork.write(
                save_regional, info.user_id, zone, clock, week, key=info.id_hash
            )
        except ValueError:
            return await self._page(request, NOT_SAVED)
        return redirect(request, "/settings?saved=regional#regional")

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
            web.post("/settings/regional", self.post_regional),
            web.post("/settings/browsers/signout", self.post_signout_one),
            web.post("/settings/browsers/signout-others", self.post_signout_others),
        ]
