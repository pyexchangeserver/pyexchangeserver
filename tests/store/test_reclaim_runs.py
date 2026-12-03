"""The deferred reclaim runs, is bounded, and is watched.

Since the accessor a blob whose last reference goes stays in the file as garbage (``refs = 0``) and
nothing deleted it: deleted mail stayed in the live database until something did (a delete had
zeroed it inside its own commit before, and a send's commit zeroed 107 MiB of a deleted draft under
the write lock). These tests cover its running. What is held here (the monitor's check is
``tests/ops/test_ops_blob_garbage.py``):

* **Where it runs** (``store/garbage.py``). In the relay's loop at every pass, after the sends; at
  once when a commit made more than a mebibyte of garbage (the relay's ``wake``); and once at
  start-up, before the server takes mail. Each is its own write transactions on the write factory,
  off the event loop. A failed pass is logged and the loop goes on; a stop ends a pass at a batch
  boundary. The log lines carry counts and bytes.
* **How a kick knows** without a query in every commit: a flush that deleted a row of the three
  tables that refer to a blob, or changed the reference, asks the database for the garbage it
  holds, once, with a bounded query; any other commit asks nothing.
* **One deleter**. ``blobstore.reclaim``'s loop is the loop of ``unshare-blobs``'s
  reclaim too: the look under the lock, the skipped blobs, the batch bounds and the counts are one
  set of rules, ``delete_garbage``'s.
* **Bounded.** A batch is at most 64 MiB, ends after the blob that makes it cross its lock budget,
  and the pass yields the lock between batches for longer than SQLite's busy handler sleeps.
* **No zeroed page in a commit.** The WAL probe: the commit of a send, of a delete and of an Empty
  Trash writes no all-zero page (``secure_delete`` writes the pages of a deleted blob as zeros);
  the pass writes them afterwards.
* **Watched.** Every blob carries the time its count last reached zero (``garbage_since``, stamped
  by a trigger of the blob store itself, so it is there whether or not the reclaimer runs).

The tests say which of them fail on 897e36c (the code before this item) in the report of the item.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from blob_schema_support import Db, make_db
from pyexchangeserver import __main__ as server_main
from pyexchangeserver.admin.empty_mailbox import empty_mailbox
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    blobstore,
    create_db_engine,
    create_item,
    create_session_factory,
    delete_item,
    remove_attachment,
    session_scope,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_one_reading import rig_for as rig_for  # noqa: F401
from store.test_accessor import Box, fetch, make_item, random_bytes, row
from store.test_accessor import box as box
from write_lock_probe import WriteTransaction, lock_probe

KIB = 1024
MIB = 1024 * KIB


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


@pytest.fixture
def garbage() -> ModuleType:
    """``pyexchangeserver.store.garbage``, the server's side of the reclaim: imported when a test
    asks for it, so that each test that needs it fails by itself on the code before this item."""
    return importlib.import_module("pyexchangeserver.store.garbage")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _a_roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """``unshare-blobs`` waits while the disk is above 85 %: whatever the box this runs on holds,
    it sees a disk that is 10 % full (in real sizes, in the shape of ``shutil``'s own)."""
    gib = 1 << 30
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(100 * gib, 10 * gib, 90 * gib)
    )


def blobs(db: Db) -> list[tuple[int, int, int]]:
    """``(id, size, refs)`` of every blob."""
    return [(int(i), int(s), int(r)) for i, s, r in fetch(db, "SELECT id, size, refs FROM blob")]


def garbage_count(db: Db) -> int:
    return int(fetch(db, "SELECT count(*) FROM blob WHERE refs = 0")[0][0])


def audited(db: Db) -> blobstore.AuditReport:
    with session_scope(db.factory) as session:
        return blobstore.audit(session)


