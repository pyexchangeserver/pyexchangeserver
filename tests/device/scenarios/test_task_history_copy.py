"""What the completed copy of a repeating reminder holds.

It can look like a bug that the finished occurrence keeps its Recurrence ("the history copy keeps
its pattern, so EWS shows it with IsRecurring"). [MS-OXOTASK] 3.1.4.6.3 "Archive Instances"
says it does not: the
client creates the copy of the now-completed task by copying "any relevant recipients, attachments,
and properties ... with these exceptions", and the exceptions (ownership, acceptance state, task
state, mode, ordinal, receipt flags, assigner, sender and sent-representing properties,
FFixOffline) leave PidLidTaskFRecurring and PidLidTaskRecurrence alone; PidLidTaskDeadOccurrence is
SET to 1 ("indicates whether new occurrences remain to be generated", [MS-OXPROPS] 2.313), and
PidLidTaskStatus, TaskComplete and PercentComplete are set to complete / 1 / 100%.
2.2.2.2.28: a task whose FRecurring is set MUST also have Recurrence and DeadOccurrence.

[MS-ASTASK] 2.2.2.11 carries that flag as ``DeadOccur``, a child of ``Recurrence``: a copy without a
Recurrence element could not say it is a dead occurrence at all. So the server's current shape is
the spec's, and these scenarios pin it: the finished copy keeps the pattern with DeadOccur = 1 over
EAS, and over EWS (which has no DeadOccurrence element) is a completed task that is part of a
recurring one (``IsRecurring`` "indicates whether a task is part of a recurring task",
[MS-OXWSTASK] 2.2.4.6), while the live series carries no DeadOccur and stays open.
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import World, repeat_of, repeating_reminder

TITLE = "Take out the bins"
FIRST = "2026-07-13T09:00:00.000Z"
DONE = "2026-07-13T09:30:00.000Z"
WEEKLY = {"Type": "1", "Start": FIRST, "Interval": "1", "DayOfWeek": "2"}


async def _complete_one_instance(world: World) -> None:
    server_id = await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY, due=FIRST))
    await world.iphone.change(
        "Tasks",
        server_id,
        repeating_reminder(TITLE, {**WEEKLY, "DeadOccur": "1"}, due=FIRST, complete_on=DONE),
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


async def test_the_finished_copy_keeps_the_pattern_and_says_it_is_dead_over_eas(
    world: World,
) -> None:
    await _complete_one_instance(world)

    result = await world.iphone.sync("Tasks")
    (series,) = result.changed
    (finished,) = result.added
    live, dead = repeat_of(series), repeat_of(finished)
    assert live is not None and dead is not None
    assert (live["Type"], live["DayOfWeek"]) == ("1", "2") == (dead["Type"], dead["DayOfWeek"])
    assert live.get("DeadOccur", "0") == "0"  # the series goes on
    assert dead["DeadOccur"] == "1"  # [MS-OXOTASK] 3.1.4.6.3: set on the copy
    assert series.get("Complete") == "0" and finished.get("Complete") == "1"


async def test_the_finished_copy_is_a_completed_part_of_the_series_over_ews(world: World) -> None:
    await _complete_one_instance(world)

    tasks = [t for t in await world.mac.items("tasks") if t.subject == TITLE]
    assert len(tasks) == 2
    done = next(t for t in tasks if t.fields["Status"] == "Completed")
    live = next(t for t in tasks if t.fields["Status"] != "Completed")

    for task in (done, live):  # both are part of the recurring task
        assert task.fields["IsRecurring"] == "true"
        assert task.node.find(f"{{{NS_T}}}Recurrence") is not None
    # ... but only the live one is open, and the finished one is complete in every respect the
    # spec lists (Status complete, IsComplete, PercentComplete 100)
    assert done.fields["IsComplete"] == "true" and live.fields["IsComplete"] == "false"
    assert done.fields["PercentComplete"] == "100"
    assert [_local(c.tag) for c in done.node].index("IsRecurring") < [
        _local(c.tag) for c in done.node
    ].index("Recurrence")  # TaskType order
