"""Which date a repeating task comes round to next (content/task_repeat.py)."""

from __future__ import annotations

from datetime import date

import pytest

from pyexchangeserver.content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
)
from pyexchangeserver.content.task_repeat import (
    day_of,
    move_to,
    next_in_pattern,
    pattern_dates,
    regenerated,
)

MON, TUE, WED, THU, FRI, SAT = 2, 4, 8, 16, 32, 64  # [MS-ASCAL] 2.2.2.15
MON_13_JUL = date(2026, 7, 13)


def _take(rec: Recurrence, anchor: date, count: int) -> list[date]:
    dates = pattern_dates(rec, anchor)
    return [next(dates) for _ in range(count)]


def test_daily_every_third_day() -> None:
    rec = Recurrence(type=DAILY, interval=3)
    assert _take(rec, MON_13_JUL, 3) == [date(2026, 7, 13), date(2026, 7, 16), date(2026, 7, 19)]


def test_weekly_on_two_days() -> None:
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MON | THU, first_day_of_week=0)
    assert _take(rec, MON_13_JUL, 4) == [
        date(2026, 7, 13),
        date(2026, 7, 16),
        date(2026, 7, 20),
        date(2026, 7, 23),
    ]


def test_weekly_every_second_week_skips_the_off_weeks() -> None:
    rec = Recurrence(type=WEEKLY, interval=2, day_of_week=MON, first_day_of_week=0)
    assert _take(rec, MON_13_JUL, 3) == [date(2026, 7, 13), date(2026, 7, 27), date(2026, 8, 10)]


def test_weekly_without_days_is_the_anchors_weekday() -> None:
    rec = Recurrence(type=WEEKLY, interval=1)
    assert _take(rec, MON_13_JUL, 2) == [date(2026, 7, 13), date(2026, 7, 20)]


def test_weekly_weeks_start_on_the_first_day_of_the_week() -> None:
    # Sun 19 Jul and Mon 20 Jul: with weeks starting Sunday the Sunday opens the second week
    # (skipped by "every 2nd week"); starting Monday it closes the first -- so the dates differ
    # by FirstDayOfWeek.
    on_sunday = Recurrence(type=WEEKLY, interval=2, day_of_week=MON | 1, first_day_of_week=0)
    on_monday = Recurrence(type=WEEKLY, interval=2, day_of_week=MON | 1, first_day_of_week=1)
    assert _take(on_sunday, date(2026, 7, 13), 3) == [
        date(2026, 7, 13),
        date(2026, 7, 26),  # the Sunday of the second Sunday-week
        date(2026, 7, 27),
    ]
    assert _take(on_monday, date(2026, 7, 13), 3) == [
        date(2026, 7, 13),
        date(2026, 7, 19),  # the Sunday ends the Monday-week it started
        date(2026, 7, 27),
    ]


def test_monthly_day_31_falls_back_to_the_last_day_of_a_short_month() -> None:
    rec = Recurrence(type=MONTHLY, interval=1, day_of_month=31)
    assert _take(rec, date(2026, 1, 31), 4) == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
        date(2026, 4, 30),
    ]


def test_monthly_every_two_months() -> None:
    rec = Recurrence(type=MONTHLY, interval=2, day_of_month=13)
    assert _take(rec, MON_13_JUL, 3) == [date(2026, 7, 13), date(2026, 9, 13), date(2026, 11, 13)]


def test_monthly_nth_weekday() -> None:
    second_tuesday = Recurrence(type=MONTHLY_NTH, interval=1, day_of_week=TUE, week_of_month=2)
    assert _take(second_tuesday, date(2026, 7, 1), 3) == [
        date(2026, 7, 14),
        date(2026, 8, 11),
        date(2026, 9, 8),
    ]
    last_friday = Recurrence(type=MONTHLY_NTH, interval=1, day_of_week=FRI, week_of_month=5)
    assert _take(last_friday, date(2026, 7, 1), 2) == [date(2026, 7, 31), date(2026, 8, 28)]


def test_monthly_last_day_of_the_month() -> None:
    rec = Recurrence(type=MONTHLY_NTH, interval=1, day_of_week=LAST_DAY_OF_MONTH)
    assert _take(rec, date(2026, 1, 1), 3) == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
    ]


