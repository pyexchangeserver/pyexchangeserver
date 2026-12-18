"""Alembic migrations stay in lock-step with the SQLAlchemy models.

``alembic upgrade head`` on a fresh database must produce exactly the schema
:func:`pyexchangeserver.store.init_schema` (``create_all``) builds — otherwise a
deployed database and the ORM would drift. The check runs ``upgrade head`` then
asserts autogenerate detects no further operations. Each revision is also atomic on SQLite
(``migrations/env.py``): one that fails after some DDL leaves none of it behind.
"""

from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy.exc import OperationalError

_ROOT = Path(__file__).resolve().parents[2]

#: The inbox_rule revision chained off the head before it.
_INBOX_RULE_REV = "aeffabc49e3f"
#: The revision the inbox_rule migration chains off (the head before it).
_PRE_INBOX_RULE_REV = "5e347fb27842"
#: The outbound recipient_status revision, chained directly off the inbox_rule
#: revision.
_RECIPIENT_STATUS_REV = "013a806f09a0"
#: The notification_subscription activity/timeout revision, chained directly off the
#: recipient_status revision.
_SUBSCRIPTION_ACTIVITY_REV = "fba9b4d0ac78"
_SYNC_HELD_REV = "c51d0e7a9b42"
#: Drops the three IMAP tables (the IMAP server was removed).
_DROP_IMAP_REV = "e4b7c2d9a1f3"
#: The four web UI tables, chained off the drop_imap revision.
_WEB_TABLES_REV = "a7d3f1c8b5e2"
#: ``web_pending.pw_fp`` chained off the web tables.
_WEB_PENDING_PW_FP_REV = "d2f8a6c4e9b1"
#: ``sync_state.held_key``, chained off web_pending_pw_fp.
_HELD_KEY_REV = "b4e91c7d2a35"
#: ``outbound_message.compose_spec``, chained off held_key
#: (``tests/sending/test_rule_sends.py`` has its round trip).
_COMPOSE_SPEC_REV = "b68654b2bed6"
#: The blob store (M1), chained off compose_spec
#: (``tests/store/test_blob_schema.py`` pins its SQL and has its round trip).
_BLOB_STORE_REV = "2cff3f343a9d"
#: ``outbound_message.internet_message_id`` and ``send_digest``, the
#: record by which a send whose client gave no id is known -- the current head, chained off the blob
#: store (``tests/sending/test_sent_once.py`` pins its SQL and has its round trip).
_SEND_KEY_REV = "76fd026b32a7"
#: The rules editor: ``mail_domain.allow_outside_forwarding`` and ``inbox_rule.sending_since`` --
#: chained off the admin revision.
_RULES_REV = "e5a1c7d3b9f2"
#: ``item.ix_item_list``, the webmail list's covering index -- chained off the
#: rules revision.
_LIST_INDEX_REV = "f7b2d9e4a6c1"
#: Appointments read, 0x0E07 rows gone (data only), chained off the list index.
_CALENDAR_READ_REV = "a9c3e7f1b5d2"
#: ``item.content_change_number`` (one nullable column), chained off it.
_CONTENT_CN_REV = "b4d8f2a6c0e3"
#: ``item.read_toggle_change_number`` (one nullable column), chained off it.
_READ_TOGGLE_REV = "c6e9a2f4d8b1"
#: ``trusted_forwarder`` (a new table), chained off it.
_TRUSTED_FORWARDER_REV = "d7a3c9e1f5b8"
#: ``app_password``, linked to the user's current two-step enrollment.
_APP_PASSWORD_REV = "e2b9c81af764"
#: The admin role, the elevation windows and the four admin tables, chained off the send key
#: (``tests/adminops/test_schema.py`` has its round trip).
_ADMIN_REV = "c8a14e5d7f20"


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlembicConfig:
    # env.py reads the URL from Config.from_env(), so point the whole app at the
    # temp DB via the environment.
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def test_upgrade_head_builds_the_current_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _alembic_config(tmp_path / "migrated.db", monkeypatch)
    command.upgrade(cfg, "head")
    # No drift: autogenerate against the migrated DB finds nothing to change, so
    # check() returns cleanly (it raises CommandError only when operations differ).
    command.check(cfg)


