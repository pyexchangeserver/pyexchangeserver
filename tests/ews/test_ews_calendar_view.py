"""FindItem ``m:CalendarView`` -- the calendar as a calendar shows it (m5-01).

A recurring appointment is ONE stored item (the master) with its pattern and per-occurrence
exceptions. A client that asks for a time window of the calendar (Outlook, OWA, exchangelib,
Thunderbird's Exchange add-ons ...) does not want the master: it wants every appointment, occurrence
and exception that falls in the window, by start, each addressable by its own ItemId
([MS-OXWSMTGS] 2.2.4.9 CalendarViewType, [MS-OXWSSRCH] 3.1.4.2 FindItem; the window rules and error
codes are [MS-OXWSCDATA] ResponseCodeType). This file pins that against the real SOAP endpoint:

* what is in the window (overlap, boundaries, multi-day, all-day, sorting, the master never);
* series -- weekly across the 25 Oct 2026 / 28 Mar 2027 UK clock changes in the series' own zone,
  counted and dated ends, deleted occurrences, exceptions moved INTO and OUT OF the window,
  edited occurrences with their own subject / location;
* the organizer's copy and an attendee's copy of a meeting (``MyResponseType`` per occurrence);
* the ItemShape (IdOnly + AdditionalProperties, Default, AllProperties) and the child order;
* MaxEntriesReturned and the 1000-row cap, ``IncludesLastItemInRange`` / ``TotalItemsInView``;
* the errors (end before start, a window over two years, the calendar's extreme dates, a missing
  date, a folder that is not a calendar, paging that is not a positive count) and the zone-less
  reading of the dates (UTC, or the ``t:TimeZoneContext`` zone).

Every response is also validated against Microsoft's XSDs by the suite hook (conftest).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import DAILY, MONTHLY, WEEKLY, Recurrence
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.oxwsitemid import decode_occurrence_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_folder_permission,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOSS = "boss@example.com"
ASST = "asst@example.com"

MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2)
EVERY_DAY = Recurrence(type=DAILY, interval=1)

#: The Windows zone id the London blob names, as a TimeZoneContext header.
LONDON_CONTEXT = (
    '<t:TimeZoneContext><t:TimeZoneDefinition Id="GMT Standard Time"/></t:TimeZoneContext>'
)


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'calview.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOSS, "pw", display_name="The Boss")
        create_user(session, ASST, "pw")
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
    owner: str = ALICE,
    recurrence: Recurrence | None = None,
    exceptions: dict[str, object] | None = None,
    zone: str | None = None,
    all_day: bool = False,
    props: dict[str, str] | None = None,
    message_class: str = "IPM.Appointment",
    role: SpecialFolder = SpecialFolder.CALENDAR,
    recipients: tuple[Recipient, ...] = (),
    is_associated: bool = False,
    folder_id: int | None = None,
) -> tuple[int, int]:
    """Create an appointment (compact-UTC ``start``/``end``); returns ``(mailbox_id, mid)``."""
    stored = {"eas:Calendar:StartTime": start, "eas:Calendar:EndTime": end}
    if recurrence is not None:
        stored["eas:Calendar:_recurrence"] = recurrence.to_json()
    if exceptions is not None:
        stored["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    if zone is not None:
        blob = zone_for_iana(zone, 2026)
        assert blob is not None
        stored["eas:Calendar:Timezone"] = blob.blob
    if all_day:
        stored["eas:Calendar:AllDayEvent"] = "1"
    stored.update(props or {})
    with session_scope(factory) as store:
        user = store.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        folder = (
            folder_by_role(store, user.mailbox.id, role)
            if folder_id is None
            else store.get(Folder, folder_id)
        )
        assert folder is not None
        item = create_item(
            store,
            folder=folder,
            message_class=message_class,
            subject=subject,
            is_associated=is_associated,
            date_received=datetime.now(UTC),
            recipients=list(recipients),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in stored.items()
            ],
        )
        return item.mailbox_id, item.mid


def _client(client: TestClient, user: str = ALICE) -> EwsClient:
    return EwsClient(client, username=user, password="pw")


def _shape(base: str = "Default", uris: tuple[str, ...] = ()) -> str:
    asked = "".join(f'<t:FieldURI FieldURI="{name}"/>' for name in uris)
    extra = f"<t:AdditionalProperties>{asked}</t:AdditionalProperties>" if uris else ""
    return f"<m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"


async def _find(
    client: TestClient,
    start: str,
    end: str,
    *,
    max_entries: str | None = None,
    shape: str = "",
    folder: str = '<t:DistinguishedFolderId Id="calendar"/>',
    user: str = ALICE,
    header_xml: str = "",
    extra: str = "",
    view_attrs: str | None = None,
) -> Element:
    """Issue ``FindItem`` with a ``m:CalendarView``; return the FIRST response message."""
    return (
        await _find_all(
            client,
            start,
            end,
            max_entries=max_entries,
            shape=shape,
            folders=folder,
            user=user,
            header_xml=header_xml,
            extra=extra,
            view_attrs=view_attrs,
        )
    )[0]


async def _find_all(
    client: TestClient,
    start: str,
    end: str,
    *,
    max_entries: str | None = None,
    shape: str = "",
    folders: str = '<t:DistinguishedFolderId Id="calendar"/>',
    user: str = ALICE,
    header_xml: str = "",
    extra: str = "",
    view_attrs: str | None = None,
) -> list[Element]:
    if view_attrs is None:
        max_attr = f' MaxEntriesReturned="{max_entries}"' if max_entries is not None else ""
        view_attrs = f'StartDate="{start}" EndDate="{end}"{max_attr}'
    response = await _client(client, user).call(
        '<m:FindItem Traversal="Shallow">'
        f"{shape or _shape()}"
        f"<m:CalendarView {view_attrs}/>"
        f"{extra}"
        f"<m:ParentFolderIds>{folders}</m:ParentFolderIds>"
        "</m:FindItem>",
        header_xml=header_xml,
    )
    return response.findall(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _root(message: Element) -> Element:
    assert _code(message) == "NoError", _code(message)
    root = message.find(_m("RootFolder"))
    assert root is not None
    return root


def _rows(message: Element) -> list[Element]:
    items = _root(message).find(_t("Items"))
    assert items is not None
    return list(items)


def _text(node: Element, path: str) -> str | None:
    return node.findtext("/".join(_t(part) for part in path.split("/")))


def _starts(message: Element) -> list[str]:
    return [_text(row, "Start") or "" for row in _rows(message)]


def _subjects(message: Element) -> list[str]:
    return [_text(row, "Subject") or "" for row in _rows(message)]


def _types(message: Element) -> list[str]:
    return [_text(row, "CalendarItemType") or "" for row in _rows(message)]


def _item_id(row: Element) -> str:
    node = row.find(_t("ItemId"))
    assert node is not None
    return node.get("Id") or ""


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _flags(message: Element) -> tuple[str | None, str | None]:
    root = _root(message)
    return root.get("TotalItemsInView"), root.get("IncludesLastItemInRange")


def _original(row: Element) -> int:
    decoded = decode_occurrence_id(_item_id(row))
    assert decoded is not None, "not an occurrence id"
    return decoded[2]


def _epoch(compact: str) -> int:
    return int(datetime.strptime(compact, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp())


# --------------------------------------------------------------------------- #
# What is in the window
# --------------------------------------------------------------------------- #


async def test_a_single_appointment_in_the_window_is_returned_as_single(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Dentist", "20261020T130000Z", "20261020T140000Z")

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")

    assert _subjects(message) == ["Dentist"]
    (row,) = _rows(message)
    assert row.tag == _t("CalendarItem")
    assert _text(row, "CalendarItemType") == "Single"
    assert _text(row, "Start") == "2026-10-20T13:00:00Z"
    assert _text(row, "End") == "2026-10-20T14:00:00Z"
    assert _item_id(row) == encode_item_id(mailbox_id, mid)  # its own id, not an occurrence id
    assert _flags(message) == ("1", "true")


async def test_an_empty_window_is_a_success_with_no_items(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Elsewhere in time", "20270101T100000Z", "20270101T110000Z")

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")

    assert _code(message) == "NoError"
    assert _rows(message) == []
    assert _flags(message) == ("0", "true")


async def test_overlap_not_containment_and_open_boundaries(ews: Fixture) -> None:
    """A row is in the window when start < EndDate and end > StartDate: one that runs across
    either edge, or across the whole window, is in; one that only touches an edge is out."""
    factory, client = ews
    # Window: Tue 20 Oct 2026 00:00Z .. Wed 21 Oct 00:00Z
    _seed(factory, "Before", "20261019T220000Z", "20261019T233000Z")
    _seed(factory, "Ends exactly at start", "20261019T230000Z", "20261020T000000Z")
    _seed(factory, "Runs into the window", "20261019T230000Z", "20261020T010000Z")
    _seed(factory, "Inside", "20261020T120000Z", "20261020T130000Z")
    _seed(factory, "Runs out of the window", "20261020T233000Z", "20261021T003000Z")
    _seed(factory, "Starts exactly at end", "20261021T000000Z", "20261021T010000Z")
    _seed(factory, "Across the whole window", "20261019T000000Z", "20261022T000000Z")
    _seed(factory, "After", "20261021T120000Z", "20261021T130000Z")

    message = await _find(client, "2026-10-20T00:00:00Z", "2026-10-21T00:00:00Z")

    assert _subjects(message) == [
        "Across the whole window",
        "Runs into the window",
        "Inside",
        "Runs out of the window",
    ]
    assert _flags(message) == ("4", "true")


async def test_rows_come_back_by_start_whatever_the_creation_order(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "third", "20261022T100000Z", "20261022T110000Z")
    _seed(factory, "first", "20261020T100000Z", "20261020T110000Z")
    _seed(factory, "second b (longer)", "20261021T100000Z", "20261021T120000Z")
    _seed(factory, "second a", "20261021T100000Z", "20261021T103000Z")

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-27T00:00:00Z")

    # Equal starts order by end.
    assert _subjects(message) == ["first", "second a", "second b (longer)", "third"]


async def test_all_day_and_multi_day_events(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Conference",
        "20261019T000000Z",
        "20261023T000000Z",  # Mon..Thu, exclusive end
        all_day=True,
    )
    _seed(factory, "Birthday", "20261021T000000Z", "20261022T000000Z", all_day=True)
    _seed(factory, "Next week", "20261026T000000Z", "20261027T000000Z", all_day=True)

    wednesday = await _find(client, "2026-10-21T00:00:00Z", "2026-10-22T00:00:00Z")
    assert _subjects(wednesday) == ["Conference", "Birthday"]
    assert {_text(row, "IsAllDayEvent") for row in _rows(wednesday)} == {"true"}

    friday = await _find(client, "2026-10-23T00:00:00Z", "2026-10-24T00:00:00Z")
    assert _subjects(friday) == []  # the end is exclusive: Thursday is the last day

    whole_week = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")
    assert _subjects(whole_week) == ["Conference", "Birthday"]


async def test_only_appointments_of_the_named_folder_in_the_view(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Real", "20261020T100000Z", "20261020T110000Z")
    _seed(  # a note filed into the calendar folder is not an appointment
        factory, "Stray note", "20261020T100000Z", "20261020T110000Z", message_class="IPM.Note"
    )
    _seed(  # nor is a hidden (FAI) item
        factory, "Hidden", "20261020T100000Z", "20261020T110000Z", is_associated=True
    )
    _seed(  # an appointment in another mailbox folder
        factory,
        "In the drafts",
        "20261020T100000Z",
        "20261020T110000Z",
        role=SpecialFolder.DRAFTS,
    )
    _seed(factory, "Someone else's", "20261020T100000Z", "20261020T110000Z", owner=BOSS)

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")

    assert _subjects(message) == ["Real"]


async def test_an_item_with_no_start_time_sits_at_its_creation_instant(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Placeless", "", "")
    _seed(factory, "Fine", "20261020T100000Z", "20261020T110000Z")
    # meetings.stored_times -> calspan.complete_span places a start-less appointment at its
    # creation instant, so pin that instant (the row was made "now") to be clock-independent.
    with session_scope(factory) as store:
        placeless = store.scalar(select(Item).where(Item.mailbox_id == mailbox_id, Item.mid == mid))
        assert placeless is not None
        placeless.created_at = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)

    elsewhere = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")
    at_creation = await _find(client, "2026-08-31T00:00:00Z", "2026-09-07T00:00:00Z")

    assert _subjects(elsewhere) == ["Fine"]  # the window its creation instant falls outside
    assert _subjects(at_creation) == ["Placeless"]  # but in the one that covers that instant


async def test_a_calendar_subfolder_takes_a_calendar_view_too(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as store:
        user = store.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None and user.mailbox is not None
        calendar = folder_by_role(store, user.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        sub = create_folder(
            store,
            mailbox_id=user.mailbox.id,
            parent_fid=calendar.fid,
            display_name="Holidays",
            folder_class="IPF.Appointment",
        )
        sub_id, sub_ref = sub.id, encode_folder_id(user.mailbox.id, sub.fid)
    _seed(factory, "Bank holiday", "20261025T000000Z", "20261026T000000Z", folder_id=sub_id)
    _seed(factory, "Main calendar", "20261025T100000Z", "20261025T110000Z")

    view = await _find(
        client,
        "2026-10-24T00:00:00Z",
        "2026-10-27T00:00:00Z",
        folder=f'<t:FolderId Id="{sub_ref}"/>',
    )

    assert _subjects(view) == ["Bank holiday"]  # the subfolder's own items, not the parent's


# --------------------------------------------------------------------------- #
# Series: never the master, always the occurrences
# --------------------------------------------------------------------------- #


async def test_a_weekly_series_is_its_occurrences_never_the_master(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",  # Monday 09:00 BST
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
    )
    master_id = encode_item_id(mailbox_id, mid)

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    rows = _rows(message)
    assert _subjects(message) == ["Weekly sync"] * 3
    assert _types(message) == ["Occurrence"] * 3
    assert master_id not in {_item_id(row) for row in rows}
    assert all(row.find(_t("Recurrence")) is None for row in rows)  # only a master has the pattern
    assert all(row.find(_t("FirstOccurrence")) is None for row in rows)
    assert _flags(message) == ("3", "true")
    # Each row has its OWN occurrence id: master + the original start.
    assert [decode_occurrence_id(_item_id(row)) for row in rows] == [
        (mailbox_id, mid, _epoch("20261019T080000Z")),
        (mailbox_id, mid, _epoch("20261026T090000Z")),
        (mailbox_id, mid, _epoch("20261102T090000Z")),
    ]
    assert len({_item_id(row) for row in rows}) == 3
    assert [_text(row, "OriginalStart") for row in rows] == [
        "2026-10-19T08:00:00Z",
        "2026-10-26T09:00:00Z",
        "2026-11-02T09:00:00Z",
    ]
    assert [_text(row, "End") for row in rows] == [
        "2026-10-19T09:00:00Z",
        "2026-10-26T10:00:00Z",
        "2026-11-02T10:00:00Z",
    ]


async def test_the_ids_of_a_view_are_the_ids_get_item_takes(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        exceptions={"20261026T090000Z": {"Subject": "Moved sync", "Location": "Room 9"}},
    )
    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")
    rows = _rows(message)
    assert _types(message) == ["Occurrence", "Exception", "Occurrence"]

    for row in rows:
        (got,) = await _client(client).get_item(_item_id(row), shape="AllProperties")
        item = got.find(f"{_m('Items')}/{_t('CalendarItem')}")
        assert item is not None
        for field in ("Subject", "Start", "End", "OriginalStart", "CalendarItemType"):
            assert _text(item, field) == _text(row, field), field
        assert _text(item, "Location") == _text(row, "Location")


async def test_an_edited_occurrence_is_an_exception_with_its_own_fields(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        props={"eas:Calendar:Location": "Room 1"},
        exceptions={
            "20261019T080000Z": {
                "Subject": "Sync (special)",
                "Location": "Boardroom",
                "StartTime": "20261019T090000Z",
                "EndTime": "20261019T103000Z",
            }
        },
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-27T00:00:00Z")

    first, second = _rows(message)
    assert _text(first, "CalendarItemType") == "Exception"
    assert _text(first, "Subject") == "Sync (special)"
    assert _text(first, "Location") == "Boardroom"
    assert (_text(first, "Start"), _text(first, "End")) == (
        "2026-10-19T09:00:00Z",
        "2026-10-19T10:30:00Z",
    )
    assert _text(first, "OriginalStart") == "2026-10-19T08:00:00Z"
    assert _text(first, "RecurrenceId") == "2026-10-19T08:00:00Z"
    assert _original(first) == _epoch("20261019T080000Z")  # named by where the PATTERN put it
    assert _text(second, "CalendarItemType") == "Occurrence"
    assert _text(second, "Subject") == "Weekly sync"
    assert _text(second, "Location") == "Room 1"


async def test_a_deleted_occurrence_is_absent(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        exceptions={"20261026T090000Z": {"Deleted": True}},
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    assert _starts(message) == ["2026-10-19T08:00:00Z", "2026-11-02T09:00:00Z"]
    assert _flags(message) == ("2", "true")


async def test_an_exception_moved_out_of_the_window_is_absent_and_one_moved_in_is_present(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        exceptions={
            # In the window by pattern, moved out of it (to 20 Nov).
            "20261019T080000Z": {
                "Subject": "Moved away",
                "StartTime": "20261120T080000Z",
                "EndTime": "20261120T090000Z",
            },
            # Outside the window by pattern (9 Nov), moved into it (Wed 28 Oct, 15:00).
            "20261109T090000Z": {
                "Subject": "Moved here",
                "StartTime": "20261028T150000Z",
                "EndTime": "20261028T160000Z",
            },
        },
    )
    window = ("2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    message = await _find(client, *window)

    # 19 Oct slot: gone (and NOT replaced by a plain occurrence at the pattern's instant).
    # 26 Oct plain, 28 Oct the moved-in exception, 2 Nov plain.
    assert _starts(message) == [
        "2026-10-26T09:00:00Z",
        "2026-10-28T15:00:00Z",
        "2026-11-02T09:00:00Z",
    ]
    assert _subjects(message) == ["Weekly sync", "Moved here", "Weekly sync"]
    moved_in = _rows(message)[1]
    assert _text(moved_in, "CalendarItemType") == "Exception"
    assert _text(moved_in, "OriginalStart") == "2026-11-09T09:00:00Z"
    assert decode_occurrence_id(_item_id(moved_in)) == (
        mailbox_id,
        mid,
        _epoch("20261109T090000Z"),
    )

    # ... and it is where it moved to that the other window finds the first one.
    later = await _find(client, "2026-11-19T00:00:00Z", "2026-11-21T00:00:00Z")
    assert _subjects(later) == ["Moved away"]
    assert _text(_rows(later)[0], "OriginalStart") == "2026-10-19T08:00:00Z"


async def test_an_occurrence_that_began_before_the_window_but_runs_into_it(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Late shift",
        "20261019T220000Z",
        "20261020T060000Z",  # 8 hours, overnight, every day
        recurrence=EVERY_DAY,
    )

    message = await _find(client, "2026-10-21T00:00:00Z", "2026-10-21T02:00:00Z")

    # Tuesday night's shift (21st 22:00) opens after the window closes; Monday night's, which
    # began on the 20th at 22:00, is still running at 00:00..02:00 on the 21st.
    assert _starts(message) == ["2026-10-20T22:00:00Z"]
    assert _types(message) == ["Occurrence"]


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        # Before the clocks went back on Sun 25 Oct 2026: 09:00 BST is 08:00Z; after, 09:00 GMT.
        (
            ("2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z"),
            ["2026-10-19T08:00:00Z", "2026-10-26T09:00:00Z", "2026-11-02T09:00:00Z"],
        ),
        # Forward again on Sun 28 Mar 2027: Mon 22 Mar 09:00 GMT, then 09:00 BST = 08:00Z.
        (
            ("2027-03-20T00:00:00Z", "2027-04-06T00:00:00Z"),
            ["2027-03-22T09:00:00Z", "2027-03-29T08:00:00Z", "2027-04-05T08:00:00Z"],
        ),
    ],
    ids=["autumn-2026", "spring-2027"],
)
async def test_a_series_keeps_its_own_wall_clock_across_the_uk_clock_changes(
    ews: Fixture, window: tuple[str, str], expected: list[str]
) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",  # Monday 09:00 London time
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
    )

    message = await _find(client, *window)

    assert _starts(message) == expected
    # The length is the series' too (an hour of wall clock either side of the change).
    for row in _rows(message):
        start = datetime.strptime(_text(row, "Start") or "", "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(_text(row, "End") or "", "%Y-%m-%dT%H:%M:%SZ")
        assert (end - start).total_seconds() == 3600


async def test_the_window_edge_decides_an_occurrence_on_a_clock_change_day(ews: Fixture) -> None:
    """Mon 26 Oct 09:00 GMT is 09:00Z: a window ending at 09:00Z has not reached it, but would
    have (an hour earlier by the clock) had the series stayed on summer time."""
    factory, client = ews
    _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
    )

    not_yet = await _find(client, "2026-10-26T00:00:00Z", "2026-10-26T09:00:00Z")
    assert _starts(not_yet) == []
    reached = await _find(client, "2026-10-26T00:00:00Z", "2026-10-26T09:00:01Z")
    assert _starts(reached) == ["2026-10-26T09:00:00Z"]
    # And one that has begun but not ended is in a window opening at its start...
    inside = await _find(client, "2026-10-26T09:30:00Z", "2026-10-26T12:00:00Z")
    assert _starts(inside) == ["2026-10-26T09:00:00Z"]
    # ... but not in one opening at its end.
    after = await _find(client, "2026-10-26T10:00:00Z", "2026-10-26T12:00:00Z")
    assert _starts(after) == []


async def test_a_counted_series_stops_and_a_deleted_occurrence_still_counts(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Five weeks",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=5),
        zone="Europe/London",
        exceptions={"20261012T080000Z": {"Deleted": True}},  # the first is gone
    )

    message = await _find(client, "2026-10-01T00:00:00Z", "2027-01-01T00:00:00Z")

    # 5 slots: 12, 19, 26 Oct, 2, 9 Nov. The deleted 12th still used one.
    assert _starts(message) == [
        "2026-10-19T08:00:00Z",
        "2026-10-26T09:00:00Z",
        "2026-11-02T09:00:00Z",
        "2026-11-09T09:00:00Z",
    ]


async def test_a_series_that_ends_on_a_date_gives_nothing_after_it(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Term",
        "20261005T100000Z",
        "20261005T103000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, until="20261027T000000Z"),
    )

    message = await _find(client, "2026-10-01T00:00:00Z", "2027-01-01T00:00:00Z")

    assert _starts(message) == [
        "2026-10-05T10:00:00Z",
        "2026-10-12T10:00:00Z",
        "2026-10-19T10:00:00Z",
        "2026-10-26T10:00:00Z",
    ]


async def test_a_window_before_the_series_begins_is_empty(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Starts later", "20261102T100000Z", "20261102T110000Z", recurrence=MONDAYS)

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-31T00:00:00Z")

    assert _rows(message) == []


async def test_an_all_day_series_is_all_day_occurrences(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Bin day",
        "20261019T000000Z",
        "20261020T000000Z",
        recurrence=MONDAYS,
        all_day=True,
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    assert _starts(message) == [
        "2026-10-19T00:00:00Z",
        "2026-10-26T00:00:00Z",
        "2026-11-02T00:00:00Z",
    ]
    assert {_text(row, "IsAllDayEvent") for row in _rows(message)} == {"true"}


async def test_a_monthly_series_and_singles_interleave_by_start(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Rent",
        "20260901T090000Z",
        "20260901T093000Z",
        recurrence=Recurrence(type=MONTHLY, interval=1, day_of_month=1),
    )
    _seed(factory, "Mid-month", "20261015T100000Z", "20261015T110000Z")
    _seed(factory, "Month end", "20261130T100000Z", "20261130T110000Z")

    message = await _find(client, "2026-10-01T00:00:00Z", "2026-12-31T00:00:00Z")

    assert _subjects(message) == ["Rent", "Mid-month", "Rent", "Month end", "Rent"]
    assert _types(message) == ["Occurrence", "Single", "Occurrence", "Single", "Occurrence"]
    assert _starts(message)[0::2] == [
        "2026-10-01T09:00:00Z",
        "2026-11-01T09:00:00Z",
        "2026-12-01T09:00:00Z",
    ]


async def test_two_series_do_not_share_occurrence_ids(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "A", "20261019T100000Z", "20261019T110000Z", recurrence=MONDAYS)
    _seed(factory, "B", "20261019T100000Z", "20261019T110000Z", recurrence=MONDAYS)

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    ids = [_item_id(row) for row in _rows(message)]
    assert len(ids) == 6 and len(set(ids)) == 6


async def test_a_plain_find_item_without_the_view_still_returns_the_master(ews: Fixture) -> None:
    """The view is opt-in: FindItem without it lists the stored items, a series once."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20261012T080000Z", "20261012T090000Z",
                            recurrence=MONDAYS, zone="Europe/London")  # fmt: skip

    (message,) = await _client(client).find_item("calendar", shape="Default")

    (row,) = _rows(message)
    assert _item_id(row) == encode_item_id(mailbox_id, mid)
    assert _text(row, "CalendarItemType") == "RecurringMaster"


