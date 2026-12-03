"""The EAS ``email:MeetingRequest`` carries the whole meeting.

[MS-ASEMAIL] 2.2.2.48: a series request has its ``Recurrences`` and ``InstanceType`` 1; one for ONE
occurrence an ``InstanceType`` of 2 / 3 / 4 and its ``RecurrenceId`` ("the server MUST include this
element ... to indicate a single instance exception", 2.2.2.61); the invitation's alert
(``Reminder``, in seconds), privacy class (``Sensitivity``), intended busy status (``BusyStatus``),
organizer (named, as the samples of 4.1.5 have it) and whether counter-proposals are allowed ride
too. The element PLACEMENT is the 16.x one ([MS-ASEMAIL] 2.2.2.48): ``MeetingMessageType``
and ``calendar:UID`` are children of the MeetingRequest, in place of ``GlobalObjId``.

An out-of-date request is ``MeetingMessageType`` 4 ("a newer meeting request or meeting update was
received after this message"), and answering it with MeetingResponse changes nothing
([MS-OXOCAL] 3.1.4.8.1).
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import date_invitation_mail, google_mail, outlook_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return deliver(session, mailbox, raw).mid


def _inbox(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == "inbox"))
        assert fid is not None
        return str(fid)


def _tags(node: Element) -> list[str]:
    return [child.tag for child in node.children]


def _text(node: Element, tag: str) -> str | None:
    child = node.find(tag)
    return child.text if child is not None else None


def _mr_text(app: Element, tag: str) -> str | None:
    """A child of the item's ``email:MeetingRequest`` block (16.x keeps MeetingMessageType and
    calendar:UID inside it, [MS-ASEMAIL] 2.2.2.48)."""
    block = app.find("MeetingRequest")
    return _text(block, tag) if block is not None else None


async def _meeting_requests(
    factory: sessionmaker[Session], client: TestClient
) -> dict[str, Element]:
    """Each meeting message in the Inbox as the phone's Sync reads it (ServerId -> its data)."""
    inbox = _inbox(factory)
    eas_client = EasClient(client, username=ALICE, password="pw")
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    assert key0 is not None
    read = await eas_client.sync(inbox, key0, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    found: dict[str, Element] = {}
    for add in commands.children:
        data = add.find("ApplicationData")
        server_id = _text(add, "ServerId")
        if data is not None and server_id is not None and data.find("MeetingRequest") is not None:
            found[server_id] = data
    return found


# --------------------------------------------------------------------------- #
# A series
# --------------------------------------------------------------------------- #

#: Email.xsd's MeetingRequest sequence (the first ``choice`` alternative, as the server places it)
XSD_ORDER = [
    "AllDayEvent",
    "StartTime",
    "DtStamp",
    "EndTime",
    "InstanceType",
    "Location",
    "Organizer",
    "RecurrenceId",
    "Reminder",
    "ResponseRequested",
    "Recurrences",
    "Sensitivity",
    "BusyStatus",
    "TimeZone",
    "GlobalObjId",
    "DisallowNewTimeProposal",
]


def _series_invite(**calendar: Any) -> bytes:
    return google_mail(
        ALICE,
        uid="b8-eas-series",
        summary="Weekly sync",
        rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=6",
        privacy="PRIVATE",
        alarm="-PT30M",
        transp="TRANSPARENT",
        dtstamp="20261013T120000Z",
        **calendar,
    )


async def test_a_series_request_carries_its_pattern_and_what_the_invitation_said(
    eas: Fixture,
) -> None:
    factory, client = eas
    _deliver(factory, _series_invite())

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None

    assert _text(mr, "InstanceType") == "1"
    assert _text(mr, "Reminder") == "1800"  # seconds
    assert _text(mr, "Sensitivity") == "2"  # PRIVATE
    assert _text(mr, "BusyStatus") == "0"  # TRANSPARENT: the organizer intends Free
    assert _text(mr, "DisallowNewTimeProposal") == "0"
    assert _text(mr, "DtStamp") == "2026-10-13T12:00:00.000Z"  # the organizer's DTSTAMP
    assert _text(mr, "Organizer") == "Gus Google <gus.google@gmail.example>"
    assert mr.find("RecurrenceId") is None  # a series' own message names no occurrence
    recurrence = mr.find("Recurrences")
    assert recurrence is not None and len(recurrence.children) == 1
    pattern = recurrence.children[0]
    assert pattern.tag == "Recurrence"
    assert _text(pattern, "Type") == "1" and _text(pattern, "Interval") == "1"
    assert _text(pattern, "Occurrences") == "6" and pattern.find("Until") is None
    assert _text(pattern, "DayOfWeek") == "4"  # Tuesday
    assert _text(pattern, "FirstDayOfWeek") == "0"
    # Email.xsd's order: the pattern's children are not the Calendar namespace's
    assert _tags(pattern) == ["Type", "Interval", "Occurrences", "DayOfWeek", "FirstDayOfWeek"]
    present = [tag for tag in _tags(mr) if tag in XSD_ORDER]
    assert present == [tag for tag in XSD_ORDER if tag in present]


async def test_the_element_placement_is_unchanged_k19(eas: Fixture) -> None:
    """16.x shape ([MS-ASEMAIL] 2.2.2.48): calendar:UID and email2:MeetingMessageType are
    children of the MeetingRequest block, airsyncbase:Location replaces email:Location, and
    GlobalObjId is not sent. (It pinned the pre-16.0 placement until the iPhone's 16.1
    Calendar flow and S04 TC02/08/09/12/16 asked for the spec's.)"""
    factory, client = eas
    _deliver(factory, _series_invite())

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None

    assert mr.find("GlobalObjId") is None
    names = [(child.ns, child.tag) for child in mr.children]
    assert ("Email", "Location") not in names and ("AirSyncBase", "Location") in names
    assert _text(mr, "MeetingMessageType") == "1"
    assert _text(mr, "UID") == "b8-eas-series"
    assert app.find("MeetingMessageType") is None and app.find("UID") is None


async def test_a_monthly_pattern_follows_email_xsd_order(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, google_mail(ALICE, uid="b8-monthly", rrule="FREQ=MONTHLY;BYDAY=3TU;COUNT=4"))

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None
    recurrences = mr.find("Recurrences")
    assert recurrences is not None
    pattern = recurrences.children[0]

    assert _tags(pattern) == [
        "Type",
        "Interval",
        "Occurrences",
        "WeekOfMonth",
        "DayOfWeek",
        "CalendarType",
    ]
    assert (_text(pattern, "Type"), _text(pattern, "WeekOfMonth")) == ("3", "3")


async def test_an_alarm_too_long_for_the_element_is_left_out(eas: Fixture) -> None:
    """``email:Reminder`` is an unsignedShort of seconds: an alert of a day does not fit, and a
    wrong alert would be worse than none (the calendar copy has the real one)."""
    factory, client = eas
    _deliver(factory, google_mail(ALICE, uid="b8-day-alarm", alarm="-P1D"))
    _deliver(factory, google_mail(ALICE, uid="b8-hour-alarm", alarm="-PT1H"))

    requests = await _meeting_requests(factory, client)
    by_uid = {_mr_text(app, "UID"): app.find("MeetingRequest") for app in requests.values()}

    day, hour = by_uid["b8-day-alarm"], by_uid["b8-hour-alarm"]
    assert day is not None and hour is not None
    assert day.find("Reminder") is None
    assert _text(hour, "Reminder") == "3600"


async def test_an_organizer_that_forbids_counter_proposals_says_so(eas: Fixture) -> None:
    factory, client = eas
    raw = outlook_mail(ALICE, uid="b8-nocounter").replace(
        b"X-MICROSOFT-DISALLOW-COUNTER:FALSE", b"X-MICROSOFT-DISALLOW-COUNTER:TRUE"
    )
    _deliver(factory, raw)

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None

    assert _text(mr, "DisallowNewTimeProposal") == "1"
    assert _text(mr, "BusyStatus") == "2"  # Exchange: BUSYSTATUS:TENTATIVE, INTENDEDSTATUS:BUSY
    assert _text(mr, "Sensitivity") == "0"


# --------------------------------------------------------------------------- #
# ONE occurrence
# --------------------------------------------------------------------------- #


def _occurrence(**calendar: Any) -> bytes:
    return google_mail(
        ALICE,
        uid="b8-eas-series",
        summary="Weekly sync",
        recurrence_id="20261027T110000",
        start="20261027T140000",
        end="20261027T150000",
        sequence=1,
        dtstamp="20261013T130000Z",
        **calendar,
    )


async def test_a_request_for_one_occurrence_names_it_and_is_an_exception(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _series_invite())
    _deliver(factory, _occurrence())

    requests = await _meeting_requests(factory, client)
    occurrence = next(
        app.find("MeetingRequest")
        for app in requests.values()
        if (mr := app.find("MeetingRequest")) is not None and mr.find("RecurrenceId") is not None
    )
    assert occurrence is not None

    assert _text(occurrence, "InstanceType") == "3"  # the series copy holds an edit of it
    assert _text(occurrence, "RecurrenceId") == "2026-10-27T11:00:00.000Z"
    assert _text(occurrence, "StartTime") == "2026-10-27T14:00:00.000Z"  # where it was moved to
    assert occurrence.find("Recurrences") is None
    present = [tag for tag in _tags(occurrence) if tag in XSD_ORDER]
    assert present == [tag for tag in XSD_ORDER if tag in present]


async def test_an_occurrence_whose_series_is_not_here_is_an_orphan(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _occurrence())

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None

    assert _text(mr, "InstanceType") == "4"
    assert _text(mr, "RecurrenceId") == "2026-10-27T11:00:00.000Z"


async def test_a_single_meeting_is_instance_type_0(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, outlook_mail(ALICE, uid="b8-single"))

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None

    assert _text(mr, "InstanceType") == "0"
    assert mr.find("Recurrences") is None and mr.find("RecurrenceId") is None


# --------------------------------------------------------------------------- #
# A cancellation
# --------------------------------------------------------------------------- #


async def test_a_cancellation_names_what_it_cancels(eas: Fixture) -> None:
    factory, client = eas
    series = outlook_mail(ALICE, uid="b8-cancel", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4")
    _deliver(factory, series)
    _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="b8-cancel",
            method="CANCEL",
            sequence=1,
            recurrence_id="20261027T110000",
            start="20261027T110000",
        ),
    )
    _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="b8-cancel",
            method="CANCEL",
            sequence=2,
            rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4",
        ),
    )

    requests = await _meeting_requests(factory, client)
    cancels = [
        app
        for app in requests.values()
        if _text(app, "MessageClass") == "IPM.Schedule.Meeting.Canceled"
    ]
    one, whole = (app.find("MeetingRequest") for app in cancels)
    assert one is not None and whole is not None

    assert _text(one, "InstanceType") == "3"
    assert _text(one, "RecurrenceId") == "2026-10-27T11:00:00.000Z"
    assert _text(whole, "InstanceType") == "1"
    assert whole.find("Recurrences") is not None
    assert all(
        _mr_text(app, "MeetingMessageType") == "0" for app in cancels
    )  # no cancellation value


