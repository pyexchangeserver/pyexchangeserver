"""Time zones: an event in another zone, and a weekly series across a DST change.

Catalogue: Calendar, "Time zones: event in another zone; weekly series across a DST change"
(oracle: wall-clock correct after DST). Both directions:

* iPhone -> Mac: the phone's event carries a London TimeZone blob; the Mac must be told that zone
  (``MeetingTimeZone`` in the 2007_SP1 dialect macOS speaks, ``StartTimeZone`` + Id in 2013).
* Mac -> iPhone: the Mac names London (``MeetingTimeZone`` / ``StartTimeZone`` / a zone-less time
  plus a ``TimeZoneContext``); the phone must be sent a London blob, because iOS expands the
  series in the blob's zone -- a zone-less item would drift by an hour after the 25 Oct change.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element as XmlElement

from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import decode_timezone_blob
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.timezones import duration_minutes
from scenarios.devices import World, weekly_occurrences_utc

LONDON_BLOB = encode_timezone("Europe/London", year=2026)
TOKYO_BLOB = encode_timezone("Asia/Tokyo", year=2026)
START_UTC, END_UTC = "20260713T090000Z", "20260713T100000Z"  # Mon 13 Jul, 10:00-11:00 BST


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _text(parent: XmlElement, path: str) -> str | None:
    return parent.findtext("/".join(_t(part) for part in path.split("/")))


def iphone_event(
    subject: str, uid: str, blob: str, start: str = START_UTC, end: str = END_UTC, *, weekly: bool
) -> Element:
    """What iOS sends for a new event: UTC instants plus the device's TimeZone blob."""
    data = Element("AirSync", "ApplicationData")
    for tag, value in (
        ("Timezone", blob),
        ("AllDayEvent", "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("UID", uid),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    if weekly:
        recurrence = data.add(Element("Calendar", "Recurrence"))
        for tag, value in (("Type", "1"), ("Interval", "1"), ("DayOfWeek", "2")):  # Mondays
            recurrence.add(Element("Calendar", tag, text=value))
    return data


LONDON_MEETING_TIME_ZONE = (
    '<t:MeetingTimeZone TimeZoneName="GMT Standard Time"><t:BaseOffset>PT0S</t:BaseOffset>'
    "<t:Standard><t:Offset>PT0S</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>October</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time></t:Standard>"
    "<t:Daylight><t:Offset>-PT1H</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>March</t:Month></t:RelativeYearlyRecurrence><t:Time>01:00:00</t:Time></t:Daylight>"
    "</t:MeetingTimeZone>"
)
WEEKLY_MONDAY = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
    "<t:NoEndRecurrence><t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)


def mac_event_fields(subject: str, zone_xml: str, *, start: str, end: str, weekly: bool) -> str:
    """A t:CalendarItem body in schema order (Start, End, IsAllDayEvent, Recurrence, zone)."""
    return (
        f"<t:Subject>{subject}</t:Subject><t:Start>{start}</t:Start><t:End>{end}</t:End>"
        f"<t:IsAllDayEvent>false</t:IsAllDayEvent>{WEEKLY_MONDAY if weekly else ''}{zone_xml}"
    )


# -- iPhone -> Mac --------------------------------------------------------------------------------


async def test_c10_weekly_series_from_the_iphone_is_told_to_the_mac_in_london_time(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar", iphone_event("London standup", "c10-a", LONDON_BLOB, weekly=True)
    )

    on_the_mac = await world.mac.item("calendar", "London standup")  # macOS: Exchange2007_SP1

    zone = on_the_mac.node.find(_t("MeetingTimeZone"))
    assert zone is not None
    assert zone.get("TimeZoneName") == "GMT Standard Time"
    assert duration_minutes(_text(zone, "BaseOffset")) == 0
    assert duration_minutes(_text(zone, "Daylight/Offset")) == -60  # DST moves the clock forward
    assert _text(zone, "Standard/RelativeYearlyRecurrence/Month") == "October"
    assert _text(zone, "Daylight/RelativeYearlyRecurrence/Month") == "March"
    assert _text(zone, "Daylight/Time") == "01:00:00" and _text(zone, "Standard/Time") == "02:00:00"
    assert on_the_mac.fields["Start"] == "2026-07-13T09:00:00Z"  # item times stay UTC
    # The recurrence range starts on the London date of the first occurrence.
    assert _text(on_the_mac.node, "Recurrence/NoEndRecurrence/StartDate") == "2026-07-13Z"

    modern = await world.mac_2013.item("calendar", "London standup")
    start_zone = modern.node.find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == "GMT Standard Time"
    assert modern.fields["StartTimeZoneId"] == "GMT Standard Time"


async def test_c10_event_in_another_zone_from_the_iphone_reaches_the_mac_as_that_zone(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        iphone_event("Tokyo call", "c10-b", TOKYO_BLOB, "20260713T010000Z", "20260713T020000Z",
                     weekly=False),
    )  # fmt: skip

    on_the_mac = await world.mac.item("calendar", "Tokyo call")

    zone = on_the_mac.node.find(_t("MeetingTimeZone"))
    assert zone is not None and zone.get("TimeZoneName") == "Tokyo Standard Time"
    assert duration_minutes(_text(zone, "BaseOffset")) == -540  # UTC+9, bias direction
    assert zone.find(_t("Daylight")) is None  # no DST


# -- Mac -> iPhone --------------------------------------------------------------------------------


async def test_c10_weekly_series_from_the_mac_is_london_time_on_the_iphone(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        mac_event_fields(
            "Mac standup", LONDON_MEETING_TIME_ZONE, start="2026-07-13T09:00:00Z",
            end="2026-07-13T10:00:00Z", weekly=True,
        ),
    )  # fmt: skip

    (event,) = await world.iphone.sync("Calendar")

    blob = event.get("Timezone")
    assert blob
    rules = decode_timezone_blob(blob)
    assert rules.bias == 0 and rules.has_dst and rules.daylight_bias == -60
    assert event.get("StartTime") == START_UTC
    occurrences = weekly_occurrences_utc(blob, START_UTC, weeks=16)
    assert occurrences[14] == "20261019T090000Z"  # last BST Monday
    assert occurrences[15] == "20261026T100000Z"  # wall clock still 10:00 after the change


async def test_c10_weekly_series_from_a_2013_mac_with_a_zone_context_is_london_time(
    world: World,
) -> None:
    """The newer dialect, header form: zone-less local times under a TimeZoneContext."""
    context = (
        '<t:TimeZoneContext><t:TimeZoneDefinition Id="GMT Standard Time"/></t:TimeZoneContext>'
    )
    await world.mac_2013.create(
        "CalendarItem",
        mac_event_fields(
            "Modern standup", "", start="2026-07-13T10:00:00", end="2026-07-13T11:00:00",
            weekly=True,
        ),
        header_xml=context,
    )  # fmt: skip

    (event,) = await world.iphone.sync("Calendar")

    assert event.get("StartTime") == START_UTC  # 10:00 on the London clock, in UTC
    blob = event.get("Timezone")
    assert blob
    assert weekly_occurrences_utc(blob, START_UTC, weeks=16)[15] == "20261026T100000Z"


async def test_c10_weekly_series_from_a_2013_mac_with_start_timezone_is_london_time(
    world: World,
) -> None:
    """The newer dialect, element form: StartTimeZone/EndTimeZone Ids name the zone."""
    zones = '<t:StartTimeZone Id="GMT Standard Time"/><t:EndTimeZone Id="GMT Standard Time"/>'
    await world.mac_2013.create(
        "CalendarItem",
        mac_event_fields(
            "Zoned standup", zones, start="2026-07-13T09:00:00Z", end="2026-07-13T10:00:00Z",
            weekly=True,
        ),
    )  # fmt: skip

    (event,) = await world.iphone.sync("Calendar")

    blob = event.get("Timezone")
    assert blob
    assert weekly_occurrences_utc(blob, START_UTC, weeks=16)[15] == "20261026T100000Z"


async def test_c10_mac_event_with_no_zone_is_unchanged_on_the_iphone(world: World) -> None:
    """No zone information, no change: the item carries no TimeZone, exactly as before."""
    await world.mac.create(
        "CalendarItem",
        mac_event_fields(
            "Zone-less", "", start="2026-07-13T09:00:00Z", end="2026-07-13T10:00:00Z", weekly=True
        ),
    )

    (event,) = await world.iphone.sync("Calendar")

    assert event.get("Timezone") is None
    assert event.get("StartTime") == START_UTC
