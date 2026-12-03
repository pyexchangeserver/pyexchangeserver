"""SMTP pipeline: SendMail -> outbound queue -> relay; inbound delivery."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import ssl
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from email import message_from_bytes
from email.message import EmailMessage, Message
from pathlib import Path

import aiosmtplib
import dkim
import pytest
import pytest_asyncio
import trustme
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _dkim_signer, _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.outbound import OutboundRelay, smarthost_sender
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
    set_delegate,
)

Fixture = tuple[sessionmaker[Session], TestClient]


def _outbound_message(subject: str = "Hi", to: str = "carol@remote.example") -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content("hello from alice")
    return msg.as_bytes()


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


async def test_send_mail_queues_and_saves_to_sent(eas: Fixture) -> None:
    factory, client = eas
    result = await _client(client).send_mail(_outbound_message(), client_id="c1")
    assert result is None  # empty 200 = success

    with session_scope(factory) as session:
        queued = session.scalars(select(OutboundMessage)).all()
        assert len(queued) == 1
        assert queued[0].envelope_from == "alice@example.com"
        assert json.loads(queued[0].envelope_to) == ["carol@remote.example"]
        assert queued[0].state == OutboundState.QUEUED
        # Saved to Sent Items.
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        sent_folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.SENT.value,
            )
        )
        assert sent_folder is not None
        sent_items = session.scalars(select(Item).where(Item.folder_id == sent_folder.id)).all()
        assert len(sent_items) == 1
        assert sent_items[0].is_read is True  # a sent copy is authored-and-read, never unread


async def test_send_mail_valid_account_id_is_empty_200(eas: Fixture) -> None:
    _factory, client = eas
    # "0" is the AccountId Settings/UserInformation advertises for the account.
    result = await _client(client).send_mail(_outbound_message(), client_id="a1", account_id="0")
    assert result is None


async def test_send_mail_invalid_account_id_returns_166_but_still_sends(eas: Fixture) -> None:
    """[MS-ASCMD] R724: an invalid AccountId draws Status 166 — yet Exchange
    still sends the message (MS-ASCMD S15_TC02 asserts the recipient gets it)."""
    factory, client = eas
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")

    response = await _client(client).send_mail(
        _outbound_message(to="bob@example.com"),
        client_id="a2",
        account_id="InvalidValueAccountID",
    )
    assert response is not None and response.tag == "SendMail"
    status = response.find("Status")
    assert status is not None and status.text == "166"

    with session_scope(factory) as session:
        bob = session.scalar(select(User).where(User.primary_address == "bob@example.com"))
        assert bob is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == bob.id))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        assert len(session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()) == 1


async def test_send_mail_dedupes_by_client_id(eas: Fixture) -> None:
    factory, client = eas
    eas_client = _client(client)
    assert await eas_client.send_mail(_outbound_message(), client_id="dup") is None
    resend = await eas_client.send_mail(_outbound_message(), client_id="dup")
    assert resend is not None
    status = resend.find("Status")
    assert status is not None and status.text == "118"  # MessagePreviouslySent
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


async def test_outbound_relay_sends_and_marks_sent(eas: Fixture) -> None:
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="relay1")

    recorded: list[tuple[str, list[str], bytes]] = []

    async def fake_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        recorded.append((sender, recipients, mime))

    relay = OutboundRelay(factory, fake_sender)
    sent = await relay.process_once()
    assert sent == 1
    assert recorded[0][0] == "alice@example.com"
    assert recorded[0][1] == ["carol@remote.example"]
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None and message.state == OutboundState.SENT


async def test_outbound_relay_retries_on_failure(eas: Fixture) -> None:
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="fail1")

    async def failing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        raise RuntimeError("smarthost down")

    relay = OutboundRelay(factory, failing_sender, max_attempts=5)
    assert await relay.process_once() == 0
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED  # still queued for retry
        assert message.attempts == 1
        assert message.last_error is not None


def _create_local_user(factory: sessionmaker[Session], address: str) -> None:
    with session_scope(factory) as session:
        create_user(session, address, "pw")


def _inbox_of(session: Session, address: str) -> Folder:
    mailbox = session.scalar(
        select(Mailbox).join(Mailbox.owner).where(User.primary_address == address)
    )
    assert mailbox is not None
    inbox = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id,
            Folder.special_role == SpecialFolder.INBOX.value,
        )
    )
    assert inbox is not None
    return inbox


def _inbox_subjects(factory: sessionmaker[Session], address: str) -> list[str]:
    with session_scope(factory) as session:
        inbox = _inbox_of(session, address)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        return [item.subject or "" for item in items]


async def test_send_mail_to_local_recipient_delivers_directly(eas: Fixture) -> None:
    factory, client = eas
    _create_local_user(factory, "bob@example.com")
    result = await _client(client).send_mail(
        _outbound_message(subject="Local hop", to="bob@example.com"), client_id="l1"
    )
    assert result is None  # SendMail contract unchanged: empty 200

    assert _inbox_subjects(factory, "bob@example.com") == ["Local hop"]
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert json.loads(message.envelope_to) == []  # nothing left for the relay
        assert message.state == OutboundState.SENT

    recorded: list[tuple[str, list[str], bytes]] = []

    async def recording_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        recorded.append((sender, recipients, mime))

    relay = OutboundRelay(factory, recording_sender)
    assert await relay.process_once() == 0  # local mail never hits the smarthost
    assert recorded == []


async def test_send_mail_mixed_recipients_split_local_and_remote(eas: Fixture) -> None:
    factory, client = eas
    _create_local_user(factory, "bob@example.com")
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "Bob@Example.com, carol@remote.example"  # local match is case-insensitive
    msg["Subject"] = "Mixed"
    msg.set_content("hello both")
    assert await _client(client).send_mail(msg.as_bytes(), client_id="m1") is None

    assert _inbox_subjects(factory, "bob@example.com") == ["Mixed"]
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED  # the remote leg still relays
        assert json.loads(message.envelope_to) == ["carol@remote.example"]


async def test_local_bcc_recipient_delivered_from_envelope_not_headers(eas: Fixture) -> None:
    factory, client = eas
    _create_local_user(factory, "bob@example.com")
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Bcc"] = "bob@example.com"
    msg["Subject"] = "Quiet"
    msg.set_content("hi")
    assert await _client(client).send_mail(msg.as_bytes(), client_id="b1") is None

    with session_scope(factory) as session:
        inbox = _inbox_of(session, "bob@example.com")
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        assert items[0].subject == "Quiet"
        # Delivery is driven by the envelope; the stored copy is the wire MIME
        # with the Bcc header already stripped.
        assert items[0].mime_blob is not None
        assert b"Bcc" not in items[0].mime_blob
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert json.loads(message.envelope_to) == ["carol@remote.example"]


async def test_local_only_send_mail_still_dedupes_by_client_id(eas: Fixture) -> None:
    factory, client = eas
    _create_local_user(factory, "bob@example.com")
    eas_client = _client(client)
    raw = _outbound_message(subject="Once", to="bob@example.com")
    assert await eas_client.send_mail(raw, client_id="dup-local") is None
    resend = await eas_client.send_mail(raw, client_id="dup-local")
    assert resend is not None
    status = resend.find("Status")
    assert status is not None and status.text == "118"  # MessagePreviouslySent
    assert _inbox_subjects(factory, "bob@example.com") == ["Once"]  # delivered exactly once


async def test_local_delivery_is_sync_visible_to_recipient(eas: Fixture) -> None:
    """S04 TC10 / S15 shape: Alice SendMails Bob; Bob's Inbox Sync sees the item."""
    factory, client = eas
    _create_local_user(factory, "bob@example.com")
    sent = await _client(client).send_mail(
        _outbound_message(subject="For Bob", to="bob@example.com"), client_id="s1"
    )
    assert sent is None

    with session_scope(factory) as session:
        inbox_fid = str(_inbox_of(session, "bob@example.com").fid)
    bob = EasClient(client, username="bob@example.com", password="pw", device_id="BobDevice")
    primed = await bob.sync(inbox_fid, "0")
    key = primed.find("SyncKey")
    assert key is not None and key.text
    result = await bob.sync(inbox_fid, key.text, body_type=1)
    commands = result.find("Commands")
    assert commands is not None
    adds = [c for c in commands.children if c.tag == "Add"]
    assert len(adds) == 1
    app = adds[0].find("ApplicationData")
    assert app is not None
    subject = app.find("Subject")
    assert subject is not None and subject.text == "For Bob"
    sender = app.find("From")
    assert sender is not None and sender.text is not None
    assert "alice@example.com" in sender.text


