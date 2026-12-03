"""Both forms.

Release N writes only the blob store's form and reads both: a row the previous release wrote has its
bytes in the old column (``mime_head`` NULL, ``blob_id`` NULL), and stays so until the backfill
converts it or something rewrites it. The whole tree works on both:

* **A copy.** A row in the new form is copied by sharing: its header block, a length and a reference
  to the same body, and the files' references; nothing is written to ``blob_data``. A row of the
  previous release's form is copied by a read from its old column and a put into the store (design
  section 11: ``copy_item`` of a not-yet-converted row keeps its message and files): the copy is in
  the new form, the source is as it was.
* **A rewrite leaves the old form.** An assignment, a settle, a draft edited: the row is in the new
  form afterwards and its old column is empty. A flag, a read mark and a move are not rewrites, and
  leave a row in the form it was in.
* **The sites that named the columns** (``draft_sizes``, the relay's ``_load_due``, ``stored_head``,
  the web's ``mime_heads`` and ``attachment_content``, EAS's ``_is_smime``, ``already_delivered``,
  the DMARC digest, the draft snapshots), each on a row of each form, and the answers the same.
* **The golden worlds of the gates, in the old form.** The worlds the digests ``GOLDEN2B`` were
  recorded on are made, every message and file is put in the form the previous release stored it in
  (``legacy_store_support.to_legacy``: the rows that release wrote), and what is read, served,
  copied, flagged, moved, deleted and relayed from them is digested: the digests are the recorded
  ones.
* **The relay.** A queued row of the previous release is sent as a row in the new form is, to the
  byte, DKIM-signed alike.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, select

import one_reading_scenarios as sc
import served_bytes
import shared_store_scenarios as s2b
from blob_schema_support import Db
from legacy_store_support import (
    FILE,
    ITEM,
    QUEUE,
    form_of,
    legacy_file,
    legacy_item,
    legacy_outbound,
    to_legacy,
)
from pyexchangeserver import outgoing, pendingsend
from pyexchangeserver.compose import stored_head
from pyexchangeserver.content.mime import header_section
from pyexchangeserver.eas.dataclasses.email import _is_smime
from pyexchangeserver.pendingsend import ComposeSpec, PendingAction
from pyexchangeserver.smtp.duplicates import Fingerprint, already_delivered
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import (
    Folder,
    Item,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    blobstore,
    copy_item,
    create_item,
    move_item,
    session_scope,
    update_item,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import model as web_model
from smtp.test_dmarc_reports import Rec, _collect, _google, _put
from smtp.test_dmarc_reports import mailbox as mailbox
from store.test_accessor import (
    SHAPES,
    Box,
    both_forms,
    columns_of,
    fetch,
    make_item,
    random_bytes,
    row,
)
from store.test_accessor import box as box
from store.test_accessor import db as db
from store.test_gates import GOLDEN2B
from write_lock_probe import write_set

KIB = 1024
MIB = 1024 * KIB
BIG = SHAPES["a body of 300 KiB"]


def refs_of(db_: Db) -> list[tuple[int, int, int]]:
    return [(int(i), int(s), int(r)) for i, s, r in fetch(db_, "SELECT id, size, refs FROM blob")]


# --------------------------------------------------------------------------- #
# A copy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", [SHAPES["a body"], BIG, SHAPES["a head of 300 KiB"], b""])
def test_a_copy_of_a_row_in_the_new_form_shares_its_body_and_its_files(
    box: Box, raw: bytes
) -> None:
    big_file = random_bytes(300 * KIB, 4)
    source = make_item(box, raw, (b"small file", big_file, b""))
    before = refs_of(box.db)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        assert item is not None
        drafts = session.get(Folder, box.drafts_id)
        assert drafts is not None
        with write_set() as writes:
            copy = copy_item(session, item, drafts)
            copy_id = copy.id

    assert writes.written("blob_data") == 0, "nothing is written to the store"
    assert writes.written("item", "mime_head") == len(columns_of(box.db, source)["mime_head"])
    assert columns_of(box.db, copy_id) == columns_of(box.db, source)
    same = fetch(
        box.db,
        "SELECT a.blob_id, b.blob_id FROM attachment a JOIN attachment b "
        "ON b.attach_number = a.attach_number AND b.item_id = :c WHERE a.item_id = :s "
        "ORDER BY a.attach_number",
        c=copy_id,
        s=source,
    )
    assert len(same) == 3 and all(a == b and a is not None for a, b in same)
    after = refs_of(box.db)
    assert [i for i, _, _ in after] == [i for i, _, _ in before], "no blob was made"
    assert all(r2 == r1 + 1 for (_, _, r1), (_, _, r2) in zip(before, after, strict=True))
    with session_scope(box.db.factory) as session:
        copied = session.get(Item, copy_id)
        assert copied is not None and copied.mime_blob == raw
        assert [a.content for a in copied.attachments] == [b"small file", big_file, b""]


def test_a_copy_of_a_row_in_the_new_form_is_a_few_statements_and_reads_no_message(box: Box) -> None:
    source = make_item(box, BIG, (random_bytes(300 * KIB),))
    statements: list[str] = []
    event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        copy_item(session, item, drafts)
    assert not [s for s in statements if "blob_data" in s or "item.mime_blob" in s]


@pytest.mark.parametrize("raw", [SHAPES["a body"], BIG])
def test_a_copy_of_a_row_of_the_previous_release_is_a_read_and_a_put(box: Box, raw: bytes) -> None:
    big_file = random_bytes(300 * KIB, 5)
    with session_scope(box.db.factory) as session:
        source = legacy_item(session, box.mailbox_id, box.inbox_id, raw, subject="legacy")
        legacy_file(session, source, b"small file")
        legacy_file(session, source, big_file)
        legacy_file(session, source, b"")
        legacy_file(session, source, None)
    assert refs_of(box.db) == []
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        with write_set() as writes:
            copy = copy_item(session, item, drafts)
            copy_id = copy.id
        assert not Item.mime_blob.held(item) or len(raw) < 256 * KIB, "the source keeps nothing"

    # the copy is in the new form, the source is as it was
    files = fetch(
        box.db,
        "SELECT attach_number, blob_id IS NOT NULL, content IS NOT NULL FROM attachment "
        "WHERE item_id = :i ORDER BY attach_number",
        i=copy_id,
    )
    assert files == [(0, 1, 0), (1, 1, 0), (2, 1, 0), (3, 0, 0)]
    old = fetch(
        box.db,
        "SELECT attach_number, content IS NOT NULL FROM attachment WHERE item_id = :i "
        "ORDER BY attach_number",
        i=source,
    )
    assert old == [(0, 1), (1, 1), (2, 1), (3, 0)]
    assert columns_of(box.db, source)["mime_blob"] == raw
    assert columns_of(box.db, source)["mime_head"] is None
    stored = columns_of(box.db, copy_id)
    assert stored["mime_blob"] is None and stored["mime_len"] == len(raw)
    with session_scope(box.db.factory) as session:
        assert form_of(session, ITEM, copy_id) == "new"
        assert form_of(session, ITEM, source) == "legacy"
        copied = session.get(Item, copy_id)
        assert copied is not None and copied.mime_blob == raw
        assert [a.content for a in copied.attachments] == [b"small file", big_file, b"", None]
    # the message's body and the files went into the store, once each (the empty file is the one
    # empty blob, which is no bytes; the file that is None is no blob)
    body = len(raw) - len(stored["mime_head"])
    assert writes.written("blob_data") == body + len(b"small file") + len(big_file)
    assert len(refs_of(box.db)) == 4  # the body, the small file, the big file, the empty blob
    with session_scope(box.db.factory) as session:
        assert blobstore.audit(session).ok


def test_a_second_copy_of_a_row_of_the_previous_release_shares_what_the_first_put(box: Box) -> None:
    with session_scope(box.db.factory) as session:
        source = legacy_item(session, box.mailbox_id, box.inbox_id, BIG)
        legacy_file(session, source, random_bytes(300 * KIB, 6))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        copy_item(session, item, drafts)
    with write_set() as writes, session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        copy_item(session, item, drafts)
    assert writes.written("blob_data") == 0
    assert sorted(r for _, _, r in refs_of(box.db)) == [2, 2]


def test_a_copy_of_a_row_with_a_file_of_each_form_keeps_both(box: Box) -> None:
    """An item the backfill has not reached, a draft rewritten since: the message in the new form,
    one file converted and one not."""
    source = make_item(box, SHAPES["a body"], (b"converted",))
    with session_scope(box.db.factory) as session:
        legacy_file(session, source, b"not converted")
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        copy = copy_item(session, item, drafts)
        copy_id = copy.id
    with session_scope(box.db.factory) as session:
        copied = session.get(Item, copy_id)
        assert copied is not None
        assert [a.content for a in copied.attachments] == [b"converted", b"not converted"]
        assert all(form_of(session, FILE, a.id) == "new" for a in copied.attachments)


def test_a_copy_of_an_item_with_no_message_is_one_with_none(box: Box) -> None:
    source = make_item(box, None)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        copy_id = copy_item(session, item, drafts).id
    assert columns_of(box.db, copy_id)["mime_head"] is None
    assert refs_of(box.db) == []


def test_a_copy_of_a_message_assigned_and_not_yet_stored_is_of_what_it_says(box: Box) -> None:
    source = make_item(box, SHAPES["a body"])
    with session_scope(box.db.factory) as session:
        item = session.get(Item, source)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        item.mime_blob = b"Subject: edited\r\n\r\nedited"
        copy = copy_item(session, item, drafts)
        assert copy.mime_blob == b"Subject: edited\r\n\r\nedited"


# --------------------------------------------------------------------------- #
# A rewrite leaves the old form; what is not a rewrite does not
# --------------------------------------------------------------------------- #


def legacy_message(box: Box, raw: bytes = SHAPES["a body"], *files: bytes) -> int:
    with session_scope(box.db.factory) as session:
        item_id = legacy_item(session, box.mailbox_id, box.inbox_id, raw)
        for data in files:
            legacy_file(session, item_id, data)
    return item_id


def test_an_assignment_to_a_row_of_the_previous_release_moves_it_to_the_new_form(box: Box) -> None:
    item_id = legacy_message(box, SHAPES["a body"], b"old file")
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        update_item(session, item, mime_blob=b"Subject: new\r\n\r\nnew body")
    stored = columns_of(box.db, item_id)
    assert stored["mime_blob"] is None and stored["mime_head"] == b"Subject: new\r\n\r\n"
    with session_scope(box.db.factory) as session:
        assert form_of(session, ITEM, item_id) == "new"
        item = session.get(Item, item_id)
        assert item is not None and item.mime_blob == b"Subject: new\r\n\r\nnew body"
        # (its file was not assigned: it is as it was)
        assert [form_of(session, FILE, a.id) for a in item.attachments] == ["legacy"]
        assert [a.content for a in item.attachments] == [b"old file"]


def test_a_file_assigned_over_one_of_the_previous_release_moves_it_to_the_new_form(
    box: Box,
) -> None:
    item_id = legacy_message(box, SHAPES["a body"], b"old file")
    with session_scope(box.db.factory) as session:
        (file,) = row(session, Item, item_id).attachments
        file.content = b"new file"
    assert fetch(box.db, "SELECT content, blob_id IS NOT NULL FROM attachment") == [(None, 1)]


def test_the_relays_settle_of_a_queued_row_of_the_previous_release_empties_it(box: Box) -> None:
    with session_scope(box.db.factory) as session:
        row_id = legacy_outbound(session, SHAPES["a body"] + b"x" * 5000)
    with session_scope(box.db.factory) as session:
        row(session, OutboundMessage, row_id).mime_blob = b""
    assert fetch(
        box.db, "SELECT mime_head, body_id, mime_len, mime_blob FROM outbound_message"
    ) == [(b"", None, 0, b"")]


def test_a_flag_a_read_mark_and_a_move_leave_a_row_of_the_previous_release_as_it_is(
    box: Box,
) -> None:
    item_id = legacy_message(box, BIG, random_bytes(300 * KIB, 8))
    statements: list[str] = []
    event.listen(box.db.engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    with session_scope(box.db.factory) as session:
        item = session.get(Item, item_id)
        drafts = session.get(Folder, box.drafts_id)
        assert item is not None and drafts is not None
        update_item(session, item, is_read=True)
        update_item(session, item, subject="flagged")
        move_item(session, item, drafts, assign_new_mid=True)
    with session_scope(box.db.factory) as session:
        assert form_of(session, ITEM, item_id) == "legacy"
        assert all(
            form_of(session, FILE, a.id) == "legacy"
            for a in row(session, Item, item_id).attachments
        )
        assert row(session, Item, item_id).mime_blob == BIG
    assert not [s for s in statements if s.startswith("UPDATE") and "mime_" in s]
    assert refs_of(box.db) == []


# --------------------------------------------------------------------------- #
# The sites that named the columns, on a row of each form
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_draft_sizes_is_the_same_for_a_row_of_either_form(box: Box, form: str) -> None:
    raw = BIG
    ids = both_forms(box, raw, (b"", b"x" * 1000, random_bytes(300 * KIB, 9)))
    missing = both_forms(box, None)
    with session_scope(box.db.factory) as session:
        sizes = outgoing.draft_sizes(session, ids[form])
        assert (sizes.mime, sizes.files) == (len(raw), 1000 + 300 * KIB)
        without = outgoing.draft_sizes(session, ids[form], without=1)
        assert without.files == 300 * KIB
        assert outgoing.draft_sizes(session, missing[form]).mime == 0


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_size_a_pending_send_takes_its_slot_by_is_the_same_for_either_form(
    box: Box, form: str
) -> None:
    ids = both_forms(box, BIG)
    spec = ComposeSpec(PendingAction.FORWARD, (), ids[form], "token")
    reader = box.db.factory
    assert pendingsend._stored_size(reader, spec, box.mailbox_id) == len(BIG)  # noqa: SLF001
    assert pendingsend._stored_size(reader, spec, box.mailbox_id + 1) is None  # noqa: SLF001
    none = both_forms(box, None)
    nothing = ComposeSpec(PendingAction.FORWARD, (), none[form], "token")
    assert pendingsend._stored_size(reader, nothing, box.mailbox_id) == 0  # noqa: SLF001


async def _accept(_from: str, recipients: list[str], _mime: bytes) -> dict[str, Any]:
    return {}


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_relay_sizes_a_due_row_by_the_length_of_its_message_in_either_form(
    box: Box, form: str
) -> None:
    raw = BIG + b"tail"
    with session_scope(box.db.factory) as session:
        row = OutboundMessage(
            envelope_from="a@b", envelope_to='["c@d"]', mime_blob=raw, state=OutboundState.QUEUED
        )
        session.add(row)
    if form == "legacy":
        to_legacy(box.db.factory)
    relay = OutboundRelay(box.db.factory, _accept)
    (due,) = relay._load_due()  # noqa: SLF001
    assert due.size == len(raw)
    assert form_of(box.db.factory(), QUEUE, due.id) == form


@pytest.mark.parametrize("form", ["new", "legacy"])
@pytest.mark.parametrize(
    "shape", ["a body", "a bare LF then a CRLF", "empty", "no blank line", "a head of 300 KiB"]
)
def test_stored_head_of_an_item_that_holds_nothing_is_the_header_block_in_either_form(
    box: Box, shape: str, form: str
) -> None:
    raw = SHAPES[shape] + (b"\r\n\r\n" if shape == "a bare LF then a CRLF" else b"")
    ids = both_forms(box, raw)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, ids[form])
        assert item is not None
        head = stored_head(item)
        assert head == header_section(raw) if raw else head == b""
        assert not Item.mime_blob.held(item) or len(raw) < 256 * KIB


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_draft_snapshot_is_the_same_whichever_form_the_draft_is_in(box: Box, form: str) -> None:
    files = (b"small", random_bytes(300 * KIB, 10))
    ids = both_forms(box, BIG, files)
    with session_scope(box.db.factory) as session:
        item = session.get(Item, ids[form])
        assert item is not None
        whole = outgoing.read_draft_snapshot(session, item)
        assert whole.mime_blob == BIG
        assert [a.content for a in whole.attachments] == list(files)
        lean = outgoing.read_draft_snapshot(session, item, files=False)
        assert lean.mime_blob == BIG and [a.content for a in lean.attachments] == [None, None]
        head_only = outgoing.read_draft_snapshot(session, item, head_only=True)
        assert head_only.mime_blob is not None
        assert (
            head_only.mime_blob == outgoing.stored_head_only(BIG)
            or head_only.mime_blob == BIG[: BIG.index(b"\r\n\r\n") + 4]
        )
        rebuilt = outgoing.read_draft_files(session, lean)
        assert [a.content for a in rebuilt.attachments] == list(files)


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_web_reads_the_first_16_kib_of_a_message_and_a_file_in_either_form(
    box: Box, form: str
) -> None:
    big_file = random_bytes(300 * KIB, 11)
    ids = both_forms(box, SHAPES["a body"] + b"y" * 40_000, (big_file,))
    wide = both_forms(box, SHAPES["a head of 300 KiB"])
    with session_scope(box.db.factory) as session:
        item = session.get(Item, ids[form])
        assert item is not None
        heads = web_model.mime_heads(session, box.mailbox_id, [item.mid, 999_999])
        assert heads == {item.mid: (SHAPES["a body"] + b"y" * 40_000)[: web_model.MIME_HEAD_BYTES]}
        found = web_model.attachment_content(session, box.mailbox_id, item.mid, 0)
        assert found is not None and found.content == big_file
        assert web_model.attachment_content(session, box.mailbox_id, item.mid, 5) is None
        # a message with a head the store cannot hold: the first bytes come from the body
        row = session.get(Item, wide[form])
        assert row is not None
        got = web_model.mime_heads(session, box.mailbox_id, [row.mid])
        assert got == {row.mid: SHAPES["a head of 300 KiB"][: web_model.MIME_HEAD_BYTES]}


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_eas_finds_an_smime_message_by_its_first_4_kib_in_either_form(box: Box, form: str) -> None:
    signed = s2b.signed_message()
    plain = SHAPES["a body"]
    ids = both_forms(box, signed)
    others = both_forms(box, plain)
    nothing = both_forms(box, None)
    with session_scope(box.db.factory) as session:
        a, b = session.get(Item, ids[form]), session.get(Item, others[form])
        assert a is not None and b is not None
        assert _is_smime(a) is True and _is_smime(b) is False
        assert not Item.mime_blob.held(a), "the message was not loaded to look at its start"
        a.message_class = "IPM.Note.SMIME"
        assert _is_smime(a) is True
        empty = session.get(Item, nothing[form])
        assert empty is not None and _is_smime(empty) is False


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_a_redelivery_is_recognised_by_a_message_stored_in_either_form(box: Box, form: str) -> None:
    raw = (
        b"From: a@example.com\r\nTo: alice@example.com\r\nSubject: dup\r\n"
        b"Message-ID: <dup-1@example.com>\r\nReceived: from here\r\n\r\n" + b"body " * 100
    )
    with session_scope(box.db.factory) as session:
        folder = session.get(Folder, box.inbox_id)
        assert folder is not None
        create_item(
            session, folder=folder, mime_blob=raw, internet_message_id="<dup-1@example.com>"
        )
    if form == "legacy":
        to_legacy(box.db.factory)
    again = raw.replace(b"Received: from here", b"Received: from there")
    different = raw + b"changed"
    with session_scope(box.db.factory) as session:
        inbox = folder_by_role(session, box.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        mailbox = inbox.mailbox
        assert already_delivered(session, mailbox, Fingerprint(raw)) is True
        assert already_delivered(session, mailbox, Fingerprint(again)) is True, (
            "trace headers differ"
        )
        assert already_delivered(session, mailbox, Fingerprint(different)) is False


@pytest.mark.parametrize("form", ["new", "legacy"])
def test_the_dmarc_digest_reads_messages_stored_in_either_form(mailbox: Any, form: str) -> None:
    _put(mailbox, _google("one", [Rec(count=2)]))
    _put(mailbox, _google("two", [Rec(count=5)]))
    if form == "legacy":
        assert to_legacy(mailbox)["item"] == 2
    got = _collect(mailbox)
    assert sorted(r.report_id for r in got.reports) == ["one", "two"]
    assert got.messages == 2 and got.unusable == 0


# --------------------------------------------------------------------------- #
# The golden worlds of the gates, in the form the previous release stored them
# --------------------------------------------------------------------------- #

PREFERRED = (
    "a plain note",
    "large photos",
    "nine photos",
    "empty",
    "header only",
    "no blank line, no final CRLF",
    "a header block of 256 KiB",
    "a header block of 256 KiB and one",
    "a body of 256 KiB",
    "a file of 256 KiB",
    "a signed message",
    "a winmail.dat",
    "a short body",
    "small files",
)


def legacy_cases() -> list[Any]:
    """Up to four shapes of each path, those of ``PREFERRED`` first."""
    cases = []
    for path, shapes in s2b.MATRIX_2B.items():
        picked = [s for s in PREFERRED if s in shapes][:4] or list(shapes[:2])
        cases.extend(pytest.param(path, shape, id=f"{path}: {shape}") for shape in picked)
    return cases


async def run_in_the_old_form(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """``run_case_2b`` with every row the path writes put in the form of the previous release
    before anything reads it (the dump, what is served, the relay), and the rows that exist when the
    servers start (the world a request meets) in that form too."""
    real_path = s2b.PATHS[path]
    real_servers = sc.with_servers

    async def path_then_old_form(env: sc.Env, tmp: Path, shp: str) -> Any:
        outcome = await real_path(env, tmp, shp)
        to_legacy(env.factory)
        return outcome

    async def old_form_then_servers(env: sc.Env) -> Any:
        to_legacy(env.factory)
        return await real_servers(env)

    monkeypatch.setitem(s2b.PATHS, path, path_then_old_form)
    monkeypatch.setattr(sc, "with_servers", old_form_then_servers)
    return await s2b.run_case_2b(path, shape, tmp_path, monkeypatch)


@pytest.mark.parametrize(("path", "shape"), legacy_cases())
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_the_golden_worlds_in_the_old_form_are_read_served_changed_and_sent_the_same(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await run_in_the_old_form(path, shape, tmp_path, monkeypatch)
    digest = s2b.fingerprint(result)
    recorded = GOLDEN2B[(path, shape)]
    changed = [
        part
        for part, now, then in zip(s2b.PARTS, digest.split("."), recorded.split("."), strict=True)
        if now != then
    ]
    assert not changed, (
        f"{path} / {shape}, in the form of the previous release: what changed is "
        f"{', '.join(changed)} ({digest}, recorded {recorded})"
    )


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_what_a_copy_flag_and_move_do_to_the_worlds_of_the_old_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After EWS CopyItem of a message of the old form: the source is in it still, the copy is in
    the new, and the bytes are equal. After a flag and a read mark, and a move: the message is in
    the old form still."""
    seen: dict[str, Any] = {}

    async def look(env: sc.Env, path: str) -> None:
        with session_scope(env.factory) as session:
            seen[path] = {
                "items": [
                    (i.id, form_of(session, ITEM, i.id))
                    for i in session.scalars(select(Item).order_by(Item.id))
                    if i.is_associated is False and i.message_class == "IPM.Note"
                ],
            }

    for path in ("ews_copyitem", "ews_flag", "ews_move", "eas_move", "eas_flag"):
        directory = tmp_path / path
        directory.mkdir()
        real_path = s2b.PATHS[path]
        real_servers = sc.with_servers

        async def after(
            env: sc.Env, tmp: Path, shp: str, _real: Any = real_path, _p: str = path
        ) -> Any:
            outcome = await _real(env, tmp, shp)
            await look(env, _p)
            return outcome

        async def old_form_then_servers(env: sc.Env, _real: Any = real_servers) -> Any:
            to_legacy(env.factory)
            return await _real(env)

        with monkeypatch.context() as patched:
            patched.setitem(s2b.PATHS, path, after)
            patched.setattr(sc, "with_servers", old_form_then_servers)
            await s2b.run_case_2b(path, "a plain note", directory, patched)

    assert [form for _, form in seen["ews_copyitem"]["items"]] == ["legacy", "new"]
    for path in ("ews_flag", "ews_move", "eas_move", "eas_flag"):
        assert [form for _, form in seen[path]["items"]] == ["legacy"], path


