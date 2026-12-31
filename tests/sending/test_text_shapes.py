"""No text shape costs the reading more than 3 x the message.

Item 2-22 took the lines of a large text part out of the feed parser's stream, and the independent
review (``review-2-22-2-23-report.md``, F1) measured what it left: at 8 MiB, in multiples of the
message, a forwarded message whose text is large 13.9 x, a body of CRLFs 26.6 x, a multipart
preamble 11.8 x, a multipart with a second Content-Type 14.9 x -> 11.8 x (the shape counter was
"unsure" of it and the message was read again by compat32 with line objects), ``HeaderLimits.check``
of a multipart with 8 MiB of text 11.8 x, one 8 MiB line 5.3 x -> 6.3 x, 240 nested multiparts of
"--" lines 7.4 x -> 4.1 x at 1 MiB (13 s of CPU at 8 MiB). Any sender on port 25 chooses them.

The root causes, and what these tests pin:

* **The stream took a text only where the parser iterates the input, and only from the first
  non-blank line.** Blank lines are text like any other (``test_a_body_of_blank_lines...``); the
  preamble of a multipart is read by ``readline`` and is taken from the state the parser is in
  (``test_the_preamble...``), up to the first line that the multipart's own matcher or one of the
  stack takes, which is asked of the standard library (``_boundary_matcher``) and never guessed.
* **A message inside a message kept the text of its parts at once**, and ``mime._attachment``
  wrote it out with the generator, which cuts a text into a list of its lines (13.9 x). Its leaves
  keep their runs now, and ``as_bytes`` writes them from the message a piece at a time
  (``test_a_forwarded_message...``). Nothing else needs the embedded message whole: the calendar
  reader never descends into a ``message/rfc822`` (``message/partial`` is read through the
  leaf's bytes), the TNEF finders read attachments, a Sent copy is made of the wire message.
* **The structure check made line objects of everything** (``HeaderLimits.check``, and the second
  parse of a message the counter was unsure of). It takes the text of a part out of the stream too
  (``test_the_structure_check...``). A second ``Content-Type`` is no doubt of the counter any more:
  every reader asks the entity for its first field (``test_a_second_content_type...``).
* **The input held a line of megabytes four bytes a character** and compared it with the message
  as one encoded copy (``test_a_line_of_megabytes...``).
* **The self-test did not cover a preamble or a line read back, and turned the runs off on 3.13**,
  where the boundary matcher is a closure: matchers are recorded when the parser pushes them and
  asked what they take, never taken apart (``test_the_self_test...``, ``test_python_3_13...``).
* **Only the lines of a ``text/*`` or ``multipart/*`` part were taken**, so that a part of any
  other type that a sender chose (``application/octet-stream``, 7bit, lines of three characters)
  cost 11.8 x. Found by measuring the shapes the review did not list; a part's bytes are the
  message's own stretch whatever its type is (``test_the_lines_of_a_part_that_is_no_text...``).
  A part that declares base64 and is none keeps its lines (12.8 x, measured and left: below).

Left as they were, measured at 8 MiB: a leaf that declares base64 and holds lines that are not
base64 (``Content-Transfer-Encoding: base64`` over plain text: 12.8 x; the same for base64 that is
wrapped at irregular widths), because the lean reader decodes it from runs of base64 lines, a
different path from the text runs'; and a multipart that declares base64 (2.0 x, within the target).

Each test says whether it fails on 6bfbeea (the code before the item). The digests of
``GOLDEN22B`` were recorded on a ``git archive`` of 6bfbeea with ``PYX_GOLDEN_DIR`` (see
``test_text_parts.py`` for how); ``GOLDEN22B_PATHS`` is the same for what four ways in
store and send of a few of these shapes.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import email.generator
import gc
import hashlib
import inspect
import io
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

import one_reading_scenarios as sc
import tnef_builder as tb
from pyexchangeserver.content import headerguard, mime
from pyexchangeserver.content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    HeaderLimits,
    MessageLimitError,
    parse_bytes,
)
from pyexchangeserver.content.reading import MessageReading
from sending.test_one_reading_parity import (
    at_the_door,
    c7ece7f_check,
    read_for_the_door,
)
from sending.test_one_reading_parity import (
    old_checks as the_old_checks,  # noqa: F401 (a fixture: the sizes of the old check's runs)
)
from sending.test_text_parts import (
    CJK,
    ICS,
    KIB,
    MIB,
    SIZE,
    X76,
    Taken,
    digest_of,
    entity,
    head,
    in_multipart,
    kept_skeleton,
    lean_tree,
    multipart,
    one_part,
    reading_dump,
    reading_peak,
    rows,
    small_pieces,
    text_entity,
)

#: ``PYX_GOLDEN_DIR=<dir>`` records the digests of this file instead of asserting them.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #

#: The length at which the input leaves a partial line out of the standard library's ``StringIO``
#: (``headerguard._LONG_PARTIAL``; the code before the item has none).
LONG_PARTIAL = 256 * KIB
#: The header block of a message inside a message.
INNER = head(seed=2).replace(b"Message-ID", b"X-Id")
#: Lines that begin like the boundary ``B0`` and are none (and a few that are not boundary lines of
#: any multipart): a preamble that holds them is read up to the first line that IS one.
LOOK = b"--B0x\r\n--B0-\r\n--b0\r\n -- B0\r\n--\r\n---B0\r\n--B\r\n"
BLANKS = rows(b"\r\n")
NOTE = text_entity(b"see the forward")


def forwarded(inner: bytes, *, attached: bool = True) -> bytes:
    """A ``message/rfc822`` part that holds the message ``inner`` (a header block and a body)."""
    headers = ["Content-Type: message/rfc822"]
    if attached:
        headers.append("Content-Disposition: attachment")
    return entity(*headers, body=inner)


def forward_of(inner_body: bytes, **kwargs: Any) -> bytes:
    """A note and a forwarded message whose body is ``inner_body``: a text part by default."""
    return head() + multipart(NOTE, forwarded(INNER + inner_body), **kwargs)


def twice(raw: bytes, boundary: bytes = b"B0") -> bytes:
    """``raw`` (a multipart made by :func:`head` and :func:`multipart`) with a second Content-Type
    field in the header block of the message, written after the first."""
    return raw.replace(
        b'Content-Type: multipart/mixed; boundary="' + boundary + b'"\r\n',
        b'Content-Type: multipart/mixed; boundary="'
        + boundary
        + b'"\r\nContent-Type: text/plain\r\n',
        1,
    )


def piece_edge(tail: bytes, *, cr_at: int = 65535) -> bytes:
    """A message whose text has a line end that begins at byte ``cr_at`` of the message, which is
    the end of the first piece of the stream at 65536: the carriage return of a CRLF, a lone CR or
    a line feed, by what ``tail`` begins with."""
    top = head() + b"Content-Type: text/plain\r\n\r\n"
    return top + b"x" * (cr_at - len(top)) + tail


def corpus22b() -> dict[str, bytes]:
    c: dict[str, bytes] = {}
    # --- a message inside a message: the text of its parts
    c["forward: lines of three"] = forward_of(text_entity(rows(b"abc\r\n"), cte="8bit"))
    c["forward: the whole message is the forward"] = head() + forwarded(
        INNER + text_entity(rows(b"abc\r\n"))
    )
    c["forward: lines of 76"] = forward_of(text_entity(rows(X76 + b"\r\n"), cte="8bit"))
    c["forward: beyond Latin-1"] = forward_of(text_entity(rows(CJK + b"\r\n"), cte="8bit"))
    c["forward: html"] = forward_of(text_entity(rows(b"<p>abc</p>\r\n"), ctype="text/html"))
    c["forward: quoted-printable"] = forward_of(
        text_entity(rows(b"x" * 75 + b"=\r\n"), cte="quoted-printable")
    )
    c["forward: quoted-printable, an encoder's output"] = forward_of(
        text_entity(rows(b"caf=C3=A9 =3D x\r\n"), cte="quoted-printable")
    )
    c["forward: uuencoded"] = forward_of(
        text_entity(b"begin 644 f.txt\r\n" + rows(b"-86)C\r\n") + b"`\r\nend\r\n", cte="x-uuencode")
    )
    c["forward: base64 text"] = forward_of(
        text_entity(
            base64.encodebytes(rows("Grüße ☃ café\r\n".encode(), SIZE * 3 // 4)).replace(
                b"\n", b"\r\n"
            ),
            cte="base64",
        )
    )
    c["forward: bare LF"] = forward_of(text_entity(rows(b"abc\n"), cte="8bit"))
    c["forward: lone CR"] = forward_of(text_entity(rows(b"abc\r"), cte="8bit"))
    c["forward: line ends mixed"] = forward_of(
        text_entity(rows(b"abc\r\ndef\nghi\rjkl\r\n"), cte="8bit")
    )
    c["forward: Latin-1 bytes, declared"] = forward_of(
        text_entity(
            rows("café résumé Åse\r\n".encode("latin-1")),
            ctype="text/plain; charset=iso-8859-1",
            cte="8bit",
        )
    )
    c["forward: 8-bit bytes, an unknown charset"] = forward_of(
        text_entity(
            rows("café\r\n".encode("latin-1")), ctype="text/plain; charset=x-unknown", cte="8bit"
        )
    )
    c["forward: 8-bit bytes in lines of three"] = forward_of(
        text_entity(rows(b"\xe9\xff\x80\r\n"), cte="8bit")
    )
    c["forward: NUL bytes"] = forward_of(text_entity(rows(b"a\x00b\r\n"), cte="8bit"))
    c["forward: blank lines first"] = forward_of(
        text_entity(b"\r\n\r\n" + rows(b"abc\r\n"), cte="8bit")
    )
    c["forward: nothing but blank lines"] = forward_of(text_entity(BLANKS, cte="8bit"))
    c["forward: no line end at the end"] = forward_of(
        text_entity(rows(b"abc\r\n")[:-2], cte="8bit")
    )
    c["forward: an empty text"] = forward_of(text_entity(b"", cte="8bit"))
    c["forward: the header block runs into the text"] = forward_of(
        b"Content-Type: text/plain\r\n" + rows(X76 + b"\r\n")
    )
    c["forward: lines that look like boundaries"] = forward_of(
        text_entity(rows(b"abc\r\n--B0\r\n--B0--\r\n--\r\n"), cte="8bit")
    )
    c["forward: signatures and rules"] = forward_of(
        text_entity(rows(b"text\r\n-- \r\nname\r\n---\r\n"), cte="8bit")
    )
    c["forward: a multipart of a text and a page"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(rows(b"abc\r\n", SIZE // 2)),
                text_entity(rows(b"<b>x</b>\r\n", SIZE // 2), ctype="text/html"),
                boundary="IN",
                subtype="alternative",
            )
        ),
    )
    c["forward: a multipart with a preamble and an epilogue"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                text_entity(b"inner two"),
                boundary="IN",
                preamble=rows(b"abc\r\n", SIZE // 2),
                epilogue=rows(b"def\r\n", SIZE // 2),
            )
        ),
    )
    c["forward: a forward in a forward"] = head() + multipart(
        NOTE,
        forwarded(INNER + forwarded(INNER + text_entity(rows(b"abc\r\n")), attached=False)),
    )
    c["forward: three deep"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                forwarded(INNER + forwarded(INNER + text_entity(rows(b"abc\r\n"))), attached=False),
                text_entity(rows(b"def\r\n", SIZE // 4)),
                boundary="IN",
            )
        ),
    )
    c["forward: a text beside a photo"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(rows(b"abc\r\n", SIZE // 2)),
                entity(
                    "Content-Type: image/jpeg",
                    "Content-Transfer-Encoding: base64",
                    'Content-Disposition: attachment; filename="a.jpg"',
                    body=base64.encodebytes(random.Random(7).randbytes(SIZE // 3)).replace(
                        b"\n", b"\r\n"
                    ),
                ),
                boundary="IN",
            )
        ),
    )
    c["forward: a large text, then a photo, in the message"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 2)),
        forwarded(INNER + text_entity(rows(b"def\r\n", SIZE // 2))),
        entity(
            "Content-Type: image/jpeg",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="b.jpg"',
            body=base64.encodebytes(random.Random(8).randbytes(SIZE // 4)).replace(b"\n", b"\r\n"),
        ),
    )
    c["forward: a calendar part inside"] = forward_of(
        text_entity(
            ICS + rows(b"x" * 70 + b"\r\n ", SIZE) + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
            ctype="text/calendar; method=REQUEST; charset=utf-8",
        )
    )
    stream = tb.tnef(tb.file_attachment("report.pdf", b"%PDF-1.4 report"))
    c["forward: a winmail.dat inside, and a large text"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(rows(b"abc\r\n")),
                entity(
                    "Content-Type: application/ms-tnef; name=winmail.dat",
                    "Content-Transfer-Encoding: base64",
                    body=base64.encodebytes(stream).replace(b"\n", b"\r\n"),
                ),
                boundary="IN",
            )
        ),
    )
    c["forward: in a digest (the default type of a part is a message)"] = head() + multipart(
        b"Subject: one\r\n\r\n" + rows(b"abc\r\n"),
        entity("Content-Type: text/plain", body=rows(b"def\r\n", SIZE // 4)),
        subtype="digest",
    )
    c["forward: message/global"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: message/global", body=INNER + text_entity(rows(b"abc\r\n"), cte="8bit")
        ),
    )
    c["forward: a calendar part inside a message/partial"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: message/partial; id=x; number=1",
            body=text_entity(
                ICS
                + rows(b"x" * 70 + b"\r\n ", SIZE // 2)
                + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
                ctype="text/calendar; method=REQUEST; charset=utf-8",
            ),
        ),
    )
    c["forward: a block of delivery-status with a large text"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: message/delivery-status",
            body=b"Reporting-MTA: dns; x\r\nAction: failed\r\nxx\r\n"
            + rows(b"abc\r\n")
            + b"\r\n\r\nAction: delayed\r\n",
        ),
    )
    c["forward: a header word to defang"] = head(
        extra="X-Note: =?utf-8?q?a=0D=0Ab?=\r\n"
    ) + multipart(NOTE, forwarded(INNER + text_entity(rows(b"abc\r\n"), cte="8bit")))
    c["forward: a second Content-Type in the forward"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + b"Content-Type: text/plain\r\nContent-Type: multipart/mixed\r\n\r\n"
            + rows(b"abc\r\n")
        ),
    )
    # --- blank lines
    c["blanks: CRLF only"] = one_part(BLANKS, cte="8bit")
    c["blanks: LF only"] = one_part(rows(b"\n"), cte="8bit")
    c["blanks: CR only"] = one_part(rows(b"\r"), cte="8bit")
    c["blanks: line ends mixed"] = one_part(rows(b"\r\n\n\r\r\n"), cte="8bit")
    c["blanks: then text"] = one_part(BLANKS + rows(b"abc\r\n"), cte="8bit")
    c["blanks: text, then blanks"] = one_part(rows(b"abc\r\n") + BLANKS, cte="8bit")
    c["blanks: alternating with text"] = one_part(rows(b"\r\nabc\r\n"), cte="8bit")
    c["blanks: with a space on each"] = one_part(rows(b" \r\n"), cte="8bit")
    c["blanks: in a part of a multipart"] = in_multipart(BLANKS)
    c["blanks: in a part, then a boundary"] = in_multipart(BLANKS + b"--B0\r\n" + BLANKS)
    c["blanks: in an epilogue"] = head() + multipart(NOTE, epilogue=BLANKS)
    c["blanks: an epilogue that begins with blank lines"] = head() + multipart(
        NOTE, epilogue=b"\r\n\r\n" + rows(b"abc\r\n")
    )
    c["blanks: in a preamble"] = head() + multipart(NOTE, preamble=BLANKS)
    c["blanks: a quoted-printable text"] = one_part(BLANKS, cte="quoted-printable")
    c["blanks: an html text"] = one_part(BLANKS, ctype="text/html")
    c["blanks: in a block of delivery-status"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: message/delivery-status",
            body=b"Reporting-MTA: dns; x\r\n\r\nAction: failed\r\nxx\r\n" + rows(b"abc\r\n"),
        ),
    )
    c["blanks: no headers, a body of blank lines"] = b"\r\n" + BLANKS
    # --- the preamble
    c["preamble: lines of three"] = head() + multipart(NOTE, preamble=rows(b"abc\r\n"))
    c["preamble: lines of 76"] = head() + multipart(NOTE, preamble=rows(X76 + b"\r\n"))
    c["preamble: beyond Latin-1"] = head() + multipart(NOTE, preamble=rows(CJK + b"\r\n"))
    c["preamble: bare LF"] = head() + multipart(NOTE, preamble=rows(b"abc\n"))
    c["preamble: lone CR"] = head() + multipart(NOTE, preamble=rows(b"abc\r"))
    c["preamble: lines that begin like the boundary"] = head() + multipart(
        NOTE, preamble=rows(b"abc\r\n" + LOOK, SIZE)
    )
    c["preamble: lookalikes in every line"] = head() + multipart(
        NOTE, preamble=rows(b"--B0x\r\n", SIZE)
    )
    c["preamble: header-like lines"] = head() + multipart(NOTE, preamble=rows(b"Key: value\r\n"))
    c["preamble: lines that look like base64"] = head() + multipart(
        NOTE, preamble=rows(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n")
    )
    c["preamble: unix-from lines"] = head() + multipart(
        NOTE, preamble=rows(b"From someone@example.com Mon Jan  1\r\n")
    )
    c["preamble: 8-bit bytes"] = head() + multipart(NOTE, preamble=rows(b"\xe9\xff\x80\r\n"))
    c["preamble: the boundary line has blanks after it"] = head() + multipart(
        text_entity(b"one"), preamble=rows(b"abc\r\n")
    ).replace(b"--B0\r\n", b"--B0 \t \r\n", 1)
    c["preamble: the boundary line has no line end"] = (
        head()
        + b'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        + rows(b"abc\r\n")
        + b"--B0"
    )
    c["preamble: only the closing boundary follows"] = (
        head()
        + b'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        + rows(b"abc\r\n")
        + b"--B0--\r\n"
    )
    c["preamble: the message ends in it"] = (
        head() + b'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n' + rows(b"abc\r\n")
    )
    c["preamble: two boundary lines in a row after it"] = head() + multipart(
        NOTE, preamble=rows(b"abc\r\n")
    ).replace(b"--B0\r\n", b"--B0\r\n--B0\r\n", 1)
    c["preamble: an empty boundary"] = (
        head()
        + b'Content-Type: multipart/mixed; boundary=""\r\n\r\n'
        + rows(b"abc\r\n--x\r\n")
        + b"--\r\nContent-Type: text/plain\r\n\r\ninside\r\n----\r\n"
    )
    c["preamble: a boundary of a few characters"] = head() + multipart(
        NOTE, boundary="a--b", preamble=rows(b"abc\r\n--a--c\r\n--a-\r\n", SIZE)
    )
    c["preamble: a boundary with a space and an equal sign"] = head() + multipart(
        NOTE, boundary="a b=c", preamble=rows(b"abc\r\n--a b\r\n--a b=d\r\n", SIZE)
    )
    c["preamble: a folded boundary"] = (
        head()
        + b"Content-Type: multipart/mixed;\r\n boundary=B0\r\n\r\n"
        + rows(b"abc\r\n")
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n"
    )
    c["preamble: an RFC 2231 boundary"] = (
        head()
        + b"Content-Type: multipart/mixed; boundary*=us-ascii''B0\r\n\r\n"
        + rows(b"abc\r\n")
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n"
    )
    c["preamble: a quoted boundary with an escape"] = (
        head()
        + b'Content-Type: multipart/mixed; boundary="B\\"0"\r\n\r\n'
        + rows(b'abc\r\n--B\\"0x\r\n')
        + b'--B"0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B"0--\r\n'
    )
    c["preamble: in a signed message"] = head() + multipart(
        NOTE, subtype="signed", preamble=rows(b"abc\r\n")
    )
    c["preamble: in a digest"] = head() + multipart(
        b"Subject: one\r\n\r\ntext", subtype="digest", preamble=rows(b"abc\r\n")
    )
    c["preamble: a multipart inside a multipart"] = head() + multipart(
        NOTE,
        multipart(NOTE, boundary="IN", preamble=rows(b"abc\r\n")),
    )
    c["preamble: the outer boundary ends the inner preamble"] = head() + multipart(
        multipart(
            NOTE,
            boundary="IN",
            preamble=rows(b"abc\r\n", SIZE // 2) + b"--OUT\r\n" + rows(b"def\r\n"),
        ),
        text_entity(b"after"),
        boundary="OUT",
    )
    c["preamble: the inner boundary line ends the inner preamble"] = head() + multipart(
        NOTE,
        multipart(
            text_entity(b"inner one"),
            boundary="IN",
            preamble=rows(b"abc\r\n", SIZE // 2) + b"--IN-x\r\n--IN \r\n" + rows(b"def\r\n"),
        ),
        boundary="OUT",
    )
    c["preamble: lookalikes of each level"] = head() + multipart(
        multipart(
            NOTE,
            boundary="IN",
            preamble=rows(b"abc\r\n--OUTx\r\n--INx\r\n--OUT-\r\n", SIZE),
        ),
        text_entity(b"after"),
        boundary="OUT",
    )
    c["preamble: a multipart in a forward"] = head() + multipart(
        NOTE,
        forwarded(
            INNER + multipart(NOTE, boundary="IN", preamble=rows(b"abc\r\n"), epilogue=b"end")
        ),
    )
    c["preamble: in a block of delivery-status"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: message/delivery-status",
            body=b"Reporting-MTA: dns; x\r\n\r\n"
            + b'Content-Type: multipart/mixed; boundary="B1"\r\n\r\n'
            + rows(b"abc\r\n")
            + b"\r\nAction: failed\r\n",
        ),
    )
    c["preamble: a preamble of 4095 and one of 4097 bytes"] = head() + multipart(
        multipart(NOTE, boundary="IN", preamble=b"y" * 4093 + b"\r\n"),
        multipart(NOTE, boundary="IN2", preamble=b"y" * 4095 + b"\r\n"),
        rows(b"abc\r\n", SIZE // 2),
    )
    c["preamble: the inner multipart has the boundary of the outer one"] = head() + multipart(
        multipart(NOTE, boundary="B0", preamble=rows(b"abc\r\n--B0x\r\n", SIZE // 2)),
        text_entity(b"after"),
    )
    c["preamble: a boundary with the characters of a pattern"] = head() + multipart(
        NOTE, boundary="a.b+c(d)[e]{2}|f^$", preamble=rows(b"abc\r\n--a.b+c(d)[e]{2}|x\r\n", SIZE)
    )
    c["preamble: a boundary with 8-bit characters"] = (
        head()
        + 'Content-Type: multipart/mixed; boundary="é"\r\n\r\n'.encode()
        + rows("abc\r\n--éx\r\n".encode(), SIZE)
        + "--é\r\nContent-Type: text/plain\r\n\r\nx\r\n--é--\r\n".encode()
    )
    c["preamble: the multipart declares base64"] = head() + (
        b'Content-Type: multipart/mixed; boundary="B0"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + rows(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n")
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n"
    )
    c["preamble: every line end is a lone CR"] = (
        head() + multipart(NOTE, preamble=rows(b"abc\r\n--B0x\r\n"))
    ).replace(b"\r\n", b"\r")
    c["preamble: every line end is a lone LF"] = (
        head() + multipart(NOTE, preamble=rows(b"abc\r\n--B0x\r\n"))
    ).replace(b"\r\n", b"\n")
    c["preamble: seventy multiparts with a boundary each"] = head() + multipart(
        *[
            multipart(NOTE, boundary=f"IN{n}", preamble=rows(b"abc\r\n", 5 * KIB))
            for n in range(70)
        ],
    )
    # --- the epilogue
    c["epilogue: lines of three"] = head() + multipart(NOTE, epilogue=rows(b"abc\r\n"))
    c["epilogue: lookalikes"] = head() + multipart(NOTE, epilogue=rows(b"abc\r\n" + LOOK))
    c["epilogue: of a multipart that another part follows"] = head() + multipart(
        multipart(NOTE, boundary="IN", epilogue=rows(b"abc\r\n", SIZE // 2)),
        text_entity(b"after"),
        boundary="OUT",
    )
    c["epilogue: of the last part, then the closing boundary"] = head() + multipart(
        multipart(NOTE, boundary="IN", epilogue=rows(b"abc\r\n", SIZE // 2)),
        boundary="OUT",
    )
    c["epilogue: no line end after the closing boundary"] = (
        head() + multipart(NOTE).removesuffix(b"\r\n") + rows(b"abc\r\n")
    )
    c["epilogue: a lone CR after the closing boundary"] = (
        head() + multipart(NOTE).removesuffix(b"\r\n") + b"\r" + rows(b"abc\r\n")
    )
    # --- a second Content-Type
    c["two types: a multipart, then a text"] = twice(
        head() + multipart(text_entity(rows(b"abc\r\n")))
    )
    c["two types: a text, then a multipart"] = head() + (
        b'Content-Type: text/plain\r\nContent-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        + rows(b"abc\r\n--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n")
    )
    c["two types: two multiparts, the second has the boundary the parts use"] = (
        head()
        + b'Content-Type: multipart/mixed; boundary="B1"\r\n'
        + b'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        + b"--B0\r\nContent-Type: text/plain\r\n\r\n"
        + rows(b"abc\r\n")
        + b"\r\n--B0--\r\n"
    )
    c["two types: in a part"] = head() + multipart(
        b"Content-Type: text/plain\r\nContent-Type: multipart/mixed\r\n\r\n" + rows(b"abc\r\n"),
    )
    c["two types: in a nested multipart"] = head() + multipart(
        twice(multipart(text_entity(rows(b"abc\r\n")), boundary="IN"), b"IN"),
    )
    c["two types: three of them"] = twice(
        head() + multipart(text_entity(rows(b"abc\r\n")))
    ).replace(
        b"Content-Type: text/plain\r\n",
        b"Content-Type: text/plain\r\nContent-Type: application/octet-stream\r\n",
        1,
    )
    c["two types: a large preamble"] = twice(head() + multipart(NOTE, preamble=rows(b"abc\r\n")))
    c["two types: the entity limit"] = twice(
        head() + multipart(*[text_entity(b"x")] * 9, preamble=b"")
    )
    # --- lines of megabytes, and where a piece ends
    c["lines: one of 600 KiB"] = one_part(b"z" * (600 * KIB), cte="8bit")
    c["lines: one of 600 KiB and a line end"] = one_part(b"z" * (600 * KIB) + b"\r\n", cte="8bit")
    c["lines: one of 600 KiB in a part"] = in_multipart(b"z" * (600 * KIB))
    c["lines: one of 600 KiB of html"] = one_part(
        b"<html><body>" + b"<p>w</p>" * (75 * KIB) + b"</body></html>", ctype="text/html"
    )
    c["lines: one just under the partial line limit"] = one_part(
        b"z" * (LONG_PARTIAL - 100), cte="8bit"
    )
    c["lines: one just over the partial line limit"] = one_part(
        b"z" * (LONG_PARTIAL + 100) + b"\r\nabc\r\n", cte="8bit"
    )
    c["lines: one of 600 KiB, then lines, then one"] = one_part(
        b"z" * (600 * KIB) + b"\r\n" + rows(b"abc\r\n", SIZE // 2) + b"q" * (400 * KIB),
        cte="8bit",
    )
    c["lines: one of 600 KiB as a preamble"] = head() + multipart(
        NOTE, preamble=b"z" * (600 * KIB) + b"\r\n"
    )
    c["lines: a CR ends a piece and an LF begins the next"] = piece_edge(b"\r\n" + rows(b"abc\r\n"))
    c["lines: a CR ends a piece and no LF follows"] = piece_edge(b"\rabc\r\n" + rows(b"abc\r\n"))
    c["lines: an LF ends a piece"] = piece_edge(b"\n" + rows(b"abc\r\n"), cr_at=65535)
    c["lines: a CR ends a piece, a blank line follows"] = piece_edge(b"\r\n\r\n" + rows(b"abc\r\n"))
    c["lines: the same at the end of the second piece"] = piece_edge(
        b"\r\n" + rows(b"abc\r\n"), cr_at=131071
    )
    # --- dashes, in nests of multiparts
    c["dashes: 3 deep, lines that are no boundary"] = nest(3, rows(b"--x not a boundary line\r\n"))
    c["dashes: 40 deep, lines that are no boundary"] = nest(
        40, rows(b"--x not a boundary line\r\n")
    )
    c["dashes: 40 deep, lookalikes of each level"] = nest(
        40, rows(b"abc\r\n--L5x\r\n--L7-\r\n--l3\r\n", SIZE)
    )
    c["dashes: 40 deep, the line of the innermost level ends it"] = nest(
        40, rows(b"--x no\r\n", SIZE // 2) + b"--L39\r\n" + rows(b"--y no\r\n", SIZE // 2)
    )
    c["dashes: 40 deep, the line of an outer level ends all"] = nest(
        40, rows(b"--x no\r\n", SIZE // 2) + b"--L3\r\n" + rows(b"--y no\r\n", SIZE // 2)
    )
    c["dashes: lines of dashes alone"] = nest(4, rows(b"--\r\n----\r\n-- \r\n"))
    c["dashes: 240 deep"] = nest(240, rows(b"--x not a boundary line\r\n", SIZE))
    c["dashes: 240 deep, the line of the third level ends 237 of them"] = nest(
        240, rows(b"--x no\r\n", SIZE // 2) + b"--L2\r\n" + rows(b"--y no\r\n", SIZE // 2)
    )
    # --- a part that is no text (only the type of a part kept its lines)
    octet = "application/octet-stream"
    for label, ctype, cte, body in (
        ("octet-stream 7bit, lines of three", octet, "7bit", rows(b"abc\r\n")),
        ("octet-stream 8bit, 8-bit bytes", octet, "8bit", rows(b"ab\xff\r\n")),
        ("octet-stream binary, NULs and lone CRs", octet, "binary", rows(b"a\x00\rb\r\n")),
        ("octet-stream with no transfer encoding", octet, None, rows(b"abc\r\n")),
        ("octet-stream quoted-printable", octet, "quoted-printable", rows(b"caf=C3=A9 =3D\r\n")),
        ("octet-stream, lines that look like base64", octet, "7bit", rows(X76 + b"\r\n")),
        (
            "octet-stream, lines that look like boundaries",
            octet,
            "8bit",
            rows(b"abc\r\n--B0x\r\n--B0-\r\n"),
        ),
        ("octet-stream, blank lines", octet, "8bit", BLANKS),
        ("octet-stream, no line end at the end", octet, "binary", rows(b"abc\r\n")[:-2]),
        (
            "a pdf, lines of 100 bytes",
            "application/pdf",
            "binary",
            rows(bytes(range(32, 128)) + b"\r\n\r\n"),
        ),
        ("an image, 8-bit", "image/png", "8bit", rows(b"\x89PNG\r\n\x1a\n")),
        ("octet-stream, a transfer encoding no one knows", octet, "x-bogus", rows(b"abc\r\n")),
    ):
        c[f"nontext: {label}"] = head() + multipart(NOTE, text_entity(body, ctype=ctype, cte=cte))
    c["nontext: the message is the part"] = one_part(rows(b"abc\r\n"), ctype=octet, cte="7bit")
    c["nontext: the part is the last, no closing boundary"] = head() + multipart(
        NOTE, text_entity(rows(b"abc\r\n"), ctype=octet, cte="8bit")
    ).removesuffix(b"--B0--\r\n")
    c["nontext: a text follows"] = head() + multipart(
        text_entity(rows(b"abc\r\n"), ctype=octet, cte="binary"), NOTE
    )
    c["nontext: uuencoded"] = head() + multipart(
        NOTE,
        text_entity(
            b"begin 644 f.bin\r\n" + rows(b"-86)C\r\n") + b"`\r\nend\r\n",
            ctype=octet,
            cte="x-uuencode",
        ),
    )
    c["nontext: base64 declared, plain lines"] = head() + multipart(
        NOTE, text_entity(rows(b"abc\r\n"), ctype=octet, cte="base64")
    )
    c["nontext: an encoded word in the type (no text is taken)"] = head() + multipart(
        NOTE, text_entity(rows(b"abc\r\n"), ctype="=?utf-8?q?application/x?=", cte="7bit")
    )
    c["nontext: inside a forwarded message"] = forward_of(
        text_entity(rows(b"ab\xff\r\n"), ctype=octet, cte="8bit")
    )
    c["nontext: a pdf and a calendar part"] = head() + multipart(
        text_entity(rows(b"abc\r\n"), ctype="application/pdf", cte="binary"),
        text_entity(
            ICS + rows(b"x" * 70 + b"\r\n ", SIZE // 4) + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
            ctype="text/calendar; method=REQUEST; charset=utf-8",
        ),
    )
    return c


def nest(depth: int, text: bytes) -> bytes:
    """``depth`` multiparts, each the only part of the one above (boundaries ``L0`` to ``L<n>``),
    and ``text`` as the text of the innermost; none of them is closed."""
    out = head()
    for level in range(depth):
        out += f'Content-Type: multipart/mixed; boundary="L{level}"\r\n\r\n--L{level}\r\n'.encode()
    return out + text_entity(text)


CORPUS22B = corpus22b()


# --------------------------------------------------------------------------- #
# What a reading of each shape answers, and what the check says of it
# --------------------------------------------------------------------------- #

CHECKS: dict[str, dict[str, int]] = {
    "default": {},
    "three parts": {"max_parts": 3},
    "one part": {"max_parts": 1},
    "a field of 60": {"max_bytes": 0, "max_field_bytes": 60},
    "two fields": {"max_fields": 2},
}


def check_outcome(raw: bytes, **limits: int) -> Any:
    try:
        HeaderLimits(**limits).check(raw)
    except MessageLimitError as error:
        return ["refused", type(error).__name__, error.what, error.size, error.limit]
    except Exception as error:  # noqa: BLE001 - the same error is the same answer
        return ["raised", type(error).__name__, str(error)[:80]]
    return "ok"


def parsed_dump(parsed: Any) -> dict[str, Any]:
    """The fields of a :class:`ParsedMessage`, as :func:`reading_dump` makes them of a reading's."""
    dump: dict[str, Any] = {}
    for field in dataclasses.fields(parsed):
        value = getattr(parsed, field.name)
        if field.name in ("body_text", "body_html"):
            value = (
                None
                if value is None
                else [len(value), hashlib.sha1(value.encode("utf-8", "surrogatepass")).hexdigest()]
            )
        elif field.name == "attachments":
            value = [
                [a.name, a.content_type, a.content_id, a.is_inline, len(a.content)]
                + [hashlib.sha1(a.content).hexdigest()]
                for a in value
            ]
        dump[field.name] = repr(value)
    return dump


