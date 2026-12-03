"""Bounded recurrence expansion: the five EAS patterns as concrete UTC occurrences.

``content.recurrence.expand`` turns a stored pattern into the instants a device would show:
in the series' zone (DST-correct), honouring moved/deleted occurrences, clipped to a window, and
capped so a hostile pattern or window cannot cost more than a bounded amount of work.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import (
    DAILY,
    MAX_EXPANDED_OCCURRENCES,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    bounding_occurrences,
    expand,
    is_occurrence_start,
    nth_occurrence_start,
)


def _blob(key: str) -> str:
    zone = zone_for_iana(key, 2026)
    assert zone is not None
    return zone.blob


LONDON = _blob("Europe/London")
NEW_YORK = _blob("America/New_York")

# Sunday .. Saturday bits of the DayOfWeek mask ([MS-ASCAL] 2.2.2.15).
SU, MO, TU, WE, TH, FR, SA = 1, 2, 4, 8, 16, 32, 64


def utc(year: int, month: int, day: int, hour: int = 9, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def days(
    rec: Recurrence,
    first: datetime,
    window: tuple[datetime, datetime],
    *,
    tz: str | None = None,
    exceptions: Mapping[str, object] | None = None,
    all_day: bool = False,
) -> list[str]:
    """The dates (YYYY-MM-DD, UTC) of the occurrences' starts in the window."""
    found = expand(
        first,
        first + timedelta(hours=1),
        rec,
        exceptions,
        *window,
        tz,
        all_day=all_day,
    )
    return [o.start.strftime("%Y-%m-%d") for o in found]


YEAR_2026 = (utc(2026, 1, 1, 0), utc(2027, 1, 1, 0))


# --- the five patterns ------------------------------------------------------------------------ #


def test_daily_every_third_day_with_a_count() -> None:
    rec = Recurrence(type=DAILY, interval=3, occurrences=4)
    assert days(rec, utc(2026, 1, 1), YEAR_2026) == [
        "2026-01-01",
        "2026-01-04",
        "2026-01-07",
        "2026-01-10",
    ]


def test_daily_with_a_weekday_filter_is_the_icalendar_daily_byday() -> None:
    rec = Recurrence(type=DAILY, day_of_week=MO | TU | WE | TH | FR)
    assert days(rec, utc(2026, 7, 3), (utc(2026, 7, 1, 0), utc(2026, 7, 14, 0))) == [
        "2026-07-03",
        "2026-07-06",
        "2026-07-07",
        "2026-07-08",
        "2026-07-09",
        "2026-07-10",
        "2026-07-13",
    ]


def test_weekly_several_weekdays_every_second_week_from_a_monday_week_start() -> None:
    rec = Recurrence(type=WEEKLY, interval=2, day_of_week=MO | WE | FR, first_day_of_week=1)
    # The series starts on Wednesday 7 Jan: that week has Wed+Fri (Monday is before the start);
    # the next occurring week is two weeks on, Mon 19 .. Fri 23 Jan, then Feb 2 ...
    assert days(rec, utc(2026, 1, 7), (utc(2026, 1, 1, 0), utc(2026, 2, 8, 0))) == [
        "2026-01-07",
        "2026-01-09",
        "2026-01-19",
        "2026-01-21",
        "2026-01-23",
        "2026-02-02",
        "2026-02-04",
        "2026-02-06",
    ]


def test_weekly_without_a_day_mask_repeats_on_the_start_weekday() -> None:
    rec = Recurrence(type=WEEKLY)
    assert days(rec, utc(2026, 7, 8), (utc(2026, 7, 1, 0), utc(2026, 7, 31, 0))) == [
        "2026-07-08",
        "2026-07-15",
        "2026-07-22",
        "2026-07-29",
    ]


def test_monthly_by_date_clamps_to_the_last_day_of_a_short_month() -> None:
    rec = Recurrence(type=MONTHLY, day_of_month=31)
    assert days(rec, utc(2026, 1, 31), (utc(2026, 1, 1, 0), utc(2026, 7, 1, 0))) == [
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
        "2026-05-31",
        "2026-06-30",
    ]


