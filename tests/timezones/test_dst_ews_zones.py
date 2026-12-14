"""DST audit: the EWS faces of a time zone, around the 2026 clock changes.

``t:MeetingTimeZone`` (Exchange 2007 -- what macOS sends), ``t:StartTimeZone`` / ``t:EndTimeZone``
(``t:TimeZoneDefinition`` with Periods / TransitionsGroups, 2010+) and the zone-less
``xs:dateTime`` under a ``TimeZoneContext`` all say "wall clock + rules". A Mac works out instants
FROM THE XML WE EMIT, so these tests read the emitted XML the way a client would -- with a small
evaluator written here, independent of ``content/wintz`` -- and compare the result with
``zoneinfo`` at the minute either side of every 2026 clock change of the zone, plus the week
between the EU and US changes (London - New York = 4 h).
"""

from __future__ import annotations

import calendar
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET

from pyexchangeserver.content.calzone import identify, zone_for_name, zone_from_blob
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.windows_zones import WINDOWS_TZ, iana_for_windows, windows_for_iana
from pyexchangeserver.content.wintz import utc_offset_minutes
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations.getservertimezones import KNOWN_TIMEZONE_IDS
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.timezones import (
    definition_xml,
    duration_minutes,
    localize_naive,
    meeting_time_zone_xml,
    rules_from_serializable_time_zone,
    zone_elements_xml,
    zone_from_definition,
    zone_from_meeting_timezone,
)
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

YEAR = 2026
_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_MONTHS = tuple(calendar.month_name)[1:]
_INDEX = {"First": 1, "Second": 2, "Third": 3, "Fourth": 4, "Last": 5}


def _xml(fragment: str) -> Element:
    return SafeET.fromstring(f'<root xmlns:t="{NS_T}">{fragment}</root>')[0]


def _kid(parent: Element, tag: str) -> Element:
    node = parent.find(f"{{{NS_T}}}{tag}")
    assert node is not None, f"no <{tag}> in <{parent.tag}>"
    return node


def _nth_weekday(year: int, month: int, weekday: str, nth: int) -> datetime:
    """The ``nth`` (-1 or 5 = last) ``weekday`` of a month, at midnight."""
    wanted = (_DAYS.index(weekday) - 1) % 7  # Python Monday = 0
    days = [
        datetime(year, month, d)
        for d in range(1, calendar.monthrange(year, month)[1] + 1)
        if datetime(year, month, d).weekday() == wanted
    ]
    return days[-1] if nth in (-1, 5) else days[nth - 1]


def _offset_at(transitions: list[tuple[datetime, int]], when: datetime) -> int:
    """The UTC offset (minutes, east positive) a client derives: the target of the latest
    transition at or before ``when`` (naive UTC)."""
    latest = max((t for t in transitions if t[0] <= when), key=lambda t: t[0])
    return latest[1]


def _period_biases(definition: Element) -> dict[str, int]:
    """Period Id -> Bias in minutes (Windows sign: UTC = local + bias)."""
    biases: dict[str, int] = {}
    for period in _kid(definition, "Periods"):
        bias = duration_minutes(period.get("Bias"))
        assert bias is not None and period.get("Id")
        biases[period.get("Id") or ""] = bias
    return biases


def _definition_offset(definition: Element, when: datetime) -> int:
    """Evaluate a ``t:TimeZoneDefinition`` the way a client does: periods give the bias
    (Windows sign: UTC = local + bias), the one group's recurring transitions flip between them."""
    periods = _period_biases(definition)
    group = _kid(_kid(definition, "TransitionsGroups"), "TransitionsGroup")
    flips = [t for t in group if t.tag.endswith("RecurringDayTransition")]
    if not flips:  # a fixed-offset zone: the single plain transition's period
        (only,) = periods.values()
        return -only
    transitions: list[tuple[datetime, int]] = []
    for year in (when.year - 1, when.year, when.year + 1):
        for flip in flips:
            to_period = _kid(flip, "To").text or ""
            target = periods[to_period]
            other = next(bias for pid, bias in periods.items() if pid != to_period)
            occurrence = int(_kid(flip, "Occurrence").text or "0")
            day = _nth_weekday(year, int(_kid(flip, "Month").text or "0"),
                               _kid(flip, "DayOfWeek").text or "", occurrence)  # fmt: skip
            local = day + timedelta(minutes=duration_minutes(_kid(flip, "TimeOffset").text) or 0)
            # The wall time is on the clock in force BEFORE the change; UTC = local + bias.
            transitions.append((local + timedelta(minutes=other), -target))
    return _offset_at(transitions, when)


