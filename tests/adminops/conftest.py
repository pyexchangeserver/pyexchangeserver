"""Fixtures of the adminops tests: a throw-away database under ``tmp_path`` (never a real one)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import create_db_engine, create_session_factory, init_schema


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'admin.db'}")
    init_schema(engine)
    yield create_session_factory(engine)
    engine.dispose()
