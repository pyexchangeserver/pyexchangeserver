"""From the Mac: add, move and remove invitees with UpdateItem.

Catalogue: Calendar, "Organizer: reschedule / add + remove attendee / cancel" from macOS
Calendar. An UpdateItem naming t:RequiredAttendees / t:OptionalAttendees / t:Resources used to
fail the whole change (they were not in the write table). Now each SetItemField replaces ONE
attendee list; the organizer's send mails the current attendees an updated REQUEST and whoever the
edit removed a CANCEL of their own. A local mailbox (user-b) and a remote one (Gmail) stand in for
the two delivery paths.
"""

from __future__ import annotations

import pytest

from scenarios.devices import (
    SECOND_ADDRESS,
    World,
    delete_field,
    eas_attendees,
    ews_attendees,
    mac_update,
    mac_update_ok,
    set_field,
)

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
SEND = "SendToAllAndSaveCopy"


def _attendees(tag: str, *addresses: str) -> str:
    boxes = "".join(
        f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
        for a in addresses
    )
    return f"<t:{tag}>{boxes}</t:{tag}>"


def _set(tag: str, *addresses: str) -> str:
    return set_field(f"calendar:{tag}", _attendees(tag, *addresses), element="CalendarItem")


async def _create_meeting(world: World, *required: str, send: str = SEND) -> None:
    (message,) = await world.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=list(required),
        send_meeting_invitations=send,
    )
    assert message.get("ResponseClass") == "Success"


async def test_c13_adding_an_attendee_sends_them_the_request(world_ab: World) -> None:
    await _create_meeting(world_ab, GMAIL)
    meeting = await world_ab.mac.item("calendar", "Planning")

    await mac_update_ok(
        world_ab.mac, meeting, _set("RequiredAttendees", GMAIL, SECOND_ADDRESS), send=SEND
    )

    assert [(m.method, m.sequence) for m in world_ab.inbox(SECOND_ADDRESS)] == [("REQUEST", 1)]
    assert (world_ab.relayed()[-1].method, world_ab.relayed()[-1].to) == ("REQUEST", [GMAIL])
    after = await world_ab.mac.item("calendar", "Planning")
    assert sorted(ews_attendees(after)["RequiredAttendees"]) == sorted([GMAIL, SECOND_ADDRESS])
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert sorted(eas_attendees(phone)) == sorted([GMAIL, SECOND_ADDRESS])


async def test_c13_removing_an_attendee_cancels_just_theirs(world_ab: World) -> None:
    await _create_meeting(world_ab, GMAIL, SECOND_ADDRESS)
    meeting = await world_ab.mac.item("calendar", "Planning")

    await mac_update_ok(world_ab.mac, meeting, _set("RequiredAttendees", SECOND_ADDRESS), send=SEND)

    assert [m.method for m in world_ab.received(SECOND_ADDRESS)] == ["REQUEST", "REQUEST"]
    cancel = world_ab.relayed()[-1]
    assert (cancel.method, cancel.to, cancel.attendees()) == ("CANCEL", [GMAIL], [GMAIL])
    assert "STATUS:CANCELLED" in cancel.ical and cancel.sequence == 1


async def test_c13_without_a_send_nobody_is_mailed(world_ab: World) -> None:
    await _create_meeting(world_ab, GMAIL)
    meeting = await world_ab.mac.item("calendar", "Planning")

    await mac_update_ok(world_ab.mac, meeting, _set("RequiredAttendees", SECOND_ADDRESS))

    assert len(world_ab.relayed()) == 1 and world_ab.inbox(SECOND_ADDRESS) == []
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert list(eas_attendees(phone)) == [SECOND_ADDRESS]


async def test_c13_optional_attendees_and_emptying_a_list(world_ab: World) -> None:
    await _create_meeting(world_ab, GMAIL)
    meeting = await world_ab.mac.item("calendar", "Planning")

    await mac_update_ok(world_ab.mac, meeting, _set("OptionalAttendees", SECOND_ADDRESS), send=SEND)

    after = await world_ab.mac.item("calendar", "Planning")
    assert list(ews_attendees(after)["OptionalAttendees"]) == [SECOND_ADDRESS]
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "REQUEST"
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert eas_attendees(phone)[SECOND_ADDRESS][0] == "2"  # AttendeeType: optional

    await mac_update_ok(
        world_ab.mac, meeting, delete_field("calendar:OptionalAttendees"), send=SEND
    )
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "CANCEL"
    assert "OptionalAttendees" not in ews_attendees(await world_ab.mac.item("calendar", "Planning"))


async def test_c13_an_attendee_who_stays_keeps_their_answer(world_ab: World) -> None:
    await _create_meeting(world_ab, GMAIL)
    uid = world_ab.relayed()[0].line("UID:").removeprefix("UID:")
    world_ab.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED")
    meeting = await world_ab.mac.item("calendar", "Planning")
    assert ews_attendees(meeting)["RequiredAttendees"] == {GMAIL: "Accept"}

    await mac_update_ok(world_ab.mac, meeting, _set("RequiredAttendees", GMAIL, PAT), send=SEND)

    after = await world_ab.mac.item("calendar", "Planning")
    assert ews_attendees(after)["RequiredAttendees"] == {GMAIL: "Accept", PAT: "Unknown"}


async def test_c13_adding_invitees_to_a_personal_event_makes_it_a_meeting(world_ab: World) -> None:
    await _create_meeting(world_ab, send="SendToNone")  # a personal appointment
    event = await world_ab.mac.item("calendar", "Planning")
    assert event.fields["IsMeeting"] == "false"

    await mac_update_ok(world_ab.mac, event, _set("RequiredAttendees", SECOND_ADDRESS), send=SEND)

    meeting = await world_ab.mac.item("calendar", "Planning")
    assert meeting.fields["IsMeeting"] == "true"
    assert [m.method for m in world_ab.inbox(SECOND_ADDRESS)] == ["REQUEST"]


async def test_c13_attendees_are_kept_on_a_personal_event_without_a_send(
    world_ab: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The guests of a meeting saved without a send are kept (a meeting not sent
    yet -- they used to be left out, so the later send invited nobody); nobody is mailed until a
    send value says so."""
    await _create_meeting(world_ab, send="SendToNone")
    event = await world_ab.mac.item("calendar", "Planning")

    message = await mac_update(world_ab.mac, event, _set("RequiredAttendees", SECOND_ADDRESS))

    assert message.get("ResponseClass") == "Success"
    assert world_ab.inbox(SECOND_ADDRESS) == []
    assert "left out the attendee lists" not in caplog.text
    saved = await world_ab.mac.item("calendar", "Planning")
    # a meeting saved and not sent (set2-02): the owner's meeting, so an invitee nobody has heard
    # from reads "Unknown" as on any organizer's copy -- it is no longer a personal appointment
    # (which serves no response), and the request has not gone out
    assert ews_attendees(saved) == {"RequiredAttendees": {SECOND_ADDRESS: "Unknown"}}
    assert (saved.fields["IsMeeting"], saved.fields["MeetingRequestWasSent"]) == ("true", "false")

    await mac_update_ok(
        world_ab.mac,
        event,
        set_field(
            "item:Subject", "<t:Subject>Planning (final)</t:Subject>", element="CalendarItem"
        ),
        send=SEND,
    )
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "REQUEST"
