"""GetItemEstimate and ItemOperations (item + attachment fetch) tests."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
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
    Folder,
    Item,
    ItemTombstone,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


def _message_with_attachment() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "With file"
    msg.set_content("See attached.")
    msg.add_attachment(
        b"file-bytes-here", maintype="application", subtype="octet-stream", filename="doc.bin"
    )
    return msg.as_bytes()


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


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return str(fid)


async def test_get_item_estimate_counts_pending(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for i in range(3):
            m = EmailMessage()
            m["From"] = "b@x.net"
            m["To"] = "alice@example.com"
            m["Subject"] = f"m{i}"
            m.set_content("x")
            deliver(session, mailbox, m.as_bytes())
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    estimate = await eas_client.get_item_estimate(fid, key)
    assert _text(estimate, "Status") == "1"
    collection = estimate.find("Collection")
    assert collection is not None
    assert _text(collection, "Estimate") == "3"


async def test_fetch_item_returns_full_body(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        m = EmailMessage()
        m["From"] = "b@x.net"
        m["To"] = "alice@example.com"
        m["Subject"] = "Fetch me"
        m.set_content("full body content")
        deliver(session, mailbox, m.as_bytes())
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1, truncation_size=1)
    commands = result.find("Commands")
    assert commands is not None
    server_id = _text(_child(commands, "Add"), "ServerId")

    fetch = await eas_client.fetch_item(fid, server_id, body_type=1)
    assert _text(fetch, "Status") == "1"
    props = fetch.find("Properties")
    assert props is not None
    body = props.find("Body")
    assert body is not None
    assert _text(body, "Data").strip() == "full body content"  # untruncated on fetch


async def test_fetch_attachment_returns_bytes(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message_with_attachment())
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1)
    app = _child(result, "Commands", "Add", "ApplicationData")
    attachment = _child(app, "Attachments", "Attachment")
    file_ref = _text(attachment, "FileReference")

    fetch = await eas_client.fetch_attachment(file_ref)
    assert _text(fetch, "Status") == "1"
    data = _text(_child(fetch, "Properties"), "Data")
    assert base64.b64decode(data) == b"file-bytes-here"


def _assert_fetch_child_order(fetch: Element) -> None:
    """Pin the ItemOperations response Fetch to its XSD xs:sequence: Status
    first, then CollectionId/ServerId/Class, then FileReference, then
    Properties (the batch-2 regression put FileReference before Status)."""
    order = ["Status", "CollectionId", "ServerId", "LongId", "Class", "FileReference", "Properties"]
    tags = [c.tag for c in fetch.children]
    assert tags and tags[0] == "Status"
    positions = [order.index(t) for t in tags if t in order]
    assert positions == sorted(positions), f"Fetch children out of XSD order: {tags}"


async def test_fetch_responses_follow_xsd_sequence(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message_with_attachment())
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1)
    add = _child(result, "Commands", "Add")
    server_id = _text(add, "ServerId")
    file_ref = _text(_child(add, "ApplicationData", "Attachments", "Attachment"), "FileReference")

    good = await eas_client.fetch_attachment(file_ref)
    assert _text(good, "Status") == "1"
    _assert_fetch_child_order(good)

    # Unknown attachment number -> Status 15, still Status before FileReference.
    missing = await eas_client.fetch_attachment(f"{file_ref.split(':', 1)[0]}:99")
    assert _text(missing, "Status") == "15"
    _assert_fetch_child_order(missing)

    # Unparseable file reference -> Status 15 (invalid attachment id), not 2:
    # [MS-ASCMD] R4166, S08_TC17 sends the literal "InvalidAttachmentID".
    malformed = await eas_client.fetch_attachment("not-a-ref")
    assert _text(malformed, "Status") == "15"
    _assert_fetch_child_order(malformed)

    item = await eas_client.fetch_item(fid, server_id, body_type=1)
    assert _text(item, "Status") == "1"
    _assert_fetch_child_order(item)


async def test_fetch_with_range_option_returns_command_status_2(eas: Fixture) -> None:
    """Range is not a valid Fetch option for a Mailbox-store item: the command
    answers with a top-level Status 2 ([MS-ASCMD] R3547, the MSASCMD_S08_TC02
    shape), not a per-Fetch error."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=fid))
    fetch.add(Element("AirSync", "ServerId", text=""))
    fetch.add(Element("ItemOperations", "Options")).add(Element("ItemOperations", "Range"))

    response = await eas_client.send("ItemOperations", request)
    assert response is not None
    assert _text(response, "Status") == "2"
    assert response.find("Response") is None


