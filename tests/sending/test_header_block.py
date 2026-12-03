"""Header changes on the header block only; the body keeps its bytes.

The identity gate (From, Sender), the Bcc strip and the Date / Message-ID stamps of
``_prepare_for_transmission`` and ``stamp_for_sender``, the threading stamp, EWS's From beside the
MIME and the web's compose Message-ID each changed a header or two by parsing the WHOLE message
(1.2 x the message) and writing it again with ``as_bytes()`` (a whole new copy, every long header
refolded). Now one helper, ``content.headeredit.edit_headers``, edits the header block: the fields
that stay keep their source bytes, the fields it writes are written as the SMTP policy folds each,
and the body is the source's own bytes behind the new block. These tests pin:

* the helper, and each call site, on a corpus of shapes: a lone CR, a bare LF, mixed line ends,
  ``Bcc :`` with a space, ``bcc:`` in lower case, ``Resent-Bcc``, folded and repeated headers, a
  header block with no body, a message with no blank line, 8-bit and RFC 2047 names, long subjects,
  multiparts with no closing boundary, a preamble, an epilogue, an empty ``Date:``, Date and
  Message-ID missing or both present;
* the bytes: the very same object when nothing changes; after a change, the body is the source's
  (line ends aside), the unchanged fields keep their bytes and the written ones come last; the
  header fields as parsed are those of the whole-message way; a DKIM signature (simple and
  relaxed) that a redirect keeps when the wire copy needs a header change;
* the safeguards: line ends are made CRLF first, and only when the message is not CRLF throughout;
  a line is taken for a header field only where the parser takes it for one; and the final header
  block is read once more, the whole-message way being the fallback (with a WARNING that holds no
  address) when what it says is not what was asked;
* one whole parse fewer per send (EAS SendMail and SmartReply, EWS CreateItem, the web's Send),
  counted with the lock probe, and none for the header change itself;
* memory: ``_prepare_for_transmission`` of an 8 MiB message with a Bcc.

The tests that compare the new code with the old one copy the old code (``old_*`` below): they pass
before the item as well, and guard what it must not change. Names the item adds are imported where
they are used, so that each test fails by itself on the code before it. The classes of byte
difference between the two ways, each with an example, are pinned in
``test_the_classes_of_byte_difference``.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import itertools
import json
import logging
import random
import re
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.etree.ElementTree import Element, fromstring

import dkim
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import sendidentity
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_POLICY,
    SMTP_POLICY,
    has_header,
    parse_bytes,
    parse_headers,
)
from pyexchangeserver.content.mime import (
    defang_headers,
    header_section,
    parse_header_block,
    parse_message,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sendmail as eas_sendmail
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.access import SendIdentityError
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import createitem
from pyexchangeserver.ews.soap import NS_M, first_child
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.sendidentity import IdentityDecision
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from rule_sends import settle_rule_sends
from sending.test_parse_layer import phone_message, times, traced_peak
from smtp.test_arc_sealing import _rsa_key_pair
from write_lock_probe import lock_probe

MIB = 1 << 20
CRLF = b"\r\n"
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
PASSWORD = "pw"
NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"

#: Just over 1 MiB once it is a message: a photo of this many random bytes, base64 adds a third.
PHOTO = 780_000

FROM = b"From: Alice <alice@example.com>"
TO = b"To: Bob <bob@example.com>"
SUBJECT = b"Subject: Hello"
DATE = b"Date: Mon, 26 Oct 2026 10:00:00 +0000"
MID = b"Message-ID: <m-1@example.com>"
BODY = b"Hello, Bob.\r\nSee you.\r\n"


# --------------------------------------------------------------------------- #
# The code before the item, copied: what the new code is compared with
# --------------------------------------------------------------------------- #


def old_replace_blank(message: Any, names: Iterable[str]) -> None:
    """The one difference from the code before the header-block change: a field
    that is written replaces the fields of its name that have nothing in them (an empty ``Date:``),
    where the code before raised ``ValueError`` ("at most 1 Date headers"), a 500 at every door.
    Done by the copies below before they set a field."""
    for name in names:
        values = message.get_all(name, [])
        if values and not any(str(value).strip() for value in values):
            del message[name]


def old_edit(raw: bytes, remove: Sequence[str], add: Sequence[tuple[str, str]]) -> bytes:
    """What every header change of a send did to the bytes: the whole message parsed under the
    SMTP policy, the fields deleted and set on the tree, the tree written with ``as_bytes()``
    (a field that is set replaces the fields of its name with nothing in them)."""
    message = parse_bytes(raw, SMTP_POLICY)
    for name in remove:
        del message[name]
    for name, value in add:
        old_replace_blank(message, [name])
        message[name] = value
    return message.as_bytes()


def old_apply_send_identity(raw: bytes, decision: IdentityDecision) -> bytes:
    """``sendidentity.apply_send_identity`` as it was."""
    if not decision.changes_headers:
        return raw
    message = parse_bytes(raw, SMTP_POLICY)
    if decision.new_from is not None:
        del message["From"]
        message["From"] = decision.new_from
    if decision.new_sender is not None or decision.drop_sender:
        del message["Sender"]
        if decision.new_sender is not None:
            message["Sender"] = decision.new_sender
    return message.as_bytes()


def old_stamp_missing_headers(message: Any, sender_domain: str) -> bool:
    """``submission._stamp_missing_headers`` as it was (a stamp replaces a field with nothing in
    it)."""
    stamped = False
    if not message["date"]:
        old_replace_blank(message, ["Date"])
        message["Date"] = submission.format_datetime(datetime.now(UTC))
        stamped = True
    if not message["message-id"]:
        old_replace_blank(message, ["Message-ID"])
        message["Message-ID"] = submission.make_msgid(domain=sender_domain)
        stamped = True
    return stamped


def old_stamp_for_sender(raw_mime: bytes, sender: str) -> bytes:
    """``submission.stamp_for_sender`` as it was."""
    head = parse_bytes(header_section(raw_mime), SMTP_POLICY)
    if head["date"] and head["message-id"]:
        return raw_mime
    message = parse_bytes(raw_mime, SMTP_POLICY)
    if not old_stamp_missing_headers(message, submission._sender_domain(sender)):
        return raw_mime
    return message.as_bytes()


def old_prepare_for_transmission(raw: bytes, sender_domain: str) -> tuple[bytes, list[str]]:
    """``submission._prepare_for_transmission`` as it was."""
    raw = defang_headers(raw)
    parsed = parse_message(raw)
    recipients = [addr.address for addr in (parsed.to + parsed.cc + parsed.bcc)]
    message = parse_bytes(raw, SMTP_POLICY)
    needs_bcc_strip = message["Bcc"] is not None or message["Resent-Bcc"] is not None
    needs_stamp = old_stamp_missing_headers(message, sender_domain)
    crlf_uniform = raw.count(b"\n") == raw.count(b"\r\n") == raw.count(b"\r")
    if not (needs_bcc_strip or needs_stamp) and crlf_uniform:
        return raw, recipients
    del message["Bcc"]
    del message["Resent-Bcc"]
    return message.as_bytes(), recipients


def old_thread_from_source(raw: bytes, source_msgid: str) -> bytes:
    """``eas.commands.sendmail._thread_from_source`` as it was."""
    try:
        message = parse_bytes(raw, SMTP_POLICY)
        if message["In-Reply-To"] or message["References"]:
            return raw
        old_replace_blank(message, ["In-Reply-To", "References"])
        message["In-Reply-To"] = source_msgid
        message["References"] = source_msgid
        return message.as_bytes()
    except Exception:  # noqa: BLE001
        return raw


def old_from_beside_mime(identity: Any, message: Element, raw: bytes) -> bytes:
    """``ews.operations.createitem._from_beside_mime`` as it was."""
    from_el = first_child(message, "From")
    box = first_child(from_el, "Mailbox") if from_el is not None else None
    email_el = first_child(box, "EmailAddress") if box is not None else None
    requested = (email_el.text or "").strip() if email_el is not None else ""
    if box is None or not requested or createitem.HEADER_BREAKS.search(requested):
        return raw
    if parse_header_block(raw).sender is None:
        stamped = parse_bytes(raw, SMTP_POLICY)
        del stamped["From"]  # (a From that names nobody is replaced)
        stamped["From"] = createitem._mailbox_address(box) or requested
        return stamped.as_bytes()
    identity.send_identity(requested)
    return raw


def old_finalize_for_send(raw: bytes, message_id: str) -> bytes:
    """``web.apps.mail.drafts.finalize_for_send`` as it was."""
    message = parse_bytes(raw, DEFAULT_POLICY)
    assert isinstance(message, EmailMessage)
    del message["Message-ID"]
    message["Message-ID"] = message_id
    html_part = message.get_body(preferencelist=("html",))
    if html_part is not None and html_part.get_content_type() == "text/html":
        markup = html_part.get_content()
        plain = drafts.html_to_text(markup)
        html_part.clear_content()
        html_part.set_content(plain)
        html_part.add_alternative(markup, subtype="html")
    return message.as_bytes()


@pytest.fixture
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Date and the Message-ID a stamp mints, the same for the old code and the new."""
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None, **_kw: f"<fixed@{domain}>")
    monkeypatch.setattr(
        submission, "format_datetime", lambda _moment: "Mon, 26 Oct 2026 10:00:00 +0000"
    )


# --------------------------------------------------------------------------- #
# The corpus
# --------------------------------------------------------------------------- #


def _join(lines: Sequence[bytes], body: bytes = BODY, *, eol: bytes = CRLF) -> bytes:
    """A header block of ``lines``, the blank line and ``body``."""
    return eol.join(lines) + eol + eol + body


def _reend(raw: bytes, how: str) -> bytes:
    """``raw`` (CRLF throughout) with its line ends changed: bare LF, lone CR, or all three kinds
    one after the other."""
    ends = {"lf": [b"\n"], "cr": [b"\r"], "mixed": [b"\r\n", b"\n", b"\r"]}[how]
    lines = raw.split(CRLF)
    last = lines[-1]
    return b"".join(line + ends[index % len(ends)] for index, line in enumerate(lines[:-1])) + last


def crlf(data: bytes) -> bytes:
    """Every line end of ``data`` as CRLF: what the generator of ``as_bytes()`` does to text."""
    return re.sub(rb"\r\n|\r|\n", CRLF, data)


