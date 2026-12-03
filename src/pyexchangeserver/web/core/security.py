"""Response headers and the checks every state-changing request must pass.

Headers
    :func:`security_headers_middleware` puts the page CSP and the other fixed headers on EVERY
    response (pages, fragments, errors, static files); a handler that needs its own policy (the
    mail-body URL) sets ``Content-Security-Policy`` itself and keeps it. Everything
    without a ``Cache-Control`` of its own gets ``no-store`` (the static files set their own
    one-year immutable policy; their 404 is an error page and is never cached).

Origin and CSRF
    :class:`RequestVerifier` refuses a POST (and any other method that is not GET/HEAD/OPTIONS)
    unless it carries a matching ``Origin`` (or, absent that, ``Referer``), is not
    ``Sec-Fetch-Site: cross-site`` and presents the session's CSRF token. The token SOURCE is
    injected (``token_provider``): the session middleware supplies the session's token (and
    the pre-session token for the sign-in form); until then :func:`no_csrf_token` refuses
    every unsafe request.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web

logger = logging.getLogger(__name__)

#: Spec §3.4, verbatim. ``style-src-attr 'unsafe-inline'`` is only for the rich-text
#: editor; scripts stay ``'self'``.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; frame-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'"
)

#: Every browser feature switched off.
PERMISSIONS_POLICY = (
    "accelerometer=(), autoplay=(), camera=(), display-capture=(), encrypted-media=(), "
    "fullscreen=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), midi=(), "
    "payment=(), picture-in-picture=(), publickey-credentials-get=(), screen-wake-lock=(), "
    "usb=(), xr-spatial-tracking=()"
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": PERMISSIONS_POLICY,
}

NO_STORE = "no-store"

#: The header htmx requests carry the CSRF token in (``app.js`` sets it).
CSRF_HEADER = "X-CSRF-Token"
#: The hidden field of a plain (non-JS) form.
CSRF_FIELD = "csrf_token"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def apply_security_headers(response: web.StreamResponse) -> None:
    """Add the §3.4 headers to ``response``, keeping any the handler set itself."""
    headers = response.headers
    for name, value in SECURITY_HEADERS.items():
        headers.setdefault(name, value)
    if "Cache-Control" not in headers:
        headers["Cache-Control"] = NO_STORE


@web.middleware
async def security_headers_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """The §3.4 headers on every response, an exception's included.

    Outside the error middleware, so by the time a response arrives here every failure has
    become a page; an ``HTTPException`` that still escapes is decorated and re-raised.
    """
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        apply_security_headers(exc)
        raise
    apply_security_headers(response)
    return response


# --------------------------------------------------------------------------------------------
# Origin, Sec-Fetch-Site and CSRF
# --------------------------------------------------------------------------------------------

TokenProvider = Callable[[web.Request], Awaitable[str | None]]


async def no_csrf_token(_request: web.Request) -> str | None:
    """The default token source: there is none, so every unsafe request is refused."""
    return None


def _origin_of_url(value: str) -> str | None:
    """``scheme://host[:port]`` of a URL, lower-cased, or ``None`` when it has none."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default = {"https": 443, "http": 80}.get(parts.scheme)
    suffix = f":{port}" if port is not None and port != default else ""
    return f"{parts.scheme.lower()}://{host.lower()}{suffix}"


def request_origin(request: web.Request) -> str | None:
    """The origin the request claims: ``Origin``, else the ``Referer``'s origin.

    ``None`` when neither is usable; ``Origin: null`` (a sandboxed frame, a redirect chain) is
    never usable.
    """
    origin = request.headers.get("Origin")
    if origin is not None:
        return None if origin.strip().lower() == "null" else _origin_of_url(origin)
    referer = request.headers.get("Referer")
    return _origin_of_url(referer) if referer else None


class RequestVerifier:
    """Decides whether a state-changing request may proceed.

    ``expected_origin`` is ``PYEXCHANGE_WEB_ORIGIN`` (never taken from ``Host``);
    ``token_provider`` answers with the CSRF token the current request must present.
    """

    def __init__(self, expected_origin: str, token_provider: TokenProvider = no_csrf_token) -> None:
        self.expected_origin = expected_origin
        self.token_provider = token_provider

    def check_origin(self, request: web.Request) -> str | None:
        """``None`` when the request's Origin (or Referer) is ours and it is not cross-site;
        otherwise the reason (for a WARNING line, never shown to the client)."""
        if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return "Sec-Fetch-Site: cross-site"
        origin = request_origin(request)
        if origin is None:
            return "no usable Origin or Referer"
        if origin != self.expected_origin:
            return "Origin is not this site"
        return None

    async def check_csrf(self, request: web.Request) -> str | None:
        """``None`` when the request presents the expected token, else the reason."""
        expected = await self.token_provider(request)
        if not expected:
            return "no CSRF token to compare with"
        presented = await submitted_token(request)
        if not presented:
            return "no CSRF token presented"
        if not hmac.compare_digest(presented.encode(), expected.encode()):
            return "CSRF token mismatch"
        return None

    async def refusal(self, request: web.Request) -> str | None:
        """The reason an unsafe request is refused, or ``None`` when it may proceed."""
        if request.method in SAFE_METHODS:
            return None
        return self.check_origin(request) or await self.check_csrf(request)

    @property
    def middleware(self) -> Callable[..., Awaitable[web.StreamResponse]]:
        @web.middleware
        async def verify(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
        ) -> web.StreamResponse:
            reason = await self.refusal(request)
            if reason is not None:
                logger.warning("web request refused: %s", reason)
                raise web.HTTPForbidden
            return await handler(request)

        return verify


async def submitted_token(request: web.Request) -> str | None:
    """The CSRF token a request presents: the ``X-CSRF-Token`` header, else the hidden
    ``csrf_token`` field of a urlencoded form. Multipart bodies (uploads) must use the header:
    reading their fields would buffer the files."""
    header = request.headers.get(CSRF_HEADER)
    if header:
        return header
    if request.content_type == "application/x-www-form-urlencoded":
        form = await request.post()
        value = form.get(CSRF_FIELD)
        return value if isinstance(value, str) else None
    return None
