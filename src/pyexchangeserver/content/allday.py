"""All-day events: the floating-date model.

An all-day event is a DATE RANGE, not a pair of instants. Every protocol states it differently, so
the server stores it once, in the form no zone can shift, and each protocol writes and reads it in
its own way:

* **Stored** -- ``eas:Calendar:StartTime`` / ``EndTime`` hold ``YYYYMMDDT000000Z``: the first day
  and the midnight AFTER the last day (an exclusive end, as every protocol has it). The ``Z`` is a
  spelling, not a zone: ``20261022T000000Z`` is "22 October", whoever reads it where. Alongside
  them ``eas:Calendar:Timezone`` keeps the zone the client GAVE, when it gave one (an EWS
  ``StartTimeZone``, a ``TimeZoneContext`` header, a timed event that was made all-day): optional,
  and only ever an anchor for protocols that spell a date as an instant. An event nobody named a
  zone for (an iPhone's, an invitation's ``VALUE=DATE``) has none.
* **EWS** spells it as an instant, so it serves the instants of LOCAL midnight in the item's zone
  -- the stored zone, else UTC -- with that zone in ``StartTimeZone`` / ``EndTimeZone``; a London
  22 October is ``2026-10-21T23:00:00Z`` .. ``2026-10-22T23:00:00Z`` in ``GMT Standard Time``, which
  is what the Mac sent. A write is read back the same way: the instants are local midnights in the
  zone the client names (:func:`span_of_instants`).
* **EAS 16.x** follows [MS-ASCAL] 2.2.2.1: the dates carry no time of day, and no ``TimeZone`` is
  sent either way ("a client SHOULD interpret this event to be at the given date(s) regardless of
  the time zone used"), so the stored values go out as they are.
* **iMIP** is ``VALUE=DATE`` ([MS-OXCICAL] 2.1.3.1.1.20.8: an all-day appointment is exported "in
  floating time with the Date format"); an inbound ``VALUE=DATE`` is stored as that date.

Everything here is pure string / datetime arithmetic on the compact (``YYYYMMDDTHHMMSSZ``) form, in
the content layer: it imports neither protocol package.

Rows stored before this model (a Mac's all-day event kept its own local-midnight INSTANTS, such as
``20261021T230000Z`` for 22 October in London, and no zone) are recognised by their time of day:
:func:`floating_span` reads any value that is not a bare midnight as an instant and finds the date
it stands for, so they read sensibly everywhere until ``pyexchange-admin repair-all-day`` rewrites
them.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta

from . import timefmt
from .calzone import (
    CalendarZone,
    local_to_utc_compact,
    utc_to_local_compact,
    zone_for_name,
    zone_from_blob,
)

_COMPACT = "%Y%m%dT%H%M%SZ"
_FLOATING = re.compile(r"\d{8}T000000Z")
#: Local midnight is the nearest one to an instant when it is less than half a day away: the same
#: twelve-hour split the birthday / task-date readers use (:func:`..ews.fieldmaps.calendar_date`).
_HALF_DAY = time(12, 0)


#: The store key of the IANA zone macOS records beside every event it creates (the named string
#: property ``CalendarTimeZone``, ``Europe/London``; ``ews.fieldmaps.APPLE_CALENDAR_TIMEZONE_KEY``
#: is the same string, built the way the EWS write path builds it, and a test pins them equal).
APPLE_ZONE_KEY = "ews:xprop:|A7B529B5-4B75-47A7-A24F-20743D6C55CD||CalendarTimeZone|"


def anchor_zone(blob: str | None, mac_zone: str | None, year: int) -> CalendarZone | None:
    """The zone an all-day item's dates are turned into instants in: the zone it stores, else the
    one the Mac recorded for it (:data:`APPLE_ZONE_KEY`), else None (UTC).

    The second is for an all-day event a Mac made before the date model, which kept its
    local-midnight instants and dropped the zone; it is the zone that client GAVE, and reading it
    keeps such an event on the instants it always had. A recorded zone that is plain UTC (or no
    zone we know) is no zone.
    """
    if blob:
        return zone_from_blob(blob)
    key = (mac_zone or "").strip()
    zone = zone_for_name(key, year) if key else None
    return zone if zone is not None and not zone.rules.is_utc else None


def is_floating(compact: str | None) -> bool:
    """Whether a stored time is the bare midnight an all-day date is kept as."""
    return compact is not None and _FLOATING.fullmatch(compact) is not None


def floating_of(day: datetime) -> str:
    """The stored form (``YYYYMMDDT000000Z``) of a calendar day."""
    return timefmt.strftime(day, "%Y%m%dT000000Z")


def _parse(compact: str | None) -> datetime | None:
    value = (compact or "").strip()
    for fmt in (_COMPACT, "%Y%m%dT%H%M%S", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _utc_rules(zone: CalendarZone | None) -> bool:
    """Whether instants and local clock time are the same thing in ``zone`` (None is UTC)."""
    return zone is None or zone.rules.is_utc


def local_clock(instant: str, zone: CalendarZone | None) -> datetime | None:
    """The wall-clock time (naive) a UTC ``instant`` reads as in ``zone``; None if it is no
    instant or the zone cannot place it on the calendar."""
    parsed = _parse(instant)
    if parsed is None:
        return None
    if _utc_rules(zone):
        return parsed
    assert zone is not None
    try:
        local = utc_to_local_compact(timefmt.strftime(parsed, _COMPACT), zone)
        return datetime.strptime(local, "%Y%m%dT%H%M%S")
    except ValueError:
        return None


def to_instant(floating: str, zone: CalendarZone | None) -> str:
    """The UTC instant (compact) of the start of the stored date ``floating`` in ``zone``: its
    local midnight. A date with no zone is its own UTC midnight; one the zone cannot place (the
    very edge of the calendar) is served as it is stored. A value that is NOT a bare midnight is
    an instant already (a row from before the date model, a legacy series' stepped occurrence):
    it is never moved."""
    if _utc_rules(zone) or not is_floating(floating):
        return floating
    assert zone is not None
    try:
        return local_to_utc_compact(f"{floating[:8]}T000000", zone)
    except ValueError:
        return floating


def to_instants(start: str, end: str, zone: CalendarZone | None) -> tuple[str, str]:
    """:func:`to_instant` for both ends of a stored date range."""
    return to_instant(start, zone), to_instant(end, zone)


def day_of_instant(instant: str, zone: CalendarZone | None) -> datetime | None:
    """The calendar day an instant is the (local) midnight of: the NEAREST local midnight's date.

    A client that names its zone sends exactly local midnight, which is that day at any reading.
    One that does not (a write to an event with no zone, a row from before this model) sends
    the instant of ITS local midnight, which is read in the zone we have -- UTC if none: the nearest
    midnight is the right day for every offset under twelve hours either side, and an instant at
    exactly midnight in the zone is unaffected. (Zones twelve hours or more east of UTC cannot be
    told apart from the day before without the zone; they are why a client SHOULD name its zone.)
    Returns midnight of that day as a naive datetime, or None for something that is no instant.
    At the very end of the calendar (the afternoon of 9999-12-31, a sender's "forever") there is
    no next midnight: the last day stands.
    """
    local = local_clock(instant, zone)
    if local is None:
        return None
    day = datetime(local.year, local.month, local.day)
    return day if local.time() < _HALF_DAY else _day_after(day)


def _day_after(day: datetime) -> datetime:
    """Midnight of the day after ``day`` (a midnight). The calendar's last day, 9999-12-31 (a
    sender's "forever"), has none: it stands, and an all-day event on it has no length."""
    try:
        return day + timedelta(days=1)
    except OverflowError:
        return day


def span_of_instants(start: str, end: str, zone: CalendarZone | None) -> tuple[str, str]:
    """The stored date range of an all-day event a client wrote as INSTANTS (an EWS ``Start`` /
    ``End``, or an EAS value that is not a bare midnight): each end is the nearest local midnight
    in ``zone``, and an end that is not after the start makes a one-day event.

    A value that is no instant is returned as given (the writer's own validation refuses it).
    """
    first, last = day_of_instant(start, zone), day_of_instant(end, zone)
    if first is None or last is None:
        return start, end
    if last <= first:
        last = _day_after(first)
    return floating_of(first), floating_of(last)


def covering_span(start: str, end: str, zone: CalendarZone | None) -> tuple[str, str]:
    """The days an event with a time of day occupies, as a stored date range: the day it starts on
    through the day it ends on (a partial last day counts). What turning a timed event into an
    all-day one without giving new times makes of it ([MS-OXOCAL]: an all-day appointment spans
    whole days)."""
    first, last = local_clock(start, zone), local_clock(end, zone)
    if first is None or last is None:
        return start, end
    first_day = datetime(first.year, first.month, first.day)
    last_day = datetime(last.year, last.month, last.day)
    if last.time() != time(0, 0) or last_day <= first_day:
        last_day = _day_after(last_day)  # the midnight after the last day it touches
    return floating_of(first_day), floating_of(last_day)


def floating_span(start: str, end: str, zone: CalendarZone | None) -> tuple[str, str]:
    """The stored date range an all-day item's ``StartTime`` / ``EndTime`` stand for: values that
    are bare midnights are the dates themselves, anything else is a legacy local-midnight instant
    (:func:`span_of_instants`)."""
    if is_floating(start) and is_floating(end):
        return start, end
    if is_floating(start) and not end:
        return start, floating_of(_next_day(start))
    return span_of_instants(start, end or start, zone)


def settled_end(start: str, end: str | None) -> str:
    """The end of a stored all-day range: ``end`` when it is after ``start``, else the midnight
    after it (an all-day event lasts at least its own day; both protocols' validators and every
    client assume it)."""
    first, last = _parse(start), _parse(end)
    if first is not None and (last is None or last <= first):
        return floating_of(_day_after(datetime(first.year, first.month, first.day)))
    return end or start


def _next_day(floating: str) -> datetime:
    parsed = _parse(floating) or datetime.now(UTC).replace(tzinfo=None)
    return _day_after(datetime(parsed.year, parsed.month, parsed.day))