HEADS: dict[str, list[bytes]] = {
    "complete": [FROM, TO, SUBJECT, DATE, MID],
    "unstamped": [FROM, TO, SUBJECT],
    "bcc": [FROM, TO, b"Bcc: Carol <carol@remote.example>", SUBJECT, DATE, MID],
    "bcc, unstamped": [FROM, TO, b"Bcc: carol@remote.example", SUBJECT],
}
MIME = [b"MIME-Version: 1.0"]
TEXT_PART = b"--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello\r\n"
FILE_PART = (
    b"--B\r\nContent-Type: application/octet-stream; name=a.bin\r\n"
    b"Content-Transfer-Encoding: base64\r\nContent-Disposition: attachment; filename=a.bin\r\n"
    b"\r\nAAECAwQF\r\n"
)
MULTIPART = [*MIME, b'Content-Type: multipart/mixed; boundary="B"']
BODIES: dict[str, tuple[list[bytes], bytes]] = {
    "plain": ([], BODY),
    "multipart": (MULTIPART, TEXT_PART + FILE_PART + b"--B--\r\n"),
    "multipart, no closing boundary": (MULTIPART, TEXT_PART + FILE_PART),
    "multipart, a preamble and an epilogue": (
        MULTIPART,
        b"This is a multipart message.\r\n" + TEXT_PART + FILE_PART + b"--B--\r\nThe epilogue.\r\n",
    ),
    "multipart, padding after a boundary": (
        MULTIPART,
        TEXT_PART.replace(b"--B\r\n", b"--B  \r\n") + FILE_PART + b"--B--\r\n",
    ),
    "multipart, a long part header": (
        MULTIPART,
        TEXT_PART
        + FILE_PART.replace(
            b"filename=a.bin",
            b'filename="a-file-name-long-enough-that-the-generator-would-refold-this-line.bin"',
        )
        + b"--B--\r\n",
    ),
    "8-bit body": (
        [*MIME, b"Content-Type: text/plain; charset=utf-8", b"Content-Transfer-Encoding: 8bit"],
        "Café au lait, naïve.\r\n".encode(),
    ),
    "no body": ([], b""),
}


def _corpus() -> dict[str, bytes]:
    c: dict[str, bytes] = {}
    # Every state of the header block with every kind of body, in CRLF, and in bare LF.
    for head_name, body_name in itertools.product(HEADS, BODIES):
        extra, body = BODIES[body_name]
        raw = _join([*HEADS[head_name], *extra], body)
        c[f"{head_name}; {body_name}"] = raw
        if body_name in ("plain", "multipart, no closing boundary"):
            c[f"{head_name}; {body_name}; bare LF"] = _reend(raw, "lf")
    # The other kinds of line end, in the shapes that matter for them.
    for head_name in ("complete", "unstamped", "bcc", "bcc, unstamped"):
        raw = _join(HEADS[head_name])
        c[f"{head_name}; lone CR"] = _reend(raw, "cr")
        c[f"{head_name}; mixed line ends"] = _reend(raw, "mixed")
    hidden = [FROM, TO, b"Subject: hi\rBcc: carol@remote.example", DATE, MID]
    c["a lone CR hides a Bcc in a CRLF block"] = _join(hidden)
    # Bcc, spelled the ways a parser does and does not read as one.
    c["bcc in lower case"] = _join([FROM, TO, b"bcc: carol@remote.example", SUBJECT, DATE, MID])
    c["bcc in upper case, last"] = _join([FROM, TO, SUBJECT, DATE, MID, b"BCC: a@remote.example"])
    c["resent-bcc"] = _join([FROM, TO, SUBJECT, DATE, MID, b"Resent-Bcc: carol@remote.example"])
    c["resent-bcc, unstamped"] = _join([FROM, TO, SUBJECT, b"Resent-Bcc: carol@remote.example"])
    c["bcc twice, folded"] = _join(
        [
            FROM,
            TO,
            b"Bcc: carol@remote.example,",
            b" dave@remote.example",
            SUBJECT,
            b"Bcc: erin@remote.example",
            b"Resent-Bcc: frank@remote.example",
            DATE,
            MID,
        ]
    )
    # ``Bcc :`` is not a header line to the parser (a field name holds no space): it ends the block.
    c["a space before the colon of a Bcc, in a complete block"] = _join(
        [FROM, TO, DATE, MID, b"Bcc : carol@remote.example", SUBJECT]
    )
    c["a space before the colon of a Bcc, unstamped"] = _join(
        [FROM, TO, b"Bcc : carol@remote.example", SUBJECT]
    )
    c["a Bcc line in the body of a message with no blank line"] = (
        CRLF.join([FROM, TO, DATE, MID])
        + CRLF
        + b"This line is not a header.\r\nBcc: secret@remote.example\r\n"
    )
    # Folded and repeated headers.
    c["folded and repeated headers"] = _join(
        [
            FROM,
            b"To: Bob <bob@example.com>,",
            b"\tCarol <carol@remote.example>,",
            b" dave@remote.example",
            b"Received: from a (a [1.1.1.1])",
            b"\tby b with ESMTP id 1;",
            b"Received: from c (c [2.2.2.2])",
            b"\tby d with ESMTP id 2;",
            b"Received: from e",
            b" by f",
            b"Subject: that is folded",
            b" over three",
            b"\tlines",
            b"To: second@example.com",
            DATE,
            MID,
        ]
    )
    c["folded and repeated headers, unstamped"] = _join(
        [FROM, TO, b"References: <a@x>", b" <b@x>", b"References: <c@x>"]
    )
    # Where the header block ends.
    c["a header block and a blank line, no body"] = _join([FROM, TO, SUBJECT], b"")
    c["a header block, no blank line, no body"] = CRLF.join([FROM, TO, SUBJECT]) + CRLF
    c["a header block, no blank line, no final line end"] = CRLF.join([FROM, TO, SUBJECT])
    c["a header block, bare LF, no blank line"] = b"\n".join([FROM, TO, SUBJECT]) + b"\n"
    c["a body with no blank line before it"] = (
        CRLF.join([FROM, TO, SUBJECT]) + CRLF + b"The body starts here.\r\nSecond line.\r\n"
    )
    c["starts with a blank line"] = b"\r\nSubject: not a header\r\n\r\nbody"
    c["empty"] = b""
    # 8-bit and RFC 2047 names.
    c["raw UTF-8 names"] = (
        "From: Zoë <zoe@example.com>\r\nTo: Müller <m@example.com>\r\nSubject: café\r\n\r\nhi\r\n"
    ).encode()
    c["raw UTF-8 names, stamped"] = (
        "From: Zoë <zoe@example.com>\r\nTo: Müller <m@example.com>\r\nSubject: café\r\n"
        "Date: Mon, 26 Oct 2026 10:00:00 +0000\r\nMessage-ID: <u@example.com>\r\n\r\nhi\r\n"
    ).encode()
    c["RFC 2047 names"] = _join(
        [
            b"From: =?utf-8?q?Zo=C3=AB?= <zoe@example.com>",
            b"To: =?utf-8?b?TcO8bGxlcg==?= <m@example.com>",
            b"Subject: =?utf-8?b?Y2Fmw6k=?= =?iso-8859-1?q?caf=E9?=",
        ]
    )
    c["raw GB2312 names"] = (
        "From: 李四 <ls@example.com>\r\nTo: 张三 <zs@example.com>\r\nSubject: 你好\r\n"
        "Content-Type: text/plain; charset=gb2312\r\n\r\n你好\r\n"
    ).encode("gb2312")
    c["raw Latin-1 names"] = (
        "From: José <jose@example.com>\r\nTo: Zoë <zoe@example.com>\r\nSubject: café\r\n"
        "Content-Type: text/plain; charset=iso-8859-1\r\n\r\ncafé\r\n"
    ).encode("latin-1")
    c["an encoded word that decodes to a line break"] = _join(
        [FROM, b"To: =?utf-8?q?Bob=0D=0ABcc=3A_x?= <bob@example.com>", SUBJECT]
    )
    # What as_bytes() would write differently.
    c["a long subject that refolds"] = _join([FROM, TO, b"Subject: " + b"word " * 40, DATE, MID])
    c["a long subject with no place to fold"] = _join([FROM, TO, b"Subject: " + b"x" * 150])
    c["a long address list"] = _join(
        [FROM, b"To: " + b", ".join(b"user%02d@example.com" % n for n in range(12))]
    )
    c["no space after the colon, and many"] = _join(
        [
            b"From:alice@example.com",
            b"To:    bob@example.com",
            b"Subject:  Hi  there ",
            b"X-Foo:bar",
        ]
    )
    # What the parser reads as no date or no id.
    c["an empty Date"] = _join([FROM, TO, SUBJECT, b"Date:", MID])
    c["a Date of spaces"] = _join([FROM, TO, SUBJECT, b"Date:   ", MID])
    c["an empty Message-ID"] = _join([FROM, TO, SUBJECT, DATE, b"Message-ID:"])
    c["a Date nobody can read"] = _join([FROM, TO, SUBJECT, b"Date: soon", MID])
    # Lines the parser leaves out of the fields: the whole-message way is kept for these.
    c["unix-from"] = b"From alice@example.com Mon Oct 26 10:00:00 2026\r\n" + _join(HEADS["bcc"])
    c["a misplaced From line"] = _join(
        [FROM, TO, b"From bogus line", b"Bcc: c@remote.example", MID]
    )
    c["a continuation line first"] = b" orphan\r\n" + _join(HEADS["bcc, unstamped"])
    c["a line that starts with a colon"] = _join([FROM, TO, b": nothing", b"Bcc: c@remote.example"])
    return c


CORPUS = _corpus()
#: Shapes with a line the parser reads as no field: they keep the whole-message way.
WHOLE = {
    "unix-from",
    "a misplaced From line",
    "a continuation line first",
    "a line that starts with a colon",
}
#: Shapes whose raw 8-bit header bytes the whole-message way writes as ``=?unknown-8bit?`` words:
#: for a legacy charset those read as replacement characters, which the new way never makes.
LEGACY = {"raw GB2312 names", "raw Latin-1 names"}

REMOVE_BCC = ("Bcc", "Resent-Bcc")
STAMPS = (("Date", "Mon, 26 Oct 2026 10:00:00 +0000"), ("Message-ID", "<stamp@example.com>"))
GATE_FROM = (("From",), (("From", ALICE),))
OPERATIONS: dict[str, tuple[Sequence[str], Sequence[tuple[str, str]]]] = {
    "strip the Bcc": (REMOVE_BCC, ()),
    "stamp": ((), STAMPS),
    "set the From": GATE_FROM,
    "set the From and the Sender": (("From", "Sender"), (("From", BOB), ("Sender", ALICE))),
    "drop the Sender": (("Sender",), ()),
    "thread": ((), (("In-Reply-To", "<s@x>"), ("References", "<s@x>"))),
    "replace the Message-ID": (("Message-ID",), (("Message-ID", "<web.0123@example.com>"),)),
    "strip and stamp": (REMOVE_BCC, STAMPS),
}


