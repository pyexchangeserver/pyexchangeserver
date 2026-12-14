"""Morocco 2026: a year that no annual rule can say, said exactly where the protocols allow.

tzdata (2026) gives Africa/Casablanca three changes of its offset in 2026: back to +00 for Ramadan
on 15 February, forward again on 22 March, and back to +00 for good on 20 September (2027 and
after: +00, no clock changes). One annual rule (a standard and a daylight onset) holds two of them.

What is checked here, against ``zoneinfo`` and instant by instant (every three hours of 2025 to
2028, and the minute either side of every change):

* the server's own arithmetic (it asks the zone for the year of the instant);
* the EWS ``TimeZoneDefinition`` of an item and of GetServerTimeZones: the year's changes are
  ``AbsoluteDateTransition`` s between groups of one period;
* the ``VTIMEZONE`` of an invitation: the year's onsets, with ``RDATE`` s;

each read by code that shares nothing with the server's own readers (``zone_evaluators``). And
what stays as it was: the EAS blob and the 2007 ``t:MeetingTimeZone`` hold one rule, the first two
changes of the year.

The zone is the real one, so the tests need a tzdata with the 2026 change (2026c on, which is what
the image and the ``tzdata`` package both have). Which offsets it has does not depend on how the
data is packed (positive or negative DST), and nothing here looks at the DST flag.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta, tzinfo
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import (
    CalendarZone,
    key_year_changes,
    utc_to_local_compact,
    year_changes,
    year_runs,
    zone_for_name,
    zone_offset_minutes,
)
from pyexchangeserver.content.imip import Party, build_vcalendar, parse_vcalendar
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence, expand
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.windows_zones import WINDOWS_TZ
from pyexchangeserver.content.wintz import build_vtimezone, decode_timezone_blob, utc_offset_minutes
from pyexchangeserver.ews import timezones
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import getservertimezones
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.timezones import definition_xml, zone_elements_xml, zone_from_definition
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.meetings import _zone_spelling
from pyexchangeserver.store import (
    OutboundMessage,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from zone_evaluators import (
    definition_evaluator,
    vtimezone_changes,
    vtimezone_evaluator,
)

KEY = "Africa/Casablanca"
WINDOWS_ID = "Morocco Standard Time"
ORACLE = ZoneInfo(KEY)
MONDAY = 2


def _offset(utc: datetime) -> int:
    """What zoneinfo says: the offset of Africa/Casablanca (minutes) at a naive-UTC instant."""
    offset = utc.replace(tzinfo=UTC).astimezone(ORACLE).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _changes_of(year: int) -> list[tuple[datetime, int, int]]:
    """Every change of Casablanca's offset in ``year`` found by looking minute by minute around
    every day boundary where it differs: (UTC instant, offset before, offset after)."""
    found: list[tuple[datetime, int, int]] = []
    day = datetime(year, 1, 1)
    while day < datetime(year + 1, 1, 1):
        if _offset(day) != _offset(day + timedelta(days=1) - timedelta(minutes=1)):
            moment = day
            while moment < day + timedelta(days=1):
                after = moment + timedelta(minutes=1)
                if _offset(after) != _offset(moment):
                    found.append((after, _offset(moment), _offset(after)))
                moment = after
        day += timedelta(days=1)
    return found


def _instants(first_year: int, last_year: int) -> list[datetime]:
    """Every three hours of the years, and the minute either side of each change of Casablanca's
    offset in them."""
    moment = datetime(first_year, 1, 1)
    out: list[datetime] = []
    while moment < datetime(last_year + 1, 1, 1):
        out.append(moment)
        moment += timedelta(hours=3)
    for year in range(first_year, last_year + 1):
        for at, _before, _after in _changes_of(year):
            out += [at - timedelta(minutes=1), at, at + timedelta(minutes=1)]
    return sorted(set(out))


def _element(xml: str) -> Element:
    return SafeET.fromstring(f'<r xmlns:t="{NS_T}">{xml}</r>')[0]


def _t(name: str) -> str:
    return f"{{{NS_T}}}{name}"


def _one(parent: Element, name: str, ns: str = NS_T) -> Element:
    child = parent.find(f"{{{ns}}}{name}")
    assert child is not None, name
    return child


def _kind(transition: Element) -> str | None:
    target = transition.find(_t("To"))
    assert target is not None
    return target.get("Kind")


def _item_definition(year: int) -> Element:
    zone = zone_for_name(WINDOWS_ID, year)
    assert zone is not None
    before, _after = zone_elements_xml(zone, 2013, year)
    return _element(before[0])


def _server_definition(year: int) -> Element:
    return _element(getservertimezones._definition_xml(KEY, year, True))  # noqa: SLF001


def _vtimezone(year: int) -> list[str]:
    zone = zone_for_name(WINDOWS_ID, year)
    assert zone is not None
    spelled = _zone_spelling(zone.blob, None, year)
    assert spelled is not None
    return spelled[2]


# --------------------------------------------------------------------------- #
# What tzdata says
# --------------------------------------------------------------------------- #


def test_tzdata_has_three_changes_in_2026_and_none_after() -> None:
    changes = _changes_of(2026)
    assert [(at.month, at.day, before, after) for at, before, after in changes] == [
        (2, 15, 60, 0),  # Ramadan: the clocks go back to +00
        (3, 22, 0, 60),  # and forward again
        (9, 20, 60, 0),  # and back to +00 for good
    ]
    assert _changes_of(2027) == [] and _changes_of(2030) == []
    assert _offset(datetime(2027, 7, 1)) == 0 and _offset(datetime(2028, 7, 1)) == 0


def test_the_zone_says_which_years_one_rule_cannot_hold() -> None:
    zone = zone_for_name(WINDOWS_ID, 2025)
    assert zone is not None
    pinned = year_changes(zone, 2025)
    assert list(pinned) == [2026]
    assert [(c.utc, c.before, c.after) for c in pinned[2026]] == _changes_of(2026)
    # a zone whose window does not reach the year has none, and a steady zone never does
    later = zone_for_name(WINDOWS_ID, 2027)
    assert later is not None and year_changes(later, 2027) == {}
    london = zone_for_name("GMT Standard Time", 2026)
    assert london is not None and year_changes(london, 2026) == {}
    # the year is a run of its own, and so is the year after it
    runs = year_runs(zone, 2025)
    assert runs is not None and [first for first, _rules in runs] == [2025, 2026, 2027]


def test_only_morocco_and_the_west_bank_have_such_a_year() -> None:
    """Only Morocco 2026 and the West Bank from 2040 (two Ramadans in a year) have more changes
    than a rule holds: nothing else is touched, so every other zone's output is what it was."""
    found: dict[str, set[int]] = {}
    for row in WINDOWS_TZ:
        for first in range(2024, 2041, 5):
            for year in key_year_changes(row.iana_key, first):
                found.setdefault(row.windows_id, set()).add(year)
    assert set(found) == {WINDOWS_ID, "West Bank Standard Time"}
    assert found[WINDOWS_ID] == {2026}
    assert min(found["West Bank Standard Time"]) == 2040


