"""Build the legacy world and record its digests, with whichever tree is on PYTHONPATH.

The recorder of ``tests/fixtures/legacy_world.sqlite`` and of the digests in
``test_legacy_world.py``. Run it with the tree that is to write the file on the path::

    git archive 9fbbb8b | tar -x -C <scratch>/before        # the code before the accessor
    PYTHONPATH=<scratch>/before/src:<scratch>/before/tests \\
        python record_legacy_world.py <scratch> --write <the file to make>
    PYTHONPATH=<this tree>/src:<this tree>/tests \\
        python record_legacy_world.py <scratch> --refresh-blob-schema <the file to make>
    PYTHONPATH=<this tree>/src:<this tree>/tests \\
        python record_legacy_world.py <scratch> --use tests/fixtures/legacy_world.sqlite

(``tests/support/legacy_world_support.py`` has to be in the tree that is on the path; copy it in.)
The first builds the world with the tree and prints the digests it gives; the third reads the file
with another and prints the digests it gives. The two printouts are the same JSON when the tree
reads the previous release's database as that release did.

**The second command is a step of its own** (:func:`refresh_blob_schema`). 9fbbb8b
wrote the blob store as migration M1 was THEN, and M1 has changed since, before it ever ran on the
live database (``blob.garbage_since`` and the trigger that stamps it). A file made by the first
command alone has the old shape, and ``blobstore.audit`` says ``trigger_missing`` of it: a database
that cannot exist. The step, run with THIS tree, brings the blob table, its index and its triggers
to what M1 of this tree creates (read from a database it migrates in ``<scratch>``), and nothing
else: no row of any table changes (the blob table is empty in the world, and the step refuses a
file where it is not), no other object of the schema changes, and the file stays what it was, a WAL
database with no log beside it. It works on a copy and replaces the file only when it has checked
all of that. Run it after the first command, and again after any change to M1 (on a file that has
M1's shape already it changes nothing).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

import legacy_world_support as world
import one_reading_scenarios as sc
import pyexchangeserver


async def build(work: Path) -> Path:
    """The world, built by the tree on the path in ``work``; the file, checkpointed."""
    with pytest.MonkeyPatch.context() as patch, sc.scenario_world(work, patch) as (env, _logs):
        await world.build_world(env)
    database = work / "scenario.db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    return database


async def record(
    database: Path, work: Path, name: str, operation: str | None, *, wire: bool = False
) -> dict[str, str]:
    """The digests of a private copy of ``database``: as it is, or after ``operation``."""
    copy = world.copy_of(database, work, f"{name}.db")
    try:
        with pytest.MonkeyPatch.context() as patch:
            async with world.opened(copy, patch) as env:
                if operation is None:
                    return await world.digests(env, wire=wire)
                return await world.operate(operation, env)
    finally:
        copy.unlink()


# --------------------------------------------------------------------------- #
# The step that brings the blob store's schema to the M1 of the tree
# --------------------------------------------------------------------------- #

#: The revision of migration M1, which creates the blob store (``test_blob_schema`` pins it).
BLOB_STORE_REVISION = "2cff3f343a9d"

#: ``name -> (type, table, sql)`` of objects of ``sqlite_master`` (``sql`` is NULL for an index that
#: SQLite makes for a UNIQUE constraint).
Schema = dict[str, tuple[str, str, str | None]]

#: What the step leaves as it was besides the rows and the schema: the settings of the file.
SETTINGS = ("page_size", "user_version", "application_id", "auto_vacuum", "encoding")


def split_schema(connection: sqlite3.Connection) -> tuple[Schema, Schema]:
    """The objects of the blob store (the tables ``blob`` and ``blob_data``, the indexes on them
    and every trigger) and, apart, all the others, as ``sqlite_master`` holds them."""
    of_the_store: Schema = {}
    others: Schema = {}
    for name, kind, table, sql in connection.execute(
        "SELECT name, type, tbl_name, sql FROM sqlite_master"
    ):
        ours = name in ("blob", "blob_data") or table in ("blob", "blob_data") or kind == "trigger"
        (of_the_store if ours else others)[name] = (kind, table, sql)
    return of_the_store, others


def row_digests(connection: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """``table -> (rows, SHA-256)`` of every row of every table, in rowid order, as Python reads
    them: a BLOB is bytes and an integer an int, so a changed byte or type shows."""
    digests: dict[str, tuple[int, str]] = {}
    for (table,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall():
        digest, rows = hashlib.sha256(), 0
        for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
            digest.update(repr(row).encode())
            rows += 1
        digests[table] = (rows, digest.hexdigest())
    return digests


def _settings(connection: sqlite3.Connection) -> dict[str, Any]:
    return {name: connection.execute(f"PRAGMA {name}").fetchone()[0] for name in SETTINGS}


def m1_blob_store(scratch: Path) -> Schema:
    """What migration M1 of this tree makes of the blob store: a database that alembic migrates
    to M1 in ``scratch`` (and that is deleted), read as :func:`split_schema` reads a file."""
    from alembic import command
    from alembic.config import Config as AlembicConfig

    # (<tree>/src/pyexchangeserver/__init__.py: the tree is three levels up)
    root = Path(pyexchangeserver.__file__).resolve().parents[2]
    work = Path(tempfile.mkdtemp(dir=scratch))
    try:
        reference = work / "m1.sqlite"
        with pytest.MonkeyPatch.context() as patch:
            # (alembic's env.py reads the database from the environment)
            patch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{reference}")
            config = AlembicConfig(str(root / "alembic.ini"))
            config.set_main_option("script_location", str(root / "migrations"))
            command.upgrade(config, BLOB_STORE_REVISION)
        connection = sqlite3.connect(reference)
        try:
            return split_schema(connection)[0]
        finally:
            connection.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _make_the_blob_table_again(
    connection: sqlite3.Connection, reference: Schema, names: set[str]
) -> None:
    """In one transaction: drop the ``blob`` table (its index and its triggers go with it) and make
    it, then its index, then its triggers, from the SQL of the reference."""
    connection.execute("PRAGMA foreign_keys = OFF")  # (the table is empty; outside a transaction)
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("DROP TABLE blob")
        for kind in ("table", "index", "trigger"):  # in the order they can be made in
            for name, (what, _table, sql) in sorted(reference.items()):
                if what == kind and name in names and sql is not None:
                    connection.execute(sql)
        connection.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            connection.execute("ROLLBACK")
        raise


def refresh_blob_schema(database: Path, scratch: Path) -> dict[str, Any]:
    """Bring the blob store's schema in the recorded file ``database`` to the one migration M1 of
    this tree creates, and change nothing else: no row, no other object, no setting of the file.

    The reference is what M1 makes in a database the step migrates in ``scratch``. The blob
    store's objects (:func:`split_schema`) are compared with it, and the ones that differ must
    all be the ``blob`` table's own (the table, its index, its triggers), which are then dropped
    and made again from the reference's SQL in one transaction, on a private copy of the file.
    The table must be empty, as it is in the world, so that no row has to be carried over (the
    step refuses a file where it is not). The copy is checked -- every row of every table as
    before, every other object of the schema as before, the settings of the file,
    ``integrity_check`` and ``foreign_key_check`` clean, the blob store's schema the reference's,
    the file still a WAL database (the version bytes of its header) and no log beside it -- and
    only then does it replace ``database``. A file that has M1's shape is left as it is. Returns
    what it did."""
    log = database.with_name(database.name + "-wal")
    if log.exists() and log.stat().st_size:  # (only the file itself is read: a log would be lost)
        raise SystemExit(
            f"refresh-blob-schema: {database} has a log beside it; checkpoint it first"
        )
    reference = m1_blob_store(scratch)
    work = Path(tempfile.mkdtemp(dir=scratch))
    copy = work / "world.sqlite"
    try:
        shutil.copyfile(database, copy)
        with copy.open("rb") as handle:
            header = handle.read(100)
        connection = sqlite3.connect(copy, isolation_level=None)
        try:
            ours, others = split_schema(connection)
            wrong = sorted(
                name
                for name in ours.keys() | reference.keys()
                if ours.get(name) != reference.get(name)
            )
            if not wrong:
                return {"changed": False, "sha256": hashlib.sha256(copy.read_bytes()).hexdigest()}
            own = {
                name
                for name, (_kind, table, _sql) in (ours | reference).items()
                if name == "blob" or table == "blob"
            }
            if "blob" not in ours or not set(wrong) <= own:
                raise SystemExit(
                    "refresh-blob-schema: these objects of the blob store differ from M1's, and "
                    f"the blob table's own are all this step makes again: {wrong}"
                )
            for table in ("blob", "blob_data"):
                (count,) = connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()
                if count:
                    raise SystemExit(
                        f"refresh-blob-schema: {table} holds {count} rows; this step makes the "
                        "blob table again only when it is empty (it carries no row over)"
                    )
            settings, rows = _settings(connection), row_digests(connection)

            _make_the_blob_table_again(connection, reference, own)

            problems: list[str] = []
            now_ours, now_others = split_schema(connection)
            if now_ours != reference:
                problems.append("the blob store's schema is not M1's")
            if now_others != others:
                problems.append("another object of the schema changed")
            if row_digests(connection) != rows:
                problems.append("a row changed")
            if _settings(connection) != settings:
                problems.append("a setting of the file changed")
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                problems.append("integrity_check is not ok")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                problems.append("foreign_key_check finds a row")
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                problems.append("the log could not be checkpointed")
        finally:
            connection.close()
        with copy.open("rb") as handle:
            if handle.read(100)[18:20] != header[18:20]:  # the file format versions: 2 is WAL
                problems.append("the journal mode of the file changed")
        for suffix in ("-wal", "-shm"):
            if copy.with_name(copy.name + suffix).exists():
                problems.append(f"a {suffix} file is left beside the file")
        if problems:
            raise SystemExit(f"refresh-blob-schema: {'; '.join(problems)}; {database} is as it was")
        shutil.copyfile(copy, database)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {
        "changed": True,
        "differed": wrong,
        "made again": sorted(own & reference.keys()),
        "rows": {table: count for table, (count, _digest) in rows.items() if count},
        "bytes": database.stat().st_size,
        "sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
    }


async def main(arguments: argparse.Namespace) -> dict[str, Any]:
    work = Path(tempfile.mkdtemp(dir=arguments.scratch))
    try:
        if arguments.use:
            database = Path(arguments.use)
        else:
            database = await build(work)
            if arguments.write:
                shutil.copyfile(database, arguments.write)
                size = os.path.getsize(arguments.write)
                print("wrote", arguments.write, size, "bytes", file=sys.stderr)
        return {
            "world": await record(database, work, "world", None),
            "world_wire": await record(database, work, "world_wire", None, wire=True),
            "operations": {
                operation: await record(database, work, operation, operation)
                for operation in world.OPERATIONS
            },
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", maxsplit=1)[0])
    parser.add_argument("scratch", help="a directory to work in (temporary databases go there)")
    parser.add_argument("--write", help="copy the world the tree built to this file")
    parser.add_argument("--use", help="read this file instead of building the world")
    parser.add_argument(
        "--refresh-blob-schema",
        metavar="FILE",
        help="bring the blob store's schema in FILE (a world a tree wrote) to the one migration M1 "
        "of this tree creates, and change nothing else (see the docstring of this file)",
    )
    arguments = parser.parse_args()
    if arguments.refresh_blob_schema and (arguments.write or arguments.use):
        parser.error(
            "--refresh-blob-schema is a step of its own: it takes neither --write nor --use"
        )
    print("tree:", os.path.dirname(pyexchangeserver.__file__), file=sys.stderr)
    if arguments.refresh_blob_schema:
        done = refresh_blob_schema(Path(arguments.refresh_blob_schema), Path(arguments.scratch))
        print(json.dumps(done, indent=2, sort_keys=True))
    else:
        print(json.dumps(asyncio.run(main(arguments)), indent=2, sort_keys=True))
