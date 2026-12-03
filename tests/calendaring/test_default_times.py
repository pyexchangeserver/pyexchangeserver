"""Set 4 (set4-03): a calendar item created without Start / End has times that do not move.

``MSOXWSMTGS_S02_TC10`` creates a meeting with NO ``t:Start`` / ``t:End``, has the attendee accept
it, then changes only the Location and expects an InformationalUpdate. The organizer's item kept
no times, so every request the server mailed stamped "now" into DTSTART: the update, sent a
second later, carried a different start than the request the attendee had answered and was read as
a time change (a FullUpdate).

The schemas make Start / End optional on a create ([MS-OXWSMTGS] 2.2.4.6), [MS-OXOCAL] 2.2.1.5 /
2.2.1.6 require both on the appointment, and no specification gives the value, so the server
chooses once and stores it (:mod:`pyexchangeserver.content.calspan`): the end it was given for
the other, else the item's creation instant with no length (an all-day event: the day it was
created on). These tests pin that choice and that nothing derives a time from the clock again.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import meetings
from pyexchangeserver.content import calspan
from pyexchangeserver.content.calzone import zone_for_name
from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.commands.sync import _apply_client_commands
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR
from pyexchangeserver.eas.query import EasQuery
from pyexchangeserver.eas.transport import get_or_create_device
from pyexchangeserver.eas.wbxml import Element as EasElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.freebusy import busy_events
from pyexchangeserver.meetings import calendar_prop, enqueue_invite, item_times, stored_times
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
START_KEY, END_KEY = "eas:Calendar:StartTime", "eas:Calendar:EndTime"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'defaults.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _as(client: TestClient, address: str = ALICE) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _first_item(message: Element) -> Element:
    """The single item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None
    item = next(iter(items), None)
    assert item is not None
    return item


