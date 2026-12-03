"""A client that hangs up mid-request is not an HTTP 500.

Seen on the live box: a client dropped while its request body was still arriving and
``request.read()`` raised ``ConnectionResetError: Connection lost``; the access log recorded
``status=500`` and aiohttp logged an ERROR traceback ("Error handling request") for what is not a
server fault. Nobody is left to answer. The access line now says ``status=499`` (nginx's "client
closed request", ``in`` = the bytes that did arrive), no traceback is logged, and -- because every
handler reads its WHOLE body before it acts on it -- nothing was applied for a request whose body
never fully arrived.

The server here is run the way ``web.run_app`` runs it (``handler_cancellation=False``, an
``AppRunner`` on a real socket) and the clients are raw sockets: aiohttp's ``TestServer`` cancels
the handler task on disconnect, which hides exactly this path.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import socket
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.accesslog import (
    STATUS_CLIENT_CLOSED,
    ClientClosedRequestError,
    request_body_errors,
)
from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.config import Config
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.store import (
    Item,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.trafficcapture import TrafficCapture, install_capture

ALICE = "alice@example.com"
PASSWORD = "k2-s3cr3t-do-not-log"
AD_PATH = "/autodiscover/autodiscover.xml"
TOKEN = base64.b64encode(f"{ALICE}:{PASSWORD}".encode()).decode()
AUTH = f"Basic {TOKEN}"


@dataclass
class Rig:
    port: int
    factory: sessionmaker[Session]
    capture: TrafficCapture
    directory: Path


@pytest.fixture(autouse=True)
def _log_everything(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


@pytest_asyncio.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    """EAS + Autodiscover + EWS on one app, served as production serves it, capture ON for alice."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'k2.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
    app = build_eas_app(factory, bus=NotificationBus())
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    directory = tmp_path / "captures"
    capture = install_capture(
        app, Config(capture_mailboxes=frozenset({ALICE}), capture_dir=directory)
    )
    assert capture is not None
    runner = web.AppRunner(app, handler_cancellation=False)  # what web.run_app does
    await runner.setup()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    await web.SockSite(runner, listener).start()
    try:
        yield Rig(listener.getsockname()[1], factory, capture, directory)
    finally:
        await runner.cleanup()
        listener.close()
        engine.dispose()


# --------------------------------------------------------------------------- #
# A raw HTTP client
# --------------------------------------------------------------------------- #


