"""A year whose DST changes only once (the other change is in a neighbouring year).

tzdata 2026f gave Cuba DST that starts on 8 March 2026 and ends only in November 2027, so 2026 has
a start and no end and 2027 an end and no start. The annual rule expresses that the way Windows'
dynamic-DST data does: the missing change is a date at the edge of the year (31 December 23:59 for
a DST that runs on, 1 January 00:00 for a DST already running). These tests use a zone built
here from TZif bytes, so they do not depend on the host's tzdata version.
"""

from __future__ import annotations

import base64
import io
import struct
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.calzone import zone_for_rules
from pyexchangeserver.content.tzblob import encode_rules, encode_zoneinfo
from pyexchangeserver.content.wintz import (
    build_vtimezone,
    decode_timezone_blob,
    is_year_end_rule,
    is_year_start_rule,
    local_compact,
    utc_from_local,
    utc_offset_minutes,
)
from pyexchangeserver.ews.timezones import definition_xml, meeting_time_zone_xml


def _second_sunday_march(year: int) -> datetime:
    first = datetime(year, 3, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7)


def _first_sunday_november(year: int) -> datetime:
    first = datetime(year, 11, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7)


def _tzif(std_seconds: int, transitions: list[tuple[datetime, bool]]) -> ZoneInfo:
    """A TZif version 1 zone: standard ``std_seconds`` east of UTC, DST one hour more; each
    transition is ``(naive UTC instant, becomes_dst)``."""
    times = b"".join(
        struct.pack(">l", int(t.replace(tzinfo=UTC).timestamp())) for t, _ in transitions
    )
    kinds = bytes(1 if dst else 0 for _, dst in transitions)
    types = struct.pack(">lBB", std_seconds, 0, 0) + struct.pack(">lBB", std_seconds + 3600, 1, 4)
    chars = b"STD\x00DST\x00"
    head = b"TZif" + b"\x00" + b"\x00" * 15
    head += struct.pack(">6l", 0, 0, 0, len(transitions), 2, len(chars))
    return ZoneInfo.from_file(io.BytesIO(head + times + kinds + types + chars), key="Test/Unpaired")


def _zone(std_hours: int) -> ZoneInfo:
    """2025 and 2028 have both changes; 2026 only the start, 2027 only the end (as Cuba)."""
    std = std_hours * 3600
    on, off = std_hours, std_hours + 1  # local 00:00 standard / 01:00 daylight, as UTC hours
    transitions: list[tuple[datetime, bool]] = []
    for year in (2025, 2026, 2027, 2028):
        if year != 2027:
            transitions.append((_second_sunday_march(year) - timedelta(hours=on), True))
        if year != 2026:
            transitions.append((_first_sunday_november(year) - timedelta(hours=off), False))
    return _tzif(std, sorted(transitions))


ZONES = [pytest.param(-5, id="west"), pytest.param(10, id="east")]


def _offset_minutes(zone: ZoneInfo, utc: datetime) -> int:
    offset = utc.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _hours(year: int):
    cur = datetime(year, 1, 1)
    while cur < datetime(year + 1, 1, 1):
        yield cur
        cur += timedelta(hours=1)


@pytest.mark.parametrize("std_hours", ZONES)
@pytest.mark.parametrize("year", [2025, 2026, 2027, 2028])
def test_the_rules_of_each_year_give_the_zones_offset_at_every_hour(
    std_hours: int, year: int
) -> None:
    zone = _zone(std_hours)
    rules = decode_timezone_blob(encode_zoneinfo(zone, year=year))
    assert rules.has_dst
    wrong = [t for t in _hours(year) if utc_offset_minutes(rules, t) != _offset_minutes(zone, t)]
    assert not wrong[:3]


def test_a_start_without_an_end_ends_the_year_at_its_last_minute() -> None:
    rules = decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2026))
    assert (rules.daylight_date.month, rules.daylight_date.week) == (3, 2)
    assert is_year_end_rule(rules.standard_date)
    assert not is_year_start_rule(rules.daylight_date)
    assert (rules.bias, rules.daylight_bias) == (300, -60)
    # Dec 31 2026 is a Thursday (Windows wDayOfWeek 4): "the last Thursday of December".
    assert rules.standard_date.day_of_week == 4
    assert utc_offset_minutes(rules, datetime(2026, 12, 31, 23, 0)) == -240
    assert utc_offset_minutes(rules, datetime(2026, 3, 8, 5, 0)) == -240
    assert utc_offset_minutes(rules, datetime(2026, 3, 8, 4, 59)) == -300


