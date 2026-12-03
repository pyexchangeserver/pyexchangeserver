"""Fixtures for the web UI tests: an app over a temporary database, served on a loopback port."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.config import Config
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.store import (
    add_commit_listener,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    init_schema,
    mailbox_changed_key,
)
from pyexchangeserver.web.core.app import create_web_app
from pyexchangeserver.web.core.security import TokenProvider
from pyexchangeserver.web.core.sessions import CookieNames

from .harness import (
    Handler,
    WebFactory,
    WebHarness,
    add_session,
    add_user,
    cookie_arguments,
    dev_config,
)


@pytest_asyncio.fixture
async def make_web(tmp_path: Path) -> AsyncIterator[WebFactory]:
    """``await make_web(dev=True, routes=[("GET", "/boom", handler)], ...)`` -> a running app.

    ``routes`` are added to the app before it starts. The client is signed in as
    ``alice@example.invalid`` (a session made directly) unless ``signed_in=False``; its cookie
    jar is its own. Everything is closed at teardown.
    """
    harnesses: list[WebHarness] = []
    listeners: list[Callable[[], None]] = []

    async def make(
        *,
        dev: bool = True,
        guard: HttpAuthGuard | None = None,
        routes: Sequence[tuple[str, str, Handler]] = (),
        csrf_token_provider: TokenProvider | None = None,
        config: Config | None = None,
        signed_in: bool = True,
    ) -> WebHarness:
        directory = tmp_path / f"web{len(harnesses)}"
        directory.mkdir()
        url = f"sqlite+pysqlite:///{directory / 'web.db'}"
        write_engine = create_db_engine(url)
        init_schema(write_engine)
        factory = create_session_factory(write_engine)
        read_engine = create_read_only_engine(url)
        read_factory = create_read_session_factory(read_engine)
        bus = NotificationBus()
        # What ``eas.transport`` does for the real server: every commit wakes the bus, so a
        # write made through the store (by any front end) reaches the web's live streams.
        listeners.append(
            add_commit_listener(
                factory, lambda ids: bus.publish(mailbox_changed_key(i) for i in ids)
            )
        )
        cfg = config or dev_config(web_dev=dev)
        names = CookieNames.for_config(cfg)
        user = None
        client_arguments: dict[str, Any] = {}
        if signed_in:
            user = add_user(factory, "alice@example.invalid")
            client_arguments = cookie_arguments(names, add_session(factory, user).cookie_value)
        app = create_web_app(
            factory,
            read_factory,
            bus=bus,
            guard=guard or HttpAuthGuard(),
            rspamd=None,
            config=cfg,
            csrf_token_provider=csrf_token_provider,
        )
        for method, path, handler in routes:
            app.router.add_route(method, path, handler)
        client = TestClient(TestServer(app), **client_arguments)
        await client.start_server()
        harness = WebHarness(
            app, client, cfg, factory, read_factory, write_engine, read_engine, bus, names, user
        )
        harnesses.append(harness)
        return harness

    yield make
    for remove_listener in listeners:
        remove_listener()
    for harness in harnesses:
        await harness.close()
        await harness.client.close()
        harness.read_engine.dispose()
        harness.write_engine.dispose()


@pytest.fixture
def access_lines(caplog: pytest.LogCaptureFixture) -> Callable[[], list[str]]:
    """The ``pyexchangeserver.access`` lines logged so far."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.access"]

    return lines
