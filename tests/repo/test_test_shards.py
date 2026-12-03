"""The CI shards hold every test file exactly once, and the recorded times name only real files."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import test_shards  # noqa: E402  (a script, not a package)


@pytest.mark.parametrize("of", [1, 3, 8])
def test_the_shards_are_disjoint_and_cover_every_test_file(of: int) -> None:
    durations = json.loads(test_shards.DURATIONS.read_text(encoding="utf-8"))
    files = test_shards.test_files()
    shards = test_shards.split(of, durations, files)
    assert len(shards) == of
    flat = [f for shard in shards for f in shard]
    assert sorted(flat) == files and len(set(flat)) == len(flat)


def test_the_recorded_times_name_existing_test_files() -> None:
    """A renamed or removed file leaves a stale entry: re-record (``test_shards.py record``)."""
    durations = json.loads(test_shards.DURATIONS.read_text(encoding="utf-8"))
    stale = sorted(set(durations) - set(test_shards.test_files()))
    assert not stale, f"tests/durations.json names files that are gone: {stale[:10]}"


def test_a_heavy_file_does_not_share_a_shard_it_fills() -> None:
    shards = test_shards.split(
        2, {"a.py": 100.0, "b.py": 60.0, "c.py": 40.0}, ["a.py", "b.py", "c.py"]
    )
    assert shards == [["a.py"], ["b.py", "c.py"]]
