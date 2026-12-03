"""A series-level REQUEST carries the occurrence edits made before it.

Catalogue: Calendar, "Organizer: reschedule / add + remove attendee / cancel". The organizer edits
ONE occurrence of a weekly meeting (the attendees are mailed a one-occurrence REQUEST), deletes
another (a one-occurrence CANCEL), and then changes the SERIES: a longer slot and a new place, an
invitee added, "this and all future events". That REQUEST used to be the bare master, so an
attendee who replaces what they hold by what they are sent -- Gmail, Outlook, iCloud, and a local
mailbox when the series' pattern changed -- saw the moved occurrence jump home and the deleted one
come back. Now the REQUEST is the master plus one RECURRENCE-ID VEVENT per edited occurrence and an
EXDATE per deleted one (RFC 5546 §3.2.2), and the local attendee's calendar keeps both, on the
phone (``calendar:Exceptions``) and on the Mac (``ModifiedOccurrences`` / ``DeletedOccurrences``).

The organizer is the iPhone (EAS Sync Change) or the Mac (EWS UpdateItem); the attendees are a
Gmail-like outside mailbox (what was queued for the relay) and the local ``user-b`` with a phone and
a Mac of its own.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    SECOND_ADDRESS,
    EasItem,
    Mail,
    World,
    mac_delete_occurrence,
    mac_edit_occurrence,
    mac_update_ok,
    meeting,
    occurrence_edit,
    occurrence_infos,
    response_code,
    set_field,
)
from scenarios.mail_flows import add_iphone
from scenarios.test_time_zones import LONDON_MEETING_TIME_ZONE

GMAIL = "sam@gmail.example"
START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
SECOND_DOTTED, SECOND = "2026-07-13T09:00:00.000Z", "20260713T090000Z"
THIRD_DOTTED, THIRD = "2026-07-20T09:00:00.000Z", "20260720T090000Z"
SIXTH_DOTTED = "2026-08-10T09:00:00.000Z"
SEND = "SendToAllAndSaveCopy"
WEEKLY_MONDAYS_XML = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
    "<t:StartDate>2026-07-06Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)


def _vevents(mail: Mail) -> list[list[str]]:
    """The content lines of each VEVENT of a message, in order (the master first)."""
    events: list[list[str]] = []
    for line in mail.ical.split("\n"):
        if line == "BEGIN:VEVENT":
            events.append([])
        elif events and line != "END:VEVENT":
            events[-1].append(line)
    return events


def _values(event: list[str], name: str) -> list[str]:
    """The values of the lines named ``name`` (parameters dropped)."""
    return [
        line.partition(":")[2] for line in event if line.split(":", 1)[0].split(";", 1)[0] == name
    ]


def _planning(
    *,
    attendees: tuple[str, ...] = (SECOND_ADDRESS, GMAIL),
    end: str = END,
    location: str = "Room 1",
) -> Element:
    """The weekly meeting the phone sends on every Add and Change of it."""
    return meeting(
        "Review", START, end, attendees=attendees, location=location, weekly=True, notes="Agenda"
    )


async def _edited_series(
    world: World, *, attendees: tuple[str, ...] = (SECOND_ADDRESS, GMAIL)
) -> str:
    """The phone's weekly meeting with occurrence 2 moved to the afternoon, occurrence 3 deleted
    and occurrence 6 retitled."""
    server_id = await world.iphone.add("Calendar", _planning(attendees=attendees))
    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            SECOND_DOTTED,
            Subject="Review (moved)",
            StartTime="20260713T140000Z",
            EndTime="20260713T143000Z",
        ),
    )
    await world.iphone.delete("Calendar", server_id, instance_id=THIRD_DOTTED)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SIXTH_DOTTED, Subject="Review (sixth)")
    )
    return server_id


def _pyx_b_sees_the_edits(phone: EasItem) -> None:
    """The local attendee's phone: occurrence 2 an Exception at its new time, 3 Deleted."""
    moved = phone.exception(SECOND_DOTTED)
    assert moved is not None
    assert (moved["StartTime"], moved["EndTime"]) == ("20260713T140000Z", "20260713T143000Z")
    assert phone.deleted_occurrences() == [THIRD_DOTTED]


