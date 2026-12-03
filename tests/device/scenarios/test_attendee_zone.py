"""b19-02: the attendee's copy of a meeting organized on this server keeps the organizer's zone.

In the first iPhone sitting: user-b organized a meeting over EWS with
``t:StartTimeZone Id="GMT Standard Time"``; user-b's copy served that zone, user-a's copy served
``Id="UTC"``, and the ``email:MeetingRequest`` sent to the iPhone carried an all-zero ``TimeZone``
blob. Times were right (UTC instants) but a zone-less copy cannot follow the organizer across a DST
change, and a weekly series drifts an hour.

The zone was lost on the way OUT: only a RECURRING meeting was mailed as local time + ``TZID`` +
``VTIMEZONE``; a single one went out as UTC-Z. [MS-OXCICAL] 2.1.3.1.1.20.8 / .10: a non-recurring
non-all-day appointment SHOULD be "a local time with a TZID parameter" referencing the VTIMEZONE of
its zone. The local attendee's copy is built from that very message (the same ``deliver`` path
inbound SMTP uses), so the iMIP an external attendee gets and what the local one's phone and Mac
are served are one fix.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apple_clients import mac_ews
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import decode_timezone_blob
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    DEFAULT_ADDRESS,
    SECOND_ADDRESS,
    Mac,
    Mail,
    World,
    mac_update,
    meeting,
    set_field,
    weekly_occurrences_utc,
)

EXTERNAL = "sam@gmail.example"
MONDAY = "2026-07-13"

#: (the organizer's Windows zone Id, its IANA key, the compact UTC instant of 10:00 local on
#: Monday 13 July 2026). All three observe DST, and all three change inside the weeks checked.
ZONES = [
    pytest.param("GMT Standard Time", "Europe/London", "20260713T090000Z", id="london"),
    pytest.param("Pacific Standard Time", "America/Los_Angeles", "20260713T170000Z", id="pacific"),
    pytest.param("W. Europe Standard Time", "Europe/Berlin", "20260713T080000Z", id="w-europe"),
]

WEEKLY = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
    f"<t:NoEndRecurrence><t:StartDate>{MONDAY}Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _xs(compact: str) -> str:
    """``20260713T090000Z`` -> ``2026-07-13T09:00:00Z``."""
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}T{compact[9:11]}:{compact[11:13]}:00Z"


def _organizer(world: World) -> Mac:
    """user-b's Mac speaking the 2013 dialect: zone Ids and ``StartTimeZone`` definitions."""
    return Mac(mac_ews(world.server, SECOND_ADDRESS, version="Exchange2013_SP1"))


async def _organize(
    world: World, subject: str, windows_zone: str, start_utc: str, *, weekly: bool
) -> None:
    """user-b creates the meeting in ``windows_zone`` and invites user-a and an external person."""
    end_utc = start_utc[:9] + f"{int(start_utc[9:11]) + 1:02d}" + start_utc[11:]
    zones = (
        f'<t:StartTimeZone Id="{windows_zone}"/><t:EndTimeZone Id="{windows_zone}"/>'
        if windows_zone
        else ""
    )
    (message,) = await _organizer(world).ews.create_calendar_meeting(
        subject,
        _xs(start_utc),
        _xs(end_utc),
        required=[DEFAULT_ADDRESS, EXTERNAL],
        recurrence_xml=WEEKLY if weekly else "",
        zone_xml=zones,
    )
    assert message.get("ResponseClass") == "Success"


def _zone_ids(item_node, name: str = "StartTimeZone") -> str | None:  # noqa: ANN001
    zone = item_node.find(_t(name))
    return zone.get("Id") if zone is not None else None


def _expected_blob_rules(iana: str):  # noqa: ANN202
    return decode_timezone_blob(encode_timezone(iana, year=2026))


def _tzid_lines(mail: Mail) -> tuple[str, str]:
    """``(TZID, DTSTART's wall time)`` of the message; asserts that a VTIMEZONE of that TZID travels
    with it and that DTEND is in the same zone."""
    start = re.search(r"^DTSTART;TZID=([^:\n]+):(\d{8}T\d{6})$", mail.ical, re.MULTILINE)
    assert start is not None, f"DTSTART is not a local time with a TZID:\n{mail.lines('DTSTART')}"
    tzid, wall = start.groups()
    assert f"BEGIN:VTIMEZONE\nTZID:{tzid}\n" in mail.ical
    assert f"DTEND;TZID={tzid}:" in mail.ical
    return tzid, wall


def _oracle_weekly(iana: str, weeks: int) -> list[str]:
    """Every Monday 10:00 on the organizer's clock, as the UTC instant the zone gives it then."""
    zone = ZoneInfo(iana)
    first = datetime(2026, 7, 13, 10, 0)
    return [
        (first + timedelta(weeks=week))
        .replace(tzinfo=zone)
        .astimezone(ZoneInfo("UTC"))
        .strftime("%Y%m%dT%H%M%SZ")
        for week in range(weeks)
    ]


