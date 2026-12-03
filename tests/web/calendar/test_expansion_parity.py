"""The web's window rows and EWS CalendarView read ONE calendar the same way.

Both place a calendar's appointments in a window with the same engine; this seeds one calendar
with every shape the two readers could disagree on and compares what each lists (timed rows,
viewer in UTC): a timed series across a DST change; edited, moved-in, moved-out and deleted
occurrences; a pattern nobody can read; a one-off; an event at the edge of the calendar that
cannot be placed (left out of both); a row with no start (on neither).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import DAILY, WEEKLY, YEARLY, Recurrence
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.oxwsitemid import decode_occurrence_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar.model import calendars_of, rows_between, window_rows

from .crafted import request_mail
from .support import Account
from .test_calendar_edges import EDGES

WINDOW = (date(2026, 10, 19), date(2026, 11, 9))  # three weeks across the UK clock change
#: When the items were made: inside WINDOW, whatever day the test runs on.
CREATED = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def ews(factory: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def _seed(
    factory: sessionmaker[Session],
    account: Account,
    subject: str,
    start: str | None,
    end: str | None,
    *,
    recurrence: Recurrence | str | None = None,
    exceptions: dict[str, object] | None = None,
    zone: str | None = None,
) -> int:
    stored: dict[str, str] = {}
    if start is not None:
        stored["eas:Calendar:StartTime"] = start
    if end is not None:
        stored["eas:Calendar:EndTime"] = end
    if isinstance(recurrence, Recurrence):
        stored["eas:Calendar:_recurrence"] = recurrence.to_json()
    elif recurrence is not None:
        stored["eas:Calendar:_recurrence"] = recurrence
    if exceptions is not None:
        stored["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    if zone is not None:
        blob = zone_for_iana(zone, 2026)
        assert blob is not None
        stored["eas:Calendar:Timezone"] = blob.blob
    with session_scope(factory) as session:
        calendar = folder_by_role(session, account.mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        item = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=CREATED,
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in stored.items()
            ],
        )
        item.created_at = CREATED  # (EWS lists an appointment without a start where it was made)
        return item.mid


def _seed_calendar(factory: sessionmaker[Session], account: Account) -> dict[str, int]:
    mids: dict[str, int] = {}
    wednesdays = Recurrence(type=WEEKLY, interval=1, day_of_week=8)
    # a timed London series (Mondays and Thursdays 09:00) across the 25 Oct change: 08:00Z before
    # it, 09:00Z after; its 26 Oct occurrence is edited (an hour later, its own title), its 29 Oct
    # one deleted
    mids["Weekly sync"] = _seed(
        factory,
        account,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=Recurrence(type=WEEKLY, interval=1, day_of_week=2 | 16),
        zone="Europe/London",
        exceptions={
            "20261026T090000Z": {
                "StartTime": "20261026T100000Z",
                "EndTime": "20261026T110000Z",
                "Subject": "Moved an hour",
            },
            "20261029T090000Z": {"Deleted": True},
        },
    )
    # moved IN: the 14 Oct (before the window) occurrence moves to 22 Oct; moved OUT: the 28 Oct
    # occurrence moves to Christmas Eve
    mids["Midweek"] = _seed(
        factory,
        account,
        "Midweek",
        "20261007T150000Z",
        "20261007T160000Z",
        recurrence=wednesdays,
        exceptions={
            "20261014T150000Z": {"StartTime": "20261022T150000Z", "EndTime": "20261022T160000Z"},
            "20261028T150000Z": {"StartTime": "20261224T150000Z", "EndTime": "20261224T160000Z"},
        },
    )
    mids["Daily with a hole"] = _seed(
        factory,
        account,
        "Daily with a hole",
        "20261020T070000Z",
        "20261020T071500Z",
        recurrence=Recurrence(type=DAILY, interval=1, occurrences=6),
        exceptions={"20261022T070000Z": {"Deleted": True}},
    )
    # a pattern nobody can read reads as the one-off its own times make it
    mids["Odd type"] = _seed(
        factory,
        account,
        "Odd type",
        "20261021T120000Z",
        "20261021T130000Z",
        recurrence=Recurrence(type=99),
    )
    mids["Not json"] = _seed(
        factory, account, "Not json", "20261023T120000Z", "20261023T130000Z", recurrence="{not json"
    )
    mids["Dentist"] = _seed(factory, account, "Dentist", "20261104T130000Z", "20261104T140000Z")
    mids["Outside"] = _seed(factory, account, "Outside", "20261201T130000Z", "20261201T140000Z")
    # no start: on neither side
    mids["No start"] = _seed(factory, account, "No start", None, "20261021T140000Z")
    mids["No times"] = _seed(factory, account, "No times", None, None)
    return mids


Row = tuple[int, str, str, str]  # (mid, instance, start, end)


def _web_rows(factory: sessionmaker[Session], account: Account) -> list[Row]:
    with session_scope(factory) as session:
        rows = rows_between(
            session,
            account.mailbox_id,
            calendars_of(session, account.mailbox_id, account.user_id),
            WINDOW,
            ZoneInfo("UTC"),
        )
        return sorted(
            (
                r.mid,
                r.instance,
                r.start.strftime("%Y%m%dT%H%M%SZ"),
                r.end.strftime("%Y%m%dT%H%M%SZ"),
            )
            for r in rows
            if not r.all_day
        )


async def _ews_rows(client: TestClient, account: Account) -> tuple[list[Row], set[int]]:
    """EWS CalendarView's rows with a start, and the mids of the rows without one."""
    first, after = WINDOW
    response = await EwsClient(client, username=account.address, password="pw").call(
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f'<m:CalendarView StartDate="{first}T00:00:00Z" EndDate="{after}T00:00:00Z"/>'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}FindItemResponseMessage")
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "NoError"
    items = message.find(f"{{{NS_M}}}RootFolder/{{{NS_T}}}Items")
    assert items is not None
    with_start = [row for row in items if row.find(f"{{{NS_T}}}Start") is not None]
    without = {_row_of_id(row)[0] for row in items if row.find(f"{{{NS_T}}}Start") is None}
    return sorted(_row_of(row) for row in with_start), without


