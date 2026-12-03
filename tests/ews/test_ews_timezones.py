"""EWS time-zone wire forms: parse (MeetingTimeZone / TimeZoneDefinition / Id) and emit."""

from __future__ import annotations

from xml.etree.ElementTree import Element

import pytest
from defusedxml import ElementTree as SafeET

from pyexchangeserver.content.calzone import (
    identify,
    name_only_zone,
    zone_for_name,
    zone_from_blob,
)
from pyexchangeserver.content.tzblob import encode_timezone, utc_blob
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule, decode_timezone_blob
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.timezones import (
    definition_xml,
    duration_minutes,
    item_zone,
    localize_naive,
    meeting_time_zone_xml,
    server_generation,
    xs_duration,
    zone_elements_xml,
    zone_from_definition,
    zone_from_id,
    zone_from_meeting_timezone,
)

YEAR = 2026

LONDON = TimeZoneRules(
    bias=0,
    standard_bias=0,
    daylight_bias=-60,
    standard_date=TransitionRule(month=10, day_of_week=0, week=5, hour=2, minute=0),
    daylight_date=TransitionRule(month=3, day_of_week=0, week=5, hour=1, minute=0),
)
PACIFIC = TimeZoneRules(
    bias=480,
    standard_bias=0,
    daylight_bias=-60,
    standard_date=TransitionRule(month=11, day_of_week=0, week=1, hour=2, minute=0),
    daylight_date=TransitionRule(month=3, day_of_week=0, week=2, hour=2, minute=0),
)


def _xml(fragment: str) -> Element:
    return SafeET.fromstring(f'<root xmlns:t="{NS_T}">{fragment}</root>')[0]


def _meeting_tz(name: str | None, base: str, standard: str, daylight: str) -> Element:
    """A t:MeetingTimeZone with RelativeYearly transitions (``<month>/<index>/<hh:mm>``)."""

    def change(tag: str, offset: str, spec: str) -> str:
        month, index, clock = spec.split("/")
        return (
            f"<t:{tag}><t:Offset>{offset}</t:Offset><t:RelativeYearlyRecurrence>"
            f"<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>{index}</t:DayOfWeekIndex>"
            f"<t:Month>{month}</t:Month></t:RelativeYearlyRecurrence>"
            f"<t:Time>{clock}:00</t:Time></t:{tag}>"
        )

    attr = f' TimeZoneName="{name}"' if name is not None else ""
    return _xml(
        f"<t:MeetingTimeZone{attr}><t:BaseOffset>{base}</t:BaseOffset>"
        f"{change('Standard', 'PT0S', standard)}{change('Daylight', '-PT1H', daylight)}"
        "</t:MeetingTimeZone>"
    )


# --------------------------------------------------------------------------- #
# Small parsers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("PT0S", 0),
        ("PT0H0M", 0),
        ("P0D", 0),
        ("PT8H", 480),
        ("-PT8H", -480),
        ("PT5H30M", 330),
        ("-PT3H30M", -210),
        ("PT60M", 60),
        ("P1DT1H", 1500),
    ],
)
def test_duration_minutes(text: str, minutes: int) -> None:
    assert duration_minutes(text) == minutes


@pytest.mark.parametrize("text", [None, "", "P", "PT", "8H", "-", "PTxH", "garbage"])
def test_duration_minutes_rejects_garbage(text: str | None) -> None:
    assert duration_minutes(text) is None


def test_xs_duration_round_trips() -> None:
    for minutes in (0, 60, -60, 480, -570, 345):
        assert duration_minutes(xs_duration(minutes)) == minutes


@pytest.mark.parametrize(
    ("version", "generation"),
    [
        ("Exchange2007", 2007),
        ("Exchange2007_SP1", 2007),
        ("Exchange2010", 2010),
        ("Exchange2010_SP2", 2010),
        ("Exchange2013", 2013),
        ("Exchange2013_SP1", 2013),
        ("V2016_04_13", 2013),
        ("SomethingNew", 2013),
        ("", 2013),
    ],
)
def test_server_generation(version: str, generation: int) -> None:
    assert server_generation(version) == generation


