"""An invitee's availability while scheduling, recurring meetings included.

Catalogue: Calendar, "Invitee availability while scheduling (Mac availability panel; iPhone)" ->
"GetUserAvailability / ResolveRecipients incl. recurring". user-b has a weekly meeting with one
occurrence cancelled and one moved. user-a asks when user-b is free:

* the Mac's availability panel (EWS GetUserAvailability): every occurrence in the window is an
  event -- not just the series' first one -- at its real time, the cancelled one absent and the
  moved one where it now is;
* the iPhone's attendee picker (EAS ResolveRecipients with Availability): the same picture as
  one digit per half hour.
"""

from __future__ import annotations

from scenarios.devices import (
    SECOND_ADDRESS,
    World,
    iphone_resolve,
    mac_availability,
    mac_delete_occurrence,
    mac_edit_occurrence,
    response_code,
    set_field,
)

WEEKLY_MONDAYS_9AM = (
    "<t:Subject>Planning</t:Subject><t:Start>2026-07-06T09:00:00Z</t:Start>"
    "<t:End>2026-07-06T10:00:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>"
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
    "<t:StartDate>2026-07-06Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)
WINDOW = ("2026-07-06T00:00:00Z", "2026-07-30T00:00:00Z")  # Mon 6 Jul .. Wed 29 Jul inclusive


async def _planning_for_b(world: World) -> None:
    """user-b: Mondays 09:00-10:00; 13 July is cancelled, 20 July moves to Tuesday 14:00-15:00."""
    mac_b = world.others[SECOND_ADDRESS]
    await mac_b.create("CalendarItem", WEEKLY_MONDAYS_9AM)
    series = await mac_b.item("calendar", "Planning")
    deleted = await mac_delete_occurrence(mac_b, series, 2)
    assert response_code(deleted) == "NoError"
    await mac_edit_occurrence(
        mac_b,
        series,
        3,
        set_field(
            "calendar:Start", "<t:Start>2026-07-21T14:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-07-21T15:00:00Z</t:End>", element="CalendarItem"),
    )


async def test_c20_the_mac_sees_every_occurrence_the_moved_one_and_not_the_cancelled_one(
    world_ab: World,
) -> None:
    await _planning_for_b(world_ab)

    rows, _digits = await mac_availability(world_ab.mac, SECOND_ADDRESS, *WINDOW)

    assert rows == [
        ("2026-07-06T09:00:00Z", "2026-07-06T10:00:00Z", "Busy"),
        # 13 July: cancelled -- free.
        ("2026-07-21T14:00:00Z", "2026-07-21T15:00:00Z", "Busy"),  # 20 July, moved to Tuesday
        ("2026-07-27T09:00:00Z", "2026-07-27T10:00:00Z", "Busy"),
    ]


async def test_c20_the_merged_view_blocks_the_same_half_hours(world_ab: World) -> None:
    await _planning_for_b(world_ab)

    _rows, digits = await mac_availability(world_ab.mac, SECOND_ADDRESS, *WINDOW, interval=30)

    busy = [index for index, digit in enumerate(digits) if digit == "2"]
    # Half-hour slots from Mon 6 Jul 00:00: 09:00-10:00 is slots 18-19 of its day.
    day = 48
    assert busy == [
        0 * day + 18, 0 * day + 19,  # Mon 6 Jul
        15 * day + 28, 15 * day + 29,  # Tue 21 Jul 14:00-15:00 (the moved occurrence)
        21 * day + 18, 21 * day + 19,  # Mon 27 Jul
    ]  # fmt: skip


async def test_c20_the_iphone_sees_the_same_picture_through_resolve_recipients(
    world_ab: World,
) -> None:
    await _planning_for_b(world_ab)

    (answer,) = await iphone_resolve(
        world_ab.iphone, [SECOND_ADDRESS], start="2026-07-06T00:00:00.000Z",
        end="2026-07-30T00:00:00.000Z",
    )  # fmt: skip

    assert answer["Status"] == "1" and answer["Type"] == "1"
    assert answer["Address"] == SECOND_ADDRESS
    assert answer["AvailabilityStatus"] == "1"
    _rows, mac_digits = await mac_availability(world_ab.mac, SECOND_ADDRESS, *WINDOW)
    assert answer["MergedFreeBusy"] == mac_digits  # both devices see one picture


async def test_c20_the_iphone_resolves_names_and_finds_nobody_for_strangers(
    world_ab: World,
) -> None:
    resolved = await iphone_resolve(world_ab.iphone, ["user-b", "user", "nobody@elsewhere.example"])

    assert (resolved[0]["Status"], resolved[0]["Address"]) == ("1", SECOND_ADDRESS)
    assert resolved[1]["Status"] == "2"  # user-a and user-b both match
    assert resolved[2]["Status"] == "4" and "Address" not in resolved[2]