async def test_a_series_this_server_cannot_expand_still_shows_as_its_own_times(
    ews: Fixture,
) -> None:
    """A garbage stored pattern is not a series: it reads as the one-off its times make it (what
    free/busy does) rather than vanishing from the calendar or faulting the request."""
    factory, client = ews
    _seed(
        factory,
        "Odd one",
        "20261020T100000Z",
        "20261020T110000Z",
        props={"eas:Calendar:_recurrence": "{not json"},
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z")

    assert _code(message) == "NoError"
    assert _subjects(message) == ["Odd one"]


# --------------------------------------------------------------------------- #
# The organizer's copy and an attendee's copy
# --------------------------------------------------------------------------- #


def _guest(address: str, status: int | None = None) -> Recipient:
    return Recipient(
        recipient_type=RecipientType.TO,
        email_address=address,
        display_name=address.split("@")[0],
        attendee_status=status,
        attendee_type=1,
    )


async def test_the_organizers_copy_of_a_meeting_series(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Planning",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        props={
            "eas:Calendar:MeetingStatus": "1",
            "eas:Calendar:OrganizerEmail": ALICE,
            "eas:Calendar:OrganizerName": "Alice Example",
        },
        recipients=(_guest("carol@remote.example", 3),),
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    rows = _rows(message)
    assert len(rows) == 3
    for row in rows:
        assert _text(row, "IsMeeting") == "true"
        assert _text(row, "MyResponseType") == "Organizer"
        assert _text(row, "Organizer/Mailbox/EmailAddress") == ALICE
        assert _text(row, "RequiredAttendees/Attendee/Mailbox/EmailAddress") == (
            "carol@remote.example"
        )
        assert _text(row, "RequiredAttendees/Attendee/ResponseType") == "Accept"


async def test_an_attendees_copy_answers_per_occurrence(ews: Fixture) -> None:
    """The attendee accepted the series and declined ONE occurrence on its own: the view says
    Accept for the others and Decline for that one; an unanswered series says NoResponseReceived."""
    factory, client = ews
    organizer = {
        "eas:Calendar:MeetingStatus": "3",
        "eas:Calendar:OrganizerEmail": "carol@remote.example",
        "eas:Calendar:OrganizerName": "Carol",
    }
    _seed(
        factory,
        "Answered series",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        props={**organizer, "eas:Calendar:ResponseType": "3"},
        exceptions={"20261026T090000Z": {"ResponseType": 4}},
        recipients=(_guest(ALICE, 3),),
    )
    _seed(
        factory,
        "Unanswered series",
        "20261013T080000Z",
        "20261013T090000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=4),
        zone="Europe/London",
        props=organizer,
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")

    answered = [row for row in _rows(message) if _text(row, "Subject") == "Answered series"]
    assert [_text(row, "MyResponseType") for row in answered] == ["Accept", "Decline", "Accept"]
    assert [_text(row, "CalendarItemType") for row in answered] == [
        "Occurrence",
        "Exception",
        "Occurrence",
    ]
    unanswered = [row for row in _rows(message) if _text(row, "Subject") == "Unanswered series"]
    assert len(unanswered) == 2  # Tue 20 and Tue 27 Oct; 3 Nov opens after the window closes
    assert {_text(row, "MyResponseType") for row in unanswered} == {"NoResponseReceived"}
    for row in answered + unanswered:
        assert _text(row, "IsMeeting") == "true"
        assert _text(row, "Organizer/Mailbox/EmailAddress") == "carol@remote.example"


async def test_a_personal_appointment_has_no_response_type(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Mine", "20261020T100000Z", "20261020T110000Z", recurrence=MONDAYS)

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-27T00:00:00Z")

    assert {_text(row, "IsMeeting") for row in _rows(message)} == {"false"}
    assert all(row.find(_t("MyResponseType")) is None for row in _rows(message))


# --------------------------------------------------------------------------- #
# The item shape
# --------------------------------------------------------------------------- #

SERIES = {
    "subject": "Weekly sync",
    "start": "20261012T080000Z",
    "end": "20261012T090000Z",
}


def _weekly_with_one_exception(factory: sessionmaker[Session]) -> tuple[int, int]:
    return _seed(
        factory,
        SERIES["subject"],
        SERIES["start"],
        SERIES["end"],
        recurrence=MONDAYS,
        zone="Europe/London",
        props={"eas:Calendar:Location": "Room 1"},
        exceptions={"20261026T090000Z": {"Subject": "Moved sync", "Location": "Room 9"}},
    )


async def test_idonly_is_the_occurrence_id_and_nothing_else(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _weekly_with_one_exception(factory)

    message = await _find(
        client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z", shape=_shape("IdOnly")
    )

    rows = _rows(message)
    assert [_names(row) for row in rows] == [["ItemId"]] * 3
    assert [decode_occurrence_id(_item_id(row)) for row in rows] == [
        (mailbox_id, mid, _epoch(original))
        for original in ("20261019T080000Z", "20261026T090000Z", "20261102T090000Z")
    ]
    for row in rows:
        node = row.find(_t("ItemId"))
        assert node is not None and node.get("ChangeKey")  # the master's, as a GetItem answers


async def test_idonly_plus_the_properties_a_client_asks_for(ews: Fixture) -> None:
    """Outlook / OWA / exchangelib ask IdOnly + the calendar fields: each occurrence carries
    exactly those, with its own values, in the type's schema order."""
    factory, client = ews
    _weekly_with_one_exception(factory)
    asked = (
        "calendar:Start",
        "item:Subject",
        "calendar:End",
        "calendar:Location",
        "calendar:CalendarItemType",
        "calendar:OriginalStart",
        "calendar:IsAllDayEvent",
    )

    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-11-03T00:00:00Z",
        shape=_shape("IdOnly", asked),
    )

    rows = _rows(message)
    assert len(rows) == 3
    for row in rows:
        names = _names(row)
        assert names[0] == "ItemId"
        assert set(names[1:]) == {
            "Subject",
            "Start",
            "End",
            "Location",
            "CalendarItemType",
            "OriginalStart",
            "IsAllDayEvent",
        }
        assert names == ["ItemId", *in_schema_order("CalendarItemType", names[1:])]
    plain, edited, _last = rows
    assert (_text(plain, "Subject"), _text(plain, "Location")) == ("Weekly sync", "Room 1")
    assert (_text(edited, "Subject"), _text(edited, "Location")) == ("Moved sync", "Room 9")
    assert [_text(row, "CalendarItemType") for row in rows] == [
        "Occurrence",
        "Exception",
        "Occurrence",
    ]
    assert _text(edited, "OriginalStart") == "2026-10-26T09:00:00Z"
    assert _text(edited, "Start") == "2026-10-26T09:00:00Z"


async def test_idonly_meeting_fields_of_an_occurrence(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Answered series",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        props={
            "eas:Calendar:MeetingStatus": "3",
            "eas:Calendar:OrganizerEmail": "carol@remote.example",
            "eas:Calendar:ResponseType": "3",
            "eas:Calendar:Reminder": "15",
        },
        exceptions={"20261026T090000Z": {"ResponseType": 2}},
    )
    asked = (
        "calendar:MyResponseType",
        "calendar:IsRecurring",
        "calendar:RecurrenceId",
        "item:ReminderDueBy",
        "calendar:UID",
    )

    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-28T00:00:00Z",
        shape=_shape("IdOnly", asked),
    )

    first, second = _rows(message)
    assert [_text(row, "MyResponseType") for row in (first, second)] == ["Accept", "Tentative"]
    assert [_text(row, "RecurrenceId") for row in (first, second)] == [
        "2026-10-19T08:00:00Z",
        "2026-10-26T09:00:00Z",
    ]
    # ReminderDueBy follows the occurrence's start, not the master's.
    assert [_text(row, "ReminderDueBy") for row in (first, second)] == [
        "2026-10-19T07:45:00Z",
        "2026-10-26T08:45:00Z",
    ]
    for row in (first, second):
        names = _names(row)
        assert names == ["ItemId", *in_schema_order("CalendarItemType", names[1:])]


@pytest.mark.parametrize("base", ["Default", "AllProperties"])
async def test_default_and_all_properties_shapes_are_whole_calendar_items(
    ews: Fixture, base: str
) -> None:
    factory, client = ews
    _weekly_with_one_exception(factory)

    message = await _find(
        client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z", shape=_shape(base)
    )

    for row in _rows(message):
        names = _names(row)
        assert {"ItemId", "Subject", "Start", "End", "CalendarItemType", "OriginalStart"} <= set(
            names
        )
        assert names == ["ItemId", *in_schema_order("CalendarItemType", names[1:])]
        assert row.find(_t("Recurrence")) is None


async def test_a_requested_extended_property_comes_with_each_occurrence(ews: Fixture) -> None:
    factory, client = ews
    _weekly_with_one_exception(factory)
    shape = (
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        '<t:FieldURI FieldURI="item:Subject"/>'
        '<t:ExtendedFieldURI PropertyTag="0x1090" PropertyType="Integer"/>'
        "</t:AdditionalProperties></m:ItemShape>"
    )

    message = await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z", shape=shape)

    assert _code(message) == "NoError"
    assert _subjects(message) == ["Weekly sync", "Moved sync", "Weekly sync"]


# --------------------------------------------------------------------------- #
# MaxEntriesReturned, IncludesLastItemInRange, the server's own cap
# --------------------------------------------------------------------------- #


async def test_max_entries_returned_truncates_by_start_and_says_so(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly",
        "20261005T100000Z",
        "20261005T110000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=5),
    )

    cut = await _find(client, "2026-10-01T00:00:00Z", "2026-12-01T00:00:00Z", max_entries="2")
    assert _starts(cut) == ["2026-10-05T10:00:00Z", "2026-10-12T10:00:00Z"]  # the EARLIEST two
    assert _flags(cut) == ("5", "false")  # 5 in the window; these are not all of them

    exactly = await _find(client, "2026-10-01T00:00:00Z", "2026-12-01T00:00:00Z", max_entries="5")
    assert len(_rows(exactly)) == 5
    assert _flags(exactly) == ("5", "true")

    roomy = await _find(client, "2026-10-01T00:00:00Z", "2026-12-01T00:00:00Z", max_entries="50")
    assert len(_rows(roomy)) == 5
    assert _flags(roomy) == ("5", "true")


@pytest.mark.parametrize("bad", ["0", "-3", "many", "1.5", ""])
async def test_max_entries_returned_that_is_not_a_positive_count_is_refused(
    ews: Fixture, bad: str
) -> None:
    _factory, client = ews
    message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z", max_entries=bad)
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidPagingMaxRows"


async def test_the_server_caps_a_view_at_a_thousand_rows(ews: Fixture) -> None:
    """Two daily series over a two-year window are 1458 occurrences. A view has no offset to page
    with, so the answer is the first 1000 by start, flagged as not reaching the end."""
    factory, client = ews
    _seed(factory, "Daily A", "20260101T090000Z", "20260101T093000Z", recurrence=EVERY_DAY)
    _seed(factory, "Daily B", "20260101T100000Z", "20260101T103000Z", recurrence=EVERY_DAY)

    message = await _find(
        client, "2026-01-01T00:00:00Z", "2027-12-31T00:00:00Z", shape=_shape("IdOnly")
    )

    assert len(_rows(message)) == 1000
    total, includes_last = _flags(message)
    assert includes_last == "false"
    assert total == "1458"  # 729 days (2026-01-01 .. 2027-12-30) x 2 series
    # Asking for more than the cap is still the cap.
    asked_more = await _find(
        client,
        "2026-01-01T00:00:00Z",
        "2027-12-31T00:00:00Z",
        max_entries="5000",
        shape=_shape("IdOnly"),
    )
    assert len(_rows(asked_more)) == 1000


# --------------------------------------------------------------------------- #
# The window's errors
# --------------------------------------------------------------------------- #


async def test_end_before_start_is_refused(ews: Fixture) -> None:
    _factory, client = ews
    message = await _find(client, "2026-10-26T00:00:00Z", "2026-10-19T00:00:00Z")
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorCalendarEndDateIsEarlierThanStartDate"
    assert message.find(_m("RootFolder")) is None


async def test_an_empty_window_matches_only_what_spans_the_instant(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Spans", "20261020T090000Z", "20261020T110000Z")
    _seed(factory, "Starts there", "20261020T100000Z", "20261020T110000Z")
    _seed(factory, "Ends there", "20261020T090000Z", "20261020T100000Z")

    message = await _find(client, "2026-10-20T10:00:00Z", "2026-10-20T10:00:00Z")

    assert _code(message) == "NoError"
    assert _subjects(message) == ["Spans"]


async def test_an_empty_window_judges_a_series_by_the_same_rule(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        "Weekly",
        "20261019T090000Z",
        "20261019T100000Z",
        recurrence=MONDAYS,
        exceptions={
            "20261026T090000Z": {"StartTime": "20261026T140000Z", "EndTime": "20261026T150000Z"}
        },
    )

    spanning = await _find(client, "2026-10-19T09:30:00Z", "2026-10-19T09:30:00Z")
    assert _starts(spanning) == ["2026-10-19T09:00:00Z"]
    assert _types(spanning) == ["Occurrence"]
    for edge in (
        "2026-10-19T09:00:00Z",
        "2026-10-19T10:00:00Z",
    ):  # begins / ends there: not spanned
        assert _rows(await _find(client, edge, edge)) == []
    # An exception moved to 14:00 spans 14:30, and the pattern's 09:00 slot does not.
    moved = await _find(client, "2026-10-26T14:30:00Z", "2026-10-26T14:30:00Z")
    assert _types(moved) == ["Exception"]
    assert _rows(await _find(client, "2026-10-26T09:30:00Z", "2026-10-26T09:30:00Z")) == []


async def test_a_window_of_up_to_two_years_is_allowed_and_wider_is_too_big(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Far", "20281020T100000Z", "20281020T110000Z")

    exactly = await _find(client, "2026-10-21T00:00:00Z", "2028-10-21T00:00:00Z")
    assert _code(exactly) == "NoError"
    assert _subjects(exactly) == ["Far"]

    wider = await _find(client, "2026-10-21T00:00:00Z", "2028-10-21T00:00:01Z")
    assert wider.get("ResponseClass") == "Error"
    assert _code(wider) == "ErrorCalendarViewRangeTooBig"


async def test_two_years_from_a_leap_day(ews: Fixture) -> None:
    _factory, client = ews
    ok = await _find(client, "2028-02-29T00:00:00Z", "2030-02-28T00:00:00Z")
    assert _code(ok) == "NoError"
    too_big = await _find(client, "2028-02-29T00:00:00Z", "2030-03-01T00:00:00Z")
    assert _code(too_big) == "ErrorCalendarViewRangeTooBig"


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("0001-01-01T00:00:00Z", "2026-10-26T00:00:00Z"),
        ("0001-01-01T00:00:00", "2026-10-26T00:00:00"),
        ("2026-10-19T00:00:00Z", "9999-12-31T23:59:59Z"),
        ("2026-10-19T00:00:00Z", "9999-12-31T23:59:59.9999999Z"),
        ("0001-01-01T00:00:00+01:00", "0001-01-02T00:00:00Z"),
    ],
    ids=["min-start", "min-start-zoneless", "max-end", "max-end-fraction", "min-with-offset"],
)
async def test_the_calendars_extreme_dates_are_out_of_range(
    ews: Fixture, start: str, end: str
) -> None:
    _factory, client = ews
    message = await _find(client, start, end)
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorValueOutOfRange"


@pytest.mark.parametrize(
    "attrs",
    [
        'EndDate="2026-10-26T00:00:00Z"',
        'StartDate="2026-10-19T00:00:00Z"',
        'StartDate="" EndDate="2026-10-26T00:00:00Z"',
        'StartDate="tomorrow" EndDate="2026-10-26T00:00:00Z"',
        'StartDate="2026-10-19" EndDate="2026-10-26"',
        'StartDate="2026-13-45T00:00:00Z" EndDate="2026-10-26T00:00:00Z"',
    ],
    ids=["no-start", "no-end", "empty-start", "not-a-date", "date-only", "month-13"],
)
async def test_a_missing_or_malformed_date_breaks_the_schema(ews: Fixture, attrs: str) -> None:
    _factory, client = ews
    message = await _find(client, "", "", view_attrs=attrs)
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorSchemaValidation"


@pytest.mark.parametrize("folder", ["inbox", "tasks", "contacts", "drafts", "sentitems", "notes"])
async def test_a_folder_that_is_not_a_calendar_is_refused(ews: Fixture, folder: str) -> None:
    _factory, client = ews
    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-26T00:00:00Z",
        folder=f'<t:DistinguishedFolderId Id="{folder}"/>',
    )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorCalendarFolderIsInvalidForCalendarView"


