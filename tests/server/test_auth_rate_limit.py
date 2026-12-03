"""Per-source-IP auth failure limiter: unit policy, bounded memory, config, and
the SMTP surface (no argon2 while blocked, no bypass)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
import trustme
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession

from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.config import Config
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.smtp.auth import AUTH_BLOCKED_REPLY, SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler, implicit_tls_smtp_factory
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

M15, H1, H6, H24 = 900, 3600, 21600, 86400


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _limiter(clock: Clock, *, enabled: bool = True, max_tracked: int = 10_000) -> AuthRateLimiter:
    return AuthRateLimiter(enabled=enabled, max_tracked=max_tracked, clock=clock)


def _trip(lim: AuthRateLimiter, ip: str = "198.51.100.1") -> float:
    """Fail until a block is applied; returns its duration."""
    return max(lim.record_failure(ip) for _ in range(5))


# --- limiter policy ---------------------------------------------------------


def test_fifth_failure_trips_block_fourth_does_not() -> None:
    lim = _limiter(Clock())
    for _ in range(4):
        assert lim.record_failure("1.1.1.1") == 0.0
        assert lim.blocked_for("1.1.1.1") == 0.0
    assert lim.record_failure("1.1.1.1") == M15
    assert lim.blocked_for("1.1.1.1") == pytest.approx(M15)


def test_escalation_ladder_and_cap() -> None:
    clock = Clock()
    lim = _limiter(clock)
    got = []
    for _ in range(6):
        got.append(_trip(lim))
        clock.advance(got[-1] + 1)  # let the block lapse, offend again
    assert got == [M15, H1, H6, H24, H24, H24]


def test_success_resets_counter_and_level() -> None:
    clock = Clock()
    lim = _limiter(clock)
    assert _trip(lim) == M15
    clock.advance(M15 + 1)
    assert _trip(lim) == H1
    clock.advance(H1 + 1)
    for _ in range(4):
        lim.record_failure("198.51.100.1")
    lim.record_success("198.51.100.1")
    assert lim.record_failure("198.51.100.1") == 0.0  # counter reset
    clock.advance(1)
    assert _trip(lim) == M15  # level reset too


def test_failures_from_one_ip_never_block_another() -> None:
    """The account is never locked: limiting is purely per source IP."""
    lim = _limiter(Clock())
    _trip(lim, "10.0.0.1")
    assert lim.blocked_for("10.0.0.1") > 0
    assert lim.blocked_for("10.0.0.2") == 0.0
    assert lim.record_failure("10.0.0.2") == 0.0


def test_window_slides() -> None:
    clock = Clock()
    lim = _limiter(clock)
    for _ in range(4):
        lim.record_failure("1.1.1.1")
    clock.advance(M15 + 1)  # all four fall out of the window
    assert lim.record_failure("1.1.1.1") == 0.0
    for _ in range(3):
        clock.advance(100)
        assert lim.record_failure("1.1.1.1") == 0.0
    clock.advance(100)
    assert lim.record_failure("1.1.1.1") == M15  # 5 within one window


def test_block_lapses_after_duration() -> None:
    clock = Clock()
    lim = _limiter(clock)
    _trip(lim)
    clock.advance(M15 - 1)
    assert lim.blocked_for("198.51.100.1") > 0
    clock.advance(2)
    assert lim.blocked_for("198.51.100.1") == 0.0


def test_state_bounded_under_many_ips() -> None:
    lim = _limiter(Clock(), max_tracked=100)
    for i in range(5000):
        lim.record_failure(f"10.{i // 65536}.{(i // 256) % 256}.{i % 256}")
        assert len(lim) <= 100
    assert len(lim) == 100


def test_expired_entries_are_pruned() -> None:
    clock = Clock()
    lim = _limiter(clock, max_tracked=10)
    for i in range(10):
        lim.record_failure(f"10.0.0.{i}")
    clock.advance(H24 + 1)
    lim.record_failure("10.9.9.9")
    assert len(lim) == 1


def test_eviction_prefers_unblocked_over_blocked() -> None:
    lim = _limiter(Clock(), max_tracked=3)
    _trip(lim, "9.9.9.9")  # oldest, but blocked
    lim.record_failure("1.0.0.1")
    lim.record_failure("1.0.0.2")
    lim.record_failure("1.0.0.3")  # overflow: evicts an unblocked one
    assert lim.blocked_for("9.9.9.9") > 0


def test_disabled_limiter_never_blocks() -> None:
    lim = _limiter(Clock(), enabled=False)
    for _ in range(50):
        assert lim.record_failure("1.1.1.1") == 0.0
    assert lim.blocked_for("1.1.1.1") == 0.0
    assert len(lim) == 0


def test_block_logs_once_without_per_attempt_noise(caplog: pytest.LogCaptureFixture) -> None:
    lim = _limiter(Clock())
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        _trip(lim, "203.0.113.7")
        for _ in range(20):
            lim.blocked_for("203.0.113.7")
    msgs = [r for r in caplog.records if r.name == "pyexchangeserver.authlimit"]
    assert len(msgs) == 1 and msgs[0].levelno == logging.WARNING
    assert "203.0.113.7" in msgs[0].getMessage() and "900" in msgs[0].getMessage()


def test_ipv6_same_64_shares_one_budget() -> None:
    lim = _limiter(Clock())
    addrs = [f"2001:db8:1:2::{i}" for i in range(1, 6)]
    durations = [lim.record_failure(a) for a in addrs]
    assert durations[:4] == [0.0] * 4 and durations[4] == M15
    assert all(lim.blocked_for(a) > 0 for a in addrs)
    assert lim.blocked_for("2001:db8:1:2:ffff:ffff:ffff:ffff") > 0


def test_ipv6_different_64s_are_independent() -> None:
    lim = _limiter(Clock())
    _trip(lim, "2001:db8:1:2::1")
    assert lim.blocked_for("2001:db8:1:3::1") == 0.0
    assert lim.record_failure("2001:db8:1:3::1") == 0.0


def test_ipv4_not_aggregated() -> None:
    lim = _limiter(Clock())
    _trip(lim, "192.0.2.1")
    assert lim.blocked_for("192.0.2.2") == 0.0
    assert lim.key_for("192.0.2.1") == "192.0.2.1"


def test_ipv4_mapped_ipv6_keyed_as_ipv4() -> None:
    lim = _limiter(Clock())
    assert lim.key_for("::ffff:1.2.3.4") == "1.2.3.4"
    for _ in range(3):
        lim.record_failure("1.2.3.4")
    lim.record_failure("::ffff:1.2.3.4")
    assert lim.record_failure("1.2.3.4") == M15
    assert lim.blocked_for("::ffff:1.2.3.4") > 0
    assert lim.blocked_for("::ffff:1.2.3.5") == 0.0


def test_zone_id_parses_and_does_not_raise() -> None:
    lim = _limiter(Clock())
    assert lim.key_for("fe80::1%eth0") == lim.key_for("fe80::2") == "fe80::/64"
    assert _trip(lim, "fe80::1%eth0") == M15
    assert lim.blocked_for("fe80::9") > 0


@pytest.mark.parametrize("bad", ["garbage", "1.2.3", "::g", "%", "", "999.1.1.1", "a%b%c"])
def test_garbage_address_never_raises_and_is_limited_by_raw_string(bad: str) -> None:
    lim = _limiter(Clock())
    assert lim.key_for(bad) == bad  # unparseable -> raw string
    lim.blocked_for(bad)
    lim.record_success(bad)
    if bad:
        assert _trip(lim, bad) == M15
        assert lim.blocked_for(bad) > 0
        assert lim.blocked_for("other-garbage") == 0.0


def test_isolation_holds_across_families() -> None:
    lim = _limiter(Clock())
    _trip(lim, "192.0.2.1")
    _trip(lim, "2001:db8::1")
    assert lim.blocked_for("192.0.2.2") == 0.0
    assert lim.blocked_for("2001:db9::1") == 0.0
    assert lim.blocked_for("198.51.100.1") == 0.0


# --- config -----------------------------------------------------------------


def test_config_defaults_match_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    for n in ("", "_THRESHOLD", "_WINDOW", "_BLOCKS"):
        monkeypatch.delenv(f"PYEXCHANGE_AUTH_LIMIT{n}", raising=False)
    c = Config.from_env()
    assert c.auth_limit_enabled is True
    assert (c.auth_limit_threshold, c.auth_limit_window) == (5, 900)
    assert c.auth_limit_blocks == (M15, H1, H6, H24)
    assert c.auth_limit_invalid == ()


def test_config_valid_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT", "off")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_THRESHOLD", "3")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_WINDOW", "60")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_BLOCKS", "10, 20,30")
    c = Config.from_env()
    assert c.auth_limit_enabled is False
    assert (c.auth_limit_threshold, c.auth_limit_window) == (3, 60)
    assert c.auth_limit_blocks == (10, 20, 30)
    assert c.auth_limit_invalid == ()


def test_config_invalid_values_fall_back_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT", "maybe")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_THRESHOLD", "lots")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_WINDOW", "-5")
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_BLOCKS", "10,abc")
    c = Config.from_env()
    d = Config()
    assert c.auth_limit_enabled is d.auth_limit_enabled
    assert c.auth_limit_threshold == d.auth_limit_threshold
    assert c.auth_limit_window == d.auth_limit_window
    assert c.auth_limit_blocks == d.auth_limit_blocks
    assert set(c.auth_limit_invalid) == {
        "AUTH_LIMIT",
        "AUTH_LIMIT_THRESHOLD",
        "AUTH_LIMIT_WINDOW",
        "AUTH_LIMIT_BLOCKS",
    }
    monkeypatch.setenv("PYEXCHANGE_AUTH_LIMIT_BLOCKS", "0,5")
    assert Config.from_env().auth_limit_blocks == d.auth_limit_blocks


def test_limiter_from_config() -> None:
    lim = AuthRateLimiter.from_config(Config(auth_limit_enabled=False))
    assert lim.enabled is False


# --- surfaces ---------------------------------------------------------------

PW = "correct-horse"


@pytest.fixture
def factory(tmp_path: Path):  # noqa: ANN201
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rl.db'}")
    init_schema(engine)
    f = create_session_factory(engine)
    with session_scope(f) as db:
        create_user(db, "alice@example.com", PW)
        create_user(db, "bob@example.com", PW)
    return f


@pytest.fixture
def argon_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on the argon2 verification used by every surface's authenticate()."""
    calls: list[str] = []
    real = eas_auth.verify_password

    def spy(hashed: str, password: str) -> bool:
        calls.append(password)
        return real(hashed, password)

    monkeypatch.setattr(eas_auth, "verify_password", spy)
    return calls


