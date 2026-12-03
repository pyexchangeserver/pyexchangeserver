"""The writers share what they have.

Since the accessor the same bytes are stored once, whoever writes them: a body or a file is found in
the blob store by its SHA-256. What was left is the work of finding them. Every row that holds a
message or a file had its bytes cut and hashed in the session's flush, which is inside the write
transaction, once per row: an EAS SendMail of 45 MiB hashed its body three times and each file
twice under the lock (19 hashes, 284 MiB), an inbound message to three mailboxes three times (27
hashes, 330 MiB), and a SendItem hashed the files of a draft whose bytes the store held already.

A writer that has the bytes before its transaction now hashes them there, once, and carries the
result to every row that holds them: ``item.mime_blob = Mime(raw)`` (the message cut at its blank
line, its body hashed) and ``attachment.content = Blob(data)``. The flush puts what it is given
without hashing it again. These tests pin:

* **the carried value** (accessor and store): put by the digest it carries, never hashed again;
  ``= raw`` is hashed by the flush as before; a read gives the bytes back; the other kind is a
  ``TypeError``; a blob that a reclaim took between the read and the commit is written again from
  the bytes the object holds; a digest never goes with bytes that are not its own (the reading's
  ``Carried``), and each rule has a mutant that is found;
* **per path** (every send path, the rule sends, the meetings and the OOF reply,
  the web's drafts and uploads, EWS CreateAttachment): no large SHA-256 runs inside a write
  transaction but where the bytes are first made there (the section "Where the bytes are first
  made inside the lock" names each such path and why), the store takes one digest for each
  distinct body and file however many rows hold them, and afterwards it holds exactly one blob for
  each, ``refs`` equal to the rows that refer to it, and the audit is clean;
* **a reference where a row holds the bytes already** (``copy_item``; the files of a forwarded
  message): no byte is read or hashed or written, in both forms of the rows (the store's and the
  previous release's).

The write set per path is in ``test_gates.py`` (``BOUNDS``), where the figures of
the accessor were (``WRITES_NOW``).

Which of these fail on 0e0be4f: see the item's report. The tests that need ``Mime``, ``as_stored``
or ``Carried`` fail at their first line there; the per-path tests of the hash fail on the
assertion that names the hashes under the lock.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import random
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

import one_reading_scenarios as sc
from legacy_store_support import to_legacy
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import Carried, deliver, prepare_delivery, store_delivery
from pyexchangeserver.smtp.submission import commit_submission, prepare_submission
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    blobstore,
    copy_item,
    create_item,
    create_user,
    delete_item,
    remove_attachment,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store import (
    accessor as accessor_module,
)
from pyexchangeserver.store.blobstore import Blob, Mime, as_stored
from pyexchangeserver.store.models import Blob as BlobRow
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from sending.test_after_the_commit import (
    create_meeting,
    enable_oof,
    long_text,
    note_from,
    smtp_in,
)
from sending.test_after_the_commit import env as env  # noqa: F401 - the world of a meeting
from sending.test_ews_attachments import blob_of, create_xml, file_xml
from sending.test_gates import EXTRA_PATHS
from sending.test_gates import rig_for as rig_for  # noqa: F401 - the fixture of every path
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_one_reading import (
    ALICE,
    BOB,
    CAROL,
    DORA,
    KIB,
    PATHS,
    Maker,
    Rig,
    World,
    _ews_body,
    _ews_post,
    _inbound_send,
    _web_draft,
    ews_id,
    inbound_message,
    mailbox_of,
    make_world,
    photos_message,
    store,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from write_lock_probe import LockProbe, WriteSet, lock_probe, write_set

#: A large hash, for these tests: a file of a 1 MiB message is about 100 KiB decoded and its body
#: 1.3 MiB.
HASH_THRESHOLD = 32 * KIB

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")


# --------------------------------------------------------------------------- #
# The carried value
# --------------------------------------------------------------------------- #


def message_of(size: int, *, seed: int = 1) -> bytes:
    """A message with a header block and a body of ``size`` bytes (random text, CRLF lines)."""
    rng = random.Random(seed)
    body = b"".join(rng.randbytes(60).hex().encode() + b"\r\n" for _ in range(max(1, size // 122)))[
        :size
    ]
    return b"From: a@example.com\r\nTo: b@example.com\r\nSubject: s\r\n\r\n" + body


@dataclass
class Box:
    """A database with a mailbox, and the folder to put messages in."""

    factory: sessionmaker[Session]
    mailbox_id: int
    inbox_id: int


@pytest.fixture
def box(factory: sessionmaker[Session]) -> Box:
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw", display_name="Alice")
        session.flush()
        assert user.mailbox is not None
        mailbox_id = user.mailbox.id
        inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        return Box(factory, mailbox_id, inbox.id)


def inbox(session: Session, box: Box) -> Folder:
    folder = session.get(Folder, box.inbox_id)
    assert folder is not None
    return folder


def blob_rows(factory: sessionmaker[Session]) -> dict[int, tuple[int, int]]:
    """``{blob id: (size, refs)}``."""
    with session_scope(factory) as session:
        return {
            int(i): (int(size), int(refs))
            for i, size, refs in session.execute(select(BlobRow.id, BlobRow.size, BlobRow.refs))
        }


def hashed_inside(probe: LockProbe) -> list[int]:
    return [op.size for op in probe.hashes() if op.in_write_transaction]


def hashed_outside(probe: LockProbe) -> list[int]:
    return [op.size for op in probe.hashes() if not op.in_write_transaction]


@pytest.mark.parametrize("size", [3 * KIB, 300 * KIB], ids=["bound", "blob-io"])
def test_a_carried_message_is_put_by_the_digest_it_carries_and_not_hashed_again(
    box: Box, size: int
) -> None:
    """The writer hashes the message once, before its transaction, and gives the same ``Mime`` to
    every row that holds it: three rows are one blob, and nothing is hashed in the transaction."""
    raw = message_of(size)
    with lock_probe(threshold=KIB) as probe:
        carried = Mime(raw)
        with session_scope(box.factory) as session:
            folder = inbox(session, box)
            for n in range(3):
                create_item(session, folder=folder, subject=f"copy {n}", mime_blob=carried)

    assert hashed_inside(probe) == []
    assert hashed_outside(probe) == [len(raw) - len(carried.head)], "one hash, of the body"
    (blob,) = blob_rows(box.factory).values()
    assert blob == (len(raw) - len(carried.head), 3)
    with session_scope(box.factory) as session:
        items = session.scalars(select(Item).order_by(Item.id)).all()
        assert [Item.mime_blob.read_row(session, item.id) for item in items] == [raw] * 3


@pytest.mark.parametrize("size", [3 * KIB, 300 * KIB], ids=["bound", "blob-io"])
def test_bytes_assigned_as_before_are_cut_and_hashed_by_the_flush(box: Box, size: int) -> None:
    """``item.mime_blob = raw`` is the contract every other caller has: the flush hashes it, once
    for each row, and the store still holds one blob."""
    raw = message_of(size)
    with lock_probe(threshold=KIB) as probe, session_scope(box.factory) as session:
        folder = inbox(session, box)
        for n in range(3):
            create_item(session, folder=folder, subject=f"copy {n}", mime_blob=raw)

    body = len(raw) - len(Mime(raw).head)
    assert hashed_inside(probe) == [body] * 3
    assert list(blob_rows(box.factory).values()) == [(body, 3)]


#: Messages the cut is made differently of: nothing, a header block alone, no blank line, a blank
#: line first, LF ends and a bare LF before a CRLF, a header block longer than the row keeps, a
#: large body.
SHAPES: dict[str, bytes] = {
    "empty": b"",
    "a header block alone": b"Subject: x\r\n\r\n",
    "no blank line": b"Subject: x\r\nTo: y@example.com",
    "a blank line first": b"\r\nno headers at all\r\n",
    "LF ends": b"Subject: x\n\nthe body\n",
    "a bare LF then a CRLF": b"Subject: x\nTo: y\n\r\nmore: header\r\n\r\nthe body\r\n",
    "a head of 300 KiB": b"X-Pad: " + b"f" * (300 * KIB) + b"\r\n\r\nthe body\r\n",
    "a body of 300 KiB": b"Subject: x\r\n\r\n" + b"b" * (300 * KIB),
}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_a_carried_message_is_stored_exactly_as_the_same_bytes_are(box: Box, shape: str) -> None:
    """The rows a ``Mime`` makes are the rows its bytes make, whatever the cut: the same header
    block, length and body blob (a body is found by its digest, so the two rows share it)."""
    raw = SHAPES[shape]
    with session_scope(box.factory) as session:
        folder = inbox(session, box)
        by_bytes = create_item(session, folder=folder, subject="bytes", mime_blob=raw)
        by_mime = create_item(session, folder=folder, subject="mime", mime_blob=Mime(raw))
        columns = [
            (
                bytes(row.mime_head) if row.mime_head is not None else None,
                row.mime_body_id,
                row.mime_len,
            )
            for row in (by_bytes, by_mime)
        ]
        assert columns[0] == columns[1], shape
        assert by_mime.mime_blob == raw
    with session_scope(box.factory) as session:
        report = blobstore.audit(session, deep=True)
    assert report.ok, report.lines()


@pytest.mark.parametrize("size", [3 * KIB, 300 * KIB], ids=["bound", "blob-io"])
def test_a_carried_file_is_put_by_its_digest_and_not_hashed_again(box: Box, size: int) -> None:
    data = random.Random(7).randbytes(size)
    with lock_probe(threshold=KIB) as probe:
        carried = Blob(data)
        with session_scope(box.factory) as session:
            folder = inbox(session, box)
            for n in range(3):
                create_item(
                    session,
                    folder=folder,
                    subject=f"copy {n}",
                    attachments=[Attachment(name="f.bin", content=carried, size=len(data))],
                )

    assert hashed_inside(probe) == []
    assert hashed_outside(probe) == [size]
    assert list(blob_rows(box.factory).values()) == [(size, 3)]
    with session_scope(box.factory) as session:
        files = session.scalars(select(Attachment)).all()
        assert [Attachment.content.read_row(session, f.id) for f in files] == [data] * 3


def test_a_carried_value_reads_back_as_the_bytes_before_and_after_the_flush(box: Box) -> None:
    raw, data = message_of(5 * KIB), random.Random(3).randbytes(5 * KIB)
    mime, blob = Mime(raw), Blob(data)
    with session_scope(box.factory) as session:
        item = Item(mime_blob=mime)
        file = Attachment(name="f", content=blob, size=len(data))
        assert item.mime_blob == raw and file.content == data, "pending: the bytes it was made of"
        assert item.mime_blob is raw and file.content is data, "the very bytes, no copy"
        item.mailbox_id, item.folder_id = box.mailbox_id, box.inbox_id
        item.mid, item.added_to_folder_cn, item.change_number = 99, 1, 1
        item.attachments.append(file)
        session.add(item)
        session.flush()
        assert item.mime_blob == raw and file.content == data, "stored, a small one is kept"


def test_a_mime_is_for_a_message_and_a_blob_for_a_file(box: Box) -> None:
    with pytest.raises(TypeError, match="takes a Mime"):
        Item(mime_blob=Blob(b"x"))
    with pytest.raises(TypeError, match="takes a Blob"):
        Attachment(content=Mime(b"x"))
    with pytest.raises(TypeError, match="takes a Mime"):
        OutboundMessage(mime_blob=Blob(b"x"))


def test_a_mime_is_made_of_its_bytes_and_nothing_else() -> None:
    raw = message_of(2 * KIB)
    mime = Mime(raw)
    assert mime.body is not None
    assert mime.raw is raw and bytes(mime.head) + bytes(mime.body.view()) == raw
    assert mime.body.sha256 == hashlib.sha256(raw[len(mime.head) :]).digest()
    assert len(mime) == len(raw) and mime.is_of(raw) and mime.is_of(bytes(raw))
    assert not mime.is_of(raw + b"x") and not mime.is_of(b"")
    for refused in (bytearray(raw), memoryview(raw), "text", None):
        with pytest.raises(TypeError):
            Mime(refused)  # ty: ignore[invalid-argument-type]
    with pytest.raises(AttributeError):
        mime.raw = b"other"
    assert Mime(b"Subject: only a header\r\n\r\n").body is None, "an empty body is no blob"
    assert Mime(b"").body is None and Mime(b"").head == b""


def test_a_blob_knows_the_bytes_it_was_made_of() -> None:
    data = random.Random(1).randbytes(4 * KIB)
    blob = Blob(data)
    assert blob.is_of(data) and blob.is_of(bytes(data)) and blob.is_of(memoryview(data))
    assert not blob.is_of(data[:-1]) and not blob.is_of(data[:-1] + b"x") and not blob.is_of(b"")
    cut = Blob(memoryview(data)[100:])
    assert cut.is_of(data[100:]) and not cut.is_of(data)


def test_as_stored_gives_the_carried_object_only_for_the_bytes_it_was_made_of() -> None:
    raw = message_of(2 * KIB)
    mime = Mime(raw)
    assert as_stored(raw, mime) is mime
    assert as_stored(bytes(raw), mime) is mime, "equal bytes are the same message"
    other = message_of(2 * KIB, seed=2)
    assert as_stored(other, mime) is other, "a Mime of other bytes is not used"
    assert as_stored(raw, None) is raw
    assert as_stored(None, mime) is None, "no message is no message"


@pytest.mark.parametrize("what", ["a message", "a file"])
def test_a_carried_blob_whose_blob_a_reclaim_took_is_stored_again(box: Box, what: str) -> None:
    """Design 5.6: a blob made or found before the lock is never taken to be there at the commit.
    The first transaction stores the bytes and is deleted; a reclaim takes the blob; the second
    commit carries the same object and writes the bytes again, and the row is right."""
    raw, data = message_of(300 * KIB), random.Random(5).randbytes(300 * KIB)
    mime, blob = Mime(raw), Blob(data)
    with session_scope(box.factory) as session:
        folder = inbox(session, box)
        first = create_item(
            session,
            folder=folder,
            mime_blob=mime if what == "a message" else None,
            attachments=[Attachment(name="f", content=blob, size=len(data))]
            if what == "a file"
            else (),
        )
        first_id = first.id
    stored = blob_rows(box.factory)
    assert len(stored) == 1
    with session_scope(box.factory) as session:
        delete_item(session, session.get(Item, first_id))  # ty: ignore[invalid-argument-type]
    assert blobstore.reclaim(box.factory).blobs == 1
    assert blob_rows(box.factory) == {}, "the reclaim took it, between the read and the commit"

    with lock_probe(threshold=KIB) as probe, session_scope(box.factory) as session:
        folder = inbox(session, box)
        again = create_item(
            session,
            folder=folder,
            mime_blob=mime if what == "a message" else None,
            attachments=[Attachment(name="f", content=blob, size=len(data))]
            if what == "a file"
            else (),
        )
        again_id = again.id

    assert hashed_inside(probe) == [], "written again from the bytes it holds, not hashed"
    (size, refs) = next(iter(blob_rows(box.factory).values()))
    assert (size, refs) == ((len(raw) - len(mime.head)) if what == "a message" else len(data), 1)
    with session_scope(box.factory) as session:
        if what == "a message":
            assert Item.mime_blob.read_row(session, again_id) == raw
        else:
            (file,) = session.scalars(select(Attachment)).all()
            assert Attachment.content.read_row(session, file.id) == data
        report = blobstore.audit(session, deep=True)
    assert report.ok, report.lines()


def raw_with_files(count: int = 2, each: int = 40 * KIB) -> bytes:
    return photos_message(count * each * 4 // 3 + 2 * KIB, photos=count, seed=11)


def test_a_reading_gives_a_row_the_blob_of_the_bytes_the_file_holds_now() -> None:
    """``Carried.file``: the blob a reading made of a file is handed out only while the file holds
    the very bytes it was made of. A file whose bytes were put away and back (an LF client's
    message sets its files aside while the wire copy is read) or replaced is given as the bytes it
    holds, and the flush hashes those: a digest never goes with other bytes than its own."""
    prepared = prepare_delivery(raw_with_files())
    (first, second) = prepared.parsed.attachments
    carried = prepared.carried
    blob = carried.file(first)
    assert isinstance(blob, Blob) and blob.is_of(first.content)
    assert isinstance(carried.file(second), Blob)

    original = first.content
    first.content = b"other bytes"  # replaced after it was hashed
    assert carried.file(first) == b"other bytes" and not isinstance(carried.file(first), Blob)
    first.content = original
    assert carried.file(first) is blob, "the bytes are back: so is the blob"
    first.content = bytes(original)  # equal bytes, another object
    assert carried.file(first) is blob


def test_a_reading_gives_the_message_only_while_it_is_the_message_it_hashed() -> None:
    raw = raw_with_files()
    prepared = prepare_delivery(raw)
    assert prepared.carried.message(raw) is prepared.carried.mime
    other = raw + b"X"
    assert prepared.carried.message(other) is other
    bare = prepare_delivery(raw, carry=False)
    assert bare.carried.mime is None and bare.carried.message(raw) is raw
    assert bare.carried.file(bare.parsed.attachments[0]) == bare.parsed.attachments[0].content
    bare.carry()
    assert bare.carried.mime is not None and isinstance(
        bare.carried.file(bare.parsed.attachments[0]), Blob
    )


def test_a_copy_of_a_reading_carries_the_hashes_of_the_copies_of_its_files() -> None:
    """``copy.deepcopy`` of a prepared delivery (``test_send1_02`` checks that storing one leaves it
    as it was) makes other objects of its files, and the blobs follow them; the blobs and the
    ``Mime`` cannot change, so a copy of one is the value itself."""
    prepared = prepare_delivery(raw_with_files())
    twin = copy.deepcopy(prepared)
    assert twin == prepared and twin.carried is not prepared.carried
    assert twin.carried.mime is prepared.carried.mime
    for one, two in zip(prepared.parsed.attachments, twin.parsed.attachments, strict=True):
        assert one is not two
        assert isinstance(twin.carried.file(two), Blob)
        assert twin.carried.file(two) is prepared.carried.file(one)
    blob = prepared.carried.file(prepared.parsed.attachments[0])
    assert isinstance(blob, Blob) and prepared.carried.mime is not None
    for value in (blob, prepared.carried.mime):
        assert copy.copy(value) is value and copy.deepcopy(value) is value


def test_a_reading_hashes_what_it_is_given_once_and_a_wire_copy_is_given_its_mime() -> None:
    raw = raw_with_files()
    mime = Mime(raw)
    with lock_probe(threshold=KIB) as probe:
        prepared = prepare_delivery(raw, mime=mime)
    assert prepared.carried.mime is mime
    body = len(raw) - len(mime.head)
    sizes = Counter(op.size for op in probe.hashes())
    # (the parse layer takes a digest of the body of its own, to know that a copy shares a reading;
    # the message is not hashed a second time by the store's value: it was handed over)
    assert sizes[body] <= 1, sizes
    files = [len(file.content) for file in prepared.parsed.attachments]
    assert len(files) == 2 and body not in files
    assert sum(sizes[size] for size in set(files)) == 2, f"each file once: {sizes}"


def test_a_second_reading_of_the_same_photos_is_given_the_blobs_of_the_first() -> None:
    """EWS SendAndSaveCopy keeps the client's Bcc header on the Sent copy: a message of its own that
    holds the wire copy's photos. The photos are hashed once; only the second body is hashed."""
    raw = raw_with_files(count=3)
    first = prepare_delivery(raw)
    changed = raw.replace(b"Subject: Photos", b"Subject: Photos, with a Bcc", 1)
    assert changed != raw
    with lock_probe(threshold=KIB) as probe:
        second = prepare_delivery(changed, like=first)
    made = [op for op in probe.hashes() if op.stack[0].startswith("store/blobstore.py:__init__")]
    assert len(made) == 1, "the body of the second message"
    firsts, seconds = first.parsed.attachments, second.parsed.attachments
    assert len(firsts) == len(seconds) == 3
    for one, two in zip(firsts, seconds, strict=True):
        assert second.carried.file(two) is first.carried.file(one)
        assert isinstance(second.carried.file(two), Blob)
    assert second.carried.mime is not None and second.carried.mime is not first.carried.mime