def message(unique: str, size: int = 2000) -> bytes:
    """A message whose body is its own: ``unique`` and filler, never equal to another's."""
    return f"Subject: {unique}\r\n\r\n".encode() + (unique.encode() + b" ") * (size // len(unique))


def big_message(seed: int, size: int) -> bytes:
    """A message of ``size`` bytes whose body is random: no run of zeros, and its own."""
    return b"Subject: big\r\n\r\n" + random_bytes(size - 15, seed)


def delete_by_id(box: Box, item_id: int) -> None:
    with session_scope(box.db.factory) as session:
        delete_item(session, row(session, Item, item_id))


def garbage_of(box: Box, sizes: list[int]) -> list[int]:
    """Blobs of these sizes, all garbage: a message for each is made and deleted."""
    made = [
        make_item(box, b"Subject: x\r\n\r\n" + random_bytes(size, 1000 + n).replace(b"\n", b"z"))
        for n, size in enumerate(sizes)
    ]
    for item_id in made:
        delete_by_id(box, item_id)
    return made


def file_holds(db: Db, marker: bytes) -> bool:
    """Whether the database file, or its log, holds the start of ``marker`` (its first hundred
    bytes: a payload longer than a page is cut by the pointers of its overflow pages, and a run
    from the start of random bytes is its own) after a checkpoint that truncated the log: what an
    administrator or a thief of the disk sees."""
    with sqlite3.connect(db.path, isolation_level=None) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    start = marker[:100]
    found = start in db.path.read_bytes()
    wal = db.path.with_name(db.path.name + "-wal")
    return found or (wal.exists() and start in wal.read_bytes())


async def until(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    """Wait for ``predicate`` to hold: the tests order events, they do not time the box."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for an event"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# The WAL probe: the zeroed pages a transaction writes
# --------------------------------------------------------------------------- #

WAL_HEADER = 32
WAL_FRAME_HEADER = 24


def wal_frames(path: Path, existing: int) -> tuple[int, int]:
    """``(frames, frames of zeros)`` in the valid part of the database's log: every frame whose
    salts are the log's, until the first that is not. ``secure_delete`` writes each page it frees as
    a page of zeros, so a deleted blob of N pages is N such frames; the data of a message, random
    or base64, has none. Only a page that was in the file before (one of its first ``existing``) is
    counted as zeroed: a page the window added to the end of the file may be written blank on its
    way to being filled, and is no page that anything freed."""
    wal = path.with_name(path.name + "-wal")
    if not wal.exists():
        return 0, 0
    frames = zeros = 0
    with wal.open("rb") as log:
        header = log.read(WAL_HEADER)
        if len(header) < WAL_HEADER:
            return 0, 0
        page_size = struct.unpack(">I", header[8:12])[0]
        salt = header[16:24]
        blank = bytes(page_size)
        while True:
            frame = log.read(WAL_FRAME_HEADER + page_size)
            if len(frame) < WAL_FRAME_HEADER + page_size or frame[8:16] != salt:
                break
            frames += 1
            number = struct.unpack(">I", frame[:4])[0]
            zeros += number <= existing and frame[WAL_FRAME_HEADER:] == blank
    return frames, zeros


@dataclass
class Wal:
    """What the log held over a window: its frames, and the frames of zeros among them."""

    frames: int = 0
    zeros: int = 0

    @property
    def mib(self) -> float:
        return self.frames * 4096 / MIB


@contextmanager
def wal_window(engine: Engine, path: Path) -> Iterator[Wal]:
    """A window over the database's log: it is emptied first (a ``TRUNCATE`` checkpoint) and no
    connection checkpoints during the window, so every frame the window's commits write is still
    there at its end to be counted (``wal_autocheckpoint`` restarts the log otherwise)."""

    def no_checkpoint(dbapi: Any, _record: Any) -> None:
        dbapi.execute("PRAGMA wal_autocheckpoint = 0")

    event.listen(engine, "connect", no_checkpoint)
    engine.dispose()  # (the connections made before have the default)
    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        existing = int(connection.execute("PRAGMA page_count").fetchone()[0])
    window = Wal()
    try:
        yield window
    finally:
        window.frames, window.zeros = wal_frames(path, existing)
        event.remove(engine, "connect", no_checkpoint)
        engine.dispose()


# --------------------------------------------------------------------------- #
# One deleter: delete_garbage and the loop around it
# --------------------------------------------------------------------------- #


def test_a_batch_ends_with_the_blob_that_makes_it_cross_its_lock_budget(box: Box) -> None:
    """A clock that moves a fifth of a second for each blob deleted (it stands for a loaded box):
    a batch with a budget of half a second stops after the third, says where to go on, and the
    next batch goes on from there. The blobs a batch does not reach are not touched."""
    garbage_of(box, [10 * KIB] * 6)
    deleted: list[int] = []

    @event.listens_for(box.db.engine, "before_cursor_execute")
    def count(_c, _cur, statement, *_rest):  # noqa: ANN001, ANN202
        if statement.startswith("DELETE FROM blob WHERE"):
            deleted.append(1)

    def clock() -> float:
        return 0.2 * len(deleted)

    with session_scope(box.db.factory) as session:
        first = blobstore.delete_garbage(
            session, max_bytes=MIB, max_blobs=100, max_seconds=0.5, clock=clock
        )
    assert (first.deleted, first.more) == (3, True)
    with session_scope(box.db.factory) as session:
        second = blobstore.delete_garbage(
            session,
            after=first.last_id,
            max_bytes=MIB,
            max_blobs=100,
            max_seconds=0.5,
            clock=lambda: 0.0,  # (a batch that never crosses its budget takes what is left)
        )
    assert (second.deleted, second.more) == (3, False)
    assert garbage_count(box.db) == 0


def test_a_batch_always_deletes_at_least_one_blob(box: Box) -> None:
    garbage_of(box, [10 * KIB] * 3)
    with session_scope(box.db.factory) as session:
        batch = blobstore.delete_garbage(session, max_bytes=MIB, max_blobs=100, max_seconds=0.0)
    assert (batch.deleted, batch.more) == (1, True)


def test_a_batch_without_a_budget_is_what_it_was(box: Box) -> None:
    garbage_of(box, [10 * KIB] * 4)
    with session_scope(box.db.factory) as session:
        batch = blobstore.delete_garbage(session, max_bytes=MIB, max_blobs=100)
    assert (batch.deleted, batch.more) == (4, False)


def test_the_defaults_of_a_batch_are_the_ones_the_item_names() -> None:
    assert blobstore.RECLAIM_BATCH_BYTES == 64 * MIB
    assert 0 < blobstore.RECLAIM_BATCH_SECONDS <= 0.5, "a batch holds the lock about half a second"
    assert blobstore.RECLAIM_BATCH_BLOBS == 200
    # SQLite's busy handler sleeps 1, 2, 5, 10, 15, 20, 25, 25, 25, 50, 50 and then 100 ms between
    # two looks at the lock: a pause longer than that lets a writer that waited through a batch
    # take the lock before the next one asks for it
    assert blobstore.RECLAIM_PAUSE_SECONDS > 0.1


def test_the_run_pauses_between_batches_and_the_lock_is_free_while_it_does(box: Box) -> None:
    """The lock is let go at each commit and not asked for again until the pause is over: a second
    connection gets it, without waiting, during every pause. (The pause is not taken before the
    first batch.)"""
    garbage_of(box, [40 * KIB] * 4)
    free: list[bool] = []
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        other = sqlite3.connect(box.db.path, isolation_level=None, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        finally:
            other.close()

    done = blobstore.reclaim(box.db.factory, max_bytes=60 * KIB, pause=0.25, sleep=sleep)
    assert done.batches == 4
    # three pauses between the four batches, and one before the look that finds none
    assert slept == [0.25] * 4
    assert free == [True] * 4


def test_a_writer_that_waited_through_a_batch_gets_the_lock_before_the_next_batch(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real writer arrives while batch 2 holds the lock, and is the next to hold it: between the
    commit of batch 2 and the start of batch 3 (the order of the lock probe's record; no duration
    is asserted). The pause is half a second here so that a box that is busy cannot make the
    writer miss it; the default is pinned above."""
    garbage_of(box, [40 * KIB] * 6)
    waiting = threading.Event()
    arrived = threading.Event()
    calls = [0]
    real = blobstore.delete_garbage

    def delete_garbage(*args: Any, **named: Any) -> Any:
        calls[0] += 1
        if calls[0] == 2:
            arrived.set()  # the writer is let go ...
            assert waiting.wait(10), "the writer never asked for the lock"
            time.sleep(0.05)  # ... and is inside SQLite's busy handler by now
        return real(*args, **named)

    writer_thread: list[int] = []

    def writer() -> None:
        writer_thread.append(threading.get_ident())
        arrived.wait(10)
        with session_scope(box.db.factory) as session:
            session.execute(text("UPDATE item SET is_read = is_read"))  # (a write)

    @event.listens_for(box.db.engine, "before_cursor_execute")
    def asks(_c, _cur, statement, *_rest):  # noqa: ANN001, ANN202
        if statement == "BEGIN IMMEDIATE" and writer_thread == [threading.get_ident()]:
            waiting.set()

    mine = threading.Thread(target=writer)
    mine.start()
    monkeypatch.setattr(blobstore, "delete_garbage", delete_garbage)
    with lock_probe() as probe:
        done = blobstore.reclaim(box.db.factory, max_bytes=60 * KIB, pause=0.5)
        mine.join(30)
    assert not mine.is_alive() and done.batches == 6

    transactions: list[WriteTransaction] = probe.transactions
    theirs = [t for t in transactions if t.thread == writer_thread[0]]
    ours = [t for t in transactions if t.thread == threading.get_ident() and t.end == "commit"]
    assert theirs, "the probe did not see the writer"
    gets_in = theirs[-1].acquired_at
    assert not [t for t in ours if t.acquired_at < gets_in < (t.released_at or 0)], (
        "the writer got the lock while a batch held it?"
    )
    before = [t for t in ours if t.released_at is not None and t.released_at <= gets_in]
    after = [t for t in ours if t.acquired_at >= gets_in]
    assert len(before) == 2 and after, (
        f"{len(before)} batches ran before the writer that came during the second got in"
    )


def test_a_run_stops_at_a_batch_boundary(box: Box) -> None:
    garbage_of(box, [40 * KIB] * 5)
    stops = [False]

    def stop() -> bool:
        return stops[0]

    def sleep(_seconds: float) -> None:
        stops[0] = True  # asked during the pause after batch one

    done = blobstore.reclaim(box.db.factory, max_bytes=60 * KIB, pause=0.01, sleep=sleep, stop=stop)
    assert (done.blobs, done.batches, done.unfinished) == (1, 1, True)
    assert garbage_count(box.db) == 4, "the rest is left for the next run"
    assert blobstore.reclaim(box.db.factory).blobs == 4


def test_a_run_ends_between_two_batches_when_its_time_is_up(box: Box) -> None:
    """A budget for the whole run (the start-up pass's): looked at between batches, never inside
    one."""
    garbage_of(box, [40 * KIB] * 5)
    now = [0.0]

    def sleep(_seconds: float) -> None:
        now[0] += 1.0

    done = blobstore.reclaim(
        box.db.factory,
        max_bytes=60 * KIB,
        pause=0.01,
        sleep=sleep,
        budget=2.5,
        clock=lambda: now[0],
    )
    assert done.unfinished and 2 <= done.batches <= 3
    assert garbage_count(box.db) == 5 - done.blobs


def test_a_run_that_is_not_told_to_confirm_does_not_look_again(box: Box) -> None:
    """``unshare-blobs`` stops after the batch that says nothing is left (the server is stopped, so
    nothing can have become garbage meanwhile); the server's run looks once more."""
    garbage_of(box, [10 * KIB] * 3)
    began: list[str] = []
    original = blobstore.session_scope

    def watched(factory):  # noqa: ANN001, ANN202
        began.append("begin")
        return original(factory)

    blobstore.session_scope = watched  # type: ignore[assignment]
    try:
        blobstore.reclaim(box.db.factory, confirm_empty=False)
        assert began == ["begin"]
        garbage_of(box, [10 * KIB] * 3)
        began.clear()
        blobstore.reclaim(box.db.factory)
        assert began == ["begin", "begin"]
    finally:
        blobstore.session_scope = original  # type: ignore[assignment]


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the state of the garbage name it"
)
def test_the_state_of_the_garbage_tells_what_goes_and_what_is_skipped(box: Box) -> None:
    kept = make_item(box, message("kept"), (b"kept file",))
    gone = make_item(box, message("gone", 6000))
    delete_by_id(box, gone)
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=kept)[0][0]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    with session_scope(box.db.factory) as session:
        state = blobstore.garbage_state(session)
    (size,) = [s for i, s, r in blobs(box.db) if r == 0 and i != victim]
    assert (state.blobs, state.bytes, state.skipped) == (1, size, 1)