def test_localize_naive_values() -> None:
    london = zone_for_name("GMT Standard Time", YEAR)
    assert localize_naive("2026-07-13T10:00:00", london) == "2026-07-13T09:00:00Z"  # BST
    assert localize_naive("2026-12-14T10:00:00.000", london) == "2026-12-14T10:00:00Z"  # GMT
    # Already absolute, a date, garbage, or no zone: untouched.
    for value in ("2026-07-13T10:00:00Z", "2026-07-13T10:00:00+02:00", "2026-07-13", "nope"):
        assert localize_naive(value, london) == value
    assert localize_naive("2026-07-13T10:00:00", None) == "2026-07-13T10:00:00"


# --------------------------------------------------------------------------- #
# t:MeetingTimeZone (Exchange 2007)
# --------------------------------------------------------------------------- #


def test_meeting_timezone_with_a_known_name_uses_the_table() -> None:
    zone = zone_from_meeting_timezone(
        _xml('<t:MeetingTimeZone TimeZoneName="GMT Standard Time"/>'), YEAR
    )
    assert zone is not None
    assert zone.rules.has_dst and zone.rules.bias == 0 and zone.name == "GMT Standard Time"
    iana = zone_from_meeting_timezone(
        _xml('<t:MeetingTimeZone TimeZoneName="Europe/London"/>'), YEAR
    )
    assert iana is not None and iana.rules == zone.rules


def test_meeting_timezone_name_wins_over_contradicting_numbers() -> None:
    element = _meeting_tz("GMT Standard Time", "PT8H", "November/First/02:00", "March/Second/02:00")
    zone = zone_from_meeting_timezone(element, YEAR)
    assert zone is not None and zone.rules.bias == 0  # London, not the Pacific numbers


def test_meeting_timezone_from_base_offset_and_transitions() -> None:
    element = _meeting_tz(
        "Customized Time Zone", "PT8H", "November/First/02:00", "March/Second/02:00"
    )
    zone = zone_from_meeting_timezone(element, YEAR)
    assert zone is not None
    assert zone.rules == PACIFIC
    assert zone.name == "Customized Time Zone"
    assert identify(zone, YEAR).id == "Pacific Standard Time"  # recognised by its rules


def test_meeting_timezone_unnamed_rules_still_build_a_zone() -> None:
    zone = zone_from_meeting_timezone(
        _meeting_tz(None, "PT0S", "October/Last/02:00", "March/Last/01:00"), YEAR
    )
    assert zone is not None and zone.rules == LONDON


def test_meeting_timezone_east_positive_convention_is_flipped() -> None:
    """A Daylight offset of +1h means the writer used UTC = local - base (east positive)."""
    element = _xml(
        '<t:MeetingTimeZone TimeZoneName="X"><t:BaseOffset>-PT8H</t:BaseOffset>'
        "<t:Standard><t:Offset>PT0S</t:Offset><t:RelativeYearlyRecurrence>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>First</t:DayOfWeekIndex>"
        "<t:Month>November</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time></t:Standard>"
        "<t:Daylight><t:Offset>PT1H</t:Offset><t:RelativeYearlyRecurrence>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Second</t:DayOfWeekIndex>"
        "<t:Month>March</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time></t:Daylight>"
        "</t:MeetingTimeZone>"
    )
    zone = zone_from_meeting_timezone(element, YEAR)
    assert zone is not None and zone.rules == PACIFIC


def test_meeting_timezone_fixed_zone_and_absolute_date_fallback() -> None:
    fixed = zone_from_meeting_timezone(
        _xml(
            '<t:MeetingTimeZone TimeZoneName="Y">'
            "<t:BaseOffset>-PT9H</t:BaseOffset></t:MeetingTimeZone>"
        ),
        YEAR,
    )
    assert fixed is not None and fixed.rules.bias == -540 and not fixed.rules.has_dst
    absolute = zone_from_meeting_timezone(
        _xml(
            '<t:MeetingTimeZone TimeZoneName="Z"><t:BaseOffset>PT0S</t:BaseOffset>'
            "<t:Standard><t:Offset>PT0S</t:Offset><t:AbsoluteDate>2026-10-25</t:AbsoluteDate>"
            "<t:Time>02:00:00</t:Time></t:Standard>"
            "<t:Daylight><t:Offset>-PT1H</t:Offset><t:AbsoluteDate>2026-03-29</t:AbsoluteDate>"
            "<t:Time>01:00:00</t:Time></t:Daylight></t:MeetingTimeZone>"
        ),
        YEAR,
    )
    assert absolute is not None and absolute.rules == LONDON  # last Sunday of Oct / Mar 2026


