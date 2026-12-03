"""An EAS e-mail collection serves mail classes only.

A contact, event, task or note deleted on the phone (DeletesAsMoves defaults to TRUE) is MOVED to
Deleted Items, like Exchange -- and Deleted Items is an e-mail collection. The only class fence
was an exact ``IPM.DistList`` exclusion for Contacts, so the moved item came back to the same
phone as a titled ghost e-mail (no sender, an empty body) in iOS Mail's Trash. An IPF.Note
collection now lists only the classes of [MS-ASEMAIL] 2.2.2.49 and their subclasses, in every
reader of the collection: Sync, GetItemEstimate, Ping, Search, Find, ItemOperations, MoveItems and
the Sync commands themselves.
The item itself stays in Deleted Items (recoverable, as on Exchange) -- only EAS mail does not
list it. Nothing is written to the data: the fence is a read-side rule.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses import class_fence, is_served
from pyexchangeserver.eas.dataclasses.base import MAIL_FENCE
from pyexchangeserver.eas.ping import _changed_folders
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    ClassFence,
    Device,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncHeld,
    SyncState,
    User,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    sync_folder_items,
    touch_item,
)

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'fence.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str:
    found = element.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _predate_held_tracking(factory: sessionmaker[Session]) -> None:
    """Make the device one that synced before ``sync_held`` existed: the server then seeds what it
    holds from the watermark on its next Sync, as it does for every device after the deploy."""
    with session_scope(factory) as session:
        session.execute(delete(SyncHeld))
        session.execute(update(SyncState).values(held_tracked=False))


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


def _commands(collection: Element | None) -> list[tuple[str, str]]:
    """``(Add|Change|Delete, ServerId)`` of a Sync Collection's Commands."""
    if collection is None:
        return []
    commands = collection.find("Commands")
    return [
        (command.tag, _text(command, "ServerId"))
        for command in (commands.children if commands is not None else [])
    ]


def _file(factory: sessionmaker[Session], role: SpecialFolder, message_class: str, subject: str):
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        return create_item(
            session, folder=folder, message_class=message_class, subject=subject, body=subject
        ).mid


_PIM = (
    (SpecialFolder.CALENDAR, "IPM.Appointment", "Dentist"),
    (SpecialFolder.CONTACTS, "IPM.Contact", "Ann"),
    (SpecialFolder.TASKS, "IPM.Task", "Buy milk"),
    (SpecialFolder.NOTES, "IPM.StickyNote", "Idea"),
)


async def _delete_on_the_phone(
    client: EasClient, factory: sessionmaker[Session], role: SpecialFolder, mid: int
) -> None:
    """The phone's Sync Delete -- no DeletesAsMoves element, so the default (TRUE) applies."""
    fid = _fid(factory, role)
    key = _text(await client.sync(fid, "0"), "SyncKey")
    key = _text(await client.sync(fid, key, body_type=1), "SyncKey")
    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=str(mid)))
    await client.sync(fid, key, commands=commands)


# --------------------------------------------------------------------------- #
# The class rule
# --------------------------------------------------------------------------- #

_MAIL = (
    "IPM.Note",
    "ipm.note",
    "IPM.Note.SMIME",
    "IPM.Note.SMIME.MultipartSigned",
    "IPM.Note.Receipt.SMIME",
    "IPM.Note.Microsoft.Voicemail.UM.CA",
    "IPM.InfoPathForm.Foo.1",
    "IPM.Schedule.Meeting.Request",
    "IPM.Schedule.Meeting.Canceled",
    "IPM.Schedule.Meeting.Resp.Pos",
    "IPM.Notification.Meeting",
    "IPM.Post",
    "IPM.Octel.Voice",
    "IPM.Voicenotes",
    "IPM.Sharing",
    "IPM.Sharing.Index.In",
    "REPORT.IPM.Note.NDR",
    "REPORT.IPM.NOTE.DR",
    "report.ipm.note.delayed",
)
_NOT_MAIL = (
    "IPM.Contact",
    "IPM.DistList",
    "IPM.Appointment",
    "IPM.Appointment.Occurrence",
    "IPM.Task",
    "IPM.StickyNote",
    "IPM.Activity",
    "IPM.Notebook",  # shares only a prefix of letters with IPM.Note
    "IPM.NoteBook",
    "IPM.Configuration.Foo",
    "IPM",
    "",
)


