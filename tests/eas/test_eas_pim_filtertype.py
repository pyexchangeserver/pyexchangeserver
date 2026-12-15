"""Calendar (FilterType 4-7) and Tasks (FilterType 8) sync windows ([MS-ASCMD] 2.2.3.68.2).

B16-A1. The email window is a floor on date received; a Calendar window is when an appointment
ENDS (a series: when its last occurrence ends, never for one without an end) and the Tasks window
is "incomplete only". Both ride the engine email already had -- the window cursor and the
SoftDelete / backfill boundary engine -- so a window that narrows SoftDeletes what leaves it, one
that widens (or is switched off) re-Adds what it hid, and a client that starts from scratch is sent
the members alone.

The clock is frozen through ``sync._now`` (as in ``test_eas_softdelete``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.recurrence import DAILY, WEEKLY, Recurrence
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sync as sync_module
from pyexchangeserver.eas.syncwindow import (
    calendar_cutoff,
    filter_in_domain,
    pim_window,
)
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import EXCEPTIONS_KEY, RECURRENCE_KEY
from pyexchangeserver.occurrences import ends_at
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    SyncState,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    touch_item,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

#: Monday 2026-06-15 noon: the frozen "now". FilterType 4 -> 2026-06-01, 5 -> 2026-05-15,
#: 6 -> 2026-03-15, 7 -> 2025-12-15 (UTC midnights).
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


def _compact(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _add_item(
    factory: sessionmaker[Session],
    role: SpecialFolder,
    message_class: str,
    subject: str,
    props: dict[str, str],
) -> str:
    """Store an item straight into a folder; returns its ServerId."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            date_received=NOW,
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )
        return str(item.mid)


def _appt(
    factory: sessionmaker[Session],
    subject: str,
    start: datetime,
    end: datetime | None = None,
    *,
    recurrence: Recurrence | None = None,
    exceptions: dict[str, dict[str, object]] | None = None,
    all_day: bool = False,
) -> str:
    props = {
        "eas:Calendar:StartTime": _compact(start),
        "eas:Calendar:EndTime": _compact(end or start + timedelta(hours=1)),
        "eas:Calendar:BusyStatus": "2",
        "eas:Calendar:UID": f"uid-{subject}",
    }
    if all_day:
        props["eas:Calendar:AllDayEvent"] = "1"
    if recurrence is not None:
        props[RECURRENCE_KEY] = recurrence.to_json()
    if exceptions is not None:
        props[EXCEPTIONS_KEY] = json.dumps(exceptions)
    return _add_item(factory, SpecialFolder.CALENDAR, "IPM.Appointment", subject, props)


def _task(factory: sessionmaker[Session], subject: str, *, complete: bool) -> str:
    return _add_item(
        factory,
        SpecialFolder.TASKS,
        "IPM.Task",
        subject,
        {"eas:Tasks:Complete": "1" if complete else "0"},
    )


def _subjects_by_mid(factory: sessionmaker[Session]) -> dict[str, str]:
    with session_scope(factory) as session:
        return {str(item.mid): item.subject for item in session.scalars(select(Item))}


def _estimate(result: Element | None) -> str:
    assert result is not None
    collection = result.find("Collection")
    assert collection is not None
    return _text(collection, "Estimate")


def _commands(collection: Element | None) -> Element | None:
    return collection.find("Commands") if collection is not None else None


def _ids(collection: Element | None, tag: str) -> list[str]:
    commands = _commands(collection)
    if commands is None:
        return []
    return [_text(cmd, "ServerId") for cmd in commands.children if cmd.tag == tag]


def _named(factory: sessionmaker[Session], collection: Element | None, tag: str) -> set[str]:
    names = _subjects_by_mid(factory)
    return {names[mid] for mid in _ids(collection, tag)}


def _has_more(collection: Element | None) -> bool:
    return collection is not None and collection.find("MoreAvailable") is not None


async def _load(
    eas_client: EasClient, fid: str, *, filter_type: int | None, window_size: int | None = None
) -> tuple[str, Element | None]:
    """Prime, then run the from-scratch content sync; return (SyncKey, that Collection). An empty
    collection answers with no body at all and keeps the key it was given."""
    key = _text(await eas_client.sync(fid, "0", filter_type=filter_type), "SyncKey")
    loaded = await eas_client.sync_poll(
        fid, key, filter_type=filter_type, window_size=window_size, body_type=1
    )
    return (_text(loaded, "SyncKey") if loaded is not None else key), loaded


def _cached_options(factory: sessionmaker[Session], collection_id: str) -> dict[str, object]:
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == collection_id))
        if state is None or state.cached_options is None:
            return {}
        loaded = json.loads(state.cached_options)
        assert isinstance(loaded, dict)
        return loaded


def _seed_calendar(factory: sessionmaker[Session]) -> None:
    """One appointment for every way of being in or out of a window at NOW (see NOW)."""
    d = datetime
    _appt(factory, "ended 05-01", d(2026, 5, 1, 9, tzinfo=UTC))  # out at 4 and 5, in at 6
    _appt(factory, "ended 05-20", d(2026, 5, 20, 9, tzinfo=UTC))  # out at 4, in at 5
    _appt(factory, "ended 06-10", d(2026, 6, 10, 9, tzinfo=UTC))  # in at 4
    _appt(factory, "next month", d(2026, 7, 1, 9, tzinfo=UTC))  # future: always in
    _appt(  # a series with no end: always in
        factory,
        "forever",
        d(2026, 1, 5, 9, tzinfo=UTC),
        recurrence=Recurrence(type=WEEKLY, day_of_week=2),
    )
    _appt(  # last occurrence 2026-02-02: out at 4, 5, 6, in at 7
        factory,
        "series ended february",
        d(2026, 1, 5, 9, tzinfo=UTC),
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, until="20260203T000000Z"),
    )
    _appt(  # last occurrence 2026-06-08, inside the 4 window
        factory,
        "series ends in window",
        d(2026, 5, 4, 9, tzinfo=UTC),
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, until="20260609T000000Z"),
    )
    _appt(  # five days from 05-01: ended 05-05
        factory,
        "five day count",
        d(2026, 5, 1, 9, tzinfo=UTC),
        recurrence=Recurrence(type=DAILY, occurrences=5),
    )
    _appt(  # the same, but its last occurrence was moved to 06-12
        factory,
        "five day count moved",
        d(2026, 5, 1, 9, tzinfo=UTC),
        recurrence=Recurrence(type=DAILY, occurrences=5),
        exceptions={"20260505T090000Z": {"StartTime": "20260612T090000Z"}},
    )
    _appt(  # the day ends at 06-01 00:00 exactly: on the window's edge, in at 4
        factory,
        "all day 05-31",
        d(2026, 5, 31, tzinfo=UTC),
        d(2026, 6, 1, tzinfo=UTC),
        all_day=True,
    )


