"""``compose.append_attachments`` keeps the body of a message that carries no Content-Type.

A message with no ``Content-*`` header at all is legal (RFC 2045 5.2: it means ``text/plain;
charset=us-ascii``), but the standard library's ``add_attachment`` -> ``make_mixed`` moves only
``Content-*`` headers into the first subpart, so such a body used to vanish when the message went
multipart. This is how a SmartForward client's MIME reaches the helper.
"""

from __future__ import annotations

from email import message_from_bytes
from email.message import EmailMessage
from email.policy import SMTP

from pyexchangeserver.compose import append_attachments
from pyexchangeserver.store import Attachment

_HEAD = b"From: a@x\r\nTo: b@y\r\nSubject: s\r\nMIME-Version: 1.0\r\n"


def _parse(raw: bytes) -> EmailMessage:
    message = message_from_bytes(raw, _class=EmailMessage, policy=SMTP)
    assert isinstance(message, EmailMessage)
    return message


def _row(name: str = "a.txt", content: bytes = b"data") -> Attachment:
    return Attachment(
        attach_number=0, name=name, content_type="text/plain", content=content, is_inline=False
    )


def test_a_body_with_no_content_header_survives_the_attachment() -> None:
    message = _parse(_HEAD + b"\r\nhello body\r\n")
    assert message.get("Content-Type") is None  # the case: not a single Content-* header

    assert append_attachments(message, [_row()], 0) is True

    body, attachment = _parse(message.as_bytes()).iter_parts()
    assert body.get_content_type() == "text/plain"
    assert body.get_content().strip() == "hello body"
    assert attachment.get_filename() == "a.txt"
    assert attachment.get_content() == "data"


def test_the_default_is_added_without_a_charset() -> None:
    # No charset parameter: the RFC default's own meaning, and it must not relabel 8-bit text.
    message = _parse(_HEAD + "café\r\n".encode())
    append_attachments(message, [_row()], 0)
    body = next(_parse(message.as_bytes()).iter_parts())
    assert body["Content-Type"] == "text/plain"
    assert body.get_param("charset") is None
    assert body.get_payload(decode=True) == "caf\u00e9\r\n".encode("utf-8")


def test_a_declared_content_type_is_left_as_it_was() -> None:
    raw = _HEAD + b'Content-Type: text/html; charset="utf-8"\r\n\r\n<p>hi \xc3\xa9</p>\r\n'
    message = _parse(raw)
    append_attachments(message, [_row()], 0)
    body, attachment = _parse(message.as_bytes()).iter_parts()
    assert body.get_content_type() == "text/html"
    assert body.get_content_charset() == "utf-8"
    assert body.get_content().strip() == "<p>hi é</p>"
    assert attachment.get_filename() == "a.txt"


def test_an_existing_multipart_only_gains_the_attachment() -> None:
    raw = (
        _HEAD
        + b'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        + b"--b\r\nContent-Type: text/plain\r\n\r\nplain\r\n"
        + b"--b\r\nContent-Type: text/html\r\n\r\n<p>html</p>\r\n--b--\r\n"
    )
    message = _parse(raw)
    append_attachments(message, [_row()], 0)
    out = _parse(message.as_bytes())
    assert out.get_content_type() == "multipart/mixed"
    alternative, attachment = out.iter_parts()
    assert alternative.get_content_type() == "multipart/alternative"
    assert attachment.get_filename() == "a.txt"


def test_nothing_to_append_leaves_the_message_untouched() -> None:
    raw = _HEAD + b"\r\nhello body\r\n"
    message = _parse(raw)
    assert append_attachments(message, [_row()], 1) is False  # the one row is already embedded
    assert append_attachments(message, [], 0) is False
    assert message.get("Content-Type") is None
    assert message.as_bytes() == _parse(raw).as_bytes()


def test_an_empty_header_less_message_does_not_gain_an_empty_text_part() -> None:
    message = _parse(_HEAD + b"\r\n")
    append_attachments(message, [_row()], 0)
    parts = list(_parse(message.as_bytes()).iter_parts())
    assert [part.get_filename() for part in parts] == ["a.txt"]