def test_a_delivery_stores_the_bytes_a_file_holds_and_not_those_it_once_held(box: Box) -> None:
    """The mutant of ``Carried.file`` that skips its check is the failure this pins: the row would
    be stored with the bytes the blob was made of, under a file that says something else."""
    prepared = prepare_delivery(raw_with_files())
    file = prepared.parsed.attachments[0]
    file.content = b"replaced after the hash" + file.content[23:]
    with session_scope(box.factory) as session:
        target = session.get(Mailbox, box.mailbox_id)
        assert target is not None
        item = store_delivery(session, target, prepared, hooks=False)
        stored = [Attachment.content.read_row(session, a.id) for a in item.attachments]
        item_id = item.id
        assert stored[0] == file.content
        assert Item.mime_blob.read_row(session, item_id) == prepared.raw
        report = blobstore.audit(session, deep=True)
    assert report.ok, report.lines()


# -- a mutant of each rule is found --------------------------------------------------------------


def check_the_carried_rules(box: Box) -> list[str]:
    """What is wrong with the carried values' rules, in words (an empty list: all hold)."""
    problems: list[str] = []

    def expect(condition: bool, what: str) -> None:
        if not condition:
            problems.append(what)

    raw = raw_with_files()
    prepared = prepare_delivery(raw)
    first = prepared.parsed.attachments[0]
    # 1. a file that holds other bytes is given as them
    kept = first.content
    first.content = b"x" * len(kept)
    expect(prepared.carried.file(first) == b"x" * len(kept), "a stale blob is handed out")
    expect(
        not isinstance(prepared.carried.file(first), Blob), "a stale blob is handed out as a blob"
    )
    first.content = kept
    # 2. a Mime of other bytes is not the row's message
    expect(as_stored(raw + b"!", prepared.carried.mime) == raw + b"!", "a Mime of other bytes")
    # 3. what is stored under a digest is the bytes it is the digest of, and is read back whole
    with session_scope(box.factory) as session:
        folder = inbox(session, box)
        stored = create_item(session, folder=folder, mime_blob=Mime(raw), subject="m")
        stored_id = stored.id
        report = blobstore.audit(session, deep=True)
        expect(
            Item.mime_blob.read_row(session, stored_id) == raw, "a carried message is not read back"
        )
    expect(report.ok, f"the store disagrees with itself: {report.lines()}")
    # 4. the same message carried to a second row is the same blob
    with session_scope(box.factory) as session:
        folder = inbox(session, box)
        shared = Mime(raw)
        create_item(session, folder=folder, mime_blob=shared, subject="n")
        create_item(session, folder=folder, mime_blob=shared, subject="o")
        counts = [r for _s, r in blob_rows_in(session).values()]
    expect(max(counts, default=0) == 3 and len(counts) == 1, "a carried message is not one blob")
    # 5. the flush puts what it is given and hashes nothing
    with lock_probe(threshold=KIB) as probe:
        carried = Mime(raw)
        with session_scope(box.factory) as session:
            create_item(session, folder=inbox(session, box), mime_blob=carried, subject="p")
    expect(hashed_inside(probe) == [], "the flush hashes a carried message again")
    return problems