def dump22b(raw: bytes) -> dict[str, Any]:
    """Everything a reading of ``raw`` answers (:func:`reading_dump`), the answer of the structure
    check at five limits, the reading with no limits (the other way into the parser), the skeleton
    a read asked to keep makes, and what ``parse_message`` makes of it."""
    dump: dict[str, Any] = {
        "reading": reading_dump(raw),
        "checks": {name: check_outcome(raw, **limits) for name, limits in CHECKS.items()},
        "skeleton": kept_skeleton(raw),
    }
    for name, make in (
        ("no limits", lambda: MessageReading.of(raw).parsed),
        ("parse_message", lambda: mime.parse_message(raw)),
    ):
        try:
            dump[name] = parsed_dump(make())
        except Exception as error:  # noqa: BLE001 - the same error is the same reading
            dump[name] = ["raised", type(error).__name__, str(error)[:120]]
    return dump


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def record(name: str, dump: Any, digest: str, table: str = "golden22b.txt") -> None:
    out = Path(GOLDEN_DIR or ".")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{_slug(name)}.json").write_text(
        json.dumps(dump, indent=1, sort_keys=True, default=repr), encoding="utf-8"
    )
    with open(out / table, "a", encoding="utf-8") as rows_out:
        rows_out.write(f"{name}|{digest}\n")


