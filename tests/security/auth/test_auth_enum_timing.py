"""An anonymous client can tell which logins exist from how long a refusal takes.

Attacker: anonymous internet client (no credentials) sending Basic auth to EAS, EWS or
Autodiscover (through BunkerWeb) or ``AUTH`` to SMTP 25-after-STARTTLS / 465 / 587, from a
different source address per probe (so the shared limiter's block never answers first -- the
limiter allows five distinct failures per address).

Attack: ``eas.auth.authenticate`` returns for an unknown or inactive primary address before any
argon2 work, and runs a full argon2id verification (~0.1 s here) only for a known, active one. So
a wrong password for a real login takes ~100x longer to refuse than the same wrong password for a
name that is not a login. The web sign-in closes this (``web.core.auth.dummy_hash``); these four
do not.

Secure behaviour asserted: the refusal of a made-up login and of an inactive one takes about as
long as the refusal of a real login with a wrong password (at least half as long) on every
front end. So does the refusal of a login whose stored hash is empty (the web's "password-less"
user).

Controls (the fix changes how long a refusal takes, not what it answers): the correct password
still signs in on every front end; a wrong password, an unknown login and a switched-off one are
refused with the same reply, ``authenticate`` gives each its own error (the text SMTP puts in its
log line), and each counts as one failure of the source address in the limiter; a request without
credentials is still refused at once, with no password check.

Bound (what the password check already has, kept for the check a login with no usable account
pays): it is made against one dummy hash -- argon2id with the parameters of a real hash, made once,
the one the web sign-in uses too -- after the transaction that read the user has ended (the write
lock is free while it runs, while its caller waits for a turn, and while the dummy hash is made),
and under the bound on concurrent checks, counted together with the real ones. A login whose stored
hash is empty pays the same check and is refused like a wrong password.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import sqlite3
import statistics
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from argon2 import PasswordHasher
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import security
from pyexchangeserver.authlimit import DEFAULT_THRESHOLD, AuthRateLimiter
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.web.core import auth as web_auth

PW = "correct-horse"
AD_PATH = "/autodiscover/autodiscover.xml"
#: How many times each login is timed (after its discarded first attempt, see ``_refusal_times``):
#: the median of five is not moved by the two slowest, so a stretch of load that spoils a couple of
#: attempts does not decide the comparison.
SAMPLES = 5
#: What "about as long" means: a refusal that skips the argon2 work is ~0.02-0.05x of one that
#: runs it.
MIN_RATIO = 0.5

FRONT_ENDS = ["eas", "ews", "autodiscover", "smtp"]
#: The logins of the world: a real one, one switched off, one whose stored hash is empty, and one
#: that does not exist.
REAL = "real@example.com"
SWITCHED_OFF = "off@example.com"
NO_HASH = "bare@example.com"
UNKNOWN = "nobody@example.com"
#: Source addresses of the probes: BunkerWeb's view of an HTTP client, and an SMTP peer.
HTTP_NET = "203.0.113"
SMTP_NET = "198.51.100"
#: Password checks that may run at once: the web's bound, mirrored in ``eas.auth``.
BOUND = 2
SIGNED_IN = "signed in"

#: What a front end answers to a sign-in that is refused, whatever the reason.
REFUSED = {
    "eas": '401 Basic realm="ActiveSync" [0 bytes]',
    "ews": '401 Basic realm="pyexchangeserver" [0 bytes]',
    "autodiscover": '401 Basic realm="pyexchangeserver" [0 bytes]',
    "smtp": "refused (handled=False, message=None)",
}

#: (login, password, the error ``authenticate`` refuses it with) for each kind of refusal: a real
#: login with a wrong password, an unknown login, a switched-off one.
KINDS = [
    pytest.param(REAL, "wrong", "bad password", id="wrong-password"),
    pytest.param(UNKNOWN, PW, "unknown or inactive user", id="unknown-login"),
    pytest.param(SWITCHED_OFF, PW, "unknown or inactive user", id="switched-off"),
]
#: A login of each kind of refusal, for the tests that need no more than that.
EACH_KIND = [
    pytest.param(REAL, id="wrong-password"),
    pytest.param(UNKNOWN, id="unknown-login"),
    pytest.param(SWITCHED_OFF, id="switched-off"),
]
#: The logins that name no usable account.
NO_ACCOUNT = [
    pytest.param(UNKNOWN, id="unknown-login"),
    pytest.param(SWITCHED_OFF, id="switched-off"),
    pytest.param(NO_HASH, id="no-stored-hash"),
]

#: One probe: (login, password, distinct source address number) -> seconds until the refusal.
Probe = Callable[[str, str, int], Awaitable[float]]
#: One sign-in: (login, password, distinct source address number) -> ``SIGNED_IN``, or what the
#: refusal looked like.
Attempt = Callable[[str, str, int], Awaitable[str]]

#: Argon2 is slow on purpose and every test seeds three accounts: they share this one hash of PW.
_PW_HASH = security.hash_password(PW)


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _basic(login: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{login}:{password}".encode()).decode()


def _timed(attempt: Attempt, refused: str) -> Probe:
    """``attempt`` as a probe: the seconds until the refusal ``refused``."""

    async def probe(login: str, password: str, source: int) -> float:
        started = time.perf_counter()
        reply = await attempt(login, password, source)
        elapsed = time.perf_counter() - started
        assert reply == refused, f"{login}: expected the refusal {refused!r}, got {reply!r}"
        return elapsed

    return probe


def _write_lock(db_file: Path) -> str:
    """What a second writer sees right now: "free", or the SQLite error text."""
    other = sqlite3.connect(db_file, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return "free"
    except sqlite3.OperationalError as exc:
        return str(exc)
    finally:
        other.close()


@dataclass
class World:
    #: front end -> seconds until a sign-in is refused
    probes: dict[str, Probe]
    #: front end -> what a sign-in answered
    attempts: dict[str, Attempt]
    factory: sessionmaker[Session]
    db_file: Path
    limiter: AuthRateLimiter


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """One real login (``real@``), one switched off (``off@``), one whose stored hash is empty
    (``bare@``), and a probe and an attempt per front-end."""
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )
    db_file = tmp_path / "enum.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, REAL, PW)
        create_user(db, SWITCHED_OFF, PW).is_active = False
        create_user(db, NO_HASH, PW).password_hash = ""

    limiter = AuthRateLimiter()  # the production defaults: five distinct failures per address
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    app = build_eas_app(factory, guard=guard)
    add_autodiscover_routes(app, factory, guard=guard)
    add_ews_routes(app, factory, guard=guard)
    client = TestClient(TestServer(app))
    await client.start_server()

    def http_attempt(path: str) -> Attempt:
        async def attempt(login: str, password: str, source: int) -> str:
            headers = {
                "Authorization": _basic(login, password),
                "X-Real-IP": f"{HTTP_NET}.{source}",  # BunkerWeb's view of the client
            }
            response = await client.post(path, data=b"", headers=headers)
            body = await response.read()
            if response.status == 401:
                return f"401 {response.headers.get('WWW-Authenticate')} [{len(body)} bytes]"
            assert response.status < 500, f"{path}: the sign-in crashed ({response.status})"
            return SIGNED_IN  # the empty request that follows is answered 200 or 400

        return attempt

    authenticator = SmtpAuthenticator(factory, limiter=limiter)

    async def smtp_attempt(login: str, password: str, source: int) -> str:
        loop = asyncio.new_event_loop()
        session = SmtpSession(loop)
        loop.close()
        # real peers are tuples
        setattr(session, "peer", (f"{SMTP_NET}.{source}", 4242))  # noqa: B010
        result = authenticator(
            SMTP(InboundHandler(factory)),
            session,
            Envelope(),
            "PLAIN",
            LoginPassword(login.encode(), password.encode()),
        )
        if result.success:
            assert result.auth_data == login
            return SIGNED_IN
        return f"refused (handled={result.handled}, message={result.message})"

    attempts = {
        "eas": http_attempt(_eas_url()),
        "ews": http_attempt(EWS_PATH),
        "autodiscover": http_attempt(AD_PATH),
        "smtp": smtp_attempt,
    }
    try:
        yield World(
            probes={name: _timed(attempt, REFUSED[name]) for name, attempt in attempts.items()},
            attempts=attempts,
            factory=factory,
            db_file=db_file,
            limiter=limiter,
        )
    finally:
        await client.close()


async def _refusal_times(
    probe: Probe, logins: Sequence[str], first_source: int
) -> dict[str, list[float]]:
    """Seconds until each of ``logins`` is refused with a wrong password: ``SAMPLES`` times each,
    login -> the times in the order they were taken.

    A comparison between logins must not carry the noise of the box, so:

    * The logins take turns, one of each per round, and the one that goes first changes from round
      to round. A stretch of load (another process, memory pressure, a cold cache) then slows every
      login alike. Timed login after login, it slowed only the batch it fell on: a real login took
      206 ms to refuse and a made-up one 102 ms, which looked like a leak and was not.
    * Before the first round, one attempt of each login is made and its time thrown away: first-use
      costs (the first made-up login makes the dummy hash) are not what is compared.
    * Every attempt, those too, comes from a source address of its own, counting up from
      ``first_source``: the limiter never blocks a probe (it allows five distinct failures per
      address) and never refuses a credential it has seen before without checking it. A source is
      the last byte of the address, so the attempts must fit under 256.
    """
    assert first_source + len(logins) * (SAMPLES + 1) <= 256, "a source is the last address byte"
    sources = itertools.count(first_source)
    for login in logins:
        await probe(login, "warm-up", next(sources))
    times: dict[str, list[float]] = {login: [] for login in logins}
    for round_ in range(SAMPLES):
        first = round_ % len(logins)
        for login in (*logins[first:], *logins[:first]):
            times[login].append(await probe(login, f"wrong-{round_}", next(sources)))
    return times


def _ms(samples: list[float]) -> str:
    """The median of ``samples`` (seconds) in milliseconds, then every one of them, for a failure
    message: scattered samples are a noisy box, a login whose every sample is fast is a leak."""
    each = ", ".join(f"{sample * 1000:.0f}" for sample in samples)
    return f"{statistics.median(samples) * 1000:.0f} ms (of {each})"


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_refusing_a_made_up_login_takes_as_long_as_refusing_a_real_one(
    world: World, front_end: str
) -> None:
    times = await _refusal_times(world.probes[front_end], [REAL, UNKNOWN, SWITCHED_OFF], 10)
    real = statistics.median(times[REAL])
    unknown = statistics.median(times[UNKNOWN])
    inactive = statistics.median(times[SWITCHED_OFF])

    verdict = (
        f"{front_end}: wrong password for a real login refused in {_ms(times[REAL])}, "
        f"for a made-up login in {_ms(times[UNKNOWN])}, for a switched-off login in "
        f"{_ms(times[SWITCHED_OFF])} -- the gap tells an anonymous client which addresses are "
        "live logins"
    )
    assert unknown >= MIN_RATIO * real, verdict
    assert inactive >= MIN_RATIO * real, verdict


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_refusing_a_login_with_no_stored_hash_takes_as_long_as_refusing_a_real_one(
    world: World, front_end: str
) -> None:
    times = await _refusal_times(world.probes[front_end], [REAL, NO_HASH], 10)
    real = statistics.median(times[REAL])
    bare = statistics.median(times[NO_HASH])

    assert bare >= MIN_RATIO * real, (
        f"{front_end}: wrong password for a real login refused in {_ms(times[REAL])}, for a "
        f"login with no stored hash in {_ms(times[NO_HASH])}"
    )


# -- controls: what a sign-in answers is unchanged ---------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_correct_password_still_signs_in(world: World, front_end: str) -> None:
    attempt = world.attempts[front_end]
    assert await attempt(REAL, PW, 40) == SIGNED_IN
    assert await attempt(REAL, PW, 41) == SIGNED_IN  # and again, from the cache


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_every_kind_of_refusal_gets_the_same_reply(world: World, front_end: str) -> None:
    attempt = world.attempts[front_end]
    replies = {
        "wrong password": await attempt(REAL, "wrong", 50),
        "unknown login": await attempt(UNKNOWN, PW, 50),
        "switched-off login": await attempt(SWITCHED_OFF, PW, 50),
    }

    assert replies == dict.fromkeys(replies, REFUSED[front_end])


@pytest.mark.parametrize(("login", "password", "reason"), KINDS)
async def test_authenticate_refuses_each_kind_with_its_own_error(
    world: World, login: str, password: str, reason: str
) -> None:
    with pytest.raises(AuthError) as refused, session_scope(world.factory) as db:
        authenticate(db, (login, password), AuthCache())

    assert str(refused.value) == reason


@pytest.mark.parametrize(("login", "password", "reason"), KINDS)
async def test_smtp_logs_each_kind_of_refusal_with_its_own_reason(
    world: World, caplog: pytest.LogCaptureFixture, login: str, password: str, reason: str
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.smtp.auth")
    await world.attempts["smtp"](login, password, 60)

    lines = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.smtp.auth"]
    assert lines == [f"('{SMTP_NET}.60', 4242) SMTP AUTH PLAIN failed for user {login!r}: {reason}"]


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize("login", EACH_KIND)
async def test_each_kind_of_refusal_counts_as_one_failure_of_the_address(
    world: World, front_end: str, login: str
) -> None:
    attempt = world.attempts[front_end]
    address = f"{SMTP_NET if front_end == 'smtp' else HTTP_NET}.70"
    for guess in range(DEFAULT_THRESHOLD - 1):
        await attempt(login, f"guess-{guess}", 70)
    assert world.limiter.blocked_for(address) == 0

    await attempt(login, "the-last-guess", 70)

    assert world.limiter.blocked_for(address) > 0


async def test_a_switched_off_login_is_refused_even_when_its_credentials_are_cached(
    world: World,
) -> None:
    cache = AuthCache()
    with session_scope(world.factory) as db:
        authenticate(db, (REAL, PW), cache)  # now cached
    with session_scope(world.factory) as db:
        user = user_by_address(db, REAL)
        assert user is not None
        user.is_active = False

    with pytest.raises(AuthError) as refused, session_scope(world.factory) as db:
        authenticate(db, (REAL, PW), cache)

    assert str(refused.value) == "unknown or inactive user"


# -- the check a login with no usable account pays ---------------------------------------------


@dataclass
class Checks:
    """The argon2 verifications that ran (``PasswordHasher.verify``, below every call site)."""

    #: the stored hash each one was made against
    hashes: list[str] = field(default_factory=list)
    #: the write lock at that moment: "free", or the SQLite error text
    locks: list[str] = field(default_factory=list)
    running: int = 0
    peak: int = 0
    #: look at the write lock at each check (only when checks do not overlap: looking takes it)
    probe_lock: bool = True
    #: how long each check is held, so that the checks of a burst overlap
    hold: float = 0.0


@pytest.fixture
def checks(world: World, monkeypatch: pytest.MonkeyPatch) -> Checks:
    seen = Checks()
    lock = threading.Lock()
    real = PasswordHasher.verify

    def recording_verify(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        state = _write_lock(world.db_file) if seen.probe_lock else ""
        with lock:
            seen.hashes.append(str(hash))
            seen.locks.append(state)
            seen.running += 1
            seen.peak = max(seen.peak, seen.running)
        try:
            time.sleep(seen.hold)
            return real(self, hash, password)
        finally:
            with lock:
                seen.running -= 1

    monkeypatch.setattr(PasswordHasher, "verify", recording_verify)
    return seen


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize("login", NO_ACCOUNT)
async def test_a_login_with_no_usable_account_pays_a_dummy_check_with_the_write_lock_free(
    world: World, checks: Checks, front_end: str, login: str
) -> None:
    await world.attempts[front_end](login, "guess", 80)

    assert checks.hashes == [security.dummy_hash()]
    assert checks.locks == ["free"]


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_wrong_password_is_still_checked_against_the_stored_hash(
    world: World, checks: Checks, front_end: str
) -> None:
    await world.attempts[front_end](REAL, "guess", 81)

    assert checks.hashes == [_PW_HASH]
    assert checks.locks == ["free"]


async def test_a_request_without_credentials_is_refused_at_once(
    world: World, checks: Checks
) -> None:
    """The first leg of every Apple connection carries no Authorization header: no login is
    named, so there is nothing to hide, and nothing is checked."""
    with pytest.raises(AuthError) as refused, session_scope(world.factory) as db:
        authenticate(db, None, AuthCache())

    assert str(refused.value) == "missing credentials"
    assert checks.hashes == []


async def test_a_login_with_no_stored_hash_is_refused_like_a_wrong_password(
    world: World, checks: Checks
) -> None:
    with pytest.raises(AuthError) as refused, session_scope(world.factory) as db:
        authenticate(db, (NO_HASH, PW), AuthCache())

    assert str(refused.value) == "bad password"
    assert checks.hashes == [security.dummy_hash()]


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_dummy_hash_is_made_with_the_write_lock_free(
    world: World, monkeypatch: pytest.MonkeyPatch, front_end: str
) -> None:
    """The first unknown login of a process makes the dummy hash: argon2 work like any other."""
    security.dummy_hash.cache_clear()
    locks: list[str] = []
    real = PasswordHasher.hash

    def recording_hash(
        self: PasswordHasher, password: str | bytes, *, salt: bytes | None = None
    ) -> str:
        locks.append(_write_lock(world.db_file))
        return real(self, password, salt=salt)

    monkeypatch.setattr(PasswordHasher, "hash", recording_hash)

    await world.attempts[front_end](UNKNOWN, "guess", 90)

    assert locks == ["free"]


MIXED = [REAL, UNKNOWN, SWITCHED_OFF, NO_HASH] * 3


@pytest.mark.parametrize("front_end", ["eas", "ews", "autodiscover"])
async def test_a_burst_of_mixed_wrong_logins_is_never_checked_more_than_the_bound_at_once(
    world: World, checks: Checks, front_end: str
) -> None:
    checks.probe_lock, checks.hold = False, 0.05
    attempt = world.attempts[front_end]

    replies = await asyncio.gather(
        *(attempt(login, f"guess-{i}", 100 + i) for i, login in enumerate(MIXED))
    )

    assert set(replies) == {REFUSED[front_end]}
    assert len(checks.hashes) == len(MIXED)  # every one of them paid for a check
    assert checks.peak <= BOUND, (
        f"{front_end}: {checks.peak} password checks ran at once (64 MiB and a CPU lane each); "
        f"the bound is {BOUND}, for a login with no account as for a real one"
    )


async def test_authenticate_from_many_threads_never_checks_more_than_the_bound_at_once(
    world: World, checks: Checks
) -> None:
    checks.probe_lock, checks.hold = False, 0.05
    cache = AuthCache()

    def guess(i: int) -> None:
        with pytest.raises(AuthError), session_scope(world.factory) as db:
            authenticate(db, (MIXED[i], f"guess-{i}"), cache)

    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=8) as pool:
        await asyncio.gather(*(loop.run_in_executor(pool, guess, i) for i in range(len(MIXED))))

    assert len(checks.hashes) == len(MIXED)
    assert checks.peak <= BOUND, f"{checks.peak} password checks ran at once; the bound is {BOUND}"


@pytest.mark.parametrize("login", NO_ACCOUNT)
async def test_a_caller_waiting_for_its_turn_holds_no_write_lock(
    world: World, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    security.dummy_hash()  # made before the checks are held: making it is not under test
    turns_taken = threading.Semaphore(0)  # one release per check that has started
    finish = threading.Event()

    def held(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        turns_taken.release()
        finish.wait(timeout=20)
        return False

    monkeypatch.setattr(PasswordHasher, "verify", held)

    def guess(i: int) -> None:
        with pytest.raises(AuthError), session_scope(world.factory) as db:
            authenticate(db, (login, f"guess-{i}"), AuthCache())

    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=BOUND + 1) as pool:
        guesses = [loop.run_in_executor(pool, guess, i) for i in range(BOUND + 1)]
        try:
            for _ in range(BOUND):
                assert turns_taken.acquire(timeout=20), "the first checks never started"
            await asyncio.sleep(0.3)  # the last guess has read its user and is waiting for a turn
            lock_state = _write_lock(world.db_file)
        finally:
            finish.set()
        await asyncio.gather(*guesses)

    assert lock_state == "free", f"a caller waiting for its turn holds the write lock: {lock_state}"


# -- the dummy hash ----------------------------------------------------------------------------


def test_the_dummy_hash_is_one_argon2_hash_with_the_parameters_of_a_real_one() -> None:
    dummy = security.dummy_hash()
    real = security.hash_password("whatever")

    assert dummy == security.dummy_hash()  # made once
    assert dummy.split("$")[1:4] == real.split("$")[1:4]  # argon2id, version, m/t/p: costs the same
    assert not security.needs_rehash(dummy)


def test_nobody_can_match_the_dummy_hash() -> None:
    for password in ("", PW, "password", security.dummy_hash()):
        assert not security.verify_password(security.dummy_hash(), password)


def test_the_web_sign_in_checks_against_the_same_dummy_hash() -> None:
    assert web_auth.dummy_hash() == security.dummy_hash()
