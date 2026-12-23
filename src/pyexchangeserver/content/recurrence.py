"""Recurrence model, shared by EAS Calendar/Tasks and iCalendar (iMIP).

A protocol-agnostic recurrence pattern mirroring the EAS Recurrence element
([MS-ASCAL] 2.2.2.37). The EAS <-> model mapping lives in the EAS layer; the
iCalendar RRULE mapping ([MS-OXCICAL] 2.1.3.2.2) lives here for outbound invites, and the
bounded expansion of a pattern into concrete occurrences (:func:`expand`) at the end.
"""

from __future__ import annotations

import calendar
import json
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import cast

from . import timefmt
from .calzone import CalendarZone, local_to_utc_compact, utc_to_local_compact, zone_from_blob
from .wintz import TimeZoneRules, local_compact, utc_from_local

#: What a series is expanded in: a zone (the rules of every year its instants fall in), the
#: single annual rule of a bare :class:`TimeZoneRules`, or None for UTC.
_Zone = CalendarZone | TimeZoneRules | None

# EAS recurrence Type values ([MS-ASCAL] 2.2.2.45).
DAILY = 0
WEEKLY = 1
MONTHLY = 2  # by day of month
MONTHLY_NTH = 3  # nth weekday of month
YEARLY = 5
YEARLY_NTH = 6

# DayOfWeek bitmask ([MS-ASCAL] 2.2.2.15).
_WEEKDAY_BITS = [(1, "SU"), (2, "MO"), (4, "TU"), (8, "WE"), (16, "TH"), (32, "FR"), (64, "SA")]
_WEEKDAY_MASKS = {name: bit for bit, name in _WEEKDAY_BITS}
WEEKDAYS = 62  # Mon-Fri
LAST_DAY_OF_MONTH = 127

# EAS recurrence Type <-> iCalendar FREQ.
_FREQ = {
    DAILY: "DAILY",
    WEEKLY: "WEEKLY",
    MONTHLY: "MONTHLY",
    MONTHLY_NTH: "MONTHLY",
    YEARLY: "YEARLY",
    YEARLY_NTH: "YEARLY",
}
_RRULE_FREQ = {"DAILY": DAILY, "WEEKLY": WEEKLY, "MONTHLY": MONTHLY, "YEARLY": YEARLY}


@dataclass(slots=True)
class Recurrence:
    type: int
    interval: int = 1
    day_of_week: int | None = None
    day_of_month: int | None = None
    week_of_month: int | None = None
    month_of_year: int | None = None
    occurrences: int | None = None
    until: str | None = None  # compact dateTime (yyyyMMddTHHmmssZ)
    first_day_of_week: int | None = None
    #: [MS-ASCAL] 2.2.2.10 / 2.2.2.26: the calendar the pattern is counted in (0 = Gregorian-based)
    #: and whether MonthOfYear is a leap month. The server expands in the Gregorian calendar only;
    #: they are kept so a device's choice is served back, and play no part in what the pattern IS
    #: (:func:`_normalize`).
    calendar_type: int | None = None
    is_leap_month: int | None = None

    def to_json(self) -> str:
        return json.dumps({k: v for k, v in asdict(self).items() if v is not None})

    @classmethod
    def from_json(cls, raw: str) -> Recurrence:
        return cls(**json.loads(raw))


# --- the B3 same-series predicate (single source) --------------------------- #
# Defined ONCE here — a lower shared layer both the EAS Calendar dataclass and the
# delivery/meetings layers may import (delivery must not import the EAS layer) — and
# referenced by every recurrence-rewrite seam that decides whether stored
# per-occurrence exceptions ([MS-ASCAL] 2.2.2.20) still name valid occurrences.


def nth_week(rec: Recurrence) -> int | None:
    """The WeekOfMonth of a pattern that names "the nth such day of the month" (Type 3 or 6), where
    [MS-ASCAL] 2.2.2.37.1 requires one; None for any other pattern. A stored pattern may lack it:
    "the last day of the month" is kept without (the Mac's and an invitation's), and any other
    is read as the first."""
    if rec.type not in (MONTHLY_NTH, YEARLY_NTH):
        return None
    return rec.week_of_month or (5 if rec.day_of_week == LAST_DAY_OF_MONTH else 1)


def stated(rec: Recurrence, first: date) -> Recurrence:
    """``rec`` with everything said that it leaves to the day its series starts on (``first``, on
    the clock of its zone).

    An iCalendar rule need not say it: "every week" is ``FREQ=WEEKLY`` in an invitation from Apple's
    calendars (RFC 5545 section 3.3.10: what the rule does not contain is derived from DTSTART).
    [MS-ASCAL] 2.2.2.37.1 requires the day, and so do the patterns of EWS.
    """
    nth = rec.type in (MONTHLY_NTH, YEARLY_NTH)
    said: dict[str, int | None] = {}
    if (rec.type == WEEKLY or nth) and not (rec.day_of_week or 0) & 127:
        said["day_of_week"] = 1 << _win_dow(first)
    if rec.type in (MONTHLY, YEARLY) and not rec.day_of_month:
        said["day_of_month"] = first.day
    if rec.type in (YEARLY, YEARLY_NTH) and rec.month_of_year not in range(1, 13):
        said["month_of_year"] = first.month
    if nth:
        said["week_of_month"] = nth_week(rec)
    return replace(rec, **said) if said else rec