# --------------------------------------------------------------------------- #
# Instant by instant
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("item_year", [2025, 2026])
def test_every_surface_that_can_say_it_is_exact_in_2025_to_2028(item_year: int) -> None:
    """An item of ``item_year`` and the definitions served in that year: the server's arithmetic,
    the EWS definition of the item and of GetServerTimeZones, the VTIMEZONE of an invitation."""
    zone = zone_for_name(WINDOWS_ID, item_year)
    assert zone is not None
    surfaces: dict[str, Callable[[datetime], int]] = {
        "server": lambda utc: zone_offset_minutes(zone, utc),
        "ews item": definition_evaluator(_item_definition(item_year)),
        "ews GetServerTimeZones": definition_evaluator(_server_definition(item_year)),
        "vtimezone": vtimezone_evaluator(_vtimezone(item_year)),
    }
    wrong: dict[str, list[str]] = {name: [] for name in surfaces}
    for utc in _instants(item_year, 2028):
        for name, offset in surfaces.items():
            if offset(utc) != _offset(utc):
                wrong[name].append(utc.isoformat())
    assert {name: found[:3] for name, found in wrong.items()} == {name: [] for name in surfaces}


def test_the_minute_either_side_of_each_2026_change_is_right_on_every_surface() -> None:
    zone = zone_for_name(WINDOWS_ID, 2026)
    assert zone is not None
    offsets = [
        lambda utc: zone_offset_minutes(zone, utc),
        definition_evaluator(_item_definition(2026)),
        definition_evaluator(_server_definition(2026)),
        vtimezone_evaluator(_vtimezone(2026)),
    ]
    for at, before, after in _changes_of(2026):
        for offset in offsets:
            assert offset(at - timedelta(minutes=1)) == before
            assert offset(at) == after


