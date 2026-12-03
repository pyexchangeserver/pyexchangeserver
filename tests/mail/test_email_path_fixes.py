"""Regressions for the email-path review fixes (security + correctness)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.submission import _prepare_for_transmission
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

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def two_users(tmp_path: Path) -> AsyncIterator[Fixture]:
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


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None
    return node.text


async def test_attachment_fetch_is_mailbox_scoped(two_users: Fixture) -> None:
    factory, client = two_users
    # Give Bob an attachment; Alice must not be able to fetch it by guessing mid.
    with session_scope(factory) as session:
        from pyexchangeserver.store import User

        bob = session.scalar(select(User).where(User.primary_address == "bob@example.com"))
        assert bob is not None
        bob_mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == bob.id))
        assert bob_mailbox is not None
        msg = EmailMessage()
        msg["From"] = "x@y.net"
        msg["To"] = "bob@example.com"
        msg["Subject"] = "secret"
        msg.set_content("body")
        msg.add_attachment(
            b"bob-secret", maintype="application", subtype="octet-stream", filename="s.bin"
        )
        item = deliver(session, bob_mailbox, msg.as_bytes())
        bob_mid = item.mid

    alice = EasClient(client, username="alice@example.com", password="pw")
    fetch = await alice.fetch_attachment(f"{bob_mid}:0")
    # Alice's mailbox has no such attachment -> not found, not Bob's bytes.
    assert _text(fetch, "Status") == "15"


def test_bcc_is_stripped_but_still_a_recipient() -> None:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Bcc"] = "secret@remote.example"
    msg.set_content("hi")
    wire, recipients = _prepare_for_transmission(msg.as_bytes(), "example.com")
    assert "secret@remote.example" in recipients  # still delivered
    assert b"secret@remote.example" not in wire  # but not disclosed in the message
    assert b"Bcc" not in wire


def test_prepare_for_transmission_is_byte_identical_when_nothing_to_change() -> None:
    """A message that already carries a Date and a Message-ID and no Bcc/
    Resent-Bcc must come back byte-IDENTICAL, not merely equal — the
    counterpart, one function above in smtp/submission.py, of
    ``enforce_send_identity``'s own "already-authorized path returns raw
    byte-identical — the message is re-serialized only when a header
    actually changes" contract.

    This is load-bearing, not a micro-optimization: every ``submit()``
    caller routes through here BEFORE ``_arc_seal``, including a rule-driven
    redirect (``rules/engine.py::_redirect_item``), which already builds its
    resend byte-for-byte (via ``_stamp_auto_submitted``) specifically so an
    original DKIM signature survives the hop. An unconditional parse+
    ``as_bytes()`` round trip here would silently undo that upstream work —
    a received message being redirected always already has a Date and a
    Message-ID and normally no Bcc, so this byte-identical branch is the
    COMMON case on that path, not an edge case.
    """
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Date"] = "Tue, 04 Aug 2026 12:00:00 +0000"
    msg["Message-ID"] = "<already-there@example.com>"
    msg.set_content("hi")
    # Serialize with CRLF endings, as a message arriving off SMTP DATA always
    # has. EmailMessage.as_bytes() defaults to bare LF, which legitimately DOES
    # need normalizing before the wire (RFC 5321 requires CRLF) and so correctly
    # takes the re-serializing branch — asserting byte-identity on a bare-LF
    # fixture would be asserting a bug. The redirect path this test protects
    # reads its bytes from the stored ``mime_blob``, i.e. already CRLF.
    raw = msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))

    wire, recipients = _prepare_for_transmission(raw, "example.com")

    assert wire is raw  # the SAME object, not just equal bytes — no re-serialize ran
    assert recipients == ["carol@remote.example"]


def test_prepare_for_transmission_resent_bcc_still_takes_the_stripping_branch() -> None:
    """``Resent-Bcc`` alone (no plain ``Bcc``) must still be enough to route
    into the re-serializing/stripping branch — the byte-identical fast path
    above must not "optimize away" the one case (a blind-copy header
    present) it exists to keep on the mutating branch."""
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "carol@remote.example"
    msg["Resent-Bcc"] = "secret@remote.example"
    msg["Date"] = "Tue, 04 Aug 2026 12:00:00 +0000"
    msg["Message-ID"] = "<already-there@example.com>"
    msg.set_content("hi")
    raw = msg.as_bytes()

    wire, _recipients = _prepare_for_transmission(raw, "example.com")

    assert wire is not raw
    assert b"Resent-Bcc" not in wire
    assert b"secret@remote.example" not in wire


def test_naive_date_does_not_crash_delivery(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'd.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        raw = (
            b"From: x@y.net\r\nTo: alice@example.com\r\n"
            b"Date: Wed, 09 Jul 2026 12:00:00 -0000\r\nSubject: naive\r\n\r\nbody\r\n"
        )
        item = deliver(session, mailbox, raw)  # must not raise
        assert item.date_sent is not None and item.date_sent.tzinfo is not None


def test_rfc822_attachment_keeps_sub_message_bytes() -> None:
    # A forwarded .eml is a message/rfc822 part whose payload is a nested
    # Message, not bytes; the projection must serialize it, not store 0 bytes.
    inner = EmailMessage()
    inner["From"] = "orig@remote.example"
    inner["To"] = "alice@example.com"
    inner["Subject"] = "the original"
    inner.set_content("original body")

    outer = EmailMessage()
    outer["From"] = "fwd@remote.example"
    outer["To"] = "alice@example.com"
    outer["Subject"] = "Fwd: the original"
    outer.set_content("see attached")
    outer.add_attachment(inner, filename="forwarded.eml")

    parsed = parse_message(outer.as_bytes())
    assert len(parsed.attachments) == 1
    att = parsed.attachments[0]
    assert att.content_type == "message/rfc822"
    assert att.name == "forwarded.eml"
    assert len(att.content) > 0
    reparsed = parse_message(att.content)
    assert reparsed.subject == "the original"
    assert reparsed.body_text is not None and "original body" in reparsed.body_text


def test_tnef_attachment_warns_and_is_stored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # TNEF ([MS-OXTNEF]) has no unwrap parser (declined by design); delivery must
    # store the winmail.dat part as-is but warn loudly with sender and subject.
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 't.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    msg = EmailMessage()
    msg["From"] = "outlook-user@remote.example"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "rich text meeting notes"
    msg.set_content("see winmail.dat")
    msg.add_attachment(
        b"\x78\x9f\x3e\x22tnef-blob",
        maintype="application",
        subtype="ms-tnef",
        filename="winmail.dat",
    )
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        with caplog.at_level("WARNING", logger="pyexchangeserver.delivery"):
            item = deliver(session, mailbox, msg.as_bytes())
        # The part is stored unchanged — detection must not drop or alter it.
        assert len(item.attachments) == 1
        att = item.attachments[0]
        assert att.name == "winmail.dat"
        assert att.content_type == "application/ms-tnef"
        assert att.content == b"\x78\x9f\x3e\x22tnef-blob"
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert "TNEF" in text
    assert "outlook-user@remote.example" in text
    # No mail content in a log line, so not the Subject; the message is named by a hash of
    # its Message-ID, and this one has none, which the line says.
    assert "rich text meeting notes" not in text
    assert "message (no Message-ID)" in text


def test_tnef_filename_fallback_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # Some gateways relabel the part application/octet-stream; the case-insensitive
    # WINMAIL.DAT filename fallback must still fire.
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'f.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    msg = EmailMessage()
    msg["From"] = "x@y.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "relabeled"
    msg.set_content("body")
    msg.add_attachment(
        b"tnef", maintype="application", subtype="octet-stream", filename="WINMAIL.DAT"
    )
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        with caplog.at_level("WARNING", logger="pyexchangeserver.delivery"):
            deliver(session, mailbox, msg.as_bytes())
    assert any(r.levelname == "WARNING" and "TNEF" in r.getMessage() for r in caplog.records)


def test_unknown_charset_does_not_crash() -> None:
    raw = (
        b"From: x@y.net\r\nTo: a@b.net\r\nSubject: bad\r\n"
        b'Content-Type: text/plain; charset="x-unknown-charset"\r\n\r\n'
        b"\xa1\xa2body\r\n"
    )
    parsed = parse_message(raw)  # must not raise LookupError
    assert parsed.body_text is not None


def test_inbound_case_insensitive_and_deduped(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'i.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    handler = InboundHandler(factory)
    assert handler._is_local("Alice@Example.COM") is True  # case-insensitive

    raw = b"From: x@y.net\r\nTo: alice@example.com\r\nSubject: once\r\n\r\nbody\r\n"
    keys = handler._deliver(["alice@example.com", "ALICE@example.com"], raw)
    assert len(keys) == 1  # two RCPTs, one mailbox -> delivered once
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


async def test_empty_sync_body_returns_status_13(two_users: Fixture) -> None:
    _factory, client = two_users
    alice = EasClient(client, username="alice@example.com", password="pw")
    response = await alice.send("Sync", None)
    assert response is not None
    assert _text(response, "Status") == "13"


async def test_sync_suppresses_deletes_on_resync(two_users: Fixture) -> None:
    factory, client = two_users
    with session_scope(factory) as session:
        from pyexchangeserver.store import User, delete_item

        alice = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert alice is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == alice.id))
        assert mailbox is not None
        m = EmailMessage()
        m["From"] = "x@y.net"
        m["To"] = "alice@example.com"
        m["Subject"] = "doomed"
        m.set_content("x")
        item = deliver(session, mailbox, m.as_bytes())
        delete_item(session, item)  # leaves a tombstone in the inbox
        fid = str(
            session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.INBOX.value,
                )
            )
        )

    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync_poll(fid, key, body_type=1)
    # No Delete for a never-seen ServerId on the from-scratch sync; with the
    # tombstone suppressed there is nothing to report at all, so the server
    # answers with the empty no-changes response ([MS-ASCMD] R656).
    assert result is None


async def test_mime_body_type4_is_inline_string(two_users: Fixture) -> None:
    # Type-4 (MIME) Body Data is a WBXML inline string, NOT OPAQUE: the Interop
    # client decodes OPAQUE into a CDATA section and then strips the CDATA
    # wrapper before deserializing, so raw MIME carrying '<' (a numeric
    # Message-ID, an <addr>) would parse as markup ([MS-ASCMD] S19_TC18/TC44).
    # An inline string is XML-escaped on decode and round-trips.
    factory, client = two_users
    with session_scope(factory) as session:
        from pyexchangeserver.store import User

        alice = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert alice is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == alice.id))
        assert mailbox is not None
        m = EmailMessage()
        m["From"] = "x@y.net"
        m["To"] = "alice@example.com"
        m["Subject"] = "mime"
        m["Message-ID"] = "<17999.42@y.net>"  # numeric, digit-leading: the S19_TC18 hazard
        m.set_content("raw content")
        deliver(session, mailbox, m.as_bytes())
        fid = str(
            session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.INBOX.value,
                )
            )
        )
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=4)  # MIME
    commands = result.find("Commands")
    assert commands is not None
    add = commands.find("Add")
    assert add is not None
    app = add.find("ApplicationData")
    assert app is not None
    body = app.find("Body")
    assert body is not None
    data = body.find("Data")
    assert data is not None
    assert data.data is None  # NOT an OPAQUE byte run
    assert data.text is not None  # carried as an inline string
    assert "raw content" in data.text
    assert "<17999.42@y.net>" in data.text  # the full MIME, angle brackets and all


def test_send_mail_dedup_relies_on_null_client_id(two_users: Fixture) -> None:
    # Two SendMails with no ClientId must both queue (NULLs are distinct in SQLite).
    factory, _client = two_users
    with session_scope(factory) as session:
        from pyexchangeserver.smtp.submission import submit

        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        raw = b"From: alice@example.com\r\nTo: c@remote.example\r\nSubject: x\r\n\r\nhi\r\n"
        submit(session, mailbox, raw, client_id=None, device_id=None, save_to_sent=False)
        submit(session, mailbox, raw, client_id=None, device_id=None, save_to_sent=False)
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 2
