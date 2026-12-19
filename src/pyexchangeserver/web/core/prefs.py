"""Per-user web preferences (the ``web_pref`` table): typed helpers every app uses.

A preference is a ``(user_id, key)`` row with a text value. Keys are namespaced by app --
``mail.``, ``calendar.``, ``contacts.``, ``reminders.``, ``notes.`` -- plus the shared keys

* ``timezone``   an IANA zone name (default :data:`DEFAULT_TIMEZONE`);
* ``week_start`` ``0`` Sunday ... ``6`` Saturday (default ``0``);
* ``clock``      ``"12"`` or ``"24"`` (default ``"12"``).

The functions take a store ``Session`` and run through ``DbWork`` like every other store function
(``await dbwork.write(set_pref, user_id, key, value, key=...)``). Shared keys are validated on
write (:class:`ValueError`); an invalid stored value reads as the default.

The session gate reads the shared keys once per request with the session itself
(:func:`shared_prefs`, held in ``SessionInfo.prefs``), so a handler or a page needs no database
call to know the user's zone: ``sessions.request_zone`` and ``sessions.request_prefs``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ...content.calzone import zone_for_iana
from ...store import WebPref

KEY_LIMIT = 64
VALUE_LIMIT = 4096

TIMEZONE_KEY: Final = "timezone"
WEEK_START_KEY: Final = "week_start"
CLOCK_KEY: Final = "clock"

DEFAULT_TIMEZONE = "Europe/London"
DEFAULT_WEEK_START = 0
#: The first days of the week the web apps offer: Sunday, Monday and Saturday.
WEEK_START_CHOICES = (0, 1, 6)
DEFAULT_CLOCK = "12"
CLOCKS = ("12", "24")

#: The namespaces apps may use for their own keys (``"mail.reading_pane"``).
APP_PREFIXES = ("mail.", "calendar.", "contacts.", "reminders.", "notes.")
SHARED_KEYS = (TIMEZONE_KEY, WEEK_START_KEY, CLOCK_KEY)


def zone_named(name: str) -> ZoneInfo | None:
    """The zone for an IANA name, or ``None`` when it is unknown (or not a plain IANA key)."""
    if not name or len(name) > KEY_LIMIT or name.startswith("/") or ".." in name:
        return None
    try:
        zone = ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return None
    # The calendar's own resolver must know it too: a zone the Calendar app cannot use is refused.
    return zone if zone_for_iana(name, datetime.now(UTC).year) is not None else None


def _check(key: str, value: str) -> None:
    if not key or len(key) > KEY_LIMIT:
        raise ValueError(f"a preference key is 1 to {KEY_LIMIT} characters")
    if len(value) > VALUE_LIMIT:
        raise ValueError(f"a preference value is at most {VALUE_LIMIT} characters")
    if key == TIMEZONE_KEY and zone_named(value) is None:
        raise ValueError(f"unknown time zone {value!r}")
    if key == WEEK_START_KEY and value not in {str(day) for day in range(7)}:
        raise ValueError("week_start is 0 (Sunday) to 6 (Saturday)")
    if key == CLOCK_KEY and value not in CLOCKS:
        raise ValueError('clock is "12" or "24"')


def week_start_choices(current: int) -> tuple[int, ...]:
    """The first days a form offers: :data:`WEEK_START_CHOICES` and, when another valid day is
    stored, that day too. A form without it would show Sunday and save it over the stored day."""
    return tuple(sorted({*WEEK_START_CHOICES, current}))


def get_prefs(session: Session, user_id: int, prefix: str) -> dict[str, str]:
    """Every preference of the user whose key starts with ``prefix`` (``"mail."``; ``""``: all)."""
    query = select(WebPref.key, WebPref.value).where(WebPref.user_id == user_id)
    if prefix:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(WebPref.key.like(f"{escaped}%", escape="\\"))
    return {row.key: row.value for row in session.execute(query.order_by(WebPref.key))}


def get_pref(session: Session, user_id: int, key: str, default: str) -> str:
    row = session.get(WebPref, (user_id, key))
    return default if row is None else row.value


def set_pref(session: Session, user_id: int, key: str, value: str) -> None:
    """Create or replace one preference. ``ValueError`` for a bad key or value (nothing is
    written); the user must exist (the table's foreign key)."""
    _check(key, value)
    row = session.get(WebPref, (user_id, key))
    if row is None:
        session.add(WebPref(user_id=user_id, key=key, value=value))
    else:
        row.value = value
        row.updated_at = datetime.now(UTC)


def delete_pref(session: Session, user_id: int, key: str) -> None:
    """Remove one preference (it reads as its default again); a missing key is not an error."""
    session.execute(delete(WebPref).where(WebPref.user_id == user_id, WebPref.key == key))


@dataclass(frozen=True, slots=True)
class SharedPrefs:
    """The preferences every app reads: the zone, the clock and the first day of the week."""

    #: The stored zone name, or ``""`` when none is stored (the browser then reports its own).
    timezone: str = ""
    clock: str = DEFAULT_CLOCK
    week_start: int = DEFAULT_WEEK_START

    @property
    def zone(self) -> ZoneInfo:
        return zone_named(self.timezone) or ZoneInfo(DEFAULT_TIMEZONE)


def shared_prefs(session: Session, user_id: int) -> SharedPrefs:
    """The user's shared preferences in one query; anything missing or invalid is the default."""
    stored = get_prefs(session, user_id, "")
    timezone = stored.get(TIMEZONE_KEY, "")
    clock = stored.get(CLOCK_KEY, DEFAULT_CLOCK)
    week_start = stored.get(WEEK_START_KEY, str(DEFAULT_WEEK_START))
    return SharedPrefs(
        timezone=timezone if zone_named(timezone) is not None else "",
        clock=clock if clock in CLOCKS else DEFAULT_CLOCK,
        week_start=int(week_start) if week_start in {str(d) for d in range(7)} else 0,
    )


def user_zone(session: Session, user_id: int) -> ZoneInfo:
    """The user's time zone (Europe/London when none is stored or the stored name is invalid)."""
    return zone_named(get_pref(session, user_id, TIMEZONE_KEY, "")) or ZoneInfo(DEFAULT_TIMEZONE)
