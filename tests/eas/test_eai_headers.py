"""A message with raw UTF-8 headers (RFC 6532) as EAS shows it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

FIXTURE = Path(__file__).parent.parent / "fixtures" / "eai-utf8-headers.eml"


def _fixture() -> bytes:
    """The message with CRLF line ends, as mail travels (the repository stores text files LF)."""
    return FIXTURE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eai.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, "alex@example.org", "pw", display_name="Alex Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str | None:
    node = element.find(tag)
    return node.text if node is not None else None


async def test_sync_shows_the_utf8_headers_as_text(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as db:
        box = db.scalars(select(Mailbox)).one()
        deliver(db, box, _fixture(), folder_role=SpecialFolder.INBOX)
        folder = folder_by_role(db, box.id, SpecialFolder.INBOX)
        assert folder is not None
        fid = str(folder.fid)
    eas_client = EasClient(client, username="alex@example.org", password="pw")
    first = await eas_client.sync(fid, "0")
    key = _text(first, "SyncKey")
    assert key
    got = await eas_client.sync(fid, key)
    commands = got.find("Commands")
    assert commands is not None
    (add,) = [c for c in commands.children if c.tag == "Add"]
    app = add.find("ApplicationData")
    assert app is not None
    assert _text(app, "Subject") == "Grüße aus Zürich – 你好"
    assert _text(app, "From") == "Jörg Müller <jörg@bücher.example>"
    to = _text(app, "To") or ""
    assert "алекс@пример.test" in to and "alex@example.org" in to
    assert "Alex Example" in to
