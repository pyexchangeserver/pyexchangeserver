"""SoftDelete window-exit + widened-window re-Add backfill boundary engine.

The store delta engine stays watermark-pure: an item aging OUT of the FilterType
window gets no change_number bump, and an untouched item a widen re-admits has a
change_number below the client's watermark — so neither rides the delta. The
per-SyncState window cursor (``window_start``/``prev_window_start`` in
cached_options) closes both directions inside ``eas/commands/sync.py``.

The clock is frozen through ``sync._now`` so the day-floored cutoff, the boundary
cursors, and the daily-roll advance are all deterministic.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sync as sync_module
from pyexchangeserver.eas.commands.base import filter_cutoff
from pyexchangeserver.eas.dataclasses import DataClass
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncState,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
    touch_item,
)

Fixture = tuple[sessionmaker[Session], TestClient]

#: A fixed reference instant the boundary tests date every item relative to, so
#: cutoffs and paging are deterministic regardless of when the suite runs.
NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    holder = _Clock(NOW)
    monkeypatch.setattr(sync_module, "_now", lambda: holder.now)
    yield holder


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


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _deliver(factory: sessionmaker[Session], subject: str, *, days_old: float | None) -> str:
    """Deliver a message dated ``days_old`` before the frozen NOW (None = NULL date).
    Returns the item's ServerId (its mid as a string)."""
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
        item.date_received = None if days_old is None else NOW - timedelta(days=days_old)
        return str(item.mid)


def _touch(factory: sessionmaker[Session], subject: str) -> None:
    """Bump an item's change_number (a cross-protocol edit while it is hidden)."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        touch_item(session, item)


def _cached_options(factory: sessionmaker[Session], collection_id: str) -> dict[str, object]:
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == collection_id))
        if state is None or state.cached_options is None:
            return {}
        loaded = json.loads(state.cached_options)
        assert isinstance(loaded, dict)
        return loaded


def _commands(collection: Element | None) -> Element | None:
    return collection.find("Commands") if collection is not None else None


def _soft_deleted(collection: Element | None) -> set[str]:
    commands = _commands(collection)
    if commands is None:
        return set()
    return {_text(cmd, "ServerId") for cmd in commands.children if cmd.tag == "SoftDelete"}


def _added_ids(collection: Element | None) -> list[str]:
    """ServerIds of Add commands, in wire order (backfill is newest-first)."""
    commands = _commands(collection)
    if commands is None:
        return []
    return [_text(cmd, "ServerId") for cmd in commands.children if cmd.tag == "Add"]


def _changed_ids(collection: Element | None) -> set[str]:
    commands = _commands(collection)
    if commands is None:
        return set()
    return {_text(cmd, "ServerId") for cmd in commands.children if cmd.tag == "Change"}


def _has_more(collection: Element | None) -> bool:
    return collection is not None and collection.find("MoreAvailable") is not None


def _add_has_application_data(collection: Element | None, server_id: str) -> bool:
    """True when the Add for ``server_id`` carries a full ApplicationData payload
    (a real Add, not a bare Change the client would ignore)."""
    commands = _commands(collection)
    assert commands is not None
    for cmd in commands.children:
        if cmd.tag == "Add" and _text(cmd, "ServerId") == server_id:
            return cmd.find("ApplicationData") is not None
    return False


async def _prime_and_load(
    eas_client: EasClient, fid: str, *, filter_type: int | None = None
) -> str:
    """Prime the collection then run the from-scratch content sync; return the
    resulting SyncKey (window_start is initialized at this watermark-0 sync)."""
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    loaded = await eas_client.sync(fid, key, filter_type=filter_type, body_type=1)
    return _text(loaded, "SyncKey")


async def _sync_get_changes_zero(
    eas_client: EasClient, fid: str, key: str, *, filter_type: int
) -> Element | None:
    """A command-free Sync carrying an explicit GetChanges=0 (the client helper
    only ever emits GetChanges=1 or omits it) plus an Options FilterType."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="0"))
    options = collection.add(Element("AirSync", "Options"))
    options.add(Element("AirSync", "FilterType", text=str(filter_type)))
    options.add(Element("AirSyncBase", "BodyPreference")).add(
        Element("AirSyncBase", "Type", text="1")
    )
    response = await eas_client.send("Sync", request)
    if response is None:
        return None
    collections_out = response.find("Collections")
    return collections_out.find("Collection") if collections_out is not None else None


# --------------------------------------------------------------------------- #
# cursor codec
# --------------------------------------------------------------------------- #


