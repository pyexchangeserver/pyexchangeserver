"""Bring the database schema up to date when the server (or the admin CLI) opens it.

``create_all`` only creates missing tables. This adds the Alembic history on top of it, so a fresh
database is stamped at the head, an older one is upgraded, and one made before the stamp existed is
stamped only when it matches the models.
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect

from .models import Base

logger = logging.getLogger(__name__)

_VERSION_TABLE = "alembic_version"


class SchemaError(RuntimeError):
    """The database cannot be brought up to date; the server must not start on it."""


def default_migrations_dir() -> Path | None:
    """The ``migrations`` directory beside the package (source and editable installs), if any."""
    candidate = Path(__file__).resolve().parents[3] / "migrations"
    return candidate if (candidate / "env.py").is_file() else None


def _alembic_config(engine: Engine, migrations_dir: Path) -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(migrations_dir))
    url = engine.url.render_as_string(hide_password=False)
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def _application_tables(engine: Engine) -> set[str]:
    return {
        t
        for t in inspect(engine).get_table_names()
        if t != _VERSION_TABLE and not t.startswith("sqlite_")
    }


def _current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _differences(engine: Engine) -> list[str]:
    """How the database's tables and columns differ from the models (empty when they match)."""
    inspector = inspect(engine)
    have = _application_tables(engine)
    want = set(Base.metadata.tables)
    out = [f"missing table {t}" for t in sorted(want - have)]
    out += [f"unexpected table {t}" for t in sorted(have - want)]
    for name in sorted(want & have):
        cols = {c["name"] for c in inspector.get_columns(name)}
        model_cols = {c.name for c in Base.metadata.tables[name].columns}
        out += [f"{name}: missing column {c}" for c in sorted(model_cols - cols)]
        out += [f"{name}: unexpected column {c}" for c in sorted(cols - model_cols)]
    return out


def ensure_schema(engine: Engine, migrations_dir: Path | None) -> None:
    """Create, stamp or upgrade the schema; see the module docstring. SQLite only."""
    if migrations_dir is None or not (migrations_dir / "env.py").is_file():
        logger.warning("no migrations directory: tables are created but migrations cannot run")
        Base.metadata.create_all(engine)
        return
    cfg = _alembic_config(engine, migrations_dir)
    script = ScriptDirectory.from_config(cfg)
    head = script.get_current_head()
    current = _current_revision(engine)

    if current is None:
        if not _application_tables(engine):
            Base.metadata.create_all(engine)
            command.stamp(cfg, "head")
            logger.info("new database created at schema revision %s", head)
            return
        problems = _differences(engine)
        if problems:
            raise SchemaError(
                "the database has tables but no migration stamp, and it does not match this "
                f"version ({'; '.join(problems[:5])}). Work out which revision it is at and run "
                "`alembic stamp <revision>`, then start again."
            )
        command.stamp(cfg, "head")
        logger.info("unstamped database matches the models: stamped at %s", head)
        return

    if current == head:
        return
    if not _known(script, current):
        logger.warning(
            "the database is at revision %s, which this version does not know (a newer release?); "
            "starting without migrating",
            current,
        )
        return
    logger.info("upgrading the database schema from %s to %s", current, head)
    command.upgrade(cfg, "head")


def _known(script: ScriptDirectory, revision: str) -> bool:
    try:
        return script.get_revision(revision) is not None
    except Exception:
        return False


def ensure_schema_for(engine: Engine, configured: Path | None) -> None:
    """:func:`ensure_schema` with the configured directory, else the repository's own."""
    ensure_schema(engine, configured or default_migrations_dir())
