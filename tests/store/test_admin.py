"""The admin commands that move the stored messages into the
blob store and back, and the audit that compares the two forms.

The deploy phases after the accessor are these commands: the backfill
on its own date (``store-blobs``), a week of both forms (``check-blobs --compare-legacy``), the
legacy bytes released after a fresh backup (``store-blobs --release-legacy``), and the way back for
a code rollback (``unshare-blobs``), with ``repair-blobs`` for a count that is wrong. The primitives
they stand on (``blobstore.put_stream`` and the rest) are ``test_blobstore_primitives.py``.

**The corpus is what the code before the accessor wrote**: the worlds of
``shared_store_scenarios.py`` (``played``: the world stays open after a path has run) and the
shapes of the gates stored as they are, which write the legacy form only
(``backfill_support.as_legacy`` makes a base that writes the new form, the accessor, look the
same). The yardstick is ``backfill_support``'s plain-SQL views of the rows, never the ORM
attributes the accessor changes.

What is proved:

* after ``store-blobs`` every row that had legacy bytes is in both forms and joins to exactly its
  legacy bytes; the legacy bytes are as they were; nothing else of any row changed (the subject, the
  change number and ``updated_at`` that a client syncs on included); ``audit(deep=True)`` is clean
  and every count is right; a second run converts nothing and writes nothing;
* ``--dry-run`` writes nothing (the file's bytes are unchanged), says what it would do, and does the
  work of a conversion except the writing: a split that loses a byte is found by it;
* a slice is at most 8 MiB or 200 rows, a larger message is a slice of its own, the relay's queue
  goes first, and a run killed with ``kill -9`` inside a slice and run again has converted every row
  once;
* a row changed, deleted or converted between a slice's read and its write is re-checked under the
  lock;
* ``--release-legacy`` is refused without a backup that is not older than the last conversion, and
  with one empties the legacy columns of the rows whose new form joins to exactly them (but for a
  queued send, which is the relay's: it may be reading the old column, and its settle empties it;
  ``test_together.py`` runs the relay against the release);
* a backfill followed by ``unshare-blobs`` is the identity on every row, and so is the whole way
  there and back through the release;
* ``repair-blobs`` recounts a count that is wrong and touches nothing else; ``--verify`` and
  ``--compare-legacy`` find a seeded mismatch.

The heavy tests (45 MiB, a corpus of 1,000 messages, a kill with large messages) say so, and run one
at a time under the shared lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

import one_reading_scenarios as sc
import shared_store_scenarios as s2b
from backfill_support import (
    KINDS,
    Run,
    as_legacy,
    assert_counts_right,
    blob_rows,
    checkpoint,
    columns_view,
    connect,
    counts_of,
    form_view,
    joined_view,
    legacy_view,
    make_runner,
    soak_form,
)
from blob_schema_support import (
    Db,
    World,
    add_attachment,
    add_item,
    add_outbound,
    make_db,
    seed_world,
)
from pyexchangeserver.store import (
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    session_scope,
)
from pyexchangeserver.store.blobstore import audit, split_mime

KIB = 1024
MIB = 1024 * 1024
LARGE = 256 * KIB
_ROOT = Path(__file__).resolve().parents[2]
_TESTS = Path(__file__).resolve().parents[1] / "support"

#: The forms a row can be in before the backfill, and after it while the legacy bytes are kept.
ORIGINAL = {"legacy", "none"}
SOAK = {"both", "new", "none"}


@pytest.fixture(autouse=True)
def _a_roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands wait while the disk is above 85 %: whatever the box this runs on holds, they
    see a disk that is 10 % full (the test of the wait gives its own readings). A reading is
    ``shutil``'s own shape, with ``free`` and the rest, in real sizes: a delivery's guard of the
    free space reads the same function."""
    gib = 1 << 30

    def usage(path: Any) -> shutil._ntuple_diskusage:
        return shutil._ntuple_diskusage(100 * gib, 10 * gib, 90 * gib)

    monkeypatch.setattr(shutil, "disk_usage", usage)


def blobs_api() -> Any:
    """The module of the commands, imported when a test runs (so that on a tree without it every
    test fails on its own and the file still collects)."""
    from pyexchangeserver.admin import blobs

    return blobs


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


# --------------------------------------------------------------------------- #
# A small database written the way the code before the accessor wrote it
# --------------------------------------------------------------------------- #

HEAD = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: shape\r\nDate: x\r\n"


def message_of(body: bytes, head: bytes = HEAD) -> bytes:
    return head + b"\r\n" + body


