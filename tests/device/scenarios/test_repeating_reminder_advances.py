"""Completing one instance of a repeating reminder advances it, on both devices.

Ticking off a repeating reminder on the iPhone sends ``Complete`` = 1 for the task (with the
Recurrence, whose DeadOccur [MS-ASTASK] 2.2.2.11 says MUST be non-zero when a client marks a task
complete). The server used to take that as "the whole series is done" and the repeat stopped. What
Exchange does ([MS-OXOTASK] PidLidTaskDeadOccurrence: "when you copy a task to generate a new
instance, this property is set to TRUE on the copy, which is the completed instance"): the
completed occurrence becomes a task of its own, and the repeating task moves on to its next
occurrence -- the next date of its pattern, or for "repeat after completion" ([MS-ASTASK] 2.2.2.21
Regenerate) the completion date plus its interval -- and stays incomplete. The series ends instead
when there is no next occurrence (its Occurrences or Until is used up). The same holds when the
Mac completes the task over EWS (Status / PercentComplete / IsComplete / CompleteDate).
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    EasItem,
    World,
    eas_fields,
    mac_update_ok,
    reminder,
    repeat_of,
    repeating_reminder,
    set_field,
)

TITLE = "Take out the bins"
#: Monday 13 July 2026, 09:00 -- the first occurrence of the weekly repeats below.
FIRST = "2026-07-13T09:00:00.000Z"
SECOND = "2026-07-20T09:00:00.000Z"
THIRD = "2026-07-27T09:00:00.000Z"
DONE_MON = "2026-07-13T09:30:00.000Z"

WEEKLY = {"Type": "1", "Start": FIRST, "Interval": "1", "DayOfWeek": "2"}


def _tick(repeat: dict[str, str], *, due: str = FIRST, done: str = DONE_MON) -> Element:
    """What the phone sends on ticking the reminder off: the whole item, Complete + DateCompleted,
    and the Recurrence with DeadOccur set."""
    return repeating_reminder(TITLE, {**repeat, "DeadOccur": "1"}, due=due, complete_on=done)


async def _mac_tasks(world: World) -> list[tuple[str, str | None]]:
    """(Status, DueDate) of every task titled TITLE the Mac lists, open ones first."""
    found = [t for t in await world.mac.items("tasks") if t.subject == TITLE]
    return sorted((t.fields["Status"], t.fields.get("DueDate")) for t in found)[::-1]


def _split(changes: list[EasItem], added: list[EasItem]) -> tuple[EasItem, EasItem]:
    (series,) = changes
    (finished,) = added
    return series, finished


# -- the phone ticks an instance off -------------------------------------------------------------


async def test_r08_completing_a_weekly_reminder_moves_it_to_next_monday(world: World) -> None:
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))

    await world.iphone.change("Tasks", server_id, _tick(WEEKLY))

    # The phone's own next Sync -- no resync -- shows the reminder moved on, and the finished one.
    result = await world.iphone.sync("Tasks")
    series, finished = _split(result.changed, result.added)
    assert series.server_id == server_id  # the same reminder, so the phone keeps its identity
    assert series.get("Complete") == "0" and "DateCompleted" not in eas_fields(series)
    assert series.get("DueDate") == SECOND
    served = repeat_of(series)
    assert served is not None
    assert (served["Type"], served["DayOfWeek"]) == ("1", "2")
    assert served.get("DeadOccur", "0") == "0"  # still live
    assert served["Start"] == FIRST  # a fixed pattern keeps its first date

    assert finished.server_id != server_id  # the completed occurrence is its own task
    assert finished.get("Complete") == "1" and finished.get("DateCompleted") == DONE_MON
    assert finished.get("DueDate") == FIRST
    assert (repeat_of(finished) or {}).get("DeadOccur") == "1"

    # ... and the Mac sees both.
    assert await _mac_tasks(world) == [
        ("NotStarted", "2026-07-20T09:00:00Z"),
        ("Completed", "2026-07-13T09:00:00Z"),
    ]


async def test_r08_the_next_instance_can_be_completed_in_turn(world: World) -> None:
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))
    await world.iphone.change("Tasks", server_id, _tick(WEEKLY))
    await world.iphone.sync("Tasks")

    await world.iphone.change(
        "Tasks",
        server_id,
        _tick(WEEKLY, due=SECOND, done="2026-07-20T10:00:00.000Z"),
    )

    result = await world.iphone.sync("Tasks")
    series, finished = _split(result.changed, result.added)
    assert series.get("DueDate") == THIRD and series.get("Complete") == "0"
    assert finished.get("DueDate") == SECOND
    assert [status for status, _ in await _mac_tasks(world)] == [
        "NotStarted",
        "Completed",
        "Completed",
    ]


async def test_r08_repeat_after_completion_counts_from_the_day_it_was_done(world: World) -> None:
    repeat = {"Type": "0", "Start": FIRST, "Interval": "2", "Regenerate": "1"}  # 2 days after
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, repeat, due=FIRST))

    # Done late, on Wednesday the 15th: the next one is Friday the 17th, not Wednesday the 15th.
    await world.iphone.change(
        "Tasks",
        server_id,
        _tick(repeat, done="2026-07-15T10:00:00.000Z"),
    )

    result = await world.iphone.sync("Tasks")
    series, finished = _split(result.changed, result.added)
    assert series.get("DueDate") == "2026-07-17T09:00:00.000Z"
    served = repeat_of(series)
    assert served is not None and served["Regenerate"] == "1" and served["Interval"] == "2"
    assert served["Start"] == "2026-07-17T09:00:00.000Z"  # the repeat now counts from here
    assert finished.get("DueDate") == FIRST and finished.get("Complete") == "1"


async def test_r08_the_last_occurrence_completes_the_series(world: World) -> None:
    repeat = {**WEEKLY, "Occurrences": "2"}
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, repeat, due=FIRST))
    await world.iphone.change("Tasks", server_id, _tick(repeat))
    result = await world.iphone.sync("Tasks")
    series, _ = _split(result.changed, result.added)
    assert series.get("DueDate") == SECOND  # the second of two

    await world.iphone.change(
        "Tasks",
        server_id,
        _tick(repeat, due=SECOND, done="2026-07-20T10:00:00.000Z"),
    )

    result = await world.iphone.sync("Tasks")
    assert result.added == []  # nothing more is coming
    assert [status for status, _ in await _mac_tasks(world)] == ["Completed", "Completed"]
    resynced = {t.server_id: t for t in (await world.iphone.resync("Tasks")).added}
    last = resynced[server_id]
    assert last.get("Complete") == "1" and (repeat_of(last) or {}).get("DeadOccur") == "1"


async def test_r08_an_until_that_has_passed_completes_the_series(world: World) -> None:
    repeat = {**WEEKLY, "Until": "2026-07-14T00:00:00.000Z"}
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, repeat, due=FIRST))

    await world.iphone.change("Tasks", server_id, _tick(repeat))

    result = await world.iphone.sync("Tasks")
    assert result.added == []
    assert [status for status, _ in await _mac_tasks(world)] == ["Completed"]


async def test_r08_a_reminder_that_does_not_repeat_just_completes(world: World) -> None:
    server_id = await world.iphone.add("Tasks", reminder(TITLE))
    await world.iphone.change(
        "Tasks", server_id, repeating_reminder(TITLE, {}, complete_on=DONE_MON)
    )

    result = await world.iphone.sync("Tasks")
    assert result.added == [] and result.changed == []
    assert [status for status, _ in await _mac_tasks(world)] == ["Completed"]


# -- the Mac ticks an instance off over EWS --------------------------------------------------------


async def test_r08_completing_on_the_mac_advances_the_reminder_on_the_phone(world: World) -> None:
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))
    await world.iphone.sync("Tasks")
    task = await world.mac.item("tasks", TITLE)

    await mac_update_ok(
        world.mac,
        task,
        set_field(
            "task:PercentComplete", "<t:PercentComplete>100</t:PercentComplete>", element="Task"
        ),
    )

    result = await world.iphone.sync("Tasks")
    series, finished = _split(result.changed, result.added)
    assert series.server_id == server_id and series.get("Complete") == "0"
    assert series.get("DueDate") == SECOND
    assert finished.get("Complete") == "1" and finished.get("DueDate") == FIRST
    assert [status for status, _ in await _mac_tasks(world)] == ["NotStarted", "Completed"]


async def test_r08_a_regenerating_reminder_completed_on_the_mac(world: World) -> None:
    repeat = {"Type": "0", "Start": FIRST, "Interval": "2", "Regenerate": "1"}
    await world.iphone.add("Tasks", repeating_reminder(TITLE, repeat, due=FIRST))
    await world.iphone.sync("Tasks")
    task = await world.mac.item("tasks", TITLE)

    await mac_update_ok(
        world.mac,
        task,
        set_field(
            "task:CompleteDate",
            "<t:CompleteDate>2026-07-15T10:00:00Z</t:CompleteDate>",
            element="Task",
        ),
    )

    result = await world.iphone.sync("Tasks")
    series, finished = _split(result.changed, result.added)
    assert series.get("DueDate") == "2026-07-17T09:00:00.000Z" and series.get("Complete") == "0"
    assert finished.get("Complete") == "1"
    open_ones = [t for t in await world.mac.items("tasks") if t.fields["Status"] == "NotStarted"]
    assert [t.fields["DueDate"] for t in open_ones] == ["2026-07-17T09:00:00Z"]


async def test_r08_a_completion_sent_twice_is_filed_once(world: World) -> None:
    """A Change the phone never saw answered is sent again with the dates it still holds; the
    occurrence is not filed a second time, and the reminder is on the same next date."""
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))
    await world.iphone.change("Tasks", server_id, _tick(WEEKLY))

    await world.iphone.change("Tasks", server_id, _tick(WEEKLY))

    assert [due for _, due in await _mac_tasks(world)] == [
        "2026-07-20T09:00:00Z",
        "2026-07-13T09:00:00Z",
    ]


async def test_r08_a_finished_occurrence_does_not_advance_again(world: World) -> None:
    """The completed copy is flagged DeadOccur: reopening it and ticking it off again just
    completes it -- it is not a live series (and would otherwise multiply)."""
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))
    await world.iphone.change("Tasks", server_id, _tick(WEEKLY))
    result = await world.iphone.sync("Tasks")
    (finished,) = result.added

    reopened = repeating_reminder(TITLE, {**WEEKLY, "DeadOccur": "1"}, due=FIRST)
    await world.iphone.change("Tasks", finished.server_id, reopened)
    await world.iphone.change("Tasks", finished.server_id, _tick(WEEKLY))

    assert [status for status, _ in await _mac_tasks(world)] == ["NotStarted", "Completed"]
    again = await world.iphone.sync("Tasks")
    assert again.added == []