@pytest.mark.parametrize("message_class", _MAIL)
def test_a_mail_class_is_served_from_a_mail_folder(message_class: str) -> None:
    assert MAIL_FENCE.serves(message_class)
    assert is_served(message_class, "IPF.Note")


@pytest.mark.parametrize("message_class", _NOT_MAIL)
def test_a_pim_class_is_not_served_from_a_mail_folder(message_class: str) -> None:
    assert not MAIL_FENCE.serves(message_class)
    assert not is_served(message_class, "IPF.Note")


def test_the_pim_folders_keep_serving_their_own_classes() -> None:
    for folder_class, message_class in (
        ("IPF.Appointment", "IPM.Appointment"),
        ("IPF.Contact", "IPM.Contact"),
        ("IPF.Task", "IPM.Task"),
        ("IPF.StickyNote", "IPM.StickyNote"),
    ):
        assert is_served(message_class, folder_class)
    assert not is_served("IPM.DistList", "IPF.Contact")  # the contact-group fence stays


def test_a_folder_with_no_data_class_is_served_as_mail_so_it_is_fenced_as_mail() -> None:
    assert class_fence("IPF.SomethingElse") is MAIL_FENCE


def test_the_sql_predicate_and_the_python_rule_agree(factory: sessionmaker[Session]) -> None:
    """One rule, two spellings: what ``sync_folder_items`` lets through is what ``serves`` says."""
    with session_scope(factory) as session:
        user = create_user(session, "carol@example.com", "pw")
        session.flush()
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
        assert folder is not None
        classes = _MAIL + _NOT_MAIL
        for index, message_class in enumerate(classes):
            create_item(session, folder=folder, message_class=message_class, subject=str(index))
        session.flush()
        served = {
            change.item.message_class
            for change in sync_folder_items(
                session, folder, 0, max_count=500, class_fence=MAIL_FENCE
            ).item_changes
            if change.item is not None
        }
        assert served == {mc for mc in classes if MAIL_FENCE.serves(mc)}
        assert served == set(_MAIL)
        # no fence at all (EWS) serves everything
        everything = sync_folder_items(session, folder, 0, max_count=500).item_changes
        assert len(everything) == len(classes)


def test_a_fence_with_both_rules_applies_both() -> None:
    fence = ClassFence(never=("IPM.Note.Hidden",), only=("IPM.Note",))
    assert fence.serves("IPM.Note")
    assert not fence.serves("IPM.Note.Hidden")
    assert not fence.serves("IPM.Contact")


