"""Windows TIME_ZONE_INFORMATION rules: decode, DST math, and VTIMEZONE export.

The EAS TimeZone blob (see :mod:`pyexchangeserver.eas.dataclasses.timezone` for
the encoder) carries a 172-byte Win32 TIME_ZONE_INFORMATION. This module decodes
one into :class:`TimeZoneRules`, evaluates the recurring DST rule for a given UTC
instant, and exports the rules as an iCalendar VTIMEZONE component
([MS-OXCICAL] 2.1.3.1.1.19) so recurring meeting invites can carry local
``DTSTART;TZID=...`` times that stay wall-clock correct across DST.

Conventions (Win32): ``Bias = UTC - local`` in minutes; a transition SYSTEMTIME is
a recurring rule (wYear=0) giving month / weekday / nth-week (5 = last) / local
wall time, expressed in the offset in effect *before* the transition — which is
exactly the RFC 5545 convention for a VTIMEZONE sub-component's DTSTART/RRULE.
"""

from __future__ import annotations

import base64
import calendar as _calendar
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import timefmt

_WEEKDAYS = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")  # Windows wDayOfWeek order


@dataclass(slots=True, frozen=True)
class TransitionRule:
    """A recurring SYSTEMTIME transition rule (wYear = 0)."""

    month: int  # 0 = no transition
    day_of_week: int  # Sun=0 .. Sat=6
    week: int  # 1-4 = nth occurrence, 5 = last
    hour: int
    minute: int


@dataclass(slots=True, frozen=True)
class TimeZoneRules:
    bias: int  # UTC - local, minutes (standard time)
    standard_bias: int  # added to bias while standard time is in effect
    daylight_bias: int  # added to bias while DST is in effect (usually -60)
    standard_date: TransitionRule  # transition INTO standard time
    daylight_date: TransitionRule  # transition INTO daylight time

    @property
    def has_dst(self) -> bool:
        return self.standard_date.month != 0 and self.daylight_date.month != 0

    @property
    def is_utc(self) -> bool:
        return self.bias == 0 and self.standard_bias == 0 and not self.has_dst


def year_start_rule(year: int) -> TransitionRule:
    """The daylight date of a year whose DST was already running when the year began.

    Windows' dynamic-DST data writes the unpaired transition of a year as a date at the very
    edge of the year; this is the start edge: 1 January 00:00, in the SYSTEMTIME form "week 1 =
    the first <weekday of 1 January> of January". Read by :func:`is_year_start_rule`.
    """
    dow = (datetime(year, 1, 1).weekday() + 1) % 7
    return TransitionRule(month=1, day_of_week=dow, week=1, hour=0, minute=0)


def year_end_rule(year: int) -> TransitionRule:
    """The standard date of a year whose DST started and did not end in it.

    The end edge: 31 December 23:59 (Windows writes 23:59:59.999; a rule here has minute
    resolution), in the form "week 5 = the last <weekday of 31 December> of December".
    """
    dow = (datetime(year, 12, 31).weekday() + 1) % 7
    return TransitionRule(month=12, day_of_week=dow, week=5, hour=23, minute=59)


def is_year_start_rule(rule: TransitionRule) -> bool:
    """Whether a daylight date is the year-start edge (DST already running on 1 January)."""
    return rule.month == 1 and rule.week == 1 and rule.hour == 0 and rule.minute == 0


def is_year_end_rule(rule: TransitionRule) -> bool:
    """Whether a standard date is the year-end edge (DST does not end within the year)."""
    return rule.month == 12 and rule.week == 5 and rule.hour == 23 and rule.minute == 59


def _rule(raw: bytes, offset: int) -> TransitionRule:
    _year, month, dow, week, hour, minute, _sec, _ms = struct.unpack_from("<8H", raw, offset)
    rule = TransitionRule(month=month, day_of_week=dow, week=week, hour=hour, minute=minute)
    _validate_rule(rule)
    return rule


def _validate_rule(rule: TransitionRule) -> None:
    """Range-check a SYSTEMTIME rule so downstream date math cannot raise.

    A blob can be a structurally valid 172 bytes yet carry out-of-range fields;
    without this, datetime()/table lookups blow up far from the decode guard.
    """
    if rule.month == 0:  # no transition: remaining fields are ignored
        return
    if not (
        1 <= rule.month <= 12
        and 0 <= rule.day_of_week <= 6
        and 1 <= rule.week <= 5
        and 0 <= rule.hour <= 23
        and 0 <= rule.minute <= 59
    ):
        raise ValueError(f"SYSTEMTIME rule out of range: {rule}")


