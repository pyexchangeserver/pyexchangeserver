"""The reference counts, as a state machine, with a mutant
for every trigger.

The counts of the blob store are kept by twelve triggers (``store/blobtriggers.py``), and the design
rests on them being right on every path: ``blob.refs`` equal to the rows that refer to the blob,
every reference existing, a blob that rows refer to impossible to delete, a blob's bytes and
identity impossible to change, and a blob that reaches zero stamped with the moment it
did. A state machine (Hypothesis, ``RuleBasedStateMachine``) runs random
sequences of what the application and the administrator do to the three tables, on the
application's own schema, through the real ``blobstore.put``:

* store a message with files (find or create each blob by its hash),
* copy it (three integers and the file rows' references),
* change a body, and replace a file,
* touch an unrelated column, ``mime_body_id = mime_body_id`` included, by SQL and through the ORM,
* delete an item, files first, by SQL and through the ORM's cascade,
* bulk-delete by SQL (``empty-mailbox``),
* queue an outbound row on a message's body, settle it, purge it,
* reclaim what nothing refers to (the way the deferred reclaim does),
* try the deletion of a blob that rows refer to, and the rewriting of a blob's bytes and identity.

After every step ``blobstore.audit(deep=True)`` is clean (the reference and byte invariants, and
the rest), a model of the rows kept by the machine itself gives the same counts, and every blob
reads back as what was stored in it.

Then **a mutant per trigger**: each of the twelve is dropped, one at a time, and each of the nine
that count is also made to count wrong, and the stamp to stamp an old time; the machine must fail
every one of the twenty-two, for the reason that trigger is there. A machine that catches none of
them is not a gate.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from blob_schema_support import World, add_attachment, add_item, add_outbound, make_db, seed_world
from pyexchangeserver.store import Attachment, Item, OutboundMessage, blobio, session_scope
from pyexchangeserver.store.blobstore import audit, put, read
from pyexchangeserver.store.blobtriggers import TRIGGERS, Trigger
from pyexchangeserver.store.models import Blob, BlobData

#: What a message, a file or a queued row can hold. Few distinct values, so that the same bytes are
#: found again and again (shared blobs, a blob going to garbage and coming back); one at the
#: threshold of blob I/O, so that both ways of writing are met; ``b""`` is a file's empty content (a
#: zero-length blob) and, for a body, no blob at all.
PAYLOADS = {
    "nothing": b"",
    "a": b"a" * 10,
    "b": b"b" * 20,
    "c": b"c" * 30,
    "d": b"d" * 40,
    "e": b"e",
    "large": b"L" * blobio.LARGE_BLOB_BYTES,
}


def payload(name: str) -> bytes:
    return PAYLOADS[name]


#: (drawn by name, so that no strategy shows 256 KiB of bytes in its repr)
FILES = st.sampled_from(list(PAYLOADS)).map(payload)
BODIES = st.one_of(st.none(), st.sampled_from(["a", "b", "c", "e", "large"]).map(payload))
HEADS = st.sampled_from([b"", b"A: b\r\n\r\n", b"A: b\nC: d\n\n"])
PICK = st.integers(0, 10_000)


@dataclass
class File:
    attachment_id: int
    blob_id: int
    data: bytes


@dataclass
class Message:
    head: bytes
    body_id: int | None
    body: bytes | None
    files: list[File] = field(default_factory=list)

    @property
    def length(self) -> int:
        return len(self.head) + len(self.body or b"")


@dataclass
class Queued:
    head: bytes
    body_id: int | None
    body: bytes | None


class RefcountMachine(RuleBasedStateMachine):
    """The rows and blobs of one transaction, and the machine's own record of what they are."""

    def __init__(self, factory: sessionmaker[Session], world: World) -> None:
        super().__init__()
        self.session = factory()
        self.world = world
        self.items: dict[int, Message] = {}
        self.outbound: dict[int, Queued] = {}
        #: The blobs the machine has put and not seen reclaimed: bytes -> id.
        self.known: dict[bytes, int] = {}
        #: The blobs that were at zero when the clock last "moved on" and have been at zero since.
        self.zero_at_tick: set[int] = set()
        self.session.connection()  # (the write transaction: everything below is rolled back)

    def teardown(self) -> None:
        self.session.rollback()
        self.session.close()

    # ------------------------------------------------------------------ helpers
    @contextmanager
    def allowed(self) -> Iterator[None]:
        """A step the store must let through: a refusal is the machine failing, with the reason."""
        try:
            yield
        except (IntegrityError, OperationalError) as error:
            raise AssertionError(
                f"the database refused a step it must allow: {error.orig}"
            ) from error

    def put(self, data: bytes) -> int:
        """``blobstore.put``, and the check that bytes already stored are found, not stored anew."""
        blob_id = put(self.session, data)
        if data in self.known:
            assert blob_id == self.known[data], (
                "the bytes of a blob that is there were stored again"
            )
        self.known[data] = blob_id
        return blob_id

    def item_id(self, pick: int) -> int:
        ids = sorted(self.items)
        return ids[pick % len(ids)]

    def files(self) -> list[tuple[int, File]]:
        return [(i, f) for i, m in sorted(self.items.items()) for f in m.files]

    def holds(self) -> list[tuple[int, bytes]]:
        """Every (blob id, bytes) that a row of the model refers to."""
        held = [(m.body_id, m.body) for m in self.items.values()]
        held += [(f.blob_id, f.data) for m in self.items.values() for f in m.files]
        held += [(q.body_id, q.body) for q in self.outbound.values()]
        return [(i, d) for i, d in held if i is not None and d is not None]

    # ------------------------------------------------------------------ the steps
    @rule(head=HEADS, body=BODIES, files=st.lists(FILES, max_size=3))
    def store_a_message_with_files(
        self, head: bytes, body: bytes | None, files: list[bytes]
    ) -> None:
        with self.allowed():
            body_id = self.put(body) if body is not None else None
            item = add_item(
                self.session,
                self.world,
                mime_head=head,
                mime_body_id=body_id,
                mime_len=len(head) + len(body or b""),
            )
            stored = [
                File(add_attachment(self.session, item, blob_id=(b := self.put(f))), b, f)
                for f in files
            ]
        self.items[item] = Message(head, body_id, body, stored)

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK)
    def copy_an_item(self, pick: int) -> None:
        """What ``copy_item`` will do: the three integers of the message, the files' references."""
        source = self.items[self.item_id(pick)]
        with self.allowed():
            item = add_item(
                self.session,
                self.world,
                mime_head=source.head,
                mime_body_id=source.body_id,
                mime_len=source.length,
            )
            copies = [
                File(add_attachment(self.session, item, blob_id=f.blob_id), f.blob_id, f.data)
                for f in source.files
            ]
        self.items[item] = replace(source, files=copies)

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK, body=BODIES)
    def change_a_body(self, pick: int, body: bytes | None) -> None:
        item = self.item_id(pick)
        message = self.items[item]
        with self.allowed():
            body_id = self.put(body) if body is not None else None
            self.session.execute(
                update(Item)
                .where(Item.id == item)
                .values(mime_body_id=body_id, mime_len=len(message.head) + len(body or b""))
            )
        message.body_id, message.body = body_id, body

    @precondition(lambda self: bool(self.files()))
    @rule(pick=PICK, data=FILES)
    def replace_a_file(self, pick: int, data: bytes) -> None:
        files = self.files()
        _, file = files[pick % len(files)]
        with self.allowed():
            blob_id = self.put(data)
            self.session.execute(
                update(Attachment)
                .where(Attachment.id == file.attachment_id)
                .values(blob_id=blob_id)
            )
        file.blob_id, file.data = blob_id, data

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK, naming_the_reference=st.booleans())
    def touch_an_unrelated_column(self, pick: int, naming_the_reference: bool) -> None:
        """A flag, a read mark, a move; and, as an ORM flush can emit it, ``mime_body_id =
        mime_body_id``."""
        statement = update(Item).where(Item.id == self.item_id(pick))
        values = {"change_number": Item.change_number + 1}
        if naming_the_reference:
            values["mime_body_id"] = Item.mime_body_id
        with self.allowed():
            self.session.execute(statement.values(**values))

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK)
    def touch_through_the_orm(self, pick: int) -> None:
        with self.allowed():
            item = self.session.get(Item, self.item_id(pick))
            assert item is not None
            item.is_read = not item.is_read
            self.session.flush()
        self.session.expunge_all()

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK, through_the_orm=st.booleans())
    def delete_an_item_files_first(self, pick: int, through_the_orm: bool) -> None:
        item = self.item_id(pick)
        with self.allowed():
            if through_the_orm:
                row = self.session.get(Item, item)
                assert row is not None
                self.session.delete(row)  # (the cascade deletes its attachments first)
                self.session.flush()
                self.session.expunge_all()
            else:
                self.session.execute(delete(Attachment).where(Attachment.item_id == item))
                self.session.execute(delete(Item).where(Item.id == item))
        del self.items[item]

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK)
    def bulk_delete_by_sql(self, pick: int) -> None:
        """``empty-mailbox``: every item up to one, and their attachments, in two statements."""
        bound = self.item_id(pick)
        with self.allowed():
            old = select(Item.id).where(Item.id <= bound)
            self.session.execute(delete(Attachment).where(Attachment.item_id.in_(old)))
            self.session.execute(delete(Item).where(Item.id <= bound))
        self.items = {i: m for i, m in self.items.items() if i > bound}

    @precondition(lambda self: bool(self.items))
    @rule(pick=PICK)
    def queue_an_outbound_row_on_a_messages_body(self, pick: int) -> None:
        source = self.items[self.item_id(pick)]
        with self.allowed():
            row = add_outbound(
                self.session, mime_head=source.head, body_id=source.body_id, mime_len=source.length
            )
        self.outbound[row] = Queued(source.head, source.body_id, source.body)

    @rule(body=BODIES)
    def queue_an_outbound_row_of_its_own(self, body: bytes | None) -> None:
        with self.allowed():
            body_id = self.put(body) if body is not None else None
            row = add_outbound(
                self.session, mime_head=b"", body_id=body_id, mime_len=len(body or b"")
            )
        self.outbound[row] = Queued(b"", body_id, body)

    @precondition(lambda self: bool(self.outbound))
    @rule(pick=PICK)
    def settle_an_outbound_row(self, pick: int) -> None:
        """The relay's final settle: the message is let go, the row stays."""
        row = sorted(self.outbound)[pick % len(self.outbound)]
        with self.allowed():
            self.session.execute(
                update(OutboundMessage)
                .where(OutboundMessage.id == row)
                .values(mime_head=b"", body_id=None, mime_len=0)
            )
        self.outbound[row] = Queued(b"", None, None)

    @precondition(lambda self: bool(self.outbound))
    @rule(pick=PICK)
    def purge_an_outbound_row(self, pick: int) -> None:
        row = sorted(self.outbound)[pick % len(self.outbound)]
        with self.allowed():
            self.session.execute(delete(OutboundMessage).where(OutboundMessage.id == row))
        del self.outbound[row]

    @rule()
    def reclaim_what_nothing_refers_to(self) -> None:
        """The deferred reclaim, in outline: the bytes, then the blob, of every blob at
        ``refs = 0``. The foreign keys are under it: a count too low would be an error here."""
        with self.allowed():
            garbage = select(Blob.id).where(Blob.refs == 0)
            self.session.execute(delete(BlobData).where(BlobData.blob_id.in_(garbage)))
            self.session.execute(delete(Blob).where(Blob.refs == 0))
        left = set(self.session.scalars(select(Blob.id)))
        self.known = {data: i for data, i in self.known.items() if i in left}
        assert not self.session.scalar(select(Blob.id).where(Blob.refs == 0)), "garbage is left"

    @rule()
    def the_clock_moves_on(self) -> None:
        """Every stamp is made old, as hours passing would make it, and the blobs at zero are noted:
        one that reaches zero from here on must be stamped again by the database, with a time that
        is not this old one (``a_blob_that_reached_zero_was_stamped_when_it_did``)."""
        with self.allowed():
            self.session.execute(text("UPDATE blob SET garbage_since = 1000"))
        self.zero_at_tick = {
            int(i) for i in self.session.scalars(select(Blob.id).where(Blob.refs == 0))
        }

    @precondition(lambda self: bool(self.holds()))
    @rule(pick=PICK)
    def try_to_delete_a_blob_that_rows_refer_to(self, pick: int) -> None:
        """The foreign keys: the delete is refused, and nothing is lost (it is rolled back)."""
        held = self.holds()
        blob_id, _ = held[pick % len(held)]
        try:
            with self.session.begin_nested():
                self.session.execute(delete(BlobData).where(BlobData.blob_id == blob_id))
                self.session.execute(delete(Blob).where(Blob.id == blob_id))
        except IntegrityError as error:
            assert "FOREIGN KEY" in str(error.orig)
            return
        raise AssertionError("a blob that rows refer to was deleted")

    def try_to_update(self, pick: int, statement: str, refusal: str) -> None:
        """An UPDATE of a blob that must be refused (and so changes nothing)."""
        blob_id = sorted(self.known.values())[pick % len(self.known)]
        try:
            with self.session.begin_nested():
                self.session.execute(text(statement), {"b": blob_id})
        except IntegrityError as error:
            assert refusal in str(error.orig)
            return
        raise AssertionError(f"{statement.split(' WHERE')[0]}: a blob was rewritten")

    @precondition(lambda self: bool(self.known))
    @rule(pick=PICK)
    def try_to_rewrite_the_bytes_of_a_blob(self, pick: int) -> None:
        """A write-once trigger: ``blob_data`` is never UPDATEd."""
        self.try_to_update(
            pick, "UPDATE blob_data SET data = x'ff' WHERE blob_id = :b", "write-once"
        )

    @precondition(lambda self: bool(self.known))
    @rule(
        pick=PICK,
        statement=st.sampled_from(
            [
                "UPDATE blob SET sha256 = zeroblob(32) WHERE id = :b",
                "UPDATE blob SET size = size + 1 WHERE id = :b",
                "UPDATE blob SET size = size WHERE id = :b",
            ]
        ),
    )
    def try_to_change_the_identity_of_a_blob(self, pick: int, statement: str) -> None:
        """A write-once trigger: a blob keeps its hash and its size."""
        self.try_to_update(pick, statement, "keeps its hash and size")

    def assert_the_audit_is_clean(self, *, deep: bool) -> None:
        """The reference and byte invariants (and the rest of the audit): counts, references, bytes,
        sizes, lengths, and with ``deep`` hashes. The audit also compares the text of the triggers
        with their definition; that is a check of the schema and not of what the triggers do, so
        the machine, which is the check of what they do, leaves it to ``test_blobstore_check.py``: a
        mutant that is caught only because its trigger is missing from ``sqlite_master`` would
        prove nothing."""
        report = audit(self.session, deep=deep)
        problems = [
            f for f in report.findings if f.code not in ("trigger_missing", "trigger_changed")
        ]
        assert not problems, "\n".join(f.line() for f in problems)

    @rule()
    def audit_deeply(self) -> None:
        """Hash every blob again (a step of its own: reading all the bytes after every step would
        make the machine slow without making it any more likely to find anything)."""
        self.assert_the_audit_is_clean(deep=True)

    # ------------------------------------------------------------- what holds after every step
    @invariant()
    def the_audit_is_clean(self) -> None:
        self.assert_the_audit_is_clean(deep=False)

    @invariant()
    def the_counts_are_those_of_the_rows_the_machine_made(self) -> None:
        """An oracle that is not the audit's and not the triggers': what the machine itself knows it
        stored where."""
        expected = Counter(blob_id for blob_id, _ in self.holds())
        counted = {int(r[0]): int(r[1]) for r in self.session.execute(select(Blob.id, Blob.refs))}
        for blob_id, refs in counted.items():
            rows = expected.get(blob_id, 0)
            assert refs == rows, f"blob {blob_id}: refs {refs}, rows {rows}"
        assert set(expected) <= set(counted), "a blob that rows refer to is gone"

    @invariant()
    def a_blob_that_reached_zero_was_stamped_when_it_did(self) -> None:
        """The age of garbage: after the clock moved on, a blob whose count is zero and
        that was not at zero all along has the stamp of the trigger, not the old one."""
        rows = self.session.execute(select(Blob.id, Blob.refs, Blob.garbage_since)).all()
        counts = {int(i): int(r) for i, r, _ in rows}
        self.zero_at_tick = {i for i in self.zero_at_tick if counts.get(i) == 0}
        for blob_id, refs, stamp in rows:
            if refs == 0 and stamp == 1000:
                assert blob_id in self.zero_at_tick, f"blob {blob_id} reached zero, not stamped"

    @invariant()
    def every_blob_reads_back_as_what_was_stored_in_it(self) -> None:
        for blob_id, data in set(self.holds()):
            assert read(self.session, blob_id) == data, f"blob {blob_id} is not what was stored"


