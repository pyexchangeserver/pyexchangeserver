"""The backfill against the code that writes the new form.

The admin commands that move the stored messages into the blob store and back were written
and tested on a base without the accessor, the code that makes release N write the new
form. Its seeding helpers were converted when the two were put together; this file proves the two
*together*, and finishes what the review of the commands found:

1. **What a client is served does not change.** The dump of everything the handlers serve
   (``served_bytes.dump_served``, with the rows ``dump_world`` reads through the accessor) is the
   same before ``store-blobs``, after it, after ``--release-legacy`` (with a backup) and after
   ``unshare-blobs``: over the database the previous release wrote
   (``tests/fixtures/legacy_world.sqlite``, on a copy) and over the worlds of
   ``shared_store_scenarios`` that the commands' tests play.
2. **One form, whoever wrote it.** A message stored by the accessor and the same bytes converted by
   ``store-blobs`` have the same ``mime_head``, the same body blob (one blob, shared), the same
   ``mime_len`` and the same file ``blob_id``: over every shape and file of the commands' tests and
   the queue's empty rows, in either order, and in every column once the legacy bytes are
   released.
3. **The backfill while the server writes.** In the ``before_write`` hook and between a stage and
   its link, the server's own code (an accessor write, ``copy_item``, ``delete_item``,
   ``move_item``, ``update_item``) changes a row of the batch: each row ends as the last writer left
   it, every count is right, ``audit(deep=True)`` is clean, and nothing is a MISMATCH or FAILED.
   The same with two server threads writing for real beside the backfill, and through the week
   of both forms that follows it.
4. **The relay during the backfill.** A queued send of the previous release's form is read in
   pieces from its old column (``BlobSource``). The backfill converts it between two pieces, in the
   read that signs it or in the one that sends it, and the far end is sent exactly the message,
   DKIM verified. The release of the legacy bytes leaves the sends the relay may be reading: the
   state ``sending`` that it was written to leave is never set (the relay marks nothing; every send
   it is relaying is ``queued``), and what an emptied copy costs the relay is shown here too.
5. **The real reclaim between a stage and its link.** ``blobstore.reclaim`` deletes the garbage the
   stage left, and the row ends right whether the link meets the blob or not.
6. **The backup check opens the backup read-only**, and writes nothing beside it.

Everything here is light; the file is run under the shared lock for the box's sake.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import random
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import dkim
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import legacy_world_support as legacy_world
import one_reading_scenarios as sc
import served_bytes
from backfill_support import (
    Run,
    assert_counts_right,
    blob_rows,
    connect,
    form_view,
    joined_view,
    legacy_view,
    make_runner,
    soak_form,
)
from blob_schema_support import Db, World, make_db
from legacy_store_support import legacy_file, legacy_item, legacy_outbound
from pyexchangeserver.admin import blobs
from pyexchangeserver.smtp import outbound as outbound_module
from pyexchangeserver.smtp import outstream
from pyexchangeserver.smtp.outbound import OutboundRelay, make_dkim_signer, smarthost_sender
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    OutboundMessage,
    OutboundState,
    blobstore,
    copy_item,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    delete_item,
    move_item,
    remove_attachment,
    session_scope,
    update_item,
)
from store.test_accessor import Box, row
from store.test_accessor import box as box
from store.test_accessor import db as db
from store.test_admin import (
    FILES,
    HEAD,
    QUEUE,
    SHAPES,
    WorldDb,
    message_of,
    pattern,
    seed,
)
from store.test_admin import world as world
from store.test_legacy_world import AS_WRITTEN, WORLD, forms_of

KIB = 1024
MIB = 1024 * KIB

_ = db  # (the accessor tests' database, which ``box`` is made over)


@pytest.fixture(autouse=True)
def _a_roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands wait while the disk is above 85 %: whatever the box this runs on holds, they
    see a disk that is 10 % full (``test_admin`` does the same for its own)."""

    gib = 1 << 30

    def usage(path: Any) -> shutil._ntuple_diskusage:
        # (shutil's own shape and real sizes: the delivery's guard of the free space reads it too)
        return shutil._ntuple_diskusage(100 * gib, 10 * gib, 90 * gib)

    monkeypatch.setattr(shutil, "disk_usage", usage)


def make_backup(path: Path, destination: Path) -> Path:
    """A copy of the database by SQLite's backup API, as ``pyx-deploy`` takes one (the copy keeps
    the file header's write-ahead-log flag of its source)."""
    with connect(path) as source:
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
    return destination


def audit_clean(url: str, *, deep: bool = True) -> None:
    """``blobstore.audit`` of the database finds nothing wrong (the blobs hashed again)."""
    engine = create_db_engine(url)
    try:
        with session_scope(create_session_factory(engine)) as session:
            report = blobstore.audit(session, deep=deep)
    finally:
        engine.dispose()
    assert report.ok, "\n".join(report.lines())


@contextmanager
def factories(url: str) -> Iterator[tuple[sessionmaker[Session], sessionmaker[Session]]]:
    """The writing and the read-only session factories on the database, as the server has them."""
    write, read = create_db_engine(url), create_read_only_engine(url)
    try:
        yield create_session_factory(write), create_read_session_factory(read)
    finally:
        read.dispose()
        write.dispose()


# --------------------------------------------------------------------------- #
# 1. What a client is served does not change
# --------------------------------------------------------------------------- #

PHASES = (
    "as the previous release wrote it",
    "after store-blobs",
    "after --release-legacy",
    "after unshare-blobs",
)


def differences(left: Any, right: Any, where: str = "$") -> list[str]:
    """Where two dumps differ, as paths into them (a failing comparison of two dumps of every
    message of a world would otherwise print both)."""
    if type(left) is not type(right):
        return [f"{where}: {type(left).__name__} against {type(right).__name__}"]
    if isinstance(left, dict):
        found: list[str] = []
        for key in sorted(set(left) | set(right), key=str):
            if key not in left or key not in right:
                found.append(f"{where}.{key}: in one dump only")
            else:
                found += differences(left[key], right[key], f"{where}.{key}")
        return found
    if isinstance(left, list | tuple):
        if len(left) != len(right):
            return [f"{where}: {len(left)} entries against {len(right)}"]
        return [
            d
            for i, (a, b) in enumerate(zip(left, right, strict=True))
            for d in differences(a, b, f"{where}[{i}]")
        ]
    return [] if left == right else [f"{where}: {left!r} against {right!r}"]


@dataclass(frozen=True)
class Served:
    """Everything a client of the database is told about its mail at one moment: what the EWS, EAS
    and web handlers serve of every mail item, and the rows as the ORM reads them (the accessor
    joins each message and file, whichever form it is in)."""

    handlers: dict[str, Any]
    rows: dict[str, Any]

    def digests(self) -> dict[str, str]:
        """The two digests ``legacy_world_support.digests`` takes of the same dumps."""
        return {
            "rows": served_bytes.digest({k: self.rows[k] for k in ("items", "queue")})[:8],
            "served": served_bytes.digest({"served": self.handlers})[:8],
        }


async def look(factory: sessionmaker[Session], read_factory: sessionmaker[Session]) -> Served:
    return Served(await served_bytes.dump_served(factory, read_factory), sc.dump_world(factory))


def assert_served_alike(seen: dict[str, Served]) -> None:
    first, *rest = PHASES
    for phase in rest:
        found = differences(seen[first].handlers, seen[phase].handlers)
        found += differences(seen[first].rows, seen[phase].rows, "$rows")
        assert not found, f"{phase} serves other bytes than {first}:\n" + "\n".join(found[:8])


def old_bytes_left(path: Path) -> dict[str, int]:
    """How many rows of each table still hold bytes in the old column."""
    with connect(path) as con:
        return {
            table: con.execute(
                f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL AND length({column}) > 0"
            ).fetchone()[0]
            for table, column in (
                ("item", "mime_blob"),
                ("attachment", "content"),
                ("outbound_message", "mime_blob"),
            )
        }