def _meeting_zone_offset(zone: Element, when: datetime) -> int:
    """Evaluate a ``t:MeetingTimeZone`` (BaseOffset + Standard/Daylight changes)."""
    base = duration_minutes(_kid(zone, "BaseOffset").text) or 0
    standard, daylight = zone.find(f"{{{NS_T}}}Standard"), zone.find(f"{{{NS_T}}}Daylight")
    if standard is None or daylight is None:
        return -base
    transitions: list[tuple[datetime, int]] = []
    for year in (when.year - 1, when.year, when.year + 1):
        for change, before, after in (
            (daylight, base + (duration_minutes(_kid(standard, "Offset").text) or 0),
             base + (duration_minutes(_kid(daylight, "Offset").text) or 0)),
            (standard, base + (duration_minutes(_kid(daylight, "Offset").text) or 0),
             base + (duration_minutes(_kid(standard, "Offset").text) or 0)),
        ):  # fmt: skip
            recurrence = _kid(change, "RelativeYearlyRecurrence")
            day = _nth_weekday(
                year,
                _MONTHS.index(_kid(recurrence, "Month").text or "") + 1,
                _kid(recurrence, "DaysOfWeek").text or "",
                _INDEX[_kid(recurrence, "DayOfWeekIndex").text or ""],
            )
            hour, minute = (int(part) for part in (_kid(change, "Time").text or "").split(":")[:2])
            local = day + timedelta(hours=hour, minutes=minute)
            transitions.append((local + timedelta(minutes=before), -after))
    return _offset_at(transitions, when)


def _oracle(key: str, when: datetime) -> int:
    offset = when.replace(tzinfo=UTC).astimezone(ZoneInfo(key)).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _probe_points(key: str) -> list[datetime]:
    """Naive-UTC instants: the minute either side of each 2026 change of the zone, and the
    middle of every month."""
    zone, points = ZoneInfo(key), []
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    previous = moment.astimezone(zone).utcoffset()
    while moment < datetime(2027, 1, 1, tzinfo=UTC):
        offset = moment.astimezone(zone).utcoffset()
        if offset != previous:
            points += [moment - timedelta(minutes=1), moment]
            previous = offset
        moment += timedelta(hours=1)
    points += [datetime(2026, month, 15, 12, tzinfo=UTC) for month in range(1, 13)]
    return [p.replace(tzinfo=None) for p in points]


DST_ZONES = (
    ("GMT Standard Time", "Europe/London"),
    ("Eastern Standard Time", "America/New_York"),
    ("Pacific Standard Time", "America/Los_Angeles"),
    ("W. Europe Standard Time", "Europe/Berlin"),
    ("Romance Standard Time", "Europe/Paris"),
    ("AUS Eastern Standard Time", "Australia/Sydney"),
    ("New Zealand Standard Time", "Pacific/Auckland"),
)


# --------------------------------------------------------------------------- #
# What we emit: read back the way a client reads it
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("windows_id", "key"), DST_ZONES)
def test_emitted_meeting_time_zone_gives_zoneinfos_offsets(windows_id: str, key: str) -> None:
    """Exchange-2007 dialect (macOS): BaseOffset + Standard/Daylight RelativeYearly changes."""
    zone = zone_for_name(windows_id, YEAR)
    assert zone is not None
    element = _xml(meeting_time_zone_xml(zone, identify(zone, YEAR)))
    assert element.get("TimeZoneName") == windows_id
    wrong = [
        (p.isoformat(), _oracle(key, p), _meeting_zone_offset(element, p))
        for p in _probe_points(key)
        if _oracle(key, p) != _meeting_zone_offset(element, p)
    ]
    assert wrong == []


