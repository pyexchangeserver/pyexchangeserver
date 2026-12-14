"""EWS notifications: moves, new mail, streaming, Subscribe and the soft-move handover.

* A real move is ONE MovedEvent. EWS MoveItem, EAS MoveItems and the soft deletes
  all give the moved item a NEW id, so the tombstone and the destination row no longer share a
  ``mid``; the pair is found by the change number both carry.
* NewMailEvent is for mail DELIVERED to a mail folder: a client's own draft, a Sent copy, a
  move, or anything filed in Deleted Items is not new mail; a meeting message is.
* A streaming connection consumes events only once they are written.
* Subscribe honours the request's Watermark and refuses the shapes the schema/spec forbid.
* GetStreamingEvents answers at once and then idles on Exchange's keep-alive cadence.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, fromstring

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as EasElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.operations.notification import decode_watermark, encode_watermark
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.meetings import retire_meeting_request
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    NotificationSubscription,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    current_watermark,
    delete_item,
    derive_events,
    init_schema,
    move_item,
    session_scope,
    update_item,
)
from pyexchangeserver.store.notifications import EventKind, MailboxEvent

NS_M = "http://schemas.microsoft.com/exchange/services/2006/messages"
NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"
NS = {"m": NS_M, "t": NS_T}
ALICE = "alice@example.com"
ALL_EVENTS = [
    "CopiedEvent",
    "CreatedEvent",
    "DeletedEvent",
    "ModifiedEvent",
    "MovedEvent",
    "NewMailEvent",
]

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b10.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest.fixture
def store(tmp_path: Path) -> sessionmaker[Session]:
    """A bare store (no HTTP): the derivation is exercised directly."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b10-store.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return factory


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _mailbox_id(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        return mailbox.id


def _folder(session: Session, mailbox_id: int, role: SpecialFolder) -> Folder:
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.special_role == role.value)
    )
    assert folder is not None
    return folder


def _mime(subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject.replace(' ', '-')}@example.net>"
    msg.set_content("body")
    return msg.as_bytes()


def _deliver(
    factory: sessionmaker[Session], subject: str, *, role: SpecialFolder = SpecialFolder.INBOX
) -> int:
    """Deliver a message into ``role`` and return its mid."""
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        return deliver(session, mailbox, _mime(subject), folder_role=role).mid


def _item(factory: sessionmaker[Session], subject: str) -> Item:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        session.expunge(item)
        return item


def _watermark(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return current_watermark(session, _mailbox_id(factory))


def _events(
    factory: sessionmaker[Session], since: int, *, folders: set[int] | None = None
) -> list[MailboxEvent]:
    with session_scope(factory) as session:
        return derive_events(session, _mailbox_id(factory), since, folder_fids=folders).events


def _kinds(events: list[MailboxEvent]) -> list[tuple[EventKind, bool]]:
    """``(kind, is_new_mail)`` per event: enough to say what a window reported."""
    return [(event.kind, event.is_new_mail) for event in events]


def _make_folder(factory: sessionmaker[Session], name: str) -> int:
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        inbox = _folder(session, mailbox_id, SpecialFolder.INBOX)
        return create_folder(
            session, mailbox_id=mailbox_id, parent_fid=inbox.fid, display_name=name
        ).fid


def _move(factory: sessionmaker[Session], subject: str, fid: int, *, new_mid: bool) -> None:
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        dest = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == fid)
        )
        assert item is not None and dest is not None
        move_item(session, item, dest, assign_new_mid=new_mid)


# --------------------------------------------------------------------------- #
# A move is one MovedEvent, even when the move minted a new id
# --------------------------------------------------------------------------- #


def test_k32_a_move_that_mints_a_new_id_is_one_moved_event(
    store: sessionmaker[Session],
) -> None:
    old_mid = _deliver(store, "Traveler")
    archive = _make_folder(store, "Archive")
    since = _watermark(store)

    _move(store, "Traveler", archive, new_mid=True)

    new_mid = _item(store, "Traveler").mid
    assert new_mid != old_mid, "precondition: the move minted a new id"
    (event,) = _events(store, since)
    assert event.kind is EventKind.MOVED
    assert (event.object_id, event.old_object_id) == (new_mid, old_mid)
    assert event.parent_fid == archive
    assert event.is_new_mail is False, "a move is not a delivery"


def test_k32_a_mid_stable_move_is_still_one_moved_event_with_equal_ids(
    store: sessionmaker[Session],
) -> None:
    mid = _deliver(store, "Stayer")
    archive = _make_folder(store, "Archive")
    since = _watermark(store)

    _move(store, "Stayer", archive, new_mid=False)

    (event,) = _events(store, since)
    assert event.kind is EventKind.MOVED
    assert (event.object_id, event.old_object_id) == (mid, mid)


def test_k32_an_edit_after_the_move_is_a_modified_beside_the_moved(
    store: sessionmaker[Session],
) -> None:
    """The move's change number and the later edit's are different events, in cn order."""
    old_mid = _deliver(store, "Edited")
    archive = _make_folder(store, "Archive")
    since = _watermark(store)

    _move(store, "Edited", archive, new_mid=True)
    with session_scope(store) as session:
        item = session.scalar(select(Item).where(Item.subject == "Edited"))
        assert item is not None
        update_item(session, item, is_read=True)

    moved, modified = _events(store, since)
    assert (moved.kind, modified.kind) == (EventKind.MOVED, EventKind.MODIFIED)
    assert moved.old_object_id == old_mid
    assert modified.object_id == moved.object_id
    assert moved.change_number < modified.change_number


def test_k32_a_move_is_seen_from_either_end_of_the_scope(store: sessionmaker[Session]) -> None:
    _deliver(store, "Seen")
    archive = _make_folder(store, "Archive")
    mailbox_id = _mailbox_id(store)
    with session_scope(store) as session:
        inbox = _folder(session, mailbox_id, SpecialFolder.INBOX).fid
        other = create_folder(
            session, mailbox_id=mailbox_id, parent_fid=inbox, display_name="Elsewhere"
        ).fid
    since = _watermark(store)
    _move(store, "Seen", archive, new_mid=True)

    for watched in ({inbox}, {archive}):
        (event,) = _events(store, since, folders=watched)
        assert event.kind is EventKind.MOVED
    assert _events(store, since, folders={other}) == []


