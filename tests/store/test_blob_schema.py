"""The blob store, schema: migration M1 and the triggers that count.

The blob store stores every message body and every attachment's
content once: ``blob`` (SHA-256, size, how many rows refer to it) and ``blob_data`` (the bytes),
and references from ``item``, ``attachment`` and ``outbound_message``. This item is the schema and
the counting; nothing writes the store yet (the accessor and the shared writers come later), and
no recorded digest moves.

* **M1** (``migrations/versions/2cff3f343a9d_add_blob_store.py``) is additive and compatible with
  the previous release: seven ``ADD COLUMN`` by plain SQL, pinned here as
  ``compose_spec``'s was; the downgrade round trip works; the previous release's own tables work
  against the migrated file.
* **The triggers** exist twice, as ``after_create`` DDL on the tables and in M1, from one
  definition (``store/blobtriggers.py``): ``create_all`` and ``upgrade head`` build the same tables,
  columns, indexes and triggers, compared in ``sqlite_master`` because ``autogenerate`` does not see
  triggers. Their text is pinned: it is what M1 creates on the live database.
* **The counting**: each trigger, on each table; the foreign key that refuses a premature delete;
  the write-once triggers; ``foreign_keys`` on every connection the application opens.

The Hypothesis state machine that drives the triggers is ``test_refcount_machine.py``;
the module that writes and reads the store is tested in ``test_blobstore_check.py``.
"""

from __future__ import annotations

