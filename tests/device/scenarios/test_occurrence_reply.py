"""The organizer sees an attendee's answer to ONE occurrence.

Catalogue: Calendar, "Organizer sees attendee responses". Outlook.com declined 27 Oct of a weekly
series the iPhone organizes: the REPLY (``RECURRENCE-ID``, the occurrence's own spelling) used to
be recorded only on an occurrence that already listed its attendees, so the series the phone holds
did not change. [MS-OXOCAL] 3.1.4.8.5.2 has the organizer's copy record it on that occurrence.
The same file pins the order of answers (an answer to an older version of the meeting than the
phone last sent is filed, not recorded: [MS-OXOCAL] 3.1.5.2).
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import EasItem, World, meeting

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
START, END = "20260713T090000Z", "20260713T093000Z"
SECOND_MONDAY, SECOND_DOTTED = "20260720T090000Z", "2026-07-20T09:00:00.000Z"
THIRD_MONDAY = "20260727T090000Z"
ACCEPT, DECLINE, UNKNOWN, NOT_RESPONDED = "3", "4", "0", "5"


def _weekly(*attendees: str) -> Element:
    return meeting(
        "Weekly", START, END, attendees=attendees or (GMAIL, PAT), weekly=True, location="Room 1"
    )


def _uid(world: World) -> str:
    return world.relayed()[0].line("UID:").split(":", 1)[1]


async def test_c15_a_decline_of_one_occurrence_reaches_the_phone(world: World) -> None:
    await world.iphone.add("Calendar", _weekly())
    await world.iphone.sync("Calendar")
    world.deliver_reply(
        uid=_uid(world), attendee=GMAIL, partstat="DECLINED", recurrence_id=SECOND_MONDAY
    )

    await world.iphone.sync("Calendar")
    (series,) = world.iphone.view("Calendar")
    exception = series.exception(SECOND_DOTTED)
    assert exception is not None, "the phone was told nothing of the occurrence"
    # the series itself is not declined: only that Monday is
    assert series.attendee_statuses() == {GMAIL: UNKNOWN, PAT: UNKNOWN}
    assert _occurrence_statuses(series, SECOND_DOTTED) == {GMAIL: DECLINE, PAT: UNKNOWN}


async def test_c15_answers_to_two_occurrences_and_the_series_stay_apart(world: World) -> None:
    await world.iphone.add("Calendar", _weekly())
    uid = _uid(world)
    world.deliver_reply(uid=uid, attendee=PAT, partstat="ACCEPTED")
    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="DECLINED", recurrence_id=SECOND_MONDAY)
    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="TENTATIVE", recurrence_id=THIRD_MONDAY)

    await world.iphone.sync("Calendar")
    (series,) = world.iphone.view("Calendar")
    assert series.attendee_statuses() == {GMAIL: UNKNOWN, PAT: ACCEPT}
    assert _occurrence_statuses(series, SECOND_DOTTED) == {GMAIL: DECLINE, PAT: ACCEPT}
    assert _occurrence_statuses(series, "2026-07-27T09:00:00.000Z") == {GMAIL: "2", PAT: ACCEPT}


async def test_c15_an_answer_to_a_removed_occurrence_is_discarded(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _weekly())
    await world.iphone.delete("Calendar", server_id, instance_id=SECOND_DOTTED)
    world.deliver_reply(
        uid=_uid(world), attendee=GMAIL, partstat="ACCEPTED", recurrence_id=SECOND_MONDAY
    )

    await world.iphone.resync("Calendar")  # what a freshly set-up phone would be told
    (series,) = world.iphone.view("Calendar")
    assert series.deleted_occurrences() == [SECOND_DOTTED]
    assert _occurrence_statuses(series, SECOND_DOTTED) == {}  # no attendees were made for it


async def test_c15_a_late_answer_to_an_older_version_is_not_recorded(world: World) -> None:
    """The phone moves the meeting (SEQUENCE 1); an answer to SEQUENCE 0 that crossed the update
    in the mail answers the meeting at its old time."""
    server_id = await world.iphone.add(
        "Calendar", meeting("One-off", START, END, attendees=[GMAIL], location="Room 1")
    )
    uid = _uid(world)
    await world.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "One-off", "20260713T100000Z", "20260713T103000Z", attendees=[GMAIL], location="Room 1"
        ),
    )
    assert world.relayed()[-1].sequence == 1

    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED", sequence=0)
    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    assert event.attendee_statuses()[GMAIL] in (UNKNOWN, NOT_RESPONDED)  # not "accepted"

    world.deliver_reply(uid=uid, attendee=GMAIL, partstat="ACCEPTED", sequence=1)
    await world.iphone.sync("Calendar")
    (event,) = world.iphone.view("Calendar")
    assert event.attendee_statuses()[GMAIL] == ACCEPT


def _occurrence_statuses(series: EasItem, instance: str) -> dict[str, str | None]:
    """address -> AttendeeStatus the series' Exception for ``instance`` carries ({} if none)."""
    holder = series.data.find("Exceptions") if series.data is not None else None
    for node in holder.children if holder is not None else []:
        marker, attendees = node.find("InstanceId"), node.find("Attendees")
        if marker is None or marker.text != instance or attendees is None:
            continue
        statuses: dict[str, str | None] = {}
        for person in attendees.children:
            email, status = person.find("Email"), person.find("AttendeeStatus")
            if email is not None and email.text:
                statuses[email.text] = status.text if status is not None else None
        return statuses
    return {}
