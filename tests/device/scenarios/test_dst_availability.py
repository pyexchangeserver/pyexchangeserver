"""The Mac's availability panel across the 25 October clock change.

A weekly 10:00 London meeting made on the iPhone is 09:00Z in summer and 10:00Z from 25 October.
The Mac's availability panel (EWS GetUserAvailability) must show every occurrence at its real
instant, whatever way the Mac spells the window: with a ``Z``, or -- as the .NET-style clients
write a local ``DateTime`` -- with a UTC offset (``+01:00`` while London is on BST).
"""

from __future__ import annotations

from xml.sax.saxutils import escape

import pytest

from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import World, mac_availability, recurring_event

LONDON = encode_timezone("Europe/London", year=2026)
START, END = "20260713T090000Z", "20260713T100000Z"  # Monday 13 July, 10:00 BST
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}

#: The occurrences around the change, as the Mac's panel lists them.
OCT_19 = ("2026-10-19T09:00:00Z", "2026-10-19T10:00:00Z", "Busy")  # BST: 10:00 London = 09:00Z
OCT_26 = ("2026-10-26T10:00:00Z", "2026-10-26T11:00:00Z", "Busy")  # GMT: 10:00 London = 10:00Z


async def _standup(world: World) -> None:
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup", START, END, uid="c20-dst", recurrence=WEEKLY_MONDAYS, timezone=LONDON
        ),
    )


async def test_c20_dst_every_occurrence_is_at_its_real_instant_either_side_of_the_change(
    world: World,
) -> None:
    await _standup(world)

    rows, digits = await mac_availability(
        world.mac, world.address, "2026-10-19T00:00:00Z", "2026-10-28T00:00:00Z", interval=60
    )

    assert rows == [OCT_19, OCT_26]
    busy = [index for index, digit in enumerate(digits) if digit == "2"]
    assert busy == [0 * 24 + 9, 7 * 24 + 10]  # hour slots from Mon 19 Oct 00:00Z


@pytest.mark.parametrize(
    ("window_start", "window_end", "expected"),
    [
        # A window written with UTC offsets, as a local DateTime of a London Mac is.
        ("2026-10-19T01:00:00+01:00", "2026-10-28T00:00:00+00:00", [OCT_19, OCT_26]),
        # ... the week after the change, in GMT.
        ("2026-10-26T00:00:00+00:00", "2026-10-27T00:00:00+00:00", [OCT_26]),
        # A New York Mac, EDT then EST (-04:00 / -05:00): 05:00 EDT and 04:00 EST are both 09:00Z.
        ("2026-10-19T05:00:00-04:00", "2026-10-20T05:00:00-04:00", [OCT_19]),
        ("2026-10-26T04:00:00-05:00", "2026-10-27T04:00:00-05:00", [OCT_26]),
    ],
    ids=["london-bst-to-gmt", "london-gmt", "new-york-edt", "new-york-est"],
)
async def test_c20_dst_a_window_with_a_utc_offset_is_honoured(
    world: World, window_start: str, window_end: str, expected: list[tuple[str, str, str]]
) -> None:
    await _standup(world)

    rows, digits = await mac_availability(
        world.mac, world.address, window_start, window_end, interval=60
    )

    assert rows == expected  # not "no window": the panel is not handed the whole calendar
    assert digits and set(digits) == {"0", "2"}  # and the merged view was built


# --------------------------------------------------------------------------- #
# The request's t:TimeZone ([MS-OXWAVLS] 3.1.4.1.3.19)
# --------------------------------------------------------------------------- #
#
# "The TimeZone element in the GetUserAvailabilityRequest WSDL message represents the time zone in
# which the DateTime values in the request are specified. The DateTime values that are returned by
# this protocol are also in this time zone." So a zone-less window is local to that zone, and the
# CalendarEvent times come back as zone-less local times in it (the spec's own example response:
# <StartTime>2008-01-21T11:30:00</StartTime>), while the merged free/busy digits are slots of the
# requested interval counted from the window's start.

