"""End-to-end EWS notifications ([MS-OXWSNTIF]) tests.

Drives Subscribe / GetEvents / Unsubscribe / GetStreamingEvents over the
in-process aiohttp EWS server with real SOAP envelopes and Basic auth. Events
are exercised through the real store write path (delivery, update, delete,
move), so the projection in :mod:`pyexchangeserver.store.notifications` is
verified against genuine change-number-stamped rows and tombstones.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    NotificationSubscription,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    move_item,
    session_scope,
    update_item,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ntif.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        create_user(session, "bob@example.com", "pw", display_name="Bob Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient, address: str = "alice@example.com") -> EwsClient:
    return EwsClient(client, username=address, password="pw")


# --------------------------------------------------------------------------- #
# XML helpers (namespace-agnostic: match on local-name)
# --------------------------------------------------------------------------- #


def _lname(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _find(element: Element, name: str) -> Element | None:
    return next((e for e in element.iter() if _lname(e) == name), None)


def _find_all(element: Element, name: str) -> list[Element]:
    return [e for e in element.iter() if _lname(e) == name]


def _text(element: Element, name: str) -> str:
    node = _find(element, name)
    assert node is not None and node.text is not None, f"missing <{name}>"
    return node.text


# --------------------------------------------------------------------------- #
# Store helpers
# --------------------------------------------------------------------------- #


def _mailbox(factory: sessionmaker[Session], address: str) -> Mailbox:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        session.expunge(mailbox)
        return mailbox


def _message(subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content("body")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], address: str, *subjects: str) -> None:
    mailbox_id = _mailbox(factory, address).id
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        for subject in subjects:
            deliver(session, mailbox, _message(subject))


def _inbox_fid(factory: sessionmaker[Session], address: str) -> int:
    mailbox_id = _mailbox(factory, address).id
    with session_scope(factory) as session:
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        return inbox.fid


# --------------------------------------------------------------------------- #
# Request builders
# --------------------------------------------------------------------------- #


def _event_types_xml(event_types: list[str]) -> str:
    inner = "".join(f"<t:EventType>{name}</t:EventType>" for name in event_types)
    return f"<t:EventTypes>{inner}</t:EventTypes>"


async def _subscribe_pull(
    ews_client: EwsClient,
    *,
    folder_refs: list[str] | None = None,
    event_types: list[str],
    all_folders: bool = False,
) -> Element:
    if all_folders or not folder_refs:
        folders_xml = ""
        attr = ' SubscribeToAllFolders="true"'
    else:
        refs = "".join(
            f'<t:DistinguishedFolderId Id="{ref}"/>'
            if ref in ("inbox", "calendar", "contacts", "tasks", "drafts")
            else f'<t:FolderId Id="{ref}"/>'
            for ref in folder_refs
        )
        folders_xml = f"<t:FolderIds>{refs}</t:FolderIds>"
        attr = ""
    body = (
        "<m:Subscribe>"
        f"<m:PullSubscriptionRequest{attr}>"
        f"{folders_xml}{_event_types_xml(event_types)}<t:Timeout>10</t:Timeout>"
        "</m:PullSubscriptionRequest>"
        "</m:Subscribe>"
    )
    response = await ews_client.call(body)
    message = _find(response, "SubscribeResponseMessage")
    assert message is not None
    return message


async def _subscribe_streaming(ews_client: EwsClient, event_types: list[str]) -> Element:
    body = (
        "<m:Subscribe>"
        '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        f"{_event_types_xml(event_types)}"
        "</m:StreamingSubscriptionRequest>"
        "</m:Subscribe>"
    )
    response = await ews_client.call(body)
    message = _find(response, "SubscribeResponseMessage")
    assert message is not None
    return message


async def _get_events(ews_client: EwsClient, subscription_id: str, watermark: str) -> Element:
    body = (
        "<m:GetEvents>"
        f"<m:SubscriptionId>{subscription_id}</m:SubscriptionId>"
        f"<m:Watermark>{watermark}</m:Watermark>"
        "</m:GetEvents>"
    )
    response = await ews_client.call(body)
    message = _find(response, "GetEventsResponseMessage")
    assert message is not None
    return message


# --------------------------------------------------------------------------- #
# Subscribe
# --------------------------------------------------------------------------- #


async def test_subscribe_pull_returns_id_and_watermark(ews: Fixture) -> None:
    factory, client = ews
    message = await _subscribe_pull(
        _client(client), folder_refs=["inbox"], event_types=["NewMailEvent", "CreatedEvent"]
    )
    assert message.get("ResponseClass") == "Success"
    assert _text(message, "ResponseCode") == "NoError"
    assert _find(message, "SubscriptionId") is not None
    assert _text(message, "Watermark")  # pull returns an opaque watermark

    # The subscription is persisted with its folder scope and event mask.
    with session_scope(factory) as session:
        sub = session.scalar(select(NotificationSubscription))
        assert sub is not None
        assert sub.kind == "Pull"
        assert sub.all_folders is False


async def test_subscribe_streaming_returns_id_without_watermark(ews: Fixture) -> None:
    _factory, client = ews
    message = await _subscribe_streaming(_client(client), ["CreatedEvent"])
    assert message.get("ResponseClass") == "Success"
    assert _find(message, "SubscriptionId") is not None
    assert _find(message, "Watermark") is None  # streaming carries no watermark


async def test_subscribe_foreign_mailbox_folder_is_denied(ews: Fixture) -> None:
    """Bob cannot subscribe to a FolderId minted for Alice's mailbox."""
    factory, client = ews
    alice_mbx = _mailbox(factory, "alice@example.com")
    alice_inbox_id = encode_folder_id(alice_mbx.id, _inbox_fid(factory, "alice@example.com"))

    message = await _subscribe_pull(
        _client(client, "bob@example.com"),
        folder_refs=[alice_inbox_id],
        event_types=["NewMailEvent"],
    )
    assert message.get("ResponseClass") == "Error"
    assert _text(message, "ResponseCode") == "ErrorFolderNotFound"


