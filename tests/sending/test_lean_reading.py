"""The lean reading.

``parse_message`` built the whole tree, with every base64 part kept as its text (1.0 x the
message), and then decoded each attachment from it (``get_payload(decode=True)``: 4.35 x the part
for as long as that ran, 0.73 x the message kept). After the parse layer's change that was 2.24 x
the message at its peak, for a phone's photos; for one large attachment, 5.5 x.

Now each base64 leaf is decoded the moment the parser has set it, and the decoded bytes stand in
place of its text (``headerguard.DecodedMessage``). The peak is the bytes decoded so far and the
one part in flight. ``read_calendar``, which also parses the whole message in ``prepare_delivery``
and reads nothing of any part but a ``text/calendar``, lets go of every other part's text
(``headerguard.CalendarMessage``). These tests pin:

* the cost: ``tracemalloc``'s peak of ``parse_message`` of an 8 MiB multipart of photos (at most
  1.6 x the message; it was 2.2 x), of ``prepare_delivery`` of it (at most 1.7 x), of the calendar
  reading of it, and that no message is made worse, in any shape: from nine photos to one large
  attachment;
* that what is alive after a reading is the decoded bytes and no tree;
* that the lean tree is private to the readers: only ``parse_message`` and ``read_calendar`` ask
  for one, a leaf that let go of its text refuses to give it (so a lean tree that is written out
  by mistake fails, and does not give a message without its attachments), a message inside a
  ``message/*`` keeps its text (a forwarded message is written back out whole), and
  ``parse_bytes`` without a ``factory`` builds the tree it always did;
* that a decode that fails early loses nothing: the part keeps its text and is decoded where it
  always was (an error in memory is raised, as it would be anywhere), including when the stack
  gives out under it;
* that nothing else changed: on a corpus of 313 messages (every shape of the task: plain,
  multipart, alternative, related with inline images, nested messages, a winmail.dat, calendar
  parts, 8-bit and RFC 2047 headers in nine charsets, base64 with bad padding and junk,
  quoted-printable, a part with no file name, an empty part, a one-part message, a message cut
  short by the entity limit, and the corpora of the parse-layer and delivery-reading tests) and on
  640 random messages made of every encoding, the ``ParsedMessage`` is the one the code before the
  change makes, field for field and byte for byte, as are its copy, the TNEF reading, ``reparse``'s
  reading and the calendar reading; and the tree itself is the stock tree, part for part, with each
  leaf decoded to the same bytes.

The equivalence tests pass before the change as well (they compare the new code with a copy of the
old one): they guard what the change must not.
"""

from __future__ import annotations

import ast
import base64
import dataclasses
import gc
import hashlib
import itertools
import quopri
import random
import re
import tracemalloc
from email.message import EmailMessage, Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import pytest

import imip_shapes
import mime_fixtures as mf
import tnef_builder as tb
from mail.test_header_guard_entities import TRANSFER_ENCODINGS
from pyexchangeserver.admin.reparse import delivery_reading
from pyexchangeserver.content import headerguard, imip, mime
from pyexchangeserver.content.headerguard import (
    DEFAULT_MAX_MIME_PARTS,
    DEFAULT_POLICY,
    SMTP_POLICY,
    parse_bytes,
)
from pyexchangeserver.content.imip import CalendarReading, read_calendar
from pyexchangeserver.content.mime import ParsedMessage, parse_message
from pyexchangeserver.content.tnef import unwrapped_copy
from pyexchangeserver.delivery import prepare_delivery
from sending.test_delivery_reading import CORPUS as DELIVERY_CORPUS
from sending.test_parse_layer import (
    EVERY,
    RANDOM,
    alive,
    outcome,
    phone_message,
    recursion_limit_above_here,
    times,
    traced_peak,
    watched_messages,
)
from write_lock_probe import lock_probe

MIB = 1 << 20
SRC = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver"


# --------------------------------------------------------------------------- #
# The code before the change, copied: what the new code is compared with
# --------------------------------------------------------------------------- #


def old_parse_message(raw: bytes) -> ParsedMessage:
    """``content.mime.parse_message`` as it was: the whole tree of the stock ``parse_bytes``, every
    attachment decoded by ``_attachment`` when the tree is walked. The helpers are the module's
    own: the change does not change them."""
    size = len(raw)
    raw = mime.defang_headers(raw)
    message = parse_bytes(raw, DEFAULT_POLICY)
    assert isinstance(message, EmailMessage)
    charset = mime._text_charset(message)
    headers = mime._readable_headers(raw, charset) or message

    result = ParsedMessage(size=size)
    result.subject = str(headers["subject"] or "")
    from_list = mime._addresses(headers, "from")
    result.sender = from_list[0] if from_list else None
    sender_list = mime._addresses(headers, "sender")
    result.actual_sender = sender_list[0] if sender_list else None
    result.to = mime._addresses(headers, "to")
    result.cc = mime._addresses(headers, "cc")
    result.bcc = mime._addresses(headers, "bcc")
    result.reply_to = mime._addresses(headers, "reply-to")
    # (not as it was: the identifier alone, the first ``<...>`` of the field, or its text)
    ident = str(message["message-id"] or "").strip()
    found = re.search(r"<[^<>\s]+>", ident)
    result.internet_message_id = found.group() if found is not None else ident or None
    result.references = str(message["references"]) if message["references"] else None
    result.in_reply_to = str(message["in-reply-to"]) if message["in-reply-to"] else None
    if message["date"]:
        try:
            parsed_date = parsedate_to_datetime(str(message["date"]))
        except (TypeError, ValueError):
            parsed_date = None
        if parsed_date is not None and parsed_date.tzinfo is None:
            parsed_date = parsed_date.replace(tzinfo=mime.UTC)
        result.date_sent = parsed_date

    content = mime._walk(message, alternative=not message.is_multipart())
    result.set_body(mime._join_plain(content.plain), mime._join_html(content.html))
    mime._mark_inline(content.attachments, result.body_html)
    result.attachments = content.attachments
    if not message.is_multipart() and len(result.attachments) == 1:
        only = result.attachments[0]
        if only.content_type in mime.TNEF_CONTENT_TYPES or only.name.lower() == "winmail.dat":
            result.attachments = []
    return result


def old_read_calendar(raw_mime: bytes) -> CalendarReading:
    """``content.imip.read_calendar`` as it was: the whole tree of the stock ``parse_bytes``."""
    message = parse_bytes(raw_mime, DEFAULT_POLICY)
    texts = tuple(imip._walk_calendar_parts(message))
    read: dict[str, dict[str, str]] = {}

    def parse(text: str) -> dict[str, str]:
        if text not in read:
            read[text] = imip.parse_vcalendar(text)
        return read[text]

    try:
        method = imip._first_method(texts, parse)
    except Exception:  # noqa: BLE001 - as the original
        method = ""
    heard = () if imip._is_automatic(message) else texts
    return CalendarReading(
        request=imip._request_in(heard, parse),
        cancellation=imip._cancellation_in(heard, parse),
        counter=imip._counter_in(heard, parse),
        reply=imip._reply_in(heard, parse),
        method=method,
    )


def reading_view(parsed: ParsedMessage) -> dict[str, Any]:
    """Every field of a reading; the attachment bytes by length and digest, so that a difference in
    an attachment of megabytes does not print megabytes."""
    view = {
        field.name: getattr(parsed, field.name)
        for field in dataclasses.fields(parsed)
        if field.name != "attachments"
    }
    view["attachments"] = [
        (
            a.name,
            a.content_type,
            a.content_id,
            a.is_inline,
            len(a.content),
            hashlib.sha1(a.content).hexdigest(),
        )
        for a in parsed.attachments
    ]
    return view


def same_reading(raw: bytes) -> tuple[Any, Any]:
    """``(what parse_message gives, what the code before the change gives)``, as plain data (an
    exception, if either raises, by type and text), and the two readings themselves compared."""
    now = outcome(lambda: parse_message(raw))
    then = outcome(lambda: old_parse_message(raw))
    if isinstance(now, ParsedMessage) and isinstance(then, ParsedMessage):
        assert now == then  # (the bytes too: the view below only names what differs)
        return reading_view(now), reading_view(then)
    return now, then


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #

