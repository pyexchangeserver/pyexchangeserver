"""HTTP Basic authentication for the EAS endpoint.

Basic over TLS is the single auth mechanism the target clients use. Because Basic
sends credentials on *every* request and iOS re-issues Ping/Sync frequently, a
verified-credential cache avoids an argon2 verification per request (a real CPU
trap under Ping storms). The cache is keyed by (username, sha256(password)) so
plaintext passwords are never stored, with a size cap and TTL. An entry also records
a digest of the stored password hash it was verified against and counts only while
that is still the stored hash, so a changed password takes effect at the next
request, not when the TTL runs out.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..security import dummy_hash, verify_password
from ..store import User, app_passwords, session_scope
from ..store.models import WebTotp

#: Password checks at once; the web's own bound is web.core.auth.MAX_CONCURRENT_VERIFICATIONS.
MAX_CONCURRENT_VERIFICATIONS = 2
_VERIFICATIONS = threading.BoundedSemaphore(MAX_CONCURRENT_VERIFICATIONS)


class AuthError(Exception):
    """Authentication failed (maps to HTTP 401)."""


#: Threads of the pool that sign-in checks run in (see :func:`run_signin`), and so the most checks
#: that may be in flight at once. Two of them verify a password at a time
#: (:data:`MAX_CONCURRENT_VERIFICATIONS`); the others wait for their turn at that bound or read the
#: database.
SIGNIN_THREADS = 12
_signin_pool: ThreadPoolExecutor | None = None
_signins_in_flight = 0


class SigninBusyError(Exception):
    """Too many sign-in checks are in flight (not an :class:`AuthError`: nothing is wrong with the
    credentials, so the failed-login limiter does not count it). The handler answers 503."""


async def run_signin[T](work: Callable[..., T], *args: object, shed: bool = True) -> T:
    """``work(*args)`` in a thread of the sign-in pool, in the caller's context variables.

    A password check waits for one of the two argon2 slots (:data:`_VERIFICATIONS`) inside its
    thread, and the checks of different client addresses are not serialised, so with the checks on
    the default executor (the six workers every EAS and EWS request, delivery and send shares) a
    flood of bad logins from many addresses held every worker behind a queue of 0.1 s checks.
    Here the waiting happens in threads of their own. With ``shed`` (the default) a check that
    would be the one beyond :data:`SIGNIN_THREADS` in flight raises :class:`SigninBusyError` at once
    instead of queuing behind them.
    """
    global _signin_pool, _signins_in_flight  # noqa: PLW0603
    if _signin_pool is None:
        _signin_pool = ThreadPoolExecutor(SIGNIN_THREADS, thread_name_prefix="signin")
    if shed and _signins_in_flight >= SIGNIN_THREADS:
        raise SigninBusyError("too many sign-in checks in flight")
    _signins_in_flight += 1
    try:
        context = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            _signin_pool, lambda: context.run(work, *args)
        )
    finally:
        _signins_in_flight -= 1


def canonical_username(username: str) -> str:
    """Fold a Basic-auth username to its canonical mailbox-address form.

    Accepts the primary SMTP address or the down-level logon form
    ``domain\\localpart`` (what .NET's Basic-auth module sends whenever a
    domain is configured on the credential — the Interop test suites do), which
    real Exchange also accepts; a single backslash splits domain from local
    part. Addresses compare case-insensitively (the same rule as
    :func:`~pyexchangeserver.store.user_by_address`), so the result is
    lowercased.
    """
    domain, sep, local = username.partition("\\")
    if sep and domain and local and "\\" not in local:
        username = f"{local}@{domain}"
    return username.lower()


def parse_basic_auth(header: str | None) -> tuple[str, str] | None:
    """Parse an ``Authorization: Basic`` header into (username, password)."""
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header[6:].strip(), validate=True)
        username, sep, password = raw.decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    if not sep:
        return None
    return username, password


class AuthCache:
    """Bounded, TTL'd, thread-safe cache of verified (username, password) pairs.

    An entry is valid only for the stored password hash it was made against: it records a digest
    of the ``password_hash`` that :meth:`store` was given, and a :meth:`check` given another one
    (the password was changed since, by ``pyexchange-admin set-password`` in a process that
    cannot clear this memory) drops the entry and answers no. ``None`` ties an entry to no hash;
    it then matches only a check that names none either.
    """

    def __init__(self, *, max_entries: int = 4096, ttl_seconds: float = 300.0) -> None:
        # (username, sha256(password)) -> (expiry, sha256(stored hash) or None)
        self._entries: OrderedDict[tuple[str, str], tuple[float, str | None]] = OrderedDict()
        self._max = max_entries
        self._ttl = ttl_seconds
        # Worker threads call this, and no database lock covers a call (see :func:`authenticate`).
        self._lock = threading.Lock()

    @staticmethod
    def _key(username: str, password: str) -> tuple[str, str]:
        return username, hashlib.sha256(password.encode("utf-8")).hexdigest()

    @staticmethod
    def _made_for(password_hash: str | None) -> str | None:
        """What an entry keeps of the stored hash it was made against: a digest, not the hash."""
        if password_hash is None:
            return None
        return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()

    def check(
        self, username: str, password: str, *, now: float, password_hash: str | None = None
    ) -> bool:
        key = self._key(username, password)
        made_for = self._made_for(password_hash)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            expiry, entry_made_for = entry
            if expiry < now or entry_made_for != made_for:
                del self._entries[key]
                return False
            self._entries.move_to_end(key)
            return True

    def holds(self, username: str, password: str, *, now: float | None = None) -> bool:
        """Whether an entry for these credentials is held and has not run out, whatever stored hash
        it was made against: a look that changes nothing and reads no database.

        For a caller that only wants to know whether a password check is likely to be needed (the
        sign-in turns of ``authlimit``). A yes is not a login: :func:`authenticate`
        still asks :meth:`check`, which refuses an entry made against another hash. The username is
        as presented; it is folded to its canonical form here, as :func:`authenticate` does.
        """
        key = self._key(canonical_username(username), password)
        now = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            return entry is not None and entry[0] >= now

    def store(
        self, username: str, password: str, *, now: float, password_hash: str | None = None
    ) -> None:
        key = self._key(username, password)
        made_for = self._made_for(password_hash)
        with self._lock:
            self._entries[key] = (now + self._ttl, made_for)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)


def _check_against_dummy_hash(session: Session, password: str) -> None:
    """The password check of a login that names no usable account: ``password`` against the dummy
    hash, which nobody can match, so that refusing the login takes as long as refusing a wrong
    password.

    A check like any other (see :func:`authenticate`): the transaction that read the user ends
    first, and the check takes a turn under the same bound. Its outcome is of no interest.
    """
    session.commit()
    with _VERIFICATIONS:
        verify_password(dummy_hash(), password)


def authenticate(
    session: Session,
    credentials: tuple[str, str] | None,
    cache: AuthCache,
    *,
    now: float | None = None,
) -> User:
    """Authenticate a device request. See :func:`authenticate_login` for the shared check."""
    user, _ = authenticate_login(session, credentials, cache, now=now)
    return user


def authenticate_login(
    session: Session,
    credentials: tuple[str, str] | None,
    cache: AuthCache,
    *,
    now: float | None = None,
) -> tuple[User, str | None]:
    """Return the user and, for an app password, its opaque id for SMTP rechecks.

    Two-step accounts must present an app password. Read the enrollment alongside the user
    before consulting the mailbox password cache, even when no devices have been issued yet.

    Raises :class:`AuthError` on any failure. The username may be the primary
    SMTP address (any case) or the down-level ``domain\\localpart`` form; both
    resolve against the mailbox primary address via :func:`canonical_username`.

    A cache entry counts only for the stored password hash it was made against. After a password
    change (``set-password`` runs in another process and cannot clear this one's cache) the old
    password is therefore checked against the new hash and refused at the next request, and so is
    a login whose stored hash has been damaged since.

    Call it before anything else on ``session``. When the password has to be
    verified (no cache entry), the transaction that read the user is committed
    first and the check runs outside any transaction: argon2 takes about 0.1 s,
    and every transaction of the server's engine opens with ``BEGIN IMMEDIATE``
    (``store/database.py``), i.e. holds the database's one write lock, so a
    check inside it would make every other writer wait. The returned user stays
    loaded on ``session``, which begins its next transaction at its next
    statement. At most :data:`MAX_CONCURRENT_VERIFICATIONS` checks run at once;
    a caller that has to wait for its turn looks at the cache again when it gets
    it, so identical credentials that arrive together are not all checked.

    A login that names no usable account is checked as well, so that refusing it
    takes as long as refusing a wrong password and the time does not say which
    logins exist: an unknown or switched-off user is checked against
    :func:`~pyexchangeserver.security.dummy_hash` in the same way (the transaction
    ends first, the check takes a turn), and a user whose stored hash cannot be used
    (empty, not an argon2 hash) has the dummy hash checked in place of it, by
    :func:`~pyexchangeserver.security.verify_password`, which also logs it.
    Credentials that name no login (``None``) are refused at once.
    """
    if credentials is None:
        raise AuthError("missing credentials")
    username, password = credentials
    username = canonical_username(username)
    now = time.monotonic() if now is None else now

    row = session.execute(
        select(User, WebTotp.user_id)
        .outerjoin(WebTotp, WebTotp.user_id == User.id)
        .where(func.lower(User.primary_address) == username)
    ).one_or_none()
    if row is None or not row[0].is_active:
        _check_against_dummy_hash(session, password)
        raise AuthError("unknown or inactive user")
    user, two_step = row
    if two_step is not None:
        password_id = app_passwords.matching_id(session, user, password)
        if password_id is None:
            _check_against_dummy_hash(session, password)
            raise AuthError("bad password")
        return user, password_id

    # The stored hash is read once, here, and used for the cache and for the check alike: an entry
    # counts only for the hash it was made against, and must be made against the hash the password
    # was checked with, not one stored by the time the check ends. It is taken before the commit so
    # that nothing below touches the database.
    password_hash = user.password_hash
    if cache.check(username, password, password_hash=password_hash, now=now):
        return user, None
    # A commit, not a rollback: the session factories do not expire on commit, so ``user`` stays
    # loaded.
    session.commit()
    with _VERIFICATIONS:
        # The same credentials may have been checked while this caller waited for its turn.
        if cache.check(username, password, password_hash=password_hash, now=now):
            return user, None
        # A stored hash that cannot be used (empty, not argon2) is refused as a bad password too,
        # after the same check against the dummy hash: ``verify_password`` sees to both.
        if not verify_password(password_hash, password):
            raise AuthError("bad password")
        cache.store(username, password, password_hash=password_hash, now=now)
    return user, None


def check_credentials(
    factory: sessionmaker[Session], cache: AuthCache, auth_header: str | None
) -> str:
    """Authenticate an ``Authorization`` header alone, raising :class:`AuthError` on failure.

    The HTTP handlers (EAS, EWS, Autodiscover) call this BEFORE reading the
    request body: credentials need no body, and with a large body cap an
    unauthenticated client must not be able to make the server buffer it.
    Returns the authenticated mailbox's primary address (for the access log); the
    handler's own :func:`authenticate` call still re-resolves the user afterwards
    (a verified-credential cache hit, so no second argon2 verification).

    It only reads, so ``factory`` may make read-only sessions
    (:func:`~pyexchangeserver.store.create_read_session_factory`): a sign-in then never asks for
    the database's one write lock, and is not held up by a writer that has it.
    """
    with session_scope(factory) as session:
        return authenticate(session, parse_basic_auth(auth_header), cache).primary_address