def _smtp_auth(
    factory,
    limiter: AuthRateLimiter,
    ip: str,
    login: str,
    password: str,  # noqa: ANN001
) -> AuthResult:
    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    setattr(session, "peer", (ip, 4242))  # noqa: B010 - real peers are tuples
    return SmtpAuthenticator(factory, limiter=limiter)(
        SMTP(InboundHandler(factory)),
        session,
        Envelope(),
        "LOGIN",
        LoginPassword(login.encode(), password.encode()),
    )


# The limiter counts DISTINCT failed credentials (authlimit, "Distinct credentials"): a
# device repeating one stale password never counts twice. Every test below that needs to
# trip the limit therefore guesses a different password each time -- what brute force
# does -- via `_guess(i)`; the repeat-doesn't-count behaviour is covered separately in
# tests/server/test_auth_limit_distinct.py.
def _guess(i: int) -> str:
    return f"wrong-{i}"


def test_smtp_blocked_ip_gets_uniform_transient_reply_and_skips_argon2(
    factory,
    argon_calls: list[str],  # noqa: ANN001
) -> None:
    lim = _limiter(Clock())
    for i in range(5):
        assert not _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", _guess(i)).success
    assert len(argon_calls) == 5
    # Blocked: right password, wrong password, unknown user -> same reply, and
    # the correct password is NOT accepted (no bypass). argon2 never runs.
    for login, pw in [
        ("alice@example.com", PW),
        ("alice@example.com", "wrong"),
        ("nobody@example.com", "x"),
    ]:
        r = _smtp_auth(factory, lim, "203.0.113.5", login, pw)
        assert r.success is False and r.handled is False
        assert r.message == AUTH_BLOCKED_REPLY
    assert len(argon_calls) == 5


