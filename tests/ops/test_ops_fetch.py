"""The disaster-recovery bundle fetcher."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path

import pytest

from pyxops import bundle, fetch
from pyxops.common import Settings
from pyxops.s3 import S3Error

from .helpers import FakeBucket


def stocked(box: Settings, tmp_path: Path, days: list[date]) -> FakeBucket:
    bucket = FakeBucket()
    for day in days:
        p = tmp_path / f"{day}.tar.gz"
        bundle.build_bundle(box, p)
        bucket.objects[f"{box.config_prefix}{day}.tar.gz"] = (
            p.read_bytes(),
            {"sha256": hashlib.sha256(p.read_bytes()).hexdigest()},
        )
    return bucket


def test_list_is_sorted_and_ignores_foreign_keys(box: Settings, tmp_path: Path) -> None:
    bucket = stocked(box, tmp_path, [date(2026, 10, 3), date(2026, 10, 1)])
    bucket.objects[f"{box.config_prefix}README"] = (b"x", {})
    assert [d for d, _k, _s in fetch.list_bundles(box, bucket)] == [
        date(2026, 10, 1),
        date(2026, 10, 3),
    ]


def test_fetch_newest_by_default_and_verify(box: Settings, tmp_path: Path) -> None:
    bucket = stocked(box, tmp_path, [date(2026, 10, 1), date(2026, 10, 3)])
    out = tmp_path / "out" / "b.tar.gz"
    key, problems = fetch.fetch_bundle(box, bucket, out)
    assert key.endswith("2026-10-03.tar.gz") and problems == []
    assert out.stat().st_mode & 0o777 == 0o600


def test_fetch_a_specific_day_and_report_a_missing_one(box: Settings, tmp_path: Path) -> None:
    bucket = stocked(box, tmp_path, [date(2026, 10, 1), date(2026, 10, 3)])
    key, _ = fetch.fetch_bundle(box, bucket, tmp_path / "b.tar.gz", date(2026, 10, 1))
    assert key.endswith("2026-10-01.tar.gz")
    with pytest.raises(S3Error, match="no bundle for 2026-10-02"):
        fetch.fetch_bundle(box, bucket, tmp_path / "c.tar.gz", date(2026, 10, 2))


def test_fetch_reports_a_damaged_download(box: Settings, tmp_path: Path) -> None:
    bucket = stocked(box, tmp_path, [date(2026, 10, 1)])
    key = f"{box.config_prefix}2026-10-01.tar.gz"
    data, meta = bucket.objects[key]
    bucket.objects[key] = (data[:100], meta)
    _key, problems = fetch.fetch_bundle(box, bucket, tmp_path / "b.tar.gz")
    assert problems


def test_fetch_with_an_empty_bucket(box: Settings, tmp_path: Path) -> None:
    with pytest.raises(S3Error, match="no config bundle"):
        fetch.fetch_bundle(box, FakeBucket(), tmp_path / "b.tar.gz")