#: name -> the digest of :func:`dump22b` of the code before the item (6bfbeea).
GOLDEN22B: dict[str, str] = {
    "blanks: CR only": "f4dbbb4c342ec220182c35ef",
    "blanks: CRLF only": "8a7d4afc7dba9ce866569cf4",
    "blanks: LF only": "d1d1e29cfc564c8414cae9ff",
    "blanks: a quoted-printable text": "47042310aec91756d0f12633",
    "blanks: alternating with text": "8fcaecc5ab019366ff2ffd7c",
    "blanks: an epilogue that begins with blank lines": "ce500ad433c097c007b1be6d",
    "blanks: an html text": "2a0f3e6ffbf8d008d6d9dcdf",
    "blanks: in a block of delivery-status": "1ebff3fd5abaaa00eea4831f",
    "blanks: in a part of a multipart": "71807ee1db86ec33056efbed",
    "blanks: in a part, then a boundary": "114f557e8890bb377126abd5",
    "blanks: in a preamble": "6ebeba348c736b0b1e019991",
    "blanks: in an epilogue": "2d7c8b529b25c50d0522e61f",
    "blanks: line ends mixed": "956ce56c2c51500ea3cebb21",
    "blanks: no headers, a body of blank lines": "bee8a305c6900d862c0cd626",
    "blanks: text, then blanks": "2b52783a25953162c2840545",
    "blanks: then text": "834a6aa2810cb18a0d04aa2a",
    "blanks: with a space on each": "bb342edd62d553d3361d745c",
    "dashes: 240 deep": "d5e10cd0ad51534b673e78b7",
    "dashes: 240 deep, the line of the third level ends 237 of them": "162440de6e9fd72df16111e0",
    "dashes: 3 deep, lines that are no boundary": "358ad212b70c9ca1792e713e",
    "dashes: 40 deep, lines that are no boundary": "0ab2321be17c990d478a2b12",
    "dashes: 40 deep, lookalikes of each level": "0b6fb3d652bbc988ddd567c1",
    "dashes: 40 deep, the line of an outer level ends all": "1b358ba4decb29a030ab12d2",
    "dashes: 40 deep, the line of the innermost level ends it": "c5e854d61fc9956b34ff692c",
    "dashes: lines of dashes alone": "47e50310194ff2eba04faae6",
    "epilogue: a lone CR after the closing boundary": "374c9bcc343f79f8abe5c243",
    "epilogue: lines of three": "24bc3055cbf3d5882aca0228",
    "epilogue: lookalikes": "387c478d9b115b800c217192",
    "epilogue: no line end after the closing boundary": "488e4178a18607be1e874e62",
    "epilogue: of a multipart that another part follows": "6d32eefd86de88abbf0625b3",
    "epilogue: of the last part, then the closing boundary": "512b57030e4fe296080909a9",
    "forward: 8-bit bytes in lines of three": "a9d00c554744a20f4b1bb8ae",
    "forward: 8-bit bytes, an unknown charset": "a0f68cc2e66d8e4d857c8af2",
    "forward: Latin-1 bytes, declared": "ff2f7fe29dd4b5d20346bdf4",
    "forward: NUL bytes": "4c72084bdf5b59fbec1b03c2",
    "forward: a block of delivery-status with a large text": "076d02aaef90b0f75d404790",
    "forward: a calendar part inside": "645224e18e31499ad93a13c0",
    "forward: a calendar part inside a message/partial": "e2778fb50c0f04476605718a",
    "forward: a forward in a forward": "93b8755e3842c17f46440929",
    "forward: a header word to defang": "b27b312954bac2cf2c4ba76c",
    "forward: a large text, then a photo, in the message": "eb5dbc8f52a5566c7e553894",
    "forward: a multipart of a text and a page": "b5936d6790778fd6f18ac438",
    "forward: a multipart with a preamble and an epilogue": "bf7c1782bc37c195da85bb29",
    "forward: a second Content-Type in the forward": "9da19e448110dc0620b96650",
    "forward: a text beside a photo": "b78ecbf94ff9777be7e050ba",
    "forward: a winmail.dat inside, and a large text": "06e41dcb98603334bf64b01b",
    "forward: an empty text": "75ecf8525bc2666664f17d22",
    "forward: bare LF": "9c2a1cc1f9d1afe753c40c90",
    "forward: base64 text": "c3f390b472d8ecf3d784f2ac",
    "forward: beyond Latin-1": "e11c49d53ec2ce6f87377c7a",
    "forward: blank lines first": "d52dff5760f6ad0148100ea8",
    "forward: html": "91ed291e3faf2420a1450aca",
    "forward: in a digest (the default type of a part is a message)": "b28b03476ffdf54560aa0cb2",
    "forward: line ends mixed": "030810103e5e0924d44752f9",
    "forward: lines of 76": "177a5997493d01271792dfd7",
    "forward: lines of three": "a721f6502438cc9cbf82be54",
    "forward: lines that look like boundaries": "bcfd591edb67910274a57f1d",
    "forward: lone CR": "24034d9e8895d90cc241b1a8",
    "forward: message/global": "9afd946cc39d1a1e2c456d41",
    "forward: no line end at the end": "051d06f855090742c49d533b",
    "forward: nothing but blank lines": "18e60b5a636d024adb6ab50c",
    "forward: quoted-printable": "78a97970b61fc2600b06b043",
    "forward: quoted-printable, an encoder's output": "5dce5f98914b9106c4fdc899",
    "forward: signatures and rules": "919aae54c1f59aa4d0fc468f",
    "forward: the header block runs into the text": "321b2da1354047b3b02f4466",
    "forward: the whole message is the forward": "3f40c0e4d4889484ca1444f0",
    "forward: three deep": "6ce88225d7aadcf97b802310",
    "forward: uuencoded": "2675f43e3e41cecde11c3710",
    "lines: a CR ends a piece and an LF begins the next": "abc1f1de2e28377c3836db8e",
    "lines: a CR ends a piece and no LF follows": "6537a1131f225d78ff541b70",
    "lines: a CR ends a piece, a blank line follows": "4764feca09c7aa1a5e46dc6b",
    "lines: an LF ends a piece": "e63ef3fd773bc7207f528bf5",
    "lines: one just over the partial line limit": "eab8479bc3e285e89757d131",
    "lines: one just under the partial line limit": "075ac88d20aaba615e4c64a1",
    "lines: one of 600 KiB": "9614de1ec3f97d266b1c4dd3",
    "lines: one of 600 KiB and a line end": "0ff0216d91282a1a853608ed",
    "lines: one of 600 KiB as a preamble": "75f05d4b2835187fc0858368",
    "lines: one of 600 KiB in a part": "1441e63e4c6868d59e56205c",
    "lines: one of 600 KiB of html": "ad19b73a098348bd099152c4",
    "lines: one of 600 KiB, then lines, then one": "dfcb1e47b7a7c550a8e3346d",
    "lines: the same at the end of the second piece": "31813fdf7955977bb3c43b32",
    "nontext: a pdf and a calendar part": "ab2f32fc8d8414bfce9ff34c",
    "nontext: a pdf, lines of 100 bytes": "c484ab6daeb807a58c0611d7",
    "nontext: a text follows": "dcd74339e2beaf6fdeb12c86",
    "nontext: an encoded word in the type (no text is taken)": "f8e2b55142a9c57549dc6ec7",
    "nontext: an image, 8-bit": "f3ca5512d84be8be2e1162c0",
    "nontext: base64 declared, plain lines": "0d576bb32bac08681247bdc5",
    "nontext: inside a forwarded message": "8874a317b2bd05c9bfc199bf",
    "nontext: octet-stream 7bit, lines of three": "1db6f1bb34e8e931465fc0e6",
    "nontext: octet-stream 8bit, 8-bit bytes": "e68fc3290bbc24e2e3f7482e",
    "nontext: octet-stream binary, NULs and lone CRs": "a8e4094fc807ac7df17e7d94",
    "nontext: octet-stream quoted-printable": "e046cb6d42505e138ae9afc4",
    "nontext: octet-stream with no transfer encoding": "17413f2c16038599ba4c4ef8",
    "nontext: octet-stream, a transfer encoding no one knows": "b85482dd7449b6349f643a2d",
    "nontext: octet-stream, blank lines": "2affdc763e5fda3c1e29dc02",
    "nontext: octet-stream, lines that look like base64": "cac4642e9104396c3929d23c",
    "nontext: octet-stream, lines that look like boundaries": "d05bf68715a99156cc5fa9ca",
    "nontext: octet-stream, no line end at the end": "3f8c6f6c94a591dfe1b94866",
    "nontext: the message is the part": "c8e359eb7ef98f539ad2cd5a",
    "nontext: the part is the last, no closing boundary": "736c07f87dc0c641f7ad1f8a",
    "nontext: uuencoded": "9569bb94d5f9e24b2762d166",
    "preamble: 8-bit bytes": "f63313ce6253ba2f3588efa9",
    "preamble: a boundary of a few characters": "95a8aa9da131e1ef70ceec8e",
    "preamble: a boundary with 8-bit characters": "18f4ada672e6f589004453e7",
    "preamble: a boundary with a space and an equal sign": "5903a857ae7dcf41f4d3cbfe",
    "preamble: a boundary with the characters of a pattern": "85e5e8ea35885903c57886d1",
    "preamble: a folded boundary": "6e0f3fca71af5e4fa8d0466a",
    "preamble: a multipart in a forward": "8b998bb399727a5a9d6fc330",
    "preamble: a multipart inside a multipart": "d379886ed54ac4a098eeea4f",
    "preamble: a preamble of 4095 and one of 4097 bytes": "b01a030cae61cec683556931",
    "preamble: a quoted boundary with an escape": "b7df057dd9e3385ee9578774",
    "preamble: an RFC 2231 boundary": "5928f3e031cbc98f4f00e07d",
    "preamble: an empty boundary": "ecd2fdf2a057a1fb01f45323",
    "preamble: bare LF": "a9f017db5b239c72858d6fea",
    "preamble: beyond Latin-1": "99ae7bf2e85c52628dfe9504",
    "preamble: every line end is a lone CR": "7ff296cb19f9d82104032fe0",
    "preamble: every line end is a lone LF": "0b5ec5c6fca5746df6ec2634",
    "preamble: header-like lines": "10225d917cf859e925df447d",
    "preamble: in a block of delivery-status": "507f87dc8f4cd144f15d805f",
    "preamble: in a digest": "570981bb9a7df6bb18f17ab5",
    "preamble: in a signed message": "da30fba6418a5f0017296d06",
    "preamble: lines of 76": "664664a1f6df5325b8c8a32b",
    "preamble: lines of three": "0b5703e160e71d6d733f7ebe",
    "preamble: lines that begin like the boundary": "16ad6cceca7d9c80cede685b",
    "preamble: lines that look like base64": "8d75833f81667c2a802a4622",
    "preamble: lone CR": "a02e69772bcea2b852fa7209",
    "preamble: lookalikes in every line": "05cee897442753c4e4734dc6",
    "preamble: lookalikes of each level": "56d4f8b0c6632c36b27e6e66",
    "preamble: only the closing boundary follows": "6bd24aa11a5595f5e9dd8bd8",
    "preamble: seventy multiparts with a boundary each": "ba791fbf8e143e25efc72a3e",
    "preamble: the boundary line has blanks after it": "6ba136241468c821e792acfc",
    "preamble: the boundary line has no line end": "6fc0d5bcc320b48554d840db",
    "preamble: the inner boundary line ends the inner preamble": "f7f101c395df5d06b0179273",
    "preamble: the inner multipart has the boundary of the outer one": "1bde4e79571603f0c6b5ae19",
    "preamble: the message ends in it": "3dc416779fde9cc1f0910cb9",
    "preamble: the multipart declares base64": "97373e374ca1d51664d215a7",
    "preamble: the outer boundary ends the inner preamble": "d902b26e6a0d0af13b5ebacc",
    "preamble: two boundary lines in a row after it": "9a2d99aeda591172d8a3e0c5",
    "preamble: unix-from lines": "539f86ce150cd02d3d8d15a7",
    "two types: a large preamble": "ba72a639e8d19d59c8e6f304",
    "two types: a multipart, then a text": "1d89dbf4f15007682a82dc05",
    "two types: a text, then a multipart": "7f10e81efda0ca6ff73759df",
    "two types: in a nested multipart": "4354915942f1341b1d975869",
    "two types: in a part": "4aed0071b19957ca0ae23df9",
    "two types: the entity limit": "f81883dc6f233dfc53c4d647",
    "two types: three of them": "a2dcfac9f1af777e3c308db1",
    "two types: two multiparts, the second has the boundary the parts use": "f71bc60f6721c25c217d73ba",  # noqa: E501
}


