"""The residual shapes are read in runs too.

Item 2-22b took every text shape of the review to the target, and measured what it left (at 8 MiB,
in multiples of the message, on 6bfbeea and on c924128 alike): a leaf that declares base64 over
lines that are not runs of one width, or are no base64 (12.8 x for lines of three characters, 3.7 x
for irregular widths), a uuencoded text (7.0 x), 480 parts of 17 KiB (2.9 x), a multipart that
declares base64 over a preamble of base64-looking lines (2.0 x), and a forwarded multipart with a
preamble and an epilogue of 4 MiB each (2.6 x). Any sender on port 25 chooses them.

The root causes, and what these tests pin:

* **A leaf that declares base64 kept the lines that are no run of base64 as line objects.** The
  stream takes them as runs of text lines now, before, between and after the runs of base64 lines
  (``_RunSubFile._taking``; a stretch whose line objects would cost more than its token), and the
  lean reader decodes the leaf from the pieces a piece at a time (``_Runs.decode``): whole groups
  of four characters as they come, and what ``decode_b`` answers for the rest. The answer is the
  standard library's for every text: the alphabet and its padding decode piecewise, bytes that are
  none of the alphabet are discarded as the second try of ``decode_b`` discards them, and for any
  other text (a padding that is not at the end) the text is made once and ``decode_b`` itself
  answers (``test_a_base64_leaf_is_decoded_as_the_standard_library_decodes_it``). A leaf with a
  byte that is not ASCII in its lines is decoded like any other (it was left to the reader, which
  made its text: 28.4 x for lines of four characters); one stray line among the thousands of an
  attachment's no longer makes the text of the whole leaf; a transfer encoding that says base64
  in another form (a comment after it, an encoded word, quotes, two fields: the lean reader and
  the stream cannot be told to read the same) takes the lines as text like any other leaf, and
  the reader decodes the leaf from the stretches or gives them as its bytes; and a line of
  megabytes followed by others is held once at a time (``_RunSubFile._crack``).
* **A uuencoded leaf was left to the standard library's decode**, which cuts the text into a list
  of its lines and joins the decoded lines (``email.message._decode_uu``). The leaf keeps its runs,
  and the reader decodes from them a line at a time with the same steps
  (``test_the_streaming_uu_decode_is_the_standard_librarys``); a Python whose decode is not the one
  that was tried at import has the leaf left to its text.
* **The reader held the text of every part twice** while it joined them. A leaf of the lean tree is
  read once, and lets go of its text when the reader has it (``DecodedMessage.release_text``).
* **A multipart that declares base64 had its preamble taken as runs of base64**, and the runs of
  base64 lines of a first piece were made the text again. The transfer encoding of a multipart is
  nothing the parser decodes; and a run of base64 lines whose place in the message is known is
  given back as the stretch it was (``_Runs.give_base64_back``), so that a preamble is a few tokens.
* **The generator made the preamble and the epilogue of an embedded multipart the text**; it
  writes them from the message now (``_RunsGenerator._handle_multipart``).

Each test says whether it fails on c924128 (the code before the item). The digests of ``GOLDEN22C``
were recorded twice on a ``git archive`` of it with ``PYX_GOLDEN_DIR`` (see
``test_text_parts.py`` for how).
"""

from __future__ import annotations

import base64
import binascii
import inspect
import itertools
import json
import os
import random
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from pyexchangeserver.content import headerguard, mime
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, parse_bytes, transfer_encoding
from sending.test_text_parts import (
    ICS,
    KIB,
    MIB,
    SIZE,
    Taken,
    digest_of,
    entity,
    head,
    lean_tree,
    multipart,
    one_part,
    reading_peak,
    rows,
    small_pieces,
    text_entity,
)
from sending.test_text_shapes import (
    INNER,
    NOTE,
    check_peak,
    dump22b,
    forward_of,
    forwarded,
    python_3_13,
    read_with_runs,
    record,
)

#: ``PYX_GOLDEN_DIR=<dir>`` records the digests of this file instead of asserting them.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #

#: The bytes a base64 text is made of, and the texts they make (a length that is, and is not, a
#: whole number of groups; with the padding of one and of two characters).
DATA = random.Random(5).randbytes(120_000)
E0 = base64.b64encode(DATA)  # whole groups
E1 = base64.b64encode(DATA[:-1])  # ends in "="
E2 = base64.b64encode(DATA[:-2])  # ends in "=="
WIDTHS = (72, 76, 68, 64, 60)


def wrap(
    text: bytes,
    widths: Any = WIDTHS,
    eol: bytes = b"\r\n",
    *,
    last: bool = True,
    seed: int = 1,
) -> bytes:
    """``text`` cut into lines of widths chosen at random from ``widths``, each ended ``eol`` (the
    last one too, unless ``last`` is False)."""
    rng = random.Random(seed)
    widths = tuple(widths)
    lines = []
    at = 0
    while at < len(text):
        width = rng.choice(widths)
        lines.append(text[at : at + width])
        at += width
    return eol.join(lines) + (eol if last else b"")


def attached(
    body: bytes, *, cte: str | None = "base64", ctype: str = "application/octet-stream"
) -> bytes:
    """A note and a part of ``ctype`` whose lines are ``body``, under the header block of
    ``head()``."""
    fields = [f"Content-Type: {ctype}"] + ([f"Content-Transfer-Encoding: {cte}"] if cte else [])
    return head() + multipart(NOTE, entity(*fields, body=body))


def with_junk(text: bytes, junk: bytes, every: int, seed: int = 2) -> bytes:
    """``text`` with a byte of ``junk`` after every ``every`` characters, more or less."""
    rng = random.Random(seed)
    out = bytearray()
    for at in range(0, len(text), every):
        out += text[at : at + every]
        out.append(rng.choice(junk))
    return bytes(out)


def uu_text(data: bytes, *, backtick: bool = True) -> list[bytes]:
    """``data`` as the lines of a uuencoded text (the line end not on them)."""
    return [
        binascii.b2a_uu(data[at : at + 45], backtick=backtick).rstrip(b"\n")
        for at in range(0, len(data), 45)
    ]


QUICK = b"The quick brown fox jumps over the lazy dog\r\n" * 3000


