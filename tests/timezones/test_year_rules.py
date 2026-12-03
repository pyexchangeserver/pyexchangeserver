"""A zone whose rules change between years is right in every year.

The stored blob holds ONE annual rule, built for a reference year. A zone known by its IANA key
does its arithmetic in the rules of the year converted (``zoneinfo``), says each year's rules in
an EWS 2010+ ``TimeZoneDefinition`` (one ``TransitionsGroup`` per run of years) and in a
``VTIMEZONE`` (one observance per run), and leaves the one-rule shapes (the EAS blob, the 2007
``t:MeetingTimeZone``) with the rule of the event's year.

The zones here are built from TZif bytes, so the tests do not depend on the host's tzdata
version. Their years (standard time 5 hours west of UTC, or 10 east):

* 2025            DST from the 2nd Sunday of March to the 1st Sunday of November;
* 2026            DST starts (8 March) and does not end: it runs into 2027 (as Cuba, tzdata 2026f);
* 2027            DST ends (7 November) and did not start in the year;
* 2028 and 2029   1st Sunday of April to the last Sunday of October;
* 2030 on         as 2025 (the TZif footer says it for ever).
"""

from __future__ import annotations

import struct
import zoneinfo
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET

from pyexchangeserver.content.calzone import (
    CalendarZone,
    local_date_of_utc,
    local_to_utc_compact,
    utc_to_local_compact,
    year_runs,
    zone_for_name,
    zone_offset_minutes,
)
from pyexchangeserver.content.imip import Party, build_vcalendar, parse_vcalendar
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence, expand
from pyexchangeserver.content.tzblob import encode_timezone, encode_zoneinfo
from pyexchangeserver.content.windows_zones import WINDOWS_TZ
from pyexchangeserver.content.wintz import (
    TimeZoneRules,
    build_vtimezone,
    decode_timezone_blob,
    utc_offset_minutes,
)
from pyexchangeserver.ews import timezones
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import getservertimezones
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.timezones import definition_xml, zone_elements_xml
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

MONDAY = 2


def _nth_sunday(year: int, month: int, nth: int) -> date:
    """The ``nth`` Sunday of a month; ``-1`` is the last."""
    if nth > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() + 1) % 7)


#: year -> (the date DST starts or None, the date it ends or None), both at 02:00 local.
_CHANGES: dict[int, tuple[date | None, date | None]] = {
    2025: (_nth_sunday(2025, 3, 2), _nth_sunday(2025, 11, 1)),
    2026: (_nth_sunday(2026, 3, 2), None),
    2027: (None, _nth_sunday(2027, 11, 1)),
    2028: (_nth_sunday(2028, 4, 1), _nth_sunday(2028, 10, -1)),
    2029: (_nth_sunday(2029, 4, 1), _nth_sunday(2029, 10, -1)),
    2030: (_nth_sunday(2030, 3, 2), _nth_sunday(2030, 11, 1)),
    2031: (_nth_sunday(2031, 3, 2), _nth_sunday(2031, 11, 1)),
}


def _tzif(std_hours: int) -> bytes:
    """A TZif version 2 zone (64-bit data and a POSIX footer for the years after 2031)."""
    std = std_hours * 3600
    transitions: list[tuple[int, int]] = []  # (UTC seconds, type index: 0 standard, 1 daylight)
    for start, end in _CHANGES.values():
        if start is not None:
            local = datetime(start.year, start.month, start.day, 2)  # 02:00 standard time
            transitions.append(
                (int((local.replace(tzinfo=UTC) - timedelta(seconds=std)).timestamp()), 1)
            )
        if end is not None:
            local = datetime(end.year, end.month, end.day, 2)  # 02:00 daylight time
            transitions.append(
                (int((local.replace(tzinfo=UTC) - timedelta(seconds=std + 3600)).timestamp()), 0)
            )
    transitions.sort()
    chars = b"TST\x00TDT\x00"
    body = b"".join(struct.pack(">q", when) for when, _ in transitions)
    body += bytes(kind for _, kind in transitions)
    body += struct.pack(">lBB", std, 0, 0) + struct.pack(">lBB", std + 3600, 1, 4) + chars
    counts = struct.pack(">6l", 0, 0, 0, len(transitions), 2, len(chars))
    footer = f"\nTST{-std_hours}TDT,M3.2.0,M11.1.0\n".encode()
    v1 = (
        b"TZif2"
        + b"\x00" * 15
        + struct.pack(">6l", 0, 0, 0, 0, 1, 1)
        + struct.pack(">lBB", 0, 0, 0)
        + b"\x00"
    )
    return v1 + b"TZif2" + b"\x00" * 15 + counts + body + footer


