"""CreateFolder refuses the read-only folder elements ([MS-OXWSFOLD] 2.2.4.1, R73 / R76 /
R80 / R83; [MS-OXWSMTGS] R1338): ErrorInvalidPropertySet, and no folder is made."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncIterator[EwsClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cf.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield EwsClient(http, username="alice@example.com", password="pw")
    finally:
        await http.close()


async def _create(c: EwsClient, name: str, extra: str) -> str:
    body = (
        '<m:CreateFolder><m:ParentFolderId><t:DistinguishedFolderId Id="msgfolderroot"/>'
        f"</m:ParentFolderId><m:Folders><t:Folder><t:DisplayName>{name}</t:DisplayName>{extra}"
        "</t:Folder></m:Folders></m:CreateFolder>"
    )
    response = await c.call(body)
    (message,) = response.findall(
        f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateFolderResponseMessage"
    )
    return message.findtext(f"{{{NS_M}}}ResponseCode") or ""


@pytest.mark.parametrize(
    "extra",
    [
        "<t:TotalCount>3</t:TotalCount>",
        "<t:ChildFolderCount>1</t:ChildFolderCount>",
        "<t:EffectiveRights><t:CreateAssociated>true</t:CreateAssociated></t:EffectiveRights>",
        "<t:ManagedFolderInformation><t:CanDelete>true</t:CanDelete></t:ManagedFolderInformation>",
    ],
)
async def test_a_read_only_element_is_refused_and_nothing_is_created(
    client: EwsClient, extra: str
) -> None:
    assert await _create(client, "Q2 ro", extra) == "ErrorInvalidPropertySet"
    assert await _create(client, "Q2 ro", "") == "NoError"  # the name was never taken
