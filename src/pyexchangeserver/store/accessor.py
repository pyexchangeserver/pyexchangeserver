"""The accessor: a message's bytes, and a file's, as attributes over the blob store.

``Item.mime_blob``, ``OutboundMessage.mime_blob`` and ``Attachment.content`` are what they always
were to the code that reads and writes them: ``bytes``, or ``None`` (the outbound row's is never
``None``). They are no longer columns. A row holds its message as a header block (``mime_head``, up
to 256 KiB), a reference to the body in the shared store (``mime_body_id`` / ``body_id``) and the
exact length of the whole (``mime_len``); a file is a reference (``blob_id``). The attribute is a
descriptor over those columns (:class:`MessageBytes`):

* **A read joins.** The header block and the body, byte for byte what was assigned. A row the
  previous release wrote (``mime_head`` is NULL, the bytes are in the old column, mapped as
  ``mime_blob_legacy`` / ``content_legacy``) is read from the old column, and so is a file with no
  ``blob_id`` and old content. A read is cached on the instance, as a loaded column is, until
  :meth:`~MessageBytes.forget` or an expire.
* **An assignment is pending.** The instance keeps the bytes (a constructor keyword works, and an
  object that no session ever sees keeps them for good), and the session's ``before_flush``
  (:func:`_persist_pending`) splits, hashes and puts them into the store and sets the columns of
  the row, **in the same flush**. Release N writes only this form: a row that is assigned leaves the
  old form for the new, its old column set to NULL (``b""`` for the outbound row, which is NOT
  NULL). A message of :data:`~pyexchangeserver.store.blobio.LARGE_BLOB_BYTES` or more is not kept
  on the instance once stored, as the old code's expire made it; a small one is, and is read back
  as it always was.
* **An assignment may carry its hash**. The flush runs inside the write transaction,
  and hashing 45 MiB there is 84 ms of the lock for every row that holds the bytes (562 MB/s, as
  the design measured it on the loaded box). A writer that has them before its transaction opens
  makes the hash there, once: ``item.mime_blob =
  Mime(raw)`` (the message cut at its blank line, its body hashed) and ``attachment.content =
  Blob(data)`` (the file hashed), and carries the object to every row that holds the bytes. The
  flush puts it as it is (:func:`~pyexchangeserver.store.blobstore.put` takes a ``Blob`` and finds
  the blob by the digest it carries; it does not hash it again). **What is carried is the bytes and
  their digest together, as one immutable object built of the bytes** -- there is no way to hand
  the accessor a digest apart from the bytes it was taken from -- and a read of the attribute gives
  the bytes back (``Mime.raw``, ``Blob.tobytes()``). The bytes are looked up again by the flush,
  inside the transaction, as any other: a blob found, or made, before the transaction is never
  taken to be there at its end (a reclaim may have deleted it between), and one that is gone is
  written again from the bytes the object holds. ``item.mime_blob = raw`` is as it was: cut and
  hashed by the flush. A ``Mime`` is for a message's attribute and a ``Blob`` for a file's: the
  other way round is a ``TypeError``.
* **Nothing else loads.** ``mime_head`` is deferred, the body is no attribute of any mapped
  object, and ``item.attachments`` loads no file: ``select(Item)`` and a delta scan read a few
  integers.

The pieces of this module that need a ``blob`` row (:func:`~pyexchangeserver.store.blobstore.put`,
``read``) are the store's; nothing here names the table of the bytes.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast, overload

from sqlalchemy import ColumnElement, event, func, null, select
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.attributes import flag_dirty, instance_state, set_committed_value
from sqlalchemy.orm.exc import DetachedInstanceError

from . import blobio
from .blobio import HEAD_LIMIT, HEAD_STEP

if TYPE_CHECKING:
    from .blobstore import Blob, Mime
    from .models import Attachment, Item


class _Null:
    """The pending value of ``item.mime_blob = None``: the columns are cleared at the flush."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<NULL>"


_NULL: Final = _Null()
_ABSENT: Final = object()


@dataclass(frozen=True, slots=True)
class Layout:
    """Where one of the three attributes keeps its bytes: the columns of its table.

    ``head`` and ``length`` are the names of the header block's column and the whole's length (a
    message; a file has neither). ``legacy`` is the mapped attribute of the old column, whose name
    in the database is ``legacy_column``; ``empty_legacy`` is what that column holds for a row in
    the new form (NULL, or ``b""`` for the one that is NOT NULL).
    """

    table: str
    ref: str
    legacy: str
    legacy_column: str
    head: str | None = None
    length: str | None = None
    empty_legacy: bytes | None = None


