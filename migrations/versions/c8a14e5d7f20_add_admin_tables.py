"""the web admin panel's schema

Revision ID: c8a14e5d7f20
Revises: 76fd026b32a7
Create Date: 2026-11-06 12:00:00.000000

One migration for the whole admin panel: ``user.is_admin`` (false for everyone; the deploy grants
the role from the CLI), the web session's admin elevation and step-up windows (``admin_until``,
``admin_absolute_until``, ``sudo_until``, all NULL), and four new tables: ``server_setting``,
``mail_domain``, ``admin_audit`` and ``mail_probe``.

Additive and backward compatible with the previous release, which names the columns it reads and
writes and ignores the new tables. ``downgrade`` drops the columns with ``ALTER TABLE ... DROP
COLUMN`` (a batch operation would copy the tables and lose the blob store's triggers on others) and
drops the tables. SQLite 3.35 or later.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "c8a14e5d7f20"
down_revision: str | None = "76fd026b32a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute('ALTER TABLE "user" ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0')
    op.execute("ALTER TABLE web_session ADD COLUMN admin_until DATETIME")
    op.execute("ALTER TABLE web_session ADD COLUMN admin_absolute_until DATETIME")
    op.execute("ALTER TABLE web_session ADD COLUMN sudo_until DATETIME")

    op.create_table(
        "server_setting",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("is_secret", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(length=320), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_table(
        "mail_domain",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=253), nullable=False),
        sa.Column("selector", sa.String(length=63), nullable=False),
        sa.Column("key_path", sa.String(length=512), nullable=False),
        sa.Column("next_selector", sa.String(length=63), nullable=False),
        sa.Column("next_key_path", sa.String(length=512), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False),
        sa.Column("mail_host", sa.String(length=253), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("checks_json", sa.Text(), nullable=False),
        sa.Column("checks_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "admin_audit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("actor", sa.String(length=320), nullable=False),
        sa.Column("ip", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target", sa.String(length=320), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("hash", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("admin_audit", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_admin_audit_action"), ["action"], unique=False)
        batch_op.create_index(batch_op.f("ix_admin_audit_at"), ["at"], unique=False)
    op.create_table(
        "mail_probe",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("domain_id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=320), nullable=False),
        sa.Column("created_by", sa.String(length=320), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=True),
        sa.Column("result_json", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["domain_id"], ["mail_domain.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("address"),
    )
    with op.batch_alter_table("mail_probe", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_mail_probe_domain_id"), ["domain_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_mail_probe_expires_at"), ["expires_at"], unique=False)


def downgrade() -> None:
    op.drop_table("mail_probe")
    op.drop_table("admin_audit")
    op.drop_table("mail_domain")
    op.drop_table("server_setting")
    op.execute("ALTER TABLE web_session DROP COLUMN sudo_until")
    op.execute("ALTER TABLE web_session DROP COLUMN admin_absolute_until")
    op.execute("ALTER TABLE web_session DROP COLUMN admin_until")
    op.execute('ALTER TABLE "user" DROP COLUMN is_admin')
