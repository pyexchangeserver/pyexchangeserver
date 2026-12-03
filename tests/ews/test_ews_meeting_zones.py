"""The meeting messages are in a zone, and an all-day meeting is a date.

A CalendarItem names the zone it is in at every request version (2007 ``MeetingTimeZone``, 2010
``StartTimeZone`` / ``EndTimeZone``, 2013 also the Ids) and serves an all-day event's Start / End as
the instants of LOCAL midnight in that zone (``content/allday.py``). The
``t:MeetingRequest`` carries the same elements ([MS-OXWSMTGS] 2.2.4.17; the response and
cancellation types have none in their schemas) and the same instants, so a client that reads the
request and then the calendar item it is about sees one meeting. The occurrence a message names
(``RecurrenceId``, ``OriginalStart``) is the instant of that day's midnight too.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import date_invitation_mail, outlook_mail
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
LONDON_BLOB = encode_timezone("Europe/London", year=2026)
TIMEZONE_KEY = "eas:Calendar:Timezone"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8zones.db'}")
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


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _client(
    client: TestClient, address: str = ALICE, version: str = "Exchange2013_SP1"
) -> EwsClient:
    return EwsClient(client, username=address, password="pw", version=version)


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _deliver(factory: sessionmaker[Session], raw: bytes, address: str = ALICE) -> str:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _ical_mail(lines: list[str], method: str = "REQUEST") -> bytes:
    return date_invitation_mail(lines, method=method, to=ALICE)


async def _get(
    client: TestClient,
    item_id: str,
    *,
    address: str = ALICE,
    version: str = "Exchange2013_SP1",
    base: str = "AllProperties",
) -> Element:
    response = await _client(client, address, version).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _calendar_item_id(factory: sessionmaker[Session], address: str = ALICE) -> str:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        copy = session.scalar(select(Item).where(Item.folder_id == calendar.id))
        assert copy is not None
        return encode_item_id(mailbox.id, copy.mid)


def _zone_elements(item: Element) -> list[str]:
    # (t:TimeZone is not a zone definition: the plain-text description a request also carries --
    # [MS-OXWSMTGS] 2.2.4.17 -- so only the elements that NAME a zone are counted)
    return [name for name in _names(item) if "TimeZone" in name and name != "TimeZone"]


def _zone_id(item: Element, name: str) -> str | None:
    node = item.find(_t(name))
    return node.get("Id") if node is not None else None


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    return (node.get("Id") if node is not None else None) or ""


def _zone_signature(item: Element) -> list[tuple[str, str | None, str | None]]:
    """``(element, Id / TimeZoneName attribute, text)`` of the item's zone elements."""
    return [
        (n.tag.rsplit("}", 1)[-1], n.get("Id") or n.get("TimeZoneName"), n.text)
        for n in item
        if "TimeZone" in n.tag and n.tag.rsplit("}", 1)[-1] != "TimeZone"
    ]


async def _find(client: TestClient, address: str, folder: str, kind: str) -> str:
    (found,) = await _client(client, address).find_item(folder)
    node = found.find(f".//{_t(kind)}/{_t('ItemId')}")
    assert node is not None, f"no {kind} in {address}'s {folder}"
    return node.get("Id") or ""


# --------------------------------------------------------------------------- #
# The zone elements, at each request version
# --------------------------------------------------------------------------- #

VERSIONS = [
    ("Exchange2007_SP1", ["MeetingTimeZone"]),
    ("Exchange2010", ["StartTimeZone", "EndTimeZone"]),
    ("Exchange2013_SP1", ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]),
]


@pytest.mark.parametrize(("version", "expected"), VERSIONS)
async def test_a_request_names_its_zone_as_the_calendar_item_does(
    ews: Fixture, version: str, expected: list[str]
) -> None:
    factory, client = ews
    request_id = _deliver(factory, outlook_mail(ALICE, uid="zone-1"))  # GMT Standard Time

    request = await _get(client, request_id, version=version)
    copy = await _get(client, _calendar_item_id(factory), version=version)

    assert _zone_elements(request) == expected
    assert _zone_signature(request) == _zone_signature(copy)  # one meeting, one zone
    names = _names(request)
    assert names == in_schema_order("MeetingRequestMessageType", names)
    if version == "Exchange2013_SP1":
        assert request.find(_t("StartTimeZoneId")) is not None
        assert request.findtext(_t("StartTimeZoneId")) == "GMT Standard Time"


