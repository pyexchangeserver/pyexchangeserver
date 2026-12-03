"""Create a reminder (title only) on one device, it appears on the other.

Catalogue: Reminders, "Create reminder (title only) -> other device" (an IPM.Task / Tasks item).
"""

from __future__ import annotations

from scenarios.devices import World, reminder


async def test_r01_reminder_created_on_the_iphone_is_a_task_on_the_mac(world: World) -> None:
    await world.iphone.add("Tasks", reminder("Call the dentist"))

    task = await world.mac.item("tasks", "Call the dentist")
    assert task.item_class == "IPM.Task"
    assert task.fields["Status"] == "NotStarted"


async def test_r01_task_created_on_the_mac_is_a_reminder_on_the_iphone(world: World) -> None:
    await world.mac.create("Task", "<t:Subject>Water the plants</t:Subject>")

    (added,) = await world.iphone.sync("Tasks")
    assert added.subject == "Water the plants"
    assert added.get("Complete") == "0"