async def test_inbound_delivers_to_local_and_rejects_remote(eas: Fixture) -> None:
    factory, _client_ = eas
    bus = NotificationBus()
    handler = InboundHandler(factory, bus=bus)

    assert handler._is_local("alice@example.com") is True
    assert handler._is_local("nobody@example.com") is False

    keys = handler._deliver(["alice@example.com"], _outbound_message(subject="Inbound"))
    assert len(keys) == 1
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
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        assert items[0].subject == "Inbound"
        assert keys[0] == (mailbox.id, inbox.fid)


# --------------------------------------------------------------------------- #
# smarthost_sender: SMTP AUTH over a real STARTTLS handshake (RFC 4954 / 3207)
# against a stub smarthost, plus the config env wiring for the credentials.
# --------------------------------------------------------------------------- #


class _SmarthostStub:
    """An AUTH-requiring smarthost double: records credentials and messages."""

    def __init__(self, user: bytes, password: bytes) -> None:
        self._user = user
        self._password = password
        self.credentials_seen: list[tuple[bytes, bytes]] = []
        self.data_over_tls: list[bool] = []
        self.messages: list[tuple[str, list[str], bytes]] = []

    def authenticate(
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        mechanism: str,
        auth_data: object,
    ) -> AuthResult:
        if not isinstance(auth_data, LoginPassword):
            return AuthResult(success=False, handled=False)
        self.credentials_seen.append((auth_data.login, auth_data.password))
        if (auth_data.login, auth_data.password) == (self._user, self._password):
            return AuthResult(success=True)
        return AuthResult(success=False, handled=False)

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        self.data_over_tls.append(session.ssl is not None)
        content = envelope.original_content
        assert content is not None
        self.messages.append((envelope.mail_from or "", list(envelope.rcpt_tos), content))
        return "250 Message accepted for delivery"


@pytest_asyncio.fixture
async def smarthost_stub() -> AsyncIterator[tuple[int, ssl.SSLContext, _SmarthostStub]]:
    """A loopback smarthost that offers STARTTLS (trustme leaf) and requires
    AUTH — and, per RFC 4954's TLS-before-AUTH posture (aiosmtpd's
    auth_require_tls default), only advertises AUTH once the session is
    encrypted. A successful authenticated send therefore proves the client
    really negotiated STARTTLS first. Yields (port, client trust ctx, stub)."""
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", "127.0.0.1")
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    leaf.configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    stub = _SmarthostStub(b"ses-user", b"ses-secret")
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        lambda: SMTP(
            stub,
            tls_context=server_ctx,
            authenticator=stub.authenticate,
            auth_required=True,
            auth_require_tls=True,
        ),
        host="127.0.0.1",
        port=0,
    )
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, client_ctx, stub
    finally:
        server.close()
        await server.wait_closed()


