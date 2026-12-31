"""SMTP inbound and outbound hygiene.

* The SMTP server that makes final delivery writes the envelope sender into the message as
  ``Return-Path`` (RFC 5321 section 4.4), ``<>`` for a bounce, so the null-sender loop guards of the
  OOF engine and the inbox-rule forward are no longer dead: a simple MTA's bounce, with neither
  ``Auto-Submitted`` nor ``multipart/report``, is neither auto-replied nor auto-forwarded.
* Meeting traffic (iMIP REQUEST / REPLY / CANCEL / COUNTER) draws no OOF reply.
* A retried SMTP delivery of the same message is filed once.
* DKIM signs the standard header set (From over-signed), case-duplicate recipients collapse
  and the DSN is a proper multipart/report.

Every test drives the real handlers over a per-test database; nothing leaves the process (the relay
queue rows are read, never sent).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from uuid import uuid4

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.smtp import inbound
from pyexchangeserver.smtp.inbound import InboundHandler, stamp_return_path
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

OWNER = "alice@example.com"
SENDER = "carol@remote.example"
FORWARD_TO = "dave@forward.example"
#: A bounce's From that is no MAILER-DAEMON: only the null envelope sender marks it automatic.
BOUNCER = "mail-system@mx.remote.example"
SRS_SECRET = "b12-srs-secret"
OUR_DOMAIN = "example.com"


@pytest.fixture(autouse=True)
def _users(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
        create_user(session, "bob@example.com", "pw", display_name="Bob Example")


@pytest.fixture
def authenticated_mx(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> InboundHandler:
    """Authenticated test senders so the loop-suppression checks decide each reply."""
    monkeypatch.setattr(inbound, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound, "_default_dmarc_resolver", lambda name: None)
    return InboundHandler(factory, config=Config(inbound_auth_enabled=True))


def _smtp_session() -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
    session.host_name = "relay.remote.example"
    return session


def _message(
    *,
    sender: str = SENDER,
    to: str = OWNER,
    subject: str = "A question",
    message_id: str | None = None,
    headers: dict[str, str] | None = None,
    body: str = "Hello there",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = message_id or f"<{uuid4().hex}@remote.example>"
    for name, value in (headers or {}).items():
        msg[name] = value
    msg.set_content(body)
    return msg.as_bytes()


async def _smtp(
    handler: InboundHandler,
    content: bytes,
    *,
    mail_from: str = SENDER,
    rcpts: tuple[str, ...] = (OWNER,),
) -> str:
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.content = content
    for rcpt in rcpts:
        assert await handler.handle_RCPT(None, _smtp_session(), envelope, rcpt, []) == "250 OK"
    return str(await handler.handle_DATA(None, _smtp_session(), envelope))


def _mailbox(session: Session, address: str = OWNER) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _inbox(
    factory: sessionmaker[Session], address: str = OWNER, role: SpecialFolder = SpecialFolder.INBOX
) -> list[bytes]:
    """The stored MIME of every message in the folder, oldest first."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        items = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.mid))
        return [item.mime_blob or b"" for item in items]


def _enable_oof(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        owner = user_by_address(session, OWNER)
        assert owner is not None
        session.add(
            OofSettings(
                user_id=owner.id,
                state=OofState.ENABLED,
                internal_reply="Away (internal).",
                external_reply="Away (external).",
                internal_enabled=True,
                internal_body_type="TEXT",
                external_body_type="TEXT",
                external_audience="all",
                activation_id=1,
            )
        )


@dataclass(frozen=True)
class Queued:
    """One message queued for the relay (read, never sent)."""

    envelope_from: str
    envelope_to: list[str]
    mime_blob: bytes


def _outbound(factory: sessionmaker[Session]) -> list[Queued]:
    with session_scope(factory) as session:
        return [
            Queued(row.envelope_from, json.loads(row.envelope_to), row.mime_blob)
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def _add_forward_rule(factory: sessionmaker[Session], *, action: str = "forward") -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id=uuid4().hex,
                display_name="forward everything",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{action: [FORWARD_TO]}]),
            )
        )


# --------------------------------------------------------------------------- #
# Return-Path at final delivery
# --------------------------------------------------------------------------- #


def test_return_path_is_the_envelope_sender_and_the_topmost_header() -> None:
    stamped = stamp_return_path(b"Subject: hi\r\n\r\nbody\r\n", "bounce@sender.example")
    assert stamped == b"Return-Path: <bounce@sender.example>\r\nSubject: hi\r\n\r\nbody\r\n"


