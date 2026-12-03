"""The organizing iPhone's very next Sync shows what its own Change did.

A phone's Change is recorded as part of its sync state, so the server used to send nothing back for
it -- even when the server had gone on to change the item beyond what the phone sent. After an
organizer reschedule the phone went on showing the old answers (AttendeeStatus 2/3/4) until
something else touched the meeting, and an event that gained invitees did not show the meeting
identity (UID, organizer, MeetingStatus 1) it had just taken on. Now such a Change is echoed to
the device that made it on its NEXT Sync (``eas/echo.py``), without a resync; a Change the server
did nothing more to is still not sent back.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import SECOND_ADDRESS, World, eas_attendees, meeting

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"
NEXT_START, NEXT_END = "20260728T090000Z", "20260728T100000Z"
UNKNOWN, ACCEPT, DECLINE, NOT_RESPONDED = "0", "3", "4", "5"


def _planning(
    *attendees: str, start: str = START, end: str = END, location: str = "Room"
) -> Element:
    return meeting("Planning", start, end, attendees=attendees or (GMAIL, PAT), location=location)


def _uid(world: World) -> str:
    return world.relayed()[0].line("UID:").split(":", 1)[1]


def _answered(world: World, uid: str) -> None:
    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED")
    world.deliver_reply(uid=uid, attendee=PAT, partstat="DECLINED")


async def _phone_statuses(world: World) -> dict[str, str | None]:
    (event,) = world.iphone.view("Calendar")
    return event.attendee_statuses()


async def test_c15_the_next_sync_after_a_reschedule_shows_everyone_unanswered(
    world: World,
) -> None:
    server_id = await world.iphone.add("Calendar", _planning())
    _answered(world, _uid(world))
    await world.iphone.sync("Calendar")
    assert await _phone_statuses(world) == {GMAIL: ACCEPT, PAT: DECLINE}

    await world.iphone.change("Calendar", server_id, _planning(start=NEXT_START, end=NEXT_END))

    # No resync: the phone's own next Sync tells it the answers went back to "not responded".
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.server_id == server_id
    assert eas_attendees(changed) == {GMAIL: ("1", NOT_RESPONDED), PAT: ("1", NOT_RESPONDED)}
    assert await _phone_statuses(world) == {GMAIL: NOT_RESPONDED, PAT: NOT_RESPONDED}
    assert changed.get("StartTime") == NEXT_START

    # ... and it is told once: the Sync after that has nothing to say.
    quiet = await world.iphone.sync("Calendar")
    assert quiet.changed == [] and quiet.added == []


async def test_c15_a_change_that_keeps_the_answers_is_not_sent_back(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())
    _answered(world, _uid(world))
    await world.iphone.sync("Calendar")

    await world.iphone.change("Calendar", server_id, _planning(location="Cafe"))

    quiet = await world.iphone.sync("Calendar")  # the server added nothing the phone lacks
    assert quiet.changed == [] and quiet.added == []
    assert await _phone_statuses(world) == {GMAIL: ACCEPT, PAT: DECLINE}


async def test_c15_a_late_invitee_reads_unknown_and_needs_no_echo(world: World) -> None:
    """The invitee added later has no answer: "response unknown" (0), which is what a phone that
    sent no status for them already shows, so the server has nothing more to tell it -- but a
    fresh download carries the 0 next to the answers the others gave."""
    server_id = await world.iphone.add("Calendar", _planning())
    _answered(world, _uid(world))
    await world.iphone.sync("Calendar")
    newcomer = "nina@gmail.example"

    await world.iphone.change("Calendar", server_id, _planning(GMAIL, PAT, newcomer))

    quiet = await world.iphone.sync("Calendar")
    assert quiet.changed == [] and quiet.added == []
    (fresh,) = (await world.iphone.resync("Calendar")).added
    assert eas_attendees(fresh) == {
        GMAIL: ("1", ACCEPT),
        PAT: ("1", DECLINE),
        newcomer: ("1", UNKNOWN),
    }


async def test_c15_the_event_that_became_a_meeting_shows_its_identity_next_sync(
    world: World,
) -> None:
    server_id = await world.iphone.add("Calendar", meeting("Lunch", START, END))
    (plain,) = (await world.iphone.resync("Calendar")).added
    assert plain.get("MeetingStatus") == "0"

    await world.iphone.change(
        "Calendar", server_id, meeting("Lunch", START, END, attendees=[GMAIL])
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.get("MeetingStatus") == "1"
    assert changed.get("OrganizerEmail") == world.address
    assert changed.get("ResponseType") == "1"  # [MS-ASCAL] 2.2.2.40: the organizer
    assert changed.get("UID") == _uid(world)  # the very UID the invitation carries


async def test_c15_a_change_the_server_did_nothing_to_is_not_echoed(world: World) -> None:
    server_id = await world.iphone.add("Calendar", meeting("Lunch", START, END))
    await world.iphone.resync("Calendar")

    await world.iphone.change("Calendar", server_id, meeting("Lunch (moved)", START, END))

    quiet = await world.iphone.sync("Calendar")
    assert quiet.changed == [] and quiet.added == []


async def test_c15_the_mac_sees_the_same_answers_after_the_reschedule(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(SECOND_ADDRESS, GMAIL))
    world_ab.deliver_reply(uid=_uid(world_ab), attendee=GMAIL, partstat="ACCEPTED")
    await world_ab.iphone.change(
        "Calendar", server_id, _planning(SECOND_ADDRESS, GMAIL, start=NEXT_START, end=NEXT_END)
    )

    (changed,) = (await world_ab.iphone.sync("Calendar")).changed
    assert set(eas_attendees(changed).values()) == {("1", NOT_RESPONDED)}
    found = await world_ab.mac.item("calendar", "Planning")
    assert found.fields["Start"].startswith("2026-07-28T09:00")
