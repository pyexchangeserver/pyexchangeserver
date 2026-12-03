"""A send's wire copy and its Sent copy carry the SAME Date + Message-ID.

``smtp.submission._prepare_for_transmission`` stamps a missing Date/Message-ID, but
only on the WIRE copy ``submit()`` builds. EWS CreateItem ``SendAndSaveCopy`` also
files a Sent copy by ``deliver()``-ing the raw bytes itself (it needs the saved
item's ItemId), so for a message lacking those headers -- every structured
t:Message, and any client MIME without a Message-ID -- the recipients received a
freshly minted id while the Sent copy had none. ``_dispose`` now stamps the raw
bytes once, before both. SaveOnly drafts are left untouched.

The EWS SendItem and EAS SendMail/SmartReply/SmartForward save-in-sent paths hand
``submit(save_to_sent=...)`` the bytes and file ``submit``'s own wire copy, so they
never had the split; the last two tests lock that in.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.smtp.submission import stamp_date_and_message_id
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
REMOTE = "carol@remote.example"

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def server(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'copy.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, BOB, "pw", display_name="Bob")
    app = build_eas_app(factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw")


def _mime(*, stamped: bool = False, to: str = REMOTE) -> bytes:
    msg = EmailMessage()
    msg["From"] = ALICE
    msg["To"] = to
    msg["Subject"] = "no ids yet"
    if stamped:
        msg["Date"] = "Mon, 05 Oct 2026 10:00:00 +0000"
        msg["Message-ID"] = "<client-chosen@example.com>"
    msg.set_content("hello")
    return msg.as_bytes()


def _headers(raw: bytes) -> tuple[str, str]:
    """(Date, Message-ID) of a message that must carry exactly one of each."""
    message = message_from_bytes(raw)
    dates = message.get_all("Date") or []
    ids = message.get_all("Message-ID") or []
    assert len(dates) == 1, dates
    assert len(ids) == 1, ids
    return dates[0].strip(), ids[0].strip()


def _folder_items(session: Session, address: str, role: SpecialFolder) -> list[Item]:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    folder = folder_by_role(session, mailbox.id, role)
    assert folder is not None
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


def _assert_one_message(factory: sessionmaker[Session], *, local_recipient: bool = False) -> str:
    """The queued wire copy and alice's Sent copy are the same message; return its id.

    When everyone received the message here there is no queued copy: the row is the ClientId
    record and holds ``b""``, so it is bob's Inbox copy that must be the
    same message as alice's Sent copy, which is the wire message too."""
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        (sent,) = _folder_items(session, ALICE, SpecialFolder.SENT)
        assert sent.mime_blob is not None
        sent_date, sent_id = _headers(sent.mime_blob)
        assert sent.internet_message_id == sent_id
        if local_recipient:
            assert queued.mime_blob == b""
            (inbox,) = _folder_items(session, BOB, SpecialFolder.INBOX)
            assert inbox.mime_blob is not None
            assert _headers(inbox.mime_blob) == (sent_date, sent_id)
            assert inbox.internet_message_id == sent_id
        else:
            assert _headers(queued.mime_blob) == (sent_date, sent_id)
        return sent_id


def _created_item_id(message: Element) -> str:
    item = message.find(f"{{{NS_M}}}Items/{{{NS_T}}}Message/{{{NS_T}}}ItemId")
    assert item is not None
    return item.get("Id", "")


# --- CreateItem SendAndSaveCopy / SendOnly -----------------------------------


async def test_send_and_save_copy_client_mime_without_ids_shares_one_message_id(
    server: Fixture,
) -> None:
    factory, client = server
    (resp,) = await _ews(client).create_item("SendAndSaveCopy", mime=_mime())
    assert resp.get("ResponseClass") == "Success"
    _assert_one_message(factory)


