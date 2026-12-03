"""Command request size limits ([MS-ASCMD] 3.1.5.10 Limiting Size of Command Requests).

Linux mirrors of MS-ASCMD S07_TC15 (GetItemEstimate, 1000 Collection -> Status 103), S09_TC07
(MeetingResponse, 100 Request -> Result Status 103) and S19_TC48 (Sync, 200 Add + Change +
Delete + Fetch -> Status 4), plus ItemOperations (100 EmptyFolderContents + Fetch + Move ->
Status 11). Each limit is exercised at the limit (accepted) and one past it (refused).
MoveItems (1000 Move -> Status 103) and ResolveRecipients (100 To -> Status 5) are pinned in
their own test files.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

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


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _text(element: Element | None, tag: str) -> str | None:
    assert element is not None
    found = element.find(tag)
    return found.text if found is not None else None


# --------------------------------------------------------------------------- #
# Sync: Add + Change + Delete + Fetch <= 200
# --------------------------------------------------------------------------- #


def _sync_with_deletes(fid: str, sync_key: str, *counts: int) -> Element:
    """A Sync of one collection per entry of ``counts``, each carrying that many Deletes of
    ServerIds that do not exist (a Delete of an already-gone item is a no-op success)."""
    request = Element("AirSync", "Sync")
    collections = request.add(Element("AirSync", "Collections"))
    for count in counts:
        collection = collections.add(Element("AirSync", "Collection"))
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        commands = collection.add(Element("AirSync", "Commands"))
        for n in range(count):
            commands.add(Element("AirSync", "Delete")).add(
                Element("AirSync", "ServerId", text=str(900000 + n))
            )
    return request


async def test_sync_at_the_command_limit_is_applied(eas: Fixture) -> None:
    factory, client = eas
    eas_client = _client(client)
    fid = _inbox_fid(factory)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    assert key is not None
    response = await eas_client.send("Sync", _sync_with_deletes(fid, key, 200))
    assert response is not None
    assert _text(response, "Status") is None  # no root Status: processed
    assert response.find("Collections") is not None


async def test_sync_over_the_command_limit_is_status_4(eas: Fixture) -> None:  # S19_TC48
    factory, client = eas
    eas_client = _client(client)
    fid = _inbox_fid(factory)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    assert key is not None
    response = await eas_client.send("Sync", _sync_with_deletes(fid, key, 201))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_sync_command_limit_counts_across_collections(eas: Fixture) -> None:
    factory, client = eas
    eas_client = _client(client)
    fid = _inbox_fid(factory)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    assert key is not None
    response = await eas_client.send("Sync", _sync_with_deletes(fid, key, 101, 100))
    assert response is not None
    assert _text(response, "Status") == "4"


# --------------------------------------------------------------------------- #
# GetItemEstimate: Collection <= 1000
# --------------------------------------------------------------------------- #


def _estimate_request(collections: int) -> Element:
    request = Element("GetItemEstimate", "GetItemEstimate")
    parent = request.add(Element("GetItemEstimate", "Collections"))
    for _ in range(collections):
        collection = parent.add(Element("GetItemEstimate", "Collection"))
        collection.add(Element("AirSync", "SyncKey", text="0"))
        collection.add(Element("GetItemEstimate", "CollectionId", text="999999"))
    return request


async def test_get_item_estimate_at_the_collection_limit_answers_each(eas: Fixture) -> None:
    _, client = eas
    response = await _client(client).send("GetItemEstimate", _estimate_request(1000))
    assert response is not None
    assert _text(response, "Status") is None
    assert len([c for c in response.children if c.tag == "Response"]) == 1000


async def test_get_item_estimate_over_the_collection_limit_is_status_103(
    eas: Fixture,
) -> None:  # S07_TC15
    _, client = eas
    response = await _client(client).send("GetItemEstimate", _estimate_request(1001))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "103"


# --------------------------------------------------------------------------- #
# MeetingResponse: Request <= 100
# --------------------------------------------------------------------------- #


def _meeting_response_request(requests: int) -> Element:
    root = Element("MeetingResponse", "MeetingResponse")
    for n in range(requests):
        req = root.add(Element("MeetingResponse", "Request"))
        req.add(Element("MeetingResponse", "UserResponse", text="1"))
        req.add(Element("MeetingResponse", "CollectionId", text="999999"))
        req.add(Element("MeetingResponse", "RequestId", text=str(n + 1)))
    return root


async def test_meeting_response_at_the_request_limit_is_processed(eas: Fixture) -> None:
    _, client = eas
    response = await _client(client).send("MeetingResponse", _meeting_response_request(100))
    assert response is not None
    results = [c for c in response.children if c.tag == "Result"]
    assert len(results) == 100
    assert {_text(r, "Status") for r in results} == {"2"}  # each names no meeting: invalid


async def test_meeting_response_over_the_request_limit_refuses_every_request(
    eas: Fixture,
) -> None:  # S09_TC07
    _, client = eas
    response = await _client(client).send("MeetingResponse", _meeting_response_request(101))
    assert response is not None
    results = [c for c in response.children if c.tag == "Result"]
    assert len(results) == 101
    assert {_text(r, "Status") for r in results} == {"103"}
    assert [_text(r, "RequestId") for r in results[:3]] == ["1", "2", "3"]


# --------------------------------------------------------------------------- #
# ItemOperations: EmptyFolderContents + Fetch + Move <= 100
# --------------------------------------------------------------------------- #


def _fetches(count: int) -> Element:
    root = Element("ItemOperations", "ItemOperations")
    for n in range(count):
        fetch = root.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSync", "CollectionId", text="999999"))
        fetch.add(Element("AirSync", "ServerId", text=str(n + 1)))
    return root


async def test_item_operations_at_the_operation_limit_is_processed(eas: Fixture) -> None:
    _, client = eas
    response = await _client(client).send("ItemOperations", _fetches(100))
    assert response is not None
    assert _text(response, "Status") == "1"
    body = response.find("Response")
    assert body is not None
    assert len([c for c in body.children if c.tag == "Fetch"]) == 100


async def test_item_operations_over_the_operation_limit_is_status_11(eas: Fixture) -> None:
    _, client = eas
    response = await _client(client).send("ItemOperations", _fetches(101))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "11"
