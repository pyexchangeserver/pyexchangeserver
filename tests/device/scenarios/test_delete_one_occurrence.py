"""Delete ONE occurrence of a repeating event, both directions, and it stays deleted.

Catalogue: Calendar, "Delete ONE occurrence, both directions" -> "occurrence gone on both, stays
gone". A removed occurrence is a ``Deleted`` exception on the series:

* iPhone -> Mac: the phone's Delete with ``airsyncbase:InstanceId`` shows on the Mac as a
  ``DeletedOccurrences`` entry; addressing that occurrence now fails with
  ``ErrorCalendarOccurrenceIsDeletedFromRecurrence`` while the others still read;
* Mac -> iPhone: the Mac's DeleteItem on an ``OccurrenceItemId`` reaches the phone as a
  ``Deleted`` Exception on the series;
* a later edit of the series itself (a retitle from either device) leaves it deleted.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    World,
    mac_availability,
    mac_delete_occurrence,
    mac_occurrence,
    mac_update_ok,
    meeting,
    occurrence_edit,
    occurrence_item,
    recurring_event,
    response_code,
    set_field,
)

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
SECOND_DOTTED = "2026-07-13T09:00:00.000Z"
THIRD_DOTTED = "2026-07-20T09:00:00.000Z"


def _series(subject: str = "Standup") -> Element:
    return recurring_event(subject, START, END, uid="c08-weekly", recurrence=WEEKLY_MONDAYS)


async def test_c08_occurrence_deleted_on_the_iphone_is_gone_from_the_mac(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _series())

    await world.iphone.delete("Calendar", server_id, instance_id=SECOND_DOTTED)

    series = await world.mac.item("calendar", "Standup")
    assert series.deleted_occurrences() == ["2026-07-13T09:00:00Z"]
    gone = await mac_occurrence(world.mac, series, 2)
    assert response_code(gone) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    for index, day in ((1, "2026-07-06"), (3, "2026-07-20")):  # the others are still there
        assert (
            occurrence_item(await mac_occurrence(world.mac, series, index)).fields["Start"][:10]
            == day
        )
    # ... and it no longer blocks time on the Mac's availability panel.
    rows, _digits = await mac_availability(
        world.mac, "user-a@example.org", "2026-07-12T00:00:00Z", "2026-07-15T00:00:00Z"
    )
    assert rows == []


async def test_c08_occurrence_deleted_on_the_mac_is_gone_from_the_iphone(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _series())
    series = await world.mac.item("calendar", "Standup")

    message = await mac_delete_occurrence(world.mac, series, 3)

    assert response_code(message) == "NoError"
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.server_id == server_id
    assert changed.deleted_occurrences() == [THIRD_DOTTED]
    assert changed.data is not None and changed.data.find("Recurrence") is not None  # series stays
    assert changed.subject == "Standup"
    # The series is still on the Mac, and so are the occurrences around the gap.
    still = await world.mac.item("calendar", "Standup")
    assert still.deleted_occurrences() == ["2026-07-20T09:00:00Z"]
    assert occurrence_item(await mac_occurrence(world.mac, still, 4)).fields["Start"][:10] == (
        "2026-07-27"
    )


async def test_c08_a_deleted_occurrence_stays_deleted_when_either_device_retitles_the_series(
    world: World,
) -> None:
    server_id = await world.iphone.add("Calendar", _series())
    await world.iphone.delete("Calendar", server_id, instance_id=SECOND_DOTTED)

    # The phone resends the whole item under a new title (this is what an iOS edit looks like).
    await world.iphone.change("Calendar", server_id, _series("Standup v2"))
    series = await world.mac.item("calendar", "Standup v2")
    assert series.deleted_occurrences() == ["2026-07-13T09:00:00Z"]

    # The Mac retitles it too.
    await mac_update_ok(
        world.mac,
        series,
        set_field("item:Subject", "<t:Subject>Standup v3</t:Subject>", element="CalendarItem"),
    )
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.subject == "Standup v3"
    assert changed.deleted_occurrences() == [SECOND_DOTTED]
    assert (await world.mac.item("calendar", "Standup v3")).deleted_occurrences() == [
        "2026-07-13T09:00:00Z"
    ]


async def test_c08_deleting_an_edited_occurrence_replaces_the_edit_with_the_deletion(
    world: World,
) -> None:
    server_id = await world.iphone.add("Calendar", _series())
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(THIRD_DOTTED, Subject="Edited then deleted")
    )
    series = await world.mac.item("calendar", "Standup")

    await mac_delete_occurrence(world.mac, series, 3)

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.deleted_occurrences() == [THIRD_DOTTED]
    exception = changed.exception(THIRD_DOTTED)
    assert exception is not None and "Subject" not in exception
    after = await world.mac.item("calendar", "Standup")
    assert (
        after.node.find(
            "{http://schemas.microsoft.com/exchange/services/2006/types}ModifiedOccurrences"
        )
        is None
    )


async def test_c08_deleting_one_occurrence_of_my_meeting_cancels_just_that_occurrence(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        meeting("Planning", START, END, attendees=["sam@gmail.example"], weekly=True),
    )
    series = await world.mac.item("calendar", "Planning")
    sent = len(world.relayed())

    message = await mac_delete_occurrence(world.mac, series, 3, cancellations="SendOnlyToAll")

    assert response_code(message) == "NoError"
    cancel = world.relayed()[sent:][-1]
    assert (cancel.method, cancel.to) == ("CANCEL", ["sam@gmail.example"])
    assert cancel.line("RECURRENCE-ID:") == "RECURRENCE-ID:20260720T090000Z"
    assert "RRULE" not in cancel.ical
    # Without the send attribute the occurrence goes quietly.
    await mac_delete_occurrence(world.mac, series, 4)
    assert len(world.relayed()) == sent + 1
