"""Error pages that leak nothing.

A 404, 405 or 500 says what happened in a few fixed words: never the path that was asked for, an
exception's text, a traceback or a version. The details of an unexpected failure go to the
server log (the access log line has the route pattern and status; this module's ``logger.error``
has the traceback), never to the client. An HTMX request gets a small fragment (htmx does not swap
4xx/5xx, see ``HTMX_CONFIG``); anything else gets a full page with the shell.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from aiohttp import web
from htpy import Element, a, div, h1, p

from ...accesslog import STATUS_CLIENT_CLOSED, route_pattern
from .render import Page, render_page

logger = logging.getLogger(__name__)

#: Fixed wording per status; everything else is "Something went wrong".
_MESSAGES = {
    400: ("Bad request", "The request could not be understood."),
    403: ("Not allowed", "This request was refused."),
    404: ("Not found", "There is nothing at this address."),
    405: ("Not allowed", "This address does not accept that kind of request."),
    409: (
        "Changed elsewhere",
        "This was changed somewhere else. Reload to see the newest version.",
    ),
    411: ("Not accepted", "This request could not be accepted."),
    413: ("Too large", "That is larger than this server accepts."),
    415: ("Not accepted", "This request could not be accepted."),
    503: ("Not available", "This part of the site is not available yet."),
}
_DEFAULT_MESSAGE = ("Something went wrong", "Please try again in a moment.")


def error_content(status: int, message: str | None = None) -> Element:
    heading, text = _MESSAGES.get(status, _DEFAULT_MESSAGE)
    return div(".error-page", role="alert")[
        h1[heading],
        p[message or text],
        a(href="/")["Back to all apps"],
    ]


def error_response(request: web.Request, status: int, message: str | None = None) -> web.Response:
    """The error page (or fragment) for ``status``; ``message`` is fixed text, never user data."""
    heading = _MESSAGES.get(status, _DEFAULT_MESSAGE)[0]
    page = Page(title=heading, content=error_content(status, message))
    try:
        return render_page(request, page, status=status)
    except Exception:  # noqa: BLE001 - the error page must not itself fail the request
        logger.exception("the error page could not be rendered")
        return web.Response(status=status, text="Error", content_type="text/plain")


@web.middleware
async def error_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Turn every failure into a fixed error page with the right status.

    ``HTTPException`` (404, 405, 403 from the CSRF check, a handler's own 409/422...) keeps its
    status; its text is dropped. A redirect (3xx) passes through untouched. A client that drops
    the connection while a handler (or the body guard) is reading the request (a page unloading
    mid-POST) is not a server fault: one INFO line, no traceback, and a ``499`` that only the
    access log ever sees. Anything else is logged with its traceback and answers 500.
    """
    try:
        return await handler(request)
    except web.HTTPRedirection:
        raise
    except web.HTTPException as exc:
        return error_response(request, exc.status)
    except ConnectionResetError:  # also aiohttp's ClientConnectionResetError
        # The route pattern, never the path values or the query string (as the access log).
        logger.info(
            "the client went away mid-request: %s %s", request.method, route_pattern(request)
        )
        return web.Response(status=STATUS_CLIENT_CLOSED)
    except Exception:
        logger.exception("unhandled error in a web handler")
        return error_response(request, 500)