ALL_CALENDAR = {
    "ended 05-01",
    "ended 05-20",
    "ended 06-10",
    "next month",
    "forever",
    "series ended february",
    "series ends in window",
    "five day count",
    "five day count moved",
    "all day 05-31",
}
IN_AT_4 = {
    "ended 06-10",
    "next month",
    "forever",
    "series ends in window",
    "five day count moved",
    "all day 05-31",
}
IN_AT_5 = IN_AT_4 | {"ended 05-20"}
IN_AT_6 = IN_AT_5 | {"ended 05-01", "five day count"}
IN_AT_7 = ALL_CALENDAR


# --------------------------------------------------------------------------- #
# the pure parts: cutoffs, domains, when an appointment is over
# --------------------------------------------------------------------------- #


def test_calendar_cutoffs_are_day_floored_windows_back_from_now() -> None:
    """2 weeks, then calendar months (the day clamped), at UTC midnight; no window otherwise."""
    assert calendar_cutoff(4, NOW) == datetime(2026, 6, 1, tzinfo=UTC)
    assert calendar_cutoff(5, NOW) == datetime(2026, 5, 15, tzinfo=UTC)
    assert calendar_cutoff(6, NOW) == datetime(2026, 3, 15, tzinfo=UTC)
    assert calendar_cutoff(7, NOW) == datetime(2025, 12, 15, tzinfo=UTC)
    for none in (0, 1, 2, 3, 8, 9):
        assert calendar_cutoff(none, NOW) is None, none


def test_calendar_month_windows_clamp_the_day_and_wrap_the_year() -> None:
    assert calendar_cutoff(5, datetime(2026, 3, 31, 8, tzinfo=UTC)) == datetime(
        2026, 2, 28, tzinfo=UTC
    )
    assert calendar_cutoff(5, datetime(2026, 1, 15, 8, tzinfo=UTC)) == datetime(
        2025, 12, 15, tzinfo=UTC
    )
    assert calendar_cutoff(7, datetime(2026, 8, 31, 23, 59, tzinfo=UTC)) == datetime(
        2026, 2, 28, tzinfo=UTC
    )


def test_filter_domain_follows_the_spec_tables() -> None:
    """[MS-ASCMD] 2.2.3.68.1/2: email 0-5, calendar 0 and 4-7, tasks 0 and 8; contacts any."""
    assert [v for v in range(9) if filter_in_domain("IPF.Note", v)] == [0, 1, 2, 3, 4, 5]
    assert [v for v in range(9) if filter_in_domain("IPF.Appointment", v)] == [0, 4, 5, 6, 7]
    assert [v for v in range(9) if filter_in_domain("IPF.Task", v)] == [0, 8]
    assert all(filter_in_domain("IPF.Contact", v) for v in range(9))


def test_pim_window_none_for_classes_without_one_and_off_for_unsupported_values() -> None:
    assert pim_window("IPF.Note", 5, NOW) is None
    assert pim_window("IPF.Contact", 5, NOW) is None
    for ft in (0, 1, 2, 3, 8):
        window = pim_window("IPF.Appointment", ft, NOW)
        assert window is not None and window.cutoff is None
    for ft in (0, 1, 4, 7):
        window = pim_window("IPF.Task", ft, NOW)
        assert window is not None and window.cutoff is None
    task_window = pim_window("IPF.Task", 8, NOW)
    assert task_window is not None and task_window.cutoff is not None


async def test_ends_at(eas: Fixture) -> None:
    """A one-off ends where it ends; a series where its last LIVE occurrence does (a moved one at
    its new end); one that never ends, or whose pattern cannot be read, never does."""
    factory, _client_unused = eas
    _seed_calendar(factory)
    undated = _add_item(factory, SpecialFolder.CALENDAR, "IPM.Appointment", "no times", {})
    broken = _add_item(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        "broken pattern",
        {
            "eas:Calendar:StartTime": "20260101T090000Z",
            "eas:Calendar:EndTime": "20260101T100000Z",
            RECURRENCE_KEY: "{not json",
        },
    )
    names = _subjects_by_mid(factory)
    with session_scope(factory) as session:
        ends = {
            names[str(item.mid)]: ends_at(item)
            for item in session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
        }
    d = datetime
    assert ends["ended 05-01"] == d(2026, 5, 1, 10, tzinfo=UTC)
    assert ends["forever"] is None
    assert ends["series ended february"] == d(2026, 2, 2, 10, tzinfo=UTC)
    assert ends["five day count"] == d(2026, 5, 5, 10, tzinfo=UTC)
    assert ends["five day count moved"] == d(2026, 6, 12, 10, tzinfo=UTC)
    assert ends["all day 05-31"] == d(2026, 6, 1, tzinfo=UTC)
    # An appointment with no times is placed where it was created (stored_times), never in the
    # clock's future; a series whose pattern cannot be read is never over.
    created = ends["no times"]
    assert created is not None and abs(created - datetime.now(UTC)) < timedelta(days=1)
    assert ends["broken pattern"] is None
    assert {undated, broken} <= set(names)


