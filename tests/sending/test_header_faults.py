"""The send's header faults.

**A field with white space before its colon** (``Bcc : x``, ``From : x``, ``To<TAB>: x``; RFC 5322
section 4.5's obsolete syntax, which a receiver MUST accept and read as the field it names). The
standard library's parser does not take such a line for a field: ``Bcc : x`` ends the header block
there (a ``MissingHeaderBodySeparatorDefect``) and the fields behind it, the Date, the Message-ID,
the Content-Type, are body to the server, while Postfix and every mail client read them as the
header fields they are; ``From : x`` is taken for a unix-from line and dropped. So the server read
one header block and the people it sends to another. On the code before the item, at every door:

* the Bcc was neither enveloped nor stripped (every recipient was told who else was blind-copied);
* the identity gate passed the From it read and the recipient's client showed the one it did not;
* a stamp the server added shut the header block ahead of the line, so the line and the fields
  behind it were the text of the message that was sent;
* the Sent copy and the wire carried the line.

The rule chosen is to **write the field in the current syntax** (``content.mime.
straighten_headers``) at every door, before anything reads the message, and not to refuse the
message: the obsolete syntax is legal and the RFC says what it means, so what the client meant is
not in doubt; a refusal leaves the client's message in its Outbox to be sent again (it is why the
identity gate rewrites a From and never refuses one); and one rule, written once, serves the doors,
the drafts that are stored and sent later, and port 25. No signature is broken that held before:
the server signs the wire message itself, after every change a send makes. These tests pin:

* the rule itself: the bytes it changes (only the white space between the name and the colon, only
  in the run of header lines at the top), the bytes it leaves (the very same object when there is
  nothing to change), and a property over random messages: the parser reads from the straightened
  message the fields that an RFC 5322 receiver reads from the original;
* every door -- SMTP 587/465, SMTP on port 25 (authenticated), EAS SendMail, SmartReply and
  SmartForward with the client's MIME, EWS CreateItem (every disposition) -- sends a message with
  such a field exactly as it sends the same message in the current syntax, and what that means for
  the Bcc, the From (an owned alias among them), the Sender and the fields behind the line;
* the doors that are none: EWS UpdateItem refuses a MimeContent as read-only, and the web cannot
  write a field name; the drafts that are saved (EWS CreateItem, an EAS Type 4 draft) are
  straightened as they are stored, and a draft stored with such a line before is sent through the
  gate, which straightens it;
* **the inbound side**: what each reader of a message from the internet reads, what the clients
  read, and that nothing can show a From that DMARC did not check;
* **an empty field**: an empty (or white-space-only, or unreadable: reading as nothing) ``Date:`` or
  ``Message-ID:`` is no Date and no Message-ID -- the send stamps one, as it does for an absent
  one -- where it was a ``ValueError`` and an HTTP 500 at every door; the same for the web's
  finalize and for the threading of a reply; and the other fields a send reads (From, To, Cc, Bcc,
  Sender, Reply-To, In-Reply-To) with nothing in them. A value that says something, even one that
  is no date, is the client's, and stays.

Names the item adds are imported where they are used, so that each test fails by itself on the code
before it (``git show 29d9fb5``).
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import random
import re
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple
from xml.etree.ElementTree import Element as XmlElement

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.headerguard import SMTP_POLICY, parse_bytes
from pyexchangeserver.content.mime import header_section, parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    RecipientType,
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

CRLF = b"\r\n"
ALICE = "alice@example.com"  # the caller, who owns the mailbox
BOB = "bob@example.com"  # another user here
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
CEO = "ceo@bank.example"  # whom nobody may send as
PASSWORD = "pw"  # noqa: S105 - a test value

FROM = b"From: Alice <alice@example.com>"
TO = b"To: Bob <bob@example.com>"
CC = b"Cc: Carol <carol@remote.example>"
SUBJECT = b"Subject: Hello"
DATE = b"Date: Mon, 26 Oct 2026 10:00:00 +0000"
MID = b"Message-ID: <client-1@example.com>"
BODY = b"Hello, Bob.\r\n"


def message(*lines: bytes, body: bytes = BODY, eol: bytes = CRLF) -> bytes:
    """A message of ``lines`` (the header block), a blank line and ``body``."""
    return eol.join(lines) + eol + eol + body


# --------------------------------------------------------------------------- #
# The two ways of reading a header block
# --------------------------------------------------------------------------- #

_LINE_END = re.compile(rb"\r\n|\r|\n")
_RFC_FIELD = re.compile(rb"([\x21-\x39\x3b-\x7e]+)[ \t]*:(.*)", re.DOTALL)


def _text(value: bytes) -> str:
    return " ".join(value.decode("latin-1").split())


class Receiver(NamedTuple):
    """What a receiver reads of a header block: its ``fields`` as ``(name, value)`` (names as
    written, the white space of a fold collapsed), the offset where it ``end``s (the first line
    that is blank or is no header line) and how many bytes of ``white`` space stand between a
    field name and its colon."""

    fields: list[tuple[str, str]]
    end: int
    white: int


def receiver_reads(raw: bytes) -> Receiver:
    """The fields a receiver that follows RFC 5322 section 4.5 reads from the header block of
    ``raw``. A first line that is a continuation, and a unix-from line that is the first, are read
    as the parser reads them: no field. This is not code of the server: it is what the tests hold
    the server to (a mail client, Postfix)."""
    fields: list[tuple[str, str]] = []
    at = white = 0
    first = True
    for part in re.finditer(rb"[^\r\n]*(?:\r\n|\r|\n|\Z)", raw):
        line = part.group(0)
        if not line:
            break  # (the end of the message)
        text = _LINE_END.sub(b"", line)
        if not text:
            break  # a blank line ends the block
        if text[:1] in b" \t":
            if fields:
                name, value = fields[-1]
                fields[-1] = (name, _text(value.encode("latin-1") + b" " + text))
        elif first and text.startswith(b"From ") and not _RFC_FIELD.match(text):
            pass  # the unix-from line
        else:
            found = _RFC_FIELD.match(text)
            if found is None:
                break  # no header line: the block ends here
            fields.append((found.group(1).decode("latin-1"), _text(found.group(2))))
            gap = re.match(rb"[\x21-\x39\x3b-\x7e]+([ \t]+):", text)
            white += len(gap.group(1)) if gap is not None else 0
        first = False
        at = part.end()
    return Receiver(fields, at, white)


def parser_reads(raw: bytes) -> list[tuple[str, str]]:
    """The fields the server's parser (the SMTP policy of ``content.headerguard``) reads from the
    header block of ``raw``, in the same shape as :func:`receiver_reads`."""
    head = parse_bytes(header_section(raw), SMTP_POLICY)
    return [(name, " ".join(str(value).split())) for name, value in head.raw_items()]


def one_header_block(raw: bytes) -> bool:
    """Whether the parser and the receiver read the same fields from ``raw``."""
    return [(n.lower(), v) for n, v in parser_reads(raw)] == [
        (n.lower(), v) for n, v in receiver_reads(raw).fields
    ]


# --------------------------------------------------------------------------- #
# The rule: ``straighten_headers``
# --------------------------------------------------------------------------- #

#: The seven fields the item names, each with a value that means something to the send.
FIELDS = {
    "Bcc": f"Dan <{DAN}>",
    "From": f"Alice <{ALICE}>",
    "To": f"Bob <{BOB}>",
    "Cc": f"Carol <{CAROL}>",
    "Sender": f"Alice <{ALICE}>",
    "Reply-To": "Alice <reply@example.com>",
    "Subject": "Hello",
}
#: How the white space between the name and the colon is written: a space, a tab, several.
SPELLINGS = {"space": " ", "tab": "\t", "several": "  \t "}


def spelled(name: str, value: str, white: str) -> bytes:
    return f"{name}{white}: {value}".encode()


def clean_corpus() -> dict[str, bytes]:
    """Messages with no field in the obsolete syntax, in the shapes a header block takes. (Item
    2-28b writes the other shapes the parser and a receiver read differently: a lone CR for a line
    end, a line that is no header line, an mbox line, a line that begins with a colon. Their
    messages were in this corpus; they are the cases of ``test_header_blocks.py``.)"""
    plain = message(FROM, TO, SUBJECT, DATE, MID)
    return {
        "plain": plain,
        "bare LF": message(FROM, TO, SUBJECT, DATE, MID, eol=b"\n"),
        "mixed line ends": b"From: a@b\r\nTo: c@d\nSubject: x\r\nDate: y\r\n\r\nbody\n",
        "no body": b"\r\n".join([FROM, TO]) + b"\r\n\r\n",
        "no blank line": b"\r\n".join([FROM, TO]) + b"\r\n",
        "empty": b"",
        "a blank line first": b"\r\nSubject: not a header\r\n\r\nbody",
        "folded fields": message(
            FROM, b"To: Bob <bob@example.com>,", b"\tCarol <c@remote.example>"
        ),
        "a colon in the value": message(b"Subject: re: a : b", b"X-Time: 10:30 : 11:00", FROM),
        "a space after the colon only": message(b"Subject:   Hello", b"X-Foo:\tbar", FROM),
        "no space after the colon": message(b"Subject:Hello", FROM),
        "8-bit": "From: Zoë <z@example.com>\r\nSubject: café\r\n\r\nhi\r\n".encode(),
        "multipart": message(
            FROM,
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/mixed; boundary="B"',
            body=b"--B\r\nContent-Type: text/plain\r\n\r\npart\r\n--B--\r\n",
        ),
        # Not in the run of header lines: the body is the body's.
        "an obsolete-looking line in the body": plain + b"Bcc : in the body\r\nTo : too\r\n",
        "behind a blank line": b"From: a@b\r\n\r\nBcc : x\r\n\r\nSubject : y\r\n",
    }


def test_a_message_with_nothing_to_straighten_is_the_very_same_object() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    for name, raw in clean_corpus().items():
        assert straighten_headers(raw) is raw, name


@pytest.mark.parametrize("where", ["first", "middle", "last", "only"])
@pytest.mark.parametrize("white", list(SPELLINGS.values()), ids=list(SPELLINGS))
@pytest.mark.parametrize("name", list(FIELDS))
def test_a_field_in_the_obsolete_syntax_is_written_in_the_current_one(
    name: str, white: str, where: str
) -> None:
    """Each of the item's seven fields, spelled with a space, a tab and several, first, in the
    middle and last in the header block and alone in it: the white space goes and nothing else."""
    from pyexchangeserver.content.mime import straighten_headers

    others = [b"X-One: 1", b"X-Two: 2"]
    obsolete = spelled(name, FIELDS[name], white)
    current = spelled(name, FIELDS[name], "")
    lines = {
        "first": [obsolete, *others],
        "middle": [others[0], obsolete, others[1]],
        "last": [*others, obsolete],
        "only": [obsolete],
    }[where]
    expected = {
        "first": [current, *others],
        "middle": [others[0], current, others[1]],
        "last": [*others, current],
        "only": [current],
    }[where]
    raw = message(*lines)
    new = straighten_headers(raw)
    assert new == message(*expected)
    assert len(raw) - len(new) == len(white)
    assert one_header_block(new) and not one_header_block(raw)
    assert [n.lower() for n, _ in parser_reads(new)] == [
        n.lower() for n, _ in receiver_reads(raw).fields
    ]


@pytest.mark.parametrize("where", ["first", "last"])
@pytest.mark.parametrize("white", list(SPELLINGS.values()), ids=list(SPELLINGS))
@pytest.mark.parametrize("name", list(FIELDS))
def test_the_steps_of_a_send_read_the_whole_matrix_as_the_current_syntax(
    name: str, white: str, where: str
) -> None:
    """The identity gate, the envelope and the wire message of every field the item names, spelled
    three ways, first and last in a header block that has the stamps already: the same message and
    the same recipients as the same message in the current syntax (the doors' tests below send the
    messages through the doors themselves, a sample of this matrix at each)."""
    from pyexchangeserver.sendidentity import CallerIdentity, gate_send_identity
    from pyexchangeserver.smtp import submission

    identity = CallerIdentity(
        user_id=1, primary_address=ALICE, owned=frozenset({ALICE}), on_behalf=()
    )
    others = [
        line
        for line in (FROM, TO, CC, SUBJECT, DATE, MID)
        if not line.lower().startswith(name.lower().encode())
    ]
    value = FIELDS[name]
    results = []
    for line in (spelled(name, value, white), spelled(name, value, "")):
        lines = [line, *others] if where == "first" else [*others, line]
        raw = message(*lines)
        wire, recipients = submission._prepare_for_transmission(
            gate_send_identity(identity, raw), "example.com"
        )
        results.append((wire, recipients))
    assert results[0] == results[1]
    wire, recipients = results[0]
    assert_one_header_block(wire, "the wire message")
    assert "bcc" not in names_of(wire)
    assert (DAN in recipients) is (name == "Bcc")


def test_the_fields_behind_the_line_are_header_fields_after_it() -> None:
    """The parser ended the header block at the line and took what follows for the body."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = message(
        FROM, b"Bcc : dan@remote.example", DATE, MID, b"Content-Type: text/plain", SUBJECT
    )
    assert [n for n, _ in parser_reads(raw)] == ["From"]
    new = straighten_headers(raw)
    assert [n for n, _ in parser_reads(new)] == [
        "From",
        "Bcc",
        "Date",
        "Message-ID",
        "Content-Type",
        "Subject",
    ]