import ast
import io
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import delete, event, func, insert, inspect, select, text, update
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import pyexchangeserver
from blob_schema_support import (
    Db,
    World,
    add_attachment,
    add_item,
    add_outbound,
    insert_id,
    make_db,
    refs,
    seed_world,
)
from pyexchangeserver.store import (
    Attachment,
    Item,
    OutboundMessage,
    create_db_engine,
    create_read_only_engine,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.accessor import MessageBytes
from pyexchangeserver.store.blobtriggers import TRIGGERS
from pyexchangeserver.store.models import Base, Blob, BlobData

_ROOT = Path(__file__).resolve().parents[2]
#: The revision before M1 (``outbound_message.compose_spec``) and M1.
COMPOSE_SPEC_REV = "b68654b2bed6"
BLOB_STORE_REV = "2cff3f343a9d"


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlembicConfig:
    # env.py reads the URL from Config.from_env(): point the whole app at a temporary database.
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def _squash(sql: str) -> str:
    return " ".join(sql.split())


# --------------------------------------------------------------------------- #
# M1
# --------------------------------------------------------------------------- #

#: The SQL M1 adds columns with. No default, so SQLite rewrites nothing; the ``*_id`` columns carry
#: their foreign key in the ``ADD COLUMN`` itself (a batch operation would copy the table).
ADD_COLUMNS = (
    "ALTER TABLE item ADD COLUMN mime_head BLOB",
    "ALTER TABLE item ADD COLUMN mime_body_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE item ADD COLUMN mime_len BIGINT",
    "ALTER TABLE attachment ADD COLUMN blob_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE outbound_message ADD COLUMN mime_head BLOB",
    "ALTER TABLE outbound_message ADD COLUMN body_id INTEGER REFERENCES blob (id)",
    "ALTER TABLE outbound_message ADD COLUMN mime_len BIGINT",
)

#: (``garbage_since`` was added to ``blob`` before M1 was ever run on a live database: the
#: time the count last reached zero, for the monitor. It has a default, so every INSERT in the tests
#: that names its columns is as it was.)
CREATE_TABLES = (
    "CREATE TABLE blob ( id INTEGER NOT NULL, sha256 BLOB NOT NULL, size BIGINT NOT NULL, "
    "refs INTEGER DEFAULT 0 NOT NULL, "
    "garbage_since BIGINT DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)) NOT NULL, "
    "PRIMARY KEY (id), CONSTRAINT ck_blob_refs CHECK (refs >= 0), "
    "CONSTRAINT ck_blob_sha CHECK (length(sha256) = 32), "
    "CONSTRAINT uq_blob_sha256 UNIQUE (sha256) )",
    "CREATE TABLE blob_data ( blob_id INTEGER NOT NULL, data BLOB NOT NULL, "
    "PRIMARY KEY (blob_id), FOREIGN KEY(blob_id) REFERENCES blob (id) )",
)

CREATE_INDEXES = (
    "CREATE INDEX ix_blob_garbage ON blob (id) WHERE refs = 0",
    "CREATE INDEX ix_item_mime_body ON item (mime_body_id) WHERE mime_body_id IS NOT NULL",
    "CREATE INDEX ix_attachment_blob ON attachment (blob_id) WHERE blob_id IS NOT NULL",
    "CREATE INDEX ix_outbound_body ON outbound_message (body_id) WHERE body_id IS NOT NULL",
)

#: The twelve triggers, as M1 creates them and as ``create_all`` does. **Pinned**: this text is on
#: the live database once M1 has run, and ``blobtriggers.py`` is never edited in place. (The
#: twelfth, ``blob_garbage_since``, was added before M1 was first run.)
TRIGGER_SQL = {
    "item_ref_ins": (
        "CREATE TRIGGER item_ref_ins AFTER INSERT ON item WHEN NEW.mime_body_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.mime_body_id; END"
    ),
    "item_ref_upd": (
        "CREATE TRIGGER item_ref_upd AFTER UPDATE OF mime_body_id ON item "
        "WHEN OLD.mime_body_id IS NOT NEW.mime_body_id "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.mime_body_id; "
        "UPDATE blob SET refs = refs - 1 WHERE id = OLD.mime_body_id; END"
    ),
    "item_ref_del": (
        "CREATE TRIGGER item_ref_del AFTER DELETE ON item WHEN OLD.mime_body_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs - 1 WHERE id = OLD.mime_body_id; END"
    ),
    "attachment_ref_ins": (
        "CREATE TRIGGER attachment_ref_ins AFTER INSERT ON attachment "
        "WHEN NEW.blob_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.blob_id; END"
    ),
    "attachment_ref_upd": (
        "CREATE TRIGGER attachment_ref_upd AFTER UPDATE OF blob_id ON attachment "
        "WHEN OLD.blob_id IS NOT NEW.blob_id "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.blob_id; "
        "UPDATE blob SET refs = refs - 1 WHERE id = OLD.blob_id; END"
    ),
    "attachment_ref_del": (
        "CREATE TRIGGER attachment_ref_del AFTER DELETE ON attachment "
        "WHEN OLD.blob_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs - 1 WHERE id = OLD.blob_id; END"
    ),
    "outbound_message_ref_ins": (
        "CREATE TRIGGER outbound_message_ref_ins AFTER INSERT ON outbound_message "
        "WHEN NEW.body_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.body_id; END"
    ),
    "outbound_message_ref_upd": (
        "CREATE TRIGGER outbound_message_ref_upd AFTER UPDATE OF body_id ON outbound_message "
        "WHEN OLD.body_id IS NOT NEW.body_id "
        "BEGIN UPDATE blob SET refs = refs + 1 WHERE id = NEW.body_id; "
        "UPDATE blob SET refs = refs - 1 WHERE id = OLD.body_id; END"
    ),
    "outbound_message_ref_del": (
        "CREATE TRIGGER outbound_message_ref_del AFTER DELETE ON outbound_message "
        "WHEN OLD.body_id IS NOT NULL "
        "BEGIN UPDATE blob SET refs = refs - 1 WHERE id = OLD.body_id; END"
    ),
    "blob_data_write_once": (
        "CREATE TRIGGER blob_data_write_once BEFORE UPDATE ON blob_data "
        "BEGIN SELECT RAISE(ABORT, 'blob_data is write-once'); END"
    ),
    "blob_identity": (
        "CREATE TRIGGER blob_identity BEFORE UPDATE OF sha256, size ON blob "
        "BEGIN SELECT RAISE(ABORT, 'a blob keeps its hash and size'); END"
    ),
    "blob_garbage_since": (
        "CREATE TRIGGER blob_garbage_since AFTER UPDATE OF refs ON blob "
        "WHEN NEW.refs = 0 AND OLD.refs > 0 "
        "BEGIN UPDATE blob SET garbage_since = CAST(strftime('%s', 'now') AS INTEGER) "
        "WHERE id = NEW.id; END"
    ),
}


def test_m1_chains_off_the_compose_spec_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One revision, chained directly off the head before this item
    (``tests/store/test_migrations.py``
    pins which revision is the head)."""
    script = ScriptDirectory.from_config(_alembic_config(tmp_path / "head.db", monkeypatch))
    assert script.get_revision(BLOB_STORE_REV).down_revision == COMPOSE_SPEC_REV
    assert BLOB_STORE_REV in {r.revision for r in script.walk_revisions()}


def test_m1_adds_the_columns_by_plain_sql_and_copies_no_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pyx-deploy`` migrates while the previous release still serves, and ``item`` holds every
    message: the revision must be seven ``ALTER TABLE ... ADD COLUMN`` and the new objects, and no
    copy of a table through a temporary one. The SQL Alembic emits for it is what is pinned."""
    cfg = _alembic_config(tmp_path / "offline.db", monkeypatch)
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{COMPOSE_SPEC_REV}:{BLOB_STORE_REV}", sql=True)
    sql = _squash(cfg.output_buffer.getvalue())

    def pinned(statements: tuple[str, ...] | list[str]) -> list[str]:
        return [f"{statement};" for statement in statements]

    assert re.findall(r"ALTER TABLE \w+ [^;]*;", sql) == pinned(ADD_COLUMNS)
    assert re.findall(r"CREATE TABLE [^;]*;", sql) == pinned(CREATE_TABLES)
    assert re.findall(r"CREATE INDEX [^;]*;", sql) == pinned(CREATE_INDEXES)
    assert re.findall(r"CREATE TRIGGER [^;]*; (?:UPDATE [^;]*; )?END;", sql) == pinned(
        list(TRIGGER_SQL.values())
    )
    assert "DROP TABLE" not in sql and "_alembic_tmp" not in sql and "RENAME" not in sql
    assert "INSERT INTO" not in sql.replace("INSERT INTO alembic_version", "")
    assert f"UPDATE alembic_version SET version_num='{BLOB_STORE_REV}'" in sql


def test_the_triggers_are_the_text_that_was_pinned() -> None:
    """The definition M1 and ``create_all`` share is this text, twelve statements, in this order."""
    assert [t.name for t in TRIGGERS] == list(TRIGGER_SQL)
    assert {t.name: t.sql for t in TRIGGERS} == TRIGGER_SQL
    assert [t.table for t in TRIGGERS] == (
        ["item"] * 3 + ["attachment"] * 3 + ["outbound_message"] * 3 + ["blob_data", "blob", "blob"]
    )


def test_the_downgrade_names_the_same_triggers_and_imports_nothing_of_the_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``downgrade`` runs from a scratch worktree against whatever release is installed (after a
    rollback, the one before this item, which has no ``blobtriggers``): it drops the triggers by the
    names it carries, and only ``upgrade`` imports the definitions."""
    script = ScriptDirectory.from_config(_alembic_config(tmp_path / "x.db", monkeypatch))
    module = script.get_revision(BLOB_STORE_REV).module
    assert tuple(module._TRIGGER_NAMES) == tuple(TRIGGER_SQL)

    source = (_ROOT / "migrations" / "versions" / f"{BLOB_STORE_REV}_add_blob_store.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom) and "pyexchangeserver" in ast.unparse(node)
    ]
    (upgrade,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade"]
    assert len(imports) == 1 and imports[0] in list(ast.walk(upgrade))


# ---------------------------------------------------------------- the data survives the round trip


def _fill(con: sqlite3.Connection, table: str, **given: Any) -> int:
    """INSERT a row of ``table`` with every NOT NULL column that has no default filled with a
    placeholder of its declared type, and the columns in ``given`` as given. Its rowid."""
    values: dict[str, Any] = {}
    for _cid, name, declared, not_null, default, pk in con.execute(f"PRAGMA table_info({table})"):
        if name in given:
            values[name] = given[name]
        elif not_null and default is None and not pk:
            kind = declared.upper()
            if "INT" in kind or "BOOL" in kind:
                values[name] = 1
            elif "BLOB" in kind:
                values[name] = b""
            elif "DATE" in kind:
                values[name] = "2026-10-30 00:00:00"
            else:
                values[name] = "x"
    names = ", ".join(values)
    marks = ", ".join("?" * len(values))
    con.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", list(values.values()))
    return int(con.execute("SELECT last_insert_rowid()").fetchone()[0])


def _legacy_rows(path: Path) -> list[tuple[Any, ...]]:
    """The old columns of the rows the previous release wrote, as they are."""
    with closing(sqlite3.connect(path)) as con:
        return [
            *con.execute("SELECT id, subject, size, mime_blob FROM item ORDER BY id"),
            *con.execute("SELECT id, name, size, content FROM attachment ORDER BY id"),
            *con.execute(
                "SELECT id, envelope_from, state, compose_spec, mime_blob "
                "FROM outbound_message ORDER BY id"
            ),
        ]


def test_the_migration_leaves_every_row_as_it_was_and_the_downgrade_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrade, downgrade, upgrade, on a database that holds what the previous release wrote: the
    old columns of every row are untouched, the seven new ones are NULL, the store is empty and its
    triggers do nothing for such rows; the downgrade takes the new objects away and leaves the rows
    (and the next upgrade finds a clean file)."""
    db_path = tmp_path / "rows.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, COMPOSE_SPEC_REV)
    with closing(sqlite3.connect(db_path, isolation_level=None)) as con:
        item = _fill(con, "item", mid=1, subject="old", size=7, mime_blob=b"From: a@b\r\n\r\nall")
        _fill(con, "item", mid=2, subject="a contact", size=0)  # no MIME at all
        _fill(con, "attachment", item_id=item, name="f.bin", size=10, content=b"file bytes")
        _fill(con, "outbound_message", state="queued", mime_blob=b"queued")
        _fill(con, "outbound_message", state="sent", mime_blob=b"")
    before = _legacy_rows(db_path)
    assert len(before) == 5

    command.upgrade(cfg, "head")
    assert _legacy_rows(db_path) == before
    with closing(sqlite3.connect(db_path)) as con:
        for table, columns in (
            ("item", ("mime_head", "mime_body_id", "mime_len")),
            ("attachment", ("blob_id",)),
            ("outbound_message", ("mime_head", "body_id", "mime_len")),
        ):
            for column in columns:
                found = con.execute(f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL")
                assert found.fetchone() == (0,), (table, column)
        assert con.execute("SELECT count(*) FROM blob").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM blob_data").fetchone() == (0,)

    command.downgrade(cfg, COMPOSE_SPEC_REV)
    assert _legacy_rows(db_path) == before
    # the schema is the one a fresh upgrade to the previous revision makes: the same tables,
    # columns, keys and indexes (the three tables were copied by the downgrade), and no trigger
    fresh = tmp_path / "fresh.db"
    command.upgrade(_alembic_config(fresh, monkeypatch), COMPOSE_SPEC_REV)
    assert _shape(db_path) == _shape(fresh)
    assert not {t.name for t in TRIGGERS} & {name for kind, name in _shape(db_path)["sql"]}

    cfg = _alembic_config(db_path, monkeypatch)  # (env.py reads the URL from the environment)
    command.upgrade(cfg, "head")
    assert _legacy_rows(db_path) == before
    assert _shape(db_path)["objects"] != _shape(fresh)["objects"]  # (it is at head again)


# ----------------------------------------------- the previous release against the migrated file


def test_the_previous_release_works_on_the_migrated_file_and_its_deletes_keep_the_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed deploy or a rollback runs the release before this item on a database that has M1.
    Its tables are the file at the previous revision, reflected; its reads and writes (which name
    the columns they know) work on the migrated file, the triggers do nothing for the rows it
    writes, and when it deletes a row in the new form -- which only the next release writes -- the
    triggers drop the reference, because the count is kept by the file and not by either release.
    A row in the new form is, to it, a row with no MIME."""
    old_path = tmp_path / "old.db"
    command.upgrade(_alembic_config(old_path, monkeypatch), COMPOSE_SPEC_REV)
    old_engine = sa.create_engine(f"sqlite+pysqlite:///{old_path}")
    old = sa.MetaData()
    old.reflect(bind=old_engine)
    old_engine.dispose()
    old_item, old_attachment, old_outbound = (
        old.tables[n] for n in ("item", "attachment", "outbound_message")
    )
    assert "mime_head" not in old_item.c and "blob_id" not in old_attachment.c

    new_path = tmp_path / "migrated.db"
    command.upgrade(_alembic_config(new_path, monkeypatch), "head")
    engine = create_db_engine(f"sqlite+pysqlite:///{new_path}")
    try:
        with session_scope(sessionmaker(bind=engine, expire_on_commit=False)) as session:
            world = seed_world(session)
            item_id = insert_id(
                session,
                old_item,
                mailbox_id=world.mailbox_id,
                folder_id=world.folder_id,
                mid=1,
                message_class="IPM.Note",
                added_to_folder_cn=1,
                change_number=1,
                subject="written by the previous release",
                is_read=False,
                is_associated=False,
                size=3,
                created_at=func.now(),
                updated_at=func.now(),
                mime_blob=b"old form",
            )
            session.execute(
                insert(old_attachment).values(
                    item_id=item_id,
                    attach_number=1,
                    method=1,
                    name="f",
                    content_type="x/y",
                    is_inline=False,
                    size=4,
                    content=b"file",
                )
            )
            session.execute(
                insert(old_outbound).values(
                    envelope_from="a@b",
                    envelope_to="[]",
                    state="queued",
                    attempts=0,
                    created_at=func.now(),
                    mime_blob=b"queued",
                )
            )
            session.execute(update(old_item).where(old_item.c.id == item_id).values(is_read=True))
            stored = select(old_item.c.mime_blob).where(old_item.c.id == item_id)
            assert session.execute(stored).scalar_one() == b"old form"
            assert refs(session) == {}  # nothing of the store is touched

            # a row in the new form, as the release after this item writes it
            blob = _blob(session, 1)
            new_form = add_item(session, world, mime_head=b"", mime_body_id=blob, mime_len=1)
            add_attachment(session, new_form, blob_id=blob)
            add_outbound(session, mime_head=b"", body_id=blob, mime_len=1)
            assert refs(session) == {blob: 3}
            # ... which the previous release reads as having no MIME ...
            unread = select(old_item.c.mime_blob).where(old_item.c.id == new_form)
            assert session.execute(unread).scalar_one() is None
            # ... and deletes by the SQL it knows
            session.execute(delete(old_outbound).where(old_outbound.c.mime_blob == b""))
            session.execute(delete(old_attachment).where(old_attachment.c.item_id == new_form))
            session.execute(delete(old_item).where(old_item.c.id == new_form))
            assert refs(session) == {blob: 0}
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# create_all and upgrade head build the same store
# --------------------------------------------------------------------------- #


def _shape(path: Path) -> dict[str, Any]:
    """What a database is made of, comparable across the two ways of making one: every table's
    columns (name, declared type, NOT NULL, default, primary key) and foreign keys, and the SQL of
    every index and trigger. (``sqlite_master.sql`` of a table is not compared: ``ADD COLUMN``
    puts a column's foreign key inline, ``CREATE TABLE`` after the columns.)"""
    with closing(sqlite3.connect(path)) as con:
        rows = con.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY type, name"
        ).fetchall()
        tables = [name for kind, name, _t, _s in rows if kind == "table"]
        return {
            "objects": [(kind, name, tbl) for kind, name, tbl, _s in rows],
            "sql": {
                (kind, name): _squash(sql or "")
                for kind, name, _t, sql in rows
                if kind in ("index", "trigger")
            },
            "columns": {
                t: sorted(
                    (c[1], c[2], c[3], c[4], c[5]) for c in con.execute(f"PRAGMA table_info({t})")
                )
                for t in tables
            },
            "foreign_keys": {
                t: sorted(
                    (fk[2], fk[3], fk[4], fk[5], fk[6])
                    for fk in con.execute(f"PRAGMA foreign_key_list({t})")
                )
                for t in tables
            },
        }


def test_create_all_and_upgrade_head_build_the_same_tables_columns_indexes_and_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``autogenerate`` finds no difference in tables and indexes (``test_migrations.py``) but does
    not see triggers, so a database made by ``init_schema`` (a new installation) and one made by
    ``alembic upgrade head`` (the live one) are compared in ``sqlite_master``: the same objects,
    the same columns, the same foreign keys, the same SQL for every index and every trigger."""
    created = make_db(tmp_path, "created.db")
    created.engine.dispose()
    migrated_path = tmp_path / "migrated.db"
    command.upgrade(_alembic_config(migrated_path, monkeypatch), "head")

    a, b = _shape(created.path), _shape(migrated_path)
    assert a["objects"] == b["objects"]
    assert a["sql"] == b["sql"]
    # (the columns and keys of the tables this item touched: the others carry the server defaults
    # that earlier revisions gave them and ``create_all`` does not, which is not this item's)
    for table in ("blob", "blob_data", "item", "attachment", "outbound_message"):
        assert a["columns"][table] == b["columns"][table], table
        assert a["foreign_keys"][table] == b["foreign_keys"][table], table

    triggers = {name: sql for (kind, name), sql in a["sql"].items() if kind == "trigger"}
    assert triggers == {name: _squash(sql) for name, sql in TRIGGER_SQL.items()}
    indexes = {sql for (kind, _n), sql in a["sql"].items() if kind == "index"}
    assert set(CREATE_INDEXES) <= indexes
    assert {fk[0] for fk in a["foreign_keys"]["item"]} >= {"blob"}


def test_init_schema_creates_nothing_twice_and_leaves_a_migrated_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's start-up runs ``create_all`` on a database that has its tables (every start
    after the first, and the first after M1): the triggers belong to their tables' creation, so it
    creates none and fails on none."""
    migrated_path = tmp_path / "migrated.db"
    command.upgrade(_alembic_config(migrated_path, monkeypatch), "head")
    before = _shape(migrated_path)
    engine = create_db_engine(f"sqlite+pysqlite:///{migrated_path}")
    try:
        init_schema(engine)
        init_schema(engine)
    finally:
        engine.dispose()
    assert _shape(migrated_path) == before

    created = make_db(tmp_path, "created.db")
    shape = _shape(created.path)
    init_schema(created.engine)
    created.engine.dispose()
    assert _shape(created.path) == shape


# --------------------------------------------------------------------------- #
# The mapping
# --------------------------------------------------------------------------- #


def test_the_new_columns_are_mapped_and_the_old_ones_are_mapped_under_legacy_names() -> None:
    """The old columns are mapped as ``mime_blob_legacy`` / ``content_legacy`` since the accessor
    (their names in the database are as ever), deferred, and ``mime_blob`` and
    ``content`` are the accessor's, no column attribute; the new ones are mapped (nullable, the
    references foreign keys to ``blob.id``)."""
    legacy = (
        (Item, "mime_blob_legacy", "mime_blob", "mime_blob"),
        (Attachment, "content_legacy", "content", "content"),
        (OutboundMessage, "mime_blob_legacy", "mime_blob", "mime_blob"),
    )
    for model, name, column, accessor in legacy:
        attr = inspect(model).column_attrs[name]
        assert attr.deferred and attr.columns[0].name == column
        assert accessor not in inspect(model).column_attrs
        assert isinstance(getattr(model, accessor), MessageBytes)
    expected = {
        Item: {"mime_head": "BLOB", "mime_body_id": "INTEGER", "mime_len": "BIGINT"},
        Attachment: {"blob_id": "INTEGER"},
        OutboundMessage: {"mime_head": "BLOB", "body_id": "INTEGER", "mime_len": "BIGINT"},
    }
    for model, columns in expected.items():
        for name, declared in columns.items():
            column = model.__table__.c[name]
            assert column.nullable and column.default is None and column.server_default is None
            assert str(column.type.compile(dialect=sqlite.dialect())) == declared
            if name.endswith("_id"):
                assert {fk.target_fullname for fk in column.foreign_keys} == {"blob.id"}
    for model in (Item, OutboundMessage):
        assert inspect(model).column_attrs["mime_head"].deferred


def test_the_store_has_no_relationship_that_loads_bytes_and_a_load_selects_none() -> None:
    assert not inspect(Blob).relationships and not inspect(BlobData).relationships
    assert inspect(BlobData).column_attrs["data"].deferred
    # and loading a message selects neither its header block nor its bytes by the way
    statements: list[str] = []
    engine = create_db_engine("sqlite+pysqlite://")
    init_schema(engine)

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_rest):  # noqa: ANN001, ANN202
        statements.append(statement)

    with Session(engine) as session:
        for model in (Item, Attachment, OutboundMessage):
            session.execute(select(model)).all()
    engine.dispose()
    words = set(re.findall(r"\w+", " ".join(s for s in statements if s.startswith("SELECT"))))
    assert not {"mime_head", "mime_blob", "content"} & words
    assert {"mime_body_id", "mime_len", "blob_id", "body_id"} <= words


# --------------------------------------------------------------------------- #
# The counting: each trigger, on each table
# --------------------------------------------------------------------------- #


def _blob(session: Session, label: int) -> int:
    """A blob row of its own (the 32 bytes of its hash are made of ``label``), and its one byte;
    its id. (Written by SQL here: the module that writes blobs is tested in its own file.)"""
    blob_id = insert_id(session, Blob, sha256=bytes([label]) * 32, size=1, refs=0)
    session.execute(insert(BlobData).values(blob_id=blob_id, data=bytes([label])))
    return blob_id


class Holder:
    """One of the three tables that refer to a blob, as the tests below drive it."""

    def __init__(self, table: str, column: str, make: Callable[[Session, World, int | None], int]):
        self.table, self.column, self.make = table, column, make

    def __repr__(self) -> str:
        return f"{self.table}.{self.column}"

    def new(self, session: Session, world: World, blob_id: int | None) -> int:
        return self.make(session, world, blob_id)

    def point(self, session: Session, row_id: int, blob_id: int | None) -> None:
        session.execute(
            text(f"UPDATE {self.table} SET {self.column} = :b WHERE id = :i"),
            {"b": blob_id, "i": row_id},
        )

    def touch(self, session: Session, row_id: int, *, same_reference: bool) -> None:
        """An UPDATE that leaves the reference where it is: of another column, and (with
        ``same_reference``) naming the reference column as well."""
        other = {"item": "change_number", "attachment": "size", "outbound_message": "attempts"}[
            self.table
        ]
        also = f", {self.column} = {self.column}" if same_reference else ""
        session.execute(
            text(f"UPDATE {self.table} SET {other} = {other} + 1{also} WHERE id = :i"),
            {"i": row_id},
        )

    def drop(self, session: Session, row_id: int) -> None:
        session.execute(text(f"DELETE FROM {self.table} WHERE id = :i"), {"i": row_id})


def _size_of(session: Session, blob_id: int) -> int:
    """How many bytes the blob holds (one: ``_blob``'s), which is the length of a message that is
    that blob and nothing else."""
    return int(session.execute(select(Blob.size).where(Blob.id == blob_id)).scalar_one())


def _new_item(session: Session, world: World, blob_id: int | None) -> int:
    """An item in a form the application writes: a message that is the blob (the accessor stores a
    message with no blank line as an empty head, the whole of it as the body, and its length), or
    an item with no message at all (a contact, an event: all three columns empty)."""
    if blob_id is None:
        return add_item(session, world)
    return add_item(
        session, world, mime_head=b"", mime_body_id=blob_id, mime_len=_size_of(session, blob_id)
    )


def _new_attachment(session: Session, world: World, blob_id: int | None) -> int:
    return add_attachment(session, add_item(session, world), blob_id=blob_id)


def _new_outbound(session: Session, world: World, blob_id: int | None) -> int:
    """A queued row in a form the application writes: a message that is the blob (as for an item),
    or a row that holds no message, as the relay leaves one it has settled (an empty head, no body,
    length 0)."""
    if blob_id is None:
        return add_outbound(session, mime_head=b"", mime_len=0)
    return add_outbound(
        session, mime_head=b"", body_id=blob_id, mime_len=_size_of(session, blob_id)
    )


HOLDERS = [
    Holder("item", "mime_body_id", _new_item),
    Holder("attachment", "blob_id", _new_attachment),
    Holder("outbound_message", "body_id", _new_outbound),
]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    made = make_db(tmp_path)
    yield made
    made.engine.dispose()


@pytest.fixture
def session(db: Db) -> Iterator[Session]:
    with session_scope(db.factory) as s:
        yield s


@pytest.fixture
def world(session: Session) -> World:
    return seed_world(session)


@pytest.mark.parametrize("holder", HOLDERS, ids=repr)
def test_a_new_row_that_refers_to_a_blob_counts_it_and_one_that_does_not_counts_nothing(
    holder: Holder, session: Session, world: World
) -> None:
    one, two = _blob(session, 1), _blob(session, 2)
    holder.new(session, world, one)
    holder.new(session, world, one)
    holder.new(session, world, None)
    holder.new(session, world, two)
    assert refs(session) == {one: 2, two: 1}


@pytest.mark.parametrize("holder", HOLDERS, ids=repr)
def test_pointing_a_row_at_another_blob_moves_the_count_and_to_or_from_none_adds_or_drops_it(
    holder: Holder, session: Session, world: World
) -> None:
    one, two = _blob(session, 1), _blob(session, 2)
    row = holder.new(session, world, one)
    holder.point(session, row, two)
    assert refs(session) == {one: 0, two: 1}
    holder.point(session, row, None)
    assert refs(session) == {one: 0, two: 0}
    holder.point(session, row, one)
    assert refs(session) == {one: 1, two: 0}
    holder.point(session, row, one)  # (to where it already is)
    assert refs(session) == {one: 1, two: 0}


@pytest.mark.parametrize("holder", HOLDERS, ids=repr)
@pytest.mark.parametrize("same_reference", [False, True], ids=["other column", "col = col"])
def test_an_update_that_leaves_the_reference_where_it_is_counts_nothing(
    holder: Holder, same_reference: bool, session: Session, world: World
) -> None:
    """A flag, a read mark, a move -- and ``mime_body_id = mime_body_id``, which an ORM flush can
    emit -- are not a reference taken or dropped."""
    blob = _blob(session, 1)
    row = holder.new(session, world, blob)
    for _ in range(3):
        holder.touch(session, row, same_reference=same_reference)
    assert refs(session) == {blob: 1}


@pytest.mark.parametrize("holder", HOLDERS, ids=repr)
def test_deleting_a_row_drops_its_reference_and_deleting_one_without_drops_none(
    holder: Holder, session: Session, world: World
) -> None:
    blob = _blob(session, 1)
    kept, dropped, bare = (holder.new(session, world, b) for b in (blob, blob, None))
    holder.drop(session, bare)
    assert refs(session) == {blob: 2}
    holder.drop(session, dropped)
    assert refs(session) == {blob: 1}
    holder.drop(session, kept)
    assert refs(session) == {blob: 0}


@pytest.mark.parametrize("holder", HOLDERS, ids=repr)
def test_a_bulk_statement_counts_every_row_it_touches(
    holder: Holder, session: Session, world: World
) -> None:
    one, two = _blob(session, 1), _blob(session, 2)
    rows = [holder.new(session, world, one) for _ in range(25)]
    session.execute(text(f"UPDATE {holder.table} SET {holder.column} = :b"), {"b": two})
    assert refs(session) == {one: 0, two: 25}
    some = ", ".join(map(str, rows[:10]))
    session.execute(text(f"DELETE FROM {holder.table} WHERE id IN ({some})"))
    assert refs(session) == {one: 0, two: 15}
    session.execute(text(f"DELETE FROM {holder.table}"))
    assert refs(session) == {one: 0, two: 0}


def test_the_orm_deletes_a_message_with_its_files_and_the_counts_follow(
    session: Session, world: World
) -> None:
    """Through the unit of work: an ``Item`` with attachments, changed and deleted with its
    cascade."""
    body, file = _blob(session, 1), _blob(session, 2)
    item = Item(
        mailbox_id=world.mailbox_id,
        folder_id=world.folder_id,
        mid=99,
        added_to_folder_cn=1,
        change_number=1,
        mime_head=b"",
        mime_body_id=body,
        mime_len=1,
    )
    item.attachments = [Attachment(attach_number=n, blob_id=file) for n in (1, 2, 3)]
    session.add(item)
    session.flush()
    assert refs(session) == {body: 1, file: 3}
    item.is_read = True  # an UPDATE of another column
    session.flush()
    item.attachments.pop()
    session.flush()
    assert refs(session) == {body: 1, file: 2}
    item.mime_body_id = file
    session.flush()
    assert refs(session) == {body: 0, file: 3}
    session.delete(item)
    session.flush()
    assert refs(session) == {body: 0, file: 0}


@pytest.mark.no_blob_audit(
    reason="INSERT OR REPLACE over a referring row leaks a count on purpose: the one write no "
    "trigger sees"
)
def test_a_replace_over_a_row_is_the_one_write_no_delete_trigger_sees(
    session: Session, world: World
) -> None:
    """SQLite runs the DELETE triggers of rows a conflict clause replaces only with
    ``recursive_triggers`` on. ``INSERT OR REPLACE`` over a referring row therefore leaks a count
    (too high: the safe direction, and the audit reports it). Nothing in the application writes
    these tables that way; this test is the record of why ``blobtriggers.py`` says so."""
    blob = _blob(session, 1)
    row = _new_attachment(session, world, blob)
    item_id = session.scalar(select(Attachment.item_id).where(Attachment.id == row))
    session.execute(
        text(
            "INSERT OR REPLACE INTO attachment (id, item_id, attach_number, method, name, "
            "content_type, is_inline, size, blob_id) VALUES (:i, :it, 1, 1, '', 'x/y', 0, 0, :b)"
        ),
        {"i": row, "it": item_id, "b": blob},
    )
    assert refs(session) == {blob: 2}
    assert session.scalar(select(func.count()).select_from(Attachment)) == 1


# --------------------------------------------------------------------------- #
# The nets under the counts
# --------------------------------------------------------------------------- #


def test_the_foreign_key_refuses_a_premature_delete_and_nothing_is_lost(db: Db) -> None:
    """A count that is too low must not be able to delete a referenced blob: the references are
    foreign keys, and ``foreign_keys`` is on. The delete is an ``IntegrityError`` and the bytes, the
    blob and the references are as they were."""
    with session_scope(db.factory) as session:
        world = seed_world(session)
        blob = _blob(session, 1)
        row = _new_attachment(session, world, blob)
        outbound = _new_outbound(session, world, blob)
    for statements in (
        ("DELETE FROM blob_data WHERE blob_id = :b", "DELETE FROM blob WHERE id = :b"),
        ("DELETE FROM blob WHERE id = :b",),  # (the parent first: its bytes refer to it too)
    ):
        with pytest.raises(IntegrityError, match="FOREIGN KEY"), session_scope(db.factory) as s:
            for statement in statements:
                s.execute(text(statement), {"b": blob})
    with session_scope(db.factory) as session:
        assert refs(session) == {blob: 2}
        assert session.execute(text("SELECT data FROM blob_data")).scalar_one() == b"\x01"
        assert session.scalar(select(Attachment.blob_id).where(Attachment.id == row)) == blob
        held = select(OutboundMessage.body_id).where(OutboundMessage.id == outbound)
        assert session.scalar(held) == blob


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero on purpose, to see the CHECK refuse "
    "the delete of the row"
)
def test_a_count_driven_below_zero_is_refused_and_the_delete_that_would_is_refused_with_it(
    db: Db,
) -> None:
    """``CHECK (refs >= 0)``: a count that is already too low cannot be pushed lower by the delete
    of a row that refers to the blob. The row stays."""
    with session_scope(db.factory) as session:
        world = seed_world(session)
        blob = _blob(session, 1)
        row = _new_attachment(session, world, blob)
        session.execute(text("UPDATE blob SET refs = 0"))  # (the corruption)
    with pytest.raises(IntegrityError, match="CHECK"), session_scope(db.factory) as session:
        session.execute(delete(Attachment).where(Attachment.id == row))
    with session_scope(db.factory) as session:
        assert session.scalar(select(func.count()).select_from(Attachment)) == 1
        with pytest.raises(IntegrityError, match="CHECK"):
            session.execute(text("UPDATE blob SET refs = -1"))


