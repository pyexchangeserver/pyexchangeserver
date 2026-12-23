"""RRULE conversion tests for the recurrence model."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    expand,
    in_the_weeks_of,
    recurrences_equal,
    same_pattern,
    same_series,
    stated,
    to_rrule,
)


def test_daily_every_3_days() -> None:
    assert (
        to_rrule(Recurrence(type=DAILY, interval=3, occurrences=5))
        == "FREQ=DAILY;INTERVAL=3;COUNT=5"
    )


def test_weekly_mon_wed_fri_until() -> None:
    r = Recurrence(type=WEEKLY, interval=1, day_of_week=2 | 8 | 32, until="20261231T000000Z")
    assert to_rrule(r) == "FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20261231T000000Z"


def test_monthly_by_day() -> None:
    assert to_rrule(Recurrence(type=MONTHLY, day_of_month=15)) == "FREQ=MONTHLY;BYMONTHDAY=15"


def test_monthly_last_friday() -> None:
    r = Recurrence(type=MONTHLY_NTH, day_of_week=32, week_of_month=5)
    assert to_rrule(r) == "FREQ=MONTHLY;BYDAY=FR;BYSETPOS=-1"


def test_yearly() -> None:
    r = Recurrence(type=YEARLY, month_of_year=7, day_of_month=4)
    assert to_rrule(r) == "FREQ=YEARLY;BYMONTH=7;BYMONTHDAY=4"


def test_json_roundtrip() -> None:
    r = Recurrence(type=WEEKLY, interval=2, day_of_week=62, occurrences=8)
    assert Recurrence.from_json(r.to_json()) == r


# --- the B3 same-series predicate ------------------------------------------- #


def test_recurrences_equal_ignores_absent_key_noise() -> None:
    # A stored row that omits interval entirely (an old/hand-written row) parses with
    # the dataclass default (interval=1), so it must compare equal to an explicit one.
    stored = '{"type": 1, "day_of_week": 2, "occurrences": 10}'
    inbound = Recurrence(type=WEEKLY, interval=1, day_of_week=2, occurrences=10).to_json()
    assert stored != inbound  # raw JSON differs...
    assert recurrences_equal(stored, inbound)  # ...but the patterns are equal


def test_recurrences_equal_normalizes_weekly_first_day_of_week() -> None:
    # An invite-materialized weekly pattern omits FirstDayOfWeek; the serializer
    # defaults it to Sunday (0), so a device echoing FirstDayOfWeek=0 back must NOT
    # read as changed ([MS-ASCAL] 2.2.2.37).
    stored = Recurrence(type=WEEKLY, day_of_week=2).to_json()
    echoed = Recurrence(type=WEEKLY, day_of_week=2, first_day_of_week=0).to_json()
    assert recurrences_equal(stored, echoed)
    # Another first day (the iPhone's Monday, webmail's Sunday) moves no occurrence of a rule that
    # leaves out no week, so it is no other pattern.
    monday_first = Recurrence(type=WEEKLY, day_of_week=2, first_day_of_week=1).to_json()
    assert recurrences_equal(stored, monday_first)


def _dates(rule: Recurrence, start: datetime, days: int = 57) -> list[datetime]:
    after = start + timedelta(days=days)
    shown = expand(start, start, rule, None, start - timedelta(days=1), after)
    return [occurrence.start for occurrence in shown]


def test_first_days_of_the_week_are_equal_exactly_when_the_dates_are() -> None:
    """Every set of days, every pair of first days, from every weekday, every second week: a series
    may start on a day that is none of its own, and that day's week is its first."""
    sunday = datetime(2026, 7, 5, 9, tzinfo=UTC)
    for days in range(1, 128):
        rules = [
            Recurrence(type=WEEKLY, interval=2, day_of_week=days, first_day_of_week=first)
            for first in (None, *range(7))
        ]
        for day in range(7):
            start = sunday + timedelta(days=day)
            dates = [_dates(rule, start) for rule in rules]
            for rule, its_dates in zip(rules, dates, strict=True):
                for other, other_dates in zip(rules, dates, strict=True):
                    equal = recurrences_equal(
                        rule.to_json(), other.to_json(), starting=start.date()
                    )
                    assert equal == (its_dates == other_dates), (rule, other, day)