class MessageBytes:
    """``bytes | None`` over the blob store (see the module docstring); the attribute of an
    :class:`~pyexchangeserver.store.models.Item` or an
    :class:`~pyexchangeserver.store.models.Attachment`. Read at the class
    (``Item.mime_blob``) it is the descriptor itself, which is what has the methods below."""

    #: The class the attribute is on, and its name there (set when the class is made).
    owner: type
    name: str

    def __init__(self, layout: Layout) -> None:
        self.layout = layout
        self._pending = ""
        self._cache = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.owner, self.name = owner, name
        self._pending, self._cache = f"_pending_{name}", f"_cache_{name}"
        _BY_CLASS.setdefault(owner, []).append(self)

    # ------------------------------------------------------------------ the attribute
    @overload
    def __get__(self, obj: None, owner: type | None = None) -> MessageBytes: ...
    @overload
    def __get__(self, obj: object, owner: type | None = None) -> bytes | None: ...
    def __get__(self, obj: object | None, owner: type | None = None) -> MessageBytes | bytes | None:
        if obj is None:
            return self
        held = obj.__dict__
        pending = held.get(self._pending, _ABSENT)
        if pending is not _ABSENT:
            return None if isinstance(pending, _Null) else _bytes_of(pending)
        if self._cache in held:
            return cast("bytes", held[self._cache])
        value = self._load(obj)
        if value is not None:
            held[self._cache] = value
        return value

    def __set__(
        self, obj: object, value: bytes | bytearray | memoryview | Blob | Mime | None
    ) -> None:
        from .blobstore import Blob, Mime

        if value is None:
            if self.layout.empty_legacy is not None:
                raise TypeError(f"{self.owner.__name__}.{self.name} is never None")
            fresh: bytes | Blob | Mime | _Null = _NULL
        elif isinstance(value, bytes):
            fresh = value
        elif isinstance(value, Mime | Blob):
            # (carried: the bytes and the digest taken from them, one object -- see the module
            # docstring. A message's attribute takes a Mime, a file's a Blob.)
            if isinstance(value, Mime) != (self.layout.head is not None):
                raise TypeError(
                    f"{self.owner.__name__}.{self.name} takes "
                    f"{'a Mime' if self.layout.head is not None else 'a Blob'}, "
                    f"not {type(value).__name__}"
                )
            fresh = value
        elif isinstance(value, bytearray | memoryview):
            fresh = bytes(value)  # (stored bytes are immutable: they are hashed)
        else:
            raise TypeError(
                f"{self.owner.__name__}.{self.name} is bytes or None, not {type(value).__name__}"
            )
        held = obj.__dict__
        held.pop(self._cache, None)
        held[self._pending] = fresh
        if instance_state(obj).key is not None:  # a stored row: the flush must see it changed
            flag_dirty(obj)

    # ------------------------------------------------------------------ what an instance holds
    def held(self, obj: object) -> bool:
        """Whether ``obj`` holds the bytes itself (assigned and not yet stored, or read, or put
        back by :meth:`hold`): a read of it costs nothing."""
        held = obj.__dict__
        return self._pending in held or self._cache in held

    def forget(self, obj: object) -> None:
        """Let go of the bytes ``obj`` holds from a read or a store (the next read loads them
        again). Bytes assigned and not yet flushed are not lost: they are the row's change."""
        obj.__dict__.pop(self._cache, None)

    def hold(self, obj: object, value: bytes | None) -> None:
        """Put ``value``, bytes the caller holds that are the row's, back on ``obj`` so that a read
        of it does not load them from the store; nothing is written. :meth:`forget` lets go."""
        if value is None:
            obj.__dict__.pop(self._cache, None)
        else:
            obj.__dict__[self._cache] = value

    # ------------------------------------------------------------------ reading an instance
    def _attr(self, name: str) -> Any:  # noqa: ANN401 - an InstrumentedAttribute of the owner
        return getattr(self.owner, name)

    def _load(self, obj: object) -> bytes | None:
        """The bytes ``obj``'s columns say, or ``None``: the new form, else the old column."""
        from . import blobstore

        lay = self.layout
        if lay.head is not None:
            head = getattr(obj, lay.head)  # (a deferred column: one query for a stored row)
            if head is not None:
                ref = getattr(obj, lay.ref)
                if ref is None:
                    return bytes(head)
                return blobstore.join_mime(head, blobstore.read(self._session(obj), ref))
        else:
            ref = getattr(obj, lay.ref)
            if ref is not None:
                return blobstore.read(self._session(obj), ref)
        return self._load_legacy(obj)

    def _session(self, obj: object) -> Session:
        session = object_session(obj)
        if session is None:
            raise DetachedInstanceError(
                f"{self.owner.__name__}.{self.name} is in the store, and the instance is not in a "
                "session to read it with"
            )
        return session

    def _load_legacy(self, obj: object) -> bytes | None:
        """The bytes in the old column. A stored row's is read by blob I/O when it is large (the ORM
        would assemble it in SQLite and copy it into Python: twice its size), else as the ORM loads
        a column."""
        lay = self.layout
        state = instance_state(obj)
        if state.persistent and lay.legacy in state.unloaded:
            session = self._session(obj)
            assert state.identity is not None
            value = blobio.read_legacy(
                session, self._attr(lay.legacy), lay.legacy_column, state.identity[0]
            )
            if value is None:
                # (a row with no message and no file: the column is loaded as NULL, so that the next
                # read of the attribute asks the database nothing, as a loaded column would not)
                set_committed_value(obj, lay.legacy, None)
            return value
        value = getattr(obj, lay.legacy)
        return None if value is None else bytes(value)

    # ------------------------------------------------------------------ reading a row by its id
    def _form(self, session: Session, row_id: int) -> tuple[bytes | None, int | None, int | None]:
        """``(head, reference, length)`` of the row with this id: the columns that say which form it
        is in, read without loading the bytes. A row that is not there is ``(None, None, None)``
        with ``reference`` also None, as a row without a message is."""
        lay = self.layout
        columns = [
            self._attr(lay.head) if lay.head else null(),
            self._attr(lay.ref),
            self._attr(lay.length) if lay.length else null(),
        ]
        row = session.execute(select(*columns).where(self._attr("id") == row_id)).first()
        if row is None:
            return None, None, None
        head, ref, length = row
        return (None if head is None else bytes(head)), ref, length

    def read_row(self, session: Session, row_id: int) -> bytes | None:
        """The bytes of the row with this id, read from the database and not put on any instance
        (``None``: no such row, or it has no bytes). What an instance holds in memory is not seen:
        the caller that has one asks it first (:meth:`held`)."""
        from . import blobstore

        lay = self.layout
        head, ref, _ = self._form(session, row_id)
        if lay.head is not None:
            if head is not None:
                return blobstore.join_mime(
                    head, b"" if ref is None else blobstore.read(session, ref)
                )
        elif ref is not None:
            return blobstore.read(session, ref)
        return blobio.read_legacy(session, self._attr(lay.legacy), lay.legacy_column, row_id)

    def read_parts(self, session: Session, row_id: int) -> tuple[bytes, bytes] | None:
        """The message of the row with this id as ``(head, body)``, not joined: a reader of a large
        message that can take the two pieces does not pay for the copy the join makes (a whole read
        is a transient 2 x the message). ``head`` is ``mime_head`` and no more than a prefix (see
        :meth:`read_head_row`); a row of the previous release's form is ``(the message, b"")``.
        ``None``: no such row, or no message."""
        from . import blobstore

        assert self.layout.head is not None, "a file has no header block"
        head, ref, _ = self._form(session, row_id)
        if head is not None:
            return head, b"" if ref is None else blobstore.read(session, ref)
        whole = blobio.read_legacy(
            session, self._attr(self.layout.legacy), self.layout.legacy_column, row_id
        )
        return None if whole is None else (whole, b"")

    def read_head_row(self, session: Session, row_id: int) -> bytes | None:
        """The start of the message in the row with this id, up to and including its first blank
        line (CRLF CRLF, or LF LF, whichever comes first), read a piece at a time and no further:
        the header block of a stored message, without the message. ``None`` for a row without a
        message; the whole message when it is below the threshold, or has no blank line in its first
        :data:`HEAD_LIMIT` bytes.

        ``mime_head`` is the prefix this starts from, and no more: it ends at the first blank line
        as dkimpy reads one, and a block that :func:`~pyexchangeserver.content.headers.header_block`
        reads as longer (a bare LF followed by CRLF is a blank line to dkimpy only) goes on into the
        body. A message whose block is longer than the store's cut is stored with an empty head and
        read from the start of its body."""
        from . import blobstore

        lay = self.layout
        assert lay.head is not None, "a file has no header block"
        head, ref, length = self._form(session, row_id)
        if head is None:
            return blobio.read_head_legacy(
                session, self._attr(lay.legacy), lay.legacy_column, row_id
            )
        if length is None or not blobio.is_large(length):
            return self.read_row(session, row_id)
        if _ends_a_block(head):
            return head
        buffer = bytearray(head)
        window = min(length, HEAD_LIMIT)
        read = 0  # (bytes of the body read so far)
        while True:
            ends = [
                end
                for end in (buffer.find(b"\r\n\r\n", 0, window), buffer.find(b"\n\n", 0, window))
                if end >= 0
            ]
            if ends:
                first = min(ends)
                # (a block that begins within three bytes of the end of what is read may be the
                # tail of an earlier one that the next piece completes)
                if first + 3 < len(buffer) or len(buffer) >= window:
                    return bytes(buffer[: first + (4 if buffer[first] == 13 else 2)])
            left = length - len(head) - read
            if len(buffer) >= window or ref is None or left <= 0:
                break
            piece = blobstore.read_range(session, ref, read, min(HEAD_STEP, left))
            buffer += piece
            read += len(piece)
        return self.read_row(session, row_id)

    def prefix_row(self, session: Session, row_id: int, size: int) -> bytes | None:
        """The first ``size`` bytes of the message or file in the row with this id (all of it when
        it is shorter), or ``None`` for a row without bytes: what a reader that looks at the start
        of a message wants, without reading the rest of it."""
        from . import blobstore

        lay = self.layout
        head, ref, _ = self._form(session, row_id)
        if lay.head is not None:
            if head is not None:
                if len(head) >= size or ref is None:
                    return head[:size]
                return head + blobstore.read_prefix(session, ref, size - len(head))
        elif ref is not None:
            return blobstore.read_prefix(session, ref, size)
        return blobio.read_prefix_legacy(
            session, self._attr(lay.legacy), lay.legacy_column, row_id, size
        )

    def prefix(self, obj: object, size: int) -> bytes | None:
        """The first ``size`` bytes of ``obj``'s message or file (all of it when it is shorter), or
        ``None`` without any: from the bytes the instance holds, else read from the store without
        loading the rest of it, and without putting anything on the instance."""
        state = instance_state(obj)
        session = object_session(obj)
        if self.held(obj) or session is None or not state.persistent:
            value = self.__get__(obj)
            return None if value is None else value[:size]
        assert state.identity is not None
        return self.prefix_row(session, state.identity[0], size)

    # ------------------------------------------------------------------ SQL
    def size_sql(self) -> ColumnElement[int | None]:
        """The length of the bytes of a row as SQL has it, without reading them: ``mime_len`` of a
        message in the new form, the size of a file's blob, else the length of the old column
        (SQLite answers that from the record's header). NULL when the row has no bytes."""
        from .models import Blob

        lay = self.layout
        legacy = func.length(self._attr(lay.legacy))
        if lay.length is not None:
            return func.coalesce(self._attr(lay.length), legacy)
        stored = select(Blob.size).where(Blob.id == self._attr(lay.ref)).scalar_subquery()
        return func.coalesce(stored, legacy)


