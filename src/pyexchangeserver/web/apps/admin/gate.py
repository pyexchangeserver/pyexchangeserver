"""The gate in front of everything under ``/admin``. All of it is in this file.

**Deny by default.** :meth:`AdminGate.middleware` runs for every request whose path (decoded, raw,
or as the router resolved it) is ``/admin`` or below it. Whoever is not an admin RIGHT NOW (the
role is read with the session on every request) gets exactly the 404 of an unknown route; so does
whoever is outside the allow-list. A route cannot opt out: the test that walks the router fails on
any ``/admin`` route a non-admin session can reach.

**Elevation.** A webmail session gives no admin access. ``/admin/elevate`` takes the mailbox
password AND a fresh two-step code (through :meth:`SignIn.guarded_check`, ``check_credentials`` and
``check_code``, so the shared limiter and the per-account guessing budget apply) and opens
``web_session.admin_until`` (30 minutes idle, sliding) inside ``admin_absolute_until`` (8 hours).
An account without two-step is sent to set it up, whatever ``PYEXCHANGE_WEB_REQUIRE_TOTP`` says.

**Rotation.** A good elevation or step-up moves the session to a new id and CSRF secret
(old row deleted in the same transaction, new cookie in the redirect): a copy of the cookie made
at webmail trust is dead. Other tabs of that browser need a reload (their page token is old).

**Idle window.** An admin request slides ``admin_until`` (30 minutes) unless its route is marked
:func:`polled`: a page that asks for a fragment on a timer does not keep the elevation alive.

**Step-up.** :func:`sensitive` guards a handler that changes state: it needs ``sudo_until`` (5
minutes, opened by elevation or by repeating password and code at ``/admin/confirm``).

**Session end.** Signing out, a password change (``pw_fp``) and losing the role end it: the first
two delete the session, the third is the role re-read above.

**Headers.** Every admin response is ``no-store`` and carries a stricter policy than webmail's
(``frame-src 'none'``, no ``style-src-attr``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote

from aiohttp import web
from yarl import URL

from ....accesslog import access_record
from ....adminops.allowlist import contains, effective_networks
from ....config import Config
from ....httpguard import (
    HttpAuthGuard,
    SignInBlockedError,
    SignInRefusedError,
)
from ...core.auth import SignIn, SignInBusyError
from ...core.dbwork import DbWork
from ...core.render import Page, redirect, render_page
from ...core.security import CONTENT_SECURITY_POLICY, NO_STORE
from ...core.sessions import SESSION_KEY, SessionInfo, next_path
from . import model
from .model import IDLE_LIMIT, SLIDE_INTERVAL, StepKind, StepOutcome
from .views import (
    APP,
    FAILED_MESSAGE,
    LOCKED_MESSAGE,
    NO_TWO_STEP_MESSAGE,
    TITLE_CONFIRM,
    TITLE_ELEVATE,
    confirm_content,
    elevate_content,
)

logger = logging.getLogger(__name__)

ADMIN_PREFIX = "/admin"
ELEVATE_PATH = "/admin/elevate"
CONFIRM_PATH = "/admin/confirm"
LEAVE_PATH = "/admin/leave"
HOME_PATH = "/admin"
#: Never a place a successful elevation or step-up leads on to.
_STEP_PATHS = (ELEVATE_PATH, CONFIRM_PATH, LEAVE_PATH)
MAX_CODE = 64
MAX_PASSWORD = 1024
#: How long the allow-list is trusted before it is read again.
ALLOW_LIST_CACHE_SECONDS = 5.0

#: The webmail policy with the two things admin does not need taken out.
ADMIN_CSP = CONTENT_SECURITY_POLICY.replace("frame-src 'self'", "frame-src 'none'").replace(
    " style-src-attr 'unsafe-inline';", ""
)
assert "frame-src 'none'" in ADMIN_CSP and "style-src-attr" not in ADMIN_CSP


@dataclass(frozen=True, slots=True)
class AdminState:
    """What the gate learned about this request, for the handlers and :func:`sensitive`."""

    info: SessionInfo
    #: The step-up window is open.
    sudo: bool
    ip: str


ADMIN_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.admin", AdminState)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.admin"
)


def admin_state(request: web.Request) -> AdminState:
    """The state the gate left; 404 when the request did not come through it."""
    state = request.get(ADMIN_KEY)
    if not isinstance(state, AdminState):
        raise web.HTTPNotFound
    return state


def is_admin_path(path: str) -> bool:
    return path == ADMIN_PREFIX or path.startswith(ADMIN_PREFIX + "/")


def _gated(request: web.Request) -> bool:
    """Whether the request is under ``/admin`` by ANY reading of its path."""
    candidates = [request.path, unquote(request.raw_path.split("?", 1)[0])]
    resource = request.match_info.route.resource
    if resource is not None:
        candidates.append(resource.canonical)
    return any(is_admin_path(c) for c in candidates)


def _text(value: object, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def harden(response: web.StreamResponse) -> None:
    response.headers["Cache-Control"] = NO_STORE
    response.headers["Content-Security-Policy"] = ADMIN_CSP


def _utcnow() -> datetime:
    return datetime.now(UTC)


Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def sensitive(handler: Handler) -> Handler:
    """Guard a handler that changes state with the step-up window.

    Without it the request goes to ``/admin/confirm`` with ``next`` set to the page the action
    came from (the GET page: the admin repeats the action there). Fails closed: a request that did
    not come through the gate is a 404.
    """

    async def guarded(request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not state.sudo:
            return redirect(request, f"{CONFIRM_PATH}?next={quote(_back_page(request), safe='')}")
        return await handler(request)

    guarded.__name__ = getattr(handler, "__name__", "guarded")
    guarded.__doc__ = handler.__doc__
    return guarded


#: The attribute :func:`polled` sets on a handler. The gate reads it from the ROUTE that matched,
#: never from anything the client sends.
POLLED_ATTR = "admin_polled"


def polled(handler: Handler) -> Handler:
    """Mark a GET handler that a page asks for again on a timer (``hx-trigger="every ..."``).
    Such a request proves a tab is open, not that anyone is there, so it does not slide the idle
    window: a forgotten tab cannot keep an elevation alive."""

    async def marked(request: web.Request) -> web.StreamResponse:
        return await handler(request)

    marked.__name__ = getattr(handler, "__name__", "marked")
    marked.__doc__ = handler.__doc__
    setattr(marked, POLLED_ATTR, True)
    return marked


def is_polled(request: web.Request) -> bool:
    return bool(getattr(request.match_info.route.handler, POLLED_ATTR, False))


def _back_page(request: web.Request) -> str:
    """The GET page to return to after a step-up: this one for a GET; for a POST the page that
    sent it (its same-origin ``Referer`` path, if that is a real GET page), else the admin home."""
    if request.method in ("GET", "HEAD"):
        return next_path(request.app, request.path_qs) or HOME_PATH
    referer = request.headers.get("Referer", "")
    if referer:
        try:
            parts = URL(referer)
        except ValueError:
            return HOME_PATH
        candidate = parts.raw_path + (
            f"?{parts.raw_query_string}" if parts.raw_query_string else ""
        )
        wanted = next_path(request.app, candidate)
        if wanted is not None and is_admin_path(URL(wanted).path):
            return wanted
    return HOME_PATH


class AdminGate:
    """The middleware and the elevation handlers of one web app."""

    def __init__(
        self,
        dbwork: DbWork,
        config: Config,
        guard: HttpAuthGuard,
        signin: SignIn,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.dbwork = dbwork
        self.config = config
        self.guard = guard
        self.signin = signin
        self.clock = clock
        self._allow_cache: tuple[float, tuple[str, ...]] | None = None

    # -- who is asking ---------------------------------------------------------------------

    def client_ip(self, request: web.Request) -> str:
        """The address the client really has: behind the trusted proxy, the one the limiter keys
        on (``""`` when the forwarded header is unusable: nothing then matches an allow-list); with
        no proxy configured, the socket's own peer."""
        if self.guard.enabled:
            return self.guard.client_address(request) or ""
        return request.remote or ""

    # -- the middleware --------------------------------------------------------------------

    @property
    def middleware(self) -> Callable[..., Awaitable[web.StreamResponse]]:
        @web.middleware
        async def gate(request: web.Request, handler: Handler) -> web.StreamResponse:
            if not _gated(request):
                return await handler(request)
            info = request.get(SESSION_KEY)
            if not isinstance(info, SessionInfo) or not info.is_admin or not info.user_active:
                raise web.HTTPNotFound  # the 404 of an unknown route, whoever asks
            if not await self.allowed(request):
                raise web.HTTPNotFound
            now = _utcnow()
            resource = request.match_info.route.resource
            canonical = resource.canonical if resource is not None else ""
            elevated = (
                info.admin_until is not None
                and info.admin_absolute_until is not None
                and info.admin_until > now
                and info.admin_absolute_until > now
            )
            if not elevated and canonical != ELEVATE_PATH:
                if resource is None:
                    raise web.HTTPNotFound
                return self._to_elevate(request)
            if (
                elevated
                and not is_polled(request)
                and info.admin_until is not None
                and info.admin_until - now < IDLE_LIMIT - SLIDE_INTERVAL
            ):
                await self.dbwork.write(model.slide, info.id_hash, key=info.id_hash)
            sudo = elevated and info.sudo_until is not None and info.sudo_until > now
            request[ADMIN_KEY] = AdminState(info, sudo, self.client_ip(request))
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                harden(exc)
                raise
            harden(response)
            return response

        return gate

    async def allowed(self, request: web.Request) -> bool:
        """The allow-list: re-read from the settings table (a short cache, no restart), judged
        against the proxy-aware client address. Outside it the answer is the plain 404."""
        networks = await self._allow_list()
        return contains(networks, self.client_ip(request))

    async def _allow_list(self) -> tuple[str, ...]:
        now = self.clock()
        cached = self._allow_cache
        if cached is not None and now - cached[0] < ALLOW_LIST_CACHE_SECONDS:
            return cached[1]
        networks = await self.dbwork.read(effective_networks, self.config, key="admin-allow-list")
        self._allow_cache = (now, networks)
        return networks

    def forget_allow_list(self) -> None:
        """Drop the cached list (the settings panel calls it after saving a new one)."""
        self._allow_cache = None

    def _to_elevate(self, request: web.Request) -> web.StreamResponse:
        wanted = None
        if request.method in ("GET", "HEAD"):
            wanted = next_path(request.app, request.path_qs)
        location = ELEVATE_PATH
        if wanted is not None and not wanted.startswith(_STEP_PATHS):
            location = f"{ELEVATE_PATH}?next={quote(wanted, safe='')}"
        response = redirect(request, location)
        harden(response)
        return response

    # -- the pages -------------------------------------------------------------------------

    def _page(
        self, request: web.Request, title: str, content: Any, status: int = 200
    ) -> web.Response:
        response = render_page(request, Page(title=title, content=content, app=APP), status=status)
        harden(response)
        return response

    def _wanted(self, request: web.Request, value: object) -> str:
        """Where a finished step leads: ``next`` only when it is a real local GET page under
        ``/admin`` (and not a step page itself), else the admin home."""
        wanted = next_path(request.app, value if isinstance(value, str) else None)
        if wanted is None or not is_admin_path(wanted) or wanted.startswith(_STEP_PATHS):
            return HOME_PATH
        return wanted

    async def get_elevate(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        wanted = self._wanted(request, request.query.get("next"))
        if state.info.admin_until is not None and state.info.admin_until > _utcnow():
            return redirect(request, wanted)  # already in
        return self._page(
            request,
            TITLE_ELEVATE,
            elevate_content(
                csrf_token=state.info.csrf_token,
                wanted=wanted,
                setup_link=not state.info.two_step,
                error=None if state.info.two_step else NO_TWO_STEP_MESSAGE,
            ),
            status=200 if state.info.two_step else 422,
        )

    async def get_confirm(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        wanted = self._wanted(request, request.query.get("next"))
        return self._page(
            request,
            TITLE_CONFIRM,
            confirm_content(csrf_token=state.info.csrf_token, wanted=wanted),
        )

    async def post_elevate(self, request: web.Request) -> web.StreamResponse:
        return await self._step(request, StepKind.ELEVATE)

    async def post_confirm(self, request: web.Request) -> web.StreamResponse:
        return await self._step(request, StepKind.STEP_UP)

    async def post_leave(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        await self.dbwork.write(
            model.leave, state.info.id_hash, state.info.user_id, state.ip, key=state.info.id_hash
        )
        return redirect(request, "/")

    async def _step(self, request: web.Request, kind: StepKind) -> web.StreamResponse:
        """Password then code, for an elevation or a step-up."""
        state = admin_state(request)
        info = state.info
        form = await request.post()
        password = _text(form.get("password"), MAX_PASSWORD + 1)
        code = _text(form.get("code"), MAX_CODE)
        wanted = self._wanted(request, form.get("next"))
        agent = request.headers.get("User-Agent", "")
        record = access_record(request)

        def render_failure(message: str, status: int) -> web.StreamResponse:
            if kind is StepKind.ELEVATE:
                content = elevate_content(csrf_token=info.csrf_token, wanted=wanted, error=message)
                return self._page(request, TITLE_ELEVATE, content, status=status)
            content = confirm_content(csrf_token=info.csrf_token, wanted=wanted, error=message)
            return self._page(request, TITLE_CONFIRM, content, status=status)

        async def refuse(reason: str) -> web.StreamResponse:
            await self.dbwork.write(
                model.refuse,
                user_id=info.user_id,
                kind=kind,
                ip=state.ip,
                user_agent=agent,
                reason=reason,
                key=info.id_hash,
            )
            return render_failure(FAILED_MESSAGE, 401)

        if not info.two_step:
            return render_failure(NO_TWO_STEP_MESSAGE, 422)
        try:
            async with self.signin.guarded_check(request, record, info.address, password):
                candidate = await self.signin.check_credentials(info.address, password)
                if candidate.user_id != info.user_id:
                    raise SignInRefusedError("not this session's account")
        except SignInBlockedError:
            logger.warning("admin %s refused: the client address is blocked", kind.value)
            return await refuse("address blocked")
        except SignInBusyError:
            logger.warning("admin %s refused: too many checks at once", kind.value)
            return await refuse("too many checks")
        except SignInRefusedError:
            return await refuse("wrong password")
        outcome, rotated = await self.dbwork.write(
            model.second_factor,
            id_hash=info.id_hash,
            user_id=info.user_id,
            code=code,
            kind=kind,
            ip=state.ip,
            user_agent=agent,
            key=info.id_hash,
        )
        if outcome is StepOutcome.OK:
            self.guard.record_credentials_success(request, record, info.address)
            response = redirect(request, wanted)
            if rotated is not None:  # a new id: the old cookie is dead
                self.signin.sessions.set_session_cookie(response, rotated)
            return response
        if outcome is StepOutcome.LOCKED:
            return render_failure(LOCKED_MESSAGE, 429)
        if outcome is StepOutcome.NO_TWO_STEP:
            return render_failure(NO_TWO_STEP_MESSAGE, 422)
        if outcome is StepOutcome.GONE:
            raise web.HTTPNotFound
        return render_failure(FAILED_MESSAGE, 401)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(ELEVATE_PATH, self.get_elevate),
            web.post(ELEVATE_PATH, self.post_elevate),
            web.get(CONFIRM_PATH, self.get_confirm),
            web.post(CONFIRM_PATH, self.post_confirm),
            web.post(LEAVE_PATH, self.post_leave),
        ]


__all__ = [
    "ADMIN_CSP",
    "ADMIN_KEY",
    "AdminGate",
    "AdminState",
    "admin_state",
    "is_admin_path",
    "is_polled",
    "polled",
    "sensitive",
]
