"""item.read_toggle_change_number: makes content_change_number self-validating

Revision ID: c6e9a2f4d8b1
Revises: b4d8f2a6c0e3
Create Date: 2026-11-20 18:00:00.000000

``content_change_number`` is trusted only while this column equals ``change_number``: a read-only
toggle writes both, and any other writer of ``change_number`` (old code after a rollback, a Core
UPDATE, a data migration, a script with its own engine) invalidates the marker by construction.

Only ADD COLUMN (nullable, no default, no UPDATE): the table is large and its rows hold bodies; no
backfill (a NULL marker reads as "a content change", the safe answer). The previous release
ignores the column, so the upgrade is safe while the old code still serves.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6e9a2f4d8b1"
down_revision: str | None = "b4d8f2a6c0e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("item", sa.Column("read_toggle_change_number", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("item", "read_toggle_change_number")
