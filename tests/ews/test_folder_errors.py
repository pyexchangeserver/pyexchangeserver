"""q1-04: a gone folder is ErrorItemNotFound; EmptyFolder MoveToDeletedItems keeps its subfolders.

[MS-OXWSFOLD] S05_TC01 (GetFolder of a folder EmptyFolder removed answers ErrorItemNotFound) and
S05_TC03 (EmptyFolder(MoveToDeletedItems, DeleteSubFolders) moves the subfolders to Deleted Items,
R37802). A distinguished name that does not resolve stays ErrorFolderNotFound.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'q1folders.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw", version="Exchange2013_SP1")


async def _make(c: EwsClient, parent: str, name: str) -> str:
    (message,) = await c.create_folder(parent, name)
    node = message.find(f"{_m('Folders')}/*/{_t('FolderId')}")
    assert node is not None
    return node.get("Id") or ""


async def _parent_name(c: EwsClient, folder_id: str) -> str:
    (got,) = await c.get_folder(folder_id)
    assert got.get("ResponseClass") == "Success", _code(got)
    parent = got.find(f"{_m('Folders')}/*/{_t('ParentFolderId')}")
    assert parent is not None
    (up,) = await c.get_folder(parent.get("Id") or "")
    return up.findtext(f"{_m('Folders')}/*/{_t('DisplayName')}") or ""


async def test_get_folder_of_a_hard_deleted_subfolder_is_item_not_found(ews: Fixture) -> None:
    _, http = ews
    c = _client(http)
    parent = await _make(c, "msgfolderroot", "Parent")
    child = await _make(c, parent, "Child")
    (emptied,) = await c.empty_folder(parent, delete_type="HardDelete", delete_subfolders=True)
    assert _code(emptied) == "NoError"
    (gone,) = await c.get_folder(child)
    assert gone.get("ResponseClass") == "Error"
    assert _code(gone) == "ErrorItemNotFound"


async def test_empty_folder_move_to_deleted_items_moves_the_subfolders(ews: Fixture) -> None:
    _, http = ews
    c = _client(http)
    parent = await _make(c, "msgfolderroot", "Parent")
    child = await _make(c, parent, "Child")
    grandchild = await _make(c, child, "Grandchild")
    (emptied,) = await c.empty_folder(
        parent, delete_type="MoveToDeletedItems", delete_subfolders=True
    )
    assert _code(emptied) == "NoError"
    (still,) = await c.get_folder(child)
    assert still.get("ResponseClass") == "Success"  # the folder was moved, not removed
    assert await _parent_name(c, child) == "Deleted Items"
    assert await _parent_name(c, grandchild) == "Child"  # its subtree came along
    (kept,) = await c.get_folder(parent)
    assert kept.get("ResponseClass") == "Success"  # only the contents were emptied


async def test_a_name_taken_in_deleted_items_is_made_unique_not_merged(ews: Fixture) -> None:
    _, http = ews
    c = _client(http)
    taken = await _make(c, "deleteditems", "Child")
    parent = await _make(c, "msgfolderroot", "Parent")
    child = await _make(c, parent, "Child")
    (emptied,) = await c.empty_folder(
        parent, delete_type="MoveToDeletedItems", delete_subfolders=True
    )
    assert _code(emptied) == "NoError"
    for folder_id in (taken, child):
        (got,) = await c.get_folder(folder_id)
        assert got.get("ResponseClass") == "Success"
    assert await _parent_name(c, child) == "Deleted Items"


async def test_hard_delete_still_removes_the_subfolders(ews: Fixture) -> None:
    _, http = ews
    c = _client(http)
    parent = await _make(c, "msgfolderroot", "Parent")
    child = await _make(c, parent, "Child")
    await c.empty_folder(parent, delete_type="HardDelete", delete_subfolders=True)
    (gone,) = await c.get_folder(child)
    assert gone.get("ResponseClass") == "Error"
