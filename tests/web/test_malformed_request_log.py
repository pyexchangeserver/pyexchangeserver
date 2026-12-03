"""A request the HTTP parser refuses is one INFO line, not an ERROR with a traceback.

On the open internet a scanner sends an HTTP/2 preface or a malformed request line to 443 several
times a day; the server answers 400 and nothing is wrong with it. aiohttp logs each at ERROR with a
traceback, which buries the errors that matter (a real device's 500 looked the same in the log).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import pytest
from aiohttp import web
from aiohttp.http_exceptions import BadHttpMessage
from aiohttp.test_utils import TestServer

from pyexchangeserver import logfilters

H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\x00\x18\x04\x00\x00\x00\x00\x00"


async def _raw(server: TestServer, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection(server.host, server.port)
    writer.write(data)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(200), 5)
    writer.close()
    return answer


@pytest.fixture
async def server() -> AsyncIterator[TestServer]:
    logfilters.install()
    app = web.Application()

    async def ok(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", ok)
    srv = TestServer(app)
    await srv.start_server()
    yield srv
    await srv.close()


@pytest.mark.parametrize(
    ("probe", "logged"),
    [
        (H2_PREFACE, True),  # what the scanners sent the live server
        (b"GET /\x00bad HTTP/1.1\r\nHost: x\r\n\r\n", True),
        (b"NOT A REQUEST\r\n\r\n", False),  # aiohttp logs nothing for this one at all
    ],
    ids=["http2-preface", "bad-url", "garbage"],
)
async def test_a_refused_request_is_one_info_line_without_a_traceback(
    server: TestServer, probe: bytes, logged: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="aiohttp.server")
    answer = await _raw(server, probe)
    assert answer.split(b"\r\n", 1)[0].endswith(b" 400 Bad Request")
    await asyncio.sleep(0.05)
    records = [r for r in caplog.records if r.name == "aiohttp.server"]
    assert all(r.levelno == logging.INFO and r.exc_info is None for r in records)
    assert bool(records) == logged
    if logged:
        line = records[0].getMessage()
        assert line.startswith("malformed HTTP request from ") and "refused (400)" in line


def test_other_errors_pass_through_unchanged() -> None:
    f = logfilters.MalformedRequestFilter()
    try:
        raise RuntimeError("a real bug")
    except RuntimeError:
        import sys

        rec = logging.LogRecord(
            "aiohttp.server",
            logging.ERROR,
            __file__,
            1,
            "Error handling request from %s",
            ("192.0.2.1",),
            sys.exc_info(),
        )
    assert f.filter(rec) and rec.levelno == logging.ERROR and rec.exc_info is not None


def test_a_parser_error_is_rewritten_with_peer_and_reason() -> None:
    f = logfilters.MalformedRequestFilter()
    exc = BadHttpMessage("Pause on PRI/Upgrade:\n\n    b'\\x00\\x00'\n      ^")
    rec = logging.LogRecord(
        "aiohttp.server",
        logging.ERROR,
        __file__,
        1,
        "Error handling request from %s",
        ("198.51.100.7",),
        (type(exc), exc, None),
    )
    assert f.filter(rec)
    assert rec.levelname == "INFO" and rec.exc_info is None
    assert rec.getMessage() == (
        "malformed HTTP request from 198.51.100.7 refused (400): "
        "Pause on PRI/Upgrade: b'\\x00\\x00' ^"
    )


def test_installing_twice_adds_one_filter() -> None:
    logfilters.install()
    logfilters.install()
    server = logging.getLogger("aiohttp.server")
    assert sum(isinstance(x, logfilters.MalformedRequestFilter) for x in server.filters) == 1