# --------------------------------------------------------------------------- #
# The audit's scenario: delete on the phone, look at the Trash
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("role", "message_class", "subject"), _PIM)
async def test_a_deleted_pim_item_is_in_deleted_items_but_never_listed_there(
    eas: Fixture, role: SpecialFolder, message_class: str, subject: str
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    mid = _file(factory, role, message_class, subject)
    trash = _fid(factory, SpecialFolder.DELETED)
    trash_key = _text(await client.sync(trash, "0"), "SyncKey")  # the phone primed its Trash first

    await _delete_on_the_phone(client, factory, role, mid)

    # DeletesAsMoves is kept: the item went to Deleted Items and is still there (recoverable).
    with session_scope(factory) as session:
        # The move to Deleted Items gives it a new id, so find it by subject.
        assert session.scalar(select(Item).where(Item.mid == mid)) is None
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None and item.mid != mid
        assert item.folder.special_role == SpecialFolder.DELETED.value
        assert item.message_class == message_class
    # ... but the EAS e-mail collection does not list it, to a phone that already synced ...
    assert _commands(await client.sync_poll(trash, trash_key, body_type=1)) == []
    # ... nor to one that starts over.
    fresh = _text(await client.sync(trash, "0"), "SyncKey")
    assert _commands(await client.sync_poll(trash, fresh, body_type=1)) == []


async def test_a_deleted_mail_is_still_listed_in_deleted_items(eas: Fixture) -> None:
    """Control: the fence is about classes, not about Deleted Items."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    mail = _file(factory, SpecialFolder.INBOX, "IPM.Note", "Hello")
    ghost = _file(factory, SpecialFolder.DELETED, "IPM.Task", "Buy milk")
    inbox = _fid(factory, SpecialFolder.INBOX)
    trash = _fid(factory, SpecialFolder.DELETED)
    inbox_key = _text(await client.sync(inbox, "0"), "SyncKey")
    inbox_key = _text(await client.sync(inbox, inbox_key, body_type=1), "SyncKey")

    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=str(mail)))
    await client.sync(inbox, inbox_key, commands=commands)

    key = _text(await client.sync(trash, "0"), "SyncKey")
    listed = _commands(await client.sync_poll(trash, key, body_type=1))
    # The deleted mail arrives in Deleted Items under its NEW ServerId.
    with session_scope(factory) as session:
        moved = session.scalar(select(Item).where(Item.subject == "Hello"))
        assert moved is not None and moved.mid != mail
        moved_mid = moved.mid
    assert listed == [("Add", str(moved_mid))]
    assert str(ghost) not in {server_id for _, server_id in listed}


async def test_get_item_estimate_does_not_count_a_leftover(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    key = _text(await client.sync(trash, "0"), "SyncKey")
    _file(factory, SpecialFolder.DELETED, "IPM.Appointment", "Dentist")
    _file(factory, SpecialFolder.DELETED, "IPM.Contact", "Ann")
    estimate = await client.get_item_estimate(trash, key)
    collection = estimate.find("Collection")
    assert collection is not None and _text(collection, "Estimate") == "0"

    _file(factory, SpecialFolder.DELETED, "IPM.Note", "A real mail")
    estimate = await client.get_item_estimate(trash, key)
    collection = estimate.find("Collection")
    assert collection is not None and _text(collection, "Estimate") == "1"


async def test_ping_does_not_wake_for_a_leftover(eas: Fixture) -> None:
    """Ping's change detection counts what Sync would send: nothing for a deleted event."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    await client.sync(trash, "0")  # prime
    mid = _file(factory, SpecialFolder.DELETED, "IPM.Appointment", "Dentist")
    # Sync once so the collection has a real (non-priming) key and watermark, as Ping needs.
    key = _text(await client.sync(trash, "0"), "SyncKey")
    await client.sync_poll(trash, key, body_type=1)

    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        device = session.scalar(select(Device))
        assert user is not None and device is not None
        assert _changed_folders(session, user, device.id, [int(trash)]) == []
    _file(factory, SpecialFolder.DELETED, "IPM.Note", "A real mail")
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        device = session.scalar(select(Device))
        assert user is not None and device is not None
        assert _changed_folders(session, user, device.id, [int(trash)]) == [int(trash)]
    assert mid  # the leftover is still there


async def test_item_operations_will_not_fetch_a_leftover_as_mail(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    ghost = _file(factory, SpecialFolder.DELETED, "IPM.Contact", "Ann")
    mail = _file(factory, SpecialFolder.DELETED, "IPM.Note", "A real mail")

    fetched = await client.fetch_item(trash, str(ghost), body_type=1)
    assert _text(fetched, "Status") == "6"
    fetched = await client.fetch_item(trash, str(mail), body_type=1)
    assert _text(fetched, "Status") == "1"


async def test_search_does_not_return_a_leftover(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    _file(factory, SpecialFolder.DELETED, "IPM.Appointment", "Zebra meeting")
    mail = _file(factory, SpecialFolder.DELETED, "IPM.Note", "Zebra mail")

    request = Element("Search", "Search")
    store = request.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    query = store.add(Element("Search", "Query"))
    both = query.add(Element("Search", "And"))
    both.add(Element("AirSync", "CollectionId", text=trash))
    both.add(Element("Search", "FreeText", text="Zebra"))
    response = await client.send("Search", request)
    assert response is not None
    results = response.find("Response")
    assert results is not None
    store_out = results.find("Store")
    assert store_out is not None
    found = [r for r in store_out.children if r.tag == "Result"]
    assert [_text(r, "LongId") for r in found] == [f"{trash}:{mail}"]


async def test_a_sync_fetch_or_change_of_a_leftover_is_not_found_but_a_delete_clears_it(
    eas: Fixture,
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    ghost = _file(factory, SpecialFolder.DELETED, "IPM.Task", "Buy milk")
    key = _text(await client.sync(trash, "0"), "SyncKey")

    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Fetch")).add(Element("AirSync", "ServerId", text=str(ghost)))
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=str(ghost)))
    data = change.add(Element("AirSync", "ApplicationData"))
    data.add(Element("Email", "Read", text="1"))
    result = await client.sync(trash, key, commands=commands, body_type=1)
    responses = result.find("Responses")
    assert responses is not None
    statuses = {r.tag: _text(r, "Status") for r in responses.children}
    assert statuses == {"Fetch": "8", "Change": "8"}
    key = _text(result, "SyncKey")

    # A leftover a phone still holds from an earlier server version can be cleared by the phone.
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=str(ghost)))
    await client.sync(trash, key, commands=commands)
    with session_scope(factory) as session:
        assert session.scalar(select(Item).where(Item.mid == ghost)) is None