KEYS = {-5: "Test/YearsWest", 10: "Test/YearsEast"}


@pytest.fixture(scope="module", autouse=True)
def _synthetic_zones(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    root = tmp_path_factory.mktemp("tzdata")
    (root / "Test").mkdir()
    for hours, key in KEYS.items():
        (root / key).write_bytes(_tzif(hours))
    before = zoneinfo.TZPATH
    zoneinfo.reset_tzpath([str(root), *before])
    yield
    zoneinfo.reset_tzpath(before)
    ZoneInfo.clear_cache()


def _oracle(std_hours: int) -> ZoneInfo:
    return ZoneInfo(KEYS[std_hours])


def _zone(std_hours: int, year: int = 2025) -> CalendarZone:
    """The zone as an item of ``year`` stores it: ONE annual rule, that year's."""
    zone = zone_for_name(KEYS[std_hours], year)
    assert zone is not None
    return zone


def _year_rules(std_hours: int, year: int) -> TimeZoneRules:
    return decode_timezone_blob(encode_zoneinfo(_oracle(std_hours), year=year))


ZONES = [pytest.param(-5, id="west"), pytest.param(10, id="east")]
YEARS = range(2025, 2036)


# --------------------------------------------------------------------------- #
# The synthetic zone is what its docstring says
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("std_hours", ZONES)
def test_the_years_of_the_zone_are_the_ones_the_tests_describe(std_hours: int) -> None:
    zone = _oracle(std_hours)

    def offset(year: int, month: int, day: int) -> int:
        stamp = datetime(year, month, day, 12, tzinfo=UTC).astimezone(zone)
        return _offset_minutes(zone, stamp) // 60

    assert (offset(2025, 1, 15), offset(2025, 7, 15), offset(2025, 12, 15)) == (
        std_hours,
        std_hours + 1,
        std_hours,
    )
    assert (offset(2026, 1, 15), offset(2026, 12, 15), offset(2027, 6, 15)) == (std_hours,) + (
        std_hours + 1,
    ) * 2
    assert offset(2027, 12, 15) == std_hours
    assert offset(2028, 3, 20) == std_hours and offset(2028, 4, 20) == std_hours + 1
    assert offset(2045, 1, 15) == std_hours and offset(2045, 7, 15) == std_hours + 1


# --------------------------------------------------------------------------- #
# 1. Server-side arithmetic: the rules of the year converted
# --------------------------------------------------------------------------- #


def _probe_instants(year: int) -> Iterator[datetime]:
    """Every 5 hours of the year, and the minutes around each of its changes."""
    cur = datetime(year, 1, 1)
    while cur < datetime(year + 1, 1, 1):
        yield cur
        cur += timedelta(hours=5)
    start, end = _CHANGES.get(year, (_nth_sunday(year, 3, 2), _nth_sunday(year, 11, 1)))
    for day in (start, end):
        if day is not None:
            for hour in (4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16):  # both 02:00s, in UTC
                for minute in (-1, 0, 1):
                    yield datetime(day.year, day.month, day.day, hour) + timedelta(minutes=minute)


@pytest.mark.parametrize("std_hours", ZONES)
@pytest.mark.parametrize("year", [2025, 2026, 2027, 2028, 2029, 2030, 2031, 2035])
def test_a_conversion_uses_the_rules_of_the_year_of_the_instant(std_hours: int, year: int) -> None:
    oracle = _oracle(std_hours)
    zone = _zone(std_hours)  # the blob holds the rules of 2025 only
    wrong: list[str] = []
    for utc in _probe_instants(year):
        stamp = utc.strftime("%Y%m%dT%H%M%SZ")
        local = utc.replace(tzinfo=UTC).astimezone(oracle).replace(tzinfo=None)
        if utc_to_local_compact(stamp, zone) != local.strftime("%Y%m%dT%H%M%S"):
            wrong.append(f"to local {stamp}")
        # a wall time that happens twice is its first occurrence (fold=0) on the way back
        back = local.replace(tzinfo=oracle, fold=0).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        if local_to_utc_compact(local.strftime("%Y%m%dT%H%M%S"), zone) != back:
            wrong.append(f"to utc {local}")
        if zone_offset_minutes(zone, utc) != int((local - utc).total_seconds() // 60):
            wrong.append(f"offset {stamp}")
    assert wrong[:3] == []


@pytest.mark.parametrize("std_hours", ZONES)
def test_the_single_rule_of_2025_is_what_the_years_after_it_would_get_without_this(
    std_hours: int,
) -> None:
    """The test is not vacuous: the rules of the blob alone are wrong in 2026 and 2027."""
    zone = _zone(std_hours)
    december_2026 = datetime(2026, 12, 15, 12)
    assert utc_offset_minutes(zone.rules, december_2026) == std_hours * 60
    assert zone_offset_minutes(zone, december_2026) == (std_hours + 1) * 60
    june_2027 = datetime(2027, 6, 15, 12)
    assert zone_offset_minutes(zone, june_2027) == (std_hours + 1) * 60
    assert local_date_of_utc("20261231T230000Z", zone) is not None


@pytest.mark.parametrize("std_hours", ZONES)
def test_a_weekly_series_across_the_rule_changes_keeps_its_wall_clock(std_hours: int) -> None:
    oracle = _oracle(std_hours)
    zone = _zone(std_hours)
    first_monday = date(2025, 2, 3)
    start_local = datetime(2025, 2, 3, 10, tzinfo=oracle)
    start = start_local.astimezone(UTC)
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MONDAY, first_day_of_week=0)
    found = expand(
        start,
        start + timedelta(hours=1),
        rec,
        None,
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2031, 1, 1, tzinfo=UTC),
        zone.blob,
        max_occurrences=1000,
    )
    assert len(found) > 300
    expected = [
        datetime.combine(first_monday + timedelta(weeks=week), datetime.min.time(), tzinfo=oracle)
        .replace(hour=10)
        .astimezone(UTC)
        for week in range(len(found))
    ]
    assert [occurrence.start for occurrence in found] == expected
    # in 2026 and 2027 the instants moved with the clocks: 10:00 local is never anything else
    assert {o.start.astimezone(oracle).hour for o in found} == {10}