def test_the_eas_blob_and_the_2007_zone_hold_one_rule_and_keep_it() -> None:
    """The EAS TimeZone blob and the 2007 ``t:MeetingTimeZone`` hold one annual rule, the first
    two changes of the year; they do not say the third (20 September). That is what the protocols
    can say, and what they said before."""
    zone = zone_for_name(WINDOWS_ID, 2026)
    assert zone is not None
    assert zone.rules == decode_timezone_blob(encode_timezone(KEY, year=2026))
    wrong = [
        utc for utc in _instants(2026, 2026) if utc_offset_minutes(zone.rules, utc) != _offset(utc)
    ]
    assert wrong and min(wrong) >= datetime(2026, 9, 20) and max(wrong) < datetime(2027, 1, 1)
    before, _after = zone_elements_xml(zone, 2007, 2026)
    assert len(before) == 1 and before[0].startswith("<t:MeetingTimeZone")
    assert "AbsoluteDateTransition" not in before[0]
    assert before[0].count("<t:Standard>") == 1 and before[0].count("<t:Daylight>") == 1


# --------------------------------------------------------------------------- #
# The EWS definition
# --------------------------------------------------------------------------- #


def test_the_definition_says_2026_as_absolute_transitions_to_spell_groups() -> None:
    element = _item_definition(2025)
    transitions = element.find(_t("Transitions"))
    assert transitions is not None
    said = [
        (
            child.tag.rsplit("}", 1)[-1],
            _kind(child),
            _one(child, "To").text,
            child.findtext(_t("DateTime")),
        )
        for child in transitions
    ]
    period_list = element.find(_t("Periods"))
    assert period_list is not None
    periods = {p.get("Id"): p for p in period_list}
    assert len(periods) == len([p.get("Id") for p in period_list])  # unique Ids
    # the 2025 group; the spell in effect on 1 January 2026, then a group for each change (a
    # spell that comes again is the same group); then 2027 on
    assert said == [
        ("Transition", "Group", "0", None),
        ("AbsoluteDateTransition", "Group", "1", "2026-01-01T00:00:00"),
        ("AbsoluteDateTransition", "Group", "2", "2026-02-15T03:00:00"),  # +01 before the change
        ("AbsoluteDateTransition", "Group", "1", "2026-03-22T02:00:00"),  # +00
        ("AbsoluteDateTransition", "Group", "2", "2026-09-20T02:00:00"),  # +01
        ("AbsoluteDateTransition", "Group", "3", "2027-01-01T00:00:00"),
    ]
    groups = element.find(_t("TransitionsGroups"))
    assert groups is not None and [g.get("Id") for g in groups] == ["0", "1", "2", "3"]
    for spell in (groups[1], groups[2]):  # one transition to one period, as a run without DST
        assert [c.tag for c in spell] == [_t("Transition")]
        assert _kind(spell[0]) == "Period" and _one(spell[0], "To").text in periods
    assert {_one(groups[1][0], "To").text, _one(groups[2][0], "To").text} != {None}
    assert _one(groups[1][0], "To").text != _one(groups[2][0], "To").text
    assert {p.get("Bias") for p in periods.values()} == {"PT0H0M", "-PT1H0M"}


def test_a_definition_that_begins_in_the_year_starts_with_a_group() -> None:
    element = _item_definition(2026)
    transitions = element.find(_t("Transitions"))
    assert transitions is not None
    first = transitions[0]
    assert first.tag == _t("Transition")
    assert _kind(first) == "Group"
    assert [c.tag for c in transitions[1:]] == [_t("AbsoluteDateTransition")] * 4
    groups = element.find(_t("TransitionsGroups"))
    assert groups is not None and [g.get("Id") for g in groups] == ["0", "1", "2"]


def test_no_top_level_transition_of_any_zone_names_a_period() -> None:
    """The top-level ``t:Transitions`` only ever name groups (what Exchange's own definitions do),
    for every Windows zone, in every year window that holds a year of exact changes or not."""
    for row in WINDOWS_TZ:
        for year in (2025, 2026, 2030, 2035):
            zone = zone_for_name(row.windows_id, year)
            assert zone is not None
            before, _after = zone_elements_xml(zone, 2013, year)
            top = _element(before[0]).find(_t("Transitions"))
            if top is None:
                continue
            assert {_kind(child) for child in top} == {"Group"}, (row.windows_id, year)
            xml = getservertimezones._definition_xml(row.iana_key, year, True)  # noqa: SLF001
            server_top = _element(xml).find(_t("Transitions"))
            if server_top is not None:
                assert {_kind(child) for child in server_top} == {"Group"}, (row.iana_key, year)