def test_k32_hops_inside_one_window_report_the_last_move_and_the_first_source(
    store: sessionmaker[Session],
) -> None:
    """A to B to C with a new id each hop: nothing links the first hop's id to the second's, so the
    first source is a DeletedEvent and the last hop a MovedEvent (documented approximation)."""
    first_mid = _deliver(store, "Hopper")
    b = _make_folder(store, "B")
    c = _make_folder(store, "C")
    since = _watermark(store)
    _move(store, "Hopper", b, new_mid=True)
    middle_mid = _item(store, "Hopper").mid
    _move(store, "Hopper", c, new_mid=True)
    last_mid = _item(store, "Hopper").mid

    deleted, moved = _events(store, since)
    assert (deleted.kind, deleted.object_id) == (EventKind.DELETED, first_mid)
    assert (moved.kind, moved.old_object_id, moved.object_id) == (
        EventKind.MOVED,
        middle_mid,
        last_mid,
    )
    assert moved.parent_fid == c and moved.old_parent_fid == b


def test_k32_a_move_back_with_the_same_id_does_not_delete_a_live_item(
    store: sessionmaker[Session],
) -> None:
    mid = _deliver(store, "Boomerang")
    archive = _make_folder(store, "Archive")
    mailbox_id = _mailbox_id(store)
    with session_scope(store) as session:
        inbox = _folder(session, mailbox_id, SpecialFolder.INBOX).fid
    since = _watermark(store)
    _move(store, "Boomerang", archive, new_mid=False)
    _move(store, "Boomerang", inbox, new_mid=False)

    (event,) = _events(store, since)
    assert event.kind is EventKind.MOVED
    assert (event.object_id, event.old_object_id) == (mid, mid)
    assert event.parent_fid == inbox and event.old_parent_fid == archive


def test_k32_a_plain_delete_stays_a_delete(store: sessionmaker[Session]) -> None:
    mid = _deliver(store, "Doomed")
    since = _watermark(store)
    with session_scope(store) as session:
        item = session.scalar(select(Item).where(Item.subject == "Doomed"))
        assert item is not None
        delete_item(session, item)

    (event,) = _events(store, since)
    assert (event.kind, event.object_id) == (EventKind.DELETED, mid)


# --------------------------------------------------------------------------- #
# NewMailEvent is for delivered mail only
# --------------------------------------------------------------------------- #


def test_k33_delivered_mail_is_new_mail(store: sessionmaker[Session]) -> None:
    since = _watermark(store)
    _deliver(store, "Hello")
    assert _kinds(_events(store, since)) == [(EventKind.CREATED, True)]


@pytest.mark.parametrize(
    "role", [SpecialFolder.DRAFTS, SpecialFolder.SENT, SpecialFolder.OUTBOX, SpecialFolder.DELETED]
)
def test_k33_a_message_a_client_saves_or_files_is_not_new_mail(
    store: sessionmaker[Session], role: SpecialFolder
) -> None:
    since = _watermark(store)
    _deliver(store, "Mine", role=role)
    assert _kinds(_events(store, since)) == [(EventKind.CREATED, False)]


@pytest.mark.parametrize(
    "message_class",
    [
        "IPM.Schedule.Meeting.Request",
        "IPM.Schedule.Meeting.Canceled",
        "IPM.Schedule.Meeting.Resp.Pos",
        "REPORT.IPM.Note.NDR",
        "IPM.Note.SMIME",
    ],
)
def test_k33_meeting_messages_and_reports_are_new_mail(
    store: sessionmaker[Session], message_class: str
) -> None:
    mailbox_id = _mailbox_id(store)
    since = _watermark(store)
    with session_scope(store) as session:
        create_item(
            session, folder=_folder(session, mailbox_id, SpecialFolder.INBOX),
            message_class=message_class, subject="m",
        )  # fmt: skip
    assert _kinds(_events(store, since)) == [(EventKind.CREATED, True)]


@pytest.mark.parametrize(
    "message_class", ["IPM.Appointment", "IPM.Contact", "IPM.Task", "IPM.StickyNote", "IPM.Post"]
)
def test_k33_items_that_are_not_mail_are_not_new_mail(
    store: sessionmaker[Session], message_class: str
) -> None:
    mailbox_id = _mailbox_id(store)
    since = _watermark(store)
    with session_scope(store) as session:
        create_item(
            session, folder=_folder(session, mailbox_id, SpecialFolder.INBOX),
            message_class=message_class, subject="n",
        )  # fmt: skip
    assert _kinds(_events(store, since)) == [(EventKind.CREATED, False)]


def test_k33_a_message_moved_into_the_inbox_is_not_new_mail(
    store: sessionmaker[Session],
) -> None:
    _deliver(store, "Rescued", role=SpecialFolder.JUNK)
    mailbox_id = _mailbox_id(store)
    with session_scope(store) as session:
        inbox = _folder(session, mailbox_id, SpecialFolder.INBOX).fid
    since = _watermark(store)
    _move(store, "Rescued", inbox, new_mid=True)
    assert _kinds(_events(store, since)) == [(EventKind.MOVED, False)]


# --------------------------------------------------------------------------- #
# End to end over EWS: MoveItem and the event XML
# --------------------------------------------------------------------------- #


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw")


async def _subscribe_pull(client: TestClient, events: list[str] | None = None) -> tuple[str, str]:
    names = "".join(f"<t:EventType>{n}</t:EventType>" for n in events or ALL_EVENTS)
    message = await _ews(client).call(
        '<m:Subscribe><m:PullSubscriptionRequest SubscribeToAllFolders="true">'
        f"<t:EventTypes>{names}</t:EventTypes><t:Timeout>10</t:Timeout>"
        "</m:PullSubscriptionRequest></m:Subscribe>"
    )
    sid = message.findtext(f".//{{{NS_M}}}SubscriptionId")
    watermark = message.findtext(f".//{{{NS_M}}}Watermark")
    assert sid and watermark
    return sid, watermark


async def _get_events(client: TestClient, sid: str, watermark: str) -> Element:
    response = await _ews(client).call(
        f"<m:GetEvents><m:SubscriptionId>{sid}</m:SubscriptionId>"
        f"<m:Watermark>{watermark}</m:Watermark></m:GetEvents>"
    )
    notification = response.find(f".//{{{NS_M}}}Notification")
    assert notification is not None
    return notification


def _children(notification: Element) -> list[Element]:
    return [
        child
        for child in notification
        if child.tag.endswith("Event") and not child.tag.endswith("StatusEvent")
    ]


