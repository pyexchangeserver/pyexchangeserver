"""Autodiscover and SMTP AUTH run argon2 ON the event loop.

Attacker: anonymous internet client that knows one login name (``alice@``; RCPT TO confirms it)
and sends a wrong password to Autodiscover (``POST /autodiscover/autodiscover.xml``) or SMTP
``AUTH`` (25 after STARTTLS, 465, 587).

Attack: EAS and EWS authenticate in a worker thread (``await asyncio.to_thread(check_credentials,
...)``, ~10-20 ms of loop stall). The Autodiscover handler calls ``authenticate`` inline, and
aiosmtpd calls the authenticator synchronously from its coroutine (``SMTP._authenticate``), so the
argon2id verification (~0.1-0.25 s here), together with the database wait that precedes it, stops
EVERY other client of the process -- EAS pushes, EWS streams, the web UI, inbound mail -- for its
whole duration. The limiter allows five distinct failures per source address, so a few hundred
addresses keep the loop busy for minutes out of every quarter hour (and giving an unknown login the
same cost would make this cost available without even knowing a login name).

Secure behaviour asserted: while one wrong password is verified, the event loop keeps running its
timers -- the longest gap between two ticks of a 5 ms timer stays under ``MAX_LOOP_GAP``. That holds
for Autodiscover and for SMTP AUTH with both mechanisms, PLAIN and LOGIN.

Controls (the fix changes where a sign-in is checked, not what it answers): the correct password
still signs in over all three, and its check is off the loop too; a wrong password, an unknown
login and a switched-off one are still refused with the same reply (Autodiscover ``401`` with its
Basic challenge, SMTP ``535 5.7.8``); aiosmtpd's own refusals of a malformed AUTH line, which never
reach the authenticator, are unchanged; simultaneous logins each get their own answer. Autodiscover
also reads the user's aliases off the loop: they are loaded lazily, after the password check, in a
transaction of their own, and that read waits when another writer holds the database lock. Every
SMTP class a listener is built from calls its authenticator in a worker thread.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import sqlite3
import ssl
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
import trustme
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, AuthResult
from argon2 import PasswordHasher

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.smtp.diagnostics import ThreadedAuthSMTP
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard
from pyexchangeserver.smtp.msa import (
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.store import (
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

AD_PATH = "/autodiscover/autodiscover.xml"
ALICE = "alice@example.com"
ALIAS = "ali@example.com"
SWITCHED_OFF = "off@example.com"
PW = b"correct-horse"
FRONT_ENDS = ["autodiscover", "smtp", "smtp-login"]

#: What a front end answers to a sign-in that succeeds / is refused
SIGNED_IN = {
    "autodiscover": "200",
    "smtp": "235 2.7.0 Authentication successful",
    "smtp-login": "235 2.7.0 Authentication successful",
}
REFUSED = {
    "autodiscover": "401",
    "smtp": "535 5.7.8 Authentication credentials invalid",
    "smtp-login": "535 5.7.8 Authentication credentials invalid",
}

#: A healthy loop shows a few ms (a worker thread costs EAS/EWS 7-25 ms); with the hash cost below
#: the bug shows 300 ms and more.
MAX_LOOP_GAP = 0.1

#: Alice's hash is made dearer than production's (time cost 3) so that the stall is far above the
#: noise of a busy box; the claim is that the verification runs inline, not how long it takes.
HASH_TIME_COST = 8

#: How long the database's write lock is held in the test of the lazy alias read.
HOLD = 0.4

#: (password, login=alice) -> reply status / SMTP reply line
Attempt = Callable[..., Awaitable[str]]


class Ticker:
    """A 5 ms timer on the running loop that records the longest gap between two of its ticks."""

    def __init__(self) -> None:
        self.max_gap = 0.0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            last = now

    async def __aenter__(self) -> Ticker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it settle
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task


def _b64(data: bytes) -> bytes:
    return base64.b64encode(data)


def _pox(email: str) -> bytes:
    ns = "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
    return (
        f'<?xml version="1.0" encoding="utf-8"?><Autodiscover xmlns="{ns}"><Request>'
        f"<EMailAddress>{email}</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
        "</Request></Autodiscover>"
    ).encode()


async def _dialog(port: int, lines: list[bytes], ctx: ssl.SSLContext | None = None) -> list[str]:
    """Greeted and EHLO'd, send each line in turn and return the one reply line to each."""
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", port, ssl=ctx, server_hostname="localhost" if ctx else None
    )
    try:
        await reader.readline()  # 220
        writer.write(b"EHLO test\r\n")
        await writer.drain()
        while not (await reader.readline()).startswith(b"250 "):
            pass
        replies = []
        for line in lines:
            writer.write(line + b"\r\n")
            await writer.drain()
            replies.append((await reader.readline()).decode().strip())
        return replies
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