def test_from_with_a_space_is_a_from_and_not_a_unix_from_line() -> None:
    """The parser takes ``From : x`` for the unix-from line of a mailbox file and drops it."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = message(b"From : ceo@bank.example", FROM, TO)
    assert [v for n, v in parser_reads(raw) if n == "From"] == ["Alice <alice@example.com>"]
    new = straighten_headers(raw)
    assert [v for n, v in parser_reads(new) if n == "From"] == [
        "ceo@bank.example",
        "Alice <alice@example.com>",
    ]
    # ... and a real unix-from line, which has no colon behind the white space, is not a field: it
    # was left alone, and it is taken out now (a trace field put above it makes it a line that
    # Postfix ends the block at, and the parser skips)
    mbox = b"From alice@example.com Mon Oct 26 10:00:00 2026\r\nTo: a@b\r\n\r\nbody"
    assert straighten_headers(mbox) == b"To: a@b\r\n\r\nbody"


@pytest.mark.parametrize("eol", [b"\r\n", b"\n", b"\r"], ids=["CRLF", "LF", "CR"])
def test_every_kind_of_line_end_is_a_line_end(eol: bytes) -> None:
    """A lone CR ends a line for the parser as an LF does (``Subject: hi<CR>Bcc : x`` is two
    lines to it), and the line end stays what it was: but a lone CR, which a receiver that reads
    CRLF and LF does not read as a line end, is written CRLF."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = message(FROM, b"Subject: hi", b"Bcc : dan@remote.example", TO, eol=eol)
    new = straighten_headers(raw)
    written = b"\r\n" if eol == b"\r" else eol
    assert new == message(FROM, b"Subject: hi", b"Bcc: dan@remote.example", TO, eol=written)
    assert one_header_block(new)


def test_one_line_end_of_each_kind_in_one_message() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"From: a@b\rBcc : x@y\nSubject\t: s\r\nTo : c@d\r\r\nbody Bcc : not\r\n"
    # (the lone CRs are written CRLF; the LF and the CRLF are as they were)
    assert straighten_headers(raw) == (
        b"From: a@b\r\nBcc: x@y\nSubject: s\r\nTo: c@d\r\n\r\nbody Bcc : not\r\n"
    )


def test_only_the_run_of_header_lines_at_the_top_is_read() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    cases = {
        # (the line is in the body, or behind a line that ends the header block)
        "after the blank line": (
            b"From: a@b\r\n\r\nBcc : x\r\nTo : y\r\n",
            b"From: a@b\r\n\r\nBcc : x\r\nTo : y\r\n",
        ),
        # (the fix writes the line that ends the block: a blank line before it, as Postfix's
        # cleanup does, so that the line is the body's to every reader. What is behind it is the
        # body's, and not written)
        "after a line that is no header line": (
            b"From: a@b\r\nnot a header\r\nBcc : x\r\n\r\nbody",
            b"From: a@b\r\n\r\nnot a header\r\nBcc : x\r\n\r\nbody",
        ),
        "after a line with an 8-bit name": (
            "From: a@b\r\nNäme: x\r\nBcc : x\r\n\r\nbody".encode(),
            "From: a@b\r\n\r\nNäme: x\r\nBcc : x\r\n\r\nbody".encode(),
        ),
        # (and the run goes on through the lines the parser takes for headers; the unix-from line
        # and the line that starts with a colon are taken out)
        "behind a unix-from line": (
            b"From a@b Mon Oct 26 10:00:00 2026\r\nBcc : x\r\n\r\nbody",
            b"Bcc: x\r\n\r\nbody",
        ),
        "behind a continuation": (
            b"To: a@b,\r\n c@d\r\nBcc : x\r\n\r\nbody",
            b"To: a@b,\r\n c@d\r\nBcc: x\r\n\r\nbody",
        ),
        "behind a line that starts with a colon": (
            b"From: a@b\r\n: no name\r\nBcc : x\r\n\r\nbody",
            b"From: a@b\r\nBcc: x\r\n\r\nbody",
        ),
        "the first line of a message with no blank line": (b"Bcc : x\r\n", b"Bcc: x\r\n"),
        "the last line, with no line end": (b"From: a@b\r\nBcc : x", b"From: a@b\r\nBcc: x"),
    }
    for name, (raw, expected) in cases.items():
        assert straighten_headers(raw) == expected, name


def test_a_continuation_or_a_colon_in_the_value_is_not_an_obsolete_field() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    for line in (
        b" Bcc : indented, so a continuation of the field above",
        b"\tTo : so is this one",
        b"Subject: a : b",
        b"X-Url: http://example.com : here",
        b"Received: from a (b : c)",
    ):
        raw = message(FROM, line, TO)
        assert straighten_headers(raw) is raw, line


def test_the_body_keeps_its_bytes() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    body = bytes(range(256)) * 4 + b"\r\nBcc : in the body\r\n\r\nTo : too\r\n"
    raw = message(FROM, b"Bcc  : dan@remote.example", TO, body=body)
    new = straighten_headers(raw)
    assert new.endswith(CRLF * 2 + body) and new == message(
        FROM, b"Bcc: dan@remote.example", TO, body=body
    )


def test_a_relaxed_dkim_signature_survives_the_rule() -> None:
    """Does a client sign? None of this server's does (S/MIME is skipped, and the server signs the
    wire message itself after every change a send makes); a signer that did would canonicalize
    ``Subject : x`` as ``subject:x``, as it canonicalizes ``Subject: x`` (RFC 6376 section 3.4.2),
    so the signature holds over the message written in the current syntax. (With ``simple``
    canonicalization the bytes are the signed text, and a field in the obsolete syntax cannot
    be signed by any signer that parses a header, dkimpy's included.)"""
    import dkim

    from pyexchangeserver.content.mime import straighten_headers
    from smtp.test_arc_sealing import _rsa_key_pair

    pem, txt = _rsa_key_pair()
    unsigned = message(FROM, TO, SUBJECT, DATE, MID)
    signed = (
        dkim.sign(
            unsigned,
            b"sel",
            b"example.com",
            pem,
            include_headers=[b"from", b"to", b"subject"],
            canonicalize=(b"relaxed", b"relaxed"),
        )
        + unsigned
    )
    spaced = signed.replace(b"\r\nSubject:", b"\r\nSubject :")
    assert spaced != signed
    with pytest.raises(dkim.MessageFormatError):  # (a signer or a verifier that parses a header)
        dkim.DKIM(spaced).verify(dnsfunc=lambda name, timeout=5: txt)
    fixed = straighten_headers(spaced)
    assert fixed == signed
    assert dkim.DKIM(fixed).verify(dnsfunc=lambda name, timeout=5: txt)