# --------------------------------------------------------------------------- #
# Calendar: a client starting from scratch
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("filter_type", "expected"),
    [(0, ALL_CALENDAR), (4, IN_AT_4), (5, IN_AT_5), (6, IN_AT_6), (7, IN_AT_7)],
)
async def test_calendar_from_scratch_is_sent_the_window_only(
    eas: Fixture, clock: _Clock, filter_type: int, expected: set[str]
) -> None:
    """[MS-ASCMD] 2.2.3.68.2: items that end inside the window or later (a future one; a series
    with an occurrence in or after it; one with no end) are sent, the rest are not."""
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    _key, loaded = await _load(_client(client), fid, filter_type=filter_type)
    assert _named(factory, loaded, "Add") == expected
    assert _ids(loaded, "SoftDelete") == []


async def test_calendar_window_edge_is_inclusive(eas: Fixture, clock: _Clock) -> None:
    """An appointment ending exactly at the cutoff is in; a second before it, out."""
    factory, client = eas
    cutoff = datetime(2026, 6, 1, tzinfo=UTC)
    _appt(factory, "ends on the edge", cutoff - timedelta(hours=1), cutoff)
    _appt(factory, "ends just before", cutoff - timedelta(hours=1), cutoff - timedelta(seconds=1))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    _key, loaded = await _load(_client(client), fid, filter_type=4)
    assert _named(factory, loaded, "Add") == {"ends on the edge"}


async def test_calendar_filter_types_without_a_window_send_everything(
    eas: Fixture, clock: _Clock
) -> None:
    """1-3 and 8 are not calendar windows (2.2.3.68.2): accepted, cached, nothing is held back."""
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    for filter_type in (1, 2, 3, 8):
        _key, loaded = await _load(_client(client), fid, filter_type=filter_type)
        assert loaded is not None and _text(loaded, "Status") == "1"
        assert _named(factory, loaded, "Add") == ALL_CALENDAR, filter_type
    assert _cached_options(factory, fid).get("filter_type") == 8


# --------------------------------------------------------------------------- #
# Calendar: a window that changes under a client that holds items
# --------------------------------------------------------------------------- #


async def test_narrowing_the_window_soft_deletes_what_leaves_it(
    eas: Fixture, clock: _Clock
) -> None:
    """The MSASCMD_S19_TC49 flow: a client holding everything (FilterType 0) changes to 4 on its
    current SyncKey and is told to drop exactly the appointments the window no longer holds."""
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    assert _named(factory, loaded, "Add") == ALL_CALENDAR

    narrowed = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _named(factory, narrowed, "SoftDelete") == ALL_CALENDAR - IN_AT_4
    assert _ids(narrowed, "Add") == [] and _ids(narrowed, "Change") == []
    assert not _has_more(narrowed)

    # Settled: the next poll says nothing.
    new_key = _text(narrowed, "SyncKey")
    assert await eas_client.sync_poll(fid, new_key, filter_type=4, body_type=1) is None


async def test_a_filter_cached_before_the_window_existed_is_applied_on_the_next_sync(
    eas: Fixture, clock: _Clock
) -> None:
    """The iPhone's state when this ships: FilterType 5 cached for the collection (it was
    persisted and ignored), no window cursor. Its next Sync -- here with no Options at all -- drops
    what the window it asked for never held."""
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    assert _named(factory, loaded, "Add") == ALL_CALENDAR
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None
        state.cached_options = json.dumps({"filter_type": 5})
    polled = await eas_client.sync(fid, key)  # no Options block at all: the cached value rules
    assert _named(factory, polled, "SoftDelete") == ALL_CALENDAR - IN_AT_5
    assert _cached_options(factory, fid).get("window_start") == "20260515T000000Z"


