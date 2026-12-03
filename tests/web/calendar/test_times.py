"""``apps/calendar/times.py``: clock changes, floating days and the viewer's day."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.web.apps.calendar.times import (
    compact_utc,
    day_of_floating,
    floating_text,
    local_day_bounds,
    local_wall,
    resolve_local,
    zone_iana,
)

from .support import AUCKLAND, LONDON


def _london():
    zone = zone_for_iana("Europe/London", 2026)
    assert zone is not None
    return zone


def test_an_ordinary_time_is_read_in_the_zone_it_names() -> None:
    summer = resolve_local(datetime(2026, 7, 1, 9, 0), _london())
    winter = resolve_local(datetime(2026, 12, 1, 9, 0), _london())
    assert compact_utc(summer.instant) == "20260701T080000Z"  # BST is UTC+1
    assert compact_utc(winter.instant) == "20261201T090000Z"
    assert not (summer.gap or summer.overlap or winter.gap or winter.overlap)


def test_a_time_the_clocks_skip_lands_an_hour_later_and_says_so() -> None:
    # 29 March 2026, 01:00 GMT -> 02:00 BST: 01:30 never happens.
    skipped = resolve_local(datetime(2026, 3, 29, 1, 30), _london())
    assert skipped.gap and not skipped.overlap
    assert skipped.shown == datetime(2026, 3, 29, 2, 30)
    assert compact_utc(skipped.instant) == "20260329T013000Z"


def test_a_time_that_happens_twice_is_the_first_one_and_says_so() -> None:
    # 25 October 2026, 02:00 BST -> 01:00 GMT: 01:30 happens twice; the first is BST (00:30Z).
    twice = resolve_local(datetime(2026, 10, 25, 1, 30), _london())
    assert twice.overlap and not twice.gap
    assert compact_utc(twice.instant) == "20261025T003000Z"
    assert not resolve_local(datetime(2026, 10, 25, 3, 30), _london()).overlap


def test_utc_and_no_zone_have_no_clock_changes() -> None:
    plain = resolve_local(datetime(2026, 3, 29, 1, 30), None)
    assert plain.instant == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert not plain.gap and not plain.overlap


def test_wall_clock_in_the_events_own_zone() -> None:
    assert local_wall(datetime(2026, 7, 1, 8, 0, tzinfo=UTC), _london()) == datetime(2026, 7, 1, 9)
    assert local_wall(datetime(2026, 12, 1, 9, 0, tzinfo=UTC), _london()) == datetime(
        2026, 12, 1, 9
    )
    assert local_wall(datetime(2026, 7, 1, 8, 0, tzinfo=UTC), None) == datetime(2026, 7, 1, 8)


def test_the_viewers_day_follows_the_clock_change() -> None:
    first, after = local_day_bounds(date(2026, 10, 25), LONDON)
    assert after - first == timedelta(hours=25)  # the day the clocks go back
    first, after = local_day_bounds(date(2026, 3, 29), LONDON)
    assert after - first == timedelta(hours=23)
    first, after = local_day_bounds(date(2026, 10, 20), AUCKLAND)
    assert first == datetime(2026, 10, 19, 11, 0, tzinfo=UTC)  # NZDT is UTC+13


def test_a_floating_day_has_no_zone() -> None:
    assert floating_text(date(2026, 10, 22)) == "20261022T000000Z"
    assert day_of_floating("20261022T000000Z") == date(2026, 10, 22)
    assert day_of_floating("nonsense") is None


def test_an_events_zone_has_a_name() -> None:
    assert zone_iana(_london(), 2026) == "Europe/London"
    assert zone_iana(None, 2026) is None
    utc = zone_for_iana("UTC", 2026)
    assert zone_iana(utc, 2026) == "UTC"
