"""Adding an invitee tells the new invitee and nobody else.

Catalogue: Calendar, "Organizer: reschedule / add + remove attendee / cancel" from macOS Calendar.
EWS UpdateItem's ``SendMeetingInvitationsOrCancellations`` says WHOM an organizer's edit is mailed
to ([MS-OXWSMTGS] §2.2.5.3). ``SendToChangedAndSaveCopy`` / ``SendOnlyToChanged`` -- "sent only to
attendees that were added and/or deleted because of the update" -- used to mail every attendee
anyway, so an invitee already holding the meeting (here, on their iPhone) was sent the whole
invitation again. Now, for an edit of the GUEST LIST:

* the invitee the Mac ADDS gets the REQUEST (and the meeting on their calendar),
* the invitee it REMOVES gets a CANCEL naming just them,
* an invitee who stays -- user-b, on an iPhone -- gets nothing new on their phone.

When the MEETING itself changes -- a reschedule, a rename, one occurrence -- every attendee is
affected, so the edit goes to everyone as with ``SendToAllAndSaveCopy`` (also when the same edit
adds or removes someone). We cannot prove which value macOS sends for a reschedule, and leaving
the attendees who stay on the old time would be silent data loss where mailing them is only noise.

user-a organizes (a Mac, and an iPhone showing the same calendar); user-b is invited first and reads
it on an iPhone; user-c is the invitee added later.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio

from scenarios.devices import (
    SECOND_ADDRESS,
    World,
    ews_attendees,
    mac_edit_occurrence,
    mac_update_ok,
    meeting,
    set_field,
    start_world,
)
from scenarios.mail_flows import add_iphone

THIRD_ADDRESS = "user-c@example.org"
CHANGED = "SendToChangedAndSaveCopy"
CHANGED_NO_COPY = "SendOnlyToChanged"
ALL = "SendToAllAndSaveCopy"


@pytest_asyncio.fixture
async def world_abc(tmp_path: Path) -> AsyncIterator[World]:
    """The organizer's world plus two more local people (user-b, user-c), each with a Mac."""
    async with start_world(tmp_path / "server", also=[SECOND_ADDRESS, THIRD_ADDRESS]) as ready:
        yield ready


def _required(*addresses: str) -> str:
    boxes = "".join(
        f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
        for a in addresses
    )
    return set_field(
        "calendar:RequiredAttendees",
        f"<t:RequiredAttendees>{boxes}</t:RequiredAttendees>",
        element="CalendarItem",
    )


def _move_to_tuesday() -> list[str]:
    return [
        set_field(
            "calendar:Start", "<t:Start>2026-07-28T09:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-07-28T10:00:00Z</t:End>", element="CalendarItem"),
    ]


async def _planning(world: World) -> None:
    """The Mac organizes "Planning" with user-b, whose iPhone then syncs the invitation."""
    (message,) = await world.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=[SECOND_ADDRESS],
        send_meeting_invitations=ALL,
    )
    assert message.get("ResponseClass") == "Success"


async def test_c13_adding_an_invitee_on_the_mac_invites_only_the_new_invitee(
    world_abc: World,
) -> None:
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    await _planning(world_abc)
    (invitation,) = await b_phone.sync("Inbox")  # user-b's iPhone holds the invitation ...
    (placed,) = await b_phone.sync("Calendar")  # ... and the tentative meeting
    assert (invitation.subject, placed.subject) == ("Planning", "Planning")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(
        world_abc.mac, meeting, _required(SECOND_ADDRESS, THIRD_ADDRESS), send=CHANGED
    )

    # The new invitee is invited -- the REQUEST names the whole guest list, SEQUENCE moved on --
    # and has the meeting on their Mac's calendar.
    (request,) = world_abc.inbox(THIRD_ADDRESS)
    assert (request.method, request.sequence) == ("REQUEST", 1)
    assert request.attendees() == [SECOND_ADDRESS, THIRD_ADDRESS]
    assert (
        await world_abc.others[THIRD_ADDRESS].item("calendar", "Planning")
    ).subject == "Planning"
    # The existing iPhone attendee is told nothing: no new mail, no change to the meeting.
    assert [m.method for m in world_abc.inbox(SECOND_ADDRESS)] == ["REQUEST"]
    assert not (await b_phone.sync("Inbox")).added
    quiet = await b_phone.sync("Calendar")
    assert not quiet.added and not quiet.changed and not quiet.deleted
    # The organizer's copy shows both, and the Sent Items copy is the request the new invitee got.
    after = await world_abc.mac.item("calendar", "Planning")
    assert sorted(ews_attendees(after)["RequiredAttendees"]) == [SECOND_ADDRESS, THIRD_ADDRESS]
    assert len(await world_abc.mac.items("sentitems")) == 2  # the first invitation and this one


async def test_c13_removing_an_invitee_on_the_mac_cancels_just_theirs(world_abc: World) -> None:
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    (message,) = await world_abc.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=[SECOND_ADDRESS, THIRD_ADDRESS],
        send_meeting_invitations=ALL,
    )
    assert message.get("ResponseClass") == "Success"
    await b_phone.sync("Inbox")
    await b_phone.sync("Calendar")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(world_abc.mac, meeting, _required(SECOND_ADDRESS), send=CHANGED)

    cancel = world_abc.inbox(THIRD_ADDRESS)[-1]
    assert (cancel.method, cancel.attendees()) == ("CANCEL", [THIRD_ADDRESS])
    assert [m.method for m in world_abc.inbox(SECOND_ADDRESS)] == ["REQUEST"]
    assert not (await b_phone.sync("Inbox")).added