def test_cursor_round_trips_day_floored_and_subsecond() -> None:
    midnight = datetime(2026, 6, 8, 0, 0, 0, tzinfo=UTC)
    assert sync_module._format_cursor(midnight) == "20260608T000000Z"
    assert sync_module._parse_cursor("20260608T000000Z") == midnight
    # A paged item timestamp keeps its microseconds so backfill never rounds a
    # straggler out of range.
    precise = datetime(2026, 6, 8, 12, 34, 56, 789000, tzinfo=UTC)
    assert sync_module._parse_cursor(sync_module._format_cursor(precise)) == precise
    # Garbage and non-strings degrade to "absent" (the safe re-emit direction).
    assert sync_module._parse_cursor("not-a-cursor") is None
    assert sync_module._parse_cursor(None) is None
    assert sync_module._parse_cursor(42) is None


# --------------------------------------------------------------------------- #
# exit direction — SoftDelete on shrink / roll
# --------------------------------------------------------------------------- #


async def test_shrink_pages_softdeletes_exactly_the_out_of_window_set(
    eas: Fixture, clock: _Clock
) -> None:
    """0 -> 3: applying FilterType 3 to an unbounded client SoftDeletes every
    out-of-window item, paged over multiple WindowSize windows with the cursor
    advancing between them, and then goes quiet."""
    factory, client = eas
    recent = _deliver(factory, "recent", days_old=1)
    old10 = _deliver(factory, "old10", days_old=10)
    old20 = _deliver(factory, "old20", days_old=20)
    old30 = _deliver(factory, "old30", days_old=30)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    # Unbounded from-scratch sync (FilterType 0): the client holds all four.
    key = await _prime_and_load(eas_client, fid)
    assert _cached_options(factory, fid).get("window_start") is None

    # Shrink to FilterType 3 with a WindowSize of 2: the three olds age out.
    page1 = await eas_client.sync(fid, key, filter_type=3, body_type=1, window_size=2)
    # oldest-first: old30, old20 fill the first window.
    assert _soft_deleted(page1) == {old30, old20}
    assert _has_more(page1)
    # An engine-produced ack always carries a Commands child.
    assert _commands(page1) is not None
    key2 = _text(page1, "SyncKey")

    page2 = await eas_client.sync(fid, key2, filter_type=3, body_type=1, window_size=2)
    assert old10 in _soft_deleted(page2)
    assert not _has_more(page2)
    key3 = _text(page2, "SyncKey")

    # Union covers exactly the out-of-window set; the recent item is never aged.
    assert _soft_deleted(page1) | _soft_deleted(page2) == {old10, old20, old30}
    assert recent not in (_soft_deleted(page1) | _soft_deleted(page2))
    # Cursor settled at the cutoff; the next poll is quiet.
    settled = _cached_options(factory, fid)
    assert settled.get("window_start") == "20260608T000000Z"
    assert await eas_client.sync_poll(fid, key3, filter_type=3, body_type=1) is None