def test_meeting_timezone_empty_or_unreadable_is_none_or_name_only() -> None:
    assert zone_from_meeting_timezone(_xml("<t:MeetingTimeZone/>"), YEAR) is None
    only_name = zone_from_meeting_timezone(
        _xml('<t:MeetingTimeZone TimeZoneName="Mars Standard Time"/>'), YEAR
    )
    assert only_name is not None and not only_name.rules_known
    junk = zone_from_meeting_timezone(
        _xml(
            '<t:MeetingTimeZone TimeZoneName="J">'
            "<t:BaseOffset>soon</t:BaseOffset></t:MeetingTimeZone>"
        ),
        YEAR,
    )
    assert junk is not None and not junk.rules_known  # name kept, rules not invented


# --------------------------------------------------------------------------- #
# t:TimeZoneDefinition (Exchange 2010+) and bare Ids
# --------------------------------------------------------------------------- #


def test_definition_with_a_known_id_ignores_the_inline_rules() -> None:
    zone = zone_from_definition(
        _xml('<t:StartTimeZone Id="Pacific Standard Time" Name="(UTC-08:00) Pacific"/>'), YEAR
    )
    assert zone is not None and zone.rules == PACIFIC and zone.name == "Pacific Standard Time"


def test_definition_display_name_is_tried_when_the_id_is_unknown() -> None:
    zone = zone_from_definition(
        _xml('<t:StartTimeZone Id="weird" Name="(UTC-08:00) Pacific Time (US &amp; Canada)"/>'),
        YEAR,
    )
    assert zone is not None and zone.rules == PACIFIC


def test_definition_inline_periods_and_transitions_round_trip() -> None:
    """What we emit for an unlisted zone parses back to the same rules."""
    fixed_rules = decode_timezone_blob(encode_timezone("Asia/Kathmandu", year=YEAR))
    fixed = _xml(definition_xml("t:StartTimeZone", "Custom", "(UTC+05:45) Custom", fixed_rules))
    zone = zone_from_definition(fixed, YEAR)
    assert zone is not None and zone.rules == fixed_rules and zone.name == "Custom"
    dst = _xml(definition_xml("t:StartTimeZone", "Custom DST", "(UTC-08:00) Custom", PACIFIC))
    zone = zone_from_definition(dst, YEAR)
    assert zone is not None and zone.rules == PACIFIC


def test_definition_with_only_an_unknown_id_is_name_only() -> None:
    zone = zone_from_definition(_xml('<t:StartTimeZone Id="Mars Standard Time"/>'), YEAR)
    assert zone is not None and not zone.rules_known and zone.name == "Mars Standard Time"
    assert zone_from_definition(_xml("<t:StartTimeZone/>"), YEAR) is None


def test_definition_with_garbage_children_does_not_raise() -> None:
    element = _xml(
        '<t:StartTimeZone Id="Q"><t:Periods><t:Period Bias="garbage" Id="x"/></t:Periods>'
        '<t:TransitionsGroups><t:TransitionsGroup Id="0"><t:RecurringDayTransition>'
        '<t:To Kind="Period">x</t:To><t:TimeOffset>junk</t:TimeOffset><t:Month>zz</t:Month>'
        "</t:RecurringDayTransition></t:TransitionsGroup></t:TransitionsGroups>"
        '<t:Transitions><t:Transition><t:To Kind="Group">0</t:To></t:Transition></t:Transitions>'
        "</t:StartTimeZone>"
    )
    zone = zone_from_definition(element, YEAR)
    assert zone is not None and not zone.rules_known  # falls back to the name


def test_zone_from_id() -> None:
    known = zone_from_id(" Eastern Standard Time ", YEAR)
    assert known is not None and known.rules.bias == 300
    unknown = zone_from_id("Nowhere", YEAR)
    assert unknown is not None and not unknown.rules_known
    assert zone_from_id("", YEAR) is None and zone_from_id(None, YEAR) is None


