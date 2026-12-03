"""The setup application: its own session cookie, CSRF, Origin == Host, rate-limited token tries.

Every route except the token page and the static files needs a session, and a session is made
only by entering the live token (:mod:`pyexchangeserver.setup.token`). Without one every address
answers the token page. After finish (:attr:`SetupContext.finished`) every address answers 404:
the routes are gone, and a replayed cookie finds nothing.

Middleware order, outermost first: finished gate, security headers (the webmail's), error pages
that leak nothing, the session gate, the Origin / CSRF verifier.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web
from htpy import Node
from sqlalchemy.orm import Session, sessionmaker

from ..adminops.acme import ChallengeResponder
from ..adminops.dnscheck import DnsChecker
from ..adminops.helperclient import HelperClient
from ..config import Config
from ..store import session_scope
from ..web.core.render import html_response
from ..web.core.security import CSRF_FIELD, CSRF_HEADER, SAFE_METHODS, security_headers_middleware
from ..web.core.static import STATIC_ROUTE, default_static
from . import state, token
from .preflight import Probes
from .views import error_page, page_response, token_page

log = logging.getLogger(__name__)

COOKIE = "pyx_setup"
SESSION_MAX_SECONDS = 2 * 3600
SESSION_IDLE_SECONDS = 30 * 60
MAX_FORM_BYTES = 32 * 1024

#: Wrong token tries. The token has 256 bits, so no block is needed and none is made (a block
#: locked the operator out of the wizard). A wrong try is answered after a delay that
#: grows with the wrong tries of the same address (an IPv6 address counts as its /64) in the window.
FREE_TRIES = 3
FIRST_DELAY = 0.5
MAX_DELAY = 8.0
WINDOW_SECONDS = 600.0
MAX_ADDRESSES = 4096


def _key(ip: str) -> str:
    """The address a failure counts against: the IPv4 address, or the IPv6 /64."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return "?"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return str(addr)


class TryLimiter:
    """A sliding window of wrong token tries per address; it only ever says how long to wait."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        window: float = WINDOW_SECONDS,
    ) -> None:
        self._clock = clock
        self._window = window
        self._by_key: dict[str, deque[float]] = {}

    def _recent(self, key: str, now: float) -> deque[float]:
        q = self._by_key.get(key)
        if q is None:
            return deque()
        while q and now - q[0] > self._window:
            q.popleft()
        return q

    def failed(self, ip: str) -> None:
        now = self._clock()
        key = _key(ip)
        self._by_key.setdefault(key, deque()).append(now)
        if len(self._by_key) > MAX_ADDRESSES:  # many addresses cannot grow this forever
            self._by_key = {
                k: v for k, v in self._by_key.items() if v and now - v[-1] <= self._window
            }
            if len(self._by_key) > MAX_ADDRESSES:
                oldest = sorted(self._by_key, key=lambda k: self._by_key[k][-1])
                for k in oldest[: len(self._by_key) - MAX_ADDRESSES + 1]:
                    del self._by_key[k]
        q = self._by_key.get(key)
        if q is not None and len(q) > 256:  # one address cannot grow its own list either
            while len(q) > 256:
                q.popleft()

    def delay(self, ip: str) -> float:
        """Seconds to hold back the answer to a wrong try from ``ip`` (0 for the first few)."""
        n = len(self._recent(_key(ip), self._clock()))
        if n <= FREE_TRIES:
            return 0.0
        return min(MAX_DELAY, FIRST_DELAY * 2 ** (n - FREE_TRIES - 1))

    def size(self) -> int:
        return len(self._by_key)


@dataclass
class SetupSession:
    csrf: str
    created: float
    last: float
    data: dict[str, Any] = field(default_factory=dict)  # per-session scratch (never persisted)


class SetupSessions:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._by_hash: dict[str, SetupSession] = {}

    @staticmethod
    def _key(cookie: str) -> str:
        return hashlib.sha256(cookie.encode("utf-8", "replace")).hexdigest()

    def create(self) -> tuple[str, SetupSession]:
        cookie = secrets.token_urlsafe(32)
        now = self._clock()
        session = SetupSession(csrf=secrets.token_urlsafe(32), created=now, last=now)
        self._by_hash[self._key(cookie)] = session
        return cookie, session

    def get(self, cookie: str | None) -> SetupSession | None:
        if not cookie or len(cookie) > 128:
            return None
        key = self._key(cookie)
        session = self._by_hash.get(key)
        if session is None:
            return None
        now = self._clock()
        if now - session.created > SESSION_MAX_SECONDS or now - session.last > SESSION_IDLE_SECONDS:
            del self._by_hash[key]
            return None
        session.last = now
        return session

    def clear(self) -> None:
        self._by_hash.clear()


@dataclass
class SetupContext:
    """Everything the handlers share; tests replace the seams."""

    config: Config
    factory: sessionmaker[Session]
    checker: DnsChecker
    probes: Probes = field(default_factory=Probes)
    helper: Callable[[], HelperClient] = lambda: HelperClient()
    responder: ChallengeResponder = field(default_factory=ChallengeResponder)
    sessions: SetupSessions = field(default_factory=SetupSessions)
    limiter: TryLimiter = field(default_factory=TryLimiter)
    #: waits out a wrong try's delay; tests replace it
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    finished: bool = False
    acme_listener: bool = True  # False when port 80 could not be bound
    #: issue the certificate: (names, contact email) -> None, or raise AcmeError. Replaced in tests.
    issue: Callable[[list[str], str | None], Awaitable[None]] | None = None
    tls_task: dict[str, Any] = field(default_factory=dict)
    preflight_cache: dict[str, Any] = field(default_factory=dict)
    exit_delay: float = 1.5


CTX_KEY = web.AppKey("setup_context", SetupContext)
SESSION_KEY = web.RequestKey("setup_session", SetupSession)

PUBLIC_PATHS = ("/",)


def request_ip(request: web.Request) -> str:
    return request.remote or "?"


def host_origin(request: web.Request) -> str | None:
    """``https://<Host>`` as sent, lower-cased; ``None`` without a usable Host."""
    host = request.headers.get("Host", "").strip().lower()
    if not host or any(c in host for c in "/\\@ \t\r\n"):
        return None
    return f"https://{host}"


