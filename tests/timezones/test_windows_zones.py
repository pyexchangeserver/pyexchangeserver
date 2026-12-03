"""Windows-Id <-> IANA alias table (r5d-item-05)."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.windows_zones import (
    WINDOWS_TZ,
    WindowsZone,
    iana_for_windows,
    is_golden_key,
    windows_for_iana,
)
from pyexchangeserver.content.windows_zones_data import IANA_TO_WINDOWS


@pytest.mark.parametrize("zone", WINDOWS_TZ, ids=lambda zone: zone.windows_id)
def test_alias_table_bidirectional(zone: WindowsZone) -> None:
    """Every row round-trips: windows -> iana -> (windows, display_name)."""
    iana_key = iana_for_windows(zone.windows_id)
    assert iana_key is not None
    assert iana_key == zone.iana_key
    assert windows_for_iana(iana_key) == (zone.windows_id, zone.windows_display_name)


def test_alias_table_unique_windows_ids() -> None:
    ids = [zone.windows_id for zone in WINDOWS_TZ]
    assert len(ids) == len(set(ids))


def test_alias_table_unique_iana_keys() -> None:
    keys = [zone.iana_key for zone in WINDOWS_TZ]
    assert len(keys) == len(set(keys))


def test_iana_for_windows_unknown_returns_none() -> None:
    assert iana_for_windows("Not A Real Windows Id") is None


def test_windows_for_iana_unknown_returns_none() -> None:
    assert windows_for_iana("Not/A/Real/Iana/Key") is None


# --------------------------------------------------------------------------- #
# The complete CLDR table
# --------------------------------------------------------------------------- #

#: The 20 zones the table carried before it became the complete CLDR mapping, in their
#: original order, with their real Windows display strings (still resolvable and still first).
LEGACY_ROWS = [
    ("UTC", "UTC", "(UTC) Coordinated Universal Time"),
    ("Eastern Standard Time", "America/New_York", "(UTC-05:00) Eastern Time (US & Canada)"),
    ("Central Standard Time", "America/Chicago", "(UTC-06:00) Central Time (US & Canada)"),
    ("Mountain Standard Time", "America/Denver", "(UTC-07:00) Mountain Time (US & Canada)"),
    ("Pacific Standard Time", "America/Los_Angeles", "(UTC-08:00) Pacific Time (US & Canada)"),
    ("GMT Standard Time", "Europe/London", "(UTC+00:00) Dublin, Edinburgh, Lisbon, London"),
    ("Romance Standard Time", "Europe/Paris", "(UTC+01:00) Brussels, Copenhagen, Madrid, Paris"),
    ("Tokyo Standard Time", "Asia/Tokyo", "(UTC+09:00) Osaka, Sapporo, Tokyo"),
    ("China Standard Time", "Asia/Shanghai", "(UTC+08:00) Beijing, Chongqing, Hong Kong, Urumqi"),
    ("AUS Eastern Standard Time", "Australia/Sydney", "(UTC+10:00) Canberra, Melbourne, Sydney"),
    (
        "W. Europe Standard Time",
        "Europe/Berlin",
        "(UTC+01:00) Amsterdam, Berlin, Bern, Rome, Stockholm, Vienna",
    ),
    (
        "Central Europe Standard Time",
        # The old table paired this Id with Europe/Warsaw, which CLDR files under "Central
        # European Standard Time"; the rules are the same, the golden key is now CLDR's.
        "Europe/Budapest",
        "(UTC+01:00) Belgrade, Bratislava, Budapest, Ljubljana, Prague",
    ),
    ("India Standard Time", "Asia/Kolkata", "(UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi"),
    ("SE Asia Standard Time", "Asia/Bangkok", "(UTC+07:00) Bangkok, Hanoi, Jakarta"),
    ("Russian Standard Time", "Europe/Moscow", "(UTC+03:00) Moscow, St. Petersburg"),
    ("Hawaiian Standard Time", "Pacific/Honolulu", "(UTC-10:00) Hawaii"),
    ("Alaskan Standard Time", "America/Anchorage", "(UTC-09:00) Alaska"),
    ("Atlantic Standard Time", "America/Halifax", "(UTC-04:00) Atlantic Time (Canada)"),
    ("New Zealand Standard Time", "Pacific/Auckland", "(UTC+12:00) Auckland, Wellington"),
    ("Arabian Standard Time", "Asia/Dubai", "(UTC+04:00) Abu Dhabi, Muscat"),
]


def test_the_table_is_the_complete_cldr_set() -> None:
    assert len(WINDOWS_TZ) >= 135
    assert len(IANA_TO_WINDOWS) >= 580  # every listed key, aliases included
    for windows_id in (
        "China Standard Time",
        "Tokyo Standard Time",
        "India Standard Time",
        "Romance Standard Time",
        "Singapore Standard Time",
        "Newfoundland Standard Time",
        "Cen. Australia Standard Time",
        "E. South America Standard Time",
        "SA Pacific Standard Time",
        "Mountain Standard Time (Mexico)",
        "Nepal Standard Time",
        "Chatham Islands Standard Time",
        "UTC+12",
    ):
        assert iana_for_windows(windows_id) is not None, windows_id


def test_the_original_zones_keep_their_order_and_real_display_names() -> None:
    assert [tuple(zone) for zone in WINDOWS_TZ[: len(LEGACY_ROWS)]] == LEGACY_ROWS
    rest = [zone.windows_id for zone in WINDOWS_TZ[len(LEGACY_ROWS) :]]
    assert rest == sorted(rest)  # the remainder is alphabetical, deterministic


def test_every_display_name_is_unique_and_non_empty() -> None:
    names = [zone.windows_display_name for zone in WINDOWS_TZ]
    assert all(names) and len(names) == len(set(names))


def test_derived_display_names_carry_the_standard_offset_and_the_id() -> None:
    by_id = {zone.windows_id: zone.windows_display_name for zone in WINDOWS_TZ}
    assert by_id["Singapore Standard Time"] == "(UTC+08:00) Singapore Standard Time"
    assert by_id["Newfoundland Standard Time"] == "(UTC-03:30) Newfoundland Standard Time"
    assert by_id["UTC+12"] == "(UTC+12:00) Coordinated Universal Time+12"


def test_every_golden_key_is_a_loadable_iana_zone_and_a_golden_key() -> None:
    for zone in WINDOWS_TZ:
        ZoneInfo(zone.iana_key)  # raises for an unknown key
        assert is_golden_key(zone.iana_key)
        assert IANA_TO_WINDOWS[zone.iana_key] == zone.windows_id


def test_iana_to_windows_only_names_known_windows_ids() -> None:
    ids = {zone.windows_id for zone in WINDOWS_TZ}
    assert set(IANA_TO_WINDOWS.values()) <= ids
    assert set(IANA_TO_WINDOWS) >= {zone.iana_key for zone in WINDOWS_TZ}


@pytest.mark.parametrize(
    ("iana_key", "windows_id"),
    [
        # Members of a multi-zone CLDR entry (not the Id's golden key) and tzdata aliases.
        ("Europe/Amsterdam", "W. Europe Standard Time"),
        ("Europe/Vienna", "W. Europe Standard Time"),
        ("Asia/Calcutta", "India Standard Time"),
        ("Asia/Kolkata", "India Standard Time"),
        ("US/Pacific", "Pacific Standard Time"),
        ("America/Montreal", "Eastern Standard Time"),
        ("Asia/Kathmandu", "Nepal Standard Time"),
        ("Asia/Katmandu", "Nepal Standard Time"),
        ("America/St_Johns", "Newfoundland Standard Time"),
        ("Asia/Singapore", "Singapore Standard Time"),
        ("Etc/GMT-12", "UTC+12"),
    ],
)
def test_every_listed_iana_key_maps_to_its_windows_id(iana_key: str, windows_id: str) -> None:
    mapped = windows_for_iana(iana_key)
    assert mapped is not None and mapped[0] == windows_id


def test_non_golden_keys_are_not_golden() -> None:
    assert not is_golden_key("Europe/Amsterdam") and is_golden_key("Europe/Berlin")
    assert not is_golden_key("Not/A/Zone")


def test_the_generator_parses_a_cldr_windows_zones_file() -> None:
    """scripts/gen_windows_zones.py reads CLDR's windowsZones.xml: the territory-001 entry is
    the golden key, and every member of a multi-zone ``type`` list maps to the Windows Id."""
    import sys
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        from gen_windows_zones import parse_cldr_xml
    finally:
        sys.path.remove(str(scripts))
    xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
    <supplementalData><windowsZones>
      <mapTimezones otherVersion="7e11800" typeVersion="2021a">
        <mapZone other="Pacific Standard Time" territory="001" type="America/Los_Angeles"/>
        <mapZone other="Pacific Standard Time" territory="CA" type="America/Vancouver"/>
        <mapZone other="Pacific Standard Time" territory="US"
                 type="America/Los_Angeles America/Metlakatla"/>
        <mapZone other="UTC" territory="001" type="Etc/UTC"/>
        <mapZone other="UTC" territory="ZZ" type="Etc/UTC Etc/GMT"/>
      </mapTimezones></windowsZones></supplementalData>"""
    golden, iana_to_windows, note = parse_cldr_xml(xml)
    assert golden == {"Pacific Standard Time": "America/Los_Angeles", "UTC": "Etc/UTC"}
    assert iana_to_windows == {
        "America/Los_Angeles": "Pacific Standard Time",
        "America/Vancouver": "Pacific Standard Time",
        "America/Metlakatla": "Pacific Standard Time",
        "Etc/UTC": "UTC",
        "Etc/GMT": "UTC",
    }
    assert "typeVersion 2021a" in note
