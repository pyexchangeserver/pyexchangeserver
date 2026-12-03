"""The accessor.

``Item.mime_blob``, ``OutboundMessage.mime_blob`` and ``Attachment.content`` are attributes over the
blob store (``store/accessor.py``): ``bytes`` or ``None`` as ever, and no longer columns. This file
holds what the accessor must do, on the application's own schema:

* **The split rule.** A message is stored as its header block (``mime_head``, through the first
  blank line as dkimpy reads one, within 256 KiB), a reference to its body (``mime_body_id``, NULL
  for an empty body) and its exact length (``mime_len``); a read joins them byte for byte. Over
  every shape of the gates' corpus, at either side of every limit, and over random bytes against an
  independent line-by-line definition.
* **A pending value.** An assignment is kept on the instance and stored by the session's next
  flush, for the rows that are new and the rows that changed, in one flush with the row, and for
  those only; a constructor keyword works, an object no session sees keeps its bytes, a rollback
  or an expire takes them. A large message is not kept on the row once stored.
* **The readers by row id** (``read_row``, ``read_head_row``, ``prefix_row``, ``read_parts``,
  ``size_sql``) over both forms, and the head reader against the rule the code before it used.
* **Laziness.** ``select(Item)`` selects no header block and no body, ``item.attachments`` loads
  no file, and a read mark of a message of 45 MiB allocates under a mebibyte.
* **A mutant per rule** (:data:`MUTANTS`): a wrong split point, the join order, an empty head that
  does not fall back to the body, a pending value not stored, an old row not read, a file's NULL
  against its empty blob, ... Each is put in place, and :func:`check_the_rules` finds it.

The transition (rows of the previous release's form, the golden worlds, the relay) is
``test_forms.py``, and ``reclaim`` ``test_reclaim.py``.
"""

from __future__ import annotations

import contextlib
import gc
import random
import re
import tracemalloc
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import DetachedInstanceError

from blob_schema_support import Db, make_db
from legacy_store_support import legacy_file, legacy_item, legacy_outbound
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    OutboundMessage,
    SpecialFolder,
    blobio,
    blobstore,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_user,
    session_scope,
    update_item,
)
from pyexchangeserver.store import accessor as accessor_module
from pyexchangeserver.store.accessor import holding
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import BLOB_IO, BOUND, lock_probe, sqlite_memory_available, write_set

KIB = 1024
MIB = 1024 * KIB
LARGE = (
    blobio.LARGE_BLOB_BYTES
)  # 256 KiB: the first size that is kept off the row and written by blob I/O
HEAD_MAX = blobstore.HEAD_MAX_BYTES


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


@dataclass(frozen=True)
class Box:
    """A mailbox with its folders, in a database."""

    db: Db
    mailbox_id: int
    inbox_id: int
    drafts_id: int


def row[M](session: Session, model: type[M], key: int) -> M:
    """The row of ``model`` with this id, which the test knows is there."""
    found = session.get(model, key)
    assert found is not None
    return found


@pytest.fixture
def box(db: Db, monkeypatch: pytest.MonkeyPatch) -> Box:
    monkeypatch.setattr("pyexchangeserver.store.provisioning.hash_password", lambda _p: "x")
    with session_scope(db.factory) as session:
        user = create_user(session, "alice@example.com", "pw", display_name="Alice")
        session.flush()
        assert user.mailbox is not None
        mailbox_id = user.mailbox.id
        inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
        drafts = folder_by_role(session, mailbox_id, SpecialFolder.DRAFTS)
        assert inbox is not None and drafts is not None
        return Box(db, mailbox_id, inbox.id, drafts.id)


def make_item(
    box: Box,
    raw: bytes | None,
    files: tuple[bytes | None, ...] = (),
    *,
    folder: str = "inbox",
) -> int:
    """An item of the mailbox holding ``raw`` and a file for each of ``files``: its id."""
    with session_scope(box.db.factory) as session:
        folder_row = session.get(Folder, box.inbox_id if folder == "inbox" else box.drafts_id)
        assert folder_row is not None
        item = create_item(
            session,
            folder=folder_row,
            subject="s",
            mime_blob=raw,
            attachments=[
                Attachment(name=f"f{n}", content=data, size=len(data or b""))
                for n, data in enumerate(files)
            ],
        )
        return item.id


def fetch(db: Db, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    with db.engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql), params)]


def columns_of(db: Db, item_id: int) -> dict[str, Any]:
    """The columns of an item that say where its message is."""
    (row,) = fetch(
        db,
        "SELECT mime_head, mime_body_id, mime_len, mime_blob FROM item WHERE id = :i",
        i=item_id,
    )
    return dict(zip(("mime_head", "mime_body_id", "mime_len", "mime_blob"), row, strict=True))


def stored_body(db: Db, blob_id: int | None) -> bytes | None:
    if blob_id is None:
        return None
    with session_scope(db.factory) as session:
        return blobstore.read(session, blob_id)


