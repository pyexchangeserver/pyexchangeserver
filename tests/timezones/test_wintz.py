"""Windows TZ rules: blob decode, DST math, local conversion, VTIMEZONE export."""

from __future__ import annotations

import pytest

from pyexchangeserver.content.wintz import (
    build_vtimezone,
    decode_timezone_blob,
    local_compact,
    tzid_for,
)
from pyexchangeserver.eas.dataclasses.timezone import encode_timezone, utc_blob

NY = decode_timezone_blob(encode_timezone("America/New_York", year=2026))
SYDNEY = decode_timezone_blob(encode_timezone("Australia/Sydney", year=2026))
TOKYO = decode_timezone_blob(encode_timezone("Asia/Tokyo", year=2026))


def test_decode_new_york_rules() -> None:
    assert NY.bias == 300 and NY.daylight_bias == -60
    assert NY.has_dst and not NY.is_utc
    # Windows convention: transition wall times are pre-transition (both 02:00).
    assert (NY.daylight_date.month, NY.daylight_date.week, NY.daylight_date.hour) == (3, 2, 2)
    assert (NY.standard_date.month, NY.standard_date.week, NY.standard_date.hour) == (11, 1, 2)
    assert NY.daylight_date.day_of_week == 0  # Sunday


def test_decode_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        decode_timezone_blob("not-base64!!")
    with pytest.raises(ValueError):
        decode_timezone_blob("AAAA")  # valid base64, wrong length


def test_utc_blob_is_utc() -> None:
    rules = decode_timezone_blob(utc_blob())
    assert rules.is_utc and not rules.has_dst


def test_local_conversion_summer_and_winter() -> None:
    assert local_compact("20260715T180000Z", NY) == "20260715T140000"  # EDT -4
    assert local_compact("20260115T180000Z", NY) == "20260115T130000"  # EST -5


def test_local_conversion_at_dst_boundaries() -> None:
    # 2026 DST starts Mar 8 07:00Z (02:00 EST -> 03:00 EDT).
    assert local_compact("20260308T065959Z", NY) == "20260308T015959"  # last EST second
    assert local_compact("20260308T070000Z", NY) == "20260308T030000"  # first EDT second
    # 2026 DST ends Nov 1 06:00Z (02:00 EDT -> 01:00 EST).
    assert local_compact("20261101T055959Z", NY) == "20261101T015959"  # last EDT second
    assert local_compact("20261101T060000Z", NY) == "20261101T010000"  # first EST second


def test_southern_hemisphere_dst_spans_new_year() -> None:
    assert SYDNEY.bias == -600  # AEST = UTC+10
    assert local_compact("20260115T020000Z", SYDNEY) == "20260115T130000"  # Jan: AEDT +11
    assert local_compact("20260715T020000Z", SYDNEY) == "20260715T120000"  # Jul: AEST +10


def test_fixed_offset_zone() -> None:
    assert not TOKYO.has_dst
    assert local_compact("20260715T020000Z", TOKYO) == "20260715T110000"  # JST +9


def test_tzid_naming() -> None:
    assert tzid_for(NY) == "UTC-0500-DST"
    assert tzid_for(TOKYO) == "UTC+0900"


def test_vtimezone_new_york() -> None:
    lines = build_vtimezone(NY, "UTC-0500-DST")
    text = "\n".join(lines)
    assert lines[0] == "BEGIN:VTIMEZONE" and lines[-1] == "END:VTIMEZONE"
    assert "TZID:UTC-0500-DST" in text
    # DAYLIGHT: 2nd Sunday of March 02:00, -0500 -> -0400.
    daylight = text[text.index("BEGIN:DAYLIGHT") : text.index("END:DAYLIGHT")]
    assert "TZOFFSETFROM:-0500" in daylight and "TZOFFSETTO:-0400" in daylight
    assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU" in daylight
    # STANDARD: 1st Sunday of November 02:00, -0400 -> -0500.
    standard = text[text.index("BEGIN:STANDARD") : text.index("END:STANDARD")]
    assert "TZOFFSETFROM:-0400" in standard and "TZOFFSETTO:-0500" in standard
    assert "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU" in standard


def test_vtimezone_last_week_maps_to_minus_one() -> None:
    # Europe/London: DST starts last Sunday of March at 01:00 UTC (week 5 -> -1).
    london = decode_timezone_blob(encode_timezone("Europe/London", year=2026))
    text = "\n".join(build_vtimezone(london, tzid_for(london)))
    assert "BYMONTH=3;BYDAY=-1SU" in text


def test_vtimezone_fixed_offset_single_standard() -> None:
    lines = build_vtimezone(TOKYO, "UTC+0900")
    text = "\n".join(lines)
    assert "BEGIN:DAYLIGHT" not in text
    assert "TZOFFSETFROM:+0900" in text and "TZOFFSETTO:+0900" in text


def _corrupt_blob(*, dl_month: int = 3, dl_dow: int = 0, dl_week: int = 2, dl_hour: int = 2) -> str:
    """A structurally valid 172-byte blob with settable DaylightDate fields."""
    import base64
    import struct

    raw = bytearray(172)
    struct.pack_into("<l", raw, 0, 300)
    # StandardDate: Nov, Sun, week 1, 02:00.
    struct.pack_into("<8H", raw, 68, 0, 11, 0, 1, 2, 0, 0, 0)
    struct.pack_into("<8H", raw, 152, 0, dl_month, dl_dow, dl_week, dl_hour, 0, 0, 0)
    struct.pack_into("<l", raw, 168, -60)
    return base64.b64encode(bytes(raw)).decode("ascii")


def test_decode_rejects_out_of_range_systemtime_fields() -> None:
    # month=13 / dow=7 / week=0 / hour=25 are 172-byte-valid but must be rejected
    # at decode so the enqueue guard's ValueError fallback covers them.
    assert decode_timezone_blob(_corrupt_blob()) is not None  # control: valid
    for kwargs in ({"dl_month": 13}, {"dl_dow": 7}, {"dl_week": 0}, {"dl_hour": 25}):
        with pytest.raises(ValueError):
            decode_timezone_blob(_corrupt_blob(**kwargs))


def test_half_hour_offset_zone_transitions_are_minute_exact() -> None:
    # Adelaide (UTC+9:30): transitions fall on :30 UTC; the hourly scan used to
    # encode wall times 30 minutes late.
    adelaide = decode_timezone_blob(encode_timezone("Australia/Adelaide", year=2026))
    assert (adelaide.daylight_date.hour, adelaide.daylight_date.minute) == (2, 0)
    assert (adelaide.standard_date.hour, adelaide.standard_date.minute) == (3, 0)
    assert local_compact("20260115T020000Z", adelaide) == "20260115T123000"  # ACDT +10:30


def test_local_compact_tolerates_fractional_seconds() -> None:
    assert local_compact("20260715T180000.000Z", NY) == "20260715T140000"


def test_utc_from_local_roundtrips_across_dst() -> None:
    from pyexchangeserver.content.wintz import utc_from_local

    assert utc_from_local("20260713T100000", NY) == "20260713T140000Z"  # EDT
    assert utc_from_local("20260113T100000", NY) == "20260113T150000Z"  # EST
    # Sydney January is AEDT (+11), July AEST (+10).
    assert utc_from_local("20260115T130000", SYDNEY) == "20260115T020000Z"
    assert utc_from_local("20260715T120000", SYDNEY) == "20260715T020000Z"