def _ends_a_block(head: bytes) -> bool:
    """Whether ``head`` ends at a blank line by the rule of
    :func:`~pyexchangeserver.content.headers.header_block` (CRLF CRLF or LF LF), the first such in
    it: ``mime_head`` is cut at the first blank line dkimpy reads, which is never later than it."""
    return head.endswith(b"\r\n\r\n") or head.endswith(b"\n\n")


class RequiredMessageBytes(MessageBytes):
    """The attribute of a column that is NOT NULL (the outbound row's message): never ``None``."""

    @overload
    def __get__(self, obj: None, owner: type | None = None) -> RequiredMessageBytes: ...
    @overload
    def __get__(self, obj: object, owner: type | None = None) -> bytes: ...
    def __get__(self, obj: object | None, owner: type | None = None) -> MessageBytes | bytes:
        if obj is None:
            return self
        value = super().__get__(obj, owner)
        return b"" if value is None else value


#: The attributes by the class they are on.
_BY_CLASS: dict[type, list[MessageBytes]] = {}


# --------------------------------------------------------------------------- #
# The flush
# --------------------------------------------------------------------------- #


def _bytes_of(value: bytes | Blob | Mime) -> bytes:
    """The bytes an assignment holds: itself, or what a carried object was built of."""
    if isinstance(value, bytes):
        return value
    from .blobstore import Mime

    return value.raw if isinstance(value, Mime) else value.tobytes()


