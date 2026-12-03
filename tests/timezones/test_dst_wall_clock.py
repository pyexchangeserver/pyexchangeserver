"""DST audit: the wall-clock <-> instant core, around the 2026 clock changes.

The EAS TimeZone blob (a Win32 TIME_ZONE_INFORMATION) is the one place the server keeps a calendar
item's zone; ``content/wintz`` turns it into instants and back for everything else (recurrence
expansion, free/busy, the EWS and iMIP faces). These tests pin that core against an INDEPENDENT
oracle -- ``zoneinfo`` -- on the dates a device test straddles:

* 2026-03-08 (US forward), 2026-03-29 (EU forward) -- the missing hour;
* 2026-10-25 (EU back), 2026-11-01 (US back) -- the ambiguous hour, and the week between them
  when London and New York are 4 hours apart instead of 5.

Fixed dates only: nothing here reads the clock, and ``test_host_time_zone_does_not_matter`` proves
the host's own ``TZ`` is not an input.
"""

from __future__ import annotations

import base64
import struct
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import (
    decode_timezone_blob,
    local_compact,
    utc_from_local,
    utc_offset_minutes,
)

_COMPACT_LOCAL = "%Y%m%dT%H%M%S"
_COMPACT_UTC = "%Y%m%dT%H%M%SZ"
MINUTE = timedelta(minutes=1)
QUARTER = timedelta(minutes=15)
HALF = timedelta(minutes=30)
SEVEN_HOURS = timedelta(hours=7)

#: Zones the DST weeks matter for, with their IANA keys. The rules year does not matter (the
#: blob carries one recurring rule); 2026 is used throughout.
ZONES = ("Europe/London", "America/New_York", "Europe/Berlin", "Australia/Sydney")

#: Every 2026 clock change the audit names, as (zone, UTC instant of the change).
CHANGES = (
    ("America/New_York", datetime(2026, 3, 8, 7, 0, tzinfo=UTC)),  # 02:00 EST -> 03:00 EDT
    ("Europe/London", datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),  # 01:00 GMT -> 02:00 BST
    ("Europe/Berlin", datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),  # 02:00 CET -> 03:00 CEST
    ("Europe/London", datetime(2026, 10, 25, 1, 0, tzinfo=UTC)),  # 02:00 BST -> 01:00 GMT
    ("Europe/Berlin", datetime(2026, 10, 25, 1, 0, tzinfo=UTC)),  # 03:00 CEST -> 02:00 CET
    ("America/New_York", datetime(2026, 11, 1, 6, 0, tzinfo=UTC)),  # 02:00 EDT -> 01:00 EST
)


def _rules(key: str):
    return decode_timezone_blob(encode_timezone(key, year=2026))


def _oracle_offset(key: str, instant: datetime) -> int:
    """The zone's UTC offset in minutes at an aware instant, from zoneinfo."""
    offset = instant.astimezone(ZoneInfo(key)).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _oracle_utc(key: str, local: datetime, *, fold: int = 0) -> str:
    """Compact UTC of a local wall time. ``fold=0`` is RFC 5545 section 3.3.5: the FIRST
    occurrence of a repeated time, and -- for a time that does not exist -- the offset in effect
    before the gap."""
    aware = local.replace(tzinfo=ZoneInfo(key), fold=fold)
    return aware.astimezone(UTC).strftime(_COMPACT_UTC)


def _minutes(start: datetime, stop: datetime, step: timedelta) -> Iterator[datetime]:
    moment = start
    while moment < stop:
        yield moment
        moment += step


# --------------------------------------------------------------------------- #
# 1. The blob the server writes (Sync / ItemOperations out)
# --------------------------------------------------------------------------- #