async def test_what_a_client_is_served_is_the_same_through_the_backfill_release_and_unshare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The database the previous release itself wrote (a copy of the fixture), through each step
    of the way there and back. Every dump is also the one 9fbbb8b gave of the world (its digests),
    so the dumps are not only compared with each other."""
    fixture = legacy_world.copy_of(legacy_world.FIXTURE, tmp_path)
    run = make_runner(monkeypatch, capsys, f"sqlite+pysqlite:///{fixture}")
    seen: dict[str, Served] = {}
    async with legacy_world.opened(fixture, monkeypatch) as env:
        seen[PHASES[0]] = await look(env.factory, env.read_factory)
        assert seen[PHASES[0]].digests() == WORLD
        assert forms_of(fixture) == AS_WRITTEN

        converted = run("store-blobs", "--pause", "0")
        assert converted.code == 0, converted
        seen[PHASES[1]] = await look(env.factory, env.read_factory)
        assert forms_of(fixture)[:3] == ((0, 17), (0, 30), (0, 2))

        backup = make_backup(fixture, tmp_path / "fresh.db")
        released = run(
            "store-blobs",
            "--release-legacy",
            "--i-have-a-fresh-backup",
            str(backup),
            "--pause",
            "0",
        )
        assert released.code == 0, released
        seen[PHASES[2]] = await look(env.factory, env.read_factory)
        left = old_bytes_left(fixture)
        assert left["item"] == 0 and left["attachment"] == 0, left  # (served from the new form)

        undone = run("unshare-blobs", "--pause", "0")
        assert undone.code == 0, undone
        seen[PHASES[3]] = await look(env.factory, env.read_factory)
        assert forms_of(fixture) == AS_WRITTEN
    assert_served_alike(seen)
    for phase, served in seen.items():
        assert served.digests() == WORLD, phase


@pytest.mark.no_schema_validation
async def test_the_old_codes_worlds_are_served_the_same_through_the_backfill_release_and_unshare(
    world: WorldDb,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The worlds of ``shared_store_scenarios`` that the commands' tests play (a stored corpus,
    EAS SendMail, inbound mail to two mailboxes, the Mac's pair of requests, the web's upload and
    send, a rule's redirect, the delete of one of two copies), written by the code of the new form
    and put in the previous release's by ``as_legacy``: the same dumps at every step.

    Not checked against the vendored schemas, as the six cases of ``NUL_SHAPE`` of the gates
    are not: the stored corpus holds the message with NUL bytes in its body, whose OPAQUE body the
    XML library refuses. The answers are the same at every step, which is what is judged here; the
    schemas judge the same answers in the gates."""
    run = make_runner(monkeypatch, capsys, world.url)
    seen: dict[str, Served] = {}
    with factories(world.url) as (write, read):
        seen[PHASES[0]] = await look(write, read)
        assert run("store-blobs", "--pause", "0").code == 0
        seen[PHASES[1]] = await look(write, read)
        backup = make_backup(world.path, tmp_path / "fresh.db")
        released = run(
            "store-blobs",
            "--release-legacy",
            "--i-have-a-fresh-backup",
            str(backup),
            "--pause",
            "0",
        )
        assert released.code == 0, released
        seen[PHASES[2]] = await look(write, read)
        assert run("unshare-blobs", "--pause", "0").code == 0
        seen[PHASES[3]] = await look(write, read)
    assert_served_alike(seen)
    assert seen[PHASES[0]].handlers["ews"], "the world serves mail"


# --------------------------------------------------------------------------- #
# 2. One form, whoever wrote it
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Written:
    """The ids of the rows the accessor wrote, by the label of the shape they hold."""

    items: dict[str, int]
    files: dict[str, int]
    queue: dict[str, int]


def write_through_the_accessor(url: str, where: World) -> Written:
    """Every shape, file and queued row of the commands' tests, as the accessor stores them:
    ORM rows with the attribute assigned (an ``Item(mime_blob=...)``, an
    ``Attachment(content=...)``, an ``OutboundMessage(mime_blob=...)``), put into the store by the
    flush."""
    engine = create_db_engine(url)
    items: dict[str, int] = {}
    attached: dict[str, int] = {}
    queued: dict[str, int] = {}
    try:
        with session_scope(create_session_factory(engine)) as session:
            mid = int(session.scalar(select(func.coalesce(func.max(Item.mid), 0))) or 0)

            def new_item(subject: str, raw: bytes | None) -> Item:
                nonlocal mid
                mid += 1
                item = Item(
                    mailbox_id=where.mailbox_id,
                    folder_id=where.folder_id,
                    mid=mid,
                    added_to_folder_cn=1,
                    change_number=1,
                    subject=subject,
                    mime_blob=raw,
                )
                session.add(item)
                session.flush()
                return item

            for label, raw in SHAPES.items():
                items[label] = new_item(f"{label} (accessor)", raw).id
            owner = new_item("the owner of the files (accessor)", None)
            for number, (label, data) in enumerate(FILES.items()):
                attachment = Attachment(
                    item_id=owner.id,
                    attach_number=number,
                    name=f"{label} (accessor)",
                    content=data,
                    size=len(data or b""),
                )
                session.add(attachment)
                session.flush()
                attached[label] = attachment.id
            for label, (raw, state) in QUEUE.items():
                message = OutboundMessage(
                    envelope_from="alice@example.com",
                    envelope_to="[]",
                    state=OutboundState(state),
                    mime_blob=raw,
                )
                session.add(message)
                session.flush()
                queued[label] = message.id
    finally:
        engine.dispose()
    return Written(items, attached, queued)


@dataclass(frozen=True)
class Stored:
    """A row's blob-store columns, with the blob it refers to by what it is (its hash and size) and
    by its id."""

    head: bytes | None
    body: tuple[str, int] | None
    length: int | None
    blob_id: int | None


def stored_columns(path: Path, table: str, row_id: int) -> Stored:
    """The columns of a message or file that say where its bytes are, read by SQL."""
    reference = {"item": "mime_body_id", "outbound_message": "body_id", "attachment": "blob_id"}[
        table
    ]
    columns = (
        f"NULL, {reference}, NULL" if table == "attachment" else f"mime_head, {reference}, mime_len"
    )
    with connect(path) as con:
        head, blob_id, length = con.execute(
            f"SELECT {columns} FROM {table} WHERE id = ?", (row_id,)
        ).fetchone()
        body = None
        if blob_id is not None:
            sha, size = con.execute(
                "SELECT sha256, size FROM blob WHERE id = ?", (blob_id,)
            ).fetchone()
            body = (bytes(sha).hex(), size)
    return Stored(None if head is None else bytes(head), body, length, blob_id)


def pairs(made: Any, written: Written) -> list[tuple[str, int, int, str]]:
    """``(table, the row the backfill converted, the row the accessor wrote, the label)`` for every
    shape, every file and every queued row."""
    return [
        *(("item", made.items[k], written.items[k], k) for k in SHAPES),
        *(("attachment", made.files[k], written.files[k], k) for k in FILES),
        *(("outbound_message", made.outbound[k], written.queue[k], k) for k in QUEUE),
    ]


def a_world_of_both(tmp_path: Path) -> tuple[Any, World]:
    """The legacy rows of the commands' tests (``seed``) and the mailbox they are in."""
    made = seed(tmp_path)
    with connect(made.path) as con:
        where = World(*con.execute("SELECT mailbox_id, folder_id FROM item").fetchone())
    return made, where


@pytest.mark.parametrize("first", ["the accessor", "the backfill"])
def test_a_message_and_a_file_are_in_one_form_whoever_wrote_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first: str,
) -> None:
    """For every shape of the commands' tests and every file, and the queue's empty rows: the rows
    ``store-blobs`` converts and the rows the accessor writes of the same bytes have the same
    ``mime_head``, the same ``mime_len``, the same body (one blob, shared by the two rows) and the
    same file ``blob_id``. Whichever came first: the backfill finds the accessor's blob by its hash,
    and the accessor finds the backfill's."""
    made, where = a_world_of_both(tmp_path)
    run = make_runner(monkeypatch, capsys, made.url)
    if first == "the accessor":
        written = write_through_the_accessor(made.url, where)
        assert run("store-blobs", "--pause", "0").code == 0
    else:
        assert run("store-blobs", "--pause", "0").code == 0
        written = write_through_the_accessor(made.url, where)

    compared = 0
    for table, converted, accessor, label in pairs(made, written):
        a = stored_columns(made.path, table, converted)
        b = stored_columns(made.path, table, accessor)
        assert a == b, f"{table} {label}: converted {a}, written by the accessor {b}"
        compared += 1
    assert compared == len(SHAPES) + len(FILES) + len(QUEUE)
    # one blob each, whoever put it there: referred to by both rows
    rows = blob_rows(made.path)
    assert len({sha for sha, _size, _refs in rows.values()}) == len(rows)
    for table, converted, _accessor, label in pairs(made, written):
        blob_id = stored_columns(made.path, table, converted).blob_id
        if blob_id is not None:
            assert rows[blob_id][2] >= 2, f"{table} {label}: the blob is not shared"
    assert_counts_right(made.path)
    audit_clean(made.url)


