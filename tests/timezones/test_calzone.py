"""The shared calendar-zone layer: blob codec extras, name resolution, identity."""

from __future__ import annotations

import base64

import pytest

from pyexchangeserver.content.calzone import (
    CalendarZone,
    iana_for_zone,
    identify,
    local_date_of_utc,
    local_to_utc_compact,
    name_only_zone,
    utc_to_local_compact,
    zone_for_iana,
    zone_for_name,
    zone_for_rules,
    zone_from_blob,
)
from pyexchangeserver.content.tzblob import (
    blob_standard_name,
    encode_rules,
    encode_timezone,
    utc_blob,
    with_name,
)
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule, decode_timezone_blob
from pyexchangeserver.eas.dataclasses.timezone import encode_timezone as eas_encode_timezone

YEAR = 2026


def test_eas_module_still_exports_the_encoder() -> None:
    """The encoder moved to the content layer; the EAS import path is unchanged."""
    assert eas_encode_timezone is encode_timezone


def test_encode_rules_round_trips_decode() -> None:
    rules = decode_timezone_blob(encode_timezone("America/New_York", year=YEAR))
    assert decode_timezone_blob(encode_rules(rules)) == rules
    odd = TimeZoneRules(
        bias=-570,
        standard_bias=30,
        daylight_bias=-90,
        standard_date=TransitionRule(month=4, day_of_week=0, week=1, hour=3, minute=0),
        daylight_date=TransitionRule(month=10, day_of_week=0, week=1, hour=2, minute=30),
    )
    assert decode_timezone_blob(encode_rules(odd)) == odd  # StandardBias is preserved too


def test_unnamed_blobs_stay_byte_identical_to_the_legacy_encoding() -> None:
    legacy_utc = base64.b64encode(b"\x00" * 172).decode("ascii")
    assert utc_blob() == legacy_utc
    assert blob_standard_name(utc_blob()) == ""
    assert blob_standard_name(encode_timezone("Europe/London", year=YEAR)) == ""


def test_with_name_changes_only_the_name_field() -> None:
    plain = encode_timezone("Europe/London", year=YEAR)
    named = with_name(plain, "GMT Standard Time")
    assert blob_standard_name(named) == "GMT Standard Time"
    assert decode_timezone_blob(named) == decode_timezone_blob(plain)
    assert with_name(named, "") == plain
    long_name = with_name(plain, "x" * 100)
    assert len(blob_standard_name(long_name)) == 31  # 32 WCHARs including the NUL


def test_blob_standard_name_tolerates_garbage() -> None:
    assert blob_standard_name("not base64!!") == ""
    assert blob_standard_name(base64.b64encode(b"short").decode()) == ""


@pytest.mark.parametrize(
    "name",
    [
        "GMT Standard Time",
        "(UTC+00:00) Dublin, Edinburgh, Lisbon, London",
        "Europe/London",
    ],
)
def test_zone_for_name_resolves_windows_ids_display_names_and_iana_keys(name: str) -> None:
    zone = zone_for_name(name, YEAR)
    assert zone is not None
    assert zone.rules.has_dst and zone.rules.bias == 0 and zone.rules.daylight_bias == -60
    assert identify(zone, YEAR).id == "GMT Standard Time"


@pytest.mark.parametrize(
    "name", ["", "   ", "Nowhere Standard Time", "../../etc/passwd", "a" * 300]
)
def test_zone_for_name_returns_none_for_unknown_or_hostile_names(name: str) -> None:
    assert zone_for_name(name, YEAR) is None


def test_zone_for_iana_unknown_key_is_none() -> None:
    assert zone_for_iana("Mars/Olympus_Mons", YEAR) is None


def test_zone_from_blob_rejects_garbage_and_reads_names() -> None:
    assert zone_from_blob("%%%") is None
    assert zone_from_blob(base64.b64encode(b"x" * 10).decode()) is None
    zone = zone_for_name("Pacific Standard Time", YEAR)
    assert zone is not None
    again = zone_from_blob(zone.blob)
    assert again is not None and again == zone
    assert again.name == "Pacific Standard Time" and again.rules_known


