"""EWS notification responses match Microsoft's XSDs, and their ids carry ChangeKeys (m4a-01).

The 2026-10-13 live round showed macOS 27's ExchangeSync (the Calendar / Reminders half of
``AppleExchangeWebServices``) holding a streaming subscription, receiving our ``CreatedEvent`` for
a new invite, and never acting on it. Our chunks failed Microsoft's own schema: the streaming
``m:Notifications`` array holds ``t:Notification`` (``NonEmptyArrayOfNotificationsType`` is a
*types*-namespace type) while we wrote ``m:Notification``, and ``ParentFolderId`` carried no
``ChangeKey`` although every other EWS id does. This module pins the corrected shapes:

* every notification-bearing response -- pull ``GetEvents``, single-shot and chunked
  ``GetStreamingEvents``, status-only and event-bearing, error -- validates against the vendored
  [MS-OXWSNTIF] schemas with ZERO violations (asserted directly, not through the suppressible
  known-violations hook, which no longer lists any streaming entry);
* a namespace-strict reader (ElementTree with explicit namespaces, i.e. a client that does not
  match on local names) finds ``m:Notifications/t:Notification`` for streaming and
  ``m:Notification`` for pull -- the two places the schema declares the element differently;
* ``ItemId`` / ``FolderId`` / ``ParentFolderId`` / ``Old*Id`` carry a ``ChangeKey`` equal to what
  GetItem / GetFolder return for the same object at that moment.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import schema_validation as sv
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import (
    build_request_envelope,
    build_response_envelope,
    operation_response,
    response_message,
)
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    delete_folder,
    delete_item,
    init_schema,
    move_item,
    session_scope,
    update_folder,
    update_item,
)
from pyexchangeserver.store.notifications import EventKind, MailboxEvent
from schemas.known_violations import KNOWN_VIOLATIONS

NS_S = "http://schemas.xmlsoap.org/soap/envelope/"
NS_M = "http://schemas.microsoft.com/exchange/services/2006/messages"
NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"
NS = {"s": NS_S, "m": NS_M, "t": NS_T}

ALL_EVENTS = ["CreatedEvent", "DeletedEvent", "ModifiedEvent", "MovedEvent", "NewMailEvent"]
ALICE = "alice@example.com"

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ntif-schema.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw")


def _mailbox_id(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        return mailbox.id


def _folder(factory: sessionmaker[Session], role: SpecialFolder) -> Folder:
    with session_scope(factory) as session:
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == _mailbox_id(factory), Folder.special_role == role.value
            )
        )
        assert folder is not None
        session.expunge(folder)
        return folder


def _deliver(factory: sessionmaker[Session], subject: str) -> None:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content("body")
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, _mailbox_id(factory))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())


def _item(factory: sessionmaker[Session], subject: str) -> Item:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        session.expunge(item)
        return item


async def _post_raw(client: TestClient, body: str) -> bytes:
    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200
    return await response.read()


def _event_types(names: list[str]) -> str:
    return (
        "<t:EventTypes>"
        + "".join(f"<t:EventType>{n}</t:EventType>" for n in names)
        + "</t:EventTypes>"
    )


async def _subscribe(client: TestClient, kind: str) -> tuple[str, str | None]:
    """Subscribe (Pull | Streaming) to every folder and every event type; (id, pull watermark)."""
    extra = "<t:Timeout>10</t:Timeout>" if kind == "Pull" else ""
    message = await _ews(client).call(
        f'<m:Subscribe><m:{kind}SubscriptionRequest SubscribeToAllFolders="true">'
        f"{_event_types(ALL_EVENTS)}{extra}"
        f"</m:{kind}SubscriptionRequest></m:Subscribe>"
    )
    sid = message.findtext(f".//{{{NS_M}}}SubscriptionId")
    assert sid
    return sid, message.findtext(f".//{{{NS_M}}}Watermark")


class Feeds:
    """Three subscriptions opened at the same moment -- pull, streaming for the single-shot
    drain, streaming for the chunked long-poll -- so a mutation made afterwards is reported (as
    the identical events) on all three. (A streaming drain advances its subscription's stored
    watermark, hence one subscription per streaming read.)"""

    def __init__(self, client: TestClient, pull: tuple[str, str], single: str, chunked: str):
        self.client = client
        self.pull_id, self.pull_watermark = pull
        self.stream_id = single
        self.chunked_id = chunked

    @classmethod
    async def open(cls, client: TestClient) -> Feeds:
        pull_id, watermark = await _subscribe(client, "Pull")
        assert watermark is not None
        single_id, _ = await _subscribe(client, "Streaming")
        chunked_id, _ = await _subscribe(client, "Streaming")
        return cls(client, (pull_id, watermark), single_id, chunked_id)

    async def pull(self) -> bytes:
        return await _post_raw(
            self.client,
            "<m:GetEvents>"
            f"<m:SubscriptionId>{self.pull_id}</m:SubscriptionId>"
            f"<m:Watermark>{self.pull_watermark}</m:Watermark></m:GetEvents>",
        )

    async def stream_single_shot(self) -> bytes:
        return await _post_raw(
            self.client,
            "<m:GetStreamingEvents><m:SubscriptionIds>"
            f"<t:SubscriptionId>{self.stream_id}</t:SubscriptionId></m:SubscriptionIds>"
            "<m:ConnectionTimeout>0</m:ConnectionTimeout></m:GetStreamingEvents>",
        )

    async def stream_chunks(self, monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
        """The chunked long-poll, run to its Closed chunk; one complete envelope per entry."""
        monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
        monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)
        payload = await asyncio.wait_for(
            _post_raw(
                self.client,
                "<m:GetStreamingEvents><m:SubscriptionIds>"
                f"<t:SubscriptionId>{self.chunked_id}</t:SubscriptionId></m:SubscriptionIds>"
                "<m:ConnectionTimeout>2</m:ConnectionTimeout></m:GetStreamingEvents>",
            ),
            timeout=15,
        )
        return _split_envelopes(payload)


def _split_envelopes(payload: bytes) -> list[bytes]:
    marker = '<?xml version="1.0" encoding="utf-8"?>'
    parts = [p for p in payload.decode("utf-8").split(marker) if p.strip()]
    assert parts, "expected at least one SOAP envelope"
    return [(marker + part).encode("utf-8") for part in parts]


def _assert_schema_valid(*payloads: bytes) -> None:
    for payload in payloads:
        assert sv.validate_ews(payload) == [], payload.decode("utf-8")


def _strict_pull_notification(payload: bytes) -> Element:
    """The ``m:Notification`` of a GetEvents response, found with explicit namespaces only."""
    root = fromstring(payload)
    path = "s:Body/m:GetEventsResponse/m:ResponseMessages/m:GetEventsResponseMessage/m:Notification"
    found = root.findall(path, NS)
    assert len(found) == 1, "GetEvents carries exactly one m:Notification"
    return found[0]


def _strict_stream_notifications(payload: bytes) -> list[Element]:
    """The ``t:Notification`` elements of a streaming chunk, found with explicit namespaces only."""
    root = fromstring(payload)
    message = root.find(
        "s:Body/m:GetStreamingEventsResponse/m:ResponseMessages/m:GetStreamingEventsResponseMessage",
        NS,
    )
    assert message is not None
    assert message.findall("m:Notifications/m:Notification", NS) == [], (
        "the streaming array holds t:Notification, not m:Notification"
    )
    return message.findall("m:Notifications/t:Notification", NS)


def _events(notification: Element, name: str) -> list[Element]:
    return notification.findall(f"t:{name}", NS)


def _change_key(event: Element, tag: str) -> str:
    node = event.find(f"t:{tag}", NS)
    assert node is not None, f"<t:{tag}> missing from <{event.tag}>"
    key = node.get("ChangeKey")
    assert key, f"<t:{tag}> has no ChangeKey"
    return key


async def _folder_key(client: TestClient, folder_ref: str) -> str:
    (message,) = await _ews(client).get_folder(folder_ref, shape="IdOnly")
    node = message.find(f".//{{{NS_T}}}FolderId")
    assert node is not None and node.get("ChangeKey")
    return node.get("ChangeKey", "")


async def _item_key(client: TestClient, item_id: str) -> str:
    (message,) = await _ews(client).get_item(item_id, shape="IdOnly")
    node = message.find(f".//{{{NS_T}}}ItemId")
    assert node is not None and node.get("ChangeKey")
    return node.get("ChangeKey", "")


# --------------------------------------------------------------------------- #
# The known-violations entry is gone, and the strict shapes are right
# --------------------------------------------------------------------------- #


def test_no_streaming_notification_entry_is_left_in_known_violations() -> None:
    """The m:Notification debt is paid, so nothing may suppress a streaming violation again."""
    assert [
        k for k in KNOWN_VIOLATIONS if "Streaming" in k.context or "Notification" in k.path
    ] == []


async def test_status_only_responses_validate_and_parse_strictly(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory, client = ews
    feeds = await Feeds.open(client)
    # An idle stream is kept alive by empty envelopes (ConnectionStatus OK, no
    # Notifications), as Exchange does -- not by a StatusEvent notification every cycle. Shrink the
    # keep-alive interval so the short test connection sees several.
    monkeypatch.setattr(notif_ops, "STREAMING_KEEPALIVE_INTERVAL", 0.05)

    pull = await feeds.pull()
    single = await feeds.stream_single_shot()
    chunks = await feeds.stream_chunks(monkeypatch)
    _assert_schema_valid(pull, single, *chunks)

    # Pull: m:Notification with the NotificationType children in t:, a lone StatusEvent.
    notification = _strict_pull_notification(pull)
    assert notification.findtext("t:SubscriptionId", namespaces=NS) == feeds.pull_id
    assert notification.findtext("t:MoreEvents", namespaces=NS) == "false"
    assert len(_events(notification, "StatusEvent")) == 1

    # Single-shot streaming with nothing pending: no Notifications at all, ConnectionStatus OK.
    assert _strict_stream_notifications(single) == []

    # Chunked streaming: the opening envelope and the keep-alives carry no Notifications (and so
    # no StatusEvent), then the Closed chunk.
    assert len(chunks) >= 3, "the opening envelope, at least one keep-alive, and the Closed chunk"
    for chunk in chunks:
        assert _strict_stream_notifications(chunk) == []
        assert fromstring(chunk).find(".//t:StatusEvent", NS) is None
    statuses = [
        fromstring(chunk).findtext(".//m:ConnectionStatus", namespaces=NS) for chunk in chunks
    ]
    assert statuses[:-1] == ["OK"] * (len(chunks) - 1)
    assert statuses[-1] == "Closed"


async def test_new_mail_validates_strictly_on_pull_and_streaming(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    feeds = await Feeds.open(client)
    _deliver(factory, "Strict")

    pull, streamed = await _both_feeds(feeds, monkeypatch)
    assert len(streamed) == 2, "the single-shot drain and the first chunk of the long-poll"
    for notification in (pull, *streamed):
        assert len(_events(notification, "CreatedEvent")) == 1
        assert len(_events(notification, "NewMailEvent")) == 1
        for name in ("CreatedEvent", "NewMailEvent"):
            # Required sequence: Watermark, TimeStamp, ItemId, ParentFolderId.
            assert [child.tag.rsplit("}", 1)[-1] for child in _events(notification, name)[0]] == [
                "Watermark",
                "TimeStamp",
                "ItemId",
                "ParentFolderId",
            ]


# --------------------------------------------------------------------------- #
# Every event kind, item and folder, on pull and streaming
# --------------------------------------------------------------------------- #


async def _both_feeds(
    feeds: Feeds, monkeypatch: pytest.MonkeyPatch
) -> tuple[Element, list[Element]]:
    """Validate, then strictly parse, what ``feeds`` reports.

    Returns the pull ``m:Notification`` and the streaming ``t:Notification`` elements that carry
    events: the single-shot drain's, then the long-poll's first event-bearing chunk's.
    """
    pull = await feeds.pull()
    single = await feeds.stream_single_shot()
    chunks = await feeds.stream_chunks(monkeypatch)
    _assert_schema_valid(pull, single, *chunks)
    streamed = _strict_stream_notifications(single)
    assert len(streamed) == 1
    for chunk in chunks:
        carrying = [
            n for n in _strict_stream_notifications(chunk) if n.find("t:StatusEvent", NS) is None
        ]
        if carrying:
            streamed.extend(carrying)
            break
    assert len(streamed) == 2, "the long-poll delivered the events in one of its chunks"
    return _strict_pull_notification(pull), streamed


async def test_item_modified_event(ews: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    factory, client = ews
    _deliver(factory, "Editable")
    feeds = await Feeds.open(client)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Editable"))
        assert item is not None
        update_item(session, item, is_read=True)

    pull, streamed = await _both_feeds(feeds, monkeypatch)
    inbox_id = encode_folder_id(_mailbox_id(factory), _folder(factory, SpecialFolder.INBOX).fid)
    item_id = encode_item_id(_mailbox_id(factory), _item(factory, "Editable").mid)
    for notification in (pull, *streamed):
        (modified,) = _events(notification, "ModifiedEvent")
        assert _events(notification, "CreatedEvent") == []
        assert _change_key(modified, "ItemId") == await _item_key(client, item_id)
        assert _change_key(modified, "ParentFolderId") == await _folder_key(client, inbox_id)


async def test_item_deleted_event(ews: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    factory, client = ews
    _deliver(factory, "Doomed")
    feeds = await Feeds.open(client)
    item = _item(factory, "Doomed")
    with session_scope(factory) as session:
        live = session.get(Item, item.id)
        assert live is not None
        delete_item(session, live)

    pull, streamed = await _both_feeds(feeds, monkeypatch)
    mailbox_id = _mailbox_id(factory)
    inbox_id = encode_folder_id(mailbox_id, _folder(factory, SpecialFolder.INBOX).fid)
    for notification in (pull, *streamed):
        (deleted,) = _events(notification, "DeletedEvent")
        node = deleted.find("t:ItemId", NS)
        assert node is not None and node.get("Id") == encode_item_id(mailbox_id, item.mid)
        # The item is gone, so its ChangeKey is the tombstone's (the object's last change)...
        assert node.get("ChangeKey", "").startswith("CK")
        # ... and the parent folder still exists, so its key is exactly GetFolder's.
        assert _change_key(deleted, "ParentFolderId") == await _folder_key(client, inbox_id)


async def test_item_moved_event(ews: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    factory, client = ews
    _deliver(factory, "Traveler")
    mailbox_id = _mailbox_id(factory)
    inbox = _folder(factory, SpecialFolder.INBOX)
    with session_scope(factory) as session:
        archive = create_folder(
            session, mailbox_id=mailbox_id, parent_fid=inbox.fid, display_name="Archive"
        )
        archive_fid = archive.fid
    feeds = await Feeds.open(client)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Traveler"))
        archive = session.scalar(select(Folder).where(Folder.fid == archive_fid))
        assert item is not None and archive is not None
        move_item(session, item, archive)

    pull, streamed = await _both_feeds(feeds, monkeypatch)
    item_id = encode_item_id(mailbox_id, _item(factory, "Traveler").mid)
    inbox_id = encode_folder_id(mailbox_id, inbox.fid)
    archive_id = encode_folder_id(mailbox_id, archive_fid)
    for notification in (pull, *streamed):
        (moved,) = _events(notification, "MovedEvent")
        assert [child.tag.rsplit("}", 1)[-1] for child in moved] == [
            "Watermark",
            "TimeStamp",
            "ItemId",
            "ParentFolderId",
            "OldItemId",
            "OldParentFolderId",
        ]
        assert _change_key(moved, "ItemId") == await _item_key(client, item_id)
        assert _change_key(moved, "ParentFolderId") == await _folder_key(client, archive_id)
        assert _change_key(moved, "OldParentFolderId") == await _folder_key(client, inbox_id)
        # The store keeps one mid across a move, so the old id is the same item and shares
        # the move's change number (there is no pre-move version to stamp it with).
        old_item = moved.find("t:OldItemId", NS)
        assert old_item is not None and old_item.get("Id") == item_id
        assert _change_key(moved, "OldItemId") == _change_key(moved, "ItemId")


async def test_folder_created_modified_deleted_events(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    mailbox_id = _mailbox_id(factory)
    inbox = _folder(factory, SpecialFolder.INBOX)
    inbox_id = encode_folder_id(mailbox_id, inbox.fid)

    # Created.
    feeds = await Feeds.open(client)
    with session_scope(factory) as session:
        folder = create_folder(
            session, mailbox_id=mailbox_id, parent_fid=inbox.fid, display_name="Projects"
        )
        fid = folder.fid
    folder_id = encode_folder_id(mailbox_id, fid)
    pull, streamed = await _both_feeds(feeds, monkeypatch)
    for notification in (pull, *streamed):
        (created,) = _events(notification, "CreatedEvent")
        node = created.find("t:FolderId", NS)
        assert node is not None and node.get("Id") == folder_id
        assert created.find("t:ItemId", NS) is None
        assert _change_key(created, "FolderId") == await _folder_key(client, folder_id)
        assert _change_key(created, "ParentFolderId") == await _folder_key(client, inbox_id)
        assert _events(notification, "NewMailEvent") == [], "a folder is not new mail"

    # Modified (a rename bumps its change number).
    feeds = await Feeds.open(client)
    with session_scope(factory) as session:
        live = session.scalar(select(Folder).where(Folder.fid == fid))
        assert live is not None
        update_folder(session, live, display_name="Projects 2")
    pull, streamed = await _both_feeds(feeds, monkeypatch)
    for notification in (pull, *streamed):
        (modified,) = _events(notification, "ModifiedEvent")
        assert _change_key(modified, "FolderId") == await _folder_key(client, folder_id)
        assert _change_key(modified, "ParentFolderId") == await _folder_key(client, inbox_id)

    # Deleted: the folder is gone; the tombstone records no parent, so the schema-required
    # ParentFolderId names the IPM root with its real, current ChangeKey.
    feeds = await Feeds.open(client)
    with session_scope(factory) as session:
        live = session.scalar(select(Folder).where(Folder.fid == fid))
        assert live is not None
        delete_folder(session, live)
    pull, streamed = await _both_feeds(feeds, monkeypatch)
    root = _folder(factory, SpecialFolder.ROOT)
    root_id = encode_folder_id(mailbox_id, root.fid)
    for notification in (pull, *streamed):
        (deleted,) = _events(notification, "DeletedEvent")
        node = deleted.find("t:FolderId", NS)
        assert node is not None and node.get("Id") == folder_id
        assert node.get("ChangeKey", "").startswith("CK")
        parent = deleted.find("t:ParentFolderId", NS)
        assert parent is not None and parent.get("Id") == root_id
        assert _change_key(deleted, "ParentFolderId") == await _folder_key(client, root_id)


async def test_paged_pull_notification_validates(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MoreEvents=true with PreviousWatermark validates (and parses strictly)."""
    factory, client = ews
    feeds = await Feeds.open(client)
    _deliver(factory, "One")
    _deliver(factory, "Two")
    monkeypatch.setattr(notif_ops, "MAX_EVENTS_PER_GET", 1)  # one change per page
    pull = await feeds.pull()
    _assert_schema_valid(pull)
    notification = _strict_pull_notification(pull)
    assert notification.findtext("t:MoreEvents", namespaces=NS) == "true"
    assert notification.findtext("t:PreviousWatermark", namespaces=NS) == feeds.pull_watermark