def test_item_zone_prefers_the_start_side() -> None:
    item = _xml(
        "<t:CalendarItem>"
        '<t:EndTimeZone Id="Pacific Standard Time"/>'
        "<t:StartTimeZoneId>Eastern Standard Time</t:StartTimeZoneId>"
        "</t:CalendarItem>"
    )
    zone = item_zone(item, YEAR)
    assert zone is not None and zone.rules.bias == 300
    assert item_zone(_xml("<t:CalendarItem/>"), YEAR) is None


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #


def _tags(fragments: list[str]) -> list[str]:
    return [_xml(fragment).tag.rsplit("}", 1)[-1] for fragment in fragments]


def test_zone_elements_by_request_generation() -> None:
    zone = zone_for_name("GMT Standard Time", YEAR)
    assert zone is not None
    before, after = zone_elements_xml(zone, 2007, YEAR)
    assert _tags(before) == ["MeetingTimeZone"] and after == []
    before, after = zone_elements_xml(zone, 2010, YEAR)
    assert _tags(before) == ["StartTimeZone", "EndTimeZone"] and after == []
    before, after = zone_elements_xml(zone, 2013, YEAR)
    assert _tags(before) == ["StartTimeZone", "EndTimeZone"]
    assert _tags(after) == ["StartTimeZoneId", "EndTimeZoneId"]
    assert [_xml(a).text for a in after] == ["GMT Standard Time"] * 2


def test_plain_utc_is_named_utc() -> None:
    """The anonymous UTC blob (an item nobody named a zone for) used to emit no zone
    elements; Exchange names the zone of such an item, ``UTC``, so every shape does."""
    zero = zone_from_blob(utc_blob())
    assert zero is not None
    before, after = zone_elements_xml(zero, 2013, YEAR)
    assert [_xml(e).get("Id") for e in before] == ["UTC", "UTC"]
    assert [_xml(e).text for e in after] == ["UTC", "UTC"]
    (meeting_zone,) = zone_elements_xml(zero, 2007, YEAR)[0]
    assert _xml(meeting_zone).get("TimeZoneName") == "UTC"
    assert zone_elements_xml(zero, 2007, YEAR)[1] == []


def test_meeting_timezone_xml_shape_and_round_trip() -> None:
    zone = zone_for_name("Pacific Standard Time", YEAR)
    assert zone is not None
    element = _xml(meeting_time_zone_xml(zone, identify(zone, YEAR)))
    assert element.get("TimeZoneName") == "Pacific Standard Time"
    assert [c.tag.rsplit("}", 1)[-1] for c in element] == ["BaseOffset", "Standard", "Daylight"]
    base = element.find(f"{{{NS_T}}}BaseOffset")
    assert base is not None and duration_minutes(base.text) == 480
    daylight = element.find(f"{{{NS_T}}}Daylight/{{{NS_T}}}Offset")
    assert daylight is not None and duration_minutes(daylight.text) == -60
    # Strip the name so the numbers alone must carry the zone.
    del element.attrib["TimeZoneName"]
    again = zone_from_meeting_timezone(element, YEAR)
    assert again is not None and again.rules == PACIFIC


def test_name_only_zone_emits_id_only_elements() -> None:
    zone = name_only_zone("Mars Standard Time")
    before, after = zone_elements_xml(zone, 2013, YEAR)
    start = _xml(before[0])
    assert start.get("Id") == "Mars Standard Time" and len(start) == 0
    (meeting,) = zone_elements_xml(zone, 2007, YEAR)[0]
    assert _xml(meeting).get("TimeZoneName") == "Mars Standard Time"
    assert len(_xml(meeting)) == 0
    assert [_xml(a).text for a in after] == ["Mars Standard Time"] * 2