def uu_body(
    end: bytes = b"\r\n",
    *,
    begin: bytes = b"begin 644 f.txt",
    close: bytes | None = None,
    mid: list[bytes] | None = None,
    lines: list[bytes] | None = None,
) -> bytes:
    made = lines if lines is not None else uu_text(QUICK)
    if mid is not None:
        made = [*made[: len(made) // 2], *mid, *made[len(made) // 2 :]]
    tail = b"`" + end + b"end" + end if close is None else close
    return begin + end + end.join(made) + end + tail


def corpus22c() -> dict[str, bytes]:
    c: dict[str, bytes] = {}
    # --- a leaf that declares base64: the lines that are no runs of one width
    c["b64: lines of three characters (a text of whole groups)"] = one_part(
        rows(b"abc\r\n", SIZE - SIZE % 20), cte="base64"
    )
    c["b64: lines of three characters (a group cut)"] = one_part(
        rows(b"abc\r\n", SIZE - 25),
        cte="base64",  # (32763 lines: a character more than groups)
    )
    c["b64: an ordinary attachment (76 columns)"] = attached(wrap(E0, [76]))
    c["b64: an ordinary attachment (64 columns, LF)"] = attached(wrap(E1, [64], b"\n"))
    c["b64: an ordinary attachment, a short last line and padding"] = attached(wrap(E2, [76]))
    c["b64: wide lines (200 columns)"] = attached(wrap(E0, [200]))
    c["b64: the message is the part"] = (
        head()
        + b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + wrap(E0)
    )
    c["b64: irregular widths"] = attached(wrap(E0))
    c["b64: widths from 1 to 76"] = attached(wrap(E0, range(1, 77)))
    c["b64: padding of one"] = attached(wrap(E1))
    c["b64: padding of two"] = attached(wrap(E2))
    c["b64: one character more than whole groups"] = attached(wrap(E0[:-3]))
    c["b64: two characters more"] = attached(wrap(E0[:-2]))
    c["b64: three characters more"] = attached(wrap(E0[:-1]))
    c["b64: padding, then one character more"] = attached(wrap(E1 + b"A"))
    c["b64: padding of two, then more lines"] = attached(wrap(E2) + wrap(E0[:4000]))
    c["b64: padding in the middle"] = attached(wrap(E0[:80000] + b"==" + E0[80000:]))
    c["b64: three padding characters"] = attached(wrap(E0 + b"==="))
    c["b64: five padding characters"] = attached(wrap(E0[:-1] + b"====="))
    c["b64: a padding line alone"] = attached(wrap(E0[:-4] + b"\r\n" + b"QQ==" + b"\r\n="))
    c["b64: no line end after the last line"] = attached(wrap(E0, last=False))
    c["b64: the message ends in a line with no line end"] = one_part(
        rows(b"abc\r\n", SIZE) + b"xyz", cte="base64"
    )
    c["b64: the message ends in a line with no line end, irregular widths"] = (
        head()
        + b"Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + wrap(E0, last=False)
    )
    c["b64: LF line ends"] = attached(wrap(E0, eol=b"\n"))
    c["b64: CR line ends"] = attached(wrap(E0, eol=b"\r"))
    c["b64: line ends mixed"] = attached(
        b"".join(
            line + random.Random(at).choice([b"\r\n", b"\n", b"\r"])
            for at, line in enumerate(wrap(E0, last=False).split(b"\r\n"))
        )
    )
    c["b64: runs of one width and stretches of others"] = attached(
        b"".join(
            (wrap(E0[at : at + 30000], [76]) if (at // 30000) % 2 else wrap(E0[at : at + 30000]))
            for at in range(0, len(E0), 30000)
        )
    )
    # --- an attachment of one width with a line in it that is not like the others
    regular = wrap(E0, [76]).split(b"\r\n")[:-1]

    def stray(line: bytes, at: int = 700) -> bytes:
        return b"\r\n".join([*regular[:at], line, *regular[at:]]) + b"\r\n"

    c["b64: a regular attachment with a line of 61 characters in it"] = attached(stray(E0[:61]))
    c["b64: a regular attachment with a blank in a line"] = attached(
        stray(E0[:30] + b" " + E0[30:70])
    )
    c["b64: a regular attachment with an 8-bit byte in a line"] = attached(
        stray(E0[:30] + b"\xe9" + E0[30:76])
    )
    c["b64: a regular attachment with a padding in a line"] = attached(stray(E0[:70] + b"=="))
    c["b64: a regular attachment with an empty line in it"] = attached(stray(b""))
    c["b64: a regular attachment with a line of 3 characters at the end"] = attached(
        b"\r\n".join(regular) + b"\r\n" + E0[:3] + b"\r\n"
    )
    c["b64: runs of 76 and short stretches of other widths"] = attached(
        b"".join(
            wrap(E0[at : at + 2432], [76]) + wrap(E0[at + 2432 : at + 3932], range(5, 70), seed=at)
            for at in range(0, len(E0) - 4000, 3932)
        )
    )
    # (570 lines of five characters and a line end are 3990 bytes: a stretch below the 4096 bytes
    # that 2-22b took as a run, between runs of 32 lines)
    c["b64: runs of 76 and stretches of lines of five characters"] = attached(
        b"".join(
            wrap(E0[at : at + 2432], [76]) + wrap(E0[at + 2432 : at + 5282], [5])
            for at in range(0, len(E0) - 5300, 5282)
        )
    )
    for between in (3, 4):  # (the cost of four lines of five characters is a token's)
        c[f"b64: runs of 76 and {between} lines of five characters between them"] = attached(
            b"".join(
                wrap(E0[at : at + 2432], [76]) + (E0[at + 2432 : at + 2437] + b"\r\n") * between
                for at in range(0, len(E0) - 2500, 2437)
            )
        )
    c["b64: runs of 32 lines back to back, each of another width"] = attached(
        b"".join(
            wrap(E0[at : at + 32 * width], [width])
            for at, width in zip(
                itertools.accumulate((32 * (16 + 4 * (n % 20)) for n in range(70)), initial=0),
                (16 + 4 * (n % 20) for n in range(70)),
                strict=False,
            )
        )
    )
    c["b64: runs of 16 and eight lines of one character"] = attached(
        b"".join(
            wrap(E0[at : at + 512], [16]) + (E0[at + 512 : at + 513] + b"\r\n") * 8
            for at in range(0, len(E0) - 600, 513)
        )
    )
    c["b64: blanks between the groups"] = attached(
        wrap(b" ".join(E0[at : at + 4] for at in range(0, len(E0), 4)))
    )
    c["b64: tabs and NULs"] = attached(wrap(with_junk(E0, b"\t\x00", 50)))
    c["b64: words"] = one_part(rows(b"abc def\r\n", SIZE), cte="base64")
    c["b64: 8-bit bytes"] = one_part(rows(b"ab\xe9\r\n", SIZE), cte="base64")
    c["b64: 8-bit bytes and a group cut"] = attached(wrap(with_junk(E0[:-1], b"\xe9\xff\x80", 77)))
    c["b64: junk and a short last group"] = attached(wrap(with_junk(E0[:-2], b" -_", 60)))
    c["b64: junk and one character more"] = attached(wrap(with_junk(E0[:-3], b" *", 60)))
    c["b64: junk and padding"] = attached(wrap(with_junk(E2, b" ", 90)))
    c["b64: junk and padding in the middle"] = attached(
        wrap(with_junk(E0[:50000] + b"=" + E0[50000:], b" ", 90))
    )
    c["b64: empty lines between"] = attached(wrap(E0, eol=b"\r\n\r\n"))
    c["b64: one line"] = attached(E0)
    # (a line past 256 KiB is kept as the pieces it came in: the input joins them when it ends)
    c["b64: one line of 310 KB, then an empty line"] = attached(E0 + E0[:150_000] + b"\r\n")
    c["b64: one line of 310 KB, then lines of three characters"] = attached(
        E0 + E0[:150_000] + b"\r\n" + rows(b"abc\r\n", 4 * KIB)
    )
    c["b64: lines of one character"] = attached(wrap(E0[:60000], [1]))
    c["b64: a boundary line inside"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: application/octet-stream",
            "Content-Transfer-Encoding: base64",
            body=wrap(E0[:60000]) + b"--B0x\r\n--B0-\r\n" + wrap(E0[60000:]),
        ),
    )
    c["b64: the part is the last, no closing boundary"] = attached(wrap(E0)).removesuffix(
        b"--B0--\r\n"
    )
    c["b64: a text part before and after"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 4)),
        entity(
            "Content-Type: image/jpeg",
            "Content-Transfer-Encoding: base64",
            'Content-Disposition: attachment; filename="a.jpg"',
            body=wrap(E0[:80000]),
        ),
        text_entity(rows(b"def\r\n", SIZE // 4)),
        entity(
            "Content-Type: image/png",
            "Content-Transfer-Encoding: base64",
            body=wrap(E1[:40000], [76]),
        ),
    )
    c["b64: the encoding in capitals"] = attached(wrap(E0), cte="BASE64")
    c["b64: the encoding with blanks around"] = attached(wrap(E0), cte="  base64 ")
    c["b64: the encoding on a folded line"] = attached(wrap(E0), cte="\r\n base64")
    c["b64: a comment after the encoding"] = attached(wrap(E0), cte="base64 (c)")
    c["b64: an encoded word in the encoding"] = attached(wrap(E0), cte="=?us-ascii?q?base64?=")
    c["b64: a comment after the encoding, lines of three"] = one_part(
        rows(b"abc\r\n", SIZE), cte="base64 (c)"
    )
    c["b64: the encoding in quotes, lines of three"] = one_part(
        rows(b"abc\r\n", SIZE), cte='"base64"'
    )
    c["b64: two encoding fields"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: application/octet-stream",
            "Content-Transfer-Encoding: base64",
            "Content-Transfer-Encoding: 7bit",
            body=wrap(E0),
        ),
    )
    c["b64: the first of two encoding fields is 7bit"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: application/octet-stream",
            "Content-Transfer-Encoding: 7bit",
            "Content-Transfer-Encoding: base64",
            body=wrap(E0),
        ),
    )
    c["b64: a text part, utf-8"] = one_part(
        wrap(base64.b64encode(("café 日本語 ☃\r\n" * 9000).encode()), WIDTHS), cte="base64"
    )
    c["b64: a page"] = one_part(
        wrap(base64.b64encode(b"<p>Hello <b>world</b></p>\r\n" * 5000), WIDTHS),
        cte="base64",
        ctype="text/html; charset=utf-8",
    )
    c["b64: a calendar part"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: text/calendar; method=REQUEST; charset=utf-8",
            "Content-Transfer-Encoding: base64",
            body=wrap(
                base64.b64encode(
                    ICS
                    + rows(b"x" * 70 + b"\r\n ", SIZE // 2)
                    + b"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
                )
            ),
        ),
    )
    c["b64: a forwarded message with an attachment"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                entity(
                    "Content-Type: application/pdf",
                    "Content-Transfer-Encoding: base64",
                    body=wrap(E0),
                ),
                boundary="IN",
            )
        ),
    )
    c["b64: a forwarded message that is the attachment"] = forward_of(
        entity(
            "Content-Type: application/pdf",
            "Content-Transfer-Encoding: base64",
            body=wrap(E0),
        )
    )
    c["b64: a forwarded message with lines of three"] = forward_of(
        text_entity(rows(b"abc def\r\n", SIZE), cte="base64")
    )
    c["b64: a multipart declares base64"] = head() + (
        b'Content-Type: multipart/mixed; boundary="B0"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + wrap(E0[:100000])
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n"
        + wrap(E0[:60000])
    )
    c["b64: a multipart declares base64, plain lines before and after"] = head() + (
        b'Content-Type: multipart/mixed; boundary="B0"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + rows(b"abc\r\n", SIZE)
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nx\r\n--B0--\r\n"
        + rows(b"def\r\n", SIZE)
    )
    c["b64: a multipart declares base64, its attachment is irregular base64"] = head() + (
        b'Content-Type: multipart/mixed; boundary="B0"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + wrap(E0[:30000])
        + b"--B0\r\nContent-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + wrap(E0[30000:100000])
        + b"--B0--\r\n"
        + wrap(E0[:30000])
    )
    c["b64: a multipart that has no boundary declares base64"] = head() + (
        b"Content-Type: multipart/mixed\r\nContent-Transfer-Encoding: base64\r\n\r\n" + wrap(E0)
    )
    # --- a uuencoded text
    c["uu: CRLF"] = one_part(uu_body(), cte="x-uuencode")
    c["uu: LF"] = one_part(uu_body(b"\n"), cte="x-uuencode")
    c["uu: CR"] = one_part(uu_body(b"\r"), cte="x-uuencode")
    c["uu: no end"] = one_part(uu_body(close=b"`"), cte="x-uuencode")
    c["uu: no line end after end"] = one_part(uu_body(close=b"`\r\nend"), cte="x-uuencode")
    c["uu: no begin"] = one_part(
        b"\r\n".join(uu_text(QUICK)) + b"\r\n`\r\nend\r\n", cte="x-uuencode"
    )
    c["uu: a begin whose mode is no number, then one that is"] = one_part(
        b"begin xyz f\r\n" + uu_body(), cte="x-uuencode"
    )
    c["uu: a mode in the forms int takes"] = one_part(
        uu_body(begin=b"begin 0o644 f"), cte="x-uuencode"
    )
    c["uu: a mode with underscores"] = one_part(uu_body(begin=b"begin 6_4_4 f"), cte="x-uuencode")
    c["uu: no path"] = one_part(uu_body(begin=b"begin 644 "), cte="x-uuencode")
    c["uu: spaces for zero (the old form)"] = one_part(
        uu_body(lines=uu_text(QUICK, backtick=False), close=b" \r\nend\r\n"), cte="x-uuencode"
    )
    c["uu: an empty line in the lines"] = one_part(uu_body(mid=[b""]), cte="x-uuencode")
    c["uu: a line of blanks in the lines"] = one_part(uu_body(mid=[b"  "]), cte="x-uuencode")
    c["uu: short lines"] = one_part(
        uu_body(lines=[line[: max(2, len(line) - 3)] for line in uu_text(QUICK)]), cte="x-uuencode"
    )
    c["uu: one short line"] = one_part(uu_body(mid=[uu_text(b"x" * 45)[0][:10]]), cte="x-uuencode")
    c["uu: a line that is junk"] = one_part(uu_body(mid=[b"\x80\xff\x7f junk"]), cte="x-uuencode")
    c["uu: a line that is junk and short"] = one_part(uu_body(mid=[b"M"]), cte="x-uuencode")
    c["uu: one line of 100 KiB"] = one_part(
        b"begin 644 f\r\nM" + b"abcdefgh" * 12_800 + b"\r\n`\r\nend\r\n", cte="x-uuencode"
    )
    # (a line that is the length byte alone decodes to the 45 bytes it says: 15 x the text)
    c["uu: 60000 lines that are the length byte alone"] = one_part(
        b"begin 644 f\r\n" + b"M\r\n" * 60_000 + b"`\r\nend\r\n", cte="x-uuencode"
    )
    c["uu: one line of 320 KB"] = one_part(
        b"begin 644 f\r\nM" + b"abcdefgh" * 40_000 + b"\r\n`\r\nend\r\n", cte="x-uuencode"
    )
    c["uu: 8-bit bytes in the text"] = one_part(
        uu_body(lines=uu_text(("café ☃\r\n" * 9000).encode())), cte="x-uuencode"
    )
    c["uu: end with blanks around it"] = one_part(
        uu_body(close=b"`\r\n  end \t\r\n"), cte="x-uuencode"
    )
    c["uu: END in capitals"] = one_part(uu_body(close=b"`\r\nEND\r\n"), cte="x-uuencode")
    c["uu: end as the start of a line of text"] = one_part(
        uu_body(close=b"`\r\nend of it\r\n"), cte="x-uuencode"
    )
    c["uu: begin twice"] = one_part(uu_body(mid=[b"begin 644 g"]), cte="x-uuencode")
    c["uu: lines after end"] = one_part(
        uu_body(close=b"`\r\nend\r\n" + b"\r\n".join(uu_text(b"later" * 20)) + b"\r\n"),
        cte="x-uuencode",
    )
    c["uu: blank lines before begin"] = one_part(b"\r\n\r\nhello\r\n" + uu_body(), cte="x-uuencode")
    c["uu: 20 KiB of text before begin"] = one_part(
        rows(b"hello there\r\n", 20 * KIB) + uu_body(), cte="x-uuencode"
    )
    c["uu: the spellings of the encoding"] = head() + multipart(
        text_entity(uu_body(), cte="uuencode"),
        text_entity(uu_body(), cte="x-uue"),
        text_entity(uu_body(), cte="UUE"),
    )
    c["uu: not text"] = one_part(
        uu_body(lines=uu_text(random.Random(3).randbytes(100_000))), cte="x-uuencode"
    )
    c["uu: an attachment"] = attached(
        uu_body(lines=uu_text(random.Random(4).randbytes(100_000))), cte="x-uuencode"
    )
    c["uu: the text is the last part, no closing boundary"] = attached(
        uu_body(), cte="x-uuencode"
    ).removesuffix(b"--B0--\r\n")
    c["uu: in a forwarded message"] = forward_of(text_entity(uu_body(), cte="x-uuencode"))
    c["uu: a text part before and after"] = head() + multipart(
        text_entity(rows(b"abc\r\n", SIZE // 4)),
        text_entity(uu_body(), cte="x-uuencode"),
        text_entity(rows(b"def\r\n", SIZE // 4)),
    )
    c["uu: the encoding as the second field"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: text/plain",
            "Content-Transfer-Encoding: 7bit",
            "Content-Transfer-Encoding: x-uuencode",
            body=uu_body(),
        ),
    )
    c["uu: an empty text"] = one_part(
        b"begin 644 f\r\n`\r\nend\r\n" + b"\r\n" * 0, cte="x-uuencode"
    )
    # --- many parts, and a message inside a message
    c["parts: 480 of 700 bytes"] = head() + multipart(
        *[text_entity(rows(b"abc def\r\n", 700)) for _ in range(480)]
    )
    c["parts: 40 of 4 KiB"] = head() + multipart(
        *[text_entity(rows(b"abc def\r\n", 4 * KIB)) for _ in range(40)]
    )
    c["parts: 12 of 17 KiB"] = head() + multipart(
        *[text_entity(rows(b"abc def\r\n", 17 * KIB)) for _ in range(12)]
    )
    c["parts: pages"] = head() + multipart(
        *[text_entity(rows(b"<p>abc</p>\r\n", 9 * KIB), ctype="text/html") for _ in range(20)]
    )
    c["parts: alternatives"] = head() + multipart(
        *[
            multipart(
                text_entity(rows(b"abc def\r\n", 6 * KIB)),
                text_entity(rows(b"<p>abc</p>\r\n", 6 * KIB), ctype="text/html"),
                boundary=f"A{n}",
                subtype="alternative",
            )
            for n in range(8)
        ]
    )
    c["parts: a part that is a file between texts"] = head() + multipart(
        text_entity(rows(b"abc\r\n", 30 * KIB)),
        entity(
            "Content-Type: text/plain; name=a.txt",
            'Content-Disposition: attachment; filename="a.txt"',
            body=rows(b"def\r\n", 30 * KIB),
        ),
        text_entity(rows(b"ghi\r\n", 30 * KIB)),
    )
    # --- a leaf read as text that the reader asks for the bytes of again (it may be a TNEF entity)
    c["release: a multipart with no boundary, named winmail.dat"] = head() + (
        b'Content-Type: multipart/signed\r\nContent-Disposition: attachment; filename="winmail.dat"'
        b"\r\n\r\n" + rows(b"x" * 76 + b"\r\n", 4 * KIB)
    )
    c["release: a text part named winmail.dat"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: text/plain",
            'Content-Disposition: attachment; filename="winmail.dat"',
            body=rows(b"abc\r\n", 4 * KIB),
        ),
    )
    c["release: a multipart with no boundary in a multipart"] = head() + multipart(
        NOTE,
        entity(
            "Content-Type: multipart/mixed",
            body=rows(b"abc\r\n", SIZE // 2),
        ),
    )
    c["edges: a forward of a multipart with a preamble and an epilogue"] = head() + multipart(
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
    c["edges: a forward of a multipart with lines that look like base64"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                boundary="IN",
                preamble=rows(
                    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n",
                    SIZE // 2,
                ),
                epilogue=rows(b"x" * 76 + b"\r\n", SIZE // 2),
            )
        ),
    )
    c["edges: a forward of a signed multipart"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                text_entity(b"sig"),
                boundary="IN",
                subtype="signed",
                preamble=rows(b"abc\r\n", SIZE // 2),
                epilogue=rows(b"def\r\n", SIZE // 2),
            )
        ),
    )
    c["edges: a forward whose multipart has a preamble beyond ASCII"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                boundary="IN",
                preamble=rows("café\r\n".encode("latin-1"), SIZE // 2),
                epilogue=rows(b"\xe9\xff\r\n", SIZE // 2),
            )
        ),
    )
    c["edges: a forward of a multipart in a multipart"] = head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                multipart(
                    text_entity(b"deep"),
                    boundary="DEEP",
                    preamble=rows(b"abc\r\n", SIZE // 4),
                    epilogue=rows(b"def\r\n", SIZE // 4),
                ),
                text_entity(b"after"),
                boundary="IN",
                preamble=rows(b"ghi\r\n", SIZE // 4),
            )
        ),
    )
    return c


CORPUS22C = corpus22c()

#: name -> the digest of :func:`dump22b` of the code before the item (c924128), recorded twice.
GOLDEN22C: dict[str, str] = {
    "b64: 8-bit bytes": "43b88170c50807b6165dd0c1",
    "b64: 8-bit bytes and a group cut": "82ae253e2e850fc77c74f193",
    "b64: CR line ends": "ba78e553cd562346ba315279",
    "b64: LF line ends": "25474dbc559e83ff6d8cc1b3",
    "b64: a boundary line inside": "98fda542d41a14ba419124cd",
    "b64: a calendar part": "d7c6f50d1b8ae49aea83a4d5",
    "b64: a comment after the encoding": "01c13227e4bc45d1b93c0111",
    "b64: a comment after the encoding, lines of three": "2747b640c5e27908877a77b1",
    "b64: a forwarded message that is the attachment": "fae494dc50b571efde6a8009",
    "b64: a forwarded message with an attachment": "0f84881bd0e3be87560238a9",
    "b64: a forwarded message with lines of three": "9cddbe269655104209be1ef2",
    "b64: a multipart declares base64": "7f0cae529ffef473b4f263bc",
    "b64: a multipart declares base64, its attachment is irregular base64": (
        "be80b8948e87c28491baf55d"
    ),
    "b64: a multipart declares base64, plain lines before and after": "7b2beeeb1a45264853fc4a82",
    "b64: a multipart that has no boundary declares base64": "47433a10046898f60f66aebf",
    "b64: a padding line alone": "8f5938c37818759e6cc658c6",
    "b64: a page": "d111b987ee059c58ae13f967",
    "b64: a regular attachment with a blank in a line": "0f97d7ce18ecf960dee173eb",
    "b64: a regular attachment with a line of 3 characters at the end": "bd56cf622fe8cf14477e36f4",
    "b64: a regular attachment with a line of 61 characters in it": "b18645f598642b7580f61e73",
    "b64: a regular attachment with a padding in a line": "2c32a198bb6b0f2c66fb1672",
    "b64: a regular attachment with an 8-bit byte in a line": "18f3c49c29d40c5ae1c02b18",
    "b64: a regular attachment with an empty line in it": "77e8c429040a289b1a7debb4",
    "b64: a text part before and after": "99783ef6c98280a08b26834c",
    "b64: a text part, utf-8": "b08ebe56d72fc4d8e2b69d55",
    "b64: an encoded word in the encoding": "66ec22f9d75bacc1b51c4b41",
    "b64: an ordinary attachment (64 columns, LF)": "2f4907c145f347f5bf74070e",
    "b64: an ordinary attachment (76 columns)": "0c93bf0a09490014605d2971",
    "b64: an ordinary attachment, a short last line and padding": "9ea9c7ac0ebb9f5c2bbc361a",
    "b64: blanks between the groups": "3b7e0b242139b1a7df1c1a97",
    "b64: empty lines between": "a55ac1288c7435d93a307a1b",
    "b64: five padding characters": "7a850b40faa60d93f1f7ea16",
    "b64: irregular widths": "665dbc39121f88fbadcf12b3",
    "b64: junk and a short last group": "e1adf91471401de50a6bf629",
    "b64: junk and one character more": "3a52698ee2d75dcdf2d07d71",
    "b64: junk and padding": "92e83525a5812d1625d2ab81",
    "b64: junk and padding in the middle": "39d06ebe43df9766e4b71516",
    "b64: line ends mixed": "f629cd5841fe5388788538d0",
    "b64: lines of one character": "2a431037bd7b52539b8526f5",
    "b64: lines of three characters (a group cut)": "37652fe0808de0c8b73b8f50",
    "b64: lines of three characters (a text of whole groups)": "66cee0f404a0998146c41854",
    "b64: no line end after the last line": "1f1b761d8c479c1a3f321835",
    "b64: one character more than whole groups": "95a4997e70734bd50f4d1b7a",
    "b64: one line": "5f20a933cceccb63467df459",
    "b64: one line of 310 KB, then an empty line": "408b8c4dee4ca071e303ccf6",
    "b64: one line of 310 KB, then lines of three characters": "3e393eab1a493002669a6a12",
    "b64: padding in the middle": "ad2df4834b6b7dee0333b596",
    "b64: padding of one": "74f32278e7e945be9595ea15",
    "b64: padding of two": "0192c1887b9e669ddc2f1a3b",
    "b64: padding of two, then more lines": "88b5e9b0d1d0d57322414e53",
    "b64: padding, then one character more": "fcb7e2926017133b51b98f76",
    "b64: runs of 16 and eight lines of one character": "41009cf3a5cdd2cc3ae6b460",
    "b64: runs of 32 lines back to back, each of another width": "c6b7f3f8c9df629e9e873244",
    "b64: runs of 76 and 3 lines of five characters between them": "fee3c129bcf27ae4bbdc2ff0",
    "b64: runs of 76 and 4 lines of five characters between them": "c61cdae4ac8c5323a0b9f321",
    "b64: runs of 76 and short stretches of other widths": "f293f89409adc46cc6f5ef5f",
    "b64: runs of 76 and stretches of lines of five characters": "01dc57b575ef7cad83faf0a3",
    "b64: runs of one width and stretches of others": "e16cf90a2b39964cdc727f7c",
    "b64: tabs and NULs": "8863642fb91d7e0d6974bd23",
    "b64: the encoding in capitals": "9dda0dbeb26a3eac212005f8",
    "b64: the encoding in quotes, lines of three": "8afef1cdf4acb71da8533de1",
    "b64: the encoding on a folded line": "62327d1afd4f4f4c5709d53f",
    "b64: the encoding with blanks around": "2aebf30ef2bb076ff8789b78",
    "b64: the first of two encoding fields is 7bit": "b70b9d7b1a2fbd6f7d610d38",
    "b64: the message ends in a line with no line end": "929f6521a105208d02aa088f",
    "b64: the message ends in a line with no line end, irregular widths": (
        "1d5b35e6f196aa0c16ab0187"
    ),
    "b64: the message is the part": "490639e95fb18bf3f592f738",
    "b64: the part is the last, no closing boundary": "53435d7fdf4bd7502b42fc51",
    "b64: three characters more": "e5117c18f8fe32a4b2fa98cc",
    "b64: three padding characters": "c1a3857d8189d9a419d6c58e",
    "b64: two characters more": "dd355ebdd48b89c12a86b98e",
    "b64: two encoding fields": "33c2dfe31fcb25b1a895b5ef",
    "b64: wide lines (200 columns)": "dd79229df05d638fc69e9d33",
    "b64: widths from 1 to 76": "cfbad20fc6e739fe97067d65",
    "b64: words": "1210cc001a7d6fa41453d218",
    "edges: a forward of a multipart in a multipart": "886a6783f0baa4551b0f6266",
    "edges: a forward of a multipart with a preamble and an epilogue": "bf7c1782bc37c195da85bb29",
    "edges: a forward of a multipart with lines that look like base64": "f7b5e78444c6b4f8a2eb1d43",
    "edges: a forward of a signed multipart": "85e0c9b59c30087548ad82b0",
    "edges: a forward whose multipart has a preamble beyond ASCII": "29ef05a35bf74a8509741fa9",
    "parts: 12 of 17 KiB": "867a8b575dca2ddb272b9c2d",
    "parts: 40 of 4 KiB": "f92470e5883be193bc590dbf",
    "parts: 480 of 700 bytes": "606d31afeb943cf09ebb7fb1",
    "parts: a part that is a file between texts": "e04b2630162aab4545abf7e5",
    "parts: alternatives": "1fba10573cd80ce8f7ec1e65",
    "parts: pages": "bc9a66af06cdc681777c0753",
    "release: a multipart with no boundary in a multipart": "96d06190477c1f0b841dcaf3",
    "release: a multipart with no boundary, named winmail.dat": "a81b40393112f5a01cd09db0",
    "release: a text part named winmail.dat": "342e9f59d36a6a7576333280",
    "uu: 20 KiB of text before begin": "ea56ef80a102e196c6166de1",
    # (re-recorded on purpose: the 2.7 MB of zero bytes that 60000 padded lines
    # decoded to are refused, and the leaf is the text itself; c924128's digest was 1d5a0aa9...)
    "uu: 60000 lines that are the length byte alone": "fa1f2e495e7f3b1eaeb57f7b",
    "uu: 8-bit bytes in the text": "77933b7941cebe1f76ae927a",
    "uu: CR": "751cc02f0695a0fa0e09ded0",
    "uu: CRLF": "2175edaf62da44d77c99e105",
    "uu: END in capitals": "f03277fcec3d7bfe3805b80f",
    "uu: LF": "277ae2fd0f431c8b952d3de2",
    "uu: a begin whose mode is no number, then one that is": "baefddc24691130967327d38",
    "uu: a line of blanks in the lines": "4813d1bbd4fe6448e04ceb73",
    "uu: a line that is junk": "9aeb7f16b9fc4237185354c4",
    "uu: a line that is junk and short": "44dfeb3be2d2fc5b27a558c3",
    "uu: a mode in the forms int takes": "9fc85f42a696e642bfd98370",
    "uu: a mode with underscores": "e4c743c71f7cbaa3981468fd",
    "uu: a text part before and after": "fec6e91cbbbb7036c0d7b35d",
    "uu: an attachment": "b72f01087c62c17ccf049bc3",
    "uu: an empty line in the lines": "a3bb9bc3583d37b2052161bc",
    "uu: an empty text": "3bf66aa7d9326c46721dc0f6",
    "uu: begin twice": "b86f25cb6417c81b210385a8",
    "uu: blank lines before begin": "39e18e13d942491bde1c4ad7",
    "uu: end as the start of a line of text": "0df67cdbaf7c3e351f31c8f2",
    "uu: end with blanks around it": "341dbab1cf322a37eb857b38",
    "uu: in a forwarded message": "b957c7481881d3a058c14f0f",
    "uu: lines after end": "4302abdedda00acfcc70567b",
    "uu: no begin": "98390e55b246d12c0fd25afc",
    "uu: no end": "c7c144d4b2a7c9d8c9e66f9e",
    "uu: no line end after end": "1b03d87b3024dde508f6f7c4",
    "uu: no path": "5c752de693dea80b46655a01",
    "uu: not text": "0ec0ffb5d0ed3fbd653a387a",
    "uu: one line of 100 KiB": "315b1fd4f2beb067ec44d50f",
    "uu: one line of 320 KB": "88e284025c689ad724812c93",
    "uu: one short line": "4237fa4279d5ed804fa0ccee",
    "uu: short lines": "c71a17be0a5fe6eb66d577c0",
    "uu: spaces for zero (the old form)": "a20a01aab4ba9f2c34a9a182",
    "uu: the encoding as the second field": "65a077137d9412ac2bb43eb8",
    "uu: the spellings of the encoding": "214a8a2498ef4c58ba5bc294",
    "uu: the text is the last part, no closing boundary": "e26fd32815baf2dad0c56163",
}


# --------------------------------------------------------------------------- #
# Every answer is what c924128 answered
# --------------------------------------------------------------------------- #

#: The shapes of the corpus that have a skeleton at the pieces of the stream (64 KiB): a run of
#: base64 lines is taken out of their first piece, and a skeleton is what a run leaves behind. A
#: piece of 1021 bytes holds no run, so at that size they have none (on c924128 as here); see
#: ``test_text_shapes.py``.
HAS_A_SKELETON = (
    "b64: a regular attachment with a blank in a line",
    "b64: a regular attachment with a line of 3 characters at the end",
    "b64: a regular attachment with a line of 61 characters in it",
    "b64: a regular attachment with a padding in a line",
    "b64: a regular attachment with an 8-bit byte in a line",
    "b64: a regular attachment with an empty line in it",
    "b64: a text part before and after",
    "b64: an ordinary attachment (64 columns, LF)",
    "b64: an ordinary attachment (76 columns)",
    "b64: an ordinary attachment, a short last line and padding",
    "b64: runs of 16 and eight lines of one character",
    "b64: runs of 32 lines back to back, each of another width",
    "b64: runs of 76 and 3 lines of five characters between them",
    "b64: runs of 76 and 4 lines of five characters between them",
    "b64: runs of 76 and short stretches of other widths",
    "b64: runs of 76 and stretches of lines of five characters",
    "b64: runs of one width and stretches of others",
    "b64: wide lines (200 columns)",
    "edges: a forward of a multipart with lines that look like base64",
)


def assert_reads_as_before(name: str, *, in_small_pieces: bool = False) -> None:
    dump = dump22b(CORPUS22C[name])
    if in_small_pieces and dump["skeleton"] is None and name in HAS_A_SKELETON:
        dump["skeleton"] = "the message"  # (no run of base64 lines fits a piece: see above)
    digest = digest_of(dump)
    if GOLDEN_DIR:
        record(name, dump, digest, "golden22c.txt")
        return
    assert GOLDEN22C, "the digests of c924128 have not been recorded"
    assert digest == GOLDEN22C[name], f"{name}: {digest}"


@pytest.mark.parametrize("name", list(CORPUS22C))
def test_a_shape_is_read_as_the_code_before_the_item_read_it(name: str) -> None:
    """Over the corpus (a leaf that declares base64 over lines of every kind, a uuencoded text in
    every form its decode meets, many parts, a message inside a message): everything a reading
    answers, the structure check at five limits, the reading with no limits and the skeleton digest
    to what c924128's did. (Passes on c924128, where the digests were recorded.)"""
    assert_reads_as_before(name)


@pytest.mark.parametrize(("piece", "run"), [(1021, 96), (30011, 4096)])
@pytest.mark.parametrize("name", list(CORPUS22C))
def test_a_shape_is_read_the_same_cut_in_other_pieces(
    name: str, piece: int, run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same digests, with the parser given the message in pieces of 1021 and 30011 bytes
    (primes, so that a piece ends in every place of a line) and runs of 96 and 4096 bytes or more.
    (Passes on c924128.)"""
    small_pieces(monkeypatch, piece, run)
    assert_reads_as_before(name, in_small_pieces=True)


def test_every_shape_has_its_digest_and_every_digest_its_shape() -> None:
    """A shape added to the corpus without being recorded on c924128 fails here, and so does a
    digest whose shape is gone. (Passes on c924128 once the table is recorded.)"""
    assert set(GOLDEN22C) == set(CORPUS22C)


# --------------------------------------------------------------------------- #
# The decode of a base64 leaf with runs of text lines: the standard library's answer
# --------------------------------------------------------------------------- #

ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
JUNK = [b" ", b"\t", b"-", b"_", b"\x00", b"\x80", b"\xe9", b"\xff", b"*", b"!", b"\x0b", b"\x0c"]
LINE_ENDS = [b"\r\n", b"\n", b"\r"]


def a_base64_content(rng: random.Random, sizes: Any = None) -> bytes:
    """The characters of a base64 text, in lengths that are and are not whole groups, with padding
    where it belongs and where it does not, and junk bytes (no line ends yet)."""
    kind = rng.choice(
        ["clean", "clean", "clean", "pad", "pad", "junk", "junkpad", "midpad", "many", "empty"]
    )
    size = rng.choice(
        sizes or [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 50, 61, 100, 257, 1000, 5000]
    )
    body = bytes(rng.choice(ALPHABET) for _ in range(size))
    if kind == "empty":
        body = b""
    elif kind == "pad":
        body += rng.choice([b"=", b"==", b"===", b"====", b"="])
    elif kind in ("junk", "junkpad"):
        body = b"".join(
            body[at : at + 1] + (rng.choice(JUNK) if rng.random() < 0.05 else b"")
            for at in range(len(body))
        )
        if kind == "junkpad":
            body += rng.choice([b"=", b"=="])
    elif kind == "midpad":
        at = rng.randrange(len(body) + 1)
        body = body[:at] + rng.choice([b"=", b"==", b"="]) + body[at:]
    elif kind == "many":
        body += rng.choice([b"=", b"==", b"==="]) + body[:5]
    return body


def a_base64_text(rng: random.Random) -> bytes:
    """A text of lines of base64 characters (:func:`a_base64_content`), of widths chosen at
    random, with one line end or several and with or without one after the last line."""
    body = a_base64_content(rng)
    lines = []
    at = 0
    while at < len(body):
        width = rng.choice([1, 2, 3, 4, 5, 8, 16, 61, 64, 76, 100, 500])
        lines.append(body[at : at + width])
        at += width
    eol = rng.choice(LINE_ENDS)
    mixed = rng.random() < 0.1
    out = []
    for number, line in enumerate(lines):
        out.append(line)
        if number != len(lines) - 1 or rng.random() < 0.7:
            out.append(rng.choice(LINE_ENDS) if mixed else eol)
    return b"".join(out)


def runs_of(rng: random.Random, raw: bytes) -> tuple[Any, str]:
    """The parse's runs of ``raw`` as if the stream had taken it: stretches of it as runs of text
    lines (tokens), runs of base64 lines where it holds some, plain lines for the rest; and the
    text of the leaf (plain lines and tokens)."""
    runs = headerguard._Runs("\x00pyx-decode-test-", text=True)
    runs.source = memoryview(raw)
    payload = ""
    at = 0
    while at < len(raw):
        stop = min(len(raw), at + rng.choice([1, 3, 7, 40, 200, 1000, 10**6]))
        piece = raw[at:stop]
        how = rng.random()
        whole_groups = len(piece) % 80 == 0 and len(piece) > 0
        # (a token ends its line, as it does in the text the parser makes: its line end follows)
        if how < 0.5 or at == 0:  # (the first stretch is one: a leaf with none is none of these)
            payload += runs.add_text(at, stop) + "\r\n"
        elif how < 0.65 and whole_groups and all(c in ALPHABET for c in piece):
            payload += runs.add(binascii.a2b_base64(piece), 16, "\r\n") + "\r\n"
        else:
            payload += piece.decode("ascii", "surrogateescape")
        at = stop
    return runs, payload


@pytest.mark.parametrize("seed", range(6))
def test_a_base64_leaf_is_decoded_as_the_standard_library_decodes_it(seed: int) -> None:
    """The text of a leaf that declares base64, part plain lines, part runs of text lines (the
    stretches of the message the stream took), part runs of base64 lines, decodes to the very bytes
    and notes the very defects that ``decode_b`` gives for the text as a whole with its line ends
    taken out: for a text of the alphabet whose length is whole groups and is not (every way), with
    the padding of one and of two, with three or five, in the middle and followed by more, with
    junk bytes of every kind (blanks, tabs, NULs, 8-bit bytes) and junk with a padding, a short
    last group or a character alone; for lines of every width and every line end, with and without
    one after the last line. (Fails on c924128: the runs of text lines of a base64 leaf are given
    back as the text, and nothing decodes from them.)"""
    rng = random.Random(seed)
    kinds: set[str] = set()
    for _ in range(1500):
        raw = a_base64_text(rng)
        runs, payload = runs_of(rng, raw)
        want_value, want_defects = headerguard._decode_b(raw.translate(None, b"\r\n"))
        found = runs.decode(payload)
        assert found is not None, raw[:100]
        value, defects = found
        assert value == want_value, (raw[:100], len(raw))
        assert [type(d) for d in defects] == [type(d) for d in want_defects], (raw[:100], len(raw))
        kinds.add("+".join(sorted(type(d).__name__[13:16] for d in want_defects)))
    assert kinds == {"", "Cha", "Len", "Pad", "Cha+Pad"}, kinds


# --------------------------------------------------------------------------- #
# The decode of a uuencoded text: the standard library's answer
# --------------------------------------------------------------------------- #


def a_uuencoded_text(rng: random.Random) -> bytes:
    """A uuencoded text in the forms its decode meets: whole or not, with and without ``begin``
    and ``end``, a mode that is a number in the forms ``int`` takes and one that is not, empty
    lines, short lines, junk, lines after ``end``, every line end."""
    end = rng.choice(LINE_ENDS)
    lines = [
        binascii.b2a_uu(rng.randbytes(rng.randint(0, 45)), backtick=rng.random() < 0.5).rstrip(
            b"\n"
        )
        for _ in range(rng.randint(0, 12))
    ]
    for at in range(len(lines)):
        roll = rng.random()
        if roll < 0.06:
            lines[at] = b""
        elif roll < 0.12:
            lines[at] = lines[at][: rng.randint(1, max(1, len(lines[at])))]
        elif roll < 0.16:
            lines[at] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 20)))
        elif roll < 0.19:
            lines[at] = b"  " + lines[at] + b" \t"
        elif roll < 0.21:
            lines[at] = b"end" + rng.choice([b"", b" ", b"  \t", b"x", b"\f", b"\x0b", b"\x1c"])
        elif roll < 0.23:
            lines[at] = rng.choice([b"begin 644 g", b"begin xyz", b"begin ", b"BEGIN 644 f"])
    begin = rng.choice(
        [
            b"begin 644 f.txt",
            b"begin 0o644 f",
            b"begin 6_4 f",
            b"begin  644 f",
            b"begin 644",
            b"begin xyz f",
        ]
    )
    out = []
    if rng.random() < 0.9:
        out.append(begin)
    if rng.random() < 0.15:
        out.insert(0, rng.choice([b"", b"hello", b"begin 99 f", b"begin"]))
    out += lines
    if rng.random() < 0.85:
        out.append(rng.choice([b"`", b" ", b""]))
        out.append(rng.choice([b"end", b"end ", b" end", b"END", b"end\t", b"\x0bend", b"end\x1c"]))
    if rng.random() < 0.15:
        out += [binascii.b2a_uu(b"later").rstrip(b"\n"), b"end"]
    text = end.join(out)
    if rng.random() < 0.7:
        text += end
    return text


@pytest.mark.parametrize("seed", range(6))
def test_the_streaming_uu_decode_is_the_standard_librarys(seed: int) -> None:
    """``_uudecoded`` of a uuencoded text (bytes or a view of them) is the bytes that
    ``Message.get_payload(decode=True)`` of the leaf with that text gives, for every form the decode
    meets (see ``a_uuencoded_text``): the decoded text, or the text itself where the decode refuses
    it (no ``begin`` line, an empty line, a line it cannot read at its length). (Fails on c924128:
    there is no such function, and the leaf is left to the standard library.)"""
    assert headerguard.STREAMING_UU
    rng = random.Random(seed)
    refused = decoded = 0
    for _ in range(1500):
        data = a_uuencoded_text(rng)
        twin = headerguard.Message()
        twin["Content-Transfer-Encoding"] = rng.choice(["x-uuencode", "uuencode", "x-uue", "uue"])
        twin.set_payload(data.decode("ascii", "surrogateescape"))
        want = twin.get_payload(decode=True)
        assert headerguard._uudecoded(data) == want, data[:120]
        assert headerguard._uudecoded(memoryview(data)) == want, data[:120]
        refused += want == data
        decoded += want != data
    assert refused > 100 and decoded > 100, (refused, decoded)


def test_a_python_whose_uu_decode_is_not_the_one_tried_has_the_standard_library_decode_the_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming decode is on at import only if it gives what this Python's own decode gives on
    the texts the import tries; a decode that differs (here: one that does not refuse an empty line)
    turns it off, and the leaf is left to its text, as it was. (Fails on c924128: nothing is
    tried.)"""
    import email.message

    assert headerguard._streaming_uu_works()
    real = email.message._decode_uu  # ty: ignore[unresolved-attribute]

    def tolerant(encoded: bytes) -> bytes:
        try:
            return real(encoded)
        except ValueError:
            return b"changed"

    monkeypatch.setattr(email.message, "_decode_uu", tolerant)
    assert headerguard._streaming_uu_works() is False


# --------------------------------------------------------------------------- #
# What the stream takes: the lines of a leaf that declares base64, a uuencoded text
# --------------------------------------------------------------------------- #


def same_leaves(lean: Any, stock: Any) -> bool:
    """The lean tree is the standard library's tree: every entity's header fields, preamble and
    epilogue and the defects of a multipart, and of a leaf the bytes it gives, the defects noted
    once each tree has been asked for them, and the text where the leaf has kept it."""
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
        if x.is_multipart():
            if [type(d) for d in x.defects] != [type(d) for d in y.defects]:
                return False
            continue
        if x.get_payload(decode=True) != y.get_payload(decode=True):
            return False
        if [type(d) for d in x.defects] != [type(d) for d in y.defects]:
            return False
        if not x._released and x.get_payload() != y.get_payload():
            return False
    return True


#: The shapes that are a leaf of base64 of runs of base64 lines with little else between them: one
#: stray line, short stretches of other widths, runs of the smallest size back to back. The leaf is
#: runs of base64 lines, and decoded without its text being made
#: (``test_a_stray_line_in_an_attachment...``).
STRAY_SHAPES = [
    name
    for name in CORPUS22C
    if name.startswith("b64: a regular attachment")
    or name.startswith("b64: runs of ")
    and name != "b64: runs of one width and stretches of others"
]
#: The shapes that are a leaf of base64 with lines that are no runs of one width, and so many runs
#: of text lines a parse takes of them at least (a message of 160 KiB is three pieces of the stream:
#: the first is read before the parser is known to be in the leaf).
BASE64_SHAPES = {
    name: 1 if name.startswith("b64: one line") or name == "b64: a calendar part" else 2
    for name in CORPUS22C
    if name.startswith("b64: ")
    and not name.startswith("b64: a multipart declares")
    and "ordinary" not in name
    and "wide lines" not in name
    and name not in STRAY_SHAPES
}


@pytest.mark.parametrize("name", list(BASE64_SHAPES))
def test_the_lines_of_a_leaf_that_declares_base64_are_taken_as_text_where_they_are_no_runs(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaf that declares base64 over lines of five widths, of every width, with junk, with a
    padding where it does not belong, as lines of three characters or words, kept a line object for
    each line: 12.8 x the message at 8 MiB for lines of three, 3.7 x for irregular widths. The
    stream takes the lines that are no run of base64 as runs of text lines now, and the tree is the
    standard library's: the bytes of the leaf and the defects the decode notes. (Fails on c924128:
    no run of text lines is taken from a leaf of base64.)"""
    raw = CORPUS22C[name]
    assert read_with_runs(raw, monkeypatch).text >= BASE64_SHAPES[name], name
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)), name


def _stdlib_reads_base64(raw: bytes) -> bool:
    """Whether the running standard library takes a leaf of ``raw`` for base64: the ``cte`` of the
    field's header when it has one (3.12.16 and later read comments, blanks, folds and encoded
    words in the field), else the field's text stripped and in lower case."""
    return any(
        transfer_encoding(leaf) == "base64"
        for leaf in parse_bytes(raw, DEFAULT_POLICY).walk()
        if not leaf.is_multipart()
    )


@pytest.mark.parametrize(
    "name",
    [
        name
        for name in BASE64_SHAPES
        if "forwarded" not in name and _stdlib_reads_base64(CORPUS22C[name])
    ],
)
def test_a_leaf_of_base64_with_runs_of_text_lines_is_decoded_as_the_parser_sets_it(
    name: str,
) -> None:
    """The leaf is decoded where the parser sets it, from the runs of its text and the plain lines
    between them (``_Runs.decode``), and lets go of its text: the reader asks it for bytes. Junk in
    the base64 is no reason to keep the text, and neither is a byte that is not ASCII (a leaf with
    one was left to the reader, which made the text of the whole leaf and cut it into lines:
    28 x the message at 8 MiB for lines of four characters). The leaf of a forwarded message is
    the exception, and keeps its runs: the embedded message is written out whole. (Fails on
    c924128 for the shapes with a byte that is not ASCII.)"""
    tree = lean_tree(CORPUS22C[name])
    leaves = [
        leaf
        for leaf in tree.walk()
        if not leaf.is_multipart() and transfer_encoding(leaf) == "base64"
    ]  # (the standard library's own test: a field it does not read as base64 gets no decode)
    assert leaves, name
    assert all(leaf._released for leaf in leaves), name


@pytest.mark.parametrize("name", STRAY_SHAPES)
def test_a_stray_line_in_an_attachment_does_not_make_the_text_of_the_leaf(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attachment of runs of one width with one line that is no whole groups of base64 (a line
    of 61 characters, a blank or an 8-bit byte in a line, a padding in the middle, an empty line),
    or with short stretches of other widths between its runs, was decoded from the text of the
    whole leaf: the lines between the runs had to be whole groups of their own, and one that was
    not made the text (4 to 5 x the attachment). The text is read a piece at a time now, and
    never made: no text of the size of the leaf, and the bytes and defects of the standard
    library's decode. (Fails on c924128 for the shapes with a line that is not whole groups of
    base64: the text is made.)"""
    raw = CORPUS22C[name]
    sizes: list[int] = []
    expand = headerguard._Runs.expand

    def watching(self: Any, text: str) -> str:
        made = expand(self, text)
        sizes.append(len(made))
        return made

    monkeypatch.setattr(headerguard._Runs, "expand", watching)
    tree = lean_tree(raw)
    leaves = [leaf for leaf in tree.walk() if leaf.get_content_type() == "application/octet-stream"]
    assert leaves and all(leaf._released for leaf in leaves), name
    assert not sizes or max(sizes) < 64 * KIB, (name, sizes)
    assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY)), name


def test_an_attachment_whose_end_is_a_few_lines_is_decoded_as_its_lines_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The end of an attachment in a piece of less than a run (a few lines of 76 characters) is
    taken as a run of text lines, for the line objects it would be cost more than its token. The
    leaf is decoded as it always was, each plain line of its own and the runs' bytes let go of as
    they are joined, and not read in pieces from the message, which holds the runs' bytes beside
    its own (+0.75 x the attachment at its decode). A leaf with more than a few lines in runs of
    text (``_GIVE_BACK_BYTES``) is read in pieces. (Fails on c924128: there is no decode in
    pieces to be spared.)"""
    small_pieces(monkeypatch, 4096, 96)
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    in_pieces: list[int] = []
    tokens: list[int] = []
    real_pieces = headerguard._Runs._decode_with_text
    real_add = headerguard._Runs.add_text

    def counting(self: Any, parts: list[str]) -> Any:
        in_pieces.append(len(parts))
        return real_pieces(self, parts)

    def spying(self: Any, start: int, end: int) -> str:
        tokens.append(end - start)
        return real_add(self, start, end)

    monkeypatch.setattr(headerguard._Runs, "_decode_with_text", counting)
    monkeypatch.setattr(headerguard._Runs, "add_text", spying)
    ends = 0
    for lines in range(200, 260, 3):
        raw = attached(b"\r\n".join(E0[at : at + 76] for at in range(0, lines * 76, 76)) + b"\r\n")
        in_pieces.clear()
        tokens.clear()
        tree = lean_tree(raw)
        assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY)), lines
        if tokens:
            ends += 1
            assert not in_pieces, (lines, tokens)
    assert ends >= 5, ends
    raw = attached(wrap(E0[:20000], [76]) + wrap(E0[20000:50001] + b" " + E0[50001:80000], WIDTHS))
    in_pieces.clear()
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY))
    assert in_pieces, "lines with a blank in them are read in pieces"
    raw = attached(wrap(E0 + E0, WIDTHS))  # (whole groups, but more than 256 KiB of text)
    in_pieces.clear()
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY))
    assert in_pieces, "more lines than the few at the end of an attachment are read in pieces"


