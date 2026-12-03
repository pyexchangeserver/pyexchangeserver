"""Replay the sanitised REAL recordings (``corpus_real/``) against a fresh in-process server.

Where ``test_replay.py`` replays synthetic transcripts, these lines were recorded from a real
macOS 27 Mail/Calendar and a real iPhone (iOS 26) talking to this server, then sanitised by
``make_real_corpus.py``. Each one is replayed with the mailbox the device saw rebuilt from fixtures,
and must

* get the recorded HTTP status, schema-valid responses, and the recorded EAS ``Status`` / EWS
  ``ResponseClass`` + ``ResponseCode`` at every step (the harness's always-on checks), and
* satisfy the explicit expectations derived from what the device was told (Sync Add counts,
  MeetingResponse Status 1, the Inbox in the folder set, the GAL Total) -- asserted below to be
  present, so a generator change cannot silently drop them.

The recordings are history: the server of the day answered some things differently from today's
(for instance it had a smaller folder set), and only the statuses and these structural facts are
compared, never the bytes. The bytes of the synthetic corpus are guarded by test_corpus_drift.py;
the real corpus cannot be regenerated without the raw capture, so it is guarded by this replay, by
``test_real_corpus_leak.py`` and by ``test_make_real_corpus.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from replay.runner import replay
from replay.transcript import Step, discover, load_transcript, transcript_id

REAL_DIR = Path(__file__).parent / "corpus_real"
TRANSCRIPTS = discover(REAL_DIR)


def _steps(name: str) -> list[Step]:
    return load_transcript(REAL_DIR / f"{name}.jsonl").steps


def _checks(step: Step) -> list[dict[str, object]]:
    return list(step.replay.get("xpath") or [])


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=transcript_id)
async def test_real_transcript_replays_clean(path: Path, tmp_path: Path) -> None:
    report = await replay(load_transcript(path), tmp_path)
    assert report.ok, "\n" + report.format_failure()
    assert not report.skipped, "a real transcript holds no skipped (long-poll) step"
    for result in report.results:
        assert not any("unavailable" in note for note in result.notes), result.notes


def test_every_expected_sequence_is_present() -> None:
    names = {path.stem for path in TRANSCRIPTS}
    assert names == {
        "real_macos_ews_bringup",
        "real_macos_mail_bringup",
        "real_macos_calendar_edit",
        "real_iphone_eas_session",
        "real_iphone_gal_search",
    }


def test_mac_bringup_is_the_ews_account_setup() -> None:
    steps = _steps("real_macos_ews_bringup")
    ops = [op for step in steps for op in step.record["ews"]["ops"]]
    assert {"Subscribe", "SyncFolderHierarchy", "SyncFolderItems", "GetFolder"} <= set(ops)
    assert all(step.proto == "EWS" and step.status == 200 for step in steps)
    assert "Mail/" not in "".join(step.record["user_agent"] for step in steps)


def test_mac_mail_bringup_reads_the_hierarchy_then_every_folder() -> None:
    steps = _steps("real_macos_mail_bringup")
    ops = [op for step in steps for op in step.record["ews"]["ops"]]
    assert ops.count("SyncFolderHierarchy") >= 2
    assert ops.count("SyncFolderItems") >= 20
    assert "GetItem" in ops
    assert all("Mail/" in step.record["user_agent"] for step in steps[1:])


def test_mac_calendar_edit_creates_updates_and_syncs_events() -> None:
    steps = _steps("real_macos_calendar_edit")
    ops = [op for step in steps for op in step.record["ews"]["ops"]]
    assert ops.count("CreateItem") == 2
    assert ops.count("UpdateItem") >= 2
    assert "SyncFolderItems" in ops
    creates = [s for s in steps if s.record["ews"]["ops"] == ["CreateItem"]]
    assert all("<t:CalendarItem" in (step.request_body or b"").decode() for step in creates)


def test_iphone_session_has_the_bringup_and_both_meeting_accepts() -> None:
    steps = _steps("real_iphone_eas_session")
    commands = [step.command for step in steps]
    assert commands[:3] == ["Settings", "FolderSync", "Settings"]
    assert commands.count("MeetingResponse") == 2
    for step in steps:
        if step.command == "MeetingResponse":
            paths = {c["path"]: c for c in _checks(step)}
            assert paths["//MeetingResponse:Result/MeetingResponse:Status"]["equals"] == "1"
    folder_sync = next(step for step in steps if step.command == "FolderSync")
    assert any("Type='2'" in str(c["path"]) for c in _checks(folder_sync))
    adds = [
        int(str(c["count"]))
        for step in steps
        if step.command == "Sync"
        for c in _checks(step)
        if c["path"] == "//AirSync:Add"
    ]
    assert len(adds) >= 12 and sum(adds) >= 40, "the first syncs add the whole mailbox"
    assert max(adds) >= 10


def test_gal_search_finds_the_one_person_each_time() -> None:
    steps = _steps("real_iphone_gal_search")
    assert [step.command for step in steps] == ["Search"] * 3
    for step in steps:
        assert {"path": "//Search:Total", "equals": "1"} in _checks(step)
    meta = load_transcript(REAL_DIR / "real_iphone_gal_search.jsonl").meta
    assert len(meta["display_names"]) == 1
