"""An organizer who asked for no answers leaves the iPhone a copy that asks for none.

[MS-OXOCAL] 3.1.4.7.2.2: the attendee's Meeting object is created by copying the Meeting Request's
properties onto it, PidTagResponseRequested (2.2.1.36) included. [MS-ASCAL] ``ResponseRequested``
rides on the Calendar item and [MS-ASEMAIL] ``ResponseRequested`` on the email:MeetingRequest; both
said "asked" for every meeting the copy was placed from, whatever the organizer sent
(MS-OXWSMTGS R737 on the EWS side).
"""

from __future__ import annotations

from pyexchangeserver.content.imip import Party, build_vcalendar
from scenarios.devices import SECOND_ADDRESS, World

UID = "b14-m1-response-requested"


def _invite(world: World, *, response_requested: bool) -> str:
    return build_vcalendar(
        uid=UID,
        dtstamp="20260801T080000Z",
        dtstart="20260727T090000Z",
        dtend="20260727T100000Z",
        summary="Town hall",
        organizer=Party(email="carol@remote.example", name="Carol"),
        attendees=[Party(email=world.address, name="Pat")],
        response_requested=response_requested,
    )


async def test_m1_the_iphone_sees_that_no_answer_is_wanted(world: World) -> None:
    world.deliver_ical(
        _invite(world, response_requested=False), subject="Town hall", sender="carol@remote.example"
    )
    (mail,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")
    assert mail.get("ResponseRequested") == "0"
    assert event.get("ResponseRequested") == "0"


async def test_m1_the_iphone_sees_that_an_answer_is_wanted(world: World) -> None:
    world.deliver_ical(
        _invite(world, response_requested=True), subject="Town hall", sender="carol@remote.example"
    )
    (mail,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")
    assert mail.get("ResponseRequested") == "1"
    assert event.get("ResponseRequested") == "1"


async def test_m1_a_mac_organizer_who_asked_for_none_reaches_the_iphone(world_ab: World) -> None:
    """The local fan-out path: user-b's Mac sends (EWS), the phone of user-a receives (EAS)."""
    other = world_ab.others[SECOND_ADDRESS]
    response = await other.ews.call(
        '<m:CreateItem SendMeetingInvitations="SendOnlyToAll"><m:Items><t:CalendarItem>'
        "<t:Subject>Town hall</t:Subject><t:Start>2026-07-27T09:00:00Z</t:Start>"
        "<t:End>2026-07-27T10:00:00Z</t:End>"
        "<t:IsResponseRequested>false</t:IsResponseRequested>"
        "<t:RequiredAttendees><t:Attendee><t:Mailbox>"
        f"<t:EmailAddress>{world_ab.address}</t:EmailAddress>"
        "</t:Mailbox></t:Attendee></t:RequiredAttendees>"
        "</t:CalendarItem></m:Items></m:CreateItem>"
    )
    assert "Success" in {e.get("ResponseClass") for e in response.iter() if e.get("ResponseClass")}
    (mail,) = await world_ab.iphone.sync("Inbox")
    (event,) = await world_ab.iphone.sync("Calendar")
    assert mail.get("ResponseRequested") == "0"
    assert event.get("ResponseRequested") == "0"
