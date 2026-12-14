"""Per-device held-item tracking for EAS Sync (``eas/held.py``, table ``sync_held``).

The sync state is a watermark plus the window boundary; it does not record what the device holds.
The server now keeps exactly that: Add when not held, Change when held, SoftDelete when held and
outside the window, Delete when held and gone -- and the record follows the client's
acknowledgement of each SyncKey (a response the client never got is rolled back, as
``prev_sync_key`` / ``prev_watermark`` are).

The clock is frozen through ``sync._now`` (as in ``test_eas_softdelete``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas import held
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sync as sync_module
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    SyncHeld,
    SyncState,
    User,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    delete_folder,
    delete_item,
    init_schema,
    move_item,
    remove_devices,
    roll_sync_epoch,
    session_scope,
    touch_item,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    holder = _Clock(NOW)
    monkeypatch.setattr(sync_module, "_now", lambda: holder.now)
    yield holder


@asynccontextmanager
async def _server(path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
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


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    async with _server(tmp_path / "eas.db") as fixture:
        yield fixture


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == role.value))
        assert fid is not None
        return str(fid)


def _mail(factory: sessionmaker[Session], subject: str, *, days_old: float) -> str:
    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content("body")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        item.date_received = NOW - timedelta(days=days_old)
        return str(item.mid)


def _compact(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _appt(factory: sessionmaker[Session], subject: str, start: datetime) -> str:
    props = {
        "eas:Calendar:StartTime": _compact(start),
        "eas:Calendar:EndTime": _compact(start + timedelta(hours=1)),
        "eas:Calendar:BusyStatus": "2",
        "eas:Calendar:UID": f"uid-{subject}",
    }
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=NOW,
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )
        return str(item.mid)


def _move_appt(factory: sessionmaker[Session], mid: str, start: datetime) -> None:
    """Edit an appointment's times (what a calendar edit elsewhere does) and bump it."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        for prop in item.properties:
            if prop.prop_key == "eas:Calendar:StartTime":
                prop.value_text = _compact(start)
            elif prop.prop_key == "eas:Calendar:EndTime":
                prop.value_text = _compact(start + timedelta(hours=1))
        touch_item(session, item)


def _commands(collection: Element | None) -> Element | None:
    return collection.find("Commands") if collection is not None else None


def _ids(collection: Element | None, tag: str) -> list[str]:
    commands = _commands(collection)
    if commands is None:
        return []
    return [_text(cmd, "ServerId") for cmd in commands.children if cmd.tag == tag]


def _held(factory: sessionmaker[Session], fid: str) -> dict[str, tuple[str | None, str | None]]:
    """The collection's held rows: ServerId -> (added_key, removed_key)."""
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None
        rows = session.scalars(select(SyncHeld).where(SyncHeld.sync_state_id == state.id)).all()
        return {str(row.mid): (row.added_key, row.removed_key) for row in rows}


def _committed(factory: sessionmaker[Session], fid: str) -> set[str]:
    """What the device holds once every pending change is acknowledged or undone."""
    return {mid for mid, (added, removed) in _held(factory, fid).items() if removed is None}


async def _prime(eas_client: EasClient, fid: str, *, filter_type: int | None = None) -> str:
    return _text(await eas_client.sync(fid, "0", filter_type=filter_type), "SyncKey")


# --------------------------------------------------------------------------- #
# Add when not held, Change when held
# --------------------------------------------------------------------------- #


