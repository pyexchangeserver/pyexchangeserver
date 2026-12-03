"""Direct mode's listeners hold a bounded number of connections for a bounded time.

Their servers were bare aiohttp ``Server`` objects: no cap on open connections, and a connection
that sent nothing, or half a request, lived for aiohttp's default keep-alive of 3630 s (about
300 KiB each with TLS). Now every listener of the process shares a cap (in all and per client
address), a connection that sends nothing is let go after ``IDLE_TIMEOUT``, and the TLS handshake
has 10 seconds.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import trustme
from aiohttp import web

from pyexchangeserver.adminops.acme import ChallengeResponder
from pyexchangeserver.direct import serve_direct

WEB_HOST = "webmail.example.test"


def _cert(tmp_path: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    trustme.CA().issue_cert("127.0.0.1").configure_cert(context)
    return context


def _ports(n: int) -> list[int]:
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def _app() -> web.Application:
    async def hello(_request: web.Request) -> web.Response:
        return web.Response(text="hi")

    app = web.Application()
    app.router.add_get("/", hello)
    return app


@pytest.fixture
async def listeners(tmp_path: Path) -> AsyncIterator[tuple[int, int]]:
    https, http = _ports(2)
    stop, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(
        serve_direct(
            _app(),
            _app(),
            web_host=WEB_HOST,
            hosts=("127.0.0.1",),
            https_port=https,
            http_port=http,
            ssl_context=_cert(tmp_path),
            responder=ChallengeResponder(),
            shutdown_timeout=1.0,
            stop=stop,
            ready=ready,
            max_connections=5,
            max_per_address=4,
            idle_timeout=1.0,
        )
    )
    await asyncio.wait_for(ready.wait(), 10)
    yield https, http
    stop.set()
    await asyncio.wait_for(task, 10)


async def _closed(reader: asyncio.StreamReader, within: float) -> bool:
    try:
        data = await asyncio.wait_for(reader.read(1), within)
    except TimeoutError:
        return False
    except ConnectionError:
        return True
    return data == b""


async def test_a_connection_that_sends_nothing_or_half_a_request_is_let_go(
    listeners: tuple[int, int],
) -> None:
    _https, http = listeners
    silent_r, silent_w = await asyncio.open_connection("127.0.0.1", http)
    half_r, half_w = await asyncio.open_connection("127.0.0.1", http)
    half_w.write(b"POST / HTTP/1.1\r\nHost: x")
    await half_w.drain()
    assert await _closed(silent_r, 5), "an idle connection must not live an hour"
    assert await _closed(half_r, 5), "half a request must not hold a connection an hour"
    silent_w.close()
    half_w.close()


async def test_connections_past_the_per_address_cap_are_refused_and_a_close_makes_room(
    listeners: tuple[int, int],
) -> None:
    _https, http = listeners
    held = [await asyncio.open_connection("127.0.0.1", http) for _ in range(4)]
    over_r, over_w = await asyncio.open_connection("127.0.0.1", http)
    assert await _closed(over_r, 3), "the fifth connection of one address is refused"
    held[0][1].close()
    await asyncio.sleep(0.3)
    reader, writer = await asyncio.open_connection("127.0.0.1", http)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    assert b"HTTP/1.1 308" in await asyncio.wait_for(reader.read(100), 3)
    for _r, w in held[1:]:
        w.close()
    writer.close()
    over_w.close()
