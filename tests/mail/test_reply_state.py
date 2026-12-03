"""The replied / forwarded state of a message, on both protocols.

PidTagLastVerbExecuted / ExecutionTime (0x1081 / 0x1082, [MS-OXOMSG] 2.2.1.14 / 2.2.1.15) are what
EWS reads and writes; EAS serves the same state as ``email2:LastVerbExecuted`` (1 reply to sender,
2 reply to all, 3 forward) and ``email2:LastVerbExecutionTime`` ([MS-ASEMAIL] 2.2.2.44 / 2.2.2.45).
Answering a message sets it (EWS ReplyToItem / ReplyAllToItem / ForwardItem, EAS SmartReply /
SmartForward) and bumps the item's change number, so other devices get a Change.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import replystate
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

_OWNER = "alice@example.com"
_SOURCE = (
    b"From: carol@remote.example\r\nTo: alice@example.com, dave@remote.example\r\n"
    b"Subject: plan\r\nMessage-ID: <plan@remote.example>\r\n\r\nbody\r\n"
)


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'q2.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _OWNER, "pw", display_name="Alice")
        create_user(session, "bob@example.com", "pw")
    return factory


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory = _factory(tmp_path)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory = _factory(tmp_path)
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _seed(factory: sessionmaker[Session]) -> tuple[int, int, int]:
    """The source message: ``(mailbox id, mid, change number)``."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _SOURCE)
        return item.mailbox_id, item.mid, item.change_number


def _source(factory: sessionmaker[Session], mid: int) -> tuple[int, dict[str, str | None]]:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return item.change_number, {p.prop_key: p.value_text for p in item.properties}


async def _smart(client: TestClient, command: str, mid: int, to: str) -> None:
    c = EasClient(client, username=_OWNER, password="pw")
    request = WbxmlElement("ComposeMail", command)
    request.add(WbxmlElement("ComposeMail", "ClientId", text="c1"))
    source = request.add(WbxmlElement("ComposeMail", "Source"))
    source.add(WbxmlElement("ComposeMail", "ItemId", text=str(mid)))
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    mime = f"From: {_OWNER}\r\nTo: {to}\r\nSubject: Re: plan\r\n\r\nreply\r\n".encode()
    request.add(WbxmlElement("ComposeMail", "Mime", data=mime))
    assert await c.send(command, request) is None


def _email2(factory: sessionmaker[Session], mid: int) -> dict[str, str]:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        app = serialize_email(item, [])
        return {child.tag: (child.text or "") for child in app.children if child.ns == "Email2"}


# --- EAS ---------------------------------------------------------------------------------------


def test_r1_a_message_nobody_answered_serves_neither_element(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    _box, mid, _cn = _seed(factory)
    served = _email2(factory, mid)
    assert "LastVerbExecuted" not in served and "LastVerbExecutionTime" not in served


@pytest.mark.parametrize(
    ("command", "to", "verb", "eas_value"),
    [
        ("SmartReply", "carol@remote.example", replystate.REPLY_TO_SENDER, "1"),
        ("SmartReply", "carol@remote.example, dave@remote.example", replystate.REPLY_TO_ALL, "2"),
        ("SmartForward", "bob@example.com", replystate.FORWARD, "3"),
    ],
)
async def test_r1_smart_commands_mark_the_source(
    eas: Fixture, command: str, to: str, verb: int, eas_value: str
) -> None:
    factory, client = eas
    _box, mid, before = _seed(factory)
    await _smart(client, command, mid, to)
    change, props = _source(factory, mid)
    assert props[replystate.LAST_VERB_KEY] == str(verb)
    assert change > before  # a Change for the other devices
    served = _email2(factory, mid)
    assert served["LastVerbExecuted"] == eas_value
    assert served["LastVerbExecutionTime"].endswith("Z")


# --- EWS ---------------------------------------------------------------------------------------


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


async def _respond(c: EwsClient, element: str, item_id: str, disposition: str) -> Element:
    body = (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:{element}>'
        "<t:ToRecipients><t:Mailbox><t:EmailAddress>carol@remote.example</t:EmailAddress>"
        "</t:Mailbox></t:ToRecipients>"
        f'<t:ReferenceItemId Id="{escape(item_id)}"/></t:{element}></m:Items></m:CreateItem>'
    )
    response = await c.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success"
    return message


async def _extended(c: EwsClient, item_id: str) -> dict[str, str]:
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        '<t:ExtendedFieldURI PropertyTag="0x1081" PropertyType="Integer"/>'
        '<t:ExtendedFieldURI PropertyTag="0x1082" PropertyType="SystemTime"/>'
        "</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{escape(item_id)}"/></m:ItemIds></m:GetItem>'
    )
    response = await c.call(body)
    found: dict[str, str] = {}
    for prop in response.iter(f"{{{NS_T}}}ExtendedProperty"):
        uri = prop.find(f"{{{NS_T}}}ExtendedFieldURI")
        value = prop.find(f"{{{NS_T}}}Value")
        assert uri is not None and value is not None
        found[uri.get("PropertyTag", "")] = value.text or ""
    return found