async def test_s19_tc49_counts_agree(eas: Fixture, clock: _Clock) -> None:
    """MSASCMD_S19_TC49 R3967, request for request: two appointments added the way a 16.1 test
    client adds them (a Location in airsyncbase form, no UID), 16 and 10 days old; FilterType 4 on
    the current SyncKey SoftDeletes what the window no longer holds; and that count is what the
    window removes from a from-scratch sync (Adds at 0 minus Adds at 4)."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)

    async def add(subject: str, days_ago: int, client_id: str) -> str:
        start = NOW - timedelta(days=days_ago)
        primed = _text(await eas_client.sync(fid, "0"), "SyncKey")
        app = Element("AirSync", "ApplicationData")
        app.add(Element("Calendar", "Subject", text=subject))
        location = app.add(Element("AirSyncBase", "Location"))
        location.add(Element("AirSyncBase", "LocationUri", text="Room 1"))
        app.add(Element("Calendar", "StartTime", text=_compact(start)))
        app.add(Element("Calendar", "EndTime", text=_compact(start + timedelta(hours=1))))
        added = await eas_client.sync_add(fid, primed, client_id, app)
        responses = added.find("Responses")
        assert responses is not None
        add_response = responses.find("Add")
        assert add_response is not None and _text(add_response, "Status") == "1"
        return _text(added, "SyncKey")

    await add("sixteen days ago", 16, "c16")
    key = await add("ten days ago", 10, "c10")

    soft_deleted = await eas_client.sync(fid, key, filter_type=4)
    filtered_out = len(_ids(soft_deleted, "SoftDelete"))
    assert filtered_out == 1
    assert _named(factory, soft_deleted, "SoftDelete") == {"sixteen days ago"}

    _key0, all_items = await _load(eas_client, fid, filter_type=0)
    _key4, filtered_in = await _load(eas_client, fid, filter_type=4)
    assert len(_ids(all_items, "Add")) - len(_ids(filtered_in, "Add")) == filtered_out


async def test_widening_the_window_adds_what_it_hid(eas: Fixture, clock: _Clock) -> None:
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)
    assert _named(factory, loaded, "Add") == IN_AT_4

    widened = await eas_client.sync(fid, key, filter_type=5, body_type=1)
    assert _named(factory, widened, "Add") == IN_AT_5 - IN_AT_4
    assert _ids(widened, "SoftDelete") == []

    wider = await eas_client.sync(fid, _text(widened, "SyncKey"), filter_type=7, body_type=1)
    assert _named(factory, wider, "Add") == IN_AT_7 - IN_AT_5


async def test_switching_the_window_off_adds_everything_it_hid(eas: Fixture, clock: _Clock) -> None:
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=4)
    off = await eas_client.sync(fid, key, filter_type=0, body_type=1)
    assert _named(factory, off, "Add") == ALL_CALENDAR - IN_AT_4
    assert "window_start" not in _cached_options(factory, fid)


async def test_a_new_sync_key_zero_with_another_window_starts_over(
    eas: Fixture, clock: _Clock
) -> None:
    """What the phone does when its Settings window changes: SyncKey 0 and the new FilterType;
    the next content sync holds the new window only."""
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    await _load(eas_client, fid, filter_type=7)
    _key, loaded = await _load(eas_client, fid, filter_type=5)
    assert _named(factory, loaded, "Add") == IN_AT_5
    assert _ids(loaded, "SoftDelete") == []


async def test_the_window_moves_with_the_days(eas: Fixture, clock: _Clock) -> None:
    """No item changes, but a day passes: what ends before the new cutoff is SoftDeleted."""
    factory, client = eas
    _appt(factory, "ends 06-10", datetime(2026, 6, 10, 9, tzinfo=UTC))
    _appt(factory, "ends 06-13", datetime(2026, 6, 13, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)  # cutoff 06-01
    assert _named(factory, loaded, "Add") == {"ends 06-10", "ends 06-13"}

    assert await eas_client.sync_poll(fid, key, filter_type=4) is None
    clock.now = datetime(2026, 6, 25, 8, tzinfo=UTC)  # cutoff 06-11: 06-10 is out, 06-13 in
    rolled = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _named(factory, rolled, "SoftDelete") == {"ends 06-10"}
    clock.now = datetime(2026, 7, 10, 8, tzinfo=UTC)
    rolled_again = await eas_client.sync(fid, _text(rolled, "SyncKey"), filter_type=4)
    assert _named(factory, rolled_again, "SoftDelete") == {"ends 06-13"}


async def test_an_edit_that_moves_an_event_out_of_the_window_soft_deletes_it(
    eas: Fixture, clock: _Clock
) -> None:
    """Another client (here: the store, as EWS would) moves an event into the past: it rides the
    delta as a change, and the phone is told to drop it rather than keep a stale copy."""
    factory, client = eas
    mid = _appt(factory, "moves", datetime(2026, 6, 20, 9, tzinfo=UTC))
    _appt(factory, "stays", datetime(2026, 6, 21, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)
    assert _named(factory, loaded, "Add") == {"moves", "stays"}

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        for prop in item.properties:
            if prop.prop_key == "eas:Calendar:StartTime":
                prop.value_text = "20260101T090000Z"
            if prop.prop_key == "eas:Calendar:EndTime":
                prop.value_text = "20260101T100000Z"
        touch_item(session, item)
    changed = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _ids(changed, "SoftDelete") == [mid]
    assert _ids(changed, "Change") == []


async def test_an_edit_inside_the_window_is_still_a_change(eas: Fixture, clock: _Clock) -> None:
    factory, client = eas
    mid = _appt(factory, "edited", datetime(2026, 6, 20, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=4)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        touch_item(session, item)
    changed = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _ids(changed, "Change") == [mid]
    assert _ids(changed, "SoftDelete") == []


async def test_a_changed_event_the_widened_window_readmits_arrives_as_an_add(
    eas: Fixture, clock: _Clock
) -> None:
    """Edited while hidden, then the window widens over it: a Change for an item the phone does
    not hold would be ignored, so it is sent as the full Add it is (and only once)."""
    factory, client = eas
    mid = _appt(factory, "old but edited", datetime(2026, 5, 20, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)
    assert _ids(loaded, "Add") == []
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        touch_item(session, item)
    widened = await eas_client.sync(fid, key, filter_type=5, body_type=1)
    assert _ids(widened, "Add") == [mid]
    assert _ids(widened, "Change") == []


async def test_soft_deletes_page_under_window_size_and_are_each_sent_once(
    eas: Fixture, clock: _Clock
) -> None:
    """Eleven events leave at once with WindowSize 4: three pages, MoreAvailable until done, every
    one dropped exactly once -- including a group ending at the very same instant."""
    factory, client = eas
    for n in range(11):
        # Three share one end instant; the rest are an hour apart.
        end = datetime(2026, 5, 1, 10, tzinfo=UTC) + timedelta(hours=0 if n < 3 else n)
        _appt(factory, f"old {n}", end - timedelta(hours=1), end)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    assert len(_ids(loaded, "Add")) == 11

    dropped: list[str] = []
    page = await eas_client.sync(fid, key, filter_type=4, window_size=4)
    for _ in range(10):
        dropped += _ids(page, "SoftDelete")
        assert len(_ids(page, "SoftDelete")) >= 1
        if not _has_more(page):
            break
        page = await eas_client.sync(fid, _text(page, "SyncKey"), filter_type=4, window_size=4)
    assert sorted(dropped) == sorted(set(dropped)), "a SoftDelete repeated"
    assert len(dropped) == 11
    assert not _has_more(page)


async def test_a_cutoff_inside_a_run_sharing_its_end_pages_exactly_window_size(
    eas: Fixture, clock: _Clock
) -> None:
    """Three events end at one instant and WindowSize is 2: a page is two SoftDeletes, also
    where it ends inside the three (the sent ones are no longer held, so the next page picks up
    the third and nothing is repeated or skipped)."""
    factory, client = eas
    for n in range(3):
        _appt(factory, f"same end {n}", datetime(2026, 5, 1, 9, tzinfo=UTC))
    _appt(factory, "later", datetime(2026, 5, 2, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=0)
    page = await eas_client.sync(fid, key, filter_type=4, window_size=2)
    assert len(_ids(page, "SoftDelete")) == 2
    assert _has_more(page)
    last = await eas_client.sync(fid, _text(page, "SyncKey"), filter_type=4, window_size=2)
    assert len(_ids(last, "SoftDelete")) == 2
    assert not _has_more(last)
    assert _named(factory, page, "SoftDelete") | _named(factory, last, "SoftDelete") == {
        "same end 0",
        "same end 1",
        "same end 2",
        "later",
    }


async def test_completed_tasks_share_one_horizon_and_still_page_by_window_size(
    eas: Fixture, clock: _Clock
) -> None:
    """Every completed task has the same horizon, so enabling "incomplete only" over many of them
    is one run of equal instants: WindowSize 2 gives pages of 2 SoftDeletes, not of all 13."""
    factory, client = eas
    done = {_task(factory, f"done{n}", complete=True) for n in range(13)}
    _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=0)
    gone: list[str] = []
    for _ in range(10):
        page = await eas_client.sync(fid, key, filter_type=8, window_size=2)
        sent = _ids(page, "SoftDelete")
        assert len(sent) <= 2
        gone += sent
        key = _text(page, "SyncKey")
        if not _has_more(page):
            break
    assert sorted(gone) == sorted(done)


async def test_widening_tasks_pages_through_one_horizon_without_skipping_any(
    eas: Fixture, clock: _Clock
) -> None:
    """8 -> 0 re-Adds the completed tasks, which share one horizon, 2 to a page."""
    factory, client = eas
    done = {_task(factory, f"done{n}", complete=True) for n in range(5)}
    _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=8)
    added: list[str] = []
    for _ in range(10):
        page = await eas_client.sync(fid, key, filter_type=0, window_size=2, body_type=1)
        sent = _ids(page, "Add")
        assert len(sent) <= 2
        added += sent
        key = _text(page, "SyncKey")
        if not _has_more(page):
            break
    assert sorted(added) == sorted(done)


async def test_priming_again_clears_the_calendar_window_cursor(eas: Fixture, clock: _Clock) -> None:
    factory, client = eas
    _seed_calendar(factory)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    await _load(eas_client, fid, filter_type=4)
    assert _cached_options(factory, fid).get("window_start") == "20260601T000000Z"
    await eas_client.sync(fid, "0", filter_type=4)
    options = _cached_options(factory, fid)
    assert "window_start" not in options and options.get("filter_type") == 4


async def test_an_event_edited_on_the_phone_inside_a_window_is_not_echoed_back(
    eas: Fixture, clock: _Clock
) -> None:
    """The window machinery does not turn a client's own Add into a server change."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=5)
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="made on the phone"))
    app.add(Element("Calendar", "StartTime", text="20260620T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260620T100000Z"))
    app.add(Element("Calendar", "UID", text="phone-1"))
    added = await eas_client.sync_add(fid, key, "c1", app)
    responses = added.find("Responses")
    assert responses is not None
    add_response = responses.find("Add")
    assert add_response is not None and _text(add_response, "Status") == "1"
    again = await eas_client.sync_poll(fid, _text(added, "SyncKey"), filter_type=5)
    assert again is None


