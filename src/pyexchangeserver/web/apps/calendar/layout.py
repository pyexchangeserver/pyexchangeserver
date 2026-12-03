"""Where an event goes in a day column: its start row, its length, and which slice of the width.

A day column is a 15-minute grid of 96 rows (``grid.css``: ``.r-N`` start row, ``.s-N`` length,
``.c-K-N`` slice K of N side by side). Events that overlap in time share a cluster, and each takes
the first free slice of it; a cluster of more than six events puts the rest in the last slice
(``grid.css`` has six). Minutes are WALL CLOCK of the viewer's zone, so a 25-hour day still fits
the 24-hour grid (the repeated hour is drawn twice over itself, like every calendar does).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .model import EventRow
from .times import local_day_bounds

ROWS = 96
MINUTES_PER_ROW = 15
MAX_SLICES = 6
DAY_MINUTES = 24 * 60


@dataclass(frozen=True, slots=True)
class Block:
    """One event placed in a day column."""

    row: EventRow
    first_row: int
    span: int
    slice: int
    slices: int
    #: Minutes from the column's midnight (wall clock) the block starts at.
    start_minute: int


def rows_on_day(rows: list[EventRow], day: date, zone: ZoneInfo) -> list[EventRow]:
    """The all-day events covering ``day``, then the timed ones overlapping it (by start)."""
    first, after = local_day_bounds(day, zone)
    shown = [
        row
        for row in rows
        if (row.all_day and row.first_day <= day <= row.last_day)
        or (not row.all_day and row.start < after and row.end > first)
    ]
    shown.sort(key=lambda r: (not r.all_day, r.start, r.end, r.mid))
    return shown


def _minute_of(moment: datetime, zone: ZoneInfo) -> int:
    local = moment.astimezone(zone)
    return local.hour * 60 + local.minute


def blocks_for_day(rows: list[EventRow], day: date, zone: ZoneInfo) -> list[Block]:
    """The timed events of ``day`` placed on the column grid."""
    segments: list[tuple[EventRow, int, int]] = []
    for row in rows_on_day(rows, day, zone):
        if row.all_day:
            continue
        start = _minute_of(row.start, zone) if row.start.astimezone(zone).date() == day else 0
        last_instant = row.end - timedelta(microseconds=1)
        end = (
            _minute_of(row.end, zone)
            if last_instant.astimezone(zone).date() == day
            else DAY_MINUTES
        )
        if row.end.astimezone(zone).date() == day and _minute_of(row.end, zone) == 0:
            end = DAY_MINUTES
        segments.append((row, start, max(end, start + MINUTES_PER_ROW)))
    segments.sort(key=lambda s: (s[1], -s[2], s[0].mid))
    blocks: list[Block] = []
    cluster: list[tuple[EventRow, int, int, int]] = []  # row, start, end, slice
    cluster_end = -1

    def flush() -> None:
        slices = min(max((c[3] for c in cluster), default=0) + 1, MAX_SLICES)
        for row, start, end, slice_index in cluster:
            first_row = min(start // MINUTES_PER_ROW + 1, ROWS)
            span = max(1, -(-(end - start) // MINUTES_PER_ROW))
            span = min(span, ROWS - first_row + 1)
            blocks.append(
                Block(row, first_row, span, min(slice_index, slices - 1) + 1, slices, start)
            )
        cluster.clear()

    ends_by_slice: list[int] = []
    for row, start, end in segments:
        if start >= cluster_end and cluster:
            flush()
            ends_by_slice = []
        slice_index = next(
            (i for i, slice_end in enumerate(ends_by_slice) if slice_end <= start),
            len(ends_by_slice),
        )
        if slice_index == len(ends_by_slice):
            ends_by_slice.append(end)
        else:
            ends_by_slice[slice_index] = end
        cluster.append((row, start, end, slice_index))
        cluster_end = max(cluster_end, end)
    if cluster:
        flush()
    return blocks
