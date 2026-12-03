"""The shared HTML <-> plain-text converter on its surfaces.

EAS mail and PIM bodies, EAS notes and EWS ``t:Body`` all convert through ``content.textconv``:
plain text asked for as HTML is escaped and keeps its line breaks; HTML asked for as plain text is
its readable text. The converter itself is tested in ``test_textconv.py``.
"""

from __future__ import annotations

from pyexchangeserver.eas.dataclasses.email import BodyPreference, _serialize_body
from pyexchangeserver.eas.dataclasses.notes import NOTES
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.serializers import _body_element
from pyexchangeserver.store import Item

# --- the surfaces ------------------------------------------------------------------------------


def _body_text(body: Element, tag: str) -> str | None:
    node = body.find(tag)
    return node.text if node is not None else None


def test_eas_mail_plain_native_asked_as_html_is_escaped_with_line_breaks() -> None:
    item = Item(native_body_type=1, body="Hi Bob,\n\nSee <http://x.example/a> & a < b.\n")
    body = _serialize_body(item, [BodyPreference(type=2)])
    assert _body_text(body, "Type") == "2"
    data = _body_text(body, "Data") or ""
    assert "<br>" in data and "&lt;http://x.example/a&gt;" in data and "&amp;" in data
    assert "<http" not in data
    assert _body_text(body, "EstimatedDataSize") == str(len(data.encode()))


def test_eas_mail_html_native_asked_as_plain_is_readable_text() -> None:
    item = Item(
        native_body_type=2,
        body=(
            "<html><head><style>p{margin:0}</style></head><body><p>Hello&nbsp;&amp; bye</p>"
            "<div>y</div></body></html>"
        ),
    )
    body = _serialize_body(item, [BodyPreference(type=1)])
    assert _body_text(body, "Type") == "1"
    assert _body_text(body, "Data") == "Hello & bye\n\ny"


def test_eas_pim_body_uses_the_same_conversion() -> None:
    contact_note = Item(native_body_type=1, body="line one\nline two")
    body = _serialize_body(contact_note, [BodyPreference(type=2)], mail=False)
    assert _body_text(body, "Data") == "<html><body>line one<br>\r\nline two</body></html>"
    html_note = Item(native_body_type=2, body="<p>Agenda</p><p>Budget &amp; plan</p>")
    body = _serialize_body(html_note, [BodyPreference(type=1)], mail=False)
    assert _body_text(body, "Data") == "Agenda\n\nBudget & plan"


def test_eas_note_plain_type2_keeps_line_breaks_and_html_type1_is_converted() -> None:
    plain = Item(native_body_type=1, body="first\nsecond & third", subject="n")
    data = _body_text(NOTES._body(plain, [BodyPreference(type=2)]), "Data") or ""
    assert data == "<html><body>first<br>\r\nsecond &amp; third</body></html>"
    html = Item(native_body_type=2, body="<div>first</div><div>second &amp; third</div>")
    assert _body_text(NOTES._body(html, [BodyPreference(type=1)]), "Data") == (
        "first\nsecond & third"
    )


def test_ews_body_conversions_are_the_same_two_functions() -> None:
    plain = Item(native_body_type=1, body="a < b\nsecond")
    assert _body_element(plain, "HTML") == (
        '<t:Body BodyType="HTML">&lt;html&gt;&lt;body&gt;a &amp;lt; b&lt;br&gt;\r\n'
        "second&lt;/body&gt;&lt;/html&gt;</t:Body>"
    )
    assert _body_element(plain, "Text") == '<t:Body BodyType="Text">a &lt; b\nsecond</t:Body>'
    html = Item(native_body_type=2, body="<head><style>x{}</style></head><p>One</p><p>Two</p>")
    assert _body_element(html, "Text") == '<t:Body BodyType="Text">One\n\nTwo</t:Body>'
    assert _body_element(html, "Best") == (
        '<t:Body BodyType="HTML">&lt;head&gt;&lt;style&gt;x{}&lt;/style&gt;&lt;/head&gt;'
        "&lt;p&gt;One&lt;/p&gt;&lt;p&gt;Two&lt;/p&gt;</t:Body>"
    )