def test_a_message_that_is_straightened_is_logged_in_counts_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A message with the fault is not one a client writes: one INFO line says so, with the number
    of fields and the size of the message, and none of what the fields say."""
    import logging

    from pyexchangeserver.content.mime import straighten_headers

    raw = message(FROM, b"Bcc  : secret@remote.example", spelled("Subject", "Private", "\t"), TO)
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.content.mime"):
        assert straighten_headers(raw) != raw
        assert straighten_headers(message(FROM, TO)) is not None  # (nothing to say of this one)
    (record,) = caplog.records
    assert record.getMessage() == (
        f"2 header field(s) in the obsolete syntax written in the current one, in a message of "
        f"{len(raw)} bytes"
    )
    assert "secret" not in caplog.text and "Private" not in caplog.text


def test_a_message_of_megabytes_is_straightened_by_its_header_block_alone() -> None:
    """Nothing but the header block is read, and the body is copied once."""
    from pyexchangeserver.content.mime import straighten_headers

    body = b"x" * (3 << 20)
    clean = message(FROM, TO, body=body)
    assert straighten_headers(clean) is clean
    raw = message(FROM, b"Bcc : dan@remote.example", TO, body=body)
    new = straighten_headers(raw)
    assert len(new) == len(raw) - 1 and new.endswith(body)


def test_a_run_of_header_lines_beyond_what_the_limits_let_in_is_left_as_it_came() -> None:
    """The doors straighten before they check the header limits, so a message that is nothing
    but lines that look like header lines is not read to its end to be refused: past the longest
    header block the limits let in (256 KiB by default) the run is left to the limits, and costs
    next to nothing to read."""
    import tracemalloc

    from pyexchangeserver.content.headerguard import DEFAULT_MAX_HEADER_BYTES
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"Bcc : dan@remote.example\r\n" + b"X-Y: z\r\n" * 600_000  # 4.8 MiB, no blank line
    tracemalloc.start()
    try:
        new = straighten_headers(raw)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert new is raw
    assert peak < 1 << 18, "no state is kept for each line of the run"
    # ... and a block the limits let in is read, to the last byte of it
    lines = (DEFAULT_MAX_HEADER_BYTES - 40) // 8
    fits = b"Bcc : dan@remote.example\r\n" + b"X-Y: z\r\n" * lines + b"\r\nbody"
    assert straighten_headers(fits).startswith(b"Bcc: dan@remote.example\r\n")
    last = b"X-Y: z\r\n" * lines + b"Bcc : dan@remote.example\r\n\r\nbody"
    assert straighten_headers(last).endswith(b"Bcc: dan@remote.example\r\n\r\nbody")


# --- a property over random messages -----------------------------------------------------------

_NAMES = ["From", "To", "Cc", "Bcc", "Sender", "Reply-To", "Subject", "Date", "X-Foo", "Message-ID"]
_VALUES = ["alice@example.com", "Alice <a@example.com>", "", " ", "a b", "10:30"]
# (the other shapes of a header block, a line that is no header line, an mbox line, a lone CR for
# a line end, are written too: its property is in ``test_header_blocks.py``)
_ENDS = [b"\r\n", b"\r\n", b"\r\n", b"\n"]


def random_message(rng: random.Random) -> bytes:
    """A header block of fields in both syntaxes, folds, a blank line and a body that has
    obsolete-looking lines, with line ends of the kinds a receiver reads."""
    end = rng.choice(_ENDS)

    def eol() -> bytes:
        return end if rng.random() < 0.8 else rng.choice(_ENDS)

    out = b""
    for _ in range(rng.randrange(0, 9)):
        name = rng.choice(_NAMES)
        white = rng.choice(["", "", "", " ", "\t", "  ", " \t "])
        value = rng.choice(_VALUES)
        out += f"{name}{white}:{rng.choice(['', ' ', '  '])}{value}".encode() + eol()
        for _ in range(rng.choice([0, 0, 0, 1, 2])):
            out += rng.choice([b" ", b"\t"]) + b"folded" + eol()
    body = rng.randrange(0, 4)
    # (a body that follows the block right away begins with a line that ends it, and 2-28b writes
    # the blank line there: it is that item's, not this one's)
    if body or rng.random() < 0.9:
        out += eol()
    for line in range(body):
        out += rng.choice([b"line %d" % line, b"Bcc : body %d" % line, b"To\t: body"]) + eol()
    return out


def test_the_parser_reads_of_the_straightened_message_what_a_receiver_reads_of_the_original() -> (
    None
):
    """Over random messages: the parser reads, from the straightened message, the fields that an
    RFC 5322 receiver reads from the original, the same names with the same values in the same
    order; the straightened message ends where the original's header block did and has the same
    body; it is shorter by exactly the white space that went; and straightening it again changes
    nothing."""
    from pyexchangeserver.content.mime import straighten_headers

    rng = random.Random(2028)
    changed = 0
    for _ in range(3000):
        raw = random_message(rng)
        new = straighten_headers(raw)
        before = receiver_reads(raw)
        after = receiver_reads(new)
        # what the receiver reads is what it read: the same fields, and the block ends in the same
        # place of the same body
        assert after.fields == before.fields, raw
        assert new.endswith(raw[before.end :]), raw
        assert len(raw) - len(new) == before.white, raw
        assert after.white == 0 and straighten_headers(new) is new, raw
        # ... and now the parser reads them too
        assert [n.lower() for n, _ in parser_reads(new)] == [n.lower() for n, _ in after.fields]
        if new is not raw:
            changed += 1
    assert changed > 500, "the generator makes obsolete fields now and then"


# --------------------------------------------------------------------------- #
# The doors
# --------------------------------------------------------------------------- #

PEER = ("203.0.113.9", 4444)
#: Every door that sends a message from the client's MIME: SMTP submission on 587/465 and on port
#: 25 (authenticated), EAS SendMail, SmartReply and SmartForward, EWS CreateItem.
DOORS = [
    "msa",
    "smtp-25",
    "eas-sendmail",
    "eas-smartreply",
    "eas-smartforward",
    "ews-sendonly",
    "ews-sendandsave",
]
#: The doors that read the recipients from the message (SMTP's are the envelope's RCPT TO), and the
#: ones that file a Sent copy.
READS_RECIPIENTS = [name for name in DOORS if not name.startswith(("msa", "smtp"))]
FILES_A_COPY = [name for name in DOORS if name.startswith(("eas", "ews-sendandsave"))]
#: What a door answers a send it did not make, by door (EWS refuses a From the caller may not
#: assert where the others write their own).
SEND_AS_DENIED = "ErrorSendAsDenied"


class Door:
    """One way in: ``send`` hands the door a message and answers ``"ok"`` or what the door said."""

    def __init__(
        self,
        name: str,
        factory: sessionmaker[Session],
        send: Callable[[bytes], Awaitable[str]],
        ews: EwsClient | None = None,
        phone: EasClient | None = None,
    ) -> None:
        self.name = name
        self.factory = factory
        self.send = send
        #: The clients of an EWS door and of an EAS one, for what a test asks of the protocol
        #: besides the send.
        self.ews = ews
        self.phone = phone

    @property
    def refuses_a_forged_from(self) -> bool:
        return self.name.startswith("ews")


#: The database every world starts from, made once (two password hashes and a schema are most of
#: what a world costs) and copied: ALICE, who sends, and BOB, who is here, so that a copy is
#: delivered to him.
_TEMPLATE: list[Path] = []


@pytest.fixture(scope="module", autouse=True)
def world_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("template") / "world.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
    engine.dispose()  # (the last connection to close checkpoints the log into the file)
    log = path.with_name(path.name + "-wal")
    assert not log.exists() or log.stat().st_size == 0
    _TEMPLATE[:] = [path]
    return path


def new_world(path: Path) -> tuple[sessionmaker[Session], str]:
    """A database of its own that starts as the template does; its factory and URL."""
    path.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_TEMPLATE[0], path / "world.db")
    url = f"sqlite+pysqlite:///{path / 'world.db'}"
    return create_session_factory(create_db_engine(url)), url


def smtp_session(auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = PEER  # ty: ignore[invalid-assignment]
    session.host_name = "mx.sender.example"
    if auth is not None:
        session.auth_data = auth
    return session


def smtp_envelope(content: bytes, rcpts: tuple[str, ...] = (BOB, CAROL, DAN)) -> Envelope:
    """The envelope of a submission: a mail client lists every recipient, Bcc ones included, in
    RCPT TO."""
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = list(rcpts)
    envelope.content = content
    return envelope


SOURCE = (
    b"From: Sam <sam@remote.example>\r\nTo: Alice <alice@example.com>\r\n"
    b"Subject: Look\r\nMessage-ID: <source-1@remote.example>\r\n"
    b"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\n\r\nPictures.\r\n"
)


@asynccontextmanager
async def open_door(name: str, path: Path) -> AsyncIterator[Door]:
    """Door ``name`` over a world of its own made in ``path``."""
    factory, url = new_world(path)
    if name == "msa":
        msa = MsaHandler(factory)
        server = SMTP(msa)

        async def send_msa(raw: bytes) -> str:
            reply = await msa.handle_DATA(server, smtp_session(ALICE), smtp_envelope(raw))
            return "ok" if reply.startswith("250") else reply

        yield Door(name, factory, send_msa)
        return
    if name == "smtp-25":
        mx = InboundHandler(factory)

        async def send_mx(raw: bytes) -> str:
            reply = await mx.handle_DATA(None, smtp_session(ALICE), smtp_envelope(raw))
            return "ok" if reply.startswith("250") else reply

        yield Door(name, factory, send_mx)
        return
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    app = (
        build_eas_app(factory, read_factory=read_factory)
        if name.startswith("eas")
        else build_ews_app(factory, read_factory=read_factory)
    )
    http = TestClient(TestServer(app))
    await http.start_server()
    try:
        if name.startswith("eas"):
            send_eas, phone = eas_sender(name, factory, http)
            yield Door(name, factory, send_eas, phone=phone)
        else:
            ews = EwsClient(http, username=ALICE, password=PASSWORD)
            disposition = "SendOnly" if name == "ews-sendonly" else "SendAndSaveCopy"

            async def send_ews(raw: bytes) -> str:
                try:
                    (answer,) = await ews.create_item(disposition, mime=raw)
                except EwsClientError as exc:
                    return f"http {exc.status}"
                if answer.get("ResponseClass") == "Success":
                    return "ok"
                return response_code(answer)

            yield Door(name, factory, send_ews, ews)
    finally:
        await http.close()
        read_engine.dispose()


def response_code(answer: XmlElement) -> str:
    code = answer.find(f"{{{NS_M}}}ResponseCode")
    assert code is not None and code.text is not None
    return code.text


def eas_sender(
    name: str, factory: sessionmaker[Session], http: TestClient
) -> tuple[Callable[[bytes], Awaitable[str]], EasClient]:
    """EAS SendMail, or SmartReply / SmartForward of a message that is in Alice's inbox; and the
    client it sends with."""
    phone = EasClient(http, username=ALICE, password=PASSWORD, device_id="phone-1")
    ids = itertools.count(1)
    source_mid = 0
    if name != "eas-sendmail":
        with session_scope(factory) as session:
            mailbox = session.execute(
                select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
            ).scalar_one()
            source_mid = deliver(session, mailbox, SOURCE).mid

    async def send(raw: bytes) -> str:
        client_id = f"c-{next(ids)}"
        try:
            if name == "eas-sendmail":
                answered = await phone.send_mail(raw, client_id=client_id, save_to_sent=True)
            else:
                tag = "SmartReply" if name == "eas-smartreply" else "SmartForward"
                request = WbxmlElement("ComposeMail", tag)
                request.add(WbxmlElement("ComposeMail", "ClientId", text=client_id))
                request.add(WbxmlElement("ComposeMail", "Source")).add(
                    WbxmlElement("ComposeMail", "ItemId", text=str(source_mid))
                )
                request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
                request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
                answered = await phone.send(tag, request)
        except EasClientError as exc:
            return f"http {exc.status}"
        if answered is None:
            return "ok"
        status = answered.find("Status")
        return f"Status {status.text if status is not None else '?'}"

    return send, phone


# --- what a door did ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """What a send left: the remote recipients it queued with the message queued for them (the wire
    message), the copy Bob's inbox got, and the Sent copy with the Bcc rows it keeps."""

    queued: tuple[str, ...]
    wire: bytes
    bob: bytes
    sent: bytes
    blind: tuple[str, ...]


