"""An answered meeting request leaves the Inbox.

Catalogue: Calendar, "Attendee: external invite -> Inbox + tentative event; Accept / Maybe / Decline
on iPhone and Mac" -> "REPLY delivered; status; request leaves Inbox". Exchange removes the request
message once the user has answered it. This server only marked it read, so on both the iPhone and
the Mac the invitation stayed in the Inbox next to an event that had already been answered. Now
Accept, Maybe and Decline each move it to Deleted Items (recoverable), on either protocol; the
REPLY still reaches the organizer and the answer is on the calendar.

The iPhone's Calendar app answers on the EVENT, not on the request email: that is the same
answer to the same meeting, so the invitation(s) waiting in the Inbox for it leave the Inbox too --
unless the answer is for one occurrence only, which leaves the series' invitation unanswered.
"""

from __future__ import annotations

import pytest

from scenarios.devices import SECOND_ADDRESS, World, meeting

UID = "c16-design-review"
ACCEPT, TENTATIVE, DECLINE = 1, 2, 3


@pytest.mark.parametrize(
    ("answer", "partstat"), [(ACCEPT, "ACCEPTED"), (TENTATIVE, "TENTATIVE"), (DECLINE, "DECLINED")]
)
async def test_c16_the_iphone_answering_moves_the_request_out_of_the_inbox(
    world: World, answer: int, partstat: str
) -> None:
    world.deliver_request(uid=UID)
    (request,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    result = await world.iphone.respond(request.server_id, answer)
    assert result["Status"] == "1"

    inbox = await world.iphone.sync("Inbox")  # the phone is told the request is gone...
    assert inbox.deleted == [request.server_id]
    assert world.iphone.view("Inbox") == []
    (moved,) = await world.iphone.sync("Deleted Items")  # ...and where it went
    assert moved.subject == "Design review"
    assert moved.get("Read") == "1"
    # The organizer is still told, and the Mac sees the same Inbox.
    reply = world.relayed()[-1]
    assert (reply.method, f"PARTSTAT={partstat}" in reply.line("ATTENDEE")) == ("REPLY", True)
    assert await world.mac.items("inbox") == []
    (in_trash,) = await world.mac.items("deleteditems")
    assert in_trash.item_class == "IPM.Schedule.Meeting.Request" and in_trash.is_read


async def test_c16_the_answer_is_on_the_calendar_whichever_way_it_was_given(world: World) -> None:
    world.deliver_request(uid=UID)
    (request,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")
    await world.iphone.respond(request.server_id, ACCEPT)

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert (changed.get("ResponseType"), changed.get("BusyStatus")) == ("3", "2")
    # A change of mind is made from the event (or, as iOS retries do, with the same request id).
    again = await world.iphone.respond(request.server_id, TENTATIVE)
    assert again["Status"] == "1" and again["CalendarId"] == changed.server_id
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.get("ResponseType") == "2"


async def test_c16_the_mac_answering_moves_the_request_out_of_the_inbox(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting("Planning", "20260727T090000Z", "20260727T100000Z", attendees=[SECOND_ADDRESS]),
    )
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")

    for verb, call in (("accept", other.ews.accept_item(request.item_id)),):
        messages = await call
        assert messages[0].get("ResponseClass") == "Success", verb

    assert await other.items("inbox") == []
    (in_trash,) = await other.items("deleteditems")
    assert in_trash.item_id == request.item_id  # same message, recoverable, same id
    assert in_trash.item_class == "IPM.Schedule.Meeting.Request"
    assert len(await other.items("calendar")) == 1  # the accepted event is on their calendar


async def test_c16_declining_on_the_mac_also_clears_the_inbox(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting("Planning", "20260727T090000Z", "20260727T100000Z", attendees=[SECOND_ADDRESS]),
    )
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")

    messages = await other.ews.decline_item(request.item_id)

    assert messages[0].get("ResponseClass") == "Success"
    assert await other.items("inbox") == []
    assert [i.item_class for i in await other.items("deleteditems")] == [
        "IPM.Schedule.Meeting.Request"
    ]
    assert await other.items("calendar") == []  # declined: no event


# -- answered from the event rather than the request email ------------------------------


@pytest.mark.parametrize(
    ("answer", "partstat"), [(ACCEPT, "ACCEPTED"), (TENTATIVE, "TENTATIVE"), (DECLINE, "DECLINED")]
)
async def test_c16_answering_from_the_calendar_app_clears_the_inbox_too(
    world: World, answer: int, partstat: str
) -> None:
    world.deliver_request(uid=UID)
    (request,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")

    result = await world.iphone.respond(event.server_id, answer, folder="Calendar")
    assert result["Status"] == "1"

    inbox = await world.iphone.sync("Inbox")  # the invitation is gone from the phone's Inbox...
    assert inbox.deleted == [request.server_id]
    (moved,) = await world.iphone.sync("Deleted Items")  # ...recoverably, and read
    assert moved.subject == "Design review" and moved.get("Read") == "1"
    reply = world.relayed()[-1]
    assert (reply.method, f"PARTSTAT={partstat}" in reply.line("ATTENDEE")) == ("REPLY", True)
    assert await world.mac.items("inbox") == []  # and the Mac's Inbox agrees


async def test_c16_the_update_is_retired_with_the_original_invitation(world: World) -> None:
    world.deliver_request(uid=UID)
    world.deliver_request(uid=UID, sequence=1, location="Room 4")  # the organizer's update
    world.deliver_request(uid="c16-other", summary="Something else")
    requests = await world.iphone.sync("Inbox")
    # The update replaced the original in the Inbox when it arrived (Exchange's
    # RemoveOldMeetingMessages), so the phone is waiting on the update and the other meeting.
    assert len(requests.added) == 2
    calendar = await world.iphone.sync("Calendar")
    (event,) = [e for e in calendar.added if e.subject == "Design review"]

    await world.iphone.respond(event.server_id, ACCEPT, folder="Calendar")

    # Both messages about this meeting are out; the other meeting's invitation is still waiting.
    assert [i.subject for i in await world.mac.items("inbox")] == ["Something else"]
    assert len(await world.mac.items("deleteditems")) == 2


async def test_c16_answering_one_occurrence_leaves_the_invitation_unanswered(world: World) -> None:
    world.deliver_request(
        uid="c16-weekly",
        summary="Weekly sync",
        start="20260713T090000Z",
        end="20260713T093000Z",
        rrule="FREQ=WEEKLY;BYDAY=MO",
    )
    await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")

    answer = await world.iphone.respond(
        event.server_id, ACCEPT, folder="Calendar", instance_id="2026-07-27T09:00:00.000Z"
    )

    assert answer["Status"] == "1"
    assert len(await world.mac.items("inbox")) == 1  # the series is still waiting for its answer
    assert await world.mac.items("deleteditems") == []

    await world.iphone.respond(event.server_id, ACCEPT, folder="Calendar")  # the series itself
    assert await world.mac.items("inbox") == []
    assert len(await world.mac.items("deleteditems")) == 1


async def test_c16_the_mac_answering_from_the_event_clears_the_inbox(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting("Planning", "20260727T090000Z", "20260727T100000Z", attendees=[SECOND_ADDRESS]),
    )
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")
    event = await other.item("calendar", "Planning")  # Outlook / Calendar answer on the event

    messages = await other.ews.accept_item(event.item_id)

    assert messages[0].get("ResponseClass") == "Success"
    assert await other.items("inbox") == []
    (in_trash,) = await other.items("deleteditems")
    assert in_trash.item_id == request.item_id and in_trash.item_class.endswith("Meeting.Request")
    assert len(await other.items("calendar")) == 1  # the accepted event stays
