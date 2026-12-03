"""A meeting the organizer marked Free is Free on the iPhone's calendar too.

[MS-OXOCAL] 3.1.4.7.2.2: the attendee's copy is Tentative "unless ... PidLidIntendedBusyStatus is
olFree"; [MS-ASCAL] BusyStatus 0 is Free, 1 Tentative.
"""

from __future__ import annotations

from pyexchangeserver.content.imip import Party, build_vcalendar
from scenarios.devices import World

UID = "b14-m4-free"


def _invite(world: World, busy_status: int) -> str:
    return build_vcalendar(
        uid=UID,
        dtstamp="20260801T080000Z",
        dtstart="20260727T090000Z",
        dtend="20260727T100000Z",
        summary="Lunch and learn",
        organizer=Party(email="carol@remote.example", name="Carol"),
        attendees=[Party(email=world.address, name="Pat")],
        busy_status=busy_status,
    )


async def test_m4_the_iphone_shows_a_free_meeting_as_free(world: World) -> None:
    world.deliver_ical(_invite(world, 0), subject="Lunch and learn", sender="carol@remote.example")
    (event,) = await world.iphone.sync("Calendar")
    assert (event.get("BusyStatus"), event.get("ResponseType")) == ("0", "5")


async def test_m4_the_iphone_still_shows_a_busy_meeting_as_tentative(world: World) -> None:
    world.deliver_ical(_invite(world, 2), subject="Lunch and learn", sender="carol@remote.example")
    (event,) = await world.iphone.sync("Calendar")
    assert (event.get("BusyStatus"), event.get("ResponseType")) == ("1", "5")