def test_device_password_upgrade_preserves_existing_two_step_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.admin.cli import main
    from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
    from pyexchangeserver.store import (
        User,
        WebTotp,
        app_passwords,
        create_db_engine,
        create_session_factory,
        create_user,
        session_scope,
    )

    path = tmp_path / "upgrade.db"
    cfg = _alembic_config(path, monkeypatch)
    command.upgrade(cfg, _TRUSTED_FORWARDER_REV)
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    factory = create_session_factory(engine)
    address = "alice@example.invalid"
    try:
        with session_scope(factory) as session:
            user_id = create_user(session, address, "original").id
            session.add(WebTotp(user_id=user_id, secret="JBSWY3DPEHPK3PXP"))
        # The CLI can be the first process to access a restored database.
        assert main(["set-password", address, "--password", "replacement"]) == 0
        with session_scope(factory) as session:
            assert app_passwords.list_passwords(session, user_id) == []
            with pytest.raises(AuthError):
                authenticate(session, (address, "replacement"), AuthCache())
            user = session.get_one(User, user_id)
            password = app_passwords.issue(session, user, "Phone")
        with session_scope(factory) as session:
            assert authenticate(session, (address, password), AuthCache()).id == user_id
        assert main(["set-password", address, "--password", "another"]) == 0
        with session_scope(factory) as session:
            assert app_passwords.list_passwords(session, user_id) == []
        command.downgrade(cfg, _TRUSTED_FORWARDER_REV)
        assert not sa.inspect(engine).has_table("app_password")
        with session_scope(factory) as session:
            assert session.get_one(WebTotp, user_id).secret == "JBSWY3DPEHPK3PXP"
    finally:
        engine.dispose()


def test_downgrade_base_is_reversible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config(tmp_path / "roundtrip.db", monkeypatch)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")  # up -> down -> up leaves a valid schema


