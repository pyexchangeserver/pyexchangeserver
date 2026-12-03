"""A fresh in-process server for the Layer-1 harness (replay corpus, cross-client scenarios).

One aiohttp application serves EAS, EWS and Autodiscover exactly as ``__main__`` composes them,
over a new file-backed SQLite database with the given mailboxes provisioned. It listens on a real
loopback port (aiohttp's ``TestServer``), so the protocol clients speak the true HTTP wire. As in
``__main__``, EAS and EWS read through a read-only engine over the same file
(``server.read_factory``): the sign-in check and the preparation of a send never ask for the write
lock.

Under pytest, ``tests/conftest.py`` has already wrapped the EAS and EWS app builders, so every
response this server produces is also schema-validated by the central hook; outside pytest (the
seed-corpus generator) the same code simply runs without the hook.

Pass ``web=True`` to serve the web UI too (``build_web_app`` on a second test server that shares
the notification bus (``server.bus``) and the session factory; ``WEB_DEV`` configuration, so its
origin is plain http on loopback): ``server.web_http()`` gives a client for it and
``server.web_origin`` is the ``Origin`` its POSTs must carry.

Pass ``capture`` to switch on capture mode for some mailboxes (the seed-corpus generator does:
the transcripts are literally capture-mode output). Pass ``rspamd`` (a client of
``tests/support/fake_rspamd.py``) to have the user's Junk moves taught to a content spam filter.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any

from aiohttp.test_utils import TestClient, TestServer
from aiohttp.web import Application
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.config import Config
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.rspamd import RspamdClient
from pyexchangeserver.store import (
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.trafficcapture import TrafficCapture, install_capture


def _free_port() -> int:
    """A loopback port nobody holds right now (the web config needs its origin before it starts)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@dataclass(frozen=True)
class Account:
    """A mailbox to provision."""

    address: str
    password: str = "replay-password"
    display_name: str = ""


@dataclass(frozen=True)
class CaptureSetup:
    """Capture mode for the listed (primary) addresses, written to ``directory``."""

    mailboxes: tuple[str, ...]
    directory: Path


class InProcessServer:
    """``async with InProcessServer(tmp, [Account(...)]) as server`` -> a running server."""

    def __init__(
        self,
        directory: Path,
        accounts: Sequence[Account],
        *,
        capture: CaptureSetup | None = None,
        rspamd: RspamdClient | None = None,
        web: bool = False,
    ) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        # The engine's pool keeps SQLite connections (and with WAL, server.db-wal/-shm) open
        # until it is disposed. Linux lets a directory be removed under open files; Windows
        # does not (WinError 32), so ``close`` disposes it before the caller's temp dir goes.
        self.engine = create_db_engine(f"sqlite+pysqlite:///{directory / 'server.db'}")
        try:
            init_schema(self.engine)
            self.factory: sessionmaker[Session] = create_session_factory(self.engine)
            self.accounts = {account.address.lower(): account for account in accounts}
            with session_scope(self.factory) as session:
                for account in accounts:
                    create_user(
                        session,
                        account.address,
                        account.password,
                        display_name=account.display_name or account.address,
                    )
        except BaseException:
            self.engine.dispose()
            raise
        self.rspamd = rspamd
        self.bus = NotificationBus()
        # The read-only engine, as ``__main__`` makes it: after the schema, over the same file.
        self._read_engine: Engine = create_read_only_engine(
            f"sqlite+pysqlite:///{directory / 'server.db'}"
        )
        self.read_factory: sessionmaker[Session] = create_read_session_factory(self._read_engine)
        self.app = build_eas_app(
            self.factory, read_factory=self.read_factory, bus=self.bus, rspamd=rspamd
        )
        add_autodiscover_routes(self.app, self.factory)
        add_ews_routes(self.app, self.factory, read_factory=self.read_factory, rspamd=rspamd)
        self.capture: TrafficCapture | None = None
        if capture is not None:
            config = Config(
                capture_mailboxes=frozenset(capture.mailboxes), capture_dir=capture.directory
            )
            self.capture = install_capture(self.app, config)
        self._server = TestServer(self.app)
        self._clients: list[TestClient] = []
        self.web_app: Application | None = None
        self.web_origin: str | None = None
        self._web_server: TestServer | None = None
        if web:
            self._add_web(directory, rspamd)

    def _add_web(self, directory: Path, rspamd: RspamdClient | None) -> None:
        from pyexchangeserver.web import build_web_app

        port = _free_port()
        self.web_origin = f"http://127.0.0.1:{port}"
        config = Config(
            web_port=port,
            web_host=("127.0.0.1",),
            web_origin=self.web_origin,
            web_dev=True,
        )
        self.web_app = build_web_app(
            self.factory,
            self.read_factory,
            bus=self.bus,
            guard=HttpAuthGuard(),
            rspamd=rspamd,
            config=config,
        )
        self._web_server = TestServer(self.web_app, host="127.0.0.1", port=port)

    def account(self, address: str) -> Account:
        return self.accounts[address.lower()]

    # -- lifecycle ----------------------------------------------------------------------------

    async def __aenter__(self) -> InProcessServer:
        try:
            await self._server.start_server()
            if self._web_server is not None:
                await self._web_server.start_server()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release every handle: HTTP clients, the listener, the capture writer, the database.

        Order matters: the clients and the server go first (closing the server runs the app's
        cleanup hooks, which stop the capture writer thread), and only then is the engine
        disposed, so no in-flight request can reopen a pooled connection behind it. Safe to
        call twice.
        """
        try:
            for client in self._clients:
                await client.close()
            self._clients.clear()
            if self._web_server is not None:
                await self._web_server.close()
            await self._server.close()
        finally:
            self._read_engine.dispose()
            self.engine.dispose()

    async def rspamd_drain(self) -> None:
        """Wait until the spam filter has been taught everything the server started teaching it
        (learning runs in the background, after the client's answer)."""
        if self.rspamd is not None:
            await self.rspamd.drain()

    async def flush_capture(self) -> None:
        """Wait until every captured exchange is on disk (capture runs on a writer thread)."""
        if self.capture is not None:
            await asyncio.to_thread(self.capture.flush)

    # -- clients ------------------------------------------------------------------------------

    def http(self, headers: dict[str, str] | None = None) -> TestClient:
        """A new HTTP client for this server; ``headers`` become its default request headers."""
        kwargs: dict[str, Any] = {"headers": headers} if headers else {}
        client = TestClient(self._server, **kwargs)
        self._clients.append(client)
        return client

    def web_http(self, headers: dict[str, str] | None = None) -> TestClient:
        """A new HTTP client for the web UI (``web=True`` only)."""
        if self._web_server is None:
            raise RuntimeError("this InProcessServer was created without web=True")
        kwargs: dict[str, Any] = {"headers": headers} if headers else {}
        client = TestClient(self._web_server, **kwargs)
        self._clients.append(client)
        return client
