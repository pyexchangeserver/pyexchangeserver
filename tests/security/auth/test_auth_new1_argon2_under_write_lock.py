"""Argon2 runs while the whole database's write lock is held.

Attacker: anonymous internet client that knows one login name (``alice@``; RCPT TO confirms it)
and sends wrong passwords to EAS, EWS, Autodiscover or SMTP AUTH.

Attack: ``eas.auth.authenticate`` is called inside ``session_scope(factory)``. The server's engine
opens every transaction with ``BEGIN IMMEDIATE`` (``store/database.py``), so the first SELECT of
the user takes SQLite's single write lock, and ``verify_password`` (argon2id, ~0.1 s) then runs
with that lock still held. Every other writer (EAS Sync, EWS, inbound delivery, the relay) waits
behind each login attempt, and the verifications of a burst run strictly one after another --
which is why 24 simultaneous wrong passwords from one address stall a signed-in client for ~2-3 s,
and ~70 of them for ~8 s with some of the attacker's own requests failing with 500 ("database is
locked" after the 5 s busy timeout). The web sign-in does its argon2 outside any transaction
(``web.core.auth`` / ``dbwork``); these four front-ends do not.

Secure behaviour asserted: while argon2 verifies a wrong password, no database transaction of the
login holds the write lock (a second connection can ``BEGIN IMMEDIATE`` at that moment).

Controls (the fix must not change what a sign-in answers): the correct password still signs in on
every front-end, and its check too runs with the lock free; a wrong password, an unknown login and
a switched-off one are still refused; a repeat of a correct password is answered from the cache with
no second check; the user ``authenticate`` returns is still the caller's own, on a session that
goes on working; and a request whose handler checks the password a second time (an empty cache)
still completes and saves its work.

Bound (what the lock gave for free): while argon2 ran inside the write transaction only one check
ran at a time, identical logins that arrived together were checked once (the later ones found the
first one's result in the cache), and no two threads used the verified-credential cache at once.
Outside the lock the checks of a burst would all run at once (64 MiB and a CPU lane each, as many
as the worker pool has threads), so they are bounded to two at a time, the web's bound; a check
that has to wait holds no transaction and looks at the cache again before paying; and the cache has
a lock of its own.
"""

from __future__ import annotations

import asyncio
import base64
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from argon2 import PasswordHasher
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Device,
    Folder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)

AD_PATH = "/autodiscover/autodiscover.xml"
ALICE = "alice@example.com"
SWITCHED_OFF = "off@example.com"
PW = "correct-horse"
FRONT_ENDS = ["eas", "ews", "autodiscover", "smtp"]

#: (login, password) -> was the sign-in accepted
Attempt = Callable[[str, str], Awaitable[bool]]


@dataclass
class World:
    attempts: dict[str, Attempt]
    #: what a second writer sees at the instant argon2 runs: "free" or the SQLite error text
    seen: list[str]
    factory: sessionmaker[Session]
    db_file: Path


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


def _pox(login: str) -> bytes:
    ns = "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
    return (
        f'<?xml version="1.0" encoding="utf-8"?><Autodiscover xmlns="{ns}"><Request>'
        f"<EMailAddress>{login}</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
        "</Request></Autodiscover>"
    ).encode()


