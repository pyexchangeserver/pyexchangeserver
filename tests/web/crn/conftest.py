"""Fixtures of the Contacts / Reminders / Notes tests: a store with one mailbox, and a
whole server (EAS + EWS + web) with an iPhone and a Mac for the parity tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.orm import Session, sessionmaker

from inprocess_server import Account, InProcessServer
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from scenarios.devices import IPhone, Mac, iphone_eas, mac_ews

ADDRESS = "alice@example.invalid"
PEER = "bob@example.invalid"


@dataclass
class Box:
    """A throwaway store with one user: ``write(fn, *args)`` / ``read(fn, *args)`` call
    ``fn(session, mailbox_id, *args)`` inside a transaction, as ``dbwork`` does."""

    factory: sessionmaker[Session]
    mailbox_id: int
    user_id: int

    def write(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        with session_scope(self.factory) as session:
            return fn(session, self.mailbox_id, *args, **kwargs)

    read = write


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'crn.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        user = create_user(session, ADDRESS, "pw-for-tests")
        session.flush()
        assert user.mailbox is not None
        made = Box(factory, user.mailbox.id, user.id)
    yield made
    engine.dispose()


@dataclass
class World:
    """One server with the web UI beside EAS and EWS, an iPhone and a Mac of ``ADDRESS``."""

    server: InProcessServer
    iphone: IPhone
    mac: Mac
    box: Box


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with InProcessServer(
        tmp_path / "server", [Account(ADDRESS), Account(PEER)], web=True
    ) as server:
        iphone = IPhone(iphone_eas(server, ADDRESS))
        await iphone.bring_up()
        with session_scope(server.factory) as session:
            user = user_by_address(session, ADDRESS)
            assert user is not None and user.mailbox is not None
            made = Box(server.factory, user.mailbox.id, user.id)
        yield World(server, iphone, Mac(mac_ews(server, ADDRESS)), made)
