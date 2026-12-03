"""web_pending.pw_fp: a pending two-step sign-in remembers the password it was made with

Revision ID: d2f8a6c4e9b1
Revises: a7d3f1c8b5e2
Create Date: 2026-10-22 12:00:00.000000

A password-verified web sign-in that waits for its two-step code now carries the same fingerprint
of the stored password hash a session does (``web_session.pw_fp``), so a password changed between
the two steps ends the sign-in instead of completing it. The column is nullable: a row in flight
at the upgrade has none and is refused at the code step (the user types the password again; a
pending sign-in lives five minutes). Nothing else is altered and the previous release ignores the
column, so the upgrade is safe while the old code still serves; ``downgrade`` drops it.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "d2f8a6c4e9b1"
down_revision: str | None = "a7d3f1c8b5e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("web_pending", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pw_fp", sa.String(length=32), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("web_pending", schema=None) as batch_op:
        batch_op.drop_column("pw_fp")
