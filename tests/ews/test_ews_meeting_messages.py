"""The EWS meeting messages serve the whole meeting.

[MS-OXWSMTGS] 2.2.4.15 ``MeetingMessageType`` / 2.2.4.17 ``MeetingRequestMessageType`` /
2.2.4.13 ``MeetingResponseMessageType`` / 2.2.4.11 ``MeetingCancellationMessageType``: a request
for a series carries its ``Recurrence`` and its first / last occurrence, one for ONE occurrence
names it (``RecurrenceId`` and ``OriginalStart`` beside the occurrence's own times), and every
request carries the alert, privacy class, guest list (names and roles) and intended busy status
the invitation said, the version it stands at and the calendar item it is about. A response and a
cancellation say which meeting -- and which occurrence -- they are about.

Apple Mail 844 / ExchangeSync ask with IdOnly and a property list: they are answered exactly what
they ask (``test_ews_item_shapes_ops.py`` pins the 844 fixtures byte for byte).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import google_mail, outlook_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
ROOM = "room@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8ews.db'}")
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


def _deliver(factory: sessionmaker[Session], raw: bytes, address: str = ALICE) -> str:
    """File ``raw`` in ``address``'s Inbox; the message's ItemId."""
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox).where(Mailbox.owner_user_id == _user_id(session, address))
        )
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _user_id(session: Session, address: str) -> int:
    from pyexchangeserver.store import user_by_address

    user = user_by_address(session, address)
    assert user is not None
    return user.id


async def _get(
    client: TestClient,
    item_id: str,
    base: str = "AllProperties",
    *uris: str,
    address: str = ALICE,
    version: str = "Exchange2013_SP1",
) -> Element:
    extra = (
        "<t:AdditionalProperties>"
        + "".join(f'<t:FieldURI FieldURI="{uri}"/>' for uri in uris)
        + "</t:AdditionalProperties>"
        if uris
        else ""
    )
    response = await _client(client, address, version).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _addresses(node: Element | None) -> list[tuple[str | None, str | None]]:
    """``(Name, EmailAddress)`` of each attendee under a ``t:*Attendees`` list."""
    assert node is not None
    return [
        (
            a.findtext(f"{_t('Mailbox')}/{_t('Name')}"),
            a.findtext(f"{_t('Mailbox')}/{_t('EmailAddress')}"),
        )
        for a in node.findall(_t("Attendee"))
    ]


def _calendar_item_id(factory: sessionmaker[Session], address: str = ALICE) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox).where(Mailbox.owner_user_id == _user_id(session, address))
        )
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        copy = session.scalar(select(Item).where(Item.folder_id == calendar.id))
        assert copy is not None
        return encode_item_id(mailbox.id, copy.mid)


# --------------------------------------------------------------------------- #
# A request for a series
# --------------------------------------------------------------------------- #


def _series_invite() -> bytes:
    return google_mail(
        ALICE,
        uid="b8-series",
        summary="Weekly sync",
        rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=6",
        attendees=[(ALICE, "Alice Example")],
        optional=[(BOB, "Bob Builder")],
        rooms=[(ROOM, "Big Room")],
        privacy="PRIVATE",
        alarm="-PT30M",
        transp="TRANSPARENT",
        sequence=2,
        dtstamp="20261013T120000Z",
    )


async def test_a_series_request_serves_its_recurrence_and_first_and_last_occurrence(
    ews: Fixture,
) -> None:
    factory, client = ews
    item = await _get(client, _deliver(factory, _series_invite()))

    assert item.tag == _t("MeetingRequest")
    assert item.findtext(_t("CalendarItemType")) == "RecurringMaster"
    assert item.findtext(_t("IsRecurring")) == "true"
    weekly = item.find(f"{_t('Recurrence')}/{_t('WeeklyRecurrence')}")
    assert weekly is not None
    assert weekly.findtext(_t("DaysOfWeek")) == "Tuesday"
    assert (
        item.findtext(f"{_t('Recurrence')}/{_t('NumberedRecurrence')}/{_t('NumberOfOccurrences')}")
        == "6"
    )
    first, last = item.find(_t("FirstOccurrence")), item.find(_t("LastOccurrence"))
    assert first is not None and last is not None
    assert first.findtext(_t("Start")) == "2026-10-20T10:00:00Z"
    assert first.findtext(_t("OriginalStart")) == "2026-10-20T10:00:00Z"
    assert last.findtext(_t("Start")) == "2026-11-24T11:00:00Z"  # (after the clocks go back)
    # a series' own message names no occurrence
    assert item.find(_t("RecurrenceId")) is None
    assert item.find(_t("OriginalStart")) is None


async def test_the_series_occurrence_ids_are_the_calendar_copys_and_can_be_read(
    ews: Fixture,
) -> None:
    factory, client = ews
    request = await _get(client, _deliver(factory, _series_invite()))
    first = request.find(f"{_t('FirstOccurrence')}/{_t('ItemId')}")
    assert first is not None
    occurrence = await _get(client, first.get("Id") or "")

    assert occurrence.tag == _t("CalendarItem")
    assert occurrence.findtext(_t("CalendarItemType")) == "Occurrence"
    assert occurrence.findtext(_t("Start")) == "2026-10-20T10:00:00Z"
    assert occurrence.findtext(_t("UID")) == "b8-series"


async def test_a_request_carries_the_reminder_privacy_and_guests_the_invitation_named(
    ews: Fixture,
) -> None:
    factory, client = ews
    item = await _get(client, _deliver(factory, _series_invite()))

    assert item.findtext(_t("Sensitivity")) == "Private"
    assert item.findtext(_t("ReminderIsSet")) == "true"
    assert item.findtext(_t("ReminderMinutesBeforeStart")) == "30"
    assert item.findtext(_t("ReminderDueBy")) == "2026-10-20T09:30:00Z"
    # the guest list, with the names and roles the invitation gave (the organizer is one of them)
    assert _addresses(item.find(_t("RequiredAttendees"))) == [
        ("Gus Google", "gus.google@gmail.example"),
        ("Alice Example", ALICE),
    ]
    assert _addresses(item.find(_t("OptionalAttendees"))) == [("Bob Builder", BOB)]
    assert _addresses(item.find(_t("Resources"))) == [("Big Room", ROOM)]
    assert item.findtext(f"{_t('Organizer')}/{_t('Mailbox')}/{_t('Name')}") == "Gus Google"
    # what the organizer intends the copy to be shown as, and the version this is
    assert item.findtext(_t("IntendedFreeBusyStatus")) == "Free"
    assert item.findtext(_t("LegacyFreeBusyStatus")) == "Tentative"  # the request itself
    assert item.findtext(_t("AppointmentSequenceNumber")) == "2"
    assert item.findtext(_t("DateTimeStamp")) == "2026-10-13T12:00:00Z"
    assert item.findtext(_t("Duration")) == "PT30M"
    assert item.findtext(_t("IsMeeting")) == "true"
    assert item.findtext(_t("IsCancelled")) == "false"
    assert item.findtext(_t("MeetingRequestWasSent")) == "true"
    assert item.findtext(_t("AppointmentState")) == "3"


async def test_a_request_without_an_alarm_or_a_class_says_so_plainly(ews: Fixture) -> None:
    factory, client = ews
    raw = outlook_mail(ALICE, uid="b8-plain", alarm=None, importance_class="PUBLIC")

    item = await _get(client, _deliver(factory, raw))

    assert item.findtext(_t("Sensitivity")) == "Normal"
    assert item.findtext(_t("ReminderIsSet")) == "false"
    assert item.find(_t("ReminderMinutesBeforeStart")) is None
    assert item.findtext(_t("IntendedFreeBusyStatus")) == "Busy"  # X-MICROSOFT-CDO-INTENDEDSTATUS
    assert item.findtext(_t("CalendarItemType")) == "Single"
    assert item.findtext(_t("IsRecurring")) == "false"
    assert item.find(_t("Recurrence")) is None


async def test_the_children_follow_the_meeting_request_message_type_sequence(
    ews: Fixture,
) -> None:
    factory, client = ews
    item = await _get(client, _deliver(factory, _series_invite()))

    names = _names(item)
    assert names == in_schema_order("MeetingRequestMessageType", names)
    for name in (
        "AssociatedCalendarItemId",
        "IsDelegated",
        "IsOutOfDate",
        "HasBeenProcessed",
        "ResponseType",
        "UID",
        "DateTimeStamp",
        "IsOrganizer",
        "MeetingRequestType",
        "IntendedFreeBusyStatus",
        "IsAllDayEvent",
        "IsMeeting",
        "CalendarItemType",
        "Duration",
        "AppointmentSequenceNumber",
        "Recurrence",
        "FirstOccurrence",
        "LastOccurrence",
        "AllowNewTimeProposal",
    ):
        assert name in names, name


async def test_an_older_request_does_not_get_the_newer_ones_isorganizer_in_2010(
    ews: Fixture,
) -> None:
    factory, client = ews
    request_id = _deliver(factory, _series_invite())

    old = await _get(client, request_id, version="Exchange2010_SP2")
    asked = await _get(
        client, request_id, "IdOnly", "calendar:IsOrganizer", version="Exchange2010_SP2"
    )

    assert "IsOrganizer" not in _names(old)  # a 2013 element: not in an older request's Default
    assert _names(asked) == ["ItemId", "IsOrganizer"]  # ...but always answered when asked for


# --------------------------------------------------------------------------- #
# A request for ONE occurrence
# --------------------------------------------------------------------------- #


def _occurrence_invite(**calendar: str) -> bytes:
    return google_mail(
        ALICE,
        uid="b8-series",
        summary="Weekly sync",
        attendees=[(ALICE, "Alice Example")],
        recurrence_id="20261027T110000",
        start="20261027T140000",
        end="20261027T150000",
        sequence=3,
        dtstamp="20261013T130000Z",
        **calendar,
    )


async def test_a_request_for_one_occurrence_names_it(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _series_invite())  # the series is on the calendar
    item = await _get(client, _deliver(factory, _occurrence_invite()))

    # where the pattern put the occurrence, and where the organizer moved it
    assert item.findtext(_t("RecurrenceId")) == "2026-10-27T11:00:00Z"
    assert item.findtext(_t("OriginalStart")) == "2026-10-27T11:00:00Z"
    assert item.findtext(_t("Start")) == "2026-10-27T14:00:00Z"
    assert item.findtext(_t("End")) == "2026-10-27T15:00:00Z"
    assert item.findtext(_t("CalendarItemType")) == "Exception"  # the copy's series holds the edit
    assert item.findtext(_t("IsRecurring")) == "true"
    # ...and it is not a series: no pattern, no first and last
    for series_only in ("Recurrence", "FirstOccurrence", "LastOccurrence"):
        assert item.find(_t(series_only)) is None, series_only
    names = _names(item)
    assert names == in_schema_order("MeetingRequestMessageType", names)


async def test_the_associated_item_of_an_occurrence_request_is_that_occurrence(
    ews: Fixture,
) -> None:
    factory, client = ews
    _deliver(factory, _series_invite())
    request_id = _deliver(factory, _occurrence_invite())

    item = await _get(
        client, request_id, "IdOnly", "meeting:AssociatedCalendarItemId", "meeting:UID"
    )
    associated = item.find(_t("AssociatedCalendarItemId"))
    assert associated is not None
    # what Mail 844 does next: reads the item for its times and its answer
    occurrence = await _get(
        client,
        associated.get("Id") or "",
        "IdOnly",
        "calendar:Start",
        "calendar:UID",
        "calendar:MyResponseType",
    )

    assert occurrence.tag == _t("CalendarItem")
    assert occurrence.findtext(_t("Start")) == "2026-10-27T14:00:00Z"
    assert occurrence.findtext(_t("UID")) == "b8-series"
    assert occurrence.findtext(_t("MyResponseType")) == "NoResponseReceived"


async def test_an_occurrence_with_no_series_on_the_calendar_is_a_plain_occurrence(
    ews: Fixture,
) -> None:
    """With no series to say it is an edit, an occurrence left where the pattern puts it is a plain
    one, and one the message moves is an exception."""
    factory, client = ews
    unmoved = google_mail(
        ALICE,
        uid="b8-orphan",
        attendees=[(ALICE, "Alice Example")],
        recurrence_id="20261027T110000",
        start="20261027T110000",
        end="20261027T120000",
    )
    plain = await _get(client, _deliver(factory, unmoved))
    moved = await _get(client, _deliver(factory, _occurrence_invite()))

    assert plain.findtext(_t("CalendarItemType")) == "Occurrence"
    assert moved.findtext(_t("CalendarItemType")) == "Exception"


# --------------------------------------------------------------------------- #
# IdOnly: what is asked is what is answered
# --------------------------------------------------------------------------- #


async def test_an_idonly_request_is_answered_exactly_what_it_asks(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver(factory, _series_invite())

    asked = await _get(
        client,
        request_id,
        "IdOnly",
        "meetingRequest:IntendedFreeBusyStatus",
        "calendar:Recurrence",
        "calendar:DateTimeStamp",
        "item:ReminderMinutesBeforeStart",
        "item:Sensitivity",
        "calendar:RequiredAttendees",
    )

    assert _names(asked) == [
        "ItemId",
        "Sensitivity",
        "ReminderMinutesBeforeStart",
        "DateTimeStamp",
        "IntendedFreeBusyStatus",
        "RequiredAttendees",
        "Recurrence",
    ]


async def test_an_idonly_request_for_nothing_new_is_unchanged(ews: Fixture) -> None:
    """Mail 844's own property list: the answer has none of the new elements in it."""
    factory, client = ews
    request_id = _deliver(factory, _series_invite())

    item = await _get(
        client,
        request_id,
        "IdOnly",
        "meeting:AssociatedCalendarItemId",
        "meeting:IsOutOfDate",
        "meeting:HasBeenProcessed",
        "meeting:ResponseType",
        "calendar:Location",
        "calendar:Start",
        "calendar:End",
        "calendar:IsAllDayEvent",
        "message:IsResponseRequested",
        "calendar:UID",
        version="Exchange2007_SP1",
    )

    assert _names(item) == [
        "ItemId",
        "IsResponseRequested",
        "AssociatedCalendarItemId",
        "IsOutOfDate",
        "HasBeenProcessed",
        "ResponseType",
        "UID",
        "Start",
        "End",
        "IsAllDayEvent",
        "Location",
    ]