def test_monthly_by_weekday_second_tuesday_and_last_weekday() -> None:
    second_tuesday = Recurrence(type=MONTHLY_NTH, week_of_month=2, day_of_week=TU)
    window = (utc(2026, 1, 1, 0), utc(2026, 5, 1, 0))
    assert days(second_tuesday, utc(2026, 1, 13), window) == [
        "2026-01-13",
        "2026-02-10",
        "2026-03-10",
        "2026-04-14",
    ]
    last_weekday = Recurrence(type=MONTHLY_NTH, week_of_month=5, day_of_week=62)  # Mon-Fri
    assert days(last_weekday, utc(2026, 1, 30), window) == [
        "2026-01-30",
        "2026-02-27",
        "2026-03-31",
        "2026-04-30",
    ]


def test_monthly_last_day_of_month_pattern() -> None:
    rec = Recurrence(type=MONTHLY_NTH, week_of_month=5, day_of_week=127)
    assert days(rec, utc(2026, 1, 31), (utc(2026, 1, 1, 0), utc(2026, 5, 1, 0))) == [
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
    ]
    # The shape an iCalendar BYMONTHDAY=-1 arrives in (no WeekOfMonth).
    from_rrule = Recurrence(type=MONTHLY_NTH, day_of_week=127)
    assert days(from_rrule, utc(2026, 1, 31), (utc(2026, 1, 1, 0), utc(2026, 3, 1, 0))) == [
        "2026-01-31",
        "2026-02-28",
    ]


def test_yearly_by_date_keeps_leap_day_on_the_last_day_of_february() -> None:
    rec = Recurrence(type=YEARLY, month_of_year=2, day_of_month=29)
    assert days(rec, utc(2024, 2, 29), (utc(2024, 1, 1, 0), utc(2029, 1, 1, 0))) == [
        "2024-02-29",
        "2025-02-28",
        "2026-02-28",
        "2027-02-28",
        "2028-02-29",
    ]


def test_yearly_by_weekday_thanksgiving() -> None:
    rec = Recurrence(type=YEARLY_NTH, month_of_year=11, week_of_month=4, day_of_week=TH)
    assert days(rec, utc(2025, 11, 27), (utc(2025, 1, 1, 0), utc(2028, 1, 1, 0))) == [
        "2025-11-27",
        "2026-11-26",
        "2027-11-25",
    ]


# --- series end -------------------------------------------------------------------------------- #


def test_until_is_inclusive_and_a_bare_date_covers_that_whole_day() -> None:
    rec = Recurrence(type=DAILY, until="20260105T000000Z")
    assert days(rec, utc(2026, 1, 1), YEAR_2026) == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
        "2026-01-04",
        "2026-01-05",
    ]
    instant = Recurrence(type=DAILY, until="20260104T090000Z")
    assert days(instant, utc(2026, 1, 1), YEAR_2026)[-1] == "2026-01-04"
    earlier = Recurrence(type=DAILY, until="20260104T085959Z")
    assert days(earlier, utc(2026, 1, 1), YEAR_2026)[-1] == "2026-01-03"


def test_a_deleted_occurrence_still_uses_up_one_of_the_count() -> None:
    rec = Recurrence(type=DAILY, occurrences=3)
    gone = {"20260102T090000Z": {"Deleted": True}}
    assert days(rec, utc(2026, 1, 1), YEAR_2026, exceptions=gone) == ["2026-01-01", "2026-01-03"]


# --- zone, exceptions, window ------------------------------------------------------------------ #


def test_weekly_london_meeting_keeps_its_wall_clock_across_the_october_dst_change() -> None:
    first = utc(2026, 10, 12, 8)  # Monday 09:00 BST
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    found = expand(first, first + timedelta(hours=1), rec, None, first, utc(2026, 11, 10), LONDON)
    assert [o.start.strftime("%m-%d %H:%M") for o in found] == [
        "10-12 08:00",  # BST (UTC+1)
        "10-19 08:00",
        "10-26 09:00",  # the clocks went back on 25 Oct: 09:00 GMT
        "11-02 09:00",
        "11-09 09:00",
    ]
    # Without the zone the same series stays at a constant UTC time of day.
    utc_found = expand(first, first + timedelta(hours=1), rec, None, first, utc(2026, 11, 10))
    assert {o.start.hour for o in utc_found} == {8}