def test_the_rows_are_the_same_in_every_column_once_the_legacy_bytes_are_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The soak keeps the legacy bytes of a converted row and the accessor writes none; the release
    ends the difference: a converted row is the row the accessor writes, in every column of the
    blob store and in the legacy column (NULL, and ``b""`` for the queue's NOT NULL one). (A queued
    send is the relay's: see the release of the queue, below.)"""
    made, where = a_world_of_both(tmp_path)
    run = make_runner(monkeypatch, capsys, made.url)
    written = write_through_the_accessor(made.url, where)
    assert run("store-blobs", "--pause", "0").code == 0
    backup = make_backup(made.path, tmp_path / "fresh.db")
    released = run(
        "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup), "--pause", "0"
    )
    assert released.code == 0, released
    old = legacy_view(made.path)
    for table, converted, accessor, label in pairs(made, written):
        assert stored_columns(made.path, table, converted) == stored_columns(
            made.path, table, accessor
        ), label
        if (table, label) != ("outbound_message", "queued"):
            assert old[(table, converted)] == old[(table, accessor)], (table, label)
    audit_clean(made.url)


# --------------------------------------------------------------------------- #
# 3. The backfill while the server writes
# --------------------------------------------------------------------------- #

SMALL = ("s1", "s2", "s3", "s4", "s5", "s6")
BIG = ("b1", "b2")
BIG_BYTES = 400 * KIB
BIG_FILE_BYTES = 300 * KIB
#: The backfill's slice for these tests: a message or a file over it is a slice of its own, which
#: is stored and linked in two transactions.
SLICE_BYTES = 100 * KIB
LIMITS = blobs.Limits(slice_bytes=SLICE_BYTES, slice_rows=200, pause=0)

REWRITTEN = message_of(b"rewritten by the server while the backfill ran", HEAD + b"X-Edited: 1\r\n")
REWRITTEN_FILE = b"a file written by the server while the backfill ran"

Key = tuple[str, int]


@dataclass(frozen=True)
class Mail:
    """A mailbox in the form the previous release wrote: small messages with a small file each
    (the third has the second's bytes, message and file: one body, two references), two messages
    of 400 KiB with a file of 300 KiB each, and a queued send."""

    box: Box
    items: dict[str, int]
    files: dict[str, int]
    queue: int
    raw: dict[str, bytes]
    file_raw: dict[str, bytes]

    @property
    def path(self) -> Path:
        return self.box.db.path

    @property
    def url(self) -> str:
        return self.box.db.url


def make_mail(box: Box) -> Mail:
    raw: dict[str, bytes] = {}
    file_raw: dict[str, bytes] = {}
    for n, label in enumerate(SMALL):
        raw[label] = message_of(pattern(3 * KIB, 100 + n))
        file_raw[label] = pattern(2 * KIB, 300 + n)
    raw["s3"], file_raw["s3"] = raw["s2"], file_raw["s2"]
    for n, label in enumerate(BIG):
        raw[label] = message_of(pattern(BIG_BYTES, 200 + n))
        file_raw[label] = pattern(BIG_FILE_BYTES, 400 + n)
    items: dict[str, int] = {}
    files: dict[str, int] = {}
    with session_scope(box.db.factory) as session:
        for label in (*SMALL, *BIG):
            items[label] = legacy_item(
                session, box.mailbox_id, box.inbox_id, raw[label], subject=label
            )
            files[label] = legacy_file(session, items[label], file_raw[label], name=f"{label}.bin")
        queue = legacy_outbound(session, message_of(b"waiting for the relay"))
    return Mail(box, items, files, queue, raw, file_raw)


@dataclass
class Left:
    """What an action left behind that the check needs: the copy it made, the columns a flag or a
    move wrote."""

    copy: int | None = None
    columns: dict[str, Any] = field(default_factory=dict)


def item_columns(path: Path, item_id: int) -> dict[str, Any]:
    with connect(path) as con:
        cursor = con.execute(
            "SELECT folder_id, mid, is_read, change_number, updated_at FROM item WHERE id = ?",
            (item_id,),
        )
        names = [d[0] for d in cursor.description]
        found = cursor.fetchone()
    return dict(zip(names, found, strict=True)) if found else {}


def owner_of(path: Path, file_id: int) -> int:
    with connect(path) as con:
        return int(
            con.execute("SELECT item_id FROM attachment WHERE id = ?", (file_id,)).fetchone()[0]
        )


# What the server does to a row the backfill may be about to convert, each through the code of the
# server (the accessor, ``copy_item``, ``delete_item``, ``move_item``, ``update_item``) and never
# by SQL.


def write_the_item(mail: Mail, item_id: int) -> Left:
    with session_scope(mail.box.db.factory) as session:
        row(session, Item, item_id).mime_blob = REWRITTEN
    return Left()


def copy_the_item(mail: Mail, item_id: int) -> Left:
    with session_scope(mail.box.db.factory) as session:
        drafts = row(session, Folder, mail.box.drafts_id)
        return Left(copy=copy_item(session, row(session, Item, item_id), drafts).id)


def delete_the_item(mail: Mail, item_id: int) -> Left:
    with session_scope(mail.box.db.factory) as session:
        delete_item(session, row(session, Item, item_id))
    return Left()


def move_the_item(mail: Mail, item_id: int) -> Left:
    with session_scope(mail.box.db.factory) as session:
        drafts = row(session, Folder, mail.box.drafts_id)
        move_item(session, row(session, Item, item_id), drafts, assign_new_mid=True)
    return Left(columns=item_columns(mail.path, item_id))


def flag_the_item(mail: Mail, item_id: int) -> Left:
    with session_scope(mail.box.db.factory) as session:
        update_item(session, row(session, Item, item_id), is_read=True)
    return Left(columns=item_columns(mail.path, item_id))


ITEM_ACTIONS: dict[str, Callable[[Mail, int], Left]] = {
    "an accessor write": write_the_item,
    "a CopyItem": copy_the_item,
    "a delete": delete_the_item,
    "a move": move_the_item,
    "a flag change": flag_the_item,
}

#: When the server acts, relative to the backfill: in the ``before_write`` hook of a slice of whole
#: rows; in the hook of a row that is a slice of its own; between the stage and the link of such a
#: row.
MOMENTS = ("a slice of whole rows", "before a large row's stage", "between a stage and its link")


def run_backfill(
    url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_write: Callable[[str, Any], None] | None = None,
    between: Callable[[str, int], None] | None = None,
) -> tuple[Any, list[Key]]:
    """The backfill with slices of ``SLICE_BYTES``. ``before_write(table, ids)`` is the hook of the
    commands (after a slice's rows were read, before the lock is asked for); ``between(table, id)``
    runs after the stage of a large row and before its link. Returns the report and the rows the
    backfill joined again and compared with their legacy bytes (inside a slice, or in a link that
    could not tell that nobody else had written)."""
    compared: list[Key] = []
    real_verify, real_link = blobs.verify_row, blobs._link_large

    def verify(session: Any, driver: Any, kind: Any, row_id: int, length: int) -> None:
        compared.append((kind.name, row_id))
        real_verify(session, driver, kind, row_id, length)

    def link(engines: Any, step: Any, row_: Any, *rest: Any) -> Any:
        if between is not None:
            between(step.kind.name, row_.row_id)
        return real_link(engines, step, row_, *rest)

    monkeypatch.setattr(blobs, "verify_row", verify)
    monkeypatch.setattr(blobs, "_link_large", link)
    with blobs.open_engines(url) as engines:
        report = blobs.backfill(
            engines, limits=LIMITS, hooks=blobs.Hooks(before_write=before_write)
        )
    return report, compared


def backfill_with(
    mail: Mail,
    monkeypatch: pytest.MonkeyPatch,
    *,
    table: str,
    victim: int,
    moment: str,
    act: Callable[[], Left],
) -> tuple[Any, Left]:
    """The backfill, with ``act`` run once at ``moment`` of the slice that holds row ``victim`` of
    ``table``; the report and what ``act`` left."""
    done: list[Left] = []

    def once() -> None:
        if not done:
            done.append(act())

    def before_write(name: str, ids: Any) -> None:
        if moment != MOMENTS[2] and name == table and victim in ids:
            once()

    def between(name: str, row_id: int) -> None:
        if moment == MOMENTS[2] and name == table and row_id == victim:
            once()

    report, _compared = run_backfill(
        mail.url, monkeypatch, before_write=before_write, between=between
    )
    assert len(done) == 1, f"the server never acted: {moment} did not come"
    return report, done[0]


def settled_rows(
    mail: Mail, before: dict[Key, bytes | None], report: Any, *, deleted_later: Any = None
) -> None:
    """What holds whatever the server did: no row failed, every count is right, the audit is clean
    and every row that is in both forms joins to the legacy bytes it was written with.
    ``deleted_later``: the rows (by table) the run converted and the server deleted after."""
    text = "\n".join(report.lines())
    assert report.ok and not report.problems and not report.left, text
    assert "MISMATCH" not in text and "FAILED" not in text, text
    assert_counts_right(mail.path)
    audit_clean(mail.url)
    with blobs.open_engines(mail.url) as engines:
        compared = blobs.compare_legacy(engines.read)
    assert compared.ok, "\n".join(compared.lines())
    joined, forms, now = joined_view(mail.path), form_view(mail.path), legacy_view(mail.path)
    for key, form in forms.items():
        if form == "both":
            assert joined[key] == now[key] == before[key], key
    # what the report counts is the rows that are in both forms now (and the ones deleted since)
    for table in ("item", "attachment", "outbound_message"):
        both = sum(1 for k, v in forms.items() if k[0] == table and v == "both")
        both += (deleted_later or {}).get(table, 0)
        assert report.converted.get(table, 0) == both, (table, report.converted, both)


def others_converted(mail: Mail, before: dict[Key, bytes | None], apart: set[Key]) -> None:
    """Every legacy row but the ones the server dealt with is converted: in both forms, and joining
    to the bytes it was written with."""
    forms, joined = form_view(mail.path), joined_view(mail.path)
    for key, value in before.items():
        if key in apart:
            continue
        assert forms[key] == soak_form(key, value), key
        if value is not None:
            assert joined[key] == value, key


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("action", list(ITEM_ACTIONS))
def test_the_server_changes_a_message_the_backfill_is_about_to_convert(
    box: Box, monkeypatch: pytest.MonkeyPatch, action: str, moment: str
) -> None:
    mail = make_mail(box)
    before = legacy_view(mail.path)
    label = "s3" if moment == MOMENTS[0] else "b1"
    victim = mail.items[label]
    report, left = backfill_with(
        mail,
        monkeypatch,
        table="item",
        victim=victim,
        moment=moment,
        act=lambda: ITEM_ACTIONS[action](mail, victim),
    )
    settled_rows(mail, before, report)
    forms, joined, now = form_view(mail.path), joined_view(mail.path), legacy_view(mail.path)
    key: Key = ("item", victim)
    file_key: Key = ("attachment", mail.files[label])
    apart = {key, file_key}
    if action == "an accessor write":
        assert forms[key] == "new" and joined[key] == REWRITTEN and now[key] is None
        assert report.changed >= 1  # (the row had left the legacy form when the backfill came)
        assert forms[file_key] == "both" and joined[file_key] == mail.file_raw[label]
        apart = {key}
    elif action == "a CopyItem":
        assert left.copy is not None
        copy: Key = ("item", left.copy)
        assert forms[key] == "both" and joined[key] == mail.raw[label]
        assert forms[copy] == "new" and joined[copy] == mail.raw[label]
        assert stored_columns(mail.path, "item", victim) == stored_columns(
            mail.path, "item", left.copy
        )
        copied = [k for k in forms if k[0] == "attachment" and k not in before]
        assert [joined[k] for k in copied] == [mail.file_raw[label]]
        apart = {copy, *copied}
    elif action == "a delete":
        assert key not in forms and file_key not in forms
        assert report.changed >= 1
    elif action == "a move":
        columns = item_columns(mail.path, victim)
        assert columns == left.columns, "the backfill left the row as the move wrote it"
        assert columns["folder_id"] == mail.box.drafts_id
        apart = set()
    else:
        columns = item_columns(mail.path, victim)
        assert columns == left.columns, "the backfill left the row as the flag wrote it"
        assert columns["is_read"] == 1
        apart = set()
    others_converted(mail, before, apart)


FILE_ACTIONS = (
    "an accessor write",
    "a CopyItem",
    "a delete of the file",
    "a delete of the item",
    "a move",
    "a flag change",
)


def do_to_the_file(mail: Mail, action: str, file_id: int) -> Left:
    owner = owner_of(mail.path, file_id)
    if action == "an accessor write":
        with session_scope(mail.box.db.factory) as session:
            row(session, Attachment, file_id).content = REWRITTEN_FILE
        return Left()
    if action == "a delete of the file":
        with session_scope(mail.box.db.factory) as session:
            remove_attachment(session, row(session, Attachment, file_id))
        return Left()
    return {
        "a CopyItem": copy_the_item,
        "a delete of the item": delete_the_item,
        "a move": move_the_item,
        "a flag change": flag_the_item,
    }[action](mail, owner)


@pytest.mark.parametrize("moment", [MOMENTS[0], MOMENTS[2]])
@pytest.mark.parametrize("action", FILE_ACTIONS)
def test_the_server_changes_a_file_the_backfill_is_about_to_convert(
    box: Box, monkeypatch: pytest.MonkeyPatch, action: str, moment: str
) -> None:
    mail = make_mail(box)
    before = legacy_view(mail.path)
    label = "s3" if moment == MOMENTS[0] else "b1"
    victim = mail.files[label]
    report, left = backfill_with(
        mail,
        monkeypatch,
        table="attachment",
        victim=victim,
        moment=moment,
        act=lambda: do_to_the_file(mail, action, victim),
    )
    # (the owner of the file was converted before its files were reached, and then deleted)
    deleted = {"item": 1} if action == "a delete of the item" else None
    settled_rows(mail, before, report, deleted_later=deleted)
    forms, joined, now = form_view(mail.path), joined_view(mail.path), legacy_view(mail.path)
    key: Key = ("attachment", victim)
    owner: Key = ("item", mail.items[label])
    apart = {key}
    if action == "an accessor write":
        assert forms[key] == "new" and joined[key] == REWRITTEN_FILE and now[key] is None
        assert report.changed >= 1
    elif action == "a CopyItem":
        assert left.copy is not None
        assert forms[key] == "both" and joined[key] == mail.file_raw[label]
        copied = [k for k in forms if k[0] == "attachment" and k not in before]
        assert [forms[k] for k in copied] == ["new"]
        assert [joined[k] for k in copied] == [mail.file_raw[label]]
        assert stored_columns(mail.path, "attachment", victim) == stored_columns(
            mail.path, "attachment", copied[0][1]
        )
        apart = {("item", left.copy), *copied}
    elif action == "a delete of the file":
        assert key not in forms and forms[owner] == "both"
    elif action == "a delete of the item":
        assert key not in forms and owner not in forms
        apart = {key, owner}
    else:
        apart = set()
    others_converted(mail, before, apart)


@pytest.mark.parametrize("moment", [MOMENTS[0], MOMENTS[1]])
def test_the_relay_settles_a_queued_send_the_backfill_is_about_to_convert(
    box: Box, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """The relay's settle is an accessor write of ``mime_blob = b""`` (and the state): the row ends
    in the empty form, with no blob, and is not converted again."""
    mail = make_mail(box)
    before = legacy_view(mail.path)

    def settle() -> Left:
        with session_scope(mail.box.db.factory) as session:
            sent = row(session, OutboundMessage, mail.queue)
            sent.mime_blob = b""
            sent.state = OutboundState.SENT
        return Left()

    report, _left = backfill_with(
        mail, monkeypatch, table="outbound_message", victim=mail.queue, moment=moment, act=settle
    )
    settled_rows(mail, before, report)
    key: Key = ("outbound_message", mail.queue)
    assert form_view(mail.path)[key] == "new" and joined_view(mail.path)[key] == b""
    assert legacy_view(mail.path)[key] == b""
    assert report.changed >= 1
    others_converted(mail, before, {key})


def test_the_server_writes_through_the_soak_week_and_the_two_forms_still_agree(
    box: Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After the backfill the rows are in both forms for a week, and the server goes on writing
    (release N writes the new form only): a message rewritten, a file replaced, a copy, a delete, a
    move, a flag, a settle. A row it rewrites has left the legacy bytes behind (the accessor empties
    the old column), so ``check-blobs --compare-legacy`` has nothing stale to find; every other row
    is still its legacy bytes. Then the release with a backup, and the way back: every row but the
    ones the server wrote is what it was, and those are the bytes the server wrote."""
    mail = make_mail(box)
    run = make_runner(monkeypatch, capsys, mail.url)
    before = legacy_view(mail.path)
    assert run("store-blobs", "--pause", "0").code == 0
    write_the_item(mail, mail.items["s1"])
    with session_scope(box.db.factory) as session:
        row(session, Attachment, mail.files["s4"]).content = REWRITTEN_FILE
        sent = row(session, OutboundMessage, mail.queue)
        sent.mime_blob = b""
        sent.state = OutboundState.SENT
    copy = copy_the_item(mail, mail.items["b2"]).copy
    delete_the_item(mail, mail.items["s5"])
    move_the_item(mail, mail.items["s6"])
    flag_the_item(mail, mail.items["s2"])
    assert copy is not None

    compared = run("check-blobs", "--deep", "--compare-legacy")
    assert compared.code == 0, compared
    assert run("repair-blobs").code == 0
    assert_counts_right(mail.path)
    audit_clean(mail.url)
    forms = form_view(mail.path)
    assert forms[("item", mail.items["s1"])] == "new"  # (rewritten: no stale old copy)
    assert forms[("attachment", mail.files["s4"])] == "new"
    assert forms[("item", mail.items["s2"])] == "both"  # (flagged: still its old bytes)
    assert forms[("item", mail.items["s6"])] == "both"  # (moved)

    backup = make_backup(mail.path, box.db.path.parent / "fresh.db")
    released = run(
        "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup), "--pause", "0"
    )
    assert released.code == 0, released
    assert run("unshare-blobs", "--pause", "0").code == 0
    now = legacy_view(mail.path)
    written = {
        ("item", mail.items["s1"]): REWRITTEN,
        ("attachment", mail.files["s4"]): REWRITTEN_FILE,
        ("outbound_message", mail.queue): b"",
        ("item", copy): mail.raw["b2"],
    }
    gone = {("item", mail.items["s5"]), ("attachment", mail.files["s5"])}
    for key, value in before.items():
        if key not in gone:
            assert now[key] == written.get(key, value), key
    assert gone.isdisjoint(now)
    assert now[("item", copy)] == mail.raw["b2"]  # (the copy, a row the backfill never saw)
    assert set(form_view(mail.path).values()) <= {"legacy", "none"}
    audit_clean(mail.url)


@dataclass(frozen=True)
class Crowd:
    """A mailbox of sixty messages in the form the previous release wrote, each with a file of its
    own, four of them over the slice of the test that uses it."""

    box: Box
    raw: dict[int, bytes]

    @property
    def path(self) -> Path:
        return self.box.db.path

    @property
    def url(self) -> str:
        return self.box.db.url


def make_crowd(box: Box) -> Crowd:
    raw: dict[int, bytes] = {}
    with session_scope(box.db.factory) as session:
        for n in range(60):
            size = 150 * KIB if n % 15 == 0 else 700 + 13 * n
            data = message_of(pattern(size, 500 + n))
            item_id = legacy_item(session, box.mailbox_id, box.inbox_id, data, subject=f"c{n}")
            legacy_file(session, item_id, pattern(500 + n, 900 + n), name=f"c{n}.bin")
            raw[item_id] = data
    return Crowd(box, raw)


class Writer(threading.Thread):
    """A server thread: each step is a whole request of the server's own code on a message it owns
    (an accessor write, a flag, a move, a CopyItem, a delete), committed before the next, and the
    bytes the message holds after the steps that committed. Nobody else writes its messages, so the
    last bytes it wrote are what the row must end with, whatever the backfill did meanwhile."""

    def __init__(
        self,
        crowd: Crowd,
        owned: list[int],
        seed: int,
        *,
        steps: int,
        warmed: int,
        go: threading.Event,
    ) -> None:
        super().__init__(daemon=True)
        self.crowd, self.owned, self.rng = crowd, list(owned), random.Random(seed)
        self.steps, self.warmed, self.go = steps, warmed, go
        self.ready = threading.Event()
        self.expected: dict[int, bytes | None] = {i: crowd.raw[i] for i in owned}
        self.failure: BaseException | None = None
        self.committed = 0

    def run(self) -> None:
        try:
            for step in range(self.steps):
                if step == self.warmed:
                    self.ready.set()  # (it has written; now the backfill may begin)
                    assert self.go.wait(120), "the backfill never converted a row"
                if self.owned:
                    self.one_request()
        except BaseException as error:  # noqa: BLE001 - reported by the test
            self.failure = error
        finally:
            self.ready.set()

    def request(self, work: Callable[[Session], None]) -> None:
        """One request: a write transaction of the server's, tried again if the lock is held past
        the busy timeout (the server answers that with an error, a client sends it again)."""
        for _ in range(60):
            try:
                with session_scope(self.crowd.box.db.factory) as session:
                    work(session)
                self.committed += 1
                return
            except OperationalError as error:
                if "locked" not in str(error) and "busy" not in str(error):
                    raise
                time.sleep(0.05)
        raise AssertionError("the write lock was never free")

    def one_request(self) -> None:
        item_id = self.rng.choice(self.owned)
        action = self.rng.choice(("rewrite", "flag", "move", "copy", "delete"))
        box = self.crowd.box
        size = self.rng.choice((600, 5_000, 150 * KIB))
        rewritten = message_of(pattern(size, self.rng.randrange(10_000)))  # (drawn once)
        made: list[int] = []

        def work(session: Session) -> None:
            item = row(session, Item, item_id)
            if action == "rewrite":
                item.mime_blob = rewritten
            elif action == "flag":
                update_item(session, item, is_read=True)
            elif action == "move":
                other = box.drafts_id if item.folder_id == box.inbox_id else box.inbox_id
                move_item(session, item, row(session, Folder, other), assign_new_mid=True)
            elif action == "copy":
                made[:] = [copy_item(session, item, row(session, Folder, box.drafts_id)).id]
            else:
                delete_item(session, item)

        self.request(work)
        if action == "rewrite":
            self.expected[item_id] = rewritten
        elif action == "copy":
            self.expected[made[0]] = self.expected[item_id]
            self.owned.append(made[0])
        elif action == "delete":
            self.expected[item_id] = None
            self.owned.remove(item_id)


def test_writers_and_the_backfill_running_together_leave_every_row_as_its_last_writer_left_it(
    box: Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server writes from two threads while the backfill converts a crowd of messages (each
    with a file, a few over the slice) in small slices: real locks, real contention. The turn is
    arranged by events and not by the clock: each writer commits some requests first, the backfill
    waits for them, and the writers wait for its first converted row before the rest. Whatever the
    interleaving after that, every message the writers own ends with the last bytes written to it
    (or is gone), every row left in the legacy form is converted by the next pass, and the counts,
    the audit and the comparison with the legacy bytes are right."""
    crowd = make_crowd(box)
    run = make_runner(monkeypatch, capsys, crowd.url)
    converting = threading.Event()
    owned = [list(crowd.raw)[k::2] for k in range(2)]
    writers = [Writer(crowd, owned[k], 40 + k, steps=40, warmed=5, go=converting) for k in range(2)]
    began: list[bool] = []

    def before_write(table: str, ids: Any) -> None:
        if not began:  # (the first slice: the writers have each made their first requests)
            began.append(True)
            assert all(w.ready.wait(120) for w in writers), "the writers never got going"

    def after_row(table: str, row_id: int) -> None:
        converting.set()

    for writer in writers:
        writer.start()
    try:
        with blobs.open_engines(crowd.url) as engines:
            during = blobs.backfill(
                engines,
                limits=blobs.Limits(slice_bytes=64 * KIB, slice_rows=4, pause=0.005),
                hooks=blobs.Hooks(before_write=before_write, after_row=after_row),
            )
    finally:
        converting.set()
        for writer in writers:
            writer.join(300)
    assert [w.failure for w in writers] == [None, None]
    assert all(w.committed >= 10 for w in writers)
    assert during.ok, "\n".join(during.lines())
    after = run("store-blobs", "--pause", "0")  # (what a pass missed, if anything, is converted)
    assert after.code == 0, after
    forms, joined = form_view(crowd.path), joined_view(crowd.path)
    assert "legacy" not in forms.values()
    expected: dict[int, bytes | None] = {}
    for writer in writers:
        expected |= writer.expected
    for item_id, want in expected.items():
        key: Key = ("item", item_id)
        if want is None:
            assert key not in forms, key
        else:
            assert joined[key] == want, key
    assert_counts_right(crowd.path)
    audit_clean(crowd.url)
    assert run("check-blobs", "--deep", "--compare-legacy").code == 0


# --------------------------------------------------------------------------- #
# 4. The relay during the backfill
# --------------------------------------------------------------------------- #

REMOTE = "bob@remote.example"
SENDER = "alice@example.com"


def relayed_message(size: int) -> bytes:
    """A message of about ``size`` bytes the relay signs: CRLF lines throughout, no line that
    starts with a period, and ending with a line end, so that what the far end is sent after the
    signature is the stored bytes themselves."""
    head = (
        f"From: Alice <{SENDER}>\r\nTo: Bob <{REMOTE}>\r\nSubject: relayed while converted\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <2b-07b-relay@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    ).encode()
    rng = random.Random(size)
    body = b"".join(
        "".join(rng.choices("abcdefghijklmnopqrstuvwxyz ", k=70)).encode() + b"\r\n"
        for _ in range(size // 72)
    )
    return head + body


@dataclass
class Relay:
    """A database with one send queued in the previous release's form."""

    db: Db
    row_id: int
    mime: bytes

    @property
    def path(self) -> Path:
        return self.db.path

    @property
    def url(self) -> str:
        return self.db.url


def queue_a_legacy_send(directory: Path, mime: bytes, name: str = "relay.db") -> Relay:
    directory.mkdir(exist_ok=True)
    db_ = make_db(directory, name)
    with session_scope(db_.factory) as session:
        row_id = legacy_outbound(
            session,
            mime,
            envelope_from=SENDER,
            envelope_to=json.dumps([REMOTE]),
            next_attempt_at=None,
        )
    db_.engine.dispose()
    return Relay(db_, row_id, mime)


@dataclass
class Watch:
    """What a watch over the relay's reads of the old column saw: every piece read, in order, as
    ``(read, piece)``, and how the action it was to run between two pieces went."""

    seen: list[tuple[int, int]] = field(default_factory=list)
    ran: list[bool] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)

    def acted(self) -> None:
        """The action ran, and did not fail. (An exception in it is raised in the relay's worker
        thread, where it would only show as an attempt the relay could not make.)"""
        if self.errors:
            raise self.errors[0]
        assert self.ran, f"the action never ran: the relay read {self.seen}"


def watch_the_pieces(
    monkeypatch: pytest.MonkeyPatch, at: tuple[int, int], action: Callable[[], None]
) -> Watch:
    """Run ``action`` once, right after the ``piece``-th piece of the ``read``-th read of a stored
    message in the old column has been read (``at`` is ``(read, piece)``): between two pieces. The
    relay reads the head (read 1), then the whole message to sign it (read 2), then the whole
    message again as it writes it to the far end (read 3)."""
    real = outstream.read_blob_piece
    watch = Watch()
    state = {"read": 0, "piece": 0}

    def spy(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        row_id: int,
        length: int,
        start: int,
        want: int,
    ) -> bytes:
        data = real(connection, table, column, row_id, length, start, want)
        if start == 0:
            state["read"] += 1
            state["piece"] = 0
        state["piece"] += 1
        here = (state["read"], state["piece"])
        watch.seen.append(here)
        if here == at and not watch.ran:
            watch.ran.append(True)
            try:
                action()
            except BaseException as error:
                watch.errors.append(error)
                raise
        return data

    monkeypatch.setattr(outstream, "read_blob_piece", spy)
    return watch


async def relay_once(relay: Relay, monkeypatch: pytest.MonkeyPatch) -> list[served_bytes.Received]:
    """One pass of the relay over the queue, as the product builds it (the write factory, the
    read-only one, the DKIM signer, the smarthost sender), to a far end on loopback that keeps what
    it is sent. Every message goes in pieces."""
    keys = served_bytes.dkim_keys()
    signer = make_dkim_signer("example.com", "sel", keys.pem)
    monkeypatch.setattr(outbound_module, "STREAM_BYTES", 1)
    async with served_bytes.Peer() as peer:
        sender = smarthost_sender(
            "127.0.0.1", peer.port, start_tls=False, local_hostname="relay.test"
        )
        with factories(relay.url) as (write, read):
            relayer = OutboundRelay(write, sender, dkim_signer=signer, read_factory=read)
            async with asyncio.timeout(300):
                await relayer.process_once()
    return peer.received


def assert_exactly_the_message(received: list[served_bytes.Received], mime: bytes) -> bytes:
    """The far end was sent the message, and only it: one DATA, a DKIM-Signature and then the
    stored bytes as they are stored, and the signature verifies. The wire with the signature's own
    values blanked is returned (what two runs are compared by)."""
    keys = served_bytes.dkim_keys()
    assert len(received) == 1, f"the far end was sent {len(received)} messages"
    wire = received[0].wire
    assert received[0].mail_from == SENDER and received[0].recipients == (REMOTE,)
    assert wire.endswith(mime), "the far end was not sent the stored message as it is"
    front = wire[: -len(mime)]
    assert front.lower().startswith(b"dkim-signature:") and front.endswith(b"\r\n")
    assert b"\r\n\r\n" not in front
    assert dkim.verify(wire, dnsfunc=lambda _name, timeout=5: keys.txt), "DKIM does not verify"
    return served_bytes.without_signature_values(wire)


def send_row(path: Path, row_id: int) -> dict[str, Any]:
    with connect(path) as con:
        cursor = con.execute(
            "SELECT state, attempts, last_error, next_attempt_at, mime_head, body_id, mime_len, "
            "mime_blob FROM outbound_message WHERE id = ?",
            (row_id,),
        )
        names = [d[0] for d in cursor.description]
        found = cursor.fetchone()
    return dict(zip(names, found, strict=True))


def assert_sent_and_settled(relay: Relay, attempts: int = 1) -> None:
    """The send was made ``attempts`` times and its row was settled: empty, in the form the
    accessor writes, with nothing counted for it."""
    sent = send_row(relay.path, relay.row_id)
    assert sent["state"] == "sent" and sent["attempts"] == attempts, sent
    assert (bytes(sent["mime_head"]), sent["body_id"], sent["mime_len"]) == (b"", None, 0)
    assert bytes(sent["mime_blob"]) == b""
    assert_counts_right(relay.path)
    audit_clean(relay.url)


def convert_in_the_background(url: str, *, large: bool) -> Callable[[], None]:
    """The backfill, as an administrator runs it beside the server (``large``: the message is a
    slice of its own, stored in one transaction and linked in another)."""

    def run() -> None:
        with blobs.open_engines(url) as engines:
            report = blobs.backfill(
                engines,
                limits=blobs.Limits(slice_bytes=SLICE_BYTES if large else 8 * MIB, pause=0),
            )
        assert report.ok, "\n".join(report.lines())

    return run


#: Where, in the three reads of the message, the row is converted: after the head, in the read
#: that signs it (after its first piece, and after its second) and in the read that sends it.
BETWEEN = [(1, 1), (2, 1), (2, 2), (3, 1), (3, 2)]
BETWEEN_IDS = [f"read {r} piece {p}" for r, p in BETWEEN]


@pytest.mark.parametrize("large", [False, True], ids=["whole rows", "stage and link"])
@pytest.mark.parametrize("at", BETWEEN, ids=BETWEEN_IDS)
async def test_the_far_end_is_sent_exactly_the_message_when_the_backfill_converts_it_midway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: tuple[int, int], large: bool
) -> None:
    """A queued send of the previous release is read from its old column (``BlobSource``), a piece
    through a handle of its own. The backfill converts it between two of them. It keeps the legacy
    bytes, so the pieces that follow are the pieces that went before: the far end is sent the
    message, once, and the signature verifies. The settle that follows leaves the row empty in the
    form the accessor writes, with the counts right."""
    mime = relayed_message(700 * KIB)
    relay = queue_a_legacy_send(tmp_path, mime)
    converted = convert_in_the_background(relay.url, large=large)
    midway: list[dict[str, Any]] = []

    def convert() -> None:
        converted()
        midway.append(send_row(relay.path, relay.row_id))

    watch = watch_the_pieces(monkeypatch, at, convert)
    received = await relay_once(relay, monkeypatch)
    watch.acted()
    assert midway[0]["mime_head"] is not None, "the row was converted between two pieces"
    assert bytes(midway[0]["mime_blob"]) == mime, "and its legacy bytes were kept"
    assert_exactly_the_message(received, mime)
    assert_sent_and_settled(relay)


async def test_the_backfill_changes_nothing_the_far_end_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same send twice, once with the backfill between two pieces of the read that sends it and
    once without: the far end is sent the same bytes (the signatures' own values aside)."""
    mime = relayed_message(700 * KIB)
    plain_relay = queue_a_legacy_send(tmp_path / "plain", mime)
    plain = assert_exactly_the_message(await relay_once(plain_relay, monkeypatch), mime)
    assert_sent_and_settled(plain_relay)

    relay = queue_a_legacy_send(tmp_path / "converted", mime)
    watch = watch_the_pieces(monkeypatch, (3, 1), convert_in_the_background(relay.url, large=False))
    received = await relay_once(relay, monkeypatch)
    watch.acted()
    assert assert_exactly_the_message(received, mime) == plain
    assert_sent_and_settled(relay)


async def test_a_conversion_between_the_queue_and_the_source_is_read_in_the_new_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is converted after the relay found it due and before it chose how to read it: the
    reader is then the one of the new form (``StoredSource``: the head from the row, the body's
    pieces), and the far end is sent the same message."""
    mime = relayed_message(700 * KIB)
    relay = queue_a_legacy_send(tmp_path, mime)
    converted = convert_in_the_background(relay.url, large=False)
    real = OutboundRelay._source
    chosen: list[type] = []

    def source(self: OutboundRelay, engine: Any, message: Any) -> Any:
        converted()  # (after _load_due measured the old column, before the source is chosen)
        found = real(self, engine, message)
        chosen.append(type(found))
        return found

    monkeypatch.setattr(OutboundRelay, "_source", source)
    received = await relay_once(relay, monkeypatch)
    assert chosen == [outstream.StoredSource]
    assert_exactly_the_message(received, mime)
    assert_sent_and_settled(relay)


# What the release does to a send in the relay's hands -------------------------------------------


def release_in_the_background(
    relay: Relay, directory: Path, reports: list[Any]
) -> Callable[[], None]:
    """The way an administrator gets to the release: the backfill, a backup of the converted
    database, then ``--release-legacy`` with it."""
    convert = convert_in_the_background(relay.url, large=False)

    def run() -> None:
        convert()
        backup = make_backup(relay.path, directory / "fresh.db")
        with blobs.open_engines(relay.url) as engines:
            reports.append(
                blobs.release_legacy(engines, backup=backup, limits=blobs.Limits(pause=0))
            )

    return run


@pytest.mark.parametrize(
    "at", [(1, 1), (2, 1), (3, 1), (3, 2)], ids=["head", "sign", "send", "send 2"]
)
async def test_the_far_end_is_sent_exactly_the_message_when_the_release_runs_midway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: tuple[int, int]
) -> None:
    """The backfill and then ``--release-legacy`` run between two pieces of a send that is being
    relayed from the old column. The relay marks nothing while it works (every send it is relaying
    is ``queued``), so the release must leave a queued send: it is the relay's, and the settle
    that ends the send empties its old copy. Emptied here, the next piece would not be the bytes
    that were measured and the attempt would fail (see the test after)."""
    mime = relayed_message(700 * KIB)
    relay = queue_a_legacy_send(tmp_path, mime)
    reports: list[Any] = []
    release = release_in_the_background(relay, tmp_path, reports)
    midway: list[dict[str, Any]] = []

    def release_it() -> None:
        release()
        midway.append(send_row(relay.path, relay.row_id))

    watch = watch_the_pieces(monkeypatch, at, release_it)
    received = await relay_once(relay, monkeypatch)
    watch.acted()
    assert_exactly_the_message(received, mime)
    assert_sent_and_settled(relay)
    assert midway[0]["mime_head"] is not None and midway[0]["state"] == "queued"
    assert bytes(midway[0]["mime_blob"]) == mime, "the release left the send's old copy"
    assert reports[0].ok and reports[0].left_to_the_relay == 1


async def test_a_send_being_relayed_is_in_a_state_the_release_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release was written to leave the sends in state ``sending``, taken to be the ones in the
    relay's hands. The relay never sets it: a send it is relaying is ``queued`` from the moment it
    is read until its settle. Pinned here: the states the release leaves are the ones a send in
    flight can be in (a relay that one day does mark them ``sending`` stays covered)."""
    mime = relayed_message(700 * KIB)
    relay = queue_a_legacy_send(tmp_path, mime)
    states: list[str] = []
    watch = watch_the_pieces(
        monkeypatch, (3, 1), lambda: states.append(send_row(relay.path, relay.row_id)["state"])
    )
    assert_exactly_the_message(await relay_once(relay, monkeypatch), mime)
    watch.acted()
    assert states and all(state in ("queued", "sending") for state in states), states


async def test_an_emptied_copy_costs_the_relay_an_attempt_and_the_retry_sends_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the guard of the release prevents. The old copy of a send is emptied (the very UPDATE
    of the release) between two pieces of the read that sends it: the relay's next piece is not
    the length it measured, the attempt fails with a deferral (no verdict on the message: it is
    tried again), and the far end, whose DATA never ended, keeps nothing. The row is converted, so
    the retry reads it in the new form and sends exactly the message."""
    mime = relayed_message(700 * KIB)
    relay = queue_a_legacy_send(tmp_path, mime)
    convert = convert_in_the_background(relay.url, large=False)

    def empty_the_old_copy() -> None:
        convert()
        with connect(relay.path) as con:
            con.execute("UPDATE outbound_message SET mime_blob = x'' WHERE id = ?", (relay.row_id,))

    watch = watch_the_pieces(monkeypatch, (3, 1), empty_the_old_copy)
    assert await relay_once(relay, monkeypatch) == [], "the far end was sent a part of a message"
    assert [type(error) for error in watch.errors] == [], "the old copy was emptied without error"
    failed = send_row(relay.path, relay.row_id)
    assert failed["state"] == "queued" and failed["attempts"] == 1, failed
    assert failed["last_error"] and failed["next_attempt_at"] is not None, failed

    with connect(relay.path) as con:  # (the retry comes when it is due)
        con.execute(
            "UPDATE outbound_message SET next_attempt_at = NULL WHERE id = ?", (relay.row_id,)
        )
    assert_exactly_the_message(await relay_once(relay, monkeypatch), mime)
    assert_sent_and_settled(relay, attempts=2)


# --------------------------------------------------------------------------- #
# The release leaves the sends the relay may be reading
# --------------------------------------------------------------------------- #


QUEUE_BYTES = {"queued": message_of(b"queued"), "sending": message_of(b"sending")}


def test_the_release_leaves_the_queued_sends_and_empties_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row that holds a message and is ``queued`` or ``sending`` is the relay's: it may be reading
    it, and settles it. Every other row that holds legacy bytes (a send that failed, one that was
    sent) is released. Once the relay has settled the others, nothing is left to release."""
    made = seed(
        tmp_path,
        messages={"a": message_of(b"an item")},
        files={},
        queue={
            "queued": (message_of(b"queued"), "queued"),
            "sending": (message_of(b"sending"), "sending"),
            "failed": (message_of(b"failed"), "failed"),
            "sent": (message_of(b"sent"), "sent"),
            "composing": (b"", "composing"),
        },
    )
    run = make_runner(monkeypatch, capsys, made.url)
    assert run("store-blobs", "--pause", "0").code == 0
    backup = make_backup(made.path, tmp_path / "fresh.db")
    released = run(
        "store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup), "--pause", "0"
    )
    assert released.code == 0, released
    old = legacy_view(made.path)
    forms = form_view(made.path)
    for label in ("queued", "sending"):
        key = ("outbound_message", made.outbound[label])
        assert old[key] == QUEUE_BYTES[label] and forms[key] == "both", label
    for label in ("failed", "sent", "composing"):
        key = ("outbound_message", made.outbound[label])
        assert old[key] == b"" and forms[key] == "new", label
    assert "2 queued sends" in released.out, released.out
    assert old[("item", made.items["a"])] is None

    # the relay settles them (an accessor write of b"" and the state): nothing is left to release
    with session_scope(made.db.factory) as session:
        for label in ("queued", "sending"):
            sent = row(session, OutboundMessage, made.outbound[label])
            sent.mime_blob = b""
            sent.state = OutboundState.SENT
    again = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(backup))
    assert again.code == 0 and "nothing to release" in again.out and "queued sends" not in again.out
    audit_clean(made.url)


# --------------------------------------------------------------------------- #
# 5. The real reclaim between a stage and its link
# --------------------------------------------------------------------------- #


def reclaim(url: str) -> blobstore.Reclaimed:
    """``blobstore.reclaim`` as the server runs it, on an engine of its own."""
    engine = create_db_engine(url)
    try:
        return blobstore.reclaim(create_session_factory(engine))
    finally:
        engine.dispose()


def test_the_real_reclaim_between_a_stage_and_its_link_leaves_every_row_right(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stage of a large message or file leaves its bytes as garbage (no row refers to them yet),
    and ``blobstore.reclaim`` deletes garbage. Run between the stage and the link, it takes the
    blob, and the link meets a blob that is gone: the row is staged again and linked (
    stage, stage, link; a large row is never converted whole, in one transaction). Written to hold
    if the deferred reclaim closes the window (a reclaim that leaves a blob this young): the row
    ends right either way, and so do the counts and the audit. The reclaim runs in the first gap of
    each row (a window of 0.05 s against a pass every 15 s), not in every one."""
    mail = make_mail(box)
    before = legacy_view(mail.path)
    reclaimed: dict[Key, blobstore.Reclaimed] = {}

    def between(table: str, row_id: int) -> None:
        if (table, row_id) not in reclaimed:
            reclaimed[(table, row_id)] = reclaim(mail.url)

    report, compared_ = run_backfill(mail.url, monkeypatch, between=between)
    # (the rows the backfill compared: the list goes on growing, `settled_rows` compares them all)
    compared = list(compared_)
    large = {("item", mail.items[b]) for b in BIG} | {("attachment", mail.files[b]) for b in BIG}
    assert set(reclaimed) == large, "one reclaim between the stage and the link of each large row"
    settled_rows(mail, before, report)
    others_converted(mail, before, set())
    for key, taken in reclaimed.items():
        size = len(before[key] or b"")
        slices = [s for s in report.slices if s.table == key[0] and s.bytes == size]
        if taken.blobs:  # the window is open: the blob the stage wrote was reclaimed
            assert taken.blobs == 1 and taken.skipped == (), key
            assert key not in compared, f"{key}: converted whole, under the lock"
        else:  # the window is closed: the link found the blob and linked it
            assert any(s.kind == "link" for s in slices), (key, slices)
    # The slices of the rows of one table and size (the two large messages are of one size, as the
    # two large files are), in the order of their ids, each row a slice of its own: stage, stage,
    # link where the reclaim took the staged blob.
    for table, size in {(k[0], len(before[k] or b"")) for k in reclaimed}:
        rows = sorted(k for k in reclaimed if k[0] == table and len(before[k] or b"") == size)
        want = [
            kind
            for k in rows
            for kind in (["stage", "stage", "link"] if reclaimed[k].blobs else ["stage", "link"])
        ]
        kinds = [s.kind for s in report.slices if s.table == table and s.bytes == size]
        assert kinds == want, (table, size, report.slices)
    assert not [s for s in report.slices if s.kind == "batch" and s.bytes > SLICE_BYTES]
    assert all(refs >= 1 for _sha, _size, refs in blob_rows(mail.path).values())  # (no garbage)


def test_a_blob_another_row_refers_to_is_not_garbage_for_a_reclaim_between_stage_and_link(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two messages of the same bytes: the stage of the second finds the first's blob, which a row
    refers to, so the reclaim between its stage and its link has nothing to take, and the link
    shares it."""
    same = message_of(pattern(BIG_BYTES, 33))
    with session_scope(box.db.factory) as session:
        one = legacy_item(session, box.mailbox_id, box.inbox_id, same, subject="one")
        two = legacy_item(session, box.mailbox_id, box.inbox_id, same, subject="two")
    path, url = box.db.path, box.db.url
    reclaimed: list[blobstore.Reclaimed] = []
    gaps: set[Key] = set()

    def between(table: str, row_id: int) -> None:
        # (in the first gap of each row: a reclaim in every gap would spoil every attempt of the
        # first, which is staged again after the reclaim took its blob)
        if (table, row_id) not in gaps:
            gaps.add((table, row_id))
            reclaimed.append(reclaim(url))

    report, _compared = run_backfill(url, monkeypatch, between=between)
    assert report.ok, "\n".join(report.lines())
    assert len(reclaimed) == 2  # (after the stage of each; the first one's blob was garbage)
    assert reclaimed[1].blobs == 0, "the second stage found a blob a row refers to"
    first, second = stored_columns(path, "item", one), stored_columns(path, "item", two)
    assert first == second and first.blob_id is not None
    assert blob_rows(path)[first.blob_id][2] == 2
    assert joined_view(path)[("item", two)] == same
    assert_counts_right(path)
    audit_clean(url)


def test_the_server_refers_to_the_staged_blob_before_the_reclaim_and_it_is_kept(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the stage and the link a copy of the message is made (its body is found by its hash,
    so a row now refers to the staged blob) and then the reclaim runs: the blob is not garbage any
    more, nothing is deleted, the link shares it, and the three rows read the same bytes."""
    mail = make_mail(box)
    before = legacy_view(mail.path)
    victim = mail.items["b1"]
    reclaimed: dict[Key, blobstore.Reclaimed] = {}
    copies: list[Left] = []

    def between(table: str, row_id: int) -> None:
        if (table, row_id) in reclaimed:  # (the first gap of each row only: see the test above)
            return
        if (table, row_id) == ("item", victim):
            copies.append(copy_the_item(mail, victim))
        reclaimed[(table, row_id)] = reclaim(mail.url)

    report, _compared = run_backfill(mail.url, monkeypatch, between=between)
    settled_rows(mail, before, report)
    assert reclaimed[("item", victim)].blobs == 0, "a row refers to the staged blob by now"
    assert copies and copies[0].copy is not None
    copy = copies[0].copy
    assert stored_columns(mail.path, "item", victim) == stored_columns(mail.path, "item", copy)
    joined = joined_view(mail.path)
    assert joined[("item", victim)] == joined[("item", copy)] == mail.raw["b1"]
    copied = {("item", copy), *(k for k in joined if k[0] == "attachment" and k not in before)}
    others_converted(mail, before, copied)


# --------------------------------------------------------------------------- #
# 6. The backup check opens the backup read-only
# --------------------------------------------------------------------------- #


def directory_state(directory: Path) -> dict[str, tuple[int, int, str]]:
    """Every file of the directory: its size, the moment it was last changed and its bytes."""
    return {
        entry.name: (
            entry.stat().st_size,
            entry.stat().st_mtime_ns,
            hashlib.sha256(entry.read_bytes()).hexdigest(),
        )
        for entry in sorted(directory.iterdir())
    }


def a_converted_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Any, Run]:
    made = seed(tmp_path)
    run = make_runner(monkeypatch, capsys, made.url)
    assert run("store-blobs", "--pause", "0").code == 0
    return made, run


def test_the_check_of_a_backup_writes_nothing_beside_it_while_it_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup in WAL mode (SQLite's backup API keeps the header's flag of its source) opened
    plainly gets a ``-wal`` and a ``-shm`` file beside it for as long as it is attached. Attached
    read-only by URI it gets none: the directory is as it was while the two databases are
    compared, not only after."""
    made, _run = a_converted_database(tmp_path, monkeypatch, capsys)
    backups = tmp_path / "backups"
    backups.mkdir()
    backup = make_backup(made.path, backups / "fresh.db")
    assert backup.read_bytes()[18:20] == b"\x02\x02", "the backup is flagged as a WAL database"
    before = directory_state(backups)
    during: list[dict[str, tuple[int, int, str]]] = []
    real = blobs._backup_reasons

    def watching(live: sqlite3.Connection, kind: Any) -> list[str]:
        during.append(directory_state(backups))
        return real(live, kind)

    monkeypatch.setattr(blobs, "_backup_reasons", watching)
    assert blobs.check_backup(made.url, backup) == []
    assert during and all(state == before for state in during), sorted(during[0])
    assert directory_state(backups) == before


def test_the_check_of_a_backup_leaves_the_backups_directory_as_it_found_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After the check, whatever it says: a backup it accepts, one taken before the conversion, one
    that lacks a legacy byte, and one that is not a database."""
    made = seed(tmp_path)
    run = make_runner(monkeypatch, capsys, made.url)
    backups = tmp_path / "backups"
    backups.mkdir()
    older = make_backup(made.path, backups / "older.db")  # (taken before the conversion)
    assert run("store-blobs", "--pause", "0").code == 0
    fresh = make_backup(made.path, backups / "fresh.db")
    lacking = backups / "lacking.db"  # (a copy that lost the legacy bytes of a message)
    shutil.copy(fresh, lacking)
    with connect(lacking) as con:
        con.execute("UPDATE item SET mime_blob = NULL WHERE id = ?", (made.items["lone CRs"],))
    junk = backups / "junk.db"
    junk.write_bytes(b"not a database")
    before = directory_state(backups)
    assert blobs.check_backup(made.url, fresh) == []
    assert blobs.check_backup(made.url, lacking), "a backup that lacks a legacy byte is refused"
    assert blobs.check_backup(made.url, older)
    assert blobs.check_backup(made.url, junk)
    assert directory_state(backups) == before
    # ... and the command that uses it
    assert run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(fresh)).code == 0
    assert directory_state(backups) == before
    assert not list(Path.cwd().glob("file:*")), "no file was made of the URI"


def test_a_backup_with_an_awkward_name_is_read_and_nothing_is_made_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The name of the backup goes into a URI: a space, ``?``, ``#``, ``%`` and ``&`` in it are
    the file's, not the URI's own."""
    made, _run = a_converted_database(tmp_path, monkeypatch, capsys)
    backups = tmp_path / "back ups #1"
    backups.mkdir()
    backup = make_backup(made.path, backups / "a b?c#d%41&mode=rw&e.db")
    before = directory_state(backups)
    assert blobs.check_backup(made.url, backup) == []
    assert directory_state(backups) == before
    assert sorted(p.name for p in backups.iterdir()) == [backup.name]


def test_a_backup_with_changes_in_a_write_ahead_log_beside_it_is_not_a_finished_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Read read-only, a backup is read as the one file it is; SQLite is told its log is not to be
    looked at. A backup with a log of changes beside it is a database in use, and what it holds is
    not the file's alone: the check says so instead of judging the file."""
    made, _run = a_converted_database(tmp_path, monkeypatch, capsys)
    source = make_backup(made.path, tmp_path / "in-use.db")
    holder = sqlite3.connect(source)
    try:
        holder.execute("PRAGMA wal_autocheckpoint = 0")
        holder.execute("UPDATE item SET subject = 'changed after the copy' WHERE id = 1")
        holder.commit()
        backups = tmp_path / "backups"
        backups.mkdir()
        shutil.copy(source, backups / "in-use.db")
        shutil.copy(Path(f"{source}-wal"), backups / "in-use.db-wal")
    finally:
        holder.close()
    assert (backups / "in-use.db-wal").stat().st_size > 0
    before = directory_state(backups)
    reasons = blobs.check_backup(made.url, backups / "in-use.db")
    assert any("write-ahead log" in reason for reason in reasons), reasons
    assert directory_state(backups) == before


def test_the_database_itself_is_not_a_backup_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Named as its own backup, the database holds every byte and is not older than itself: the
    comparison would pass and the release would destroy the bytes with nothing behind them."""
    made, run = a_converted_database(tmp_path, monkeypatch, capsys)
    reasons = blobs.check_backup(made.url, made.path)
    assert any("database itself" in reason for reason in reasons), reasons
    link = tmp_path / "also-the-database.db"
    os.link(made.path, link)
    assert blobs.check_backup(made.url, link)
    refused = run("store-blobs", "--release-legacy", "--i-have-a-fresh-backup", str(made.path))
    assert refused.code == 1 and "database itself" in refused.err, refused


def test_the_backup_is_attached_by_a_connection_opened_in_uri_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ATTACH`` reads a ``file:`` URI as one only on a connection opened with ``uri=True``. SQLite
    built with ``SQLITE_USE_URI=1`` (Debian's, the production image's) reads it anyway; a build
    without it (python-build-standalone's, the one a CI runner may fetch) says "unable to open
    database". So the connection is asked to be a URI one, whatever the build does by default."""
    live, backup = tmp_path / "live.db", tmp_path / "copy.db"
    for path in (live, backup):
        with contextlib.closing(sqlite3.connect(path)) as con:
            con.execute("create table t (x)")
            con.commit()
    opened: list[dict[str, Any]] = []
    real = sqlite3.dbapi2.connect

    def watching(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3.dbapi2, "connect", watching)
    blobs.check_backup(f"sqlite:///{live}", backup)
    assert opened and all(kwargs.get("uri") is True for kwargs in opened), opened