@dataclass
class Served:
    attempts: dict[str, Attempt]
    #: Autodiscover's whole answer to a POX request: (status, headers, text). ``login=None`` sends
    #: no ``Authorization`` header.
    autodiscover_response: Callable[..., Awaitable[tuple[int, Mapping[str, str], str]]]
    #: The reply line to each line sent to the submission listener (TLS from the first byte)
    smtp_lines: Callable[[list[bytes]], Awaitable[list[str]]]
    db_file: Path


@pytest_asyncio.fixture
async def served(tmp_path: Path) -> AsyncIterator[Served]:
    db_file = tmp_path / "loop.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        alice = create_user(db, ALICE, PW.decode())
        alice.password_hash = PasswordHasher(time_cost=HASH_TIME_COST).hash(PW.decode())
        db.add(UserAddress(user_id=alice.id, address=ALIAS))
        create_user(db, SWITCHED_OFF, PW.decode()).is_active = False

    app = build_eas_app(factory)
    add_autodiscover_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()

    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    handler = MsaHandler(factory, limiter=AuthRateLimiter())
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )
    port = server.sockets[0].getsockname()[1]

    async def autodiscover_response(
        login: str | None, password: bytes = b"", body: bytes = b""
    ) -> tuple[int, Mapping[str, str], str]:
        headers: dict[str, str] = {}
        if login is not None:
            headers["Authorization"] = (
                "Basic " + base64.b64encode(login.encode() + b":" + password).decode()
            )
        response = await client.post(AD_PATH, data=body, headers=headers)
        return response.status, response.headers, await response.text()

    async def smtp_lines(lines: list[bytes]) -> list[str]:
        return await _dialog(port, lines, client_ctx)

    async def autodiscover(password: bytes, login: str = ALICE) -> str:
        status, _, _ = await autodiscover_response(login, password)
        return str(status)

    async def smtp(password: bytes, login: str = ALICE) -> str:
        blob = _b64(b"\0" + login.encode() + b"\0" + password)
        return (await smtp_lines([b"AUTH PLAIN " + blob]))[-1]

    async def smtp_login(password: bytes, login: str = ALICE) -> str:
        return (await smtp_lines([b"AUTH LOGIN", _b64(login.encode()), _b64(password)]))[-1]

    try:
        yield Served(
            attempts={"autodiscover": autodiscover, "smtp": smtp, "smtp-login": smtp_login},
            autodiscover_response=autodiscover_response,
            smtp_lines=smtp_lines,
            db_file=db_file,
        )
    finally:
        server.close()
        await server.wait_closed()
        await client.close()


@pytest.fixture
def attempts(served: Served) -> dict[str, Attempt]:
    return served.attempts


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_one_wrong_password_does_not_stop_the_event_loop(
    attempts: dict[str, Attempt], front_end: str
) -> None:
    attempt = attempts[front_end]
    await attempt(b"warm-up")  # first-use costs (imports, TLS, thread start) are not the claim
    async with Ticker() as ticker:
        reply = await attempt(b"measured")  # a different password: a repeat would skip the check

    assert reply in {"401", "535 5.7.8 Authentication credentials invalid"}, reply
    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"{front_end}: ONE wrong-password login stopped the whole event loop for "
        f"{ticker.max_gap * 1000:.0f} ms (argon2 runs inline; EAS/EWS use a worker thread)"
    )