async def test_smarthost_sender_authenticates_over_starttls(
    smarthost_stub: tuple[int, ssl.SSLContext, _SmarthostStub],
) -> None:
    port, client_ctx, stub = smarthost_stub
    send = smarthost_sender(
        "127.0.0.1", port, username="ses-user", password="ses-secret", tls_context=client_ctx
    )
    await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert stub.credentials_seen == [(b"ses-user", b"ses-secret")]
    assert stub.data_over_tls == [True]  # the message body travelled inside TLS
    envelope_from, recipients, mime = stub.messages[0]
    assert envelope_from == "alice@example.com"
    assert recipients == ["carol@remote.example"]
    assert b"Subject: Hi" in mime


async def test_smarthost_sender_bad_credentials_raise_and_send_nothing(
    smarthost_stub: tuple[int, ssl.SSLContext, _SmarthostStub],
) -> None:
    port, client_ctx, stub = smarthost_stub
    send = smarthost_sender(
        "127.0.0.1", port, username="ses-user", password="wrong", tls_context=client_ctx
    )
    with pytest.raises(aiosmtplib.SMTPAuthenticationError):
        await send("alice@example.com", ["carol@remote.example"], _outbound_message())
    assert stub.messages == []
    # The stub saw the (rejected) credentials — the failure was AUTH, not TLS.
    assert (b"ses-user", b"wrong") in stub.credentials_seen


def test_config_reads_smarthost_credentials_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST_USER", "ses-user")
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST_PASSWORD", "ses-secret")
    config = Config.from_env()
    assert config.smarthost_user == "ses-user"
    assert config.smarthost_password == "ses-secret"


def test_config_smarthost_credentials_default_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_SMARTHOST_USER", raising=False)
    monkeypatch.delenv("PYEXCHANGE_SMARTHOST_PASSWORD", raising=False)
    config = Config.from_env()
    assert config.smarthost_user is None
    assert config.smarthost_password is None


def test_config_reads_inbound_auth_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_INBOUND_AUTH", "1")
    monkeypatch.setenv("PYEXCHANGE_INBOUND_AUTHSERV_ID", "mx.example.com")
    config = Config.from_env()
    assert config.inbound_auth_enabled is True
    assert config.authserv_id == "mx.example.com"


