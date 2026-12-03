"""Respond to ONE occurrence of a recurring invite.

Catalogue: Calendar, "Attendee: respond to one occurrence of a recurring invite" -> "exception
only". The phone sends MeetingResponse with the occurrence's InstanceId. That used to be
ignored: the whole series was accepted or declined. Now the answer lands on that occurrence's
exception (an accept as ResponseType/BusyStatus, a decline as a removed occurrence), the series
keeps its own answer, and the organizer's REPLY carries the RECURRENCE-ID.
"""

from __future__ import annotations

from scenarios.devices import EasItem, World

UID = "c18-weekly"
FIRST = "20260713T090000Z"  # a Monday
THIRD_DOTTED = "2026-07-27T09:00:00.000Z"
THIRD = "20260727T090000Z"
FOURTH_DOTTED = "2026-08-03T09:00:00.000Z"
ACCEPTED, DECLINED = "3", "4"
NOT_RESPONDED, TENTATIVE, BUSY = "5", "1", "2"


async def _weekly_on_the_phone(world: World) -> tuple[str, EasItem]:
    """A weekly invitation from an outside organizer: (the request's id, the calendar series)."""
    world.deliver_request(
        uid=UID,
        summary="Weekly sync",
        start=FIRST,
        end="20260713T093000Z",
        rrule="FREQ=WEEKLY;BYDAY=MO",
        location="Room 1",
    )
    (request,) = await world.iphone.sync("Inbox")
    (series,) = await world.iphone.sync("Calendar")
    return request.server_id, series


async def test_c18_accepting_one_occurrence_answers_only_that_occurrence(world: World) -> None:
    _request, series = await _weekly_on_the_phone(world)

    answer = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id=THIRD_DOTTED
    )

    assert answer["Status"] == "1"
    assert answer["CalendarId"] == series.server_id
    assert answer["InstanceId"] == THIRD_DOTTED  # 16.x echoes which occurrence it answered
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert (changed.get("ResponseType"), changed.get("BusyStatus")) == (NOT_RESPONDED, TENTATIVE)
    occurrence = changed.exception(THIRD_DOTTED)
    assert occurrence is not None
    assert (occurrence["ResponseType"], occurrence["BusyStatus"]) == (ACCEPTED, BUSY)

    reply = world.relayed()[-1]  # to the external organizer
    assert (reply.method, reply.to) == ("REPLY", ["carol@remote.example"])
    assert reply.line("RECURRENCE-ID:") == f"RECURRENCE-ID:{THIRD}"
    assert reply.line("DTSTART:") == f"DTSTART:{THIRD}"
    assert reply.line("DTEND:") == "DTEND:20260727T093000Z"  # the series' length
    assert "PARTSTAT=ACCEPTED" in reply.line("ATTENDEE")
    assert "RRULE" not in reply.ical  # one occurrence, not the series


async def test_c18_declining_one_occurrence_removes_just_that_occurrence(world: World) -> None:
    _request, series = await _weekly_on_the_phone(world)

    answer = await world.iphone.respond(
        series.server_id, 3, folder="Calendar", instance_id=FOURTH_DOTTED
    )

    assert answer["Status"] == "1" and "CalendarId" not in answer  # declined: no calendar id
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.deleted_occurrences() == [FOURTH_DOTTED]
    assert changed.data is not None and changed.data.find("Recurrence") is not None  # series stays
    reply = world.relayed()[-1]
    assert reply.line("RECURRENCE-ID:") == "RECURRENCE-ID:20260803T090000Z"
    assert "PARTSTAT=DECLINED" in reply.line("ATTENDEE")
    on_the_mac = await world.mac.item("calendar", "Weekly sync")
    assert on_the_mac.deleted_occurrences() == ["2026-08-03T09:00:00Z"]


async def test_c18_an_occurrence_answer_does_not_touch_the_series_answer(world: World) -> None:
    request, series = await _weekly_on_the_phone(world)
    await world.iphone.respond(series.server_id, 1, folder="Calendar", instance_id=THIRD_DOTTED)

    await world.iphone.respond(request, 2)  # now tentatively accept the SERIES from the Inbox

    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    assert event.get("ResponseType") == "2"  # the series: Tentative
    occurrence = event.exception(THIRD_DOTTED)
    assert occurrence is not None and occurrence["ResponseType"] == ACCEPTED  # still its own


async def test_c18_bad_instance_ids_are_refused_with_their_own_status(world: World) -> None:
    request, series = await _weekly_on_the_phone(world)

    malformed = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id="2026-07-27 09:00"
    )
    assert malformed["Status"] == "104"  # not a dateTime in the protocol's form

    empty = await world.iphone.respond(series.server_id, 1, folder="Calendar", instance_id="")
    assert empty["Status"] == "2"  # null

    email = await world.iphone.respond(request, 1, instance_id=THIRD_DOTTED)
    assert email["Status"] == "2"  # the email request is the series, not an occurrence

    await world.iphone.respond(series.server_id, 3, folder="Calendar", instance_id=THIRD_DOTTED)
    gone = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id=THIRD_DOTTED
    )
    assert gone["Status"] == "2"  # a deleted occurrence is a nonexistent instance
    assert len([m for m in world.relayed() if m.method == "REPLY"]) == 1  # only the real decline


async def test_c18_a_meeting_that_does_not_repeat_has_no_occurrences(world: World) -> None:
    world.deliver_request(uid="c18-single", summary="One-off")
    await world.iphone.sync("Inbox")
    (single,) = await world.iphone.sync("Calendar")

    answer = await world.iphone.respond(
        single.server_id, 1, folder="Calendar", instance_id=THIRD_DOTTED
    )

    assert answer["Status"] == "146"  # NoRecurrenceInCalendar
    assert [m for m in world.relayed() if m.method == "REPLY"] == []


async def test_c18_an_instance_id_on_the_email_request_is_status_2_however_it_is_written(
    world: World,
) -> None:
    """MS-ASCMD S09_TC06 / TC08 (R4185, R4186): the request mail names no instance, so whatever
    InstanceId rides with it -- a well-formed one, or the garbage those cases send -- is Status 2.
    104 is the format complaint for the Calendar copy an occurrence is answered on (above)."""
    request, series = await _weekly_on_the_phone(world)

    for garbage in ("InvalidValue", "System.Random", "2026-07-27 09:00"):
        assert (await world.iphone.respond(request, 1, instance_id=garbage))["Status"] == "2"

    malformed = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id="InvalidValue"
    )
    assert malformed["Status"] == "104"
    assert [m for m in world.relayed() if m.method == "REPLY"] == []  # nothing was answered