# --------------------------------------------------------------------------- #
# Reading both ways
# --------------------------------------------------------------------------- #


def outcome(call: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, ...]:
    """What a call answers, or the error it raises: the two ways are to agree on both."""
    try:
        return ("ok", call(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001
        return ("error", type(exc).__name__, str(exc))


#: The readings that are one header's text, which the old way's refold of a value with no place to
#: fold (a Message-ID of 100 characters and no space) puts on a line of its own, and which then
#: reads with a space in front.
TEXT_READINGS = {
    "subject": "Subject",
    "internet_message_id": "Message-ID",
    "references": "References",
    "in_reply_to": "In-Reply-To",
}


def read(wire: bytes, *, loose: bool = False) -> dict[str, Any]:
    """What the server reads of a message: every field of the reading but its size (``loose``: the
    text readings of :data:`TEXT_READINGS` with the space round them taken off)."""
    fields = dataclasses.asdict(parse_message(wire))
    fields.pop("size")
    if loose:
        for key in TEXT_READINGS:
            if isinstance(fields[key], str):
                fields[key] = fields[key].strip()
    return fields


def raw_items(wire: bytes) -> list[tuple[str, str]]:
    """The header fields as the parser stores them: name and raw value, line ends as CRLF."""
    block = parse_headers(wire, COMPAT32_POLICY)
    return [(name, re.sub(r"\r\n|\r|\n", "\r\n", value)) for name, value in block.raw_items()]


def fields_as_parsed(wire: bytes, *, loose: bool = False) -> list[tuple[str, str]]:
    """Each header field's name and the text the policy reads it as (folds undone, words decoded;
    ``loose``: the space round the text taken off, see :data:`TEXT_READINGS`)."""
    fields = [(name, str(value)) for name, value in parse_headers(wire, SMTP_POLICY).items()]
    return [(name, value.strip()) for name, value in fields] if loose else fields


def body_of(wire: bytes) -> bytes:
    """What follows the header block, as the parser ends the block (a headers-only read)."""
    parsed = BytesParser(policy=COMPAT32_POLICY).parsebytes(wire, headersonly=True)
    payload = vars(parsed)["_payload"]  # (get_payload() decodes 8-bit text by its charset)
    assert isinstance(payload, str)
    return payload.encode("ascii", "surrogateescape")


def crlf_throughout(wire: bytes) -> bool:
    return wire.count(b"\n") == wire.count(b"\r\n") == wire.count(b"\r")


def _present(raw: bytes, name: str) -> bool:
    """Whether the header block names ``name`` with something in it (what the stamps look at)."""
    return bool(parse_bytes(header_section(raw), SMTP_POLICY)[name])


def _has(raw: bytes, name: str) -> bool:
    return has_header(parse_bytes(header_section(raw), SMTP_POLICY), name)


def assert_reads_as_the_old_way_reads(
    name: str, raw: bytes, new: bytes, old: bytes, *, loose: bool = False
) -> None:
    """``new`` (the header block edited) and ``old`` (the message parsed and written whole), both
    made from ``raw``: the same message as far as anyone reads it, and the same header fields."""
    if name not in LEGACY:  # (see assert_keeps_the_fields_and_the_body for these)
        assert read(new, loose=loose) == read(old, loose=loose), name
    assert [n for n, _ in raw_items(new)] == [n for n, _ in raw_items(old)], name
    if name not in LEGACY and header_section(raw).isascii():
        assert fields_as_parsed(new, loose=loose) == fields_as_parsed(old, loose=loose), name


def replaced_blanks(items: Sequence[tuple[str, str]], added: Iterable[str]) -> set[str]:
    """The lower-cased names, of the fields that are ``added``, that the fields ``items`` hold only
    with nothing in them: a field that is added replaces those."""
    found = set()
    for written in added:
        values = [value for name, value in items if name.lower() == written.lower()]
        if values and not any(value.strip() for value in values):
            found.add(written.lower())
    return found


def assert_keeps_the_fields_and_the_body(
    name: str, raw: bytes, new: bytes, *, removed: Sequence[str], added: Sequence[str]
) -> None:
    """``new`` is ``raw`` with ``removed`` fields gone and ``added`` ones last: CRLF throughout,
    every other field the source's, the body the source's (line ends aside)."""
    assert crlf_throughout(new), name
    if name in LEGACY:
        # The old way wrote the raw 8-bit names as =?unknown-8bit?q? words, which read as
        # replacement characters for these charsets; the new way keeps the bytes, which read
        # as they did in the source.
        assert read(new)["subject"] == read(raw)["subject"], name
    gone = {r.lower() for r in removed} | replaced_blanks(raw_items(raw), added)
    kept = [(n, v) for n, v in raw_items(raw) if n.lower() not in gone]
    items = raw_items(new)
    assert items[: len(kept)] == kept, name
    assert [n for n, _ in items[len(kept) :]] == list(added), name
    if name not in WHOLE:
        assert body_of(new) == crlf(body_of(raw)), name
    if new != raw:
        # A message that was changed has a blank line to end its header block, as ``as_bytes()``
        # always wrote one: the source had none if it was all header block, or if its body began at
        # its first line that is not a header line. (One that nothing changed is as it was.)
        body = body_of(new)
        header_part = new[: len(new) - len(body)]
        assert header_part.endswith(CRLF + CRLF) or header_part == CRLF, name


# --------------------------------------------------------------------------- #
# The helper
# --------------------------------------------------------------------------- #


def test_nothing_to_change_is_the_very_same_object() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    checked = 0
    for name, raw in CORPUS.items():
        if not crlf_throughout(raw):
            continue
        assert edit_headers(raw) is raw, name
        assert edit_headers(raw, remove=["X-Absent"]) is raw, name
        if not any(n.lower() in ("bcc", "resent-bcc") for n, _ in raw_items(raw)):
            assert edit_headers(raw, remove=REMOVE_BCC) is raw, name
        checked += 1
    assert checked > 40


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_header_change_reads_as_the_whole_message_way_reads(name: str) -> None:
    """Every shape of the corpus through every kind of change: the same message as the whole-message
    way makes (what the server reads, the header fields as parsed), and the same error where that
    way raised one (a second Date, a line break in a value)."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS[name]
    for label, (remove, add) in OPERATIONS.items():
        new = outcome(edit_headers, raw, remove=remove, add=add)
        old = outcome(old_edit, raw, remove, add)
        assert new[0] == old[0], (name, label, new, old)
        if new[0] == "error":
            assert new == old, (name, label)
        elif name in WHOLE:
            if new[1] is raw:  # nothing to change: the very bytes, the dropped line and all
                assert not add and not any(_has(raw, n) for n in remove), (name, label)
            else:
                assert new[1] == old[1], (name, label)
        else:
            assert_reads_as_the_old_way_reads(name, raw, new[1], old[1])


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_header_change_keeps_the_fields_and_the_body(name: str) -> None:
    """After a change: the fields that stay are the source's, to the byte of their value; the
    written ones come last, in order; the body is the source's, its line ends aside; and the
    message is CRLF throughout."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS[name]
    for remove, add in OPERATIONS.values():
        new = outcome(edit_headers, raw, remove=remove, add=add)
        if new[0] == "error":
            continue
        assert_keeps_the_fields_and_the_body(
            name, raw, new[1], removed=remove, added=[n for n, _ in add]
        )


def test_only_a_line_the_parser_drops_takes_the_whole_message_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every shape of the corpus but the ones with a line the parser reads as no field is edited on
    its header block: the whole-message way is not called, whatever the change."""
    from pyexchangeserver.content import headeredit

    taken: list[str] = []
    real = headeredit._whole_message

    def spy(*args: Any, **kwargs: Any) -> bytes:
        taken.append("whole")
        return real(*args, **kwargs)

    monkeypatch.setattr(headeredit, "_whole_message", spy)
    dropped = 0
    for name, raw in CORPUS.items():
        for label, (remove, add) in OPERATIONS.items():
            taken.clear()
            outcome(headeredit.edit_headers, raw, remove=remove, add=add)
            if name not in WHOLE:
                assert taken == [], (name, label)
            dropped += len(taken)
    assert dropped, "the shapes with a dropped line did take it"


# --- random messages ---------------------------------------------------------------------------

_RANDOM_NAMES = [
    "From",
    "To",
    "Cc",
    "Bcc",
    "bcc",
    "BCC",
    "Resent-Bcc",
    "Subject",
    "Date",
    "Message-ID",
    "Sender",
    "References",
    "X-Foo",
    "Received",
    "MIME-Version",
]
_RANDOM_VALUES = [
    "alice@example.com",
    "Alice <alice@example.com>",
    "a@example.com, b@example.com",
    "=?utf-8?q?Zo=C3=AB?= <z@example.com>",
    "hello  world",
    "",
    " ",
    "Mon, 26 Oct 2026 10:00:00 +0000",
    "<id@example.com>",
    "word " * 30,
    "x" * 100,
    "Zoë <zoe@example.com>",
]
_RANDOM_JUNK = [
    b"junk without a colon",
    b"Bcc : spaced@example.com",
    b"From bogus line",
    b": a line that starts with a colon",
    b" a continuation of nothing",
    b"X-Tab:\tvalue",
]
_ENDS = [b"\r\n", b"\r\n", b"\r\n", b"\n", b"\r"]


def _random_message(rng: random.Random) -> bytes:
    """A header block of random fields (folded, repeated, spelled in every case, a line the parser
    does not read as a field now and then), a blank line or none, and a body (plain, multipart with
    or without its closing boundary, a preamble and an epilogue), with line ends of every kind."""
    end = rng.choice(_ENDS)

    def eol() -> bytes:
        return end if rng.random() < 0.8 else rng.choice(_ENDS)

    out = b""
    if rng.random() < 0.04:
        out += b"From alice@example.com Mon Oct 26 10:00:00 2026" + eol()
    for _ in range(rng.randrange(0, 9)):
        if rng.random() < 0.08:
            out += rng.choice(_RANDOM_JUNK) + eol()
            continue
        name = rng.choice(_RANDOM_NAMES)
        out += f"{name}:{' ' * rng.randrange(0, 3)}{rng.choice(_RANDOM_VALUES)}".encode() + eol()
        for _ in range(rng.choice([0, 0, 0, 1, 2])):
            out += rng.choice([b" ", b"\t"]) + b"continued" + eol()
    multipart = rng.random() < 0.3
    if multipart:
        out += b"MIME-Version: 1.0" + eol() + b'Content-Type: multipart/mixed; boundary="B"' + eol()
    if rng.random() < 0.9:
        out += eol()
    if multipart:
        if rng.random() < 0.3:
            out += b"preamble" + eol()
        for part in range(rng.randrange(1, 3)):
            out += b"--B" + rng.choice([b"", b"", b"  "]) + eol()
            out += b"Content-Type: text/plain" + eol() + eol() + b"part %d" % part + eol()
        if rng.random() < 0.6:
            out += b"--B--" + eol()
            if rng.random() < 0.3:
                out += b"epilogue" + eol()
    else:
        for line in range(rng.randrange(0, 4)):
            out += b"line %d" % line + (eol() if rng.random() < 0.9 else b"")
    return out


RANDOM = [_random_message(random.Random(seed)) for seed in range(300)]


def test_random_messages_are_edited_as_the_whole_message_way_edits_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """300 messages made of every shape the corpus names, at random, through four random changes
    each. Where the parser reads a line of the header block as no field (found here from the
    parser's own defects, not from the code under test) the whole-message way is kept, byte for
    byte. Everywhere else the fields that stay read as they read in the source, the fields written
    are those asked for, the body is the source's, and the message reads as the old way's makes it
    -- except where the old way altered what a field reads as (it empties a ``Date`` it cannot
    read when that is too long for a line, and puts a ``Message-ID`` it cannot fold on a line of
    its own, with a space in front): the new way reads as the source then."""
    from email import errors

    from pyexchangeserver.content import headeredit

    whole: list[int] = []
    real = headeredit._whole_message

    def spy(*args: Any, **kwargs: Any) -> bytes:
        whole.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(headeredit, "_whole_message", spy)
    rng = random.Random(8)
    labels = list(OPERATIONS)
    edited = dropped = altered = succeeded = 0
    for index, raw in enumerate(RANDOM):
        head = parse_headers(header_section(raw), COMPAT32_POLICY)
        reads_a_line_as_no_field = bool(head.get_unixfrom()) or any(
            isinstance(
                defect,
                errors.FirstHeaderLineIsContinuationDefect | errors.MisplacedEnvelopeHeaderDefect,
            )
            or "Missing header name" in str(defect)
            for defect in head.defects
        )
        for label in rng.sample(labels, 4):
            remove, add = OPERATIONS[label]
            where = (index, label, raw)
            whole.clear()
            new = outcome(headeredit.edit_headers, raw, remove=remove, add=add)
            old = outcome(old_edit, raw, remove, add)
            if (new[0], old[0]) == ("ok", "error"):
                # The one failure the old way had and the new one did not, until the writer was
                # given the field as received (see
                # test_a_message_the_old_way_could_not_write_is_sent_as_it_came): none is left.
                assert old[1] == "UnicodeEncodeError", (where, old)
                assert_keeps_the_fields_and_the_body(
                    "random", raw, new[1], removed=remove, added=[n for n, _ in add]
                )
                succeeded += 1
                continue
            assert new[0] == old[0], (where, new, old)
            if new[0] == "error":
                assert new == old, where
                continue
            nothing_to_do = new[1] is raw
            if reads_a_line_as_no_field and not nothing_to_do:
                assert whole and new[1] == old[1], where
                dropped += 1
                continue
            if (
                whole
            ):  # (a line the walker leaves to the old way that the parser's defects do not name)
                assert new[1] == old[1], where
                continue
            assert_keeps_the_fields_and_the_body(
                "random", raw, new[1], removed=remove, added=[n for n, _ in add]
            )
            parsed_fields = fields_as_parsed(raw, loose=True)
            gone = {name.lower() for name in remove} | replaced_blanks(
                parsed_fields, [n for n, _ in add]
            )
            kept = [(n, v) for n, v in parsed_fields if n.lower() not in gone]
            if (
                not header_section(raw).isascii()
                or fields_as_parsed(old[1], loose=True)[: len(kept)] == kept
            ):
                assert_reads_as_the_old_way_reads("random", raw, new[1], old[1], loose=True)
            else:
                altered += 1  # the old way changed what a kept field reads as; the new one did not
                assert fields_as_parsed(new[1], loose=True)[: len(kept)] == kept, where
            # What the change leaves alone reads as it read in the source, to the character.
            touched = gone | {n.lower() for n, _ in add}
            for key, header in TEXT_READINGS.items():
                if header.lower() not in touched:
                    assert read(new[1])[key] == read(raw)[key], (where, key)
            edited += 1
    assert edited > 600 and dropped > 20 and altered > 0 and succeeded == 0, (
        edited,
        dropped,
        altered,
        succeeded,
    )


def test_the_new_fields_are_written_as_the_smtp_policy_folds_them() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    value = "Alice " + "Longname " * 12 + "<alice@example.com>"
    raw = _join([TO, SUBJECT, DATE, MID])
    new = edit_headers(raw, add=[("From", value)])
    assert new == old_edit(raw, [], [("From", value)])
    folded = new[: new.index(b"\r\n\r\n")].split(b"\r\n")
    assert any(line.startswith(b"From: ") for line in folded)
    assert max(len(line) for line in folded) <= 78, (
        "folded as the policy folds a From of that length"
    )
    assert [n for n, _ in raw_items(new)] == ["To", "Subject", "Date", "Message-ID", "From"]


def test_fields_that_stay_keep_the_bytes_the_whole_message_way_would_have_changed() -> None:
    """The old way refolds a long header and writes ``Name: value`` for ``Name:value``; the new way
    leaves every field it does not change exactly as it came."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS["no space after the colon, and many"]
    new = edit_headers(raw, add=STAMPS)
    assert new.startswith(
        b"From:alice@example.com\r\nTo:    bob@example.com\r\nSubject:  Hi  there \r\n"
    )
    assert b"X-Foo:bar\r\n" in new
    assert old_edit(raw, [], STAMPS).startswith(
        b"From: alice@example.com\r\nTo: bob@example.com\r\n"
    )

    long_subject = CORPUS["a long subject that refolds"]
    kept = edit_headers(long_subject, add=[("X-Added", "1")])
    line = b"Subject: " + b"word " * 40 + b"\r\n"
    assert line in kept and line not in old_edit(long_subject, [], [("X-Added", "1")])


def test_the_body_keeps_its_bytes_behind_a_new_header_block() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    raw = phone_message()
    new = edit_headers(raw, remove=["Message-ID"], add=[("Message-ID", "<changed@example.com>")])
    start = raw.index(b"\r\n\r\n") + 4
    assert new.endswith(raw[start:]), "the body is the source's, byte for byte"
    assert len(new) - len(raw) == len(b"Message-ID: <changed@example.com>\r\n") - len(
        b"Message-ID: <photos-1@example.invalid>\r\n"
    )
    assert parse_header_block(new).internet_message_id == "<changed@example.com>"


@pytest.mark.parametrize("how", ["lf", "cr", "mixed"])
def test_line_ends_are_made_crlf_first_so_that_the_parsers_lines_are_the_splitters(
    how: str,
) -> None:
    """A lone CR ends a line for the parser and not for the byte splitter: ``Subject: hi<CR>Bcc:
    x`` is two fields to the parser. The ends are made CRLF before the block is split, so the Bcc
    is found and removed whatever ended the line before it."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = _reend(_join([FROM, TO, b"Subject: hi", b"Bcc: secret@remote.example", DATE, MID]), how)
    new = edit_headers(raw, remove=REMOVE_BCC)
    assert crlf_throughout(new)
    assert b"secret@remote.example" not in new
    assert new == crlf(raw).replace(b"Bcc: secret@remote.example\r\n", b"")
    hidden = CORPUS["a lone CR hides a Bcc in a CRLF block"].replace(b"carol", b"secret")
    assert b"secret" not in edit_headers(hidden, remove=REMOVE_BCC)


def test_line_ends_are_only_changed_when_the_message_is_not_crlf_throughout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyexchangeserver.content import headeredit

    calls: list[int] = []
    real = headeredit.crlf_endings

    def spy(data: bytes) -> bytes:
        calls.append(len(data))
        return real(data)

    monkeypatch.setattr(headeredit, "crlf_endings", spy)
    headeredit.edit_headers(CORPUS["bcc; plain"], remove=REMOVE_BCC)
    assert calls == [], "a message that is CRLF throughout is not passed through the byte pass"
    headeredit.edit_headers(CORPUS["bcc; plain; bare LF"], remove=REMOVE_BCC)
    headeredit.edit_headers(CORPUS["bcc; lone CR"], remove=REMOVE_BCC)
    assert len(calls) == 2


def test_a_bare_lf_message_with_nothing_else_to_change_is_still_made_crlf() -> None:
    """``test_prepare_for_transmission_normalizes_bare_lf_to_crlf``'s case: SMTP needs CRLF."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS["complete; plain; bare LF"]
    new = edit_headers(raw)
    assert new is not raw
    assert new == crlf(raw) and crlf_throughout(new)


def test_a_field_the_parser_does_not_read_as_a_header_is_not_touched() -> None:
    """``Bcc : x`` (a space before the colon) is not a header line to the parser, which ends the
    block there: it is not removed, as the old way did not remove it. A ``Bcc:`` line in the body
    of a message that has no blank line is a body line. (This is the edit's reading of a message
    nothing straightened: the doors write such a line in the current syntax before anything reads
    or edits the message, ``content.mime.straighten_headers``;
    tests/sending/test_header_faults.py.)"""
    from pyexchangeserver.content.headeredit import edit_headers

    spaced = CORPUS["a space before the colon of a Bcc, unstamped"]
    new = edit_headers(spaced, remove=REMOVE_BCC, add=STAMPS)
    assert new == old_edit(spaced, REMOVE_BCC, STAMPS)
    assert b"Bcc : carol@remote.example" in body_of(new)

    in_body = CORPUS["a Bcc line in the body of a message with no blank line"]
    kept = edit_headers(in_body, remove=REMOVE_BCC, add=[("X-Seen", "1")])
    assert kept == old_edit(in_body, REMOVE_BCC, [("X-Seen", "1")])
    assert b"Bcc: secret@remote.example" in body_of(kept)


@pytest.mark.parametrize("name", sorted(WHOLE))
def test_a_line_the_parser_leaves_out_of_the_fields_keeps_the_whole_message_way(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A unix-from line, a continuation with no field above it, a misplaced ``From`` line or a line
    that starts with a colon is read by the parser as no field and dropped by ``as_bytes()``. The
    bytes of such a message are what they always were."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS[name]
    added = [("X-Added", "1")]
    with caplog.at_level(logging.WARNING):
        new = edit_headers(raw, remove=REMOVE_BCC, add=added)
    assert new == old_edit(raw, REMOVE_BCC, added)
    assert caplog.records == [], "a known shape, not a check that failed"


def test_a_value_with_a_line_break_is_refused_as_it_was() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS["complete; plain"]
    value = "<a@x>\r\nBcc: evil@example.test"
    new = outcome(edit_headers, raw, add=[("References", value)])
    assert new == outcome(old_edit, raw, [], [("References", value)])
    assert new[:2] == ("error", "ValueError")


def test_a_second_date_is_refused_as_it_was() -> None:
    """A Date that says something is refused a second one, as it was. (A Date with nothing in it,
    the shape this test used before that fix, is no Date and is replaced:
    tests/sending/test_header_faults.py.)"""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = CORPUS["complete; plain"]
    new = outcome(edit_headers, raw, add=[STAMPS[0]])
    assert new == outcome(old_edit, raw, [], [STAMPS[0]])
    assert new == ("error", "ValueError", "There may be at most 1 Date headers in a message")


def test_a_header_edit_that_does_not_check_out_falls_back_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The final header block is read once more: no Bcc or Resent-Bcc left, and what was asked of
    the From written. Where it says otherwise the whole message is parsed and written, as before,
    and one WARNING says so, with no address in it."""
    from pyexchangeserver.content import headeredit

    secret = "leak@remote.example"
    raw = CORPUS["bcc, unstamped; plain"]
    expected = old_edit(raw, REMOVE_BCC, STAMPS)

    def leaks(*_args: Any, **_kwargs: Any) -> bytes:
        return b"Bcc: " + secret.encode() + b"\r\nDate: x\r\nMessage-ID: <y@z>\r\n"

    monkeypatch.setattr(headeredit, "_fold_added", leaks)
    with caplog.at_level(logging.WARNING, logger=headeredit.logger.name):
        new = headeredit.edit_headers(raw, remove=REMOVE_BCC, add=STAMPS)
    assert new == expected, "a Bcc left in the block is never sent: the whole message way"
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert secret not in caplog.text and "carol" not in caplog.text and "alice" not in caplog.text


def test_a_from_that_is_not_what_the_gate_set_falls_back_too(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from pyexchangeserver.content import headeredit

    raw = CORPUS["complete; plain"]
    expected = old_edit(raw, *GATE_FROM)

    def wrong(*_args: Any, **_kwargs: Any) -> bytes:
        return b"From: mallory@example.com\r\n"

    monkeypatch.setattr(headeredit, "_fold_added", wrong)
    with caplog.at_level(logging.WARNING, logger=headeredit.logger.name):
        new = headeredit.edit_headers(raw, remove=GATE_FROM[0], add=GATE_FROM[1])
    assert new == expected
    assert len(caplog.records) == 1 and "mallory" not in caplog.text and "alice" not in caplog.text


def test_a_block_over_the_walk_limit_keeps_the_whole_message_way() -> None:
    from pyexchangeserver.content import headeredit

    raw = CRLF.join([FROM, TO, *(b"X-%d: v" % n for n in range(200_000))]) + 2 * CRLF + BODY
    assert len(raw) > headeredit.MAX_BLOCK
    assert headeredit.edit_headers(raw, add=STAMPS) == old_edit(raw, [], STAMPS)


# --------------------------------------------------------------------------- #
# The call sites
# --------------------------------------------------------------------------- #

CALLERS = {
    "sendidentity.apply_send_identity": sendidentity.apply_send_identity,
    "submission.stamp_for_sender": submission.stamp_for_sender,
    "submission._prepare_for_transmission": submission._prepare_for_transmission,
    "sendmail._thread_from_source": eas_sendmail._thread_from_source,
    "createitem._from_beside_mime": createitem._from_beside_mime,
    "drafts.finalize_for_send": drafts.finalize_for_send,
}


@pytest.mark.parametrize("caller", list(CALLERS))
def test_each_call_site_says_in_its_docstring_what_it_changes(caller: str) -> None:
    doc = CALLERS[caller].__doc__ or ""
    assert "header block" in doc, caller
    assert "body" in doc, caller


@dataclasses.dataclass(frozen=True)
class Case:
    """One call of a call site on one shape: the outcome of the new code and of the old (the bytes
    it gave, or the error it raised), the source that the kept fields and the body are the source's
    of, and the fields that were removed and added. (Where the old code had nothing to do it gave
    back the very bytes it was given, which is ``source`` itself.)"""

    label: str
    source: bytes
    new: tuple[Any, ...]
    old: tuple[Any, ...]
    removed: tuple[str, ...]
    added: tuple[str, ...]


NO_CHANGE = IdentityDecision(None, None, False)
DECISIONS = {
    "a From": IdentityDecision(ALICE, None, False),
    "a From and a Sender": IdentityDecision(BOB, ALICE, False),
    "a Sender": IdentityDecision(None, ALICE, False),
    "no Sender": IdentityDecision(None, None, True),
    "a From and no Sender": IdentityDecision(ALICE, None, True),
}


def _gate_cases(name: str) -> list[Case]:
    raw = CORPUS[name]
    cases = [
        Case(
            "no change",
            raw,
            outcome(sendidentity.apply_send_identity, raw, NO_CHANGE),
            outcome(old_apply_send_identity, raw, NO_CHANGE),
            (),
            (),
        )
    ]
    for label, decision in DECISIONS.items():
        removed = [h for h, value in (("From", decision.new_from),) if value]
        if decision.new_sender is not None or decision.drop_sender:
            removed.append("Sender")
        added = [
            h
            for h, value in (("From", decision.new_from), ("Sender", decision.new_sender))
            if value
        ]
        cases.append(
            Case(
                label,
                raw,
                outcome(sendidentity.apply_send_identity, raw, decision),
                outcome(old_apply_send_identity, raw, decision),
                tuple(removed),
                tuple(added),
            )
        )
    return cases


def _stamp_cases(name: str) -> list[Case]:
    raw = CORPUS[name]
    stamped = tuple(h for h in ("Date", "Message-ID") if not _present(raw, h))
    return [
        Case(
            "stamp",
            raw,
            outcome(submission.stamp_for_sender, raw, ALICE),
            outcome(old_stamp_for_sender, raw, ALICE),
            (),
            stamped,
        )
    ]


def _wire_cases(name: str) -> list[Case]:
    raw = CORPUS[name]
    source = defang_headers(raw)
    head = parse_headers(source, SMTP_POLICY)
    stripped = tuple(h for h in REMOVE_BCC if has_header(head, h))
    stamped = tuple(h for h in ("Date", "Message-ID") if not _present(source, h))
    return [
        Case(
            "the wire message",
            source,
            outcome(lambda: submission._prepare_for_transmission(raw, "example.com")[0]),
            outcome(lambda: old_prepare_for_transmission(raw, "example.com")[0]),
            stripped,
            stamped,
        )
    ]


def _thread_cases(name: str) -> list[Case]:
    raw = CORPUS[name]
    return [
        Case(
            "thread",
            raw,
            outcome(eas_sendmail._thread_from_source, raw, "<src@example.com>"),
            outcome(old_thread_from_source, raw, "<src@example.com>"),
            (),
            ("In-Reply-To", "References"),
        )
    ]


class _Identity:
    """What ``EwsSendIdentity`` answers: the address asked for, or a refusal for a stranger (the
    one question ``_from_beside_mime`` asks of it)."""

    def __init__(self, *strangers: str) -> None:
        self.strangers = strangers

    def send_identity(self, requested: str | None) -> tuple[str, str | None]:
        if requested in self.strangers:
            raise SendIdentityError(requested or "")
        return requested or ALICE, None


def _identity(*strangers: str) -> Any:
    return _Identity(*strangers)


def _beside(address: str, name: str = "Alice") -> Element:
    return fromstring(
        f'<t:Message xmlns:t="{NS_T}"><t:From><t:Mailbox><t:Name>{name}</t:Name>'
        f"<t:EmailAddress>{address}</t:EmailAddress></t:Mailbox></t:From></t:Message>"
    )


def _beside_cases(name: str) -> list[Case]:
    raw = CORPUS[name]
    cases = []
    for address, shown in ((ALICE, "Alice"), ("zoe@example.com", "Zoë"), ("x@y.test", "X")):
        identity = _identity("x@y.test")
        element = _beside(address, shown)
        cases.append(
            Case(
                f"a t:From of {address}",
                raw,
                outcome(createitem._from_beside_mime, identity, element, raw),
                outcome(old_from_beside_mime, identity, element, raw),
                (),
                ("From",),
            )
        )
    return cases


SITES: dict[str, Callable[[str], list[Case]]] = {
    "the identity gate": _gate_cases,
    "the stamp": _stamp_cases,
    "the wire message": _wire_cases,
    "the threading stamp": _thread_cases,
    "a From beside the MIME": _beside_cases,
}
SITE_SHAPES = [pytest.param(site, name, id=f"{site}: {name}") for site in SITES for name in CORPUS]


@pytest.mark.parametrize(("site", "name"), SITE_SHAPES)
def test_a_call_site_reads_as_it_always_did(site: str, name: str, fixed_clock: None) -> None:
    """Each call site on each shape: the same answer or the same error as the whole-message way,
    the very same bytes where it had nothing to do, and otherwise the same message."""
    for case in SITES[site](name):
        where = (site, name, case.label)
        assert case.new[0] == case.old[0], (where, case.new, case.old)
        if case.new[0] == "error":
            assert case.new == case.old, where
            continue
        new, old = case.new[1], case.old[1]
        if old is case.source:
            assert new is old, where  # nothing to do: the very bytes
        elif name in WHOLE:
            # (nothing to change: the very bytes, with the line the old way dropped)
            assert new == old or new is case.source, where
        else:
            assert_reads_as_the_old_way_reads(name, case.source, new, old)


@pytest.mark.parametrize(("site", "name"), SITE_SHAPES)
def test_a_call_site_keeps_the_fields_and_the_body(site: str, name: str, fixed_clock: None) -> None:
    for case in SITES[site](name):
        if case.new[0] == "error" or case.old[1] is case.source:
            continue
        assert_keeps_the_fields_and_the_body(
            name, case.source, case.new[1], removed=case.removed, added=case.added
        )


@pytest.mark.parametrize("name", list(CORPUS))
def test_the_wire_message_has_the_recipients_it_always_had(name: str, fixed_clock: None) -> None:
    raw = CORPUS[name]
    new = outcome(submission._prepare_for_transmission, raw, "example.com")
    old = outcome(old_prepare_for_transmission, raw, "example.com")
    assert new[0] == old[0], name
    if new[0] == "ok":
        assert new[1][1] == old[1][1], name


def test_a_complete_crlf_message_with_no_bcc_goes_as_it_is() -> None:
    for name in ("complete; plain", "complete; multipart", "raw UTF-8 names, stamped"):
        raw = CORPUS[name]
        assert submission._prepare_for_transmission(raw, "example.com")[0] is raw, name
        assert submission.stamp_for_sender(raw, ALICE) is raw, name


def test_a_message_that_is_threaded_already_is_not_touched() -> None:
    for have in (b"In-Reply-To: <p@x>", b"References: <p@x>"):
        already = _join([FROM, TO, have, DATE, MID])
        assert eas_sendmail._thread_from_source(already, "<src@example.com>") is already


def test_the_threading_stamp_still_relays_what_it_got_on_any_failure() -> None:
    raw = CORPUS["complete; plain"]
    assert eas_sendmail._thread_from_source(raw, "<a@x>\r\nBcc: evil@example.test") is raw


def test_a_mime_with_no_t_from_is_left_as_it_is() -> None:
    raw = CORPUS["unstamped; plain"]
    empty = fromstring(f'<t:Message xmlns:t="{NS_T}"/>')
    assert createitem._from_beside_mime(_identity(), empty, raw) is raw


# --- the web's finalize ----------------------------------------------------------------------


def _draft(
    *,
    html: str | None = "<p>Hello <b>Bob</b></p>",
    bcc: str | None = None,
    files: Sequence[tuple[str, bytes]] = (),
    subject: str = "Hello",
    to: str = "Bob <bob@example.com>",
    sender: str = "Alice <alice@example.com>",
    text: str = "Hello Bob.\n",
) -> bytes:
    """A stored draft as the web composes one (``compose_from_store``): policy default, LF."""
    from pyexchangeserver.compose import header_safe

    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = sender
    message["To"] = to
    if bcc is not None:
        message["Bcc"] = bcc
    message["Subject"] = header_safe(subject)
    message["Message-ID"] = "<web.0123456789abcdef0123456789abcdef@example.com>"
    if html is not None:
        message.set_content(html, subtype="html")
    else:
        message.set_content(text)
    for name, content in files:
        message.add_attachment(
            content, maintype="application", subtype="octet-stream", filename=name
        )
    return message.as_bytes()


WEB_ID = "<web.fedcba9876543210fedcba9876543210@example.com>"
WEB_COMPOSES: dict[str, bytes] = {
    "plain text": _draft(html=None),
    "HTML": _draft(),
    "HTML and a Bcc": _draft(bcc="Carol <carol@remote.example>, dan@remote.example"),
    "plain text and a Bcc": _draft(html=None, bcc="carol@remote.example"),
    "HTML and an attachment": _draft(files=[("a.bin", random.Random(1).randbytes(5000))]),
    "plain text and two attachments": _draft(
        html=None,
        files=[
            ("a.bin", random.Random(2).randbytes(4000)),
            ("b.bin", random.Random(3).randbytes(9)),
        ],
    ),
    "non-ASCII names": _draft(
        subject="Café Zoë 你好",
        to="Müller <m@example.com>, =?utf-8?q?Zo=C3=AB?= <zoe@example.com>",
        sender="José Zoë <jose@example.com>",
        files=[("résumé ✓.bin", random.Random(4).randbytes(3000))],
    ),
    "a long subject": _draft(subject="A rather long subject " * 12),
    "a long subject and a long To": _draft(
        subject="word " * 60,
        to=", ".join(f"Person Number {n} <p{n}@example.com>" for n in range(12)),
    ),
    "HTML with a table and a link": _draft(
        html='<table><tr><td>a</td></tr></table><p><a href="https://example.com/x?y=1">x</a></p>'
    ),
}


def unboundaried(mime: bytes) -> bytes:
    """``mime`` without the random boundary the email package gives a multipart it writes."""
    return re.sub(rb"={5,}\d+==", b"=====<boundary>==", mime)


@pytest.mark.parametrize("name", list(WEB_COMPOSES))
def test_the_web_compose_goes_on_the_wire_as_it_always_did(name: str, fixed_clock: None) -> None:
    """The draft through the old chain (``finalize_for_send`` writing LF, then
    ``_prepare_for_transmission`` parsing it again and writing CRLF) and through the new one: the
    wire bytes are the same. (The Date is the clock's, fixed for both.)"""
    raw = WEB_COMPOSES[name]
    finalized = drafts.finalize_for_send(raw, WEB_ID)
    assert crlf_throughout(finalized), "the CRLF of the SMTP policy: no second parse to make it so"
    new_wire, new_recipients = submission._prepare_for_transmission(finalized, "example.com")
    old_wire, old_recipients = old_prepare_for_transmission(
        old_finalize_for_send(raw, WEB_ID), "example.com"
    )
    assert new_recipients == old_recipients
    # (the random boundary the email package gives each multipart it makes aside: two writes of the
    # same draft differ in nothing else)
    assert unboundaried(new_wire) == unboundaried(old_wire), name


def test_a_web_compose_with_no_html_body_is_not_parsed_at_all() -> None:
    """A single plain-text part (or any top-level type but HTML and multipart) has no HTML body to
    be found, so the header block is all that is read, and all that is changed."""
    raw = _draft(html=None, text="A long line of text. " * 50_000)
    with lock_probe() as probe:
        out = drafts.finalize_for_send(raw, WEB_ID)
    probe.assert_whole_parses(0)
    assert probe.serializations() == []
    assert out.endswith(crlf(raw[raw.index(b"\n\n") + 2 :]))
    assert parse_header_block(out).internet_message_id == WEB_ID


def test_a_web_compose_of_plain_text_and_files_is_read_once_and_not_written() -> None:
    """A multipart is read once, to find whether it has an HTML body; this one has none, so the
    Message-ID is a change of its header block and the body keeps its bytes."""
    raw = _draft(html=None, files=[("a.bin", random.Random(5).randbytes(900_000))])
    with lock_probe() as probe:
        out = drafts.finalize_for_send(raw, WEB_ID)
    probe.assert_whole_parses(1)
    assert probe.serializations() == []
    assert body_of(out) == crlf(body_of(raw))
    assert parse_header_block(out).internet_message_id == WEB_ID


def test_a_web_compose_with_an_html_part_is_parsed_once_and_written_once() -> None:
    """(The tree that is written is the skeleton of the message, its
    attachments tokens, and the message is made of what was written in one allocation, so what the
    generator writes is small and the message of megabytes is made once, by ``fill``.)"""
    from pyexchangeserver.content import headerguard

    raw = _draft(files=[("a.bin", random.Random(5).randbytes(900_000))])
    written: list[int] = []
    made: list[int] = []
    real_as_bytes = headerguard._WritableMessage.as_bytes
    real_fill = headerguard._Runs.fill

    def as_bytes(self: Any, *args: Any, **kwargs: Any) -> bytes:
        out = real_as_bytes(self, *args, **kwargs)
        written.append(len(out))
        return out

    def fill(self: Any, text: bytes, linesep: bytes) -> bytes:
        out = real_fill(self, text, linesep)
        made.append(len(out))
        return out

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard._WritableMessage, "as_bytes", as_bytes)
        patch.setattr(headerguard._Runs, "fill", fill)
        with lock_probe() as probe:
            out = drafts.finalize_for_send(raw, WEB_ID)
    probe.assert_whole_parses(1)
    assert len(written) == 1 and written[0] < 50_000, "the tree is written once, without its files"
    assert made == [len(out)] and len(out) > 900_000, "the message is made once, from that"
    assert crlf_throughout(out)
    parsed = parse_message(out)
    assert parsed.body_text and parsed.body_html, "a plain-text part before the HTML one"


def test_the_wire_message_of_a_web_compose_is_not_parsed_and_written_a_second_time() -> None:
    raw = _draft(bcc="carol@remote.example", files=[("a.bin", random.Random(6).randbytes(900_000))])
    finalized = drafts.finalize_for_send(raw, WEB_ID)
    with lock_probe() as probe:
        wire, recipients = submission._prepare_for_transmission(finalized, "example.com")
    probe.assert_whole_parses(0)  # (it was the reading of the recipients: it is no longer made)
    assert probe.serializations() == []
    assert recipients == ["bob@example.com", "carol@remote.example"]
    assert b"Bcc:" not in wire[: wire.index(b"\r\n\r\n")]


# --------------------------------------------------------------------------- #
# What the old way did to the bytes that the new way does not
# --------------------------------------------------------------------------- #


def test_a_message_the_old_way_could_not_write_is_sent_as_it_came() -> None:
    """A raw 8-bit value in a header the standard library reads as text it cannot place
    (``MIME-Version: Zoë <zoe@example.com>``): ``as_bytes()`` refolds it into an encoded word of a
    lone surrogate and raises ``UnicodeEncodeError``, so a send that had to change a header of such
    a message failed (an HTTP 500 for EAS, EWS and the web). Writing only the header block, the new
    way keeps the field as it came and the send succeeds. Now the whole-message way
    writes such a field as it was received too (``_BoundedEmailPolicy._as_received``), so neither
    way raises and both keep the field."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw_bytes = (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: Zoë <zoe@example.com>\r\n"
        "\r\nhi\r\n"
    ).encode()
    add = [("Message-ID", "<m@example.com>")]
    state, written = outcome(old_edit, raw_bytes, [], add)[:2]
    assert state == "ok" and "MIME-Version: Zoë <zoe@example.com>".encode() in written
    new = edit_headers(raw_bytes, add=add)
    assert new.startswith(raw_bytes.split(b"\r\n\r\n")[0] + b"\r\nMessage-ID: <m@example.com>")
    assert "MIME-Version: Zoë <zoe@example.com>".encode() in new
    # And through the wire message: a Bcc to strip is such a change.
    with_bcc = raw_bytes.replace(b"To:", b"Bcc: c@example.com\r\nTo:")
    assert outcome(old_prepare_for_transmission, with_bcc, "example.com")[0] == "ok"
    wire, recipients = submission._prepare_for_transmission(with_bcc, "example.com")
    assert sorted(recipients) == ["b@example.com", "c@example.com"]
    assert b"Bcc:" not in wire and "MIME-Version: Zoë <zoe@example.com>".encode() in wire


def test_the_classes_of_byte_difference() -> None:
    """Each way the bytes of a changed message differ from the whole-message way's, the fields and
    values being the same. The new way changes the header block only: whatever the generator of
    ``as_bytes()`` did to the rest of the message, it no longer does."""
    from pyexchangeserver.content.headeredit import edit_headers

    def both(raw: bytes) -> tuple[bytes, bytes]:
        return edit_headers(raw, add=[("X-Added", "1")]), old_edit(raw, [], [("X-Added", "1")])

    # 1. A long header is refolded by the old way; the new one keeps the source's lines.
    new, old = both(CORPUS["a long subject that refolds"])
    assert new != old and b"word " * 40 + b"\r\n" in new and b"word " * 40 + b"\r\n" not in old
    # 1b. So is a long header of a part inside the body.
    new, old = both(CORPUS["complete; multipart, a long part header"])
    long_line = b'filename="a-file-name-long-enough-that-the-generator-would-refold-this-line.bin"'
    assert long_line in new and long_line not in old
    # 2. The space after the colon: the old way writes ``Name: value``.
    new, old = both(CORPUS["no space after the colon, and many"])
    assert b"From:alice@example.com\r\n" in new and b"From: alice@example.com\r\n" in old
    # 3. A closing boundary the old way adds to a multipart that has none.
    new, old = both(CORPUS["complete; multipart, no closing boundary"])
    assert b"--B--" not in new and old.rstrip().endswith(b"--B--")
    # 4. Padding after a boundary line, dropped by the old way.
    new, old = both(CORPUS["complete; multipart, padding after a boundary"])
    assert b"--B  \r\n" in new and b"--B  \r\n" not in old
    # 5. Raw UTF-8 header bytes (RFC 6532). The old way once wrote them as ``=?unknown-8bit?q?``
    # words; since SMTPUTF8 the policy keeps a UTF-8 field as received, so both ways agree.
    new, old = both(CORPUS["raw UTF-8 names"])
    assert "Zoë".encode() in new and b"=?unknown-8bit?" not in new
    assert new == old
    # 6. Folded headers: the new way keeps the source's folds and its tabs.
    new, old = both(CORPUS["folded and repeated headers"])
    assert b"To: Bob <bob@example.com>,\r\n\tCarol <carol@remote.example>,\r\n dave@" in new
    # 6b. A Date the parser cannot read, too long for a line: the old way writes it empty.
    unreadable = _join([FROM, TO, b"Date: " + b"not a date " * 12, MID])
    new, old = both(unreadable)
    assert b"Date: " + b"not a date " * 12 in new and b"\r\nDate:\r\n" in old
    # 6c. A Message-ID with no place to fold: the old way puts it on a line of its own, and it
    # then reads as the running standard library reads a field whose value starts on a line of its
    # own (3.12.16 and later: without the space the fold put in front; earlier: with it).
    odd_id = _join([FROM, TO, b"Message-ID: " + b"x" * 100])
    new, old = both(odd_id)
    assert b"Message-ID: " + b"x" * 100 + b"\r\n" in new and b"Message-ID:\r\n x" in old
    assert read(new)["internet_message_id"] == "x" * 100
    stdlib_id = str(BytesParser().parsebytes(old)["Message-ID"])
    assert stdlib_id.strip() == "x" * 100
    assert read(old)["internet_message_id"] == stdlib_id
    # 7. A message with no blank line gets one from both, and the new way no more than that.
    new, old = both(CORPUS["a header block, no blank line, no final line end"])
    assert new == old and new.endswith(b"X-Added: 1\r\n\r\n")


# --------------------------------------------------------------------------- #
# DKIM: a redirected message still verifies
# --------------------------------------------------------------------------- #

SRS_SECRET = "test-srs-secret"  # noqa: S105 - a test value
SRS_DOMAIN = "example.com"
SIGNED_BY = "remote.example"
LONG_SUBJECT = b"Subject: " + b"a long subject that the whole-message way would refold " * 3
SENDER = b"From: Carol <carol@remote.example>"
ADDRESSEE = b"To: Alice <alice@example.com>"
CANONICALIZATIONS = [
    pytest.param((b"relaxed", b"relaxed"), id="relaxed"),
    pytest.param((b"simple", b"simple"), id="simple"),
    pytest.param((b"relaxed", b"simple"), id="relaxed-simple"),
]


def _signed(pem: bytes, canonicalize: tuple[bytes, bytes], head: Sequence[bytes]) -> bytes:
    """``head`` (a header block) and a body, signed by remote.example over From, To, Subject."""
    unsigned = CRLF.join(head) + 2 * CRLF + "Body: café naïve\r\n".encode()
    signature = dkim.sign(
        unsigned,
        b"sel",
        SIGNED_BY.encode(),
        pem,
        include_headers=[b"from", b"to", b"subject"],
        canonicalize=canonicalize,
    )
    return signature + unsigned


@pytest.mark.parametrize("canonicalize", CANONICALIZATIONS)
def test_a_signed_message_that_needs_a_header_change_still_verifies(
    canonicalize: tuple[bytes, bytes],
) -> None:
    """A message with a Bcc and no Date or Message-ID, and a Subject the old way refolds, is
    signed over its From, To and Subject. The wire message has the Bcc off and a Date and
    Message-ID on; the signature verifies on it in every canonicalization. (The old way's bytes
    break ``simple``: its refolded Subject is not the signed one.)"""
    pem, txt = _rsa_key_pair()
    signed = _signed(pem, canonicalize, [SENDER, ADDRESSEE, LONG_SUBJECT, b"Bcc: x@y.test"])
    wire, _ = submission._prepare_for_transmission(signed, SIGNED_BY)
    block = wire[: wire.index(b"\r\n\r\n")]
    assert wire != signed and b"Bcc:" not in block
    assert b"Message-ID:" in block and b"Date:" in block
    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)
    old_wire, _ = old_prepare_for_transmission(signed, SIGNED_BY)
    if canonicalize[0] == b"simple":
        assert not dkim.DKIM(old_wire).verify(dnsfunc=lambda name, timeout=5: txt)


@pytest.mark.parametrize("canonicalize", CANONICALIZATIONS)
def test_a_signed_message_that_needs_nothing_is_sent_as_it_is(
    canonicalize: tuple[bytes, bytes],
) -> None:
    pem, txt = _rsa_key_pair()
    signed = _signed(pem, canonicalize, [SENDER, ADDRESSEE, LONG_SUBJECT, DATE, MID])
    wire, _ = submission._prepare_for_transmission(signed, SIGNED_BY)
    assert wire is signed
    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)


@pytest.fixture
def owner_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'redirect.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
    return factory


def _redirect_rule(session: Session, mailbox: Mailbox) -> None:
    conditions = {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
    session.add(
        InboxRule(
            mailbox_id=mailbox.id,
            rule_id=uuid4().hex,
            display_name="redirect",
            priority=0,
            is_enabled=True,
            is_stop=False,
            conditions_json=json.dumps(conditions),
            actions_json=json.dumps([{"redirect": [DAN]}]),
        )
    )
    session.flush()


@pytest.mark.parametrize("canonicalize", CANONICALIZATIONS)
@pytest.mark.parametrize("shape", ["complete", "needs a Date, a Message-ID and a Bcc strip"])
def test_a_signed_message_redirected_by_a_rule_still_verifies(
    owner_factory: sessionmaker[Session], canonicalize: tuple[bytes, bytes], shape: str
) -> None:
    """The whole path of a redirect (``deliver`` -> the rule records it -> after the delivery's
    commit ``compose_pending`` -> ``prepare_submission`` -> ``_prepare_for_transmission``;
    the rule once called ``submit`` inside the transaction): the original
    sender's signature verifies on the bytes that go into the outbound queue, with or without a
    header the wire copy has to change."""
    pem, txt = _rsa_key_pair()
    head = (
        [SENDER, ADDRESSEE, LONG_SUBJECT, DATE, MID]
        if shape == "complete"
        else [SENDER, ADDRESSEE, LONG_SUBJECT, b"Bcc: x@y.test"]
    )
    signed = _signed(pem, canonicalize, head)
    with session_scope(owner_factory) as session:
        mailbox = session.execute(
            select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
        ).scalar_one()
        _redirect_rule(session, mailbox)
        config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
        deliver(session, mailbox, signed, config=config)
        settle_rule_sends(session, owner_factory, config=config)
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        wire = bytes(outbound.mime_blob)
    assert b"Auto-Submitted: auto-forwarded" in wire
    assert b"Bcc:" not in wire[: wire.index(b"\r\n\r\n")]
    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)


# --------------------------------------------------------------------------- #
# One whole parse fewer; none for the header change; and the memory
# --------------------------------------------------------------------------- #


def _big(*extra: bytes, stamped: bool = True) -> bytes:
    """About 8 MiB of photos (nine parts), with the header lines of ``extra`` and, unless asked
    not to, a Date and a Message-ID."""
    raw = phone_message()
    if not stamped:
        raw = raw.replace(b"Date: Mon, 26 Oct 2026 09:00:00 +0000\r\n", b"").replace(
            b"Message-ID: <photos-1@example.invalid>\r\n", b""
        )
    return b"".join(line + CRLF for line in extra) + raw


def test_no_call_site_parses_a_message_to_change_its_header_block() -> None:
    """A megabyte message through each header change, none of them a whole parse or a write of
    the tree: the identity gate (a From rewritten), the stamp, the threading stamp, the From beside
    the MIME; and the wire message, which keeps the one reading of its recipients."""
    big = phone_message(photos=2, photo_bytes=700_000)
    unstamped = big.replace(b"Date: Mon, 26 Oct 2026 09:00:00 +0000\r\n", b"").replace(
        b"Message-ID: <photos-1@example.invalid>\r\n", b""
    )
    with_bcc = b"Bcc: carol@remote.example\r\n" + big
    nobody = unstamped.replace(b"From: Alice <alice@example.invalid>\r\n", b"")

    def parses(call: Callable[[], Any]) -> tuple[int, int, int]:
        with lock_probe() as probe:
            call()
        return len(probe.whole_parses()), len(probe.serializations()), len(probe.decodes())

    gate = functools.partial(
        sendidentity.apply_send_identity, big, IdentityDecision(ALICE, None, False)
    )
    assert parses(gate) == (0, 0, 0)
    assert parses(lambda: submission.stamp_for_sender(unstamped, ALICE)) == (0, 0, 0)
    assert parses(lambda: submission.stamp_for_sender(big, ALICE)) == (0, 0, 0)
    assert parses(lambda: eas_sendmail._thread_from_source(unstamped, "<s@x>")) == (0, 0, 0)
    beside = functools.partial(createitem._from_beside_mime, _identity(), _beside(ALICE), nobody)
    assert parses(beside) == (0, 0, 0)
    # The wire message: no reading of the message at all (its
    # recipients are read from the header block; it was one whole reading, which decoded the two
    # photos), and no tree written.
    for raw in (with_bcc, unstamped, big):
        reading, written, decoded = parses(
            functools.partial(submission._prepare_for_transmission, raw, "example.com")
        )
        assert (reading, written, decoded) == (0, 0, 0)


def test_the_helper_itself_parses_nothing_and_writes_no_tree() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    big = _big(b"Bcc: carol@remote.example")
    with lock_probe() as probe:
        out = edit_headers(big, remove=REMOVE_BCC, add=[("X-Added", "1")])
    probe.assert_whole_parses(0)
    assert probe.serializations() == [] and probe.decodes() == []
    assert len(out) < len(big)


def test_prepare_for_transmission_of_8_mib_with_a_bcc_costs_the_one_copy() -> None:
    """``_prepare_for_transmission`` of an 8 MiB message with a Bcc and no Date: the header-block
    edit costs the copy it makes of the message (the body behind a new block) and no tree. The
    recipients are still read by ``parse_message``, whose own peak (1.1 x here) is the most it
    holds above the message; so the whole is held to what the reading costs or 1.1 x, whichever is
    more (it was 3.9 x)."""
    big = _big(b"Bcc: carol@remote.example", stamped=False)
    assert len(big) >= 8 * MIB
    reading, _ = traced_peak(lambda: parse_message(big))

    peak, (wire, recipients) = traced_peak(
        lambda: submission._prepare_for_transmission(big, "example.com")
    )
    assert recipients == ["bob@example.invalid", "carol@remote.example"]
    assert b"Bcc:" not in wire[: wire.index(b"\r\n\r\n")] and b"Date:" in wire[:400]
    assert peak <= max(reading, 1.1 * len(big)) + 0.05 * len(big), times(peak, big)


def test_the_header_edit_alone_costs_the_copy_of_8_mib(monkeypatch: pytest.MonkeyPatch) -> None:
    """The edit of ``_prepare_for_transmission``: at most 1.1 x the message above it (it was 2 x
    and more: the tree, then ``as_bytes()``). (It stubbed out the reading of the recipients, which
    is no longer done: the recipients are read from the header block.)"""
    big = _big(b"Bcc: carol@remote.example", stamped=False)
    peak, (wire, _) = traced_peak(lambda: submission._prepare_for_transmission(big, "example.com"))
    assert b"Bcc:" not in wire[: wire.index(b"\r\n\r\n")]
    assert peak <= 1.1 * len(big), times(peak, big)


# --- the paths: one whole parse fewer, counted with the lock probe ----------------------------


@pytest_asyncio.fixture
async def eas_world(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    url = f"sqlite+pysqlite:///{tmp_path / 'eas.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
    read_engine = create_read_only_engine(url)
    app = build_eas_app(factory, read_factory=create_read_session_factory(read_engine))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        read_engine.dispose()
        engine.dispose()


@pytest_asyncio.fixture
async def ews_world(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    url = f"sqlite+pysqlite:///{tmp_path / 'ews.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
    read_engine = create_read_only_engine(url)
    app = build_ews_app(factory, read_factory=create_read_session_factory(read_engine))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        read_engine.dispose()
        engine.dispose()


def _mail(*, bcc: str | None, stamped: bool, from_: str | None = ALICE) -> bytes:
    """What a phone or a Mac sends: a line of text and a megabyte photo, To Bob (here) and Cc
    Carol (elsewhere), with a Bcc if asked, and a Date and Message-ID if asked."""
    message = EmailMessage()
    if from_ is not None:
        message["From"] = from_
    message["To"] = BOB
    message["Cc"] = CAROL
    if bcc is not None:
        message["Bcc"] = bcc
    message["Subject"] = "Photos"
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = "<phone-1@example.com>"
    message.set_content("The photos are attached.\n")
    message.add_attachment(
        random.Random(7).randbytes(PHOTO), maintype="image", subtype="jpeg", filename="IMG_0001.jpg"
    )
    return message.as_bytes()


#: What each path makes, counted at the email parser for a megabyte of photos with a Bcc to strip
#: or a stamp to add. Before the item (the same test on the code before): SendMail 7 (header
#: limits, the check for a header, the reading, the two of ``_prepare_for_transmission``, and the
#: two of the reading of the copy), SmartReply 8 (and the threading stamp), CreateItem 6 (5 when it
#: carries a Date and Message-ID) and the web's Send 7 (and 2 writes of a tree). Now each is
#: without the second parse of ``_prepare_for_transmission``, and without the parse of its own
#: stamp: SendMail 6, SmartReply 6, CreateItem 4, the web's Send 6 (and 1 write).
EAS_SENDMAIL_PARSES = 6
EAS_SMARTREPLY_PARSES = 6
EWS_CREATEITEM_PARSES = 4
WEB_SEND_PARSES = 6


def _wire_of(factory: sessionmaker[Session]) -> bytes:
    with session_scope(factory) as session:
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        return bytes(outbound.mime_blob)


def _assert_the_wire_is_stamped_and_blind(wire: bytes) -> None:
    block = wire[: wire.index(b"\r\n\r\n")]
    assert b"Bcc:" not in block and b"Message-ID:" in block and b"Date:" in block
    assert base64.b64encode(random.Random(7).randbytes(PHOTO))[:60] in wire.replace(CRLF, b"")


@pytest.mark.parametrize(
    ("bcc", "stamped"),
    [(CAROL, True), (None, False), (DAN, False)],
    ids=["a Bcc to strip", "a stamp to add", "both"],
)
async def test_an_eas_sendmail_parses_the_message_one_time_fewer(
    eas_world: tuple[sessionmaker[Session], TestClient], bcc: str | None, stamped: bool
) -> None:
    factory, client = eas_world
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    send = phone.send_mail(_mail(bcc=bcc, stamped=stamped), client_id="c-1", save_to_sent=True)
    with lock_probe() as probe:
        assert await send is None
    probe.assert_nothing_inside_lock()
    assert len(probe.whole_parses()) <= EAS_SENDMAIL_PARSES, probe.whole_parses()
    assert probe.serializations() == [], "nothing is written from a tree"
    _assert_the_wire_is_stamped_and_blind(_wire_of(factory))


async def test_an_eas_smartreply_threads_and_sends_with_two_whole_parses_fewer(
    eas_world: tuple[sessionmaker[Session], TestClient],
) -> None:
    """The client's MIME carries neither In-Reply-To nor References: the threading stamp wrote the
    whole message again; now it writes a field."""
    factory, client = eas_world
    source = EmailMessage()
    source["From"] = "Sam <sam@remote.example>"
    source["To"] = ALICE
    source["Subject"] = "Look"
    source["Message-ID"] = "<source-1@remote.example>"
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    with session_scope(factory) as session:
        mailbox = session.execute(
            select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
        ).scalar_one()
        mid = deliver(session, mailbox, source.as_bytes()).mid
    request = WbxmlElement("ComposeMail", "SmartReply")
    request.add(WbxmlElement("ComposeMail", "ClientId", text="c-1"))
    request.add(WbxmlElement("ComposeMail", "Source")).add(
        WbxmlElement("ComposeMail", "ItemId", text=str(mid))
    )
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=_mail(bcc=DAN, stamped=False)))
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    send = phone.send("SmartReply", request)
    with lock_probe() as probe:
        assert await send is None
    probe.assert_nothing_inside_lock()
    assert len(probe.whole_parses()) <= EAS_SMARTREPLY_PARSES, probe.whole_parses()
    assert probe.serializations() == []
    wire = _wire_of(factory)
    assert b"In-Reply-To: <source-1@remote.example>" in wire[: wire.index(b"\r\n\r\n")]
    _assert_the_wire_is_stamped_and_blind(wire)


@pytest.mark.parametrize(
    ("bcc", "stamped"),
    [(CAROL, True), (None, False), (DAN, False)],
    ids=["a Bcc to strip", "a stamp to add", "both"],
)
async def test_an_ews_createitem_parses_the_message_fewer_times(
    ews_world: tuple[sessionmaker[Session], TestClient], bcc: str | None, stamped: bool
) -> None:
    factory, client = ews_world
    mime = _mail(bcc=bcc, stamped=stamped)
    body = (
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(mime).decode('ascii')}</t:MimeContent>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    with lock_probe() as probe:
        response = await EwsClient(client, username=ALICE, password=PASSWORD).call(body)
    probe.assert_nothing_inside_lock()
    code = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    assert code is not None and code.get("ResponseClass") == "Success"
    assert len(probe.whole_parses()) <= EWS_CREATEITEM_PARSES, probe.whole_parses()
    assert probe.serializations() == []
    _assert_the_wire_is_stamped_and_blind(_wire_of(factory))


def test_a_web_send_parses_and_writes_the_message_fewer_times(
    factory: sessionmaker[Session],
) -> None:
    """The draft's HTML gets its plain-text part (one parse and one write: that is the page's), and
    that write is CRLF, so the wire message is no longer parsed and written again to make it so."""
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
        assert alice.mailbox is not None
        mailbox_id, user_id = alice.mailbox.id, alice.id
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender="",
        to=(Person("", BOB), Person("", CAROL)),
        cc=(),
        bcc=(Person("", DAN),),
        subject="Photos",
        body=drafts.clean_body("<p>Photos</p>"),
    )
    with session_scope(factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    with session_scope(factory) as session:
        added = drafts.add_file(
            session,
            mailbox_id,
            saved.mid,
            name="IMG_0001.jpg",
            content_type="image/jpeg",
            content=random.Random(7).randbytes(PHOTO),
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    assert added.status == "ok"
    with lock_probe() as probe, session_scope(factory) as session:
        sent = drafts.send_draft(
            session, mailbox_id, user_id, data, mid=saved.mid, change_number=None
        )
    assert sent.status == "sent"
    assert len(probe.whole_parses()) <= WEB_SEND_PARSES, probe.whole_parses()
    assert len(probe.serializations()) <= 1, probe.serializations()
    wire = _wire_of(factory)
    block = wire[: wire.index(b"\r\n\r\n")]
    assert b"Bcc:" not in block and b"Date:" in block and crlf_throughout(wire)
    with session_scope(factory) as session:
        sent_folder = folder_by_role(session, mailbox_id, SpecialFolder.SENT)
        assert sent_folder is not None
        (copy,) = session.scalars(select(Item).where(Item.folder_id == sent_folder.id)).all()
        assert bytes(copy.mime_blob or b"") == wire
