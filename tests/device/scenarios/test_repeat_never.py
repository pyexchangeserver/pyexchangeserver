"""Set a reminder's Repeat back to Never and it stays never.

Catalogue: Reminders, "Repeat -> Never sticks". A phone clears a field in a Change by sending its
element empty; for Tasks:Recurrence that is ``<Recurrence/>`` with no children, and the task must
stop repeating (the server once stored it as a daily repeat).
"""

from __future__ import annotations

from scenarios.devices import World, repeat_of, repeating_reminder

START = "2026-07-13T09:00:00.000Z"


async def test_r09_repeat_never_on_the_iphone_clears_the_recurrence(world: World) -> None:
    repeat = {"Type": "1", "Start": START, "Interval": "1", "DayOfWeek": "2", "Regenerate": "1"}
    server_id = await world.iphone.add(
        "Tasks", repeating_reminder("Water the plants", repeat, due=START)
    )
    (downloaded,) = (await world.iphone.resync("Tasks")).added
    assert repeat_of(downloaded) is not None

    # Repeat: Never -- the full item again, with an empty Recurrence element.
    await world.iphone.change(
        "Tasks", server_id, repeating_reminder("Water the plants", {}, due=START)
    )

    (reloaded,) = (await world.iphone.resync("Tasks")).added
    assert repeat_of(reloaded) is None
    assert reloaded.subject == "Water the plants"  # still the same reminder

    assert (await world.mac.item("tasks", "Water the plants")).item_class == "IPM.Task"