@pytest.mark.parametrize(("windows_id", "key"), DST_ZONES)
def test_emitted_time_zone_definition_gives_zoneinfos_offsets(windows_id: str, key: str) -> None:
    """Exchange-2010+ dialect: Periods + one TransitionsGroup of RecurringDayTransitions."""
    zone = zone_for_name(windows_id, YEAR)
    assert zone is not None
    (start_xml, end_xml), _ids = zone_elements_xml(zone, 2013, YEAR)
    for fragment in (start_xml, end_xml):
        element = _xml(fragment)
        assert element.get("Id") == windows_id
        wrong = [
            (p.isoformat(), _oracle(key, p), _definition_offset(element, p))
            for p in _probe_points(key)
            if _oracle(key, p) != _definition_offset(element, p)
        ]
        assert wrong == []


def test_the_london_definition_spells_the_rules_the_way_exchange_does() -> None:
    """Pinned field by field: "last Sunday of October at 02:00 (BST clock)" is Occurrence -1
    (never a fixed date), Std bias PT0, Dlt bias -PT1H; New York is the first Sunday of November
    and the second Sunday of March, both 02:00, Std bias PT5H, Dlt bias PT4H."""
    london = zone_for_name("GMT Standard Time", YEAR)
    new_york = zone_for_name("Eastern Standard Time", YEAR)
    assert london is not None and new_york is not None

    def flips(zone) -> dict[str, tuple[str, str, str, str]]:
        element = _xml(definition_xml("t:StartTimeZone", "Z", "Z", zone.rules))
        periods = _period_biases(element)
        group = _kid(_kid(element, "TransitionsGroups"), "TransitionsGroup")
        found = {
            _kid(t, "To").text or "": (
                _kid(t, "Month").text or "",
                _kid(t, "DayOfWeek").text or "",
                _kid(t, "Occurrence").text or "",
                _kid(t, "TimeOffset").text or "",
            )
            for t in group
        }
        assert (periods["Std"], periods["Dlt"]) == ((0, -60) if zone is london else (300, 240))
        return found

    assert flips(london) == {
        "Std": ("10", "Sunday", "-1", "PT2H0M"),  # DST ends: last Sunday of October, 02:00 BST
        "Dlt": ("3", "Sunday", "-1", "PT1H0M"),  # DST starts: last Sunday of March, 01:00 GMT
    }
    assert flips(new_york) == {
        "Std": ("11", "Sunday", "1", "PT2H0M"),
        "Dlt": ("3", "Sunday", "2", "PT2H0M"),
    }


def test_the_london_meeting_time_zone_is_last_sunday_of_october_and_march() -> None:
    zone = zone_for_name("GMT Standard Time", YEAR)
    assert zone is not None
    element = _xml(meeting_time_zone_xml(zone, identify(zone, YEAR)))
    standard, daylight = _kid(element, "Standard"), _kid(element, "Daylight")
    assert duration_minutes(_kid(element, "BaseOffset").text) == 0
    for change, month, clock in (
        (standard, "October", "02:00:00"),
        (daylight, "March", "01:00:00"),
    ):
        recurrence = _kid(change, "RelativeYearlyRecurrence")
        assert _kid(recurrence, "DaysOfWeek").text == "Sunday"
        assert _kid(recurrence, "DayOfWeekIndex").text == "Last"
        assert _kid(recurrence, "Month").text == month
        assert _kid(change, "Time").text == clock
    assert duration_minutes(_kid(daylight, "Offset").text) == -60