def pattern(size: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(size)


def header_block(length: int) -> bytes:
    """A header block of exactly ``length`` bytes, its blank line included."""
    out = bytearray(HEAD)
    fill = length - len(HEAD) - 2
    while fill > 0:
        take = fill if fill < 90 else 80  # (what is left after a line is a line of its own)
        out += b"X: " + b"f" * (take - 5) + b"\r\n"
        fill -= take
    out += b"\r\n"
    assert len(out) == length, (len(out), length)
    return bytes(out)


#: The shapes of the gates as raw legacy bytes.
SHAPES: dict[str, bytes] = {
    "empty": b"",
    "no blank line": HEAD,
    "no blank line, bare LF": HEAD.replace(b"\r\n", b"\n"),
    "header only": HEAD + b"\r\n",
    "header only, bare LF": HEAD.replace(b"\r\n", b"\n") + b"\n",
    "a blank line first": b"\r\nno headers at all\r\n",
    "bare LF then CRLF": b"A: b\n\r\nbody after a mixed blank line",
    "lone CRs": message_of(b"one\rtwo\rthree\r\rfour\rand a CRLF\r\nfive\r"),
    "NUL bytes": message_of(b"before\x00after\r\n" + b"\x00" * 300 + b"\r\n\x00\x00 last\r\n"),
    "8-bit text": message_of(b"caf\xe9 cr\xe8me br\xfbl\xe9e \xff\r\n"),
    "a body of 256 KiB less one": message_of(pattern(LARGE - 1, 1)),
    "a body of 256 KiB": message_of(pattern(LARGE, 2)),
    "a body of 256 KiB and one": message_of(pattern(LARGE + 1, 3)),
    "a body of 1 MiB": message_of(pattern(MIB, 4)),
    "no blank line, 300 KiB": b"X: " + b"y" * (300 * KIB) + b"\r\n",
    "a header block of 256 KiB less one": header_block(LARGE - 1) + b"after the block\r\n",
    "a header block of 256 KiB": header_block(LARGE) + b"after the block\r\n",
    "a header block of 256 KiB and one": header_block(LARGE + 1) + b"after the block\r\n",
}

FILES: dict[str, bytes | None] = {
    "no content": None,
    "0 bytes": b"",
    "1 byte": b"x",
    "255 KiB": pattern(255 * KIB, 5),
    "256 KiB less one": pattern(LARGE - 1, 6),
    "256 KiB": pattern(LARGE, 7),
    "256 KiB and one": pattern(LARGE + 1, 8),
    "2 MiB": pattern(2 * MIB, 9),
}

#: label -> (legacy message, state): the relay's queue. A settled and a composing row hold no
#: message.
QUEUE: dict[str, tuple[bytes, str]] = {
    "queued": (message_of(b"queued for the relay"), "queued"),
    "settled": (b"", "sent"),
    "composing": (b"", "composing"),
}


@dataclass
class Seeded:
    """A database of the legacy form with a row for each shape, and where each one is."""

    db: Db
    items: dict[str, int]
    files: dict[str, int]
    outbound: dict[str, int]

    @property
    def path(self) -> Path:
        return self.db.path

    @property
    def url(self) -> str:
        return self.db.url


def seed(
    directory: Path,
    *,
    messages: dict[str, bytes] | None = None,
    files: dict[str, bytes | None] | None = None,
    queue: dict[str, tuple[bytes, str]] | None = None,
    name: str = "legacy.db",
) -> Seeded:
    """The rows, in the legacy form only (Core INSERTs on the old columns)."""
    db = make_db(directory, name)
    items: dict[str, int] = {}
    attached: dict[str, int] = {}
    queued: dict[str, int] = {}
    with session_scope(db.factory) as session:
        world: World = seed_world(session)
        for label, raw in (SHAPES if messages is None else messages).items():
            items[label] = add_item(session, world, mime_blob_legacy=raw, subject=label)
        owner = next(iter(items.values()), None)
        if owner is None:
            owner = add_item(session, world, subject="the owner of the files")
        for label, content in (FILES if files is None else files).items():
            attached[label] = add_attachment(session, owner, name=label, content_legacy=content)
        for label, (raw, state) in (QUEUE if queue is None else queue).items():
            queued[label] = add_outbound(session, mime_blob_legacy=raw, state=state)
    db.engine.dispose()
    return Seeded(db, items, attached, queued)


@pytest.fixture
def legacy(tmp_path: Path) -> Seeded:
    return seed(tmp_path)


@pytest.fixture
def run(legacy: Seeded, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    return make_runner(monkeypatch, capsys, legacy.url)


def expected_stored_form(raw: bytes) -> tuple[bytes, bytes]:
    """``(head, body)`` as the blob store defines them: the header block through its blank line when
    that ends within 256 KiB, else nothing and the whole message."""
    head, body = split_mime(raw)
    return head, bytes(body)


def stored(path: Path, blob_id: int) -> bytes:
    with connect(path) as con:
        return bytes(
            con.execute("SELECT data FROM blob_data WHERE blob_id = ?", (blob_id,)).fetchone()[0]
        )


def make_backup(path: Path, destination: Path) -> Path:
    """A copy of the database by SQLite's backup API, as ``pyx-deploy`` takes one."""
    with connect(path) as source, closing(sqlite3.connect(destination)) as target:
        source.backup(target)
    return destination


def rewrite_legacy(path: Path, table: str, row_id: int, value: bytes) -> None:
    """Replace the legacy bytes of a row behind the commands' back (a seeded corruption)."""
    kind = next(k for k in KINDS if k.table == table)
    with connect(path) as con:
        con.execute(f"UPDATE {table} SET {kind.legacy} = ? WHERE id = ?", (value, row_id))


# --------------------------------------------------------------------------- #
# The commands exist
# --------------------------------------------------------------------------- #


def test_the_commands_run_on_a_database_with_nothing_to_convert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = make_db(tmp_path)
    db.engine.dispose()
    run = make_runner(monkeypatch, capsys, db.url)
    for argv in (
        ["store-blobs"],
        ["store-blobs", "--dry-run"],
        ["store-blobs", "--verify"],
        ["unshare-blobs"],
        ["unshare-blobs", "--dry-run"],
        ["repair-blobs"],
        ["repair-blobs", "--apply"],
        ["check-blobs", "--compare-legacy"],
        ["check-blobs", "--deep", "--compare-legacy"],
    ):
        result = run(*argv)
        assert result.code == 0, (argv, result)


def test_contradictory_flags_are_a_usage_error_and_change_nothing(legacy: Seeded, run: Run) -> None:
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    for argv, said in (
        (["store-blobs", "--dry-run", "--verify"], "--dry-run and --verify"),
        (["store-blobs", "--verify", "--release-legacy"], "--verify only compares"),
        (["store-blobs", "--i-have-a-fresh-backup", "/x"], "belongs to --release-legacy"),
        (["store-blobs", "--pause", "-5"], "--pause must be 0 or more"),
        (["unshare-blobs", "--pause", "-1"], "--pause must be 0 or more"),
    ):
        result = run(*argv)
        assert result.code == 2 and said in result.err, (argv, result)
    assert legacy.path.read_bytes() == before


def test_a_database_that_is_not_there_is_not_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing.db"
    run = make_runner(monkeypatch, capsys, f"sqlite+pysqlite:///{path}")
    for argv in (
        ["store-blobs"],
        ["store-blobs", "--dry-run"],
        ["unshare-blobs"],
        ["repair-blobs"],
    ):
        result = run(*argv)
        assert result.code == 2 and f"no database at {path}" in result.err, (argv, result)
    assert not path.exists() and not list(tmp_path.iterdir())


def test_a_database_that_has_not_been_migrated_is_told_so_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "old.db"
    url = f"sqlite+pysqlite:///{path}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    command.upgrade(cfg, "b68654b2bed6")  # (the revision before the blob store)
    checkpoint(path)
    before = path.read_bytes()
    run = make_runner(monkeypatch, capsys, url)
    for argv in (
        ["store-blobs"],
        ["store-blobs", "--dry-run"],
        ["unshare-blobs"],
        ["repair-blobs"],
    ):
        result = run(*argv)
        assert result.code == 1 and "migrat" in result.err.lower(), (argv, result)
    assert path.read_bytes() == before


# --------------------------------------------------------------------------- #
# The backfill: the forms, shape by shape
# --------------------------------------------------------------------------- #


def test_every_shape_is_stored_in_the_form_2b_02_defined(legacy: Seeded, run: Run) -> None:
    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result
    with connect(legacy.path) as con:
        for label, raw in SHAPES.items():
            head, body = expected_stored_form(raw)
            row = con.execute(
                "SELECT mime_head, mime_body_id, mime_len, mime_blob FROM item WHERE id = ?",
                (legacy.items[label],),
            ).fetchone()
            assert bytes(row[0]) == head, label
            assert row[2] == len(raw), label
            assert bytes(row[3]) == raw, label  # (the legacy bytes are kept)
            if body:
                size, digest = con.execute(
                    "SELECT size, sha256 FROM blob WHERE id = ?", (row[1],)
                ).fetchone()
                assert (size, bytes(digest)) == (len(body), sha256(body)), label
                assert stored(legacy.path, row[1]) == body, label
            else:
                assert row[1] is None, label  # an empty body is no blob
    # the split rule, spelled out where it is easy to get wrong
    assert expected_stored_form(SHAPES["empty"]) == (b"", b"")
    assert expected_stored_form(SHAPES["no blank line"]) == (b"", HEAD)
    assert expected_stored_form(SHAPES["header only"]) == (HEAD + b"\r\n", b"")
    assert expected_stored_form(SHAPES["a blank line first"])[0] == b"\r\n"
    assert len(expected_stored_form(SHAPES["a header block of 256 KiB"])[0]) == LARGE
    assert expected_stored_form(SHAPES["a header block of 256 KiB and one"])[0] == b""


def test_a_file_is_a_reference_to_its_content_and_nothing_is_no_content(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    with connect(legacy.path) as con:
        for label, content in FILES.items():
            ref, old = con.execute(
                "SELECT blob_id, content FROM attachment WHERE id = ?", (legacy.files[label],)
            ).fetchone()
            if content is None:
                assert ref is None and old is None, label  # (no content stays no content)
                continue
            assert bytes(old) == content, label
            assert ref is not None and stored(legacy.path, ref) == content, label
        empty = con.execute(
            "SELECT blob_id FROM attachment WHERE id = ?", (legacy.files["0 bytes"],)
        ).fetchone()[0]
        assert con.execute("SELECT size FROM blob WHERE id = ?", (empty,)).fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM blob WHERE size = 0").fetchone()[0] == 1


def test_a_settled_or_composing_row_is_the_empty_form_and_a_queued_one_a_message(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    with connect(legacy.path) as con:
        for label in ("settled", "composing"):
            row = con.execute(
                "SELECT mime_head, body_id, mime_len, mime_blob FROM outbound_message WHERE id = ?",
                (legacy.outbound[label],),
            ).fetchone()
            assert (bytes(row[0]), row[1], row[2], bytes(row[3])) == (b"", None, 0, b""), label
        row = con.execute(
            "SELECT mime_head, body_id, mime_len, mime_blob FROM outbound_message WHERE id = ?",
            (legacy.outbound["queued"],),
        ).fetchone()
    raw = QUEUE["queued"][0]
    head, body = expected_stored_form(raw)
    assert (bytes(row[0]), row[2], bytes(row[3])) == (head, len(raw), raw)
    assert stored(legacy.path, row[1]) == body


def test_every_row_joins_to_its_legacy_bytes_and_nothing_else_of_it_changed(
    legacy: Seeded, run: Run
) -> None:
    before_legacy = legacy_view(legacy.path)
    before_columns = columns_view(legacy.path)
    assert set(form_view(legacy.path).values()) <= {"legacy", "none"}
    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result

    assert legacy_view(legacy.path) == before_legacy  # the legacy bytes are kept, as they were
    assert columns_view(legacy.path) == before_columns  # subject, change number, updated_at, state
    joined = joined_view(legacy.path)
    forms = form_view(legacy.path)
    for key, value in before_legacy.items():
        assert forms[key] == soak_form(key, value), key
        if value is not None:
            assert joined[key] == value, key
    assert_counts_right(legacy.path)
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0


def test_bodies_and_files_with_the_same_bytes_are_stored_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    twin = message_of(pattern(40 * KIB, 11))
    same_file = pattern(300 * KIB, 12)
    made = seed(
        tmp_path,
        messages={"a": twin, "b": twin, "c": message_of(b"other")},
        files={"x": same_file, "y": same_file, "z": b"", "w": b""},
        queue={"queued": (twin, "queued")},
    )
    run = make_runner(monkeypatch, capsys, made.url)
    assert run("store-blobs", "--pause", "0").code == 0
    twin_body = expected_stored_form(twin)[1]
    by_digest = {digest: (size, refs) for digest, size, refs in blob_rows(made.path).values()}
    assert by_digest[sha256(twin_body).hex()] == (
        len(twin_body),
        3,
    )  # (two items and a queued send)
    assert by_digest[sha256(same_file).hex()] == (len(same_file), 2)
    assert by_digest[sha256(b"").hex()] == (0, 2)
    assert len(by_digest) == 4  # and "other"
    assert_counts_right(made.path)


def test_a_blob_that_is_already_stored_is_used_not_written_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the accessor will have put in the store before the backfill runs (a
    message written in the new form, the same bytes as one still in the legacy form) is found by its
    hash; garbage that is the same bytes is used as it is."""
    from pyexchangeserver.store import blobstore

    body = pattern(60 * KIB, 13)
    made = seed(tmp_path, messages={"a": message_of(body)}, files={"f": body}, queue={})
    with db_session(made) as session:
        existing = blobstore.put(session, body)  # (garbage: nothing refers to it)
    run = make_runner(monkeypatch, capsys, made.url)
    assert run("store-blobs", "--pause", "0").code == 0
    assert blob_rows(made.path)[existing][2] == 2  # (the item's body and the file)
    assert len(blob_rows(made.path)) == 1
    assert_counts_right(made.path)


@contextmanager
def db_session(made: Seeded) -> Iterator[Session]:
    """A write session on the database, for what the test seeds beyond the legacy rows."""
    engine = create_db_engine(made.url)
    try:
        with session_scope(create_session_factory(engine)) as session:
            yield session
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# --dry-run, a second run, and a run in parts
# --------------------------------------------------------------------------- #


def test_a_dry_run_writes_nothing_and_says_what_it_would_do(legacy: Seeded, run: Run) -> None:
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    wal = legacy.path.with_name(legacy.path.name + "-wal")
    wal_before = wal.read_bytes() if wal.exists() else b""
    result = run("store-blobs", "--dry-run")
    assert result.code == 0, result
    assert legacy.path.read_bytes() == before  # (the file's bytes, every one)
    assert (wal.read_bytes() if wal.exists() else b"") == wal_before
    assert counts_of(legacy.path)["blob"] == 0
    assert set(form_view(legacy.path).values()) <= {"legacy", "none"}
    for table in ("outbound_message", "item", "attachment"):
        assert table in result.out
    assert "would" in result.out and "nothing was written" in result.out.lower()


def reading_a_byte_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mutant of the reader of a body: the first byte of every range that starts after the
    start of the row is another byte (the same count, so that nothing but a comparison with the
    legacy bytes can tell)."""
    from pyexchangeserver.store import blobstore

    real = blobstore.column_pieces

    def mutant(
        driver: Any, table: str, column: str, row_id: int, start: int = 0, *rest: Any, **named: Any
    ) -> Any:
        pieces = real(driver, table, column, row_id, start, *rest, **named)
        if start <= 0:
            yield from pieces
            return
        first = next(pieces, b"")
        yield bytes([first[0] ^ 0x01]) + first[1:] if first else first
        yield from pieces

    monkeypatch.setattr(blobstore, "column_pieces", mutant)


def test_a_dry_run_joins_and_compares_so_a_wrong_read_of_a_body_is_found(
    legacy: Seeded, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading_a_byte_wrong(monkeypatch)
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    result = run("store-blobs", "--dry-run")
    assert result.code == 1 and "MISMATCH" in result.out, result
    assert legacy.path.read_bytes() == before


def test_a_conversion_that_stores_a_wrong_byte_is_found_inside_its_slice_and_not_kept(
    legacy: Seeded, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each converted row is joined again inside its slice and compared with its legacy bytes: a
    mismatch aborts the slice, is reported by table and id, and leaves the rows as they were."""
    reading_a_byte_wrong(monkeypatch)
    before = legacy_view(legacy.path)
    result = run("store-blobs", "--pause", "0")
    assert result.code == 1, result
    assert "MISMATCH item" in result.out
    joined = joined_view(legacy.path)
    forms = form_view(legacy.path)
    for key, value in before.items():
        if forms[key] in ("both", "new"):
            assert joined[key] == (value or b"")  # (a row it did convert is right)
        else:
            assert key not in joined  # (and one it did not is as it was, nothing half done)
    assert any(v == "legacy" for v in forms.values())
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)


def audit_ok(made: Seeded, deep: bool = True) -> bool:
    """``blobstore.audit`` of the database says nothing is wrong (the blobs hashed again)."""
    with db_session(made) as session:
        report = audit(session, deep=deep)
    if not report.ok:
        print("\n".join(report.lines()))
    return report.ok


def test_a_second_run_converts_nothing_and_writes_nothing(legacy: Seeded, run: Run) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    again = run("store-blobs", "--pause", "0")
    assert again.code == 0, again
    assert "nothing to convert" in again.out
    checkpoint(legacy.path)
    assert legacy.path.read_bytes() == before


class StopRunError(Exception):
    pass


def test_a_run_stopped_between_slices_resumes_and_converts_each_row_once(
    legacy: Seeded, run: Run
) -> None:
    blobs = blobs_api()
    seen: list[str] = []

    def stop_at_the_fourth(table: str, ids: Any) -> None:
        seen.append(table)
        if len(seen) == 4:
            raise StopRunError

    with blobs.open_engines(legacy.url) as engines, pytest.raises(StopRunError):
        blobs.backfill(
            engines,
            limits=blobs.Limits(slice_rows=3, pause=0),
            hooks=blobs.Hooks(before_write=stop_at_the_fourth),
        )
    middle = form_view(legacy.path)
    assert "legacy" in middle.values() and {"both", "new"} & set(middle.values())
    converted = set(joined_view(legacy.path))
    refs_then = {k: ref_of(legacy.path, k) for k in converted}

    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result
    assert set(form_view(legacy.path).values()) <= SOAK
    assert {k: ref_of(legacy.path, k) for k in converted} == refs_then  # (not converted twice)
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)


def ref_of(path: Path, key: tuple[str, int]) -> int | None:
    kind = next(k for k in KINDS if k.table == key[0])
    with connect(path) as con:
        return con.execute(
            f"SELECT {kind.ref} FROM {kind.table} WHERE id = ?", (key[1],)
        ).fetchone()[0]


# --------------------------------------------------------------------------- #
# The slices
# --------------------------------------------------------------------------- #


def test_a_slice_is_at_most_its_bytes_or_its_rows_and_a_larger_message_is_alone(
    legacy: Seeded,
) -> None:
    blobs = blobs_api()
    limits = blobs.Limits(slice_bytes=1 * MIB, slice_rows=4, pause=0)
    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(engines, limits=limits)
    assert report.ok and report.slices
    for s in report.slices:
        assert s.rows <= 4, s
        assert s.rows == 1 or s.bytes <= 1 * MIB, s  # (a larger one is a slice of its own)
    alone = [s for s in report.slices if s.bytes > 1 * MIB]
    assert alone and all(s.rows == 1 for s in alone)
    assert sum(s.converted for s in report.slices) == sum(report.converted.values())
    assert sum(report.converted.values()) == sum(
        1 for v in form_view(legacy.path).values() if v in ("both", "new")
    )


def test_the_relays_queue_goes_first_then_the_items_then_the_files(legacy: Seeded) -> None:
    blobs = blobs_api()
    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(engines, limits=blobs.Limits(slice_rows=2, pause=0))
    order = [s.table for s in report.slices]
    firsts = {t: order.index(t) for t in ("outbound_message", "item", "attachment")}
    lasts = {t: len(order) - 1 - order[::-1].index(t) for t in firsts}
    assert lasts["outbound_message"] < firsts["item"] and lasts["item"] < firsts["attachment"]


def test_the_default_slice_is_8_mib_or_200_rows() -> None:
    blobs = blobs_api()
    assert blobs.Limits().slice_bytes == 8 * MIB and blobs.Limits().slice_rows == 200
    assert blobs.Limits().slice_seconds <= 0.5


def test_a_slice_that_has_held_the_lock_long_enough_ends_with_the_row_it_is_on(
    legacy: Seeded,
) -> None:
    """Whatever the rows' sizes, a slice stops taking rows when it has held the lock for its time
    (a clock that moves a fifth of a second a row stands for a loaded box)."""
    blobs = blobs_api()
    now = [0.0]

    def advance(table: str, row_id: int) -> None:
        now[0] += 0.2

    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(slice_seconds=0.5, pause=0),
            hooks=blobs.Hooks(clock=lambda: now[0], after_row=advance),
        )
    assert report.ok
    assert all(s.rows <= 3 for s in report.slices if s.kind == "batch"), report.slices


def test_the_lock_hold_of_a_slice_stops_at_its_commit_and_the_commit_and_cpu_are_counted_apart(
    legacy: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit that grew the log ends with SQLite's checkpoint, after the lock is released: five
    seconds of it (here, of a clock that moves only then) are no lock held. The CPU is the
    thread's."""
    from sqlalchemy.orm import Session

    blobs = blobs_api()
    now = [0.0]
    real = Session.commit

    def slow_commit(self: Session) -> None:
        now[0] += 5.0
        real(self)

    monkeypatch.setattr(Session, "commit", slow_commit)
    spent = iter(range(10_000))
    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(slice_seconds=1_000_000.0, pause=0),
            hooks=blobs.Hooks(clock=lambda: now[0], cpu=lambda: next(spent) * 0.25),
        )
    assert report.ok and report.slices
    for s in report.slices:
        assert s.seconds == 0.0 and s.commit == 5.0, s  # (the clock moved only inside the commit)
        assert s.cpu == 0.25, s  # (a reading at the start of the slice, one at its commit)
    assert report.longest_slice == 0.0 and report.longest_cpu == 0.25


def test_the_time_a_slice_waited_for_a_processor_is_counted_apart(legacy: Seeded) -> None:
    """A slice holds the lock through the time its thread is ready to run and has no processor to
    run on: on a shared box that is most of its wall clock. It is read from the kernel at the start
    of the slice and at its commit, so that ``seconds - runq`` is what the slice takes on a box that
    is not busy (the 45 MiB test judges the half second by it)."""
    blobs = blobs_api()
    waited = iter(range(10_000))
    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(pause=0),
            hooks=blobs.Hooks(runq=lambda: next(waited) * 0.125),
        )
    assert report.ok and report.slices
    assert all(s.runq == 0.125 for s in report.slices), report.slices


def test_the_kernels_reading_of_the_wait_for_a_processor_only_goes_forward() -> None:
    blobs = blobs_api()
    first = blobs._runq()
    assert sum(n * n for n in range(200_000)) > 0  # (a little work, to be preempted in)
    second = blobs._runq()
    assert 0.0 <= first <= second < 3600.0, (first, second)


def test_the_pause_is_taken_between_slices_and_not_after_the_last(legacy: Seeded) -> None:
    blobs = blobs_api()
    slept: list[float] = []
    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(slice_rows=5, pause=0.04),
            hooks=blobs.Hooks(sleep=slept.append),
        )
    assert len(report.slices) > 3
    assert slept and set(slept) == {0.04}
    assert len(slept) == len(report.slices) - 1


def test_the_pause_flag_is_milliseconds(
    legacy: Seeded, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    assert run("store-blobs", "--pause", "40").code == 0
    assert slept and set(slept) == {0.04}


def test_it_waits_while_the_disk_is_above_the_monitors_threshold(legacy: Seeded) -> None:
    blobs = blobs_api()
    assert blobs.DISK_WAIT_PERCENT == 85.0  # (the monitor's: tests/ops pins the two together)
    readings = iter([90.0, 90.0, 86.0, 85.0, 70.0] + [70.0] * 200)
    slept: list[float] = []

    def usage(path: Path) -> tuple[int, int, int]:
        percent = next(readings)
        return 1000, int(percent * 10), 1000 - int(percent * 10)

    with blobs.open_engines(legacy.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(pause=0),
            hooks=blobs.Hooks(sleep=slept.append, disk_usage=usage),
        )
    assert report.ok
    assert len([s for s in slept if s > 0]) == 4  # (90, 90, 86 and 85 wait; 70 goes)
    assert report.waited_seconds == sum(slept)
    assert set(form_view(legacy.path).values()) <= SOAK  # (and then it converted everything)


# --------------------------------------------------------------------------- #
# kill -9 inside a slice
# --------------------------------------------------------------------------- #

DRIVER = """
import os, signal, sys
from pyexchangeserver.admin import blobs

url, mode, target = sys.argv[1], sys.argv[2], int(sys.argv[3])
rows = 0


def after_row(table, row_id):
    global rows
    rows += 1
    if mode == "row" and rows == target:
        os.kill(os.getpid(), signal.SIGKILL)  # inside the slice: the row is written, not committed


if mode == "copy":
    from pyexchangeserver.store import blobstore

    real = blobstore.write_stream

    def killing(driver, table, column, row_id, size, pieces):
        def wrapped():
            for n, piece in enumerate(pieces):
                if n == target:
                    os.kill(os.getpid(), signal.SIGKILL)  # half of a blob is in the page cache
                yield piece

        return real(driver, table, column, row_id, size, wrapped())

    blobstore.write_stream = killing

with blobs.open_engines(url) as engines:
    blobs.backfill(
        engines,
        limits=blobs.Limits(
            slice_rows=int(os.environ.get("SLICE_ROWS", "5")), slice_seconds=3600.0, pause=0
        ),
        hooks=blobs.Hooks(after_row=after_row, disk_usage=lambda path: (1000, 100, 900)),
    )
print("finished")
"""


def killed_run(url: str, mode: str, target: int, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", DRIVER, url, mode, str(target)],
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, **env},
        check=False,
    )


@pytest.mark.parametrize(("target", "committed"), [(1, 0), (7, 3), (12, 8)])
def test_a_run_killed_inside_a_slice_leaves_whole_slices_and_resumes_cleanly(
    legacy: Seeded, run: Run, target: int, committed: int
) -> None:
    """The rows are converted in slices of five: the queue (three rows) first, then the items.
    Killed at row 1 (in the queue's slice), 7 (in the first slice of items) and 12 (in the second),
    what the slices before it committed is there and nothing of the slice it died in."""
    done = killed_run(legacy.url, "row", target)
    assert done.returncode == -signal.SIGKILL, (done.returncode, done.stderr[-400:])
    with connect(legacy.path) as con:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    converted = sum(1 for v in form_view(legacy.path).values() if v in ("both", "new"))
    assert converted == committed
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)

    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result
    assert set(form_view(legacy.path).values()) <= SOAK
    joined, old = joined_view(legacy.path), legacy_view(legacy.path)
    assert all(joined[k] == v for k, v in old.items() if v is not None)
    assert_counts_right(legacy.path)  # (each row converted once: no reference counted twice)
    assert audit_ok(legacy)
    assert run("store-blobs", "--pause", "0").out.count("nothing to convert") == 1


def test_a_run_killed_in_the_middle_of_a_blob_leaves_no_half_blob(legacy: Seeded, run: Run) -> None:
    done = killed_run(legacy.url, "copy", 2, SLICE_ROWS="200")
    assert done.returncode == -signal.SIGKILL, (done.returncode, done.stderr[-400:])
    # the queue's slice committed (its one message, in one blob); the slice of the items, in whose
    # first large body the process died, did not
    assert counts_of(legacy.path)["blob"] == 1
    assert sum(1 for v in form_view(legacy.path).values() if v in ("both", "new")) == 3
    assert audit_ok(legacy)
    assert run("store-blobs", "--pause", "0").code == 0
    assert audit_ok(legacy) and run("check-blobs", "--deep", "--compare-legacy").code == 0


# --------------------------------------------------------------------------- #
# A row that changed between the slice's read and its write
# --------------------------------------------------------------------------- #


def run_with(legacy: Seeded, before_write: Callable[[str, Any], None], **limits: Any) -> Any:
    blobs = blobs_api()
    with blobs.open_engines(legacy.url) as engines:
        return blobs.backfill(
            engines,
            limits=blobs.Limits(pause=0, **limits),
            hooks=blobs.Hooks(before_write=before_write),
        )


def only_once(act: Callable[[str, Any], None]) -> Callable[[str, Any], None]:
    done: list[int] = []

    def hook(table: str, ids: Any) -> None:
        if not done and table == "item":
            done.append(1)
            act(table, ids)

    return hook


def test_a_row_deleted_between_the_read_and_the_write_is_skipped(legacy: Seeded) -> None:
    victim = legacy.items["a body of 1 MiB"]

    def delete_it(table: str, ids: Any) -> None:
        with connect(legacy.path) as con:
            con.execute("DELETE FROM item WHERE id = ?", (victim,))

    report = run_with(legacy, only_once(delete_it), slice_rows=200)
    assert report.ok
    forms = form_view(legacy.path)
    assert ("item", victim) not in forms
    assert set(forms.values()) <= SOAK
    assert_counts_right(legacy.path)


def test_a_row_whose_bytes_changed_between_the_read_and_the_write_is_converted_from_the_new_bytes(
    legacy: Seeded,
) -> None:
    target = legacy.items["a body of 256 KiB"]
    replaced = message_of(b"a draft that was edited meanwhile", head=HEAD + b"X-Edited: yes\r\n")

    def edit_it(table: str, ids: Any) -> None:
        rewrite_legacy(legacy.path, "item", target, replaced)

    report = run_with(legacy, only_once(edit_it), slice_rows=200)
    assert report.ok
    assert legacy_view(legacy.path)[("item", target)] == replaced
    assert joined_view(legacy.path)[("item", target)] == replaced  # (not the bytes that were read)
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)


def test_a_row_converted_by_someone_else_in_between_is_left_as_they_wrote_it(
    legacy: Seeded,
) -> None:
    """The release after this one writes the new form: a row it converted meanwhile is not
    converted again, and its counts are not counted twice."""
    target = legacy.items["a body of 256 KiB and one"]
    raw = SHAPES["a body of 256 KiB and one"]
    wrote: dict[str, int] = {}

    def convert_it(table: str, ids: Any) -> None:
        from pyexchangeserver.store import blobstore, create_db_engine, create_session_factory

        head, body = split_mime(raw)
        engine = create_db_engine(legacy.url)
        try:
            with session_scope(create_session_factory(engine)) as session:
                wrote["blob"] = blobstore.put(session, bytes(body))
                session.connection().exec_driver_sql(
                    "UPDATE item SET mime_head = ?, mime_body_id = ?, mime_len = ? WHERE id = ?",
                    (head, wrote["blob"], len(raw), target),
                )
        finally:
            engine.dispose()

    report = run_with(legacy, only_once(convert_it), slice_rows=200)
    assert report.ok
    assert ref_of(legacy.path, ("item", target)) == wrote["blob"]
    assert blob_rows(legacy.path)[wrote["blob"]][2] == 1
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)