def test_migration_head_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded head chains: trusted_forwarder -> read_toggle_change_number ->
    content_change_number -> calendar_read -> list_index -> rules -> admin -> send_key ->
    blob_store -> compose_spec -> held_key -> web_pending_pw_fp -> web_tables -> drop_imap ->
    sync_held -> subscription_activity -> recipient_status -> inbox_rule -> pre-inbox_rule."""
    cfg = _alembic_config(tmp_path / "head.db", monkeypatch)
    script = ScriptDirectory.from_config(cfg)
    assert script.get_current_head() == _APP_PASSWORD_REV
    assert script.get_revision(_APP_PASSWORD_REV).down_revision == _TRUSTED_FORWARDER_REV
    assert script.get_revision(_TRUSTED_FORWARDER_REV).down_revision == _READ_TOGGLE_REV
    assert script.get_revision(_READ_TOGGLE_REV).down_revision == _CONTENT_CN_REV
    assert script.get_revision(_CONTENT_CN_REV).down_revision == _CALENDAR_READ_REV
    assert script.get_revision(_CALENDAR_READ_REV).down_revision == _LIST_INDEX_REV
    assert script.get_revision(_LIST_INDEX_REV).down_revision == _RULES_REV
    assert script.get_revision(_RULES_REV).down_revision == _ADMIN_REV
    assert script.get_revision(_ADMIN_REV).down_revision == _SEND_KEY_REV
    assert script.get_revision(_SEND_KEY_REV).down_revision == _BLOB_STORE_REV
    assert script.get_revision(_BLOB_STORE_REV).down_revision == _COMPOSE_SPEC_REV
    assert script.get_revision(_COMPOSE_SPEC_REV).down_revision == _HELD_KEY_REV
    assert script.get_revision(_HELD_KEY_REV).down_revision == _WEB_PENDING_PW_FP_REV
    assert script.get_revision(_WEB_PENDING_PW_FP_REV).down_revision == _WEB_TABLES_REV
    assert script.get_revision(_WEB_TABLES_REV).down_revision == _DROP_IMAP_REV
    assert script.get_revision(_DROP_IMAP_REV).down_revision == _SYNC_HELD_REV
    assert script.get_revision(_SYNC_HELD_REV).down_revision == _SUBSCRIPTION_ACTIVITY_REV
    assert script.get_revision(_SUBSCRIPTION_ACTIVITY_REV).down_revision == _RECIPIENT_STATUS_REV
    assert script.get_revision(_RECIPIENT_STATUS_REV).down_revision == _INBOX_RULE_REV
    assert script.get_revision(_INBOX_RULE_REV).down_revision == _PRE_INBOX_RULE_REV


def test_web_pending_pw_fp_migration_keeps_rows_in_flight_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending sign-in in flight at the upgrade survives it with no fingerprint (the code step
    then refuses it, see ``test_twostep_store``); the downgrade drops the column again."""
    db_path = tmp_path / "pw_fp.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _WEB_TABLES_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        assert "pw_fp" not in {c["name"] for c in sa.inspect(engine).get_columns("web_pending")}
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO web_pending (id_hash, user_id, created_at, expires_at, keep, "
                    "attempts) VALUES ('abc', 1, '2026-10-22 00:00:00', "
                    "'2026-10-22 00:05:00', 0, 0)"
                )
            )
        command.upgrade(cfg, "head")
        assert "pw_fp" in {c["name"] for c in sa.inspect(engine).get_columns("web_pending")}
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT pw_fp FROM web_pending")).scalar() is None
        command.downgrade(cfg, _WEB_TABLES_REV)
        assert "pw_fp" not in {c["name"] for c in sa.inspect(engine).get_columns("web_pending")}
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_inbox_rule_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """upgrade -> downgrade -> upgrade round-trips the inbox_rule table."""
    db_path = tmp_path / "inbox_rule.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, "head")
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        assert "inbox_rule" in sa.inspect(engine).get_table_names()
        command.downgrade(cfg, _PRE_INBOX_RULE_REV)
        assert "inbox_rule" not in sa.inspect(engine).get_table_names()
        command.upgrade(cfg, "head")
        assert "inbox_rule" in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_subscription_activity_migration_backfills_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading a database that already holds notification subscriptions starts each
    one's idle clock at its creation time (``last_activity_at = created_at``) and
    leaves ``timeout_minutes`` NULL; the downgrade drops both columns again."""
    db_path = tmp_path / "subscription_activity.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _RECIPIENT_STATUS_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO notification_subscription (mailbox_id, subscription_id, kind, "
                    "all_folders, folder_fids, event_types, watermark, created_at) VALUES "
                    "(1, 'old-sub', 'Pull', 1, '[]', '[]', 0, '2026-01-02 03:04:05.000000')"
                )
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            row = conn.execute(
                sa.text(
                    "SELECT created_at, last_activity_at, timeout_minutes "
                    "FROM notification_subscription"
                )
            ).one()
        assert row.last_activity_at == row.created_at
        assert row.timeout_minutes is None

        command.downgrade(cfg, _RECIPIENT_STATUS_REV)
        columns = {c["name"] for c in sa.inspect(engine).get_columns("notification_subscription")}
        assert not {"last_activity_at", "timeout_minutes"} & columns
        command.upgrade(cfg, "head")
        columns = {c["name"] for c in sa.inspect(engine).get_columns("notification_subscription")}
        assert {"last_activity_at", "timeout_minutes"} <= columns
    finally:
        engine.dispose()


def test_drop_imap_migration_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Head has no IMAP tables; one step down recreates all three (with their indexes),
    and upgrading again drops them."""
    imap_tables = {"imap_folder_state", "imap_uid", "imap_subscription"}
    db_path = tmp_path / "drop_imap.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, "head")
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        assert not imap_tables & set(sa.inspect(engine).get_table_names())
        command.downgrade(cfg, _SYNC_HELD_REV)
        inspector = sa.inspect(engine)
        assert imap_tables <= set(inspector.get_table_names())
        assert {i["name"] for i in inspector.get_indexes("imap_uid")} == {
            "ix_imap_uid_mailbox_id",
            "ix_imap_uid_vanished",
            "uq_imap_uid_live_mid",
        }
        # A database where IMAP full-body SEARCH ran also holds the lazily built FTS5 table.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE VIRTUAL TABLE imap_body_fts "
                    "USING fts5(body, mid UNINDEXED, mailbox_id UNINDEXED)"
                )
            )
        command.upgrade(cfg, "head")
        names = set(sa.inspect(engine).get_table_names())
        assert not imap_tables & names
        assert not [n for n in names if n.startswith("imap_body_fts")]
    finally:
        engine.dispose()