def items_in(session: Session, address: str, role: SpecialFolder) -> list[Item]:
    mailbox = session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=address))
    ).scalar_one()
    folder = folder_by_role(session, mailbox.id, role)
    assert folder is not None
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


def seen(factory: sessionmaker[Session]) -> Seen:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        sent = items_in(session, ALICE, SpecialFolder.SENT)
        return Seen(
            queued=tuple(sorted(a for row in rows for a in json.loads(row.envelope_to))),
            wire=b"".join(bytes(row.mime_blob or b"") for row in rows),
            bob=b"".join(
                bytes(item.mime_blob or b"") for item in items_in(session, BOB, SpecialFolder.INBOX)
            ),
            sent=b"".join(bytes(item.mime_blob or b"") for item in sent),
            blind=tuple(
                sorted(
                    row.email_address or ""
                    for item in sent
                    for row in item.recipients
                    if row.recipient_type == RecipientType.BCC
                )
            ),
        )


_STAMPS = re.compile(rb"(?m)^(Date|Message-ID):[^\r\n]*")


def unstamped(got: Seen) -> Seen:
    """``got`` with the Date and Message-ID the server made up taken out: they are the clock's and
    a random number's."""

    def blank(raw: bytes) -> bytes:
        return _STAMPS.sub(rb"\1: stamped", raw)

    return Seen(got.queued, blank(got.wire), blank(got.bob), blank(got.sent), got.blind)


def block_of(raw: bytes) -> bytes:
    """The header block of ``raw`` as a receiver reads it."""
    return raw[: receiver_reads(raw).end]


def names_of(raw: bytes) -> list[str]:
    return [name.lower() for name, _ in receiver_reads(raw).fields]


def values_of(raw: bytes, name: str) -> list[str]:
    return [value for field, value in receiver_reads(raw).fields if field.lower() == name.lower()]


CLIENT_FIELDS = ("from", "sender", "to", "cc", "bcc", "reply-to", "subject")


def client_view(raw: bytes) -> tuple[tuple[tuple[str, str], ...], bytes]:
    """What a client shows of ``raw``: the fields of the people and the subject, and the body.
    (The other fields are the composer's: a draft that does not say what its rows say is composed
    again, and has a Content-Type and a MIME-Version of its own.)"""
    shown = tuple(
        (name.lower(), value)
        for name, value in receiver_reads(raw).fields
        if name.lower() in CLIENT_FIELDS
    )
    return shown, body_of(raw)


def body_of(raw: bytes) -> bytes:
    """What follows the header block of ``raw`` and its blank line."""
    return raw[receiver_reads(raw).end :].lstrip(b"\r\n")


@dataclass(frozen=True)
class Obsolete:
    """A field written in the obsolete syntax in a case; ``current`` is the same field as every
    receiver and the parser alike read it."""

    name: str
    value: str
    white: str

    def obsolete(self) -> bytes:
        return spelled(self.name, self.value, self.white)

    def current(self) -> bytes:
        return spelled(self.name, self.value, "")


type Line = bytes | Obsolete


@dataclass(frozen=True)
class Case:
    """A message of lines, some of them in the obsolete syntax."""

    id: str
    lines: tuple[Line, ...]
    body: bytes = BODY
    #: whether a forged From is in it, which EWS refuses where the others write their own
    forged_from: bool = False

    def written(self, *, obsolete: bool, eol: bytes = CRLF) -> bytes:
        return message(
            *(
                (line.obsolete() if obsolete else line.current())
                if isinstance(line, Obsolete)
                else line
                for line in self.lines
            ),
            body=self.body,
            eol=eol,
        )


MULTIPART = (
    b"--B\r\nContent-Type: text/plain\r\n\r\nthe text\r\n"
    b'--B\r\nContent-Type: text/plain; name="a.txt"\r\n'
    b'Content-Disposition: attachment; filename="a.txt"\r\n\r\nthe file\r\n--B--\r\n'
)
CASES = [
    Case(
        "a Bcc, a space, behind the stamps",
        (FROM, TO, CC, DATE, MID, Obsolete("Bcc", f"Dan <{DAN}>", " "), SUBJECT),
    ),
    Case(
        "a Bcc, a tab, first",
        (Obsolete("Bcc", f"Dan <{DAN}>", "\t"), FROM, TO, CC, SUBJECT, DATE, MID),
    ),
    Case(
        "a Bcc, several, in a block with no stamps",
        (FROM, TO, CC, Obsolete("Bcc", f"Dan <{DAN}>", "  \t "), SUBJECT),
    ),
    Case(
        "a Bcc in the current syntax behind a Subject in the obsolete",
        (
            FROM,
            TO,
            CC,
            Obsolete("Subject", "Hello", " "),
            b"Bcc: Dan <dan@remote.example>",
            DATE,
            MID,
        ),
    ),
    Case(
        "a From that is not Alice's, a space, behind hers",
        (FROM, TO, CC, DATE, MID, Obsolete("From", f"CEO <{CEO}>", " "), SUBJECT),
        forged_from=True,
    ),
    Case(
        "a From that is not Alice's, a tab, before hers",
        (Obsolete("From", f"CEO <{CEO}>", "\t"), FROM, TO, CC, SUBJECT, DATE, MID),
        forged_from=True,
    ),
    Case(
        "the only From, Alice's, a space",
        (Obsolete("From", f"Alice <{ALICE}>", " "), TO, CC, SUBJECT, DATE, MID),
    ),
    Case(
        "the only To, a space",
        (FROM, Obsolete("To", f"Bob <{BOB}>", " "), CC, SUBJECT, DATE, MID),
    ),
    Case(
        "a Cc, a tab",
        (FROM, TO, Obsolete("Cc", f"Carol <{CAROL}>", "\t"), SUBJECT, DATE, MID),
    ),
    Case(
        "a Sender that is not Alice's, several",
        (FROM, Obsolete("Sender", f"CEO <{CEO}>", "  "), TO, CC, SUBJECT, DATE, MID),
    ),
    Case(
        "a Reply-To, a space, last",
        (FROM, TO, CC, SUBJECT, DATE, MID, Obsolete("Reply-To", "Alice <reply@example.com>", " ")),
    ),
    Case(
        "a Subject, a space, first",
        (Obsolete("Subject", "Hello", " "), FROM, TO, CC, DATE, MID),
    ),
    Case(
        "all seven, spelled three ways, around the stamps",
        (
            Obsolete("From", f"Alice <{ALICE}>", " "),
            Obsolete("To", f"Bob <{BOB}>", "\t"),
            Obsolete("Cc", f"Carol <{CAROL}>", "  "),
            DATE,
            Obsolete("Bcc", f"Dan <{DAN}>", " \t"),
            Obsolete("Sender", f"CEO <{CEO}>", " "),
            MID,
            Obsolete("Reply-To", "Alice <reply@example.com>", "\t "),
            Obsolete("Subject", "Hello", " "),
        ),
    ),
    Case(
        "the structure of the message behind the line",
        (
            FROM,
            TO,
            CC,
            Obsolete("Subject", "Hello", " "),
            DATE,
            MID,
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/mixed; boundary="B"',
        ),
        body=MULTIPART,
    ),
]


def assert_one_header_block(raw: bytes, where: str) -> None:
    """``raw`` has no field in the obsolete syntax, and the parser and a receiver read the same
    fields from its header block."""
    assert receiver_reads(raw).white == 0, where
    assert one_header_block(raw), where


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
@pytest.mark.parametrize("name", DOORS)
async def test_a_message_with_a_field_in_the_obsolete_syntax_is_sent_as_it_is_in_the_current(
    name: str, case: Case, tmp_path: Path
) -> None:
    """At every door, a message with fields in the obsolete syntax is sent exactly as the same
    message in the current syntax: the same answer, the same recipients queued, the same message
    queued, delivered to Bob and filed as the Sent copy, with the same Bcc rows on it. (A
    message is sent as a receiver reads it, which is the current syntax's reading.)"""
    results = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door(name, tmp_path / label) as door:
            answer = await door.send(case.written(obsolete=obsolete))
            results[label] = (answer, unstamped(seen(door.factory)))
    assert results["obsolete"] == results["current"]
    answer, got = results["obsolete"]
    refused = case.forged_from and name.startswith("ews")
    assert answer == (SEND_AS_DENIED if refused else "ok")
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("the Sent copy", got.sent),
    ):
        if copy:
            assert_one_header_block(copy, label)
    assert refused == (not got.wire and not got.bob)