def _raw(blob: str) -> dict[str, int]:
    """The 172-byte struct, field by field (independent of the server's decoder)."""
    raw = base64.b64decode(blob, validate=True)
    assert len(raw) == 172
    names = ("year", "month", "dow", "day", "hour", "minute", "second", "millis")
    std = dict(zip(names, struct.unpack_from("<8H", raw, 68), strict=True))
    dl = dict(zip(names, struct.unpack_from("<8H", raw, 152), strict=True))
    return {
        "bias": struct.unpack_from("<l", raw, 0)[0],
        "std_bias": struct.unpack_from("<l", raw, 84)[0],
        "dl_bias": struct.unpack_from("<l", raw, 168)[0],
        **{f"std_{k}": v for k, v in std.items()},
        **{f"dl_{k}": v for k, v in dl.items()},
    }


@pytest.mark.parametrize(
    ("key", "bias", "standard", "daylight"),
    [
        # London: DST ends the LAST Sunday of October (02:00 BST), starts the LAST Sunday of
        # March (01:00 GMT). wDay 5 = "last"; wYear 0 = recurring (not the fixed date 25 Oct).
        # Rules are (month, wDayOfWeek, wDay = week, hour, minute).
        ("Europe/London", 0, (10, 0, 5, 2, 0), (3, 0, 5, 1, 0)),
        # New York: ends the FIRST Sunday of November, starts the SECOND Sunday of March, both
        # at 02:00 local (in the pre-transition clock).
        ("America/New_York", 300, (11, 0, 1, 2, 0), (3, 0, 2, 2, 0)),
        # Berlin (the CET group): last Sunday of October 03:00 CEST, last Sunday of March 02:00 CET.
        ("Europe/Berlin", -60, (10, 0, 5, 3, 0), (3, 0, 5, 2, 0)),
        # Sydney (southern hemisphere): standard time begins the FIRST Sunday of April 03:00 AEDT.
        ("Australia/Sydney", -600, (4, 0, 1, 3, 0), (10, 0, 1, 2, 0)),
    ],
)
def test_encoded_blob_carries_a_recurring_nth_weekday_rule(
    key: str,
    bias: int,
    standard: tuple[int, int, int, int, int],
    daylight: tuple[int, int, int, int, int],
) -> None:
    fields = _raw(encode_timezone(key, year=2026))
    assert fields["bias"] == bias and fields["std_bias"] == 0 and fields["dl_bias"] == -60
    # wYear = 0 on both: "recurs every year", never a one-off date.
    assert fields["std_year"] == 0 and fields["dl_year"] == 0
    names = ("month", "dow", "day", "hour", "minute")
    assert tuple(fields[f"std_{name}"] for name in names) == standard
    assert tuple(fields[f"dl_{name}"] for name in names) == daylight


def test_the_blob_does_not_depend_on_the_year_it_was_built_for() -> None:
    """A recurring rule: the 2026 blob of a zone and its 2027/2030 blobs are the same rules."""
    for key in ZONES:
        blobs = {encode_timezone(key, year=year) for year in (2026, 2027, 2030)}
        assert len(blobs) == 1, key


@pytest.mark.parametrize("key", ZONES)
def test_blob_offsets_match_zoneinfo_through_both_clock_changes(key: str) -> None:
    """Every quarter hour within 36 hours of each change, plus a coarse sweep of the whole span
    2026-03-01 .. 2027-04-01: the blob's rule gives zoneinfo's offset."""
    rules = _rules(key)
    spots: list[datetime] = []
    for _zone, change in CHANGES:
        around = _minutes(change - timedelta(hours=36), change + timedelta(hours=36), QUARTER)
        spots.extend(around)
    year = _minutes(datetime(2026, 3, 1, tzinfo=UTC), datetime(2027, 4, 1, tzinfo=UTC), SEVEN_HOURS)
    spots.extend(year)
    wrong = []
    for when in spots:
        want = _oracle_offset(key, when)
        got = utc_offset_minutes(rules, when.replace(tzinfo=None))
        if got != want:
            wrong.append((when.isoformat(), want, got))
    assert wrong == []