async def test_daily_roll_softdeletes_crossers_once_then_quiet(eas: Fixture, clock: _Clock) -> None:
    """A day's advance SoftDeletes yesterday's boundary crossers exactly once,
    then the collection goes quiet."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    # Received on 2026-06-08 (7 days before NOW): in-window today, out tomorrow.
    crosser = _deliver(factory, "crosser", days_old=7)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    assert _cached_options(factory, fid).get("window_start") == "20260608T000000Z"

    # Roll the clock forward one day: the cutoff advances to 2026-06-09.
    clock.now = NOW + timedelta(days=1)
    rolled = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _soft_deleted(rolled) == {crosser}
    assert _cached_options(factory, fid).get("window_start") == "20260609T000000Z"
    key2 = _text(rolled, "SyncKey")

    # Same day again: boundary == cutoff, nothing to age -> quiet.
    assert await eas_client.sync_poll(fid, key2, filter_type=3, body_type=1) is None


async def test_changed_out_of_window_item_softdeleted_not_changed(
    eas: Fixture, clock: _Clock
) -> None:
    """An in-window item edited and then aged out by a shrink reaches the client
    as a SoftDelete, never a Change (the delta filter hides the Change, the exit
    set emits the drop)."""
    factory, client = eas
    _deliver(factory, "fresh", days_old=0.5)
    target = _deliver(factory, "target", days_old=4)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)

    # Edit target (change_number bumps) and shrink so it falls out of the window.
    _touch(factory, "target")
    shrunk = await eas_client.sync(fid, key, filter_type=1, body_type=1)
    assert target in _soft_deleted(shrunk)
    assert target not in _changed_ids(shrunk)


# --------------------------------------------------------------------------- #
# backfill direction — re-Add on widen / filter-off
# --------------------------------------------------------------------------- #


async def test_widen_readds_newest_first_and_clears_cursors(eas: Fixture, clock: _Clock) -> None:
    """3 -> 0: turning the filter off re-Adds the older mail newest-first and clears the window
    cursor once drained. The previous key's twin stays until the next ack (the response may be
    lost and replayed), and goes with it."""
    factory, client = eas
    _deliver(factory, "recent", days_old=2)
    mid = _deliver(factory, "mid", days_old=10)
    old = _deliver(factory, "old", days_old=20)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    # From-scratch at FilterType 3: the client holds only "recent".
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    assert _cached_options(factory, fid).get("window_start") == "20260608T000000Z"

    widened = await eas_client.sync(fid, key, filter_type=0, body_type=1)
    # Newest-first: mid (10 days) precedes old (20 days).
    assert _added_ids(widened) == [mid, old]
    cleared = _cached_options(factory, fid)
    assert "window_start" not in cleared
    assert cleared.get("prev_window_start") == "20260608T000000Z"
    # Fully drained + filter off -> the next poll is quiet.
    key2 = _text(widened, "SyncKey")
    assert await eas_client.sync_poll(fid, key2, filter_type=0, body_type=1) is None
    # The next ack (a new message) rotates the twin away: the key it follows had no window.
    _deliver(factory, "newer", days_old=0.5)
    acked = await eas_client.sync(fid, key2, filter_type=0, body_type=1)
    assert "prev_window_start" not in _cached_options(factory, fid)
    assert len(_added_ids(acked)) == 1


async def test_dedup_upgrade_changed_while_hidden_emits_single_add(
    eas: Fixture, clock: _Clock
) -> None:
    """Widen + an item edited while hidden -> a single full Add (the delta Change
    is upgraded), never a bare Change and never a duplicate backfill copy."""
    factory, client = eas
    _deliver(factory, "recent", days_old=2)
    hidden = _deliver(factory, "hidden", days_old=10)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)

    # Edit the hidden (out-of-window) item, then widen so it re-enters.
    _touch(factory, "hidden")
    widened = await eas_client.sync(fid, key, filter_type=5, body_type=1)
    assert _added_ids(widened).count(hidden) == 1  # exactly once, as an Add
    assert hidden not in _changed_ids(widened)
    assert _add_has_application_data(widened, hidden)  # a full Add, not a stub


# --------------------------------------------------------------------------- #
# replay + stale-key safety
# --------------------------------------------------------------------------- #


async def test_replay_previous_synckey_reemits_identical_synthetics(
    eas: Fixture, clock: _Clock
) -> None:
    """Replaying the previous SyncKey recomputes against prev_window_start and
    re-emits the identical SoftDelete set (a lost ack is safe to retransmit)."""
    factory, client = eas
    _deliver(factory, "fresh", days_old=0.5)
    a = _deliver(factory, "a", days_old=2)
    b = _deliver(factory, "b", days_old=4)
    c = _deliver(factory, "c", days_old=6)
    _deliver(factory, "old", days_old=20)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    # Settle bounded at FilterType 3 (window_start = 2026-06-08).
    key1 = await _prime_and_load(eas_client, fid, filter_type=3)

    # Shrink to FilterType 1: a/b/c cross out. key1 becomes prev_sync_key.
    shrunk = await eas_client.sync(fid, key1, filter_type=1, body_type=1)
    assert _soft_deleted(shrunk) == {a, b, c}

    # Replay key1 (== prev_sync_key): identical set re-emitted (prev_window_start
    # resolves the boundary to the settled 2026-06-08 cutoff).
    replay = await eas_client.sync(fid, key1, filter_type=1, body_type=1)
    assert _soft_deleted(replay) == {a, b, c}


async def test_stale_wellformed_key_reemits_full_exit_set(eas: Fixture, clock: _Clock) -> None:
    """A well-formed key matching NEITHER minted generation is treated as
    boundary-absent: the FULL out-of-window set is re-SoftDeleted (never skipped),
    the safe fallback for a backup-restored device."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    old1 = _deliver(factory, "old1", days_old=10)
    old2 = _deliver(factory, "old2", days_old=20)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)

    # Forge a same-epoch, same-watermark key with a foreign nonce.
    epoch, watermark, _nonce = key.split(".")
    stale = f"{epoch}.{watermark}.deadbeef"
    result = await eas_client.sync(fid, stale, filter_type=3, body_type=1)
    assert _soft_deleted(result) == {old1, old2}


# --------------------------------------------------------------------------- #
# quiet-poll interaction
# --------------------------------------------------------------------------- #


