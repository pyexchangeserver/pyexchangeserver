"""Somebody invited to single days of another person's weekly meeting has an event for each day.

"Invite to this event only" sends a REQUEST with the UID of the series and the day's RECURRENCE-ID,
and the guest never gets the series. [MS-ASEMAIL] 3.1.4.7: "in the case that a user has been invited
to multiple orphan instances, multiple calendar items will exist with the same unique identifier",
told apart by the day (``airsyncbase:InstanceId``). The server found the calendar's copy of a
meeting by the UID alone, so it kept one event for all such days: a day that was moved stayed at
its old time, a second day was never seen, and answering one day answered, or deleted, the other.

The series is a Monday meeting at 09:00 UTC from 27 July 2026; the guest is invited to 3 August and
to 10 August.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import (
    EasItem,
    EwsItem,
    World,
    mac_occurrence,
    occurrence_item,
)

UID = "monday-club@remote.example"
CAROL = "carol@remote.example"
FIRST, SECOND = "20260803T090000Z", "20260810T090000Z"
WEEKLY = "FREQ=WEEKLY;BYDAY=MO;COUNT=6"
ACCEPTED, NOT_RESPONDED = "3", "5"


def _dotted(compact: str) -> str:
    day = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    return f"{day}T{compact[9:11]}:{compact[11:13]}:{compact[13:15]}.000Z"


def _invite(
    world: World, day: str, *, at: str = "09", sequence: int = 0, sent: int = 0, **more: str
) -> None:
    """The invitation to one day, or an update of it (another hour, a later version)."""
    world.deliver_request(
        uid=UID,
        summary="Club",
        start=f"{day[:8]}T{at}0000Z",
        end=f"{day[:8]}T{int(at) + 1:02d}0000Z",
        recurrence_id=day,
        sequence=sequence,
        dtstamp=f"20260721T09{sent:02d}00Z",
        **more,
    )


def _invite_to_all(world: World, *, sequence: int = 0, sent: int = 30) -> None:
    world.deliver_request(
        uid=UID,
        summary="Club",
        start="20260727T090000Z",
        end="20260727T100000Z",
        rrule=WEEKLY,
        sequence=sequence,
        dtstamp=f"20260721T09{sent:02d}00Z",
    )


async def _calendar(world: World) -> dict[str, EasItem]:
    """The phone's calendar after a fresh look: its events by their start."""
    await world.iphone.sync("Calendar")
    return {event.get("StartTime") or "": event for event in world.iphone.view("Calendar")}


async def _request(world: World, day: str) -> EasItem:
    """The latest invitation to ``day`` in the phone's Inbox."""
    await world.iphone.sync("Inbox")
    return [m for m in world.iphone.view("Inbox") if m.get("RecurrenceId") == _dotted(day)][-1]


async def _accept(world: World, day: str) -> None:
    answer = await world.iphone.respond((await _request(world, day)).server_id, 1)
    assert answer["Status"] == "1"


# --------------------------------------------------------------------------- #
# Two days, two events
# --------------------------------------------------------------------------- #


async def test_each_day_is_an_event_the_phone_can_tell_from_the_other(world: World) -> None:
    _invite(world, FIRST)
    _invite(world, SECOND)
    events = await _calendar(world)
    assert sorted(events) == [FIRST, SECOND]
    assert {event.get("InstanceId") for event in events.values()} == {
        _dotted(FIRST),
        _dotted(SECOND),
    }
    for day in (FIRST, SECOND):  # each invitation is about its own event, and says so
        request = await _request(world, day)
        assert (request.get("InstanceType"), request.get("MeetingMessageType")) == ("4", "1")

    for item in await world.mac_2013.items("inbox"):
        (message,) = await world.mac_2013.ews.get_item(item.item_id)
        about = next(message.iter(f"{{{NS_T}}}AssociatedCalendarItemId")).get("Id")
        (event,) = [e for e in await world.mac_2013.items("calendar") if e.item_id == about]
        assert event.fields["Start"] == item.fields["Start"]


async def test_accepting_one_day_after_the_other_keeps_both(world: World) -> None:
    for day in (FIRST, SECOND):
        _invite(world, day)
        await _accept(world, day)
    events = await _calendar(world)
    assert {start: event.get("ResponseType") for start, event in events.items()} == {
        FIRST: ACCEPTED,
        SECOND: ACCEPTED,
    }
    told = [
        (mail.line("RECURRENCE-ID"), "ACCEPTED" in mail.line("ATTENDEE"))
        for mail in _relayed(world)
    ]
    assert told == [(f"RECURRENCE-ID:{FIRST}", True), (f"RECURRENCE-ID:{SECOND}", True)]


