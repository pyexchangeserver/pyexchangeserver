"""The complete CLDR Windows<->IANA table in use.

Before, a Mac/Outlook event in any Windows zone outside a 20-row table (Singapore, Newfoundland,
Adelaide, ...) became a name-only zone with UTC arithmetic. These tests pin that the previously
unlisted Ids now round-trip Windows Id -> IANA -> a valid EAS blob with the right DST rules, on
every path that resolves a zone (EWS Id / MeetingTimeZone, inbound iMIP, EAS blobs), and that
GetServerTimeZones still serves exactly the curated default set unless asked for more.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from ews.test_ews_calendar_zones import (
    TIMEZONE_KEY,
    _as,
    _children,
    _create,
    _get,
    _item_id,
    _m,
    _seed_event,
    _single_item,
    _stored,
    _stored_rules,
    _t,
    _text,
)
from pyexchangeserver.content.calzone import identify, zone_for_name, zone_from_blob
from pyexchangeserver.content.imip import parse_vcalendar
from pyexchangeserver.content.tzblob import blob_standard_name, encode_timezone
from pyexchangeserver.content.windows_zones import WINDOWS_TZ, iana_for_windows, windows_for_iana
from pyexchangeserver.content.wintz import decode_timezone_blob, utc_offset_minutes
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations.getservertimezones import KNOWN_TIMEZONE_IDS
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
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


YEAR = 2026

#: (Windows Id, golden IANA key, bias, has DST, daylight bias) — none of these was in the
#: original 20-row table.
PREVIOUSLY_UNLISTED = [
    ("Singapore Standard Time", "Asia/Singapore", -480, False, 0),
    ("W. Australia Standard Time", "Australia/Perth", -480, False, 0),
    ("Newfoundland Standard Time", "America/St_Johns", 210, True, -60),
    ("Cen. Australia Standard Time", "Australia/Adelaide", -570, True, -60),
    ("Chatham Islands Standard Time", "Pacific/Chatham", -765, True, -60),
    ("Nepal Standard Time", "Asia/Kathmandu", -345, False, 0),
    ("Pacific Standard Time (Mexico)", "America/Tijuana", 480, True, -60),
    ("E. South America Standard Time", "America/Sao_Paulo", 180, False, 0),
    ("Iran Standard Time", "Asia/Tehran", -210, False, 0),
]


def _offset_at(zone_key: str, month: int, day: int) -> int:
    instant = datetime(YEAR, month, day, 12, tzinfo=UTC)
    offset = instant.astimezone(ZoneInfo(zone_key)).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


@pytest.mark.parametrize(
    ("windows_id", "iana_key", "bias", "has_dst", "daylight_bias"), PREVIOUSLY_UNLISTED
)
def test_a_previously_unlisted_windows_id_round_trips_to_a_valid_blob(
    windows_id: str, iana_key: str, bias: int, has_dst: bool, daylight_bias: int
) -> None:
    golden = iana_for_windows(windows_id)
    assert golden is not None and golden == iana_key
    assert ZoneInfo(golden).key == golden
    mapped = windows_for_iana(golden)
    assert mapped is not None and mapped[0] == windows_id  # and back again

    zone = zone_for_name(windows_id, YEAR)
    assert zone is not None and zone.name == windows_id and zone.rules_known
    again = zone_from_blob(zone.blob)  # a valid 172-byte blob that decodes to the same rules
    assert again is not None and again.rules == zone.rules == decode_timezone_blob(zone.blob)
    assert blob_standard_name(zone.blob) == windows_id
    assert (zone.rules.bias, zone.rules.has_dst) == (bias, has_dst)
    if has_dst:
        assert zone.rules.daylight_bias == daylight_bias
    # The rules reproduce the real zone's offset in mid-winter and mid-summer.
    for month in (1, 7):
        instant = datetime(YEAR, month, 15, 12)
        assert utc_offset_minutes(zone.rules, instant) == _offset_at(golden, month, 15)
    # Any IANA key of the Id (aliases included) resolves to the same Windows Id.
    assert identify(zone, YEAR).id == windows_id


@pytest.mark.parametrize("windows_id", [w for w, *_ in PREVIOUSLY_UNLISTED])
def test_the_windows_id_is_found_by_its_display_name_too(windows_id: str) -> None:
    display = next(z.windows_display_name for z in WINDOWS_TZ if z.windows_id == windows_id)
    zone = zone_for_name(display, YEAR)
    assert zone is not None and zone.name == windows_id


def test_every_windows_id_builds_a_zone_whose_rules_match_its_iana_zone() -> None:
    """The whole table, mid-winter and mid-summer (Morocco's Ramadan clock, which these two
    dates do not touch, is checked by ``test_dst_ews_zones.py`` and ``test_year_rules.py``)."""
    for row in WINDOWS_TZ:
        zone = zone_for_name(row.windows_id, YEAR)
        assert zone is not None, row.windows_id
        for month in (1, 7):
            instant = datetime(YEAR, month, 15, 12)
            assert utc_offset_minutes(zone.rules, instant) == _offset_at(row.iana_key, month, 15), (
                row.windows_id,
                month,
            )


@pytest.mark.parametrize(
    ("iana_key", "windows_id"),
    [
        ("America/St_Johns", "Newfoundland Standard Time"),
        ("Australia/Adelaide", "Cen. Australia Standard Time"),
        ("Pacific/Chatham", "Chatham Islands Standard Time"),
        ("Asia/Kathmandu", "Nepal Standard Time"),
        ("Asia/Tehran", "Iran Standard Time"),
    ],
)
def test_an_eas_clients_anonymous_blob_is_recognised_in_a_previously_unlisted_zone(
    iana_key: str, windows_id: str
) -> None:
    zone = zone_from_blob(encode_timezone(iana_key, year=YEAR))
    assert zone is not None and zone.name == ""
    assert identify(zone, YEAR).id == windows_id


def test_a_non_golden_key_keeps_its_city_but_is_presented_under_its_windows_id() -> None:
    zone = zone_for_name("Europe/Amsterdam", YEAR)
    assert zone is not None and zone.name == "Europe/Amsterdam"  # outbound TZID keeps the city
    assert identify(zone, YEAR).id == "W. Europe Standard Time"


# --------------------------------------------------------------------------- #
# Inbound iMIP
# --------------------------------------------------------------------------- #


def _invite(dtstart: str, extra: list[str] | None = None) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *(extra or []),
            "BEGIN:VEVENT",
            "UID:full-table-1",
            dtstart,
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


def test_an_invite_in_a_previously_unlisted_iana_zone_carries_its_windows_id() -> None:
    parsed = parse_vcalendar(_invite("DTSTART;TZID=Australia/Adelaide:20260713T100000"))
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.bias, rules.daylight_bias, rules.daylight_date.month) == (-570, -60, 10)
    assert blob_standard_name(parsed["timezone"]) == "Cen. Australia Standard Time"
    assert parsed["dtstart"] == "20260713T003000Z"  # 10:00 ACST (UTC+9:30)


def test_a_non_golden_iana_tzid_is_kept_in_the_blob() -> None:
    parsed = parse_vcalendar(_invite("DTSTART;TZID=Europe/Amsterdam:20260713T100000"))
    assert blob_standard_name(parsed["timezone"]) == "Europe/Amsterdam"


def test_an_outlook_invite_names_its_zone_by_the_canonical_windows_id() -> None:
    vtimezone = [
        "BEGIN:VTIMEZONE",
        "TZID:Newfoundland Standard Time",
        "BEGIN:STANDARD",
        "DTSTART:16011104T020000",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11",
        "TZOFFSETFROM:-0230",
        "TZOFFSETTO:-0330",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010311T020000",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=2SU;BYMONTH=3",
        "TZOFFSETFROM:-0330",
        "TZOFFSETTO:-0230",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]
    parsed = parse_vcalendar(
        _invite("DTSTART;TZID=Newfoundland Standard Time:20260713T100000", vtimezone)
    )
    assert blob_standard_name(parsed["timezone"]) == "Newfoundland Standard Time"
    assert decode_timezone_blob(parsed["timezone"]).bias == 210
    assert parsed["dtstart"] == "20260713T123000Z"  # 10:00 NDT (UTC-2:30)


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


async def test_a_start_timezone_id_in_a_previously_unlisted_zone_is_a_real_zone(
    ews: Fixture,
) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(modern, zone_xml='<t:StartTimeZone Id="Newfoundland Standard Time"/>')
        )
    )
    rules = _stored_rules(factory, item_id)
    assert (rules.bias, rules.has_dst, rules.daylight_bias) == (210, True, -60)  # not name-only
    item = await _get(modern, item_id)
    start_zone = item.find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == "Newfoundland Standard Time"
    assert start_zone.get("Name") == "(UTC-03:30) Newfoundland Standard Time"
    periods = start_zone.find(_t("Periods"))
    assert periods is not None
    assert sorted(p.get("Bias") or "" for p in periods) == ["PT2H30M", "PT3H30M"]
    assert _text(item, "StartTimeZoneId") == "Newfoundland Standard Time"


async def test_a_2007_meeting_timezone_name_in_a_previously_unlisted_zone(ews: Fixture) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                mac, zone_xml='<t:MeetingTimeZone TimeZoneName="Cen. Australia Standard Time"/>'
            )
        )
    )
    assert _stored_rules(factory, item_id).bias == -570
    zone = (await _get(mac, item_id)).find(_t("MeetingTimeZone"))
    assert zone is not None and zone.get("TimeZoneName") == "Cen. Australia Standard Time"
    assert _text(zone, "BaseOffset") == "-PT9H30M"
    assert zone.find(_t("Daylight")) is not None


async def test_start_timezone_id_text_in_a_previously_unlisted_zone(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                zone_id_xml="<t:StartTimeZoneId>Singapore Standard Time</t:StartTimeZoneId>",
            )
        )
    )
    assert _stored_rules(factory, item_id).bias == -480
    assert _text(await _get(modern, item_id), "StartTimeZoneId") == "Singapore Standard Time"


async def test_an_iphone_made_event_in_a_previously_unlisted_zone_reads_back_by_id(
    ews: Fixture,
) -> None:
    factory, client = ews
    item_id = _seed_event(
        factory,
        {
            "eas:Calendar:StartTime": "20260713T010000Z",
            "eas:Calendar:EndTime": "20260713T020000Z",
            TIMEZONE_KEY: encode_timezone("Australia/Adelaide", year=YEAR),
        },
    )
    zone = (await _get(_as(client, "Exchange2013_SP1"), item_id)).find(_t("StartTimeZone"))
    assert zone is not None and zone.get("Id") == "Cen. Australia Standard Time"
    assert _stored(factory, item_id, TIMEZONE_KEY) is not None


# --------------------------------------------------------------------------- #
# GetServerTimeZones regression
# --------------------------------------------------------------------------- #

_GSTZ_LOGGER = "pyexchangeserver.ews.operations.getservertimezones"


async def _zones(client: EwsClient, *ids: str, full: bool = False) -> list[Element]:
    (message,) = await client.get_server_timezones(*ids, full=full)
    assert message.get("ResponseClass") == "Success"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    return list(definitions.findall(_t("TimeZoneDefinition")))


async def test_get_server_timezones_without_ids_still_serves_the_curated_ten(ews: Fixture) -> None:
    """The full table must NOT widen the default response: still exactly the 10 IANA zones."""
    _, client = ews
    zones = await _zones(_as(client, "Exchange2013_SP1"))
    assert [z.get("Id") for z in zones] == list(KNOWN_TIMEZONE_IDS)
    assert len(zones) == 10


async def test_get_server_timezones_serves_previously_unlisted_windows_ids(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _, client = ews
    ids = ("Singapore Standard Time", "Newfoundland Standard Time", "Cen. Australia Standard Time")
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        zones = await _zones(_as(client, "Exchange2013_SP1"), *ids, full=True)
    assert [z.get("Id") for z in zones] == list(ids)  # echoed as the Windows Ids asked for
    assert zones[0].get("Name") == "(UTC+08:00) Singapore Standard Time"
    newfoundland = zones[1]
    periods = newfoundland.find(_t("Periods"))
    assert periods is not None
    assert sorted(p.get("Bias") or "" for p in periods) == ["PT2H30M", "PT3H30M"]
    assert len(list(zones[2].iter(_t("RecurringDayTransition")))) == 2  # Adelaide has DST
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


async def test_get_server_timezones_still_skips_an_unknown_windows_id(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        zones = await _zones(_as(client, "Exchange2013_SP1"), "Atlantis Standard Time")
    assert zones == []
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_get_server_timezones_id_only_for_previously_unlisted_ids(ews: Fixture) -> None:
    _, client = ews
    (zone,) = await _zones(_as(client, "Exchange2013_SP1"), "Nepal Standard Time", full=False)
    assert zone.get("Id") == "Nepal Standard Time" and len(zone) == 0
    assert _children(zone) == []