def test_a_blob_can_be_deleted_once_nothing_refers_to_it(db: Db) -> None:
    """The reclaim's path: its bytes, then the blob, when the rows are gone."""
    with session_scope(db.factory) as session:
        world = seed_world(session)
        blob = _blob(session, 1)
        row = _new_attachment(session, world, blob)
        session.execute(delete(Attachment).where(Attachment.id == row))
        assert refs(session) == {blob: 0}
        session.execute(delete(BlobData).where(BlobData.blob_id == blob))
        session.execute(delete(Blob).where(Blob.id == blob))
        assert refs(session) == {}


def test_an_attachment_cannot_refer_to_a_blob_that_does_not_exist(db: Db) -> None:
    with pytest.raises(IntegrityError, match="FOREIGN KEY"), session_scope(db.factory) as session:
        world = seed_world(session)
        add_attachment(session, add_item(session, world), blob_id=999)


def test_the_hash_is_32_bytes_and_unique(db: Db) -> None:
    with session_scope(db.factory) as session:
        _blob(session, 1)
    with pytest.raises(IntegrityError, match="UNIQUE"), session_scope(db.factory) as session:
        session.execute(insert(Blob).values(sha256=bytes([1]) * 32, size=1))
    with pytest.raises(IntegrityError, match="CHECK"), session_scope(db.factory) as session:
        session.execute(insert(Blob).values(sha256=b"short", size=1))