def decode_timezone_blob(blob_b64: str) -> TimeZoneRules:
    """Decode a base64 TIME_ZONE_INFORMATION blob; raises ValueError on garbage."""
    raw = base64.b64decode(blob_b64, validate=True)
    if len(raw) != 172:
        raise ValueError(f"TimeZone blob is {len(raw)} bytes, expected 172")
    return TimeZoneRules(
        bias=struct.unpack_from("<l", raw, 0)[0],
        standard_date=_rule(raw, 68),
        standard_bias=struct.unpack_from("<l", raw, 84)[0],
        daylight_date=_rule(raw, 152),
        daylight_bias=struct.unpack_from("<l", raw, 168)[0],
    )


def _nth_weekday(year: int, month: int, day_of_week: int, week: int) -> int:
    """Day-of-month of the nth (or last, week=5) Windows weekday in a month."""
    first_dow = (datetime(year, month, 1).weekday() + 1) % 7  # -> Win Sun=0..Sat=6
    day = 1 + (day_of_week - first_dow) % 7 + (week - 1) * 7
    days_in_month = _calendar.monthrange(year, month)[1]
    while day > days_in_month:  # week 5 = last occurrence; also guards short months
        day -= 7
    return day


def _transition_utc(rule: TransitionRule, year: int, from_offset_minutes: int) -> datetime:
    """UTC instant of a transition in ``year`` (rule wall time is pre-transition)."""
    day = _nth_weekday(year, rule.month, rule.day_of_week, rule.week)
    local = datetime(year, rule.month, day, rule.hour, rule.minute)
    return local + timedelta(minutes=from_offset_minutes)  # UTC = local + bias


def _in_dst(rules: TimeZoneRules, utc: datetime) -> bool:
    """Whether ``utc`` (naive UTC) falls inside the recurring DST window."""
    std_total = rules.bias + rules.standard_bias
    dst_total = rules.bias + rules.daylight_bias
    year = utc.year
    if is_year_start_rule(rules.daylight_date):  # DST was already running on 1 January
        dst_start = datetime(year, 1, 1)
    else:
        dst_start = _transition_utc(rules.daylight_date, year, std_total)
    if is_year_end_rule(rules.standard_date):  # DST runs on to the end of the year
        dst_end = datetime(year + 1, 1, 1) if year < 9999 else datetime.max
    else:
        dst_end = _transition_utc(rules.standard_date, year, dst_total)
    if dst_start <= dst_end:  # northern hemisphere: DST within the calendar year
        return dst_start <= utc < dst_end
    return utc >= dst_start or utc < dst_end  # southern: DST spans New Year


def utc_offset_minutes(rules: TimeZoneRules, utc: datetime) -> int:
    """The local-minus-UTC offset (minutes) in effect at a naive-UTC instant."""
    if rules.has_dst and _in_dst(rules, utc):
        return -(rules.bias + rules.daylight_bias)
    return -(rules.bias + rules.standard_bias)


def parse_compact(value: str) -> datetime:
    """Parse a compact dateTime, tolerating a fractional-seconds suffix."""
    text = value.rstrip("Z")
    if "." in text:  # e.g. 20260713T140000.000 — punctuated/millis EAS variants
        text = text.split(".", 1)[0]
    return datetime.strptime(text, "%Y%m%dT%H%M%S")


def local_compact(utc_compact: str, rules: TimeZoneRules) -> str:
    """Convert a compact UTC dateTime (yyyyMMddTHHmmssZ) to local wall time (no Z)."""
    utc = parse_compact(utc_compact)
    try:
        local = utc + timedelta(minutes=utc_offset_minutes(rules, utc))
    except OverflowError as exc:  # the zone's offset pushes it past year 1 / 9999
        raise ValueError(f"{utc_compact!r} has no local time in this zone: out of range") from exc
    return timefmt.strftime(local, "%Y%m%dT%H%M%S")


