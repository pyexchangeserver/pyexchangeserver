"""``store/blobstore.py`` and ``admin check-blobs``.

``blobstore`` is the one module that writes or reads a blob's rows. Nothing else of the application
calls it yet (the accessor and the shared writers do now), so these tests drive
it directly, on the application's own schema:

* ``Blob``: immutable bytes with the SHA-256 taken from them, and nothing else carries a digest;
* ``split_mime`` / ``join_mime``: the header block that stays in a row and the body that goes to the
  store, over every line ending, at the limit and a byte beyond it, and the join that returns the
  input byte for byte;
* ``put`` / ``read`` / ``pieces``: round trips at every boundary of the blob-I/O threshold, the way
  the bytes are written (blob I/O from 256 KiB, a bound INSERT below, never a statement that binds
  megabytes), a hash hit of another size, a garbage blob reused, the empty blob;
* ``audit``: finds each corruption that is seeded (on a plain connection, foreign keys off, the way
  nothing in the application can), and says nothing of the bytes it found them in;
* ``check-blobs``: the command, read-only, counts and ids, a non-zero exit on a violation.

The 45 MiB round trips and their memory are ``test_sizes.py``.
"""

from __future__ import annotations

import hashlib
import inspect
import random
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, delete, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

import pyexchangeserver
from blob_schema_support import (
    Db,
    World,
    add_attachment,
    add_item,
    add_outbound,
    make_db,
    refs,
    seed_connection,
    seed_world,
)
from pyexchangeserver.admin.cli import main
from pyexchangeserver.content.headerguard import DEFAULT_MAX_HEADER_BYTES
from pyexchangeserver.store import (
    Attachment,
    Item,
    blobio,
    blobstore,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    session_scope,
)
from pyexchangeserver.store.blobio import StoredBlobError
from pyexchangeserver.store.blobstore import (
    Blob,
    BlobIdentityError,
    Finding,
    audit,
    join_mime,
    pieces,
    put,
    read,
    split_mime,
)
from write_lock_probe import BLOB_IO, BOUND, write_set

KIB = 1024
LARGE = blobio.LARGE_BLOB_BYTES  # 256 KiB: the first size that is written by blob I/O
HEAD_MAX = blobstore.HEAD_MAX_BYTES
EMPTY_SHA256 = hashlib.sha256(b"").digest()
_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


