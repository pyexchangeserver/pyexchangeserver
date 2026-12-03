"""An external weekly invite keeps its wall-clock time across a DST change.

Catalogue: Calendar, "Attendee: external invite -> Inbox + tentative event" (and C10, "weekly series
across a DST change"). A weekly 10:00 Europe/London meeting arrives from Google/Outlook; the phone
must receive the event in LONDON time, because iOS expands an EAS recurrence in the item's zone: a
UTC blob would show the series at 09:00 (or 11:00) after the clocks change on 2026-10-25.
"""

from __future__ import annotations

from pyexchangeserver.content.wintz import decode_timezone_blob
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import World, weekly_occurrences_utc

START_UTC = "20260713T090000Z"  # Mon 13 Jul 2026, 10:00 BST


def weekly_london_invite(tzid: str = "Europe/London", vtimezone: list[str] | None = None) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *(vtimezone or []),
            "BEGIN:VEVENT",
            "UID:c16-london-weekly",
            "SUMMARY:London weekly",
            f"DTSTART;TZID={tzid}:20260713T100000",
            f"DTEND;TZID={tzid}:20260713T110000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "ORGANIZER;CN=Carol Example:mailto:carol@remote.example",
            "ATTENDEE;CN=Pyx;RSVP=TRUE:mailto:user-a@example.org",
            "SEQUENCE:0",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


async def test_c16_weekly_london_invite_reaches_the_iphone_in_london_time(world: World) -> None:
    await world.deliver_invite(weekly_london_invite(), subject="London weekly")

    (event,) = await world.iphone.sync("Calendar")  # the tentative appointment

    blob = event.get("Timezone")
    assert blob, "the phone was sent no TimeZone"
    rules = decode_timezone_blob(blob)
    assert rules.bias == 0 and rules.has_dst and rules.daylight_bias == -60
    assert event.get("StartTime") == START_UTC  # still a UTC instant
    # Wall-clock correct after the 25 Oct change: 10:00 London is 09:00Z in BST, 10:00Z in GMT.
    occurrences = weekly_occurrences_utc(blob, START_UTC, weeks=16)
    assert occurrences[0] == "20260713T090000Z"
    assert occurrences[14] == "20261019T090000Z"  # last BST Monday
    assert occurrences[15] == "20261026T100000Z"  # first GMT Monday: still 10:00 on the clock

    # The Mac is told the same zone (2007_SP1 dialect: MeetingTimeZone; 2013: StartTimeZone Id).
    on_the_mac = await world.mac.item("calendar", "London weekly")
    meeting_zone = on_the_mac.node.find(f"{{{NS_T}}}MeetingTimeZone")
    assert meeting_zone is not None and meeting_zone.get("TimeZoneName") == "GMT Standard Time"
    modern = await world.mac_2013.item("calendar", "London weekly")
    assert modern.fields["StartTimeZoneId"] == "GMT Standard Time"


async def test_c16_outlook_style_invite_with_windows_tzid_does_the_same(world: World) -> None:
    vtimezone = [
        "BEGIN:VTIMEZONE",
        "TZID:GMT Standard Time",
        "BEGIN:STANDARD",
        "DTSTART:16011028T020000",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
        "TZOFFSETFROM:+0100",
        "TZOFFSETTO:+0000",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010325T010000",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
        "TZOFFSETFROM:+0000",
        "TZOFFSETTO:+0100",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]
    await world.deliver_invite(
        weekly_london_invite("GMT Standard Time", vtimezone), subject="London weekly"
    )

    (event,) = await world.iphone.sync("Calendar")

    blob = event.get("Timezone")
    assert blob
    assert event.get("StartTime") == START_UTC
    assert weekly_occurrences_utc(blob, START_UTC, weeks=16)[15] == "20261026T100000Z"


async def test_c16_utc_invite_keeps_the_utc_blob(world: World) -> None:
    invite = weekly_london_invite().replace(
        "DTSTART;TZID=Europe/London:20260713T100000", "DTSTART:20260713T090000Z"
    )
    invite = invite.replace("DTEND;TZID=Europe/London:20260713T110000", "DTEND:20260713T100000Z")
    await world.deliver_invite(invite, subject="UTC weekly")

    (event,) = await world.iphone.sync("Calendar")

    blob = event.get("Timezone")
    assert blob
    assert decode_timezone_blob(blob).is_utc