# --------------------------------------------------------------------------- #
# A cancellation
# --------------------------------------------------------------------------- #


async def test_a_series_cancellation_serves_the_cancelled_series(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, outlook_mail(ALICE, uid="b8-cs", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"))
    cancel_id = _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="b8-cs",
            method="CANCEL",
            sequence=1,
            rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4",
            dtstamp="20261014T080000Z",
        ),
    )

    item = await _get(client, cancel_id)

    assert item.tag == _t("MeetingCancellation")
    assert item.findtext(_t("CalendarItemType")) == "RecurringMaster"
    assert item.find(f"{_t('Recurrence')}/{_t('WeeklyRecurrence')}") is not None
    assert item.findtext(_t("DateTimeStamp")) == "2026-10-14T08:00:00Z"
    assert item.findtext(_t("IsOutOfDate")) == "false"
    assert item.findtext(_t("IsOrganizer")) == "false"
    assert item.find(_t("RecurrenceId")) is None
    assert item.find(_t("Organizer")) is None  # not a cancellation child
    names = _names(item)
    assert names == in_schema_order("MeetingCancellationMessageType", names)


async def test_an_occurrence_cancellation_names_the_occurrence_not_its_id(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, outlook_mail(ALICE, uid="b8-co", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"))
    cancel_id = _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="b8-co",
            method="CANCEL",
            sequence=1,
            recurrence_id="20261027T110000",
            start="20261027T110000",
        ),
    )

    item = await _get(client, cancel_id)

    assert item.findtext(_t("RecurrenceId")) == "2026-10-27T11:00:00Z"
    assert item.findtext(_t("CalendarItemType")) == "Exception"  # the series holds it as removed
    assert item.find(_t("Recurrence")) is None
    # the occurrence is gone from the calendar: the message points at the series that is left
    associated = item.find(_t("AssociatedCalendarItemId"))
    assert associated is not None
    series = await _get(client, associated.get("Id") or "", "IdOnly", "calendar:CalendarItemType")
    assert series.findtext(_t("CalendarItemType")) == "RecurringMaster"


