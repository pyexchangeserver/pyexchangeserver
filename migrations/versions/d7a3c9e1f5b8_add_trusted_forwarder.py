"""add trusted_forwarder: the external accounts a user forwards their own mail from

Revision ID: d7a3c9e1f5b8
Revises: c6e9a2f4d8b1
Create Date: 2026-12-14 12:00:00.000000

A new table only (no change to an existing one): the previous release ignores it, so the upgrade
is safe while the old code still serves.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7a3c9e1f5b8"
down_revision: str | None = "c6e9a2f4d8b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trusted_forwarder",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=320), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "address", name="uq_trusted_forwarder"),
    )
    with op.batch_alter_table("trusted_forwarder", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_trusted_forwarder_user_id"), ["user_id"], unique=False
        )


def downgrade() -> None:
    op.drop_table("trusted_forwarder")