def random_bytes(size: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(size)


def checked_out(engine: Engine) -> int:
    assert isinstance(engine.pool, QueuePool)
    return engine.pool.checkedout()


# --------------------------------------------------------------------------- #
# Blob
# --------------------------------------------------------------------------- #


def test_a_blob_is_bytes_and_the_sha256_taken_from_them() -> None:
    data = b"From: a@example.com\r\n\r\nhello"
    blob = Blob(data)
    assert blob.sha256 == hashlib.sha256(data).digest() and len(blob.sha256) == 32
    assert blob.size == len(blob) == len(data)
    assert blob.tobytes() is data  # (the object it was built from: no copy)
    assert blob.view().readonly and bytes(blob.view()) == data
    assert Blob(b"").sha256 == EMPTY_SHA256 and Blob(b"").size == 0
    assert Blob(data) == blob and hash(Blob(data)) == hash(blob) and Blob(b"x") != blob


def test_a_blob_cannot_be_changed() -> None:
    blob = Blob(b"abc")
    for attribute in ("sha256", "_data", "size", "extra"):
        with pytest.raises(AttributeError):
            setattr(blob, attribute, b"x")
    with pytest.raises(AttributeError):
        del blob.sha256
    assert not hasattr(blob, "__dict__")


def test_a_blob_shows_no_bytes() -> None:
    assert "SECRET" not in repr(Blob(b"a SECRET message")) and "size=16" in repr(Blob(b"x" * 16))


def test_a_blob_refuses_whatever_could_change_under_its_hash() -> None:
    """Hashed and then kept, a ``bytearray`` could change under the digest that every later message
    with these bytes is found by: it is refused, and so is a view of one, however it is made."""
    mutable = bytearray(b"abc")
    refused_kinds: list[Any] = [
        mutable,
        memoryview(mutable),
        memoryview(mutable).toreadonly(),
        "text",
        None,
        memoryview(b"abcd").cast("H"),  # (not bytes)
        memoryview(b"abcdef")[::2],  # (not contiguous)
    ]
    for refused in refused_kinds:
        with pytest.raises(TypeError):
            Blob(refused)
    raw = b"0123456789"
    body = Blob(memoryview(raw)[3:])  # a read-only view of bytes is not copied
    assert body.size == 7 and body.view().obj is raw
    assert body.sha256 == hashlib.sha256(raw[3:]).digest() and body.tobytes() == raw[3:]
    message_in_a_buffer: Any = bytearray(b"A: b\n\nbody")
    with pytest.raises(TypeError):
        Blob(split_mime(message_in_a_buffer)[1])  # (the body of a mutable message)


def test_nothing_but_the_bytes_carries_a_digest() -> None:
    """``put`` and ``Blob`` take the data and compute the hash: no parameter passes one in."""
    assert list(inspect.signature(Blob.__init__).parameters) == ["self", "data"]
    assert list(inspect.signature(put).parameters) == ["session", "data"]
    positional: Any = (b"x", EMPTY_SHA256)
    keyword: Any = {"sha256": EMPTY_SHA256}
    with pytest.raises(TypeError):
        Blob(*positional)
    with pytest.raises(TypeError):
        Blob(b"x", **keyword)


def test_the_header_limit_is_the_products() -> None:
    assert HEAD_MAX == DEFAULT_MAX_HEADER_BYTES == 256 * KIB


# --------------------------------------------------------------------------- #
# split_mime and join_mime
# --------------------------------------------------------------------------- #


def _block(total: int, eol: bytes = b"\r\n") -> bytes:
    """A header block of exactly ``total`` bytes, its blank line included."""
    filler = total - len(b"X: ") - 2 * len(eol)
    assert filler >= 0
    return b"X: " + b"a" * filler + eol + eol


SPLITS: list[tuple[str, bytes, bytes, bytes]] = [
    ("CRLF", b"A: b\r\nC: d\r\n\r\nbody", b"A: b\r\nC: d\r\n\r\n", b"body"),
    ("LF", b"A: b\nC: d\n\nbody", b"A: b\nC: d\n\n", b"body"),
    ("LF lines, a CRLF blank line", b"A: b\n\r\nbody", b"A: b\n\r\n", b"body"),
    ("CRLF lines, an LF blank line", b"A: b\r\n\nbody", b"A: b\r\n\n", b"body"),
    ("the first blank line, LF", b"A: b\n\nbody\r\n\r\nmore", b"A: b\n\n", b"body\r\n\r\nmore"),
    ("the first blank line, CRLF", b"A: b\r\n\r\nbody\n\nmore", b"A: b\r\n\r\n", b"body\n\nmore"),
    ("a header block only", b"A: b\r\n\r\n", b"A: b\r\n\r\n", b""),
    ("no blank line", b"A: b\r\nC: d", b"", b"A: b\r\nC: d"),
    ("no blank line, a final CRLF", b"A: b\r\nC: d\r\n", b"", b"A: b\r\nC: d\r\n"),
    ("no blank line, bare LF", b"A: b\nC: d\n", b"", b"A: b\nC: d\n"),
    ("a message that opens with a blank line, CRLF", b"\r\nbody\r\n", b"\r\n", b"body\r\n"),
    ("a message that opens with a blank line, LF", b"\nbody\n", b"\n", b"body\n"),
    ("a lone CR is no line end", b"A: b\r\rC: d\r\n\r\nbody", b"A: b\r\rC: d\r\n\r\n", b"body"),
    ("a lone CR and no blank line", b"A: b\r\rC: d\r", b"", b"A: b\r\rC: d\r"),
    ("lone CRs in the body", b"A: b\r\n\r\none\rtwo\r\r", b"A: b\r\n\r\n", b"one\rtwo\r\r"),
    ("NUL bytes", b"A: b\r\n\r\n\x00\x00\x00", b"A: b\r\n\r\n", b"\x00\x00\x00"),
    ("one lone CR", b"\r", b"", b"\r"),
    ("empty", b"", b"", b""),
]


@pytest.mark.parametrize(
    ("raw", "head", "body"), [pytest.param(*case[1:], id=case[0]) for case in SPLITS]
)
def test_a_message_is_cut_at_its_first_blank_line_and_joined_back_byte_for_byte(
    raw: bytes, head: bytes, body: bytes
) -> None:
    got_head, got_body = split_mime(raw)
    assert isinstance(got_head, bytes) and got_head == head
    assert bytes(got_body) == body
    assert got_body.obj is raw  # (a view of the message: the body of 45 MiB is not copied)
    assert join_mime(got_head, got_body) == raw
    assert join_mime(head, body) == raw


@pytest.mark.parametrize("eol", [b"\r\n", b"\n"], ids=["CRLF", "LF"])
def test_a_header_block_of_exactly_256_kib_is_the_head_and_one_byte_more_is_not(eol: bytes) -> None:
    """The head is kept in the row when the blank line ends within 256 KiB (``HEAD_MAX_BYTES``)."""
    for total, kept in ((HEAD_MAX - 1, True), (HEAD_MAX, True), (HEAD_MAX + 1, False)):
        raw = _block(total, eol) + b"BODY"
        head, body = split_mime(raw)
        assert head == (raw[:total] if kept else b""), total
        assert bytes(body) == (b"BODY" if kept else raw)
        assert join_mime(head, body) == raw


def test_a_blank_line_that_straddles_the_limit_is_beyond_it() -> None:
    """The first LF of the blank line is the 256 KiB-th byte and the second the next one."""
    raw = _block(HEAD_MAX + 1, b"\n") + b"BODY"
    assert raw[HEAD_MAX - 1 : HEAD_MAX + 1] == b"\n\n"
    assert split_mime(raw)[0] == b""


def test_a_long_message_with_no_blank_line_is_scanned_for_the_head_only() -> None:
    raw = b"A: " + b"x" * 4096 + (b"\r\n" + b"y" * 70) * 30000  # ~2 MiB, no blank line
    head, body = split_mime(raw)
    assert head == b"" and body.nbytes == len(raw)


def _oracle(raw: bytes) -> int:
    """The length of the head by the definition, a line at a time: the end of the first empty line
    (a line that is only a line end, LF or CRLF), 0 when there is none within the limit."""
    position = 0
    while True:
        line_end = raw.find(b"\n", position)
        if line_end == -1:
            return 0
        if raw[position:line_end] in (b"", b"\r"):
            return line_end + 1 if line_end + 1 <= HEAD_MAX else 0
        position = line_end + 1
        if position >= HEAD_MAX:
            return 0


PIECES = [b"a", b"Subject: x", b":", b" ", b"\r\n", b"\n", b"\r", b"\x00", b"\r\n\r\n", b"\n\n"]
MESSAGES = st.one_of(
    st.binary(max_size=200),
    st.lists(st.sampled_from(PIECES), max_size=40).map(b"".join),
)


@settings(max_examples=400, deadline=None, database=None)
@given(raw=MESSAGES)
def test_split_and_join_are_inverse_and_agree_with_the_line_by_line_definition(raw: bytes) -> None:
    head, body = split_mime(raw)
    assert join_mime(head, body) == raw
    assert len(head) == _oracle(raw)
    assert bytes(body) == raw[len(head) :]
    if head:
        assert head.endswith((b"\n\n", b"\n\r\n")) or head in (b"\n", b"\r\n")
        assert len(head) <= HEAD_MAX


@settings(max_examples=60, deadline=None, database=None)
@given(
    total=st.integers(HEAD_MAX - 8, HEAD_MAX + 8),
    eol=st.sampled_from([b"\r\n", b"\n"]),
    tail=st.binary(max_size=40),
)
def test_split_and_join_at_the_limit(total: int, eol: bytes, tail: bytes) -> None:
    raw = _block(total, eol) + tail
    head, body = split_mime(raw)
    assert join_mime(head, body) == raw
    assert len(head) == _oracle(raw) == (total if total <= HEAD_MAX else 0)


def test_join_accepts_views_and_empty_parts() -> None:
    assert join_mime(b"", b"") == b"" and join_mime(b"H\n\n", b"") == b"H\n\n"
    assert join_mime(b"", memoryview(b"body")) == b"body"
    assert join_mime(memoryview(b"H\n\n"), memoryview(b"body")) == b"H\n\nbody"


# --------------------------------------------------------------------------- #
# put, read and pieces
# --------------------------------------------------------------------------- #

SIZES = [0, 1, 255 * KIB, 256 * KIB, 256 * KIB + 1, 3 * 256 * KIB + 5]


@pytest.mark.parametrize("size", SIZES, ids=[f"{s}" for s in SIZES])
def test_put_read_and_pieces_round_trip_at_every_boundary(db: Db, size: int) -> None:
    data = random_bytes(size, seed=size + 1)
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
        assert read(session, blob_id) == data  # (inside the transaction that wrote it)
    with session_scope(db.factory) as session:
        assert read(session, blob_id) == data
        stored = session.execute(text("SELECT sha256, size, refs FROM blob")).one()
    assert tuple(stored) == (hashlib.sha256(data).digest(), size, 0)
    got = list(pieces(db.engine, blob_id, size))
    assert b"".join(got) == data
    assert len(got) == -(-size // blobio.PIECE_BYTES)
    assert all(len(p) <= blobio.PIECE_BYTES for p in got)
    for piece_size in (1000, 70_000):
        got = list(pieces(db.engine, blob_id, size, piece_size))
        assert b"".join(got) == data
        assert len(got) == -(-size // piece_size) and all(len(p) <= piece_size for p in got)
    read_only = create_read_only_engine(db.url)
    try:
        assert b"".join(pieces(read_only, blob_id, size)) == data
    finally:
        read_only.dispose()


@pytest.mark.parametrize("size", SIZES, ids=[f"{s}" for s in SIZES])
def test_the_bytes_go_in_by_blob_io_from_256_kib_and_bound_below_it(db: Db, size: int) -> None:
    data = random_bytes(size, seed=size + 2)
    with write_set() as writes, session_scope(db.factory) as session:
        put(session, data)
    assert writes.written("blob_data") == size
    assert writes.written("blob_data", kinds=BLOB_IO) == (size if size >= LARGE else 0)
    assert writes.written("blob_data", kinds=BOUND) == (0 if size >= LARGE else size)
    assert writes.written("blob", kinds=BOUND) == 32  # (the hash: the only bytes of the row)
    assert writes.sizes("blob_data", kinds=BLOB_IO) == ([size] if size >= LARGE else [])


def test_no_statement_binds_or_copies_megabytes(db: Db) -> None:
    """A 3 MiB blob: every parameter of every statement of the put is a few bytes, and the bytes
    reach the database through the blob handle, in pieces of 256 KiB."""
    data = random_bytes(3 * 1024 * KIB, seed=9)
    bound: list[int] = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def record(_conn, _cursor, _statement, parameters, *_rest):  # noqa: ANN001, ANN202
        for value in parameters or ():
            if isinstance(value, bytes | bytearray | memoryview | str):
                bound.append(len(value))

    with session_scope(db.factory) as session:
        put(session, data)
    event.remove(db.engine, "before_cursor_execute", record)
    assert bound and max(bound) == 32  # (the hash)


def test_the_same_bytes_are_one_blob_and_the_second_put_writes_nothing(db: Db) -> None:
    data = random_bytes(LARGE + 10, seed=3)
    with session_scope(db.factory) as session:
        first = put(session, data)
        assert put(session, data) == first and put(session, Blob(data)) == first
        assert put(session, memoryview(data)) == first
    with write_set() as writes, session_scope(db.factory) as session:
        assert put(session, data) == first
        assert put(session, bytes(data)) == first
        other = put(session, data + b"!")
    assert other != first
    assert writes.written("blob_data") == len(data) + 1  # (only the one that is new)
    assert writes.sizes("blob_data", kinds=BLOB_IO) == [len(data) + 1]
    with session_scope(db.factory) as session:
        assert session.execute(text("SELECT count(*) FROM blob")).scalar_one() == 2


def test_put_refuses_a_mutable_buffer(db: Db) -> None:
    mutable: Any = bytearray(b"abc")
    with pytest.raises(TypeError), session_scope(db.factory) as session:
        put(session, mutable)


def test_a_hash_hit_of_another_size_raises_and_overwrites_nothing(db: Db) -> None:
    """Either two byte strings share a SHA-256 or the stored row is wrong: in neither case is the
    stored blob the blob of these bytes, and in neither is it touched."""
    data = b"these are the bytes"
    with seed_connection(db.path) as raw:
        raw.execute(
            "INSERT INTO blob (id, sha256, size) VALUES (7, ?, ?)",
            (hashlib.sha256(data).digest(), len(data) + 1),
        )
        raw.execute("INSERT INTO blob_data VALUES (7, ?)", (data + b"?",))
    with pytest.raises(BlobIdentityError, match="blob 7"), session_scope(db.factory) as session:
        put(session, data)
    with session_scope(db.factory) as session:
        rows = session.execute(text("SELECT id, size FROM blob")).all()
        assert [tuple(r) for r in rows] == [(7, len(data) + 1)]
        assert session.execute(text("SELECT data FROM blob_data")).scalar_one() == data + b"?"


def test_a_garbage_blob_is_reused_as_it_is(db: Db) -> None:
    """Nothing refers to it (``refs = 0``) and it is still the blob of these bytes: ``put`` finds
    it and writes nothing, the reference that follows counts it again."""
    data = random_bytes(LARGE + 1, seed=4)
    with session_scope(db.factory) as session:
        world = seed_world(session)
        blob_id = put(session, data)
        row = add_attachment(session, add_item(session, world), blob_id=blob_id)
        assert refs(session) == {blob_id: 1}
        session.execute(delete(Attachment).where(Attachment.id == row))
        assert refs(session) == {blob_id: 0}
    with write_set() as writes, session_scope(db.factory) as session:
        again = put(session, data)
        assert refs(session) == {blob_id: 0}
        add_attachment(session, add_item(session, world), blob_id=again)
        assert refs(session) == {blob_id: 1}
    assert again == blob_id and writes.written("blob_data") == 0 and writes.written("blob") == 0
    with session_scope(db.factory) as session:
        assert read(session, blob_id) == data


def test_empty_content_is_the_one_zero_length_blob(db: Db) -> None:
    """The empty case: ``put(b"")`` is a blob like any other, found by the hash of nothing, that
    reads back as ``b""`` (not ``None``) and has no pieces. An attachment's empty content refers to
    it; ``blob_id`` NULL stays 'no content'."""
    with session_scope(db.factory) as session:
        first = put(session, b"")
        assert put(session, b"") == first and put(session, Blob(b"")) == first
        assert read(session, first) == b""
        stored = session.execute(
            text("SELECT sha256, size, typeof(data) FROM blob JOIN blob_data ON blob_id = id")
        ).one()
    assert tuple(stored) == (EMPTY_SHA256, 0, "blob")
    assert list(pieces(db.engine, first, 0)) == []


def test_without_blob_io_every_size_is_bound(db: Db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A database that is not SQLite through pysqlite has no ``blobopen``: the INSERT binds the
    bytes, as it did before blob I/O."""
    monkeypatch.setattr(blobio, "blob_connection", lambda session: None)
    data = random_bytes(LARGE + 7, seed=5)
    with write_set() as writes, session_scope(db.factory) as session:
        blob_id = put(session, data)
    assert writes.written("blob_data", kinds=BOUND) == len(data)
    assert writes.written("blob_data", kinds=BLOB_IO) == 0
    with session_scope(db.factory) as session:
        assert read(session, blob_id) == data


def test_reading_what_is_not_there_or_not_what_was_measured(db: Db) -> None:
    with session_scope(db.factory) as session:
        small, large = put(session, b"small"), put(session, random_bytes(LARGE, seed=6))
    with seed_connection(db.path) as raw:
        raw.execute("INSERT INTO blob (id, sha256, size) VALUES (50, zeroblob(32), 5)")  # no bytes
    with session_scope(db.factory) as session:
        for blob_id in (999, 50):
            with pytest.raises(StoredBlobError):
                read(session, blob_id)
        assert read(session, small) == b"small" and len(read(session, large)) == LARGE
    with seed_connection(db.path) as raw:
        raw.execute("DROP TRIGGER blob_data_write_once")
        raw.execute("UPDATE blob_data SET data = data || x'00' WHERE blob_id = ?", (small,))
    with session_scope(db.factory) as session, pytest.raises(StoredBlobError, match="holds 6"):
        read(session, small)


def test_pieces_are_read_one_handle_at_a_time_and_the_connection_goes_back(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = 4 * LARGE + 123
    data = random_bytes(size, seed=7)
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
    calls: list[tuple[Any, ...]] = []
    original = blobio.read_blob_piece

    def traced(*args: Any) -> bytes:
        calls.append(args[1:])
        return original(*args)

    monkeypatch.setattr(blobio, "read_blob_piece", traced)
    stream = pieces(db.engine, blob_id, size)
    first = next(stream)
    assert checked_out(db.engine) == 1
    stream.close()  # (the reader gave up: the connection is not kept)
    assert checked_out(db.engine) == 0
    assert first == data[: blobio.PIECE_BYTES] and len(calls) == 1
    calls.clear()
    assert b"".join(pieces(db.engine, blob_id, size)) == data
    assert len(calls) == 5
    assert {c[0:3] for c in calls} == {("blob_data", "data", blob_id)}
    assert {c[3] for c in calls} == {size}  # (the length it was measured as, every time)
    assert [c[4] for c in calls] == [i * blobio.PIECE_BYTES for i in range(5)]


def test_pieces_say_when_the_blob_went_or_changed(db: Db) -> None:
    size = 3 * LARGE
    with session_scope(db.factory) as session:
        blob_id = put(session, random_bytes(size, seed=8))
    with pytest.raises(StoredBlobError, match="bytes, not the"):
        list(pieces(db.engine, blob_id, size + 1))  # (not the size it was measured as)
    stream = pieces(db.engine, blob_id, size)
    next(stream)
    with seed_connection(db.path) as raw:  # (reclaimed between two pieces)
        raw.execute("DELETE FROM blob_data WHERE blob_id = ?", (blob_id,))
    with pytest.raises(StoredBlobError, match="gone"):
        next(stream)
    assert checked_out(db.engine) == 0


# --------------------------------------------------------------------------- #
# audit
# --------------------------------------------------------------------------- #

#: What a message holds that no report may show: its subject, its text, and an address.
SECRET_SUBJECT = "A SECRET SUBJECT"
SECRET_BODY = b"A SECRET BODY"
SECRET_ADDRESS = "secret.person@private.example"
SECRETS = (SECRET_SUBJECT, SECRET_BODY.decode(), SECRET_ADDRESS)


def message(session: Session, world: World, head: bytes, body: bytes) -> int:
    """An item in the new form: its head inline, its body in the store (none for an empty one),
    ``mime_len`` the length of the two."""
    return add_item(
        session,
        world,
        mime_head=head,
        mime_body_id=put(session, body) if body else None,
        mime_len=len(head) + len(body),
        subject=SECRET_SUBJECT,
    )


@pytest.fixture
def store(db: Db) -> dict[str, Any]:
    """A store in good order, every kind of row in it: messages (an empty body, a large one with a
    head over the limit), files (an empty one, a large one, one blob shared by two, none), an
    outbound row sharing a message's body, a settled one and a legacy one, and a blob nothing
    refers to. Six blobs."""
    big = random_bytes(LARGE + 3, seed=11)
    with session_scope(db.factory) as session:
        world = seed_world(session, SECRET_ADDRESS)
        head = b"Subject: " + SECRET_SUBJECT.encode() + b"\r\n\r\n"
        first = message(session, world, head, SECRET_BODY)
        header_only = message(session, world, head, b"")
        large = message(session, world, b"", big)
        shared = add_attachment(session, first, blob_id=put(session, b"one file"))
        add_attachment(session, header_only, blob_id=put(session, b"one file"))
        add_attachment(session, large, blob_id=put(session, b""))
        add_attachment(session, large, blob_id=put(session, big[:LARGE]))
        add_attachment(session, large, blob_id=None)  # (no content)
        queued = add_outbound(
            session,
            mime_head=head,
            body_id=session.scalar(select(Item.mime_body_id).where(Item.id == first)),
            mime_len=len(head) + len(SECRET_BODY),
        )
        add_outbound(session, mime_head=b"", body_id=None, mime_len=0)  # settled
        add_outbound(session)  # not converted: the legacy column only
        put(session, b"nothing refers to this")
    return {"first": first, "header_only": header_only, "shared": shared, "queued": queued}


def run_audit(db: Db, *, deep: bool = False) -> blobstore.AuditReport:
    with session_scope(db.factory) as session:
        return audit(session, deep=deep)


def corrupt(db: Db, *statements: str) -> None:
    """Statements run on a plain connection, ``foreign_keys`` off: the corruptions nothing in the
    application can write."""
    with seed_connection(db.path) as raw:
        for statement in statements:
            raw.execute(statement)


def one(report: blobstore.AuditReport, code: str) -> Finding:
    (found,) = [f for f in report.findings if f.code == code]
    return found


def blob_of(db: Db, data: bytes) -> int:
    with session_scope(db.factory) as session:
        found = session.execute(
            text("SELECT id FROM blob WHERE sha256 = :h"), {"h": hashlib.sha256(data).digest()}
        )
        return int(found.scalar_one())


def test_a_store_in_good_order_has_no_finding(db: Db, store: dict[str, Any]) -> None:
    shallow, deep = run_audit(db), run_audit(db, deep=True)
    assert shallow.ok and deep.ok and not shallow.findings and not deep.findings
    assert shallow.blobs == deep.blobs == 6
    assert shallow.blob_bytes == len(SECRET_BODY) + 8 + 22 + 2 * LARGE + 3
    assert shallow.references == {"item": 2, "attachment": 4, "outbound_message": 1}
    assert (shallow.garbage_blobs, shallow.garbage_bytes) == (1, len(b"nothing refers to this"))
    assert shallow.rehashed == 0 and deep.rehashed == 6 and deep.deep and not shallow.deep


@pytest.mark.no_blob_audit(reason="seeds a count that is too high, to see the audit find it")
def test_the_audit_finds_a_count_that_is_too_high(db: Db, store: dict[str, Any]) -> None:
    target = blob_of(db, b"one file")
    corrupt(db, f"UPDATE blob SET refs = refs + 3 WHERE id = {target}")
    report = run_audit(db)
    found = one(report, "refs_too_high")
    assert report.codes() == {"refs_too_high"} and not report.ok
    assert (found.table, found.count, found.ids) == ("blob", 1, (target,))


@pytest.mark.no_blob_audit(reason="seeds a count that is too low, to see the audit find it")
def test_the_audit_finds_a_count_that_is_too_low(db: Db, store: dict[str, Any]) -> None:
    target = blob_of(db, b"one file")
    corrupt(db, f"UPDATE blob SET refs = 1 WHERE id = {target}")
    report = run_audit(db)
    found = one(report, "refs_too_low")
    assert report.codes() == {"refs_too_low"} and (found.table, found.ids) == ("blob", (target,))


@pytest.mark.no_blob_audit(reason="seeds bytes that belong to no blob, to see the audit find them")
def test_the_audit_finds_bytes_without_a_blob(db: Db, store: dict[str, Any]) -> None:
    corrupt(db, "INSERT INTO blob_data (blob_id, data) VALUES (999, x'00')")
    report = run_audit(db)
    found = one(report, "data_without_blob")
    assert report.codes() == {"data_without_blob"}
    assert (found.table, found.ids) == ("blob_data", (999,))


def test_the_audit_finds_a_blob_without_bytes(db: Db, store: dict[str, Any]) -> None:
    corrupt(db, "INSERT INTO blob (id, sha256, size) VALUES (777, zeroblob(32), 3)")
    report = run_audit(db, deep=True)
    assert report.codes() == {"blob_without_data"} and one(report, "blob_without_data").ids == (
        777,
    )


def test_the_audit_finds_a_size_that_differs_from_the_bytes(db: Db, store: dict[str, Any]) -> None:
    corrupt(
        db,
        "INSERT INTO blob (id, sha256, size) VALUES (778, zeroblob(32), 10)",
        "INSERT INTO blob_data VALUES (778, zeroblob(11))",
    )
    report = run_audit(
        db, deep=True
    )  # (a blob whose size is wrong is not hashed: it has its own finding)
    assert report.codes() == {"size_mismatch"} and one(report, "size_mismatch").ids == (778,)


@pytest.mark.parametrize("size", [40, LARGE + 5], ids=["bound", "blob I/O"])
def test_the_audit_finds_a_bad_hash_only_when_asked_to_look(
    db: Db, store: dict[str, Any], size: int
) -> None:
    data = random_bytes(size, seed=12)
    with seed_connection(db.path) as raw:
        raw.execute(
            "INSERT INTO blob (id, sha256, size) VALUES (779, ?, ?)",
            (hashlib.sha256(data + b"!").digest(), size),  # (the hash of other bytes)
        )
        raw.execute("INSERT INTO blob_data VALUES (779, ?)", (data,))
    assert run_audit(db).ok  # (a shallow audit never reads the bytes)
    report = run_audit(db, deep=True)
    assert report.codes() == {"hash_mismatch"} and one(report, "hash_mismatch").ids == (779,)
    assert report.rehashed == report.blobs == 7


@pytest.mark.no_blob_audit(
    reason="points rows at blobs that do not exist, to see the audit find them"
)
def test_the_audit_finds_a_reference_to_a_blob_that_does_not_exist(
    db: Db, store: dict[str, Any]
) -> None:
    corrupt(
        db,
        f"UPDATE item SET mime_body_id = 12345 WHERE id = {store['first']}",
        f"UPDATE attachment SET blob_id = 12346 WHERE id = {store['shared']}",
        f"UPDATE outbound_message SET body_id = 12347 WHERE id = {store['queued']}",
    )
    report = run_audit(db)
    assert report.codes() == {"dangling_reference"}
    assert {(f.table, f.ids) for f in report.findings} == {
        ("item", (store["first"],)),
        ("attachment", (store["shared"],)),
        ("outbound_message", (store["queued"],)),
    }


def test_a_replace_over_the_bytes_is_the_one_rewrite_no_trigger_sees_and_the_deep_audit_does(
    db: Db,
) -> None:
    """``INSERT OR REPLACE`` deletes and inserts, and meets neither the write-once trigger nor a
    DELETE trigger (see ``blobtriggers.py``). Nothing in the application writes that way; if
    something did, the bytes would no longer be those of their hash, which only ``--deep`` reads."""
    data = b"the bytes the hash is of"
    with session_scope(db.factory) as session:
        blob_id = put(session, data)
    corrupt(
        db, f"INSERT OR REPLACE INTO blob_data VALUES ({blob_id}, x'{(b'X' * len(data)).hex()}')"
    )
    assert run_audit(db).ok
    report = run_audit(db, deep=True)
    assert report.codes() == {"hash_mismatch"} and one(report, "hash_mismatch").ids == (blob_id,)


@pytest.mark.no_blob_audit(
    reason="changes the length of a message and of a queued one, to see the audit find them"
)
def test_the_audit_finds_a_message_whose_length_is_not_that_of_its_parts(
    db: Db, store: dict[str, Any]
) -> None:
    corrupt(
        db,
        f"UPDATE item SET mime_len = mime_len + 1 WHERE id = {store['first']}",
        f"UPDATE outbound_message SET mime_len = NULL WHERE id = {store['queued']}",
    )
    report = run_audit(db)
    assert report.codes() == {"mime_len_mismatch"}
    assert {(f.table, f.ids) for f in report.findings} == {
        ("item", (store["first"],)),
        ("outbound_message", (store["queued"],)),
    }


@pytest.mark.no_blob_audit(
    reason="takes the head off a message and a queued one, to see the audit find them"
)
def test_the_audit_finds_a_body_or_a_length_with_no_head(db: Db, store: dict[str, Any]) -> None:
    corrupt(
        db,
        f"UPDATE item SET mime_head = NULL WHERE id = {store['first']}",
        "UPDATE outbound_message SET mime_head = NULL, body_id = NULL "
        f"WHERE id = {store['queued']}",
    )
    report = run_audit(db)
    assert report.codes() == {"body_without_head"}
    assert {(f.table, f.ids) for f in report.findings} == {
        ("item", (store["first"],)),
        ("outbound_message", (store["queued"],)),
    }


@pytest.mark.no_blob_audit(
    reason="refers a message's empty body to the zero-length blob, to see the audit find it"
)
def test_an_empty_body_is_no_blob_and_the_audit_says_so_when_it_is_one(
    db: Db, store: dict[str, Any]
) -> None:
    """The one representation: an attachment's empty content refers to the zero-length blob (the
    fixture has one, and the audit accepts it); a message's empty body does not."""
    assert run_audit(db).ok
    corrupt(
        db, f"UPDATE item SET mime_body_id = {blob_of(db, b'')} WHERE id = {store['header_only']}"
    )
    report = run_audit(db)
    found = one(report, "empty_body_blob")
    assert report.codes() == {"empty_body_blob"}
    assert (found.table, found.ids) == ("item", (store["header_only"],))


def test_the_audit_finds_the_store_missing_from_a_database_that_has_not_been_migrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    command.upgrade(cfg, "b68654b2bed6")  # the revision before M1
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    try:
        with Session(engine) as session:
            report = audit(session, deep=True)
    finally:
        engine.dispose()
    (missing,) = report.findings
    assert missing.code == "schema_missing" and not report.ok and report.blobs == 0
    assert set(missing.ids) >= {"blob", "blob_data", "item.mime_head", "attachment.blob_id"}


def test_the_audit_finds_a_trigger_that_is_missing_or_not_the_one_that_was_created(
    db: Db, store: dict[str, Any]
) -> None:
    corrupt(
        db,
        "DROP TRIGGER attachment_ref_del",
        "DROP TRIGGER blob_data_write_once",
        "DROP TRIGGER item_ref_ins",
        "CREATE TRIGGER item_ref_ins AFTER INSERT ON item BEGIN SELECT 1; END",
    )
    report = run_audit(db)
    assert report.codes() == {"trigger_missing", "trigger_changed"}
    assert one(report, "trigger_missing").ids == ("attachment_ref_del", "blob_data_write_once")
    assert one(report, "trigger_changed").ids == ("item_ref_ins",)


@pytest.mark.no_blob_audit(reason="sets thirty counts too high, to see the audit list twenty")
def test_many_violations_are_counted_whole_and_listed_in_part(db: Db) -> None:
    with session_scope(db.factory) as session:
        for n in range(1, 31):
            put(session, bytes([n]))
    corrupt(db, "UPDATE blob SET refs = 4")
    found = one(run_audit(db), "refs_too_high")
    assert found.count == 30 and len(found.ids) == blobstore.MAX_IDS == 20
    assert found.ids == tuple(range(1, 21))
    assert "and 10 more" in found.line()


@pytest.mark.no_blob_audit(
    reason="spoils a count, a hash and a length, to read what the audit says of them"
)
def test_a_report_is_counts_and_ids_and_not_a_byte_of_what_is_stored(
    db: Db, store: dict[str, Any]
) -> None:
    corrupt(
        db,
        "UPDATE blob SET refs = refs + 1 WHERE id = 1",
        "INSERT INTO blob (id, sha256, size) VALUES (780, zeroblob(32), 1)",
        "INSERT INTO blob_data VALUES (780, x'01')",
        f"UPDATE item SET mime_len = 1 WHERE id = {store['first']}",
    )
    report = run_audit(db, deep=True)
    shown = "\n".join(report.lines()) + repr(report)
    assert report.codes() == {"refs_too_high", "hash_mismatch", "mime_len_mismatch"}
    assert not [s for s in SECRETS if s in shown]
    assert hashlib.sha256(SECRET_BODY).hexdigest()[:12] not in shown
    for line in report.lines():
        assert line.startswith(("blob store:", "garbage:", "deep:", "ok:", "VIOLATION"))


def test_the_audit_works_on_the_read_only_engine_and_cannot_write(
    db: Db, store: dict[str, Any]
) -> None:
    read_only = create_read_only_engine(db.url)
    try:
        with create_read_session_factory(read_only)() as session:
            report = audit(session, deep=True)
            assert session.execute(text("PRAGMA query_only")).scalar() == 1
    finally:
        read_only.dispose()
    assert report.ok and report.rehashed == 6


# --------------------------------------------------------------------------- #
# pyexchange-admin check-blobs
# --------------------------------------------------------------------------- #


@pytest.fixture
def cli(db: Db, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", db.url)

    def run(*args: str) -> int:
        return main(["check-blobs", *args])

    return run


def test_check_blobs_says_ok_and_exits_0_on_a_store_in_good_order(
    cli: Callable[..., int], store: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli() == 0
    out = capsys.readouterr().out
    assert "blob store: 6 blobs" in out and "garbage: 1 blobs" in out
    assert "ok: every count, reference, size and length agrees" in out and "deep:" not in out
    assert cli("--deep") == 0
    assert "deep: 6 blobs hashed again" in capsys.readouterr().out


@pytest.mark.no_blob_audit(
    reason="changes the length of a message, to see check-blobs exit 1 and name it"
)
def test_check_blobs_exits_1_on_a_violation_and_prints_ids_and_counts_only(
    db: Db,
    cli: Callable[..., int],
    store: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    corrupt(db, f"UPDATE item SET mime_len = mime_len + 1 WHERE id = {store['first']}")
    capsys.readouterr()
    assert cli() == 1
    out, err = capsys.readouterr()
    assert f"VIOLATION mime_len_mismatch (item): 1 -- ids {store['first']}" in out
    assert "ok:" not in out and err == ""
    assert not [s for s in SECRETS if s in out + err]


def test_check_blobs_deep_reads_the_bytes_and_the_shallow_one_does_not(
    db: Db, cli: Callable[..., int], store: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    corrupt(
        db,
        "INSERT INTO blob (id, sha256, size) VALUES (781, zeroblob(32), 4)",
        "INSERT INTO blob_data VALUES (781, x'01020304')",
    )
    assert cli() == 0
    assert cli("--deep") == 1
    assert "VIOLATION hash_mismatch (blob): 1 -- ids 781" in capsys.readouterr().out


def test_check_blobs_never_asks_for_the_write_lock(
    db: Db, cli: Callable[..., int], store: dict[str, Any]
) -> None:
    """It uses the read-only engine (deferred ``BEGIN``, ``query_only``): a server that is mid-write
    is not waited for, and a deep audit does not hold it up. Here another connection holds the write
    lock the whole time; on the writing engine the command would wait out its 5 s timeout and
    fail."""
    holder = sqlite3.connect(db.path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO blob (sha256, size) VALUES (zeroblob(32), 0)")
        assert cli("--deep") == 0  # (what is committed: the half-made blob is not there)
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_check_blobs_makes_no_database_when_there_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing.db"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{path}")
    assert main(["check-blobs"]) == 2
    assert not path.exists() and not list(tmp_path.iterdir())
    assert f"no database at {path}" in capsys.readouterr().err


def test_check_blobs_names_a_database_without_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "old.db"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    command.upgrade(cfg, "b68654b2bed6")
    assert main(["check-blobs"]) == 1
    assert "VIOLATION schema_missing (schema)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Only this module touches the rows
# --------------------------------------------------------------------------- #


def test_no_other_module_names_the_blob_data_table() -> None:
    """``blobstore`` is the one module that writes or reads a blob's bytes: the models and the
    triggers define the table, and nothing else of the application names it. (A later item that
    needs to is changing that rule, and this list, on purpose.)"""
    package = Path(pyexchangeserver.__file__).parent
    named = sorted(
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if re.search(r"blob_data|BlobData", path.read_text(encoding="utf-8"))
    )
    assert named == ["store/blobstore.py", "store/blobtriggers.py", "store/models.py"]