async def test_a_request_in_utc_says_utc(ews: Fixture) -> None:
    from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar

    factory, client = ews
    organizer = Party(email="carol@remote.example", name="Carol")
    guest = Party(email=ALICE, name="Alice")
    vcalendar = build_vcalendar(
        uid="zone-utc",
        dtstamp="20261013T100000Z",
        dtstart="20261020T160000Z",
        dtend="20261020T170000Z",
        summary="UTC meeting",
        organizer=organizer,
        attendees=[guest],
    )
    request_id = _deliver(
        factory,
        build_meeting_email(
            organizer=organizer, attendees=[guest], subject="UTC meeting", vcalendar=vcalendar
        ),
    )

    request = await _get(client, request_id)

    assert _zone_id(request, "StartTimeZone") == "UTC"
    assert request.findtext(_t("EndTimeZoneId")) == "UTC"
    assert request.findtext(_t("Start")) == "2026-10-20T16:00:00Z"


async def test_idonly_asks_for_the_zone_elements_by_name(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver(factory, outlook_mail(ALICE, uid="zone-ask"))

    response = await _client(client).call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        '<t:FieldURI FieldURI="calendar:StartTimeZone"/>'
        '<t:FieldURI FieldURI="calendar:EndTimeZone"/>'
        "</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{request_id}"/></m:ItemIds></m:GetItem>'
    )
    item = response.find(f".//{_t('MeetingRequest')}")

    assert item is not None
    assert _names(item) == ["ItemId", "StartTimeZone", "EndTimeZone"]


async def test_the_response_and_the_cancellation_have_no_zone_elements(ews: Fixture) -> None:
    """Their schema types (MeetingResponseMessageType, MeetingCancellationMessageType) have none."""
    factory, client = ews
    _deliver(factory, outlook_mail(ALICE, uid="zone-c"))
    cancel = await _get(
        client, _deliver(factory, outlook_mail(ALICE, uid="zone-c", method="CANCEL", sequence=1))
    )

    assert cancel.tag == _t("MeetingCancellation")
    assert _zone_elements(cancel) == []


# --------------------------------------------------------------------------- #
# An all-day invitation is a date
# --------------------------------------------------------------------------- #

ALL_DAY_22_OCT = ["UID:allday-1", "DTSTART;VALUE=DATE:20261022", "DTEND;VALUE=DATE:20261023"]


async def test_an_all_day_request_is_the_instants_of_its_local_midnights_in_its_zone(
    ews: Fixture,
) -> None:
    """An invitation names no zone for a date: UTC, and it says so -- exactly as an iPhone's all-day
    CalendarItem is served -- and the copy on the calendar reads the same."""
    factory, client = ews
    request_id = _deliver(factory, _ical_mail([*ALL_DAY_22_OCT, "SEQUENCE:0"]))

    request = await _get(client, request_id)
    copy = await _get(client, _calendar_item_id(factory))

    assert request.findtext(_t("IsAllDayEvent")) == "true"
    assert request.findtext(_t("Start")) == "2026-10-22T00:00:00Z"
    assert request.findtext(_t("End")) == "2026-10-23T00:00:00Z"
    assert request.findtext(_t("Duration")) == "P1D"
    assert _zone_id(request, "StartTimeZone") == "UTC"
    for name in ("Start", "End", "IsAllDayEvent", "Duration"):
        assert request.findtext(_t(name)) == copy.findtext(_t(name)), name
    assert _zone_signature(request) == _zone_signature(copy)