# --------------------------------------------------------------------------- #
# Running it
# --------------------------------------------------------------------------- #


Mutation = Callable[[Engine], None]


def run_machine(tmp_path: Path, mutate: Mutation | None = None, *, examples: int = 120) -> None:
    db = make_db(tmp_path)
    try:
        with session_scope(db.factory) as session:
            world = seed_world(session)
        if mutate is not None:
            mutate(db.engine)
        run_state_machine_as_test(
            lambda: RefcountMachine(db.factory, world),
            settings=settings(
                max_examples=examples,
                stateful_step_count=25,
                deadline=None,
                database=None,
                derandomize=True,
                phases=(Phase.generate,),
                suppress_health_check=list(HealthCheck),
            ),
        )
    finally:
        db.engine.dispose()


def test_the_counts_are_right_after_every_step_of_every_sequence(tmp_path: Path) -> None:
    run_machine(tmp_path, examples=100)


def drop(name: str) -> Mutation:
    def mutate(engine: Engine) -> None:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP TRIGGER {name}")

    return mutate


def break_counting(trigger: Trigger) -> Mutation:
    """The trigger with its arithmetic wrong: an insert that counts two, an update that counts the
    new reference down and the old one up, a delete that counts up."""
    kind = trigger.name.rsplit("_", 1)[1]
    wrong = {
        "ins": trigger.sql.replace("refs = refs + 1", "refs = refs + 2"),
        "upd": trigger.sql.replace("refs + 1", "refs @@ 1")
        .replace("refs - 1", "refs + 1")
        .replace("refs @@ 1", "refs - 1"),
        "del": trigger.sql.replace("refs = refs - 1", "refs = refs + 1"),
    }[kind]
    assert wrong != trigger.sql

    def mutate(engine: Engine) -> None:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP TRIGGER {trigger.name}")
            connection.exec_driver_sql(wrong)

    return mutate


