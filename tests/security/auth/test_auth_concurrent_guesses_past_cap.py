"""Simultaneous guesses from one address are all verified before the block.

Attacker: anonymous internet client holding a known login name (``alice@``; her address is public
from RCPT TO) and one source address as BunkerWeb reports it in ``X-Real-IP``.

Attack: the shared limiter allows five DISTINCT failed credentials per address, then blocks it.
The EAS and EWS handlers check ``blocked_for`` on arrival, then run the argon2 check in a worker
thread (``await asyncio.to_thread(check_credentials, ...)``) and only record the failure when it
finishes. N guesses sent at once therefore all pass the check (the count is still zero) and all N
are verified; the address is blocked only afterwards. The web sign-in closed this with
``web.core.turns.Turns``; the EAS / EWS handlers did not. The password checks of
Autodiscover and SMTP AUTH run in worker threads too (before, on the event loop, they happened to
be one at a time), so they have the same gap.

Secure behaviour asserted: a burst of 24 simultaneous wrong passwords from one address, with the
limit at five, costs at most ten argon2 verifications (five plus slack for whatever bounded
in flight allowance the fix chooses); the rest are refused unverified like any blocked address.
That holds for EAS, EWS, Autodiscover and SMTP AUTH.

Controls (the fix orders the checks of one address; it must not slow anyone who is not guessing,
nor change what a sign-in answers):

* the limit is exact, not just near: 24 simultaneous distinct guesses cost five verifications, the
  address is blocked afterwards, and SMTP answers the first five ``535`` and the rest ``454``;
* the budget is one across protocols even when they are used at the same moment;
* a login from another address is not held up by a burst, and neither is a signed-in client of the
  attacker's own address (its credentials are in the cache, so there is nothing to wait for);
* the household case of ``tests/server/test_auth_limit_distinct.py`` holds for simultaneous
requests: a
  stuck device that repeats one stale password costs one verification and never blocks the address
  nor the device with the right password;
* waiting holds neither the event loop nor the database's write lock, and leaves nothing behind;
* a client that hangs up on SMTP while its password is being checked does not free its turn early;
* the pieces: ``AuthRateLimiter.turn`` (arrival order, per key, who does not wait, the block seen
  after the wait, a waiter that goes away) and ``AuthCache.holds``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import sqlite3
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
import trustme
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from argon2 import PasswordHasher

from pyexchangeserver.authlimit import AuthRateLimiter, Credential
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.eas.auth import AuthCache
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.smtp.msa import MsaHandler, implicit_tls_smtp_factory
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
PW = "correct-horse"
STALE = "the-old-password"
AD_PATH = "/autodiscover/autodiscover.xml"
ATTACKER_IP = "203.0.113.9"
OTHER_IP = "198.51.100.7"
#: The peer addresses of the test's SMTP connections (all of 127/8 is the loopback).
SMTP_ATTACKER = "127.0.0.1"
SMTP_OTHER = "127.0.0.2"
THRESHOLD = 5  # the limiter's default: distinct failed credentials before the block
BURST = 24
#: The threshold plus slack for a fix that lets a few checks be in flight at once.
MAX_VERIFICATIONS = 2 * THRESHOLD
GUESSES = [f"wrong-{i}" for i in range(BURST)]
FRONT_ENDS = ["eas", "ews", "autodiscover", "smtp"]

#: A loop that is not held up shows a few ms between two ticks of a 5 ms timer; this leaves room for
#: a busy box. (A loop that did wait for the held check would not come back until it was released.)
MAX_LOOP_GAP = 0.25
#: What a control waits for something that must not wait at all (it takes milliseconds).
PATIENCE = 10.0


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


HTTP_PATHS = {"eas": _eas_url(), "ews": EWS_PATH, "autodiscover": AD_PATH}


@dataclass
class World:
    client: TestClient
    limiter: AuthRateLimiter
    verifications: list[str]
    db_file: Path
    smtp_port: int
    smtp_ctx: ssl.SSLContext
    #: Every SMTP connection a test opened; whatever is still open at the end is closed.
    writers: list[asyncio.StreamWriter]


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    db_file = tmp_path / "burst.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, ALICE, PW)

    limiter = AuthRateLimiter()  # the production defaults, shared by every front end as in main
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    app = build_eas_app(factory, guard=guard)
    add_ews_routes(app, factory, guard=guard)
    add_autodiscover_routes(app, factory, guard=guard)
    client = TestClient(TestServer(app))
    await client.start_server()

    # SMTP submission as the 465 role runs it (implicit TLS), on the same limiter.
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    handler = MsaHandler(factory, limiter=limiter)
    smtp = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )

    # Count every argon2 verification, wherever it is called from.
    verifications: list[str] = []
    lock = threading.Lock()
    real = PasswordHasher.verify

    def counting_verify(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        with lock:
            verifications.append(str(password))
        return real(self, hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", counting_verify)
    writers: list[asyncio.StreamWriter] = []
    try:
        yield World(
            client,
            limiter,
            verifications,
            db_file,
            smtp.sockets[0].getsockname()[1],
            client_ctx,
            writers,
        )
    finally:
        for writer in writers:
            await _hang_up(writer)
        smtp.close()
        await smtp.wait_closed()
        await client.close()


class Hold:
    """Keeps the verification of the chosen passwords waiting, in the worker thread that runs it,
    until it is released."""

    def __init__(self) -> None:
        self.passwords: set[str] = set()
        #: Set when a held verification has started.
        self.reached = threading.Event()
        self._released = threading.Event()

    def wait_if_held(self, password: str) -> None:
        if password in self.passwords:
            self.reached.set()
            self._released.wait(30)

    def release(self) -> None:
        self._released.set()


@pytest_asyncio.fixture
async def hold(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Hold]:
    held = Hold()
    counting = PasswordHasher.verify  # the one ``world`` installed: it counts

    def verify(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        held.wait_if_held(str(password))
        return counting(self, hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", verify)
    try:
        yield held
    finally:
        held.release()


# -- one way to sign in per front end ------------------------------------------------------------


def address(front_end: str, *, other: bool = False) -> str:
    """The client address a front end sees: the attacker's, or another one."""
    if front_end == "smtp":
        return SMTP_OTHER if other else SMTP_ATTACKER
    return OTHER_IP if other else ATTACKER_IP


