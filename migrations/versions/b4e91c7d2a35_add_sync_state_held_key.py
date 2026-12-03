"""add sync_state.held_key (the SyncKey the held-item record was last written for)

Revision ID: b4e91c7d2a35
Revises: d2f8a6c4e9b1
Create Date: 2026-10-22 09:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "b4e91c7d2a35"
down_revision: str | None = "d2f8a6c4e9b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sync_state", schema=None) as batch_op:
        batch_op.add_column(sa.Column("held_key", sa.String(length=64), nullable=True))
    # Every tracked record was written, in step with the key, by the code that is being replaced
    # (each response that mints a key writes its held rows in the same transaction), so for those
    # rows the record IS the current generation. Backfilling it keeps the first Sync after the
    # deploy on the exact record; leaving NULL would make it re-seed from the watermark guess,
    # which sends a Delete for an item the phone never had where the exact record sends none.
    op.execute("UPDATE sync_state SET held_key = sync_key WHERE held_tracked = 1")


def downgrade() -> None:
    with op.batch_alter_table("sync_state", schema=None) as batch_op:
        batch_op.drop_column("held_key")
