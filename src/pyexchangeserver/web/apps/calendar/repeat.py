"""The Repeat control of the event editor, and its two-way mapping to the stored pattern.

The editor offers Never, Every Day / Week / Month / Year and Custom...; what it stores is the
shared :class:`~pyexchangeserver.content.recurrence.Recurrence` (the EAS pattern, JSON under
``meetings.RECURRENCE_KEY``). :class:`RepeatInput` is the form's state; :func:`recurrence_of`
turns it into the stored pattern for an event starting on a given day, :func:`repeat_of` reads a
stored pattern back into the form, and :func:`describe_repeat` says it in words.

A stored pattern the form cannot express (an iPhone's "every weekday", a monthly pattern on a
day other than the event's own) reads back as ``kind == "keep"``: saving it unchanged keeps the
stored pattern byte for byte, and the form shows its description as the one extra choice.

Weekdays are numbered Sunday = 0 ... Saturday = 6, the bit positions of the stored ``DayOfWeek``
mask. The end of a series: ``count`` is ``Occurrences``; ``until`` is the LAST DAY (inclusive),
stored as the end of that day in the event's own zone (all-day: the bare date,
``YYYYMMDDT000000Z``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from ....content import timefmt
from ....content.calzone import CalendarZone, local_to_utc_compact
from ....content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY,
    MONTHLY_NTH,
    WEEKDAYS,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    parse_instant,
)
from ...core.dates import MONTHS
from .times import floating_text, local_wall

REPEAT_KINDS = ("never", "daily", "weekly", "monthly", "yearly", "custom", "keep")
UNITS = ("day", "week", "month", "year")
MONTH_MODES = ("date", "nth")
ENDS = ("never", "until", "count")

DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
DAY_SHORT = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_WEEK_WORDS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "last"}
_WEEKEND = 65  # Sunday | Saturday
MONTH_NAMES = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]

#: Largest interval of a pattern ([MS-OXOCAL] 2.2.1.44.1): days, weeks and months; years 1..99.
MAX_INTERVAL = {"day": 999, "week": 99, "month": 99, "year": 99}
MAX_COUNT = 999


@dataclass(frozen=True, slots=True)
class RepeatInput:
    """The Repeat part of the event form."""

    kind: str = "never"
    every: int = 1
    unit: str = "week"
    days: tuple[int, ...] = ()
    month_mode: str = "date"
    ends: str = "never"
    until: date | None = None
    count: int = 1


def weekday_of(day: date) -> int:
    """Sunday = 0 ... Saturday = 6."""
    return (day.weekday() + 1) % 7


def week_index(day: date) -> int:
    """Which such weekday of its month ``day`` is: 1..4, or 5 for the fifth (the last)."""
    return (day.day - 1) // 7 + 1


def _mask(days: tuple[int, ...]) -> int:
    mask = 0
    for day in days:
        mask |= 1 << day
    return mask


def _days(mask: int) -> tuple[int, ...]:
    return tuple(day for day in range(7) if mask >> day & 1)


def _until_text(day: date, zone: CalendarZone | None, *, all_day: bool) -> str:
    """The stored ``Until`` of a series whose last day is ``day`` (the module docstring)."""
    if all_day:
        return floating_text(day)
    if zone is not None and not zone.rules.is_utc:
        local = timefmt.strftime(
            datetime(day.year, day.month, day.day, 23, 59, 59), "%Y%m%dT%H%M%S"
        )
        return local_to_utc_compact(local, zone)
    return floating_text(day)


def recurrence_of(
    repeat: RepeatInput,
    start: date,
    *,
    week_start: int,
    zone: CalendarZone | None,
    all_day: bool,
) -> Recurrence | None:
    """The stored pattern the form asks for, for an event whose first day is ``start``.

    ``keep`` has no pattern of its own (the caller keeps the stored one) and answers ``None``
    like ``never``; the caller tells them apart by ``repeat.kind``.
    """
    unit, every = {
        "daily": ("day", 1),
        "weekly": ("week", 1),
        "monthly": ("month", 1),
        "yearly": ("year", 1),
        "custom": (repeat.unit, repeat.every),
    }.get(repeat.kind, ("", 0))
    if not unit:
        return None
    rule: Recurrence
    if unit == "day":
        rule = Recurrence(type=DAILY, interval=every)
    elif unit == "week":
        days = repeat.days if repeat.kind == "custom" and repeat.days else (weekday_of(start),)
        rule = Recurrence(
            type=WEEKLY,
            interval=every,
            day_of_week=_mask(days),
            first_day_of_week=week_start,
        )
    elif unit == "month":
        if repeat.kind == "custom" and repeat.month_mode == "nth":
            rule = Recurrence(
                type=MONTHLY_NTH,
                interval=every,
                day_of_week=1 << weekday_of(start),
                week_of_month=week_index(start),
            )
        else:
            rule = Recurrence(type=MONTHLY, interval=every, day_of_month=start.day)
    elif repeat.kind == "custom" and repeat.month_mode == "nth":
        rule = Recurrence(
            type=YEARLY_NTH,
            interval=every,
            day_of_week=1 << weekday_of(start),
            week_of_month=week_index(start),
            month_of_year=start.month,
        )
    else:
        rule = Recurrence(
            type=YEARLY, interval=every, day_of_month=start.day, month_of_year=start.month
        )
    if repeat.kind == "custom":
        if repeat.ends == "count":
            rule.occurrences = repeat.count
        elif repeat.ends == "until" and repeat.until is not None:
            rule.until = _until_text(repeat.until, zone, all_day=all_day)
    return rule


def _until_day(rule: Recurrence, zone: CalendarZone | None, *, all_day: bool) -> date | None:
    until = parse_instant(rule.until)
    if until is None:
        return None
    if all_day or until.time() == datetime.min.time() or zone is None:
        return until.date()
    try:
        return local_wall(until.replace(tzinfo=UTC), zone).date()
    except ValueError:  # an end at the edge of the calendar has no wall time in the zone
        return until.date()


def repeat_of(
    rule: Recurrence | None, start: date, *, zone: CalendarZone | None, all_day: bool
) -> RepeatInput:
    """The form state of a stored pattern (``kind == "keep"`` when the form cannot express it)."""
    if rule is None:
        return RepeatInput()
    until = _until_day(rule, zone, all_day=all_day)
    ends = "count" if rule.occurrences else "until" if until is not None else "never"
    ranged = ends != "never"
    interval = max(rule.interval or 1, 1)
    mask = (rule.day_of_week or 0) & 127
    rec_type = rule.type
    if rec_type == DAILY and mask:
        rec_type = WEEKLY  # the pattern the expander reads it as (``Recurrence`` docstring)
    count = rule.occurrences or 1
    days: tuple[int, ...] = ()
    month_mode = "date"
    if rec_type == DAILY:
        unit = "day"
    elif rec_type == WEEKLY:
        unit = "week"
        days = _days(mask or 1 << weekday_of(start))
    elif rec_type == MONTHLY:
        if (rule.day_of_month or start.day) != start.day:
            return _keep()
        unit = "month"
    elif rec_type == YEARLY:
        if (rule.day_of_month or start.day) != start.day or (
            rule.month_of_year or start.month
        ) != start.month:
            return _keep()
        unit = "year"
    elif rec_type in (MONTHLY_NTH, YEARLY_NTH):
        week = rule.week_of_month or (5 if mask == LAST_DAY_OF_MONTH else 1)
        if (
            mask != 1 << weekday_of(start)
            or week != week_index(start)
            or (rec_type == YEARLY_NTH and (rule.month_of_year or start.month) != start.month)
        ):
            return _keep()
        unit = "month" if rec_type == MONTHLY_NTH else "year"
        month_mode = "nth"
    else:
        return _keep()
    if not ranged and interval == 1 and month_mode == "date":
        preset = {"day": "daily", "week": "weekly", "month": "monthly", "year": "yearly"}[unit]
        if unit != "week" or days == (weekday_of(start),):
            return RepeatInput(kind=preset)
    return RepeatInput(
        kind="custom",
        every=interval,
        unit=unit,
        days=days,
        month_mode=month_mode,
        ends=ends,
        until=until if ends == "until" else None,
        count=count,
    )


def _keep() -> RepeatInput:
    return RepeatInput(kind="keep")


def shifted_pattern(rule: Recurrence, old_start: date, new_start: date) -> Recurrence:
    """The pattern of a series whose first day moved from ``old_start`` to ``new_start``: a
    weekly pattern's days move with it, a monthly or yearly pattern that followed the old day
    follows the new one. Anything else is as it was."""
    shift = (new_start - old_start).days
    if shift == 0:
        return rule
    mask = (rule.day_of_week or 0) & 127
    if rule.type in (WEEKLY, DAILY) and mask and mask != LAST_DAY_OF_MONTH:
        moved = _mask(tuple((day + shift) % 7 for day in _days(mask)))
        return replace(rule, day_of_week=moved)
    if rule.type == MONTHLY and (rule.day_of_month or old_start.day) == old_start.day:
        return replace(rule, day_of_month=new_start.day)
    if rule.type == YEARLY and (rule.day_of_month or old_start.day) == old_start.day:
        return replace(rule, day_of_month=new_start.day, month_of_year=new_start.month)
    if rule.type in (MONTHLY_NTH, YEARLY_NTH) and mask == 1 << weekday_of(old_start):
        changes: dict[str, int] = {
            "day_of_week": 1 << weekday_of(new_start),
            "week_of_month": week_index(new_start),
        }
        if rule.type == YEARLY_NTH:
            changes["month_of_year"] = new_start.month
        return replace(rule, **changes)
    return rule


def _days_in_words(mask: int) -> str:
    if mask == WEEKDAYS:
        return "weekday"
    if mask == _WEEKEND:
        return "weekend day"
    if mask == LAST_DAY_OF_MONTH:
        return "day"
    return ", ".join(DAY_SHORT[day] for day in _days(mask))


def _every(interval: int, singular: str) -> str:
    return f"Every {singular}" if interval == 1 else f"Every {interval} {singular}s"


def _valid_month(number: int | None) -> bool:
    """Whether ``number`` names a month (a pattern from outside can say 13)."""
    return number is not None and 1 <= number <= 12


def describe_repeat(
    rule: Recurrence | None, *, zone: CalendarZone | None = None, all_day: bool = False
) -> str:
    """The pattern in words: ``Every 2 weeks on Mon, Wed, until Dec 31, 2026``."""
    if rule is None:
        return "Never"
    interval = max(rule.interval or 1, 1)
    mask = (rule.day_of_week or 0) & 127
    rec_type = WEEKLY if rule.type == DAILY and mask else rule.type
    if rec_type == DAILY:
        text = _every(interval, "day")
    elif rec_type == WEEKLY:
        text = _every(interval, "week")
        if mask == WEEKDAYS and interval == 1:
            text = "Every weekday"
        elif mask == WEEKDAYS:
            text += " on weekdays"
        elif mask == _WEEKEND:
            text += " on weekends"
        elif mask:
            text += f" on {_days_in_words(mask)}"
    elif rec_type == MONTHLY:
        text = _every(interval, "month") + (
            f" on day {rule.day_of_month}" if rule.day_of_month else ""
        )
    elif rec_type == MONTHLY_NTH:
        week = _WEEK_WORDS.get(rule.week_of_month or 1, "first")
        text = _every(interval, "month") + f" on the {week} {_days_in_words(mask)}"
    elif rec_type == YEARLY:
        text = _every(interval, "year")
        if rule.month_of_year and not _valid_month(rule.month_of_year):
            text = "Repeats"
        elif rule.month_of_year and rule.day_of_month:
            text += f" on {MONTHS[rule.month_of_year - 1]} {rule.day_of_month}"
    elif rec_type == YEARLY_NTH:
        week = _WEEK_WORDS.get(rule.week_of_month or 1, "first")
        text = _every(interval, "year") + f" on the {week} {_days_in_words(mask)}"
        if rule.month_of_year and not _valid_month(rule.month_of_year):
            text = "Repeats"
        elif rule.month_of_year:
            text += f" of {MONTH_NAMES[rule.month_of_year - 1]}"
    else:
        text = "Repeats"
    if rule.occurrences:
        text += f", {rule.occurrences} time{'s' if rule.occurrences != 1 else ''}"
    else:
        until = _until_day(rule, zone, all_day=all_day)
        if until is not None:
            text += f", until {MONTHS[until.month - 1]} {until.day}, {until.year}"
    return text
