"""Categories / tags on a reminder.

Catalogue: Reminders, "Categories/tags on a reminder" -> Categories. [MS-ASTASK] has a
Categories container and EWS has item:Categories; the server kept neither, so a tag set on one
device never reached the other. The stored tags are a Tasks-class list the Mac and the phone share.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    delete_field,
    eas_fields,
    eas_strings,
    ews_strings,
    mac_update_ok,
    reminder,
    set_field,
    tagged_reminder,
)

TAGS = "<t:Categories><t:String>Errands</t:String><t:String>Home</t:String></t:Categories>"


async def test_r11_tags_on_an_iphone_reminder_show_on_the_mac(world: World) -> None:
    await world.iphone.add("Tasks", tagged_reminder("Buy milk", ["Errands", "Home"]))

    task = await world.mac.item("tasks", "Buy milk")
    assert ews_strings(task, "Categories") == ["Errands", "Home"]


async def test_r11_tags_set_on_the_mac_show_on_the_iphone(world: World) -> None:
    await world.iphone.add("Tasks", reminder("Buy milk"))
    task = await world.mac.item("tasks", "Buy milk")

    await mac_update_ok(world.mac, task, set_field("item:Categories", TAGS, element="Task"))

    (changed,) = (await world.iphone.sync("Tasks")).changed
    assert eas_strings(changed, "Categories") == ["Errands", "Home"]
    assert ews_strings(await world.mac.item("tasks", "Buy milk"), "Categories") == [
        "Errands",
        "Home",
    ]


async def test_r11_a_task_created_on_the_mac_with_tags(world: World) -> None:
    await world.mac.create("Task", f"<t:Subject>Water the plants</t:Subject>{TAGS}")

    (added,) = await world.iphone.sync("Tasks")
    assert eas_strings(added, "Categories") == ["Errands", "Home"]


async def test_r11_removing_the_tags_on_the_mac(world: World) -> None:
    await world.iphone.add("Tasks", tagged_reminder("Buy milk", ["Errands"]))
    task = await world.mac.item("tasks", "Buy milk")

    await mac_update_ok(world.mac, task, delete_field("item:Categories"))

    (changed,) = (await world.iphone.sync("Tasks")).changed
    assert "Category" not in eas_fields(changed)
    assert ews_strings(await world.mac.item("tasks", "Buy milk"), "Categories") == []


async def test_r11_an_iphone_edit_that_sends_no_tags_keeps_the_macs(world: World) -> None:
    """A phone that never sends Categories must not wipe what the Mac tagged: a Change that omits
    the container leaves the tags (an explicit empty container clears them)."""
    server_id = await world.iphone.add("Tasks", reminder("Buy milk"))
    task = await world.mac.item("tasks", "Buy milk")
    await mac_update_ok(world.mac, task, set_field("item:Categories", TAGS, element="Task"))

    await world.iphone.change("Tasks", server_id, reminder("Buy oat milk"))

    edited = await world.mac.item("tasks", "Buy oat milk")
    assert ews_strings(edited, "Categories") == ["Errands", "Home"]