async def test_midstream_filter_all_in_window_quiet_writes_cursor(
    eas: Fixture, clock: _Clock
) -> None:
    """Caching a filter mid-stream on an all-in-window folder stays quiet (no
    Commands-less Collection ack) yet still records the boundary; a later shrink
    that does have work produces an ack carrying a Commands child."""
    factory, client = eas
    _deliver(factory, "fresh", days_old=0.5)
    midweek = _deliver(factory, "midweek", days_old=4)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    # Unbounded from-scratch (FilterType 0): both items are held.
    key = await _prime_and_load(eas_client, fid)

    # Apply FilterType 3 mid-stream — both items are in-window, so nothing ages.
    quiet = await eas_client.sync_poll(fid, key, filter_type=3, body_type=1)
    assert quiet is None  # quiet: no Commands-less Collection block emitted
    assert _cached_options(factory, fid).get("window_start") == "20260608T000000Z"

    # A shrink that DOES have work: the ack carries a Commands child (SoftDelete).
    acked = await eas_client.sync(fid, key, filter_type=1, body_type=1)
    assert _soft_deleted(acked) == {midweek}
    assert _commands(acked) is not None


async def test_pending_aging_acks_but_no_filter_stays_quiet(eas: Fixture, clock: _Clock) -> None:
    """A command-free poll with pending aging returns a full ack; the same poll
    with no filter engaged returns the empty response."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    old = _deliver(factory, "old", days_old=20)
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # No filter: a command-free poll with no changes is the empty response.
    key = await _prime_and_load(eas_client, fid)
    assert await eas_client.sync_poll(fid, key) is None

    # Engage FilterType 3: the pending aging turns the next command-free poll
    # into a full ack (SoftDelete of the out-of-window item).
    acked = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert _soft_deleted(acked) == {old}


# --------------------------------------------------------------------------- #
# watermark-0 + GetChanges=0 skips
# --------------------------------------------------------------------------- #


async def test_watermark_zero_emits_no_softdeletes_and_initializes_cursor(
    eas: Fixture, clock: _Clock
) -> None:
    """The from-scratch (watermark-0) sync emits no SoftDeletes and initializes
    the window cursor to the cutoff."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    _deliver(factory, "old", days_old=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    loaded = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    # In-window content only; never a SoftDelete at watermark 0.
    assert _soft_deleted(loaded) == set()
    assert _cached_options(factory, fid).get("window_start") == "20260608T000000Z"


async def test_watermark_zero_quiet_from_scratch_still_initializes_cursor(
    eas: Fixture, clock: _Clock
) -> None:
    """A from-scratch sync whose in-window set is empty still initializes the
    cursor while going quiet (all mail is out of the 1-day window)."""
    factory, client = eas
    _deliver(factory, "old", days_old=40)
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync_poll(fid, key, filter_type=1, body_type=1)
    assert result is None  # everything out of window -> quiet, no content
    cutoff = filter_cutoff(1, NOW)
    assert cutoff is not None
    assert _cached_options(factory, fid).get("window_start") == cutoff.strftime("%Y%m%dT%H%M%SZ")


