"""ParsedMessage threading-header parsing.

In-Reply-To joins References (already parsed) on the ParsedMessage so delivery's
parent lookup can key on both.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, create_user

_BASE = (
    b"From: sender@example.net\r\n"
    b"To: rcpt@example.com\r\n"
    b"Subject: reply\r\n"
    b"Message-ID: <reply@example.net>\r\n"
)


def test_in_reply_to_parsed() -> None:
    raw = _BASE + b"In-Reply-To: <parent@example.net>\r\n\r\nbody\r\n"
    assert parse_message(raw).in_reply_to == "<parent@example.net>"


def test_folded_references_parsed() -> None:
    raw = _BASE + b"References: <a@example.net>\r\n <b@example.net>\r\n\r\nbody\r\n"
    parsed = parse_message(raw)
    # Folded value unfolds to a single header string carrying both tokens.
    assert parsed.references is not None
    assert "<a@example.net>" in parsed.references
    assert "<b@example.net>" in parsed.references


def test_threading_headers_absent_are_none() -> None:
    raw = _BASE + b"\r\nbody\r\n"
    parsed = parse_message(raw)
    assert parsed.in_reply_to is None
    assert parsed.references is None


# --------------------------------------------------------------------------- #
# A parameter the standard library cannot decode never refuses the message (audit-proto P2)
# --------------------------------------------------------------------------- #


def _attachment_mail(disposition: bytes) -> bytes:
    return (
        b"From: Bob <bob@example.net>\r\nTo: alice@example.com\r\nSubject: odd name\r\n"
        b"Message-ID: <odd-name@example.net>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        b"--b\r\nContent-Type: text/plain\r\n"
        b"Content-Disposition: " + disposition + b"\r\n\r\nDATA\r\n--b--\r\n"
    )


#: RFC 2231 file names whose charset cannot decode the bytes whatever the error handler (UTF-7
#: stray bits, a UTF-16 half character, a UTF-32 fragment) or is not a text encoding at all.
_UNDECODABLE_NAMES = [
    b"attachment; filename*=utf-7''%2B2D3-x.txt",
    b"attachment; filename*=utf-16''%41",
    b"attachment; filename*=utf-32''%41%42",
    b"attachment; filename*=rot13''abc",
    b"attachment; filename*=no-such-charset''abc",
]


@pytest.mark.parametrize("disposition", _UNDECODABLE_NAMES)
def test_an_undecodable_rfc2231_file_name_does_not_raise(disposition: bytes) -> None:
    """``parse_message`` raised ``UnicodeDecodeError`` (the stdlib header parser, then the bounded
    reader's own fallback): inbound SMTP answered ``500 Error: (UnicodeDecodeError)``, a permanent
    refusal, so the sender bounced a message that was only odd."""
    parsed = parse_message(_attachment_mail(disposition))
    assert [a.content_type for a in parsed.attachments] == ["text/plain"]
    assert parsed.attachments[0].name  # some name: the raw text, never an error


def test_the_utf7_file_name_keeps_its_raw_text() -> None:
    parsed = parse_message(_attachment_mail(b"attachment; filename*=utf-7''%2B2D3-x.txt"))
    assert parsed.attachments[0].name == "+2D3-x.txt"


def test_a_message_with_an_undecodable_file_name_is_delivered(session) -> None:  # noqa: ANN001
    user = create_user(session, "alice@example.com", "pw", display_name="Alice")
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    deliver(session, box, _attachment_mail(b"attachment; filename*=utf-7''%2B2D3-x.txt"))
    assert session.scalar(select(Item).where(Item.subject == "odd name")) is not None