# --------------------------------------------------------------------------- #
# Errors: ErrorSubscriptionIds
# --------------------------------------------------------------------------- #


async def test_unknown_subscription_reports_error_subscription_ids(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory, client = ews
    live_id, _ = await _subscribe(client, "Streaming")
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.02)

    def request(timeout: int) -> str:
        return (
            "<m:GetStreamingEvents><m:SubscriptionIds>"
            f"<t:SubscriptionId>{live_id}</t:SubscriptionId>"
            "<t:SubscriptionId>gone&lt;1</t:SubscriptionId>"
            "<t:SubscriptionId>gone2</t:SubscriptionId>"
            f"</m:SubscriptionIds><m:ConnectionTimeout>{timeout}</m:ConnectionTimeout>"
            "</m:GetStreamingEvents>"
        )

    single = await _post_raw(client, request(0))
    chunked = _split_envelopes(await asyncio.wait_for(_post_raw(client, request(2)), timeout=15))
    _assert_schema_valid(single, *chunked)

    for payload in (single, chunked[0]):
        message = fromstring(payload).find(
            "s:Body/m:GetStreamingEventsResponse/m:ResponseMessages/"
            "m:GetStreamingEventsResponseMessage",
            NS,
        )
        assert message is not None and message.get("ResponseClass") == "Error"
        assert message.findtext("m:ResponseCode", namespaces=NS) == "ErrorSubscriptionNotFound"
        ids = [e.text for e in message.findall("m:ErrorSubscriptionIds/t:SubscriptionId", NS)]
        assert ids == ["gone<1", "gone2"], "every invalid id is listed, the live one is not"
        assert message.find("m:Notifications", NS) is None