def _basic(password: str) -> dict[str, str]:
    token = base64.b64encode(f"{ALICE}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


async def _http_burst(world: World, path: str, passwords: Sequence[str], via: str) -> list[str]:
    async def post(password: str) -> str:
        response = await world.client.post(
            path, data=b"", headers={**_basic(password), "X-Real-IP": via}
        )
        await response.read()
        # Whether it was checked or only waited and was turned away, a refusal is the usual one.
        assert response.status != 401 or "WWW-Authenticate" in response.headers
        return "refused" if response.status == 401 else "accepted"

    return list(await asyncio.gather(*[post(password) for password in passwords]))


async def _smtp_open(world: World, via: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to the submission listener from the address ``via``, greeted and EHLO'd."""
    reader, writer = await asyncio.open_connection(
        "127.0.0.1",
        world.smtp_port,
        ssl=world.smtp_ctx,
        server_hostname="localhost",
        local_addr=(via, 0),
    )
    world.writers.append(writer)
    await reader.readline()  # 220
    writer.write(b"EHLO test\r\n")
    await writer.drain()
    while not (await reader.readline()).startswith(b"250 "):
        pass
    return reader, writer


def _auth_line(password: str) -> bytes:
    blob = base64.b64encode(b"\0" + ALICE.encode() + b"\0" + password.encode())
    return b"AUTH PLAIN " + blob + b"\r\n"


async def _hang_up(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def _smtp_burst(world: World, passwords: Sequence[str], via: str) -> list[str]:
    """Each password as an ``AUTH PLAIN`` on a connection of its own from ``via``, all sent at the
    same moment. ``accepted`` (235), ``refused`` (535) or ``blocked`` (454) for each."""
    connections = await asyncio.gather(*[_smtp_open(world, via) for _ in passwords])
    for (_, writer), password in zip(connections, passwords, strict=True):
        writer.write(_auth_line(password))
    replies = await asyncio.gather(*[reader.readline() for reader, _ in connections])
    for _, writer in connections:
        await _hang_up(writer)
    outcomes = {"235": "accepted", "535": "refused", "454": "blocked"}
    return [outcomes.get(reply.decode()[:3], reply.decode().strip()) for reply in replies]


async def burst(
    world: World, front_end: str, passwords: Sequence[str], via: str | None = None
) -> list[str]:
    """These passwords, each as a sign-in of its own, all at once: what each one came to."""
    via = via or address(front_end)
    if front_end == "smtp":
        return await _smtp_burst(world, passwords, via)
    return await _http_burst(world, HTTP_PATHS[front_end], passwords, via)


async def attempt(world: World, front_end: str, password: str, via: str | None = None) -> str:
    return (await burst(world, front_end, [password], via))[0]


async def _until(condition: Callable[[], bool], timeout: float = PATIENCE) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def held_burst(
    world: World, hold: Hold, front_end: str
) -> AsyncIterator[asyncio.Task[list[str]]]:
    """``GUESSES`` sent at once with every verification held: yields once the first check is under
    way (the other guesses are waiting, or under way too), releases them when the body is done."""
    hold.passwords = set(GUESSES)
    flood = asyncio.create_task(burst(world, front_end, GUESSES))
    try:
        await _until(hold.reached.is_set)
        yield flood
    finally:
        hold.release()
        await flood


# -- the attack ------------------------------------------------------------------------------------


@pytest.mark.parametrize("front_end", ["eas", "ews", "autodiscover"])
async def test_a_burst_of_guesses_cannot_run_past_the_limit(world: World, front_end: str) -> None:
    path = HTTP_PATHS[front_end]

    async def guess(i: int) -> int:
        token = base64.b64encode(f"alice@example.com:wrong-{i}".encode()).decode()
        headers = {"Authorization": f"Basic {token}", "X-Real-IP": ATTACKER_IP}
        response = await world.client.post(path, data=b"", headers=headers)
        await response.read()
        return response.status

    statuses = await asyncio.gather(*[guess(i) for i in range(BURST)])

    assert set(statuses) <= {401, 429, 503}  # every guess refused (a fix may answer the excess 429)
    assert len(world.verifications) <= MAX_VERIFICATIONS, (
        f"{front_end}: {BURST} simultaneous wrong passwords from ONE address "
        f"(limit: {THRESHOLD} distinct failures) -> {len(world.verifications)} argon2 "
        "verifications ran before the block landed"
    )


async def test_a_burst_of_smtp_guesses_cannot_run_past_the_limit(world: World) -> None:
    outcomes = await _smtp_burst(world, GUESSES, SMTP_ATTACKER)

    assert set(outcomes) <= {"refused", "blocked"}  # every guess refused: 535, or 454 once blocked
    assert len(world.verifications) <= MAX_VERIFICATIONS, (
        f"smtp: {BURST} simultaneous wrong passwords from ONE address "
        f"(limit: {THRESHOLD} distinct failures) -> {len(world.verifications)} argon2 "
        "verifications ran before the block landed"
    )


# -- controls: the limit is exact, and shared ----------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_simultaneous_guesses_cost_exactly_what_one_by_one_would(
    world: World, front_end: str
) -> None:
    outcomes = await burst(world, front_end, GUESSES)

    assert len(world.verifications) == THRESHOLD
    assert set(world.verifications) <= set(GUESSES)
    assert "accepted" not in outcomes
    if front_end == "smtp":  # the five that were checked, then the block's own reply
        assert outcomes.count("refused") == THRESHOLD
        assert outcomes.count("blocked") == BURST - THRESHOLD
    assert world.limiter.blocked_for(address(front_end)) > 0
    assert await attempt(world, front_end, PW) != "accepted"  # blocked: even the right password
    assert len(world.verifications) == THRESHOLD
    assert not world.limiter._turns  # nothing is kept for an address that is done


async def test_one_budget_across_the_protocols_even_when_they_are_used_at_once(
    world: World,
) -> None:
    via = SMTP_ATTACKER  # the one address SMTP can come from here; the HTTP side reports it too
    await asyncio.gather(
        burst(world, "eas", GUESSES[0:6], via),
        burst(world, "ews", GUESSES[6:12], via),
        burst(world, "autodiscover", GUESSES[12:18], via),
        burst(world, "smtp", GUESSES[18:24], via),
    )

    assert len(world.verifications) == THRESHOLD
    assert world.limiter.blocked_for(via) > 0


async def test_the_addresses_of_one_ipv6_64_share_one_turn(world: World) -> None:
    await asyncio.gather(
        burst(world, "ews", GUESSES[:12], "2001:db8:1:2::1"),
        burst(world, "ews", GUESSES[12:], "2001:db8:1:2:ffff::9"),
    )

    assert len(world.verifications) == THRESHOLD
    assert world.limiter.blocked_for("2001:db8:1:2::77") > 0
    assert world.limiter.blocked_for("2001:db8:1:3::1") == 0  # the next /64 is untouched


# -- controls: nobody who is not guessing waits -------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_login_from_another_address_is_not_held_up_by_a_burst(
    world: World, hold: Hold, front_end: str
) -> None:
    async with held_burst(world, hold, front_end) as flood:
        outcome = await asyncio.wait_for(
            attempt(world, front_end, PW, address(front_end, other=True)), PATIENCE
        )

        assert outcome == "accepted"
        assert not flood.done()  # the burst's first check was still being held


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_signed_in_client_is_not_held_up_by_a_burst(
    world: World, hold: Hold, front_end: str
) -> None:
    assert await attempt(world, front_end, PW) == "accepted"  # signed in: now it is in the cache
    async with held_burst(world, hold, front_end) as flood:
        outcome = await asyncio.wait_for(attempt(world, front_end, PW), PATIENCE)

        assert outcome == "accepted"  # from the attacker's own address, past the guesses
        assert not flood.done()


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_household_case_holds_for_simultaneous_requests(
    world: World, front_end: str
) -> None:
    """A device stuck on a stale password retries it from several connections at once, and the
    device with the right password signs in at the same time, from the same address."""
    stuck, right = await asyncio.gather(
        burst(world, front_end, [STALE] * 12), attempt(world, front_end, PW)
    )

    assert "accepted" not in stuck
    assert right == "accepted"
    # One check of the stale password; a second only if the right device's success came between
    # (a success makes the user's bad passwords worth checking again).
    assert 1 <= world.verifications.count(STALE) <= 2
    assert world.limiter.blocked_for(address(front_end)) == 0


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_identical_correct_logins_that_arrive_together_share_one_check(
    world: World, front_end: str
) -> None:
    """A device's connections all open at once after a restart, with an empty cache: the first
    is checked, the ones that wait for their turn find its result."""
    outcomes = await burst(world, front_end, [PW] * 6)

    assert outcomes == ["accepted"] * 6
    assert world.verifications == [PW]


# -- controls: what waiting costs ----------------------------------------------------------------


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


async def _longest_stall(duration: float) -> float:
    """The longest gap between two ticks of a 5 ms timer over ``duration`` seconds."""
    longest, last = 0.0, time.perf_counter()
    end = last + duration
    while last < end:
        await asyncio.sleep(0.005)
        now = time.perf_counter()
        longest, last = max(longest, now - last), now
    return longest


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_waiting_holds_neither_the_event_loop_nor_the_database_lock(
    world: World, hold: Hold, front_end: str
) -> None:
    async with held_burst(world, hold, front_end):
        await asyncio.sleep(0.3)  # the rest of the burst has arrived and is waiting
        stall = await _longest_stall(0.3)
        lock = _write_lock(world.db_file)

    assert stall < MAX_LOOP_GAP, f"{front_end}: the waiting stopped the event loop for {stall} s"
    assert lock == "free", f"{front_end}: the waiting held the database lock: {lock}"


async def test_a_client_that_hangs_up_mid_check_keeps_its_turn_until_the_check_ends(
    world: World, hold: Hold
) -> None:
    """aiosmtpd cancels the session of a client that hangs up, not the thread that is checking its
    password. That check still counts its failure when it ends, so the next one must not start
    before: the turn is kept, or hanging up would be a way to run checks side by side."""
    hold.passwords = {"first"}
    _, writer = await _smtp_open(world, SMTP_ATTACKER)
    writer.write(_auth_line("first"))
    await _until(hold.reached.is_set)
    await _hang_up(writer)

    second = asyncio.create_task(burst(world, "smtp", ["second"]))
    await asyncio.sleep(0.5)
    started_early = "second" in world.verifications
    hold.release()

    assert await second == ["refused"]
    assert not started_early, "the next check started while the first one was still being made"
    assert world.verifications == ["first", "second"]


# -- the pieces: AuthRateLimiter.turn ------------------------------------------------------------

IP = "203.0.113.5"


def _credential(limiter: AuthRateLimiter, password: str) -> Credential:
    credential = limiter.credential(ALICE, password)
    assert credential is not None
    return credential


async def _check(
    limiter: AuthRateLimiter,
    ip: str,
    credential: Credential,
    log: list[str],
    name: str,
    duration: float = 0.0,
) -> None:
    async with limiter.turn(ip, credential):
        log.append(f"{name}:in")
        await asyncio.sleep(duration)
        log.append(f"{name}:out")


@pytest.mark.parametrize(
    "ip", [IP, "2001:db8:1:2::1", "::ffff:203.0.113.5", "fe80::1%eth0", "not an address", ""]
)
def test_a_key_is_its_own_key(ip: str) -> None:
    """The guard hands the limiter the key it derived, where the SMTP side hands it an address."""
    limiter = AuthRateLimiter()

    assert limiter.key_for(limiter.key_for(ip)) == limiter.key_for(ip)


async def test_the_checks_of_one_key_run_one_at_a_time_in_arrival_order() -> None:
    limiter = AuthRateLimiter()
    log: list[str] = []

    await asyncio.gather(
        *(_check(limiter, IP, _credential(limiter, f"p{i}"), log, str(i), 0.01) for i in range(4))
    )

    assert log == [f"{i}:{edge}" for i in range(4) for edge in ("in", "out")]


async def test_different_keys_run_together_and_an_ipv6_64_is_one_key() -> None:
    limiter = AuthRateLimiter()
    log: list[str] = []
    addresses = {
        "a": IP,
        "b": "198.51.100.9",
        "c": "2001:db8:1:2::1",
        "d": "2001:db8:1:2::2",  # the same /64 as c: takes its turn after it
        "e": "2001:db8:1:3::1",  # the next /64
    }

    await asyncio.gather(
        *(
            _check(limiter, ip, _credential(limiter, name), log, name, 0.02)
            for name, ip in addresses.items()
        )
    )

    assert log.index("d:in") > log.index("c:out")
    for name in "abe":
        assert log.index(f"{name}:in") < log.index("c:out")
    assert not limiter._turns


@pytest.mark.parametrize("case", ["cached", "no-credential", "blocked", "known-bad", "no-address"])
async def test_an_attempt_that_will_not_be_checked_does_not_wait(case: str) -> None:
    limiter = AuthRateLimiter()
    release = asyncio.Event()

    async def holder() -> None:
        async with limiter.turn(IP, _credential(limiter, "holder")):
            await release.wait()

    holding = asyncio.create_task(holder())
    await asyncio.sleep(0)  # the holder has the key's turn
    ip: str | None = IP
    credential: Credential | None = _credential(limiter, "guess")
    cached = False
    if case == "cached":
        cached = True
    elif case == "no-credential":
        credential = None
    elif case == "blocked":
        for i in range(THRESHOLD):
            limiter.record_failure(IP, _credential(limiter, f"earlier-{i}"))
    elif case == "known-bad":
        limiter.record_failure(IP, credential)
    else:
        ip = None
    try:
        async with asyncio.timeout(PATIENCE), limiter.turn(ip, credential, cached=cached):
            pass  # got through without the holder letting go
    finally:
        release.set()
        await holding


async def test_an_attempt_that_will_be_checked_waits_for_the_one_ahead() -> None:
    limiter = AuthRateLimiter()
    release = asyncio.Event()

    async def holder() -> None:
        async with limiter.turn(IP, _credential(limiter, "holder")):
            await release.wait()

    holding = asyncio.create_task(holder())
    await asyncio.sleep(0)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1), limiter.turn(IP, _credential(limiter, "guess")):
                raise AssertionError("must wait")
    finally:
        release.set()
        await holding