# --------------------------------------------------------------------------- #
# Tasks: FilterType 8, incomplete only
# --------------------------------------------------------------------------- #


async def test_tasks_filter_8_from_scratch_sends_incomplete_tasks_only(
    eas: Fixture, clock: _Clock
) -> None:
    factory, client = eas
    _task(factory, "open one", complete=False)
    _task(factory, "done one", complete=True)
    _task(factory, "open two", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    _key, loaded = await _load(_client(client), fid, filter_type=8)
    assert _named(factory, loaded, "Add") == {"open one", "open two"}
    _key0, everything = await _load(_client(client), fid, filter_type=0)
    assert _named(factory, everything, "Add") == {"open one", "done one", "open two"}


async def test_tasks_filter_8_soft_deletes_completed_tasks_and_back(
    eas: Fixture, clock: _Clock
) -> None:
    factory, client = eas
    _task(factory, "open", complete=False)
    _task(factory, "done", complete=True)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=0)

    narrowed = await eas_client.sync(fid, key, filter_type=8, body_type=1)
    assert _named(factory, narrowed, "SoftDelete") == {"done"}
    assert _ids(narrowed, "Add") == []

    widened = await eas_client.sync(fid, _text(narrowed, "SyncKey"), filter_type=0, body_type=1)
    assert _named(factory, widened, "Add") == {"done"}


async def test_a_task_completed_under_filter_8_is_soft_deleted(eas: Fixture, clock: _Clock) -> None:
    """Completed elsewhere (EWS, here the store): the phone drops it rather than keep it open."""
    factory, client = eas
    mid = _task(factory, "to finish", complete=False)
    _task(factory, "other", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=8)
    assert len(_ids(loaded, "Add")) == 2
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        for prop in item.properties:
            if prop.prop_key == "eas:Tasks:Complete":
                prop.value_text = "1"
        touch_item(session, item)
    changed = await eas_client.sync(fid, key, filter_type=8, body_type=1)
    assert _ids(changed, "SoftDelete") == [mid]
    assert _ids(changed, "Change") == []


async def test_tasks_filter_types_other_than_0_and_8_are_accepted_and_hold_nothing_back(
    eas: Fixture, clock: _Clock
) -> None:
    """S19_TC13: 1-7 are not task windows; the Sync still answers Status 1 with every task."""
    factory, client = eas
    _task(factory, "open", complete=False)
    _task(factory, "done", complete=True)
    fid = _fid(factory, SpecialFolder.TASKS)
    for filter_type in range(1, 8):
        _key, loaded = await _load(_client(client), fid, filter_type=filter_type)
        assert loaded is not None and _text(loaded, "Status") == "1"
        assert _named(factory, loaded, "Add") == {"open", "done"}


# --------------------------------------------------------------------------- #
# GetItemEstimate
# --------------------------------------------------------------------------- #


