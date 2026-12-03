"""SQLite holds no copy of a large row, and the session lets go of it.

A message was stored with its bytes bound to the INSERT. pysqlite binds a blob with
SQLITE_TRANSIENT: SQLite copied it and built the row from the copy, twice the blob in memory (and
``tracemalloc`` cannot see it) for the length of the statement, and the cached statement kept one
more copy bound until the same SQL ran again. A send stores the message three times (the
recipient's copy, the outbound row, the Sent copy), so the commit alone held 3.3 to 4.5 times the
message in SQLite, and the ORM rows kept the bytes in reference cycles until the cyclic collector
ran. Now:

* a blob of ``LARGE_BLOB_BYTES`` (256 KiB) or more is inserted as ``zeroblob(N)`` and written, in
  the same transaction, with SQLite's incremental blob I/O on the session's own connection, in
  256 KiB pieces: SQLite holds none of it. No INSERT binds more than that much blob at all, so
  several smaller attachments are not inserted in one statement holding every byte;
* the row's attributes are then expired, so no ORM object holds the bytes: reading one loads it;
* a send with no remote recipient stores ``b""`` in its outbound row from the start (the row stays,
  it is the ClientId record), and ``outgoing.complete_send`` files the Sent copy from the wire bytes
  it made, not from the row;
* ``read_draft_snapshot`` reads a large MIME and large attachments with blob reads.

Nothing a client sees changes: the tests compare the rows of the same sends with today's bound
INSERTs (the threshold raised out of reach makes every blob bound, which is the old code path), and
read every column back at the sizes around the threshold.

Names the change adds are imported where they are used, so that each test fails by itself on
the code before it.

The bytes of a message are no longer a
column: a message is a header block in its row and a body in the shared store (``blob_data``), a
file is a reference, and ``Item.mime_blob``, ``OutboundMessage.mime_blob`` and
``Attachment.content`` are the accessor over them (``store/accessor.py``;
``tests/store/test_accessor.py`` has the rules). What this file pinned of the old
mechanism is pinned of the store: the large blob that is INSERTed as ``zeroblob(N)`` and written by
blob I/O is the ``blob_data`` row (``blobstore.put``), "the row lets go of the bytes" is the
accessor's (nothing is cached once a large flush is stored), ``blobio.lent`` is
``accessor.holding``, and the relay's reader of a row is ``StoredSource`` (a row of the previous
release: ``BlobSource``, over its old column, which ``to_legacy`` makes of a row here). Every test
below keeps its assertion of memory, of writes and of what a reader is given.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import gc
import hashlib
import importlib
import json
import random
import sqlite3
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import Engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from legacy_store_support import to_legacy
from pyexchangeserver import delivery, outgoing
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.outstream import BlobSource, StoredMessageError, StoredSource
from pyexchangeserver.store import (
    Attachment,
    Folder,
    InboxRule,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    blobstore,
    create_db_engine,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.accessor import holding
from pyexchangeserver.store.models import Blob, BlobData
from pyexchangeserver.store.service import delete_item, folder_by_role

MiB = 1024 * 1024
KiB = 1024
LARGE = 256 * KiB
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"


def _blobio() -> Any:
    """The module the change adds, imported when a test needs it."""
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
    """A phone-like message of about ``size`` bytes: CRLF headers (with a Date and a Message-ID, so
    the wire message is the client's bytes), a note, and ``photos`` base64 parts of random bytes
    (they do not compress, like JPEGs), 76 characters to a line."""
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


def _exact_message(size: int, *, to: str = BOB, seed: int = 1) -> bytes:
    """A stamped message of exactly ``size`` bytes: headers, a blank line, one long line."""
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {to}\r\nSubject: s\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        f"Message-ID: <e{seed}@example.com>\r\n\r\n"
    ).encode()
    return head + b"a" * (size - len(head))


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
    url = f"sqlite+pysqlite:///{tmp_path / 'storage.db'}"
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


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _folder(session: Session, address: str, role: SpecialFolder) -> Folder:
    folder = folder_by_role(session, _mailbox(session, address).id, role)
    assert folder is not None
    return folder


def _items(session: Session, address: str, role: SpecialFolder) -> list[Item]:
    folder = _folder(session, address, role)
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


def _rows_of(parsed: Any) -> list[Attachment]:
    """The attachment rows ``store_delivery`` makes of a reading, for a test that calls
    ``create_item`` itself."""
    return [
        Attachment(
            name=a.name,
            content_type=a.content_type,
            content_id=a.content_id,
            is_inline=a.is_inline,
            content=a.content,
            size=len(a.content),
        )
        for a in parsed.attachments
    ]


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
    allocations (``tracemalloc``) rose above what was allocated at the start, at their peaks,
    while the block ran. SQLite's own page cache fills the first time a connection writes: the
    caller does the same work once before it measures, as the harness does with its warm-up send."""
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


#: Where a row keeps bytes it holds: what the accessor has pending or cached (``_pending_<name>``
#: and ``_cache_<name>``), and the old columns' mapped attributes (a deferred column loaded).
_HELD = tuple(
    f"{prefix}{name}" for name in ("mime_blob", "content") for prefix in ("_pending_", "_cache_")
) + ("mime_blob_legacy", "content_legacy", "mime_head")


def _orm_objects_holding_bytes(minimum: int) -> list[str]:
    """The message rows (live or in garbage the cyclic collector has not met) that hold at least
    ``minimum`` bytes of a message or a file (assigned, read, or loaded from an old column)."""
    found: list[str] = []
    for obj in gc.get_objects():
        if isinstance(obj, Item | Attachment | OutboundMessage):
            for name in _HELD:
                value = obj.__dict__.get(name)
                if isinstance(value, bytes | bytearray) and len(value) >= minimum:
                    found.append(f"{type(obj).__name__}.{name} ({len(value):,} bytes)")
    return found


@contextmanager
def _no_collection() -> Iterator[None]:
    """The cyclic collector off, after a full collection: what is left of a block when it ends is
    what reference cycles hold, as at the end of a request."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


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


def _inserts(seen: list[tuple[str, Any]]) -> list[tuple[str, Any]]:
    return [(s, p) for s, p in seen if s.lstrip().upper().startswith("INSERT")]


# --------------------------------------------------------------------------- #
# What a send stores, and how the tests store it
# --------------------------------------------------------------------------- #


def _file(
    world: World,
    how: str,
    raw: bytes,
    reading: delivery.PreparedDelivery,
    *,
    role: SpecialFolder = SpecialFolder.INBOX,
) -> None:
    """Store one copy of ``raw`` in Alice's ``role`` folder, the way ``how`` stores a copy."""
    with session_scope(world.factory) as session:
        if how == "create_item":
            create_item(
                session,
                folder=_folder(session, ALICE, role),
                subject="Photos",
                size=len(raw),
                mime_blob=raw,
                attachments=_rows_of(reading.parsed),
            )
        elif how == "store_delivery":
            delivery.store_delivery(
                session, _mailbox(session, ALICE), reading, folder_role=role, hooks=False
            )
        else:  # pragma: no cover
            raise AssertionError(how)


def _commit(
    world: World,
    prepared: submission.PreparedSubmission,
    *,
    client_id: str | None = None,
    save_to_sent: bool = True,
) -> int:
    """The write transaction of a send; the id of its outbound row."""
    with session_scope(world.factory) as session:
        outbound = submission.commit_submission(
            session,
            _mailbox(session, ALICE),
            prepared,
            client_id=client_id,
            device_id=None,
            save_to_sent=save_to_sent,
        )
        return outbound.id


def _outbound(world: World, row_id: int) -> tuple[OutboundState, str, bytes]:
    with session_scope(world.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        return row.state, row.envelope_to, row.mime_blob


# --------------------------------------------------------------------------- #
# 1. The threshold, and the pieces
# --------------------------------------------------------------------------- #


def test_the_threshold_is_one_constant_of_256_kib() -> None:
    blobio = _blobio()
    assert blobio.LARGE_BLOB_BYTES == LARGE
    assert 256 * KiB == blobio.PIECE_BYTES


class _FakeBlob:
    def __init__(self, writes: list[bytes]) -> None:
        self._writes = writes

    def __enter__(self) -> _FakeBlob:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def write(self, data: Any) -> None:
        self._writes.append(bytes(data))


class _FakeConnection:
    def __init__(self) -> None:
        self.opened: list[tuple[str, str, int]] = []
        self.writes: list[bytes] = []

    def blobopen(
        self, table: str, column: str, row_id: int, *, readonly: bool = False
    ) -> _FakeBlob:
        assert not readonly
        self.opened.append((table, column, row_id))
        return _FakeBlob(self.writes)


@pytest.mark.parametrize(
    "size", [1, LARGE - 1, LARGE, LARGE + 1, 3 * LARGE, 3 * LARGE + 17, 5 * LARGE - 1]
)
def test_a_blob_is_written_in_pieces_of_256_kib_that_make_it_up(size: int) -> None:
    blobio = _blobio()
    data = random.Random(size).randbytes(size)
    connection = _FakeConnection()
    blobio.write_blob(connection, "attachment", "content", 7, data)
    assert connection.opened == [("attachment", "content", 7)]
    assert all(0 < len(piece) <= 256 * KiB for piece in connection.writes)
    assert [len(piece) for piece in connection.writes[:-1]] == [256 * KiB] * (
        len(connection.writes) - 1
    )
    assert b"".join(connection.writes) == data


# --------------------------------------------------------------------------- #
# 2. SQLite holds no copy of a stored message
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("how", ["create_item", "store_delivery"])
def test_filing_an_8_mib_message_leaves_sqlite_holding_no_copy(world: World, how: str) -> None:
    """``create_item`` (``store_delivery`` is its caller) of 8 MiB of photos: SQLite's memory rose
    by 2 to 3 times the message with the bytes bound (the INSERT's copy, the record built from it,
    and the statement's); now by a page cache's worth. The first store fills the connection's page
    cache, as it does on a server that has been up for a minute."""
    raw = _photos_message(8 * MiB)
    reading = delivery.prepare_delivery(raw)
    assert len(reading.parsed.attachments) == 8
    assert all(len(a.content) >= LARGE for a in reading.parsed.attachments)
    _file(world, how, raw, reading)  # the warm-up

    with measured() as peak:
        _file(world, how, raw, reading)

    assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert peak.python < 0.25 * len(raw), f"Python grew by {peak.python / len(raw):.2f} x"
    with session_scope(world.factory) as session:
        copies = _items(session, ALICE, SpecialFolder.INBOX)
        assert len(copies) == 2
        for copy in copies:
            assert copy.mime_blob == raw
            assert [a.content for a in copy.attachments] == [
                a.content for a in reading.parsed.attachments
            ]


def test_an_eas_sendmail_commit_keeps_sqlite_under_a_quarter_of_the_message(world: World) -> None:
    """A SendMail's write transaction stores the message three times: Bob's copy, the outbound row
    for Carol's relay, and Alice's Sent copy, each with its photos. With the bytes bound that is
    3.3 to 4.5 times the message in SQLite at the commit; with blob I/O, a page cache's worth."""
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}")
    prepared = submission.prepare_submission(raw, sender=ALICE)
    assert prepared.envelope_recipients == (BOB, CAROL)
    _commit(world, prepared, client_id="warm")  # the warm-up

    with measured() as peak:
        row_id = _commit(world, prepared, client_id="send-1")

    assert peak.sqlite < 0.25 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    assert peak.python < 0.25 * len(raw), f"Python grew by {peak.python / len(raw):.2f} x"
    state, envelope_to, stored = _outbound(world, row_id)
    assert (state, json.loads(envelope_to)) == (OutboundState.QUEUED, [CAROL])
    assert stored == prepared.wire_mime


@pytest_asyncio.fixture
async def eas(world: World) -> AsyncIterator[TestClient]:
    client = TestClient(TestServer(build_eas_app(world.factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_an_eas_sendmail_request_of_8_mib_stores_with_sqlite_holding_no_copy(
    world: World, eas: TestClient
) -> None:
    """The same, through the EAS handler's own commit (its request, read, compute and write)."""
    phone = EasClient(eas, username=ALICE, password="pw")
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}")
    assert await phone.send_mail(raw, client_id="warm") is None  # the warm-up

    with measured(python=False) as peak:
        assert await phone.send_mail(raw, client_id="send-1") is None

    assert peak.sqlite < 0.25 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
    with session_scope(world.factory) as session:
        (sent, _warm) = sorted(_items(session, ALICE, SpecialFolder.SENT), key=lambda i: -i.id)
        assert sent.mime_blob == raw
        assert len(sent.attachments) == 8


# --------------------------------------------------------------------------- #
# 3. The session lets go of the bytes once they are written
# --------------------------------------------------------------------------- #


def _store_on(path: str, world: World, raw: bytes, reading: delivery.PreparedDelivery) -> None:
    """Store ``raw`` the way each path that stores a message does, in a transaction of its own."""
    if path in ("create_item", "store_delivery"):
        _file(world, path, raw, reading)
        return
    prepared = submission.prepare_submission(raw, sender=ALICE)
    if path == "commit_submission":
        _commit(world, prepared, client_id="c-1")
        return
    with session_scope(world.factory) as session:
        if path == "file_sent_copy":
            delivery.file_sent_copy(
                session, _mailbox(session, ALICE), raw, prepared=reading, blind=[(CAROL, "Carol")]
            )
        elif path == "complete_send":
            draft = create_item(
                session,
                folder=_folder(session, ALICE, SpecialFolder.DRAFTS),
                subject="draft",
                recipients=[
                    Recipient(
                        recipient_type=RecipientType.BCC, email_address=CAROL, display_name=""
                    )
                ],
            )
            outgoing.complete_send(
                session,
                _mailbox(session, ALICE),
                draft,
                outgoing.PreparedSend(raw=raw, recipients=[BOB], meeting=False),
                save_copy=True,
                copy_mailbox=_mailbox(session, ALICE),
                saved_folder=None,
                config=None,
            )
        else:  # pragma: no cover
            raise AssertionError(path)


_PATHS = ["create_item", "store_delivery", "file_sent_copy", "commit_submission", "complete_send"]


@pytest.mark.parametrize("path", _PATHS)
def test_no_orm_object_or_garbage_holds_a_copy_once_a_message_is_stored(
    world: World, path: str
) -> None:
    """After a transaction that stored a message, every row it made is out of reach of the program
    except through reference cycles (an item and its attachments point at each other), which the
    collector frees later. They must not hold the message: with the collector off, no row of the
    message is left holding a large blob. The bytes were stored, not lost."""
    raw = _photos_message(3 * MiB, to=BOB)
    reading = delivery.prepare_delivery(raw)

    with _no_collection():
        _store_on(path, world, raw, reading)
        held = _orm_objects_holding_bytes(LARGE)

    assert held == []
    with session_scope(world.factory) as session:
        stored = [
            i
            for role in (SpecialFolder.INBOX, SpecialFolder.SENT)
            for i in _items(session, ALICE, role) + _items(session, BOB, role)
        ]
        assert stored, path
        files = [a.content for a in reading.parsed.attachments]
        for copy in stored:
            assert copy.mime_blob == raw
            rows = sorted(copy.attachments, key=lambda a: a.attach_number)
            assert [a.content for a in rows] == files


def test_python_holds_no_copy_either_once_the_callers_references_are_gone(world: World) -> None:
    """The same, counted in bytes: with the collector off and the test's own references dropped,
    what a commit leaves allocated is the session's own garbage, not a copy of the message.

    What is counted is what THIS commit leaves, so the engine has made one before. The first commit
    on an engine compiles each statement it runs, and the engine and the mappers keep them (0.13
    MB); the first use of the ORM in a process builds the library's own state besides (0.2 MB in a
    process that had run other tests, 0.56 MB in a fresh one). That is thousands of small blocks,
    none of them the message, and counted from a cold start they were 0.0995 to 0.1006 x of this
    message in a process that had run other tests (the limit is 0.1 x: the test passed or failed
    by a few kilobytes) and 0.18 x in a fresh one. A commit of another message, with another
    ClientId, comes first, as the harness makes a warm-up send.

    What the commit itself leaves is its cyclic garbage, about 0.03 x: SQL expression objects (the
    ``zeroblob(N)`` of each insert among them) and the ORM's bookkeeping of the rows it stored
    (565 objects, the longest string any of them refers to 38 characters). A photo of this
    message is 0.09 x: kept by anything, it would show."""
    warm = _photos_message(2 * MiB, photos=2, to=f"{BOB}, {CAROL}", seed=2)
    _commit(world, submission.prepare_submission(warm, sender=ALICE), client_id="warm")
    del warm
    raw = _photos_message(4 * MiB, to=f"{BOB}, {CAROL}")
    gc.collect()
    tracemalloc.start(1)
    try:
        floor = tracemalloc.get_traced_memory()[0]
        prepared = submission.prepare_submission(raw, sender=ALICE)
        size = len(raw)
        with _no_collection():
            _commit(world, prepared, client_id="c-1")
            del prepared, raw
            left = tracemalloc.get_traced_memory()[0] - floor
    finally:
        tracemalloc.stop()
    assert left < 0.1 * size, (
        f"{left:,} bytes ({left / size:.3f} x of the message) are still allocated"
    )


def test_a_stored_copy_is_loaded_again_when_something_reads_it(world: World) -> None:
    raw = _photos_message(2 * MiB)
    reading = delivery.prepare_delivery(raw)
    with session_scope(world.factory) as session:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="Photos",
            mime_blob=raw,
            attachments=_rows_of(reading.parsed),
        )
        files = list(item.attachments)
        assert not Item.mime_blob.held(item)
        assert not any(Attachment.content.held(a) for a in files)
        assert item.mime_blob == raw  # the attribute loads on demand
        assert [a.content for a in files] == [a.content for a in reading.parsed.attachments]


def test_a_small_message_is_stored_as_it_always_was(world: World) -> None:
    """Under the threshold nothing changes: the bytes are bound, and the row keeps them."""
    raw = _photos_message(100 * KiB, photos=2)
    reading = delivery.prepare_delivery(raw)
    assert len(raw) < LARGE
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="Photos",
            mime_blob=raw,
            attachments=_rows_of(reading.parsed),
        )
        assert Item.mime_blob.held(item) and item.mime_blob is raw
        assert all(Attachment.content.held(a) for a in item.attachments)
    assert not any("zeroblob" in statement for statement, _ in seen)


def test_a_small_send_keeps_the_prepared_bytes_on_its_outbound_row(world: World) -> None:
    """What ``tests/sending/test_submission.py`` pinned for a send of a megabyte (the row
    holds the
    very bytes prepared, an object and not a copy) is still so for a send under the threshold,
    which is stored as it always was; for a large one the row lets go of them."""
    raw = _photos_message(100 * KiB, photos=2, to=f"{BOB}, {CAROL}")
    assert len(raw) < LARGE
    prepared = submission.prepare_submission(raw, sender=ALICE)
    with session_scope(world.factory) as session:
        outbound = submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, client_id="c-1", device_id=None
        )
        assert OutboundMessage.mime_blob.held(outbound)
        assert outbound.mime_blob is prepared.wire_mime


