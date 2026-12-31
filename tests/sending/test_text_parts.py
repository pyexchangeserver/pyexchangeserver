"""A large text part costs the reading at most 3 x the message.

Only base64 parts were decoded as their lines arrived (the runs): the lines of a text part
went through the feed parser as a line object each (46 bytes for a line of three characters, 9 x
the part), were joined into the payload text (1 x), encoded back to the bytes the reader asked for
(1 x), and decoded to characters (1 x), and the preview collapsed the white space of the whole text
to keep 255 characters of it (up to 13 x more). Item 2-20 measured the peak of a message that is one
large text part at 8 MiB with the gates' measure, in multiples of the message: 14.9 x for lines of
three characters, 4.7 x for lines of 76, 11.1 x beyond Latin-1, 15.9 x and 5.7 x in a multipart.

The reading takes a run of text lines out of the stream the way a run of base64 lines is taken
(``headerguard._Runs.add_text``, ``_RunSubFile._taking_text``): the lines that the parser is waiting
to read inside a loop that only keeps them, up to the first line that a matcher of its stack takes,
are ONE token that stands for a stretch of the message. The leaf keeps the token as its text, its
reader is given the message's own bytes as a view (``DecodedMessage.text_payload``), and the text is
made once (``mime._decode_text``). The preview is read from the start of the text
(``mime._preview``), the chunks of a body are joined in one allocation (``mime._join_plain``), and
a large UTF-8 text beyond ASCII is decoded a piece at a time (``mime._decoded``).

These tests pin:

* the peaks of ``MessageReading.of`` at 8 MiB for the five shapes of the table, quoted-printable
  parts (short and long lines, soft breaks), HTML, and every line end (``PEAKS``: 1.0 to 2.0 x by
  shape, where they were 3.0 to 18.2 x), and six such messages read at once, as six DATA handlers
  read them (``test_six_large_text_messages_read_at_once_cost_the_texts_they_keep``);
* the byte identity of the reading against the code before the item (172ca2f) over a corpus of text
  messages: ``GOLDEN22``, the digests of everything a reading answers (``parsed``, the calendar and
  TNEF answers, the facts and the skeleton a copy shares), recorded with ``PYX_GOLDEN_DIR`` on a
  ``git archive`` of 172ca2f, asserted here with the pieces of the stream as they are and cut small
  enough that every message has runs; and ``GOLDEN22_PATHS``, the same for what four ways in
  store and send of a text message;
* random messages (header-looking lines, blank lines, boundary-like lines in the text, every line
  end, 8-bit bytes) read with and without runs of text lines, which are the same;
* the switch (``TEXT_RUNS_ENABLED``), the self-test at import that covers the new kind, and a
  token that is left in a message (it is read again, whole);
* the leaf that keeps a run (what it answers, that it is a view of the message, that it is not
  written out) and the three functions of ``mime`` that came with it, against copies of the code
  they replaced.

What the item does not do is lower the cost of STORING a text body: the INSERT of the item row
holds the text twice in SQLite beside the 1 x in Python, so a send path peaks at 3.0 to 4.0 x for a
message that is one large text part (the docstring of ``test_gates.py`` says where), and
at 1.0 to 2.7 x for the same text as an attachment, which the gates there hold to the target.
``test_data_slot.py`` measured six readings against one reading alone: with the runs on a
reading is as cheap as what it keeps, so that test reads with them off (its parser's line objects
are the cost the slots are for).

``PYX_GOLDEN_DIR=<dir>`` records the digests instead of asserting them: each message's dump is
written to ``<dir>/<name>.json`` and its digest appended to ``<dir>/golden.txt``. Run it on a
``git archive`` of 172ca2f with this file copied into its ``tests/`` (the scenario world as it is),
it is how the tables below were made; run on any version it gives the dumps to compare when a
digest differs.

Each test says whether it fails on 172ca2f. Names the item adds are used where they are needed
(never at import), so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import gc
import hashlib
import json
import logging
import os
import quopri
import random
import re
import subprocess
import sys
import textwrap
import tracemalloc
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

import one_reading_scenarios as sc
import tnef_builder as tb
from pyexchangeserver.content import headerguard, mime
from pyexchangeserver.content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    DecodedMessage,
    LeanTreeError,
    parse_bytes,
)
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.smtp import submission
from sending.test_data_slot import PATIENCE, TEXT_SIZE, peak_of_readings
from sending.test_two_slots import wait_for_trims

KIB = 1 << 10
MIB = 1 << 20
SENDER = "olivia@remote.example"
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
#: How big the messages of the corpus are: 2.5 pieces of the stream of 64 KiB, so that a text part
#: of one has a run in each piece but the first (a piece is read as lines before the parser is
#: known to be reading the text of a part).
SIZE = 160 * KIB


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def head(*, sender: str = SENDER, to: str = BOB, seed: int = 1, extra: str = "") -> bytes:
    return (
        f"From: Olivia <{sender}>\r\nTo: {to}\r\nSubject: text {seed}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <text-{seed}@remote.example>\r\n"
        f"MIME-Version: 1.0\r\n{extra}"
    ).encode()


def entity(*headers: str, body: bytes = b"") -> bytes:
    """One MIME entity: its header lines, a blank line and ``body``."""
    return "".join(h + "\r\n" for h in headers).encode() + b"\r\n" + body


def text_entity(
    body: bytes, *, ctype: str = "text/plain; charset=utf-8", cte: str | None = None
) -> bytes:
    headers = [f"Content-Type: {ctype}"] + ([f"Content-Transfer-Encoding: {cte}"] if cte else [])
    return entity(*headers, body=body)


def multipart(
    *parts: bytes,
    boundary: str = "B0",
    subtype: str = "mixed",
    preamble: bytes = b"",
    epilogue: bytes = b"",
    close: bool = True,
    glue: bytes = b"\r\n",
) -> bytes:
    """A ``multipart/subtype`` entity of ``parts`` (``glue`` ends each: the line break that belongs
    to the boundary after it)."""
    mark = boundary.encode()
    out = f'Content-Type: multipart/{subtype}; boundary="{boundary}"\r\n\r\n'.encode() + preamble
    for part in parts:
        out += b"--" + mark + b"\r\n" + part + glue
    return out + (b"--" + mark + b"--\r\n" if close else b"") + epilogue


def rows(row: bytes, size: int = SIZE) -> bytes:
    """``row`` (a line, its line end included) as many times as fit in ``size`` bytes."""
    return row * max(1, size // len(row))


def one_part(body: bytes, **kwargs: Any) -> bytes:
    sender = kwargs.pop("sender", SENDER)
    to = kwargs.pop("to", BOB)
    return head(sender=sender, to=to) + text_entity(body, **kwargs)


def in_multipart(big: bytes, *, sender: str = SENDER, to: str = BOB, **kwargs: Any) -> bytes:
    """A note, a large text part (``big``) and a small file, as the table's multipart shapes."""
    note = text_entity(b"The notes follow.")
    small = entity(
        "Content-Type: image/png",
        "Content-Transfer-Encoding: base64",
        'Content-Disposition: attachment; filename="p.png"',
        body=b"QUJD" * 19,
    )
    return head(sender=sender, to=to) + multipart(note, text_entity(big, **kwargs), small)


CJK = "日本語".encode()
X76 = b"x" * 76
ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:text-22\r\n"
    b"DTSTAMP:20261030T100000Z\r\nDTSTART:20261101T100000Z\r\nDTEND:20261101T110000Z\r\n"
    b"SUMMARY:Planning\r\nORGANIZER:mailto:olivia@remote.example\r\n"
    b"ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:bob@example.com\r\nDESCRIPTION:"
)


def shapes_of_the_table(size: int, *, sender: str = SENDER, to: str = BOB) -> dict[str, bytes]:
    """The five shapes of the slot test's table (A to E), ``size`` bytes each."""
    kw = {"sender": sender, "to": to}
    return {
        "A": one_part(rows(b"abc\r\n", size), cte="8bit", **kw),
        "B": one_part(rows(X76 + b"\r\n", size), cte="8bit", **kw),
        "C": one_part(rows(CJK + b"\r\n", size), cte="8bit", **kw),
        "D": in_multipart(rows(b"abc\r\n", size), **kw),
        "E": in_multipart(rows(X76 + b"\r\n", size), **kw),
    }