async def test_a_batch_answers_each_parent_folder_alone(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Dentist", "20261020T130000Z", "20261020T140000Z")

    calendar, inbox, missing = await _find_all(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-26T00:00:00Z",
        folders=(
            '<t:DistinguishedFolderId Id="calendar"/>'
            '<t:DistinguishedFolderId Id="inbox"/>'
            '<t:FolderId Id="not-a-folder"/>'
        ),
    )

    assert _subjects(calendar) == ["Dentist"]
    assert _code(inbox) == "ErrorCalendarFolderIsInvalidForCalendarView"
    assert _code(missing) == "ErrorFolderNotFound"


# --------------------------------------------------------------------------- #
# Reading the dates
# --------------------------------------------------------------------------- #


async def test_offsets_are_read_as_written(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Noon UTC", "20261020T120000Z", "20261020T130000Z")

    # 2026-10-20T14:00+02:00 is 12:00Z: a window opening there contains the hour.
    hit = await _find(client, "2026-10-20T14:00:00+02:00", "2026-10-20T15:00:00+02:00")
    assert _subjects(hit) == ["Noon UTC"]
    miss = await _find(client, "2026-10-20T14:00:00-02:00", "2026-10-20T15:00:00-02:00")
    assert _subjects(miss) == []  # that is 16:00Z


async def test_zone_less_dates_are_utc_without_a_time_zone_context(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Noon UTC", "20261020T120000Z", "20261020T130000Z")

    message = await _find(client, "2026-10-20T12:30:00", "2026-10-20T14:00:00")

    assert _subjects(message) == ["Noon UTC"]
    before = await _find(client, "2026-10-20T13:00:00", "2026-10-20T14:00:00")
    assert _subjects(before) == []


async def test_zone_less_dates_are_local_to_the_time_zone_context(ews: Fixture) -> None:
    factory, client = ews
    # 12:00-13:00 UTC on 20 Oct 2026 is 13:00-14:00 London time (BST).
    _seed(factory, "Lunch", "20261020T120000Z", "20261020T130000Z")

    # In London, a window 13:30-15:00 local (12:30Z..14:00Z) overlaps it ...
    inside = await _find(
        client, "2026-10-20T13:30:00", "2026-10-20T15:00:00", header_xml=LONDON_CONTEXT
    )
    assert _subjects(inside) == ["Lunch"]
    # ... and 14:00-15:00 local (13:00Z..14:00Z) starts when it has ended.
    after = await _find(
        client, "2026-10-20T14:00:00", "2026-10-20T15:00:00", header_xml=LONDON_CONTEXT
    )
    assert _subjects(after) == []
    # A value with a zone designator ignores the context.
    explicit = await _find(
        client, "2026-10-20T12:30:00Z", "2026-10-20T14:00:00Z", header_xml=LONDON_CONTEXT
    )
    assert _subjects(explicit) == ["Lunch"]


# --------------------------------------------------------------------------- #
# Other elements of the request
# --------------------------------------------------------------------------- #


async def test_a_query_sort_or_restriction_is_not_applied_to_the_view(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The spec gives a CalendarView no restriction, sort or query: the window by start is what
    comes back (and the extras are logged, not an error that would break the caller)."""
    factory, client = ews
    _seed(factory, "Zebra", "20261020T090000Z", "20261020T100000Z")
    _seed(factory, "Apple", "20261021T090000Z", "20261021T100000Z")
    sort = (
        '<m:SortOrder><t:FieldOrder Order="Ascending"><t:FieldURI FieldURI="item:Subject"/>'
        "</t:FieldOrder></m:SortOrder>"
    )

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.finditem"):
        message = await _find(client, "2026-10-19T00:00:00Z", "2026-10-26T00:00:00Z", extra=sort)

    assert _subjects(message) == ["Zebra", "Apple"]  # by start, not by subject
    assert any("m:CalendarView with m:SortOrder" in r.message for r in caplog.records)


async def test_a_calendar_view_wins_over_a_paging_view_sent_with_it(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Dentist", "20261020T130000Z", "20261020T140000Z")

    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-26T00:00:00Z",
        extra='<m:IndexedPageItemView MaxEntriesReturned="-5" Offset="-1" BasePoint="Middle"/>',
    )

    assert _subjects(message) == ["Dentist"]


# --------------------------------------------------------------------------- #
# A delegate's view
# --------------------------------------------------------------------------- #


def _boss_calendar() -> str:
    return (
        '<t:DistinguishedFolderId Id="calendar">'
        f"<t:Mailbox><t:EmailAddress>{BOSS}</t:EmailAddress></t:Mailbox>"
        "</t:DistinguishedFolderId>"
    )


def _grant_reviewer(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as store:
        boss = store.scalar(select(User).where(User.primary_address == BOSS))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(store, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(store, calendar, "Reviewer", ASST)


async def test_a_reviewer_sees_the_occurrences_of_a_private_series_masked(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Secret 1:1",
        "20261012T080000Z",
        "20261012T090000Z",
        owner=BOSS,
        recurrence=MONDAYS,
        zone="Europe/London",
        props={"eas:Calendar:Sensitivity": "2"},
    )
    _seed(factory, "Team lunch", "20261020T120000Z", "20261020T130000Z", owner=BOSS)
    _grant_reviewer(factory)

    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-28T00:00:00Z",
        folder=_boss_calendar(),
        user=ASST,
    )

    rows = _rows(message)
    assert [_text(row, "Subject") for row in rows] == [
        "Private Appointment",
        "Team lunch",
        "Private Appointment",
    ]
    private = [row for row in rows if _text(row, "Subject") == "Private Appointment"]
    assert [decode_occurrence_id(_item_id(row)) for row in private] == [
        (mailbox_id, mid, _epoch("20261019T080000Z")),
        (mailbox_id, mid, _epoch("20261026T090000Z")),
    ]
    assert _flags(message) == ("3", "true")


async def test_someone_without_access_to_the_calendar_gets_no_view_of_it(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "Team lunch", "20261020T120000Z", "20261020T130000Z", owner=BOSS)

    message = await _find(
        client,
        "2026-10-19T00:00:00Z",
        "2026-10-28T00:00:00Z",
        folder=_boss_calendar(),
        user=ASST,
    )

    assert message.get("ResponseClass") == "Error"
    assert message.find(_m("RootFolder")) is None


# --------------------------------------------------------------------------- #
# The store is untouched by a view
# --------------------------------------------------------------------------- #


async def test_a_view_does_not_change_the_calendar(ews: Fixture) -> None:
    factory, client = ews
    _mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        recurrence=MONDAYS,
        zone="Europe/London",
        exceptions={"20261026T090000Z": {"Subject": "Moved sync"}},
    )

    def snapshot() -> tuple[int, str]:
        with session_scope(factory) as store:
            item = store.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            raw = next(p.value_text for p in item.properties if p.prop_key.endswith("_exceptions"))
            return item.change_number, raw or ""

    before = snapshot()
    await _find(client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z")
    await _find(
        client, "2026-10-19T00:00:00Z", "2026-11-03T00:00:00Z", shape=_shape("AllProperties")
    )

    assert snapshot() == before  # no write, no change number bumped: a view only reads