async def test_a_disabled_limiter_never_makes_anyone_wait_and_keeps_nothing() -> None:
    limiter = AuthRateLimiter(enabled=False)
    release = asyncio.Event()

    async def holder() -> None:
        async with limiter.turn(IP, limiter.credential(ALICE, "a")):
            assert not limiter._turns
            await release.wait()

    holding = asyncio.create_task(holder())
    await asyncio.sleep(0)
    async with asyncio.timeout(PATIENCE), limiter.turn(IP, limiter.credential(ALICE, "b")):
        pass
    release.set()
    await holding


async def test_what_a_check_ahead_recorded_is_seen_by_the_one_that_waited() -> None:
    limiter = AuthRateLimiter(threshold=1)
    seen: list[tuple[str, bool]] = []

    async def check(name: str) -> None:
        credential = _credential(limiter, name)
        async with limiter.turn(IP, credential):
            seen.append((name, limiter.blocked_for(IP) > 0))
            await asyncio.sleep(0.01)  # the check
            limiter.record_failure(IP, credential)

    await asyncio.gather(check("first"), check("second"))

    assert seen == [("first", False), ("second", True)]


async def test_a_waiter_that_goes_away_gives_up_its_place_and_an_error_frees_the_turn() -> None:
    limiter = AuthRateLimiter()
    gate = asyncio.Event()
    log: list[str] = []

    async def waiter(name: str) -> None:
        async with limiter.turn(IP, _credential(limiter, name)):
            log.append(name)
            await gate.wait()

    running = asyncio.create_task(waiter("running"))
    queued = asyncio.create_task(waiter("queued"))
    behind = asyncio.create_task(waiter("behind"))
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    gate.set()
    await asyncio.gather(running, behind)

    assert log == ["running", "behind"]
    assert not limiter._turns
    with pytest.raises(ValueError):
        async with limiter.turn(IP, _credential(limiter, "failing")):
            raise ValueError
    async with asyncio.timeout(PATIENCE), limiter.turn(IP, _credential(limiter, "after")):
        pass
    assert not limiter._turns


