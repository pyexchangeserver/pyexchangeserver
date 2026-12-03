"""The blob store: the one module that writes or reads a blob's rows.

Every message body (the bytes after the header block) and every attachment's content is stored
once, whoever refers to it: a row of ``blob`` (its SHA-256, its size, how many rows refer to it)
and one write-once row of ``blob_data`` (the bytes). ``item``, ``attachment`` and
``outbound_message`` hold references. The counts are kept by triggers in the database
(:mod:`pyexchangeserver.store.blobtriggers`), the references are foreign keys, and this module is
what puts bytes in and takes them out:

* :class:`Blob`, immutable bytes with the SHA-256 taken from them, once, when it is built. Nothing
  else carries a digest: :func:`put` takes bytes or a ``Blob`` and never a hash, because a hash
  that does not match its bytes would serve the wrong bytes for every later message with that hash.
  A writer that has its bytes before its write transaction makes the ``Blob`` there and carries it
  to every row that holds them, so that no flush hashes them under the lock;
  :class:`Mime` is that for a message (cut at its blank line, its body a ``Blob``) and
  :func:`as_stored` hands a row the one that was made of its very bytes;
* :func:`put`, :func:`read`, :func:`read_range` and :func:`pieces`, which move the bytes with blob
  I/O from 256 KiB (:mod:`pyexchangeserver.store.blobio`) and bind below it, and run no statement
  that binds or copies megabytes;
* :func:`split_mime` and :func:`join_mime`, which cut a message into the header block that stays
  in the row and the body that goes to the store, and put it together again byte for byte;
* :func:`reclaim`, which deletes the blobs nothing refers to any more, after the commit that made
  them garbage and in transactions of its own (a count is never trusted: a blob a row refers to is
  skipped and reported). :func:`delete_garbage` is the one deleter, for a batch; :func:`run_reclaim`
  is the one loop around it, which the server's pass (``store/garbage.py``) and ``unshare-blobs``
  both run, with their own bounds;
* :func:`audit`, which holds the database to the invariants below (``pyexchange-admin
  check-blobs``).

The rows' side of it (a message as a header block, a reference and a length; the previous
release's form; the attributes ``Item.mime_blob`` and ``Attachment.content``) is
:mod:`pyexchangeserver.store.accessor`, which calls these and names no table of the bytes.

**The empty case.** There is one representation of nothing, and it depends on what the bytes are.
A message in the new form is its header block (``mime_head``, which may be ``b""``) and its body;
an empty body is no blob, ``mime_body_id`` NULL, and the row says whether it is a message at all
by ``mime_head`` (NULL: no message, or one not yet converted). An attachment's content has no
header block to say so, so its empty content is a blob like any other, the zero-length one that
:func:`put` finds or creates for ``b""``, and ``blob_id`` NULL is "no content" (``None``), as NULL
was in the old column. :func:`put` therefore accepts ``b""``, and a message row never refers to
that blob: the audit reports ``empty_body_blob`` when one does, so the two cannot become three.

**What the audit holds the rows to** (the design's I1 to I6):

* I1, ``refs`` equals the number of rows that refer to the blob (``refs_too_high`` leaks a blob
  until it is recounted, ``refs_too_low`` is the dangerous direction: the foreign keys still
  refuse the delete, a reclaim must never trust the count alone);
* I2, every reference exists (``dangling_reference``); every blob has its one ``blob_data`` row and
  every ``blob_data`` row its blob (``blob_without_data``, ``data_without_blob``); ``size`` is the
  length of the bytes (``size_mismatch``);
* I3, with ``deep``, the SHA-256 of the bytes is the stored one (``hash_mismatch``);
* I4, a message row in the new form (``mime_head`` not NULL) has ``mime_len`` equal to the length
  of its head and of its body (``mime_len_mismatch``); a row with a body or a length and no head
  is neither form (``body_without_head``);
* I5, the twelve triggers are the ones that were created (``trigger_missing``,
  ``trigger_changed``): without them nothing keeps a count, or dates the garbage;
* I6, the blobs nothing refers to are garbage awaiting a reclaim: counted, with their bytes, and
  not a violation.

A report names counts and ids, never bytes: it is what ``check-blobs`` prints.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, overload

from sqlalchemy import Connection, Engine, LargeBinary, delete, func, insert, select, text
from sqlalchemy.orm import Session, sessionmaker

from . import blobio
from .blobio import StoredBlobError
from .blobtriggers import REFERENCES, TRIGGERS
from .database import session_scope
from .models import Blob as BlobRow
from .models import BlobData

#: The longest header block that is kept in the row (the product's own limit on a header block,
#: ``content.headerguard.DEFAULT_MAX_HEADER_BYTES``; a test pins the two together). A message whose
#: block is longer, or has no blank line in that much, is stored with an empty head and its whole
#: self as the body: whoever needs its headers reads them from the start of the body.
HEAD_MAX_BYTES: Final = 256 * 1024

#: How many ids a finding of the audit lists (its count is always the whole number).
MAX_IDS: Final = 20


class BlobStoreError(Exception):
    """The store was asked for something it must not do."""


class BlobIdentityError(BlobStoreError):
    """A blob with this SHA-256 is stored with another size: either two byte strings share a hash
    (not in this universe) or the stored row is wrong. The store never overwrites it, and never
    returns it as the blob of these bytes."""


# --------------------------------------------------------------------------- #
# The bytes and their hash
# --------------------------------------------------------------------------- #


class Blob:
    """Bytes that cannot change, and the SHA-256 taken from them when it is built.

    ``bytes``, or a read-only view of ``bytes`` (the body :func:`split_mime` cuts out of a message,
    which is not copied). A ``bytearray``, or any view of a mutable buffer, is refused
    (``TypeError``): hashed and then kept, it could change under its hash, and the hash is what
    every later message with these bytes is found by. A caller that holds one makes the ``bytes``
    itself, and so sees the copy.
    """

    __slots__ = ("_data", "sha256")

    _data: bytes | memoryview
    #: The 32 bytes of the SHA-256 of the data.
    sha256: bytes

    def __init__(self, data: bytes | memoryview) -> None:
        if isinstance(data, memoryview):
            immutable = (
                data.readonly
                and isinstance(data.obj, bytes)
                and data.ndim == 1
                and data.format == "B"
                and data.c_contiguous
            )
            if not immutable:
                raise TypeError(
                    "a Blob is built from bytes or a read-only view of bytes, not a view of "
                    f"{type(data.obj).__name__}; make the bytes first"
                )
        elif not isinstance(data, bytes):
            raise TypeError(f"a Blob is built from bytes, not {type(data).__name__}")
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "sha256", hashlib.sha256(data).digest())

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a Blob is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Blob is immutable")

    @property
    def size(self) -> int:
        return len(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def view(self) -> memoryview:
        """The bytes as a read-only view: no copy."""
        return memoryview(self._data)

    def tobytes(self) -> bytes:
        """The bytes: the very object the blob was built from, unless that was a view."""
        data = self._data
        return data if isinstance(data, bytes) else bytes(data)

    def is_of(self, data: bytes | memoryview) -> bool:
        """Whether ``data`` is the bytes this blob was built from: the very object (the answer a
        writer that carries a blob gets at once, with nothing compared), else the same bytes (one
        comparison, not a hash). A writer that carries a blob for a row checks this, and hashes
        the row's bytes itself when it is not: a digest never goes with other bytes than its own."""
        own = self._data
        if own is data:
            return True
        if isinstance(data, bytes) and isinstance(own, memoryview) and own.obj is data:
            return own.nbytes == len(data)
        return len(own) == len(data) and own == data

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Blob) and self.sha256 == other.sha256 and self.size == other.size

    def __hash__(self) -> int:
        return hash((self.sha256, self.size))

    # (a value that cannot change is its own copy: a reading that is copied -- a test checks that
    # storing it left it as it was -- shares its blobs, which are not copied, let alone rebuilt)
    def __copy__(self) -> Blob:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Blob:
        return self

    def __repr__(self) -> str:  # (never the bytes: they are a message)
        return f"Blob(sha256={self.sha256.hex()[:12]}.., size={self.size})"