def gapped(lines: int) -> bytes:
    """An attachment of runs of 32 lines of 76 characters with ``lines`` lines of five characters
    between each pair of them."""
    out: list[bytes] = []
    at = 0
    while at < len(E0) - 3000:
        out += [E0[at + i : at + i + 76] for i in range(0, 2432, 76)]
        at += 2432
        out += [E0[at : at + 5]] * lines
        at += 5
    return attached(b"\r\n".join(out) + b"\r\n")


@pytest.mark.parametrize(("lines", "taken"), [(3, False), (4, True)])
def test_a_stretch_between_runs_of_base64_is_a_run_of_text_when_its_lines_cost_more_than_a_token(
    lines: int, taken: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines of a leaf of base64 between its runs of base64 lines are taken as a run of text
    when the line objects they would be cost 256 bytes (57 for each and their characters): four
    lines of five characters, not three. Below that they are kept, a stray line among thousands,
    and no stretch kept costs more than that between two runs. (A stretch of 4000 characters in
    lines of five between runs of 32 lines was kept as line objects up to this item. Fails on
    c924128 for four lines: no run of text lines is taken from a leaf of base64.)"""
    raw = gapped(lines)
    counts = read_with_runs(raw, monkeypatch)
    assert (counts.text >= 40) is taken and (taken or counts.text <= 6), counts.text
    assert counts.base64 >= 40
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY))


@pytest.mark.parametrize("seed", range(6))
def test_a_small_base64_leaf_with_junk_is_decoded_as_the_standard_library_decodes_it(
    seed: int,
) -> None:
    """A leaf of a message too small to have runs, over texts of every kind (``a_base64_text``:
    padding where it belongs and where it does not, blanks, NULs and 8-bit bytes among the
    characters, a short last group, every line end), is decoded when the parser sets it to the
    bytes the standard library gives and the defects it notes. (Fails on c924128 for the texts with
    a byte that is not ASCII, which were left for the reader: the same bytes, a later decode.)"""
    rng = random.Random(seed)
    junk_leaves = 0
    for _ in range(400):
        body = a_base64_text(rng)
        raw = attached(body)
        lean = lean_tree(raw)
        (leaf,) = [
            part for part in lean.walk() if part.get_content_type() == "application/octet-stream"
        ]
        stock = parse_bytes(raw, DEFAULT_POLICY)
        (twin,) = [
            part for part in stock.walk() if part.get_content_type() == "application/octet-stream"
        ]
        assert leaf._released, body[:100]
        assert leaf.get_payload(decode=True) == twin.get_payload(decode=True), body[:100]
        assert [type(d) for d in leaf.defects] == [type(d) for d in twin.defects], body[:100]
        junk_leaves += any(byte > 127 for byte in body)
    assert junk_leaves > 5, junk_leaves


@pytest.mark.parametrize(
    "name",
    [
        "b64: an ordinary attachment (76 columns)",
        "b64: an ordinary attachment (64 columns, LF)",
        "b64: an ordinary attachment, a short last line and padding",
    ],
)
def test_an_ordinary_attachment_is_runs_of_base64_lines_and_no_runs_of_text(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base64 of an ordinary attachment (one width, one line end) is decoded where it arrives,
    as it was: runs of base64 lines, the few lines between them, and no run of text lines in its
    leaf; the tree is the standard library's. (Passes on c924128.)"""
    raw = CORPUS22C[name]
    taken = read_with_runs(raw, monkeypatch)
    assert taken.base64 >= 2 and taken.text == 0, (taken.base64, taken.text)
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)), name