def _weekly_days(rec: Recurrence) -> int:
    """The DayOfWeek mask of a pattern that repeats by the week, else 0: a weekly one, or a daily
    one with days, which "is a weekly occurrence" ([MS-ASCAL] 2.2.2.37.1)."""
    return (rec.day_of_week or 0) & 127 if rec.type in (DAILY, WEEKLY) else 0


def _first_day_counted(rec: Recurrence, starting: date | None) -> int | None:
    """The pattern's day that comes first in its week, or None where the first day of the week
    decides no date.

    FirstDayOfWeek says which of a pattern's days share a week. That matters only to a pattern
    that leaves weeks out, and there only by the day it puts first: "every second Saturday and
    Sunday" is one weekend in weeks that begin on Monday and two in weeks that begin on Sunday
    (which is what a pattern that does not say means), "every second Tuesday and Thursday" are the
    same days in both. The weeks are counted from the one the series starts in, so the weekday it
    starts on (``starting``) counts with the pattern's days where it is none of them: "every
    second Monday" from a Sunday on begins the next day in one reading, a week later in the other.
    """
    days = _weekly_days(rec)
    if not days or (rec.interval or 1) <= 1:
        return None
    if starting is not None:
        days |= 1 << _win_dow(starting)
    first = rec.first_day_of_week if rec.first_day_of_week in range(7) else 0
    return next(day for day in ((first + n) % 7 for n in range(7)) if days >> day & 1)


def starting_date(start: str | None, tz_blob: str | None, *, all_day: bool) -> date | None:
    """The day a stored series start falls on by the clock of its zone, None for one that cannot be
    placed: what the comparisons below take as ``starting``."""
    at = parse_instant(start)
    if at is None:
        return None
    try:
        return _local_parts(at, _rules_for(tz_blob, all_day))[0]
    except (OverflowError, ValueError):  # at the edge of the calendar
        return None


def _normalize(rec: Recurrence, starting: date | None) -> Recurrence:
    """The pattern as :func:`_dates` reads it, so that two ways to say it compare equal.

    One series is written by several clients, and each says the same dates its own way: a device
    echoes the defaults it was served, an invitation leaves out what its start says
    (:func:`stated`), webmail and the Mac have a first day of the week of their own, the last day of
    the month has two spellings, and "the first day of the month" (an iPhone's) is day 1. A
    difference that moves no occurrence is not a rewritten pattern, whose stored exceptions would be
    dropped. ``calendar_type`` and ``is_leap_month`` go too: the server counts every pattern in one
    calendar.
    """
    rec = stated(rec, starting) if starting is not None else rec
    week = nth_week(rec)
    if rec.day_of_week == LAST_DAY_OF_MONTH and week in range(1, 5):  # the n-th of all seven days
        by_date = MONTHLY if rec.type == MONTHLY_NTH else YEARLY
        rec = replace(rec, type=by_date, day_of_week=None, week_of_month=None, day_of_month=week)
    return replace(
        rec,
        type=WEEKLY if _weekly_days(rec) else rec.type,
        week_of_month=nth_week(rec) or rec.week_of_month,
        first_day_of_week=_first_day_counted(rec, starting),
        calendar_type=None,
        is_leap_month=None,
    )


def _names(rec: Recurrence, starting: date | None) -> Recurrence:
    """What decides which occurrences a series has, wherever it ends (:func:`same_pattern`).

    "The 31st" is the last day of the month: a shorter month has it on its last day
    (:func:`_clamp_day`), and in Exchange the two are one pattern ([MS-OXCICAL] 2.1.3.2.2.3:
    ``BYMONTHDAY=-1`` is day 31). Webmail says it that way when it gives such a series an end. To
    a guest's own calendar program they are not the same (RFC 5545 leaves out a month that has no
    31st), so :func:`recurrences_equal`, which decides whether guests are told, keeps them apart.
    """
    rec = replace(_normalize(rec, starting), occurrences=None, until=None)
    if rec.type == MONTHLY:
        longest, relative = 31, MONTHLY_NTH
    elif rec.type == YEARLY and rec.month_of_year in range(1, 13):
        longest, relative = calendar.monthrange(2000, rec.month_of_year or 1)[1], YEARLY_NTH
    else:
        return rec
    if (rec.day_of_month or 0) < longest:
        return rec
    last_day = {"day_of_month": None, "day_of_week": LAST_DAY_OF_MONTH, "week_of_month": 5}
    return replace(rec, type=relative, **last_day)


def in_the_weeks_of(rec: Recurrence, stored: str | None) -> Recurrence:
    """``rec`` counted in the weeks of the pattern it replaces (``stored``, its JSON) when both
    repeat by the week.

    The day a week begins on belongs to the series: it was given by the device that made it, and
    another choice can move its dates. A client may leave the element out: then the series keeps
    its own. Webmail, whose form has no such field, states its owner's setting. That one holds for
    a pattern that is really changed, whose days are the ones the owner sees in webmail's weeks,
    and not where only the end is another: no day the series has may move then.
    """
    try:
        before = Recurrence.from_json(stored) if stored else None
    except (ValueError, TypeError):
        before = None
    if before is None or not _weekly_days(before) or not _weekly_days(rec):
        return rec
    kept = replace(rec, first_day_of_week=before.first_day_of_week)
    if rec.first_day_of_week is None or same_pattern(stored, kept.to_json()):
        return kept
    return rec


