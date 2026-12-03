"""Capture mode -- JSONL recordings of designated TEST mailboxes' traffic.

Off unless ``PYEXCHANGE_CAPTURE_MAILBOXES`` lists a mailbox; then every EAS / EWS / Autodiscover
request AUTHENTICATED as that mailbox (and nobody else) is recorded, request and response, with
credentials and password elements redacted, written off the event loop to a 0600 file in a 0700
directory. See ``pyexchangeserver/trafficcapture.py`` for the record format.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import stat
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import accesslog, trafficcapture
from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.config import Config, _parse_mailboxes
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.trafficcapture import (
    CAPTURE_KEY,
    Exchange,
    TrafficCapture,
    build_record,
    eas_body_record,
    install_capture,
    scrub_xml_text,
    text_body_record,
)

AD_PATH = "/autodiscover/autodiscover.xml"
PASSWORD = "s3cr3t-pw-do-not-store"
BOB_PASSWORD = "bobs-pw-do-not-store"
DEVICE_SECRET = "hunter2-device-recovery-secret"
ALICE = "alice@example.com"
BOB = "bob@example.com"


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


AUTH_ALICE = _basic(ALICE, PASSWORD)
AUTH_BOB = _basic(BOB, BOB_PASSWORD)


@dataclass
class Rig:
    factory: sessionmaker[Session]
    client: TestClient
    capture: TrafficCapture
    directory: Path


async def _flush(rig: Rig) -> None:
    await asyncio.to_thread(rig.capture.flush)


def _read(directory: Path) -> list[dict[str, Any]]:
    """Every record in every capture file, oldest first."""
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.jsonl")):
        records += [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    return records


async def _records(rig: Rig) -> list[dict[str, Any]]:
    await _flush(rig)
    return _read(rig.directory)


def _all_text(directory: Path) -> str:
    return "".join(p.read_text("utf-8") for p in sorted(directory.glob("*")))


@pytest_asyncio.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    """EAS + Autodiscover + EWS on ONE app (as ``__main__`` serves them), capture ON for alice."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cap.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, BOB_PASSWORD, display_name="Bob")
    app = build_eas_app(factory, bus=NotificationBus())
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    directory = tmp_path / "captures"
    config = Config(capture_mailboxes=frozenset({ALICE}), capture_dir=directory)
    capture = install_capture(app, config)
    assert capture is not None
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield Rig(factory, client, capture, directory)
    finally:
        await client.close()


def _eas(rig: Rig, user: str = ALICE, password: str = PASSWORD, device: str = "DEV1") -> EasClient:
    return EasClient(rig.client, username=user, password=password, device_id=device)