#: Why each trigger is there, as the machine says it when it is gone: a missing insert leaves a
#: referenced blob counted too low, a missing delete leaves it counted too high, an update either.
DROPPED = {
    "ins": r"refs_too_low|refs \d+, rows",
    "upd": r"refs_too_(high|low)|refs \d+, rows",
    "del": r"refs_too_high|refs \d+, rows",
}


@pytest.mark.parametrize("trigger", TRIGGERS[:9], ids=lambda t: f"drop {t.name}")
def test_a_machine_without_one_counting_trigger_fails(tmp_path: Path, trigger: Trigger) -> None:
    kind = trigger.name.rsplit("_", 1)[1]
    with pytest.raises(AssertionError, match=DROPPED[kind]):
        run_machine(tmp_path, drop(trigger.name), examples=300)


@pytest.mark.parametrize("trigger", TRIGGERS[:9], ids=lambda t: f"miscount {t.name}")
def test_a_machine_with_one_counting_trigger_counting_wrong_fails(
    tmp_path: Path, trigger: Trigger
) -> None:
    with pytest.raises(AssertionError, match=r"refs_too_|refs \d+, rows|CHECK constraint"):
        run_machine(tmp_path, break_counting(trigger), examples=300)


@pytest.mark.parametrize("trigger", TRIGGERS[9:11], ids=lambda t: f"drop {t.name}")
def test_a_machine_without_one_write_once_trigger_fails(tmp_path: Path, trigger: Trigger) -> None:
    with pytest.raises(AssertionError, match="a blob was rewritten"):
        run_machine(tmp_path, drop(trigger.name), examples=300)


