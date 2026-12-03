"""Split the test files into shards of about equal running time, for parallel CI jobs.

    uv run python scripts/test_shards.py record junit.xml          # write tests/durations.json
    uv run python scripts/test_shards.py split --shard 3 --of 8    # the files of shard 3 (1-based)

``record`` sums the time of every test case of a junit report (``scripts/full_suite.sh`` writes one)
per test file. ``split`` packs every collected test file (``tests/**/test_*.py``) into ``--of``
shards, largest first, each into the shard with the least time so far; a file the durations do not
know (a new one) counts as the median. The shards are disjoint and together hold every test file,
which ``tests/repo/test_test_shards.py`` checks.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DURATIONS = ROOT / "tests" / "durations.json"


def test_files(root: Path = ROOT) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("test_*.py"))


def _file_of(classname: str, known: set[str]) -> str | None:
    """A junit class name (``tests.<area>.test_<name>.Case``) -> its file (the longest prefix)."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        candidate = "/".join(parts[:end]) + ".py"
        if candidate in known:
            return candidate
    return None


def record(junit: Path, out: Path = DURATIONS) -> dict[str, float]:
    known = set(test_files())
    totals: dict[str, float] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        name = _file_of(case.get("classname", ""), known)
        if name is not None:
            totals[name] = totals.get(name, 0.0) + float(case.get("time") or 0.0)
    rounded = {name: round(seconds, 2) for name, seconds in sorted(totals.items())}
    out.write_text(json.dumps(rounded, indent=1) + "\n", encoding="utf-8")
    return rounded


def split(of: int, durations: dict[str, float], files: list[str]) -> list[list[str]]:
    """``of`` lists of files, balanced by time (longest-processing-time first)."""
    if of < 1:
        raise ValueError("--of must be at least 1")
    median = statistics.median(durations.values()) if durations else 1.0
    timed = sorted(((durations.get(f, median), f) for f in files), key=lambda t: (-t[0], t[1]))
    shards: list[list[str]] = [[] for _ in range(of)]
    loads = [0.0] * of
    for seconds, name in timed:
        lightest = min(range(of), key=lambda i: (loads[i], i))
        shards[lightest].append(name)
        loads[lightest] += seconds
    return [sorted(s) for s in shards]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="per-file times from a junit report")
    rec.add_argument("junit", type=Path)
    spl = sub.add_parser("split", help="print the test files of one shard")
    spl.add_argument("--shard", type=int, required=True, help="1-based shard number")
    spl.add_argument("--of", type=int, required=True, help="number of shards")
    args = parser.parse_args(argv)
    if args.command == "record":
        written = record(args.junit)
        print(f"{len(written)} files, {sum(written.values()) / 3600:.2f} h -> {DURATIONS}")
        return 0
    durations = json.loads(DURATIONS.read_text(encoding="utf-8")) if DURATIONS.exists() else {}
    shards = split(args.of, durations, test_files())
    if not 1 <= args.shard <= args.of:
        raise SystemExit(f"--shard must be between 1 and {args.of}")
    print("\n".join(shards[args.shard - 1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