def test_config_inbound_auth_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployed server checks SPF, DKIM, DMARC and ARC unless told not to: the README and
    SECURITY.md promise the checks, and nothing in the setup turned them on."""
    monkeypatch.delenv("PYEXCHANGE_INBOUND_AUTH", raising=False)
    monkeypatch.delenv("PYEXCHANGE_INBOUND_AUTHSERV_ID", raising=False)
    config = Config.from_env()
    assert config.inbound_auth_enabled is True
    assert config.authserv_id is None


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_config_inbound_auth_can_be_turned_off(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PYEXCHANGE_INBOUND_AUTH", value)
    assert Config.from_env().inbound_auth_enabled is False


def test_config_reads_srs_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_SRS_SECRET", "s3cr3t")
    monkeypatch.setenv("PYEXCHANGE_SRS_DOMAIN", "example.org")
    config = Config.from_env()
    assert config.srs_secret == "s3cr3t"
    assert config.srs_domain == "example.org"


def test_config_srs_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_SRS_SECRET", raising=False)
    monkeypatch.delenv("PYEXCHANGE_SRS_DOMAIN", raising=False)
    config = Config.from_env()
    assert config.srs_secret is None
    assert config.srs_domain is None


# --------------------------------------------------------------------------- #
# ComposeMail failure statuses (MS-ASCMD S21_TC09/TC13, S17_TC02, S18_TC03).
# --------------------------------------------------------------------------- #


def _no_recipient_message() -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "to nobody"
    msg.set_content("body without any recipient")
    return msg.as_bytes()


def _delivered_inbox_item(
    factory: sessionmaker[Session], *, delete: bool = False
) -> tuple[str, str]:
    """Deliver a message into alice's Inbox; return (folder fid, item mid).

    With ``delete=True`` the item is removed again, leaving a dangling ServerId
    — the S21_TC13 "deleted source item" shape.
    """
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        raw = _outbound_message(subject="original", to="alice@example.com")
        item = deliver(session, mailbox, raw)
        fid, mid = str(item.folder.fid), str(item.mid)
        if delete:
            delete_item(session, item)
    return fid, mid


def _smart_request(
    command_tag: str,
    *,
    folder_id: str,
    item_id: str,
    client_id: str,
    mime: bytes | None,
    account_id: str | None = None,
    instance_id: str | None = None,
) -> Element:
    request = Element("ComposeMail", command_tag)
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    if account_id is not None:
        request.add(Element("ComposeMail", "AccountId", text=account_id))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "FolderId", text=folder_id))
    source.add(Element("ComposeMail", "ItemId", text=item_id))
    if instance_id is not None:
        source.add(Element("ComposeMail", "InstanceId", text=instance_id))
    mime_el = Element("ComposeMail", "Mime")
    if mime is not None:
        mime_el.data = mime
    request.add(mime_el)
    return request


def _assert_nothing_sent(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []


async def test_send_mail_without_recipients_returns_119_and_sends_nothing(eas: Fixture) -> None:
    """S21_TC09 mirror ([MS-ASCMD] R4853): a message naming no To/Cc/Bcc
    recipient draws Status 119 in the response body — and is NOT sent: no
    outbound record, no Sent Items copy."""
    factory, client = eas
    response = await _client(client).send_mail(_no_recipient_message(), client_id="norcpt1")
    assert response is not None and response.tag == "SendMail"
    assert [c.tag for c in response.children] == ["Status"]
    status = response.find("Status")
    assert status is not None and status.text == "119"
    _assert_nothing_sent(factory)
    with session_scope(factory) as session:
        assert session.scalars(select(Item)).all() == []  # no Sent Items copy either


async def test_smart_forward_of_deleted_item_returns_150(eas: Fixture) -> None:
    """S21_TC13 mirror ([MS-ASCMD] R4930): SmartForward whose Source ItemId no
    longer exists in the mailbox draws Status 150 and sends nothing."""
    factory, client = eas
    fid, mid = _delivered_inbox_item(factory, delete=True)
    request = _smart_request(
        "SmartForward",
        folder_id=fid,
        item_id=mid,
        client_id="sf-gone-1",
        mime=_outbound_message(subject="FW: original"),
    )
    response = await _client(client).send("SmartForward", request)
    assert response is not None and response.tag == "SmartForward"
    assert [c.tag for c in response.children] == ["Status"]
    status = response.find("Status")
    assert status is not None and status.text == "150"
    _assert_nothing_sent(factory)


async def test_smart_forward_source_folder_id_is_bare_mid_still_relays(eas: Fixture) -> None:
    """MS-ASHTTP S01_TC05/TC06 mirror: the Source is resolved by ItemId (a
    mailbox-unique mid) alone; the Source FolderId is a hint that must not gate
    the lookup. A Sync item ServerId carries no collection id, so a client that
    derives the Source FolderId from it (itemServerId.Split(':')[0]) puts the
    mid there, not a real folder fid. The item still exists, so the forward
    relays with an empty 200 — never Status 150 (the earlier regression)."""
    factory, client = eas
    _fid, mid = _delivered_inbox_item(factory)
    request = _smart_request(
        "SmartForward",
        folder_id=mid,  # the mid, not a folder fid — the MS-ASHTTP hazard
        item_id=mid,
        client_id="sf-savedsent-1",
        mime=_outbound_message(subject="FW: original"),
    )
    assert await _client(client).send("SmartForward", request) is None  # empty 200 = sent
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() != []  # it was submitted


async def test_smart_reply_invalid_instance_id_format_returns_104(eas: Fixture) -> None:
    """S18_TC03 mirror ([MS-ASCMD] R578): an InstanceId whose FORMAT is not the
    dateTime shape "2010-03-20T22:40:00.000Z" draws Status 104 — even though
    the source item exists. A well-formed InstanceId passes (format check
    only; occurrence resolution is out of scope) and the reply is sent."""
    factory, client = eas
    fid, mid = _delivered_inbox_item(factory)
    eas_client = _client(client)

    invalid = _smart_request(
        "SmartReply",
        folder_id=fid,
        item_id=mid,
        client_id="sr-badinst-1",
        mime=_outbound_message(subject="REPLY: original"),
        instance_id="7/10/2026 3:04:05 PM",  # DateTime.Now.ToString(), the suite's value
    )
    response = await eas_client.send("SmartReply", invalid)
    assert response is not None and response.tag == "SmartReply"
    assert [c.tag for c in response.children] == ["Status"]
    status = response.find("Status")
    assert status is not None and status.text == "104"
    _assert_nothing_sent(factory)

    well_formed = _smart_request(
        "SmartReply",
        folder_id=fid,
        item_id=mid,
        client_id="sr-okinst-1",
        mime=_outbound_message(subject="REPLY: original"),
        instance_id="2026-08-01T10:00:00.000Z",
    )
    assert await eas_client.send("SmartReply", well_formed) is None  # empty 200 = sent


async def test_failing_smart_forward_always_reports_a_status(eas: Fixture) -> None:
    """S17_TC02 mirror ([MS-ASCMD] R4408): a SmartForward that cannot be sent
    (here: an empty Mime, plus an invalid AccountId) answers with a Status body
    rather than an empty 200 — ours is 107 (missing/empty MIME)."""
    factory, client = eas
    fid, mid = _delivered_inbox_item(factory)
    request = _smart_request(
        "SmartForward",
        folder_id=fid,
        item_id=mid,
        client_id="sf-empty-1",
        mime=None,  # <Mime/> with no content, as the suite's string.Empty serializes
        account_id="InvalidValueAccountID",
    )
    response = await _client(client).send("SmartForward", request)
    assert response is not None and response.tag == "SmartForward"
    assert [c.tag for c in response.children] == ["Status"]
    status = response.find("Status")
    assert status is not None and status.text == "107"
    _assert_nothing_sent(factory)


async def test_send_mail_without_mime_element_returns_103(eas: Fixture) -> None:
    """S21_TC08 mirror ([MS-ASCMD] R4817): a SendMail whose required Mime
    element is absent entirely violates the request schema -> Status 103
    (distinct from 107, the present-but-empty Mime)."""
    factory, client = eas
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text="nomime1"))
    response = await _client(client).send("SendMail", request)
    assert response is not None and response.tag == "SendMail"
    assert [c.tag for c in response.children] == ["Status"]
    status = response.find("Status")
    assert status is not None and status.text == "103"
    _assert_nothing_sent(factory)


# --------------------------------------------------------------------------- #
# From/Sender anti-spoof on the EAS submit path ([MS-ASCMD] 2.2.1.17: the From
# header of the outgoing message is server-owned — absent -> stamped, forged ->
# rewritten to the authenticated identity; success stays an empty 200).
# --------------------------------------------------------------------------- #


def _identity_message(
    *, from_: str | None, sender: str | None = None, to: str = "carol@remote.example"
) -> bytes:
    msg = EmailMessage()
    if from_ is not None:
        msg["From"] = from_
    if sender is not None:
        msg["Sender"] = sender
    msg["To"] = to
    msg["Subject"] = "Identity"
    msg.set_content("body")
    return msg.as_bytes()


def _queued_mime(factory: sessionmaker[Session], client_id: str) -> bytes:
    with session_scope(factory) as session:
        message = session.scalar(
            select(OutboundMessage).where(OutboundMessage.client_id == client_id)
        )
        assert message is not None
        return message.mime_blob


async def test_send_mail_absent_from_stamped_with_authenticated_user(eas: Fixture) -> None:
    """[MS-ASCMD] 2.2.1.17: a message submitted without a From header goes out
    From the authenticated user's primary address."""
    factory, client = eas
    sent = await _client(client).send_mail(_identity_message(from_=None), client_id="id-none")
    assert sent is None  # empty 200 = success
    parsed = parse_message(_queued_mime(factory, "id-none"))
    assert parsed.sender is not None and parsed.sender.address == "alice@example.com"


