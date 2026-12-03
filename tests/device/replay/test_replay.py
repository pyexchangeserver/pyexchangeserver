"""Replay every transcript in ``tests/device/replay/corpus/`` against a fresh in-process server.

Each ``*.jsonl`` there is one test: the corpus is a directory, so adding a recording (or
regenerating the seed files with ``make_seed_corpus.py``) adds coverage without touching this file.
The checks per step -- HTTP status, schema validity, EAS Status / EWS ResponseClass, the
transcript's own expectations -- are documented in ``replay/runner.py``; the format in
``replay/transcript.py``; unit tests of the harness itself are in ``test_replay_harness.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from replay.runner import replay
from replay.transcript import CORPUS_DIR, discover, load_transcript, transcript_id

TRANSCRIPTS = discover(CORPUS_DIR)


def test_corpus_is_not_empty() -> None:
    assert TRANSCRIPTS, f"no transcripts in {CORPUS_DIR}"


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=transcript_id)
def test_synthetic_transcripts_say_what_they_mirror(path: Path) -> None:
    """A synthetic transcript must be labelled as such and cite where its shape comes from."""
    meta = load_transcript(path).meta
    if meta.get("synthetic"):
        assert meta.get("mirrors"), f"{path.name}: say which Apple client shape it mirrors"
        assert meta.get("sources"), f"{path.name}: cite the documents or captures it is based on"
        assert meta.get("description"), f"{path.name}: describe how it was produced"
    else:
        assert meta.get("sources") or meta.get("name"), (
            f"{path.name}: a real recording needs a name"
        )


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=transcript_id)
async def test_replay(path: Path, tmp_path: Path) -> None:
    report = await replay(load_transcript(path), tmp_path)
    assert report.ok, "\n" + report.format_failure()