def random_bytes(size: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(size)


# --------------------------------------------------------------------------- #
# The corpus
# --------------------------------------------------------------------------- #


def block_of(total: int, eol: bytes = b"\r\n") -> bytes:
    """A header block of exactly ``total`` bytes, its blank line included."""
    first = b"From: a@example.com" + eol
    pad = total - len(first) - len(eol) - len(b"X-Pad: ") - len(eol)
    assert pad >= 0, total
    return first + b"X-Pad: " + b"p" * pad + eol + eol


#: shape -> its bytes: the boundaries of the split rule, and the sizes at which a blob is kept off a
#: row. The names are the ids of the tests.
SHAPES: dict[str, bytes] = {
    "empty": b"",
    "one line, no line end": b"Subject: x",
    "no blank line": b"Subject: x\r\nTo: y\r\n",
    "no blank line, bare LF": b"Subject: x\nTo: y\n",
    "header only": b"Subject: x\r\n\r\n",
    "header only, bare LF": b"Subject: x\n\n",
    "a body": b"Subject: x\r\n\r\nbody\r\n",
    "a body, bare LF": b"Subject: x\n\nbody\n",
    "a bare LF then a CRLF": b"Subject: x\nTo: y\n\r\nbody\r\n\r\nmore\r\n",
    "a CRLF then a bare LF": b"Subject: x\r\n\nbody\r\n\r\nmore\r\n",
    "a blank line first": b"\r\nno headers at all\r\n",
    "a bare LF first": b"\nno headers at all\n",
    "lone CRs in the header": b"Subject: x\ry\r\n\r\nbody",
    "a CR CR LF": b"Subject: x\r\r\nbody",
    "NUL bytes": b"Subject: x\x00y\r\n\r\nbo\x00dy\x00",
    "8-bit": b"Subject: caf\xe9\r\n\r\ncr\xe8me\r\n",
    "two blank lines": b"Subject: x\r\n\r\n\r\nbody",
    "the head at the limit": block_of(HEAD_MAX) + b"body",
    "the head at the limit, bare LF": block_of(HEAD_MAX, b"\n") + b"body",
    "the head at the limit less one": block_of(HEAD_MAX - 1) + b"body",
    "the head at the limit and one": block_of(HEAD_MAX + 1) + b"body",
    "a head of 300 KiB": block_of(300 * KIB) + b"body",
    "a body of 255 KiB": b"Subject: x\r\n\r\n" + b"b" * (255 * KIB),
    "a body of 256 KiB": b"Subject: x\r\n\r\n" + b"b" * (256 * KIB),
    "a body of 300 KiB": b"Subject: x\r\n\r\n" + b"b" * (300 * KIB),
    "300 KiB and no blank line": b"Subject: x\r\n" + b"X: " + b"c" * (300 * KIB),
}

#: The shapes whose message is below the size at which a blob is kept off its row.
SMALL = [name for name, raw in SHAPES.items() if len(raw) < LARGE]
BIG = [name for name, raw in SHAPES.items() if len(raw) >= LARGE]


def expected_split(raw: bytes) -> tuple[bytes, bytes]:
    """``(head, body)`` by the definition, a line at a time: the head ends with the first empty line
    (a line that is only a line end, LF or CRLF) when that is within 256 KiB, else it is empty."""
    position = 0
    while True:
        line_end = raw.find(b"\n", position)
        if line_end == -1:
            return b"", raw
        if raw[position:line_end] in (b"", b"\r"):
            end = line_end + 1
            return (raw[:end], raw[end:]) if end <= HEAD_MAX else (b"", raw)
        position = line_end + 1
        if position >= HEAD_MAX:
            return b"", raw


def old_head(raw: bytes) -> bytes:
    """What ``blobio.read_head`` gave of a stored message of ``len(raw)`` bytes before the store:
    the whole of a message under the large size, else the start up to its first CRLF CRLF or LF LF
    in the first mebibyte, else the whole of it."""
    if len(raw) < LARGE:
        return raw
    window = raw[:MIB]
    ends = [e for e in (window.find(b"\r\n\r\n"), window.find(b"\n\n")) if e >= 0]
    if not ends:
        return raw
    first = min(ends)
    return raw[: first + (4 if raw[first] == 13 else 2)]


# --------------------------------------------------------------------------- #
# The split rule
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("shape", list(SHAPES))
def test_a_message_is_stored_as_its_head_and_its_body_and_read_back_byte_for_byte(
    box: Box, shape: str
) -> None:
    raw = SHAPES[shape]
    item_id = make_item(box, raw)
    head, body = expected_split(raw)

    stored = columns_of(box.db, item_id)
    assert stored["mime_head"] == head
    assert stored["mime_len"] == len(raw)
    assert stored["mime_blob"] is None, "the old column is not written"
    assert stored_body(box.db, stored["mime_body_id"]) == (body or None)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        assert item.mime_blob == raw
        assert item.mime_len == len(raw)


def test_an_empty_message_is_a_head_and_no_body_not_a_missing_message(box: Box) -> None:
    empty, missing = make_item(box, b""), make_item(box, None)
    assert columns_of(box.db, empty)["mime_head"] == b""
    assert columns_of(box.db, empty)["mime_len"] == 0
    assert columns_of(box.db, missing) == {
        "mime_head": None,
        "mime_body_id": None,
        "mime_len": None,
        "mime_blob": None,
    }
    with session_scope(box.db.factory) as session:
        assert row(session, Item, empty).mime_blob == b""
        assert row(session, Item, missing).mime_blob is None


PIECES = [b"a", b"Subject: x", b":", b" ", b"\r\n", b"\n", b"\r", b"\x00", b"\r\n\r\n", b"\n\n"]


def test_any_bytes_come_back_as_they_went_in_and_split_where_the_definition_says(box: Box) -> None:
    """The round trip through a real row, over random bytes and over runs of line ends, against the
    line-by-line definition of the head. One database for all the examples."""

    @settings(max_examples=250, deadline=None, database=None)
    @given(
        raw=st.one_of(
            st.binary(max_size=300),
            st.lists(st.sampled_from(PIECES), max_size=40).map(b"".join),
        )
    )
    def check(raw: bytes) -> None:
        item_id = make_item(box, raw)
        stored = columns_of(box.db, item_id)
        head, body = expected_split(raw)
        assert (stored["mime_head"], stored["mime_len"]) == (head, len(raw))
        assert stored_body(box.db, stored["mime_body_id"]) == (body or None)
        with session_scope(box.db.factory) as session:
            assert row(session, Item, item_id).mime_blob == raw

    check()


@pytest.mark.parametrize("shape", list(SHAPES))
def test_mime_len_is_the_length_of_the_joined_message(box: Box, shape: str) -> None:
    raw = SHAPES[shape]
    item_id = make_item(box, raw)
    (row,) = fetch(
        box.db,
        "SELECT i.mime_len, length(i.mime_head) + COALESCE(b.size, 0) "
        "FROM item i LEFT JOIN blob b ON b.id = i.mime_body_id WHERE i.id = :i",
        i=item_id,
    )
    assert row == (len(raw), len(raw))


def test_a_head_the_store_cannot_hold_is_empty_and_the_message_is_its_body(box: Box) -> None:
    """A header block over 256 KiB, or no blank line in that much: the head is empty, the whole
    message is the body, and the readers of the head go to the body (the spike's pitfall)."""
    for shape in (
        "the head at the limit and one",
        "a head of 300 KiB",
        "300 KiB and no blank line",
    ):
        raw = SHAPES[shape]
        stored = columns_of(box.db, make_item(box, raw))
        assert stored["mime_head"] == b""
        assert stored_body(box.db, stored["mime_body_id"]) == raw


def test_a_head_of_exactly_256_kib_is_kept_in_the_row(box: Box) -> None:
    stored = columns_of(box.db, make_item(box, SHAPES["the head at the limit"]))
    assert len(stored["mime_head"]) == HEAD_MAX


@pytest.mark.parametrize("size", [0, 1, 17, 255 * KIB, 256 * KIB, 256 * KIB + 1])
def test_a_file_is_one_blob_and_read_back_byte_for_byte(box: Box, size: int) -> None:
    data = random_bytes(size, seed=size)
    item_id = make_item(box, b"Subject: x\r\n\r\nb", (data,))
    ((blob_id, legacy),) = fetch(
        box.db, "SELECT blob_id, content FROM attachment WHERE item_id = :i", i=item_id
    )
    assert blob_id is not None and legacy is None
    assert stored_body(box.db, blob_id) == data
    with session_scope(box.db.factory) as session:
        (file,) = row(session, Item, item_id).attachments
        assert file.content == data


def test_a_file_that_is_none_is_no_blob_and_one_that_is_empty_is_the_empty_blob(box: Box) -> None:
    item_id = make_item(box, b"Subject: x\r\n\r\nb", (None, b""))
    rows = fetch(
        box.db,
        "SELECT a.blob_id, b.size FROM attachment a LEFT JOIN blob b ON b.id = a.blob_id "
        "WHERE a.item_id = :i ORDER BY a.attach_number",
        i=item_id,
    )
    assert rows == [(None, None), (rows[1][0], 0)]
    with session_scope(box.db.factory) as session:
        none, empty = row(session, Item, item_id).attachments
        assert none.content is None
        assert empty.content == b""


# --------------------------------------------------------------------------- #
# A pending value
# --------------------------------------------------------------------------- #


def test_a_constructor_keyword_and_an_unattached_object_keep_their_bytes() -> None:
    item = Item(mime_blob=b"Subject: x\r\n\r\nb")
    file = Attachment(name="f", content=b"data")
    queued = OutboundMessage(mime_blob=b"queued")
    assert item.mime_blob == b"Subject: x\r\n\r\nb"
    assert file.content == b"data"
    assert queued.mime_blob == b"queued"
    assert Item().mime_blob is None and Attachment().content is None
    item.mime_blob = None
    assert item.mime_blob is None


def test_an_outbound_message_is_never_none() -> None:
    queued = OutboundMessage()
    assert queued.mime_blob == b""
    with pytest.raises(TypeError, match="never None"):
        queued.mime_blob = None
    with pytest.raises(TypeError, match="bytes or None"):
        queued.mime_blob = "text"  # ty: ignore[invalid-assignment]


def test_bytes_like_values_are_taken_as_bytes() -> None:
    item = Item()
    item.mime_blob = bytearray(b"A: b\r\n\r\n")
    assert item.mime_blob == b"A: b\r\n\r\n" and isinstance(item.mime_blob, bytes)
    item.mime_blob = memoryview(b"C: d\r\n\r\n")
    assert item.mime_blob == b"C: d\r\n\r\n" and isinstance(item.mime_blob, bytes)


def test_the_flush_that_writes_a_new_row_stores_its_pending_message_in_the_same_flush(
    box: Box,
) -> None:
    statements: list[str] = []
    event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    with session_scope(box.db.factory) as session:
        item = create_item(
            session,
            folder=row(session, Folder, box.inbox_id),
            subject="s",
            mime_blob=b"Subject: x\r\n\r\nbody",
        )
        assert item.mime_body_id is not None, "the flush stored it"
        inserts = [s for s in statements if s.startswith("INSERT INTO blob")]
        assert len(inserts) == 2  # the blob, then its bytes
    assert fetch(box.db, "SELECT count(*) FROM blob") == [(1,)]


def test_an_assignment_to_a_stored_row_is_stored_by_the_next_flush(box: Box) -> None:
    item_id = make_item(box, b"Subject: one\r\n\r\nfirst body")
    old_body = columns_of(box.db, item_id)["mime_body_id"]
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: two\r\n\r\nsecond body"
        assert item.mime_blob == b"Subject: two\r\n\r\nsecond body", "read back before the flush"
        session.flush()
        assert item.mime_head == b"Subject: two\r\n\r\n"
        assert item.mime_len == len(b"Subject: two\r\n\r\nsecond body")
    stored = columns_of(box.db, item_id)
    assert stored["mime_body_id"] != old_body
    assert stored_body(box.db, stored["mime_body_id"]) == b"second body"
    # the first body lost its only reference: it is garbage awaiting a reclaim
    assert fetch(box.db, "SELECT refs FROM blob WHERE id = :i", i=old_body) == [(0,)]


def test_assigning_the_same_bytes_again_changes_nothing_stored(box: Box) -> None:
    raw = b"Subject: x\r\n\r\nbody"
    item_id = make_item(box, raw)
    before = (columns_of(box.db, item_id), fetch(box.db, "SELECT id, refs FROM blob"))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = raw
    assert (columns_of(box.db, item_id), fetch(box.db, "SELECT id, refs FROM blob")) == before


def test_assigning_none_clears_the_message(box: Box) -> None:
    item_id = make_item(box, b"Subject: x\r\n\r\nbody")
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = None
        assert item.mime_blob is None
    assert columns_of(box.db, item_id) == {
        "mime_head": None,
        "mime_body_id": None,
        "mime_len": None,
        "mime_blob": None,
    }
    with session_scope(box.db.factory) as session:
        assert row(session, Item, item_id).mime_blob is None


def test_a_file_assigned_over_a_stored_one_is_stored_by_the_next_flush(box: Box) -> None:
    item_id = make_item(box, b"Subject: x\r\n\r\nb", (b"first",))
    with session_scope(box.db.factory) as session:
        (file,) = row(session, Item, item_id).attachments
        file.content = b"second"
    with session_scope(box.db.factory) as session:
        (file,) = row(session, Item, item_id).attachments
        assert file.content == b"second"


def test_only_the_new_and_the_changed_rows_are_stored(box: Box) -> None:
    """A pending value of a row that was taken out of the session, or deleted, is not stored."""
    item_id = make_item(box, b"Subject: x\r\n\r\nb")
    blobs = fetch(box.db, "SELECT count(*) FROM blob")
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: expunged\r\n\r\nnever stored"
        session.expunge(item)
        session.flush()
        stray = Item(mime_blob=b"Subject: never added\r\n\r\nnever stored")
        assert stray.mime_blob is not None
        session.flush()
    assert fetch(box.db, "SELECT count(*) FROM blob") == blobs
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        with session.no_autoflush:  # (deleting loads the item's rows, and any load flushes)
            item.mime_blob = b"Subject: deleted\r\n\r\nnever stored"
            session.delete(item)
        session.flush()
    assert fetch(box.db, "SELECT count(*) FROM blob") == blobs
    assert fetch(box.db, "SELECT count(*) FROM item WHERE id = :i", i=item_id) == [(0,)]


def test_an_object_added_later_is_stored_then(box: Box) -> None:
    item_id = make_item(box, b"Subject: x\r\n\r\nb")
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: later\r\n\r\nlater body"
        session.expunge(item)
        session.flush()
        session.add(item)
    assert stored_body(box.db, columns_of(box.db, item_id)["mime_body_id"]) == b"later body"


def test_a_rollback_takes_a_pending_value_with_the_other_changes(box: Box) -> None:
    raw = b"Subject: x\r\n\r\nbody"
    item_id = make_item(box, raw)
    with box.db.factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: pending\r\n\r\npending body"
        session.rollback()
        assert item.mime_blob == raw
    assert columns_of(box.db, item_id)["mime_len"] == len(raw)


def test_a_rollback_after_the_flush_takes_the_stored_value_and_what_the_row_held(box: Box) -> None:
    raw = b"Subject: x\r\n\r\nbody"
    item_id = make_item(box, raw)
    with box.db.factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: flushed\r\n\r\nflushed body"
        session.flush()
        session.rollback()
        assert item.mime_blob == raw
    assert fetch(box.db, "SELECT count(*) FROM blob") == [(1,)]


def test_an_expire_and_a_refresh_take_what_was_assigned_and_what_was_read(box: Box) -> None:
    raw = b"Subject: x\r\n\r\nbody"
    item_id = make_item(box, raw)
    with box.db.factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        assert item.mime_blob == raw and Item.mime_blob.held(item)
        session.expire(item)
        assert not Item.mime_blob.held(item)
        item.mime_blob = b"Subject: pending\r\n\r\npending"
        session.refresh(item)
        assert not Item.mime_blob.held(item) and item.mime_blob == raw
        # an expire of other columns leaves the bytes alone, and of those that say where they are
        # takes what was read
        assert Item.mime_blob.held(item)
        session.expire(item, ["subject"])
        assert Item.mime_blob.held(item)
        session.expire(item, ["mime_body_id"])
        assert not Item.mime_blob.held(item)


def test_an_instance_in_two_sessions_reads_what_each_has_stored(box: Box) -> None:
    """A reader on the read-only engine (the writing engine takes the write lock at the first
    statement of a session, so there is one writer at a time) keeps what it read until it
    expires."""
    item_id = make_item(box, b"Subject: x\r\n\r\none")
    reader = create_read_session_factory(create_read_only_engine(box.db.url))
    with reader() as second, box.db.factory() as first:
        b = second.get(Item, item_id)
        assert b is not None and b.mime_blob == b"Subject: x\r\n\r\none"
        a = first.get(Item, item_id)
        assert a is not None
        a.mime_blob = b"Subject: x\r\n\r\ntwo"
        first.commit()
        assert b.mime_blob == b"Subject: x\r\n\r\none", "what the second session read"
        second.rollback()  # (its snapshot ends; the instance is expired)
        assert b.mime_blob == b"Subject: x\r\n\r\ntwo"


def test_a_detached_instance_that_holds_nothing_cannot_be_read_and_one_that_does_can(
    box: Box,
) -> None:
    raw = b"Subject: x\r\n\r\nbody"
    item_id = make_item(box, raw, (b"data",))
    item_two_id = make_item(box, raw)
    with box.db.factory() as session:
        item = session.get(Item, item_id)
        assert item is not None
        session.expunge(item)
        with pytest.raises(DetachedInstanceError):
            item.mime_blob  # noqa: B018 - the deferred header block cannot load
        two = session.get(Item, item_two_id)
        assert two is not None and two.mime_blob == raw
        session.expunge(two)
        assert two.mime_blob == raw, "what it read stays with it"


# --------------------------------------------------------------------------- #
# What an instance keeps of what it stored
# --------------------------------------------------------------------------- #


def test_a_small_message_stays_on_its_row_and_a_large_one_does_not(box: Box) -> None:
    small, large = b"Subject: x\r\n\r\nb", SHAPES["a body of 300 KiB"]
    with session_scope(box.db.factory) as session:
        inbox = session.get(Folder, box.inbox_id)
        assert inbox is not None
        a = create_item(session, folder=inbox, mime_blob=small)
        b = create_item(session, folder=inbox, mime_blob=large)
        assert Item.mime_blob.held(a) and not Item.mime_blob.held(b)
        assert a.mime_blob == small and b.mime_blob == large
        assert Item.mime_blob.held(b), "and a read keeps it, as a loaded column does"
        Item.mime_blob.forget(b)
        assert not Item.mime_blob.held(b)


def test_a_flush_with_a_large_blob_in_it_keeps_none_of_its_rows_bytes(box: Box) -> None:
    """The old code let go of every blob of a flush that wrote a large one: a message with a large
    file is a large message, and its small parts go with it."""
    with session_scope(box.db.factory) as session:
        inbox = session.get(Folder, box.inbox_id)
        assert inbox is not None
        item = create_item(
            session,
            folder=inbox,
            mime_blob=b"Subject: x\r\n\r\nsmall",
            attachments=[
                Attachment(name="a", content=b"small", size=5),
                Attachment(name="b", content=random_bytes(LARGE), size=LARGE),
            ],
        )
        assert not Item.mime_blob.held(item)
        assert not any(Attachment.content.held(a) for a in item.attachments)


def test_hold_puts_bytes_the_caller_has_on_a_row_and_forget_lets_them_go(box: Box) -> None:
    large = SHAPES["a body of 300 KiB"]
    item_id = make_item(box, large, (random_bytes(LARGE),))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        (file,) = item.attachments
        statements: list[str] = []
        event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
        Item.mime_blob.hold(item, large)
        Attachment.content.hold(file, b"held")
        assert item.mime_blob == large and file.content == b"held"
        assert not [s for s in statements if "blob" in s or "mime_head" in s]
        Item.mime_blob.forget(item)
        Attachment.content.forget(file)
        assert item.mime_blob == large and file.content == random_bytes(LARGE)


def test_holding_puts_the_bytes_of_a_delivery_back_for_the_length_of_the_block(box: Box) -> None:
    large = SHAPES["a body of 300 KiB"]
    with session_scope(box.db.factory) as session:
        inbox = session.get(Folder, box.inbox_id)
        assert inbox is not None
        file = Attachment(name="f", content=random_bytes(LARGE), size=LARGE)
        item = create_item(session, folder=inbox, mime_blob=large, attachments=[file])
        statements: list[str] = []
        event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
        with holding(item, large, [(file, random_bytes(LARGE))]):
            assert item.mime_blob is large
            assert file.content == random_bytes(LARGE)
            assert not statements, "nothing was read from the store"
        assert not Item.mime_blob.held(item) and not Attachment.content.held(file)


def test_holding_leaves_what_a_row_holds_already_as_it_is(box: Box) -> None:
    small = b"Subject: x\r\n\r\nb"
    with session_scope(box.db.factory) as session:
        inbox = session.get(Folder, box.inbox_id)
        assert inbox is not None
        item = create_item(session, folder=inbox, mime_blob=small)
        assert Item.mime_blob.held(item)
        with holding(item, small, []):
            pass
        assert Item.mime_blob.held(item), "it was the row's own, not the block's"


# --------------------------------------------------------------------------- #
# The readers by row id, and what they give of each form
# --------------------------------------------------------------------------- #


def both_forms(box: Box, raw: bytes | None, files: tuple[bytes | None, ...] = ()) -> dict[str, int]:
    """The same message and files as a row in each form: ``{"new": id, "legacy": id}``."""
    new = make_item(box, raw, files)
    with session_scope(box.db.factory) as session:
        legacy = legacy_item(session, box.mailbox_id, box.inbox_id, raw)
        for data in files:
            legacy_file(session, legacy, data)
    return {"new": new, "legacy": legacy}


@pytest.mark.parametrize("form", ["new", "legacy"])
@pytest.mark.parametrize("shape", [*SMALL, *BIG])
def test_read_row_gives_the_message_of_a_row_in_either_form(
    box: Box, shape: str, form: str
) -> None:
    raw = SHAPES[shape]
    ids = both_forms(box, raw)
    with session_scope(box.db.factory) as session:
        assert Item.mime_blob.read_row(session, ids[form]) == raw
        item = session.get(Item, ids[form])
        assert item is not None and item.mime_blob == raw


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_read_row_of_a_row_that_is_not_there_or_has_no_message_is_none(box: Box, form: str) -> None:
    ids = both_forms(box, None)
    with session_scope(box.db.factory) as session:
        assert Item.mime_blob.read_row(session, ids[form]) is None
        assert Item.mime_blob.read_row(session, 999_999) is None
        assert Attachment.content.read_row(session, 999_999) is None


@pytest.mark.parametrize("form", ["new", "legacy"])
@pytest.mark.parametrize("shape", [*SMALL, *BIG])
def test_read_head_row_gives_what_the_code_before_gave_of_a_stored_message(
    box: Box, shape: str, form: str
) -> None:
    """The whole message under 256 KiB, else the start up to the first CRLF CRLF or LF LF in the
    first mebibyte, else the whole: the header block ``mime_head`` is a prefix of, and no more."""
    raw = SHAPES[shape]
    ids = both_forms(box, raw)
    with session_scope(box.db.factory) as session:
        assert Item.mime_blob.read_head_row(session, ids[form]) == old_head(raw)


def test_read_head_row_goes_past_a_head_that_dkimpy_ends_and_the_block_rule_does_not(
    box: Box,
) -> None:
    """``mime_head`` ends at LF CRLF; the header block ends at the CRLF CRLF further on."""
    raw = b"Subject: x\nTo: y\n\r\nmore: header\r\n\r\n" + b"b" * (300 * KIB)
    item_id = make_item(box, raw)
    assert columns_of(box.db, item_id)["mime_head"] == b"Subject: x\nTo: y\n\r\n"
    with session_scope(box.db.factory) as session:
        head = Item.mime_blob.read_head_row(session, item_id)
    assert head == b"Subject: x\nTo: y\n\r\nmore: header\r\n\r\n" == old_head(raw)


def test_read_head_row_of_a_message_with_a_blank_line_beyond_the_first_mebibyte_is_the_whole(
    box: Box,
) -> None:
    raw = b"Subject: x\r\n" + b"X: " + b"y" * (MIB + 100) + b"\r\n\r\nbody"
    item_id = make_item(box, raw)
    with session_scope(box.db.factory) as session:
        assert Item.mime_blob.read_head_row(session, item_id) == raw == old_head(raw)


@pytest.mark.parametrize("offset", [-5, -4, -3, -2, -1, 0, 1])
def test_read_head_row_finds_a_block_that_straddles_a_piece_it_reads(box: Box, offset: int) -> None:
    """The head is read 64 KiB of the body at a time; the blank line is placed on every side of the
    end of the first piece."""
    prefix = b"Subject: x\nTo: y\n\r\n"  # a head dkimpy ends and the block rule does not
    start = len(prefix) + blobio.HEAD_STEP + offset
    raw = prefix + b"c" * (start - len(prefix)) + b"\r\n\r\n" + b"b" * (300 * KIB)
    item_id = make_item(box, raw)
    with session_scope(box.db.factory) as session:
        assert Item.mime_blob.read_head_row(session, item_id) == old_head(raw)


def test_read_head_row_agrees_with_the_old_rule_over_blocks_placed_anywhere(box: Box) -> None:
    @settings(max_examples=60, deadline=None, database=None)
    @given(
        lead=st.integers(0, 70_000),
        gap=st.sampled_from([b"\n\n", b"\r\n\r\n", b"\n\r\n", b"\r\n\n"]),
        after=st.integers(0, 70_000),
        flavour=st.sampled_from([b"\r\n", b"\n"]),
    )
    def check(lead: int, gap: bytes, after: int, flavour: bytes) -> None:
        raw = b"Subject: x" + flavour + b"X: " + b"c" * lead + gap + b"d" * after + b"\r\n\r\n"
        raw += b"z" * max(0, LARGE + 1 - len(raw))
        item_id = make_item(box, raw)
        with session_scope(box.db.factory) as session:
            assert Item.mime_blob.read_head_row(session, item_id) == old_head(raw)

    check()


@pytest.mark.parametrize("form", ["new", "legacy"])
@pytest.mark.parametrize("size", [0, 1, 100, 4096, 16384, 300 * KIB])
def test_prefix_row_is_the_first_bytes_of_the_message_whichever_form(
    box: Box, size: int, form: str
) -> None:
    for shape in ("a body", "the head at the limit", "a body of 300 KiB", "empty", "header only"):
        raw = SHAPES[shape]
        ids = both_forms(box, raw)
        with session_scope(box.db.factory) as session:
            assert Item.mime_blob.prefix_row(session, ids[form], size) == raw[:size], shape


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_file_prefix_and_a_missing_prefix(box: Box, form: str) -> None:
    ids = both_forms(box, b"Subject: x\r\n\r\nb", (random_bytes(300 * KIB),))
    with session_scope(box.db.factory) as session:
        (file,) = row(session, Item, ids[form]).attachments
        assert Attachment.content.prefix_row(session, file.id, 50) == random_bytes(300 * KIB)[:50]
        assert Item.mime_blob.prefix_row(session, 999_999, 50) is None


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_instance_prefix_reads_what_it_holds_or_the_start_of_what_is_stored(
    box: Box, form: str
) -> None:
    raw = SHAPES["a body of 300 KiB"]
    ids = both_forms(box, raw)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, ids[form])
        assert item is not None
        statements: list[str] = []
        event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
        assert Item.mime_blob.prefix(item, 4096) == raw[:4096]
        assert not Item.mime_blob.held(item), "and nothing was put on the instance"
        assert not any(
            "SELECT blob_data" in s or s.startswith("SELECT item.mime_blob") for s in statements
        )
        assert item.mime_blob == raw
        assert Item.mime_blob.prefix(item, 10) == raw[:10]
        assert Item.mime_blob.prefix(Item(), 10) is None


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_read_parts_gives_the_head_and_the_body_not_joined(box: Box, form: str) -> None:
    ids = both_forms(box, b"Subject: x\r\n\r\nthe body")
    with session_scope(box.db.factory) as session:
        parts = Item.mime_blob.read_parts(session, ids[form])
        assert parts is not None
        head, body = parts
        assert head + body == b"Subject: x\r\n\r\nthe body"
        assert (head, body) == (
            (b"Subject: x\r\n\r\n", b"the body") if form == "new" else (head, b"")
        )
        assert Item.mime_blob.read_parts(session, 999_999) is None