def test_the_garbage_a_commit_made_is_asked_for_up_to_a_limit(box: Box) -> None:
    garbage_of(box, [300 * KIB, 300 * KIB, 300 * KIB, 300 * KIB])
    with session_scope(box.db.factory) as session:
        assert blobstore.reclaimable_bytes(session, up_to=MIB) >= MIB
        assert blobstore.reclaimable_bytes(session, up_to=2 * MIB) < 2 * MIB
        assert blobstore.reclaimable_bytes(session, up_to=100) >= 100


def test_a_batch_zeroes_the_pages_it_frees_whatever_the_build_does_by_default(box: Box) -> None:
    """``secure_delete`` is compiled into this box's SQLite; a build without it would leave a
    deleted message's bytes in the free pages. The batch asks for it itself, and gives the
    connection back as it found it."""
    marker = random_bytes(8000, 41)
    delete_by_id(box, make_item(box, b"Subject: m\r\n\r\n" + marker))
    assert file_holds(box.db, marker)
    with session_scope(box.db.factory) as session:
        connection = session.connection()
        connection.exec_driver_sql("PRAGMA secure_delete = OFF")  # (a build without it)
        done = blobstore.delete_garbage(session, max_bytes=MIB, max_blobs=10)
        assert done.deleted == 1
        assert connection.exec_driver_sql("PRAGMA secure_delete").scalar() == 0, "put back"
    assert not file_holds(box.db, marker), "the pages were not overwritten"