def _relayed(world: World) -> list:
    return [mail for mail in world.relayed() if mail.method == "REPLY"]


async def _decline_on_the_phone(world: World, day: str) -> None:
    answer = await world.iphone.respond((await _request(world, day)).server_id, 3)
    assert answer["Status"] == "1"


async def _decline_on_the_mac(world: World, day: str) -> None:
    (request,) = [
        item
        for item in await world.mac_2013.items("inbox")
        if (item.fields.get("Start") or "").startswith(_dotted(day)[:10])
    ]
    response = await world.mac_2013.ews.call(
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:DeclineItem>'
        f'<t:ReferenceItemId Id="{request.item_id}"/></t:DeclineItem></m:Items></m:CreateItem>'
    )
    assert response.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"


async def _decline_in_the_browser(world: World, day: str) -> None:
    assert world.browser is not None
    request = await _request(world, day)
    answer = await world.browser.post(
        f"/calendar/invitations/{request.server_id}/answer",
        {"response": "decline", "reply": "1"},
        htmx=True,
    )
    assert answer.status < 400, (await answer.text())[:500]


@pytest.mark.parametrize(
    "decline",
    [_decline_on_the_phone, _decline_on_the_mac, _decline_in_the_browser],
    ids=["iphone", "mac", "browser"],
)
async def test_declining_one_day_leaves_the_accepted_one(
    web_world: World, decline: Callable[[World, str], Awaitable[None]]
) -> None:
    _invite(web_world, FIRST)
    await _accept(web_world, FIRST)
    _invite(web_world, SECOND)
    await decline(web_world, SECOND)
    events = await _calendar(web_world)
    assert {start: event.get("ResponseType") for start, event in events.items()} == {
        FIRST: ACCEPTED
    }


async def test_an_answer_in_the_calendar_app_leaves_the_other_invitation_waiting(
    world: World,
) -> None:
    _invite(world, FIRST)
    _invite(world, SECOND)
    event = (await _calendar(world))[FIRST]
    assert (await world.iphone.respond(event.server_id, 1, folder="Calendar"))["Status"] == "1"
    await world.iphone.sync("Inbox")
    waiting = [m.get("RecurrenceId") for m in world.iphone.view("Inbox")]
    assert waiting == [_dotted(SECOND)]


# --------------------------------------------------------------------------- #
# What the organizer does to a day
# --------------------------------------------------------------------------- #


async def test_a_moved_day_moves_and_asks_again(world: World) -> None:
    _invite(world, FIRST)
    await _accept(world, FIRST)
    _invite(world, SECOND)
    _invite(world, FIRST, at="14", sequence=1, sent=1)
    events = await _calendar(world)
    assert sorted(events) == ["20260803T140000Z", SECOND]
    moved = events["20260803T140000Z"]
    assert (moved.get("InstanceId"), moved.get("ResponseType")) == (_dotted(FIRST), NOT_RESPONDED)
    await world.iphone.sync("Inbox")  # the invitation it replaces has gone, the other day's stays
    assert sorted(m.get("StartTime") or "" for m in world.iphone.view("Inbox")) == [
        "2026-08-03T14:00:00.000Z",
        "2026-08-10T09:00:00.000Z",
    ]


async def test_a_day_with_a_new_place_keeps_the_answer(world: World) -> None:
    _invite(world, FIRST)
    await _accept(world, FIRST)
    _invite(world, FIRST, sequence=1, sent=1, location="Room 2")
    (event,) = (await _calendar(world)).values()
    assert (event.get("DisplayName"), event.get("ResponseType")) == ("Room 2", ACCEPTED)


async def test_the_cancelled_day_is_the_named_one_wherever_it_was_moved(world: World) -> None:
    _invite(world, FIRST)
    _invite(world, SECOND)
    _invite(world, FIRST, at="14", sequence=1, sent=1)
    world.deliver_cancel(
        uid=UID, summary="Club", start="20260803T140000Z", end="20260803T150000Z",
        recurrence_id=FIRST, sequence=2, dtstamp="20260721T090200Z",
    )  # fmt: skip
    events = await _calendar(world)
    assert events["20260803T140000Z"].get("MeetingStatus") == "7"
    assert events[SECOND].get("MeetingStatus") == "3"

    # "Remove from Calendar" on the Mac: the message and that one event.
    (message,) = [
        item for item in await world.mac_2013.items("inbox") if item.subject == "Canceled: Club"
    ]
    await _remove_from_calendar(world, message)
    assert sorted(await _calendar(world)) == [SECOND]


