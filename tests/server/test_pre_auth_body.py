"""Authenticate BEFORE reading the request body.

With the app-wide body cap raised to 64 MiB, a handler that ``await request.read()``s
before checking credentials lets an unauthenticated client make the server buffer up
to 64 MiB per request. EAS, EWS and Autodiscover now check the Authorization header
first (it needs no body) and answer 401 without touching the body. Autodiscover POX
requests are tiny, so its read is additionally bounded at 64 KiB regardless of the
app-wide cap.

"Never reads the body" is asserted deterministically: the raw request declares a
2 MB Content-Length but sends a few bytes and stops. A handler that tried to read
would block waiting for the rest; the 401 must arrive anyway.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.autodiscover.pox import MAX_REQUEST_BYTES
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

TWO_MB = 2 * 1024 * 1024
AD_PATH = "/autodiscover/autodiscover.xml"


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


GOOD = _basic("alice@example.com", "pw")
BAD_PASSWORD = _basic("alice@example.com", "nope")
UNKNOWN_USER = _basic("mallory@example.com", "pw")


def _eas_url(command: str = "FolderSync") -> str:
    query = build_base64_query(
        EasQuery(command=command, device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


ENDPOINTS = [
    pytest.param(_eas_url(), 'Basic realm="ActiveSync"', id="eas"),
    pytest.param(EWS_PATH, 'Basic realm="pyexchangeserver"', id="ews"),
    pytest.param(AD_PATH, 'Basic realm="pyexchangeserver"', id="autodiscover"),
]


@pytest_asyncio.fixture
async def server(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    """EAS + EWS + Autodiscover mounted on ONE app, as ``__main__`` serves them."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'pre.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    app = build_eas_app(factory)
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


async def _raw_status(
    client: TestClient, path: str, headers: dict[str, str], *, claimed: int, sent: bytes
) -> tuple[int, str]:
    """POST declaring ``claimed`` body bytes but sending only ``sent``; return the
    (status, WWW-Authenticate-or-empty) the server answers with.

    A server that reads the body blocks until the rest arrives, which never
    happens: ``wait_for`` turns that into a test failure instead of a hang.
    """
    server = client.server
    reader, writer = await asyncio.open_connection(server.host, server.port)
    try:
        head = [f"POST {path} HTTP/1.1", "Host: test", f"Content-Length: {claimed}"]
        head += [f"{k}: {v}" for k, v in headers.items()]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + sent)
        await writer.drain()
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    finally:
        writer.close()
    lines = raw_head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    challenge = next(
        (line.partition(":")[2].strip() for line in lines if line.lower().startswith("www-auth")),
        "",
    )
    return status, challenge


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
@pytest.mark.parametrize(
    "creds", [{}, BAD_PASSWORD, UNKNOWN_USER], ids=["no-creds", "bad-password", "unknown-user"]
)
async def test_unauthenticated_2mb_post_is_401(
    server: tuple[sessionmaker[Session], TestClient],
    path: str,
    challenge: str,
    creds: dict[str, str],
) -> None:
    _factory, client = server
    resp = await client.post(path, data=b"a" * TWO_MB, headers=creds)
    assert resp.status == 401
    assert resp.headers["WWW-Authenticate"] == challenge


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
@pytest.mark.parametrize(
    "creds", [{}, BAD_PASSWORD, UNKNOWN_USER], ids=["no-creds", "bad-password", "unknown-user"]
)
async def test_unauthenticated_request_never_reads_the_body(
    server: tuple[sessionmaker[Session], TestClient],
    path: str,
    challenge: str,
    creds: dict[str, str],
) -> None:
    _factory, client = server
    status, got_challenge = await _raw_status(client, path, creds, claimed=TWO_MB, sent=b"<partial")
    assert status == 401
    assert got_challenge == challenge


async def test_eas_invalid_query_is_still_400_without_reading_the_body(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    """The query/version validations stay ahead of auth (wire behaviour unchanged)."""
    _factory, client = server
    status, _ = await _raw_status(client, EAS_PATH, {}, claimed=TWO_MB, sent=b"x")
    assert status == 400


# --- authenticated paths are unchanged --------------------------------------


async def test_authenticated_requests_still_work_on_every_endpoint(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    _factory, client = server
    eas = EasClient(client, username="alice@example.com", password="pw")
    response = await eas.folder_sync()
    assert response.tag == "FolderSync"

    ews = EwsClient(client, username="alice@example.com", password="pw")
    (folder,) = await ews.get_folder("inbox")
    assert folder.get("ResponseClass") == "Success"

    resp = await client.post(AD_PATH, data=_pox(), headers=GOOD)
    assert resp.status == 200
    assert "MobileSync" in await resp.text()


async def test_wrong_password_after_a_good_login_is_still_401(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    """The verified-credential cache must not let a wrong password ride a warm entry."""
    _factory, client = server
    assert (await client.post(AD_PATH, data=_pox(), headers=GOOD)).status == 200
    assert (await client.post(AD_PATH, data=_pox(), headers=BAD_PASSWORD)).status == 401
    assert (await client.post(EWS_PATH, data=b"<x/>", headers=BAD_PASSWORD)).status == 401


# --- Autodiscover: its own 64 KiB bound --------------------------------------


def _pox(padding: int = 0) -> bytes:
    ns = "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
    pad = f"<!--{'a' * padding}-->" if padding else ""
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<Autodiscover xmlns="{ns}"><Request>{pad}'
        f"<EMailAddress>alice@example.com</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
        f"</Request></Autodiscover>"
    ).encode()


async def test_autodiscover_body_just_under_the_bound_is_served(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    _factory, client = server
    body = _pox(MAX_REQUEST_BYTES - len(_pox()) - 16)
    assert len(body) <= MAX_REQUEST_BYTES
    resp = await client.post(AD_PATH, data=body, headers=GOOD)
    assert resp.status == 200
    assert SafeET.fromstring(await resp.text()) is not None


async def test_autodiscover_authenticated_body_over_64kib_is_413(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    _factory, client = server
    resp = await client.post(AD_PATH, data=_pox(MAX_REQUEST_BYTES), headers=GOOD)
    assert resp.status == 413


async def test_autodiscover_bound_applies_to_chunked_bodies(
    server: tuple[sessionmaker[Session], TestClient],
) -> None:
    """No Content-Length to reject on up front: the bounded read must stop it."""
    _factory, client = server

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(MAX_REQUEST_BYTES // 4096 + 4):
            yield b"a" * 4096

    resp = await client.post(AD_PATH, data=chunks(), headers=GOOD)
    assert resp.status == 413


async def test_autodiscover_bound_is_independent_of_the_app_wide_cap(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ad.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    app = web.Application(client_max_size=64 * 1024 * 1024)  # generous app-wide cap
    add_autodiscover_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.post(AD_PATH, data=_pox(MAX_REQUEST_BYTES), headers=GOOD)
        assert resp.status == 413
    finally:
        await client.close()