# -- a single meeting ---------------------------------------------------------------------------


@pytest.mark.parametrize(("windows_zone", "iana", "start_utc"), ZONES)
async def test_b19_a_single_meeting_keeps_the_organizers_zone_on_every_attendees_copy(
    world_ab: World, windows_zone: str, iana: str, start_utc: str
) -> None:
    await _organize(world_ab, "Zoned one-off", windows_zone, start_utc, weekly=False)

    # The organizer's own copy names the zone it was made in ...
    mine = await _organizer(world_ab).item("calendar", "Zoned one-off")
    assert _zone_ids(mine.node) == windows_zone

    # ... the iMIP both attendees were sent says it in local time with a VTIMEZONE ...
    (local_mail,) = [m for m in world_ab.received(DEFAULT_ADDRESS) if m.method == "REQUEST"]
    (external_mail,) = world_ab.relayed()
    for mail in (local_mail, external_mail):
        tzid, wall = _tzid_lines(mail)
        assert wall == "20260713T100000"  # 10:00 on the organizer's clock
    assert _tzid_lines(local_mail) == _tzid_lines(external_mail)  # one message, two copies

    # ... so user-a's copy is in that zone too, on the Mac (EWS 2013 names it) ...
    theirs = await world_ab.mac_2013.item("calendar", "Zoned one-off")
    assert _zone_ids(theirs.node) == windows_zone
    assert _zone_ids(theirs.node, "EndTimeZone") == windows_zone
    assert theirs.fields["Start"] == _xs(start_utc)  # the instant is the organizer's, untouched

    # ... and on the phone: the appointment and the meeting request both carry the zone's blob.
    (appointment,) = (await world_ab.iphone.sync("Calendar")).added
    expected = _expected_blob_rules(iana)
    blob = appointment.get("Timezone")
    assert blob and decode_timezone_blob(blob) == expected
    assert appointment.get("StartTime") == start_utc
    (request,) = (await world_ab.iphone.sync("Inbox")).added
    assert request.data is not None
    meeting_request = request.data.find("MeetingRequest")
    assert meeting_request is not None
    request_zone = meeting_request.find("TimeZone")
    assert request_zone is not None and request_zone.text
    assert decode_timezone_blob(request_zone.text) == expected


# -- a weekly series across a DST change --------------------------------------------------------


@pytest.mark.parametrize(("windows_zone", "iana", "start_utc"), ZONES)
async def test_b19_a_weekly_series_lands_every_occurrence_on_the_organizers_clock(
    world_ab: World, windows_zone: str, iana: str, start_utc: str
) -> None:
    await _organize(world_ab, "Zoned weekly", windows_zone, start_utc, weekly=True)

    (external_mail,) = world_ab.relayed()
    assert _tzid_lines(external_mail)[1] == "20260713T100000"
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in external_mail.ical

    theirs = await world_ab.mac_2013.item("calendar", "Zoned weekly")
    assert _zone_ids(theirs.node) == windows_zone

    (appointment,) = (await world_ab.iphone.sync("Calendar")).added
    blob = appointment.get("Timezone")
    assert blob and decode_timezone_blob(blob) == _expected_blob_rules(iana)
    # What the phone does with it: keep the first occurrence's local time of day in the item's
    # zone, week after week. 20 weeks cross the DST change of all three zones (25 Oct / 1 Nov).
    assert weekly_occurrences_utc(blob, start_utc, weeks=20) == _oracle_weekly(iana, 20)


# -- an update and a cancellation keep it -------------------------------------------------------


async def test_b19_an_update_and_a_cancellation_are_written_in_the_organizers_zone_too(
    world_ab: World,
) -> None:
    await _organize(
        world_ab, "Zoned update", "Pacific Standard Time", "20260713T170000Z", weekly=False
    )
    organizer = _organizer(world_ab)
    mine = await organizer.item("calendar", "Zoned update")

    # Moved to 11:00 Pacific (18:00Z): the REQUEST that follows (SEQUENCE 1) is local time again.
    new_start = set_field(
        "calendar:Start", "<t:Start>2026-07-13T18:00:00Z</t:Start>", element="CalendarItem"
    )
    new_end = set_field(
        "calendar:End", "<t:End>2026-07-13T19:00:00Z</t:End>", element="CalendarItem"
    )
    message = await mac_update(organizer, mine, new_start, new_end, send="SendToAllAndSaveCopy")
    assert message.get("ResponseClass") == "Success"
    requests = [m for m in world_ab.received(DEFAULT_ADDRESS) if m.method == "REQUEST"]
    updated = [m for m in requests if m.sequence == 1]
    assert len(updated) == 1
    assert _tzid_lines(updated[0])[1] == "20260713T110000"

    # Cancelled: the CANCEL says which meeting in the same words.
    mine = await organizer.item("calendar", "Zoned update")
    (cancelled,) = await organizer.ews.cancel_calendar_item(mine.item_id)
    assert cancelled.get("ResponseClass") == "Success"
    cancels = [m for m in world_ab.received(DEFAULT_ADDRESS) if m.method == "CANCEL"]
    assert len(cancels) == 1
    assert _tzid_lines(cancels[0])[1] == "20260713T110000"
    relayed_cancel = [m for m in world_ab.relayed() if m.method == "CANCEL"]
    assert len(relayed_cancel) == 1 and _tzid_lines(relayed_cancel[0])[1] == "20260713T110000"


