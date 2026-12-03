"""The RRULE a phone-made series is mailed with means what the phone made.

Three gaps in :func:`pyexchangeserver.content.recurrence.to_rrule` made Google/Outlook show a
different series than the iPhone: "the Nth day of the month" (Type 3/6 with DayOfWeek 127) always
became the LAST day; a daily pattern with a DayOfWeek mask -- which [MS-ASCAL] 2.2.2.37.1 defines as
a weekly pattern -- became a plain daily rule; and no ``WKST`` was ever written, so FirstDayOfWeek
(Sunday unless the device said otherwise) was lost on a bi-weekly pattern over several days.
The expansion engine reads the same spec the same way, so free/busy and the invite agree.

At the model level: CalendarType / IsLeapMonth are carried without being part of what a
pattern IS, and Occurrences beats Until.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pyexchangeserver.content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY_NTH,
    Recurrence,
    expand,
    from_rrule,
    recurrences_equal,
    same_pattern,
    to_rrule,
)

MON_0900 = datetime(2026, 7, 6, 9, 0, tzinfo=UTC)  # a Monday
HOUR = datetime(2026, 7, 6, 10, 0, tzinfo=UTC)


def _days(rec: Recurrence, until: datetime, start: datetime = MON_0900) -> list[str]:
    found = expand(start, start.replace(hour=start.hour + 1), rec, None, start, until)
    return [occurrence.start.strftime("%m-%d") for occurrence in found]


# --- the Nth day of the month ------------------------------------------------ #


def test_the_second_day_of_the_month_is_bymonthday_2_not_the_last_day() -> None:
    rec = Recurrence(type=MONTHLY_NTH, day_of_week=LAST_DAY_OF_MONTH, week_of_month=2)
    assert to_rrule(rec) == "FREQ=MONTHLY;BYMONTHDAY=2"
    # the engine reads the same pattern as the 2nd of each month: 02 Aug, 02 Sep, 02 Oct
    start = datetime(2026, 7, 2, 9, 0, tzinfo=UTC)
    assert _days(rec, datetime(2026, 10, 31, tzinfo=UTC), start) == [
        "07-02",
        "08-02",
        "09-02",
        "10-02",
    ]


def test_week_5_with_127_is_the_last_day_and_so_is_none() -> None:
    assert (
        to_rrule(Recurrence(type=MONTHLY_NTH, day_of_week=127, week_of_month=5))
        == "FREQ=MONTHLY;BYMONTHDAY=-1"
    )
    assert (
        to_rrule(Recurrence(type=MONTHLY_NTH, day_of_week=127)) == "FREQ=MONTHLY;BYMONTHDAY=-1"
    )  # the engine's reading of a missing WeekOfMonth


def test_the_third_day_of_october_each_year() -> None:
    rec = Recurrence(type=YEARLY_NTH, day_of_week=127, week_of_month=3, month_of_year=10)
    assert to_rrule(rec) == "FREQ=YEARLY;BYMONTHDAY=3;BYMONTH=10"


def test_a_weekday_pattern_still_uses_bysetpos() -> None:
    rec = Recurrence(type=MONTHLY_NTH, day_of_week=62, week_of_month=2)  # the 2nd weekday
    assert to_rrule(rec) == "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=2"


def test_the_last_friday_is_unchanged() -> None:
    rec = Recurrence(type=MONTHLY_NTH, day_of_week=32, week_of_month=5)
    assert to_rrule(rec) == "FREQ=MONTHLY;BYDAY=FR;BYSETPOS=-1"


# --- a daily pattern with a DayOfWeek mask is a weekly one -------------------- #


def test_daily_with_a_day_mask_is_a_weekly_rule() -> None:
    weekdays = Recurrence(type=DAILY, day_of_week=62, occurrences=10)
    assert to_rrule(weekdays) == "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;COUNT=10"


def test_daily_with_a_day_mask_counts_its_interval_in_weeks() -> None:
    """[MS-ASCAL] 2.2.2.37.1: "the value of the Interval element indicates the number of weeks
    between occurrences" -- every second week, not every second day."""
    rec = Recurrence(type=DAILY, interval=2, day_of_week=2 | 8, occurrences=4)
    assert to_rrule(rec) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;WKST=SU;COUNT=4"
    # the engine agrees: Mon/Wed of the week of 6 July, then of 20 July
    assert _days(rec, datetime(2026, 8, 31, tzinfo=UTC)) == ["07-06", "07-08", "07-20", "07-22"]


def test_a_plain_daily_pattern_is_untouched() -> None:
    assert to_rrule(Recurrence(type=DAILY, interval=3, occurrences=5)) == (
        "FREQ=DAILY;INTERVAL=3;COUNT=5"
    )
    assert _days(
        Recurrence(type=DAILY, interval=3, occurrences=3), datetime(2026, 8, 1, tzinfo=UTC)
    ) == [
        "07-06",
        "07-09",
        "07-12",
    ]


def test_every_weekday_expands_as_before() -> None:
    rec = Recurrence(type=DAILY, day_of_week=62)
    assert _days(rec, datetime(2026, 7, 13, tzinfo=UTC)) == [
        "07-06",
        "07-07",
        "07-08",
        "07-09",
        "07-10",
    ]


# --- WKST -------------------------------------------------------------------- #


def test_a_bi_weekly_multi_day_series_names_the_day_the_week_starts_on() -> None:
    sunday_first = Recurrence(type=WEEKLY, interval=2, day_of_week=1 | 2, occurrences=6)
    assert to_rrule(sunday_first) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=SU;COUNT=6"
    monday_first = Recurrence(
        type=WEEKLY, interval=2, day_of_week=1 | 2, first_day_of_week=1, occurrences=6
    )
    assert to_rrule(monday_first) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=MO;COUNT=6"


def test_a_weekly_series_every_week_needs_no_wkst() -> None:
    assert to_rrule(Recurrence(type=WEEKLY, day_of_week=2, occurrences=3)) == (
        "FREQ=WEEKLY;BYDAY=MO;COUNT=3"
    )


def test_wkst_is_read_back() -> None:
    parsed = from_rrule("FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=MO;COUNT=6")
    assert parsed is not None
    assert parsed.first_day_of_week == 1 and parsed.interval == 2
    again = from_rrule(to_rrule(Recurrence(type=WEEKLY, interval=2, day_of_week=3, occurrences=6)))
    assert again is not None and again.first_day_of_week == 0  # the Sunday it is served as
    assert recurrences_equal(
        Recurrence(type=WEEKLY, interval=2, day_of_week=3, occurrences=6).to_json(),
        again.to_json(),
    )


# --- on the model: CalendarType, IsLeapMonth, Occurrences vs Until ------------- #


def test_calendar_type_and_leap_month_survive_the_json_round_trip() -> None:
    rec = Recurrence(type=5, day_of_month=27, month_of_year=7, calendar_type=1, is_leap_month=0)
    assert Recurrence.from_json(rec.to_json()) == rec
    # a row stored before the fields existed still loads
    old = Recurrence.from_json('{"type": 2, "day_of_month": 27}')
    assert old.calendar_type is None and old.is_leap_month is None


def test_calendar_type_is_not_part_of_what_a_pattern_is() -> None:
    plain = Recurrence(type=2, day_of_month=27).to_json()
    tagged = Recurrence(type=2, day_of_month=27, calendar_type=0).to_json()
    assert plain != tagged
    assert recurrences_equal(plain, tagged)
    assert same_pattern(plain, tagged)