async def test_c14_a_reschedule_from_the_iphone_keeps_the_edits_for_gmail_and_pyx_b(
    world_ab: World,
) -> None:
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    server_id = await _edited_series(world_ab)
    sent = len(world_ab.relayed())

    # Reschedule: a longer slot, and a new place.
    await world_ab.iphone.change(
        "Calendar", server_id, _planning(end="20260706T100000Z", location="Room 2")
    )

    # Gmail: the master with the deleted occurrence as an EXDATE, then the two edited occurrences.
    request = world_ab.relayed()[sent:][-1]
    assert (request.method, request.to) == ("REQUEST", [GMAIL])
    master, moved, retitled = _vevents(request)
    assert _values(master, "RRULE") == ["FREQ=WEEKLY;BYDAY=MO"]
    assert _values(master, "DTEND") == ["20260706T100000Z"]
    assert _values(master, "EXDATE") == [THIRD]
    assert _values(moved, "RECURRENCE-ID") == [SECOND]
    assert _values(moved, "DTSTART") == ["20260713T140000Z"]
    assert _values(moved, "DTEND") == ["20260713T143000Z"]
    assert _values(moved, "SUMMARY") == ["Review (moved)"]
    assert _values(moved, "LOCATION") == ["Room 2"]  # the series' new place, not a stale one
    assert _values(retitled, "RECURRENCE-ID") == ["20260810T090000Z"]
    for event in (moved, retitled):
        assert _values(event, "UID") == _values(master, "UID")
        assert _values(event, "SEQUENCE") == _values(master, "SEQUENCE") == ["4"]  # the series' own
        assert _values(event, "ATTENDEE") == _values(master, "ATTENDEE")
        assert _values(event, "ORGANIZER") == _values(master, "ORGANIZER")
        assert not _values(event, "RRULE") and not _values(event, "EXDATE")
    # user-b was sent the very same message.
    assert [len(_vevents(m)) for m in world_ab.inbox(SECOND_ADDRESS)][-1] == 3

    # user-b's Mac.
    on_the_mac = await world_ab.others[SECOND_ADDRESS].item("calendar", "Review")
    assert on_the_mac.fields["End"] == "2026-07-06T10:00:00Z"  # the reschedule itself
    assert sorted(
        i["OriginalStart"] for i in occurrence_infos(on_the_mac, "ModifiedOccurrences")
    ) == [
        "2026-07-13T09:00:00Z",
        "2026-08-10T09:00:00Z",
    ]
    assert on_the_mac.deleted_occurrences() == ["2026-07-20T09:00:00Z"]
    (edited,) = [
        i
        for i in occurrence_infos(on_the_mac, "ModifiedOccurrences")
        if i["OriginalStart"] == "2026-07-13T09:00:00Z"
    ]
    assert (edited["Start"], edited["End"]) == ("2026-07-13T14:00:00Z", "2026-07-13T14:30:00Z")

    # user-b's phone.
    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    assert series.get("EndTime") == "20260706T100000Z"
    _pyx_b_sees_the_edits(series)
    retitled_on_the_phone = series.exception(SIXTH_DOTTED)
    assert retitled_on_the_phone is not None
    assert retitled_on_the_phone["Subject"] == "Review (sixth)"


async def test_c14_an_invitee_added_later_is_sent_the_earlier_edits(world_ab: World) -> None:
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    server_id = await _edited_series(world_ab, attendees=(GMAIL,))
    assert world_ab.inbox(SECOND_ADDRESS) == []  # nobody told user-b yet

    await world_ab.iphone.change(
        "Calendar", server_id, _planning(attendees=(GMAIL, SECOND_ADDRESS))
    )

    (invitation,) = world_ab.inbox(SECOND_ADDRESS)
    master, moved, retitled = _vevents(invitation)
    assert _values(master, "EXDATE") == [THIRD]
    assert _values(moved, "RECURRENCE-ID") == [SECOND]
    assert _values(retitled, "SUMMARY") == ["Review (sixth)"]
    for event in (master, moved, retitled):  # user-b is on the master and on every override
        assert SECOND_ADDRESS in _values(event, "ATTENDEE")[-1]
    assert (world_ab.relayed()[-1].method, world_ab.relayed()[-1].to) == ("REQUEST", [GMAIL])
    assert len(_vevents(world_ab.relayed()[-1])) == 3  # Gmail is told again, edits included

    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    _pyx_b_sees_the_edits(series)
    on_the_mac = await world_ab.others[SECOND_ADDRESS].item("calendar", "Review")
    assert on_the_mac.deleted_occurrences() == ["2026-07-20T09:00:00Z"]
    assert len(occurrence_infos(on_the_mac, "ModifiedOccurrences")) == 2


async def test_c14_cutting_the_series_keeps_the_edits_before_the_cut_for_the_attendees(
    world_ab: World,
) -> None:
    """ "This and all future events" from occurrence 5: before this fix the local attendee's server
    read the new end as a different series and dropped the moved and the deleted occurrence."""
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    server_id = await _edited_series(world_ab)
    sent = len(world_ab.relayed())

    cut = _planning()
    recurrence = cut.find("Recurrence")
    assert recurrence is not None
    recurrence.add(Element("Calendar", "Until", text="20260727T235959Z"))
    await world_ab.iphone.change("Calendar", server_id, cut)

    request = world_ab.relayed()[sent:][-1]
    master, moved = _vevents(request)  # the sixth lies past the cut: it is not restated
    assert "UNTIL=20260727T235959Z" in _values(master, "RRULE")[0]
    assert _values(master, "EXDATE") == [THIRD]
    assert _values(moved, "RECURRENCE-ID") == [SECOND]

    on_the_mac = await world_ab.others[SECOND_ADDRESS].item("calendar", "Review")
    assert [i["OriginalStart"] for i in occurrence_infos(on_the_mac, "ModifiedOccurrences")] == [
        "2026-07-13T09:00:00Z"
    ]
    assert on_the_mac.deleted_occurrences() == ["2026-07-20T09:00:00Z"]
    (last,) = occurrence_infos(on_the_mac, "LastOccurrence")
    assert last["OriginalStart"] == "2026-07-27T09:00:00Z"
    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    _pyx_b_sees_the_edits(series)
    assert series.exception(SIXTH_DOTTED) is None