def test_a_leaf_of_runs_of_base64_and_runs_of_text_is_decoded_from_both() -> None:
    """A leaf with stretches of lines of one width and stretches of lines of other widths is runs of
    base64 lines (decoded where they arrive) and runs of text lines (decoded from the message), and
    its bytes are the standard library's whatever the text between them leaves of a group (the
    stretches are cut at 30000 characters, which is a whole number of groups of four and is not a
    whole number of lines). (Fails on c924128: the stretches of other widths are lines.)"""
    raw = CORPUS22C["b64: runs of one width and stretches of others"]
    with pytest.MonkeyPatch.context() as patch:
        taken = Taken(patch)
        tree = lean_tree(raw)
    assert taken.base64 >= 1 and taken.text >= 1, (taken.base64, taken.text)
    assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY))


@pytest.mark.parametrize(
    "name",
    [
        "b64: a comment after the encoding",
        "b64: an encoded word in the encoding",
        "b64: a comment after the encoding, lines of three",
        "b64: the encoding in quotes, lines of three",
        "b64: two encoding fields",
        "b64: the first of two encoding fields is 7bit",
        "b64: the encoding with blanks around",
        "b64: the encoding on a folded line",
    ],
)
def test_a_leaf_whose_encoding_says_base64_in_another_form_takes_text_like_any_other(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream asks the header fields as they were stored, and cannot tell what the lean reader
    reads of ``base64 (c)``, an encoded word, a quoted word or two fields (the standard library
    reads the whole value: no base64 in most of them, and the bytes of the lines as they are). The
    lines are the message's own whichever it is: they are taken as runs of text, and the reader
    decodes the leaf from the stretches or gives them as its bytes; the tree is the standard
    library's. (Fails on c924128, which kept a line object for each line of these: 12.8 x the
    message for lines of three characters.)"""
    raw = CORPUS22C[name]
    assert read_with_runs(raw, monkeypatch).text >= 2, name
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)), name


def test_a_leaf_of_base64_is_decoded_a_piece_at_a_time_and_the_message_is_not_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leaf is decoded from the message itself: the bytes of a stretch are read in pieces of
    64 KiB at most (a view of the message, a copy of the piece), and the text of the leaf is never
    made: no text of the size of the leaf is made, whatever its lines are. (Fails on c924128: the
    text is made, and encoded, and cleaned.)"""
    raw = CORPUS22C["b64: irregular widths"]
    seen: list[int] = []
    real = headerguard._Runs._stretch

    def stretch(self: Any, number: int) -> Any:
        for piece in real(self, number):
            seen.append(len(piece))
            yield piece

    monkeypatch.setattr(headerguard._Runs, "_stretch", stretch, raising=False)
    expand = headerguard._Runs.expand
    sizes: list[int] = []

    def watching(self: Any, text: str) -> str:
        made = expand(self, text)
        sizes.append(len(made))
        return made

    monkeypatch.setattr(headerguard._Runs, "expand", watching)
    tree = lean_tree(raw)
    assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY))
    assert seen and max(seen) <= 64 * KIB, seen
    assert not sizes or max(sizes) < 64 * KIB, sizes