def test_yearly_on_a_date_and_on_an_nth_weekday() -> None:
    on_date = Recurrence(type=YEARLY, interval=1, month_of_year=2, day_of_month=29)
    assert _take(on_date, date(2024, 2, 29), 3) == [
        date(2024, 2, 29),
        date(2025, 2, 28),  # no 29 February: the last day
        date(2026, 2, 28),
    ]
    thanksgiving = Recurrence(
        type=YEARLY_NTH, interval=1, month_of_year=11, day_of_week=THU, week_of_month=4
    )
    assert _take(thanksgiving, date(2026, 1, 1), 2) == [date(2026, 11, 26), date(2027, 11, 25)]


def test_a_pattern_is_counted_from_its_start() -> None:
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MON, first_day_of_week=0, occurrences=3)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 13), None) == date(2026, 7, 20)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 20), None) == date(2026, 7, 27)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 27), None) is None  # the third was last


def test_until_ends_the_series() -> None:
    rec = Recurrence(type=DAILY, interval=1)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 14), date(2026, 7, 15)) == date(
        2026, 7, 15
    )
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 15), date(2026, 7, 15)) is None


def test_the_next_date_is_after_the_one_completed_not_after_today() -> None:
    rec = Recurrence(type=WEEKLY, interval=1, day_of_week=MON, first_day_of_week=0)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 7, 14), None) == date(2026, 7, 20)
    assert next_in_pattern(rec, MON_13_JUL, date(2026, 6, 1), None) == date(2026, 7, 13)


def test_regeneration_is_the_completion_date_plus_the_interval() -> None:
    done = date(2026, 7, 15)
    assert regenerated(Recurrence(type=DAILY, interval=2), done) == date(2026, 7, 17)
    assert regenerated(Recurrence(type=WEEKLY, interval=2), done) == date(2026, 7, 29)
    assert regenerated(Recurrence(type=MONTHLY, interval=1), date(2026, 1, 31)) == date(2026, 2, 28)
    assert regenerated(Recurrence(type=YEARLY, interval=1), date(2024, 2, 29)) == date(2025, 2, 28)
    # An nth-weekday pattern cannot regenerate ([MS-ASTASK] 2.2.2.21).
    assert regenerated(Recurrence(type=MONTHLY_NTH, interval=1), done) is None


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("2026-07-13T09:00:00.000Z", date(2026, 7, 13)),
        ("20260713T090000", date(2026, 7, 13)),
        ("20260713T090000Z", date(2026, 7, 13)),
        ("2026-07-13", date(2026, 7, 13)),
    ],
)
def test_a_stored_task_date_in_either_form(text: str, day: date) -> None:
    assert day_of(text) == day


def test_junk_is_not_a_date() -> None:
    assert day_of("") is None and day_of(None) is None and day_of("soon") is None
    assert day_of("2026-13-45T00:00:00.000Z") is None


def test_moving_a_date_keeps_its_form_and_time() -> None:
    assert move_to("2026-07-13T09:00:00.000Z", date(2026, 7, 20)) == "2026-07-20T09:00:00.000Z"
    assert move_to("20260713T090000", date(2026, 8, 1)) == "20260801T090000"
    assert move_to("20260713T090000Z", date(2026, 7, 14)) == "20260714T090000Z"


def test_the_completion_keys_are_the_ones_ews_writes() -> None:
    """eas/dataclasses/tasks.py restates the stored completion keys (it cannot import the EWS
    field maps); a drift between the two would stop EWS completions advancing a repeating task."""
    from pyexchangeserver.eas.dataclasses import tasks
    from pyexchangeserver.ews import fieldmaps

    assert tasks.COMPLETE_KEY == fieldmaps.TASK_COMPLETE_KEY
    assert tasks.DATE_COMPLETED_KEY == fieldmaps.TASK_DATE_COMPLETED_KEY
    assert tasks.STATUS_KEY == fieldmaps.TASK_STATUS_KEY
    assert tasks.PERCENT_KEY == fieldmaps.TASK_PERCENT_KEY
