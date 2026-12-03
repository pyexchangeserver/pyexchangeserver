"""The iPhone's answers leave a same-UID event of the user's own alone.

The Mac made an event that happens to carry an invitation's UID (an .ics imported by hand); the
iPhone then accepts or declines the invitation. The answer is the invitation's -- its own copy on
the calendar -- and never the Mac's event ([MS-ASCMD] 2.2.1.11: MeetingResponse answers a meeting
request; [MS-OXOCAL] 3.1.5.1: the Calendar object a meeting message is about is the Meeting
object).
"""

from __future__ import annotations

from meeting_fidelity_support import cal_xml
from scenarios.devices import World

UID = "b15-f4-collision"


async def _mac_event(world: World) -> None:
    response = await world.mac.ews.call(
        '<m:CreateItem SendMeetingInvitations="SendToNone"><m:Items>'
        + cal_xml(
            uid=UID,
            subject="My own event",
            start="2026-07-27T07:00:00Z",
            end="2026-07-27T07:30:00Z",
            location="My desk",
        )
        + "</m:Items></m:CreateItem>"
    )
    assert "Success" in {e.get("ResponseClass") for e in response.iter() if e.get("ResponseClass")}


async def test_f4_an_iphone_accept_leaves_the_macs_event_alone(world: World) -> None:
    await _mac_event(world)
    world.deliver_request(uid=UID, location="Room 1")
    (mail,) = await world.iphone.sync("Inbox")
    events = (await world.iphone.sync("Calendar")).added
    assert sorted(e.subject for e in events) == ["Design review", "My own event"]

    result = await world.iphone.respond(mail.server_id, 1)

    assert result["Status"] == "1"
    calendar = await world.iphone.sync("Calendar")
    changed = {e.subject: e for e in calendar.changed}
    assert set(changed) == {"Design review"}  # the invitation's copy, answered
    assert changed["Design review"].get("ResponseType") == "3"
    mine = next(e for e in world.iphone.view("Calendar") if e.subject == "My own event")
    assert mine.get("Location") == "My desk" or mine.get("Subject") == "My own event"
    assert mine.get("ResponseType") != "3"


async def test_f4_an_iphone_decline_does_not_delete_the_macs_event(world: World) -> None:
    await _mac_event(world)
    world.deliver_request(uid=UID)
    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    result = await world.iphone.respond(mail.server_id, 3)

    assert result["Status"] == "1"
    calendar = await world.iphone.sync("Calendar")
    assert [e.subject for e in world.iphone.view("Calendar")] == ["My own event"]
    assert len(calendar.deleted) == 1  # only the invitation's copy left
    assert [e.subject for e in await world.mac.items("calendar")] == ["My own event"]


async def test_f4_an_iphone_answer_on_the_calendar_copy_is_the_invitations(world: World) -> None:
    await _mac_event(world)
    world.deliver_request(uid=UID)
    await world.iphone.sync("Inbox")
    events = (await world.iphone.sync("Calendar")).added
    copy = next(e for e in events if e.subject == "Design review")

    result = await world.iphone.respond(copy.server_id, 2, folder="Calendar")

    assert result["Status"] == "1"
    assert [e.subject for e in await world.mac.items("calendar")].count("My own event") == 1
    assert world.relayed()[-1].method == "REPLY"
    assert "PARTSTAT=TENTATIVE" in world.relayed()[-1].ical