#: The ways a field in the obsolete syntax stands in a message: how its white space is written,
#: whether it is the first line of the block or the last, and whether the client wrote the Date and
#: the Message-ID (so that the server has a stamp to add, or not).
STANDINGS = list(itertools.product(SPELLINGS, ("first", "last"), (True, False)))
FIELD_ORDER = ("From", "To", "Cc", "Bcc", "Sender", "Reply-To", "Subject")


def one_field_message(field: str, standing: tuple[str, str, bool], *, obsolete: bool) -> bytes:
    """A complete message with every field of the item in it, ``field`` the one that may be written
    in the obsolete syntax, as the first line of the block or the last, with or without a Date and a
    Message-ID of the client's."""
    spelling, where, stamped = standing
    white = SPELLINGS[spelling] if obsolete else ""
    mine = spelled(field, FIELDS[field], white)
    others = [spelled(name, FIELDS[name], "") for name in FIELD_ORDER if name != field]
    stamps = [DATE, MID] if stamped else []
    lines = [mine, *others, *stamps] if where == "first" else [*others, *stamps, mine]
    return message(*lines)


@pytest.mark.parametrize("field", FIELD_ORDER)
@pytest.mark.parametrize("name", DOORS)
async def test_each_field_in_the_obsolete_syntax_is_sent_as_in_the_current_at_every_door(
    name: str, field: str, tmp_path: Path
) -> None:
    """Each of Bcc, From, To, Cc, Sender, Reply-To and Subject, at every door: the one field of a
    complete message written with a space, a tab or several before its colon (the three spellings,
    first or last of the block, with the client's Date and Message-ID or without, turned around the
    doors and the fields so that each door meets each field once) is sent exactly as the same
    message in the current syntax is sent: the same answer, the same recipients queued, the same
    messages wired, delivered to Bob and filed, in one header block that a receiver and the parser
    read alike, with no Bcc on the wire."""
    turn = DOORS.index(name) * len(FIELD_ORDER) + FIELD_ORDER.index(field)
    standing = STANDINGS[turn % len(STANDINGS)]
    results = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door(name, tmp_path / label) as door:
            answer = await door.send(one_field_message(field, standing, obsolete=obsolete))
            results[label] = (answer, unstamped(seen(door.factory)))
    assert results["obsolete"] == results["current"], standing
    answer, got = results["obsolete"]
    assert answer == "ok", standing
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("the Sent copy", got.sent),
    ):
        if copy:
            assert_one_header_block(copy, f"{label}, {standing}")
    assert DAN in got.queued, standing
    assert "bcc" not in names_of(got.wire), standing


@pytest.mark.parametrize("eol", [b"\n", b"\r"], ids=["bare LF", "lone CR"])
@pytest.mark.parametrize("name", ["msa", "eas-sendmail", "ews-sendandsave"])
async def test_the_line_ends_of_the_message_do_not_matter_to_the_rule(
    name: str, eol: bytes, tmp_path: Path
) -> None:
    """A client that ends its lines with an LF (or, to the parser, a lone CR) is read as it reads
    them: the line ends of the sent message are the CRLF of the wire, and the Bcc is a Bcc."""
    case = CASES[0]
    results = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door(name, tmp_path / label) as door:
            answer = await door.send(case.written(obsolete=obsolete, eol=eol))
            results[label] = (answer, unstamped(seen(door.factory)))
    assert results["obsolete"] == results["current"]
    answer, got = results["obsolete"]
    assert answer == "ok" and DAN in got.queued
    assert_one_header_block(got.wire, "the wire message")
    assert "bcc" not in names_of(got.wire)


@pytest.mark.parametrize("white", list(SPELLINGS.values()), ids=list(SPELLINGS))
@pytest.mark.parametrize("name", DOORS)
async def test_a_blind_copy_in_the_obsolete_syntax_is_enveloped_stripped_and_kept_on_the_copy(
    name: str, white: str, tmp_path: Path
) -> None:
    """The disclosure: ``Bcc : x`` was neither enveloped nor stripped, so it went to everyone as a
    header of the message (and, of the doors that read the recipients from the message, never to
    the blind recipient)."""
    raw = message(FROM, TO, CC, DATE, MID, spelled("Bcc", f"Dan <{DAN}>", white), SUBJECT)
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    assert DAN in got.queued and CAROL in got.queued, "Dan is sent to"
    assert got.bob, "Bob has his copy"
    # (the Sent copy of an EWS CreateItem keeps the client's Bcc header, as it always did)
    copies = [("the wire message", got.wire), ("Bob's copy", got.bob)]
    if name != "ews-sendandsave":
        copies.append(("the Sent copy", got.sent))
    for label, copy in copies:
        if copy:
            assert "bcc" not in names_of(copy), label
            assert DAN not in block_of(copy).decode(), label
    if name in FILES_A_COPY and not name.startswith("ews"):
        assert got.blind == (DAN,), "the Sent copy keeps its blind recipient as a row"
    if name == "ews-sendandsave":
        # (the Sent copy of a CreateItem keeps the client's Bcc header, as it always did)
        assert values_of(got.sent, "Bcc") == [f"Dan <{DAN}>"] and got.blind == (DAN,)


@pytest.mark.parametrize("name", DOORS)
async def test_a_from_in_the_obsolete_syntax_is_the_gates_to_judge(
    name: str, tmp_path: Path
) -> None:
    """The identity gate read one From and the recipient's client showed another: ``From : x`` was
    dropped by the parser for a unix-from line, so the gate passed Alice's From and the wire
    carried both. Now the gate sees two Froms and writes the caller's (EWS refuses)."""
    raw = message(FROM, TO, CC, DATE, MID, spelled("From", f"CEO <{CEO}>", " "), SUBJECT)
    async with open_door(name, tmp_path) as door:
        answer = await door.send(raw)
        got = seen(door.factory)
    if door.refuses_a_forged_from:
        assert answer == SEND_AS_DENIED and not got.wire and not got.bob
        return
    assert answer == "ok"
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("the Sent copy", got.sent),
    ):
        if copy:
            assert values_of(copy, "From") == [ALICE], label
            assert CEO not in copy.decode(), label


ALIAS = "alice.at.example@example.example"


@pytest.mark.parametrize("name", DOORS)
async def test_an_alias_the_caller_owns_is_the_from_it_was_written_as_in_either_syntax(
    name: str, tmp_path: Path
) -> None:
    """A From the caller owns passes untouched, display name included, and the envelope
    sender follows it (so that SPF and DKIM align with the alias's domain). Written ``From : x``
    it was no From to the gate, which stamped the primary address beside it, and the wire carried
    both."""
    from pyexchangeserver.store import User, UserAddress

    named = f"Alice at Example <{ALIAS}>"
    raw = message(spelled("From", named, "\t"), TO, CC, SUBJECT, DATE, MID)
    async with open_door(name, tmp_path) as door:
        with session_scope(door.factory) as session:
            alice = session.execute(select(User).where(User.primary_address == ALICE)).scalar_one()
            session.add(UserAddress(user_id=alice.id, address=ALIAS))
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
        with session_scope(door.factory) as session:
            (row,) = session.scalars(select(OutboundMessage)).all()
            envelope_from = row.envelope_from
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert values_of(copy, "From") == [named], label
    assert envelope_from == ALIAS


@pytest.mark.parametrize("name", DOORS)
async def test_a_sender_in_the_obsolete_syntax_that_is_not_the_callers_is_dropped(
    name: str, tmp_path: Path
) -> None:
    raw = message(FROM, TO, CC, DATE, MID, spelled("Sender", f"CEO <{CEO}>", "\t"), SUBJECT)
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("the Sent copy", got.sent),
    ):
        if copy:
            assert "sender" not in names_of(copy) and CEO not in copy.decode(), label


@pytest.mark.parametrize("name", DOORS)
async def test_the_fields_behind_the_line_are_not_stamped_again_or_turned_into_text(
    name: str, tmp_path: Path
) -> None:
    """The client's Date and Message-ID, written behind the line, are the message's: the server
    added a second pair ahead of the line (which then, with what follows it, was the text of the
    message)."""
    raw = message(FROM, TO, CC, spelled("Bcc", DAN, " "), DATE, MID, SUBJECT)
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert values_of(copy, "Message-ID") == ["<client-1@example.com>"], label
        assert values_of(copy, "Date") == ["Mon, 26 Oct 2026 10:00:00 +0000"], label
        assert values_of(copy, "Subject") == ["Hello"], label
        assert body_of(copy) == BODY, label


@pytest.mark.parametrize("name", DOORS)
async def test_a_stamp_is_written_in_the_header_block_and_not_ahead_of_the_line(
    name: str, tmp_path: Path
) -> None:
    """With no Date and Message-ID of the client's, the stamps are fields: they were written ahead
    of the line, with a blank line after them."""
    raw = message(FROM, TO, CC, spelled("Subject", "Hello", " "), spelled("Bcc", DAN, "\t"))
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert len(values_of(copy, "Date")) == 1 and len(values_of(copy, "Message-ID")) == 1, label
        assert values_of(copy, "Subject") == ["Hello"], label
        assert body_of(copy) == BODY, label


@pytest.mark.parametrize("name", DOORS)
async def test_a_multipart_whose_content_type_is_behind_the_line_is_still_a_multipart(
    name: str, tmp_path: Path
) -> None:
    case = next(case for case in CASES if case.id.startswith("the structure"))
    async with open_door(name, tmp_path) as door:
        assert await door.send(case.written(obsolete=True)) == "ok"
        got = seen(door.factory)
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert values_of(copy, "Content-Type") == ['multipart/mixed; boundary="B"'], label
        assert body_of(copy).startswith(b"--B"), label
        parsed = parse_message(copy)
        assert [attachment.name for attachment in parsed.attachments] == ["a.txt"], label