def _eas_url(command: str = "Sync", version: str = "16.1") -> str:
    query = build_base64_query(
        EasQuery(command=command, device_id="DEV1", device_type="iPhone", protocol_version=version)
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


# --- configuration ------------------------------------------------------------


def test_capture_is_off_by_default() -> None:
    config = Config()
    assert config.capture_mailboxes == frozenset()
    assert config.capture_dir == Path("captures")
    assert install_capture(web.Application(), config) is None


def test_config_parses_the_mailbox_list_and_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(
        "PYEXCHANGE_CAPTURE_MAILBOXES", " user-A@Example.org, user-b@example.org ,,bare"
    )
    monkeypatch.setenv("PYEXCHANGE_CAPTURE_DIR", str(tmp_path / "rec"))
    config = Config.from_env()
    assert config.capture_mailboxes == {"user-a@example.org", "user-b@example.org"}
    assert config.capture_mailboxes_ignored == ("bare",)
    assert config.capture_dir == tmp_path / "rec"
    monkeypatch.delenv("PYEXCHANGE_CAPTURE_MAILBOXES")
    monkeypatch.delenv("PYEXCHANGE_CAPTURE_DIR")
    config = Config.from_env()
    assert config.capture_mailboxes == frozenset() and config.capture_dir == Path("captures")
    assert _parse_mailboxes("") == (frozenset(), ())


async def test_off_by_default_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'off.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD)
    app = build_eas_app(factory, bus=NotificationBus())
    add_ews_routes(app, factory)
    assert install_capture(app, Config()) is None
    assert CAPTURE_KEY not in app
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await EasClient(client, username=ALICE, password=PASSWORD).folder_sync("0")
        await EwsClient(client, username=ALICE, password=PASSWORD).get_folder("inbox")
    finally:
        await client.close()
    assert not (tmp_path / "captures").exists()
    assert not list(tmp_path.glob("**/*.jsonl"))


# --- who is captured ------------------------------------------------------------


async def test_only_the_listed_mailbox_is_captured(rig: Rig) -> None:
    await _eas(rig).folder_sync("0")
    await _eas(rig, BOB, BOB_PASSWORD, device="BOBDEV").folder_sync("0")
    await EwsClient(rig.client, username=BOB, password=BOB_PASSWORD).get_folder("inbox")
    await EwsClient(rig.client, username=ALICE, password=PASSWORD).get_folder("inbox")
    resp = await rig.client.post(AD_PATH, data=_pox(), headers=AUTH_BOB)
    assert resp.status == 200

    records = await _records(rig)
    assert [(r["proto"], r["mailbox"]) for r in records] == [("EAS", ALICE), ("EWS", ALICE)]
    assert [p.name for p in rig.directory.glob("*.jsonl")] == [
        f"{ALICE}.{records[0]['ts'][:10]}.jsonl"
    ]
    assert "BOBDEV" not in _all_text(rig.directory) and BOB not in _all_text(rig.directory)


async def test_login_case_does_not_matter(rig: Rig) -> None:
    resp = await rig.client.post(
        _eas_url("FolderSync"), data=b"", headers=_basic("ALICE@EXAMPLE.COM", PASSWORD)
    )
    assert resp.status == 200
    (record,) = await _records(rig)
    assert record["mailbox"] == ALICE


async def test_a_401_is_never_captured(rig: Rig) -> None:
    for headers in (
        _basic(ALICE, "wrong-password"),  # right mailbox, wrong credentials
        _basic("nobody@example.com", PASSWORD),
        {},  # no credentials at all
    ):
        for url, path in ((_eas_url("FolderSync"), "eas"), (EWS_PATH, "ews"), (AD_PATH, "ad")):
            resp = await rig.client.post(url, data=b"<x/>", headers=headers)
            assert resp.status == 401, path
    assert await _records(rig) == []
    assert list(rig.directory.glob("*")) == []


# --- what is recorded ------------------------------------------------------------


async def test_eas_record_has_wbxml_and_decoded_xml(rig: Rig) -> None:
    eas = _eas(rig)
    await eas.folder_sync("0")
    (record,) = await _records(rig)

    assert record["v"] == 1
    assert datetime.fromisoformat(record["ts"]).utcoffset() == UTC.utcoffset(None)
    assert (record["proto"], record["method"], record["path"]) == ("EAS", "POST", EAS_PATH)
    assert record["query"]  # the base64 query string, verbatim
    assert record["status"] == 200 and isinstance(record["duration_ms"], int)
    assert record["eas"] == {
        "cmd": "FolderSync",
        "device_id": "DEV1",
        "device_type": "TestClient",
        "protocol_version": "16.1",
    }
    assert record["user_agent"] == record["request_headers"]["User-Agent"]
    assert record["streamed"] is False

    request, response = record["request"], record["response"]
    assert decode(base64.b64decode(request["wbxml_b64"])).tag == "FolderSync"
    assert request["size"] == len(base64.b64decode(request["wbxml_b64"]))
    assert "<FolderHierarchy:SyncKey>0</FolderHierarchy:SyncKey>" in request["xml"]
    assert decode(base64.b64decode(response["wbxml_b64"])).tag == "FolderSync"
    assert "<FolderHierarchy:Changes>" in response["xml"]
    assert "decode_error" not in request and "decode_error" not in response
    # The XML reading is well-formed, with one namespace per WBXML code page.
    root = ElementTree.fromstring(response["xml"])
    assert root.tag == "{FolderHierarchy}FolderSync"


async def test_eas_record_stores_the_exact_request_bytes_when_nothing_is_redacted(
    rig: Rig,
) -> None:
    sent = b"\x03\x01\x6a\x00\x00\x07\x56\x52\x03" + b"0\x00\x01\x01"  # FolderSync, SyncKey 0
    resp = await rig.client.post(_eas_url("FolderSync"), data=sent, headers=AUTH_ALICE)
    assert resp.status == 200
    (record,) = await _records(rig)
    assert base64.b64decode(record["request"]["wbxml_b64"]) == sent
    assert "redacted" not in record["request"]


async def test_eas_plain_text_query_and_unreadable_body_are_recorded_not_raised(rig: Rig) -> None:
    resp = await rig.client.post(
        f"{EAS_PATH}?Cmd=FolderSync&DeviceId=PLAIN1&DeviceType=Old",
        data=b"\xff\xfenot wbxml",
        headers={**AUTH_ALICE, "MS-ASProtocolVersion": "16.1"},
    )
    assert resp.status == 400
    (record,) = await _records(rig)
    assert record["query"] == "Cmd=FolderSync&DeviceId=PLAIN1&DeviceType=Old"
    assert record["status"] == 400
    assert record["eas"]["protocol_version"] == "16.1" and record["eas"]["device_id"] == "PLAIN1"
    assert record["request_headers"]["MS-ASProtocolVersion"] == "16.1"
    request = record["request"]
    assert "xml" not in request and request["decode_error"].startswith("WbxmlError")
    assert base64.b64decode(request["wbxml_b64"]) == b"\xff\xfenot wbxml"


async def test_ews_record_has_ops_version_and_soap_text(rig: Rig) -> None:
    ews = EwsClient(rig.client, username=ALICE, password=PASSWORD, version="Exchange2007_SP1")
    (message,) = await ews.get_folder("inbox")
    assert message.get("ResponseClass") == "Success"
    (record,) = await _records(rig)
    assert (record["proto"], record["path"], record["status"]) == ("EWS", EWS_PATH, 200)
    assert record["ews"] == {
        "ops": ["GetFolder"],
        "request_server_version": "Exchange2007_SP1",
        "error_codes": [],
    }
    assert "eas" not in record
    assert "<m:GetFolder" in record["request"]["text"]
    assert 'Version="Exchange2007_SP1"' in record["request"]["text"]
    assert "GetFolderResponse" in record["response"]["text"]
    assert record["request"]["size"] == len(record["request"]["text"].encode())
    assert record["request_headers"]["Content-Type"].startswith("text/xml")
    assert record["response_headers"]["Content-Type"].startswith("text/xml")
    ElementTree.fromstring(record["response"]["text"])


async def test_ews_error_codes_are_recorded(rig: Rig) -> None:
    body = build_request_envelope(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        '<m:FolderIds><t:FolderId Id="bogus"/></m:FolderIds></m:GetFolder>'
    )
    await rig.client.post(EWS_PATH, data=body.encode(), headers=AUTH_ALICE)
    (record,) = await _records(rig)
    assert record["ews"]["error_codes"], record["response"]["text"][:400]


async def test_autodiscover_record(rig: Rig) -> None:
    resp = await rig.client.post(AD_PATH, data=_pox(), headers=AUTH_ALICE)
    assert resp.status == 200
    (record,) = await _records(rig)
    assert (record["proto"], record["path"]) == ("AUTOD", AD_PATH)
    assert "eas" not in record and "ews" not in record
    assert "<EMailAddress>alice@example.com</EMailAddress>" in record["request"]["text"]
    assert "MobileSync" in record["response"]["text"]
    assert record["request"]["size"] == len(_pox())


async def test_http_error_after_authentication_is_recorded(tmp_path: Path) -> None:
    """A 413 from the body cap is raised AFTER auth: recorded with its status, no request body."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'e413.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD)
    app = build_eas_app(factory, max_body_bytes=4096)
    directory = tmp_path / "captures"
    capture = install_capture(
        app, Config(capture_mailboxes=frozenset({ALICE}), capture_dir=directory)
    )
    assert capture is not None
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.post(_eas_url(), data=b"\x00" * 8192, headers=AUTH_ALICE)
        assert resp.status == 413
    finally:
        await client.close()
    await asyncio.to_thread(capture.flush)
    (record,) = _read(directory)
    assert record["status"] == 413 and record["request"] == {"size": 0}


async def test_streamed_ews_response_is_recorded_when_the_stream_ends(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.03)
    ews = EwsClient(rig.client, username=ALICE, password=PASSWORD)
    subscribe = await ews.call(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    sub = next(e for e in subscribe.iter() if e.tag.rsplit("}", 1)[-1] == "SubscriptionId")
    assert sub.text
    (subscribe_record,) = await _records(rig)
    assert subscribe_record["ews"]["ops"] == ["Subscribe"]

    body = (
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{sub.text}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    resp = await rig.client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode(),
        headers={**AUTH_ALICE, "Content-Type": "text/xml"},
    )
    assert len(await _records(rig)) == 1, "the stream is still open: nothing recorded yet"
    payload = await asyncio.wait_for(resp.read(), timeout=10.0)
    for _ in range(100):
        records = await _records(rig)
        if len(records) == 2:
            break
        await asyncio.sleep(0.02)
    record = records[1]
    assert record["streamed"] is True and record["ews"]["ops"] == ["GetStreamingEvents"]
    assert record["response"]["size"] == len(payload) > 0
    assert record["response"]["text"] == payload.decode()
    assert record["response"]["text"].count("<m:GetStreamingEventsResponse") >= 2  # >1 chunk
    assert "Closed" in record["response"]["text"]


async def test_streamed_response_of_another_mailbox_is_not_buffered_or_recorded(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.05)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    ews = EwsClient(rig.client, username=BOB, password=BOB_PASSWORD)
    subscribe = await ews.call(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    sub = next(e for e in subscribe.iter() if e.tag.rsplit("}", 1)[-1] == "SubscriptionId")
    body = (
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{sub.text}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    resp = await rig.client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode(),
        headers={**AUTH_BOB, "Content-Type": "text/xml"},
    )
    await asyncio.wait_for(resp.read(), timeout=10.0)
    await asyncio.sleep(0.2)
    assert await _records(rig) == []


# --- redaction ------------------------------------------------------------------


async def test_credentials_and_unlisted_headers_are_never_stored(rig: Rig) -> None:
    await rig.client.post(
        _eas_url("FolderSync"),
        data=b"",
        headers={
            **AUTH_ALICE,
            "Cookie": "session=topsecretcookie",
            "X-Custom-Secret": "custom-secret-value",
            "User-Agent": "Apple-iPhone/2201",
            "Accept-Encoding": "gzip",
            "X-MS-PolicyKey": "0",
        },
    )
    (record,) = await _records(rig)
    assert set(record["request_headers"]) <= set(trafficcapture.REQUEST_HEADER_ALLOW)
    assert record["request_headers"]["User-Agent"] == "Apple-iPhone/2201"
    assert record["request_headers"]["Accept-Encoding"] == "gzip"
    assert record["request_headers"]["X-MS-PolicyKey"] == "0"
    assert set(record["response_headers"]) <= set(trafficcapture.RESPONSE_HEADER_ALLOW)
    text = _all_text(rig.directory)
    token = AUTH_ALICE["Authorization"].split()[1]
    for secret in (PASSWORD, token, "Authorization", "topsecretcookie", "custom-secret-value"):
        assert secret not in text, secret


def _device_password_set(password: str) -> Element:
    prop = Element("Settings", "DevicePassword")
    prop.add(Element("Settings", "Set")).add(Element("Settings", "Password", text=password))
    return prop


async def test_eas_device_password_is_redacted_in_xml_and_wbxml(rig: Rig) -> None:
    response = await _eas(rig).settings(_device_password_set(DEVICE_SECRET))
    assert response.find("Status") is not None
    (record,) = await _records(rig)
    assert record["eas"]["cmd"] == "Settings"
    request = record["request"]

    assert "<Settings:Password>***</Settings:Password>" in request["xml"]
    assert "<Settings:DevicePassword>" in request["xml"]  # the structure is kept
    assert request["redacted"] == 1
    # The base64 WBXML is the scrubbed re-encoding, not the bytes the client sent.
    replay = decode(base64.b64decode(request["wbxml_b64"]))
    device_password = replay.find("DevicePassword")
    assert device_password is not None
    set_node = device_password.find("Set")
    assert set_node is not None
    password = set_node.find("Password")
    assert password is not None and password.text == "***"
    text = _all_text(rig.directory)
    assert DEVICE_SECRET not in text
    assert base64.b64encode(DEVICE_SECRET.encode()).decode() not in text


def test_eas_search_and_itemoperations_passwords_are_redacted() -> None:
    for namespace, tag in (("Search", "Search"), ("ItemOperations", "ItemOperations")):
        root = Element(namespace, tag)
        root.add(Element(namespace, "UserName", text="DOMAIN\\user"))
        root.add(Element(namespace, "Password", text=DEVICE_SECRET))
        wire = encode(root)
        out = eas_body_record(wire, len(wire), credential_command=True)
        assert out["redacted"] == 1
        assert DEVICE_SECRET not in json.dumps(out)
        assert "DOMAIN\\user" in out["xml"]  # a user name is not a secret


def test_policy_settings_named_password_are_not_secrets() -> None:
    root = Element("Provision", "Provision")
    root.add(Element("Provision", "DevicePasswordEnabled", text="1"))
    root.add(Element("Provision", "MinDevicePasswordLength", text="6"))
    wire = encode(root)
    out = eas_body_record(wire, len(wire), credential_command=False)
    assert "redacted" not in out
    assert "<Provision:MinDevicePasswordLength>6<" in out["xml"]


def test_undecodable_credential_command_body_is_withheld_not_stored_raw() -> None:
    garbage = b"\xff\xfe" + DEVICE_SECRET.encode()
    withheld = eas_body_record(garbage, len(garbage), credential_command=True)
    assert "wbxml_b64" not in withheld and "wbxml_withheld" in withheld
    assert "decode_error" in withheld and DEVICE_SECRET not in json.dumps(withheld)
    # Any other command keeps the raw bytes (a malformed Sync is worth studying).
    kept = eas_body_record(garbage, len(garbage), credential_command=False)
    assert base64.b64decode(kept["wbxml_b64"]) == garbage


def test_xml_text_scrubber() -> None:
    text = (
        "<a><t:Password>one</t:Password><Password attr='1'>two</Password>"
        "<t:Password/><t:Password />"
        "<t:PasswordExpirationDate>2026-01-01</t:PasswordExpirationDate>"
        "<m:TokenValue><![CDATA[three<>]]></m:TokenValue>"
        "<t:ClientToken>four</t:ClientToken><t:ClientPublishSecret>five</t:ClientPublishSecret>"
        "<b>six</b></a>"
    )
    out, replaced, certain = scrub_xml_text(text)
    assert certain and replaced == 5
    for secret in ("one", "two", "three", "four", "five"):
        assert f">{secret}<" not in out and secret not in out.replace("PasswordExpiration", "")
    assert "<t:Password>***</t:Password>" in out and "<Password attr='1'>***</Password>" in out
    assert "<t:PasswordExpirationDate>2026-01-01</t:PasswordExpirationDate>" in out
    assert "<t:Password/>" in out and "<b>six</b>" in out
    # Untouched when nothing secret is present.
    assert scrub_xml_text("<a>b</a>") == ("<a>b</a>", 0, True)


def test_xml_text_scrubber_flags_what_it_cannot_pair() -> None:
    out, replaced, certain = scrub_xml_text("<t:Password>never closed <b>x</b>")
    assert replaced == 0 and certain is False
    record = text_body_record(b"<t:Password>never closed", 24)
    assert "text" not in record and "text_withheld" in record


async def test_ews_password_element_is_redacted_end_to_end(rig: Rig) -> None:
    body = build_request_envelope(
        f"<m:GetServerTimeZones><t:Password>{DEVICE_SECRET}</t:Password></m:GetServerTimeZones>"
    )
    await rig.client.post(EWS_PATH, data=body.encode(), headers=AUTH_ALICE)
    (record,) = await _records(rig)
    assert "<t:Password>***</t:Password>" in record["request"]["text"]
    assert record["request"]["redacted"] == 1
    assert DEVICE_SECRET not in _all_text(rig.directory)


# --- size limits ----------------------------------------------------------------


def test_oversized_text_body_is_truncated_with_its_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trafficcapture, "MAX_BODY_BYTES", 1000)
    body = b"<a>" + b"x" * 5000 + b"</a>"
    out = text_body_record(body, len(body))
    assert out["size"] == len(body) == 5007
    assert out["truncated"] is True
    assert len(out["text"].encode()) == 1000 and out["text"].startswith("<a>xxx")


def test_oversized_eas_body_is_truncated_and_not_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trafficcapture, "MAX_BODY_BYTES", 1000)
    body = b"\x03\x01\x6a\x00" + b"\x00" * 5000
    out = eas_body_record(body, len(body), credential_command=False)
    assert out["size"] == 5004 and out["truncated"] is True
    assert len(base64.b64decode(out["wbxml_b64"])) == 1000
    assert "xml" not in out and "capture size cap" in out["decode_error"]
    withheld = eas_body_record(body, len(body), credential_command=True)
    assert "wbxml_b64" not in withheld


async def test_oversized_request_is_truncated_end_to_end(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trafficcapture, "MAX_BODY_BYTES", 2048)
    padding = "x" * 10_000
    body = build_request_envelope(
        f"<m:GetServerTimeZones><!-- {padding} --></m:GetServerTimeZones>"
    )
    resp = await rig.client.post(EWS_PATH, data=body.encode(), headers=AUTH_ALICE)
    assert resp.status == 200
    (record,) = await _records(rig)
    assert record["request"]["size"] == len(body.encode()) > 10_000
    assert record["request"]["truncated"] is True
    assert len(record["request"]["text"].encode()) <= 2048


async def test_stream_buffer_stops_growing_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accesslog, "MAX_BODY_BYTES", 10)
    capture = TrafficCapture({ALICE}, Path("unused"))
    app = web.Application()
    app[CAPTURE_KEY] = capture
    request = make_mocked_request("POST", EWS_PATH, app=app)
    record = accesslog.AccessRecord(proto="EWS", user=ALICE)
    request[accesslog._RECORD_KEY] = record
    for _ in range(4):
        accesslog.note_stream_chunk(request, b"abcd")
    assert record.stream is not None
    assert (b"".join(record.stream.chunks), record.stream.size) == (b"abcdabcdab", 16)
    # Another mailbox's stream is never buffered.
    other = accesslog.AccessRecord(proto="EWS", user=BOB)
    request[accesslog._RECORD_KEY] = other
    accesslog.note_stream_chunk(request, b"abcd")
    assert other.stream is None and other.stream_declined


async def test_a_stream_the_client_cut_off_keeps_what_was_written() -> None:
    """A cancelled GetStreamingEvents (status 499, no response object) still records its chunks."""
    submitted: list[Exchange] = []

    class Spy(TrafficCapture):
        def submit(self, exchange: Exchange) -> None:
            submitted.append(exchange)

    capture = Spy({ALICE}, Path("unused"))
    app = web.Application()
    app[CAPTURE_KEY] = capture
    request = make_mocked_request("POST", EWS_PATH, app=app)
    record = accesslog.AccessRecord(proto="EWS", user=ALICE)
    record.request_body = b"<req/>"
    request[accesslog._RECORD_KEY] = record
    accesslog.note_stream_chunk(request, b"<one/>")
    accesslog.note_stream_chunk(request, b"<two/>")
    accesslog._capture(
        capture,
        record,
        request,
        None,
        accesslog.STATUS_CLIENT_CLOSED,
        time.monotonic(),
        datetime.now(UTC),
    )
    (exchange,) = submitted
    assert exchange.status == 499 and exchange.streamed is True
    assert exchange.response_body == b"<one/><two/>" and exchange.response_size == 12
    assert exchange.request_body == b"<req/>"


# --- files ----------------------------------------------------------------------


posix_only = pytest.mark.skipif(
    os.name != "posix", reason="Unix permission bits; Windows files are private by directory ACL"
)


async def test_one_file_per_mailbox_per_day_with_one_line_per_request(rig: Rig) -> None:
    await _eas(rig).folder_sync("0")
    await EwsClient(rig.client, username=ALICE, password=PASSWORD).get_folder("inbox")
    await _flush(rig)
    files = list(rig.directory.glob("*"))
    assert len(files) == 1
    raw = files[0].read_bytes()
    assert b"\r" not in raw.replace(b"\\r", b"")  # no CRLF translation of the record separator
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # JSONL: one line per request
    day = json.loads(lines[0])["ts"][:10]
    assert files[0].name == f"{ALICE}.{day}.jsonl"


@posix_only
async def test_files_are_0600_in_a_0700_directory(rig: Rig) -> None:
    await _eas(rig).folder_sync("0")
    await _flush(rig)
    assert stat.S_IMODE(rig.directory.stat().st_mode) == 0o700
    (file,) = rig.directory.glob("*")
    assert stat.S_IMODE(file.stat().st_mode) == 0o600


def _exchange(started_at: datetime, *, mailbox: str = ALICE, body: bytes = b"") -> Exchange:
    return Exchange(
        mailbox=mailbox,
        started_at=started_at,
        duration_ms=1,
        proto="EWS",
        method="POST",
        path=EWS_PATH,
        query="",
        status=200,
        user_agent="ua",
        cmd=None,
        device_id=None,
        device_type=None,
        ver="Exchange2013",
        ops=["GetFolder"],
        error_codes=[],
        request_headers={},
        response_headers={},
        request_body=body,
        request_size=len(body),
        response_body=None,
        response_size=0,
    )


def _write_three_days(directory: Path) -> None:
    capture = TrafficCapture({ALICE, "user-b@example.org"}, directory)
    capture.submit(_exchange(datetime(2026, 1, 2, 23, 59, 59, tzinfo=UTC)))
    capture.submit(_exchange(datetime(2026, 1, 3, 0, 0, 1, tzinfo=UTC)))
    capture.submit(
        _exchange(datetime(2026, 1, 3, 0, 0, 2, tzinfo=UTC), mailbox="user-b@example.org")
    )
    capture.close()


def test_one_file_per_mailbox_per_utc_day(tmp_path: Path) -> None:
    directory = tmp_path / "deep" / "caps"
    _write_three_days(directory)
    assert sorted(p.name for p in directory.iterdir()) == [
        f"{ALICE}.2026-01-02.jsonl",
        f"{ALICE}.2026-01-03.jsonl",
        "user-b@example.org.2026-01-03.jsonl",
    ]


@posix_only
def test_a_permissive_umask_cannot_widen_the_modes(tmp_path: Path) -> None:
    previous = os.umask(0)  # the worst case: nothing masked
    try:
        _write_three_days(tmp_path / "deep" / "caps")
    finally:
        os.umask(previous)
    directory = tmp_path / "deep" / "caps"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in directory.iterdir())


def _preexisting_file(tmp_path: Path) -> tuple[Path, Path]:
    directory = tmp_path / "caps"
    directory.mkdir()
    path = directory / f"{ALICE}.2026-01-02.jsonl"
    path.write_text('{"old":1}\n', encoding="utf-8")
    path.chmod(0o644)
    return directory, path


def test_an_existing_file_is_appended_to_not_replaced(tmp_path: Path) -> None:
    directory, path = _preexisting_file(tmp_path)
    capture = TrafficCapture({ALICE}, directory)
    capture.submit(_exchange(datetime(2026, 1, 2, 3, tzinfo=UTC)))
    capture.close()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


@posix_only
def test_an_existing_file_is_tightened_to_0600(tmp_path: Path) -> None:
    directory, path = _preexisting_file(tmp_path)
    capture = TrafficCapture({ALICE}, directory)
    capture.submit(_exchange(datetime(2026, 1, 2, 3, tzinfo=UTC)))
    capture.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_writer_works_where_there_are_no_unix_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no ``os.fchmod``/``O_NOFOLLOW``/``O_CLOEXEC`` and opens files in text mode."""
    monkeypatch.setattr(trafficcapture, "_posix_modes", lambda: False)

    def refused(*args: object) -> None:
        raise AssertionError("no chmod where there are no Unix modes")

    monkeypatch.setattr(os, "fchmod", refused, raising=False)
    monkeypatch.setattr(os, "chmod", refused)
    for name in ("O_NOFOLLOW", "O_CLOEXEC"):
        monkeypatch.delattr(os, name, raising=False)
    fresh = tmp_path / "windows-like"
    _write_three_days(fresh)
    assert len(list(fresh.iterdir())) == 3
    assert all(len(p.read_bytes().splitlines()) == 1 for p in fresh.iterdir())


def test_binary_mode_is_requested_where_the_platform_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "O_BINARY", 0x8000, raising=False)
    assert trafficcapture._open_flags() & 0x8000  # noqa: SLF001
    monkeypatch.delattr(os, "O_BINARY")
    assert not trafficcapture._open_flags() & 0x8000  # noqa: SLF001