def test_two_ways_to_say_the_same_pattern_are_equal() -> None:
    last_day = Recurrence(type=MONTHLY_NTH, day_of_week=127)  # as the Mac and invitations store it
    on_the_wire = Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=5)
    second_day = Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=2)
    assert recurrences_equal(last_day.to_json(), on_the_wire.to_json())
    assert not recurrences_equal(last_day.to_json(), second_day.to_json())
    for week in range(1, 5):  # "the first day of the month" is day 1
        nth = Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=week)
        for day in range(1, 32):
            by_date = Recurrence(type=MONTHLY, day_of_month=day)
            assert recurrences_equal(nth.to_json(), by_date.to_json()) == (day == week)
    first_monday = Recurrence(type=YEARLY_NTH, day_of_week=2, month_of_year=5)
    stated = Recurrence(type=YEARLY_NTH, day_of_week=2, month_of_year=5, week_of_month=1)
    assert recurrences_equal(first_monday.to_json(), stated.to_json())
    # [MS-ASCAL] 2.2.2.37.1: a daily pattern with days "is a weekly occurrence".
    weekdays = Recurrence(type=DAILY, day_of_week=62).to_json()
    assert recurrences_equal(weekdays, Recurrence(type=WEEKLY, day_of_week=62).to_json())
    assert not recurrences_equal(weekdays, Recurrence(type=DAILY).to_json())
    # A first day stated for a pattern that has no weeks says nothing.
    for kind in (DAILY, MONTHLY):
        plain = Recurrence(type=kind, interval=3, day_of_month=6 if kind == MONTHLY else None)
        stated = Recurrence(
            type=kind, interval=3, day_of_month=plain.day_of_month, first_day_of_week=1
        )
        assert recurrences_equal(plain.to_json(), stated.to_json())


@pytest.mark.parametrize(
    ("left_out", "said"),
    [
        (Recurrence(type=WEEKLY, interval=2), {"day_of_week": 2}),
        (Recurrence(type=WEEKLY, day_of_week=0), {"day_of_week": 2}),
        (Recurrence(type=MONTHLY), {"day_of_month": 31}),
        (Recurrence(type=MONTHLY_NTH, week_of_month=5), {"day_of_week": 2}),
        (Recurrence(type=YEARLY), {"day_of_month": 31, "month_of_year": 8}),
        (Recurrence(type=YEARLY, month_of_year=8), {"day_of_month": 31}),
        (Recurrence(type=YEARLY_NTH, day_of_week=2, week_of_month=5), {"month_of_year": 8}),
        (Recurrence(type=YEARLY_NTH, day_of_week=127), {"month_of_year": 8, "week_of_month": 5}),
        (Recurrence(type=DAILY, interval=3), {}),
        (Recurrence(type=DAILY, day_of_week=62), {}),
    ],
)
def test_a_pattern_that_leaves_its_day_to_the_start(
    left_out: Recurrence, said: dict[str, int]
) -> None:
    """RFC 5545 3.3.10: what a rule does not contain is what its DTSTART says."""
    start = datetime(2026, 8, 31, 9, tzinfo=UTC)  # a Monday, the last day of the month
    full = replace(left_out, **said)
    assert stated(left_out, start.date()) == full
    assert _dates(left_out, start, 1500) == _dates(full, start, 1500)
    assert recurrences_equal(left_out.to_json(), full.to_json(), starting=start.date())
    if said:  # from another day on it is another pattern
        other = date(2026, 9, 1)
        assert not recurrences_equal(left_out.to_json(), full.to_json(), starting=other)