def test_a_large_message_changed_after_it_was_hashed_is_found_again_under_the_lock(
    tmp_path: Path,
) -> None:
    """A message over the slice's bytes is hashed before the lock is taken and written under it:
    bytes of the same length that are not the ones that were hashed are not stored under the old
    hash."""
    first = message_of(pattern(400 * KIB, 21))
    second = message_of(pattern(400 * KIB, 22))
    assert len(first) == len(second)
    made = seed(
        tmp_path, messages={"big": first, "after": message_of(b"small")}, files={}, queue={}
    )

    def swap(table: str, ids: Any) -> None:
        rewrite_legacy(made.path, "item", made.items["big"], second)

    blobs = blobs_api()
    with blobs.open_engines(made.url) as engines:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(slice_bytes=100 * KIB, pause=0),
            hooks=blobs.Hooks(before_write=only_once(swap)),
        )
    assert report.ok
    assert joined_view(made.path)[("item", made.items["big"])] == second
    assert_counts_right(made.path)
    assert audit_ok(made)


def a_large_row(tmp_path: Path) -> tuple[Seeded, bytes, bytes]:
    """A database with a message over the slice's bytes (400 KiB against a slice of 100 KiB) and a
    small one after it, and a second message of the same length as the first, to put in its
    place."""
    first = message_of(pattern(400 * KIB, 21))
    second = message_of(pattern(400 * KIB, 22))
    assert len(first) == len(second)
    made = seed(
        tmp_path, messages={"big": first, "after": message_of(b"small")}, files={}, queue={}
    )
    return made, first, second


