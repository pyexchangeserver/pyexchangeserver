"""q1-02: IsDraft / IsUnmodified / DisplayTo / DisplayCc on t:Message ([MS-OXWSCORE] 2.2.4.24).

MS-OXWSCORE S04_TC21: a message saved (not sent) into the Inbox is a draft and modified; a
delivered one is not a draft and is unmodified; DisplayTo / DisplayCc are the "; "-joined display
names of the To / Cc recipients, in order.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'q1flags.db'}")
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


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw", version="Exchange2013_SP1")


async def _call(client: TestClient, body: str, kind: str) -> Element:
    response = await _ews(client).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m(kind + 'ResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


async def _get(client: TestClient, item_id: str) -> Element:
    return await _call(
        client,
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>',
        "GetItem",
    )


async def _save_to(client: TestClient, folder: str) -> str:
    created = await _call(
        client,
        '<m:CreateItem MessageDisposition="SaveOnly"><m:SavedItemFolderId>'
        f'<t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId><m:Items><t:Message>'
        "<t:Subject>ItemSaveOnly</t:Subject><t:ToRecipients>"
        f"<t:Mailbox><t:EmailAddress>{BOB}</t:EmailAddress></t:Mailbox>"
        f"<t:Mailbox><t:EmailAddress>{ALICE}</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        "<t:CcRecipients>"
        f"<t:Mailbox><t:EmailAddress>{ALICE}</t:EmailAddress></t:Mailbox>"
        f"<t:Mailbox><t:EmailAddress>{BOB}</t:EmailAddress></t:Mailbox></t:CcRecipients>"
        "</t:Message></m:Items></m:CreateItem>",
        "CreateItem",
    )
    node = created.find(_t("ItemId"))
    assert node is not None
    return node.get("Id") or ""


def _deliver(factory: sessionmaker[Session]) -> str:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = "Delivered"
    msg["Message-ID"] = "<q1@example.net>"
    msg["Date"] = "Tue, 13 Oct 2026 10:00:00 +0000"
    msg.set_content("Hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, msg.as_bytes())
        return encode_item_id(mailbox.id, item.mid)


async def test_a_message_saved_unsent_into_the_inbox_is_a_modified_draft(ews: Fixture) -> None:
    _, client = ews
    item = await _get(client, await _save_to(client, "inbox"))
    assert item.findtext(_t("IsDraft")) == "true"
    assert item.findtext(_t("IsUnmodified")) == "false"
    assert item.findtext(_t("DisplayTo")) == "Bob Builder; Alice Example"
    assert item.findtext(_t("DisplayCc")) == "Alice Example; Bob Builder"


async def test_a_message_saved_into_drafts_is_a_draft(ews: Fixture) -> None:
    _, client = ews
    item = await _get(client, await _save_to(client, "drafts"))
    assert item.findtext(_t("IsDraft")) == "true"
    assert item.findtext(_t("IsUnmodified")) == "false"


async def test_a_delivered_message_is_not_a_draft_and_is_unmodified(ews: Fixture) -> None:
    factory, client = ews
    item = await _get(client, _deliver(factory))
    assert item.findtext(_t("IsDraft")) == "false"
    assert item.findtext(_t("IsUnmodified")) == "true"


async def test_a_read_toggle_keeps_it_unmodified_an_edit_does_not(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory)

    async def update(field: str, element: str) -> None:
        await _call(
            client,
            '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
            f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item_id}"/><t:Updates><t:SetItemField>'
            f'<t:FieldURI FieldURI="{field}"/><t:Message>{element}</t:Message>'
            "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>",
            "UpdateItem",
        )

    await update("message:IsRead", "<t:IsRead>true</t:IsRead>")
    assert (await _get(client, item_id)).findtext(_t("IsUnmodified")) == "true"
    await update("item:Subject", "<t:Subject>Edited</t:Subject>")
    after = await _get(client, item_id)
    assert after.findtext(_t("IsUnmodified")) == "false"
    assert after.findtext(_t("IsDraft")) == "false"
