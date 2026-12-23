"""``apps/calendar/repeat.py``: the Repeat control and the stored pattern."""

from __future__ import annotations

import random
from datetime import date

import pytest

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
)
from pyexchangeserver.web.apps.calendar.repeat import (
    RepeatInput,
    describe_repeat,
    recurrence_of,
    repeat_of,
    shifted_pattern,
)

TUESDAY = date(2026, 10, 20)  # the third Tuesday of October


def _rule(repeat: RepeatInput, *, all_day: bool = False) -> Recurrence | None:
    return recurrence_of(
        repeat,
        TUESDAY,
        week_start=0,
        zone=zone_for_iana("Europe/London", 2026),
        all_day=all_day,
    )


def test_the_presets_follow_the_events_own_day() -> None:
    assert _rule(RepeatInput(kind="never")) is None
    assert _rule(RepeatInput(kind="daily")) == Recurrence(type=DAILY, interval=1)
    weekly = _rule(RepeatInput(kind="weekly"))
    assert weekly == Recurrence(type=WEEKLY, interval=1, day_of_week=1 << 2, first_day_of_week=0)
    assert _rule(RepeatInput(kind="monthly")) == Recurrence(type=MONTHLY, day_of_month=20)
    assert _rule(RepeatInput(kind="yearly")) == Recurrence(
        type=YEARLY, day_of_month=20, month_of_year=10
    )


def test_custom_every_n_on_chosen_days_ending_after_a_count() -> None:
    rule = _rule(
        RepeatInput(kind="custom", every=2, unit="week", days=(1, 3), ends="count", count=6)
    )
    assert rule == Recurrence(
        type=WEEKLY, interval=2, day_of_week=0b1010, first_day_of_week=0, occurrences=6
    )


def test_a_series_that_ends_on_a_day_ends_at_the_end_of_that_day_in_its_zone() -> None:
    rule = _rule(RepeatInput(kind="custom", unit="day", ends="until", until=date(2026, 10, 30)))
    assert rule is not None
    # 30 October 23:59:59 GMT; the clocks went back on the 25th
    assert rule.until == "20261030T235959Z"
    summer = recurrence_of(
        RepeatInput(kind="custom", unit="day", ends="until", until=date(2026, 7, 30)),
        date(2026, 7, 1),
        week_start=0,
        zone=zone_for_iana("Europe/London", 2026),
        all_day=False,
    )
    assert summer is not None and summer.until == "20260730T225959Z"  # 23:59:59 BST
    floating = _rule(
        RepeatInput(kind="custom", unit="day", ends="until", until=date(2026, 10, 30)), all_day=True
    )
    assert floating is not None and floating.until == "20261030T000000Z"


@pytest.mark.parametrize(
    "repeat",
    [
        RepeatInput(kind="never"),
        RepeatInput(kind="daily"),
        RepeatInput(kind="weekly"),
        RepeatInput(kind="monthly"),
        RepeatInput(kind="yearly"),
        RepeatInput(kind="custom", every=3, unit="day", ends="count", count=4),
        RepeatInput(kind="custom", every=2, unit="week", days=(1, 3)),
        RepeatInput(kind="custom", every=1, unit="month", month_mode="nth"),
        RepeatInput(kind="custom", every=1, unit="year", month_mode="nth", ends="count", count=3),
        RepeatInput(kind="custom", every=2, unit="month", ends="until", until=date(2027, 1, 31)),
    ],
)
def test_what_the_form_stores_reads_back_as_the_same_form(repeat: RepeatInput) -> None:
    zone = zone_for_iana("Europe/London", 2026)
    rule = _rule(repeat)
    assert repeat_of(rule, TUESDAY, zone=zone, all_day=False) == repeat


def test_the_nth_weekday_patterns() -> None:
    monthly = _rule(RepeatInput(kind="custom", unit="month", month_mode="nth"))
    assert monthly == Recurrence(type=MONTHLY_NTH, interval=1, day_of_week=1 << 2, week_of_month=3)
    yearly = _rule(RepeatInput(kind="custom", unit="year", month_mode="nth"))
    assert yearly == Recurrence(
        type=YEARLY_NTH, interval=1, day_of_week=1 << 2, week_of_month=3, month_of_year=10
    )


def test_a_pattern_the_form_cannot_say_is_kept_as_it_is() -> None:
    weekdays = Recurrence(type=WEEKLY, interval=1, day_of_week=62, first_day_of_week=0)
    assert repeat_of(weekdays, TUESDAY, zone=None, all_day=False) == RepeatInput(
        kind="custom", every=1, unit="week", days=(1, 2, 3, 4, 5)
    )
    other_day = Recurrence(type=MONTHLY, interval=1, day_of_month=5)
    assert repeat_of(other_day, TUESDAY, zone=None, all_day=False).kind == "keep"
    assert repeat_of(Recurrence(type=99), TUESDAY, zone=None, all_day=False).kind == "keep"


