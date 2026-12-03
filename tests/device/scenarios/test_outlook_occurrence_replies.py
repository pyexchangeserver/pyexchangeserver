"""Answering ONE occurrence of an externally organised series.

The first real-Outlook round (2026-10-13): Outlook.com organised a weekly series "pyx E1"
(Tuesdays 11:00 Europe/London, 20 Oct - 3 Nov 2026), moved the 20 Oct and 27 Oct occurrences to
12:00 (each sent as a REQUEST for that occurrence alone: ``RECURRENCE-ID;TZID=GMT Standard Time``,
a new DTSTART, SEQUENCE 2) and cancelled 3 Nov. Answering them failed twice over: the occurrence's
own ItemId was ErrorItemNotFound, and the REPLY the server did send for the occurrence's request
message carried no RECURRENCE-ID, so Outlook could not match it and kept showing "did not respond"
(RFC 5546 §3.2.3). The two dates straddle the UK clock change on 25 Oct 2026, so one answer is
11:00 BST (10:00Z) and the other 11:00 GMT (11:00Z).

These scenarios feed the server exactly those messages, as Outlook wrote them (a Windows TZID with
its VTIMEZONE), and answer the way the Mac does (AcceptItem / DeclineItem naming the occurrence's
ItemId, or the occurrence's request message) and the way the iPhone does (MeetingResponse with an
InstanceId, or on the request mail). The REPLY must name the occurrence in the form its organizer
used -- a Windows TZID, an IANA TZID, UTC, a DATE -- with the organizer's UID and the SEQUENCE of
the version being answered.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pyexchangeserver.content.imip import parse_vcalendar
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.oxwsitemid import decode_occurrence_id, encode_occurrence_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import (
    Mail,
    World,
    mac_occurrence,
    occurrence_infos,
    occurrence_item,
    response_code,
)

UID = "040000008200E00074C5B7101A82E00800000000F0A1B2C3D4E5F601"
ORGANIZER = "pat@example.com"
SUBJECT = "pyx E1"
ZONE = "GMT Standard Time"

#: The VTIMEZONE Outlook sends for GMT Standard Time.
VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    f"TZID:{ZONE}",
    "BEGIN:STANDARD",
    "DTSTART:16011028T020000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0000",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010325T010000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
    "TZOFFSETFROM:+0000",
    "TZOFFSETTO:+0100",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


@dataclass(frozen=True)
class Spelling:
    """How an organizer writes the instants of its messages."""

    kind: str  # "tzid" | "utc" | "date"
    tzid: str = ZONE

    def at(self, name: str, local: str) -> str:
        """The content line ``name`` (DTSTART, DTEND, RECURRENCE-ID) at wall time ``local``
        (``yyyymmddThhmmss``); in UTC the caller passes the UTC time."""
        if self.kind == "tzid":
            return f"{name};TZID={self.tzid}:{local}"
        if self.kind == "date":
            return f"{name};VALUE=DATE:{local[:8]}"
        return f"{name}:{local}Z"

    def prefix(self, name: str) -> str:
        """The start of that content line, to find it in a message by."""
        if self.kind == "tzid":
            return f"{name};TZID="
        return f"{name};VALUE=DATE:" if self.kind == "date" else f"{name}:"


OUTLOOK = Spelling("tzid", ZONE)


def _ical(method: str, *vevents: list[str], spelling: Spelling = OUTLOOK) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
            "VERSION:2.0",
            f"METHOD:{method}",
            *(VTIMEZONE if spelling == OUTLOOK else []),
            *(line for vevent in vevents for line in vevent),
            "END:VCALENDAR",
            "",
        ]
    )


def _vevent(
    spelling: Spelling,
    *,
    dtstart: str,
    dtend: str,
    sequence: int,
    recurrence_id: str | None = None,
    rrule: str | None = None,
    status: str | None = None,
) -> list[str]:
    return [
        "BEGIN:VEVENT",
        f"UID:{UID}",
        "DTSTAMP:20261013T120000Z",
        *([spelling.at("RECURRENCE-ID", recurrence_id)] if recurrence_id else []),
        spelling.at("DTSTART", dtstart),
        spelling.at("DTEND", dtend),
        f"SUMMARY:{SUBJECT}",
        f"ORGANIZER;CN=Alex Example:mailto:{ORGANIZER}",
        "ATTENDEE;CN=user-a;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:user-a@example.org",
        *([f"RRULE:{rrule}"] if rrule else []),
        *([f"STATUS:{status}"] if status else []),
        f"SEQUENCE:{sequence}",
        "END:VEVENT",
    ]


def send(world: World, method: str, *vevents: list[str], spelling: Spelling = OUTLOOK) -> None:
    world.deliver_ical(
        _ical(method, *vevents, spelling=spelling),
        subject=SUBJECT,
        sender=ORGANIZER,
        sender_name="Alex Example",
        method=method,
    )


WEEKLY_TO_3_NOV = "FREQ=WEEKLY;UNTIL=20261103T120000Z;INTERVAL=1;BYDAY=TU;WKST=SU"


def deliver_outlook_series(world: World) -> None:
    """The series, the two moved occurrences and the cancelled third, as Outlook sent them."""
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T110000",
            dtend="20261020T120000",
            sequence=0,
            rrule=WEEKLY_TO_3_NOV,
        ),
    )
    for original, moved_start, moved_end in (
        ("20261020T110000", "20261020T120000", "20261020T130000"),
        ("20261027T110000", "20261027T120000", "20261027T130000"),
    ):
        send(
            world,
            "REQUEST",
            _vevent(
                OUTLOOK, dtstart=moved_start, dtend=moved_end, sequence=2, recurrence_id=original
            ),
        )
    send(
        world,
        "CANCEL",
        _vevent(
            OUTLOOK,
            dtstart="20261103T110000",
            dtend="20261103T120000",
            sequence=3,
            recurrence_id="20261103T110000",
            status="CANCELLED",
        ),
    )


def replies(world: World, method: str = "REPLY") -> list[Mail]:
    return [mail for mail in world.relayed() if mail.method == method]


def check_reply(
    mail: Mail,
    *,
    original: str,
    start: str,
    end: str,
    partstat: str,
    sequence: int = 2,
    spelling: Spelling = OUTLOOK,
    method: str = "REPLY",
) -> None:
    """The message names the occurrence as the organizer did, answers the organizer's UID at the
    SEQUENCE of the version it answers, and carries that occurrence's own (moved) times."""
    assert mail.method == method
    assert mail.to == [ORGANIZER]
    assert mail.line("UID:") == f"UID:{UID}"
    assert mail.line("RECURRENCE-ID") == spelling.at("RECURRENCE-ID", original)
    assert mail.line(spelling.prefix("DTSTART")) == spelling.at("DTSTART", start)
    assert mail.line(spelling.prefix("DTEND")) == spelling.at("DTEND", end)
    assert f"PARTSTAT={partstat}" in mail.line("ATTENDEE")
    assert mail.line("SEQUENCE:") == f"SEQUENCE:{sequence}"
    assert "FREQ=WEEKLY" not in mail.ical  # one occurrence, not the series
    if spelling.kind == "tzid":
        assert f"TZID:{spelling.tzid}" in mail.ical  # the zone, defined for whoever reads it
    else:
        assert "VTIMEZONE" not in mail.ical


