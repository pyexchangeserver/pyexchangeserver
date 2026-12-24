"""Connection and message rate limits on port 25 and the submission ports.

The policy is unit-tested against a fake clock (``SmtpGuard`` directly), then end to end over real
sockets with aiosmtpd's ``SMTP`` subclass the listeners use (``GuardedSMTP``) on loopback with
``exempt_loopback=False`` (loopback is never limited in production).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import aiosmtplib
import pytest
import pytest_asyncio
import trustme
from aiosmtpd.smtp import SMTP
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _configure_logging, _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.datastage import DataStageSMTP
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import (
    MAX_REFUSED_RECIPIENTS,
    REFUSE_CONNECTION_RATE,
    REFUSE_CONNECTIONS,
    REFUSE_HOURLY,
    REFUSE_HOURLY_ACCOUNT,
    REFUSE_RECIPIENTS,
    REFUSE_REFUSED_RECIPIENTS,
    REFUSE_SESSION_MESSAGES,
    Connection,
    GuardedSMTP,
    SmtpGuard,
    SmtpLimits,
    guard_connection,
)
from pyexchangeserver.smtp.msa import (
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _guard(clock: Clock | None = None, **limits: object) -> SmtpGuard:
    return SmtpGuard(SmtpLimits(**limits), clock=clock or Clock())  # ty: ignore[invalid-argument-type]


def _admit(guard: SmtpGuard, ip: str = "198.51.100.1", local: str | None = None) -> Connection:
    connection, refusal = guard.admit(ip, local)
    assert refusal is None, refusal
    return connection


# --------------------------------------------------------------------------- #
# Keys and exemptions
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("ip", "key"),
    [
        ("198.51.100.7", "198.51.100.7"),
        ("::ffff:198.51.100.7", "198.51.100.7"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:1:2:3:4%eth0", "2001:db8:1:2::/64"),
        ("not an address", None),
        ("", None),
        (None, None),
    ],
)
def test_clients_are_keyed_ipv4_exact_ipv6_by_64(ip: str | None, key: str | None) -> None:
    assert _guard().key_for(ip) == key


def test_loopback_self_and_configured_networks_are_exempt() -> None:
    guard = SmtpGuard(
        SmtpLimits(exempt=("203.0.113.0/24", "2001:db8:f::/48", "192.0.2.9/32")), clock=Clock()
    )
    for ip in ("127.0.0.1", "127.9.9.9", "::1", "203.0.113.200", "2001:db8:f:1::5", "192.0.2.9"):
        assert guard.is_exempt(ip), ip
    for ip in ("203.0.114.1", "2001:db8:e::1", "192.0.2.10", "198.51.100.1"):
        assert not guard.is_exempt(ip), ip
    # the box's own monitor reaching mail.<domain> over its public address: peer == local address
    assert guard.is_exempt("198.51.100.25", "198.51.100.25")
    assert guard.is_exempt("2001:db8:f9::1", "2001:db8:f9::1")
    assert not guard.is_exempt("198.51.100.26", "198.51.100.25")
    # a peer with no address at all has nothing to key a limit on
    assert guard.is_exempt(None)


def test_an_exempt_connection_is_never_counted_or_limited() -> None:
    guard = _guard(max_connections=1, connections_per_minute=1, messages_per_connection=1)
    for _ in range(50):
        connection = _admit(guard, "127.0.0.1")
        assert guard.start_message(connection, None) is None
        assert guard.start_message(connection, None) is None
        assert guard.check_recipient(connection, None, 10_000) is None
    assert guard.open_connections("127.0.0.1") == 0


# --------------------------------------------------------------------------- #
# Concurrent connections and the connection rate
# --------------------------------------------------------------------------- #


def test_the_eleventh_concurrent_connection_is_421_and_a_release_makes_room() -> None:
    guard = _guard(max_connections=10, connections_per_minute=1000)
    held = [_admit(guard) for _ in range(10)]
    assert guard.open_connections("198.51.100.1") == 10
    _, refusal = guard.admit("198.51.100.1")
    assert refusal == REFUSE_CONNECTIONS and refusal.startswith("421 4.7.0")
    assert guard.open_connections("198.51.100.1") == 10  # a refused connection is not "open"
    guard.release(held[0])
    guard.release(held[0])  # idempotent
    assert guard.open_connections("198.51.100.1") == 9
    assert guard.admit("198.51.100.1")[1] is None
    # another client has a budget of its own
    assert guard.admit("198.51.100.2")[1] is None


def test_the_thirty_first_connection_in_a_minute_is_421_and_the_window_slides() -> None:
    clock = Clock()
    guard = _guard(clock, max_connections=1000, connections_per_minute=30)
    for _ in range(30):
        guard.release(_admit(guard))  # quick connect / disconnect
        clock.advance(1)
    # 30 attempts in the last 30 s -> the 31st is refused
    _, refusal = guard.admit("198.51.100.1")
    assert refusal == REFUSE_CONNECTION_RATE
    clock.advance(40)  # the oldest attempts fall out of the minute (the refusal itself counted)
    assert guard.admit("198.51.100.1")[1] is None
    clock.advance(120)
    assert guard.admit("198.51.100.1")[1] is None


def test_a_client_that_keeps_knocking_stays_out() -> None:
    clock = Clock()
    guard = _guard(clock, max_connections=1000, connections_per_minute=5)
    refusals = 0
    for _ in range(40):  # one attempt every 5 s for 200 s: 12 a minute, over the limit of 5
        _, refusal = guard.admit("198.51.100.1")
        refusals += refusal is not None
        clock.advance(5)
    assert refusals >= 30  # refused attempts count, so it never recovers while it keeps knocking


def test_ipv6_clients_share_a_budget_per_64() -> None:
    guard = _guard(max_connections=2, connections_per_minute=1000)
    _admit(guard, "2001:db8:1:2::1")
    _admit(guard, "2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert guard.admit("2001:db8:1:2:5::9")[1] == REFUSE_CONNECTIONS
    assert guard.admit("2001:db8:1:3::1")[1] is None  # the next /64 is another client
    assert guard.admit("::ffff:198.51.100.1")[1] is None
    assert guard.admit("198.51.100.1")[1] is None  # and an IPv4-mapped address IS that IPv4 client
    assert guard.admit("::ffff:198.51.100.1")[1] == REFUSE_CONNECTIONS


# --------------------------------------------------------------------------- #
# Messages and recipients
# --------------------------------------------------------------------------- #


def test_messages_per_connection() -> None:
    guard = _guard(messages_per_connection=3, messages_per_hour=1000)
    connection = _admit(guard)
    assert [guard.start_message(connection, None) for _ in range(3)] == [None] * 3
    assert guard.start_message(connection, None) == REFUSE_SESSION_MESSAGES
    assert REFUSE_SESSION_MESSAGES.startswith("451 4.7.1")
    # a fresh connection (the sender reconnects) starts again
    assert guard.start_message(_admit(guard), None) is None


def test_messages_per_hour_per_client_and_it_recovers() -> None:
    clock = Clock()
    guard = _guard(clock, messages_per_hour=200, messages_per_connection=10_000)
    connection = _admit(guard)
    for _ in range(200):
        assert guard.start_message(connection, None) is None
        clock.advance(1)
    assert guard.start_message(connection, None) == REFUSE_HOURLY
    assert REFUSE_HOURLY.startswith("451 4.7.1")
    # another address is not affected
    assert guard.start_message(_admit(guard, "198.51.100.2"), None) is None
    # an hour after the first message the window has room again
    clock.advance(3401)
    assert guard.start_message(connection, None) is None


def test_a_refused_message_is_not_counted_against_the_hour() -> None:
    clock = Clock()
    guard = _guard(clock, messages_per_hour=2, messages_per_connection=10_000)
    connection = _admit(guard)
    assert guard.start_message(connection, None) is None
    assert guard.start_message(connection, None) is None
    for _ in range(100):  # hammering while refused must not extend the penalty
        assert guard.start_message(connection, None) == REFUSE_HOURLY
    clock.advance(3601)
    assert guard.start_message(connection, None) is None


def test_recipients_per_message_is_452_and_at_least_one_hundred_are_accepted() -> None:
    guard = SmtpGuard(SmtpLimits(), clock=Clock())  # the defaults
    assert guard.limits.recipients_per_message >= 100  # RFC 5321 4.5.3.1.10
    connection = _admit(guard)
    assert all(guard.check_recipient(connection, None, n) is None for n in range(100))
    assert guard.check_recipient(connection, None, 100) == REFUSE_RECIPIENTS
    assert REFUSE_RECIPIENTS == "452 4.5.3 Too many recipients"


def test_authenticated_sessions_are_limited_per_account_not_per_address() -> None:
    guard = _guard(
        messages_per_hour=1,
        auth_messages_per_hour=3,
        auth_recipients_per_message=5,
        recipients_per_message=3,
    )
    one, two = _admit(guard, "198.51.100.1"), _admit(guard, "198.51.100.2")
    # the same account from two addresses shares one budget of 3 ...
    assert guard.start_message(one, "Alice@Example.com") is None
    assert guard.start_message(two, "alice@example.com") is None
    assert guard.start_message(one, "alice@example.com") is None
    assert guard.start_message(two, "alice@example.com") == REFUSE_HOURLY_ACCOUNT
    # ... another account is untouched, though it comes from the same address ...
    assert guard.start_message(one, "bob@example.com") is None
    # ... and the per-address budget (1) is not what limits a logged-in user.
    assert guard.check_recipient(one, "alice@example.com", 4) is None
    assert guard.check_recipient(one, "alice@example.com", 5) == REFUSE_RECIPIENTS
    assert guard.check_recipient(one, None, 3) == REFUSE_RECIPIENTS  # (3 for anonymous here)
    assert guard.check_recipient(one, None, 2) is None


# --------------------------------------------------------------------------- #
# Bounded memory and logging
# --------------------------------------------------------------------------- #


def test_the_table_is_bounded_and_open_connections_survive_eviction() -> None:
    guard = SmtpGuard(SmtpLimits(max_connections=5), max_tracked=3, clock=Clock())
    held = _admit(guard, "198.51.100.1")  # the oldest, but it has a connection open
    for last in range(2, 12):
        guard.release(_admit(guard, f"198.51.100.{last}"))
    assert len(guard._clients) <= 3
    assert guard.open_connections("198.51.100.1") == 1  # not evicted: still has a connection
    guard.release(held)
    assert guard.open_connections("198.51.100.1") == 0


def test_refusals_are_logged_once_a_minute_per_client_and_kind_without_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    guard = _guard(clock, max_connections=1, connections_per_minute=1000)
    _admit(guard)
    with caplog.at_level(logging.INFO):
        for _ in range(50):
            assert guard.admit("198.51.100.1")[1] is not None
        clock.advance(61)
        assert guard.admit("198.51.100.1")[1] is not None
    lines = [r.getMessage() for r in caplog.records if "SMTP limit" in r.getMessage()]
    assert len(lines) == 2
    assert "198.51.100.1" in lines[0] and "connections" in lines[0]
    assert "49 similar refusals suppressed" in lines[1]


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

_ENV = (
    "SMTP_LIMITS",
    "SMTP_MAX_CONNECTIONS",
    "SMTP_CONNECTIONS_PER_MINUTE",
    "SMTP_MESSAGES_PER_CONNECTION",
    "SMTP_RECIPIENTS_PER_MESSAGE",
    "SMTP_MESSAGES_PER_HOUR",
    "SMTP_AUTH_MESSAGES_PER_HOUR",
    "SMTP_AUTH_RECIPIENTS_PER_MESSAGE",
    "SMTP_LIMIT_EXEMPT",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in _ENV:
        monkeypatch.delenv(f"PYEXCHANGE_{name}", raising=False)
    return monkeypatch


def test_config_defaults(clean_env: pytest.MonkeyPatch) -> None:
    config = Config.from_env()
    assert config.smtp_limits_enabled is True
    assert (config.smtp_max_connections, config.smtp_connections_per_minute) == (10, 30)
    assert (config.smtp_messages_per_connection, config.smtp_recipients_per_message) == (100, 100)
    assert config.smtp_messages_per_hour == 200
    assert config.smtp_limit_exempt == () and config.hardening_invalid == ()
    guard = SmtpGuard.from_config(config)
    assert guard is not None and guard.limits.max_connections == 10


def test_config_reads_every_knob(clean_env: pytest.MonkeyPatch) -> None:
    for name, value in {
        "SMTP_MAX_CONNECTIONS": "3",
        "SMTP_CONNECTIONS_PER_MINUTE": "7",
        "SMTP_MESSAGES_PER_CONNECTION": "11",
        "SMTP_RECIPIENTS_PER_MESSAGE": "120",
        "SMTP_MESSAGES_PER_HOUR": "55",
        "SMTP_AUTH_MESSAGES_PER_HOUR": "66",
        "SMTP_AUTH_RECIPIENTS_PER_MESSAGE": "77",
        "SMTP_LIMIT_EXEMPT": "203.0.113.5, 2001:db8::/32, 10.0.0.0/8, nonsense",
    }.items():
        clean_env.setenv(f"PYEXCHANGE_{name}", value)
    config = Config.from_env()
    limits = SmtpLimits.from_config(config)
    assert (limits.max_connections, limits.connections_per_minute) == (3, 7)
    assert (limits.messages_per_connection, limits.recipients_per_message) == (11, 120)
    assert (limits.messages_per_hour, limits.auth_messages_per_hour) == (55, 66)
    assert limits.auth_recipients_per_message == 77
    assert limits.exempt == ("203.0.113.5/32", "2001:db8::/32", "10.0.0.0/8")
    assert config.smtp_limit_exempt_ignored == ("nonsense",)


def test_config_switch_off_builds_no_guard(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("PYEXCHANGE_SMTP_LIMITS", "0")
    assert SmtpGuard.from_config(Config.from_env()) is None


def test_config_invalid_values_use_the_defaults_and_are_named(
    clean_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clean_env.setenv("PYEXCHANGE_SMTP_MAX_CONNECTIONS", "0")
    clean_env.setenv("PYEXCHANGE_SMTP_MESSAGES_PER_HOUR", "lots")
    clean_env.setenv("PYEXCHANGE_SMTP_LIMITS", "sometimes")
    clean_env.setenv("PYEXCHANGE_SMTP_LIMIT_EXEMPT", "not-an-ip")
    config = Config.from_env()
    assert config.smtp_max_connections == 10 and config.smtp_messages_per_hour == 200
    assert config.smtp_limits_enabled is True
    assert set(config.hardening_invalid) == {
        "SMTP_MAX_CONNECTIONS",
        "SMTP_MESSAGES_PER_HOUR",
        "SMTP_LIMITS",
    }
    project = logging.getLogger("pyexchangeserver")
    saved = project.level  # _configure_logging sets it; other tests count INFO records
    try:
        with caplog.at_level(logging.WARNING):
            _configure_logging(config)
    finally:
        project.setLevel(saved)
    assert "PYEXCHANGE_SMTP_MAX_CONNECTIONS" in caplog.text
    assert "SMTP_LIMIT_EXEMPT entries" in caplog.text and "not-an-ip" in caplog.text


# --------------------------------------------------------------------------- #
# On the wire: GuardedSMTP + the handlers' MAIL / RCPT hooks
# --------------------------------------------------------------------------- #


@dataclass
class Mx:
    port: int
    guard: SmtpGuard
    factory: sessionmaker[Session]
    ctx: ssl.SSLContext


async def _greeting(port: int) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        return await asyncio.wait_for(reader.readline(), 5)
    finally:
        writer.close()


@pytest_asyncio.fixture
async def mx(tmp_path: Path) -> AsyncIterator[Mx]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'mx.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in ("bob@example.com", "carol@example.com", "dave@example.com"):
            create_user(session, address, "pw")
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    guard = SmtpGuard(
        SmtpLimits(
            max_connections=2,
            connections_per_minute=1000,
            messages_per_connection=2,
            recipients_per_message=2,
            messages_per_hour=1000,
        ),
        exempt_loopback=False,
    )
    handler = InboundHandler(factory, guard=guard)
    authenticator = SmtpAuthenticator(factory)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, server_ctx, authenticator), host="127.0.0.1", port=0
    )
    try:
        yield Mx(server.sockets[0].getsockname()[1], guard, factory, client_ctx)
    finally:
        server.close()
        await server.wait_closed()


async def _until(predicate, timeout: float = 5.0) -> None:  # noqa: ANN001
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_the_third_connection_gets_421_instead_of_the_greeting(
    mx: Mx, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        first = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
        second = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
        await first.connect()
        await second.connect()
        assert mx.guard.open_connections("127.0.0.1") == 2
        assert (await _greeting(mx.port)).startswith(b"421 4.7.0 ")
        assert mx.guard.open_connections("127.0.0.1") == 2  # the refused one was never counted
        with pytest.raises(aiosmtplib.SMTPConnectError) as refused:
            await aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False).connect()
        assert "421" in str(refused.value)
        await first.quit()
        await _until(lambda: mx.guard.open_connections("127.0.0.1") == 1)
        third = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
        await third.connect()  # a place was freed
        await second.quit()
        await third.quit()
        await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)
        await asyncio.sleep(0.05)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_dropped_connection_frees_its_place(mx: Mx) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", mx.port)
    await reader.readline()
    await _until(lambda: mx.guard.open_connections("127.0.0.1") == 1)
    writer.close()  # no QUIT
    await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)


async def test_starttls_counts_the_connection_once_and_releases_it_once(mx: Mx) -> None:
    client = aiosmtplib.SMTP(
        hostname="127.0.0.1", port=mx.port, start_tls=True, tls_context=mx.ctx, validate_certs=True
    )
    await client.connect()
    assert mx.guard.open_connections("127.0.0.1") == 1
    await client.ehlo()
    await client.quit()
    await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)


async def test_the_session_state_is_found_by_the_hooks(mx: Mx) -> None:
    seen: list[Connection | None] = []
    original = mx.guard.start_message

    def spy(connection: Connection | None, identity: str | None) -> str | None:
        seen.append(connection)
        return original(connection, identity)

    mx.guard.start_message = spy  # ty: ignore[invalid-assignment]
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    await client.ehlo()
    await client.mail("sender@remote.example")
    await client.quit()
    assert len(seen) == 1 and isinstance(seen[0], Connection) and seen[0].key == "127.0.0.1"
    assert guard_connection(object()) is None


async def test_the_third_message_in_a_session_is_451(mx: Mx) -> None:
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    await client.ehlo()
    for _ in range(2):
        await client.mail("sender@remote.example")
        await client.rset()
    with pytest.raises(aiosmtplib.SMTPSenderRefused) as refused:
        await client.mail("sender@remote.example")
    assert refused.value.code == 451 and "4.7.1" in refused.value.message
    await client.quit()
    # a new connection has a fresh count
    again = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await again.connect()
    await again.ehlo()
    await again.mail("sender@remote.example")
    await again.quit()


async def test_the_third_recipient_is_452_and_the_first_two_still_deliver(mx: Mx) -> None:
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    await client.ehlo()
    await client.mail("sender@remote.example")
    await client.rcpt("bob@example.com")
    await client.rcpt("carol@example.com")
    with pytest.raises(aiosmtplib.SMTPRecipientRefused) as refused:
        await client.rcpt("dave@example.com")
    assert refused.value.code == 452 and "4.5.3" in refused.value.message
    reply = await client.data(b"From: sender@remote.example\r\nSubject: hi\r\n\r\nhello\r\n")
    assert reply.code == 250  # the transaction goes on without the refused recipient
    await client.quit()


async def test_an_unknown_recipient_still_counts_towards_the_cap(mx: Mx) -> None:
    """A dictionary run is stopped by the cap whatever the 550s say."""
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    await client.ehlo()
    await client.mail("sender@remote.example")
    await client.rcpt("bob@example.com")
    with pytest.raises(aiosmtplib.SMTPRecipientRefused) as unknown:
        await client.rcpt("nobody@example.com")
    assert unknown.value.code == 550
    await client.rcpt("carol@example.com")  # one accepted so far ... two
    with pytest.raises(aiosmtplib.SMTPRecipientRefused) as capped:
        await client.rcpt("dave@example.com")
    assert capped.value.code == 452
    await client.quit()


async def test_a_listener_without_a_guard_is_unchanged(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'plain.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    handler = InboundHandler(factory)
    assert handler.guard is None
    protocol = _inbound_smtp_factory(handler, None, None)()
    # Unguarded and unauthenticated: aiosmtpd's own SMTP and nothing of the project's layered on it,
    # but for its DATA stage and that stage's idle timeout.
    # The class used to be aiosmtpd's `SMTP` itself, which this test pinned by its name; it is now
    # `DataStageSMTP`, whose methods of its own are that DATA stage and the re-arm of the timer as
    # its bytes arrive (`data_received`), the switching on of SMTPUTF8 (`__init__`) with the
    # refusal of an address that is not UTF-8 (`smtp_MAIL`, `smtp_RCPT`), and the AUTH= of
    # MAIL FROM, which aiosmtpd refuses (`_getparams`).
    assert type(protocol) is DataStageSMTP and not isinstance(protocol, GuardedSMTP)
    assert DataStageSMTP.__mro__[1] is SMTP
    assert sorted(name for name, value in vars(DataStageSMTP).items() if callable(value)) == [
        "__init__",
        "_getparams",
        "data_received",
        "smtp_DATA",
        "smtp_MAIL",
        "smtp_RCPT",
    ]


# --------------------------------------------------------------------------- #
# The submission ports
# --------------------------------------------------------------------------- #


async def test_submission_is_limited_per_account_and_per_connection(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'msa.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    guard = SmtpGuard(
        SmtpLimits(
            max_connections=2,
            connections_per_minute=1000,
            messages_per_connection=1000,
            auth_messages_per_hour=2,
            auth_recipients_per_message=1,
        ),
        exempt_loopback=False,
    )
    handler = MsaHandler(factory, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(
            hostname="127.0.0.1", port=port, use_tls=True, tls_context=client_ctx
        ) as client:
            await client.login("alice@example.com", "pw")
            await client.mail("alice@example.com")
            await client.rcpt("x@remote.example")
            with pytest.raises(aiosmtplib.SMTPRecipientRefused) as refused:
                await client.rcpt("y@remote.example")
            assert refused.value.code == 452
            await client.rset()
            await client.mail("alice@example.com")
            await client.rset()
            with pytest.raises(aiosmtplib.SMTPSenderRefused) as budget:
                await client.mail("alice@example.com")  # the third in the hour for the account
            assert budget.value.code == 451 and "account" in budget.value.message
        # the connection-level limit holds on this port too
        opened = [
            aiosmtplib.SMTP(hostname="127.0.0.1", port=port, use_tls=True, tls_context=client_ctx)
            for _ in range(2)
        ]
        for c in opened:
            await c.connect()
        raw = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx)
        assert (await asyncio.wait_for(raw[0].readline(), 5)).startswith(b"421 4.7.0")
        raw[1].close()
        for c in opened:
            await c.quit()
    finally:
        server.close()
        await server.wait_closed()


async def test_a_failed_tls_handshake_releases_the_connection_once(mx: Mx) -> None:
    """aiosmtpd calls ``connection_lost`` itself on a failed STARTTLS and the transport then
    calls it again; the place must be freed exactly once (never below zero)."""
    other_ca = trustme.CA()
    wrong = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    other_ca.configure_trust(wrong)  # does not trust the server's CA: the handshake fails
    client = aiosmtplib.SMTP(
        hostname="127.0.0.1", port=mx.port, start_tls=True, tls_context=wrong, validate_certs=True
    )
    with pytest.raises((ssl.SSLError, aiosmtplib.SMTPException, OSError)):
        await client.connect()
    await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)
    await asyncio.sleep(0.1)
    assert mx.guard.open_connections("127.0.0.1") == 0
    # and the listener still works
    fine = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await fine.connect()
    assert mx.guard.open_connections("127.0.0.1") == 1
    await fine.quit()


def test_the_attempt_history_of_a_hammering_client_is_bounded() -> None:
    guard = _guard(max_connections=10_000, connections_per_minute=30)
    for _ in range(5000):
        guard.admit("198.51.100.1")
    (client,) = guard._clients.values()
    assert len(client.attempts) <= 31
    # and the limit it enforces is unchanged by the bound
    assert guard.admit("198.51.100.1")[1] == REFUSE_CONNECTION_RATE


async def test_a_limiter_failure_admits_the_connection_instead_of_breaking_the_listener(
    mx: Mx, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(ip: str | None, local_ip: str | None = None) -> None:
        raise RuntimeError("limiter bug")

    monkeypatch.setattr(mx.guard, "admit", boom)
    with caplog.at_level(logging.ERROR):
        client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
        await client.connect()
        await client.ehlo()
        await client.mail("sender@remote.example")  # the hooks tolerate the unlimited connection
        await client.quit()
    assert any("SMTP limiter failed" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# Refused recipients: an unauthenticated session that keeps asking for addresses
# that do not exist is ended with a 421
# --------------------------------------------------------------------------- #

SRS_SECRET = "mail2-srs-secret"
SRS_DOMAIN = "example.com"


def test_an_unauthenticated_session_is_ended_after_its_refused_recipients() -> None:
    # never stricter than Postfix's hard error limit, and no higher than the 100-recipient cap
    assert 20 <= MAX_REFUSED_RECIPIENTS <= 100
    guard = _guard()
    connection = _admit(guard)
    for _ in range(MAX_REFUSED_RECIPIENTS):
        # recipients taken are no refusals, and the session goes on until the count is reached
        assert guard.check_recipient(connection, None, 50) is None
        guard.recipient_refused(connection, None)
    assert not connection.hang_up
    reply = guard.check_recipient(connection, None, 0)
    assert reply == REFUSE_REFUSED_RECIPIENTS and reply.startswith("421 4.7.0")
    assert connection.hang_up
    # it stays ended, whatever the recipient cap would say; other connections are untouched
    assert guard.check_recipient(connection, None, 10_000) == REFUSE_REFUSED_RECIPIENTS
    assert guard.check_recipient(_admit(guard), None, 0) is None  # same client, a new connection
    assert guard.check_recipient(_admit(guard, "198.51.100.2"), None, 0) is None


def test_the_recipient_cap_is_not_a_refused_recipient() -> None:
    guard = _guard(recipients_per_message=2)
    connection = _admit(guard)
    for _ in range(5 * MAX_REFUSED_RECIPIENTS):
        assert guard.check_recipient(connection, None, 2) == REFUSE_RECIPIENTS
    assert connection.refused == 0 and not connection.hang_up
    assert guard.check_recipient(connection, None, 1) is None  # still a session in good standing


def test_a_signed_in_session_never_counts_towards_the_refused_recipient_limit() -> None:
    guard = _guard()
    connection = _admit(guard)
    for _ in range(5 * MAX_REFUSED_RECIPIENTS):
        guard.recipient_refused(connection, "alice@example.com")
    assert connection.refused == 0
    # refusals it collected before it signed in do not hold it afterwards either
    for _ in range(MAX_REFUSED_RECIPIENTS):
        guard.recipient_refused(connection, None)
    assert guard.check_recipient(connection, "alice@example.com", 0) is None
    assert not connection.hang_up
    assert guard.check_recipient(connection, None, 0) == REFUSE_REFUSED_RECIPIENTS


def test_an_exempt_or_unguarded_connection_never_counts_refused_recipients() -> None:
    guard = _guard()
    loopback = _admit(guard, "127.0.0.1")  # exempt, as in production (the wire tests turn it off)
    for _ in range(5 * MAX_REFUSED_RECIPIENTS):
        guard.recipient_refused(loopback, None)
        guard.recipient_refused(None, None)  # a plain SMTP (limits off) has no state at all
    assert loopback.refused == 0
    assert guard.check_recipient(loopback, None, 0) is None
    assert guard.check_recipient(None, None, 0) is None


@pytest_asyncio.fixture
async def srs_port(tmp_path: Path) -> AsyncIterator[int]:
    """Port 25 with SRS on, the default limits, loopback not exempt and no TLS."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'srs.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    guard = SmtpGuard(SmtpLimits(), exempt_loopback=False)
    config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    handler = InboundHandler(factory, config=config, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


class _Wire:
    """A bare SMTP client: the exact reply to each command, and whether the server hangs up."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    @contextlib.asynccontextmanager
    async def connect(cls, port: int) -> AsyncIterator[_Wire]:
        """A client that has had the greeting and sent EHLO. It is closed when the block ends,
        also when a test fails: the listener's teardown waits for every connection to close."""
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            wire = cls(reader, writer)
            assert (await wire.reply()).startswith("220")
            assert (await wire.say("EHLO prober.example")).startswith("250")
            yield wire
        finally:
            writer.close()

    async def reply(self) -> str:
        """The last line of the next reply (``""`` at the end of the stream)."""
        while True:
            line = (await asyncio.wait_for(self.reader.readline(), 5)).decode("ascii").rstrip()
            if line[3:4] != "-":
                return line

    async def say(self, command: str) -> str:
        self.writer.write(f"{command}\r\n".encode("ascii"))
        await self.writer.drain()
        return await self.reply()

    async def until_closed(self) -> list[str] | None:
        """The lines the server still sends before it closes the connection, or ``None`` when it
        keeps the connection open."""
        try:
            data = await asyncio.wait_for(self.reader.read(), 5)
        except TimeoutError:
            return None
        except ConnectionError:  # closed with something of ours unread: a reset is a hang-up too
            return []
        return data.decode("ascii").splitlines()


async def test_the_recipient_after_twenty_refused_ones_is_421_and_the_server_hangs_up(
    mx: Mx, caplog: pytest.LogCaptureFixture
) -> None:
    async with _Wire.connect(mx.port) as wire:
        assert (await wire.say("MAIL FROM:<prober@remote.example>")).startswith("250")
        for i in range(MAX_REFUSED_RECIPIENTS):
            reply = await wire.say(f"RCPT TO:<nobody{i}@example.com>")
            assert reply.startswith("550 5.1.1 ")
        with caplog.at_level(logging.INFO):
            # even a recipient that exists: the session is over, not only the guessing
            assert await wire.say("RCPT TO:<bob@example.com>") == REFUSE_REFUSED_RECIPIENTS
            assert await wire.until_closed() == []
    await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)
    lines = [r.getMessage() for r in caplog.records if "SMTP limit" in r.getMessage()]
    assert lines == ["SMTP limit: refused recipient-probing for 127.0.0.1"]  # no address in it


