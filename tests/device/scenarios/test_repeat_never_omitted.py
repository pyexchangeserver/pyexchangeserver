""" "Repeat: Never" when the phone leaves the Recurrence element out.

A task Change is the whole task: [MS-ASCMD] 2.2.3.24 "if an in-schema property is not specified in
a change request, the property is actively deleted", and nothing is ghosted for tasks (the
Supported element names contact and calendar elements only). So a phone that turns Repeat to Never
by simply not sending the Recurrence ends the repeat, as one that sends it empty does (R09). The
one Change that keeps an omitted Recurrence is the Change that COMPLETES the task: the
Recurrence is where a client carries the DeadOccur it MUST send then ([MS-ASTASK] 2.2.2.11), so
leaving it out there is "no news about the repeat", and the task still advances (F7).
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import World, eas_fields, repeat_of, repeating_reminder

START = "2026-07-13T09:00:00.000Z"
WEEKLY = {"Type": "1", "Start": START, "Interval": "1", "DayOfWeek": "2"}


def _without_recurrence(title: str, *, complete_on: str | None = None) -> Element:
    """The full item of a non-repeating reminder, as a phone sends it: no Recurrence element."""
    data = repeating_reminder(title, WEEKLY, due=START, complete_on=complete_on)
    data.children = [child for child in data.children if child.tag != "Recurrence"]
    return data


async def test_r09_leaving_the_recurrence_out_ends_the_repeat(world: World) -> None:
    server_id = await world.iphone.add(
        "Tasks", repeating_reminder("Water the plants", WEEKLY, due=START)
    )
    (before,) = (await world.iphone.resync("Tasks")).added
    assert repeat_of(before) is not None

    await world.iphone.change("Tasks", server_id, _without_recurrence("Water the plants"))

    (after,) = (await world.iphone.resync("Tasks")).added
    assert repeat_of(after) is None
    assert (await world.mac.item("tasks", "Water the plants")).fields.get("IsRecurring") in (
        None,
        "false",
    )


async def test_r09_a_completion_that_leaves_the_recurrence_out_still_advances(world: World) -> None:
    server_id = await world.iphone.add(
        "Tasks", repeating_reminder("Water the plants", WEEKLY, due=START)
    )

    await world.iphone.change(
        "Tasks",
        server_id,
        _without_recurrence("Water the plants", complete_on="2026-07-13T09:30:00.000Z"),
    )

    result = await world.iphone.sync("Tasks")
    (series,) = result.changed
    assert eas_fields(series)["DueDate"] == "2026-07-20T09:00:00.000Z"
    assert repeat_of(series) is not None and series.get("Complete") == "0"
    (finished,) = result.added
    assert finished.get("Complete") == "1"