async def test_df066_event_moved_into_the_window_arrives_as_an_add(eas: Fixture, clock: _Clock):
    """A FilterType 4 window; an event that ended before it is never sent; edited so it
    ends inside the window it is an ADD (the device never had it), and a later edit a Change."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    _appt(factory, "inside", datetime(2026, 6, 20, 9, tzinfo=UTC))
    outside = _appt(factory, "outside", datetime(2026, 1, 5, 9, tzinfo=UTC))
    key = await _prime(eas_client, fid, filter_type=4)
    loaded = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert outside not in _ids(loaded, "Add")
    key = _text(loaded, "SyncKey")
    assert outside not in _committed(factory, fid)

    _move_appt(factory, outside, datetime(2026, 6, 25, 9, tzinfo=UTC))
    moved = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _ids(moved, "Add") == [outside]
    assert _ids(moved, "Change") == []
    key = _text(moved, "SyncKey")
    assert outside in _committed(factory, fid)

    _move_appt(factory, outside, datetime(2026, 6, 26, 9, tzinfo=UTC))
    again = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _ids(again, "Change") == [outside]
    assert _ids(again, "Add") == []


async def test_a_client_add_is_held_so_a_later_server_edit_is_a_change(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Carol Jones"))
    added = await eas_client.sync_add(fid, key, "cid-1", app)
    responses = added.find("Responses")
    assert responses is not None
    mid = _text(responses.children[0], "ServerId")
    assert mid in _held(factory, fid)
    key = _text(added, "SyncKey")

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        touch_item(session, item)
    changed = await eas_client.sync(fid, key, body_type=1)
    assert _ids(changed, "Change") == [mid]
    assert _ids(changed, "Add") == []


async def test_a_client_delete_drops_the_item_from_the_held_set(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    mid = _mail(factory, "mine", days_old=1)
    key = await _prime(eas_client, fid)
    loaded = await eas_client.sync(fid, key, body_type=1)
    assert mid in _committed(factory, fid)
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=mid))
    acked = await eas_client.sync(fid, _text(loaded, "SyncKey"), commands=commands)
    assert mid not in _committed(factory, fid)
    # the next request acknowledges it: the row is gone, not merely marked
    await eas_client.sync_poll(fid, _text(acked, "SyncKey"), body_type=1)
    assert mid not in _held(factory, fid)


# --------------------------------------------------------------------------- #
# Window exit -> SoftDelete, and back -> Add
# --------------------------------------------------------------------------- #


async def test_window_exit_is_a_softdelete_and_returning_is_an_add(eas: Fixture, clock: _Clock):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _mail(factory, "fresh", days_old=1)
    aging = _mail(factory, "aging", days_old=5)
    key = await _prime(eas_client, fid, filter_type=3)  # seven days
    loaded = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert sorted(_ids(loaded, "Add")) == sorted([aging, _ids(loaded, "Add")[0]])
    key = _text(loaded, "SyncKey")
    assert aging in _committed(factory, fid)

    clock.now = NOW + timedelta(days=4)  # the item is now nine days old
    left = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _ids(left, "SoftDelete") == [aging]
    key = _text(left, "SyncKey")
    assert aging not in _committed(factory, fid)

    widened = await eas_client.sync(fid, key, filter_type=5, body_type=1)  # thirty days
    assert _ids(widened, "Add") == [aging]
    assert aging in _committed(factory, fid)


# --------------------------------------------------------------------------- #
# The record follows the SyncKey the client acknowledges
# --------------------------------------------------------------------------- #


async def test_a_lost_partial_response_retried_with_the_previous_key_loses_and_repeats_nothing(
    eas: Fixture,
):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    mids = [_mail(factory, f"m{n}", days_old=1) for n in range(5)]
    key0 = await _prime(eas_client, fid)

    page1 = await eas_client.sync(fid, key0, body_type=1, window_size=2)
    first = _ids(page1, "Add")
    assert len(first) == 2 and page1.find("MoreAvailable") is not None
    assert set(_held(factory, fid)) == set(first)  # pending until acknowledged

    # The response never reached the device: it presents the same key again.
    retry = await eas_client.sync(fid, key0, body_type=1, window_size=2)
    assert _ids(retry, "Add") == first  # the same two, none lost
    assert set(_held(factory, fid)) == set(first)  # and recorded once

    page2 = await eas_client.sync(fid, _text(retry, "SyncKey"), body_type=1, window_size=2)
    second = _ids(page2, "Add")
    assert not set(second) & set(first)
    # page 1's response is now acknowledged (its key was presented): committed
    assert all(_held(factory, fid)[mid][0] is None for mid in first)
    page3 = await eas_client.sync(fid, _text(page2, "SyncKey"), body_type=1, window_size=2)
    assert sorted(first + second + _ids(page3, "Add")) == sorted(mids)
    assert page3.find("MoreAvailable") is None


async def test_a_lost_softdelete_response_leaves_the_item_held_until_it_is_acknowledged(
    eas: Fixture, clock: _Clock
):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _mail(factory, "fresh", days_old=1)
    aging = _mail(factory, "aging", days_old=5)
    key = await _prime(eas_client, fid, filter_type=3)
    key = _text(await eas_client.sync(fid, key, filter_type=3, body_type=1), "SyncKey")

    clock.now = NOW + timedelta(days=4)
    left = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _ids(left, "SoftDelete") == [aging]
    assert _held(factory, fid)[aging] == (None, _text(left, "SyncKey"))  # removal pending

    retry = await eas_client.sync(fid, key, filter_type=3, body_type=1)  # response lost
    assert _ids(retry, "SoftDelete") == [aging]  # still held on the device: told again
    await eas_client.sync_poll(fid, _text(retry, "SyncKey"), filter_type=3, body_type=1)
    assert aging not in _held(factory, fid)  # acknowledged: gone


async def test_an_unknown_key_re_seeds_instead_of_trusting_the_record(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    mid = _mail(factory, "a", days_old=1)
    key = await _prime(eas_client, fid)
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    with session_scope(factory) as session:
        session.execute(delete(SyncHeld))  # the record is wrong for whatever reason
    epoch, watermark, _nonce = key.split(".")
    await eas_client.sync_poll(fid, f"{epoch}.{watermark}.deadbeef", body_type=1)
    assert mid in _committed(factory, fid)  # seeded from the watermark logic


# --------------------------------------------------------------------------- #
# Delete: held versus never held
# --------------------------------------------------------------------------- #


async def test_a_delete_is_sent_for_a_held_item_and_not_for_a_never_held_one(
    eas: Fixture, clock: _Clock
):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    held = _mail(factory, "held", days_old=1)
    never = _mail(factory, "never", days_old=40)  # outside FilterType 3: the device never got it
    key = await _prime(eas_client, fid, filter_type=3)
    loaded = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _ids(loaded, "Add") == [held]
    key = _text(loaded, "SyncKey")
    with session_scope(factory) as session:
        for mid in (held, never):
            item = session.scalar(select(Item).where(Item.mid == int(mid)))
            assert item is not None
            delete_item(session, item)
    deleted = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _ids(deleted, "Delete") == [held]
    assert held not in _committed(factory, fid)
    # the never-held delete moved the key on without a command: nothing to resend
    assert await eas_client.sync_poll(fid, _text(deleted, "SyncKey"), filter_type=3) is None


# --------------------------------------------------------------------------- #
# Reset paths clear the record
# --------------------------------------------------------------------------- #


async def test_synckey_zero_clears_the_collections_held_set(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    mid = _mail(factory, "a", days_old=1)
    key = await _prime(eas_client, fid)
    await eas_client.sync(fid, key, body_type=1)
    assert mid in _held(factory, fid)
    await _prime(eas_client, fid)  # the device starts over
    assert _held(factory, fid) == {}
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None and state.held_tracked


async def test_device_removal_cascades_to_the_held_rows(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _mail(factory, "a", days_old=1)
    key = await _prime(eas_client, fid)
    await eas_client.sync(fid, key, body_type=1)
    with session_scope(factory) as session:
        assert session.scalars(select(SyncHeld)).all()
        user = session.scalar(select(User))
        assert user is not None
        assert remove_devices(session, user) == 1
    with session_scope(factory) as session:
        assert session.scalars(select(SyncHeld)).all() == []


async def test_an_epoch_roll_clears_every_held_row(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _mail(factory, "a", days_old=1)
    key = await _prime(eas_client, fid)
    await eas_client.sync(fid, key, body_type=1)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        roll_sync_epoch(session, mailbox)
    with session_scope(factory) as session:
        assert session.scalars(select(SyncHeld)).all() == []
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None and not state.held_tracked


# --------------------------------------------------------------------------- #
# Seeding: the first Sync of a device that predates the table answers as it always did
# --------------------------------------------------------------------------- #


def _canon(element: Element | None) -> object:
    """A response as comparable data, the (per-mailbox random) SyncKey text left out."""
    if element is None:
        return None
    text = "" if element.tag == "SyncKey" else element.text
    return (element.tag, text, [_canon(child) for child in element.children])


async def _scenario(
    path: Path, clock: _Clock, *, predate: bool, touch_never_held: bool = False
) -> list[object]:
    """One device's session. With ``predate`` the held record is wiped after the load, which is
    what a device that synced before the table existed looks like on its first post-deploy Sync."""
    clock.now = NOW
    out: list[object] = []
    async with _server(path) as (factory, client):
        eas_client = _client(client)
        inbox = _fid(factory, SpecialFolder.INBOX)
        cal = _fid(factory, SpecialFolder.CALENDAR)
        _mail(factory, "fresh", days_old=1)
        _mail(factory, "keep", days_old=3)
        _mail(factory, "ages", days_old=5)
        _mail(factory, "old", days_old=20)
        _appt(factory, "soon", datetime(2026, 6, 20, 9, tzinfo=UTC))
        _appt(factory, "long past", datetime(2026, 1, 5, 9, tzinfo=UTC))
        keys: dict[str, str] = {}
        for fid, filter_type in ((inbox, 3), (cal, 4)):
            key = await _prime(eas_client, fid, filter_type=filter_type)
            loaded = await eas_client.sync(fid, key, filter_type=filter_type, body_type=1)
            keys[fid] = _text(loaded, "SyncKey")
            out.append(_canon(loaded))
        if predate:
            with session_scope(factory) as session:
                session.execute(delete(SyncHeld))
                session.execute(update(SyncState).values(held_tracked=False))
        with session_scope(factory) as session:
            for subject in ("keep",):
                item = session.scalar(select(Item).where(Item.subject == subject))
                assert item is not None
                touch_item(session, item)
            gone = session.scalar(select(Item).where(Item.subject == "fresh"))
            assert gone is not None
            delete_item(session, gone)
            if touch_never_held:
                old_event = session.scalar(select(Item).where(Item.subject == "long past"))
                assert old_event is not None
                touch_item(session, old_event)
        clock.now = NOW + timedelta(days=4)
        for fid, filter_type in ((inbox, 3), (cal, 4)):
            step = await eas_client.sync_poll(fid, keys[fid], filter_type=filter_type, body_type=1)
            out.append(_canon(step))
            if step is not None:
                keys[fid] = _text(step, "SyncKey")
        for fid, filter_type in ((inbox, 5), (cal, 0)):  # widen: the backfill
            step = await eas_client.sync_poll(fid, keys[fid], filter_type=filter_type, body_type=1)
            out.append(_canon(step))
    return out


async def test_the_first_sync_of_a_pre_existing_device_answers_exactly_as_before(
    tmp_path: Path, clock: _Clock
):
    tracked = await _scenario(tmp_path / "tracked.db", clock, predate=False)
    seeded = await _scenario(tmp_path / "seeded.db", clock, predate=True)
    assert seeded == tracked
    # the scenario is not vacuous: the aging, the Change, the Delete and the widen all happen
    steps = repr(tracked)
    for command in ("SoftDelete", "Change", "Delete", "Add"):
        assert f"('{command}'," in steps


async def test_the_seeding_sync_still_sends_a_softdelete_the_record_would_withhold(
    tmp_path: Path, clock: _Clock
):
    """The seed is the watermark logic's guess, not a record: on that first Sync a SoftDelete for
    an item the guess cannot place is sent as it always was (a no-op on a device without it); a
    device tracked from its start has the record and does not send it."""
    tracked = await _scenario(tmp_path / "t.db", clock, predate=False, touch_never_held=True)
    seeded = await _scenario(tmp_path / "s.db", clock, predate=True, touch_never_held=True)
    assert tracked != seeded
    assert "SoftDelete" in repr(seeded[3]) and "SoftDelete" not in repr(tracked[3])


# --------------------------------------------------------------------------- #
# Writes are idempotent (s1-04): overlapping Syncs or a re-add never raise IntegrityError
# --------------------------------------------------------------------------- #


def _state_id(session: Session, fid: str) -> SyncState:
    state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
    assert state is not None
    return state


async def test_recording_the_same_add_twice_is_idempotent(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    await _prime(eas_client, fid)
    with session_scope(factory) as session:
        state = _state_id(session, fid)
        held.record(session, state, "k1", added={7, 8})
        held.record(session, state, "k2", added={7, 9})  # 7 again: keeps its first key
    assert _held(factory, fid) == {"7": ("k1", None), "8": ("k1", None), "9": ("k2", None)}


async def test_seeding_then_re_adding_and_a_re_add_over_a_pending_removal(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    mid = _mail(factory, "a", days_old=1)
    key = await _prime(eas_client, fid)
    await eas_client.sync(fid, key, body_type=1)
    with session_scope(factory) as session:
        state = _state_id(session, fid)
        folder = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert folder is not None
        held.seed(session, state, folder, 10**9, None, None, None)
        held.seed(session, state, folder, 10**9, None, None, None)  # twice: still one row
        held.record(session, state, "k1", added={int(mid)})  # a seeded row, re-added
    assert _held(factory, fid) == {mid: (None, None)}
    with session_scope(factory) as session:
        state = _state_id(session, fid)
        held.record(session, state, "k2", removed={int(mid)})
    assert _held(factory, fid) == {mid: (None, "k2")}
    with session_scope(factory) as session:
        state = _state_id(session, fid)
        held.record(session, state, "k3", added={int(mid)})  # re-added while the removal pends
    assert _held(factory, fid) == {mid: (None, None)}


async def test_overlapping_syncs_of_one_collection_both_succeed(eas: Fixture):
    factory, client = eas
    fid = _fid(factory, SpecialFolder.INBOX)
    mids = [_mail(factory, f"m{n}", days_old=1) for n in range(4)]
    key = await _prime(eas_client := _client(client), fid)
    results = await asyncio.gather(
        eas_client.sync(fid, key, body_type=1),
        _client(client).sync(fid, key, body_type=1),
        return_exceptions=True,
    )
    assert not [r for r in results if isinstance(r, BaseException)]
    assert set(_held(factory, fid)) == set(mids)


# --------------------------------------------------------------------------- #
# Audit fixes (audit-proto): the record stays exact where it was found to drift
# --------------------------------------------------------------------------- #


def _user_folder(factory: sessionmaker[Session], name: str) -> str:
    """A user folder beside the Inbox (its fid as text)."""
    inbox = _fid(factory, SpecialFolder.INBOX)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        parent = session.scalar(select(Folder.parent_fid).where(Folder.fid == int(inbox)))
        return str(
            create_folder(session, mailbox_id=mailbox.id, parent_fid=parent, display_name=name).fid
        )


async def _move(phone: EasClient, mid: str, src: str, dst: str) -> str:
    """MoveItems of one item; the DstMsgId the phone is handed."""
    request = Element("Move", "MoveItems")
    move = request.add(Element("Move", "Move"))
    move.add(Element("Move", "SrcMsgId", text=mid))
    move.add(Element("Move", "SrcFldId", text=src))
    move.add(Element("Move", "DstFldId", text=dst))
    moved = await phone.send("MoveItems", request)
    assert moved is not None
    response = moved.find("Response")
    assert response is not None and _text(response, "Status") == "3"
    return _text(response, "DstMsgId")


async def _first_sync(phone: EasClient, fid: str) -> str:
    """Prime a collection and take its first Sync (quiet when the collection is empty)."""
    key = await _prime(phone, fid)
    first = await phone.sync_poll(fid, key, body_type=1)
    return key if first is None else _text(first, "SyncKey")


def _state(factory: sessionmaker[Session], fid: str) -> tuple[str, str | None, str | None]:
    """The collection's (sync_key, prev_sync_key, held_key)."""
    with session_scope(factory) as session:
        state = _state_id(session, fid)
        return state.sync_key, state.prev_sync_key, state.held_key


