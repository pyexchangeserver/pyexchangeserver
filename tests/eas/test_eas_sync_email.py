"""End-to-end Email Sync tests: delivery -> prime -> sync -> read-flag -> delete."""

from __future__ import annotations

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
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    update_item,
)
from pyexchangeserver.store.ids import current_watermark

Fixture = tuple[sessionmaker[Session], TestClient]


def _message(subject: str, body: str, *, sender: str = "bob@example.net") -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Bob Sender <{sender}>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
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


def _deliver(factory: sessionmaker[Session], *messages: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for raw in messages:
            deliver(session, mailbox, raw)


async def test_sync_delivers_email_with_body(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _message("Hello", "This is the body text."))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    primed = await eas_client.sync(fid, "0")
    key = _text(primed, "SyncKey")
    assert key != "0"

    result = await eas_client.sync(fid, key, body_type=1)
    commands = result.find("Commands")
    assert commands is not None
    adds = [c for c in commands.children if c.tag == "Add"]
    assert len(adds) == 1
    app = adds[0].find("ApplicationData")
    assert app is not None
    assert _text(app, "Subject") == "Hello"
    assert "Bob Sender" in _text(app, "From")
    body = app.find("Body")
    assert body is not None
    assert "This is the body text." in _text(body, "Data")
    assert _text(app, "Read") == "0"


async def test_sync_truncates_body_on_preference(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _message("Long", "X" * 500))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    result = await eas_client.sync(fid, key, body_type=1, truncation_size=100)
    app = _child(result, "Commands", "Add", "ApplicationData")
    body = _child(app, "Body")
    assert _text(body, "Truncated") == "1"
    assert len(_text(body, "Data")) == 100
    assert int(_text(body, "EstimatedDataSize")) >= 500  # full body (set_content adds a newline)


async def test_sync_incremental_reports_new_mail(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _message("First", "one"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")

    _deliver(factory, _message("Second", "two"))
    result = await eas_client.sync(fid, key, body_type=1)
    adds = [c for c in _child(result, "Commands").children if c.tag == "Add"]
    assert len(adds) == 1
    assert _text(_child(adds[0], "ApplicationData"), "Subject") == "Second"


async def test_sync_window_size_pages(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, *[_message(f"m{i}", str(i)) for i in range(5)])
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    page1 = await eas_client.sync(fid, key, body_type=1, window_size=2)
    assert page1.find("MoreAvailable") is not None
    adds1 = [c for c in _child(page1, "Commands").children if c.tag == "Add"]
    assert len(adds1) == 2

    page2 = await eas_client.sync(fid, _text(page1, "SyncKey"), body_type=1, window_size=2)
    assert page2.find("MoreAvailable") is not None
    page3 = await eas_client.sync(fid, _text(page2, "SyncKey"), body_type=1, window_size=2)
    assert page3.find("MoreAvailable") is None


async def test_client_can_mark_read_and_delete(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, _message("Markable", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1)
    add = _child(result, "Commands", "Add")
    server_id = _text(add, "ServerId")
    key = _text(result, "SyncKey")

    # Mark read.
    change = Element("AirSync", "Commands")
    change_cmd = change.add(Element("AirSync", "Change"))
    change_cmd.add(Element("AirSync", "ServerId", text=server_id))
    change_cmd.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
    key = _text(await eas_client.sync(fid, key, commands=change, body_type=1), "SyncKey")
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.is_read is True

    # Delete (DeletesAsMoves default -> moved to Deleted Items).
    delete = Element("AirSync", "Commands")
    delete_cmd = delete.add(Element("AirSync", "Delete"))
    delete_cmd.add(Element("AirSync", "ServerId", text=server_id))
    await eas_client.sync(fid, key, commands=delete, body_type=1)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        # The move to Deleted Items gives the message a new id (hence a new ServerId).
        assert session.scalar(select(Item).where(Item.mid == int(server_id))) is None
        item = session.scalar(select(Item).where(Item.subject == "Markable"))
        assert item is not None and item.mid != int(server_id)
        deleted = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
        assert deleted is not None and item.folder_id == deleted.id


def _delete_commands(server_id: str) -> Element:
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=server_id))
    return commands


def _assert_full_ack(collection: Element, fid: str) -> str:
    """Assert the Exchange-shaped Collection ack; return its SyncKey."""
    key = _text(collection, "SyncKey")
    assert key != "0"
    assert _text(collection, "CollectionId") == fid
    assert _text(collection, "Status") == "1"
    return key


async def test_interop_cleanup_sequence(eas: Fixture) -> None:
    """Mirror MS-ASCMD TestSuiteBase.DeleteItemsInFolder (TestSuiteBase.cs:1758).

    Priming -> poll (items arrive as Adds) -> one permanent Delete per Add with
    the poll's SyncKey -> re-prime -> GetChanges poll shows the folder empty.
    Every step the suite parses must be a full Collection ack, except the last
    no-changes poll, which must be the EMPTY response ([MS-ASCMD] R656/R667) —
    a Collection ack there walks the suite's FindServerIdList into its
    unguarded ``commands.Add`` (NullReferenceException, TestSuiteBase.cs:566).
    """
    factory, client = eas
    _deliver(factory, _message("cleanup-me", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # Suite's CreateEmptySyncRequest sends no GetChanges element at any step.
    primed = await eas_client.sync(fid, "0", get_changes=False)
    key = _assert_full_ack(primed, fid)

    listed = await eas_client.sync(fid, key, get_changes=False)
    key = _assert_full_ack(listed, fid)
    adds = [c for c in _child(listed, "Commands").children if c.tag == "Add"]
    assert len(adds) == 1
    server_id = _text(adds[0], "ServerId")

    # CreateSyncPermanentDeleteRequest: DeletesAsMoves=0, WindowSize=100. The
    # suite then asserts CollectionStatus == 1, so this ack must be full.
    deleted = await eas_client.sync(
        fid,
        key,
        commands=_delete_commands(server_id),
        window_size=100,
        get_changes=False,
        deletes_as_moves=False,
    )
    _assert_full_ack(deleted, fid)
    with session_scope(factory) as session:
        # Permanent delete: gone from the whole store, not moved to Deleted Items.
        assert session.scalar(select(Item).where(Item.mid == int(server_id))) is None

    # SyncChanges: re-prime, then GetChanges+BodyPreference on the empty folder.
    reprimed = await eas_client.sync(fid, "0", get_changes=False)
    key = _assert_full_ack(reprimed, fid)
    final = await eas_client.sync_poll(fid, key, body_type=1)
    assert final is None  # empty response, so the suite skips FindServerIdList


async def test_command_bearing_sync_always_acks(eas: Fixture) -> None:
    """A Sync carrying client Commands gets a full Collection ack even when the
    server has nothing else to report — never the empty-response shortcut."""
    factory, client = eas
    _deliver(factory, _message("ack-me", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    # Delta is empty here (nothing changed since the last poll), yet the Delete
    # command must still be acked with SyncKey/CollectionId/Status.
    acked = await eas_client.sync(fid, key, commands=_delete_commands(server_id))
    key = _assert_full_ack(acked, fid)

    # Even a no-op command (Delete of a ServerId that no longer exists) is
    # command-bearing and must be acked, not answered with an empty response.
    noop = await eas_client.sync(fid, key, commands=_delete_commands(server_id))
    _assert_full_ack(noop, fid)


async def test_pure_poll_without_changes_returns_empty_response(eas: Fixture) -> None:
    """Command-free poll with no changes -> empty response ([MS-ASCMD] R656/R667);
    once new mail lands, the same poll reports it again."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    assert await eas_client.sync_poll(fid, key, body_type=1) is None
    assert await eas_client.sync_poll(fid, key, get_changes=False) is None

    _deliver(factory, _message("wake-up", "body"))
    woken = await eas_client.sync_poll(fid, key, body_type=1)
    assert woken is not None
    adds = [c for c in _child(woken, "Commands").children if c.tag == "Add"]
    assert len(adds) == 1


async def test_request_level_window_size_yields_more_available(eas: Fixture) -> None:
    """WindowSize as a child of Sync (not Collection) must be honored: more
    changes than the window -> MoreAvailable, and the next Sync resumes with
    the remainder ([MS-ASCMD] R4771/R4765, the MSASCMD_S19_TC02 shape)."""
    factory, client = eas
    _deliver(factory, _message("w1", "one"), _message("w2", "two"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    def paged_request(sync_key: str) -> Element:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        request.add(Element("AirSync", "WindowSize", text="1"))
        return request

    page1 = await eas_client.send("Sync", paged_request(key))
    assert page1 is not None
    collection1 = _child(page1, "Collections", "Collection")
    assert collection1.find("MoreAvailable") is not None
    adds1 = [c for c in _child(collection1, "Commands").children if c.tag == "Add"]
    assert len(adds1) == 1
    assert _text(_child(adds1[0], "ApplicationData"), "Subject") == "w1"

    page2 = await eas_client.send("Sync", paged_request(_text(collection1, "SyncKey")))
    assert page2 is not None
    collection2 = _child(page2, "Collections", "Collection")
    assert collection2.find("MoreAvailable") is None
    adds2 = [c for c in _child(collection2, "Commands").children if c.tag == "Add"]
    assert len(adds2) == 1
    assert _text(_child(adds2[0], "ApplicationData"), "Subject") == "w2"


async def test_recipient_info_cache_sync_tolerates_duplicate_maxitems(eas: Fixture) -> None:
    """Sync against the virtual "RI" collection succeeds — including with
    duplicate MaxItems children under Options, which Exchange tolerates
    ([MS-ASCMD] R3280, the MSASCMD_S19_TC21 shape)."""
    _factory, client = eas
    eas_client = _client(client)

    def ri_request(sync_key: str, with_options: bool) -> Element:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("AirSync", "CollectionId", text="RI"))
        if with_options:
            options = collection.add(Element("AirSync", "Options"))
            options.add(Element("AirSync", "MaxItems", text="2"))
            options.add(Element("AirSync", "MaxItems", text="3"))
        return request

    primed = await eas_client.send("Sync", ri_request("0", with_options=False))
    assert primed is not None
    collection = _child(primed, "Collections", "Collection")
    assert _text(collection, "Status") == "1"
    key = _text(collection, "SyncKey")

    synced = await eas_client.send("Sync", ri_request(key, with_options=True))
    assert synced is not None
    collection = _child(synced, "Collections", "Collection")
    assert _text(collection, "Status") == "1"  # tolerated, never Status 8
    assert _text(collection, "CollectionId") == "RI"


async def test_sync_without_collections_returns_root_status_4(eas: Fixture) -> None:
    """S19_TC05 mirror, first shape ([MS-ASCMD] R4430/R5778): a Sync body with
    no Collections element (a bare <Sync/>) is a semantic error -> root Status
    4 and nothing else. The empty-BODY replay request stays Status 13."""
    _factory, client = eas
    response = await _client(client).send("Sync", Element("AirSync", "Sync"))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_sync_add_to_recipient_info_cache_returns_root_status_4(eas: Fixture) -> None:
    """S19_TC05 mirror, second shape ([MS-ASCMD] R756): a client Add targeting
    the recipient information cache fails the whole command with root Status 4."""
    _factory, client = eas
    eas_client = _client(client)
    key = _text(await eas_client.sync("RI", "0"), "SyncKey")

    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text="RI"))
    add = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ClientId", text="ri-add-1"))
    add.add(Element("AirSync", "ApplicationData")).add(
        Element("Contacts", "FileAs", text="Cached, Recipient")
    )
    response = await eas_client.send("Sync", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_sync_unsupported_body_part_preference_type_returns_164(eas: Fixture) -> None:
    """S21_TC05 mirror ([MS-ASCMD] R5412): a BodyPartPreference whose Type is
    not 2 (HTML) draws root Status 164; Type 2 passes validation."""
    _factory, client = eas
    fid = _inbox_fid(eas[0])
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    def bpp_request(body_part_type: str) -> Element:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=key))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        options = collection.add(Element("AirSync", "Options"))
        options.add(Element("AirSyncBase", "BodyPartPreference")).add(
            Element("AirSyncBase", "Type", text=body_part_type)
        )
        return request

    response = await eas_client.send("Sync", bpp_request("3"))
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "164"
    # Type 2 (HTML) is the supported value: the request proceeds as a normal
    # command-free poll (nothing changed -> empty response, R656/R667).
    assert await eas_client.send("Sync", bpp_request("2")) is None


async def test_sync_get_changes_with_sync_key_zero_returns_root_status_4(eas: Fixture) -> None:
    """S19_TC26 mirror ([MS-ASCMD] R5838/R3128/R5839): GetChanges set to 1 or
    present-and-empty with SyncKey 0 -> root Status 4; GetChanges 0 is fine."""
    _factory, client = eas
    fid = _inbox_fid(eas[0])
    eas_client = _client(client)

    def priming_request(get_changes: str | None) -> Element:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text="0"))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        collection.add(Element("AirSync", "GetChanges", text=get_changes))
        return request

    for get_changes in ("1", None):  # None = present and empty (assumed 1)
        response = await eas_client.send("Sync", priming_request(get_changes))
        assert response is not None
        assert [c.tag for c in response.children] == ["Status"]
        assert _text(response, "Status") == "4"

    allowed = await eas_client.send("Sync", priming_request("0"))
    assert allowed is not None
    assert _text(_child(allowed, "Collections", "Collection"), "Status") == "1"


async def test_sync_class_combination_other_than_email_sms_returns_4(eas: Fixture) -> None:
    """S19_TC42 mirror ([MS-ASCMD] R934/R935): Email+SMS may sync together
    (Status 1); any other class mix across Options blocks -> root Status 4."""
    factory, client = eas
    _deliver(factory, _message("combo", "body"))
    eas_client = _client(client)

    def classes_request(fid: str, key: str, *classes: str) -> Element:
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=key))
        collection.add(Element("AirSync", "CollectionId", text=fid))
        for name in classes:
            collection.add(Element("AirSync", "Options")).add(
                Element("AirSync", "Class", text=name)
            )
        return request

    inbox = _inbox_fid(factory)
    key = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    ok = await eas_client.send("Sync", classes_request(inbox, key, "Email", "SMS"))
    assert ok is not None
    collection = _child(ok, "Collections", "Collection")
    assert _text(collection, "Status") == "1"  # the delivered mail syncs down

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar_fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert calendar_fid is not None
    key = _text(await eas_client.sync(str(calendar_fid), "0"), "SyncKey")
    bad = await eas_client.send(
        "Sync", classes_request(str(calendar_fid), key, "Calendar", "Tasks")
    )
    assert bad is not None
    assert [c.tag for c in bad.children] == ["Status"]
    assert _text(bad, "Status") == "4"


async def test_sync_collection_without_collection_id_returns_root_status_4(eas: Fixture) -> None:
    """S19_TC46 mirror ([MS-ASCMD] R4545): a Collection with no CollectionId
    (here carrying a Supported block, as the suite sends) -> root Status 4."""
    _factory, client = eas
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text="0"))
    collection.add(Element("AirSync", "Supported")).add(Element("Contacts", "JobTitle"))
    response = await _client(client).send("Sync", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "4"


async def test_sync_fetch_and_change_of_unknown_serverid_return_status8(eas: Fixture) -> None:
    """A Sync Fetch or Change naming a ServerId no longer on the server gets a
    per-command Responses entry with Status 8 ([MS-ASCMD] R4447, the shape
    MSASCMD_S19_TC52 dereferences) — not a silent skip."""
    factory, client = eas
    _deliver(factory, _message("doomed", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    # While the item still exists, Fetch returns Status 1 with the full item.
    fetch = Element("AirSync", "Commands")
    fetch.add(Element("AirSync", "Fetch")).add(Element("AirSync", "ServerId", text=server_id))
    fetched = await eas_client.sync(fid, key, commands=fetch)
    fetch_resp = _child(fetched, "Responses", "Fetch")
    assert _text(fetch_resp, "Status") == "1"
    assert _text(_child(fetch_resp, "ApplicationData"), "Subject") == "doomed"
    key = _text(fetched, "SyncKey")

    # Permanent delete (DeletesAsMoves=0), as TC52 does.
    acked = await eas_client.sync(
        fid, key, commands=_delete_commands(server_id), deletes_as_moves=False
    )
    key = _text(acked, "SyncKey")

    fetch = Element("AirSync", "Commands")
    fetch.add(Element("AirSync", "Fetch")).add(Element("AirSync", "ServerId", text=server_id))
    fetched = await eas_client.sync(fid, key, commands=fetch)
    assert _text(fetched, "Status") == "1"
    fetch_resp = _child(fetched, "Responses", "Fetch")
    assert _text(fetch_resp, "ServerId") == server_id
    assert _text(fetch_resp, "Status") == "8"
    key = _text(fetched, "SyncKey")

    change = Element("AirSync", "Commands")
    change_cmd = change.add(Element("AirSync", "Change"))
    change_cmd.add(Element("AirSync", "ServerId", text=server_id))
    change_cmd.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
    changed = await eas_client.sync(fid, key, commands=change)
    change_resp = _child(changed, "Responses", "Change")
    assert _text(change_resp, "ServerId") == server_id
    assert _text(change_resp, "Status") == "8"


#: The complete child vocabulary of a server-sent airsyncbase:Attachment
#: (AirSyncBase XSD xs:all; [MS-ASAIRS] 2.2.2.2). Notably NOT here:
#: ContentType — it belongs to the client-side 16.x Add and to ItemOperations
#: fetch Properties only, and emitting it fails the suite's schema validation
#: (the MS-ASCMD batch-2 regression that broke every case syncing a mailbox
#: holding an attachment-bearing email).
ATTACHMENT_CHILDREN = {
    ("AirSyncBase", "DisplayName"),
    ("AirSyncBase", "FileReference"),
    ("AirSyncBase", "ClientId"),
    ("AirSyncBase", "Method"),
    ("AirSyncBase", "EstimatedDataSize"),
    ("AirSyncBase", "ContentId"),
    ("AirSyncBase", "ContentLocation"),
    ("AirSyncBase", "IsInline"),
    ("Email2", "UmAttDuration"),
    ("Email2", "UmAttOrder"),
}


def _watermark_of(sync_key: str) -> int:
    """Decode the middle ``epoch.watermark.nonce`` field of a minted SyncKey."""
    parts = sync_key.split(".")
    assert len(parts) >= 2, f"malformed SyncKey {sync_key!r}"
    return int(parts[1])


async def test_getchanges0_poll_does_not_strand_unsent_mail(eas: Fixture) -> None:
    """A GetChanges=0 poll that also carries Commands (an iOS "ack, but do not
    push me server changes" pattern) must not advance the SyncKey past a
    withheld server change ([MS-ASCMD] R3125/R3128/R5838/R5839 — the client
    asked for no server changes, so the token cannot move onto one).

    Ground-truth repro (see the incident writeup): an out-of-band EWS/cross-
    protocol touch (e.g. macOS "mark read") bumps an already-delivered item's
    change_number ABOVE the collection's current watermark between two EAS
    polls. If a GetChanges=0-with-Commands poll then advances the token onto
    that stale watermark, the strict ``change_number > watermark`` delta
    predicate (store/sync.py) hides the item forever — a terminal, not
    transient, failure. FAILS today: the item never reappears in Commands on
    the following normal Sync.
    """
    factory, client = eas
    _deliver(factory, _message("Stranded", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # (1)+(2) Prime, then the first content Sync: the item arrives as an Add.
    primed = await eas_client.sync(fid, "0")
    key = _text(primed, "SyncKey")
    loaded = await eas_client.sync(fid, key, body_type=1)
    add = _child(loaded, "Commands", "Add")
    server_id = _text(add, "ServerId")
    key = _text(loaded, "SyncKey")
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert _watermark_of(key) == item.change_number

    # (3) Simulate the cross-protocol read (macOS "mark read" over EWS):
    # touches the item's change_number OUT-OF-BAND, above the collection's
    # current watermark, exactly as update_item/touch_item would from EWS.
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        update_item(session, item, is_read=True)
        bumped_cn = item.change_number
    assert bumped_cn > _watermark_of(key)

    # (4) A GetChanges=0 poll that ALSO carries Commands (here: an empty
    # Commands container — an ack-only poll) must not advance the SyncKey past
    # the withheld item. EasClient.sync's get_changes=False only OMITS
    # GetChanges entirely; it never emits GetChanges=0, so build the request by
    # hand.
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="0"))
    collection.add(Element("AirSync", "Commands"))  # empty: ack-only, no client mutation
    response = await eas_client.send("Sync", request)
    assert response is not None
    withheld_collection = _child(response, "Collections", "Collection")
    withheld_key = _text(withheld_collection, "SyncKey")
    # The fix: GetChanges=0 withholds the item, so the token must stay put —
    # never land on the withheld item's (bumped) change_number.
    assert _watermark_of(withheld_key) != bumped_cn
    assert _watermark_of(withheld_key) <= _watermark_of(key)

    # (5) A normal poll (GetChanges default) from the post-(4) key must still
    # deliver the withheld item as a Change (or Add), never hide it forever.
    result = await eas_client.sync(fid, withheld_key, body_type=1)
    commands = result.find("Commands")
    assert commands is not None, "the withheld item was permanently stranded"
    matches = [
        c
        for c in commands.children
        if c.tag in ("Add", "Change") and _text(c, "ServerId") == server_id
    ]
    assert matches, "the withheld item never reappeared as a Change/Add"


async def test_getchanges0_with_client_change_does_not_strand_server_change(
    eas: Fixture,
) -> None:
    """Fix #3 (HIGH, silent data loss): a GetChanges=0 poll that ALSO carries a
    real client Command (not just an empty Commands container) must still hold
    the SyncKey at the presented watermark rather than jumping to the mailbox-
    GLOBAL current_watermark().

    The prior post-commands watermark selection used ``elif applied:
    new_watermark = current_watermark(...)`` on the premise "the only changes
    past the delta are the client's own" — false here, because a SECOND item
    was delivered server-side between the client's priming sync and this poll.
    GetChanges=0 deliberately suppresses that item from the delta, but the
    client Change (marking the FIRST item read) set ``applied = True``, which
    used to override the hold and mint a token sitting at-or-past the second
    item's change_number. store/sync.py's strict ``>`` predicate then hides it
    from every later Sync forever — the item never reaches the device.
    """
    factory, client = eas
    _deliver(factory, _message("Target", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # (1)+(2) Prime, then the first content Sync: the item arrives as an Add.
    primed = await eas_client.sync(fid, "0")
    key = _text(primed, "SyncKey")
    loaded = await eas_client.sync(fid, key, body_type=1)
    add = _child(loaded, "Commands", "Add")
    server_id = _text(add, "ServerId")
    key = _text(loaded, "SyncKey")

    # (3) A second item is delivered server-side AFTER this watermark — the
    # change this poll must not let the client's own Command shove past.
    _deliver(factory, _message("Stranded", "second body"))
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        mailbox_id = mailbox.id
        stranded = session.scalar(select(Item).where(Item.mid != int(server_id)))
        assert stranded is not None
        assert stranded.change_number > _watermark_of(key)
        stranded_mid = stranded.mid

    # (4) A GetChanges=0 poll that carries a REAL client Command — a Change
    # marking the first item read — so `applied` is genuinely True (unlike the
    # empty-Commands ack-only poll covered elsewhere).
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="0"))
    change = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
    response = await eas_client.send("Sync", request)
    assert response is not None
    withheld_collection = _child(response, "Collections", "Collection")
    withheld_key = _text(withheld_collection, "SyncKey")

    with session_scope(factory) as session:
        global_watermark = current_watermark(session, mailbox_id)
    # The Change itself allocates a change_number, so the buggy shortcut would
    # land the token on the mailbox-global max -- at or past the stranded
    # item's change_number. The fix must hold it at (or below) the presented key.
    assert _watermark_of(withheld_key) <= _watermark_of(key)
    assert _watermark_of(withheld_key) < global_watermark

    # (5) A normal poll (GetChanges default) from the post-(4) key must still
    # deliver the stranded item, never hide it forever.
    result = await eas_client.sync(fid, withheld_key, body_type=1)
    commands = result.find("Commands")
    assert commands is not None, "the stranded item was permanently lost"
    matches = [
        c
        for c in commands.children
        if c.tag in ("Add", "Change") and _text(c, "ServerId") == str(stranded_mid)
    ]
    assert matches, "the stranded server-side item never reappeared"


async def test_getchanges0_poll_with_commands_does_not_strand_unsent_mail(eas: Fixture) -> None:
    """[MS-ASCMD] R3125/R3128/R5838/R5839, with-commands variant of the test
    above: a GetChanges=0 poll that ALSO carries client Commands (e.g. an
    iPhone marking a message read in the same request it polls) must not
    advance the SyncKey past a withheld server change either.

    ``_serialize_collection``'s watermark-selection `if` has an
    ``elif applied:`` branch that jumps the token to
    ``current_watermark(...)`` — the mailbox-global watermark — whenever the
    client's Commands mutate anything. Before the get_changes_false-wins-over-
    applied fix, THAT branch (not the plain `else`) decides the token here,
    because a processed Change makes ``applied`` True; it strands the pending
    item exactly as the commands-free case did before c98f984 — the same bug,
    still live on the with-commands path. FAILS without the fix: the token
    lands past the "Pending" item's change_number even though it was never
    sent, and the item never reappears on the following normal Sync.
    """
    factory, client = eas
    _deliver(factory, _message("Known", "body"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # (1)+(2) Prime, then the first content Sync: the item arrives as an Add.
    primed = await eas_client.sync(fid, "0")
    key = _text(primed, "SyncKey")
    loaded = await eas_client.sync(fid, key, body_type=1)
    known_add = _child(loaded, "Commands", "Add")
    known_id = _text(known_add, "ServerId")
    key = _text(loaded, "SyncKey")

    # (3) A second message lands AFTER this sync — a genuine pending server
    # change the client has not yet seen (bumps the mailbox-wide watermark).
    _deliver(factory, _message("Pending", "body2"))

    # (4) A GetChanges=0 poll that ALSO carries a real, mutating client
    # Command (a Change marking the FIRST item read) -> applied=True.
    # EasClient.sync's get_changes=False only OMITS GetChanges entirely; it
    # never emits GetChanges=0, so build the request by hand.
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="0"))
    commands = collection.add(Element("AirSync", "Commands"))
    change_cmd = commands.add(Element("AirSync", "Change"))
    change_cmd.add(Element("AirSync", "ServerId", text=known_id))
    change_cmd.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
    response = await eas_client.send("Sync", request)
    assert response is not None
    acked = _child(response, "Collections", "Collection")

    # (a) no server Commands come back — GetChanges=0 suppressed them, even
    # though the "Pending" item was sitting there ready to report.
    assert acked.find("Commands") is None
    # (b) the client's command was accepted, not refused. A SUCCESSFUL Change
    # gets no per-command Responses entry in this codebase (only a failure
    # does — see the unknown-ServerId/UnsupportedChangeError paths in
    # _apply_client_commands, and TC52's Status-8 check above); Responses is
    # therefore absent here, and the ack is the mutation having actually
    # landed plus the Collection's own Status 1 below.
    assert acked.find("Responses") is None
    assert _text(acked, "Status") == "1"
    with session_scope(factory) as session:
        known_item = session.scalar(select(Item).where(Item.mid == int(known_id)))
        assert known_item is not None
        assert known_item.is_read is True
    withheld_key = _text(acked, "SyncKey")
    # (c) the token stayed at the PRESENTED watermark: it must not have
    # jumped onto or past the "Pending" item via the `applied` branch.
    assert _watermark_of(withheld_key) <= _watermark_of(key)

    # (5) A normal poll (GetChanges default) from the post-(4) key must still
    # deliver "Pending", never hide it forever.
    result = await eas_client.sync(fid, withheld_key, body_type=1)
    commands_out = result.find("Commands")
    assert commands_out is not None, "the pending item was permanently stranded"
    subjects = {
        _text(_child(c, "ApplicationData"), "Subject")
        for c in commands_out.children
        if c.tag in ("Add", "Change")
    }
    assert "Pending" in subjects, "the pending item never reappeared as a Change/Add"


async def test_synced_attachment_shape_is_schema_valid(eas: Fixture) -> None:
    """Every child of a synced Attachment must come from the AirSyncBase XSD's
    xs:all member set, with the required FileReference present."""
    factory, client = eas
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "with attachment"
    msg.set_content("see attached")
    msg.add_attachment(b"bytes", maintype="application", subtype="pdf", filename="a.pdf")
    _deliver(factory, msg.as_bytes())
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    listed = await eas_client.sync(fid, key, body_type=1)
    app = _child(listed, "Commands", "Add", "ApplicationData")
    attachment = _child(app, "Attachments", "Attachment")
    children = [(c.ns, c.tag) for c in attachment.children]
    assert ("AirSyncBase", "FileReference") in children
    assert set(children) <= ATTACHMENT_CHILDREN, f"off-schema Attachment children: {children}"
    assert len(children) == len(set(children)), f"duplicated Attachment children: {children}"