async def test_send_and_save_copy_structured_message_shares_one_message_id(
    server: Fixture,
) -> None:
    """The _compose_mime shape: structured fields, no Date, no Message-ID."""
    factory, client = server
    (resp,) = await _ews(client).create_item(
        "SendAndSaveCopy", subject="structured", body="hi", to=[REMOTE]
    )
    assert resp.get("ResponseClass") == "Success"
    _assert_one_message(factory)


async def test_send_and_save_copy_with_a_local_recipient_shares_it_with_their_inbox(
    server: Fixture,
) -> None:
    factory, client = server
    await _ews(client).create_item("SendAndSaveCopy", subject="local", body="hi", to=[BOB])
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(queued.envelope_to) == []  # everyone was local: nothing to relay
    _assert_one_message(factory, local_recipient=True)


async def test_send_and_save_copy_keeps_a_client_supplied_date_and_message_id(
    server: Fixture,
) -> None:
    factory, client = server
    await _ews(client).create_item("SendAndSaveCopy", mime=_mime(stamped=True))
    assert _assert_one_message(factory) == "<client-chosen@example.com>"
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert _headers(queued.mime_blob)[0] == "Mon, 05 Oct 2026 10:00:00 +0000"


async def test_send_only_wire_copy_is_stamped_exactly_once(server: Fixture) -> None:
    factory, client = server
    await _ews(client).create_item("SendOnly", mime=_mime())
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        _headers(queued.mime_blob)
        assert _folder_items(session, ALICE, SpecialFolder.SENT) == []


# --- SaveOnly drafts are unchanged --------------------------------------------


async def test_save_only_client_mime_draft_is_stored_verbatim(server: Fixture) -> None:
    factory, client = server
    raw = _mime()
    (resp,) = await _ews(client).create_item("SaveOnly", mime=raw)
    assert resp.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        (draft,) = _folder_items(session, ALICE, SpecialFolder.DRAFTS)
        assert draft.mime_blob == raw
        assert draft.internet_message_id is None
        assert session.scalars(select(OutboundMessage)).all() == []


async def test_save_only_structured_draft_gets_no_date_or_message_id(server: Fixture) -> None:
    factory, client = server
    await _ews(client).create_item("SaveOnly", subject="draft", body="wip", to=[REMOTE])
    with session_scope(factory) as session:
        (draft,) = _folder_items(session, ALICE, SpecialFolder.DRAFTS)
        assert draft.mime_blob is not None
        message = message_from_bytes(draft.mime_blob)
        assert message["Date"] is None and message["Message-ID"] is None
        assert draft.internet_message_id is None


# --- paths that never had the split (locked in) -------------------------------


async def test_send_item_of_a_draft_shares_one_message_id_with_its_sent_copy(
    server: Fixture,
) -> None:
    factory, client = server
    ews = _ews(client)
    (created,) = await ews.create_item("SaveOnly", mime=_mime())
    (sent,) = await ews.send_item(_created_item_id(created), save_to_sent=True)
    assert sent.get("ResponseClass") == "Success"
    _assert_one_message(factory)


async def test_eas_send_mail_save_in_sent_shares_one_message_id(server: Fixture) -> None:
    factory, client = server
    eas = EasClient(client, username=ALICE, password="pw")
    assert await eas.send_mail(_mime(), client_id="c1", save_to_sent=True) is None
    _assert_one_message(factory)


# --- the helper ---------------------------------------------------------------


def test_stamp_helper_is_a_noop_when_both_headers_are_present(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
        user = user_by_address(session, ALICE)
        assert user is not None and user.mailbox is not None
        raw = _mime(stamped=True)
        assert stamp_date_and_message_id(session, user.mailbox, raw) is raw
        stamped = stamp_date_and_message_id(session, user.mailbox, _mime())
        date, message_id = _headers(stamped)
        assert message_id.endswith("@example.com>")
        assert b"\r\n" in stamped and b"\n" not in stamped.replace(b"\r\n", b"")  # SMTP policy
        # A second pass finds both present and leaves the bytes alone.
        assert stamp_date_and_message_id(session, user.mailbox, stamped) is stamped
        assert date
