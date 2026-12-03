"""Putting a panel's content into the admin shell: what every admin handler returns."""

from __future__ import annotations

from aiohttp import web
from htpy import Node, fragment

from ...core.render import Page, render_page
from ...core.sessions import request_prefs
from .gate import admin_state, harden
from .views import APP, PANELS_BY_SLUG, session_box, shell


def admin_page(
    request: web.Request,
    panel: str,
    content: Node,
    *,
    title: str | None = None,
    status: int = 200,
    styles: tuple[str, ...] = (),
    scripts: tuple[str, ...] = (),
) -> web.Response:
    """``content`` inside the admin shell with ``panel`` marked in the sidebar.

    An htmx request gets only the content (``render_page`` decides); the page is hardened here too
    because a handler may call this outside the gate's own wrapper in tests.
    """
    state = admin_state(request)
    prefs = request_prefs(request)
    info = state.info
    box = session_box(
        csrf_token=info.csrf_token,
        address=info.address,
        until=info.admin_until,
        sudo=state.sudo,
        clock=prefs.clock,
        zone=prefs.zone,
    )
    name = PANELS_BY_SLUG[panel].title
    framed = shell(active=panel, content=content, session=box)
    response = render_page(
        request,
        Page(
            title=f"{title or name} - Admin - Webmail",
            content=framed,
            app=APP,
            styles=styles,
            scripts=scripts,
        ),
        status=status,
    )
    harden(response)
    return response


def admin_fragment(content: Node, *, status: int = 200) -> web.Response:
    """A piece of a panel for htmx to swap in (a polled card), hardened like a page."""
    response = web.Response(
        text=str(fragment[content]), content_type="text/html", charset="utf-8", status=status
    )
    harden(response)
    return response
