"""EAS SmartReply/SmartForward threading-header fallback.

For minimal clients whose composed MIME omits In-Reply-To/References, the source
message's Message-ID is best-effort stamped as both before submit, so the reply
still threads. iOS composes its own headers, so this fires only for minimal
clients; any failure relays the original bytes untouched.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands.sendmail import _merge_forward_attachments, _thread_from_source
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Attachment,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from raw_fields import MICROSOFT_365_ID, OUTLOOK_ID, raw_fields

Fixture = tuple[sessionmaker[Session], TestClient]

_SOURCE_MSGID = "<src@example.com>"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _eas_client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _mailbox(session: Session, address: str) -> Mailbox:
    user = session.scalar(select(User).where(User.primary_address == address))
    assert user is not None
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _source_mime() -> bytes:
    return (
        b"From: someone@remote.example\r\nTo: alice@example.com\r\n"
        b"Subject: original\r\nMessage-ID: " + _SOURCE_MSGID.encode() + b"\r\n\r\nbody\r\n"
    )


_ATTACHMENT_NAME = "report.txt"
_ATTACHMENT_BYTES = b"attachment-bytes"


def _source_mime_with_attachment() -> bytes:
    message = EmailMessage()
    message["From"] = "someone@remote.example"
    message["To"] = "alice@example.com"
    message["Subject"] = "original"
    message["Message-ID"] = _SOURCE_MSGID
    message.set_content("body")
    message.add_attachment(
        _ATTACHMENT_BYTES, maintype="text", subtype="plain", filename=_ATTACHMENT_NAME
    )
    return message.as_bytes()


def _reply_mime(*, references: str | None = None, in_reply_to: str | None = None) -> bytes:
    lines = ["From: alice@example.com", "To: bob@example.com", "Subject: Re: original"]
    if in_reply_to is not None:
        lines.append(f"In-Reply-To: {in_reply_to}")
    if references is not None:
        lines.append(f"References: {references}")
    return ("\r\n".join(lines) + "\r\n\r\nreply\r\n").encode("utf-8")


def _seed_source(factory: sessionmaker[Session]) -> tuple[int, str | None]:
    with session_scope(factory) as session:
        alice = _mailbox(session, "alice@example.com")
        src = deliver(session, alice, _source_mime())
        return src.mid, src.conversation_id


def _seed_source_with_attachment(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        alice = _mailbox(session, "alice@example.com")
        src = deliver(session, alice, _source_mime_with_attachment())
        return src.mid


async def _smart(
    c: EasClient,
    command: str,
    item_id: str,
    mime: bytes,
    *,
    client_id: str = "c1",
    replace_mime: bool = False,
) -> Element | None:
    request = Element("ComposeMail", command)
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "ItemId", text=item_id))
    if replace_mime:
        request.add(Element("ComposeMail", "ReplaceMime"))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=mime))
    return await c.send(command, request)


def _folder_item(
    factory: sessionmaker[Session], address: str, role: SpecialFolder
) -> tuple[bytes, str | None]:
    with session_scope(factory) as session:
        box = _mailbox(session, address)
        folder = folder_by_role(session, box.id, role)
        assert folder is not None
        item = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert item is not None and item.mime_blob is not None
        return item.mime_blob, item.conversation_id


def _queued(factory: sessionmaker[Session]) -> bytes:
    """The one message queued for another server, as it is."""
    with session_scope(factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        return bytes(row.mime_blob)


# --- handler-level: the two inherit cases ----------------


async def test_smartreply_inherits_conversation(eas: Fixture) -> None:
    factory, client = eas
    mid, src_conv = _seed_source(factory)
    result = await _smart(_eas_client(client), "SmartReply", str(mid), _reply_mime())
    assert result is None  # empty 200, no 500
    bob_mime, bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    alice_mime, alice_conv = _folder_item(factory, "alice@example.com", SpecialFolder.SENT)
    assert parse_message(bob_mime).in_reply_to == _SOURCE_MSGID  # stamped headers
    assert parse_message(alice_mime).in_reply_to == _SOURCE_MSGID
    assert bob_conv == src_conv and alice_conv == src_conv  # one conversation


async def test_smartforward_inherits_conversation(eas: Fixture) -> None:
    factory, client = eas
    mid, src_conv = _seed_source(factory)
    result = await _smart(_eas_client(client), "SmartForward", str(mid), _reply_mime())
    assert result is None
    bob_mime, bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    _alice_mime, alice_conv = _folder_item(factory, "alice@example.com", SpecialFolder.SENT)
    assert parse_message(bob_mime).references == _SOURCE_MSGID
    assert bob_conv == src_conv and alice_conv == src_conv


async def test_smartreply_with_references_relayed_unmodified(eas: Fixture) -> None:
    factory, client = eas
    mid, _src_conv = _seed_source(factory)
    result = await _smart(
        _eas_client(client), "SmartReply", str(mid), _reply_mime(references="<client@x>")
    )
    assert result is None
    bob_mime, _bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    parsed = parse_message(bob_mime)
    assert parsed.references == "<client@x>"  # client's header kept
    assert parsed.in_reply_to is None  # nothing stamped
    assert _SOURCE_MSGID not in bob_mime.decode("latin-1")


@pytest.mark.parametrize("command", ["SmartReply", "SmartForward"])
@pytest.mark.parametrize(
    "ident",
    [
        pytest.param(MICROSOFT_365_ID, id="Microsoft 365"),
        pytest.param(OUTLOOK_ID, id="desktop Outlook, two at signs"),
    ],
)
async def test_the_stamp_is_the_very_id_of_the_source(
    eas: Fixture, ident: str, command: str
) -> None:
    """What goes to another server, compared as it stands in the bytes. One id was too long for a
    line and went as encoded words; the other was stored cut short, and nobody had sent it."""
    factory, client = eas
    source = _source_mime().replace(_SOURCE_MSGID.encode(), ident.encode())
    with session_scope(factory) as session:
        item = deliver(session, _mailbox(session, "alice@example.com"), source)
        mid, conversation = item.mid, item.conversation_id
    mime = _reply_mime().replace(b"bob@example.com", b"carol@remote.example")
    assert await _smart(_eas_client(client), command, str(mid), mime) is None
    wire = _queued(factory)
    assert raw_fields(wire, "In-Reply-To") == [ident]
    assert raw_fields(wire, "References") == [ident]
    assert _folder_item(factory, "alice@example.com", SpecialFolder.SENT) == (wire, conversation)


async def test_a_forward_with_the_originals_files_keeps_the_phones_own_ids(eas: Fixture) -> None:
    """The phone writes the fields itself, each on one line. To add the files of the original the
    server writes the whole message again."""
    factory, client = eas
    mid = _seed_source_with_attachment(factory)
    thread = f"<first@remote.example> {MICROSOFT_365_ID}"
    mime = _reply_mime(references=thread, in_reply_to=MICROSOFT_365_ID)
    mime = mime.replace(b"bob@example.com", b"carol@remote.example")
    assert await _smart(_eas_client(client), "SmartForward", str(mid), mime) is None
    wire = _queued(factory)
    assert [a.name for a in parse_message(wire).attachments] == [_ATTACHMENT_NAME]
    assert raw_fields(wire, "In-Reply-To") == [MICROSOFT_365_ID]
    assert raw_fields(wire, "References") == [thread]


# --- SmartForward server-side attachment inclusion (COVERAGE.md:114/289) ------


async def test_smartforward_merges_source_attachment(eas: Fixture) -> None:
    factory, client = eas
    mid = _seed_source_with_attachment(factory)
    result = await _smart(_eas_client(client), "SmartForward", str(mid), _reply_mime())
    assert result is None
    bob_mime, _bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    alice_mime, _alice_conv = _folder_item(factory, "alice@example.com", SpecialFolder.SENT)
    for mime in (bob_mime, alice_mime):
        attachments = parse_message(mime).attachments
        assert len(attachments) == 1
        assert attachments[0].name == _ATTACHMENT_NAME
        assert attachments[0].content == _ATTACHMENT_BYTES


async def test_smartreply_does_not_merge_attachment(eas: Fixture) -> None:
    # Parity: the merge is SmartForward-only, so the same source used via
    # SmartReply must NOT gain the attachment.
    factory, client = eas
    mid = _seed_source_with_attachment(factory)
    result = await _smart(_eas_client(client), "SmartReply", str(mid), _reply_mime())
    assert result is None
    bob_mime, _bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    assert parse_message(bob_mime).attachments == []


async def test_smartforward_no_source_attachments_relays_unchanged(eas: Fixture) -> None:
    factory, client = eas
    mid, _src_conv = _seed_source(factory)  # source has no attachments
    result = await _smart(_eas_client(client), "SmartForward", str(mid), _reply_mime())
    assert result is None  # no crash
    bob_mime, _bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    assert parse_message(bob_mime).attachments == []


async def test_smartforward_replace_mime_skips_merge(eas: Fixture) -> None:
    # [MS-ASCMD] ReplaceMime: the client's MIME is authoritative and REPLACES
    # the message — the server must not merge the source's attachments in
    # (MS-ASCMD S17_TC07_SmartForward_ReplaceMime).
    factory, client = eas
    mid = _seed_source_with_attachment(factory)
    result = await _smart(
        _eas_client(client), "SmartForward", str(mid), _reply_mime(), replace_mime=True
    )
    assert result is None
    bob_mime, _bob_conv = _folder_item(factory, "bob@example.com", SpecialFolder.INBOX)
    assert parse_message(bob_mime).attachments == []


# --- status paths unchanged by the refactor -----------------------------------


async def test_missing_source_status_150(eas: Fixture) -> None:
    _factory, client = eas
    result = await _smart(_eas_client(client), "SmartReply", "999999", _reply_mime())
    assert result is not None and result.tag == "SmartReply"
    status = result.find("Status")
    assert status is not None and status.text == "150"


async def test_previously_sent_status_118(eas: Fixture) -> None:
    factory, client = eas
    mid, _conv = _seed_source(factory)
    c = _eas_client(client)
    assert await _smart(c, "SmartReply", str(mid), _reply_mime(), client_id="dup") is None
    resend = await _smart(c, "SmartReply", str(mid), _reply_mime(), client_id="dup")
    assert resend is not None and resend.tag == "SmartReply"
    status = resend.find("Status")
    assert status is not None and status.text == "118"


# --- unit: the best-effort stamp helper ---------------------------------------


def test_thread_from_source_stamps_headerless() -> None:
    stamped = _thread_from_source(_reply_mime(), _SOURCE_MSGID)
    parsed = parse_message(stamped)
    assert parsed.in_reply_to == _SOURCE_MSGID
    assert parsed.references == _SOURCE_MSGID


def test_thread_from_source_passthrough_when_references_present() -> None:
    raw = _reply_mime(references="<client@x>")
    assert _thread_from_source(raw, _SOURCE_MSGID) == raw


def test_thread_from_source_passthrough_when_in_reply_to_present() -> None:
    raw = _reply_mime(in_reply_to="<client@x>")
    assert _thread_from_source(raw, _SOURCE_MSGID) == raw


def test_thread_from_source_best_effort_relays_on_failure() -> None:
    # A source msgid carrying CR/LF would raise on header assignment; the guard
    # relays the original bytes byte-identical instead of faulting the send.
    raw = _reply_mime()
    assert _thread_from_source(raw, "<a@x>\r\nBcc: evil@example.test") == raw


# --- unit: the SmartForward attachment-merge helper ----------------------------


def test_merge_forward_attachments_no_attachments_relays_unchanged() -> None:
    item = Item(mid=1)
    raw = _reply_mime()
    assert _merge_forward_attachments(raw, item) == raw


def _item_with_cr_lf_content_id() -> Item:
    item = Item(mid=7)
    item.attachments = [
        Attachment(
            attach_number=0,
            name="a.txt",
            content_type="text/plain",
            content_id="x@y\r\nBcc: evil@example.test",
            is_inline=False,
            content=b"data",
        )
    ]
    return item


def test_merge_forward_attachments_best_effort_relays_on_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # If re-attaching the stored attachments raises for any reason, the guard relays the client's
    # bytes untouched instead of faulting the send, but logs a warning (a silent failure here
    # would re-introduce the exact data loss this fixes). The attachment code now makes every
    # header value safe, so no stored value can make it raise: patch the name sendmail.py looks
    # up to force the failure the guard exists for. (The merge attaches the
    # files through compose.AttachedFiles, the lean composer, and no longer through
    # append_attachments(); the premise of the test, a failure inside the attaching, is the same.)
    def _boom(*_args: object, **_kwargs: object) -> bool:
        raise ValueError("cannot attach")

    monkeypatch.setattr("pyexchangeserver.eas.commands.sendmail.AttachedFiles", _boom)
    item = _item_with_cr_lf_content_id()
    raw = _reply_mime()
    with caplog.at_level(logging.WARNING):
        result = _merge_forward_attachments(raw, item)
    assert result == raw
    assert "SmartForward attachment merge failed" in caplog.text


def _item_with_one_stored_attachment() -> Item:
    item = Item(mid=8)
    item.attachments = [
        Attachment(
            attach_number=0,
            name="a.txt",
            content_type="text/plain",
            is_inline=False,
            content=b"data",
        )
    ]
    return item


def test_merge_forward_attachments_keeps_the_text_of_a_mime_with_no_content_type() -> None:
    # A client MIME with no Content-* header at all means text/plain (RFC 2045 5.2); the standard
    # library used to drop such a body when it went multipart, so the forward lost its text.
    raw = (
        b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Fwd: original\r\n"
        b"MIME-Version: 1.0\r\n\r\nforwarded words\r\n"
    )

    result = _merge_forward_attachments(raw, _item_with_one_stored_attachment())

    parsed = BytesParser(policy=SMTP).parsebytes(result)
    body, attachment = parsed.iter_parts()  # the text first, then the stored attachment
    assert body.get_content_type() == "text/plain"
    assert body.get_content().strip() == "forwarded words"
    assert attachment.get_filename() == "a.txt"
    assert attachment.get_content() == "data"


def test_merge_forward_attachments_keeps_a_declared_charset_and_8bit_text() -> None:
    raw = (
        b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Fwd: original\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        + "caf\u00e9 \u2014 forwarded\r\n".encode("utf-8")
    )

    result = _merge_forward_attachments(raw, _item_with_one_stored_attachment())

    parsed = BytesParser(policy=SMTP).parsebytes(result)
    body, attachment = parsed.iter_parts()
    assert body.get_content_type() == "text/plain"
    assert body.get_content_charset() == "utf-8"
    assert body.get_content().strip() == "caf\u00e9 \u2014 forwarded"
    assert attachment.get_filename() == "a.txt"


def test_merge_forward_attachments_keeps_the_text_when_only_the_appointment_is_attached() -> None:
    # The calendar attachment goes through its own add_attachment call, not append_attachments.
    raw = (
        b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Fwd: meeting\r\n"
        b"MIME-Version: 1.0\r\n\r\nsee the invite\r\n"
    )
    vcalendar = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"

    result = _merge_forward_attachments(raw, Item(mid=9), calendar=(vcalendar, "REQUEST"))

    parsed = BytesParser(policy=SMTP).parsebytes(result)
    body, invite = parsed.iter_parts()
    assert body.get_content_type() == "text/plain"
    assert body.get_content().strip() == "see the invite"
    assert invite.get_filename() == "invite.ics"


def test_merge_forward_attachments_neutralises_line_breaks_in_a_stored_content_id() -> None:
    # A stored Content-ID carrying CR/LF used to make the merge fail; header_safe() now turns the
    # line break into a space, so the merge succeeds and the text after it is not a header.
    item = _item_with_cr_lf_content_id()
    raw = _reply_mime()

    result = _merge_forward_attachments(raw, item)

    assert result != raw
    parsed = BytesParser(policy=SMTP).parsebytes(result)
    parts = list(parsed.walk())
    (attachment,) = [part for part in parts if part.get_filename() == "a.txt"]
    assert attachment.get_payload(decode=True) == b"data"
    assert all(part["Bcc"] is None for part in parts)  # no Bcc header, top level or in any part
    for part in parts:  # nor a raw line starting "Bcc:" in any part's header block
        header_block = part.as_bytes(policy=SMTP).split(b"\r\n\r\n", 1)[0]
        assert not [ln for ln in header_block.splitlines() if ln.lower().startswith(b"bcc:")]