def test_identify_an_anonymous_blob_by_its_rules() -> None:
    """An EAS client's blob carries no name: the curated table recognises its rules."""
    zone = zone_from_blob(encode_timezone("America/Los_Angeles", year=YEAR))
    assert zone is not None
    ident = identify(zone, YEAR)
    assert (ident.id, ident.rules_known) == ("Pacific Standard Time", True)
    assert ident.display_name == "(UTC-08:00) Pacific Time (US & Canada)"


#: Rules no real zone has (UTC+02:03, no DST): unlisted in any table.
INVENTED = TimeZoneRules(
    bias=-123,
    standard_bias=0,
    daylight_bias=0,
    standard_date=TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0),
    daylight_date=TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0),
)


def test_identify_an_unlisted_zone_synthesizes_an_id_from_its_rules() -> None:
    zone = zone_for_rules(INVENTED)
    assert zone is not None
    ident = identify(zone, YEAR)
    assert ident.id == "UTC+0203" and ident.rules_known
    assert ident.display_name == "(UTC+02:03) UTC+0203"


def test_identify_keeps_a_client_supplied_custom_id() -> None:
    zone = zone_for_rules(INVENTED, "Customized Time Zone")
    assert zone is not None
    assert identify(zone, YEAR).id == "Customized Time Zone"


def test_a_name_that_contradicts_the_rules_is_not_trusted() -> None:
    rules = decode_timezone_blob(encode_timezone("Asia/Tokyo", year=YEAR))
    mislabelled = zone_for_rules(rules, "GMT Standard Time")  # London's name, Tokyo's rules
    assert identify(mislabelled, YEAR).id == "Tokyo Standard Time"


def test_name_only_zone_is_flagged_and_survives_the_blob() -> None:
    zone = name_only_zone("Mars Standard Time")
    assert not zone.rules_known and zone.rules.is_utc
    again = zone_from_blob(zone.blob)
    assert again is not None and not again.rules_known and again.name == "Mars Standard Time"
    ident = identify(again, YEAR)
    assert ident.id == "Mars Standard Time" and not ident.rules_known


def test_a_recognised_utc_name_is_plain_utc_not_name_only() -> None:
    for name in ("UTC", "Atlantic/Reykjavik"):
        zone = zone_from_blob(with_name(utc_blob(), name))
        assert zone is not None and zone.rules_known


def test_plain_utc_flag() -> None:
    zone = zone_from_blob(utc_blob())
    assert zone is not None and zone.is_plain_utc
    named = zone_for_name("UTC", YEAR)
    assert named is not None and not named.is_plain_utc  # explicit UTC keeps its Id


def test_iana_for_zone() -> None:
    gmt = zone_for_name("GMT Standard Time", YEAR)
    assert gmt is not None and iana_for_zone(gmt) == "Europe/London"
    amsterdam = zone_for_iana("Europe/Amsterdam", YEAR)
    assert amsterdam is not None and iana_for_zone(amsterdam) == "Europe/Amsterdam"
    anonymous = zone_from_blob(encode_timezone("Europe/London", year=YEAR))
    assert anonymous is not None and iana_for_zone(anonymous) is None
    assert iana_for_zone(name_only_zone("Mars Standard Time")) is None


def test_wall_clock_conversions_follow_the_zone_across_dst() -> None:
    zone = zone_for_name("GMT Standard Time", YEAR)
    assert isinstance(zone, CalendarZone)
    assert utc_to_local_compact("20260713T090000Z", zone) == "20260713T100000"  # BST
    assert local_to_utc_compact("20261026T100000", zone) == "20261026T100000Z"  # GMT
    # 23:30 on the 5th in New York is already the 6th in UTC; the zone-local date is the 5th.
    new_york = zone_for_name("Eastern Standard Time", YEAR)
    assert new_york is not None
    assert local_date_of_utc("20260106T043000Z", new_york) == "2026-01-05"
    assert local_date_of_utc("garbage", new_york) is None


def test_blob_standard_name_drops_control_characters() -> None:
    """A device-written name is echoed into EWS XML; control characters must not survive."""
    hostile = with_name(utc_blob(), "Odd\x01Zone\x1f<&>")
    assert blob_standard_name(hostile) == "OddZone<&>"  # escaping is the emitter's job