async def _gie(
    eas_client: EasClient, fid: str, key: str, filter_type: int | None
) -> tuple[Element, Element | None]:
    request = Element("GetItemEstimate", "GetItemEstimate")
    collection = request.add(Element("GetItemEstimate", "Collections")).add(
        Element("GetItemEstimate", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("GetItemEstimate", "CollectionId", text=fid))
    if filter_type is not None:
        options = collection.add(Element("AirSync", "Options"))
        options.add(Element("AirSync", "FilterType", text=str(filter_type)))
    response = await eas_client.send("GetItemEstimate", request)
    assert response is not None
    return response, response.find("Response")


async def test_gie_calendar_estimates_the_window(eas: Fixture) -> None:
    """Against the real clock: an estimate for a client with nothing yet counts the members."""
    factory, client = eas
    now = datetime.now(UTC)
    _appt(factory, "recent", now - timedelta(days=3))
    _appt(factory, "ancient", now - timedelta(days=400))
    _appt(factory, "coming", now + timedelta(days=3))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    # GetItemEstimate needs a primed key; a from-scratch client's watermark is 0.
    _, everything = await _gie(eas_client, fid, key, 0)
    _, windowed = await _gie(eas_client, fid, key, 4)
    assert _estimate(everything) == "3"
    assert _estimate(windowed) == "2"


async def test_gie_tasks_filter_8_counts_incomplete_only(eas: Fixture) -> None:
    factory, client = eas
    _task(factory, "open", complete=False)
    _task(factory, "done", complete=True)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    _, windowed = await _gie(eas_client, fid, key, 8)
    assert _estimate(windowed) == "1"


@pytest.mark.parametrize(
    ("role", "bad", "good"),
    [
        (SpecialFolder.CALENDAR, (1, 2, 3, 8), (0, 4, 5, 6, 7)),
        (SpecialFolder.TASKS, (1, 2, 3, 4, 5, 6, 7), (0, 8)),
    ],
)
async def test_gie_filter_type_domain_is_per_class(
    eas: Fixture, role: SpecialFolder, bad: tuple[int, ...], good: tuple[int, ...]
) -> None:
    """[MS-ASCMD] 2.2.3.68.1: a FilterType the class's table says 'No' to fails the whole command
    with root Status 110 (S07_TC05 calendar R3009-R3011/R3016, S07_TC06 tasks R3018-R3024)."""
    factory, client = eas
    fid = _fid(factory, role)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    for filter_type in bad:
        response, result = await _gie(eas_client, fid, key, filter_type)
        assert _text(response, "Status") == "110", filter_type
        assert result is None
    for filter_type in good:
        response, result = await _gie(eas_client, fid, key, filter_type)
        assert result is not None and _text(result, "Status") == "1", filter_type


async def test_gie_contacts_ignore_filter_types_up_to_8(eas: Fixture) -> None:
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    for filter_type in range(9):
        _, result = await _gie(eas_client, fid, key, filter_type)
        assert result is not None and _text(result, "Status") == "1", filter_type


# --------------------------------------------------------------------------- #
# Ping
# --------------------------------------------------------------------------- #


async def test_ping_does_not_loop_on_an_out_of_window_change(eas: Fixture, clock: _Clock) -> None:
    """An old event touched elsewhere wakes Ping once; the Sync it triggers moves the watermark
    (and sends no SoftDelete: the phone never held that event, S1 held-item tracking), so the next
    Ping has nothing."""
    factory, client = eas
    mid = _appt(factory, "old", datetime(2026, 1, 1, 9, tzinfo=UTC))
    _appt(factory, "new", datetime(2026, 6, 20, 9, tzinfo=UTC))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)
    assert _named(factory, loaded, "Add") == {"new"}
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        touch_item(session, item)
    await eas_client.folder_sync("0")  # a Ping needs the hierarchy the device holds
    woken = await eas_client.ping((fid, "Calendar"), heartbeat=60)
    assert _text(woken, "Status") == "2"
    synced = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _ids(synced, "SoftDelete") == []
    assert _text(synced, "SyncKey") != key
    quiet = await eas_client.sync_poll(fid, _text(synced, "SyncKey"), filter_type=4)
    assert quiet is None


@pytest.mark.parametrize("which", ["calendar", "tasks"])
async def test_ping_does_not_wake_on_a_folder_holding_nothing_in_the_window(
    eas: Fixture, clock: _Clock, which: str
) -> None:
    """A Calendar of appointments that have ended, or Tasks of completed reminders only: the Sync
    sends nothing and keeps the key at watermark 0, so Ping must count what that Sync would send
    (nothing), not every row past watermark 0, or it answers Status 2 for ever."""
    factory, client = eas
    if which == "calendar":
        _appt(factory, "expired", datetime(2026, 1, 1, 9, tzinfo=UTC))
        role, folder_class, filter_type = SpecialFolder.CALENDAR, "Calendar", 4
    else:
        _task(factory, "done", complete=True)
        role, folder_class, filter_type = SpecialFolder.TASKS, "Tasks", 8
    fid = _fid(factory, role)
    eas_client = _client(client)
    key, _ = await _load(eas_client, fid, filter_type=filter_type)
    await eas_client.folder_sync("0")
    for _ in range(2):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(eas_client.ping((fid, folder_class), heartbeat=60), timeout=3)
        assert await eas_client.sync_poll(fid, key, filter_type=filter_type) is None


# --------------------------------------------------------------------------- #
# The MS-ASCMD cases this work is for, replayed over the in-process server
# --------------------------------------------------------------------------- #