def backfill_noting_the_links(
    made: Seeded, monkeypatch: pytest.MonkeyPatch, between: Callable[[], None] | None = None
) -> tuple[Any, list[tuple[str, int]]]:
    """The backfill with a slice of 100 KiB, which stores and then links the large message in two
    transactions. ``between`` runs after the stage and before the link, as another writer would; the
    rows ``verify_row`` joined again and compared are noted as ``(table, id)``."""
    blobs = blobs_api()
    compared: list[tuple[str, int]] = []
    real_verify, real_link = blobs.verify_row, blobs._link_large

    def verify(session: Any, driver: Any, kind: Any, row_id: int, length: int) -> None:
        compared.append((kind.name, row_id))
        real_verify(session, driver, kind, row_id, length)

    def link(*args: Any, **named: Any) -> Any:
        if between is not None:
            between()
        return real_link(*args, **named)

    monkeypatch.setattr(blobs, "verify_row", verify)
    monkeypatch.setattr(blobs, "_link_large", link)
    with blobs.open_engines(made.url) as engines:
        report = blobs.backfill(engines, limits=blobs.Limits(slice_bytes=100 * KIB, pause=0))
    return report, compared


def test_the_link_of_a_large_message_does_not_compare_it_again_when_nobody_else_has_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stage stored the body and compared it with the legacy bytes under its lock; if no other
    connection has committed since, nothing can have changed the row, and the link does not read
    the message a second time (a fifth of what it would cost)."""
    made, first, _second = a_large_row(tmp_path)
    report, compared = backfill_noting_the_links(made, monkeypatch)
    assert report.ok
    big, small = made.items["big"], made.items["after"]
    assert ("item", big) not in compared, compared
    assert ("item", small) in compared  # (a slice of whole rows always compares)
    assert joined_view(made.path)[("item", big)] == first == legacy_view(made.path)[("item", big)]
    assert_counts_right(made.path)
    assert audit_ok(made)


def test_the_stage_of_a_large_message_compares_what_it_stored_with_the_legacy_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body that was stored wrong is found by the stage, before any row points at it. The message
    is read again and stored again (a large row is never converted whole under the
    lock), the same reading stores the same wrong body, and the row is named."""
    from pyexchangeserver.store import blobstore

    made, first, _second = a_large_row(tmp_path)
    real = blobstore.write_stream

    def writing_a_byte_wrong(
        driver: Any, table: str, column: str, row_id: int, size: int, pieces: Any
    ) -> None:
        def wrong() -> Any:
            for n, piece in enumerate(pieces):
                yield bytes([piece[0] ^ 0x01]) + piece[1:] if n == 1 and piece else piece

        real(driver, table, column, row_id, size, wrong())

    monkeypatch.setattr(blobstore, "write_stream", writing_a_byte_wrong)
    report, compared = backfill_noting_the_links(made, monkeypatch)
    assert not report.ok
    assert [p.row_id for p in report.problems] == [made.items["big"]]
    big = made.items["big"]
    assert ("item", big) not in compared  # (never converted whole under the lock, to be compared)
    assert form_view(made.path)[("item", big)] == "legacy"  # (as it was: nothing half done)
    assert legacy_view(made.path)[("item", big)] == first
    assert form_view(made.path)[("item", made.items["after"])] == "both"  # (and the rest went on)
    assert_counts_right(made.path)
    assert audit_ok(made)