def _delete_mid(factory: sessionmaker[Session], mid: str) -> None:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        delete_item(session, item)


async def test_s1_a_moved_item_is_held_in_the_destination_before_the_phone_syncs_it(eas: Fixture):
    """MoveItems hands the phone a ServerId in the destination; the phone holds it from then on.
    Deleted elsewhere before the phone syncs the destination, the Delete must still be sent --
    it was only omitted because the id was never recorded as held (a ghost on the phone)."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    archive = _user_folder(factory, "Archive")
    phone = _client(client)
    old = _mail(factory, "already archived", days_old=2)  # the archive's watermark is above 0
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(old)))
        target = session.scalar(select(Folder).where(Folder.fid == int(archive)))
        assert item is not None and target is not None
        move_item(session, item, target, assign_new_mid=True)
    mid = _mail(factory, "to archive", days_old=1)
    await phone.sync(inbox, await _prime(phone, inbox), body_type=1)
    akey = await _prime(phone, archive)
    akey = _text(await phone.sync(archive, akey, body_type=1), "SyncKey")

    new_mid = await _move(phone, mid, inbox, archive)
    assert _held(factory, archive)[new_mid] == (None, None)  # held and acknowledged
    _delete_mid(factory, new_mid)  # gone elsewhere before the phone syncs Archive
    resp = await phone.sync(archive, akey, body_type=1)
    assert _ids(resp, "Delete") == [new_mid], f"commands: {resp.find('Commands')}"


async def test_s1_a_moved_item_deleted_before_the_first_sync_of_an_empty_destination(
    eas: Fixture,
):
    """The destination was primed but is still EMPTY (its key stands at watermark 0): the phone is
    handed the moved item's ServerId, another client deletes it, and the first content Sync of the
    folder is a from-scratch one -- which sends no Delete for an id the phone never held. This
    one it holds (MoveItems recorded it), so the Delete must reach it."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    archive = _user_folder(factory, "Archive")
    phone = _client(client)
    mid = _mail(factory, "to archive", days_old=1)
    await phone.sync(inbox, await _prime(phone, inbox), body_type=1)
    akey = await _prime(phone, archive)
    first = await phone.sync_poll(archive, akey, body_type=1)
    assert first is None  # nothing in it: the key stays at watermark 0
    new_mid = await _move(phone, mid, inbox, archive)
    _delete_mid(factory, new_mid)
    await phone.folder_sync("0")  # a Ping needs the hierarchy the device holds
    woken = await asyncio.wait_for(phone.ping((archive, "Email"), heartbeat=60), timeout=10)
    assert _text(woken, "Status") == "2"  # Ping counts that Delete as the Sync sends it
    resp = await phone.sync_poll(archive, akey, body_type=1)
    assert resp is not None and _ids(resp, "Delete") == [new_mid]
    assert _ids(resp, "Add") == []


