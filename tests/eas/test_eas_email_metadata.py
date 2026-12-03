"""MS-ASEMAIL metadata / flag / category serialization and Change round-trips.

Mirrors the S01 email-class asserts against our Email serializer and Sync write
path (Linux-native stand-ins for the windows-latest conformance run):

* Add serialization carries a required email2:ConversationIndex (R350), an empty
  email:Categories container (R318) and an empty email:Flag container (R439).
* A Change replaces Read / Flag / Categories and the modified item round-trips
  when the client re-syncs from the pre-change key (TC04/TC07/TC08 shape).
* Child namespaces/order are pinned (Flag.DateCompleted is Tasks-namespaced;
  Conversation fields are Email2; Categories/Category are Email).
"""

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
from pyexchangeserver.eas.dataclasses.email import (
    CATEGORIES_KEY,
    FLAG_KEY,
    _conversation_id_bytes,
    _stable_guid,
    serialize_email,
)
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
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
)

Fixture = tuple[sessionmaker[Session], TestClient]


def _message(subject: str, body: str = "body") -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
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


def _data(element: Element, tag: str) -> bytes:
    value = _child(element, tag).data
    assert value is not None, f"<{tag}> has no opaque data"
    return value


def _deliver(factory: sessionmaker[Session], *raws: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for raw in raws:
            deliver(session, mailbox, raw)


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        return str(inbox.fid)


def _only_item(factory: sessionmaker[Session]) -> Item:
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None
        return item


# --- request builders (mirror the client's Change ApplicationData) --------- #


def _categories_element(*names: str) -> Element:
    categories = Element("Email", "Categories")
    for name in names:
        categories.add(Element("Email", "Category", text=name))
    return categories


def _flag_element(**fields: str) -> Element:
    flag = Element("Email", "Flag")
    if "Status" in fields:
        flag.add(Element("Email", "Status", text=fields["Status"]))
    if "FlagType" in fields:
        flag.add(Element("Email", "FlagType", text=fields["FlagType"]))
    if "DateCompleted" in fields:  # tasks:DateCompleted — Tasks-namespaced
        flag.add(Element("Tasks", "DateCompleted", text=fields["DateCompleted"]))
    if "CompleteTime" in fields:
        flag.add(Element("Email", "CompleteTime", text=fields["CompleteTime"]))
    return flag


def _change(server_id: str, *children: Element) -> Element:
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    app = change.add(Element("AirSync", "ApplicationData"))
    for child in children:
        app.add(child)
    return commands


def _change_echo(collection: Element, server_id: str) -> Element:
    """The ApplicationData of the Change command echoing our item back."""
    commands = collection.find("Commands")
    assert commands is not None, "expected a Commands block echoing the change"
    for cmd in commands.children:
        if cmd.tag == "Change" and _text(cmd, "ServerId") == server_id:
            return _child(cmd, "ApplicationData")
    raise AssertionError(f"no Change echo for ServerId {server_id}")


# --- Add serialization ----------------------------------------------------- #


async def test_add_serialization_metadata_fields(eas: Fixture) -> None:
    """An email Add carries ConversationId/Index (Email2), an empty Categories
    container (R318) and an empty Flag container (R439)."""
    factory, client = eas
    _deliver(factory, _message("OnlyMetadata"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = _child(await eas_client.sync(fid, key, body_type=1), "Commands", "Add", "ApplicationData")

    # email2:ConversationIndex is required (R350) and must be non-empty opaque
    # bytes ([MS-ASDTYPE] 2.6 Bytes) — NEVER inline text (an iOS client rejects
    # the whole item otherwise); ConversationId is present alongside it, also
    # opaque.
    index = _child(app, "ConversationIndex")
    assert index.ns == "Email2"
    assert index.text is None
    assert index.data

    conv_id = _child(app, "ConversationId")
    assert conv_id.ns == "Email2"
    assert conv_id.text is None
    assert conv_id.data

    # Empty Categories container (R318): present, no Category children.
    categories = _child(app, "Categories")
    assert categories.ns == "Email"
    assert categories.children == []

    # Empty Flag container (R439): present, no children.
    flag = _child(app, "Flag")
    assert flag.ns == "Email"
    assert flag.children == []

    assert _text(app, "Read") == "0"  # ReceivedAsBcc is never emitted (R649)
    assert app.find("ReceivedAsBcc") is None


def test_conversation_index_is_deterministic_and_synthesized(eas: Fixture) -> None:
    """With no stored thread state the ConversationIndex is synthesized from the
    message and stable across serializations (a client re-sync must not see it
    change)."""
    factory, _client_unused = eas
    # No Message-ID -> B10 delivery-time synthesis stamps nothing (it mints only
    # from a thread token), so conversation_index stays NULL and this exercises
    # the serializer's synthesis fallback exactly as before.
    no_id = EmailMessage()
    no_id["From"] = "Bob Sender <bob@example.net>"
    no_id["To"] = "Alice Example <alice@example.com>"
    no_id["Subject"] = "Stable"
    no_id.set_content("body")
    _deliver(factory, no_id.as_bytes())
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None and item.conversation_index is None
        first = _data(serialize_email(item, []), "ConversationIndex")
        second = _data(serialize_email(item, []), "ConversationIndex")
    assert first == second
    assert len(first) == 22 and first[0] == 0x01  # PidTagConversationIndex header


def test_conversation_fields_are_wbxml_opaque_not_inline_text(eas: Fixture) -> None:
    """ConversationId/ConversationIndex ([MS-ASDTYPE] 2.6 Bytes) must round-trip
    the WBXML wire as OPAQUE (token 0xC3), never as inline STR_I text (token
    0x03) — an iOS client rejects the whole item when they arrive as text. Encode
    the serialized Add and re-decode it, asserting both fields decode into
    ``.data`` (never ``.text``), and that the raw wire bytes actually carry the
    OPAQUE token + length prefix immediately before each payload."""
    factory, _client_unused = eas
    _deliver(factory, _message("OpaqueCheck"))
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])
        wire = encode(app)
        index_bytes = _data(app, "ConversationIndex")
        id_bytes = _data(app, "ConversationId")

    # Round-trip through the wire: both fields must decode into .data, and
    # .text must stay unset (the bug shape had the payload land in .text).
    decoded = decode(wire)
    index_el = _child(decoded, "ConversationIndex")
    id_el = _child(decoded, "ConversationId")
    assert index_el.text is None and index_el.data == index_bytes
    assert id_el.text is None and id_el.data == id_bytes

    # Both payloads are < 128 bytes, so WBXML's multi-byte length prefix is a
    # single byte: OPAQUE (0xC3) + length-byte + payload must appear verbatim.
    assert bytes([0xC3, len(index_bytes)]) + index_bytes in wire
    assert bytes([0xC3, len(id_bytes)]) + id_bytes in wire


def test_conversation_id_bytes_guards_bad_stored_hex() -> None:
    """``_conversation_id_bytes`` mirrors the EWS analogue's guard
    (``ews.serializers._conversation_id_guid``): a stored ``conversation_id``
    that fails to decode as hex, or that decodes to anything other than 16
    bytes, must fall back to the 16-byte stable guid rather than raising
    (an unguarded ``bytes.fromhex`` ValueError would abort the ENTIRE Sync
    response — total inbox loss) or emitting a wrong-length ConversationId
    that iOS rejects.
    """
    # (a) a normal 32-char hex conversation_id decodes to exactly those bytes.
    valid_hex = "0123456789abcdef0123456789abcdef"
    item = Item(conversation_id=valid_hex, internet_message_id="<msg@example.net>")
    result = _conversation_id_bytes(item)
    assert result == bytes.fromhex(valid_hex)
    assert len(result) == 16

    bad_ids = (
        "thread-root-abc@example.com",  # (b) non-hex
        "ABC",  # (c) odd-length hex
        "AB" * 30,  # (d) valid hex, but 30 bytes decoded — too long
    )
    for bad_id in bad_ids:
        item = Item(conversation_id=bad_id, internet_message_id="<msg2@example.net>")
        result = _conversation_id_bytes(item)
        assert len(result) == 16, bad_id
        assert result == _stable_guid(item), bad_id


# --- Change round-trips ---------------------------------------------------- #


async def test_categories_change_round_trip(eas: Fixture) -> None:
    """Adding then clearing Categories on a Change round-trips (TC04 shape):
    the populated set echoes back, an empty Categories clears it (R319)."""
    factory, client = eas
    _deliver(factory, _message("Cat"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    # Add a category, then re-sync from the pre-change key to see the echo.
    await eas_client.sync(fid, key, commands=_change(server_id, _categories_element("Work")))
    echo = _change_echo(await eas_client.sync(fid, key, body_type=1), server_id)
    categories = _child(echo, "Categories")
    assert [c.text for c in categories.children if c.tag == "Category"] == ["Work"]
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert any(p.prop_key == CATEGORIES_KEY for p in item.properties)

    # Clear via an empty Categories container; the echo shows the empty container.
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    await eas_client.sync(fid, key, commands=_change(server_id, _categories_element()))
    echo = _change_echo(await eas_client.sync(fid, key, body_type=1), server_id)
    cleared = _child(echo, "Categories")
    assert cleared.children == []
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert not any(p.prop_key == CATEGORIES_KEY for p in item.properties)


async def test_flag_change_round_trip_and_clear(eas: Fixture) -> None:
    """A follow-up Flag set on a Change round-trips with correct child
    namespaces, and an empty Flag clears it (S03 clear shape)."""
    factory, client = eas
    _deliver(factory, _message("Flagged"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    flag = _flag_element(
        Status="2",
        FlagType="Flag for follow up",
        CompleteTime="2026-07-11T09:00:00.000Z",
        DateCompleted="2026-07-11T09:00:00.000Z",
    )
    await eas_client.sync(fid, key, commands=_change(server_id, flag))
    echo = _change_echo(await eas_client.sync(fid, key, body_type=1), server_id)
    echoed = _child(echo, "Flag")
    assert _text(echoed, "Status") == "2"
    assert _text(echoed, "FlagType") == "Flag for follow up"
    # DateCompleted is Tasks-namespaced; Status/FlagType/CompleteTime are Email.
    assert _child(echoed, "Status").ns == "Email"
    assert _child(echoed, "CompleteTime").ns == "Email"
    assert _child(echoed, "DateCompleted").ns == "Tasks"

    # Clear with an empty Flag node.
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    await eas_client.sync(fid, key, commands=_change(server_id, Element("Email", "Flag")))
    echo = _change_echo(await eas_client.sync(fid, key, body_type=1), server_id)
    assert _child(echo, "Flag").children == []
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert not any(p.prop_key == FLAG_KEY for p in item.properties)


async def test_flag_status_zero_clears(eas: Fixture) -> None:
    """A Flag whose Status is 0 clears the flag ([MS-ASEMAIL] 2.2.2.27)."""
    factory, client = eas
    _deliver(factory, _message("Clearable"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    await eas_client.sync(fid, key, commands=_change(server_id, _flag_element(Status="2")))
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    await eas_client.sync(fid, key, commands=_change(server_id, _flag_element(Status="0")))
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert not any(p.prop_key == FLAG_KEY for p in item.properties)


async def test_read_flag_and_categories_change_together(eas: Fixture) -> None:
    """Read + Flag + Categories changed together all round-trip (TC08 shape:
    the full item echoes with every changed block present)."""
    factory, client = eas
    _deliver(factory, _message("AllThree"))
    fid = _inbox_fid(factory)
    eas_client = _client(client)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    key = _text(listed, "SyncKey")

    change = _change(
        server_id,
        Element("Email", "Read", text="1"),
        _flag_element(Status="2", FlagType="Follow up"),
        _categories_element("Red"),
    )
    await eas_client.sync(fid, key, commands=change)
    echo = _change_echo(await eas_client.sync(fid, key, body_type=1), server_id)
    assert _text(echo, "Read") == "1"
    assert _child(echo, "Flag").find("Status") is not None
    assert [c.text for c in _child(echo, "Categories").children if c.tag == "Category"] == ["Red"]
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.is_read is True
