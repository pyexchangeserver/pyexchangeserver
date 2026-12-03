"""End-to-end EWS item CRUD tests: GetItem, CreateItem, UpdateItem, DeleteItem, MoveItem.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server:
real SOAP envelopes, Basic auth, body-name dispatch, and the item handlers over
the store mutation service. Items are seeded through the real delivery path.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import decode_change_key
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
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


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _single_item(message: Element) -> Element:
    """The single ``t:*`` item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id_attrs(item: Element) -> tuple[str, str]:
    """The ``(Id, ChangeKey)`` of an item element's ``t:ItemId``."""
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    change_key = item_id.get("ChangeKey")
    assert opaque and change_key
    return opaque, change_key


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _message(subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    """Deliver ``raw`` into the inbox; return the item's opaque ItemId Id."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _db_item(session: Session, item_id: str) -> Item:
    """The store row behind an opaque ItemId Id."""
    decoded = decode_item_id(item_id)
    assert decoded is not None
    item = session.scalar(select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1]))
    assert item is not None
    return item


def _item_folder_role(factory: sessionmaker[Session], item_id: str) -> str | None:
    """The special role of the folder currently holding the item."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        folder = session.scalar(select(Folder).where(Folder.id == item.folder_id))
        assert folder is not None
        return folder.special_role


def _folder_item_count(factory: sessionmaker[Session], role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        count = session.scalar(
            select(func.count()).select_from(Item).where(Item.folder_id == folder.id)
        )
        return count or 0


# --------------------------------------------------------------------------- #
# GetItem
# --------------------------------------------------------------------------- #


async def test_get_item_default_shape_returns_message_fields(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Hello", "plain body"))

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item = _single_item(message)
    assert item.tag == _t("Message")  # IPM.Note -> t:Message
    assert _item_id_attrs(item)[0] == item_id
    assert _text(item, _t("Subject")) == "Hello"
    body = item.find(_t("Body"))
    assert body is not None and body.get("BodyType") == "Text"
    assert (body.text or "").strip() == "plain body"
    sender = item.find(_t("From"))
    assert sender is not None
    mailbox = sender.find(_t("Mailbox"))
    assert mailbox is not None
    assert _text(mailbox, _t("Name")) == "Bob Sender"
    assert _text(mailbox, _t("EmailAddress")) == "bob@example.net"
    assert _text(item, _t("IsRead")) == "false"


async def test_get_item_include_mime_round_trips_blob(ews: Fixture) -> None:
    factory, client = ews
    raw = _message("Wire copy", "the raw bytes")
    item_id = _deliver(factory, raw)

    (message,) = await _make_client(client).get_item(item_id, shape="IdOnly", include_mime=True)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    mime = item.find(_t("MimeContent"))
    assert mime is not None and mime.text is not None
    assert mime.get("CharacterSet") == "UTF-8"
    with session_scope(factory) as session:
        blob = _db_item(session, item_id).mime_blob
    assert blob is not None
    assert base64.b64decode(mime.text) == blob


async def test_get_item_bad_and_foreign_ids_are_item_not_found(ews: Fixture) -> None:
    """Garbage and foreign-mailbox ids fail per item; a good id still succeeds. A foreign id is a
    well-formed id of something not ours: ErrorItemNotFound (nothing leaks about the other
    mailbox). Garbage is not an id at all: ErrorInvalidIdMalformed (this asserted
    ErrorItemNotFound for both)."""
    factory, client = ews
    item_id = _deliver(factory, _message("Survivor", "kept"))
    decoded = decode_item_id(item_id)
    assert decoded is not None
    foreign_id = encode_item_id(decoded[0] + 1, decoded[1])

    good, garbage, foreign = await _make_client(client).get_item(
        item_id, "!!!not-an-id!!!", foreign_id
    )
    assert good.get("ResponseClass") == "Success"
    for failed, code in ((garbage, "ErrorInvalidIdMalformed"), (foreign, "ErrorItemNotFound")):
        assert failed.get("ResponseClass") == "Error"
        assert _response_code(failed) == code
        items = failed.find(_m("Items"))
        assert items is not None and list(items) == []


# --------------------------------------------------------------------------- #
# UpdateItem
# --------------------------------------------------------------------------- #


async def test_update_item_is_read_flips_flag_and_change_key(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Unread", "flag me"))
    ews_client = _make_client(client)

    (before,) = await ews_client.get_item(item_id)
    assert _text(_single_item(before), _t("IsRead")) == "false"
    old_key = _item_id_attrs(_single_item(before))[1]

    (updated,) = await ews_client.update_item(item_id, {"message:IsRead": "true"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"
    returned_id, new_key = _item_id_attrs(_single_item(updated))
    assert returned_id == item_id  # the Id is move/update-stable
    old_cn, new_cn = decode_change_key(old_key), decode_change_key(new_key)
    assert old_cn is not None and new_cn is not None and new_cn > old_cn

    (after,) = await ews_client.get_item(item_id)
    assert _text(_single_item(after), _t("IsRead")) == "true"
    with session_scope(factory) as session:
        assert _db_item(session, item_id).is_read is True


async def test_update_item_unmapped_field_uri_is_invalid_property_set(ews: Fixture) -> None:
    """A read-only FieldURI fails the ItemChange, not the request. (A valid writable
    property with no stored form, like item:Sensitivity on a message, is skipped instead --
    see test_ews_update_policy.)"""
    factory, client = ews
    item_id = _deliver(factory, _message("Untouched", "left alone"))
    ews_client = _make_client(client)

    # call() raises EwsClientError on a non-200, so a parsed response is not a 500.
    (message,) = await ews_client.update_item(item_id, {"item:Size": "1"})
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidPropertySet"

    # Nothing was applied: the item is unchanged.
    (fetched,) = await ews_client.get_item(item_id)
    assert _text(_single_item(fetched), _t("Subject")) == "Untouched"
    with session_scope(factory) as session:
        assert _db_item(session, item_id).is_read is False


# --------------------------------------------------------------------------- #
# DeleteItem / MoveItem
# --------------------------------------------------------------------------- #


async def test_delete_item_moves_to_deleted_items(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Doomed", "goes to the bin"))
    assert _item_folder_role(factory, item_id) == SpecialFolder.INBOX.value

    (message,) = await _make_client(client).delete_item(item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    # The move to Deleted Items gives the item a NEW ItemId (Exchange does; [MS-OXWSCORE]
    # S01_TC20 expects the old id gone): the old id names nothing, the item is in Deleted Items.
    with session_scope(factory) as session:
        decoded = decode_item_id(item_id)
        assert decoded is not None
        assert (
            session.scalar(
                select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
            )
            is None
        )
        moved = session.scalar(select(Item).where(Item.subject == "Doomed"))
        assert moved is not None and moved.mid != decoded[1]
        assert moved.folder.special_role == SpecialFolder.DELETED.value
    assert _folder_item_count(factory, SpecialFolder.INBOX) == 0
    assert _folder_item_count(factory, SpecialFolder.DELETED) == 1


async def test_move_item_to_distinguished_folder(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Spammy", "junk it"))
    ews_client = _make_client(client)
    (before,) = await ews_client.get_item(item_id, shape="IdOnly")
    old_key = _item_id_attrs(_single_item(before))[1]

    (message,) = await ews_client.move_item(item_id, to_folder="junkemail")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    returned_id, new_key = _item_id_attrs(_single_item(message))
    # MoveItem returns a fresh ItemId (a new mid): the moved item lives in the
    # destination, and the source id is invalidated ([MS-OXWSCORE] S0x_TC03).
    assert returned_id != item_id
    assert new_key != old_key
    assert _item_folder_role(factory, returned_id) == SpecialFolder.JUNK.value
    assert _folder_item_count(factory, SpecialFolder.INBOX) == 0

    # The old id now 404s; the new id resolves.
    (gone,) = await ews_client.get_item(item_id, shape="IdOnly")
    assert gone.get("ResponseClass") == "Error"
    assert _response_code(gone) == "ErrorItemNotFound"
    (found,) = await ews_client.get_item(returned_id, shape="IdOnly")
    assert found.get("ResponseClass") == "Success"


# --------------------------------------------------------------------------- #
# CreateItem
# --------------------------------------------------------------------------- #


async def test_create_item_save_only_mime_into_drafts(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "Bob Sender <bob@example.net>"
    draft["Subject"] = "Drafted"
    draft.set_content("work in progress")
    raw = draft.as_bytes()

    (message,) = await ews_client.create_item("SaveOnly", mime=raw)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item = _single_item(message)
    assert item.tag == _t("Message")
    saved_id = _item_id_attrs(item)[0]
    assert _item_folder_role(factory, saved_id) == SpecialFolder.DRAFTS.value

    # The returned ItemId resolves through GetItem to the saved message.
    (fetched,) = await ews_client.get_item(saved_id, include_mime=True)
    assert fetched.get("ResponseClass") == "Success"
    fetched_item = _single_item(fetched)
    assert _text(fetched_item, _t("Subject")) == "Drafted"
    mime = fetched_item.find(_t("MimeContent"))
    assert mime is not None and mime.text is not None
    assert base64.b64decode(mime.text) == raw