async def test_get_changes_zero_suppresses_synthetics(eas: Fixture, clock: _Clock) -> None:
    """GetChanges=0 suppresses the boundary synthetics: the client asked for none
    of the server's changes, so no SoftDelete is emitted and the cursor is left
    where it was."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    _deliver(factory, "old", days_old=20)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid)
    before = _cached_options(factory, fid)

    # Shrink to FilterType 3 but with GetChanges=0: no synthetics, cursor unmoved.
    result = await _sync_get_changes_zero(eas_client, fid, key, filter_type=3)
    assert _soft_deleted(result) == set()
    assert _cached_options(factory, fid).get("window_start") == before.get("window_start")


async def _all_pages(
    eas_client: EasClient, fid: str, key: str, tag: str, *, filter_type: int, window_size: int
) -> tuple[list[str], int]:
    """Follow MoreAvailable from ``key`` and return every ServerId sent under ``tag`` (Add or
    SoftDelete) in order, and the number of pages."""
    sent: list[str] = []
    pages = 0
    while pages < 10:
        page = await eas_client.sync_poll(
            fid, key, filter_type=filter_type, body_type=1, window_size=window_size
        )
        if page is None:
            break
        pages += 1
        sent += _added_ids(page) if tag == "Add" else sorted(_soft_deleted(page))
        key = _text(page, "SyncKey")
        if not _has_more(page):
            break
    return sent, pages


async def test_widen_pages_through_a_run_of_equal_dates_without_skipping_any(
    eas: Fixture, clock: _Clock
) -> None:
    """Widening 3 -> 0 backfills in pages. 26 older messages share one received instant and a page
    holds 25: the page boundary falls inside the run, and the one not yet sent is still Added."""
    factory, client = eas
    old = [_deliver(factory, f"old{n}", days_old=20) for n in range(26)]
    with session_scope(factory) as session:
        for item in session.scalars(select(Item).where(Item.subject.like("old%"))):
            item.date_received = NOW - timedelta(days=20)
    _deliver(factory, "recent", days_old=2)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    added, pages = await _all_pages(eas_client, fid, key, "Add", filter_type=0, window_size=25)
    assert sorted(added) == sorted(old)  # all 26, each once
    assert pages == 2


def _unreadable(subject: str) -> Callable[..., Element]:
    """The reader of the items, but failing for those whose subject begins so."""
    reader = sync_module.serialize_for_request

    def reading(data_class: DataClass, item: Item, *rest: Any) -> Element:
        if item.subject.startswith(subject):
            raise ValueError(subject)
        return reader(data_class, item, *rest)

    return reading


async def test_widen_passes_over_messages_that_cannot_be_read(
    eas: Fixture, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve of one instant in pages of five, and three older ones behind them. A page left out
    whole is read again for ever by a next page that only knows what the phone holds."""
    factory, client = eas
    old = [_deliver(factory, f"old{n}", days_old=21 + n) for n in range(3)]
    for n in range(12):
        _deliver(factory, f"odd{n}", days_old=20)
    _deliver(factory, "recent", days_old=2)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    monkeypatch.setattr(sync_module, "serialize_for_request", _unreadable("odd"))
    added, pages = await _all_pages(eas_client, fid, key, "Add", filter_type=0, window_size=5)
    assert (added, pages) == (old, 3)
    assert "unread" not in _cached_options(factory, fid)  # (kept while it went on)