# --------------------------------------------------------------------------- #
# 4. The statements
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("size", [LARGE - 1, LARGE])
def test_a_blob_of_256_kib_or_more_is_inserted_as_a_zeroblob_and_a_smaller_one_is_bound(
    world: World, size: int
) -> None:
    """(The message is a header block and a body of ``size`` bytes, and the file is the
    same ``size`` bytes: the store holds them once, by their hash. The INSERT that is a zeroblob
    is the one into ``blob_data``; the rows that refer to the bytes bind a header block and
    integers.)"""
    data = random.Random(size).randbytes(size)
    head = b"Subject: s\r\n\r\n"
    large = size >= LARGE
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=head + data,
            attachments=[Attachment(name="a", content=data, size=size)],
        )
        item_id = item.id
    by_table = {
        table: [(s, p) for s, p in _inserts(seen) if s.lstrip().startswith(f"INSERT INTO {table} ")]
        for table in ("item", "attachment", "blob_data")
    }
    for table, statements in by_table.items():
        assert len(statements) == 1, table
    statement, parameters = by_table["blob_data"][0]
    assert ("zeroblob(" in statement) == large, statement
    assert _bound_bytes(parameters) == (0 if large else size)
    assert _bound_bytes(by_table["item"][0][1]) == len(head)
    assert _bound_bytes(by_table["attachment"][0][1]) == 0
    with session_scope(world.factory) as session:
        stored = session.get(Item, item_id)
        assert stored is not None
        assert stored.mime_blob == head + data
        assert [a.content for a in stored.attachments] == [data]


