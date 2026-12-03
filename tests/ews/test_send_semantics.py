"""q1-03: CreateItem SendAndSaveCopy returns no item; SendItem of a recipient-less draft fails.

[MS-OXWSMSG] 2.2.5.1 SendAndSaveCopy ("an item identifier is not returned"; the copy is saved in the
folder the request names) and 2.2.4.3 ToRecipients ("required for sending"; MS-OXWSMSG S01_TC04,
S05_TC01). Mac Mail sends SendOnly + SaveOnly and is not affected.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'q1send.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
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


async def _one(client: TestClient, body: str, kind: str) -> Element:
    response = await EwsClient(
        client, username=ALICE, password="pw", version="Exchange2013_SP1"
    ).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m(kind + 'ResponseMessage')}")
    return message


async def test_send_and_save_copy_returns_no_item_and_files_the_copy(ews: Fixture) -> None:
    factory, client = ews
    created = await _one(
        client,
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:SavedItemFolderId>'
        '<t:DistinguishedFolderId Id="inbox"/></m:SavedItemFolderId><m:Items><t:Message>'
        f"<t:Subject>copy me</t:Subject><t:ToRecipients><t:Mailbox><t:EmailAddress>{BOB}"
        "</t:EmailAddress></t:Mailbox></t:ToRecipients></t:Message></m:Items></m:CreateItem>",
        "CreateItem",
    )
    assert created.get("ResponseClass") == "Success"
    items = created.find(_m("Items"))
    assert items is not None and len(items) == 0  # no item identifier is returned
    with session_scope(factory) as session:
        subjects = [i.subject for i in session.scalars(select(Item))]
        assert "copy me" in subjects  # the copy was saved where the request said


async def test_send_item_of_a_draft_without_recipients_fails_and_keeps_the_draft(
    ews: Fixture,
) -> None:
    factory, client = ews
    created = await _one(
        client,
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:Message>'
        f"<t:Subject>no one</t:Subject><t:Sender><t:Mailbox><t:EmailAddress>{ALICE}"
        "</t:EmailAddress></t:Mailbox></t:Sender></t:Message></m:Items></m:CreateItem>",
        "CreateItem",
    )
    item_id = created.find(f"{_m('Items')}/*/{_t('ItemId')}")
    assert item_id is not None
    sent = await _one(
        client,
        '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
        f'<t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds><m:SavedItemFolderId>'
        '<t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId></m:SendItem>',
        "SendItem",
    )
    assert sent.get("ResponseClass") == "Error"
    assert sent.findtext(_m("ResponseCode")) == "ErrorMissingRecipients"
    # The draft survives, so the client can delete it (S05_TC01 does).
    deleted = await _one(
        client,
        '<m:DeleteItem DeleteType="HardDelete"><m:ItemIds>'
        f'<t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds></m:DeleteItem>',
        "DeleteItem",
    )
    assert deleted.get("ResponseClass") == "Success"