def test_account_is_never_locked_by_another_ip(factory) -> None:  # noqa: ANN001
    """Failures against alice from IP A must not stop alice logging in from IP B."""
    lim = _limiter(Clock())
    for i in range(20):
        _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", _guess(i))
    assert lim.blocked_for("203.0.113.5") > 0
    ok = _smtp_auth(factory, lim, "198.51.100.77", "alice@example.com", PW)
    assert ok.success is True


def test_smtp_success_resets_budget(factory) -> None:  # noqa: ANN001
    lim = _limiter(Clock())
    for i in range(4):
        _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", _guess(i))
    assert _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", PW).success
    for i in range(4, 8):
        _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", _guess(i))
    assert lim.blocked_for("203.0.113.5") == 0.0


def test_smtp_disabled_limiter_never_blocks(factory) -> None:  # noqa: ANN001
    lim = _limiter(Clock(), enabled=False)
    for i in range(10):
        _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", _guess(i))
    assert _smtp_auth(factory, lim, "203.0.113.5", "alice@example.com", PW).success


@pytest_asyncio.fixture
async def smtps(factory) -> AsyncIterator[tuple[int, ssl.SSLContext, AuthRateLimiter]]:  # noqa: ANN001
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    lim = AuthRateLimiter(threshold=2)
    handler = MsaHandler(factory, limiter=lim)
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )
    try:
        yield server.sockets[0].getsockname()[1], client_ctx, lim
    finally:
        server.close()
        await server.wait_closed()


async def _wire_auth(port: int, ctx: ssl.SSLContext, login: str, password: str) -> str:
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", port, ssl=ctx, server_hostname="localhost"
    )
    try:
        await reader.readline()  # 220
        writer.write(b"EHLO test\r\n")
        await writer.drain()
        while not (await reader.readline()).startswith(b"250 "):
            pass
        blob = base64.b64encode(b"\0" + login.encode() + b"\0" + password.encode())
        writer.write(b"AUTH PLAIN " + blob + b"\r\n")
        await writer.drain()
        return (await reader.readline()).decode().strip()
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def test_smtp_wire_454_when_blocked_even_with_correct_password(smtps) -> None:  # noqa: ANN001
    port, ctx, _ = smtps
    for i in range(2):
        assert (await _wire_auth(port, ctx, "alice@example.com", _guess(i))).startswith("535")
    for pw in (PW, "bad"):
        reply = await _wire_auth(port, ctx, "alice@example.com", pw)
        assert reply == AUTH_BLOCKED_REPLY and reply.startswith("454 4.7.0")
