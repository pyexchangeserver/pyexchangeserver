"""A guest's single day of a series, and what else comes of that series: which message is about it.

Two events, or an event and a series, of one UID can stand side by side since somebody who is
invited to single days has an event for each (``test_single_days_of_a_series.py``). Here the
organizer moves the series, cancels it, invites to all of it, or takes a day out, the mails overtake
each other, and the guest answers an old one. The meetings that are on are read where everybody
reads them: in the guest's free/busy.

The series is the Monday club from 27 July 2026, 09:00 to 10:00 UTC; the day is 3 August.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from email import message_from_bytes
from email.policy import default
from typing import Any

import pytest

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.store import SpecialFolder
from scenarios.devices import (
    EasItem,
    EwsItem,
    World,
    ews_strings,
    mac_availability,
    mac_occurrence,
    mac_update_ok,
    occurrence_edit,
    occurrence_item,
    set_field,
)
from scenarios.mail_flows import mac_fetch_mime

UID, CAROL = "monday-club@remote.example", "carol@remote.example"
DAY, NEXT = "20260803T090000Z", "20260810T090000Z"
WEEKLY = "FREQ=WEEKLY;BYDAY=MO;COUNT=3"
ALL_DAY = ("X-MICROSOFT-CDO-ALLDAYEVENT:TRUE",)
SERIES = ["27 09:00", "03 09:00", "10 09:00"]


def _vevent(
    start: str,
    *,
    of: str | None = DAY,
    seq: int = 0,
    sent: int = 0,
    title: str = "Club",
    more: tuple[str, ...] = (),
    zone: str = "",
) -> str:
    """A VEVENT of an hour (of a day, for a bare date); ``of`` is its RECURRENCE-ID, None for the
    series, and ``sent`` the minute after nine it was sent at. Times are in UTC, or in ``zone``."""

    def said(name: str, when: str) -> str:
        if "T" not in when:
            return f"{name};VALUE=DATE:{when}"
        return f"{name}:{when}" if when.endswith("Z") else f"{name};TZID={zone}:{when}"

    form = "%Y%m%dT%H%M%S" if "T" in start else "%Y%m%d"
    lasts = timedelta(hours=1) if "T" in start else timedelta(days=1)
    ends = f"{datetime.strptime(start.rstrip('Z'), form) + lasts:{form}}"
    lines = [
        "BEGIN:VEVENT", f"UID:{UID}", f"DTSTAMP:20260721T09{sent:02d}00Z", f"SEQUENCE:{seq}",
        said("DTSTART", start), said("DTEND", ends + "Z" * start.endswith("Z")),
        *([said("RECURRENCE-ID", of)] if of else []), *more, f"SUMMARY:{title}",
        f"ORGANIZER:mailto:{CAROL}", "ATTENDEE;RSVP=TRUE:mailto:user-a@example.org", "END:VEVENT",
    ]  # fmt: skip
    return "\r\n".join(lines)


def _all(*, seq: int = 0, sent: int = 0, more: tuple[str, ...] = ()) -> str:
    return _vevent("20260727T090000Z", of=None, seq=seq, sent=sent, more=(f"RRULE:{WEEKLY}", *more))


def _send(
    world: World, method: str, *events: str, folder: SpecialFolder = SpecialFolder.INBOX
) -> None:
    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Example//EN", f"METHOD:{method}"]
    ical = "\r\n".join([*head, *events, "END:VCALENDAR", ""])
    world.deliver_ical(ical, subject="Club", sender=CAROL, method=method, folder=folder)


async def _on(world: World) -> list[str]:
    """The meetings that take place, as ``"day hour:minute"``."""
    rows, _digits = await mac_availability(
        world.mac, world.address, "2026-07-20T00:00:00", "2026-08-20T00:00:00"
    )
    return [f"{start[8:10]} {start[11:16]}" for start, _end, _busy in rows]


async def _requests(world: World, folder: str = "Inbox") -> list[EasItem]:
    await world.iphone.sync(folder)
    return [
        mail
        for mail in world.iphone.view(folder)
        if (mail.get("MessageClass") or "").startswith("IPM.Schedule.Meeting.Request")
    ]


async def _answer(world: World, request: EasItem, response: int, folder: str = "Inbox") -> str:
    return (await world.iphone.respond(request.server_id, response, folder=folder))["Status"]


async def _accept_the_latest(world: World) -> None:
    assert await _answer(world, (await _requests(world))[-1], 1) == "1"


def _at(compact: str) -> str:
    """How the phone is told the RecurrenceId of a message."""
    return f"{datetime.strptime(compact, '%Y%m%dT%H%M%SZ'):%Y-%m-%dT%H:%M:%S.000Z}"


async def _events(world: World) -> dict[str, EasItem]:
    await world.iphone.sync("Calendar")
    return {event.get("StartTime") or "": event for event in world.iphone.view("Calendar")}


# --------------------------------------------------------------------------- #
# The same day under another name
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("changed", "on"),
    [
        pytest.param({"start": "20260803T100000Z", "of": "20260803T100000Z"}, "03 10:00",
                     id="the whole series is an hour later"),
        pytest.param({"start": "20260803", "of": DAY, "more": ALL_DAY}, "03 00:00",
                     id="Exchange makes the day an all-day event"),
        pytest.param({"start": "20260803", "of": "20260803"}, "03 00:00",
                     id="all days become all-day events"),
    ],
)  # fmt: skip
@pytest.mark.parametrize(
    ("day", "zone"),
    [
        pytest.param("20260803T090000Z", "", id="in UTC"),
        pytest.param("20260803T050000", "America/New_York", id="in New York"),
        pytest.param("20260803T180000", "Asia/Tokyo", id="in Tokyo"),
    ],
)
async def test_a_day_is_known_by_its_date(
    world: World, day: str, zone: str, changed: dict[str, Any], on: str
) -> None:
    """[MS-OXOCAL] 2.2.1.27: what Exchange finds the guest's item by holds the date of the day."""
    _send(world, "REQUEST", _vevent(day, of=day, zone=zone))
    await _accept_the_latest(world)
    _send(world, "REQUEST", _vevent(**changed, seq=1, sent=5))
    assert len(await _requests(world)) == 1  # (it replaces the first)
    await _accept_the_latest(world)
    assert await _on(world) == [on]
    _send(world, "CANCEL", _vevent(**changed, seq=2, sent=9))
    assert await _on(world) == []