def test_the_last_day_of_a_month_by_its_number() -> None:
    """A month's highest number is its last day whatever its length, and names the same days as
    "the last day" does. Guests are told all the same: their programs may leave out a month that
    has no 31st."""
    last = Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=5)
    start = datetime(2026, 1, 31, 9, tzinfo=UTC)
    numbered = {day: Recurrence(type=MONTHLY, day_of_month=day) for day in (30, 31)}
    assert same_pattern(numbered[31].to_json(), last.to_json())
    assert _dates(numbered[31], start, 1500) == _dates(last, start, 1500)
    assert not same_pattern(numbered[30].to_json(), last.to_json())
    assert not recurrences_equal(numbered[31].to_json(), last.to_json())
    for month, day, is_last in ((2, 28, False), (2, 29, True), (6, 30, True), (7, 30, False)):
        by_number = Recurrence(type=YEARLY, month_of_year=month, day_of_month=day)
        of_the_month = replace(last, type=YEARLY_NTH, month_of_year=month)
        assert same_pattern(by_number.to_json(), of_the_month.to_json()) is is_last
        assert (_dates(by_number, start, 1500) == _dates(of_the_month, start, 1500)) is is_last


def test_a_pattern_is_counted_in_the_weeks_of_the_one_it_replaces() -> None:
    stored = Recurrence(type=WEEKLY, interval=2, day_of_week=65, first_day_of_week=1).to_json()
    written = Recurrence(type=WEEKLY, interval=2, day_of_week=65, until="20261231T235959Z")
    assert in_the_weeks_of(written, stored).first_day_of_week == 1
    # Webmail states a day, its owner's setting. An end alone does not bring it in, or the second
    # weekend of two would fall apart; a pattern that is changed is counted as its owner sees it.
    on_monday = replace(written, first_day_of_week=1)
    not_said = replace(written, until=None)  # which is read as Sunday
    assert in_the_weeks_of(on_monday, not_said.to_json()).first_day_of_week is None
    for before in (replace(not_said, interval=1), replace(not_said, day_of_week=64)):
        assert in_the_weeks_of(on_monday, before.to_json()) == on_monday
    # Not where one of the two has no weeks, or there is nothing to replace.
    monthly = Recurrence(type=MONTHLY, day_of_month=6)
    assert in_the_weeks_of(monthly, stored) == monthly
    assert in_the_weeks_of(written, monthly.to_json()) == written
    assert in_the_weeks_of(written, None) == written
    assert in_the_weeks_of(written, "{not json") == written


def test_recurrences_equal_detects_pattern_change() -> None:
    weekly = Recurrence(type=WEEKLY, day_of_week=2, occurrences=10).to_json()
    biweekly = Recurrence(type=WEEKLY, interval=2, day_of_week=2, occurrences=10).to_json()
    assert not recurrences_equal(weekly, biweekly)
    shorter = Recurrence(type=WEEKLY, day_of_week=2, occurrences=5).to_json()
    assert not recurrences_equal(weekly, shorter)


def test_recurrences_equal_presence_and_corruption() -> None:
    weekly = Recurrence(type=WEEKLY, day_of_week=2).to_json()
    assert recurrences_equal(None, None)
    assert not recurrences_equal(weekly, None)
    assert not recurrences_equal(None, weekly)
    # A corrupt row never raises: it falls back to raw-string compare.
    assert recurrences_equal("{not json", "{not json")
    assert not recurrences_equal("{not json", weekly)


def test_same_series_start_time_moves_invalidate_occurrences() -> None:
    weekly = Recurrence(type=WEEKLY, day_of_week=2, occurrences=10).to_json()
    # Same pattern, unchanged start -> same series.
    assert same_series(weekly, weekly, "20260713T090000Z", "20260713T090000Z")
    # Same pattern, absent inbound start (partial Change) -> counts as unchanged.
    assert same_series(weekly, weekly, "20260713T090000Z", None)
    # Same pattern, moved start -> NOT same series (absolute-UTC InstanceIds invalid).
    assert not same_series(weekly, weekly, "20260713T090000Z", "20260714T090000Z")
    # Changed pattern -> NOT same series regardless of start.
    biweekly = Recurrence(type=WEEKLY, interval=2, day_of_week=2, occurrences=10).to_json()
    assert not same_series(weekly, biweekly, "20260713T090000Z", "20260713T090000Z")