def blob_rows_in(session: Session) -> dict[int, tuple[int, int]]:
    return {
        int(i): (int(size), int(refs))
        for i, size, refs in session.execute(select(BlobRow.id, BlobRow.size, BlobRow.refs))
    }


def test_the_carried_rules_hold(box: Box) -> None:
    assert check_the_carried_rules(box) == []


@contextlib.contextmanager
def replaced(owner: Any, name: str, value: Any) -> Iterator[None]:
    original = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, original)


def a_file_given_whatever_it_holds() -> contextlib.AbstractContextManager[None]:
    def file(self: Carried, file: Any) -> Any:
        found = self._files.get(id(file))
        return found[1] if found is not None else file.content

    return replaced(Carried, "file", file)


def a_mime_given_whatever_it_was_made_of() -> contextlib.AbstractContextManager[None]:
    return replaced(blobstore, "as_stored", lambda raw, mime: raw if mime is None else mime)


def a_blob_that_is_always_of_the_bytes() -> contextlib.AbstractContextManager[None]:
    return replaced(Blob, "is_of", lambda self, data: True)


def a_mime_that_is_always_of_the_bytes() -> contextlib.AbstractContextManager[None]:
    return replaced(Mime, "is_of", lambda self, raw: True)


def a_flush_that_hashes_what_it_is_given() -> contextlib.AbstractContextManager[None]:
    real = accessor_module._persist

    def persist(session: Session, obj: object, accessor: Any, value: Any) -> None:
        real(session, obj, accessor, None if value is None else accessor_module._bytes_of(value))

    return replaced(accessor_module, "_persist", persist)


