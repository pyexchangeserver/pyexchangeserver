"""EWS message-suite (MS-OXWSMSG) interop mirror.

Mirrors the MS-OXWSMSG cases enabled in ``interop-ews.yml`` (the ``MSG_TESTS``
gate): S01_TC05 (Get/Delete of a deleted-or-corrupted id → Error), S03_TC01
(CopyMessage own-mailbox), S03_TC02 (Copy of a deleted id → Error), S04_TC02
(Move of a deleted id → Error), and S01_TC01 (the full MessageType round-trip —
BccRecipients/ReplyTo/References + the receipt/response flags survive
CreateItem→GetItem, and recipient boxes carry t:MailboxType). Each drives the
real SOAP handlers over the in-process EwsClient, creating the message via
CreateItem(SaveOnly) into Drafts. The suite's SendItem, cross-mailbox FindItem
and managed-SUT-control cases stay out.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.compose import MSG_REFERENCES, compose_from_store
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import _conversation_id_value
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.oxwsitemid import decode_conversation_id, encode_conversation_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

#: The MSG deployment override's To recipient (need not be a provisioned user —
#: the message is composed To=Recipient1 but delivered to the sender's Drafts).
_RECIPIENT = "msoxwsmsg_user02@pyexchange.test"
_SUBJECT = "TestMessage"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "msoxwsmsg_user01@pyexchange.test", "pw", display_name="Sender One")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="msoxwsmsg_user01@pyexchange.test", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _created_item_id(message: Element) -> str:
    """The opaque ItemId Id of a Create/Copy response's single t:* item."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    assert opaque
    return opaque


async def _create_message(client: EwsClient) -> str:
    """CreateItem(SaveOnly) a message into Drafts; return its ItemId Id."""
    (created,) = await client.create_item(
        "SaveOnly", subject=_SUBJECT, to=[_RECIPIENT], saved_folder="drafts"
    )
    assert created.get("ResponseClass") == "Success"
    assert _response_code(created) == "NoError"
    return _created_item_id(created)


# --------------------------------------------------------------------------- #
# S01_TC05 — Get/Delete of a deleted or corrupted id returns Error
# --------------------------------------------------------------------------- #


