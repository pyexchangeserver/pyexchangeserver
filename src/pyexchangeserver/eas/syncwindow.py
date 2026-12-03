"""The FilterType sync window of the Calendar and Tasks collections ([MS-ASCMD] 2.2.3.68.2).

Email's window is a floor on the date a message was received, applied in SQL
(:func:`.commands.base.filter_cutoff`, ``sync_folder_items(min_date_received=...)``). A Calendar
or Tasks window is a floor on something a query cannot see:

* **Calendar** (FilterType 4 two weeks, 5 one month, 6 three months, 7 six months): "Calendar
  items that are in the future or that have recurrence but no end date are sent to the client
  regardless of the FilterType element value. Calendar items that fall between the FilterType
  element value and the present time are returned" -- an appointment that ended two weeks ago is
  returned at 5. So an appointment is IN the window while it has not ended before the window's
  start: its :func:`~pyexchangeserver.occurrences.ends_at` (the end of its last occurrence, never
  for a series without an end) is at or after the cutoff.
* **Tasks** (FilterType 8, "Filter by incomplete tasks"): a completed task is out of the window,
  whatever its dates.

Both fit the one engine email already has -- the window cursor and the SoftDelete / widened-window
backfill boundary engine in :mod:`.commands.sync` -- once an item's place in the window is a
single instant, its **horizon**: the window holds the items whose horizon is at or after its
cutoff, and an item whose horizon is None is never out of it. An appointment's horizon is when it
ends; a task's is a fixed instant in 1970 when it is complete (so it is above the cutoff of every
"all tasks" state and below the one of "incomplete only") and None while it is not.

This module is pure: it knows items and instants, not sessions or sync keys.
"""

from __future__ import annotations

import calendar
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..occurrences import ends_at
from ..store import Item
from ..taskstate import COMPLETE_KEY

logger = logging.getLogger(__name__)

#: The FilterType values [MS-ASCMD] 2.2.3.68.2 (Sync) and 2.2.3.68.1 (GetItemEstimate) allow per
#: folder class; 0 (no filter) is in every set. A class absent here (contacts, notes) has no
#: window and ignores the element.
FILTER_DOMAIN: dict[str, frozenset[int]] = {
    "IPF.Note": frozenset({0, 1, 2, 3, 4, 5}),
    "IPF.Appointment": frozenset({0, 4, 5, 6, 7}),
    "IPF.Task": frozenset({0, 8}),
}

#: Calendar FilterType -> how far back the window starts: ``("days", n)`` or ``("months", n)``.
_CALENDAR_BACK = {4: ("days", 14), 5: ("months", 1), 6: ("months", 3), 7: ("months", 6)}

#: The horizon of a completed task, and the cutoff of "incomplete tasks only" just above it.
COMPLETED_HORIZON = datetime(1970, 1, 2, tzinfo=UTC)
INCOMPLETE_ONLY_CUTOFF = datetime(1970, 1, 3, tzinfo=UTC)


def filter_in_domain(folder_class: str, filter_type: int) -> bool:
    """Whether ``filter_type`` is one the spec allows for a folder of this class. A class with no
    table (contacts, notes) ignores the element, so any value is in its domain."""
    allowed = FILTER_DOMAIN.get(folder_class)
    return allowed is None or filter_type in allowed


def _months_back(moment: datetime, months: int) -> datetime:
    """``moment`` ``months`` calendar months earlier (the day clamped to the month's length)."""
    index = moment.year * 12 + moment.month - 1 - months
    year, month = index // 12, index % 12 + 1
    return moment.replace(
        year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1])
    )


def calendar_cutoff(filter_type: int, now: datetime) -> datetime | None:
    """The start of a Calendar window, floored to UTC midnight like email's ("the start time of
    the time window is determined by subtracting the period of time represented by the value of
    the FilterType element from the current time", 2.2.3.68.2); None for 0 and for a value the
    spec gives calendars no window for (1-3, 8)."""
    back = _CALENDAR_BACK.get(filter_type)
    if back is None:
        return None
    unit, amount = back
    start = now - timedelta(days=amount) if unit == "days" else _months_back(now, amount)
    return start.replace(hour=0, minute=0, second=0, microsecond=0)


def _guarded(horizon: Callable[[Item], datetime | None]) -> Callable[[Item], datetime | None]:
    """``horizon`` that cannot take a Sync down: an item whose horizon cannot be worked out is
    never out of the window (None) -- an appointment is hidden only on evidence -- and a horizon
    without a zone is read as UTC."""

    def read(item: Item) -> datetime | None:
        try:
            moment = horizon(item)
        except Exception:  # noqa: BLE001 - one unreadable item must not fail the whole collection
            logger.warning("sync window: item %s has no usable horizon; kept", item.mid)
            return None
        return (
            moment.replace(tzinfo=UTC) if moment is not None and moment.tzinfo is None else moment
        )

    return read


def _is_complete(item: Item) -> bool:
    return any(p.prop_key == COMPLETE_KEY and p.value_text == "1" for p in item.properties)


def task_horizon(item: Item) -> datetime | None:
    """A task's horizon: :data:`COMPLETED_HORIZON` once complete, None while it is open."""
    return COMPLETED_HORIZON if _is_complete(item) else None


@dataclass(frozen=True, slots=True)
class PimWindow:
    """One Calendar or Tasks collection's window for one Sync: where it starts (None = no filter
    right now) and how an item's horizon is read. ``horizon`` is present even without a cutoff:
    the boundary engine needs it to re-admit what a window that was just switched off had hidden."""

    cutoff: datetime | None
    horizon: Callable[[Item], datetime | None]

    def member(self, item: Item) -> bool:
        """Whether ``item`` is in the window (always, when there is none)."""
        if self.cutoff is None:
            return True
        horizon = self.horizon(item)
        return horizon is None or horizon >= self.cutoff


def pim_window(folder_class: str, filter_type: int, now: datetime) -> PimWindow | None:
    """The window a Calendar (``IPF.Appointment``) or Tasks (``IPF.Task``) collection syncs under
    at ``filter_type``, or None for a class that has none. A FilterType the spec gives the class no
    window for (calendar 1-3 and 8, tasks 1-7) is no window -- every item."""
    if folder_class == "IPF.Appointment":
        return PimWindow(calendar_cutoff(filter_type, now), _guarded(ends_at))
    if folder_class == "IPF.Task":
        return PimWindow(
            INCOMPLETE_ONLY_CUTOFF if filter_type == 8 else None, _guarded(task_horizon)
        )
    return None
