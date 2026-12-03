"""The SQL of the blob store's twelve triggers, defined once.

``Base.metadata.create_all`` creates them (``models.py`` listens for each table's ``after_create``)
and migration M1 (``migrations/versions/2cff3f343a9d_add_blob_store.py``) executes the same text on
a database that already has the tables. Both read this module, so a database made one way and a
database made the other cannot differ in their triggers, which Alembic's ``autogenerate`` does not
see (``tests/store/test_blob_schema.py`` compares ``sqlite_master``). The statements are pinned
there too: **this text is what M1 created on the live database, so it is never edited in place**. A
change to a trigger is a new revision that drops and creates it, carrying its own copy of the new
text, and this module then follows the newest. (Until M1 was first run on the live database it
could still change, and once did: a later change added the twelfth trigger and the column it stamps.
That was before any deploy; from the deploy on M1 is as it was run.)

**The counts** (nine triggers: insert, update of the reference column, and delete, on each of
``item.mime_body_id``, ``attachment.blob_id`` and ``outbound_message.body_id``) keep
``blob.refs`` equal to the number of rows that refer to the blob. They run in the statement that
changes the reference and in its transaction, so every path keeps the count: the ORM, a Core
``DELETE`` of many rows, an administrator's SQL and the release before this one (it deletes rows in
the new form through the same SQL). An application-side count would need every one of the places
that write a reference to be right. A ``WHEN`` guard keeps a row with no reference (every message
the previous release wrote, every contact and event) from doing anything, and ``UPDATE OF`` plus
``OLD IS NOT NEW`` keeps an UPDATE that leaves the reference where it is (``mime_body_id =
mime_body_id``, a flag, a move) from touching ``blob`` at all.

The count lives in the small ``blob`` row, never in the row that holds the bytes: a counter beside
a 45 MiB value would make taking a second reference an UPDATE of that row, which SQLite answers by
reading the whole value and rewriting it when the record changes size (the second root
cause of the slow writes). A count that is too high leaks a blob until ``repair-blobs``
recounts it; one that is too low cannot delete anything, because the references are foreign
keys and ``foreign_keys`` is ON on every connection the application opens (the delete is an
``IntegrityError``), and a count driven below zero is refused by ``blob``'s ``CHECK (refs >= 0)``.

**The write-once rule** (two triggers): ``blob_data`` is never UPDATEd and a blob keeps its hash and
size. The pairing of bytes and hash is what content-addressing stands on: a blob whose bytes
changed under its hash would be served for every later message with that hash. (Incremental blob
I/O, which writes the bytes of a row INSERTed as ``zeroblob(N)``, is not an UPDATE and does not
meet the trigger.)

**The age of garbage** (one trigger): when the count of a blob reaches zero, by whatever
means (a delete, a replaced draft, a settled send, a detached file, ``repair-blobs``'s recount, an
administrator's SQL), the blob is stamped with the time (``blob.garbage_since``, Unix seconds). A
blob made with nothing referring to it is stamped by the column's default. The monitor alerts on
garbage that has waited longer than an hour, which has to be known when the reclaimer is what has
stopped: so the stamp is made by the file, in the statement that makes the garbage, and not by the
reclaimer. It is a trigger on ``blob`` itself, that fires on the count and on nothing else (``UPDATE
OF refs``, and only the step to zero), so it costs nothing to the many updates that leave the count
above zero.

**What no trigger sees.** SQLite runs the DELETE triggers of rows that a conflict clause replaces
only with ``PRAGMA recursive_triggers`` on, and the application leaves it off. ``INSERT OR
REPLACE`` over a row that refers to a blob therefore leaks one count (too high, the safe
direction), and over ``blob_data`` it would rewrite bytes without meeting the write-once trigger.
Nothing in the application writes either table that way; ``blobstore.audit`` sees the first
(``refs_too_high``) and ``audit(deep=True)`` the second (``hash_mismatch``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Trigger:
    """One trigger: its name, the table it is on, and the statement that creates it."""

    name: str
    table: str
    sql: str


#: ``(table, column that refers to a blob, prefix of the trigger names)``: the three places a blob
#: is referred to from.
REFERENCES: tuple[tuple[str, str, str], ...] = (
    ("item", "mime_body_id", "item"),
    ("attachment", "blob_id", "attachment"),
    ("outbound_message", "body_id", "outbound_message"),
)


def _reference_triggers(table: str, column: str, prefix: str) -> tuple[Trigger, Trigger, Trigger]:
    """The insert, update and delete triggers that count the references ``table.column`` makes."""
    insert = Trigger(
        f"{prefix}_ref_ins",
        table,
        f"CREATE TRIGGER {prefix}_ref_ins AFTER INSERT ON {table} WHEN NEW.{column} IS NOT NULL "
        f"BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.{column}; END",
    )
    update = Trigger(
        f"{prefix}_ref_upd",
        table,
        f"CREATE TRIGGER {prefix}_ref_upd AFTER UPDATE OF {column} ON {table} "
        f"WHEN OLD.{column} IS NOT NEW.{column} "
        f"BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.{column}; "
        f"UPDATE blob SET refs = refs - 1 WHERE id = OLD.{column}; END",
    )
    delete = Trigger(
        f"{prefix}_ref_del",
        table,
        f"CREATE TRIGGER {prefix}_ref_del AFTER DELETE ON {table} WHEN OLD.{column} IS NOT NULL "
        f"BEGIN UPDATE blob SET refs = refs - 1 WHERE id = OLD.{column}; END",
    )
    return insert, update, delete


#: The nine triggers that count, then the two that keep what is stored as it was stored, then the
#: one that dates the garbage.
TRIGGERS: tuple[Trigger, ...] = (
    *(
        trigger
        for table, column, prefix in REFERENCES
        for trigger in _reference_triggers(table, column, prefix)
    ),
    Trigger(
        "blob_data_write_once",
        "blob_data",
        "CREATE TRIGGER blob_data_write_once BEFORE UPDATE ON blob_data "
        "BEGIN SELECT RAISE(ABORT, 'blob_data is write-once'); END",
    ),
    Trigger(
        "blob_identity",
        "blob",
        "CREATE TRIGGER blob_identity BEFORE UPDATE OF sha256, size ON blob "
        "BEGIN SELECT RAISE(ABORT, 'a blob keeps its hash and size'); END",
    ),
    Trigger(
        "blob_garbage_since",
        "blob",
        "CREATE TRIGGER blob_garbage_since AFTER UPDATE OF refs ON blob "
        "WHEN NEW.refs = 0 AND OLD.refs > 0 "
        "BEGIN UPDATE blob SET garbage_since = CAST(strftime('%s', 'now') AS INTEGER) "
        "WHERE id = NEW.id; END",
    ),
)


def triggers_on(table: str) -> tuple[Trigger, ...]:
    """The triggers that are on ``table``, in the order they are created."""
    return tuple(trigger for trigger in TRIGGERS if trigger.table == table)