def corpus() -> dict[str, bytes]:
    c: dict[str, bytes] = {}
    for letter, raw in shapes_of_the_table(SIZE).items():
        c[f"{letter}: the table's shape"] = raw
    c["F: lines of one character"] = one_part(rows(b"a\r\n"), cte="8bit")
    english = b"The quick brown fox jumps over the lazy dog and then rests a while.\r\n"
    c["G: lines of words"] = one_part(rows(english), cte="7bit")
    # --- every line end
    c["A, bare LF"] = one_part(rows(b"abc\n"), cte="8bit")
    c["A, lone CR"] = one_part(rows(b"abc\r"), cte="8bit")
    c["A, line ends mixed"] = one_part(rows(b"abc\r\ndef\nghi\rjkl\r\n"), cte="8bit")
    c["D, bare LF"] = in_multipart(rows(b"abc\n")).replace(b"\r\n", b"\n")
    c["D, lone CR"] = in_multipart(rows(b"abc\r")).replace(b"\r\n", b"\r")
    c["D, line ends mixed"] = in_multipart(rows(b"abc\r\ndef\nghi\rjkl\r\n"))
    c["A, a stray CR in each line"] = one_part(rows(b"ab\rc\r\n"), cte="8bit")
    # --- transfer encodings
    c["quoted-printable, short lines"] = one_part(rows(b"abc\r\n"), cte="quoted-printable")
    c["quoted-printable, lines of 75"] = one_part(rows(b"x" * 75 + b"\r\n"), cte="quoted-printable")
    c["quoted-printable, soft breaks, short lines"] = one_part(
        rows(b"abc=\r\n"), cte="quoted-printable"
    )
    c["quoted-printable, soft breaks, lines of 75"] = one_part(
        rows(b"x" * 75 + b"=\r\n"), cte="quoted-printable"
    )
    encoded = quopri.encodestring("Grüße = café 日本語 ü\n".encode()).replace(b"\n", b"\r\n")
    c["quoted-printable, an encoder's output"] = one_part(rows(encoded), cte="quoted-printable")
    c["quoted-printable, bad escapes and trailing blanks"] = one_part(
        rows(b"abc=ZZ def=3D \r\nghi=E9=e9= \r\n"), cte="quoted-printable"
    )
    c["quoted-printable in a multipart"] = in_multipart(
        rows(b"x" * 75 + b"=\r\n"), cte="quoted-printable"
    )
    text64 = base64.encodebytes(rows("Grüße ☃ café\r\n".encode(), SIZE * 3 // 4)).replace(
        b"\n", b"\r\n"
    )
    c["base64 text"] = one_part(text64, cte="base64")
    c["base64 text in a multipart"] = in_multipart(text64, cte="base64")
    c["base64 declared, plain text"] = one_part(rows(b"not base64 at all\r\n"), cte="base64")
    c["base64 with a comment, plain text"] = one_part(rows(X76 + b"\r\n"), cte="base64 (note)")
    c["7bit declared, base64 text"] = one_part(text64, cte="7bit")
    c["8bit, hex lines (they look like base64)"] = one_part(
        rows(b"0123456789abcdef" * 4 + b"\r\n"), cte="8bit"
    )
    c["no transfer encoding"] = one_part(rows(b"abc\r\n"))
    c["binary"] = one_part(rows(b"ab\x00\xff\r\n"), cte="binary")
    c["x-uuencode declared"] = one_part(
        b"begin 644 f.txt\r\n" + rows(b"-86)C\r\n") + b"`\r\nend\r\n", cte="x-uuencode"
    )
    # --- HTML
    c["html, lines of three characters"] = one_part(rows(b"<b>\r\n"), ctype="text/html")
    c["html, lines of 76"] = one_part(rows(b"<p>" + b"w" * 68 + b"</p>\r\n"), ctype="text/html")
    c["html in a multipart"] = in_multipart(rows(b"<i>\r\n"), ctype="text/html; charset=utf-8")
    c["html, stray less-than signs"] = one_part(rows(b"a < b <3 c\r\n"), ctype="text/html")
    page = (
        b"<html><head><title>t</title></head><body>" + rows(b"<p>abc</p>\r\n") + b"</body></html>"
    )
    c["html with a document frame"] = one_part(page, ctype="text/html; charset=utf-8")
    c["html beside a large plain part"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 2)),
        text_entity(rows(b"<b>x</b>\r\n", SIZE // 2), ctype="text/html; charset=utf-8"),
        subtype="alternative",
    )
    c["html related, an inline image"] = head() + multipart(
        text_entity(
            b'<p><img src="cid:logo@x"></p>\r\n' + rows(b"<br>\r\n", SIZE // 2),
            ctype="text/html; charset=utf-8",
        ),
        entity(
            "Content-Type: image/png",
            "Content-Transfer-Encoding: base64",
            "Content-ID: <logo@x>",
            "Content-Disposition: inline",
            body=b"QUJD" * 19,
        ),
        subtype="related",
    )
    # --- charsets
    c["Latin-1, declared"] = one_part(
        rows("café résumé Åse\r\n".encode("latin-1")),
        ctype="text/plain; charset=iso-8859-1",
        cte="8bit",
    )
    c["windows-1252, declared"] = one_part(
        rows("“quoted” — dash €\r\n".encode("cp1252")),
        ctype="text/plain; charset=windows-1252",
        cte="8bit",
    )
    c["iso-2022-jp, declared"] = one_part(
        rows("日本語のメール\r\n".encode("iso-2022-jp")),
        ctype="text/plain; charset=iso-2022-jp",
        cte="7bit",
    )
    c["shift_jis, declared"] = one_part(
        rows("日本語のメール表\r\n".encode("shift_jis")),
        ctype="text/plain; charset=shift_jis",
        cte="8bit",
    )
    c["an unknown charset"] = one_part(
        rows("café\r\n".encode("latin-1")), ctype="text/plain; charset=x-unknown", cte="8bit"
    )
    c["us-ascii declared, 8-bit bytes"] = one_part(
        rows("café\r\n".encode()), ctype="text/plain; charset=us-ascii", cte="8bit"
    )
    c["utf-8 declared, bytes that are not"] = one_part(
        rows(b"caf\xe9 \xff\xfe\r\n"), ctype="text/plain; charset=utf-8", cte="8bit"
    )
    c["utf-16 declared"] = one_part(
        rows("abc\r\n".encode("utf-16")), ctype="text/plain; charset=utf-16", cte="8bit"
    )
    c["Cyrillic, utf-8"] = one_part(rows("Привет, мир\r\n".encode()), cte="8bit")
    c["emoji, utf-8"] = one_part(rows("ok 😀 ok\r\n".encode()), cte="8bit")
    c["a Latin-1 letter far into ASCII text"] = one_part(
        rows(b"abc\r\n", SIZE - 100) + "é\r\n".encode(), cte="8bit"
    )
    # --- how a part ends
    c["A, no trailing line break"] = one_part(rows(b"abc\r\n")[:-2], cte="8bit")
    c["A, ends in a blank line"] = one_part(rows(b"abc\r\n") + b"\r\n", cte="8bit")
    c["A, ends in blank lines"] = one_part(rows(b"abc\r\n") + b"\r\n\r\n\r\n", cte="8bit")
    c["A, an empty body"] = one_part(b"", cte="8bit")
    c["A, nothing but line breaks"] = one_part(b"\r\n" * 5000, cte="8bit")
    c["A, starts with blank lines"] = one_part(b"\r\n\r\n" + rows(b"abc\r\n"), cte="8bit")
    c["D, no trailing line break"] = in_multipart(rows(b"abc\r\n")[:-2])
    c["D, ends in a blank line"] = in_multipart(rows(b"abc\r\n") + b"\r\n")
    c["D, ends in blank lines"] = in_multipart(rows(b"abc\r\n") + b"\r\n\r\n\r\n")
    c["D, an empty part"] = in_multipart(b"")
    c["two large parts, one empty between"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 3)),
        text_entity(b""),
        text_entity(rows(X76 + b"\r\n", SIZE // 3)),
    )
    # --- lines that look like something to the parser
    c["D, a line that is the boundary"] = in_multipart(
        rows(b"abc\r\n", SIZE // 2) + b"--B0\r\n" + rows(b"def\r\n", SIZE // 2)
    )
    c["D, the closing boundary in the middle"] = in_multipart(
        rows(b"abc\r\n", SIZE // 2) + b"--B0--\r\n" + rows(b"def\r\n", SIZE // 2)
    )
    c["D, lines that are not the boundary"] = in_multipart(
        rows(b"abc\r\n--B0x\r\n--B\r\n -- B0\r\n--b0\r\n--\r\n", SIZE)
    )
    c["D, a boundary line every other line (past the entity limit: refused)"] = in_multipart(
        rows(b"abc\r\n--B0\r\n", SIZE)
    )
    c["D, a boundary line with trailing blanks"] = in_multipart(
        rows(b"abc\r\n", SIZE // 2) + b"--B0 \t \r\n" + rows(b"def\r\n", SIZE // 2)
    )
    c["D, signatures and rules"] = in_multipart(
        rows(b"text\r\n-- \r\nname\r\n---\r\n-----BEGIN-----\r\n", SIZE)
    )
    c["A, lines that look like boundaries"] = one_part(
        rows(b"abc\r\n--B0\r\n--B0--\r\n--\r\n"), cte="8bit"
    )
    c["an inner multipart ended by the outer boundary"] = head() + multipart(
        multipart(
            text_entity(rows(b"abc\r\n", SIZE // 2) + b"--OUT\r\n" + rows(b"def\r\n", SIZE // 4)),
            boundary="IN",
        ),
        text_entity(b"after"),
        boundary="OUT",
    )
    c["nested boundaries, lines of each"] = head() + multipart(
        multipart(
            text_entity(rows(b"abc\r\n--INx\r\n--OUT\x00\r\n", SIZE // 2)),
            text_entity(b"inner second"),
            boundary="IN",
        ),
        text_entity(rows(b"def\r\n--IN\r\n", SIZE // 4)),
        boundary="OUT",
    )
    c["A, every line looks like a header"] = one_part(rows(b"Key: value\r\n"), cte="8bit")
    c["A, lines that start like a header"] = one_part(
        rows(b"From someone@example.com Mon Jan  1\r\n http://example.com/\r\n\tTab: x\r\n"),
        cte="8bit",
    )
    c["D, every line looks like a header"] = in_multipart(rows(b"Key: value\r\n"))
    c["D, a part with no blank line after its headers"] = head() + multipart(
        entity("Content-Type: text/plain", body=b"")[:-2] + rows(b"Key: v\r\nabc\r\n"),
        text_entity(b"next"),
    )
    c["D, headers of the part run into the text"] = head() + multipart(
        b"Content-Type: text/plain\r\nSubject: x\r\n" + rows(b"abc\r\n"), text_entity(b"next")
    )
    c["a message that starts with a unix-from line"] = (
        b"From mailer@example.com Mon Jan  1 00:00:00 2026\r\n" + one_part(rows(b"abc\r\n"))
    )
    # --- very long lines, stranger bytes
    c["lines of 100 KiB"] = one_part(rows(b"y" * (100 * KIB) + b"\r\n", SIZE * 2), cte="8bit")
    c["one line of 600 KiB"] = one_part(b"z" * (600 * KIB) + b"\r\n", cte="8bit")
    c["short lines and a very long one"] = one_part(
        rows(b"abc\r\n", SIZE // 2) + b"q" * (200 * KIB) + b"\r\n" + rows(b"abc\r\n", SIZE // 2),
        cte="8bit",
    )
    c["NUL bytes in the text"] = one_part(rows(b"a\x00b\r\n"), cte="8bit")
    c["8-bit bytes in lines of three"] = one_part(rows(b"\xe9\xff\x80\r\n"), cte="8bit")
    c["form feeds and vertical tabs"] = one_part(rows(b"a\x0cb\x0b\x1c\x85\r\n"), cte="8bit")
    # --- structure
    inner = head(seed=2).replace(b"Message-ID", b"X-Id") + text_entity(rows(b"abc\r\n"))
    c["a message/rfc822 with a large text part"] = head() + multipart(
        text_entity(b"see the forward"),
        entity("Content-Type: message/rfc822", "Content-Disposition: attachment", body=inner),
    )
    c["a message/rfc822 as the whole message"] = head() + entity(
        "Content-Type: message/rfc822", body=inner
    )
    c["message/delivery-status with a large block"] = head() + multipart(
        text_entity(b"bounce"),
        entity(
            "Content-Type: message/delivery-status",
            body=b"Reporting-MTA: dns; x\r\n\r\nFinal-Recipient: rfc822; y@z\r\nAction: failed\r\n"
            b"xx\r\n" + rows(b"abc\r\n") + b"\r\nAction: delayed\r\n",
        ),
    )
    c["multipart/digest with a large text part"] = head() + multipart(
        b"\r\nSubject: one\r\n\r\n" + rows(b"abc\r\n"),
        entity("Content-Type: text/plain", body=rows(b"def\r\n", SIZE // 4)),
        subtype="digest",
    )
    c["a large preamble"] = head() + multipart(
        text_entity(b"x"), preamble=rows(b"abc\r\n", SIZE // 2)
    )
    c["a large epilogue"] = head() + multipart(text_entity(b"x"), epilogue=rows(b"abc\r\n"))
    c["a multipart without its closing boundary"] = head() + multipart(
        text_entity(rows(b"abc\r\n")), close=False
    )
    c["a multipart with no boundary parameter"] = (
        head() + b"Content-Type: multipart/mixed\r\n\r\n" + rows(b"abc\r\n")
    )
    c["a multipart whose start boundary is missing"] = (
        head() + b'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n' + rows(b"abc\r\n")
    )
    c["a text part, a base64 file, a text part"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 3)),
        entity(
            "Content-Type: application/pdf",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="a.pdf"',
            body=base64.encodebytes(random.Random(5).randbytes(SIZE // 3)).replace(b"\n", b"\r\n"),
        ),
        text_entity(rows(X76 + b"\r\n", SIZE // 3)),
    )
    c["a text file attached"] = head() + multipart(
        text_entity(b"the data follows"),
        entity(
            "Content-Type: text/csv",
            'Content-Disposition: attachment; filename="data.csv"',
            body=rows(b"1,2,3\r\n"),
        ),
    )
    c["a text file attached, quoted-printable"] = head() + multipart(
        text_entity(b"the data follows"),
        entity(
            "Content-Type: text/plain; name=log.txt",
            "Content-Transfer-Encoding: quoted-printable",
            'Content-Disposition: attachment; filename="log.txt"',
            body=rows(b"2026-10-30T10:00:00Z ok=\r\n"),
        ),
    )
    c["a large part that is no text"] = head() + multipart(
        text_entity(b"x"),
        entity(
            "Content-Type: application/octet-stream",
            "Content-Transfer-Encoding: 8bit",
            body=rows(b"ab\xff\r\n"),
        ),
    )
    # --- the iMIP and TNEF readers
    c["a large calendar part"] = head() + text_entity(
        ICS + rows(b"x" * 70 + b"\r\n ", SIZE) + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        ctype="text/calendar; method=REQUEST; charset=utf-8",
    )
    c["a calendar part beside a large plain part"] = head() + multipart(
        text_entity(rows(b"abc\r\n")),
        text_entity(
            ICS + b"hello\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
            ctype="text/calendar; method=REQUEST; charset=utf-8",
        ),
        subtype="alternative",
    )
    stream = tb.tnef(tb.file_attachment("report.pdf", b"%PDF-1.4 report"))
    c["a large body and a winmail.dat"] = head() + multipart(
        text_entity(rows(b"abc\r\n")),
        entity(
            "Content-Type: application/ms-tnef; name=winmail.dat",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="winmail.dat"',
            body=base64.encodebytes(stream).replace(b"\n", b"\r\n"),
        ),
    )
    c["one TNEF entity, binary"] = head() + entity(
        "Content-Type: application/ms-tnef; name=winmail.dat",
        "Content-Transfer-Encoding: binary",
        body=stream + rows(b"ab\r\n"),
    )
    c["a large body with a word to defang"] = head(
        extra="X-Note: =?utf-8?q?a=0D=0Ab?=\r\n"
    ) + text_entity(rows(b"abc\r\n"))
    return c


CORPUS = corpus()


def digest_of(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=repr).encode()).hexdigest()[:24]


def _text_digest(text: str | None) -> Any:
    if text is None:
        return None
    return [len(text), hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()]


def _attachment(a: Any) -> Any:
    return [a.name, a.content_type, a.content_id, a.is_inline, len(a.content), _sha(a.content)]


def _sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def reading_dump(raw: bytes) -> dict[str, Any]:
    """Everything a reading of ``raw`` answers, as plain data: every field of ``parsed`` (the
    bodies and the attachments by length and digest), the five iMIP answers, whether it is
    automatic mail, the TNEF entity, the facts a copy shares and the reading of a copy with another
    header block. (The skeleton a read asked to keep makes is :func:`kept_skeleton`.)"""
    try:
        reading = MessageReading.of(raw, limits=DEFAULT_LIMITS)
    except Exception as error:  # noqa: BLE001 - the same error is the same reading
        return {"raised": [type(error).__name__, str(error)[:120]]}
    parsed = reading.parsed
    dump: dict[str, Any] = {}
    for field in dataclasses.fields(parsed):
        value = getattr(parsed, field.name)
        if field.name in ("body_text", "body_html"):
            value = _text_digest(value)
        elif field.name == "attachments":
            value = [_attachment(a) for a in value]
        dump[field.name] = repr(value)
    try:
        dump["calendar"] = repr(reading.calendar())
    except Exception as error:  # noqa: BLE001
        dump["calendar"] = ["raised", type(error).__name__]
    dump["automatic"] = reading.automatic
    tnef = reading.top_tnef(raw)
    dump["tnef"] = None if tnef is None else _attachment(tnef)
    facts = reading._facts
    dump["facts"] = (
        None
        if facts is None
        else [
            facts.charset,
            list(facts.content_fields),
            facts.body_length,
            facts.body_digest.hex(),
            # (the TNEF entity is the reading's now, no longer one of the facts the
            # copies share: its value, and so this digest, is what it was)
            None if tnef is None else _attachment(tnef),
        ]
    )
    copy = raw.replace(b"Subject: text 1", b"Subject: another subject", 1)
    shared = reading.reading_of(copy)
    dump["copy"] = (
        None
        if shared is None
        else [
            repr(
                dataclasses.replace(shared.parsed, body_text=None, body_html=None, attachments=[])
            ),
            shared.automatic,
        ]
    )
    return dump


def kept_skeleton(raw: bytes) -> str | None:
    """What a read of ``raw`` asked to keep its skeleton makes of it: None where there is none (no
    run of base64 lines was taken out of the stream), ``"the message"`` where the skeleton gives
    the message back, the text of its stream with every run given its lines, else what it gave
    back (a mistake). Which messages have a skeleton depends on the pieces of the stream (a run is
    the lines of one), the message it gives back does not."""
    try:
        kept = MessageReading.of(raw, limits=DEFAULT_LIMITS, keep=True).take_skeleton()
    except Exception as error:  # noqa: BLE001 - the same error is the same reading
        return f"raised {type(error).__name__}"
    if kept is None:
        return None
    text = kept.runs.expand(kept.text.decode("ascii", "surrogateescape"))
    return "the message" if text.encode("ascii", "surrogateescape") == raw else text[:80]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting (see the module doc).
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")


def record(name: str, dump: Any, digest: str, table: str = "golden.txt") -> None:
    out = Path(GOLDEN_DIR or ".")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{_slug(name)}.json").write_text(
        json.dumps(dump, indent=1, sort_keys=True, default=repr), encoding="utf-8"
    )
    with open(out / table, "a", encoding="utf-8") as rows_out:
        rows_out.write(f"{name}|{digest}\n")


#: name -> what :func:`kept_skeleton` made of the message on 172ca2f, for the messages it made a
#: skeleton of (the others have none: they have no run of base64 lines, or the runs are not in
#: their pieces).
GOLDEN22_SKELETONS: dict[str, str] = {
    "7bit declared, base64 text": "the message",
    "8bit, hex lines (they look like base64)": "the message",
    "B: the table's shape": "the message",
    "D, a boundary line every other line (past the entity limit: refused)": "raised MimePartsLimitError",  # noqa: E501
    "E: the table's shape": "the message",
    "a text part, a base64 file, a text part": "the message",
    "base64 text": "the message",
    "base64 text in a multipart": "the message",
    "base64 with a comment, plain text": "the message",
    "two large parts, one empty between": "the message",
}

#: name -> the digest of ``reading_dump`` of the code before the item (172ca2f).
GOLDEN22: dict[str, str] = {
    "7bit declared, base64 text": "9262a44c3dce3a17fd0503b0",
    "8-bit bytes in lines of three": "d626c0564ed0bc7577f551f8",
    "8bit, hex lines (they look like base64)": "b436647052e0a556ec664c32",
    "A, a stray CR in each line": "852aaad0b7a04dede72d3349",
    "A, an empty body": "b6ad75ebfd7cbc4aa81bf341",
    "A, bare LF": "67ab3867c7c77a8bac03f5a7",
    "A, ends in a blank line": "9845ee5ad65d398f098e8d9a",
    "A, ends in blank lines": "eedf42cdaad6bc5a98560645",
    "A, every line looks like a header": "7a26896ceb622ee775a1fe02",
    "A, line ends mixed": "3dbd2cbe202967c1b0b4d379",
    "A, lines that look like boundaries": "3aa56d748c8624b757a687d0",
    "A, lines that start like a header": "433eb2cf6800b1b71fa8b58d",
    "A, lone CR": "9dce51f67d9814abc138473e",
    "A, no trailing line break": "d2099c92dd0920f3e967cc0c",
    "A, nothing but line breaks": "1d70eee685a94694d613a342",
    "A, starts with blank lines": "48e64aeff456194617167d1d",
    "A: the table's shape": "ee26cdfd03f897ce234dba90",
    "B: the table's shape": "c2e161df928644aab8e60539",
    "C: the table's shape": "d3c45a2538daaa1d60ec93ad",
    "Cyrillic, utf-8": "bac630e307f4a71e41f302d1",
    "D, a boundary line every other line (past the entity limit: refused)": "e533168238049f997ee9fb90",  # noqa: E501
    "D, a boundary line with trailing blanks": "91acf6b7a3871e352a77cae1",
    "D, a line that is the boundary": "7f38ea8e9b5dc117a53abe74",
    "D, a part with no blank line after its headers": "2bc55482db05b99864a19083",
    "D, an empty part": "b105221d0685799662880338",
    "D, bare LF": "a53741c9adee5746e4ddbe4b",
    "D, ends in a blank line": "817ccae9a07b8dc2b6781073",
    "D, ends in blank lines": "cdde92870241f017e253bd8b",
    "D, every line looks like a header": "804c3452d833b256a121b118",
    "D, headers of the part run into the text": "9ecc0c8e0f70f8a2b4b40cf4",
    "D, line ends mixed": "f5c2485ab4431e817652abc5",
    "D, lines that are not the boundary": "1df52afc8619365a005a1f28",
    "D, lone CR": "83e027364a00e103015d25cc",
    "D, no trailing line break": "5e040e237caeee573b1480cf",
    "D, signatures and rules": "d8d4d1aaf821bd64c108da4a",
    "D, the closing boundary in the middle": "a7bb82a42e756d8ea3cefee0",
    "D: the table's shape": "705568cee1de73d30ee13977",
    "E: the table's shape": "b5f80d2edda77230747fe721",
    "F: lines of one character": "363da7b944ef74cf10dc6291",
    "G: lines of words": "8f711731d73d8c03c57d4ff5",
    "Latin-1, declared": "071acd6c483f16efda6b6575",
    "NUL bytes in the text": "5dcfcc45037ce6ef04da8066",
    "a Latin-1 letter far into ASCII text": "9798e6148aaa7d3f9a93a3de",
    "a calendar part beside a large plain part": "e3e9e6e3877d8d2080f300c2",
    "a large body and a winmail.dat": "01015736886cd7c1130e35c2",
    "a large body with a word to defang": "e3de1ee261c599606f42bb01",
    "a large calendar part": "6d07a94ad03c817565bb3856",
    "a large epilogue": "cc1a4384a45ce4b8d5c96b83",
    "a large part that is no text": "09fb4aebe51c7be4836b1fc1",
    "a large preamble": "7882e3e624a572a75fb643ef",
    "a message that starts with a unix-from line": "6e4781599632e4149da1620e",
    "a message/rfc822 as the whole message": "5a2a2b1d282072eb42e7729a",
    "a message/rfc822 with a large text part": "b3546e70fd54d3d41aa8927d",
    "a multipart whose start boundary is missing": "a75f78b105ad75eb82de464a",
    "a multipart with no boundary parameter": "6bac0778bfcaa6ad5f22ba69",
    "a multipart without its closing boundary": "ef937b2e2bfb46c86a1d670b",
    "a text file attached": "02e58ad8af1e19b932f37291",
    "a text file attached, quoted-printable": "dcfa8d1c0834cfea99f56a9d",
    "a text part, a base64 file, a text part": "9b5e18bb8f56a5ab4be710f5",
    "an inner multipart ended by the outer boundary": "68dad122dc75a43f926c41a8",
    "an unknown charset": "b4dc1c7df9de0a8788c46c87",
    "base64 declared, plain text": "2ddd4a1486f88f9d45c8acfe",
    "base64 text": "cd78e01cf8601ed8e8c8ba48",
    "base64 text in a multipart": "03a810841c746c15e0105928",
    "base64 with a comment, plain text": "bc6f4a99c7afd04340011e04",
    "binary": "42dfed7fc7368affa0a0b0a2",
    "emoji, utf-8": "f75996d90fdf2314455cb429",
    "form feeds and vertical tabs": "c928789e40571a28958104d4",
    "html beside a large plain part": "35b9edfe260f2eedb8f8859e",
    "html in a multipart": "3585e74c879cd6c00dbd16d1",
    "html related, an inline image": "8666f0150af96bbebba7a284",
    "html with a document frame": "06b4f48257957b0d8eeca6f2",
    "html, lines of 76": "a2a3fa433ee4f58725477d98",
    "html, lines of three characters": "db21e721d8353b7f94054295",
    "html, stray less-than signs": "aa8118db92a1117efa47893e",
    "iso-2022-jp, declared": "ddda4fdab8ceef35ef8830d9",
    "lines of 100 KiB": "ca1799fba686d65cc500e74b",
    "message/delivery-status with a large block": "8a5c0097db155b8c51069871",
    "multipart/digest with a large text part": "28fbbff9c291aac1409217cb",
    "nested boundaries, lines of each": "40056636831afb0ea7f86ae2",
    "no transfer encoding": "08970cd496969c7ba20015c0",
    "one TNEF entity, binary": "c8b92d132326f67eae5207cd",
    "one line of 600 KiB": "5e34b64fc7cf836379efe0f0",
    "quoted-printable in a multipart": "82172157d1959b32a2859e78",
    "quoted-printable, an encoder's output": "33af03d9a8f475bdde27550c",
    "quoted-printable, bad escapes and trailing blanks": "ceb493d51eb526106ed91ecd",
    "quoted-printable, lines of 75": "fd4a8c185cb24e1b0288baed",
    "quoted-printable, short lines": "8a7d1e20c41d570c73deeace",
    "quoted-printable, soft breaks, lines of 75": "c66a620dfe869f3ecf0d3ab0",
    "quoted-printable, soft breaks, short lines": "3c7f24bb9da9b5fb282fbcd2",
    "shift_jis, declared": "e9548fbd67695c869f54280e",
    "short lines and a very long one": "fda6f82712725f11a17479d0",
    "two large parts, one empty between": "06a6eb897b78f0f24d19f572",
    "us-ascii declared, 8-bit bytes": "f31834ea91da81d2dbdfdf76",
    "utf-16 declared": "c777748da5369449e96d7ad2",
    "utf-8 declared, bytes that are not": "ee16bfa5b98dba664c5bb9b5",
    "windows-1252, declared": "3c101b57cdf5e91747938876",
    "x-uuencode declared": "2aa29336b2c03d00219e0401",
}


# --------------------------------------------------------------------------- #
# The byte identity of the reading
# --------------------------------------------------------------------------- #


def assert_reads_as_before(name: str, *, skeleton: bool = False) -> None:
    """The reading of the message ``name`` digests to what 172ca2f's did; with ``skeleton`` its
    skeleton is what it was too: there is one for the messages 172ca2f kept one for
    (``GOLDEN22_SKELETONS``), and it gives the message back."""
    raw = CORPUS[name]
    dump = reading_dump(raw)
    digest = digest_of(dump)
    kept = kept_skeleton(raw) if skeleton else None
    if GOLDEN_DIR:
        record(name, dump, digest)
        if skeleton and kept is not None:
            with open(Path(GOLDEN_DIR) / "skeletons.txt", "a", encoding="utf-8") as table:
                table.write(f"{name}|{kept}\n")
        return
    assert GOLDEN22, "the digests of 172ca2f have not been recorded"
    assert digest == GOLDEN22[name], f"{name}: {digest}"
    if skeleton:
        assert kept == GOLDEN22_SKELETONS.get(name), f"{name}: the skeleton: {kept}"


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_text_message_is_read_as_the_code_before_the_item_read_it(name: str) -> None:
    """Over the corpus (the five shapes, every line end, quoted-printable and base64 text, HTML, six
    charsets, how a part ends, boundary-like and header-like lines, very long lines, the iMIP and
    TNEF readers): everything a reading answers digests to what 172ca2f's did, and the skeleton
    that a read asked to keep makes is there where it was and gives the message back. (Passes on
    172ca2f, where the digests were recorded.)"""
    assert_reads_as_before(name, skeleton=True)


def small_pieces(monkeypatch: pytest.MonkeyPatch, piece: int, run: int) -> None:
    """The stream cut into pieces of ``piece`` bytes, and a run of text lines of ``run`` bytes or
    more: every message of the corpus has runs, and in every state of the parser."""
    monkeypatch.setattr(headerguard, "FEED_CHUNK_BYTES", piece)
    monkeypatch.setattr(headerguard, "_TEXT_RUN_BYTES", run, raising=False)


@pytest.mark.parametrize(("piece", "run"), [(1021, 96), (30011, 4096)])
@pytest.mark.parametrize("name", list(CORPUS))
def test_a_text_message_is_read_the_same_cut_in_other_pieces(
    name: str, piece: int, run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same digests, with the parser given the message in pieces of 1021 and 30011 bytes
    (primes, so that a piece ends in every place of a line) and runs of 96 and 4096 bytes or more.
    (Passes on 172ca2f: its pieces are the parser's own.)"""
    small_pieces(monkeypatch, piece, run)
    assert_reads_as_before(name)


class Taken:
    """How many runs of each kind a parse takes out of the stream."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.text = 0
        self.base64 = 0
        real_text = headerguard._Runs.add_text  # (the code before the item has none: it fails here)
        real_base64 = headerguard._Runs.add
        taken = self

        def add_text(runs: Any, *args: Any, **kwargs: Any) -> str:
            taken.text += 1
            return real_text(runs, *args, **kwargs)

        def add(runs: Any, *args: Any, **kwargs: Any) -> str:
            taken.base64 += 1
            return real_base64(runs, *args, **kwargs)

        monkeypatch.setattr(headerguard._Runs, "add_text", add_text)
        monkeypatch.setattr(headerguard._Runs, "add", add)


#: The messages of the corpus whose text is taken as runs of text lines, and how many at least, at
#: the pieces of the stream (64 KiB) and the size of a run the item chose (the parser reads the
#: first piece before it knows what it is reading, then runs follow in the next two).
TAKES_RUNS = [
    "A: the table's shape",
    "B: the table's shape",
    "C: the table's shape",
    "D: the table's shape",
    "E: the table's shape",
    "F: lines of one character",
    "A, bare LF",
    "A, lone CR",
    "quoted-printable, short lines",
    "quoted-printable, soft breaks, lines of 75",
    "html, lines of three characters",
    "Latin-1, declared",
    "A, every line looks like a header",
    "D, every line looks like a header",
    "8bit, hex lines (they look like base64)",
    "7bit declared, base64 text",
    "binary",
    "a large epilogue",
    # (a part that is no text keeps its lines as a text does)
    "a large part that is no text",
    # (so does a leaf of base64 whose lines are no base64, and one whose encoding says
    # base64 with a comment after it, which the lean reader reads as no base64 at all)
    "base64 declared, plain text",
    "base64 with a comment, plain text",
]


@pytest.mark.parametrize("name", TAKES_RUNS)
def test_the_lines_of_a_large_text_part_are_taken_out_of_the_stream(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines of these parts are runs: after the first piece of the stream a part is a few
    tokens, whatever the lines say (header-like lines, lines that look like base64, bare LF and lone
    CR). The first piece is read before the parser is known to be reading text, and a run of base64
    lines in it (lines of ``x`` look like some) is the only run of base64 lines there is. (Fails on
    172ca2f: there is no ``add_text`` to count with.)"""
    taken = Taken(monkeypatch)
    MessageReading.of(CORPUS[name], limits=DEFAULT_LIMITS)
    assert taken.text >= 2, (name, taken.text)
    assert taken.base64 <= 1, (name, taken.base64)


@pytest.mark.parametrize("name", ["base64 text"])
def test_a_part_that_is_base64_keeps_the_runs_it_had(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaf whose transfer encoding is the word base64 alone over lines that are runs of base64
    is read as it always was: its lines are taken as runs of base64 lines, and as no runs of text
    lines. (The two kinds are told apart by the header fields as they were stored, so that the
    parser reads no header it would not have read. Item 2-22b took the type out of it: a part that
    is no text, and is no base64, keeps its lines as runs like a text part, ``TAKES_RUNS``; item
    2-22c took the lines of base64 that are no runs of base64 into ``TAKES_RUNS`` too, and a
    transfer encoding that says base64 in another form: the lean reader decodes the part from
    the stretches of the message, or gives them as its bytes. Fails on 172ca2f: no
    ``add_text``.)"""
    taken = Taken(monkeypatch)
    MessageReading.of(CORPUS[name], limits=DEFAULT_LIMITS)
    assert taken.text == 0, (name, taken.text)


def test_a_text_of_lines_that_look_like_base64_is_no_base64() -> None:
    """The lines of ``x`` x 76 are base64 characters: the runs of base64 lines took them (3.0 x the
    message at the peak, with the lines given back as text). In a text part they are text.
    (Fails on 172ca2f: 4.7 x.)"""
    peak, reading = reading_peak(one_part(rows(X76 + b"\r\n", 4 * MIB), cte="8bit"))
    assert reading.parsed.body_text is not None
    assert peak <= 1.2, f"{peak:.2f} x"


# --------------------------------------------------------------------------- #
# The peaks of the reading, at 8 MiB (the size of the slot test's table)
# --------------------------------------------------------------------------- #


def reading_peak(raw: bytes) -> tuple[float, MessageReading]:
    """The most Python memory ``MessageReading.of(raw)`` held above what was held before it, in
    multiples of ``raw``, and the reading."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        reading = MessageReading.of(raw, limits=DEFAULT_LIMITS)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    return peak / len(raw), reading


def at_8_mib(make: Any) -> bytes:
    return make(8 * MIB)


#: shape -> (the message at a size, the most it may hold at its peak in multiples of the message,
#: what 172ca2f held). A bound is what the shape costs now, rounded up: 1 x for the text that is
#: kept (the characters), a second where the bytes are made again (a quoted-printable decode, an
#: HTML document read for its preview, the chunks of a body joined).
PEAKS: dict[str, tuple[Any, float, float]] = {
    "A one ascii part, lines of 3": (lambda n: shapes_of_the_table(n)["A"], 1.1, 14.89),
    "B one ascii part, lines of 76": (lambda n: shapes_of_the_table(n)["B"], 1.1, 4.72),
    "C beyond Latin-1, lines of 3": (lambda n: shapes_of_the_table(n)["C"], 2.0, 11.08),
    "D a multipart with a large part, lines of 3": (
        lambda n: shapes_of_the_table(n)["D"],
        2.1,
        15.88,
    ),
    "E the same, lines of 76": (lambda n: shapes_of_the_table(n)["E"], 2.1, 5.72),
    "F quoted-printable, lines of 3": (
        lambda n: one_part(rows(b"abc\r\n", n), cte="quoted-printable"),
        2.1,
        14.88,
    ),
    "G quoted-printable, lines of 75": (
        lambda n: one_part(rows(b"x" * 75 + b"\r\n", n), cte="quoted-printable"),
        2.1,
        4.72,
    ),
    "H quoted-printable, soft breaks, lines of 3": (
        lambda n: one_part(rows(b"abc=\r\n", n), cte="quoted-printable"),
        1.6,
        10.27,
    ),
    "I html, short lines": (
        lambda n: one_part(rows(b"<p>abc</p>\r\n", n), ctype="text/html"),
        2.1,
        6.13,
    ),
    "J html, lines of 76": (
        lambda n: one_part(rows(b"<p>" + b"w" * 68 + b"</p>\r\n", n), ctype="text/html"),
        2.1,
        3.01,
    ),
    "K bare LF, lines of 3": (lambda n: one_part(rows(b"abc\n", n), cte="8bit"), 1.1, 18.15),
    "L lone CR, lines of 3": (lambda n: one_part(rows(b"abc\r", n), cte="8bit"), 1.1, 18.15),
}


@pytest.mark.parametrize("shape", list(PEAKS))
def test_a_large_text_part_is_read_at_two_times_its_size_or_less(shape: str) -> None:
    """``MessageReading.of`` of 8 MiB of text holds at most the bound of its shape in multiples of
    the message (``PEAKS``): 14.9 x for lines of three characters was a line object for each of
    1.7 million lines and the text made again, and the preview built a piece for each of its
    words. The text (1 x) is made once from the message itself. (Fails on 172ca2f: each shape
    held the third figure of ``PEAKS``, to 0.01 x, in every run.)"""
    make, bound, before = PEAKS[shape]
    peak, reading = reading_peak(at_8_mib(make))
    assert reading.parsed.body_text or reading.parsed.body_html
    assert peak <= bound, f"{peak:.2f} x the message (it was {before:.2f} x before the item)"
    assert peak <= 2.85, "the target (3 x) with a margin of 5 %"


def test_the_text_a_reading_keeps_is_the_text_and_no_more() -> None:
    """What is alive after the reading is the characters of the body and no tree: the tokens, the
    view of the message and the lines of the first piece go with the tree, and what is left over
    is the garbage of the header objects that the collector has not yet found (under 5 % of the
    message, as for a message of photos). (Passes on 172ca2f: the kept memory was the same; it is
    the peak that fell.)"""
    gc.collect()
    tracemalloc.start(1)
    try:
        raw = shapes_of_the_table(4 * MIB)["A"]
        base = tracemalloc.get_traced_memory()[0]
        reading = MessageReading.of(raw, limits=DEFAULT_LIMITS)
        held = tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()
    body = reading.parsed.body_text
    assert body is not None and len(body) > 4 * MIB * 0.99
    assert len(body) <= held <= len(body) + 0.05 * len(raw), (held, len(body))


#: shape -> the most six messages of 2 MiB read at once may hold, in multiples of one message (6.3
#: and 6.7 x measured; 29.6 and 22.2 x on 172ca2f).
SIX_AT_ONCE = {"ascii": 6.7, "wide": 7.1}


@pytest.mark.parametrize("shape", list(SIX_AT_ONCE))
async def test_six_large_text_messages_read_at_once_cost_the_texts_they_keep(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 2-20's test of the slots (``test_data_slot.py``), with the runs of text lines
    on: six messages of 2 MiB that are one text part of short lines each, read at once as six DATA
    handlers read them (``read_and_check``, two in a slot at a time). A reading holds what it
    keeps, the characters of the text (1 x), so six cost the six texts and a little more, at most
    ``SIX_AT_ONCE`` x one message; they cost 29.6 x (ASCII) and 22.2 x (beyond Latin-1) when the
    parser held a line object for each line (two readings at their peak of 15 x and 11 x, and the
    other four kept). The bound of that test, 3 x one reading alone, cannot hold any more: alone
    is 1.1 x and 1.9 x. (Fails on 172ca2f.)"""
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())  # noqa: SLF001
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    together = await peak_of_readings([TEXT_SIZE] * 6, wide=shape == "wide")
    assert together / TEXT_SIZE <= SIX_AT_ONCE[shape], f"{together / TEXT_SIZE:.2f} x one message"
    await asyncio.to_thread(wait_for_trims)


# --------------------------------------------------------------------------- #
# Random messages: with runs of text lines and without
# --------------------------------------------------------------------------- #

BOUNDARY_LOOKALIKES = [b"--{b}", b"--{b}--", b"--{b}  ", b"--{b}x", b" --{b}", b"--{b}\t"]
LINES = [
    b"abc",
    b"a",
    b"x" * 76,
    b"hello world and then some more words",
    "café 日本語".encode(),
    b"\xe9\xff\x80",
    b"Subject: not a header",
    b"Key: value",
    b"From someone@example.com Mon Jan 1 00:00:00 2026",
    b" folded continuation",
    b"\tTabbed",
    b"-- ",
    b"--",
    b"---",
    b"-----BEGIN CERTIFICATE-----",
    b"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5",
    b"0123456789abcdef0123456789abcdef",
    b"=3D=E9 soft=",
    b"x\x00y",
    b"> quoted text here",
    b".",
    b"",
]
ENDS = [b"\r\n", b"\r\n", b"\r\n", b"\n", b"\r"]
TRANSFER_ENCODINGS = [
    None,
    None,
    None,
    "7bit",
    "8bit",
    "binary",
    "quoted-printable",
    "base64",
    "Base64",
    "x-uuencode",
    "base64 (c)",
    "=?us-ascii?q?base64?=",
    "bogus",
    "BASE64 ",
]
TYPES = [
    "text/plain",
    "text/plain; charset=utf-8",
    "text/html; charset=utf-8",
    "text/plain; charset=iso-8859-1",
    "text/plain; charset=iso-2022-jp",
    "text/plain; charset=x-unknown",
    "application/octet-stream",
    "text/calendar; method=REQUEST",
    "image/png",
]


def a_line(rng: random.Random, boundaries: list[bytes]) -> bytes:
    roll = rng.random()
    if roll < 0.06 and boundaries:
        return rng.choice(BOUNDARY_LOOKALIKES).replace(b"{b}", rng.choice(boundaries))
    if roll < 0.12:
        return b""
    if roll < 0.2:
        return rng.randbytes(rng.randint(1, 40))
    if roll < 0.24:
        return b"w" * rng.randint(200, 3000)
    return rng.choice(LINES)


def a_body(rng: random.Random, boundaries: list[bytes], size: int) -> bytes:
    out = bytearray()
    end = rng.choice(ENDS)
    mixed = rng.random() < 0.2
    dense = rng.random() < 0.3
    while len(out) < size:
        text = (
            rng.choice([b"abc", b"a", b"x" * 76, b"Key: v"]) if dense else a_line(rng, boundaries)
        )
        out += text + (rng.choice(ENDS) if mixed else end)
    if rng.random() < 0.25:
        del out[len(out) - len(end) :]
    return bytes(out)


def an_entity(rng: random.Random, boundaries: list[bytes], size: int, depth: int = 0) -> bytes:
    roll = rng.random()
    if depth < 2 and roll < 0.22:
        mark = b"IN%d" % rng.randint(0, 9)
        inside = [*boundaries, mark]
        parts = [an_entity(rng, inside, size // 2, depth + 1) for _ in range(rng.randint(1, 3))]
        preamble = rng.choice([b"", b"", a_body(rng, inside, rng.randint(1, 200))])
        epilogue = rng.choice([b"", b"", a_body(rng, boundaries, rng.randint(1, 3000))])
        close = b"--" + mark + b"--\r\n" if rng.random() < 0.9 else b""
        return (
            b'Content-Type: multipart/mixed; boundary="'
            + mark
            + b'"\r\n\r\n'
            + preamble
            + b"".join(b"--" + mark + b"\r\n" + part + b"\r\n" for part in parts)
            + close
            + epilogue
        )
    if depth < 2 and roll < 0.32:
        inner = head(seed=2).replace(b"Message-ID", b"X-Id") + an_entity(
            rng, boundaries, size, depth + 1
        )
        return b"Content-Type: message/rfc822\r\n\r\n" + inner
    if roll < 0.37:
        blocks = b"\r\n".join(
            b"Reporting-MTA: dns; x\r\nAction: failed\r\n"
            + a_body(rng, boundaries, rng.randint(1, size // 3 + 1))
            for _ in range(rng.randint(1, 3))
        )
        return b"Content-Type: message/delivery-status\r\n\r\n" + blocks
    headers = [f"Content-Type: {rng.choice(TYPES)}"]
    encoding = rng.choice(TRANSFER_ENCODINGS)
    if encoding:
        headers.append(f"Content-Transfer-Encoding: {encoding}")
    if rng.random() < 0.15:
        headers.append('Content-Disposition: attachment; filename="f.txt"')
    body = a_body(rng, boundaries, rng.randint(0, size))
    if rng.random() < 0.08:
        return "\r\n".join(headers).encode() + b"\r\n" + body  # no blank line after the headers
    return "\r\n".join(headers).encode() + b"\r\n\r\n" + body


def a_message(rng: random.Random, size: int) -> bytes:
    if rng.random() < 0.25:
        return head() + an_entity(rng, [], size, 2)
    parts = [an_entity(rng, [b"OUT"], size) for _ in range(rng.randint(1, 4))]
    preamble = rng.choice([b"", b"", a_body(rng, [b"OUT"], rng.randint(1, 500))])
    epilogue = rng.choice([b"", b"", a_body(rng, [], rng.randint(1, size))])
    close = b"--OUT--\r\n" if rng.random() < 0.9 else b""
    raw = (
        head()
        + b'Content-Type: multipart/mixed; boundary="OUT"\r\n\r\n'
        + preamble
        + b"".join(b"--OUT\r\n" + part + b"\r\n" for part in parts)
        + close
        + epilogue
    )
    if rng.random() < 0.1:
        raw = b"From mailer@example.com Mon Jan 1 00:00:00 2026\r\n" + raw
    return raw


def read_as_dump(raw: bytes) -> Any:
    return reading_dump(raw)


@pytest.mark.parametrize(("piece", "run"), [(257, 32), (700, 64), (4096, 256), (1500, 1)])
def test_a_generated_message_is_read_the_same_with_and_without_runs_of_text_lines(
    piece: int, run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generated messages (a text part, a multipart and a message in a message, delivery-status
    blocks, every transfer encoding and type, header-like, blank, boundary-like and 8-bit lines,
    every line end, a part that runs into its headers, a preamble and an epilogue) are read as
    everything a reading answers, with the switch off and on, cut in small pieces so that the
    parser meets the runs in every state it can be in. (The messages of the code before the item
    are the corpus's: ``GOLDEN22``. Fails on 172ca2f: no run is taken.)"""
    small_pieces(monkeypatch, piece, run)
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    taken = Taken(monkeypatch)
    rng = random.Random(piece * 31 + run)
    for _ in range(120):
        raw = a_message(rng, rng.choice([2000, 8000, 30000]))
        monkeypatch.setattr(headerguard, "TEXT_RUNS_ENABLED", True, raising=False)
        shared = read_as_dump(raw)
        monkeypatch.setattr(headerguard, "TEXT_RUNS_ENABLED", False, raising=False)
        plain = read_as_dump(raw)
        assert shared == plain, f"a message of {len(raw)} bytes is read differently"
    assert taken.text > 100, taken.text


# --------------------------------------------------------------------------- #
# The switch, the runs the self-test covers, a token that is left in a message
# --------------------------------------------------------------------------- #


def test_the_switch_turns_the_runs_of_text_lines_off_and_leaves_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``TEXT_RUNS_ENABLED`` off: no run of text lines is taken, the runs of base64 lines of a file
    still are, and the reading is the reading; the peak is the old one (the lines are line
    objects again). (Fails on 172ca2f: no switch, no ``add_text``.)"""
    taken = Taken(monkeypatch)
    monkeypatch.setattr(headerguard, "TEXT_RUNS_ENABLED", False)
    name = "a text part, a base64 file, a text part"
    assert reading_dump(CORPUS[name]) is not None
    assert (taken.text, taken.base64 > 0) == (0, True)
    assert_reads_as_before(name)
    assert_reads_as_before("D: the table's shape")
    assert taken.text == 0
    peak, _ = reading_peak(one_part(rows(b"abc\r\n", 2 * MIB), cte="8bit"))
    assert peak > 8, f"{peak:.2f} x: the lines are the parser's again"


def test_no_run_of_any_kind_is_taken_with_the_runs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """``RUNS_ENABLED`` off (what the self-test does when the standard library changed): the
    reading is the reading, with no run of either kind. (Fails on 172ca2f: no ``add_text``.)"""
    taken = Taken(monkeypatch)
    monkeypatch.setattr(headerguard, "RUNS_ENABLED", False)
    for name in ("A: the table's shape", "a text part, a base64 file, a text part"):
        assert_reads_as_before(name)
    assert (taken.text, taken.base64) == (0, 0)


def test_the_runs_of_text_lines_are_on_with_this_interpreter() -> None:
    """An upgrade of Python that changes what the runs of text lines lean on turns them off, once,
    at import (the self-test below): this is where that is seen, as a failure here, and not as a
    message that is read the long way for ever after. (Fails on 172ca2f: no such runs.)"""
    assert headerguard.TEXT_RUNS_ENABLED is True, (
        f"the runs of text lines are off with Python {sys.version.split()[0]}: "
        "headerguard._text_runs_work() found the standard library's feed parser changed"
    )
    assert headerguard._text_runs_work() is True


CHANGES_IN_WHAT_THE_TEXT_RUNS_LEAN_ON = {
    # (what a matcher IS no longer matters -- a closure runs on 3.13, and a wrapped
    # matcher that takes the same lines keeps the runs on: ``test_text_shapes.py`` -- but
    # a matcher that takes a line the stream thinks is text turns them off. Before 2-22b this entry
    # was a lambda that took the lines the matcher took: "not the feed parser's own".)
    "a matcher on the stack takes a line that has white space before the boundary": textwrap.dedent(
        """
        original = feedparser.BufferedSubFile.push_eof_matcher
        def push(self, matcher):
            original(self, lambda line: matcher(line.lstrip()))
        feedparser.BufferedSubFile.push_eof_matcher = push
        """
    ),
    "the loops that keep lines no longer iterate the input": textwrap.dedent(
        """
        feedparser.BufferedSubFile.__iter__ = lambda self: iter(self.readline, "")
        """
    ),
}


def import_headerguard_with(change: str) -> subprocess.CompletedProcess[str]:
    """``headerguard`` imported in a process of its own after ``change`` was made to the standard
    library's feed parser: it prints what its log said (warnings and up), ``RUNS_ENABLED`` and
    ``TEXT_RUNS_ENABLED``."""
    code = (
        "import email.feedparser as feedparser\n"
        + change
        + "\nimport logging, sys\n"
        + "logging.basicConfig(level=30, stream=sys.stdout, format='LOG %(message)s')\n"
        + "import pyexchangeserver.content.headerguard as headerguard\n"
        + "print('RUNS', headerguard.RUNS_ENABLED, 'TEXT', headerguard.TEXT_RUNS_ENABLED)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )


@pytest.mark.parametrize("change", list(CHANGES_IN_WHAT_THE_TEXT_RUNS_LEAN_ON))
def test_a_change_the_text_runs_lean_on_turns_them_off_at_import_and_the_others_stay(
    change: str,
) -> None:
    """The change is made before ``headerguard`` is imported, in a process of its own: importing
    it still works, the runs of text lines are off, the runs of base64 lines (which lean on less)
    are on, and the log says why, once. (Fails on 172ca2f: no such runs.)"""
    done = import_headerguard_with(CHANGES_IN_WHAT_THE_TEXT_RUNS_LEAN_ON[change])
    assert done.returncode == 0, done.stderr[-2000:]
    lines = done.stdout.strip().splitlines()
    assert lines[-1] == "RUNS True TEXT False", (change, lines)
    warnings = [line for line in lines if "runs of text lines" in line]
    assert len(warnings) == 1 and "TEXT_RUNS_ENABLED" in warnings[0], (change, lines)
    assert not [line for line in lines if "runs of base64 lines" in line], (change, lines)


def test_the_runs_of_text_lines_are_off_when_the_runs_are_and_say_nothing_more() -> None:
    """The change that turns the runs of base64 lines off turns off the other kind with them, and
    the log says what it always said, once. (Fails on 172ca2f: no such runs.)"""
    done = import_headerguard_with("del feedparser.BufferedSubFile.pushlines")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines() == ["RUNS False TEXT False"]
    done = import_headerguard_with(
        "def pushlines(self, lines):\n    raise RuntimeError('changed')\n"
        "feedparser.BufferedSubFile.pushlines = pushlines\n"
    )
    lines = done.stdout.strip().splitlines()
    assert lines[-1] == "RUNS False TEXT False"
    assert len([line for line in lines if "does not take runs of base64 lines" in line]) == 1
    assert not [line for line in lines if "runs of text lines" in line]


def test_the_runs_stay_on_when_the_standard_library_is_as_it_is() -> None:
    """The control of the tests above: nothing changed, both kinds are on, and nothing is logged.
    (Fails on 172ca2f: no such runs.)"""
    done = import_headerguard_with("")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines() == ["RUNS True TEXT True"]


def test_a_run_of_text_lines_left_in_a_message_is_a_mistake_and_the_message_is_read_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If a token of a run of text lines is still in the text of a leaf that does not keep it when
    the parse is over (a uuencoded leaf is given its text back at once where the streaming decode
    is off, ``STREAMING_UU``; so was a leaf inside a message before, though it keeps its
    runs now), the message is parsed again without runs, as it always was, and the reading is the
    reading. Here the leaf is not given its lines back. (Fails on 172ca2f: no runs, so no token, so
    no second read.)"""
    name = "x-uuencode declared"
    expected = reading_dump(CORPUS[name])
    with monkeypatch.context() as patch:
        patch.setattr(headerguard, "STREAMING_UU", False, raising=False)
        patch.setattr(headerguard.LeanMessage, "_with_lines", lambda self, text: text)
        with caplog.at_level(logging.WARNING, logger=headerguard.logger.name):
            got = reading_dump(CORPUS[name])
    assert got == expected
    assert any("read whole" in record.getMessage() for record in caplog.records)


def test_a_run_of_base64_lines_left_in_a_leaf_of_text_is_a_mistake_too(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The first piece of a message is read before the parser is known to be reading text, so a
    leaf of text can hold a run of base64 lines (lines of ``x`` look like some) with the runs of
    text lines that follow, and gives the first back when it keeps the others. If it did not, the
    token would be a mistake: the message is read again. (Fails on 172ca2f: no such leaf.)"""
    name = "B: the table's shape"
    expected = reading_dump(CORPUS[name])
    with monkeypatch.context() as patch:
        patch.setattr(headerguard._Runs, "give_base64_back", lambda self, text: text)
        with caplog.at_level(logging.WARNING, logger=headerguard.logger.name):
            got = reading_dump(CORPUS[name])
    assert got == expected
    assert any("read whole" in record.getMessage() for record in caplog.records)


def test_a_mark_that_is_in_the_message_is_not_used_for_runs_of_text_lines() -> None:
    """The mark that stands for a run is random for each parse and a message that holds it is
    parsed without runs of either kind. (Fails on 172ca2f: no ``text`` on the runs.)"""
    raw = b"X" * 70_000
    runs = headerguard._Runs.for_message(raw, DecodedMessage)
    assert runs is not None and runs.text is True
    skeleton = headerguard._Runs.for_message(raw, DecodedMessage, keep=True)
    assert skeleton is not None and skeleton.text is False, "a skeleton writes its tokens out"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard.secrets, "token_hex", lambda _n: "ab" * 8)
        fixed = b"\x00pyx-" + b"ab" * 8 + b"-"
        assert headerguard._Runs.for_message(b"Y" * 70_000 + fixed, DecodedMessage) is None


class WaitingParser:
    """What the stream asks of its parser: the entity it is reading (``_cur``), whose header fields
    are as the parser stored them (a plain ``Message`` keeps the text it is given)."""

    def __init__(self, *headers: tuple[str, str]) -> None:
        self._cur = Message()
        for name, value in headers:
            self._cur[name] = value


#: What a stream must be sure of before it takes lines out: each is undone in one stream, which then
#: gives the lines as they are. The stream is the stand-in of the parser waiting for the rest of the
#: text of a part (the last read an iteration, no header block, nothing queued, an entity that is no
#: message/* and no leaf of base64 alone (the transfer encoding is no condition otherwise: item
#: 2-22c), the matchers of the feed parser's own, the lines where the stream was told they are).
RUN_CONDITIONS: dict[str, Any] = {
    "the last read was a call to readline, a loop that scans for a boundary": (
        lambda stream: setattr(stream, "_iterating", False)
    ),
    "the parser is collecting the header block of an entity": (
        lambda stream: setattr(stream, "_heading", True)
    ),
    "lines are queued that the parser has not read": (
        lambda stream: stream._lines.append("queued\r\n")
    ),
    "the entity is a message/*": (
        lambda stream: setattr(stream, "_parser", WaitingParser(("Content-Type", "message/rfc822")))
    ),
    "the entity is base64": (
        lambda stream: setattr(
            stream, "_parser", WaitingParser(("Content-Transfer-Encoding", "Base64"))
        )
    ),
    "the type holds an encoded word": (
        lambda stream: setattr(
            stream, "_parser", WaitingParser(("Content-Type", "=?utf-8?q?text/plain?="))
        )
    ),
    "the parser cannot be asked which entity it reads": (
        lambda stream: setattr(stream, "_parser", None)
    ),
    "a matcher on the stack is not one of the feed parser's": (
        lambda stream: stream._eofstack.append(lambda line: None)
    ),
    "the lines are not where the stream was told they are": (
        lambda stream: setattr(stream, "_at", 7)
    ),
}


@pytest.mark.parametrize("condition", list(RUN_CONDITIONS))
def test_a_stream_takes_lines_out_only_when_every_condition_of_a_run_is_met(
    condition: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each condition the stream checks before it takes the lines of a piece out is needed: with
    them all met the lines are one token (that expands to them, line end and all), with any one of
    them not, the very list comes back. This is the stream alone; the generated messages show that
    the parser never lets them down together, and these show what each does (a mutant that skips
    one reads some message wrongly, or, for the type, takes the runs of base64 lines from a
    photo). (Fails on 172ca2f: a stream is not given the message.)"""
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    raw = rows(b"abc\r\n", 3 * headerguard._TEXT_RUN_BYTES)
    lines = raw.decode("ascii").splitlines(keepends=True)
    runs = headerguard._Runs.for_message(raw, DecodedMessage)
    assert runs is not None

    def ready() -> Any:
        stream = headerguard._RunSubFile(runs, raw)
        stream._parser = WaitingParser()
        stream._iterating, stream._heading = True, False
        return stream

    taken = ready()._taking_text(lines)
    assert len(taken) == 1, "the control: every condition met, one token"
    assert taken[0].startswith(runs.mark) and taken[0].endswith("\r\n")
    assert runs.expand(taken[0]) == raw.decode("ascii")

    stream = ready()
    RUN_CONDITIONS[condition](stream)
    assert stream._taking_text(lines) is lines
    if condition.startswith("the lines are not where"):
        assert stream._text is False, "and it takes no more, whatever comes"


def test_a_stream_keeps_a_short_stretch_as_lines_and_takes_the_blank_lines_before_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stretch shorter than ``_TEXT_RUN_BYTES`` is kept as the lines it is, and the blank lines
    that begin a longer one are part of it (they stayed lines up to there, "a part's
    first line is not taken alike when it is blank", and a body of blank lines was 26.6 x the
    message). (Fails on 172ca2f: a stream is not given the message.)"""
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    raw = b"\r\n\r\n" + rows(b"abc\r\n", 3 * headerguard._TEXT_RUN_BYTES)
    runs = headerguard._Runs.for_message(raw, DecodedMessage)
    assert runs is not None
    stream = headerguard._RunSubFile(runs, raw)
    stream._parser = WaitingParser()
    stream._iterating, stream._heading = True, False
    lines = raw.decode("ascii").splitlines(keepends=True)
    taken = stream._taking_text(lines)
    assert len(taken) == 1 and taken[0].startswith(runs.mark)
    assert runs.expand("".join(taken)) == raw.decode("ascii")
    short = lines[: headerguard._TEXT_RUN_BYTES // 5 - 10]
    assert stream._taking_text(short) is short


# --------------------------------------------------------------------------- #
# The leaf that keeps a run
# --------------------------------------------------------------------------- #


def lean_tree(raw: bytes) -> Any:
    return parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage)


def leaves_of(tree: Any) -> list[Any]:
    return [part for part in tree.walk() if not part.is_multipart()]


def test_a_leaf_that_keeps_runs_answers_as_the_stock_leaf_does() -> None:
    """The bytes a reader asks for are the stock leaf's, as often as it asks; asking does not make
    the text; the text, when asked for, is the stock leaf's and the leaf is a leaf of text from
    then on, whose bytes are still the same. (Fails on 172ca2f: a leaf keeps no runs.)"""
    raw = CORPUS["D: the table's shape"]
    lean, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    (note, big, small) = leaves_of(lean)
    (note_twin, big_twin, small_twin) = leaves_of(stock)
    assert big._text_pending and not note._text_pending and not small._text_pending
    assert big.get_payload(decode=True) == big_twin.get_payload(decode=True)
    assert big.get_payload(decode=True) == big_twin.get_payload(decode=True)
    assert big._text_pending, "the bytes were asked for, not the text"
    assert big.get_payload() == big_twin.get_payload()
    assert not big._text_pending
    assert big.get_payload(decode=True) == big_twin.get_payload(decode=True)
    assert big.get_payload() is big.get_payload(), "the text is made once"
    assert note.get_payload() == note_twin.get_payload() == "The notes follow."
    assert small.get_payload(decode=True) == small_twin.get_payload(decode=True)
    with pytest.raises(TypeError):
        big.get_payload(0)


def test_the_bytes_of_a_leaf_that_keeps_runs_are_a_view_of_the_message_itself() -> None:
    """No copy is made to read a text part of megabytes: the view is of ``raw``, and is its bytes
    from the blank line that ends the headers. (Fails on 172ca2f: no ``text_payload``.)"""
    raw = CORPUS["A: the table's shape"]
    (leaf,) = leaves_of(lean_tree(raw))
    view = leaf.text_payload()
    assert isinstance(view, memoryview) and view.obj is raw
    assert bytes(view) == raw[raw.index(b"\r\n\r\n") + 4 :]


def test_a_leaf_of_a_multipart_gives_the_bytes_without_the_line_break_of_its_boundary() -> None:
    """The parser takes the last line break off a part when the next boundary comes, after it set
    the text: the tokens are text, so the strip is made on them, and the bytes are those of the
    stock tree's leaf. (Fails on 172ca2f: no ``text_payload``.)"""
    raw = CORPUS["D: the table's shape"]
    lean, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    big, twin = leaves_of(lean)[1], leaves_of(stock)[1]
    assert bytes(big.text_payload()) == twin.get_payload(decode=True)
    assert not twin.get_payload(decode=True).endswith(b"\r\n\r\n")


def test_a_quoted_printable_leaf_and_a_uuencoded_one_give_the_decoded_bytes() -> None:
    """A quoted-printable leaf keeps its runs and its bytes are the decode of the stretch, as the
    standard library gives them; so does a uuencoded one (up to there it was the
    standard library's to decode and had its text at once), decoded from the stretch a line at a
    time. (Fails on 172ca2f: no ``text_payload``.)"""
    raw = CORPUS["quoted-printable, an encoder's output"]
    (leaf,) = leaves_of(lean_tree(raw))
    (twin,) = leaves_of(parse_bytes(raw, DEFAULT_POLICY))
    assert leaf._text_pending
    assert leaf.text_payload() == twin.get_payload(decode=True) == leaf.get_payload(decode=True)
    raw = CORPUS["x-uuencode declared"]
    (leaf,) = leaves_of(lean_tree(raw))
    (twin,) = leaves_of(parse_bytes(raw, DEFAULT_POLICY))
    assert leaf._text_pending
    assert leaf.text_payload() == twin.get_payload(decode=True) == leaf.get_payload(decode=True)
    assert leaf.get_payload() == twin.get_payload()
    assert not leaf._text_pending


def test_a_leaf_inside_a_message_keeps_its_runs_and_is_written_from_the_message() -> None:
    """A forwarded message is an attachment written out whole, and what is written is what the
    stock tree writes. Up to then nothing under a ``message/*`` kept runs (the text was made
    at once, and the generator cut it into a list of its lines to write it: 13.9 x the message);
    its leaves keep them now, as any leaf does, and ``as_bytes`` writes them from the message
    without making the text. (Fails on 172ca2f: a leaf there never keeps runs inside a message.)"""
    raw = CORPUS["a message/rfc822 with a large text part"]
    lean, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    lean_part = next(p for p in lean.walk() if p.get_content_type() == "message/rfc822")
    stock_part = next(p for p in stock.walk() if p.get_content_type() == "message/rfc822")
    (lean_inner,), (stock_inner,) = lean_part.get_payload(), stock_part.get_payload()
    assert any(part._text_pending for part in lean_inner.walk())
    assert lean_inner.as_bytes() == stock_inner.as_bytes()
    assert any(part._text_pending for part in lean_inner.walk()), "writing does not make the text"
    assert any(p._text_pending for p in lean_tree(CORPUS["D: the table's shape"]).walk())


def test_a_tree_with_a_leaf_that_keeps_runs_is_written_as_bytes_from_the_message() -> None:
    """The generator reads ``_payload`` itself and would write the tokens: ``as_bytes`` (and
    ``bytes()``) of a lean tree with such a leaf writes the leaf from the message (up to
    there such a tree refused to be written at all, and the one thing written was the embedded
    message of a forward, whose leaves kept no runs), and it is what the stock tree writes, the
    leaves still keeping their runs. ``as_string`` and ``str()`` still refuse, as they do for a
    leaf that let go of its text; they write what the stock tree writes once the leaves have their
    text. (Fails on 172ca2f: no leaf keeps runs.)"""
    raw = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 2)), text_entity(rows(b"def\r\n", SIZE // 2))
    )
    lean, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    assert [leaf._text_pending for leaf in leaves_of(lean)] == [True, True]
    assert lean.as_bytes() == bytes(lean) == stock.as_bytes()
    assert [leaf._text_pending for leaf in leaves_of(lean)] == [True, True]
    for write in (lean.as_string, lambda: str(lean)):
        with pytest.raises(LeanTreeError):
            write()
    for leaf in leaves_of(lean):
        leaf.get_payload()
    assert lean.as_bytes() == stock.as_bytes()
    assert lean.as_string() == stock.as_string()


def test_a_leaf_with_surrogates_gives_the_text_the_standard_library_gives() -> None:
    """A leaf with 8-bit bytes in it gives, asked for its text, the decode the standard library
    makes with the charset of the part (it re-reads the bytes with that charset), and the bytes it
    had: the same as the stock leaf's, as before the item. (Fails on 172ca2f: no leaf keeps
    runs.)"""
    for name in ("Latin-1, declared", "8-bit bytes in lines of three", "an unknown charset"):
        raw = CORPUS[name]
        (leaf,) = leaves_of(lean_tree(raw))
        (twin,) = leaves_of(parse_bytes(raw, DEFAULT_POLICY))
        assert leaf._text_pending, name
        assert leaf.get_payload(decode=True) == twin.get_payload(decode=True), name
        assert leaf.get_payload() == twin.get_payload(), name


# --------------------------------------------------------------------------- #
# The three functions of ``mime`` that came with the runs, against what they replaced
# --------------------------------------------------------------------------- #

WHITE = [
    " ",
    "\t",
    "\n",
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x1f",
    "\x85",
    "\xa0",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    "　",
]
LETTERS = ["a", "b", "word", "é", "日", "😀", "\x00", "​", "﻿", "\udc80", "-", "1"]


def old_preview(text: str, limit: int = 255) -> str:
    """``mime._preview`` as it was."""
    return re.sub(r"\s+", " ", text).strip()[:limit]


def test_the_preview_is_the_collapsed_start_of_the_text_whatever_the_text() -> None:
    """``_preview`` of a text is what it was, over generated texts (white space of every kind the
    regular expression knows, at the start, the end and in runs; characters that are none; texts
    shorter than the preview and a thousand times longer) and limits (the preview's, a few, none and
    negative). The new one reads a window of the start. (Passes on 172ca2f: it compares with a
    copy of the old function; the next test is the one that fails there.)"""
    rng = random.Random(22)
    for _ in range(1500):
        pieces = rng.choices(WHITE + LETTERS, k=rng.choice([0, 1, 5, 40, 300, 1000]))
        text = "".join(piece * rng.choice([1, 1, 1, 2, 7, 40]) for piece in pieces)
        for limit in (255, 255, 1, 10, 0, -3):
            assert mime._preview(text, limit) == old_preview(text, limit), (text[:80], limit)
    for text in (
        " " * 5000 + "start",
        "start" + " " * 5000 + "end",
        "\n" * 100_000,
        ("a " * 100_000)[:-1],
        " ".join(["w"] * 300) + " " * 4000,
        "x" * 300 + " ",
        " " + "y" * 255,
        " " + "y" * 254 + " ",
        "z" * 255 + " q",
    ):
        assert mime._preview(text) == old_preview(text), text[:40]


def test_the_preview_of_a_text_of_megabytes_is_not_built_of_the_text() -> None:
    """The preview of 8 MiB of short words holds a few hundred bytes more than it did before it
    began; the collapse of the whole text was 13 x the text. (Fails on 172ca2f: 13 x.)"""
    text = "ab\r\n" * (2 * MIB)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        preview = mime._preview(text)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert preview == old_preview(text[:5000])
    assert peak < 64 * KIB, peak


def old_join_plain(chunks: list[str]) -> str | None:
    """``mime._join_plain`` as it was."""
    if not chunks:
        return None
    text = chunks[0]
    for chunk in chunks[1:]:
        text += ("" if text.endswith("\n") or not text else "\n") + chunk
    return text


def test_the_chunks_of_a_body_are_joined_as_they_were() -> None:
    """``_join_plain``: a line break goes between two chunks unless the text so far ends with one
    or is empty, which is asked of the text so far (an empty chunk adds a break where one is
    wanted), over generated lists of chunks. (Passes on 172ca2f: it compares with a copy of it.)"""
    rng = random.Random(23)
    chunks = ["", "a", "a\n", "\n", "line1\nline2", "x\r\n", "\r", "\n\n", " ", "é\n"]
    for _ in range(5000):
        picked = [rng.choice(chunks) for _ in range(rng.randint(0, 6))]
        assert mime._join_plain(picked) == old_join_plain(picked), picked


def test_the_chunks_of_a_large_body_are_joined_in_one_allocation() -> None:
    """A note and a large text: the text made of both holds the large one once beside it, where
    ``text += separator + chunk`` made it twice. (Fails on 172ca2f: 3 x the chunk.)"""
    big = "x" * (4 * MIB)
    chunks = ["The notes follow.", big]
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        joined = mime._join_plain(chunks)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert joined == old_join_plain(chunks)
    assert peak <= 1.05 * len(big), f"{peak / len(big):.2f} x the chunk"


def test_a_text_is_decoded_a_piece_at_a_time_to_the_same_text_or_the_same_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_decoded``: UTF-8 text beyond ASCII is decoded in pieces to what ``bytes.decode`` gives,
    cut anywhere (the pieces here are 16 bytes), and refused where it refuses, over generated
    texts (every width of character, ASCII, bytes that are no UTF-8, a character cut in two at the
    end); every other charset and every small payload is decoded whole. (Fails on 172ca2f: no
    ``_decoded``.)"""
    monkeypatch.setattr(mime, "_DECODE_PIECE_BYTES", 16)
    rng = random.Random(24)
    alphabet = ["a", "z", " ", "\r\n", "é", "ß", "日", "語", "я", "😀", "\u0000", "퟿", ""]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
        payload = text.encode()
        if rng.random() < 0.2 and payload:
            payload = payload[: rng.randrange(len(payload))]  # cut in the middle of a character
        if rng.random() < 0.2:
            at = rng.randrange(len(payload) + 1)
            payload = (
                payload[:at]
                + rng.choice([b"\xff", b"\x80", b"\xc0\x80", b"\xed\xa0\x80"])
                + payload[at:]
            )
        for charset in ("utf-8", "UTF8", "utf_8", "latin-1", "ascii", "utf-8-sig"):
            for view in (payload, memoryview(payload)):
                try:
                    wanted: Any = payload.decode(charset, "strict")
                except UnicodeDecodeError:
                    wanted = UnicodeDecodeError
                try:
                    got: Any = mime._decoded(view, charset, "strict")
                except UnicodeDecodeError:
                    got = UnicodeDecodeError
                assert got == wanted, (payload, charset)
    with pytest.raises(LookupError):
        mime._decoded(b"x" * 64, "x-no-such-charset", "strict")
    with pytest.raises(LookupError):
        mime._decoded(b"x", "x-no-such-charset", "strict")


# --------------------------------------------------------------------------- #
# What the ways in store and send of a text message
# --------------------------------------------------------------------------- #

#: A text message of the paths below is about this big: the parser reads it in three pieces.
PATH_SIZE = 150 * KIB


def a_calendar_request_with_a_long_description(*, sender: str, to: str) -> bytes:
    organizer = ICS.replace(b"olivia@remote.example", sender.encode())
    return head(sender=sender, to=to) + text_entity(
        organizer + rows(b"x" * 70 + b"\r\n ", PATH_SIZE) + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        ctype="text/calendar; method=REQUEST; charset=utf-8",
    )


def a_large_body_and_a_winmail_dat(*, sender: str, to: str) -> bytes:
    stream = tb.tnef(tb.file_attachment("report.pdf", b"%PDF-1.4 report"))
    return head(sender=sender, to=to) + multipart(
        text_entity(rows(b"abc\r\n", PATH_SIZE)),
        entity(
            "Content-Type: application/ms-tnef; name=winmail.dat",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="winmail.dat"',
            body=base64.encodebytes(stream).replace(b"\n", b"\r\n"),
        ),
    )


#: shape -> the message, for a sender and the recipients.
PATH_SHAPES: dict[str, Any] = {
    "A": lambda **kw: one_part(rows(b"abc\r\n", PATH_SIZE), cte="8bit", **kw),
    "B": lambda **kw: one_part(rows(X76 + b"\r\n", PATH_SIZE), cte="8bit", **kw),
    "C": lambda **kw: one_part(rows(CJK + b"\r\n", PATH_SIZE), cte="8bit", **kw),
    "D": lambda **kw: in_multipart(rows(b"abc\r\n", PATH_SIZE), **kw),
    "quoted-printable, soft breaks": lambda **kw: one_part(
        rows(b"x" * 75 + b"=\r\n", PATH_SIZE), cte="quoted-printable", **kw
    ),
    "html": lambda **kw: one_part(rows(b"<b>\r\n", PATH_SIZE), ctype="text/html", **kw),
    "a Bcc": lambda **kw: (
        head(extra="Bcc: dan@remote.example\r\n", **kw)
        + text_entity(rows(b"abc\r\n", PATH_SIZE), cte="8bit")
    ),
    "a calendar request": a_calendar_request_with_a_long_description,
    "a winmail.dat": a_large_body_and_a_winmail_dat,
}

PATH_CASES: list[tuple[str, str]] = [
    *(
        ("inbound", shape)
        for shape in ("A", "B", "C", "D", "quoted-printable, soft breaks", "html")
    ),
    ("inbound", "a calendar request"),
    ("inbound", "a winmail.dat"),
    *(("smtp_587", shape) for shape in ("A", "C", "D", "a Bcc")),
    *(("eas_sendmail", shape) for shape in ("A", "B", "D")),
    *(("ews_sendonly", shape) for shape in ("A", "C", "D")),
    ("ews_sendandsave", "A"),
    ("ews_sendandsave", "quoted-printable, soft breaks"),
    ("ews_senditem", "A"),
    ("rule_forward", "A"),
    ("rule_redirect", "A"),
    ("rule_redirect", "D"),
]

#: (path, shape) -> the digest of what 172ca2f stored and sent (``sc.dump_world``: the wire message
#: and the queue, the rows of every copy, the answer, the refusals logged), recorded on a ``git
#: archive`` of it with ``PYX_GOLDEN_DIR``. (``ews_senditem`` was recorded again when a draft got
#: the time it is sent for its Date.)
GOLDEN22_PATHS: dict[tuple[str, str], str] = {
    ("eas_sendmail", "A"): "f493386bfa2ad3bc832194e5",
    ("eas_sendmail", "B"): "d47bc7b0ec07b8fbd4b6a971",
    ("eas_sendmail", "D"): "b6661802bdcf9a993e2b22f6",
    ("ews_sendandsave", "A"): "fa0caa43b30a60370bf06bfb",
    ("ews_sendandsave", "quoted-printable, soft breaks"): "ea92be671d2a61988e44c5a2",
    ("ews_senditem", "A"): "244e6250e13f7286ea9c65e2",
    ("ews_sendonly", "A"): "7bea5f0fd141af69fef64a0f",
    ("ews_sendonly", "C"): "ac7c07871672aafb68f6ddf5",
    ("ews_sendonly", "D"): "8e93de8756430103d3e95a1b",
    ("inbound", "A"): "835a9bc21482f55d0c146b04",
    ("inbound", "B"): "208c781c30a29de38202706e",
    ("inbound", "C"): "a1b750f2fa1890427693e41e",
    ("inbound", "D"): "fd1a897ff96682499a4b6372",
    ("inbound", "a calendar request"): "126428ca864cce2e21542e43",
    ("inbound", "a winmail.dat"): "7acc02b89a973467ce8bca6d",
    ("inbound", "html"): "845bdd7de5baa35e6915366d",
    ("inbound", "quoted-printable, soft breaks"): "addcef5f2f93483c2bcfe007",
    ("rule_forward", "A"): "2492ac00be2047400d912754",
    ("rule_redirect", "A"): "923aa4e00f965f89e9c9e2fd",
    ("rule_redirect", "D"): "5887ae8ec2b53b7824ddb030",
    ("smtp_587", "A"): "777ec0b2665fca295fdfde29",
    ("smtp_587", "C"): "f33b263b23244d7015e56283",
    ("smtp_587", "D"): "b99d2aeec8b1f0223ac4f662",
    ("smtp_587", "a Bcc"): "777ec0b2665fca295fdfde29",
}


async def run_text_case(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path on one text message, in a fresh world: the answer, the refusals logged and
    everything stored and queued."""
    from_outside = path in ("inbound", "rule_forward", "rule_redirect")
    raw = PATH_SHAPES[shape](
        sender=SENDER if from_outside else ALICE, to=BOB if from_outside else f"{BOB}, {CAROL}"
    )
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        result: dict[str, Any]
        try:
            if path == "inbound":
                result = await sc.inbound(env, raw)
            elif path == "rule_forward":
                result = await sc.inbound(env, raw, rule=(BOB, "forward", DAN))
            elif path == "rule_redirect":
                result = await sc.inbound(env, raw, rule=(BOB, "redirect", DAN))
            elif path == "smtp_587":
                result = await sc.smtp_submission(env, raw)
            elif path == "eas_sendmail":
                result = await sc.eas_sendmail(env, raw)
            elif path == "ews_sendonly":
                result = await sc.ews_createitem(env, raw)
            elif path == "ews_sendandsave":
                result = await sc.ews_createitem(env, raw, disposition="SendAndSaveCopy")
            elif path == "ews_senditem":
                result = await sc.ews_senditem(env, raw)
            else:  # pragma: no cover
                raise AssertionError(path)
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {**result, "logs": sorted(logs), **sc.dump_world(env.factory)}


@pytest.mark.parametrize(("path", "shape"), PATH_CASES, ids=[f"{p}: {s}" for p, s in PATH_CASES])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_what_is_stored_and_sent_of_a_text_message_is_what_172ca2f_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way in on text messages of 150 KiB (the five shapes, quoted-printable with soft
    breaks, HTML, a Bcc, a calendar request, a winmail.dat): the wire message and the queue, the
    rows of every copy (item, recipients, attachments, properties) and the answer the client got,
    digested; the digests are those of 172ca2f. (Passes on 172ca2f, where the digests were
    recorded.)"""
    result = await run_text_case(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        record(f"{path}: {shape}", result, digest, "golden_paths.txt")
        return
    assert GOLDEN22_PATHS, "the digests of 172ca2f have not been recorded"
    assert digest == GOLDEN22_PATHS[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_text_message_has_its_digest_and_every_digest_its_message() -> None:
    """A message added to the corpus without being recorded on 172ca2f fails here, and so does a
    digest whose message is gone. (Passes on 172ca2f once the tables are recorded.)"""
    assert set(GOLDEN22) == set(CORPUS)
    assert set(GOLDEN22_PATHS) == set(PATH_CASES)
