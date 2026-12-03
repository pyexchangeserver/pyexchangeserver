"""Structural-shape pins for Sync response/request handling ([MS-ASCMD] S19).

These assert child order and presence explicitly (a find()-based check would
miss the schema-ordering and the class-mismatch discriminator), mirroring the
Interop cases that turned on exactly those shapes:

* R942/R941 (S19_TC01/S19_TC50) — Responses>Add echoes airsync:Class only when
  the added item's class differs from the collection's default class;
* R3125 (S19_TC26) — GetChanges=0 on a non-zero SyncKey suppresses server
  changes, yielding the empty no-changes response;
* R4440 (S19_TC24) vs S18_TC03's CreateCalendar — a calendar Add with a
  present-but-empty EndTime is Status 6, but an absent EndTime is accepted.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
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
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element, tag: str) -> Element:
    found = element.find(tag)
    assert found is not None, f"missing <{tag}>"
    return found


def _text(element: Element, tag: str) -> str | None:
    return _child(element, tag).text


def _deliver(factory: sessionmaker[Session], subject: str) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        message = EmailMessage()
        message["From"] = "x@y.net"
        message["To"] = "alice@example.com"
        message["Subject"] = subject
        message.set_content("body")
        deliver(session, mailbox, message.as_bytes())


async def _collection_id(eas_client: EasClient, folder_type: int) -> str:
    """The ServerId of the default folder whose FolderSync Type matches."""
    fs = await eas_client.folder_sync("0")
    changes = fs.find("Changes")
    assert changes is not None
    for add in changes.children:
        if add.tag == "Add":
            type_el = add.find("Type")
            if type_el is not None and type_el.text == str(folder_type):
                sid = add.find("ServerId")
                assert sid is not None and sid.text is not None
                return sid.text
    raise AssertionError(f"no default folder of Type {folder_type}")


async def _sync_add(
    eas_client: EasClient,
    collection_id: str,
    *,
    class_name: str | None,
    fields: list[tuple[str, str, str | None]],
) -> Element:
    """Prime the collection, then Sync-Add one item; return the Responses>Add."""
    prime = await eas_client.sync(collection_id, "0")
    key = prime.find("SyncKey")
    assert key is not None and key.text is not None
    commands = Element("AirSync", "Commands")
    add = commands.add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ClientId", text="c-shape-1"))
    if class_name is not None:
        add.add(Element("AirSync", "Class", text=class_name))
    app = add.add(Element("AirSync", "ApplicationData"))
    for ns, tag, value in fields:
        element = Element(ns, tag)
        if value is not None:
            element.text = value
        app.add(element)
    result = await eas_client.sync(collection_id, key.text, commands=commands)
    responses = result.find("Responses")
    assert responses is not None
    add_resp = responses.find("Add")
    assert add_resp is not None
    return add_resp


# --------------------------------------------------------------------------- #
# Class echo (R942 / R941)
# --------------------------------------------------------------------------- #


async def test_class_omitted_when_it_matches_collection_class(eas: Fixture) -> None:
    """S19_TC01/R942: a contact added to the Contacts collection with
    Class="Contacts" (matching the default class) must NOT echo Class."""
    _factory, client = eas
    eas_client = _client(client)
    contacts = await _collection_id(eas_client, 9)  # default Contacts folder
    add_resp = await _sync_add(
        eas_client,
        contacts,
        class_name="Contacts",
        fields=[("Contacts", "FileAs", "Doe, J"), ("Contacts", "FirstName", "J")],
    )
    assert add_resp.find("Class") is None
    assert _text(add_resp, "Status") == "1"


async def test_class_echoed_when_it_differs_from_collection_class(eas: Fixture) -> None:
    """S19_TC50/R941: a StickyNote added to the Notes collection with
    Class="Calendar" (differing from the default class) echoes Class, and it is
    the first child of Responses>Add per the response schema."""
    _factory, client = eas
    eas_client = _client(client)
    notes = await _collection_id(eas_client, 10)  # default Notes folder
    add_resp = await _sync_add(
        eas_client,
        notes,
        class_name="Calendar",
        fields=[("Notes", "Subject", "n1"), ("Notes", "MessageClass", "IPM.StickyNote")],
    )
    class_el = add_resp.find("Class")
    assert class_el is not None and class_el.text == "Calendar"
    assert add_resp.children[0].tag == "Class"  # first child, per XSD order


# --------------------------------------------------------------------------- #
# GetChanges=0 suppression (R3125)
# --------------------------------------------------------------------------- #


def _auth() -> dict[str, str]:
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": WBXML_CONTENT_TYPE}


def _sync_url() -> str:
    # device_id MUST match EasClient's default: the test primes through EasClient
    # and then replays that SyncKey through these raw posts. A different device_id
    # would present a key minted for one device to a device that has never synced,
    # which the re-provisioning guard (base.find_sync_state) correctly rejects with
    # Status 3 — the test would then be exercising that guard rather than the
    # GetChanges=0 suppression it exists to verify.
    query = build_base64_query(
        EasQuery(
            command="Sync",
            device_id="TestDevice1",
            device_type="Test",
            protocol_version="16.1",
        )
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _sync_request(collection_id: str, sync_key: str, *, get_changes: str | None) -> Element:
    collection = Element("AirSync", "Collection")
    collection.add(Element("AirSync", "SyncKey", text=sync_key))
    collection.add(Element("AirSync", "CollectionId", text=collection_id))
    if get_changes is not None:
        collection.add(Element("AirSync", "GetChanges", text=get_changes))
    collections = Element("AirSync", "Collections")
    collections.add(collection)
    root = Element("AirSync", "Sync")
    root.add(collections)
    return root


async def test_get_changes_zero_suppresses_server_changes(eas: Fixture) -> None:
    """S19_TC26/R3125: with GetChanges=0 on a non-zero SyncKey and a pending
    server change, the response is empty (no Collection/Commands at all) — the
    client asked not to receive changes. GetChanges absent (default TRUE) still
    returns the change."""
    factory, client = eas
    eas_client = _client(client)
    inbox = await _collection_id(eas_client, 2)  # default Inbox folder
    _deliver(factory, "first")  # one item so the first real Sync advances the key
    # Prime, then sync it out to reach a real (non-zero-watermark) key.
    key = _key(await eas_client.sync(inbox, "0"))
    key = _key(await eas_client.sync(inbox, key, body_type=1))
    _deliver(factory, "later")  # a pending change against `key`

    suppressed = await client.post(
        _sync_url(), data=encode(_sync_request(inbox, key, get_changes="0")), headers=_auth()
    )
    assert suppressed.status == 200
    assert await suppressed.read() == b""  # empty response, ResponseData.Item is null

    returned = await client.post(
        _sync_url(), data=encode(_sync_request(inbox, key, get_changes=None)), headers=_auth()
    )
    tree = decode(await returned.read())
    collection = _child(_child(tree, "Collections"), "Collection")
    assert collection.find("Commands") is not None  # default GetChanges returns the change


def _key(collection: Element) -> str:
    sync_key = collection.find("SyncKey")
    assert sync_key is not None and sync_key.text is not None
    return sync_key.text


# --------------------------------------------------------------------------- #
# Calendar Add EndTime discriminator (R4440 vs S18_TC03)
# --------------------------------------------------------------------------- #


async def test_calendar_add_without_end_time_succeeds(eas: Fixture) -> None:
    """S18_TC03 setup: CreateCalendar adds an appointment carrying no EndTime
    element (only Subject/MeetingStatus/UID/Timezone/Attendees) and depends on
    it succeeding so the item is later found and sent as a meeting request."""
    _factory, client = eas
    eas_client = _client(client)
    calendar = await _collection_id(eas_client, 8)  # default Calendar folder
    add_resp = await _sync_add(
        eas_client,
        calendar,
        class_name=None,
        fields=[
            ("Calendar", "Subject", "m1"),
            ("Calendar", "MeetingStatus", "1"),
            ("Calendar", "UID", "uid-1"),
        ],
    )
    assert _text(add_resp, "Status") == "1"
    assert add_resp.find("ServerId") is not None


async def test_calendar_add_with_empty_end_time_is_status_6(eas: Fixture) -> None:
    """S19_TC24/R4440: a calendar Add whose EndTime element is present but empty
    is a malformed item -> per-command Status 6."""
    _factory, client = eas
    eas_client = _client(client)
    calendar = await _collection_id(eas_client, 8)
    add_resp = await _sync_add(
        eas_client,
        calendar,
        class_name=None,
        fields=[("Calendar", "Subject", "m2"), ("Calendar", "EndTime", None)],
    )
    assert _text(add_resp, "Status") == "6"