def check_moved_replies(first: Mail, second: Mail) -> None:
    check_reply(
        first,
        original="20261020T110000",
        start="20261020T120000",
        end="20261020T130000",
        partstat="ACCEPTED",
    )
    check_reply(
        second,
        original="20261027T110000",
        start="20261027T120000",
        end="20261027T130000",
        partstat="DECLINED",
    )


async def inbox_requests(world: World) -> list[str]:
    """The ``Start`` of every meeting request still in the Inbox, earliest first."""
    return sorted(
        item.fields["Start"]
        for item in await world.mac.items("inbox")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    )


# --------------------------------------------------------------------------- #
# The Mac (EWS): AcceptItem / DeclineItem naming an occurrence
# --------------------------------------------------------------------------- #


async def test_accepting_and_declining_the_moved_occurrences_by_their_item_ids(
    world: World,
) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    moved = {row["OriginalStart"]: row for row in occurrence_infos(series, "ModifiedOccurrences")}
    assert sorted(moved) == ["2026-10-20T10:00:00Z", "2026-10-27T11:00:00Z"]
    first, second = moved["2026-10-20T10:00:00Z"], moved["2026-10-27T11:00:00Z"]
    assert (first["Start"], second["Start"]) == ("2026-10-20T11:00:00Z", "2026-10-27T12:00:00Z")
    assert decode_occurrence_id(first["Id"]) is not None  # an exception's id, not the series'

    (accepted,) = await world.mac.ews.accept_item(first["Id"])
    assert accepted.get("ResponseClass") == "Success", response_code(accepted)
    (declined,) = await world.mac.ews.decline_item(second["Id"])
    assert declined.get("ResponseClass") == "Success", response_code(declined)

    first_reply, second_reply = replies(world)
    check_moved_replies(first_reply, second_reply)