def origin_matches_host(request: web.Request) -> bool:
    """The ``Origin`` header names exactly the origin this request was addressed to."""
    origin = request.headers.get("Origin", "").strip()
    if not origin or origin.lower() == "null":
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        return False
    expected = host_origin(request)
    return expected is not None and f"{parts.scheme}://{parts.netloc}".lower() == expected


@web.middleware
async def finished_gate(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    if request.app[CTX_KEY].finished:
        return web.Response(status=404, text="Not found", content_type="text/plain")
    return await handler(request)


@web.middleware
async def error_pages(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPRedirection:
        raise
    except web.HTTPException as exc:
        return error_page(exc.status)
    except ConnectionResetError:
        raise
    except Exception:
        log.exception("setup: a request failed")  # the traceback never reaches the client
        return error_page(500)


@web.middleware
async def session_gate(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    ctx = request.app[CTX_KEY]
    path = request.path
    public = (
        path == "/"
        or (path == "/token" and request.method == "POST")
        or path.startswith("/static/")
    )
    session = ctx.sessions.get(request.cookies.get(COOKIE))
    if session is not None:
        request[SESSION_KEY] = session
    elif not public:
        return token_page(ctx.config, status=401)
    return await handler(request)


@web.middleware
async def verifier(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    if request.method in SAFE_METHODS:
        return await handler(request)
    if not origin_matches_host(request) or request.headers.get("Sec-Fetch-Site") == "cross-site":
        return error_page(403)
    session = request.get(SESSION_KEY)
    if session is None:
        return await handler(request)  # only the token form gets here without a session
    presented = request.headers.get(CSRF_HEADER, "")
    if not presented and request.content_type in (
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    ):
        form = await request.post()
        value = form.get(CSRF_FIELD, "")
        presented = value if isinstance(value, str) else ""
    if not hmac.compare_digest(presented.encode(), session.csrf.encode()):
        return error_page(403)
    return await handler(request)


async def token_submit(request: web.Request) -> web.StreamResponse:
    """The only way to a session: the live token. It is judged first, so the right one always
    passes; a wrong one is answered after a delay that grows with that address's wrong tries."""
    ctx = request.app[CTX_KEY]
    ip = request_ip(request)
    form = await request.post()
    presented = form.get("token", "")
    ok = isinstance(presented, str) and token.redeem(ctx.factory, presented.strip())
    if not ok:
        ctx.limiter.failed(ip)
        wait = ctx.limiter.delay(ip)
        if wait:
            await ctx.sleep(wait)
        log.warning("setup: a wrong or expired token was entered from %s", ip)
        return token_page(ctx.config, status=401, message="That token is not right or has expired.")
    cookie, _session = ctx.sessions.create()
    response = web.HTTPSeeOther("/")
    response.set_cookie(
        COOKIE,
        cookie,
        httponly=True,
        secure=True,
        samesite="Strict",
        path="/",
        max_age=SESSION_MAX_SECONDS,
    )
    log.info("setup: signed in from %s", ip)
    raise response


def build_app(ctx: SetupContext) -> web.Application:
    from .steps import add_step_routes

    app = web.Application(
        client_max_size=MAX_FORM_BYTES,
        middlewares=[
            finished_gate,
            security_headers_middleware,
            error_pages,
            session_gate,
            verifier,
        ],
    )
    app[CTX_KEY] = ctx
    app.router.add_get(STATIC_ROUTE, default_static().handle)
    app.router.add_post("/token", token_submit)
    add_step_routes(app)
    return app


def render(
    request: web.Request, title: str, body: Node, *, current: str = "", status: int = 200
) -> web.Response:
    ctx = request.app[CTX_KEY]
    session = request.get(SESSION_KEY)
    with session_scope(ctx.factory) as db:
        done = state.done_steps(db)
    return page_response(
        title,
        body,
        csrf=session.csrf if session else None,
        current=current,
        done=done,
        status=status,
    )


__all__ = ["CTX_KEY", "SESSION_KEY", "SetupContext", "build_app", "html_response"]
