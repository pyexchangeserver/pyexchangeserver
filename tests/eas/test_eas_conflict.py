"""Sync ``Conflict`` ([MS-ASCMD] 2.2.3.34): 0 = the client wins, 1 = the server wins.

A Change to an item the server changed after the SyncKey the client presented is, with the server
winning (an explicit Conflict=1), not applied: item-scope Status 7, and the server's version comes
down in the same response. A collection never told stays client wins, which is what the real iPhone
relies on for Calendar, Contacts, Tasks and Notes (it states Conflict only on email); that is a
deliberate deviation from the spec's default (PD-17). The device's own earlier changes (a Sync
with GetChanges=0 holds the key below what its commands changed, a lost response is replayed with
the old key) are never a conflict.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    touch_item,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element | None, tag: str) -> str:
    assert element is not None
    found = element.find(tag)
    assert found is not None and found.text is not None
    return found.text


class _Phone:
    """One device syncing the Notes folder: a note it holds, and the key it holds it at."""

    def __init__(self, factory: sessionmaker[Session], client: TestClient) -> None:
        self.factory = factory
        self.eas = EasClient(client, username="alice@example.com", password="pw")
        with session_scope(factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            notes = session.scalar(
                select(Folder).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.NOTES.value,
                )
            )
            assert notes is not None
            note = create_item(
                session, folder=notes, message_class="IPM.StickyNote", subject="original"
            )
            session.flush()
            self.fid = str(notes.fid)
            self.mid = str(note.mid)
        self.key = "0"

    async def start(self) -> None:
        key = _text(await self.eas.sync(self.fid, "0"), "SyncKey")
        loaded = await self.eas.sync(self.fid, key, body_type=1)
        self.key = _text(loaded, "SyncKey")

    def subject(self) -> str:
        with session_scope(self.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == int(self.mid)))
            assert item is not None
            return item.subject or ""

    def server_edit(self, subject: str) -> None:
        """Another client changes the note."""
        with session_scope(self.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == int(self.mid)))
            assert item is not None
            item.subject = subject
            touch_item(session, item)

    async def change(
        self,
        subject: str,
        *,
        conflict: str | None,
        key: str | None = None,
        get_changes: bool = True,
    ) -> Element | None:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=key or self.key))
        collection.add(Element("AirSync", "CollectionId", text=self.fid))
        if not get_changes:
            collection.add(Element("AirSync", "GetChanges", text="0"))
        if conflict is not None:
            options = collection.add(Element("AirSync", "Options"))
            options.add(Element("AirSync", "Conflict", text=conflict))
        change = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Change"))
        change.add(Element("AirSync", "ServerId", text=self.mid))
        app = change.add(Element("AirSync", "ApplicationData"))
        app.add(Element("Notes", "Subject", text=subject))
        response = await self.eas.send("Sync", request)
        if response is None:
            return None
        collections = response.find("Collections")
        assert collections is not None
        return collections.find("Collection")


def _change_status(collection: Element | None) -> str | None:
    responses = None if collection is None else collection.find("Responses")
    change = None if responses is None else responses.find("Change")
    return None if change is None else _text(change, "Status")


def _served_subjects(collection: Element | None) -> list[str]:
    commands = None if collection is None else collection.find("Commands")
    out = []
    for cmd in [] if commands is None else commands.children:
        app = cmd.find("ApplicationData")
        if cmd.tag == "Change" and app is not None and app.find("Subject") is not None:
            out.append(_text(app, "Subject"))
    return out


async def test_conflict_1_lets_the_server_win(eas: Fixture) -> None:
    phone = _Phone(*eas)
    await phone.start()
    phone.server_edit("from the mac")
    result = await phone.change("from the phone", conflict="1")
    assert _change_status(result) == "7"
    assert phone.subject() == "from the mac"
    assert _served_subjects(result) == ["from the mac"]  # the server's version reaches the phone


@pytest.mark.parametrize("conflict", ["0", None])
async def test_conflict_0_or_none_stated_lets_the_client_win(
    eas: Fixture, conflict: str | None
) -> None:
    phone = _Phone(*eas)
    await phone.start()
    phone.server_edit("from the mac")
    result = await phone.change("from the phone", conflict=conflict)
    assert _change_status(result) is None
    assert phone.subject() == "from the phone"


async def test_a_change_to_an_untouched_item_is_applied_whatever_the_conflict(eas: Fixture) -> None:
    phone = _Phone(*eas)
    await phone.start()
    result = await phone.change("from the phone", conflict="1")
    assert _change_status(result) is None
    assert phone.subject() == "from the phone"


@pytest.mark.parametrize(("stated", "status"), [("0", None), ("1", "7")])
async def test_the_collection_remembers_the_last_conflict_it_was_given(
    eas: Fixture, stated: str, status: str | None
) -> None:
    """An Options block is not repeated on every request: what the phone said stands."""
    phone = _Phone(*eas)
    await phone.start()
    first = await phone.change("one", conflict=stated)
    phone.key = _text(first, "SyncKey")
    phone.server_edit("from the mac")
    second = await phone.change("two", conflict=None)
    assert _change_status(second) == status


async def test_the_devices_own_change_held_under_its_key_is_not_a_conflict(eas: Fixture) -> None:
    """GetChanges=0 keeps the key where it was while the Change moves the note past it."""
    phone = _Phone(*eas)
    await phone.start()
    held_key = phone.key
    first = await phone.change("one", conflict="1", get_changes=False)
    assert _change_status(first) is None
    assert _text(first, "SyncKey") != held_key
    second = await phone.change("two", conflict="1", key=_text(first, "SyncKey"))
    assert _change_status(second) is None
    assert phone.subject() == "two"
    phone.server_edit("from the mac")  # and a real conflict after them still is one
    third = await phone.change("three", conflict="1", key=_text(second, "SyncKey"))
    assert _change_status(third) == "7"


async def test_a_replayed_request_is_not_a_conflict_with_its_own_first_application(
    eas: Fixture,
) -> None:
    """The response was lost; the phone presents the same key again."""
    phone = _Phone(*eas)
    await phone.start()
    first = await phone.change("one", conflict="1")
    assert _change_status(first) is None
    again = await phone.change("one", conflict="1")  # the key it still holds
    assert _change_status(again) is None
    assert phone.subject() == "one"


# --- the device's own Add, and a Conflict stated only when the collection is primed ----------- #


def _sync_request(
    phone: _Phone,
    key: str,
    *,
    conflict: str | None = None,
    get_changes: bool = True,
    command: Element | None = None,
) -> Element:
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=phone.fid))
    if not get_changes:
        collection.add(Element("AirSync", "GetChanges", text="0"))
    if conflict is not None:
        options = collection.add(Element("AirSync", "Options"))
        options.add(Element("AirSync", "Conflict", text=conflict))
    if command is not None:
        collection.add(Element("AirSync", "Commands")).add(command)
    return request


def _add_command(subject: str) -> Element:
    add = Element("AirSync", "Add")
    add.add(Element("AirSync", "ClientId", text="phone-1"))
    add.add(Element("AirSync", "ApplicationData")).add(Element("Notes", "Subject", text=subject))
    return add


def _change_command(mid: str, subject: str) -> Element:
    change = Element("AirSync", "Change")
    change.add(Element("AirSync", "ServerId", text=mid))
    change.add(Element("AirSync", "ApplicationData")).add(Element("Notes", "Subject", text=subject))
    return change


async def _send(phone: _Phone, request: Element) -> Element:
    response = await phone.eas.send("Sync", request)
    assert response is not None
    collections = response.find("Collections")
    assert collections is not None
    collection = collections.find("Collection")
    assert collection is not None
    return collection


def _subject_of(phone: _Phone, mid: str) -> str:
    with session_scope(phone.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        return item.subject or ""


def _edit_on_server(phone: _Phone, mid: str, subject: str) -> None:
    with session_scope(phone.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        item.subject = subject
        touch_item(session, item)


async def _phone_adds_a_note(
    phone: _Phone, *, watermark_zero: bool, conflict: str | None = "1"
) -> tuple[str, str, str]:
    """The phone Adds a note with GetChanges=0 (its key's watermark stays below the Add):
    returns (the note's ServerId, the key it holds after, the key it presented)."""
    if watermark_zero:
        key = _text(await phone.eas.sync(phone.fid, "0"), "SyncKey")
    else:
        await phone.start()  # the key of a collection that already held a note
        key = phone.key
    added = await _send(
        phone,
        _sync_request(
            phone, key, conflict=conflict, get_changes=False, command=_add_command("added")
        ),
    )
    responses = added.find("Responses")
    assert responses is not None
    add = responses.find("Add")
    assert add is not None
    return _text(add, "ServerId"), _text(added, "SyncKey"), key


_WATERMARKS = pytest.mark.parametrize("watermark_zero", [True, False], ids=["wm0", "wmN"])


@_WATERMARKS
async def test_a_stale_change_to_a_note_the_device_added_after_a_server_edit_conflicts(
    eas: Fixture, watermark_zero: bool
) -> None:
    """The device's own Add is a version it holds: the key is still below it (GetChanges=0)."""
    phone = _Phone(*eas)
    mid, key, _ = await _phone_adds_a_note(phone, watermark_zero=watermark_zero)
    _edit_on_server(phone, mid, "from the mac")
    result = await _send(
        phone, _sync_request(phone, key, conflict="1", command=_change_command(mid, "phone"))
    )
    assert _change_status(result) == "7"
    assert _subject_of(phone, mid) == "from the mac"
    # The server's version reaches the phone: its key is below the note, so as an Add.
    commands = result.find("Commands")
    assert commands is not None
    served = [
        _text(cmd.find("ApplicationData"), "Subject")
        for cmd in commands.children
        if cmd.tag in ("Add", "Change")
    ]
    assert "from the mac" in served  # (from watermark 0 the phone is also sent the rest)


@_WATERMARKS
async def test_a_change_to_a_note_the_device_added_is_applied_when_nobody_edited_it(
    eas: Fixture, watermark_zero: bool
) -> None:
    phone = _Phone(*eas)
    mid, key, _ = await _phone_adds_a_note(phone, watermark_zero=watermark_zero)
    result = await _send(
        phone, _sync_request(phone, key, conflict="1", command=_change_command(mid, "phone"))
    )
    assert _change_status(result) is None
    assert _subject_of(phone, mid) == "phone"


@_WATERMARKS
async def test_a_replayed_change_to_a_note_the_device_added_is_not_a_conflict(
    eas: Fixture, watermark_zero: bool
) -> None:
    phone = _Phone(*eas)
    mid, key, _ = await _phone_adds_a_note(phone, watermark_zero=watermark_zero)
    request = _sync_request(phone, key, conflict="1", command=_change_command(mid, "one"))
    assert _change_status(await _send(phone, request)) is None
    again = await _send(  # the response was lost: the same key again
        phone, _sync_request(phone, key, conflict="1", command=_change_command(mid, "one"))
    )
    assert _change_status(again) is None
    assert _subject_of(phone, mid) == "one"


@_WATERMARKS
async def test_a_replayed_add_answers_the_same_server_id(
    eas: Fixture, watermark_zero: bool
) -> None:
    phone = _Phone(*eas)
    mid, _, before = await _phone_adds_a_note(phone, watermark_zero=watermark_zero)
    again = await _send(
        phone,
        _sync_request(
            phone, before, conflict="1", get_changes=False, command=_add_command("added")
        ),
    )
    responses = again.find("Responses")
    assert responses is not None and responses.find("Add") is not None
    assert _text(responses.find("Add"), "ServerId") == mid


@pytest.mark.parametrize("conflict", ["0", None])
@_WATERMARKS
async def test_the_client_wins_against_a_note_it_added_unless_the_server_wins_was_stated(
    eas: Fixture, watermark_zero: bool, conflict: str | None
) -> None:
    phone = _Phone(*eas)
    mid, key, _ = await _phone_adds_a_note(phone, watermark_zero=watermark_zero, conflict=conflict)
    _edit_on_server(phone, mid, "from the mac")
    result = await _send(
        phone, _sync_request(phone, key, conflict=conflict, command=_change_command(mid, "phone"))
    )
    assert _change_status(result) is None
    assert _subject_of(phone, mid) == "phone"


@pytest.mark.parametrize(
    ("stated", "status", "winner"), [("1", "7", "from the mac"), ("0", None, "from the phone")]
)
async def test_a_conflict_stated_only_when_the_collection_is_primed_is_remembered(
    eas: Fixture, stated: str, status: str | None, winner: str
) -> None:
    phone = _Phone(*eas)
    primed = await _send(phone, _sync_request(phone, "0", conflict=stated))
    loaded = await phone.eas.sync(phone.fid, _text(primed, "SyncKey"), body_type=1)
    phone.key = _text(loaded, "SyncKey")
    _edit_on_server(phone, phone.mid, "from the mac")
    result = await phone.change("from the phone", conflict=None)
    assert _change_status(result) == status
    assert phone.subject() == winner


async def test_a_reprime_keeps_the_conflict_it_does_not_restate_and_takes_a_new_one(
    eas: Fixture,
) -> None:
    phone = _Phone(*eas)
    await _send(phone, _sync_request(phone, "0", conflict="1"))
    primed_again = await _send(phone, _sync_request(phone, "0"))  # says nothing: 1 stands
    loaded = await phone.eas.sync(phone.fid, _text(primed_again, "SyncKey"), body_type=1)
    phone.key = _text(loaded, "SyncKey")
    _edit_on_server(phone, phone.mid, "from the mac")
    assert _change_status(await phone.change("one", conflict=None)) == "7"

    reprimed = await _send(phone, _sync_request(phone, "0", conflict="0"))  # now it says 0
    loaded = await phone.eas.sync(phone.fid, _text(reprimed, "SyncKey"), body_type=1)
    phone.key = _text(loaded, "SyncKey")
    _edit_on_server(phone, phone.mid, "from the mac again")
    assert _change_status(await phone.change("two", conflict=None)) is None
    assert phone.subject() == "two"


async def test_a_reprime_forgets_the_devices_own_changes(eas: Fixture) -> None:
    """After SyncKey 0 the device holds nothing: what it changed before is not its version."""
    phone = _Phone(*eas)
    await phone.start()
    first = await phone.change("one", conflict="1", get_changes=False)
    assert _change_status(first) is None
    primed = await _send(phone, _sync_request(phone, "0"))
    loaded = await phone.eas.sync(phone.fid, _text(primed, "SyncKey"), body_type=1)
    phone.key = _text(loaded, "SyncKey")
    _edit_on_server(phone, phone.mid, "from the mac")
    assert _change_status(await phone.change("two", conflict="1")) == "7"


async def _phone_adds_then_retries_after_a_server_edit(
    phone: _Phone, *, watermark_zero: bool
) -> tuple[str, str]:
    """The phone's Add (GetChanges on) commits and its response is lost; the server's note is then
    edited and the Add retried (same key, same ClientId). Returns (ServerId, the key the retry
    minted)."""
    if watermark_zero:
        key = _text(await phone.eas.sync(phone.fid, "0"), "SyncKey")
    else:
        await phone.start()
        key = phone.key
    lost = await _send(
        phone, _sync_request(phone, key, conflict="1", command=_add_command("added"))
    )
    responses = lost.find("Responses")
    assert responses is not None and responses.find("Add") is not None
    mid = _text(responses.find("Add"), "ServerId")  # (the phone never sees it)
    _edit_on_server(phone, mid, "from the mac")
    retried = await _send(
        phone, _sync_request(phone, key, conflict="1", command=_add_command("added"))
    )
    retry_responses = retried.find("Responses")
    assert retry_responses is not None and retry_responses.find("Add") is not None
    assert _text(retry_responses.find("Add"), "ServerId") == mid
    assert _served_subjects(retried) == []  # (Commands come before Responses: not in this answer)
    return mid, _text(retried, "SyncKey")


@_WATERMARKS
async def test_a_stale_change_after_a_retried_add_does_not_overwrite_the_unseen_edit(
    eas: Fixture, watermark_zero: bool
) -> None:
    """The retry answered the ServerId but could not carry the edit: the key it minted is below the
    edit, so a Change to the note made at that key is stale (Status 7) and the edit comes down."""
    phone = _Phone(*eas)
    mid, key = await _phone_adds_then_retries_after_a_server_edit(
        phone, watermark_zero=watermark_zero
    )
    result = await _send(
        phone, _sync_request(phone, key, conflict="1", command=_change_command(mid, "phone"))
    )
    assert _change_status(result) == "7"
    assert _subject_of(phone, mid) == "from the mac"
    assert _served_subjects(result) == ["from the mac"]


@_WATERMARKS
async def test_a_change_after_the_retried_add_and_the_edit_were_delivered_is_applied(
    eas: Fixture, watermark_zero: bool
) -> None:
    """Once the device has the edit, its next Change is a new edit of what it holds."""
    phone = _Phone(*eas)
    mid, key = await _phone_adds_then_retries_after_a_server_edit(
        phone, watermark_zero=watermark_zero
    )
    delivered = await _send(phone, _sync_request(phone, key, conflict="1"))
    assert _served_subjects(delivered) == ["from the mac"]
    result = await _send(
        phone,
        _sync_request(
            phone, _text(delivered, "SyncKey"), conflict="1", command=_change_command(mid, "phone")
        ),
    )
    assert _change_status(result) is None
    assert _subject_of(phone, mid) == "phone"
