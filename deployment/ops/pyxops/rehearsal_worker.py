"""The parts of the rehearsal that read the copy's mail.

    <release>/.venv/bin/python -m pyxops.rehearsal_worker integrity DB
    <release>/.venv/bin/python -m pyxops.rehearsal_worker dump DB OUT [--reader auto|legacy|code]
    <release>/.venv/bin/python -m pyxops.rehearsal_worker q4 DB
    <release>/.venv/bin/python -m pyxops.rehearsal_worker q7 DB
    <release>/.venv/bin/python -m pyxops.rehearsal_worker sharing DB

``pyxops.rehearsal`` (the driver) runs these with the Python of the **release being rehearsed**, in
a capped scope, because the dump has to read a message the way that release's code reads it
(``Item.mime_blob``, ``OutboundMessage.mime_blob``, ``Attachment.content``), and that code lives in
the release's own virtual environment, not in the tooling's. Everything else the driver does is
stdlib.

**Each prints one JSON document and nothing else on standard output**: counts, sizes and (for a
dump) the SHA-256 of the whole dump. Never a header, a subject, an address, a file name or a byte of
a body. A failure prints the *name* of the exception and exits 1, not its text and not a
traceback: an exception's text can carry a value (a SQL parameter, a part of a name), and the driver
would withhold it anyway.

* ``dump`` writes one line per row to ``OUT`` (``table TAB id TAB length TAB sha256``, or ``-``
  twice for a row that holds no bytes), in table and id order, mode 0600: the per-row digests that
  the driver keeps in its scratch directory, compares, and deletes with it. ``--reader legacy``
  reads the old columns with plain SQL: what the release before the blob store reads, and the only
  way to read a database that has not been migrated. ``--reader code`` reads through the release's
  own models, with an engine that hides every bound parameter (``hide_parameters=True``). ``auto``
  is ``code`` for a database that has the blob store's columns and ``legacy`` for one that has not.
* ``q4``: how many ``item.body`` values are over 256 KiB, in size buckets, and their total (the
  blob-store question 4).
* ``q7``: the bytes of files that a message also holds in its body (question 7: what storing a file
  once inside the body would save).
* ``sharing``: the blob store's rows, distinct blobs, and the bytes sharing saves.

The three probes are plain SQL on a read-only connection; a probe someone adds
(``pyxops.rehearsal`` ``--probe``) follows the same rule: one JSON document of counts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

#: ``(table, the attribute the release's code reads, the column the previous release read)``.
#: In table order (alphabetical) and then id order: the order of a dump file, which the driver's
#: comparison of two files relies on.
READ = (
    ("attachment", "content", "content"),
    ("item", "mime_blob", "mime_blob"),
    ("outbound_message", "mime_blob", "mime_blob"),
)

#: The size classes of ``q4``: ``(name, lower bound exclusive, upper bound inclusive or None)``.
Q4_BUCKETS = (
    ("256k_512k", 256 * 1024, 512 * 1024),
    ("512k_1m", 512 * 1024, 1024 * 1024),
    ("1m_2m", 1024 * 1024, 2 * 1024 * 1024),
    ("2m_4m", 2 * 1024 * 1024, 4 * 1024 * 1024),
    ("4m_8m", 4 * 1024 * 1024, 8 * 1024 * 1024),
    ("8m_16m", 8 * 1024 * 1024, 16 * 1024 * 1024),
    ("over_16m", 16 * 1024 * 1024, None),
)


def emit(document: dict[str, Any]) -> None:
    """The one thing a worker prints."""
    sys.stdout.write(json.dumps(document, sort_keys=True) + "\n")
    sys.stdout.flush()


def read_only(path: Path) -> sqlite3.Connection:
    """A read-only connection in one read transaction (a probe judges one snapshot)."""
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=60, isolation_level=None)
    con.execute("BEGIN")
    return con


def columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})")}


# --------------------------------------------------------------------------- #
# integrity
# --------------------------------------------------------------------------- #


def integrity(path: Path) -> dict[str, Any]:
    """``PRAGMA integrity_check``: how many problems it found (0: it said ``ok``), never what."""
    with closing(read_only(path)) as con:
        answers = [str(row[0]) for row in con.execute("PRAGMA integrity_check")]
        problems = 0 if answers == ["ok"] else len(answers)
        return {
            "problems": problems,
            "pages": int(con.execute("PRAGMA page_count").fetchone()[0]),
            "page_size": int(con.execute("PRAGMA page_size").fetchone()[0]),
            "freelist_pages": int(con.execute("PRAGMA freelist_count").fetchone()[0]),
        }


# --------------------------------------------------------------------------- #
# the dump
# --------------------------------------------------------------------------- #


def read_engine(path: Path) -> Any:
    """An engine for reading the copy through the release's own models: the pragmas of the
    application's read-only engine (``store/database.py``), and **every bound parameter hidden**,
    so that an exception raised through it cannot print a value."""
    from sqlalchemy import create_engine, event

    engine = create_engine(
        f"sqlite+pysqlite:///{path}",
        hide_parameters=True,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA query_only=ON")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=60000")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin(connection: Any) -> None:
        connection.exec_driver_sql("BEGIN")

    return engine


def has_blob_store(path: Path) -> bool:
    with closing(read_only(path)) as con:
        return "mime_head" in columns(con, "item")


def legacy_rows(path: Path) -> Iterator[tuple[str, int, bytes | None]]:
    """Every row's old column, as SQL reads it: what the release before the blob store read."""
    with closing(read_only(path)) as con:
        for table, _attribute, column in READ:
            ids = [int(row[0]) for row in con.execute(f"SELECT id FROM {table} ORDER BY id")]
            for row_id in ids:
                (value,) = con.execute(
                    f"SELECT {column} FROM {table} WHERE id = ?", (row_id,)
                ).fetchone()
                if value is None:
                    yield table, row_id, None
                elif isinstance(value, bytes | bytearray | memoryview):
                    yield table, row_id, bytes(value)
                else:
                    yield table, row_id, str(value).encode("utf-8")


