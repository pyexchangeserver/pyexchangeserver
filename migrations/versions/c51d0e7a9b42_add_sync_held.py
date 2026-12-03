"""add sync_held (per-device held items for EAS Sync)

Revision ID: c51d0e7a9b42
Revises: fba9b4d0ac78
Create Date: 2026-10-17 18:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "c51d0e7a9b42"
down_revision: str | None = "fba9b4d0ac78"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing sync_state rows get held_tracked = 0: their first Sync seeds the held set from
    # what the watermark logic already assumed the device holds (no behaviour change).
    with op.batch_alter_table("sync_state", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("held_tracked", sa.Boolean(), server_default="0", nullable=False)
        )

    op.create_table(
        "sync_held",
        sa.Column("sync_state_id", sa.Integer(), nullable=False),
        sa.Column("mid", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("added_key", sa.String(length=64), nullable=True),
        sa.Column("removed_key", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["sync_state_id"], ["sync_state.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("sync_state_id", "mid"),
    )


def downgrade() -> None:
    op.drop_table("sync_held")
    with op.batch_alter_table("sync_state", schema=None) as batch_op:
        batch_op.drop_column("held_tracked")