@pytest.mark.parametrize("other", ["an unrelated commit", "new bytes of the same length"])
def test_the_link_of_a_large_message_compares_it_again_when_another_writer_has_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """Between the stage and the link anything may have been written: SQLite's ``data_version`` of
    the connection says that something was, and the link compares the bytes as a slice of whole rows
    does. A row that was rewritten is found out by it and converted again from what it holds now."""
    made, first, second = a_large_row(tmp_path)
    big = made.items["big"]
    rewritten = other != "an unrelated commit"
    done: list[bool] = []

    def another_writer() -> None:
        if done:
            return
        done.append(True)
        if rewritten:
            rewrite_legacy(made.path, "item", big, second)
        else:
            with connect(made.path) as con:
                con.execute("UPDATE item SET is_read = 1 - is_read WHERE id = ?", (big,))

    report, compared = backfill_noting_the_links(made, monkeypatch, between=another_writer)
    assert report.ok and done
    assert ("item", big) in compared, compared
    expected = second if rewritten else first
    assert legacy_view(made.path)[("item", big)] == expected
    assert joined_view(made.path)[("item", big)] == expected  # (not the body that was staged)
    assert_counts_right(made.path)
    assert audit_ok(made)


def test_a_link_on_another_connection_than_its_stage_compares_the_bytes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``data_version`` is a count per connection: a link that is not on the connection of its
    stage has nothing to compare it with, and does not skip the comparison."""
    blobs = blobs_api()
    made, first, _second = a_large_row(tmp_path)
    real_stage = blobs._stage

    def stage(*args: Any, **named: Any) -> Any:
        outcome, staged = real_stage(*args, **named)
        return outcome, staged if staged is None else replace(staged, driver=object())

    monkeypatch.setattr(blobs, "_stage", stage)
    report, compared = backfill_noting_the_links(made, monkeypatch)
    assert report.ok
    big = made.items["big"]
    assert ("item", big) in compared, compared
    assert joined_view(made.path)[("item", big)] == first
    assert_counts_right(made.path)


def test_a_link_that_could_not_see_the_other_commits_would_keep_a_stale_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tests above have teeth: with ``data_version`` blind, the rewritten row is linked to the
    body that was staged for its old bytes, and I7 (``--compare-legacy``) is what finds it."""
    blobs = blobs_api()
    made, _first, second = a_large_row(tmp_path)
    monkeypatch.setattr(blobs, "_data_version", lambda driver: 0)
    done: list[bool] = []

    def another_writer() -> None:
        if not done:
            done.append(True)
            rewrite_legacy(made.path, "item", made.items["big"], second)

    report, compared = backfill_noting_the_links(made, monkeypatch, between=another_writer)
    assert report.ok  # (it was told nothing happened)
    assert ("item", made.items["big"]) not in compared
    with blobs.open_engines(made.url) as engines:
        found = blobs.compare_legacy(engines.read)
    assert not found.ok and [p.row_id for p in found.problems] == [made.items["big"]]


# --------------------------------------------------------------------------- #
# --verify and check-blobs --compare-legacy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("table", "label"),
    [
        ("item", "a body of 256 KiB"),
        ("item", "no blank line"),
        ("attachment", "256 KiB"),
        ("attachment", "1 byte"),
        ("outbound_message", "queued"),
    ],
)
def test_a_seeded_mismatch_is_found_by_verify_and_by_compare_legacy(
    legacy: Seeded, run: Run, table: str, label: str
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    assert run("store-blobs", "--verify").code == 0
    assert run("check-blobs", "--compare-legacy").code == 0
    row_id = {
        "item": legacy.items,
        "attachment": legacy.files,
        "outbound_message": legacy.outbound,
    }[table][label]
    old = legacy_view(legacy.path)[(table, row_id)]
    assert old is not None
    flipped = bytes([old[0] ^ 0xFF]) + old[1:] if old else b"x"  # (the same length, one byte off)
    rewrite_legacy(legacy.path, table, row_id, flipped)

    for argv in (["store-blobs", "--verify"], ["check-blobs", "--compare-legacy"]):
        result = run(*argv)
        assert result.code == 1, (argv, result)
        assert f"{table} {row_id}" in result.out, result.out  # (the table and the id, no bytes)
    # a different length is found as well
    rewrite_legacy(legacy.path, table, row_id, old + b"!")
    assert run("store-blobs", "--verify").code == 1
    rewrite_legacy(legacy.path, table, row_id, old)
    assert run("store-blobs", "--verify").code == 0


def test_verify_reads_only_and_says_what_it_compared(legacy: Seeded, run: Run) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    result = run("store-blobs", "--verify")
    assert result.code == 0 and "compared" in result.out, result
    checkpoint(legacy.path)
    assert legacy.path.read_bytes() == before


def test_compare_legacy_counts_the_rows_not_yet_converted_and_does_not_fail_on_them(
    legacy: Seeded, run: Run
) -> None:
    result = run("check-blobs", "--compare-legacy")
    assert result.code == 0 and "not converted" in result.out, result


# --------------------------------------------------------------------------- #
# --release-legacy
# --------------------------------------------------------------------------- #


def test_the_release_is_refused_without_a_backup_and_changes_nothing(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    result = run("store-blobs", "--release-legacy")
    assert result.code == 2 and "--i-have-a-fresh-backup" in result.err, result
    checkpoint(legacy.path)
    assert legacy.path.read_bytes() == before


def test_the_release_checks_the_backup_it_is_given(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    before_conversion = make_backup(legacy.path, tmp_path / "before.db")
    assert run("store-blobs", "--pause", "0").code == 0
    old = legacy_view(legacy.path)
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all, but newer than everything")
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    for backup in (tmp_path / "missing.db", tmp_path, empty, junk, before_conversion):
        result = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup))
        assert result.code == 1, (backup, result)
        assert legacy_view(legacy.path) == old, backup  # (nothing was released)
    assert (
        "older"
        in run(
            "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(before_conversion)
        ).err
    )


def test_the_release_needs_a_backup_that_holds_every_legacy_byte_it_will_destroy(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    backup = make_backup(legacy.path, tmp_path / "after.db")
    with connect(backup) as con:  # a backup that lost a message's legacy bytes
        con.execute("UPDATE item SET mime_blob = NULL WHERE id = ?", (legacy.items["lone CRs"],))
    old = legacy_view(legacy.path)
    result = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup))
    assert result.code == 1 and legacy_view(legacy.path) == old, result


def test_a_released_database_joins_to_what_the_legacy_bytes_were(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    old = legacy_view(legacy.path)
    columns = columns_view(legacy.path)
    backup = make_backup(legacy.path, tmp_path / "fresh.db")

    result = run(
        "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup), "--pause", "0"
    )
    assert result.code == 0, result
    now = legacy_view(legacy.path)
    for key, value in old.items():
        table = key[0]
        if value is None:
            assert now[key] is None, key
        elif key == ("outbound_message", legacy.outbound["queued"]):
            assert now[key] == value, key  # (a queued send is the relay's: its settle empties it)
        elif table == "outbound_message":
            assert now[key] == b"", key  # (the column is NOT NULL: empty)
        else:
            assert now[key] is None, key
    joined = joined_view(legacy.path)
    assert all(joined[k] == v for k, v in old.items() if v is not None)  # still what they were
    assert columns_view(legacy.path) == columns
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0
    assert "released" in run("check-blobs", "--compare-legacy").out

    again = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup))
    assert again.code == 0 and "nothing to release" in again.out