HEAD = (
    b"From: Alice <alice@example.invalid>\r\nTo: Bob <bob@example.invalid>\r\n"
    b"Subject: Hello\r\nDate: Mon, 26 Oct 2026 09:00:00 +0000\r\n"
    b"Message-ID: <lean-1@example.invalid>\r\nMIME-Version: 1.0\r\n"
)
PDF = b"%PDF-1.4 pretend " + bytes(range(256)) * 4
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + bytes(range(256)) * 8
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)
ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:lean-1\r\n"
    b"DTSTART:20261101T100000Z\r\nDTEND:20261101T110000Z\r\nSUMMARY:Lean\r\n"
    b"ORGANIZER:mailto:olivia@remote.example\r\n"
    b"ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:alice@example.com\r\n"
    b"END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def b64(data: bytes, *, width: int = 76, eol: bytes = b"\r\n") -> bytes:
    """``data`` as base64 in lines of ``width`` characters (one line when 0), each ended by ``eol``
    (how a mail program writes it)."""
    encoded = base64.b64encode(data)
    if width <= 0:
        return encoded + eol
    return b"".join(encoded[i : i + width] + eol for i in range(0, len(encoded), width))


def wrapped(text: bytes, *, width: int = 76, eol: bytes = b"\r\n") -> bytes:
    """``text``, whatever it is, in lines of ``width`` characters (a damaged base64 is cut where it
    is, not where the encoder would)."""
    if width <= 0:
        return text + eol
    return b"".join(text[i : i + width] + eol for i in range(0, len(text), width)) or eol


def entity(*headers: str, body: bytes = b"") -> bytes:
    """One MIME entity: its header lines (text), a blank line and ``body``."""
    return "".join(h + "\r\n" for h in headers).encode("utf-8") + b"\r\n" + body


_BOUNDARIES = itertools.count(1)


def multipart(
    subtype: str,
    *parts: bytes,
    boundary: str | None = None,
    params: str = "",
    close: bool = True,
    preamble: bytes = b"",
    epilogue: bytes = b"",
) -> bytes:
    """A ``multipart/subtype`` entity of ``parts`` (each ends in the line break that belongs to
    the boundary after it), with a boundary of its own unless it is given one."""
    boundary = boundary or f"LB{next(_BOUNDARIES)}"
    mark = boundary.encode()
    body = preamble
    for part in parts:
        body += b"--" + mark + b"\r\n" + (part if part.endswith(b"\r\n") else part + b"\r\n")
    if close:
        body += b"--" + mark + b"--\r\n"
    return entity(f'Content-Type: multipart/{subtype}; boundary="{boundary}"{params}') + (
        body + epilogue
    )


def b64part(
    ctype: str,
    data: bytes,
    *,
    name: str | None = None,
    disposition: str | None = "attachment",
    cid: str | None = None,
    location: str | None = None,
    width: int = 76,
    eol: bytes = b"\r\n",
    body: bytes | None = None,
) -> bytes:
    headers = [
        f"Content-Type: {ctype}" + (f'; name="{name}"' if name else ""),
        "Content-Transfer-Encoding: base64",
    ]
    if disposition:
        headers.append(
            f"Content-Disposition: {disposition}" + (f'; filename="{name}"' if name else "")
        )
    if cid:
        headers.append(f"Content-ID: <{cid}>")
    if location:
        headers.append(f"Content-Location: {location}")
    return entity(*headers, body=b64(data, width=width, eol=eol) if body is None else body)


def text_part(
    subtype: str, text: str, *, charset: str = "utf-8", cte: str | None = "base64", extra: str = ""
) -> bytes:
    data = text.encode(charset)
    headers = [f'Content-Type: text/{subtype}; charset="{charset}"']
    if cte:
        headers.append(f"Content-Transfer-Encoding: {cte}")
    if extra:
        headers.append(extra)
    if cte == "base64":
        body = b64(data)
    elif cte == "quoted-printable":
        body = quopri.encodestring(data).replace(b"\n", b"\r\n")
    else:
        body = data + b"\r\n"
    return entity(*headers, body=body)


def message(top: bytes, *, head: bytes = HEAD) -> bytes:
    return head + top


def forwarded(
    inner: bytes, *, headers: tuple[str, ...] = ("Content-Disposition: attachment",)
) -> bytes:
    """A ``message/rfc822`` part holding ``inner`` (the header lines and body of a message)."""
    return entity("Content-Type: message/rfc822", *headers, body=inner)


#: One text in each charset the task names (and a few more): the bytes are what a legacy mailer
#: of that charset writes, in a body and, raw, in the headers.
CHARSETS = {
    "utf-8": "Grüße, 日本語, ☃",
    "iso-8859-1": "café résumé Åse",
    "shift_jis": "日本語のメール表",
    "gb2312": "会议通知，请准时参加",
    "gbk": "会议通知，请准时参加",
    "big5": "會議通知",
    "euc-kr": "회의 안내",
    "windows-1252": "“quoted” — dash €",
    "iso-2022-jp": "日本語",
}


def _charsets() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for charset, text in CHARSETS.items():
        word = base64.b64encode(text[:4].encode(charset)).decode()
        encoded = (
            f"From: =?{charset}?b?{word}?= <a@example.net>\r\nTo: bob@example.com\r\n"
            f"Subject: =?{charset}?b?{word}?=\r\nMIME-Version: 1.0\r\n"
        ).encode()
        legacy = (
            b"From: "
            + text[:3].encode(charset)
            + b" <a@example.net>\r\nTo: bob@example.com\r\nSubject: "
            + text[:5].encode(charset)
            + b"\r\nMIME-Version: 1.0\r\n"
        )
        body = multipart(
            "mixed", text_part("plain", text, charset=charset), b64part("application/pdf", PDF)
        )
        one = entity(
            f"Content-Type: text/plain; charset={charset}",
            "Content-Transfer-Encoding: base64",
            body=b64(text.encode(charset)),
        )
        out[f"{charset}: RFC 2047 headers, a base64 body in a multipart"] = encoded + body
        out[f"{charset}: raw 8-bit headers, a base64 body in a multipart"] = legacy + body
        out[f"{charset}: raw 8-bit headers, a one-part base64 body"] = legacy + one
        out[f"{charset}: raw 8-bit headers, an 8-bit body"] = legacy + entity(
            f"Content-Type: text/plain; charset={charset}",
            "Content-Transfer-Encoding: 8bit",
            body=text.encode(charset) + b"\r\n",
        )
    return out


def _damaged_base64() -> dict[str, bytes]:
    """Base64 as senders write it badly: every padding, junk characters, line breaks of every
    kind, text that is not base64 at all."""
    out: dict[str, bytes] = {}

    def attach(body: bytes, *, name: str = "d.bin") -> bytes:
        return message(
            multipart(
                "mixed",
                text_part("plain", "see attached", cte=None),
                entity(
                    f"Content-Type: application/octet-stream; name={name}",
                    "Content-Transfer-Encoding: base64",
                    "Content-Disposition: attachment",
                    body=body,
                ),
            )
        )

    for size in (999, 1000, 1001, 1002):  # each remainder of the three-byte groups
        data = bytes((i * 7 + 3) % 256 for i in range(size))
        text = base64.b64encode(data)
        variants = {
            "good": text,
            "short by one": text[:-1],
            "short by two": text[:-2],
            "short by three": text[:-3],
            "an extra =": text + b"=",
            "two extra =": text + b"==",
            "three extra =": text + b"===",
            "= in the middle": text[:100] + b"=" + text[100:],
            "padding in the middle": text[:100] + b"==" + text[100:],
            "a space": text[:50] + b" " + text[50:],
            "a tab": text[:50] + b"\t" + text[50:],
            "a star": text[:50] + b"*" + text[50:],
            "a dash (the URL alphabet)": text[:50] + b"-_" + text[50:],
            "a NUL": text[:50] + b"\x00" + text[50:],
            "an 8-bit byte": text[:50] + b"\xe9" + text[50:],
            "a vertical tab": text[:50] + b"\x0b" + text[50:],
            "a form feed": text[:50] + b"\x0c" + text[50:],
            "a form feed and an NEL": text[:50] + b"\x1c\x85" + text[50:],
            "garbage after the padding": text + b"garbage after",
            "a character missing": text[:60] + text[61:],
            "only junk": b"!!!!",
            "one character": b"A",
            "no characters": b"",
            "only padding": b"====",
        }
        for name, body in variants.items():
            out[f"base64, {size} bytes, {name}"] = attach(wrapped(body))
    data = bytes(range(256)) * 3
    for label, kwargs in {
        "bare LF": {"eol": b"\n"},
        "lone CR": {"eol": b"\r"},
        "one line": {"width": 0},
        "lines of 4": {"width": 4},
        "lines of 64": {"width": 64},
        "lines of 1000": {"width": 1000},
    }.items():
        out[f"base64 in {label}"] = attach(b64(data, **kwargs))  # ty: ignore[invalid-argument-type]
    good = b64(data)
    out["base64 with a blank line in the middle"] = attach(good[:200] + b"\r\n" + good[200:])
    out["base64 with a blank line first"] = attach(b"\r\n" + good)
    out["base64 with blank lines last"] = attach(good + b"\r\n\r\n\r\n")
    out["base64 with mixed line ends"] = attach(
        good.replace(b"\r\n", b"\n", 5).replace(b"\r\n", b"\r", 5)
    )
    out["base64 with trailing blanks on each line"] = attach(good.replace(b"\r\n", b"  \r\n"))
    out["base64 with the last line unterminated"] = attach(good.rstrip(b"\r\n"))
    out["base64 text that is not base64"] = attach(b"This is not base64 at all, sorry.\r\n" * 40)
    out["base64 of 8-bit text"] = attach(b"caf\xe9 r\xe9sum\xe9\r\n" * 40)
    return out


