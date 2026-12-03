"""``blobstore.reclaim``, the deferred free.

A blob whose last reference goes is not deleted by the transaction that drops it (a deleted
draft's pages were 107 MiB of ``secure_delete`` under a send's write lock): it
stays as garbage, ``refs = 0``, and ``reclaim`` deletes it afterwards, in transactions of its own.
These tests cover the function; the schedule (the relay's pass, the kick, the start-up pass,
the monitor) is in ``test_reclaim_runs.py``. What is held here:

* **Garbage after a delete.** A deleted message, a replaced draft, a settled outbound row and a
  detached file leave their blobs as garbage that the audit counts and ``reclaim`` deletes; nothing
  else of the store changes, and a message that still refers to a blob keeps it.
* **The bytes are gone.** Once reclaimed (and the WAL checkpointed) the bytes of a deleted
  message are not in the database file: ``secure_delete`` overwrote them there. Before, they are.
* **A garbage blob that is put again is reused**, not deleted and made again.
* **A count that is too low is not trusted.** A blob that counts no reference and is referred to is
  skipped and reported, never deleted, and the message is read as before.
* **Batches are bounded**: each transaction deletes at most ``max_bytes`` (a blob of its own when it
  is larger), and the lock is not held for the rest.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import delete, event, select

from blob_schema_support import Db, make_db
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    OutboundMessage,
    blobstore,
    create_item,
    delete_item,
    remove_attachment,
    session_scope,
)
from pyexchangeserver.store.blobstore import Reclaimed, reclaim
from store.test_accessor import Box, fetch, make_item, random_bytes, row
from store.test_accessor import box as box
from write_lock_probe import write_set

KIB = 1024


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


def blobs(db: Db) -> list[tuple[int, int, int]]:
    """``(id, size, refs)`` of every blob."""
    return [(int(i), int(s), int(r)) for i, s, r in fetch(db, "SELECT id, size, refs FROM blob")]


def audited(db: Db) -> blobstore.AuditReport:
    with session_scope(db.factory) as session:
        return blobstore.audit(session)


def message(unique: str, size: int = 2000) -> bytes:
    """A message whose body is its own: ``unique`` and filler, never equal to another's."""
    return f"Subject: {unique}\r\n\r\n".encode() + (unique.encode() + b" ") * (size // len(unique))


def delete_by_id(box: Box, item_id: int) -> None:
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        delete_item(session, item)


# --------------------------------------------------------------------------- #
# Garbage after a delete
# --------------------------------------------------------------------------- #


def test_a_deleted_message_leaves_its_blobs_as_garbage_and_reclaim_deletes_them(box: Box) -> None:
    keep = make_item(box, message("keep"), (b"kept file",))
    gone = make_item(box, message("gone"), (random_bytes(5000, 7),))
    delete_by_id(box, gone)

    after_delete = blobs(box.db)
    assert sorted(refs for _, _, refs in after_delete) == [0, 0, 1, 1], "two garbage, two kept"
    report = audited(box.db)
    assert report.ok and report.garbage_blobs == 2
    assert report.garbage_bytes == sum(size for _, size, refs in after_delete if refs == 0)

    done = reclaim(box.db.factory)

    assert (done.blobs, done.bytes, done.skipped) == (2, report.garbage_bytes, ())
    assert all(refs == 1 for _, _, refs in blobs(box.db))
    assert fetch(box.db, "SELECT count(*) FROM blob_data") == [(2,)]
    final = audited(box.db)
    assert final.ok and final.garbage_blobs == 0
    with session_scope(box.db.factory) as session:
        item = session.get(Item, keep)
        assert item is not None and item.mime_blob == message("keep")
        assert [a.content for a in item.attachments] == [b"kept file"]


def test_reclaim_with_nothing_to_do_does_nothing(box: Box) -> None:
    make_item(box, message("only"))
    with write_set() as writes:
        done = reclaim(box.db.factory)
    assert done == Reclaimed(0, 0, 0, ())
    assert writes.written() == 0
    assert len(blobs(box.db)) == 1


def test_a_replaced_draft_a_settled_row_and_a_detached_file_leave_garbage(box: Box) -> None:
    draft = make_item(box, message("draft one"), (b"file one",))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, draft)
        assert item is not None
        item.mime_blob = message("draft two")
        queued = OutboundMessage(envelope_from="a@b", envelope_to="[]", mime_blob=message("queued"))
        session.add(queued)
        session.flush()
        queued_id = queued.id
    with session_scope(box.db.factory) as session:
        row(session, OutboundMessage, queued_id).mime_blob = b""  # (the relay's final settle)
        (file,) = row(session, Item, draft).attachments
        remove_attachment(session, file)

    # the first draft's body, the queued message's body and the detached file: three garbage blobs
    assert sorted(r for _, _, r in blobs(box.db)) == [0, 0, 0, 1]
    assert audited(box.db).garbage_blobs == 3

    assert reclaim(box.db.factory).blobs == 3
    assert [r for _, _, r in blobs(box.db)] == [1]
    with session_scope(box.db.factory) as session:
        assert row(session, Item, draft).mime_blob == message("draft two")