@pytest.mark.parametrize("name", FILES_A_COPY)
async def test_the_sent_copy_is_the_wire_message(name: str, tmp_path: Path) -> None:
    """(An EWS CreateItem keeps the client's Bcc header on its copy, as it always did.)"""
    raw = message(FROM, TO, CC, spelled("Bcc", DAN, " "), SUBJECT)
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    if name == "ews-sendandsave":
        assert re.sub(rb"Bcc: [^\r]*\r\n", b"", got.sent) == got.wire
    else:
        assert got.sent == got.wire == got.bob


# --------------------------------------------------------------------------- #
# A field with nothing in it
# --------------------------------------------------------------------------- #

NEW_DATE = "Tue, 27 Oct 2026 11:00:00 +0000"


def head_of(*lines: bytes) -> object:
    return parse_bytes(header_section(message(*lines)), SMTP_POLICY)


@pytest.mark.parametrize(
    ("line", "says"),
    [
        (b"Date:", False),
        (b"Date:   ", False),
        (b"Date:\t", False),
        (b"Date:\r\n  ", False),
        (b"Date:\r\n \r\n \t", False),
        (b"Date: Mon, 26 Oct 2026 10:00:00 +0000", True),
        (b"Date: (comment)", True),
        (b"Date: not a date", True),
        (b"Date:\r\n Mon, 26 Oct 2026 10:00:00 +0000", True),
    ],
)
def test_a_field_says_something_or_it_does_not(line: bytes, says: bool) -> None:
    """The one definition: a field with nothing in it is an empty one, one of white space only (a
    fold of it among them). A value that is no date is something, and the client's."""
    from pyexchangeserver.content.headeredit import blank_names, has_content

    head = head_of(FROM, line)
    assert has_content(head, "Date") is says
    assert blank_names(head, ["Date", "date"]) == ([] if says else ["date"])
    assert has_content(head, "Subject") is False and blank_names(head, ["Subject"]) == []


def test_a_message_id_that_reads_as_nothing_has_no_content() -> None:
    from pyexchangeserver.content.headeredit import has_content

    for line in (b"Message-ID:", b"Message-ID:  ", b"Message-ID: =?utf-8?q??="):
        assert not has_content(head_of(FROM, line), "Message-ID"), line
    assert has_content(head_of(FROM, b"Message-ID: <a@b>"), "message-id")


@pytest.mark.parametrize("blank", [b"Date:", b"DATE:   ", b"date:\r\n \t", b"Date:\r\n  "])
def test_a_field_that_is_added_replaces_the_fields_of_its_name_with_nothing_in_them(
    blank: bytes,
) -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    raw = message(FROM, blank, TO, MID)
    assert edit_headers(raw, add=[("Date", NEW_DATE)]) == message(
        FROM, TO, MID, f"Date: {NEW_DATE}".encode()
    )
    # (two of them, and with the removal of the name that the web asks for besides)
    twice = message(FROM, blank, MID, b"Date:", TO)
    assert edit_headers(twice, remove=["Message-ID"], add=[("Date", NEW_DATE)]) == message(
        FROM, TO, f"Date: {NEW_DATE}".encode()
    )


def test_a_field_with_something_in_it_still_stops_a_second_one() -> None:
    """Only a field with nothing in it is replaced: a Date that says something is refused as it
    always was, as is one that comes with a Date that says nothing."""
    from pyexchangeserver.content.headeredit import edit_headers

    for raw in (message(FROM, DATE), message(FROM, b"Date:", DATE), message(FROM, DATE, b"Date:")):
        with pytest.raises(ValueError, match="at most 1 Date headers"):
            edit_headers(raw, add=[("Date", NEW_DATE)])


def test_the_edit_that_walks_the_message_whole_replaces_them_too() -> None:
    """A header block with a line the parser reads as no field (a unix-from line) is edited the
    whole-message way, which replaces a field with nothing in it as the other way does."""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = b"From alice@example.com Mon Oct 26 10:00:00 2026\r\n" + message(FROM, b"Date:", TO)
    new = edit_headers(raw, add=[("Date", NEW_DATE)])
    assert values_of(new, "Date") == [NEW_DATE] and values_of(new, "To") == [
        "Bob <bob@example.com>"
    ]
    with pytest.raises(ValueError, match="at most 1 Date headers"):
        edit_headers(b"From alice@example.com Mon\r\n" + message(FROM, DATE), add=[("Date", "x")])


def test_a_message_with_nothing_to_replace_is_edited_as_it_was() -> None:
    from pyexchangeserver.content.headeredit import edit_headers

    raw = message(FROM, TO, MID)
    assert edit_headers(raw, add=[("Date", NEW_DATE)]) == message(
        FROM, TO, MID, f"Date: {NEW_DATE}".encode()
    )
    assert edit_headers(raw) is raw


_STAMPED = (FROM, TO, CC, SUBJECT, DATE, MID)


def with_line(replaced: bytes, line: bytes) -> tuple[bytes, ...]:
    """The lines of a complete message with the one that starts ``replaced`` made ``line``."""
    return tuple(line if candidate.startswith(replaced) else candidate for candidate in _STAMPED)


BLANKS = {
    "an empty Date": with_line(b"Date", b"Date:"),
    "a Date of white space": with_line(b"Date", b"Date: \t "),
    "an empty Date folded onto a line of white space": with_line(b"Date", b"Date:\r\n  "),
    "an empty Message-ID": with_line(b"Message-ID", b"Message-ID:"),
    "a Message-ID of white space": with_line(b"Message-ID", b"Message-ID:   "),
    "a Message-ID that reads as nothing": with_line(b"Message-ID", b"Message-ID: =?utf-8?q??="),
    "an empty Date and Message-ID": (FROM, TO, CC, SUBJECT, b"Date:", b"Message-ID:"),
    "an empty From": with_line(b"From", b"From:"),
    "an empty To": with_line(b"To", b"To:"),
    "an empty Cc": with_line(b"Cc", b"Cc:"),
    "an empty Bcc": (*_STAMPED, b"Bcc:"),
    "an empty Sender": (*_STAMPED, b"Sender:"),
    "an empty Reply-To": (*_STAMPED, b"Reply-To:"),
    "an empty In-Reply-To": (*_STAMPED, b"In-Reply-To:"),
}
_MESSAGE_ID = re.compile(r"<[^<>@\s]+@[^<>@\s]+>")


def assert_stamped_once(
    raw: bytes, label: str, *, keeps_date: bool = True, keeps_id: bool = True
) -> None:
    """One Date and one Message-ID, each with something in it: the client's own where it had one."""
    dates, ids = values_of(raw, "Date"), values_of(raw, "Message-ID")
    assert len(dates) == 1 and len(ids) == 1, label
    assert dates[0] and parsedate_to_datetime(dates[0]) is not None, label
    assert _MESSAGE_ID.fullmatch(ids[0]), label
    if keeps_date:
        assert dates == ["Mon, 26 Oct 2026 10:00:00 +0000"], label
    if keeps_id:
        assert ids == ["<client-1@example.com>"], label


@pytest.mark.parametrize("case", list(BLANKS))
@pytest.mark.parametrize("name", DOORS)
async def test_a_field_with_nothing_in_it_is_absent_for_the_send_and_is_never_a_500(
    name: str, case: str, tmp_path: Path
) -> None:
    """The stamp raised ``ValueError`` ("at most 1 Date headers") for an empty Date or Message-ID,
    an HTTP 500 at every door. A field with nothing in it is no field: the send stamps one, as
    it does for an absent one, and the other fields a send reads that have nothing in them are as
    absent as they are for the reader."""
    raw = message(*BLANKS[case])
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    # (the recipients of a door that reads them from the message: a Cc with nothing in it names
    # nobody, and Carol is named in it alone; a To with nothing in it, and so is Bob)
    reads = name in READS_RECIPIENTS
    assert (CAROL in got.queued) == (not (reads and case == "an empty Cc"))
    copies = [("the wire message", got.wire), ("Bob's copy", got.bob), ("the Sent copy", got.sent)]
    for label, copy in copies:
        if not copy or (label == "Bob's copy" and reads and case == "an empty To"):
            continue
        assert_stamped_once(
            copy,
            f"{case}: {label}",
            keeps_date="Date" not in case,
            keeps_id="Message-ID" not in case,
        )
        if case == "an empty From":
            assert values_of(copy, "From") == [ALICE], label
        # (an EWS CreateItem keeps the client's Bcc header on its Sent copy)
        if case == "an empty Bcc" and not (label == "the Sent copy" and name.startswith("ews")):
            assert "bcc" not in names_of(copy), label
        if case == "an empty Sender":
            assert "sender" not in names_of(copy), label
        assert body_of(copy) == BODY, label


@pytest.mark.parametrize("name", DOORS)
async def test_a_value_that_says_something_is_the_clients_even_when_it_is_no_date(
    name: str, tmp_path: Path
) -> None:
    """Only a field that reads as nothing is absent. A Date that is no date, a Message-ID that is
    no id, is the client's text: it is sent as it was written, and not stamped over."""
    raw = message(FROM, TO, CC, SUBJECT, b"Date: not a date", b"Message-ID: not-an-id")
    async with open_door(name, tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert values_of(copy, "Date") == ["not a date"], label
        assert values_of(copy, "Message-ID") == ["not-an-id"], label


async def test_a_smartreply_whose_in_reply_to_has_nothing_in_it_is_threaded(tmp_path: Path) -> None:
    """The client's MIME that carries neither In-Reply-To nor References is threaded to the message
    it answers; an In-Reply-To with nothing in it is no In-Reply-To (the stamp raised, and the
    reply went unthreaded)."""
    raw = message(*BLANKS["an empty In-Reply-To"])
    async with open_door("eas-smartreply", tmp_path) as door:
        assert await door.send(raw) == "ok"
        got = seen(door.factory)
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert values_of(copy, "In-Reply-To") == ["<source-1@remote.example>"], label
        assert values_of(copy, "References") == ["<source-1@remote.example>"], label


def beside(address: str) -> str:
    return f"<t:From><t:Mailbox><t:EmailAddress>{address}</t:EmailAddress></t:Mailbox></t:From>"


@pytest.mark.parametrize("from_line", [b"From:", b"From: <>", b"From: undisclosed-recipients:;"])
async def test_a_from_that_names_nobody_beside_a_from_element_is_replaced(
    from_line: bytes, tmp_path: Path
) -> None:
    """EWS CreateItem puts the t:From beside a MIME that names no From of its own; a From field
    that names nobody was one it could not add a second to (a 500)."""
    raw = message(from_line, TO, CC, SUBJECT, DATE, MID)
    async with open_door("ews-sendandsave", tmp_path) as door:
        assert door.ews is not None
        body = (
            '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:Message>'
            f"<t:MimeContent>{base64.b64encode(raw).decode('ascii')}</t:MimeContent>"
            f"{beside(ALICE)}</t:Message></m:Items></m:CreateItem>"
        )
        (answer,) = (await door.ews.call(body)).findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage"
        )
        assert answer.get("ResponseClass") == "Success", response_code(answer)
        got = seen(door.factory)
    assert values_of(got.wire, "From") == [ALICE] and values_of(got.sent, "From") == [ALICE]