async def test_an_ending_and_a_yearly_pattern_serve_what_their_type_needs(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, google_mail(ALICE, uid="b8-until", rrule="FREQ=DAILY;UNTIL=20261031T100000Z"))
    _deliver(
        factory,
        google_mail(ALICE, uid="b8-yearly", rrule="FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=20;COUNT=3"),
    )

    requests = await _meeting_requests(factory, client)
    patterns: dict[str | None, Element] = {}
    for app in requests.values():
        recurrences = (app.find("MeetingRequest") or Element("", "x")).find("Recurrences")
        assert recurrences is not None
        patterns[_mr_text(app, "UID")] = recurrences.children[0]

    daily, yearly = patterns["b8-until"], patterns["b8-yearly"]
    assert _tags(daily) == ["Type", "Interval", "Until"]
    assert _text(daily, "Until") == "20261031T100000Z"  # Email.xsd: a string, in the compact form
    assert _tags(yearly) == [
        "Type",
        "Interval",
        "Occurrences",
        "DayOfMonth",
        "MonthOfYear",
        "CalendarType",
    ]
    assert _text(yearly, "Type") == "5"


# --------------------------------------------------------------------------- #
# An all-day meeting
# --------------------------------------------------------------------------- #

#: the all-zero blob: UTC, no daylight-saving rule ([MS-ASDTYPE] 2.7: the TimeZone structure)
UTC_BLOB = base64.b64encode(bytes(172)).decode()
ALL_DAY = ["UID:b8-allday", "DTSTART;VALUE=DATE:20261022", "DTEND;VALUE=DATE:20261023"]