@pytest.mark.parametrize("shape", ["empty", "header only", "a body", "a body of 300 KiB"])
def test_size_sql_is_the_length_of_the_message_in_either_form(box: Box, shape: str) -> None:
    raw = SHAPES[shape]
    ids = both_forms(box, raw, (b"", b"x" * 1000))
    none = both_forms(box, None)
    with session_scope(box.db.factory) as session:
        for form in ("new", "legacy"):
            assert session.scalar(
                select(Item.mime_blob.size_sql()).where(Item.id == ids[form])
            ) == len(raw)
            assert (
                session.scalar(
                    select(func.sum(Attachment.content.size_sql())).where(
                        Attachment.item_id == ids[form]
                    )
                )
                == 1000
            )
            assert (
                session.scalar(select(Item.mime_blob.size_sql()).where(Item.id == none[form]))
                is None
            )


# --------------------------------------------------------------------------- #
# Laziness
# --------------------------------------------------------------------------- #


def recorded(db: Db) -> list[str]:
    statements: list[str] = []
    event.listen(db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    return statements


def test_loading_items_selects_no_header_block_and_no_body(box: Box) -> None:
    make_item(box, SHAPES["a body of 300 KiB"], (random_bytes(300 * KIB),))
    statements = recorded(box.db)
    with session_scope(box.db.factory) as session:
        items = session.scalars(select(Item)).all()
        assert items
    words = " ".join(s for s in statements if s.lstrip().startswith("SELECT")).replace(",", " ")
    for column in ("mime_head", "mime_blob", "blob_data", "content "):
        # (a whole column name: ``item.content_change_number`` is not ``item.content``)
        assert column not in words.split(), column
        assert not re.search(rf"item\.{column.strip()}\b(?!_)", words), column
    assert "item.mime_body_id" in words and "item.mime_len" in words


def test_an_items_attachments_load_no_file(box: Box) -> None:
    item_id = make_item(box, SHAPES["a body"], (random_bytes(300 * KIB), b"small"))
    statements = recorded(box.db)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        assert [a.name for a in item.attachments] == ["f0", "f1"]
    words = " ".join(s for s in statements if s.lstrip().startswith("SELECT"))
    assert not re.search(r"attachment\.content\b(?!_)", words) and "blob_data" not in words
    assert "attachment.blob_id" in words


def test_a_read_mark_of_a_message_reads_nothing_of_it(box: Box) -> None:
    item_id = make_item(box, SHAPES["a body of 300 KiB"], (random_bytes(300 * KIB),))
    statements = recorded(box.db)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        update_item(session, item, is_read=True)
    sql = " ".join(statements)
    assert "blob_data" not in sql and "mime_head" not in sql
    updates = [s for s in statements if s.startswith("UPDATE item ")]
    assert len(updates) == 1 and "is_read" in updates[0] and "mime_" not in updates[0]


def test_a_row_without_a_message_is_asked_about_once(box: Box) -> None:
    """An item with no MIME (a contact, a task) costs the database two statements the first time
    its message is read (the header block's column, then the old column) and none after, as a
    column that is loaded as NULL costs none."""
    item_id = make_item(box, None)
    statements = recorded(box.db)
    with session_scope(box.db.factory) as session:
        item = row(session, Item, item_id)
        before = len(statements)
        assert item.mime_blob is None
        first = len(statements) - before
        assert item.mime_blob is None and item.mime_blob is None
        assert (first, len(statements) - before - first) == (2, 0), statements[before:]


needs_sqlite_memory = pytest.mark.skipif(
    not sqlite_memory_available(), reason="SQLite's memory cannot be read here"
)


def read_mark_allocation(db: Db, item_id: int) -> int:
    """The most Python and SQLite held above where they stood while ``update_item`` marked the item
    read and the transaction committed."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        with lock_probe() as probe, session_scope(db.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            update_item(session, item, is_read=True)
        python = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    memory = probe.sqlite_memory()
    assert memory is not None
    return python + memory.growth


@needs_sqlite_memory
@pytest.mark.parametrize("mib", [8, 45])
def test_a_read_mark_of_a_large_message_allocates_under_a_mebibyte(box: Box, mib: int) -> None:
    """The row used to hold the message, so any UPDATE of it read the whole message to build the
    record again (123 MiB of memory for 45 MiB of mail); the row holds its header block and a
    number now."""
    raw = b"Subject: big\r\nContent-Type: text/plain\r\n\r\n" + (b"a" * 70 + b"\r\n") * (
        mib * MIB // 72
    )
    item_id = make_item(box, raw)
    allocated = read_mark_allocation(box.db, item_id)
    assert allocated < MIB, f"{allocated / MIB:.2f} MiB for a read mark of {len(raw) / MIB:.0f} MiB"


# --------------------------------------------------------------------------- #
# The write set: blob_data is written by blobio.write_blob
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("size", "kind"), [(LARGE - 1, BOUND), (LARGE, BLOB_IO)])
def test_a_body_reaches_blob_data_by_blob_io_from_256_kib_and_bound_below_it(
    box: Box, size: int, kind: str
) -> None:
    head = b"Subject: x\r\n\r\n"
    body, data = random_bytes(size, 1).replace(b"\n", b"x"), random_bytes(size, 2)
    with write_set() as writes:
        make_item(box, head + body, (data,))
    assert writes.written("blob_data", "data", kinds=kind) == 2 * size
    other = BLOB_IO if kind == BOUND else BOUND
    assert writes.written("blob_data", "data", kinds=other) == 0
    assert writes.written("item", "mime_head") == len(head)
    assert writes.written("item", "mime_blob") == 0 and writes.written("attachment", "content") == 0
    assert all(w.table != "outbound_message" for w in writes.writes)


def test_the_same_bytes_are_written_once_whoever_asks(box: Box) -> None:
    body = random_bytes(LARGE + 10, 3)
    raw = b"Subject: x\r\n\r\n" + body.replace(b"\n", b"y")
    with write_set() as writes:
        make_item(box, raw, (body,))
        make_item(box, raw, (body,))
        with session_scope(box.db.factory) as session:
            session.add(OutboundMessage(envelope_from="a@b", envelope_to="[]", mime_blob=raw))
    assert writes.written("blob_data", "data") == len(raw) - 14 + len(body)
    assert writes.written("outbound_message", "mime_head") == 14
    assert fetch(box.db, "SELECT count(*) FROM blob") == [(2,)]
    # (the body is the two items' and the queued row's; the file the two items')
    assert sorted(fetch(box.db, "SELECT refs FROM blob")) == [(2,), (3,)]


# --------------------------------------------------------------------------- #
# A mutant per rule
# --------------------------------------------------------------------------- #


def check_the_rules(db: Db, box: Box) -> list[str]:
    """What is wrong with the accessor's rules, in words: an empty list when they all hold. The
    rules are the ones the tests above hold each to, boiled down to one pass, so that a mutant is
    put in place and found by the same look."""
    problems: list[str] = []

    def expect(condition: bool, what: str) -> None:
        if not condition:
            problems.append(what)

    # the split: where the head ends, what the body is, the length, the join
    for shape in (
        "a body",
        "a bare LF then a CRLF",
        "empty",
        "no blank line",
        "a blank line first",
    ):
        raw = SHAPES[shape]
        item_id = make_item(box, raw)
        stored = columns_of(db, item_id)
        head, body = expected_split(raw)
        expect(
            stored["mime_head"] == head, f"{shape}: the head is not where the definition ends it"
        )
        expect(stored["mime_len"] == len(raw), f"{shape}: mime_len is not the length")
        expect(
            stored_body(db, stored["mime_body_id"]) == (body or None), f"{shape}: the body differs"
        )
        with session_scope(db.factory) as session:
            expect(
                Item.mime_blob.read_row(session, item_id) == raw,
                f"{shape}: the join is not the message",
            )
    # an oversize header: stored with an empty head, and its readers go to the body
    big = SHAPES["a head of 300 KiB"]
    item_id = make_item(box, big)
    expect(columns_of(db, item_id)["mime_head"] == b"", "an oversize head is not stored empty")
    with session_scope(db.factory) as session:
        expect(
            Item.mime_blob.read_head_row(session, item_id) == old_head(big),
            "an empty head does not fall back to the body",
        )
    straddle = b"Subject: x\nTo: y\n\r\nmore: header\r\n\r\n" + b"b" * (300 * KIB)
    item_id = make_item(box, straddle)
    with session_scope(db.factory) as session:
        expect(
            Item.mime_blob.read_head_row(session, item_id) == old_head(straddle),
            "a head that is a prefix of the block is taken for the block",
        )
    # a pending value is stored, in a new row and in a changed one
    item_id = make_item(box, b"Subject: one\r\n\r\nfirst")
    with session_scope(db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = b"Subject: two\r\n\r\nsecond"
    with session_scope(db.factory) as session:
        expect(
            row(session, Item, item_id).mime_blob == b"Subject: two\r\n\r\nsecond",
            "a pending value of a changed row is not stored",
        )
    # a row of the previous release's form is read, and an assignment leaves it for the new
    with session_scope(db.factory) as session:
        old = legacy_item(session, box.mailbox_id, box.inbox_id, b"Subject: old\r\n\r\nold")
        old_file = legacy_file(session, old, b"old file")
        queued = legacy_outbound(session, b"queued\r\n\r\nold")
    with session_scope(db.factory) as session:
        expect(
            row(session, Item, old).mime_blob == b"Subject: old\r\n\r\nold",
            "a legacy message is not read",
        )
        expect(
            row(session, Attachment, old_file).content == b"old file", "a legacy file is not read"
        )
        expect(
            row(session, OutboundMessage, queued).mime_blob == b"queued\r\n\r\nold",
            "a legacy row is not read",
        )
        row(session, Item, old).mime_blob = b"Subject: new\r\n\r\nnew"
    stored = columns_of(db, old)
    expect(
        stored["mime_blob"] is None and stored["mime_head"] is not None, "a rewrite stays legacy"
    )
    # a file's NULL is not an empty blob
    item_id = make_item(box, b"Subject: x\r\n\r\nb", (None, b""))
    with session_scope(db.factory) as session:
        none, empty = row(session, Item, item_id).attachments
        expect(none.content is None, "a file that is NULL is read as something")
        expect(empty.content == b"", "an empty file is read as nothing")
    # a large message is not kept on its row once stored
    with session_scope(db.factory) as session:
        inbox = row(session, Item, item_id).folder
        large = create_item(session, folder=inbox, mime_blob=SHAPES["a body of 300 KiB"])
        expect(not Item.mime_blob.held(large), "a large message is kept on its row")
    return problems


def test_the_rules_hold(box: Box) -> None:
    assert check_the_rules(box.db, box) == []


@contextlib.contextmanager
def replaced(owner: Any, name: str, value: Any) -> Iterator[None]:
    """``owner.name`` replaced by ``value`` for the length of the block."""
    original = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, original)


def wrong_split() -> contextlib.AbstractContextManager[None]:
    real = blobstore.split_mime

    def split(raw: bytes | memoryview) -> tuple[bytes, memoryview]:
        head, _body = real(raw)
        return head[:-1], memoryview(raw)[max(len(head) - 1, 0) :]

    return replaced(blobstore, "split_mime", split)


def the_block_rule_for_the_split() -> contextlib.AbstractContextManager[None]:
    def split(raw: bytes | memoryview) -> tuple[bytes, memoryview]:
        data = bytes(raw)
        ends = [e for e in (data.find(b"\r\n\r\n"), data.find(b"\n\n")) if 0 <= e <= HEAD_MAX]
        if not ends:
            return b"", memoryview(data)
        cut = min(ends) + (4 if data[min(ends)] == 13 else 2)
        return data[:cut], memoryview(data)[cut:]

    return replaced(blobstore, "split_mime", split)


def a_cut_past_the_limit() -> contextlib.AbstractContextManager[None]:
    """The first blank line wherever it is, the limit on the head forgotten."""

    def split(raw: bytes | memoryview) -> tuple[bytes, memoryview]:
        data = bytes(raw)
        match = blobstore._BLANK_LINE.search(data)  # noqa: SLF001
        cut = 0 if match is None else match.end()
        return data[:cut], memoryview(data)[cut:]

    return replaced(blobstore, "split_mime", split)


def the_join_order() -> contextlib.AbstractContextManager[None]:
    return replaced(blobstore, "join_mime", lambda head, body: bytes(body) + bytes(head))


def an_empty_head_is_no_headers() -> contextlib.AbstractContextManager[None]:
    real = accessor_module.MessageBytes.read_head_row

    def read_head_row(self: Any, session: Session, row_id: int) -> bytes | None:
        if self._form(session, row_id)[0] == b"":
            return b""
        return real(self, session, row_id)

    return replaced(accessor_module.MessageBytes, "read_head_row", read_head_row)


def the_head_is_the_block() -> contextlib.AbstractContextManager[None]:
    return replaced(accessor_module, "_ends_a_block", lambda head: True)


@contextlib.contextmanager
def a_pending_value_is_not_stored() -> Iterator[None]:
    event.remove(Session, "before_flush", accessor_module._persist_pending)
    try:
        yield
    finally:
        event.listen(Session, "before_flush", accessor_module._persist_pending)


@contextlib.contextmanager
def a_changed_row_is_not_looked_at() -> Iterator[None]:
    """Only the rows that are new are stored: the rows of ``session.dirty`` are left out."""
    real = accessor_module._persist_pending

    class Fresh:
        """The session as the listener sees it, with nothing changed in it."""

        def __init__(self, session: Session) -> None:
            self._session = session
            self.new = session.new
            self.dirty: tuple[()] = ()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._session, name)

    def only_new(session: Session, context: object, instances: object) -> None:
        real(Fresh(session), context, instances)  # ty: ignore[invalid-argument-type]

    event.remove(Session, "before_flush", real)
    event.listen(Session, "before_flush", only_new)
    try:
        yield
    finally:
        event.remove(Session, "before_flush", only_new)
        event.listen(Session, "before_flush", real)


def a_legacy_row_is_not_read() -> contextlib.AbstractContextManager[None]:
    @contextlib.contextmanager
    def both() -> Iterator[None]:
        with (
            replaced(blobio, "read_legacy", lambda *a, **k: None),
            replaced(accessor_module.MessageBytes, "_load_legacy", lambda self, obj: None),
        ):
            yield

    return both()


def _with_persist(change: Callable[[Callable[..., None]], Callable[..., None]]) -> Any:
    return replaced(accessor_module, "_persist", change(accessor_module._persist))  # noqa: SLF001


def a_file_that_is_empty_is_none() -> contextlib.AbstractContextManager[None]:
    def change(real: Callable[..., None]) -> Callable[..., None]:
        def persist(session: Session, obj: object, accessor: Any, value: bytes | None) -> None:
            file = accessor.layout.head is None
            real(session, obj, accessor, None if value == b"" and file else value)

        return persist

    return _with_persist(change)


def a_file_that_is_none_is_empty() -> contextlib.AbstractContextManager[None]:
    def change(real: Callable[..., None]) -> Callable[..., None]:
        def persist(session: Session, obj: object, accessor: Any, value: bytes | None) -> None:
            file = accessor.layout.head is None
            real(session, obj, accessor, b"" if value is None and file else value)

        return persist

    return _with_persist(change)


def a_wrong_length() -> contextlib.AbstractContextManager[None]:
    def change(real: Callable[..., None]) -> Callable[..., None]:
        def persist(session: Session, obj: object, accessor: Any, value: bytes | None) -> None:
            real(session, obj, accessor, value)
            if accessor.layout.length and value is not None:
                setattr(obj, accessor.layout.length, len(value) - 1)

        return persist

    return _with_persist(change)


def the_old_column_is_kept() -> contextlib.AbstractContextManager[None]:
    def change(real: Callable[..., None]) -> Callable[..., None]:
        def persist(session: Session, obj: object, accessor: Any, value: bytes | None) -> None:
            before = getattr(obj, accessor.layout.legacy, None) if accessor.layout.head else None
            real(session, obj, accessor, value)
            if before is not None:
                setattr(obj, accessor.layout.legacy, before)

        return persist

    return _with_persist(change)


def a_large_message_is_kept() -> contextlib.AbstractContextManager[None]:
    return replaced(blobio, "is_large", lambda size: size >= 10 * MIB)


MUTANTS: dict[str, Callable[[], contextlib.AbstractContextManager[None]]] = {
    "a wrong split point (the head is cut a byte short)": wrong_split,
    "the header block's rule for the split (dkimpy also ends it at a bare LF then a CRLF)": (
        the_block_rule_for_the_split
    ),
    "a split that forgets the limit on the head": a_cut_past_the_limit,
    "the join in the wrong order": the_join_order,
    "an empty head read as no headers (no fall back to the body)": an_empty_head_is_no_headers,
    "the head taken for the header block": the_head_is_the_block,
    "a pending value that is not stored": a_pending_value_is_not_stored,
    "a changed row that is not looked at (only the new are stored)": a_changed_row_is_not_looked_at,
    "a legacy row that is not read": a_legacy_row_is_not_read,
    "an empty file stored as NULL": a_file_that_is_empty_is_none,
    "a NULL file stored as the empty blob": a_file_that_is_none_is_empty,
    "a wrong mime_len": a_wrong_length,
    "the old column kept when a row is rewritten": the_old_column_is_kept,
    "a large message kept on its row": a_large_message_is_kept,
}


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            name,
            marks=pytest.mark.no_blob_audit(
                reason="writes a wrong mime_len on purpose, which the audit of every test database "
                "finds as well"
            ),
        )
        if name == "a wrong mime_len"
        else name
        for name in MUTANTS
    ],
)
def test_a_mutant_of_a_rule_is_found(box: Box, name: str) -> None:
    """Each rule broken on purpose, in place for the length of one pass of :func:`check_the_rules`:
    something is noticed (a finding, or the code that checks being unable to go on)."""
    with MUTANTS[name]():
        try:
            problems = check_the_rules(box.db, box)
        except Exception as error:  # noqa: BLE001 - a broken rule may break what reads the rows
            problems = [f"the check could not go on: {type(error).__name__}"]
    assert problems, f"nothing noticed of: {name}"