@pytest.mark.no_blob_audit(
    reason="sets the count of a blob nothing refers to to 7, to see it is the one column of a "
    "blob that changes"
)
def test_the_write_once_triggers_refuse_an_update_of_the_bytes_or_of_the_identity(db: Db) -> None:
    with session_scope(db.factory) as session:
        blob = _blob(session, 1)
    for statement, message in (
        ("UPDATE blob_data SET data = x'ff' WHERE blob_id = :b", "write-once"),
        ("UPDATE blob_data SET blob_id = blob_id WHERE blob_id = :b", "write-once"),
        ("UPDATE blob SET sha256 = zeroblob(32) WHERE id = :b", "keeps its hash and size"),
        ("UPDATE blob SET size = 2 WHERE id = :b", "keeps its hash and size"),
        ("UPDATE blob SET size = size WHERE id = :b", "keeps its hash and size"),
    ):
        with pytest.raises(IntegrityError, match=message), session_scope(db.factory) as session:
            session.execute(text(statement), {"b": blob})
    with session_scope(db.factory) as session:
        assert session.execute(text("SELECT data FROM blob_data")).scalar_one() == b"\x01"
        assert session.execute(text("SELECT sha256, size FROM blob")).one() == (bytes([1]) * 32, 1)
        # the count, which the triggers keep, is the one column of a blob that does change
        session.execute(text("UPDATE blob SET refs = 7 WHERE id = :b"), {"b": blob})
        assert refs(session) == {blob: 7}