def test_a_row_whose_new_form_does_not_join_to_its_legacy_bytes_is_not_released(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    bad = legacy.items["lone CRs"]
    raw = SHAPES["lone CRs"]
    rewrite_legacy(legacy.path, "item", bad, raw[:-1] + b"?")
    backup = make_backup(legacy.path, tmp_path / "fresh.db")
    result = run(
        "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup), "--pause", "0"
    )
    assert result.code == 1 and f"item {bad}" in result.out, result
    forms = form_view(legacy.path)
    assert forms[("item", bad)] == "both"  # (kept: someone has to look)
    assert legacy_view(legacy.path)[("item", bad)] == raw[:-1] + b"?"
    queued = ("outbound_message", legacy.outbound["queued"])  # (the relay's: it keeps its copy)
    assert all(v in ("new", "none") for k, v in forms.items() if k not in (("item", bad), queued))


def test_the_release_does_not_shrink_the_file_and_runs_no_vacuum_or_checkpoint(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    backup = make_backup(legacy.path, tmp_path / "fresh.db")
    statements: list[str] = []

    @event.listens_for(Engine, "before_cursor_execute")
    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        statements.append(statement)

    try:
        checkpoint(legacy.path)
        size = legacy.path.stat().st_size
        assert (
            run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup)).code == 0
        )
        assert run("unshare-blobs").code == 0
        assert run("repair-blobs", "--apply").code == 0
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert statements
    assert not [s for s in statements if "vacuum" in s.lower() or "wal_checkpoint" in s.lower()]
    checkpoint(legacy.path)
    assert legacy.path.stat().st_size >= size  # (freed pages are reused, the file is not cut)


# --------------------------------------------------------------------------- #
# unshare-blobs: the way back
# --------------------------------------------------------------------------- #


def test_a_backfill_then_unshare_blobs_is_the_identity_on_every_row(
    legacy: Seeded, run: Run
) -> None:
    before_legacy = legacy_view(legacy.path)
    before_columns = columns_view(legacy.path)
    assert run("store-blobs", "--pause", "0").code == 0
    result = run("unshare-blobs", "--pause", "0")
    assert result.code == 0, result
    assert legacy_view(legacy.path) == before_legacy
    assert columns_view(legacy.path) == before_columns
    assert set(form_view(legacy.path).values()) <= {"legacy", "none"}
    counts = counts_of(legacy.path)
    assert counts["blob"] == 0 and counts["blob_data"] == 0  # (the blobs left were garbage)
    assert audit_ok(legacy)


def test_unshare_blobs_can_leave_the_garbage_for_a_reclaim(legacy: Seeded, run: Run) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    assert run("unshare-blobs", "--pause", "0", "--keep-blobs").code == 0
    rows = blob_rows(legacy.path)
    assert rows and all(refs == 0 for _, _, refs in rows.values())  # (every count is back to zero)
    assert set(form_view(legacy.path).values()) <= {"legacy", "none"}
    assert_counts_right(legacy.path)
    assert audit_ok(legacy)
    assert "garbage" in run("check-blobs").out


def test_the_whole_way_there_and_back_through_the_release_is_the_identity(
    legacy: Seeded, run: Run, tmp_path: Path
) -> None:
    before_legacy = legacy_view(legacy.path)
    before_columns = columns_view(legacy.path)
    assert run("store-blobs", "--pause", "0").code == 0
    backup = make_backup(legacy.path, tmp_path / "fresh.db")
    assert run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup)).code == 0
    forms = form_view(legacy.path)
    queued = ("outbound_message", legacy.outbound["queued"])  # (the relay's: it keeps its copy)
    assert forms[queued] == "both"
    assert {v for k, v in forms.items() if k != queued} <= {"new", "none"}
    result = run("unshare-blobs", "--pause", "0")
    assert result.code == 0, result
    assert legacy_view(legacy.path) == before_legacy  # (written back from the store)
    assert columns_view(legacy.path) == before_columns
    assert set(form_view(legacy.path).values()) <= {"legacy", "none"}
    assert audit_ok(legacy)


