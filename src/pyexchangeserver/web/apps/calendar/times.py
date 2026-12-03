"""Time arithmetic of the Calendar app: the viewer's zone, an event's own zone, floating days.

Three kinds of "when" meet here, and they never mix:

* a TIMED event is two UTC instants (compact ``YYYYMMDDTHHMMSSZ``) plus the zone it was made in
  (``eas:Calendar:Timezone``, a Windows TIME_ZONE_INFORMATION blob). Its wall-clock times are
  read in THAT zone (:func:`local_wall`), and shown in the viewer's zone (a ``ZoneInfo``);
* an ALL-DAY event is a date range (``content.allday``): ``YYYYMMDDT000000Z`` for the first day
  and for the midnight after the last day. The ``Z`` is a spelling, not a zone, so an all-day
  event is never moved by the viewer's zone;
* the viewer's day is the interval between two local midnights (:func:`local_day_bounds`).

A local time typed into a form is turned into an instant with the shared zone rules
(``content.calzone.local_to_utc_compact``). A time that does not exist (the hour the clocks
skip) is read as the offset in force BEFORE the gap, i.e. it lands one hour later on the clock;
a time that happens twice (the hour the clocks repeat) is read as the first occurrence, daylight
time. :func:`resolve_local` reports which of the two happened so the form can say so.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ....content import allday, timefmt
from ....content.calzone import (
    CalendarZone,
    iana_for_windows_name,
    iana_for_zone,
    identify,
    local_to_utc_compact,
    utc_to_local_compact,
    zone_for_iana,
    zone_from_blob,
    zone_offset_minutes,
)
from ....content.recurrence import parse_instant

COMPACT = "%Y%m%dT%H%M%SZ"
LOCAL_COMPACT = "%Y%m%dT%H%M%S"

#: The years the web calendar reads and writes. The ends of ``datetime`` (years 1 and 9999) are
#: not usable: a zone offset moves an instant past them (``OverflowError``), and anyone can mail
#: an invitation at either edge. Pages, forms and drags stay inside these days; a stored event
#: that reaches beyond them is drawn clipped to them and cannot be changed here.
FIRST_DAY = date(1000, 1, 1)
LAST_DAY = date(9000, 12, 31)
FIRST_INSTANT = datetime(FIRST_DAY.year, 1, 1, tzinfo=UTC)
LAST_INSTANT = datetime(LAST_DAY.year, 12, 31, tzinfo=UTC)


def clamp_day(day: date) -> date:
    """``day`` kept inside :data:`FIRST_DAY` .. :data:`LAST_DAY`."""
    return min(max(day, FIRST_DAY), LAST_DAY)


def day_in_range(day: date) -> bool:
    return FIRST_DAY <= day <= LAST_DAY


def instant_in_range(moment: datetime | None) -> datetime | None:
    """``moment`` when the calendar can place it, else ``None`` (unknown)."""
    if moment is None or not FIRST_INSTANT <= moment <= LAST_INSTANT:
        return None
    return moment


def clip_instant(moment: datetime) -> datetime:
    """``moment`` kept inside :data:`FIRST_INSTANT` .. :data:`LAST_INSTANT`."""
    return min(max(moment, FIRST_INSTANT), LAST_INSTANT)


def compact_utc(moment: datetime) -> str:
    """The stored form of an instant: ``20261026T090000Z`` (naive datetimes count as UTC)."""
    utc = moment.astimezone(UTC) if moment.tzinfo is not None else moment
    return timefmt.strftime(utc, COMPACT)


def floating_text(day: date) -> str:
    """The stored form of an all-day date: ``20261026T000000Z``."""
    return allday.floating_of(datetime(day.year, day.month, day.day))


def day_of_floating(text: str | None) -> date | None:
    """The calendar day a stored all-day value names, or ``None`` for something unreadable."""
    parsed = parse_instant(text)
    return parsed.date() if parsed is not None else None


def local_day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The UTC instants of the viewer's midnight starting ``day`` and the next one."""
    first = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
    after = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)
    return first, after


def stored_zone(blob: str | None) -> CalendarZone | None:
    """The zone a stored ``Timezone`` blob describes; ``None`` when there is none (UTC)."""
    return zone_from_blob(blob) if blob else None


def zone_iana(zone: CalendarZone | None, year: int) -> str | None:
    """The IANA name of an event's zone: ``None`` for no zone at all, ``"UTC"`` for plain UTC,
    ``None`` as well for a zone this server cannot name (a custom client zone)."""
    if zone is None:
        return None
    if zone.rules.is_utc and (not zone.name or zone.name in {"UTC", "Etc/UTC"}):
        return "UTC"
    named = iana_for_zone(zone)
    if named is not None:
        return named
    return iana_for_windows_name(identify(zone, year).id)


def zone_for_form(name: str, year: int) -> CalendarZone | None:
    """The zone of an IANA name typed or picked in the form (``None`` when unknown)."""
    return zone_for_iana(name, year) if name else None


def local_wall(moment: datetime, zone: CalendarZone | None) -> datetime:
    """The wall-clock time (naive) of a UTC instant in an event's own zone."""
    if zone is None or zone.rules.is_utc:
        return moment.astimezone(UTC).replace(tzinfo=None)
    return datetime.strptime(utc_to_local_compact(compact_utc(moment), zone), LOCAL_COMPACT)


@dataclass(frozen=True, slots=True)
class Resolved:
    """A wall-clock time read in a zone: the instant, and what the clock change did to it."""

    instant: datetime
    #: The time the clock shows at that instant (differs from what was asked in a gap).
    shown: datetime
    gap: bool
    overlap: bool


def resolve_local(wall: datetime, zone: CalendarZone | None) -> Resolved:
    """The UTC instant of ``wall`` (naive) in ``zone``, by the shared rule (module docstring)."""
    if zone is None or zone.rules.is_utc:
        return Resolved(wall.replace(tzinfo=UTC), wall, False, False)
    text = local_to_utc_compact(timefmt.strftime(wall, LOCAL_COMPACT), zone)
    instant = parse_instant(text)
    if instant is None:  # the shared converter always answers a compact instant
        raise ValueError(f"no instant for {wall!r}")
    shown = local_wall(instant, zone)
    gap = shown != wall
    overlap = False
    rules = zone.rules
    if rules.has_dst and not gap:
        std_total = rules.bias + rules.standard_bias
        dst_total = rules.bias + rules.daylight_bias
        consistent = [
            total
            for total in {std_total, dst_total}
            if zone_offset_minutes(zone, wall + timedelta(minutes=total)) == -total
        ]
        overlap = len(consistent) > 1
    return Resolved(instant, shown, gap, overlap)


def zone_year(start_text: str | None) -> int:
    """The year whose rules a zone is built under: the event's own year."""
    parsed = parse_instant(start_text)
    return parsed.year if parsed is not None else datetime.now(UTC).year
