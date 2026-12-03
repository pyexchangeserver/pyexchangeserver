"""Helpers of the backfill tests: a database seen as plain rows, the worlds the backfill is run on,
and a command run in-process.

Everything here reads and writes with ``sqlite3`` and SQL on the columns, never through the ORM
attributes ``Item.mime_blob`` / ``Attachment.content``: the accessor changes what
those mean, and these helpers are the yardstick the backfill is judged by. They know the two forms
of a row as ``store/blobstore.py`` defines them:

* **legacy**: the message (or the file) is whole in its old column (``item.mime_blob``,
  ``outbound_message.mime_blob``, ``attachment.content``) and the new columns are NULL;
* **new**: a message is its header block (``mime_head``), a reference to its body (``mime_body_id``
  / ``body_id``, NULL for an empty body) and its exact length (``mime_len``); a file is a reference
  (``blob_id``); the legacy column may still hold the same bytes (the soak) or not (released).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pyexchangeserver.admin.cli import main


@dataclass(frozen=True)
class Kind:
    """One table that holds messages or files, and the names of its columns."""

    table: str
    legacy: str
    head: str | None
    ref: str
    length: str | None

    @property
    def message(self) -> bool:
        return self.head is not None


#: In the order the backfill takes them: the relay's queue first.
KINDS = (
    Kind("outbound_message", "mime_blob", "mime_head", "body_id", "mime_len"),
    Kind("item", "mime_blob", "mime_head", "mime_body_id", "mime_len"),
    Kind("attachment", "content", None, "blob_id", None),
)
BY_TABLE = {kind.table: kind for kind in KINDS}

#: The columns of a row that are the blob store's, not the row's own.
NEW_COLUMNS = {
    "outbound_message": ("mime_head", "body_id", "mime_len"),
    "item": ("mime_head", "mime_body_id", "mime_len"),
    "attachment": ("blob_id",),
}

Key = tuple[str, int]


def connect(path: Path) -> closing[sqlite3.Connection]:
    """A plain connection (autocommit), for reading a database and seeding what the commands must
    find. ``foreign_keys`` is off, as SQLite's default is."""
    return closing(sqlite3.connect(path, isolation_level=None, timeout=30))


def checkpoint(path: Path) -> None:
    """Move the write-ahead log into the file, so the file's own bytes are the database."""
    with connect(path) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# A database seen as rows
# --------------------------------------------------------------------------- #


def legacy_view(path: Path) -> dict[Key, bytes | None]:
    """``(table, id) -> the legacy bytes`` (None: the column is NULL) of every row."""
    found: dict[Key, bytes | None] = {}
    with connect(path) as con:
        for kind in KINDS:
            for row_id, value in con.execute(f"SELECT id, {kind.legacy} FROM {kind.table}"):
                found[(kind.table, row_id)] = None if value is None else bytes(value)
    return found


def form_view(path: Path) -> dict[Key, str]:
    """``(table, id) -> 'legacy' | 'new' | 'both' | 'none'``: which forms the row holds.

    The legacy column of the relay's queue is NOT NULL, and holds ``b""`` for a row that has no
    message (settled, composing); once such a row is in the new form its empty column says no
    more than a NULL one does, and the row is ``new``."""
    found: dict[Key, str] = {}
    with connect(path) as con:
        for kind in KINDS:
            marker = kind.head or kind.ref
            old = f"{kind.legacy} IS NOT NULL"
            if kind.table == "outbound_message":
                old = f"({old} AND ({kind.head} IS NULL OR length({kind.legacy}) > 0))"
            for row_id, new, has_old in con.execute(
                f"SELECT id, {marker} IS NOT NULL, {old} FROM {kind.table}"
            ):
                found[(kind.table, row_id)] = {
                    (0, 0): "none",
                    (0, 1): "legacy",
                    (1, 0): "new",
                    (1, 1): "both",
                }[(new, has_old)]
    return found


def soak_form(key: Key, legacy_value: bytes | None) -> str:
    """The form a row that held ``legacy_value`` is in once it has been converted and its legacy
    bytes kept (see ``form_view`` for the queue's empty rows)."""
    if legacy_value is None:
        return "none"
    return "new" if key[0] == "outbound_message" and not legacy_value else "both"


def stored_bytes(con: sqlite3.Connection, blob_id: int | None) -> bytes:
    if blob_id is None:
        return b""
    row = con.execute("SELECT data FROM blob_data WHERE blob_id = ?", (blob_id,)).fetchone()
    assert row is not None, f"blob {blob_id} has no bytes"
    return bytes(row[0])


def joined_view(path: Path) -> dict[Key, bytes]:
    """``(table, id) -> the bytes the NEW form joins to``, for every row in the new form."""
    found: dict[Key, bytes] = {}
    with connect(path) as con:
        for kind in KINDS:
            if kind.message:
                assert kind.length is not None
                query = f"SELECT id, {kind.head}, {kind.ref}, {kind.length} FROM {kind.table} "
                query += f"WHERE {kind.head} IS NOT NULL"
                for row_id, head, ref, length in con.execute(query).fetchall():
                    joined = bytes(head) + stored_bytes(con, ref)
                    assert len(joined) == length, f"{kind.table} {row_id}: mime_len is wrong"
                    found[(kind.table, row_id)] = joined
            else:
                query = f"SELECT id, {kind.ref} FROM {kind.table} WHERE {kind.ref} IS NOT NULL"
                for row_id, ref in con.execute(query).fetchall():
                    found[(kind.table, row_id)] = stored_bytes(con, ref)
    return found


