"""What the calendar shows in a window: appointments, occurrences of series, exceptions.

The web's own version of the EWS ``calendar_view`` ("expanding repeats for a view"):
the same engine (``occurrences.series_of`` and ``content.recurrence.expand``, one engine for
free/busy, EAS and EWS), a different result shape. A recurring master is never a row of its own:
its live occurrences are, each at the times of its edit if it has one, a deleted occurrence not
at all. An appointment whose pattern the server cannot expand reads as the one-off its own times
make it, like free/busy does.

Timed events come back as REAL UTC instants (a series is expanded in the zone it repeats in, the
viewer's zone only comes in when the page is drawn). ALL-DAY events are floating dates: their
``start`` / ``end`` are the UTC midnights of the first day and of the day after the last, whatever
zone the event was anchored in, so the viewer's zone never moves them. A series of all-day events
is expanded over those dates (its anchor zone dropped from the series first).

Expanding is bounded, because anyone can mail the user a series and delivery files a copy of it in
the calendar whatever it says. One request spends at most :data:`EXPANSION_BUDGET` seconds on
series (the cheapest first) and reports the rest as ``skipped``, to be listed instead of drawn;
what it did expand is remembered (:class:`ExpansionCache`, keyed by what the event stores), so the
live refresh and the next click do not do it again. An event the calendar cannot place at all (a
pattern running past the end of the calendar) is ``skipped`` too, never an error.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from ....content import timefmt
from ....meetings import calendar_prop
from ....occurrences import (
    EXPANSIONS,
    ExpansionCache,
    OutOfTimeError,
    Placement,
    floating_span,
    place_in_window,
    series_of,
)
from ....store import Item

__all__ = [
    "EXPANSIONS",
    "EXPANSION_BUDGET",
    "Expansion",
    "ExpansionCache",
    "OutOfTimeError",
    "Placed",
    "expand_window",
    "floating_span",
    "is_all_day",
]

logger = logging.getLogger(__name__)

#: Seconds of series expansion one request may start (a series already under way finishes).
EXPANSION_BUDGET = 1.0


@dataclass(frozen=True, slots=True)
class Placed:
    """One appointment, or one occurrence of a series, inside a window."""

    #: The stored item: the appointment itself, or the MASTER of the series.
    item: Item
    start: datetime
    end: datetime
    all_day: bool
    #: Where the pattern put the occurrence (its InstanceId); ``None`` for a one-off.
    original_start: datetime | None
    #: The stored edit of this occurrence, ``None`` for one nobody changed (or a one-off).
    entry: Mapping[str, object] | None

    @property
    def instance(self) -> str:
        if self.original_start is None:
            return ""
        # The key an exception is stored under: a four-digit year at every end of the calendar
        # (datetime's own %Y prints year 999 as "999", which no one can read back).
        return timefmt.strftime(self.original_start.astimezone(UTC), "%Y%m%dT%H%M%SZ")

    @property
    def first_day(self) -> date:
        return self.start.date()

    @property
    def last_day(self) -> date:
        """The last day an all-day event covers (an event lasts at least its own day)."""
        return max(self.start.date(), (self.end - timedelta(seconds=1)).date())


@dataclass(slots=True)
class Expansion:
    """What :func:`expand_window` found: the rows, and the events it left out."""

    placed: list[Placed] = field(default_factory=list)
    #: Series the request's time ran out for, and events the calendar cannot place.
    skipped: list[Item] = field(default_factory=list)


def is_all_day(item: Item) -> bool:
    return calendar_prop(item, "AllDayEvent") == "1"


def _placed(placement: Placement) -> Placed:
    return Placed(
        placement.item,
        placement.start,
        placement.end,
        placement.all_day,
        placement.original_start,
        placement.entry,
    )


def expand_window(
    items: Iterable[Item],
    timed_window: tuple[datetime, datetime],
    day_window: tuple[date, date],
    *,
    budget: float | None = None,
    cache: ExpansionCache | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Expansion:
    """Every appointment, occurrence and exception of ``items`` in the window, by start.

    ``timed_window`` is the viewer's days as UTC instants; ``day_window`` the same days as dates
    (first day, and the day after the last): all-day events are judged against the dates.
    A row overlaps when it starts before the window ends and ends after it starts.

    Series are expanded cheapest first within ``budget`` seconds (default
    :data:`EXPANSION_BUDGET`); the ones left over come back in :attr:`Expansion.skipped` (see the
    module docstring). The placing itself is :func:`..occurrences.place_in_window`, which EWS
    CalendarView calls too; this adds the web's budget, cache and row shape.
    """
    found = place_in_window(
        items,
        timed_window,
        series=series_of,
        floating_days=day_window,
        budget=EXPANSION_BUDGET if budget is None else budget,
        cache=EXPANSIONS if cache is None else cache,
        clock=clock,
    )
    for failed in found.unplaceable:
        item = failed.item
        if failed.series:
            logger.warning("calendar: cannot place the series of item %s", item.id)
        else:
            logger.warning("calendar: cannot place item %s", item.id)
    result = Expansion([_placed(p) for p in found.placed], found.skipped)
    result.placed.sort(key=lambda row: (row.start, row.end, row.item.mid, row.instance))
    return result