@pytest.mark.parametrize("null_sender", ["", "<>", " <> "])
def test_a_null_sender_is_return_path_null(null_sender: str) -> None:
    """aiosmtpd gives MAIL FROM:<> to the handler as the literal ``<>``; both mean null."""
    assert stamp_return_path(b"Subject: hi\r\n\r\nx", null_sender).startswith(
        b"Return-Path: <>\r\nSubject: hi"
    )


def test_an_address_in_angle_brackets_is_not_wrapped_twice() -> None:
    assert stamp_return_path(b"S: x\r\n\r\n", "<a@b.example>").startswith(
        b"Return-Path: <a@b.example>\r\n"
    )


def test_the_senders_own_return_path_is_replaced_not_trusted() -> None:
    original = (
        b"return-path: <>\r\nSubject: hi\r\nReturn-Path: <forged@evil.example>\r\n"
        b"  continued\r\nReturn-Path-Other: keep\r\n\r\nbody\r\n"
    )
    stamped = stamp_return_path(original, "real@sender.example")
    assert stamped.count(b"Return-Path: <") == 1
    assert stamped.startswith(b"Return-Path: <real@sender.example>\r\nSubject: hi\r\n")
    assert b"forged" not in stamped and b"continued" not in stamped
    assert b"Return-Path-Other: keep" in stamped  # a different field is not touched
    assert stamped.endswith(b"\r\n\r\nbody\r\n")


def test_nothing_known_about_the_sender_writes_no_header_but_still_drops_theirs() -> None:
    assert stamp_return_path(b"Return-Path: <>\r\nSubject: hi\r\n\r\nx", None) == (
        b"Subject: hi\r\n\r\nx"
    )


def test_line_breaks_in_the_envelope_sender_cannot_inject_headers() -> None:
    stamped = stamp_return_path(b"Subject: hi\r\n\r\nx", "a@b.example\r\nBcc: victim@x.example")
    assert stamped.split(b"\r\n")[0].startswith(b"Return-Path: <a@b.example")
    assert b"\r\nBcc:" not in stamped


async def test_final_delivery_stamps_the_envelope_sender(factory: sessionmaker[Session]) -> None:
    handler = InboundHandler(factory)
    await _smtp(handler, _message(), mail_from="bounces+x@mailer.remote.example")
    (blob,) = _inbox(factory)
    assert blob.startswith(b"Return-Path: <bounces+x@mailer.remote.example>\r\n")


async def test_a_bounce_is_stamped_return_path_null(factory: sessionmaker[Session]) -> None:
    handler = InboundHandler(factory)
    await _smtp(handler, _message(sender="MAILER-DAEMON@mx.remote.example"), mail_from="<>")
    (blob,) = _inbox(factory)
    assert blob.startswith(b"Return-Path: <>\r\n")


async def test_a_forged_null_return_path_does_not_survive_delivery(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    await _smtp(handler, _message(headers={"Return-Path": "<>"}), mail_from=SENDER)
    (blob,) = _inbox(factory)
    stored = message_from_bytes(blob)
    assert stored.get_all("Return-Path") == [f"<{SENDER}>"]


async def test_the_stored_message_still_verifies_its_dkim_signature(
    factory: sessionmaker[Session],
) -> None:
    """The Return-Path is prepended, never inserted into the signed headers: a signature made
    over the original message verifies over the stored one."""
    import dkim
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    import base64

    record = b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)
    original = _message()
    signed = dkim.sign(original, b"sel", b"remote.example", pem) + original
    handler = InboundHandler(factory)
    await _smtp(handler, signed, mail_from=SENDER)
    (blob,) = _inbox(factory)
    assert dkim.verify(blob, dnsfunc=lambda name, timeout=5: record)