async def test_an_accepted_occurrence_comes_back_as_its_own_item(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]

    (accepted,) = await world.mac.ews.accept_item(first["Id"])

    item_id = accepted.find(f"{{{NS_M}}}Items/{{{NS_T}}}CalendarItem/{{{NS_T}}}ItemId")
    assert item_id is not None
    assert item_id.get("Id") == first["Id"]  # the occurrence's id, not the master's


async def test_an_unedited_occurrence_is_answered_by_the_id_get_item_gave_it(
    world: World,
) -> None:
    """GetItem OccurrenceItemId InstanceIndex=3 -> its ItemId -> TentativelyAcceptItem: the
    occurrence was never edited, so the answer creates its exception; the REPLY carries the
    series' own times and SEQUENCE."""
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T110000",
            dtend="20261020T120000",
            sequence=1,
            rrule="FREQ=WEEKLY;COUNT=4;INTERVAL=1;BYDAY=TU;WKST=SU",
        ),
    )
    series = await world.mac.item("calendar", SUBJECT)
    third = occurrence_item(await mac_occurrence(world.mac, series, 3))  # 3 Nov, on GMT
    assert third.fields["CalendarItemType"] == "Occurrence"

    (answered,) = await world.mac.ews.accept_item(third.item_id, tentative=True)

    assert answered.get("ResponseClass") == "Success", response_code(answered)
    (reply,) = replies(world)
    check_reply(
        reply,
        original="20261103T110000",
        start="20261103T110000",
        end="20261103T120000",
        partstat="TENTATIVE",
        sequence=1,  # the series' own SEQUENCE: no update for this occurrence ever came
    )
    # It is an exception now, answered Tentative; the series is not.
    again = occurrence_item(await mac_occurrence(world.mac, series, 3))
    assert again.fields["CalendarItemType"] == "Exception"
    (event,) = await world.iphone.sync("Calendar")
    assert event.get("ResponseType") == "5"
    occurrence = event.exception("2026-11-03T11:00:00.000Z")
    assert occurrence is not None
    assert (occurrence["ResponseType"], occurrence["BusyStatus"]) == ("2", "1")