def test_a_zone_known_only_by_its_rules_keeps_the_single_rule() -> None:
    zone = _zone(-5)
    anonymous = CalendarZone(zone.blob, zone.rules, name="Not A Known Zone")
    assert year_runs(anonymous, 2025) is None
    # the blob's rule is applied to any year, as it always was
    assert zone_offset_minutes(anonymous, datetime(2026, 12, 15, 12)) == -300
    # a name that does not belong to the rules is not trusted either
    wrong = CalendarZone(zone.blob, zone.rules, name="Tokyo Standard Time")
    assert year_runs(wrong, 2025) is None
    assert zone_offset_minutes(wrong, datetime(2026, 12, 15, 12)) == -300


def test_conversions_before_1970_and_at_the_edge_of_the_calendar_keep_the_single_rule() -> None:
    zone = _zone(-5)
    for local in ("19500715T120000", "00010615T120000", "99990615T120000"):
        try:
            got = local_to_utc_compact(local, zone)
        except ValueError:
            continue
        assert got != "" and got.endswith("Z")
    assert local_to_utc_compact("19500715T120000", zone) == "19500715T160000Z"


# --------------------------------------------------------------------------- #
# The runs of years
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("std_hours", ZONES)
def test_consecutive_years_with_the_same_rules_are_one_run(std_hours: int) -> None:
    runs = year_runs(_zone(std_hours), 2025)
    assert runs is not None
    assert [first for first, _rules in runs] == [2025, 2026, 2027, 2028, 2030]
    for first, rules in runs:
        assert rules == _year_rules(std_hours, first)
    assert runs[3][1] == _year_rules(std_hours, 2029) and runs[4][1] == runs[0][1]
    # the window runs 10 years on: from 2031 the zone is steady, and so is a window after 2030
    assert year_runs(_zone(std_hours), 2030) is None
    assert year_runs(_zone(std_hours), 2028) is not None  # 2028-2029 then 2030 on