async def test_k32_ews_move_item_reports_one_moved_event_with_both_ids(ews: Fixture) -> None:
    factory, client = ews
    old_mid = _deliver(factory, "Carried")
    mailbox_id = _mailbox_id(factory)
    archive = _make_folder(factory, "Archive")
    sid, watermark = await _subscribe_pull(client)

    (moved_response,) = await _ews(client).move_item(
        encode_item_id(mailbox_id, old_mid), to_folder=encode_folder_id(mailbox_id, archive)
    )
    assert moved_response.get("ResponseClass") == "Success"
    new_mid = _item(factory, "Carried").mid
    assert new_mid != old_mid

    notification = await _get_events(client, sid, watermark)
    (moved,) = _children(notification)
    assert moved.tag == f"{{{NS_T}}}MovedEvent", "no Deleted + Created + NewMail trio"
    item_id = moved.find("t:ItemId", NS)
    old_item_id = moved.find("t:OldItemId", NS)
    assert item_id is not None and item_id.get("Id") == encode_item_id(mailbox_id, new_mid)
    assert old_item_id is not None and old_item_id.get("Id") == encode_item_id(mailbox_id, old_mid)
    assert item_id.get("ChangeKey"), "the new id is a live item and has a ChangeKey"
    assert old_item_id.get("ChangeKey") is None, "the old id names nothing now"
    parent = moved.find("t:ParentFolderId", NS)
    assert parent is not None and parent.get("Id") == encode_folder_id(mailbox_id, archive)
    old_parent = moved.find("t:OldParentFolderId", NS)
    assert old_parent is not None


async def test_k33_ews_a_draft_save_is_created_without_new_mail(ews: Fixture) -> None:
    factory, client = ews
    sid, watermark = await _subscribe_pull(client)
    _deliver(factory, "A draft", role=SpecialFolder.DRAFTS)

    notification = await _get_events(client, sid, watermark)
    assert [child.tag.rsplit("}", 1)[-1] for child in _children(notification)] == ["CreatedEvent"]


async def test_k33_ews_a_delivered_message_is_created_and_new_mail(ews: Fixture) -> None:
    factory, client = ews
    sid, watermark = await _subscribe_pull(client)
    _deliver(factory, "Arrived")

    notification = await _get_events(client, sid, watermark)
    assert [child.tag.rsplit("}", 1)[-1] for child in _children(notification)] == [
        "CreatedEvent",
        "NewMailEvent",
    ]


# --------------------------------------------------------------------------- #
# A soft move gives the item a NEW id, and every consumer copes
# --------------------------------------------------------------------------- #