async def test_s1_the_destinations_delta_still_adds_a_moved_item_it_holds(eas: Fixture):
    """The held row does not turn the destination's own Add into a Change or drop it: the next
    Sync of the destination still sends the Add (R289), and the row stays held after it."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    archive = _user_folder(factory, "Archive")
    phone = _client(client)
    mid = _mail(factory, "to archive", days_old=1)
    await phone.sync(inbox, await _prime(phone, inbox), body_type=1)
    akey = await _first_sync(phone, archive)
    new_mid = await _move(phone, mid, inbox, archive)
    resp = await phone.sync(archive, akey, body_type=1)
    assert _ids(resp, "Add") == [new_mid] and _ids(resp, "Change") == []
    assert new_mid in _committed(factory, archive)
    await phone.sync_poll(archive, _text(resp, "SyncKey"), body_type=1)  # acknowledged
    assert _held(factory, archive)[new_mid] == (None, None)


async def test_s1_a_destination_the_device_never_synced_gets_no_record(eas: Fixture):
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    archive = _user_folder(factory, "Archive")
    phone = _client(client)
    mid = _mail(factory, "to archive", days_old=1)
    await phone.sync(inbox, await _prime(phone, inbox), body_type=1)
    await _move(phone, mid, inbox, archive)
    with session_scope(factory) as session:
        assert session.scalars(select(SyncHeld)).all() != []  # the Inbox's own record is there
        assert session.scalar(select(SyncState).where(SyncState.collection_key == archive)) is None


async def test_s2_a_roll_forward_after_a_rollback_does_not_trust_a_stale_record(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
):
    """The release before the record existed advances ``sync_key`` without writing ``sync_held``.
    When this code runs again the device presents the CURRENT key; the record, which misses
    everything delivered meanwhile, must not be trusted as exact: a later server Delete of an
    item the old release gave the phone is still sent."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    _mail(factory, "before", days_old=1)
    key = _text(await phone.sync(inbox, await _prime(phone, inbox), body_type=1), "SyncKey")

    with monkeypatch.context() as old_code:  # the pre-record release serving the phone
        old_code.setattr(sync_module.held, "resolve", lambda *a, **k: True)
        old_code.setattr(sync_module.held, "seed", lambda *a, **k: None)
        old_code.setattr(sync_module.held, "record", lambda *a, **k: None)
        during = _mail(factory, "delivered during the rollback", days_old=0.5)
        resp = await phone.sync(inbox, key, body_type=1)
        assert _ids(resp, "Add") == [during]
        key = _text(resp, "SyncKey")

    _delete_mid(factory, during)
    after = await phone.sync(inbox, key, body_type=1)
    assert _ids(after, "Delete") == [during]
    # the re-seed makes the record whole again and tied to the key minted now
    new_key = _text(after, "SyncKey")
    assert _state(factory, inbox)[2] == new_key
    quiet = await phone.sync_poll(inbox, new_key, body_type=1)
    assert quiet is None