def a_mime_whose_body_is_the_whole_message() -> contextlib.AbstractContextManager[None]:
    real = Mime.__init__

    def init(self: Mime, raw: bytes) -> None:
        real(self, raw)
        object.__setattr__(self, "body", Blob(raw) if raw else None)  # (a digest of the head too)

    return replaced(Mime, "__init__", init)


MUTANTS: dict[str, Callable[[], contextlib.AbstractContextManager[None]]] = {
    "a file given whatever blob was made for it": a_file_given_whatever_it_holds,
    "a blob that is always of the bytes it is asked about": a_blob_that_is_always_of_the_bytes,
    "a Mime that is always of the bytes it is asked about": a_mime_that_is_always_of_the_bytes,
    "a flush that hashes a carried message again": a_flush_that_hashes_what_it_is_given,
    "a Mime whose body is the whole message": a_mime_whose_body_is_the_whole_message,
}


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            name,
            marks=pytest.mark.no_blob_audit(
                reason="this mutant stores a message whose head and body are not its length, "
                "which is the fault the check must find"
            ),
        )
        if name == "a Mime whose body is the whole message"
        else name
        for name in MUTANTS
    ],
)
def test_a_mutant_of_a_carried_rule_is_found(box: Box, name: str) -> None:
    with MUTANTS[name]():
        try:
            problems = check_the_carried_rules(box)
        except Exception as error:  # noqa: BLE001 - a broken rule may break what reads the rows
            problems = [f"the check could not go on: {type(error).__name__}"]
    assert problems, f"nothing noticed of: {name}"


# --------------------------------------------------------------------------- #
# Per path: nothing is hashed under the lock, and the store is right afterwards
# --------------------------------------------------------------------------- #

#: Every send path (the phone's, the Mac's, the web's, the MSA's, inbound, the
#: rule sends, the replies and forwards): none of them hashes a large message or file in a write
#: transaction. The paths that do, because their bytes are first made there, are the ones the
#: section "Where the bytes are first made inside the lock" below runs and names.
ALL_PATHS: dict[str, tuple[Maker, int]] = {**PATHS, **EXTRA_PATHS}

#: The paths whose message is a few hundred bytes (a reply is composed from a template and quotes
#: nothing large): nothing of the threshold's size is hashed on them at all.
SMALL = frozenset({"ews_reply_sendonly", "ews_reply_saved", "web_reply"})