async def test_an_occurrence_answer_leaves_the_series_alone(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first, second = (row["Id"] for row in occurrence_infos(series, "ModifiedOccurrences"))

    await world.mac.ews.accept_item(first)
    await world.mac.ews.decline_item(second)

    (event,) = await world.iphone.sync("Calendar")
    assert event.get("ResponseType") == "5"  # the series: still not responded
    assert event.get("MeetingStatus") == "3"
    assert event.data is not None and event.data.find("Recurrence") is not None
    accepted = event.exception("2026-10-20T10:00:00.000Z")
    assert accepted is not None and accepted["ResponseType"] == "3"
    assert event.deleted_occurrences() == ["2026-10-27T11:00:00.000Z", "2026-11-03T11:00:00.000Z"]


async def test_the_occurrence_request_in_the_inbox_is_answered_as_that_occurrence(
    world: World,
) -> None:
    """Outlook's occurrence-specific REQUEST is a message about ONE occurrence: accepting it must
    neither lose the rest of the series nor send an unnamed REPLY."""
    deliver_outlook_series(world)
    assert await inbox_requests(world) == [
        "2026-10-20T10:00:00Z",  # the series
        "2026-10-20T11:00:00Z",  # its 20 Oct update (12:00 BST)
        "2026-10-27T12:00:00Z",  # its 27 Oct update (12:00 GMT)
    ]
    requests = {
        item.fields["Start"]: item
        for item in await world.mac.items("inbox")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    }

    (accepted,) = await world.mac.ews.accept_item(requests["2026-10-20T11:00:00Z"].item_id)
    assert accepted.get("ResponseClass") == "Success", response_code(accepted)
    (declined,) = await world.mac.ews.decline_item(requests["2026-10-27T12:00:00Z"].item_id)
    assert declined.get("ResponseClass") == "Success", response_code(declined)

    first_reply, second_reply = replies(world)
    check_moved_replies(first_reply, second_reply)
    # The series is still there, whole, with its own answer untouched.
    (event,) = await world.iphone.sync("Calendar")
    assert event.data is not None and event.data.find("Recurrence") is not None
    assert event.get("ResponseType") == "5"
    assert event.get("StartTime") == "20261020T100000Z"
    exception = event.exception("2026-10-20T10:00:00.000Z")
    assert exception is not None and exception["ResponseType"] == "3"
    assert "2026-10-27T11:00:00.000Z" in event.deleted_occurrences()
    # ...and the two answered requests left the Inbox; the series' own invitation did not.
    assert await inbox_requests(world) == ["2026-10-20T10:00:00Z"]


async def test_answering_from_the_calendar_retires_only_that_occurrences_requests(
    world: World,
) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]

    await world.mac.ews.accept_item(first["Id"])

    # The 20 Oct update is answered; the series' own invitation and the 27 Oct update still wait.
    assert await inbox_requests(world) == ["2026-10-20T10:00:00Z", "2026-10-27T12:00:00Z"]


async def test_a_reply_carries_the_latest_sequence_of_the_occurrence_it_answers(
    world: World,
) -> None:
    deliver_outlook_series(world)
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T123000",
            dtend="20261020T133000",
            sequence=5,
            recurrence_id="20261020T110000",
        ),
    )
    series = await world.mac.item("calendar", SUBJECT)
    first = next(
        row
        for row in occurrence_infos(series, "ModifiedOccurrences")
        if row["OriginalStart"] == "2026-10-20T10:00:00Z"
    )
    assert first["Start"] == "2026-10-20T11:30:00Z"  # 12:30 BST

    await world.mac.ews.accept_item(first["Id"])

    (reply,) = replies(world)
    check_reply(
        reply,
        original="20261020T110000",
        start="20261020T123000",
        end="20261020T133000",
        partstat="ACCEPTED",
        sequence=5,
    )


async def test_a_new_time_proposal_for_one_occurrence_names_the_occurrence(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]

    (proposed,) = await world.mac.ews.propose_new_time(
        first["Id"], "2026-10-20T13:00:00Z", "2026-10-20T14:00:00Z"
    )

    assert proposed.get("ResponseClass") == "Success", response_code(proposed)
    (counter,) = replies(world, "COUNTER")
    check_reply(
        counter,
        original="20261020T110000",
        start="20261020T140000",  # 13:00Z is 14:00 BST
        end="20261020T150000",
        partstat="TENTATIVE",
        method="COUNTER",
    )


async def test_an_accept_with_a_proposed_time_for_one_occurrence_sends_both(
    world: World,
) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]

    await world.mac.ews.accept_item(
        first["Id"], proposed_start="2026-10-20T13:00:00Z", proposed_end="2026-10-20T14:00:00Z"
    )

    (reply,) = replies(world)
    (counter,) = replies(world, "COUNTER")
    assert reply.line("RECURRENCE-ID") == counter.line("RECURRENCE-ID")
    assert counter.line("DTSTART;") == f"DTSTART;TZID={ZONE}:20261020T140000"