async def test_a_message_passed_over_once_is_not_passed_over_for_ever(
    eas: Fixture, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The phone goes back to two weeks of mail and to all of it again. By then the message that
    could not be read can be, and the one that was still to come the first time is deleted."""
    factory, client = eas
    for n, subject in enumerate(("odd", "older")):
        _deliver(factory, subject, days_old=20 + n)
    _deliver(factory, "recent", days_old=2)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)

    async def poll(filter_type: int) -> Element | None:
        return await eas_client.sync_poll(
            fid, key, filter_type=filter_type, body_type=1, window_size=1
        )

    with monkeypatch.context() as broken:
        broken.setattr(sync_module, "serialize_for_request", _unreadable("odd"))
        page = await poll(0)
    assert page is not None and (_added_ids(page), _has_more(page)) == ([], True)
    key = _text(page, "SyncKey")
    with session_scope(factory) as session:
        older = session.scalar(select(Item).where(Item.subject == "older"))
        assert older is not None
        delete_item(session, older)
    for filter_type in (0, 3):
        page = await poll(filter_type)
        key = _text(page, "SyncKey") if page is not None else key
    added, _pages = await _all_pages(eas_client, fid, key, "Add", filter_type=0, window_size=5)
    with session_scope(factory) as session:
        assert added == [str(session.scalar(select(Item.mid).where(Item.subject == "odd")))]


async def test_shrink_pages_through_a_run_of_equal_dates_without_skipping_any(
    eas: Fixture, clock: _Clock
) -> None:
    """The narrowing side of the same hole: 26 messages leave the window at one instant, 25 to a
    page."""
    factory, client = eas
    old = [_deliver(factory, f"old{n}", days_old=20) for n in range(26)]
    with session_scope(factory) as session:
        for item in session.scalars(select(Item).where(Item.subject.like("old%"))):
            item.date_received = NOW - timedelta(days=20)
    _deliver(factory, "recent", days_old=2)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid)
    gone, pages = await _all_pages(
        eas_client, fid, key, "SoftDelete", filter_type=3, window_size=25
    )
    assert sorted(gone) == sorted(old)
    assert pages == 2


async def test_replay_after_enabling_a_filter_resends_the_softdeletes(
    eas: Fixture, clock: _Clock
) -> None:
    """0 -> 3 and the response is lost: the device presents its old key again and is sent the same
    SoftDeletes (the cursor that said "nothing was out of the window" must outlive the ack)."""
    factory, client = eas
    _deliver(factory, "old10", days_old=10)
    _deliver(factory, "old20", days_old=20)
    _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid)
    first = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert len(_soft_deleted(first)) == 2
    replay = await eas_client.sync_poll(fid, key, filter_type=3, body_type=1)
    assert replay is not None
    assert _soft_deleted(replay) == _soft_deleted(first)
    # The replay's own response acknowledged, the window is settled and quiet.
    assert await eas_client.sync_poll(fid, _text(replay, "SyncKey"), filter_type=3) is None


async def test_replay_after_disabling_a_filter_resends_the_adds(
    eas: Fixture, clock: _Clock
) -> None:
    """3 -> 0 and the response is lost: the same Adds again. The ack that drains the backfill
    deletes the cursor, and the one of the key before it with it."""
    factory, client = eas
    _deliver(factory, "old10", days_old=10)
    _deliver(factory, "old20", days_old=20)
    _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    first = await eas_client.sync(fid, key, filter_type=0, body_type=1)
    assert len(_added_ids(first)) == 2
    replay = await eas_client.sync_poll(fid, key, filter_type=0, body_type=1)
    assert replay is not None
    assert sorted(_added_ids(replay)) == sorted(_added_ids(first))
    assert await eas_client.sync_poll(fid, _text(replay, "SyncKey"), filter_type=0) is None


async def test_a_page_full_of_delta_changes_still_says_backfill_is_owed(
    eas: Fixture, clock: _Clock
) -> None:
    """3 -> 0 with a page that the new mail alone fills: the older mail the widen owes is not in
    it, so the response says MoreAvailable, and the poll after it brings the older mail."""
    factory, client = eas
    old = _deliver(factory, "old", days_old=20)
    _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    fresh = {_deliver(factory, "new1", days_old=0.1), _deliver(factory, "new2", days_old=0.1)}
    page = await eas_client.sync(fid, key, filter_type=0, body_type=1, window_size=2)
    assert set(_added_ids(page)) == fresh
    assert _has_more(page)
    rest = await eas_client.sync(fid, _text(page, "SyncKey"), filter_type=0, body_type=1)
    assert _added_ids(rest) == [old]
    assert not _has_more(rest)


async def test_a_page_full_of_delta_changes_with_nothing_owed_has_no_more(
    eas: Fixture, clock: _Clock
) -> None:
    """The same full page without a window movement behind it: no MoreAvailable."""
    factory, client = eas
    _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    _deliver(factory, "new1", days_old=0.1)
    _deliver(factory, "new2", days_old=0.1)
    page = await eas_client.sync(fid, key, filter_type=3, body_type=1, window_size=2)
    assert len(_added_ids(page)) == 2
    assert not _has_more(page)


# --------------------------------------------------------------------------- #
# a device model: follow every page to the end, compare with a fresh sync
# --------------------------------------------------------------------------- #


class _Device:
    """What a phone holds: the ServerIds of every Add, less those of every Delete or SoftDelete,
    with a count of each command so that "exactly once" can be asserted."""

    def __init__(self, held: set[str]) -> None:
        self.held = set(held)
        self.adds: Counter[str] = Counter()
        self.removals: Counter[str] = Counter()

    def apply(self, page: Element | None) -> int:
        """Apply a page's commands; returns how many it carried."""
        commands = _commands(page)
        if commands is None:
            return 0
        for cmd in commands.children:
            server_id = _text(cmd, "ServerId")
            if cmd.tag == "Add":
                self.held.add(server_id)
                self.adds[server_id] += 1
            elif cmd.tag in ("SoftDelete", "Delete"):
                self.held.discard(server_id)
                self.removals[server_id] += 1
        return len(commands.children)


async def _follow(
    device: _Device,
    eas_client: EasClient,
    fid: str,
    key: str,
    *,
    filter_type: int,
    window_size: int,
    first: Element | None = None,
) -> str:
    """Follow MoreAvailable to the end (``first`` is a page already received, else poll from
    ``key``); every page holds at most ``window_size`` commands. Returns the last SyncKey."""
    page = first
    for _ in range(40):
        if page is None:
            page = await eas_client.sync_poll(
                fid, key, filter_type=filter_type, body_type=1, window_size=window_size
            )
        if page is None:
            return key
        assert device.apply(page) <= window_size
        key = _text(page, "SyncKey")
        if not _has_more(page):
            return key
        page = None
    raise AssertionError("MoreAvailable never ended")


async def _assert_converged(
    device: _Device,
    client: TestClient,
    eas_client: EasClient,
    fid: str,
    key: str,
    *,
    filter_type: int,
    window_size: int,
) -> None:
    """The device holds what a fresh device syncing under ``filter_type`` is given, and the next
    poll is quiet."""
    fresh = _Device(set())
    other = EasClient(client, username="alice@example.com", password="pw", device_id="FreshDev")
    start = _text(await other.sync(fid, "0"), "SyncKey")
    await _follow(fresh, other, fid, start, filter_type=filter_type, window_size=512)
    assert device.held == fresh.held
    quiet = await eas_client.sync_poll(
        fid, key, filter_type=filter_type, body_type=1, window_size=window_size
    )
    assert quiet is None or (_commands(quiet) is None and not _has_more(quiet))


@pytest.mark.parametrize("arrivals", [24, 25, 26])
async def test_a_lost_widen_response_still_owes_its_adds_when_new_mail_fills_the_retry_page(
    eas: Fixture, clock: _Clock, arrivals: int
) -> None:
    """3 -> 0 and the response is lost; ``arrivals`` messages come in; the device presents the old
    key again with WindowSize 25. At 25 and 26 the new mail alone fills the page, and the Adds the
    widen owes used to be forgotten (the lost response had moved the cursor to the new cutoff)."""
    factory, client = eas
    old = [_deliver(factory, f"old{n}", days_old=10 + n) for n in range(3)]
    recent = _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    device = _Device({recent})
    lost = await eas_client.sync(fid, key, filter_type=0, body_type=1, window_size=25)
    assert set(_added_ids(lost)) == set(old)  # (the response the device never got)
    new = [_deliver(factory, f"new{n}", days_old=0.1) for n in range(arrivals)]
    end = await _follow(device, eas_client, fid, key, filter_type=0, window_size=25)
    assert all(device.adds[mid] == 1 for mid in old + new)
    assert not device.removals
    await _assert_converged(device, client, eas_client, fid, end, filter_type=0, window_size=25)


@pytest.mark.parametrize("arrivals", [24, 25, 26])
async def test_a_lost_narrow_response_still_owes_its_softdeletes_when_new_mail_fills_the_page(
    eas: Fixture, clock: _Clock, arrivals: int
) -> None:
    """0 -> 3, the same, for the SoftDeletes the narrowing owes."""
    factory, client = eas
    old = [_deliver(factory, f"old{n}", days_old=10 + n) for n in range(3)]
    recent = _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid)
    device = _Device(set(old) | {recent})
    lost = await eas_client.sync(fid, key, filter_type=3, body_type=1, window_size=25)
    assert _soft_deleted(lost) == set(old)
    new = [_deliver(factory, f"new{n}", days_old=0.1) for n in range(arrivals)]
    end = await _follow(device, eas_client, fid, key, filter_type=3, window_size=25)
    assert all(device.removals[mid] == 1 for mid in old)
    assert all(device.adds[mid] == 1 for mid in new)
    await _assert_converged(device, client, eas_client, fid, end, filter_type=3, window_size=25)


