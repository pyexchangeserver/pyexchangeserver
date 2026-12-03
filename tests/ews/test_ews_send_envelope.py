"""EWS submission-envelope fidelity: SendItem derives the SMTP
envelope from the stored recipient rows unioned with the blob's To/Cc/Bcc
headers, and CreateItem's structured send dispositions derive it from the
recipient ELEMENTS (the composed MIME deliberately omits the Bcc header), so
neither representation's recipients silently miss RCPT TO.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server,
seeding through the real CreateItem/deliver/store paths.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    RecipientType,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'envelope.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _saved_item_id(message: Element) -> str:
    """The opaque ItemId of the single item a CreateItem response saved."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    assert opaque
    return opaque


def _envelope(factory: sessionmaker[Session]) -> list[str]:
    """The single OutboundMessage row's decoded envelope_to list."""
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        recipients = json.loads(message.envelope_to)
        assert isinstance(recipients, list)
        return recipients


async def test_raw_mime_saveonly_draft_with_bcc_header_no_dupes(ews: Fixture) -> None:
    """Union fence: a raw-t:MimeContent SaveOnly draft's blob DOES
    carry its Bcc header, but deliver stored TO/CC rows only (no BCC row), so a
    rows-only envelope would drop the blind recipient. The union keeps the
    header-Bcc address exactly once — the TO row dedupes against the To header
    instead of double-adding."""
    factory, client = ews
    ews_client = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "Bob <bob@corp.example>"
    draft["Bcc"] = "Dave <dave@corp.example>"
    draft["Subject"] = "Quiet plans"
    draft.set_content("keep dave hidden")

    (created,) = await ews_client.create_item("SaveOnly", mime=draft.as_bytes())
    assert created.get("ResponseClass") == "Success"
    saved_id = _saved_item_id(created)

    (sent,) = await ews_client.send_item(saved_id)
    assert sent.get("ResponseClass") == "Success"

    # Header order preserved; the header-Bcc address appears exactly once.
    assert _envelope(factory) == ["bob@corp.example", "dave@corp.example"]


async def test_structured_sendandsavecopy_bcc_reaches_envelope(ews: Fixture) -> None:
    """A structured SendAndSaveCopy's t:BccRecipients reach RCPT TO
    (element-derived envelope) while the wire MIME stays Bcc-free, and the Sent
    copy keeps the blind recipient as a BCC row only — never as a header."""
    factory, client = ews
    ews_client = _make_client(client)

    (created,) = await ews_client.create_item(
        "SendAndSaveCopy",
        subject="Quiet plans",
        body="keep dave hidden",
        to=["bob@corp.example"],
        bcc=["dave@corp.example"],
    )
    assert created.get("ResponseClass") == "Success"
    # [MS-OXWSMSG] R86: the saved copy's ItemId is not returned for SendAndSaveCopy.
    assert created.find(f"{_m('Items')}/*") is None

    with session_scope(factory) as session:
        outbound = session.scalar(select(OutboundMessage))
        assert outbound is not None
        # ToRecipients then BccRecipients — the element walk order.
        assert json.loads(outbound.envelope_to) == ["bob@corp.example", "dave@corp.example"]
        assert b"Bcc" not in outbound.mime_blob  # wire privacy: no Bcc header relays
        sent_copy = session.scalar(select(Item))
        assert sent_copy is not None  # the only stored item is the Sent copy
        bcc_rows = [
            r.email_address for r in sent_copy.recipients if r.recipient_type == RecipientType.BCC
        ]
        assert bcc_rows == ["dave@corp.example"]  # _enrich_message ran on the copy
        assert sent_copy.mime_blob is not None
        assert b"Bcc" not in sent_copy.mime_blob  # rows-only: no stored Bcc header


async def test_structured_sendonly_bcc_only_delivers(ews: Fixture) -> None:
    """Worst case: a structured SendOnly whose ONLY recipient
    is t:BccRecipients used to submit a zero-recipient envelope (the composed
    MIME has no Bcc header) — the element-derived envelope now delivers it."""
    factory, client = ews
    ews_client = _make_client(client)

    (sent,) = await ews_client.create_item(
        "SendOnly",
        subject="For your eyes only",
        body="quiet",
        bcc=["dave@corp.example"],
    )
    assert sent.get("ResponseClass") == "Success"

    assert _envelope(factory) == ["dave@corp.example"]


async def test_raw_mimecontent_send_envelope_is_the_headers_plus_the_elements(
    ews: Fixture,
) -> None:
    """The raw t:MimeContent path derives its envelope from the MIME headers; recipient ELEMENTS
    sent alongside t:MimeContent are recipients of the item too (macOS Mail 844 names its blind
    recipient only there), so the envelope is the union -- each address once. It used to ignore
    them ("today's behavior") and silently dropped the blind recipient."""
    factory, client = ews
    ews_client = _make_client(client)
    raw = EmailMessage()
    raw["From"] = "Alice Example <alice@example.com>"
    raw["To"] = "Bob <bob@corp.example>"
    raw["Bcc"] = "Dave <dave@corp.example>"
    raw["Subject"] = "Raw bytes rule"
    raw.set_content("headers are authoritative here")

    (sent,) = await ews_client.create_item(
        "SendOnly", mime=raw.as_bytes(), bcc=["eve@corp.example"]
    )
    assert sent.get("ResponseClass") == "Success"

    # The header-derived set, then eve's element (set2-03).
    assert _envelope(factory) == ["bob@corp.example", "dave@corp.example", "eve@corp.example"]


async def test_structured_saveonly_does_not_submit(ews: Fixture) -> None:
    """Guard: SaveOnly never submits — the envelope threading
    touched only the send dispositions."""
    factory, client = ews
    ews_client = _make_client(client)

    (created,) = await ews_client.create_item(
        "SaveOnly",
        subject="Draft only",
        body="not going anywhere",
        to=["bob@corp.example"],
        bcc=["dave@corp.example"],
    )
    assert created.get("ResponseClass") == "Success"
    _saved_item_id(created)

    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None