@pytest.mark.parametrize("zone", ["Asia/Tokyo", "Europe/London"])
async def test_all_day_events_get_an_hour(world: World, zone: str) -> None:
    """Eight o'clock in Tokyo is still the day before in UTC."""
    _send(world, "REQUEST", _vevent("20260803", of="20260803"))
    await _accept_the_latest(world)
    at_eight = "20260803T080000"
    _send(world, "REQUEST", _vevent(at_eight, of=at_eight, zone=zone, seq=1, sent=5))
    assert len(await _events(world)) == 1


@pytest.mark.parametrize("zone", ["America/New_York", ""], ids=["in New York", "in UTC"])
async def test_two_evenings_in_new_york_are_two_days(world: World, zone: str) -> None:
    """Every evening at half past eight, which is the next date in UTC, and an hour earlier from
    now on: 4 August is not taken for 3 August, whose event stays until it is moved itself."""

    def evening(day: int, hour: int, *, seq: int = 0, sent: int = 0) -> str:
        at = f"202608{day:02d}T{hour}3000"
        if not zone:
            at = f"202608{day + (hour == 20):02d}T{(hour + 4) % 24:02d}3000Z"
        return _vevent(at, of=at, seq=seq, sent=sent, zone=zone)

    _send(world, "REQUEST", evening(3, 20))
    _send(world, "REQUEST", evening(4, 19, seq=1, sent=5))
    assert await _on(world) == ["04 00:30", "04 23:30"]
    _send(world, "REQUEST", evening(3, 19, seq=1, sent=5))
    assert await _on(world) == ["03 23:30", "04 23:30"]


# --------------------------------------------------------------------------- #
# Off the series, on for a day; the two are counted apart
# --------------------------------------------------------------------------- #


