"""A message with a header block over the limit is refused at every ingress.

Exchange refuses a message whose header block exceeds MaxHeaderSize (256 KB; one header 32 KB in
Exchange Online) at the end of SMTP DATA with ``552 5.3.4`` ([MS-OXSMTP] HeaderSizeExceeded). Here
the same limit stops the message before anything parses it, with the typed answer of each surface:

* SMTP DATA (port 25 MX mail, authenticated submission on port 25, MSA 587/465): ``552 5.3.4``;
* EWS CreateItem (MimeContent, or a message composed from fields) and SendItem:
  ``ErrorMessageSizeExceeded`` ([MS-OXWSCDATA]: "an attempt was made to send a message that exceeds
  the allowed limits");
* EAS SendMail / SmartReply / SmartForward: Status 120 (MailSubmissionFailed -- [MS-ASCMD] has no
  "message too large" Status for SendMail, and the MIME itself parses), and a MIME draft over Sync:
  Status 6, as for every MIME the server will not take.

A message of more MIME entities than the limit (500 by default; Exchange Online allows 250 file
attachments and a multipart limit) is refused at the same points with the answer for the structure:
SMTP ``554 5.6.0`` (RFC 3463: message content or media not supported) and the same EWS / EAS
answers. The header answers are above; the parts answers are in the last section.

The limits themselves, the bounded reader and the timing of the worst cases are in
``tests/mail/test_header_guard.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import NamedTuple
from xml.etree.ElementTree import Element as XmlElement

import aiosmtplib
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import (
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_MAX_HEADER_FIELD_BYTES,
    HEADER_SIZE_REPLY,
    MIME_PARTS_REPLY,
    HeaderLimits,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
PEER = ("203.0.113.9", 4444)
REFUSED = "552 5.3.4 Header size exceeds fixed maximum size"


def _fold(name: str, size: int, width: int = 900) -> bytes:
    """A header field of about ``size`` bytes in lines of at most ``width`` (SMTP lines are at
    most 1000 bytes; a long header is folded)."""
    text = ("a" * (width - 2) + "\r\n ") * (size // width)
    return f"{name}: x\r\n {text}".encode().rstrip(b" ")


def _message(*extra: bytes, to: str = ALICE, body: bytes = b"hello\r\n") -> bytes:
    head = [f"From: sender@sender.example\r\nTo: {to}\r\nSubject: s".encode(), *extra]
    return b"\r\n".join(head) + b"\r\n\r\n" + body


def _over_field() -> bytes:
    """One 40 KB field: over the 32 KB per-field limit, far under the 256 KB block limit."""
    return _message(_fold("X-Pad", 40_000).rstrip(b"\r\n "))


def _over_block() -> bytes:
    """Fourteen 20 KB fields: every field is fine, the block (280 KB) is over 256 KB."""
    return _message(*[_fold(f"X-Pad{i}", 20_000).rstrip(b"\r\n ") for i in range(14)])


def _under() -> bytes:
    """A big but legal header: 25 KB in one field, 100 KB of fields in all."""
    return _message(*[_fold(f"X-Ok{i}", 25_000).rstrip(b"\r\n ") for i in range(4)])


def test_the_fixtures_are_what_they_say() -> None:
    limits = HeaderLimits()
    limits.check(_under())
    for raw in (_over_field(), _over_block()):
        with pytest.raises(ValueError):
            limits.check(raw)
    assert DEFAULT_MAX_HEADER_BYTES == 262144 and DEFAULT_MAX_HEADER_FIELD_BYTES == 32768
    assert REFUSED == HEADER_SIZE_REPLY


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ingress.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return made


def _stored_count(factory: sessionmaker[Session], role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return (
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Folder, Item.folder_id == Folder.id)
                .where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
            )
            or 0
        )


def _outbound_count(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return session.scalar(select(func.count()).select_from(OutboundMessage)) or 0


# --------------------------------------------------------------------------- #
# SMTP DATA
# --------------------------------------------------------------------------- #


def _session(auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = PEER  # ty: ignore[invalid-assignment]
    session.host_name = "mx.sender.example"
    if auth is not None:
        session.auth_data = auth
    return session


def _envelope(content: bytes, rcpts: tuple[str, ...] = (ALICE,)) -> Envelope:
    envelope = Envelope()
    envelope.mail_from = "sender@sender.example"
    envelope.rcpt_tos = list(rcpts)
    envelope.content = content
    return envelope


async def test_mx_data_over_a_header_limit_is_552_and_nothing_is_stored(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    for raw in (_over_field(), _over_block()):
        reply = await handler.handle_DATA(None, _session(), _envelope(raw))
        assert reply == REFUSED
    assert _stored_count(factory, SpecialFolder.INBOX) == 0
    assert _stored_count(factory, SpecialFolder.JUNK) == 0


async def test_mx_data_just_under_the_limits_is_accepted(factory: sessionmaker[Session]) -> None:
    handler = InboundHandler(factory)
    reply = await handler.handle_DATA(None, _session(), _envelope(_under()))
    assert reply.startswith("250")
    assert _stored_count(factory, SpecialFolder.INBOX) == 1


async def test_a_header_limit_from_the_config_is_honoured(factory: sessionmaker[Session]) -> None:
    raw = _message(_fold("X-Pad", 3_000).rstrip(b"\r\n "))
    assert (await InboundHandler(factory).handle_DATA(None, _session(), _envelope(raw))).startswith(
        "250"
    )
    tight = InboundHandler(factory, config=Config(max_header_bytes=2000))
    assert await tight.handle_DATA(None, _session(), _envelope(raw)) == REFUSED
    narrow = InboundHandler(factory, config=Config(max_header_field_bytes=2000))
    assert await narrow.handle_DATA(None, _session(), _envelope(raw)) == REFUSED


async def test_authenticated_submission_on_port_25_over_the_limit_is_552(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    reply = await handler.handle_DATA(
        None, _session(auth=ALICE), _envelope(_over_field(), ("bob@remote.example",))
    )
    assert reply == REFUSED
    assert _outbound_count(factory) == 0


async def test_msa_submission_over_the_limit_is_552(factory: sessionmaker[Session]) -> None:
    handler = MsaHandler(factory)
    server = SMTP(handler)
    reply = await handler.handle_DATA(
        server, _session(auth=ALICE), _envelope(_over_block(), ("bob@remote.example",))
    )
    assert reply == REFUSED
    assert _outbound_count(factory) == 0
    ok = await handler.handle_DATA(
        server,
        _session(auth=ALICE),
        _envelope(
            _message(b"Message-ID: <ok@example.com>", to="bob@remote.example"),
            ("bob@remote.example",),
        ),
    )
    assert ok.startswith("250")
    assert _outbound_count(factory) == 1
    tight = MsaHandler(factory, header_limits=HeaderLimits(max_bytes=20))
    assert await tight.handle_DATA(server, _session(auth=ALICE), _envelope(_message())) == REFUSED


async def test_the_552_reaches_the_sending_mta_on_the_wire(factory: sessionmaker[Session]) -> None:
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        _inbound_smtp_factory(InboundHandler(factory), None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False) as client:
            with pytest.raises(aiosmtplib.SMTPDataError) as caught:
                await client.sendmail("sender@sender.example", [ALICE], _over_block())
            assert caught.value.code == 552
            assert "5.3.4" in caught.value.message
            assert "Header size exceeds" in caught.value.message
            # the session is still good: a legal message goes through it
            await client.sendmail("sender@sender.example", [ALICE], _under())
    finally:
        server.close()
        await server.wait_closed()
    assert _stored_count(factory, SpecialFolder.INBOX) == 1


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


class _Ews(NamedTuple):
    factory: sessionmaker[Session]
    client: EwsClient
    http: TestClient


@pytest_asyncio.fixture
async def ews(factory: sessionmaker[Session]) -> AsyncIterator[_Ews]:
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield _Ews(factory, EwsClient(http, username=ALICE, password="pw"), http)
    finally:
        await http.close()


def _code(message: XmlElement) -> str:
    code = message.find(f"{{{NS_M}}}ResponseCode")
    assert code is not None and code.text is not None
    return code.text


def _own(raw: bytes) -> bytes:
    """``raw`` with a From the caller may use (a send is gated on the originator)."""
    return raw.replace(b"From: sender@sender.example", b"From: " + ALICE.encode(), 1).replace(
        b"To: " + ALICE.encode(), b"To: bob@remote.example", 1
    )


async def test_ews_create_item_mime_over_the_limit_is_message_size_exceeded(ews: _Ews) -> None:
    for disposition in ("SendOnly", "SaveOnly", "SendAndSaveCopy"):
        for raw in (_over_field(), _over_block()):
            (message,) = await ews.client.create_item(disposition, mime=_own(raw))
            assert message.get("ResponseClass") == "Error", disposition
            assert _code(message) == "ErrorMessageSizeExceeded"
    assert _outbound_count(ews.factory) == 0
    assert _stored_count(ews.factory, SpecialFolder.DRAFTS) == 0
    assert _stored_count(ews.factory, SpecialFolder.SENT) == 0


async def test_ews_create_item_mime_just_under_the_limit_is_accepted(ews: _Ews) -> None:
    (message,) = await ews.client.create_item("SaveOnly", mime=_own(_under()))
    assert message.get("ResponseClass") == "Success", _code(message)
    assert _stored_count(ews.factory, SpecialFolder.DRAFTS) == 1


async def test_ews_message_composed_from_a_huge_recipient_list_is_message_size_exceeded(
    ews: _Ews,
) -> None:
    # 1500 recipients written as one To header is about 50 KB: over the 32 KB field limit.
    recipients = [f"person{i:05d}@remote-host-name-for-test.example" for i in range(1500)]
    (message,) = await ews.client.create_item("SaveOnly", subject="s", body="b", to=recipients)
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorMessageSizeExceeded"
    ok = [f"p{i}@r.example" for i in range(200)]  # the 200 recipients Exchange allows is fine
    (fine,) = await ews.client.create_item("SaveOnly", subject="s", body="b", to=ok)
    assert fine.get("ResponseClass") == "Success", _code(fine)


async def test_ews_send_item_of_a_draft_over_the_limit_is_message_size_exceeded(
    ews: _Ews,
) -> None:
    # a draft that got in some other way (stored before the limit, say)
    with session_scope(ews.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        draft = deliver(session, mailbox, _own(_over_field()), folder_role=SpecialFolder.DRAFTS)
        item_id = encode_item_id(mailbox.id, draft.mid)
    (message,) = await ews.client.send_item(item_id)
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorMessageSizeExceeded"
    assert _outbound_count(ews.factory) == 0


async def test_ews_honours_a_header_limit_from_the_config(factory: sessionmaker[Session]) -> None:
    config = Config(max_header_bytes=1000)
    http = TestClient(TestServer(build_ews_app(factory, config=config)))
    await http.start_server()
    try:
        client = EwsClient(http, username=ALICE, password="pw")
        big = _own(_message(_fold("X-Pad", 3_000).rstrip(b"\r\n ")))
        (refused,) = await client.create_item("SaveOnly", mime=big)
        assert _code(refused) == "ErrorMessageSizeExceeded"
        (fine,) = await client.create_item("SaveOnly", mime=_own(_message()))
        assert fine.get("ResponseClass") == "Success"
    finally:
        await http.close()


# --------------------------------------------------------------------------- #
# EAS
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(factory: sessionmaker[Session]) -> AsyncIterator[tuple[EasClient, TestClient]]:
    http = TestClient(TestServer(build_eas_app(factory)))
    await http.start_server()
    try:
        yield EasClient(http, username=ALICE, password="pw"), http
    finally:
        await http.close()


def _status(response: Element | None) -> str | None:
    assert response is not None
    status = response.find("Status")
    assert status is not None
    return status.text


async def test_eas_send_mail_over_the_limit_is_status_120(
    eas: tuple[EasClient, TestClient], factory: sessionmaker[Session]
) -> None:
    client, _http = eas
    for index, raw in enumerate((_over_field(), _over_block())):
        reply = await client.send_mail(_own(raw), client_id=f"big-{index}")
        assert _status(reply) == "120"  # MailSubmissionFailed
    assert _outbound_count(factory) == 0
    fine = await client.send_mail(_own(_under()), client_id="fine-1")
    assert fine is None  # an empty 200: sent
    assert _outbound_count(factory) == 1


async def test_eas_smart_reply_and_forward_over_the_limit_are_refused_the_same_way(
    eas: tuple[EasClient, TestClient], factory: sessionmaker[Session]
) -> None:
    client, _http = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        source = deliver(session, mailbox, _message(b"Message-ID: <src@example.net>"))
        session.flush()
        folder = session.get(Folder, source.folder_id)
        assert folder is not None
        folder_id, item_id = str(folder.fid), str(source.mid)
    for command in ("SmartReply", "SmartForward"):
        request = Element("ComposeMail", command)
        request.add(Element("ComposeMail", "ClientId", text=f"c-{command}"))
        source_el = request.add(Element("ComposeMail", "Source"))
        source_el.add(Element("ComposeMail", "FolderId", text=folder_id))
        source_el.add(Element("ComposeMail", "ItemId", text=item_id))
        request.add(Element("ComposeMail", "Mime", data=_own(_over_block())))
        assert _status(await client.send(command, request)) == "120"
    assert _outbound_count(factory) == 0


async def test_eas_honours_a_header_limit_from_the_config(factory: sessionmaker[Session]) -> None:
    http = TestClient(TestServer(build_eas_app(factory, header_limits=HeaderLimits(max_bytes=500))))
    await http.start_server()
    try:
        client = EasClient(http, username=ALICE, password="pw")
        raw = _own(_message(_fold("X-Pad", 3_000).rstrip(b"\r\n ")))
        assert _status(await client.send_mail(raw, client_id="tight-1")) == "120"
        assert await client.send_mail(_own(_message()), client_id="tight-2") is None
    finally:
        await http.close()


def _drafts_folder_id(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DRAFTS.value,
            )
        )
        assert folder is not None
        return str(folder.fid)


async def test_eas_sync_mime_draft_over_the_limit_is_status_6(
    eas: tuple[EasClient, TestClient], factory: sessionmaker[Session]
) -> None:
    client, _http = eas
    fid = _drafts_folder_id(factory)
    key = (await client.sync(fid, "0")).find("SyncKey")
    assert key is not None and key.text is not None
    statuses = []
    for index, raw in enumerate((_over_field(), _under())):
        app = Element("AirSync", "ApplicationData")
        holder = app.add(Element("AirSyncBase", "Body"))
        holder.add(Element("AirSyncBase", "Type", text="4"))
        holder.add(Element("AirSyncBase", "Data", data=_own(raw)))
        result = await client.sync_add(fid, key.text, f"draft-{index}", app)
        responses = result.find("Responses")
        assert responses is not None
        add = responses.find("Add")
        assert add is not None
        status = add.find("Status")
        assert status is not None
        statuses.append(status.text)
        next_key = result.find("SyncKey")
        assert next_key is not None and next_key.text is not None
        key = next_key
    assert statuses == ["6", "1"]
    assert _stored_count(factory, SpecialFolder.DRAFTS) == 1


async def test_eas_sync_mime_draft_change_over_the_limit_is_status_6_and_changes_nothing(
    eas: tuple[EasClient, TestClient], factory: sessionmaker[Session]
) -> None:
    client, _http = eas
    fid = _drafts_folder_id(factory)
    key = (await client.sync(fid, "0")).find("SyncKey")
    assert key is not None and key.text is not None

    def mime_body(raw: bytes) -> Element:
        app = Element("AirSync", "ApplicationData")
        holder = app.add(Element("AirSyncBase", "Body"))
        holder.add(Element("AirSyncBase", "Type", text="4"))
        holder.add(Element("AirSyncBase", "Data", data=raw))
        return app

    first = await client.sync_add(
        fid, key.text, "draft-1", mime_body(_own(_message(b"Message-ID: <d1@example.com>")))
    )
    add = first.find("Responses")
    assert add is not None
    added = add.find("Add")
    assert added is not None
    server_id = added.find("ServerId")
    next_key = first.find("SyncKey")
    assert server_id is not None and server_id.text is not None
    assert next_key is not None and next_key.text is not None

    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id.text))
    change.add(mime_body(_own(_over_field())))
    result = await client.sync(fid, next_key.text, commands=commands, body_type=1)
    responses = result.find("Responses")
    assert responses is not None
    changed = responses.find("Change")
    assert changed is not None
    status = changed.find("Status")
    assert status is not None and status.text == "6"
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id.text)))
        assert item is not None and item.mime_blob is not None
        assert len(item.mime_blob) < 2000  # the draft is as it was


# --------------------------------------------------------------------------- #
# MIME entities over the limit -- every ingress, with the answer for a structure
# --------------------------------------------------------------------------- #

PARTS_REFUSED = "554 5.6.0 MIME structure exceeds the limit"


def _many_parts(count: int) -> bytes:
    """A multipart/mixed of ``count`` attachments (``count`` + 1 entities)."""
    head = (
        f"From: sender@sender.example\r\nTo: {ALICE}\r\nSubject: s\r\n"
        "Content-Type: multipart/mixed; boundary=B\r\n\r\n"
    ).encode()
    parts = b"".join(
        b"--B\r\nContent-Type: application/octet-stream; name=f%d.bin\r\n\r\nx\r\n" % i
        for i in range(count)
    )
    return head + parts + b"--B--\r\n"


def test_the_parts_fixtures_are_what_they_say() -> None:
    limits = HeaderLimits()
    limits.check(_many_parts(100))
    with pytest.raises(ValueError):
        limits.check(_many_parts(600))
    assert PARTS_REFUSED == MIME_PARTS_REPLY


async def test_mx_data_over_the_entity_limit_is_554_and_nothing_is_stored(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    assert await handler.handle_DATA(None, _session(), _envelope(_many_parts(600))) == PARTS_REFUSED
    assert _stored_count(factory, SpecialFolder.INBOX) == 0
    assert _stored_count(factory, SpecialFolder.JUNK) == 0
    ok = await handler.handle_DATA(None, _session(), _envelope(_many_parts(100)))
    assert ok.startswith("250")
    # the limit is configurable (and 0 switches it off)
    tight = InboundHandler(factory, config=Config(max_mime_parts=50))
    assert await tight.handle_DATA(None, _session(), _envelope(_many_parts(100))) == PARTS_REFUSED
    off = InboundHandler(factory, config=Config(max_mime_parts=0))
    assert (await off.handle_DATA(None, _session(), _envelope(_many_parts(600)))).startswith("250")


async def test_submission_over_the_entity_limit_is_554(factory: sessionmaker[Session]) -> None:
    rcpt = ("bob@remote.example",)
    raw = _many_parts(600).replace(b"From: sender@sender.example", b"From: " + ALICE.encode(), 1)
    port25 = await InboundHandler(factory).handle_DATA(
        None, _session(auth=ALICE), _envelope(raw, rcpt)
    )
    assert port25 == PARTS_REFUSED
    handler = MsaHandler(factory)
    msa = await handler.handle_DATA(SMTP(handler), _session(auth=ALICE), _envelope(raw, rcpt))
    assert msa == PARTS_REFUSED
    assert _outbound_count(factory) == 0


async def test_the_554_reaches_the_sending_mta_on_the_wire(factory: sessionmaker[Session]) -> None:
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        _inbound_smtp_factory(InboundHandler(factory), None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False) as client:
            with pytest.raises(aiosmtplib.SMTPDataError) as caught:
                await client.sendmail("sender@sender.example", [ALICE], _many_parts(600))
            assert caught.value.code == 554
            assert "5.6.0" in caught.value.message
            await client.sendmail("sender@sender.example", [ALICE], _many_parts(100))
    finally:
        server.close()
        await server.wait_closed()
    assert _stored_count(factory, SpecialFolder.INBOX) == 1


async def test_ews_create_item_over_the_entity_limit_is_message_size_exceeded(ews: _Ews) -> None:
    for disposition in ("SendOnly", "SaveOnly", "SendAndSaveCopy"):
        (message,) = await ews.client.create_item(disposition, mime=_own(_many_parts(600)))
        assert message.get("ResponseClass") == "Error", disposition
        assert _code(message) == "ErrorMessageSizeExceeded"
    assert _outbound_count(ews.factory) == 0
    assert _stored_count(ews.factory, SpecialFolder.DRAFTS) == 0
    (fine,) = await ews.client.create_item("SaveOnly", mime=_own(_many_parts(100)))
    assert fine.get("ResponseClass") == "Success", _code(fine)


async def test_eas_send_mail_over_the_entity_limit_is_status_120(
    eas: tuple[EasClient, TestClient], factory: sessionmaker[Session]
) -> None:
    client, _http = eas
    assert _status(await client.send_mail(_own(_many_parts(600)), client_id="parts-1")) == "120"
    assert _outbound_count(factory) == 0
    assert await client.send_mail(_own(_many_parts(100)), client_id="parts-2") is None
    assert _outbound_count(factory) == 1


async def test_eas_config_entity_limit_is_honoured(factory: sessionmaker[Session]) -> None:
    limits = HeaderLimits(max_parts=20)
    http = TestClient(TestServer(build_eas_app(factory, header_limits=limits)))
    await http.start_server()
    try:
        client = EasClient(http, username=ALICE, password="pw")
        assert _status(await client.send_mail(_own(_many_parts(30)), client_id="p-1")) == "120"
        assert await client.send_mail(_own(_many_parts(10)), client_id="p-2") is None
    finally:
        await http.close()


# --------------------------------------------------------------------------- #
# The header block of a PART or an embedded message is limited like the message's own
# --------------------------------------------------------------------------- #


def _wide_part() -> bytes:
    """A message whose second part has a 40 KB header field: the message's own header block is
    small and fine, and so is the whole of it by size."""
    return (
        f"From: sender@sender.example\r\nTo: {ALICE}\r\nSubject: s\r\n"
        "Content-Type: multipart/mixed; boundary=B\r\n\r\n"
        "--B\r\nContent-Type: text/plain\r\n\r\nhello\r\n"
        f"--B\r\nContent-Type: application/octet-stream\r\nX-Wide: {'a' * 40_000}\r\n\r\nAAAA\r\n"
        "--B--\r\n"
    ).encode()


def _embedded_messages(count: int) -> bytes:
    parts = "".join(
        f"--B\r\nContent-Type: message/rfc822\r\n\r\nFrom: i{i}@x.test\r\n\r\nx\r\n"
        for i in range(count)
    )
    return (
        f"From: sender@sender.example\r\nTo: {ALICE}\r\nSubject: s\r\n"
        f"Content-Type: multipart/mixed; boundary=B\r\n\r\n{parts}--B--\r\n"
    ).encode()


async def test_mx_data_with_a_part_header_over_the_limit_is_552(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    assert await handler.handle_DATA(None, _session(), _envelope(_wide_part())) == REFUSED
    assert _stored_count(factory, SpecialFolder.INBOX) == 0


async def test_mx_data_counts_an_embedded_message_as_an_entity(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    refused = await handler.handle_DATA(None, _session(), _envelope(_embedded_messages(300)))
    assert refused == PARTS_REFUSED  # 300 parts and 300 messages: 601 entities
    ok = await handler.handle_DATA(None, _session(), _envelope(_embedded_messages(100)))
    assert ok.startswith("250")


async def test_ews_refuses_a_part_header_over_the_limit(ews: _Ews) -> None:
    (message,) = await ews.client.create_item("SaveOnly", mime=_own(_wide_part()))
    assert _code(message) == "ErrorMessageSizeExceeded"
