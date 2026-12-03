"""The organizer sees who accepted (and is asked again when the meeting moves).

Catalogue: Calendar, "Organizer sees attendee responses (accepted/declined)" -> "attendee status on
both devices". An attendee's iMIP REPLY used to be filed in the organizer's Inbox as mail only: the
meeting itself never learned who accepted, so neither the iPhone nor the Mac showed a single
response. Now the REPLY is applied to the organizer's meeting: the iPhone's Sync carries each
attendee's AttendeeStatus, the Mac's attendee list carries ResponseType + LastResponseTime.

An answer is to the meeting AT ITS TIME: when the organizer moves the meeting every
attendee goes back to "not responded" on both devices (AttendeeStatus 5, ResponseType
NoResponseReceived, no LastResponseTime), while a change that leaves the time alone keeps the
answers. An attendee nobody has heard from -- a fresh invitation, an invitee added later -- reads
"response unknown" on the organizer's copy (owner call 2026-10-13, as Exchange serves it:
AttendeeStatus 0 on the phone, ResponseType Unknown on the Mac, no LastResponseTime).
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"

UNKNOWN, TENTATIVE, ACCEPT, DECLINE, NOT_RESPONDED = "0", "2", "3", "4", "5"


def _planning(*attendees: str) -> Element:
    return meeting(
        "Planning", START, END, attendees=attendees or (SECOND_ADDRESS, GMAIL, PAT), location="Room"
    )


def _uid(world: World) -> str:
    """The UID the server minted: what the invitation told the attendees."""
    return world.relayed()[0].line("UID:").split(":", 1)[1]


async def _statuses(world: World) -> dict[str, str | None]:
    """Attendee -> AttendeeStatus, as the organizer's iPhone gets them on its next Calendar Sync."""
    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    return event.attendee_statuses()


async def _mac_responses(world: World) -> dict[str, tuple[str | None, str | None]]:
    """Attendee address -> (ResponseType, LastResponseTime) as the Mac's EWS lists them."""
    found = await world.mac.item("calendar", "Planning")
    answers: dict[str, tuple[str | None, str | None]] = {}
    for attendee in found.node.iter(f"{{{NS_T}}}Attendee"):
        email = attendee.findtext(f"{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
        assert email is not None
        answers[email] = (
            attendee.findtext(f"{{{NS_T}}}ResponseType"),
            attendee.findtext(f"{{{NS_T}}}LastResponseTime"),
        )
    return answers


async def test_c15_replies_show_on_the_iphone_and_the_mac(world_ab: World) -> None:
    await world_ab.iphone.add("Calendar", _planning())
    uid = _uid(world_ab)
    await world_ab.iphone.sync("Calendar")
    # Nobody has answered yet: every attendee reads "response unknown", with no answer time.
    await world_ab.iphone.resync("Calendar")
    assert await _statuses(world_ab) == {SECOND_ADDRESS: UNKNOWN, GMAIL: UNKNOWN, PAT: UNKNOWN}
    assert set((await _mac_responses(world_ab)).values()) == {("Unknown", None)}

    world_ab.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED")
    world_ab.deliver_reply(uid=uid, attendee=PAT, partstat="DECLINED")

    statuses = await _statuses(world_ab)
    assert statuses[GMAIL] == ACCEPT and statuses[PAT] == DECLINE
    assert statuses[SECOND_ADDRESS] == UNKNOWN  # user-b has not answered

    answers = await _mac_responses(world_ab)
    assert answers[GMAIL][0] == "Accept" and answers[PAT][0] == "Decline"
    replied = answers[GMAIL][1]
    assert replied is not None and replied.endswith("Z")  # LastResponseTime, an xs:dateTime
    assert answers[SECOND_ADDRESS] == ("Unknown", None)  # no answer, no time

    # The mail is still filed too: the Inbox shows the responses.
    inbox = await world_ab.mac.items("inbox")
    assert sorted(i.item_class for i in inbox) == [
        "IPM.Schedule.Meeting.Resp.Neg",
        "IPM.Schedule.Meeting.Resp.Pos",
    ]


async def test_c15_a_later_answer_replaces_the_earlier_one(world_ab: World) -> None:
    await world_ab.iphone.add("Calendar", _planning(GMAIL))
    uid = _uid(world_ab)
    world_ab.deliver_reply(uid=uid, attendee=GMAIL, partstat="TENTATIVE")
    assert (await _statuses(world_ab))[GMAIL] == TENTATIVE
    world_ab.deliver_reply(uid=uid, attendee=GMAIL.upper(), partstat="ACCEPTED")  # case-folded
    assert (await _statuses(world_ab))[GMAIL] == ACCEPT


async def test_c15_the_organizer_own_response_is_organizer(world_ab: World) -> None:
    await world_ab.iphone.add("Calendar", _planning(GMAIL))
    await world_ab.iphone.sync("Calendar")
    uid = _uid(world_ab)
    world_ab.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED")
    await world_ab.iphone.sync("Calendar")
    (event,) = world_ab.iphone.view("Calendar")
    assert event.get("ResponseType") == "1"  # [MS-ASCAL] ResponseType: Organizer


async def test_c15_answers_survive_the_phone_resending_the_meeting(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(GMAIL, PAT))
    world_ab.deliver_reply(uid=_uid(world_ab), attendee=GMAIL, partstat="ACCEPTED")

    # The phone edits the notes and resends the WHOLE item -- without any AttendeeStatus, which
    # a 16.x client must not send.
    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting("Planning", START, END, attendees=[GMAIL, PAT], location="Room", notes="Agenda"),
    )

    statuses = await _statuses(world_ab)
    assert statuses[GMAIL] == ACCEPT
    assert (await _mac_responses(world_ab))[GMAIL][0] == "Accept"


