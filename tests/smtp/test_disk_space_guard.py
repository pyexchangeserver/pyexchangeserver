"""Mail is refused 452 4.3.1 while the data volume is nearly full.

Nothing checked free space: a sender could fill the disk, and then every write of the process
(SQLite, blobs, the WAL, EAS and web saves) failed, not only SMTP's. Now ``MAIL FROM`` and the
end of ``DATA`` answer ``452 4.3.1`` below ``PYEXCHANGE_SMTP_MIN_FREE_MIB`` free.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import aiosmtplib
import pytest
import pytest_asyncio

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import diskguard
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

MIB = 1024 * 1024


class Free:
    """A free-space reading the test sets."""

    def __init__(self, free: int) -> None:
        self.free = free

    def __call__(self, _path: Path) -> int:
        return self.free


def test_the_guard_refuses_below_the_minimum_and_recovers() -> None:
    now = [0.0]
    free = Free(10 * MIB)
    guard = diskguard.DiskGuard(Path("/"), 100 * MIB, usage=free, clock=lambda: now[0])
    assert guard.refusal() == diskguard.REFUSE_STORAGE
    free.free = 500 * MIB
    assert guard.refusal() == diskguard.REFUSE_STORAGE  # (the reading is kept a moment)
    now[0] += 10
    assert guard.refusal() is None


def test_a_volume_that_cannot_be_read_does_not_stop_mail() -> None:
    def broken(_path: Path) -> int:
        raise OSError("gone")

    assert diskguard.DiskGuard(Path("/"), MIB, usage=broken).refusal() is None


def test_the_guard_is_off_for_zero_and_for_a_database_that_is_no_file(tmp_path: Path) -> None:
    on = Config(database_url=f"sqlite+pysqlite:///{tmp_path / 'x.db'}")
    assert diskguard.DiskGuard.from_config(on) is not None
    assert (
        diskguard.DiskGuard.from_config(Config(database_url=on.database_url, smtp_min_free_mib=0))
        is None
    )
    assert (
        diskguard.DiskGuard.from_config(Config(database_url="sqlite+pysqlite:///:memory:")) is None
    )


@pytest_asyncio.fixture
async def mx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[int, Free]]:
    url = f"sqlite+pysqlite:///{tmp_path / 'mx.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    free = Free(10_000 * MIB)
    monkeypatch.setattr(
        diskguard.shutil, "disk_usage", lambda p: type("U", (), {"free": free(p)})()
    )
    monkeypatch.setattr(diskguard, "CACHE_SECONDS", 0.0)
    handler = InboundHandler(factory, config=Config(database_url=url))
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield server.sockets[0].getsockname()[1], free
    finally:
        server.close()
        await server.wait_closed()


async def test_mail_is_refused_452_while_the_disk_is_low_and_taken_when_it_has_room(
    mx: tuple[int, Free],
) -> None:
    port, free = mx
    free.free = 10 * MIB
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False)
    await client.connect()
    with pytest.raises(aiosmtplib.SMTPSenderRefused) as refused:
        await client.mail("a@example.net")
    assert refused.value.code == 452 and "4.3.1" in refused.value.message
    await client.quit()
    free.free = 10_000 * MIB
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False)
    await client.connect()
    code, _ = await client.mail("a@example.net")
    assert code == 250
    await client.quit()
