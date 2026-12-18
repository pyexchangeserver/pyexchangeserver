"""Tests for the Phase-0 capture stub's rendering and routing."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.capture import EAS_PATH, EWS_PATH, _render_body, build_app
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.wbxml import Element, encode


def test_render_wbxml_body_decodes_to_tree() -> None:
    doc = encode(Element("AirSync", "Sync", children=[Element("AirSync", "SyncKey", text="0")]))
    rendered = _render_body("application/vnd.ms-sync.wbxml", doc)
    assert "AirSync:Sync" in rendered
    assert "AirSync:SyncKey = '0'" in rendered


def test_render_text_body_passthrough() -> None:
    assert _render_body("text/xml", b"<Autodiscover/>") == "<Autodiscover/>"


def test_render_empty_body() -> None:
    assert _render_body("text/xml", b"") == "(empty body)"


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/vnd.ms-sync.wbxml", b"\x03\xff\xffsecret"),
        ("text/xml", b"<Password>secret"),
        ("application/x-www-form-urlencoded", b"password=secret"),
        ("application/octet-stream", b"\xffsecret"),
    ],
)
def test_undecodable_bodies_are_withheld(content_type: str, body: bytes) -> None:
    rendered = _render_body(content_type, body)
    assert "decode failed" in rendered
    assert "secret" not in rendered and b"secret".hex() not in rendered


def test_xml_credentials_are_redacted_in_nested_and_encoded_xml() -> None:
    xml = (
        '<Envelope xmlns:t="urn:types" Password="secret">'
        "<t:Security><t:BinarySecurityToken>secret</t:BinarySecurityToken></t:Security>"
        "<t:Password><![CDATA[secret]]></t:Password>"
        "<ClientToken>secret</ClientToken><GetFolder/></Envelope>"
    )
    rendered = _render_body("text/xml", xml.encode("utf-16"))
    assert "secret" not in rendered
    assert rendered.count("***") == 4
    assert "GetFolder" in rendered


async def test_capture_omits_credentials_and_keeps_protocol_diagnostics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "captures"
    document = Element("Settings", "Settings")
    document.add(Element("Settings", "Password", text="secret-body"))
    headers = {
        "Content-Type": "application/vnd.ms-sync.wbxml",
        "Cookie": "session=secret-cookie",
        "Authorization": "Basic secret-basic",
        "Proxy-Authorization": "Basic secret-proxy",
        "X-MS-PolicyKey": "secret-policy",
        "X-Client-Token": "secret-token",
        "MS-ASProtocolVersion": "16.1",
    }
    packed = build_base64_query(
        EasQuery("Settings", "secret-device", "iPhone", "16.1", policy_key=12345678)
    )
    async with TestClient(TestServer(build_app(directory))) as client:
        for query in ("Cmd=Settings&User=secret-user&token=secret-query", packed):
            response = await client.post(
                f"{EAS_PATH}?{query}", data=encode(document), headers=headers
            )
            assert response.status == 200
        response = await client.post(
            f"{EWS_PATH}?token=secret-query",
            data=b"<Envelope><Password>secret-xml</Password><GetFolder/></Envelope>",
        )
        assert response.status == 200
        response = await client.post("/secret-path", data=b"<entry>secret-other</entry>")
        assert response.status == 404
    files = sorted(directory.glob("*.txt"))
    assert len(files) == 4
    if os.name == "posix":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files)
    records = [path.read_text("utf-8") for path in files]
    for record in records[:2]:
        assert "Cmd=Settings" in record
        assert "MS-ASProtocolVersion: 16.1" in record
        assert "Settings:Password = '***'" in record
    assert "<Password>***</Password>" in records[2]
    for output in [*records, capsys.readouterr().out]:
        assert "secret" not in output
        assert packed not in output
        assert "12345678" not in output


def test_app_routes_the_three_surfaces(tmp_path: Path) -> None:
    app = build_app(tmp_path)
    routes = {r.resource.canonical for r in app.router.routes() if r.resource is not None}
    assert EAS_PATH in routes
    assert "/EWS/Exchange.asmx" in routes
    assert "/autodiscover/autodiscover.xml" in routes
