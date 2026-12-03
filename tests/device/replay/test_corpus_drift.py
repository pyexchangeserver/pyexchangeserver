"""The committed replay corpus must equal what ``make_seed_corpus.py`` generates today.

This is deliberate. The corpus is the transcript we replay before and after every Apple-facing
change; ``test_replay.py`` only checks selected expectations, so on its own the files could drift
from the server unnoticed (two of them were once found stale after other changes altered what
the clients are sent). A change in what an Apple client sees must therefore regenerate the corpus
in the SAME commit, so the diff of the transcripts is reviewed with the change. Never edit this
test to make a drift pass; regenerate the files:

    PYTHONPATH=tests/device:tests/support:tests uv run python -m replay.make_seed_corpus
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path

from replay.make_seed_corpus import BUILDERS, generate
from replay.transcript import CORPUS_DIR

REGENERATE = "PYTHONPATH=tests uv run python -m replay.make_seed_corpus"


def _element_diff(old: str, new: str, width: int = 160) -> str:
    """Where two lines of the same transcript differ, as short ``-``/``+`` snippets."""
    shown: list[str] = []
    try:
        old_json, new_json = json.loads(old), json.loads(new)
    except ValueError:
        old_json = new_json = None
    if isinstance(old_json, dict) and isinstance(new_json, dict):
        for key in sorted(set(old_json) | set(new_json)):
            if old_json.get(key) != new_json.get(key):
                shown.append(f"    in {key!r}:")
                a, b = str(old_json.get(key)), str(new_json.get(key))
                matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
                for op, i1, i2, j1, j2 in matcher.get_opcodes()[:200]:
                    if op != "equal" and len(shown) < 12:
                        shown.append(f"      - {a[max(0, i1 - 20) : i2 + 20][:width]!r}")
                        shown.append(f"      + {b[max(0, j1 - 20) : j2 + 20][:width]!r}")
    return "\n".join(shown) or "    (lines differ)"


async def test_the_committed_corpus_is_what_the_generator_writes(tmp_path: Path) -> None:
    written = await generate(tmp_path)
    assert {p.name for p in written} == {f"{name}.jsonl" for name in BUILDERS}
    problems: list[str] = []
    for path in written:
        committed = CORPUS_DIR / path.name
        if not committed.exists():
            problems.append(f"{path.name}: not committed")
            continue
        fresh_lines = path.read_text("utf-8").splitlines()
        old_lines = committed.read_text("utf-8").splitlines()
        if fresh_lines == old_lines and committed.read_bytes() == path.read_bytes():
            continue
        differing = [
            i for i, (a, b) in enumerate(zip(old_lines, fresh_lines, strict=False)) if a != b
        ]
        if len(old_lines) != len(fresh_lines):
            differing.append(min(len(old_lines), len(fresh_lines)))
        report = [f"{path.name}: {len(differing)} line(s) differ (first 3 below)"]
        for i in differing[:3]:
            old = old_lines[i] if i < len(old_lines) else ""
            new = fresh_lines[i] if i < len(fresh_lines) else ""
            report.append(f"  line {i + 1}:\n{_element_diff(old, new)}")
        problems.append("\n".join(report))
    assert not problems, (
        "\nthe replay corpus is stale against the server. If the change is deliberate, "
        f"regenerate it in this commit and review the diff:\n    {REGENERATE}\n\n"
        + "\n".join(problems)
    )