def _role_fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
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


def _gie_request(
    collection_id: str, sync_key: str, *, options: list[Element] | None = None
) -> Element:
    request = Element("GetItemEstimate", "GetItemEstimate")
    collection = request.add(Element("GetItemEstimate", "Collections")).add(
        Element("GetItemEstimate", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=sync_key))
    collection.add(Element("GetItemEstimate", "CollectionId", text=collection_id))
    for option in options or []:
        collection.add(option)
    return request


def _class_option(name: str) -> Element:
    option = Element("AirSync", "Options")
    option.add(Element("AirSync", "Class", text=name))
    return option


async def test_get_item_estimate_on_recipient_info_cache(eas: Fixture) -> None:
    """S07_TC08 mirror ([MS-ASCMD] R3272): GetItemEstimate against the virtual
    RI collection succeeds — even with duplicate MaxItems options — and the
    cache always estimates zero."""
    _factory, client = eas
    eas_client = _client(client)
    primed = await eas_client.sync("RI", "0")
    key = _text(primed, "SyncKey")

    option = Element("AirSync", "Options")
    option.add(Element("AirSync", "MaxItems", text="2"))
    option.add(Element("AirSync", "MaxItems", text="3"))
    response = await eas_client.send("GetItemEstimate", _gie_request("RI", key, options=[option]))
    assert response is not None
    result = _child(response, "Response")
    assert [c.tag for c in result.children] == ["Status", "Collection"]
    assert _text(result, "Status") == "1"
    collection = _child(result, "Collection")
    assert [c.tag for c in collection.children] == ["CollectionId", "Estimate"]
    assert _text(collection, "CollectionId") == "RI"
    assert _text(collection, "Estimate") == "0"


async def test_get_item_estimate_sync_key_zero_returns_status_3(eas: Fixture) -> None:
    """S07_TC10 mirror ([MS-ASCMD] R4139/R4140): GetItemEstimate with SyncKey 0
    (no priming Sync first) -> per-Response Status 3, no Collection."""
    factory, client = eas
    fid = _inbox_fid(factory)
    response = await _client(client).send("GetItemEstimate", _gie_request(fid, "0"))
    assert response is not None
    result = _child(response, "Response")
    assert [c.tag for c in result.children] == ["Status"]
    assert _text(result, "Status") == "3"


async def test_get_item_estimate_key_of_other_collection_returns_status_4(eas: Fixture) -> None:
    """S07_TC12 mirror ([MS-ASCMD] R4594): a well-formed SyncKey minted for a
    DIFFERENT collection is not the one the next Sync of this collection
    expects -> per-Response Status 4."""
    factory, client = eas
    eas_client = _client(client)
    contacts = _role_fid(factory, SpecialFolder.CONTACTS)
    contacts_key = _text(await eas_client.sync(contacts, "0"), "SyncKey")
    inbox = _inbox_fid(factory)
    await eas_client.sync(inbox, "0")

    response = await eas_client.send("GetItemEstimate", _gie_request(inbox, contacts_key))
    assert response is not None
    result = _child(response, "Response")
    assert [c.tag for c in result.children] == ["Status"]
    assert _text(result, "Status") == "4"


