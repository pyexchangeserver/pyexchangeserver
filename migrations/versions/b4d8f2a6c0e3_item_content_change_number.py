"""item.content_change_number: tells a read-state change from a content change

Revision ID: b4d8f2a6c0e3
Revises: a9c3e7f1b5d2
Create Date: 2026-11-20 12:00:00.000000

EWS SyncFolderItems reports a change that moved only the read flag as ``t:ReadFlagChange``, which
is how macOS Mail learns the read state of an item that is not a message (a calendar item in a
mail folder). The column holds the change number of the last change that was not a read toggle,
once a toggle has moved ``change_number`` past it; NULL means "``change_number`` is a content
change", so no row needs a backfill: a row of before the column is read as content until its first
read toggle sets the column to the change number it had then.

Only ADD COLUMN (nullable, no default, no UPDATE): the table is large and its rows hold bodies.
The previous release ignores the column, so the upgrade is safe while the old code still serves.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d8f2a6c0e3"
down_revision: str | None = "a9c3e7f1b5d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("item", sa.Column("content_change_number", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("item", "content_change_number")
