"""Ending a series earlier keeps the edits that are still inside it (r6f, catalogue C09).

"This and all future events" cuts the old series off with a new end; the occurrences edited
BEFORE the cut keep their edits, the ones after it go. The shared same-series predicate tells a
cut (same pattern, another end) from a rewrite (another pattern, or a moved start), and the
exceptions a cut leaves outside the series are not served.
"""

from __future__ import annotations

import json

from pyexchangeserver.content.recurrence import (
    DAILY,
    WEEKLY,
    Recurrence,
    same_pattern,
    same_series,
)
from pyexchangeserver.occurrences import surviving_exceptions

START = "20260706T090000Z"
MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2).to_json()
CUT = Recurrence(type=WEEKLY, interval=1, day_of_week=2, until="20260726T235959Z").to_json()
COUNTED = Recurrence(type=WEEKLY, interval=1, day_of_week=2, occurrences=3).to_json()


def test_same_pattern_ignores_only_where_the_series_ends() -> None:
    assert same_pattern(MONDAYS, CUT)
    assert same_pattern(CUT, COUNTED)
    assert same_pattern(COUNTED, MONDAYS)
    biweekly = Recurrence(type=WEEKLY, interval=2, day_of_week=2).to_json()
    tuesdays = Recurrence(type=WEEKLY, interval=1, day_of_week=4).to_json()
    daily = Recurrence(type=DAILY).to_json()
    assert not same_pattern(MONDAYS, biweekly)
    assert not same_pattern(MONDAYS, tuesdays)
    assert not same_pattern(MONDAYS, daily)
    assert same_pattern(None, None)
    assert not same_pattern(MONDAYS, None) and not same_pattern(None, MONDAYS)
    assert same_pattern("{not json", "{not json") and not same_pattern("{not json", MONDAYS)


def test_a_cut_is_the_same_series_only_when_the_caller_ignores_the_range() -> None:
    # The default is the strict rule the EAS Change path and the iMIP merges have always used.
    assert not same_series(MONDAYS, CUT, START, START)
    assert same_series(MONDAYS, CUT, START, START, ignore_range=True)
    assert same_series(MONDAYS, CUT, START, None, ignore_range=True)  # a partial Change
    assert not same_series(MONDAYS, CUT, START, "20260707T090000Z", ignore_range=True)
    biweekly = Recurrence(type=WEEKLY, interval=2, day_of_week=2, until="20260726T235959Z")
    assert not same_series(MONDAYS, biweekly.to_json(), START, START, ignore_range=True)
    assert same_series(MONDAYS, MONDAYS, START, START)


def test_surviving_exceptions_keep_what_the_new_end_leaves_inside() -> None:
    stored = json.dumps(
        {
            "2026-07-13T09:00:00.000Z": {"Subject": "kept"},  # a device's dotted key
            "20260720T090000Z": {"Deleted": True},  # the last Monday before the cut
            "20260727T090000Z": {"StartTime": "20260728T150000Z"},  # after the cut
            "20260803T090000Z": {"Deleted": True},
        }
    )
    kept = surviving_exceptions(stored, CUT, START, None, all_day=False)
    assert kept is not None
    assert json.loads(kept) == {
        "20260713T090000Z": {"Subject": "kept"},  # canonical key now
        "20260720T090000Z": {"Deleted": True},
    }
    counted = surviving_exceptions(stored, COUNTED, START, None, all_day=False)  # 6, 13, 20 July
    assert counted is not None and set(json.loads(counted)) == {
        "20260713T090000Z",
        "20260720T090000Z",
    }


def test_surviving_exceptions_of_nothing_or_garbage_is_nothing() -> None:
    inside = json.dumps({"20260713T090000Z": {"Subject": "x"}})
    assert surviving_exceptions(None, CUT, START, None, all_day=False) is None
    assert surviving_exceptions("{broken", CUT, START, None, all_day=False) is None
    assert surviving_exceptions("[1, 2]", CUT, START, None, all_day=False) is None
    assert surviving_exceptions(inside, "{broken", START, None, all_day=False) is None
    assert surviving_exceptions(inside, CUT, "not a time", None, all_day=False) is None
    after_all = json.dumps({"20260803T090000Z": {"Deleted": True}})
    assert surviving_exceptions(after_all, CUT, START, None, all_day=False) is None


def test_an_open_ended_series_drops_nothing() -> None:
    stored = json.dumps({"20290101T090000Z": {"Deleted": True}, "20260713T090000Z": {}})
    kept = surviving_exceptions(stored, MONDAYS, START, None, all_day=False)
    assert kept is not None and len(json.loads(kept)) == 2


def test_the_occurrence_right_after_a_daily_cut_is_outside_the_series_too() -> None:
    """On a daily series the next occurrence is a day after the last one, which is as far as the
    slack the span check allows: an edit made to the very first day the cut takes away must not be
    the one that survives it (it would be served as an Exception to a day the series no longer
    has)."""
    daily_cut = Recurrence(type=DAILY, interval=1, occurrences=4)  # 6, 7, 8, 9 July
    stored = json.dumps(
        {
            "20260708T090000Z": {"Subject": "third"},  # inside
            "20260709T090000Z": {"Subject": "fourth"},  # the last one
            "20260710T090000Z": {"Subject": "fifth"},  # the first the cut takes away
            "20260711T090000Z": {"Subject": "sixth"},
        }
    )
    kept = surviving_exceptions(stored, daily_cut.to_json(), START, None, all_day=False)
    assert kept is not None
    assert sorted(json.loads(kept)) == ["20260708T090000Z", "20260709T090000Z"]
    # ... and a series that is cut by date behaves the same.
    until = Recurrence(type=DAILY, interval=1, until="20260709T235959Z")
    kept = surviving_exceptions(stored, until.to_json(), START, None, all_day=False)
    assert kept is not None
    assert sorted(json.loads(kept)) == ["20260708T090000Z", "20260709T090000Z"]
