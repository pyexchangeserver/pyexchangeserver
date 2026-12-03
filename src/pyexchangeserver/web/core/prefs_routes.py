"""``POST /prefs/timezone``: the browser tells the server its zone (``app.js``, once)."""

from __future__ import annotations

from aiohttp import web

from .dbwork import DbWork
from .prefs import TIMEZONE_KEY, set_pref, zone_named
from .sessions import session_of


class PrefRoutes:
    def __init__(self, dbwork: DbWork) -> None:
        self.dbwork = dbwork

    async def post_timezone(self, request: web.Request) -> web.Response:
        """``timezone=<IANA name>``: ``204`` when stored, ``422`` for a name that is not a zone."""
        info = session_of(request)
        form = await request.post()
        name = form.get("timezone")
        if not isinstance(name, str) or zone_named(name) is None:
            return web.Response(status=422, text="unknown time zone")
        await self.dbwork.write(set_pref, info.user_id, TIMEZONE_KEY, name, key=info.id_hash)
        return web.Response(status=204)

    def routes(self) -> list[web.RouteDef]:
        return [web.post("/prefs/timezone", self.post_timezone)]