#: The request's t:TimeZone for London ([MS-OXWAVLS] 3.1.4.1.3.19; bias: UTC = local + bias).
LONDON_SERIALIZABLE_TIME_ZONE = (
    "<t:TimeZone><t:Bias>0</t:Bias>"
    "<t:StandardTime><t:Bias>0</t:Bias><t:Time>02:00:00</t:Time><t:DayOrder>5</t:DayOrder>"
    "<t:Month>10</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:StandardTime>"
    "<t:DaylightTime><t:Bias>-60</t:Bias><t:Time>01:00:00</t:Time><t:DayOrder>5</t:DayOrder>"
    "<t:Month>3</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:DaylightTime></t:TimeZone>"
)
#: New York: Windows bias 300 (UTC-5), back to standard time the first Sunday of November at 02:00,
#: forward the second Sunday of March at 02:00.
NEW_YORK_SERIALIZABLE_TIME_ZONE = (
    "<t:TimeZone><t:Bias>300</t:Bias>"
    "<t:StandardTime><t:Bias>0</t:Bias><t:Time>02:00:00</t:Time><t:DayOrder>1</t:DayOrder>"
    "<t:Month>11</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:StandardTime>"
    "<t:DaylightTime><t:Bias>-60</t:Bias><t:Time>02:00:00</t:Time><t:DayOrder>2</t:DayOrder>"
    "<t:Month>3</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:DaylightTime></t:TimeZone>"
)
#: What the Mac test client sends: Bias 0 and the same do-nothing transition twice -- plain UTC.
UTC_SERIALIZABLE_TIME_ZONE = (
    "<t:TimeZone><t:Bias>0</t:Bias>"
    "<t:StandardTime><t:Bias>0</t:Bias><t:Time>00:00:00</t:Time><t:DayOrder>1</t:DayOrder>"
    "<t:Month>1</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:StandardTime>"
    "<t:DaylightTime><t:Bias>0</t:Bias><t:Time>00:00:00</t:Time><t:DayOrder>1</t:DayOrder>"
    "<t:Month>1</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:DaylightTime></t:TimeZone>"
)

NEW_YORK = encode_timezone("America/New_York", year=2026)
WEEKLY_WEDNESDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "8", "FirstDayOfWeek": "0"}

Rows = list[tuple[str, str, str]]


async def _availability(
    world: World, zone_xml: str, start: str, end: str, *, interval: int = 60
) -> tuple[Rows, str]:
    """A raw GetUserAvailability for the world's own mailbox: the CalendarEvent rows as written
    on the wire, and the MergedFreeBusy digits."""
    body = (
        "<m:GetUserAvailabilityRequest>"
        f"{zone_xml}"
        "<m:MailboxDataArray><t:MailboxData><t:Email>"
        f"<t:Address>{escape(world.address)}</t:Address></t:Email>"
        "<t:AttendeeType>Required</t:AttendeeType></t:MailboxData></m:MailboxDataArray>"
        "<t:FreeBusyViewOptions><t:TimeWindow>"
        f"<t:StartTime>{start}</t:StartTime><t:EndTime>{end}</t:EndTime>"
        f"</t:TimeWindow><t:MergedFreeBusyIntervalInMinutes>{interval}"
        "</t:MergedFreeBusyIntervalInMinutes>"
        "<t:RequestedView>FreeBusyMerged</t:RequestedView></t:FreeBusyViewOptions>"
        "</m:GetUserAvailabilityRequest>"
    )
    response = await world.mac.ews.call(body)
    answer = response.find(f"{{{NS_M}}}FreeBusyResponseArray/{{{NS_M}}}FreeBusyResponse")
    assert answer is not None
    view = answer.find(f"{{{NS_M}}}FreeBusyView")
    assert view is not None
    rows = [
        (
            event.findtext(f"{{{NS_T}}}StartTime") or "",
            event.findtext(f"{{{NS_T}}}EndTime") or "",
            event.findtext(f"{{{NS_T}}}BusyType") or "",
        )
        for event in view.findall(f"{{{NS_T}}}CalendarEventArray/{{{NS_T}}}CalendarEvent")
    ]
    return rows, view.findtext(f"{{{NS_T}}}MergedFreeBusy") or ""


