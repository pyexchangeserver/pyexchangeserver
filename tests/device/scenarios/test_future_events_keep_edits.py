""" "this and all future events" on the iPhone keeps the edits made before the cut.

The phone cuts the old series off with a Change of the SAME pattern and a new end (``Until``, or a
smaller ``Occurrences``) and adds the new series from the split day. The server used to read any
new end as a rewritten pattern and drop every occurrence edit of the old series, so an occurrence
edited earlier reverted on both devices. Now the occurrences edited before the cut keep their
edits, the ones the new end leaves outside the series go (neither device is shown a phantom event
past the end), and a REAL pattern change -- another day, another interval, a moved start -- still
renames every occurrence and drops them all.

The edits are on the iPhone's occurrences 2 (13 July) and 6 (10 August) of a weekly Monday series;
the cut is after occurrence 4 (27 July), "this and all future events" from occurrence 5.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    World,
    mac_availability,
    mac_occurrence,
    meeting,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    recurring_event,
    response_code,
)

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
SPLIT_START, SPLIT_END = "20260803T100000Z", "20260803T103000Z"  # the 5th Monday, an hour later
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
SECOND_DOTTED = "2026-07-13T09:00:00.000Z"
SIXTH_DOTTED = "2026-08-10T09:00:00.000Z"
CUT_AFTER_THE_FOURTH = {**WEEKLY_MONDAYS, "Until": "20260727T235959Z"}
GMAIL = "sam@gmail.example"


async def _edited_series(world: World) -> str:
    """The old series with occurrence 2 and occurrence 6 edited on the phone."""
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event("Review", START, END, uid="c09-future", recurrence=WEEKLY_MONDAYS),
    )
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Review (second)")
    )
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SIXTH_DOTTED, Subject="Review (sixth)")
    )
    return server_id


async def _split(world: World, server_id: str, old_series: dict[str, str]) -> None:
    """What iOS sends for "this and all future events" from occurrence 5."""
    await world.iphone.change(
        "Calendar",
        server_id,
        recurring_event("Review", START, END, uid="c09-future", recurrence=old_series),
    )
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Review (afternoons)",
            SPLIT_START,
            SPLIT_END,
            uid="c09-future-new",
            recurrence=WEEKLY_MONDAYS,
        ),
    )


async def _both_devices_agree(world: World) -> None:
    # The phone: occurrence 2 keeps its edit, occurrence 6 is gone from the series.
    (old,) = [i for i in (await world.iphone.resync("Calendar")).added if i.subject == "Review"]
    kept = old.exception(SECOND_DOTTED)
    assert kept is not None and kept["Subject"] == "Review (second)"
    assert old.exception(SIXTH_DOTTED) is None

    # The Mac: the same one modified occurrence, and no occurrence past the cut.
    series = await world.mac.item("calendar", "Review")
    assert [i["OriginalStart"] for i in occurrence_infos(series, "ModifiedOccurrences")] == [
        "2026-07-13T09:00:00Z"
    ]
    (last,) = occurrence_infos(series, "LastOccurrence")
    assert last["OriginalStart"] == "2026-07-27T09:00:00Z"
    second = occurrence_item(await mac_occurrence(world.mac, series, 2))
    assert second.fields["CalendarItemType"] == "Exception"
    assert second.subject == "Review (second)"
    assert response_code(await mac_occurrence(world.mac, series, 5)) == (
        "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"
    )
    # The edited-then-cut occurrence 6 blocks no time: only the new series is busy that Monday.
    rows, _digits = await mac_availability(
        world.mac, world.address, "2026-08-10T00:00:00Z", "2026-08-11T00:00:00Z"
    )
    assert [(start, end) for start, end, _busy in rows] == [
        ("2026-08-10T10:00:00Z", "2026-08-10T10:30:00Z")
    ]


async def test_c09_split_on_the_iphone_with_an_until_keeps_occurrence_two(world: World) -> None:
    server_id = await _edited_series(world)

    await _split(world, server_id, CUT_AFTER_THE_FOURTH)

    await _both_devices_agree(world)


async def test_c09_split_on_the_iphone_with_a_count_keeps_occurrence_two(world: World) -> None:
    server_id = await _edited_series(world)

    await _split(world, server_id, {**WEEKLY_MONDAYS, "Occurrences": "4"})

    await _both_devices_agree(world)


async def test_c09_a_changed_pattern_on_the_iphone_still_drops_the_edits(world: World) -> None:
    server_id = await _edited_series(world)

    # Every OTHER Monday is a different series, whatever its end: its occurrences are not the old.
    await world.iphone.change(
        "Calendar",
        server_id,
        recurring_event(
            "Review",
            START,
            END,
            uid="c09-future",
            recurrence={**CUT_AFTER_THE_FOURTH, "Interval": "2"},
        ),
    )

    (old,) = (await world.iphone.resync("Calendar")).added
    assert old.exception(SECOND_DOTTED) is None and old.exception(SIXTH_DOTTED) is None
    series = await world.mac.item("calendar", "Review")
    assert occurrence_infos(series, "ModifiedOccurrences") == []


async def test_c09_the_mac_hears_a_cut_from_the_iphone_on_its_next_look(world: World) -> None:
    """The phone's own next Sync is not told about its own cut (nothing more happened to the
    item), and the Mac -- which asks afresh -- sees it at once."""
    server_id = await _edited_series(world)

    result = await world.iphone.change(
        "Calendar",
        server_id,
        recurring_event("Review", START, END, uid="c09-future", recurrence=CUT_AFTER_THE_FOURTH),
    )

    assert result.changed == []
    series = await world.mac.item("calendar", "Review")
    assert [i["OriginalStart"] for i in occurrence_infos(series, "ModifiedOccurrences")] == [
        "2026-07-13T09:00:00Z"
    ]


async def test_c09_cutting_my_meeting_tells_the_attendees(world: World) -> None:
    """The organizer's phone cuts a weekly meeting off: the update goes out for the new end (the
    attendees must stop expecting the meeting), and the occurrence edit before the cut stays."""
    data = meeting(
        "Review", START, END, attendees=[GMAIL], location="Room 1", weekly=True, notes="Agenda"
    )
    server_id = await world.iphone.add("Calendar", data)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Review (second)")
    )
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SIXTH_DOTTED, Subject="Review (sixth)")
    )
    sent = len(world.relayed())

    cut = meeting(
        "Review", START, END, attendees=[GMAIL], location="Room 1", weekly=True, notes="Agenda"
    )
    recurrence = cut.find("Recurrence")
    assert recurrence is not None
    recurrence.add(Element("Calendar", "Until", text="20260727T235959Z"))
    await world.iphone.change("Calendar", server_id, cut)

    update = world.relayed()[sent:][-1]
    assert (update.method, update.to) == ("REQUEST", [GMAIL])
    assert "UNTIL=20260727T235959Z" in update.line("RRULE:")
    assert update.sequence >= 1
    series = await world.mac.item("calendar", "Review")
    assert [i["OriginalStart"] for i in occurrence_infos(series, "ModifiedOccurrences")] == [
        "2026-07-13T09:00:00Z"
    ]
