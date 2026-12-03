"""End-to-end EWS tests for EmptyFolder and meeting-message serialization.

EmptyFolder ([MS-OXWSFOLD] §3.1.4.5) runs over the Layer-2 synthetic EwsClient
against an in-process aiohttp server, with items seeded through the real
delivery path (the test_ews_sync.py shape) — a GetFolder TotalCount plus a
SyncFolderItems delta prove the bulk delete went through the store service and
reached the shared change-tracking engine, not just the rows. The
meeting-message tests deliver a real inbound iMIP REQUEST (the same helper the
EAS MeetingResponse and EWS meeting suites use) and assert GetItem/FindItem
serve it as a typed t:MeetingRequest while a plain mail stays a t:Message.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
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


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _find(parent: Element, tag: str) -> Element:
    node = parent.find(tag)
    assert node is not None, f"missing <{tag}>"
    return node


def _folder_element(message: Element) -> Element:
    """The single ``t:*Folder`` child of a successful response message."""
    folders = message.find(_m("Folders"))
    assert folders is not None, "missing <m:Folders>"
    folder = next(iter(folders), None)
    assert folder is not None, "<m:Folders> is empty"
    return folder


def _folder_id(message: Element) -> str:
    """The opaque ``Id`` of the folder carried by a response message."""
    folder_id = _find(_folder_element(message), _t("FolderId"))
    opaque = folder_id.get("Id")
    assert opaque
    return opaque


def _single_item(message: Element) -> Element:
    """The single ``t:*`` item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _sync_state(message: Element) -> str:
    state = message.find(_m("SyncState"))
    assert state is not None and state.text, "missing <m:SyncState>"
    return state.text


def _changes(message: Element) -> list[Element]:
    changes = message.find(_m("Changes"))
    assert changes is not None, "missing <m:Changes>"
    return list(changes)


async def _create_folder(ews_client: EwsClient, parent: str, display_name: str) -> str:
    """Create ``display_name`` under ``parent``; return the opaque FolderId Id."""
    (message,) = await ews_client.create_folder(parent, display_name)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    return _folder_id(message)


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


def _invite_mime(uid: str = "ext-uid-1") -> bytes:
    """An external organizer's iMIP REQUEST addressed to alice (the EAS test shape)."""
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
    )
    return build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Design review", vcalendar=vcalendar
    )


# --------------------------------------------------------------------------- #
# EmptyFolder
# --------------------------------------------------------------------------- #


async def test_empty_folder_hard_delete_removes_items_and_tombstones(ews: Fixture) -> None:
    """HardDelete empties the folder; the deletes surface in the next item sync."""
    factory, client = ews
    ews_client = _make_client(client)
    _deliver(factory, _message("first", "one"))
    _deliver(factory, _message("second", "two"))
    (primed,) = await ews_client.sync_folder_items("inbox")
    state = _sync_state(primed)
    assert len(_changes(primed)) == 2  # both delivered items are visible

    (message,) = await ews_client.empty_folder("inbox", delete_type="HardDelete")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"

    # The folder reports empty...
    (fetched,) = await ews_client.get_folder("inbox")
    assert fetched.get("ResponseClass") == "Success"
    assert _text(_folder_element(fetched), _t("TotalCount")) == "0"

    # ...and a synced client sees one t:Delete per removed item.
    (synced,) = await ews_client.sync_folder_items("inbox", state)
    assert synced.get("ResponseClass") == "Success"
    changes = _changes(synced)
    assert len(changes) == 2
    assert all(change.tag == _t("Delete") for change in changes)