def test_unshare_blobs_deletes_with_the_loop_of_the_server_and_its_bounds(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second deleter (``unshare-blobs``) is the first one run with other bounds: its
    reclaim is a call of ``blobstore``'s own loop, with the 8 MiB / 200 blob slices it always had,
    its pause and its disk wait, not a loop of its own."""
    from pyexchangeserver.admin import blobs as admin_blobs

    garbage_of(box, [10 * KIB] * 3)
    calls: list[dict[str, Any]] = []
    real = blobstore.run_reclaim

    def spy(transact: Any, **named: Any) -> Any:
        calls.append(named)
        return real(transact, **named)

    monkeypatch.setattr(blobstore, "run_reclaim", spy)
    with admin_blobs.open_engines(box.db.url) as engines:
        report = admin_blobs.unshare(engines, limits=admin_blobs.Limits(pause=0))
    assert report.ok and report.garbage_deleted == 3
    (named,) = calls
    assert named["max_bytes"] == admin_blobs.GARBAGE_SLICE_BYTES == 8 * MIB
    assert named["max_blobs"] == admin_blobs.GARBAGE_SLICE_BLOBS == 200
    assert named["confirm_empty"] is False
    assert garbage_count(box.db) == 0


@pytest.mark.no_blob_audit(
    reason="counts two blobs that rows refer to at zero, to see the server's run and "
    "unshare-blobs skip the same ones"
)
def test_the_server_and_unshare_blobs_skip_the_same_blobs(box: Box) -> None:
    """One rule under the lock: a blob counted at zero that a row refers to is left, and named, by
    the server's run and by ``unshare-blobs``'s reclaim (the id lists are the same), and the
    report of the second says what to do."""
    from pyexchangeserver.admin import blobs as admin_blobs

    kept = [make_item(box, message(f"kept {n}", 3000)) for n in range(3)]
    gone = make_item(box, message("gone", 3000))
    delete_by_id(box, gone)
    victims = [
        fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=item)[0][0] for item in kept
    ]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id IN (?, ?)", victims[:2])
    server = blobstore.reclaim(box.db.factory)
    assert sorted(server.skipped) == sorted(victims[:2]) and server.blobs == 1
    garbage_of(box, [10 * KIB])
    with admin_blobs.open_engines(box.db.url) as engines:
        report = admin_blobs.UnshareReport()
        admin_blobs._reclaim(engines, admin_blobs.Limits(pause=0), admin_blobs.Hooks(), report)
    assert sorted(report.skipped_blobs) == sorted(server.skipped)
    assert report.garbage_kept == 2 and report.garbage_deleted == 1
    assert any("repair-blobs" in line for line in report.lines())
    assert fetch(box.db, f"SELECT count(*) FROM blob WHERE id IN ({victims[0]}, {victims[1]})") == [
        (2,)
    ]


# --------------------------------------------------------------------------- #
# The pass: what each kind of delete leaves, reclaimed by the next pass
# --------------------------------------------------------------------------- #


def a_deleted_message(box: Box) -> tuple[list[bytes], int]:
    body, file = random_bytes(6000, 11), random_bytes(5000, 12)
    delete_by_id(box, make_item(box, b"Subject: d\r\n\r\n" + body, (file,)))
    return [body, file], 2


def a_replaced_draft(box: Box) -> tuple[list[bytes], int]:
    old, new, file = random_bytes(6000, 21), random_bytes(6000, 22), random_bytes(5000, 23)
    draft = make_item(box, b"Subject: p\r\n\r\n" + old, (file,), folder="drafts")
    with session_scope(box.db.factory) as session:
        row(session, Item, draft).mime_blob = b"Subject: p\r\n\r\n" + new
    return [old], 1


def a_settled_send(box: Box) -> tuple[list[bytes], int]:
    body = random_bytes(6000, 31)
    with session_scope(box.db.factory) as session:
        queued = OutboundMessage(
            envelope_from="a@b", envelope_to="[]", mime_blob=b"Subject: q\r\n\r\n" + body
        )
        session.add(queued)
        session.flush()
        queued_id = queued.id
    with session_scope(box.db.factory) as session:
        row(session, OutboundMessage, queued_id).mime_blob = b""  # (the relay's final settle)
    return [body], 1


def a_detached_file(box: Box) -> tuple[list[bytes], int]:
    file = random_bytes(7000, 41)
    item = make_item(box, message("with a file"), (file, b"another file"))
    with session_scope(box.db.factory) as session:
        first = row(session, Item, item).attachments[0]
        remove_attachment(session, first)
    return [file], 1


def a_bulk_delete(box: Box) -> tuple[list[bytes], int]:
    """``pyexchange-admin empty-mailbox``: Core DELETEs, counted by the triggers all the same."""
    body, file = random_bytes(6000, 51), random_bytes(5000, 52)
    make_item(box, b"Subject: b\r\n\r\n" + body, (file,))
    result = empty_mailbox(box.db.factory, box.mailbox_id, datetime.now(UTC) + timedelta(days=1))
    assert result.removed_items == 1
    return [body, file], 2


MAKERS = {
    "a deleted message": a_deleted_message,
    "a replaced draft": a_replaced_draft,
    "a settled send": a_settled_send,
    "a detached file": a_detached_file,
    "a bulk delete (empty-mailbox)": a_bulk_delete,
}


@pytest.mark.parametrize("maker", list(MAKERS))
def test_the_pass_reclaims_what_each_kind_of_delete_leaves_and_the_bytes_are_gone_from_the_file(
    box: Box, garbage: ModuleType, maker: str
) -> None:
    markers, expected = MAKERS[maker](box)
    assert garbage_count(box.db) == expected
    assert all(file_holds(box.db, marker) for marker in markers), "garbage until a pass runs"

    result = garbage.Reclaimer(box.db.factory).pass_now()

    assert result is not None and result.blobs == expected and result.skipped == ()
    assert garbage_count(box.db) == 0 and audited(box.db).ok
    assert not any(file_holds(box.db, marker) for marker in markers)


def test_the_look_before_a_pass_uses_the_read_only_factory(box: Box, garbage: ModuleType) -> None:
    """The relay has the read-only factory: with it a pass that has nothing to delete never asks
    for the write lock, and one that has takes it for its batches only."""
    from pyexchangeserver.store import create_read_only_engine, create_read_session_factory

    make_item(box, message("only"), (b"a file",))
    read_engine = create_read_only_engine(box.db.url)
    try:
        reader = create_read_session_factory(read_engine)
        reclaimer = garbage.Reclaimer(box.db.factory, read_factory=reader)
        with lock_probe() as probe:
            assert reclaimer.pass_now() is None
        assert probe.transactions == [], "an idle pass asks for the write lock"
        a_deleted_message(box)
        with lock_probe() as probe:
            result = reclaimer.pass_now()
        assert result is not None and result.blobs == 2
        assert [t.end for t in probe.transactions] == ["commit", "commit"], "a batch, a look"
    finally:
        read_engine.dispose()


def test_a_blob_put_again_between_its_last_reference_going_and_a_batch_is_kept(
    box: Box, garbage: ModuleType
) -> None:
    """Two blobs are garbage; between the first batch and the second a message that is the second
    one again is stored: its ``put`` finds the garbage blob and takes a reference, and the batch
    that follows looks again under the lock and keeps it."""
    again = message("again", 5000)
    first = make_item(box, message("first", 5000))
    second = make_item(box, again)
    delete_by_id(box, first)
    delete_by_id(box, second)
    assert garbage_count(box.db) == 2
    resurrected: list[int] = []

    def sleep(_seconds: float) -> None:
        resurrected.append(make_item(box, again))  # (the pause between the two batches)

    done = blobstore.reclaim(box.db.factory, max_bytes=1, pause=0.01, sleep=sleep)
    assert resurrected and done.blobs == 1, "the one that was not put again went"
    assert garbage_count(box.db) == 0
    with session_scope(box.db.factory) as session:
        item = row(session, Item, resurrected[0])
        assert item.mime_blob == again, "the message is whole"
    assert audited(box.db).ok


@pytest.mark.no_blob_audit(
    reason="counts two blobs that rows refer to at zero, to see a pass skip, log and keep them"
)
def test_a_wrongly_low_count_is_skipped_logged_and_nothing_referred_to_is_deleted(
    box: Box, garbage: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    raw = message("referred", 3000)
    item_id = make_item(box, raw, (b"referred file",))
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=item_id)[0][0]
    delete_by_id(box, make_item(box, message("goes", 3000)))
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    reclaimer = garbage.Reclaimer(box.db.factory)
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        result = reclaimer.pass_now()
    assert result is not None and result.blobs == 1 and result.skipped == (victim,)
    assert fetch(box.db, "SELECT count(*) FROM blob WHERE id = :i", i=victim) == [(1,)]
    with session_scope(box.db.factory) as session:
        assert row(session, Item, item_id).mime_blob == raw
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert said == [
        "reclaim: 1 blob counted at no reference but referred to by a row, left alone "
        "(a wrong count: run pyexchange-admin repair-blobs)"
    ], "a count and what to do, no id"
    # the same count is not said again at every pass; a different one is
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert reclaimer.pass_now() is None
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        other = make_item(box, message("another", 3000))
        other_blob = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=other)[0][0]
        with sqlite3.connect(box.db.path, isolation_level=None) as connection:
            connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (other_blob,))
        assert reclaimer.pass_now() is None
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(said) == 1 and "2 blobs" in said[0], said


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the foreign key refuse its delete"
)
def test_the_foreign_keys_refuse_a_delete_the_look_would_have_let_through(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever a bug in the look under the lock would do (here a look that never sees a
    reference), a blob that a row refers to cannot be deleted: the reference is a foreign key. The
    batch fails whole and nothing is lost."""
    raw = message("fk", 3000)
    item_id = make_item(box, raw)
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=item_id)[0][0]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    with monkeypatch.context() as patch:
        patch.setattr(blobstore, "_referred", lambda _connection, _blob_id: False)
        with pytest.raises(Exception, match="FOREIGN KEY"):
            blobstore.reclaim(box.db.factory)
    with session_scope(box.db.factory) as session:
        assert row(session, Item, item_id).mime_blob == raw
    assert fetch(box.db, "SELECT count(*) FROM blob WHERE id = :i", i=victim) == [(1,)]


def test_a_pass_is_logged_with_counts_and_bytes_only(
    box: Box, garbage: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    a_deleted_message(box)
    a_replaced_draft(box)
    with caplog.at_level(logging.DEBUG, logger="pyexchangeserver"):
        result = garbage.Reclaimer(box.db.factory).pass_now()
    assert result is not None and result.blobs == 3
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("pyexchangeserver")]
    assert lines == [f"reclaim: 3 blobs ({result.bytes:,} bytes) deleted in 1 batch"], lines


