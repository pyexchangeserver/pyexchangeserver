"""outbound_message.compose_spec: what a pending rule send is to compose

Revision ID: b68654b2bed6
Revises: b4e91c7d2a35
Create Date: 2026-10-28 23:00:00.000000

A rule's forward, redirect or reply is recorded by the delivery as an outbound row in the new state
``composing`` and composed just after the delivery commits, outside its write transaction. This
column holds what to compose (a JSON object: the action, the resolved recipients, the source
item's id, the SRS envelope sender of a redirect, the template item of a reply).

Additive, and backward compatible with the previous release, which still serves while this runs
(``pyx-deploy`` migrates before the restart) and is what a rollback runs:

* one nullable TEXT column with no default, so SQLite adds it with ``ALTER TABLE ... ADD COLUMN``
  and does not rewrite the table (a batch operation that is only an ``add_column`` is not
  recreated; ``tests/sending/test_rule_sends.py`` pins the SQL), and no row changes;
* the previous release names the columns it reads and writes, so it neither selects nor needs the
  new one, and the new state is a string in a ``String(16)`` column that it never loads: its relay
  reads only ``state = 'queued'`` rows. A ``composing`` row waits for the release that composes it.

``downgrade`` drops the column.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "b68654b2bed6"
down_revision: str | None = "b4e91c7d2a35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("outbound_message", schema=None) as batch_op:
        batch_op.add_column(sa.Column("compose_spec", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("outbound_message", schema=None) as batch_op:
        batch_op.drop_column("compose_spec")
