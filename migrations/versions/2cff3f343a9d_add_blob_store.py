"""the blob store: message bytes stored once, counted by triggers

Revision ID: 2cff3f343a9d
Revises: b68654b2bed6
Create Date: 2026-10-30 15:00:00.000000

The blob store keeps every message body and every attachment's content once, in a table shared
by all the rows that refer to it. This revision is the schema of it and nothing more: no row is
written to it, and no row of any existing table changes.

* two tables: ``blob`` (id, SHA-256, size, how many rows refer to it, and since when none does:
  ``garbage_since``) and ``blob_data`` (the bytes, one row per blob);
* seven nullable columns, all ``ADD COLUMN`` with no default (SQLite adds them without rewriting
  the table; ``tests/store/test_blob_schema.py`` pins the SQL, as for ``compose_spec``):
  ``item.mime_head``, ``item.mime_body_id``, ``item.mime_len``, ``attachment.blob_id``,
  ``outbound_message.mime_head``, ``outbound_message.body_id`` and ``outbound_message.mime_len``.
  The ``*_id`` columns are foreign keys to ``blob.id``, so they are added by SQL of their own: a
  batch operation would copy the table to add a constraint;
* four partial indexes: on the three reference columns (required, not an optimisation: with
  ``foreign_keys`` on, deleting a blob looks for the rows that refer to it) and on the blobs
  nothing refers to;
* twelve triggers, from ``pyexchangeserver.store.blobtriggers``, the definition ``create_all``
  uses too: nine keep ``blob.refs`` equal to the number of rows that refer to the blob, two make
  ``blob_data`` and a blob's hash and size write-once, one stamps ``blob.garbage_since`` when a
  count reaches zero (the age of the garbage, which the monitor judges).

Additive, and backward compatible with the previous release, which still serves while this runs
(``pyx-deploy`` migrates before the restart) and is what a rollback runs
(``docs/operations.md``, "Upgrading and rolling back"):

* the previous release names the columns it reads and writes, so it neither selects nor writes the
  seven new ones: every row it writes has them NULL, the form every existing row has now. It does
  not know the new tables either, and its start-up ``create_all`` finds them and leaves them;
* the triggers do nothing for such a row (each is guarded by ``IS NOT NULL`` on the reference), so
  they cost the previous release nothing, and what a row in the new form would need from it, it
  gets: if it deletes one, the delete triggers drop the reference, because the count is kept by the
  file and not by either release;
* what the previous release does NOT maintain or understand is a row in the new form (the release
  after this one writes only that form): it reads such a row as having no MIME, and its CopyItem
  would copy none. Until that release is deployed there is no such row, so nothing here needs a
  repair; once there is, the code is not rolled back across it without ``unshare-blobs`` (item
  2b-07) or the pre-deploy backup. The release that writes the form also reads the old one, so
  this revision can be deployed alone and for as long as it takes.

``downgrade`` drops the triggers, the indexes, the columns and the tables. It loses nothing of
the old form (the columns it drops are the new ones, and no old column changes), but it drops every
row in the new form with them, so it is for a database that has none: SQLite drops a column that is
a foreign key by copying its table, and ``item`` is large. It imports nothing of the application
(the scratch-worktree downgrade of ``docs/operations.md`` runs against whatever release is installed, which
after a rollback is the one before this); ``upgrade`` imports the trigger definitions, and runs
only from the checkout that has them.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "2cff3f343a9d"
down_revision: str | None = "b68654b2bed6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The SQL of every new column, as SQLite is given it (no default: nothing is rewritten). A test
#: pins these statements; a column that carries a foreign key is not a batch operation.
_ADD_COLUMNS = (
    "ALTER TABLE item ADD COLUMN mime_head BLOB",
    "ALTER TABLE item ADD COLUMN mime_body_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE item ADD COLUMN mime_len BIGINT",
    "ALTER TABLE attachment ADD COLUMN blob_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE outbound_message ADD COLUMN mime_head BLOB",
    "ALTER TABLE outbound_message ADD COLUMN body_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE outbound_message ADD COLUMN mime_len BIGINT",
)

#: ``(index, table, column)`` of the partial indexes on the reference columns.
_REFERENCE_INDEXES = (
    ("ix_item_mime_body", "item", "mime_body_id"),
    ("ix_attachment_blob", "attachment", "blob_id"),
    ("ix_outbound_body", "outbound_message", "body_id"),
)

#: The columns ``upgrade`` adds, by table.
_NEW_COLUMNS = (
    ("item", ("mime_head", "mime_body_id", "mime_len")),
    ("attachment", ("blob_id",)),
    ("outbound_message", ("mime_head", "body_id", "mime_len")),
)

#: The names of the twelve triggers: what ``downgrade`` drops. (A test checks them against
#: ``blobtriggers.TRIGGERS``, which ``upgrade`` executes.)
_TRIGGER_NAMES = (
    "item_ref_ins",
    "item_ref_upd",
    "item_ref_del",
    "attachment_ref_ins",
    "attachment_ref_upd",
    "attachment_ref_del",
    "outbound_message_ref_ins",
    "outbound_message_ref_upd",
    "outbound_message_ref_del",
    "blob_data_write_once",
    "blob_identity",
    "blob_garbage_since",
)


def upgrade() -> None:
    from pyexchangeserver.store.blobtriggers import TRIGGERS

    op.create_table(
        "blob",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.LargeBinary(length=32), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("refs", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "garbage_since",
            sa.BigInteger(),
            server_default=sa.text("(CAST(strftime('%s', 'now') AS INTEGER))"),
            nullable=False,
        ),
        sa.CheckConstraint("refs >= 0", name="ck_blob_refs"),
        sa.CheckConstraint("length(sha256) = 32", name="ck_blob_sha"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sha256", name="uq_blob_sha256"),
    )
    op.create_table(
        "blob_data",
        sa.Column("blob_id", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["blob_id"], ["blob.id"]),
        sa.PrimaryKeyConstraint("blob_id"),
    )
    op.create_index("ix_blob_garbage", "blob", ["id"], sqlite_where=sa.text("refs = 0"))
    for statement in _ADD_COLUMNS:
        op.execute(statement)
    for name, table, column in _REFERENCE_INDEXES:
        op.create_index(name, table, [column], sqlite_where=sa.text(f"{column} IS NOT NULL"))
    for trigger in TRIGGERS:
        op.execute(trigger.sql)


def downgrade() -> None:
    for name in reversed(_TRIGGER_NAMES):
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    for name, table, _column in reversed(_REFERENCE_INDEXES):
        op.drop_index(name, table_name=table)
    op.drop_index("ix_blob_garbage", table_name="blob")
    for table, columns in _NEW_COLUMNS:
        with op.batch_alter_table(table, schema=None) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
    op.drop_table("blob_data")
    op.drop_table("blob")
