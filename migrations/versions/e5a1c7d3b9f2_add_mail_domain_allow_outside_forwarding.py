"""mail_domain.allow_outside_forwarding: the admin's per-domain switch for rule forwarding

Revision ID: e5a1c7d3b9f2
Revises: c8a14e5d7f20
Create Date: 2026-11-17 12:00:00.000000

A domain's admin can forbid the inbox rules of its mailboxes from forwarding or redirecting mail to
addresses this server does not host. ``inbox_rule.sending_since`` (nullable) records when a rule last gained a sending action;
``inbox_rule.awaiting_confirmation`` marks a sending rule written over EWS for an account with
two-step, stored off until the owner confirms it in webmail; ``ix_outbound_mailbox_created``
serves the hourly count of a mailbox's rule sends. ``allow_outside_forwarding``
defaults to on (every existing domain keeps
today's behaviour) and the previous release ignores it, so the upgrade is safe while the old code
still serves; ``downgrade`` drops it.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
import pyexchangeserver.store.models  # custom column types (UTCDateTime)


revision: str = "e5a1c7d3b9f2"
down_revision: str | None = "c8a14e5d7f20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # (plain ADD COLUMNs, which SQLite does in place and offline SQL can emit)
    op.add_column(
        "mail_domain",
        sa.Column(
            "allow_outside_forwarding", sa.Boolean(), server_default=sa.text("1"), nullable=False
        ),
    )
    op.add_column(
        "inbox_rule",
        sa.Column("sending_since", pyexchangeserver.store.models.UTCDateTime(), nullable=True),
    )
    op.add_column(
        "inbox_rule",
        sa.Column(
            "awaiting_confirmation", sa.Boolean(), server_default=sa.text("0"), nullable=False
        ),
    )
    # the hourly count of a mailbox's rule sends reads its rows of the last hour
    op.create_index(
        "ix_outbound_mailbox_created", "outbound_message", ["mailbox_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_outbound_mailbox_created", table_name="outbound_message")
    with op.batch_alter_table("inbox_rule", schema=None) as batch_op:
        batch_op.drop_column("awaiting_confirmation")
        batch_op.drop_column("sending_since")
    with op.batch_alter_table("mail_domain", schema=None) as batch_op:
        batch_op.drop_column("allow_outside_forwarding")