async def test_s19_tc12_calendar_filter_type_flow(eas: Fixture) -> None:
    """MSASCMD_S19_TC12 (it Assume-skips at ActiveSyncProtocolVersion 16.x, so the interop gate
    cannot count it; the flow itself): FilterType 0, 1-3 (not calendar windows), 4-7, 8; an event
    tomorrow, one in 15 days and a series with no end are sent at 4 whatever the window; an event
    7 months old is not sent at 7."""
    factory, client = eas
    now = datetime.now(UTC)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    _appt(factory, "tomorrow", now + timedelta(days=1), now + timedelta(days=1, minutes=10))

    async def adds(filter_type: int | None) -> tuple[str, set[str]]:
        key = _text(await eas_client.sync(fid, "0", filter_type=filter_type), "SyncKey")
        loaded = await eas_client.sync_poll(fid, key, filter_type=filter_type, body_type=1)
        assert loaded is not None
        return _text(loaded, "Status"), _named(factory, loaded, "Add")

    status, everything = await adds(0)
    assert status == "1" and "tomorrow" in everything
    assert (await adds(None))[1] == everything  # R3076: omitted == all
    for filter_type in (1, 2, 3, 8):  # no calendar window: Status is not a window's, nothing hidden
        assert (await adds(filter_type))[1] == everything
    for filter_type in (4, 5, 6, 7):
        status, names = await adds(filter_type)
        assert status == "1" and "tomorrow" in names

    _appt(factory, "in 15 days", now + timedelta(days=15), now + timedelta(days=15, minutes=10))
    _appt(
        factory,
        "weekly forever",
        now - timedelta(days=200),
        recurrence=Recurrence(type=WEEKLY, day_of_week=2),
    )
    _, four = await adds(4)
    assert {"in 15 days", "weekly forever"} <= four  # R3065 / R5878

    _, original = await adds(7)
    seven_months = now - timedelta(days=215)
    _appt(factory, "overdue", seven_months, seven_months + timedelta(hours=1))
    _, current = await adds(7)
    assert current == original  # R2987: only what is dated inside the window
    assert "overdue" in (await adds(0))[1]


async def test_s19_tc13_tasks_filter_type_flow(eas: Fixture) -> None:
    """MSASCMD_S19_TC13 (selected in the gate): 0 and 8 answer Status 1; 1-7 do not fail the Sync
    with a protocol error the harness reads as Status 1 either; the collection still primes."""
    factory, client = eas
    _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    for filter_type in range(9):
        response = await eas_client.sync(fid, "0", filter_type=filter_type)
        assert _text(response, "Status") == "1", filter_type


async def test_s07_tc06_tasks_get_item_estimate_flow(eas: Fixture) -> None:
    """MSASCMD_S07_TC06: prime Tasks, then GetItemEstimate at each FilterType -- 0 and 8 estimate
    (collection Status 1), 1-7 fail the command with root Status 110."""
    factory, client = eas
    _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    for filter_type in range(9):
        response, result = await _gie(eas_client, fid, key, filter_type)
        if filter_type in (0, 8):
            assert result is not None and _text(result, "Status") == "1"
        else:
            assert _text(response, "Status") == "110" and result is None


async def test_s07_tc05_calendar_get_item_estimate_flow(eas: Fixture) -> None:
    """MSASCMD_S07_TC05 (Assume-skipped at 16.x): GetItemEstimate at each FilterType over Calendar
    -- 0 and 4-7 estimate, 1-3 and 8 fail the command with root Status 110."""
    factory, client = eas
    now = datetime.now(UTC)
    _appt(factory, "tomorrow", now + timedelta(days=1))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    for filter_type in range(9):
        response, result = await _gie(eas_client, fid, key, filter_type)
        if filter_type in (0, 4, 5, 6, 7):
            assert result is not None and _text(result, "Status") == "1"
        else:
            assert _text(response, "Status") == "110" and result is None


# --------------------------------------------------------------------------- #
# An unreadable item never takes the collection down
# --------------------------------------------------------------------------- #