async def _calendar_copy(factory: sessionmaker[Session], client: TestClient) -> Element:
    """The placed Calendar copy, as the phone's Sync of the Calendar folder reads it."""
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == "calendar"))
        assert fid is not None
    eas_client = EasClient(client, username=ALICE, password="pw")
    key0 = _text(await eas_client.sync(str(fid), "0"), "SyncKey")
    assert key0 is not None
    commands = (await eas_client.sync(str(fid), key0, body_type=1)).find("Commands")
    assert commands is not None
    (add,) = commands.children
    data = add.find("ApplicationData")
    assert data is not None
    return data


async def test_an_all_day_request_is_consistent_with_the_all_day_model(eas: Fixture) -> None:
    """[MS-ASEMAIL] 2.2.2.48 has no rule of its own for an all-day meeting: ``AllDayEvent`` 1,
    ``StartTime`` / ``EndTime`` the plain dates (the end exclusive, as the Calendar class has
    them), and ``TimeZone`` -- a REQUIRED child of MeetingRequest, unlike the Calendar class's --
    a UTC blob when the invitation names no zone. The placed Calendar copy reads the same dates
    and, being all-day, carries no Timezone (``content/allday.py``, [MS-ASCAL] 2.2.2.1)."""
    factory, client = eas
    _deliver(factory, date_invitation_mail([*ALL_DAY, "SEQUENCE:0"], to=ALICE))

    (app,) = (await _meeting_requests(factory, client)).values()
    mr = app.find("MeetingRequest")
    assert mr is not None
    copy = await _calendar_copy(factory, client)

    assert _text(mr, "AllDayEvent") == "1"
    assert _text(mr, "StartTime") == "2026-10-22T00:00:00.000Z"
    assert _text(mr, "EndTime") == "2026-10-23T00:00:00.000Z"
    assert _text(mr, "TimeZone") == UTC_BLOB
    assert _text(mr, "InstanceType") == "0"
    assert _text(copy, "AllDayEvent") == "1"
    assert _text(copy, "StartTime") == "20261022T000000Z"
    assert _text(copy, "EndTime") == "20261023T000000Z"
    assert copy.find("Timezone") is None
    present = [tag for tag in _tags(mr) if tag in XSD_ORDER]
    assert present == [tag for tag in XSD_ORDER if tag in present]


