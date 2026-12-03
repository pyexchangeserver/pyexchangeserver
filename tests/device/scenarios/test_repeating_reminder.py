"""A repeating reminder (daily / weekly / monthly / yearly) and completing one instance.

Catalogue: Reminders, "Repeating reminder, complete one instance". The server's part is fidelity:
the phone gets back the Repeat it set -- with the Start [MS-ASTASK] 2.2.2.25 makes mandatory and the
"repeat after completion" mode (``Regenerate``) -- and completing an instance does not lose either.
(Completing an instance advances the task to its next date: test_repeating_reminder_advances.py.)
"""

from __future__ import annotations

import pytest

from scenarios.devices import World, repeat_of, repeating_reminder

START = "2026-07-13T09:00:00.000Z"

#: Tasks:Recurrence for each Repeat iOS offers, as a phone sends it (Type per [MS-ASTASK] 2.2.2.29).
REPEATS = {
    "daily": {"Type": "0", "Start": START, "Interval": "1"},
    "weekly": {"Type": "1", "Start": START, "Interval": "1", "DayOfWeek": "2"},
    "monthly": {"Type": "2", "Start": START, "Interval": "1", "DayOfMonth": "13"},
    "yearly": {
        "Type": "5",
        "Start": START,
        "Interval": "1",
        "DayOfMonth": "13",
        "MonthOfYear": "7",
    },
}


@pytest.mark.parametrize("repeat", sorted(REPEATS))
async def test_r08_repeat_set_on_the_iphone_comes_back_whole(world: World, repeat: str) -> None:
    title = f"Repeat {repeat}"
    await world.iphone.add("Tasks", repeating_reminder(title, REPEATS[repeat], due=START))

    (downloaded,) = (await world.iphone.resync("Tasks")).added
    served = repeat_of(downloaded)
    assert served is not None
    assert list(served)[:2] == ["Type", "Start"]  # Start is required, and second
    assert {tag: value for tag, value in served.items() if tag in REPEATS[repeat]} == (
        REPEATS[repeat]
    )

    assert (await world.mac.item("tasks", title)).item_class == "IPM.Task"


async def test_r08_repeat_after_completion_is_kept(world: World) -> None:
    repeat = {**REPEATS["weekly"], "Regenerate": "1"}
    await world.iphone.add("Tasks", repeating_reminder("Water the plants", repeat, due=START))

    (downloaded,) = (await world.iphone.resync("Tasks")).added
    served = repeat_of(downloaded)
    assert served is not None and served["Regenerate"] == "1"


async def test_r08_completing_one_instance_keeps_the_series_and_its_mode(world: World) -> None:
    repeat = {**REPEATS["weekly"], "Regenerate": "1"}
    server_id = await world.iphone.add(
        "Tasks", repeating_reminder("Take out the bins", repeat, due=START)
    )

    # Ticking the instance off: Complete + DateCompleted, and the Recurrence with DeadOccur set
    # ("MUST be non-zero when marking a task as complete", [MS-ASTASK] 2.2.2.11).
    done = repeating_reminder(
        "Take out the bins",
        {**repeat, "DeadOccur": "1"},
        due=START,
        complete_on="2026-07-13T09:30:00.000Z",
    )
    await world.iphone.change("Tasks", server_id, done)

    # The completed instance is a task of its own and the repeating one moves on, so the
    # phone has TWO tasks now (this test used to pin ONE, completed, whose repeat had stopped).
    tasks = {t.server_id: t for t in (await world.iphone.resync("Tasks")).added}
    assert len(tasks) == 2
    series = tasks[server_id]
    served = repeat_of(series)
    assert served is not None
    assert (served["Type"], served["DayOfWeek"], served["Regenerate"]) == ("1", "2", "1")
    assert served.get("DeadOccur", "0") == "0"  # the series is live
    assert series.get("Complete") == "0"
    # "Repeat after completion": a week after the day it was done.
    assert series.get("DueDate") == "2026-07-20T09:00:00.000Z"
    assert served["Start"] == "2026-07-20T09:00:00.000Z"

    (finished,) = (t for sid, t in tasks.items() if sid != server_id)
    finished_repeat = repeat_of(finished)
    assert finished_repeat is not None and finished_repeat["DeadOccur"] == "1"
    assert finished.get("Complete") == "1" and finished.get("DueDate") == START
    assert finished_repeat["Start"] == START

    on_the_mac = [t for t in await world.mac.items("tasks") if t.subject == "Take out the bins"]
    assert sorted(t.fields["Status"] for t in on_the_mac) == ["Completed", "NotStarted"]