def _folder_id(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        return encode_folder_id(mailbox_id, _folder(session, mailbox_id, role).fid)


def _item_id(factory: sessionmaker[Session], subject: str) -> str:
    return encode_item_id(_mailbox_id(factory), _item(factory, subject).mid)


def _id_of(parent: Element, path: str) -> str | None:
    """The ``Id`` attribute of the element at ``path`` under ``parent`` (which must exist)."""
    node = parent.find(path, NS)
    assert node is not None, f"no {path} under {parent.tag}"
    return node.get("Id")


def _tags(notification: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in _children(notification)]


async def _sync_ids(client: TestClient, folder: str, state: str | None) -> tuple[str, list[str]]:
    """``(next SyncState, ["Create:<id>", "Delete:<id>", ...])`` of one SyncFolderItems page."""
    (message,) = await _ews(client).sync_folder_items(folder, state, shape="IdOnly")
    assert message.get("ResponseClass") == "Success"
    token = message.findtext(f"{{{NS_M}}}SyncState")
    assert token
    changes: list[str] = []
    for change in message.findall(f"{{{NS_M}}}Changes/*"):
        node = change.find(".//t:ItemId", NS)
        assert node is not None
        changes.append(f"{change.tag.rsplit('}', 1)[-1]}:{node.get('Id')}")
    return token, changes


async def test_k31_delete_item_move_to_deleted_items_mints_a_new_id(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, "Trashed")
    old_id = _item_id(factory, "Trashed")
    inbox, trash = (_folder_id(factory, r) for r in (SpecialFolder.INBOX, SpecialFolder.DELETED))
    inbox_state, _ = await _sync_ids(client, inbox, None)
    trash_state, _ = await _sync_ids(client, trash, None)
    sid, watermark = await _subscribe_pull(client)

    (deleted,) = await _ews(client).delete_item(old_id, delete_type="MoveToDeletedItems")
    assert deleted.get("ResponseClass") == "Success"

    new_id = _item_id(factory, "Trashed")
    assert new_id != old_id
    # [MS-OXWSCORE] S01_TC20: the old id is gone once the item is moved to Deleted Items.
    (gone,) = await _ews(client).get_item(old_id, shape="IdOnly")
    assert gone.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorItemNotFound"
    (found,) = await _ews(client).get_item(new_id, shape="IdOnly")
    assert found.get("ResponseClass") == "Success"

    # The two folders' syncs: the Inbox loses the old id, Deleted Items gains the new one.
    assert (await _sync_ids(client, inbox, inbox_state))[1] == [f"Delete:{old_id}"]
    assert (await _sync_ids(client, trash, trash_state))[1] == [f"Create:{new_id}"]

    # And a subscriber sees one move, with both ids.
    notification = await _get_events(client, sid, watermark)
    (moved,) = _children(notification)
    assert moved.tag == f"{{{NS_T}}}MovedEvent"
    assert _id_of(moved, "t:OldItemId") == old_id
    assert _id_of(moved, "t:ItemId") == new_id
    assert _id_of(moved, "t:ParentFolderId") == trash
    assert _id_of(moved, "t:OldParentFolderId") == inbox


async def test_k31_a_second_delete_from_deleted_items_removes_the_item(ews: Fixture) -> None:
    """Deleting from Deleted Items is permanent: no new id, no Moved, a DeletedEvent."""
    factory, client = ews
    _deliver(factory, "Twice", role=SpecialFolder.DELETED)
    old_id = _item_id(factory, "Twice")
    sid, watermark = await _subscribe_pull(client)

    await _ews(client).delete_item(old_id, delete_type="MoveToDeletedItems")

    notification = await _get_events(client, sid, watermark)
    assert _tags(notification) == ["DeletedEvent"]


async def test_k31_empty_folder_move_to_deleted_items_moves_each_item_under_a_new_id(
    ews: Fixture,
) -> None:
    factory, client = ews
    for subject in ("One", "Two"):
        _deliver(factory, subject)
    old_ids = {_item_id(factory, "One"), _item_id(factory, "Two")}
    sid, watermark = await _subscribe_pull(client)

    (emptied,) = await _ews(client).empty_folder("inbox", delete_type="MoveToDeletedItems")
    assert emptied.get("ResponseClass") == "Success"

    new_ids = {_item_id(factory, "One"), _item_id(factory, "Two")}
    assert not (new_ids & old_ids)
    notification = await _get_events(client, sid, watermark)
    moved = _children(notification)
    assert [m.tag.rsplit("}", 1)[-1] for m in moved] == ["MovedEvent", "MovedEvent"]
    assert {_id_of(m, "t:OldItemId") for m in moved} == old_ids
    assert {_id_of(m, "t:ItemId") for m in moved} == new_ids


async def test_k31_mark_as_junk_reports_the_new_id_and_a_single_moved_event(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, "Spam")
    old_id = _item_id(factory, "Spam")
    sid, watermark = await _subscribe_pull(client)

    (junked,) = await _ews(client).mark_as_junk(old_id, is_junk=True, move=True)
    assert junked.get("ResponseClass") == "Success"

    new_id = _item_id(factory, "Spam")
    assert new_id != old_id
    moved_item = junked.find("m:MovedItemId", NS)
    assert moved_item is not None and moved_item.get("Id") == new_id
    notification = await _get_events(client, sid, watermark)
    assert _tags(notification) == ["MovedEvent"]


async def test_k31_mark_as_junk_of_an_item_already_there_keeps_its_id(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, "Already junk", role=SpecialFolder.JUNK)
    old_id = _item_id(factory, "Already junk")
    sid, watermark = await _subscribe_pull(client)

    (junked,) = await _ews(client).mark_as_junk(old_id, is_junk=True, move=True)

    assert junked.get("ResponseClass") == "Success"
    assert _item_id(factory, "Already junk") == old_id, "nothing moved, so nothing re-minted"
    assert _tags(await _get_events(client, sid, watermark)) == []


async def test_mac_mails_copy_then_delete_is_a_created_and_a_moved(ews: Fixture) -> None:
    """Mail 844 files a message with CopyItem into the destination then DeleteItem on the source.

    The destination gets its copy under a fresh id and the source goes to Deleted Items under
    another; neither id is shared between folders."""
    factory, client = ews
    _deliver(factory, "Filed")
    source_id = _item_id(factory, "Filed")
    archive = encode_folder_id(_mailbox_id(factory), _make_folder(factory, "Archive"))
    sid, watermark = await _subscribe_pull(client)

    (copied,) = await _ews(client).copy_item(source_id, to_folder=archive)
    copy_id = _id_of(copied, ".//t:ItemId")
    await _ews(client).delete_item(source_id, delete_type="MoveToDeletedItems")

    assert copy_id != source_id
    assert copy_id is not None
    (still,) = await _ews(client).get_item(copy_id, shape="IdOnly")
    assert still.get("ResponseClass") == "Success", "the filed copy survives the source's delete"
    (gone,) = await _ews(client).get_item(source_id, shape="IdOnly")
    assert gone.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorItemNotFound"
    notification = await _get_events(client, sid, watermark)
    tags = _tags(notification)
    assert tags.count("MovedEvent") == 1 and tags.count("DeletedEvent") == 0
    (moved,) = [c for c in _children(notification) if c.tag.endswith("MovedEvent")]
    assert _id_of(moved, "t:OldItemId") == source_id
    assert _id_of(moved, "t:ItemId") not in (source_id, copy_id)


@pytest_asyncio.fixture
async def both(
    tmp_path: Path,
) -> AsyncIterator[tuple[sessionmaker[Session], TestClient, EasClient]]:
    """EWS and EAS servers over ONE store: the iPhone and the Mac acting on one mailbox."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b10-both.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    ews_http = TestClient(TestServer(build_ews_app(factory)))
    eas_http = TestClient(TestServer(build_eas_app(factory)))
    await ews_http.start_server()
    await eas_http.start_server()
    try:
        yield factory, ews_http, EasClient(eas_http, username=ALICE, password="pw")
    finally:
        await eas_http.close()
        await ews_http.close()


def _eas_text(element: EasElement, tag: str) -> str:
    found = element.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _eas_commands(collection: EasElement) -> list[tuple[str, str]]:
    commands = collection.find("Commands")
    return [
        (command.tag, _eas_text(command, "ServerId"))
        for command in (commands.children if commands is not None else [])
    ]


async def _eas_delete(client: EasClient, role_fid: int, server_id: str) -> None:
    """The phone's Sync Delete (no DeletesAsMoves element: the default, TRUE, moves it)."""
    key = _eas_text(await client.sync(str(role_fid), "0"), "SyncKey")
    key = _eas_text(await client.sync(str(role_fid), key, body_type=1), "SyncKey")
    commands = EasElement("AirSync", "Commands")
    delete = commands.add(EasElement("AirSync", "Delete"))
    delete.add(EasElement("AirSync", "ServerId", text=server_id))
    await client.sync(str(role_fid), key, commands=commands)


async def test_k31_an_iphone_delete_reaches_the_mac_as_one_move_under_a_new_id(
    both: tuple[sessionmaker[Session], TestClient, EasClient],
) -> None:
    factory, ews_http, phone = both
    _deliver(factory, "Phone trash")
    old_mid = _item(factory, "Phone trash").mid
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        inbox_fid = _folder(session, mailbox_id, SpecialFolder.INBOX).fid
        trash_fid = _folder(session, mailbox_id, SpecialFolder.DELETED).fid
    # The phone has the Deleted Items collection primed, so it will see the new arrival there.
    trash_key = _eas_text(await phone.sync(str(trash_fid), "0"), "SyncKey")
    sid, watermark = await _subscribe_pull(ews_http)

    await _eas_delete(phone, inbox_fid, str(old_mid))

    new_mid = _item(factory, "Phone trash").mid
    assert new_mid != old_mid
    # The phone's own Trash collection gets the message under its new ServerId...
    trash = await phone.sync(str(trash_fid), trash_key)
    assert _eas_commands(trash) == [("Add", str(new_mid))]
    # ... and the Mac is told of one move, not a delete plus a new message.
    notification = await _get_events(ews_http, sid, watermark)
    (moved,) = _children(notification)
    assert moved.tag == f"{{{NS_T}}}MovedEvent"
    assert _id_of(moved, "t:OldItemId") == encode_item_id(mailbox_id, old_mid)
    assert _id_of(moved, "t:ItemId") == encode_item_id(mailbox_id, new_mid)
    # The old id is nowhere: the phone's own re-delete of it finds nothing to act on.
    (gone,) = await _ews(ews_http).get_item(encode_item_id(mailbox_id, old_mid), shape="IdOnly")
    assert gone.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorItemNotFound"


async def test_k31_a_contact_deleted_on_the_phone_moves_under_a_new_id_and_stays_fenced(
    both: tuple[sessionmaker[Session], TestClient, EasClient],
) -> None:
    """The class fence: the moved contact is in Deleted Items but an EAS mail collection never
    lists it -- under its new id exactly as under the old one."""
    factory, ews_http, phone = both
    mailbox_id = _mailbox_id(factory)
    with session_scope(factory) as session:
        contacts = _folder(session, mailbox_id, SpecialFolder.CONTACTS)
        old_mid = create_item(
            session, folder=contacts, message_class="IPM.Contact", subject="Ann", body="Ann"
        ).mid
        contacts_fid = contacts.fid
        trash_fid = _folder(session, mailbox_id, SpecialFolder.DELETED).fid
    trash_key = _eas_text(await phone.sync(str(trash_fid), "0"), "SyncKey")

    await _eas_delete(phone, contacts_fid, str(old_mid))

    with session_scope(factory) as session:
        moved = session.scalar(select(Item).where(Item.subject == "Ann"))
        assert moved is not None
        assert moved.mid != old_mid
        assert moved.folder.special_role == SpecialFolder.DELETED.value
    polled = await phone.sync_poll(str(trash_fid), trash_key)
    assert polled is None or _eas_commands(polled) == [], "the fence hides the moved contact"


def test_k31_an_answered_meeting_request_keeps_its_id_and_is_still_one_moved_event(
    store: sessionmaker[Session],
) -> None:
    """Retiring an answered request is server-initiated housekeeping, not a client move: the
    request keeps its id (an iPhone that retries MeetingResponse with the same RequestId still
    finds it) and, paired by change number, it is still a single MovedEvent."""
    mailbox_id = _mailbox_id(store)
    with session_scope(store) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        request = create_item(
            session,
            folder=_folder(session, mailbox_id, SpecialFolder.INBOX),
            message_class="IPM.Schedule.Meeting.Request",
            subject="Sync",
            is_read=True,
        )
        mid = request.mid
    since = _watermark(store)
    with session_scope(store) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        request = session.scalar(select(Item).where(Item.subject == "Sync"))
        assert mailbox is not None and request is not None
        retire_meeting_request(session, mailbox, request)

    (event,) = _events(store, since)
    assert event.kind is EventKind.MOVED
    assert (event.object_id, event.old_object_id) == (mid, mid)
    assert event.is_new_mail is False


# --------------------------------------------------------------------------- #
# Subscribe honours the request Watermark and refuses invalid shapes
# --------------------------------------------------------------------------- #


def _subscription_rows(factory: sessionmaker[Session]) -> list[NotificationSubscription]:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(NotificationSubscription)))
        session.expunge_all()
        return rows