# --------------------------------------------------------------------------- #
# A message in two parts
# --------------------------------------------------------------------------- #

#: The first empty line: a line end straight after a line end (LF or CRLF), or one at the very
#: start. The same blank line dkimpy finds (``smtp.outstream.BLANK_LINE``): a lone CR is not a line
#: end, so a bare LF followed by a CRLF is a blank line and ``\r\r`` is not.
_BLANK_LINE: Final = re.compile(rb"(?:\A|\n)\r?\n")


def split_mime(raw: bytes | memoryview) -> tuple[bytes, memoryview]:
    """``raw`` as ``(head, body)``: the header block through its first blank line, and the rest.

    The head is kept in the row, the body goes to the store. When the blank line ends within
    :data:`HEAD_MAX_BYTES` the head is everything up to and including it, whichever way the lines
    end (CRLF, LF, or a mix); otherwise (no blank line in that much, a message with no body at all,
    or an empty one) the head is ``b""`` and the body is the whole message. Any split is lossless:
    :func:`join_mime` of the pair is ``raw``, byte for byte; the rule only decides who can read the
    headers without reading the body.

    The body is a view of ``raw``, not a copy (``Blob(body)`` hashes it as it is). It is empty for
    a message that is only a header block, and an empty body is stored as no blob at all.
    """
    view = memoryview(raw)
    found = _BLANK_LINE.search(raw, 0, HEAD_MAX_BYTES)
    cut = 0 if found is None else found.end()
    return bytes(view[:cut]), view[cut:]


def join_mime(head: bytes | memoryview, body: bytes | memoryview) -> bytes:
    """The message ``head`` and ``body`` were cut from: the inverse of :func:`split_mime`."""
    if not len(body):
        return bytes(head)
    if not len(head):
        return bytes(body)
    return b"".join((head, body))


class Mime:
    """A message cut at its blank line, with its body hashed: what a writer that has the message
    before its write transaction makes there, once, and carries to every row that holds it.

    The accessor stores a message by cutting it (:func:`split_mime`), hashing the body and finding
    or creating the blob, in the session's flush, which is inside the write transaction: the
    hashing of 61 MiB is about 0.1 s of the lock for every row that holds the message (562 MB/s, as
    the design measured it), and an EAS send has three. ``item.mime_blob = Mime(raw)`` hands the
    flush the cut and the hash it would have
    made, and the flush puts the body without hashing it again (:func:`put` takes a :class:`Blob`
    as it is). The attribute's contract for every other caller is the one it had: ``item.mime_blob =
    raw`` is cut and hashed by the flush, and either way a read gives back ``raw`` byte for byte.

    ``raw`` is the message, kept as the bytes it was made from (no copy), ``head`` its header block
    through the blank line (up to :data:`HEAD_MAX_BYTES`, else empty and the whole message is the
    body) and ``body`` a :class:`Blob` of the rest, or None for a message that is only a header
    block (an empty body is no blob). Like a :class:`Blob` it cannot change, and it is built of
    ``raw`` and nothing else: a digest does not travel apart from the bytes it was taken from.
    """

    __slots__ = ("body", "head", "raw")

    raw: bytes
    head: bytes
    body: Blob | None

    def __init__(self, raw: bytes) -> None:
        if not isinstance(raw, bytes):
            raise TypeError(f"a Mime is built from bytes, not {type(raw).__name__}")
        head, rest = split_mime(raw)
        object.__setattr__(self, "raw", raw)
        object.__setattr__(self, "head", head)
        object.__setattr__(self, "body", Blob(rest) if len(rest) else None)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a Mime is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Mime is immutable")

    def __copy__(self) -> Mime:  # (as a Blob's: the copy of what cannot change is the value)
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Mime:
        return self

    def __len__(self) -> int:
        return len(self.raw)

    def is_of(self, raw: bytes) -> bool:
        """Whether ``raw`` is the message this was built from: the very object, else equal bytes
        (see :meth:`Blob.is_of`)."""
        return self.raw is raw or (isinstance(raw, bytes) and self.raw == raw)

    def __repr__(self) -> str:  # (never the bytes: they are a message)
        return f"Mime(head={len(self.head)}, body={self.body!r})"


@overload
def as_stored(raw: bytes, mime: Mime | None) -> bytes | Mime: ...
@overload
def as_stored(raw: None, mime: Mime | None) -> None: ...
def as_stored(raw: bytes | None, mime: Mime | None) -> bytes | Mime | None:
    """``raw`` as a row is to be given it: ``mime``, the message cut and hashed before the
    transaction, if the caller has one and it was made of these very bytes, else the bytes (which
    the flush cuts and hashes, as it always did). A ``Mime`` made of other bytes is never used: it
    is the bytes that are stored, and what is stored is what the row says. ``None`` (no message) is
    ``None``."""
    return mime if raw is not None and mime is not None and mime.is_of(raw) else raw


# --------------------------------------------------------------------------- #
# Putting bytes in and taking them out
# --------------------------------------------------------------------------- #


def put(session: Session, data: bytes | memoryview | Blob) -> int:
    """The id of the blob that holds ``data``: found by its SHA-256, or created.

    In the caller's transaction, which must be the write transaction (``BEGIN IMMEDIATE`` serialises
    the writers, so two finds of one new hash cannot both create it). A blob that is found is used
    as it is, garbage (``refs = 0``) included: nothing is rewritten, the reference that follows
    counts it again. A blob found under this hash with another size is not this data: it raises
    :class:`BlobIdentityError`, and writes nothing.

    A new blob's bytes go in by blob I/O from :data:`blobio.LARGE_BLOB_BYTES`, an INSERT of
    ``zeroblob(N)`` and the pieces written into the row (SQLite holds none of them, and the
    statement binds an integer); below it, in a bound INSERT. A database that is not SQLite through
    pysqlite binds every size. ``data`` is read, never changed, and not kept.
    """
    blob = data if isinstance(data, Blob) else Blob(data)
    connection = session.connection()
    found = connection.execute(
        select(BlobRow.id, BlobRow.size).where(BlobRow.sha256 == blob.sha256)
    ).first()
    if found is not None:
        if found.size != blob.size:
            raise BlobIdentityError(
                f"blob {found.id} has this SHA-256 and is stored as {found.size} bytes, not the "
                f"{blob.size} of this data"
            )
        return int(found.id)
    key = connection.execute(
        insert(BlobRow).values(sha256=blob.sha256, size=blob.size, refs=0)
    ).inserted_primary_key
    assert key is not None, "an INSERT into blob gives back its id"
    blob_id = int(key[0])
    driver = blobio.blob_connection(session) if blobio.is_large(blob.size) else None
    if driver is None:
        connection.execute(insert(BlobData).values(blob_id=blob_id, data=blob.tobytes()))
        return blob_id
    with blobio.lean_page_cache(driver):
        connection.execute(
            insert(BlobData).values(
                blob_id=blob_id, data=func.zeroblob(blob.size, type_=LargeBinary)
            )
        )
        blobio.write_blob(driver, "blob_data", "data", blob_id, blob.view())
    return blob_id


def _gone(blob_id: int, error: sqlite3.OperationalError) -> StoredBlobError | None:
    """``error`` as the blob having gone, when that is what it says (a row freed between the read
    of its size and the read of its bytes); ``None`` for any other failure."""
    if str(error).startswith("no such rowid"):
        return StoredBlobError(f"blob {blob_id} is gone")
    return None