_WEB_TABLES = {"web_session", "web_pending", "web_pref", "web_totp"}


def test_web_tables_migration_round_trips_and_cascades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That revision has the four web tables (each ``user_id`` ON DELETE CASCADE, and no
    existing table gained anything); one step down drops exactly them; upgrading brings them
    back."""
    db_path = tmp_path / "web_tables.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _DROP_IMAP_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        before = {
            name: [c["name"] for c in sa.inspect(engine).get_columns(name)]
            for name in sa.inspect(engine).get_table_names()
        }
        assert not _WEB_TABLES & set(before)

        command.upgrade(cfg, _WEB_TABLES_REV)
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) >= _WEB_TABLES
        for table in _WEB_TABLES:
            (fk,) = inspector.get_foreign_keys(table)
            assert fk["referred_table"] == "user"
            assert fk["options"].get("ondelete") == "CASCADE"
        for name, columns in before.items():  # nothing existing changed
            assert [c["name"] for c in inspector.get_columns(name)] == columns, name

        command.downgrade(cfg, _DROP_IMAP_REV)
        assert not _WEB_TABLES & set(sa.inspect(engine).get_table_names())
        command.upgrade(cfg, _WEB_TABLES_REV)
        assert set(sa.inspect(engine).get_table_names()) >= _WEB_TABLES
    finally:
        engine.dispose()


_FAILING_REVISION = '''"""DDL first, then a failure"""
from alembic import op
import sqlalchemy as sa

revision = "zzfailing0001"
down_revision = {down!r}
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("zz_half", sa.Column("id", sa.Integer(), primary_key=True))
    op.add_column("mailbox", sa.Column("zz_half_col", sa.Integer(), nullable=True))
    {fail_upgrade}


def downgrade() -> None:
    op.create_table("zz_down_half", sa.Column("id", sa.Integer(), primary_key=True))
    {fail_downgrade}
'''


def _repo_head() -> str:
    """The repository's current head revision (computed, so a new revision never breaks the tests
    that stack a revision on top of it)."""
    head = ScriptDirectory(str(_ROOT / "migrations")).get_current_head()
    assert head is not None
    return head


def _config_with_failing_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fail_in: str
) -> tuple[AlembicConfig, Path]:
    """A copy of the migrations with one more revision on the head: it creates a table and adds a
    column, then fails (in its ``upgrade`` or its ``downgrade``)."""
    db_path = tmp_path / "failing.db"
    cfg = _alembic_config(db_path, monkeypatch)
    scripts = tmp_path / "migrations"
    shutil.copytree(_ROOT / "migrations", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    cfg.set_main_option("script_location", str(scripts))
    boom = 'op.execute("SELECT * FROM zz_no_such_table")'
    (scripts / "versions" / "zzfailing0001_failing.py").write_text(
        _FAILING_REVISION.format(
            down=_repo_head(),
            fail_upgrade=boom if fail_in == "upgrade" else "pass",
            fail_downgrade=boom if fail_in == "downgrade" else "pass",
        ),
        encoding="utf-8",
    )
    return cfg, db_path


def _schema(db_path: Path) -> tuple[list[str], set[str], set[str]]:
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            versions = [
                r[0] for r in conn.execute(sa.text("SELECT version_num FROM alembic_version"))
            ]
        inspector = sa.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("mailbox")}
        return versions, set(inspector.get_table_names()), columns
    finally:
        engine.dispose()


def test_a_revision_that_fails_after_ddl_is_rolled_back_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pysqlite does not BEGIN before DDL and Alembic's SQLite dialect has no transactional DDL, so
    without migrations/env.py's explicit transaction the table and the column below stayed committed
    while alembic_version still named the previous head -- and every later run failed on 'table
    already exists'."""
    cfg, db_path = _config_with_failing_revision(tmp_path, monkeypatch, fail_in="upgrade")
    for attempt in range(2):  # the second run must fail the same way, not on leftovers
        with pytest.raises(OperationalError, match="zz_no_such_table"):
            command.upgrade(cfg, "head")
        versions, tables, columns = _schema(db_path)
        assert versions == [_repo_head()], attempt
        assert "zz_half" not in tables and "zz_half_col" not in columns, attempt
        assert tables >= _WEB_TABLES  # the revisions before it did complete


