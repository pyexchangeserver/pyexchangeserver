"""Free/busy over a recurring meeting: every occurrence blocks time, not just the master.

``GetUserAvailability`` used to report a series as its first occurrence only, so a weekly meeting
looked free every other week. The occurrences come from the bounded expansion engine, in the
series' zone, with its moved/deleted occurrences honoured.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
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

MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _seed(
    factory: sessionmaker[Session],
    subject: str,
    start: str,
    end: str,
    *,
    recurrence: Recurrence | None = None,
    exceptions: dict[str, object] | None = None,
    busy: str = "2",
    zone: str | None = None,
) -> None:
    props = {
        "eas:Calendar:StartTime": start,
        "eas:Calendar:EndTime": end,
        "eas:Calendar:BusyStatus": busy,
    }
    if recurrence is not None:
        props["eas:Calendar:_recurrence"] = recurrence.to_json()
    if exceptions is not None:
        props["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    if zone is not None:
        london = zone_for_iana(zone, 2026)
        assert london is not None
        props["eas:Calendar:Timezone"] = london.blob
    with session_scope(factory) as store:
        mailbox = store.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(store, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            store,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )


async def _availability(
    client: TestClient, start: str, end: str, *, view: str = "FreeBusy", interval: int | None = None
) -> Element:
    ews = EwsClient(client, username="alice@example.com", password="pw")
    (response,) = await ews.get_user_availability(
        "alice@example.com", start=start, end=end, view=view, interval=interval
    )
    inner = response.find(f"{{{NS_M}}}FreeBusyView")
    assert inner is not None
    return inner


def _events(view: Element) -> list[tuple[str, str, str]]:
    rows = view.findall(f"{{{NS_T}}}CalendarEventArray/{{{NS_T}}}CalendarEvent")
    return [
        (
            row.findtext(f"{{{NS_T}}}StartTime") or "",
            row.findtext(f"{{{NS_T}}}EndTime") or "",
            row.findtext(f"{{{NS_T}}}BusyType") or "",
        )
        for row in rows
    ]


async def test_a_weekly_meeting_blocks_every_monday_in_the_window(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Standup", "20260803T100000Z", "20260803T103000Z", recurrence=MONDAYS)
    view = await _availability(client, "2026-08-01T00:00:00Z", "2026-08-25T00:00:00Z")
    assert _events(view) == [
        ("2026-08-03T10:00:00Z", "2026-08-03T10:30:00Z", "Busy"),
        ("2026-08-10T10:00:00Z", "2026-08-10T10:30:00Z", "Busy"),
        ("2026-08-17T10:00:00Z", "2026-08-17T10:30:00Z", "Busy"),
        ("2026-08-24T10:00:00Z", "2026-08-24T10:30:00Z", "Busy"),
    ]


async def test_a_window_after_the_first_occurrence_still_sees_the_series(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Standup", "20260105T100000Z", "20260105T103000Z", recurrence=MONDAYS)
    view = await _availability(client, "2026-08-12T00:00:00Z", "2026-08-19T00:00:00Z")
    assert _events(view) == [("2026-08-17T10:00:00Z", "2026-08-17T10:30:00Z", "Busy")]


async def test_deleted_moved_and_tentative_occurrences_across_a_dst_change(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",  # Monday 09:00 BST
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        exceptions={
            "20261019T080000Z": {"Deleted": True},
            # 26 Oct (09:00 GMT) is moved to Tuesday 14:00 and the user only maybe attends.
            "20261026T090000Z": {
                "StartTime": "20261027T140000Z",
                "EndTime": "20261027T150000Z",
                "BusyStatus": "1",
            },
        },
    )
    view = await _availability(client, "2026-10-10T00:00:00Z", "2026-11-05T00:00:00Z")
    assert _events(view) == [
        ("2026-10-12T08:00:00Z", "2026-10-12T09:00:00Z", "Busy"),
        ("2026-10-27T14:00:00Z", "2026-10-27T15:00:00Z", "Tentative"),
        ("2026-11-02T09:00:00Z", "2026-11-02T10:00:00Z", "Busy"),  # 09:00 GMT after the change
    ]


async def test_merged_free_busy_marks_each_occurrence_slot(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Standup", "20260803T100000Z", "20260803T110000Z", recurrence=MONDAYS)
    # Mon 3 Aug .. Sun 9 Aug 00:00 in hourly slots (7 days x 24): only Monday 10:00 is busy;
    # the same slot a week later (index 7*24+10) is outside the 3-8 Aug window.
    view = await _availability(
        client, "2026-08-03T00:00:00Z", "2026-08-17T00:00:00Z", view="FreeBusyMerged", interval=60
    )
    merged = view.findtext(f"{{{NS_T}}}MergedFreeBusy")
    assert merged is not None and len(merged) == 14 * 24
    busy_slots = [index for index, digit in enumerate(merged) if digit == "2"]
    assert busy_slots == [10, 7 * 24 + 10]


async def test_a_one_off_appointment_is_unchanged(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Dentist", "20260804T130000Z", "20260804T140000Z")
    view = await _availability(client, "2026-08-01T00:00:00Z", "2026-08-25T00:00:00Z")
    assert _events(view) == [("2026-08-04T13:00:00Z", "2026-08-04T14:00:00Z", "Busy")]


async def test_a_series_with_a_garbage_pattern_still_shows_its_first_occurrence(
    ews: Fixture,
) -> None:
    factory, client = ews
    _seed(factory, "Odd", "20260804T130000Z", "20260804T140000Z", recurrence=Recurrence(type=99))
    view = await _availability(client, "2026-08-01T00:00:00Z", "2026-08-25T00:00:00Z")
    assert _events(view) == [("2026-08-04T13:00:00Z", "2026-08-04T14:00:00Z", "Busy")]