async def _subscribe_raw(client: TestClient, request_xml: str) -> Element:
    response = await _ews(client).call(f"<m:Subscribe>{request_xml}</m:Subscribe>")
    message = response.find(f".//{{{NS_M}}}SubscribeResponseMessage")
    assert message is not None
    return message


_EVENTS_XML = "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"


def _code(message: Element) -> str:
    code = message.findtext(f"{{{NS_M}}}ResponseCode")
    assert code
    return code


async def test_k43_a_resubscribe_with_the_last_watermark_misses_nothing(ews: Fixture) -> None:
    """The pruner or a restart drops a subscription; the client re-subscribes with the watermark
    of the last events it saw and must get everything since."""
    factory, client = ews
    _, last_seen = await _subscribe_pull(client)
    _deliver(factory, "While away 1")
    _deliver(factory, "While away 2")

    message = await _subscribe_raw(
        client,
        '<m:PullSubscriptionRequest SubscribeToAllFolders="true">'
        f"{_EVENTS_XML}<t:Watermark>{last_seen}</t:Watermark><t:Timeout>10</t:Timeout>"
        "</m:PullSubscriptionRequest>",
    )

    assert message.get("ResponseClass") == "Success"
    assert message.findtext(f"{{{NS_M}}}Watermark") == last_seen, "it starts where it was asked to"
    new_id = message.findtext(f"{{{NS_M}}}SubscriptionId")
    assert new_id
    # The stored watermark is the requested one too: a GetEvents that sends none resumes there.
    stored = [r for r in _subscription_rows(factory) if r.subscription_id == new_id]
    assert stored[0].watermark == decode_watermark(last_seen, _epoch(factory))
    notification = await _get_events(client, new_id, last_seen)
    assert _tags(notification) == ["CreatedEvent", "CreatedEvent"]


async def test_k43_without_a_watermark_a_subscription_starts_now(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, "Before")
    sid, watermark = await _subscribe_pull(client)
    assert _tags(await _get_events(client, sid, watermark)) == []


def _epoch(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, _mailbox_id(factory))
        assert mailbox is not None
        return mailbox.sync_epoch


async def test_k43_a_streaming_subscribe_with_a_watermark_resumes_there_too(ews: Fixture) -> None:
    factory, client = ews
    _, last_seen = await _subscribe_pull(client)
    _deliver(factory, "Missed")
    message = await _subscribe_raw(
        client,
        '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        f"{_EVENTS_XML}<t:Watermark>{last_seen}</t:Watermark>"
        "</m:StreamingSubscriptionRequest>",
    )
    assert message.get("ResponseClass") == "Success"
    (row,) = [r for r in _subscription_rows(factory) if r.kind == "Streaming"]
    assert row.watermark == decode_watermark(last_seen, _epoch(factory))