# --------------------------------------------------------------------------- #
# foreign_keys on every connection the application opens
# --------------------------------------------------------------------------- #


def test_foreign_keys_are_on_for_every_connection_the_application_opens(tmp_path: Path) -> None:
    """The references are foreign keys, and a connection with them off could delete a blob that is
    referenced: the pragma is on for the writing engine, and for the read-only engine too (which
    cannot write, so that the rule has no exception), through the pool and through the raw
    connection that blob I/O and the relay use."""
    made = make_db(tmp_path)
    for engine in (made.engine, create_read_only_engine(made.url)):
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        raw = engine.raw_connection()
        try:
            assert raw.driver_connection is not None
            assert raw.driver_connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        finally:
            raw.close()
        engine.dispose()


def test_no_other_module_makes_an_engine_or_a_connection() -> None:
    """So that the test above covers them all: the engines are made in ``store/database.py`` and
    nowhere else in the application (the admin commands, the server and the relay take theirs from
    it)."""

    class Makers(ast.NodeVisitor):
        """The functions that call ``create_engine`` or ``sqlite3.connect``, in one walk."""

        MAKERS = {("sqlite3", "connect"), ("sqlalchemy", "create_engine"), ("sa", "create_engine")}

        def __init__(self, module: str) -> None:
            self.module = module
            self.inside: list[str] = []
            self.found: list[str] = []

        def enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.inside.append(node.name)
            self.generic_visit(node)
            self.inside.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.enter(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.enter(node)

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            made = (isinstance(func, ast.Name) and func.id == "create_engine") or (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and (func.value.id, func.attr) in self.MAKERS
            )
            if made:
                self.found.append(f"{self.module}:{self.inside[-1] if self.inside else '<module>'}")
            self.generic_visit(node)

    package = Path(pyexchangeserver.__file__).parent
    makers: list[str] = []
    for path in sorted(package.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "create_engine" not in source and "connect" not in source:
            continue  # (nothing to find: not worth parsing)
        finder = Makers(path.relative_to(package).as_posix())
        finder.visit(ast.parse(source))
        makers.extend(finder.found)
    assert sorted(set(makers)) == [
        "store/database.py:create_db_engine",
        "store/database.py:create_read_only_engine",
    ]


def test_init_schema_makes_every_table_of_the_metadata(db: Db) -> None:
    with closing(sqlite3.connect(db.path)) as con:
        made = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {t.name for t in Base.metadata.sorted_tables} <= made
    assert {"blob", "blob_data"} <= made