def test_a_downgrade_that_fails_after_ddl_is_rolled_back_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, db_path = _config_with_failing_revision(tmp_path, monkeypatch, fail_in="downgrade")
    command.upgrade(cfg, "head")
    assert _schema(db_path)[0] == ["zzfailing0001"]
    with pytest.raises(OperationalError, match="zz_no_such_table"):
        command.downgrade(cfg, _repo_head())
    versions, tables, _ = _schema(db_path)
    assert versions == ["zzfailing0001"] and "zz_down_half" not in tables


def test_offline_mode_still_emits_sql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`alembic upgrade --sql` never opens a connection: the SQLite transaction handling in env.py
    is online-only."""
    cfg = _alembic_config(tmp_path / "offline.db", monkeypatch)
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, "base:head", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "CREATE TABLE web_session" in sql and f"'{_WEB_TABLES_REV}'" in sql
    assert not (tmp_path / "offline.db").exists()


def test_held_key_migration_backfills_tracked_rows_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """audit-proto-01: a collection the held-item record tracks gets ``held_key = sync_key`` (the
    record was written in step with the key, so it IS that generation and the first Sync after the
    deploy keeps using it); an untracked one stays NULL; the downgrade drops the column."""
    db_path = tmp_path / "held_key.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _WEB_TABLES_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO device (id, user_id, device_id, device_type, protocol_version, "
                    "first_sync_at, last_seen_at) VALUES "
                    "(1, 1, 'dev', 'iPhone', '16.1', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )
            for ident, collection, tracked in ((1, "5", 1), (2, "6", 0)):
                conn.execute(
                    sa.text(
                        "INSERT INTO sync_state (id, device_id, collection_key, sync_key, "
                        "watermark, held_tracked, updated_at) VALUES "
                        f"({ident}, 1, '{collection}', 'epoch.7.abc{ident}', 7, {tracked}, "
                        "'2026-01-01 00:00:00')"
                    )
                )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = conn.execute(sa.text("SELECT id, held_key FROM sync_state ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [(1, "epoch.7.abc1"), (2, None)]

        command.downgrade(cfg, _WEB_TABLES_REV)
        assert "held_key" not in {c["name"] for c in sa.inspect(engine).get_columns("sync_state")}
        command.upgrade(cfg, "head")
        assert "held_key" in {c["name"] for c in sa.inspect(engine).get_columns("sync_state")}
    finally:
        engine.dispose()


def test_the_rules_revision_adds_its_columns_and_the_hourly_count_index_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count of a mailbox's rule sends in the last hour reads outbound_message by mailbox and
    created_at: it has an index (a scan of every send ever made, at each delivery, is not one)."""
    db_path = tmp_path / "rules_rev.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, "head")
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        inspector = sa.inspect(engine)
        indexes = {i["name"]: i["column_names"] for i in inspector.get_indexes("outbound_message")}
        assert indexes["ix_outbound_mailbox_created"] == ["mailbox_id", "created_at"]
        assert {"sending_since", "awaiting_confirmation"} <= {
            c["name"] for c in inspector.get_columns("inbox_rule")
        }
        with engine.connect() as connection:
            plan = connection.execute(
                sa.text(
                    "EXPLAIN QUERY PLAN SELECT compose_spec FROM outbound_message "
                    "WHERE mailbox_id = 1 AND compose_spec IS NOT NULL AND created_at >= '2020'"
                )
            ).all()
        assert any("ix_outbound_mailbox_created" in str(row) for row in plan), plan
        command.downgrade(cfg, _ADMIN_REV)
        inspector = sa.inspect(engine)
        assert "ix_outbound_mailbox_created" not in {
            i["name"] for i in inspector.get_indexes("outbound_message")
        }
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_calendar_read_migration_marks_appointments_read_and_drops_the_opaque_flag_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading marks every IPM.Appointment[.*] item read, with a new change number from its
    mailbox's counter, and leaves a note alone; the opaque
    PidTagMessageFlags rows (any spelling) go, another stored property stays; downgrade is a no-op
    on the data."""
    db_path = tmp_path / "calendar_read.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _LIST_INDEX_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            columns = [
                c["name"]
                for c in sa.inspect(conn).get_columns("item")
                if not c["nullable"] and c["default"] is None and not c.get("autoincrement")
            ]
            mailbox_columns = [
                c["name"]
                for c in sa.inspect(conn).get_columns("mailbox")
                if not c["nullable"] and c["default"] is None and not c.get("autoincrement")
            ]
            mailbox: dict[str, object] = dict.fromkeys(mailbox_columns, "x")
            mailbox.update(id=1, next_change_number=100)
            conn.execute(
                sa.text(
                    f"INSERT INTO mailbox ({', '.join(mailbox)}) "
                    f"VALUES ({', '.join(':' + name for name in mailbox)})"
                ),
                mailbox,
            )
            classes = {
                1: "IPM.Appointment",
                2: "IPM.Appointment.Occurrence",
                3: "IPM.Note",
                4: "IPM.Schedule.Meeting.Canceled",
            }
            for item_id, message_class in classes.items():
                values: dict[str, object] = dict.fromkeys(columns, 1)
                values.update(
                    id=item_id,
                    mid=item_id,
                    message_class=message_class,
                    is_read=0,
                    subject="s",
                    is_associated=0,
                    mailbox_id=1,
                    change_number=7,
                )
                conn.execute(
                    sa.text(
                        f"INSERT INTO item ({', '.join(values)}) "
                        f"VALUES ({', '.join(':' + name for name in values)})"
                    ),
                    values,
                )
            for key in (
                "ews:xprop:||0x0e07||",
                "ews:xprop:||0xE07||",
                "ews:xprop:||3591||",
                "ews:xprop:||0x1090||",
            ):
                conn.execute(
                    sa.text(
                        "INSERT INTO item_property (item_id, prop_key, prop_type, value_text) "
                        "VALUES (1, :key, 31, '0')"
                    ),
                    {"key": key},
                )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            read = {r[0]: r[1] for r in conn.execute(sa.text("SELECT id, is_read FROM item"))}
            numbers = {
                r[0]: r[1] for r in conn.execute(sa.text("SELECT id, change_number FROM item"))
            }
            next_number = conn.execute(
                sa.text("SELECT next_change_number FROM mailbox WHERE id = 1")
            ).scalar()
            keys = [r[0] for r in conn.execute(sa.text("SELECT prop_key FROM item_property"))]
        assert read == {1: 1, 2: 1, 3: 0, 4: 0}
        # the items made read take new numbers from the mailbox's counter (a client resyncs them);
        # the others keep theirs
        assert numbers == {1: 100, 2: 101, 3: 7, 4: 7}
        assert next_number == 102
        assert keys == ["ews:xprop:||0x1090||"]

        command.downgrade(cfg, _LIST_INDEX_REV)
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT is_read FROM item WHERE id = 1")).scalar() == 1
    finally:
        engine.dispose()


def _seed_item_rows(
    conn: sa.Connection,
    mailboxes: dict[int, int],
    items: list[tuple[int, int, str, int, int]],
    props: list[tuple[int, str, str | None]],
) -> None:
    """Insert mailboxes (id -> next_change_number), items ``(id, mailbox, class, is_read, cn)`` and
    item_property rows ``(item id, key, value)`` into a database at the list-index revision."""
    columns = [
        c["name"]
        for c in sa.inspect(conn).get_columns("item")
        if not c["nullable"] and c["default"] is None and not c.get("autoincrement")
    ]
    mailbox_columns = [
        c["name"]
        for c in sa.inspect(conn).get_columns("mailbox")
        if not c["nullable"] and c["default"] is None and not c.get("autoincrement")
    ]
    for mailbox_id, counter in mailboxes.items():
        mailbox: dict[str, object] = dict.fromkeys(mailbox_columns, "x")
        mailbox.update(id=mailbox_id, next_change_number=counter, owner_user_id=f"u{mailbox_id}")
        conn.execute(
            sa.text(
                f"INSERT INTO mailbox ({', '.join(mailbox)}) "
                f"VALUES ({', '.join(':' + name for name in mailbox)})"
            ),
            mailbox,
        )
    rows = []
    for item_id, mailbox_id, message_class, is_read, cn in items:
        values: dict[str, object] = dict.fromkeys(columns, 1)
        values.update(
            id=item_id,
            mid=item_id,
            message_class=message_class,
            is_read=is_read,
            subject="s",
            is_associated=0,
            mailbox_id=mailbox_id,
            change_number=cn,
        )
        rows.append(values)
    if rows:
        conn.execute(
            sa.text(
                f"INSERT INTO item ({', '.join(rows[0])}) "
                f"VALUES ({', '.join(':' + name for name in rows[0])})"
            ),
            rows,
        )
    for item_id, key, value in props:
        conn.execute(
            sa.text(
                "INSERT INTO item_property (item_id, prop_key, prop_type, value_text) "
                "VALUES (:i, :k, 31, :v)"
            ),
            {"i": item_id, "k": key, "v": value},
        )


def test_calendar_read_migration_numbers_every_mailbox_from_its_own_counter_and_reads_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several mailboxes: each one's unread appointments (any case of the class) and the items
    whose opaque 0x0E07 holds mfRead get counter + 0..n-1 in id order (unique per mailbox, the
    counter moves past every number), whatever the class of the latter; a value that is no
    integer, or has bit 1 clear, leaves the item alone; every spelling of the tag is deleted."""
    db_path = tmp_path / "calendar_read_many.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _LIST_INDEX_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            _seed_item_rows(
                conn,
                {1: 100, 2: 500, 3: 900},
                [
                    (1, 1, "IPM.Appointment", 0, 7),
                    (2, 1, "IPM.Note", 0, 7),  # L3: flags 1 -> read
                    (3, 1, "ipm.appointment.occurrence", 0, 7),  # L5: lower-case class
                    (4, 1, "IPM.Appointment", 1, 7),  # already read: untouched
                    (5, 2, "IPM.Note", 0, 7),  # L3: hex 0x9 -> read
                    (6, 2, "IPM.Note", 0, 7),  # even: unread stays
                    (7, 2, "IPM.Contact", 0, 7),  # L3: padded hex, upper case -> read
                    (8, 2, "IPM.Note", 0, 7),  # not an integer: unread stays
                    (9, 2, "IPM.Appointment", 0, 7),
                    (10, 3, "IPM.Note", 0, 7),  # no 0x0E07: untouched, mailbox 3 untouched
                    (11, 2, "IPM.Note", 0, 7),  # a named property that merely ends in e07
                    (12, 2, "IPM.Note", 0, 7),  # decimal with a leading zero, odd -> read
                ],
                [
                    (2, "ews:xprop:||0xe07||", "1"),
                    (5, "ews:xprop:||0x00000E07||", "0x9"),
                    (6, "ews:xprop:||3591||", "8"),
                    (7, "ews:xprop:||0X0e07||", "0x000F"),
                    (8, "ews:xprop:||0xe07||", "1.0"),
                    (11, "ews:xprop:||0xe07||x||", "1"),
                    (12, "ews:xprop:||03591||", " 05 "),
                    (1, "ews:xprop:||0x1090||", "1"),
                ],
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = {
                r[0]: (r[1], r[2], r[3], r[4])
                for r in conn.execute(
                    sa.text("SELECT id, mailbox_id, is_read, change_number, 0 FROM item")
                )
            }
            counters = {
                r[0]: r[1]
                for r in conn.execute(sa.text("SELECT id, next_change_number FROM mailbox"))
            }
            keys = sorted(r[0] for r in conn.execute(sa.text("SELECT prop_key FROM item_property")))
        read = {i: v[1] for i, v in rows.items()}
        assert [i for i, r in read.items() if r] == [1, 2, 3, 4, 5, 7, 9, 12]
        # mailbox 1: rows 1, 2, 3 in id order from 100; mailbox 2: 5, 7, 9, 12 from 500
        assert {i: rows[i][2] for i in (1, 2, 3)} == {1: 100, 2: 101, 3: 102}
        assert {i: rows[i][2] for i in (5, 7, 9, 12)} == {5: 500, 7: 501, 9: 502, 12: 503}
        untouched = (4, 6, 8, 10, 11)
        assert all(rows[i][2] == 7 for i in untouched)
        assert counters == {1: 103, 2: 504, 3: 900}
        # the row a client stored for another tag stays; the named property ending in e07 stays
        assert keys == ["ews:xprop:||0x1090||", "ews:xprop:||0xe07||x||"]
    finally:
        engine.dispose()