# -- the iPhone as organizer --------------------------------------------------------------------


async def test_b19_a_single_meeting_an_iphone_organizes_in_london_goes_out_in_london_time(
    world_ab: World,
) -> None:
    london = encode_timezone("Europe/London", year=2026)
    await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Phone one-off",
            "20260713T090000Z",
            "20260713T100000Z",
            attendees=[SECOND_ADDRESS, EXTERNAL],
            timezone=london,
        ),
    )

    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    (to_external,) = world_ab.relayed()
    for mail in (to_b, to_external):
        assert _tzid_lines(mail)[1] == "20260713T100000"
    pyx_b = world_ab.others[SECOND_ADDRESS]
    theirs = await Mac(mac_ews(world_ab.server, SECOND_ADDRESS, version="Exchange2013_SP1")).item(
        "calendar", "Phone one-off"
    )
    assert _zone_ids(theirs.node) == "GMT Standard Time"
    assert (await pyx_b.item("calendar", "Phone one-off")).fields["Start"] == "2026-07-13T09:00:00Z"


# -- no zone, no change -------------------------------------------------------------------------


async def test_b19_a_meeting_nobody_gave_a_zone_is_still_written_in_utc(world_ab: World) -> None:
    await _organize(world_ab, "Zone-less", "", "20260713T090000Z", weekly=False)

    (external_mail,) = world_ab.relayed()
    assert external_mail.line("DTSTART") == "DTSTART:20260713T090000Z"
    assert "TZID" not in external_mail.ical and "VTIMEZONE" not in external_mail.ical
    theirs = await world_ab.mac_2013.item("calendar", "Zone-less")
    assert _zone_ids(theirs.node) == "UTC"
    assert theirs.fields["Start"] == "2026-07-13T09:00:00Z"


async def test_b19_a_meeting_an_iphone_in_utc_organizes_is_still_written_in_utc(
    world_ab: World,
) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting(
            "UTC phone",
            "20260713T090000Z",
            "20260713T100000Z",
            attendees=[EXTERNAL],
            timezone=encode_timezone("UTC", year=2026),
        ),
    )
    (mail,) = world_ab.relayed()
    assert mail.line("DTSTART") == "DTSTART:20260713T090000Z"
    assert "VTIMEZONE" not in mail.ical


# -- an organizer outside this server ----------------------------------------------------------


async def test_b19_a_single_meeting_from_an_outside_organizer_in_a_zone_keeps_it_too(
    world: World,
) -> None:
    """The inbound half already stored a zone for any ``DTSTART;TZID`` -- a single one included --
    and this pins it, so the two halves (what we send, what we place) cannot drift apart."""
    vtimezone = [
        "BEGIN:VTIMEZONE",
        "TZID:America/Los_Angeles",
        "BEGIN:DAYLIGHT",
        "DTSTART:19700308T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
        "TZOFFSETFROM:-0800",
        "TZOFFSETTO:-0700",
        "END:DAYLIGHT",
        "BEGIN:STANDARD",
        "DTSTART:19701101T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
        "TZOFFSETFROM:-0700",
        "TZOFFSETTO:-0800",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
    invite = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *vtimezone,
            "BEGIN:VEVENT",
            "UID:b19-outside-single",
            "SUMMARY:Pacific one-off",
            "DTSTART;TZID=America/Los_Angeles:20260713T100000",
            "DTEND;TZID=America/Los_Angeles:20260713T110000",
            "ORGANIZER;CN=Carol Example:mailto:carol@remote.example",
            "ATTENDEE;CN=Pyx;RSVP=TRUE:mailto:user-a@example.org",
            "SEQUENCE:0",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    await world.deliver_invite(invite, subject="Pacific one-off")

    (appointment,) = (await world.iphone.sync("Calendar")).added
    assert appointment.get("StartTime") == "20260713T170000Z"
    blob = appointment.get("Timezone")
    assert blob and decode_timezone_blob(blob) == _expected_blob_rules("America/Los_Angeles")
    on_the_mac = await world.mac_2013.item("calendar", "Pacific one-off")
    assert _zone_ids(on_the_mac.node) == "Pacific Standard Time"