async def test_a_day_after_the_series_was_cancelled(world: World) -> None:
    """You need not come every week, just on 3 August. The cancelled series still shows."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260810T140000Z", of=NEXT, seq=1, sent=1))
    _send(world, "CANCEL", _all(seq=2, sent=5))
    assert await _on(world) == []
    _send(world, "REQUEST", _vevent(DAY, seq=1, sent=10))  # (its own, lower, count)
    await _accept_the_latest(world)
    assert await _on(world) == ["03 09:00"]
    # An invitation to a day from before the cancellation is out of date.
    (old,) = [
        r for r in await _requests(world, "Deleted Items") if r.get("RecurrenceId") == _at(NEXT)
    ]
    assert await _answer(world, old, 1, "Deleted Items") == "2"
    assert await _on(world) == ["03 09:00"]
    _send(world, "CANCEL", _vevent(DAY, seq=2, sent=15))
    assert await _on(world) == []

    # The whole series is on again, 3 August with it, and no day beside it.
    _send(world, "REQUEST", _all(seq=3, sent=20))
    assert [event.get("StartTime") for event in (await _events(world)).values()] == [
        "20260727T090000Z"
    ]
    assert await _on(world) == ["27 09:00", "03 09:00", "10 14:00"]


@pytest.mark.parametrize("counted", ["the series was changed more often", "the day was"])
async def test_a_day_cancelled_with_its_series_and_mails_that_cross(
    world: World, counted: str
) -> None:
    """Which was sent later decides, never the SEQUENCE: each is counted by itself."""
    series, day = (7, 0) if counted.startswith("the series") else (1, 4)
    _send(world, "REQUEST", _vevent(DAY, seq=day))
    _send(world, "CANCEL", _vevent("20260727T090000Z", of=None, seq=series, sent=20))
    assert await _on(world) == []
    assert await _requests(world) == []  # (nothing is left to be answered)
    _send(world, "REQUEST", _vevent(DAY, seq=day + 1, sent=10))  # sent before the cancellation
    assert await _on(world) == []
    _send(world, "REQUEST", _vevent(DAY, seq=day + 2, sent=30))
    assert await _on(world) == ["03 09:00"]
    _send(world, "CANCEL", _vevent("20260727T090000Z", of=None, seq=series + 1, sent=25))
    assert await _on(world) == ["03 09:00"]


@pytest.mark.parametrize("last", ["the invitation", "the cancellation"])
async def test_off_the_series_and_on_for_a_day_in_one_second(world: World, last: str) -> None:
    """One click of the organizer's makes both mails, and they arrive in any order. The day is on
    the calendar, or its invitation is still in the Inbox."""
    _send(world, "REQUEST", _all())
    mails = [("CANCEL", _all(seq=1, sent=5)), ("REQUEST", _vevent(DAY, seq=1, sent=5))]
    for method, event in mails if last == "the invitation" else reversed(mails):
        _send(world, method, event)
    if last == "the cancellation":
        await _accept_the_latest(world)
    assert await _on(world) == ["03 09:00"]


# --------------------------------------------------------------------------- #
# The answer is about the event it is given on
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("response", "left"), [(1, ["03 09:00", "05 18:00"]), (3, ["05 18:00"])])
async def test_an_answer_on_the_day_leaves_the_meeting_beside_it(
    world: World, response: int, left: list[str]
) -> None:
    """The meeting repeats no more and is on 5 August; the day of 3 August still stands."""
    _send(world, "REQUEST", _vevent(DAY, seq=1))
    _send(world, "REQUEST", _vevent("20260805T180000Z", of=None, seq=2, sent=5, title="Dinner"))
    day = (await _events(world))[DAY]
    assert await _answer(world, day, response, "Calendar") == "1"
    events = await _events(world)
    assert events["20260805T180000Z"].get("ResponseType") == "5"
    assert await _on(world) == left


async def test_an_answer_on_a_day_put_back_from_deleted_items(world: World) -> None:
    _send(world, "REQUEST", _vevent(DAY))
    await world.iphone.delete("Calendar", (await _events(world))[DAY].server_id)
    _send(world, "REQUEST", _all(seq=1, sent=5))
    (trashed,) = [
        item for item in await world.mac_2013.items("deleteditems") if item.subject == "Club"
        and item.item_class.startswith("IPM.Appointment")
    ]  # fmt: skip
    await world.mac_2013.move(trashed, "calendar")
    assert await _answer(world, (await _events(world))[DAY], 3, "Calendar") == "1"
    assert list(await _events(world)) == ["20260727T090000Z"]


# --------------------------------------------------------------------------- #
# The series takes the day in
# --------------------------------------------------------------------------- #


async def _accepted_day(world: World, **more: str) -> EwsItem:
    _send(world, "REQUEST", _vevent(DAY))
    await _accept_the_latest(world)
    (day,) = await world.mac_2013.items("calendar")
    return day


async def test_what_the_guest_gave_a_day_goes_with_it(world: World) -> None:
    """The day becomes an exception, which holds no files and no categories: the series does."""
    day = await _accepted_day(world)
    added = await world.mac_2013.ews.call(
        f'<m:CreateAttachment><m:ParentItemId Id="{day.item_id}"/><m:Attachments>'
        "<t:FileAttachment><t:Name>recipe.txt</t:Name><t:Content>Y2FrZQ==</t:Content>"
        "</t:FileAttachment></m:Attachments></m:CreateAttachment>"
    )
    assert added.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"
    (day,) = await world.mac_2013.items("calendar")
    fields = {
        "item:Categories": "<t:Categories><t:String>Family</t:String></t:Categories>",
        "item:Sensitivity": "<t:Sensitivity>Private</t:Sensitivity>",
        "item:ReminderMinutesBeforeStart": "<t:ReminderMinutesBeforeStart>45"
        "</t:ReminderMinutesBeforeStart>",
        "calendar:LegacyFreeBusyStatus": "<t:LegacyFreeBusyStatus>Free</t:LegacyFreeBusyStatus>",
    }
    await mac_update_ok(
        world.mac_2013,
        day,
        *(set_field(uri, value, element="CalendarItem") for uri, value in fields.items()),
        send="SendToNone",
    )

    _send(world, "REQUEST", _all(seq=1, sent=5))

    (series,) = await world.mac_2013.items("calendar")
    (file,) = await world.mac_2013.attachments(series)
    assert (file.name, file.content) == ("recipe.txt", b"cake")
    third = occurrence_item(await mac_occurrence(world.mac_2013, series, 2))
    assert ews_strings(third, "Categories") == ["Family"]
    given = ("MyResponseType", "Sensitivity", "ReminderMinutesBeforeStart", "LegacyFreeBusyStatus")
    assert [third.fields.get(name) for name in given] == ["Accept", "Private", "45", "Free"]
    other = occurrence_item(await mac_occurrence(world.mac_2013, series, 1))
    assert [other.fields.get(name) for name in given] == [
        "NoResponseReceived", "Normal", None, "Tentative",
    ]  # fmt: skip


async def test_an_all_day_day_stays_one(world: World) -> None:
    _send(world, "REQUEST", _vevent("20260803", seq=1, title="Club outing"))
    _send(world, "REQUEST", _all(sent=5))
    (series,) = await world.mac_2013.items("calendar")
    third = occurrence_item(await mac_occurrence(world.mac_2013, series, 2))
    assert (third.fields["Subject"], third.fields["IsAllDayEvent"]) == ("Club outing", "true")


@pytest.mark.parametrize("arrives", ["the day first", "the series first"])
@pytest.mark.parametrize(
    "before",
    [
        pytest.param((_all(), _vevent("20260803T140000Z")), id="moved"),
        pytest.param((_all(more=(f"EXDATE:{DAY}",)),), id="off"),
    ],
)
async def test_the_later_message_about_the_day_stands(
    world: World, before: tuple[str, ...], arrives: str
) -> None:
    """The series says 3 August is another day than the others; the day's own invitation, sent
    later, says it is as usual."""
    messages = [before, (_vevent(DAY, seq=2, sent=10),)]
    for events in messages if arrives == "the series first" else reversed(messages):
        _send(world, "REQUEST", *events)
    assert await _on(world) == SERIES


@pytest.mark.parametrize("before", ["moved", "off"])
async def test_the_series_is_on_again_after_a_day_was_by_itself(world: World, before: str) -> None:
    """What the calendar keeps of 3 August from before the cancellation is no word of the new
    invitation: the last one about the day was that to the day alone."""
    _send(world, "REQUEST", _all())
    change = _vevent("20260803T140000Z", seq=1, sent=1)
    _send(world, "REQUEST" if before == "moved" else "CANCEL", change)
    _send(world, "CANCEL", _all(seq=2, sent=5))
    _send(world, "REQUEST", _vevent("20260803T110000Z", seq=3, sent=10))
    await _accept_the_latest(world)
    _send(world, "REQUEST", _all(seq=4, sent=15))
    assert await _on(world) == ["27 09:00", "03 11:00", "10 09:00"]
    (series,) = (await _events(world)).values()
    assert (series.exception(_at(DAY)) or {}).get("ResponseType") == "3"


@pytest.mark.parametrize("last", ["the series", "the day"])
async def test_a_day_of_the_series_before_it_moved_to_another_hour(world: World, last: str) -> None:
    """3 August was moved to the afternoon. Now all days are at ten, that one too: the mail about
    it is out of date, whether it is still in the Inbox or arrives late."""
    _send(world, "REQUEST", _all())
    all_at_ten = _vevent("20260727T100000Z", of=None, seq=2, sent=5, more=(f"RRULE:{WEEKLY}",))
    mails = [_vevent("20260803T140000Z", seq=1, sent=1), all_at_ten]
    for event in mails if last == "the series" else reversed(mails):
        _send(world, "REQUEST", event)
    at_ten = ["27 10:00", "03 10:00", "10 10:00"]
    assert await _on(world) == at_ten
    for folder in ("Inbox", "Deleted Items"):
        for old in await _requests(world, folder):
            if old.get("RecurrenceId"):
                assert (folder, last) != ("Inbox", "the series")
                assert await _answer(world, old, 1, folder) == "2"
                assert await _on(world) == at_ten


async def test_a_day_of_the_new_hour_overtakes_the_series(world: World) -> None:
    """All days are at ten from now on, but for 3 August: two mails, and the second is faster. The
    series that then comes has other days than the calendar held. The mail about 3 August is still
    in the Inbox, and its answer puts that day right."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260803T140000Z", of="20260803T100000Z", seq=2, sent=6))
    at_ten = _vevent("20260727T100000Z", of=None, seq=1, sent=5, more=(f"RRULE:{WEEKLY}",))
    _send(world, "REQUEST", at_ten)
    assert await _on(world) == ["27 10:00", "03 10:00", "10 10:00"]
    (day,) = [mail for mail in await _requests(world) if mail.get("RecurrenceId")]
    assert await _answer(world, day, 1) == "1"
    assert await _on(world) == ["27 10:00", "03 14:00", "10 10:00"]