def test_unshare_blobs_writes_the_legacy_form_of_rows_that_were_never_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The release that writes the new form only has written rows that have no legacy bytes at
    all: they are what a code rollback has to give back to the release before."""
    from pyexchangeserver.store import blobstore

    made = seed(tmp_path, messages={"seed": message_of(b"x")}, files={}, queue={})
    raw = message_of(pattern(300 * KIB, 31))
    file = pattern(300 * KIB, 32)
    head, body = split_mime(raw)
    with connect(made.path) as con:
        world = World(*con.execute("SELECT mailbox_id, folder_id FROM item").fetchone())
    with db_session(made) as session:
        body_id = blobstore.put(session, bytes(body))
        file_id = blobstore.put(session, file)
        empty_id = blobstore.put(session, b"")
        item = add_item(session, world, mime_head=head, mime_body_id=body_id, mime_len=len(raw))
        empty = add_item(session, world, mime_head=b"", mime_len=0)
        add_attachment(session, item, blob_id=file_id)
        add_attachment(session, item, blob_id=empty_id)
        sent = add_outbound(
            session, state="queued", mime_head=head, body_id=body_id, mime_len=len(raw)
        )
    run = make_runner(monkeypatch, capsys, made.url)
    result = run("unshare-blobs", "--pause", "0")
    assert result.code == 0, result
    old = legacy_view(made.path)
    assert old[("item", item)] == raw
    assert old[("item", empty)] == b""
    assert old[("outbound_message", sent)] == raw
    with connect(made.path) as con:
        contents = sorted(
            bytes(r[0])
            for r in con.execute("SELECT content FROM attachment WHERE content IS NOT NULL")
        )
    assert contents == sorted([file, b""])
    assert set(form_view(made.path).values()) <= ORIGINAL
    assert counts_of(made.path)["blob"] == 0
    assert audit_ok(made)


# --------------------------------------------------------------------------- #
# repair-blobs
# --------------------------------------------------------------------------- #


def skew_counts(made: Seeded) -> dict[int, tuple[int, int]]:
    """Make one count too high and one too low, behind the triggers' back; ``blob id -> (was,
    now)``."""
    rows = blob_rows(made.path)
    ordinary = sorted(i for i, (_, _, refs) in rows.items() if refs >= 1)
    high, low = ordinary[0], ordinary[1]
    with connect(made.path) as con:
        con.execute("UPDATE blob SET refs = refs + 3 WHERE id = ?", (high,))
        con.execute("UPDATE blob SET refs = 0 WHERE id = ?", (low,))
    return {high: (rows[high][2], rows[high][2] + 3), low: (rows[low][2], 0)}


@pytest.mark.no_blob_audit(
    reason="makes one count too high and one too low, to see a dry run of repair-blobs report "
    "them and write nothing"
)
def test_a_dry_run_of_repair_blobs_reports_the_wrong_counts_and_writes_nothing(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    skewed = skew_counts(legacy)
    checkpoint(legacy.path)
    before = legacy.path.read_bytes()
    result = run("repair-blobs")
    assert result.code == 1, result
    assert "too high" in result.out and "too low" in result.out
    for blob_id in skewed:
        assert str(blob_id) in result.out
    checkpoint(legacy.path)
    assert legacy.path.read_bytes() == before


def test_repair_blobs_apply_recounts_from_the_references_and_touches_nothing_else(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    skew_counts(legacy)
    others = (legacy_view(legacy.path), columns_view(legacy.path), joined_view(legacy.path))
    blobs_before = {i: (d, s) for i, (d, s, _) in blob_rows(legacy.path).items()}
    counts = counts_of(legacy.path)
    forms = form_view(legacy.path)
    result = run("repair-blobs", "--apply")
    assert result.code == 0, result
    assert_counts_right(legacy.path)
    assert (legacy_view(legacy.path), columns_view(legacy.path), joined_view(legacy.path)) == others
    assert {i: (d, s) for i, (d, s, _) in blob_rows(legacy.path).items()} == blobs_before
    assert counts_of(legacy.path) == counts and form_view(legacy.path) == forms
    assert audit_ok(legacy)
    again = run("repair-blobs", "--apply")
    assert again.code == 0 and "nothing to repair" in again.out


@pytest.mark.no_blob_audit(
    reason="takes the bytes off a blob and adds bytes with no blob, to see repair-blobs name "
    "what it cannot repair"
)
def test_repair_blobs_names_what_it_cannot_repair_and_deletes_nothing(
    legacy: Seeded, run: Run
) -> None:
    assert run("store-blobs", "--pause", "0").code == 0
    rows = blob_rows(legacy.path)
    ids = sorted(rows)
    with connect(legacy.path) as con:
        con.execute("PRAGMA foreign_keys = OFF")
        con.execute("DELETE FROM blob_data WHERE blob_id = ?", (ids[0],))  # a blob without bytes
        con.execute("INSERT INTO blob_data (blob_id, data) VALUES (99999, x'00')")  # bytes alone
    counts = counts_of(legacy.path)
    result = run("repair-blobs", "--apply")
    assert result.code == 1, result
    assert "blob_without_data" in result.out and "data_without_blob" in result.out
    assert counts_of(legacy.path) == counts  # (nothing was deleted)
    assert set(blob_rows(legacy.path)) == set(rows)


@pytest.mark.no_blob_audit(
    reason="deletes the blob, or its bytes, under a message, to see every command name the row "
    "and leave it"
)
@pytest.mark.parametrize("damage", ["no blob row", "no bytes"])
def test_a_row_whose_blob_is_gone_or_empty_is_named_by_every_command_and_the_rest_goes_on(
    legacy: Seeded, run: Run, tmp_path: Path, damage: str
) -> None:
    """Damage the store's side of one message (its body's blob row, or the bytes of it): the
    comparison, the release and the way back name that row and leave it as it is; they do not
    stop at it, and none of them fails with anything but its words."""
    assert run("store-blobs", "--pause", "0").code == 0
    victim = legacy.items["a body of 256 KiB"]
    with connect(legacy.path) as con:
        con.execute("PRAGMA foreign_keys = OFF")
        ref = con.execute("SELECT mime_body_id FROM item WHERE id = ?", (victim,)).fetchone()[0]
        con.execute("DELETE FROM blob_data WHERE blob_id = ?", (ref,))
        if damage == "no blob row":
            con.execute("DELETE FROM blob WHERE id = ?", (ref,))
    old = legacy_view(legacy.path)

    for argv in (["store-blobs", "--verify"], ["check-blobs", "--compare-legacy"]):
        result = run(*argv)
        assert result.code == 1 and f"item {victim}" in result.out, (argv, result)
    backup = make_backup(legacy.path, tmp_path / "fresh.db")
    result = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup))
    assert result.code == 1 and f"item {victim}" in result.out, result
    assert legacy_view(legacy.path)[("item", victim)] == old[("item", victim)]  # (kept)
    assert form_view(legacy.path)[("item", victim)] == "both"
    queued = ("outbound_message", legacy.outbound["queued"])  # (the relay's: it keeps its copy)
    both = [k for k, v in form_view(legacy.path).items() if v == "both" and k != queued]
    assert both == [("item", victim)]  # (and only it)

    result = run("unshare-blobs", "--pause", "0")
    assert result.code == 1 and f"item {victim}" in result.out, result
    forms = form_view(legacy.path)
    assert forms[("item", victim)] != "legacy"  # (still in the new form: someone has to look)
    assert all(v in ("legacy", "none") for k, v in forms.items() if k != ("item", victim))


# --------------------------------------------------------------------------- #
# What the commands print, and what they leave behind
# --------------------------------------------------------------------------- #


def test_the_reports_name_tables_counts_and_bytes_and_never_a_subject_an_address_or_a_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = b"TOPSECRET-marker-4711"
    made = seed(
        tmp_path,
        messages={
            "a": message_of(
                b"the body says " + secret + b"\r\n", HEAD + b"Subject: " + secret + b"\r\n"
            )
        },
        files={"f": b"the file says " + secret},
        queue={"q": (message_of(secret), "queued")},
    )
    with connect(made.path) as con:
        con.execute("UPDATE item SET subject = ?", (secret.decode(),))
    run = make_runner(monkeypatch, capsys, made.url)
    everything = ""
    for argv in (
        ["store-blobs", "--dry-run"],
        ["store-blobs", "--pause", "0"],
        ["store-blobs", "--verify"],
        ["check-blobs", "--deep", "--compare-legacy"],
        ["repair-blobs"],
        ["unshare-blobs", "--pause", "0"],
    ):
        result = run(*argv)
        assert result.code == 0 and result.out, (argv, result)  # (they ran, and said something)
        everything += result.out + result.err
    assert secret.decode() not in everything and "example.com" not in everything
    assert "ok" in everything and "outbound_message" in everything


def test_the_report_has_the_counts_the_bytes_the_time_and_the_slices(
    legacy: Seeded, run: Run
) -> None:
    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result
    legacy_bytes = sum(
        len(v) for k, v in legacy_view(legacy.path).items() if v is not None and k[0] == "item"
    )
    rows = sum(1 for k, v in form_view(legacy.path).items() if k[0] == "item" and v == "both")
    assert f"{rows:,} rows" in result.out and f"{legacy_bytes:,} bytes" in result.out
    assert "slices" in result.out and " s" in result.out and "blobs" in result.out


def test_the_time_line_is_a_lock_hold_for_a_write_and_a_slice_for_a_read(
    legacy: Seeded, run: Run
) -> None:
    """The line the operator sees: a dry run holds no lock, and says so instead of reporting a
    hold of 0 s; a conversion reports the longest hold and the CPU it took."""
    seconds = r"\d+\.\d+"
    dry = run("store-blobs", "--dry-run", "--pause", "0")
    assert re.search(
        rf"^time: {seconds} s in \d+ slices, the longest slice {seconds} s \(reads: no lock\)$",
        dry.out,
        re.MULTILINE,
    ), dry.out
    done = run("store-blobs", "--pause", "0")
    assert re.search(
        rf"^time: {seconds} s in \d+ slices, the longest lock hold {seconds} s "
        rf"\({seconds} s of CPU\)$",
        done.out,
        re.MULTILINE,
    ), done.out
    for command_line in (("unshare-blobs", "--dry-run"), ("unshare-blobs", "--pause", "0")):
        out = run(*command_line).out
        assert re.search(r"^time: .* the longest (slice|lock hold) ", out, re.MULTILINE), out


def test_the_commands_let_a_writer_in_between_their_slices(legacy: Seeded, run: Run) -> None:
    """A server writes while the backfill runs: each of its transactions gets the lock within the
    5 s every writer waits, and the backfill is not disturbed by it."""
    stop = threading.Event()
    failures: list[BaseException] = []
    writes = [0]

    def writer() -> None:
        con = sqlite3.connect(legacy.path, isolation_level=None, timeout=5)
        con.execute("PRAGMA journal_mode = WAL")
        try:
            while not stop.is_set():
                try:
                    con.execute("BEGIN IMMEDIATE")
                    con.execute("UPDATE item SET is_read = 1 - is_read WHERE id = ?", (1,))
                    con.execute("COMMIT")
                    writes[0] += 1
                except sqlite3.OperationalError as exc:  # pragma: no cover - the failure
                    failures.append(exc)
                    return
                time.sleep(0.002)
        finally:
            con.close()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        result = run("store-blobs", "--pause", "5")
    finally:
        stop.set()
        thread.join()
    assert result.code == 0 and not failures, (result, failures)
    assert writes[0] > 0
    assert audit_ok(legacy)


# --------------------------------------------------------------------------- #
# The worlds of the old code: every path, then the way there and back
# --------------------------------------------------------------------------- #

#: (the path, its shape): worlds the code before the accessor wrote, with the queue, the Sent copy,
#: two local copies, the web's uploads and a rule's redirect.
WORLDS: list[tuple[str, str | None]] = [
    ("store_all", None),
    ("eas_sendmail", "nine photos"),
    ("inbound_two", "nine photos"),
    ("ews_pair", "a note with a Bcc"),
    ("web_upload_send", "small files"),
    ("rule_redirect", "a plain note"),
    ("delete_one_of_two", "a plain note"),
]


@dataclass
class WorldDb:
    path: Path
    url: str


@pytest.fixture(params=WORLDS, ids=[f"{p}:{s}" if s else p for p, s in WORLDS])
async def world(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[WorldDb]:
    path_name, shape = request.param
    path = tmp_path / "scenario.db"
    url = f"sqlite+pysqlite:///{path}"  # (the database ``scenario_world`` makes)
    if path_name == "store_all":
        with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
            for name in (
                *s2b.BYTE_SHAPES,
                "a threaded note",
                "nine photos",
                "large photos",
                "html with inline images",
                "a winmail.dat",
            ):
                try:
                    sc.store(env, s2b.SHAPES[name](), SpecialFolder.INBOX)
                except Exception:  # noqa: BLE001, S112 - a shape the old code refuses is not stored
                    continue
            with connect(path) as con:  # the files that are nothing, and an empty one, and a send
                item = con.execute("SELECT min(id) FROM item").fetchone()[0]
                for number, content in ((98, None), (99, b"")):
                    con.execute(
                        "INSERT INTO attachment (item_id, attach_number, name, content_type, "
                        "size, is_inline, method, content) VALUES (?, ?, 'f', 'x/y', 0, 0, 1, ?)",
                        (item, number, content),
                    )
                con.execute(
                    "INSERT INTO outbound_message (envelope_from, envelope_to, state, attempts, "
                    "created_at, mime_blob) VALUES ('a@x', '[]', 'composing', 0, "
                    "'2026-10-30 10:00:00', x'')"
                )
            as_legacy(path)
            yield WorldDb(path, url)
        return
    assert shape is not None
    async with s2b.played(path_name, shape, tmp_path, monkeypatch):
        as_legacy(path)
        yield WorldDb(path, url)


async def test_the_old_codes_worlds_go_there_and_back_and_are_the_same_rows(
    world: WorldDb,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    run = make_runner(monkeypatch, capsys, world.url)
    path = world.path
    old = legacy_view(path)
    columns = columns_view(path)
    assert any(v is not None for v in old.values())

    # a dry run writes nothing
    checkpoint(path)
    before = path.read_bytes()
    assert run("store-blobs", "--dry-run").code == 0
    assert path.read_bytes() == before

    # the backfill: every row joins to its legacy bytes, and the rest of the rows is as it was
    result = run("store-blobs", "--pause", "0")
    assert result.code == 0, result
    assert legacy_view(path) == old and columns_view(path) == columns
    joined = joined_view(path)
    assert all(joined[k] == v for k, v in old.items() if v is not None)
    assert_counts_right(path)
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0
    assert "nothing to convert" in run("store-blobs", "--pause", "0").out

    # the release, after a backup
    backup = make_backup(path, tmp_path / "fresh.db")
    assert (
        run(
            "store-blobs",
            "--release-legacy",
            "--i-have-a-fresh-backup",
            str(backup),
            "--pause",
            "0",
        ).code
        == 0
    )
    assert joined_view(path) == joined and columns_view(path) == columns
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0

    # and back: the identity
    assert run("unshare-blobs", "--pause", "0").code == 0
    assert legacy_view(path) == old and columns_view(path) == columns
    assert set(form_view(path).values()) <= {"legacy", "none"}
    assert counts_of(path)["blob"] == 0
    assert run("check-blobs", "--deep").code == 0


# --------------------------------------------------------------------------- #
# Heavy: 45 MiB, a corpus of 1,000 messages, a kill with large messages. One at a time, under the
# shared lock.
# --------------------------------------------------------------------------- #


def corpus(directory: Path, total: int, seed_: int = 21) -> tuple[Seeded, dict[str, int]]:
    """A simulation of a mailbox of a thousand messages (the ``MANY_SMALL`` corpus: 1,010
    messages, 40 MiB, 643 files): 93 % of the messages of 2 to 20 KB, 6.5 % of 20 to 300 KB and a
    few of up to 3 MB; a third of them with one to three files of about
    0.35 of the body, a quarter of the files one of 40 that repeat. In the legacy columns. (Seed 21
    draws 1,011 messages and 660 files for 40 MiB.)"""
    rnd = random.Random(seed_)
    repeated = [rnd.randbytes(rnd.randint(8_000, 120_000)) for _ in range(40)]
    db = make_db(directory, "corpus.db")
    bytes_made = count = files = largest = 0
    with session_scope(db.factory) as session:
        world = seed_world(session)
        while bytes_made < total:
            count += 1
            roll = rnd.random()
            size = (
                rnd.randint(2_000, 20_000)
                if roll < 0.93
                else rnd.randint(20_000, 300_000)
                if roll < 0.995
                else rnd.randint(300_000, 3_000_000)
            )
            raw = (
                b"Received: from x\r\nFrom: a@example.com\r\nTo: b@example.com\r\n"
                + b"Subject: s%d\r\n\r\n" % count
                + rnd.randbytes(size)
            )
            item = add_item(session, world, mime_blob_legacy=raw, subject=f"s{count}")
            bytes_made += len(raw)
            largest = max(largest, len(raw))
            if rnd.random() < 0.33:
                for _ in range(rnd.randint(1, 3)):
                    data = (
                        rnd.choice(repeated)
                        if rnd.random() < 0.25
                        else rnd.randbytes(max(1, int(size * 0.7 / 2)))
                    )
                    add_attachment(session, item, name="f", content_legacy=data, size=len(data))
                    bytes_made += len(data)
                    files += 1
            if count % 200 == 0:
                session.commit()
    db.engine.dispose()
    return Seeded(db, {}, {}, {}), {
        "messages": count,
        "files": files,
        "bytes": bytes_made,
        "largest": largest,
    }


def note_measurement(name: str, figures: dict[str, Any]) -> None:
    """``PYX_S2B07_TABLE=<file>`` appends the figures of a heavy test as a JSON line (the numbers
    of a report)."""
    target = os.environ.get("PYX_S2B07_TABLE")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(json.dumps({"test": name, **figures}) + "\n")


def box_is_quiet() -> bool:
    """The one-minute load average is under the number of processors, so the wall clock of what
    runs now is the work's own and not its wait for a processor."""
    return os.getloadavg()[0] < (os.cpu_count() or 1)