# --------------------------------------------------------------------------- #
# 2. The blob an iPhone sends (Add / Change in)
# --------------------------------------------------------------------------- #


def _hand_built_blob(bias: int, standard: tuple[int, ...], daylight: tuple[int, ...]) -> str:
    """A blob laid out by hand, field by field, as a device sends it: (month, dow, week, hour)
    transitions with wYear 0, and the daylight bias -60."""

    def systemtime(month: int, dow: int, week: int, hour: int) -> bytes:
        return struct.pack("<8H", 0, month, dow, week, hour, 0, 0, 0)

    raw = (
        struct.pack("<l", bias)
        + "GMT Standard Time".encode("utf-16-le").ljust(64, b"\0")
        + systemtime(*standard)
        + struct.pack("<l", 0)
        + "GMT Daylight Time".encode("utf-16-le").ljust(64, b"\0")
        + systemtime(*daylight)
        + struct.pack("<l", -60)
    )
    return base64.b64encode(raw).decode()


def test_a_device_made_london_blob_means_the_last_sunday_of_october() -> None:
    """The blob iOS sends for a London event: "last Sunday of October 02:00" (wDay 5), not a
    fixed date. 2026's change is Sunday 25 October; 2027's is Sunday 31 October."""
    rules = decode_timezone_blob(_hand_built_blob(0, (10, 0, 5, 2), (3, 0, 5, 1)))
    # 2026: BST until 01:00Z on the 25th, GMT from then on.
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 0, 59, 59)) == 60
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 1, 0, 0)) == 0
    # 2027: the LAST Sunday is the 31st, so the 25th is still summer time.
    assert utc_offset_minutes(rules, datetime(2027, 10, 25, 12, 0)) == 60
    assert utc_offset_minutes(rules, datetime(2027, 10, 31, 1, 0)) == 0
    # and the March end of it: Sunday 29 March 2026 / 28 March 2027, 01:00Z.
    assert utc_offset_minutes(rules, datetime(2026, 3, 29, 0, 59)) == 0
    assert utc_offset_minutes(rules, datetime(2026, 3, 29, 1, 0)) == 60
    assert utc_offset_minutes(rules, datetime(2027, 3, 28, 1, 0)) == 60


def test_a_device_made_us_eastern_blob_means_the_first_sunday_of_november() -> None:
    rules = decode_timezone_blob(
        _hand_built_blob(300, (11, 0, 1, 2), (3, 0, 2, 2)),
    )
    assert utc_offset_minutes(rules, datetime(2026, 10, 31, 12, 0)) == -240  # EDT
    assert utc_offset_minutes(rules, datetime(2026, 11, 1, 5, 59, 59)) == -240
    assert utc_offset_minutes(rules, datetime(2026, 11, 1, 6, 0, 0)) == -300  # EST from 06:00Z
    assert utc_offset_minutes(rules, datetime(2026, 3, 8, 6, 59, 59)) == -300
    assert utc_offset_minutes(rules, datetime(2026, 3, 8, 7, 0, 0)) == -240


# --------------------------------------------------------------------------- #
# 3. The week between the changes: London - New York is 4 hours, not 5
# --------------------------------------------------------------------------- #


def test_london_and_new_york_are_four_hours_apart_only_between_the_changes() -> None:
    london, new_york = _rules("Europe/London"), _rules("America/New_York")
    between_start = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)  # London goes back
    between_end = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # New York goes back
    window = _minutes(datetime(2026, 10, 20, tzinfo=UTC), datetime(2026, 11, 6, tzinfo=UTC), HALF)
    for when in window:
        naive = when.replace(tzinfo=None)
        gap = utc_offset_minutes(london, naive) - utc_offset_minutes(new_york, naive)
        assert gap == (240 if between_start <= when < between_end else 300), when
        # ... and the oracle agrees about every one of them.
        assert gap == _oracle_offset("Europe/London", when) - _oracle_offset(
            "America/New_York", when
        )