# -- controls: what a sign-in answers is unchanged ---------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_correct_password_signs_in_and_is_checked_off_the_loop_too(
    attempts: dict[str, Attempt], front_end: str
) -> None:
    attempt = attempts[front_end]
    await attempt(b"warm-up")
    async with Ticker() as ticker:
        reply = await attempt(PW)  # not in the cache: the warm-up was refused

    assert reply == SIGNED_IN[front_end]
    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"{front_end}: the check of the correct password stopped the event loop for "
        f"{ticker.max_gap * 1000:.0f} ms"
    )
    assert await attempt(PW) == SIGNED_IN[front_end]  # and again, from the cache


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize(
    ("login", "password"),
    [(ALICE, b"wrong"), ("nobody@example.com", PW), (SWITCHED_OFF, PW)],
    ids=["wrong-password", "unknown-login", "switched-off"],
)
async def test_a_wrong_password_an_unknown_login_and_a_switched_off_one_are_refused_as_before(
    attempts: dict[str, Attempt], front_end: str, login: str, password: bytes
) -> None:
    attempt = attempts[front_end]
    assert await attempt(password, login) == REFUSED[front_end]
    assert await attempt(password, login) == REFUSED[front_end]  # never remembered as a success


async def test_autodiscover_refusals_carry_the_basic_challenge(served: Served) -> None:
    for login, password in [(ALICE, b"wrong"), ("nobody@example.com", PW), (None, b"")]:
        status, headers, _ = await served.autodiscover_response(login, password)
        assert status == 401, login
        assert headers["WWW-Authenticate"] == 'Basic realm="pyexchangeserver"', login


@pytest.mark.parametrize(
    ("lines", "replies"),
    [
        pytest.param(
            [b"AUTH PLAIN !!!!"], ["501 5.5.2 Can't decode base64"], id="plain-not-base64"
        ),
        pytest.param(
            [b"AUTH PLAIN " + _b64(b"no-nul-bytes")],
            ["501 5.5.2 Can't split auth value"],
            id="plain-not-three-parts",
        ),
        pytest.param([b"AUTH PLAIN", b"*"], ["334", "501 5.7.0 Auth aborted"], id="plain-aborted"),
        pytest.param(
            [b"AUTH LOGIN @@@@"], ["501 5.5.2 Can't decode base64"], id="login-not-base64"
        ),
        pytest.param(
            [b"AUTH LOGIN", b"*"],
            ["334 VXNlciBOYW1lAA==", "501 5.7.0 Auth aborted"],
            id="login-aborted-at-the-user",
        ),
        pytest.param(
            [b"AUTH LOGIN", _b64(ALICE.encode()), b"*"],
            ["334 VXNlciBOYW1lAA==", "334 UGFzc3dvcmQA", "501 5.7.0 Auth aborted"],
            id="login-aborted-at-the-password",
        ),
    ],
)
async def test_a_malformed_authentication_line_is_refused_by_aiosmtpd_as_before(
    served: Served, lines: list[bytes], replies: list[str]
) -> None:
    assert await served.smtp_lines(lines) == replies


async def test_simultaneous_logins_each_get_their_own_answer(attempts: dict[str, Attempt]) -> None:
    plain, login, autodiscover = attempts["smtp"], attempts["smtp-login"], attempts["autodiscover"]

    replies = await asyncio.gather(
        plain(PW),
        plain(b"wrong-1"),
        login(PW),
        login(b"wrong-2"),
        autodiscover(PW),
        autodiscover(b"wrong-3"),
    )

    assert replies == [
        SIGNED_IN["smtp"],
        REFUSED["smtp"],
        SIGNED_IN["smtp-login"],
        REFUSED["smtp-login"],
        SIGNED_IN["autodiscover"],
        REFUSED["autodiscover"],
    ]