@pytest.mark.parametrize("kind", ["garbage", "stale-epoch", "ahead", "empty"])
async def test_k43_an_unusable_watermark_is_error_invalid_watermark(
    ews: Fixture, kind: str
) -> None:
    factory, client = ews
    epoch = _epoch(factory)
    token = {
        "garbage": "not-a-watermark",
        "stale-epoch": encode_watermark("some-other-epoch", 1),
        "ahead": encode_watermark(epoch, _watermark(factory) + 1000),
        "empty": "",
    }[kind]
    message = await _subscribe_raw(
        client,
        '<m:PullSubscriptionRequest SubscribeToAllFolders="true">'
        f"{_EVENTS_XML}<t:Watermark>{token}</t:Watermark><t:Timeout>10</t:Timeout>"
        "</m:PullSubscriptionRequest>",
    )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidWatermark"
    assert _subscription_rows(factory) == [], "nothing was subscribed"


@pytest.mark.parametrize(
    ("label", "request_xml", "code"),
    [
        (
            "all folders AND FolderIds",
            '<m:PullSubscriptionRequest SubscribeToAllFolders="true">'
            '<t:FolderIds><t:DistinguishedFolderId Id="inbox"/></t:FolderIds>'
            f"{_EVENTS_XML}<t:Timeout>10</t:Timeout></m:PullSubscriptionRequest>",
            "ErrorInvalidSubscriptionRequest",
        ),
        (
            "neither all folders nor FolderIds",
            f"<m:PullSubscriptionRequest>{_EVENTS_XML}<t:Timeout>10</t:Timeout>"
            "</m:PullSubscriptionRequest>",
            "ErrorInvalidSubscriptionRequest",
        ),
        (
            "SubscribeToAllFolders=false and no FolderIds",
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="false">'
            f"{_EVENTS_XML}</m:StreamingSubscriptionRequest>",
            "ErrorInvalidSubscriptionRequest",
        ),
        (
            "an empty FolderIds element",
            f"<m:StreamingSubscriptionRequest><t:FolderIds/>{_EVENTS_XML}"
            "</m:StreamingSubscriptionRequest>",
            "ErrorInvalidSubscriptionRequest",
        ),
        (
            "an unknown event type",
            '<m:PullSubscriptionRequest SubscribeToAllFolders="true"><t:EventTypes>'
            "<t:EventType>CreatedEvent</t:EventType><t:EventType>BogusEvent</t:EventType>"
            "</t:EventTypes><t:Timeout>10</t:Timeout></m:PullSubscriptionRequest>",
            "ErrorSchemaValidation",
        ),
        (
            "StatusEvent, which is not subscribable",
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true"><t:EventTypes>'
            "<t:EventType>StatusEvent</t:EventType></t:EventTypes></m:StreamingSubscriptionRequest>",
            "ErrorSchemaValidation",
        ),
        (
            "no EventTypes",
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
            "</m:StreamingSubscriptionRequest>",
            "ErrorSchemaValidation",
        ),
        (
            "an empty EventTypes",
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
            "<t:EventTypes/></m:StreamingSubscriptionRequest>",
            "ErrorSchemaValidation",
        ),
    ],
)
async def test_k43_invalid_subscription_shapes_are_refused(
    ews: Fixture, label: str, request_xml: str, code: str
) -> None:
    factory, client = ews
    message = await _subscribe_raw(client, request_xml)
    assert message.get("ResponseClass") == "Error", label
    assert _code(message) == code, label
    assert _subscription_rows(factory) == [], f"{label}: nothing was subscribed"


@pytest.mark.parametrize("flag", ["true", "1"])
async def test_k43_the_valid_shapes_still_subscribe(ews: Fixture, flag: str) -> None:
    factory, client = ews
    everything = await _subscribe_raw(
        client,
        f'<m:StreamingSubscriptionRequest SubscribeToAllFolders="{flag}">'
        f"{_EVENTS_XML}</m:StreamingSubscriptionRequest>",
    )
    named = await _subscribe_raw(
        client,
        '<m:PullSubscriptionRequest><t:FolderIds><t:DistinguishedFolderId Id="inbox"/>'
        f"</t:FolderIds>{_EVENTS_XML}<t:Timeout>10</t:Timeout></m:PullSubscriptionRequest>",
    )
    assert everything.get("ResponseClass") == named.get("ResponseClass") == "Success"
    by_kind = {r.kind: r for r in _subscription_rows(factory)}
    assert by_kind["Streaming"].all_folders is True
    assert by_kind["Pull"].all_folders is False and by_kind["Pull"].folder_fids != "[]"


# --------------------------------------------------------------------------- #
# Streaming events are consumed when written, not when read
# First byte at once, then Exchange's keep-alive cadence
# --------------------------------------------------------------------------- #


def _stream_request(subscription_id: str, minutes: int = 3) -> str:
    return (
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{subscription_id}</t:SubscriptionId></m:SubscriptionIds>"
        f"<m:ConnectionTimeout>{minutes}</m:ConnectionTimeout></m:GetStreamingEvents>"
    )


async def _open_stream(client: TestClient, subscription_id: str, minutes: int = 3):  # noqa: ANN202
    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(_stream_request(subscription_id, minutes)).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200
    return response


def _split(payload: bytes) -> list[Element]:
    marker = '<?xml version="1.0" encoding="utf-8"?>'
    parts = [p for p in payload.decode("utf-8").split(marker) if p.strip()]
    return [fromstring(part) for part in parts]


def _stream_message(doc: Element) -> Element:
    message = doc.find(f".//{{{NS_M}}}GetStreamingEventsResponseMessage")
    assert message is not None
    return message


def _is_keepalive(doc: Element) -> bool:
    """An envelope that carries nothing but ``ConnectionStatus`` OK."""
    message = _stream_message(doc)
    return (
        message.findtext(f"{{{NS_M}}}ConnectionStatus") == "OK"
        and message.find(f"{{{NS_M}}}Notifications") is None
        and doc.find(f".//{{{NS_T}}}StatusEvent") is None
    )


def _streaming_row(factory: sessionmaker[Session]) -> NotificationSubscription:
    (row,) = [r for r in _subscription_rows(factory) if r.kind == "Streaming"]
    return row


async def _subscribe_stream(client: TestClient) -> str:
    message = await _subscribe_raw(
        client,
        '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType>"
        "<t:EventType>NewMailEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest>",
    )
    sid = message.findtext(f"{{{NS_M}}}SubscriptionId")
    assert sid
    return sid


