"""DST audit: the hour that does not exist on a spring-forward night.

US 2026-03-08 02:00-03:00 and EU 2026-03-29 01:00-02:00 (London) / 02:00-03:00 (Berlin) are skipped
by the clocks. A wall time inside one of them -- an event created at 01:30 on the EU change night,
a weekly 01:30 series reaching 29 March, a Mac's zone-less ``01:30:00`` under a TimeZoneContext --
names no instant. RFC 5545 section 3.3.5, iOS, Outlook and ``zoneinfo`` agree on the reading: use
the UTC offset in effect BEFORE the gap, so 01:30 London is 01:30Z and shows as 02:30 BST. The
server used to read it with the offset AFTER the gap (00:30Z, shown as 00:30 GMT), an hour early.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.calzone import zone_for_name
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import decode_timezone_blob, local_compact, utc_from_local
from pyexchangeserver.ews.timezones import localize_naive

_LOCAL = "%Y%m%dT%H%M%S"
_UTC = "%Y%m%dT%H%M%SZ"

#: (zone, the UTC instant of the spring-forward change)
SPRING_CHANGES = (
    ("America/New_York", datetime(2026, 3, 8, 7, 0, tzinfo=UTC)),
    ("Europe/London", datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
    ("Europe/Berlin", datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
)


def _rules(key: str):
    return decode_timezone_blob(encode_timezone(key, year=2026))


def _oracle(key: str, local: datetime) -> str:
    """zoneinfo's ``fold=0``: the offset before the gap for a time that does not exist."""
    return local.replace(tzinfo=ZoneInfo(key)).astimezone(UTC).strftime(_UTC)


@pytest.mark.parametrize(
    ("key", "local", "utc"),
    [
        ("Europe/London", "20260329T010000", "20260329T010000Z"),
        ("Europe/London", "20260329T013000", "20260329T013000Z"),
        ("Europe/London", "20260329T015959", "20260329T015959Z"),
        ("Europe/Berlin", "20260329T023000", "20260329T013000Z"),
        ("America/New_York", "20260308T020000", "20260308T070000Z"),
        ("America/New_York", "20260308T023000", "20260308T073000Z"),
    ],
)
def test_a_time_that_does_not_exist_takes_the_offset_before_the_gap(
    key: str, local: str, utc: str
) -> None:
    rules = _rules(key)
    assert utc_from_local(local, rules) == utc
    assert _oracle(key, datetime.strptime(local, _LOCAL)) == utc  # the oracle agrees


def test_every_minute_of_a_spring_change_day_converts_like_zoneinfo() -> None:
    mismatches: list[tuple[str, str, str, str]] = []
    for key, change in SPRING_CHANGES:
        rules = _rules(key)
        day = change.astimezone(ZoneInfo(key)).replace(hour=0, minute=0, second=0, tzinfo=None)
        for step in range(24 * 60):
            local = day + timedelta(minutes=step)
            got = utc_from_local(local.strftime(_LOCAL), rules)
            want = _oracle(key, local)
            if got != want:
                mismatches.append((key, local.isoformat(), got, want))
    assert mismatches == []


def test_a_time_in_the_missing_hour_comes_back_an_hour_later_never_earlier() -> None:
    """The round trip normalises FORWARD (what iOS, Outlook and zoneinfo do): 01:30 on 29 March
    reads back as 02:30, 02:30 on 8 March as 03:30."""
    london, new_york = _rules("Europe/London"), _rules("America/New_York")
    assert local_compact(utc_from_local("20260329T013000", london), london) == "20260329T023000"
    assert local_compact(utc_from_local("20260308T023000", new_york), new_york) == "20260308T033000"


def test_a_southern_hemisphere_spring_forward_gap_reads_the_same_way() -> None:
    """Sydney's clocks go forward at 02:00 AEST on the first Sunday of October (2026-10-04):
    02:30 does not exist and is read with the AEST offset (16:30Z the day before)."""
    sydney = _rules("Australia/Sydney")
    assert utc_from_local("20261004T023000", sydney) == _oracle(
        "Australia/Sydney", datetime(2026, 10, 4, 2, 30)
    )
    assert utc_from_local("20261004T023000", sydney) == "20261003T163000Z"


@pytest.mark.parametrize(
    ("zone_name", "key", "local", "utc"),
    [
        # The MISSING hour: the offset before the gap (see test_dst_missing_hour).
        ("GMT Standard Time", "Europe/London", "2026-03-29T01:30:00", "2026-03-29T01:30:00Z"),
        (
            "Eastern Standard Time",
            "America/New_York",
            "2026-03-08T02:30:00",
            "2026-03-08T07:30:00Z",
        ),
    ],
)
def test_a_zone_less_time_in_the_missing_hour_is_read_before_the_gap(
    zone_name: str, key: str, local: str, utc: str
) -> None:
    zone = zone_for_name(zone_name, 2026)
    assert zone is not None
    assert localize_naive(local, zone) == utc
    aware = datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(key))
    assert aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") == utc  # zoneinfo agrees
