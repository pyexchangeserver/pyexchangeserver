"""A repeating task over EWS, and the same task over EAS.

``t:Task`` carries a ``t:Recurrence`` ([MS-OXWSTASK] TaskType): any of the calendar patterns plus
the four REGENERATING ones (``DailyRegeneration`` ... ``YearlyRegeneration``, "repeat after
completion"), with a NoEnd / EndDate / Numbered range. The server dropped it on the way in and
never served it, so a repeat set over EWS vanished and one set on the phone was invisible to the
Mac. It now maps onto the storage the phone's ``Tasks:Recurrence`` already uses -- the shared
Recurrence plus the Tasks-only children ``Start`` and ``Regenerate`` -- both ways, on
CreateItem and on UpdateItem (``task:Recurrence`` set / deleted).
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    EwsItem,
    World,
    delete_field,
    mac_update_ok,
    reminder,
    repeat_of,
    repeating_reminder,
    set_field,
)

WEEKLY_REGENERATION = (
    "<t:Recurrence><t:WeeklyRegeneration><t:Interval>2</t:Interval></t:WeeklyRegeneration>"
    "<t:NoEndRecurrence><t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)
START = "2026-07-13T00:00:00.000Z"


def ews_recurrence(item: EwsItem) -> dict[str, str]:
    """The task's ``t:Recurrence`` flattened to ``Pattern/Child -> text`` (empty: it has none)."""
    holder = item.node.find(f"{{{NS_T}}}Recurrence")
    flat: dict[str, str] = {}
    for part in holder if holder is not None else []:
        name = part.tag.rsplit("}", 1)[-1]
        for child in part:
            flat[f"{name}/{child.tag.rsplit('}', 1)[-1]}"] = child.text or ""
    return flat


# -- EWS -> EAS ---------------------------------------------------------------------------------


async def test_f4_a_regenerating_task_created_on_the_mac_repeats_on_the_phone(world: World) -> None:
    await world.mac.create("Task", f"<t:Subject>Water the plants</t:Subject>{WEEKLY_REGENERATION}")

    (added,) = await world.iphone.sync("Tasks")
    served = repeat_of(added)
    assert served is not None
    assert served["Type"] == "1" and served["Interval"] == "2"  # weekly, every 2 weeks
    assert served["Regenerate"] == "1"  # "repeat after completion"
    assert served["Start"] == START  # [MS-ASTASK] 2.2.2.25: required, from the range's StartDate


async def test_f4_a_fixed_weekly_task_created_on_the_mac(world: World) -> None:
    await world.mac.create(
        "Task",
        "<t:Subject>Bins</t:Subject><t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday Thursday</t:DaysOfWeek></t:WeeklyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-07-13Z</t:StartDate>"
        "<t:NumberOfOccurrences>10</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>",
    )

    (added,) = await world.iphone.sync("Tasks")
    served = repeat_of(added)
    assert served is not None
    assert (served["Type"], served["DayOfWeek"], served["Occurrences"]) == ("1", "18", "10")
    assert "Regenerate" not in served and served["Start"] == START


async def test_f4_monthly_yearly_and_daily_patterns_reach_the_phone(world: World) -> None:
    patterns = {
        "Monthly": (
            "<t:AbsoluteMonthlyRecurrence><t:Interval>3</t:Interval><t:DayOfMonth>15"
            "</t:DayOfMonth></t:AbsoluteMonthlyRecurrence>",
            {"Type": "2", "Interval": "3", "DayOfMonth": "15"},
        ),
        "Yearly": (
            "<t:AbsoluteYearlyRecurrence><t:DayOfMonth>13</t:DayOfMonth><t:Month>July</t:Month>"
            "</t:AbsoluteYearlyRecurrence>",
            {"Type": "5", "DayOfMonth": "13", "MonthOfYear": "7"},
        ),
        "Daily": (
            "<t:DailyRegeneration><t:Interval>3</t:Interval></t:DailyRegeneration>",
            {"Type": "0", "Interval": "3", "Regenerate": "1"},
        ),
    }
    for title, (pattern, _expected) in patterns.items():
        await world.mac.create(
            "Task",
            f"<t:Subject>{title}</t:Subject><t:Recurrence>{pattern}"
            "<t:NoEndRecurrence><t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence>"
            "</t:Recurrence>",
        )
    for task in await world.iphone.sync("Tasks"):
        served = repeat_of(task)
        assert served is not None and task.subject is not None
        assert {k: v for k, v in served.items() if k in patterns[task.subject][1]} == (
            patterns[task.subject][1]
        )


