"""Inbound SPF/DKIM/DMARC DNS cannot use up the workers everything else shares (smtp-inbound-2).

The checks run in a worker of the default executor for as long as the sender's own name servers
take (up to 20 s a message), and nothing limited how many deliveries were in them at once, so a
sender with dead name servers held every worker and every EAS / EWS request and sign-in waited
behind it. Now only ``smtp_inbound_auth_concurrency`` deliveries are in their checks; the rest wait
on the event loop, holding no thread.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import aiosmtplib
import pytest
import pytest_asyncio

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

WORKERS = 4
SLOW = 1.0


@pytest_asyncio.fixture
async def port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    url = f"sqlite+pysqlite:///{tmp_path / 'mx.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")

    def slow_checks(*_args: object, **_kwargs: object) -> tuple[None, SpecialFolder]:
        time.sleep(SLOW)  # a sender whose name servers never answer
        return None, SpecialFolder.INBOX

    monkeypatch.setattr(inbound, "authenticate_inbound", slow_checks)
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(WORKERS)
    loop.set_default_executor(pool)
    config = Config(database_url=url, inbound_auth_enabled=True)
    handler = InboundHandler(factory, config=config)
    server = await loop.create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()
        pool.shutdown(wait=False, cancel_futures=True)


async def _send(port: int, n: int) -> None:
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False, timeout=30)
    await client.connect()
    try:
        await client.sendmail(
            f"a{n}@example.net",
            ["bob@example.com"],
            f"From: a{n}@example.net\r\nTo: bob@example.com\r\nSubject: s{n}\r\n\r\nbody {n}\r\n",
        )
    except aiosmtplib.SMTPException:
        pass  # (the ones over the waiting cap are told to try again)
    finally:
        await client.quit()


async def test_slow_inbound_checks_leave_a_worker_for_everyone_else(port: int) -> None:
    sends = [asyncio.create_task(_send(port, n)) for n in range(WORKERS + 2)]
    await asyncio.sleep(0.4)  # every send is in, or waiting for, its checks
    loop = asyncio.get_running_loop()
    start = time.perf_counter()
    await loop.run_in_executor(None, lambda: None)  # what a sign-in or a sync needs
    waited = time.perf_counter() - start
    await asyncio.gather(*sends)
    assert waited < SLOW / 2, f"an unrelated job waited {waited:.2f} s behind the DNS checks"