def test_several_attachments_are_not_inserted_in_one_statement_holding_all_their_bytes(
    world: World,
) -> None:
    """Six attachments of 200 KiB are each under the threshold. A flush that batched rows carrying
    only bound values into one statement would bind 1.2 MiB at once, which SQLite copies and keeps
    (the worry). SQLAlchemy 2.0 on SQLite inserts each of these rows in a
    statement of its own (``INSERT .. RETURNING id``), and a blob of 256 KiB or more is not bound
    at all; this pins that no INSERT of a message's rows binds more than the threshold's worth of
    blob, whichever way a flush batches them. (It passes without the change too: it is the
    guard.)"""
    files = [random.Random(n).randbytes(200 * KiB) for n in range(6)]
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=b"Subject: s\r\n\r\nbody\r\n",
            attachments=[
                Attachment(name=f"f{n}", content=data, size=len(data))
                for n, data in enumerate(files)
            ],
        )
        item_id = item.id
    assert max(_bound_bytes(p) for _s, p in _inserts(seen)) <= LARGE
    with session_scope(world.factory) as session:
        stored = session.get(Item, item_id)
        assert stored is not None
        rows = sorted(stored.attachments, key=lambda a: a.attach_number)
        assert [a.attach_number for a in rows] == list(range(6))
        assert [a.content for a in rows] == files


