"""Turning views into responses: full page or HTMX fragment, and relative redirects.

An HTMX request (``HX-Request: true``) gets only the fragment of a page: its main content (plus
a ``<title>`` so htmx updates the tab title). Everything else gets the whole document -- and so
does an HTMX *history restore* request (``HX-History-Restore-Request``): that is the Back
button, and what stands in the ``<main>`` of the page is put into that of the page on the screen
(``components.js``; a page from before that has it in the place of everything).
``Vary`` says so to any cache (the responses are ``no-store`` anyway).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiohttp import web
from htpy import Node, fragment, title

from .components.shell import AppInfo, document

HX_REQUEST = "HX-Request"
HX_HISTORY_RESTORE = "HX-History-Restore-Request"
HX_REDIRECT = "HX-Redirect"

_VARY = f"{HX_REQUEST}, {HX_HISTORY_RESTORE}"

#: Where a handler (the session middleware) leaves the CSRF token for ``<meta
#: name="csrf-token">``, which ``app.js`` copies into every htmx request. Newer aiohttp wants a
#: typed ``RequestKey`` (a plain str key draws a warning); the floor (``aiohttp>=3.10``)
#: predates it, hence the fallback (as ``accesslog``).
CSRF_TOKEN_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.csrf_token", str)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.csrf_token"
)

#: Where the session gate leaves the signed-in address for the user menu.
USERNAME_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.username", str)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.username"
)

#: Where the session gate leaves the signed-in user's stored zone name (``""`` when none is stored)
#: for ``<meta name="user-timezone">``; absent for an anonymous visitor.
TIMEZONE_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.timezone", str)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.timezone"
)

#: Where the session gate leaves whether the signed-in user holds the admin role, for the account
#: menu's "Admin" entry (the gate behind ``/admin`` re-checks it; this only shows or hides a link).
ADMIN_LINK_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.admin_link", bool)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.admin_link"
)


@dataclass(frozen=True, slots=True)
class Page:
    """What a handler wants shown: a title and the content of ``<main>``.

    ``app`` is the app the page belongs to (its accent, its name in the top bar; ``None`` for
    the launcher and the error pages). ``styles`` and ``scripts`` are extra static files
    (relative to ``web/static/``) the full document loads. ``chrome`` is False for the sign-in
    page: no top bar (there is nothing to switch to before signing in). ``beside`` hangs over the
    page, beside ``<main>``, and stays when something else is put in there: the panel a mail is
    written in. (Only a whole document has it: an HTMX request asks for such a panel by itself.)
    """

    title: str
    content: Node
    app: AppInfo | None = None
    styles: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()
    chrome: bool = True
    beside: Node = None


def is_htmx(request: web.Request) -> bool:
    return request.headers.get(HX_REQUEST, "").lower() == "true"


def is_history_restore(request: web.Request) -> bool:
    """True for the browser's Back and Forward between the addresses of one page."""
    return request.headers.get(HX_HISTORY_RESTORE, "").lower() == "true"


def wants_fragment(request: web.Request) -> bool:
    """True for an HTMX request that swaps a fragment; a history restore wants a whole page."""
    return is_htmx(request) and not is_history_restore(request)


def render_page(request: web.Request, page: Page, *, status: int = 200) -> web.Response:
    """The page as a full document, or as a fragment for an HTMX request."""
    if wants_fragment(request):
        node: Node = [title[page.title], page.content]
    else:
        node = full_document(
            page,
            csrf_token=request.get(CSRF_TOKEN_KEY),
            username=request.get(USERNAME_KEY),
            is_admin=bool(request.get(ADMIN_LINK_KEY)),
            timezone=request.get(TIMEZONE_KEY),
        )
    return html_response(node, status=status)


def full_document(
    page: Page,
    *,
    csrf_token: str | None,
    username: str | None,
    is_admin: bool,
    timezone: str | None,
) -> Node:
    """The whole document of ``page`` for a signed-in visitor (what :func:`render_page` sends a
    plain request, and what the keep-warm task renders to keep the code that does it resident)."""
    return document(
        page.title,
        page.content,
        beside=page.beside,
        current=page.app,
        csrf_token=csrf_token,
        styles=page.styles,
        scripts=page.scripts,
        username=username,
        is_admin=is_admin,
        timezone=timezone,
        chrome=page.chrome,
    )


def html_response(node: Node, *, status: int = 200) -> web.Response:
    """An htpy node as a ``text/html; charset=utf-8`` response."""
    response = web.Response(text=render_to_string(node), status=status, content_type="text/html")
    response.headers["Vary"] = _VARY
    return response


def render_to_string(node: Node) -> str:
    """The HTML text of an htpy node (escaped; a ``html`` element brings its doctype)."""
    return str(fragment[node])


def is_relative_location(location: str) -> bool:
    """True for a same-site absolute path: ``/x`` yes; ``//host``, ``/\\host``, ``http://x``,
    ``x`` and anything with a control character no (browsers read ``/\\`` as ``//``)."""
    return (
        location.startswith("/")
        and not location.startswith(("//", "/\\"))
        and "\\" not in location
        and all(ch >= " " and ch != "\x7f" for ch in location)
    )


def redirect(request: web.Request, location: str) -> web.Response:
    """Send the client to ``location`` (a relative path only; ``ValueError`` otherwise).

    A plain request gets ``303 See Other``; an HTMX request gets ``204`` + ``HX-Redirect``
    (htmx would otherwise follow a 3xx inside the XHR and swap the target page into a pane).
    Never built from ``Host`` or the request URL.
    """
    if not is_relative_location(location):
        raise ValueError(f"redirects must be relative paths, not {location!r}")
    if is_htmx(request):
        return web.Response(status=204, headers={HX_REDIRECT: location, "Vary": _VARY})
    return web.Response(status=303, headers={"Location": location, "Vary": _VARY})
