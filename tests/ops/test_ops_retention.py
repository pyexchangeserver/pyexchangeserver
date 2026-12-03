"""Retention: the newest 30 daily bundles plus the first bundle of each of the newest 12 months."""

from __future__ import annotations

from datetime import date, timedelta

from pyxops.retention import parse_bundle_key, plan_retention

P = "pyexchange/config/"


def keys(days: list[date], prefix: str = P) -> list[str]:
    return [f"{prefix}{d.isoformat()}.tar.gz" for d in days]


def span(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def test_parse_accepts_only_exact_bundle_names() -> None:
    assert parse_bundle_key(f"{P}2026-10-16.tar.gz", P) == date(2026, 10, 16)
    for bad in (
        f"{P}2026-10-16.tar.gz.bak",
        f"{P}2026-13-40.tar.gz",  # impossible date
        f"{P}notes.txt",
        f"{P}sub/2026-10-16.tar.gz",
        "pyexchange/db/ltx/0/0000000000000001-0000000000000001.ltx",
        "other/config/2026-10-16.tar.gz",  # another prefix
    ):
        assert parse_bundle_key(bad, P) is None, bad


def test_fewer_than_thirty_all_kept() -> None:
    plan = plan_retention(keys(span(date(2026, 10, 1), 16)), P)
    assert plan.delete == []
    assert len(plan.keep) == 16


def test_forty_days_keeps_thirty_daily_plus_the_monthly_firsts() -> None:
    # 2026-09-01 .. 2026-10-10 inclusive = 40 days
    days = span(date(2026, 9, 1), 40)
    plan = plan_retention(keys(days), P)
    kept = {parse_bundle_key(k, P) for k in plan.keep}
    newest30 = set(sorted(days)[-30:])
    assert newest30 <= kept
    # the monthly picks: Sept's earliest (09-01) and Oct's earliest (10-01, already a daily)
    assert date(2026, 9, 1) in kept
    assert date(2026, 10, 1) in kept
    assert len(plan.keep) == 31
    # everything else of September is pruned
    assert {parse_bundle_key(k, P) for k in plan.delete} == set(days[1:10])


def test_old_months_keep_exactly_one_each_for_twelve_months() -> None:
    # one bundle every day for 500 days: 2025-06-01 .. 2026-10-13
    days = span(date(2025, 6, 1), 500)
    plan = plan_retention(keys(days), P)
    kept = {parse_bundle_key(k, P) for k in plan.keep}
    newest = max(days)
    daily = {d for d in days if (newest - d).days < 30}
    # the first bundle of each of the 12 newest months: 2025-11 .. 2026-10
    monthly = {date(2025, 11, 1)} | {date(2026, m, 1) for m in range(1, 11)} | {date(2025, 12, 1)}
    assert kept == daily | monthly
    assert len(plan.keep) == 30 + 12 - 1  # the current month's first (10-01) is already a daily
    assert len(plan.delete) == 500 - len(plan.keep)


def test_unrecognised_keys_are_never_deleted() -> None:
    odd = [f"{P}README.txt", "pyexchange/db/ltx/9/0000000000000001-0000000000000001.ltx", "x"]
    plan = plan_retention(odd + keys(span(date(2026, 1, 1), 60)), P)
    assert not set(odd) & set(plan.delete)
    assert not set(odd) & set(plan.keep)  # they are simply not part of the plan


def test_newest_is_always_kept_even_with_tiny_limits() -> None:
    days = span(date(2026, 1, 1), 10)
    plan = plan_retention(keys(days), P, keep_daily=0, keep_monthly=0)
    assert plan.keep == [f"{P}2026-01-10.tar.gz"]


def test_empty_listing() -> None:
    plan = plan_retention([], P)
    assert plan.keep == [] and plan.delete == []


def test_gaps_in_the_dailies_count_files_not_calendar_days() -> None:
    # a box that was off for weeks: 35 bundles spread over 200 days -> the 30 newest files survive
    days = [date(2026, 1, 1) + timedelta(days=6 * i) for i in range(35)]
    plan = plan_retention(keys(days), P)
    kept = {parse_bundle_key(k, P) for k in plan.keep}
    assert set(sorted(days)[-30:]) <= kept