# --------------------------------------------------------------------------- #
# The doors that are none, and the send of a message that is stored
# --------------------------------------------------------------------------- #

NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"


def stored_draft(factory: sessionmaker[Session], raw: bytes) -> str:
    """Alice's draft of exactly ``raw``, stored as a message is that did not come through a door
    that straightens it (a message stored before, or by a path that never read it): the ItemId."""
    with session_scope(factory) as session:
        mailbox = session.execute(
            select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
        ).scalar_one()
        draft = deliver(session, mailbox, raw, folder_role=SpecialFolder.DRAFTS)
        return encode_item_id(mailbox.id, draft.mid)


def answered_with(answers: list[XmlElement]) -> str:
    (answer,) = answers
    return "ok" if answer.get("ResponseClass") == "Success" else response_code(answer)


def case_named(start: str) -> Case:
    return next(case for case in CASES if case.id.startswith(start))


STORED = [
    case_named("a Bcc, a space, behind"),
    case_named("a Bcc, several"),
    case_named("a From that is not Alice's, a space"),
    case_named("the structure"),
]


@pytest.mark.parametrize("save_copy", [False, True], ids=["SendItem", "SendItem, a copy kept"])
@pytest.mark.parametrize("case", STORED, ids=lambda c: c.id)
async def test_ews_senditem_of_a_stored_draft_with_a_field_in_the_obsolete_syntax(
    case: Case, save_copy: bool, tmp_path: Path
) -> None:
    """A draft stored with the line (the doors straighten what they store; this one got in some
    other way) is sent as the same draft in the current syntax is: the identity gate that every
    send goes through reads it as the recipients' clients do. (The two drafts are not the same
    rows: the parser read the one without its Bcc and its Subject, and a draft that does not say
    what its rows say is composed again, with fields of its own; what a client reads of the
    message that is sent is the same.)"""
    results = {}
    left = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door("ews-sendonly", tmp_path / label) as door:
            assert door.ews is not None
            item_id = stored_draft(door.factory, case.written(obsolete=obsolete))
            answer = answered_with(await door.ews.send_item(item_id, save_to_sent=save_copy))
            left[label] = got = seen(door.factory)
            results[label] = (answer, got.queued, client_view(got.wire), client_view(got.bob))
    assert results["obsolete"] == results["current"]
    answer = results["obsolete"][0]
    got = left["obsolete"]
    if case.forged_from:
        assert answer == SEND_AS_DENIED and not got.wire and not got.bob
        return
    assert answer == "ok"
    for label, copy in (("the wire message", got.wire), ("Bob's copy", got.bob)):
        assert_one_header_block(copy, label)
        assert "bcc" not in names_of(copy), label
    if "Bcc" in case.id:
        assert DAN in got.queued


async def test_ews_updateitem_has_no_mimecontent_to_write(tmp_path: Path) -> None:
    """UpdateItem is no door for a message's bytes: ``item:MimeContent`` is read-only
    ([MS-OXWSCORE] 2.2.4.24), so a MIME with a field in the obsolete syntax cannot be written
    through it."""
    mime = base64.b64encode(message(FROM, TO, spelled("Bcc", DAN, " "), SUBJECT)).decode("ascii")
    async with open_door("ews-sendonly", tmp_path) as door:
        assert door.ews is not None
        item_id = stored_draft(door.factory, message(FROM, TO, SUBJECT, DATE, MID))
        answer = answered_with(await door.ews.update_item(item_id, {"item:MimeContent": mime}))
        assert answer == "ErrorInvalidPropertySet"
        assert not seen(door.factory).wire


async def test_ews_updateitem_that_sends_a_stored_draft_sends_it_as_a_receiver_reads_it(
    tmp_path: Path,
) -> None:
    """An UpdateItem with a sending disposition sends the stored draft through the same send as
    SendItem."""
    raw = CASES[0].written(obsolete=True)
    async with open_door("ews-sendonly", tmp_path) as door:
        assert door.ews is not None
        item_id = stored_draft(door.factory, raw)
        (found,) = await door.ews.get_item(item_id, shape="IdOnly")
        identified = found.find(f".//{{{NS_T}}}ItemId")
        assert identified is not None
        body = (
            '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SendOnly">'
            "<m:ItemChanges><t:ItemChange>"
            f'<t:ItemId Id="{identified.get("Id")}" ChangeKey="{identified.get("ChangeKey")}"/>'
            '<t:Updates><t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
            "<t:Message><t:IsRead>false</t:IsRead></t:Message></t:SetItemField></t:Updates>"
            "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
        )
        answers = (await door.ews.call(body)).findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage"
        )
        assert answered_with(answers) == "ok"
        got = seen(door.factory)
    assert DAN in got.queued and "bcc" not in names_of(got.wire)
    assert_one_header_block(got.wire, "the wire message")


def test_every_identity_gate_reads_a_stored_message_as_the_clients_do() -> None:
    """The gate that EAS, SMTP and the web share writes the caller's From over a From in the
    obsolete syntax, as it does over the same From in the current."""
    from pyexchangeserver.sendidentity import CallerIdentity, gate_send_identity

    identity = CallerIdentity(
        user_id=1, primary_address=ALICE, owned=frozenset({ALICE}), on_behalf=()
    )
    obsolete = message(FROM, TO, DATE, MID, spelled("From", f"CEO <{CEO}>", "\t"), SUBJECT)
    current = obsolete.replace(b"From\t:", b"From:")
    gated = gate_send_identity(identity, obsolete)
    assert gated == gate_send_identity(identity, current)
    assert values_of(gated, "From") == [ALICE] and CEO not in gated.decode()


@pytest.mark.parametrize("html", [False, True], ids=["a text draft", "an HTML draft"])
@pytest.mark.parametrize("blank", [b"Date:", b"Date:   ", b"Date:\r\n  "])
def test_the_web_stamps_a_draft_whose_date_has_nothing_in_it(html: bool, blank: bytes) -> None:
    """A draft that another client saved (a MimeContent with an empty Date: CreateItem leaves a
    draft as the client wrote it) and the page sends as it is stored: the web writes the Date with
    the compose Message-ID, as it does for a draft that has none. The HTML way (a plain-text part
    is added, so the tree is written) set the Date on the tree, where a Date that is there stopped
    it."""
    from pyexchangeserver.web.apps.mail.drafts import finalize_for_send

    kind = b"Content-Type: text/html; charset=utf-8" if html else b"Content-Type: text/plain"
    raw = message(FROM, TO, SUBJECT, blank, kind, body=b"<p>Hello</p>\r\n" if html else BODY)
    wire = finalize_for_send(raw, "<web-1@example.com>")
    assert_stamped_once(wire, "the wire message", keeps_date=False, keeps_id=False)
    assert values_of(wire, "Message-ID") == ["<web-1@example.com>"]
    assert values_of(wire, "Subject") == ["Hello"]


