"""Silent connections to port 465 are neither counted nor cheap, before any limiter.

Attacker: an anonymous internet client (one host). 465 is the one TLS listener of the process
that faces the internet directly. ``__main__`` binds it with ``loop.create_server(...,
ssl=ssl_ctx)``, so for every accepted socket asyncio builds an ``SSLProtocol`` (a zero-filled
256 KiB read buffer plus a server-side ``SSLObject``: about 300 KiB resident in all) and an
aiosmtpd ``SMTP`` object, and it calls ``connection_made`` only after the TLS handshake.
``GuardedSMTP.connection_made`` is the only place ``SmtpGuard.admit`` (10 concurrent
connections per address) runs, so a client that connects and never sends a ClientHello is never
counted, and asyncio holds it for its default 60 s handshake timeout. The live process has a
soft ``RLIMIT_NOFILE`` of 1024 (``/proc/<pid>/limits``; ``LimitNOFILE=524288`` is only the hard
limit and Python never raises the soft one): measured on the production listeners under that
limit, 1,111 silent connections from ONE address filled all 1,024 descriptors (+313 KiB resident
each) and the server stopped greeting on 25 and 587 for the ~60 s until the first ones timed out,
so an attacker who reconnects at ~17 connections a second keeps every listener of the process
(also 8443 / 8444, which share the descriptor table) refused; ~13,000 would exhaust the box's
memory, which the unit's new ``MemoryHigh=1536M`` / ``MemoryMax=2G`` (2026-10-24) now confines to
this service. The firewall rule added the same day (at most 20 simultaneous connections to 465 per
source address, per /64 for IPv6, runtime only until its boot unit is installed) means one address
can now hold 20 of them; it takes about 51 source addresses to reach the descriptor limit, and the
rule does not exist in the code: the repo has to bound this itself.

Secure behaviour asserted here, against the listeners the production startup path really binds
(``main()`` with ``web.run_app`` captured, then the app's startup hooks run; nothing is
re-implemented in the test):

1. a connection is admitted or refused by the per-address limit BEFORE any TLS state is allocated:
   one address that opens many silent connections to 465 holds at most ``max_connections`` of them
   (and at most that many ``SSLProtocol`` buffers), and the surplus is closed at once, as on 25
   and 587;
2. a connection that never completes the TLS handshake is dropped within a short time (asyncio's
   default of 60 s is far too long to hold a socket and ~300 KiB for an unauthenticated peer).

Test 3 passes today: it guards the obvious regressions of fix 1 (a place that is never released, or
a TLS client that can no longer connect).

The harness mirrors ``tests/server/test_longpoll_shutdown.py`` (``main()`` with ``web.run_app``
captured). The only departure from production is the guard, built with ``exempt_loopback=False``
(loopback is never limited in production, and every test client is on loopback).
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import selectors
import socket
import ssl
import time
import weakref
from asyncio import sslproto
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

import aiosmtplib
import pytest
import trustme
from aiohttp import web

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.smtp.limits import SmtpGuard, SmtpLimits

#: ``PYEXCHANGE_SMTP_MAX_CONNECTIONS`` in these tests (the production default is 10).
LIMIT = 3
#: Silent connections the one attacking address opens.
FLOOD = 12
#: How long a connection that the server is going to answer or close gets to do so.
SETTLE = 1.0
#: A connection that has not completed (or started) TLS within this many seconds is dropped.
MAX_HANDSHAKE_SECONDS = 25.0
#: Test 2 runs the event loop's clock this many times faster than the wall clock.
CLOCK_SCALE = 20.0


@dataclass
class Served:
    port_25: int
    port_587: int
    port_465: int
    guard: SmtpGuard
    client_ctx: ssl.SSLContext
    #: every ``asyncio.sslproto.SSLProtocol`` built (each pins a 256 KiB buffer while it is alive)
    tls_states: weakref.WeakSet[sslproto.SSLProtocol]


def _free_ports(count: int) -> list[int]:
    socks = [socket.socket() for _ in range(count)]
    try:
        for sock in socks:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in socks]
    finally:
        for sock in socks:
            sock.close()


@contextlib.asynccontextmanager
async def _production_smtp_listeners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Served]:
    """The listeners ``main()`` binds on 25, 587 and 465 (loopback, ephemeral ports)."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", "127.0.0.1")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    leaf.private_key_and_cert_chain_pem.write_to_path(str(cert))
    leaf.private_key_pem.write_to_path(str(key))
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    port_25, port_587, port_465 = _free_ports(3)
    settings = {
        "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'ops1.db'}",
        "TLS_CERT": str(cert),
        "TLS_KEY": str(key),
        "HELO_NAME": "mail.example.test",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(port_25),
        "MSA_HOST": "127.0.0.1",
        "MSA_SUBMISSION_PORT": str(port_587),
        "MSA_SMTPS_PORT": str(port_465),
        "SMTP_MAX_CONNECTIONS": str(LIMIT),
        "SMTP_CONNECTIONS_PER_MINUTE": "100000",
    }
    for name, value in settings.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    guards: list[SmtpGuard] = []

    def guard_from_config(cls: type[SmtpGuard], config: object) -> SmtpGuard | None:
        limits = SmtpLimits.from_config(config)  # ty: ignore[invalid-argument-type]
        guard = cls(limits, exempt_loopback=False) if limits.enabled else None
        if guard is not None:
            guards.append(guard)
        return guard

    monkeypatch.setattr(SmtpGuard, "from_config", classmethod(guard_from_config))
    tls_states: weakref.WeakSet[sslproto.SSLProtocol] = weakref.WeakSet()
    real_init = sslproto.SSLProtocol.__init__

    def recording_init(self: sslproto.SSLProtocol, *args: object, **kwargs: object) -> None:
        real_init(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]
        tls_states.add(self)

    monkeypatch.setattr(sslproto.SSLProtocol, "__init__", recording_init)
    assert server_main.main([]) == 0
    (app,) = captured
    runner = web.AppRunner(app)
    await runner.setup()  # runs the startup hooks: the SMTP / MSA binds
    try:
        assert len(guards) == 1, (
            f"harness: {len(guards)} SmtpGuards built; every listener must share one"
        )
        yield Served(port_25, port_587, port_465, guards[0], client_ctx, tls_states)
    finally:
        await runner.cleanup()


