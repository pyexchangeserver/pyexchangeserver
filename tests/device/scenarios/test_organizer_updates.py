"""The iPhone reschedules, adds and removes attendees, and cancels a meeting.

Catalogue: Calendar, "Organizer: reschedule / add + remove attendees / cancel" -> "updates +
cancels sent (iPhone path too)". Once only the Mac (EWS) did this: an EAS Sync Change
or Delete of an organizer meeting mailed nobody, so user-b's calendar and Gmail kept the old
meeting. Here the phone edits and the other side is asserted: the local attendee's Mac, and what
was queued for Gmail.
"""

from __future__ import annotations

from collections.abc import Sequence

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"


def _planning(
    *,
    attendees: Sequence[str] = (SECOND_ADDRESS, GMAIL),
    reminder: str | None = None,
    busy: str = "2",
) -> Element:
    """The standard meeting the phone sends, on every Add and Change of it."""
    return meeting(
        "Planning",
        START,
        END,
        attendees=attendees,
        location="Boardroom",
        notes="Agenda",
        reminder=reminder,
        busy=busy,
    )


async def test_c14_reschedule_updates_the_local_calendar_and_gmail(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning())
    other = world_ab.others[SECOND_ADDRESS]
    assert (await other.item("calendar", "Planning")).fields["Start"].startswith("2026-07-27T09:00")

    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "Planning",
            "20260728T130000Z",
            "20260728T140000Z",
            attendees=[SECOND_ADDRESS, GMAIL],
            location="Boardroom",
            notes="Agenda",
        ),
    )

    moved = await other.item("calendar", "Planning")  # user-b's Mac follows the reschedule
    assert moved.fields["Start"].startswith("2026-07-28T13:00")
    assert [(m.method, m.sequence) for m in world_ab.received(SECOND_ADDRESS)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    update = world_ab.relayed()[1]
    assert (update.method, update.to, update.sequence) == ("REQUEST", [GMAIL], 1)
    assert "DTSTART:20260728T130000Z" in update.ical
    assert "LOCATION:Boardroom" in update.ical and "DESCRIPTION:Agenda" in update.ical
    assert update.headers["Date"] and update.headers["Message-ID"]


async def test_c14_an_alarm_change_does_not_wake_anyone(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(reminder="15"))
    await world_ab.iphone.change("Calendar", server_id, _planning(reminder="60", busy="0"))
    assert len(world_ab.relayed()) == 1 and len(world_ab.inbox(SECOND_ADDRESS)) == 1


async def test_c14_adding_and_removing_attendees(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning())

    # Gmail is replaced by Pat: Pat is invited, Gmail is told it is off.
    await world_ab.iphone.change("Calendar", server_id, _planning(attendees=[SECOND_ADDRESS, PAT]))
    sent = world_ab.relayed()[1:]
    assert [(m.method, m.to) for m in sent] == [("REQUEST", [PAT]), ("CANCEL", [GMAIL])]
    assert sent[1].attendees() == [GMAIL] and "STATUS:CANCELLED" in sent[1].ical
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "REQUEST"  # user-b: the new list

    # user-b is dropped: their calendar copy is cancelled (and retitled), not silently stale.
    await world_ab.iphone.change("Calendar", server_id, _planning(attendees=[PAT]))
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "CANCEL"
    cancelled = await world_ab.others[SECOND_ADDRESS].item("calendar", "Canceled: Planning")
    assert cancelled.fields["IsCancelled"] == "true"


async def test_c14_deleting_the_meeting_cancels_everyone(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning())
    await world_ab.iphone.delete("Calendar", server_id)

    cancel = world_ab.relayed()[-1]
    assert (cancel.method, cancel.to, cancel.sequence) == ("CANCEL", [GMAIL], 1)
    assert "STATUS:CANCELLED" in cancel.ical and "LOCATION:Boardroom" in cancel.ical
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "CANCEL"
    pyx_b = await world_ab.others[SECOND_ADDRESS].item("calendar", "Canceled: Planning")
    assert pyx_b.fields["IsCancelled"] == "true"
    assert await world_ab.mac.items("calendar") == []  # and it is gone from the organizer's


async def test_c14_one_occurrence_of_a_series(world_ab: World) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Weekly",
            "20260713T090000Z",
            "20260713T093000Z",
            attendees=[GMAIL],
            weekly=True,
            location="Room 1",
        ),
    )
    await world_ab.iphone.delete("Calendar", server_id, instance_id="2026-07-27T09:00:00.000Z")
    cancel = world_ab.relayed()[-1]
    assert cancel.method == "CANCEL"
    assert cancel.line("RECURRENCE-ID:") == "RECURRENCE-ID:20260727T090000Z"
    assert "RRULE" not in cancel.ical
    assert len(await world_ab.mac.items("calendar")) == 1  # the series itself is still there
