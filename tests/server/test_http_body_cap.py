"""The HTTP request-body cap on the served EAS/EWS/Autodiscover app.

aiohttp's default ``client_max_size`` is 1 MiB, which 413'd any SendMail/Sync
or EWS CreateItem carrying a phone photo or a Mac attachment. The cap is now
``Config.http_max_body_bytes`` (``PYEXCHANGE_HTTP_MAX_BODY_BYTES``, default
64 MiB) and is passed to every ``web.Application`` that serves these protocols.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.config import DEFAULT_HTTP_MAX_BODY_BYTES, Config
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    OutboundMessage,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

TWO_MB = 2 * 1024 * 1024
SMALL_LIMIT = 16 * 1024

Fixture = tuple[sessionmaker[Session], TestClient]


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cap.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    return factory


# The body-size cap is only reached by an AUTHENTICATED request (the handlers
# authenticate before reading the body -- see test_pre_auth_body.py), so the raw
# posts below carry credentials and, for EAS, a valid query string.
_AUTH = {"Authorization": "Basic " + base64.b64encode(b"alice@example.com:pw").decode()}


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="Sync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _big_mime(size: int = TWO_MB) -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Subject"] = "photo"
    msg.set_content("see attached")
    msg.add_attachment(
        os.urandom(size), maintype="application", subtype="octet-stream", filename="photo.bin"
    )
    return msg.as_bytes()


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory = _factory(tmp_path)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory = _factory(tmp_path)
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


# --- config -----------------------------------------------------------------


def test_config_default_is_64_mib(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_HTTP_MAX_BODY_BYTES", raising=False)
    c = Config.from_env()
    assert c.http_max_body_bytes == 67108864 == DEFAULT_HTTP_MAX_BODY_BYTES
    assert c.http_max_body_invalid is False
    assert Config().http_max_body_bytes == 67108864


def test_config_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_HTTP_MAX_BODY_BYTES", "2048")
    c = Config.from_env()
    assert c.http_max_body_bytes == 2048
    assert c.http_max_body_invalid is False


@pytest.mark.parametrize("bad", ["lots", "0", "-5", "", "1.5"])
def test_config_invalid_falls_back_without_raising(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("PYEXCHANGE_HTTP_MAX_BODY_BYTES", bad)
    c = Config.from_env()
    assert c.http_max_body_bytes == DEFAULT_HTTP_MAX_BODY_BYTES
    assert c.http_max_body_invalid is True


# --- EAS --------------------------------------------------------------------


async def test_eas_2mb_sendmail_is_not_rejected(eas: Fixture) -> None:
    """A >1 MiB SendMail used to die with HTTP 413; now it reaches the handler,
    is queued for relay, and the empty-200 success contract holds."""
    factory, client = eas
    http = EasClient(client, username="alice@example.com", password="pw")
    assert await http.send_mail(_big_mime(), client_id="big1") is None
    with session_scope(factory) as session:
        queued = session.scalars(select(OutboundMessage)).all()
        assert len(queued) == 1
        assert json.loads(queued[0].envelope_to) == ["carol@remote.example"]


async def test_eas_2mb_raw_post_reaches_the_handler(eas: Fixture) -> None:
    """Even junk > 1 MiB gets the handler's own verdict (400: not WBXML), never 413."""
    _factory_, client = eas
    resp = await client.post(_eas_url(), data=b"\x00" * TWO_MB, headers=_AUTH)
    assert resp.status == 400


async def test_eas_body_above_configured_limit_is_413(tmp_path: Path) -> None:
    client = TestClient(TestServer(build_eas_app(_factory(tmp_path), max_body_bytes=SMALL_LIMIT)))
    await client.start_server()
    try:
        under = await client.post(_eas_url(), data=b"\x00" * (SMALL_LIMIT // 2), headers=_AUTH)
        assert under.status == 400
        over = await client.post(_eas_url(), data=b"\x00" * (SMALL_LIMIT + 1), headers=_AUTH)
        assert over.status == 413
        # ... and through the real client, which surfaces non-200 as EasClientError.
        http = EasClient(client, username="alice@example.com", password="pw")
        with pytest.raises(EasClientError) as excinfo:
            await http.send_mail(_big_mime(SMALL_LIMIT), client_id="over")
        assert excinfo.value.status == 413
    finally:
        await client.close()


# --- EWS --------------------------------------------------------------------


async def test_ews_2mb_createitem_is_not_rejected(ews: Fixture) -> None:
    """A >1 MiB (base64-inflated) CreateItem used to 413; now it sends."""
    factory, client = ews
    http = EwsClient(client, username="alice@example.com", password="pw")
    (message,) = await http.create_item("SendOnly", mime=_big_mime())
    assert message.get("ResponseClass") == "Success"
    code = message.find(f"{{{NS_M}}}ResponseCode")
    assert code is not None and code.text == "NoError"
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


async def test_ews_2mb_raw_post_reaches_the_handler(ews: Fixture) -> None:
    _factory_, client = ews
    resp = await client.post(EWS_PATH, data=b"<x>" + b"a" * TWO_MB + b"</x>", headers=_AUTH)
    assert resp.status == 400  # the handler's own verdict (not a SOAP envelope), never 413


async def test_ews_body_above_configured_limit_is_413(tmp_path: Path) -> None:
    config = Config(http_max_body_bytes=SMALL_LIMIT)
    client = TestClient(TestServer(build_ews_app(_factory(tmp_path), config=config)))
    await client.start_server()
    try:
        under = await client.post(EWS_PATH, data=b"<x/>", headers=_AUTH)
        assert under.status == 400
        over = await client.post(EWS_PATH, data=b"a" * (SMALL_LIMIT + 1), headers=_AUTH)
        assert over.status == 413
    finally:
        await client.close()


# --- the served app (__main__) ----------------------------------------------


def _build_served_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> web.Application:
    """The exact app ``main()`` hands to ``web.run_app`` (EAS + Autodiscover + EWS).

    ``run_app`` is replaced by a capture so nothing binds; the startup hook that
    would open the SMTP listeners is dropped before the app is served. alice
    is provisioned in the app's database so requests can authenticate.
    """
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    app.on_startup.clear()
    with session_scope(create_session_factory(create_db_engine(url))) as session:
        create_user(session, "alice@example.com", "pw")
    return app


# Autodiscover is deliberately NOT governed by this cap: it bounds its own read at
# 64 KiB (see test_pre_auth_body.py).
_SERVED_PATHS = [_eas_url(), EWS_PATH]


@pytest.mark.parametrize("path", _SERVED_PATHS)
async def test_served_app_accepts_2mb_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
) -> None:
    monkeypatch.delenv("PYEXCHANGE_HTTP_MAX_BODY_BYTES", raising=False)
    client = TestClient(TestServer(_build_served_app(monkeypatch, tmp_path)))
    await client.start_server()
    try:
        resp = await client.post(path, data=b"a" * TWO_MB, headers=_AUTH)
        assert resp.status == 400  # reached the handler (junk body), not 413
    finally:
        await client.close()


@pytest.mark.parametrize("path", _SERVED_PATHS)
async def test_served_app_honours_the_env_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
) -> None:
    monkeypatch.setenv("PYEXCHANGE_HTTP_MAX_BODY_BYTES", str(SMALL_LIMIT))
    client = TestClient(TestServer(_build_served_app(monkeypatch, tmp_path)))
    await client.start_server()
    try:
        resp = await client.post(path, data=b"a" * (SMALL_LIMIT + 1), headers=_AUTH)
        assert resp.status == 413
    finally:
        await client.close()