async def test_autodiscover_reads_the_users_addresses_off_the_loop_too(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A password that is not in the cache is checked after the transaction that read the user has
    ended, so the handler's next read -- the user's aliases, loaded lazily -- begins a new one, and
    that waits while another writer holds the database lock. The lock is taken the moment the
    check is done (the user is still loaded; the alias list is not), for ``HOLD`` seconds: waiting
    for it must not stop the loop, so the whole database block is in the worker thread, not only
    the password check."""
    await served.attempts["autodiscover"](b"warm-up")  # first-use costs; nothing is cached
    real = PasswordHasher.verify
    locked_at: list[float] = []

    def release(other: sqlite3.Connection) -> None:
        other.execute("ROLLBACK")
        other.close()

    def verify_and_then_hold_the_lock(
        self: PasswordHasher, hash: str | bytes, password: str | bytes
    ) -> bool:
        outcome = real(self, hash, password)
        other = sqlite3.connect(
            served.db_file, timeout=0, isolation_level=None, check_same_thread=False
        )
        other.execute("BEGIN IMMEDIATE")
        locked_at.append(time.perf_counter())
        timer = threading.Timer(HOLD, release, args=(other,))
        timer.daemon = True
        timer.start()
        return outcome

    monkeypatch.setattr(PasswordHasher, "verify", verify_and_then_hold_the_lock)
    async with Ticker() as ticker:
        status, _, text = await served.autodiscover_response(ALICE, PW, _pox(ALIAS))
    answered_after = time.perf_counter() - locked_at[0]

    assert status == 200 and "<Type>MobileSync</Type>" in text and "<Error>" not in text
    assert answered_after >= HOLD, f"the alias read did not wait for the lock ({answered_after} s)"
    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"autodiscover: reading the user's addresses stopped the event loop for "
        f"{ticker.max_gap * 1000:.0f} ms (the database lock was held for {HOLD} s)"
    )


# -- every SMTP class of a listener checks passwords in a worker thread --------------------------


def _stub_authenticator(threads: list[int]) -> Callable[..., AuthResult]:
    """An authenticator that accepts everyone and notes the thread it was called in."""

    def authenticate(*_: object) -> AuthResult:
        threads.append(threading.get_ident())
        return AuthResult(success=True, auth_data="alice@example.com")

    return authenticate


@pytest.mark.parametrize("mechanism", ["PLAIN", "LOGIN"])
async def test_the_authenticator_is_called_in_a_worker_thread(mechanism: str) -> None:
    threads: list[int] = []
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        lambda: ThreadedAuthSMTP(
            object(), authenticator=_stub_authenticator(threads), auth_require_tls=False
        ),
        host="127.0.0.1",
        port=0,
    )
    try:
        port = server.sockets[0].getsockname()[1]
        if mechanism == "PLAIN":
            lines = [b"AUTH PLAIN " + _b64(b"\0alice@example.com\0pw")]
        else:
            lines = [b"AUTH LOGIN", _b64(b"alice@example.com"), _b64(b"pw")]
        replies = await _dialog(port, lines)
    finally:
        server.close()
        await server.wait_closed()

    assert replies[-1] == "235 2.7.0 Authentication successful"
    assert len(threads) == 1 and threads[0] != threading.get_ident()


async def test_every_listener_class_checks_passwords_in_a_worker_thread(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'classes.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    authenticator = _stub_authenticator([])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    guard = SmtpGuard()
    listeners: dict[str, Callable[[], SMTP]] = {
        "25": _inbound_smtp_factory(InboundHandler(factory, guard=guard), tls, authenticator),
        "25, limits off": _inbound_smtp_factory(InboundHandler(factory), tls, authenticator),
        "587": submission_smtp_factory(MsaHandler(factory, guard=guard), tls),
        "587, limits off": submission_smtp_factory(MsaHandler(factory), tls),
        "465": implicit_tls_smtp_factory(MsaHandler(factory, guard=guard)),
        "465, limits off": implicit_tls_smtp_factory(MsaHandler(factory)),
    }

    built = {name: make() for name, make in listeners.items()}

    assert [name for name, smtp in built.items() if not isinstance(smtp, ThreadedAuthSMTP)] == []
