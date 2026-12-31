"""Synthesized MIME in the shapes real mail clients produce (no real mail is copied into the repo).

Builders for nested multipart messages -- ``multipart``/``text``/``binary`` return the text of one
MIME entity, ``message`` puts the top-level headers on one -- used by the MIME walk and the
end-to-end body tests.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.utils import parsedate_to_datetime
from itertools import count

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)
_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
_ICS = b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
CALENDAR_ALTERNATIVE = (
    "Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n" + _ICS.decode() + "\r\n"
)

_boundaries = count(1)

HEAD = (
    "From: Alice <alice@example.net>\r\n"
    "To: Bob <bob@example.com>\r\n"
    "Subject: fixture\r\n"
    "Date: Tue, 13 Oct 2026 10:00:00 +0000\r\n"
    "Message-ID: <fixture@example.net>\r\n"
    "MIME-Version: 1.0\r\n"
)


def text(subtype: str, body: str, *, extra: str = "") -> str:
    return (
        f'Content-Type: text/{subtype}; charset="utf-8"\r\n'
        f"Content-Transfer-Encoding: 7bit\r\n{extra}\r\n{body}\r\n"
    )


def binary(
    ctype: str, data: bytes, *, name: str | None, disposition: str, cid: str | None = None
) -> str:
    lines = [f"Content-Type: {ctype}" + (f'; name="{name}"' if name else "")]
    lines.append("Content-Transfer-Encoding: base64")
    dispo = disposition + (f'; filename="{name}"' if name else "")
    lines.append(f"Content-Disposition: {dispo}")
    if cid:
        lines.append(f"Content-ID: <{cid}>")
    encoded = base64.encodebytes(data).decode("ascii").replace("\n", "\r\n")
    return "\r\n".join(lines) + "\r\n\r\n" + encoded


def multipart(subtype: str, *parts: str, params: str = "") -> str:
    boundary = f"=_b{next(_boundaries)}"
    body = "".join(f"--{boundary}\r\n{part}" for part in parts)
    head = f'Content-Type: multipart/{subtype}; boundary="{boundary}"{params}\r\n\r\n'
    return f"{head}{body}--{boundary}--\r\n"


def message(top: str, *, headers: str = HEAD) -> bytes:
    return (headers + top).encode("utf-8")


def rows(parsed) -> list[tuple[str, str, str | None, bool]]:
    return [(a.name, a.content_type, a.content_id, a.is_inline) for a in parsed.attachments]


def sent_now(stored: bytes, wire: bytes) -> bytes:
    """The draft ``stored`` as it goes out unchanged: every byte is its own but for its Date, which
    is the time it is sent (what ``wire`` says, if that is now), last in the header block."""
    date = str(message_from_bytes(wire)["Date"])
    assert abs(parsedate_to_datetime(date) - datetime.now(UTC)) < timedelta(minutes=2), date
    head, blank, body = stored.partition(b"\r\n\r\n")
    rest, dates = re.subn(rb"\r\nDate: [^\r\n]+", b"", head)
    assert dates == 1
    return rest + b"\r\nDate: " + date.encode() + blank + body