def _quoted_printable_and_other_encodings() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    qp = quopri.encodestring("Grüße = café\ttab  \nline two ends in space \n".encode())
    for label, body in {
        "quoted-printable": qp.replace(b"\n", b"\r\n"),
        "quoted-printable, a blank line last": qp.replace(b"\n", b"\r\n") + b"\r\n",
        "quoted-printable, blank lines last": qp.replace(b"\n", b"\r\n") + b"\r\n\r\n",
        "quoted-printable, a soft break last": b"abc=\r\n",
        "quoted-printable, a trailing space last": b"abc \r\n",
        "quoted-printable, bad escapes": b"abc=ZZ def=\r\n=E9=e9=\r\n",
        "quoted-printable, bare LF": qp,
    }.items():
        for kind, ctype in {
            "body": "text/plain; charset=utf-8",
            "file": "application/x-qp",
        }.items():
            out[f"{label} ({kind})"] = message(
                multipart(
                    "mixed",
                    entity(
                        f"Content-Type: {ctype}",
                        "Content-Transfer-Encoding: quoted-printable",
                        "Content-Disposition: attachment; filename=q.txt"
                        if kind == "file"
                        else "X-A: b",
                        body=body,
                    ),
                    text_part("plain", "next", cte=None),
                )
            )
    for cte in ("7bit", "8bit", "binary", "x-uuencode", "x-uue", "uuencode", "bogus", ""):
        body = (
            b"begin 644 f.bin\r\n"
            + b"".join(b"%c" % (32 + len(line)) + line + b"\r\n" for line in (b"abc", b"def"))
            + b"`\r\nend\r\n"
        )
        out[f"a {cte or 'blank'} encoding"] = message(
            multipart(
                "mixed",
                entity(
                    "Content-Type: application/octet-stream; name=u.bin",
                    f"Content-Transfer-Encoding: {cte}",
                    "Content-Disposition: attachment",
                    body=body + b"caf\xe9 \xff\r\n",
                ),
                b64part("image/png", PNG, name="p.png"),
            )
        )
    out["no encoding at all"] = message(
        multipart(
            "mixed",
            entity("Content-Type: application/pdf; name=n.pdf", "X-A: b", body=PDF + b"\r\n"),
            b64part("image/png", PNG, name="p.png"),
        )
    )
    return out