async def test_the_hang_up_is_clean_over_starttls_and_the_count_survives_the_upgrade(
    mx: Mx, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        client = aiosmtplib.SMTP(
            hostname="127.0.0.1", port=mx.port, start_tls=False, tls_context=mx.ctx
        )
        async with client:
            await client.mail("sender@remote.example")
            for i in range(MAX_REFUSED_RECIPIENTS // 2):
                with pytest.raises(aiosmtplib.SMTPRecipientRefused):
                    await client.rcpt(f"nobody{i}@example.com")
            await client.starttls(validate_certs=True)  # the count is the connection's
            await client.mail("sender@remote.example")
            for i in range(MAX_REFUSED_RECIPIENTS - MAX_REFUSED_RECIPIENTS // 2):
                with pytest.raises(aiosmtplib.SMTPRecipientRefused) as refused:
                    await client.rcpt(f"nobody{i}@example.com")
                assert refused.value.code == 550
            with pytest.raises(aiosmtplib.SMTPRecipientRefused) as ended:
                await client.rcpt("bob@example.com")
            assert ended.value.code == 421
        await _until(lambda: mx.guard.open_connections("127.0.0.1") == 0)
        await asyncio.sleep(0.05)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_refusals_count_for_the_whole_connection_and_accepted_recipients_do_not(
    mx: Mx,
) -> None:
    async with _Wire.connect(mx.port) as wire:
        assert (await wire.say("MAIL FROM:<prober@remote.example>")).startswith("250")
        assert (await wire.say("RCPT TO:<bob@example.com>")).startswith("250")
        for i in range(10):
            assert (await wire.say(f"RCPT TO:<nobody{i}@example.com>")).startswith("550")
        assert (await wire.say("RSET")).startswith("250")  # a new transaction, the same connection
        assert (await wire.say("MAIL FROM:<prober@remote.example>")).startswith("250")
        assert (await wire.say("RCPT TO:<carol@example.com>")).startswith("250")
        for i in range(10, MAX_REFUSED_RECIPIENTS):
            assert (await wire.say(f"RCPT TO:<nobody{i}@example.com>")).startswith("550")
        assert await wire.say("RCPT TO:<carol@example.com>") == REFUSE_REFUSED_RECIPIENTS
        assert await wire.until_closed() == []


async def test_the_recipient_cap_never_ends_a_session(mx: Mx) -> None:
    """A sender with a long recipient list gets 452 for the rest, as it always did, however
    many: if that counted it would be sent away every time and never deliver."""
    async with _Wire.connect(mx.port) as wire:
        assert (await wire.say("MAIL FROM:<lists@remote.example>")).startswith("250")
        assert (await wire.say("RCPT TO:<bob@example.com>")).startswith("250")
        assert (await wire.say("RCPT TO:<carol@example.com>")).startswith("250")
        for _ in range(3 * MAX_REFUSED_RECIPIENTS):
            assert (await wire.say("RCPT TO:<dave@example.com>")).startswith("452 4.5.3")
        assert (await wire.say("DATA")).startswith("354")
        assert (await wire.say("Subject: hi\r\n\r\nhello\r\n.")).startswith("250")
        assert (await wire.say("QUIT")).startswith("221")


async def test_no_address_is_looked_up_once_the_session_is_ended(
    mx: Mx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands the client had already sent behind the 421 are answered with the same 421 and
    cost no lookup; their replies are not written to the closed connection."""
    looked_up: list[str] = []
    original = InboundHandler._is_local

    def counting(self: InboundHandler, address: str) -> bool:
        looked_up.append(address)
        return original(self, address)

    monkeypatch.setattr(InboundHandler, "_is_local", counting)
    async with _Wire.connect(mx.port) as wire:
        assert (await wire.say("MAIL FROM:<prober@remote.example>")).startswith("250")
        flood = b"".join(f"RCPT TO:<nobody{i}@example.com>\r\n".encode() for i in range(60))
        wire.writer.write(flood)
        await wire.writer.drain()
        lines = await wire.until_closed()
    assert lines is not None
    assert [line[:3] for line in lines] == ["550"] * MAX_REFUSED_RECIPIENTS + ["421"]
    assert len(looked_up) == MAX_REFUSED_RECIPIENTS


async def test_a_return_path_used_by_a_sender_that_is_no_bounce_counts_as_refused(
    srs_port: int,
) -> None:
    """The ``550 5.7.1`` for a recipient that takes no mail is a refused recipient like the
    others, so holding a valid bounce address does not make the 421 come any later."""
    local = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET).split("@", 1)[0]
    valid = f"{local}@{SRS_DOMAIN}"
    async with _Wire.connect(srs_port) as wire:
        assert (await wire.say("MAIL FROM:<prober@remote.example>")).startswith("250")
        for _ in range(MAX_REFUSED_RECIPIENTS):
            reply = await wire.say(f"RCPT TO:<{valid}>")
            assert reply == f"550 5.7.1 <{valid}>: this address takes bounces only"
        assert await wire.say(f"RCPT TO:<{valid}>") == REFUSE_REFUSED_RECIPIENTS
        assert await wire.until_closed() == []


async def test_a_bounce_address_that_does_not_check_out_counts_and_a_good_one_does_not(
    srs_port: int,
) -> None:
    """From the null sender: each wrong check (``550 5.7.0``) and each malformed address
    (``550 5.1.1``) is a refused recipient; a genuine bounce address is taken and counts for
    nothing."""
    local = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET).split("@", 1)[0]
    genuine = f"{local}@{SRS_DOMAIN}"
    _, mac, stamp, domain, origlocal = local.split("=", 4)
    async with _Wire.connect(srs_port) as wire:
        assert (await wire.say("MAIL FROM:<>")).startswith("250")
        for guess in range(MAX_REFUSED_RECIPIENTS - 1):
            wrong = f"SRS0={guess:0{len(mac)}d}={stamp}={domain}={origlocal}@{SRS_DOMAIN}"
            assert (await wire.say(f"RCPT TO:<{wrong}>")).startswith("550 5.7.0 ")
            if guess == 5:
                assert await wire.say(f"RCPT TO:<{genuine}>") == "250 OK"
        assert (await wire.say(f"RCPT TO:<SRS0=only=one@{SRS_DOMAIN}>")).startswith("550 5.1.1 ")
        assert await wire.say(f"RCPT TO:<{genuine}>") == REFUSE_REFUSED_RECIPIENTS
        assert await wire.until_closed() == []


async def test_a_signed_in_session_on_port_25_may_relay_to_any_number_of_addresses(mx: Mx) -> None:
    async with aiosmtplib.SMTP(
        hostname="127.0.0.1", port=mx.port, start_tls=True, tls_context=mx.ctx, validate_certs=True
    ) as client:
        await client.login("bob@example.com", "pw")
        await client.mail("bob@example.com")
        for i in range(3 * MAX_REFUSED_RECIPIENTS):
            response = await client.rcpt(f"nobody{i}@remote.example")  # unknown here, relayed
            assert response.code == 250


async def test_a_session_that_signs_in_after_its_refusals_is_no_longer_held_to_them(
    mx: Mx,
) -> None:
    async with aiosmtplib.SMTP(
        hostname="127.0.0.1", port=mx.port, start_tls=True, tls_context=mx.ctx, validate_certs=True
    ) as client:
        await client.mail("sender@remote.example")
        for i in range(MAX_REFUSED_RECIPIENTS):
            with pytest.raises(aiosmtplib.SMTPRecipientRefused) as refused:
                await client.rcpt(f"nobody{i}@example.com")
            assert refused.value.code == 550
        await client.rset()
        await client.login("bob@example.com", "pw")  # the connection's count is at the limit ...
        await client.mail("bob@example.com")
        for i in range(3):  # ... and a signed-in session is not asked about it
            assert (await client.rcpt(f"nobody{i}@remote.example")).code == 250


@pytest.mark.parametrize("implicit_tls", [False, True], ids=["587-starttls", "465-implicit-tls"])
async def test_the_submission_listeners_do_not_count_unknown_recipients(
    tmp_path: Path, implicit_tls: bool
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'msa2.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    handler = MsaHandler(factory, guard=SmtpGuard(SmtpLimits(), exempt_loopback=False))
    loop = asyncio.get_running_loop()
    if implicit_tls:
        server = await loop.create_server(
            implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
        )
    else:
        server = await loop.create_server(
            submission_smtp_factory(handler, server_ctx), host="127.0.0.1", port=0
        )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(
            hostname="127.0.0.1",
            port=port,
            use_tls=implicit_tls,
            start_tls=not implicit_tls,
            tls_context=client_ctx,
            validate_certs=True,
        ) as client:
            await client.login("alice@example.com", "pw")
            await client.mail("alice@example.com")
            for i in range(3 * MAX_REFUSED_RECIPIENTS):
                assert (await client.rcpt(f"nobody{i}@elsewhere.example")).code == 250
    finally:
        server.close()
        await server.wait_closed()