async def _remove_from_calendar(world: World, cancellation: EwsItem) -> None:
    response = await world.mac_2013.ews.call(
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:RemoveItem>'
        f'<t:ReferenceItemId Id="{cancellation.item_id}"/></t:RemoveItem></m:Items></m:CreateItem>'
    )
    assert response.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"


async def test_a_cancelled_series_takes_its_single_days_along(world: World) -> None:
    """...a day that was changed more often than the series too: its own SEQUENCE is higher."""
    _invite(world, FIRST)
    _invite(world, SECOND)
    _invite(world, SECOND, at="11", sequence=4, sent=1)
    world.deliver_cancel(
        uid=UID, summary="Club", start="20260727T090000Z", end="20260727T100000Z",
        rrule=WEEKLY, sequence=1, dtstamp="20260721T090200Z",
    )  # fmt: skip
    events = await _calendar(world)
    assert [event.get("MeetingStatus") for event in events.values()] == ["7", "7"]
    (message,) = [
        item for item in await world.mac_2013.items("inbox") if item.subject == "Canceled: Club"
    ]
    await _remove_from_calendar(world, message)
    assert await _calendar(world) == {}


async def test_two_days_in_one_message_are_two_events(world: World) -> None:
    """sabre/dav servers (Nextcloud, Baikal) write all the days somebody is invited to into one."""

    def days(method: str, sequence: int) -> str:
        parts = [
            "\r\n".join(
                [
                    "BEGIN:VEVENT",
                    f"UID:{UID}",
                    f"DTSTAMP:20260721T090{sequence}00Z",
                    f"SEQUENCE:{sequence}",
                    f"RECURRENCE-ID:{day}",
                    f"DTSTART:{day}",
                    f"DTEND:{day[:9]}100000Z",
                    f"SUMMARY:{title}",
                    f"ORGANIZER:mailto:{CAROL}",
                    "ATTENDEE;RSVP=TRUE:mailto:user-a@example.org",
                    "END:VEVENT\r\n",
                ]
            )
            for day, title in ((FIRST, "Club"), (SECOND, "Club, at the lake"))
        ]
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Sabre//Sabre VObject//EN\r\n"
            f"METHOD:{method}\r\n{''.join(parts)}END:VCALENDAR\r\n"
        )

    world.deliver_ical(days("REQUEST", 0), subject="Club", sender=CAROL)
    events = await _calendar(world)
    assert {start: event.subject for start, event in events.items()} == {
        FIRST: "Club",
        SECOND: "Club, at the lake",
    }
    world.deliver_ical(days("CANCEL", 1), subject="Club", sender=CAROL, method="CANCEL")
    assert {event.get("MeetingStatus") for event in (await _calendar(world)).values()} == {"7"}


# --------------------------------------------------------------------------- #
# The series arrives after all
# --------------------------------------------------------------------------- #


async def test_an_invitation_to_all_days_takes_the_single_ones_in(world: World) -> None:
    """[MS-OXOCAL] 3.1.4.7.2.2: orphan instances become exceptions of the series, and go."""
    _invite(world, FIRST)
    await _accept(world, FIRST)
    _invite(world, SECOND)
    _invite(world, SECOND, at="14", sequence=1, sent=1)
    held = {event.server_id for event in (await _calendar(world)).values()}

    _invite_to_all(world)

    result = await world.iphone.sync("Calendar")
    assert set(result.deleted) == held
    (series,) = result.added
    assert series.get("ResponseType") == NOT_RESPONDED  # nobody has answered that
    first, second = series.exception(_dotted(FIRST)), series.exception(_dotted(SECOND))
    assert first is not None and first["ResponseType"] == ACCEPTED and "Subject" not in first
    assert second is not None and second["StartTime"] == "20260810T140000Z"

    # The invitation can be answered, and the days keep what they had.
    await world.iphone.sync("Inbox")
    (request,) = [m for m in world.iphone.view("Inbox") if m.get("InstanceType") == "1"]
    assert (await world.iphone.respond(request.server_id, 1))["Status"] == "1"
    (event,) = await world.mac_2013.items("calendar")
    starts = [
        occurrence_item(await mac_occurrence(world.mac_2013, event, index)).fields["Start"]
        for index in (1, 2, 3)
    ]
    assert starts == ["2026-07-27T09:00:00Z", "2026-08-03T09:00:00Z", "2026-08-10T14:00:00Z"]