def test_a_new_york_afternoon_lands_at_the_hour_london_shows_that_week() -> None:
    """14:00 in New York on Wednesday 28 October is 18:00 in London (4 h), on 4 November 19:00
    (5 h again), and on 21 October 19:00 (5 h, before London changed)."""
    new_york, london = _rules("America/New_York"), _rules("Europe/London")
    for day, london_clock in (
        ("20261021", "190000"),
        ("20261028", "180000"),
        ("20261104", "190000"),
    ):
        afternoon = datetime.strptime(f"{day}T140000", _COMPACT_LOCAL)
        utc = utc_from_local(afternoon.strftime(_COMPACT_LOCAL), new_york)
        assert utc == _oracle_utc("America/New_York", afternoon)
        assert local_compact(utc, london) == f"{day}T{london_clock}"


# --------------------------------------------------------------------------- #
# 4. The ambiguous hour (the missing hour is in test_dst_missing_hour.py)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("key", "local", "utc"),
    [
        # The AMBIGUOUS hour happens twice; the first (summer-time) one wins.
        ("Europe/London", "20261025T013000", "20261025T003000Z"),
        ("Europe/London", "20261025T010000", "20261025T000000Z"),
        ("Europe/Berlin", "20261025T023000", "20261025T003000Z"),
        ("America/New_York", "20261101T013000", "20261101T053000Z"),
        # ... and the hour after it is plain standard time.
        ("Europe/London", "20261025T020000", "20261025T020000Z"),
        ("America/New_York", "20261101T020000", "20261101T070000Z"),
        # Either side of the spring gap is untouched.
        ("America/New_York", "20260308T015959", "20260308T065959Z"),
        ("America/New_York", "20260308T030000", "20260308T070000Z"),
        ("Europe/London", "20260329T005959", "20260329T005959Z"),
        ("Europe/London", "20260329T020000", "20260329T010000Z"),
    ],
)
def test_the_ambiguous_hour_has_one_answer_the_first(key: str, local: str, utc: str) -> None:
    rules = _rules(key)
    assert utc_from_local(local, rules) == utc
    assert _oracle_utc(key, datetime.strptime(local, _COMPACT_LOCAL)) == utc  # the oracle agrees


def test_the_ambiguous_hour_round_trips_to_itself() -> None:
    london, new_york = _rules("Europe/London"), _rules("America/New_York")
    assert local_compact(utc_from_local("20261025T013000", london), london) == "20261025T013000"
    assert local_compact(utc_from_local("20261101T013000", new_york), new_york) == "20261101T013000"


def test_both_occurrences_of_the_ambiguous_hour_read_back_as_that_hour() -> None:
    """00:30Z and 01:30Z on 25 October are both 01:30 on a London clock (BST, then GMT)."""
    london = _rules("Europe/London")
    assert local_compact("20261025T003000Z", london) == "20261025T013000"
    assert local_compact("20261025T013000Z", london) == "20261025T013000"
    new_york = _rules("America/New_York")
    assert local_compact("20261101T053000Z", new_york) == "20261101T013000"
    assert local_compact("20261101T063000Z", new_york) == "20261101T013000"


@pytest.mark.parametrize("key", ZONES)
def test_nothing_raises_inside_the_odd_hours(key: str) -> None:
    """A conversion of any minute of any change day, either direction, answers (never raises)."""
    rules = _rules(key)
    for _zone, change in CHANGES:
        for utc in _minutes(change - timedelta(hours=26), change + timedelta(hours=26), MINUTE):
            compact = utc.strftime(_COMPACT_UTC)
            local = local_compact(compact, rules)
            assert len(local) == 15
            assert len(utc_from_local(local, rules)) == 16


# --------------------------------------------------------------------------- #
# 5. A blob with an absolute (one-year) transition date -- wYear != 0
# --------------------------------------------------------------------------- #