@pytest.mark.parametrize("before", ["09:00", "11:00"])
async def test_a_change_that_went_to_junk_counts_once_it_is_accepted(
    world: World, before: str
) -> None:
    """The calendar follows no mail but what arrives in the Inbox. The answer to one found
    elsewhere names the new time, so the event has it too, and keeps the guest's own alert."""
    _send(world, "REQUEST", _all())
    if before == "11:00":
        _send(world, "REQUEST", _vevent("20260803T110000Z", seq=1, sent=1))
    await world.iphone.sync("Calendar")
    (series,) = world.iphone.view("Calendar")
    alert = occurrence_edit(_at(DAY), Reminder="30")
    await world.iphone.change("Calendar", series.server_id, alert)
    later = _vevent("20260803T140000Z", seq=2, sent=5)
    _send(world, "REQUEST", later, folder=SpecialFolder.JUNK)
    assert await _on(world) == ["27 09:00", f"03 {before}", "10 09:00"]
    (found,) = await _requests(world, "Junk Email")
    assert await _answer(world, found, 1, "Junk Email") == "1"
    assert await _on(world) == ["27 09:00", "03 14:00", "10 09:00"]
    (series,) = (await _events(world)).values()
    day = series.exception(_at(DAY)) or {}
    assert (day.get("ResponseType"), day.get("Reminder")) == ("3", "30")


