"""The rest of the storage work.

An earlier change made SQLite hold no copy of a message it STORES (a blob of 256 KiB or more
goes in as ``zeroblob(N)`` and is written in pieces with incremental blob I/O).
Four things were left, and this file pins each.

1. The blobs that are still bound to a statement. Every write that binds a large blob makes SQLite
   hold two copies of it while the statement runs (and the cached statement a third until the same
   SQL runs again), and an UPDATE of a row rebuilds its whole record, blob included:

   * ``copy_item`` (an EWS CopyItem, a ``copy`` rule, ``copy_folder``): the copy's MIME and each
     file was read through the ORM and bound to the INSERT; now SQLite copies the pieces from row
     to row, and Python holds one piece;
   * ``add_attachment`` and the writes of a draft's MIME (``touch_item`` after ``refresh_mime``:
     EWS UpdateItem, CreateAttachment and DeleteAttachment, the web's save, EAS's draft Change):
     the file and the MIME go in as ``zeroblob(N)`` and pieces. ``SET mime_blob = zeroblob(N)``
     builds no zeroes in SQLite's memory (the first test measures it), and the change number goes
     in the SAME UPDATE as the MIME, so that no UPDATE of the row reads the old or the new MIME
     back (an UPDATE of any other column of a row that holds a blob costs twice the blob: that is
     the interim settle of part 4, and the blob store's case);
   * EAS's draft replace (a Sync Change whose body is MIME) and its attachment rows, EAS's Sync Add
     of a draft with files;
   * the outbound row of inbound's SRS relay (the message as it arrived, bound whole).

   ``reparse-mail`` (an offline administrator's command, run on a stopped server) still binds the
   attachment rows it rewrites: nothing waits behind its lock, so it is left as it is.

2. A draft's snapshot, which was read whole (the MIME and every file) before the large-message slot
   was taken: about twice the draft in memory while it waited for its slot. Now the send is sized
   with SQL alone (the columns' lengths), takes its slot, and then reads the draft, and it reads
   the files only when the send will compose its MIME from them.

3. What a prepared send holds after its commit: the wire bytes and the reading (the decoded files)
   were alive until the request returned, past the slot's end. The tests read what is alive at the
   moment the slot is given back, per path, with and without a rule that forwards what the send
   delivers locally (the forward is composed in the slot, after the commit).

4. The outbound row. The tests of the list ("it keeps its copy until any bounce is built and
   is emptied after; a ClientId retry still answers 118 after that; the Sent copy of a local-only
   send is whole") are here as well; earlier changes did most of that, and the tests that
   passed before this change say so.

Names this change adds are imported where they are used, so that each test fails by itself on the
code before it.

**The blob store.** The writes this file measures are still the writes of a draft's MIME, a
file, a copy and a send, and what each may cost SQLite and Python is unchanged (the bounds are the
same). What they write is different: the bytes of a message body or a file are a ``blob_data`` row
(``blobstore.put``: ``zeroblob(N)`` and pieces from 256 KiB), the item's own row holds the header
block, a reference and a length, a copy shares the reference (``copy_item``), and nothing UPDATEs a
blob. The accessor (``store/accessor.py``) is where a test reads a message or a file from
(``Item.mime_blob.read_row``), ``held`` says whether an instance has the bytes, and ``watching``
sees a read of the bytes by the accessor and by the store.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.util
import gc
import hashlib
import importlib
import json
import logging
import random
import re
import sqlite3
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from legacy_store_support import to_legacy
from mime_fixtures import sent_now
from pyexchangeserver import pendingsend
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes, build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Folder,
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    SpecialFolder,
    add_attachment,
    blobstore,
    copy_item,
    create_db_engine,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    move_item,
    session_scope,
    touch_item,
    user_by_address,
)
from pyexchangeserver.store.models import Blob, BlobData
from pyexchangeserver.store.service import folder_by_role
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory, WebHarness
from web.mail.helpers import Mail

MiB = 1024 * 1024
KiB = 1024
LARGE = 256 * KiB
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"


def _blobio() -> Any:
    """The module the store keeps its blob I/O in, imported when a test needs it."""
    return importlib.import_module("pyexchangeserver.store.blobio")


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def _photos_message(
    size: int,
    *,
    photos: int = 8,
    to: str = BOB,
    sender: str = ALICE,
    subject: str = "Photos",
    seed: int = 1,
) -> bytes:
    """A phone-like message of about ``size`` bytes: CRLF headers (with a Date and a Message-ID),
    a note, and ``photos`` base64 parts of random bytes (they do not compress, like JPEGs), 76
    characters to a line."""
    rng = random.Random(seed)
    head = (
        f"From: Alice <{sender}>\r\nTo: {to}\r\nSubject: {subject}\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        f"Message-ID: <m{seed}@example.com>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPhotos attached.\r\n"
    ).encode()
    each = max(0, ((size - len(head)) // photos - 220) * 3 // 4)
    parts = [
        (
            "--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
            f'Content-Disposition: attachment; filename="p{n}.jpg"\r\n\r\n'
        ).encode()
        + base64.encodebytes(rng.randbytes(each)).replace(b"\n", b"\r\n")
        for n in range(photos)
    ]
    return head + b"".join(parts) + b"--B0--\r\n"


def _content_of(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


#: A draft of 8 MiB made of files of about 300 KiB each: every file is over the blob-I/O threshold,
#: and no single file read back through the ORM (the composer reads them one at a time) is a tenth
#: of the draft.
PHOTOS = 28


def _attachment_names(raw: bytes) -> list[str]:
    from pyexchangeserver.content.mime import parse_message

    return [a.name for a in parse_message(raw).attachments]


# --------------------------------------------------------------------------- #
# The database
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_factory: sessionmaker[Session]
    read_engine: Engine


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    url = f"sqlite+pysqlite:///{tmp_path / 'rest.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, BOB, "pw", display_name="Bob")
    read_engine = create_read_only_engine(url)
    try:
        yield World(engine, factory, create_read_session_factory(read_engine), read_engine)
    finally:
        read_engine.dispose()
        engine.dispose()


def _mailbox(session: Session, address: str = ALICE) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _folder(session: Session, role: SpecialFolder, address: str = ALICE) -> Folder:
    folder = folder_by_role(session, _mailbox(session, address).id, role)
    assert folder is not None
    return folder


def _store(world: World, raw: bytes, role: SpecialFolder = SpecialFolder.INBOX) -> int:
    """``raw`` delivered into Alice's ``role`` folder, in its own transaction; the item's id."""
    with session_scope(world.factory) as session:
        item = deliver(session, _mailbox(session), raw, folder_role=role, hooks=False)
        return item.id


def _big_draft(world: World, *, seed: int = 1) -> tuple[int, bytes]:
    """A draft of 8 MiB in Alice's Drafts: ``PHOTOS`` files of about 300 KiB, delivered as a draft
    is (its MIME and rows by blob I/O); its id and its MIME."""
    raw = _photos_message(8 * MiB, photos=PHOTOS, seed=seed)
    return _store(world, raw, SpecialFolder.DRAFTS), raw


def _item_ids(world: World, role: SpecialFolder) -> list[int]:
    with session_scope(world.factory) as session:
        folder = _folder(session, role)
        return list(session.scalars(select(Item.id).where(Item.folder_id == folder.id)))


# --------------------------------------------------------------------------- #
# Memory: Python's allocations and SQLite's own
# --------------------------------------------------------------------------- #


@dataclass
class Peak:
    python: int = 0
    sqlite: int = 0


def _libsqlite() -> Any:
    """SQLite's allocation counters (the ``sqlite3`` module links the same library, which
    ``tracemalloc`` cannot see into). A Python that has SQLite built in (not the system's shared
    library) has counters this cannot reach: the tests that need them are skipped there."""
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("sqlite3") or "libsqlite3.so.0")
        lib.sqlite3_libversion.restype = ctypes.c_char_p
        same = lib.sqlite3_libversion().decode() == sqlite3.sqlite_version
    except (OSError, AttributeError):
        same = False
    if not same:
        pytest.skip("the sqlite3 module is not linked to the system's libsqlite3")
    lib.sqlite3_memory_used.restype = ctypes.c_int64
    lib.sqlite3_memory_highwater.restype = ctypes.c_int64
    lib.sqlite3_memory_highwater.argtypes = [ctypes.c_int]
    return lib


@contextmanager
def measured(*, python: bool = True) -> Iterator[Peak]:
    """How far SQLite's memory (its high-water mark) and, unless ``python`` is off, Python's
    allocations (``tracemalloc``) rose above what was allocated at the start, at their peaks, while
    the block ran. SQLite's own page cache fills the first time a connection writes: the caller does
    the same work once before it measures, as the harness does with its warm-up send."""
    lib = _libsqlite()
    gc.collect()
    peak = Peak()
    base = 0
    if python:
        tracemalloc.start(1)
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
    lib.sqlite3_memory_highwater(1)
    used = lib.sqlite3_memory_used()
    try:
        yield peak
    finally:
        peak.sqlite = lib.sqlite3_memory_highwater(0) - used
        if python:
            peak.python = tracemalloc.get_traced_memory()[1] - base
            tracemalloc.stop()


def _prime_page_cache(world: World | Engine) -> None:
    """Read every file and every MIME through each connection of the write engine's pool, so that
    their page caches are full.

    A blob write cuts the cache for its length (the pages of a blob must not fill it)
    and the next reader grows it back, by up to its 2000 KiB: SQLite reads the overflow pages of a
    blob straight from the file when its transaction has no dirty page, and through the cache once
    it has one (any write before the read). A request that writes and then reads the files (the
    composer does) would show that growth as SQLite memory: a constant, whatever the message weighs,
    and no copy of it. The pool hands out its connections in turn, so every one is primed, in a
    transaction that has written, as the request's is. The tests of such a request start from full
    caches, so that what they measure is what the message costs."""
    engine = world if isinstance(world, Engine) else world.engine
    for _ in range(max(1, engine.pool.checkedin())):  # ty: ignore[unresolved-attribute]
        # (blob store: the bytes of every message body and file are the rows of ``blob_data``,
        # read as the code reads them, ``blobstore.read``, the largest first: a blob of 256 KiB or
        # more is read with the cache cut and puts it back, a smaller one runs through it, and the
        # cache is
        # to end full)
        # (the write that makes the transaction dirty must change the row: SQLite does not write a
        # row to the page it is on when it is rewritten with the very bytes it has, and a
        # transaction with no dirty page reads the overflow pages straight from the file)
        with Session(engine) as session, session.begin():
            first = "(SELECT min(id) FROM item)"
            session.execute(text(f"UPDATE item SET size = size + 1 WHERE id = {first}"))
            for blob_id in session.scalars(select(Blob.id).order_by(Blob.size.desc())).all():
                blobstore.read(session, blob_id)
            session.execute(text(f"UPDATE item SET size = size - 1 WHERE id = {first}"))


@contextmanager
def _statements(engine: Engine) -> Iterator[list[tuple[str, Any]]]:
    """Every statement the engine executes, with its parameters."""
    seen: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
        seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _bound_bytes(parameters: Any) -> int:
    """How many bytes of blob a statement binds, whatever the shape of its parameters."""
    if isinstance(parameters, bytes | bytearray | memoryview):
        return len(parameters)
    if isinstance(parameters, dict):
        return sum(_bound_bytes(v) for v in parameters.values())
    if isinstance(parameters, list | tuple):
        return sum(_bound_bytes(v) for v in parameters)
    return 0


def _bound_large(seen: list[tuple[str, Any]]) -> list[tuple[str, int]]:
    """The statements that bind a blob of the blob-I/O threshold or more: ``(head, bytes)``."""
    return [
        (" ".join(statement.split())[:60], _bound_bytes(parameters))
        for statement, parameters in seen
        if _bound_bytes(parameters) >= LARGE
    ]


def _updates_of(seen: list[tuple[str, Any]], table: str) -> list[str]:
    return [
        " ".join(statement.split())
        for statement, _ in seen
        if statement.lstrip().upper().startswith(f"UPDATE {table.upper()} ")
    ]


# --------------------------------------------------------------------------- #
# 1. What the zeroes cost: an UPDATE that sets a blob to zeroblob(N)
# --------------------------------------------------------------------------- #


def test_an_update_to_zeroblob_builds_no_zeroes_in_sqlite_memory(world: World) -> None:
    """The write of a draft's MIME is an UPDATE, and an UPDATE cannot grow a blob through
    ``blobopen``: it sets the column to ``zeroblob(N)`` and writes the pieces. SQLite does not
    build the zeroes (the record carries only the length of the run and the b-tree writes zeroed
    pages one at a time), and does not read the old value either, so the statement costs no more
    memory than a page cache; the same UPDATE with the bytes bound costs twice the blob (their
    copy, and the record built from it). This pins the fact the rest rests on; it passes before
    the item too.

    (blob store: the row is made over into the form of the previous release, its message in the old
    column, which is where this UPDATE sets it; a row in the blob store's form holds no blob to
    rebuild, which the next test pins.)"""
    raw = _photos_message(8 * MiB)
    item_id = _store(world, raw)
    to_legacy(world.factory)
    lib_blob = random.Random(2).randbytes(8 * MiB)

    def run(sql: str, parameters: tuple[Any, ...]) -> None:
        with world.engine.begin() as connection:
            connection.exec_driver_sql(sql, parameters)

    run("UPDATE item SET size = size + 1 WHERE id = ?", (item_id,))  # (warm: the page cache)
    with measured(python=False) as zeroed:
        run("UPDATE item SET mime_blob = zeroblob(?) WHERE id = ?", (len(lib_blob), item_id))
    with measured(python=False) as bound:
        run("UPDATE item SET mime_blob = ? WHERE id = ?", (lib_blob, item_id))
    with measured(python=False) as other:
        run("UPDATE item SET size = size + 1 WHERE id = ?", (item_id,))

    assert zeroed.sqlite < 0.1 * len(lib_blob), f"zeroblob: {zeroed.sqlite / len(lib_blob):.2f} x"
    assert bound.sqlite > 1.5 * len(lib_blob), "(the premise: a bound blob costs its copy)"
    assert other.sqlite > 1.5 * len(lib_blob), "(and any other UPDATE of the row rebuilds the blob)"


def test_an_update_of_another_column_of_a_row_in_the_new_form_costs_no_blob(world: World) -> None:
    """The point of the blob store: the 8 MiB of a message are a row of ``blob_data``,
    not part of the record of its ``item`` row, so the UPDATE of any other column of the row (a read
    mark, a flag, a change number, a move) rebuilds a header block and no blob: it costs SQLite no
    more than a page cache. The same UPDATE of the row in the form of the previous release costs
    twice the message (the test before)."""
    raw = _photos_message(8 * MiB)
    item_id = _store(world, raw)

    def run(sql: str, parameters: tuple[Any, ...]) -> None:
        with world.engine.begin() as connection:
            connection.exec_driver_sql(sql, parameters)

    run("UPDATE item SET size = size + 1 WHERE id = ?", (item_id,))  # (warm: the page cache)
    with measured(python=False) as other:
        run("UPDATE item SET size = size + 1 WHERE id = ?", (item_id,))

    assert other.sqlite < 0.05 * len(raw), f"an UPDATE: {other.sqlite / len(raw):.2f} x the message"
    assert _blobs_of(world, item_id)[0] == raw


# --------------------------------------------------------------------------- #
# 2. copy_item
# --------------------------------------------------------------------------- #


def _copy_of(world: World, item_id: int, role: SpecialFolder = SpecialFolder.DRAFTS) -> int:
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        return copy_item(session, item, _folder(session, role)).id


def _blobs_of(world: World, item_id: int) -> tuple[bytes | None, list[bytes | None]]:
    """The MIME of the item and the content of each of its files, as the store has them (read by
    the accessor's row reads, which put nothing on any instance)."""
    with session_scope(world.factory) as session:
        file_ids = session.scalars(
            select(Attachment.id)
            .where(Attachment.item_id == item_id)
            .order_by(Attachment.attach_number)
        ).all()
        return Item.mime_blob.read_row(session, item_id), [
            Attachment.content.read_row(session, file_id) for file_id in file_ids
        ]


def test_copying_an_8_mib_message_leaves_sqlite_and_python_holding_no_copy(world: World) -> None:
    """``copy_item`` read the source's MIME and every file through the ORM (SQLite assembled each
    blob in memory and pysqlite copied it) and bound them to the INSERTs of the copy (twice each
    in SQLite, and a third kept by the cached statement): 3 to 4 times the message in SQLite and
    1.75 in Python. The pieces now go from row to row inside SQLite."""
    raw = _photos_message(8 * MiB)
    source = _store(world, raw)
    _copy_of(world, source)  # the warm-up

    with measured() as peak:
        copy = _copy_of(world, source)

    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert peak.python < 0.1 * len(raw), f"Python grew by {peak.python / len(raw):.2f} x"
    mime, files = _blobs_of(world, copy)
    assert mime == raw
    assert files == _blobs_of(world, source)[1] and len(files) == 8


_SIZES = [0, 1, LARGE - 1, LARGE, LARGE + 1, 2 * LARGE, 3 * LARGE + 17, 1_000_003]


@pytest.mark.parametrize("size", _SIZES)
def test_a_copy_has_the_bytes_of_its_source_at_every_size(world: World, size: int) -> None:
    mime = random.Random(size).randbytes(size)
    file = random.Random(size + 1).randbytes(size)
    with session_scope(world.factory) as session:
        source = create_item(
            session,
            folder=_folder(session, SpecialFolder.INBOX),
            subject="s",
            size=size,
            mime_blob=mime,
            attachments=[
                Attachment(name="a", content=file, size=size),
                Attachment(name="b", content=None, size=0),
                Attachment(name="c", content=b"", size=0),
                Attachment(name="d", content=file[::-1], size=size),
            ],
        )
        source_id = source.id

    copy = _copy_of(world, source_id)

    assert _blobs_of(world, copy) == (mime, [file, None, b"", file[::-1]])
    with session_scope(world.factory) as session:
        stored = session.get(Item, copy)
        assert stored is not None
        assert [a.attach_number for a in stored.attachments] == [0, 1, 2, 3]
        assert [(a.name, a.size) for a in stored.attachments] == [
            ("a", size),
            ("b", 0),
            ("c", 0),
            ("d", size),
        ]


def test_a_copy_of_an_item_with_no_mime_has_none(world: World) -> None:
    with session_scope(world.factory) as session:
        source = create_item(
            session, folder=_folder(session, SpecialFolder.INBOX), subject="note", mime_blob=None
        )
        source_id = source.id
    assert _blobs_of(world, _copy_of(world, source_id)) == (None, [])


def test_a_copy_is_made_from_the_blob_as_the_session_has_it_now(world: World) -> None:
    """A MIME changed in the session and not yet flushed is what the copy gets, as the copy of the
    attribute always was."""
    old = _photos_message(1 * MiB, seed=1)
    new = _photos_message(1 * MiB, seed=2)
    source_id = _store(world, old)
    with session_scope(world.factory) as session:
        source = session.get(Item, source_id)
        assert source is not None
        source.mime_blob = new
        copy = copy_item(session, source, _folder(session, SpecialFolder.DRAFTS))
        copy_id = copy.id
    assert _blobs_of(world, copy_id)[0] == new
    assert _blobs_of(world, source_id)[0] == new


def test_the_rows_of_a_copy_are_the_rows_the_bound_inserts_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two databases, the same copies: one with the threshold out of reach (every blob read and
    bound, the code as it was) and one with blob I/O. Every column of every row is the same, ids
    and change numbers included, and a blob is compared by its length and digest."""
    blobio = _blobio()
    shots: dict[str, list[Any]] = {}
    for name, threshold in (("bound", 10**12), ("incremental", LARGE)):
        url = f"sqlite+pysqlite:///{tmp_path / (name + '.db')}"
        engine = create_db_engine(url)
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            create_user(session, ALICE, "pw", display_name="Alice")
        monkeypatch.setattr(blobio, "LARGE_BLOB_BYTES", threshold)
        world = World(engine, factory, factory, engine)
        ids = [
            _store(world, _photos_message(900_000, photos=3, seed=n), SpecialFolder.INBOX)
            for n in (1, 2)
        ]
        ids.append(_store(world, _photos_message(60_000, photos=2, seed=3)))
        for item_id in ids:
            _copy_of(world, item_id)
        with session_scope(factory) as session:
            rows: list[Any] = []
            for model in (Item, Attachment, Recipient, Blob, BlobData):
                table = model.__table__
                order = table.c.id if "id" in table.c else table.c.blob_id
                for row in session.execute(select(table).order_by(order)).mappings():
                    values = []
                    for column, value in row.items():
                        if column in (
                            "created_at",
                            "updated_at",
                            "date_received",
                            "conversation_index",
                            "garbage_since",  # (a blob's moment, which the database stamps)
                        ):
                            continue  # (the clock: a copy of a message is made at another moment)
                        if isinstance(value, bytes):
                            value = ("blob", len(value), hashlib.sha256(value).hexdigest())
                        values.append((column, value))
                    rows.append((model.__tablename__, values))
            shots[name] = rows
        engine.dispose()
    assert shots["incremental"] == shots["bound"]
    assert len([r for r in shots["bound"] if r[0] == "item"]) == 6


def test_a_move_gives_the_same_bytes(world: World) -> None:
    """A Move re-targets the row; nothing about the blobs changes. (It still costs the UPDATE of a
    row that holds a blob: part 4 of this file measures that.)"""
    raw = _photos_message(2 * MiB)
    source = _store(world, raw)
    with session_scope(world.factory) as session:
        item = session.get(Item, source)
        assert item is not None
        move_item(session, item, _folder(session, SpecialFolder.DRAFTS), assign_new_mid=True)
    mime, files = _blobs_of(world, source)
    assert mime == raw and len(files) == 8
    assert source in _item_ids(world, SpecialFolder.DRAFTS)


@pytest_asyncio.fixture
async def ews(world: World) -> AsyncIterator[EwsClient]:
    http = TestClient(TestServer(build_ews_app(world.factory, read_factory=world.read_factory)))
    await http.start_server()
    try:
        yield EwsClient(http, username=ALICE, password="pw")
    finally:
        await http.close()


def _code(message: Any) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


def _ews_id(world: World, item_id: int) -> str:
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        return encode_item_id(item.mailbox_id, item.mid)


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_copyitem_of_an_8_mib_message_leaves_sqlite_holding_no_copy(
    world: World, ews: EwsClient
) -> None:
    raw = _photos_message(8 * MiB)
    source = _store(world, raw)
    (warm,) = await ews.copy_item(_ews_id(world, source), to_folder="drafts")
    assert _code(warm) == "NoError"

    with measured(python=False) as peak:
        (copied,) = await ews.copy_item(_ews_id(world, source), to_folder="drafts")

    assert _code(copied) == "NoError"
    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    copies = _item_ids(world, SpecialFolder.DRAFTS)
    assert len(copies) == 2
    assert all(_blobs_of(world, c)[0] == raw for c in copies)


# --------------------------------------------------------------------------- #
# 3. add_attachment
# --------------------------------------------------------------------------- #


def _draft(world: World, *, size: int = 20 * KiB, subject: str = "draft") -> int:
    """A small draft in Alice's Drafts: the MIME is small, so that what an attachment costs is
    the attachment's own."""
    return _store(world, _photos_message(size, photos=1, subject=subject), SpecialFolder.DRAFTS)


def _add_file(world: World, item_id: int, name: str, content: bytes) -> int:
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        row = add_attachment(
            session,
            item,
            Attachment(name=name, content_type="image/jpeg", size=len(content), content=content),
        )
        session.flush()
        return row.id


def test_adding_an_8_mib_file_leaves_sqlite_and_python_holding_no_copy(world: World) -> None:
    """``add_attachment`` bound the file to the INSERT: twice the file in SQLite for the statement
    (and a third copy kept by the cached statement), while the caller holds the file once."""
    draft = _draft(world)
    content = _content_of("big", 8 * MiB)
    _add_file(world, draft, "warm.bin", _content_of("warm", 8 * MiB))  # the warm-up

    with measured() as peak:
        row = _add_file(world, draft, "big.bin", content)

    assert peak.sqlite < 0.1 * len(content), f"SQLite grew by {peak.sqlite / len(content):.2f} x"
    assert peak.python < 0.1 * len(content), f"Python grew by {peak.python / len(content):.2f} x"
    with session_scope(world.factory) as session:
        stored = session.get(Attachment, row)
        assert stored is not None
        assert stored.content == content and stored.size == len(content)
        assert (stored.attach_number, stored.name) == (2, "big.bin")


@pytest.mark.parametrize("size", [0, 1, LARGE - 1, LARGE, LARGE + 1, 3 * LARGE + 17])
def test_an_added_file_reads_back_at_every_size(world: World, size: int) -> None:
    draft = _draft(world)
    content = _content_of(f"f{size}", size)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft)
        assert item is not None
        before = item.change_number
    row = _add_file(world, draft, "f.bin", content)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft)
        stored = session.get(Attachment, row)
        assert item is not None and stored is not None
        assert stored.content == content
        assert [
            a.attach_number for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ] == [
            0,
            1,
        ]
        assert item.change_number > before


