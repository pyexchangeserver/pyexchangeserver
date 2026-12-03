"""The phone and the Mac mail no REPLY to an organizer who asked for none.

[MS-OXOCAL] 3.1.4.8.4 ("SHOULD NOT send a Meeting Response object if ... PidTagResponseRequested
... is set to FALSE"), [MS-OXCICAL] 2.1.3.1.1.20.2.5 (RSVP; ``X-MICROSOFT-ISRESPONSEREQUESTED``
is Outlook's own flag for it). The paths: an iPhone's MeetingResponse with or without
``SendResponse`` and from the calendar copy, an answer to one occurrence, and the Mac's
AcceptItem / DeclineItem naming the request message or the event. The local answer is unchanged.
"""

from __future__ import annotations

from pyexchangeserver.content.imip import Party, build_vcalendar
from scenarios.devices import World

UID = "b15-f2-no-reply"
ORGANIZER = "carol@remote.example"


def _invite(
    world: World,
    *,
    uid: str = UID,
    response_requested: bool = True,
    outlook_flag: str | None = None,
    rrule: str | None = None,
    recurrence_id: str | None = None,
    start: str = "20261102T100000Z",
    end: str = "20261102T110000Z",
) -> str:
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20261101T080000Z",
        dtstart=start,
        dtend=end,
        summary="Town hall",
        organizer=Party(email=ORGANIZER, name="Carol"),
        attendees=[Party(email=world.address, name="Pat")],
        response_requested=response_requested,
        rrule=rrule,
        recurrence_id=recurrence_id,
    )
    if outlook_flag is not None:
        vcalendar = vcalendar.replace(
            "END:VEVENT", f"X-MICROSOFT-ISRESPONSEREQUESTED:{outlook_flag}\r\nEND:VEVENT"
        )
    return vcalendar


def _deliver(world: World, vcalendar: str) -> None:
    world.deliver_ical(vcalendar, subject="Town hall", sender=ORGANIZER, sender_name="Carol")


def _replies(world: World) -> list[str]:
    return [m.method for m in world.relayed()]


async def test_f2_an_iphone_accept_mails_nothing_when_no_answer_is_wanted(world: World) -> None:
    _deliver(world, _invite(world, response_requested=False))
    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    result = await world.iphone.respond(mail.server_id, 1)

    assert result["Status"] == "1"
    assert _replies(world) == []
    (event,) = (await world.iphone.sync("Calendar")).changed
    assert event.get("ResponseType") == "3"  # the local answer stands
    assert (await world.iphone.sync("Inbox")).deleted == [mail.server_id]


async def test_f2_send_response_does_not_override_the_organizers_wish(world: World) -> None:
    """[MS-ASCMD] 2.2.3.163 has SendResponse mean "send the organizer an email"; the organizer who
    asked for no answers is spared it all the same ([MS-OXOCAL] 3.1.4.8.4)."""
    _deliver(world, _invite(world, response_requested=False))
    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")
    eas = world.iphone.eas

    response = await eas.meeting_response(
        world.iphone.folder_id("Inbox"), mail.server_id, 1, send_response=True
    )

    assert response.find("Result") is not None
    assert _replies(world) == []


async def test_f2_an_iphone_decline_from_the_calendar_copy_mails_nothing(world: World) -> None:
    _deliver(world, _invite(world, response_requested=False))
    await world.iphone.sync("Inbox")
    (event,) = (await world.iphone.sync("Calendar")).added

    result = await world.iphone.respond(event.server_id, 3, folder="Calendar")

    assert result["Status"] == "1"
    assert _replies(world) == []
    assert (await world.iphone.sync("Inbox")).deleted  # the invitation left with the answer


async def test_f2_an_iphone_answer_to_one_occurrence_mails_nothing(world: World) -> None:
    _deliver(world, _invite(world, response_requested=False, rrule="FREQ=DAILY;COUNT=4"))
    await world.iphone.sync("Inbox")
    (event,) = (await world.iphone.sync("Calendar")).added

    result = await world.iphone.respond(
        event.server_id, 3, folder="Calendar", instance_id="2026-11-03T10:00:00.000Z"
    )

    assert result["Status"] == "1"
    assert _replies(world) == []


async def test_f2_an_iphone_accept_still_mails_when_an_answer_is_wanted(world: World) -> None:
    _deliver(world, _invite(world, response_requested=True))
    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    await world.iphone.respond(mail.server_id, 1)

    assert _replies(world) == ["REPLY"]


async def test_f2_outlooks_own_flag_decides(world: World) -> None:
    """An Outlook request says ``X-MICROSOFT-ISRESPONSEREQUESTED:FALSE`` whatever its ATTENDEE
    lines carry; it is the authoritative flag ([MS-OXCICAL])."""
    _deliver(world, _invite(world, uid="o-none", outlook_flag="FALSE"))
    _deliver(world, _invite(world, uid="o-some", outlook_flag="TRUE", response_requested=False))
    inbox = (await world.iphone.sync("Inbox")).added
    assert len(inbox) == 2
    await world.iphone.sync("Calendar")
    by_flag = {m.get("ResponseRequested"): m for m in inbox}
    assert set(by_flag) == {"0", "1"}

    await world.iphone.respond(by_flag["0"].server_id, 1)
    assert _replies(world) == []
    await world.iphone.respond(by_flag["1"].server_id, 1)
    assert _replies(world) == ["REPLY"]


async def test_f2_the_mac_answers_the_request_without_mailing(world: World) -> None:
    _deliver(world, _invite(world, response_requested=False))
    (request,) = await world.mac.items("inbox")

    (declined,) = await world.mac.ews.decline_item(request.item_id)

    assert declined.get("ResponseClass") == "Success"
    assert _replies(world) == []
    assert await world.mac.items("inbox") == []
    assert [i.item_class for i in await world.mac.items("sentitems")] == [
        "IPM.Schedule.Meeting.Resp.Neg"
    ]  # (the copy the SendAndSaveCopy disposition asks for)


async def test_f2_the_mac_answers_from_the_event_without_mailing(world: World) -> None:
    _deliver(world, _invite(world, response_requested=False))
    (event,) = await world.mac.items("calendar")

    (accepted,) = await world.mac.ews.accept_item(event.item_id)

    assert accepted.get("ResponseClass") == "Success"
    assert _replies(world) == []
    (mine,) = await world.mac.items("calendar")
    assert mine.fields.get("MyResponseType") == "Accept"


async def test_f2_the_mac_still_mails_when_an_answer_is_wanted(world: World) -> None:
    _deliver(world, _invite(world, response_requested=True))
    (request,) = await world.mac.items("inbox")

    await world.mac.ews.accept_item(request.item_id)

    assert _replies(world) == ["REPLY"]
