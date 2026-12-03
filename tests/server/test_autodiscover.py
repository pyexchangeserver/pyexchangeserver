"""POX Autodiscover endpoint tests ([MS-OXDSCLI] / [MS-ASCMD] 2.2.1.1)."""

from __future__ import annotations

import base64
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET

from pyexchangeserver.autodiscover import (
    SCHEMA_MOBILESYNC,
    SCHEMA_OUTLOOK,
    add_autodiscover_routes,
)
from pyexchangeserver.store import (
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

AUTH = {"Authorization": "Basic " + base64.b64encode(b"alice@example.com:pw").decode()}


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncIterator[TestClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ad.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw", display_name="Alice A")
        session.add(UserAddress(user_id=user.id, address="ali@example.com"))
    app = web.Application()
    add_autodiscover_routes(app, factory)
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    try:
        yield test_client
    finally:
        await test_client.close()


def _request_xml(schema: str, email: str = "alice@example.com") -> bytes:
    ns = (
        "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
        if "mobilesync" in schema
        else "http://schemas.microsoft.com/exchange/autodiscover/outlook/requestschema/2006"
    )
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<Autodiscover xmlns="{ns}"><Request>'
        f"<EMailAddress>{email}</EMailAddress>"
        f"<AcceptableResponseSchema>{schema}</AcceptableResponseSchema>"
        f"</Request></Autodiscover>"
    ).encode()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_text(root: ET.Element, name: str) -> str | None:
    # defusedxml returns stdlib Elements; tag is always str for parsed XML.
    for node in root.iter():
        if isinstance(node.tag, str) and _local(node.tag) == name:
            return node.text
    return None


async def test_unauthenticated_gets_basic_challenge(client: TestClient) -> None:
    resp = await client.post("/autodiscover/autodiscover.xml", data=_request_xml(SCHEMA_MOBILESYNC))
    assert resp.status == 401
    assert resp.headers["WWW-Authenticate"].startswith("Basic")


async def test_mobilesync_response_advertises_eas(client: TestClient) -> None:
    resp = await client.post(
        "/autodiscover/autodiscover.xml", data=_request_xml(SCHEMA_MOBILESYNC), headers=AUTH
    )
    assert resp.status == 200
    assert resp.content_type == "text/xml"
    root = SafeET.fromstring(await resp.text())
    assert _find_text(root, "Type") == "MobileSync"
    url = _find_text(root, "Url")
    assert url is not None and url.endswith("/Microsoft-Server-ActiveSync")
    assert url.startswith("https://")
    assert _find_text(root, "Name") == url  # Name repeats the URL for MobileSync
    assert _find_text(root, "DisplayName") == "Alice A"
    assert _find_text(root, "EMailAddress") == "alice@example.com"


async def test_outlook_response_advertises_ews(client: TestClient) -> None:
    resp = await client.post(
        "/autodiscover/autodiscover.xml", data=_request_xml(SCHEMA_OUTLOOK), headers=AUTH
    )
    assert resp.status == 200
    root = SafeET.fromstring(await resp.text())
    assert _find_text(root, "Type") == "EXPR"
    assert _find_text(root, "AccountType") == "email"
    assert _find_text(root, "Action") == "settings"
    assert _find_text(root, "AuthPackage") == "basic"
    assert _find_text(root, "SSL") == "on"
    ews = _find_text(root, "EwsUrl")
    assert ews is not None and ews.endswith("/EWS/Exchange.asmx")
    assert _find_text(root, "ASUrl") == ews
    assert _find_text(root, "LegacyDN") is not None
    assert _find_text(root, "DeploymentId") is not None


async def test_path_is_case_insensitive(client: TestClient) -> None:
    for path in ("/Autodiscover/Autodiscover.xml", "/AUTODISCOVER/AUTODISCOVER.XML"):
        resp = await client.post(path, data=_request_xml(SCHEMA_MOBILESYNC), headers=AUTH)
        assert resp.status == 200, path


async def test_unknown_schema_yields_601(client: TestClient) -> None:
    resp = await client.post(
        "/autodiscover/autodiscover.xml",
        data=_request_xml("http://schemas.microsoft.com/exchange/autodiscover/other/2010"),
        headers=AUTH,
    )
    assert resp.status == 200  # framework errors ride a 200 per the spec examples
    root = SafeET.fromstring(await resp.text())
    assert _find_text(root, "ErrorCode") == "601"


async def test_malformed_xml_yields_600(client: TestClient) -> None:
    resp = await client.post(
        "/autodiscover/autodiscover.xml", data=b"this is not xml", headers=AUTH
    )
    assert resp.status == 200
    root = SafeET.fromstring(await resp.text())
    assert _find_text(root, "ErrorCode") == "600"


async def test_mobilesync_foreign_email_yields_action_error(client: TestClient) -> None:
    """MS-ASCMD S01_TC02 mirror: an EMailAddress that is not the authenticated
    user's must produce Response > Action > Error with a non-1 Status."""
    resp = await client.post(
        "/autodiscover/autodiscover.xml",
        data=_request_xml(SCHEMA_MOBILESYNC, email="InvallidEmailAddress@example.com"),
        headers=AUTH,
    )
    assert resp.status == 200
    root = SafeET.fromstring(await resp.text())
    # AutodiscoverMobileSync.xsd sequence: Culture?, User?, Action?; the User
    # block echoes the address the client asked about.
    response = root[0]
    assert [_local(c.tag) for c in response] == ["Culture", "User", "Action"]
    user, action = response[1], response[2]
    assert [_local(c.tag) for c in user] == ["EMailAddress"]
    assert user[0].text == "InvallidEmailAddress@example.com"
    assert [_local(c.tag) for c in action] == ["Error"]  # no Settings on failure
    error = action[0]
    status = _find_text(error, "Status")
    assert status is not None and status != "1"  # success is never sent (R4001)
    assert status == "2"


async def test_mobilesync_alias_email_is_accepted(client: TestClient) -> None:
    """A secondary address of the authenticated user is not a mismatch, and the
    comparison is case-insensitive."""
    for email in ("ali@example.com", "ALICE@Example.COM"):
        resp = await client.post(
            "/autodiscover/autodiscover.xml",
            data=_request_xml(SCHEMA_MOBILESYNC, email=email),
            headers=AUTH,
        )
        root = SafeET.fromstring(await resp.text())
        assert _find_text(root, "Error") is None, email
        assert _find_text(root, "Type") == "MobileSync", email


async def test_multiple_request_elements_yield_600(client: TestClient) -> None:
    """MS-ASCMD S01_TC03 mirror: two Request elements -> ErrorCode 600."""
    ns = "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
    request = (
        f"<EMailAddress>alice@example.com</EMailAddress>"
        f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
    )
    body = (
        f'<?xml version="1.0" encoding="utf-8"?><Autodiscover xmlns="{ns}">'
        f"<Request>{request}</Request><Request>{request}</Request></Autodiscover>"
    ).encode()
    resp = await client.post("/autodiscover/autodiscover.xml", data=body, headers=AUTH)
    assert resp.status == 200
    root = SafeET.fromstring(await resp.text())
    assert _find_text(root, "ErrorCode") == "600"


async def test_external_host_override(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ad2.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    app = web.Application()
    add_autodiscover_routes(app, factory, external_host="mail.example.com")
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    try:
        resp = await test_client.post(
            "/autodiscover/autodiscover.xml", data=_request_xml(SCHEMA_MOBILESYNC), headers=AUTH
        )
        root = SafeET.fromstring(await resp.text())
        assert _find_text(root, "Url") == "https://mail.example.com/Microsoft-Server-ActiveSync"
    finally:
        await test_client.close()


# --- Autodiscover v2 JSON GET (/autodiscover/autodiscover.json, [MS-OXDISCO] 2.2.4) ---


async def test_autodiscover_v2_ews_url(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json",
        params={"Email": "alice@example.com", "Protocol": "EWS"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["Url"].endswith("/EWS/Exchange.asmx")


async def test_autodiscover_v2_activesync_url(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json",
        params={"Email": "alice@example.com", "Protocol": "ActiveSync"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["Url"].endswith("/Microsoft-Server-ActiveSync")


async def test_autodiscover_v2_autodiscoverv1_url(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json",
        params={"Email": "alice@example.com", "Protocol": "AutodiscoverV1"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["Url"].endswith("/Autodiscover/Autodiscover.xml")


async def test_autodiscover_v2_unknown_protocol_400(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json",
        params={"Email": "alice@example.com", "Protocol": "Bogus"},
    )
    assert resp.status == 400


async def test_autodiscover_v2_missing_protocol_400(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json", params={"Email": "alice@example.com"}
    )
    assert resp.status == 400


async def test_autodiscover_v2_json_content_type(client: TestClient) -> None:
    resp = await client.get(
        "/autodiscover/autodiscover.json",
        params={"Email": "alice@example.com", "Protocol": "EWS"},
    )
    assert resp.status == 200
    assert resp.content_type == "application/json"


async def test_autodiscover_v2_case_insensitive_path(client: TestClient) -> None:
    resp = await client.get(
        "/AutoDiscover/AutoDiscover.json",
        params={"Email": "alice@example.com", "Protocol": "EWS"},
    )
    assert resp.status == 200


async def test_autodiscover_v2_external_host_override(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ad3.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    app = web.Application()
    add_autodiscover_routes(app, factory, external_host="mail.example.com")
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    try:
        resp = await test_client.get(
            "/autodiscover/autodiscover.json",
            params={"Email": "alice@example.com", "Protocol": "EWS"},
        )
        assert resp.status == 200
        data = await resp.json()
        assert data["Url"] == "https://mail.example.com/EWS/Exchange.asmx"
    finally:
        await test_client.close()


def test_start_up_points_autodiscover_at_the_primary_mail_host(tmp_path: Path) -> None:
    """Every domain's clients are sent to the primary domain's mail host, the one name that
    carries the server's address; without a domain the request's own Host is used."""
    from pyexchangeserver.__main__ import _primary_mail_host
    from pyexchangeserver.store.models import MailDomain

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'primary.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    assert _primary_mail_host(factory) is None
    with session_scope(factory) as session:
        session.add(MailDomain(name="example.net", mail_host="mail.example.net", is_primary=False))
        session.add(MailDomain(name="example.org", mail_host="Mail.Example.org.", is_primary=True))
    assert _primary_mail_host(factory) == "mail.example.org"
    source = Path(__file__).parents[2].joinpath("src/pyexchangeserver/__main__.py").read_text()
    assert "external_host=_primary_mail_host(factory)" in source
