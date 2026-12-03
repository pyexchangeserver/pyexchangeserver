"""The organizer updates, cancels, or cancels ONE occurrence of a meeting I was invited to.

Catalogue: Calendar, "Attendee: organizer update / cancel / single-occurrence cancel" -> "event
updated / only that occurrence removed". The occurrence CANCEL used to be filed as mail and, worse,
cancelled the WHOLE series on the attendee's calendar. Now exactly that occurrence
is recorded as deleted on the series: the phone's Exceptions stream lists it as Deleted and the
Mac's CalendarItem lists it under DeletedOccurrences, while every other occurrence stays.
"""

from __future__ import annotations

from scenarios.devices import SECOND_ADDRESS, World, meeting

UID = "c17-weekly"
FIRST = "20260713T090000Z"  # a Monday
THIRD = "20260727T090000Z"
GMAIL = "sam@gmail.example"


def _weekly(world: World, *, location: str = "", sequence: int = 0) -> None:
    world.deliver_request(
        uid=UID,
        summary="Weekly sync",
        start=FIRST,
        end="20260713T093000Z",
        rrule="FREQ=WEEKLY;BYDAY=MO",
        location=location,
        sequence=sequence,
    )


async def test_c17_an_update_reaches_the_phone_and_the_mac(world: World) -> None:
    _weekly(world, location="Room 1")
    await world.iphone.sync("Calendar")

    _weekly(world, location="Room 2", sequence=1)

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.get("DisplayName") == "Room 2"
    assert changed.get("MeetingStatus") == "3"
    assert (await world.mac.item("calendar", "Weekly sync")).fields["Location"] == "Room 2"


async def test_c17_cancelling_one_occurrence_removes_only_that_occurrence(world: World) -> None:
    _weekly(world)
    await world.iphone.sync("Calendar")

    world.deliver_cancel(
        uid=UID,
        summary="Weekly sync",
        start=THIRD,
        end="20260727T093000Z",
        recurrence_id=THIRD,
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.deleted_occurrences() == ["2026-07-27T09:00:00.000Z"]
    assert changed.get("MeetingStatus") == "3"  # the series is alive, not cancelled
    assert changed.data is not None and changed.data.find("Recurrence") is not None

    on_the_mac = await world.mac.item("calendar", "Weekly sync")
    assert on_the_mac.deleted_occurrences() == ["2026-07-27T09:00:00Z"]
    assert on_the_mac.fields["IsCancelled"] == "false"
    assert on_the_mac.fields["IsRecurring"] == "true"


async def test_c17_a_second_occurrence_cancel_adds_to_the_first(world: World) -> None:
    _weekly(world)
    await world.iphone.sync("Calendar")
    for instance in (THIRD, "20260810T090000Z"):
        world.deliver_cancel(
            uid=UID, summary="Weekly sync", start=instance, end=instance, recurrence_id=instance
        )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.deleted_occurrences() == ["2026-07-27T09:00:00.000Z", "2026-08-10T09:00:00.000Z"]


async def test_c17_cancelling_the_whole_meeting_cancels_it_everywhere(world: World) -> None:
    _weekly(world)
    await world.iphone.sync("Calendar")

    world.deliver_cancel(
        uid=UID, summary="Weekly sync", start=FIRST, end="20260713T093000Z", sequence=1
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.get("MeetingStatus") == "7"
    on_the_mac = await world.mac.item("calendar", "Canceled: Weekly sync")
    assert on_the_mac.fields["IsCancelled"] == "true"


async def test_c17_an_iphone_organizer_deleting_one_occurrence_reaches_a_local_attendee(
    world_ab: World,
) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Weekly sync",
            FIRST,
            "20260713T093000Z",
            attendees=[SECOND_ADDRESS],
            weekly=True,
            location="Room 1",
        ),
    )
    other = world_ab.others[SECOND_ADDRESS]
    assert (await other.item("calendar", "Weekly sync")).deleted_occurrences() == []

    await world_ab.iphone.delete("Calendar", server_id, instance_id="2026-07-27T09:00:00.000Z")

    pyx_b = await other.item("calendar", "Weekly sync")
    assert pyx_b.deleted_occurrences() == ["2026-07-27T09:00:00Z"]
    assert pyx_b.fields["IsCancelled"] == "false"  # the series itself is still on their calendar