def test_an_iphone_made_blob_is_presented_under_the_windows_zone_it_matches() -> None:
    """An anonymous London blob (what iOS sends) is told to the Mac as GMT Standard Time; a New
    York one as Eastern Standard Time -- by rules, so the Mac resolves the zone by name."""
    for key, windows_id in (("Europe/London", "GMT Standard Time"),
                            ("America/New_York", "Eastern Standard Time")):  # fmt: skip
        anonymous = zone_from_blob(encode_timezone(key, year=YEAR))
        assert anonymous is not None and anonymous.name == ""
        assert identify(anonymous, YEAR).id == windows_id


# --------------------------------------------------------------------------- #
# What we read: the zone a client names, applied to zone-less local times
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("windows_id", "key"), DST_ZONES)
def test_a_client_sent_meeting_time_zone_is_read_back_to_zoneinfos_offsets(
    windows_id: str, key: str
) -> None:
    """Round trip through the wire: our own emission, stripped of its name so only the numbers
    carry the zone, is parsed into rules that give zoneinfo's offsets."""
    zone = zone_for_name(windows_id, YEAR)
    assert zone is not None
    element = _xml(meeting_time_zone_xml(zone, identify(zone, YEAR)))
    del element.attrib["TimeZoneName"]
    parsed = zone_from_meeting_timezone(element, YEAR)
    assert parsed is not None
    wrong = [
        (p.isoformat(), _oracle(key, p), utc_offset_minutes(parsed.rules, p))
        for p in _probe_points(key)
        if _oracle(key, p) != utc_offset_minutes(parsed.rules, p)
    ]
    assert wrong == []


def test_an_absolute_date_transition_is_taken_as_that_years_weekday_rule() -> None:
    """A MeetingTimeZone that states the change as the FIXED dates of 2026 (25 October / 29 March)
    maps to the weekday rule those dates are (last Sunday), so the change still lands on the
    right Sunday in 2026."""
    element = _xml(
        '<t:MeetingTimeZone TimeZoneName="Custom London"><t:BaseOffset>PT0S</t:BaseOffset>'
        "<t:Standard><t:Offset>PT0S</t:Offset><t:AbsoluteDate>2026-10-25</t:AbsoluteDate>"
        "<t:Time>02:00:00</t:Time></t:Standard>"
        "<t:Daylight><t:Offset>-PT1H</t:Offset><t:AbsoluteDate>2026-03-29</t:AbsoluteDate>"
        "<t:Time>01:00:00</t:Time></t:Daylight></t:MeetingTimeZone>"
    )
    zone = zone_from_meeting_timezone(element, YEAR)
    assert zone is not None and zone.rules.has_dst
    assert utc_offset_minutes(zone.rules, datetime(2026, 10, 25, 0, 59)) == 60
    assert utc_offset_minutes(zone.rules, datetime(2026, 10, 25, 1, 0)) == 0
    assert utc_offset_minutes(zone.rules, datetime(2026, 3, 29, 0, 59)) == 0
    assert utc_offset_minutes(zone.rules, datetime(2026, 3, 29, 1, 0)) == 60


def test_a_definition_with_inline_rules_for_an_unknown_id_is_read_through_the_change() -> None:
    """An Id we do not know, with Periods/Transitions inline (as a Mac sends an unlisted zone):
    the rules carry the day-of-week and week, not a date."""
    london = zone_for_name("GMT Standard Time", YEAR)
    assert london is not None
    fragment = definition_xml("t:StartTimeZone", "Custom Time", "(UTC+00:00) Custom", london.rules)
    parsed = zone_from_definition(_xml(fragment), YEAR)
    assert parsed is not None and parsed.rules.has_dst
    for when in _probe_points("Europe/London"):
        assert utc_offset_minutes(parsed.rules, when) == _oracle("Europe/London", when)


