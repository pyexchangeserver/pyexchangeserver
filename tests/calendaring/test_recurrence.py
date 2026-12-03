"""RRULE conversion tests for the recurrence model."""

from __future__ import annotations

from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    Recurrence,
    recurrences_equal,
    same_series,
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
    # A genuinely different first day (Monday) is a real change.
    monday_first = Recurrence(type=WEEKLY, day_of_week=2, first_day_of_week=1).to_json()
    assert not recurrences_equal(stored, monday_first)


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
