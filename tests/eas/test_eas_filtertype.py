"""FilterType sync-window tests ([MS-ASCMD] 2.2.3.64.2).

The first half covers the cached_options persistence contract (it inspects the
stored JSON directly); the second half covers the date-received predicate that applies
the window on Sync and Ping.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands.base import filter_cutoff
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncState,
    count_folder_changes,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    sync_folder_items,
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


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _role_fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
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


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    return _role_fid(factory, SpecialFolder.INBOX)


def _cached_options(factory: sessionmaker[Session], collection_id: str) -> dict[str, object]:
    """The stored per-collection options JSON, or {} when none is cached yet."""
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == collection_id))
        if state is None or state.cached_options is None:
            return {}
        loaded = json.loads(state.cached_options)
        assert isinstance(loaded, dict)
        return loaded


def _set_cached_options(
    factory: sessionmaker[Session], collection_id: str, options: dict[str, object]
) -> None:
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == collection_id))
        assert state is not None, "sync state must exist before seeding cached_options"
        state.cached_options = json.dumps(options)


def _deliver(factory: sessionmaker[Session], subject: str, *, age_days: float | None) -> None:
    """Deliver a message and set its date_received to ``age_days`` ago (None = NULL)."""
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
        if age_days is None:
            item.date_received = None
        else:
            item.date_received = datetime.now(UTC) - timedelta(days=age_days)


def _added_subjects(collection: Element) -> set[str]:
    commands = collection.find("Commands")
    if commands is None:
        return set()
    subjects: set[str] = set()
    for add in commands.children:
        if add.tag != "Add":
            continue
        app = add.find("ApplicationData")
        subject = app.find("Subject") if app is not None else None
        if subject is not None and subject.text is not None:
            subjects.add(subject.text)
    return subjects


def _inbox_folder(session: Session) -> Folder:
    folder = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.INBOX.value))
    assert folder is not None
    return folder


# --------------------------------------------------------------------------- #
# filter_cutoff — pure window arithmetic
# --------------------------------------------------------------------------- #


def test_filter_cutoff_maps_email_windows() -> None:
    now = datetime(2026, 7, 18, 12, 30, tzinfo=UTC)
    assert filter_cutoff(0, now) is None
    for value, days in {1: 1, 2: 3, 3: 7, 4: 14, 5: 30}.items():
        cutoff = filter_cutoff(value, now)
        assert cutoff == (now - timedelta(days=days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )


def test_filter_cutoff_clamps_six_and_seven_to_five() -> None:
    now = datetime(2026, 7, 18, 12, 30, tzinfo=UTC)
    thirty = filter_cutoff(5, now)
    assert filter_cutoff(6, now) == thirty
    assert filter_cutoff(7, now) == thirty


def test_filter_cutoff_eight_and_unknown_are_no_filter() -> None:
    now = datetime(2026, 7, 18, 12, 30, tzinfo=UTC)
    assert filter_cutoff(8, now) is None
    assert filter_cutoff(99, now) is None


# --------------------------------------------------------------------------- #
# cached_options persistence
# --------------------------------------------------------------------------- #


async def test_options_filter_type_persists(eas: Fixture) -> None:
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=3)
    assert _cached_options(factory, fid).get("filter_type") == 3


async def test_options_without_filter_type_resets_to_zero(eas: Fixture) -> None:
    """An Options block present without a FilterType child means no filter (0)."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=3)
    assert _cached_options(factory, fid).get("filter_type") == 3
    # A later Sync carrying an Options block (BodyPreference) but no FilterType.
    await eas_client.sync_poll(fid, key, body_type=1)
    assert _cached_options(factory, fid).get("filter_type") == 0


async def test_no_options_keeps_cached_filter(eas: Fixture) -> None:
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=3)
    # A Sync with no Options block at all leaves the cache untouched.
    await eas_client.sync_poll(fid, key)
    assert _cached_options(factory, fid).get("filter_type") == 3


async def test_priming_clears_cursors_and_persists_filter(eas: Fixture) -> None:
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    await eas_client.sync(fid, "0")
    _set_cached_options(
        factory,
        fid,
        {
            "filter_type": 2,
            "window_start": "20260101T000000Z",
            "prev_window_start": "20251201T000000Z",
        },
    )
    # Re-prime carrying a fresh FilterType: cursors reset, filter persisted.
    await eas_client.sync(fid, "0", filter_type=5)
    cached = _cached_options(factory, fid)
    assert cached.get("filter_type") == 5
    assert "window_start" not in cached
    assert "prev_window_start" not in cached