async def test_send_mail_forged_from_rewritten_to_authenticated_user(eas: Fixture) -> None:
    """A From the caller neither owns nor may send on behalf of is rewritten to
    the authenticated identity — never rejected ([MS-ASCMD] 2.2.1.17 describes
    the rewrite, and ComposeMail has no send-as-denied Status; a failure here
    would strand the client's Outbox item). A forged Sender is dropped."""
    factory, client = eas
    eas_client = _client(client)
    # An external identity nobody local owns, with a forged Sender riding along.
    sent = await eas_client.send_mail(
        _identity_message(from_="CEO <ceo@other.example>", sender="ceo@other.example"),
        client_id="id-forged-ext",
    )
    assert sent is None  # response semantics unchanged: rewrite, not a Status
    parsed = parse_message(_queued_mime(factory, "id-forged-ext"))
    assert parsed.sender is not None and parsed.sender.address == "alice@example.com"
    assert parsed.actual_sender is None  # the forged Sender header did not survive

    # Another LOCAL user's address without a send-on-behalf grant is equally forged.
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    sent = await eas_client.send_mail(
        _identity_message(from_="bob@example.com"), client_id="id-forged-local"
    )
    assert sent is None
    parsed = parse_message(_queued_mime(factory, "id-forged-local"))
    assert parsed.sender is not None and parsed.sender.address == "alice@example.com"


async def test_send_mail_matching_from_and_alias_pass_untouched(eas: Fixture) -> None:
    """A From the caller owns — primary address or alias, matched through
    user_by_address (case-folded, never raw string equality) — passes through
    untouched, display name and chosen alias preserved."""
    factory, client = eas
    eas_client = _client(client)
    with session_scope(factory) as session:
        alice = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert alice is not None
        session.add(UserAddress(user_id=alice.id, address="ali@example.com"))

    sent = await eas_client.send_mail(
        _identity_message(from_="Alice W <Alice@Example.com>"), client_id="id-own"
    )
    assert sent is None
    parsed = parse_message(_queued_mime(factory, "id-own"))
    assert parsed.sender is not None
    assert (parsed.sender.name, parsed.sender.address) == ("Alice W", "Alice@Example.com")

    sent = await eas_client.send_mail(
        _identity_message(from_="Alice Alias <ali@example.com>"), client_id="id-alias"
    )
    assert sent is None
    parsed = parse_message(_queued_mime(factory, "id-alias"))
    assert parsed.sender is not None
    assert (parsed.sender.name, parsed.sender.address) == ("Alice Alias", "ali@example.com")


async def test_send_mail_on_behalf_grant_keeps_from_and_stamps_sender(eas: Fixture) -> None:
    """A can_send_on_behalf grant admits the grantor's From, with Sender forced
    to the authenticated delegate (From=owner + Sender=delegate — the
    [MS-OXWSDLGM] send-on-behalf shape, mirroring ews access.send_identity)."""
    factory, client = eas
    with session_scope(factory) as session:
        boss = create_user(session, "boss@example.com", "pw")
        alice = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert alice is not None and boss.mailbox is not None
        set_delegate(session, boss.mailbox, alice, can_send_on_behalf=True)

    sent = await _client(client).send_mail(
        _identity_message(from_="Boss <boss@example.com>"), client_id="id-obo"
    )
    assert sent is None
    parsed = parse_message(_queued_mime(factory, "id-obo"))
    assert parsed.sender is not None and parsed.sender.address == "boss@example.com"
    assert parsed.actual_sender is not None
    assert parsed.actual_sender.address == "alice@example.com"


async def test_smart_forward_forged_from_rewritten(eas: Fixture) -> None:
    """The identity gate covers the Smart* submit path too — invisibly: the
    response stays the empty 200 the interop suites (S18) require."""
    factory, client = eas
    fid, mid = _delivered_inbox_item(factory)
    request = _smart_request(
        "SmartForward",
        folder_id=fid,
        item_id=mid,
        client_id="sf-forged-1",
        mime=_identity_message(from_="CEO <ceo@other.example>"),
    )
    assert await _client(client).send("SmartForward", request) is None  # empty 200
    parsed = parse_message(_queued_mime(factory, "sf-forged-1"))
    assert parsed.sender is not None and parsed.sender.address == "alice@example.com"


# --------------------------------------------------------------------------- #
# DKIM wiring: config keys -> __main__._dkim_signer -> OutboundRelay(dkim_signer=).
# Graceful degradation: an unusable key warns and relays unsigned, never aborts.
# --------------------------------------------------------------------------- #