def test_new_york_evening_meeting_crosses_into_the_next_utc_day() -> None:
    first = utc(2026, 7, 7, 23, 30)  # 19:30 EDT
    rec = Recurrence(type=WEEKLY, day_of_week=TU)
    found = expand(
        first, first + timedelta(hours=1), rec, None, first, utc(2026, 12, 1, 0), NEW_YORK
    )
    assert found[0].start == utc(2026, 7, 7, 23, 30)
    after_change = next(o for o in found if o.start.month == 11 and o.start.day >= 3)
    assert after_change.start == utc(2026, 11, 4, 0, 30)  # 19:30 EST is 00:30Z the next day


def test_moved_and_deleted_occurrences_across_a_dst_change() -> None:
    first = utc(2026, 10, 12, 8)
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    exceptions = {
        "20261019T080000Z": {"Deleted": True},
        # 26 Oct (09:00Z, after the change) moved to Tuesday, an hour longer, busy "Tentative".
        "20261026T090000Z": {
            "StartTime": "20261027T090000Z",
            "EndTime": "20261027T110000Z",
            "BusyStatus": "1",
        },
    }
    found = expand(
        first, first + timedelta(hours=1), rec, exceptions, first, utc(2026, 11, 5), LONDON
    )
    assert [o.start.strftime("%m-%d %H:%M") for o in found] == [
        "10-12 08:00",
        "10-27 09:00",
        "11-02 09:00",
    ]
    moved = found[1]
    assert moved.original_start == utc(2026, 10, 26, 9)
    assert moved.instance_id == "20261026T090000Z"
    assert moved.end == utc(2026, 10, 27, 11)
    assert moved.exception is not None and moved.exception["BusyStatus"] == "1"
    assert found[0].exception is None


def test_an_occurrence_moved_into_the_window_counts_though_the_pattern_is_outside_it() -> None:
    first = utc(2026, 7, 6)
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    exceptions = {"20260713T090000Z": {"StartTime": "20260721T090000Z"}}
    window = (utc(2026, 7, 21, 0), utc(2026, 7, 23, 0))
    found = expand(first, first + timedelta(hours=1), rec, exceptions, *window)
    assert [o.start for o in found] == [utc(2026, 7, 21)]
    assert found[0].end == utc(2026, 7, 21, 10)  # the series' length when the edit gives no end


def test_dotted_instance_ids_key_the_same_exception() -> None:
    first = utc(2026, 7, 6)
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    gone = {"2026-07-13T09:00:00.000Z": {"Deleted": True}}
    assert days(rec, first, (utc(2026, 7, 6, 0), utc(2026, 7, 21, 0)), exceptions=gone) == [
        "2026-07-06",
        "2026-07-20",
    ]


def test_window_clipping_includes_an_occurrence_that_overlaps_the_window_edge() -> None:
    first = utc(2026, 7, 6, 23)  # 23:00-00:00
    rec = Recurrence(type=DAILY)
    found = expand(
        first, first + timedelta(hours=2), rec, None, utc(2026, 7, 8, 0), utc(2026, 7, 9, 0)
    )
    # The 7 Jul 23:00 occurrence runs to 01:00 on the 8th (in); the 8 Jul 23:00 one starts inside.
    assert [o.start for o in found] == [utc(2026, 7, 7, 23), utc(2026, 7, 8, 23)]
    assert (
        expand(first, first + timedelta(hours=2), rec, None, utc(2026, 7, 8, 1), utc(2026, 7, 8, 2))
        == []
    )


def test_all_day_series_ignores_the_zone() -> None:
    first = datetime(2026, 10, 12, 0, 0, tzinfo=UTC)
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    found = expand(
        first, first + timedelta(days=1), rec, None, first, utc(2026, 11, 10), LONDON, all_day=True
    )
    assert {o.start.hour for o in found} == {0}
    assert len(found) == 5


# --- the helpers the EWS side uses ------------------------------------------------------------- #