async def test_priming_without_options_retains_filter(eas: Fixture) -> None:
    """A re-prime carrying no Options keeps the cached filter but clears cursors
    (only the cursors reset on a re-prime — cache semantics)."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=3)
    _set_cached_options(factory, fid, {"filter_type": 3, "window_start": "20260601T000000Z"})
    # Re-prime with no Options at all.
    await eas_client.sync(fid, "0")
    cached = _cached_options(factory, fid)
    assert cached.get("filter_type") == 3
    assert "window_start" not in cached


async def test_corrupt_cached_options_treated_as_empty(eas: Fixture) -> None:
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None
        state.cached_options = "{not json"
    # A corrupt cache must not fault the Sync; it is treated as empty and the
    # new FilterType overwrites it cleanly.
    await eas_client.sync_poll(fid, key, filter_type=2)
    assert _cached_options(factory, fid).get("filter_type") == 2


async def test_task_collection_persists_filter(eas: Fixture) -> None:
    """A non-email but filterable class (IPF.Task) persists the value verbatim;
    it is simply never applied as a date window (the class fence)."""
    factory, client = eas
    fid = _role_fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=2)
    assert _cached_options(factory, fid).get("filter_type") == 2


async def test_contacts_collection_ignores_filter_silently(eas: Fixture) -> None:
    """Contacts/Notes have no sync window: a FilterType is ignored, nothing cached."""
    factory, client = eas
    fid = _role_fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=2)
    assert "filter_type" not in _cached_options(factory, fid)


# --------------------------------------------------------------------------- #
# date-received predicate on Sync
# --------------------------------------------------------------------------- #


async def test_from_scratch_sync_applies_filter_window(eas: Fixture) -> None:
    """A fresh sync at FilterType 3 (7 days) pulls only the in-window items."""
    factory, client = eas
    _deliver(factory, "today", age_days=1)
    _deliver(factory, "midweek", age_days=5)
    _deliver(factory, "ancient", age_days=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _added_subjects(listed) == {"today", "midweek"}


async def test_in_window_and_null_date_items_always_sync(eas: Fixture) -> None:
    """A NULL-date item (PIM/imported row) is never hidden by the window; an
    out-of-window item is, even at the tightest FilterType 1 (1 day)."""
    factory, client = eas
    _deliver(factory, "fresh", age_days=0.1)
    _deliver(factory, "no-date", age_days=None)
    _deliver(factory, "ancient", age_days=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, filter_type=1, body_type=1)
    assert _added_subjects(listed) == {"fresh", "no-date"}


async def test_out_of_window_change_stays_hidden_and_count_converges(eas: Fixture) -> None:
    """An out-of-window item changed via another protocol never re-enters the
    filtered Sync, and the filtered count reports it as no pending change — the
    convergence that stops the unfiltered-Ping busy loop."""
    factory, client = eas
    _deliver(factory, "ancient", age_days=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    # From-scratch sync at FilterType 3: the old item is out of window -> quiet.
    assert await eas_client.sync_poll(fid, key, filter_type=3, body_type=1) is None
    # Simulate a cross-protocol flag Change: bump the item's change_number.
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "ancient"))
        assert item is not None
        touch_item(session, item)
    # The Change still does not sync (still out of window).
    assert await eas_client.sync_poll(fid, key, filter_type=3, body_type=1) is None
    # And the filtered count is 0 where the unfiltered count would wake Ping.
    with session_scope(factory) as session:
        folder = _inbox_folder(session)
        cutoff = filter_cutoff(3, datetime.now(UTC))
        assert count_folder_changes(session, folder, 0, min_date_received=cutoff) == 0
        assert count_folder_changes(session, folder, 0) == 1


async def test_ews_style_unfiltered_sync_returns_everything(eas: Fixture) -> None:
    """The store default (min_date_received=None) is unfiltered — EWS
    SyncFolderItems has no FilterType and sees every item."""
    factory, _client_ = eas
    _deliver(factory, "fresh", age_days=1)
    _deliver(factory, "ancient", age_days=40)
    with session_scope(factory) as session:
        folder = _inbox_folder(session)
        result = sync_folder_items(session, folder, 0)
        assert {c.item.subject for c in result.item_changes if c.item is not None} == {
            "fresh",
            "ancient",
        }


# --------------------------------------------------------------------------- #
# GetItemEstimate Options parity
# --------------------------------------------------------------------------- #


async def _estimate(
    eas_client: EasClient, collection_id: str, sync_key: str, *, filter_type: int | None = None
) -> int:
    """Send a GetItemEstimate (optionally carrying an Options>FilterType) and
    return the Estimate count; asserts Status 1."""
    request = Element("GetItemEstimate", "GetItemEstimate")
    collection = request.add(Element("GetItemEstimate", "Collections")).add(
        Element("GetItemEstimate", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=sync_key))
    collection.add(Element("GetItemEstimate", "CollectionId", text=collection_id))
    if filter_type is not None:
        options = collection.add(Element("AirSync", "Options"))
        options.add(Element("AirSync", "FilterType", text=str(filter_type)))
    response = await eas_client.send("GetItemEstimate", request)
    assert response is not None
    result = response.find("Response")
    assert result is not None
    assert _text(result, "Status") == "1"
    collection_out = result.find("Collection")
    assert collection_out is not None
    return int(_text(collection_out, "Estimate"))


async def test_gie_filter_type_counts_only_the_window(eas: Fixture) -> None:
    """GetItemEstimate honors its own Options FilterType; without it the
    estimate is unfiltered."""
    factory, client = eas
    _deliver(factory, "today", age_days=1)
    _deliver(factory, "ancient", age_days=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    assert await _estimate(eas_client, fid, key, filter_type=3) == 1
    assert await _estimate(eas_client, fid, key) == 2


async def test_gie_without_options_uses_cached_sync_filter(eas: Fixture) -> None:
    """A GetItemEstimate with no Options falls back to the collection's cached
    Sync FilterType — GetItemEstimate itself never writes cached_options."""
    factory, client = eas
    _deliver(factory, "today", age_days=1)
    _deliver(factory, "ancient", age_days=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    _set_cached_options(factory, fid, {"filter_type": 3})
    assert await _estimate(eas_client, fid, key) == 1
    # GetItemEstimate must not have mutated the cache.
    assert _cached_options(factory, fid) == {"filter_type": 3}


# --------------------------------------------------------------------------- #
# FilterType domain rejection (MSASCMD_S19_TC11 / S07_TC04 /
# S07_TC07: an out-of-domain email FilterType is a request-level failure, not a
# clamp).
# --------------------------------------------------------------------------- #


async def _gie_raw(
    eas_client: EasClient, collection_id: str, sync_key: str, filter_type: int
) -> Element:
    """Send a GetItemEstimate carrying an Options>FilterType; return the raw root
    element (for asserting a request-level root Status, where no Response is emitted)."""
    request = Element("GetItemEstimate", "GetItemEstimate")
    collection = request.add(Element("GetItemEstimate", "Collections")).add(
        Element("GetItemEstimate", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=sync_key))
    collection.add(Element("GetItemEstimate", "CollectionId", text=collection_id))
    options = collection.add(Element("AirSync", "Options"))
    options.add(Element("AirSync", "FilterType", text=str(filter_type)))
    response = await eas_client.send("GetItemEstimate", request)
    assert response is not None
    return response


async def test_email_sync_out_of_domain_filter_type_root_status_4(eas: Fixture) -> None:
    """Email admits FilterType 0-5 only; 6/7 (calendar windows) and 8 (Tasks)
    fail the whole Sync with a root Status 4 ([MS-ASCMD] R3041/R3042/R3080,
    MSASCMD_S19_TC11) — and the bad value is never cached."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    for filter_type in (6, 7, 8):
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text="0"))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        options = collection.add(Element("AirSync", "Options"))
        options.add(Element("AirSync", "FilterType", text=str(filter_type)))
        response = await eas_client.send("Sync", request)
        assert response is not None
        assert _text(response, "Status") == "4", f"FilterType {filter_type} must root-fail"
        assert response.find("Collections") is None
    assert "filter_type" not in _cached_options(factory, fid)