@pytest.mark.parametrize(
    ("zone_name", "local", "utc"),
    [
        # Zone-less local times -> UTC (a TimeZoneContext, or a zone element beside them).
        ("Eastern Standard Time", "2026-10-21T14:00:00", "2026-10-21T18:00:00Z"),  # EDT, -4
        (
            "Eastern Standard Time",
            "2026-10-28T14:00:00",
            "2026-10-28T18:00:00Z",
        ),  # EDT, week between
        ("Eastern Standard Time", "2026-11-04T14:00:00", "2026-11-04T19:00:00Z"),  # EST, -5
        ("GMT Standard Time", "2026-10-19T10:00:00", "2026-10-19T09:00:00Z"),  # BST
        ("GMT Standard Time", "2026-10-26T10:00:00", "2026-10-26T10:00:00Z"),  # GMT
        ("GMT Standard Time", "2026-10-25T00:30:00", "2026-10-24T23:30:00Z"),  # before the change
        ("GMT Standard Time", "2026-10-25T01:30:00", "2026-10-25T00:30:00Z"),  # the first 01:30
        ("GMT Standard Time", "2026-10-25T02:30:00", "2026-10-25T02:30:00Z"),  # GMT
        ("Eastern Standard Time", "2026-11-01T01:30:00", "2026-11-01T05:30:00Z"),  # first 01:30
        ("Eastern Standard Time", "2026-11-01T03:00:00", "2026-11-01T08:00:00Z"),
        # values that already carry an offset, and dates, are not zone-less and pass through
        ("GMT Standard Time", "2026-10-26T10:00:00Z", "2026-10-26T10:00:00Z"),
        ("GMT Standard Time", "2026-10-26T10:00:00+01:00", "2026-10-26T10:00:00+01:00"),
    ],
)
def test_zone_less_local_times_are_read_in_the_named_zone(
    zone_name: str, local: str, utc: str
) -> None:
    zone = zone_for_name(zone_name, YEAR)
    assert zone is not None
    assert localize_naive(local, zone) == utc


# --------------------------------------------------------------------------- #
# The Windows <-> IANA table the zones are looked up through
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("windows_id", "key"), DST_ZONES)
def test_the_dst_zones_map_to_the_expected_iana_keys_and_back(windows_id: str, key: str) -> None:
    assert iana_for_windows(windows_id) == key
    mapped = windows_for_iana(key)
    assert mapped is not None and mapped[0] == windows_id


#: Morocco's tzdata of 2026: the clocks go back for Ramadan (a pair of changes the annual rule
#: reproduces) and, on this day, stay at +00 for good -- a third change, of the STANDARD offset,
#: which one annual rule has no room for. The rules built for the Id (the EAS blob, the 2007
#: zone) stay one rule; the zone's own arithmetic, the EWS definition and the VTIMEZONE say the
#: change exactly (``AbsoluteDateTransition`` s, ``RDATE`` s): ``test_morocco_2026.py``.
_MOROCCO_STANDARD_CHANGE = datetime(2026, 9, 20)


def test_every_windows_zone_reproduces_every_2026_change_of_its_iana_zone() -> None:
    """All 139 Windows Ids: the rules built for the Id give zoneinfo's offset at the minute
    either side of each 2026 change (and mid-month). Morocco's Ramadan clock is among them;
    only what follows its permanent change to +00 on 20 September cannot be said with one
    annual rule (see ``_MOROCCO_STANDARD_CHANGE``): these are the one-rule rules."""
    wrong: list[str] = []
    for row in WINDOWS_TZ:
        zone = zone_for_name(row.windows_id, YEAR)
        assert zone is not None, row.windows_id
        for point in _probe_points(row.iana_key):
            if row.windows_id == "Morocco Standard Time" and point >= _MOROCCO_STANDARD_CHANGE:
                break
            if utc_offset_minutes(zone.rules, point) != _oracle(row.iana_key, point):
                wrong.append(f"{row.windows_id} @ {point.isoformat()}")
                break
    assert wrong == []


# --------------------------------------------------------------------------- #
# GetServerTimeZones: the definitions macOS fetches to interpret a zone Id
# --------------------------------------------------------------------------- #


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