async def test_s2_the_record_is_tied_to_the_key_generation_it_was_written_for(eas: Fixture):
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    key0 = await _prime(phone, inbox)
    assert _state(factory, inbox)[2] == key0  # tracked from the priming key
    _mail(factory, "a", days_old=1)
    key1 = _text(await phone.sync(inbox, key0, body_type=1), "SyncKey")
    sync_key, prev_key, held_key = _state(factory, inbox)
    assert (sync_key, prev_key, held_key) == (key1, key0, key1)
    _mail(factory, "b", days_old=1)
    key2 = _text(await phone.sync(inbox, key1, body_type=1), "SyncKey")
    assert _state(factory, inbox)[2] == key2


async def test_s2_a_tracked_row_with_no_generation_is_re_seeded_without_sending_anything_odd(
    eas: Fixture,
):
    """A row that carries no generation (it predates ``held_key``; the migration backfills tracked
    rows, so this is what a rollback to this release's predecessor and forward again leaves) is
    re-seeded on its first Sync: for an unchanged collection that reproduces the record and the
    phone is told nothing; a later delete of a held item is still sent."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    mids = [_mail(factory, f"m{n}", days_old=1) for n in range(3)]
    key = _text(await phone.sync(inbox, await _prime(phone, inbox), body_type=1), "SyncKey")
    before = _committed(factory, inbox)
    assert before == set(mids)
    with session_scope(factory) as session:
        session.execute(update(SyncState).values(held_key=None))
    assert await phone.sync_poll(inbox, key, body_type=1) is None  # nothing sent
    assert _committed(factory, inbox) == before  # the re-seed reproduced the record
    assert _state(factory, inbox)[2] == key
    _delete_mid(factory, mids[0])
    after = await phone.sync(inbox, key, body_type=1)
    assert _ids(after, "Delete") == [mids[0]]


async def test_s3_a_device_delete_of_a_moved_item_is_not_re_added_by_the_same_sync(eas: Fixture):
    """MoveItems, then (before the destination was synced) a Sync of the destination that carries
    the device's Delete of the new ServerId: the delta computed before the command still lists it
    as an Add, which must not go back to the device, and it must not be recorded as held."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    dest = _user_folder(factory, "Receipts")
    phone = _client(client)
    mid = _mail(factory, "receipt", days_old=1)
    await phone.sync(inbox, await _prime(phone, inbox), body_type=1)
    dkey = await _first_sync(phone, dest)
    new_mid = await _move(phone, mid, inbox, dest)

    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=new_mid))
    resp = await phone.sync(dest, dkey, body_type=1, commands=commands)
    assert new_mid not in _ids(resp, "Add")
    assert new_mid not in _committed(factory, dest)
    later = await phone.sync_poll(dest, _text(resp, "SyncKey"), body_type=1)
    assert later is None or new_mid not in _ids(later, "Add")