def _busy(digits: str) -> list[int]:
    return [index for index, digit in enumerate(digits) if digit == "2"]


async def _ny_wednesdays(world: World) -> None:
    """A New York 14:00-15:00 weekly Wednesday meeting (21 Oct is 18:00Z, 4 Nov 19:00Z)."""
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "NY sync", "20261021T180000Z", "20261021T190000Z", uid="c20-dst-ny",
            recurrence=WEEKLY_WEDNESDAYS, timezone=NEW_YORK,
        ),
    )  # fmt: skip


async def test_c20_dst_a_zone_less_window_is_local_to_the_request_time_zone(world: World) -> None:
    """London on BST: Monday 19 October 00:00 London is 23:00Z on the 18th, so the 10:00 London
    meeting (09:00Z) is the 11th hourly slot -- read as UTC it was the 10th."""
    await _standup(world)

    rows, digits = await _availability(
        world, LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-19T00:00:00", "2026-10-20T00:00:00"
    )

    assert _busy(digits) == [10]
    assert len(digits) == 24
    # ... and the event comes back in the request's zone: zone-less London local time.
    assert rows == [("2026-10-19T10:00:00", "2026-10-19T11:00:00", "Busy")]


async def test_c20_dst_a_london_request_on_a_gmt_date_is_local_too(world: World) -> None:
    await _standup(world)

    rows, digits = await _availability(
        world, LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-26T00:00:00", "2026-10-27T00:00:00"
    )

    assert _busy(digits) == [10]  # GMT: London midnight is 00:00Z
    assert rows == [("2026-10-26T10:00:00", "2026-10-26T11:00:00", "Busy")]


async def test_c20_dst_a_window_spanning_the_change_uses_each_ends_own_offset(
    world: World,
) -> None:
    """Mon 19 Oct 00:00 BST (23:00Z on the 18th) to Tue 27 Oct 00:00 GMT is 193 elapsed hours (the
    25 Oct day has 25): Monday's meeting is slot 10, the 26th's (10:00Z) is slot 179, and both
    read 10:00 on a London wall clock."""
    await _standup(world)

    rows, digits = await _availability(
        world, LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-19T00:00:00", "2026-10-27T00:00:00"
    )

    assert len(digits) == 193
    assert _busy(digits) == [10, 179]
    assert rows == [
        ("2026-10-19T10:00:00", "2026-10-19T11:00:00", "Busy"),
        ("2026-10-26T10:00:00", "2026-10-26T11:00:00", "Busy"),
    ]


async def test_c20_dst_the_zone_less_hour_that_repeats_is_its_first_occurrence(
    world: World,
) -> None:
    """01:30 on 25 October happens twice in London; a zone-less 01:30 means the first (00:30Z)."""
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Night owl", "20261025T003000Z", "20261025T010000Z", uid="c20-dst-owl",
            recurrence={"Type": "0", "Interval": "1"}, timezone=LONDON,
        ),
    )  # fmt: skip

    rows, digits = await _availability(
        world, LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-25T01:00:00", "2026-10-25T03:00:00",
        interval=30,
    )  # fmt: skip

    assert _busy(digits)[:1] == [1]  # the window starts at 00:00Z; the event at 00:30Z is slot 1
    assert rows[0][0] == "2026-10-25T01:30:00"  # the first 01:30 (BST) on a London wall clock


async def test_c20_dst_a_new_york_request_in_the_week_between_the_changes(world: World) -> None:
    """London is on GMT, New York still on EDT (UTC-4): the London 10:00 Monday meeting (10:00Z)
    is 06:00 in New York, and New York's own Wednesday 14:00 meeting is 14:00 -- 18:00Z."""
    await _standup(world)
    await _ny_wednesdays(world)

    monday, monday_digits = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-26T00:00:00", "2026-10-27T00:00:00"
    )
    assert monday == [("2026-10-26T06:00:00", "2026-10-26T07:00:00", "Busy")]
    assert _busy(monday_digits) == [6]  # New York midnight is 04:00Z

    wednesday, wednesday_digits = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-28T00:00:00", "2026-10-29T00:00:00"
    )
    assert wednesday == [("2026-10-28T14:00:00", "2026-10-28T15:00:00", "Busy")]
    assert _busy(wednesday_digits) == [14]