UU_SHAPES = {
    name: 1 if name.startswith("uu: one line of ") else 2
    for name in CORPUS22C
    if name.startswith("uu: ") and name != "uu: an empty text"
}


@pytest.mark.parametrize("name", list(UU_SHAPES))
def test_a_uuencoded_text_keeps_its_runs_and_is_decoded_from_them_a_line_at_a_time(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A uuencoded leaf was left to the standard library: its lines were made the text, and the
    decode (``email.message._decode_uu``) cut that into a list of its lines and joined the decoded
    lines, 7.0 x the message at 8 MiB. The leaf keeps its runs of text lines now, like any leaf
    that is no base64, and the bytes are decoded from the message a line at a time, to the bytes
    the standard library gives, for every form of the text the decode meets (the corpus). (Fails on
    c924128: the leaf is not left as runs of text lines.)"""
    raw = CORPUS22C[name]
    assert read_with_runs(raw, monkeypatch).text >= UU_SHAPES[name], name
    tree = lean_tree(raw)
    assert any(leaf._text_pending for leaf in tree.walk()), name
    assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY)), name


# --------------------------------------------------------------------------- #
# A multipart that declares base64, a first piece that holds base64 lines
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "name",
    [
        "b64: a multipart declares base64",
        "b64: a multipart declares base64, plain lines before and after",
    ],
)
def test_the_transfer_encoding_of_a_multipart_is_no_condition_of_a_run_of_its_preamble(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multipart that declares base64 and has its boundary has a preamble and an epilogue that
    are lines like any other (the parser decodes nothing of a multipart), and the stream takes
    them as runs of text. (Fails on c924128: they are lines, or runs of base64 made the text
    again, 2.0 x at 8 MiB.)"""
    raw = CORPUS22C[name]
    assert read_with_runs(raw, monkeypatch).text >= 2, name
    assert same_leaves(lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)), name


