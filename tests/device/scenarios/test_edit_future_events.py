"""Edit "this and all future events" (a series split), both directions.

Catalogue: Calendar, "Edit 'all future events' (series split)" -> "old series ends, new series
starts". Calendar apps do not edit the future of a series in place: the old series is cut off the
day before and a new series starts on the split day with the new details.

* iPhone: a Change of the original (same pattern, now with an ``Until``) and an Add of the new
  series;
* Mac: an UpdateItem of the original's ``calendar:Recurrence`` (now ending on a date) and a
  CreateItem of the new series.

Either way the other device sees two series that do not overlap. A split made on the Mac also
keeps the occurrences already edited BEFORE the cut and sheds the edits after it (the EWS write
tells a cut from a rewrite); so does the iPhone's Change of the old series (the EAS Change path
tells a cut from a rewrite the same way -- ``test_future_events_keep_edits.py``).
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    World,
    mac_availability,
    mac_occurrence,
    mac_update_ok,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    recurrence_of,
    recurring_event,
    response_code,
    set_field,
)
from scenarios.test_time_zones import LONDON_MEETING_TIME_ZONE

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
SPLIT_START, SPLIT_END = "20260727T100000Z", "20260727T103000Z"  # the 4th Monday, an hour later
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
SECOND_DOTTED = "2026-07-13T09:00:00.000Z"


async def test_c09_split_on_the_iphone_is_two_series_on_the_mac(world: World) -> None:
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event("Standup", START, END, uid="c09-a", recurrence=WEEKLY_MONDAYS),
    )
    # "This and future events" from 27 July: the old series stops on the 26th, a new one starts.
    await world.iphone.change(
        "Calendar",
        server_id,
        recurring_event(
            "Standup",
            START,
            END,
            uid="c09-a",
            recurrence={**WEEKLY_MONDAYS, "Until": "20260726T235959Z"},
        ),
    )
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup (new time)", SPLIT_START, SPLIT_END, uid="c09-b", recurrence=WEEKLY_MONDAYS
        ),
    )

    old = await world.mac.item("calendar", "Standup")
    new = await world.mac.item("calendar", "Standup (new time)")
    (last,) = occurrence_infos(old, "LastOccurrence")
    assert last["OriginalStart"] == "2026-07-20T09:00:00Z"  # the Monday before the split
    (first,) = occurrence_infos(new, "FirstOccurrence")
    assert first["OriginalStart"] == "2026-07-27T10:00:00Z"
    assert occurrence_infos(new, "LastOccurrence") == []  # the new series goes on
    # The old series has no occurrence on or after the split day.
    assert response_code(await mac_occurrence(world.mac, old, 4)) == (
        "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"
    )
    assert occurrence_item(await mac_occurrence(world.mac, old, 3)).fields["Start"][:10] == (
        "2026-07-20"
    )


async def test_c09_split_on_the_mac_is_two_series_on_the_iphone(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Planning</t:Subject><t:Start>2026-07-06T09:00:00Z</t:Start>"
        "<t:End>2026-07-06T09:30:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
        "<t:StartDate>2026-07-06Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
        f"{LONDON_MEETING_TIME_ZONE}",
    )
    (original,) = (await world.iphone.sync("Calendar")).added
    old = await world.mac.item("calendar", "Planning")

    # macOS cuts the original off on the 26th (an EndDate) and creates the new series.
    await mac_update_ok(
        world.mac,
        old,
        set_field(
            "calendar:Recurrence",
            "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
            "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:EndDateRecurrence>"
            "<t:StartDate>2026-07-06Z</t:StartDate><t:EndDate>2026-07-26Z</t:EndDate>"
            "</t:EndDateRecurrence></t:Recurrence>",
            element="CalendarItem",
        ),
    )
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Planning (new time)</t:Subject><t:Start>2026-07-27T10:00:00Z</t:Start>"
        "<t:End>2026-07-27T10:30:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
        "<t:StartDate>2026-07-27Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
        f"{LONDON_MEETING_TIME_ZONE}",
    )

    result = await world.iphone.sync("Calendar")
    (changed,) = result.changed
    (added,) = result.added
    assert changed.server_id == original.server_id
    served = recurrence_of(changed)
    assert served is not None and served["Until"] >= "20260726T090000Z"
    assert served["Until"] < "20260727T000000Z"  # before the new series' first day
    assert added.subject == "Planning (new time)"
    assert recurrence_of(added) is not None and "Until" not in (recurrence_of(added) or {})
    refreshed = await world.mac.item("calendar", "Planning")
    (last,) = occurrence_infos(refreshed, "LastOccurrence")
    assert last["OriginalStart"] == "2026-07-20T09:00:00Z"
    assert refreshed.node.find(f"{{{NS_T}}}Recurrence/{{{NS_T}}}EndDateRecurrence") is not None


async def test_c09_edits_before_the_cut_survive_and_edits_after_it_go(world: World) -> None:
    """A split made on the Mac: the occurrence edited BEFORE the cut keeps its edit, one moved by
    an edit AFTER it is no longer part of the old series -- neither device is shown it (a phantom
    event at its new time would be wrong), and it no longer blocks time."""
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event("Review", START, END, uid="c09-c", recurrence=WEEKLY_MONDAYS),
    )
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Review (one-off)")
    )
    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            "2026-07-27T09:00:00.000Z", StartTime="20260728T150000Z", EndTime="20260728T153000Z"
        ),
    )
    series = await world.mac.item("calendar", "Review")

    await mac_update_ok(
        world.mac,
        series,
        set_field(
            "calendar:Recurrence",
            "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
            "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:EndDateRecurrence>"
            "<t:StartDate>2026-07-06Z</t:StartDate><t:EndDate>2026-07-26Z</t:EndDate>"
            "</t:EndDateRecurrence></t:Recurrence>",
            element="CalendarItem",
        ),
    )

    cut = await world.mac.item("calendar", "Review")
    assert [i["OriginalStart"] for i in occurrence_infos(cut, "ModifiedOccurrences")] == [
        "2026-07-13T09:00:00Z"
    ]
    rows, _digits = await mac_availability(
        world.mac, "user-a@example.org", "2026-07-27T00:00:00Z", "2026-08-03T00:00:00Z"
    )
    assert rows == []  # nothing left on or after the cut, the moved occurrence included
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.exception(SECOND_DOTTED) is not None
    assert changed.exception("2026-07-27T09:00:00.000Z") is None