async def test_the_table_is_no_bigger_than_the_attempts_in_flight() -> None:
    limiter = AuthRateLimiter()
    gate = asyncio.Event()

    async def check(i: int) -> None:
        async with limiter.turn(f"192.0.2.{i % 10}", _credential(limiter, f"p{i}")):
            await gate.wait()

    tasks = [asyncio.create_task(check(i)) for i in range(50)]
    await asyncio.sleep(0.01)
    assert len(limiter._turns) == 10  # one entry per key, however many wait on it
    gate.set()
    await asyncio.gather(*tasks)

    assert not limiter._turns


# -- the pieces: HttpAuthGuard.turn -------------------------------------------------------------


def _request(auth_header: str | None) -> web.Request:
    """A request from ``IP`` as the trusted proxy (the test server's peer, 127.0.0.1) reports it."""
    headers = {"X-Real-IP": IP}
    if auth_header is not None:
        headers["Authorization"] = auth_header
    return make_mocked_request("POST", "/", headers=headers).clone(remote="127.0.0.1")


@pytest.mark.parametrize(
    "case",
    [
        "will-be-checked",  # the control: this one waits
        "inert-guard",
        "no-limiter",
        "limiter-off",
        "no-authorization",
        "not-basic",
        "not-base64",
        "no-colon",
        "cached",
        "blocked",
        "known-bad",
    ],
)
async def test_the_guard_makes_a_request_wait_only_if_it_will_be_checked(case: str) -> None:
    limiter = AuthRateLimiter(enabled=case != "limiter-off")
    trusted = parse_trusted_proxies(["127.0.0.1"])
    guard = HttpAuthGuard(limiter, trusted)
    if case == "inert-guard":
        guard = HttpAuthGuard(limiter, ())
    elif case == "no-limiter":
        guard = HttpAuthGuard(None, trusted)
    cache = AuthCache()
    release = asyncio.Event()

    async def holder() -> None:
        async with limiter.turn(IP, limiter.credential(ALICE, "holder")):
            await release.wait()

    holding = asyncio.create_task(holder())
    await asyncio.sleep(0)  # the holder has the key's turn
    header: str | None = _basic("guess")["Authorization"]
    credential = limiter.credential(ALICE, "guess")
    if case == "no-authorization":
        header = None
    elif case == "not-basic":
        header = "Bearer abc"
    elif case == "not-base64":
        header = "Basic !!!not-base64"
    elif case == "no-colon":
        header = "Basic Zm9v"
    elif case == "cached":
        cache.store(ALICE, "guess", now=time.monotonic())
    elif case == "blocked":
        for i in range(THRESHOLD):
            limiter.record_failure(IP, limiter.credential(ALICE, f"earlier-{i}"))
    elif case == "known-bad":
        limiter.record_failure(IP, credential)
    try:
        if case == "will-be-checked":
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1), guard.turn(_request(header), header, cache):
                    raise AssertionError("must wait")
        else:
            async with asyncio.timeout(PATIENCE), guard.turn(_request(header), header, cache):
                pass
    finally:
        release.set()
        await holding


