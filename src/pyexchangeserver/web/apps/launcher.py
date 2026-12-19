"""``/``: the launcher, one tile per app."""

from __future__ import annotations

from aiohttp import web

from ..core.components.shell import PRODUCT_NAME, launcher
from ..core.render import USERNAME_KEY, Page, render_page
from .context import AppContext


async def handle_launcher(request: web.Request) -> web.Response:
    return render_page(
        request, Page(title=PRODUCT_NAME, content=launcher(request.get(USERNAME_KEY, "")))
    )


def routes(context: AppContext) -> list[web.RouteDef]:
    return [web.get("/", handle_launcher)]