def _compact(text: str | None) -> str:
    assert text is not None, "row without Start/End"
    return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y%m%dT%H%M%SZ")


def _row_of_id(row: Element) -> tuple[int, str]:
    node = row.find(f"{{{NS_T}}}ItemId")
    assert node is not None
    wire = node.get("Id") or ""
    occurrence = decode_occurrence_id(wire)
    if occurrence is not None:
        _mailbox, mid, epoch = occurrence
        return mid, datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%dT%H%M%SZ")
    decoded = decode_item_id(wire)
    assert decoded is not None
    return decoded[1], ""


def _row_of(row: Element) -> Row:
    mid, instance = _row_of_id(row)
    return (
        mid,
        instance,
        _compact(row.findtext(f"{{{NS_T}}}Start")),
        _compact(row.findtext(f"{{{NS_T}}}End")),
    )


async def test_the_web_and_ews_list_one_calendar_the_same_way(
    factory: sessionmaker[Session],
    alice: Account,
    ews: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mids = _seed_calendar(factory, alice)
    # an event at the edge of the calendar the engine cannot place (year 1 to 9999, yearly): left
    # out of BOTH (the web lists it as skipped, EWS logs it)
    mids["Hostile"] = _seed(
        factory,
        alice,
        "Hostile",
        "00010101T000000Z",
        "99991231T230000Z",
        recurrence=Recurrence(type=YEARLY, interval=1, day_of_month=1, month_of_year=1),
    )
    # and one of the web's own EDGES rows, delivered as an invitation: a weekly series from year 1
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, alice.mailbox_id)
        assert mailbox is not None
        deliver(
            session,
            mailbox,
            request_mail(alice.address, "edge", EDGES["series-from-year-1"], "Edge"),
        )
    with session_scope(factory) as session:
        edge = session.scalars(
            select(Item).where(Item.mailbox_id == alice.mailbox_id, Item.subject == "Edge")
        ).all()
        mids["Edge"] = next(i.mid for i in edge if i.message_class.startswith("IPM.Appointment"))

    with caplog.at_level(logging.WARNING):
        on_the_web = _web_rows(factory, alice)
        over_ews, ews_startless = await _ews_rows(ews, alice)
    assert on_the_web == over_ews

    by_mid = {mid: name for name, mid in mids.items()}
    listed = [(by_mid[mid], instance, start, end) for mid, instance, start, end in on_the_web]
    assert sorted(listed, key=lambda row: (row[2], row[3], row[0], row[1])) == [
        ("Weekly sync", "20261019T080000Z", "20261019T080000Z", "20261019T090000Z"),  # 09:00 BST
        ("Edge", "20261019T090000Z", "20261019T090000Z", "20261019T100000Z"),
        ("Daily with a hole", "20261020T070000Z", "20261020T070000Z", "20261020T071500Z"),
        ("Daily with a hole", "20261021T070000Z", "20261021T070000Z", "20261021T071500Z"),
        ("Odd type", "", "20261021T120000Z", "20261021T130000Z"),  # a pattern nobody can read
        ("Midweek", "20261021T150000Z", "20261021T150000Z", "20261021T160000Z"),
        ("Weekly sync", "20261022T080000Z", "20261022T080000Z", "20261022T090000Z"),
        ("Midweek", "20261014T150000Z", "20261022T150000Z", "20261022T160000Z"),  # moved in
        ("Daily with a hole", "20261023T070000Z", "20261023T070000Z", "20261023T071500Z"),
        ("Not json", "", "20261023T120000Z", "20261023T130000Z"),
        ("Daily with a hole", "20261024T070000Z", "20261024T070000Z", "20261024T071500Z"),
        ("Daily with a hole", "20261025T070000Z", "20261025T070000Z", "20261025T071500Z"),
        ("Edge", "20261026T090000Z", "20261026T090000Z", "20261026T100000Z"),
        ("Weekly sync", "20261026T090000Z", "20261026T100000Z", "20261026T110000Z"),  # edited
        ("Edge", "20261102T090000Z", "20261102T090000Z", "20261102T100000Z"),
        ("Weekly sync", "20261102T090000Z", "20261102T090000Z", "20261102T100000Z"),  # 09:00 GMT
        ("Dentist", "", "20261104T130000Z", "20261104T140000Z"),
        ("Midweek", "20261104T150000Z", "20261104T150000Z", "20261104T160000Z"),
        ("Weekly sync", "20261105T090000Z", "20261105T090000Z", "20261105T100000Z"),
    ]  # (the 29 Oct Thursday is deleted; the 28 Oct Midweek one moved out; Hostile is left out)

    # the one the engine cannot place is left out of both: the web lists it as skipped, EWS logs it
    with session_scope(factory) as session:
        skipped = window_rows(
            session,
            alice.mailbox_id,
            calendars_of(session, alice.mailbox_id, alice.user_id),
            WINDOW,
            ZoneInfo("UTC"),
        ).skipped
    assert [event.mid for event in skipped] == [mids["Hostile"]]
    assert any(
        r.name.startswith("pyexchangeserver.ews") and "cannot place" in r.getMessage()
        for r in caplog.records
    )

    # the known difference, not closed here: an appointment with no start is never on the web, and
    # EWS lists it where its creation puts it
    assert ews_startless == {mids["No start"], mids["No times"]}
    assert not {mids["No start"], mids["No times"]} & {mid for mid, *_ in on_the_web}
