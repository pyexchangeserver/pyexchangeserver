"""Sync Wait / HeartbeatInterval validation ([MS-ASCMD] 2.2.3.198 Wait, 2.2.3.88.2
HeartbeatInterval, 2.2.3.88 Limit).

Linux mirrors of MS-ASCMD S19_TC07 / TC29 / TC30 / TC31 / TC32 / TC33 / TC47: a wait interval
outside its range is root Status 14 with a ``Limit`` naming the bound that was crossed, and
both elements in one request is Status 4. A value in range is accepted and the Sync is
answered as usual.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _sync_request(fid: str, **root_children: str) -> Element:
    """A priming Sync of one collection, with ``Wait`` / ``HeartbeatInterval`` at the root."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text="0"))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    for tag, text in root_children.items():
        request.add(Element("AirSync", tag, text=text))
    return request


async def _send(fixture: Fixture, **root_children: str) -> Element:
    factory, client = fixture
    eas = EasClient(client, username="alice@example.com", password="pw")
    response = await eas.send("Sync", _sync_request(_inbox_fid(factory), **root_children))
    assert response is not None
    return response


def _text(element: Element, tag: str) -> str | None:
    found = element.find(tag)
    return found.text if found is not None else None


@pytest.mark.parametrize(
    ("child", "value", "limit"),
    [
        ("Wait", "0", "1"),  # S19_TC30 / TC47 (R3227, R5782)
        ("Wait", "60", "59"),  # S19_TC31 / TC47 (R3228, R5781)
        ("Wait", "-3", "1"),
        ("HeartbeatInterval", "59", "60"),  # S19_TC32 / TC07 (R3229, R4461)
        ("HeartbeatInterval", "3541", "3540"),  # S19_TC33 / TC07 (R3230, R4460)
        ("HeartbeatInterval", "0", "60"),
    ],
)
async def test_interval_out_of_range_is_status_14_with_limit(
    eas: Fixture, child: str, value: str, limit: str
) -> None:
    response = await _send(eas, **{child: value})
    assert [c.tag for c in response.children] == ["Status", "Limit"]  # SyncResponse.xsd order
    assert _text(response, "Status") == "14"
    assert _text(response, "Limit") == limit
    assert response.find("Collections") is None  # nothing was synchronized


async def test_wait_and_heartbeat_interval_together_is_status_4(eas: Fixture) -> None:
    response = await _send(eas, Wait="10", HeartbeatInterval="1000")  # S19_TC29 (R3162, R4748)
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_non_numeric_interval_is_status_4(eas: Fixture) -> None:
    response = await _send(eas, Wait="soon")
    assert _text(response, "Status") == "4"
    assert response.find("Limit") is None


@pytest.mark.parametrize(
    ("child", "value"),
    [("Wait", "1"), ("Wait", "59"), ("HeartbeatInterval", "60"), ("HeartbeatInterval", "3540")],
)
async def test_interval_in_range_syncs_normally(eas: Fixture, child: str, value: str) -> None:
    response = await _send(eas, **{child: value})
    collection = response.find("Collections")
    assert collection is not None
    assert response.find("Limit") is None
    assert _text(response, "Status") is None  # no root Status on success
    assert _text(collection.children[0], "Status") == "1"