async def test_each_day_has_a_version_of_its_own(world: World) -> None:
    """Some programs write into DTSTAMP when the day was last changed, and not when the mail was
    sent: on the day where it stands beside the series, and on its cancellation."""
    room = ("LOCATION:Room 2",)
    moved = _vevent("20260803T140000Z", seq=1, sent=10)
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", moved)
    _send(world, "REQUEST", _all(seq=1, sent=20, more=room), moved)
    _send(world, "CANCEL", _vevent("20260803T140000Z", seq=2, sent=10))
    assert await _on(world) == ["27 09:00", "10 09:00"]
    # The day has changed since, and the series has not.
    later = _vevent("20260803T160000Z", seq=3, sent=30)
    _send(world, "REQUEST", _all(seq=1, sent=20, more=room), later)
    assert await _on(world) == ["27 09:00", "03 16:00", "10 09:00"]
    _send(world, "REQUEST", moved)  # (late, and older)
    assert await _on(world) == ["27 09:00", "03 16:00", "10 09:00"]


async def test_a_day_the_guest_had_removed_is_cancelled_too(world: World) -> None:
    """The guest declined 3 August, which the organizer takes out as well. The invitation to it
    that the guest still finds in Deleted Items is an old one now, and brings nothing back."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260803T140000Z", seq=1, sent=1))
    (request,) = [r for r in await _requests(world) if r.get("RecurrenceId")]
    assert await _answer(world, request, 3) == "1"
    assert await _on(world) == ["27 09:00", "10 09:00"]
    _send(world, "CANCEL", _vevent("20260803T140000Z", seq=2, sent=5))
    (old,) = [r for r in await _requests(world, "Deleted Items") if r.get("RecurrenceId")]
    assert await _answer(world, old, 1, "Deleted Items") == "2"
    assert await _on(world) == ["27 09:00", "10 09:00"]


async def test_answering_an_older_message_about_all_days_leaves_a_removed_one_off(
    world: World,
) -> None:
    """The organizer's program counts 3 August by itself, but gives it the number of the series
    where it stands beside that: the message with the higher number is the older one."""
    moved = _vevent("20260803T140000Z", seq=5, sent=5)
    _send(world, "REQUEST", _all(seq=5, sent=5), moved)
    _send(world, "CANCEL", _vevent("20260803T140000Z", seq=2, sent=9))
    assert await _on(world) == ["27 09:00", "10 09:00"]
    await _accept_the_latest(world)
    assert await _on(world) == ["27 09:00", "10 09:00"]


async def test_a_day_answered_by_its_first_invitation_is_renamed_with_the_series(
    world: World,
) -> None:
    """Invited to 3 August, then to all days, the guest answers the first mail. That day has
    nothing of its own but the answer."""
    _send(world, "REQUEST", _vevent(DAY))
    _send(world, "REQUEST", _all(sent=5))
    (day,) = [mail for mail in await _requests(world) if mail.get("RecurrenceId")]
    assert await _answer(world, day, 1) == "1"
    dinner = _vevent(
        "20260727T090000Z", of=None, seq=1, sent=9, title="Dinner", more=(f"RRULE:{WEEKLY}",)
    )
    _send(world, "REQUEST", dinner)
    (series,) = (await _events(world)).values()
    entry = series.exception(_at(DAY)) or {}
    assert (series.subject, entry.get("ResponseType")) == ("Dinner", "3")
    assert entry.get("Subject") in (None, "Dinner")


async def test_the_same_message_about_the_series_again_is_no_news(world: World) -> None:
    """A mail server may deliver it twice. No device is sent the event anew."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260803T140000Z", seq=1, sent=1))
    room = ("LOCATION:Room 2",)
    whole = [_all(seq=2, sent=5, more=room), _vevent("20260803T140000Z", seq=2, sent=5, more=room)]
    _send(world, "REQUEST", *whole)
    assert len((await world.iphone.sync("Calendar")).added) == 1
    _send(world, "REQUEST", *whole)
    again = await world.iphone.sync("Calendar")
    assert not (again.added or again.changed or again.deleted)