async def test_a_bounce_without_auto_submitted_draws_no_oof_reply(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    """A simple MTA's bounce: no Auto-Submitted, no multipart/report -- only the null sender says
    it is automatic. Before the Return-Path was written, OOF answered it."""
    _enable_oof(factory)
    await _smtp(authenticated_mx, _message(sender=BOUNCER), mail_from="<>")
    assert _outbound(factory) == []
    assert len(_inbox(factory)) == 1  # the bounce itself is delivered


async def test_the_same_message_from_a_real_sender_still_draws_the_reply(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    _enable_oof(factory)
    await _smtp(authenticated_mx, _message(), mail_from=SENDER)
    (row,) = _outbound(factory)
    assert row.envelope_to == [SENDER]


async def test_a_forged_return_path_cannot_silence_the_oof_for_a_real_sender(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    """The header is the envelope's word, not the sender's: a message that merely CLAIMS a null
    Return-Path from a real envelope sender is answered as any other."""
    _enable_oof(factory)
    await _smtp(authenticated_mx, _message(headers={"Return-Path": "<>"}), mail_from=SENDER)
    assert len(_outbound(factory)) == 1


async def test_a_bounce_is_not_auto_forwarded_by_a_rule(factory: sessionmaker[Session]) -> None:
    _add_forward_rule(factory)
    handler = InboundHandler(factory)
    await _smtp(handler, _message(sender=BOUNCER), mail_from="<>")
    assert _outbound(factory) == []
    assert len(_inbox(factory)) == 1


async def test_ordinary_mail_is_still_forwarded_by_the_rule(factory: sessionmaker[Session]) -> None:
    _add_forward_rule(factory)
    handler = InboundHandler(factory)
    await _smtp(handler, _message(), mail_from=SENDER)
    (row,) = _outbound(factory)
    assert row.envelope_to == [FORWARD_TO]


async def test_a_redirect_resends_the_message_without_the_stored_return_path(
    factory: sessionmaker[Session],
) -> None:
    """The stored copy carries OUR Return-Path (the original envelope sender); the redirected one
    leaves under an SRS envelope, so the header is dropped from what is resent."""
    _add_forward_rule(factory, action="redirect")
    config = Config(srs_secret=SRS_SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, config=config)
    await _smtp(handler, _message(), mail_from=SENDER)
    (stored,) = _inbox(factory)
    assert stored.startswith(b"Return-Path: <carol@remote.example>\r\n")
    (row,) = _outbound(factory)
    assert row.envelope_from.startswith("SRS0=")
    relayed = message_from_bytes(row.mime_blob)
    assert relayed.get_all("Return-Path") is None
    assert relayed["Auto-Submitted"] == "auto-forwarded"


async def test_the_srs_relay_of_a_bounce_is_not_stamped(factory: sessionmaker[Session]) -> None:
    """A pure relay (a bounce for an SRS address we minted) is not a final delivery."""
    from pyexchangeserver.smtp.srs import srs_forward

    config = Config(srs_secret=SRS_SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, config=config)
    wrapped = srs_forward("orig@ext.example", OUR_DOMAIN, SRS_SECRET)
    rcpt = f"{wrapped.split('@', 1)[0]}@{OUR_DOMAIN}"
    content = _message(sender="MAILER-DAEMON@mx.remote.example", to=rcpt)
    await _smtp(handler, content, mail_from="<>", rcpts=(rcpt,))
    (row,) = _outbound(factory)
    assert row.mime_blob == content


# --------------------------------------------------------------------------- #
# No OOF reply to meeting traffic
# --------------------------------------------------------------------------- #


def _meeting_mail(method: str, *, sender: str = SENDER) -> bytes:
    organizer = Party(email=SENDER, name="Carol")
    attendee = Party(email=OWNER, name="Alice", partstat="ACCEPTED")
    vcalendar = build_vcalendar(
        uid="oof-uid",
        dtstamp="20261001T000000Z",
        dtstart="20261020T150000Z",
        dtend="20261020T160000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[attendee],
        method=method,
    )
    return build_meeting_email(
        organizer=Party(email=sender, name="Carol"),
        attendees=[attendee],
        subject=f"{method}: Design review",
        vcalendar=vcalendar,
        method=method,
    )


@pytest.mark.parametrize("method", ["REQUEST", "REPLY", "CANCEL", "COUNTER"])
async def test_meeting_traffic_draws_no_oof_reply(
    factory: sessionmaker[Session], authenticated_mx: InboundHandler, method: str
) -> None:
    _enable_oof(factory)
    await _smtp(authenticated_mx, _meeting_mail(method), mail_from=SENDER)
    assert _outbound(factory) == []
    assert len(_inbox(factory)) == 1


async def test_an_invite_a_local_organizer_sends_draws_no_internal_oof_reply(
    factory: sessionmaker[Session],
) -> None:
    """The internal path: bob invites alice, who is out of office. No reply lands in bob's Inbox."""
    from pyexchangeserver.delivery import deliver

    _enable_oof(factory)
    with session_scope(factory) as session:
        deliver(session, _mailbox(session), _meeting_mail("REQUEST", sender="bob@example.com"))
    assert _inbox(factory, "bob@example.com") == []


async def test_a_forwarded_invite_that_filed_as_mail_is_held_back_too(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    """A scheduling message from someone who is not its organizer files as plain mail (calendar
    part intact). It is still meeting traffic: no OOF reply."""
    _enable_oof(factory)
    await _smtp(
        authenticated_mx,
        _meeting_mail("REQUEST", sender="mallory@remote.example"),
        mail_from=SENDER,
    )
    assert _outbound(factory) == []


async def test_a_plain_calendar_attachment_is_not_meeting_traffic(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    """An .ics with no METHOD (an exported event) is an ordinary attachment: OOF still answers."""
    _enable_oof(factory)
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["To"] = OWNER
    msg["Subject"] = "My calendar"
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    msg.set_content("see attached")
    msg.add_attachment(
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:x\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        maintype="text",
        subtype="calendar",
        filename="export.ics",
    )
    await _smtp(authenticated_mx, msg.as_bytes(), mail_from=SENDER)
    assert len(_outbound(factory)) == 1


async def test_ordinary_mail_from_the_same_sender_is_still_answered(
    factory: sessionmaker[Session],
    authenticated_mx: InboundHandler,
) -> None:
    _enable_oof(factory)
    await _smtp(authenticated_mx, _message(), mail_from=SENDER)
    assert len(_outbound(factory)) == 1


@pytest.mark.parametrize(
    "sender",
    [
        "MAILER-DAEMON@mx.remote.example",
        "postmaster@remote.example",
        "dev-request@lists.remote.example",
        "owner-dev@lists.remote.example",
        "dev-owner@lists.remote.example",
        "bounces-1234@lists.remote.example",
    ],
)
async def test_system_and_list_manager_senders_draw_no_oof_reply(
    factory: sessionmaker[Session], authenticated_mx: InboundHandler, sender: str
) -> None:
    _enable_oof(factory)
    await _smtp(authenticated_mx, _message(sender=sender), mail_from=SENDER)
    assert _outbound(factory) == []


# --------------------------------------------------------------------------- #
# A retried delivery is filed once
# --------------------------------------------------------------------------- #


def _folder_blobs(factory: sessionmaker[Session], role: SpecialFolder, address: str = OWNER) -> int:
    return len(_inbox(factory, address, role))


def test_the_digest_ignores_trace_headers_and_nothing_else() -> None:
    from pyexchangeserver.smtp.duplicates import content_digest, message_id_of

    base = b"From: a@x.example\r\nSubject: s\r\nMessage-ID: <m1@x.example>\r\n\r\nbody\r\n"
    traced = (
        b"Return-Path: <a@x.example>\r\nReceived: from here by there\r\n"
        b"Authentication-Results: mx; spf=pass\r\nARC-Seal: i=1; a=rsa\r\n"
        b"X-Spam-Status: No\r\nDelivered-To: me@x.example\r\n  folded\r\n" + base
    )
    assert content_digest(traced) == content_digest(base)
    assert content_digest(base.replace(b"body", b"BODY")) != content_digest(base)
    assert content_digest(base.replace(b"Subject: s", b"Subject: t")) != content_digest(base)
    assert content_digest(base.replace(b"From: a@", b"From: b@")) != content_digest(base)
    assert message_id_of(base) == "<m1@x.example>"
    assert message_id_of(b"Subject: s\r\n\r\nx") is None


async def test_a_retried_delivery_is_filed_once(factory: sessionmaker[Session]) -> None:
    handler = InboundHandler(factory)
    content = _message(message_id="<retry-1@remote.example>")
    assert await _smtp(handler, content) == "250 Message accepted for delivery"
    # the sender never saw the 250 and sends it again, as a fresh transaction
    assert await _smtp(handler, content) == "250 Message accepted for delivery"
    assert len(_inbox(factory)) == 1


#: A Message-ID line as a mail may have it, and what a version up to 0.1.7 stored for it: the text
#: the standard library's parser makes of the field.
ODD_MESSAGE_IDS = {
    "a blank behind": ("<odd-1@remote.example> ", "<odd-1@remote.example> "),
    "a comment behind": ("<odd-1@remote.example> (added)", "<odd-1@remote.example> (added)"),
    "folded, a blank behind": ("\r\n <odd-1@remote.example> ", "<odd-1@remote.example> "),
    "two at signs": ("<1$2$@jones@remote.example>", "<1$2$@jones>"),
    "a blank inside": ("<17 shop@remote.example>", "<17"),
}


def _odd_message(case: str) -> tuple[bytes, str]:
    field, stored_before = ODD_MESSAGE_IDS[case]
    content = _message(message_id="<stand-in@remote.example>")
    return content.replace(b"<stand-in@remote.example>", field.encode()), stored_before


@pytest.mark.parametrize("case", list(ODD_MESSAGE_IDS))
async def test_a_retry_is_recognised_however_its_message_id_is_written(
    factory: sessionmaker[Session], case: str
) -> None:
    """The id is stored and looked up by one reading of the field. A blank behind it was stored
    and not looked for, so the retry of such a mail was filed a second time."""
    handler = InboundHandler(factory)
    content, _before = _odd_message(case)
    for _ in range(2):
        assert await _smtp(handler, content) == "250 Message accepted for delivery"
    assert len(_inbox(factory)) == 1


@pytest.mark.parametrize("case", list(ODD_MESSAGE_IDS))
async def test_a_retry_of_a_message_an_earlier_version_filed_is_recognised(
    factory: sessionmaker[Session], case: str
) -> None:
    """The sender's queue tries again after the server was updated: the first copy is stored under
    what the old version made of the field, and is still found."""
    handler = InboundHandler(factory)
    content, before = _odd_message(case)
    await _smtp(handler, content)
    with session_scope(factory) as session:
        (item,) = session.scalars(select(Item).where(Item.internet_message_id.is_not(None)))
        item.internet_message_id = before
    await _smtp(handler, content)
    assert len(_inbox(factory)) == 1


async def test_two_messages_whose_ids_were_cut_to_one_are_both_delivered(
    factory: sessionmaker[Session],
) -> None:
    """What an earlier version stored can stand for more than one id: the content decides."""
    handler = InboundHandler(factory)
    for host in ("a.example", "b.example"):
        content = (
            f"From: {SENDER}\r\nTo: {OWNER}\r\nSubject: A question\r\n"
            f"Message-ID: <17 shop@{host}>\r\n\r\nHello there\r\n"
        )
        await _smtp(handler, content.encode())
        with session_scope(factory) as session:
            for item in session.scalars(select(Item).where(Item.internet_message_id.is_not(None))):
                item.internet_message_id = "<17"
    assert len(_inbox(factory)) == 2


async def test_a_retry_through_another_relay_is_still_the_same_message(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    content = _message(message_id="<retry-2@remote.example>")
    await _smtp(handler, content)
    await _smtp(handler, b"Received: from backup-mx.remote.example by mx\r\n" + content)
    assert len(_inbox(factory)) == 1


async def test_a_reused_message_id_with_different_content_is_delivered(
    factory: sessionmaker[Session],
) -> None:
    """Two genuinely different messages that share a Message-ID are both mail."""
    handler = InboundHandler(factory)
    await _smtp(handler, _message(message_id="<same@remote.example>", body="first"))
    await _smtp(handler, _message(message_id="<same@remote.example>", body="second"))
    await _smtp(
        handler, _message(message_id="<same@remote.example>", body="second", subject="Re-sent")
    )
    assert len(_inbox(factory)) == 3


async def test_a_calendar_update_reusing_the_message_id_is_delivered(
    factory: sessionmaker[Session],
) -> None:
    """An iMIP update re-sent under the same Message-ID differs in the VEVENT: both are filed."""
    handler = InboundHandler(factory)
    first = _meeting_mail("REQUEST")
    second = first.replace(b"SEQUENCE:0", b"SEQUENCE:1")
    assert first != second
    first_id = message_from_bytes(first)["Message-ID"]
    second = second.replace(message_from_bytes(second)["Message-ID"].encode(), first_id.encode())
    await _smtp(handler, first)
    await _smtp(handler, second)
    # both were filed: the update in the Inbox, and the request it replaced -- retired to
    # Deleted Items the moment the update arrived -- beside it
    assert len(_inbox(factory)) == 1
    assert len(_inbox(factory, role=SpecialFolder.DELETED)) == 1


async def test_each_mailbox_keeps_its_own_copy_and_each_retry_is_dropped(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    content = _message(message_id="<two@remote.example>", to="alice@example.com, bob@example.com")
    rcpts = (OWNER, "bob@example.com")
    await _smtp(handler, content, rcpts=rcpts)
    await _smtp(handler, content, rcpts=rcpts)
    assert len(_inbox(factory)) == 1
    assert len(_inbox(factory, "bob@example.com")) == 1


async def test_a_retry_to_one_recipient_does_not_suppress_the_other(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    content = _message(message_id="<half@remote.example>", to="alice@example.com, bob@example.com")
    await _smtp(handler, content, rcpts=(OWNER,))  # the first attempt reached alice only
    await _smtp(handler, content, rcpts=(OWNER, "bob@example.com"))  # the retry names both
    assert len(_inbox(factory)) == 1
    assert len(_inbox(factory, "bob@example.com")) == 1


async def test_two_aliases_of_one_mailbox_deliver_once(factory: sessionmaker[Session]) -> None:
    from pyexchangeserver.store import UserAddress

    with session_scope(factory) as session:
        owner = user_by_address(session, OWNER)
        assert owner is not None
        session.add(UserAddress(user_id=owner.id, address="ali@example.com"))
    handler = InboundHandler(factory)
    content = _message(message_id="<alias@remote.example>")
    await _smtp(handler, content, rcpts=(OWNER, "ali@example.com"))
    await _smtp(handler, content, rcpts=("ali@example.com",))
    assert len(_inbox(factory)) == 1


async def test_a_message_outside_the_window_is_delivered_again(
    factory: sessionmaker[Session],
) -> None:
    from pyexchangeserver.smtp.duplicates import DUPLICATE_WINDOW

    handler = InboundHandler(factory)
    content = _message(message_id="<late@remote.example>")
    await _smtp(handler, content)
    with session_scope(factory) as session:
        for item in session.scalars(select(Item).where(Item.internet_message_id.is_not(None))):
            item.created_at = datetime.now(UTC) - DUPLICATE_WINDOW - timedelta(minutes=1)
    await _smtp(handler, content)
    assert len(_inbox(factory)) == 2


async def test_a_copy_moved_to_deleted_items_or_junk_still_counts(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    content = _message(message_id="<moved@remote.example>")
    await _smtp(handler, content)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
        assert deleted is not None
        item = session.scalar(select(Item).where(Item.internet_message_id.is_not(None)))
        assert item is not None
        item.folder_id = deleted.id
    await _smtp(handler, content)
    assert len(_inbox(factory)) == 0
    assert _folder_blobs(factory, SpecialFolder.DELETED) == 1


async def test_a_message_without_a_message_id_cannot_be_recognised(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory)
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["To"] = OWNER
    msg["Subject"] = "no id"
    msg.set_content("x")
    await _smtp(handler, msg.as_bytes())
    await _smtp(handler, msg.as_bytes())
    assert len(_inbox(factory)) == 2


async def test_mail_one_sends_to_oneself_is_not_taken_for_a_retry(
    factory: sessionmaker[Session],
) -> None:
    """The Sent copy carries the Message-ID the arriving copy has; only RECEIVED mail counts."""
    from pyexchangeserver.delivery import deliver

    content = _message(sender=OWNER, message_id="<self@example.com>")
    with session_scope(factory) as session:
        deliver(session, _mailbox(session), content, folder_role=SpecialFolder.SENT)
    handler = InboundHandler(factory)
    await _smtp(handler, content, mail_from=OWNER)
    assert len(_inbox(factory)) == 1
    assert _folder_blobs(factory, SpecialFolder.SENT) == 1


async def test_a_retry_runs_no_rules_and_makes_no_reply_a_second_time(
    factory: sessionmaker[Session],
) -> None:
    _add_forward_rule(factory)
    handler = InboundHandler(factory)
    content = _message(message_id="<rules@remote.example>")
    await _smtp(handler, content)
    await _smtp(handler, content)
    assert len(_outbound(factory)) == 1  # forwarded once
    assert len(_inbox(factory)) == 1


async def test_two_retries_in_flight_at_once_are_filed_once(
    factory: sessionmaker[Session],
) -> None:
    """The sender timed out and reconnected while the first delivery was still being filed."""
    handler = InboundHandler(factory)
    content = _message(message_id="<race@remote.example>")
    results = await asyncio.gather(
        *(
            asyncio.to_thread(
                handler._deliver,
                [OWNER],
                content,
                peer_ip="203.0.113.9",
                helo="relay.remote.example",
                mail_from=SENDER,
            )
            for _ in range(4)
        )
    )
    assert len(_inbox(factory)) == 1
    assert sum(1 for keys in results if keys) == 1  # only the one that filed it woke anybody