async def test_c14_an_attendees_answers_survive_a_new_place_but_not_a_move(world_ab: World) -> None:
    """user-b accepts the series and one edited occurrence. A new place keeps both answers; a longer
    slot (the meeting moves) asks about the series again -- the edits stand either way."""
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    server_id = await _edited_series(world_ab)
    (request,) = [i for i in (await phone_b.sync("Inbox")).added if i.subject == "Review"]
    await phone_b.respond(request.server_id, 1)
    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    await phone_b.respond(series.server_id, 2, folder="Calendar", instance_id=SECOND_DOTTED)

    await world_ab.iphone.change("Calendar", server_id, _planning(location="Room 2"))

    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    assert series.get("ResponseType") == "3"  # the series: still accepted
    answered = series.exception(SECOND_DOTTED)
    assert answered is not None and answered["ResponseType"] == "2"  # the occurrence: still maybe
    assert answered["StartTime"] == "20260713T140000Z"
    _pyx_b_sees_the_edits(series)

    await world_ab.iphone.change(
        "Calendar", server_id, _planning(end="20260706T100000Z", location="Room 2")
    )

    await phone_b.sync("Calendar")
    (series,) = phone_b.view("Calendar")
    assert series.get("ResponseType") == "5"  # moved: asked again
    _pyx_b_sees_the_edits(series)


async def test_c14_a_series_update_from_the_mac_keeps_the_edits_in_the_series_zone(
    world_ab: World,
) -> None:
    """The Mac is the organizer of a 09:00 London series: it moves occurrence 2, deletes
    occurrence 3, then gives the series a new place. Gmail's REQUEST restates both in Europe/London
    wall time, and user-b's phone sees them."""
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    (created,) = await world_ab.mac.ews.create_calendar_meeting(
        "Review",
        "2026-07-06T08:00:00Z",
        "2026-07-06T08:30:00Z",
        required=[GMAIL, SECOND_ADDRESS],
        location="Room 1",
        recurrence_xml=WEEKLY_MONDAYS_XML,
        zone_xml=LONDON_MEETING_TIME_ZONE,
    )
    assert created.get("ResponseClass") == "Success"
    series = await world_ab.mac.item("calendar", "Review")
    assert (
        response_code(
            await mac_edit_occurrence(
                world_ab.mac,
                series,
                2,
                set_field(
                    "calendar:Start",
                    "<t:Start>2026-07-13T14:00:00Z</t:Start>",
                    element="CalendarItem",
                ),
                set_field(
                    "calendar:End", "<t:End>2026-07-13T14:30:00Z</t:End>", element="CalendarItem"
                ),
                send="SendOnlyToAll",
            )
        )
        == "NoError"
    )
    assert (
        response_code(
            await mac_delete_occurrence(world_ab.mac, series, 3, cancellations="SendOnlyToAll")
        )
        == "NoError"
    )
    sent = len(world_ab.relayed())

    await mac_update_ok(
        world_ab.mac,
        await world_ab.mac.item("calendar", "Review"),
        set_field("calendar:Location", "<t:Location>Room 2</t:Location>", element="CalendarItem"),
        send=SEND,
    )

    request = world_ab.relayed()[sent:][-1]
    assert (request.method, request.to) == ("REQUEST", [GMAIL])
    master, moved = _vevents(request)
    assert "TZID:Europe/London" in request.ical  # the one VTIMEZONE
    assert _values(master, "LOCATION") == ["Room 2"]
    assert "EXDATE;TZID=Europe/London:20260720T090000" in master
    assert "RECURRENCE-ID;TZID=Europe/London:20260713T090000" in moved
    assert "DTSTART;TZID=Europe/London:20260713T150000" in moved  # 14:00Z in BST
    assert "DTEND;TZID=Europe/London:20260713T153000" in moved
    for event in (master, moved):  # nothing is left in UTC
        for name in ("DTSTART", "DTEND", "EXDATE", "RECURRENCE-ID"):
            assert not any(value.endswith("Z") for value in _values(event, name))

    await phone_b.sync("Calendar")
    (on_the_phone,) = phone_b.view("Calendar")
    edited = on_the_phone.exception("2026-07-13T08:00:00.000Z")  # 09:00 BST is 08:00Z
    assert edited is not None and edited["StartTime"] == "20260713T140000Z"
    assert on_the_phone.deleted_occurrences() == ["2026-07-20T08:00:00.000Z"]
