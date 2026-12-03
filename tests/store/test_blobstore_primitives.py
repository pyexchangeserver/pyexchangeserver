"""The primitives under the backfill (``store/blobstore.py``).

The commands that move a message of 45 MiB between ``item.mime_blob`` and ``blob_data`` cannot hold
it, so the bytes go a piece at a time between two blob handles on one connection. This is the
bytes' side of it, driven directly on the application's own schema (the commands are
``test_admin.py``):

* ``column_pieces`` / ``blob_pieces``: a range of a stored value, ``piece`` bytes at a time, through
  one handle, exactly the bytes asked for, at every boundary of the piece and of the range;
* ``streams_equal``: two streams of pieces are the same bytes whatever their pieces are;
* ``StreamedBlob`` and ``put_stream``: ``put`` for bytes known by their pieces. A blob it makes is
  the bytes of its hash (the pieces are hashed as they are written, and pieces that are not the
  bytes of the digest leave nothing behind), the rows it makes are the rows ``put`` makes, a blob
  that is there is found by its hash, and nothing of the blob's size is held in Python;
* ``write_stream``: the one writer of a blob handle in this module;
* ``recount`` / ``count_mismatches`` (``repair-blobs``) and ``delete_garbage`` (the reclaim of
  ``unshare-blobs``): a count is recounted from the references and nothing else is written; a blob
  is deleted only if nothing refers to it, looked up under the lock.
"""

from __future__ import annotations

import ast
import gc
import hashlib
import random
import sqlite3
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text

import pyexchangeserver
from blob_schema_support import (
    Db,
    add_attachment,
    add_item,
    add_outbound,
    make_db,
    refs,
    seed_connection,
    seed_world,
)
from pyexchangeserver.store import blobio, blobstore, session_scope
from pyexchangeserver.store.blobio import StoredBlobError
from pyexchangeserver.store.blobstore import (
    BlobIdentityError,
    StreamedBlob,
    blob_pieces,
    column_pieces,
    count_mismatches,
    delete_garbage,
    put,
    put_stream,
    recount,
    streams_equal,
    write_stream,
)

KIB = 1024
MIB = 1024 * KIB
LARGE = blobio.LARGE_BLOB_BYTES
PIECE = blobio.PIECE_BYTES


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