async def _serve(factory: sessionmaker[Session], cache: AuthCache | None = None) -> TestClient:
    """EAS + Autodiscover + EWS on ONE app, as ``__main__`` serves them (each with a cache of its
    own unless ``cache`` is given)."""
    app = build_eas_app(factory, auth_cache=cache)
    add_autodiscover_routes(app, factory, auth_cache=cache)
    add_ews_routes(app, factory, auth_cache=cache)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    db_file = tmp_path / "lock.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, ALICE, PW)
        create_user(db, SWITCHED_OFF, PW).is_active = False

    client = await _serve(factory)
    authenticator = SmtpAuthenticator(factory)

    seen: list[str] = []
    lock = threading.Lock()
    real = PasswordHasher.verify

    def probing_verify(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        outcome = _write_lock(db_file)
        with lock:
            seen.append(outcome)
        return real(self, hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", probing_verify)

    # Each attempt is a request that, signed in, is served (so the user is used afterwards), and
    # that is answered 401 / "refused" when it is not.
    async def eas_attempt(login: str, password: str) -> bool:
        try:
            response = await EasClient(client, username=login, password=password).folder_sync()
        except EasClientError as exc:
            assert exc.status == 401
            return False
        assert response.tag == "FolderSync"
        return True

    async def ews_attempt(login: str, password: str) -> bool:
        try:
            (folder,) = await EwsClient(client, username=login, password=password).get_folder(
                "inbox"
            )
        except EwsClientError as exc:
            assert exc.status == 401
            return False
        assert folder.get("ResponseClass") == "Success"
        return True

    async def autodiscover_attempt(login: str, password: str) -> bool:
        token = base64.b64encode(f"{login}:{password}".encode()).decode()
        response = await client.post(
            AD_PATH, data=_pox(login), headers={"Authorization": f"Basic {token}"}
        )
        text = await response.text()
        if response.status == 401:
            return False
        assert response.status == 200
        assert "MobileSync" in text
        return True

    async def smtp_attempt(login: str, password: str) -> bool:
        loop = asyncio.new_event_loop()
        session = SmtpSession(loop)
        loop.close()
        setattr(session, "peer", ("198.51.100.7", 4242))  # noqa: B010 - real peers are tuples
        result = authenticator(
            SMTP(InboundHandler(factory)),
            session,
            Envelope(),
            "PLAIN",
            LoginPassword(login.encode(), password.encode()),
        )
        if result.success:
            assert result.auth_data == login
        return bool(result.success)

    try:
        yield World(
            attempts={
                "eas": eas_attempt,
                "ews": ews_attempt,
                "autodiscover": autodiscover_attempt,
                "smtp": smtp_attempt,
            },
            seen=seen,
            factory=factory,
            db_file=db_file,
        )
    finally:
        await client.close()


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_argon2_does_not_run_inside_the_write_transaction(
    world: World, front_end: str
) -> None:
    assert not await world.attempts[front_end](ALICE, "wrong")

    assert world.seen, "argon2 never ran: the setup is wrong"
    assert world.seen == ["free"] * len(world.seen), (
        f"{front_end}: argon2 verified a wrong password while the database write lock was held "
        f"(a second writer got {world.seen[0]!r}) -- every other writer waits behind each login "
        "attempt"
    )


# -- controls: what a sign-in answers is unchanged ---------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_correct_password_signs_in_and_is_checked_outside_the_write_transaction(
    world: World, front_end: str
) -> None:
    assert await world.attempts[front_end](ALICE, PW)

    assert world.seen == ["free"], f"{front_end}: wanted one check, lock free; saw {world.seen}"


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_repeat_of_a_correct_password_is_answered_from_the_cache(
    world: World, front_end: str
) -> None:
    attempt = world.attempts[front_end]
    assert await attempt(ALICE, PW)
    assert await attempt(ALICE, PW)

    assert len(world.seen) == 1, f"{front_end}: the repeat was verified again: {world.seen}"


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize(
    ("login", "password"),
    [(ALICE, "wrong"), ("nobody@example.com", PW), (SWITCHED_OFF, PW)],
    ids=["wrong-password", "unknown-login", "switched-off"],
)
async def test_a_wrong_password_an_unknown_login_and_a_switched_off_one_are_refused(
    world: World, front_end: str, login: str, password: str
) -> None:
    attempt = world.attempts[front_end]
    assert not await attempt(login, password)
    assert not await attempt(login, password)  # a refusal is never remembered as a success


@pytest.mark.parametrize(
    ("login", "password", "reason"),
    [
        (ALICE, "wrong", "bad password"),
        ("nobody@example.com", PW, "unknown or inactive user"),
        (SWITCHED_OFF, PW, "unknown or inactive user"),
    ],
    ids=["wrong-password", "unknown-login", "switched-off"],
)
async def test_authenticate_refuses_with_the_same_errors(
    world: World, login: str, password: str, reason: str
) -> None:
    with pytest.raises(AuthError, match=reason), session_scope(world.factory) as db:
        authenticate(db, (login, password), AuthCache())


async def test_the_user_authenticate_returns_is_usable_on_the_callers_session(world: World) -> None:
    """The handlers go on with the same session after signing in: the user is still loaded (no
    re-read), they read through it (a lazy load) and write, and the scope commits it all."""
    with session_scope(world.factory) as db:
        user = authenticate(db, (ALICE, PW), AuthCache())
        assert {"primary_address", "is_active", "password_hash"}.isdisjoint(inspect(user).unloaded)
        assert (user.primary_address, user.is_active) == (ALICE, True)
        assert user.mailbox is not None
        user.display_name = "Alice Liddell"

    with session_scope(world.factory) as db:
        saved = user_by_address(db, ALICE)
        assert saved is not None
        assert saved.display_name == "Alice Liddell"


async def test_a_request_that_checks_the_password_twice_goes_on_with_its_own_session(
    world: World,
) -> None:
    """A cache that keeps nothing (TTL 0) makes the handler's own ``authenticate`` check the
    password too, so the handler goes on with a session whose read was committed before the check:
    the new device row (FolderSync) and a new folder over EAS and over EWS must all be saved."""
    client = await _serve(world.factory, AuthCache(ttl_seconds=0.0))
    try:
        eas = EasClient(client, username=ALICE, password=PW)
        folder_key = (await eas.folder_sync()).find("SyncKey")
        assert folder_key is not None and folder_key.text
        created = await eas.folder_create(folder_key.text, "Projects")
        status = created.find("Status")
        assert status is not None and status.text == "1"
        (made,) = await EwsClient(client, username=ALICE, password=PW).create_folder(
            "inbox", "Archive 2026"
        )
        assert made.get("ResponseClass") == "Success"
    finally:
        await client.close()

    with session_scope(world.factory) as db:
        folders = set(db.scalars(select(Folder.display_name)))
        devices = list(db.scalars(select(Device.device_id)))
    assert {"Projects", "Archive 2026"} <= folders
    assert devices == ["TestDevice1"]
    # three requests, two checks each (the up-front one and the handler's own), none under a lock
    assert world.seen == ["free"] * 6


# -- the bound on concurrent checks: what the write lock used to give for free ---------------------

#: Password checks that may run at once: the web's bound, mirrored in ``eas.auth``.
BOUND = 2
BURST = 12
HERD = 6


@dataclass
class Checks:
    """What the (slowed) password check saw: how many ran, and how many at the same moment."""

    calls: int = 0
    running: int = 0
    peak: int = 0


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
    """``eas.auth.verify_password``, slowed so that the checks of a burst overlap, and counted."""
    seen = Checks()
    lock = threading.Lock()
    real = eas_auth.verify_password

    def slow(password_hash: str, password: str) -> bool:
        with lock:
            seen.calls += 1
            seen.running += 1
            seen.peak = max(seen.peak, seen.running)
        try:
            time.sleep(0.05)
            return real(password_hash, password)
        finally:
            with lock:
                seen.running -= 1

    monkeypatch.setattr(eas_auth, "verify_password", slow)
    return seen


def test_the_bound_is_the_webs() -> None:
    assert eas_auth.MAX_CONCURRENT_VERIFICATIONS == BOUND


@pytest.mark.parametrize("front_end", ["eas", "ews"])
async def test_a_burst_of_wrong_passwords_is_never_checked_more_than_the_bound_at_once(
    world: World, checks: Checks, front_end: str
) -> None:
    attempt = world.attempts[front_end]
    results = await asyncio.gather(*(attempt(ALICE, f"wrong-{i}") for i in range(BURST)))

    assert not any(results)
    assert checks.calls == BURST  # distinct passwords: none of them can share a check
    assert checks.peak <= BOUND, (
        f"{front_end}: {checks.peak} password checks ran at once (64 MiB and a CPU lane each); "
        f"the bound is {BOUND}"
    )


async def test_authenticate_from_many_threads_never_checks_more_than_the_bound_at_once(
    world: World, checks: Checks
) -> None:
    cache = AuthCache()

    def guess(i: int) -> None:
        with pytest.raises(AuthError), session_scope(world.factory) as db:
            authenticate(db, (ALICE, f"wrong-{i}"), cache)

    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=8) as pool:
        await asyncio.gather(*(loop.run_in_executor(pool, guess, i) for i in range(10)))

    assert checks.calls == 10
    assert checks.peak <= BOUND, f"{checks.peak} password checks ran at once; the bound is {BOUND}"


