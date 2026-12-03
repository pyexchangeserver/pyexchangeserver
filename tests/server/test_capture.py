"""Tests for the Phase-0 capture stub's rendering and routing."""

from __future__ import annotations

from pathlib import Path

from pyexchangeserver.capture import EAS_PATH, _render_body, build_app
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


def test_render_invalid_wbxml_falls_back_to_hex() -> None:
    rendered = _render_body("application/vnd.ms-sync.wbxml", b"\x03\xff\xff")
    assert "decode failed" in rendered or "hex:" in rendered


def test_app_routes_the_three_surfaces(tmp_path: Path) -> None:
    app = build_app(tmp_path)
    routes = {r.resource.canonical for r in app.router.routes() if r.resource is not None}
    assert EAS_PATH in routes
    assert "/EWS/Exchange.asmx" in routes
    assert "/autodiscover/autodiscover.xml" in routes