def test_heavy_a_corpus_of_a_thousand_messages_and_forty_mib_goes_in_slices_and_comes_out_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made, figures = corpus(tmp_path, 40 * MIB)
    assert figures["messages"] >= 1000 and figures["files"] >= 600
    run = make_runner(monkeypatch, capsys, made.url)
    blobs = blobs_api()
    old = legacy_view(made.path)
    checkpoint(made.path)
    os.sync()  # (the writes that follow are the backfill's alone)
    quiet = box_is_quiet()
    started = time.perf_counter()
    cpu_started = time.process_time()
    with blobs.open_engines(made.url) as engines:
        report = blobs.backfill(engines)  # (the default slices, the default pause)
    elapsed = time.perf_counter() - started
    cpu = time.process_time() - cpu_started
    quiet = quiet and box_is_quiet()
    assert report.ok and sum(report.converted.values()) == len(
        [v for v in old.values() if v is not None]
    )
    assert report.longest_cpu <= 0.5, report.slices  # (see the 45 MiB test for the two clocks)
    if quiet:
        assert report.longest_slice <= 0.5, report.slices
    for s in report.slices:
        assert s.rows <= 200 and (s.rows == 1 or s.bytes <= 8 * MIB), s
    joined = joined_view(made.path)
    assert all(joined[k] == v for k, v in old.items() if v is not None)
    assert_counts_right(made.path)
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0
    note_measurement(
        "corpus",
        {
            **figures,
            "elapsed_s": round(elapsed, 2),
            "cpu_s": round(cpu, 2),
            "quiet": quiet,
            "slices": len(report.slices),
            "longest_slice_s": round(report.longest_slice, 3),
            "longest_cpu_s": round(report.longest_cpu, 3),
            "blobs": len(blob_rows(made.path)),
        },
    )


MEMORY_PROBE = """
import gc, json, sys, time, tracemalloc
sys.path.insert(0, sys.argv[2])
from write_lock_probe import lock_probe
from pyexchangeserver.admin import blobs
from pyexchangeserver.store import blobstore, session_scope


def peak_resident():  # VmHWM: of this program image (ru_maxrss carries over the parent's)
    for line in open("/proc/self/status"):
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024
    return 0


compared = []
real_verify = blobs.verify_row


def verify(session, driver, kind, row_id, length):
    compared.append([kind.name, length])
    return real_verify(session, driver, kind, row_id, length)


blobs.verify_row = verify
url = sys.argv[1]
with blobs.open_engines(url) as engines:
    with session_scope(engines.write) as session:  # warm: statements compiled, pool connected
        blobstore.put(session, b"warm")
    gc.collect()
    rss_before = peak_resident()
    cpu = time.process_time()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    tracemalloc.reset_peak()
    with lock_probe() as probe:
        report = blobs.backfill(
            engines,
            limits=blobs.Limits(pause=0),
            hooks=blobs.Hooks(disk_usage=lambda path: (1000, 100, 900)),  # (whatever the box holds)
        )
    peak = tracemalloc.get_traced_memory()[1] - base
    tracemalloc.stop()
    sqlite = probe.sqlite_memory()
out = {
    "ok": report.ok,
    "python_peak": peak,
    "rss_growth": peak_resident() - rss_before,
    "cpu_s": round(time.process_time() - cpu, 2),
    "sqlite_growth": None if sqlite is None else sqlite.growth,
    "slices": [
        [
            s.table, s.kind, s.rows, s.bytes,
            round(s.seconds, 3), round(s.commit, 3), round(s.cpu, 3), round(s.runq, 3),
        ]
        for s in report.slices
    ],
    "converted": report.converted,
    "compared": compared,
}
print("RESULT " + json.dumps(out))
"""


def test_heavy_a_message_of_45_mib_is_a_slice_of_its_own_within_half_a_second_and_python_stays_flat(
    tmp_path: Path,
) -> None:
    size = 45 * MIB
    raw = message_of(pattern(size, 41))
    files: dict[str, bytes | None] = {"two": pattern(3 * MIB, 42)}
    made = seed(
        tmp_path,
        messages={
            "big": raw,
            **{f"small {n}": message_of(pattern(700 * KIB, 50 + n)) for n in range(6)},
        },
        files=files,
        queue={"queued": (message_of(pattern(MIB, 60)), "queued")},
    )
    del raw
    checkpoint(made.path)  # (the file as the seeding left it, and the kernel done writing it:
    os.sync()  # the writes that follow are the backfill's alone)
    quiet = box_is_quiet()
    done = subprocess.run(
        [sys.executable, "-c", MEMORY_PROBE, made.url, str(_TESTS)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    quiet = quiet and box_is_quiet()
    assert done.returncode == 0, done.stderr[-2000:]
    line = next(ln for ln in done.stdout.splitlines() if ln.startswith("RESULT "))
    figures = json.loads(line[len("RESULT ") :]) | {"quiet": quiet}
    assert figures["ok"]
    big = [s for s in figures["slices"] if s[3] > 8 * MIB]
    assert {s[1] for s in big} == {"stage", "link"} and all(s[2] == 1 for s in big), big
    # nothing but this process wrote to the database between the stage and the link, and SQLite's
    # data_version said so: the link did not read the 45 MiB a second time
    assert [c for c in figures["compared"] if c[1] > 8 * MIB] == [], figures["compared"]
    # no lock is held for more than half a second, whatever the size of the message. Said three
    # ways: the CPU a slice used (what the work costs); the time it held the lock less the time its
    # thread was ready to run and had no processor (a slice holds the lock through that wait, but
    # it is the shared box's doing: what is left is what the slice takes on a box that is not
    # busy; Linux says it); and, on a box that is not busy, the wall clock itself
    assert max(s[6] for s in figures["slices"]) <= 0.5, figures["slices"]
    if Path("/proc/thread-self/schedstat").exists():
        assert max(s[4] - s[7] for s in figures["slices"]) <= 0.5, figures["slices"]
    if quiet:
        assert max(s[4] for s in figures["slices"]) <= 0.5, figures["slices"]
    # Python holds a piece (256 KiB) at a time. SQLite is another matter: an UPDATE of a row that
    # still holds its 45 MiB of legacy bytes builds the new record in memory (twice the value, the
    # second root cause of the memory growth, which the release of the legacy bytes ends for
    # these rows).
    assert figures["python_peak"] < 2 * MIB, figures
    assert figures["rss_growth"] < 2.3 * size + 24 * MIB, figures
    note_measurement(
        "45mib", {k: v for k, v in figures.items() if k != "slices"} | {"slices": figures["slices"]}
    )
    assert_counts_right(made.path)
    assert (
        joined_view(made.path)[("item", made.items["big"])]
        == legacy_view(made.path)[("item", made.items["big"])]
    )
    assert audit_ok(made)


def test_heavy_a_run_killed_in_the_copy_of_a_large_message_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made = seed(
        tmp_path,
        messages={f"m{n}": message_of(pattern(3 * MIB, 70 + n)) for n in range(4)},
        files={"f": pattern(5 * MIB, 80)},
        queue={},
    )
    run = make_runner(monkeypatch, capsys, made.url)
    done = killed_run(made.url, "copy", 5, SLICE_ROWS="200")
    assert done.returncode == -signal.SIGKILL, (done.returncode, done.stderr[-400:])
    assert audit_ok(made)
    assert run("store-blobs", "--pause", "0").code == 0
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0
    assert_counts_right(made.path)