async def test_s4_two_lost_responses_in_a_row_keep_the_devices_key_previous(eas: Fixture):
    """K1 -> (K2 lost) -> K1 -> (K3 lost) -> K1: the key the device holds stays the previous one
    through every replay, so the record rolls back exactly each time (no re-seed, which would
    send Deletes for ServerIds the phone never had)."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    key0 = await _prime(phone, inbox)
    a = _mail(factory, "a", days_old=1)
    key1 = _text(await phone.sync(inbox, key0, body_type=1), "SyncKey")
    b = _mail(factory, "b", days_old=1)
    lost = await phone.sync(inbox, key1, body_type=1)
    assert _ids(lost, "Add") == [b]
    again = await phone.sync(inbox, key1, body_type=1)  # lost response one: replay
    assert _ids(again, "Add") == [b]
    assert _state(factory, inbox)[1] == key1
    c = _mail(factory, "c", days_old=1)
    # b is deleted again before the phone ever got it
    _delete_mid(factory, b)
    third = await phone.sync(inbox, key1, body_type=1)  # lost response two: replay
    assert _ids(third, "Add") == [c]
    assert _ids(third, "Delete") == []  # b was never on the phone: not told to drop it
    sync_key, prev_key, held_key = _state(factory, inbox)
    assert (sync_key, prev_key) == (_text(third, "SyncKey"), key1)
    assert held_key == sync_key
    assert _committed(factory, inbox) == {a, c}
    # the device's real key is still one GetItemEstimate accepts (it only honours current/previous)
    estimate = await phone.get_item_estimate(inbox, key1)
    assert _text(estimate, "Status") == "1"


async def test_s4_overlapping_syncs_then_the_second_responses_key_loses_nothing(eas: Fixture):
    """Two Syncs with one key are in flight; the phone applies both responses and next presents
    the later one's key (the current one). Nothing is lost: m1 is held, so its deletion is sent."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    key0 = await _prime(phone, inbox)
    m1 = _mail(factory, "m1", days_old=1)
    resp_a = await phone.sync(inbox, key0, body_type=1)
    resp_b = await phone.sync(inbox, key0, body_type=1)  # the overlapping twin
    assert _ids(resp_a, "Add") == [m1] and _ids(resp_b, "Add") == [m1]
    key_b = _text(resp_b, "SyncKey")
    assert await phone.sync_poll(inbox, key_b, body_type=1) is None
    assert m1 in _committed(factory, inbox)
    _delete_mid(factory, m1)
    after = await phone.sync(inbox, key_b, body_type=1)
    assert _ids(after, "Delete") == [m1]