def test_calendar_read_migration_emits_plain_sql_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--sql`` mode emits the numbering pass (a window function and a temporary table) without
    opening a connection."""
    cfg = _alembic_config(tmp_path / "offline_read.db", monkeypatch)
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{_LIST_INDEX_REV}:{_CALENDAR_READ_REV}", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "ROW_NUMBER() OVER (PARTITION BY item.mailbox_id ORDER BY item.id)" in sql
    assert "CREATE TEMPORARY TABLE" in sql and "DELETE FROM item_property" in sql
    assert not (tmp_path / "offline_read.db").exists()


def test_content_change_number_migration_adds_one_nullable_column_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading adds ``item.content_change_number`` and touches no row (every row reads NULL,
    "a content change"); the SQL is a bare ADD COLUMN (no UPDATE); downgrade drops it."""
    db_path = tmp_path / "content_cn.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _CALENDAR_READ_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        assert "content_change_number" not in {
            c["name"] for c in sa.inspect(engine).get_columns("item")
        }
        command.upgrade(cfg, "head")
        columns = {c["name"]: c for c in sa.inspect(engine).get_columns("item")}
        assert columns["content_change_number"]["nullable"] is True
        command.downgrade(cfg, _CALENDAR_READ_REV)
        assert "content_change_number" not in {
            c["name"] for c in sa.inspect(engine).get_columns("item")
        }
    finally:
        engine.dispose()
    offline = _alembic_config(tmp_path / "content_cn_offline.db", monkeypatch)
    offline.output_buffer = io.StringIO()
    command.upgrade(offline, f"{_CALENDAR_READ_REV}:{_CONTENT_CN_REV}", sql=True)
    sql = offline.output_buffer.getvalue()
    assert "ALTER TABLE item ADD COLUMN content_change_number BIGINT" in sql
    assert "UPDATE item" not in sql