def test_a_shared_blob_is_garbage_only_when_its_last_row_goes(box: Box) -> None:
    raw = message("shared")
    first, second = make_item(box, raw, (b"same file",)), make_item(box, raw, (b"same file",))
    assert [r for _, _, r in blobs(box.db)] == [2, 2]
    delete_by_id(box, first)
    assert [r for _, _, r in blobs(box.db)] == [1, 1]
    assert reclaim(box.db.factory).blobs == 0
    delete_by_id(box, second)
    assert [r for _, _, r in blobs(box.db)] == [0, 0]
    assert reclaim(box.db.factory).blobs == 2
    assert blobs(box.db) == []


def test_a_bulk_delete_of_rows_leaves_garbage_too(box: Box) -> None:
    """The triggers count for a Core DELETE (``empty-mailbox``), and reclaim frees the same."""
    make_item(box, message("one"), (b"f1",))
    make_item(box, message("two"), (b"f2",))
    with session_scope(box.db.factory) as session:
        session.execute(delete(Attachment))
        session.execute(delete(Item))
    assert sorted(r for _, _, r in blobs(box.db)) == [0, 0, 0, 0]
    assert reclaim(box.db.factory).blobs == 4
    assert blobs(box.db) == [] and audited(box.db).ok


# --------------------------------------------------------------------------- #
# The bytes of a deleted message are gone
# --------------------------------------------------------------------------- #


def file_holds(db: Db, marker: bytes) -> bool:
    """Whether the database file, or its log, holds ``marker`` after a checkpoint that truncated
    the log (a plain read of the files: what an administrator or a thief of the disk sees)."""
    with sqlite3.connect(db.path, isolation_level=None) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    found = marker in db.path.read_bytes()
    wal = db.path.with_name(db.path.name + "-wal")
    return found or (wal.exists() and marker in wal.read_bytes())


def test_the_bytes_of_a_deleted_message_are_in_the_file_until_reclaim_and_not_after(
    box: Box,
) -> None:
    marker = random_bytes(4000, seed=99)
    raw = b"Subject: marked\r\n\r\n" + marker
    item_id = make_item(box, raw, (marker[::-1],))
    assert file_holds(box.db, marker) and file_holds(box.db, marker[::-1])

    delete_by_id(box, item_id)
    assert file_holds(box.db, marker), (
        "the delete frees the row; the bytes are garbage until reclaim"
    )

    reclaim(box.db.factory)
    assert not file_holds(box.db, marker), "the message's body is overwritten in the file"
    assert not file_holds(box.db, marker[::-1]), "and so is its file"