@pytest.mark.parametrize("front_end", ["eas", "ews"])
async def test_identical_cold_logins_at_once_are_not_all_checked(
    world: World, checks: Checks, front_end: str
) -> None:
    attempt = world.attempts[front_end]
    results = await asyncio.gather(*(attempt(ALICE, PW) for _ in range(HERD)))

    assert all(results)
    # Two may get a turn together and both check; every one that waited for a turn finds theirs.
    assert checks.calls <= BOUND, (
        f"{front_end}: {HERD} identical logins at once cost {checks.calls} password checks; "
        "a login that waited for its turn should find the first one's result in the cache"
    )


@pytest.mark.parametrize("front_end", ["eas", "ews"])
async def test_a_wrong_password_among_waiting_correct_ones_is_still_refused(
    world: World, checks: Checks, front_end: str
) -> None:
    attempt = world.attempts[front_end]
    mixed = [PW, "wrong-1", PW, "wrong-2", PW, "wrong-3"]
    results = await asyncio.gather(*(attempt(ALICE, password) for password in mixed))

    assert results == [password == PW for password in mixed]


async def test_a_caller_waiting_for_its_turn_holds_no_write_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns_taken = threading.Semaphore(0)  # one release per check that has started
    finish = threading.Event()

    def held(password_hash: str, password: str) -> bool:
        turns_taken.release()
        finish.wait(timeout=20)
        return False

    monkeypatch.setattr(eas_auth, "verify_password", held)

    def guess(i: int) -> None:
        with pytest.raises(AuthError), session_scope(world.factory) as db:
            authenticate(db, (ALICE, f"wrong-{i}"), AuthCache())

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