def _absolute_london_blob() -> str:
    """London 2026 with the transitions as FIXED dates (wYear 2026, wDay = day of month) -- the
    other legal SYSTEMTIME reading ([MS-DTYP] 2.3.13), which a device may send."""

    def systemtime(month: int, day: int, hour: int) -> bytes:
        return struct.pack("<8H", 2026, month, 0, day, hour, 0, 0, 0)

    raw = (
        struct.pack("<l", 0)
        + b"\0" * 64
        + systemtime(10, 25, 2)
        + struct.pack("<l", 0)
        + b"\0" * 64
        + systemtime(3, 29, 1)
        + struct.pack("<l", -60)
    )
    return base64.b64encode(raw).decode()


def test_an_absolute_date_blob_is_refused_by_the_decoder_not_misread() -> None:
    """Today an absolute-date blob is rejected with ValueError (its wDay of 25 is no week
    number), never read as the wrong recurring rule. Every caller guards that ValueError and
    falls back to UTC; see the xfail below for the better answer."""
    with pytest.raises(ValueError):
        decode_timezone_blob(_absolute_london_blob())


@pytest.mark.xfail(
    strict=True,
    reason="BUG (reported, not fixed): SYSTEMTIME with wYear != 0 is an absolute date; the "
    "decoder reads wDay as a week number and refuses the blob, so the series falls back to UTC "
    "and drifts an hour after the clock change. EWS AbsoluteDate already maps to the weekday "
    "rule of that year (ews/timezones._rule_from_date); the blob decoder should do the same.",
)
def test_an_absolute_date_blob_should_decode_to_the_rule_of_that_year() -> None:
    rules = decode_timezone_blob(_absolute_london_blob())
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 0, 59)) == 60
    assert utc_offset_minutes(rules, datetime(2026, 10, 25, 1, 0)) == 0


# --------------------------------------------------------------------------- #
# 6. The host's own time zone is not an input
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="no time.tzset (Windows)")
@pytest.mark.parametrize(
    "host_tz", ["UTC", "Europe/London", "America/New_York", "Pacific/Auckland"]
)
def test_host_time_zone_does_not_matter(host_tz: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same answers whatever TZ the box or CI runs in (the audit found no ``datetime.now()``
    without a zone and no naive ``astimezone()`` on these paths)."""
    monkeypatch.setenv("TZ", host_tz)
    time.tzset()
    try:
        london, new_york = _rules("Europe/London"), _rules("America/New_York")
        assert local_compact("20261025T003000Z", london) == "20261025T013000"  # the first 01:30
        assert local_compact("20261025T013000Z", london) == "20261025T013000"  # the second
        assert utc_from_local("20261028T140000", new_york) == "20261028T180000Z"
        assert utc_from_local("20261104T140000", new_york) == "20261104T190000Z"
        assert encode_timezone("Europe/London", year=2026) == encode_timezone(
            "Europe/London", year=2030
        )
    finally:
        monkeypatch.undo()
        time.tzset()


# --------------------------------------------------------------------------- #
# 7. The zone database the rules are checked against ships with the server
# --------------------------------------------------------------------------- #


def test_tzdata_is_a_declared_dependency_so_windows_has_a_zone_database() -> None:
    """``zoneinfo`` reads the system's IANA database; Windows has none. The server (and this
    suite, on the windows-smoke runner) gets one from the ``tzdata`` package, so it must stay a
    runtime dependency, not a dev one."""
    import tomllib
    from pathlib import Path

    pyproject = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text("utf-8"))
    specs = pyproject["project"]["dependencies"]
    runtime = [spec.split(">")[0].split("=")[0].strip().lower() for spec in specs]
    assert "tzdata" in runtime
    assert ZoneInfo("Europe/London").utcoffset(datetime(2026, 7, 1)) == timedelta(hours=1)