def _structures() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    pdf = b64part("application/pdf", PDF, name="a.pdf")
    jpeg = b64part("image/jpeg", JPEG, name="b.jpg", disposition="inline")
    out["plain"] = message(entity("Content-Type: text/plain", body=b"Hello\r\n"))
    out["a one-part message, a base64 pdf"] = message(
        entity(
            "Content-Type: application/pdf; name=a.pdf",
            "Content-Transfer-Encoding: base64",
            "Content-Disposition: attachment",
            body=b64(PDF),
        )
    )
    out["a one-part message, base64 text"] = message(
        entity(
            "Content-Type: text/plain; charset=utf-8",
            "Content-Transfer-Encoding: base64",
            body=b64("Grüße ☃\r\n".encode()),
        )
    )
    out["a one-part message, base64 html"] = message(
        entity(
            "Content-Type: text/html; charset=utf-8",
            "Content-Transfer-Encoding: base64",
            body=b64(b"<p>Hello <b>Bob</b></p>"),
        )
    )
    out["a one-part message, a base64 calendar"] = message(
        entity(
            "Content-Type: text/calendar; method=REQUEST; charset=utf-8",
            "Content-Transfer-Encoding: base64",
            body=b64(ICS),
        )
    )
    out["a one-part message, an empty base64 part"] = message(
        entity("Content-Type: image/png", "Content-Transfer-Encoding: base64")
    )
    out["multipart/mixed"] = message(multipart("mixed", text_part("plain", "Hello"), pdf, jpeg))
    out["multipart/alternative of base64 texts"] = message(
        multipart("alternative", text_part("plain", "hi ☃"), text_part("html", "<b>hi ☃</b>"))
    )
    out["multipart/alternative with the same file twice"] = message(
        multipart(
            "alternative",
            text_part("plain", "m"),
            pdf,
            b64part("application/pdf", PDF, name="a.pdf"),
        )
    )
    out["multipart/related with inline images (cid: and Content-Location)"] = message(
        multipart(
            "related",
            text_part(
                "html",
                '<img src="cid:logo"><img src="images/banner.png"><img src="cid:a%40b">',
                extra="Content-ID: <root@x>",
            ),
            b64part("image/png", PNG, name="logo.png", disposition="inline", cid="logo"),
            b64part(
                "image/png",
                PNG,
                name="banner.png",
                disposition="inline",
                location="images/banner.png",
            ),
            b64part("image/png", PNG, name="pct.png", disposition="inline", cid="a@b"),
            b64part("application/pdf", PDF, name="unreferenced.pdf", cid="u1"),
            params='; type="text/html"; start="<root@x>"',
        )
    )
    out["multipart/related, start names a later part"] = message(
        multipart(
            "related",
            b64part("image/png", PNG, name="logo.png", disposition="inline", cid="logo"),
            text_part("html", '<img src="cid:logo">', extra="Content-ID: <root@x>"),
            params='; start="<root@x>"',
        )
    )
    out["multipart/signed, a base64 signature"] = message(
        multipart(
            "signed",
            text_part("plain", "signed text", cte="7bit"),
            b64part("application/pkcs7-signature", PDF, name="smime.p7s"),
            params='; protocol="application/pkcs7-signature"',
        )
    )
    out["multipart/report with a base64 original"] = message(
        multipart(
            "report",
            text_part("plain", "your message bounced", cte="7bit"),
            entity(
                "Content-Type: message/delivery-status",
                body=b"Reporting-MTA: dns; example.invalid\r\n\r\n"
                b"Final-Recipient: rfc822; a@b.c\r\nAction: failed\r\n",
            ),
            forwarded(
                b"From: alice@example.invalid\r\nSubject: original\r\n"
                + multipart("mixed", text_part("plain", "o"), pdf)
            ),
            params="; report-type=delivery-status",
        )
    )
    out["multipart/digest"] = message(
        multipart(
            "digest",
            b"\r\nSubject: one\r\n\r\n1\r\n",
            entity("Content-Type: text/plain", body=b"two\r\n"),
            b"Content-Type: message/rfc822\r\n\r\nSubject: three\r\n\r\n3\r\n",
        )
    )
    out["a part with no file name"] = message(
        multipart(
            "mixed",
            text_part("plain", "x"),
            b64part("application/octet-stream", PDF, disposition="attachment"),
            b64part("image/jpeg", JPEG, disposition=None),
            b64part("image/jpeg", JPEG, disposition="inline"),
        )
    )
    out["a part with a file name in RFC 2231 and RFC 2047"] = message(
        multipart(
            "mixed",
            text_part("plain", "x"),
            entity(
                "Content-Type: application/pdf",
                "Content-Transfer-Encoding: base64",
                "Content-Disposition: attachment; filename*=utf-8''r%C3%A9sum%C3%A9.pdf",
                body=b64(PDF),
            ),
            entity(
                "Content-Type: application/pdf; name==?utf-8?b?w6k=?=.pdf",
                "Content-Transfer-Encoding: base64",
                body=b64(PDF),
            ),
        )
    )
    out["a zero-length attachment"] = message(
        multipart(
            "mixed",
            text_part("plain", "x"),
            b64part("application/octet-stream", b"", name="empty.bin", body=b""),
            b64part("application/octet-stream", b"", name="blank.bin", body=b"\r\n\r\n"),
            b64part("application/octet-stream", b"", name="padding.bin", body=b"=\r\n"),
        )
    )
    out["a text/calendar alternative (base64)"] = message(
        multipart(
            "alternative",
            text_part("plain", "meeting"),
            b64part("text/calendar; method=REQUEST; charset=utf-8", ICS, disposition=None),
        )
    )
    out["a text/calendar attachment (a file name)"] = message(
        multipart(
            "mixed",
            text_part("plain", "meeting"),
            b64part("text/calendar; method=REQUEST", ICS, name="invite.ics"),
        )
    )
    out["a calendar invite beside photos"] = message(
        multipart(
            "mixed",
            multipart(
                "alternative",
                text_part("plain", "meeting"),
                b64part("text/calendar; method=REQUEST; charset=utf-8", ICS, disposition=None),
            ),
            pdf,
            jpeg,
        )
    )
    out["a nested message/rfc822 with photos"] = message(
        multipart(
            "mixed",
            text_part("plain", "see the forward"),
            forwarded(
                b"From: Dan <dan@example.net>\r\nSubject: The original: caf\xc3\xa9\r\n"
                b"MIME-Version: 1.0\r\n"
                + multipart("mixed", text_part("plain", "inner"), pdf, jpeg),
                headers=("Content-Disposition: attachment",),
            ),
            pdf,
        )
    )
    out["a nested message/rfc822 that is one base64 part"] = message(
        multipart(
            "mixed",
            text_part("plain", "see the forward"),
            forwarded(
                b"From: Dan <dan@example.net>\r\nSubject: one part\r\n"
                b"Content-Type: application/pdf; name=in.pdf\r\n"
                b"Content-Transfer-Encoding: base64\r\n\r\n" + b64(PDF)
            ),
        )
    )
    out["a nested message/rfc822 with a base64 text body, no file name"] = message(
        multipart(
            "mixed",
            forwarded(
                b"From: Dan <dan@example.net>\r\nSubject: Re: =?utf-8?q?caf=C3=A9?=\r\n"
                b"Content-Type: text/plain; charset=utf-8\r\n"
                b"Content-Transfer-Encoding: base64\r\n\r\n" + b64("inner ☃".encode()),
                headers=(),
            ),
            pdf,
        )
    )
    out["message/rfc822 inside message/rfc822, with photos"] = message(
        multipart(
            "mixed",
            forwarded(
                b"From: a@b.c\r\nContent-Type: message/rfc822\r\n\r\n"
                b"From: d@e.f\r\nSubject: deepest\r\n"
                + multipart("mixed", text_part("plain", "deep"), pdf)
            ),
        )
    )
    out["message/rfc822 with a base64 encoding (as a few mailers write it)"] = message(
        multipart(
            "mixed",
            text_part("plain", "x"),
            entity(
                "Content-Type: message/rfc822",
                "Content-Transfer-Encoding: base64",
                "Content-Disposition: attachment",
                body=b64(b"From: a@b.c\r\nSubject: s\r\n\r\nbody\r\n"),
            ),
        )
    )
    out["a multipart with a base64 encoding and no boundary"] = (
        HEAD
        + b"Content-Type: multipart/mixed\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + b64(b"just text")
    )
    out["a multipart with a base64 encoding and no start boundary"] = (
        HEAD
        + b'Content-Type: multipart/mixed; boundary="LBX"\r\n'
        + b"Content-Transfer-Encoding: base64\r\n\r\n"
        + b64(b"just text")
    )
    out["a part cut off before its closing boundary"] = message(
        multipart("mixed", text_part("plain", "x"), pdf, close=False)
    )
    out["a preamble and an epilogue"] = message(
        multipart(
            "mixed",
            text_part("plain", "x"),
            pdf,
            preamble=b"the preamble\r\n",
            epilogue=b"the epilogue\r\n",
        )
    )
    out["520 base64 parts (the entity limit cuts the 501st)"] = message(
        multipart(
            "mixed",
            *[b64part("application/x-a", b"part %d" % i, name=f"a{i}.bin") for i in range(520)],
        )
    )
    out["480 base64 parts (under the limit)"] = message(
        multipart(
            "mixed",
            *[b64part("application/x-a", b"part %d" % i, name=f"a{i}.bin") for i in range(480)],
        )
    )
    out["500 nested forwards cut by the entity limit"] = message(
        forwarded(
            b"".join(b"From: a@b.c\r\nContent-Type: message/rfc822\r\n\r\n" for _ in range(300))
            + b"From: a@b.c\r\n"
            + multipart("mixed", pdf, jpeg)
        )
    )
    out["a phone's photos (3 x 200 KiB)"] = phone_message(photos=3, photo_bytes=200 * 1024)
    return out


def _cte_values() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for value in TRANSFER_ENCODINGS:
        out[f"Content-Transfer-Encoding: {value!r} on a base64 body"] = message(
            multipart(
                "mixed",
                entity(
                    "Content-Type: text/plain; charset=utf-8",
                    f"Content-Transfer-Encoding: {value}",
                    body=b64(b"Hello world, this is a base64 body"),
                ),
                entity(
                    "Content-Type: application/octet-stream; name=x.bin",
                    f"Content-Transfer-Encoding: {value}",
                    "Content-Disposition: attachment",
                    body=b64(PDF),
                ),
            )
        )
    return out


def _corpus() -> dict[str, bytes]:
    corpus: dict[str, bytes] = {}
    corpus.update(_structures())
    corpus.update(_charsets())
    corpus.update(_damaged_base64())
    corpus.update(_quoted_printable_and_other_encodings())
    corpus.update(_cte_values())
    # the shapes of mime_fixtures.py, the calendar clients (tests/support/imip_shapes.py) and TNEF
    # (tests/support/tnef_builder.py) that the delivery-reading tests read, and the whole of the
    # parse-layer tests'
    corpus.update({f"delivery corpus: {name}": raw for name, raw in DELIVERY_CORPUS.items()})
    corpus.update({f"parse corpus: {name}": raw for name, raw in EVERY.items()})
    corpus["mime_fixtures: a calendar alternative"] = mf.message(
        mf.multipart("alternative", mf.text("plain", "m"), mf.CALENDAR_ALTERNATIVE)
    )
    corpus["a winmail.dat beside a pdf, base64"] = message(
        multipart(
            "mixed",
            text_part("plain", "see attached"),
            b64part(
                "application/ms-tnef",
                tb.tnef(tb.file_attachment("r.pdf", PDF)),
                name="winmail.dat",
                disposition=None,
            ),
            b64part("application/pdf", PDF, name="a.pdf"),
        )
    )
    corpus["an Outlook invitation beside photos"] = imip_shapes.outlook_mail(
        "alice@example.com", uid="outlook-lean"
    )
    return corpus


# --------------------------------------------------------------------------- #
# 400 random messages of every encoding and every damage
# --------------------------------------------------------------------------- #

_CTES: list[str | None] = [
    *["base64"] * 8,
    "BASE64",
    "Base64",
    " base64 ",
    "base64 (comment)",
    "base64\t",
    "quoted-printable",
    "7bit",
    "8bit",
    "binary",
    "x-uuencode",
    "bogus",
    None,
]
_TYPES = [
    "text/plain; charset=utf-8",
    "text/plain; charset=iso-8859-1",
    "text/plain; charset=shift_jis",
    "text/plain; charset=gb2312",
    "text/plain; charset=bogus-charset",
    "text/plain",
    "text/html; charset=utf-8",
    "text/calendar; method=REQUEST; charset=utf-8",
    "text/calendar; method=CANCEL",
    "image/png",
    "image/jpeg",
    "application/pdf",
    "application/octet-stream",
    "application/ms-tnef",
    "audio/basic",
]
_JUNK = [
    b" ",
    b"\t",
    b"*",
    b"-",
    b"_",
    b"!",
    b"\x00",
    b"\xe9",
    b"\xff",
    b"\x0b",
    b"\x0c",
    b".",
    b"@",
]