async def test_c20_dst_new_york_after_its_own_change_is_five_hours_behind_utc(
    world: World,
) -> None:
    await _standup(world)
    await _ny_wednesdays(world)

    monday, monday_digits = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-11-02T00:00:00", "2026-11-03T00:00:00"
    )
    assert monday == [("2026-11-02T05:00:00", "2026-11-02T06:00:00", "Busy")]  # 10:00Z on EST
    assert _busy(monday_digits) == [5]  # New York midnight is 05:00Z
    wednesday, _ = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-11-04T00:00:00", "2026-11-05T00:00:00"
    )
    assert wednesday == [("2026-11-04T14:00:00", "2026-11-04T15:00:00", "Busy")]  # 19:00Z


async def test_c20_dst_a_new_york_window_across_its_own_change_has_a_25_hour_day(
    world: World,
) -> None:
    """Sat 31 Oct 00:00 EDT (04:00Z) to Mon 2 Nov 00:00 EST (05:00Z): 49 elapsed hours."""
    await _standup(world)

    rows, digits = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-31T00:00:00", "2026-11-02T00:00:00"
    )

    assert rows == []  # no Monday inside the window
    assert len(digits) == 49
    later, later_digits = await _availability(
        world, NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-31T00:00:00", "2026-11-03T00:00:00"
    )
    assert later == [("2026-11-02T05:00:00", "2026-11-02T06:00:00", "Busy")]
    assert len(later_digits) == 73 and _busy(later_digits) == [49 + 5]


@pytest.mark.parametrize(
    ("zone_xml", "start", "end", "first", "digit_index"),
    [
        # A window that names its own instant is read as given, whatever zone the request names:
        # Z, +00:00 and the New York / London offsets of the same midnight.
        (LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-19T00:00:00Z", "2026-10-20T00:00:00Z",
         "2026-10-19T10:00:00", 9),
        (LONDON_SERIALIZABLE_TIME_ZONE, "2026-10-19T01:00:00+01:00", "2026-10-20T01:00:00+01:00",
         "2026-10-19T10:00:00", 9),
        (NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-19T00:00:00Z", "2026-10-20T00:00:00Z",
         "2026-10-19T05:00:00", 9),
        (NEW_YORK_SERIALIZABLE_TIME_ZONE, "2026-10-19T05:00:00-04:00", "2026-10-20T05:00:00-04:00",
         "2026-10-19T05:00:00", 0),
    ],
    ids=["london-z", "london-offset", "new-york-z", "new-york-offset"],
)  # fmt: skip
async def test_c20_dst_a_window_that_carries_an_offset_is_unaffected_by_the_request_zone(
    world: World, zone_xml: str, start: str, end: str, first: str, digit_index: int
) -> None:
    await _standup(world)

    rows, digits = await _availability(world, zone_xml, start, end)

    assert _busy(digits) == [digit_index]  # slots count from the window's own start instant
    assert [row[0] for row in rows] == [first]  # shown in the request zone, per the spec


async def test_c20_dst_no_usable_time_zone_means_utc_as_before(world: World) -> None:
    """A flat-UTC zone (the test client's), a missing one and an unreadable one all read a
    zone-less window as UTC and answer in the Z form."""
    await _standup(world)
    unreadable = "<t:TimeZone><t:Bias>garbage</t:Bias></t:TimeZone>"

    for zone_xml in (UTC_SERIALIZABLE_TIME_ZONE, "", unreadable):
        rows, digits = await _availability(
            world, zone_xml, "2026-10-19T00:00:00", "2026-10-20T00:00:00"
        )
        assert rows == [OCT_19], zone_xml
        assert _busy(digits) == [9], zone_xml
