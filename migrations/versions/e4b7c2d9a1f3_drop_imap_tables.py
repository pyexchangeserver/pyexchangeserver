"""drop the IMAP tables (IMAP removed, owner's decision 2026-10-18)

Revision ID: e4b7c2d9a1f3
Revises: c51d0e7a9b42
Create Date: 2026-10-18 03:30:00.000000

The IMAP4rev1 server was removed. Its three tables held only IMAP client state
(UID assignments, per-folder UIDVALIDITY, subscriptions); they were empty on the live server and
nothing in EAS, EWS or SMTP reads or writes them. The previous release touches them only when an
IMAP client selects a folder (there are none) or from the ``empty-mailbox`` admin command, so the
drop is safe while the old code still serves; a rollback onto that code recreates them, empty, at
startup (``create_all``). ``downgrade`` recreates them exactly as the original migrations made them.

IMAP full-body SEARCH also built an FTS5 table, ``imap_body_fts``, lazily at runtime (outside
Alembic; absent on the live server). It is dropped if present; ``downgrade`` does not recreate it,
as the old code builds it again on demand.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "e4b7c2d9a1f3"
down_revision: str | None = "c51d0e7a9b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # SQLite drops a table's indexes (and an FTS5 table's shadow tables) with it.
    op.execute("DROP TABLE IF EXISTS imap_body_fts")
    op.drop_table("imap_subscription")
    op.drop_table("imap_uid")
    op.drop_table("imap_folder_state")


def downgrade() -> None:
    # As 9613f5cd575d (imap_folder_state, imap_uid) and f3d14cb0b28a (imap_subscription) made them.
    op.create_table(
        "imap_folder_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("mailbox_id", sa.Integer(), nullable=False),
        sa.Column("fid", sa.BigInteger(), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("next_uid", sa.BigInteger(), nullable=False),
        sa.Column("sync_epoch_seen", sa.String(length=32), nullable=False),
        sa.ForeignKeyConstraint(["mailbox_id"], ["mailbox.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("mailbox_id", "fid", name="uq_imap_folder_state"),
    )
    with op.batch_alter_table("imap_folder_state", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_imap_folder_state_mailbox_id"), ["mailbox_id"], unique=False
        )

    op.create_table(
        "imap_uid",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("mailbox_id", sa.Integer(), nullable=False),
        sa.Column("folder_fid", sa.BigInteger(), nullable=False),
        sa.Column("mid", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("assigned_cn", sa.BigInteger(), nullable=False),
        sa.Column("expunged_cn", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["mailbox_id"], ["mailbox.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("mailbox_id", "folder_fid", "uid", name="uq_imap_uid"),
    )
    with op.batch_alter_table("imap_uid", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_imap_uid_mailbox_id"), ["mailbox_id"], unique=False)
        batch_op.create_index(
            "ix_imap_uid_vanished", ["mailbox_id", "folder_fid", "expunged_cn"], unique=False
        )
        batch_op.create_index(
            "uq_imap_uid_live_mid",
            ["mailbox_id", "folder_fid", "mid"],
            unique=True,
            sqlite_where=sa.text("expunged_cn IS NULL"),
        )

    op.create_table(
        "imap_subscription",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("mailbox_id", sa.Integer(), nullable=False),
        sa.Column("fid", sa.BigInteger(), nullable=False),
        sa.Column("subscribed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["mailbox_id"], ["mailbox.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("mailbox_id", "fid", name="uq_imap_subscription"),
    )
    with op.batch_alter_table("imap_subscription", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_imap_subscription_mailbox_id"), ["mailbox_id"], unique=False
        )
