"""A message with raw UTF-8 headers (RFC 6532) as EWS shows it, and EWS sends to EAI addresses."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

FIXTURE = Path(__file__).parent.parent / "fixtures" / "eai-utf8-headers.eml"


def _fixture() -> bytes:
    """The message with CRLF line ends, as mail travels (the repository stores text files LF)."""
    return FIXTURE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


Fixture = tuple[sessionmaker[Session], TestClient]
ME = "alex@example.org"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eai.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, ME, "pw", display_name="Alex Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


async def test_getitem_shows_the_utf8_headers_and_the_mime_as_received(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as db:
        box = db.scalars(select(Mailbox)).one()
        mid = deliver(db, box, _fixture(), folder_role=SpecialFolder.INBOX).mid
    ews_client = EwsClient(client, username=ME, password="pw")
    found = await ews_client.find_item("inbox")
    (message,) = found[0].iter(_t("Message"))
    item_id = message.find(_t("ItemId"))
    assert item_id is not None and mid
    (got,) = await ews_client.get_item(
        item_id.get("Id") or "", shape="AllProperties", include_mime=True
    )
    item = got.find(f"{{{NS_M}}}Items/{_t('Message')}")
    assert item is not None
    assert item.findtext(_t("Subject")) == "Grüße aus Zürich – 你好"
    sender = item.find(f"{_t('From')}/{_t('Mailbox')}")
    assert sender is not None
    assert sender.findtext(_t("Name")) == "Jörg Müller"
    assert sender.findtext(_t("EmailAddress")) == "jörg@bücher.example"
    addresses = {
        box.findtext(_t("EmailAddress"))
        for box in item.iterfind(f".//{_t('ToRecipients')}/{_t('Mailbox')}")
    }
    assert addresses == {"alex@example.org", "алекс@пример.test"}
    mime = base64.b64decode(item.findtext(_t("MimeContent")) or "")
    assert "Subject: Grüße aus Zürich – 你好".encode() in mime


async def test_createitem_send_to_an_eai_address_queues_it(ews: Fixture) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username=ME, password="pw")
    (created,) = await ews_client.create_item(
        "SendAndSaveCopy",
        subject="Grüße",
        body="Hällo",
        to=["алекс@пример.test", "Zoë@bücher.example"],
    )
    assert created.get("ResponseClass") == "Success", created.findtext(f"{{{NS_M}}}ResponseCode")
    with session_scope(factory) as db:
        row = db.scalars(select(OutboundMessage)).one()
        recipients = json.loads(row.envelope_to)
        assert recipients == ["алекс@пример.test", "Zoë@bücher.example"]
        mime = row.mime_blob or b""
    head = mime.split(b"\r\n\r\n", 1)[0].decode("utf-8")
    assert "алекс@xn--e1afmkfd.test" in head  # (raw UTF-8 local part, domain as its A-label)
    assert "Zoë@xn--bcher-kva.example" in head
    assert "=?" not in head.split("To:", 1)[1].split("\r\n", 1)[0]  # no encoded words in the To


async def test_savedraft_then_senditem_to_an_eai_address(ews: Fixture) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username=ME, password="pw")
    (created,) = await ews_client.create_item(
        "SaveOnly", subject="Entwurf", body="x", to=["алекс@пример.test"]
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    (sent,) = await ews_client.send_item(node.get("Id") or "", save_to_sent=True)
    assert sent.get("ResponseClass") == "Success", sent.findtext(f"{{{NS_M}}}ResponseCode")
    with session_scope(factory) as db:
        row = db.scalars(select(OutboundMessage)).one()
        # (the envelope is read from the composed headers, which carry the domain as its A-label)
        assert json.loads(row.envelope_to) == ["алекс@xn--e1afmkfd.test"]