def test_a_daily_pattern_with_a_day_mask_is_a_weekly_one() -> None:
    mask = Recurrence(type=DAILY, interval=2, day_of_week=0b0000110)
    shown = repeat_of(mask, TUESDAY, zone=None, all_day=False)
    assert (shown.kind, shown.unit, shown.every, shown.days) == ("custom", "week", 2, (1, 2))


def test_the_pattern_in_words() -> None:
    assert describe_repeat(None) == "Never"
    assert describe_repeat(Recurrence(type=DAILY)) == "Every day"
    assert describe_repeat(Recurrence(type=DAILY, interval=3)) == "Every 3 days"
    assert (
        describe_repeat(Recurrence(type=WEEKLY, interval=2, day_of_week=0b0001010))
        == "Every 2 weeks on Mon, Wed"
    )
    assert describe_repeat(Recurrence(type=WEEKLY, day_of_week=62)) == "Every weekday"
    assert (
        describe_repeat(Recurrence(type=MONTHLY_NTH, day_of_week=1 << 2, week_of_month=2))
        == "Every month on the second Tue"
    )
    for week in (5, None):  # "the last day" has two spellings; the Mac's names no week
        assert (
            describe_repeat(Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=week))
            == "Every month on the last day"
        )
    assert describe_repeat(Recurrence(type=MONTHLY, day_of_month=5)) == "Every month on day 5"
    assert (
        describe_repeat(Recurrence(type=YEARLY, day_of_month=18, month_of_year=10))
        == "Every year on Oct 18"
    )
    assert describe_repeat(Recurrence(type=DAILY, occurrences=10)) == "Every day, 10 times"
    assert (
        describe_repeat(Recurrence(type=DAILY, until="20261231T000000Z"), all_day=True)
        == "Every day, until Dec 31, 2026"
    )


def test_a_series_moved_by_days_moves_its_weekdays_and_dates() -> None:
    weekly = Recurrence(type=WEEKLY, day_of_week=0b0000100, first_day_of_week=0)
    moved = shifted_pattern(weekly, date(2026, 10, 20), date(2026, 10, 22))
    assert moved.day_of_week == 0b0010000  # Tuesday -> Thursday
    monthly = Recurrence(type=MONTHLY, day_of_month=20)
    assert shifted_pattern(monthly, date(2026, 10, 20), date(2026, 10, 22)).day_of_month == 22
    nth = Recurrence(type=MONTHLY_NTH, day_of_week=1 << 2, week_of_month=3)
    shifted = shifted_pattern(nth, date(2026, 10, 20), date(2026, 10, 29))
    assert (shifted.day_of_week, shifted.week_of_month) == (1 << 4, 5)
    assert shifted_pattern(weekly, date(2026, 10, 20), date(2026, 10, 20)) is weekly


@pytest.mark.parametrize("month", [13, 14, 99, -1])
@pytest.mark.parametrize("kind", [YEARLY, YEARLY_NTH])
def test_a_pattern_naming_a_month_there_is_not_is_described_in_general_words(
    kind: int, month: int
) -> None:
    """An invitation can say BYMONTH=13: the event panel must still open (it is how the event is
    answered or deleted)."""
    rule = Recurrence(
        type=kind, day_of_month=26, day_of_week=1 << 2, week_of_month=4, month_of_year=month
    )
    assert describe_repeat(rule) == "Repeats"
    repeat_of(rule, TUESDAY, zone=None, all_day=False)  # reads back without raising


def test_whatever_numbers_a_pattern_carries_it_is_described_and_read_back() -> None:
    rng = random.Random(7)
    for _ in range(400):
        rule = Recurrence(
            type=rng.choice([0, 1, 2, 3, 5, 6, 4, 99, -1]),
            interval=rng.choice([-3, 0, 1, 7, 10**9]),
            day_of_week=rng.choice([None, 0, 1, 127, 255, -1, 10**6]),
            day_of_month=rng.choice([None, 0, 1, 31, 32, -5, 10**9]),
            week_of_month=rng.choice([None, 0, 1, 5, 6, 99, -2]),
            month_of_year=rng.choice([None, 0, 1, 12, 13, 99, -4, 10**9]),
            occurrences=rng.choice([None, 0, 1, 10**9, -1]),
            until=rng.choice([None, "20261231T000000Z", "00010101T000000Z", "99991231T235959Z"]),
        )
        zone = rng.choice([None, zone_for_iana("Europe/London", 2026)])
        assert isinstance(describe_repeat(rule, zone=zone, all_day=rng.random() < 0.5), str)
        repeat_of(rule, TUESDAY, zone=zone, all_day=rng.random() < 0.5)
