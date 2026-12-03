"""When is a meeting "already over", so deleting it from a phone tells nobody?

A one-off is over when its EndTime has passed; a series only when it has a definite end (Until or
Occurrences) and its last occurrence has ended; one occurrence when it has run its length. There is
no expansion engine, so a count-based series' last occurrence is BOUNDED from above
(``content.recurrence.last_start_bound``) -- generously, so "over" is never claimed too early;
when in doubt the attendees are told.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    Recurrence,
    last_start_bound,
)
from pyexchangeserver.meetings import meeting_has_ended, occurrence_has_ended
from pyexchangeserver.store import Item, ItemProperty

START = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)  # a Monday
_PT = 0x1F


def _appointment(
    start: str = "20260713T090000Z",
    end: str = "20260713T100000Z",
    recurrence: Recurrence | None = None,
) -> Item:
    props = {"eas:Calendar:StartTime": start, "eas:Calendar:EndTime": end}
    if recurrence is not None:
        props["eas:Calendar:_recurrence"] = recurrence.to_json()
    return Item(
        message_class="IPM.Appointment",
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in props.items()
        ],
    )


def at(day: int, hour: int = 0, minute: int = 0, month: int = 7) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


# -- the bound on a series' last occurrence ----------------------------------------------------


def test_a_series_without_a_count_or_an_until_never_ends() -> None:
    for kind in (DAILY, WEEKLY, MONTHLY, YEARLY):
        assert last_start_bound(Recurrence(type=kind), START) is None


def test_until_is_the_start_of_the_last_instance() -> None:
    rec = Recurrence(type=WEEKLY, day_of_week=2, until="20260727T090000Z")
    assert last_start_bound(rec, START) == at(27, 9)
    extended = Recurrence(type=WEEKLY, day_of_week=2, until="2026-07-27T09:00:00.000Z")
    assert last_start_bound(extended, START) == at(27, 9)
    assert last_start_bound(Recurrence(type=WEEKLY, until="garbage"), START) is None


def test_the_count_bound_never_undershoots_the_real_last_occurrence() -> None:
    # Three Mondays: 13, 20, 27 July. The bound may be later than the 27th, never earlier.
    weekly = last_start_bound(Recurrence(type=WEEKLY, day_of_week=2, occurrences=3), START)
    assert weekly is not None and weekly >= at(27, 9)
    # Ten days, ten weekdays (a daily pattern masked to Mon-Fri), six months, three years.
    daily = last_start_bound(Recurrence(type=DAILY, occurrences=10), START)
    assert daily is not None and daily >= START + timedelta(days=9)
    weekdays = last_start_bound(Recurrence(type=DAILY, day_of_week=62, occurrences=10), START)
    assert weekdays is not None and weekdays >= START + timedelta(days=13)  # 10 weekdays = 2 weeks
    monthly = last_start_bound(Recurrence(type=MONTHLY, day_of_month=13, occurrences=6), START)
    assert monthly is not None and monthly >= datetime(2026, 12, 13, 9, tzinfo=UTC)
    nth = last_start_bound(
        Recurrence(type=MONTHLY_NTH, day_of_week=2, week_of_month=5, occurrences=6), START
    )
    assert nth is not None and nth >= datetime(2026, 12, 28, 9, tzinfo=UTC)
    yearly = last_start_bound(Recurrence(type=YEARLY, occurrences=3, month_of_year=7), START)
    assert yearly is not None and yearly >= datetime(2028, 7, 13, 9, tzinfo=UTC)
    # An interval stretches it.
    every_other = last_start_bound(Recurrence(type=WEEKLY, interval=2, occurrences=3), START)
    assert every_other is not None and every_other >= datetime(2026, 8, 10, 9, tzinfo=UTC)


def test_the_earlier_of_count_and_until_wins() -> None:
    rec = Recurrence(type=WEEKLY, occurrences=100, until="20260727T090000Z")
    assert last_start_bound(rec, START) == at(27, 9)
    assert last_start_bound(Recurrence(type=99, occurrences=3), START) is None  # unknown type


# -- a meeting -------------------------------------------------------------------------------


def test_a_one_off_is_over_once_its_end_has_passed() -> None:
    meeting = _appointment()  # 09:00-10:00 on 13 July
    assert meeting_has_ended(meeting, at(13, 10, 1))
    assert not meeting_has_ended(meeting, at(13, 9, 59))
    assert not meeting_has_ended(meeting, at(12, 12))


def test_an_unreadable_time_is_never_over() -> None:
    assert not meeting_has_ended(_appointment(start="soon", end="later"), at(30))
    assert not meeting_has_ended(Item(message_class="IPM.Appointment"), at(30))


def test_an_open_ended_series_is_never_over() -> None:
    weekly = _appointment(recurrence=Recurrence(type=WEEKLY, day_of_week=2))
    assert not meeting_has_ended(weekly, datetime(2030, 1, 1, tzinfo=UTC))


def test_a_series_with_an_until_is_over_after_its_last_instance_ends() -> None:
    series = _appointment(
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, until="20260727T090000Z")
    )
    assert not meeting_has_ended(series, at(27, 9, 30))  # the last instance is still running
    assert meeting_has_ended(series, at(27, 10, 1))
    assert not meeting_has_ended(series, at(20))


def test_a_counted_series_is_over_once_the_bound_on_its_last_instance_has_passed() -> None:
    series = _appointment(recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=3))
    assert meeting_has_ended(series, at(20, month=8))  # weeks after the 27th
    assert not meeting_has_ended(series, at(20))  # the second Monday: not over
    assert not meeting_has_ended(series, at(27, 9, 15))  # the last one, mid-meeting


# -- one occurrence --------------------------------------------------------------------------


def test_an_occurrence_is_over_after_the_series_length() -> None:
    series = _appointment(
        end="20260713T093000Z", recurrence=Recurrence(type=WEEKLY, day_of_week=2)
    )  # 30 minutes
    assert occurrence_has_ended(series, "20260720T090000Z", None, at(20, 9, 31))
    assert not occurrence_has_ended(series, "20260720T090000Z", None, at(20, 9, 29))
    assert not occurrence_has_ended(series, "20260727T090000Z", None, at(20, 12))


def test_a_moved_occurrence_runs_when_it_was_moved_to() -> None:
    series = _appointment(recurrence=Recurrence(type=WEEKLY, day_of_week=2))
    moved = {"StartTime": "20260721T150000Z", "EndTime": "20260721T160000Z"}
    # The original slot (20 July 09:00) is past, but the attendees hold it on the 21st at 15:00.
    assert not occurrence_has_ended(series, "20260720T090000Z", moved, at(21, 12))
    assert occurrence_has_ended(series, "20260720T090000Z", moved, at(21, 16, 1))


def test_an_id_that_names_no_instant_is_not_over() -> None:
    series = _appointment(recurrence=Recurrence(type=WEEKLY, day_of_week=2))
    assert not occurrence_has_ended(series, "2026-07-20 09:00", None, at(30))
