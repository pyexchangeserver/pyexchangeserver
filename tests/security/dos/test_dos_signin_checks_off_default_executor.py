"""Bad logins from many addresses cannot use up the workers EAS, EWS and everything else share.

Argon2 checks are capped at two at a time by a semaphore taken INSIDE the worker thread, and the
sign-in checks of different client addresses are not serialised, so a flood of bad logins from many
addresses held every worker of the default executor (the six that every EAS request, delivery and
send shares) behind a queue of 0.1 s checks. Now they run in a pool of their own, and past its size
a check is answered ``503 Retry-After`` at once (not counted as a failed login).
"""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
URL = web.AppKey("url", str)  # the endpoint of the protocol under test
SLOW = 0.3


def _url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"/Microsoft-Server-ActiveSync?{quote(query, safe='')}"


def _basic(password: str) -> str:
    return "Basic " + base64.b64encode(f"{ALICE}:{password}".encode()).decode()


@pytest_asyncio.fixture(params=["eas", "ews"])
async def client(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'e.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, ALICE, "right")

    gate = threading.Event()

    def slow_verify(_hash: str, _password: str) -> bool:
        gate.wait(SLOW)  # a check costs what argon2 costs, and nothing else
        return False

    monkeypatch.setattr(eas_auth, "verify_password", slow_verify)
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(2)  # (the box has six; two make the effect small enough to see)
    loop.set_default_executor(pool)
    guard = HttpAuthGuard(AuthRateLimiter(), parse_trusted_proxies(["127.0.0.1"]))
    build = build_eas_app if request.param == "eas" else build_ews_app
    app = build(factory, guard=guard)
    app[URL] = _url() if request.param == "eas" else "/EWS/Exchange.asmx"
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    try:
        yield test_client
    finally:
        await test_client.close()
        pool.shutdown(wait=False, cancel_futures=True)


async def _bad_login(client: TestClient, n: int) -> int:
    response = await client.post(
        client.app[URL],
        headers={"Authorization": _basic(f"bad{n}"), "X-Real-IP": f"198.51.100.{n}"},
    )
    return response.status


async def test_a_flood_of_bad_logins_leaves_the_default_executor_free(client: TestClient) -> None:
    attempts = [asyncio.create_task(_bad_login(client, n)) for n in range(1, 11)]
    await asyncio.sleep(0.15)  # the checks are in flight
    start = time.perf_counter()
    await asyncio.get_running_loop().run_in_executor(None, lambda: None)
    waited = time.perf_counter() - start
    statuses = await asyncio.gather(*attempts)
    assert set(statuses) == {401}
    assert waited < SLOW / 2, f"an unrelated job waited {waited:.2f} s behind the sign-in checks"


async def test_past_the_pool_a_check_is_503_and_not_a_failed_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eas_auth, "SIGNIN_THREADS", 3)
    monkeypatch.setattr(eas_auth, "_signin_pool", ThreadPoolExecutor(3))
    statuses = await asyncio.gather(*(_bad_login(client, n) for n in range(1, 9)))
    assert statuses.count(503) == 5 and statuses.count(401) == 3