def recurrences_equal(a: str | None, b: str | None, *, starting: date | None = None) -> bool:
    """Semantic equality of two stored recurrence patterns (RECURRENCE_KEY JSON).

    Half (1) of :func:`same_series`. Compares parsed, normalized :class:`Recurrence`
    models — never the raw JSON strings or dicts: :meth:`Recurrence.to_json` drops
    None fields and every client leaves out or fills in others (:func:`_normalize`), so a
    string/dict compare spuriously reports "changed" for identical
    patterns. Exactly one side present ⇒ not equal; both absent ⇒ equal. A corrupt row
    never raises — it falls back to a raw-string compare.

    ``starting`` is the day the series starts on (:func:`starting_date`): it supplies what one of
    the two leaves out, and says which weeks a series counts that starts on none of its own days.
    None (not known) compares what the patterns say.
    """
    if a is None or b is None:
        return a == b
    try:
        return _normalize(Recurrence.from_json(a), starting) == _normalize(
            Recurrence.from_json(b), starting
        )
    except (ValueError, TypeError):
        return a == b


def same_pattern(a: str | None, b: str | None, *, starting: date | None = None) -> bool:
    """:func:`recurrences_equal` ignoring the series' range (``Occurrences`` / ``Until``).

    Ending a series earlier, or letting it run longer, does not rename a single occurrence it
    keeps: "this and all future events" cuts the old series off with a new end and leaves the
    edits made before the cut where they were. Everything else about the pattern (Type,
    Interval, the day masks, ...) does rename them, unless it gives the same days all the same
    (:func:`_names`). Exactly one side present ⇒ not equal.
    """
    if a is None or b is None:
        return a == b
    try:
        return _names(Recurrence.from_json(a), starting) == _names(
            Recurrence.from_json(b), starting
        )
    except (ValueError, TypeError):
        return a == b


def same_series(
    stored_recurrence: str | None,
    inbound_recurrence: str | None,
    stored_start: str | None,
    inbound_start: str | None,
    *,
    ignore_range: bool = False,
    starting: date | None = None,
) -> bool:
    """The B3 same-series predicate ([MS-ASCAL] per-occurrence exception model).

    Two versions of a recurring item name the SAME series — so stored per-occurrence
    exceptions still name valid occurrences and are kept/merged rather than dropped —
    iff (1) their recurrence patterns are semantically equal (:func:`recurrences_equal`)
    AND (2) the series StartTime is unchanged. A rewritten pattern renames every
    occurrence and a moved series start invalidates every absolute-UTC InstanceId, so
    in either case the old exceptions are dropped in favour of inbound-only. An absent
    inbound StartTime — a partial Change that does not resend it — counts as unchanged.

    ``ignore_range`` weakens (1) to :func:`same_pattern`: a series that only ends earlier
    (or later) keeps the occurrences it has, so an edit made before a "this and all future
    events" cut survives it. The caller then has to drop the exceptions the new end leaves
    outside the series (:func:`pyexchangeserver.occurrences.surviving_exceptions`). The EAS Change
    and the EWS UpdateItem paths read it so; the default is the original, stricter rule the iMIP
    merges keep (an organizer's REQUEST restates the whole series). ``starting`` is the day the
    series starts on (:func:`starting_date`).

    Defined ONCE and referenced by the EAS Change path, the EWS recurrence writes, and
    the iMIP delivery/accept merges — never restate it differently.
    """
    same = same_pattern if ignore_range else recurrences_equal
    if not same(stored_recurrence, inbound_recurrence, starting=starting):
        return False
    return inbound_start is None or inbound_start == stored_start


#: The forms a stored instant takes: the compact calendar form ([MS-ASDTYPE] 2.3.1), the
#: punctuated one with milliseconds (Tasks/Contacts, 2.3.2) and their second-precision / Z-less
#: variants. A Z-less value is read as UTC.
_INSTANT_FORMATS = (
    "%Y%m%dT%H%M%SZ",
    "%Y%m%dT%H%M%S.%fZ",
    "%Y%m%dT%H%M%S",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
)


def parse_instant(text: str | None) -> datetime | None:
    """A stored instant (``Until``, StartTime, an InstanceId) as an aware UTC datetime.

    Takes every form in :data:`_INSTANT_FORMATS`; anything else is None. Never raises.
    """
    value = (text or "").strip()
    for fmt in _INSTANT_FORMATS:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def last_start_bound(rec: Recurrence, start: datetime) -> datetime | None:
    """An UPPER BOUND on when the series' last occurrence starts; None when it never ends.

    This is the cheap, never-undershooting bound ("has it certainly ended?"), not the last
    occurrence itself (that is :func:`bounding_occurrences`, which walks the pattern). It bounds
    it, generously, from the one fact the pattern states: the count (``Occurrences``, or
    ``Until`` -- the start of the last instance, [MS-ASCAL] 2.2.2.37). A series whose bound has
    passed has certainly ended; one whose bound has not MAY still have, which is the safe side
    for "is it over?". An unknown pattern type, or no ``Occurrences``/``Until``, is None.
    Count-based bounds assume the sparsest reading of the pattern (a weekly meeting with one
    day, a daily one filtered to one weekday), so they never undershoot. A count and interval
    that carry the bound past the calendar's last instant raise ``OverflowError``: there is no
    bound to give, and the caller has to read that as "not over".
    """
    bounds: list[datetime] = []
    until = parse_instant(rec.until)
    if until is not None:
        bounds.append(until)
    if rec.occurrences is not None and rec.occurrences >= 1:
        every = max(rec.interval, 1)
        later = rec.occurrences - 1
        if rec.type == DAILY:
            days = later * every * (7 if rec.day_of_week is not None else 1)
            bounds.append(start + timedelta(days=days + (7 if rec.day_of_week is not None else 0)))
        elif rec.type == WEEKLY:
            bounds.append(start + timedelta(weeks=later * every + 2))
        elif rec.type in (MONTHLY, MONTHLY_NTH):
            bounds.append(start + timedelta(days=31 * (later * every + 2)))
        elif rec.type in (YEARLY, YEARLY_NTH):
            bounds.append(start + timedelta(days=366 * (later * every + 2)))
    return min(bounds) if bounds else None


