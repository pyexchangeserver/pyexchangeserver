"""Fixtures of the setup-wizard tests: a throw-away database under ``tmp_path``, a clean env."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import create_db_engine, create_session_factory, init_schema


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("PYEXCHANGE_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'setup.db'}")
    init_schema(engine)
    yield create_session_factory(engine)
    engine.dispose()