def lazy_edges(tree: Any) -> int:
    """How many preambles and epilogues of the tree are tokens that stand for runs of text lines
    alone, not yet made the text."""
    return sum(
        1
        for part in tree.walk()
        for text in (part._preamble_text, part._epilogue_text)
        if isinstance(text, str) and part._runs is not None and part._runs.holds_only_text(text)
    )


@pytest.mark.parametrize(
    "shape",
    [
        "preamble: lines of 76",
        "preamble: lines that look like base64",
        "preamble: the multipart declares base64",
    ],
)
def test_a_run_of_base64_lines_in_the_first_piece_of_a_preamble_is_given_back_as_the_stretch_it_was(
    shape: str,
) -> None:
    """The first piece of a message is read before the parser is known to be reading a preamble, so
    lines in it that look like base64 are a run; given back they were the text of the lines made
    again (the preamble was the text, 2.0 x the message at 8 MiB). The stream knows where the run
    was in the message, and the preamble is the stretch of it, tokens alone, until it is read. The
    text read is the standard library's. (Fails on c924128: the preamble is the text at once.)"""
    from sending.test_text_shapes import CORPUS22B

    raw = CORPUS22B[shape]
    tree = lean_tree(raw)
    assert lazy_edges(tree) >= 1, shape
    stock = parse_bytes(raw, DEFAULT_POLICY)
    assert [p.preamble for p in tree.walk()] == [p.preamble for p in stock.walk()]


def test_a_run_of_base64_lines_whose_place_is_not_its_own_is_given_back_as_its_lines() -> None:
    """A run is given back as the stretch of the message only if the lines it would be made again
    are the stretch's own; where a place was recorded wrongly, or the message is not there, the
    lines are made as they were. (Fails on c924128: nothing records a place.)"""
    raw = b"x" * 100 + b"\r\n" + (b"A" * 64 + b"\r\n") * 40
    runs = headerguard._Runs("\x00pyx-place-test-", text=True)
    runs.source = memoryview(raw)
    lines = (b"A" * 64 + b"\r\n") * 40
    data = binascii.a2b_base64(b"A" * 64 * 40)
    token = runs.add(data, 64, "\r\n", (102, 102 + len(lines) - 2))
    given = runs.give_base64_back(token)
    assert given.startswith(runs.mark) and runs.holds_only_text(given)
    assert runs.expand(given) == lines[:-2].decode()
    runs2 = headerguard._Runs("\x00pyx-place-test-", text=True)
    runs2.source = memoryview(raw)
    token = runs2.add(data, 64, "\r\n", (0, len(lines) - 2))  # the wrong place
    given = runs2.give_base64_back(token)
    assert not runs2.has(given) and given == lines[:-2].decode()


# --------------------------------------------------------------------------- #
# The reader lets go of the text of a part it has read
# --------------------------------------------------------------------------- #


def test_the_text_of_a_body_part_is_let_go_when_the_reader_has_read_it() -> None:
    """The reading of a message of many parts held the text of every part twice while it joined
    them (the tree's and the reader's chunks: 480 parts of 17 KiB were 2.9 x the message). A leaf of
    the lean tree lets go of its text when ``_walk`` has decoded it, and the chunks are the standard
    library's decode of the same leaves. (Fails on c924128: the leaves keep their text.)"""
    raw = CORPUS22C["parts: 12 of 17 KiB"]
    tree = lean_tree(raw)
    found = mime._walk(tree)
    leaves = [part for part in tree.walk() if not part.is_multipart()]
    assert leaves and all(leaf._released for leaf in leaves)
    with pytest.raises(headerguard.LeanTreeError):
        leaves[0].get_payload()
    stock = parse_bytes(raw, DEFAULT_POLICY)
    assert found.plain == [
        mime._decode_text(part) for part in stock.walk() if not part.is_multipart()
    ]


def test_a_leaf_the_reader_may_ask_for_its_bytes_again_keeps_its_text() -> None:
    """A multipart with no boundary is read as text, and a message that is one leaf of a TNEF
    type or named ``winmail.dat`` is asked for its bytes after the body is read (``_top_entity``):
    only a body text of ``text/plain`` or ``text/html`` is let go of, which no such question is
    asked of. (The first form of the release let go of this one, and the reading raised
    ``LeanTreeError``, found by the differential run of the review harness at level 2.
    Passes on c924128.)"""
    raw = CORPUS22C["release: a multipart with no boundary, named winmail.dat"]
    parsed = mime.parse_message(raw)
    assert parsed.attachments == [] and (parsed.body_text or "").startswith("x" * 76)
    leaves = [part for part in lean_tree(raw).walk() if not part.is_multipart()]
    mime._walk(leaves[0])
    assert not leaves[0]._released


def test_a_part_that_is_a_file_keeps_its_text_when_the_body_is_read() -> None:
    """Only the text a reader has taken as the body is let go of: the bytes of a file attached as
    text are the attachment's content. (Passes on c924128.)"""
    raw = CORPUS22C["parts: a part that is a file between texts"]
    tree = lean_tree(raw)
    found = mime._walk(tree)
    assert [attachment.name for attachment in found.attachments] == ["a.txt"]
    twin = mime._walk(parse_bytes(raw, DEFAULT_POLICY))
    assert [a.content for a in found.attachments] == [a.content for a in twin.attachments]
    released = [leaf._released for leaf in tree.walk() if not leaf.is_multipart()]
    assert released == [True, False, True]


def test_a_tree_that_is_not_lean_is_read_as_it_was() -> None:
    """The standard library's tree has nothing to let go of: the same message is read twice with
    the same answer. (Passes on c924128.)"""
    raw = CORPUS22C["parts: 12 of 17 KiB"]
    tree = parse_bytes(raw, DEFAULT_POLICY)
    assert mime._walk(tree).plain == mime._walk(tree).plain


# --------------------------------------------------------------------------- #
# The embedded multipart is written from the message
# --------------------------------------------------------------------------- #


def embedded(tree: Any) -> Any:
    """The message inside the first ``message/rfc822`` part of ``tree``."""
    part = next(p for p in tree.walk() if p.get_content_type() == "message/rfc822")
    (inner,) = part.get_payload()
    return inner


