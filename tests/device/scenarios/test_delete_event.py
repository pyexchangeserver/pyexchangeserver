"""Delete an event, it is gone on both devices.

Catalogue: Calendar, "Delete event, both directions" -> "gone everywhere".
"""

from __future__ import annotations

from scenarios.devices import World, event

START, END = "20260727T090000Z", "20260727T093000Z"


async def test_c05_event_deleted_on_the_iphone_is_gone_from_the_mac(world: World) -> None:
    server_id = await world.iphone.add("Calendar", event("Dentist", START, END, uid="c05-a"))
    assert (await world.mac.item("calendar", "Dentist")).item_class == "IPM.Appointment"

    await world.iphone.delete("Calendar", server_id)

    assert await world.mac.items("calendar") == []
    assert world.iphone.view("Calendar") == []


async def test_c05_event_deleted_on_the_mac_is_gone_from_the_iphone(world: World) -> None:
    server_id = await world.iphone.add("Calendar", event("Haircut", START, END, uid="c05-b"))
    haircut = await world.mac.item("calendar", "Haircut")

    await world.mac.delete(haircut)

    assert (await world.iphone.sync("Calendar")).deleted == [server_id]
    assert world.iphone.view("Calendar") == []