@pytest.mark.parametrize("year", range(2025, 2037))
def test_our_own_definition_parses_back_to_the_rule_of_each_year(year: int) -> None:
    """The definition read by our own reader (the rules of a zone it names by an Id of its own):
    the rule of every year of the window is the one the EAS blob of that year has."""
    wanted = decode_timezone_blob(encode_timezone(KEY, year=year))
    element = _item_definition(2025)
    rules = timezones._rules_from_definition(element, year)  # noqa: SLF001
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


def test_a_zone_with_an_id_of_its_own_is_read_back_with_the_rule_of_the_year() -> None:
    zone = zone_for_name(WINDOWS_ID, 2025)
    assert zone is not None
    runs, changes = year_runs(zone, 2025), year_changes(zone, 2025)
    xml = definition_xml(
        "t:StartTimeZone", "Custom Casablanca", "Custom Casablanca", zone.rules,
        runs=runs, changes=changes,
    )  # fmt: skip
    element = _element(xml)
    for year in (2025, 2026, 2027):
        read = zone_from_definition(element, year)
        assert read is not None and read.name == "Custom Casablanca"
        assert read.rules == decode_timezone_blob(encode_timezone(KEY, year=year)), year


def test_a_definition_by_a_known_id_reads_as_the_zone_and_so_is_exact_for_the_server() -> None:
    """A client that echoes our definition back names the zone by its Id, which resolves to the
    server's own arithmetic: exact in every year."""
    element = _item_definition(2025)
    zone = zone_from_definition(element, 2026)
    assert zone is not None and zone.name == WINDOWS_ID
    for utc in _instants(2026, 2027)[::7]:
        assert zone_offset_minutes(zone, utc) == _offset(utc)


# --------------------------------------------------------------------------- #
# The VTIMEZONE
# --------------------------------------------------------------------------- #


def test_the_vtimezone_says_every_onset_of_2026_and_ours_reads_it_back() -> None:
    lines = _vtimezone(2025)
    assert "TZID:Africa/Casablanca" in lines or lines[1] == "TZID:Africa/Casablanca"
    onsets = [c for c in vtimezone_changes(lines) if c[0].year == 2026]
    assert onsets == _changes_of(2026)
    # three onsets, in two observances; the second of a kind is an RDATE
    year = [line for line in lines if line.startswith("X-PYX-YEARS:2026-2026")]
    assert len(year) == 2
    assert sum(line.startswith("RDATE:") for line in lines) == 1
    assert any(line.startswith("RDATE:20260920T020000") for line in lines)


def _read_back(tzid: str, vtimezone: list[str], local: datetime) -> tuple[str, str | None]:
    """What our inbound parser makes of an invitation for ``local`` in the zone: its UTC start
    and the zone blob."""
    message = build_vcalendar(
        uid="morocco",
        dtstamp="20260101T000000Z",
        dtstart=local.strftime("%Y%m%dT%H%M%S"),
        dtend=(local + timedelta(hours=1)).strftime("%Y%m%dT%H%M%S"),
        summary="Zoned",
        organizer=Party(email="organizer@example.test"),
        attendees=[Party(email="attendee@example.test")],
        tzid=tzid,
        vtimezone=vtimezone,
    )
    placed = parse_vcalendar(message)
    return placed["dtstart"], placed.get("timezone")


@pytest.mark.parametrize("month", [1, 2, 3, 7, 9, 10, 11, 12])
def test_our_reader_places_a_2026_meeting_exactly_by_the_iana_tzid(month: int) -> None:
    local = datetime(2026, month, 16, 9)
    utc, blob = _read_back("Africa/Casablanca", _vtimezone(2025), local)
    wanted = local.replace(tzinfo=ORACLE).astimezone(UTC)
    assert utc == wanted.strftime("%Y%m%dT%H%M%SZ")
    assert blob