def test_the_web_cannot_write_the_name_of_a_field(factory: sessionmaker[Session]) -> None:
    """The web composes the message from the fields of its page and writes the names itself; a
    value that tries to start a field is one line of the field it is in (``header_safe``)."""
    from pyexchangeserver.web.apps.mail import drafts
    from pyexchangeserver.web.apps.mail.drafts import DraftData, Person

    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
        assert alice.mailbox is not None
        mailbox_id, user_id = alice.mailbox.id, alice.id
    hostile = "Hello\r\nBcc : evil@remote.example\r\nTo\t: evil@remote.example"
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender="",
        to=(Person("Bob\r\nBcc : evil@remote.example", BOB), Person("", CAROL)),
        cc=(),
        bcc=(),
        subject=hostile,
        body=drafts.clean_body("<p>Hello</p>"),
    )
    with session_scope(factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    with session_scope(factory) as session:
        sent = drafts.send_draft(
            session, mailbox_id, user_id, data, mid=saved.mid, change_number=None
        )
    assert sent.status == "sent"
    wire = seen(factory).wire
    assert_one_header_block(wire, "the wire message")
    assert "bcc" not in names_of(wire) and values_of(wire, "Subject") == [
        "Hello Bcc : evil@remote.example To : evil@remote.example"
    ]
    assert receiver_reads(wire).end < len(wire)


@pytest.mark.parametrize("case", STORED, ids=lambda c: c.id)
async def test_ews_createitem_saves_a_draft_as_it_saves_one_in_the_current_syntax(
    case: Case, tmp_path: Path
) -> None:
    """CreateItem straightens the MIME whatever its disposition: the draft that is saved is stored
    as the same draft in the current syntax is stored, with its Bcc as a row, its subject and its
    recipients as rows, and the fields behind the line as fields of its MIME."""
    results = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door("ews-sendonly", tmp_path / label) as door:
            assert door.ews is not None
            raw = case.written(obsolete=obsolete)
            answer = answered_with(await door.ews.create_item("SaveOnly", mime=raw))
            stored = stored_in(door.factory, SpecialFolder.DRAFTS)
            results[label] = (answer, stored.mime, stored.subject, stored.rows)
    assert results["obsolete"] == results["current"]
    answer, mime, subject, rows = results["obsolete"]
    assert answer == "ok" and subject == "Hello"
    assert_one_header_block(mime, "the draft")
    if "Bcc" in case.id:
        assert rows[RecipientType.BCC] == [DAN]


@pytest.mark.parametrize("case", [STORED[0], STORED[3]], ids=lambda c: c.id)
async def test_an_eas_draft_with_a_mime_body_is_stored_as_it_is_in_the_current_syntax(
    case: Case, tmp_path: Path
) -> None:
    """A draft saved over Sync with its whole message as the body (Type 4) is stored, and sent
    later: the same rule."""
    results = {}
    for label, obsolete in (("obsolete", True), ("current", False)):
        async with open_door("eas-sendmail", tmp_path / label) as door:
            assert door.phone is not None
            with session_scope(door.factory) as session:
                mailbox = session.execute(
                    select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
                ).scalar_one()
                folder = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
                assert folder is not None
                fid = str(folder.fid)
            started = await door.phone.sync(fid, "0")
            key = started.find("SyncKey")
            assert key is not None and key.text is not None
            app = WbxmlElement("AirSync", "ApplicationData")
            body = app.add(WbxmlElement("AirSyncBase", "Body"))
            body.add(WbxmlElement("AirSyncBase", "Type", text="4"))
            body.add(WbxmlElement("AirSyncBase", "Data", data=case.written(obsolete=obsolete)))
            collection = await door.phone.sync_add(fid, key.text, "draft-1", app)
            responses = collection.find("Responses")
            add = responses.find("Add") if responses is not None else None
            status = add.find("Status") if add is not None else None
            assert status is not None and status.text == "1"
            stored = stored_in(door.factory, SpecialFolder.DRAFTS)
            results[label] = (stored.mime, stored.subject, stored.rows)
    assert results["obsolete"] == results["current"]
    mime, subject, rows = results["obsolete"]
    assert_one_header_block(mime, "the draft")
    assert subject == "Hello"
    if "Bcc" in case.id:
        assert rows[RecipientType.BCC] == [DAN]


# --------------------------------------------------------------------------- #
# The inbound side
# --------------------------------------------------------------------------- #

RECEIVED = message(
    b"From: Sam <sam@sender.example>",
    b"To: Alice <alice@example.com>",
    spelled("Cc", "Eve <eve@example.net>", " "),
    spelled("Bcc", "Zed <zed@example.net>", "\t"),
    spelled("Subject", "Look", " "),
    b"Date: Mon, 26 Oct 2026 08:00:00 +0000",
    b"Message-ID: <sam-1@sender.example>",
    body=b"Pictures.\r\n",
)


def addresses_in(values: list[str]) -> list[str]:
    return sorted(address for _, address in getaddresses(values) if address)


async def deliver_from_the_internet(
    handler: InboundHandler,
    raw: bytes,
    *,
    mail_from: str = "sam@sender.example",
    peer: bool = True,
) -> str:
    """``raw`` as a sending server hands it over on port 25, for Alice."""
    session = smtp_session()
    if not peer:
        session.peer = None  # (no reverse lookup of the peer's address: the test has no network)
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.rcpt_tos = [ALICE]
    envelope.content = raw
    return await handler.handle_DATA(None, session, envelope)


@dataclass(frozen=True)
class Stored:
    """What the server holds of the one message in a folder of Alice's, as the readers that give it
    to the clients read it: the bytes, the subject and the recipient rows, and the Email data class
    EAS serializes."""

    mailbox_id: int
    mid: int
    mime: bytes
    subject: str
    rows: dict[RecipientType, list[str]]
    eas: dict[str, str | None]


def stored_in(factory: sessionmaker[Session], role: SpecialFolder = SpecialFolder.INBOX) -> Stored:
    with session_scope(factory) as session:
        found = items_in(session, ALICE, role)
        assert len(found) == 1, f"{len(found)} messages in Alice's {role.name}"
        (item,) = found
        return Stored(
            mailbox_id=item.folder.mailbox_id,
            mid=item.mid,
            mime=bytes(item.mime_blob or b""),
            subject=item.subject or "",
            rows={
                kind: sorted(
                    r.email_address or "" for r in item.recipients if r.recipient_type == kind
                )
                for kind in (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
            },
            eas={el.tag: el.text for el in serialize_email(item, []).children},
        )


async def test_the_readers_of_a_message_from_the_internet_read_the_header_block_the_clients_read(
    tmp_path: Path,
) -> None:
    """Port 25, from the internet: the stored message, the rows and the fields that EWS and EAS
    give (From, To, Cc, Bcc, Subject) are of the header block that the clients read for
    themselves (Apple Mail reads the MIME through EWS MimeContent and EAS type 4), where the
    parser ended the block at the first field in the obsolete syntax and gave a message with no
    Subject, no Cc and no Bcc, and the Date and Message-ID as the first lines of its text."""
    clients = receiver_reads(RECEIVED).fields
    wanted = {name.lower(): value for name, value in clients}
    async with open_door("ews-sendonly", tmp_path) as door:
        assert door.ews is not None
        reply = await deliver_from_the_internet(InboundHandler(door.factory), RECEIVED)
        assert reply.startswith("250")
        stored = stored_in(door.factory)
        (answer,) = await door.ews.get_item(
            encode_item_id(stored.mailbox_id, stored.mid), shape="AllProperties", include_mime=True
        )
        message_el = answer.find(f".//{{{NS_T}}}Message")
        assert message_el is not None

    # the stored message (a client reads it so): a Return-Path ahead of the fields it was sent
    assert_one_header_block(stored.mime, "the stored message")
    assert receiver_reads(stored.mime).fields[1:] == clients
    # the rows
    assert stored.subject == wanted["subject"] == "Look"
    assert stored.rows[RecipientType.TO] == addresses_in([wanted["to"]])
    assert stored.rows[RecipientType.CC] == addresses_in([wanted["cc"]]) == ["eve@example.net"]
    # (a Bcc in a message that is received is no recipient row, whatever its syntax: the clients
    # that read the MIME show the header; EWS and EAS give no Bcc of a received message)
    assert stored.rows[RecipientType.BCC] == [] and wanted["bcc"] == "Zed <zed@example.net>"
    # EWS
    assert message_el.findtext(f"{{{NS_T}}}Subject") == "Look"
    cc = message_el.findall(f"{{{NS_T}}}CcRecipients/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
    assert [e.text for e in cc] == ["eve@example.net"]
    mime = base64.b64decode(message_el.findtext(f"{{{NS_T}}}MimeContent") or "")
    assert_one_header_block(mime, "EWS MimeContent")
    # EAS
    assert stored.eas["Subject"] == "Look" and "eve@example.net" in (stored.eas.get("Cc") or "")


SPOOFS = {
    "a second From": (
        [b"From: Eve <eve@evil.example>", spelled("From", "CEO <ceo@bank.example>", " ")],
        ["Eve <eve@evil.example>", "CEO <ceo@bank.example>"],
        ["evil.example", "bank.example"],
    ),
    "the only From": (
        [spelled("From", "CEO <ceo@bank.example>", "\t")],
        ["CEO <ceo@bank.example>"],
        ["bank.example"],
    ),
}


@pytest.mark.parametrize("spoof", list(SPOOFS))
async def test_dmarc_checks_every_from_the_client_reads(
    spoof: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reading that matters most: a client can show a From that DMARC did not check. Eve
    writes ``From: eve@evil.example`` (her own domain: SPF aligns, DMARC passes) and, behind it,
    ``From : ceo@bank.example``, which the parser took for a unix-from line and a client reads as
    a second From; or the second only (DMARC then read no From at all and said ``none``). Now
    both Froms are read by both, the message is ambiguous or fails for the bank's domain, and it
    goes to Junk under the bank's policy whatever aligns (RFC 7489 section 6.6.1). (Two From
    fields are no longer judged for the strictest policy of their domains: RFC 5322 section 3.6
    allows one, so the message is ``dmarc=permerror`` and goes to Junk
    whatever the domains publish; one From is judged as ever, ``dmarc=fail``.)"""
    from pyexchangeserver.config import Config
    from pyexchangeserver.smtp import inbound

    monkeypatch.setattr(inbound, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject" if name == "_dmarc.bank.example" else "v=DMARC1; p=none",
    )
    lines, shown, domains = SPOOFS[spoof]
    raw = message(
        *lines,
        b"To: Alice <alice@example.com>",
        b"Subject: Wire the money",
        b"Date: Mon, 26 Oct 2026 08:00:00 +0000",
        b"Message-ID: <eve-1@evil.example>",
    )
    assert [v for n, v in receiver_reads(raw).fields if n == "From"] == shown, "what a client reads"
    async with open_door("ews-sendonly", tmp_path) as door:
        handler = InboundHandler(
            door.factory, config=Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
        )
        reply = await deliver_from_the_internet(handler, raw, mail_from="eve@evil.example")
        assert reply.startswith("250")
        junk = stored_in(door.factory, SpecialFolder.JUNK)
    expected = b"dmarc=permerror" if len(shown) > 1 else b"dmarc=fail"
    assert expected in junk.mime and b"dmarc=pass" not in junk.mime
    assert inbound._from_domains(junk.mime) == domains


async def test_the_spam_check_is_given_the_message_the_clients_read(tmp_path: Path) -> None:
    class Recorder:
        content = b""

        async def check(self, content: bytes, **_: object) -> None:
            self.content = content

    recorder = Recorder()
    async with open_door("ews-sendonly", tmp_path) as door:
        handler = InboundHandler(door.factory, rspamd=recorder)  # ty: ignore[invalid-argument-type]
        assert (await deliver_from_the_internet(handler, RECEIVED, peer=False)).startswith("250")
    assert_one_header_block(recorder.content, "what the spam check was given")


async def test_what_the_parser_and_the_clients_read_of_the_bytes_as_they_arrive() -> None:
    """The evidence for the two tests above, of the bytes as they arrive on port 25: the parser
    (and so every reader of the server that reads headers) and a client read different header
    blocks. This is the fault the inbound door fixes; it is true on the code before the item as
    after it, which is why the door must write the field before anything reads."""
    parser = parser_reads(RECEIVED)
    clients = receiver_reads(RECEIVED).fields
    assert [n for n, _ in parser] == ["From", "To"], "the block ends at the Cc"
    assert [n for n, _ in clients] == [
        "From",
        "To",
        "Cc",
        "Bcc",
        "Subject",
        "Date",
        "Message-ID",
    ]
    assert not one_header_block(RECEIVED)
