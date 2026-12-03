"""The web UI and a message with raw UTF-8 headers (RFC 6532), and a compose to an EAI address."""

from __future__ import annotations

import json
from pathlib import Path

from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.store import OutboundMessage, SpecialFolder, session_scope

from .helpers import mids_in
from .test_compose import form, post

FIXTURE = Path(__file__).parent.parent.parent / "fixtures" / "eai-utf8-headers.eml"


def _fixture() -> bytes:
    """The message with CRLF line ends, as mail travels (the repository stores text files LF)."""
    return FIXTURE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


async def test_the_reader_shows_the_utf8_headers(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(_fixture())
    response = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert response.status == 200
    page = lxml_html.fromstring(f"<div>{await response.text()}</div>").text_content()
    assert "Grüße aus Zürich – 你好" in page
    assert "Jörg Müller" in page
    assert "алекс@пример.test" in page or "Алекс Пример" in page


async def test_a_web_send_to_an_eai_address_reaches_the_relay_queue(mail_web) -> None:
    harness, mail = mail_web
    response = await post(
        harness,
        "/mail/compose/send",
        form(to=["Алекс <алекс@пример.test>", "zoe@bücher.example"], subject="Grüße", body="Hi"),
    )
    assert response.status == 200 and (await response.json())["sent"]
    (sent_mid,) = mids_in(mail, SpecialFolder.SENT)
    assert sent_mid
    with session_scope(harness.factory) as db:
        row = db.scalars(select(OutboundMessage)).one()
        assert sorted(json.loads(row.envelope_to)) == sorted(
            ["алекс@xn--e1afmkfd.test", "zoe@xn--bcher-kva.example"]
        )
        head = (row.mime_blob or b"").split(b"\r\n\r\n", 1)[0].decode("utf-8")
    to_line = head.split("To:", 1)[1].split("\r\n", 1)[0]
    assert "алекс@xn--e1afmkfd.test" in to_line and "zoe@xn--bcher-kva.example" in to_line
    assert "=?" not in to_line  # (no encoded words in the address field)
