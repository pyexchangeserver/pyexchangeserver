"""``occurrences.place_in_window``: the one loop under EWS CalendarView and the
web's window rows, tried directly, and the guard that the module stays a leaf."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, date, datetime

import pytest

from pyexchangeserver import occurrences
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.meetings import RECURRENCE_KEY
from pyexchangeserver.store import Item, ItemProperty
from pyexchangeserver.web.apps.calendar import expand as expand_module

WINDOW = (datetime(2026, 10, 26, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC))
DAYS = (date(2026, 10, 26), date(2026, 11, 2))


def _item(item_id: int, pairs: list[tuple[str, str]]) -> Item:
    found = Item(id=item_id, mid=item_id, mailbox_id=1, subject=f"s{item_id}")
    found.properties = [
        ItemProperty(prop_key=key, prop_type=0x1F, value_text=value) for key, value in pairs
    ]
    return found


def _weekly(item_id: int, *, all_day: bool = False) -> Item:
    pairs = [
        (RECURRENCE_KEY, Recurrence(type=WEEKLY, interval=1, day_of_week=2).to_json()),
        ("eas:Calendar:StartTime", "20261026T000000Z" if all_day else "20261026T090000Z"),
        ("eas:Calendar:EndTime", "20261027T000000Z" if all_day else "20261026T100000Z"),
    ]
    if all_day:
        pairs.append(("eas:Calendar:AllDayEvent", "1"))
    return _item(item_id, pairs)


def test_the_same_object_is_served_to_the_web() -> None:
    assert expand_module.EXPANSIONS is occurrences.EXPANSIONS
    assert expand_module.ExpansionCache is occurrences.ExpansionCache


def test_series_one_offs_and_the_empty_window_probe() -> None:
    one = _item(
        1,
        [
            ("eas:Calendar:StartTime", "20261027T090000Z"),
            ("eas:Calendar:EndTime", "20261027T100000Z"),
        ],
    )
    found = occurrences.place_in_window([_weekly(2), one], WINDOW, series=occurrences.series_of)
    assert [(p.item.mid, p.original_start is None) for p in found.placed] == [
        (1, True),
        (2, False),
    ]
    assert found.skipped == [] and found.unexpandable == []
    assert all(p.series is not None for p in found.placed if p.original_start is not None)
    # an empty window asks for what spans the instant
    instant = datetime(2026, 10, 26, 9, 30, tzinfo=UTC)
    spanning = occurrences.place_in_window(
        [_weekly(2)], (instant, instant), series=occurrences.series_of
    )
    assert len(spanning.placed) == 1


def test_no_budget_means_no_limit_and_zero_means_skip_series_not_one_offs() -> None:
    series = _weekly(3)
    assert occurrences.place_in_window([series], WINDOW, series=occurrences.series_of).placed
    none_left = occurrences.place_in_window(
        [series], WINDOW, series=occurrences.series_of, budget=0
    )
    assert none_left.placed == [] and none_left.skipped == [series]


def test_a_cache_remembers_and_the_reader_is_the_callers() -> None:
    cache = occurrences.ExpansionCache()
    calls: list[int] = []

    def reader(item: Item) -> occurrences.Series | None:
        calls.append(item.id)
        return occurrences.series_of(item)

    item = _weekly(4)
    first = occurrences.place_in_window([item], WINDOW, series=reader, cache=cache)
    again = occurrences.place_in_window([item], WINDOW, series=reader, cache=cache)
    assert calls == [4] and len(cache) == 1
    assert [(p.start, p.end) for p in first.placed] == [(p.start, p.end) for p in again.placed]


def test_floating_days_judge_an_all_day_series_by_its_dates() -> None:
    item = _weekly(5, all_day=True)
    found = occurrences.place_in_window(
        [item], WINDOW, series=occurrences.series_of, floating_days=DAYS
    )
    assert found.placed and all(p.all_day for p in found.placed)


def test_a_repeat_rule_nobody_can_read_is_placed_once_and_reported() -> None:
    broken = _item(
        6,
        [
            (RECURRENCE_KEY, "{not json"),
            ("eas:Calendar:StartTime", "20261026T090000Z"),
            ("eas:Calendar:EndTime", "20261026T100000Z"),
        ],
    )
    found = occurrences.place_in_window([broken], WINDOW, series=occurrences.series_of, budget=0)
    assert [p.item for p in found.placed] == [broken]
    assert found.unexpandable == [broken] and found.skipped == []


def test_occurrences_module_pulls_in_no_protocol_layer() -> None:
    """Import-guard: the shared occurrences module imports no EAS, EWS or web module.

    Fresh interpreter: this process has imported those layers already."""
    code = (
        "import sys\n"
        "import pyexchangeserver.occurrences  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"occurrences pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_calendar_view_leaves_out_an_item_whose_rows_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Building any row of an item may overflow; that item is left out whole and
    logged, the others are still served."""
    from pyexchangeserver.ews import occurrences as ews_occurrences

    bad, good = _weekly(7), _weekly(8)
    real = occurrences.Series.real

    def real_or_overflow(self: occurrences.Series, moment: datetime) -> datetime:
        if self.start == bad_start and self is bad_series:
            raise OverflowError("date value out of range")
        return real(self, moment)

    bad_series = occurrences.series_of(bad)
    assert bad_series is not None
    bad_start = bad_series.start
    monkeypatch.setattr(occurrences.Series, "real", real_or_overflow)
    # the two series are equal; tell them apart by identity through a reader that hands out the
    # prepared one for the bad item
    monkeypatch.setattr(
        ews_occurrences,
        "series_of",
        lambda item: bad_series if item is bad else occurrences.series_of(item),
    )
    with caplog.at_level("WARNING"):
        rows = ews_occurrences.calendar_view([bad, good], WINDOW[0], WINDOW[1])
    assert [row.item.mid for row in rows] == [8]
    assert any(r.getMessage() == "calendar view: cannot place item 7" for r in caplog.records)