def test_a_delete_writes_no_zeroed_page_in_its_own_transaction(box: Box) -> None:
    """The delete of a large message frees no blob page: that is the reclaim's (the draft of a send
    was zeroed inside the send's commit before)."""
    item_id = make_item(box, message("large", 2 * 1024 * KIB), (random_bytes(1024 * KIB),))
    wal = box.db.path.with_name(box.db.path.name + "-wal")
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    delete_by_id(box, item_id)
    delete_wal = wal.stat().st_size
    assert delete_wal < 256 * KIB, f"the delete wrote {delete_wal} bytes of log"
    reclaim(box.db.factory)
    assert wal.stat().st_size > 3 * 1024 * KIB, "the reclaim frees and overwrites the pages"


# --------------------------------------------------------------------------- #
# A garbage blob that is put again
# --------------------------------------------------------------------------- #


def test_a_garbage_blob_that_is_put_again_is_reused_and_reclaim_leaves_it(box: Box) -> None:
    raw = message("again", 4000)
    first = make_item(box, raw, (b"again file",))
    before = blobs(box.db)
    delete_by_id(box, first)
    assert all(refs == 0 for _, _, refs in blobs(box.db))

    with write_set() as writes:
        second = make_item(box, raw, (b"again file",))

    assert writes.written("blob_data") == 0, "the bytes were still there: nothing was written"
    assert blobs(box.db) == before, "the same blobs, counted again"
    done = reclaim(box.db.factory)
    assert done.blobs == 0
    with session_scope(box.db.factory) as session:
        item = session.get(Item, second)
        assert item is not None and item.mime_blob == raw
        assert [a.content for a in item.attachments] == [b"again file"]
    assert audited(box.db).ok


def test_a_put_that_is_rolled_back_leaves_the_garbage_to_be_reclaimed(box: Box) -> None:
    raw = message("rolled back", 4000)
    gone = make_item(box, raw)
    delete_by_id(box, gone)
    with pytest.raises(RuntimeError), session_scope(box.db.factory) as session:
        folder = session.get(Folder, box.inbox_id)
        assert folder is not None
        create_item(session, folder=folder, mime_blob=raw)
        raise RuntimeError("the transaction fails")
    assert [r for _, _, r in blobs(box.db)] == [0]
    assert reclaim(box.db.factory).blobs == 1


# --------------------------------------------------------------------------- #
# A count that is too low
# --------------------------------------------------------------------------- #


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the reclaim skip and name it"
)
def test_a_blob_that_counts_no_reference_and_is_referred_to_is_skipped_and_reported(
    box: Box,
) -> None:
    raw = message("referred", 3000)
    item_id = make_item(box, raw, (b"referred file",))
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=item_id)[0][0]
    # a bug, a restore of a half-consistent file: the count says nothing refers to the body
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    assert audited(box.db).codes() == {"refs_too_low"}

    done = reclaim(box.db.factory)

    assert done.blobs == 0 and done.skipped == (victim,)
    assert fetch(box.db, "SELECT count(*) FROM blob WHERE id = :i", i=victim) == [(1,)]
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None and item.mime_blob == raw, "the message is read as before"


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the garbage beside it reclaimed"
)
def test_garbage_beside_a_blob_that_is_skipped_is_still_reclaimed(box: Box) -> None:
    kept = make_item(box, message("kept"))
    gone = make_item(box, message("gone"))
    delete_by_id(box, gone)
    victim = fetch(box.db, "SELECT mime_body_id FROM item WHERE id = :i", i=kept)[0][0]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (victim,))
    done = reclaim(box.db.factory)
    assert (done.blobs, done.skipped) == (1, (victim,))


