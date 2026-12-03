"""SQLite's incremental blob I/O: the primitives the blob store moves bytes with.

A blob bound to an INSERT costs SQLite twice its size while the statement runs (pysqlite binds with
SQLITE_TRANSIENT: SQLite copies the bytes, then builds the row from the copy), and the cached
statement keeps one more copy bound until the same SQL runs again. A read through the ORM is the
same the other way: SQLite assembles the blob in memory and pysqlite copies it into ``bytes``.

Here a blob of :data:`LARGE_BLOB_BYTES` or more is INSERTed as ``zeroblob(N)`` and written into the
row in pieces with ``sqlite3.Connection.blobopen`` on the session's own connection, in the same
transaction (:func:`write_blob`): SQLite holds none of it. A read does the same
(:func:`read_blob`), and the relay's reader is made of the same pieces. Everything below the
threshold, and every database that cannot do this (not SQLite through pysqlite), keeps the bound
INSERT and the ORM load.

This module knows tables and columns by name and nothing of what they hold: now a
message and a file are rows of the blob store (:mod:`pyexchangeserver.store.blobstore`), found
through the accessor (:mod:`pyexchangeserver.store.accessor`), and the one blob table is written
here and read here. What is left of the old columns (``item.mime_blob``, ``attachment.content``,
``outbound_message.mime_blob``, which release N still reads in the rows the previous release wrote)
is read by :func:`read_legacy`, :func:`read_head_legacy` and :func:`read_prefix_legacy`, and goes
with the legacy shim.

The threshold is one module constant, read when it is used, so that a test can raise it out of
reach and so get the bound path for the same rows.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

#: A blob of at least this many bytes is stored with incremental blob I/O, not bound to its INSERT.
LARGE_BLOB_BYTES = 256 * 1024
#: How much of a blob one write moves, and about how much one read of the relay's moves.
PIECE_BYTES = 256 * 1024
#: The page cache, in KiB, a connection has while it reads or writes a blob. SQLite's default is
#: 2000 KiB, and a blob run through it fills it: two megabytes of a message that no one will read
#: again. It is put back when the read or the write ends.
CACHE_KIB = 256


def is_large(size: int) -> bool:
    """Whether a blob of ``size`` bytes is stored (and read) with incremental blob I/O."""
    return size >= LARGE_BLOB_BYTES


def blob_connection(session: Session) -> sqlite3.Connection | None:
    """The ``sqlite3`` connection of ``session``'s own transaction, or ``None`` when the session is
    not on SQLite through pysqlite (so there is no ``blobopen`` to use and every blob stays bound).

    It is the session's own connection, not another from the pool: what the session has written and
    not yet committed is what a blob handle on it sees and writes into, and a rollback takes the
    blob with the rows.
    """
    driver = session.connection().connection.driver_connection
    return driver if isinstance(driver, sqlite3.Connection) else None


class StoredBlobError(Exception):
    """A stored blob is not the one whose length was read: it was changed, or went, since."""


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #


def write_blob(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    row_id: int,
    data: bytes | bytearray | memoryview,
) -> None:
    """Write ``data`` into the blob of ``column`` in row ``row_id`` of ``table``, which holds
    ``zeroblob(len(data))``, in pieces of :data:`PIECE_BYTES`. The pieces are views of ``data``:
    nothing is copied in Python, and SQLite copies each into its page cache once."""
    view = memoryview(data)
    with connection.blobopen(table, column, row_id) as blob:
        for start in range(0, len(view), PIECE_BYTES):
            blob.write(view[start : start + PIECE_BYTES])


def copy_blob(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    source_id: int,
    row_id: int,
    length: int,
) -> None:
    """Copy the ``length`` bytes of the blob of ``column`` in row ``source_id`` of ``table`` into
    the same column of row ``row_id``, which holds ``zeroblob(length)``, :data:`PIECE_BYTES` at a
    time: the pages go from one row to the other through SQLite's page cache and Python holds one
    piece. A source that is not ``length`` bytes (it changed, or went) is :class:`StoredBlobError`,
    and nothing is left half written for the caller to find: it is in the caller's transaction.

    Nothing in the application copies a blob: a copy of a message shares its
    blobs. (The write-set probe still wraps it, as it did, until the cleanup of release N+1.)"""
    with (
        connection.blobopen(table, column, source_id, readonly=True) as source,
        connection.blobopen(table, column, row_id) as target,
    ):
        if len(source) != length or len(target) != length:
            raise StoredBlobError(
                f"the {column} of {table} row {source_id} is {len(source)} bytes, and the copy "
                f"{len(target)}, not the {length} it was measured as"
            )
        for start in range(0, length, PIECE_BYTES):
            target.write(source.read(min(PIECE_BYTES, length - start)))


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


@contextlib.contextmanager
def lean_page_cache(connection: sqlite3.Connection) -> Iterator[None]:
    """Cut ``connection``'s page cache to :data:`CACHE_KIB` while a blob is read or written, and
    put it back after."""
    cache_size = connection.execute("PRAGMA cache_size").fetchone()[0]
    connection.execute(f"PRAGMA cache_size = {-CACHE_KIB}")
    try:
        yield
    finally:
        with contextlib.suppress(sqlite3.Error):
            connection.execute(f"PRAGMA cache_size = {cache_size}")


def lean_cache(session: Session, *blobs: bytes | None) -> AbstractContextManager[None]:
    """:func:`lean_page_cache` on the session's own connection for the length of the block, when one
    of ``blobs`` is large and the connection can do blob I/O; else nothing. For a writer whose
    INSERT or UPDATE runs before the :func:`~pyexchangeserver.store.blobstore.put` it ends with
    (the statement is a flush of its own), so that the pages of the blob run through the small
    cache from the first."""
    if not any(blob is not None and is_large(len(blob)) for blob in blobs):
        return contextlib.nullcontext()
    connection = blob_connection(session)
    return lean_page_cache(connection) if connection is not None else contextlib.nullcontext()


def read_blob_piece(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    row_id: int,
    length: int,
    start: int,
    want: int,
) -> bytes:
    """``want`` bytes from ``start`` of the blob of ``column`` in row ``row_id`` of ``table``, which
    was ``length`` bytes when it was measured, through a blob handle that lives for this read only.

    The handle is what holds a read transaction, so none outlives a piece, and a blob that is no
    longer ``length`` bytes (changed or emptied since) is :class:`StoredBlobError`, never a short or
    a wrong read.
    """
    with connection.blobopen(table, column, row_id, readonly=True) as blob:
        if len(blob) != length:
            raise StoredBlobError(
                f"the stored {column} of row {row_id} is {len(blob)} bytes, not the {length} it was"
            )
        blob.seek(start)
        data = blob.read(want)
    if len(data) != want:
        raise StoredBlobError(f"the stored {column} of row {row_id} is gone")
    return data


def read_blob(
    connection: sqlite3.Connection, table: str, column: str, row_id: int, length: int
) -> bytes:
    """The whole blob of ``length`` bytes, in one read straight from the database's pages into the
    one ``bytes`` returned: no copy in SQLite, none in Python beside the result."""
    with lean_page_cache(connection):
        return read_blob_piece(connection, table, column, row_id, length, 0, length)


# --------------------------------------------------------------------------- #
# The old columns (the rows the previous release wrote)
# --------------------------------------------------------------------------- #

#: How much of an old column :func:`read_head_legacy` reads at a time, and the most it reads before
#: it gives up on finding a blank line and reads the blob whole, as the ORM would.
HEAD_STEP = 64 * 1024
HEAD_LIMIT = 1024 * 1024


def read_legacy(
    session: Session, column: InstrumentedAttribute[Any], name: str, row_id: int
) -> bytes | None:
    """The bytes of the old column ``column`` (named ``name`` in the database) in the row with this
    ``id``: ``None`` for a NULL column or no row. One under :data:`LARGE_BLOB_BYTES` is read with
    its length in one statement, as the ORM loads a column; a large one by blob I/O on the session's
    own connection, straight into the one ``bytes`` (the ORM load assembles it in SQLite, and
    pysqlite copies it: twice its size)."""
    entity = column.class_
    length = func.length(column)
    row = session.execute(
        select(length, case((length < LARGE_BLOB_BYTES, column))).where(entity.id == row_id)
    ).first()
    if row is None or row[0] is None:
        return None
    size, short = row
    if size < LARGE_BLOB_BYTES:
        return bytes(short) if short is not None else b""
    connection = blob_connection(session)
    if connection is None:
        value = session.scalar(select(column).where(entity.id == row_id))
        return None if value is None else bytes(value)
    return read_blob(connection, entity.__tablename__, name, row_id, size)


def read_head_legacy(
    session: Session, column: InstrumentedAttribute[Any], name: str, row_id: int
) -> bytes | None:
    """The start of the old column's message up to and including its first blank line (CRLF CRLF, or
    LF LF, whichever comes first), read a piece at a time and no further: the header block of a
    stored message, without the message. ``None`` for a NULL column or no row; the whole blob when
    it has no blank line in its first :data:`HEAD_LIMIT` bytes, or is below the threshold, or cannot
    be read in pieces, as the ORM loads it."""
    entity = column.class_
    length = session.scalar(select(func.length(column)).where(entity.id == row_id))
    if length is None:
        return None
    connection = blob_connection(session) if is_large(length) else None
    if connection is not None:
        # (no cut of the page cache: a few kilobytes of pages, nothing to keep a blob out of)
        buffer = bytearray()
        for start in range(0, min(length, HEAD_LIMIT), HEAD_STEP):
            want = min(HEAD_STEP, length - start)
            buffer += read_blob_piece(
                connection, entity.__tablename__, name, row_id, length, start, want
            )
            ends = [e for e in (buffer.find(b"\r\n\r\n"), buffer.find(b"\n\n")) if e >= 0]
            if ends:
                first = min(ends)
                return bytes(buffer[: first + (4 if buffer[first] == 13 else 2)])
    value = session.scalar(select(column).where(entity.id == row_id))
    return None if value is None else bytes(value)


def read_prefix_legacy(
    session: Session, column: InstrumentedAttribute[Any], name: str, row_id: int, size: int
) -> bytes | None:
    """The first ``size`` bytes of the old column in the row with this ``id`` (all of it when it is
    shorter), or ``None`` for a NULL column or no row. A large one is read by blob I/O, only that
    much: SQLite's ``substr`` of a blob reads the whole of it."""
    entity = column.class_
    length = session.scalar(select(func.length(column)).where(entity.id == row_id))
    if length is None:
        return None
    if length == 0 or size <= 0:
        return b""  # (SQLite's substr of an empty blob is NULL, not an empty blob)
    connection = blob_connection(session) if is_large(length) else None
    if connection is not None:
        return read_blob_piece(
            connection, entity.__tablename__, name, row_id, length, 0, min(size, length)
        )
    value = session.scalar(select(func.substr(column, 1, size)).where(entity.id == row_id))
    return None if value is None else bytes(value)