def test_a_small_file_is_bound_as_it_always_was(world: World) -> None:
    draft = _draft(world)
    with _statements(world.engine) as seen:
        _add_file(world, draft, "small.bin", _content_of("small", 100 * KiB))
    assert any(s.startswith("INSERT INTO attachment") for s, _ in seen)
    assert not any("zeroblob" in s for s, _ in seen)


# --------------------------------------------------------------------------- #
# 4. The UPDATE of a draft's MIME
# --------------------------------------------------------------------------- #


def test_a_changed_mime_is_written_in_one_update_with_no_copy_in_sqlite(world: World) -> None:
    """The way every writer of a draft's MIME ends: ``item.mime_blob = blob`` and ``touch_item``.
    The MIME was bound to an UPDATE (twice in SQLite), and the change number went in a second
    UPDATE after it, which read the new MIME back to rebuild the record (twice again). Now both
    are one UPDATE, ``mime_blob = zeroblob(N)``, and the pieces are written after it."""
    first = _photos_message(8 * MiB, seed=1)
    second = _photos_message(8 * MiB, seed=2)
    item_id = _store(world, first, SpecialFolder.DRAFTS)

    def rewrite(raw: bytes) -> None:
        with session_scope(world.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            item.mime_blob = raw
            item.size = len(raw)
            touch_item(session, item)

    rewrite(first)  # the warm-up
    with _statements(world.engine) as seen, measured() as peak:
        rewrite(second)

    assert peak.sqlite < 0.1 * len(second), f"SQLite grew by {peak.sqlite / len(second):.2f} x"
    assert peak.python < 0.1 * len(second), f"Python grew by {peak.python / len(second):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    assert _blobs_of(world, item_id)[0] == second
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None and item.size == len(second)


def test_a_small_mime_is_still_bound_and_kept_on_its_row(world: World) -> None:
    small = _photos_message(60 * KiB, photos=1)
    item_id = _store(world, _photos_message(40 * KiB, photos=1, seed=2), SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = small
        touch_item(session, item)
        assert Item.mime_blob.held(item) and item.mime_blob is small
    assert not any("zeroblob" in s for s, _ in seen)
    assert _blobs_of(world, item_id)[0] == small


def test_a_change_number_alone_is_one_update_as_before(world: World) -> None:
    """``touch_item`` with nothing else pending: one UPDATE, the change number, as it always was."""
    item_id = _draft(world)
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = session.get(Item, item_id)
        assert item is not None
        before = item.change_number
        touch_item(session, item)
        assert item.change_number > before
    assert len(_updates_of(seen, "item")) == 1


@pytest.mark.parametrize("touch", ["always", "if_refreshed"])
def test_attaching_to_and_detaching_from_a_draft_of_8_mib_writes_its_row_once(
    world: World, touch: Literal["always", "if_refreshed"]
) -> None:
    """``attach_to_draft`` / ``detach_from_draft`` (EWS CreateAttachment / DeleteAttachment, the
    web's upload and removal when no plan was made): the file's row, the two change numbers the two
    writes always took, and the MIME composed again from the rows. The item was UPDATEd for the
    first number (reading the old MIME back to build its record) and again for the second and the
    MIME; now it is written once, with the number it ends with."""
    from pyexchangeserver.compose import attach_to_draft, detach_from_draft

    item_id, _raw = _big_draft(world)
    # (a file of 300 KiB, like the draft's own: the composer reads the files already there through
    # the ORM, one at a time, and one of a megabyte would show as a tenth of the draft)
    content = _content_of("added", 300 * KiB)

    def attach() -> tuple[int, int, int]:
        with session_scope(world.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            before = item.change_number
            row = attach_to_draft(
                session,
                _mailbox(session),
                item,
                Attachment(
                    name="added.bin", content_type="image/jpeg", size=len(content), content=content
                ),
                touch=touch,
            )
            return row.attach_number, before, item.change_number

    def detach(number: int) -> tuple[int, int]:
        with session_scope(world.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            before = item.change_number
            target = next(a for a in item.attachments if a.attach_number == number)
            detach_from_draft(session, _mailbox(session), target, touch=touch)
            return before, item.change_number

    attach()  # the warm-up
    _prime_page_cache(world)
    with _statements(world.engine) as seen, measured(python=False) as peak:
        number, before, after = attach()
    assert peak.sqlite < 0.1 * 8 * MiB, f"attach: SQLite grew by {peak.sqlite / (8 * MiB):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    assert (number, after - before) == (PHOTOS + 1, 2), "(two numbers; the item has the second)"
    mime, files = _blobs_of(world, item_id)
    assert files[-1] == content and mime is not None and _attachment_names(mime)[-1] == "added.bin"

    names_before = _attachment_names(mime)
    _prime_page_cache(world)
    with _statements(world.engine) as seen, measured(python=False) as peak:
        before, after = detach(number)
    assert peak.sqlite < 0.1 * 8 * MiB, f"detach: SQLite grew by {peak.sqlite / (8 * MiB):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    assert after - before == 2
    mime, files = _blobs_of(world, item_id)
    assert len(files) == PHOTOS + 1 and mime is not None
    assert _attachment_names(mime) == names_before[:-1]


# --------------------------------------------------------------------------- #
# 5. The same writes, as the protocols make them
# --------------------------------------------------------------------------- #


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_updateitem_of_a_draft_rewrites_its_mime_with_no_copy_in_sqlite(
    world: World, ews: EwsClient
) -> None:
    """A subject changed on a draft of 8 MiB recomposes its MIME from the rows
    (``compose.refresh_mime``) and stores it: one UPDATE of the item, the MIME as ``zeroblob(N)``
    and pieces. The files are read one at a time by the composer (the ORM)."""
    item_id, _raw = _big_draft(world)
    ref = _ews_id(world, item_id)
    await ews.update_item(ref, {"item:Subject": "warm"})  # the warm-up
    _prime_page_cache(world)

    with _statements(world.engine) as seen, measured(python=False) as peak:
        (updated,) = await ews.update_item(ref, {"item:Subject": "Changed subject"})

    assert _code(updated) == "NoError"
    assert peak.sqlite < 0.1 * 8 * MiB, f"SQLite grew by {peak.sqlite / (8 * MiB):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    mime, files = _blobs_of(world, item_id)
    assert mime is not None and b"Subject: Changed subject" in mime
    assert len(files) == PHOTOS and _attachment_names(mime) == [f"p{n}.jpg" for n in range(PHOTOS)]


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_createattachment_on_a_draft_writes_the_file_and_the_mime_with_no_copy(
    world: World, ews: EwsClient
) -> None:
    """The Mac attaches a file to a draft that already holds 8 MiB: the file is a row, the MIME is
    recomposed from every row. The row goes in with blob I/O, and the item is UPDATEd ONCE, with
    the two change numbers the two writes always took (the item ends with the second)."""
    item_id, _raw = _big_draft(world)
    ref = _ews_id(world, item_id)
    warm = await ews.create_attachment(ref, "warm.bin", "image/jpeg", _content_of("w", 300 * KiB))
    assert _code(warm[0]) == "NoError"
    with session_scope(world.factory) as session:
        before = session.scalar(select(Item.change_number).where(Item.id == item_id))
        assert before is not None
    content = _content_of("new", MiB)
    _prime_page_cache(world)

    with _statements(world.engine) as seen, measured(python=False) as peak:
        (created,) = await ews.create_attachment(ref, "new.bin", "image/jpeg", content)

    assert _code(created) == "NoError"
    assert peak.sqlite < 0.1 * 8 * MiB, f"SQLite grew by {peak.sqlite / (8 * MiB):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    mime, files = _blobs_of(world, item_id)
    assert files[-1] == content and len(files) == PHOTOS + 2
    assert mime is not None and _attachment_names(mime)[-1] == "new.bin"
    with session_scope(world.factory) as session:
        after = session.scalar(select(Item.change_number).where(Item.id == item_id))
        assert after is not None and after == before + 2


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_deleteattachment_on_a_draft_writes_the_mime_with_no_copy(
    world: World, ews: EwsClient
) -> None:
    from pyexchangeserver.ews.attachments import encode_attachment_id

    item_id, _raw = _big_draft(world)

    def attachment_id(number: int) -> str:
        with session_scope(world.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            return encode_attachment_id(item.mailbox_id, item.mid, number)

    (warm,) = await ews.delete_attachment(attachment_id(0))
    assert _code(warm) == "NoError"
    with session_scope(world.factory) as session:
        before = session.scalar(select(Item.change_number).where(Item.id == item_id))
        assert before is not None
    _prime_page_cache(world)

    with _statements(world.engine) as seen, measured(python=False) as peak:
        (deleted,) = await ews.delete_attachment(attachment_id(1))

    assert _code(deleted) == "NoError"
    assert peak.sqlite < 0.1 * 8 * MiB, f"SQLite grew by {peak.sqlite / (8 * MiB):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    mime, files = _blobs_of(world, item_id)
    assert len(files) == PHOTOS - 2
    assert mime is not None and _attachment_names(mime) == [
        f"p{n}.jpg" for n in range(PHOTOS) if n not in (0, 1)
    ]
    with session_scope(world.factory) as session:
        after = session.scalar(select(Item.change_number).where(Item.id == item_id))
        assert after is not None and after == before + 2


@pytest_asyncio.fixture
async def eas(world: World) -> AsyncIterator[EasClient]:
    http = TestClient(TestServer(build_eas_app(world.factory, read_factory=world.read_factory)))
    await http.start_server()
    try:
        yield EasClient(http, username=ALICE, password="pw")
    finally:
        await http.close()


def _text(element: Element, tag: str) -> str:
    found = element.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _drafts_fid(world: World) -> str:
    with session_scope(world.factory) as session:
        return str(_folder(session, SpecialFolder.DRAFTS).fid)


def _mime_body_app(raw: bytes) -> Element:
    """A draft whose airsyncbase:Body is Type 4: the whole message, as a phone saves it."""
    app = Element("AirSync", "ApplicationData")
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="4"))
    body.add(Element("AirSyncBase", "Data", data=raw))
    return app


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_eas_draft_change_with_a_mime_body_replaces_the_draft_with_no_copy_in_sqlite(
    world: World, eas: EasClient
) -> None:
    """A Sync Change whose body is MIME REPLACES the draft's content: its MIME and its attachment
    rows (``EmailClass._apply_draft_mime``). The MIME and every file were bound to UPDATEs and
    INSERTs, and the item was UPDATEd a second time for its change number, which read the new
    MIME back."""
    fid = _drafts_fid(world)
    key = _text(await eas.sync(fid, "0"), "SyncKey")
    collection = await eas.sync_add(fid, key, "cli-1", _mime_body_app(_photos_message(20 * KiB)))
    add = collection.find("Responses")
    assert add is not None
    server_id = _text(add.find("Add") or add, "ServerId")
    key = _text(collection, "SyncKey")

    async def change(raw: bytes, key: str) -> str:
        commands = Element("AirSync", "Commands")
        edit = commands.add(Element("AirSync", "Change"))
        edit.add(Element("AirSync", "ServerId", text=server_id))
        edit.add(_mime_body_app(raw))
        result = await eas.sync(fid, key, commands=commands, body_type=1)
        assert _text(result, "Status") == "1"
        return _text(result, "SyncKey")

    key = await change(_photos_message(8 * MiB, photos=PHOTOS, seed=3), key)  # the warm-up
    raw = _photos_message(8 * MiB, photos=PHOTOS, seed=4)
    _prime_page_cache(world)
    with _statements(world.engine) as seen, measured(python=False) as peak:
        await change(raw, key)

    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert _bound_large(seen) == []
    with session_scope(world.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        item_id = item.id
        assert [a.name for a in sorted(item.attachments, key=lambda a: a.attach_number)] == [
            f"p{n}.jpg" for n in range(PHOTOS)
        ]
    mime, files = _blobs_of(world, item_id)
    assert mime == raw and len(files) == PHOTOS
    from pyexchangeserver.content.mime import parse_message

    assert files == [a.content for a in parse_message(raw).attachments]


def _attachment_add(client_id: str, name: str, data: bytes) -> Element:
    add = Element("AirSyncBase", "Add")
    add.add(Element("AirSyncBase", "ClientId", text=client_id))
    add.add(Element("AirSyncBase", "Method", text="1"))
    add.add(Element("AirSyncBase", "ContentType", text="application/octet-stream"))
    add.add(Element("AirSyncBase", "Content", data=data))
    add.add(Element("AirSyncBase", "DisplayName", text=name))
    return add


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_eas_draft_add_with_an_8_mib_file_binds_no_file_to_a_statement(
    world: World, eas: EasClient
) -> None:
    """A Sync Add of a draft with ``Attachments > Add``: the file is a row of the draft, bound to
    its INSERT (twice in SQLite) when the session flushed it. Now the rows go in with blob I/O.

    The Add still UPDATEs the item once after ``deliver`` made it (``is_read``, the draft is the
    owner's own), which rebuilds the record from the MIME: twice the MIME, and more than the INSERT
    of the file ever cost, so SQLite's high-water of the request cannot show the file; the
    statements do."""
    fid = _drafts_fid(world)

    def app(data: bytes) -> Element:
        draft = Element("AirSync", "ApplicationData")
        draft.add(Element("Email", "To", text="Bob <bob@corp.example>"))
        draft.add(Element("Email", "Subject", text="With a file"))
        body = draft.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="1"))
        body.add(Element("AirSyncBase", "Data", text="See the file."))
        container = draft.add(Element("AirSyncBase", "Attachments"))
        container.add(_attachment_add("att-1", "big.bin", data))
        return draft

    async def add(data: bytes, client_id: str) -> Element:
        key = _text(await eas.sync(fid, "0"), "SyncKey")
        return await eas.sync_add(fid, key, client_id, app(data))

    await add(_content_of("warm", 8 * MiB), "cli-0")  # the warm-up
    content = _content_of("big", 8 * MiB)
    with _statements(world.engine) as seen:
        collection = await add(content, "cli-1")

    responses = collection.find("Responses")
    assert responses is not None
    added = responses.find("Add")
    assert added is not None and _text(added, "Status") == "1"
    assert _bound_large(seen) == []
    with session_scope(world.factory) as session:
        stored = session.scalars(
            select(Attachment).where(Attachment.name == "big.bin").order_by(Attachment.id)
        ).all()
        assert len(stored) == 2
        assert stored[-1].content == content and stored[-1].size == len(content)


# --------------------------------------------------------------------------- #
# 6. The web's draft writes
# --------------------------------------------------------------------------- #

FAR = "far@example.invalid"
CID = "0123456789abcdef0123456789abcdef"


@pytest_asyncio.fixture
async def mail_web(make_web: WebFactory):  # noqa: ANN201, F811
    """``(harness, mail)``: a signed-in user (alice@example.invalid) with a mailbox to fill."""
    harness = await make_web()
    return harness, Mail(harness)


async def _post(harness: WebHarness, path: str, data: Any) -> Any:
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=data,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )


def _form(**fields: Any) -> list[tuple[str, str]]:
    """What compose.js posts to save: lists become repeated fields."""
    pairs: list[tuple[str, str]] = []
    base = {"compose_id": CID, "from": "", "subject": "", "body": "<div>hi</div>"}
    base.update(fields)
    for key, value in base.items():
        if isinstance(value, list | tuple):
            pairs += [(key, v) for v in value]
        elif value is not None:
            pairs.append((key, str(value)))
    return pairs


def _change_number(mail: Mail, mid: int) -> int:
    with session_scope(mail.harness.factory) as session:
        return mail.item(session, mid).change_number


def _draft_of(mail: Mail, mid: int) -> tuple[int, bytes, list[tuple[int, str]]]:
    """``(change number, MIME, [(ordinal, name)])`` of a draft of the web user."""
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        files = sorted((a.attach_number, a.name) for a in item.attachments)
        return item.change_number, bytes(item.mime_blob or b""), files


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_save_of_a_draft_of_8_mib_writes_its_mime_with_no_copy_in_sqlite(
    mail_web,  # noqa: ANN001
) -> None:
    """The page saves a draft that holds 8 MiB of files with another subject: the MIME is composed
    before the lock and the write stores it, in ONE UPDATE of the item with the MIME as
    ``zeroblob(N)`` and pieces (it was bound to an UPDATE, and the change number went in a second
    one that read it back)."""
    harness, mail = mail_web
    raw = _photos_message(8 * MiB, photos=PHOTOS, sender=mail.address, to=FAR)
    mid = mail.deliver(raw, role=SpecialFolder.DRAFTS)

    async def save(subject: str) -> dict[str, Any]:
        cn = _change_number(mail, mid)
        response = await _post(
            harness,
            "/mail/compose/save",
            _form(mid=mid, cn=cn, to=[FAR], subject=subject),
        )
        assert response.status == 200, await response.text()
        return await response.json()

    await save("warm")
    _prime_page_cache(harness.write_engine)
    with _statements(harness.write_engine) as seen, measured(python=False) as peak:
        answer = await save("Edited subject")

    assert answer["ok"] is True
    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert _bound_large(seen) == []
    assert len(_updates_of(seen, "item")) == 1, _updates_of(seen, "item")
    cn, mime, files = _draft_of(mail, mid)
    assert b"Subject: Edited subject" in mime and len(files) == PHOTOS
    assert cn == answer["cn"]


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_forward_of_8_mib_of_files_stores_them_with_no_copy_in_sqlite(
    mail_web,  # noqa: ANN001
) -> None:
    """A forward's first save copies the original's files into the new draft (``add_attachment``,
    one by one) and stores the MIME composed with them: every file and the MIME by blob I/O."""
    harness, mail = mail_web
    raw = _photos_message(8 * MiB, photos=PHOTOS, sender="bob@example.net", to=mail.address)
    original = mail.deliver(raw, role=SpecialFolder.INBOX)
    keep = ",".join(str(n) for n in range(PHOTOS))

    async def forward(compose_id: str) -> dict[str, Any]:
        fields = _form(
            to=[FAR],
            subject="Fwd: Photos",
            forward=original,
            forward_keep=keep,
            source=f"104:{original}",
        )
        fields = [(k, compose_id if k == "compose_id" else v) for k, v in fields]
        response = await _post(harness, "/mail/compose/save", fields)
        assert response.status == 200, await response.text()
        return await response.json()

    await forward("a" * 32)  # the warm-up
    _prime_page_cache(harness.write_engine)
    with _statements(harness.write_engine) as seen, measured(python=False) as peak:
        answer = await forward("b" * 32)

    assert len(answer["attachments"]) == PHOTOS
    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert _bound_large(seen) == []
    _cn, mime, files = _draft_of(mail, answer["mid"])
    assert len(files) == PHOTOS and _attachment_names(mime) == [f"p{n}.jpg" for n in range(PHOTOS)]


# --------------------------------------------------------------------------- #
# 7. The outbound row of inbound's SRS relay
# --------------------------------------------------------------------------- #


async def test_the_srs_relays_outbound_row_holds_no_copy_in_sqlite(world: World) -> None:
    """A bounce for an address this server forwarded is relayed whole: the row is the message as
    it arrived, 8 MiB here, bound to the INSERT (twice in SQLite) while the delivery's transaction
    held the write lock."""
    import asyncio

    from aiosmtpd.smtp import Envelope
    from aiosmtpd.smtp import Session as SmtpSession

    from pyexchangeserver.config import Config
    from pyexchangeserver.smtp.inbound import InboundHandler
    from pyexchangeserver.smtp.srs import srs_forward

    secret, domain = "srs-13-test-secret", "example.org"
    handler = InboundHandler(
        world.factory, bus=None, config=Config(srs_secret=secret, srs_domain=domain)
    )
    wrapped = srs_forward("orig@ext.example", domain, secret)
    recipient = f"{wrapped.split('@', 1)[0]}@{domain}"

    def smtp_session() -> SmtpSession:
        session = SmtpSession(asyncio.get_running_loop())
        session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
        session.host_name = "relaying-mta.example"
        return session

    async def bounce(raw: bytes) -> str:
        envelope = Envelope()
        envelope.mail_from = ""
        envelope.content = raw
        assert await handler.handle_RCPT(None, smtp_session(), envelope, recipient, []) == "250 OK"
        return await handler.handle_DATA(None, smtp_session(), envelope)

    def head(raw: bytes) -> bytes:
        return raw.replace(b"From: Alice <alice@example.com>", b"From: MAILER-DAEMON@mta.example")

    assert (
        await bounce(head(_photos_message(8 * MiB, seed=5))) == "250 Message accepted for delivery"
    )
    raw = head(_photos_message(8 * MiB, seed=6))
    with _statements(world.engine) as seen, measured(python=False) as peak:
        assert await bounce(raw) == "250 Message accepted for delivery"

    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert _bound_large(seen) == []
    with session_scope(world.factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        assert len(rows) == 2
        last = rows[-1]
        assert last.mailbox_id is None and last.state == OutboundState.QUEUED
        assert json.loads(last.envelope_to) == ["orig@ext.example"]
        assert last.mime_blob == raw


# --------------------------------------------------------------------------- #
# 8. A draft's snapshot: the slot first, and the files only when the MIME is composed from them
# --------------------------------------------------------------------------- #

_LENGTH = re.compile(r"length\([^()]*\)")
_MIME = re.compile(r"\bitem\.mime_blob\b")  # (the old column of the previous release's form)
_CONTENT = re.compile(r"\battachment\.content\b")  # (not attachment.content_type)
_STORE = re.compile(r"\bblob_data\.data\b")  # (a body or a file in the blob store)

#: What a read of a large message or file is called in ``watching``'s events.
READS = ("mime", "content", "store")


def _reads_of(statement: str) -> set[str]:
    """Which large columns a statement READS: those it names other than inside ``length()``: the old
    columns of a row in the previous release's form (``mime``, ``content``) and the bytes of the
    blob store (``store``: a body, or a file)."""
    bare = _LENGTH.sub("", statement)
    return {
        n
        for n, pattern in (("mime", _MIME), ("content", _CONTENT), ("store", _STORE))
        if pattern.search(bare)
    }


@contextmanager
def accessor_reads(monkeypatch: pytest.MonkeyPatch, note: Any) -> Iterator[None]:
    """``note("mime")`` or ``note("content")`` whenever the accessor reads the bytes of a message
    (``Item.mime_blob``, ``OutboundMessage.mime_blob``) or of a file (``Attachment.content``) from
    the database: its loads and its row reads. The statements cannot say which a read of the blob
    store is (a body and a file are rows of one table); the accessor knows."""
    from pyexchangeserver.store.accessor import MessageBytes

    def watched(real: Any) -> Any:
        def read(self: MessageBytes, *args: Any, **kwargs: Any) -> Any:
            note("content" if self.owner is Attachment else "mime")
            return real(self, *args, **kwargs)

        return read

    with monkeypatch.context() as patched:
        for name in ("_load", "read_row", "read_parts", "read_head_row", "prefix_row"):
            patched.setattr(MessageBytes, name, watched(getattr(MessageBytes, name)))
        yield


@contextmanager
def watching(monkeypatch: pytest.MonkeyPatch, *engines: Engine) -> Iterator[list[str]]:
    """The order in which a send takes its large-message slot (``slot``) and READS the large bytes
    of a draft: ``mime`` for the MIME, ``content`` for a file (as the accessor reads them: see
    :func:`accessor_reads`), and ``store`` for any read of the blob store's bytes, however it is
    made. A column is read by a SELECT that names it other than inside ``length()`` (SQLite answers
    the length of a blob from the record's header, and a send is sized so), or by a piece of it
    read with blob I/O. Statements of every engine given and every thread, in the order they
    began."""
    from pyexchangeserver.smtp import submission

    events: list[str] = []
    lock = threading.Lock()

    def note(name: str) -> None:
        with lock:
            events.append(name)

    def record(_conn: Any, _cursor: Any, statement: str, _parameters: Any, *_rest: Any) -> None:
        for name in sorted(_reads_of(statement)):
            note(name)

    for engine in engines:
        event.listen(engine, "before_cursor_execute", record)
    real_take = submission._keeper.take
    real_loop_take = submission._keeper.take_on_the_loop

    def take(size: int, *, wait: bool) -> bool:
        note("slot")
        return real_take(size, wait=wait)

    async def take_on_the_loop(size: int) -> bool:
        # (a send waits for its slot on the event loop; a caller
        # with no loop still waits in its own thread: ``take``)
        note("slot")
        return await real_loop_take(size)

    monkeypatch.setattr(submission._keeper, "take", take)
    monkeypatch.setattr(submission._keeper, "take_on_the_loop", take_on_the_loop)
    blobio = _blobio()
    real_piece = blobio.read_blob_piece

    def piece(connection: Any, table: str, column: str, *args: Any) -> bytes:
        note("store" if column == "data" else ("mime" if column == "mime_blob" else "content"))
        return real_piece(connection, table, column, *args)

    monkeypatch.setattr(blobio, "read_blob_piece", piece)
    try:
        with accessor_reads(monkeypatch, note):
            yield events
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", record)


def _slot_came_before_every_read(events: list[str]) -> bool:
    reads = [n for n, e in enumerate(events) if e in READS]
    return "slot" in events and bool(reads) and events.index("slot") < reads[0]


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_senditem_takes_its_slot_before_it_reads_the_draft_and_no_file_when_relaying(
    world: World, ews: EwsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft of 1.3 MiB whose stored MIME says what its rows say is relayed as it is: the request
    is sized from the columns' lengths, takes its slot, and reads the MIME, and not one file. It
    read the MIME and every file (about twice the draft in memory) before it had its slot, and held
    them while it waited for one."""
    raw = _photos_message(1_300_000, photos=4, to=f"{BOB}, {CAROL}", seed=7)
    draft = _store(world, raw, SpecialFolder.DRAFTS)

    with watching(monkeypatch, world.engine, world.read_engine) as events:
        (sent,) = await ews.send_item(_ews_id(world, draft))

    assert _code(sent) == "NoError"
    assert _slot_came_before_every_read(events), events
    assert "content" not in events, "a draft relayed as it is reads no file"
    assert "mime" in events
    with session_scope(world.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert queued.mime_blob == raw or _attachment_names(queued.mime_blob) == [
            f"p{n}.jpg" for n in range(4)
        ]


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_senditem_of_a_draft_edited_since_reads_its_files_after_the_slot(
    world: World, ews: EwsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subject was changed after the MIME was stored: the send composes the MIME from the rows,
    so it needs the files. They are read after the slot."""
    draft = _store(
        world,
        _photos_message(1_300_000, photos=4, to=f"{BOB}, {CAROL}", seed=8),
        SpecialFolder.DRAFTS,
    )
    with session_scope(world.factory) as session:
        item = session.get(Item, draft)
        assert item is not None
        item.subject = "Edited since"
        touch_item(session, item)

    with watching(monkeypatch, world.engine, world.read_engine) as events:
        (sent,) = await ews.send_item(_ews_id(world, draft))

    assert _code(sent) == "NoError"
    assert _slot_came_before_every_read(events), events
    assert "content" in events
    with session_scope(world.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert b"Subject: Edited since" in queued.mime_blob
        assert len(_attachment_names(queued.mime_blob)) == 4


# -- the readers on their own ------------------------------------------------------------------


def test_the_sizes_of_a_draft_come_from_its_columns_lengths_and_read_no_blob(world: World) -> None:
    from pyexchangeserver import outgoing

    draft = _store(world, _photos_message(2 * MiB, photos=4, seed=3), SpecialFolder.DRAFTS)
    with world.read_factory() as session, _statements(world.read_engine) as seen:
        sizes = outgoing.draft_sizes(session, draft)
        without_one = outgoing.draft_sizes(session, draft, without=0)
    _mime, files = _blobs_of(world, draft)
    assert sizes.mime == len(_blobs_of(world, draft)[0] or b"")
    assert sizes.files == sum(len(f or b"") for f in files) and sizes.body >= 0
    assert without_one.files == sizes.files - len(files[0] or b"")
    assert sizes.wire() == max(sizes.mime, sizes.body + sizes.files * 4 // 3)
    assert (
        sizes.wire(body=1_000_000) >= 1_000_000 and sizes.wire(extra_files=30_000) >= sizes.wire()
    )
    for statement, _parameters in seen:
        assert _reads_of(statement) == set(), statement


def test_a_draft_read_without_its_files_is_the_snapshot_without_their_bytes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver import outgoing

    draft = _store(world, _photos_message(1_300_000, photos=3, seed=4), SpecialFolder.DRAFTS)
    reads: list[str] = []
    with world.read_factory() as session:
        item = session.get(Item, draft)
        assert item is not None
        whole = outgoing.read_draft_snapshot(session, item)
        with _statements(world.read_engine) as seen, accessor_reads(monkeypatch, reads.append):
            lean = outgoing.read_draft_snapshot(session, item, files=False)
        completed = outgoing.read_draft_files(session, lean)

    assert whole.files_read and not lean.files_read
    assert all(a.content is None for a in lean.attachments)
    assert lean.mime_blob == whole.mime_blob and lean.recipients == whole.recipients
    assert [(a.attach_number, a.name, a.size) for a in lean.attachments] == [
        (a.attach_number, a.name, a.size) for a in whole.attachments
    ]
    assert completed == whole
    assert not any("content" in _reads_of(st) for st, _ in seen)
    assert "mime" in reads and "content" not in reads, "(the MIME was read, and no file)"
    assert lean.wire_size == len(lean.mime_blob or b"")


def test_a_draft_is_read_for_a_send_as_the_orm_reads_it_when_the_mime_is_composed(
    world: World,
) -> None:
    """``relays_stored_mime`` is ``outgoing_mime``'s own rule: a draft whose MIME is current,
    signed, a meeting message (for a front-end that relays them) or no mail note at all is read
    without its files; one edited since, or with no MIME, is read whole."""
    from pyexchangeserver import compose, outgoing

    current = _store(world, _photos_message(300_000, photos=2, seed=5), SpecialFolder.DRAFTS)
    edited = _store(world, _photos_message(300_000, photos=2, seed=6), SpecialFolder.DRAFTS)
    signed_mime = _photos_message(300_000, photos=2, seed=9).replace(
        b'Content-Type: multipart/mixed; boundary="B0"',
        b'Content-Type: multipart/signed; protocol="application/pgp-signature"; boundary="B0"',
    )
    signed = _store(world, signed_mime, SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session:
        row = session.get(Item, edited)
        assert row is not None
        row.subject = "Edited since"
        meeting = create_item(
            session,
            folder=_folder(session, SpecialFolder.DRAFTS),
            message_class="IPM.Schedule.Meeting.Request",
            subject="m",
            mime_blob=b"Subject: m\r\n\r\nbody\r\n",
        )
        contact = create_item(
            session,
            folder=_folder(session, SpecialFolder.DRAFTS),
            message_class="IPM.Contact",
            subject="c",
        )
        no_mime = create_item(
            session,
            folder=_folder(session, SpecialFolder.DRAFTS),
            subject="no mime",
            body="text",
            native_body_type=1,
        )
        ids = {"meeting": meeting.id, "contact": contact.id, "no_mime": no_mime.id}
    ids |= {"current": current, "edited": edited, "signed": signed}

    with world.factory() as session:
        for name, expected, relay_meetings in (
            ("current", True, False),
            ("current", True, True),
            ("edited", False, False),
            ("edited", False, True),
            ("signed", True, False),
            ("meeting", True, True),
            ("meeting", True, False),  # (no mail note: refused, and a refusal needs no file)
            ("contact", True, False),
            ("no_mime", False, False),  # (composed from its rows, which are all it has)
        ):
            item = session.get(Item, ids[name])
            assert item is not None
            lean = outgoing.read_draft_snapshot(session, item, files=False)
            decided = outgoing.relays_stored_mime(lean, relay_meetings=relay_meetings)
            assert decided is expected, (name, relay_meetings)
            read = outgoing.read_draft_for_send(session, item, relay_meetings=relay_meetings)
            assert read.files_read is (not expected), (name, relay_meetings)
            # (and it is outgoing_mime's own answer: the item made of the whole snapshot)
            whole = outgoing.draft_from_snapshot(outgoing.read_draft_snapshot(session, item))
            composes = (
                compose.is_mail_note(whole)
                and not (relay_meetings and whole.message_class.startswith("IPM.Schedule"))
                and (
                    whole.mime_blob is None
                    or (compose.can_recompose(whole) and not compose.blob_is_current(whole))
                )
            )
            assert composes is (not expected), (name, relay_meetings)


def _plain(body: bytes, *, kind: str = "text/plain; charset=utf-8", more: str = "") -> bytes:
    head = (
        f"{more}From: Alice <{ALICE}>\r\nTo: Carol <{CAROL}>\r\nSubject: Offer\r\n"
        "Date: Mon, 06 Jul 2026 10:00:00 +0000\r\nMessage-ID: <offer@program.example>\r\n"
        f"X-Mailer: A program\r\nMIME-Version: 1.0\r\nContent-Type: {kind}\r\n\r\n"
    )
    return head.encode() + body


def _with_a_mail(kind: str, inner: bytes) -> bytes:
    parts = b"--B\r\nContent-Type: text/plain\r\n\r\nSee below.\r\n--B\r\n"
    body = parts + f"Content-Type: {kind}\r\n\r\n".encode() + inner + b"\r\n--B--\r\n"
    return _plain(body, kind='multipart/mixed; boundary="B"')


#: The message that a program stored, and whether it can go out to the byte.
STORED = {
    "a line of 998 characters": (_plain(b"x" * 998 + b"\r\n"), True),
    "a line of 999": (_plain(b"x" * 999 + b"\r\n"), False),
    "a last line of 998 without its end": (_plain(b"Hello\r\n" + b"x" * 998), True),
    "a last line of 999": (_plain(b"Hello\r\n" + b"x" * 999), False),
    "a long line between others": (_plain(b"y\r\n" * 700 + b"x" * 5000 + b"\r\ny\r\n"), False),
    "letters with their charset": (_plain("Sch\u00f6n\r\n".encode()), True),
    "letters without a charset": (_plain("Sch\u00f6n\r\n".encode(), kind="text/plain"), False),
    "no letters and no charset": (_plain(b"Fine\r\n", kind="text/plain"), True),
    "a mail that was delivered": (_plain(b"Fine\r\n", more="Received: by mx; today\r\n"), True),
    # (the composer cannot write these as they were)
    "a long line in an attached mail": (
        _with_a_mail("message/rfc822", b"Subject: Inner\r\n\r\n" + b"x" * 5000),
        True,
    ),
    "a long line in the report of a bounce": (
        _with_a_mail("message/delivery-status", b"Reporting-MTA: dns; mx\r\n\r\nX: " + b"x" * 5000),
        True,
    ),
}


@pytest.mark.parametrize("which", STORED)
async def test_what_a_program_stored_goes_as_it_is_or_is_composed_from_its_rows(
    world: World, ews: EwsClient, which: str
) -> None:
    """No mail server has to take a line of more than 998 characters, and some refuse the mail for
    it: what is sent from webmail is composed ``anew`` then. A program gets what it wrote."""
    from pyexchangeserver import outgoing
    from pyexchangeserver.content.mime import parse_message

    raw, as_it_is = STORED[which]
    draft = _store(world, raw, SpecialFolder.DRAFTS)
    with world.factory() as session:
        item = session.get(Item, draft)
        assert item is not None
        lean = outgoing.read_draft_snapshot(session, item, files=False)
        mailbox = item.folder.mailbox
        for relay_meetings, anew in ((True, False), (False, False), (False, True)):
            goes = as_it_is or not anew
            relays = outgoing.relays_stored_mime(lean, relay_meetings=relay_meetings, anew=anew)
            assert relays is goes
            wire = outgoing.outgoing_mime(mailbox, item, relay_meetings=relay_meetings, anew=anew)
            assert wire is not None and (wire == raw) is goes
        if not as_it_is:
            head, _, body = wire.partition(b"\n\n")
            assert b"X-Mailer: A program" in head and max(map(len, wire.split(b"\n"))) <= 998
            assert body.isascii() or b"charset" in head
            said, meant = parse_message(wire), parse_message(raw)
            assert said.subject == meant.subject
            assert (said.native_body or "").split() == (meant.native_body or "").split() != []

    (sent,) = await ews.send_item(_ews_id(world, draft))
    assert _code(sent) == "NoError"
    with session_scope(world.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert bytes(queued.mime_blob).partition(b"\r\n\r\n")[2] == raw.partition(b"\r\n\r\n")[2]


def test_a_long_line_is_found_wherever_it_is() -> None:
    """The search does not look at every line."""
    from pyexchangeserver import outgoing

    chance = random.Random(998)
    seen = set()
    for _ in range(3000):
        lines = [
            b"x" * chance.choice((0, 1, 60, 76, 498, 499, 996, 997, 998, 998, 999, 1000, 1997))
            + chance.choice((b"\r\n", b"\r\n", b"\n"))
            for _ in range(chance.randrange(6))
        ]
        raw = b"".join(lines) + b"x" * chance.choice((0, 5, 998, 999))
        *ended, last = raw.split(b"\n")
        longest = max(len(line) for line in [*(e.removesuffix(b"\r") for e in ended), last])
        assert outgoing._has_long_line(raw) is (longest > 998), [len(line) for line in lines]
        seen.add(longest > 998)
    assert seen == {True, False}


def test_a_draft_needing_its_files_to_compose_is_an_error_not_a_message_without_them() -> None:
    from pyexchangeserver import outgoing

    snapshot = outgoing.DraftSnapshot(
        item_id=1,
        mid=1,
        change_number=1,
        message_class="IPM.Note",
        subject="s",
        body="b",
        native_body_type=1,
        mime_blob=None,
        folder_role="drafts",
        owner_address=ALICE,
        recipients=(),
        attachments=(outgoing.DraftAttachment(0, "a", "text/plain", None, None, False, 3, None),),
        properties=(),
        files_read=False,
    )
    item = outgoing.draft_from_snapshot(snapshot)
    with pytest.raises(RuntimeError, match="without its files"):
        outgoing.outgoing_mime(item.folder.mailbox, item, relay_meetings=False, files_read=False)


# -- the web's steps ------------------------------------------------------------------------


async def _save(harness: WebHarness, **fields: Any) -> dict[str, Any]:
    response = await _post(harness, "/mail/compose/save", _form(**fields))
    assert response.status == 200, await response.text()
    return await response.json()


async def _upload(
    harness: WebHarness, mid: int, cn: int | None, name: str, content: bytes
) -> tuple[int, dict[str, Any]]:
    body = FormData(quote_fields=False)
    body.add_field("compose_id", CID)
    body.add_field("mid", str(mid))
    if cn is not None:
        body.add_field("cn", str(cn))
    body.add_field("file", content, filename=name, content_type="image/jpeg")
    response = await _post(harness, "/mail/compose/attach", body)
    return response.status, await response.json()


async def _draft_with_photos(
    harness: WebHarness, count: int, *, size: int = 300_000, **fields: Any
) -> tuple[int, int]:
    """A saved draft that holds ``count`` photos, made through the routes: ``(mid, cn)``."""
    saved = await _save(harness, to=[FAR], subject="Photos", **fields)
    mid, cn = saved["mid"], saved["cn"]
    for n in range(count):
        status, answer = await _upload(
            harness, mid, cn, f"photo{n}.jpg", _content_of(f"p{n}", size)
        )
        assert status == 200, answer
        cn = answer["cn"]
    return mid, cn


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_send_takes_its_slot_before_it_reads_the_draft_and_no_file_when_relaying(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page sends a draft it saved a moment ago, unchanged: the draft's MIME is what its rows
    say, so the Send relays it as it is. Sized from the columns, the Send takes its slot, then reads
    the MIME and no file."""
    harness, mail = mail_web
    mid, cn = await _draft_with_photos(harness, 4)

    with watching(monkeypatch, harness.write_engine, harness.read_engine) as events:
        response = await _post(
            harness, "/mail/compose/send", _form(mid=mid, cn=cn, to=[FAR], subject="Photos")
        )

    assert response.status == 200 and (await response.json()) == {"ok": True, "sent": True}
    assert _slot_came_before_every_read(events), events
    assert "content" not in events, "a draft relayed as it is reads no file"


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_save_takes_its_slot_before_it_reads_the_draft_it_composes(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, mail = mail_web
    mid, cn = await _draft_with_photos(harness, 4)

    with watching(monkeypatch, harness.write_engine, harness.read_engine) as events:
        saved = await _save(harness, mid=mid, cn=cn, to=[FAR], subject="Photos (edited)")

    assert saved["ok"] is True
    assert _slot_came_before_every_read(events), events
    assert "content" in events, "the save composes the MIME from the files"


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_upload_and_a_removal_take_their_slot_before_they_read_the_draft(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, mail = mail_web
    mid, cn = await _draft_with_photos(harness, 4)

    with watching(monkeypatch, harness.write_engine, harness.read_engine) as events:
        status, answer = await _upload(harness, mid, cn, "fifth.jpg", _content_of("fifth", 300_000))
    assert status == 200, answer
    assert _slot_came_before_every_read(events), events

    with watching(monkeypatch, harness.write_engine, harness.read_engine) as events:
        response = await _post(
            harness,
            "/mail/compose/attach/remove",
            {"mid": str(mid), "number": "0", "cn": str(answer["cn"])},
        )
    assert response.status == 200, await response.text()
    assert _slot_came_before_every_read(events), events


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_forward_takes_its_slot_before_it_reads_the_files_of_the_original(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward's first save copies the original's files into the new draft: they were read, whole,
    in the save's read step (through the ORM: SQLite's copy beside Python's) before the save had its
    slot. They are weighed there (their ``size`` columns) and read after the slot."""
    harness, mail = mail_web
    raw = _photos_message(1_300_000, photos=4, sender="bob@example.net", to=mail.address, seed=12)
    original = mail.deliver(raw, role=SpecialFolder.INBOX)

    with watching(monkeypatch, harness.write_engine, harness.read_engine) as events:
        answer = await _save(
            harness,
            to=[FAR],
            subject="Fwd: Photos",
            forward=original,
            forward_keep="0,1,2,3",
            source=f"104:{original}",
        )

    assert [a["name"] for a in answer["attachments"]] == [f"p{n}.jpg" for n in range(4)]
    assert _slot_came_before_every_read(events), events


# -- a draft that changes between the sizing and the snapshot -----------------------------------


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_draft_that_grows_between_the_sizing_and_the_snapshot_is_sent_as_it_then_is(
    world: World, ews: EwsClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The request is sized, and before it reads the draft another request adds a file to it (which
    rewrites its MIME). The snapshot is the draft as it is then, change number included, so the
    commit finds nothing moved: the message sent is the grown draft, whatever its slot was sized
    for."""
    from pyexchangeserver.compose import attach_to_draft
    from pyexchangeserver.ews.operations import senditem
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    caplog.set_level(logging.INFO, logger=senditem.logger.name)
    draft = _store(
        world,
        _photos_message(1_300_000, photos=4, to=f"{BOB}, {CAROL}", seed=10),
        SpecialFolder.DRAFTS,
    )
    original = PREPARERS["SendItem"]
    grown = _content_of("grown", 600_000)

    def load_after_a_file_is_added(facts: Any, reader: Any, held: Any) -> Any:
        with session_scope(world.factory) as session:
            item = session.get(Item, draft)
            assert item is not None
            attach_to_draft(
                session,
                _mailbox(session),
                item,
                Attachment(
                    name="grown.bin", content_type="image/jpeg", size=len(grown), content=grown
                ),
                touch="if_refreshed",
            )
        return original.load(facts, reader, held)  # ty: ignore[call-non-callable]

    monkeypatch.setitem(
        PREPARERS,
        "SendItem",
        Preparer(read=original.read, compute=original.compute, load=load_after_a_file_is_added),
    )

    (sent,) = await ews.send_item(_ews_id(world, draft))

    assert _code(sent) == "NoError"
    with session_scope(world.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert _attachment_names(queued.mime_blob)[-1] == "grown.bin"
    assert not any("prepared again" in r.getMessage() for r in caplog.records)


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_draft_deleted_between_the_sizing_and_the_snapshot_is_not_found(
    world: World, ews: EwsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer
    from pyexchangeserver.store.service import delete_item

    draft = _store(
        world,
        _photos_message(1_300_000, photos=4, to=f"{BOB}, {CAROL}", seed=11),
        SpecialFolder.DRAFTS,
    )
    original = PREPARERS["SendItem"]

    def load_after_the_draft_is_deleted(facts: Any, reader: Any, held: Any) -> Any:
        with session_scope(world.factory) as session:
            item = session.get(Item, draft)
            assert item is not None
            delete_item(session, item)
        return original.load(facts, reader, held)  # ty: ignore[call-non-callable]

    monkeypatch.setitem(
        PREPARERS,
        "SendItem",
        Preparer(
            read=original.read, compute=original.compute, load=load_after_the_draft_is_deleted
        ),
    )
    ref = _ews_id(world, draft)

    (sent,) = await ews.send_item(ref)

    assert _code(sent) == "ErrorItemNotFound"
    with session_scope(world.factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []


# --------------------------------------------------------------------------- #
# 9. What a prepared send holds after its commit
# --------------------------------------------------------------------------- #


class SlotEnd:
    """What is alive when a send gives its large-message slot back, and the send's peak: Python's
    allocations (``tracemalloc``, which counts the worker threads' too) above those the test made
    itself before the count started (the request it posts, the message it holds). ``alive`` is read
    the moment the LAST slot is given back (the least of a quarter of a second's readings, see
    :meth:`_settled`): it is what the request still holds, in frames and objects, at the slot's
    end. ``garbage`` is what a collection frees at that moment, which a cycle holds and no
    reference does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pyexchangeserver.smtp import submission

        self.alive: int | None = None
        self.garbage: int | None = None
        self.base = 0
        self.after: list[Any] = []  # what else the test wants asked at that moment
        #: (alive, message, files) as the first rule send starts to be composed: what is alive, and
        #: the bytes the sends themselves hold, the original message and the decoded files they were
        #: handed (an inline forward made from the delivery's reading holds no message since item
        #: 2-11, only its files).
        self.composing: list[tuple[int, int, int]] = []
        real = submission._keeper.give_back
        real_run = pendingsend._run

        def run(factory: Any, reader: Any, job: Any, size: int, load_held: Any, config: Any) -> Any:
            if not self.composing:
                held = load_held()
                message = len(held.raw)
                files = sum(len(a.content or b"") for a in held.attachments)
                del held
                self.composing.append((self._settled(), message, files))
            # (``_run`` is steps: what it returns is what is run)
            return real_run(factory, reader, job, size, load_held, config)

        monkeypatch.setattr(pendingsend, "_run", run)

        def give_back() -> None:
            self.alive = self._settled()
            now = tracemalloc.get_traced_memory()[0]
            gc.collect()
            self.garbage = now - tracemalloc.get_traced_memory()[0]
            for ask in self.after:
                ask()
            real()

        monkeypatch.setattr(submission._keeper, "give_back", give_back)

    def _settled(self) -> int:
        """What is alive now, once the executors' threads have dropped the call that has just
        finished. A thread that ran a step keeps its work item (the call, with its arguments, among
        them the message that was prepared) until it is next scheduled. That is a few microseconds,
        but when the event loop was woken by the step's result meanwhile it is a switch interval
        (5 ms), or a busy box's wait for a CPU, and the request has gone on to give the slot back
        before the thread has dropped it: a reading taken then is 1.8 x the message, about one run
        in eight. What a request holds stays held, so the least reading over a quarter of a second
        (25 readings, 10 ms apart: 50 switch intervals, with the box at a load of 6 to 11 on 2
        vCPUs) is what the request holds, and the bound still has its margin against a real
        holder, which is 0.7 x the message or more."""
        least = tracemalloc.get_traced_memory()[0]
        for _ in range(25):
            time.sleep(0.01)
            least = min(least, tracemalloc.get_traced_memory()[0])
        return least - self.base

    def check(self, message: int, peak: int, *, rule: bool, outside: int = 0) -> None:
        """The send held (nearly) none of the message when it gave its slot back, and no cycle held
        any: a collection at that moment frees little. ``peak`` is for the failure message.

        With a rule (``rule``) the sends it recorded were composed in the slot, and as the first
        began the request held the bytes those sends hold (the decoded files an inline forward
        appends, 0.73 x for the photos, and the original message where the send still carries it)
        and no more than the bound beyond them. ``outside``: how much of the original message the
        test itself allocated before the count started (the message it handed the server): it is
        not in what is alive, so the part of the send's message it covers is not counted against
        it. (An inline forward made from the delivery's reading carries no message:
        then the files are all the send holds.)"""
        assert self.alive is not None, "the slot was never given back"
        assert self.garbage is not None
        assert bool(self.composing) is rule, "the rule's send was (not) composed as it should be"
        said = f"{_times(self.alive, message)} alive; peak {_times(peak, message)}"
        assert self.alive < SLOT_END_BOUND * message, f"alive at the slot's end: {said}"
        assert self.garbage < SLOT_END_BOUND * message, (
            f"a cycle holds {_times(self.garbage, message)} at the slot's end ({said})"
        )
        for alive, original, files in self.composing:
            held = files + max(0, original - outside)  # (what the send holds that is counted)
            more = alive - held
            assert more < SLOT_END_BOUND * message, (
                f"as the rule send began to be composed the request held {_times(more, message)} "
                f"more than the send does ({_times(alive, message)} alive, {_times(held, message)} "
                "held by the send)"
            )

    def start(self) -> None:
        gc.collect()
        tracemalloc.start(1)
        self.base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()

    def stop(self) -> int:
        """The peak above the base; the count ends."""
        peak = tracemalloc.get_traced_memory()[1] - self.base
        tracemalloc.stop()
        return peak


#: What a send may still hold when it gives its slot back: the answer it is about to give, the
#: session's rows (expired), the small objects of a request. A whole copy of the message is 1.0, the
#: decoded files of an 8 MiB message of photos 0.73. Before this change, 1.75 to 1.9 stood there.
SLOT_END_BOUND = 0.3
FORWARD_RULE = "forward"


def _bob_forwards(factory: sessionmaker[Session], address: str = BOB) -> None:
    """Bob's Inbox rule forwards what he receives to Dan (the inline form: the message is composed
    again, with its files, by the engine's builder, after the delivery commits)."""
    with session_scope(factory) as session:
        session.add(
            InboxRule(
                mailbox_id=_mailbox(session, address).id,
                rule_id=uuid4().hex,
                display_name="rule",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{FORWARD_RULE: [DAN]}]),
            )
        )
        session.flush()


@pytest_asyncio.fixture
async def servers(world: World) -> AsyncIterator[TestClient]:
    """EAS and EWS on one app, as ``__main__`` serves them, over the world's databases."""
    app = build_eas_app(world.factory, read_factory=world.read_factory)
    add_ews_routes(app, world.factory, read_factory=world.read_factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


_BASIC = {"Authorization": "Basic " + base64.b64encode(f"{ALICE}:pw".encode()).decode()}


def _eas_send(mime: bytes, client_id: str) -> tuple[str, bytes]:
    """An EAS SendMail as the iPhone sends it (with a Sent copy asked for): URL and WBXML body."""
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=mime))
    query = build_base64_query(
        EasQuery(
            command="SendMail", device_id="phone-1", device_type="iPhone", protocol_version="16.1"
        )
    )
    from urllib.parse import quote

    return f"{EAS_PATH}?{quote(query, safe='')}", encode(request)


def _ews_body(inner: str) -> bytes:
    return build_request_envelope(inner).encode("utf-8")


def _ews_create(mime: bytes) -> bytes:
    text = base64.b64encode(mime).decode("ascii")
    return _ews_body(
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        f"<t:MimeContent>{text}</t:MimeContent></t:Message></m:Items></m:CreateItem>"
    )


def _ews_send(reference: str) -> bytes:
    return _ews_body(
        '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
        f'<t:ItemId Id="{reference}"/></m:ItemIds></m:SendItem>'
    )


def _times(measured: int, message: int) -> str:
    return f"{measured / message:.2f} x the message"


@pytest.mark.parametrize("rule", [False, True], ids=["no rule", "inline forward rule"])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_eas_sendmail_holds_nothing_of_the_message_when_it_gives_its_slot_back(
    world: World, servers: TestClient, monkeypatch: pytest.MonkeyPatch, rule: bool
) -> None:
    """The request tree (the ``Mime`` the command works on), the prepared send (the wire bytes, and
    the reading of them with the decoded photos) and the handler's context stood in the request's
    frames until it returned, past the slot it gave back: 1.8 x the message of 8 MiB. They go right
    after the commit, before a rule's forward is composed in the slot."""
    if rule:
        _bob_forwards(world.factory)
    headers = {**_BASIC, "Content-Type": "application/vnd.ms-sync.wbxml"}
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}", seed=21)
    warm_url, warm = _eas_send(
        _photos_message(300 * KiB, photos=2, to=f"{BOB}, {CAROL}", seed=1), "w"
    )
    assert (await servers.post(warm_url, data=warm, headers=headers)).status == 200
    url, body = _eas_send(raw, "c-1")

    end = SlotEnd(monkeypatch)
    end.start()
    try:
        response = await servers.post(url, data=body, headers=headers)
        assert response.status == 200
        await response.read()
    finally:
        peak = end.stop()

    end.check(len(raw), peak, rule=rule)


@pytest.mark.parametrize("rule", [False, True], ids=["no rule", "inline forward rule"])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_createitem_holds_nothing_of_the_message_when_it_gives_its_slot_back(
    world: World, servers: TestClient, monkeypatch: pytest.MonkeyPatch, rule: bool
) -> None:
    if rule:
        _bob_forwards(world.factory)
    headers = {**_BASIC, "Content-Type": "text/xml"}
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}", seed=22)
    warm = _ews_create(_photos_message(300 * KiB, photos=2, to=f"{BOB}, {CAROL}", seed=2))
    assert (await servers.post(EWS_PATH, data=warm, headers=headers)).status == 200
    body = _ews_create(raw)

    end = SlotEnd(monkeypatch)
    end.start()
    try:
        response = await servers.post(EWS_PATH, data=body, headers=headers)
        assert response.status == 200
        await response.read()
    finally:
        peak = end.stop()

    end.check(len(raw), peak, rule=rule)


@pytest.mark.parametrize("rule", [False, True], ids=["no rule", "inline forward rule"])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_ews_senditem_holds_nothing_of_the_message_when_it_gives_its_slot_back(
    world: World, servers: TestClient, monkeypatch: pytest.MonkeyPatch, rule: bool
) -> None:
    if rule:
        _bob_forwards(world.factory)
    headers = {**_BASIC, "Content-Type": "text/xml"}
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}", seed=23)
    warm_draft = _store(
        world,
        _photos_message(300 * KiB, photos=2, to=f"{BOB}, {CAROL}", seed=3),
        SpecialFolder.DRAFTS,
    )
    draft = _store(world, raw, SpecialFolder.DRAFTS)
    warm = _ews_send(_ews_id(world, warm_draft))
    assert (await servers.post(EWS_PATH, data=warm, headers=headers)).status == 200
    body = _ews_send(_ews_id(world, draft))

    end = SlotEnd(monkeypatch)
    end.start()
    try:
        response = await servers.post(EWS_PATH, data=body, headers=headers)
        assert response.status == 200
        await response.read()
    finally:
        peak = end.stop()

    end.check(len(raw), peak, rule=rule)
    with session_scope(world.factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) >= 2


@pytest.mark.parametrize("rule", [False, True], ids=["no rule", "inline forward rule"])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_web_send_holds_nothing_of_the_message_when_it_gives_its_slot_back(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    rule: bool,
) -> None:
    """The route held the prepared send (the wire bytes and the reading) across the composing of the
    rule sends the commit recorded and until it returned, and the outcome it returned held the
    recorded sends (the message and its files) after they were composed."""
    harness, mail = mail_web
    harness.add_user("bob@example.invalid")
    if rule:
        _bob_forwards(harness.factory, "bob@example.invalid")
    to = ["bob@example.invalid", FAR]
    raw = _photos_message(8 * MiB, sender=mail.address, to=", ".join(to), seed=25)
    mid = mail.deliver(raw, role=SpecialFolder.DRAFTS)
    first = await _post(
        harness,
        "/mail/compose/save",
        _form(mid=mid, cn=_change_number(mail, mid), to=to, subject="Photos"),
    )
    assert first.status == 200, await first.text()
    # (the page's Send posts the fields of the save it has just made)
    fields = _form(mid=mid, cn=_change_number(mail, mid), to=to, subject="Photos")
    token = await harness.csrf_token(harness.client)

    end = SlotEnd(monkeypatch)
    end.start()
    try:
        response = await harness.client.post(
            "/mail/compose/send",
            data=fields,
            headers={"Origin": ORIGIN, "X-CSRF-Token": token},
            allow_redirects=False,
        )
        assert response.status == 200, await response.text()
        await response.read()
    finally:
        peak = end.stop()

    end.check(len(raw), peak, rule=rule)


class _TrackedMessage(bytes):
    """A message that says when it is freed. A ``bytes`` cannot be weakly referenced, not even in a
    subclass (there is no room in it for the reference), but a subclass can have a finalizer."""

    freed: list[int] = []

    def __del__(self) -> None:
        _TrackedMessage.freed.append(len(self))


@pytest.mark.parametrize("port", ["587", "25 after AUTH"])
@pytest.mark.parametrize("rule", [False, True], ids=["no rule", "inline forward rule"])
async def test_an_smtp_submission_holds_nothing_of_the_message_when_it_gives_its_slot_back(
    world: World, monkeypatch: pytest.MonkeyPatch, rule: bool, port: str
) -> None:
    """A message submitted on 587 (or on 25 after AUTH) stood in aiosmtpd's envelope, the handler's
    frame, the arguments of its worker thread and the submission's own frame, and in the prepared
    send, until the request ended. The envelope and the handler let go of it when they hand it over
    and the worker lets go of it, and of what it prepared, once the send has committed: it is not
    alive when the slot is given back (a finalizer on the message says so, as well as the count of
    what is alive).

    Two slots are given back in turn, for a message that is large:
    the reading's, at the end of DATA, while the handler still holds the message it is about to
    hand to the submission (alive, as it must be), and the submission's, the one this test is
    about (gone). The test was made for one."""
    from aiosmtpd.smtp import Envelope
    from aiosmtpd.smtp import Session as SmtpSession

    from pyexchangeserver.smtp.inbound import InboundHandler
    from pyexchangeserver.smtp.msa import MsaHandler

    if rule:
        _bob_forwards(world.factory)
    handler = (
        MsaHandler(world.factory, read_factory=world.read_factory)
        if port == "587"
        else InboundHandler(world.factory, read_factory=world.read_factory)
    )
    session = SmtpSession(asyncio.get_running_loop())
    session.auth_data = ALICE
    session.peer = ("127.0.0.1", 40000)  # ty: ignore[invalid-assignment]
    session.host_name = "client.example"
    warm_envelope = Envelope()
    warm_envelope.mail_from = ALICE
    warm_envelope.rcpt_tos = [BOB, CAROL]
    warm_envelope.content = _photos_message(300 * KiB, photos=2, to=f"{BOB}, {CAROL}", seed=4)
    assert (
        await handler.handle_DATA(None, session, warm_envelope)  # ty: ignore[invalid-argument-type]
    ) == "250 Message accepted for delivery"

    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB, CAROL]
    envelope.content = _TrackedMessage(_photos_message(8 * MiB, to=f"{BOB}, {CAROL}", seed=24))
    size = len(envelope.content)
    _TrackedMessage.freed.clear()
    still_there: list[bool] = []

    end = SlotEnd(monkeypatch)
    end.after.append(lambda: still_there.append(not _TrackedMessage.freed))
    end.start()
    try:
        reply = await handler.handle_DATA(None, session, envelope)  # ty: ignore[invalid-argument-type]
    finally:
        peak = end.stop()

    assert reply == "250 Message accepted for delivery"
    assert still_there == [True, False], (
        "the message must be alive when the reading gives its slot back and gone when the "
        f"submission gives its own: {still_there}"
    )
    end.check(size, peak, rule=rule, outside=size)


# --------------------------------------------------------------------------- #
# 10. The outbound row, as listed, through the paths this change touched
# --------------------------------------------------------------------------- #
#
# Earlier changes made these true (a send with no remote recipient stores ``b""`` from the start,
# and the Sent copy is filed from the prepared bytes) and others the rest (the final settle lets
# go of the copy once every recipient is settled, after the relay has read what a bounce is made
# of); the tests of those changes pin them on the store and on the relay. These pin them again
# where this change altered the code that leads there: the snapshot, the blob writes and what a
# send lets go of after its commit. They pass on the tree before it, as the statements did; they
# are here so that a change in this one (or after it) that broke one would fail a test, not a
# client.

OUTBOUND_BYTES = 1_500_000


def _outbound(factory: sessionmaker[Session]) -> list[tuple[OutboundState, list[str], bytes]]:
    """Every outbound row: ``(state, remote recipients, the copy it holds)``."""
    with session_scope(factory) as session:
        return [
            (row.state, json.loads(row.envelope_to), bytes(row.mime_blob))
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def _copies(
    factory: sessionmaker[Session], address: str, role: SpecialFolder
) -> list[tuple[bytes, list[bytes]]]:
    """``(MIME, [contents of its files])`` of each item in ``address``'s ``role`` folder."""
    with session_scope(factory) as session:
        folder = _folder(session, role, address)
        return [
            (
                bytes(item.mime_blob or b""),
                [bytes(a.content or b"") for a in sorted(item.attachments, key=_number)],
            )
            for item in session.scalars(
                select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
            )
        ]


def _number(attachment: Attachment) -> int:
    return attachment.attach_number


def _the_row_and_the_copies_of_a_send(
    factory: sessionmaker[Session],
    sender: str,
    recipient: str,
    remote: str | None,
    *,
    sent_copy: bool,
) -> bytes:
    """What is listed of the outbound row and the Sent copy of a send of ``recipient`` (local)
    and, when ``remote``, of ``remote`` too; the wire bytes of the send."""
    inbox = _copies(factory, recipient, SpecialFolder.INBOX)
    assert len(inbox) == 1
    wire, files = inbox[0]
    assert len(files) == 3 and all(len(f) > 100_000 for f in files)
    ((state, remote_to, kept),) = _outbound(factory)
    if remote is None:
        # nothing for the relay: the row is the ClientId record, and holds no second copy
        assert (state, remote_to, kept) == (OutboundState.SENT, [], b"")
    else:
        # the relay will read the copy, and sends the same bytes the recipient was given
        assert (state, remote_to, kept) == (OutboundState.QUEUED, [remote], wire)
    if sent_copy:
        assert _copies(factory, sender, SpecialFolder.SENT) == [(wire, files)]
    return wire


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
@pytest.mark.parametrize("remote", [False, True], ids=["local only", "with a remote recipient"])
async def test_an_eas_sendmail_leaves_the_row_and_the_whole_sent_copy_the_spec_describes(
    world: World, servers: TestClient, remote: bool
) -> None:
    to = f"{BOB}, {CAROL}" if remote else BOB
    raw = _photos_message(OUTBOUND_BYTES, photos=3, to=to, seed=31)
    phone = EasClient(servers, username=ALICE, password="pw")

    assert await phone.send_mail(raw, client_id="c-1") is None

    wire = _the_row_and_the_copies_of_a_send(
        world.factory, ALICE, BOB, CAROL if remote else None, sent_copy=True
    )
    assert wire == raw


@pytest.mark.parametrize("remote", [False, True], ids=["local only", "with a remote recipient"])
async def test_an_ews_senditem_leaves_the_row_and_the_whole_sent_copy_the_spec_describes(
    world: World, ews: EwsClient, remote: bool
) -> None:
    to = f"{BOB}, {CAROL}" if remote else BOB
    raw = _photos_message(OUTBOUND_BYTES, photos=3, to=to, seed=32)
    draft = _store(world, raw, SpecialFolder.DRAFTS)

    (sent,) = await ews.send_item(_ews_id(world, draft), save_to_sent=True)

    assert _code(sent) == "NoError"
    wire = _the_row_and_the_copies_of_a_send(
        world.factory, ALICE, BOB, CAROL if remote else None, sent_copy=True
    )
    assert wire == sent_now(raw, wire)


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
@pytest.mark.parametrize("remote", [False, True], ids=["local only", "with a remote recipient"])
async def test_a_web_send_leaves_the_row_and_the_whole_sent_copy_the_spec_describes(
    mail_web,  # noqa: ANN001
    remote: bool,
) -> None:
    harness, mail = mail_web
    harness.add_user("bob@example.invalid")
    to = ["bob@example.invalid", FAR] if remote else ["bob@example.invalid"]
    raw = _photos_message(OUTBOUND_BYTES, photos=3, sender=mail.address, to=", ".join(to), seed=33)
    mid = mail.deliver(raw, role=SpecialFolder.DRAFTS)
    fields = _form(mid=mid, cn=_change_number(mail, mid), to=to, subject="Photos")
    saved = await _post(harness, "/mail/compose/save", fields)
    assert saved.status == 200, await saved.text()
    fields = _form(mid=mid, cn=_change_number(mail, mid), to=to, subject="Photos")

    sent = await _post(harness, "/mail/compose/send", fields)

    assert sent.status == 200, await sent.text()
    wire = _the_row_and_the_copies_of_a_send(
        harness.factory,
        mail.address,
        "bob@example.invalid",
        FAR if remote else None,
        sent_copy=True,
    )
    assert b"Subject: Photos" in wire


@pytest.mark.parametrize("remote", [False, True], ids=["local only", "with a remote recipient"])
async def test_an_smtp_submission_leaves_the_row_the_spec_describes(
    world: World, remote: bool
) -> None:
    """(A submission files no Sent copy: the client's own program does.)"""
    from aiosmtpd.smtp import Envelope
    from aiosmtpd.smtp import Session as SmtpSession

    from pyexchangeserver.smtp import submission
    from pyexchangeserver.smtp.msa import MsaHandler

    to = [BOB, CAROL] if remote else [BOB]
    raw = _photos_message(OUTBOUND_BYTES, photos=3, to=", ".join(to), seed=34)
    handler = MsaHandler(world.factory, read_factory=world.read_factory)
    session = SmtpSession(asyncio.get_running_loop())
    session.auth_data = ALICE
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = to
    envelope.content = raw

    reply = await handler.handle_DATA(None, session, envelope)  # ty: ignore[invalid-argument-type]

    assert reply == "250 Message accepted for delivery"
    wire = _the_row_and_the_copies_of_a_send(
        world.factory, ALICE, BOB, CAROL if remote else None, sent_copy=False
    )
    assert wire == submission.prepare_submission(raw, sender=ALICE).wire_mime


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_the_row_keeps_its_copy_for_the_relay_is_empty_after_the_bounce_and_a_retry_is_118(
    world: World, servers: TestClient
) -> None:
    """The whole life of an EAS send to a remote recipient who does not exist: the row holds the
    copy while it waits for the relay; the relay's pass reads what the report is made of, settles
    the row (the copy is let go of in the UPDATE that fails it) and delivers the report, which is
    the report of the original; the row stays as the ClientId record, empty, and the phone's retry
    of the send is told MessagePreviouslySent, with nothing queued again."""
    from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome

    raw = _photos_message(OUTBOUND_BYTES, photos=3, to=f"{BOB}, {CAROL}", subject="Q3", seed=35)
    phone = EasClient(servers, username=ALICE, password="pw")
    assert await phone.send_mail(raw, client_id="c-1") is None
    ((state, remote_to, kept),) = _outbound(world.factory)
    assert (state, remote_to, kept) == (OutboundState.QUEUED, [CAROL], raw)

    async def refuse(
        _from: str, recipients: list[str], _mime: bytes
    ) -> dict[str, RecipientOutcome]:
        return {
            r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user")
            for r in recipients
        }

    relay = OutboundRelay(world.factory, refuse, read_factory=world.read_factory)
    with session_scope(world.factory) as session:
        row = session.scalars(select(OutboundMessage)).one()
        row.next_attempt_at = datetime.now(UTC)
    assert await relay.process_once() == 0

    ((state, remote_to, kept),) = _outbound(world.factory)
    assert (state, kept) == (OutboundState.FAILED, b"")
    reports = [
        mime
        for mime, _ in _copies(world.factory, ALICE, SpecialFolder.INBOX)
        if b"no such user" in mime or b"delivery status" in mime.lower()
    ]
    assert len(reports) == 1, "the sender is told once"
    assert b"Subject: Q3" in reports[0], "the report is the report of the original"

    again = await phone.send_mail(raw, client_id="c-1")

    assert again is not None
    status = again.find("Status")
    assert status is not None and status.text == "118"
    assert len(_outbound(world.factory)) == 1
    assert len(_copies(world.factory, ALICE, SpecialFolder.SENT)) == 1