async def test_get_item_estimate_conversation_mode_on_contacts_returns_103(eas: Fixture) -> None:
    """S07_TC13 mirror ([MS-ASCMD] R2100): ConversationMode on a collection
    that does not store email -> per-Response Status 103, before any SyncKey
    validation (the suite sends it without ever having synced)."""
    factory, client = eas
    fid = _role_fid(factory, SpecialFolder.CONTACTS)
    request = _gie_request(fid, "0")
    _child(request, "Collections", "Collection").add(
        Element("AirSync", "ConversationMode", text="1")
    )
    response = await _client(client).send("GetItemEstimate", request)
    assert response is not None
    result = _child(response, "Response")
    assert [c.tag for c in result.children] == ["Status"]
    assert _text(result, "Status") == "103"


async def test_get_item_estimate_email_and_sms_classes_succeed(eas: Fixture) -> None:
    """S07_TC14 mirror ([MS-ASCMD] R907): Email and SMS are the one class pair
    that may be estimated together -> per-Response Status 1."""
    factory, client = eas
    inbox = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(inbox, "0"), "SyncKey")

    request = _gie_request(inbox, key, options=[_class_option("Email"), _class_option("SMS")])
    response = await eas_client.send("GetItemEstimate", request)
    assert response is not None
    result = _child(response, "Response")
    assert _text(result, "Status") == "1"
    assert _text(_child(result, "Collection"), "Estimate") == "0"


async def test_get_item_estimate_other_class_combination_returns_root_4(eas: Fixture) -> None:
    """S07_TC16 mirror ([MS-ASCMD] R908): any other class combination fails the
    entire command — ROOT Status 4, no Response elements."""
    factory, client = eas
    inbox = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(inbox, "0"), "SyncKey")

    request = _gie_request(inbox, key, options=[_class_option("Tasks"), _class_option("Contacts")])
    response = await eas_client.send("GetItemEstimate", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


# --------------------------------------------------------------------------- #
# ItemOperations EmptyFolderContents ([MS-ASCMD] 2.2.3.53)
# --------------------------------------------------------------------------- #


def _deliver_n(factory: sessionmaker[Session], count: int) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for i in range(count):
            m = EmailMessage()
            m["From"] = "b@x.net"
            m["To"] = "alice@example.com"
            m["Subject"] = f"m{i}"
            m.set_content("x")
            deliver(session, mailbox, m.as_bytes())


def _efc_request(collection_id: str, *, delete_subfolders: bool = False) -> Element:
    request = Element("ItemOperations", "ItemOperations")
    efc = request.add(Element("ItemOperations", "EmptyFolderContents"))
    efc.add(Element("AirSync", "CollectionId", text=collection_id))
    if delete_subfolders:
        options = efc.add(Element("ItemOperations", "Options"))
        options.add(Element("ItemOperations", "DeleteSubFolders"))
    return request


async def test_empty_folder_contents_deletes_items_and_syncs_deletes(eas: Fixture) -> None:
    factory, client = eas
    _deliver_n(factory, 2)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    # Sync past the two Adds so the following Sync can report their Deletes.
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")

    response = await eas_client.send("ItemOperations", _efc_request(fid))
    assert response is not None
    assert _text(response, "Status") == "1"  # root command stays 1
    efc = _child(response, "Response", "EmptyFolderContents")
    assert [c.tag for c in efc.children] == ["Status", "CollectionId"]
    assert _text(efc, "Status") == "1"
    assert _text(efc, "CollectionId") == fid

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == int(fid))
        )
        assert inbox is not None
        assert session.scalars(select(Item).where(Item.folder_id == inbox.id)).all() == []
        tombs = session.scalars(
            select(ItemTombstone).where(ItemTombstone.folder_fid == int(fid))
        ).all()
        assert len(tombs) == 2

    synced = await eas_client.sync(fid, key, body_type=1)
    commands = synced.find("Commands")
    assert commands is not None
    assert [c.tag for c in commands.children] == ["Delete", "Delete"]