#: The shapes of the corpus that have a skeleton at the pieces of the stream (64 KiB): a run of
#: base64 lines is taken out of their first piece (lines that look like base64, a photo), and a
#: skeleton is what a run leaves behind. A piece of 1021 bytes holds no run (a run is 32 lines of
#: one piece at the least), so at those pieces they have none; the message a skeleton gives back is
#: the same wherever there is one (``kept_skeleton``), and the same in 6bfbeea.
HAS_A_SKELETON = (
    "forward: a large text, then a photo, in the message",
    "forward: a text beside a photo",
    "forward: base64 text",
    "forward: lines of 76",
    "forward: the header block runs into the text",
    "nontext: octet-stream, lines that look like base64",
    "preamble: lines of 76",
    "preamble: lines that look like base64",
    "preamble: the multipart declares base64",
)


def assert_reads_as_before(name: str, *, in_small_pieces: bool = False) -> None:
    dump = dump22b(CORPUS22B[name])
    if in_small_pieces and dump["skeleton"] is None and name in HAS_A_SKELETON:
        dump["skeleton"] = "the message"  # (no run of base64 lines fits a piece: see above)
    digest = digest_of(dump)
    if GOLDEN_DIR:
        record(name, dump, digest)
        return
    assert GOLDEN22B, "the digests of 6bfbeea have not been recorded"
    assert digest == GOLDEN22B[name], f"{name}: {digest}"


@pytest.mark.parametrize("name", list(CORPUS22B))
def test_a_shape_is_read_as_the_code_before_the_item_read_it(name: str) -> None:
    """Over the corpus (a message inside a message in every shape of text, blank lines of every
    kind, a preamble and an epilogue in every state the parser reads them in, a second
    Content-Type, lines of megabytes and a line end across a piece, nests of dashes): everything a
    reading answers, the structure check at five limits, the reading with no limits and the
    skeleton digest to what 6bfbeea's did. (Passes on 6bfbeea, where the digests were recorded.)"""
    assert_reads_as_before(name)


