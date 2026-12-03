"""item.ix_item_list: the webmail message list answered from an index

Revision ID: f7b2d9e4a6c1
Revises: e5a1c7d3b9f2
Create Date: 2026-11-18 12:00:00.000000

A mail item's ``body`` (its whole text) is stored in the row before ``body_preview`` and
``created_at``, so listing a folder from the table read every body's overflow pages: a folder of
7,000 messages took seven seconds on a small machine. ``ix_item_list`` holds the columns of the
list, so the list and the folder count never touch
the table. A plain index: the previous release ignores it, so the upgrade is safe while the old
code still serves; ``downgrade`` drops it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f7b2d9e4a6c1"
down_revision: str | None = "e5a1c7d3b9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_item_list",
        "item",
        [
            "folder_id",
            "date_received",
            "created_at",
            "mid",
            "mailbox_id",
            "is_associated",
            "message_class",
            "is_read",
            "conversation_id",
            "change_number",
            "subject",
            "body_preview",
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_item_list", table_name="item")
