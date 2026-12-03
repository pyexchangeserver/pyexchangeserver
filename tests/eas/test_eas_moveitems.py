"""MoveItems command tests: the full per-Move status matrix and Sync visibility.

Status semantics mirror MS-ASCMD S10 (TC01-TC07) and S21_TC04: 3 success with a
newly minted DstMsgId, 1 bad source folder/item, 2 bad destination, 4 source ==
destination, 5 duplicate item in one request, 105 destination is the recipient
information cache, and the common Status 103 at the root for structurally
invalid requests.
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
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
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
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _message(subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content("body")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], *subjects: str) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for subject in subjects:
            deliver(session, mailbox, _message(subject))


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


def _move_request(*moves: tuple[str, str, str]) -> Element:
    """Build a MoveItems request from (SrcMsgId, SrcFldId, DstFldId) triples."""
    request = Element("Move", "MoveItems")
    for src_msg, src_fld, dst_fld in moves:
        move = request.add(Element("Move", "Move"))
        move.add(Element("Move", "SrcMsgId", text=src_msg))
        move.add(Element("Move", "SrcFldId", text=src_fld))
        move.add(Element("Move", "DstFldId", text=dst_fld))
    return request


async def _move(eas_client: EasClient, *moves: tuple[str, str, str]) -> Element:
    response = await eas_client.send("MoveItems", _move_request(*moves))
    assert response is not None
    assert (response.ns, response.tag) == ("Move", "MoveItems")
    return response


async def _synced_server_ids(eas_client: EasClient, fid: str) -> tuple[str, list[str]]:
    """Prime + sync one collection; return (latest SyncKey, Add ServerIds)."""
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    collection = await eas_client.sync_poll(fid, key)
    if collection is None:  # empty folder: nothing to report
        return key, []
    commands = collection.find("Commands")
    assert commands is not None
    ids = [_text(c, "ServerId") for c in commands.children if c.tag == "Add"]
    return _text(collection, "SyncKey"), ids


async def test_move_succeeds_with_status_3_and_new_server_id(eas: Fixture) -> None:
    """S10_TC01: Status 3, SrcMsgId echoed, DstMsgId newly assigned (R285/R290)."""
    factory, client = eas
    _deliver(factory, "movable")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, (server_id, inbox, deleted))
    (entry,) = response.children
    assert entry.tag == "Response"
    assert _text(entry, "SrcMsgId") == server_id
    assert _text(entry, "Status") == "3"
    assert _text(entry, "DstMsgId") != server_id


async def test_move_is_delete_in_source_and_add_in_destination_sync(eas: Fixture) -> None:
    """S10_TC01/R289: the next Syncs report Delete (source) and Add (destination)."""
    factory, client = eas
    _deliver(factory, "crossing")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    inbox_key, (server_id,) = await _synced_server_ids(eas_client, inbox)
    deleted_key, _ = await _synced_server_ids(eas_client, deleted)

    response = await _move(eas_client, (server_id, inbox, deleted))
    dst_msg_id = _text(response.children[0], "DstMsgId")

    source = await eas_client.sync(inbox, inbox_key)
    commands = source.find("Commands")
    assert commands is not None
    deletes = [c for c in commands.children if c.tag == "Delete"]
    assert [_text(d, "ServerId") for d in deletes] == [server_id]

    destination = await eas_client.sync(deleted, deleted_key)
    commands = destination.find("Commands")
    assert commands is not None
    adds = [c for c in commands.children if c.tag == "Add"]
    assert [_text(a, "ServerId") for a in adds] == [dst_msg_id]
    app = adds[0].find("ApplicationData")
    assert app is not None
    assert _text(app, "Subject") == "crossing"


async def test_unknown_source_folder_returns_status_1(eas: Fixture) -> None:
    """S10_TC02: an unrecognized SrcFldId fails that Move with Status 1."""
    factory, client = eas
    _deliver(factory, "stranded")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, (server_id, "Invalid SrcFldId", deleted))
    assert _text(response.children[0], "Status") == "1"
    assert response.children[0].find("DstMsgId") is None


async def test_item_already_moved_out_returns_status_1(eas: Fixture) -> None:
    """S10_TC03/R4208: re-moving an item that left the source folder -> Status 1."""
    factory, client = eas
    _deliver(factory, "twice")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    first = await _move(eas_client, (server_id, inbox, deleted))
    assert _text(first.children[0], "Status") == "3"
    second = await _move(eas_client, (server_id, inbox, deleted))
    assert _text(second.children[0], "Status") == "1"


async def test_unknown_destination_folder_returns_status_2(eas: Fixture) -> None:
    """S10_TC04: an unrecognized DstFldId fails that Move with Status 2."""
    factory, client = eas
    _deliver(factory, "nowhere")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, (server_id, inbox, "Invalid DstFldId"))
    assert _text(response.children[0], "Status") == "2"


async def test_same_source_and_destination_returns_status_4(eas: Fixture) -> None:
    """S10_TC05: destination equal to the source -> Status 4."""
    factory, client = eas
    _deliver(factory, "staying")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, (server_id, inbox, inbox))
    assert _text(response.children[0], "Status") == "4"


async def test_same_item_twice_in_one_request_returns_status_5(eas: Fixture) -> None:
    """S10_TC06/R4222: two destinations for one item -> first wins, second gets 5."""
    factory, client = eas
    _deliver(factory, "contested")
    inbox = _fid(factory, SpecialFolder.INBOX)
    deleted = _fid(factory, SpecialFolder.DELETED)
    sent = _fid(factory, SpecialFolder.SENT)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)
    deleted_key, _ = await _synced_server_ids(eas_client, deleted)
    sent_key, _ = await _synced_server_ids(eas_client, sent)

    response = await _move(eas_client, (server_id, inbox, deleted), (server_id, inbox, sent))
    assert [_text(entry, "Status") for entry in response.children] == ["3", "5"]

    # The item landed in the first destination and only there (TC06's assert).
    landed = await eas_client.sync(deleted, deleted_key)
    commands = landed.find("Commands")
    assert commands is not None
    assert [c.tag for c in commands.children] == ["Add"]
    assert await eas_client.sync_poll(sent, sent_key) is None  # quiet: no changes


async def test_multi_move_reports_mixed_results_in_order(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "first", "second")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, server_ids = await _synced_server_ids(eas_client, inbox)
    good, bad_dst = server_ids

    response = await _move(
        eas_client,
        (good, inbox, deleted),
        (bad_dst, inbox, "9999999"),
        ("424242", inbox, deleted),
    )
    assert [_text(entry, "Status") for entry in response.children] == ["3", "2", "1"]
    assert [_text(entry, "SrcMsgId") for entry in response.children] == [
        good,
        bad_dst,
        "424242",
    ]


async def test_move_into_recipient_info_cache_returns_status_105(eas: Fixture) -> None:
    """S21_TC04/R4821: the virtual RI folder is an invalid destination."""
    factory, client = eas
    _deliver(factory, "cached")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, (server_id, inbox, "RI"))
    assert _text(response.children[0], "Status") == "105"


async def test_move_missing_required_element_returns_root_status_103(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "incomplete")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    request = Element("Move", "MoveItems")
    move = request.add(Element("Move", "Move"))
    move.add(Element("Move", "SrcMsgId", text=server_id))
    move.add(Element("Move", "SrcFldId", text=inbox))  # DstFldId omitted
    response = await eas_client.send("MoveItems", request)
    assert response is not None
    assert _text(response, "Status") == "103"
    assert response.find("Response") is None

    # The malformed request must not have applied the move.
    retry = await _move(eas_client, (server_id, inbox, deleted))
    assert _text(retry.children[0], "Status") == "3"


async def test_more_than_1000_moves_returns_root_status_103(eas: Fixture) -> None:
    """S10_TC07/R5653: over the request-size limit -> common Status 103."""
    factory, client = eas
    _deliver(factory, "bulky")
    inbox, deleted = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.DELETED)
    eas_client = _client(client)
    _key, (server_id,) = await _synced_server_ids(eas_client, inbox)

    response = await _move(eas_client, *[(server_id, inbox, deleted)] * 1001)
    assert _text(response, "Status") == "103"
    assert response.find("Response") is None


async def test_empty_move_items_request_returns_root_status_103(eas: Fixture) -> None:
    _factory, client = eas
    response = await _client(client).send("MoveItems", Element("Move", "MoveItems"))
    assert response is not None
    assert _text(response, "Status") == "103"