def _seed_old_and_recent(
    factory: sessionmaker[Session], *, tied: bool
) -> tuple[list[str], list[str]]:
    """Seven messages older than the FilterType 3 window (one received instant when ``tied``, else
    a day apart) and two inside it."""
    old = [_deliver(factory, f"old{n}", days_old=10 + (0 if tied else n)) for n in range(7)]
    recent = [_deliver(factory, f"recent{n}", days_old=1 + n * 0.1) for n in range(2)]
    return old, recent


@pytest.mark.parametrize("tied", [False, True], ids=["distinct", "tied"])
@pytest.mark.parametrize("pages", [1, 2])
async def test_narrowing_then_widening_again_mid_paging_restores_what_was_dropped(
    eas: Fixture, clock: _Clock, tied: bool, pages: int
) -> None:
    """0 -> 3 with WindowSize 2, then back to 0 after ``pages`` pages of SoftDeletes: the device
    must end up holding every message again. The message the narrowing pager stopped at (and, in a
    run of equal dates, the whole run) was sent as a SoftDelete and the widening read only what
    lay below that cursor."""
    factory, client = eas
    old, recent = _seed_old_and_recent(factory, tied=tied)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid)
    device = _Device(set(old) | set(recent))
    for _ in range(pages):
        page = await eas_client.sync(fid, key, filter_type=3, body_type=1, window_size=2)
        assert device.apply(page) == 2
        assert _has_more(page)
        key = _text(page, "SyncKey")
    dropped = {mid for mid, count in device.removals.items() if count}
    end = await _follow(device, eas_client, fid, key, filter_type=0, window_size=2)
    assert device.held == set(old) | set(recent)
    assert all(device.adds[mid] == 1 for mid in dropped)  # each one back exactly once
    assert all(device.adds[mid] == 0 for mid in set(old) - dropped)  # and no other Add
    assert all(device.removals[mid] <= 1 for mid in old)
    await _assert_converged(device, client, eas_client, fid, end, filter_type=0, window_size=2)