def _request_head(path: str, length: int, extra: tuple[str, ...] = ()) -> bytes:
    lines = [
        f"POST {path} HTTP/1.1",
        "Host: mail.example.test",
        f"Authorization: {AUTH}",
        "User-Agent: k2-test",
        f"Content-Length: {length}",
        *extra,
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


async def _hang_up(port: int, path: str, body: bytes, *, sent: int, reset: bool = False) -> None:
    """Announce ``body`` in full, send only its first ``sent`` bytes, then drop the connection."""
    _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(_request_head(path, len(body)) + body[:sent])
    await writer.drain()
    await asyncio.sleep(0.05)  # the server has read the head and is waiting for the rest
    if reset:
        sock = writer.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.close()


async def _post(
    port: int, path: str, body: bytes, extra: tuple[str, ...] = ()
) -> tuple[int, bytes]:
    """A whole request on its own connection: the status line's code and the body."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(_request_head(path, len(body), (*extra, "Connection: close")) + body)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    head, _, payload = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), payload


def _access_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, str]]:
    return [
        dict(part.split("=", 1) for part in record.getMessage().split(" "))
        for record in caplog.records
        if record.name == "pyexchangeserver.access"
    ]


async def _wait_for_lines(caplog: pytest.LogCaptureFixture, count: int) -> list[dict[str, str]]:
    for _ in range(200):
        lines = _access_lines(caplog)
        if len(lines) >= count:
            return lines
        await asyncio.sleep(0.025)
    raise AssertionError(f"only {len(_access_lines(caplog))} access lines: wanted {count}")


def _no_server_fault(caplog: pytest.LogCaptureFixture) -> None:
    """No ERROR from the server, and no traceback attached to anything it logged."""
    faults = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not faults, [r.getMessage() for r in faults]
    traces = [r for r in caplog.records if r.exc_info and r.name.startswith("pyexchangeserver")]
    assert not traces, [r.getMessage() for r in traces]


def _no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert PASSWORD not in text
    assert TOKEN not in text
    assert "Authorization" not in text


def _create_item_envelope(subject: str = "k2 draft") -> bytes:
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:Message>'
        f"<t:Subject>{subject}</t:Subject>"
        '<t:Body BodyType="Text">' + "the body " * 400 + "</t:Body>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    return build_request_envelope(body).encode("utf-8")


def _drafts(rig: Rig) -> int:
    with session_scope(rig.factory) as session:
        return (
            session.scalar(select(func.count()).select_from(Item).where(Item.subject == "k2 draft"))
            or 0
        )


def _eas_path(command: str = "Sync") -> str:
    query = build_base64_query(
        EasQuery(command=command, device_id="DEV1", device_type="iPhone", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _captured(rig: Rig) -> list[dict[str, object]]:
    rig.capture.flush()
    records: list[dict[str, object]] = []
    for path in sorted(rig.directory.glob("*.jsonl")):
        records += [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    return records


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reset", [False, True], ids=["FIN", "RST"])
async def test_k2_a_dropped_ews_post_is_a_499_and_applies_nothing(
    rig: Rig, caplog: pytest.LogCaptureFixture, reset: bool
) -> None:
    body = _create_item_envelope()
    await _hang_up(rig.port, EWS_PATH, body, sent=len(body) // 2, reset=reset)

    (line,) = await _wait_for_lines(caplog, 1)

    assert line["proto"] == "EWS"
    assert line["status"] == str(STATUS_CLIENT_CLOSED)
    assert line["user"] == ALICE
    assert 0 < int(line["in"]) < len(body)  # what arrived, not what was promised
    assert line["out"] == "0"
    assert _drafts(rig) == 0  # the half-sent CreateItem was never run
    _no_server_fault(caplog)
    _no_secrets(caplog)


async def test_k2_the_same_request_in_full_still_works(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """The control for the test above: the setup does create the draft when the body arrives."""
    status, _payload = await _post(rig.port, EWS_PATH, _create_item_envelope())

    assert status == 200
    assert _drafts(rig) == 1
    (line,) = await _wait_for_lines(caplog, 1)
    assert line["status"] == "200"
    _no_server_fault(caplog)


async def test_k2_a_chunked_ews_post_cut_short_is_a_499_too(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    body = _create_item_envelope()
    _reader, writer = await asyncio.open_connection("127.0.0.1", rig.port)
    head = _request_head(EWS_PATH, 0).replace(b"Content-Length: 0", b"Transfer-Encoding: chunked")
    writer.write(head + f"{len(body):x}\r\n".encode() + body[:100])
    await writer.drain()
    await asyncio.sleep(0.05)
    writer.close()

    (line,) = await _wait_for_lines(caplog, 1)

    assert line["status"] == "499"
    assert _drafts(rig) == 0
    _no_server_fault(caplog)


async def test_k2_a_hang_up_before_any_body_byte_is_a_499(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    body = _create_item_envelope()
    await _hang_up(rig.port, EWS_PATH, body, sent=0)

    (line,) = await _wait_for_lines(caplog, 1)

    assert (line["status"], line["in"]) == ("499", "0")
    _no_server_fault(caplog)


async def test_k2_the_server_keeps_serving_after_a_drop(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    body = _create_item_envelope()
    for _ in range(3):
        await _hang_up(rig.port, EWS_PATH, body, sent=50)
    await _wait_for_lines(caplog, 3)

    status, _payload = await _post(rig.port, EWS_PATH, body)

    assert status == 200
    assert _drafts(rig) == 1
    assert [line["status"] for line in await _wait_for_lines(caplog, 4)] == ["499"] * 3 + ["200"]
    _no_server_fault(caplog)


# --------------------------------------------------------------------------- #
# EAS and Autodiscover
# --------------------------------------------------------------------------- #


async def test_k2_a_dropped_eas_post_is_a_499(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    body = b"\x03\x01\x6a\x00" + b"x" * 400
    await _hang_up(rig.port, _eas_path("Sync"), body, sent=60)

    (line,) = await _wait_for_lines(caplog, 1)

    assert (line["proto"], line["cmd"], line["status"]) == ("EAS", "Sync", "499")
    assert 0 < int(line["in"]) < len(body)
    _no_server_fault(caplog)
    _no_secrets(caplog)


async def test_k2_a_dropped_autodiscover_post_is_a_499(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    body = (
        '<Autodiscover xmlns="http://schemas.microsoft.com/exchange/autodiscover/mobilesync/'
        'requestschema/2006"><Request>'
        f"<EMailAddress>{ALICE}</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
        "</Request></Autodiscover>"
    ).encode()
    await _hang_up(rig.port, AD_PATH, body, sent=len(body) // 2)

    (line,) = await _wait_for_lines(caplog, 1)

    assert (line["proto"], line["status"]) == ("AUTOD", "499")
    _no_server_fault(caplog)


# --------------------------------------------------------------------------- #
# What is, and is not, a hang-up
# --------------------------------------------------------------------------- #


async def test_k2_an_undecodable_body_is_the_clients_400_not_a_500(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    status, _payload = await _post(
        rig.port, EWS_PATH, b"this is not gzip data", ("Content-Encoding: gzip",)
    )

    assert status == 400
    (line,) = await _wait_for_lines(caplog, 1)
    assert line["status"] == "400"


async def test_k2_a_gzipped_request_still_reads(rig: Rig) -> None:
    status, _payload = await _post(
        rig.port, EWS_PATH, gzip.compress(_create_item_envelope()), ("Content-Encoding: gzip",)
    )

    assert status == 200
    assert _drafts(rig) == 1


async def test_k2_an_oversize_body_is_still_a_413(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    body = b"x" * (70 * 1024)  # Autodiscover reads at most 64 KiB
    status, _payload = await _post(rig.port, AD_PATH, body)

    assert status == 413
    (line,) = await _wait_for_lines(caplog, 1)
    assert line["status"] == "413"


async def test_k2_the_translation_itself() -> None:
    """``request_body_errors``: a broken connection is a hang-up, anything else passes through."""
    for fault in (ConnectionResetError("Connection lost"), OSError(104, "reset by peer")):
        with pytest.raises(ClientClosedRequestError) as raised, request_body_errors():
            raise fault
        assert raised.value.__cause__ is fault
    with pytest.raises(ValueError, match="mine"), request_body_errors():
        raise ValueError("mine")
    with pytest.raises(web.HTTPRequestEntityTooLarge), request_body_errors():
        raise web.HTTPRequestEntityTooLarge(max_size=1, actual_size=2)


# --------------------------------------------------------------------------- #
# Capture mode
# --------------------------------------------------------------------------- #


async def test_k2_a_request_that_never_arrived_is_not_captured(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Capture mode records what a client sent for replay; a body that never arrived is nothing."""
    body = _create_item_envelope()
    await _hang_up(rig.port, EWS_PATH, body, sent=50)
    await _wait_for_lines(caplog, 1)
    assert _captured(rig) == []

    status, _payload = await _post(rig.port, EWS_PATH, body)  # the control: a whole one is
    assert status == 200
    await _wait_for_lines(caplog, 2)
    assert [r["status"] for r in _captured(rig)] == [200]