async def test_c15_a_reply_that_matches_nothing_changes_nothing(world_ab: World) -> None:
    await world_ab.iphone.add("Calendar", _planning(GMAIL))
    uid = _uid(world_ab)
    await world_ab.iphone.sync("Calendar")

    world_ab.deliver_reply(uid="no-such-meeting", attendee=GMAIL, partstat="ACCEPTED")
    world_ab.deliver_reply(uid=uid, attendee="stranger@gmail.example", partstat="ACCEPTED")

    assert (await world_ab.iphone.sync("Calendar")).changed == []  # nothing for the phone
    assert (await _mac_responses(world_ab))[GMAIL] == ("Unknown", None)  # still no answer
    assert len(await world_ab.mac.items("inbox")) == 2  # both are still filed as mail


async def test_c15_a_local_attendee_accepting_updates_the_organizer(world_ab: World) -> None:
    await world_ab.iphone.add("Calendar", _planning(SECOND_ADDRESS))
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")

    messages = await other.ews.accept_item(request.item_id)
    assert messages[0].get("ResponseClass") == "Success"

    assert (await _statuses(world_ab))[SECOND_ADDRESS] == ACCEPT
    assert (await _mac_responses(world_ab))[SECOND_ADDRESS][0] == "Accept"


# -- the organizer changes the meeting after some attendees answered --------------------


def _answered(world: World, uid: str) -> None:
    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED")
    world.deliver_reply(uid=uid, attendee=PAT, partstat="DECLINED")


async def test_c15_rescheduling_asks_everyone_again_on_both_devices(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(GMAIL, PAT))
    _answered(world_ab, _uid(world_ab))
    assert await _statuses(world_ab) == {GMAIL: ACCEPT, PAT: DECLINE}

    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "Planning",
            "20260728T090000Z",
            "20260728T100000Z",
            attendees=[GMAIL, PAT],
            location="Room",
        ),
    )

    await world_ab.iphone.resync("Calendar")  # (a plain sync shows it too: C15 next-sync file)
    assert await _statuses(world_ab) == {GMAIL: NOT_RESPONDED, PAT: NOT_RESPONDED}
    assert await _mac_responses(world_ab) == {
        GMAIL: ("NoResponseReceived", None),  # and no LastResponseTime for an answer not given
        PAT: ("NoResponseReceived", None),
    }
    asked_again = world_ab.relayed()
    assert [m.method for m in asked_again] == ["REQUEST", "REQUEST"]  # they were asked again
    assert (
        "LOCATION:Room" in asked_again[-1].ical
        and "DTSTART:20260728T090000Z" in asked_again[-1].ical
    )

    # An answer to the OLD version that crossed the update in the mail answers a meeting that has
    # since moved: filed, not recorded ([MS-OXOCAL] 3.1.5.2; SEQUENCE 0 against the 1 all hold).
    world_ab.deliver_reply(
        uid=_uid(world_ab), attendee=GMAIL, partstat="ACCEPTED", start="20260727T090000Z"
    )
    assert await _statuses(world_ab) == {GMAIL: NOT_RESPONDED, PAT: NOT_RESPONDED}

    # The first answer to the new time (it echoes the SEQUENCE of the REQUEST it answers) is
    # tracked again.
    world_ab.deliver_reply(
        uid=_uid(world_ab),
        attendee=GMAIL,
        partstat="TENTATIVE",
        start="20260728T090000Z",
        sequence=1,
    )
    assert await _statuses(world_ab) == {GMAIL: TENTATIVE, PAT: NOT_RESPONDED}


async def test_c15_a_new_place_or_notes_keep_the_answers(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(GMAIL, PAT))
    _answered(world_ab, _uid(world_ab))
    before = await _mac_responses(world_ab)

    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting("Planning", START, END, attendees=[GMAIL, PAT], location="Cafe", notes="Agenda"),
    )

    assert [m.method for m in world_ab.relayed()] == ["REQUEST", "REQUEST"]  # the update is mailed
    await world_ab.iphone.resync("Calendar")
    assert await _statuses(world_ab) == {GMAIL: ACCEPT, PAT: DECLINE}
    assert await _mac_responses(world_ab) == before  # same answers, same LastResponseTime


async def test_c15_an_attendee_added_later_is_unknown(world_ab: World) -> None:
    server_id = await world_ab.iphone.add("Calendar", _planning(GMAIL, PAT))
    _answered(world_ab, _uid(world_ab))
    newcomer = "nina@gmail.example"

    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting("Planning", START, END, attendees=[GMAIL, PAT, newcomer], location="Room"),
    )

    await world_ab.iphone.resync("Calendar")
    assert await _statuses(world_ab) == {GMAIL: ACCEPT, PAT: DECLINE, newcomer: UNKNOWN}
    answers = await _mac_responses(world_ab)
    assert answers[GMAIL][0] == "Accept" and answers[newcomer] == ("Unknown", None)
