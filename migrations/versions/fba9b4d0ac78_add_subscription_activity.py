"""add notification_subscription last_activity_at + timeout_minutes

Revision ID: fba9b4d0ac78
Revises: 013a806f09a0
Create Date: 2026-10-11 00:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

import pyexchangeserver.store.models  # custom column types (UTCDateTime)


revision: str = 'fba9b4d0ac78'
down_revision: str | None = '013a806f09a0'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('notification_subscription', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                'last_activity_at', pyexchangeserver.store.models.UTCDateTime(), nullable=True
            )
        )
        batch_op.add_column(sa.Column('timeout_minutes', sa.Integer(), nullable=True))

    # Existing subscriptions have never recorded activity: start their idle clock
    # at creation so the pruner can age out the rows that accumulated before this
    # column existed. timeout_minutes stays NULL (the request value was never kept).
    op.execute('UPDATE notification_subscription SET last_activity_at = created_at')


def downgrade() -> None:
    with op.batch_alter_table('notification_subscription', schema=None) as batch_op:
        batch_op.drop_column('timeout_minutes')
        batch_op.drop_column('last_activity_at')
