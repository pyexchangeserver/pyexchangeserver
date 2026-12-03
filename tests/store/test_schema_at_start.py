"""The server brings its own database schema up to date when it opens the database."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, text

from pyexchangeserver.store.models import Base
from pyexchangeserver.store.schema import SchemaError, default_migrations_dir, ensure_schema

MIGRATIONS = default_migrations_dir()
#: The revision just before the head (the admin tables were added by the head).
_OLDER = "76fd026b32a7"


def _engine(tmp_path: Path):  # noqa: ANN202
    return create_engine(f"sqlite+pysqlite:///{tmp_path / 'db.sqlite'}")


def _version(engine) -> str | None:  # noqa: ANN001
    if "alembic_version" not in inspect(engine).get_table_names():
        return None
    with engine.connect() as c:
        return c.execute(text("select version_num from alembic_version")).scalar()


def _cfg(engine) -> AlembicConfig:  # noqa: ANN001
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False))
    return cfg


def _head() -> str:
    from alembic.script import ScriptDirectory

    head = ScriptDirectory(str(MIGRATIONS)).get_current_head()
    assert head is not None
    return head


def test_migrations_dir_is_found_from_the_source_tree() -> None:
    assert MIGRATIONS is not None and (MIGRATIONS / "env.py").is_file()


def test_fresh_database_is_created_and_stamped_at_head(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    ensure_schema(engine, MIGRATIONS)
    assert _version(engine) == _head()
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())


def test_older_revision_is_upgraded(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    engine = _engine(tmp_path)
    command.upgrade(_cfg(engine), _OLDER)
    assert _version(engine) == _OLDER
    with caplog.at_level(logging.INFO):
        ensure_schema(engine, MIGRATIONS)
    assert _version(engine) == _head()
    assert "upgrading the database schema from" in caplog.text
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())


def test_database_at_head_is_untouched(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    ensure_schema(engine, MIGRATIONS)
    with engine.begin() as c:
        c.execute(text("create table marker (x integer)"))
    ensure_schema(engine, MIGRATIONS)
    assert "marker" in inspect(engine).get_table_names()
    assert _version(engine) == _head()


def test_unknown_newer_revision_starts_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine(tmp_path)
    ensure_schema(engine, MIGRATIONS)
    with engine.begin() as c:
        c.execute(text("update alembic_version set version_num='ffffffffffff'"))
    with caplog.at_level(logging.WARNING):
        ensure_schema(engine, MIGRATIONS)
    assert _version(engine) == "ffffffffffff"
    assert "does not know" in caplog.text


def test_unstamped_database_that_matches_is_stamped(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    Base.metadata.create_all(engine)
    assert _version(engine) is None
    ensure_schema(engine, MIGRATIONS)
    assert _version(engine) == _head()


def test_unstamped_database_that_differs_is_refused(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(text("alter table inbox_rule drop column is_enabled"))
    with pytest.raises(SchemaError, match="alembic stamp <revision>"):
        ensure_schema(engine, MIGRATIONS)
    assert _version(engine) is None


def test_no_migrations_dir_creates_tables_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine(tmp_path)
    with caplog.at_level(logging.WARNING):
        ensure_schema(engine, None)
    assert "migrations cannot run" in caplog.text
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    assert _version(engine) is None


def test_the_setting_names_the_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyexchangeserver.config import Config

    monkeypatch.setenv("PYEXCHANGE_MIGRATIONS_DIR", "/app/migrations")
    assert Config.from_env().migrations_dir == Path("/app/migrations")
    monkeypatch.delenv("PYEXCHANGE_MIGRATIONS_DIR")
    assert Config.from_env().migrations_dir is None