# -- the pieces: AuthCache.holds -----------------------------------------------------------------


def test_the_cache_says_what_it_holds_without_touching_it() -> None:
    cache = AuthCache(max_entries=2, ttl_seconds=10)
    cache.store(ALICE, "a", now=100.0, password_hash="h1")
    cache.store(ALICE, "b", now=100.0, password_hash="h1")

    assert cache.holds(ALICE, "a", now=105.0)
    assert cache.holds("Alice@Example.com", "a", now=105.0)  # as presented: folded as sign-in does
    assert cache.holds("example.com\\alice", "a", now=105.0)
    assert not cache.holds(ALICE, "other", now=105.0)
    assert not cache.holds("bob@example.com", "a", now=105.0)
    assert not cache.holds(ALICE, "a", now=111.0)  # run out
    # It ordered nothing: "a" is still the oldest, so a third entry pushes it out and not "b".
    cache.store(ALICE, "c", now=106.0, password_hash="h1")
    assert not cache.holds(ALICE, "a", now=106.0)
    assert cache.holds(ALICE, "b", now=106.0)
    # It dropped nothing: an entry that ran out is still there for ``check`` to drop.
    assert not cache.holds(ALICE, "b", now=111.0)
    assert len(cache._entries) == 2
    assert not cache.check(ALICE, "b", now=111.0, password_hash="h1")
    assert len(cache._entries) == 1


def test_the_cache_holds_an_entry_whatever_hash_it_was_made_against() -> None:
    cache = AuthCache()
    cache.store(ALICE, "a", now=100.0, password_hash="old-hash")

    assert cache.holds(ALICE, "a", now=101.0)  # a look: ``check`` is what refuses it
    assert not cache.check(ALICE, "a", now=101.0, password_hash="new-hash")
    assert not cache.holds(ALICE, "a", now=101.0)  # and ``check`` dropped it