async def test_msg_s01_tc05_get_and_delete_unsuccessful(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    item_id = await _create_message(c)

    # DeleteItem the created message (HardDelete, the DeleteType default the
    # proxy sends when the case leaves it unset) succeeds.
    (deleted,) = await c.delete_item(item_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"
    assert _response_code(deleted) == "NoError"

    # GetItem the deleted id → Error + a defined ResponseCode.
    (gone,) = await c.get_item(item_id, shape="IdOnly")
    assert gone.get("ResponseClass") == "Error"
    assert _response_code(gone) == "ErrorItemNotFound"

    # DeleteItem a corrupted id (Id + "invalid") → Error: a malformed Id is answered, not faulted,
    # and as what it is -- ErrorInvalidIdMalformed (this said ErrorItemNotFound, which Exchange
    # keeps for a well-formed id of something that is gone).
    (bad,) = await c.delete_item(item_id + "invalid", delete_type="HardDelete")
    assert bad.get("ResponseClass") == "Error"
    assert _response_code(bad) == "ErrorInvalidIdMalformed"


# --------------------------------------------------------------------------- #
# S03_TC01 — CopyMessage (own mailbox): fresh ItemId, source retained
# --------------------------------------------------------------------------- #


async def test_msg_s03_tc01_copy_message(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    source_id = await _create_message(c)

    (copied,) = await c.copy_item(source_id, to_folder="inbox")
    assert copied.get("ResponseClass") == "Success"
    assert _response_code(copied) == "NoError"
    copy_id = _created_item_id(copied)
    assert copy_id != source_id  # a copy is a new item with its own ItemId

    # DeleteItem[source, copy] — the case's VerifyMultipleResponse asserts
    # exactly two response messages, both Success.
    results = await c.delete_item(source_id, copy_id, delete_type="HardDelete")
    assert len(results) == 2
    for result in results:
        assert result.get("ResponseClass") == "Success"
        assert _response_code(result) == "NoError"


# --------------------------------------------------------------------------- #
# S03_TC02 — Copy of a deleted id returns Error
# --------------------------------------------------------------------------- #


async def test_msg_s03_tc02_copy_message_unsuccessful(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    source_id = await _create_message(c)

    (deleted,) = await c.delete_item(source_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"

    (failed,) = await c.copy_item(source_id, to_folder="inbox")
    assert failed.get("ResponseClass") == "Error"
    assert _response_code(failed) == "ErrorItemNotFound"


# --------------------------------------------------------------------------- #
# S04_TC02 — Move of a deleted id returns Error
# --------------------------------------------------------------------------- #


async def test_msg_s04_tc02_move_message_unsuccessful(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    source_id = await _create_message(c)

    (deleted,) = await c.delete_item(source_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"

    (failed,) = await c.move_item(source_id, to_folder="junkemail")
    assert failed.get("ResponseClass") == "Error"
    assert _response_code(failed) == "ErrorItemNotFound"


# --------------------------------------------------------------------------- #
# S01_TC01 — the full MessageType round-trip (case-widening, Phase 5 step 3):
# BccRecipients / ReplyTo / References + the receipt/response flags survive
# CreateItem -> GetItem(AllProperties). ToRecipients/CcRecipients ride the MIME.
# --------------------------------------------------------------------------- #

_CC = "msoxwsmsg_cc@pyexchange.test"
_BCC = "msoxwsmsg_room@pyexchange.test"
_REPLY_TO = "msoxwsmsg_reply@pyexchange.test"
_REFERENCES = "<orig-123@pyexchange.test>"


async def _create_full_message(c: EwsClient) -> str:
    """CreateItem(SaveOnly) a t:Message carrying every MSG_S01_TC01 element."""
    mailbox = "<t:Mailbox><t:EmailAddress>{0}</t:EmailAddress></t:Mailbox>"
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message>"
        f"<t:Subject>{_SUBJECT}</t:Subject>"
        f"<t:ToRecipients>{mailbox.format(_RECIPIENT)}</t:ToRecipients>"
        f"<t:CcRecipients>{mailbox.format(_CC)}</t:CcRecipients>"
        f"<t:BccRecipients>{mailbox.format(_BCC)}</t:BccRecipients>"
        "<t:IsReadReceiptRequested>true</t:IsReadReceiptRequested>"
        "<t:IsDeliveryReceiptRequested>true</t:IsDeliveryReceiptRequested>"
        "<t:IsResponseRequested>true</t:IsResponseRequested>"
        "<t:IsRead>true</t:IsRead>"
        f"<t:References>{escape(_REFERENCES)}</t:References>"
        f"<t:ReplyTo>{mailbox.format(_REPLY_TO)}</t:ReplyTo>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    (created,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert created.get("ResponseClass") == "Success"
    return _created_item_id(created)


def _addresses(message: Element, tag: str) -> list[str]:
    node = message.find(_t(tag))
    return [
        (box.findtext(_t("EmailAddress")) or "")
        for box in (node if node is not None else ())
        if box.tag == _t("Mailbox")
    ]


async def test_msg_s01_tc01_all_message_elements_round_trip(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    item_id = await _create_full_message(c)

    (got,) = await c.get_item(item_id, shape="AllProperties")
    assert got.get("ResponseClass") == "Success"
    items = got.find(_m("Items"))
    assert items is not None
    message = items.find(_t("Message"))
    assert message is not None

    # Recipient lists (To/Cc ride the composed MIME; Bcc/ReplyTo are enriched).
    assert _addresses(message, "ToRecipients") == [_RECIPIENT]
    to_box = message.find(f"{_t('ToRecipients')}/{_t('Mailbox')}")
    assert to_box is not None and to_box.findtext(_t("MailboxType")) == "Mailbox"  # R2912
    assert _addresses(message, "CcRecipients") == [_CC]
    assert _addresses(message, "BccRecipients") == [_BCC]
    assert _addresses(message, "ReplyTo") == [_REPLY_TO]
    # The receipt/response flags and References round-trip via stored properties.
    assert message.findtext(_t("IsReadReceiptRequested")) == "true"
    assert message.findtext(_t("IsDeliveryReceiptRequested")) == "true"
    assert message.findtext(_t("IsResponseRequested")) == "true"
    assert message.findtext(_t("References")) == _REFERENCES
    assert message.findtext(_t("IsRead")) == "true"  # R61 — honored on create


# --------------------------------------------------------------------------- #
# Structured-reply References/In-Reply-To stamping in the composed
# MIME (_compose_mime) and the from-store recompose (compose_from_store), always
# tokenized so a folded/injection-shaped t:References never becomes an
# EmailMessage CR/LF 500 and never smuggles a header.
# --------------------------------------------------------------------------- #

_MB = "<t:Mailbox><t:EmailAddress>{0}</t:EmailAddress></t:Mailbox>"


async def _send_and_save_copy(c: EwsClient, references: str | None) -> Element:
    refs_xml = ""
    if references is not None:
        refs_xml = f"<t:References>{escape(references)}</t:References>"
    body = (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId>'
        "<m:Items><t:Message>"
        f"<t:Subject>{_SUBJECT}</t:Subject>"
        f"<t:ToRecipients>{_MB.format(_RECIPIENT)}</t:ToRecipients>"
        '<t:Body BodyType="Text">hi</t:Body>'
        f"{refs_xml}"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    (created,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    return created


def _sent_copy(factory: sessionmaker[Session]) -> tuple[bytes, str | None]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        sent = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert sent is not None
        item = session.scalar(select(Item).where(Item.folder_id == sent.id))
        assert item is not None and item.mime_blob is not None
        return item.mime_blob, item.conversation_id


async def test_sent_copy_carries_reference_headers(ews: Fixture) -> None:
    factory, client = ews
    created = await _send_and_save_copy(_make_client(client), _REFERENCES)
    assert created.get("ResponseClass") == "Success"
    mime_blob, _conv = _sent_copy(factory)
    parsed = parse_message(mime_blob)
    assert parsed.references is not None and _REFERENCES in parsed.references
    assert parsed.in_reply_to == _REFERENCES


async def test_sent_copy_inherits_conversation(ews: Fixture) -> None:
    factory, client = ews
    # Deliver the original into the sender's mailbox, then reply to it.
    original_raw = (
        b"From: msoxwsmsg_user01@pyexchange.test\r\n"
        b"To: msoxwsmsg_user01@pyexchange.test\r\n"
        b"Subject: orig\r\n"
        b"Message-ID: " + _REFERENCES.encode() + b"\r\n\r\nbody\r\n"
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        original = deliver(session, mailbox, original_raw)
        original_conv = original.conversation_id
    assert original_conv is not None
    created = await _send_and_save_copy(_make_client(client), _REFERENCES)
    assert created.get("ResponseClass") == "Success"
    _mime, sent_conv = _sent_copy(factory)
    assert sent_conv == original_conv  # threaded via the composed References


async def test_folded_references_composes_clean(ews: Fixture) -> None:
    factory, client = ews
    folded = "<a@pyexchange.test>\n <b@pyexchange.test>"  # the folded-header shape
    created = await _send_and_save_copy(_make_client(client), folded)
    assert created.get("ResponseClass") == "Success"  # no CR/LF 500
    mime_blob, _conv = _sent_copy(factory)
    parsed = parse_message(mime_blob)
    assert parsed.references is not None
    assert "<a@pyexchange.test>" in parsed.references
    assert "<b@pyexchange.test>" in parsed.references
    assert parsed.in_reply_to == "<b@pyexchange.test>"


async def test_crlf_injection_references_not_smuggled(ews: Fixture) -> None:
    factory, client = ews
    injection = "<a@pyexchange.test>\nBcc: evil@example.test\n<b@pyexchange.test>"
    created = await _send_and_save_copy(_make_client(client), injection)
    assert created.get("ResponseClass") == "Success"  # clean response, not a 500
    mime_blob, _conv = _sent_copy(factory)
    assert b"evil@example.test" not in mime_blob  # no smuggled header
    parsed = parse_message(mime_blob)
    assert parsed.references == "<a@pyexchange.test> <b@pyexchange.test>"


async def test_no_references_composes_without_headers(ews: Fixture) -> None:
    factory, client = ews
    created = await _send_and_save_copy(_make_client(client), None)
    assert created.get("ResponseClass") == "Success"
    mime_blob, _conv = _sent_copy(factory)
    # Byte-shape unchanged: the References-handling code adds nothing when absent.
    assert b"References:" not in mime_blob
    assert b"In-Reply-To:" not in mime_blob


# --------------------------------------------------------------------------- #
# The Message serializer rider: t:ConversationId (always),
# t:ConversationIndex + t:InternetMessageId (when stored), at their XSD positions.
# --------------------------------------------------------------------------- #


def _ln(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


#: The ItemType/MessageType order the emitted elements must respect.
_MSG_ORDER = [
    "HasAttachments",
    "ExtendedProperty",
    "ConversationId",
    "Flag",
    "Sender",
    "ToRecipients",
    "CcRecipients",
    "BccRecipients",
    "IsReadReceiptRequested",
    "IsDeliveryReceiptRequested",
    "ConversationIndex",
    "From",
    "InternetMessageId",
    "IsRead",
    "IsResponseRequested",
    "References",
    "ReplyTo",
]


def _assert_message_order(message: Element) -> None:
    ranked = [_MSG_ORDER.index(_ln(c.tag)) for c in message if _ln(c.tag) in _MSG_ORDER]
    assert ranked == sorted(ranked), [_ln(c.tag) for c in message]


def _reply_raw(msg_id: str, *, in_reply_to: str | None = None) -> bytes:
    lines = [
        "From: someone@remote.example",
        "To: msoxwsmsg_user01@pyexchange.test",
        "Subject: threaded",
        f"Message-ID: {msg_id}",
    ]
    if in_reply_to is not None:
        lines.append(f"In-Reply-To: {in_reply_to}")
    return ("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode("utf-8")


async def test_getitem_conversation_index_stored(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _reply_raw("<parent@x>"))
        reply = deliver(session, mailbox, _reply_raw("<reply@x>", in_reply_to="<parent@x>"))
        item_id = encode_item_id(mailbox.id, reply.mid)
        conv_id = reply.conversation_id
        assert reply.conversation_index is not None
        index_b64 = base64.b64encode(reply.conversation_index).decode("ascii")
        eas_id = _conversation_id_value(reply)

    (got,) = await _make_client(client).get_item(item_id, shape="AllProperties")
    assert got.get("ResponseClass") == "Success"
    items = got.find(_m("Items"))
    assert items is not None
    message = items.find(_t("Message"))
    assert message is not None

    conv_el = message.find(_t("ConversationId"))
    assert conv_el is not None
    # @Id is an MS-OXWSITEMID storage-type-4 blob (a raw hex string fails the
    # suite's storage-type validation); it recovers to the same guid the EAS value
    # carries — cross-protocol parity is same-guid, not same-string.
    recovered = decode_conversation_id(conv_el.get("Id") or "")
    assert recovered is not None and recovered.hex().upper() == conv_id == eas_id
    assert message.findtext(_t("ConversationIndex")) == index_b64  # base64 of stored bytes
    assert message.findtext(_t("InternetMessageId")) == "<reply@x>"
    _assert_message_order(message)


async def test_legacy_null_columns_conversation_id_only(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        # A pre-B10 row: internet_message_id set, conversation columns NULL.
        item = create_item(
            session,
            folder=inbox,
            subject="legacy",
            internet_message_id="<legacy@x>",
        )
        assert item.conversation_id is None and item.conversation_index is None
        item_id = encode_item_id(mailbox.id, item.mid)
        eas_id = _conversation_id_value(item)

    (got,) = await _make_client(client).get_item(item_id, shape="AllProperties")
    message = got.find(f"{_m('Items')}/{_t('Message')}")
    assert message is not None
    conv_el = message.find(_t("ConversationId"))
    assert conv_el is not None
    recovered = decode_conversation_id(conv_el.get("Id") or "")
    assert recovered is not None and recovered.hex().upper() == eas_id  # derived, EWS/EAS equal
    assert message.find(_t("ConversationIndex")) is None  # not stored -> not emitted


def test_conversation_id_encoding_roundtrip_and_storage_type() -> None:
    guid = bytes.fromhex("0123456789ABCDEF0123456789ABCDEF")
    encoded = encode_conversation_id(1, guid)
    assert encode_conversation_id(1, guid) == encoded  # stable per (mailbox, guid)
    assert decode_conversation_id(encoded) == guid  # recoverable
    assert base64.b64decode(encoded)[1] == 4  # ConversationIdMailboxGuidBased — the fix
    assert decode_conversation_id(guid.hex().upper()) is None  # a raw hex @Id is invalid


def test_compose_from_store_tokenizes_folded_references(factory: sessionmaker[Session]) -> None:
    # SendItem-recompose path: a stored draft with no mime_blob but a FOLDED
    # MSG_REFERENCES property must recompose without the raw-assignment CR/LF 500.
    with session_scope(factory) as session:
        create_user(session, "msoxwsmsg_user01@pyexchange.test", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(
            session,
            folder=drafts,
            subject="reply",
            body="hi",
            properties=[
                ItemProperty(
                    prop_key=MSG_REFERENCES,
                    prop_type=0x1F,
                    value_text="<a@pyexchange.test>\n <b@pyexchange.test>",
                )
            ],
        )
        composed = compose_from_store(mailbox, item)  # must not raise
    parsed = parse_message(composed)
    assert parsed.references == "<a@pyexchange.test> <b@pyexchange.test>"
    assert parsed.in_reply_to == "<b@pyexchange.test>"
