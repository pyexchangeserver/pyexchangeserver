"""The per-request access log and the rejected-field WARNINGs.

One INFO line per EAS / EWS / Autodiscover request on ``pyexchangeserver.access``
(``proto``, ``user``, protocol-specific fields, ``ua``, ``status``, ``ms``,
``in``, ``out``), written when the request ENDS -- including 401/400/413 answers
and handlers that raise. Nothing secret or attacker-forgeable reaches the line.
EWS CreateItem/UpdateItem rejections additionally log a WARNING naming the
offending field.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver import accesslog
from pyexchangeserver.accesslog import (
    access_log_middleware,
    error_codes_from_envelope,
    install_access_log,
    sanitize,
)
from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes, build_ews_app
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

AD_PATH = "/autodiscover/autodiscover.xml"
PASSWORD = "s3cr3t-pw-do-not-log"
UPDATE_LOGGER = "pyexchangeserver.ews.operations.updateitem"
CREATE_LOGGER = "pyexchangeserver.ews.operations.createitem"

Fixture = tuple[sessionmaker[Session], TestClient]


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


GOOD = _basic("alice@example.com", PASSWORD)


@pytest.fixture(autouse=True)
def _capture_access(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.access"]


def _fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split(" "))


def _only(caplog: pytest.LogCaptureFixture) -> dict[str, str]:
    lines = _lines(caplog)
    assert len(lines) == 1, lines
    return _fields(lines[0])


def _eas_url(command: str = "Sync", version: str = "16.1") -> str:
    query = build_base64_query(
        EasQuery(command=command, device_id="DEV1", device_type="iPhone", protocol_version=version)
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


@pytest_asyncio.fixture
async def served(tmp_path: Path) -> AsyncIterator[Fixture]:
    """EAS + Autodiscover + EWS mounted on ONE app, as ``__main__`` serves them."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'access.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", PASSWORD, display_name="Alice")
    app = build_eas_app(factory, bus=NotificationBus())
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _eas(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password=PASSWORD, device_id="DEV1")


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password=PASSWORD)


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == "inbox"))
        assert fid is not None
        return str(fid)


# --- the sanitiser and the response-code scan --------------------------------


def test_sanitize_strips_newlines_and_controls_and_folds_spaces() -> None:
    assert sanitize("a\r\nb\x85c\u2028d\u2029e") == "abcde"
    assert sanitize("a b\tc\x0bd") == "a_b_c_d"
    assert sanitize("x\x00y\x1bz\x7f") == "xyz"
    assert sanitize("") == "-"
    assert sanitize(None) == "-"
    assert sanitize("\r\n") == "-"
    assert sanitize("a" * 500, 80) == "a" * 80
    assert sanitize("a" * 500) == "a" * 64


def test_error_codes_are_distinct_capped_and_errors_only() -> None:
    def message(klass: str, code: str, text: str = "") -> str:
        return (
            f'<m:XResponseMessage ResponseClass="{klass}">{text}'
            f"<m:ResponseCode>{code}</m:ResponseCode></m:XResponseMessage>"
        )

    xml = (
        message("Success", "NoError")
        + message("Error", "ErrorA")
        + message("Error", "ErrorA")
        + message("Error", "ErrorB", "<m:MessageText>boom</m:MessageText>")
        + "".join(message("Error", f"ErrorN{i}") for i in range(10))
    )
    codes = error_codes_from_envelope(xml)
    assert codes[:2] == ["ErrorA", "ErrorB"]
    assert len(codes) == 5 and len(set(codes)) == 5
    assert "NoError" not in codes
    assert error_codes_from_envelope(message("Success", "NoError")) == []


def test_path_table_matches_the_transport_constants() -> None:
    table = accesslog._PROTO_BY_PATH
    assert table[EAS_PATH.lower()] == "EAS"
    assert table[EWS_PATH.lower()] == "EWS"
    assert table[AD_PATH.lower()] == "AUTOD"


