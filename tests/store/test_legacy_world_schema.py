"""The recorded legacy world has the blob store that migration M1 creates.

``tests/fixtures/legacy_world.sqlite`` is the file 9fbbb8b wrote, and 9fbbb8b wrote the blob store
as migration M1 was then. M1 was changed before it ever ran on a live database
(``blob.garbage_since`` and the trigger that stamps it), and a world in the old shape is
a database that cannot exist: ``blobstore.audit`` says ``trigger_missing`` of it. So the blob table,
its index and its triggers in the file are brought to the M1 of the tree by a step of the recorder
(``tests/support/record_legacy_world.py --refresh-blob-schema``, ``refresh_blob_schema``). Here:

* the file in the tree has the blob store M1 creates, to the byte of its SQL, and audits clean
  (when M1 changes again this fails until the step is run again: the recorder's docstring says how);
* the step does what it says on a world in the old shape: it makes M1's, changes no row of any
  table and no other object of the schema, leaves a file that audits clean and is still a WAL
  database with no log beside it, and run again it changes nothing;
* it refuses what is not its to make again (a row in the blob table, an object of another table
  that differs from M1's, a log beside the file) and leaves the file as it was.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path

import pytest

import legacy_world_support as world
import record_legacy_world as recorder
from pyexchangeserver.store import (
    blobstore,
    create_db_engine,
    create_session_factory,
    session_scope,
)

#: The column the old shape did not have, as the SQL of the table spells it.
STAMP_COLUMN = (
    "\n\tgarbage_since BIGINT DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)) NOT NULL, "
)


def read_only(path: Path) -> sqlite3.Connection:
    """Read only and immutable: no lock file, no log, nothing is made beside the file."""
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def blob_store_of(path: Path) -> recorder.Schema:
    with contextlib.closing(read_only(path)) as connection:
        return recorder.split_schema(connection)[0]


def rows_of(path: Path) -> dict[str, tuple[int, str]]:
    with contextlib.closing(read_only(path)) as connection:
        return recorder.row_digests(connection)


def audit_of(path: Path, directory: Path) -> blobstore.AuditReport:
    """``check-blobs --deep`` on a private copy of the file."""
    copy = world.copy_of(path, directory, "audited.sqlite")
    engine = create_db_engine(f"sqlite+pysqlite:///{copy}")
    try:
        with session_scope(create_session_factory(engine)) as session:
            return blobstore.audit(session, deep=True)
    finally:
        engine.dispose()
        copy.unlink()


def change(path: Path, *statements: str) -> None:
    """Run ``statements`` on the file (not a copy: the caller's own) and leave it checkpointed."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        for statement in statements:
            connection.execute(statement)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def make_old(path: Path) -> None:
    """The shape 9fbbb8b wrote: the blob table without ``garbage_since``, and without the trigger
    that stamps it (its index and its other trigger as they are)."""
    with contextlib.closing(read_only(path)) as connection:
        (table,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'blob'"
        ).fetchone()
        rest = [
            sql
            for (sql,) in connection.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'blob' AND sql IS NOT NULL "
                "AND type IN ('index', 'trigger') AND name != 'blob_garbage_since' ORDER BY rowid"
            )
        ]
    assert STAMP_COLUMN in table
    change(path, "DROP TABLE blob", table.replace(STAMP_COLUMN, ""), *rest)


def test_the_recorded_world_has_the_blob_store_that_m1_creates(tmp_path: Path) -> None:
    copy = world.copy_of(world.FIXTURE, tmp_path)
    ours, m1 = blob_store_of(copy), recorder.m1_blob_store(tmp_path)
    differing = sorted(name for name in ours.keys() | m1.keys() if ours.get(name) != m1.get(name))
    assert not differing, (
        f"tests/fixtures/legacy_world.sqlite differs from M1 in {differing}: run "
        "`record_legacy_world.py <scratch> --refresh-blob-schema <a copy of the file>` with this "
        "tree (its docstring), check the copy, and put it in place"
    )


def test_the_recorded_world_audits_clean(tmp_path: Path) -> None:
    report = audit_of(world.FIXTURE, tmp_path)
    assert report.ok, report.lines()


def test_the_step_brings_the_world_of_9fbbb8b_to_the_blob_store_of_m1(tmp_path: Path) -> None:
    old = world.copy_of(world.FIXTURE, tmp_path, "old.sqlite")
    make_old(old)
    m1 = recorder.m1_blob_store(tmp_path)
    assert blob_store_of(old) != m1
    assert audit_of(old, tmp_path).codes() == {blobstore.TRIGGER_MISSING}, (
        "a world that cannot exist"
    )
    rows = rows_of(old)

    done = recorder.refresh_blob_schema(old, tmp_path)

    assert done["changed"] and done["differed"] == ["blob", "blob_garbage_since"]
    assert blob_store_of(old) == m1
    assert rows_of(old) == rows, "no row of any table changed"
    assert audit_of(old, tmp_path).ok
    assert old.read_bytes()[18:20] == b"\x02\x02", "still a WAL database"
    assert not Path(f"{old}-wal").exists() and not Path(f"{old}-shm").exists()
    assert recorder.refresh_blob_schema(old, tmp_path)["changed"] is False


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("a row in the blob table", "blob holds 1 rows"),
        ("an object of another table that is not M1's", "differ from M1's"),
        ("a log beside the file", "has a log beside it"),
    ],
)
def test_the_step_refuses_what_is_not_its_to_make_again_and_leaves_the_file_as_it_was(
    tmp_path: Path, damage: str, message: str
) -> None:
    old = world.copy_of(world.FIXTURE, tmp_path, "old.sqlite")
    make_old(old)
    if damage == "a row in the blob table":
        change(old, "INSERT INTO blob (sha256, size, refs) VALUES (zeroblob(32), 0, 0)")
    elif damage == "an object of another table that is not M1's":
        change(old, "DROP TRIGGER item_ref_ins")
    else:
        Path(f"{old}-wal").write_bytes(b"not empty")
    before = hashlib.sha256(old.read_bytes()).hexdigest()

    with pytest.raises(SystemExit, match=message):
        recorder.refresh_blob_schema(old, tmp_path)

    assert hashlib.sha256(old.read_bytes()).hexdigest() == before