def read(session: Session, blob_id: int) -> bytes:
    """The bytes of blob ``blob_id``, in the session's transaction.

    By blob I/O from :data:`blobio.LARGE_BLOB_BYTES`: straight from the database's pages into the
    one ``bytes`` returned, with nothing else of its size in Python or in SQLite. A blob that is
    not there, or whose bytes are not its size, is :class:`~pyexchangeserver.store.blobio.
    StoredBlobError`, as a blob freed between two reads is.
    """
    connection = session.connection()
    size = connection.execute(select(BlobRow.size).where(BlobRow.id == blob_id)).scalar()
    if size is None:
        raise StoredBlobError(f"blob {blob_id} is gone")
    driver = blobio.blob_connection(session) if blobio.is_large(size) else None
    if driver is not None:
        try:
            return blobio.read_blob(driver, "blob_data", "data", blob_id, size)
        except sqlite3.OperationalError as error:
            raise _gone(blob_id, error) or error from error
    data = connection.execute(select(BlobData.data).where(BlobData.blob_id == blob_id)).scalar()
    if data is None:
        raise StoredBlobError(f"blob {blob_id} has no bytes")
    if len(data) != size:
        raise StoredBlobError(f"blob {blob_id} holds {len(data)} bytes, not the {size} it says")
    return bytes(data)


def read_range(session: Session, blob_id: int, start: int, want: int) -> bytes:
    """``want`` bytes of blob ``blob_id`` from ``start``, in the session's transaction: a piece of
    the blob without the rest of it (one blob handle for the read when it is large; a short blob is
    read and cut). A range past the end of the blob, or a blob that is gone, is
    :class:`~pyexchangeserver.store.blobio.StoredBlobError`."""
    connection = session.connection()
    size = connection.execute(select(BlobRow.size).where(BlobRow.id == blob_id)).scalar()
    if size is None:
        raise StoredBlobError(f"blob {blob_id} is gone")
    if start < 0 or want < 0 or start + want > size:
        raise StoredBlobError(f"blob {blob_id} is {size} bytes, not {start + want}")
    if want == 0:
        return b""  # (SQLite's substr of an empty blob is NULL, not an empty blob)
    driver = blobio.blob_connection(session) if blobio.is_large(size) else None
    if driver is not None:
        try:
            return blobio.read_blob_piece(driver, "blob_data", "data", blob_id, size, start, want)
        except sqlite3.OperationalError as error:
            raise _gone(blob_id, error) or error from error
    data = connection.execute(
        select(func.substr(BlobData.data, start + 1, want)).where(BlobData.blob_id == blob_id)
    ).scalar()
    if data is None:
        raise StoredBlobError(f"blob {blob_id} has no bytes")
    return bytes(data)


def read_prefix(session: Session, blob_id: int, size: int) -> bytes:
    """The first ``size`` bytes of blob ``blob_id`` (all of it when it is shorter): what a reader
    that looks at the start of a body wants, without the rest of a large one."""
    connection = session.connection()
    stored = connection.execute(select(BlobRow.size).where(BlobRow.id == blob_id)).scalar()
    if stored is None:
        raise StoredBlobError(f"blob {blob_id} is gone")
    return read_range(session, blob_id, 0, min(max(size, 0), stored))


def pieces(
    engine: Engine, blob_id: int, size: int, piece: int = blobio.PIECE_BYTES
) -> Generator[bytes]:
    """The bytes of blob ``blob_id`` (``size`` bytes when the caller measured it), ``piece`` bytes
    at a time: the relay's reader.

    Each piece is read through a blob handle of its own, opened and closed around that one read, on
    a connection of ``engine`` whose page cache is cut for the length of the read. The handle is
    what holds a read transaction, so no snapshot outlives a piece and a checkpoint can finish
    while the far end takes its time. A blob that is no longer ``size`` bytes, or has gone, is
    :class:`~pyexchangeserver.store.blobio.StoredBlobError`. The connection goes back to the pool
    when the generator ends or is closed.

    **The price of a handle for each piece**: a handle walks the chain of overflow pages from the
    start of the blob to its piece, so the whole read costs the square of the number of pieces.
    Measured at 45 MiB: 256 KiB pieces 1.6 s, 512 KiB 1.0 s, 1 MiB 0.38 s, 2 MiB 0.19 s, 4 MiB
    0.11 s, and one handle held open for the whole read 0.02 s. The caller chooses the piece for
    what it can hold in memory (the relay reads 512 KiB:
    :data:`~pyexchangeserver.smtp.outstream.RELAY_PIECE_BYTES`, which holds a pass under the eighth
    of a message the tests ask of it); a caller that waits for nobody between two pieces (a hash,
    the audit) holds one handle itself.
    """
    connection = engine.raw_connection()
    try:
        driver = connection.driver_connection
        assert isinstance(driver, sqlite3.Connection), "blob I/O needs SQLite through pysqlite"
        with blobio.lean_page_cache(driver):
            offset = 0
            while offset < size:
                want = min(piece, size - offset)
                start, offset = offset, offset + want
                try:
                    yield blobio.read_blob_piece(
                        driver, "blob_data", "data", blob_id, size, start, want
                    )
                except sqlite3.OperationalError as error:
                    raise _gone(blob_id, error) or error from error
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Reclaim: the garbage goes after the commit that made it
# --------------------------------------------------------------------------- #

# A blob whose last reference goes is not deleted by the transaction that drops it: nothing a send,
# an upload, a settle, a delete or an Empty Trash zeroes a message's pages inside its own commit
# (the deleted draft of a send was 107 MiB of ``secure_delete`` under the write lock). The
# blob stays as garbage (``refs = 0``, stamped with the time by the database) and is deleted
# afterwards, in batches, each a write transaction of its own:
#
# * :func:`delete_garbage` deletes ONE batch in the caller's transaction. It is the only place a
#   blob is deleted, and its rules are the item's: every blob is looked at again under the write
#   lock, a count is not trusted, a batch has its bounds (bytes, blobs, time);
# * :func:`run_reclaim` is the loop of batches around it, with the pause between them that lets
#   another writer in, and a way to be stopped at a batch boundary. The server's pass
#   (``store/garbage.py``) and ``pyexchange-admin unshare-blobs`` both run it, each with its bounds
#   and its own way of opening a transaction;
# * :func:`reclaim` is that loop over a session factory.

#: The most bytes one reclaim batch deletes: the write lock is held for the time SQLite takes to
#: free (and, with ``secure_delete``, to overwrite) that many, which a send's commit must not wait
#: for. A single blob larger than this is a batch of its own. Measured on this box (two processors,
#: a load of 7 to 8 from other work): 64 MiB in one blob held the lock 0.30 to 0.51 s (0.27 to 0.30
#: s of it the processor's), 45 MiB 0.22 to 0.31 s; 64 MiB of 256 KiB blobs went in two batches
#: of 0.41 to 0.43 s and 0.10 to 0.14 s (docs/operations.md, The blob store).
RECLAIM_BATCH_BYTES: Final = 64 * 1024 * 1024

#: The most blobs one batch deletes. Each costs a look under the lock, two DELETEs and the foreign
#: keys' look at the three tables that refer to it: about 0.3 ms of processor for a blob of a few
#: KiB, so 200 of them held the lock 0.05 to 0.13 s (and 1,000 would hold it 0.3 to 0.45 s).
RECLAIM_BATCH_BLOBS: Final = 200

#: How long a batch works before it ends with the blob it is on (the clock starts when it has the
#: lock). The commit of what it deleted comes on top, and is bounded by the bytes: 0.15 to 0.25 s
#: for 64 MiB. So a batch holds the lock about half a second at the most when the box gives it a
#: processor (the longest of the runs above: 0.51 s). On a box at a load of 9 on two processors a
#: batch has held it 0.8 to 1.2 s of the clock, most of it waiting for a processor, and a blob
#: cannot be cut in two: a batch of one 64 MiB blob is as long as that blob takes.
RECLAIM_BATCH_SECONDS: Final = 0.25