async def test_a_check_that_raises_gives_its_turn_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = eas_auth.verify_password

    def explode_on_boom(password_hash: str, password: str) -> bool:
        if password == "boom":
            raise RuntimeError("boom")
        return real(password_hash, password)

    monkeypatch.setattr(eas_auth, "verify_password", explode_on_boom)
    outcomes: list[str] = []

    def sign_in_repeatedly() -> None:
        for password in ["boom"] * (BOUND + 1) + [PW]:
            try:
                with session_scope(world.factory) as db:
                    authenticate(db, (ALICE, password), AuthCache())
                outcomes.append("signed in")
            except RuntimeError:
                outcomes.append("raised")

    worker = threading.Thread(target=sign_in_repeatedly, daemon=True)  # a lost turn would hang it
    worker.start()
    worker.join(timeout=20)

    assert outcomes == ["raised"] * (BOUND + 1) + ["signed in"]


def test_the_cache_is_safe_to_use_from_several_threads() -> None:
    """The write lock used to cover every cache call (they were made inside the transaction); now
    none is, so the cache must hold up on its own: expiring, refreshing and storing one key from
    several threads at once never raises."""
    cache = AuthCache(max_entries=4, ttl_seconds=0.0)
    errors: list[Exception] = []

    def hammer() -> None:
        for n in range(25_000):
            now = float(n)
            try:
                cache.store(ALICE, PW, now=now)
                cache.check(ALICE, PW, now=now + 1)  # stale (TTL 0): the check drops the entry
                cache.store(ALICE, PW, now=now)
                cache.check(ALICE, PW, now=now - 1)  # fresh: the check refreshes the entry
            except Exception as exc:  # noqa: BLE001 - the test reports whatever it is
                errors.append(exc)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # the race is a few bytecodes wide: switch threads all the time
    try:
        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)

    assert not errors, f"{len(errors)} cache calls raised; the first: {errors[0]!r}"