# --------------------------------------------------------------------------- #
# 5. The stored bytes are what was written
# --------------------------------------------------------------------------- #

_SIZES = [0, 1, LARGE - 1, LARGE, LARGE + 1, 2 * LARGE, 3 * LARGE + 17, 1_000_003]


@pytest.mark.parametrize("size", _SIZES)
def test_the_item_and_attachment_columns_read_back_what_was_written(
    world: World, size: int
) -> None:
    """(Read by the accessor's row reads, which load nothing onto an instance, and by the
    SQL that sizes a row without reading it.)"""
    mime = random.Random(size).randbytes(size)
    file = random.Random(size + 1).randbytes(size)
    with session_scope(world.factory) as session:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            size=size,
            mime_blob=mime,
            attachments=[Attachment(name="a", content=file, size=size)],
        )
        item_id = item.id
    with session_scope(world.factory) as session:
        row = session.execute(select(Item.size).where(Item.id == item_id)).one()
        assert (Item.mime_blob.read_row(session, item_id), row.size) == (mime, size)
        stored = session.execute(
            select(Attachment.id, Attachment.size).where(Attachment.item_id == item_id)
        ).one()
        assert (Attachment.content.read_row(session, stored.id), stored.size) == (file, size)
        assert session.scalar(select(Item.mime_blob.size_sql()).where(Item.id == item_id)) == size
        assert (
            session.scalar(select(Attachment.content.size_sql()).where(Attachment.id == stored.id))
            == size
        )


@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("remote", [True, False], ids=["remote", "local only"])
def test_the_outbound_row_reads_back_what_was_written(
    world: World, size: int, remote: bool
) -> None:
    raw = _exact_message(max(size, 400), to=CAROL if remote else BOB, seed=size)
    prepared = submission.prepare_submission(raw, sender=ALICE)
    row_id = _commit(world, prepared, save_to_sent=False)
    state, envelope_to, stored = _outbound(world, row_id)
    if remote:
        assert (state, json.loads(envelope_to)) == (OutboundState.QUEUED, [CAROL])
        assert stored == prepared.wire_mime
    else:
        assert (state, envelope_to, stored) == (OutboundState.SENT, "[]", b"")


# --------------------------------------------------------------------------- #
# 6. Today's rows
# --------------------------------------------------------------------------- #

#: The columns that read the clock (or are built from it, or are random): the moment, not the
#: message.
_CLOCK = {
    "created_at",
    "updated_at",
    "date_received",
    "next_attempt_at",
    "deleted_at",
    "conversation_index",
    "sync_epoch",  # (a mailbox's random token)
    "garbage_since",  # (a blob's moment, which the database stamps)
}


def _everything(factory: sessionmaker[Session]) -> dict[str, list[Any]]:
    """Every row of every table a send writes, as plain values, ids and change numbers included
    (they are the point), the clock left out and each blob as its length and digest."""
    out: dict[str, list[Any]] = {}
    with session_scope(factory) as session:
        for model in (
            Mailbox,
            Folder,
            Item,
            ItemProperty,
            Recipient,
            Attachment,
            OutboundMessage,
            Blob,
            BlobData,
        ):
            table = model.__table__
            rows = []
            order = table.c.id if "id" in table.c else table.c.blob_id
            for row in session.execute(select(table).order_by(order)).mappings():
                values = []
                for name, value in row.items():
                    if name in _CLOCK:
                        continue
                    if isinstance(value, bytes):
                        value = ("blob", len(value), hashlib.sha256(value).hexdigest())
                    values.append((name, value))
                rows.append(values)
            out[model.__tablename__] = rows
    return out


def _sends(world: World) -> None:
    """Sends of every shape: a local and a remote recipient with a Sent copy and a ClientId, a
    local-only one, a remote-only one with no copy, and a small one; and a message stored by
    ``deliver`` into the Inbox and into Drafts."""
    for seed, (to, save, client_id, size) in enumerate(
        [
            (f"{BOB}, {CAROL}", True, "c-1", 1_500_000),
            (BOB, True, "c-2", 900_000),
            (CAROL, False, "c-3", 700_000),
            (f"{BOB}, {CAROL}", True, "c-4", 60_000),
        ],
        start=1,
    ):
        raw = _photos_message(size, photos=4, to=to, seed=seed)
        prepared = submission.prepare_submission(raw, sender=ALICE)
        _commit(world, prepared, client_id=client_id, save_to_sent=save)
    with session_scope(world.factory) as session:
        for role in (SpecialFolder.INBOX, SpecialFolder.DRAFTS):
            delivery.deliver(
                session,
                _mailbox(session, ALICE),
                _photos_message(800_000, photos=3, seed=9),
                folder_role=role,
                hooks=False,
            )