# --------------------------------------------------------------------------- #
# A response, on the organizer's side
# --------------------------------------------------------------------------- #


async def _find_in(client: TestClient, address: str, folder: str, kind: str) -> str:
    (found,) = await _client(client, address).find_item(folder)
    node = found.find(f".//{_t(kind)}/{_t('ItemId')}")
    assert node is not None, f"no {kind} in {address}'s {folder}"
    return node.get("Id") or ""


async def test_a_response_says_which_meeting_it_answers(ews: Fixture) -> None:
    factory, client = ews
    organizer = _client(client, ALICE)
    await organizer.create_calendar_meeting(
        "Planning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z", required=[BOB], location="R1"
    )
    request = await _find_in(client, BOB, "inbox", "MeetingRequest")
    await _client(client, BOB).accept_item(request)
    response_id = await _find_in(client, ALICE, "inbox", "MeetingResponse")

    item = await _get(client, response_id)

    assert item.tag == _t("MeetingResponse")
    assert item.findtext(_t("ResponseType")) == "Accept"
    assert item.findtext(_t("Start")) == "2026-10-22T09:00:00Z"
    assert item.findtext(_t("End")) == "2026-10-22T10:00:00Z"
    assert item.findtext(_t("Location")) == "R1"
    assert item.findtext(_t("CalendarItemType")) == "Single"
    assert item.findtext(_t("IsOrganizer")) == "true"  # it is the organizer's mailbox
    assert item.findtext(_t("IsOutOfDate")) == "false"
    # ...and the organizer's own meeting is the item it is associated with
    associated = item.find(_t("AssociatedCalendarItemId"))
    assert associated is not None
    meeting = await _get(
        client, associated.get("Id") or "", "IdOnly", "calendar:UID", "item:Subject"
    )
    assert meeting.findtext(_t("Subject")) == "Planning"
    assert meeting.findtext(_t("UID")) == item.findtext(_t("UID"))
    names = _names(item)
    assert names == in_schema_order("MeetingResponseMessageType", names)