async def test_k86_the_first_envelope_is_written_at_once(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing pending: the answer to the open is an empty ConnectionStatus OK, not one poll
    interval later (5 s here; the old code's first byte came after its poll sleep)."""
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 5.0)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 1.0)  # 1 min -> 1 s
    sid = await _subscribe_stream(client)

    response = await _open_stream(client, sid, minutes=1)
    started = asyncio.get_running_loop().time()
    first = await asyncio.wait_for(response.content.readany(), timeout=4.0)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 3.0
    (doc,) = _split(first)
    assert _is_keepalive(doc)
    rest = await asyncio.wait_for(response.read(), timeout=10)
    assert _stream_message(_split(rest)[-1]).findtext(f"{{{NS_M}}}ConnectionStatus") == "Closed"


async def test_k86_pending_events_are_the_first_envelope(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 5.0)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    sid = await _subscribe_stream(client)
    _deliver(factory, "Waiting")

    response = await _open_stream(client, sid, minutes=1)
    docs = _split(await asyncio.wait_for(response.read(), timeout=10))

    first = _stream_message(docs[0])
    notification = first.find(f"{{{NS_M}}}Notifications/{{{NS_T}}}Notification")
    assert notification is not None
    assert [c.tag.rsplit("}", 1)[-1] for c in notification if c.tag.endswith("Event")] == [
        "CreatedEvent",
        "NewMailEvent",
    ]


async def test_k86_an_idle_stream_sends_keepalives_on_the_keepalive_cadence_only(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, gc_quiet: None
) -> None:
    """Polling every 20 ms must not mean writing every 20 ms, and a keep-alive is never a
    StatusEvent notification (the old per-second chatter)."""
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(notif_ops, "STREAMING_KEEPALIVE_INTERVAL", 0.3)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.2)
    sid = await _subscribe_stream(client)

    docs = _split(await asyncio.wait_for((await _open_stream(client, sid, minutes=5)).read(), 15))

    # A 1 s connection: the opening envelope, keep-alives at ~0.3 s, ~0.6 s, ~0.9 s, then Closed.
    keepalives = docs[:-1]
    assert all(_is_keepalive(doc) for doc in keepalives)
    assert 3 <= len(keepalives) <= 5, f"{len(keepalives)} envelopes on an idle 1 s stream"
    assert _stream_message(docs[-1]).findtext(f"{{{NS_M}}}ConnectionStatus") == "Closed"
    assert all(doc.find(f".//{{{NS_T}}}StatusEvent") is None for doc in docs)


async def test_k34_a_written_chunk_advances_the_stored_watermark(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    sid = await _subscribe_stream(client)
    start = _streaming_row(factory).watermark
    _deliver(factory, "Delivered")

    await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10)

    assert _streaming_row(factory).watermark == _watermark(factory) > start


async def test_k34_a_connection_that_dies_with_events_in_flight_loses_none_of_them(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write of the chunk carrying the event fails (a dropped socket): the stored watermark
    must not have moved, and a reconnect with the same SubscriptionId must be sent the event."""
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    sid = await _subscribe_stream(client)
    start = _streaming_row(factory).watermark
    _deliver(factory, "In flight")

    real_write = web.StreamResponse.write

    async def _drop_on_events(self: web.StreamResponse, data: bytes) -> None:
        if b"CreatedEvent" in data:
            raise ConnectionResetError("Cannot write to closing transport")
        await real_write(self, data)

    with monkeypatch.context() as patch:
        patch.setattr(web.StreamResponse, "write", _drop_on_events)
        await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10)

    assert _streaming_row(factory).watermark == start, "the event was never written: not consumed"

    reconnect = _split(
        await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10)
    )
    delivered = [d for d in reconnect if d.find(f".//{{{NS_T}}}CreatedEvent") is not None]
    assert len(delivered) == 1, "the reconnect is sent the event the dead connection never wrote"
    assert _streaming_row(factory).watermark == _watermark(factory) > start

    # And it is delivered exactly once: a third connection finds nothing pending.
    third = _split(await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10))
    assert all(d.find(f".//{{{NS_T}}}CreatedEvent") is None for d in third)


async def test_a_client_gone_before_the_status_line_is_a_quiet_499(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Seen live: a client closed its stream 13 ms after opening it, so ``prepare()`` wrote the
    headers to a closing transport and the request was a 500 with an ERROR traceback. It is a
    hang-up: ``499`` in the access line, nothing logged as an error, the watermark where it was
    (the pending event waits for the reconnect), and the open-stream bookkeeping undone."""
    factory, subscriber = ews
    sid = await _subscribe_stream(subscriber)
    start = _streaming_row(factory).watermark
    _deliver(factory, "Pending")
    # Served as ``web.run_app`` serves it: a hang-up does not cancel the handler (the default
    # TestServer cancels it, which hides this path as a 499 of its own).
    app = build_ews_app(factory)
    runner = web.AppRunner(app, handler_cancellation=False)
    await runner.setup()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    await web.SockSite(runner, listener).start()
    touched: list[list[str]] = []
    real_touch = notif_ops._touch_streaming

    def _spy(*args: Any) -> None:
        touched.append(list(args[2]))
        real_touch(*args)

    real_prepare = web.StreamResponse.prepare

    async def _prepare_on_a_closing_transport(
        self: web.StreamResponse, request: web.Request
    ) -> Any:
        if type(self) is not web.StreamResponse:  # the 499 that answers it is a web.Response
            return await real_prepare(self, request)
        assert notif_ops.open_streaming_subscription_ids() == {sid}
        assert request.transport is not None
        request.transport.close()
        return await real_prepare(self, request)

    monkeypatch.setattr(notif_ops, "_touch_streaming", _spy)
    monkeypatch.setattr(web.StreamResponse, "prepare", _prepare_on_a_closing_transport)
    caplog.set_level(logging.INFO)

    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    url = f"http://127.0.0.1:{listener.getsockname()[1]}{EWS_PATH}"
    try:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(aiohttp.ClientError):
                await session.post(
                    url,
                    data=build_request_envelope(_stream_request(sid)).encode("utf-8"),
                    headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
                )
        for _ in range(100):  # the handler finishes on its own task after the client is gone
            if app[notif_ops.STREAM_ADMISSION_KEY].open_streams == 0 and any(
                "status=" in r.getMessage() for r in caplog.records
            ):
                break
            await asyncio.sleep(0.02)
    finally:
        await runner.cleanup()
    admission = app[notif_ops.STREAM_ADMISSION_KEY]

    lines = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.access"]
    streaming = [line for line in lines if "GetStreamingEvents" in line]
    assert len(streaming) == 1 and " status=499 " in streaming[0], lines
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info], (
        "a hang-up is not a server fault"
    )
    assert _streaming_row(factory).watermark == start
    assert notif_ops.open_streaming_subscription_ids() == frozenset()
    assert admission.open_streams == 0
    assert touched == [[sid], [sid]], "stamped on the way in and again on the way out"


