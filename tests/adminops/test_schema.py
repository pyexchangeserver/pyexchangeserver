"""The admin schema, by migration and by ``create_all``, and its round trip."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from pyexchangeserver.store import create_db_engine, init_schema

_ROOT = Path(__file__).resolve().parents[2]


def _cfg(db: Path, monkeypatch: pytest.MonkeyPatch) -> AlembicConfig:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{db}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def _shape(url: str) -> dict[str, list[str]]:
    engine = sa.create_engine(url)
    try:
        insp = sa.inspect(engine)
        return {
            t: sorted(c["name"] for c in insp.get_columns(t))
            for t in (
                "user",
                "web_session",
                "server_setting",
                "mail_domain",
                "admin_audit",
                "mail_probe",
            )
        }
    finally:
        engine.dispose()


def test_migration_and_create_all_agree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    migrated = tmp_path / "m.db"
    command.upgrade(_cfg(migrated, monkeypatch), "head")
    created = tmp_path / "c.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{created}")
    init_schema(engine)
    engine.dispose()
    a = _shape(f"sqlite+pysqlite:///{migrated}")
    assert a == _shape(f"sqlite+pysqlite:///{created}")
    assert "is_admin" in a["user"]
    assert {"admin_until", "admin_absolute_until", "sudo_until"} <= set(a["web_session"])


def test_round_trip_keeps_existing_users(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "r.db"
    cfg = _cfg(db, monkeypatch)
    command.upgrade(cfg, "76fd026b32a7")
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                'INSERT INTO "user" (primary_address, display_name, password_hash, given_name,'
                " surname, alias, is_active, created_at) VALUES ('a@x.test','','','','','',1,"
                "'2026-01-01 00:00:00')"
            )
        )
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT is_admin FROM "user"')).scalar_one() == 0
    command.downgrade(cfg, "76fd026b32a7")
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT count(*) FROM "user"')).scalar_one() == 1
    assert "admin_audit" not in sa.inspect(engine).get_table_names()
    engine.dispose()
