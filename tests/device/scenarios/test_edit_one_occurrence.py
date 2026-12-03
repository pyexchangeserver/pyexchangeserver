"""Edit ONE occurrence of a repeating event ("this event only"), both directions.

Catalogue: Calendar, "Edit ONE occurrence ('this event only'), both directions" -> "exception
visible on both". The series is one item; an edited occurrence is an *exception* on it:

* iPhone -> Mac: the phone's Change with ``airsyncbase:InstanceId`` shows up on the Mac as a
  ``ModifiedOccurrences`` entry on the master, and the occurrence (``OccurrenceItemId`` +
  ``InstanceIndex``) reads back as an ``Exception`` with the phone's title and times;
* Mac -> iPhone: the Mac's UpdateItem on an ``OccurrenceItemId`` reaches the phone as an
  ``Exception`` in the series' Exceptions stream, keyed by the occurrence's original start;
* either way the series itself and every other occurrence are untouched.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    mac_edit_occurrence,
    mac_occurrence,
    meeting,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    recurring_event,
    response_code,
    set_field,
)

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
THIRD_DOTTED = "2026-07-20T09:00:00.000Z"  # the third Monday: InstanceIndex 3
FOURTH_DOTTED = "2026-07-27T09:00:00.000Z"


async def _series(world: World) -> str:
    return await world.iphone.add(
        "Calendar",
        recurring_event("Standup", START, END, uid="c07-weekly", recurrence=WEEKLY_MONDAYS),
    )


async def test_c07_occurrence_edited_on_the_iphone_is_an_exception_on_the_mac(
    world: World,
) -> None:
    server_id = await _series(world)

    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            THIRD_DOTTED,
            Subject="Standup (moved)",
            StartTime="20260721T150000Z",
            EndTime="20260721T153000Z",
        ),
    )

    series = await world.mac.item("calendar", "Standup")  # the series still has its title
    assert series.fields["Start"] == "2026-07-06T09:00:00Z"
    (edited,) = occurrence_infos(series, "ModifiedOccurrences")
    assert (edited["OriginalStart"], edited["Start"], edited["End"]) == (
        "2026-07-20T09:00:00Z",
        "2026-07-21T15:00:00Z",
        "2026-07-21T15:30:00Z",
    )
    third = occurrence_item(await mac_occurrence(world.mac, series, 3))
    assert third.fields["CalendarItemType"] == "Exception"
    assert third.subject == "Standup (moved)"
    assert third.fields["Start"] == "2026-07-21T15:00:00Z"
    assert third.fields["OriginalStart"] == "2026-07-20T09:00:00Z"
    # The neighbours are the series' own occurrences.
    for index, day in ((2, "2026-07-13"), (4, "2026-07-27")):
        neighbour = occurrence_item(await mac_occurrence(world.mac, series, index))
        assert neighbour.fields["CalendarItemType"] == "Occurrence"
        assert neighbour.subject == "Standup"
        assert neighbour.fields["Start"][:10] == day


async def test_c07_occurrence_edited_on_the_mac_is_an_exception_on_the_iphone(
    world: World,
) -> None:
    server_id = await _series(world)
    series = await world.mac.item("calendar", "Standup")

    message = await mac_edit_occurrence(
        world.mac,
        series,
        4,
        set_field("item:Subject", "<t:Subject>Standup, Annex</t:Subject>", element="CalendarItem"),
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
        set_field(
            "calendar:Start", "<t:Start>2026-07-28T10:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-07-28T10:30:00Z</t:End>", element="CalendarItem"),
    )
    assert response_code(message) == "NoError"

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.server_id == server_id
    assert changed.subject == "Standup"  # the series
    exception = changed.exception(FOURTH_DOTTED)
    assert exception is not None
    assert exception["Subject"] == "Standup, Annex"
    assert exception["DisplayName"] == "Annex"  # the structured Location the phone shows
    assert (exception["StartTime"], exception["EndTime"]) == (
        "20260728T100000Z",
        "20260728T103000Z",
    )
    assert exception.get("Deleted") is None
    # The Mac reads the same edit back from its own item.
    refreshed = await world.mac.item("calendar", "Standup")
    (listed,) = occurrence_infos(refreshed, "ModifiedOccurrences")
    assert listed["OriginalStart"] == "2026-07-27T09:00:00Z"
    assert listed["Start"] == "2026-07-28T10:00:00Z"


async def test_c07_edits_from_both_devices_add_up_on_the_series(world: World) -> None:
    server_id = await _series(world)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(THIRD_DOTTED, Subject="Phone edit")
    )
    series = await world.mac.item("calendar", "Standup")

    await mac_edit_occurrence(
        world.mac,
        series,
        4,
        set_field("item:Subject", "<t:Subject>Mac edit</t:Subject>", element="CalendarItem"),
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.exception(THIRD_DOTTED) is not None
    mac_edit = changed.exception(FOURTH_DOTTED)
    assert mac_edit is not None and mac_edit["Subject"] == "Mac edit"
    on_the_mac = await world.mac.item("calendar", "Standup")
    assert sorted(
        i["OriginalStart"] for i in occurrence_infos(on_the_mac, "ModifiedOccurrences")
    ) == [
        "2026-07-20T09:00:00Z",
        "2026-07-27T09:00:00Z",
    ]


async def test_c07_a_second_edit_of_the_same_occurrence_from_the_other_device_merges(
    world: World,
) -> None:
    server_id = await _series(world)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(THIRD_DOTTED, Subject="First edit")
    )
    series = await world.mac.item("calendar", "Standup")

    await mac_edit_occurrence(
        world.mac,
        series,
        3,
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
    )

    third = occurrence_item(await mac_occurrence(world.mac, series, 3))
    assert third.subject == "First edit"  # the phone's edit survives the Mac's
    assert third.fields["Location"] == "Annex"
    (changed,) = (await world.iphone.sync("Calendar")).changed
    exception = changed.exception(THIRD_DOTTED)
    assert exception is not None
    assert (exception["Subject"], exception["DisplayName"]) == ("First edit", "Annex")


async def test_c07_an_occurrence_that_is_not_there_is_refused(world: World) -> None:
    server_id = await _series(world)
    await world.iphone.delete("Calendar", server_id, instance_id=THIRD_DOTTED)
    series = await world.mac.item("calendar", "Standup")

    message = await mac_edit_occurrence(
        world.mac,
        series,
        3,
        set_field("item:Subject", "<t:Subject>Too late</t:Subject>", element="CalendarItem"),
    )

    assert response_code(message) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    beyond = await mac_occurrence(world.mac, series, 0)
    assert response_code(beyond) == "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"


async def test_c07_editing_one_occurrence_of_my_meeting_invites_just_that_occurrence(
    world: World,
) -> None:
    """The organizer edits one occurrence on the Mac under a send: the attendees get a REQUEST for
    it alone (RECURRENCE-ID), not for the series."""
    await world.iphone.add(
        "Calendar",
        meeting(
            "Planning",
            START,
            END,
            attendees=["sam@gmail.example"],
            location="Room 1",
            weekly=True,
        ),
    )
    series = await world.mac.item("calendar", "Planning")
    sent = len(world.relayed())

    message = await mac_edit_occurrence(
        world.mac,
        series,
        3,
        set_field(
            "calendar:Start", "<t:Start>2026-07-20T11:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-07-20T11:30:00Z</t:End>", element="CalendarItem"),
        send="SendOnlyToAll",
    )

    assert response_code(message) == "NoError"
    request = world.relayed()[sent:][-1]
    assert (request.method, request.to) == ("REQUEST", ["sam@gmail.example"])
    assert request.line("RECURRENCE-ID:") == "RECURRENCE-ID:20260720T090000Z"
    assert request.line("DTSTART:") == "DTSTART:20260720T110000Z"
    assert "RRULE" not in request.ical  # one occurrence, not the series