@pytest.mark.parametrize("tied", [False, True], ids=["distinct", "tied"])
@pytest.mark.parametrize("pages", [1, 2])
async def test_widening_then_narrowing_again_mid_paging_drops_what_was_added(
    eas: Fixture, clock: _Clock, tied: bool, pages: int
) -> None:
    """3 -> 0 with WindowSize 2, then back to 3 after ``pages`` pages of Adds: what the widening
    pager had already sent (the oldest of its last page, the whole run of equal dates) is
    SoftDeleted again, each exactly once."""
    factory, client = eas
    old, recent = _seed_old_and_recent(factory, tied=tied)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    device = _Device(set(recent))
    for _ in range(pages):
        page = await eas_client.sync(fid, key, filter_type=0, body_type=1, window_size=2)
        assert device.apply(page) == 2
        assert _has_more(page)
        key = _text(page, "SyncKey")
    added = {mid for mid, count in device.adds.items() if count}
    end = await _follow(device, eas_client, fid, key, filter_type=3, window_size=2)
    assert device.held == set(recent)
    assert all(device.removals[mid] == 1 for mid in added)
    assert all(device.removals[mid] == 0 for mid in set(old) - added)
    await _assert_converged(device, client, eas_client, fid, end, filter_type=3, window_size=2)


async def _widen_then_narrow_after_a_delta_add(
    eas: Fixture, *, touched_days: int, untrack: bool = False
) -> tuple[_Device, EasClient, TestClient, str, str, str, set[str]]:
    """Messages 9..40 days old (delivered oldest first, as mail arrives) and one from yesterday;
    the phone holds the recent one at FilterType 3. The ``touched_days``-old message is edited and
    the phone widens to 0 with WindowSize 25 (the first page: that message as an Add, its change
    being a delta entry, plus 24 backfill Adds), then, before the next page, narrows back to 3
    and follows MoreAvailable to the end."""
    factory, client = eas
    for days in range(40, 8, -1):
        _deliver(factory, f"m{days}", days_old=days)
    recent = _deliver(factory, "recent", days_old=1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = await _prime_and_load(eas_client, fid, filter_type=3)
    device = _Device({recent})
    _touch(factory, f"m{touched_days}")
    page = await eas_client.sync(fid, key, filter_type=0, body_type=1, window_size=25)
    assert device.apply(page) == 25
    assert _has_more(page)
    if untrack:
        with session_scope(factory) as session:
            session.execute(update(SyncState).values(held_tracked=False))
    end = await _follow(
        device, eas_client, fid, _text(page, "SyncKey"), filter_type=3, window_size=25
    )
    return device, eas_client, client, fid, end, recent, set(device.adds)


@pytest.mark.parametrize("touched_days", [40, 38, 33, 12], ids=lambda days: f"{days}d")
async def test_narrowing_mid_paging_drops_a_message_the_widening_sent_as_a_changed_add(
    eas: Fixture, clock: _Clock, touched_days: int
) -> None:
    """3 -> 0 (WindowSize 25), then 3 again before the next page. The edited message came on the
    first page as an Add (a delta Change the device could not hold, upgraded) and may be older than
    where the backfill reached (the 12-day one is inside that range and always worked): the
    narrowing must still SoftDelete it, like every other message the widening sent, each once."""
    (
        device,
        eas_client,
        client,
        fid,
        end,
        recent,
        added,
    ) = await _widen_then_narrow_after_a_delta_add(eas, touched_days=touched_days)
    assert len(added) == 25
    assert device.held == {recent}
    assert all(device.adds[mid] == 1 and device.removals[mid] == 1 for mid in added)
    await _assert_converged(device, client, eas_client, fid, end, filter_type=3, window_size=25)


async def test_narrowing_mid_paging_of_an_untracked_collection_still_pages_and_settles(
    eas: Fixture, clock: _Clock
) -> None:
    """A collection whose held record was lost is seeded again and keeps the boundary floor (no
    better, no worse than before): pages stay within WindowSize, nothing is sent twice and the
    next poll is quiet."""
    (
        device,
        eas_client,
        client,
        fid,
        end,
        recent,
        added,
    ) = await _widen_then_narrow_after_a_delta_add(eas, touched_days=12, untrack=True)
    assert all(count <= 1 for count in device.removals.values())
    quiet = await eas_client.sync_poll(fid, end, filter_type=3, body_type=1, window_size=25)
    assert quiet is None or (_commands(quiet) is None and not _has_more(quiet))