def _persist(
    session: Session, obj: object, accessor: MessageBytes, value: bytes | Blob | Mime | None
) -> None:
    """Put ``value`` into the store and set the columns of ``obj`` to say so; the old column is
    emptied (see the module docstring). A carried object (``Mime``, ``Blob``) is put as it is: its
    body or itself is found in the store by the digest it holds, inside this transaction, and made
    from the bytes it holds when it is not there; bytes are cut and hashed here, as they always
    were."""
    from . import blobstore

    lay = accessor.layout
    if lay.head is not None:
        assert lay.length is not None
        if value is None:
            head, ref, length = None, None, None
        else:
            mime = value if isinstance(value, blobstore.Mime) else blobstore.Mime(_bytes_of(value))
            head = mime.head
            ref = blobstore.put(session, mime.body) if mime.body is not None else None
            length = len(mime)
        setattr(obj, lay.head, head)
        setattr(obj, lay.ref, ref)
        setattr(obj, lay.length, length)
    else:
        assert not isinstance(value, blobstore.Mime), "a file is bytes or a Blob (see __set__)"
        setattr(obj, lay.ref, None if value is None else blobstore.put(session, value))
    if instance_state(obj).key is not None or lay.empty_legacy is not None:
        setattr(obj, lay.legacy, lay.empty_legacy)