# --------------------------------------------------------------------------- #
# The relay sends a queued row of the previous release as it sends one of the new form
# --------------------------------------------------------------------------- #


#: The relay's shapes: a body in the blob store, a file in it, an empty head (a header block over
#: the 256 KiB the head holds; no blank line at all), a head and nothing else, the limit of the
#: header block a send accepts, and (EWS SendItem only) the photos of the gates.
RELAYED = [
    (path, shape)
    for path in ("eas_sendmail", "ews_senditem", "ews_sendonly")
    for shape in (
        "a body of 256 KiB",
        "a file of 256 KiB",
        "a header block of 256 KiB and one",
        "no blank line, no final CRLF",
        "header only",
        "a header block at the send limit",
    )
] + [("ews_senditem", "large photos")]


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
@pytest.mark.parametrize(("path", "shape"), RELAYED)
async def test_the_relay_sends_a_legacy_queued_row_and_a_new_form_row_alike(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wire (the message at a local SMTP peer, DKIM verified) and the queue after it, in the
    digest of ``GOLDEN2B``, for a message queued by the code of the new form and for the same
    queue put in the old form before the relay runs."""
    async with s2b.played(path, shape, tmp_path, monkeypatch) as run:
        env = run.env
        assert fetch_queue_forms(env) == ["new"]
        to_legacy(env.factory)
        assert fetch_queue_forms(env) == ["legacy"]
        wire = await served_bytes.relay_wire(
            env.factory, env.read_factory, config=run.outcome.config
        )
        after = s2b.queue_after_the_relay(env)
        assert fetch_queue_forms(env) == ["new"], "the final settle leaves the old form"
    digest = served_bytes.digest({"wire": wire, "queue_after": after})[:8]
    assert digest == GOLDEN2B[(path, shape)].split(".")[2]
    assert len(wire) >= 1 and all(w["dkim"] is True for w in wire)


def fetch_queue_forms(env: sc.Env) -> list[str]:
    with session_scope(env.factory) as session:
        return [
            form_of(session, QUEUE, row_id)
            for row_id in session.scalars(select(OutboundMessage.id).order_by(OutboundMessage.id))
        ]


_ = (asyncio, hashlib, json, Iterator, Path)