def _local_in_dst(rules: TimeZoneRules, local: datetime) -> bool:
    """Classify a local wall time against the rules (Windows TZI convention).

    The transition rules are themselves local wall times (each in its pre-transition frame),
    so two stretches of local time are special, and both are read the way RFC 5545 section
    3.3.5 (and iOS, Outlook and ``zoneinfo``) read them:

    * the REPEATED hour at the end of DST (``[standard_date - shift, standard_date)``) happens
      twice -- it is the FIRST occurrence, daylight time;
    * the MISSING hour at the start of DST (``[daylight_date, daylight_date + shift)``) never
      happens -- it takes the offset in effect BEFORE the gap, standard time, so a time in the
      gap lands ``shift`` after the gap's edge in UTC terms, not before it.

    ``shift`` is the size of the clock change (60 minutes for nearly every zone).
    """
    y = local.year
    dl, sd = rules.daylight_date, rules.standard_date
    shift = max((rules.bias + rules.standard_bias) - (rules.bias + rules.daylight_bias), 0)
    if is_year_start_rule(dl):  # DST was running before the year began: no missing hour
        dst_start = datetime(y, 1, 1)
        shift = 0
    else:
        dst_start = datetime(
            y, dl.month, _nth_weekday(y, dl.month, dl.day_of_week, dl.week), dl.hour, dl.minute
        )
    if is_year_end_rule(sd):  # DST runs on to the end of the year
        dst_end = datetime(y + 1, 1, 1) if y < 9999 else datetime.max
    else:
        dst_end = datetime(
            y, sd.month, _nth_weekday(y, sd.month, sd.day_of_week, sd.week), sd.hour, sd.minute
        )
    first_real = dst_start + timedelta(minutes=shift)  # the first local time DST really has
    if dst_start <= dst_end:  # northern hemisphere
        return first_real <= local < dst_end
    return local >= first_real or local < dst_end  # southern: spans New Year


def utc_from_local(local_compact_str: str, rules: TimeZoneRules) -> str:
    """Convert a local wall time (yyyyMMddTHHmmss, no Z) to compact UTC.

    The inverse of :func:`local_compact`, used when an inbound invite carries
    ``DTSTART;TZID=...`` referencing a VTIMEZONE rather than an IANA zone.
    """
    local = parse_compact(local_compact_str)
    if rules.has_dst and _local_in_dst(rules, local):
        total = rules.bias + rules.daylight_bias
    else:
        total = rules.bias + rules.standard_bias
    try:
        return timefmt.strftime(local + timedelta(minutes=total), "%Y%m%dT%H%M%SZ")
    except OverflowError as exc:  # the zone's offset pushes it past year 1 / 9999
        raise ValueError(
            f"{local_compact_str!r} has no UTC instant in this zone: out of range"
        ) from exc


def rules_from_offsets(
    std_offset_minutes: int,
    dst_offset_minutes: int | None = None,
    standard_date: TransitionRule | None = None,
    daylight_date: TransitionRule | None = None,
) -> TimeZoneRules:
    """Build rules from local-minus-UTC offsets (the VTIMEZONE convention).

    ``std_offset_minutes`` is TZOFFSETTO of STANDARD (e.g. -300 for ``-0500``);
    a DST zone supplies the DAYLIGHT offset and both transition rules.
    """
    no_rule = TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0)
    if dst_offset_minutes is None or standard_date is None or daylight_date is None:
        return TimeZoneRules(
            bias=-std_offset_minutes,
            standard_bias=0,
            daylight_bias=0,
            standard_date=no_rule,
            daylight_date=no_rule,
        )
    for rule in (standard_date, daylight_date):
        _validate_rule(rule)
    return TimeZoneRules(
        bias=-std_offset_minutes,
        standard_bias=0,
        daylight_bias=std_offset_minutes - dst_offset_minutes,
        standard_date=standard_date,
        daylight_date=daylight_date,
    )


def _fmt_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    return f"{sign}{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}"


@dataclass(frozen=True, slots=True)
class OffsetChange:
    """One change of a zone's UTC offset: the instant (naive UTC, to the minute) and the offsets
    (local minus UTC, minutes) either side of it."""

    utc: datetime
    before: int
    after: int

    @property
    def local(self) -> datetime:
        """The wall-clock time the change happens at, read in the offset before it (the way a
        Windows ``SYSTEMTIME`` rule and an iCalendar onset say it)."""
        return self.utc + timedelta(minutes=self.before)


def tzid_for(rules: TimeZoneRules) -> str:
    """A stable, param-safe TZID naming the rules (e.g. ``UTC-0500-DST``)."""
    base = f"UTC{_fmt_offset(-(rules.bias + rules.standard_bias))}"
    return f"{base}-DST" if rules.has_dst else base