def test_a_file_at_its_cap_drops_records_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.capture")
    one = trafficcapture.encode_record(build_record(_exchange(datetime(2026, 1, 2, tzinfo=UTC))))
    capture = TrafficCapture({ALICE}, tmp_path / "caps", max_file_bytes=len(one) * 2 + 5)
    for _ in range(5):
        capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))
    capture.submit(_exchange(datetime(2026, 1, 3, tzinfo=UTC)))  # another day: its own file
    capture.close()
    sizes = {
        p.name: len(p.read_text(encoding="utf-8").splitlines())
        for p in (tmp_path / "caps").iterdir()
    }
    assert sizes == {f"{ALICE}.2026-01-02.jsonl": 2, f"{ALICE}.2026-01-03.jsonl": 1}
    warnings = [
        r for r in caplog.records if "cap" in r.getMessage() and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1 and "2026-01-02" in warnings[0].getMessage()


# --- never breaks or slows a response ------------------------------------------------


async def test_a_blocked_writer_does_not_delay_responses(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    original = TrafficCapture._append

    def slow_append(self: TrafficCapture, *args: Any) -> None:
        gate.wait(10)
        original(self, *args)

    monkeypatch.setattr(TrafficCapture, "_append", slow_append)
    started = time.monotonic()
    for _ in range(3):
        await _eas(rig).folder_sync("0")
    assert time.monotonic() - started < 5, "responses waited for the capture writer"
    assert _read(rig.directory) == []  # still queued behind the blocked writer
    gate.set()
    assert len(await _records(rig)) == 3


async def test_io_errors_are_swallowed_and_logged(
    rig: Rig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.capture")
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    # Point the live recorder at a path whose parent is a regular file: every write fails.
    rig.capture._dir = blocker / "caps"  # noqa: SLF001
    rig.capture._dir_ready = False  # noqa: SLF001
    for _ in range(3):
        resp = await rig.client.post(_eas_url("FolderSync"), data=b"", headers=AUTH_ALICE)
        assert resp.status == 200
    await _flush(rig)
    messages = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.capture"]
    assert len(messages) == 1 and "could not record" in messages[0]  # throttled, one WARNING
    assert PASSWORD not in messages[0]


def test_an_unexpected_writer_error_is_logged_and_capture_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Not just OSError: a bug or a platform gap (the Windows ``os.fchmod`` AttributeError that
    once emptied every file) must show up in the log, and the next record must still be tried."""
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.capture")
    original = TrafficCapture._append
    calls: list[int] = []

    def flaky(self: TrafficCapture, *args: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise AttributeError("module 'os' has no attribute 'fchmod'")
        original(self, *args)

    monkeypatch.setattr(TrafficCapture, "_append", flaky)
    capture = TrafficCapture({ALICE}, tmp_path / "caps")
    capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))
    capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))
    capture.close()
    messages = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.capture"]
    assert len(messages) == 1 and "AttributeError" in messages[0] and "fchmod" in messages[0]
    (path,) = (tmp_path / "caps").iterdir()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1  # the second record was written


async def test_a_full_backlog_drops_records_without_blocking(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.capture")
    gate = threading.Event()
    original = TrafficCapture._append

    def slow_append(self: TrafficCapture, *args: Any) -> None:
        gate.wait(10)
        original(self, *args)

    monkeypatch.setattr(TrafficCapture, "_append", slow_append)
    monkeypatch.setattr(trafficcapture, "MAX_PENDING_RECORDS", 2)
    for _ in range(5):
        rig.capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))
    gate.set()
    await _flush(rig)
    assert len(_read(rig.directory)) == 2
    assert sum("backlogged" in r.getMessage() for r in caplog.records) == 1


async def test_a_snapshot_fault_does_not_fail_the_request(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def explode(self: TrafficCapture, exchange: Exchange) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(TrafficCapture, "submit", explode)
    resp = await rig.client.post(_eas_url("FolderSync"), data=b"", headers=AUTH_ALICE)
    assert resp.status == 200
    assert any("snapshot failed" in r.getMessage() for r in caplog.records)


async def test_close_flushes_queued_records(tmp_path: Path) -> None:
    capture = TrafficCapture({ALICE}, tmp_path / "caps")
    for _ in range(10):
        capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))
    await asyncio.to_thread(capture.close)
    (path,) = (tmp_path / "caps").iterdir()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 10
    capture.submit(_exchange(datetime(2026, 1, 2, tzinfo=UTC)))  # after close: ignored
    assert len(path.read_text(encoding="utf-8").splitlines()) == 10


def test_hostile_header_values_cannot_break_the_jsonl(tmp_path: Path) -> None:
    capture = TrafficCapture({ALICE}, tmp_path / "caps")
    exchange = _exchange(datetime(2026, 1, 2, tzinfo=UTC))
    exchange.user_agent = 'evil\r\n{"forged":true} \udcff'
    exchange.request_headers = trafficcapture.pick_headers(
        {"User-Agent": exchange.user_agent}, ["User-Agent"]
    )
    capture.submit(exchange)
    capture.close()
    (path,) = (tmp_path / "caps").iterdir()
    lines = path.read_bytes().split(b"\n")
    assert len(lines) == 2 and lines[1] == b""
    assert json.loads(lines[0])["user_agent"].startswith("evil\r\n")
    assert "forged" not in json.loads(lines[0])


def test_the_xml_reading_of_a_deep_or_odd_tree_never_raises() -> None:
    root = Element("AirSync", "Sync")
    node = root
    for _ in range(5000):  # deeper than the interpreter's recursion limit
        node = node.add(Element("AirSync", "Collection"))
    node.text = "x\x00y\r\n<&>"
    node.add(Element("Email2", "ConversationId", data=b"\x00\x01\xff"))
    xml, truncated = trafficcapture.eas_to_xml(root)
    assert not truncated and "&lt;&amp;&gt;" in xml and "&#13;" in xml and "\x00" not in xml
    assert 'opaque="base64">AAH/<' in xml
    assert 'xmlns:AirSync="AirSync" xmlns:Email2="Email2"' in xml


def _pox() -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Autodiscover xmlns="http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006">'
        "<Request><EMailAddress>alice@example.com</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
        "</Request></Autodiscover>"
    ).encode()
