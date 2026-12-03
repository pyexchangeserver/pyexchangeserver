"""outbound_message.internet_message_id and send_digest: how a send is known

Revision ID: 76fd026b32a7
Revises: 2cff3f343a9d
Create Date: 2026-11-05 09:00:00.000000

A client whose send gets no answer in time sends it again. When it gives no id (no EAS ClientId:
Mac Mail's CreateItem, an SMTP client of the MSA), the server knows the send by what it is: the
Message-ID the client wrote in the message, and a digest of the message it sent and of the people it
goes to (``pyexchangeserver/smtp/sendkey.py``). The send's ``outbound_message`` row, which every send
makes (to local recipients only as well) and which is never deleted once it has settled, records
them; the write transaction of the next send looks for them under the write lock.

Additive, and backward compatible with the previous release, which still serves while this runs
(``pyx-deploy`` migrates before the restart) and is what a rollback runs
(``docs/operations.md``, "Upgrading and rolling back"):

* two nullable columns with no default, so SQLite adds them with ``ALTER TABLE ... ADD COLUMN`` and
  does not rewrite the table, and a partial index, ``ix_outbound_send_key``, that starts empty (no
  row has a key yet); ``tests/sending/test_sent_once.py`` pins the SQL;
* the previous release names the columns it reads and writes, so it neither selects nor needs the
  new ones. What it does NOT maintain is the record: every row it writes has both columns NULL, so
  a retry of a message that release sent is a send of its own. Nothing needs repairing: NULL is the
  state of every row now, and the new release reads a row without a key as one that has none.

``downgrade`` drops the index and the two columns, with ``ALTER TABLE ... DROP COLUMN`` and not a
batch operation: a batch operation copies the table through a temporary one, and that drops the
table's triggers (the blob store's counts, revision ``2cff3f343a9d``) and its partial index. It
loses nothing the previous release reads. (SQLite 3.35 or later; the box has 3.45.)
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "76fd026b32a7"
down_revision: str | None = "2cff3f343a9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE outbound_message ADD COLUMN internet_message_id VARCHAR(998)")
    op.execute("ALTER TABLE outbound_message ADD COLUMN send_digest VARCHAR(64)")
    op.create_index(
        "ix_outbound_send_key",
        "outbound_message",
        ["mailbox_id", "internet_message_id"],
        sqlite_where=sa.text("internet_message_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_outbound_send_key", table_name="outbound_message")
    op.execute("ALTER TABLE outbound_message DROP COLUMN send_digest")
    op.execute("ALTER TABLE outbound_message DROP COLUMN internet_message_id")