def _damage(rng: random.Random, text: bytes) -> bytes:
    for _ in range(rng.choice([0, 0, 1, 1, 2, 3])):
        op = rng.choice(["short", "pad", "junk", "drop", "garbage", "equals"])
        at = rng.randrange(len(text) + 1)
        if op == "short":
            text = text[: max(0, len(text) - rng.randint(1, 3))]
        elif op == "pad":
            text += b"=" * rng.randint(1, 3)
        elif op == "junk":
            text = text[:at] + rng.choice(_JUNK) + text[at:]
        elif op == "drop" and text:
            text = text[: at - 1 if at else 0] + text[at:]
        elif op == "garbage":
            text += rng.choice([b"==garbage", b" trailing words", b"\x80\x81"])
        elif op == "equals":
            text = text[:at] + b"=" + text[at:]
    return text


def _lines(rng: random.Random, text: bytes) -> bytes:
    width = rng.choice([76, 76, 76, 64, 60, 4, 0, 100, 1000])
    mixed = rng.random() < 0.15
    eol = rng.choice([b"\r\n", b"\r\n", b"\r\n", b"\n", b"\r"])
    pieces = [text[i : i + width] for i in range(0, len(text), width)] if width else [text]
    out = b""
    for piece in pieces:
        out += piece + (rng.choice([b"\r\n", b"\n", b"\r"]) if mixed else eol)
        if rng.random() < 0.03:
            out += eol  # a blank line
    if rng.random() < 0.1:
        out = eol + out
    if rng.random() < 0.1:
        out = out.rstrip(b"\r\n")
    return out


def _body(rng: random.Random, cte: str | None) -> bytes:
    kind = (cte or "").strip().lower()
    if kind.startswith("base64"):
        data = rng.randbytes(rng.choice([0, 1, 2, 3, 10, 57, 100, 1000, 3000]))
        return _lines(rng, _damage(rng, base64.b64encode(data)))
    if kind == "quoted-printable":
        text = "café =20 line ü\nsecond line  \n".encode()
        return quopri.encodestring(text).replace(b"\n", rng.choice([b"\r\n", b"\n"]))
    return rng.choice([b"plain words\r\n", b"caf\xe9 \xff\r\n", b"", b"x\r\n\r\n", b"line\rcr\r\n"])


def _leaf(rng: random.Random) -> bytes:
    ctype = rng.choice(_TYPES)
    cte = rng.choice(_CTES)
    headers = [f"Content-Type: {ctype}"]
    if cte is not None:
        headers.append(f"Content-Transfer-Encoding: {cte}")
    roll = rng.random()
    if roll < 0.35:
        headers.append(f'Content-Disposition: attachment; filename="f{rng.randint(0, 99)}.bin"')
    elif roll < 0.5:
        headers.append("Content-Disposition: inline")
    if rng.random() < 0.2:
        headers.append(f"Content-ID: <c{rng.randint(0, 5)}@x>")
    if ctype.startswith("text/calendar") and rng.random() < 0.7:
        body = b64(ICS.replace(b"REQUEST", rng.choice([b"REQUEST", b"CANCEL", b"REPLY"])))
        return entity(*headers[:1], "Content-Transfer-Encoding: base64", *headers[2:], body=body)
    return entity(*headers, body=_body(rng, cte))


def _fuzz_entity(rng: random.Random, depth: int, ids: list[int]) -> bytes:
    roll = rng.random()
    if depth < 3 and roll < 0.35:
        ids[0] += 1
        subtype = rng.choice(
            ["mixed", "mixed", "alternative", "related", "digest", "signed", "report", "bogus"]
        )
        parts = [_fuzz_entity(rng, depth + 1, ids) for _ in range(rng.randint(0, 4))]
        return multipart(
            subtype,
            *parts,
            boundary=f"=_b{ids[0]}",
            close=rng.random() < 0.85,
            preamble=rng.choice([b"", b"", b"preamble\r\n"]),
            epilogue=rng.choice([b"", b"", b"epilogue\r\n"]),
        )
    if depth < 3 and roll < 0.45:
        cte = rng.choice([None, None, "7bit", "base64"])
        inner = (
            b"From: inner@example.net\r\nSubject: inner\r\nMIME-Version: 1.0\r\n"
            + _fuzz_entity(rng, depth + 1, ids)
        )
        if cte == "base64":
            inner = b64(inner)
        return entity(
            "Content-Type: message/rfc822",
            *(["Content-Disposition: attachment"] if rng.random() < 0.5 else []),
            *([f"Content-Transfer-Encoding: {cte}"] if cte else []),
            body=inner,
        )
    return _leaf(rng)


def _fuzz_message(seed: int) -> bytes:
    rng = random.Random(seed)
    head = HEAD if rng.random() < 0.8 else b"From: a@b.c\r\n"
    return head + _fuzz_entity(rng, 0, [0])


FUZZ = [_fuzz_message(seed) for seed in range(400)]
CORPUS = _corpus()


# --------------------------------------------------------------------------- #
# The tree
# --------------------------------------------------------------------------- #


def lean_matches_stock(
    raw: bytes,
    *,
    policy: Any = DEFAULT_POLICY,
    max_parts: int = DEFAULT_MAX_MIME_PARTS,
    factory: Any = None,
) -> list[Any]:
    """Parse ``raw`` as a lean tree (``factory``) and as the stock tree, and compare them part by
    part: the header fields as written, what the parser noted, the preamble and the epilogue, each
    leaf's payload decoded (the lean one as its reader will ask for it) and, where a leaf kept its
    text, the text. Returns the lean tree's parts."""
    factory = factory or headerguard.DecodedMessage
    lean = parse_bytes(raw, policy, max_parts=max_parts, factory=factory)
    stock = parse_bytes(raw, policy, max_parts=max_parts)
    lean_parts, stock_parts = list(lean.walk()), list(stock.walk())
    assert len(lean_parts) == len(stock_parts)
    for index, (a, b) in enumerate(zip(lean_parts, stock_parts, strict=True)):
        where = (index, a.get_content_type())
        assert list(a.raw_items()) == list(b.raw_items()), where
        assert (a.preamble, a.epilogue) == (b.preamble, b.epilogue), where
        assert a.is_multipart() == b.is_multipart(), where
        assert a.get_unixfrom() == b.get_unixfrom(), where
        if a.is_multipart():
            continue
        # (a leaf cut off before its payload was set raises in the stdlib's decode, in both trees)
        assert outcome(lambda a=a: a.get_payload(decode=True)) == outcome(
            lambda b=b: b.get_payload(decode=True)
        ), where
        if not getattr(a, "_released", False):
            assert a.get_payload() == b.get_payload(), where
        names = lambda m: sorted(type(d).__name__ for d in m.defects)  # noqa: E731
        assert names(a) == names(b), where
    return lean_parts


def released(parts: list[Any]) -> list[Any]:
    return [p for p in parts if getattr(p, "_released", False)]


@pytest.fixture(scope="module")
def big() -> bytes:
    raw = phone_message()
    assert len(raw) >= 8 * MIB
    return raw


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #


def test_a_reading_costs_the_decoded_bytes_and_one_part(big: bytes, gc_quiet: None) -> None:
    """Was 2.2 x: the tree (1.0 x, every base64 part as its text), the decoded attachments it
    returned (0.73 x) and the part being decoded (0.5 x). The peak is now the bytes decoded so far
    and the part in flight."""
    peak, parsed = traced_peak(lambda: parse_message(big))
    assert len(parsed.attachments) == 8
    assert peak <= 1.6 * len(big), times(peak, big)


def test_what_is_alive_after_a_reading_is_the_decoded_bytes_and_no_tree(
    big: bytes, gc_quiet: None
) -> None:
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        with watched_messages() as made:
            parsed = parse_message(big)
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    decoded = sum(len(a.content) for a in parsed.attachments)
    assert made and alive(made) == 0, f"{alive(made)} of {len(made)} messages of the tree are alive"
    assert decoded <= held <= decoded + 0.05 * len(big), (held, decoded)
    assert decoded >= 0.7 * len(big)


def test_a_prepared_delivery_costs_the_decoded_bytes_and_one_part(
    big: bytes, gc_quiet: None
) -> None:
    """``prepare_delivery`` parses the message twice, for the reading and for the calendar probe:
    the tree of the second parse stood next to the first one's decoded bytes (1.8 x)."""
    peak, prepared = traced_peak(lambda: prepare_delivery(big))
    assert len(prepared.parsed.attachments) == 8
    assert peak <= 1.7 * len(big), times(peak, big)


