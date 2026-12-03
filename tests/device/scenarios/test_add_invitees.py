""" "Add Invitees" on an event that already exists.

Catalogue: Calendar, "Organizer: invite local (user-b) + external (Gmail) attendees". On the iPhone
an event is created alone and invitees are added LATER: an ordinary Change that now lists
attendees. That Change used to be stored and mailed to nobody -- the event stayed a personal
appointment and the guests never heard of it. Now a plain appointment that gains attendees becomes
its owner's meeting (organizer, UID, MeetingStatus 1) and the REQUEST goes out as if it had been
created with them; an attendee's copy of someone else's meeting and a cancelled meeting are never
promoted.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import DEFAULT_ADDRESS, SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"


def _event(*attendees: str, location: str = "Park") -> Element:
    return meeting("Offsite", START, END, attendees=attendees, location=location)


async def test_c13_adding_invitees_to_a_plain_event_invites_them(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _event())
    assert world_ab.relayed() == [] and world_ab.inbox(SECOND_ADDRESS) == []  # personal so far
    assert (await world_ab.mac.item("calendar", "Offsite")).fields["IsMeeting"] == "false"

    await world_ab.iphone.change("Calendar", server_id, _event(SECOND_ADDRESS, GMAIL))

    (to_gmail,) = world_ab.relayed()
    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    for invite in (to_gmail, to_b):
        assert (invite.method, invite.sequence) == ("REQUEST", 0)
        assert invite.attendees() == [SECOND_ADDRESS, GMAIL]
        assert f"mailto:{DEFAULT_ADDRESS}" in invite.line("ORGANIZER")
        assert "LOCATION:Park" in invite.ical
    assert to_gmail.to == [GMAIL]
    mine = await world_ab.mac.item("calendar", "Offsite")
    assert mine.fields["IsMeeting"] == "true" and mine.fields["MeetingRequestWasSent"] == "true"
    pyx_b = await world_ab.others[SECOND_ADDRESS].item("calendar", "Offsite")
    assert pyx_b.fields["UID"] == mine.fields["UID"]  # the same meeting on their calendar


async def test_c13_once_a_meeting_it_is_updated_like_one(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _event())
    await world_ab.iphone.change("Calendar", server_id, _event(GMAIL))

    await world_ab.iphone.change("Calendar", server_id, _event(GMAIL, location="Lake"))

    assert [(m.method, m.sequence) for m in world_ab.relayed()] == [("REQUEST", 0), ("REQUEST", 1)]
    assert "LOCATION:Lake" in world_ab.relayed()[1].ical
    await world_ab.iphone.delete("Calendar", server_id)
    assert world_ab.relayed()[-1].method == "CANCEL"


async def test_c13_an_unrelated_edit_of_a_plain_event_mails_nobody(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _event())
    await world_ab.iphone.change("Calendar", server_id, _event(location="Lake"))
    assert world_ab.relayed() == [] and world_ab.inbox(SECOND_ADDRESS) == []


async def test_c13_listing_only_yourself_does_not_make_a_meeting(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _event())
    await world_ab.iphone.change("Calendar", server_id, _event(DEFAULT_ADDRESS))
    assert world_ab.relayed() == [] and world_ab.inbox(DEFAULT_ADDRESS) == []
    assert (await world_ab.mac.item("calendar", "Offsite")).fields["IsMeeting"] == "false"


async def test_c13_an_invitation_you_received_is_never_promoted(world: World) -> None:
    world.deliver_request(uid="c13-theirs", summary="Their meeting")
    await world.iphone.sync("Inbox")
    (copy,) = await world.iphone.sync("Calendar")
    assert copy.get("MeetingStatus") == "3"

    # The phone edits the placed copy and lists guests of its own.
    await world.iphone.change(
        "Calendar",
        copy.server_id,
        meeting("Their meeting", START, END, attendees=[GMAIL], location="Zoom"),
    )

    assert world.relayed() == []  # nobody is invited on the organizer's behalf
    theirs = await world.mac.item("calendar", "Their meeting")
    assert theirs.fields["IsMeeting"] == "true"
    assert theirs.fields["UID"] == "c13-theirs"  # still THEIR meeting (we are an attendee)


async def test_c13_a_cancelled_meeting_is_never_promoted_again(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _event(SECOND_ADDRESS))
    on_the_mac = await world_ab.mac.item("calendar", "Offsite")
    messages = await world_ab.mac.ews.cancel_calendar_item(on_the_mac.item_id)
    assert messages[0].get("ResponseClass") == "Success"
    queued = len(world_ab.inbox(SECOND_ADDRESS))  # the REQUEST and the CANCEL

    await world_ab.iphone.change("Calendar", server_id, _event(SECOND_ADDRESS, GMAIL))

    assert world_ab.relayed() == []  # Gmail is not invited to a cancelled meeting
    assert len(world_ab.inbox(SECOND_ADDRESS)) == queued