def test_the_preamble_and_the_epilogue_of_an_embedded_multipart_are_written_from_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generator writes the preamble and the epilogue of a multipart with the text they are:
    the embedded message of a forward whose multipart had 4 MiB of each held both beside the message
    it wrote (2.6 x). They are written from the message, tokens and all, and stay tokens: the bytes
    are the standard library's. (Fails on c924128: they are made the text.)"""
    import email.generator

    raw = CORPUS22C["edges: a forward of a multipart with a preamble and an epilogue"]
    tree, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    seen: list[int] = []
    real = email.generator.NLCRE  # ty: ignore[unresolved-attribute]

    class Spy:
        def split(self, text: str, *args: Any, **kwargs: Any) -> list[str]:
            seen.append(len(text))
            return real.split(text, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    monkeypatch.setattr(email.generator, "NLCRE", Spy())
    inner = embedded(tree)
    written = inner.as_bytes()
    assert written == embedded(stock).as_bytes()
    assert max(seen, default=0) < 128 * KIB, seen
    (multipart_,) = [part for part in inner.walk() if part.is_multipart()]
    assert multipart_._runs.holds_only_text(multipart_._preamble_text)
    assert multipart_._runs.holds_only_text(multipart_._epilogue_text)
    assert multipart_._edges_raw is False
    assert inner.as_bytes() == written  # (and it can be written again)
    (twin,) = [part for part in embedded(stock).walk() if part.is_multipart()]
    assert (multipart_.preamble, multipart_.epilogue) == (
        twin.preamble,
        twin.epilogue,
    )  # (and read)


@pytest.mark.parametrize(
    "name",
    [
        "edges: a forward of a multipart with a preamble and an epilogue",
        "edges: a forward of a multipart with lines that look like base64",
        "edges: a forward of a signed multipart",
        "edges: a forward whose multipart has a preamble beyond ASCII",
        "edges: a forward of a multipart in a multipart",
    ],
)
@pytest.mark.parametrize("policy", ["default", "smtp"])
def test_an_embedded_multipart_is_written_as_the_standard_generator_writes_it(
    name: str, policy: str
) -> None:
    """The embedded message of a forward, every form of its multipart's edges (a preamble and an
    epilogue, lines that look like base64, a signed multipart, 8-bit bytes, a multipart inside it),
    is written to the bytes the standard library's generator writes for the stock tree, in the
    default policy (LF) and the SMTP policy (CRLF). (Passes on c924128: the text was made.)"""
    chosen = DEFAULT_POLICY if policy == "default" else headerguard.SMTP_POLICY
    raw = CORPUS22C[name]
    got = embedded(lean_tree(raw)).as_bytes(policy=chosen)
    assert got == embedded(parse_bytes(raw, DEFAULT_POLICY)).as_bytes(policy=chosen)


def test_a_multipart_whose_edges_cannot_be_written_from_the_message_is_written_with_its_text_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a token of the preamble cannot be written (the runs say they are not what they stand
    for), the tree is written once more with the texts made, the standard library's way; the
    multipart is left as it was. (Fails on c924128: nothing is written from the message.)"""
    raw = CORPUS22C["edges: a forward of a multipart with a preamble and an epilogue"]
    tree, stock = lean_tree(raw), parse_bytes(raw, DEFAULT_POLICY)
    calls: list[int] = []

    def refuse(self: Any, payload: str, out: Any, newline: bytes) -> None:
        calls.append(1)
        raise headerguard.RunsError("a token that is no run of text lines was written")

    monkeypatch.setattr(headerguard._Runs, "write_text", refuse)
    inner = embedded(tree)
    assert inner.as_bytes() == embedded(stock).as_bytes()
    assert calls
    (multipart_,) = [part for part in inner.walk() if part.is_multipart()]
    assert multipart_._edges_raw is False


# --------------------------------------------------------------------------- #
# The stream cut at every place
# --------------------------------------------------------------------------- #


def a_wrapped(rng: random.Random, text: bytes, end: bytes) -> bytes:
    """``text`` cut into lines of one width (so that the lines of base64 are a run), of widths
    chosen at random, or of both in turn, each ended ``end``; the last one too, mostly."""
    out: list[bytes] = []
    at = 0
    mode = rng.choice(["one", "many", "both"])
    width = rng.choice([16, 20, 64, 76])
    while at < len(text):
        if mode == "many" or (mode == "both" and rng.random() < 0.3):
            width = rng.choice([1, 3, 5, 16, 20, 61, 64, 76, 100])
        out.append(text[at : at + width])
        at += width
    return end.join(out) + (end if out and rng.random() < 0.8 else b"")


def a_leaf(rng: random.Random, end: bytes) -> bytes:
    """The header block and the body of a leaf: base64 over lines of every kind, a uuencoded text,
    a text, quoted-printable, a type that is no text, a transfer encoding the stream cannot tell,
    and a message inside a message whose leaf is one of them."""
    kind = rng.choice(["b64", "b64", "b64", "b64", "uu", "text", "qp", "odd", "rfc822"])
    ctype = rng.choice([b"application/octet-stream", b"text/plain", b"image/png"])
    cte = {
        "b64": rng.choice([b"base64", b"base64", b"BASE64", b" base64 "]),
        "uu": rng.choice([b"x-uuencode", b"uuencode", b"x-uue", b"uue"]),
        "text": rng.choice([b"7bit", b"8bit", b"binary", b""]),
        "qp": b"quoted-printable",
        "odd": rng.choice([b"base64 (c)", b"=?us-ascii?q?base64?=", b"bogus"]),
        "rfc822": b"base64",
    }[kind]
    sizes = [0, 5, 40, 200, 700, 2500]
    if kind in ("b64", "odd"):
        body = a_wrapped(rng, a_base64_content(rng, sizes), end)
    elif kind == "uu":
        body = a_uuencoded_text(rng)
    elif kind == "rfc822":
        inner = (
            b"From: in@example.com"
            + end
            + b"Content-Type: application/octet-stream"
            + end
            + b"Content-Transfer-Encoding: base64"
            + end
            + end
            + a_wrapped(rng, a_base64_content(rng, sizes), end)
        )
        return b"Content-Type: message/rfc822" + end + end + inner
    else:
        body = end.join(
            rng.choice([b"abc", b"", b"caf\xe9", b"x" * 60]) for _ in range(rng.randint(0, 12))
        )
    fields = b"Content-Type: " + ctype + end
    if cte:
        fields += b"Content-Transfer-Encoding: " + cte + end
    return fields + end + body


def a_message_of_leaves(rng: random.Random) -> bytes:
    """A multipart of one to three leaves (:func:`a_leaf`), with a preamble and an epilogue that
    are sometimes lines of base64, the multipart itself sometimes declaring base64, a closing
    boundary line that is sometimes missing."""
    end = rng.choice([b"\r\n", b"\r\n", b"\n", b"\r"])
    out = b"From: a@example.com" + end + b"MIME-Version: 1.0" + end
    out += b'Content-Type: multipart/mixed; boundary="B0"' + end
    if rng.random() < 0.2:
        out += b"Content-Transfer-Encoding: base64" + end
    out += end
    if rng.random() < 0.5:
        out += a_wrapped(rng, a_base64_content(rng, [40, 200, 700]), end)
    for _ in range(rng.randint(1, 3)):
        out += b"--B0" + end + a_leaf(rng, end)
        out += rng.choice([end, end, b""])
    if rng.random() < 0.85:
        out += b"--B0--" + rng.choice([end, b""])
    if rng.random() < 0.5:
        out += a_wrapped(rng, a_base64_content(rng, [40, 200, 700]), end)
    return out


def tree_signature(tree: Any) -> tuple[list[Any], list[Any]]:
    """Every entity of a tree: its type, header fields, preamble and epilogue, and for a leaf the
    bytes and the defects once they are asked for (a base64 leaf the parse decoded noted them when
    it was decoded); and the text of the leaves that kept it (``None`` for one that let go)."""
    entries: list[Any] = []
    texts: list[Any] = []
    for part in tree.walk():
        entry = [
            part.get_content_type(),
            [(name, str(value)) for name, value in part.raw_items()],
            part.preamble,
            part.epilogue,
            part.get_unixfrom(),
        ]
        if part.is_multipart():
            entry.append([type(defect).__name__ for defect in part.defects])
        else:
            entry.append(part.get_payload(decode=True))
            entry.append([type(defect).__name__ for defect in part.defects])
            texts.append(None if getattr(part, "_released", False) else part.get_payload())
        entries.append(entry)
    return entries, texts


def cutting(cuts: list[int]) -> Any:
    def feeder(parser: Any, raw: bytes) -> Any:
        edges = [0, *sorted({c for c in cuts if 0 < c < len(raw)}), len(raw)]
        for start, stop in zip(edges, edges[1:], strict=False):
            if stop > start:
                parser.feed(raw[start:stop])
        return parser.close()

    return feeder


@pytest.mark.parametrize("run", [1, 6])
def test_a_leaf_of_every_kind_cut_at_every_place_is_the_standard_librarys_tree(
    run: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Messages of leaves that declare base64 over lines of every kind (runs of one width and
    lines of other widths, padding in the wrong place, blanks and 8-bit bytes among the characters,
    every line end, no line end after the last), uuencoded texts, quoted-printable and plain
    texts, a transfer encoding the stream cannot tell, a leaf inside a message, preambles and
    epilogues of lines of base64, a multipart that declares base64: cut in two at EVERY place, in
    three at random places and in many, with a run of ``run`` bytes or more taken as a run of text
    (and three lines or more as a run of base64): what the lean tree gives for every leaf, bytes
    and defects, preamble and epilogue and text, is the standard library's tree's. The sweep that
    shows the decode from the pieces right wherever the stream is cut: it counts the decodes made
    from runs of text lines and wants a thousand. (Fails on c924128: there is no such decode.)"""
    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    monkeypatch.setattr(headerguard, "_TEXT_RUN_BYTES", run, raising=False)
    monkeypatch.setattr(headerguard, "_STRETCH_COST", run, raising=False)
    monkeypatch.setattr(headerguard, "_RUN_LINES", 3)
    monkeypatch.setattr(headerguard, "_RUN_PATTERNS", {})
    decodes = []
    real_decode = headerguard._Runs._decode_with_text  # (the code before the item has none)

    def counting(self: Any, parts: list[str]) -> Any:
        decodes.append(len(parts))
        return real_decode(self, parts)

    monkeypatch.setattr(headerguard._Runs, "_decode_with_text", counting)
    rng = random.Random(run)
    taken = Taken(monkeypatch)
    checked = 0
    for _ in range(9):
        raw = a_message_of_leaves(rng)
        with monkeypatch.context() as patch:
            patch.setattr(headerguard, "TEXT_RUNS_ENABLED", False)
            patch.setattr(headerguard, "RUNS_ENABLED", False)
            want, want_texts = tree_signature(parse_bytes(raw, DEFAULT_POLICY))
        plans = [[at] for at in range(1, len(raw))]
        plans += [sorted(rng.sample(range(1, len(raw)), 2)) for _ in range(20) if len(raw) > 3]
        plans += [
            sorted(rng.sample(range(1, len(raw)), min(len(raw) - 1, many)))
            for many in (5, 12, 40)
            for _ in range(6)
            if len(raw) > 3
        ]
        for cuts in plans:
            with monkeypatch.context() as patch:
                patch.setattr(headerguard, "_feed_in_pieces", cutting(cuts))
                got, got_texts = tree_signature(lean_tree(raw))
            assert got == want, (raw, cuts)
            for text, twin in zip(got_texts, want_texts, strict=True):
                assert text is None or text == twin, (raw, cuts)
            checked += 1
    assert checked > 1500 and taken.text > 300, (checked, taken.text)
    assert len(decodes) > 1000, len(decodes)


# --------------------------------------------------------------------------- #
# The self-test at import, a Python that decodes uuencode another way, Python 3.13
# --------------------------------------------------------------------------- #


def test_the_self_test_covers_the_decode_of_a_base64_leaf_from_its_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The self-test at import parses a leaf of base64 over lines of five widths with runs and
    without and asks the same tree of both; a decode from the runs that gave other bytes turns the
    runs of text lines off, once, at import (the log says so), and the messages are read as they
    always were. (Fails on c924128: the self-test has no such leaf.)"""
    assert headerguard._text_runs_work()
    real = headerguard._Runs._decode_with_text

    def wrong(self: Any, parts: list[str]) -> Any:
        found = real(self, parts)
        return None if found is None else (found[0][::-1], found[1])

    monkeypatch.setattr(headerguard._Runs, "_decode_with_text", wrong)
    assert headerguard._text_runs_work() is False


def test_the_self_test_covers_the_decode_of_a_uuencoded_leaf_from_its_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same for a uuencoded leaf: a streaming decode that gave other bytes than the standard
    library's decode of the text turns the runs of text lines off at import. (Fails on c924128: the
    self-test has no such leaf.)"""
    assert headerguard._text_runs_work()
    real = headerguard._uudecoded
    monkeypatch.setattr(headerguard, "_uudecoded", lambda data: real(data)[::-1])
    assert headerguard._text_runs_work() is False


#: A Python whose ``email.message._decode_uu`` is not the one the streaming decode was written
#: from (a process of its own, before ``headerguard`` is imported).
ANOTHER_UUDECODE = textwrap.dedent(
    """
    import email.message as message
    real = message._decode_uu
    def another(encoded):
        return real(encoded)[::-1]
    message._decode_uu = another
    """
)


def test_a_python_whose_uudecode_differs_leaves_a_uuencoded_leaf_to_the_standard_library() -> None:
    """The streaming decode is on at import only if it gives what this Python's own gives on the
    texts it tries; where it does not, the runs of text lines stay on (the other leaves have them)
    and a uuencoded leaf is not decoded from them: it is the standard library's, as it was. (Fails
    on c924128: ``STREAMING_UU`` is not there.)"""
    code = (
        ANOTHER_UUDECODE
        + "import pyexchangeserver.content.headerguard as hg\n"
        + "print('RUNS', hg.RUNS_ENABLED, 'TEXT', hg.TEXT_RUNS_ENABLED, 'UU', hg.STREAMING_UU)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(headerguard.__file__).parents[2])},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "RUNS True TEXT True UU False", done.stdout


@pytest.mark.parametrize("name", [name for name in UU_SHAPES if "forwarded" not in name])
def test_a_uuencoded_leaf_is_the_standard_librarys_where_the_streaming_decode_is_off(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``STREAMING_UU`` off the leaf keeps no runs of text (the stream still takes them, and
    the leaf is given the text they stand for), and the tree is the standard library's. (Passes on
    c924128, where a uuencoded leaf is the standard library's to decode.)"""
    monkeypatch.setattr(headerguard, "STREAMING_UU", False, raising=False)
    raw = CORPUS22C[name]
    tree = lean_tree(raw)
    uu = [
        leaf
        for leaf in tree.walk()
        if str(leaf.get("content-transfer-encoding", "")).lower() in headerguard._UUENCODINGS
    ]  # (the text parts beside it keep their runs)
    assert uu or "second field" in name, name
    assert not any(leaf._text_pending for leaf in uu), name
    assert same_leaves(tree, parse_bytes(raw, DEFAULT_POLICY)), name


THIRTEEN_22C = (
    "from __future__ import annotations\nimport binascii, json, random, sys\n"
    + "from typing import Any\n"
    + f"ALPHABET = {ALPHABET!r}\nJUNK = {JUNK!r}\nLINE_ENDS = {LINE_ENDS!r}\n"
    + "from pyexchangeserver.content import headerguard\n"
    + inspect.getsource(same_leaves)
    + inspect.getsource(a_base64_content)
    + inspect.getsource(a_base64_text)
    + inspect.getsource(runs_of)
    + inspect.getsource(a_uuencoded_text)
    + textwrap.dedent(
        """
    import pyexchangeserver.content.headerguard as hg
    from pyexchangeserver.content.headerguard import DEFAULT_POLICY, DecodedMessage, parse_bytes
    out = {
        "version": sys.version.split()[0], "runs": hg.RUNS_ENABLED, "text": hg.TEXT_RUNS_ENABLED,
        "uu": hg.STREAMING_UU,
    }
    shapes = json.load(open(sys.argv[1]))
    count = {"n": 0}
    real = hg._Runs.add_text
    def add_text(self, a, b):
        count["n"] += 1
        return real(self, a, b)
    hg._Runs.add_text = add_text
    out["same"], out["tokens"] = {}, {}
    for name, path in shapes.items():
        raw = open(path, "rb").read()
        count["n"] = 0
        lean = parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage)
        out["tokens"][name] = count["n"]
        out["same"][name] = same_leaves(lean, parse_bytes(raw, DEFAULT_POLICY))
    rng = random.Random(13)
    wrong = 0
    for _ in range(1500):
        raw = a_base64_text(rng)
        runs, payload = runs_of(rng, raw)
        value, defects = hg._decode_b(raw.translate(None, b"\\r\\n"))
        found = runs.decode(payload)
        if (
            found is None
            or found[0] != value
            or [type(d) for d in found[1]] != [type(d) for d in defects]
        ):
            wrong += 1
    out["decode_wrong"] = wrong
    wrong = 0
    for _ in range(1500):
        data = a_uuencoded_text(rng)
        twin = hg.Message()
        twin["Content-Transfer-Encoding"] = rng.choice(["x-uuencode", "uuencode", "x-uue", "uue"])
        twin.set_payload(data.decode("ascii", "surrogateescape"))
        wrong += hg._uudecoded(data) != twin.get_payload(decode=True)
    out["uu_wrong"] = wrong
    print(json.dumps(out))
    """
    )
)

SHAPES_FOR_THE_INTERPRETERS_22C = [
    "b64: lines of three characters (a group cut)",
    "b64: irregular widths",
    "b64: widths from 1 to 76",
    "b64: junk and padding",
    "b64: 8-bit bytes",
    "b64: padding in the middle",
    "b64: runs of one width and stretches of others",
    "b64: a multipart declares base64",
    "uu: CRLF",
    "uu: short lines",
    "uu: a begin whose mode is no number, then one that is",
    "edges: a forward of a multipart with a preamble and an epilogue",
]


@pytest.mark.parametrize("python", ["this", "3.13"])
def test_the_decode_from_the_runs_is_the_interpreters_own_on_python_3_13_as_on_this_one(
    python: str, tmp_path: Path
) -> None:
    """The decode of a base64 leaf from its runs of text lines and the streaming uudecode are
    written from this Python's ``decode_b`` and ``_decode_uu``; on 3.13 the corpus of shapes builds
    the standard library's tree, and 1500 texts of every kind a base64 leaf holds and 1500 of a
    uuencoded one decode to what that interpreter's own decode gives, bytes and defects. The same
    process on this interpreter is the control. (Fails on c924128: there is no such decode. Skipped
    where there is no Python 3.13.)"""
    interpreter = sys.executable if python == "this" else python_3_13()
    if interpreter is None:
        pytest.skip("no Python 3.13 on this machine")
    shapes = {}
    for name in SHAPES_FOR_THE_INTERPRETERS_22C:
        path = tmp_path / f"{len(shapes)}.eml"
        path.write_bytes(CORPUS22C[name])
        shapes[name] = str(path)
    listing = tmp_path / "shapes.json"
    listing.write_text(json.dumps(shapes), encoding="utf-8")
    done = subprocess.run(
        [interpreter, "-c", THIRTEEN_22C, str(listing)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(headerguard.__file__).parents[2])},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert (got["runs"], got["text"], got["uu"]) == (True, True, True), got
    assert all(got["same"].values()), got["same"]
    assert all(count >= 1 for count in got["tokens"].values()), got["tokens"]
    assert (got["decode_wrong"], got["uu_wrong"]) == (0, 0), got


# --------------------------------------------------------------------------- #
# The peak of the shapes the item brought to the target, at 8 MiB
# --------------------------------------------------------------------------- #


def big_base64(size: int) -> bytes:
    """The base64 text of random bytes, ``size`` characters of it."""
    return base64.b64encode(random.Random(5).randbytes(size * 3 // 4))


def a_file_with_blanks_between_the_groups(size: int) -> bytes:
    """An attachment of lines of five widths with a blank after every four characters."""
    text = big_base64(size)
    return attached(wrap(b" ".join(text[at : at + 4] for at in range(0, len(text), 4))))


def a_file_with_a_stray_line(size: int) -> bytes:
    """An attachment of lines of 76 characters and a line of 61 after every 400 of them."""
    text = big_base64(size)
    out: list[bytes] = []
    for number, at in enumerate(range(0, len(text), 76)):
        out.append(text[at : at + 76])
        if number % 400 == 399:
            out.append(text[:61])
    return attached(b"\r\n".join(out) + b"\r\n")


def a_file_of_runs_and_short_stretches(size: int) -> bytes:
    """An attachment of runs of 32 lines of 76 characters with 2850 characters in lines of five
    between them (3990 bytes: below the 4096 that a stretch needed to be taken as a run of text
    lines when 2-22c took the lines of a leaf of base64)."""
    text = big_base64(size)
    out: list[bytes] = []
    at = 0
    while at < len(text):
        run = text[at : at + 2432]
        out += [run[i : i + 76] for i in range(0, len(run), 76)]
        at += len(run)
        rest = text[at : at + 2850]
        out += [rest[i : i + 5] for i in range(0, len(rest), 5)]
        at += len(rest)
    return attached(b"\r\n".join(out) + b"\r\n")


def a_uuencoded_message(size: int) -> bytes:
    data = (b"The quick brown fox jumps\r\n" * (size // 27 + 1))[: size * 45 // 62]
    return one_part(uu_body(lines=uu_text(data)), cte="x-uuencode")


def a_forward_of_a_multipart_with_edges(size: int) -> bytes:
    """A forwarded message whose multipart has a preamble and an epilogue of half the size each."""
    return head() + multipart(
        NOTE,
        forwarded(
            INNER
            + multipart(
                text_entity(b"inner one"),
                boundary="IN",
                preamble=rows(b"abc\r\n", size // 2),
                epilogue=rows(b"def\r\n", size // 2),
            )
        ),
    )


def a_multipart_that_declares_base64(size: int) -> bytes:
    """A multipart that declares base64 over a preamble of lines that look like base64."""
    line = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n"
    return (
        head()
        + b'Content-Type: multipart/mixed; boundary="B0"\r\n'
        + b"Content-Transfer-Encoding: base64\r\n\r\n"
        + rows(line, size)
        + b"--B0\r\nContent-Type: text/plain\r\n\r\nhi\r\n--B0--\r\n"
    )


#: shape -> (the message at a size, the most the reading of it may hold at its peak in multiples of
#: the message). A bound is what the shape costs now, rounded up; the target of the stage is 3 x,
#: and the gates (``test_gates.py``) keep 5 % off it. What c924128 held at 8 MiB is in the
#: docstring of the test.
PEAKS_22C: dict[str, tuple[Any, float]] = {
    "base64 declared, lines of three characters": (
        lambda n: one_part(rows(b"abc\r\n", n - n % 20), cte="base64"),
        1.1,
    ),
    "base64 declared, words": (lambda n: one_part(rows(b"abc def\r\n", n), cte="base64"), 1.2),
    "base64 declared, 8-bit bytes": (
        lambda n: one_part(rows(b"ab\xe9\r\n", n), cte="base64"),
        0.8,
    ),
    "a file of base64, lines of five widths": (lambda n: attached(wrap(big_base64(n))), 1.0),
    "a file of base64, a blank between the groups": (a_file_with_blanks_between_the_groups, 0.9),
    "a file of base64, the last group cut": (lambda n: attached(wrap(big_base64(n)[:-3])), 1.3),
    "a file of base64, all on one line": (lambda n: attached(big_base64(n)), 2.3),
    "a file of base64, a stray line": (a_file_with_a_stray_line, 1.8),
    "a file of base64, runs and short stretches": (a_file_of_runs_and_short_stretches, 1.2),
    "a uuencoded text": (a_uuencoded_message, 1.7),
    "480 parts of 17 KiB": (
        lambda n: (
            head() + multipart(*[text_entity(rows(b"abc def\r\n", n // 480)) for _ in range(480)])
        ),
        2.3,
    ),
    "a multipart that declares base64, a preamble that looks like base64": (
        a_multipart_that_declares_base64,
        0.4,
    ),
    "a forwarded multipart with a preamble and an epilogue": (
        a_forward_of_a_multipart_with_edges,
        1.9,
    ),
}


@pytest.mark.parametrize("shape", list(PEAKS_22C))
def test_a_shape_of_the_item_is_read_within_its_bound_at_8_mib(shape: str) -> None:
    """``MessageReading.of`` of 8 MiB, with the limits of the door: the Python memory at its peak,
    in multiples of the message. On c924128, in the same multiples: a text part that declares
    base64 over lines of three characters 12.8, words 9.4, 8-bit bytes 28.4; a file of base64 whose
    lines are of five widths 3.7, with a blank between the groups 4.4, with the last group cut 5.4,
    all on one line 3.0, with a stray line 2.7, runs and short stretches 8.9; a uuencoded text 7.0;
    480 parts of 17 KiB 2.9; a multipart that declares base64 over a preamble that looks like base64
    2.0; a forwarded multipart with a preamble and an epilogue 2.6. (Fails on c924128 for every
    shape: the bounds are what the shapes cost now.)"""
    make, bound = PEAKS_22C[shape]
    raw = make(8 * MIB)
    peak, reading = reading_peak(raw)
    assert reading.parsed is not None
    assert peak <= bound, f"{shape}: {peak:.2f} x the message; the bound is {bound} x"


#: shape -> the bound, for the structure check that every door makes.
CHECK_PEAKS_22C: dict[str, float] = {
    "a file of base64, lines of five widths": 0.4,
    "base64 declared, lines of three characters": 0.4,
    "480 parts of 17 KiB": 1.3,
    "a forwarded multipart with a preamble and an epilogue": 0.6,
}


@pytest.mark.parametrize("shape", list(CHECK_PEAKS_22C))
def test_the_structure_check_of_8_mib_holds_a_fraction_of_these_messages(shape: str) -> None:
    """``HeaderLimits.check`` of 8 MiB of these shapes: tokens whatever the lines are (0.1 x for
    a file of base64, 0.4 x for a forwarded multipart, 1.0 x for 480 parts, which it keeps as 480
    entities). (Passes on c924128: the structure check already took the lines of any part.)"""
    raw = PEAKS_22C[shape][0](8 * MIB)
    peak = check_peak(raw)
    assert peak <= CHECK_PEAKS_22C[shape], f"{shape}: {peak:.2f} x the message"


def test_one_line_of_megabytes_followed_by_lines_is_held_once_at_a_time() -> None:
    """A file of base64 all on one line of 2 MiB, then the line that ends it and the boundary: the
    input held the pieces the line came in, the text they make, the line cut from that text and the
    join the stream makes of the lines (4 x the message); it lets go of each as it is made now
    (``_RunSubFile._crack``), and the line is a token. (Fails on c924128: 3.0 x, where the bytes
    of the decode and a copy of the text stood beside the line.)"""
    raw = attached(big_base64(2 * MIB))
    peak, reading = reading_peak(raw)
    assert reading.parsed is not None
    assert peak <= 2.4, f"{peak:.2f} x the message"