def test_an_end_without_a_start_begins_the_year_in_daylight_time() -> None:
    rules = decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2027))
    assert is_year_start_rule(rules.daylight_date)
    assert not is_year_end_rule(rules.standard_date)
    assert rules.standard_date.month == 11
    assert utc_offset_minutes(rules, datetime(2027, 1, 1, 0, 0)) == -240
    assert utc_offset_minutes(rules, datetime(2027, 11, 7, 3, 59)) == -240
    assert utc_offset_minutes(rules, datetime(2027, 11, 7, 4, 0)) == -300


@pytest.mark.parametrize("year", [2025, 2026, 2027, 2028])
def test_local_wall_times_round_trip_through_the_rules(year: int) -> None:
    zone = _zone(-5)
    rules = decode_timezone_blob(encode_zoneinfo(zone, year=year))
    for day in (1, 15):
        for month in (1, 3, 7, 11, 12):
            local = datetime(year, month, day, 12)
            utc = utc_from_local(local.strftime("%Y%m%dT%H%M%S"), rules)
            expected = local.replace(tzinfo=zone).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
            assert utc == expected
            assert local_compact(utc, rules) == local.strftime("%Y%m%dT%H%M%S")


def test_the_year_end_is_written_to_the_eas_blob_as_windows_writes_it() -> None:
    blob = encode_zoneinfo(_zone(-5), year=2026)
    raw = base64.b64decode(blob)
    assert struct.unpack_from("<8H", raw, 68) == (0, 12, 4, 5, 23, 59, 59, 999)  # StandardDate
    start = base64.b64decode(encode_zoneinfo(_zone(-5), year=2027))
    assert struct.unpack_from("<8H", start, 152) == (
        0,
        1,
        5,
        1,
        0,
        0,
        0,
        0,
    )  # DaylightDate: Fri 1 Jan
    # decode -> encode keeps the rules, and so does a zone made from them
    rules = decode_timezone_blob(blob)
    assert decode_timezone_blob(encode_rules(rules)) == rules
    made = zone_for_rules(rules, "Test")
    assert made is not None and made.rules == rules


def test_ews_says_the_year_edge_as_a_recurring_transition() -> None:
    zone = zone_for_rules(decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2026)), "Test")
    assert zone is not None
    xml = definition_xml("t:StartTimeZone", "Test", "Test", zone.rules)
    assert (
        '<t:To Kind="Period">Std</t:To><t:TimeOffset>PT23H59M</t:TimeOffset>'
        "<t:Month>12</t:Month><t:DayOfWeek>Thursday</t:DayOfWeek><t:Occurrence>-1</t:Occurrence>"
    ) in xml
    meeting = meeting_time_zone_xml(zone, type("I", (), {"id": "Test", "rules_known": True})())  # ty: ignore[invalid-argument-type]
    assert "<t:Time>23:59:00</t:Time>" in meeting

    start = zone_for_rules(decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2027)), "Test")
    assert start is not None
    xml = definition_xml("t:StartTimeZone", "Test", "Test", start.rules)
    assert '<t:To Kind="Period">Dlt</t:To><t:TimeOffset>' in xml
    assert (
        "<t:Month>1</t:Month><t:DayOfWeek>Friday</t:DayOfWeek><t:Occurrence>1</t:Occurrence>"
    ) in xml


def test_the_vtimezone_recurs_on_the_calendar_date_of_the_year_edge() -> None:
    end = build_vtimezone(decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2026)), "T")
    assert "RRULE:FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=31" in end
    assert "DTSTART:19701231T235900" in end
    start = build_vtimezone(decode_timezone_blob(encode_zoneinfo(_zone(-5), year=2027)), "T")
    assert "RRULE:FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1" in start
    assert "DTSTART:19700101T000000" in start


@pytest.mark.parametrize("year", [1, 9999])
def test_at_the_edge_of_the_calendar_a_zone_without_dst_encodes_and_one_with_dst_raises(
    year: int,
) -> None:
    plain = encode_zoneinfo(ZoneInfo("Asia/Tokyo"), year=year)
    assert not decode_timezone_blob(plain).has_dst
    if year == 9999:  # year 1 has no DST in any zone (local mean time)
        with pytest.raises((OverflowError, ValueError)):
            encode_zoneinfo(ZoneInfo("America/New_York"), year=year)