# The [MS-OXWSGTZ] section 4 example, verbatim in structure: two eras (2006 and 2007+ US DST
# rules) selected by an AbsoluteDateTransition. "Alaskan Standard Time" is not in the curated
# alias table, so only the inline rules can describe it.
ALASKA = (
    '<t:StartTimeZone Id="Alaskan Standard Time" Name="(UTC-09:00) Alaska">'
    "<t:Periods>"
    '<t:Period Bias="PT9H" Name="Standard" Id="trule:Alaskan Standard Time/2006-Standard"/>'
    '<t:Period Bias="PT8H" Name="Daylight" Id="trule:Alaskan Standard Time/2006-Daylight"/>'
    '<t:Period Bias="PT9H" Name="Standard" Id="trule:Alaskan Standard Time/2007-Standard"/>'
    '<t:Period Bias="PT8H" Name="Daylight" Id="trule:Alaskan Standard Time/2007-Daylight"/>'
    "</t:Periods><t:TransitionsGroups>"
    '<t:TransitionsGroup Id="0">'
    '<t:RecurringDayTransition><t:To Kind="Period">trule:Alaskan Standard Time/2006-Daylight</t:To>'
    "<t:TimeOffset>PT2H</t:TimeOffset><t:Month>4</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek>"
    "<t:Occurrence>1</t:Occurrence></t:RecurringDayTransition>"
    '<t:RecurringDayTransition><t:To Kind="Period">trule:Alaskan Standard Time/2006-Standard</t:To>'
    "<t:TimeOffset>PT2H</t:TimeOffset><t:Month>10</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek>"
    "<t:Occurrence>-1</t:Occurrence></t:RecurringDayTransition></t:TransitionsGroup>"
    '<t:TransitionsGroup Id="1">'
    '<t:RecurringDayTransition><t:To Kind="Period">trule:Alaskan Standard Time/2007-Daylight</t:To>'
    "<t:TimeOffset>PT2H</t:TimeOffset><t:Month>3</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek>"
    "<t:Occurrence>2</t:Occurrence></t:RecurringDayTransition>"
    '<t:RecurringDayTransition><t:To Kind="Period">trule:Alaskan Standard Time/2007-Standard</t:To>'
    "<t:TimeOffset>PT2H</t:TimeOffset><t:Month>11</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek>"
    "<t:Occurrence>1</t:Occurrence></t:RecurringDayTransition></t:TransitionsGroup>"
    "</t:TransitionsGroups><t:Transitions>"
    '<t:Transition><t:To Kind="Group">0</t:To></t:Transition>'
    '<t:AbsoluteDateTransition><t:To Kind="Group">1</t:To>'
    "<t:DateTime>2007-01-01T00:00:00</t:DateTime></t:AbsoluteDateTransition>"
    "</t:Transitions></t:StartTimeZone>"
)


def test_a_real_gtz_definition_is_read_in_the_era_of_the_event_year() -> None:
    now = zone_from_definition(_xml(ALASKA), 2026)
    assert now is not None and now.name == "Alaskan Standard Time"
    assert now.rules.bias == 540 and now.rules.daylight_bias == -60
    assert now.rules.daylight_date == TransitionRule(
        month=3, day_of_week=0, week=2, hour=2, minute=0
    )
    assert now.rules.standard_date == TransitionRule(
        month=11, day_of_week=0, week=1, hour=2, minute=0
    )
    before_2007 = zone_from_definition(_xml(ALASKA), 2006)
    assert before_2007 is not None
    assert before_2007.rules.daylight_date.month == 4  # the older first-Sunday-of-April rule
    assert before_2007.rules.standard_date.week == 5  # last Sunday of October


def test_hostile_zone_names_still_render_well_formed_xml() -> None:
    rules = zone_from_blob(encode_timezone("Europe/London", year=YEAR))
    assert rules is not None
    hostile = "a\"b<c>&'d"
    definition = _xml(definition_xml("t:StartTimeZone", hostile, hostile, rules.rules))
    assert definition.get("Id") == hostile
    meeting = _xml(meeting_time_zone_xml(rules, identify(rules, YEAR)))
    assert meeting.get("TimeZoneName") == "GMT Standard Time"
    named = name_only_zone(hostile)
    for fragment in (
        *zone_elements_xml(named, 2013, YEAR)[0],
        *zone_elements_xml(named, 2013, YEAR)[1],
    ):
        _xml(fragment)  # parses