# --------------------------------------------------------------------------- #
# GetEvents — event kinds
# --------------------------------------------------------------------------- #


async def test_get_events_created_and_newmail(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_pull(
        ews_client, folder_refs=["inbox"], event_types=["CreatedEvent", "NewMailEvent"]
    )
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    _deliver(factory, "alice@example.com", "Hello")

    events = await _get_events(ews_client, subscription_id, watermark)
    assert events.get("ResponseClass") == "Success"
    notification = _find(events, "Notification")
    assert notification is not None
    assert _text(notification, "MoreEvents") == "false"

    created = _find_all(notification, "CreatedEvent")
    newmail = _find_all(notification, "NewMailEvent")
    assert len(created) == 1, "a delivered message fires CreatedEvent"
    assert len(newmail) == 1, "a delivered message also fires NewMailEvent"

    # The CreatedEvent carries the item's real ItemId + a ParentFolderId.
    item_id = _find(created[0], "ItemId")
    assert item_id is not None
    decoded = decode_item_id(item_id.get("Id", ""))
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Hello"))
        assert item is not None and decoded[1] == item.mid
    assert _find(created[0], "ParentFolderId") is not None
    assert _find(created[0], "TimeStamp") is not None
    assert _find(created[0], "Watermark") is not None


async def test_get_events_modified(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _client(client)
    _deliver(factory, "alice@example.com", "Editable")
    # Subscribe *after* delivery so the create is already behind the watermark.
    message = await _subscribe_pull(
        ews_client, folder_refs=["inbox"], event_types=["ModifiedEvent"]
    )
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Editable"))
        assert item is not None
        update_item(session, item, is_read=True)

    events = await _get_events(ews_client, subscription_id, watermark)
    notification = _find(events, "Notification")
    assert notification is not None
    modified = _find_all(notification, "ModifiedEvent")
    assert len(modified) == 1
    assert _find(events, "CreatedEvent") is None  # the create is not re-reported


async def test_get_events_deleted(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _client(client)
    _deliver(factory, "alice@example.com", "Doomed")
    message = await _subscribe_pull(ews_client, folder_refs=["inbox"], event_types=["DeletedEvent"])
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    deleted_mid: int
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Doomed"))
        assert item is not None
        deleted_mid = item.mid
        delete_item(session, item)

    events = await _get_events(ews_client, subscription_id, watermark)
    notification = _find(events, "Notification")
    assert notification is not None
    deleted = _find_all(notification, "DeletedEvent")
    assert len(deleted) == 1
    item_id = _find(deleted[0], "ItemId")
    assert item_id is not None
    decoded = decode_item_id(item_id.get("Id", ""))
    assert decoded is not None and decoded[1] == deleted_mid


async def test_get_events_moved(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _client(client)
    _deliver(factory, "alice@example.com", "Traveler")

    mailbox_id = _mailbox(factory, "alice@example.com").id
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        create_folder(session, mailbox_id=mailbox_id, parent_fid=inbox.fid, display_name="Archive")

    message = await _subscribe_pull(ews_client, event_types=["MovedEvent"], all_folders=True)
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Traveler"))
        assert item is not None
        archive = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.display_name == "Archive")
        )
        assert archive is not None
        move_item(session, item, archive)

    events = await _get_events(ews_client, subscription_id, watermark)
    notification = _find(events, "Notification")
    assert notification is not None
    moved = _find_all(notification, "MovedEvent")
    assert len(moved) == 1, "a single logical move is one MovedEvent (not create+delete)"
    assert _find(moved[0], "ItemId") is not None
    assert _find(moved[0], "OldParentFolderId") is not None
    assert _find(moved[0], "ParentFolderId") is not None


async def test_drained_subscription_returns_status_event(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_pull(
        ews_client, folder_refs=["inbox"], event_types=["NewMailEvent", "CreatedEvent"]
    )
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    # No mutations since Subscribe: the notification is a lone StatusEvent.
    events = await _get_events(ews_client, subscription_id, watermark)
    notification = _find(events, "Notification")
    assert notification is not None
    assert _find(notification, "StatusEvent") is not None
    assert _find(notification, "CreatedEvent") is None
    assert _text(notification, "MoreEvents") == "false"


# --------------------------------------------------------------------------- #
# GetEvents — paging
# --------------------------------------------------------------------------- #


async def test_get_events_paging_advances_watermark(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_pull(ews_client, folder_refs=["inbox"], event_types=["CreatedEvent"])
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    _deliver(factory, "alice@example.com", "One", "Two", "Three")
    monkeypatch.setattr(notif_ops, "MAX_EVENTS_PER_GET", 1)

    seen_mids: set[int] = set()
    more = "true"
    guard = 0
    while more == "true" and guard < 10:
        guard += 1
        events = await _get_events(ews_client, subscription_id, watermark)
        notification = _find(events, "Notification")
        assert notification is not None
        more = _text(notification, "MoreEvents")
        created = _find_all(notification, "CreatedEvent")
        for event in created:
            item_id = _find(event, "ItemId")
            assert item_id is not None
            decoded = decode_item_id(item_id.get("Id", ""))
            assert decoded is not None
            seen_mids.add(decoded[1])
            watermark = _text(event, "Watermark")  # resume from the last event

    assert len(seen_mids) == 3, "paging surfaces every event exactly once"


# --------------------------------------------------------------------------- #
# Unsubscribe
# --------------------------------------------------------------------------- #


async def test_unsubscribe_then_get_events_is_error(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_pull(ews_client, folder_refs=["inbox"], event_types=["NewMailEvent"])
    subscription_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")

    unsub = await ews_client.call(
        f"<m:Unsubscribe><m:SubscriptionId>{subscription_id}</m:SubscriptionId></m:Unsubscribe>"
    )
    unsub_message = _find(unsub, "UnsubscribeResponseMessage")
    assert unsub_message is not None and unsub_message.get("ResponseClass") == "Success"
    assert _text(unsub_message, "ResponseCode") == "NoError"

    events = await _get_events(ews_client, subscription_id, watermark)
    assert events.get("ResponseClass") == "Error"
    assert _text(events, "ResponseCode") == "ErrorSubscriptionNotFound"


async def test_get_events_unknown_subscription_is_error(ews: Fixture) -> None:
    _factory, client = ews
    events = await _get_events(_client(client), "does-not-exist", "wm")
    assert events.get("ResponseClass") == "Error"
    assert _text(events, "ResponseCode") == "ErrorSubscriptionNotFound"


# --------------------------------------------------------------------------- #
# GetStreamingEvents (single-shot)
# --------------------------------------------------------------------------- #


async def test_streaming_single_shot_returns_available_events(ews: Fixture) -> None:
    """No usable ConnectionTimeout keeps GetStreamingEvents on the single-shot
    registry path (handle_get_streaming_events) rather than the true chunked
    long-poll transport branch (run_streaming_events) — ConnectionTimeout=0
    is the explicit "don't hold the connection open" request.
    """
    factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_streaming(ews_client, ["CreatedEvent", "NewMailEvent"])
    subscription_id = _text(message, "SubscriptionId")

    _deliver(factory, "alice@example.com", "Streamed")

    body = (
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{subscription_id}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>0</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    response = await ews_client.call(body)
    stream_message = _find(response, "GetStreamingEventsResponseMessage")
    assert stream_message is not None
    assert stream_message.get("ResponseClass") == "Success"
    assert _text(stream_message, "ConnectionStatus") == "OK"

    notification = _find(stream_message, "Notification")
    assert notification is not None
    assert _text(notification, "SubscriptionId") == subscription_id
    assert len(_find_all(notification, "CreatedEvent")) == 1

    # Draining again with nothing new returns OK with no Notifications.
    response2 = await ews_client.call(body)
    stream_message2 = _find(response2, "GetStreamingEventsResponseMessage")
    assert stream_message2 is not None
    assert _text(stream_message2, "ConnectionStatus") == "OK"
    assert _find(stream_message2, "Notification") is None


async def test_streaming_unknown_subscription_is_error(ews: Fixture) -> None:
    """Same single-shot path as above (ConnectionTimeout=0)."""
    _factory, client = ews
    body = (
        "<m:GetStreamingEvents>"
        "<m:SubscriptionIds><t:SubscriptionId>nope</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>0</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    response = await _client(client).call(body)
    stream_message = _find(response, "GetStreamingEventsResponseMessage")
    assert stream_message is not None
    assert stream_message.get("ResponseClass") == "Error"
    assert _text(stream_message, "ResponseCode") == "ErrorSubscriptionNotFound"


# --------------------------------------------------------------------------- #
# GetStreamingEvents (true chunked long-poll — r5d-item-08)
# --------------------------------------------------------------------------- #


def _envelope_docs(payload: bytes) -> list[Element]:
    """Split a concatenated chunked-transfer body into its individual SOAP
    envelope documents and parse each one (proves each dribbled/heartbeat/close
    write() produced its own complete, well-formed envelope — never a batched
    or partial fragment)."""
    text = payload.decode("utf-8")
    parts = [part for part in text.split('<?xml version="1.0" encoding="utf-8"?>') if part.strip()]
    assert parts, "expected at least one SOAP envelope on the wire"
    return [fromstring(part) for part in parts]


async def test_streaming_holds_open_and_dribbles(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GetStreamingEvents request with ConnectionTimeout > 0 opens the true
    chunked long-poll transport branch (run_streaming_events): the connection
    stays open, sends an empty keep-alive envelope while idle, dribbles the new
    event as its own chunk once the mailbox is mutated mid-connection, and
    closes once ConnectionTimeout elapses.
    """
    # ConnectionTimeout is minutes on the wire; shrink the minute-to-seconds
    # multiplier and the poll cadence so this exercises a real hold-open/
    # dribble/heartbeat/close cycle without waiting real wall-clock minutes.
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(notif_ops, "STREAMING_KEEPALIVE_INTERVAL", 0.05)

    factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_streaming(ews_client, ["CreatedEvent", "NewMailEvent"])
    subscription_id = _text(message, "SubscriptionId")

    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    body = (
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{subscription_id}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout>"  # 3 minutes -> 0.3s deadline (patched)
        "</m:GetStreamingEvents>"
    )
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200

    chunks: list[bytes] = []

    async def _read_all() -> None:
        async for chunk in response.content.iter_any():
            chunks.append(chunk)

    reader = asyncio.create_task(_read_all())
    await asyncio.sleep(0.09)  # let a heartbeat cycle land before mutating
    _deliver(factory, "alice@example.com", "Dribbled")
    await asyncio.wait_for(reader, timeout=10.0)  # ends when the server write_eof()s

    docs = _envelope_docs(b"".join(chunks))
    assert len(docs) >= 2, "the connection dribbled more than a single chunk"

    messages: list[Element] = []
    for doc in docs:
        message = _find(doc, "GetStreamingEventsResponseMessage")
        assert message is not None
        assert message.get("ResponseClass") == "Success"
        # Every chunk carries the R1339 ServerVersionInfo guard, same as any
        # buffered response — the streaming branch reuses build_response_envelope.
        assert _find(doc, "ServerVersionInfo") is not None
        messages.append(message)

    # An idle stream's keep-alive is an empty ConnectionStatus OK envelope -- no
    # Notifications, no StatusEvent (that is a pull construct; it was written every cycle before).
    keepalives = [
        doc
        for doc in docs[:-1]
        if _find(doc, "Notifications") is None and _find(doc, "ErrorSubscriptionIds") is None
    ]
    assert keepalives, "expected at least one keep-alive chunk"
    assert all(_find(doc, "StatusEvent") is None for doc in docs)

    dribbled = [doc for doc in docs if _find(doc, "CreatedEvent") is not None]
    assert dribbled, "expected the mid-connection mutation dribbled as its own chunk"
    notification = _find(dribbled[0], "Notification")
    assert notification is not None
    assert _text(notification, "SubscriptionId") == subscription_id
    assert len(_find_all(notification, "NewMailEvent")) == 1

    # The intermediate heartbeat/dribble chunks keep the connection open, so
    # they still report ConnectionStatus OK.
    for message in messages[:-1]:
        assert _text(message, "ConnectionStatus") == "OK"

    # The final chunk closes the connection: per [MS-OXWSNTF] the closing
    # response MUST carry ConnectionStatus Closed (not OK) so a streaming
    # client can distinguish this orderly ConnectionTimeout close from an
    # exceptional disconnect (fix #15).
    last_message = messages[-1]
    assert last_message is not None
    assert _text(last_message, "ConnectionStatus") == "Closed"
    assert _find(docs[-1], "Notification") is None


async def test_streaming_reset_on_write_ends_quietly(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A client that drops the streaming (GetStreamingEvents) connection mid-poll
    makes ``resp.write()`` raise ``ConnectionResetError`` (aiohttp's
    ``ClientConnectionResetError`` on a real disconnect is a subclass of the
    builtin). Before the fix this propagated out of run_streaming_events, was
    caught by aiohttp's generic request-handler dispatch, and logged as an
    "Error handling request" traceback on the ``aiohttp.server`` logger — the
    exact noisy false-alarm this fix silences. Assert no such record lands and
    the handler still answers with a clean 200.
    """
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.01)

    async def _reset_write(self: web.StreamResponse, data: bytes) -> None:
        raise ConnectionResetError("Cannot write to closing transport")

    monkeypatch.setattr(web.StreamResponse, "write", _reset_write)

    factory, client = ews
    ews_client = _client(client)
    message = await _subscribe_streaming(ews_client, ["CreatedEvent"])
    subscription_id = _text(message, "SubscriptionId")

    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    body = (
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{subscription_id}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    with caplog.at_level(logging.ERROR, logger="aiohttp.server"):
        response = await client.post(
            EWS_PATH,
            data=build_request_envelope(body).encode("utf-8"),
            headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
        )
        assert response.status == 200
        await response.read()

    assert "Error handling request" not in caplog.text


# --------------------------------------------------------------------------- #
# Subscription pruning
# --------------------------------------------------------------------------- #


def _subscription_row(
    factory: sessionmaker[Session], subscription_id: str
) -> tuple[datetime | None, int | None] | None:
    """(last_activity_at, timeout_minutes) of a subscription, or None when it is gone."""
    with session_scope(factory) as session:
        sub = session.scalar(
            select(NotificationSubscription).where(
                NotificationSubscription.subscription_id == subscription_id
            )
        )
        return None if sub is None else (sub.last_activity_at, sub.timeout_minutes)


def _backdate(
    factory: sessionmaker[Session], subscription_id: str, *, minutes: float | None
) -> None:
    """Pretend the subscription was last used ``minutes`` ago (None = never stamped)."""
    with session_scope(factory) as session:
        session.execute(
            update(NotificationSubscription)
            .where(NotificationSubscription.subscription_id == subscription_id)
            .values(
                last_activity_at=None
                if minutes is None
                else datetime.now(UTC) - timedelta(minutes=minutes),
                created_at=datetime.now(UTC) - timedelta(minutes=minutes or 100000),
            )
        )


def _add_subscription(
    factory: sessionmaker[Session],
    subscription_id: str,
    *,
    kind: str,
    idle_minutes: float | None,
    timeout_minutes: int | None = None,
) -> None:
    mailbox_id = _mailbox(factory, "alice@example.com").id
    with session_scope(factory) as session:
        session.add(
            NotificationSubscription(
                mailbox_id=mailbox_id,
                subscription_id=subscription_id,
                kind=kind,
                all_folders=True,
                timeout_minutes=timeout_minutes,
            )
        )
    _backdate(factory, subscription_id, minutes=idle_minutes)


async def test_subscribe_records_pull_timeout_and_activity(ews: Fixture) -> None:
    """[MS-OXWSNTIF] §3.1.4.3.3.5: Subscribe keeps the Pull ``Timeout`` (clamped to
    the §3.1.4.3.4.2 range 1..1440) and stamps the subscription as just used."""
    factory, client = ews
    ews_client = _client(client)
    before = datetime.now(UTC) - timedelta(seconds=2)
    message = await _subscribe_pull(ews_client, event_types=["CreatedEvent"])
    sub_id = _text(message, "SubscriptionId")
    row = _subscription_row(factory, sub_id)
    assert row is not None
    last_activity, timeout = row
    assert timeout == 10  # the helper requests <t:Timeout>10</t:Timeout>
    assert last_activity is not None and last_activity >= before

    async def _subscribe_with(timeout_xml: str) -> str:
        body = (
            '<m:Subscribe><m:PullSubscriptionRequest SubscribeToAllFolders="true">'
            f"{_event_types_xml(['CreatedEvent'])}{timeout_xml}"
            "</m:PullSubscriptionRequest></m:Subscribe>"
        )
        response = await ews_client.call(body)
        sub = _find(response, "SubscribeResponseMessage")
        assert sub is not None
        return _text(sub, "SubscriptionId")

    cases = {
        "<t:Timeout>0</t:Timeout>": 1,
        "<t:Timeout>99999</t:Timeout>": 1440,
        "<t:Timeout>45</t:Timeout>": 45,
        "<t:Timeout>soon</t:Timeout>": None,
        "": None,
    }
    for timeout_xml, expected in cases.items():
        row = _subscription_row(factory, await _subscribe_with(timeout_xml))
        assert row is not None and row[1] == expected, timeout_xml

    streaming_id = _text(await _subscribe_streaming(ews_client, ["CreatedEvent"]), "SubscriptionId")
    streaming_row = _subscription_row(factory, streaming_id)
    assert streaming_row is not None and streaming_row[1] is None  # Streaming has no Timeout


def test_prune_subscriptions_applies_each_kinds_idle_limit(
    tmp_path: Path,
) -> None:
    """Pull: idle past its ``Timeout`` (schema max 1440 when none was stored).
    Streaming: idle past 30 minutes unless a connection is open. Never-stamped rows
    age from ``created_at``."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'prune.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")

    cases = {
        # id: (kind, idle minutes, stored Timeout, pruned?)
        "pull-10-idle-11": ("Pull", 11, 10, True),
        "pull-10-idle-9": ("Pull", 9, 10, False),
        "pull-none-idle-23h": ("Pull", 23 * 60, None, False),
        "pull-none-idle-25h": ("Pull", 25 * 60, None, True),
        "stream-idle-31": ("Streaming", 31, None, True),
        "stream-idle-29": ("Streaming", 29, None, False),
        "stream-open-idle-99": ("Streaming", 99, None, False),
        "pull-unstamped-old": ("Pull", None, 5, True),
    }
    for sid, (kind, idle, timeout, _pruned) in cases.items():
        _add_subscription(factory, sid, kind=kind, idle_minutes=idle, timeout_minutes=timeout)

    with session_scope(factory) as session:
        removed = notif_ops.prune_subscriptions(session, open_streaming_ids={"stream-open-idle-99"})
    expected = {sid for sid, (*_, pruned) in cases.items() if pruned}
    assert removed == len(expected)
    for sid in cases:
        assert (_subscription_row(factory, sid) is None) == (sid in expected), sid


async def test_get_events_keeps_a_polled_subscription_alive(ews: Fixture) -> None:
    """GetEvents counts as the client using the subscription: an idle-looking pull
    subscription that is polled gets a fresh ``last_activity_at`` and is not pruned."""
    factory, client = ews
    message = await _subscribe_pull(_client(client), event_types=["CreatedEvent"])
    sub_id = _text(message, "SubscriptionId")
    watermark = _text(message, "Watermark")
    _backdate(factory, sub_id, minutes=9)  # Timeout is 10: about to expire

    await _get_events(_client(client), sub_id, watermark)

    row = _subscription_row(factory, sub_id)
    assert row is not None and row[0] is not None
    assert row[0] > datetime.now(UTC) - timedelta(minutes=1)
    assert await asyncio.to_thread(notif_ops.prune_subscriptions_once, factory) == 0
    assert _subscription_row(factory, sub_id) is not None


async def test_subscribe_prunes_idle_subscriptions_and_pruned_id_is_not_found(
    ews: Fixture,
) -> None:
    """Subscribe prunes opportunistically; the pruned id then answers the ordinary
    ErrorSubscriptionNotFound (GetEvents and Unsubscribe), the survivor is untouched."""
    factory, client = ews
    ews_client = _client(client)
    stale = await _subscribe_pull(ews_client, event_types=["CreatedEvent"])
    stale_id, stale_wm = _text(stale, "SubscriptionId"), _text(stale, "Watermark")
    fresh = await _subscribe_pull(ews_client, event_types=["CreatedEvent"])
    fresh_id = _text(fresh, "SubscriptionId")
    _backdate(factory, stale_id, minutes=11)  # past its 10-minute Timeout
    _backdate(factory, fresh_id, minutes=1)

    newest = await _subscribe_pull(ews_client, event_types=["CreatedEvent"])
    assert newest.get("ResponseClass") == "Success"

    assert _subscription_row(factory, stale_id) is None
    assert _subscription_row(factory, fresh_id) is not None
    events = await _get_events(ews_client, stale_id, stale_wm)
    assert events.get("ResponseClass") == "Error"
    assert _text(events, "ResponseCode") == "ErrorSubscriptionNotFound"
    unsub = await ews_client.call(
        f"<m:Unsubscribe><m:SubscriptionId>{stale_id}</m:SubscriptionId></m:Unsubscribe>"
    )
    unsub_message = _find(unsub, "UnsubscribeResponseMessage")
    assert unsub_message is not None
    assert _text(unsub_message, "ResponseCode") == "ErrorSubscriptionNotFound"


async def test_open_streaming_connection_is_never_pruned(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streaming subscription with an open connection survives the pruner even when
    its row looks long idle; connect stamps it, disconnect restarts the idle clock and
    releases it, after which it ages out like any other."""
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.5)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.03)
    factory, client = ews
    ews_client = _client(client)
    sub_id = _text(await _subscribe_streaming(ews_client, ["CreatedEvent"]), "SubscriptionId")
    _backdate(factory, sub_id, minutes=40)

    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    body = (
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{sub_id}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>3</m:ConnectionTimeout>"  # 1.5 s (patched)
        "</m:GetStreamingEvents>"
    )
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200  # headers received: the connection is open
    assert sub_id in notif_ops.open_streaming_subscription_ids()
    row = _subscription_row(factory, sub_id)
    assert row is not None and row[0] is not None
    assert row[0] > datetime.now(UTC) - timedelta(minutes=1)  # connect stamped it

    _backdate(factory, sub_id, minutes=40)  # looks idle again, but a connection is open
    assert await asyncio.to_thread(notif_ops.prune_subscriptions_once, factory) == 0
    assert _subscription_row(factory, sub_id) is not None

    await response.read()  # runs to the server's close chunk
    for _ in range(200):
        if sub_id not in notif_ops.open_streaming_subscription_ids():
            break
        await asyncio.sleep(0.02)
    assert sub_id not in notif_ops.open_streaming_subscription_ids()
    row = _subscription_row(factory, sub_id)
    assert row is not None and row[0] is not None
    assert row[0] > datetime.now(UTC) - timedelta(minutes=1)  # disconnect restarted the clock
    assert await asyncio.to_thread(notif_ops.prune_subscriptions_once, factory) == 0

    _backdate(factory, sub_id, minutes=31)
    assert await asyncio.to_thread(notif_ops.prune_subscriptions_once, factory) == 1
    assert _subscription_row(factory, sub_id) is None


async def test_subscription_prune_loop_sweeps_and_survives_a_failed_sweep(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The periodic task sweeps at startup and every interval, and a sweep that raises
    is logged and retried rather than ending the task."""
    factory, _client_ = ews
    _add_subscription(factory, "loop-idle", kind="Pull", idle_minutes=2000, timeout_minutes=10)

    real = notif_ops.prune_subscriptions_once
    calls: list[int] = []

    def flaky(f: sessionmaker[Session]) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(f)

    monkeypatch.setattr(notif_ops, "prune_subscriptions_once", flaky)
    task = asyncio.create_task(notif_ops.subscription_prune_loop(factory, interval=0.02))
    try:
        for _ in range(200):
            if _subscription_row(factory, "loop-idle") is None:
                break
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(calls) >= 2
    assert _subscription_row(factory, "loop-idle") is None
