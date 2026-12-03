"""PIM (Notes, Contacts) Sync tests: server->client and client->server round-trips."""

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
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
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


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


def _folder(session: Session, role: SpecialFolder) -> Folder:
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
    )
    assert folder is not None
    return folder


async def test_note_syncs_to_client(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        notes = _folder(session, SpecialFolder.NOTES)
        create_item(
            session,
            folder=notes,
            message_class="IPM.StickyNote",
            subject="Shopping list",
            native_body_type=1,
            body="milk, eggs",
        )
    fid = _fid(factory, SpecialFolder.NOTES)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1)
    app = _child(result, "Commands", "Add", "ApplicationData")
    assert _text(app, "Subject") == "Shopping list"
    assert "milk, eggs" in _text(_child(app, "Body"), "Data")


async def test_client_creates_a_note(eas: Fixture) -> None:
    factory, client = eas
    fid = _fid(factory, SpecialFolder.NOTES)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Notes", "Subject", text="From phone"))
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="typed on device"))
    result = await eas_client.sync_add(fid, key, "cli-note-1", app)

    responses = result.find("Responses")
    assert responses is not None
    add_resp = responses.find("Add")
    assert add_resp is not None
    assert _text(add_resp, "ClientId") == "cli-note-1"
    assert _text(add_resp, "Status") == "1"

    with session_scope(factory) as session:
        note = session.scalar(select(Item).where(Item.message_class == "IPM.StickyNote"))
        assert note is not None
        assert note.subject == "From phone"
        assert note.body == "typed on device"


async def test_client_creates_and_edits_a_contact(eas: Fixture) -> None:
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FirstName", text="Carol"))
    app.add(Element("Contacts", "LastName", text="Jones"))
    app.add(Element("Contacts", "Email1Address", text="carol@example.net"))
    app.add(Element("Contacts", "MobilePhoneNumber", text="+15551234567"))
    result = await eas_client.sync_add(fid, key, "cli-c1", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    # Re-prime and sync back down: the contact serializes with its fields.
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    app_out = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(app_out, "FirstName") == "Carol"
    assert _text(app_out, "Email1Address") == "carol@example.net"
    assert _text(app_out, "MobilePhoneNumber") == "+15551234567"

    # Edit the contact (client Change). Sync Change is replace semantics
    # ([MS-ASCMD] R879): a real client resends the whole item, because any
    # in-schema property it omits would be actively deleted by the server.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Contacts", "FirstName", text="Carol"))
    change_app.add(Element("Contacts", "LastName", text="Smith"))  # changed surname
    change_app.add(Element("Contacts", "Email1Address", text="carol@example.net"))
    change_app.add(Element("Contacts", "MobilePhoneNumber", text="+15551234567"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, key0, commands=commands, body_type=1)

    with session_scope(factory) as session:
        contact = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert contact is not None
        props = {p.prop_key: p.value_text for p in contact.properties}
        assert props["eas:Contacts:LastName"] == "Smith"
        assert props["eas:Contacts:MobilePhoneNumber"] == "+15551234567"  # resent -> kept


async def test_sync_conversation_mode_on_contacts_returns_root_status_4(eas: Fixture) -> None:
    """S19_TC08 mirror ([MS-ASCMD] R2117): ConversationMode on a collection
    that does not store email fails the whole Sync with root Status 4."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "Options")).add(Element("AirSync", "FilterType", text="1"))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="1"))
    collection.add(Element("AirSync", "ConversationMode", text="1"))
    response = await eas_client.send("Sync", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_sync_add_response_echoes_request_class(eas: Fixture) -> None:
    """S19_TC50 mirror ([MS-ASCMD] R941/R9945): when the request's Add carries
    an airsync:Class, the Responses>Add echoes it — as its first child, per the
    response schema. An Add without Class gains none."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.NOTES)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    def note_add(client_id: str, subject: str, with_class: bool) -> Element:
        commands = Element("AirSync", "Commands")
        add = commands.add(Element("AirSync", "Add"))
        if with_class:
            add.add(Element("AirSync", "Class", text="Calendar"))  # the suite's odd-but-legal echo
        add.add(Element("AirSync", "ClientId", text=client_id))
        app = add.add(Element("AirSync", "ApplicationData"))
        app.add(Element("Notes", "Subject", text=subject))
        app.add(Element("Notes", "MessageClass", text="IPM.StickyNote"))
        return commands

    result = await eas_client.sync(fid, key, commands=note_add("cls-1", "note one", True))
    add_resp = _child(result, "Responses", "Add")
    assert [c.tag for c in add_resp.children] == ["Class", "ClientId", "ServerId", "Status"]
    assert _text(add_resp, "Class") == "Calendar"
    assert _text(add_resp, "Status") == "1"

    key = _text(result, "SyncKey")
    plain = await eas_client.sync(fid, key, commands=note_add("cls-2", "note two", False))
    add_resp = _child(plain, "Responses", "Add")
    assert [c.tag for c in add_resp.children] == ["ClientId", "ServerId", "Status"]
