"""Server-side sessions, their cookies and the gate that every page goes through.

A signed-in browser holds ``__Host-pyxweb``: 32 random bytes (URL-safe base64). The database stores
only their SHA-256 (``web_session.id_hash``), so a copy of the database cannot be replayed as a
cookie. Every request loads the session and its user; it ends (row deleted, cookie cleared) when

* the user is inactive,
* the password changed (``pw_fp``, the first 16 bytes of the SHA-256 of ``user.password_hash`` at
  sign-in, no longer matches: ``pyexchange-admin set-password`` ends web sessions with no CLI
  change),
* the absolute limit passed (30 days after sign-in), or
* the session was idle for 12 hours (unless "keep me signed in").

``last_seen_at`` is written at most once a minute. A new id is made at every sign-in (no fixation).

Cookies: ``__Host-pyxweb`` (session), ``__Host-pyxpre`` (the sign-in form's CSRF nonce and
``next``; signed with a process-random key) and ``__Host-pyxpend`` (a password-verified sign-in
waiting for its two-step code: random bytes, single use, five minutes) are
``Secure; HttpOnly; SameSite=Lax; Path=/`` with no ``Domain``. Under ``PYEXCHANGE_WEB_DEV`` only,
the names have no prefix and ``Secure`` is off (the local instance and aiohttp's test client use
``http://``).

The :class:`SessionManager` owns all of it for one web app: the middleware (session -> request,
or the redirect / ``401`` + ``HX-Redirect`` for an anonymous visitor) and the CSRF token source the
Origin/CSRF verifier asks.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiohttp import web
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session
from yarl import URL

from ...accesslog import access_record
from ...config import Config
from ...store import Mailbox, User, WebPending, WebSession, WebTotp
from .dbwork import DbWork
from .prefs import SharedPrefs, shared_prefs
from .render import (
    ADMIN_LINK_KEY,
    CSRF_TOKEN_KEY,
    HX_REDIRECT,
    TIMEZONE_KEY,
    USERNAME_KEY,
    is_htmx,
    is_relative_location,
    redirect,
)
from .security import TokenProvider
from .static import STATIC_CANONICAL

logger = logging.getLogger(__name__)

IDLE_LIMIT = timedelta(hours=12)
ABSOLUTE_LIMIT = timedelta(days=30)
#: ``last_seen_at`` is rewritten only when it is at least this old.
LAST_SEEN_INTERVAL = timedelta(minutes=1)
USER_AGENT_LIMIT = 200
#: The longest ``next`` kept (the ``web_pending.next`` column is 512).
NEXT_LIMIT = 512

SIGN_IN_PATH = "/signin"
#: The second step of a two-step sign-in.
SIGN_IN_CODE_PATH = "/signin/code"
#: Where a user without two-step is sent while ``PYEXCHANGE_WEB_REQUIRE_TOTP`` is on.
TWO_STEP_SETUP_PATH = "/settings/two-step"
#: The only routes such a user can open besides the public ones: the setup page, its confirm
#: form, and sign-out.
TWO_STEP_SETUP_ROUTES: frozenset[str] = frozenset(
    {TWO_STEP_SETUP_PATH, f"{TWO_STEP_SETUP_PATH}/enable", "/signout"}
)

#: Route patterns that answer without a session. The sign-in form is one; so is the development
#: spike page (it exists only on a ``PYEXCHANGE_WEB_DEV`` instance); static files skip the session
#: entirely.
PUBLIC_ROUTES: frozenset[str] = frozenset(
    {
        STATIC_CANONICAL,
        SIGN_IN_PATH,
        SIGN_IN_CODE_PATH,
        "/dev/spike",
        "/dev/spike/ping",
        "/mail/part/{token}",
    }
)
#: Routes whose CSRF token is the pre-session one (a visitor with no session posts them).
PRE_SESSION_ROUTES: frozenset[str] = frozenset({SIGN_IN_PATH, SIGN_IN_CODE_PATH})

# --------------------------------------------------------------------------------------------
# Tokens and cookie values
# --------------------------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


def new_session_token() -> tuple[str, str]:
    """``(cookie value, id_hash)`` of a fresh session: 32 random bytes and their SHA-256."""
    raw = secrets.token_bytes(32)
    return _b64(raw), hashlib.sha256(raw).hexdigest()


def id_hash_of_cookie(value: str) -> str | None:
    """The ``id_hash`` a session cookie value stands for, or ``None`` when it is not one."""
    raw = _unb64(value) if len(value) == 43 else None
    if raw is None or len(raw) != 32:
        return None
    return hashlib.sha256(raw).hexdigest()


def password_fingerprint(password_hash: str) -> str:
    """``pw_fp``: the first 16 bytes (hex) of the SHA-256 of the stored password hash."""
    return hashlib.sha256(password_hash.encode()).digest()[:16].hex()


def csrf_token(csrf_secret: str) -> str:
    """The session's CSRF token, derived from its stored secret."""
    return hmac.new(bytes.fromhex(csrf_secret), b"pyxweb-csrf", hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class CookieNames:
    session: str
    pre: str
    #: A password-verified sign-in waiting for its code (single use, five minutes).
    pending: str
    #: ``Secure`` (and the ``__Host-`` prefix) on; off only under ``PYEXCHANGE_WEB_DEV``.
    secure: bool

    @classmethod
    def for_config(cls, config: Config) -> CookieNames:
        if config.web_dev:
            return cls("pyxweb", "pyxpre", "pyxpend", secure=False)
        return cls("__Host-pyxweb", "__Host-pyxpre", "__Host-pyxpend", secure=True)


@dataclass(frozen=True, slots=True)
class PreSession:
    """What the pre-session cookie says: a random ``nonce`` (the CSRF token is derived from it)
    and where the sign-in goes afterwards (``next``, already checked once)."""

    nonce: str
    next: str | None


class PreSessionCodec:
    """Signs and reads the pre-session cookie, and derives its CSRF token, under a process-random
    key: a restart invalidates every open sign-in form (the user just reloads the page)."""

    def __init__(self, key: bytes | None = None) -> None:
        self._key = key or secrets.token_bytes(32)

    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()

    def new_nonce(self) -> str:
        return secrets.token_hex(16)

    def encode(self, pre: PreSession) -> str:
        payload = _b64(json.dumps({"n": pre.nonce, "next": pre.next}).encode())
        return f"{payload}.{self._sign(payload)}"

    def decode(self, value: str | None) -> PreSession | None:
        if not value or "." not in value:
            return None
        payload, _, signature = value.partition(".")
        if not hmac.compare_digest(signature.encode(), self._sign(payload).encode()):
            return None
        raw = _unb64(payload)
        try:
            data = json.loads(raw) if raw is not None else None
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("n"), str):
            return None
        next_path = data.get("next")
        return PreSession(data["n"], next_path if isinstance(next_path, str) else None)

    def token(self, nonce: str) -> str:
        return hmac.new(self._key, b"pyxpre-csrf\0" + nonce.encode(), hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------------------------
# Store functions (run through DbWork)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """A loaded session and who it belongs to (plain values; safe to hand to the event loop)."""

    id_hash: str
    user_id: int
    #: ``None`` for a user without a mailbox (every web account has one).
    mailbox_id: int | None
    address: str
    display_name: str
    csrf_secret: str
    keep: bool
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    user_active: bool
    #: False once the user's password changed after this session was made.
    password_unchanged: bool
    #: The user has two-step sign-in on (a ``web_totp`` row).
    two_step: bool = False
    #: The user's zone, clock and week start (read with the session: no further query per page).
    prefs: SharedPrefs = SharedPrefs()
    #: Whether the user holds the admin role NOW (read on every request, so revoking it takes
    #: effect at once), and where this session's elevation and step-up window stand.
    is_admin: bool = False
    admin_until: datetime | None = None
    admin_absolute_until: datetime | None = None
    sudo_until: datetime | None = None

    @property
    def csrf_token(self) -> str:
        return csrf_token(self.csrf_secret)


#: The request's :class:`SessionInfo` once a valid session cookie was presented. See
#: ``render.CSRF_TOKEN_KEY`` for why the typed key is optional.
SESSION_KEY: Any = (
    web.RequestKey("pyexchangeserver.web.session", SessionInfo)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.web.session"
)


def session_problem(info: SessionInfo, now: datetime) -> str | None:
    """Why the session must end, or ``None`` when it is good."""
    if not info.user_active:
        return "the user is inactive"
    if not info.password_unchanged:
        return "the password changed"
    if now >= info.expires_at:
        return "the session expired"
    if not info.keep and now - info.last_seen_at >= IDLE_LIMIT:
        return "the session was idle too long"
    return None


@dataclass(frozen=True, slots=True)
class NewSession:
    cookie_value: str
    id_hash: str
    keep: bool
    expires_at: datetime


def _clean_agent(user_agent: str) -> str:
    return "".join(ch for ch in user_agent if ch >= " " and ch != "\x7f")[:USER_AGENT_LIMIT]


def purge_expired(session: Session, now: datetime) -> None:
    """Delete sessions past their absolute or idle limit and pending sign-ins past theirs."""
    session.execute(delete(WebSession).where(WebSession.expires_at <= now))
    session.execute(
        delete(WebSession).where(
            WebSession.keep.is_(False), WebSession.last_seen_at <= now - IDLE_LIMIT
        )
    )
    session.execute(delete(WebPending).where(WebPending.expires_at <= now))


def create_session(
    session: Session,
    *,
    user_id: int,
    password_hash: str,
    keep: bool,
    user_agent: str,
    ip: str | None,
) -> NewSession | None:
    """A new session for ``user_id`` (``None`` when the user is gone or inactive). ``password_hash``
    is the hash the sign-in verified, so a password changed in the meantime ends the session at
    its first request."""
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        return None
    now = datetime.now(UTC)
    purge_expired(session, now)
    value, id_hash = new_session_token()
    expires_at = now + ABSOLUTE_LIMIT
    session.add(
        WebSession(
            id_hash=id_hash,
            user_id=user_id,
            created_at=now,
            last_seen_at=now,
            expires_at=expires_at,
            keep=keep,
            csrf_secret=secrets.token_hex(32),
            pw_fp=password_fingerprint(password_hash),
            user_agent=_clean_agent(user_agent),
            ip=ip,
        )
    )
    return NewSession(value, id_hash, keep, expires_at)


def rotate_session(session: Session, id_hash: str) -> NewSession | None:
    """Replace the session by an exact copy under a new id and a new CSRF secret (the same
    transaction deletes the old row), so a copy of the old cookie is dead. ``None`` when there is
    no such session. Used when trust rises, as signing in makes a new id."""
    old = session.get(WebSession, id_hash)
    if old is None:
        return None
    value, new_hash = new_session_token()
    session.add(
        WebSession(
            id_hash=new_hash,
            user_id=old.user_id,
            created_at=old.created_at,
            last_seen_at=datetime.now(UTC),
            expires_at=old.expires_at,
            keep=old.keep,
            csrf_secret=secrets.token_hex(32),
            pw_fp=old.pw_fp,
            user_agent=old.user_agent,
            ip=old.ip,
            admin_until=old.admin_until,
            admin_absolute_until=old.admin_absolute_until,
            sudo_until=old.sudo_until,
        )
    )
    session.delete(old)
    session.flush()
    return NewSession(value, new_hash, old.keep, old.expires_at)


def load_session(session: Session, id_hash: str) -> SessionInfo | None:
    """The session and its user, or ``None`` when there is no such session."""
    row = session.get(WebSession, id_hash)
    if row is None:
        return None
    user = session.get(User, row.user_id)
    if user is None:
        return None
    mailbox_id = session.scalar(select(Mailbox.id).where(Mailbox.owner_user_id == user.id))
    two_step = session.scalar(select(WebTotp.user_id).where(WebTotp.user_id == user.id)) is not None
    return SessionInfo(
        id_hash=row.id_hash,
        user_id=user.id,
        mailbox_id=mailbox_id,
        address=user.primary_address,
        display_name=user.display_name,
        csrf_secret=row.csrf_secret,
        keep=row.keep,
        created_at=row.created_at,
        last_seen_at=row.last_seen_at,
        expires_at=row.expires_at,
        user_active=user.is_active,
        password_unchanged=hmac.compare_digest(
            row.pw_fp.encode(), password_fingerprint(user.password_hash).encode()
        ),
        two_step=two_step,
        prefs=shared_prefs(session, user.id),
        is_admin=bool(user.is_admin),
        admin_until=row.admin_until,
        admin_absolute_until=row.admin_absolute_until,
        sudo_until=row.sudo_until,
    )


def touch_session(session: Session, id_hash: str) -> None:
    session.execute(
        update(WebSession)
        .where(WebSession.id_hash == id_hash)
        .values(last_seen_at=datetime.now(UTC))
    )


def delete_session(session: Session, id_hash: str) -> None:
    session.execute(delete(WebSession).where(WebSession.id_hash == id_hash))


def delete_pending(session: Session, id_hash: str) -> None:
    session.execute(delete(WebPending).where(WebPending.id_hash == id_hash))


@dataclass(frozen=True, slots=True)
class BrowserRow:
    """One line of Settings -> Signed-in browsers."""

    id_hash: str
    user_agent: str
    ip: str | None
    created_at: datetime
    last_seen_at: datetime
    keep: bool


def list_browsers(session: Session, user_id: int) -> list[BrowserRow]:
    """The user's live sessions, most recently used first."""
    now = datetime.now(UTC)
    rows = session.scalars(
        select(WebSession)
        .where(WebSession.user_id == user_id, WebSession.expires_at > now)
        .order_by(WebSession.last_seen_at.desc(), WebSession.id_hash)
    ).all()
    return [
        BrowserRow(r.id_hash, r.user_agent, r.ip, r.created_at, r.last_seen_at, r.keep)
        for r in rows
        if r.keep or now - r.last_seen_at < IDLE_LIMIT
    ]


def delete_user_session(session: Session, user_id: int, id_hash: str) -> bool:
    """End one of the user's own sessions (never anyone else's); True when one was ended."""
    result = session.execute(
        delete(WebSession).where(WebSession.user_id == user_id, WebSession.id_hash == id_hash)
    )
    return bool(getattr(result, "rowcount", 0))


def delete_other_sessions(session: Session, user_id: int, keep_id_hash: str) -> int:
    """End every session of the user except ``keep_id_hash``; the number ended."""
    result = session.execute(
        delete(WebSession).where(WebSession.user_id == user_id, WebSession.id_hash != keep_id_hash)
    )
    return int(getattr(result, "rowcount", 0))


# --------------------------------------------------------------------------------------------
# ``next``: where a sign-in goes afterwards
# --------------------------------------------------------------------------------------------


def next_path(app: web.Application, value: str | None) -> str | None:
    """``value`` when it is a safe place to send a signed-in user, else ``None``.

    It must start with ``/`` and then a character that is not ``/`` or ``\\`` (browsers read ``/\\``
    as ``//``), hold no control character, and its path must be a route of this app that answers
    GET and is not public (not the sign-in page itself, not a static file). Queries are kept.
    """
    if not value or len(value) > NEXT_LIMIT or len(value) < 2:
        return None
    if value[0] != "/" or value[1] in "/\\" or not is_relative_location(value):
        return None
    try:
        path = URL(value).path
    except ValueError:
        return None
    for resource in app.router.resources():
        if resource.canonical in PUBLIC_ROUTES:
            continue
        if not any(route.method in ("GET", "*") for route in resource):
            continue
        info = resource.get_info()
        if "path" in info and info["path"] == path:
            return value
        pattern = info.get("pattern")
        if pattern is not None and pattern.fullmatch(path):
            return value
    return None


# --------------------------------------------------------------------------------------------
# The manager: cookies, the middleware and the CSRF token source
# --------------------------------------------------------------------------------------------

#: The ``Vary`` value the render helpers use on every page; repeated on the redirects below.
_VARY = "HX-Request, HX-History-Restore-Request"


class SessionManager:
    """Everything session-shaped for one web app (see the module docstring)."""

    def __init__(
        self,
        dbwork: DbWork,
        config: Config,
        *,
        codec: PreSessionCodec | None = None,
    ) -> None:
        self.dbwork = dbwork
        self.names = CookieNames.for_config(config)
        self.require_two_step = config.web_require_totp
        self.codec = codec or PreSessionCodec()

    # -- cookies ---------------------------------------------------------------------------

    def set_session_cookie(self, response: web.StreamResponse, new: NewSession) -> None:
        response.set_cookie(
            self.names.session,
            new.cookie_value,
            max_age=int(ABSOLUTE_LIMIT.total_seconds()) if new.keep else None,
            path="/",
            secure=self.names.secure,
            httponly=True,
            samesite="Lax",
        )

    def set_pending_cookie(self, response: web.StreamResponse, value: str, max_age: int) -> None:
        response.set_cookie(
            self.names.pending,
            value,
            max_age=max_age,
            path="/",
            secure=self.names.secure,
            httponly=True,
            samesite="Lax",
        )

    def pending_id_hash(self, request: web.Request) -> str | None:
        """The ``web_pending.id_hash`` the request's pending cookie stands for, if it is one."""
        value = request.cookies.get(self.names.pending)
        return id_hash_of_cookie(value) if value else None

    def set_pre_cookie(self, response: web.StreamResponse, pre: PreSession) -> None:
        response.set_cookie(
            self.names.pre,
            self.codec.encode(pre),
            max_age=3600,
            path="/",
            secure=self.names.secure,
            httponly=True,
            samesite="Lax",
        )

    def clear_cookie(self, response: web.StreamResponse, name: str) -> None:
        response.del_cookie(name, path="/", secure=self.names.secure, httponly=True, samesite="Lax")

    def pre_session(self, request: web.Request) -> PreSession | None:
        return self.codec.decode(request.cookies.get(self.names.pre))

    # -- CSRF ------------------------------------------------------------------------------

    @property
    def csrf_token_provider(self) -> TokenProvider:
        async def provide(request: web.Request) -> str | None:
            resource = request.match_info.route.resource
            if resource is not None and resource.canonical in PRE_SESSION_ROUTES:
                pre = self.pre_session(request)
                return self.codec.token(pre.nonce) if pre else None
            info = request.get(SESSION_KEY)
            return info.csrf_token if isinstance(info, SessionInfo) else None

        return provide

    # -- the middleware --------------------------------------------------------------------

    async def _load(self, request: web.Request) -> tuple[SessionInfo | None, bool]:
        """``(session, stale)``: the valid session for the request's cookie, and whether a cookie
        was presented that no longer stands for one (it is then cleared)."""
        cookie = request.cookies.get(self.names.session)
        if not cookie:
            return None, False
        id_hash = id_hash_of_cookie(cookie)
        if id_hash is None:
            return None, True
        info = await self.dbwork.read(load_session, id_hash, key=id_hash)
        if info is None:
            return None, True
        now = datetime.now(UTC)
        problem = session_problem(info, now)
        if problem is not None:
            logger.info("web session ended: %s", problem)
            await self.dbwork.write(delete_session, id_hash, key=id_hash)
            return None, True
        if now - info.last_seen_at >= LAST_SEEN_INTERVAL:
            await self.dbwork.write(touch_session, id_hash, key=id_hash)
        return info, False

    def _anonymous(self, request: web.Request) -> web.Response:
        """What a visitor without a session gets for a page that needs one: a ``303`` to the sign-in
        page (a GET remembers where it was going), or for htmx ``401`` + ``HX-Redirect``."""
        if is_htmx(request):
            return web.Response(status=401, headers={HX_REDIRECT: SIGN_IN_PATH, "Vary": _VARY})
        location = SIGN_IN_PATH
        if request.method in ("GET", "HEAD"):
            wanted = next_path(request.app, request.path_qs)
            if wanted is not None:
                location = f"{SIGN_IN_PATH}?next={quote(wanted, safe='')}"
        return web.Response(status=303, headers={"Location": location, "Vary": _VARY})

    @property
    def middleware(self) -> Callable[..., Awaitable[web.StreamResponse]]:
        @web.middleware
        async def gate(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
        ) -> web.StreamResponse:
            resource = request.match_info.route.resource
            canonical = resource.canonical if resource is not None else None
            if canonical == STATIC_CANONICAL:
                return await handler(request)
            info, stale = await self._load(request)
            if info is not None:
                request[SESSION_KEY] = info
                request[CSRF_TOKEN_KEY] = info.csrf_token
                request[USERNAME_KEY] = info.address
                request[TIMEZONE_KEY] = info.prefs.timezone
                request[ADMIN_LINK_KEY] = info.is_admin
                access_record(request).user = info.address
            if (
                info is not None
                and self.require_two_step
                and not info.two_step
                and resource is not None
                and canonical not in PUBLIC_ROUTES
                and canonical not in TWO_STEP_SETUP_ROUTES
            ):
                response = redirect(request, TWO_STEP_SETUP_PATH)
            elif resource is None or canonical in PUBLIC_ROUTES or info is not None:
                response = await handler(request)
            else:
                response = self._anonymous(request)
            if stale and self.names.session not in response.cookies:  # not one a handler just set
                self.clear_cookie(response, self.names.session)
            return response

        return gate


def session_of(request: web.Request) -> SessionInfo:
    """The signed-in session of a request on a page that needs one (the gate guarantees it)."""
    info = request.get(SESSION_KEY)
    if not isinstance(info, SessionInfo):
        raise web.HTTPUnauthorized
    return info


def request_prefs(request: web.Request) -> SharedPrefs:
    """The signed-in user's shared preferences (zone, clock, week start), read with the session
    at the start of the request: no database call of its own."""
    return session_of(request).prefs


def request_zone(request: web.Request) -> ZoneInfo:
    """The signed-in user's time zone for this request (Europe/London until they have one)."""
    return request_prefs(request).zone