async def test_email_sync_filter_type_five_is_still_accepted(eas: Fixture) -> None:
    """The largest in-domain email window (5) sits just below the reject boundary."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, filter_type=5)
    assert _cached_options(factory, fid).get("filter_type") == 5


async def test_gie_email_out_of_domain_filter_type_root_status_110(eas: Fixture) -> None:
    """A GetItemEstimate whose email collection carries an out-of-domain FilterType
    (6/7/8) fails the whole command with a root Status 110 ([MS-ASCMD]
    R3005-R3007, MSASCMD_S07_TC04)."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    for filter_type in (6, 7, 8):
        response = await _gie_raw(eas_client, fid, key, filter_type)
        assert _text(response, "Status") == "110", f"email FilterType {filter_type} -> root 110"
        assert response.find("Response") is None


async def test_gie_out_of_range_filter_type_per_collection_status_103(eas: Fixture) -> None:
    """A FilterType of 9 or above is out of range for every collection class and
    draws a **per-collection** Status 103 — the case reads Response[0].Status, not
    the root ([MS-ASCMD] R2984, MSASCMD_S07_TC07)."""
    factory, client = eas
    inbox = _inbox_fid(factory)
    contacts = _role_fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    inbox_key = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    contacts_key = _text(await eas_client.sync(contacts, "0"), "SyncKey")
    for fid, key in ((inbox, inbox_key), (contacts, contacts_key)):
        response = await _gie_raw(eas_client, fid, key, 9)
        result = response.find("Response")
        assert result is not None, "FilterType 9 must still emit a per-collection Response"
        assert _text(result, "Status") == "103"
        assert response.find("Status") is None, "103 is per-collection, not a root failure"