#: The pause between two batches of a run. SQLite's busy handler sleeps 1, 2, 5, 10, 15, 20, 25, 25,
#: 25, 50, 50 and then 100 ms between two looks at the lock: a writer that waited through a batch
#: has looked at least once by the end of a pause longer than that, and has the lock before the next
#: batch asks for it. (A run that does not pause starves the writer that waits: the lock is free for
#: microseconds, which is not when the writer looks.)
RECLAIM_PAUSE_SECONDS: Final = 0.15


def _referred_sql(blob_id: str) -> str:
    """SQL that says whether a row of any of the three tables refers to the blob ``blob_id`` (an
    expression: ``:id``, ``b.id``): one lookup on the partial index of each reference column. This
    is the one definition of "referred to", for the batch's look under the lock, the state of the
    garbage and the kick; the monitor's copy of it (``pyxops/checks.py``) is pinned to it by a
    test."""
    return " OR ".join(
        f"EXISTS (SELECT 1 FROM {table} WHERE {column} = {blob_id})"
        for table, column, _ in REFERENCES
    )


_REFERRED: Final = text("SELECT " + _referred_sql(":id"))


def _referred(connection: Connection, blob_id: int) -> bool:
    return bool(connection.execute(_REFERRED, {"id": blob_id}).scalar_one())


@contextlib.contextmanager
def _zeroing(connection: Connection) -> Iterator[None]:
    """``secure_delete`` ON for the length of the block, and as it was after. This box's SQLite is
    built with it on; a build that is not would free the pages of a deleted message without
    overwriting them, and "deleted mail is overwritten in the live file within a pass" would be a
    claim about the build. The setting is the connection's, so it is put back: the other writers on
    it do what they always did."""
    previous = int(connection.exec_driver_sql("PRAGMA secure_delete").scalar() or 0)
    if previous != 1:
        connection.exec_driver_sql("PRAGMA secure_delete = ON")
    try:
        yield
    finally:
        if previous != 1:
            connection.exec_driver_sql(f"PRAGMA secure_delete = {'FAST' if previous == 2 else 0}")


@dataclass(frozen=True, slots=True)
class Garbage:
    """What one call of :func:`delete_garbage` did."""

    deleted: int
    bytes: int
    #: Blobs counted at zero that a row refers to (a count that is wrong): left alone.
    skipped: tuple[int, ...]
    #: The last blob looked at: the ``after`` of the next call.
    last_id: int
    more: bool