async def test_empty_folder_contents_unknown_collection_returns_status_6(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = _client(client)
    for bad in ("999999", "not-a-fid"):
        response = await eas_client.send("ItemOperations", _efc_request(bad))
        assert response is not None
        assert _text(response, "Status") == "1"  # root stays 1
        efc = _child(response, "Response", "EmptyFolderContents")
        assert _text(efc, "Status") == "6"
        assert _text(efc, "CollectionId") == bad


async def test_fetch_and_empty_folder_contents_in_one_request(eas: Fixture) -> None:
    factory, client = eas
    _deliver_n(factory, 1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")

    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=fid))
    fetch.add(Element("AirSync", "ServerId", text=server_id))
    fetch.add(Element("ItemOperations", "Options")).add(
        Element("AirSyncBase", "BodyPreference")
    ).add(Element("AirSyncBase", "Type", text="1"))
    efc = request.add(Element("ItemOperations", "EmptyFolderContents"))
    efc.add(Element("AirSync", "CollectionId", text=fid))

    response = await eas_client.send("ItemOperations", request)
    assert response is not None
    responses = _child(response, "Response")
    # ItemOperationsResponse.xsd orders Response as Move*, EmptyFolderContents*, Fetch*, whatever
    # order the operations were sent in (and ran in: the Fetch below still saw the item).
    assert [c.tag for c in responses.children] == ["EmptyFolderContents", "Fetch"]
    assert _text(_child(responses, "Fetch"), "Status") == "1"  # Fetch ran before the empty
    assert _text(_child(responses, "EmptyFolderContents"), "Status") == "1"


async def test_empty_folder_contents_delete_subfolders_keeps_distinguished(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        create_folder(session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Plain")
        create_folder(
            session,
            mailbox_id=mailbox.id,
            parent_fid=inbox.fid,
            display_name="Distinguished",
            special_role="_test_distinguished",
        )
    fid = _inbox_fid(factory)

    response = await _client(client).send(
        "ItemOperations", _efc_request(fid, delete_subfolders=True)
    )
    assert response is not None
    assert _text(_child(response, "Response", "EmptyFolderContents"), "Status") == "1"

    with session_scope(factory) as session:
        remaining = {
            f.display_name
            for f in session.scalars(select(Folder).where(Folder.parent_fid == int(fid))).all()
        }
        assert "Distinguished" in remaining
        assert "Plain" not in remaining


# --------------------------------------------------------------------------- #
# ItemOperations Fetch by search:LongId
# --------------------------------------------------------------------------- #


def _deliver_to(
    factory: sessionmaker[Session], address: str, subject: str, content: str
) -> tuple[str, str]:
    """Deliver one message to ``address``'s mailbox; return (fid, mid) as text."""
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == address)
        )
        assert mailbox is not None
        m = EmailMessage()
        m["From"] = "b@x.net"
        m["To"] = address
        m["Subject"] = subject
        m.set_content(content)
        deliver(session, mailbox, m.as_bytes())
        row = session.execute(
            select(Folder.fid, Item.mid)
            .join(Folder, Item.folder_id == Folder.id)
            .where(Item.mailbox_id == mailbox.id, Item.subject == subject)
        ).one()
        return str(row.fid), str(row.mid)


def _longid_fetch_request(long_id: str) -> Element:
    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("Search", "LongId", text=long_id))
    options = fetch.add(Element("ItemOperations", "Options"))
    options.add(Element("AirSyncBase", "BodyPreference")).add(
        Element("AirSyncBase", "Type", text="1")
    )
    return request