def test_the_rows_of_the_same_sends_are_the_rows_the_bound_inserts_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two databases, the same sends: one stores every blob bound (the threshold out of reach is
    today's code path, byte for byte) and one stores the large ones with blob I/O. Every row is
    the same: ids, change numbers, sizes, flags, the digest of every blob. The one difference
    this change makes is the outbound row of a send with no remote recipient: ``b""``, in both."""
    blobio = _blobio()
    shots = {}
    for name, threshold in (("bound", 10**12), ("incremental", LARGE)):
        url = f"sqlite+pysqlite:///{tmp_path / (name + '.db')}"
        engine = create_db_engine(url)
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            create_user(session, ALICE, "pw", display_name="Alice")
            create_user(session, BOB, "pw", display_name="Bob")
        monkeypatch.setattr(blobio, "LARGE_BLOB_BYTES", threshold)
        with _statements(engine) as seen:
            _sends(World(engine, factory, factory, engine))
        shots[name] = _everything(factory)
        zeroblobs = sum("zeroblob(" in statement for statement, _ in seen)
        assert (zeroblobs == 0) == (name == "bound"), (name, zeroblobs)
        with engine.connect() as connection:  # (a blob written in pieces leaves a sound file)
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
        engine.dispose()
    assert shots["incremental"] == shots["bound"]
    sent = list(shots["incremental"]["outbound_message"])
    assert len(sent) == 4
    local_only = [row for row in sent if dict(row)["envelope_to"] == "[]"]
    assert len(local_only) == 1
    assert dict(local_only[0])["mime_blob"] == ("blob", 0, hashlib.sha256(b"").hexdigest())


# --------------------------------------------------------------------------- #
# 7. The outbound row of a send with no remote recipient
# --------------------------------------------------------------------------- #


def test_a_send_with_no_remote_recipient_keeps_a_record_and_no_copy(world: World) -> None:
    """The row stays (it is the ClientId record) but holds no second copy of the message; the
    recipient's copy and the Sent copy are whole."""
    raw = _photos_message(3 * MiB, to=BOB)
    prepared = submission.prepare_submission(raw, sender=ALICE)
    row_id = _commit(world, prepared, client_id="c-1")

    state, envelope_to, stored = _outbound(world, row_id)
    assert (state, envelope_to, stored) == (OutboundState.SENT, "[]", b"")
    with session_scope(world.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None and row.client_id == "c-1"
        assert (row.envelope_from, row.attempts) == (ALICE, 0)
        (inbox,) = _items(session, BOB, SpecialFolder.INBOX)
        (sent,) = _items(session, ALICE, SpecialFolder.SENT)
        assert inbox.mime_blob == sent.mime_blob == prepared.wire_mime
        assert len(sent.attachments) == len(inbox.attachments) == 8
        assert [a.content for a in sent.attachments] == [a.content for a in inbox.attachments]


def _relay_source(world: World, row_id: int, *, extra: int = 0) -> BlobSource | StoredSource:
    """The reader the relay makes of the row ``row_id`` (``OutboundRelay._source``): a row in the
    blob store's form is its header block and the pieces of its body; a row of the previous
    release's form the pieces of its old column. ``extra`` makes the length it was measured at
    longer than the row's, as a message that changed since the queue was read."""
    with session_scope(world.factory) as session:
        head, body_id, mime_len = session.execute(
            select(
                OutboundMessage.mime_head, OutboundMessage.body_id, OutboundMessage.mime_len
            ).where(OutboundMessage.id == row_id)
        ).one()
        size = session.scalar(
            select(OutboundMessage.mime_blob.size_sql()).where(OutboundMessage.id == row_id)
        )
    assert size is not None
    if head is None:
        return BlobSource(world.engine, row_id, size + extra)
    return StoredSource(world.engine, bytes(head), body_id, mime_len - len(head) + extra)


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_send_with_a_remote_recipient_keeps_its_copy_for_the_relay(
    world: World, form: str
) -> None:
    """The relay reads the row, in pieces, when it gets to it: what was written with blob I/O is
    what its pieces give back. (The row in the blob store's form, and the same row in
    the form of the previous release, which the relay reads from its old column.)"""
    raw = _photos_message(3 * MiB, to=f"{BOB}, {CAROL}")
    prepared = submission.prepare_submission(raw, sender=ALICE)
    row_id = _commit(world, prepared, client_id="c-1")
    if form == "legacy":
        to_legacy(world.factory)
    with session_scope(world.factory) as session:
        length = session.scalar(
            select(OutboundMessage.mime_blob.size_sql()).where(OutboundMessage.id == row_id)
        )
    assert length is not None and length == len(prepared.wire_mime)
    source = _relay_source(world, row_id)
    assert isinstance(source, StoredSource) == (form == "new")
    assert b"".join(source.pieces()) == prepared.wire_mime


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
@pytest.mark.parametrize("size", [40_000, 600_000], ids=["small", "large"])
async def test_a_clientid_retry_of_a_send_with_no_remote_recipient_still_answers_118(
    world: World, eas: TestClient, size: int
) -> None:
    """The iPhone's retry of a send it never heard an answer to: the record is the row, whose
    copy of the message is ``b""`` from the start; the retry is told MessagePreviouslySent and
    stores nothing."""
    phone = EasClient(eas, username=ALICE, password="pw")
    raw = _photos_message(size, photos=3, to=BOB)
    assert await phone.send_mail(raw, client_id="retry-1") is None
    with session_scope(world.factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert (row.state, row.envelope_to, row.mime_blob) == (OutboundState.SENT, "[]", b"")

    again = await phone.send_mail(raw, client_id="retry-1")

    assert again is not None
    status = again.find("Status")
    assert status is not None and status.text == "118"
    with session_scope(world.factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1
        (inbox,) = _items(session, BOB, SpecialFolder.INBOX)
        (sent,) = _items(session, ALICE, SpecialFolder.SENT)
        assert inbox.mime_blob == sent.mime_blob == raw
        assert len(sent.attachments) == 3


def _draft_send(
    world: World, raw: bytes, recipients: list[str], *, blind: list[str] | None = None
) -> tuple[bytes, list[Any]]:
    """``outgoing.complete_send`` of ``raw`` from Alice's mailbox with a Sent copy in her Sent
    Items, in a transaction of its own; the outbound row's copy, and the Sent copy's rows."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, ALICE)
        draft = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.DRAFTS),
            subject="draft",
            recipients=[
                Recipient(recipient_type=RecipientType.BCC, email_address=a, display_name="B")
                for a in blind or []
            ],
        )
        outbound, copy = outgoing.complete_send(
            session,
            mailbox,
            draft,
            outgoing.PreparedSend(raw=raw, recipients=recipients, meeting=False),
            save_copy=True,
            copy_mailbox=mailbox,
            saved_folder=None,
            config=None,
        )
        assert outbound is not None and copy is not None
        kept = outbound.mime_blob
        return kept, [
            (int(r.recipient_type), r.email_address, r.display_name) for r in copy.recipients
        ]


@pytest.mark.parametrize("remote", [False, True], ids=["local only", "remote"])
def test_complete_send_files_the_sent_copy_from_the_wire_bytes_not_from_the_row(
    world: World, remote: bool
) -> None:
    """The inline send of a stored draft (UpdateItem's sending dispositions): the row of a send
    with no remote recipient is empty, so the Sent copy cannot be made from it."""
    raw = _photos_message(2 * MiB, to=CAROL if remote else BOB)
    expected = submission.prepare_submission(raw, sender=ALICE).wire_mime

    kept, copy_rows = _draft_send(world, raw, [CAROL] if remote else [BOB], blind=[DAN])

    assert kept == (expected if remote else b"")
    assert (int(RecipientType.BCC), DAN, "B") in copy_rows
    with session_scope(world.factory) as session:
        (sent,) = _items(session, ALICE, SpecialFolder.SENT)
        assert sent.mime_blob == expected
        assert len(sent.attachments) == 8
        assert sent.is_read


# --------------------------------------------------------------------------- #
# 8. A savepoint, and a connection that cannot do blob I/O
# --------------------------------------------------------------------------- #


def test_a_large_row_written_in_a_savepoint_that_is_rolled_back_leaves_nothing(
    world: World,
) -> None:
    """The bytes are written in the transaction the INSERT is in, so a savepoint that is rolled
    back (a delivery hook that fails) takes them with it, and the transaction goes on."""
    first = random.Random(1).randbytes(2 * LARGE)
    second = random.Random(2).randbytes(3 * LARGE + 5)
    with session_scope(world.factory) as session:
        inbox = _folder(session, ALICE, SpecialFolder.INBOX)
        savepoint = session.begin_nested()
        create_item(session, folder=inbox, subject="gone", mime_blob=first)
        savepoint.rollback()
        create_item(
            session,
            folder=inbox,
            subject="kept",
            mime_blob=second,
            attachments=[Attachment(name="a", content=first, size=len(first))],
        )
    with session_scope(world.factory) as session:
        (item,) = _items(session, ALICE, SpecialFolder.INBOX)
        assert item.subject == "kept" and item.mime_blob == second
        assert [a.content for a in item.attachments] == [first]


def test_a_flush_that_fails_gives_the_page_cache_back_and_leaves_no_row(world: World) -> None:
    """The connection's page cache is cut while a large blob is INSERTed and written: when the
    INSERT fails (here, two property rows of one key) it is put back all the same, and the
    transaction that rolls back takes the rows."""
    data = random.Random(1).randbytes(2 * LARGE)
    with world.factory() as session:
        driver = session.connection().connection.driver_connection
        assert driver is not None
        before = driver.execute("PRAGMA cache_size").fetchone()[0]
        with pytest.raises(IntegrityError):
            create_item(
                session,
                folder=_folder(session, ALICE, SpecialFolder.INBOX),
                subject="s",
                mime_blob=data,
                properties=[
                    ItemProperty(prop_key="k", prop_type=1),
                    ItemProperty(prop_key="k", prop_type=1),
                ],
            )
        assert driver.execute("PRAGMA cache_size").fetchone()[0] == before
        session.rollback()
    with session_scope(world.factory) as session:
        assert _items(session, ALICE, SpecialFolder.INBOX) == []


def test_without_blob_io_the_bytes_are_bound_as_they_always_were(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database whose driver has no incremental blob I/O (not pysqlite, or a Python without
    ``Connection.blobopen``) stores every blob bound, and reads back the same."""
    blobio = _blobio()
    monkeypatch.setattr(blobio, "blob_connection", lambda _session: None)
    raw = _photos_message(1 * MiB, photos=2)
    reading = delivery.prepare_delivery(raw)
    with session_scope(world.factory) as session, _statements(world.engine) as seen:
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=raw,
            attachments=_rows_of(reading.parsed),
        )
        item_id = item.id
    assert not any("zeroblob" in statement for statement, _ in seen)
    with session_scope(world.factory) as session:
        stored = session.get(Item, item_id)
        assert stored is not None and stored.mime_blob == raw
        assert [a.content for a in stored.attachments] == [
            a.content for a in reading.parsed.attachments
        ]


# --------------------------------------------------------------------------- #
# 9. What reads a message after it is stored, inside the same transaction
# --------------------------------------------------------------------------- #


def _blob_selects(seen: list[tuple[str, Any]]) -> list[str]:
    """The statements that read a stored message or a file back from the database: a SELECT of a
    body or a file in the store (``blob_data``), or of an old column (``item.mime_blob``,
    ``attachment.content``: the ORM's load of the deferred attribute of a row of the previous
    release's form). The header block in the row (``item.mime_head``) is not a read of the message
    that matters here: it is a row's own column and no larger than 256 KiB."""
    return [
        statement
        for statement, _ in seen
        if statement.lstrip().upper().startswith("SELECT")
        and (
            "blob_data" in statement
            or "item.mime_blob" in statement
            or "attachment.content" in statement
        )
    ]


def test_the_rows_hold_the_bytes_the_delivery_lends_them_and_let_go_at_the_blocks_end(
    world: World,
) -> None:
    """``store_delivery`` puts the bytes it still holds back on the rows it made, for the inbox
    rules to read (a forward composes the stored message, a copy action copies it), and takes them
    away again: the rules read no more from the database than they ever did, and the rows do not
    keep the message."""
    raw = _photos_message(2 * MiB, photos=4)
    reading = delivery.prepare_delivery(raw)
    files = [a.content for a in reading.parsed.attachments]
    with session_scope(world.factory) as session:
        rows = _rows_of(reading.parsed)
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=raw,
            attachments=rows,
        )
        assert not Item.mime_blob.held(item)
        with _statements(world.engine) as seen:
            with holding(item, raw, list(zip(rows, files, strict=True))):
                assert item.mime_blob is raw
                assert [a.content for a in rows] == files
                assert all(a.content is f for a, f in zip(rows, files, strict=True))
            assert _blob_selects(seen) == []
        assert not Item.mime_blob.held(item)
        assert not any(Attachment.content.held(a) for a in rows)
        assert item.mime_blob == raw  # (and loads again when something asks)


def test_a_message_that_goes_while_its_bytes_are_lent_does_no_harm(world: World) -> None:
    """A rule may move the message on or delete it while the rules run: the block ends all the
    same, and a row that is gone is not asked to let go of anything."""
    raw = _photos_message(1 * MiB, photos=2)
    reading = delivery.prepare_delivery(raw)
    with session_scope(world.factory) as session:
        rows = _rows_of(reading.parsed)
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=raw,
            attachments=rows,
        )
        files = [(r, a.content) for r, a in zip(rows, reading.parsed.attachments, strict=True)]
        with holding(item, raw, files):
            delete_item(session, item)
        assert _items(session, ALICE, SpecialFolder.INBOX) == []


def test_a_small_message_is_left_as_it_is_by_a_lend(world: World) -> None:
    raw = _photos_message(100 * KiB, photos=2)
    reading = delivery.prepare_delivery(raw)
    with session_scope(world.factory) as session:
        rows = _rows_of(reading.parsed)
        item = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.INBOX),
            subject="s",
            mime_blob=raw,
            attachments=rows,
        )
        files = [(r, a.content) for r, a in zip(rows, reading.parsed.attachments, strict=True)]
        with holding(item, raw, files):
            pass
        assert Item.mime_blob.held(item) and item.mime_blob is raw
        assert all(Attachment.content.held(a) for a in rows)