@pytest.mark.parametrize(("piece", "run"), [(1021, 96), (30011, 4096)])
@pytest.mark.parametrize("name", list(CORPUS22B))
def test_a_shape_is_read_the_same_cut_in_other_pieces(
    name: str, piece: int, run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same digests, with the parser given the message in pieces of 1021 and 30011 bytes
    (primes, so that a piece ends in every place of a line) and runs of 96 and 4096 bytes or more.
    A skeleton exists where a run of base64 lines was taken, which a piece of 1021 bytes cannot
    hold: the shapes of ``HAS_A_SKELETON`` have none at that size (on 6bfbeea as here) and are
    compared with the skeleton they have at 64 KiB. (Passes on 6bfbeea.)"""
    small_pieces(monkeypatch, piece, run)
    assert_reads_as_before(name, in_small_pieces=True)


def test_every_shape_has_its_digest_and_every_digest_its_shape() -> None:
    """A shape added to the corpus without being recorded on 6bfbeea fails here, and so does a
    digest whose shape is gone. (Passes on 6bfbeea once the table is recorded.)"""
    assert set(GOLDEN22B) == set(CORPUS22B)


# --------------------------------------------------------------------------- #
# What the stream takes: blank lines, a preamble, the text of a message inside a message
# --------------------------------------------------------------------------- #


def read_with_runs(raw: bytes, monkeypatch: pytest.MonkeyPatch) -> Taken:
    """The parse the reading makes of ``raw`` (the lean tree of ``MessageReading.of``), and how many
    runs of text lines it took out of the stream. (Not the parse of the structure check that the
    door's limits make first: that one takes the text of any part, and is counted on its own.)"""
    taken = Taken(monkeypatch)
    lean_tree(raw)
    return taken


def same_tree(lean: Any, stock: Any) -> bool:
    """The lean tree is the standard library's tree, entity by entity: the header fields, the
    preamble and the epilogue, the defects, and the bytes of every leaf, and its text where the
    leaf has not let go of it (a base64 leaf of a lean tree is decoded, and gives its bytes alone;
    the leaves that keep runs give their text last). The defects of a leaf are asked after its
    bytes, in both trees: a base64 leaf the parse decoded noted what the decode notes when it was
    decoded, and the standard library's leaf notes it when it is asked for its bytes."""
    first, second = list(lean.walk()), list(stock.walk())
    if len(first) != len(second):
        return False
    for x, y in zip(first, second, strict=True):
        if (
            list(x.raw_items()) != list(y.raw_items())
            or (x.preamble, x.epilogue) != (y.preamble, y.epilogue)
            or x.is_multipart() != y.is_multipart()
        ):
            return False
        if not x.is_multipart() and x.get_payload(decode=True) != y.get_payload(decode=True):
            return False
        if [type(d) for d in x.defects] != [type(d) for d in y.defects]:
            return False
        if not x.is_multipart() and not x._released and x.get_payload() != y.get_payload():
            return False
    return True


def same_tree_as_the_stock_one(raw: bytes) -> bool:
    return same_tree(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY))


def holds_runs(entity_: Any) -> bool:
    """Some entity under ``entity_`` keeps runs of text lines: a leaf that has them for its text, or
    a multipart whose preamble or epilogue is tokens."""
    return any(
        part._text_pending
        or any(
            isinstance(text, str) and part._runs is not None and part._runs.has(text)
            for text in (part._preamble_text, part._epilogue_text)
        )
        for part in entity_.walk()
    )


BLANK_SHAPES = [name for name in CORPUS22B if name.startswith("blanks: ")]


@pytest.mark.parametrize("name", BLANK_SHAPES)
def test_a_body_of_blank_lines_is_taken_like_any_text(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Formerly the blank lines that began a stretch of text stayed lines ("the first line
    of an epilogue is not taken alike when it is blank"): a body of CRLFs was a line object for each
    of its lines, 26.6 x the message at 8 MiB, and a tree of one stretch with blank lines before it
    was one with a token and lines. The strip the parser makes at the front of an epilogue is of the
    empty string that stands for the line end of the closing boundary, never of a line of the text,
    so a blank line is text like any other: the stretch begins at the first line of the piece, and
    the tree is the standard library's. (Fails on 6bfbeea for the eleven shapes whose stretch
    begins with blank lines; the six that have text lines to take around them (text before the
    blanks, blanks between lines, a space on each) pass there, where those runs were taken.)"""
    raw = CORPUS22B[name]
    assert read_with_runs(raw, monkeypatch).text >= 2, name
    assert same_tree_as_the_stock_one(raw), name


#: The shapes of the corpus whose preamble no stretch is taken from, for what they are for: the
#: parts of "a preamble of 4095 and one of 4097 bytes" are short; none of the seventy preambles of
#: "seventy multiparts" (5 KiB each) is at the front of a piece for 4 KiB (the matchers the input
#: remembers are what it is for, and the small pieces of
#: ``test_a_shape_is_read_the_same_cut_in_other_pieces`` reach them). (The multipart that declares
#: base64 is no more one of them: the transfer encoding of a multipart is no condition of a run
#: now, so its preamble is taken as text like any other.)
SHORT_PREAMBLES = (
    "preamble: a preamble of 4095 and one of 4097 bytes",
    "preamble: seventy multiparts with a boundary each",
)
PREAMBLE_SHAPES = [
    name for name in CORPUS22B if name.startswith("preamble: ") and name not in SHORT_PREAMBLES
]
#: The shapes with another large text behind the line that ends the preamble (which a stream of
#: the code before the item took, so that the number of runs does not tell the preamble's from it):
#: the line that ends it, and which of its occurrences in the message it is (the first of the
#: boundary lines of the outer multipart comes before the preamble). The last is no preamble: the
#: lines are the body of a block of a ``message/delivery-status``, which 6bfbeea took as well.
ENDED_BY = {
    "preamble: the outer boundary ends the inner preamble": (b"--OUT\r\n", 1),
    "preamble: the inner multipart has the boundary of the outer one": (b"--B0\r\n", 1),
    "preamble: the inner boundary line ends the inner preamble": (b"--IN \r\n", 0),
    "preamble: in a block of delivery-status": (b"\r\nAction: failed", 0),
}


def nth_index(raw: bytes, needle: bytes, nth: int) -> int:
    at = -1
    for _ in range(nth + 1):
        at = raw.index(needle, at + 1)
    return at


@pytest.mark.parametrize("name", PREAMBLE_SHAPES)
def test_the_preamble_of_a_multipart_is_taken_up_to_the_first_line_a_matcher_takes(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preamble is read by ``readline``, a line at a time, up to the first line the multipart's
    own boundary matches (and a line an outer boundary takes ends it too): 11.8 x the message at
    8 MiB, and the stream took none of it. The stream tells that the parser is in that loop (the
    entity it reads is the one whose header block ended last, it has asked that entity for its
    boundary, no line has been read back, no read has ended) and asks the matcher the standard
    library makes of that boundary which lines end it, so lines that begin like the boundary and are
    none are text, and the first line that is one is not. Every shape: a stretch before the line
    that ends the preamble is taken, and the tree is the standard library's, preamble included.
    (Fails on 6bfbeea for 34 of the 35 shapes: the preamble is lines. Four shapes have a text
    behind the line that ends the preamble, which 6bfbeea took: they are told by where the runs
    stand; the one in a delivery-status block is a block's body and passes there.)"""
    raw = CORPUS22B[name]
    if name in ENDED_BY:
        marker, nth = ENDED_BY[name]
        read_with_runs(raw, monkeypatch)
        ends = nth_index(raw, marker, nth)
        assert any(stop <= ends for _, stop in sorted(lean_tree(raw)._runs._texts.values())), name
    else:
        assert read_with_runs(raw, monkeypatch).text >= 2, name
    assert same_tree_as_the_stock_one(raw), name


def test_the_input_remembers_the_matchers_of_sixty_four_boundaries_at_most() -> None:
    """Each multipart whose preamble the stream takes from has the matcher of its boundary made
    (``_RunSubFile._matcher_of``, the standard library's own, by a parse of a tiny multipart) and
    remembered, up to 64 at once: a message of thousands of multiparts holds no more. (Fails on
    6bfbeea: the input has no such method.)"""
    runs = headerguard._Runs("\x00pyx-matchers-", text=True)
    stream = headerguard._RunSubFile(runs, b"x")
    seen = []
    for number in range(200):
        found = stream._matcher_of(f"IN{number}")
        seen.append(found)
        assert found is not None and found(f"--IN{number}\r\n") and not found(f"--IN{number}x\r\n")
        assert len(stream._matchers) <= 64
    assert len(stream._matchers) > 0 and all(callable(found) for found in seen)


def test_a_preamble_that_is_taken_is_the_text_when_it_is_read_and_not_before() -> None:
    """A preamble (and an epilogue) of runs of text lines alone stays the tokens until it is read:
    nothing reads either of a tree the reading walks, so a multipart with a preamble of megabytes
    costs its tokens. Read, it is the text the standard library reads, made once. (Fails on
    6bfbeea: the setter made the text at once, and a preamble was lines.)"""
    raw = CORPUS22B["preamble: lines that begin like the boundary"]
    tree = lean_tree(raw)
    assert tree.preamble is tree.preamble
    fresh = lean_tree(raw)
    mark = fresh._runs.mark
    # (the first piece of the stream is lines: 64 KiB of the 160 KiB; the rest is two tokens)
    assert mark in fresh._preamble_text and len(fresh._preamble_text) < 80 * KIB
    stock = parse_bytes(raw, DEFAULT_POLICY)
    assert fresh.preamble == stock.preamble and mark not in fresh._preamble_text
    epilogue = lean_tree(CORPUS22B["epilogue: lookalikes"])
    assert epilogue._runs.mark in epilogue._epilogue_text
    assert epilogue.epilogue == parse_bytes(CORPUS22B["epilogue: lookalikes"]).epilogue


def test_runs_of_base64_lines_in_a_preamble_are_given_back_at_once() -> None:
    """The first piece of a message is read before the parser is known to be reading a preamble, so
    its lines of base64 may be a run: they are made lines again where the preamble is set, and a
    preamble that holds both kinds is not left half in tokens. (Passes on 6bfbeea: the preamble of
    that message was lines.)"""
    b64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n"
    raw = head() + multipart(NOTE, preamble=rows(b64, SIZE))
    tree = lean_tree(raw)
    stock = parse_bytes(raw, DEFAULT_POLICY)
    assert tree.preamble == stock.preamble
    assert same_tree(tree, stock)


FORWARD_SHAPES = [
    name
    for name in CORPUS22B
    if name.startswith("forward: ")
    and name
    not in (
        "forward: base64 text",
        "forward: an empty text",
        "forward: lines that look like boundaries",  # (refused: too many parts)
        "forward: uuencoded",
    )
]


@pytest.mark.parametrize("name", FORWARD_SHAPES)
def test_a_forwarded_message_keeps_the_runs_of_its_text_and_is_the_stock_tree(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every shape of a message inside a message: the text of a leaf inside it keeps its runs (the
    tree holds a few tokens, not the text made at once), the embedded message is written out whole
    as the standard library writes it, the lean tree is the standard library's tree part for part,
    and the reading's attachment (the embedded message's bytes) is the stock tree's. Up to item
    2-22b a leaf inside a message made its text at once, and the generator cut it into a list of its
    lines: 13.9 x the message. (Fails on 6bfbeea: nothing inside a message keeps runs.)"""
    raw = CORPUS22B[name]
    tree = lean_tree(raw)
    embedded = [
        p for p in tree.walk() if p.get_content_maintype() == "message" and p.is_multipart()
    ]
    assert embedded and any(holds_runs(part) for part in embedded), name
    stock = parse_bytes(raw, DEFAULT_POLICY)
    assert same_tree(tree, stock), name
    lean_parts = [p for p in lean_tree(raw).walk() if p.get_content_maintype() == "message"]
    stock_parts = [p for p in stock.walk() if p.get_content_maintype() == "message"]
    for lean_part, stock_part in zip(lean_parts, stock_parts, strict=True):
        (lean_inner, *_), (stock_inner, *_) = lean_part.get_payload(), stock_part.get_payload()
        assert lean_inner.as_bytes() == stock_inner.as_bytes(), name


def test_the_embedded_message_of_a_forward_is_written_without_cutting_its_text_into_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generator writes a text by ``NLCRE.split``: a list of a line object for each line (lines
    of three characters: 13.9 x the text). The text of a leaf that keeps runs, the preamble and the
    epilogue of a multipart and a text of base64 are written a piece at a time; the bytes are the
    stock generator's (``test_a_forwarded_message...``). (Fails on 6bfbeea: the whole text is
    split.)"""
    seen: list[int] = []
    real = email.generator.NLCRE  # ty: ignore[unresolved-attribute]

    class Spy:
        def split(self, text: str, *args: Any, **kwargs: Any) -> list[str]:
            seen.append(len(text))
            return real.split(text, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    monkeypatch.setattr(email.generator, "NLCRE", Spy())
    for name in (
        "forward: lines of three",
        "forward: html",
        "forward: base64 text",
        "forward: a multipart with a preamble and an epilogue",
        "forward: a text beside a photo",
        "forward: a forward in a forward",
    ):
        reading = MessageReading.of(CORPUS22B[name], limits=DEFAULT_LIMITS)
        assert any(len(a.content) > 100 * KIB for a in reading.parsed.attachments), name
    assert max(seen, default=0) < 128 * KIB, max(seen)


NONTEXT_SHAPES = [
    name
    for name in CORPUS22B
    if name.startswith("nontext: ") and not name.endswith("(no text is taken)")
]


@pytest.mark.parametrize("name", NONTEXT_SHAPES)
def test_the_lines_of_a_part_that_is_no_text_are_taken_like_those_of_a_text(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Formerly only a part of ``text/*`` or ``multipart/*`` had its lines taken out of the
    stream, and a part of any other type that its sender chose (``application/octet-stream`` with
    lines of three characters and a transfer encoding of 7bit, 8bit or none) kept a line object for
    each line: 11.8 x the message at 8 MiB. A part is asked for its bytes, and the bytes of a
    stretch of its lines are the message's own whatever the type says, so the type is no condition
    of a run: the part keeps a few tokens, its bytes are a view of the message, and the tree is the
    standard library's. (Fails on 6bfbeea: the part keeps its lines.)"""
    raw = CORPUS22B[name]
    assert read_with_runs(raw, monkeypatch).text >= 2, name
    assert same_tree_as_the_stock_one(raw), name


@pytest.mark.parametrize("name", [n for n in CORPUS22B if n.endswith("(no text is taken)")])
def test_a_part_declared_base64_or_with_an_encoded_word_in_its_type_keeps_its_lines(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer encoding that names base64 (the lean reader decodes the part from the runs of
    base64 lines) and a type that holds an encoded word (which the standard library may read as
    another type) are the two things the stream still reads from the header fields of a part:
    their lines are not taken as runs of text. (Passes on 6bfbeea.)"""
    raw = CORPUS22B[name]
    assert read_with_runs(raw, monkeypatch).text == 0, name
    assert same_tree_as_the_stock_one(raw), name


# --------------------------------------------------------------------------- #
# The structure check, and the second parse of a message the counter is unsure of
# --------------------------------------------------------------------------- #

#: The shapes the check has no text to take out of: a message whose type is a text alone has no
#: entity to count and is not parsed, a message that is refused before its text, a few parts.
NOTHING_TO_TAKE = (
    "two types: the entity limit",
    "two types: a text, then a multipart",
    "forward: an empty text",
    "forward: lines that look like boundaries",
    "preamble: seventy multiparts with a boundary each",  # (see SHORT_PREAMBLES)
)
CHECKED_SHAPES = [
    name
    for name in CORPUS22B
    if (
        name.startswith(("forward: ", "preamble: ", "epilogue: ", "dashes: ", "two types: "))
        or name in ("blanks: in a part of a multipart", "blanks: in a part, then a boundary")
    )
    and name not in NOTHING_TO_TAKE
]


@pytest.mark.parametrize("name", CHECKED_SHAPES)
def test_the_structure_check_takes_the_text_of_its_parts_out_of_the_stream(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``HeaderLimits.check`` (EAS Type 4 draft Add, the 118 retry, ``refuse_oversize_headers``, the
    check of a message whose header words were defanged) parses with ``compat32`` to count the
    entities, and the standard library's parser kept every line of every part as a line object: a
    multipart with 8 MiB of text was 11.8 x the message. Its stream takes the text of any part
    now (nothing reads the tree of this parse), and what it refuses is what it refused: five
    limits, each shape. (Fails on 6bfbeea: no run is taken; the answers are checked below.)"""
    raw = CORPUS22B[name]
    taken = Taken(monkeypatch)
    for limits in CHECKS.values():
        check_outcome(raw, **limits)
    assert taken.text >= 2, name


@pytest.mark.parametrize("name", list(CORPUS22B))
def test_the_structure_check_refuses_what_it_refused_with_and_without_runs(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check with the text runs on and off answers alike, at five limits (the entity count,
    the header block of a part, a field, the number of fields): the stream takes lines that a
    parser reads and keeps and no others. (Passes on 6bfbeea: no runs in the check.)"""
    raw = CORPUS22B[name]
    with monkeypatch.context() as patch:
        patch.setattr(headerguard, "TEXT_RUNS_ENABLED", False)
        off = [check_outcome(raw, **limits) for limits in CHECKS.values()]
    on = [check_outcome(raw, **limits) for limits in CHECKS.values()]
    assert on == off, name


TWO_TYPES = [name for name in CORPUS22B if name.startswith("two types: ")]


@pytest.mark.parametrize("name", TWO_TYPES)
def test_a_second_content_type_is_no_doubt_and_the_old_check_is_not_made(
    name: str,
    the_old_checks: list[int],  # noqa: F811
) -> None:
    """The shape counter was "unsure" of an entity with two Content-Type fields and had the message
    checked again by compat32 with line objects, so that a sender chose the cost of 11.8 x. Every
    reader asks the entity for its first field and no other (``Message.get`` returns the first of a
    name, in ``compat32`` and in ``policy.default``), so the second decides nothing for any entity
    the parser builds: the reading is the one parse, and its answers are the check's
    (``test_a_second_content_type_decides_nothing``). (Fails on 6bfbeea: the old check is made,
    for seven of the eight; the eighth has a text type first, which was no doubt there.)"""
    read_for_the_door(CORPUS22B[name])
    assert the_old_checks == [], name


def test_the_message_of_the_old_case_of_two_content_types_is_read_once(
    the_old_checks: list[int],  # noqa: F811
) -> None:
    """The case ``test_one_reading_parity.py`` pinned up to this item (``CAN_DISAGREE``: a multipart
    with a second Content-Type field, six parts) is read once and not checked again, and is refused
    at the entity limit as c7ece7f refused it. (Fails on 6bfbeea: the old check is made.)"""
    from sending.test_one_reading_parity import two_content_types

    raw = two_content_types()
    read_for_the_door(raw)
    assert the_old_checks == []
    for limits in (HeaderLimits(max_parts=3), HeaderLimits()):
        assert at_the_door(raw, limits) == c7ece7f_check(raw, limits)


#: Content-Type values both readers read alike, and ones they read differently (compat32 finds a
#: boundary the readers do not, the readers one compat32 does not): the second field of an entity
#: is any of them, and decides nothing.
SECOND_TYPES = [
    "text/plain",
    "application/octet-stream",
    'multipart/mixed; boundary="ZZ"',
    'multipart/mixed; boundary="B0"',
    "multipart/mixed; boundary=a b",
    'multipart/mixed; boundary="B0" (comment)',
    "multipart/mixed; boundary=B0 boundary=ZZ",
    "multipart/mixed; boundary*=us-ascii''ZZ; boundary*0=Z",
    "multipart/mixed; x*=y; x*0=z",
    "multipart/=?us-ascii?q?digest?=; boundary=ZZ",
    "message/rfc822",
    "multipart/mixed; x=" + "v" * 1100 + "; boundary=ZZ",
    "text/plain; charset=" + "c" * 33000,
    "",
]


def entity_with_types(first: str, second: str | None, third: str | None, parts: int) -> bytes:
    """A message of ``parts`` text parts whose first part is a multipart of two, the message and
    the multipart each with the Content-Type fields given (the first is read, the others are
    not)."""
    inner = b"".join(b"--IN\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(parts))
    types = [t for t in (first, second, third) if t is not None]
    block = "".join(f"Content-Type: {t}\r\n" for t in types)
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        + block.encode("latin-1")
        + b"\r\n--B0\r\n"
        + b'Content-Type: multipart/mixed; boundary="IN"\r\n'
        + block.replace("B0", "IN").encode("latin-1")
        + b"\r\n"
        + inner
        + b"--IN--\r\n--B0\r\nContent-Type: text/plain\r\n\r\ny\r\n--B0--\r\n"
    )


def test_a_second_content_type_decides_nothing() -> None:
    """The claim behind the answer above, over the readers' own: for an entity whose first
    Content-Type both readers read alike (a multipart of boundary ``B0``, then ``IN`` for the part
    inside it), whatever the second and the third field say (a type, a boundary of its own, one only
    compat32 finds, one only the readers find, one compat32 cannot read, a field of 33 KB), the
    door refuses and accepts what compat32's check does, with its error, at every limit. (Passes
    on 6bfbeea, which makes the old check for such an entity and gives the same answers: this is
    what makes leaving that check out right.)"""
    rng = random.Random(22)
    limits = [HeaderLimits(max_parts=n) for n in (1, 2, 3, 4, 6, 9, 500)] + [
        HeaderLimits(max_fields=3),
        HeaderLimits(max_bytes=0, max_field_bytes=80),
    ]
    for _ in range(80):
        first = rng.choice(['multipart/mixed; boundary="B0"', "multipart/mixed; boundary=B0"])
        raw = entity_with_types(
            first,
            rng.choice(SECOND_TYPES),
            rng.choice([None, None, *SECOND_TYPES]),
            rng.randint(1, 8),
        )
        for limit in limits:
            assert at_the_door(raw, limit) == c7ece7f_check(raw, limit), (raw[:300], limit)


def test_the_second_parse_of_a_message_the_counter_is_unsure_of_is_made_with_runs(
    the_old_checks: list[int],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the counter is unsure (a multipart Content-Type of more than 1 KiB, a field of 32 KB or
    more, one compat32 cannot read, a registry that forgot a header) the message is checked again by
    compat32: that parse takes the text out of the stream as the first does, so the cost of the
    doubt is the cost of the reading and not 11.8 x. (Fails on 6bfbeea: two parses, the second of
    line objects.)"""
    top = "multipart/mixed; x=" + "b" * 1500 + '; boundary="B0"'
    raw = (
        head()
        + f"Content-Type: {top}\r\n\r\n".encode()
        + multipart(NOTE, text_entity(rows(b"abc\r\n"))).split(b"\r\n\r\n", 1)[1]
    )
    taken = Taken(monkeypatch)
    MessageReading.of(raw, limits=DEFAULT_LIMITS)
    assert len(the_old_checks) == 1
    assert taken.text >= 4, taken.text  # (the reading's runs, and the second parse's)


# --------------------------------------------------------------------------- #
# The input: a line of megabytes, and the lines the standard library cuts a text into
# --------------------------------------------------------------------------- #


def pushed_by(stream_class: Any, pieces: list[str]) -> list[str]:
    """The lines ``stream_class`` pushes for ``pieces`` (fed with ``push``, then ``close``)."""
    seen: list[str] = []

    class Capture(stream_class):  # type: ignore[misc, valid-type]
        def pushlines(self, lines: list[str]) -> None:
            seen.extend(lines)

    stream = Capture(headerguard._Runs("\x00pyx-t-")) if stream_class is not Stock else Capture()
    for piece in pieces:
        stream.push(piece)
    stream.close()
    return seen


Stock = headerguard.BufferedSubFile


def cut_at_random(rng: random.Random, text: str) -> list[str]:
    cuts = sorted({rng.randrange(len(text) + 1) for _ in range(rng.choice([0, 1, 2, 5, 12]))})
    edges = [0, *cuts, len(text)]
    return [text[a:b] for a, b in zip(edges, edges[1:], strict=False) if b > a]


@pytest.mark.parametrize("limit", [3, 17, 64, 100_000])
def test_the_input_pushes_the_lines_the_standard_library_pushes(
    limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_RunSubFile.push`` and ``close`` cut a text into the lines the standard library's input
    does (``StringIO(newline="")``: CRLF, a lone CR, a lone LF; a last line with none; a CR at the
    end of a piece that an LF may follow in the next), for any cut of any text, with the length at
    which a partial line is kept as the pieces it came in as small as 3 characters and as large as
    never. (Passes on 6bfbeea: the input is the standard library's.)"""
    monkeypatch.setattr(headerguard, "_LONG_PARTIAL", limit, raising=False)
    rng = random.Random(limit)
    alphabet = ["a", "bc", "\r", "\n", "\r\n", "\n\n", "é", "\udcff", " ", "--B\r\n"]
    for _ in range(400):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 60)))
        if rng.random() < 0.3:
            text = "x" * rng.randrange(0, 200) + text
        pieces = cut_at_random(rng, text)
        assert pushed_by(headerguard._RunSubFile, pieces) == pushed_by(Stock, pieces), pieces


def test_a_line_of_megabytes_is_not_held_four_bytes_a_character_by_the_input() -> None:
    """The standard library keeps a partial line in a ``StringIO``, which widens it to four bytes a
    character when the line ends: a line of 8 MiB was 5 x the message in the input alone. The input
    keeps it as the pieces it came in, and cuts it once, when it ends: the pieces and the line,
    twice the line at the most. (Fails on 6bfbeea: 5 x.)"""
    import tracemalloc

    size = 4 * MIB
    pieces = ["y" * 65536 for _ in range(size // 65536)]
    stream = headerguard._RunSubFile(headerguard._Runs("\x00pyx-t-"))
    seen: list[int] = []
    stream.pushlines = lambda lines: seen.extend(map(len, lines))  # ty: ignore[invalid-assignment]
    tracemalloc.start()
    try:
        for piece in pieces:
            stream.push(piece)
        stream.push("\r\n")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert seen == [size + 2]
    assert peak <= 2.2 * size, f"{peak / size:.2f} x"


def test_a_line_of_megabytes_is_compared_with_the_message_a_piece_at_a_time() -> None:
    """The stream compares the lines it takes with the bytes of the message before it makes the
    token; the comparison encoded the whole stretch (a line of 8 MiB: 1 x the message more, and the
    reading of a message that is one such line was 6.3 x). It compares a piece at a time. (Fails on
    6bfbeea: the encoded copy of the line.)"""
    import tracemalloc

    from sending.test_text_parts import WaitingParser

    top = b"Content-Type: text/plain\r\n\r\n"
    raw = top + b"x" * (4 * MIB)
    runs = headerguard._Runs.for_message(raw, headerguard.DecodedMessage)
    assert runs is not None
    stream = headerguard._RunSubFile(runs, raw)
    stream._parser = WaitingParser()
    stream._iterating, stream._heading, stream._at = True, False, len(top)
    line = raw[len(top) :].decode("ascii")
    tracemalloc.start()
    try:
        taken = stream._taking_text([line])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(taken) == 1 and taken[0].startswith(runs.mark)
    assert peak < 512 * KIB, f"{peak / MIB:.2f} MiB"


# --------------------------------------------------------------------------- #
# The generator: a text written a piece at a time is the text the standard library writes
# --------------------------------------------------------------------------- #


def a_forward_of(rng: random.Random, size: int) -> bytes:
    from sending.test_text_parts import an_entity

    return head() + multipart(NOTE, forwarded(INNER + an_entity(rng, [b"B0"], size)))


def embedded_message_of(tree: Any) -> Any:
    return next(
        p.get_payload()[0]
        for p in tree.walk()
        if p.get_content_type() == "message/rfc822" and p.is_multipart()
    )


@pytest.mark.parametrize("piece", [7, 64, 1021])
def test_the_embedded_message_is_written_as_the_standard_generator_writes_it(
    piece: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message inside a message, written by ``as_bytes`` (a leaf that keeps runs, the preamble
    and the epilogue, a text of 8-bit bytes, a text with every line end, a base64 text) with the
    pieces it writes a text in as small as 7 bytes (so that a piece ends between the CR and the LF
    of a line end, and the generator must not cut them apart) is the bytes of the stock tree's
    generator, for the default policy (LF) and the SMTP policy (CRLF). A policy that asks for 7bit
    has the generator encode a text of 8-bit bytes with a copy of the leaf, which a leaf that keeps
    runs cannot give: it is refused, as a tree with such a leaf always was. (Passes on 6bfbeea: the
    leaves of a message inside a message have their text there, and the stock generator writes the
    same bytes; the pieces are this code's.)"""
    from pyexchangeserver.content.headerguard import SMTP_POLICY

    monkeypatch.setattr(headerguard, "_STRETCH_BYTES", piece, raising=False)
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    monkeypatch.setattr(headerguard, "_TEXT_RUN_BYTES", 1, raising=False)
    monkeypatch.setattr(headerguard, "FEED_CHUNK_BYTES", 211)
    rng = random.Random(piece)
    taken = Taken(monkeypatch)
    for _ in range(60):
        raw = a_forward_of(rng, rng.choice([1500, 6000]))
        lean, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
        embedded = embedded_message_of(lean)
        for policy in (None, SMTP_POLICY):
            ours = embedded.as_bytes(policy=policy)
            assert ours == embedded_message_of(stock).as_bytes(policy=policy), (raw, policy)
    assert taken.text > 100


def test_a_leaf_that_keeps_runs_is_refused_by_a_policy_that_wants_7bit_text() -> None:
    """A policy of 7bit text has the generator encode a text that holds 8-bit bytes, with a copy of
    the leaf it writes (a leaf that keeps runs holds the message it stands in, which a copy cannot
    take), and a generator that mangles ``From `` lines rewrites the text: a tree with such a leaf
    is refused for both, as it always was. (Fails on 6bfbeea: a tree with a leaf that keeps runs is
    refused for every policy, and ``as_bytes`` with the default one raises as well.)"""
    raw = CORPUS22B["forward: lines of three"]
    embedded = embedded_message_of(lean_tree(raw))
    assert any(part._text_pending for part in embedded.walk())
    assert len(embedded.as_bytes()) > 100 * KIB
    with pytest.raises(headerguard.LeanTreeError):
        embedded.as_bytes(policy=DEFAULT_POLICY.clone(cte_type="7bit"))
    out = io.BytesIO()
    generator = headerguard._RunsGenerator(out, mangle_from_=True, policy=DEFAULT_POLICY)
    with pytest.raises(headerguard.LeanTreeError):
        generator.flatten(embedded)


def test_a_tree_that_cannot_be_written_from_the_message_is_written_with_its_text_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If writing a leaf from the message fails (a token that is no run of text lines: it cannot
    happen), the leaves are given their text and the standard library writes the tree: the bytes
    are the same, and nothing is raised for a bug of ours. (Fails on 6bfbeea: there is nothing to
    write from.)"""
    raw = CORPUS22B["forward: lines of three"]
    embedded = embedded_message_of(lean_tree(raw))
    expected = embedded_message_of(parse_bytes(raw, DEFAULT_POLICY)).as_bytes()

    def broken(self: Any, payload: str, out: Any, newline: bytes) -> None:
        raise headerguard.RunsError("a token that is no run of text lines was written")

    monkeypatch.setattr(headerguard._Runs, "write_text", broken)
    assert embedded.as_bytes() == expected
    assert not any(part._text_pending for part in embedded.walk())


# --------------------------------------------------------------------------- #
# The matchers: asked what they take, never taken apart
# --------------------------------------------------------------------------- #

BOUNDARIES = ["B0", "", "a b", "a.b+c(d)[e]{2}|f^$", "é", "--", "-", "x" * 300, "a--", "B0 "]


def delimiter_lines(delimiter: str) -> list[str]:
    return [
        delimiter,
        delimiter + "\r\n",
        delimiter + "\n",
        delimiter + "\r",
        delimiter + "--\n",
        delimiter + "--  \t\r\n",
        delimiter + "  \t\n",
        delimiter + "x\n",
        delimiter + "-\n",
        delimiter + "---\n",
        " " + delimiter + "\n",
        "x" + delimiter,
        delimiter[:-1] + "\n",
        delimiter[1:] + "\n",
        delimiter.swapcase() + "\n",
        "",
        "\n",
    ]


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_the_matcher_of_a_boundary_is_the_one_the_standard_library_makes(boundary: str) -> None:
    """``_boundary_matcher`` gets the matcher the feed parser pushes for a part of that boundary by
    asking the parser (a tiny multipart is parsed and the matcher pushed is kept), and it takes the
    lines the parser's pattern takes: the delimiter, the closing form, blanks and a line end after
    it, and no other. (Fails on 6bfbeea: no such function.)"""
    matcher = headerguard._boundary_matcher(boundary)
    assert matcher is not None
    delimiter = "--" + boundary
    reference = re.compile(re.escape(delimiter) + r"(--)?[ \t]*(\r\n|\r|\n)?$")
    for line in delimiter_lines(delimiter):
        assert bool(matcher(line)) == bool(reference.match(line)), repr(line)
    assert headerguard._takes_a_delimiter(matcher, delimiter)


def test_a_boundary_that_is_no_line_has_no_matcher() -> None:
    """A boundary with a line end in it is no line of any message: the parser pushes no matcher for
    it, and the stream takes nothing in its multipart. (Fails on 6bfbeea: no such function.)"""
    for boundary in ("a\nb", "a\r\nb", "a\rb"):
        assert headerguard._boundary_matcher(boundary) is None, repr(boundary)


def test_a_matcher_is_known_by_what_it_takes_and_not_by_what_it_is() -> None:
    """The matcher of 3.12 is the ``match`` of a pattern and the matcher of 3.13 a closure: both
    are known, and so is any function that takes the same lines. One that takes a line with white
    space before the boundary, one that ignores case, and one that takes any line that begins with
    the delimiter are not known (a line they take is not text). (Fails on 6bfbeea: no such
    function.)"""
    delimiter = "--B0"
    stock = headerguard._boundary_matcher("B0")
    assert stock is not None

    def closure(line: str) -> Any:
        return stock(line)

    assert headerguard._takes_a_delimiter(closure, delimiter)
    assert headerguard._takes_a_delimiter(lambda line: stock(line), delimiter)
    assert not headerguard._takes_a_delimiter(lambda line: stock(line.lstrip()), delimiter)
    assert not headerguard._takes_a_delimiter(
        re.compile(re.escape(delimiter), re.IGNORECASE).match, delimiter
    )
    assert not headerguard._takes_a_delimiter(lambda line: line.startswith(delimiter), delimiter)
    assert not headerguard._takes_a_delimiter(lambda line: 1 / 0, delimiter)


def test_runs_stay_on_with_matchers_that_are_closures_and_off_when_one_takes_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream records a matcher when the parser pushes it and asks what it takes: a closure
    that takes the lines the matcher takes (what 3.13 pushes) keeps the runs of a multipart, the
    stream of a matcher that also takes a line with white space before the boundary takes none
    inside it, and nothing is read wrongly in either. (Fails on 6bfbeea: the matcher is taken
    apart, and a closure is not known.)"""
    feedparser = headerguard._FEEDPARSER
    original = feedparser.BufferedSubFile.push_eof_matcher
    raw = CORPUS22B["blanks: in a part of a multipart"]
    expected = dump22b(raw)

    def wrapping(change: Any) -> Any:
        def push(self: Any, matcher: Any) -> None:
            if matcher == feedparser.NLCRE.match:
                original(self, matcher)
            else:
                original(self, change(matcher))

        return push

    with monkeypatch.context() as patch:
        patch.setattr(
            feedparser.BufferedSubFile,
            "push_eof_matcher",
            wrapping(lambda matcher: lambda line: matcher(line)),
        )
        assert read_with_runs(raw, patch).text >= 2, "a closure is known"
        assert dump22b(raw) == expected
    with monkeypatch.context() as patch:
        patch.setattr(
            feedparser.BufferedSubFile,
            "push_eof_matcher",
            wrapping(lambda matcher: lambda line: matcher(line.lstrip())),
        )
        # (the parser itself ends a part at a line with white space before the boundary now: the
        # tree is another, and the stream takes none of the lines inside the multipart)
        assert read_with_runs(raw, patch).text == 0, "a matcher that takes more is not known"


# --------------------------------------------------------------------------- #
# The self-test at import: a preamble, a line read back, a closure -- and Python 3.13
# --------------------------------------------------------------------------- #

#: How a Python that reads a preamble or a pushed-back line another way is made: the source of the
#: parser's ``_parsegen`` is changed in a process of its own, before ``headerguard`` is imported.
CHANGES_OF_THE_PARSER = {
    "the preamble is read by iteration": textwrap.dedent(
        """
        import inspect, textwrap
        source = textwrap.dedent(inspect.getsource(feedparser.FeedParser._parsegen))
        reads = "self._input.readline()"
        at = source.index(reads, source.index("close_boundary_seen = False"))
        source = source[:at] + "next(self._input, '')" + source[at + len(reads):]
        namespace = {}
        exec(source, feedparser.__dict__, namespace)
        feedparser.FeedParser._parsegen = namespace["_parsegen"]
        """
    ),
    "a line is read back without the input being told": textwrap.dedent(
        """
        import inspect, textwrap
        source = textwrap.dedent(inspect.getsource(feedparser.FeedParser._parsegen))
        told, quietly = "self._input.unreadline(line)", "self._input._lines.appendleft(line)"
        assert told in source
        namespace = {}
        exec(source.replace(told, quietly), feedparser.__dict__, namespace)
        feedparser.FeedParser._parsegen = namespace["_parsegen"]
        """
    ),
}

#: The matchers a Python makes as closures (3.13's boundary matcher is one): the runs stay on.
EQUIVALENT_MATCHERS = textwrap.dedent(
    """
    original = feedparser.BufferedSubFile.push_eof_matcher
    def push(self, matcher):
        if matcher == feedparser.NLCRE.match:
            original(self, matcher)
            return
        def closure(line, matcher=matcher):
            return matcher(line)
        original(self, closure)
    feedparser.BufferedSubFile.push_eof_matcher = push
    """
)


def imported_with(change: str, python: str | None = None) -> subprocess.CompletedProcess[str]:
    """``headerguard`` imported in a process of its own after ``change`` was made to the standard
    library's feed parser: what its log said (warnings and up) and the two switches."""
    code = (
        "import email.feedparser as feedparser\n"
        + change
        + "\nimport logging, sys\n"
        + "logging.basicConfig(level=30, stream=sys.stdout, format='LOG %(message)s')\n"
        + "import pyexchangeserver.content.headerguard as headerguard\n"
        + "print('RUNS', headerguard.RUNS_ENABLED, 'TEXT', headerguard.TEXT_RUNS_ENABLED)\n"
    )
    return subprocess.run(
        [python or sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(headerguard.__file__).parents[2])},
    )


@pytest.mark.parametrize("change", list(CHANGES_OF_THE_PARSER))
def test_the_self_test_covers_a_preamble_and_a_line_read_back(change: str) -> None:
    """The self-test runs a preamble with lines that begin like its boundary, a preamble whose
    boundary line ends a piece (the parser has read it back and waits for the part behind it), and
    a header block that runs into its text (the first line of the text is read back). A Python
    that read the preamble by iteration would have the stream take the first boundary line into
    the text, and one that read a line back without telling the input would have it take the
    lines of the part for a preamble: the trees differ, and the runs of text lines are off, once,
    with the log saying so (F8 of the review of 2-22). (Fails on 6bfbeea: the self-test has no
    preamble and no line read back, so both Pythons keep the runs on and read messages wrongly.)"""
    done = imported_with(CHANGES_OF_THE_PARSER[change])
    assert done.returncode == 0, done.stderr[-2000:]
    lines = done.stdout.strip().splitlines()
    assert lines[-1] == "RUNS True TEXT False", (change, lines)
    warnings = [line for line in lines if "runs of text lines" in line]
    assert len(warnings) == 1 and "TEXT_RUNS_ENABLED" in warnings[0], (change, lines)


def test_the_self_test_keeps_the_runs_on_for_matchers_that_are_closures() -> None:
    """What 3.13 pushes for a boundary is a closure; the self-test and the stream know a matcher by
    what it takes (2-22's tests have the matcher that takes more). (Fails on 6bfbeea: a matcher
    that is not the ``match`` of a pattern is not known.)"""
    done = imported_with(EQUIVALENT_MATCHERS)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines() == ["RUNS True TEXT True"]


def python_3_13() -> str | None:
    """A Python 3.13 on this machine: on the PATH, or one ``uv`` manages."""
    found = shutil.which("python3.13")
    if found:
        return found
    for root in (Path.home() / ".local/share/uv/python",):
        for candidate in sorted(root.glob("cpython-3.13*/bin/python3.13")):
            return str(candidate)
    return None


THIRTEEN = (
    "from __future__ import annotations\nimport inspect, json, sys\n"
    + inspect.getsource(same_tree)
    + textwrap.dedent(
        """
    import pyexchangeserver.content.headerguard as hg
    out = {"version": sys.version.split()[0], "runs": hg.RUNS_ENABLED, "text": hg.TEXT_RUNS_ENABLED}
    shapes = json.load(open(sys.argv[1]))
    count = {"n": 0}
    real = hg._Runs.add_text
    def add_text(self, a, b):
        count["n"] += 1
        return real(self, a, b)
    hg._Runs.add_text = add_text
    from pyexchangeserver.content.headerguard import DecodedMessage, DEFAULT_POLICY
    out["same"], out["tokens"] = {}, {}
    for name, path in shapes.items():
        raw = open(path, "rb").read()
        count["n"] = 0
        taken = hg.parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage)
        out["tokens"][name] = count["n"]
        hg.TEXT_RUNS_ENABLED = False
        whole = hg.parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage)
        hg.TEXT_RUNS_ENABLED = out["text"]
        out["same"][name] = same_tree(taken, whole)
    print(json.dumps(out))
    """
    )
)

SHAPES_FOR_THE_INTERPRETERS = [
    "forward: lines of three",
    "forward: a multipart with a preamble and an epilogue",
    "blanks: CRLF only",
    "blanks: in a part, then a boundary",
    "preamble: lines that begin like the boundary",
    "preamble: the inner boundary line ends the inner preamble",
    "epilogue: lookalikes",
    "two types: a large preamble",
    "dashes: 40 deep, lookalikes of each level",
    "lines: one of 600 KiB, then lines, then one",
]


@pytest.mark.parametrize("python", ["this", "3.13"])
def test_the_runs_of_text_lines_work_on_python_3_13_as_on_this_one(
    python: str, tmp_path: Path
) -> None:
    """Python 3.13 makes the boundary matcher a closure, and the self-test turned the runs off there
    (a warning, and the saving gone for every dev venv on 3.13). They are on now, take runs from the
    messages of a preamble, an epilogue, blank lines and a forward, and build the tree the parser
    builds without them. The same process on this interpreter is the control. (Fails on 6bfbeea
    for both: on 3.13 the runs are off, and on this interpreter the preamble, the blank lines and
    the forward take no run there. Skipped where there is no Python 3.13.)"""
    interpreter = sys.executable if python == "this" else python_3_13()
    if interpreter is None:
        pytest.skip("no Python 3.13 on this machine")
    shapes = {}
    for name in SHAPES_FOR_THE_INTERPRETERS:
        path = tmp_path / f"{len(shapes)}.eml"
        path.write_bytes(CORPUS22B[name])
        shapes[name] = str(path)
    listing = tmp_path / "shapes.json"
    listing.write_text(json.dumps(shapes), encoding="utf-8")
    done = subprocess.run(
        [interpreter, "-c", THIRTEEN, str(listing)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(headerguard.__file__).parents[2])},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert (got["runs"], got["text"]) == (True, True), got
    assert all(got["same"].values()), got["same"]
    assert all(count >= 1 for count in got["tokens"].values()), got["tokens"]


# --------------------------------------------------------------------------- #
# What the ways in store and send of these shapes
# --------------------------------------------------------------------------- #

#: A message of the paths below is about this big: the parser reads it in three pieces.
PATH_SIZE_22B = 150 * KIB


def path_forward(*, sender: str, to: str) -> bytes:
    return head(sender=sender, to=to) + multipart(
        NOTE, forwarded(INNER + text_entity(rows(b"abc\r\n", PATH_SIZE_22B), cte="8bit"))
    )


def path_forward_with_a_page(*, sender: str, to: str) -> bytes:
    return head(sender=sender, to=to) + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(rows(b"abc\r\n", PATH_SIZE_22B // 2)),
                text_entity(rows(b"<b>x</b>\r\n", PATH_SIZE_22B // 2), ctype="text/html"),
                boundary="IN",
                subtype="alternative",
                preamble=rows(b"def\r\n", 5 * KIB),
            )
        ),
    )


def path_blanks(*, sender: str, to: str) -> bytes:
    return head(sender=sender, to=to) + text_entity(rows(b"\r\n", PATH_SIZE_22B), cte="8bit")


def path_preamble(*, sender: str, to: str) -> bytes:
    return head(sender=sender, to=to) + multipart(NOTE, preamble=rows(b"abc\r\n", PATH_SIZE_22B))


def path_epilogue(*, sender: str, to: str) -> bytes:
    return head(sender=sender, to=to) + multipart(
        NOTE, preamble=rows(b"def\r\n", 5 * KIB), epilogue=rows(b"abc\r\n", PATH_SIZE_22B)
    )


def path_two_types(*, sender: str, to: str) -> bytes:
    return twice(
        head(sender=sender, to=to) + multipart(text_entity(rows(b"abc\r\n", PATH_SIZE_22B)))
    )


PATH_SHAPES_22B: dict[str, Any] = {
    "a forward": path_forward,
    "a forward of a page, with a preamble": path_forward_with_a_page,
    "blank lines": path_blanks,
    "a preamble": path_preamble,
    "an epilogue": path_epilogue,
    "a second Content-Type": path_two_types,
}

PATH_CASES_22B: list[tuple[str, str]] = [
    *(("inbound", shape) for shape in PATH_SHAPES_22B),
    *(("smtp_587", shape) for shape in ("a forward", "a preamble", "a second Content-Type")),
    *(("eas_sendmail", shape) for shape in ("a forward", "blank lines")),
    *(("ews_sendonly", shape) for shape in ("a forward", "a preamble")),
    ("ews_sendandsave", "a forward"),
    ("ews_senditem", "a forward of a page, with a preamble"),
    ("rule_forward", "a forward"),
    ("rule_redirect", "a forward"),
    ("rule_redirect", "a preamble"),
]

#: (path, shape) -> the digest of what 6bfbeea stored and sent (``sc.dump_world``: the wire message
#: and the queue, the rows of every copy, the answer, the refusals logged: the attachment row of a
#: forward is the embedded message written out), recorded on a ``git archive`` of it.
#: (``ews_senditem`` was recorded again when a draft got the time it is sent for its Date.)
GOLDEN22B_PATHS: dict[tuple[str, str], str] = {
    ("eas_sendmail", "a forward"): "cccbb604f2b13477727cdee1",
    ("eas_sendmail", "blank lines"): "1831665619091520bb2a06a2",
    ("ews_sendandsave", "a forward"): "36c5e25b8cce22c67cb84d2f",
    ("ews_sendonly", "a forward"): "39cbba812708844298d06559",
    ("ews_sendonly", "a preamble"): "5600838382d9836347236599",
    ("ews_senditem", "a forward of a page, with a preamble"): "581a8edf1af9d14ae9d77963",
    ("inbound", "a forward"): "322e6134ad4857ab9b65daa3",
    ("inbound", "a forward of a page, with a preamble"): "40ef8d09fe8f255d5641bab4",
    ("inbound", "a preamble"): "61212cfe4afaead5a29ed398",
    ("inbound", "a second Content-Type"): "d2f80d567a5be614fb8f32dc",
    ("inbound", "an epilogue"): "77e2133ee628ff9a9f911920",
    ("inbound", "blank lines"): "2956429f61a95f26109c7d72",
    ("rule_forward", "a forward"): "1c88f358d7655b98e53d51d2",
    ("rule_redirect", "a forward"): "a94c2fe321791756f063bcac",
    ("rule_redirect", "a preamble"): "450e7a5c1a5dbef38b997953",
    ("smtp_587", "a forward"): "3d1a957c4d6ce39e4986fe98",
    ("smtp_587", "a preamble"): "4e4350fd002991953f457163",
    ("smtp_587", "a second Content-Type"): "3b6d9e028d788ea646c59f5f",
}


async def run_case_22b(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path on one message of these shapes, in a fresh world: the answer, the refusals logged
    and everything stored and queued."""
    from_outside = path in ("inbound", "rule_forward", "rule_redirect")
    raw = PATH_SHAPES_22B[shape](
        sender=sc.SENDER if from_outside else sc.ALICE,
        to=sc.BOB if from_outside else f"{sc.BOB}, {sc.CAROL}",
    )
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        result: dict[str, Any]
        try:
            if path == "inbound":
                result = await sc.inbound(env, raw)
            elif path == "rule_forward":
                result = await sc.inbound(env, raw, rule=(sc.BOB, "forward", sc.DAN))
            elif path == "rule_redirect":
                result = await sc.inbound(env, raw, rule=(sc.BOB, "redirect", sc.DAN))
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


@pytest.mark.parametrize(
    ("path", "shape"), PATH_CASES_22B, ids=[f"{p}: {s}" for p, s in PATH_CASES_22B]
)
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_what_is_stored_and_sent_of_these_shapes_is_what_6bfbeea_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way in on messages of 150 KiB of the shapes above (a forward of a text, a forward of a
    page with a preamble, blank lines, a preamble, an epilogue, a second Content-Type): the wire
    message and the queue, the rows of every copy (item, recipients, the attachment that is the
    embedded message, properties) and the answer the client got, digested; the digests are those of
    6bfbeea. (Passes on 6bfbeea, where the digests were recorded.)"""
    result = await run_case_22b(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        record(f"{path}: {shape}", result, digest, "golden22b_paths.txt")
        return
    assert GOLDEN22B_PATHS, "the digests of 6bfbeea have not been recorded"
    assert digest == GOLDEN22B_PATHS[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_path_case_has_its_digest_and_every_digest_its_case() -> None:
    """(Passes on 6bfbeea once the table is recorded.)"""
    assert set(GOLDEN22B_PATHS) == set(PATH_CASES_22B)


# --------------------------------------------------------------------------- #
# The stream cut at every place: a preamble, a forward, a nest, against the parser alone
# --------------------------------------------------------------------------- #

BOUNDARY_NAMES = ["B", "BB", "A-B", "x y", "q", "B-"]
PLAIN_LINES = [
    "abc",
    "",
    " ",
    "\t",
    "Key: value",
    "From someone@example.com Mon Jan 1",
    "Subject: not a header",
    "--",
    "-- ",
    "----",
    "text -- text",
    "café",
]


def a_lookalike(rng: random.Random, names: list[str]) -> str:
    """A line that is, or looks like, a boundary line of one of the multiparts around it."""
    name = rng.choice(names or BOUNDARY_NAMES)
    return rng.choice(
        [
            "--" + name,
            "--" + name + "--",
            "--" + name + "  \t",
            "--" + name + "x",
            "-- " + name,
            "--" + name.lower() + "z",
            " --" + name,
            "---" + name,
            "--" + name + "-",
            "--" + name[:-1],
            "--" + name.swapcase(),
        ]
    )


def a_few_lines(rng: random.Random, names: list[str], count: int, end: str) -> str:
    out = []
    for _ in range(count):
        roll = rng.random()
        out.append(a_lookalike(rng, names) if roll < 0.35 else rng.choice(PLAIN_LINES))
        out.append(end if rng.random() < 0.9 else rng.choice(["\r\n", "\n", "\r"]))
    return "".join(out)


def a_nest(rng: random.Random, outer: list[str], depth: int, end: str) -> str:
    """An entity: a text, a multipart (a preamble of lines that look like its boundary and the
    boundaries around it, parts, an epilogue), or a message inside a message."""
    roll = rng.random()
    if depth >= 3 or roll < 0.3:
        headers = rng.choice(
            ["Content-Type: text/plain", "Content-Type: text/html", "", "Content-Type: text/plain"]
        )
        block = (headers + end if headers else "") + end
        return block + a_few_lines(rng, outer, rng.randint(1, 12), end)
    if roll < 0.45:
        inner = "Subject: inner" + end + a_nest(rng, outer, depth + 1, end).lstrip("\r\n")
        return "Content-Type: message/rfc822" + end + end + inner
    name = rng.choice(BOUNDARY_NAMES)
    names = [name, *outer]
    out = f'Content-Type: multipart/mixed; boundary="{name}"' + end + end
    if rng.random() < 0.8:
        out += a_few_lines(rng, names, rng.randint(1, 14), end)
    for _ in range(rng.randint(0, 3)):
        out += "--" + name + rng.choice(["", "  \t", ""]) + end
        out += a_nest(rng, names, depth + 1, end)
    if rng.random() < 0.85:
        out += "--" + name + "--" + rng.choice([end, end, ""])
    if rng.random() < 0.5:
        out += a_few_lines(rng, names, rng.randint(1, 10), end)
    return out


def a_message_to_cut(rng: random.Random) -> bytes:
    end = rng.choice(["\r\n", "\r\n", "\n", "\r"])
    text = "From: a@example.com" + end + "MIME-Version: 1.0" + end
    return (text + a_nest(rng, [], 0, end)).encode("utf-8", "surrogateescape")


def lean_signature(tree: Any) -> list[Any]:
    """Every entity of a tree: its type, header fields, defects, preamble and epilogue, and for a
    leaf the bytes and (where it has kept them) the text, asked for in the order given."""
    out: list[Any] = []
    for part in tree.walk():
        entry = [
            part.get_content_type(),
            [(k, str(v)) for k, v in part.raw_items()],
            [type(d).__name__ for d in part.defects],
            part.preamble,
            part.epilogue,
            part.get_unixfrom(),
        ]
        if not part.is_multipart():
            entry.append(part.get_payload(decode=True))
            entry.append(part.get_payload())
            entry.append([type(d).__name__ for d in part.defects])
        out.append(entry)
    return out


def cutting(cuts: list[int]) -> Any:
    def feeder(parser: Any, raw: bytes) -> Any:
        edges = [0, *sorted({c for c in cuts if 0 < c < len(raw)}), len(raw)]
        for start, stop in zip(edges, edges[1:], strict=False):
            if stop > start:
                parser.feed(raw[start:stop])
        return parser.close()

    return feeder


@pytest.mark.parametrize("run", [1, 6])
def test_the_stream_cut_at_every_place_builds_the_tree_the_parser_alone_builds(
    run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Messages made to hurt the stream (preambles of lines that begin like the boundary of the
    multipart and of the ones around it, a boundary line with blanks or without a line end, blank
    lines, header-like lines, nested multiparts, a message inside a message, every line end) are
    cut in two at EVERY place, in three at random places and in many, with a run of ``run`` bytes
    or more taken (so every stretch is): the lean tree, read the bytes first and the text first, is
    the standard library's tree; so are the counts of the structure check. This is the review's
    sweep of the stream for the cases 2-22b added, and what shows the preamble's state tracking
    right. (Fails on 6bfbeea: it has no check parse to sweep, ``_check_parse``.)"""
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    monkeypatch.setattr(headerguard, "_TEXT_RUN_BYTES", run, raising=False)
    rng = random.Random(run)
    taken = Taken(monkeypatch)
    checked = 0
    for _ in range(30):
        raw = a_message_to_cut(rng)
        with monkeypatch.context() as patch:
            patch.setattr(headerguard, "TEXT_RUNS_ENABLED", False)
            patch.setattr(headerguard, "RUNS_ENABLED", False)
            want = lean_signature(parse_bytes(raw, DEFAULT_POLICY))
            counter = headerguard._EntityCounter(headerguard._CheckMessage, 10**9)
            headerguard._check_parse(raw, counter, None)
            want_count = counter.count
        plans = [[at] for at in range(1, len(raw))]
        plans += [sorted(rng.sample(range(1, len(raw)), 2)) for _ in range(30) if len(raw) > 3]
        plans += [
            sorted(rng.sample(range(1, len(raw)), min(len(raw) - 1, many)))
            for many in (5, 12, 40)
            for _ in range(8)
            if len(raw) > 3
        ]
        for cuts in plans:
            with monkeypatch.context() as patch:
                patch.setattr(headerguard, "_feed_in_pieces", cutting(cuts))
                lean = parse_bytes(raw, DEFAULT_POLICY, factory=headerguard.DecodedMessage)
                got = lean_signature(lean)
                runs = headerguard._Runs.for_check(raw)
                counter = headerguard._EntityCounter(headerguard._CheckMessage, 10**9)
                headerguard._check_parse(raw, counter, runs)
            assert [e[:6] for e in got] == [e[:6] for e in want], (raw, cuts)
            assert got == want, (raw, cuts)
            assert counter.count == want_count, (raw, cuts)
            checked += 1
    assert checked > 5000 and taken.text > 1000, (checked, taken.text)


# --------------------------------------------------------------------------- #
# What the item counts: matcher calls, mistakes, and what the check decodes
# --------------------------------------------------------------------------- #


def test_a_deep_stack_of_matchers_is_asked_only_of_the_lines_that_begin_with_a_delimiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """240 nested multiparts with lines of dashes that are no boundary: ``readline`` asks every
    matcher of the stack of every line (240 regular expressions for each of 84 thousand lines at
    2 MiB: 20 million calls, 13 s at 8 MiB), and the stream asked the same of the lines it took.
    It asks the lines that begin with the delimiter of a boundary on the stack, found in the text
    of the piece without a visit to the others, so the matchers see the lines of the first piece
    (which the parser reads before it knows what it is reading) and no more. Counted, not timed.
    (Fails on 6bfbeea: every line is asked of every matcher.)"""
    raw = nest(240, rows(b"--x not a boundary line\r\n", 2 * MIB))
    feedparser = headerguard._FEEDPARSER
    original = feedparser.BufferedSubFile.push_eof_matcher
    calls = [0]

    def push(self: Any, matcher: Any) -> None:
        if matcher == feedparser.NLCRE.match:
            original(self, matcher)
            return

        def counted(line: str, matcher: Any = matcher) -> Any:
            calls[0] += 1
            return matcher(line)

        original(self, counted)

    monkeypatch.setattr(feedparser.BufferedSubFile, "push_eof_matcher", push)
    MessageReading.of(raw, limits=DEFAULT_LIMITS)
    assert calls[0] < 2_000_000, calls[0]


def test_a_run_of_base64_lines_left_in_a_preamble_is_a_mistake_and_the_message_is_read_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A preamble that holds a run of base64 lines (the first piece is read before the parser is
    known to be in a preamble, so a run of lines that look like base64 may be one) is made the text
    where it is set; if it were not, the token left in it would be a mistake and the message is
    parsed again without runs, as it always was. Runs of text lines alone are no mistake: they stay
    until the preamble is read. (Fails on 6bfbeea: the preamble is not tokens, and there is no
    ``_lazy_lines`` to undo.)"""
    raw = CORPUS22B["preamble: lines that look like base64"]
    expected = reading_dump(raw)
    with caplog.at_level(logging.WARNING, logger=headerguard.logger.name):
        assert reading_dump(raw) == expected
    assert not [r for r in caplog.records if "read whole" in r.getMessage()]
    with monkeypatch.context() as patch:
        patch.setattr(headerguard._RunsEntity, "_lazy_lines", lambda self, text: text)
        with caplog.at_level(logging.WARNING, logger=headerguard.logger.name):
            assert reading_dump(raw) == expected
    assert any("read whole" in record.getMessage() for record in caplog.records)


def test_the_check_decodes_nothing_and_takes_a_file_for_text() -> None:
    """The structure check reads no part, so the runs of base64 lines of a file are text like any
    other to it: the file is a token, and nothing is decoded for a message the check refuses or
    accepts on the count of its parts (the lean reading, which does decode them, has its own runs).
    (Fails on 6bfbeea: the check has no runs at all.)"""
    data = random.Random(3).randbytes(300 * KIB)
    raw = head() + multipart(
        NOTE,
        entity(
            "Content-Type: application/pdf",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="a.pdf"',
            body=base64.encodebytes(data).replace(b"\n", b"\r\n"),
        ),
    )
    with pytest.MonkeyPatch.context() as patch:
        taken = Taken(patch)
        HeaderLimits().check(raw)
    assert taken.text >= 2 and taken.base64 == 0, (taken.text, taken.base64)


# --------------------------------------------------------------------------- #
# The peaks, at 8 MiB
# --------------------------------------------------------------------------- #


def check_peak(raw: bytes) -> float:
    """The most Python memory ``HeaderLimits.check(raw)`` held above what was held before it, in
    multiples of ``raw``."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        DEFAULT_LIMITS.check(raw)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    return peak / len(raw)


OCTET = "application/octet-stream"
#: shape -> (the message at a size, the most the reading of it may hold at its peak in multiples of
#: the message). A bound is what the shape costs now, rounded up; the target of the stage is 3 x,
#: and the gates (``test_gates.py``) keep 5 % off it. What 6bfbeea held is in the message
#: of the failure there: forward 13.9, CRLFs 26.6, preamble 11.8, one line 6.3, a part that is no
#: text 11.8.
PEAKS_22B: dict[str, tuple[Any, float]] = {
    "a forwarded message whose text is large": (
        lambda n: forward_of(text_entity(rows(b"abc\r\n", n), cte="8bit")),
        1.8,
    ),
    "a body of CRLFs": (lambda n: one_part(rows(b"\r\n", n), cte="8bit"), 1.7),
    "a body of lone CRs": (lambda n: one_part(rows(b"\r", n), cte="8bit"), 1.7),
    "a multipart preamble": (lambda n: head() + multipart(NOTE, preamble=rows(b"abc\r\n", n)), 0.4),
    "a multipart epilogue": (lambda n: head() + multipart(NOTE, epilogue=rows(b"abc\r\n", n)), 0.4),
    "a multipart with a second Content-Type": (
        lambda n: twice(head() + multipart(text_entity(rows(b"abc\r\n", n)))),
        1.2,
    ),
    "one line": (lambda n: one_part(b"x" * n, cte="8bit"), 2.2),
    "one line of html": (
        lambda n: one_part(
            b"<html><body>" + rows(b"<p>Hello <b>world</b></p>", n) + b"</body></html>",
            ctype="text/html; charset=utf-8",
        ),
        2.2,
    ),
    "quoted-printable with soft breaks": (
        lambda n: one_part(
            rows(b"x" * 75 + b"=\r\n", n) + b"caf=C3=A9\r\n", cte="quoted-printable"
        ),
        2.1,
    ),
    "a part that is no text": (
        lambda n: (
            head() + multipart(NOTE, text_entity(rows(b"abc\r\n", n), ctype=OCTET, cte="7bit"))
        ),
        1.2,
    ),
    "240 nested multiparts of lines of dashes": (
        lambda n: nest(240, rows(b"--x not a boundary line\r\n", n)),
        0.7,
    ),
}


@pytest.mark.parametrize("shape", list(PEAKS_22B))
def test_a_shape_of_the_item_is_read_within_its_bound_at_8_mib(shape: str) -> None:
    """``MessageReading.of`` of 8 MiB, with the limits of the door: the Python memory at its peak,
    in multiples of the message. (Fails on 6bfbeea for every shape but the last, whose cost was
    time, 10 s of CPU at 8 MiB: ``test_a_deep_stack_of_matchers_is_asked_only_of_the_lines...``
    counts it.)"""
    make, bound = PEAKS_22B[shape]
    raw = make(8 * MIB)
    peak, reading = reading_peak(raw)
    assert reading.parsed is not None
    assert peak <= bound, f"{shape}: {peak:.2f} x the message; the bound is {bound} x"


#: shape -> (the message at a size, the bound), for the structure check that every door makes.
CHECK_PEAKS_22B: dict[str, tuple[Any, float]] = {
    "a multipart with a large text part": (lambda n: in_multipart(rows(b"abc\r\n", n)), 0.4),
    "a forwarded message whose text is large": (
        lambda n: forward_of(text_entity(rows(b"abc\r\n", n), cte="8bit")),
        0.4,
    ),
    "a multipart preamble": (lambda n: head() + multipart(NOTE, preamble=rows(b"abc\r\n", n)), 0.4),
    "a multipart with a second Content-Type": (
        lambda n: twice(head() + multipart(text_entity(rows(b"abc\r\n", n)))),
        0.4,
    ),
}


@pytest.mark.parametrize("shape", list(CHECK_PEAKS_22B))
def test_the_structure_check_of_8_mib_holds_a_fraction_of_the_message(shape: str) -> None:
    """``HeaderLimits.check`` parses with ``compat32`` to count the entities, and the standard
    library's parser kept every line of every part: 11.8 x the message. Now the text of a part is a
    token. (Fails on 6bfbeea: 11.8 x.)"""
    make, bound = CHECK_PEAKS_22B[shape]
    raw = make(8 * MIB)
    peak = check_peak(raw)
    assert peak <= bound, f"{shape}: {peak:.2f} x the message; the bound is {bound} x"