def _rsa_key_pair() -> tuple[bytes, bytes]:
    """A test-only RSA key as (PEM private key, DKIM DNS TXT record value)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


def _dkim_config(key_path: Path) -> Config:
    return Config(dkim_domain="example.com", dkim_selector="sel", dkim_key_path=key_path)


def test_config_reads_dkim_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYEXCHANGE_DKIM_DOMAIN", "example.com")
    monkeypatch.setenv("PYEXCHANGE_DKIM_SELECTOR", "sel")
    monkeypatch.setenv("PYEXCHANGE_DKIM_KEY_PATH", str(tmp_path / "dkim.pem"))
    config = Config.from_env()
    assert config.dkim_domain == "example.com"
    assert config.dkim_selector == "sel"
    assert config.dkim_key_path == tmp_path / "dkim.pem"


def test_config_dkim_defaults_none(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PYEXCHANGE_DKIM_DOMAIN", "PYEXCHANGE_DKIM_SELECTOR", "PYEXCHANGE_DKIM_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    config = Config.from_env()
    assert config.dkim_domain is None
    assert config.dkim_selector is None
    assert config.dkim_key_path is None


def test_dkim_signer_missing_key_file_warns_and_runs_unsigned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    signer = _dkim_signer(_dkim_config(tmp_path / "missing.pem"))
    assert signer is None  # degrade to unsigned relay, never abort startup
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_dkim_signer_unparseable_key_warns_and_runs_unsigned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    key_path = tmp_path / "garbage.pem"
    key_path.write_bytes(b"not a key")
    assert _dkim_signer(_dkim_config(key_path)) is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_dkim_signer_requires_all_three_keys(tmp_path: Path) -> None:
    # Any of domain/selector/key path missing -> no signer, and no warning noise.
    assert _dkim_signer(Config(dkim_domain="example.com", dkim_selector="sel")) is None
    assert _dkim_signer(Config(dkim_domain="example.com", dkim_key_path=tmp_path / "k")) is None


async def test_relay_dkim_signs_with_configured_key(eas: Fixture, tmp_path: Path) -> None:
    """Happy path end-to-end: config -> _dkim_signer -> the relay prepends a
    DKIM-Signature that verifies against the key's DNS TXT record."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="dkim1")

    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    signer = _dkim_signer(_dkim_config(key_path))
    assert signer is not None

    recorded: list[tuple[str, list[str], bytes]] = []

    async def recording_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        recorded.append((sender, recipients, mime))

    relay = OutboundRelay(factory, recording_sender, dkim_signer=signer)
    assert await relay.process_once() == 1
    mime = recorded[0][2]
    assert mime.startswith(b"DKIM-Signature:")
    assert b"Subject: Hi" in mime  # the original message rides beneath the signature
    assert dkim.verify(mime, dnsfunc=lambda name, timeout=5: txt)


# --------------------------------------------------------------------------- #
# Inbound MX STARTTLS wiring: __main__._inbound_smtp_factory advertises
# STARTTLS when a TLS context is configured — opportunistically, never
# required (RFC 3207) — and leaves the EHLO response unchanged without one.
# --------------------------------------------------------------------------- #


async def _ehlo_lines(protocol_factory: Callable[[], SMTP]) -> list[str]:
    """Bind the factory to a loopback port, EHLO it, return the reply lines."""
    loop = asyncio.get_running_loop()
    server = await loop.create_server(protocol_factory, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            await reader.readline()  # 220 greeting
            writer.write(b"EHLO client.example\r\n")
            await writer.drain()
            lines: list[str] = []
            while True:
                line = (await reader.readline()).decode("ascii")
                lines.append(line.strip())
                if line.startswith("250 "):  # last line of the multiline reply
                    return lines
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


async def test_inbound_ehlo_advertises_starttls_with_tls_context(
    factory: sessionmaker[Session],
) -> None:
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    handler = InboundHandler(factory, bus=NotificationBus())

    lines = await _ehlo_lines(_inbound_smtp_factory(handler, server_ctx))
    assert any(line.endswith("STARTTLS") for line in lines)
    # Opportunistic, not mandatory (RFC 3207 §4 — an MX must accept plaintext):
    # the reply is a normal 250 capability list, not a 530 "must STARTTLS".
    assert lines[-1].startswith("250 ")


async def test_inbound_ehlo_without_tls_context_omits_starttls(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory, bus=NotificationBus())
    lines = await _ehlo_lines(_inbound_smtp_factory(handler, None))
    assert not any("STARTTLS" in line for line in lines)
    assert lines[-1].startswith("250 ")


# --------------------------------------------------------------------------- #
# NDR/DSN on permanent relay failure ([RFC 3464]): a synchronous 5xx fails
# immediately (no retry loop); retry exhaustion fails on the QUEUED->FAILED
# transition — either way exactly ONE multipart/report DSN is delivered
# locally into the sender's Inbox, never inserted into the outbound queue.
# --------------------------------------------------------------------------- #


def _force_due(factory: sessionmaker[Session]) -> None:
    """Collapse the retry backoff so the next process_once retries immediately."""
    with session_scope(factory) as session:
        for row in session.scalars(select(OutboundMessage)):
            row.next_attempt_at = datetime.now(UTC)


def _inbox_mimes(factory: sessionmaker[Session], address: str) -> list[bytes]:
    with session_scope(factory) as session:
        inbox = _inbox_of(session, address)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        return [item.mime_blob or b"" for item in items]


def _queue_raw(factory: sessionmaker[Session], mime: bytes, *, mailbox_id: int | None) -> None:
    """Insert a due QUEUED row directly (the shape SMTP submission will create)."""
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(["carol@remote.example"]),
                mime_blob=mime,
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )


def _delivery_status_blocks(dsn_raw: bytes) -> tuple[Message, ...]:
    """The message/delivery-status part's header blocks (per-message first)."""
    dsn = message_from_bytes(dsn_raw)
    part = next(p for p in dsn.walk() if p.get_content_type() == "message/delivery-status")
    payload = part.get_payload()
    assert isinstance(payload, list)
    return tuple(block for block in payload if isinstance(block, Message))