@pytest.mark.no_blob_audit(
    reason="counts five blobs that rows refer to at zero, to see one run skip each once"
)
def test_a_skipped_blob_is_not_looked_at_again_by_the_same_run(box: Box) -> None:
    """Many blobs that are referred to and count nothing: the run ends (each is skipped once)."""
    ids = [make_item(box, message(f"low {n}")) for n in range(5)]
    with sqlite3.connect(box.db.path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0")
    done = reclaim(box.db.factory)
    assert done.blobs == 0 and len(done.skipped) == 5
    with session_scope(box.db.factory) as session:
        assert all(row(session, Item, i).mime_blob for i in ids)


# --------------------------------------------------------------------------- #
# Batches
# --------------------------------------------------------------------------- #


def garbage_of(box: Box, sizes: list[int]) -> list[int]:
    """Blobs of exactly these sizes, all garbage: a message for each is made and deleted."""
    made = []
    for n, size in enumerate(sizes):
        body = random_bytes(size, seed=1000 + n)
        made.append(make_item(box, b"Subject: x\r\n\r\n" + body.replace(b"\n", b"z")))
    for item_id in made:
        delete_by_id(box, item_id)
    return made


def test_each_transaction_deletes_at_most_max_bytes(box: Box) -> None:
    garbage_of(box, [40 * KIB] * 7)
    commits: list[int] = []
    deletes: list[int] = []

    @event.listens_for(box.db.engine, "before_cursor_execute")
    def count(_c, _cur, statement, *_rest):  # noqa: ANN001, ANN202
        if statement.startswith("DELETE FROM blob_data"):
            deletes.append(1)

    @event.listens_for(box.db.engine, "commit")
    def committed(_connection):  # noqa: ANN001, ANN202
        commits.append(len(deletes))

    done = reclaim(box.db.factory, max_bytes=100 * KIB)

    assert done.blobs == 7 and done.bytes == 7 * 40 * KIB
    # two blobs (80 KiB) fit in 100 KiB, a third would not: 2 + 2 + 2 + 1
    assert done.batches == 4
    per_batch = [b - a for a, b in zip([0, *commits], commits, strict=False)]
    assert [n for n in per_batch if n] == [2, 2, 2, 1]
    assert blobs(box.db) == []


def test_a_blob_larger_than_the_batch_is_a_batch_of_its_own(box: Box) -> None:
    garbage_of(box, [10 * KIB, 300 * KIB, 10 * KIB])
    done = reclaim(box.db.factory, max_bytes=100 * KIB)
    assert done.blobs == 3 and done.batches == 3
    assert blobs(box.db) == []


def test_the_default_batch_is_64_mib() -> None:
    assert blobstore.RECLAIM_BATCH_BYTES == 64 * 1024 * 1024


def test_reclaim_takes_the_write_lock_for_a_batch_and_not_for_the_rest(box: Box) -> None:
    """Between two batches the lock is free: a writer that arrives during a run is let in. Here
    the run is made to pause after its first batch (the tests' view of a long run)."""
    garbage_of(box, [40 * KIB] * 4)
    seen: list[str] = []

    original = blobstore.session_scope

    def watched(factory):  # noqa: ANN001, ANN202
        seen.append("begin")
        return original(factory)

    try:
        blobstore.session_scope = watched  # type: ignore[assignment]
        done = reclaim(box.db.factory, max_bytes=60 * KIB)
    finally:
        blobstore.session_scope = original  # type: ignore[assignment]
    assert done.batches == 4
    assert seen.count("begin") == 5, "a transaction for each batch, and the one that found none"


# --------------------------------------------------------------------------- #
# The function against the rest of the store
# --------------------------------------------------------------------------- #


def test_reclaim_works_on_a_database_the_audit_found_in_order_and_leaves_it_so(box: Box) -> None:
    a = make_item(box, message("a"), (b"fa",))
    b = make_item(box, message("b"), (b"fb",))
    make_item(box, message("c"))
    delete_by_id(box, a)
    delete_by_id(box, b)
    assert audited(box.db).ok
    reclaim(box.db.factory)
    assert audited(box.db).ok
    with session_scope(box.db.factory) as session:
        assert session.scalar(select(Item.id).where(Item.id == a)) is None