async def test_an_older_message_of_the_series_does_not_undo_a_day(world: World) -> None:
    """The guest has the series. A change of the day overtakes one of the room of all days, which
    says the day as it was before."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260803T160000Z", seq=2, sent=11))
    room = _all(seq=1, sent=10, more=("LOCATION:Room 2",))
    _send(world, "REQUEST", room, _vevent("20260803T140000Z", seq=1, sent=10))
    assert await _on(world) == ["27 09:00", "03 16:00", "10 09:00"]
    (series,) = await world.mac_2013.items("calendar")
    assert series.fields["Location"] == "Room 2"


# --------------------------------------------------------------------------- #
# A day the organizer took out
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("told", [False, True], ids=["by the series alone", "and by a CANCEL"])
async def test_an_old_invitation_does_not_bring_a_removed_day_back(
    world: World, told: bool
) -> None:
    """A guest may take back their own No by accepting the old invitation after all, not this."""
    _send(world, "REQUEST", _all())
    _send(world, "REQUEST", _vevent("20260803T140000Z", seq=1, sent=1))
    if told:
        _send(world, "CANCEL", _vevent("20260803T140000Z", seq=2, sent=2))
    _send(world, "REQUEST", _all(seq=3, sent=5, more=("LOCATION:Room 2", f"EXDATE:{DAY}")))
    (old,) = [
        (request, folder)
        for folder in ("Inbox", "Deleted Items")
        for request in await _requests(world, folder)
        if request.get("RecurrenceId")
    ]
    assert await _answer(world, old[0], 1, old[1]) == "2"
    assert await _on(world) == ["27 09:00", "10 09:00"]
    assert [mail for mail in world.relayed() if mail.method == "REPLY"] == []

    _send(world, "REQUEST", _vevent("20260803T110000Z", seq=1, sent=9))  # on again, counted anew
    await _accept_the_latest(world)
    assert await _on(world) == ["27 09:00", "03 11:00", "10 09:00"]


async def test_an_answer_to_the_series_forgets_no_version(world: World) -> None:
    """Accepting the invitation to the series makes the copy anew; a late duplicate of an earlier
    change of the day is still older than the one the calendar has."""
    _send(world, "REQUEST", _all())
    first = _vevent("20260803T140000Z", seq=1, sent=1)
    for event in (first, _vevent("20260803T160000Z", seq=2, sent=2)):
        _send(world, "REQUEST", event)
    (series,) = [r for r in await _requests(world) if not r.get("RecurrenceId")]
    assert await _answer(world, series, 1) == "1"
    _send(world, "REQUEST", first)
    assert await _on(world) == ["27 09:00", "03 16:00", "10 09:00"]


async def test_a_new_room_for_all_days_leaves_the_question_about_one_open(world: World) -> None:
    """The guest has accepted the series, and not yet said whether two o'clock on 3 August will do.
    What the organizer mails about all days then says that again, and answers nothing."""
    _send(world, "REQUEST", _all())
    await _accept_the_latest(world)
    _send(world, "REQUEST", _vevent("20260803T140000Z", seq=1, sent=1))
    room = _all(seq=2, sent=5, more=("LOCATION:Room 2",))
    _send(world, "REQUEST", room, _vevent("20260803T140000Z", seq=2, sent=5, title="In Room 2"))
    assert [bool(r.get("RecurrenceId")) for r in await _requests(world)] == [True, False]

    # ...but when it moves the day once more, the question is another one.
    _send(world, "REQUEST", room, _vevent("20260803T160000Z", seq=3, sent=9))
    assert [bool(r.get("RecurrenceId")) for r in await _requests(world)][:-1] == [False]
    assert await _on(world) == ["27 09:00", "03 16:00", "10 09:00"]


# --------------------------------------------------------------------------- #
# Several days in one message
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("response", "said"), [(1, "ACCEPTED"), (3, "DECLINED")])
async def test_the_answer_to_several_days_is_about_each(
    world: World, response: int, said: str
) -> None:
    first = _vevent(DAY, more=("LOCATION:Room 2",))
    _send(world, "REQUEST", first, _vevent(NEXT, of=NEXT, title="Club, at the lake"))
    (request,) = await _requests(world)
    assert await _answer(world, request, response) == "1"
    answers = [
        [line for tag in ("RECURRENCE-ID", "SUMMARY", "LOCATION") for line in mail.lines(tag)]
        for mail in world.relayed()
        if mail.method == "REPLY" and said in mail.line("ATTENDEE")
    ]
    assert answers == [
        [f"RECURRENCE-ID:{DAY}", "SUMMARY:Club", "LOCATION:Room 2"],
        [f"RECURRENCE-ID:{NEXT}", "SUMMARY:Club\\, at the lake"],
    ]
    events = await _events(world)
    assert {start: event.get("ResponseType") for start, event in events.items()} == (
        {DAY: "3", NEXT: "3"} if response == 1 else {}
    )


@pytest.mark.parametrize(("response", "left"), [(1, ["03 09:00", "10 14:00"]), (3, ["10 14:00"])])
async def test_an_old_message_about_two_days_answers_the_one_it_is_still_right_about(
    world: World, response: int, left: list[str]
) -> None:
    _send(world, "REQUEST", _vevent(DAY), _vevent(NEXT, of=NEXT))
    _send(world, "REQUEST", _vevent("20260810T140000Z", of=NEXT, seq=1, sent=5))
    both = next(r for r in await _requests(world) if r.get("RecurrenceId") == _at(DAY))
    assert await _answer(world, both, response) == "1"
    assert await _on(world) == left
    answered = [mail.line("RECURRENCE-ID") for mail in world.relayed() if mail.method == "REPLY"]
    assert answered == [f"RECURRENCE-ID:{DAY}"]


async def test_an_invitation_to_two_days_waits_as_long_as_one_of_them_does(world: World) -> None:
    _send(world, "REQUEST", _vevent(DAY), _vevent(NEXT, of=NEXT))
    _send(world, "REQUEST", _vevent("20260803T140000Z", seq=1, sent=5))
    assert len(await _requests(world)) == 2
    _send(world, "CANCEL", _vevent("20260803T140000Z", seq=2, sent=7))
    (both,) = await _requests(world)
    _send(world, "REQUEST", _vevent("20260810T140000Z", of=NEXT, seq=1, sent=9))
    assert both.server_id not in [request.server_id for request in await _requests(world)]


@pytest.mark.parametrize("order", ["alone", "the outing first", "the ordinary day first"])
async def test_the_answer_names_an_all_day_outing_by_its_hour(world: World, order: str) -> None:
    """The series is at seven in the morning in Singapore, which is the day before in UTC, and is
    not all-day: the organizer finds the day by what the invitation called it (RFC 5546 3.2.3)."""
    zone = "Asia/Singapore"
    outing = _vevent("20260803", of="20260803T070000", zone=zone, more=ALL_DAY)
    ordinary = _vevent("20260810T070000", of="20260810T070000", zone=zone)
    days = {"alone": [outing], "the outing first": [outing, ordinary]}.get(order)
    _send(world, "REQUEST", *(days or [ordinary, outing]))
    await _accept_the_latest(world)
    said = sorted(
        (mail.line("RECURRENCE-ID"), mail.lines("DTSTART;")[0], bool(mail.lines("TZID")))
        for mail in world.relayed()
        if mail.method == "REPLY"
    )
    names = [("20260803T070000", ";VALUE=DATE:20260803")]
    if order != "alone":
        names.append(("20260810T070000", f";TZID={zone}:20260810T070000"))
    assert said == [(f"RECURRENCE-ID;TZID={zone}:{n}", f"DTSTART{at}", True) for n, at in names]


@pytest.mark.parametrize(
    ("day", "named"),
    [
        ({"start": DAY}, f"RECURRENCE-ID:{DAY}"),
        ({"start": "20260803", "more": ALL_DAY}, f"RECURRENCE-ID:{DAY}"),
        ({"start": "20260803", "of": "20260803"}, "RECURRENCE-ID;VALUE=DATE:20260803"),
    ],
    ids=["an hour", "an outing in a series that is not all-day", "a day of all-day events"],
)
async def test_a_day_saved_as_a_file_says_which_it_is(
    world: World, day: dict[str, Any], named: str
) -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.20. As a file without it, this would be the whole series."""
    _send(world, "REQUEST", _vevent(**day))
    (event,) = await world.mac.items("calendar")
    saved = message_from_bytes(await mac_fetch_mime(world.mac, event), policy=default)
    (ical,) = [p.get_content() for p in saved.walk() if p.get_content_type() == "text/calendar"]
    assert [line for line in ical.splitlines() if line.startswith("RECURRENCE-ID")] == [named]