def data_of(size: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(size)


def pieces_of(data: bytes, piece: int) -> Callable[[], Iterator[bytes]]:
    """A source of ``data`` in pieces of ``piece`` bytes, that gives the same bytes every time."""

    def pieces() -> Iterator[bytes]:
        for start in range(0, len(data), piece):
            yield data[start : start + piece]

    return pieces


SIZES = [0, 1, 100, 255 * KIB, LARGE - 1, LARGE, LARGE + 1, 2 * LARGE, 3 * LARGE + 5, MIB + 7]


# --------------------------------------------------------------------------- #
# Reading a range through one handle
# --------------------------------------------------------------------------- #


def stored_item(db: Db, data: bytes | None) -> int:
    with session_scope(db.factory) as session:
        world = seed_world(session)
        return add_item(session, world, mime_blob_legacy=data)


def driver_of(db: Db) -> sqlite3.Connection:
    connection = sqlite3.connect(db.path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@pytest.mark.parametrize("size", SIZES)
def test_column_pieces_gives_exactly_the_range_asked_for(db: Db, size: int) -> None:
    data = data_of(size, 2)
    row = stored_item(db, data)
    driver = driver_of(db)
    ranges = [(0, None), (0, size), (size // 3, None), (size // 3, size // 2 + 1), (size, size)]
    ranges += [(max(size - 3, 0), size), (min(7, size), size)]
    for start, end in ranges:
        stop = size if end is None else end
        if not 0 <= start <= stop <= size:
            continue
        got = list(column_pieces(driver, "item", "mime_blob", row, start, end, expect=size))
        assert b"".join(got) == data[start:stop], (size, start, end)
        assert all(0 < len(p) <= PIECE for p in got)
    driver.close()


def test_column_pieces_cuts_pieces_of_the_size_asked(db: Db) -> None:
    data = data_of(1000, 3)
    row = stored_item(db, data)
    driver = driver_of(db)
    pieces = list(column_pieces(driver, "item", "mime_blob", row, piece=300))
    assert [len(p) for p in pieces] == [300, 300, 300, 100] and b"".join(pieces) == data
    driver.close()


def test_column_pieces_refuses_a_value_that_is_not_the_length_expected_or_too_short(db: Db) -> None:
    row = stored_item(db, data_of(1000, 4))
    driver = driver_of(db)
    with pytest.raises(StoredBlobError):
        list(column_pieces(driver, "item", "mime_blob", row, expect=999))
    with pytest.raises(StoredBlobError):
        list(column_pieces(driver, "item", "mime_blob", row, 0, 1001))
    with pytest.raises(StoredBlobError):
        list(column_pieces(driver, "item", "mime_blob", row, 1001))
    with pytest.raises(StoredBlobError):
        list(column_pieces(driver, "item", "mime_blob", row, 600, 500))
    with pytest.raises(sqlite3.OperationalError):  # (no such row)
        list(column_pieces(driver, "item", "mime_blob", row + 99))
    driver.close()


def test_column_pieces_holds_one_piece_in_memory_at_a_time(db: Db) -> None:
    data = data_of(8 * MIB, 5)
    row = stored_item(db, data)
    del data
    driver = driver_of(db)
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        digest = hashlib.sha256()
        total = 0
        for piece in column_pieces(driver, "item", "mime_blob", row, expect=8 * MIB):
            digest.update(piece)
            total += len(piece)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()
    # (the piece the caller holds, and the next one the generator has read; never the value)
    assert total == 8 * MIB and peak < 2 * PIECE + 64 * KIB, peak
    driver.close()


@pytest.mark.parametrize("size", [0, 1, LARGE - 1, LARGE, LARGE + 1, 3 * LARGE + 5])
def test_blob_pieces_reads_a_stored_blob_and_says_when_it_is_gone_or_not_its_size(
    db: Db, size: int
) -> None:
    data = data_of(size, 6)
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
    driver = driver_of(db)
    assert b"".join(blob_pieces(driver, blob_id, size)) == data
    assert b"".join(blob_pieces(driver, blob_id, size, size // 2)) == data[size // 2 :]
    with pytest.raises(StoredBlobError):
        list(blob_pieces(driver, blob_id, size + 1))
    with pytest.raises(StoredBlobError, match="gone"):
        list(blob_pieces(driver, blob_id + 99, size))
    driver.close()


# --------------------------------------------------------------------------- #
# streams_equal
# --------------------------------------------------------------------------- #


def chunked(data: bytes, sizes: list[int]) -> list[bytes]:
    out, at = [], 0
    for size in sizes:
        out.append(data[at : at + size])
        at += size
    out.append(data[at:])
    return out


@pytest.mark.parametrize("left_sizes", [[], [1], [5, 5], [3, 0, 4, 0], [10], [1] * 9], ids=str)
@pytest.mark.parametrize("right_sizes", [[], [2, 2, 2], [7], [0, 0, 1], [9], [4, 4]], ids=str)
def test_streams_are_equal_whatever_their_pieces(
    left_sizes: list[int], right_sizes: list[int]
) -> None:
    data = bytes(range(10))
    assert streams_equal(chunked(data, left_sizes), chunked(data, right_sizes))
    assert not streams_equal(chunked(data, left_sizes), chunked(data[:-1], right_sizes))
    assert not streams_equal(chunked(data[:-1], left_sizes), chunked(data, right_sizes))
    flipped = bytes([data[0] ^ 1]) + data[1:]
    assert not streams_equal(chunked(data, left_sizes), chunked(flipped, right_sizes))
    flipped = data[:-1] + bytes([data[-1] ^ 1])
    assert not streams_equal(chunked(data, left_sizes), chunked(flipped, right_sizes))


def test_empty_streams_are_equal_to_each_other_and_to_empty_pieces() -> None:
    assert streams_equal([], [])
    assert streams_equal([b""], [])
    assert streams_equal([], [b"", b""])
    assert not streams_equal([], [b"x"])
    assert not streams_equal([b"x"], [b""])
    assert streams_equal([memoryview(b"abc")], [b"a", memoryview(b"bc")])


# --------------------------------------------------------------------------- #
# StreamedBlob
# --------------------------------------------------------------------------- #


def test_a_streamed_blob_is_the_digest_and_size_of_its_pieces_and_cannot_change() -> None:
    data = data_of(300 * KIB, 7)
    blob = StreamedBlob.measure(pieces_of(data, 50 * KIB))
    assert blob.sha256 == hashlib.sha256(data).digest() and blob.size == len(data)
    assert b"".join(blob.pieces()) == data
    for attribute in ("sha256", "size", "_pieces", "extra"):
        with pytest.raises(AttributeError):
            setattr(blob, attribute, 1)
    with pytest.raises(AttributeError):
        del blob.size
    assert "SECRET" not in repr(StreamedBlob.measure(pieces_of(b"a SECRET", 4)))
    with pytest.raises(ValueError, match="32-byte"):
        StreamedBlob(pieces_of(b"", 1), b"short", 0)
    assert StreamedBlob.measure(pieces_of(b"", 1)).sha256 == hashlib.sha256(b"").digest()


# --------------------------------------------------------------------------- #
# put_stream is put
# --------------------------------------------------------------------------- #


def rows_of(db: Db) -> list[tuple[bytes, int, int, bytes]]:
    with seed_connection(db.path) as con:
        return [
            (bytes(sha), size, refs_, bytes(data))
            for sha, size, refs_, data in con.execute(
                "SELECT b.sha256, b.size, b.refs, d.data FROM blob b JOIN blob_data d "
                "ON d.blob_id = b.id ORDER BY b.sha256"
            )
        ]


@pytest.mark.parametrize("size", SIZES)
def test_put_stream_makes_the_rows_put_makes(tmp_path: Path, size: int) -> None:
    data = data_of(size, 8)
    one, two = make_db(tmp_path, "one.db"), make_db(tmp_path, "two.db")
    with session_scope(one.factory) as session:
        by_put = put(session, data)
    with session_scope(two.factory) as session:
        by_stream = put_stream(session, StreamedBlob.measure(pieces_of(data, 100 * KIB)))
    assert by_put == by_stream == 1
    assert rows_of(one) == rows_of(two)
    one.engine.dispose()
    two.engine.dispose()


@pytest.mark.parametrize("size", [0, 1, LARGE - 1, LARGE, LARGE + 1, MIB + 3])
def test_a_blob_that_is_there_is_found_by_its_hash_from_either_side(db: Db, size: int) -> None:
    data = data_of(size, 9)
    other = data_of(size + 1, 10)
    with session_scope(db.factory) as session:
        first = put(session, data)
        again = put_stream(session, StreamedBlob.measure(pieces_of(data, 70 * KIB)))
        second = put_stream(session, StreamedBlob.measure(pieces_of(other, 70 * KIB)))
        back = put(session, other)
    assert again == first and back == second and first != second
    assert len(rows_of(db)) == 2


def test_put_stream_uses_garbage_as_it_is(db: Db) -> None:
    data = data_of(LARGE + 5, 11)
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
    before = rows_of(db)
    with session_scope(db.factory) as session:
        assert put_stream(session, StreamedBlob.measure(pieces_of(data, PIECE))) == blob_id
    assert rows_of(db) == before and refs_of(db)[blob_id] == 0


def refs_of(db: Db) -> dict[int, int]:
    with session_scope(db.factory) as session:
        return refs(session)


def test_a_hash_hit_of_another_size_is_refused_and_writes_nothing(db: Db) -> None:
    data = data_of(LARGE + 9, 12)
    blob = StreamedBlob.measure(pieces_of(data, PIECE))
    with session_scope(db.factory) as session:  # a blob with this digest and another size
        session.connection().execute(
            text("INSERT INTO blob (sha256, size, refs) VALUES (:s, 5, 0)"), {"s": blob.sha256}
        )
        session.connection().execute(
            text("INSERT INTO blob_data (blob_id, data) VALUES (1, x'00')")
        )
    before = rows_of(db)
    with pytest.raises(BlobIdentityError), session_scope(db.factory) as session:
        put_stream(session, blob)
    assert rows_of(db) == before


@pytest.mark.parametrize("size", [100, LARGE + 17, 2 * LARGE])
def test_pieces_that_are_not_the_bytes_of_the_digest_leave_no_blob_behind(
    db: Db, size: int
) -> None:
    data = data_of(size, 13)
    blob = StreamedBlob.measure(pieces_of(data, 100 * KIB))
    flipped = bytes([data[0] ^ 1]) + data[1:]
    liar = StreamedBlob(pieces_of(flipped, 100 * KIB), blob.sha256, blob.size)
    with session_scope(db.factory) as session:
        with pytest.raises(BlobIdentityError):
            put_stream(session, liar)
        # even in a transaction that goes on, nothing of it is left to be found
        count = session.connection().execute(text("SELECT count(*) FROM blob")).scalar_one()
        assert count == 0
        assert (
            session.connection().execute(text("SELECT count(*) FROM blob_data")).scalar_one() == 0
        )


@pytest.mark.parametrize("delta", [-1, 1])
def test_pieces_of_another_length_than_the_size_are_refused(db: Db, delta: int) -> None:
    data = data_of(LARGE + 100, 14)
    blob = StreamedBlob.measure(pieces_of(data, 100 * KIB))
    wrong = StreamedBlob(pieces_of(data, 100 * KIB), blob.sha256, blob.size + delta)
    with session_scope(db.factory) as session:
        with pytest.raises((BlobIdentityError, StoredBlobError, ValueError)):
            put_stream(session, wrong)
        assert session.connection().execute(text("SELECT count(*) FROM blob")).scalar_one() == 0


def test_a_small_blob_is_bound_and_a_large_one_goes_in_by_blob_io(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, int]] = []
    real = blobstore.write_stream

    def spy(driver: Any, table: str, column: str, row_id: int, size: int, pieces: Any) -> None:
        calls.append((table, size))
        real(driver, table, column, row_id, size, pieces)

    monkeypatch.setattr(blobstore, "write_stream", spy)
    small, large = data_of(LARGE - 1, 15), data_of(LARGE, 16)
    with session_scope(db.factory) as session:
        put_stream(session, StreamedBlob.measure(pieces_of(small, PIECE)))
        assert calls == []
        put_stream(session, StreamedBlob.measure(pieces_of(large, PIECE)))
    assert calls == [("blob_data", LARGE)]


def test_put_stream_of_8_mib_holds_no_more_than_a_piece(db: Db) -> None:
    size = 8 * MIB
    seed_ = 17

    def pieces() -> Iterator[bytes]:  # (made as they are asked for: the source holds nothing)
        rnd = random.Random(seed_)
        for _ in range(size // PIECE):
            yield rnd.randbytes(PIECE)

    blob = StreamedBlob.measure(pieces)
    with session_scope(db.factory) as session:
        put(session, b"warm: the statements are compiled and cached")
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        with session_scope(db.factory) as session:
            put_stream(session, blob)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()
    assert peak < 1 * MIB, f"{peak:,} bytes allocated by Python"
    with session_scope(db.factory) as session:
        assert blobstore.audit(session, deep=True).ok


# --------------------------------------------------------------------------- #
# write_stream
# --------------------------------------------------------------------------- #


def test_write_stream_fills_a_zeroblob_exactly_and_refuses_what_does_not_fit(db: Db) -> None:
    row = stored_item(db, None)
    with seed_connection(db.path) as con:
        con.execute("UPDATE item SET mime_blob = zeroblob(10) WHERE id = ?", (row,))
    driver = driver_of(db)
    driver.execute("BEGIN IMMEDIATE")
    write_stream(driver, "item", "mime_blob", row, 10, [b"abc", b"defghij"])
    for pieces, match in (([b"abc"], "written"), ([b"abcdefghijk"], ".")):
        with pytest.raises((StoredBlobError, ValueError, sqlite3.Error), match=match):
            write_stream(driver, "item", "mime_blob", row, 10, pieces)
    with pytest.raises(StoredBlobError):
        write_stream(driver, "item", "mime_blob", row, 11, [b"x" * 11])  # (the row is 10 bytes)
    driver.execute("COMMIT")
    with seed_connection(db.path) as con:
        value = con.execute("SELECT mime_blob FROM item WHERE id = ?", (row,)).fetchone()[0]
    assert bytes(value)[:10] != b""
    driver.close()


# --------------------------------------------------------------------------- #
# repair-blobs: a count is recounted from the references and nothing else is written
# --------------------------------------------------------------------------- #


def refer_to_blobs(db: Db) -> dict[str, int]:
    """Blobs referred to by an item, an attachment and a queued send, so that each count is
    different; ``label -> blob id``."""
    with session_scope(db.factory) as session:
        world = seed_world(session)
        one = put(session, data_of(50, 20))
        two = put(session, data_of(60, 21))
        three = put(session, data_of(70, 22))
        put(session, data_of(80, 23))  # (garbage)
        a = add_item(session, world, mime_head=b"A: b\r\n\r\n", mime_body_id=one, mime_len=58)
        add_item(session, world, mime_head=b"A: b\r\n\r\n", mime_body_id=one, mime_len=58)
        add_attachment(session, a, blob_id=two)
        add_attachment(session, a, blob_id=one)
        add_outbound(session, state="queued", mime_head=b"", body_id=three, mime_len=70)
        return {"one": one, "two": two, "three": three}


@pytest.mark.no_blob_audit(
    reason="makes one count too high and one too low, to see count_mismatches name both"
)
def test_count_mismatches_names_every_blob_whose_count_is_wrong_with_both_numbers(db: Db) -> None:
    ids = refer_to_blobs(db)
    with session_scope(db.factory) as session:
        assert count_mismatches(session) == []
    with seed_connection(db.path) as con:
        con.execute("UPDATE blob SET refs = refs + 2 WHERE id = ?", (ids["one"],))
        con.execute("UPDATE blob SET refs = 0 WHERE id = ?", (ids["two"],))
    with session_scope(db.factory) as session:
        found = count_mismatches(session)
    assert [(m.blob_id, m.stored, m.counted) for m in found] == [
        (ids["one"], 5, 3),
        (ids["two"], 0, 1),
    ]


def test_recount_sets_refs_from_the_references_and_writes_nothing_else(db: Db) -> None:
    ids = refer_to_blobs(db)
    with seed_connection(db.path) as con:
        con.execute("UPDATE blob SET refs = refs + 2 WHERE id = ?", (ids["one"],))
        con.execute("UPDATE blob SET refs = 0 WHERE id = ?", (ids["two"],))
        con.execute("UPDATE blob SET refs = 9 WHERE refs = 0 AND id NOT IN (?)", (ids["two"],))
        others_before = con.execute(
            "SELECT id, sha256, size FROM blob UNION ALL SELECT blob_id, length(data), 0 "
            "FROM blob_data ORDER BY 1, 2"
        ).fetchall()
        items_before = con.execute("SELECT * FROM item ORDER BY id").fetchall()
    with session_scope(db.factory) as session:
        changed = recount(session, [m.blob_id for m in count_mismatches(session)])
    assert changed == 3  # (one, two, and the garbage blob that was made 9)
    with session_scope(db.factory) as session:
        assert count_mismatches(session) == []
        assert recount(session, [ids["one"], ids["two"]]) == 0
    with seed_connection(db.path) as con:
        assert (
            con.execute(
                "SELECT id, sha256, size FROM blob UNION ALL SELECT blob_id, length(data), 0 "
                "FROM blob_data ORDER BY 1, 2"
            ).fetchall()
            == others_before
        )
        assert con.execute("SELECT * FROM item ORDER BY id").fetchall() == items_before


# --------------------------------------------------------------------------- #
# delete_garbage: a blob goes only if nothing refers to it, looked up under the lock
# --------------------------------------------------------------------------- #


def test_delete_garbage_deletes_the_blobs_nothing_refers_to_and_only_those(db: Db) -> None:
    ids = refer_to_blobs(db)
    with session_scope(db.factory) as session:
        garbage = delete_garbage(session, max_bytes=MIB, max_blobs=100)
    assert (garbage.deleted, garbage.bytes, garbage.skipped, garbage.more) == (1, 80, (), False)
    with seed_connection(db.path) as con:
        assert {r[0] for r in con.execute("SELECT id FROM blob")} == set(ids.values())
        assert con.execute("SELECT count(*) FROM blob_data").fetchone()[0] == 3
    with session_scope(db.factory) as session:
        assert delete_garbage(session, max_bytes=MIB, max_blobs=100).deleted == 0
        assert blobstore.audit(session, deep=True).ok


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see delete_garbage skip and name it"
)
def test_a_blob_counted_at_zero_that_a_row_refers_to_is_skipped_and_named(db: Db) -> None:
    ids = refer_to_blobs(db)
    with seed_connection(db.path) as con:
        con.execute("UPDATE blob SET refs = 0 WHERE id = ?", (ids["two"],))  # a count too low
    with session_scope(db.factory) as session:
        garbage = delete_garbage(session, max_bytes=MIB, max_blobs=100)
    assert garbage.deleted == 1 and garbage.skipped == (ids["two"],)
    with seed_connection(db.path) as con:
        assert (
            con.execute("SELECT count(*) FROM blob WHERE id = ?", (ids["two"],)).fetchone()[0] == 1
        )
        assert (
            con.execute(
                "SELECT count(*) FROM blob_data WHERE blob_id = ?", (ids["two"],)
            ).fetchone()[0]
            == 1
        )


def test_delete_garbage_stops_at_its_budgets_and_says_where_to_go_on(db: Db) -> None:
    with session_scope(db.factory) as session:
        made = [put(session, data_of(100 * (n + 1), 30 + n)) for n in range(7)]
    taken: list[int] = []
    after = 0
    calls = 0
    while True:
        calls += 1
        with session_scope(db.factory) as session:
            garbage = delete_garbage(session, after=after, max_bytes=450, max_blobs=3)
        taken.append(garbage.deleted)
        assert garbage.deleted <= 3 and (garbage.deleted == 1 or garbage.bytes <= 450)
        if not garbage.more:
            break
        after = garbage.last_id
        assert calls < 20
    assert sum(taken) == 7 and calls >= 3
    with session_scope(db.factory) as session:
        assert session.scalar(select(blobstore.BlobRow.id)) is None
    assert made


# --------------------------------------------------------------------------- #
# Where the bytes are written
# --------------------------------------------------------------------------- #


def test_only_put_and_put_stream_insert_into_blob_data_and_only_write_stream_opens_a_handle() -> (
    None
):
    """``put`` is the writer of ``blob_data``, and ``put_stream`` is ``put`` for bytes that are not
    held: two functions, in the module that names the table; and in this module the one function
    that opens a blob handle for writing is ``write_stream`` (``tests/harness/test_probe.py``
    names
    it among the three that do, in the package)."""
    source = Path(blobstore.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    inserting: set[str] = set()
    handle_writers: set[str] = set()
    for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        for call in [n for n in ast.walk(function) if isinstance(n, ast.Call)]:
            inserts_data = isinstance(call.func, ast.Name) and call.func.id == "insert"
            if inserts_data and any(
                isinstance(a, ast.Name) and a.id == "BlobData" for a in call.args
            ):
                inserting.add(function.name)
            if isinstance(call.func, ast.Attribute) and call.func.attr == "blobopen":
                read_only = any(
                    k.arg == "readonly" and isinstance(k.value, ast.Constant) and k.value.value
                    for k in call.keywords
                )
                if not read_only:
                    handle_writers.add(function.name)
    assert inserting == {"put", "put_stream"}
    assert handle_writers == {"write_stream"}
    assert pyexchangeserver  # (the package this module is in)