def _forwarding_rule(session: Session, actions: list[dict[str, object]]) -> None:
    session.add(
        InboxRule(
            mailbox_id=_mailbox(session, ALICE).id,
            rule_id=uuid4().hex,
            display_name="rule",
            priority=0,
            is_enabled=True,
            is_stop=False,
            conditions_json=json.dumps(
                {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
            ),
            actions_json=json.dumps(actions),
        )
    )
    session.flush()


@pytest.mark.parametrize("action", ["forward", "copy"])
def test_an_inbox_rule_acts_on_a_large_message_from_the_bytes_the_delivery_holds(
    world: World, action: str
) -> None:
    """The one reader of a stored message inside its delivery's transaction: a rule that forwards
    it (composed from the stored MIME and its files) or copies it into a folder. It gets the same
    answer as ever, and nothing is read back from the database for it. (A forward is composed after
    the delivery commits now, by the caller of the delivery from the bytes it
    holds: the statements watched are those of the delivery AND of that composing step.)"""
    raw = _photos_message(2 * MiB, photos=4, to=ALICE, sender="dave@remote.example", seed=5)
    reading = delivery.prepare_delivery(raw)
    files = [a.content for a in reading.parsed.attachments]
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, ALICE)
        if action == "forward":
            _forwarding_rule(session, [{"forward": [CAROL]}])
        else:
            keep = Folder(
                mailbox_id=mailbox.id,
                fid=900,
                parent_fid=_folder(session, ALICE, SpecialFolder.INBOX).parent_fid,
                display_name="Kept",
                created_cn=1,
                change_number=1,
            )
            session.add(keep)
            session.flush()
            _forwarding_rule(session, [{"copy": keep.fid}])

    from pyexchangeserver.pendingsend import compose_pending_sends

    with _statements(world.engine) as seen:
        with session_scope(world.factory) as session:
            delivery.store_delivery(session, _mailbox(session, ALICE), reading)
        compose_pending_sends(world.factory, session)  # (what a rule forward recorded)

    assert _blob_selects(seen) == [], "the rule read the message back from the database"
    with session_scope(world.factory) as session:
        if action == "forward":
            (outbound,) = session.scalars(select(OutboundMessage)).all()
            assert json.loads(outbound.envelope_to) == [CAROL]
            sent = parse_message(outbound.mime_blob)
            assert sent.subject == "FW: Photos"
            assert [a.content for a in sent.attachments] == files
        else:
            copies = list(session.scalars(select(Item).where(Item.subject == "Photos")))
            assert len(copies) == 2  # the Inbox's and the copy
            for copy in copies:
                assert copy.mime_blob == raw
                assert [
                    a.content for a in sorted(copy.attachments, key=lambda a: a.attach_number)
                ] == files


