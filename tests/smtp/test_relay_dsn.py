"""The relay and its reports.

* DKIM signs the standard header set -- From, To, Cc, Subject, Date, Message-ID, MIME-Version,
  Content-Type (``method=`` of an iMIP message), Reply-To, In-Reply-To, References and the rest --
  and From once more than the message has it (RFC 6376 section 5.4), so a hop cannot alter them or
  add a second From under a signature that still verifies.
* Recipients that differ only in case are one recipient.
* The DSN is a proper RFC 3462 / 3464 multipart/report with a human-readable first part.

Nothing is sent: the relay runs against recording stubs.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from email.utils import parsedate_to_datetime

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.smtp.dsn import build_dsn
from pyexchangeserver.smtp.outbound import (
    DKIM_SIGNED_HEADERS,
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    dkim_header_list,
    make_dkim_signer,
    unique_addresses,
)
from pyexchangeserver.smtp.submission import submit
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from raw_fields import MICROSOFT_365_ID, OUTLOOK_ID, raw_fields

ALICE = "alice@example.com"


@pytest.fixture(scope="module")
def keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


def _signed_headers(signed: bytes) -> list[str]:
    """The ``h=`` list of the DKIM-Signature at the top of ``signed``, in order."""
    message = message_from_bytes(signed)
    value = re.sub(r"\s+", "", str(message["DKIM-Signature"]))
    tag = next(part for part in value.split(";") if part.startswith("h="))
    return tag[2:].split(":")


def _mime(extra: str = "") -> bytes:
    return (
        "From: Alice <alice@example.com>\r\n"
        "To: bob@remote.example\r\n"
        "Cc: carol@remote.example\r\n"
        "Bcc: hidden@remote.example\r\n"
        "Reply-To: replies@example.com\r\n"
        "Subject: Hello\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        "Message-ID: <m1@example.com>\r\n"
        "In-Reply-To: <m0@example.com>\r\n"
        "References: <m0@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 7bit\r\n"
        f"{extra}"
        "\r\n"
        "body\r\n"
    ).encode()


def _verifies(signed: bytes, record: bytes) -> bool:
    return bool(dkim.verify(signed, dnsfunc=lambda name, timeout=5: record))


# --------------------------------------------------------------------------- #
# DKIM h=
# --------------------------------------------------------------------------- #


def test_the_standard_headers_are_signed_and_from_is_oversigned(
    keypair: tuple[bytes, bytes],
) -> None:
    pem, _record = keypair
    signed = make_dkim_signer("example.com", "sel", pem)(_mime())
    covered = _signed_headers(signed)
    for name in (
        "from",
        "to",
        "cc",
        "subject",
        "date",
        "message-id",
        "mime-version",
        "content-type",
        "content-transfer-encoding",
        "reply-to",
        "in-reply-to",
        "references",
    ):
        assert name in covered, name
    assert covered.count("from") == 2  # the over-signature
    assert "bcc" not in covered  # never signed (and stripped from the wire copy)
    # headers the message does not have are not listed: a hop that adds a Sender must not break it
    assert "sender" not in covered and "list-id" not in covered
    assert signed.endswith(_mime())


def test_the_signature_verifies(keypair: tuple[bytes, bytes]) -> None:
    pem, record = keypair
    signed = make_dkim_signer("example.com", "sel", pem)(_mime())
    assert _verifies(signed, record)


def test_an_unsigned_header_added_in_transit_does_not_break_it(
    keypair: tuple[bytes, bytes],
) -> None:
    pem, record = keypair
    signed = make_dkim_signer("example.com", "sel", pem)(_mime())
    assert _verifies(b"X-Anything: added by a hop\r\nReceived: from a by b\r\n" + signed, record)


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda m: b"From: Mallory <mallory@evil.example>\r\n" + m, id="second-From"),
        pytest.param(
            lambda m: m.replace(b"text/plain; charset=utf-8", b"text/html; charset=utf-8"),
            id="Content-Type",
        ),
        pytest.param(
            lambda m: m.replace(b"replies@example.com", b"mallory@evil.example"), id="Reply-To"
        ),
        pytest.param(
            lambda m: m.replace(b"<m0@example.com>", b"<other@x.example>"), id="References"
        ),
        pytest.param(
            lambda m: m.replace(b"MIME-Version: 1.0", b"MIME-Version: 1.1"), id="MIME-Ver"
        ),
    ],
)
def test_a_changed_signed_header_breaks_the_signature(keypair: tuple[bytes, bytes], tamper) -> None:
    pem, record = keypair
    signed = make_dkim_signer("example.com", "sel", pem)(_mime())
    assert _verifies(signed, record)
    assert not _verifies(tamper(signed), record)


def test_an_imip_message_signs_its_content_type_with_the_method(
    keypair: tuple[bytes, bytes],
) -> None:
    """A relay that turned ``method=REQUEST`` into something else would break the signature."""
    pem, record = keypair
    organizer = Party(email=ALICE, name="Alice")
    guest = Party(email="bob@remote.example")
    raw = build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject="Sync",
        vcalendar=build_vcalendar(
            uid="u",
            dtstamp="20261001T000000Z",
            dtstart="20261020T150000Z",
            dtend="20261020T160000Z",
            summary="Sync",
            organizer=organizer,
            attendees=[guest],
        ),
    )
    signed = make_dkim_signer("example.com", "sel", pem)(raw)
    assert "content-type" in _signed_headers(signed)
    assert "content-class" not in _signed_headers(signed)  # not part of the standard set
    assert _verifies(signed, record)


def test_a_repeated_header_is_listed_once_per_instance() -> None:
    raw = b"From: a@x.example\r\nTo: b@x.example\r\nTo: c@x.example\r\nSubject: s\r\n\r\nx\r\n"
    assert dkim_header_list(raw) == [b"from", b"to", b"to", b"subject", b"from"]


def test_only_standard_names_are_ever_listed() -> None:
    raw = b"From: a@x.example\r\nX-Mailer: foo\r\nReceived: from x\r\nBcc: z@x.example\r\n\r\nx\r\n"
    assert dkim_header_list(raw) == [b"from", b"from"]
    assert not {b"bcc", b"received", b"dkim-signature", b"return-path"} & DKIM_SIGNED_HEADERS


# --------------------------------------------------------------------------- #
# Case-duplicate recipients
# --------------------------------------------------------------------------- #


def test_unique_addresses_keeps_the_first_spelling_and_the_order() -> None:
    assert unique_addresses(["Bob@Remote.Example", "carol@x.example", "bob@remote.example"]) == [
        "Bob@Remote.Example",
        "carol@x.example",
    ]
    assert unique_addresses([]) == []


@pytest.fixture
def mailbox_factory(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ALICE)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def test_a_recipient_listed_in_two_cases_is_queued_once(
    mailbox_factory: sessionmaker[Session],
) -> None:
    raw = (
        b"From: alice@example.com\r\nTo: Bob@Remote.Example, bob@remote.example\r\n"
        b"Cc: BOB@REMOTE.EXAMPLE, carol@remote.example\r\nSubject: s\r\n\r\nhi\r\n"
    )
    with session_scope(mailbox_factory) as session:
        row = submit(session, _mailbox(session), raw)
        assert json.loads(row.envelope_to) == ["Bob@Remote.Example", "carol@remote.example"]


def test_an_explicit_envelope_list_is_collapsed_too(
    mailbox_factory: sessionmaker[Session],
) -> None:
    raw = b"From: alice@example.com\r\nTo: x@remote.example\r\nSubject: s\r\n\r\nhi\r\n"
    with session_scope(mailbox_factory) as session:
        row = submit(
            session,
            _mailbox(session),
            raw,
            recipients=["Dave@Remote.example", "dave@remote.example", "erin@remote.example"],
        )
        assert json.loads(row.envelope_to) == ["Dave@Remote.example", "erin@remote.example"]


def _queue(factory: sessionmaker[Session], recipients: list[str], mime: bytes) -> int:
    with session_scope(factory) as session:
        row = OutboundMessage(
            mailbox_id=_mailbox(session).id,
            envelope_from=ALICE,
            envelope_to=json.dumps(recipients),
            mime_blob=mime,
            state=OutboundState.QUEUED,
            next_attempt_at=datetime.now(UTC),
        )
        session.add(row)
        session.flush()
        return row.id


async def test_the_relay_hands_the_sender_one_rcpt_per_mailbox(
    mailbox_factory: sessionmaker[Session],
) -> None:
    """Rows queued by any path (iMIP, auto-reply, SRS) with case-duplicates: one RCPT, one verdict
    applied to both spellings, so the row ends SENT and nothing stays pending."""
    seen: list[list[str]] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        seen.append(list(rcpts))
        return {r: RecipientOutcome(Disposition.ACCEPTED, 250) for r in rcpts}

    row_id = _queue(mailbox_factory, ["Bob@Remote.Example", "bob@remote.example"], _mime())
    assert await OutboundRelay(mailbox_factory, sender).process_once() == 1
    assert seen == [["Bob@Remote.Example"]]
    with session_scope(mailbox_factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None and row.state == OutboundState.SENT


async def test_a_refused_recipient_in_two_cases_is_bounced_once(
    mailbox_factory: sessionmaker[Session],
) -> None:
    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {
            r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user") for r in rcpts
        }

    _queue(mailbox_factory, ["Bob@Remote.Example", "bob@remote.example"], _mime())
    await OutboundRelay(mailbox_factory, sender).process_once()
    with session_scope(mailbox_factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        (item,) = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        report = message_from_bytes(item.mime_blob or b"", policy=default_policy)
    recipients = _blocks(report)[1:]
    assert [b["Final-Recipient"] for b in recipients] == ["rfc822; Bob@Remote.Example"]


# --------------------------------------------------------------------------- #
# The DSN
# --------------------------------------------------------------------------- #

_ORIGINAL = (
    b"From: alice@example.com\r\nTo: x@remote.example, y@remote.example\r\n"
    b"Subject: Quarterly numbers\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
    b"Message-ID: <orig@example.com>\r\n\r\nSECRET BODY TEXT\r\n"
)
_ARRIVED = datetime(2026, 10, 14, 10, 0, 5, tzinfo=UTC)


def _dsn(original: bytes = _ORIGINAL, **kwargs: object) -> EmailMessage:
    raw = build_dsn(
        original,
        sender=ALICE,
        failed=[("x@remote.example", "550 5.1.1 no such user"), ("y@remote.example", "refused")],
        arrival=_ARRIVED,
        **kwargs,  # type: ignore[arg-type]
    )
    assert raw is not None
    parsed = message_from_bytes(raw, policy=default_policy)
    assert isinstance(parsed, EmailMessage)
    return parsed


def _status_part(report: Message) -> Message:
    return next(p for p in report.walk() if p.get_content_type() == "message/delivery-status")


def _blocks(report: Message) -> list[Message]:
    """The header blocks of the delivery-status part: per-message first, then one per recipient."""
    payload = _status_part(report).get_payload()
    assert isinstance(payload, list)
    return [block for block in payload if isinstance(block, Message)]


def test_the_dsn_is_a_three_part_multipart_report() -> None:
    dsn = _dsn()
    assert dsn.get_content_type() == "multipart/report"
    assert dsn.get_param("report-type") == "delivery-status"
    assert [p.get_content_type() for p in dsn.iter_parts()] == [
        "text/plain",
        "message/delivery-status",
        "text/rfc822-headers",
    ]
    assert dsn["Auto-Submitted"] == "auto-replied" and dsn["Return-Path"] == "<>"
    assert dsn["To"] == ALICE and "MAILER-DAEMON@example.com" in dsn["From"]
    assert dsn["In-Reply-To"] == "<orig@example.com>"


@pytest.mark.parametrize("ident", [MICROSOFT_365_ID, OUTLOOK_ID])
def test_the_dsn_names_the_very_id_of_the_message(ident: str) -> None:
    """Compared as it stands in the bytes: the report is in the conversation of the mail it is
    about, and its last part returns the header block of that mail."""
    original = _ORIGINAL.replace(b"<orig@example.com>", ident.encode())
    raw = build_dsn(original, sender=ALICE, failed=[("x@remote.example", "refused")])
    assert raw is not None
    assert raw_fields(raw, "In-Reply-To") == [ident]
    returned = raw.partition(b"Content-Type: text/rfc822-headers")[2]
    assert f"\nMessage-ID: {ident}\n".encode() in returned


def test_the_human_part_says_what_failed_to_whom_and_why() -> None:
    first = next(_dsn().iter_parts())
    assert first["Content-Transfer-Encoding"] == "7bit"  # not base64
    text = first.get_content()
    assert "<x@remote.example>: 550 5.1.1 no such user" in text
    assert "<y@remote.example>: refused" in text
    assert "Subject: Quarterly numbers" in text
    assert "NOT re-sent" in text


def test_a_non_ascii_subject_makes_the_human_part_quoted_printable_not_base64() -> None:
    original = _ORIGINAL.replace(b"Quarterly numbers", b"=?utf-8?q?Caf=C3=A9_menu?=")
    first = next(_dsn(original).iter_parts())
    assert first["Content-Transfer-Encoding"] == "quoted-printable"
    assert "Subject: Café menu" in first.get_content()


def test_the_delivery_status_part_carries_the_rfc_3464_fields() -> None:
    per_message, first, second = _blocks(_dsn())
    assert per_message["Reporting-MTA"] == "dns; example.com"
    assert per_message["Arrival-Date"] == "Wed, 14 Oct 2026 10:00:05 +0000"
    for block, address, status in (
        (first, "x@remote.example", "5.1.1"),
        (second, "y@remote.example", "5.4.7"),
    ):
        assert block["Final-Recipient"] == f"rfc822; {address}"
        assert block["Action"] == "failed"
        assert block["Status"] == status
        assert block["Diagnostic-Code"].startswith("smtp; ")
        assert block["Last-Attempt-Date"]  # a date, now


def test_the_dsn_returns_the_original_headers_and_not_its_body() -> None:
    raw = _dsn().as_bytes()
    third = list(_dsn().iter_parts())[2]
    text = third.get_content()
    assert "Subject: Quarterly numbers" in text and "Message-ID: <orig@example.com>" in text
    assert b"SECRET BODY TEXT" not in raw


def test_case_duplicate_recipients_are_one_failure_in_the_dsn() -> None:
    raw = build_dsn(
        _ORIGINAL,
        sender=ALICE,
        failed=[("Bob@Remote.Example", "550 no"), ("bob@remote.example", "550 no")],
    )
    assert raw is not None
    blocks = _blocks(message_from_bytes(raw, policy=default_policy))
    assert len(blocks) == 2  # per-message + one recipient


def test_a_dsn_without_an_arrival_time_omits_the_field() -> None:
    raw = build_dsn(_ORIGINAL, sender=ALICE, failed=[("x@remote.example", "550 no")])
    assert raw is not None
    per_message = _blocks(message_from_bytes(raw, policy=default_policy))[0]
    assert per_message["Arrival-Date"] is None


async def test_the_relay_gives_the_report_the_time_the_message_was_queued(
    mailbox_factory: sessionmaker[Session],
) -> None:
    async def refuse(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {
            r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user") for r in rcpts
        }

    _queue(mailbox_factory, ["bob@remote.example"], _ORIGINAL)
    await OutboundRelay(mailbox_factory, refuse).process_once()
    with session_scope(mailbox_factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        (item,) = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        report = message_from_bytes(item.mime_blob or b"", policy=default_policy)
    per_message = _blocks(report)[0]
    arrival = parsedate_to_datetime(per_message["Arrival-Date"])
    assert abs((datetime.now(UTC) - arrival).total_seconds()) < 120  # when the row was queued