async def test_move_items_cannot_move_a_leftover_out_of_deleted_items(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    inbox = _fid(factory, SpecialFolder.INBOX)
    ghost = _file(factory, SpecialFolder.DELETED, "IPM.Contact", "Ann")
    request = Element("Move", "MoveItems")
    move = request.add(Element("Move", "Move"))
    move.add(Element("Move", "SrcMsgId", text=str(ghost)))
    move.add(Element("Move", "SrcFldId", text=trash))
    move.add(Element("Move", "DstFldId", text=inbox))
    response = await client.send("MoveItems", request)
    assert response is not None
    answer = response.find("Response")
    assert answer is not None
    assert _text(answer, "Status") == "1"  # source item not found
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == ghost))
        assert item is not None and item.folder.special_role == SpecialFolder.DELETED.value


# --------------------------------------------------------------------------- #
# Phones that already hold a leftover (served by the server before the fence)
# --------------------------------------------------------------------------- #


async def test_a_leftover_the_phone_may_hold_is_deleted_when_it_changes(eas: Fixture) -> None:
    """Before the fence the ghost went out as a mail. A phone that synced then holds it; the next
    change to it tells that phone to drop it -- the same convergence as for a contact group."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    trash = _fid(factory, SpecialFolder.DELETED)
    ghost = _file(factory, SpecialFolder.DELETED, "IPM.Appointment", "Dentist")
    # The phone's watermark on Trash sits past the ghost's arrival (it synced after the delete).
    _file(factory, SpecialFolder.DELETED, "IPM.Note", "A real mail")
    key = _text(await client.sync(trash, "0"), "SyncKey")
    key = _text(await client.sync(trash, key, body_type=1), "SyncKey")
    _predate_held_tracking(factory)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == ghost))
        assert item is not None
        touch_item(session, item)

    collection = await client.sync(trash, key, body_type=1)
    assert _commands(collection) == [("Delete", str(ghost))]


def test_a_leftover_that_arrived_after_the_watermark_stays_invisible(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        user = create_user(session, "dan@example.com", "pw")
        session.flush()
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
        assert folder is not None
        create_item(session, folder=folder, message_class="IPM.Note", subject="mail")
        session.flush()
        before = sync_folder_items(session, folder, 0, class_fence=MAIL_FENCE).new_watermark
        create_item(session, folder=folder, message_class="IPM.Contact", subject="ghost")
        session.flush()
        later = sync_folder_items(session, folder, before, class_fence=MAIL_FENCE)
        assert later.item_changes == []
        assert later.new_watermark == before