def _persist_pending(session: Session, _context: object, _instances: object) -> None:
    """``before_flush``: store every pending message and file of the new and the changed rows."""
    work: list[tuple[object, MessageBytes, bytes | Blob | Mime | _Null]] = []
    for obj in (*session.new, *session.dirty):
        for accessor in _BY_CLASS.get(type(obj), ()):
            value = obj.__dict__.get(accessor._pending, _ABSENT)
            if value is not _ABSENT:
                work.append((obj, accessor, cast("bytes | Blob | Mime | _Null", value)))
    if not work:
        return
    # (a flush with a large blob in it is a large flush: nothing of it is kept on the rows, as the
    # old code's expire made it; the rest is kept as it always was)
    large = any(
        not isinstance(value, _Null) and blobio.is_large(len(value)) for _, _, value in work
    )
    for obj, accessor, value in work:
        stored = None if isinstance(value, _Null) else value
        _persist(session, obj, accessor, stored)
        held = obj.__dict__
        del held[accessor._pending]
        if stored is not None and not large:
            held[accessor._cache] = _bytes_of(stored)
        else:
            held.pop(accessor._cache, None)


event.listen(Session, "before_flush", _persist_pending)


def _expired(obj: object, attrs: Iterable[str] | None) -> None:
    """``expire``: what an instance holds that is not a column goes with the columns. A full expire
    (a rollback, ``refresh``, ``expire_all``) drops the bytes, held or pending, as it drops any
    unflushed change; an expire of the columns that say where the bytes are drops what was read."""
    for accessor in _BY_CLASS.get(type(obj), ()):
        lay = accessor.layout
        if attrs is None:
            obj.__dict__.pop(accessor._pending, None)
            obj.__dict__.pop(accessor._cache, None)
        elif {lay.head, lay.ref, lay.length, lay.legacy} & set(attrs):
            obj.__dict__.pop(accessor._cache, None)


def install(*classes: type) -> None:
    """Listen for the expire of the mapped classes (called once the models are mapped)."""
    for cls in classes:
        event.listen(cls, "expire", _expired)


# --------------------------------------------------------------------------- #
# Bytes the caller holds
# --------------------------------------------------------------------------- #


@contextlib.contextmanager
def holding(
    item: Item | None,
    mime: bytes | None,
    files: Iterable[tuple[Attachment, bytes | None]] = (),
) -> Iterator[None]:
    """The bytes of a message just stored, which the caller still holds, put back on its rows for
    the length of the block, and let go of again at its end.

    A large message is not kept on its row once it is stored. What runs inside a delivery after that
    and reads it (an inbox rule that forwards it or copies it) would load it from the store, 1.0
    times the message in Python again; it reads the bytes the delivery holds instead, as it always
    read them. An attribute that the row holds already (a small message) is left as it is."""
    from . import models

    seated: list[tuple[MessageBytes, object]] = []
    message, file = models.Item.mime_blob, models.Attachment.content
    if item is not None and mime is not None and not message.held(item):
        message.hold(item, mime)
        seated.append((message, item))
    for row, data in files:
        if data is not None and not file.held(row):
            file.hold(row, data)
            seated.append((file, row))
    try:
        yield
    finally:
        for accessor, row in seated:
            accessor.forget(row)