def _freeze(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """Set the clock the meeting code reads (its one clock, ``meetings._now``)."""
    monkeypatch.setattr(meetings, "_now", lambda: moment)


# --------------------------------------------------------------------------- #
# The rule
# --------------------------------------------------------------------------- #

CREATED = datetime(2026, 10, 14, 19, 36, 29, 481_000, tzinfo=UTC)
LONDON = zone_for_name("GMT Standard Time", 2026)
LOS_ANGELES = zone_for_name("Pacific Standard Time", 2026)


@pytest.mark.parametrize(
    ("start", "end", "all_day", "expected"),
    [
        # both given: untouched, whatever they are (this decides what is MISSING)
        ("20261020T100000Z", "20261020T110000Z", False, ("20261020T100000Z", "20261020T110000Z")),
        ("20261020T100000Z", "20261020T090000Z", False, ("20261020T100000Z", "20261020T090000Z")),
        # neither: the creation instant, no length
        (None, None, False, ("20261014T193629Z", "20261014T193629Z")),
        ("", "", False, ("20261014T193629Z", "20261014T193629Z")),
        # the other end: [MS-OXCICAL] 2.1.3.1.1.20.10 (no DTEND: the end is the start)
        ("20261020T100000Z", None, False, ("20261020T100000Z", "20261020T100000Z")),
        (None, "20261020T110000Z", False, ("20261020T110000Z", "20261020T110000Z")),
        ("20261020T100000Z", "", False, ("20261020T100000Z", "20261020T100000Z")),
        # an all-day event is dates: the creation DAY, one day long
        (None, None, True, ("20261014T000000Z", "20261015T000000Z")),
        # ... a start alone is one day (the same rule's DATE case)
        ("20261020T000000Z", None, True, ("20261020T000000Z", "20261021T000000Z")),
        # ... an end alone is the midnight AFTER the last day: the day before it
        (None, "20261021T000000Z", True, ("20261020T000000Z", "20261021T000000Z")),
        # ... an old-style start (an instant) keeps the reading its client's own midnight gets
        ("20261019T230000Z", None, True, ("20261019T230000Z", "20261019T230000Z")),
    ],
)
def test_the_missing_ends_of_an_appointment(
    start: str | None, end: str | None, all_day: bool, expected: tuple[str, str]
) -> None:
    assert (
        calspan.complete_span(start, end, created=CREATED, all_day=all_day, zone=None) == expected
    )


def test_an_all_day_event_made_late_in_the_evening_is_the_day_its_zone_has() -> None:
    """Made at 23:30 on the 14th in Los Angeles (06:30 UTC on the 15th): it is the 14th, not the
    UTC 15th; and in London (BST) a 23:30 UTC creation is already the next day."""
    late_la = datetime(2026, 10, 15, 6, 30, tzinfo=UTC)
    assert calspan.complete_span(None, None, created=late_la, all_day=True, zone=LOS_ANGELES) == (
        "20261014T000000Z",
        "20261015T000000Z",
    )
    late_utc = datetime(2026, 10, 14, 23, 30, tzinfo=UTC)
    assert calspan.complete_span(None, None, created=late_utc, all_day=True, zone=LONDON) == (
        "20261015T000000Z",
        "20261016T000000Z",
    )
    assert calspan.complete_span(None, None, created=late_utc, all_day=True, zone=None) == (
        "20261014T000000Z",
        "20261015T000000Z",
    )


# --------------------------------------------------------------------------- #
# EWS CreateItem: stored once, served as stored
# --------------------------------------------------------------------------- #


def _stored_item(factory: sessionmaker[Session], item_id: str) -> tuple[dict[str, str], datetime]:
    with session_scope(factory) as session:
        decoded = decode_item_id(item_id)
        assert decoded is not None
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        props = {p.prop_key: p.value_text or "" for p in item.properties}
        return props, item.created_at


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compact(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


async def _create(client: TestClient, fields: str, *, address: str = ALICE) -> str:
    (message,) = await _as(client, address).create_pim_item(
        "CalendarItem", fields, saved_folder="calendar"
    )
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    node = _first_item(message).find(_t("ItemId"))
    assert node is not None
    return node.get("Id") or ""


async def _get(client: TestClient, item_id: str, address: str = ALICE) -> Element:
    (message,) = await _as(client, address).get_item(item_id, shape="AllProperties")
    assert message.get("ResponseClass") == "Success"
    return _first_item(message)


async def test_an_appointment_created_without_times_is_given_them_once(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GetItem serves the stored defaults -- the creation instant -- and keeps serving them: the
    clock moving on (a day later) changes nothing."""
    factory, client = ews
    item_id = await _create(client, "<t:Subject>No times</t:Subject>")
    props, created = _stored_item(factory, item_id)
    assert props[START_KEY] == props[END_KEY] == _compact(created)

    first = await _get(client, item_id)
    _freeze(monkeypatch, datetime.now(UTC) + timedelta(days=1))
    second = await _get(client, item_id)
    for item in (first, second):
        assert item.findtext(_t("Start")) == _iso(created)
        assert item.findtext(_t("End")) == _iso(created)
        assert item.findtext(_t("IsAllDayEvent")) == "false"


async def test_the_other_end_is_the_one_a_create_with_a_single_end_gets(ews: Fixture) -> None:
    factory, client = ews
    only_start = await _create(
        client, "<t:Subject>S</t:Subject><t:Start>2026-11-03T10:00:00Z</t:Start>"
    )
    only_end = await _create(client, "<t:Subject>E</t:Subject><t:End>2026-11-03T11:00:00Z</t:End>")
    start_props, _ = _stored_item(factory, only_start)
    end_props, _ = _stored_item(factory, only_end)
    assert (start_props[START_KEY], start_props[END_KEY]) == (
        "20261103T100000Z",
        "20261103T100000Z",
    )
    assert (end_props[START_KEY], end_props[END_KEY]) == ("20261103T110000Z", "20261103T110000Z")


async def test_times_a_client_sent_are_never_replaced(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _create(
        client,
        "<t:Subject>T</t:Subject><t:Start>2026-11-03T10:00:00Z</t:Start>"
        "<t:End>2026-11-03T10:45:00Z</t:End>",
    )
    props, _ = _stored_item(factory, item_id)
    assert (props[START_KEY], props[END_KEY]) == ("20261103T100000Z", "20261103T104500Z")


async def test_the_item_is_in_the_calendar_view_and_free_busy_where_it_was_made(
    ews: Fixture,
) -> None:
    """A CalendarView and free/busy read the same stored instant, not each their own guess."""
    factory, client = ews
    item_id = await _create(client, "<t:Subject>Now</t:Subject>")
    props, created = _stored_item(factory, item_id)
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        events = busy_events(
            session, calendar, created - timedelta(minutes=5), created + timedelta(minutes=5)
        )
        nowhere = busy_events(
            session, calendar, created + timedelta(hours=1), created + timedelta(hours=2)
        )
    assert [(start, end) for start, end, _busy in events] == [(_iso(created), _iso(created))]
    assert nowhere == []


# --------------------------------------------------------------------------- #
# All-day with no times; recurring with no Start
# --------------------------------------------------------------------------- #


async def test_an_all_day_create_with_no_times_is_the_day_it_was_made(ews: Fixture) -> None:
    """MS-OXWSMTGS S01_TC24 creates IsAllDayEvent=true with no Start / End and expects Success."""
    factory, client = ews
    item_id = await _create(
        client, "<t:Subject>Day</t:Subject><t:IsAllDayEvent>true</t:IsAllDayEvent>"
    )
    props, created = _stored_item(factory, item_id)
    day = created.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    assert props[START_KEY] == _compact(day)
    assert props[END_KEY] == _compact(day + timedelta(days=1))
    assert props["eas:Calendar:AllDayEvent"] == "1"
    item = await _get(client, item_id)
    assert item.findtext(_t("IsAllDayEvent")) == "true"
    assert item.findtext(_t("Start")) == _iso(day)
    assert item.findtext(_t("End")) == _iso(day + timedelta(days=1))


async def test_an_all_day_create_with_no_times_in_a_zone_is_the_day_that_zone_has(
    ews: Fixture,
) -> None:
    """With a zone named it is that zone's creation day, and EWS serves its local midnights."""
    factory, client = ews
    item_id = await _create(
        client,
        "<t:Subject>Day</t:Subject><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        '<t:StartTimeZone Id="Pacific Standard Time"/><t:EndTimeZone Id="Pacific Standard Time"/>',
    )
    props, created = _stored_item(factory, item_id)
    local = created.astimezone(ZoneInfo("America/Los_Angeles"))
    assert props[START_KEY] == local.strftime("%Y%m%dT000000Z")
    assert props[END_KEY] == (local + timedelta(days=1)).strftime("%Y%m%dT000000Z")
    item = await _get(client, item_id)
    start = datetime.strptime(item.findtext(_t("Start")) or "", "%Y-%m-%dT%H:%M:%SZ")
    # local midnight of the creation day in Los Angeles, as a UTC instant
    midnight = datetime(local.year, local.month, local.day, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert start.replace(tzinfo=UTC) == midnight.astimezone(UTC)


async def test_a_recurring_create_with_no_start_still_begins_on_its_range_start(
    ews: Fixture,
) -> None:
    """MS-OXWSCORE CORE S05: the series starts at midnight of its range's first day and lasts no
    time -- not at the creation instant, which the default would otherwise be."""
    factory, client = ews
    item_id = await _create(
        client,
        "<t:Subject>Weekly</t:Subject>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-03-02</t:StartDate>"
        "<t:NumberOfOccurrences>4</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>",
    )
    props, _ = _stored_item(factory, item_id)
    assert props[START_KEY] == props[END_KEY] == "20260302T000000Z"


# --------------------------------------------------------------------------- #
# TC10: the meeting request does not move
# --------------------------------------------------------------------------- #

NO_TIMES_MEETING = (
    "<t:CalendarItem><t:Subject>Sync</t:Subject><t:UID>{uid}</t:UID>"
    "<t:Location>room 1</t:Location><t:IsResponseRequested>true</t:IsResponseRequested>"
    "<t:RequiredAttendees><t:Attendee><t:Mailbox><t:EmailAddress>" + BOB + "</t:EmailAddress>"
    "</t:Mailbox></t:Attendee></t:RequiredAttendees></t:CalendarItem>"
)


def _requests_of(factory: sessionmaker[Session], uid: str) -> list[Item]:
    with session_scope(factory) as session:
        bob = user_by_address(session, BOB)
        assert bob is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == bob.id))
        assert mailbox is not None
        found = session.scalars(
            select(Item)
            .where(
                Item.mailbox_id == mailbox.id,
                Item.message_class.like("IPM.Schedule.Meeting.Request%"),
            )
            .order_by(Item.id)
        ).all()
        mine = [item for item in found if calendar_prop(item, "UID") == uid]
        for item in mine:
            _ = item.properties  # load before the session closes
        session.expunge_all()
        return mine


async def _alice_creates_a_meeting_without_times(client: TestClient, uid: str) -> str:
    body = (
        '<m:CreateItem SendMeetingInvitations="SendOnlyToAll"><m:Items>'
        + NO_TIMES_MEETING.format(uid=uid)
        + "</m:Items></m:CreateItem>"
    )
    response = await _as(client).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    (found,) = await _as(client).find_item("calendar")
    node = found.find(f".//{_t('CalendarItem')}/{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


async def _bob_accepts_the_request(client: TestClient) -> None:
    (found,) = await _as(client, BOB).find_item("inbox")
    node = found.find(f".//{_t('MeetingRequest')}/{_t('ItemId')}")
    assert node is not None
    (answer,) = await _as(client, BOB).accept_item(node.get("Id") or "")
    assert answer.findtext(_m("ResponseCode")) == "NoError"


async def _latest_request_type(client: TestClient) -> str | None:
    (found,) = await _as(client, BOB).find_item("inbox")
    nodes = found.findall(f".//{_t('MeetingRequest')}/{_t('ItemId')}")
    assert nodes
    (message,) = await _as(client, BOB).get_item(nodes[-1].get("Id") or "")
    return _first_item(message).findtext(_t("MeetingRequestType"))


@pytest.mark.parametrize("later", [timedelta(seconds=3), timedelta(minutes=1), timedelta(days=3)])
async def test_a_location_only_update_of_a_timeless_meeting_is_an_informational_update(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, later: timedelta
) -> None:
    """The Interop case: whatever the clock reads when the update is mailed, its DTSTART is the
    one the attendee answered, so a Location change is not a time change."""
    factory, client = ews
    first_send = datetime(2026, 10, 14, 19, 36, 29, tzinfo=UTC)
    _freeze(monkeypatch, first_send)
    item_id = await _alice_creates_a_meeting_without_times(client, "no-times-uid")
    await _bob_accepts_the_request(client)

    _freeze(monkeypatch, first_send + later)
    (update,) = await _as(client).update_item(
        item_id,
        {"calendar:Location": "room 2"},
        send_meeting_invitations_or_cancellations="SendOnlyToAll",
    )
    assert update.get("ResponseClass") == "Success", update.findtext(_m("ResponseCode"))

    requests = _requests_of(factory, "no-times-uid")
    starts = {calendar_prop(request, "StartTime") for request in requests}
    ends = {calendar_prop(request, "EndTime") for request in requests}
    assert len(requests) >= 2
    assert len(starts) == 1 and len(ends) == 1, (starts, ends)
    props, created = _stored_item(factory, item_id)
    assert starts == {_compact(created)} == {props[START_KEY]}
    assert await _latest_request_type(client) == "InformationalUpdate"


async def test_a_real_move_of_a_timeless_meeting_is_still_a_full_update(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of TC09/TC10: a change of time is what asks for a new answer."""
    factory, client = ews
    _freeze(monkeypatch, datetime(2026, 10, 14, 19, 36, 29, tzinfo=UTC))
    item_id = await _alice_creates_a_meeting_without_times(client, "moved-uid")
    await _bob_accepts_the_request(client)
    (update,) = await _as(client).update_item(
        item_id,
        {"calendar:Start": "2026-12-01T10:00:00Z", "calendar:End": "2026-12-01T11:00:00Z"},
        send_meeting_invitations_or_cancellations="SendOnlyToAll",
    )
    assert update.get("ResponseClass") == "Success", update.findtext(_m("ResponseCode"))
    assert await _latest_request_type(client) == "FullUpdate"


# --------------------------------------------------------------------------- #
# The send path never reads the clock; a row from before the fix derives the same value
# --------------------------------------------------------------------------- #


def _dtstart_lines(session: Session) -> list[tuple[str, str]]:
    """Each queued message's (DTSTART, DTEND) line."""
    pairs: list[tuple[str, str]] = []
    for queued in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all():
        message = message_from_bytes(bytes(queued.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        lines = part.get_content().splitlines()
        pairs.append(
            (
                next(line for line in lines if line.startswith("DTSTART")),
                next(line for line in lines if line.startswith("DTEND")),
            )
        )
    return pairs


async def test_two_sends_seconds_apart_carry_the_same_times(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A meeting created without times, mailed twice with the clock moving: same DTSTART / DTEND."""
    factory, client = ews
    _freeze(monkeypatch, datetime(2026, 10, 14, 19, 36, 29, tzinfo=UTC))
    body = (
        '<m:CreateItem SendMeetingInvitations="SendOnlyToAll"><m:Items>'
        "<t:CalendarItem><t:Subject>Out</t:Subject><t:RequiredAttendees><t:Attendee><t:Mailbox>"
        "<t:EmailAddress>carol@remote.example</t:EmailAddress></t:Mailbox></t:Attendee>"
        "</t:RequiredAttendees></t:CalendarItem></m:Items></m:CreateItem>"
    )
    (message,) = (await _as(client).call(body)).findall(
        f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}"
    )
    assert message.get("ResponseClass") == "Success"
    for seconds in (3, 600):
        _freeze(
            monkeypatch, datetime(2026, 10, 14, 19, 36, 29, tzinfo=UTC) + timedelta(seconds=seconds)
        )
        with session_scope(factory) as session:
            item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
            assert item is not None
            mailbox = session.get(Mailbox, item.mailbox_id)
            assert mailbox is not None
            enqueue_invite(session, mailbox, item)
    with session_scope(factory) as session:
        pairs = _dtstart_lines(session)
    assert len(pairs) == 3
    assert len(set(pairs)) == 1, pairs


async def test_a_row_written_before_the_fix_is_placed_by_its_creation_not_the_clock(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An appointment with no stored times (made before the defaults were stored) derives one
    value from its creation instant: every send, view and reply agrees, whatever the clock."""
    factory, client = ews
    item_id = await _create(client, "<t:Subject>Old</t:Subject>")
    with session_scope(factory) as session:
        decoded = decode_item_id(item_id)
        assert decoded is not None
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        item.properties[:] = [p for p in item.properties if p.prop_key not in (START_KEY, END_KEY)]
        session.flush()
        assert calendar_prop(item, "StartTime") is None
        created = _compact(item.created_at)
        seen = set()
        for hours in (0, 1, 30):
            _freeze(
                monkeypatch, datetime(2026, 10, 14, 19, 36, 29, tzinfo=UTC) + timedelta(hours=hours)
            )
            seen.add((item_times(item), stored_times(item)))
        assert seen == {((created, created), (created, created))}
        calendar = session.get(Folder, item.folder_id)
        assert calendar is not None
        events = busy_events(session, calendar, None, None)
        assert [(start, end) for start, end, _busy in events] == [
            (datetime.strptime(created, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ"),) * 2
        ]


# --------------------------------------------------------------------------- #
# EAS Add
# --------------------------------------------------------------------------- #


def _eas_add(factory: sessionmaker[Session], app: EasElement) -> dict[str, str]:
    """One EAS Sync Add of Alice's calendar (a 16.1 request); the stored property bag."""
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        query = EasQuery("Sync", "dev1", "iPhone", protocol_version="16.1")
        ctx = EasContext(session, user, get_or_create_device(session, user, query), query, None)
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        commands = EasElement("AirSync", "Commands")
        entry = commands.add(EasElement("AirSync", "Add"))
        entry.add(EasElement("AirSync", "ClientId", text="c1"))
        entry.add(app)
        collection = EasElement("AirSync", "Collection")
        collection.add(commands)
        _apply_client_commands(ctx, collection, calendar, CALENDAR, None, [])
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        return {
            **{p.prop_key: p.value_text or "" for p in item.properties},
            "created": _compact(item.created_at),
        }


def _app(**fields: str) -> EasElement:
    app = EasElement("AirSync", "ApplicationData")
    app.add(EasElement("Calendar", "Subject", text="Added"))
    for tag, text in fields.items():
        app.add(EasElement("Calendar", tag, text=text))
    return app


def _fresh(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return made


def test_an_eas_add_with_no_times_stores_them_and_serves_what_it_always_did(
    tmp_path: Path,
) -> None:
    """The phone is served the creation instant (CalendarClass._ensure_times did that at read
    time); now it is stored, and the same value."""
    props = _eas_add(_fresh(tmp_path), _app(Sensitivity="0"))
    assert props[START_KEY] == props[END_KEY] == props["created"]


def test_an_eas_add_with_only_an_end_starts_where_it_ends(tmp_path: Path) -> None:
    props = _eas_add(_fresh(tmp_path), _app(EndTime="20261103T110000Z"))
    assert (props[START_KEY], props[END_KEY]) == ("20261103T110000Z", "20261103T110000Z")


def test_an_eas_all_day_add_with_no_times_is_the_day_it_was_made(tmp_path: Path) -> None:
    props = _eas_add(_fresh(tmp_path), _app(AllDayEvent="1"))
    day = props["created"][:8]
    assert props[START_KEY] == f"{day}T000000Z"
    assert props[END_KEY] == (datetime.strptime(day, "%Y%m%d") + timedelta(days=1)).strftime(
        "%Y%m%dT000000Z"
    )