@pytest.mark.parametrize("path", list(ALL_PATHS))
@big_body
async def test_no_path_hashes_a_message_or_a_file_under_the_lock(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """Every send path, at 1 MiB of photos, under the lock probe with a threshold of 32 KiB (a file
    is about 100 KiB): a SHA-256 of that size that runs while its thread holds a write transaction
    is named in the failure, with its call site."""
    maker, _parses = ALL_PATHS[path]
    rig = await rig_for(path, 1)
    send = await maker(rig)
    with lock_probe(threshold=HASH_THRESHOLD) as probe:
        await send.run()
    assert bool(probe.hashes()) != (path in SMALL), "the probe sees the hashing at all"
    probe.assert_no_hash_inside_lock()


def references_by_digest(factory: sessionmaker[Session]) -> dict[bytes, tuple[set[int], int]]:
    """For every blob a row refers to: the digest of its bytes (taken here, from the bytes the store
    gives back), the ids of the blobs that hold those bytes, and how many rows refer to them."""
    found: dict[bytes, tuple[set[int], int]] = {}
    with session_scope(factory) as session:
        references: list[int] = []
        references += [r for r in session.scalars(select(Item.mime_body_id)) if r is not None]
        references += [r for r in session.scalars(select(Attachment.blob_id)) if r is not None]
        references += [r for r in session.scalars(select(OutboundMessage.body_id)) if r is not None]
        for blob_id in references:
            digest = hashlib.sha256(blobstore.read(session, blob_id)).digest()
            ids, rows = found.get(digest, (set(), 0))
            found[digest] = (ids | {blob_id}, rows + 1)
    return found


def assert_the_store_is_right(factory: sessionmaker[Session], where: str) -> None:
    """Exactly one blob for each distinct body and each distinct file that a row refers to,
    ``refs`` equal to the rows that refer to it, the audit (deep: every digest is of its bytes)
    clean; and once the reclaim has run, no blob is left that nothing refers to."""
    expected = references_by_digest(factory)
    assert all(len(ids) == 1 for ids, _rows in expected.values()), (
        f"{where}: the same bytes are in two blobs"
    )
    blobstore.reclaim(factory)
    with session_scope(factory) as session:
        counts = {
            int(i): int(refs) for i, refs in session.execute(select(BlobRow.id, BlobRow.refs))
        }
        report = blobstore.audit(session, deep=True)
    assert report.ok, f"{where}: {report.lines()}"
    assert counts == {next(iter(ids)): rows for ids, rows in expected.values()}, (
        f"{where}: one blob per distinct body and file, refs equal to the rows"
    )


@pytest.mark.parametrize("path", list(ALL_PATHS))
@big_body
async def test_after_every_path_the_store_has_one_blob_for_each_distinct_body_and_file(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    maker, _parses = ALL_PATHS[path]
    rig = await rig_for(path, 1)
    send = await maker(rig)
    await send.run()
    assert_the_store_is_right(rig.world.factory, path)


#: How many SHA-256 digests the STORE takes on a path (a ``Blob`` made, directly or for a ``Mime``)
#: at 1 MiB of photos in eight: the body of the message and each of its files, once -- however many
#: rows hold them, and however many local recipients there are. EWS SendAndSaveCopy keeps the
#: client's Bcc header on the Sent copy, which is a message of its own: its body is hashed too, its
#: files are the wire copy's (the same photos, shared). The Mac's pair is two requests.
STORE_DIGESTS: dict[str, int] = {
    "eas_sendmail": 9,
    "eas_smartreply": 9,
    "eas_smartforward": 9,
    "ews_sendonly": 9,
    "ews_senditem": 9,
    "ews_senditem_edited": 9,
    "smtp_587": 9,
    "smtp_25": 9,
    "inbound_1": 9,
    "inbound_2": 9,
    "web_send": 9,
    "ews_sendandsave": 10,
    "ews_mac_pair": 18,
}


@pytest.mark.parametrize("path", list(STORE_DIGESTS))
@big_body
async def test_the_store_hashes_each_distinct_body_and_file_once_whoever_holds_them(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    maker, _parses = ALL_PATHS[path]
    rig = await rig_for(path, 1)
    send = await maker(rig)
    with lock_probe(threshold=HASH_THRESHOLD) as probe:
        await send.run()
    made = [op for op in probe.hashes() if op.stack[0].startswith("store/blobstore.py:__init__")]
    assert len(made) == STORE_DIGESTS[path], [op.describe() for op in made]
    assert not [op for op in made if op.in_write_transaction]


# --------------------------------------------------------------------------- #
# Where the bytes are first made inside the lock, they are hashed there
# --------------------------------------------------------------------------- #
#
# The rule is that no path hashes a large message or file under the lock, except
# where its bytes are first made there. These are the paths that do (none is a send's usual way;
# those that can be run cheaply are run below, so that the list is of what the code does and not
# of what is written about it):
#
# * ``deliver(session, mailbox, raw)``: a caller that holds only bytes and a session reads them
#   in its transaction (the dev seeding; a test; the first MIME of a new web draft whose save was
#   not planned or whose plan no longer stands);
# * a reading built by hand, with nothing carried (a test's ``PreparedDelivery(...)``);
# * a send whose wire copy was not read in advance (the guess that no copy would be stored was
#   wrong): the commit reads it, once, for every copy -- its files are hashed there, the message
#   is not (the submission's ``Mime`` is carried);
# * a preparation made again inside the transaction because a fact changed (the whole of it, as
#   before the phases existed), and a plan that no longer stands (a draft edited between the
#   phases: the upload, the save, EWS CreateAttachment and UpdateItem and EAS Sync's Add and Change
#   of a draft compose it from its rows in the transaction; the last three, and
#   the web's first save of a draft, have phases of their own, so they come here only when a plan
#   does not stand);
# * a meeting message, a REPLY and an OOF reply composed by a session that does not compose after
#   its commit (a test's, the dev seeding): the message is made in the transaction;
# * a retried inbound message: the duplicate check hashes the stored candidate with the same
#   Message-ID (only when there is one, in the last hour);
# * a row of the previous release's form that is copied or read for a send: its bytes are in its
#   old column, and are put into the store as the copy is made.


def test_deliver_with_bytes_and_no_preparation_hashes_them_in_its_transaction(box: Box) -> None:
    raw = raw_with_files(count=2, each=100 * KIB)
    with lock_probe(threshold=HASH_THRESHOLD) as probe, session_scope(box.factory) as session:
        mailbox = session.get(Mailbox, box.mailbox_id)
        assert mailbox is not None
        deliver(session, mailbox, raw, folder_role=SpecialFolder.INBOX, hooks=False)
    made = [op for op in probe.hashes() if op.stack[0].startswith("store/blobstore.py:__init__")]
    assert [op.in_write_transaction for op in made] == [True] * 3, "the body and two files, once"
    assert_the_store_is_right(box.factory, "deliver()")


def test_a_reading_built_by_hand_carries_nothing_and_the_flush_hashes_what_it_stores(
    box: Box,
) -> None:
    raw = raw_with_files(count=2, each=100 * KIB)
    bare = replace(prepare_delivery(raw), carried=Carried())
    assert bare.carried.mime is None
    with lock_probe(threshold=HASH_THRESHOLD) as probe, session_scope(box.factory) as session:
        mailbox = session.get(Mailbox, box.mailbox_id)
        assert mailbox is not None
        item = store_delivery(session, mailbox, bare, hooks=False)
        assert Item.mime_blob.read_row(session, item.id) == raw
    made = [op for op in probe.hashes() if op.stack[0].startswith("store/blobstore.py:__init__")]
    assert [op.in_write_transaction for op in made] == [True] * 3, "hashed by the flush, as ever"
    assert_the_store_is_right(box.factory, "a reading built by hand")


async def test_a_commit_that_reads_its_wire_copy_late_hashes_its_files_and_not_its_message(
    tmp_path: Path,
) -> None:
    """The guess that no copy would be stored was wrong: the commit makes the reading of the wire
    copy (whole-message work in the transaction, as it always was), and hashes the files it decodes
    there. The message is the submission's ``Mime``, hashed before: it is not hashed again."""
    world = make_world(tmp_path)
    try:
        raw = photos_message(500 * KIB, photos=3, to=BOB, seed=51)
        prepared = prepare_submission(raw, sender=ALICE, read_wire_copy=False)
        assert prepared.wire_reading is None and prepared.wire is not None
        with lock_probe(threshold=HASH_THRESHOLD) as probe, session_scope(world.factory) as session:
            commit_submission(
                session,
                mailbox_of(session, ALICE),
                prepared,
                client_id="c-2",
                save_to_sent=True,
            )
        made = [
            op for op in probe.hashes() if op.stack[0].startswith("store/blobstore.py:__init__")
        ]
        body = len(prepared.wire_mime) - len(prepared.wire.head)
        assert len(made) == 3 and all(op.in_write_transaction for op in made)
        assert body not in [op.size for op in made], "the files; the message was hashed before"
        assert_the_store_is_right(world.factory, "a late wire reading")
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


async def test_a_retried_inbound_message_is_found_by_hashing_the_stored_candidate(
    tmp_path: Path,
) -> None:
    """A message that arrives twice (the sender never saw our 250) is recognised by a digest of
    its content, which is compared with the one of the stored message that has the same Message-ID:
    the stored message is read and hashed in the transaction. It happens for a retry only; a digest
    from the store's own ``blob.sha256`` (the body's) is the way to do it without reading it, and is
    the same digest that a send made twice needs."""
    world = make_world(tmp_path)
    try:
        raw = inbound_message(500 * KIB, to=BOB, seed=61)
        await _inbound_send(world, raw, (BOB,))
        with lock_probe(threshold=HASH_THRESHOLD) as probe:
            await _inbound_send(world, raw, (BOB,))
        inside = [op for op in probe.hashes() if op.in_write_transaction]
        assert len(inside) == 1 and "smtp/duplicates.py" in inside[0].site
        with session_scope(world.factory) as session:
            assert session.scalar(select(func.count(Item.id)).where(Item.subject == "Photos")) == 1
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


# --------------------------------------------------------------------------- #
# A commit that finds its blobs gone
# --------------------------------------------------------------------------- #


async def test_a_send_whose_blobs_were_reclaimed_before_its_commit_stores_them_again(
    tmp_path: Path,
) -> None:
    """Design 5.6 for a whole send: the message is prepared (its wire bytes cut and hashed, its
    files hashed), a draft that holds the very same bytes is deleted and reclaimed, and the commit
    then finds nothing under the digests it carries: it writes the bytes again, from the objects,
    and every row is right (Bob's copy, the Sent copy and the queued message share one body, each
    file is held by the two copies) -- and nothing is hashed in the transaction."""
    world = make_world(tmp_path)
    try:
        raw = photos_message(400 * KIB, photos=3, to=f"{BOB}, {CAROL}", seed=21)
        prepared = prepare_submission(raw, sender=ALICE, read_wire_copy=True)
        with session_scope(world.factory) as session:
            alice = mailbox_of(session, ALICE)
            draft = deliver(session, alice, prepared.wire_mime, folder_role=SpecialFolder.DRAFTS)
            draft_id = draft.id
        assert len(blob_rows(world.factory)) == 4, "the draft holds the body and three files"
        with session_scope(world.factory) as session:
            delete_item(session, session.get(Item, draft_id))  # ty: ignore[invalid-argument-type]
        assert blobstore.reclaim(world.factory).blobs == 4
        assert blob_rows(world.factory) == {}

        with lock_probe(threshold=HASH_THRESHOLD) as probe, session_scope(world.factory) as session:
            commit_submission(
                session,
                mailbox_of(session, ALICE),
                prepared,
                client_id="c-1",
                save_to_sent=True,
            )
        assert hashed_inside(probe) == []
        with session_scope(world.factory) as session:
            copies = session.scalars(select(Item).where(Item.subject == "Photos")).all()
            assert len(copies) == 2
            for copy in copies:
                assert Item.mime_blob.read_row(session, copy.id) == prepared.wire_mime
                assert len(copy.attachments) == 3
            queued = session.scalars(select(OutboundMessage)).one()
            assert OutboundMessage.mime_blob.read_row(session, queued.id) == prepared.wire_mime
        assert_the_store_is_right(world.factory, "the commit after a reclaim")
        assert sorted(refs for _size, refs in blob_rows(world.factory).values()) == [2, 2, 2, 3]
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


# --------------------------------------------------------------------------- #
# A reference where a row holds the bytes already
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_copied_item_refers_to_the_blobs_of_its_source_and_keeps_all_it_had(
    tmp_path: Path, form: str
) -> None:
    """``copy_item``: in the store's form the copy is a header block and three integers, no byte of
    the message or of a file is read, hashed or written, and every blob is held once more; a row of
    the previous release's form has its bytes in its old columns, and the copy keeps the message and
    each file (read through the accessor, put into the store by the flush, as it ever was)."""
    world = make_world(tmp_path)
    try:
        raw = photos_message(600 * KIB, photos=4, to=ALICE, seed=33)
        source = store(world, raw, SpecialFolder.INBOX)
        if form == "legacy":
            assert to_legacy(world.factory)["item"] == 1
        with session_scope(world.factory) as session:
            row = session.get(Item, source.id)
            assert row is not None
            files = [Attachment.content.read_row(session, a.id) for a in row.attachments]
            dest = folder_by_role(session, row.mailbox_id, SpecialFolder.SENT)
            assert dest is not None
            before = {i: s for i, (s, _r) in blob_rows_in(session).items()}
            with lock_probe(threshold=HASH_THRESHOLD) as probe, write_set() as writes:
                copy = copy_item(session, row, dest)
            copy_id = copy.id
            kept = [a.id for a in copy.attachments]
        if form == "new":
            assert hashed_inside(probe) == []
            assert writes.written(*STORE_DATA) == 0
            assert writes.written("item", "mime_head") == len(Mime(raw).head)
            assert set(blob_rows(world.factory)) == set(before), "no blob was made"
            assert sorted(r for _s, r in blob_rows(world.factory).values()) == [2] * 5
        else:
            assert len(blob_rows(world.factory)) == 5, "the copy was put into the store, once"
            assert sorted(r for _s, r in blob_rows(world.factory).values()) == [1] * 5
        with session_scope(world.factory) as session:
            assert Item.mime_blob.read_row(session, copy_id) == raw
            assert [Attachment.content.read_row(session, a) for a in kept] == files
            assert Item.mime_blob.read_row(session, source.id) == raw
        assert_the_store_is_right(world.factory, f"copy_item, {form}")
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


STORE_DATA = ("blob_data", "data")


def forward_data(original: Item, *, keep: tuple[int, ...]) -> DraftData:
    return DraftData(
        compose_id=uuid4().hex,
        sender="",
        to=(Person("", BOB),),
        cc=(),
        bcc=(),
        subject="Fwd: Photos",
        body=drafts.clean_body("<p>See attached</p>"),
        forward_from=original.mid,
        forward_keep=keep,
    )


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_forward_draft_takes_the_originals_files_by_reference(tmp_path: Path, form: str) -> None:
    """The web's first save of a forward: the new draft's files are rows that refer to the blobs of
    the original's (read, composed from, and referred to in the same save), so that none of the
    originals' bytes is hashed or written by its transaction -- only the draft's own MIME is. A
    message of the previous release's form has no blob to refer to: its files are read and put."""
    world = make_world(tmp_path)
    try:
        raw = photos_message(600 * KIB, photos=4, to=ALICE, seed=34)
        original = store(world, raw, SpecialFolder.INBOX)
        if form == "legacy":
            to_legacy(world.factory)
        with session_scope(world.factory) as session:
            mailbox = mailbox_of(session, ALICE)
            mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
        data = forward_data(original, keep=(0, 1, 2, 3))
        with session_scope(world.read_factory) as session:
            facts = drafts.read_save(
                session, mailbox_id, user_id, data, mid=None, change_number=None, snapshot=True
            )
        assert facts.outcome is None and facts.forward is not None
        plan = drafts.plan_save(facts, data, wait=False)
        assert isinstance(plan, drafts.CreatePlan) and plan.cut is not None

        with (
            lock_probe(threshold=HASH_THRESHOLD) as probe,
            write_set() as writes,
            session_scope(world.factory) as session,
        ):
            outcome = drafts.write_save(
                session,
                mailbox_id,
                user_id,
                data,
                mid=None,
                change_number=None,
                forward=facts.forward,
                plan=plan,
            )
        assert outcome.status == "ok" and len(outcome.attachments) == 4
        if form == "new":
            assert hashed_inside(probe) == [], "the files are referred to, not hashed"
            body = len(plan.mime or b"") - len(plan.cut.head)
            assert writes.written(*STORE_DATA) <= body * 1.01, writes.describe()
            held = sorted(r for _s, r in blob_rows(world.factory).values())
            assert held.count(2) == 4 and held.count(1) == 2, held
        with session_scope(world.factory) as session:
            draft = session.scalar(select(Item).where(Item.subject == "Fwd: Photos"))
            assert draft is not None
            originals = session.scalars(select(Item).where(Item.mid == original.mid)).one()
            sent_files = {a.attach_number: a for a in originals.attachments}
            for file in draft.attachments:
                twin = sent_files[file.attach_number]
                assert Attachment.content.read_row(session, file.id) == (
                    Attachment.content.read_row(session, twin.id)
                )
                if form == "new":
                    assert file.blob_id == twin.blob_id
            assert Item.mime_blob.read_row(session, draft.id) == plan.mime
        assert_the_store_is_right(world.factory, f"a forward draft, {form}")
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


def test_a_forward_draft_whose_original_changed_since_it_was_planned_copies_the_files_it_has(
    tmp_path: Path,
) -> None:
    """The reference is taken from the original as it is in the transaction: a file the original
    lost after the plan was made is not in the draft (the files are copied again, from the rows as
    they are, as the code before did), and the draft has the files that are there, by reference."""
    world = make_world(tmp_path)
    try:
        original = store(
            world, photos_message(600 * KIB, photos=3, to=ALICE, seed=35), SpecialFolder.INBOX
        )
        with session_scope(world.factory) as session:
            mailbox = mailbox_of(session, ALICE)
            mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
        data = forward_data(original, keep=(0, 1, 2))
        with session_scope(world.read_factory) as session:
            facts = drafts.read_save(
                session, mailbox_id, user_id, data, mid=None, change_number=None, snapshot=True
            )
        plan = drafts.plan_save(facts, data, wait=False)
        with session_scope(world.factory) as session:  # the original loses a file meanwhile
            row = session.get(Item, original.id)
            assert row is not None
            remove_attachment(session, row.attachments[0])
        with session_scope(world.factory) as session:
            outcome = drafts.write_save(
                session,
                mailbox_id,
                user_id,
                data,
                mid=None,
                change_number=None,
                forward=facts.forward,
                plan=plan,
            )
        assert outcome.status == "ok" and len(outcome.attachments) == 2
        assert_the_store_is_right(world.factory, "a forward whose original changed")
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


# --------------------------------------------------------------------------- #
# A draft: an edit, an upload, EWS CreateAttachment
# --------------------------------------------------------------------------- #


def web_draft(world: World, *, files: int, each: int) -> tuple[int, int, DraftData, int]:
    """A web draft of ``files`` files of ``each`` bytes, saved and uploaded through the page's own
    writes: ``(mailbox id, user id, DraftData, mid)``."""
    mailbox_id, user_id, data, mid = _web_draft(world, 0, files=0, each=1)
    rng = random.Random(8)
    for n in range(files):
        with session_scope(world.factory) as session:
            added = drafts.add_file(
                session,
                mailbox_id,
                mid,
                name=f"IMG_{n:04d}.jpg",
                content_type="image/jpeg",
                content=rng.randbytes(each),
                change_number=None,
                cap=drafts.MAX_ATTACHMENTS_BYTES,
            )
        assert added.status == "ok"
    return mailbox_id, user_id, data, mid


def planned_upload(
    world: World, mailbox_id: int, mid: int, content: bytes, *, plan: bool = True
) -> tuple[drafts.DraftOutcome, LockProbe, WriteSet]:
    """One upload, with the phases of the route (the read, the plan with no session, the write), the
    write under the probes. ``plan`` False is a caller that has none: the write composes."""
    with session_scope(world.read_factory) as session:
        facts = drafts.read_upload(
            session,
            mailbox_id,
            mid,
            size=len(content),
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
            snapshot=True,
        )
    made = drafts.plan_upload(facts, "new.jpg", "image/jpeg", content) if plan else None
    with (
        lock_probe(threshold=HASH_THRESHOLD) as probe,
        write_set() as writes,
        session_scope(world.factory) as session,
    ):
        outcome = drafts.add_file(
            session,
            mailbox_id,
            mid,
            name="new.jpg",
            content_type="image/jpeg",
            content=content,
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
            plan=made,
        )
    assert outcome.status == "ok"
    return outcome, probe, writes


def test_a_web_upload_sequence_hashes_nothing_under_the_lock_and_writes_each_message_and_file(
    tmp_path: Path,
) -> None:
    """The web's upload, four times in a row onto one draft: each time the draft's new MIME is
    composed from every file it holds and the new one (the plan, with no session), cut and hashed
    there with the file; the write transaction stores both without a hash. Each upload must write
    the new message, whose body now holds one more file, and the file once: at most 1.1 x (M + the
    file), where M is the message that upload leaves (so the sequence is at most 1.1 x the sum of
    those). The earlier uploads' bodies are garbage a reclaim takes, and the plan composes the whole
    draft each time: the quadratic cost that segments would remove. The same upload with
    no plan hashes in the transaction: its bytes are first made there."""
    world = make_world(tmp_path)
    try:
        mailbox_id, _user_id, _data, mid = web_draft(world, files=0, each=1)
        rng = random.Random(99)
        written = bound = 0
        for number in range(1, 5):
            content = rng.randbytes(150 * KIB)
            _outcome, probe, writes = planned_upload(world, mailbox_id, mid, content)
            assert hashed_inside(probe) == [], f"upload {number}"
            with session_scope(world.factory) as session:
                draft = drafts.find_draft(session, mailbox_id, mid)
                assert draft is not None
                message = Item.mime_blob.read_row(session, draft.id)
                assert message is not None and len(draft.attachments) == number
                last = draft.attachments[number - 1]
                assert Attachment.content.read_row(session, last.id) == content
            total = writes.written(*STORE_DATA) + writes.written("item", "mime_head")
            assert total <= 1.1 * (len(message) + len(content)), f"{number}: {writes.describe()}"
            assert total >= len(content), "the file is written (once)"
            written, bound = written + total, bound + 1.1 * (len(message) + len(content))
        assert written <= bound
        assert_the_store_is_right(world.factory, "a sequence of planned uploads")

        # a caller that has no plan: the write composes, and its bytes are first made there
        _outcome, inline, _writes = planned_upload(
            world, mailbox_id, mid, random.Random(98).randbytes(180 * KIB), plan=False
        )
        assert hashed_inside(inline), "composed and hashed inside: the exception that is named"
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


def test_a_web_draft_edit_hashes_nothing_under_the_lock_and_writes_its_new_message_once(
    tmp_path: Path,
) -> None:
    """A change of the subject or the body of a draft that holds files: its MIME is composed again
    from its rows with no session (the plan) and cut and hashed there; the write stores it without a
    hash. What it must write is the new message once: at most 1.1 x M (the body is composed anew:
    the files are the draft's, found by their digests)."""
    world = make_world(tmp_path)
    try:
        mailbox_id, user_id, data, mid = web_draft(world, files=3, each=150 * KIB)
        changed = DraftData(
            compose_id=data.compose_id,
            sender=data.sender,
            to=data.to,
            cc=data.cc,
            bcc=data.bcc,
            subject="Photos (edited)",
            body=drafts.clean_body("<p>Photos, said again</p>"),
        )
        with session_scope(world.read_factory) as session:
            facts = drafts.read_save(
                session, mailbox_id, user_id, changed, mid=mid, change_number=None, snapshot=True
            )
        plan = drafts.plan_save(facts, changed, wait=False)
        assert isinstance(plan, drafts.UpdatePlan) and plan.cut is not None
        with (
            lock_probe(threshold=HASH_THRESHOLD) as probe,
            write_set() as writes,
            session_scope(world.factory) as session,
        ):
            outcome = drafts.write_save(
                session,
                mailbox_id,
                user_id,
                changed,
                mid=mid,
                change_number=None,
                plan=plan,
            )
        assert outcome.status == "ok"
        assert hashed_inside(probe) == []
        total = writes.written(*STORE_DATA) + writes.written("item", "mime_head")
        assert total <= 1.1 * len(plan.mime or b""), writes.describe()
        assert_the_store_is_right(world.factory, "a planned draft edit")
    finally:
        world.read_engine.dispose()
        world.engine.dispose()


@big_body
async def test_ews_createattachment_hashes_nothing_under_the_lock_and_writes_once(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """EWS CreateAttachment onto a draft of three files (it is composed with no session): the
    new MIME is cut and hashed there with each file; the write stores both without a hash, and the
    bytes written are the new message and the file, once -- at most 1.1 x (M + the file)."""
    rig = await rig_for("ews_sendonly", 1)
    client = rig.client
    assert client is not None
    draft = store(
        rig.world, photos_message(500 * KIB, photos=3, to=BOB, seed=41), SpecialFolder.DRAFTS
    )
    content = blob_of("create-attachment", 200 * KIB)
    request = _ews_body(
        create_xml(
            ews_id(rig.world, draft), file_xml("added.bin", content, content_type="image/png")
        )
    )
    with lock_probe(threshold=HASH_THRESHOLD) as probe, write_set() as writes:
        await _ews_post(client, request)
    assert hashed_inside(probe) == [], [op.describe() for op in probe.inside_lock()]
    with session_scope(rig.world.factory) as session:
        row = session.get(Item, draft.id)
        assert row is not None and len(row.attachments) == 4
        message = Item.mime_blob.read_row(session, row.id)
        assert message is not None and b"added.bin" in message
    total = writes.written(*STORE_DATA) + writes.written("item", "mime_head")
    assert total <= 1.1 * (len(message) + len(content)), writes.describe()
    assert_the_store_is_right(rig.world.factory, "EWS CreateAttachment")


# --------------------------------------------------------------------------- #
# A message composed after the commit: a meeting's REQUEST and an OOF reply
# --------------------------------------------------------------------------- #


def longest_message(factory: sessionmaker[Session]) -> int:
    """The length of the longest message any row holds."""
    with session_scope(factory) as session:
        return max(
            session.scalar(select(func.max(Item.mime_len))) or 0,
            session.scalar(select(func.max(OutboundMessage.mime_len))) or 0,
        )


async def test_a_meeting_request_to_local_and_remote_attendees_hashes_nothing_under_the_lock(
    env: sc.Env,
) -> None:
    """A meeting REQUEST, composed after its commit with no session (the description of the
    meeting is 300 KB): the message is cut and hashed there, and read once for the copies; the
    organizer's Sent copy, the two local attendees' Inbox copies and the queued row for the remote
    one are written from the same objects, hashing nothing in their transactions. The body is
    written once: at most 1.1 x M for the four rows that hold the message."""
    with lock_probe(threshold=HASH_THRESHOLD) as probe, write_set() as writes:
        await create_meeting(env, [BOB, DORA, CAROL], description=long_text(300_000))
    assert probe.hashes(), "the probe sees the hashing"
    probe.assert_no_hash_inside_lock()
    message = longest_message(env.factory)
    assert message > 300_000
    total = writes.written(*STORE_DATA) + sum(
        writes.written(t, c) for t, c in (("item", "mime_head"), ("outbound_message", "mime_head"))
    )
    assert total <= 1.1 * message, writes.describe()
    with session_scope(env.factory) as session:
        copies = session.scalars(
            select(Item).where(Item.message_class.like("IPM.Schedule.%"))
        ).all()
        assert len(copies) >= 3, "the Sent copy and two local attendees"
    assert_the_store_is_right(env.factory, "a meeting REQUEST")


@pytest.mark.parametrize("sender", [CAROL, BOB], ids=["remote sender", "local sender"])
async def test_an_oof_reply_hashes_nothing_under_the_lock_and_writes_its_message_once(
    env: sc.Env, sender: str
) -> None:
    """An OOF reply with a text of 300 KB, composed after the delivery's commit: queued for a
    sender outside, delivered for a local one, cut and hashed where it is composed. At most 1.1 x
    (the incoming note and the reply)."""
    enable_oof(env, ALICE, external="Away until later. " * 16_000, internal="Away. " * 50_000)
    with lock_probe(threshold=HASH_THRESHOLD) as probe, write_set() as writes:
        replies = await smtp_in(env, note_from(sender, subject="A question"))
    assert replies[-1].startswith("250"), replies
    probe.assert_no_hash_inside_lock()
    message = longest_message(env.factory)
    assert message > 250_000
    total = writes.written(*STORE_DATA) + sum(
        writes.written(t, c) for t, c in (("item", "mime_head"), ("outbound_message", "mime_head"))
    )
    assert total <= 1.1 * message + 8 * KIB, writes.describe()
    assert_the_store_is_right(env.factory, f"an OOF reply to {sender}")


# --------------------------------------------------------------------------- #
# One reading, several mailboxes: the delegates' copies of a meeting message
# --------------------------------------------------------------------------- #


def test_a_delegates_copies_are_stored_from_the_owners_reading_and_hash_nothing(
    factory: sessionmaker[Session],
) -> None:
    """A meeting message delivered to a mailbox whose owner has two delegates is stored three times
    (the owner's copy and one for each delegate, ``delivery`` fans it out in the owner's
    transaction), every copy from the reading the owner's was stored from. The message is hashed
    where that reading is made, before the transaction; the three rows are one body blob, written
    once, and the transaction hashes nothing."""
    owner, first, second = "boss@example.com", "asst@example.com", "carol@example.com"
    organizer = Party(email="organizer@remote.example", name="Organizer")
    with session_scope(factory) as session:
        for address in (owner, first, second):
            create_user(session, address, "pw", display_name=address.split("@")[0])
        session.flush()
        boss = user_by_address(session, owner)
        assert boss is not None and boss.mailbox is not None
        boss.mailbox.deliver_meeting_requests = "DelegatesAndMe"
        for address in (first, second):
            delegate = user_by_address(session, address)
            assert delegate is not None
            set_delegate(session, boss.mailbox, delegate, receive_copies_of_meeting_messages=True)
    attendees = [Party(email=owner, partstat="NEEDS-ACTION")]
    raw = build_meeting_email(
        organizer=organizer,
        attendees=attendees,
        subject="Sprint review",
        vcalendar=build_vcalendar(
            uid="uid-delegates",
            dtstamp="20260801T090000Z",
            dtstart="20260801T150000Z",
            dtend="20260801T160000Z",
            summary="Sprint review",
            organizer=organizer,
            attendees=attendees,
            description=long_text(300_000),
        ),
    )

    with lock_probe(threshold=HASH_THRESHOLD) as probe:
        prepared = prepare_delivery(raw)
        with session_scope(factory) as session:
            boss = user_by_address(session, owner)
            assert boss is not None and boss.mailbox is not None
            store_delivery(session, boss.mailbox, prepared)

    assert hashed_outside(probe), "the probe sees the hashing, where the reading is made"
    assert hashed_inside(probe) == [], [op.describe() for op in probe.inside_lock()]
    with session_scope(factory) as session:
        copies = session.scalars(
            select(Item).where(Item.message_class.like("IPM.Schedule.Meeting.%"))
        ).all()
        assert len(copies) == 3, "the owner's copy and one for each delegate"
        assert len({Item.mime_blob.read_row(session, copy.id) for copy in copies}) == 1
    assert_the_store_is_right(factory, "the delegates' copies")
