"""UpdateItem / UpdateFolder: one property per change description.

[MS-OXWSCDATA] 2.2.5.24 ``ErrorIncorrectUpdatePropertyCount``: each
change description of an UpdateItem or UpdateFolder call MUST list only one property to be updated.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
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


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'r6i.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _created(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    item = next(iter(items), None)
    assert item is not None, "no item in <m:Items>"
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _item_ref(item: Element) -> str:
    """The t:ItemId (Id + ChangeKey) a client echoes back in an UpdateItem."""
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id") and node.get("ChangeKey")
    ident, key = quoteattr(node.get("Id") or ""), quoteattr(node.get("ChangeKey") or "")
    return f"<t:ItemId Id={ident} ChangeKey={key}/>"


# --------------------------------------------------------------------------- #
# ErrorIncorrectUpdatePropertyCount
# --------------------------------------------------------------------------- #


def _update_with(item_ref: str, directive_inner: str, *, field_uri: str = "item:Subject") -> str:
    return (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        f"<m:ItemChanges><t:ItemChange>{item_ref}<t:Updates>"
        f"<t:SetItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/>{directive_inner}"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def _update_code(ews_client: EwsClient, body: str) -> str:
    response = await ews_client.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    return _code(message)


async def test_update_item_with_two_properties_in_one_change_description(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_item("SaveOnly", subject="Original", body="Body")
    item_id = _item_id(_created(created))
    item_ref = _item_ref(_created(created))

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.updateitem"):
        code = await _update_code(
            ews_client,
            _update_with(
                item_ref,
                "<t:Message><t:Subject>Secret new</t:Subject>"
                '<t:Body BodyType="Text">Secret body</t:Body></t:Message>',
            ),
        )
    assert code == "ErrorIncorrectUpdatePropertyCount"
    assert "ErrorIncorrectUpdatePropertyCount" in caplog.text and "Secret" not in caplog.text

    (unchanged,) = await ews_client.get_item(item_id)
    subject = _created(unchanged).find(_t("Subject"))
    assert subject is not None and subject.text == "Original"

    # One property per change description is the rule, and it still works.
    assert (
        await _update_code(
            ews_client, _update_with(item_ref, "<t:Message><t:Subject>New</t:Subject></t:Message>")
        )
        == "NoError"
    )


async def test_update_item_count_rule_also_covers_append(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_item("SaveOnly", subject="S", body="Body")
    item_ref = _item_ref(_created(created))
    body = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        f"<m:ItemChanges><t:ItemChange>{item_ref}<t:Updates>"
        '<t:AppendToItemField><t:FieldURI FieldURI="item:Body"/><t:Message>'
        '<t:Body BodyType="Text">more</t:Body><t:Subject>and this</t:Subject></t:Message>'
        "</t:AppendToItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    assert await _update_code(ews_client, body) == "ErrorIncorrectUpdatePropertyCount"


async def test_update_folder_with_two_properties_in_one_change_description(
    ews: Fixture,
) -> None:
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_folder("inbox", "Projects")
    folder = created.find(f"{_m('Folders')}/{_t('Folder')}/{_t('FolderId')}")
    assert folder is not None
    ident, key = quoteattr(folder.get("Id") or ""), quoteattr(folder.get("ChangeKey") or "")
    folder_ref = f"<t:FolderId Id={ident} ChangeKey={key}/>"

    def update(typed_inner: str) -> str:
        return (
            "<m:UpdateFolder><m:FolderChanges><t:FolderChange>"
            f"{folder_ref}<t:Updates><t:SetFolderField>"
            f'<t:FieldURI FieldURI="folder:DisplayName"/><t:Folder>{typed_inner}</t:Folder>'
            "</t:SetFolderField></t:Updates></t:FolderChange></m:FolderChanges></m:UpdateFolder>"
        )

    response = await ews_client.call(
        update("<t:DisplayName>Renamed</t:DisplayName><t:FolderClass>IPF.Note</t:FolderClass>")
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateFolderResponseMessage')}")
    assert _code(message) == "ErrorIncorrectUpdatePropertyCount"

    response = await ews_client.call(update("<t:DisplayName>Renamed</t:DisplayName>"))
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateFolderResponseMessage')}")
    assert _code(message) == "NoError"
