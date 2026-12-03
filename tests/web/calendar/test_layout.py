"""``apps/calendar/layout.py``: rows, lengths and side-by-side slices of a day column."""

from __future__ import annotations

from datetime import UTC, date, datetime

from pyexchangeserver.web.apps.calendar.layout import blocks_for_day, rows_on_day
from pyexchangeserver.web.apps.calendar.model import EventRow

from .support import AUCKLAND, LONDON


def row(
    mid: int,
    start: datetime,
    end: datetime,
    *,
    all_day: bool = False,
    title: str = "e",
) -> EventRow:
    return EventRow(
        mid=mid,
        fid=1,
        calendar_name="Calendar",
        colour="red",
        title=title,
        location="",
        start=start,
        end=end,
        all_day=all_day,
        instance="",
        repeats=False,
        edited=False,
        role="none",
        response=None,
        cancelled=False,
    )


def at(hour: int, minute: int = 0, *, day: int = 20) -> datetime:
    """A London winter-time instant of 2026-11-``day`` (UTC = London in November)."""
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


DAY = date(2026, 11, 20)


def test_an_event_starts_on_its_15_minute_row_and_spans_its_length() -> None:
    (block,) = blocks_for_day([row(1, at(9, 30), at(11))], DAY, LONDON)
    assert (block.first_row, block.span, block.slice, block.slices) == (39, 6, 1, 1)


def test_a_short_event_is_one_row_tall_at_least() -> None:
    (block,) = blocks_for_day([row(1, at(9), at(9, 5))], DAY, LONDON)
    assert (block.first_row, block.span) == (37, 1)


def test_overlapping_events_sit_side_by_side() -> None:
    rows = [row(1, at(9), at(11)), row(2, at(10), at(12)), row(3, at(11), at(12))]
    blocks = {b.row.mid: (b.slice, b.slices) for b in blocks_for_day(rows, DAY, LONDON)}
    # 1 and 2 overlap, 2 and 3 overlap, 1 and 3 do not: two slices, 3 reuses the first
    assert blocks == {1: (1, 2), 2: (2, 2), 3: (1, 2)}


def test_events_that_only_touch_do_not_share_a_slice() -> None:
    rows = [row(1, at(9), at(10)), row(2, at(10), at(11))]
    assert [(b.slice, b.slices) for b in blocks_for_day(rows, DAY, LONDON)] == [(1, 1), (1, 1)]


def test_more_than_six_at_once_share_the_last_slice() -> None:
    rows = [row(n, at(9), at(10)) for n in range(1, 9)]
    blocks = blocks_for_day(rows, DAY, LONDON)
    assert {b.slices for b in blocks} == {6}
    assert max(b.slice for b in blocks) == 6


def test_an_event_crossing_midnight_is_cut_at_the_day_boundary() -> None:
    long_one = row(1, at(22, day=20), at(2, day=21))
    (evening,) = blocks_for_day([long_one], DAY, LONDON)
    assert (evening.first_row, evening.first_row + evening.span - 1) == (89, 96)
    (morning,) = blocks_for_day([long_one], date(2026, 11, 21), LONDON)
    assert (morning.first_row, morning.span) == (1, 8)


def test_the_viewers_zone_decides_the_day_and_the_row() -> None:
    # 9:00 London on 20 Nov is 22:00 NZDT the same day; 11:30 London is 00:30 on the 21st.
    early = row(1, at(9), at(10))
    late = row(2, at(11, 30), at(12, 30))
    on_20 = blocks_for_day([early, late], DAY, AUCKLAND)
    assert [(b.row.mid, b.first_row) for b in on_20] == [(1, 89)]
    on_21 = blocks_for_day([early, late], date(2026, 11, 21), AUCKLAND)
    assert [(b.row.mid, b.first_row) for b in on_21] == [(2, 3)]


def test_the_day_the_clocks_go_back_still_fits_the_grid() -> None:
    # 25 October 2026 is 25 hours long in London; an event at 03:00 (GMT) is at wall-clock 3:00.
    event = row(
        1, datetime(2026, 10, 25, 3, 0, tzinfo=UTC), datetime(2026, 10, 25, 4, 0, tzinfo=UTC)
    )
    (block,) = blocks_for_day([event], date(2026, 10, 25), LONDON)
    assert (block.first_row, block.span) == (13, 4)


def test_all_day_events_are_listed_first_and_have_no_block() -> None:
    holiday = row(
        1,
        datetime(2026, 11, 19, tzinfo=UTC),
        datetime(2026, 11, 22, tzinfo=UTC),
        all_day=True,
    )
    timed = row(2, at(9), at(10))
    assert [r.mid for r in rows_on_day([timed, holiday], DAY, LONDON)] == [1, 2]
    assert [b.row.mid for b in blocks_for_day([timed, holiday], DAY, LONDON)] == [2]
    assert rows_on_day([holiday], date(2026, 11, 22), LONDON) == []  # exclusive end
