"""The ``world`` fixture every scenario starts from."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from fake_rspamd import FakeRspamd
from pyexchangeserver import meetings
from scenarios.devices import SECOND_ADDRESS, World, start_world

#: "Now" for every scenario. The meetings they create are in July/August 2026; the server does
#: not CANCEL a meeting deleted from a phone once it is over, so a scenario that runs
#: after those dates by the real clock would see the guard instead of the behaviour it is
#: about. A scenario about that guard moves the clock itself.
SCENARIO_NOW = datetime(2026, 7, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def scenario_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr(meetings, "_now", lambda: SCENARIO_NOW)
    return SCENARIO_NOW


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    """A fresh server with the iPhone already added (Provision, FolderSync, first Sync)."""
    async with start_world(tmp_path / "server") as ready:
        yield ready


@pytest_asyncio.fixture
async def world_ab(tmp_path: Path) -> AsyncIterator[World]:
    """``world`` plus a second local mailbox (:data:`SECOND_ADDRESS`) with its own Mac."""
    async with start_world(tmp_path / "server", also=[SECOND_ADDRESS]) as ready:
        yield ready


@pytest_asyncio.fixture
async def fake_rspamd() -> AsyncIterator[FakeRspamd]:
    """An in-process rspamd (``tests/support/fake_rspamd.py``): the content spam filter."""
    async with FakeRspamd() as fake:
        yield fake


@pytest_asyncio.fixture
async def spam_world(tmp_path: Path, fake_rspamd: FakeRspamd) -> AsyncIterator[World]:
    """``world`` with the user's Junk moves taught to ``fake_rspamd``."""
    client = fake_rspamd.client(password="controller-password", timeout=2.0)
    async with start_world(tmp_path / "server", rspamd=client) as ready:
        yield ready


@pytest_asyncio.fixture
async def web_world(tmp_path: Path) -> AsyncIterator[World]:
    """``world`` with the web UI served and a browser signed in (``world.browser``)."""
    async with start_world(tmp_path / "server", web=True) as ready:
        yield ready


@pytest_asyncio.fixture
async def web_world_ab(tmp_path: Path) -> AsyncIterator[World]:
    """``web_world`` plus a second local mailbox (:data:`SECOND_ADDRESS`): its Mac, its phone
    (``other_phones``) and its browser (``other_browsers``)."""
    async with start_world(tmp_path / "server", also=[SECOND_ADDRESS], web=True) as ready:
        yield ready
