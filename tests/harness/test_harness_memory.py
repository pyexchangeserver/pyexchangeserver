"""The test harness frees every application a test built.

aiohttp keeps an ``lru_cache(maxsize=1024)`` of ``(handler, (app, ...))`` -> wrapped handler, so
each entry pins the application (engine, session factory, bus) of the test that filled it, and
a one-process run held the last 1024 of them: 0.5 -> 2.8 GB. ``tests/conftest.py`` clears that
cache after every test. The two tests below run in file order: the first fills the cache, the
second sees it empty again.
"""

from __future__ import annotations

import aiohttp.web_app
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app


def _cache():  # noqa: ANN202
    return aiohttp.web_app._cached_build_middleware  # noqa: SLF001


async def test_serving_a_request_fills_aiohttps_middleware_cache(
    factory: sessionmaker[Session],
) -> None:
    app = build_eas_app(factory, bus=NotificationBus())
    async with TestClient(TestServer(app)) as client:
        await client.options("/Microsoft-Server-ActiveSync")
    assert _cache().cache_info().currsize > 0  # the entry that pins this test's app


def test_the_cache_is_empty_again_for_the_next_test() -> None:
    assert _cache().cache_info().currsize == 0