def _definitions(messages: list[Element]) -> dict[str, Element]:
    (message,) = messages
    found: dict[str, Element] = {}
    for definition in message.iter(f"{{{NS_T}}}TimeZoneDefinition"):
        found[definition.get("Id") or ""] = definition
    return found


async def test_get_server_time_zones_gives_zoneinfos_offsets_through_both_changes(
    mac: EwsClient,
) -> None:
    """Asked by Windows Id and by IANA key, each full definition (Periods, one TransitionsGroup,
    the group-selecting Transition) read the way a client reads it matches zoneinfo at the minute
    either side of every 2026 change."""
    wanted = {
        "GMT Standard Time": "Europe/London",
        "Eastern Standard Time": "America/New_York",
        "Pacific Standard Time": "America/Los_Angeles",
        "W. Europe Standard Time": "Europe/Berlin",
        "Europe/London": "Europe/London",
        "America/New_York": "America/New_York",
    }
    definitions = _definitions(await mac.get_server_timezones(*wanted, full=True))
    assert set(definitions) == set(wanted)  # each echoed under the Id it was asked by
    for requested, key in wanted.items():
        definition = definitions[requested]
        wrong = [
            (p.isoformat(), _oracle(key, p), _definition_offset(definition, p))
            for p in _probe_points(key)
            if _oracle(key, p) != _definition_offset(definition, p)
        ]
        assert wrong == [], requested
        selector = _kid(_kid(definition, "Transitions"), "Transition")
        assert _kid(selector, "To").get("Kind") == "Group"


async def test_the_default_zone_set_is_dst_correct_for_every_zone_it_lists(
    mac: EwsClient,
) -> None:
    definitions = _definitions(await mac.get_server_timezones(full=True))
    assert set(definitions) == set(KNOWN_TIMEZONE_IDS)
    for key, definition in definitions.items():
        if key == "UTC":
            continue
        wrong = [
            (p.isoformat(), _oracle(key, p), _definition_offset(definition, p))
            for p in _probe_points(key)
            if _oracle(key, p) != _definition_offset(definition, p)
        ]
        assert wrong == [], key


# --------------------------------------------------------------------------- #
# GetUserAvailability's t:TimeZone (t:SerializableTimeZone, [MS-OXWAVLS] 3.1.4.1.3.19)
# --------------------------------------------------------------------------- #


def _serializable(
    bias: int,
    standard: tuple[int, str, int, int, str] | None,
    daylight: tuple[int, str, int, int, str] | None,
    *,
    year: int | None = None,
) -> Element:
    """A ``t:TimeZone``; each transition is (relative Bias, Time, DayOrder, Month, DayOfWeek)."""

    def transition(tag: str, spec: tuple[int, str, int, int, str] | None) -> str:
        if spec is None:
            spec = (0, "00:00:00", 0, 0, "Sunday")
        rel, clock, order, month, day = spec
        extra = f"<t:Year>{year}</t:Year>" if year is not None and month else ""
        return (
            f"<t:{tag}><t:Bias>{rel}</t:Bias><t:Time>{clock}</t:Time><t:DayOrder>{order}</t:DayOrder>"
            f"<t:Month>{month}</t:Month><t:DayOfWeek>{day}</t:DayOfWeek>{extra}</t:{tag}>"
        )

    return _xml(
        f"<t:TimeZone><t:Bias>{bias}</t:Bias>{transition('StandardTime', standard)}"
        f"{transition('DaylightTime', daylight)}</t:TimeZone>"
    )


LONDON_SERIALIZABLE = _serializable(
    0, (0, "02:00:00", 5, 10, "Sunday"), (-60, "01:00:00", 5, 3, "Sunday")
)
NEW_YORK_SERIALIZABLE = _serializable(
    300, (0, "02:00:00", 1, 11, "Sunday"), (-60, "02:00:00", 2, 3, "Sunday")
)


