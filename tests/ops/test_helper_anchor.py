"""The helper's half of the audit anchor: ``audit-anchor`` appends an id and a hash to a file in
the helper's state directory (strict schema, increasing ids, bounded, append-only) and
``audit-anchors`` reads them back; the server's sink hands each committed row over; verify then
catches a cut-back log."""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import text

import pyx_admin_helper as helper
from pyexchangeserver.adminops import anchor, audit
from pyexchangeserver.adminops.helperclient import HelperClient
from pyexchangeserver.store import create_db_engine, create_session_factory, init_schema

from .admin_helper_env import Box, call, make_box, running


def h(n: int) -> str:
    return hashlib.sha256(str(n).encode()).hexdigest()


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


@pytest.fixture
def sock_path(tmp_path: Path) -> Path:
    return tmp_path / "h.sock"


@pytest.fixture
def served(box: Box, sock_path: Path) -> Iterator[Box]:
    with running(box.cfg, sock_path):
        yield box


def lines(box: Box) -> list[str]:
    return box.cfg.anchor_file.read_text(encoding="utf-8").splitlines()


def test_an_anchor_is_appended_to_a_private_file(served: Box, sock_path: Path) -> None:
    reply = call(sock_path, "audit-anchor", {"id": 7, "hash": h(7)})
    assert reply["ok"] is True
    path = served.cfg.anchor_file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    (line,) = lines(served)
    row_id, row_hash, stamp = line.split()
    assert (row_id, row_hash) == ("7", h(7)) and stamp.endswith("Z")
    assert call(sock_path, "audit-anchor", {"id": 9, "hash": h(9)})["ok"]
    assert [ln.split()[0] for ln in lines(served)] == ["7", "9"]


def test_the_file_only_grows(served: Box, sock_path: Path) -> None:
    for n in (1, 2, 3):
        call(sock_path, "audit-anchor", {"id": n, "hash": h(n)})
    before = served.cfg.anchor_file.read_bytes()
    call(sock_path, "audit-anchor", {"id": 4, "hash": h(4)})
    assert served.cfg.anchor_file.read_bytes().startswith(before)


@pytest.mark.parametrize(
    "args",
    [
        {"id": 0, "hash": h(1)},
        {"id": -1, "hash": h(1)},
        {"id": 2**53 + 1, "hash": h(1)},
        {"id": "5", "hash": h(1)},
        {"id": True, "hash": h(1)},
        {"id": 5, "hash": h(1).upper()},
        {"id": 5, "hash": h(1)[:-1]},
        {"id": 5, "hash": h(1) + "0"},
        {"id": 5, "hash": "x" * 64},
        {"id": 5, "hash": h(1) + "\n7 " + h(2)},
        {"id": 5},
        {"hash": h(1)},
        {"id": 5, "hash": h(1), "path": "/etc/passwd"},
    ],
)
def test_the_schema_is_strict(served: Box, sock_path: Path, args: dict) -> None:
    reply = call(sock_path, "audit-anchor", args)
    assert reply["ok"] is False and reply["error"] == "bad_request"
    assert not served.cfg.anchor_file.exists()


def test_ids_must_rise_and_not_jump(served: Box, sock_path: Path) -> None:
    assert call(sock_path, "audit-anchor", {"id": 10, "hash": h(10)})["ok"]
    for bad in (10, 9, 1):
        reply = call(sock_path, "audit-anchor", {"id": bad, "hash": h(bad)})
        assert reply["ok"] is False and reply["error"] == "rejected"
    far = 10 + helper.ANCHOR_MAX_JUMP + 1
    assert call(sock_path, "audit-anchor", {"id": far, "hash": h(far)})["error"] == "rejected"
    assert call(sock_path, "audit-anchor", {"id": 11, "hash": h(11)})["ok"]
    assert [ln.split()[0] for ln in lines(served)] == ["10", "11"]


def test_the_file_is_bounded(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helper, "ANCHOR_MAX_BYTES", 400)
    results = [helper.append_anchor(box.cfg, n, h(n)) for n in range(1, 12)]
    assert results[0][0] is True and results[-1] == (False, "the anchor file is full")
    assert box.cfg.anchor_file.stat().st_size <= 400 + 100