# --------------------------------------------------------------------------- #
# 2. EWS TimeZoneDefinition
# --------------------------------------------------------------------------- #


def _definition(std_hours: int, year: int = 2025):
    zone = _zone(std_hours, year)
    before, _after = zone_elements_xml(zone, 2013, year)
    return SafeET.fromstring(f'<r xmlns:t="{NS_T}">{before[0]}</r>')[0], before[0]


def _to(transition: Element) -> Element:
    target = transition.find(_t("To"))
    assert target is not None
    return target


def _kid(parent: Element, name: str) -> Element:
    child = parent.find(_t(name))
    assert child is not None
    return child


def _offset_minutes(zone: ZoneInfo, moment: datetime) -> int:
    """The UTC offset of ``zone`` (minutes) at an instant (``moment`` is UTC, aware or not)."""
    offset = moment.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _t(name: str) -> str:
    return f"{{{NS_T}}}{name}"


@pytest.mark.parametrize("std_hours", ZONES)
def test_ews_says_one_transitions_group_per_run_of_years(std_hours: int) -> None:
    element, _text = _definition(std_hours)
    groups = element.find(_t("TransitionsGroups"))
    assert groups is not None
    assert [g.get("Id") for g in groups] == ["0", "1", "2", "3", "4"]
    transitions = element.find(_t("Transitions"))
    assert transitions is not None
    kinds = [child.tag for child in transitions]
    assert kinds == [_t("Transition")] + [_t("AbsoluteDateTransition")] * 4
    assert [
        (_to(child).get("Kind"), _to(child).text, child.findtext(_t("DateTime")))
        for child in transitions
    ] == [
        ("Group", "0", None),
        ("Group", "1", "2026-01-01T00:00:00"),
        ("Group", "2", "2027-01-01T00:00:00"),
        ("Group", "3", "2028-01-01T00:00:00"),
        ("Group", "4", "2030-01-01T00:00:00"),
    ]
    periods = element.find(_t("Periods"))
    assert periods is not None
    ids = [p.get("Id") for p in periods]
    assert len(ids) == len(set(ids))  # unique Ids
    # one standard and one daylight period serve every group: a period is its Bias
    assert sorted(p.get("Name") or "" for p in periods) == ["Daylight", "Standard"]
    # the year at the edge of the calendar says its one change, as a year-edge rule
    group_one = groups[1]
    assert [child.tag for child in group_one] == [_t("RecurringDayTransition")] * 2


@pytest.mark.parametrize("std_hours", ZONES)
@pytest.mark.parametrize("year", [2024, *YEARS, 2040])
def test_our_own_definition_parses_back_to_the_rule_of_each_year(std_hours: int, year: int) -> None:
    element, _text = _definition(std_hours)
    rules = timezones._rules_from_definition(element, year)  # noqa: SLF001
    wanted = _year_rules(std_hours, min(max(year, 2025), 2035))
    assert rules is not None
    assert (rules.bias, rules.standard_bias, rules.daylight_bias) == (
        wanted.bias,
        wanted.standard_bias,
        wanted.daylight_bias,
    )
    assert (rules.standard_date, rules.daylight_date) == (
        wanted.standard_date,
        wanted.daylight_date,
    )