async def test_a_new_time_proposal_on_the_occurrence_request_names_the_occurrence(
    world: World,
) -> None:
    deliver_outlook_series(world)
    requests = {
        item.fields["Start"]: item
        for item in await world.mac.items("inbox")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    }

    (proposed,) = await world.mac.ews.propose_new_time(
        requests["2026-10-27T12:00:00Z"].item_id, "2026-10-27T14:00:00Z", "2026-10-27T15:00:00Z"
    )

    assert proposed.get("ResponseClass") == "Success", response_code(proposed)
    (counter,) = replies(world, "COUNTER")
    check_reply(
        counter,
        original="20261027T110000",
        start="20261027T140000",  # GMT: the same clock as UTC
        end="20261027T150000",
        partstat="TENTATIVE",
        method="COUNTER",
    )


async def test_an_invitation_to_one_occurrence_alone_is_answered_with_its_recurrence_id(
    world: World,
) -> None:
    """Invited to a single occurrence of someone else's series: no series is held, the placed
    copy IS that occurrence, and every answer to it still names the occurrence."""
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T120000",
            dtend="20261020T130000",
            sequence=2,
            recurrence_id="20261020T110000",
        ),
    )
    (request,) = [
        item
        for item in await world.mac.items("inbox")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    ]
    copy = await world.mac.item("calendar", SUBJECT)
    assert copy.fields["CalendarItemType"] == "Single"

    (declined,) = await world.mac.ews.decline_item(request.item_id)
    assert declined.get("ResponseClass") == "Success", response_code(declined)
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T120000",
            dtend="20261020T130000",
            sequence=3,
            recurrence_id="20261020T110000",
        ),
    )
    copy = await world.mac.item("calendar", SUBJECT)
    (accepted,) = await world.mac.ews.accept_item(copy.item_id)
    assert accepted.get("ResponseClass") == "Success", response_code(accepted)

    declined_reply, accepted_reply = replies(world)
    check_reply(
        declined_reply,
        original="20261020T110000",
        start="20261020T120000",
        end="20261020T130000",
        partstat="DECLINED",
    )
    check_reply(
        accepted_reply,
        original="20261020T110000",
        start="20261020T120000",
        end="20261020T130000",
        partstat="ACCEPTED",
        sequence=3,
    )


# --------------------------------------------------------------------------- #
# What an occurrence id can be refused for
# --------------------------------------------------------------------------- #


def _ids_of(item_id: str) -> tuple[int, int]:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    return decoded


