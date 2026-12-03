"""Which config bundles to keep: the newest 30 daily plus the first bundle of each of the newest 12
months. Pure functions -- the S3 listing and deletion live in :mod:`pyxops.config_backup`."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

_BUNDLE_RE = re.compile(r"^(?P<dir>.*/)(?P<day>\d{4}-\d{2}-\d{2})\.tar\.gz$")

KEEP_DAILY = 30
KEEP_MONTHLY = 12


def parse_bundle_key(key: str, prefix: str) -> date | None:
    """``<prefix>YYYY-MM-DD.tar.gz`` -> the date; anything else (other prefix, other name, an
    impossible date) -> None, so retention can never touch a key it does not recognise."""
    m = _BUNDLE_RE.match(key)
    if m is None or m.group("dir") != prefix:
        return None
    try:
        return date.fromisoformat(m.group("day"))
    except ValueError:
        return None


@dataclass(frozen=True)
class Plan:
    keep: list[str]
    delete: list[str]


def plan_retention(
    keys: Iterable[str],
    prefix: str,
    *,
    keep_daily: int = KEEP_DAILY,
    keep_monthly: int = KEEP_MONTHLY,
) -> Plan:
    """Split ``keys`` into keep / delete.

    * daily: the ``keep_daily`` newest bundles (one per day, so 30 days of daily restore points);
    * monthly: for each of the ``keep_monthly`` newest calendar months that have a bundle, the
      earliest bundle of that month (a long-term restore point that outlives the dailies).

    Keys that are not ``<prefix>YYYY-MM-DD.tar.gz`` are in neither list: they are never deleted.
    The newest bundle is always kept (it is in the daily set whenever ``keep_daily`` >= 1)."""
    dated: dict[date, str] = {}
    for key in keys:
        day = parse_bundle_key(key, prefix)
        if day is not None:
            dated[day] = key
    days = sorted(dated, reverse=True)
    keep_days = set(days[: max(keep_daily, 1)])
    months: dict[tuple[int, int], date] = {}
    for day in sorted(dated):  # ascending: the first seen in a month is its earliest
        months.setdefault((day.year, day.month), day)
    for ym in sorted(months, reverse=True)[:keep_monthly]:
        keep_days.add(months[ym])
    keep = [dated[d] for d in sorted(keep_days)]
    delete = [dated[d] for d in sorted(dated) if d not in keep_days]
    return Plan(keep=keep, delete=delete)