# --- EAS --------------------------------------------------------------------


async def test_eas_sync_logs_one_line(served: Fixture, caplog: pytest.LogCaptureFixture) -> None:
    factory, client = served
    eas = _eas(client)
    await eas.folder_sync("0")
    caplog.clear()
    await eas.sync(_inbox_fid(factory), "0")
    fields = _only(caplog)
    assert fields["proto"] == "EAS"
    assert fields["user"] == "alice@example.com"
    assert fields["cmd"] == "Sync"
    assert fields["device_type"] == "TestClient"
    assert fields["device_id"] == "DEV1"
    assert fields["ver"] == "16.1"
    assert fields["status"] == "200"
    assert fields["ms"].isdigit()
    assert int(fields["in"]) > 0 and int(fields["out"]) > 0
    assert "ua" in fields


async def test_eas_one_line_per_request(served: Fixture, caplog: pytest.LogCaptureFixture) -> None:
    factory, client = served
    eas = _eas(client)
    await eas.folder_sync("0")
    await eas.sync(_inbox_fid(factory), "0")
    await eas.folder_sync("0")
    assert [_fields(line)["cmd"] for line in _lines(caplog)] == ["FolderSync", "Sync", "FolderSync"]


async def test_eas_plain_query_takes_the_version_from_the_header(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(
        f"{EAS_PATH}?Cmd=FolderSync&DeviceId=PLAIN1&DeviceType=Old",
        data=b"",
        headers={**GOOD, "MS-ASProtocolVersion": "14.1"},
    )
    fields = _only(caplog)
    assert (fields["cmd"], fields["device_id"], fields["device_type"]) == (
        "FolderSync",
        "PLAIN1",
        "Old",
    )
    assert fields["ver"] == "14.1" and fields["status"] == str(resp.status)


async def test_eas_down_level_logon_logs_the_mailbox_address(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    await client.post(
        _eas_url("FolderSync"), data=b"", headers=_basic("example.com\\alice", PASSWORD)
    )
    assert _only(caplog)["user"] == "alice@example.com"


async def test_eas_bad_query_is_still_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(f"{EAS_PATH}?not-a-valid-query", data=b"", headers=GOOD)
    assert resp.status == 400
    fields = _only(caplog)
    assert fields["status"] == "400"
    assert fields["cmd"] == "-" and fields["user"] == "-"


async def test_eas_unsupported_version_400_is_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(_eas_url("Sync", version="9.9"), data=b"", headers=GOOD)
    assert resp.status == 400
    fields = _only(caplog)
    assert fields["status"] == "400" and fields["ver"] == "9.9" and fields["cmd"] == "Sync"


async def test_eas_ping_is_logged_when_it_ends(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    eas = _eas(client)
    fid = _inbox_fid(factory)
    await eas.folder_sync("0")
    key = (await eas.sync(fid, "0")).find("SyncKey")
    assert key is not None and key.text
    await eas.sync_poll(fid, key.text, body_type=1)
    caplog.clear()
    ping = asyncio.create_task(eas.ping((fid, "Email"), heartbeat=1))
    await asyncio.sleep(0.3)
    assert _lines(caplog) == [], "a long-poll must not log before it ends"
    await ping
    fields = _only(caplog)
    assert fields["cmd"] == "Ping" and fields["status"] == "200"
    assert int(fields["ms"]) >= 900


async def test_eas_over_limit_413_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cap.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", PASSWORD)
    client = TestClient(TestServer(build_eas_app(factory, max_body_bytes=4096)))
    await client.start_server()
    try:
        resp = await client.post(_eas_url(), data=b"\x00" * 8192, headers=GOOD)
        assert resp.status == 413
    finally:
        await client.close()
    fields = _only(caplog)
    assert fields["status"] == "413" and fields["user"] == "alice@example.com"
    assert int(fields["in"]) == 8192


# --- EWS --------------------------------------------------------------------


async def test_ews_get_folder_logs_op_and_version(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    (message,) = await _ews(client).get_folder("inbox")
    assert message.get("ResponseClass") == "Success"
    fields = _only(caplog)
    assert fields["proto"] == "EWS"
    assert fields["user"] == "alice@example.com"
    assert fields["op"] == "GetFolder"
    assert fields["ver"] == "Exchange2013_SP1"
    assert fields["status"] == "200"
    assert "err" not in fields
    assert int(fields["out"]) > 0


async def test_ews_request_server_version_is_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    ews = EwsClient(client, username="alice@example.com", password=PASSWORD, version="Exchange2010")
    await ews.get_folder("inbox")
    assert _only(caplog)["ver"] == "Exchange2010"


async def test_ews_two_op_batch_lists_each_op(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    body = (
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds></m:GetFolder>'
        "<m:GetServerTimeZones/>"
    )
    resp = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode(),
        headers={**GOOD, "Content-Type": "text/xml"},
    )
    assert resp.status == 200
    assert _only(caplog)["op"] == "GetFolder,GetServerTimeZones"


async def test_ews_error_response_codes_are_deduped(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    bogus = encode_item_id(999, 999)
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape><m:ItemIds>"
        f'<t:ItemId Id="{bogus}"/><t:ItemId Id="{bogus}"/><t:ItemId Id="{bogus}"/>'
        "</m:ItemIds></m:GetItem>"
    )
    response = await _ews(client).call(body)
    codes = [c.text for c in response.iter(f"{{{NS_M}}}ResponseCode")]
    assert len(codes) == 3 and set(codes) != {"NoError"}
    fields = _only(caplog)
    assert fields["op"] == "GetItem"
    assert fields["err"] == str(codes[0])  # three identical errors, listed once


async def test_ews_unsupported_operation_logs_its_error_code(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    response = await _ews(client).call("<m:NoSuchOperation/>")
    assert response is not None
    fields = _only(caplog)
    assert fields["op"] == "NoSuchOperation"
    assert fields["err"] == "ErrorInvalidRequest"
    assert fields["status"] == "200"


async def test_ews_malformed_body_400_is_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(EWS_PATH, data=b"<not-soap/>", headers=GOOD)
    assert resp.status == 400
    fields = _only(caplog)
    assert (
        fields["status"] == "400" and fields["op"] == "-" and fields["user"] == "alice@example.com"
    )


async def test_ews_path_is_matched_case_insensitively(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    body = build_request_envelope("<m:GetServerTimeZones/>").encode()
    resp = await client.post("/ews/exchange.asmx", data=body, headers=GOOD)
    assert resp.status == 200
    assert _only(caplog)["proto"] == "EWS"


async def test_ews_streaming_is_logged_once_when_it_ends(
    served: Fixture, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.03)
    _factory, client = served
    ews = _ews(client)
    subscribe = await ews.call(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    subscription_id = next(
        (e for e in subscribe.iter() if e.tag.rsplit("}", 1)[-1] == "SubscriptionId"), None
    )
    assert subscription_id is not None and subscription_id.text
    caplog.clear()
    body = (
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{subscription_id.text}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    resp = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode(),
        headers={**GOOD, "Content-Type": "text/xml"},
    )
    assert resp.status == 200
    assert _lines(caplog) == [], "the stream is still open: nothing logged yet"
    payload = await asyncio.wait_for(resp.read(), timeout=10.0)
    assert payload
    # The server logs just after the final write_eof; yield so its handler returns.
    for _ in range(50):
        if _lines(caplog):
            break
        await asyncio.sleep(0.02)
    fields = _only(caplog)
    assert fields["op"] == "GetStreamingEvents" and fields["status"] == "200"
    assert int(fields["out"]) > 0 and int(fields["ms"]) >= 250


async def test_ews_streaming_unknown_subscription_logs_the_error_code(
    served: Fixture, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.03)
    _factory, client = served
    body = (
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        "<t:SubscriptionId>nope</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    resp = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode(),
        headers={**GOOD, "Content-Type": "text/xml"},
    )
    await asyncio.wait_for(resp.read(), timeout=10.0)
    for _ in range(50):
        if _lines(caplog):
            break
        await asyncio.sleep(0.02)
    assert _only(caplog)["err"] == "ErrorSubscriptionNotFound"


async def test_ews_batch_of_items_is_still_one_info_line(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing per-item is logged inside a request: three created contacts, one line."""
    _factory, client = served
    contacts = "".join(f"<t:Contact><t:Subject>c{i}</t:Subject></t:Contact>" for i in range(3))
    body = f"<m:CreateItem><m:Items>{contacts}</m:Items></m:CreateItem>"
    await _ews(client).call(body)
    assert len(_lines(caplog)) == 1
    assert [
        r
        for r in caplog.records
        if r.levelno >= logging.INFO and r.name.startswith("pyexchangeserver")
    ][0].name == "pyexchangeserver.access"
    assert len([r for r in caplog.records if r.levelno >= logging.INFO]) == 1


# --- Autodiscover -----------------------------------------------------------


def _pox_request(schema: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Autodiscover xmlns="http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006">'
        "<Request><EMailAddress>alice@example.com</EMailAddress>"
        f"<AcceptableResponseSchema>{schema}</AcceptableResponseSchema>"
        "</Request></Autodiscover>"
    ).encode()


async def test_autodiscover_logs_one_line(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(AD_PATH, data=_pox_request(SCHEMA_MOBILESYNC), headers=GOOD)
    assert resp.status == 200
    fields = _only(caplog)
    assert fields["proto"] == "AUTOD"
    assert fields["user"] == "alice@example.com"
    assert fields["status"] == "200"
    assert int(fields["in"]) > 0 and int(fields["out"]) > 0
    assert "cmd" not in fields and "op" not in fields


async def test_autodiscover_json_get_is_logged_anonymous(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.get("/autodiscover/autodiscover.json?Protocol=EWS")
    assert resp.status == 200
    fields = _only(caplog)
    assert fields["proto"] == "AUTOD" and fields["user"] == "-"


async def test_autodiscover_over_bound_413_is_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(AD_PATH, data=b"a" * (70 * 1024), headers=GOOD)
    assert resp.status == 413
    fields = _only(caplog)
    assert fields["status"] == "413" and fields["user"] == "alice@example.com"


# --- 401: still logged, with no credential material --------------------------

ATTEMPT = _basic("mallory@example.com", "hunter2-attempt")


@pytest.mark.parametrize(
    "path,proto",
    [(_eas_url(), "EAS"), (EWS_PATH, "EWS"), (AD_PATH, "AUTOD")],
    ids=["eas", "ews", "autodiscover"],
)
@pytest.mark.parametrize(
    "headers",
    [{}, ATTEMPT, _basic("alice@example.com", "wrong-password-attempt")],
    ids=["no-credentials", "unknown-user", "bad-password"],
)
async def test_401_is_logged_without_credential_material(
    served: Fixture,
    caplog: pytest.LogCaptureFixture,
    path: str,
    proto: str,
    headers: dict[str, str],
) -> None:
    _factory, client = served
    resp = await client.post(path, data=b"x", headers=headers)
    assert resp.status == 401
    fields = _only(caplog)
    assert fields["proto"] == proto
    assert fields["user"] == "-"
    assert fields["status"] == "401"
    everything = " ".join(r.getMessage() + " " + str(r.args) for r in caplog.records)
    for secret in (
        PASSWORD,
        "hunter2-attempt",
        "wrong-password-attempt",
        "mallory",
        "Basic",
        "Authorization",
        headers.get("Authorization", "\x00none").removeprefix("Basic "),
    ):
        assert secret not in everything


async def test_authenticated_request_does_not_log_credentials_either(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    await _ews(client).get_folder("inbox")
    await _eas(client).folder_sync("0")
    everything = " ".join(r.getMessage() for r in caplog.records)
    assert PASSWORD not in everything
    assert GOOD["Authorization"] not in everything
    assert "Basic" not in everything


# --- sanitising of wire-sourced values ---------------------------------------


async def test_user_agent_control_chars_are_stripped_and_truncated(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    agent = "Evil\x85Agent\u2028 one\x9ftwo\u200b[31m" + "x" * 200
    await client.post(EWS_PATH, data=b"<not-soap/>", headers={**GOOD, "User-Agent": agent})
    (line,) = _lines(caplog)
    assert "\n" not in line and "\r" not in line and "\x85" not in line and "\u2028" not in line
    assert "\x9f" not in line and "\u200b" not in line
    ua = _fields(line)["ua"]
    assert ua.startswith("EvilAgent_onetwo[31m") and len(ua) == 80


async def test_crlf_in_a_header_cannot_forge_a_second_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """aiohttp's own parser would split such a header on the wire, so exercise the
    middleware directly with a request object that carries the raw bytes."""

    async def handler(_request: web.Request) -> web.StreamResponse:
        return web.Response(text="ok")

    request = make_mocked_request(
        "POST",
        EWS_PATH,
        headers={"User-Agent": "Mozilla\r\nproto=EAS user=root status=200\r\nFAKE"},
    )
    await access_log_middleware(request, handler)
    (line,) = _lines(caplog)
    assert "\r" not in line and "\n" not in line
    assert _fields(line)["ua"] == "Mozilla" + "proto=EAS_user=root_status=200FAKE"[:73]


async def test_crlf_in_a_query_value_cannot_forge_a_line(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.post(
        f"{EAS_PATH}?Cmd=Sync%0D%0Aproto%3DEWS&DeviceId=D%0A1&DeviceType=T%85",
        data=b"",
        headers=GOOD,
    )
    assert resp.status in (400, 501)
    (line,) = _lines(caplog)
    assert "\r" not in line and "\n" not in line
    fields = _fields(line)
    assert fields["proto"] == "EAS"
    assert fields["cmd"] == "Syncproto=EWS" and fields["device_id"] == "D1"


# --- middleware behaviour -----------------------------------------------------


async def test_handler_that_raises_still_produces_a_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = web.Application()
    install_access_log(app)

    async def boom(_request: web.Request) -> web.Response:
        raise RuntimeError("kaboom")

    app.router.add_post(EAS_PATH, boom)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.post(EAS_PATH, data=b"abc")
        assert resp.status == 500
    finally:
        await client.close()
    fields = _only(caplog)
    assert fields["proto"] == "EAS" and fields["status"] == "500" and fields["in"] == "3"


async def test_non_protocol_paths_are_not_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.get("/robots.txt")
    assert resp.status == 404
    assert _lines(caplog) == []


async def test_wrong_method_on_a_protocol_path_is_logged(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    resp = await client.get(EAS_PATH)
    assert resp.status == 405
    assert _only(caplog)["status"] == "405"


async def test_install_is_idempotent(caplog: pytest.LogCaptureFixture) -> None:
    app = web.Application()
    install_access_log(app)
    install_access_log(app)
    assert list(app.middlewares).count(access_log_middleware) == 1


async def test_standalone_builders_install_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'solo.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", PASSWORD)
    for app in (build_eas_app(factory), build_ews_app(factory)):
        assert access_log_middleware in app.middlewares
    ad = web.Application()
    add_autodiscover_routes(ad, factory)
    assert access_log_middleware in ad.middlewares


async def test_the_served_app_from_main_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    app.on_startup.clear()
    assert list(app.middlewares).count(access_log_middleware) == 1
    with session_scope(create_session_factory(create_db_engine(url))) as session:
        create_user(session, "alice@example.com", PASSWORD)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        for path in (_eas_url("FolderSync"), EWS_PATH, AD_PATH):
            await client.post(path, data=b"x", headers=GOOD)
    finally:
        await client.close()
    assert [_fields(line)["proto"] for line in _lines(caplog)] == ["EAS", "EWS", "AUTOD"]


# --- the rejected-field WARNINGs ---------------------------------------------


def _deliver_message(factory: sessionmaker[Session]) -> str:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice <alice@example.com>"
    msg["Subject"] = "hello"
    msg.set_content("body")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, msg.as_bytes())
        return encode_item_id(mailbox.id, item.mid)


async def _update(ews: EwsClient, item_id: str, updates_xml: str) -> tuple[str, str]:
    """Run an UpdateItem with the given t:Updates; return (ResponseClass, ResponseCode)."""
    (got,) = await ews.get_item(item_id, shape="IdOnly")
    item_ref = got.find(f".//{{{NS_T}}}ItemId")
    assert item_ref is not None
    body = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}" ChangeKey="{item_ref.get("ChangeKey", "")}"/>'
        f"<t:Updates>{updates_xml}</t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await ews.call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    code = message.find(f"{{{NS_M}}}ResponseCode")
    assert code is not None and code.text
    return message.get("ResponseClass", ""), code.text


def _warnings(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == logger and r.levelno == logging.WARNING
    ]


async def test_update_item_unmapped_field_logs_a_warning(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    ews = _ews(client)
    item_id = _deliver_message(factory)
    caplog.clear()
    outcome = await _update(
        ews,
        item_id,
        '<t:SetItemField><t:FieldURI FieldURI="item:NoSuchField"/>'
        "<t:Message><t:NoSuchField>secret body text</t:NoSuchField></t:Message>"
        "</t:SetItemField>",
    )
    assert outcome == ("Error", "ErrorInvalidPropertySet")
    (warning,) = _warnings(caplog, UPDATE_LOGGER)
    assert "op=UpdateItem" in warning
    assert "class=IPM.Note" in warning
    assert "directive=SetItemField" in warning
    assert "field=item:NoSuchField" in warning
    assert "secret body text" not in warning  # never the value
    # ... and the access line carries the resulting code.
    assert _fields(_lines(caplog)[-1])["err"] == "ErrorInvalidPropertySet"


async def test_update_item_warning_covers_every_directive_kind(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    ews = _ews(client)
    item_id = _deliver_message(factory)
    cases = [
        (
            '<t:DeleteItemField><t:FieldURI FieldURI="item:Gone"/></t:DeleteItemField>',
            "directive=DeleteItemField field=item:Gone",
        ),
        (
            '<t:AppendToItemField><t:FieldURI FieldURI="item:Subject"/>'
            "<t:Message><t:Subject>x</t:Subject></t:Message></t:AppendToItemField>",
            "directive=AppendToItemField field=item:Subject",
        ),
        (
            "<t:SetItemField>"
            '<t:IndexedFieldURI FieldURI="contacts:PhoneNumber" FieldIndex="MobilePhone"/>'
            "<t:Contact/></t:SetItemField>",
            "directive=SetItemField field=contacts:PhoneNumber[MobilePhone]",
        ),
        (
            '<t:SetItemField><t:ExtendedFieldURI PropertyTag="0x1234" PropertyName="n"/>'
            "<t:Message><t:ExtendedProperty/></t:Message></t:SetItemField>",
            "directive=SetItemField field=ExtendedFieldURI(PropertyName=n,PropertyTag=0x1234)",
        ),
        ("<t:BogusDirective/>", "directive=BogusDirective field=-"),
    ]
    for updates_xml, expected in cases:
        caplog.clear()
        outcome = await _update(ews, item_id, updates_xml)
        assert outcome == ("Error", "ErrorInvalidPropertySet"), updates_xml
        (warning,) = _warnings(caplog, UPDATE_LOGGER)
        assert expected in warning, (expected, warning)


async def test_update_item_warning_value_is_sanitised(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    ews = _ews(client)
    item_id = _deliver_message(factory)
    caplog.clear()
    await _update(
        ews,
        item_id,
        '<t:SetItemField><t:FieldURI FieldURI="item:Bad&#10;WARNING forged &#133;line"/>'
        "<t:Message/></t:SetItemField>",
    )
    (warning,) = _warnings(caplog, UPDATE_LOGGER)
    assert "\n" not in warning and "\x85" not in warning
    assert "field=item:BadWARNING_forged_line" in warning


async def test_update_item_invalid_value_is_flagged_as_such(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    ews = _ews(client)
    item_id = _deliver_message(factory)
    caplog.clear()
    outcome = await _update(
        ews,
        item_id,
        '<t:SetItemField><t:FieldURI FieldURI="item:Flag"/>'
        "<t:Message><t:Flag><t:FlagStatus>Bogus</t:FlagStatus></t:Flag></t:Message>"
        "</t:SetItemField>",
    )
    assert outcome == ("Error", "ErrorInvalidPropertySet")
    (warning,) = _warnings(caplog, UPDATE_LOGGER)
    assert "field=item:Flag" in warning and "reason=invalid_value" in warning


async def test_successful_update_logs_no_warning(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = served
    item_id = _deliver_message(factory)
    caplog.clear()
    (message,) = await _ews(client).update_item(item_id, {"message:IsRead": "true"})
    assert message.get("ResponseClass") == "Success"
    assert _warnings(caplog, UPDATE_LOGGER) == []


async def test_create_item_unsupported_element_logs_a_warning(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    (message,) = await _ews(client).create_pim_item("WeirdItem", "<t:Subject>x</t:Subject>")
    code = message.find(f"{{{NS_M}}}ResponseCode")
    assert code is not None and code.text == "ErrorInvalidItemForOperationCreateItem"
    (warning,) = _warnings(caplog, CREATE_LOGGER)
    assert "op=CreateItem" in warning and "element=WeirdItem" in warning
    assert "ErrorInvalidItemForOperationCreateItem" in warning


async def test_create_item_invalid_value_names_the_field_not_the_value(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = served
    (message,) = await _ews(client).create_pim_item(
        "CalendarItem",
        "<t:Subject>x</t:Subject><t:Recurrence><t:SecretNotARecurrence/></t:Recurrence>",
    )
    code = message.find(f"{{{NS_M}}}ResponseCode")
    # (a recurrence that cannot be one has its own code, [MS-OXWSMTGS] 3.1.4.2)
    assert code is not None and code.text == "ErrorCalendarInvalidRecurrence"
    (warning,) = _warnings(caplog, CREATE_LOGGER)
    assert "op=CreateItem" in warning and "element=CalendarItem" in warning
    assert "field=Recurrence" in warning
    assert "SecretNotARecurrence" not in warning


async def test_dlist_members_rejection_is_announced_once(
    served: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """distributionlist:Members already has its own deferral tripwire WARNING; the
    generic rejected-field WARNING stays quiet for it rather than doubling up."""
    _factory, client = served
    ews = _ews(client)
    (created,) = await ews.create_pim_item("DistributionList", "<t:Subject>Team</t:Subject>")
    item_ref = next(e for e in created.iter() if e.tag.rsplit("}", 1)[-1] == "ItemId")
    caplog.clear()
    outcome = await _update(
        ews,
        item_ref.get("Id", ""),
        '<t:SetItemField><t:FieldURI FieldURI="distributionlist:Members"/>'
        "<t:DistributionList><t:Members/></t:DistributionList></t:SetItemField>",
    )
    assert outcome == ("Error", "ErrorInvalidPropertySet")
    (warning,) = _warnings(caplog, UPDATE_LOGGER)
    assert "deferral trigger fired" in warning