@pytest.mark.parametrize("month", [1, 2, 3, 7])
def test_our_reader_reads_the_year_rule_from_a_vtimezone_with_a_tzid_of_its_own(
    month: int,
) -> None:
    """A TZID nothing else knows is read through its VTIMEZONE: the year's rule, as a stored blob
    holds it, which is right from 1 January to 20 September."""
    local = datetime(2026, month, 16, 9)
    zone = zone_for_name(WINDOWS_ID, 2025)
    assert zone is not None
    vtimezone = build_vtimezone(
        zone.rules, "Custom Casablanca", year_runs(zone, 2025), year_changes(zone, 2025)
    )
    utc, blob = _read_back("Custom Casablanca", vtimezone, local)
    assert utc == local.replace(tzinfo=ORACLE).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    assert blob is not None
    assert decode_timezone_blob(blob) == decode_timezone_blob(encode_timezone(KEY, year=2026))


# --------------------------------------------------------------------------- #
# A weekly series across the change
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("first_local", "weeks"),
    [
        (datetime(2026, 9, 7, 9), 8),  # Mondays from 7 September: the change is the Sunday before
        (datetime(2026, 1, 5, 9), 52),  # a series that crosses all three changes of 2026
        (datetime(2025, 6, 2, 9), 100),  # started the year before, into 2027
    ],
)
def test_a_weekly_series_across_20_september_keeps_its_wall_clock(
    first_local: datetime, weeks: int
) -> None:
    zone = zone_for_name(WINDOWS_ID, first_local.year)
    assert zone is not None
    start = first_local.replace(tzinfo=ORACLE).astimezone(UTC)
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MONDAY, first_day_of_week=0)
    found = expand(
        start,
        start + timedelta(hours=1),
        rec,
        None,
        start - timedelta(days=1),
        start + timedelta(weeks=weeks) + timedelta(days=1),
        zone.blob,
        max_occurrences=500,
    )
    assert len(found) >= weeks
    expected = [
        (first_local + timedelta(weeks=week)).replace(tzinfo=ORACLE).astimezone(UTC)
        for week in range(len(found))
    ]
    assert [o.start for o in found] == expected
    assert {o.start.astimezone(ORACLE).hour for o in found} == {9}  # 09:00 local, always
    for occurrence in found:  # and the server's own conversion agrees, occurrence by occurrence
        local = utc_to_local_compact(occurrence.start.strftime("%Y%m%dT%H%M%SZ"), zone)
        assert local.endswith("T090000")


def test_the_instants_of_the_series_move_by_an_hour_on_the_sunday() -> None:
    zone = zone_for_name(WINDOWS_ID, 2026)
    assert zone is not None
    start = datetime(2026, 9, 7, 9, tzinfo=ORACLE).astimezone(UTC)
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MONDAY, first_day_of_week=0)
    found = expand(
        start, start + timedelta(hours=1), rec, None,
        start - timedelta(days=1), start + timedelta(weeks=4), zone.blob, max_occurrences=10,
    )  # fmt: skip
    assert [(o.start.day, o.start.hour) for o in found] == [(7, 8), (14, 8), (21, 9), (28, 9)]


