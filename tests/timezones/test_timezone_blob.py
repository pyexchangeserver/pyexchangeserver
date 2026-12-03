"""Tests for the EAS Windows TimeZone blob encoder."""

from __future__ import annotations

import base64
import struct

from pyexchangeserver.eas.dataclasses.timezone import encode_timezone, utc_blob


def _fields(blob: str) -> dict[str, int]:
    raw = base64.b64decode(blob)
    assert len(raw) == 172
    return {
        "bias": struct.unpack_from("<l", raw, 0)[0],
        "std_month": struct.unpack_from("<H", raw, 70)[0],
        "std_week": struct.unpack_from("<H", raw, 74)[0],
        "std_hour": struct.unpack_from("<H", raw, 76)[0],
        "dl_month": struct.unpack_from("<H", raw, 154)[0],
        "dl_hour": struct.unpack_from("<H", raw, 160)[0],
        "dl_bias": struct.unpack_from("<l", raw, 168)[0],
    }


def test_utc_blob_has_zero_bias_and_no_dst() -> None:
    f = _fields(utc_blob())
    assert f["bias"] == 0
    assert f["std_month"] == 0 and f["dl_month"] == 0


def test_new_york_has_dst_transitions() -> None:
    f = _fields(encode_timezone("America/New_York", year=2026))
    assert f["bias"] == 300  # EST = UTC-5 -> Bias = +300 minutes
    assert f["dl_month"] == 3  # DST starts in March
    assert f["std_month"] == 11  # DST ends in November
    assert f["dl_bias"] == -60  # one hour forward
    # Windows convention: pre-transition wall times — both 02:00 for the US.
    assert f["dl_hour"] == 2
    assert f["std_hour"] == 2


def test_fixed_offset_zone_has_no_dst() -> None:
    f = _fields(encode_timezone("Asia/Tokyo", year=2026))
    assert f["bias"] == -540  # JST = UTC+9 -> Bias = -540 minutes
    assert f["std_month"] == 0 and f["dl_month"] == 0