# --------------------------------------------------------------------------- #
# 10. Reading a stored draft
# --------------------------------------------------------------------------- #


def _old_read_draft_snapshot(session: Session, item: Item) -> outgoing.DraftSnapshot:
    """``read_draft_snapshot`` as it was before the change: every message and file read through the
    ORM's attributes (the accessor's loads, one instance at a time), not by the row reads the
    snapshot makes."""
    owner = session.scalar(
        select(User.primary_address)
        .join(Mailbox, Mailbox.owner_user_id == User.id)
        .where(Mailbox.id == item.mailbox_id)
    )
    assert owner is not None
    folder_role = session.scalar(select(Folder.special_role).where(Folder.id == item.folder_id))
    recipients = session.scalars(
        select(Recipient).where(Recipient.item_id == item.id).order_by(Recipient.id)
    ).all()
    attachments = session.scalars(
        select(Attachment).where(Attachment.item_id == item.id).order_by(Attachment.id)
    ).all()
    properties = session.scalars(
        select(ItemProperty).where(ItemProperty.item_id == item.id).order_by(ItemProperty.id)
    ).all()
    return outgoing.DraftSnapshot(
        item_id=item.id,
        mid=item.mid,
        change_number=item.change_number,
        message_class=item.message_class,
        subject=item.subject,
        body=item.body,
        native_body_type=item.native_body_type,
        mime_blob=item.mime_blob,
        folder_role=folder_role,
        owner_address=owner,
        recipients=tuple(
            outgoing.DraftRecipient(int(r.recipient_type), r.email_address, r.display_name)
            for r in recipients
        ),
        attachments=tuple(
            outgoing.DraftAttachment(
                a.attach_number,
                a.name,
                a.content_type,
                a.content_id,
                a.content_location,
                a.is_inline,
                a.size,
                a.content,
            )
            for a in attachments
        ),
        properties=tuple(outgoing.DraftProperty(p.prop_key, p.value_text) for p in properties),
    )


def _a_draft(world: World, raw: bytes) -> int:
    with session_scope(world.factory) as session:
        item = delivery.deliver(
            session,
            _mailbox(session, ALICE),
            raw,
            folder_role=SpecialFolder.DRAFTS,
            hooks=False,
        )
        return item.id


