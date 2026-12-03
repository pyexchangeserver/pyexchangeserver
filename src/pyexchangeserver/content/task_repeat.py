"""When a repeating task comes round next ([MS-ASTASK] 2.2.2.20 Recurrence).

Completing one instance of a repeating task advances the task to its next occurrence
(``taskstate.advance_on_completion``). Two ways to find it:

* a fixed pattern ("every Monday", "the 13th of each month") -- the next date of the pattern after
  the occurrence just completed, counted from the recurrence's ``Start`` so ``Occurrences`` and
  ``Until`` end the series where the pattern says;
* a regenerating one (``Regenerate`` = 1, "repeat after completion", 2.2.2.21) -- the day it was
  completed plus the interval, whatever day that was.

Dates only: a task's StartDate/DueDate are local calendar dates ([MS-ASTASK] 2.2.2.9/2.2.2.36), so
no time zone enters. This is deliberately small, not the calendar's expansion engine: it answers
"which date comes after this one" for the six Types a task can carry, and gives up (None) beyond a
200-year horizon or for a pattern it does not know, which the caller reads as "the series is over".
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterator
from datetime import date, timedelta

from .recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
)

#: [MS-ASTASK] 2.2.2.21: "Valid patterns include Daily, Weekly, Monthly, and Yearly" -- the
#: relative (nth-weekday) patterns cannot regenerate.
REGENERATING_TYPES = (DAILY, WEEKLY, MONTHLY, YEARLY)

#: Past this many years after the series start no occurrence is looked for.
_HORIZON_YEARS = 200


def _weekday(day: date) -> int:
    """The EAS day number, 0 = Sunday ([MS-ASCAL] 2.2.2.15 / 2.2.2.16 FirstDayOfWeek)."""
    return (day.weekday() + 1) % 7


def add_months(day: date, months: int) -> date:
    """``day`` moved ``months`` months on, clamped to the last day of a shorter month."""
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _nth_weekday(year: int, month: int, mask: int, week: int | None) -> date | None:
    """The ``week``-th (5 = last) day of the month whose weekday is in ``mask``; the mask of every
    day with no week is the last day of the month (how :func:`from_rrule` spells BYMONTHDAY=-1)."""
    last = calendar.monthrange(year, month)[1]
    if mask == LAST_DAY_OF_MONTH and week is None:
        return date(year, month, last)
    matching = [
        date(year, month, number)
        for number in range(1, last + 1)
        if mask & (1 << _weekday(date(year, month, number)))
    ]
    if not matching:
        return None
    if week == 5:
        return matching[-1]
    index = (week or 1) - 1
    return matching[index] if index < len(matching) else None


def _months(anchor: date, step: int) -> Iterator[date]:
    """The anchor's month, then every ``step`` months on, as (year, month) first-of-month dates."""
    first = anchor.replace(day=1)
    for number in range(0, _HORIZON_YEARS * 12, step):
        yield add_months(first, number)


def pattern_dates(rec: Recurrence, anchor: date) -> Iterator[date]:
    """Every date of the pattern from ``anchor`` on, in order (ends at the 200-year horizon)."""
    interval = max(rec.interval or 1, 1)
    limit = anchor + timedelta(days=366 * _HORIZON_YEARS)
    if rec.type == DAILY:
        mask = rec.day_of_week  # a daily pattern some clients filter to weekdays
        day = anchor
        while day <= limit:
            if (day - anchor).days % interval == 0 and (
                mask is None or mask & (1 << _weekday(day))
            ):
                yield day
            day += timedelta(days=1)
    elif rec.type == WEEKLY:
        first = rec.first_day_of_week if rec.first_day_of_week in range(7) else 0
        mask = rec.day_of_week or (1 << _weekday(anchor))
        week_start = anchor - timedelta(days=(_weekday(anchor) - first) % 7)
        day = anchor
        while day <= limit:
            if ((day - week_start).days // 7) % interval == 0 and mask & (1 << _weekday(day)):
                yield day
            day += timedelta(days=1)
    elif rec.type == MONTHLY:
        for month in _months(anchor, interval):
            last = calendar.monthrange(month.year, month.month)[1]
            day = month.replace(day=min(rec.day_of_month or anchor.day, last))
            if day >= anchor:
                yield day
    elif rec.type == MONTHLY_NTH:
        for month in _months(anchor, interval):
            nth = _nth_weekday(month.year, month.month, rec.day_of_week or 0, rec.week_of_month)
            if nth is not None and nth >= anchor:
                yield nth
    elif rec.type in (YEARLY, YEARLY_NTH):
        # Some clients spell "every year" as Interval 12 (months); an interval is years here.
        years = interval // 12 if interval >= 12 and interval % 12 == 0 else interval
        month_number = rec.month_of_year or anchor.month
        for offset in range(0, _HORIZON_YEARS, years):
            year = anchor.year + offset
            if rec.type == YEARLY:
                last = calendar.monthrange(year, month_number)[1]
                day = date(year, month_number, min(rec.day_of_month or anchor.day, last))
            else:
                nth = _nth_weekday(year, month_number, rec.day_of_week or 0, rec.week_of_month)
                if nth is None:
                    continue
                day = nth
            if day >= anchor:
                yield day


def next_in_pattern(rec: Recurrence, anchor: date, after: date, until: date | None) -> date | None:
    """The first date of the pattern strictly after ``after``, unless the series has ended by then.

    The pattern is counted from ``anchor`` (the recurrence's Start), so ``Occurrences`` ends it on
    the n-th date and ``until`` (the Until's date) on the last date not past it."""
    for count, day in enumerate(pattern_dates(rec, anchor), start=1):
        if rec.occurrences is not None and count > rec.occurrences:
            return None
        if until is not None and day > until:
            return None
        if day > after:
            return day
    return None


def regenerated(rec: Recurrence, completed: date) -> date | None:
    """The date a regenerating task next falls due: the completion date plus its interval (days,
    weeks, months or years); None for a pattern that cannot regenerate."""
    interval = max(rec.interval or 1, 1)
    if rec.type == DAILY:
        return completed + timedelta(days=interval)
    if rec.type == WEEKLY:
        return completed + timedelta(weeks=interval)
    if rec.type == MONTHLY:
        return add_months(completed, interval)
    if rec.type == YEARLY:
        years = interval // 12 if interval >= 12 and interval % 12 == 0 else interval
        return add_months(completed, 12 * years)
    return None


# --- a stored task date, as text ------------------------------------------------------------ #

#: The date part of a stored task dateTime: compact (``20260713T090000``) or extended
#: (``2026-07-13T09:00:00.000Z``); what follows the date is left alone.
_DATE = re.compile(r"(\d{4})(-?)(\d{2})\2(\d{2})(?=T|$)")


def day_of(text: str | None) -> date | None:
    """The calendar date a stored task dateTime names, or None if it is not one."""
    match = _DATE.match((text or "").strip())
    if match is None:
        return None
    try:
        return date(int(match[1]), int(match[3]), int(match[4]))
    except ValueError:
        return None


def move_to(text: str, day: date) -> str:
    """``text`` with its date part replaced by ``day``, in the same form (the time of day and the
    rest stay): ``2026-07-13T09:00:00.000Z`` -> ``2026-07-20T09:00:00.000Z``."""
    match = _DATE.match(text.strip())
    if match is None:
        return text
    dash = match[2]
    stamp = f"{day.year:04d}{dash}{day.month:02d}{dash}{day.day:02d}"
    return stamp + text.strip()[match.end() :]