async def test_fetch_by_longid_returns_unsynced_item(eas: Fixture) -> None:
    """A LongId-keyed Fetch resolves an item the device never synced (the
    "continue search on server" tap) and echoes the LongId in place of the
    CollectionId/ServerId pair, keeping Status -> LongId -> Class -> Properties
    (the ItemOperationsResponse XSD sequence with search:LongId)."""
    factory, client = eas
    fid, mid = _deliver_to(factory, "alice@example.com", "Tap to open", "search hit body")
    long_id = f"{fid}:{mid}"

    response = await _client(client).send("ItemOperations", _longid_fetch_request(long_id))
    assert response is not None
    assert _text(response, "Status") == "1"
    fetch = _child(response, "Response", "Fetch")
    assert [c.tag for c in fetch.children] == ["Status", "LongId", "Class", "Properties"]
    _assert_fetch_child_order(fetch)
    assert _text(fetch, "Status") == "1"
    assert _text(fetch, "LongId") == long_id
    assert _text(fetch, "Class") == "Email"
    body = _child(fetch, "Properties", "Body")
    assert _text(body, "Data").strip() == "search hit body"


async def test_fetch_by_longid_malformed_returns_status_6(eas: Fixture) -> None:
    """No colon, a non-numeric mid tail (split-1 tolerates "1:2:3" into mid
    "2:3"), and a non-numeric fid all degrade to the per-op Status 6 — HTTP
    200, never a 500."""
    _factory, client = eas
    eas_client = _client(client)
    for bad in ("junk", "1:2:3", "a:b"):
        response = await eas_client.send("ItemOperations", _longid_fetch_request(bad))
        assert response is not None
        assert _text(response, "Status") == "1"  # root stays 1
        fetch = _child(response, "Response", "Fetch")
        assert [c.tag for c in fetch.children] == ["Status"]
        assert _text(fetch, "Status") == "6"