def test_the_calendar_reading_of_a_message_of_photos_costs_a_part(
    big: bytes, gc_quiet: None
) -> None:
    """It reads nothing of a photo, so it keeps nothing of one: the part in flight, and no more."""
    peak, calendar = traced_peak(lambda: read_calendar(big))
    assert calendar == CalendarReading(None, None, None, None, "")
    assert peak <= 0.5 * len(big), times(peak, big)


def _shape(photos: int, kib: int) -> bytes:
    return phone_message(photos=photos, photo_bytes=kib * 1024, seed=photos)


SHAPES = {
    "nine parts, a phone's photos": (8, 768),
    "twenty small parts": (20, 256),
    "sixty small parts": (60, 100),
    "three large parts": (3, 3072),
    "two larger parts": (2, 4096),
    "one large part": (1, 8192),
}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_no_shape_of_message_costs_more_than_it_did(shape: str, gc_quiet: None) -> None:
    """The peak is the bytes decoded so far (0.75 x the text of the parts before the last) and one
    part in flight (the parser's line list and joined text, and the bytes it is turned into: 3.7 x
    the part). It is under the old peak, and under that, in every shape."""
    raw = _shape(*SHAPES[shape])
    total = len(raw)
    largest = max(len(part) for part in raw.split(b"--B\r\n"))
    peak, _ = traced_peak(lambda: parse_message(raw))
    before, _ = traced_peak(lambda: old_parse_message(raw))
    model = 0.85 * (total - largest) + 3.8 * largest + 0.05 * total
    assert peak < before, f"{peak / total:.2f} x, it was {before / total:.2f} x"
    assert peak <= model, f"{times(peak, raw)}; the model allows {model / total:.2f} x"


def test_a_message_with_a_part_of_every_size_reads_the_same_in_less(gc_quiet: None) -> None:
    rng = random.Random(7)
    parts = [
        b64part("application/octet-stream", rng.randbytes(size), name=f"f{n}.bin")
        for n, size in enumerate([10, 200_000, 3, 1_500_000, 70_000, 0, 600_000, 12])
    ]
    raw = message(multipart("mixed", text_part("plain", "hello"), *parts))
    peak, parsed = traced_peak(lambda: parse_message(raw))
    before, then = traced_peak(lambda: old_parse_message(raw))
    assert parsed == then
    assert peak < 0.8 * before, f"{times(peak, raw)}; it was {times(before, raw)}"


# --------------------------------------------------------------------------- #
# What the lock probe sees
# --------------------------------------------------------------------------- #


def test_a_reading_is_one_whole_parse_and_writes_nothing_back(big: bytes) -> None:
    with lock_probe() as probe:
        parse_message(big)
    probe.assert_whole_parses(1)
    assert probe.serializations() == []


def test_the_probe_still_sees_the_decode_of_each_photo(big: bytes) -> None:
    """The decode is made as the parser sets the part, not by a ``get_payload`` call at the walk:
    The lock-probe tests count decodes as the probe sees them, so the probe sees these as the
    decode they replace (a decode inside a write transaction is still found)."""
    with lock_probe() as probe:
        parse_message(big)
    assert [op.size for op in probe.decodes()] == [768 * 1024] * 8


def test_a_prepared_delivery_is_the_reading_and_the_calendar_probe(big: bytes) -> None:
    """Two whole parses and no write-back (a later change makes it one)."""
    with lock_probe() as probe:
        prepare_delivery(big)
    assert 1 <= len(probe.whole_parses()) <= 2
    assert probe.serializations() == []