async def test_c13_a_move_sent_to_the_changed_still_reaches_the_iphone_attendee(
    world_abc: World,
) -> None:
    # The pinned rule: a reschedule changes the meeting for everyone, so "changed" does not hold
    # it back from the attendee who stays on the old time.
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    await _planning(world_abc)
    await b_phone.sync("Inbox")
    await b_phone.sync("Calendar")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(world_abc.mac, meeting, *_move_to_tuesday(), send=CHANGED_NO_COPY)

    assert [(m.method, m.sequence) for m in world_abc.received(SECOND_ADDRESS)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    assert "DTSTART:20260728T090000Z" in world_abc.received(SECOND_ADDRESS)[-1].ical
    assert len((await b_phone.sync("Inbox")).added) == 1  # the update reaches the phone
    assert (await world_abc.mac.item("calendar", "Planning")).fields["Start"] == (
        "2026-07-28T09:00:00Z"
    )


async def test_c13_adding_an_invitee_and_moving_the_time_in_one_edit_tells_everyone(
    world_abc: World,
) -> None:
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    await _planning(world_abc)
    await b_phone.sync("Inbox")
    await b_phone.sync("Calendar")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(
        world_abc.mac,
        meeting,
        _required(SECOND_ADDRESS, THIRD_ADDRESS),
        *_move_to_tuesday(),
        send=CHANGED,
    )

    for address in (SECOND_ADDRESS, THIRD_ADDRESS):  # the stayer and the newcomer
        assert world_abc.received(address)[-1].method == "REQUEST"
        assert "DTSTART:20260728T090000Z" in world_abc.received(address)[-1].ical
    assert (
        len(world_abc.received(SECOND_ADDRESS)) == 2 and len(world_abc.received(THIRD_ADDRESS)) == 1
    )
    assert len((await b_phone.sync("Inbox")).added) == 1


async def test_c13_moving_the_time_and_removing_an_invitee_cancels_theirs_and_tells_the_rest(
    world_abc: World,
) -> None:
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    (message,) = await world_abc.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=[SECOND_ADDRESS, THIRD_ADDRESS],
        send_meeting_invitations=ALL,
    )
    assert message.get("ResponseClass") == "Success"
    await b_phone.sync("Inbox")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(
        world_abc.mac, meeting, _required(SECOND_ADDRESS), *_move_to_tuesday(), send=CHANGED
    )

    assert [m.method for m in world_abc.received(SECOND_ADDRESS)] == ["REQUEST", "REQUEST"]
    cancel = world_abc.received(THIRD_ADDRESS)[-1]
    assert (cancel.method, cancel.attendees()) == ("CANCEL", [THIRD_ADDRESS])  # just theirs
    assert len((await b_phone.sync("Inbox")).added) == 1


async def test_c13_editing_one_occurrence_sent_to_the_changed_reaches_the_attendee(
    world_abc: World,
) -> None:
    # An occurrence edit changes the meeting, never the guest list: it is sent to everyone.
    await world_abc.iphone.add(
        "Calendar",
        meeting(
            "Weekly",
            "20260713T090000Z",
            "20260713T093000Z",
            attendees=[SECOND_ADDRESS],
            weekly=True,
            location="Room 1",
        ),
    )
    series = await world_abc.mac.item("calendar", "Weekly")
    before = len(world_abc.inbox(SECOND_ADDRESS))

    await mac_edit_occurrence(
        world_abc.mac,
        series,
        2,
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
        send=CHANGED,
    )

    (update,) = world_abc.inbox(SECOND_ADDRESS)[before:]
    assert update.method == "REQUEST" and "RECURRENCE-ID:20260720T090000Z" in update.ical
    assert "LOCATION:Annex" in update.ical


async def test_c13_the_same_move_sent_to_all_reaches_the_iphone_attendee(world_abc: World) -> None:
    b_phone = await add_iphone(world_abc, SECOND_ADDRESS)
    await _planning(world_abc)
    await b_phone.sync("Inbox")
    await b_phone.sync("Calendar")
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(world_abc.mac, meeting, *_move_to_tuesday(), send=ALL)

    assert [(m.method, m.sequence) for m in world_abc.received(SECOND_ADDRESS)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    assert len((await b_phone.sync("Inbox")).added) == 1  # the update reaches the phone


async def test_c13_sending_to_all_after_adding_one_still_mails_everyone(world_abc: World) -> None:
    await _planning(world_abc)
    meeting = await world_abc.mac.item("calendar", "Planning")

    await mac_update_ok(world_abc.mac, meeting, _required(SECOND_ADDRESS, THIRD_ADDRESS), send=ALL)

    assert [m.method for m in world_abc.received(SECOND_ADDRESS)] == ["REQUEST", "REQUEST"]
    assert [m.method for m in world_abc.received(THIRD_ADDRESS)] == ["REQUEST"]