async def test_s4_overlapping_syncs_the_earlier_key_still_gets_the_delete(eas: Fixture):
    """The phone keeps the FIRST response's key (A) after two overlapping Syncs. A is no longer
    current or previous (the second Sync's base stays previous), so the collection is re-seeded
    from A's watermark: the phone holds m1 and is told to delete it."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    key0 = await _prime(phone, inbox)
    m1 = _mail(factory, "m1", days_old=1)
    resp_a = await phone.sync(inbox, key0, body_type=1)
    await phone.sync(inbox, key0, body_type=1)  # the overlapping twin
    key_a = _text(resp_a, "SyncKey")
    assert await phone.sync_poll(inbox, key_a, body_type=1) is None
    _delete_mid(factory, m1)
    after = await phone.sync(inbox, key_a, body_type=1)
    assert _ids(after, "Delete") == [m1], f"held={_held(factory, inbox)}"


async def test_s4_a_replayed_key_keeps_its_window_cursor_as_the_previous_one(
    eas: Fixture, clock: _Clock
):
    """The boundary cursor of the previous key rotates with it: after a replay the previous key is
    still the device's, so a SECOND replay of it resolves the same boundary and re-emits the same
    SoftDelete (identical set, as the first replay did)."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    _mail(factory, "fresh", days_old=1)
    aging = _mail(factory, "aging", days_old=5)
    key = await _prime(phone, inbox, filter_type=3)
    key = _text(await phone.sync(inbox, key, filter_type=3, body_type=1), "SyncKey")
    clock.now = NOW + timedelta(days=4)
    first = await phone.sync(inbox, key, filter_type=3, body_type=1)
    replay1 = await phone.sync(inbox, key, filter_type=3, body_type=1)
    replay2 = await phone.sync(inbox, key, filter_type=3, body_type=1)
    assert _ids(first, "SoftDelete") == _ids(replay1, "SoftDelete") == [aging]
    assert _ids(replay2, "SoftDelete") == [aging]
    assert _state(factory, inbox)[1] == key