def test_read_toggle_change_number_migration_adds_one_nullable_column_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading adds ``item.read_toggle_change_number`` and touches no row (no backfill: NULL
    reads as "a content change"); the offline SQL is a bare ADD COLUMN; downgrade drops it."""
    db_path = tmp_path / "read_toggle.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _CONTENT_CN_REV)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        assert "read_toggle_change_number" not in {
            c["name"] for c in sa.inspect(engine).get_columns("item")
        }
        command.upgrade(cfg, "head")
        columns = {c["name"]: c for c in sa.inspect(engine).get_columns("item")}
        assert columns["read_toggle_change_number"]["nullable"] is True
        command.downgrade(cfg, _CONTENT_CN_REV)
        names = {c["name"] for c in sa.inspect(engine).get_columns("item")}
        assert "read_toggle_change_number" not in names
        assert "content_change_number" in names
    finally:
        engine.dispose()
    offline = _alembic_config(tmp_path / "read_toggle_offline.db", monkeypatch)
    offline.output_buffer = io.StringIO()
    command.upgrade(offline, f"{_CONTENT_CN_REV}:{_READ_TOGGLE_REV}", sql=True)
    sql = offline.output_buffer.getvalue()
    assert "ALTER TABLE item ADD COLUMN read_toggle_change_number BIGINT" in sql
    assert "UPDATE item" not in sql
