"""share1-11b: the shared one-occurrence helpers behave as the three copies they replaced."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from pyexchangeserver import appointments
from pyexchangeserver.content import recurrence as rec_engine
from pyexchangeserver.content import timefmt
from pyexchangeserver.content.recurrence import Recurrence
from pyexchangeserver.occurrences import complete_entry_times, names_occurrence, series_of
from pyexchangeserver.store import Item, ItemProperty

_COMPACT = "%Y%m%dT%H%M%SZ"
_ORIGINAL = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def _old_complete_times(entry: dict[str, object], original: datetime, duration: timedelta) -> None:
    """The Mac's (and, with isinstance guards, the web's) body before the move."""

    def text(tag: str) -> str | None:
        value = entry.get(tag)
        return value if isinstance(value, str) else None

    start = rec_engine.parse_instant(text("StartTime"))
    end = rec_engine.parse_instant(text("EndTime"))
    if start is not None and end is None:
        entry["EndTime"] = timefmt.strftime(start + duration, _COMPACT)
    elif end is not None and start is None:
        entry["StartTime"] = timefmt.strftime(original, _COMPACT)


def test_complete_entry_times_matches_the_old_body_over_a_grid() -> None:
    values: list[object] = [None, "", "20261102T100000Z", "garbage", 5, {"a": 1}]
    for start in values:
        for end in values:
            entry: dict[str, object] = {}
            if start is not None:
                entry["StartTime"] = start
            if end is not None:
                entry["EndTime"] = end
            old, new = dict(entry), dict(entry)
            _old_complete_times(old, _ORIGINAL, timedelta(minutes=45))
            complete_entry_times(new, _ORIGINAL, timedelta(minutes=45))
            assert new == old


def _series_item(exceptions: dict[str, object] | None = None) -> Item:
    item = Item(message_class="IPM.Appointment", subject="s")
    props = {
        "eas:Calendar:StartTime": "20261102T090000Z",
        "eas:Calendar:EndTime": "20261102T100000Z",
        "eas:Calendar:_recurrence": Recurrence(type=0, occurrences=3).to_json(),
    }
    if exceptions is not None:
        props["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    for key, value in props.items():
        item.properties.append(ItemProperty(prop_key=key, prop_type=0x1F, value_text=value))
    return item


def test_names_occurrence_is_the_pattern_or_a_stored_exception() -> None:
    series = series_of(_series_item({"20261102T120000Z": {"Subject": "x"}}))
    assert series is not None
    assert names_occurrence(series, _ORIGINAL)
    assert names_occurrence(series, _ORIGINAL + timedelta(days=1))
    assert not names_occurrence(series, _ORIGINAL + timedelta(days=10))
    assert names_occurrence(series, datetime(2026, 11, 2, 12, 0, tzinfo=UTC))
    assert not names_occurrence(series, datetime(1, 1, 1, tzinfo=UTC))


def test_a_damaged_stored_record_reads_as_absent() -> None:
    assert appointments._stored_entry({"k": "x"}, "k") is None
    assert appointments._stored_entry({"k": {"a": 1}}, "k") == {"a": 1}
    assert appointments._stored_entry({}, "k") is None


def test_an_edit_stating_both_ends_is_stored_as_stated_on_a_moved_occurrence() -> None:
    """The web form always writes StartTime and EndTime: where only the start differs from the
    stored record, that is a resize, not a move that keeps the length."""
    original = datetime(2026, 7, 13, 10, tzinfo=UTC)
    previous = {"StartTime": "20260713T120000Z", "EndTime": "20260713T130000Z"}
    edits = {"StartTime": "20260713T110000Z", "EndTime": "20260713T130000Z"}
    entry: dict[str, object] = {**previous, **edits}
    complete_entry_times(entry, original, timedelta(hours=1), previous=previous, edits=edits)
    assert entry == edits
    moved = {"StartTime": "20260713T150000Z"}
    entry = {**previous, **moved}
    complete_entry_times(entry, original, timedelta(hours=1), previous=previous, edits=moved)
    assert entry == {"StartTime": "20260713T150000Z", "EndTime": "20260713T160000Z"}
