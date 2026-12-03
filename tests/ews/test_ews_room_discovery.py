"""EWS room discovery (MS-OXWSGTRM GetRoomLists/GetRooms) — the room picker.

Room-lists are synthetic: one PublicDL entry ``rooms@{domain}`` per
room-bearing domain, derived from Room-typed mailboxes (no stored grouping
table); GetRooms expands that address back to the domain's Room mailboxes.
Driven over real SOAP through the in-process EwsClient. The GTRM envelope is
asserted directly — ResponseClass sits ON the top-level response element with
no ResponseMessages batch wrapper (the envelope-trap regression guard).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from xml.etree.ElementTree import Element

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

_USER = "user@example.com"
_LONER = "loner@rooms-free.example"
_ROOM_ONE = "room1@example.com"
_ROOM_TWO = "room2@example.com"
_ROOM_ANNEX = "room3@annex.example"

#: ``(address, display_name, mailbox_type)`` per provisioned principal.
_ROOMFUL = (
    (_USER, "Plain User", "User"),
    (_LONER, "Roomless Loner", "User"),
    (_ROOM_ONE, "Room One", "Room"),
    (_ROOM_TWO, "Room Two", "Room"),
    (_ROOM_ANNEX, "Annex Room", "Room"),
)
_ROOMLESS = ((_USER, "Plain User", "User"),)


async def _start(tmp_path: Path, users: Sequence[tuple[str, str, str]]) -> Fixture:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rooms.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address, display_name, mailbox_type in users:
            create_user(
                session, address, "pw", display_name=display_name, mailbox_type=mailbox_type
            )
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    return factory, client


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory, client = await _start(tmp_path, _ROOMFUL)
    try:
        yield factory, client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def ews_no_rooms(tmp_path: Path) -> AsyncIterator[Fixture]:
    factory, client = await _start(tmp_path, _ROOMLESS)
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _client(http: TestClient) -> EwsClient:
    return EwsClient(http, username=_USER, password="pw")


def _child_text(element: Element, local: str) -> str | None:
    child = element.find(_t(local))
    return child.text if child is not None else None


def _assert_gtrm_success(response: Element, name: str) -> None:
    """The hand-rolled GTRM shape: ResponseClass ON the response element, NoError
    ResponseCode directly inside, and NO ResponseMessages batch anywhere."""
    assert response.tag == _m(name)
    assert response.get("ResponseClass") == "Success"
    code = response.find(_m("ResponseCode"))
    assert code is not None and code.text == "NoError"
    assert response.find(f".//{_m('ResponseMessages')}") is None, (
        "GTRM must not use the ResponseMessages batch shape"
    )


async def _get_rooms(http: TestClient, address: str) -> Element:
    body_xml = (
        "<m:GetRooms><m:RoomList>"
        f"<t:EmailAddress>{address}</t:EmailAddress>"
        "</m:RoomList></m:GetRooms>"
    )
    return await _client(http).call(body_xml)


async def test_get_room_lists_emits_one_public_dl_per_room_domain(ews: Fixture) -> None:
    _factory, http = ews
    response = await _client(http).call("<m:GetRoomLists/>")
    _assert_gtrm_success(response, "GetRoomListsResponse")
    room_lists = response.find(_m("RoomLists"))
    assert room_lists is not None
    addresses = room_lists.findall(_t("Address"))
    # Exactly one entry per room-BEARING domain: example.com holds two rooms
    # (deduplicated to one list) and annex.example one; rooms-free.example has
    # only a plain User, so no entry.
    assert len(addresses) == 2
    emails = set()
    for address in addresses:
        assert _child_text(address, "Name") == "Rooms"
        assert _child_text(address, "RoutingType") == "SMTP"
        assert _child_text(address, "MailboxType") == "PublicDL"
        emails.add(_child_text(address, "EmailAddress"))
    assert emails == {"rooms@example.com", "rooms@annex.example"}


async def test_get_rooms_expands_list_to_room_mailboxes_only(ews: Fixture) -> None:
    _factory, http = ews
    response = await _get_rooms(http, "rooms@example.com")
    _assert_gtrm_success(response, "GetRoomsResponse")
    rooms = response.find(_m("Rooms"))
    assert rooms is not None
    entries: dict[str, str] = {}
    for room in rooms.findall(_t("Room")):
        room_id = room.find(_t("Id"))
        assert room_id is not None, "t:Room must wrap a single t:Id (EmailAddressType)"
        assert _child_text(room_id, "RoutingType") == "SMTP"
        assert _child_text(room_id, "MailboxType") == "Mailbox"
        email = _child_text(room_id, "EmailAddress")
        name = _child_text(room_id, "Name")
        assert email is not None and name is not None
        entries[email] = name
    # One t:Room per Room mailbox in the domain — never the plain Users
    # (user@example.com) and never another domain's room (annex.example).
    assert entries == {_ROOM_ONE: "Room One", _ROOM_TWO: "Room Two"}


async def test_get_rooms_unknown_list_returns_empty_success(ews: Fixture) -> None:
    _factory, http = ews
    response = await _get_rooms(http, "rooms@nonesuch.example")
    _assert_gtrm_success(response, "GetRoomsResponse")
    rooms = response.find(_m("Rooms"))
    assert rooms is not None
    assert rooms.findall(_t("Room")) == []


async def test_get_room_lists_empty_when_no_rooms(ews_no_rooms: Fixture) -> None:
    _factory, http = ews_no_rooms
    response = await _client(http).call("<m:GetRoomLists/>")
    _assert_gtrm_success(response, "GetRoomListsResponse")
    room_lists = response.find(_m("RoomLists"))
    assert room_lists is not None
    assert room_lists.findall(_t("Address")) == []