def test_the_periods_of_a_definition_that_changes_its_offset_are_unique() -> None:
    """Two runs with different clock changes need two daylight periods, with their own Ids."""
    standard = TimeZoneRules(
        300, 0, -60, _year_rules(-5, 2025).standard_date, _year_rules(-5, 2025).daylight_date
    )
    other = TimeZoneRules(300, 0, -120, standard.standard_date, standard.daylight_date)
    xml = definition_xml(
        "t:StartTimeZone", "X", "X", standard, runs=[(2025, standard), (2027, other)]
    )
    element = SafeET.fromstring(f'<r xmlns:t="{NS_T}">{xml}</r>')[0]
    periods = element.find(_t("Periods"))
    assert periods is not None
    assert [p.get("Id") for p in periods] == ["Std", "Dlt", "Dlt1"]
    assert timezones._rules_from_definition(element, 2026) == timezones._rules_from_definition(  # noqa: SLF001
        element, 2025
    )
    later = timezones._rules_from_definition(element, 2027)  # noqa: SLF001
    assert later is not None and later.daylight_bias == -120


def test_a_steady_zone_is_spelled_as_it_always_was() -> None:
    """One group, one group-selecting transition: the output of a definition without runs."""
    zone = zone_for_name("GMT Standard Time", 2026)
    assert zone is not None and year_runs(zone, 2026) is None
    before, _after = zone_elements_xml(zone, 2013, 2026)
    expected = definition_xml(
        "t:StartTimeZone",
        "GMT Standard Time",
        "(UTC+00:00) Dublin, Edinburgh, Lisbon, London",
        zone.rules,
    )
    assert before[0] == expected
    assert before[0].count("<t:TransitionsGroup ") == 1
    assert "AbsoluteDateTransition" not in before[0]


def test_the_2007_meeting_time_zone_and_the_blob_keep_the_rule_of_the_items_year() -> None:
    zone = _zone(-5, 2027)
    before, _after = zone_elements_xml(zone, 2007, 2027)
    assert len(before) == 1 and before[0].startswith("<t:MeetingTimeZone")
    assert before[0].count("<t:Standard>") == 1 and before[0].count("<t:Daylight>") == 1
    assert zone.rules == _year_rules(-5, 2027)


class _Clock(datetime):
    """``datetime.now`` of the year the synthetic zone's table begins."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2025, 6, 1, tzinfo=tz)


@pytest_asyncio.fixture
async def mac(tmp_path: Path) -> AsyncIterator[EwsClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield EwsClient(client, username="alice@example.com", password="pw")
    finally:
        await client.close()


async def test_get_server_time_zones_serves_the_groups_of_a_zone_that_changes(
    mac: EwsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The response (schema-validated by the suite) has the multi-group form for the changing
    zone and the single group, as always, for a steady one."""
    monkeypatch.setattr(getservertimezones, "datetime", _Clock)
    (message,) = await mac.get_server_timezones(KEYS[-5], "Europe/London", full=True)
    found = {d.get("Id"): d for d in message.iter(_t("TimeZoneDefinition"))}
    assert set(found) == {KEYS[-5], "Europe/London"}
    changing = found[KEYS[-5]]
    assert [g.get("Id") for g in _kid(changing, "TransitionsGroups")] == [
        "0",
        "1",
        "2",
        "3",
        "4",
    ]
    for year in (2024, 2026, 2027, 2029, 2032):
        rules = timezones._rules_from_definition(changing, year)  # noqa: SLF001
        assert rules is not None
        assert rules.daylight_date == _year_rules(-5, min(max(year, 2025), 2031)).daylight_date
    steady = found["Europe/London"]
    assert len(list(_kid(steady, "TransitionsGroups"))) == 1
    assert _kid(steady, "Transitions").findall(_t("AbsoluteDateTransition")) == []