async def test_fetch_by_longid_unknown_fid_or_mid_returns_status_6(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = _deliver_to(factory, "alice@example.com", "known", "x")
    eas_client = _client(client)
    for bad in (f"999999:{mid}", f"{fid}:999999"):
        response = await eas_client.send("ItemOperations", _longid_fetch_request(bad))
        assert response is not None
        fetch = _child(response, "Response", "Fetch")
        assert _text(fetch, "Status") == "6"


async def test_fetch_by_longid_other_mailbox_returns_status_6(eas: Fixture) -> None:
    """The LongId feeds the same mailbox-scoped resolve chain as
    CollectionId/ServerId: another user's valid fid:mid is Status 6 for the
    caller (no cross-mailbox leak) while the owner fetches it fine."""
    factory, client = eas
    with session_scope(factory) as session:
        create_user(session, "bob@example.net", "pw")
    fid, mid = _deliver_to(factory, "bob@example.net", "bobs mail", "bob body")
    long_id = f"{fid}:{mid}"

    owner = EasClient(client, username="bob@example.net", password="pw")
    owned = await owner.send("ItemOperations", _longid_fetch_request(long_id))
    assert owned is not None
    assert _text(_child(owned, "Response", "Fetch"), "Status") == "1"

    stranger = await _client(client).send("ItemOperations", _longid_fetch_request(long_id))
    assert stranger is not None
    fetch = _child(stranger, "Response", "Fetch")
    assert [c.tag for c in fetch.children] == ["Status"]
    assert _text(fetch, "Status") == "6"


async def test_fetch_by_serverid_shape_unchanged(eas: Fixture) -> None:
    """The ServerId+CollectionId path stays byte-identical: same five children
    in the same order, no LongId element anywhere."""
    factory, client = eas
    _deliver_n(factory, 1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")

    fetch = await eas_client.fetch_item(fid, server_id, body_type=1)
    assert [c.tag for c in fetch.children] == [
        "Status",
        "CollectionId",
        "ServerId",
        "Class",
        "Properties",
    ]
    assert _text(fetch, "Status") == "1"
    assert _text(fetch, "CollectionId") == fid
    assert _text(fetch, "ServerId") == server_id


async def test_fetch_with_serverid_and_longid_serverid_wins(eas: Fixture) -> None:
    """A Fetch carrying BOTH keys is answered by the ServerId path (additive
    rule): the response echoes CollectionId/ServerId — not the LongId — and
    serves the ServerId's item."""
    factory, client = eas
    _deliver_to(factory, "alice@example.com", "served", "serverid body")
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    other_fid, other_mid = _deliver_to(factory, "alice@example.com", "decoy", "longid body")

    request = Element("ItemOperations", "ItemOperations")
    fetch_el = request.add(Element("ItemOperations", "Fetch"))
    fetch_el.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch_el.add(Element("AirSync", "CollectionId", text=fid))
    fetch_el.add(Element("AirSync", "ServerId", text=server_id))
    fetch_el.add(Element("Search", "LongId", text=f"{other_fid}:{other_mid}"))
    options = fetch_el.add(Element("ItemOperations", "Options"))
    options.add(Element("AirSyncBase", "BodyPreference")).add(
        Element("AirSyncBase", "Type", text="1")
    )

    response = await eas_client.send("ItemOperations", request)
    assert response is not None
    fetch = _child(response, "Response", "Fetch")
    assert [c.tag for c in fetch.children] == [
        "Status",
        "CollectionId",
        "ServerId",
        "Class",
        "Properties",
    ]
    assert _text(fetch, "ServerId") == server_id
    body = _child(fetch, "Properties", "Body")
    assert _text(body, "Data").strip() == "serverid body"


async def test_empty_folder_contents_keeps_associated_items(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        create_item(session, folder=inbox, subject="normal")
        create_item(session, folder=inbox, subject="fai", is_associated=True)
    fid = _inbox_fid(factory)

    response = await _client(client).send("ItemOperations", _efc_request(fid))
    assert response is not None
    assert _text(_child(response, "Response", "EmptyFolderContents"), "Status") == "1"

    with session_scope(factory) as session:
        subjects = {i.subject for i in session.scalars(select(Item)).all()}
        assert subjects == {"fai"}  # the FAI item survives, the normal one is gone


# --- per-operation status edges (MS-ASCMD S08_TC03 / TC18 / TC20, MS-ASAIRS S03_TC01) -----


def _fetch_el(fid: str | None, **children: str) -> Element:
    fetch = Element("ItemOperations", "Fetch")
    namespaces = {"FileReference": "AirSyncBase", "ServerId": "AirSync"}
    for tag, value in children.items():
        fetch.add(Element(namespaces.get(tag, "ItemOperations"), tag, text=value))
    if fid is not None:
        fetch.add(Element("AirSync", "CollectionId", text=fid))
    return fetch


def _item_operations(*operations: Element) -> Element:
    request = Element("ItemOperations", "ItemOperations")
    for operation in operations:
        request.add(operation)
    return request


async def test_fetch_from_an_unknown_store_is_status_9(eas: Fixture) -> None:
    """[MS-ASCMD] 2.2.3.177.8 Status 9 (R4161, S08_TC03): the Fetch fails, the request does not."""
    factory, client = eas
    fid = _inbox_fid(factory)
    request = _item_operations(
        _fetch_el(fid, Store="InvalidStore"),
        _fetch_el(fid, Store="Mailbox"),  # an unresolvable item: its own Status 6
    )
    response = await _client(client).send("ItemOperations", request)
    assert response is not None
    assert _text(response, "Status") == "1"
    fetches = [c for c in _child(response, "Response").children if c.tag == "Fetch"]
    assert [_text(f, "Status") for f in fetches] == ["9", "6"]
    assert [c.tag for c in fetches[0].children] == ["Status"]


async def test_store_names_are_case_insensitive_and_documentlibrary_is_declined(
    eas: Fixture,
) -> None:
    factory, client = eas
    fid = _inbox_fid(factory)
    request = _item_operations(
        _fetch_el(fid, Store="MAILBOX", ServerId="999"),
        _fetch_el(None, Store="DocumentLibrary"),
    )
    response = await _client(client).send("ItemOperations", request)
    assert response is not None
    statuses = [_text(f, "Status") for f in _child(response, "Response").children]
    assert statuses == ["6", "6"]  # known stores: just nothing to fetch


async def test_two_file_references_in_one_fetch_is_status_2(eas: Fixture) -> None:
    """[MS-ASCMD] R765 (S08_TC18): one airsyncbase:FileReference per Fetch."""
    _, client = eas
    fetch = _fetch_el(None, Store="Mailbox")
    fetch.add(Element("AirSyncBase", "FileReference", text="1:0"))
    fetch.add(Element("AirSyncBase", "FileReference", text="1:1"))
    response = await _client(client).send("ItemOperations", _item_operations(fetch))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "2"


async def test_an_empty_file_reference_is_an_invalid_attachment_id(eas: Fixture) -> None:
    """[MS-ASAIRS] 2.2.2.24.3 / R214 (S03_TC01): an empty FileReference names no attachment --
    Status 15 -- rather than falling back to a (keyless) item fetch."""
    _, client = eas
    fetch = _fetch_el(None, Store="Mailbox", FileReference="")
    response = await _client(client).send("ItemOperations", _item_operations(fetch))
    assert response is not None
    assert _text(_child(response, "Response", "Fetch"), "Status") == "15"


async def test_emptying_the_recipient_information_cache_is_denied(eas: Fixture) -> None:
    """[MS-ASCMD] R4167 (S08_TC20): the RI cache is virtual -- Status 16, never "not found"."""
    _, client = eas
    efc = Element("ItemOperations", "EmptyFolderContents")
    efc.add(Element("AirSync", "CollectionId", text="RI"))
    response = await _client(client).send("ItemOperations", _item_operations(efc))
    assert response is not None
    assert _text(response, "Status") == "1"
    result = _child(response, "Response", "EmptyFolderContents")
    assert _text(result, "Status") == "16"
    assert _text(result, "CollectionId") == "RI"


# --- a Fetch serves the item as its folder's class, restricted by Schema --------------
# (MS-ASCNTC S02_TC01-TC03, MS-ASNOTE S03_TC01-TC02, MS-ASTASK S02_TC01, MS-ASEMAIL S01_TC19)


async def _folder_fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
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


async def _add_pim_item(
    eas: Fixture, role: SpecialFolder, namespace: str, **fields: str
) -> tuple[str, str]:
    """Add one PIM item through Sync (``namespace`` elements, plus a plain-text Body when ``Body``
    is among the fields); returns (collection id, ServerId)."""
    factory, client = eas
    fid = await _folder_fid(factory, role)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    app = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        if tag == "Body":
            body = app.add(Element("AirSyncBase", "Body"))
            body.add(Element("AirSyncBase", "Type", text="1"))
            body.add(Element("AirSyncBase", "Data", text=value))
        else:
            app.add(Element(namespace, tag, text=value))
    result = await eas_client.sync_add(fid, key, "cli-pim", app)
    return fid, _text(_child(result, "Responses", "Add"), "ServerId")


def _fetch_request(
    fid: str, server_id: str, *, schema: tuple[str, ...] = (), truncate: int | None = None
) -> Element:
    fetch = Element("ItemOperations", "Fetch")
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=fid))
    fetch.add(Element("AirSync", "ServerId", text=server_id))
    if schema or truncate is not None:
        options = fetch.add(Element("ItemOperations", "Options"))
        if schema:
            container = options.add(Element("ItemOperations", "Schema"))
            for entry in schema:  # "Namespace:Tag"
                ns, _, tag = entry.partition(":")
                container.add(Element(ns, tag))
        if truncate is not None:
            preference = options.add(Element("AirSyncBase", "BodyPreference"))
            preference.add(Element("AirSyncBase", "Type", text="1"))
            preference.add(Element("AirSyncBase", "TruncationSize", text=str(truncate)))
    return _item_operations(fetch)


async def _fetched(eas: Fixture, request: Element) -> Element:
    response = await _client(eas[1]).send("ItemOperations", request)
    assert response is not None
    fetch = _child(response, "Response", "Fetch")
    assert _text(fetch, "Status") == "1"
    return fetch


async def test_a_contact_is_fetched_as_a_contact(eas: Fixture) -> None:
    fid, server_id = await _add_pim_item(
        eas,
        SpecialFolder.CONTACTS,
        "Contacts",
        FileAs="Smith, Ann",
        FirstName="Ann",
        Body="hello world",
    )
    fetch = await _fetched(eas, _fetch_request(fid, server_id))
    assert _text(fetch, "Class") == "Contacts"
    properties = _child(fetch, "Properties")
    assert _text(properties, "FileAs") == "Smith, Ann"
    assert _text(properties, "FirstName") == "Ann"
    assert properties.find("Subject") is None  # none of the email shape


async def test_a_schema_restricts_the_properties_to_the_elements_it_names(eas: Fixture) -> None:
    """[MS-ASCMD] 2.2.3.158 / MS-ASCNTC R485 (S02_TC03): only FileAs comes back."""
    fid, server_id = await _add_pim_item(
        eas, SpecialFolder.CONTACTS, "Contacts", FileAs="Smith, Ann", FirstName="Ann", Body="hi"
    )
    fetch = await _fetched(eas, _fetch_request(fid, server_id, schema=("Contacts:FileAs",)))
    assert [c.tag for c in _child(fetch, "Properties").children] == ["FileAs"]
    body_only = await _fetched(eas, _fetch_request(fid, server_id, schema=("AirSyncBase:Body",)))
    assert [c.tag for c in _child(body_only, "Properties").children] == ["Body"]


async def test_a_contact_body_is_truncated_to_the_preference(eas: Fixture) -> None:
    """MS-ASCNTC S02_TC02: BodyPreference TruncationSize applies to a contact's Body."""
    fid, server_id = await _add_pim_item(
        eas, SpecialFolder.CONTACTS, "Contacts", FileAs="Truncated", Body="0123456789abcdef"
    )
    fetch = await _fetched(eas, _fetch_request(fid, server_id, truncate=8))
    body = _child(fetch, "Properties", "Body")
    assert _text(body, "Data") == "01234567"
    assert _text(body, "Truncated") == "1"


async def test_notes_tasks_and_events_are_fetched_as_their_own_class(eas: Fixture) -> None:
    note = await _add_pim_item(
        eas, SpecialFolder.NOTES, "Notes", Subject="A note", Body="note text"
    )
    task = await _add_pim_item(
        eas, SpecialFolder.TASKS, "Tasks", Subject="A task", Body="task text"
    )
    event = await _add_pim_item(
        eas,
        SpecialFolder.CALENDAR,
        "Calendar",
        Subject="An event",
        StartTime="20260715T140000Z",
        EndTime="20260715T150000Z",
    )
    for (fid, server_id), class_name, subject in (
        (note, "Notes", "A note"),
        (task, "Tasks", "A task"),
        (event, "Calendar", "An event"),
    ):
        fetch = await _fetched(eas, _fetch_request(fid, server_id))
        assert _text(fetch, "Class") == class_name
        assert _text(_child(fetch, "Properties"), "Subject") == subject
    # A Schema of Body leaves a task (S02_TC01) and a note (S03_TC02) only their Body.
    for fid, server_id in (task, note):
        fetch = await _fetched(eas, _fetch_request(fid, server_id, schema=("AirSyncBase:Body",)))
        assert [c.tag for c in _child(fetch, "Properties").children] == ["Body"]


async def test_an_email_fetch_is_restricted_by_schema_too(eas: Fixture) -> None:
    """MS-ASEMAIL R63 (S01_TC19): a Schema of Subject leaves only the Subject."""
    factory, client = eas
    _deliver_n(factory, 1)
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    fetch = await _fetched(eas, _fetch_request(fid, server_id, schema=("Email:Subject",)))
    assert _text(fetch, "Class") == "Email"
    assert [c.tag for c in _child(fetch, "Properties").children] == ["Subject"]