def delete_garbage(
    session: Session,
    *,
    after: int = 0,
    max_bytes: int,
    max_blobs: int,
    max_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Garbage:
    """Delete blobs that nothing refers to, in the caller's write transaction: from the blob after
    ``after``, at most ``max_blobs`` of them and (but for a first blob larger than that)
    ``max_bytes``, and no more after the blob that makes the batch cross ``max_seconds`` of work
    (the first blob is always done). ``more`` says that blobs are left for a next call, which
    starts after ``last_id``.

    **The one deleter**, whoever asks: a blob goes only if it is counted at zero AND no row of any
    of the three tables refers to it, looked up here, under the lock. A count that is wrong (too
    low) then skips the blob and names it, where the foreign key would have refused the delete with
    an error; nothing a row refers to is ever deleted. ``secure_delete`` zeroes the freed pages
    (asked for here, so it does not depend on how SQLite was built).
    """
    connection = session.connection()
    began = clock()
    rows = connection.execute(
        select(BlobRow.id, BlobRow.size)
        .where(BlobRow.refs == 0, BlobRow.id > after)
        .order_by(BlobRow.id)
        .limit(max_blobs + 1)
    ).all()
    looked = rows[:max_blobs]
    deleted = total = 0
    skipped: list[int] = []
    last = after
    more = len(rows) > max_blobs
    with _zeroing(connection):
        for n, (blob_id, size) in enumerate(looked):
            if deleted and total + size > max_bytes:
                more = True
                break
            last = int(blob_id)
            if _referred(connection, blob_id):
                skipped.append(last)
                continue
            connection.execute(delete(BlobData).where(BlobData.blob_id == blob_id))
            connection.execute(delete(BlobRow).where(BlobRow.id == blob_id, BlobRow.refs == 0))
            deleted += 1
            total += int(size)
            if max_seconds is not None and clock() - began >= max_seconds and n + 1 < len(looked):
                more = True
                break
    return Garbage(deleted, total, tuple(skipped), last, more)


@dataclass(frozen=True, slots=True)
class GarbageState:
    """The garbage there is now: what a reclaim would delete, and what it would skip."""

    #: The blobs counted at zero that no row refers to, and their bytes: what a pass deletes.
    blobs: int
    bytes: int
    #: The blobs counted at zero that a row refers to: the count is wrong. A pass leaves them;
    #: ``repair-blobs`` recounts them.
    skipped: int


_GARBAGE_STATE: Final = text(
    "SELECT COALESCE(SUM(CASE WHEN r THEN 0 ELSE 1 END), 0), "
    "COALESCE(SUM(CASE WHEN r THEN 0 ELSE size END), 0), "
    "COALESCE(SUM(CASE WHEN r THEN 1 ELSE 0 END), 0) "
    f"FROM (SELECT b.size AS size, ({_referred_sql('b.id')}) AS r FROM blob b WHERE b.refs = 0)"
)


def garbage_state(session: Session) -> GarbageState:
    """The garbage there is in the session's snapshot, by the rules of :func:`delete_garbage`.
    Reads only: the pass asks it of the read-only engine, so an idle pass never asks for the write
    lock."""
    blobs, size, skipped = session.connection().execute(_GARBAGE_STATE).one()
    return GarbageState(int(blobs), int(size), int(skipped))


#: How many garbage blobs :func:`reclaimable_bytes` adds up at the most.
_KICK_LOOK: Final = 1000

_RECLAIMABLE_SIZES: Final = text(
    f"SELECT b.size FROM blob b WHERE b.refs = 0 AND NOT ({_referred_sql('b.id')}) "
    "ORDER BY b.id LIMIT :n"
)


def reclaimable_bytes(session: Session, *, up_to: int) -> int:
    """The bytes a reclaim would free, added up in id order until they reach ``up_to`` (or
    :data:`_KICK_LOOK` blobs have been added): a bounded look in the caller's transaction, for the
    commit that asks whether it made enough garbage to hurry the reclaim. The answer is at least
    ``up_to`` when there is that much, and exact when there is less."""
    total = 0
    cursor = session.connection().execute(_RECLAIMABLE_SIZES, {"n": _KICK_LOOK})
    for (size,) in cursor:
        total += int(size)
        if total >= up_to:
            break
    cursor.close()
    return total


@dataclass(frozen=True, slots=True)
class Reclaimed:
    """What a run of :func:`run_reclaim` did."""

    #: The blobs deleted, and their bytes, in this many batches.
    blobs: int
    bytes: int
    batches: int
    #: The blobs that counted no reference and are referred to (the count is wrong, too low): left
    #: alone, never deleted. ``repair-blobs`` recounts them.
    skipped: tuple[int, ...]
    #: The longest a batch held the write lock, in seconds, with its commit (not part of the
    #: comparison: a result is what it deleted).
    held: float = field(default=0.0, compare=False)
    #: The run was ended by its stop or its time, with garbage possibly left.
    unfinished: bool = field(default=False, compare=False)


#: Runs ``work`` in one write transaction, commits, and gives back what it returned with the seconds
#: the lock was held. The caller decides how a transaction is opened and timed.
Transact = Callable[[Callable[[Session], Garbage]], tuple[Garbage, float]]


def run_reclaim(
    transact: Transact,
    *,
    max_bytes: int = RECLAIM_BATCH_BYTES,
    max_blobs: int = RECLAIM_BATCH_BLOBS,
    max_seconds: float | None = None,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    stop: Callable[[], bool] | None = None,
    budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    confirm_empty: bool = True,
) -> Reclaimed:
    """Delete the blobs nothing refers to, a batch (:func:`delete_garbage`) in each transaction
    ``transact`` opens, until none is left.

    * **A pass over the ids**, from the first, batch after batch, each going on from the last blob
      the one before looked at: a blob that is skipped is looked at once. A pass that deleted
      something is followed by one more from the start (``confirm_empty``: the server's; what became
      garbage while it ran is taken, and the run ends with a look that finds none). A run that is
      sure nothing can have become garbage (``unshare-blobs`` runs with the service stopped) stops
      at the first pass.
    * **Between two batches** the run sleeps ``pause`` seconds (not before the first): the lock is
      free for that long, which is how a writer that has waited through a batch gets it
      (:data:`RECLAIM_PAUSE_SECONDS`).
    * **A stop** (``stop()`` is true) or the end of the run's ``budget`` of seconds is looked at
      between batches, after the pause, never inside one: ``unfinished`` says the run was ended by
      them.
    """
    deleted = freed = batches = swept = 0
    skipped: set[int] = set()
    longest = 0.0
    unfinished = False
    started = clock()
    after = 0
    first = True

    def batch(session: Session, *, after: int) -> Garbage:
        return delete_garbage(
            session,
            after=after,
            max_bytes=max_bytes,
            max_blobs=max(1, max_blobs),
            max_seconds=max_seconds,
            clock=clock,
        )

    while True:
        if not first and pause > 0:
            sleep(pause)
        first = False
        if (stop is not None and stop()) or (budget is not None and clock() - started >= budget):
            unfinished = True
            break
        garbage, held = transact(functools.partial(batch, after=after))
        longest = max(longest, held)
        skipped.update(garbage.skipped)
        if garbage.deleted:
            deleted += garbage.deleted
            freed += garbage.bytes
            batches += 1
            swept += garbage.deleted
        if garbage.more:
            after = garbage.last_id
        elif confirm_empty and swept:
            after, swept = 0, 0
        else:
            break
    return Reclaimed(deleted, freed, batches, tuple(sorted(skipped)), longest, unfinished)


def reclaim(
    factory: sessionmaker[Session],
    *,
    max_bytes: int = RECLAIM_BATCH_BYTES,
    max_blobs: int = RECLAIM_BATCH_BLOBS,
    max_seconds: float | None = None,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    stop: Callable[[], bool] | None = None,
    budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    confirm_empty: bool = True,
) -> Reclaimed:
    """Delete the blobs nothing refers to (``refs = 0``) until none is left: :func:`run_reclaim`
    with a write transaction of ``factory`` for each batch (``BEGIN IMMEDIATE``, committed when the
    batch is done). The server's pass calls it (``store/garbage.py``) with the bounds above and a
    pause; with none given it is the exact, quick run the tests and the tools want.

    A blob whose last reference goes stays as garbage and this deletes it afterwards (see the head
    of this section). Each blob is looked at again under the write lock: **the count is not
    trusted** (:func:`delete_garbage`). A garbage blob that a ``put`` found again is referred to by
    the time the transaction of the ``put`` commits (the trigger counts it), and is not garbage: a
    batch that follows leaves it.

    **What can meet a blob that was found and not yet referred to.** ``put`` and a batch serialize
    on the write lock, and the transaction of a ``put`` ends with the reference, so a batch cannot
    meet a blob a ``put`` is about to refer to. The one writer that commits a blob BEFORE the row
    that will refer to it is the backfill (``store-blobs``, a message over its slice size: a stage,
    then a link). A batch between the two deletes the staged blob, as it deletes any blob nothing
    refers to; the link finds it gone and the row is staged again and linked (a large
    row is never converted whole, in one transaction). That is correct and costs that one message
    one more short lock hold, once (``docs/operations.md``, "The blob store", says how often).
    """

    def transact(work: Callable[[Session], Garbage]) -> tuple[Garbage, float]:
        with session_scope(factory) as session:
            session.connection()  # (BEGIN IMMEDIATE: the lock is taken here ...)
            began = clock()
            garbage = work(session)
        return garbage, clock() - began  # (... and let go of at the commit)

    return run_reclaim(
        transact,
        max_bytes=max_bytes,
        max_blobs=max_blobs,
        max_seconds=max_seconds,
        pause=pause,
        sleep=sleep,
        stop=stop,
        budget=budget,
        clock=clock,
        confirm_empty=confirm_empty,
    )


# --------------------------------------------------------------------------- #
# The audit
# --------------------------------------------------------------------------- #

#: Every code a finding can carry (the keys of :data:`_EXPLAIN`).
REFS_TOO_HIGH: Final = "refs_too_high"
REFS_TOO_LOW: Final = "refs_too_low"
DANGLING_REFERENCE: Final = "dangling_reference"
BLOB_WITHOUT_DATA: Final = "blob_without_data"
DATA_WITHOUT_BLOB: Final = "data_without_blob"
SIZE_MISMATCH: Final = "size_mismatch"
HASH_MISMATCH: Final = "hash_mismatch"
MIME_LEN_MISMATCH: Final = "mime_len_mismatch"
BODY_WITHOUT_HEAD: Final = "body_without_head"
EMPTY_BODY_BLOB: Final = "empty_body_blob"
SCHEMA_MISSING: Final = "schema_missing"
TRIGGER_MISSING: Final = "trigger_missing"
TRIGGER_CHANGED: Final = "trigger_changed"

_EXPLAIN: Final = {
    REFS_TOO_HIGH: "a blob counts more references than rows refer to it (a leak: recount)",
    REFS_TOO_LOW: "a blob counts fewer references than rows refer to it (recount before any "
    "reclaim)",
    DANGLING_REFERENCE: "a row refers to a blob that does not exist",
    BLOB_WITHOUT_DATA: "a blob has no bytes",
    DATA_WITHOUT_BLOB: "bytes belong to no blob",
    SIZE_MISMATCH: "a blob's size is not the length of its bytes",
    HASH_MISMATCH: "a blob's bytes are not the ones its SHA-256 is of",
    MIME_LEN_MISMATCH: "a message's mime_len is not the length of its head and body",
    BODY_WITHOUT_HEAD: "a message row has a body or a length and no head",
    EMPTY_BODY_BLOB: "a message's empty body is stored as a blob instead of no blob",
    SCHEMA_MISSING: "the blob store is not in this database (a migration has not run)",
    TRIGGER_MISSING: "a trigger that keeps the counts or the write-once rule is missing",
    TRIGGER_CHANGED: "a trigger is not the one that was created",
}

#: Where messages keep their head, body and length: ``(table, reference column)``.
_MESSAGES: Final = tuple((t, c) for t, c, _ in REFERENCES if t != "attachment")

#: The tables and columns the audit reads, which a migration adds.
_SCHEMA: Final = (
    ("blob", ("id", "sha256", "size", "refs")),
    ("blob_data", ("blob_id", "data")),
    ("item", ("mime_head", "mime_body_id", "mime_len")),
    ("attachment", ("blob_id",)),
    ("outbound_message", ("mime_head", "body_id", "mime_len")),
)

#: The references to a blob, whichever table makes them: ``(blob id)`` for every row that has one.
_REFERENCES_SQL: Final = (
    "SELECT mime_body_id AS blob_id FROM item WHERE mime_body_id IS NOT NULL "
    "UNION ALL SELECT blob_id FROM attachment WHERE blob_id IS NOT NULL "
    "UNION ALL SELECT body_id FROM outbound_message WHERE body_id IS NOT NULL"
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One kind of violation: how many rows it is found in, and the first few of their ids."""

    code: str
    #: Whose ids these are: ``blob``, ``blob_data``, ``item``, ``attachment``, ``outbound_message``
    #: (a row of the table that refers to a blob), or ``schema`` / ``trigger`` (names).
    table: str
    count: int
    ids: tuple[int | str, ...]

    def line(self) -> str:
        shown = ", ".join(str(i) for i in self.ids)
        more = f" and {self.count - len(self.ids)} more" if self.count > len(self.ids) else ""
        return (
            f"VIOLATION {self.code} ({self.table}): {self.count} -- ids {shown}{more}. "
            f"{_EXPLAIN[self.code]}"
        )


@dataclass(frozen=True, slots=True)
class AuditReport:
    """What :func:`audit` found: the violations, and the size of the store.

    Counts and ids only; no byte of a message, no subject, no address.
    """

    deep: bool
    #: Blobs, and the bytes they hold.
    blobs: int
    blob_bytes: int
    #: The rows that refer to a blob, by table.
    references: dict[str, int]
    #: The blobs nothing refers to (I6), and their bytes.
    garbage_blobs: int
    garbage_bytes: int
    #: The blobs whose bytes were hashed again (``deep``).
    rehashed: int
    findings: tuple[Finding, ...]

    @property
    def ok(self) -> bool:
        return not self.findings

    def codes(self) -> set[str]:
        return {finding.code for finding in self.findings}

    def lines(self) -> list[str]:
        """The report as ``check-blobs`` prints it."""
        referred = ", ".join(f"{table} {count:,}" for table, count in self.references.items())
        lines = [
            f"blob store: {self.blobs:,} blobs, {self.blob_bytes:,} bytes; "
            f"rows that refer to a blob: {referred}",
            f"garbage: {self.garbage_blobs:,} blobs, {self.garbage_bytes:,} bytes "
            "(nothing refers to them; a reclaim deletes them)",
        ]
        if self.deep:
            lines.append(f"deep: {self.rehashed:,} blobs hashed again")
        if self.ok:
            lines.append("ok: every count, reference, size and length agrees")
        lines.extend(finding.line() for finding in self.findings)
        return lines


def _squash(sql: str) -> str:
    return " ".join(sql.split())


def _ids(connection: Connection, sql: str, **params: Any) -> tuple[int, tuple[int, ...]]:
    """How many rows ``sql`` (a query of one id column) finds, and the first :data:`MAX_IDS`."""
    ids = [int(i) for i in connection.execute(text(sql + " ORDER BY 1"), params).scalars()]
    return len(ids), tuple(ids[:MAX_IDS])


def _schema_problems(connection: Connection) -> list[str]:
    """The tables and columns of :data:`_SCHEMA` that this database lacks (``table`` or
    ``table.column``)."""
    missing: list[str] = []
    for table, columns in _SCHEMA:
        have = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
        if not have:
            missing.append(table)
        missing.extend(f"{table}.{column}" for column in columns if have and column not in have)
    return missing


def _trigger_problems(connection: Connection) -> tuple[list[str], list[str]]:
    """``(missing, changed)``: the triggers of :data:`TRIGGERS` the database lacks, and those it
    has with other text."""
    have = {
        name: _squash(sql or "")
        for name, sql in connection.execute(
            text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        )
    }
    missing = [t.name for t in TRIGGERS if t.name not in have]
    changed = [t.name for t in TRIGGERS if t.name in have and have[t.name] != _squash(t.sql)]
    return missing, changed


def audit(session: Session, *, deep: bool = False) -> AuditReport:
    """Hold the blob store to its invariants (see the module docstring), reading only.

    Everything is read in the session's one transaction, so the invariants are judged on one
    snapshot. The cost is a ``GROUP BY`` over three indexed columns and a few joins, milliseconds
    at this size; ``deep`` reads every blob in pieces (memory flat) and takes seconds.
    """
    connection = session.connection()
    findings: list[Finding] = []

    def found(code: str, table: str, count: int, ids: tuple[int | str, ...]) -> None:
        if count:
            findings.append(Finding(code, table, count, ids))

    missing = _schema_problems(connection)
    if missing:
        found(SCHEMA_MISSING, "schema", len(missing), tuple(missing[:MAX_IDS]))
        return AuditReport(deep, 0, 0, {}, 0, 0, 0, tuple(findings))

    blobs, blob_bytes = connection.execute(
        text("SELECT count(*), COALESCE(sum(size), 0) FROM blob")
    ).one()
    garbage_blobs, garbage_bytes = connection.execute(
        text("SELECT count(*), COALESCE(sum(size), 0) FROM blob WHERE refs = 0")
    ).one()
    references = {
        table: int(
            connection.execute(
                text(f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL")
            ).scalar_one()
        )
        for table, column, _ in REFERENCES
    }

    # I1: the count of every blob is the number of rows that refer to it
    counted = connection.execute(
        text(
            "SELECT b.id, b.refs, COALESCE(r.n, 0) FROM blob b LEFT JOIN "
            f"(SELECT blob_id, count(*) AS n FROM ({_REFERENCES_SQL}) GROUP BY blob_id) r "
            "ON r.blob_id = b.id WHERE b.refs != COALESCE(r.n, 0) ORDER BY b.id"
        )
    ).all()
    high = [int(row[0]) for row in counted if row[1] > row[2]]
    low = [int(row[0]) for row in counted if row[1] < row[2]]
    found(REFS_TOO_HIGH, "blob", len(high), tuple(high[:MAX_IDS]))
    found(REFS_TOO_LOW, "blob", len(low), tuple(low[:MAX_IDS]))

    # I2: every reference exists; every blob has its bytes and every byte its blob; sizes agree
    for table, column, _ in REFERENCES:
        count, ids = _ids(
            connection,
            f"SELECT t.id FROM {table} t WHERE t.{column} IS NOT NULL "
            f"AND NOT EXISTS (SELECT 1 FROM blob b WHERE b.id = t.{column})",
        )
        found(DANGLING_REFERENCE, table, count, ids)
    count, ids = _ids(
        connection,
        "SELECT b.id FROM blob b "
        "WHERE NOT EXISTS (SELECT 1 FROM blob_data d WHERE d.blob_id = b.id)",
    )
    found(BLOB_WITHOUT_DATA, "blob", count, ids)
    count, ids = _ids(
        connection,
        "SELECT d.blob_id FROM blob_data d "
        "WHERE NOT EXISTS (SELECT 1 FROM blob b WHERE b.id = d.blob_id)",
    )
    found(DATA_WITHOUT_BLOB, "blob_data", count, ids)
    count, ids = _ids(
        connection,
        "SELECT b.id FROM blob b JOIN blob_data d ON d.blob_id = b.id "
        "WHERE b.size != length(d.data)",
    )
    found(SIZE_MISMATCH, "blob", count, ids)

    # I4 and the rows' form: a message in the new form has the length of its two parts
    for table, column in _MESSAGES:
        count, ids = _ids(
            connection,
            f"SELECT t.id FROM {table} t LEFT JOIN blob b ON b.id = t.{column} "
            f"WHERE t.mime_head IS NOT NULL AND (t.{column} IS NULL OR b.id IS NOT NULL) "
            "AND (t.mime_len IS NULL OR t.mime_len != length(t.mime_head) + COALESCE(b.size, 0))",
        )
        found(MIME_LEN_MISMATCH, table, count, ids)
        count, ids = _ids(
            connection,
            f"SELECT t.id FROM {table} t WHERE t.mime_head IS NULL "
            f"AND (t.{column} IS NOT NULL OR t.mime_len IS NOT NULL)",
        )
        found(BODY_WITHOUT_HEAD, table, count, ids)
        count, ids = _ids(
            connection,
            f"SELECT t.id FROM {table} t JOIN blob b ON b.id = t.{column} WHERE b.size = 0",
        )
        found(EMPTY_BODY_BLOB, table, count, ids)

    # I5: the triggers
    lacking, changed = _trigger_problems(connection)
    found(TRIGGER_MISSING, "trigger", len(lacking), tuple(lacking))
    found(TRIGGER_CHANGED, "trigger", len(changed), tuple(changed))

    # I3: the bytes are the ones the hash is of
    rehashed = 0
    if deep:
        rehashed, bad = _rehash(session)
        found(HASH_MISMATCH, "blob", len(bad), tuple(bad[:MAX_IDS]))

    return AuditReport(
        deep=deep,
        blobs=int(blobs),
        blob_bytes=int(blob_bytes),
        references=references,
        garbage_blobs=int(garbage_blobs),
        garbage_bytes=int(garbage_bytes),
        rehashed=rehashed,
        findings=tuple(findings),
    )


#: How many blobs :func:`_rehash` lists at a time.
_REHASH_BATCH: Final = 200


def _hash_large(driver: sqlite3.Connection, blob_id: int, size: int) -> bytes:
    """The SHA-256 of a large blob, read in pieces of :data:`blobio.PIECE_BYTES` through ONE blob
    handle, held open for the whole read.

    (:func:`pieces` opens a handle for each piece, so that no read transaction outlives a piece, and
    each handle then walks the blob's chain of overflow pages from its start to the piece: read that
    way, a blob of 45 MiB costs seconds, quadratic in its size. The audit reads in one transaction
    already, so one handle costs it nothing, and the chain is walked once.)
    """
    digest = hashlib.sha256()
    read = 0
    with (
        blobio.lean_page_cache(driver),
        driver.blobopen("blob_data", "data", blob_id, readonly=True) as handle,
    ):
        if len(handle) != size:
            raise StoredBlobError(f"blob {blob_id} holds {len(handle)} bytes, not the {size}")
        while piece := handle.read(blobio.PIECE_BYTES):
            digest.update(piece)
            read += len(piece)
    if read != size:
        raise StoredBlobError(f"blob {blob_id} gave {read} bytes, not the {size}")
    return digest.digest()


def _rehash(session: Session) -> tuple[int, list[int]]:
    """Hash again the bytes of every blob whose bytes are its size (the others are findings of
    their own, and are not read): ``(how many, the ids whose SHA-256 is not the stored one)``.
    A blob of :data:`blobio.LARGE_BLOB_BYTES` or more is read in pieces, so memory stays flat."""
    connection = session.connection()
    driver = blobio.blob_connection(session)
    count = 0
    bad: list[int] = []
    last = 0
    while True:
        batch = connection.execute(
            text(
                "SELECT b.id, b.sha256, b.size FROM blob b JOIN blob_data d ON d.blob_id = b.id "
                "WHERE b.id > :last AND b.size = length(d.data) ORDER BY b.id LIMIT :n"
            ),
            {"last": last, "n": _REHASH_BATCH},
        ).all()
        if not batch:
            return count, bad
        for blob_id, stored, size in batch:
            if driver is not None and blobio.is_large(size):
                digest = _hash_large(driver, blob_id, size)
            else:
                data = connection.execute(
                    select(BlobData.data).where(BlobData.blob_id == blob_id)
                ).scalar_one()
                digest = hashlib.sha256(data).digest()
            count += 1
            if digest != bytes(stored):
                bad.append(int(blob_id))
        last = int(batch[-1][0])


# --------------------------------------------------------------------------- #
# Moving bytes between the old columns and the store (the staged conversion)
# --------------------------------------------------------------------------- #
#
# ``pyexchange-admin store-blobs`` moves a message that may be 45 MiB from ``item.mime_blob`` into
# ``blob_data`` and ``unshare-blobs`` moves it back, and neither may hold it: the bytes go a piece
# at a time between two blob handles on the one connection (two tables: the chain walk of
# ``blobio.copy_blob`` that is quadratic is a copy inside ONE table). What follows is the bytes'
# side of it, which has to be here because this module is the one that names ``blob_data``:
#
# * ``column_pieces`` / ``blob_pieces`` read a range through ONE handle held open for the read;
# * ``StreamedBlob`` is bytes known by their pieces and by the SHA-256 taken from them, and
#   ``put_stream`` is ``put`` for such bytes. It finds a blob by that hash as ``put`` does, and
#   when it has to create one it writes the pieces with ``write_stream`` and hashes them as they
#   go, so a blob it creates is the bytes its hash is of, whatever the source did meanwhile;
# * ``write_stream`` is the one writer of a blob handle in this module (the other two are in
#   ``blobio``; ``tests/harness/test_probe.py`` names all three);
# * ``count_mismatches`` / ``recount`` are ``repair-blobs``. (The deleter ``unshare-blobs`` runs
#   after the last reference is gone is the reclaim's own, above: one deleter.)


def column_pieces(
    driver: sqlite3.Connection,
    table: str,
    column: str,
    row_id: int,
    start: int = 0,
    end: int | None = None,
    *,
    expect: int | None = None,
    piece: int = blobio.PIECE_BYTES,
) -> Iterator[bytes]:
    """The bytes ``start`` up to ``end`` (the end of the value by default) of the blob of
    ``column`` in row ``row_id`` of ``table``, ``piece`` bytes at a time, through ONE blob handle
    held open for the whole read.

    :func:`pieces` opens a handle for each piece, so that no read transaction outlives a piece, and
    each handle walks the value's chain of overflow pages from its start to the piece: read that
    way, 45 MiB cost seconds. A caller that reads inside one transaction anyway (the backfill, the
    audit) takes this one, and the chain is walked once. A value that is not ``expect`` bytes (when
    given) or is too short for the range is :class:`~pyexchangeserver.store.blobio.StoredBlobError`.
    The page cache is the caller's to cut (``blobio.lean_page_cache``): a generator that put it
    back when it was closed late would leave a connection with the cut one.
    """
    with driver.blobopen(table, column, row_id, readonly=True) as handle:
        length = len(handle)
        stop = length if end is None else end
        if (expect is not None and length != expect) or not 0 <= start <= stop <= length:
            raise StoredBlobError(
                f"the {column} of {table} row {row_id} is {length} bytes: not the "
                f"{expect if expect is not None else stop} that were read from it"
            )
        handle.seek(start)
        left = stop - start
        while left:
            data = handle.read(min(piece, left))
            if not data:
                raise StoredBlobError(f"the {column} of {table} row {row_id} gave out")
            left -= len(data)
            yield data


def blob_pieces(
    driver: sqlite3.Connection, blob_id: int, size: int, start: int = 0, end: int | None = None
) -> Iterator[bytes]:
    """:func:`column_pieces` of blob ``blob_id``'s bytes (``size`` as the ``blob`` row says); a
    blob that has gone or is not ``size`` bytes is :class:`~pyexchangeserver.store.blobio.
    StoredBlobError`."""
    try:
        yield from column_pieces(driver, "blob_data", "data", blob_id, start, end, expect=size)
    except sqlite3.OperationalError as error:
        raise _gone(blob_id, error) or error from error


def streams_equal(left: Iterable[bytes | memoryview], right: Iterable[bytes | memoryview]) -> bool:
    """Whether two streams of pieces are the same bytes, whatever their pieces are: the head and
    the pieces of a stored body against the pieces of the old column. Holds a piece of each."""
    one, two = iter(left), iter(right)
    a: bytes | memoryview = b""
    b: bytes | memoryview = b""
    i = j = 0
    while True:
        if i >= len(a):
            following = next(one, None)
            if following is None:  # (left is over: right must have nothing more)
                return j >= len(b) and all(not len(piece) for piece in two)
            a, i = following, 0
        elif j >= len(b):
            following = next(two, None)
            if following is None:  # (right is over, and left has bytes)
                return False
            b, j = following, 0
        else:
            n = min(len(a) - i, len(b) - j)
            if a[i : i + n] != b[j : j + n]:
                return False
            i += n
            j += n


class StreamedBlob:
    """Bytes too large to hold, known by their pieces and by the SHA-256 taken from them.

    ``pieces`` is called to read them (once to measure them, once to store them), and gives the
    same bytes each time: inside one write transaction, which nobody else can change a row in.
    Build one with :meth:`measure`, which takes the digest from the pieces it reads, or with the
    digest of a reading made earlier (outside the lock, say); :func:`put_stream` hashes what it
    writes either way, so a digest that is not the pieces' is refused and never stored.
    """

    __slots__ = ("_pieces", "sha256", "size")

    _pieces: Callable[[], Iterable[bytes | memoryview]]
    #: The 32 bytes of the SHA-256 of the data.
    sha256: bytes
    size: int

    def __init__(
        self, pieces: Callable[[], Iterable[bytes | memoryview]], sha256: bytes, size: int
    ) -> None:
        if len(sha256) != 32 or size < 0:
            raise ValueError("a StreamedBlob is a 32-byte SHA-256 and a size")
        object.__setattr__(self, "_pieces", pieces)
        object.__setattr__(self, "sha256", sha256)
        object.__setattr__(self, "size", size)

    @classmethod
    def measure(cls, pieces: Callable[[], Iterable[bytes | memoryview]]) -> StreamedBlob:
        """The blob of what ``pieces()`` gives: read once, hashed as it goes."""
        digest = hashlib.sha256()
        size = 0
        for piece in pieces():
            digest.update(piece)
            size += len(piece)
        return cls(pieces, digest.digest(), size)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a StreamedBlob is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a StreamedBlob is immutable")

    def pieces(self) -> Iterable[bytes | memoryview]:
        return self._pieces()

    def __repr__(self) -> str:  # (never the bytes: they are a message)
        return f"StreamedBlob(sha256={self.sha256.hex()[:12]}.., size={self.size})"


def write_stream(
    driver: sqlite3.Connection,
    table: str,
    column: str,
    row_id: int,
    size: int,
    pieces: Iterable[bytes | memoryview],
) -> None:
    """Write ``pieces`` (``size`` bytes in all) into the blob of ``column`` in row ``row_id`` of
    ``table``, which holds ``zeroblob(size)``, through ONE blob handle, in the caller's
    transaction. Nothing is held but the piece being written. A row that is not ``size`` bytes, or
    pieces that are not, are :class:`~pyexchangeserver.store.blobio.StoredBlobError`; the caller
    rolls its transaction back."""
    written = 0
    with driver.blobopen(table, column, row_id) as handle:
        if len(handle) != size:
            raise StoredBlobError(
                f"the {column} of {table} row {row_id} is {len(handle)} bytes, not the {size} "
                "to be written into it"
            )
        for piece in pieces:
            handle.write(piece)
            written += len(piece)
    if written != size:
        raise StoredBlobError(
            f"{written} bytes were written into the {column} of {table} row, not {size}"
        )


def _hashing(pieces: Iterable[bytes | memoryview], digest: Any) -> Iterator[bytes | memoryview]:
    for piece in pieces:
        digest.update(piece)
        yield piece


def put_stream(session: Session, blob: StreamedBlob) -> int:
    """The id of the blob that holds ``blob``'s bytes: found by its SHA-256, or created. :func:`put`
    for bytes that are read a piece at a time and never held.

    The rules are ``put``'s: in the caller's write transaction; a blob that is found is used as it
    is, garbage (``refs = 0``) included; one found with another size raises
    :class:`BlobIdentityError`. Below the threshold of blob I/O the bytes are small enough to hold
    and ``put`` writes them (after the hash of what was read is checked against the blob's). A new
    large blob is INSERTed as ``zeroblob(N)`` and written by :func:`write_stream`, hashed as it is
    written; pieces that are not the bytes the digest is of raise :class:`BlobIdentityError` with
    nothing left of the blob in the transaction.
    """
    connection = session.connection()
    found = connection.execute(
        select(BlobRow.id, BlobRow.size).where(BlobRow.sha256 == blob.sha256)
    ).first()
    if found is not None:
        if found.size != blob.size:
            raise BlobIdentityError(
                f"blob {found.id} has this SHA-256 and is stored as {found.size} bytes, not the "
                f"{blob.size} of this data"
            )
        return int(found.id)
    driver = blobio.blob_connection(session) if blobio.is_large(blob.size) else None
    if driver is None:
        data = b"".join(blob.pieces())
        if len(data) != blob.size or hashlib.sha256(data).digest() != blob.sha256:
            raise BlobIdentityError(
                "the pieces of a streamed blob are not the bytes it was hashed on"
            )
        return put(session, data)
    key = connection.execute(
        insert(BlobRow).values(sha256=blob.sha256, size=blob.size, refs=0)
    ).inserted_primary_key
    assert key is not None, "an INSERT into blob gives back its id"
    blob_id = int(key[0])
    digest = hashlib.sha256()
    try:
        with blobio.lean_page_cache(driver):
            connection.execute(
                insert(BlobData).values(
                    blob_id=blob_id, data=func.zeroblob(blob.size, type_=LargeBinary)
                )
            )
            write_stream(
                driver, "blob_data", "data", blob_id, blob.size, _hashing(blob.pieces(), digest)
            )
        if digest.digest() != blob.sha256:
            raise BlobIdentityError(
                "the pieces of a streamed blob are not the bytes it was hashed on"
            )
    except BaseException:
        with contextlib.suppress(
            Exception
        ):  # (a half-made blob is not left for a caller that goes on)
            connection.execute(delete(BlobData).where(BlobData.blob_id == blob_id))
            connection.execute(delete(BlobRow).where(BlobRow.id == blob_id))
        raise
    return blob_id


@dataclass(frozen=True, slots=True)
class CountMismatch:
    """A blob whose ``refs`` is not the number of rows that refer to it."""

    blob_id: int
    stored: int
    counted: int


def count_mismatches(session: Session) -> list[CountMismatch]:
    """Every blob whose count is wrong, in id order, with both numbers (the audit's I1)."""
    rows = session.connection().execute(
        text(
            "SELECT b.id, b.refs, COALESCE(r.n, 0) FROM blob b LEFT JOIN "
            f"(SELECT blob_id, count(*) AS n FROM ({_REFERENCES_SQL}) GROUP BY blob_id) r "
            "ON r.blob_id = b.id WHERE b.refs != COALESCE(r.n, 0) ORDER BY b.id"
        )
    )
    return [CountMismatch(int(i), int(stored), int(counted)) for i, stored, counted in rows]


def recount(session: Session, blob_ids: Sequence[int]) -> int:
    """Set ``refs`` of these blobs to the number of rows that refer to each, in the caller's write
    transaction (the count is taken under the lock, so a reference taken meanwhile is in it); how
    many it changed. It writes ``refs`` and nothing else: no row that refers to a blob, no blob's
    hash or size (a trigger would refuse), no byte."""
    connection = session.connection()
    counting = " + ".join(
        f"(SELECT count(*) FROM {table} WHERE {column} = :id)" for table, column, _ in REFERENCES
    )
    changed = 0
    for blob_id in blob_ids:
        counted = connection.execute(text(f"SELECT {counting}"), {"id": blob_id}).scalar_one()
        result = connection.execute(
            text("UPDATE blob SET refs = :n WHERE id = :id AND refs != :n"),
            {"n": counted, "id": blob_id},
        )
        changed += int(getattr(result, "rowcount", 0) or 0)
    return changed


def missing_schema(session: Session) -> list[str]:
    """The tables and columns of the blob store that this database lacks (``table`` or
    ``table.column``); empty when a migration has run."""
    return _schema_problems(session.connection())
