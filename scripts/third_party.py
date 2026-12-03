"""Print the table of the Python packages a server install runs on, with their licences.

The packages are those ``uv export --no-dev`` lists for the lock file (the runtime dependencies and
everything they pull in); the licence of each comes from its installed metadata (``uv sync`` first).
``THIRD_PARTY.md`` holds the output between its two ``<!-- packages -->`` markers, and
``tests/repo/test_third_party.py`` checks that it is up to date and that every licence is one that
fits the project's MIT licence.

    uv run python scripts/third_party.py            # print the table
    uv run python scripts/third_party.py --write    # put it into THIRD_PARTY.md
"""

from __future__ import annotations

import importlib.metadata as metadata
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "THIRD_PARTY.md"
START, END = "<!-- packages -->", "<!-- /packages -->"


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_packages() -> list[tuple[str, str]]:
    """(name, version) of every package a server install has, from the lock file."""
    out = subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = []
    for line in out.splitlines():
        m = re.match(r"([A-Za-z0-9_.-]+)==([^\s;]+)", line.strip())
        if m:
            found.append((normalise(m.group(1)), m.group(2)))
    return sorted(set(found))


def licence_of(name: str) -> str:
    try:
        meta = metadata.metadata(name)
    except metadata.PackageNotFoundError:
        return "?"
    expression = meta.get("License-Expression")
    if expression:
        return expression.strip()
    classifiers = [
        c.split("::")[-1].strip()
        for c in meta.get_all("Classifier") or []
        if c.startswith("License ::")
        and c.split("::")[-1].strip() not in ("OSI Approved", "DFSG approved")
    ]
    text = (meta.get("License") or "").strip()
    if classifiers:
        return " / ".join(dict.fromkeys(classifiers))
    return text.splitlines()[0][:60] if text else "?"


def table() -> str:
    rows = ["| Package | Version | Licence |", "|---|---|---|"]
    rows += [f"| {n} | {v} | {licence_of(n)} |" for n, v in runtime_packages()]
    return "\n".join(rows)


def main() -> int:
    text = table()
    if "--write" not in sys.argv:
        print(text)
        return 0
    doc = DOC.read_text(encoding="utf-8")
    before, rest = doc.split(START, 1)
    _old, after = rest.split(END, 1)
    DOC.write_text(f"{before}{START}\n{text}\n{END}{after}", encoding="utf-8")
    print(f"wrote {len(text.splitlines()) - 2} packages into {DOC.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
