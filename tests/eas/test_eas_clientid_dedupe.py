"""Sync Add ClientId dedupe ([MS-ASCMD] 3.1.5.9 Add half).

A replayed Add (same SyncKey + same ClientId) returns the original ServerId
with Status 1 and exactly one item exists; the replay response never
double-represents the item as a server Commands>Add. A ClientId-less Add keeps
today's create-unconditionally behavior (the recorded fence), and the
empty-body Status-13 shortcut stays byte-untouched (the S19_TC06 local mirror).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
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
    Device,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncClientAdd,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'dedupe.db'}")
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


def _contact_app(name: str = "Carol Jones", *, picture: str | None = None) -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text=name))
    if picture is not None:
        app.add(Element("Contacts", "Picture", text=picture))
    return app


def _draft_app() -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Email", "To", text="Alice Example <alice@example.com>"))
    app.add(Element("Email", "Subject", text="Weekend plans"))
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="Let's meet Saturday."))
    return app


async def _prime(eas_client: EasClient, fid: str) -> str:
    return _text(await eas_client.sync(fid, "0"), "SyncKey")


def _item_count(factory: sessionmaker[Session], fid: str) -> int:
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert folder is not None
        return len(session.scalars(select(Item).where(Item.folder_id == folder.id)).all())


def _mapping_count(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return len(session.scalars(select(SyncClientAdd)).all())


def _assert_no_commands_add_for(collection: Element, server_id: str) -> None:
    """The (b) double-representation ruling: the replay response must not also
    carry the deduped item as a server Commands>Add."""
    commands = collection.find("Commands")
    if commands is None:
        return
    for cmd in commands.children:
        if cmd.tag != "Add":
            continue
        sid = cmd.find("ServerId")
        assert sid is None or sid.text != server_id


async def _replayed_add_dedupes(eas: Fixture, fid: str, app: Element, cid: str) -> None:
    factory, client = eas
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    first = await eas_client.sync_add(fid, key, cid, app)
    first_add = _child(first, "Responses", "Add")
    assert _text(first_add, "Status") == "1"
    server_id = _text(first_add, "ServerId")
    assert _item_count(factory, fid) == 1

    # Retransmit: the SAME SyncKey and the SAME ClientId (train-Wi-Fi replay).
    replay = await eas_client.sync_add(fid, key, cid, app)
    replay_add = _child(replay, "Responses", "Add")
    assert _text(replay_add, "Status") == "1"
    assert _text(replay_add, "ServerId") == server_id  # the ORIGINAL ServerId
    assert _item_count(factory, fid) == 1  # exactly one item exists
    _assert_no_commands_add_for(replay, server_id)


async def test_replayed_contact_add_returns_original_serverid(eas: Fixture) -> None:
    fid = _fid(eas[0], SpecialFolder.CONTACTS)
    await _replayed_add_dedupes(eas, fid, _contact_app(), "cid-contact-1")


async def test_replayed_draft_add_returns_original_serverid(eas: Fixture) -> None:
    """The B7-widened Drafts surface dedupes the same way."""
    fid = _fid(eas[0], SpecialFolder.DRAFTS)
    await _replayed_add_dedupes(eas, fid, _draft_app(), "cid-draft-1")


async def test_different_clientid_creates_a_second_item(eas: Fixture) -> None:
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    first = _child(await eas_client.sync_add(fid, key, "cid-a", _contact_app()), "Responses", "Add")
    second = _child(
        await eas_client.sync_add(fid, key, "cid-b", _contact_app("Dave")), "Responses", "Add"
    )
    assert _text(first, "Status") == "1" and _text(second, "Status") == "1"
    assert _text(first, "ServerId") != _text(second, "ServerId")
    assert _item_count(factory, fid) == 2


async def _clientid_less_add(eas_client: EasClient, fid: str, key: str) -> Element:
    """One Sync Add WITHOUT a ClientId; returns the response Collection."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="1"))
    add = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Add"))
    add.add(_contact_app())
    response = await eas_client.send("Sync", request)
    assert response is not None
    return _child(response, "Collections", "Collection")