async def test_an_all_day_request_with_a_zone_is_served_in_it(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver(
        factory,
        _ical_mail(
            [
                *ALL_DAY_22_OCT,
                "SEQUENCE:0",
                "BEGIN:VALARM",
                "TRIGGER:-PT15M",
                "ACTION:DISPLAY",
                "END:VALARM",
            ]
        ),
    )
    with session_scope(factory) as session:
        request = session.scalar(select(Item).where(Item.message_class.like("%Request")))
        assert request is not None
        request.properties.append(
            ItemProperty(prop_key=TIMEZONE_KEY, prop_type=0x1F, value_text=LONDON_BLOB)
        )

    item = await _get(client, request_id)

    # London 22 October is BST: its local midnight is 23:00Z the day before
    assert item.findtext(_t("Start")) == "2026-10-21T23:00:00Z"
    assert item.findtext(_t("End")) == "2026-10-22T23:00:00Z"
    assert item.findtext(_t("StartTimeZoneId")) == "GMT Standard Time"
    assert item.findtext(_t("ReminderDueBy")) == "2026-10-21T22:45:00Z"  # 15 min before that start
    assert item.findtext(_t("Duration")) == "P1D"


async def test_an_all_day_series_serves_its_dates_and_the_instants_of_its_days(
    ews: Fixture,
) -> None:
    factory, client = ews
    request_id = _deliver(
        factory,
        _ical_mail(
            [
                "UID:allday-series",
                "DTSTART;VALUE=DATE:20261022",
                "DTEND;VALUE=DATE:20261023",
                "RRULE:FREQ=DAILY;COUNT=3",
                "SEQUENCE:0",
            ]
        ),
    )
    with session_scope(factory) as session:
        request = session.scalar(select(Item).where(Item.message_class.like("%Request")))
        assert request is not None
        request.properties.append(
            ItemProperty(prop_key=TIMEZONE_KEY, prop_type=0x1F, value_text=LONDON_BLOB)
        )

    item = await _get(client, request_id)

    # the range is dates (no zone shifts it); the occurrences are the days' real midnights
    assert item.findtext(f"{_t('Recurrence')}/{_t('NumberedRecurrence')}/{_t('StartDate')}") == (
        "2026-10-22Z"
    )
    assert item.findtext(f"{_t('FirstOccurrence')}/{_t('Start')}") == "2026-10-21T23:00:00Z"
    assert item.findtext(f"{_t('LastOccurrence')}/{_t('Start')}") == "2026-10-23T23:00:00Z"
    assert item.findtext(f"{_t('FirstOccurrence')}/{_t('OriginalStart')}") == "2026-10-21T23:00:00Z"


async def test_one_all_day_occurrence_is_named_by_its_days_midnight(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver(
        factory,
        _ical_mail(
            [
                "UID:allday-occ",
                "RECURRENCE-ID;VALUE=DATE:20261022",
                "DTSTART;VALUE=DATE:20261022",
                "DTEND;VALUE=DATE:20261023",
                "SEQUENCE:1",
            ]
        ),
    )
    with session_scope(factory) as session:
        request = session.scalar(select(Item).where(Item.message_class.like("%Request")))
        assert request is not None
        request.properties.append(
            ItemProperty(prop_key=TIMEZONE_KEY, prop_type=0x1F, value_text=LONDON_BLOB)
        )

    item = await _get(client, request_id)

    assert item.findtext(_t("RecurrenceId")) == "2026-10-21T23:00:00Z"
    assert item.findtext(_t("OriginalStart")) == "2026-10-21T23:00:00Z"
    assert item.findtext(_t("Start")) == "2026-10-21T23:00:00Z"


async def test_an_all_day_cancellation_is_served_like_the_request_it_cancels(
    ews: Fixture,
) -> None:
    factory, client = ews
    _deliver(factory, _ical_mail([*ALL_DAY_22_OCT, "SEQUENCE:0"]))
    cancel_id = _deliver(factory, _ical_mail([*ALL_DAY_22_OCT, "SEQUENCE:1"], method="CANCEL"))

    cancel = await _get(client, cancel_id)

    assert cancel.findtext(_t("Start")) == "2026-10-22T00:00:00Z"
    assert cancel.findtext(_t("End")) == "2026-10-23T00:00:00Z"
    names = _names(cancel)
    assert names == in_schema_order("MeetingCancellationMessageType", names)


# --------------------------------------------------------------------------- #
# The organizer's side
# --------------------------------------------------------------------------- #

LONDON = '<t:StartTimeZone Id="GMT Standard Time"/><t:EndTimeZone Id="GMT Standard Time"/>'


async def _macs_london_all_day_meeting(client: TestClient, recurrence: str = "") -> None:
    """The Mac's all-day meeting for 22 October in London (BST: midnight is 23:00Z the day before),
    with Bob invited and a copy kept in Sent Items."""
    response = await _client(client, ALICE).call(
        '<m:CreateItem MessageDisposition="SendAndSaveCopy" '
        'SendMeetingInvitations="SendToAllAndSaveCopy"><m:Items><t:CalendarItem>'
        "<t:Subject>Off-site</t:Subject><t:Start>2026-10-21T23:00:00Z</t:Start>"
        "<t:End>2026-10-22T23:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        "<t:RequiredAttendees><t:Attendee><t:Mailbox>"
        f"<t:EmailAddress>{BOB}</t:EmailAddress></t:Mailbox></t:Attendee></t:RequiredAttendees>"
        f"{recurrence}{LONDON}</t:CalendarItem></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))


async def test_the_organizers_sent_copy_reads_like_the_organizers_own_meeting(
    ews: Fixture,
) -> None:
    factory, client = ews
    await _macs_london_all_day_meeting(client)

    sent = await _get(client, await _find(client, ALICE, "sentitems", "MeetingRequest"))
    own = await _get(client, _calendar_item_id(factory, ALICE))
    bobs = await _get(client, await _find(client, BOB, "inbox", "MeetingRequest"), address=BOB)

    assert sent.findtext(_t("Start")) == own.findtext(_t("Start")) == "2026-10-21T23:00:00Z"
    assert sent.findtext(_t("End")) == own.findtext(_t("End")) == "2026-10-22T23:00:00Z"
    assert _zone_signature(sent) == _zone_signature(own)
    assert sent.findtext(_t("StartTimeZoneId")) == "GMT Standard Time"
    # the invitation itself is a date and names no zone: the attendee's request is that date, in UTC
    assert bobs.findtext(_t("Start")) == "2026-10-22T00:00:00Z"
    assert bobs.findtext(_t("StartTimeZoneId")) == "UTC"


async def test_a_response_to_an_all_day_meeting_shows_the_organizers_instants(ews: Fixture) -> None:
    factory, client = ews
    await _macs_london_all_day_meeting(client)
    await _client(client, BOB).accept_item(await _find(client, BOB, "inbox", "MeetingRequest"))

    response = await _get(client, await _find(client, ALICE, "inbox", "MeetingResponse"))

    assert response.findtext(_t("Start")) == "2026-10-21T23:00:00Z"
    assert response.findtext(_t("End")) == "2026-10-22T23:00:00Z"
    assert response.findtext(_t("CalendarItemType")) == "Single"


async def test_a_response_to_one_all_day_occurrence_names_that_days_midnight(
    ews: Fixture,
) -> None:
    factory, client = ews
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-22Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    await _macs_london_all_day_meeting(client, recurrence)
    bob = _client(client, BOB)
    await bob.accept_item(await _find(client, BOB, "inbox", "MeetingRequest"))
    bobs = await _get(client, _calendar_item_id(factory, BOB), address=BOB)
    second = bobs.find(f"{_t('FirstOccurrence')}/{_t('ItemId')}")
    assert second is not None
    (declined,) = await bob.decline_item(second.get("Id") or "")
    assert declined.findtext(_m("ResponseCode")) == "NoError"

    (found,) = await _client(client, ALICE).find_item("inbox")
    ids = [_item_id(n) for n in found.iter(_t("MeetingResponse"))]
    items = [await _get(client, item_id) for item_id in ids]
    (item,) = [i for i in items if i.findtext(_t("ResponseType")) == "Decline"]

    # the 22nd in London (BST) starts at 23:00Z on the 21st; the message names THAT instant, and
    # the times it shows are the occurrence's, from the organizer's series
    assert item.findtext(_t("RecurrenceId")) == "2026-10-21T23:00:00Z"
    assert item.findtext(_t("Start")) == "2026-10-21T23:00:00Z"
    assert item.findtext(_t("End")) == "2026-10-22T23:00:00Z"


# --------------------------------------------------------------------------- #
# The neighbours of an all-day meeting are judged by its real instants
# --------------------------------------------------------------------------- #


async def _timed(client: TestClient, subject: str, start: str, end: str) -> None:
    response = await _client(client, ALICE).call(
        '<m:CreateItem SendMeetingInvitations="SendToNone"><m:Items><t:CalendarItem>'
        f"<t:Subject>{subject}</t:Subject><t:Start>{start}</t:Start><t:End>{end}</t:End>"
        "</t:CalendarItem></m:Items></m:CreateItem>"
    )
    assert response.find(f".//{_t('CalendarItem')}") is not None


async def test_a_zoned_all_day_meeting_counts_the_items_around_its_local_midnights(
    ews: Fixture,
) -> None:
    factory, client = ews
    await _macs_london_all_day_meeting(client)
    await _timed(client, "Late the night before", "2026-10-21T22:00:00Z", "2026-10-21T23:00:00Z")
    await _timed(client, "Mid-day", "2026-10-22T10:00:00Z", "2026-10-22T11:00:00Z")
    await _timed(client, "Too early", "2026-10-21T20:00:00Z", "2026-10-21T21:00:00Z")

    own = await _get(client, _calendar_item_id(factory, ALICE))

    # (the day is 23:00Z .. 23:00Z: the late evening ends exactly where it starts)
    assert own.findtext(_t("ConflictingMeetingCount")) == "1"
    assert own.findtext(_t("AdjacentMeetingCount")) == "1"


async def test_a_utc_all_day_request_counts_the_items_of_its_date(ews: Fixture) -> None:
    factory, client = ews
    await _timed(client, "That morning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z")
    await _timed(client, "Ends at midnight", "2026-10-21T23:00:00Z", "2026-10-22T00:00:00Z")
    request = await _get(client, _deliver(factory, _ical_mail([*ALL_DAY_22_OCT, "SEQUENCE:0"])))

    assert request.findtext(_t("ConflictingMeetingCount")) == "1"
    assert request.findtext(_t("AdjacentMeetingCount")) == "1"
