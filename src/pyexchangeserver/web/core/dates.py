"""Dates and times as iCloud shows them, in the user's zone (``prefs.user_zone`` /
``sessions.request_zone``). Every app formats through here, so a message list, an event and a
note all agree.

* :func:`list_date` -- a list row: today ``3:33 PM`` (``15:33`` with the 24-hour clock),
  yesterday ``Yesterday``, the last six days before that the weekday name (``Monday``), anything
  older (or in the future) the date: ``13/10/2026`` when the zone is a ``Europe/`` one, else
  ``10/13/2026``. (A fixed rule, not full locale support: the owner's two locales.)
* :func:`long_date` -- ``Oct 13, 2026 at 3:33 PM``.

"Today" and "yesterday" are calendar days in the user's zone, so a daylight-saving change never
moves a time to the wrong day. A naive ``datetime`` is taken as UTC (the store only returns aware
ones). Names are English and spelled out here, not taken from the process locale.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

#: Days back (inclusive) that are shown as a weekday name.
WEEKDAY_WINDOW_DAYS = 6


def _local(when: datetime, zone: ZoneInfo) -> datetime:
    return (
        when.replace(tzinfo=UTC).astimezone(zone) if when.tzinfo is None else when.astimezone(zone)
    )


def clock_time(when: datetime, zone: ZoneInfo, clock: str = "12") -> str:
    """The time of day: ``3:33 PM`` or, for ``clock == "24"``, ``15:33``."""
    local = _local(when, zone)
    if clock == "24":
        return f"{local.hour:02d}:{local.minute:02d}"
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def short_date(when: datetime, zone: ZoneInfo) -> str:
    """``13/10/2026`` in a ``Europe/`` zone, else ``10/13/2026``."""
    local = _local(when, zone)
    if zone.key is not None and zone.key.startswith("Europe/"):
        return f"{local.day:02d}/{local.month:02d}/{local.year}"
    return f"{local.month:02d}/{local.day:02d}/{local.year}"


def list_date(
    when: datetime, zone: ZoneInfo, *, clock: str = "12", now: datetime | None = None
) -> str:
    """The date of a list row, as the module docstring says (``now`` is for tests)."""
    local = _local(when, zone)
    today = _local(now or datetime.now(UTC), zone).date()
    days_back = (today - local.date()).days
    if days_back == 0:
        return clock_time(when, zone, clock)
    if days_back == 1:
        return "Yesterday"
    if 1 < days_back <= WEEKDAY_WINDOW_DAYS:
        return WEEKDAYS[local.weekday()]
    return short_date(when, zone)


def long_date(when: datetime, zone: ZoneInfo, *, clock: str = "12") -> str:
    """``Oct 13, 2026 at 3:33 PM``."""
    local = _local(when, zone)
    return f"{MONTHS[local.month - 1]} {local.day}, {local.year} at {clock_time(when, zone, clock)}"