async def test_an_all_day_series_and_occurrence_are_dates_too(eas: Fixture) -> None:
    factory, client = eas
    _deliver(
        factory,
        date_invitation_mail(
            ["UID:b8-ad-s", *ALL_DAY[1:], "RRULE:FREQ=DAILY;UNTIL=20261031", "SEQUENCE:0"], to=ALICE
        ),
    )
    _deliver(
        factory,
        date_invitation_mail(
            [
                "UID:b8-ad-s",
                "RECURRENCE-ID;VALUE=DATE:20261024",
                "DTSTART;VALUE=DATE:20261024",
                "DTEND;VALUE=DATE:20261025",
                "SEQUENCE:1",
            ],
            to=ALICE,
        ),
    )

    requests = await _meeting_requests(factory, client)
    by_type = {
        _text(mr, "InstanceType"): mr
        for mr in (app.find("MeetingRequest") for app in requests.values())
        if mr is not None
    }
    series, occurrence = by_type["1"], by_type["3"]
    recurrences = series.find("Recurrences")
    assert recurrences is not None

    assert _text(series, "StartTime") == "2026-10-22T00:00:00.000Z"
    assert _text(recurrences.children[0], "Until") == "20261031T000000Z"
    assert _text(occurrence, "AllDayEvent") == "1"
    assert _text(occurrence, "RecurrenceId") == "2026-10-24T00:00:00.000Z"
    assert _text(occurrence, "StartTime") == "2026-10-24T00:00:00.000Z"
    assert _text(occurrence, "EndTime") == "2026-10-25T00:00:00.000Z"