async def test_an_item_whose_horizon_cannot_be_worked_out_is_kept(
    eas: Fixture, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug or a damaged row in ONE appointment must not stop the phone's whole calendar from
    syncing, nor hide the appointment: it is in the window, and the others are judged as usual."""
    from pyexchangeserver.eas import syncwindow

    factory, client = eas
    _appt(factory, "damaged", datetime(2026, 1, 1, 9, tzinfo=UTC))
    _appt(factory, "fine and old", datetime(2026, 2, 1, 9, tzinfo=UTC))
    real = syncwindow.ends_at

    def flaky(item: Item) -> datetime | None:
        if item.subject == "damaged":
            raise ValueError("a damaged row")
        return real(item)

    monkeypatch.setattr(syncwindow, "ends_at", flaky)
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    assert _named(factory, loaded, "Add") == {"damaged", "fine and old"}
    narrowed = await eas_client.sync(fid, key, filter_type=4, body_type=1)
    assert _named(factory, narrowed, "SoftDelete") == {"fine and old"}  # "damaged" stays


def test_a_horizon_without_a_zone_reads_as_utc() -> None:
    from pyexchangeserver.eas.syncwindow import _guarded

    read = _guarded(lambda _item: datetime(2026, 1, 1, 12))
    assert read(Item()) == datetime(2026, 1, 1, 12, tzinfo=UTC)


async def _follow_pim(
    eas_client: EasClient,
    fid: str,
    key: str,
    held: set[str],
    *,
    filter_type: int,
    window_size: int,
) -> tuple[str, dict[str, int], dict[str, int]]:
    """Follow MoreAvailable to the end, keeping ``held`` as the phone does; every page is at most
    ``window_size`` commands. Returns the last key and the Add and SoftDelete counts."""
    adds: dict[str, int] = {}
    gone: dict[str, int] = {}
    for _ in range(40):
        page = await eas_client.sync_poll(
            fid, key, filter_type=filter_type, window_size=window_size, body_type=1
        )
        if page is None:
            return key, adds, gone
        assert len(_ids(page, "Add")) + len(_ids(page, "SoftDelete")) <= window_size
        for mid in _ids(page, "Add"):
            held.add(mid)
            adds[mid] = adds.get(mid, 0) + 1
        for mid in _ids(page, "SoftDelete"):
            held.discard(mid)
            gone[mid] = gone.get(mid, 0) + 1
        key = _text(page, "SyncKey")
        if not _has_more(page):
            return key, adds, gone
    raise AssertionError("MoreAvailable never ended")


@pytest.mark.parametrize("pages", [1, 2])
async def test_tasks_filter_8_reversed_mid_paging_restores_every_completed_task(
    eas: Fixture, clock: _Clock, pages: int
) -> None:
    """Thirteen completed tasks share one horizon. "Incomplete only" is switched on with
    WindowSize 2, ``pages`` pages of SoftDeletes arrive, and the phone goes back to everything:
    all fourteen tasks are held again, each dropped one Added back exactly once."""
    factory, client = eas
    done = {_task(factory, f"done{n}", complete=True) for n in range(13)}
    opened = _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    held = set(_ids(loaded, "Add"))
    assert held == done | {opened}
    dropped: set[str] = set()
    for _ in range(pages):
        page = await eas_client.sync(fid, key, filter_type=8, window_size=2)
        assert len(_ids(page, "SoftDelete")) == 2
        assert _has_more(page)
        dropped |= set(_ids(page, "SoftDelete"))
        held -= set(_ids(page, "SoftDelete"))
        key = _text(page, "SyncKey")
    key, adds, gone = await _follow_pim(eas_client, fid, key, held, filter_type=0, window_size=2)
    assert held == done | {opened}
    assert adds == dict.fromkeys(dropped, 1)  # each exactly once, nothing else
    assert not gone
    assert await eas_client.sync_poll(fid, key, filter_type=0, window_size=2) is None
    other = EasClient(client, username="alice@example.com", password="pw", device_id="FreshDev")
    _fresh_key, fresh = await _load(other, fid, filter_type=0)
    assert set(_ids(fresh, "Add")) == held


@pytest.mark.parametrize("pages", [1, 2])
async def test_tasks_widened_then_filter_8_again_mid_paging_drops_what_was_added(
    eas: Fixture, clock: _Clock, pages: int
) -> None:
    """The other direction: 8 -> 0 with WindowSize 2, back to 8 after ``pages`` pages of Adds."""
    factory, client = eas
    for n in range(13):
        _task(factory, f"done{n}", complete=True)
    opened = _task(factory, "open", complete=False)
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=8)
    held = set(_ids(loaded, "Add"))
    assert held == {opened}
    added: set[str] = set()
    for _ in range(pages):
        page = await eas_client.sync(fid, key, filter_type=0, window_size=2, body_type=1)
        assert len(_ids(page, "Add")) == 2
        assert _has_more(page)
        added |= set(_ids(page, "Add"))
        held |= set(_ids(page, "Add"))
        key = _text(page, "SyncKey")
    key, adds, gone = await _follow_pim(eas_client, fid, key, held, filter_type=8, window_size=2)
    assert held == {opened}
    assert gone == dict.fromkeys(added, 1)
    assert not adds
    assert await eas_client.sync_poll(fid, key, filter_type=8, window_size=2) is None


@pytest.mark.parametrize("pages", [1, 2])
async def test_calendar_window_reversed_mid_paging_restores_every_event(
    eas: Fixture, clock: _Clock, pages: int
) -> None:
    """The same for a Calendar window: FilterType 4 -> 0 after ``pages`` pages of SoftDeletes; a
    run of three events ends at one instant, the rest an hour apart."""
    factory, client = eas
    for n in range(9):
        end = datetime(2026, 5, 1, 10, tzinfo=UTC) + timedelta(hours=0 if n < 3 else n)
        _appt(factory, f"old {n}", end - timedelta(hours=1), end)
    _appt(
        factory, "now", datetime(2026, 6, 14, 9, tzinfo=UTC), datetime(2026, 6, 14, 10, tzinfo=UTC)
    )
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=0)
    held = set(_ids(loaded, "Add"))
    assert len(held) == 10
    dropped: set[str] = set()
    for _ in range(pages):
        page = await eas_client.sync(fid, key, filter_type=4, window_size=2)
        assert len(_ids(page, "SoftDelete")) == 2
        assert _has_more(page)
        dropped |= set(_ids(page, "SoftDelete"))
        held -= set(_ids(page, "SoftDelete"))
        key = _text(page, "SyncKey")
    key, adds, gone = await _follow_pim(eas_client, fid, key, held, filter_type=0, window_size=2)
    assert len(held) == 10
    assert adds == dict.fromkeys(dropped, 1)
    assert not gone
    assert await eas_client.sync_poll(fid, key, filter_type=0, window_size=2) is None


@pytest.mark.parametrize("touched", [0, 3, 8], ids=["oldest", "mid", "inside"])
async def test_calendar_narrowing_mid_paging_drops_an_event_the_widening_sent_as_a_changed_add(
    eas: Fixture, clock: _Clock, touched: int
) -> None:
    """FilterType 4 -> 0 with WindowSize 5, the first page holds an edited old event as an Add (a
    delta Change the phone could not hold, upgraded; it can lie below where the newest-first
    backfill reached) and four backfill Adds; back to 4 before the next page. Every event the
    widening sent, that one too, is SoftDeleted exactly once."""
    factory, client = eas
    mids = []
    for n in range(9):  # created oldest first, as calendars fill; ends 10:00 + n hours on 1 May
        end = datetime(2026, 5, 1, 10, tzinfo=UTC) + timedelta(hours=n)
        mids.append(_appt(factory, f"old {n}", end - timedelta(hours=1), end))
    now = _appt(
        factory, "now", datetime(2026, 6, 14, 9, tzinfo=UTC), datetime(2026, 6, 14, 10, tzinfo=UTC)
    )
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = _client(client)
    key, loaded = await _load(eas_client, fid, filter_type=4)
    held = set(_ids(loaded, "Add"))
    assert held == {now}
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mids[touched])))
        assert item is not None
        touch_item(session, item)
    page = await eas_client.sync(fid, key, filter_type=0, window_size=5, body_type=1)
    sent = set(_ids(page, "Add"))
    assert len(sent) == 5 and mids[touched] in sent and _has_more(page)
    held |= sent
    key, adds, gone = await _follow_pim(
        eas_client, fid, _text(page, "SyncKey"), held, filter_type=4, window_size=5
    )
    assert held == {now}
    assert not adds
    assert gone == dict.fromkeys(sent, 1)
    assert await eas_client.sync_poll(fid, key, filter_type=4, window_size=5) is None