# --------------------------------------------------------------------------- #
# 3. iCalendar VTIMEZONE
# --------------------------------------------------------------------------- #


def _vtimezone(std_hours: int, tzid: str = "Synthetic Years") -> list[str]:
    zone = _zone(std_hours)
    runs = year_runs(zone, 2025)
    assert runs is not None
    return build_vtimezone(zone.rules, tzid, runs)


@pytest.mark.parametrize("std_hours", ZONES)
def test_the_vtimezone_has_an_observance_per_run_of_years(std_hours: int) -> None:
    lines = _vtimezone(std_hours)
    assert lines[:2] == ["BEGIN:VTIMEZONE", "TZID:Synthetic Years"] and lines[-1] == "END:VTIMEZONE"
    years = [line for line in lines if line.startswith("X-PYX-YEARS:")]
    assert years == [
        "X-PYX-YEARS:2025-2025",  # STANDARD
        "X-PYX-YEARS:2025-2025",  # DAYLIGHT
        "X-PYX-YEARS:2026-2026",  # DAYLIGHT only: it starts, and does not end
        "X-PYX-YEARS:2027-2027",  # STANDARD only
        "X-PYX-YEARS:2028-2029",
        "X-PYX-YEARS:2028-2029",
        "X-PYX-YEARS:2030-",
        "X-PYX-YEARS:2030-",
    ]
    assert lines.count("BEGIN:STANDARD") == 4 and lines.count("BEGIN:DAYLIGHT") == 4
    # the only run of two years recurs to an UNTIL at its last onset (in UTC); the last goes on
    rrules = [line for line in lines if line.startswith("RRULE:")]
    assert len(rrules) == 4
    untils = [line for line in rrules if "UNTIL=" in line]
    assert len(untils) == 2
    assert any("BYMONTH=4;BYDAY=1SU" in line for line in untils)
    assert any("BYMONTH=10;BYDAY=-1SU" in line for line in untils)
    assert all(line.endswith("Z") for line in untils)  # RFC 5545: an UNTIL is in UTC
    assert all(line.startswith("RRULE:FREQ=YEARLY;BYMONTH=") for line in rrules)
    # the single onsets are plain dates
    assert "DTSTART:20260308T020000" in lines and "DTSTART:20271107T020000" in lines


def _read(std_hours: int, year: int) -> TimeZoneRules:
    """What our inbound parser makes of the VTIMEZONE for a meeting in July of ``year``."""
    oracle = _oracle(std_hours)
    local = datetime(year, 7, 15, 10)
    start = local.replace(tzinfo=oracle).astimezone(UTC)
    message = build_vcalendar(
        uid="year-rules",
        dtstamp="20250101T000000Z",
        dtstart=local.strftime("%Y%m%dT%H%M%S"),
        dtend=(local + timedelta(hours=1)).strftime("%Y%m%dT%H%M%S"),
        summary="Zoned",
        organizer=Party(email="organizer@example.test"),
        attendees=[Party(email="attendee@example.test")],
        tzid="Synthetic Years",
        vtimezone=_vtimezone(std_hours),
    )
    placed = parse_vcalendar(message)
    assert placed["dtstart"] == start.strftime("%Y%m%dT%H%M%SZ")
    blob = placed.get("timezone")
    assert blob
    return decode_timezone_blob(blob)


@pytest.mark.parametrize("std_hours", ZONES)
@pytest.mark.parametrize("year", [2025, 2026, 2027, 2028, 2029, 2030, 2031, 2035])
def test_our_own_vtimezone_parses_back_to_the_rule_of_each_year(std_hours: int, year: int) -> None:
    assert _read(std_hours, year) == _year_rules(std_hours, year)


def test_a_steady_zone_has_the_vtimezone_it_always_had() -> None:
    zone = zone_for_name("W. Europe Standard Time", 2026)
    assert zone is not None and year_runs(zone, 2026) is None
    assert build_vtimezone(zone.rules, "Europe/Berlin") == build_vtimezone(
        zone.rules, "Europe/Berlin", None
    )
    assert "X-PYX-YEARS" not in "".join(build_vtimezone(zone.rules, "Europe/Berlin"))