def _epoch(instant: str) -> int:
    return int(datetime.strptime(instant, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


async def test_an_occurrence_the_organizer_cancelled_cannot_be_answered(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    mailbox_id, master_mid = _ids_of(series.item_id)
    cancelled = encode_occurrence_id(mailbox_id, master_mid, _epoch("2026-11-03T11:00:00Z"))

    (message,) = await world.mac.ews.accept_item(cancelled)

    assert message.get("ResponseClass") == "Error"
    assert response_code(message) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    assert replies(world) == []


async def test_an_id_that_names_no_occurrence_is_not_found(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    mailbox_id, master_mid = _ids_of(series.item_id)
    # A Wednesday: the pattern puts no occurrence there.
    nowhere = encode_occurrence_id(mailbox_id, master_mid, _epoch("2026-10-21T11:00:00Z"))

    # A well-formed occurrence id of nothing is not found; "AAAA" is not an id of this server at
    # all and "" is no id (these two were ErrorItemNotFound as well).
    for reference, code in (
        (nowhere, "ErrorItemNotFound"),
        ("AAAA", "ErrorInvalidIdMalformed"),
        ("", "ErrorInvalidIdEmpty"),
    ):
        (message,) = await world.mac.ews.accept_item(reference)
        assert response_code(message) == code, reference
    assert replies(world) == []


async def test_an_occurrence_of_a_meeting_you_organise_cannot_be_answered(world: World) -> None:
    props = {
        "eas:Calendar:StartTime": "20261020T100000Z",
        "eas:Calendar:EndTime": "20261020T110000Z",
        "eas:Calendar:UID": "mine-uid",
        "eas:Calendar:MeetingStatus": "1",  # a meeting this mailbox organises
        "eas:Calendar:_recurrence": Recurrence(type=WEEKLY, interval=1, day_of_week=4).to_json(),
    }
    with session_scope(world.server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        mine = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Mine",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=k, prop_type=0x1F, value_text=v) for k, v in props.items()
            ],
        )
        occurrence = encode_occurrence_id(mine.mailbox_id, mine.mid, _epoch("2026-10-20T10:00:00Z"))

    (message,) = await world.mac.ews.accept_item(occurrence)

    assert response_code(message) == "ErrorInvalidReferenceItem"
    assert replies(world) == []


# --------------------------------------------------------------------------- #
# The form of the organizer's RECURRENCE-ID is the form of the REPLY's
# --------------------------------------------------------------------------- #


async def _accept_second_occurrence(world: World, spelling: Spelling, start: str, end: str) -> Mail:
    """A weekly series in ``spelling`` of three occurrences; accept the 2nd."""
    send(
        world,
        "REQUEST",
        _vevent(
            spelling, dtstart=start, dtend=end, sequence=0, rrule="FREQ=WEEKLY;COUNT=3;BYDAY=TU"
        ),
        spelling=spelling,
    )
    series = await world.mac.item("calendar", SUBJECT)
    second = occurrence_item(await mac_occurrence(world.mac, series, 2))
    (answered,) = await world.mac.ews.accept_item(second.item_id)
    assert answered.get("ResponseClass") == "Success", response_code(answered)
    (reply,) = replies(world)
    return reply


async def test_a_utc_series_is_answered_in_utc(world: World) -> None:
    spelling = Spelling("utc")
    reply = await _accept_second_occurrence(world, spelling, "20261020T100000", "20261020T110000")
    check_reply(
        reply,
        original="20261027T100000",
        start="20261027T100000",
        end="20261027T110000",
        partstat="ACCEPTED",
        sequence=0,
        spelling=spelling,
    )


async def test_an_all_day_series_is_answered_with_dates(world: World) -> None:
    spelling = Spelling("date")
    reply = await _accept_second_occurrence(world, spelling, "20261020T000000", "20261021T000000")
    assert reply.line("RECURRENCE-ID") == "RECURRENCE-ID;VALUE=DATE:20261027"
    assert reply.line("DTSTART;") == "DTSTART;VALUE=DATE:20261027"
    assert reply.line("DTEND;") == "DTEND;VALUE=DATE:20261028"
    assert "VTIMEZONE" not in reply.ical


@pytest.mark.parametrize("tzid", ["Europe/London", "Europe/Amsterdam"])
async def test_an_iana_tzid_is_echoed_as_written(world: World, tzid: str) -> None:
    """Google writes ``TZID=Europe/London`` where Outlook writes ``GMT Standard Time``: one zone,
    two spellings, and the REPLY repeats whichever the organizer used."""
    spelling = Spelling("tzid", tzid)
    reply = await _accept_second_occurrence(world, spelling, "20261020T110000", "20261020T120000")
    check_reply(
        reply,
        original="20261027T110000",
        start="20261027T110000",
        end="20261027T120000",
        partstat="ACCEPTED",
        sequence=0,
        spelling=spelling,
    )


# --------------------------------------------------------------------------- #
# The iPhone (EAS MeetingResponse)
# --------------------------------------------------------------------------- #

FIRST_DOTTED, SECOND_DOTTED = "2026-10-20T10:00:00.000Z", "2026-10-27T11:00:00.000Z"


async def test_the_iphone_answers_an_occurrence_by_its_instance_id_in_the_organizers_form(
    world: World,
) -> None:
    deliver_outlook_series(world)
    await world.iphone.sync("Inbox")
    (series,) = await world.iphone.sync("Calendar")

    accepted = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id=FIRST_DOTTED
    )
    declined = await world.iphone.respond(
        series.server_id, 3, folder="Calendar", instance_id=SECOND_DOTTED
    )

    assert (accepted["Status"], declined["Status"]) == ("1", "1")
    first_reply, second_reply = replies(world)
    check_moved_replies(first_reply, second_reply)
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.get("ResponseType") == "5"  # the series' own answer is untouched
    exception = changed.exception(FIRST_DOTTED)
    assert exception is not None and exception["ResponseType"] == "3"


async def test_the_iphone_answers_the_occurrence_request_mail_as_that_occurrence(
    world: World,
) -> None:
    deliver_outlook_series(world)
    mail = await world.iphone.sync("Inbox")
    by_start = {item.get("StartTime"): item for item in mail if item.get("StartTime")}
    first = by_start["2026-10-20T11:00:00.000Z"]  # Outlook's update for the 20 Oct occurrence
    second = by_start["2026-10-27T12:00:00.000Z"]
    await world.iphone.sync("Calendar")

    assert (await world.iphone.respond(first.server_id, 1))["Status"] == "1"
    assert (await world.iphone.respond(second.server_id, 3))["Status"] == "1"

    first_reply, second_reply = replies(world)
    check_moved_replies(first_reply, second_reply)
    (series,) = (await world.iphone.sync("Calendar")).changed
    assert series.data is not None and series.data.find("Recurrence") is not None
    assert series.get("ResponseType") == "5"  # the series' answer was never given
    assert "2026-10-27T11:00:00.000Z" in series.deleted_occurrences()


# --------------------------------------------------------------------------- #
# What the server keeps of the organizer's message, and reads back of its own
# --------------------------------------------------------------------------- #


async def test_the_reply_is_read_back_to_the_occurrence_it_names(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]
    await world.mac.ews.accept_item(first["Id"])

    (reply,) = replies(world)

    parsed = parse_vcalendar(reply.ical)
    assert parsed["recurrenceid"] == "20261020T100000Z"  # 11:00 BST, whatever the zone is called
    assert parsed["dtstart"] == "20261020T110000Z"  # the moved 12:00 BST
    assert parsed["uid"] == UID
    assert parsed["sequence"] == "2"


def test_the_parse_keeps_the_organizers_tzid_text() -> None:
    parsed = parse_vcalendar(
        _ical(
            "REQUEST",
            _vevent(
                OUTLOOK,
                dtstart="20261020T120000",
                dtend="20261020T130000",
                sequence=2,
                recurrence_id="20261020T110000",
            ),
        )
    )
    assert parsed["recurrenceid"] == "20261020T100000Z"
    assert parsed["tzid"] == ZONE
    utc = Spelling("utc")
    unzoned = parse_vcalendar(
        _ical(
            "REQUEST",
            _vevent(utc, dtstart="20261020T100000", dtend="20261020T110000", sequence=0),
            spelling=utc,
        )
    )
    assert "tzid" not in unzoned


async def test_the_delivered_request_is_marked_with_its_occurrence(world: World) -> None:
    deliver_outlook_series(world)

    with session_scope(world.server.factory) as session:
        requests = session.scalars(
            select(Item)
            .where(Item.message_class == "IPM.Schedule.Meeting.Request")
            .order_by(Item.id)
        ).all()
        marks = [(calendar_prop(r, "RecurrenceId"), calendar_prop(r, "_tzid")) for r in requests]
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        sequences = calendar_prop(copy, "_instance_seq")
        copy_tzid = calendar_prop(copy, "_tzid")

    assert marks == [(None, ZONE), ("20261020T100000Z", ZONE), ("20261027T110000Z", ZONE)]
    assert copy_tzid == ZONE
    # ...and the version each occurrence last stood at: the two moves (SEQUENCE 2), and the
    # cancellation of 3 Nov (SEQUENCE 3), which an older edit arriving late must not undo.
    assert sequences == '{"20261020T100000Z": 2, "20261027T110000Z": 2, "20261103T110000Z": 3}'