async def test_f4_an_end_date_range_becomes_until(world: World) -> None:
    await world.mac.create(
        "Task",
        "<t:Subject>Course</t:Subject><t:Recurrence><t:DailyRecurrence><t:Interval>1"
        "</t:Interval></t:DailyRecurrence><t:EndDateRecurrence><t:StartDate>2026-07-13Z"
        "</t:StartDate><t:EndDate>2026-07-31Z</t:EndDate></t:EndDateRecurrence></t:Recurrence>",
    )

    (added,) = await world.iphone.sync("Tasks")
    served = repeat_of(added)
    assert served is not None and served["Until"].startswith("2026-07-31")


# -- EAS -> EWS ---------------------------------------------------------------------------------


async def test_f4_a_regenerating_reminder_made_on_the_phone_shows_on_the_mac(world: World) -> None:
    repeat = {"Type": "1", "Start": START, "Interval": "1", "DayOfWeek": "2", "Regenerate": "1"}
    await world.iphone.add("Tasks", repeating_reminder("Water the plants", repeat, due=START))

    task = await world.mac.item("tasks", "Water the plants")
    assert task.fields["IsRecurring"] == "true"
    assert ews_recurrence(task) == {
        "WeeklyRegeneration/Interval": "1",
        "NoEndRecurrence/StartDate": "2026-07-13Z",
    }


async def test_f4_a_fixed_monthly_reminder_with_an_end_shows_on_the_mac(world: World) -> None:
    repeat = {"Type": "2", "Start": START, "Interval": "1", "DayOfMonth": "13", "Occurrences": "6"}
    await world.iphone.add("Tasks", repeating_reminder("Pay rent", repeat, due=START))

    task = await world.mac.item("tasks", "Pay rent")
    assert ews_recurrence(task) == {
        "AbsoluteMonthlyRecurrence/Interval": "1",
        "AbsoluteMonthlyRecurrence/DayOfMonth": "13",
        "NumberedRecurrence/StartDate": "2026-07-13Z",
        "NumberedRecurrence/NumberOfOccurrences": "6",
    }


async def test_f4_a_task_that_does_not_repeat_serves_no_recurrence(world: World) -> None:
    await world.iphone.add("Tasks", reminder("Once"))

    task = await world.mac.item("tasks", "Once")
    assert ews_recurrence(task) == {}
    assert task.fields.get("IsRecurring") in (None, "false")


# -- the round trip -------------------------------------------------------------------------------


async def test_f4_weekly_regeneration_survives_ews_eas_ews(world: World) -> None:
    await world.mac.create("Task", f"<t:Subject>Water the plants</t:Subject>{WEEKLY_REGENERATION}")
    (added,) = await world.iphone.sync("Tasks")
    served = repeat_of(added)
    assert served is not None

    # The phone edits the reminder (full item, the Recurrence as it was served) ...
    await world.iphone.change(
        "Tasks",
        added.server_id,
        repeating_reminder("Water the plants!", served, due=START),
    )

    # ... and the Mac still sees the same repeat.
    task = await world.mac.item("tasks", "Water the plants!")
    assert ews_recurrence(task) == {
        "WeeklyRegeneration/Interval": "2",
        "NoEndRecurrence/StartDate": "2026-07-13Z",
    }
    assert task.fields["IsRecurring"] == "true"


# -- UpdateItem ----------------------------------------------------------------------------


async def test_f4_setting_and_clearing_a_repeat_on_the_mac(world: World) -> None:
    await world.iphone.add("Tasks", reminder("Stretch"))
    await world.iphone.sync("Tasks")
    task = await world.mac.item("tasks", "Stretch")

    await mac_update_ok(
        world.mac, task, set_field("task:Recurrence", WEEKLY_REGENERATION, element="Task")
    )

    (changed,) = (await world.iphone.sync("Tasks")).changed
    served = repeat_of(changed)
    assert served is not None and served["Regenerate"] == "1" and served["Interval"] == "2"
    assert (
        ews_recurrence(await world.mac.item("tasks", "Stretch"))["WeeklyRegeneration/Interval"]
        == "2"
    )

    await mac_update_ok(
        world.mac, await world.mac.item("tasks", "Stretch"), delete_field("task:Recurrence")
    )

    (cleared,) = (await world.iphone.sync("Tasks")).changed
    assert repeat_of(cleared) is None
    assert ews_recurrence(await world.mac.item("tasks", "Stretch")) == {}


async def test_f4_a_repeat_the_server_cannot_map_fails_the_create(world: World) -> None:
    # A weekly pattern with no days names no occurrence: stored lossy it would repeat wrongly.
    response = await world.mac.ews.create_pim_item(
        "Task",
        "<t:Subject>Broken</t:Subject><t:Recurrence><t:WeeklyRecurrence><t:Interval>1"
        "</t:Interval></t:WeeklyRecurrence><t:NoEndRecurrence><t:StartDate>2026-07-13Z"
        "</t:StartDate></t:NoEndRecurrence></t:Recurrence>",
    )
    assert response[0].get("ResponseClass") == "Error"