async def _until(condition: Callable[[], bool], seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def _first_line(reader: asyncio.StreamReader) -> bytes | None:
    """The first line a plaintext listener sends; ``None`` = nothing within SETTLE."""
    try:
        return await asyncio.wait_for(reader.readline(), SETTLE)
    except TimeoutError:
        return None
    except ConnectionError:
        return b""


async def _fate(reader: asyncio.StreamReader) -> str:
    """``held`` = the server neither answered nor closed within SETTLE."""
    try:
        data = await asyncio.wait_for(reader.read(1), SETTLE)
    except TimeoutError:
        return "held"
    except ConnectionError:
        return "closed"
    return "answered" if data else "closed"


async def test_ops1_idle_465_connections_are_admitted_by_the_per_address_limit_before_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One address opens FLOOD silent connections to 465: at most ``max_connections`` (3) of them
    may be held and at most that many TLS buffers allocated; the rest are refused before TLS."""
    async with _production_smtp_listeners(tmp_path, monkeypatch) as served:
        # Control: the very same flood against 587 (plaintext until STARTTLS) is cut at the limit,
        # so the guard is in force in this harness and only the 465 path can explain what follows.
        host = "127.0.0.1"
        control = [await asyncio.open_connection(host, served.port_587) for _ in range(FLOOD)]
        lines = [await _first_line(reader) for reader, _writer in control]
        greeted = sum(1 for line in lines if line is not None and line.startswith(b"220"))
        for _reader, writer in control:
            writer.close()
        assert greeted == LIMIT, f"harness: the guard admitted {greeted} of {FLOOD} on 587"
        assert await _until(lambda: served.guard.open_connections(host) == 0)

        flood = [await asyncio.open_connection(host, served.port_465) for _ in range(FLOOD)]
        fates = await asyncio.gather(*(_fate(reader) for reader, _writer in flood))
        gc.collect()
        held = fates.count("held")
        tls_states = len(served.tls_states)
        pinned_mib = tls_states * sslproto.SSLProtocol.max_size / 2**20
        counted = served.guard.open_connections(host)
        try:
            assert held <= LIMIT and tls_states <= LIMIT, (
                f"one address opened {FLOOD} silent connections to 465 "
                f"(per-address limit {LIMIT}): the server holds {held} of them open and "
                f"{tls_states} TLS states ({pinned_mib:.1f} MiB of 256 KiB SSL buffers, ~300 KiB "
                f"resident each) before any limiter ran (the guard counts {counted} open "
                f"connections from this address); the same flood on 587 was cut at {LIMIT}"
            )
        finally:
            for _reader, writer in flood:
                writer.close()
            await asyncio.sleep(0.05)


class _ScaledSelector(selectors.DefaultSelector):
    """The selector of a loop whose clock runs CLOCK_SCALE times faster than the wall clock."""

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        return super().select(None if timeout is None else timeout / CLOCK_SCALE)


class _FastClockLoop(asyncio.SelectorEventLoop):
    """Timers (call_later, wait_for, SSL handshake timeouts) fire CLOCK_SCALE times sooner."""

    def __init__(self) -> None:
        super().__init__(_ScaledSelector())

    def time(self) -> float:
        return time.monotonic() * CLOCK_SCALE


def test_ops1_a_silent_connection_to_465_is_dropped_within_a_short_handshake_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that connects to 465 and never sends a ClientHello is dropped within 25 s.

    The event loop's clock runs 20 times fast, so a 60 s asyncio timeout fires after 3 s of wall
    time and a 10 s one after 0.5 s; the bound is judged on the loop's own clock."""

    async def scenario() -> None:
        async with _production_smtp_listeners(tmp_path, monkeypatch) as served:
            loop = asyncio.get_running_loop()
            reader, writer = await asyncio.open_connection("127.0.0.1", served.port_465)
            started = loop.time()
            try:
                await asyncio.wait_for(reader.read(1), MAX_HANDSHAKE_SECONDS)
            except TimeoutError:
                dropped = False
            except ConnectionError:
                dropped = True
            else:
                dropped = True
            waited = loop.time() - started
            writer.close()
            assert dropped, (
                f"a connection that sent no ClientHello was still held after {waited:.0f} s on "
                f"the loop's clock (bound {MAX_HANDSHAKE_SECONDS:.0f} s): asyncio's default 60 s "
                f"handshake timeout applies to 465, so the socket, its ~300 KiB and a file "
                f"descriptor stay pinned for a peer that never speaks"
            )
            assert await _until(lambda: served.guard.open_connections("127.0.0.1") == 0)

    loop = _FastClockLoop()
    try:
        loop.run_until_complete(scenario())
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


async def test_ops1_guard_a_tls_client_is_served_and_the_places_are_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard for the fix (passes today): silent connections that go away free their
    places, and a real client then completes TLS on 465 and sees AUTH advertised."""
    async with _production_smtp_listeners(tmp_path, monkeypatch) as served:
        idle = [await asyncio.open_connection("127.0.0.1", served.port_465) for _ in range(LIMIT)]
        await asyncio.sleep(0.1)
        for _reader, writer in idle:
            writer.close()
        assert await _until(lambda: served.guard.open_connections("127.0.0.1") == 0)
        client = aiosmtplib.SMTP(
            hostname="127.0.0.1",
            port=served.port_465,
            use_tls=True,
            tls_context=served.client_ctx,
        )
        await client.connect()
        try:
            await client.ehlo()
            assert client.supports_extension("auth")
        finally:
            await client.quit()
        assert await _until(lambda: served.guard.open_connections("127.0.0.1") == 0)
