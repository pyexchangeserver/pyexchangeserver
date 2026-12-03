"""An invitee nobody has heard from reads "response unknown"; the answer carries its time.

Catalogue: Calendar, "Organizer sees attendee responses (accepted/declined)" and "Attendee responds
to an invitation". Owner call 2026-10-13, as Exchange serves it ([MS-ASCAL] 2.2.2.5; the Microsoft
suite's MSASCAL_S02_TC01 checks R568 and R570): on the meeting I ORGANIZE every invitee is
AttendeeStatus 0 on the phone and ResponseType Unknown on the Mac until they answer, then 3 /
Accept; on the invitation I RECEIVED the copy carries my own ResponseType and, once I have
answered, the time I did (AppointmentReplyTime) -- and not before.
"""

from __future__ import annotations

import re

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    SECOND_ADDRESS,
    World,
    eas_attendees,
    ews_attendees,
    meeting,
)

START, END = "20260727T090000Z", "20260727T100000Z"
COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")


async def test_c15_a_fresh_invitation_reads_unknown_then_accepted(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[SECOND_ADDRESS], busy="0")
    )

    # The organizer's phone (a fresh download) and Mac: nobody has answered.
    (event,) = (await world_ab.iphone.resync("Calendar")).added
    assert eas_attendees(event) == {SECOND_ADDRESS: ("1", "0")}  # required, response unknown
    assert (event.get("MeetingStatus"), event.get("ResponseType")) == ("1", "1")
    assert event.get("BusyStatus") == "0"  # the organizer's own free/busy is the phone's
    assert event.get("AppointmentReplyTime") is None  # the organizer answers nothing
    on_the_mac = await world_ab.mac.item("calendar", "Planning")
    assert ews_attendees(on_the_mac) == {"RequiredAttendees": {SECOND_ADDRESS: "Unknown"}}
    assert on_the_mac.node.findall(f".//{{{NS_T}}}LastResponseTime") == []  # Unknown: no answer

    # user-b accepts on their Mac: both organizer devices read Accept / 3.
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")
    (accepted,) = await other.ews.accept_item(request.item_id)
    assert accepted.get("ResponseClass") == "Success"
    (changed,) = (await world_ab.iphone.sync("Calendar")).changed
    assert eas_attendees(changed) == {SECOND_ADDRESS: ("1", "3")}
    assert ews_attendees(await world_ab.mac.item("calendar", "Planning")) == {
        "RequiredAttendees": {SECOND_ADDRESS: "Accept"}
    }


async def test_c15_a_late_invitee_and_a_reschedule_after_an_unknown(world_ab: World) -> None:
    """Unknown is not "asked again": a reschedule moves only invitees to 5 (NoResponseReceived)
    and a later-added invitee stays unknown."""
    server_id = await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[SECOND_ADDRESS])
    )
    other = world_ab.others[SECOND_ADDRESS]
    await other.ews.accept_item((await other.item("inbox", "Planning")).item_id)
    newcomer = "nina@gmail.example"

    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "Planning",
            "20260728T090000Z",
            "20260728T100000Z",
            attendees=[SECOND_ADDRESS, newcomer],
        ),
    )

    (event,) = (await world_ab.iphone.resync("Calendar")).added
    assert eas_attendees(event) == {SECOND_ADDRESS: ("1", "5"), newcomer: ("1", "0")}
    assert ews_attendees(await world_ab.mac.item("calendar", "Planning")) == {
        "RequiredAttendees": {SECOND_ADDRESS: "NoResponseReceived", newcomer: "Unknown"}
    }


async def test_c15_the_invitation_i_received_carries_my_answer_and_its_time(world: World) -> None:
    world.deliver_request(uid="c15-reply-time", summary="Design review", location="Boardroom")
    (request,) = await world.iphone.sync("Inbox")
    (copy,) = await world.iphone.sync("Calendar")
    # Not answered yet: ResponseType 5 and NO AppointmentReplyTime, no attendee statuses.
    assert (copy.get("MeetingStatus"), copy.get("ResponseType")) == ("3", "5")
    assert copy.get("AppointmentReplyTime") is None

    answer = await world.iphone.respond(request.server_id, 1)
    assert answer["Status"] == "1"
    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    assert event.get("ResponseType") == "3"
    replied = event.get("AppointmentReplyTime")
    assert replied is not None and COMPACT_UTC.fullmatch(replied)

    # The phone edits its own copy (the Microsoft suite changes the Location): the time stays.
    await world.iphone.change(
        "Calendar",
        copy.server_id,
        meeting("Design review", "20260727T090000Z", "20260727T100000Z", location="Cafe"),
    )
    (event,) = (await world.iphone.resync("Calendar")).added
    assert event.get("AppointmentReplyTime") == replied and event.get("ResponseType") == "3"

    # An update that leaves the time alone keeps my answer and when I gave it...
    world.deliver_request(
        uid="c15-reply-time", summary="Design review", location="Room 4", sequence=1
    )
    (event,) = (await world.iphone.resync("Calendar")).added
    assert event.get("DisplayName") == "Room 4"
    assert event.get("AppointmentReplyTime") == replied and event.get("ResponseType") == "3"

    # ...a reschedule voids both.
    world.deliver_request(
        uid="c15-reply-time",
        summary="Design review",
        start="20260728T090000Z",
        end="20260728T100000Z",
        sequence=2,
    )
    (event,) = (await world.iphone.resync("Calendar")).added
    assert event.get("ResponseType") == "5" and event.get("AppointmentReplyTime") is None


async def test_c15_the_attendees_own_copy_serves_no_attendee_statuses(world: World) -> None:
    """A received invitation lists no AttendeeStatus: only the organizer's copy tracks answers."""
    world.deliver_request(uid="c15-own-copy", summary="Design review")
    await world.iphone.sync("Inbox")
    (copy,) = await world.iphone.sync("Calendar")
    assert all(status is None for _kind, status in eas_attendees(copy).values())
    on_the_mac = await world.mac.item("calendar", "Design review")
    assert all(v is None for group in ews_attendees(on_the_mac).values() for v in group.values())