async def test_relay_exhaustion_delivers_exactly_one_dsn_to_sender_inbox(eas: Fixture) -> None:
    """Exhausting the retry budget FAILs the message and delivers one NDR into
    the sender's Inbox ([RFC 3464]) — generated on the QUEUED->FAILED
    transition only, never per attempt, and never queued for relay (no bounce
    loops). The threaded-in bus fires on the sender's Inbox key."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(subject="Doomed"), client_id="dsn-x1")

    async def failing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        raise RuntimeError("smarthost down")

    bus = NotificationBus()
    with session_scope(factory) as session:
        inbox = _inbox_of(session, "alice@example.com")
        inbox_key = (inbox.mailbox_id, inbox.fid)
    woken = asyncio.create_task(bus.wait([inbox_key], timeout=5))
    await asyncio.sleep(0)  # let the waiter subscribe before the relay runs

    relay = OutboundRelay(factory, failing_sender, max_attempts=2, bus=bus)
    assert await relay.process_once() == 0  # attempt 1: still QUEUED — no DSN yet
    assert _inbox_mimes(factory, "alice@example.com") == []
    _force_due(factory)
    assert await relay.process_once() == 0  # attempt 2: QUEUED -> FAILED + DSN

    with session_scope(factory) as session:
        messages = session.scalars(select(OutboundMessage)).all()
        assert len(messages) == 1  # the DSN never became an OutboundMessage
        assert messages[0].state == OutboundState.FAILED
        assert messages[0].attempts == 2
    assert await woken is True  # a waiting Ping/IDLE on the Inbox was woken

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    dsn = message_from_bytes(dsn_raw)
    assert dsn.get_content_type() == "multipart/report"
    assert dsn.get_param("report-type") == "delivery-status"
    assert dsn["To"] == "alice@example.com"
    assert dsn["Auto-Submitted"] == "auto-replied"  # RFC 3834: never auto-answered
    assert dsn["Return-Path"] == "<>"  # null reverse-path semantics (RFC 3464 §2)
    per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_message["Reporting-MTA"] == "dns; example.com"
    assert per_recipient["Final-Recipient"] == "rfc822; carol@remote.example"
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.4.7"  # delivery time expired (RFC 3463 §3.5)
    assert "smarthost down" in per_recipient["Diagnostic-Code"]
    # The original rides along headers-only: subject present, body absent.
    assert b"Subject: Doomed" in dsn_raw
    assert b"hello from alice" not in dsn_raw

    # FAILED is terminal: further passes attempt nothing and add no second DSN.
    _force_due(factory)
    assert await relay.process_once() == 0
    assert len(_inbox_mimes(factory, "alice@example.com")) == 1


async def test_synchronous_553_fails_immediately_with_dsn_and_no_retries(eas: Fixture) -> None:
    """A permanent 55x at RCPT time is a permanent negative completion
    ([RFC 5321] §4.2.1) — one attempt, FAILED, immediate DSN carrying the
    refusal's enhanced status code and diagnostic ([RFC 3464] §2.3)."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="dsn-s1")

    attempts = 0

    async def refusing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        nonlocal attempts
        attempts += 1
        raise aiosmtplib.SMTPRecipientsRefused(
            [aiosmtplib.SMTPRecipientRefused(553, "5.1.8 no such user", r) for r in recipients]
        )

    relay = OutboundRelay(factory, refusing_sender, max_attempts=5)
    assert await relay.process_once() == 0
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED  # despite attempts < max_attempts
        assert message.attempts == 1

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    _per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.1.8"  # enhanced code lifted from the reply
    assert per_recipient["Diagnostic-Code"].startswith("smtp; 553 5.1.8 no such user")

    _force_due(factory)
    assert await relay.process_once() == 0
    assert attempts == 1  # FAILED is terminal — the relay never retried
    assert len(_inbox_mimes(factory, "alice@example.com")) == 1


class _RefusingSmarthost:
    """A smarthost double that refuses every RCPT with a permanent 553."""

    async def handle_RCPT(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        rcpt_options: list[str],
    ) -> str:
        return "553 5.1.8 no such user"


async def test_real_smarthost_rcpt_553_produces_immediate_dsn(eas: Fixture) -> None:
    """End-to-end over the wire: a real smarthost answering 553 at RCPT makes
    aiosmtplib raise SMTPRecipientsRefused, and the relay fails fast (one
    attempt) with the DSN in the sender's Inbox — no stub exceptions."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="dsn-real1")

    loop = asyncio.get_running_loop()
    server = await loop.create_server(lambda: SMTP(_RefusingSmarthost()), host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        relay = OutboundRelay(factory, smarthost_sender("127.0.0.1", port, start_tls=False))
        assert await relay.process_once() == 0
    finally:
        server.close()
        await server.wait_closed()

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED
        assert message.attempts == 1  # permanent: never rescheduled
        assert message.last_error is not None and "553" in message.last_error
    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    _per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.1.8"


async def test_temporary_4xx_and_session_5xx_keep_retrying_without_dsn(eas: Fixture) -> None:
    """A 4yz reply is transient ([RFC 5321] §4.2.1), and a 5xx during session
    setup (AUTH) is server config, not a verdict on the message — both stay
    QUEUED on the backoff schedule and generate no DSN."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="dsn-t1")

    errors = [
        aiosmtplib.SMTPResponseException(451, "4.7.0 try again later"),
        aiosmtplib.SMTPAuthenticationError(535, "5.7.8 bad credentials"),
    ]

    async def flaky_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        raise errors.pop(0)

    relay = OutboundRelay(factory, flaky_sender, max_attempts=5)
    assert await relay.process_once() == 0
    _force_due(factory)
    assert await relay.process_once() == 0
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED
        assert message.attempts == 2
        assert message.last_error == "535 5.7.8 bad credentials"
    assert _inbox_mimes(factory, "alice@example.com") == []


def _multipart_report_bytes() -> bytes:
    """A minimal multipart/report message — the bounce-of-bounce shape."""
    return (
        b"From: MAILER-DAEMON@example.com\r\n"
        b"To: postmaster@remote.example\r\n"
        b"Subject: forwarded bounce\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/report; report-type="delivery-status"; boundary="b1"\r\n'
        b"\r\n"
        b"--b1\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"it failed\r\n"
        b"--b1--\r\n"
    )