def _byday(mask: int) -> list[str]:
    return [name for bit, name in _WEEKDAY_BITS if mask & bit]


#: FirstDayOfWeek ([MS-ASCAL] 2.2.2.24: 0 = Sunday ... 6 = Saturday) <-> iCalendar WKST.
_WKST = {0: "SU", 1: "MO", 2: "TU", 3: "WE", 4: "TH", 5: "FR", 6: "SA"}
_WKST_DAYS = {name: day for day, name in _WKST.items()}


def to_rrule(rec: Recurrence) -> str:
    """Convert to an iCalendar RRULE value ([MS-OXCICAL] 2.1.3.2.2).

    An unknown Type yields ``""`` (callers treat a falsy rrule as no recurrence).

    The patterns [MS-ASCAL] 2.2.2.37.1 describes in its own words are written as the RRULE that
    means the same (and that :func:`expand` expands the same way):

    * Type 0 (daily) WITH a DayOfWeek mask "is a weekly occurrence, occurring on the day specified
      by the DayOfWeek element, and the value of the Interval element indicates the number of
      weeks between occurrences" -- ``FREQ=WEEKLY;INTERVAL=n;BYDAY=...``, not a plain daily rule;
    * Type 3 / 6 with DayOfWeek 127 (``LAST_DAY_OF_MONTH``): "the WeekOfMonth element indicates
      the day of the month that the event occurs" -- the 2nd day is ``BYMONTHDAY=2``, only
      WeekOfMonth 5 is the last day (``BYMONTHDAY=-1``);
    * a weekly pattern repeating every second (third...) week names the day the week begins on
      (``WKST``, from FirstDayOfWeek; Sunday unless the device said otherwise, as it is served):
      RFC 5545 defaults it to Monday, and a Sunday-Monday pattern spans different days under the
      two.
    """
    freq = _FREQ.get(rec.type)
    if freq is None:
        return ""
    weekly_days = rec.type == DAILY and bool((rec.day_of_week or 0) & 127)
    if weekly_days:
        freq = "WEEKLY"
    parts = [f"FREQ={freq}"]
    if rec.interval and rec.interval > 1:
        parts.append(f"INTERVAL={rec.interval}")

    if (rec.type == WEEKLY or weekly_days) and rec.day_of_week is not None:
        if byday := _byday(rec.day_of_week):
            parts.append(f"BYDAY={','.join(byday)}")
            if rec.interval and rec.interval > 1:
                first = rec.first_day_of_week if rec.first_day_of_week in _WKST else 0
                parts.append(f"WKST={_WKST[first]}")
    elif rec.type == MONTHLY and rec.day_of_month is not None:
        parts.append(f"BYMONTHDAY={rec.day_of_month}")
    elif rec.type in (MONTHLY_NTH, YEARLY_NTH) and rec.day_of_week is not None:
        if rec.day_of_week == LAST_DAY_OF_MONTH:
            # "the nth day of the month": the engine reads a missing WeekOfMonth as the last day
            nth = rec.week_of_month if rec.week_of_month is not None else 5
            parts.append(f"BYMONTHDAY={-1 if nth >= 5 else max(nth, 1)}")
        else:
            parts.append(f"BYDAY={','.join(_byday(rec.day_of_week))}")
            if rec.week_of_month is not None:
                parts.append(f"BYSETPOS={-1 if rec.week_of_month == 5 else rec.week_of_month}")
        if rec.type == YEARLY_NTH and rec.month_of_year is not None:
            parts.append(f"BYMONTH={rec.month_of_year}")
    elif rec.type == YEARLY and rec.month_of_year is not None:
        parts.append(f"BYMONTH={rec.month_of_year}")
        if rec.day_of_month is not None:
            parts.append(f"BYMONTHDAY={rec.day_of_month}")

    # COUNT and UNTIL are mutually exclusive; Occurrences wins if both are set.
    if rec.occurrences is not None:
        parts.append(f"COUNT={rec.occurrences}")
    elif rec.until is not None:
        parts.append(f"UNTIL={rec.until}")
    return ";".join(parts)