def columns_view(path: Path) -> dict[Key, tuple[Any, ...]]:
    """``(table, id) -> every column of the row except the blob store's and the legacy ones`` (the
    legacy column is judged by ``legacy_view``). What a conversion must leave exactly as it was:
    the subject, the change number, ``updated_at``, the flags, the state of a queued send."""
    found: dict[Key, tuple[Any, ...]] = {}
    with connect(path) as con:
        for kind in KINDS:
            cursor = con.execute(f"SELECT * FROM {kind.table} ORDER BY id")
            names = [d[0] for d in cursor.description]
            skip = {kind.legacy, *NEW_COLUMNS[kind.table]}
            keep = [i for i, name in enumerate(names) if name not in skip]
            for row in cursor:
                found[(kind.table, row[0])] = tuple(row[i] for i in keep)
    return found


def blob_rows(path: Path) -> dict[int, tuple[str, int, int]]:
    """``blob id -> (sha256 hex, size, refs)``."""
    with connect(path) as con:
        return {
            row[0]: (bytes(row[1]).hex(), row[2], row[3])
            for row in con.execute("SELECT id, sha256, size, refs FROM blob")
        }


def counted_references(path: Path) -> dict[int, int]:
    """``blob id -> the number of rows that refer to it``, counted here and not by the audit."""
    counts: dict[int, int] = {}
    with connect(path) as con:
        for kind in KINDS:
            for (ref,) in con.execute(
                f"SELECT {kind.ref} FROM {kind.table} WHERE {kind.ref} IS NOT NULL"
            ):
                counts[ref] = counts.get(ref, 0) + 1
    return counts


def assert_counts_right(path: Path) -> None:
    """Every blob's ``refs`` is the number of rows that refer to it, and every reference exists."""
    blobs = blob_rows(path)
    counted = counted_references(path)
    assert set(counted) <= set(blobs), "a row refers to a blob that is not there"
    wrong = {i: (r, counted.get(i, 0)) for i, (_, _, r) in blobs.items() if r != counted.get(i, 0)}
    assert not wrong, f"refs (stored, counted): {wrong}"


def counts_of(path: Path) -> dict[str, int]:
    """How many rows each table holds, and how many blob rows: what a command must not change by
    accident."""
    with connect(path) as con:
        return {
            name: con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in ("outbound_message", "item", "attachment", "blob", "blob_data")
        }


def as_legacy(path: Path) -> None:
    """Put every row that is in the new form back into the legacy form, by SQL: the corpus of the
    backfill's tests is "what the code before the accessor wrote", and a base that writes the new
    form is made to look like that one. A no-op where no row is in the new form."""
    with connect(path) as con:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("BEGIN IMMEDIATE")
        changed = False
        for kind in KINDS:
            marker = kind.head or kind.ref
            rows = con.execute(f"SELECT id FROM {kind.table} WHERE {marker} IS NOT NULL").fetchall()
            for (row_id,) in rows:
                changed = True
                if kind.message:
                    assert kind.length is not None
                    head, ref = con.execute(
                        f"SELECT {kind.head}, {kind.ref} FROM {kind.table} WHERE id = ?", (row_id,)
                    ).fetchone()
                    value = bytes(head) + stored_bytes(con, ref)
                    con.execute(
                        f"UPDATE {kind.table} SET {kind.legacy} = ?, {kind.head} = NULL, "
                        f"{kind.ref} = NULL, {kind.length} = NULL WHERE id = ?",
                        (value, row_id),
                    )
                else:
                    (ref,) = con.execute(
                        f"SELECT {kind.ref} FROM {kind.table} WHERE id = ?", (row_id,)
                    ).fetchone()
                    con.execute(
                        f"UPDATE {kind.table} SET {kind.legacy} = ?, {kind.ref} = NULL "
                        "WHERE id = ?",
                        (stored_bytes(con, ref), row_id),
                    )
        if changed:
            con.execute("DELETE FROM blob_data")
            con.execute("DELETE FROM blob")
        con.execute("COMMIT")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


@dataclass
class Ran:
    code: int
    out: str
    err: str


Run = Callable[..., Ran]


def make_runner(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str
) -> Run:
    """``run("store-blobs", "--dry-run")``: the admin command, in this process, against ``url``."""
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)

    def run(*argv: str) -> Ran:
        capsys.readouterr()
        try:
            code = main(list(argv))
        except SystemExit as exit_:  # (argparse: a usage error)
            code = int(exit_.code) if isinstance(exit_.code, int) else 1
        captured = capsys.readouterr()
        return Ran(code, captured.out, captured.err)

    return run
