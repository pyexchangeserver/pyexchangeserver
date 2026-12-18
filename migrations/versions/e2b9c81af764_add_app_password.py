"""Add revocable device credentials for users with two-step sign-in.

Revision ID: e2b9c81af764
Revises: d7a3c9e1f5b8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2b9c81af764"
down_revision: str | None = "d7a3c9e1f5b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_password",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=64), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["web_totp.user_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_app_password_user_id", "app_password", ["user_id"])


def downgrade() -> None:
    op.drop_table("app_password")