async def test_empty_folder_delete_subfolders_removes_child_folders(ews: Fixture) -> None:
    """DeleteSubFolders="true" removes child folders; without it they survive."""
    _factory, client = ews
    ews_client = _make_client(client)
    parent_id = await _create_folder(ews_client, "msgfolderroot", "Parent")
    child_id = await _create_folder(ews_client, parent_id, "Child")

    # Without DeleteSubFolders the child folder is kept.
    (kept,) = await ews_client.empty_folder(parent_id, delete_type="HardDelete")
    assert kept.get("ResponseClass") == "Success"
    (still_there,) = await ews_client.get_folder(child_id)
    assert still_there.get("ResponseClass") == "Success"

    (message,) = await ews_client.empty_folder(
        parent_id, delete_type="HardDelete", delete_subfolders=True
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"

    (missing,) = await ews_client.get_folder(child_id)
    assert missing.get("ResponseClass") == "Error"
    assert _response_code(missing) == "ErrorItemNotFound"  # q1-04
    (fetched,) = await ews_client.get_folder(parent_id)
    assert fetched.get("ResponseClass") == "Success"
    assert _text(_folder_element(fetched), _t("ChildFolderCount")) == "0"


# --------------------------------------------------------------------------- #
# Meeting-message serialization (t:MeetingRequest vs plain t:Message)
# --------------------------------------------------------------------------- #


async def test_inbound_invite_serves_as_typed_meeting_request(ews: Fixture) -> None:
    """GetItem serves a delivered iMIP invite as t:MeetingRequest with meeting fields."""
    factory, client = ews
    item_id = _deliver(factory, _invite_mime())

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item = _single_item(message)
    assert item.tag == _t("MeetingRequest")
    assert _text(item, _t("ItemClass")) == "IPM.Schedule.Meeting.Request"
    assert _text(item, _t("Subject")) == "Design review"
    # The MeetingRequestMessageType additions past the Message fields.
    assert _text(item, _t("UID")) == "ext-uid-1"
    assert _text(item, _t("MeetingRequestType")) == "NewMeetingRequest"
    assert _text(item, _t("Start")) == "2026-07-20T16:00:00Z"
    assert _text(item, _t("End")) == "2026-07-20T17:00:00Z"
    assert _text(item, _t("Location")) == "Zoom"
    assert _text(item, _t("CalendarItemType")) == "Single"
    organizer = _find(item, _t("Organizer"))
    assert _text(_find(organizer, _t("Mailbox")), _t("EmailAddress")) == "carol@remote.example"


async def test_redelivered_invite_serves_full_update(ews: Fixture) -> None:
    """GetItem on a re-delivered same-UID invite reports FullUpdate, not NewMeetingRequest.

    The first delivery auto-places the tentative appointment; the second invite's UID
    matches it, so the delivery layer derives MeetingMessageType "2" and the EWS read
    path emits t:MeetingRequestType FullUpdate ([MS-OXWSMTGS] MeetingRequestTypeType).
    """
    factory, client = ews
    _deliver(factory, _invite_mime())  # initial: places the tentative appointment
    item_id = _deliver(factory, _invite_mime())  # same UID -> full update

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    assert item.tag == _t("MeetingRequest")
    assert _text(item, _t("MeetingRequestType")) == "FullUpdate"


async def test_find_item_lists_invite_as_meeting_request(ews: Fixture) -> None:
    """FindItem serves the same typed element as GetItem for a stored invite."""
    factory, client = ews
    _deliver(factory, _invite_mime())

    (message,) = await _make_client(client).find_item("inbox")
    assert message.get("ResponseClass") == "Success"
    root = _find(message, _m("RootFolder"))
    (item,) = list(_find(root, _t("Items")))
    assert item.tag == _t("MeetingRequest")
    assert _text(item, _t("ItemClass")) == "IPM.Schedule.Meeting.Request"
    assert _text(item, _t("Start")) == "2026-07-20T16:00:00Z"


async def test_plain_mail_still_serializes_as_message(ews: Fixture) -> None:
    """A normal delivered mail stays a t:Message with no meeting children."""
    factory, client = ews
    item_id = _deliver(factory, _message("hello", "plain body"))

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    assert item.tag == _t("Message")
    assert _text(item, _t("ItemClass")) == "IPM.Note"
    assert item.find(_t("MeetingRequestType")) is None
    assert item.find(_t("UID")) is None

    (found,) = await _make_client(client).find_item("inbox")
    root = _find(found, _m("RootFolder"))
    (listed,) = list(_find(root, _t("Items")))
    assert listed.tag == _t("Message")