# --------------------------------------------------------------------------- #
# The Windows zones: which zones the window changes, and Morocco
# --------------------------------------------------------------------------- #


def _varying(year: int) -> set[str]:
    found = set()
    for row in WINDOWS_TZ:
        zone = zone_for_name(row.windows_id, year)
        assert zone is not None
        if year_runs(zone, year) is not None:
            found.add(row.windows_id)
    return found


def test_cuba_and_morocco_say_each_years_rules() -> None:
    varying = _varying(2026)
    assert {"Cuba Standard Time", "Morocco Standard Time"} <= varying
    # a zone that does not change is not touched
    assert {"GMT Standard Time", "Eastern Standard Time", "Tokyo Standard Time"}.isdisjoint(varying)


def test_the_clocks_going_back_for_ramadan_are_a_daylight_period_with_a_positive_bias() -> None:
    """tzdata gives Morocco standard time +01 and a negative DST during Ramadan."""
    rules = decode_timezone_blob(encode_timezone("Africa/Casablanca", year=2025))
    assert rules.has_dst
    assert (rules.bias + rules.standard_bias, rules.bias + rules.daylight_bias) == (-60, 0)
    zone = ZoneInfo("Africa/Casablanca")
    wrong = []
    cur = datetime(2025, 1, 1)
    while cur < datetime(2026, 1, 1):
        expected = _offset_minutes(zone, cur.replace(tzinfo=UTC))
        if utc_offset_minutes(rules, cur) != expected:
            wrong.append(cur)
        cur += timedelta(hours=1)
    assert wrong == []


def test_morocco_is_exact_in_every_year_through_the_zones_own_rules() -> None:
    zone = zone_for_name("Morocco Standard Time", 2025)
    assert zone is not None
    oracle = ZoneInfo("Africa/Casablanca")
    wrong = []
    for year in (2025, 2026, 2027, 2028):
        cur = datetime(year, 1, 1)
        while cur < datetime(year + 1, 1, 1):
            local = cur.replace(tzinfo=UTC).astimezone(oracle).replace(tzinfo=None)
            if utc_to_local_compact(cur.strftime("%Y%m%dT%H%M%SZ"), zone) != local.strftime(
                "%Y%m%dT%H%M%S"
            ):
                wrong.append(cur)
            cur += timedelta(hours=3)
    assert wrong == []


def test_morocco_definition_names_the_ramadan_period_daylight_and_parses_back() -> None:
    zone = zone_for_name("Morocco Standard Time", 2025)
    assert zone is not None
    before, _after = zone_elements_xml(zone, 2013, 2025)
    element = SafeET.fromstring(f'<r xmlns:t="{NS_T}">{before[0]}</r>')[0]
    for year in range(2025, 2036):
        rules = timezones._rules_from_definition(element, year)  # noqa: SLF001
        wanted = decode_timezone_blob(encode_timezone("Africa/Casablanca", year=year))
        assert rules is not None
        assert (rules.bias, rules.daylight_bias) == (wanted.bias, wanted.daylight_bias), year
        assert (rules.standard_date, rules.daylight_date) == (
            wanted.standard_date,
            wanted.daylight_date,
        ), year


def test_cuba_2027_is_daylight_time_from_new_year_to_november() -> None:
    zone = zone_for_name("Cuba Standard Time", 2026)
    assert zone is not None
    cuba = ZoneInfo("America/Havana")
    for utc in (datetime(2027, 2, 1, 12), datetime(2027, 10, 1, 12), datetime(2027, 12, 1, 12)):
        local = utc.replace(tzinfo=UTC).astimezone(cuba).replace(tzinfo=None)
        assert utc_to_local_compact(utc.strftime("%Y%m%dT%H%M%SZ"), zone) == local.strftime(
            "%Y%m%dT%H%M%S"
        )