def _int(text: str | None) -> int | None:
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def from_rrule(value: str) -> Recurrence | None:
    """Convert an iCalendar RRULE value to a Recurrence (inverse of :func:`to_rrule`).

    Covers the same subset ``to_rrule`` emits. Deliberately tolerant: a missing or
    unsupported FREQ, or any malformed part, yields ``None`` rather than raising,
    so an odd inbound invite never blocks delivery.
    """
    parts: dict[str, str] = {}
    for part in (value or "").upper().split(";"):
        name, sep, val = part.partition("=")
        if sep:
            parts[name.strip()] = val.strip()
    rec_type = _RRULE_FREQ.get(parts.get("FREQ", ""))
    if rec_type is None:
        return None
    rec = Recurrence(type=rec_type)
    interval = _int(parts.get("INTERVAL"))
    if interval is not None and interval > 1:
        rec.interval = interval

    if "BYDAY" in parts:
        mask = 0
        week: int | None = None
        for token in parts["BYDAY"].split(","):
            token = token.strip()
            bit = _WEEKDAY_MASKS.get(token[-2:])
            if bit is None:
                continue
            mask |= bit
            # A prefixed ordinal (2SU, -1SU) is the nth-weekday-of-month form.
            nth = _int(token[:-2]) if token[:-2] else None
            if nth is not None:
                week = 5 if nth == -1 else nth
        if mask:
            rec.day_of_week = mask
            if rec.type == MONTHLY:
                rec.type = MONTHLY_NTH
            elif rec.type == YEARLY:
                rec.type = YEARLY_NTH
            if week is not None:
                rec.week_of_month = week

    month_day = _int(parts.get("BYMONTHDAY"))
    if month_day is not None:
        if month_day == -1:  # last day of month -> the nth-weekday variant
            rec.day_of_week = LAST_DAY_OF_MONTH
            if rec.type == MONTHLY:
                rec.type = MONTHLY_NTH
            elif rec.type == YEARLY:
                rec.type = YEARLY_NTH
        else:
            rec.day_of_month = month_day
    month = _int(parts.get("BYMONTH"))
    if month is not None:
        rec.month_of_year = month
    set_pos = _int(parts.get("BYSETPOS"))
    if set_pos is not None:
        rec.week_of_month = 5 if set_pos == -1 else set_pos
    wkst = _WKST_DAYS.get(parts.get("WKST", ""))
    if wkst is not None and rec.type == WEEKLY:
        rec.first_day_of_week = wkst
    count = _int(parts.get("COUNT"))
    if count is not None:
        rec.occurrences = count
    if parts.get("UNTIL"):
        rec.until = parts["UNTIL"]
    return rec


# --- bounded expansion --------------------------------------------- #
#
# The occurrences a pattern stands for, as concrete UTC instants. A series is expanded in the
# WALL CLOCK of its time zone (the stored EAS TimeZone blob, DST rules included): a weekly 09:00
# London meeting is 09:00Z in summer and 10:00Z after the clocks go back, exactly as a device
# shows it. A series with no zone (or an all-day one, which has no zone shift) steps in UTC.
#
# Everything here is bounded -- these run on request paths fed by clients (an availability
# window, an occurrence index) and on every serialization of a recurring master:
#   * :data:`MAX_EXPANDED_OCCURRENCES` caps what one :func:`expand` returns;
#   * :data:`MAX_PATTERN_STEPS` caps the pattern periods (days, weeks, months or years) one scan
#     walks, so a hostile or nonsensical pattern (a mask that matches no day, a count of a
#     billion) ends in bounded time with a truncated, never an unbounded, answer.
# A series with no COUNT is scanned by jumping straight to the window; one with a COUNT has to be
# counted from its first occurrence (a deleted occurrence still consumes one, as in Exchange).

MAX_EXPANDED_OCCURRENCES = 2000
MAX_PATTERN_STEPS = 25_000

_COMPACT = "%Y%m%dT%H%M%SZ"
_LOCAL_COMPACT = "%Y%m%dT%H%M%S"


@dataclass(frozen=True, slots=True)
class ExpandedOccurrence:
    """One concrete occurrence of a series (aware UTC instants)."""

    #: Where the pattern puts it -- what an EAS ``InstanceId`` / iCalendar RECURRENCE-ID names.
    original_start: datetime
    #: Where it is now: ``original_start`` unless an exception moved it.
    start: datetime
    end: datetime
    #: The stored exception entry of an edited occurrence (None: as the series has it).
    exception: Mapping[str, object] | None = None

    @property
    def instance_id(self) -> str:
        return timefmt.strftime(self.original_start, _COMPACT)


def supports(rec: Recurrence) -> bool:
    """Whether the pattern's Type is one this module can expand."""
    return rec.type in _FREQ


def _win_dow(day: date) -> int:
    """Windows ``wDayOfWeek`` of a date (Sunday = 0): the bit position in a DayOfWeek mask."""
    return (day.weekday() + 1) % 7


def _clamp_day(year: int, month: int, day: int) -> date:
    """``day`` of the month, or its last day when the month is shorter (31 -> 30, Feb 29 -> 28)."""
    return date(year, month, min(max(day, 1), calendar.monthrange(year, month)[1]))