async def test_unknown_pull_subscription_error_validates(ews: Fixture) -> None:
    _factory, client = ews
    payload = await _post_raw(
        client,
        "<m:GetEvents><m:SubscriptionId>nope</m:SubscriptionId><m:Watermark>wm</m:Watermark></m:GetEvents>",
    )
    _assert_schema_valid(payload)


# --------------------------------------------------------------------------- #
# Shapes the store never derives today, built directly
# --------------------------------------------------------------------------- #


def test_folder_move_event_shape_validates() -> None:
    """MovedEvent for a *folder* uses OldFolderId, not OldItemId (the store reports folder
    moves as Modified today, but the renderer must not emit an invalid id kind if that changes)."""
    stamps = notif_ops._Stamps(change_numbers={11: 40, 12: 41, 5: 7}, root_fid=5)
    event = MailboxEvent(
        EventKind.MOVED,
        change_number=42,
        is_folder=True,
        object_id=13,
        parent_fid=12,
        old_parent_fid=11,
    )
    events = notif_ops._event_xml(1, "epoch", event, {"MovedEvent"}, stamps)
    assert len(events) == 1
    assert "<t:OldFolderId " in events[0] and "<t:OldItemId" not in events[0]
    notification = notif_ops._notification_xml(
        "m:Notification", "sub1", events, previous_watermark="wm", more_events=False
    )
    envelope = build_response_envelope(
        operation_response(
            "GetEvents", [response_message("GetEvents", "Success", "NoError", notification)]
        )
    )
    assert sv.validate_ews(envelope) == []
    moved = _strict_pull_notification(envelope.encode("utf-8")).find("t:MovedEvent", NS)
    assert moved is not None
    assert _change_key(moved, "OldFolderId") == "CK42"
    assert _change_key(moved, "ParentFolderId") == "CK41"
    assert _change_key(moved, "OldParentFolderId") == "CK40"


def test_event_for_a_vanished_parent_omits_only_that_change_key() -> None:
    """A tombstone whose folder was deleted since has no current ChangeKey to report."""
    event = MailboxEvent(
        EventKind.DELETED, change_number=9, is_folder=False, object_id=3, parent_fid=77
    )
    (xml,) = notif_ops._event_xml(1, "epoch", event, {"DeletedEvent"}, notif_ops._Stamps())
    assert '<t:ItemId Id="' in xml and 'ChangeKey="CK9"' in xml
    parent = xml[xml.index("<t:ParentFolderId") :]
    assert parent.startswith("<t:ParentFolderId Id=") and "ChangeKey" not in parent.split("/>")[0]
