"""Fixtures of the Calendar tests: a store with one user."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

from .support import Account


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cal.db'}")
    init_schema(engine)
    yield create_session_factory(engine)
    engine.dispose()


@pytest.fixture
def alice(factory: sessionmaker[Session]) -> Account:
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.invalid", "pw", display_name="Alice")
        session.flush()
        assert user.mailbox is not None
        return Account(user.id, user.mailbox.id, user.primary_address)