@pytest.mark.no_schema_validation  # deliberately sends an Add with no ClientId (schema-required)
async def test_clientid_less_add_replay_still_duplicates(eas: Fixture) -> None:
    """Recorded today-behavior, pinning the fence: dedupe keys on ClientId, so
    an Add carrying none is created unconditionally — a replay duplicates."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    first = _child(await _clientid_less_add(eas_client, fid, key), "Responses", "Add")
    replay = _child(await _clientid_less_add(eas_client, fid, key), "Responses", "Add")
    assert _text(first, "Status") == "1" and _text(replay, "Status") == "1"
    assert _text(first, "ServerId") != _text(replay, "ServerId")
    assert _item_count(factory, fid) == 2
    assert _mapping_count(factory) == 0  # no ClientId -> nothing recorded


async def test_replay_after_delete_answers_cached_serverid_without_resurrection(
    eas: Fixture,
) -> None:
    """No item-existence check by design: the cached ServerId + Status 1 is the
    idempotent-correct answer; the client converges via the delta's Delete."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    first = _child(
        await eas_client.sync_add(fid, key, "cid-del", _contact_app()), "Responses", "Add"
    )
    server_id = _text(first, "ServerId")

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        delete_item(session, item)

    replay = await eas_client.sync_add(fid, key, "cid-del", _contact_app())
    replay_add = _child(replay, "Responses", "Add")
    assert _text(replay_add, "Status") == "1"
    assert _text(replay_add, "ServerId") == server_id
    assert _item_count(factory, fid) == 0  # no resurrection


async def test_failed_add_records_no_mapping_and_retry_succeeds(eas: Fixture) -> None:
    """A Status-6 Add records NOTHING — a retry after a transient failure must
    be allowed to succeed."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    oversized = _contact_app("Big", picture="A" * (48 * 1024 + 1))
    failed = _child(await eas_client.sync_add(fid, key, "cid-retry", oversized), "Responses", "Add")
    assert _text(failed, "Status") == "6"
    assert _mapping_count(factory) == 0
    assert _item_count(factory, fid) == 0

    fixed = _child(
        await eas_client.sync_add(fid, key, "cid-retry", _contact_app("Big")), "Responses", "Add"
    )
    assert _text(fixed, "Status") == "1"
    assert _item_count(factory, fid) == 1
    assert _mapping_count(factory) == 1


async def test_rows_older_than_seven_days_are_purged(eas: Fixture) -> None:
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)  # creates the device partnership

    with session_scope(factory) as session:
        device = session.scalar(select(Device))
        assert device is not None
        session.add(
            SyncClientAdd(
                device_id=device.id,
                collection_key=fid,
                client_id="stale-cid",
                server_mid=424242,
                created_at=datetime.now(UTC) - timedelta(days=8),
            )
        )

    add = _child(
        await eas_client.sync_add(fid, key, "cid-fresh", _contact_app()), "Responses", "Add"
    )
    assert _text(add, "Status") == "1"
    with session_scope(factory) as session:
        remaining = session.scalars(select(SyncClientAdd.client_id)).all()
    assert remaining == ["cid-fresh"]  # the stale row was purged, the fresh one kept


async def test_empty_body_sync_still_answers_status_13(eas: Fixture) -> None:
    """S19_TC06 local mirror: the empty-body replay shortcut is byte-untouched."""
    _factory, client = eas
    response = await _client(client).send("Sync", None)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "13"


async def test_fresh_clientid_add_keeps_todays_response_shape(eas: Fixture) -> None:
    """Interop-shape guard (the S19 Add cases' shape): a fresh unique ClientId
    behaves exactly as before — ClientId echo, ServerId, Status 1, in order."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = _client(client)
    key = await _prime(eas_client, fid)

    collection = await eas_client.sync_add(fid, key, "cid-shape", _contact_app())
    assert [c.tag for c in collection.children] == [
        "SyncKey",
        "CollectionId",
        "Status",
        "Responses",
    ]
    assert _text(collection, "Status") == "1"
    add = _child(collection, "Responses", "Add")
    assert [c.tag for c in add.children] == ["ClientId", "ServerId", "Status"]
    assert _text(add, "ClientId") == "cid-shape"
    assert _text(add, "Status") == "1"