async def _stored_watermark_reaches(
    factory: sessionmaker[Session], expected: int, timeout: float = 10.0
) -> None:
    """Wait (boundedly) for the stream's stored watermark to commit.

    The server persists the watermark AFTER the chunk that carries it is written, so a client that
    has already read that chunk may look at the row before the commit lands. That ordering is the
    design (persist-then-write would lose events on a drop), hence a test may not read the row
    the instant it has read the chunk: it polls until the commit is there. The caller still
    asserts the value, so a watermark that never arrives (or is wrong) fails with the real numbers.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _streaming_row(factory).watermark != expected and loop.time() < deadline:
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("persist_delay", [0.0, 0.3], ids=["prompt-persist", "slow-persist"])
async def test_k34_a_connection_keeps_its_own_position_between_chunks(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, persist_delay: float
) -> None:
    """Two deliveries on one open connection arrive once each (the read position is the
    connection's, and moves on after each chunk), and the stored watermark follows.

    The ``slow-persist`` case holds every post-write persist for 300 ms, so the client has always
    read the chunk before the watermark commits: it pins that the test waits for the commit
    instead of racing it (the 2026-10-14 flake: ``assert 24 == 25`` on a loaded box)."""
    factory, client = ews
    if persist_delay:
        real_persist = notif_ops._persist_stream

        def _slow_persist(*args: Any, **kwargs: Any) -> None:
            time.sleep(persist_delay)
            real_persist(*args, **kwargs)

        monkeypatch.setattr(notif_ops, "_persist_stream", _slow_persist)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 10.0)  # 1 min -> 10 s
    sid = await _subscribe_stream(client)
    response = await _open_stream(client, sid, minutes=1)

    async def _next_created() -> Element:
        while True:
            chunk = await asyncio.wait_for(response.content.readany(), timeout=8)
            assert chunk, "the stream ended before the event arrived"
            for doc in _split(chunk):
                if doc.find(f".//{{{NS_T}}}CreatedEvent") is not None:
                    return doc

    first_keepalive = await asyncio.wait_for(response.content.readany(), timeout=8)
    assert _is_keepalive(_split(first_keepalive)[0])
    _deliver(factory, "First")
    first = await _next_created()
    _deliver(factory, "Second")
    second = await _next_created()
    response.close()

    item_ids = [_id_of(doc, ".//t:CreatedEvent/t:ItemId") for doc in (first, second)]
    assert item_ids == [_item_id(factory, "First"), _item_id(factory, "Second")]
    await _stored_watermark_reaches(factory, _watermark(factory))
    assert _streaming_row(factory).watermark == _watermark(factory)


async def test_k34_a_cancelled_connection_still_records_the_chunk_it_wrote(ews: Fixture) -> None:
    """The persist of a chunk that is already on the wire survives the cancellation of the
    connection's task.

    aiohttp cancels a handler when its client goes away (its test server always does; a real one
    does when it has to force a shutdown). A cancelled ``await asyncio.to_thread(...)`` also
    cancels a work item the pool has not started, so a persist queued behind busy workers was
    silently dropped: the chunk had been delivered, its watermark never advanced, and the next
    connection re-sent the event. The pool is held with ONE parked worker here, so the persist is
    certain to be still queued when the cancel lands (the 2026-10-14 flake needed a loaded box
    for that)."""
    factory, client = ews
    sid = await _subscribe_stream(client)
    _deliver(factory, "Written")
    written = _watermark(factory)
    assert _streaming_row(factory).watermark < written

    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    release = threading.Event()
    parked = loop.run_in_executor(None, release.wait, 30)  # the only worker is now busy
    try:
        persisting = asyncio.ensure_future(
            notif_ops._persist_written(factory, _mailbox_id(factory), {sid: written})
        )
        await asyncio.sleep(0.05)  # it has queued its work item behind the parked one
        persisting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await persisting
        release.set()
        await parked
        await _stored_watermark_reaches(factory, written, timeout=5.0)
    finally:
        release.set()
        pool.shutdown(wait=True)
    assert _streaming_row(factory).watermark == written


async def test_k34_a_failed_persist_is_logged_and_the_stream_goes_on(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The chunk is already delivered when its watermark fails to commit: log it, keep streaming
    (the next write persists the later position; a reconnect meanwhile only re-reads)."""
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)

    def _broken_persist(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(notif_ops, "_persist_stream", _broken_persist)
    sid = await _subscribe_stream(client)
    _deliver(factory, "Delivered anyway")

    with caplog.at_level(logging.ERROR, logger=notif_ops.logger.name):
        docs = _split(
            await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10)
        )

    assert any(d.find(f".//{{{NS_T}}}CreatedEvent") is not None for d in docs)
    assert _stream_message(docs[-1]).findtext(f"{{{NS_M}}}ConnectionStatus") == "Closed"
    assert any(
        "could not record the streaming position" in r.getMessage() and r.exc_info is not None
        for r in caplog.records
    )


async def test_k34_a_subscription_the_stream_cannot_find_is_answered_at_once(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 5.0)
    started = asyncio.get_running_loop().time()
    response = await _open_stream(client, "no-such-subscription")
    (doc,) = _split(await asyncio.wait_for(response.read(), 5))
    assert asyncio.get_running_loop().time() - started < 4.0
    message = _stream_message(doc)
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorSubscriptionNotFound"


async def test_k34_pages_of_a_big_backlog_follow_each_other_without_waiting(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a page size of one and a 5 s poll interval, three pending events still all arrive in
    the first moments: a pass that left more behind runs again at once."""
    factory, client = ews
    monkeypatch.setattr(notif_ops, "MAX_EVENTS_PER_GET", 1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 5.0)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 1.0)  # 1 min -> 1 s
    sid = await _subscribe_stream(client)
    for subject in ("One", "Two", "Three"):
        _deliver(factory, subject)

    docs = _split(await asyncio.wait_for((await _open_stream(client, sid, minutes=1)).read(), 10))

    created = [d for d in docs if d.find(f".//{{{NS_T}}}CreatedEvent") is not None]
    assert len(created) == 3
    assert _streaming_row(factory).watermark == _watermark(factory)