def _nth_matching_day(year: int, month: int, mask: int, week: int) -> date:
    """The ``week``-th day of the month that falls on a weekday in ``mask`` (5 = the last such).

    A single-day mask is the plain "second Tuesday"; the composite masks give "the first weekday",
    "the last weekend day", "the third day" (127) -- the relative patterns [MS-ASCAL] 2.2.2.37
    describes with WeekOfMonth + DayOfWeek.
    """
    matching = [
        day
        for number in range(1, calendar.monthrange(year, month)[1] + 1)
        if mask >> _win_dow(day := date(year, month, number)) & 1
    ]
    return matching[-1] if week >= 5 else matching[min(max(week, 1), len(matching)) - 1]


def _dates(rec: Recurrence, start: date, stop: date, from_day: date | None) -> Iterator[date]:
    """The local dates the pattern falls on, ascending, from ``start`` through ``stop``.

    ``from_day`` jumps straight to the period holding that day (the interval's phase is kept);
    the caller must not rely on anything before it. Ends after :data:`MAX_PATTERN_STEPS`
    periods and on the calendar's edge, so a pattern that matches nothing cannot spin.
    """
    rec = stated(rec, start)
    every = max(rec.interval or 1, 1)
    budget = MAX_PATTERN_STEPS
    # [MS-ASCAL] 2.2.2.37.1: a daily pattern WITH a DayOfWeek mask "is a weekly occurrence,
    # occurring on the day specified by the DayOfWeek element, and the value of the Interval element
    # indicates the number of weeks between occurrences" -- the same pattern to_rrule writes.
    rec_type = WEEKLY if rec.type == DAILY and (rec.day_of_week or 0) & 127 else rec.type
    try:
        if rec_type == DAILY:
            step = max(0, (from_day - start).days // every) if from_day else 0
            while budget > 0:
                budget -= 1
                day = start + timedelta(days=step * every)
                if day > stop:
                    return
                yield day
                step += 1
        elif rec_type == WEEKLY:
            mask = (rec.day_of_week or 0) & 127
            first = rec.first_day_of_week if rec.first_day_of_week in range(7) else 0
            # Day numbers, not dates: the week the series starts in can begin before the
            # calendar's first day (a series from 0001-01-01), which no date can name.
            week_one = start.toordinal() - (_win_dow(start) - (first or 0)) % 7
            start_no, stop_no = start.toordinal(), stop.toordinal()
            step = max(0, ((from_day.toordinal() - week_one) // 7) // every) if from_day else 0
            while budget > 0:
                budget -= 1
                begin = week_one + 7 * step * every
                if begin > stop_no:
                    return
                for offset in range(7):
                    number = begin + offset
                    if start_no <= number <= stop_no:
                        day = date.fromordinal(number)
                        if mask >> _win_dow(day) & 1:
                            yield day
                step += 1
        elif rec_type in (MONTHLY, MONTHLY_NTH, YEARLY, YEARLY_NTH):
            yearly = rec_type in (YEARLY, YEARLY_NTH)
            nth = rec_type in (MONTHLY_NTH, YEARLY_NTH)
            per_step = 12 if yearly else 1
            month_in_year = rec.month_of_year or start.month
            mask = (rec.day_of_week or 0) & 127
            week = rec.week_of_month or 1
            base = start.year * 12 + start.month - 1
            step = 0
            if from_day:
                step = max(0, ((from_day.year * 12 + from_day.month - 1) - base) // per_step)
                step = step // every
            while budget > 0:
                budget -= 1
                year, month0 = divmod(base + step * every * per_step, 12)
                month = month_in_year if yearly else month0 + 1
                if date(year, month, 1) > stop:
                    return
                if nth:
                    day = _nth_matching_day(year, month, mask, week)
                else:
                    day = _clamp_day(year, month, rec.day_of_month or start.day)
                if day >= start:
                    yield day
                step += 1
    except (OverflowError, ValueError):  # off the end of the calendar
        return


def _rules_for(tz_blob: str | None, all_day: bool) -> CalendarZone | None:
    """The zone a series expands in; None for UTC (no zone, a UTC blob, all-day, garbage).

    The zone keeps the rules of every year (:mod:`~pyexchangeserver.content.calzone`), so a
    weekly series that crosses a rule change keeps its local wall time.
    """
    if all_day or not tz_blob:
        return None
    zone = zone_from_blob(tz_blob)
    return None if zone is None or zone.rules.is_utc else zone


def _local_parts(instant: datetime, zone: _Zone) -> tuple[date, time]:
    if zone is None:
        return instant.date(), instant.time()
    compact = timefmt.strftime(instant, _COMPACT)
    text = (
        utc_to_local_compact(compact, zone)
        if isinstance(zone, CalendarZone)
        else local_compact(compact, zone)
    )
    local = datetime.strptime(text, _LOCAL_COMPACT)
    return local.date(), local.time()


def _instant(day: date, clock: time, zone: _Zone) -> datetime | None:
    """The UTC instant of a local date + time of day in the series' zone, or None."""
    local = datetime.combine(day, clock)
    if zone is None:
        return local.replace(tzinfo=UTC)
    text = timefmt.strftime(local, _LOCAL_COMPACT)
    try:
        return parse_instant(
            local_to_utc_compact(text, zone)
            if isinstance(zone, CalendarZone)
            else utc_from_local(text, zone)
        )
    except ValueError:
        return None


def _until_limit(rec: Recurrence) -> datetime | None:
    """The last instant an occurrence may START at, from ``Until``; None when there is none.

    An ``Until`` at exactly midnight UTC is a bare date -- what an EWS ``EndDateRecurrence``
    stores for a zone-less item (:func:`..ews.fieldmaps.recurrence_from_ews`) -- and the end
    date is inclusive, so it reads as the end of that day; any other time is the instant itself.
    """
    until = parse_instant(rec.until)
    if until is not None and until.time() == time(0, 0):
        return until + timedelta(days=1, seconds=-1)
    return until


#: The first day whose instant any zone can turn into UTC without leaving the calendar.
_FIRST_SAFE_DAY = date(1, 1, 3)


def _count_only_to(
    count: int | None,
    skip_before: datetime | None,
    stop_after: datetime | None,
    rules: _Zone,
) -> date | None:
    """The last local day of a COUNT series that :func:`_series` need only COUNT, or None.

    A series with a COUNT cannot jump to the window (its early occurrences are counted), but the
    ones that end up wholly before ``skip_before`` are neither yielded nor compared with anything,
    so there is no need to turn each of them into an instant -- a string round trip through the
    zone rules per day, the cost that made a count of a billion from the year 1600 a ten-second
    scan. Every such day does have an instant (``_instant`` answers None only at the edge of the
    calendar, hence :data:`_FIRST_SAFE_DAY`, and for a zone whose offsets are not within a day,
    which is left to the slow path), so counting it is the same as reading it. Two days of slack
    keep the zone's shift (and its DST) well clear of ``skip_before``.
    """
    if count is None or skip_before is None or rules is None:
        return None
    if stop_after is not None and stop_after < skip_before:
        return None
    zone = rules
    rules = zone.rules if isinstance(zone, CalendarZone) else zone
    totals = [rules.bias + rules.standard_bias]
    if rules.has_dst:
        totals.append(rules.bias + rules.daylight_bias)
    if any(abs(total) > 24 * 60 for total in totals):
        return None
    try:
        return _local_parts(skip_before, zone)[0] - timedelta(days=2)
    except (OverflowError, ValueError):  # skip_before is at the edge of the calendar
        return None


def _day_before(day: date, days: int) -> date:
    """``day`` minus ``days``, stopping at the calendar's first day."""
    try:
        return day - timedelta(days=days)
    except OverflowError:
        return date.min


def _day_after(day: date, days: int) -> date:
    """``day`` plus ``days``, stopping at the calendar's last day."""
    try:
        return day + timedelta(days=days)
    except OverflowError:
        return date.max


def _series(
    master_start: datetime,
    rec: Recurrence,
    rules: _Zone,
    *,
    skip_before: datetime | None = None,
    stop_after: datetime | None = None,
) -> Iterator[tuple[int | None, datetime]]:
    """The pattern's occurrences as ``(1-based position, original start)``, ascending.

    Only those from ``skip_before`` through ``stop_after`` (both inclusive) are yielded. The
    position counts every occurrence of the series, deleted or not; it is None when the scan
    jumped over the earlier ones, which it only does for a series with no COUNT.
    """
    start_day, clock = _local_parts(master_start, rules)
    count = rec.occurrences if rec.occurrences is not None and rec.occurrences >= 1 else None
    until = None if count is not None else _until_limit(rec)  # COUNT wins, as in to_rrule
    stop = date.max
    limits = [bound for bound in (stop_after, until) if bound is not None]
    if limits:
        stop = _day_after(_local_parts(min(limits), rules)[0], 1)  # a day of zone slack
    from_day = None
    if skip_before is not None and count is None:
        from_day = _day_before(_local_parts(skip_before, rules)[0], 1)
    count_only_to = _count_only_to(count, skip_before, stop_after, rules)
    position = 0
    for day in _dates(rec, start_day, stop, from_day):
        if count_only_to is not None and _FIRST_SAFE_DAY <= day <= count_only_to:
            # Wholly before ``skip_before``: counted, never read (see :func:`_count_only_to`).
            position += 1
            if count is not None and position > count:
                return
            continue
        at = _instant(day, clock, rules)
        if at is None:
            continue
        position += 1
        if count is not None and position > count:
            return
        if (until is not None and at > until) or (stop_after is not None and at > stop_after):
            return
        if skip_before is None or at >= skip_before:
            yield (position if from_day is None else None), at


def canonical_instance_id(key: str) -> str:
    """An InstanceId / RECURRENCE-ID as compact UTC (``20260727T090000Z``): the key an
    exception is stored under. The dotted-ISO form a 16.x device sends normalizes to it; text
    that is no instant is returned as it is."""
    instant = parse_instant(key)
    return timefmt.strftime(instant, _COMPACT) if instant is not None else key


def expand(
    master_start: datetime,
    master_end: datetime,
    rec: Recurrence,
    exceptions: Mapping[str, object] | None,
    window_start: datetime,
    window_end: datetime,
    tz_blob: str | None = None,
    *,
    all_day: bool = False,
    max_occurrences: int = MAX_EXPANDED_OCCURRENCES,
) -> list[ExpandedOccurrence]:
    """The occurrences of a series that overlap ``[window_start, window_end)``, earliest first.

    ``exceptions`` is the stored per-occurrence map (``{InstanceId: entry}``, the EAS
    ``EXCEPTIONS_KEY``): a ``{"Deleted": true}`` entry removes that occurrence; an edited one
    replaces it with its own ``StartTime``/``EndTime`` (compact UTC; a missing end keeps the
    series' length), and is reported with the entry as ``exception`` so the caller can read its
    other overrides (``BusyStatus``, ``Subject`` ...). An edited occurrence is judged by where it
    NOW is, not where the pattern put it, so one moved into the window shows up even though the
    pattern's own instant is outside it.

    ``tz_blob`` is the series' EAS TimeZone blob (the wall clock it repeats in); ``all_day``
    series ignore it. At most ``max_occurrences`` come back (the earliest) -- see the bounds
    above. A pattern this module does not know (:func:`supports`) expands to nothing.
    """
    window_start, window_end = _aware(window_start), _aware(window_end)
    if window_end <= window_start or max_occurrences < 1 or not supports(rec):
        return []
    master_start, master_end = _aware(master_start), _aware(master_end)
    rules = _rules_for(tz_blob, all_day)
    duration = max(master_end - master_start, timedelta(0))
    gone: set[str] = set()
    edited: dict[str, Mapping[str, object]] = {}
    for key, entry in (exceptions or {}).items():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("Deleted"):
            gone.add(canonical_instance_id(key))
        else:
            edited[canonical_instance_id(key)] = cast("Mapping[str, object]", entry)
    found: list[ExpandedOccurrence] = []
    for _position, at in _series(
        master_start,
        rec,
        rules,
        skip_before=_instant_before(window_start, duration),
        stop_after=window_end,
    ):
        key = timefmt.strftime(at, _COMPACT)
        if key in gone or key in edited:
            continue
        if at + duration > window_start and at < window_end:
            found.append(ExpandedOccurrence(at, at, at + duration))
        if len(found) >= max_occurrences:
            break
    for key, entry in edited.items():
        original = parse_instant(key)
        if original is None:
            continue
        start = parse_instant(_text_of(entry, "StartTime")) or original
        end = parse_instant(_text_of(entry, "EndTime")) or start + duration
        if end > window_start and start < window_end:
            found.append(ExpandedOccurrence(original, start, max(end, start), entry))
    found.sort(key=lambda occurrence: (occurrence.start, occurrence.original_start))
    return found[:max_occurrences]


def _instant_before(moment: datetime, span: timedelta) -> datetime | None:
    """``moment`` minus ``span``, or None (no lower bound) when that is before the calendar's
    first instant: every occurrence is then at or after it."""
    try:
        return moment - span
    except OverflowError:
        return None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _text_of(entry: Mapping[str, object], tag: str) -> str | None:
    value = entry.get(tag)
    return value.strip() if isinstance(value, str) else None


def nth_occurrence_start(
    master_start: datetime,
    rec: Recurrence,
    tz_blob: str | None,
    index: int,
    *,
    all_day: bool = False,
) -> datetime | None:
    """The original start of the ``index``-th (1-based) occurrence of the pattern, or None when
    the series has fewer or the index is beyond what a scan will walk. Deleted occurrences keep
    their index, as in Exchange ([MS-OXWSMTGS] ``InstanceIndex``)."""
    if index < 1 or index > MAX_PATTERN_STEPS or not supports(rec):
        return None
    rules = _rules_for(tz_blob, all_day)
    for position, at in _series(_aware(master_start), rec, rules):
        if position == index:
            return at
    return None


def is_occurrence_start(
    master_start: datetime,
    rec: Recurrence,
    tz_blob: str | None,
    candidate: datetime,
    *,
    all_day: bool = False,
) -> bool:
    """Whether ``candidate`` is the instant the pattern puts an occurrence at."""
    if not supports(rec):
        return False
    rules = _rules_for(tz_blob, all_day)
    candidate = _aware(candidate)
    return any(
        True
        for _position, _at in _series(
            _aware(master_start), rec, rules, skip_before=candidate, stop_after=candidate
        )
    )


def bounding_occurrences(
    master_start: datetime,
    rec: Recurrence,
    tz_blob: str | None,
    *,
    gone: frozenset[str] = frozenset(),
    all_day: bool = False,
) -> tuple[datetime | None, datetime | None]:
    """``(first, last)`` original starts of the series' occurrences that are not in ``gone``
    (canonical InstanceIds). ``last`` is None for a series with no end (and for one too long to
    walk); both are None when nothing is left."""
    if not supports(rec):
        return None, None
    rules = _rules_for(tz_blob, all_day)
    start = _aware(master_start)
    first = next(
        (
            at
            for _position, at in _series(start, rec, rules)
            if timefmt.strftime(at, _COMPACT) not in gone
        ),
        None,
    )
    if first is None:
        return None, None
    count = rec.occurrences if rec.occurrences is not None and rec.occurrences >= 1 else None
    if count is not None:
        if count > MAX_PATTERN_STEPS:
            return first, None
        live = [
            at
            for _p, at in _series(start, rec, rules)
            if timefmt.strftime(at, _COMPACT) not in gone
        ]
        return first, live[-1] if live else None
    until = _until_limit(rec)
    if until is None:
        return first, None
    for span in (timedelta(days=62), timedelta(days=800), None):
        window = None if span is None else _instant_before(until, span)
        live = [
            at
            for _p, at in _series(start, rec, rules, skip_before=window)
            if timefmt.strftime(at, _COMPACT) not in gone
        ]
        if live:
            return first, live[-1]
    return first, None