@pytest.mark.parametrize("first", ["the endless one", "the outing"])
async def test_each_of_several_days_is_shown_as_it_is(world: World, first: str) -> None:
    """An all-day outing beside an ordinary day, and one that says no end, which is not placed."""
    endless = _vevent("20260817T090000Z", of="20260817T090000Z").replace("DTEND", "X-NONE")
    days = [_vevent("20260803", title="Outing"), _vevent(NEXT, of=NEXT), endless]
    _send(world, "REQUEST", *(days if first == "the outing" else reversed(days)))
    events = await _events(world)
    assert {
        event.subject: (event.get("StartTime"), event.get("EndTime"), event.get("AllDayEvent"))
        for event in events.values()
    } == {
        "Outing": ("20260803T000000Z", "20260804T000000Z", "1"),
        "Club": (NEXT, "20260810T100000Z", "0"),
    }


async def _cleared(world: World, which: int) -> None:
    """ "Remove from Calendar" on a cancellation in the Inbox."""
    cancellation = [
        item
        for item in await world.mac_2013.items("inbox")
        if item.item_class.endswith("Meeting.Canceled")
    ][which]
    response = await world.mac_2013.ews.call(
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:RemoveItem>'
        f'<t:ReferenceItemId Id="{cancellation.item_id}"/></t:RemoveItem></m:Items></m:CreateItem>'
    )
    assert response.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"