async def test_s5_an_omitted_delete_does_not_swallow_the_add_of_the_same_mid(eas: Fixture):
    """An item that left the folder and came back keeps its mid: the page holds a Delete (not
    held, so not sent) AND a live Add of that mid. Only the Delete is omitted; the Add is sent
    and recorded."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    _mail(factory, "earlier", days_old=1)
    key = await _prime(phone, inbox)
    key = _text(await phone.sync(inbox, key, body_type=1), "SyncKey")  # watermark above 0
    mid = _mail(factory, "round trip", days_old=1)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        junk = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.JUNK.value))
        assert item is not None and junk is not None
        home = session.get(Folder, item.folder_id)
        assert home is not None
        move_item(session, item, junk)  # mid-stable out (as the rules engine does) ...
        move_item(session, item, home)  # ... and back
    resp = await phone.sync(inbox, key, body_type=1)
    assert _ids(resp, "Add") == [mid]
    assert _ids(resp, "Delete") == []
    assert mid in _committed(factory, inbox)


async def test_s6_deleting_a_folder_removes_the_devices_sync_state_and_held_rows(eas: Fixture):
    factory, client = eas
    fid = _user_folder(factory, "X")
    phone = _client(client)
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Note",
            subject="x",
            date_received=NOW,
        )
        mid = str(item.mid)
    key = await _prime(phone, fid)
    await phone.sync(fid, key, body_type=1)
    assert mid in _held(factory, fid)
    other = _fid(factory, SpecialFolder.INBOX)
    await _prime(phone, other)  # another collection's state must survive
    with session_scope(factory) as session:
        target = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert target is not None
        delete_folder(session, target)
    with session_scope(factory) as session:
        assert session.scalars(select(SyncHeld)).all() == []
        keys = set(session.scalars(select(SyncState.collection_key)))
        assert fid not in keys and other in keys
    # the phone asking about the gone collection is told to re-FolderSync (Status 12)
    gone = await phone.sync(fid, key, body_type=1)
    assert _text(gone, "Status") == "12"


# --------------------------------------------------------------------------- #
# WindowSize: the one that is a child of Sync limits all the collections together
# --------------------------------------------------------------------------- #


def _items_in(factory: sessionmaker[Session], fid: str, count: int, prefix: str) -> None:
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert folder is not None
        for n in range(count):
            create_item(
                session,
                folder=folder,
                message_class="IPM.Note",
                subject=f"{prefix}{n}",
                date_received=NOW,
            )


async def _multi_sync(
    phone: EasClient,
    keys: dict[str, str],
    *,
    global_window: int | None,
    own_windows: dict[str, int] | None = None,
) -> dict[str, Element]:
    """One Sync over the collections in ``keys`` (fid -> SyncKey); the answers by collection id."""
    request = Element("AirSync", "Sync")
    collections = request.add(Element("AirSync", "Collections"))
    for fid, key in keys.items():
        collection = collections.add(Element("AirSync", "Collection"))
        collection.add(Element("AirSync", "SyncKey", text=key))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        collection.add(Element("AirSync", "GetChanges", text="1"))
        if own_windows is not None and fid in own_windows:
            collection.add(Element("AirSync", "WindowSize", text=str(own_windows[fid])))
    if global_window is not None:
        request.add(Element("AirSync", "WindowSize", text=str(global_window)))
    response = await phone.send("Sync", request)
    assert response is not None
    out = response.find("Collections")
    assert out is not None
    return {_text(c, "CollectionId"): c for c in out.children}


def _changes(collection: Element) -> list[str]:
    commands = collection.find("Commands")
    return [] if commands is None else [_text(cmd, "ServerId") for cmd in commands.children]


async def test_a_global_window_size_limits_the_changes_of_all_collections_together(
    eas: Fixture,
) -> None:
    """Sync WindowSize 2 over two collections holding three and four changes: 2 changes in all
    per response, the collection the limit runs out for is answered MoreAvailable with none, and
    following the keys delivers every change once."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    other = _user_folder(factory, "Other")
    phone = _client(client)
    keys = {inbox: await _prime(phone, inbox), other: await _prime(phone, other)}
    _items_in(factory, inbox, 3, "i")
    _items_in(factory, other, 4, "o")
    first = await _multi_sync(phone, keys, global_window=2)
    assert len(_changes(first[inbox])) == 2
    assert first[inbox].find("MoreAvailable") is not None
    assert _changes(first[other]) == []
    assert first[other].find("MoreAvailable") is not None  # cut short: it has changes waiting
    seen = {fid: _changes(c) for fid, c in first.items()}
    keys = {fid: _text(c, "SyncKey") for fid, c in first.items()}
    for _ in range(10):
        page = await _multi_sync(phone, keys, global_window=2)
        assert sum(len(_changes(c)) for c in page.values()) <= 2
        for fid, collection in page.items():
            seen[fid] += _changes(collection)
            keys[fid] = _text(collection, "SyncKey")
        if all(c.find("MoreAvailable") is None for c in page.values()):
            break
    assert len(seen[inbox]) == 3 and len(seen[other]) == 4
    assert len(set(seen[inbox])) == 3 and len(set(seen[other])) == 4


async def test_a_collection_window_size_and_the_global_one_both_apply(eas: Fixture) -> None:
    """The collection's own WindowSize limits it under a larger global one, and the global one
    limits a collection that has none (or a larger one)."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    other = _user_folder(factory, "Other")
    phone = _client(client)
    keys = {inbox: await _prime(phone, inbox), other: await _prime(phone, other)}
    _items_in(factory, inbox, 5, "i")
    _items_in(factory, other, 5, "o")
    page = await _multi_sync(phone, keys, global_window=4, own_windows={inbox: 1, other: 10})
    assert len(_changes(page[inbox])) == 1 and page[inbox].find("MoreAvailable") is not None
    assert len(_changes(page[other])) == 3 and page[other].find("MoreAvailable") is not None
    # Alone, a Sync-level WindowSize is the collection's own, as it always was.
    alone = await _multi_sync(phone, {inbox: _text(page[inbox], "SyncKey")}, global_window=2)
    assert len(_changes(alone[inbox])) == 2


async def test_a_collection_window_size_without_a_global_one_is_unchanged(eas: Fixture) -> None:
    """The phone's shape: one Collection with its own WindowSize and none on Sync."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    phone = _client(client)
    keys = {inbox: await _prime(phone, inbox)}
    _items_in(factory, inbox, 30, "i")
    page = await _multi_sync(phone, keys, global_window=None, own_windows={inbox: 25})
    assert len(_changes(page[inbox])) == 25
    assert page[inbox].find("MoreAvailable") is not None