def test_a_failed_pass_is_logged_and_the_next_one_works(
    box: Box, garbage: ModuleType, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_deleted_message(box)
    reclaimer = garbage.Reclaimer(box.db.factory)
    real = blobstore.reclaim
    calls = [0]

    def failing(*args: Any, **named: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **named)

    monkeypatch.setattr(blobstore, "reclaim", failing)
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert asyncio.run(reclaimer.run_pass()) is None
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "reclaim" in errors[0].getMessage()
    assert garbage_count(box.db) == 2
    result = asyncio.run(reclaimer.run_pass())
    assert result is not None and result.blobs == 2 and garbage_count(box.db) == 0


def test_the_pass_runs_with_the_bounds_of_the_item(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_deleted_message(box)
    seen: dict[str, Any] = {}
    real = blobstore.reclaim

    def spy(factory: Any, **named: Any) -> Any:
        seen.update(named)
        return real(factory, **named)

    monkeypatch.setattr(blobstore, "reclaim", spy)
    garbage.Reclaimer(box.db.factory).pass_now()
    assert seen["max_bytes"] == 64 * MIB
    assert seen["max_blobs"] == blobstore.RECLAIM_BATCH_BLOBS
    assert seen["max_seconds"] == blobstore.RECLAIM_BATCH_SECONDS
    assert seen["pause"] == blobstore.RECLAIM_PAUSE_SECONDS


async def test_a_pass_of_the_loop_and_the_start_up_pass_work_for_half_a_minute_at_the_most(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backlog is taken a pass at a time: the loop goes back to its sends after the budget, and
    the server does not wait for more than that before it takes mail."""
    a_deleted_message(box)
    budgets: list[float | None] = []
    real = blobstore.reclaim

    def spy(factory: Any, **named: Any) -> Any:
        budgets.append(named["budget"])
        return real(factory, **named)

    monkeypatch.setattr(blobstore, "reclaim", spy)
    await garbage.Reclaimer(box.db.factory).run_pass()
    a_deleted_message(box)
    garbage.reclaim_at_startup(box.db.factory)
    assert budgets == [garbage.PASS_BUDGET_SECONDS, garbage.STARTUP_BUDGET_SECONDS]
    assert budgets == [30.0, 30.0]


def test_a_pass_stopped_in_its_pause_ends_at_the_batch_it_is_after(
    box: Box, garbage: ModuleType
) -> None:
    garbage_of(box, [40 * KIB] * 4)
    stop = threading.Event()
    reclaimer = garbage.Reclaimer(box.db.factory, max_bytes=60 * KIB, pause=30.0)
    finished: list[Any] = []
    thread = threading.Thread(target=lambda: finished.append(reclaimer.pass_now(stop)))
    thread.start()
    deadline = time.monotonic() + 30
    while garbage_count(box.db) == 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()  # (it is in its pause of thirty seconds now, or about to be)
    thread.join(30)
    assert not thread.is_alive(), "the pass did not stop at its batch boundary"
    (result,) = finished
    assert result.unfinished and 1 <= result.batches <= 2
    assert garbage_count(box.db) == 4 - result.blobs


# --------------------------------------------------------------------------- #
# The relay's loop
# --------------------------------------------------------------------------- #


class Sink:
    """A sender that notes what it was given, and where it fell among the other events."""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def __call__(self, envelope_from: str, recipients: list[str], mime: bytes) -> Any:
        from pyexchangeserver.smtp.outbound import Disposition, RecipientOutcome

        self.events.append("send")
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}


def queue_mail(factory: sessionmaker[Session]) -> None:
    from pyexchangeserver.store.models import OutboundState

    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                envelope_from="a@b.c",
                envelope_to='["x@example.org"]',
                mime_blob=b"Subject: q\r\n\r\nbody",
                state=OutboundState.QUEUED,
            )
        )


async def test_the_loop_reclaims_at_every_pass_after_the_sends(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    queue_mail(box.db.factory)
    original = garbage.Reclaimer.pass_now

    def recording(self: Any, *args: Any, **named: Any) -> Any:
        events.append("reclaim")
        return original(self, *args, **named)

    monkeypatch.setattr(garbage.Reclaimer, "pass_now", recording)
    relay = OutboundRelay(box.db.factory, Sink(events))
    task = asyncio.create_task(relay.run(60.0))
    try:
        await until(lambda: "reclaim" in events)
        assert events[:2] == ["send", "reclaim"], "the pass reclaims after the sends"
        relay.wake()
        relay.wake()
        await until(lambda: events.count("reclaim") >= 2)
    finally:
        task.cancel()


@pytest.mark.parametrize("maker", list(MAKERS))
async def test_the_next_pass_of_the_loop_reclaims_what_each_kind_of_delete_leaves(
    box: Box, garbage: ModuleType, maker: str
) -> None:
    """The five kinds of garbage of the item, left while the loop waits for its interval (sixty
    seconds, which never comes in the test): the next pass is the one the ``wake`` earns, and the
    bytes are gone from the file after it."""
    relay = OutboundRelay(box.db.factory, Sink([]))
    task = asyncio.create_task(relay.run(60.0))
    try:
        await asyncio.sleep(0.2)  # the first pass is over, the loop waits
        markers, expected = await asyncio.to_thread(MAKERS[maker], box)
        # (a bulk delete by SQL, a settle and a small delete are not kicked: the loop takes them)
        relay.wake()
        await until(lambda: garbage_count(box.db) == 0)
    finally:
        task.cancel()
    assert expected >= 1 and audited(box.db).ok
    assert not any(file_holds(box.db, marker) for marker in markers)


async def test_the_loop_reclaims_what_the_last_pass_left_and_goes_on_after_a_failed_one(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    a_deleted_message(box)
    real = garbage.Reclaimer.pass_now
    calls = [0]

    def flaky(self: Any, *args: Any, **named: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("the first pass fails")
        return real(self, *args, **named)

    monkeypatch.setattr(garbage.Reclaimer, "pass_now", flaky)
    relay = OutboundRelay(box.db.factory, Sink([]))
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        task = asyncio.create_task(relay.run(0.05))  # (a short interval: the retry)
        try:
            await until(lambda: garbage_count(box.db) == 0)
        finally:
            task.cancel()
    assert calls[0] >= 2
    assert any(r.levelno == logging.ERROR and "reclaim" in r.getMessage() for r in caplog.records)


async def test_cancelling_the_loop_stops_a_pass_that_is_running(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    started = threading.Event()
    over = threading.Event()

    def long_pass(self: Any, stop: threading.Event | None = None, **named: Any) -> None:
        seen["stop"] = stop
        started.set()
        assert stop is not None and stop.wait(30), "the pass was never told to stop"
        over.set()

    monkeypatch.setattr(garbage.Reclaimer, "pass_now", long_pass)
    relay = OutboundRelay(box.db.factory, Sink([]))
    task = asyncio.create_task(relay.run(60.0))
    await until(started.is_set)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(over.wait, 30), "the thread was not told to stop"


# --------------------------------------------------------------------------- #
# The kick: a commit that made more than a mebibyte of garbage
# --------------------------------------------------------------------------- #


class Waker:
    """What a kick calls: it notes when, and what the database held then."""

    def __init__(self, path: Path | None = None) -> None:
        self.calls = 0
        self.path = path
        self.items_then: list[int] = []

    def ping(self) -> None:
        self.calls += 1
        if self.path is not None:
            with sqlite3.connect(self.path) as other:
                self.items_then.append(other.execute("SELECT count(*) FROM item").fetchone()[0])


def a_large_one(size: int) -> bytes:
    return big_message(77, size)


def kicked(garbage: ModuleType, box: Box) -> Waker:
    """A waker called after each commit that made more than a mebibyte of garbage through the box's
    factory (the hook holds it weakly: the caller keeps it)."""
    waker = Waker(box.db.path)
    garbage.add_garbage_waker(box.db.factory, waker.ping)
    return waker


def test_a_commit_that_made_over_a_mebibyte_of_garbage_calls_the_waker_after_the_commit(
    box: Box, garbage: ModuleType
) -> None:
    item = make_item(box, a_large_one(2 * MIB))
    waker = kicked(garbage, box)
    delete_by_id(box, item)
    assert waker.calls == 1
    assert waker.items_then == [0], "it is called after the commit: the delete is visible"


def test_a_commit_that_made_a_little_garbage_does_not(box: Box, garbage: ModuleType) -> None:
    item = make_item(box, a_large_one(200 * KIB))
    waker = kicked(garbage, box)
    delete_by_id(box, item)
    assert waker.calls == 0
    assert garbage_count(box.db) == 1, "it waits for the interval"


def test_small_deletes_in_one_commit_add_up(box: Box, garbage: ModuleType) -> None:
    """Three messages of 400 KiB (their own bodies) deleted by one commit are 1.2 MiB of garbage:
    one kick; one of them alone is not."""
    items = [make_item(box, big_message(90 + n, 400 * KIB)) for n in range(4)]
    waker = kicked(garbage, box)
    delete_by_id(box, items[3])
    assert waker.calls == 0
    with session_scope(box.db.factory) as session:
        for item in items[:3]:
            session.delete(row(session, Item, item))
    assert waker.calls == 1


@pytest.mark.parametrize(
    "path", ["a deleted message", "a replaced draft", "a settled send", "a detached file"]
)
def test_every_kind_of_commit_that_frees_a_blob_is_seen(
    box: Box, garbage: ModuleType, path: str
) -> None:
    big = a_large_one(2 * MIB)
    if path == "a deleted message":
        item = make_item(box, big)
        waker = kicked(garbage, box)
        delete_by_id(box, item)
    elif path == "a replaced draft":
        item = make_item(box, big, folder="drafts")
        waker = kicked(garbage, box)
        with session_scope(box.db.factory) as session:
            row(session, Item, item).mime_blob = message("replaced")
    elif path == "a settled send":
        with session_scope(box.db.factory) as session:
            queued = OutboundMessage(envelope_from="a@b", envelope_to="[]", mime_blob=big)
            session.add(queued)
            session.flush()
            queued_id = queued.id
        waker = kicked(garbage, box)
        with session_scope(box.db.factory) as session:
            row(session, OutboundMessage, queued_id).mime_blob = b""
    else:
        item = make_item(box, message("host"), (random_bytes(2 * MIB, 5),))
        waker = kicked(garbage, box)
        with session_scope(box.db.factory) as session:
            remove_attachment(session, row(session, Item, item).attachments[0])
    assert waker.calls == 1, path


def test_a_rolled_back_delete_does_not_call_it(box: Box, garbage: ModuleType) -> None:
    item = make_item(box, a_large_one(2 * MIB))
    waker = kicked(garbage, box)
    with pytest.raises(RuntimeError), session_scope(box.db.factory) as session:
        delete_item(session, row(session, Item, item))
        raise RuntimeError("the transaction fails")
    assert waker.calls == 0 and garbage_count(box.db) == 0


def test_deleting_one_of_two_copies_frees_nothing_and_does_not_call_it(
    box: Box, garbage: ModuleType
) -> None:
    raw = a_large_one(2 * MIB)
    first, _second = make_item(box, raw), make_item(box, raw)
    waker = kicked(garbage, box)
    delete_by_id(box, first)
    assert waker.calls == 0


def test_a_commit_that_drops_no_reference_asks_the_database_nothing(
    box: Box, garbage: ModuleType
) -> None:
    """The kick is not a query in every commit: a read, an insert, a flag, a move make no statement
    that looks at the garbage; only a flush that deletes a row that refers to a blob, or changes
    the reference, does (once)."""
    item = make_item(box, a_large_one(300 * KIB), (random_bytes(300 * KIB, 8),))
    kicked(garbage, box)
    statements: list[str] = []

    @event.listens_for(box.db.engine, "before_cursor_execute")
    def noted(_c, _cur, statement, *_rest):  # noqa: ANN001, ANN202
        statements.append(statement)

    with session_scope(box.db.factory) as session:
        row(session, Item, item)  # a read
    with session_scope(box.db.factory) as session:
        row(session, Item, item).is_read = True  # a flag
    make_item(box, a_large_one(300 * KIB))  # an insert (its blobs are found or made, not asked for)
    asked = [s for s in statements if "refs = 0" in s]
    assert asked == [], asked
    statements.clear()
    delete_by_id(box, item)
    assert len([s for s in statements if "refs = 0" in s]) == 1


async def test_a_big_delete_wakes_the_relay_and_its_next_pass_reclaims_it_at_once(
    box: Box, garbage: ModuleType
) -> None:
    item = make_item(box, a_large_one(2 * MIB))
    relay = OutboundRelay(box.db.factory, Sink([]))
    task = asyncio.create_task(relay.run(60.0))  # (the interval would never fire in the test)
    try:
        await asyncio.sleep(0.2)  # the first pass is over, the loop waits
        await asyncio.to_thread(delete_by_id, box, item)
        await until(lambda: garbage_count(box.db) == 0)
    finally:
        task.cancel()


async def test_a_small_delete_does_not_wake_the_relay_and_waits_for_a_pass(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = make_item(box, a_large_one(200 * KIB))
    passes = [0]
    original = garbage.Reclaimer.pass_now

    def counting(self: Any, *args: Any, **named: Any) -> Any:
        passes[0] += 1
        return original(self, *args, **named)

    monkeypatch.setattr(garbage.Reclaimer, "pass_now", counting)
    relay = OutboundRelay(box.db.factory, Sink([]))
    task = asyncio.create_task(relay.run(60.0))
    try:
        await until(lambda: passes[0] == 1)
        await asyncio.to_thread(delete_by_id, box, item)
        await asyncio.sleep(0.3)
        assert passes[0] == 1 and garbage_count(box.db) == 1, "nothing woke the loop"
        relay.wake()  # (the interval, here)
        await until(lambda: garbage_count(box.db) == 0)
    finally:
        task.cancel()


# --------------------------------------------------------------------------- #
# Start-up, and a crash
# --------------------------------------------------------------------------- #


def start_server(
    monkeypatch: pytest.MonkeyPatch, url: str, at_run_app: Callable[[], None] | None = None
) -> bool:
    """``main()`` against ``url`` with the server not run: whether it got as far as
    ``web.run_app`` (the moment it would take mail), after ``at_run_app`` ran there."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    for name, value in {"DATABASE_URL": url, "SMTP_HOST": "127.0.0.1", "SMTP_PORT": "0"}.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    reached: list[bool] = []

    def run_app(_app: Any, **_kw: Any) -> None:
        reached.append(True)
        if at_run_app is not None:
            at_run_app()

    monkeypatch.setattr(server_main.web, "run_app", run_app)
    assert server_main.main([]) == 0
    return bool(reached)


def test_the_server_reclaims_at_start_up_before_it_takes_mail(
    box: Box, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    markers: list[bytes] = []
    for maker in (a_deleted_message, a_replaced_draft):
        markers += maker(box)[0]
    assert garbage_count(box.db) == 3
    box.db.engine.dispose()
    when_it_would_take_mail: list[int] = []

    def looks() -> None:
        when_it_would_take_mail.append(garbage_count(box.db))

    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert start_server(monkeypatch, box.db.url, looks)
    assert when_it_would_take_mail == [0], "the garbage was gone before the server took mail"
    lines = [r.getMessage() for r in caplog.records if "reclaim" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("reclaim at start-up: 3 blobs ("), lines
    assert not any(file_holds(box.db, marker) for marker in markers)


def test_a_failing_start_up_pass_is_logged_and_the_server_starts_all_the_same(
    box: Box, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    a_deleted_message(box)
    box.db.engine.dispose()

    def failing(*_a: Any, **_k: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(blobstore, "reclaim", failing)
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert start_server(monkeypatch, box.db.url), "the server went on to run"
    assert any(r.levelno == logging.ERROR and "start-up" in r.getMessage() for r in caplog.records)
    assert garbage_count(box.db) == 2, "and the garbage is left to the loop's passes"


def test_the_start_up_pass_has_a_time_budget_and_leaves_the_rest_to_the_loop(
    box: Box, garbage: ModuleType
) -> None:
    garbage_of(box, [40 * KIB] * 5)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += 1.0

    result = garbage.reclaim_at_startup(
        box.db.factory, budget=2.5, clock=lambda: now[0], sleep=sleep, max_bytes=60 * KIB
    )
    assert result is not None and result.unfinished and garbage_count(box.db) > 0
    assert garbage.STARTUP_BUDGET_SECONDS >= 10


@pytest.mark.skipif(sys.platform == "win32", reason="there is no SIGKILL to send")
def test_a_crash_between_a_delete_and_the_pass_leaves_only_garbage_that_start_up_reclaims(
    box: Box, garbage: ModuleType, tmp_path: Path
) -> None:
    """A server killed with SIGKILL right after the commit of a delete: the file is whole, the
    message is gone from every row, its blobs are garbage and nothing else is wrong; the next start
    reclaims them."""
    marker = random_bytes(9000, 63)
    item = make_item(box, b"Subject: c\r\n\r\n" + marker, (random_bytes(5000, 64),))
    box.db.engine.dispose()
    script = textwrap.dedent(
        f"""
        import os, signal, sys
        from pyexchangeserver.store import (
            Item, create_db_engine, create_session_factory, delete_item, session_scope)
        engine = create_db_engine({box.db.url!r})
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            delete_item(session, session.get({Item.__name__}, {item}))
        os.kill(os.getpid(), signal.SIGKILL)  # (the server is gone before its pass)
        """
    )
    process = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=120)
    assert process.returncode == -signal.SIGKILL, process.stderr.decode()
    assert fetch(box.db, "SELECT count(*) FROM item WHERE id = :i", i=item) == [(0,)]
    report = audited(box.db)
    assert report.ok and report.garbage_blobs == 2, report.lines()
    assert file_holds(box.db, marker)

    result = garbage.reclaim_at_startup(box.db.factory)

    assert result is not None and result.blobs == 2
    assert audited(box.db).ok and garbage_count(box.db) == 0
    assert not file_holds(box.db, marker)


# --------------------------------------------------------------------------- #
# No zeroed page in a commit: the WAL probe
# --------------------------------------------------------------------------- #


def test_the_probe_sees_the_pages_a_reclaim_zeroes_and_the_data_of_a_message_has_none(
    box: Box, garbage: ModuleType
) -> None:
    """The probe has teeth: a message of random bytes is written without a page of zeros, and the
    pass that frees it writes one for each page it frees."""
    with wal_window(box.db.engine, box.db.path) as stored:
        item = make_item(box, a_large_one(2 * MIB))
    assert stored.frames > 400 and stored.zeros == 0
    delete_by_id(box, item)
    with wal_window(box.db.engine, box.db.path) as freed:
        garbage.Reclaimer(box.db.factory).pass_now()
    assert freed.zeros >= 2 * MIB // 4096 - 8, (freed.frames, freed.zeros)


def check_a_delete(box: Box, garbage: ModuleType, size: int) -> tuple[Wal, Wal]:
    """A message of ``size`` bytes with a file of half of it, deleted: the commit of the delete
    writes no page of zeros, and the pass that follows writes one for each page of the two blobs.
    The figures (the commit's, the pass's) are returned for the report."""
    item = make_item(box, a_large_one(size), (random_bytes(size // 2, 6),))
    with wal_window(box.db.engine, box.db.path) as commit:
        delete_by_id(box, item)
    assert commit.zeros == 0, f"the delete wrote {commit.zeros} pages of zeros"
    assert commit.frames < 100, f"the delete wrote {commit.frames} pages"
    with wal_window(box.db.engine, box.db.path) as after:
        result = garbage.Reclaimer(box.db.factory).pass_now()
    assert result is not None and result.blobs == 2 and result.bytes >= size + size // 2 - 64
    assert after.zeros >= (size + size // 2) // 4096 - 16, (after.frames, after.zeros)
    return commit, after


def check_an_empty_trash(box: Box, garbage: ModuleType, each: int, count: int) -> tuple[Wal, Wal]:
    """The web's Empty Trash (``itemactions.empty_folder`` in batches of ``limit`` messages, the
    one with its cut-off): ``count`` messages of ``each`` bytes, each its own body, hard-deleted
    by one call."""
    from pyexchangeserver.itemactions import empty_folder
    from pyexchangeserver.store import SpecialFolder
    from pyexchangeserver.store.service import folder_by_role

    with session_scope(box.db.factory) as session:
        trash = folder_by_role(session, box.mailbox_id, SpecialFolder.DELETED)
        assert trash is not None
        for n in range(count):
            create_item(session, folder=trash, subject="t", mime_blob=big_message(200 + n, each))
    with wal_window(box.db.engine, box.db.path) as commit, session_scope(box.db.factory) as session:
        trash = folder_by_role(session, box.mailbox_id, SpecialFolder.DELETED)
        assert trash is not None
        outcome = empty_folder(
            session,
            trash,
            disposal="hard",
            subfolders=False,
            below="refuse",
            by_id=True,
            limit=100,
        )
        assert outcome.count == count and not outcome.more
    assert commit.zeros == 0, f"the Empty Trash wrote {commit.zeros} pages of zeros"
    with wal_window(box.db.engine, box.db.path) as after:
        result = garbage.Reclaimer(box.db.factory).pass_now()
    assert result is not None and result.blobs == count
    assert after.zeros >= count * each // 4096 - 16 * count, (after.frames, after.zeros)
    return commit, after


async def check_a_senditem(rig_for: Any, garbage: ModuleType, mib: int) -> tuple[Wal, Wal, int]:
    """EWS SendItem of a draft that was edited since it was stored (the server composes the message
    again): the commit stores the new message and consumes the draft, whose old body is garbage;
    nothing is zeroed in it, and the pass that follows zeroes the draft's pages."""
    from sending.test_one_reading import make_ews_senditem

    rig = await rig_for("ews_senditem_edited", mib)
    send = await make_ews_senditem(rig, edited=True)
    engine = rig.world.engine
    path = Path(str(engine.url.database))
    with session_scope(rig.world.factory) as session:
        before = blobstore.garbage_state(session).bytes
    with wal_window(engine, path) as commit:
        await send.run()
    assert commit.zeros == 0, f"the SendItem wrote {commit.zeros} pages of zeros"
    with session_scope(rig.world.factory) as session:
        state = blobstore.garbage_state(session)
    freed = state.bytes - before
    assert freed >= mib * MIB * 9 // 10, "the draft's old body is garbage now"
    with wal_window(engine, path) as after:
        result = garbage.Reclaimer(rig.world.factory).pass_now()
    assert result is not None and result.bytes >= freed
    assert after.zeros >= freed // 4096 - 16 * result.blobs, (after.frames, after.zeros)
    return commit, after, freed


def test_a_delete_of_a_large_message_writes_no_zeroed_page_and_the_pass_writes_them_after(
    box: Box, garbage: ModuleType
) -> None:
    check_a_delete(box, garbage, 4 * MIB)


def test_an_empty_trash_of_several_large_messages_writes_no_zeroed_page(
    box: Box, garbage: ModuleType
) -> None:
    check_an_empty_trash(box, garbage, each=2 * MIB, count=4)


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_an_ews_senditem_writes_no_zeroed_page_and_the_pass_writes_the_drafts_after(
    rig_for: Any, garbage: ModuleType
) -> None:
    await check_a_senditem(rig_for, garbage, 2)


def note_wal(name: str, **figures: Any) -> None:
    """``PYX_S2B06_TABLE=<file>`` appends the figures of a heavy test as a JSON line (the numbers
    of a report)."""
    target = os.environ.get("PYX_S2B06_TABLE")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(json.dumps({"test": name, **figures}) + "\n")


def test_heavy_a_delete_of_45_mib_writes_no_zeroed_page(box: Box, garbage: ModuleType) -> None:
    commit, after = check_a_delete(box, garbage, 45 * MIB)
    note_wal(
        "delete 45 MiB (+ a file of 22.5)",
        commit_frames=commit.frames,
        commit_zero_frames=commit.zeros,
        commit_mib=round(commit.mib, 2),
        pass_frames=after.frames,
        pass_zero_frames=after.zeros,
        pass_mib=round(after.mib, 2),
    )


def test_heavy_an_empty_trash_of_several_large_messages_writes_no_zeroed_page(
    box: Box, garbage: ModuleType
) -> None:
    commit, after = check_an_empty_trash(box, garbage, each=15 * MIB, count=4)
    note_wal(
        "empty trash 4 x 15 MiB",
        commit_frames=commit.frames,
        commit_zero_frames=commit.zeros,
        commit_mib=round(commit.mib, 2),
        pass_frames=after.frames,
        pass_zero_frames=after.zeros,
        pass_mib=round(after.mib, 2),
    )


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_heavy_an_ews_senditem_of_a_45_mib_draft_writes_no_zeroed_page(
    rig_for: Any, garbage: ModuleType
) -> None:
    commit, after, freed = await check_a_senditem(rig_for, garbage, 45)
    note_wal(
        "ews senditem of an edited 45 MiB draft",
        draft_garbage_bytes=freed,
        commit_frames=commit.frames,
        commit_zero_frames=commit.zeros,
        commit_mib=round(commit.mib, 2),
        pass_frames=after.frames,
        pass_zero_frames=after.zeros,
        pass_mib=round(after.mib, 2),
    )


def test_heavy_garbage_of_150_mib_goes_in_batches_of_at_most_64_mib(
    box: Box, garbage: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five blobs of 50, 40, 30, 20 and 10 MiB (nothing refers to them): the batches are 50, 40
    and 60 MiB, the pause between them is taken, and a writer is let in between (the byte rule
    alone: the time cut is off so that the split does not depend on the box). The figures go to
    ``PYX_S2B06_TABLE``."""
    with session_scope(box.db.factory) as session:
        for n, mib in enumerate((50, 40, 30, 20, 10)):
            blobstore.put(session, random_bytes(mib * MIB, 500 + n))
    seen: list[blobstore.Garbage] = []
    real = blobstore.delete_garbage

    def spy(*args: Any, **named: Any) -> blobstore.Garbage:
        done = real(*args, **named)
        seen.append(done)
        return done

    monkeypatch.setattr(blobstore, "delete_garbage", spy)
    pauses: list[float] = []
    reclaimer = garbage.Reclaimer(
        box.db.factory, max_seconds=None, sleep=lambda seconds: pauses.append(seconds)
    )
    with wal_window(box.db.engine, box.db.path) as wal:
        result = reclaimer.pass_now()
    assert result is not None and result.blobs == 5 and result.batches == 3
    assert [g.bytes for g in seen if g.deleted] == [50 * MIB, 40 * MIB, 60 * MIB]
    assert max(g.bytes for g in seen) <= 64 * MIB
    assert pauses == [blobstore.RECLAIM_PAUSE_SECONDS] * 3, "before every batch but the first"
    assert wal.zeros >= 150 * MIB // 4096 - 100
    note_wal(
        "garbage of 150 MiB in blobs of 50, 40, 30, 20, 10",
        batches=[g.bytes for g in seen if g.deleted],
        longest_hold_s=round(result.held, 3),
        pass_mib=round(wal.mib, 1),
        pass_zero_frames=wal.zeros,
    )


# --------------------------------------------------------------------------- #
# The age of garbage: what the monitor reads
# --------------------------------------------------------------------------- #


def stamps(db: Db) -> dict[int, tuple[int, int]]:
    """``blob id -> (refs, garbage_since)``."""
    return {
        int(i): (int(r), int(s))
        for i, r, s in fetch(db, "SELECT id, refs, garbage_since FROM blob")
    }


@pytest.mark.no_blob_audit(
    reason="takes the count of a blob that a row refers to to zero by SQL, to see it stamped"
)
def test_a_blob_is_stamped_when_its_count_reaches_zero_by_whatever_means(box: Box) -> None:
    long_ago = 1_000_000_000
    kept = make_item(box, message("kept", 4000), (b"kept file",))
    gone = make_item(box, message("gone", 4000), (b"gone file",))
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET garbage_since = ?", (long_ago,))
    before = int(time.time())
    delete_by_id(box, gone)  # the ORM, through the triggers on item and attachment
    stamped = [s for (r, s) in stamps(box.db).values() if r == 0]
    assert len(stamped) == 2 and all(before - 2 <= s <= before + 60 for s in stamped), stamped
    assert all(s == long_ago for (r, s) in stamps(box.db).values() if r == 1)
    # a count taken to zero by SQL (repair-blobs's recount, an administrator) is stamped too
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=kept)[0][0]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    assert stamps(box.db)[victim][1] >= before - 2


def test_a_blob_made_with_no_reference_is_stamped_with_the_moment_it_was_made(box: Box) -> None:
    before = int(time.time())
    with session_scope(box.db.factory) as session:
        blobstore.put(session, b"nobody refers to this yet")
    ((refs_, since),) = stamps(box.db).values()
    assert refs_ == 0 and before - 2 <= since <= before + 60


def test_a_count_that_goes_down_but_not_to_zero_does_not_move_the_stamp(box: Box) -> None:
    raw = message("shared", 3000)
    first, second = make_item(box, raw), make_item(box, raw)
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET garbage_since = 5")
    delete_by_id(box, first)
    assert {s for (_r, s) in stamps(box.db).values()} == {5}
    delete_by_id(box, second)
    assert all(s > 5 for (_r, s) in stamps(box.db).values())


def test_a_blob_that_is_put_again_and_freed_again_is_stamped_again(box: Box) -> None:
    raw = message("again", 3000)
    first = make_item(box, raw)
    delete_by_id(box, first)
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET garbage_since = 5")
    second = make_item(box, raw)  # (found, counted again)
    assert {r for (r, _s) in stamps(box.db).values()} == {1}
    delete_by_id(box, second)
    assert all(s > 5 for (r, s) in stamps(box.db).values() if r == 0)


def test_the_stamp_is_written_by_the_triggers_of_the_file_not_by_the_reclaimer(box: Box) -> None:
    """Nothing in the application sets it: a database that a reclaimer never touches has the age of
    its garbage, which is what the monitor needs when the reclaimer is what stopped."""
    gone = make_item(box, message("gone", 4000))
    delete_by_id(box, gone)
    ((refs_, since),) = stamps(box.db).values()
    assert refs_ == 0 and since > 0
    names = fetch(box.db, "SELECT name FROM sqlite_master WHERE type = 'trigger'")
    assert ("blob_garbage_since",) in names


# --------------------------------------------------------------------------- #
# The window of a large backfill: a pass between a stage and its link
# --------------------------------------------------------------------------- #


def test_a_pass_between_the_stage_of_a_large_message_and_its_link_costs_it_one_more_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, garbage: ModuleType
) -> None:
    """The backfill writes a message over its slice size in two transactions: a stage (the body,
    which stays at no references) and a link (the row). A pass that runs between them deletes the
    staged blob, as it deletes any blob nothing refers to. The link finds it gone and the row is
    staged again and linked (stage, stage, link; a large row is never converted whole,
    in one transaction): one more short hold, once. Here the real pass runs in the first gap."""
    from backfill_support import assert_counts_right, joined_view
    from store.test_admin import a_large_row, audit_ok, backfill_noting_the_links

    made, first, _second = a_large_row(tmp_path)
    big = made.items["big"]
    engine = create_db_engine(made.url)
    factory = create_session_factory(engine)
    met: list[Any] = []

    def the_pass_between() -> None:
        if not met:  # (the first gap: the window is 0.05 s against a pass every 15 s)
            met.append(garbage.Reclaimer(factory).pass_now())

    try:
        report, compared = backfill_noting_the_links(made, monkeypatch, between=the_pass_between)
    finally:
        engine.dispose()
    assert report.ok
    (result,) = met
    assert result is not None and result.blobs == 1, "the pass met the staged blob"
    kinds = [(s.table, s.kind) for s in report.slices if s.rows == 1 and s.bytes > 100 * KIB]
    assert kinds == [("item", "stage"), ("item", "stage"), ("item", "link")]
    assert ("item", big) not in compared, "never converted whole, under the lock, to be compared"
    assert joined_view(made.path)[("item", big)] == first
    assert_counts_right(made.path)
    assert audit_ok(made)
    with sqlite3.connect(made.path) as connection:
        assert connection.execute("SELECT count(*) FROM blob WHERE refs = 0").fetchone() == (0,)