@pytest.mark.parametrize(
    ("element", "key"),
    [(LONDON_SERIALIZABLE, "Europe/London"), (NEW_YORK_SERIALIZABLE, "America/New_York")],
    ids=["london", "new-york"],
)
def test_a_serializable_time_zone_gives_zoneinfos_offsets_through_both_changes(
    element: Element, key: str
) -> None:
    rules = rules_from_serializable_time_zone(element)
    assert rules is not None and rules.has_dst
    wrong = [
        (p.isoformat(), _oracle(key, p), utc_offset_minutes(rules, p))
        for p in _probe_points(key)
        if _oracle(key, p) != utc_offset_minutes(rules, p)
    ]
    assert wrong == []


def test_the_ms_oxwavls_example_time_zone_is_pacific_with_the_old_april_rule() -> None:
    """The spec's own request (4.1): Bias 480, back to standard time the last Sunday of October
    02:00, forward the FIRST Sunday of April 02:00 (the pre-2007 US rule)."""
    rules = rules_from_serializable_time_zone(
        _serializable(480, (0, "02:00:00", 5, 10, "Sunday"), (-60, "02:00:00", 1, 4, "Sunday"))
    )
    assert rules is not None
    assert utc_offset_minutes(rules, datetime(2008, 1, 20, 12)) == -480  # PST
    assert utc_offset_minutes(rules, datetime(2008, 4, 6, 9, 59)) == -480
    assert utc_offset_minutes(rules, datetime(2008, 4, 6, 10, 0)) == -420  # 02:00 PST -> PDT
    assert utc_offset_minutes(rules, datetime(2008, 10, 26, 8, 59)) == -420
    assert utc_offset_minutes(rules, datetime(2008, 10, 26, 9, 0)) == -480  # 02:00 PDT -> PST


def test_a_zone_without_transitions_is_fixed_at_its_bias() -> None:
    """ "For time zones that do not have transitions, 0 (zero) SHOULD be used" (Month, DayOrder)."""
    tokyo = rules_from_serializable_time_zone(_serializable(-540, None, None))
    assert tokyo is not None and not tokyo.has_dst
    assert utc_offset_minutes(tokyo, datetime(2026, 7, 1)) == 540
    assert utc_offset_minutes(tokyo, datetime(2026, 1, 1)) == 540


def test_a_flat_utc_zone_is_plain_utc() -> None:
    """What a client with no zone to name sends: Bias 0 and the same do-nothing transition twice."""
    flat = (0, "00:00:00", 1, 1, "Sunday")
    rules = rules_from_serializable_time_zone(_serializable(0, flat, flat))
    assert rules is not None and rules.is_utc


def test_a_year_makes_day_order_the_day_of_the_month() -> None:
    """3.1.4.1.3.20: with a Year, DayOrder is the actual day (1-31) -- 25 October 2026 is the last
    Sunday of October, so the rule is the weekday rule that date falls on."""
    rules = rules_from_serializable_time_zone(
        _serializable(0, (0, "02:00:00", 25, 10, "Sunday"), (-60, "01:00:00", 29, 3, "Sunday"),
                      year=2026)
    )  # fmt: skip
    assert rules is not None and rules.has_dst
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 0, 59)) == 60
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 1, 0)) == 0


@pytest.mark.parametrize(
    "fragment",
    [
        "<t:TimeZone/>",
        "<t:TimeZone><t:Bias>garbage</t:Bias></t:TimeZone>",
        "<t:TimeZone><t:Bias>99999</t:Bias></t:TimeZone>",
    ],
)
def test_an_unreadable_serializable_time_zone_is_none(fragment: str) -> None:
    assert rules_from_serializable_time_zone(_xml(fragment)) is None
    assert rules_from_serializable_time_zone(None) is None


def test_junk_transitions_never_raise_and_leave_a_fixed_zone() -> None:
    junk = (0, "25:99:99", 99, 13, "Funday")
    rules = rules_from_serializable_time_zone(_serializable(300, junk, junk))
    assert rules is not None and not rules.has_dst and rules.bias == 300
