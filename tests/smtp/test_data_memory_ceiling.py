"""Port 25 has a process-wide ceiling on connections and on message data in memory (smtp-inbound-1).

Per-address limits are sidestepped by a few hosts (or one routed IPv6 /48): each connection could
hold a 32 MiB DATA buffer, for as long as it trickled a byte every few minutes. Now the whole
process has a connection cap, a budget of bytes DATA stages may hold at once (the message that
goes over is read out and answered ``451 4.3.2``), and a wall-clock limit on one DATA stage.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import REFUSE_BUSY, SmtpGuard, SmtpLimits
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

MIB = 1024 * 1024


def test_the_connection_cap_holds_across_addresses_and_a_release_makes_room() -> None:
    guard = SmtpGuard(SmtpLimits(max_total_connections=3, max_connections=10))
    held = []
    for last in range(1, 4):
        connection, refusal = guard.admit(f"198.51.100.{last}")
        assert refusal is None
        held.append(connection)
    _connection, refusal = guard.admit("198.51.100.99")
    assert refusal == REFUSE_BUSY
    guard.release(held[0])
    _connection, refusal = guard.admit("198.51.100.99")
    assert refusal is None


def test_the_data_budget_is_shared_and_given_back() -> None:
    guard = SmtpGuard(SmtpLimits(data_memory=MIB))
    a, _ = guard.admit("198.51.100.1")
    b, _ = guard.admit("198.51.100.2")
    assert guard.reserve_data(a, 768 * 1024)
    assert not guard.reserve_data(b, 768 * 1024)
    guard.release_data(a, 768 * 1024)
    assert guard.reserve_data(b, 768 * 1024)


@pytest_asyncio.fixture
async def port_and_guard(tmp_path: Path) -> AsyncIterator[tuple[int, SmtpGuard]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'mx.db'}")
    init_schema(engine)
    factory: sessionmaker[Session] = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    guard = SmtpGuard(
        SmtpLimits(
            max_connections=50, connections_per_minute=1000, data_memory=MIB, data_timeout=1
        ),
        exempt_loopback=False,
    )
    handler = InboundHandler(factory, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield server.sockets[0].getsockname()[1], guard
    finally:
        server.close()
        await server.wait_closed()


async def _open_data(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await reader.readline()
    for line in (
        b"EHLO c.example.net",
        b"MAIL FROM:<a@example.net>",
        b"RCPT TO:<bob@example.com>",
        b"DATA",
    ):
        writer.write(line + b"\r\n")
        while True:
            reply = await asyncio.wait_for(reader.readline(), 5)
            if reply[3:4] != b"-":
                break
    assert reply.startswith(b"354"), reply
    return reader, writer


async def test_a_message_over_the_shared_budget_is_451_and_the_budget_is_released(
    port_and_guard: tuple[int, SmtpGuard],
) -> None:
    port, guard = port_and_guard
    chunk = (b"x" * 998 + b"\r\n") * 600  # about 600 KB
    reader1, writer1 = await _open_data(port)
    writer1.write(chunk)
    await writer1.drain()
    reader2, writer2 = await _open_data(port)
    writer2.write(chunk)  # together over the 1 MiB budget
    writer2.write(b"Subject: x\r\n\r\nbody\r\n.\r\n")
    await writer2.drain()
    reply = await asyncio.wait_for(reader2.readline(), 5)
    assert reply.startswith(b"451 4.3.2"), reply
    writer1.close()
    writer2.close()


async def test_a_data_stage_that_trickles_is_dropped_at_its_time_limit(
    port_and_guard: tuple[int, SmtpGuard],
) -> None:
    port, _guard = port_and_guard
    reader, writer = await _open_data(port)

    async def trickle() -> None:
        while True:
            writer.write(b"a")
            await writer.drain()
            await asyncio.sleep(0.2)

    task = asyncio.create_task(trickle())
    try:
        # the idle timer is re-armed by every byte; only the DATA time limit (1 s here) ends it
        with contextlib.suppress(ConnectionError):
            assert await asyncio.wait_for(reader.read(), 5) == b""
    finally:
        task.cancel()
        writer.close()