async def test_bounce_of_bounce_and_auto_submitted_suppress_dsn(
    factory: sessionmaker[Session],
) -> None:
    """[RFC 3834] §2: no automatic response to automatic mail — a failed
    message that is itself multipart/report, or that carries Auto-Submitted,
    still FAILs but generates no DSN."""
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        assert alice.mailbox is not None
        mailbox_id = alice.mailbox.id

    auto = EmailMessage()
    auto["From"] = "alice@example.com"
    auto["To"] = "carol@remote.example"
    auto["Subject"] = "vacation reply"
    auto["Auto-Submitted"] = "auto-generated"
    auto.set_content("away")

    _queue_raw(factory, _multipart_report_bytes(), mailbox_id=mailbox_id)
    _queue_raw(factory, auto.as_bytes(), mailbox_id=mailbox_id)

    async def refusing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        raise aiosmtplib.SMTPResponseException(554, "5.7.1 rejected")

    relay = OutboundRelay(factory, refusing_sender)
    assert await relay.process_once() == 0
    with session_scope(factory) as session:
        states = [m.state for m in session.scalars(select(OutboundMessage))]
        assert states == [OutboundState.FAILED, OutboundState.FAILED]
    assert _inbox_mimes(factory, "alice@example.com") == []


async def test_null_mailbox_id_suppresses_dsn(factory: sessionmaker[Session]) -> None:
    """A queue row with no local sender mailbox (mailbox_id NULL — the shape
    SMTP-submitted mail will have) FAILs without generating a DSN anywhere."""
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    _queue_raw(factory, _outbound_message(subject="orphan"), mailbox_id=None)

    async def refusing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
        raise aiosmtplib.SMTPResponseException(550, "5.1.1 unknown recipient")

    relay = OutboundRelay(factory, refusing_sender)
    assert await relay.process_once() == 0
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None and message.state == OutboundState.FAILED
        assert session.scalars(select(Item)).all() == []  # no DSN item anywhere


def test_prepare_for_transmission_preserves_complete_crlf_message_verbatim() -> None:
    """Finding #10: a message that is already complete (has Date + Message-ID,
    no Bcc) and uniformly CRLF-terminated is resent byte-for-byte, so an
    original DKIM signature survives even under 'simple' header canonicalization
    (which tolerates no re-folding). This is the redirect case."""
    from pyexchangeserver.smtp.submission import _prepare_for_transmission

    raw = (
        b"DKIM-Signature: v=1; a=rsa-sha256; c=simple/simple; d=remote.example; "
        b"s=sel; h=from:to:subject:date; bh=abc; "
        b"b=SomeVeryLongUnbrokenBase64SignatureTokenThatAFolder"
        b"WouldOtherwiseWrapAndCorrupt\r\n"
        b"From: sender@remote.example\r\n"
        b"To: owner@example.org\r\n"
        b"Subject: A reasonably long subject line the folder might "
        b"otherwise re-wrap on serialize\r\n"
        b"Date: Mon, 01 Jan 2026 00:00:00 +0000\r\n"
        b"Message-ID: <a@remote.example>\r\n"
        b"\r\nHello body.\r\n"
    )
    wire, recipients = _prepare_for_transmission(raw, "example.org")
    assert wire == raw  # byte-identical: no reparse/re-fold
    assert recipients == ["owner@example.org"]


def test_prepare_for_transmission_still_normalizes_when_modification_needed() -> None:
    """The verbatim fast path must NOT swallow messages that genuinely need
    normalization: Bcc is still stripped from the wire (but kept as an envelope
    recipient), and a missing Date is still added — via the reserializing path."""
    from pyexchangeserver.smtp.submission import _prepare_for_transmission

    raw = b"From: a@x.com\r\nTo: b@y.com\r\nBcc: secret@z.com\r\nMessage-ID: <m@x>\r\n\r\nbody\r\n"
    wire, recipients = _prepare_for_transmission(raw, "x.com")
    assert b"Bcc" not in wire  # not disclosed on the wire
    assert b"Date:" in wire  # missing Date synthesized
    assert "secret@z.com" in recipients  # still delivered as an envelope recipient


def test_prepare_for_transmission_normalizes_bare_lf_to_crlf() -> None:
    """A complete but LF-only message must NOT take the verbatim path (SMTP
    requires CRLF): it is reserialized to CRLF."""
    from pyexchangeserver.smtp.submission import _prepare_for_transmission

    raw = (
        b"From: a@x.com\nTo: b@y.com\nDate: Mon, 01 Jan 2026 00:00:00 +0000\n"
        b"Message-ID: <m@x>\n\nbody\n"
    )
    wire, _ = _prepare_for_transmission(raw, "x.com")
    assert wire != raw
    assert b"\r\n" in wire
    assert b"\n" not in wire.replace(b"\r\n", b"")  # no bare LF remains


async def test_eas_send_mail_remote_bcc_is_in_the_envelope_and_not_on_the_wire(
    eas: Fixture,
) -> None:
    """EAS SendMail (set2-03 audit): a Bcc recipient written only in the MIME's Bcc header is
    enveloped (RCPT TO) and the Bcc header is stripped from the copy that goes out -- blind means
    blind -- the same contract the EWS raw-MIME send is held to."""
    factory, client = eas
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Bcc"] = "dave@remote.example"
    msg["Subject"] = "Quiet"
    msg.set_content("hi")
    assert await _client(client).send_mail(msg.as_bytes(), client_id="bcc-wire") is None

    with session_scope(factory) as session:
        outbound = session.scalar(select(OutboundMessage))
        assert outbound is not None
        assert json.loads(outbound.envelope_to) == ["carol@remote.example", "dave@remote.example"]
        wire = message_from_bytes(bytes(outbound.mime_blob))
        assert wire["Bcc"] is None
        assert b"dave@remote.example" not in bytes(outbound.mime_blob)