def code_rows(path: Path) -> Iterator[tuple[str, int, bytes | None]]:
    """Every row's message or file, as the release's own code reads it, one row at a time (a message
    of tens of MiB is in memory alone and goes before the next is read)."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from pyexchangeserver.store.models import Attachment, Item, OutboundMessage

    models: dict[str, Any] = {
        "item": Item,
        "outbound_message": OutboundMessage,
        "attachment": Attachment,
    }
    engine = read_engine(path)
    try:
        with Session(engine) as session:
            for table, attribute, _column in READ:
                model = models[table]
                ids = [int(i) for i in session.scalars(select(model.id).order_by(model.id))]
                for row_id in ids:
                    row = session.get(model, row_id)
                    if row is None:  # (gone since the ids were read; a copy does not change)
                        yield table, row_id, None
                        continue
                    value = getattr(row, attribute)
                    session.expunge(row)
                    yield table, row_id, None if value is None else bytes(value)
    finally:
        engine.dispose()


def dump(path: Path, out: Path, reader: str) -> dict[str, Any]:
    """Write the per-row digests to ``out`` and return the counts and the digest of the whole."""
    if reader == "auto":
        reader = "code" if has_blob_store(path) else "legacy"
    rows = legacy_rows(path) if reader == "legacy" else code_rows(path)
    whole = hashlib.sha256()
    count: dict[str, int] = {table: 0 for table, _a, _c in READ}
    size: dict[str, int] = {table: 0 for table, _a, _c in READ}
    empty = 0
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        for table, row_id, data in rows:
            if data is None:
                empty += 1
                line = f"{table}\t{row_id}\t-\t-\n".encode()
            else:
                size[table] += len(data)
                line = (
                    f"{table}\t{row_id}\t{len(data)}\t{hashlib.sha256(data).hexdigest()}\n".encode()
                )
            count[table] += 1
            whole.update(line)
            handle.write(line)
    return {
        "rows": count,
        "bytes": size,
        "without_bytes": empty,
        "digest": whole.hexdigest(),
    }


# --------------------------------------------------------------------------- #
# the probes (plain SQL, read-only)
# --------------------------------------------------------------------------- #


def q4(path: Path) -> dict[str, Any]:
    """``item.body`` over 256 KiB, in size buckets, and their total. The size is the body's UTF-8
    bytes (``length`` of a TEXT value counts characters)."""
    with closing(read_only(path)) as con:
        row = con.execute(
            "SELECT count(*), COALESCE(sum(n), 0) FROM "
            "(SELECT length(CAST(body AS BLOB)) AS n FROM item WHERE body IS NOT NULL)"
        ).fetchone()
        document: dict[str, Any] = {"item_body": {"rows": int(row[0]), "bytes": int(row[1])}}
        buckets: dict[str, dict[str, int]] = {}
        over_rows = over_bytes = 0
        for name, low, high in Q4_BUCKETS:
            upper = "" if high is None else f" AND n <= {high}"
            found = con.execute(
                "SELECT count(*), COALESCE(sum(n), 0) FROM "
                "(SELECT length(CAST(body AS BLOB)) AS n FROM item WHERE body IS NOT NULL) "
                f"WHERE n > {low}{upper}"
            ).fetchone()
            buckets[name] = {"rows": int(found[0]), "bytes": int(found[1])}
            over_rows += int(found[0])
            over_bytes += int(found[1])
        document["over_256k"] = {"rows": over_rows, "bytes": over_bytes}
        document["buckets"] = buckets
        return document


def q7(path: Path) -> dict[str, Any]:
    """The bytes of files that a message also holds in its body: every attachment row of an item
    that has a stored message holds a file the message carries (base64) in its body as well. The
    saving of storing the file once is those bytes, against everything stored for messages and
    files (``saving_per_mille``)."""
    with closing(read_only(path)) as con:
        if "mime_head" in columns(con, "item"):  # (the blob store is there: either form)
            message = "(i.mime_head IS NOT NULL OR i.mime_blob IS NOT NULL)"
            message_bytes = "COALESCE(i.mime_len, length(i.mime_blob), 0)"
        else:
            message = "(i.mime_blob IS NOT NULL)"
            message_bytes = "length(i.mime_blob)"
        if "blob_id" in columns(con, "attachment"):
            file_bytes = (
                "COALESCE((SELECT size FROM blob WHERE id = a.blob_id), length(a.content), 0)"
            )
        else:
            file_bytes = "COALESCE(length(a.content), 0)"
        messages = con.execute(
            f"SELECT count(*), COALESCE(sum({message_bytes}), 0) FROM item i WHERE {message}"
        ).fetchone()
        everything = con.execute(
            f"SELECT count(*), COALESCE(sum({file_bytes}), 0) FROM attachment a"
        ).fetchone()
        inside = con.execute(
            f"SELECT count(*), COALESCE(sum({file_bytes}), 0) FROM attachment a "
            f"JOIN item i ON i.id = a.item_id WHERE {message}"
        ).fetchone()
        stored = int(messages[1]) + int(everything[1])
        return {
            "messages": {"rows": int(messages[0]), "bytes": int(messages[1])},
            "attachments": {"rows": int(everything[0]), "bytes": int(everything[1])},
            "attachments_in_messages": {"rows": int(inside[0]), "bytes": int(inside[1])},
            "saving_per_mille": (1000 * int(inside[1]) // stored) if stored else 0,
        }


def sharing(path: Path) -> dict[str, Any]:
    """What the blob store shares: rows that refer to a blob, the distinct blobs they refer to, and
    the bytes that sharing saves (the bytes the rows would hold if each held its own copy, less the
    bytes stored), for message bodies, for files and together."""
    with closing(read_only(path)) as con:
        if "blob" not in {
            str(row[0]) for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } or "mime_body_id" not in columns(con, "item"):
            return {"present": 0}
        sizes = {int(r[0]): int(r[1]) for r in con.execute("SELECT id, size FROM blob")}
        kinds = {
            "body": (
                "SELECT blob_id, count(*) FROM ("
                "SELECT mime_body_id AS blob_id FROM item WHERE mime_body_id IS NOT NULL "
                "UNION ALL SELECT body_id FROM outbound_message WHERE body_id IS NOT NULL) "
                "GROUP BY blob_id"
            ),
            "file": (
                "SELECT blob_id, count(*) FROM attachment WHERE blob_id IS NOT NULL "
                "GROUP BY blob_id"
            ),
        }
        document: dict[str, Any] = {"present": 1}
        together: dict[int, int] = {}
        for kind, sql in kinds.items():
            found = {int(r[0]): int(r[1]) for r in con.execute(sql)}
            for blob_id, n in found.items():
                together[blob_id] = together.get(blob_id, 0) + n
            document[kind] = summary(found, sizes)
        document["all"] = summary(together, sizes)
        document["blobs"] = {
            "rows": len(sizes),
            "bytes": sum(sizes.values()),
            "unreferenced": sum(1 for blob_id in sizes if blob_id not in together),
        }
        return document


def summary(references: dict[int, int], sizes: dict[int, int]) -> dict[str, int]:
    """``rows`` refer to ``distinct_blobs`` blobs; ``bytes_referenced`` is what the rows would hold
    with a copy each, ``bytes_stored`` what the blobs hold, ``bytes_saved`` the difference."""
    rows = sum(references.values())
    referenced = sum(n * sizes.get(blob_id, 0) for blob_id, n in references.items())
    stored = sum(sizes.get(blob_id, 0) for blob_id in references)
    return {
        "rows": rows,
        "distinct_blobs": len(references),
        "bytes_referenced": referenced,
        "bytes_stored": stored,
        "bytes_saved": referenced - stored,
    }


# --------------------------------------------------------------------------- #
# command line
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.rehearsal_worker")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("integrity", "q4", "q7", "sharing"):
        sub.add_parser(name).add_argument("database", type=Path)
    p_dump = sub.add_parser("dump")
    p_dump.add_argument("database", type=Path)
    p_dump.add_argument("out", type=Path)
    p_dump.add_argument("--reader", choices=("auto", "legacy", "code"), default="auto")
    args = parser.parse_args(argv)
    probes = {"integrity": integrity, "q4": q4, "q7": q7, "sharing": sharing}
    try:
        if args.command == "dump":
            emit(dump(args.database, args.out, args.reader))
        else:
            emit(probes[args.command](args.database))
    except Exception as exc:  # noqa: BLE001 - its name is all that is said
        sys.stderr.write(f"rehearsal_worker: {type(exc).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
