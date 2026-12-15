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
    create_item,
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
    idempotent-correct answer; the client converges via the delta's Delete, which reaches it on
    the next Sync, once it holds the mapping (what the device ends up holding is checked below)."""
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
    device = _Device(client, fid, "TestDevice1")  # the device that sent the Add
    device.key = _text(replay, "SyncKey")
    device.apply(replay, {"cid-del": "Carol Jones"})
    await device.poll_quiet()
    assert device.held == {}  # the deleted item is not kept by the device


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


# --------------------------------------------------------------------------- #
# What the device holds after a retried Add, with the item edited / deleted in between (PD-21)
# --------------------------------------------------------------------------- #

_AIRSYNC = "AirSync"

#: (folder role, message class, the element the device shows the title in)
_CLASSES: dict[str, tuple[SpecialFolder, str]] = {
    "draft": (SpecialFolder.DRAFTS, "IPM.Note"),
    "calendar": (SpecialFolder.CALENDAR, "IPM.Appointment"),
    "contact": (SpecialFolder.CONTACTS, "IPM.Contact"),
    "task": (SpecialFolder.TASKS, "IPM.Task"),
    "note": (SpecialFolder.NOTES, "IPM.StickyNote"),
}


def _titled_app(kind: str, title: str) -> Element:
    app = Element(_AIRSYNC, "ApplicationData")
    if kind == "draft":
        app.add(Element("Email", "To", text="Alice Example <alice@example.com>"))
        app.add(Element("Email", "Subject", text=title))
        body = app.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="1"))
        body.add(Element("AirSyncBase", "Data", text="body"))
    elif kind == "calendar":
        app.add(Element("Calendar", "StartTime", text="20270301T100000Z"))
        app.add(Element("Calendar", "EndTime", text="20270301T110000Z"))
        app.add(Element("Calendar", "Subject", text=title))
    elif kind == "contact":
        app.add(Element("Contacts", "FileAs", text=title))
    elif kind == "task":
        app.add(Element("Tasks", "Subject", text=title))
    else:
        app.add(Element("Notes", "Subject", text=title))
    return app


def _title_of(app: Element | None) -> str | None:
    """The title a served item shows (Subject, or FileAs for a contact)."""
    if app is None:
        return None
    for node in app.children:
        if node.tag in ("Subject", "FileAs") and node.text is not None:
            return node.text
        found = _title_of(node)
        if found is not None:
            return found
    return None


class _Device:
    """A phone: it keeps what it is told, by ServerId, and maps its ClientId to the ServerId from
    the Responses. A response is applied in document order (Commands, then Responses, as the
    schema has them); an Add for a ServerId it already holds is recorded."""

    def __init__(self, client: TestClient, fid: str, name: str = "Phone") -> None:
        self.eas = EasClient(client, username="alice@example.com", password="pw", device_id=name)
        self.fid = fid
        self.key = "0"
        self.held: dict[str, str | None] = {}
        self.client_ids: dict[str, str] = {}
        self.adds_of_held: list[str] = []

    def _request(
        self, key: str, command: Element | None = None, *, get_changes: bool = True
    ) -> Element:
        request = Element(_AIRSYNC, "Sync")
        collection = request.add(Element(_AIRSYNC, "Collections")).add(
            Element(_AIRSYNC, "Collection")
        )
        collection.add(Element(_AIRSYNC, "SyncKey", text=key))
        collection.add(Element(_AIRSYNC, "CollectionId", text=self.fid))
        if not get_changes:
            collection.add(Element(_AIRSYNC, "GetChanges", text="0"))
        prefs = collection.add(Element(_AIRSYNC, "Options")).add(
            Element("AirSyncBase", "BodyPreference")
        )
        prefs.add(Element("AirSyncBase", "Type", text="1"))
        if command is not None:
            collection.add(Element(_AIRSYNC, "Commands")).add(command)
        return request

    async def send(
        self, key: str, command: Element | None = None, *, get_changes: bool = True
    ) -> Element | None:
        response = await self.eas.send("Sync", self._request(key, command, get_changes=get_changes))
        collections = None if response is None else response.find("Collections")
        return None if collections is None else collections.find("Collection")

    def apply(self, collection: Element | None, sent: dict[str, str | None]) -> None:
        if collection is None:
            return
        for part in collection.children:
            if part.tag == "Commands":
                for cmd in part.children:
                    server_id = _text(cmd, "ServerId")
                    if cmd.tag == "Add":
                        if server_id in self.held:
                            self.adds_of_held.append(server_id)
                        self.held[server_id] = _title_of(cmd.find("ApplicationData"))
                    elif cmd.tag == "Change" and server_id in self.held:
                        title = _title_of(cmd.find("ApplicationData"))
                        self.held[server_id] = title or self.held[server_id]
                    elif cmd.tag in ("Delete", "SoftDelete"):
                        self.held.pop(server_id, None)
            elif part.tag == "Responses":
                for answer in part.children:
                    status = answer.find("Status")
                    if answer.tag == "Add" and status is not None and status.text == "1":
                        client_id, server_id = _text(answer, "ClientId"), _text(answer, "ServerId")
                        self.client_ids[client_id] = server_id
                        self.held.setdefault(server_id, sent.get(client_id))
        if collection.find("SyncKey") is not None:
            self.key = _text(collection, "SyncKey")

    async def poll_quiet(self) -> None:
        """Poll (paging included) until three polls in a row bring nothing."""
        quiet = 0
        for _ in range(15):
            collection = await self.send(self.key)
            self.apply(collection, {})
            busy = collection is not None and (
                collection.find("Commands") is not None
                or collection.find("MoreAvailable") is not None
            )
            quiet = 0 if busy else quiet + 1
            if quiet == 3:
                return
        raise AssertionError("the collection never went quiet")


async def _fresh_device_holds(client: TestClient, fid: str) -> dict[str, str | None]:
    fresh = _Device(client, fid, "FreshPhone")
    fresh.apply(await fresh.send("0"), {})
    await fresh.poll_quiet()
    return fresh.held


def _seed(factory: sessionmaker[Session], kind: str) -> None:
    from pyexchangeserver import contactfields
    from pyexchangeserver.store.properties import apply_property_changes

    role, message_class = _CLASSES[kind]
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        item = create_item(session, folder=folder, message_class=message_class, subject="seed")
        if kind == "contact":
            apply_property_changes(item, {contactfields.FILE_AS: "seed"})


def _server_edit(factory: sessionmaker[Session], server_id: str, title: str) -> None:
    from pyexchangeserver import contactfields
    from pyexchangeserver.store import touch_item
    from pyexchangeserver.store.properties import apply_property_changes

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        item.subject = title
        if item.message_class == "IPM.Contact":
            apply_property_changes(item, {contactfields.FILE_AS: title})
        session.flush()
        touch_item(session, item)


def _server_delete(factory: sessionmaker[Session], server_id: str) -> None:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        delete_item(session, item)


def _add_of(kind: str, title: str) -> Element:
    add = Element(_AIRSYNC, "Add")
    add.add(Element(_AIRSYNC, "ClientId", text="cid-1"))
    add.add(_titled_app(kind, title))
    return add


_KINDS = pytest.mark.parametrize("kind", list(_CLASSES))
_WATERMARKS = pytest.mark.parametrize("watermark_zero", [True, False], ids=["wm0", "wmN"])
_GETCHANGES = pytest.mark.parametrize("get_changes", [True, False], ids=["changes", "nochanges"])


async def _lost_add(
    eas: Fixture, kind: str, watermark_zero: bool, get_changes: bool
) -> tuple[_Device, str, str]:
    """A device Adds an item; the server commits and the response is lost. Returns the device
    (it holds what it was told before the Add), the key it presented and the new ServerId."""
    factory, client = eas
    fid = _fid(factory, _CLASSES[kind][0])
    device = _Device(client, fid)
    device.apply(await device.send("0"), {})
    if not watermark_zero:
        _seed(factory, kind)
        await device.poll_quiet()
    key = device.key
    lost = await device.send(key, _add_of(kind, "created"), get_changes=get_changes)
    assert lost is not None
    return device, key, _text(_child(lost, "Responses", "Add"), "ServerId")


async def _retry_and_settle(device: _Device, key: str, kind: str, get_changes: bool) -> None:
    retry = await device.send(key, _add_of(kind, "created"), get_changes=get_changes)
    device.apply(retry, {"cid-1": "created"})
    await device.poll_quiet()


@_KINDS
@_WATERMARKS
@_GETCHANGES
async def test_an_edit_after_a_lost_add_reaches_the_device_after_the_retry(
    eas: Fixture, kind: str, watermark_zero: bool, get_changes: bool
) -> None:
    factory, client = eas
    device, key, server_id = await _lost_add(eas, kind, watermark_zero, get_changes)
    _server_edit(factory, server_id, "edited")
    await _retry_and_settle(device, key, kind, get_changes)
    fresh = await _fresh_device_holds(client, device.fid)
    assert device.client_ids == {"cid-1": server_id}
    assert fresh[server_id] == "edited"
    assert device.held == fresh
    assert device.adds_of_held == []
    assert _item_count(factory, device.fid) == len(fresh)


@_KINDS
@_WATERMARKS
@_GETCHANGES
async def test_a_deletion_after_a_lost_add_reaches_the_device_after_the_retry(
    eas: Fixture, kind: str, watermark_zero: bool, get_changes: bool
) -> None:
    factory, client = eas
    device, key, server_id = await _lost_add(eas, kind, watermark_zero, get_changes)
    _server_delete(factory, server_id)
    await _retry_and_settle(device, key, kind, get_changes)
    fresh = await _fresh_device_holds(client, device.fid)
    assert server_id not in fresh
    assert device.held == fresh
    assert device.adds_of_held == []


@_KINDS
@_WATERMARKS
@_GETCHANGES
async def test_a_retry_with_nothing_changed_is_one_creation(
    eas: Fixture, kind: str, watermark_zero: bool, get_changes: bool
) -> None:
    factory, client = eas
    device, key, server_id = await _lost_add(eas, kind, watermark_zero, get_changes)
    await _retry_and_settle(device, key, kind, get_changes)
    fresh = await _fresh_device_holds(client, device.fid)
    assert device.client_ids == {"cid-1": server_id}
    assert device.held[server_id] == "created"
    assert set(device.held) == set(fresh)
    assert device.adds_of_held == []
    assert _item_count(factory, device.fid) == len(fresh)
    assert _mapping_count(factory) == 1