def _component(
    kind: str, rule: TransitionRule, offset_from: int, offset_to: int, *, edge: bool = False
) -> list[str]:
    """One STANDARD/DAYLIGHT component. ``edge`` marks a year-edge rule (see
    :func:`year_start_rule`): it recurs on the calendar date itself (1 January / 31 December,
    BYMONTHDAY), not on a weekday, so it lands on the edge in every year, not only the year
    whose weekday it was written with."""
    if edge:
        day = 31 if rule.month == 12 else 1
        by = f"BYMONTH={rule.month};BYMONTHDAY={day}"
    else:
        day = _nth_weekday(1970, rule.month, rule.day_of_week, rule.week)
        nth = -1 if rule.week == 5 else rule.week
        by = f"BYMONTH={rule.month};BYDAY={nth}{_WEEKDAYS[rule.day_of_week]}"
    return [
        f"BEGIN:{kind}",
        f"DTSTART:1970{rule.month:02d}{day:02d}T{rule.hour:02d}{rule.minute:02d}00",
        f"TZOFFSETFROM:{_fmt_offset(offset_from)}",
        f"TZOFFSETTO:{_fmt_offset(offset_to)}",
        f"RRULE:FREQ=YEARLY;{by}",
        f"END:{kind}",
    ]


#: The property that says which years a per-year observance holds for (``2026-2027``; the
#: last run has no end year: ``2028-``). Foreign VTIMEZONEs have none, and are read as before.
YEARS_PROPERTY = "X-PYX-YEARS"


def _year_component(
    kind: str,
    rule: TransitionRule,
    offset_from: int,
    offset_to: int,
    first_year: int,
    last_year: int | None,
    *,
    edge: bool,
) -> list[str]:
    """One STANDARD/DAYLIGHT observance for the years ``first_year``..``last_year`` (None: on).

    DTSTART is the onset of the first year; a run of more than one year recurs yearly with an
    UNTIL at the last year's onset (in UTC, RFC 5545 section 3.8.5.3), the last run without
    one. A single year is the one onset and nothing more.
    """
    if edge:
        day = 31 if rule.month == 12 else 1
        by = f"BYMONTH={rule.month};BYMONTHDAY={day}"
    else:
        day = _nth_weekday(first_year, rule.month, rule.day_of_week, rule.week)
        nth = -1 if rule.week == 5 else rule.week
        by = f"BYMONTH={rule.month};BYDAY={nth}{_WEEKDAYS[rule.day_of_week]}"
    lines = [
        f"BEGIN:{kind}",
        f"DTSTART:{first_year:04d}{rule.month:02d}{day:02d}T{rule.hour:02d}{rule.minute:02d}00",
        f"TZOFFSETFROM:{_fmt_offset(offset_from)}",
        f"TZOFFSETTO:{_fmt_offset(offset_to)}",
    ]
    if last_year is None or last_year > first_year:
        rrule = f"RRULE:FREQ=YEARLY;{by}"
        if last_year is not None:
            last_day = (
                (31 if rule.month == 12 else 1)
                if edge
                else _nth_weekday(last_year, rule.month, rule.day_of_week, rule.week)
            )
            onset = datetime(last_year, rule.month, last_day, rule.hour, rule.minute)
            rrule += f";UNTIL={(onset - timedelta(minutes=offset_from)):%Y%m%dT%H%M%S}Z"
        lines.append(rrule)
    lines += [f"{YEARS_PROPERTY}:{first_year}-{'' if last_year is None else last_year}"]
    lines.append(f"END:{kind}")
    return lines


def _exact_year_components(
    year: int, rules: TimeZoneRules, changes: Sequence[OffsetChange]
) -> list[str]:
    """The observances of a year that no annual rule can say: every change of the offset is an
    onset, the ones that go from and to the same offsets sharing an observance (its DTSTART the
    first onset, an RDATE each of the others), as RFC 5545 section 3.8.5.2 has it.

    An observance is STANDARD when it goes to the standard offset of the year's annual rule
    (``rules``: what the EAS blob says) and DAYLIGHT otherwise; the kind changes nothing about
    when the clocks change, and is the one :func:`~pyexchangeserver.content.imip._rules_of_year`
    reads the year's annual rule back with (its first onset of each kind).
    """
    standard_offset = -(rules.bias + rules.standard_bias)
    observances: dict[tuple[str, int, int], list[datetime]] = {}
    for change in changes:
        kind = "STANDARD" if change.after == standard_offset else "DAYLIGHT"
        observances.setdefault((kind, change.before, change.after), []).append(change.local)
    lines: list[str] = []
    for (kind, offset_from, offset_to), onsets in observances.items():
        lines += [
            f"BEGIN:{kind}",
            f"DTSTART:{onsets[0]:%Y%m%dT%H%M%S}",
            f"TZOFFSETFROM:{_fmt_offset(offset_from)}",
            f"TZOFFSETTO:{_fmt_offset(offset_to)}",
        ]
        if len(onsets) > 1:
            lines.append("RDATE:" + ",".join(f"{onset:%Y%m%dT%H%M%S}" for onset in onsets[1:]))
        lines += [f"{YEARS_PROPERTY}:{year}-{year}", f"END:{kind}"]
    return lines