async def test_a_response_to_a_series_carries_its_pattern(ews: Fixture) -> None:
    factory, client = ews
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-22Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    await _client(client, ALICE).create_calendar_meeting(
        "Daily",
        "2026-10-22T09:00:00Z",
        "2026-10-22T10:00:00Z",
        required=[BOB],
        recurrence_xml=recurrence,
    )
    request = await _find_in(client, BOB, "inbox", "MeetingRequest")
    await _client(client, BOB).accept_item(request)

    item = await _get(client, await _find_in(client, ALICE, "inbox", "MeetingResponse"))

    assert (
        item.findtext(_t("CalendarItemType")) == "RecurringMaster"
    )  # (R909: Recurrence is served)
    assert item.find(f"{_t('Recurrence')}/{_t('DailyRecurrence')}") is not None
    assert item.findtext(_t("Start")) == "2026-10-22T09:00:00Z"


async def test_a_response_to_one_occurrence_names_the_occurrence(ews: Fixture) -> None:
    factory, client = ews
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-22Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    await _client(client, ALICE).create_calendar_meeting(
        "Daily",
        "2026-10-22T09:00:00Z",
        "2026-10-22T10:00:00Z",
        required=[BOB],
        location="R1",
        recurrence_xml=recurrence,
    )
    bob = _client(client, BOB)
    await bob.accept_item(await _find_in(client, BOB, "inbox", "MeetingRequest"))
    master = await _get(client, _calendar_item_id(factory, BOB), address=BOB)
    second = master.find(f"{_t('FirstOccurrence')}/{_t('ItemId')}")
    assert second is not None
    # (the second day: the occurrence ids are the calendar copy's)
    occurrences = await _get(client, second.get("Id") or "", address=BOB)
    assert occurrences.tag == _t("CalendarItem")
    (declined,) = await bob.decline_item(second.get("Id") or "")
    assert declined.findtext(_m("ResponseCode")) == "NoError"

    response_ids = []
    (found,) = await _client(client, ALICE).find_item("inbox")
    for node in found.iter(_t("MeetingResponse")):
        item_id = node.find(_t("ItemId"))
        assert item_id is not None
        response_ids.append(item_id.get("Id") or "")
    items = [await _get(client, item_id) for item_id in response_ids]
    declines = [i for i in items if i.findtext(_t("ResponseType")) == "Decline"]
    assert len(declines) == 1
    (item,) = declines

    assert item.findtext(_t("RecurrenceId")) == "2026-10-22T09:00:00Z"
    assert item.findtext(_t("Start")) == "2026-10-22T09:00:00Z"
    assert item.findtext(_t("End")) == "2026-10-22T10:00:00Z"
    assert item.findtext(_t("CalendarItemType")) == "Occurrence"
    # an answer to ONE occurrence names the occurrence (RecurrenceId, above) and still carries the
    # series' pattern, as Exchange 2013+ serves it (MTGS S02_TC03 R909)
    assert item.find(f"{_t('Recurrence')}/{_t('DailyRecurrence')}") is not None
    # the organizer's occurrence, readable as the message says
    associated = item.find(_t("AssociatedCalendarItemId"))
    assert associated is not None
    occurrence = await _get(client, associated.get("Id") or "", "IdOnly", "calendar:Start")
    assert occurrence.findtext(_t("Start")) == "2026-10-22T09:00:00Z"