async def test_a_day_taken_off_for_the_guest_stays_off_in_the_series(world: World) -> None:
    _invite(world, FIRST)
    world.deliver_cancel(
        uid=UID, summary="Club", start=FIRST, end="20260803T100000Z", recurrence_id=FIRST,
        sequence=2, dtstamp="20260721T094000Z",
    )  # fmt: skip
    _invite_to_all(world)  # (sent before the cancellation, and overtaken by it)
    (series,) = (await _calendar(world)).values()
    assert series.deleted_occurrences() == [_dotted(FIRST)]


async def test_a_declined_day_can_be_accepted_after_all(world: World) -> None:
    """The day is a deleted one of the series; accepting its invitation again puts it back."""
    _invite_to_all(world)
    _invite(world, FIRST, at="14", sequence=1, sent=40)
    request = await _request(world, FIRST)
    assert (await world.iphone.respond(request.server_id, 3))["Status"] == "1"
    (series,) = (await _calendar(world)).values()
    assert series.deleted_occurrences() == [_dotted(FIRST)]

    assert (await world.iphone.respond(request.server_id, 1))["Status"] == "1"
    (series,) = (await _calendar(world)).values()
    day = series.exception(_dotted(FIRST))
    assert series.deleted_occurrences() == [] and day is not None
    assert (day["StartTime"], day["ResponseType"]) == ("20260803T140000Z", ACCEPTED)


# --------------------------------------------------------------------------- #
# The phone names the day itself
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("where", ["on the command", "in the data"])
async def test_an_edit_that_names_the_day_edits_that_event(world: World, where: str) -> None:
    """The phone was told the InstanceId, so it may say it back with a change of that event."""
    _invite(world, FIRST)
    _invite(world, SECOND)
    event = (await _calendar(world))[SECOND]
    data = Element("AirSync", "ApplicationData")
    data.add(Element("Calendar", "Reminder", text="45"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=event.server_id))
    holder = change if where == "on the command" else data
    holder.add(Element("AirSyncBase", "InstanceId", text=_dotted(SECOND)))
    change.add(data)
    await world.iphone.sync("Calendar", commands)
    alerts = {
        item.fields["Start"]: item.fields.get("ReminderMinutesBeforeStart")
        for item in await world.mac_2013.items("calendar")
    }
    assert alerts["2026-08-10T09:00:00Z"] == "45" and alerts["2026-08-03T09:00:00Z"] != "45"


async def test_a_delete_and_an_answer_that_name_the_day(world: World) -> None:
    _invite(world, FIRST)
    _invite(world, SECOND)
    events = await _calendar(world)
    answer = await world.iphone.respond(
        events[FIRST].server_id, 1, folder="Calendar", instance_id=_dotted(FIRST)
    )
    assert answer["Status"] == "1"
    await world.iphone.delete("Calendar", events[SECOND].server_id, instance_id=_dotted(SECOND))
    (left,) = (await world.iphone.resync("Calendar")).added
    assert (left.get("StartTime"), left.get("ResponseType")) == (FIRST, ACCEPTED)


# --------------------------------------------------------------------------- #
# Whose series it is
# --------------------------------------------------------------------------- #


async def test_a_stranger_who_knows_the_uid_changes_nothing(world: World) -> None:
    """Only the organizer the first invitation named may send the series, or cancel it."""
    _invite(world, FIRST)
    await _accept(world, FIRST)
    before = (await _calendar(world))[FIRST].fields.copy()
    world.deliver_request(
        uid=UID, summary="Mine now", start="20260727T200000Z", end="20260727T210000Z",
        rrule=WEEKLY, sequence=9, sender="mallory@elsewhere.example", dtstamp="20260722T090000Z",
    )  # fmt: skip
    world.deliver_cancel(
        uid=UID, summary="Club", start="20260727T090000Z", end="20260727T100000Z",
        rrule=WEEKLY, sequence=9, sender="mallory@elsewhere.example", dtstamp="20260722T090000Z",
    )  # fmt: skip
    events = await _calendar(world)
    assert list(events) == [FIRST] and events[FIRST].fields == before
