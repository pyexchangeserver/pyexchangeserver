"""A re-sent invitation keeps my response.

Catalogue: Calendar, "Re-sent identical invite keeps my response" -> "ResponseType unchanged".
Calendar servers re-send invitations all the time (a forwarded copy, a retry, a Google "update" that
changed nothing the attendee sees). Delivery used to rebuild the attendee's calendar copy from
scratch every time, so an accepted meeting went back to NotResponded / Tentative. Now the iMIP
SEQUENCE decides (RFC 5546 §2.1.4): an older one is outdated and ignored, an equal or newer one
that does not move the meeting keeps the attendee's answer, and only a MOVED meeting (a new time or
pattern) asks again.
"""

from __future__ import annotations

from scenarios.devices import EasItem, World

UID = "c19-design-review"
ACCEPTED, NOT_RESPONDED = "3", "5"
BUSY, TENTATIVE = "2", "1"


async def _accepted(world: World, *, location: str = "") -> str:
    """Deliver the invitation, let the phone download it, and accept it on the phone."""
    world.deliver_request(uid=UID, location=location)
    (request,) = await world.iphone.sync("Inbox")
    (appointment,) = await world.iphone.sync("Calendar")
    assert (appointment.get("ResponseType"), appointment.get("BusyStatus")) == (
        NOT_RESPONDED,
        TENTATIVE,
    )
    answer = await world.iphone.respond(request.server_id, 1)
    assert answer["Status"] == "1" and answer["CalendarId"] == appointment.server_id
    return appointment.server_id


async def _appointment(world: World) -> EasItem:
    """The meeting as the phone holds it after a fresh look at the Calendar."""
    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    return event


async def test_c19_an_identical_resend_keeps_my_answer(world: World) -> None:
    await _accepted(world, location="Boardroom")
    await world.iphone.sync("Calendar")  # take in the accept

    world.deliver_request(uid=UID, location="Boardroom")  # byte-for-byte the same invitation
    world.deliver_request(uid=UID, location="Boardroom")

    changes = await world.iphone.sync("Calendar")
    assert changes.changed == [] and changes.added == []  # nothing for the phone to redownload
    event = await _appointment(world)
    assert (event.get("ResponseType"), event.get("BusyStatus")) == (ACCEPTED, BUSY)
    # The mail itself is filed each time (the answered one now sits in Deleted Items).
    held = len(await world.mac.items("inbox")) + len(await world.mac.items("deleteditems"))
    assert held == 3


async def test_c19_an_update_that_keeps_the_time_keeps_my_answer(world: World) -> None:
    await _accepted(world, location="Boardroom")
    world.deliver_request(uid=UID, location="Room 4", description="Agenda", sequence=1)

    event = await _appointment(world)
    assert (event.get("ResponseType"), event.get("BusyStatus")) == (ACCEPTED, BUSY)
    assert event.get("DisplayName") == "Room 4"  # but the new place did arrive
    assert event.get("StartTime") == "20260727T090000Z"


async def test_c19_a_reschedule_asks_again(world: World) -> None:
    await _accepted(world)
    world.deliver_request(uid=UID, start="20260728T130000Z", end="20260728T140000Z", sequence=1)

    event = await _appointment(world)
    assert event.get("StartTime") == "20260728T130000Z"
    assert (event.get("ResponseType"), event.get("BusyStatus")) == (NOT_RESPONDED, TENTATIVE)


async def test_c19_a_late_older_invitation_is_outdated(world: World) -> None:
    await _accepted(world)
    world.deliver_request(uid=UID, start="20260728T130000Z", end="20260728T140000Z", sequence=2)
    await world.iphone.sync("Calendar")

    # The first invitation arrives AGAIN, after the reschedule: it must not roll the meeting back.
    world.deliver_request(uid=UID, sequence=0)

    changes = await world.iphone.sync("Calendar")
    assert changes.changed == []
    event = await _appointment(world)
    assert event.get("StartTime") == "20260728T130000Z"