def test_nth_occurrence_and_membership() -> None:
    first = utc(2026, 10, 12, 8)
    rec = Recurrence(type=WEEKLY, day_of_week=MO, occurrences=4)
    assert nth_occurrence_start(first, rec, LONDON, 1) == first
    assert nth_occurrence_start(first, rec, LONDON, 3) == utc(2026, 10, 26, 9)
    assert nth_occurrence_start(first, rec, LONDON, 4) == utc(2026, 11, 2, 9)
    assert nth_occurrence_start(first, rec, LONDON, 5) is None
    assert nth_occurrence_start(first, rec, LONDON, 0) is None
    assert is_occurrence_start(first, rec, LONDON, utc(2026, 10, 26, 9))
    assert not is_occurrence_start(first, rec, LONDON, utc(2026, 10, 26, 8))
    assert not is_occurrence_start(first, rec, LONDON, utc(2026, 11, 9, 9))  # past the count


def test_first_and_last_skip_deleted_occurrences_and_open_series_have_no_last() -> None:
    first = utc(2026, 7, 6)
    counted = Recurrence(type=DAILY, occurrences=5)
    gone = frozenset({"20260706T090000Z", "20260710T090000Z"})
    assert bounding_occurrences(first, counted, None, gone=gone) == (
        utc(2026, 7, 7),
        utc(2026, 7, 9),
    )
    ending = Recurrence(type=WEEKLY, day_of_week=MO, until="20261231T000000Z")
    assert bounding_occurrences(first, ending, None) == (first, utc(2026, 12, 28))
    assert bounding_occurrences(first, Recurrence(type=DAILY), None) == (first, None)
    everything = frozenset(f"202607{d:02d}T090000Z" for d in range(6, 11))
    assert bounding_occurrences(first, counted, None, gone=everything) == (None, None)


# --- bounds ------------------------------------------------------------------------------------ #


def test_the_number_of_occurrences_returned_is_capped() -> None:
    rec = Recurrence(type=DAILY)
    first = utc(2020, 1, 1)
    found = expand(first, first + timedelta(hours=1), rec, None, first, utc(2030, 1, 1))
    assert len(found) == MAX_EXPANDED_OCCURRENCES
    assert found[0].start == first and found[-1].start == first + timedelta(
        days=MAX_EXPANDED_OCCURRENCES - 1
    )
    small = expand(
        first, first + timedelta(hours=1), rec, None, first, utc(2030, 1, 1), max_occurrences=7
    )
    assert len(small) == 7


def test_a_window_far_from_the_start_of_an_open_series_is_reached_without_walking_it() -> None:
    rec = Recurrence(type=DAILY)
    first = utc(1990, 1, 1)
    began = time.monotonic()
    found = expand(
        first, first + timedelta(hours=1), rec, None, utc(2026, 7, 1, 0), utc(2026, 7, 4, 0), LONDON
    )
    assert [o.start.strftime("%Y-%m-%d") for o in found] == [
        "2026-07-01",
        "2026-07-02",
        "2026-07-03",
    ]
    assert time.monotonic() - began < 2


def test_hostile_patterns_end_promptly_with_a_bounded_answer() -> None:
    first = utc(2010, 1, 1)
    window = (utc(2026, 10, 1, 0), utc(2026, 10, 15, 0))
    began = time.monotonic()
    # A weekday mask with no valid bit reads as "the start's weekday" (Fridays: 2 Oct, 9 Oct),
    # an absurd count, a zero/negative interval, a Type nobody defined.
    odd_mask = expand(first, first, Recurrence(type=WEEKLY, day_of_week=128), None, *window)
    assert [o.start.strftime("%m-%d") for o in odd_mask] == ["10-02", "10-09"]
    counted = expand(first, first, Recurrence(type=DAILY, occurrences=10**9), None, *window)
    assert len(counted) <= 14
    assert expand(first, first, Recurrence(type=DAILY, interval=-5), None, *window)
    assert expand(first, first, Recurrence(type=99), None, *window) == []  # unknown Type
    assert nth_occurrence_start(first, Recurrence(type=DAILY), None, 10**9) is None
    assert time.monotonic() - began < 5


def test_a_garbage_zone_blob_falls_back_to_utc() -> None:
    first = utc(2026, 7, 6)
    rec = Recurrence(type=WEEKLY, day_of_week=MO)
    assert days(rec, first, (utc(2026, 7, 6, 0), utc(2026, 7, 14, 0)), tz="not-a-blob") == [
        "2026-07-06",
    ] + ["2026-07-13"]
