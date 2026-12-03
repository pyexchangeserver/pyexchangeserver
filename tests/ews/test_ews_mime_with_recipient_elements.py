"""CreateItem t:Message carrying t:MimeContent AND recipient elements (audit set 2 follow-up).

macOS 27 Mail (build 844, staging capture 2026-10-14) sends a message with
``MessageDisposition="SendOnly"`` as t:MimeContent whose MIME has NO ``Bcc:`` header (To / From /
Subject only), PLUS structured elements after it -- t:Importance, extended properties,
t:ToRecipients, t:BccRecipients (the blind address) and t:From. The server relayed it to the To
address only: the envelope of the raw-MIME shape came from the MIME headers alone, so the Bcc
recipient was silently dropped.

Exchange applies the elements given beside t:MimeContent as properties of the item, recipient table
included ([MS-OXWSMSG] BccRecipients / ToRecipients / CcRecipients), so they ARE recipients: the
submission envelope is the union (case-insensitive, order-stable) of the MIME headers' To / Cc / Bcc
and the elements', the stored / Sent copy and a saved draft carry the blind ones as BCC rows, and
the wire copy never carries a Bcc header. A t:From beside the MIME goes through the same
send-identity gate as the MIME's From.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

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

OWNER = "alice@example.com"
TO = "s2-to@example.net"
BCC = "s2-bcc@example.net"
CC = "s2-cc@example.net"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'beside.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
        create_user(session, "mallory@example.com", "pw", display_name="Mallory")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


def _mime(*, to: str | None = TO, bcc: str | None = None, from_: str | None = OWNER) -> bytes:
    """What Mail 844 puts in t:MimeContent: To / From / Subject, no Bcc header."""
    message = EmailMessage()
    if from_ is not None:
        message["From"] = f"Alice Example <{from_}>"
    if to is not None:
        message["To"] = to
    if bcc is not None:
        message["Bcc"] = bcc
    message["Subject"] = "Plans"
    message["Message-ID"] = "<844-plans@example.com>"
    message.set_content("see you there")
    return message.as_bytes()


def _boxes(tag: str, *addresses: str) -> str:
    inner = "".join(
        f"<t:Mailbox><t:EmailAddress>{escape(a)}</t:EmailAddress></t:Mailbox>" for a in addresses
    )
    return f"<t:{tag}>{inner}</t:{tag}>"


def _from_element(address: str) -> str:
    return (
        f"<t:From><t:Mailbox><t:Name>Alice Example</t:Name>"
        f"<t:EmailAddress>{escape(address)}</t:EmailAddress></t:Mailbox></t:From>"
    )


#: The structured elements Mail 844 sends after the MimeContent, in schema order.
_IMPORTANCE = "<t:Importance>Normal</t:Importance>"
_EXTENDED = (
    '<t:ExtendedProperty><t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
    'PropertyName="mail-844-marker" PropertyType="String"/>'
    "<t:Value>1</t:Value></t:ExtendedProperty>"
)


async def _create(
    client: TestClient, disposition: str, mime: bytes, elements_xml: str = ""
) -> Element:
    body = (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(mime).decode('ascii')}</t:MimeContent>"
        f"{elements_xml}</t:Message></m:Items></m:CreateItem>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return message


def _code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


def _mail_844(*, bcc: str = BCC, to: str = TO, from_: str = OWNER) -> str:
    return (
        _IMPORTANCE
        + _EXTENDED
        + _boxes("ToRecipients", to)
        + _boxes("BccRecipients", bcc)
        + _from_element(from_)
    )


def _outbound(factory: sessionmaker[Session]) -> list[tuple[list[str], bytes]]:
    with session_scope(factory) as session:
        return [
            (json.loads(row.envelope_to), bytes(row.mime_blob))
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def _addressed(item: Item) -> list[tuple[int, str | None]]:
    """The (role, address) of the item's To / Cc / Bcc rows, sorted (not the From row)."""
    return sorted(
        (r.recipient_type, r.email_address)
        for r in item.recipients
        if r.recipient_type in (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
    )


def _wire_has_no_bcc(wire: bytes, *blind: str) -> bool:
    return message_from_bytes(wire)["Bcc"] is None and not any(a.encode() in wire for a in blind)


async def test_mail_844_shape_sendonly_reaches_the_bcc_recipient(ews: Fixture) -> None:
    """The exact shape: MIME without Bcc + ToRecipients + BccRecipients + From, SendOnly."""
    factory, client = ews

    message = await _create(client, "SendOnly", _mime(), _mail_844())

    assert _code(message) == "NoError"
    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, BCC]  # the header's To, then the element's blind recipient
    assert _wire_has_no_bcc(wire, BCC)  # blind means blind: nothing on the wire names it


async def test_mail_844_shape_sendandsavecopy_keeps_the_blind_recipient_as_a_row(
    ews: Fixture,
) -> None:
    factory, client = ews

    message = await _create(client, "SendAndSaveCopy", _mime(), _mail_844())

    assert _code(message) == "NoError"
    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, BCC] and _wire_has_no_bcc(wire, BCC)
    with session_scope(factory) as session:
        sent = session.scalar(select(Item))
        assert sent is not None  # the only stored item is the Sent copy
        assert _addressed(sent) == [(RecipientType.TO, TO), (RecipientType.BCC, BCC)]


