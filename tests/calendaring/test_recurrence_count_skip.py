"""``_series`` counts, but does not read, the days of a COUNT series that end up wholly before the
window (audit cal K1b: a count of a billion from the year 1600 cost ten seconds a view).

A pure performance change, so the proof is differential: the reference below is the previous
``_series`` verbatim, and over many generated patterns, zones, counts, ends and windows the two
yield exactly the same ``(position, instant)`` pairs."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import pytest

from pyexchangeserver.content import recurrence as engine
from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    expand,
)
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule, decode_timezone_blob


def reference_series(
    master_start: datetime,
    rec: Recurrence,
    rules: TimeZoneRules | None,
    *,
    skip_before: datetime | None = None,
    stop_after: datetime | None = None,
) -> Iterator[tuple[int | None, datetime]]:
    """``content.recurrence._series`` as it was before the count-only shortcut."""
    start_day, clock = engine._local_parts(master_start, rules)
    count = rec.occurrences if rec.occurrences is not None and rec.occurrences >= 1 else None
    until = None if count is not None else engine._until_limit(rec)
    stop = date.max
    limits = [bound for bound in (stop_after, until) if bound is not None]
    if limits:
        stop = engine._local_parts(min(limits), rules)[0] + timedelta(days=1)
    from_day = None
    if skip_before is not None and count is None:
        from_day = engine._local_parts(skip_before, rules)[0] - timedelta(days=1)
    position = 0
    for day in engine._dates(rec, start_day, stop, from_day):
        at = engine._instant(day, clock, rules)
        if at is None:
            continue
        position += 1
        if count is not None and position > count:
            return
        if (until is not None and at > until) or (stop_after is not None and at > stop_after):
            return
        if skip_before is None or at >= skip_before:
            yield (position if from_day is None else None), at


ZONES = (
    None,
    "UTC",
    "Europe/London",
    "America/New_York",
    "America/Los_Angeles",
    "Australia/Sydney",
    "Pacific/Auckland",
    "Pacific/Chatham",
    "Asia/Tokyo",
    "Asia/Kolkata",
    "Pacific/Kiritimati",
    "Pacific/Pago_Pago",
)


def _blob(name: str, year: int) -> str:
    zone = zone_for_iana(name, year)
    assert zone is not None
    return zone.blob


def _rules(name: str | None, year: int) -> TimeZoneRules | None:
    if name is None:
        return None
    zone = zone_for_iana(name, year)
    assert zone is not None
    rules = decode_timezone_blob(zone.blob)
    return None if rules.is_utc else rules


def _pattern(rng: random.Random) -> Recurrence:
    kind = rng.choice([DAILY, WEEKLY, MONTHLY, MONTHLY_NTH, YEARLY, YEARLY_NTH])
    mask = rng.choice([None, 127, 62, 65, 1 << rng.randrange(7), rng.randrange(1, 128)])
    return Recurrence(
        type=kind,
        interval=rng.choice([1, 1, 1, 2, 3, 5]),
        day_of_week=mask
        if kind in (WEEKLY, MONTHLY_NTH, YEARLY_NTH) or rng.random() < 0.3
        else None,
        day_of_month=rng.choice([None, 1, 15, 29, 30, 31]) if kind in (MONTHLY, YEARLY) else None,
        week_of_month=rng.choice([1, 2, 3, 4, 5]) if kind in (MONTHLY_NTH, YEARLY_NTH) else None,
        month_of_year=rng.randrange(1, 13) if kind in (YEARLY, YEARLY_NTH) else None,
        occurrences=rng.choice([None, 1, 2, 7, 40, 200, 1_000_000_000, 1_000_000_000]),
        until=rng.choice([None, None, "20300101T000000Z", "20250615T120000Z"]),
        first_day_of_week=rng.choice([None, 0, 1]) if kind == WEEKLY else None,
    )


def _case(rng: random.Random) -> tuple[datetime, Recurrence, TimeZoneRules | None, dict]:
    rec = _pattern(rng)
    zone = rng.choice(ZONES)
    first_year = rng.choice([2015, 2024, 2025, 2026])
    master = datetime(
        first_year,
        rng.randrange(1, 13),
        rng.randrange(1, 29),
        rng.choice([0, 1, 2, 9, 23]),
        rng.choice([0, 30]),
        tzinfo=UTC,
    )
    window_start = master + timedelta(days=rng.randrange(-30, 900), hours=rng.randrange(24))
    # an open-ended window is only safe to walk for a short count (the reference is the slow one)
    open_ended = rec.occurrences is not None and rec.occurrences <= 200
    window = {
        "skip_before": rng.choice([window_start, window_start, None]),
        "stop_after": window_start + timedelta(days=rng.randrange(1, 40))
        if not open_ended or rng.random() < 0.7
        else None,
    }
    return master, rec, _rules(zone, master.year), window


def test_a_count_series_is_the_same_scan_as_before_over_many_patterns() -> None:
    rng = random.Random(20261022)
    shortcut_used = nonempty = 0
    for _ in range(400):
        master, rec, rules, window = _case(rng)
        want = list(reference_series(master, rec, rules, **window))
        got = list(engine._series(master, rec, rules, **window))
        assert got == want, (master, rec, rules, window)
        count = rec.occurrences
        if engine._count_only_to(count, window["skip_before"], window["stop_after"], rules):
            shortcut_used += 1
            nonempty += bool(got)
    # the generator really exercises the shortcut, and not only on empty answers
    assert shortcut_used > 80 and nonempty > 30, (shortcut_used, nonempty)


@pytest.mark.parametrize("zone", [z for z in ZONES if z])
@pytest.mark.parametrize(
    "master",
    [datetime(2026, 3, 28, 1, 30, tzinfo=UTC), datetime(2026, 10, 24, 0, 30, tzinfo=UTC)],
    ids=["around-the-spring-change", "around-the-autumn-change"],
)
def test_the_days_around_a_clock_change_are_counted_the_same(zone: str, master: datetime) -> None:
    rules = _rules(zone, master.year)
    rec = Recurrence(type=WEEKLY, day_of_week=127, occurrences=1_000_000_000)
    for shift in range(-3, 4):
        skip_before = master + timedelta(days=45 + shift)
        window = {"skip_before": skip_before, "stop_after": skip_before + timedelta(days=9)}
        want = list(reference_series(master, rec, rules, **window))
        assert list(engine._series(master, rec, rules, **window)) == want


@pytest.mark.parametrize(
    ("master", "window_start"),
    [
        (datetime(1, 1, 5, 9, tzinfo=UTC), datetime(1, 1, 20, tzinfo=UTC)),
        (datetime(1, 1, 3, 0, tzinfo=UTC), datetime(1, 2, 1, tzinfo=UTC)),
        (datetime(9998, 12, 1, 9, tzinfo=UTC), datetime(9999, 12, 20, tzinfo=UTC)),
        (datetime(2000, 1, 3, 9, tzinfo=UTC), datetime(2002, 10, 25, tzinfo=UTC)),
    ],
)
@pytest.mark.parametrize("zone", ["Europe/London", "Asia/Tokyo", "America/New_York"])
def test_the_edges_of_the_calendar_are_counted_the_same(
    zone: str, master: datetime, window_start: datetime
) -> None:
    rules = _rules(zone, master.year)
    rec = Recurrence(type=WEEKLY, day_of_week=127, occurrences=3000)
    window = {"skip_before": window_start, "stop_after": window_start + timedelta(days=7)}
    want = list(reference_series(master, rec, rules, **window))
    assert list(engine._series(master, rec, rules, **window)) == want


def test_a_zone_whose_offsets_are_not_within_a_day_is_left_alone() -> None:
    rules = TimeZoneRules(
        bias=-(3 * 24 * 60),
        standard_bias=0,
        daylight_bias=0,
        standard_date=TransitionRule(0, 0, 0, 0, 0),
        daylight_date=TransitionRule(0, 0, 0, 0, 0),
    )
    skip_before = datetime(2026, 10, 25, tzinfo=UTC)
    assert engine._count_only_to(10, skip_before, None, rules) is None
    master = datetime(2026, 9, 1, 9, tzinfo=UTC)
    rec = Recurrence(type=DAILY, occurrences=100)
    window = {"skip_before": skip_before, "stop_after": skip_before + timedelta(days=5)}
    assert list(engine._series(master, rec, rules, **window)) == list(
        reference_series(master, rec, rules, **window)
    )


def test_expand_gives_the_same_occurrences_with_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through ``expand`` (deleted and moved occurrences consume their count)."""
    blob = _blob("Europe/London", 2026)
    master = datetime(2026, 1, 5, 9, tzinfo=UTC)
    rec = Recurrence(type=WEEKLY, day_of_week=2 | 8, occurrences=60)
    exceptions = {
        "20260316T090000Z": {"Deleted": True},
        "20260325T100000Z": {"StartTime": "20260325T140000Z", "EndTime": "20260325T150000Z"},
    }
    window = (datetime(2026, 3, 10, tzinfo=UTC), datetime(2026, 4, 20, tzinfo=UTC))
    args = (master, master + timedelta(hours=1), rec, exceptions, *window, blob)
    got = expand(*args)
    monkeypatch.setattr(engine, "_series", reference_series)
    want = expand(*args)
    assert got == want
    assert len(got) > 5


def test_a_billion_from_the_year_1600_is_no_longer_ten_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded work, not wall time: with the count-only shortcut no per-day instant is built."""
    blob = _blob("Europe/London", 1600)
    master = datetime(1600, 1, 3, 9, tzinfo=UTC)
    rec = Recurrence(type=WEEKLY, day_of_week=127, occurrences=1_000_000_000)
    built = 0
    original = engine._instant

    def counting(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        nonlocal built
        built += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "_instant", counting)
    found = expand(
        master,
        master + timedelta(hours=1),
        rec,
        None,
        datetime(2026, 10, 25, tzinfo=UTC),
        datetime(2026, 11, 1, tzinfo=UTC),
        blob,
    )
    assert len(found) == 7
    assert built < 100, built