def _year_components(
    runs: Sequence[tuple[int, TimeZoneRules]],
    changes: Mapping[int, Sequence[OffsetChange]] = {},  # noqa: B006 - read only
) -> list[str]:
    """The observances of a zone whose rules change between years: ``runs`` is
    ``((first_year, rules), ...)`` (:func:`~pyexchangeserver.content.calzone.year_runs`).

    A year's observance is its actual onsets. A year the DST only starts in (or only ends in) has
    just that onset: the clocks stay where it left them, which is what iCalendar says, and what
    :func:`~pyexchangeserver.content.imip._rules_from_vtimezone` reads back as the year-edge rule
    (:func:`year_start_rule`, :func:`year_end_rule`) -- the edge is the absence of an onset.
    """
    lines: list[str] = []
    for index, (first, rules) in enumerate(runs):
        last = runs[index + 1][0] - 1 if index + 1 < len(runs) else None
        if changes.get(first):
            lines += _exact_year_components(first, rules, changes[first])
            continue
        std_offset = -(rules.bias + rules.standard_bias)
        if not rules.has_dst:
            lines += [
                "BEGIN:STANDARD",
                f"DTSTART:{first:04d}0101T000000",
                f"TZOFFSETFROM:{_fmt_offset(std_offset)}",
                f"TZOFFSETTO:{_fmt_offset(std_offset)}",
                f"{YEARS_PROPERTY}:{first}-{'' if last is None else last}",
                "END:STANDARD",
            ]
            continue
        dst_offset = -(rules.bias + rules.daylight_bias)
        for kind, rule, offset_from, offset_to, edge in (
            (
                "STANDARD",
                rules.standard_date,
                dst_offset,
                std_offset,
                is_year_end_rule(rules.standard_date),
            ),
            (
                "DAYLIGHT",
                rules.daylight_date,
                std_offset,
                dst_offset,
                is_year_start_rule(rules.daylight_date),
            ),
        ):
            if edge and last is not None:
                continue  # no onset in these years: the clocks stay as the other change left them
            lines += _year_component(kind, rule, offset_from, offset_to, first, last, edge=edge)
    return lines


def build_vtimezone(
    rules: TimeZoneRules,
    tzid: str,
    runs: Sequence[tuple[int, TimeZoneRules]] | None = None,
    changes: Mapping[int, Sequence[OffsetChange]] | None = None,
) -> list[str]:
    """Build VTIMEZONE content lines for the rules ([MS-OXCICAL] 2.1.3.1.1.19).

    ``runs`` (from :func:`~pyexchangeserver.content.calzone.year_runs`) is given for a zone whose
    rules change between years: the VTIMEZONE then says the rules of each run of years, from the
    first on. Without it the zone's one annual ``rules`` are written, as they always were.

    ``changes`` (from :func:`~pyexchangeserver.content.calzone.year_changes`) names the years of
    ``runs`` that one annual rule cannot say: such a year is written as its own onsets, with
    ``RDATE`` s (:func:`_exact_year_components`).
    """
    std_offset = -(rules.bias + rules.standard_bias)
    lines = ["BEGIN:VTIMEZONE", f"TZID:{tzid}"]
    if runs:
        lines += _year_components(runs, changes or {})
    elif not rules.has_dst:
        lines += [
            "BEGIN:STANDARD",
            "DTSTART:19700101T000000",
            f"TZOFFSETFROM:{_fmt_offset(std_offset)}",
            f"TZOFFSETTO:{_fmt_offset(std_offset)}",
            "END:STANDARD",
        ]
    else:
        dst_offset = -(rules.bias + rules.daylight_bias)
        # A year-edge date marks a transition that happens outside this year (see
        # year_start_rule): iCalendar has no one-year rule, so it is written as the
        # recurring 1 January 00:00 / 31 December 23:59 change it stands for. That is exact
        # for the year the rules were built for, apart from the last minute of 31 December
        # (standard time); neighbouring years are what a recurring VTIMEZONE cannot say, which
        # is why a zone whose rules change between years is spelled with ``runs`` instead.
        lines += _component(
            "STANDARD",
            rules.standard_date,
            dst_offset,
            std_offset,
            edge=is_year_end_rule(rules.standard_date),
        )
        lines += _component(
            "DAYLIGHT",
            rules.daylight_date,
            std_offset,
            dst_offset,
            edge=is_year_start_rule(rules.daylight_date),
        )
    lines.append("END:VTIMEZONE")
    return lines