def test_a_symlinked_anchor_file_is_refused(box: Box, tmp_path: Path) -> None:
    box.cfg.state_dir.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "elsewhere"
    target.write_text("", encoding="utf-8")
    box.cfg.anchor_file.symlink_to(target)
    ok, why = helper.append_anchor(box.cfg, 1, h(1))
    assert ok is False and "open" in why
    assert target.read_text(encoding="utf-8") == ""


def test_the_list_returns_what_was_kept_oldest_first(served: Box, sock_path: Path) -> None:
    for n in (3, 5, 8):
        call(sock_path, "audit-anchor", {"id": n, "hash": h(n)})
    reply = call(sock_path, "audit-anchors")
    assert reply["ok"] and reply["data"]["anchors"] == [[3, h(3)], [5, h(5)], [8, h(8)]]


def test_the_list_is_thinned_but_keeps_the_first_and_the_last(box: Box) -> None:
    for n in range(1, 1201):
        assert helper.append_anchor(box.cfg, n, h(n))[0]
    got = helper.read_anchors(box.cfg)
    assert len(got) == helper.ANCHOR_LIST_LIMIT
    assert got[0][0] == 1 and got[-1][0] == 1200
    assert [i for i, _ in got] == sorted(i for i, _ in got)


def test_malformed_lines_in_the_file_are_skipped(box: Box) -> None:
    helper.append_anchor(box.cfg, 1, h(1))
    with box.cfg.anchor_file.open("a", encoding="utf-8") as fh:
        fh.write("garbage\n2 nothex 2026-01-01T00:00:00Z\n")
    helper.append_anchor(box.cfg, 3, h(3))
    assert [i for i, _ in helper.read_anchors(box.cfg)] == [1, 3]


def test_the_helpers_own_revert_row_is_anchored(box: Box) -> None:
    done, _ = helper.revert_settings(box.cfg)
    assert done
    (anchor_id, anchor_hash) = helper.read_anchors(box.cfg)[-1]
    import sqlite3

    row = (
        sqlite3.connect(box.database)
        .execute("select id, hash from admin_audit order by id desc limit 1")
        .fetchone()
    )
    assert (anchor_id, anchor_hash) == tuple(row)


async def test_the_whole_way_a_row_the_server_commits_is_anchored_and_a_cut_is_found(
    box: Box, sock_path: Path, tmp_path: Path
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'server2.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with running(box.cfg, sock_path):
        sender = anchor.install(str(sock_path))
        try:
            with factory() as s:
                for n in range(5):
                    audit.record(s, action="grant-admin", target=f"u{n}@x.test")
                    s.commit()
            sender.close()  # sends what is queued
            client = HelperClient(str(sock_path))
            anchors = await anchor.fetch(client)
            assert anchors is not None and len(anchors) == 5
            with factory() as s:
                assert audit.verify(s, anchors).ok
                s.execute(text("DELETE FROM admin_audit WHERE id > 3"))
                s.commit()
                result = audit.verify(s, anchors)
            assert not result.ok and result.bad_id == 4
        finally:
            audit.set_anchor_sink(None)
            engine.dispose()


async def test_fetch_is_none_when_the_helper_is_not_there(tmp_path: Path) -> None:
    assert await anchor.fetch(HelperClient(str(tmp_path / "none.sock"))) is None


def test_a_sender_without_a_helper_drops_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sender = anchor.AnchorSender(
        str(tmp_path / "none.sock"), clock=iter(range(0, 10000, 1)).__next__
    )
    for n in range(1, 4):
        sender.submit(n, h(n))
    sender.close()
    assert sender.dropped == 3
    assert caplog.text.count("was not delivered") == 1  # rate limited


def test_a_full_queue_drops_without_blocking(tmp_path: Path) -> None:
    import threading

    gate = threading.Event()

    def slow(_i: int, _h: str) -> None:
        gate.wait(5)

    sender = anchor.AnchorSender(send=slow)
    for n in range(1, anchor.QUEUE_SIZE + 50):
        sender.submit(n, h(n))
    assert sender.dropped >= 40
    gate.set()
    sender.close()
