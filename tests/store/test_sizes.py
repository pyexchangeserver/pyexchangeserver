"""A message of 45 MiB through the store, and what it holds.

The reason the store writes its bytes by blob I/O (``store/blobio.py``) is that a blob bound to a
statement costs SQLite twice its size, and a message of 45 MiB is what a phone sends. These are the
memory gates of the store, on a blob of 45 MiB (the largest photo send of these tests):

* ``put`` allocates, beyond the bytes the caller already holds, under 1 MiB in Python (a ``Blob``
  hashes the bytes where they are and keeps them) and a few megabytes in SQLite (its page cache,
  cut to 256 KiB while the blob moves): never a copy of the blob;
* ``read`` allocates the one ``bytes`` it returns and nothing else of its size;
* ``pieces`` holds one piece at a time, and the deep audit reads every blob that way;
* a second ``put`` of the same bytes writes nothing.

Heavy (peak memory is what is measured): run one at a time, under the shared lock.
"""

from __future__ import annotations

import gc
import hashlib
import os
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from blob_schema_support import Db, make_db
from pyexchangeserver.store import blobio, blobstore, session_scope
from pyexchangeserver.store.blobstore import audit, pieces, put, read
from write_lock_probe import BLOB_IO, BOUND, lock_probe, sqlite_memory_available, write_set

MIB = 1024 * 1024
SIZE = 45 * MIB


@pytest.fixture(scope="module")
def data() -> bytes:
    return os.urandom(SIZE)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    with session_scope(made.factory) as session:
        put(session, b"a first put, to get the statements compiled and cached")
    yield made
    made.engine.dispose()


def python_peak(work: Callable[[], Any]) -> tuple[Any, int]:
    """``work()``, and the most that Python allocated at once while it ran, beyond what it held
    before (``tracemalloc``: SQLite's own memory is not here, and is measured apart)."""
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = work()
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


def test_a_put_of_45_mib_allocates_under_1_mib_beyond_the_bytes_the_caller_holds(
    db: Db, data: bytes
) -> None:
    def store() -> None:
        with session_scope(db.factory) as session:
            put(session, data)

    with write_set() as writes, lock_probe() as probe:  # (set up before the measuring starts)
        _, peak = python_peak(store)
    sqlite = probe.sqlite_memory()

    assert peak < 1 * MIB, f"{peak:,} bytes allocated by Python"
    assert writes.sizes("blob_data", kinds=BLOB_IO) == [SIZE]  # (written once, in pieces)
    assert writes.written("blob_data", kinds=BOUND) == 0  # (and bound nowhere)
    if sqlite_memory_available():
        assert sqlite is not None
        assert sqlite.growth < 16 * MIB, f"SQLite's memory grew {sqlite.growth:,} bytes"


def test_a_second_put_of_the_same_45_mib_writes_nothing(db: Db, data: bytes) -> None:
    with session_scope(db.factory) as session:
        first = put(session, data)
    with write_set() as writes, session_scope(db.factory) as session:
        again, peak = python_peak(lambda: put(session, data))
    assert again == first and peak < 1 * MIB
    assert writes.written("blob_data") == 0 and writes.written("blob") == 0


def test_a_read_of_45_mib_allocates_the_bytes_it_returns_and_nothing_else_of_their_size(
    db: Db, data: bytes
) -> None:
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
    with session_scope(db.factory) as session, lock_probe() as probe:
        got, peak = python_peak(lambda: read(session, blob_id))
    assert got == data
    assert peak < SIZE + 1 * MIB, f"{peak:,} bytes allocated for a result of {SIZE:,}"
    sqlite = probe.sqlite_memory()
    if sqlite_memory_available():
        assert sqlite is not None
        assert sqlite.growth < 16 * MIB, f"SQLite's memory grew {sqlite.growth:,} bytes"


def test_the_pieces_of_45_mib_are_one_piece_in_memory_at_a_time(db: Db, data: bytes) -> None:
    with session_scope(db.factory) as session:
        blob_id = put(session, data)

    def hash_the_pieces() -> bytes:
        digest = hashlib.sha256()
        count = 0
        for piece in pieces(db.engine, blob_id, SIZE):
            digest.update(piece)
            count += 1
        assert count == SIZE // blobio.PIECE_BYTES + (1 if SIZE % blobio.PIECE_BYTES else 0)
        return digest.digest()

    digest, peak = python_peak(hash_the_pieces)
    assert digest == hashlib.sha256(data).digest()
    assert peak < 2 * blobio.PIECE_BYTES + 1 * MIB, f"{peak:,} bytes allocated"


def test_the_deep_audit_of_45_mib_reads_it_in_pieces(db: Db, data: bytes) -> None:
    with session_scope(db.factory) as session:
        put(session, data)

    def audit_deeply() -> blobstore.AuditReport:
        with session_scope(db.factory) as session:
            return audit(session, deep=True)

    report, peak = python_peak(audit_deeply)
    assert report.ok and report.rehashed == 2  # (the small one of the fixture, and this one)
    assert report.blob_bytes >= SIZE
    assert peak < 2 * blobio.PIECE_BYTES + 1 * MIB, f"{peak:,} bytes allocated"