async def test_a_cc_element_beside_the_mime_is_a_recipient_too(ews: Fixture) -> None:
    factory, client = ews

    await _create(
        client,
        "SendOnly",
        _mime(),
        _boxes("ToRecipients", TO) + _boxes("CcRecipients", CC) + _boxes("BccRecipients", BCC),
    )

    ((envelope, _),) = _outbound(factory)
    assert envelope == [TO, CC, BCC]


async def test_an_address_named_by_both_is_delivered_once(ews: Fixture) -> None:
    factory, client = ews

    await _create(
        client,
        "SendOnly",
        _mime(to=TO, bcc=BCC),
        _boxes("ToRecipients", TO.upper()) + _boxes("BccRecipients", BCC.title()),
    )

    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, BCC]  # the header's spelling wins, each address exactly once
    assert _wire_has_no_bcc(wire, BCC)


async def test_a_mime_bcc_header_and_a_different_element_bcc_are_both_blind_recipients(
    ews: Fixture,
) -> None:
    factory, client = ews

    await _create(
        client,
        "SendAndSaveCopy",
        _mime(bcc="header-bcc@example.net"),
        _boxes("BccRecipients", BCC),
    )

    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, "header-bcc@example.net", BCC]
    assert _wire_has_no_bcc(wire, BCC, "header-bcc@example.net")
    with session_scope(factory) as session:
        sent = session.scalar(select(Item))
        assert sent is not None
        blind = sorted(
            r.email_address for r in sent.recipients if r.recipient_type == RecipientType.BCC
        )
        assert blind == sorted(["header-bcc@example.net", BCC])


async def test_a_mime_bcc_header_with_no_elements_is_still_delivered_and_stripped(
    ews: Fixture,
) -> None:
    factory, client = ews

    message = await _create(client, "SendOnly", _mime(bcc=BCC))

    assert _code(message) == "NoError"
    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, BCC]
    assert _wire_has_no_bcc(wire, BCC)


async def test_elements_without_the_mime_naming_anyone_still_send(ews: Fixture) -> None:
    """A MIME with no recipient header of its own and the recipients only in the elements."""
    factory, client = ews

    message = await _create(
        client,
        "SendOnly",
        _mime(to=None),
        _boxes("ToRecipients", TO) + _boxes("BccRecipients", BCC),
    )

    assert _code(message) == "NoError"
    ((envelope, wire),) = _outbound(factory)
    assert envelope == [TO, BCC] and _wire_has_no_bcc(wire, BCC)


async def test_a_saved_draft_keeps_the_recipients_the_elements_gave_and_sends_to_them(
    ews: Fixture,
) -> None:
    """SaveOnly stores the rows (Bcc, and a To the MIME did not name); SendItem then reaches all."""
    factory, client = ews

    message = await _create(
        client,
        "SaveOnly",
        _mime(to=TO),
        _boxes("ToRecipients", TO, "extra-to@example.net") + _boxes("BccRecipients", BCC),
    )
    assert _code(message) == "NoError"
    assert _outbound(factory) == []
    saved = message.find(f"{{{NS_M}}}Items/{{{NS_T}}}Message/{{{NS_T}}}ItemId")
    assert saved is not None and saved.get("Id")
    with session_scope(factory) as session:
        draft = session.scalar(select(Item))
        assert draft is not None
        assert _addressed(draft) == sorted(
            [
                (RecipientType.TO, TO),
                (RecipientType.TO, "extra-to@example.net"),
                (RecipientType.BCC, BCC),
            ]
        )

    (sent,) = await _client(client).send_item(saved.get("Id") or "")

    assert sent.get("ResponseClass") == "Success"
    ((envelope, wire),) = _outbound(factory)
    assert sorted(envelope) == sorted([TO, "extra-to@example.net", BCC])
    assert _wire_has_no_bcc(wire, BCC)


# --------------------------------------------------------------------------- #
# t:From beside the MIME goes through the same send-identity gate as the MIME's From
# --------------------------------------------------------------------------- #


async def test_a_from_element_the_caller_may_not_assert_is_refused(ews: Fixture) -> None:
    factory, client = ews

    message = await _create(
        client,
        "SendOnly",
        _mime(),
        _boxes("ToRecipients", TO) + _from_element("mallory@example.com"),
    )

    assert _code(message) == "ErrorSendAsDenied"
    assert _outbound(factory) == []


async def test_a_from_element_stands_in_for_a_mime_without_a_from(ews: Fixture) -> None:
    """The MIME names no From: the element is the originator, validated like the header would be
    (and stamped as the caller's own identity when it is)."""
    factory, client = ews

    message = await _create(
        client, "SendOnly", _mime(from_=None), _boxes("ToRecipients", TO) + _from_element(OWNER)
    )

    assert _code(message) == "NoError"
    ((_, wire),) = _outbound(factory)
    assert message_from_bytes(wire)["From"] is not None
    assert OWNER in str(message_from_bytes(wire)["From"])


async def test_a_denied_from_element_does_not_matter_to_a_draft_that_is_only_saved(
    ews: Fixture,
) -> None:
    """SaveOnly is not a submit (its From is validated when SendItem later relays it)."""
    factory, client = ews

    message = await _create(
        client,
        "SaveOnly",
        _mime(),
        _boxes("ToRecipients", TO) + _from_element("mallory@example.com"),
    )

    assert _code(message) == "NoError"
    assert _outbound(factory) == []