def test_a_machine_without_the_stamp_of_the_garbage_fails(tmp_path: Path) -> None:
    """The twelfth trigger stamps a blob when its count reaches zero."""
    (stamp,) = TRIGGERS[11:]
    with pytest.raises(AssertionError, match="reached zero, not stamped"):
        run_machine(tmp_path, drop(stamp.name), examples=300)


def test_a_machine_with_a_stamp_that_stamps_the_old_time_fails(tmp_path: Path) -> None:
    (stamp,) = TRIGGERS[11:]
    wrong = stamp.sql.replace("CAST(strftime('%s', 'now') AS INTEGER)", "1000")
    assert wrong != stamp.sql

    def mutate(engine: Engine) -> None:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP TRIGGER {stamp.name}")
            connection.exec_driver_sql(wrong)

    with pytest.raises(AssertionError, match="reached zero, not stamped"):
        run_machine(tmp_path, mutate, examples=300)


def test_the_machine_has_a_mutant_for_every_trigger() -> None:
    """Twelve triggers: nine count, two keep what is stored as it was stored, one dates the
    garbage."""
    assert len(TRIGGERS) == 12
    assert [t.name for t in TRIGGERS[9:11]] == ["blob_data_write_once", "blob_identity"]
    assert [t.name for t in TRIGGERS[11:]] == ["blob_garbage_since"]
    assert [t.name for t in TRIGGERS[:9]] == [
        f"{table}_ref_{kind}"
        for table in ("item", "attachment", "outbound_message")
        for kind in ("ins", "upd", "del")
    ]