async def test_a_cancellation_of_several_days_is_cleared_with_them(world: World) -> None:
    days = [_vevent(DAY), _vevent(NEXT, of=NEXT, title="Club, at the lake")]
    _send(world, "REQUEST", *days)
    _send(world, "CANCEL", *(day.replace("SEQUENCE:0", "SEQUENCE:1") for day in days))
    assert [event.subject for event in (await _events(world)).values()] == [
        "Canceled: Club",
        "Canceled: Club, at the lake",
    ]
    await _cleared(world, 0)
    assert await _events(world) == {}


@pytest.mark.parametrize("of", [DAY, None], ids=["a single day", "the whole meeting"])
async def test_clearing_an_old_cancellation_keeps_the_meeting_that_is_on_again(
    world: World, of: str | None
) -> None:
    for method, version in (("REQUEST", 0), ("CANCEL", 1), ("REQUEST", 2)):
        _send(world, method, _vevent(DAY, of=of, seq=version, sent=version))
    await _accept_the_latest(world)
    await _cleared(world, 0)
    assert await _on(world) == ["03 09:00"]


# --------------------------------------------------------------------------- #
# How the day is named on the wire
# --------------------------------------------------------------------------- #


def _search(world: World) -> Element:
    search = Element("Search", "Search")
    store = search.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    both = store.add(Element("Search", "Query")).add(Element("Search", "And"))
    both.add(Element("AirSync", "Class", text="Calendar"))
    both.add(Element("AirSync", "CollectionId", text=world.iphone.folder_id("Calendar")))
    both.add(Element("Search", "FreeText", text="Club"))
    store.add(Element("Search", "Options")).add(Element("Search", "Range", text="0-9"))
    return search


async def test_only_a_sync_says_which_day_it_is(world: World) -> None:
    """[MS-ASAIRS] 2.2.2.25: the InstanceId is a child of ApplicationData "in a Sync command
    response"; the schemas of the other answers (checked for every answer here) have none."""
    _send(world, "REQUEST", _vevent(DAY))
    event = (await _events(world))[DAY]
    assert event.get("InstanceId") == "2026-08-03T09:00:00.000Z"
    found = await world.iphone.eas.send("Search", _search(world))
    fetched = await world.iphone.eas.fetch_item(world.iphone.folder_id("Calendar"), event.server_id)
    assert found is not None
    for answer in (found, fetched):
        assert _all_of(answer, "StartTime") == [DAY]
        assert _all_of(answer, "InstanceId") == []


def _all_of(element: Element, tag: str) -> list[str | None]:
    here = [element.text] if element.tag == tag else []
    return here + [text for child in element.children for text in _all_of(child, tag)]


async def test_the_phone_may_name_the_day_in_its_own_spelling(world: World) -> None:
    """The InstanceId of a MeetingResponse has punctuation; the iPhone's Sync writes it without."""
    _send(world, "REQUEST", _vevent(DAY))
    event = (await _events(world))[DAY]
    answer = await world.iphone.respond(event.server_id, 1, folder="Calendar", instance_id=DAY)
    assert answer["Status"] == "1"
    assert (await _events(world))[DAY].get("ResponseType") == "3"


async def test_a_day_with_a_name_that_is_no_time(world: World) -> None:
    """...is told to no device; the next message of the kind is about the same event, and a
    cancellation of it touches nothing else."""
    for sent, title in enumerate(("Club", "Club again")):
        _send(world, "REQUEST", _vevent(DAY, of="TODAY", seq=sent, sent=sent, title=title))
    (event,) = (await _events(world)).values()
    assert (event.subject, event.get("InstanceId")) == ("Club again", None)

    _send(world, "REQUEST", _all(seq=2, sent=5))
    _send(world, "REQUEST", _vevent(NEXT, of="TODAY", seq=3, sent=6))
    _send(world, "CANCEL", _vevent(NEXT, of="TODAY", seq=4, sent=7))
    assert await _on(world) == SERIES
    assert "1" in [r.get("InstanceType") for r in await _requests(world)]  # the series' waits on