def test_the_snapshot_of_an_8_mib_draft_is_read_with_sqlite_holding_no_copy(world: World) -> None:
    """The snapshot holds the MIME and the files (1.75 times the message) and SQLite, which used to
    assemble each blob in memory of its own before pysqlite copied it, holds none: the bytes are
    read from the database's pages straight into the snapshot's."""
    raw = _photos_message(8 * MiB, to=f"{BOB}, {CAROL}")
    item_id = _a_draft(world, raw)
    with world.read_factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        session.scalar(select(func.count()).select_from(Attachment))  # the connection is warm

        with measured() as peak:
            snapshot = outgoing.read_draft_snapshot(session, item)

        assert peak.sqlite < 0.1 * len(raw), f"SQLite grew by {peak.sqlite / len(raw):.2f} x"
        files = sum(len(a.content or b"") for a in snapshot.attachments)
        assert peak.python < 1.2 * (len(raw) + files), "Python holds the snapshot, once"
        assert snapshot.mime_blob == raw
        assert files > 0.7 * len(raw)


@pytest.mark.parametrize("session_kind", ["read-only", "write"])
def test_the_snapshot_is_the_snapshot_the_orm_gave(world: World, session_kind: str) -> None:
    """Old and new, on the same drafts: a large MIME with large files, a small one with small
    files, and a draft with no MIME and files that are NULL, empty, and 255 KiB / 256 KiB long."""
    big = _a_draft(world, _photos_message(2 * MiB, photos=4, to=f"{BOB}, {CAROL}"))
    small = _a_draft(world, _photos_message(60 * KiB, photos=2, to=BOB, seed=2))
    with session_scope(world.factory) as session:
        odd = create_item(
            session,
            folder=_folder(session, ALICE, SpecialFolder.DRAFTS),
            subject="odd",
            mime_blob=None,
            body="text",
            recipients=[
                Recipient(recipient_type=RecipientType.TO, email_address=BOB, display_name="Bob")
            ],
            attachments=[
                Attachment(name="null", content=None, size=0),
                Attachment(name="empty", content=b"", size=0),
                Attachment(name="just under", content=b"u" * (LARGE - 1), size=LARGE - 1),
                Attachment(name="exactly", content=b"e" * LARGE, size=LARGE),
                Attachment(name="over", content=b"o" * (LARGE + 1), size=LARGE + 1),
            ],
        )
        odd_id = odd.id
    factory = world.read_factory if session_kind == "read-only" else world.factory
    for item_id in (big, small, odd_id):
        with factory() as session:
            item = session.get(Item, item_id)
            assert item is not None
            expected = _old_read_draft_snapshot(session, item)
            session.expire_all()
            item = session.get(Item, item_id)
            assert item is not None
            assert outgoing.read_draft_snapshot(session, item) == expected


def test_without_blob_io_the_snapshot_is_loaded_through_the_orm_and_is_the_same(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobio = _blobio()
    item_id = _a_draft(world, _photos_message(1 * MiB, photos=3, to=f"{BOB}, {CAROL}"))
    with world.read_factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        expected = _old_read_draft_snapshot(session, item)
        session.expire_all()
        item = session.get(Item, item_id)
        assert item is not None
        monkeypatch.setattr(blobio, "blob_connection", lambda _session: None)
        assert outgoing.read_draft_snapshot(session, item) == expected


def test_a_page_cache_trimmed_for_a_read_is_given_back(world: World) -> None:
    """The reads cut the connection's page cache while they run (a blob read would fill it with
    megabytes nobody reads again) and put it back."""
    item_id = _a_draft(world, _photos_message(2 * MiB, photos=2, to=BOB))
    with world.read_factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        raw = session.connection().connection.driver_connection
        assert raw is not None
        before = raw.execute("PRAGMA cache_size").fetchone()[0]
        outgoing.read_draft_snapshot(session, item)
        assert raw.execute("PRAGMA cache_size").fetchone()[0] == before
        assert before == -2000, "(SQLite's default; the test's premise)"


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_relays_source_reports_a_message_that_is_not_the_length_it_was_as_its_own_error(
    world: World, form: str
) -> None:
    """The relay's reader (``StoredSource``, and ``BlobSource`` for a row of the previous release)
    is made of the helper the snapshot reads with, and keeps its own error."""
    blobio = _blobio()
    raw = _photos_message(600 * KiB, photos=2, to=CAROL)
    prepared = submission.prepare_submission(raw, sender=ALICE)
    row_id = _commit(world, prepared, save_to_sent=False)
    if form == "legacy":
        to_legacy(world.factory)
    assert b"".join(_relay_source(world, row_id).pieces()) == prepared.wire_mime
    source = _relay_source(world, row_id, extra=1)
    assert isinstance(source, StoredSource) == (form == "new")
    with pytest.raises(StoredMessageError, match="bytes, not the") as raised:
        list(source.pieces())
    assert isinstance(raised.value, blobio.StoredBlobError)


def test_the_relays_pieces_and_the_snapshot_read_the_same_bytes(world: World) -> None:
    """One helper reads the blobs of both the relay's pieces (``blobstore.pieces``) and the
    snapshot (``read_blob`` and the row reads): a stored message that changed length since it was
    measured is the same error for both, in the blob store and in an old column."""
    blobio = _blobio()
    raw = _photos_message(1 * MiB, photos=2, to=f"{BOB}, {CAROL}")
    prepared = submission.prepare_submission(raw, sender=ALICE)
    row_id = _commit(world, prepared)
    with session_scope(world.factory) as session:
        head, body_id = session.execute(
            select(OutboundMessage.mime_head, OutboundMessage.body_id).where(
                OutboundMessage.id == row_id
            )
        ).one()
        assert body_id is not None
        size = len(prepared.wire_mime) - len(head)
        assert blobstore.read(session, body_id) == prepared.wire_mime[len(head) :]
        assert OutboundMessage.mime_blob.read_row(session, row_id) == prepared.wire_mime
        with pytest.raises(blobio.StoredBlobError):
            blobstore.read_range(session, body_id, 0, size + 1)
    with pytest.raises(blobio.StoredBlobError):
        list(blobstore.pieces(world.engine, body_id, size + 1))
    to_legacy(world.factory)
    with session_scope(world.factory) as session:
        connection = session.connection().connection.driver_connection
        whole = blobio.read_blob(connection, "outbound_message", "mime_blob", row_id, len(raw))
        assert whole == prepared.wire_mime
        with pytest.raises(blobio.StoredBlobError):
            blobio.read_blob(connection, "outbound_message", "mime_blob", row_id, len(raw) + 1)