@pytest.mark.parametrize(
    ("element", "verb"),
    [
        ("ReplyToItem", "102"),
        ("ReplyAllToItem", "103"),
        ("ForwardItem", "104"),
    ],
)
async def test_r1_response_objects_mark_the_original(ews: Fixture, element: str, verb: str) -> None:
    factory, client = ews
    box, mid, before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    await _respond(c, element, item_id, "SendAndSaveCopy")
    found = await _extended(c, item_id)
    assert found["0x1081"] == verb
    assert found["0x1082"].endswith("Z")
    assert _source(factory, mid)[0] > before


async def test_r1_a_saved_reply_draft_does_not_mark_the_original(ews: Fixture) -> None:
    factory, client = ews
    box, mid, before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    await _respond(c, "ReplyToItem", item_id, "SaveOnly")
    assert await _extended(c, item_id) == {}
    assert _source(factory, mid)[0] == before


async def test_r1_a_client_written_state_is_stored_and_served_to_eas(ews: Fixture) -> None:
    """A client that writes 0x1081 / 0x1082 (an Outlook-style UpdateItem) is echoed over EWS,
    and EAS serves it as email2:LastVerbExecuted -- the one state, both protocols."""
    factory, client = ews
    box, mid, _before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    change_key = await c._current_change_key(item_id, "ItemId", c.get_item)
    body = (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{escape(item_id)}" ChangeKey="{change_key}"/>'
        "<t:Updates>"
        '<t:SetItemField><t:ExtendedFieldURI PropertyTag="4225" PropertyType="Integer"/>'
        '<t:Message><t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="4225" '
        'PropertyType="Integer"/><t:Value>104</t:Value></t:ExtendedProperty></t:Message>'
        "</t:SetItemField>"
        '<t:SetItemField><t:ExtendedFieldURI PropertyTag="0x1082" PropertyType="SystemTime"/>'
        '<t:Message><t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="0x1082" '
        'PropertyType="SystemTime"/><t:Value>2026-10-17T09:00:00Z</t:Value></t:ExtendedProperty>'
        "</t:Message></t:SetItemField>"
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await c.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success"
    assert await _extended(c, item_id) == {"0x1081": "104", "0x1082": "2026-10-17T09:00:00Z"}
    served = _email2(factory, mid)
    assert served["LastVerbExecuted"] == "3"
    assert served["LastVerbExecutionTime"] == "2026-10-17T09:00:00.000Z"


@pytest.mark.parametrize("verb", ["0", "105", "junk"])
def test_r1_a_verb_eas_cannot_express_serves_nothing(tmp_path: Path, verb: str) -> None:
    factory = _factory(tmp_path)
    _box, mid, _cn = _seed(factory)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        replystate._set(item, replystate.LAST_VERB_KEY, verb)
    assert "LastVerbExecuted" not in _email2(factory, mid)