# --------------------------------------------------------------------------- #
# End to end, through EWS
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def mac(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


async def test_a_weekly_meeting_made_in_morocco_goes_out_and_comes_back_exact(
    mac: tuple[sessionmaker[Session], TestClient],
) -> None:
    """Created over EWS in ``Morocco Standard Time`` for 09:00 on Monday 7 September 2026 (the
    clocks are at +01; they go to +00 on the 20th): the invitation's VTIMEZONE, and the zone EWS
    gives back for the item (the response is schema-validated by the suite), say every instant."""
    factory, client = mac
    ews = EwsClient(client, username="alice@example.com", password="pw", version="Exchange2013_SP1")
    recurrence = (
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
        "<t:NoEndRecurrence><t:StartDate>2026-09-07Z</t:StartDate></t:NoEndRecurrence>"
        "</t:Recurrence>"
    )
    zones = f'<t:StartTimeZone Id="{WINDOWS_ID}"/><t:EndTimeZone Id="{WINDOWS_ID}"/>'
    (created,) = await ews.create_calendar_meeting(
        "Weekly in Casablanca",
        "2026-09-07T08:00:00Z",  # 09:00 at +01
        "2026-09-07T09:00:00Z",
        required=["bob@remote.example"],
        send_meeting_invitations="SendToAllAndSaveCopy",
        recurrence_xml=recurrence,
        zone_xml=zones,
    )
    assert created.get("ResponseClass") == "Success", created.findtext(f"{{{NS_M}}}ResponseCode")
    item = _one(created, "Items", NS_M)[0]
    item_id = _one(item, "ItemId").attrib["Id"]

    # the invitation that went out: local time and a VTIMEZONE that says every change of 2026
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        mime = message_from_bytes(bytes(queued.mime_blob), policy=default_policy)
    part = next(p for p in mime.walk() if p.get_content_type() == "text/calendar")
    ical = part.get_content()
    assert "DTSTART;TZID=Africa/Casablanca:20260907T090000" in ical
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in ical
    lines = [
        line.strip()
        for line in ical.replace("\r\n ", "").splitlines()
        if line.strip() and not line.startswith(("DTSTART;", "DTEND;"))
    ]
    start = lines.index("BEGIN:VTIMEZONE")
    vtimezone = lines[start : lines.index("END:VTIMEZONE") + 1]
    onsets = [c for c in vtimezone_changes(vtimezone) if c[0].year == 2026]
    assert onsets == _changes_of(2026)
    exact = vtimezone_evaluator(vtimezone)
    assert all(exact(utc) == _offset(utc) for utc in _instants(2026, 2028))

    # the item as a 2013 client reads it back: the start zone, and the zone's definition
    (got,) = await ews.get_item(item_id)
    assert got.get("ResponseClass") == "Success"
    shown = _one(got, "Items", NS_M)[0]
    start_zone = shown.find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == WINDOWS_ID
    definition = definition_evaluator(start_zone)
    assert all(definition(utc) == _offset(utc) for utc in _instants(2026, 2028))
    assert _one(shown, "Start").text == "2026-09-07T08:00:00Z"


class _Clock(datetime):
    """``datetime.now`` of 2026, the year of the change."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return datetime(2026, 11, 1, tzinfo=tz)


async def test_get_server_time_zones_serves_the_exact_definition(
    mac: tuple[sessionmaker[Session], TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked by Windows Id and by IANA key, in autumn 2026 (the response is schema-validated by
    the suite: ``AbsoluteDateTransition`` between groups of one period is allowed)."""
    _factory, client = mac
    ews = EwsClient(client, username="alice@example.com", password="pw")
    monkeypatch.setattr(getservertimezones, "datetime", _Clock)
    (message,) = await ews.get_server_timezones(WINDOWS_ID, KEY, "Europe/London", full=True)
    found = {d.get("Id"): d for d in message.iter(_t("TimeZoneDefinition"))}
    assert set(found) == {WINDOWS_ID, KEY, "Europe/London"}
    for zone_id in (WINDOWS_ID, KEY):
        offset = definition_evaluator(found[zone_id])
        assert all(offset(utc) == _offset(utc) for utc in _instants(2026, 2030)), zone_id
    steady = found["Europe/London"]
    assert _one(steady, "Transitions").findall(_t("AbsoluteDateTransition")) == []
    assert len(list(_one(steady, "TransitionsGroups"))) == 1


# --------------------------------------------------------------------------- #
# The other zone with such a year: the West Bank's two Ramadans of 2040
# --------------------------------------------------------------------------- #


def test_the_west_bank_in_2040_is_said_exactly_too() -> None:
    zone = zone_for_name("West Bank Standard Time", 2035)
    assert zone is not None
    oracle = ZoneInfo("Asia/Hebron")

    def truth(utc: datetime) -> int:
        offset = utc.replace(tzinfo=UTC).astimezone(oracle).utcoffset()
        assert offset is not None
        return int(offset.total_seconds() // 60)

    changes = year_changes(zone, 2035)
    assert list(changes) == list(range(2040, 2046)) and len(changes[2040]) == 4
    before, _after = zone_elements_xml(zone, 2013, 2035)
    ews = definition_evaluator(_element(before[0]))
    ical = vtimezone_evaluator(_spelled(zone, 2035))
    moment = datetime(2035, 1, 1)
    while moment < datetime(2043, 1, 1):
        assert ews(moment) == truth(moment), moment
        assert ical(moment) == truth(moment), moment
        moment += timedelta(hours=6)
    for change in changes[2040]:
        for at in (change.utc - timedelta(minutes=1), change.utc):
            assert ews(at) == truth(at) and ical(at) == truth(at)


def _spelled(zone: CalendarZone, year: int) -> list[str]:
    spelled = _zone_spelling(zone.blob, None, year)
    assert spelled is not None
    return spelled[2]