def test_the_parse_is_fed_in_pieces_when_the_tree_is_lean(
    big: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parse layer's pieces: a lean tree is built by the same feed parser, from the same
    64 KiB."""
    fed: list[int] = []
    original = headerguard.BytesFeedParser.feed

    def spy(self: Any, data: Any) -> None:
        fed.append(len(data))
        original(self, data)

    monkeypatch.setattr(headerguard.BytesFeedParser, "feed", spy)
    parse_message(big)
    assert sum(fed) == len(big) and max(fed) <= 64 * 1024


# --------------------------------------------------------------------------- #
# The lean tree
# --------------------------------------------------------------------------- #

PHOTOS_FORWARDED = CORPUS["a nested message/rfc822 with photos"]


def test_parse_bytes_builds_the_tree_it_always_did_unless_given_a_factory() -> None:
    plain = parse_bytes(PHOTOS_FORWARDED)
    # (the entity of every parse is an EmailMessage that writes what it read)
    assert {type(p) for p in plain.walk()} == {headerguard._WritableMessage}
    assert all(isinstance(p, EmailMessage) for p in plain.walk())
    lean = parse_bytes(PHOTOS_FORWARDED, factory=headerguard.DecodedMessage)
    assert {type(p) for p in lean.walk()} == {headerguard.DecodedMessage}
    other = parse_bytes(PHOTOS_FORWARDED, SMTP_POLICY, factory=headerguard.CalendarMessage)
    assert {type(p) for p in other.walk()} == {headerguard.CalendarMessage}
    assert all(isinstance(p, EmailMessage) for p in lean.walk())


def test_a_base64_leaf_has_its_bytes_and_no_text() -> None:
    raw = CORPUS["multipart/mixed"]
    lean = parse_bytes(raw, factory=headerguard.DecodedMessage)
    stock = parse_bytes(raw)
    leaves = [p for p in lean.walk() if not p.is_multipart()]
    assert [getattr(p, "_released", False) for p in leaves] == [True, True, True]  # all base64
    for leaf, twin in zip(leaves, [p for p in stock.walk() if not p.is_multipart()], strict=True):
        assert leaf.get_payload(decode=True) == twin.get_payload(decode=True)
    pdf = leaves[1]
    assert pdf.get_payload(decode=True) == PDF
    assert pdf.get_payload(decode=True) is pdf.get_payload(decode=True)  # no second decode
    assert pdf._payload == ""  # the text is gone


def test_the_reading_makes_no_second_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every photo is decoded once, by the parser, and the reading takes those bytes: the standard
    library's ``get_payload`` is not asked to decode one of them again (it is, for the one part
    of the message that is text and was not decoded early)."""
    asked: list[str] = []
    original = Message.get_payload

    def spy(self: Message, i: Any = None, decode: bool = False) -> Any:
        if decode:
            asked.append(self.get_content_type())
        return original(self, i, decode)

    monkeypatch.setattr(Message, "get_payload", spy)
    parsed = parse_message(phone_message(photos=3, photo_bytes=64 * 1024))
    assert len(parsed.attachments) == 3
    assert asked == ["text/plain"]


def test_a_lean_tree_that_is_written_out_fails_and_does_not_lose_its_attachments() -> None:
    raw = message(
        multipart(
            "mixed",
            text_part("plain", "Hello", cte="7bit"),
            b64part("application/pdf", PDF, name="a.pdf"),
        )
    )
    lean = parse_bytes(raw, factory=headerguard.DecodedMessage)
    pdf = next(p for p in lean.walk() if p.get_content_type() == "application/pdf")
    for write in (
        lean.as_bytes,
        lean.as_string,
        lambda: bytes(lean),
        lambda: str(lean),
        pdf.as_bytes,
        pdf.get_payload,
        lambda: pdf.get_payload(decode=False),
    ):
        with pytest.raises(headerguard.LeanTreeError):
            write()
    # (what the stdlib refuses for a leaf, it refuses as ever)
    with pytest.raises(TypeError):
        pdf.get_payload(0)
    text = next(p for p in lean.walk() if p.get_content_type() == "text/plain")
    assert text.get_payload() == "Hello"  # a leaf that kept its text gives it


def test_a_message_inside_a_message_keeps_its_text_and_is_written_back_whole() -> None:
    """A forwarded message is an attachment of its own, written out by ``as_bytes``: nothing under
    a ``message/*`` is decoded, and what is written is what the stock tree writes."""
    lean = parse_bytes(PHOTOS_FORWARDED, factory=headerguard.DecodedMessage)
    stock = parse_bytes(PHOTOS_FORWARDED)
    lean_part = next(p for p in lean.walk() if p.get_content_type() == "message/rfc822")
    stock_part = next(p for p in stock.walk() if p.get_content_type() == "message/rfc822")
    (lean_inner,), (stock_inner,) = lean_part.get_payload(), stock_part.get_payload()
    assert lean_inner.as_bytes() == stock_inner.as_bytes()
    inside = list(lean_inner.walk())
    assert len(inside) >= 4 and released(inside) == []
    outside = [p for p in lean.walk() if p not in inside and not p.is_multipart()]
    assert released(outside)  # ... and the ones beside it are decoded
    parts = lean_matches_stock(PHOTOS_FORWARDED)
    assert released(parts)


def test_only_base64_leaves_are_decoded() -> None:
    for name in (
        "quoted-printable (body)",
        "quoted-printable, blank lines last (file)",
        "a 7bit encoding",
        "a 8bit encoding",
        "a binary encoding",
        "a x-uuencode encoding",
        "a bogus encoding",
        "a blank encoding",
        "no encoding at all",
    ):
        parts = lean_matches_stock(CORPUS[name])
        kept = [p for p in parts if not p.is_multipart() and p.get_content_type() != "image/png"]
        assert kept and released(kept) == [], name


def test_a_leaf_with_8_bit_junk_in_its_base64_is_decoded_to_what_the_standard_library_decodes() -> (
    None
):
    """Its text holds a surrogate (the parser's name for a byte that is not ASCII): the part is
    decoded as it is parsed, with the byte put back, and its bytes and the defects its decode notes
    are the standard library's (``lean_matches_stock``). Once such a part was left for
    the reader, which decoded the text of the whole leaf (28 x the message for 8 MiB of lines of
    four characters, 8-bit bytes among them)."""
    raw = CORPUS["base64, 1000 bytes, an 8-bit byte"]
    parts = lean_matches_stock(raw)
    leaf = next(p for p in parts if p.get_content_type() == "application/octet-stream")
    assert getattr(leaf, "_released", False)
    assert parse_message(raw) == old_parse_message(raw)


def _no_line_breaks(text: str) -> str:
    return text.replace("\r", "").replace("\n", "")


@pytest.mark.parametrize(
    "error",
    [RecursionError("stack"), ValueError("a defect"), KeyError("anything"), OSError("odd")],
    ids=["recursion", "value", "key", "os"],
)
def test_a_decode_that_fails_early_loses_nothing(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parse that runs out of stack is read as "cut short" by ``parse_bytes``: an early decode
    that failed, and was let through, would leave a part with neither its text nor its bytes. The
    part keeps its text (but for its line breaks, which decode to what they did) and is decoded
    where it always was."""

    def fail(encoded: bytes) -> Any:
        raise error

    monkeypatch.setattr(headerguard, "_decode_b", fail)
    raw = CORPUS["multipart/mixed"]
    lean = parse_bytes(raw, factory=headerguard.DecodedMessage)
    stock = parse_bytes(raw)
    leaves = [p for p in lean.walk() if not p.is_multipart()]
    assert len(leaves) == 3 and released(leaves) == []
    for leaf, twin in zip(leaves, [p for p in stock.walk() if not p.is_multipart()], strict=True):
        assert _no_line_breaks(leaf.get_payload()) == _no_line_breaks(twin.get_payload())
        assert leaf.get_payload(decode=True) == twin.get_payload(decode=True)
    now, then = same_reading(raw)
    assert now == then and now["attachments"]


def raised_by(call: Any) -> Exception:
    try:
        call()
    except Exception as error:  # noqa: BLE001 - the one the call raises
        return error
    raise AssertionError("it did not raise")


def test_a_defect_a_policy_raises_is_met_where_it_always_was() -> None:
    """A policy that raises on a defect (``raise_on_defect``) raised it out of ``_attachment``,
    where the reader decoded the part. The early decode must not raise it from inside the parser:
    it leaves the text, and the reader meets the defect at the same call as before."""
    strict = headerguard.DEFAULT_POLICY.clone(raise_on_defect=True)
    raw = CORPUS["base64, 1000 bytes, short by one"]
    lean = parse_bytes(raw, strict, factory=headerguard.DecodedMessage)
    stock = parse_bytes(raw, strict)
    leaf = next(p for p in lean.walk() if p.get_content_type() == "application/octet-stream")
    twin = next(p for p in stock.walk() if p.get_content_type() == "application/octet-stream")
    assert not leaf._released
    with pytest.raises(type(raised_by(lambda: twin.get_payload(decode=True)))):
        leaf.get_payload(decode=True)


def test_an_error_in_memory_is_the_parses_as_it_would_be_anywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memory that is gone is not a part's to hide: it is raised, as the decode would have raised it
    where it was read, and the tree is not left with a hole."""

    def fail(encoded: bytes) -> Any:
        raise MemoryError

    monkeypatch.setattr(headerguard, "_decode_b", fail)
    with pytest.raises(MemoryError):
        parse_bytes(CORPUS["multipart/mixed"], factory=headerguard.DecodedMessage)
    with pytest.raises(MemoryError):
        parse_message(CORPUS["multipart/mixed"])


def test_the_stack_running_out_under_a_decode_loses_no_attachment() -> None:
    """Whatever depth the stack gives out at, a part that is in the tree is the part that was
    sent: decoded, or with its text, never empty. The limit is lowered one frame at a time past
    where the parser still gets as far as the part but its decode no longer fits: the part is then
    in the tree with its text, and is decoded where the reader asks."""
    data = bytes(range(256)) * 5
    depth = 30
    raw = (
        b"From: a@b.c\r\n"
        + b"".join(
            b"Content-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n" % (i, i)
            for i in range(depth)
        )
        + b"Content-Type: application/x-leaf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + b64(data)
        + b"".join(b"--B%d--\r\n" % i for i in reversed(range(depth)))
    )
    states = {"decoded": 0, "text kept": 0, "cut off": 0}
    for frames in range(25, 70):
        with recursion_limit_above_here(frames):
            lean = parse_bytes(raw, max_parts=100_000, factory=headerguard.DecodedMessage)
        leaves = [p for p in lean.walk() if p.get_content_type() == "application/x-leaf"]
        if not leaves:
            states["cut off"] += 1
            continue
        (leaf,) = leaves
        states["text kept" if not getattr(leaf, "_released", False) else "decoded"] += 1
        assert leaf.get_payload(decode=True) == data, frames
    assert states["decoded"] > 10 and states["cut off"] > 5, states
    assert states["text kept"] >= 1, f"the stack never gave out under a decode: {states}"


def test_the_early_decode_is_the_standard_librarys_on_any_text() -> None:
    """2000 texts made of the alphabet, junk, padding and line ends of every kind: one part each,
    decoded as the parser sets it, and as ``get_payload(decode=True)`` decodes it, with the same
    defects noted."""
    rng = random.Random(11)
    for index in range(2000):
        data = rng.randbytes(rng.randint(0, 300))
        text = _lines(rng, _damage(rng, base64.b64encode(data)))
        raw = (
            b"Content-Type: application/x-t\r\nContent-Transfer-Encoding: "
            + rng.choice([b"base64", b"BASE64", b" Base64 "])
            + b"\r\n\r\n"
            + text
        )
        parts = lean_matches_stock(raw)
        assert len(parts) == 1, (index, raw)


def test_removing_line_breaks_is_what_splitlines_and_join_do() -> None:
    """The one liberty the early decode takes with the standard library's: ``bytes.translate`` for
    ``b"".join(text.splitlines())``. They agree on every byte string (``bytes.splitlines`` breaks
    at CR and LF only: not at a vertical tab, a form feed, an NEL)."""
    rng = random.Random(5)
    alphabet = [
        b"\r",
        b"\n",
        b"\r\n",
        b"a",
        b"=",
        b"\x0b",
        b"\x0c",
        b"\x1c",
        b"\x85",
        b"\x00",
        b" ",
    ]
    for _ in range(3000):
        text = b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        assert text.translate(None, b"\r\n") == b"".join(text.splitlines()), text


def test_a_calendar_tree_keeps_the_text_of_a_calendar_part_and_lets_go_of_the_rest() -> None:
    raw = CORPUS["a calendar invite beside photos"]
    lean = parse_bytes(raw, factory=headerguard.CalendarMessage)
    stock = parse_bytes(raw)
    kinds = {}
    for part in lean.walk():
        if part.is_multipart():
            continue
        kinds[part.get_content_type()] = getattr(part, "_released", False)
    assert kinds == {
        "text/plain": True,
        "text/calendar": False,
        "application/pdf": True,
        "image/jpeg": True,
    }
    calendar = next(p for p in lean.walk() if p.get_content_type() == "text/calendar")
    twin = next(p for p in stock.walk() if p.get_content_type() == "text/calendar")
    assert calendar.get_content() == twin.get_content() == ICS.decode()
    photo = next(p for p in lean.walk() if p.get_content_type() == "application/pdf")
    for ask in (photo.get_payload, lambda: photo.get_payload(decode=True), lean.as_bytes):
        with pytest.raises(headerguard.LeanTreeError):
            ask()
    assert [list(p.raw_items()) for p in lean.walk()] == [list(p.raw_items()) for p in stock.walk()]


def test_only_the_readers_that_never_write_use_a_lean_tree() -> None:
    """Every ``parse_bytes`` call in the server that is given a ``factory``: the reading, which
    never writes its tree back out, and the calendar reading. The rest keep the whole tree, and
    most of them write it (``as_bytes``), or hand it on.

    The reading is ``mime.read_tree`` (which ``parse_message``
    calls), and the check that is made on the way it is read, ``headerguard.parse_checked``, hands
    on the factory it was given: its callers that give one are ``read_tree`` and,
    ``HeaderLimits.check`` for a message compat32 cannot read: the door's own reading is the answer
    there, and its tree is let go of at once and never leaves the method."""
    found: set[tuple[str, str, str]] = set()
    checked: set[tuple[str, str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "factory=" not in text:
            continue
        tree = ast.parse(text)
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(function):
                if not isinstance(call, ast.Call):
                    continue
                name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                if name not in ("parse_bytes", "parse_checked"):
                    continue
                for keyword in call.keywords:
                    if keyword.arg == "factory":
                        where = (
                            str(path.relative_to(SRC)),
                            function.name,
                            ast.unparse(keyword.value),
                        )
                        (found if name == "parse_bytes" else checked).add(where)
    assert found == {
        ("content/mime.py", "read_tree", "DecodedMessage"),
        ("content/headerguard.py", "parse_checked", "factory"),
        ("content/imip.py", "read_calendar", "CalendarMessage"),
    }
    assert checked == {
        ("content/mime.py", "read_tree", "DecodedMessage"),
        ("content/headerguard.py", "check", "DecodedMessage"),
    }


def test_the_lean_tree_never_leaves_the_functions_that_ask_for_it() -> None:
    """Neither reading hands out, or keeps, a message of its tree."""
    raw = CORPUS["a nested message/rfc822 with photos"]
    with watched_messages() as made:
        parsed = parse_message(raw)
        calendar = read_calendar(raw)
        prepared = prepare_delivery(raw)
    assert made and alive(made) == 0
    assert parsed == prepared.parsed and calendar.method == ""


# --------------------------------------------------------------------------- #
# Nothing else changed
# --------------------------------------------------------------------------- #


def test_the_corpus_has_every_shape_of_the_brief() -> None:
    assert len(CORPUS) > 250
    names = " | ".join(CORPUS)
    for needle in (
        "multipart/alternative",
        "multipart/related with inline images (cid: and Content-Location)",
        "nested message/rfc822",
        "winmail.dat",
        "text/calendar",
        "shift_jis",
        "gb2312",
        "iso-8859-1",
        "utf-8",
        "RFC 2047",
        "raw 8-bit",
        "short by one",
        "junk",
        "quoted-printable",
        "no file name",
        "zero-length",
        "one-part message",
        "entity limit",
    ):
        assert needle in names, needle


def test_the_corpus_reaches_the_lean_path_and_the_nested_one() -> None:
    """A corpus that never decoded a part early, or never met a message inside a message, would
    prove nothing: count both over it."""
    decoded = nested = 0
    for raw in [*CORPUS.values(), *FUZZ]:
        message_ = parse_bytes(raw, factory=headerguard.DecodedMessage)
        parts = list(message_.walk())
        decoded += len(released(parts))
        nested += sum(
            1
            for p in parts
            if getattr(p, "_nested", False)
            and not p.is_multipart()
            and str(p.get("content-transfer-encoding", "")).lower() == "base64"
        )
    assert decoded > 1000
    assert nested > 20


@pytest.mark.parametrize("name", list(CORPUS))
def test_parse_message_reads_each_message_as_it_did(name: str, gc_quiet: None) -> None:
    now, then = same_reading(CORPUS[name])
    assert now == then


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_lean_tree_is_the_stock_tree_part_for_part(name: str, gc_quiet: None) -> None:
    lean_matches_stock(CORPUS[name])


def test_random_messages_of_every_encoding_read_the_same(gc_quiet: None) -> None:
    for index, raw in enumerate(FUZZ):
        now, then = same_reading(raw)
        assert now == then, (index, raw)


def test_random_messages_are_the_stock_tree_part_for_part(gc_quiet: None) -> None:
    for index, raw in enumerate(FUZZ):
        for limit in (DEFAULT_MAX_MIME_PARTS, 4, 1, 0):
            try:
                lean_matches_stock(raw, max_parts=limit)
            except AssertionError as failure:
                raise AssertionError(
                    f"message {index}, limit {limit}: {failure}\n{raw!r}"
                ) from failure


def test_random_messages_of_item_01_read_the_same(gc_quiet: None) -> None:
    for index, raw in enumerate(RANDOM):
        now, then = same_reading(raw)
        assert now == then, (index, raw)
        lean_matches_stock(raw)


@pytest.mark.parametrize("limit", [DEFAULT_MAX_MIME_PARTS, 3, 1, 0])
@pytest.mark.parametrize(
    "name",
    [
        "520 base64 parts (the entity limit cuts the 501st)",
        "a nested message/rfc822 with photos",
        "multipart/mixed",
        "500 nested forwards cut by the entity limit",
    ],
)
def test_a_tree_cut_short_by_the_entity_limit_is_the_stock_one(
    name: str, limit: int, gc_quiet: None
) -> None:
    lean_matches_stock(CORPUS[name], max_parts=limit)


def test_a_message_cut_short_by_the_entity_limit_reads_the_same(gc_quiet: None) -> None:
    raw = CORPUS["520 base64 parts (the entity limit cuts the 501st)"]
    now, then = same_reading(raw)
    assert now == then and 400 < len(now["attachments"]) < 520


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_copy_the_tnef_reading_and_reparse_see_the_same_fields(name: str) -> None:
    """``ParsedMessage.copy()``, ``unwrapped_copy`` and ``reparse.delivery_reading`` on the reading
    the change makes and on the one it made."""
    raw = CORPUS[name]
    now = outcome(lambda: parse_message(raw))
    then = outcome(lambda: old_parse_message(raw))
    if not isinstance(now, ParsedMessage) or not isinstance(then, ParsedMessage):
        assert now == then
        return
    assert now.copy() == then.copy() and now.copy() is not now
    reading, tnef = unwrapped_copy(now, raw)
    old_reading, old_tnef = unwrapped_copy(then, raw)
    assert reading == old_reading and tnef == old_tnef
    assert delivery_reading(raw) == (old_reading, old_tnef)
    assert now == then  # unwrapped_copy left it as it was


@pytest.mark.parametrize("name", list(CORPUS))
def test_read_calendar_reads_each_message_as_it_did(name: str, gc_quiet: None) -> None:
    raw = CORPUS[name]
    assert outcome(lambda: read_calendar(raw)) == outcome(lambda: old_read_calendar(raw))


def test_read_calendar_reads_random_messages_as_it_did(gc_quiet: None) -> None:
    answered = 0
    for index, raw in enumerate([*FUZZ, *RANDOM]):
        now = outcome(lambda raw=raw: read_calendar(raw))
        then = outcome(lambda raw=raw: old_read_calendar(raw))
        assert now == then, (index, raw)
        answered += isinstance(now, CalendarReading) and now.method != ""
    assert answered > 10  # (the corpus has calendar parts that say something)


def test_a_prepared_delivery_reads_what_the_extractors_read() -> None:
    """``prepare_delivery`` is ``read_calendar`` and ``parse_message`` on the same bytes."""
    for name in (
        "a calendar invite beside photos",
        "a text/calendar alternative (base64)",
        "an Outlook invitation beside photos",
        "a nested message/rfc822 with photos",
    ):
        raw = CORPUS[name]
        prepared = prepare_delivery(raw)
        assert prepared.parsed == old_parse_message(raw)
        legacy = old_read_calendar(raw)
        assert (prepared.request, prepared.cancellation, prepared.counter, prepared.reply) == (
            legacy.request,
            legacy.cancellation,
            legacy.counter,
            legacy.reply,
        )
