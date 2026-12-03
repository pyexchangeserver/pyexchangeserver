"""The parse layer costs the message once, and a finished tree is freed.

``headerguard.parse_bytes`` was the standard library's ``BytesParser.parsebytes(raw)``. That decodes
the WHOLE message to a ``str`` (1.0 x the message) and copies it into a ``StringIO`` that keeps 4
bytes a character (4.0 x) before the first line is read, and then builds the tree (1.0 x): 6.2 x the
message in memory for as long as the parse runs (the copy map of the large-message work). The
headers-only parses of a whole message (``parse_headers``, EWS ``_is_parsable_mime``) did the same
and kept the body as a payload besides: 7.6 x. And a finished tree was not freed when its parse
ended: the policy of the parse holds the entity counter as its ``message_factory``, and the counter
held the root message, a cycle that only a gen-2 collection broke, so a send carried four or five
dead trees at its peak.

Now ``parse_bytes`` and ``check_mime_structure`` feed the same ``FeedParser`` the stdlib drives, in
64 KiB pieces; the counter lets go of its root when the parse is over; and the headers-only parses
read the header block, not the message. These tests pin:

* the cost: ``tracemalloc``'s peak of one parse of an 8 MiB multipart message (at most 1.5 x the
  message; it was 6.2 x), of the structure check, and of a headers-only read of it (under 0.05 x),
  also through each caller of ``parse_headers``;
* that a tree is freed by counting references alone (the collector off), whatever ended the parse,
  and that ``parse_message`` and the structure check leave no tree alive;
* that nothing else changed: on a corpus (plain, multipart, nested ``message/rfc822``, 8-bit
  headers, bare LF, lone CR, no body, a header block only, every defect the parser notes, a parse
  cut short by the entity limit or the recursion limit, line breaks and boundaries cut by the end
  of a 64 KiB piece) and on 240 random messages, the tree is exactly the one ``parsebytes``
  builds, for each policy, wherever the pieces are cut, with the same answers from the structure
  check; and the headers-only parse of the block gives the header fields (the defects, and what
  they read as) that the headers-only parse of the whole message gives.

The equivalence tests pass before the change as well (they compare the new code with a copy of the
old one): they guard what the change must not.
"""

from __future__ import annotations

import base64
import gc
import random
import sys
import tracemalloc
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from email.feedparser import BytesFeedParser
from email.message import Message
from email.parser import BytesHeaderParser, BytesParser
from email.policy import Compat32
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.orm import configure_mappers

import mime_fixtures as mf
from pyexchangeserver import compose
from pyexchangeserver.admin import reparse
from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_MAX_MIME_PARTS,
    DEFAULT_POLICY,
    SMTP_POLICY,
    HeaderLimits,
    MessageLimitError,
    MimePartsLimitError,
    MimeTooComplexError,
    _EntityCounter,
    _for_one_parse,
    _holds_entities,
    check_mime_structure,
    parse_bytes,
    parse_headers,
)
from pyexchangeserver.content.mime import header_section, parse_message
from pyexchangeserver.ews.operations import createitem
from pyexchangeserver.smtp import duplicates, greylist
from pyexchangeserver.store import Item
from pyexchangeserver.web.apps.mail import drafts
from write_lock_probe import lock_probe

MIB = 1 << 20
POLICIES = {"default": DEFAULT_POLICY, "smtp": SMTP_POLICY, "compat32": COMPAT32_POLICY}
#: The entity limits a test asks for: the default; 3 and 1, where a parse is cut short; and 0, where
#: not even the root is built (``parse_bytes`` then reads the headers of the whole message).
PART_LIMITS = [DEFAULT_MAX_MIME_PARTS, 3, 1, 0]
#: Limits tight enough to refuse a part for its own header block.
TIGHT = HeaderLimits(max_bytes=60, max_field_bytes=30, max_fields=3, max_parts=4)
CHECKS: list[tuple[HeaderLimits | None, int]] = [
    (None, DEFAULT_MAX_MIME_PARTS),
    (None, 3),
    (None, 1),
    (None, 0),
    (HeaderLimits(), DEFAULT_MAX_MIME_PARTS),
    (TIGHT, TIGHT.max_parts),
    (TIGHT, 0),
]


# --------------------------------------------------------------------------- #
# The code before the change, copied: what the new code is compared with
# --------------------------------------------------------------------------- #


def old_parse_bytes(
    raw: bytes, policy: Any = DEFAULT_POLICY, *, max_parts: int = DEFAULT_MAX_MIME_PARTS
) -> Any:
    """``headerguard.parse_bytes`` as it was: the stdlib's ``parsebytes`` of the whole message."""
    counter = _EntityCounter(policy.message_factory or Message, max_parts)
    try:
        message = BytesParser(policy=_for_one_parse(policy, counter)).parsebytes(raw)
    except (MimeTooComplexError, RecursionError):
        if counter.root is None:
            return BytesHeaderParser(policy=_for_one_parse(policy, None)).parsebytes(raw)
        counter.disarm()
        return counter.root
    counter.disarm()
    return message


def old_check_mime_structure(
    raw: bytes, max_parts: int = DEFAULT_MAX_MIME_PARTS, limits: HeaderLimits | None = None
) -> None:
    """``headerguard.check_mime_structure`` as it was."""
    if not _holds_entities(raw):
        return
    counter = _EntityCounter(Message, max_parts if max_parts > 0 else sys.maxsize, limits)

    class Guarded(Compat32):
        def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
            counter.field(sourcelines)
            return super().header_source_parse(sourcelines)

    try:
        BytesParser(policy=Guarded(message_factory=counter)).parsebytes(raw)
    except MimeTooComplexError as exc:
        raise MimePartsLimitError("parts", exc.size, exc.limit) from None
    except RecursionError:
        raise MimePartsLimitError("depth", max_parts + 1, max_parts) from None


def old_parse_headers(raw: bytes, policy: Any = DEFAULT_POLICY) -> Any:
    """``headerguard.parse_headers`` as it was: the headers-only parse of ALL of ``raw``."""
    return BytesHeaderParser(policy=_for_one_parse(policy, None)).parsebytes(raw)


def old_is_parsable_mime(raw: bytes) -> bool:
    """``createitem._is_parsable_mime`` as it was."""
    if not raw.strip():
        return False
    return bool(BytesHeaderParser().parsebytes(raw, headersonly=True).keys())


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def _b64(data: bytes) -> bytes:
    """base64 as a mail program writes it: 76 characters a line, CRLF."""
    return base64.encodebytes(data).replace(b"\n", b"\r\n")


def phone_message(photos: int = 8, photo_bytes: int = 768 * 1024, *, seed: int = 1) -> bytes:
    """A phone's message: a line of text and ``photos`` photos of random bytes (they do not
    compress). The default is 8.2 MiB on the wire, in nine parts."""
    rng = random.Random(seed)
    parts = [b"--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPhotos attached.\r\n"]
    for n in range(photos):
        parts.append(
            b"--B\r\nContent-Type: image/jpeg; name=IMG_%04d.jpg\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"Content-Disposition: attachment; filename=IMG_%04d.jpg\r\n\r\n"
            % (n, n)
            + _b64(rng.randbytes(photo_bytes))
        )
    head = (
        b"From: Alice <alice@example.invalid>\r\nTo: Bob <bob@example.invalid>\r\n"
        b"Subject: Photos\r\nDate: Mon, 26 Oct 2026 09:00:00 +0000\r\n"
        b"Message-ID: <photos-1@example.invalid>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
    )
    return head + b"".join(parts) + b"--B--\r\n"


@pytest.fixture(scope="module")
def big() -> bytes:
    raw = phone_message()
    assert len(raw) >= 8 * MIB
    return raw


HEAD = (
    b"From: Alice <alice@example.invalid>\r\n"
    b"To: Bob <bob@example.invalid>, carol@example.invalid\r\n"
    b"Subject: Hello\r\nDate: Mon, 26 Oct 2026 09:00:00 +0000\r\n"
    b"Message-ID: <1@example.invalid>\r\nMIME-Version: 1.0\r\n"
)
TEXT = b"Content-Type: text/plain; charset=utf-8\r\n"


def _many_parts(count: int) -> bytes:
    head = b"From: a@b.c\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
    part = b"--XX\r\nContent-Type: application/x-a; name=a.bin\r\n\r\nx\r\n"
    return head + part * count + b"--XX--\r\n"


def _nested(depth: int, *, messages: bool = False) -> bytes:
    """``depth`` levels of nesting, with a text part at the bottom: multiparts that are each the
    only part of the one above, or (``messages``) a ``message/rfc822`` in a ``message/rfc822``."""
    if messages:
        enclosure = b"From: a@b.c\r\nContent-Type: message/rfc822\r\n\r\n"
        return enclosure * depth + b"From: a@b.c\r\n\r\nx\r\n"
    raw = b"From: a@b.c\r\n" + b"".join(
        b"Content-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n" % (i, i)
        for i in range(depth)
    )
    raw += b"Content-Type: text/plain\r\n\r\nx\r\n"
    return raw + b"".join(b"--B%d--\r\n" % i for i in reversed(range(depth)))


def _filled(offset: int, marker: bytes, *, head: bytes = HEAD + TEXT + b"\r\n") -> bytes:
    """``head``, lines of filler, then ``marker`` with its first byte at ``offset``."""
    filler = offset - len(head)
    assert filler >= 0
    lines, rest = divmod(filler, 72)
    out = (b"x" * 70 + b"\r\n") * lines
    if rest == 1:
        out = out[:-2] + b"x\r\n"  # one line one byte longer
    elif rest:
        out += b"x" * (rest - 2) + b"\r\n"
    assert len(head) + len(out) == offset
    return head + out + marker


def _corpus() -> dict[str, bytes]:
    c: dict[str, bytes] = {}
    plain = HEAD + TEXT + b"\r\nHello\r\nWorld\r\n"
    c["plain"] = plain
    c["plain, bare LF"] = plain.replace(b"\r\n", b"\n")
    c["plain, lone CR"] = plain.replace(b"\r\n", b"\r")
    c["plain, mixed line ends"] = b"A: b\r\nC: d\n\r\nbody\rmore\nlines\r\n\n\r\r\n"
    c["plain, blank lines in the body"] = HEAD + b"\r\n" + b"a\r\n\r\nb\r\n\r\n\r\n"
    c["plain, no final newline"] = HEAD + b"\r\nno newline at the end"
    c["plain, ends in a lone CR"] = HEAD + b"\r\nbody\r"
    c["plain, ends in CR LF CR"] = HEAD + b"\r\nbody\r\n\r"
    c["no body"] = HEAD + b"\r\n"
    c["a header block only"] = HEAD
    c["a header block only, no final newline"] = b"Subject: x"
    c["a header block only, bare LF"] = b"Subject: x\nTo: y@z\n"
    c["empty"] = b""
    c["a blank line"] = b"\r\n"
    c["a lone CR"] = b"\r"
    c["starts with a blank line"] = b"\r\nSubject: not a header\r\n\r\nbody"
    c["starts with a lone CR"] = b"\rSubject: not a header\r\rbody"
    c["unix-from"] = b"From alice@example.invalid Mon Oct 26 09:00:00 2026\r\n" + plain
    c["folded headers"] = (
        b"Subject: a very long subject that is\r\n folded over\r\n\tthree lines\r\n"
        b"To: bob@example.invalid,\r\n carol@example.invalid,\r\n dave@example.invalid\r\n\r\nx"
    )
    c["encoded words"] = (
        b"Subject: =?utf-8?b?w6lww6k=?= =?iso-8859-1?q?caf=E9?=\r\n"
        b"From: =?utf-8?q?Zo=C3=AB?= <zoe@example.invalid>\r\n\r\nx"
    )
    c["a long recipient list (read linearly)"] = (
        b"To: "
        + b", ".join(b"Person %d <p%d@example.invalid>" % (i, i) for i in range(60))
        + b"\r\n\r\nx"
    )
    c["a header over the field cap"] = b"Subject: " + b"s" * 40_000 + b"\r\n\r\nx"
    c["NUL bytes"] = b"Subject: a\x00b\r\n\r\nbody\x00more"
    c["headers with 8-bit bytes (UTF-8)"] = (
        "Subject: café 日本\r\nFrom: Zoë <zoe@example.invalid>\r\n\r\nx".encode()
    )
    c["headers with 8-bit bytes (Latin-1)"] = (
        b"Subject: caf\xe9\r\nFrom: Zo\xeb <zoe@example.invalid>\r\n\r\nx\xff"
    )
    c["8-bit bytes in the body"] = (
        HEAD + TEXT + b"Content-Transfer-Encoding: 8bit\r\n\r\ncaf\xc3\xa9 \xff\xfe\r\n"
    )

    # structure
    c["multipart/mixed"] = mf.message(
        mf.multipart(
            "mixed",
            mf.text("plain", "Hello"),
            mf.binary("application/pdf", b"%PDF-1.4 x", name="a.pdf", disposition="attachment"),
            mf.binary("image/jpeg", b"\xff\xd8\xff\xe0\x00", name="b.jpg", disposition="inline"),
        )
    )
    c["multipart/alternative in related in mixed"] = mf.message(
        mf.multipart(
            "mixed",
            mf.multipart(
                "related",
                mf.multipart("alternative", mf.text("plain", "p"), mf.text("html", "<p>h</p>")),
                mf.binary("image/png", b"\x89PNG", name="i.png", disposition="inline", cid="i1"),
            ),
            mf.binary("application/pdf", b"%PDF", name="a.pdf", disposition="attachment"),
        )
    )
    inner = mf.message(
        mf.multipart("alternative", mf.text("plain", "inner"), mf.text("html", "<b>inner</b>")),
        headers="From: Inner <inner@example.invalid>\r\nSubject: inner\r\n",
    ).decode()
    c["nested message/rfc822"] = mf.message(
        mf.multipart(
            "mixed",
            mf.text("plain", "see attached"),
            "Content-Type: message/rfc822\r\n\r\n" + inner + "\r\n",
        )
    )
    c["message/rfc822 inside message/rfc822"] = _nested(6, messages=True)
    c["message/delivery-status"] = (
        b"From: mailer@example.invalid\r\nContent-Type: multipart/report; "
        b"report-type=delivery-status; boundary=R\r\n\r\n--R\r\nContent-Type: text/plain\r\n\r\n"
        b"failed\r\n--R\r\nContent-Type: message/delivery-status\r\n\r\n"
        b"Reporting-MTA: dns; example.invalid\r\n\r\nFinal-Recipient: rfc822; a@b.c\r\n"
        b"Action: failed\r\n\r\nFinal-Recipient: rfc822; d@e.f\r\nAction: failed\r\n\r\n"
        b"--R\r\nContent-Type: message/rfc822\r\n\r\nSubject: original\r\n\r\nx\r\n--R--\r\n"
    )
    c["multipart/digest"] = (
        b"Content-Type: multipart/digest; boundary=D\r\n\r\n--D\r\n\r\nSubject: one\r\n\r\n1\r\n"
        b"--D\r\n\r\nSubject: two\r\n\r\n2\r\n--D--\r\n"
    )
    c["preamble and epilogue"] = (
        b"Content-Type: multipart/mixed; boundary=P\r\n\r\nthe preamble\r\nmore\r\n--P\r\n"
        b"Content-Type: text/plain\r\n\r\npart\r\n--P--\r\nthe epilogue\r\n"
    )
    c["empty parts"] = (
        b"Content-Type: multipart/mixed; boundary=E\r\n\r\n--E\r\n\r\n--E\r\n\r\n\r\n--E--\r\n"
    )
    c["multipart, bare LF"] = c["multipart/mixed"].replace(b"\r\n", b"\n")
    c["multipart, lone CR"] = c["multipart/mixed"].replace(b"\r\n", b"\r")
    c["boundary look-alikes in a text part"] = (
        HEAD
        + TEXT
        + b"\r\n--B\r\nContent-Type: multipart/mixed\r\n\r\n--B--\r\n--\r\n-- \r\nsig\r\n"
    )

    # what the parser notes as a defect
    c["multipart without a boundary"] = HEAD + b"Content-Type: multipart/mixed\r\n\r\nbody\r\n"
    c["multipart, no start boundary"] = (
        b"Content-Type: multipart/mixed; boundary=XX\r\n\r\njust text\r\nmore\r\n"
    )
    c["multipart, no close boundary"] = (
        b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n--XX\r\nContent-Type: text/plain\r\n"
        b"\r\ncut off here"
    )
    c["multipart with a base64 encoding"] = (
        b"Content-Type: multipart/mixed; boundary=XX\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        b"--XX\r\n\r\nx\r\n--XX--\r\n"
    )
    c["first header line is a continuation"] = b" continued\r\nSubject: x\r\n\r\nbody"
    c["a line that is not a header in the block"] = (
        b"Subject: x\r\nthis is not a header\r\nTo: y@z\r\n\r\nbody"
    )
    c["a misplaced unix-from"] = b"Subject: x\r\nFrom nobody Mon\r\nTo: y@z\r\n\r\nbody"
    c["a unix-from as the last line of the block"] = b"Subject: x\r\nFrom nobody Mon\r\n\r\nbody"
    c["a header with no name"] = b": no name\r\nSubject: x\r\n\r\nbody"
    c["message/rfc822 with nothing in it"] = HEAD + b"Content-Type: message/rfc822\r\n\r\n"
    c["a boundary with a space"] = (
        b'Content-Type: multipart/mixed; boundary="a b"\r\n\r\n--a b\r\n\r\nx\r\n--a b--\r\n'
    )
    return c


#: What a random header line is made of (the stdlib's parser meets all of these).
_NAMES = ["From", "To", "Subject", "Date", "Message-ID", "X-Foo", "Content-Type", "Received"]
_VALUES = [
    "a@b.c",
    "Alice <a@b.c>, bob@x.y",
    "hello",
    "=?utf-8?q?h=C3=A9?=",
    "text/plain; charset=utf-8",
    "7bit",
    "x" * 600,
    "caf\udce9",
    "",
]


def _random_body(rng: random.Random, boundary: str, nl: Callable[[], str], depth: int) -> str:
    tokens = [
        "x",
        "yé",
        "-",
        "--",
        ".",
        "=",
        "\x00",
        "\udcff",
        "Subject: not a header",
        "From x",
        f"--{boundary}",
        f"--{boundary}--",
    ]
    text = "".join(
        rng.choice(tokens) + rng.choice([nl(), nl(), ""]) for _ in range(rng.randint(0, 8))
    )
    if depth or rng.random() < 0.3:
        return text
    out = [text]
    for _ in range(rng.randint(1, 3)):
        out.append(f"--{boundary}{nl()}")
        if rng.random() < 0.3:  # a part that is a multipart itself
            inner = boundary + "i"
            out.append(f"Content-Type: multipart/alternative; boundary={inner}{nl()}{nl()}")
            for _ in range(rng.randint(1, 2)):
                out.append(f"--{inner}{nl()}Content-Type: text/plain{nl()}{nl()}")
                out.append(_random_body(rng, inner, nl, 1) + nl())
            out.append(f"--{inner}--{nl()}" if rng.random() < 0.8 else "")
        else:
            out.append(
                rng.choice(["Content-Type: text/plain", "Content-Type: image/png", ""]) + nl()
            )
            out.append(nl() + _random_body(rng, boundary, nl, 1) + nl())
    out.append(f"--{boundary}--{nl()}" if rng.random() < 0.8 else "")
    out.append(_random_body(rng, boundary, nl, 1))
    return "".join(out)


def _random_message(rng: random.Random) -> bytes:
    """A message made of the things the parser has opinions about: header lines, folds and garbage,
    a unix-from, a blank line (or two, or none), multiparts that nest and may not close, and
    line ends of every kind (the same all through, or mixed)."""
    eol = rng.choice(["\r\n", "\n", "\r"])
    mixed = rng.random() < 0.3

    def nl() -> str:
        return rng.choice(["\r\n", "\n", "\r"]) if mixed else eol

    lines: list[str] = []
    for _ in range(rng.randint(0, 6)):
        roll = rng.random()
        if roll < 0.55:
            lines.append(rng.choice(_NAMES) + ": " + rng.choice(_VALUES))
        elif roll < 0.7:
            lines.append(rng.choice([" continued", "\tfolded", " "]))
        elif roll < 0.8:
            lines.append("a line that is not a header")
        elif roll < 0.88:
            lines.append("From nobody Mon Oct 26 09:00:00 2026")
        else:
            lines.append(": no name")
    boundary = f"B{rng.randint(0, 9)}"
    roll = rng.random()
    if roll < 0.5:
        subtype = rng.choice(["mixed", "alternative", "digest"])
        lines.append(f"Content-Type: multipart/{subtype}; boundary={boundary}")
    elif roll < 0.6:
        lines.append("Content-Type: message/rfc822")
    elif roll < 0.65:
        lines.append("Content-Type: multipart/mixed")
    head = "".join(line + nl() for line in lines)
    separator = rng.choice([nl(), nl(), nl() + nl(), ""])
    body = _random_body(rng, boundary, nl, 0)
    return (head + separator + body).encode("utf-8", "surrogateescape")


RANDOM = [_random_message(random.Random(seed)) for seed in range(240)]


CORPUS = _corpus()
#: Bigger shapes: too slow to cut into 1-byte pieces; run with the real pieces and a large odd one.
HEAVY = {
    "600 parts (over the entity limit)": _many_parts(600),
    "498 parts (under it)": _many_parts(498),
    "3000 nested multiparts (over it)": _nested(3000),
    "900 nested messages (over it)": _nested(900, messages=True),
    "a 200 KB line": HEAD + TEXT + b"\r\n" + b"y" * 200_000 + b"\r\nafter\r\n",
    "a 200 KB header": b"X-Long: " + b"z" * 200_000 + b"\r\nSubject: after\r\n\r\nbody",
}

#: Where a 64 KiB piece ends.
EDGE = 65536
BOUNDARY_HEAD = (
    HEAD
    + b'Content-Type: multipart/mixed; boundary="BOUNDARY-LINE"\r\n\r\n--BOUNDARY-LINE\r\n'
    + TEXT
    + b"\r\n"
)


def _straddling() -> dict[str, bytes]:
    """Messages with a line break, a boundary line or a header cut by the end of a 64 KiB piece,
    in each way there is."""
    two = b"\r\n--BOUNDARY-LINE\r\n" + TEXT + b"\r\ntwo\r\n--BOUNDARY-LINE--\r\n"
    return {
        "CR LF cut between the CR and the LF": _filled(EDGE - 1, b"\r\nafter\r\n"),
        "a lone CR ends the piece": _filled(EDGE - 1, b"\rafter\r\n"),
        "a lone LF ends the piece": _filled(EDGE - 1, b"\nafter\r\n"),
        "CR LF CR LF cut after the first CR": _filled(EDGE - 1, b"\r\n\r\nafter\r\n"),
        "a CR LF ends the piece": _filled(EDGE - 2, b"\r\nafter\r\n"),
        "a CR ends the piece, an LF line follows": _filled(EDGE - 1, b"\r\n\nafter\n"),
        "the message ends with the piece": _filled(EDGE - 2, b"\r\n"),
        "the message ends one byte over the piece": _filled(EDGE - 1, b"\r"),
        "8-bit bytes at the cut": _filled(EDGE - 1, b"\xe9\xe9after\r\n"),
        "a boundary line cut in two": _filled(EDGE - 2 - 5, two, head=BOUNDARY_HEAD),
        "a boundary line cut after its dashes": _filled(EDGE - 2 - 2, two, head=BOUNDARY_HEAD),
        "a boundary line cut after its first dash": _filled(EDGE - 2 - 1, two, head=BOUNDARY_HEAD),
        "the closing boundary cut in two": _filled(
            EDGE - 8, b"\r\n--BOUNDARY-LINE--\r\nepilogue\r\n", head=BOUNDARY_HEAD
        ),
        "a header continuation cut in two": (
            b"Subject: "
            + b"s" * (EDGE - 10)
            + b"\r\n continued\r\n\ttwice\r\nTo: a@b.c\r\n\r\nx\r\n"
        ),
        "a header name cut before its colon": (
            b"X-Pad: " + b"p" * (EDGE - 16) + b"\r\nSubject: cut\r\nTo: a@b.c\r\n\r\nbody\r\n"
        ),
    }


STRADDLING = _straddling()
EVERY = {**CORPUS, **HEAVY, **STRADDLING}


# --------------------------------------------------------------------------- #
# What a parse decided, as plain data
# --------------------------------------------------------------------------- #


def outcome(call: Callable[[], Any]) -> Any:
    """What ``call`` gave, or what it raised."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - compared with what the other one raised
        return ("raised", type(exc).__name__, str(exc))


def refusal(check: Callable[..., None], raw: bytes, max_parts: int, limits: Any) -> Any:
    """What a structure check says of ``raw``: None, or which limit it is over and by how much."""
    try:
        check(raw, max_parts, limits)
    except MessageLimitError as exc:
        return (type(exc).__name__, exc.what, exc.size, exc.limit)
    return None


def shape(message: Any) -> Any:
    """Everything the parser decided about a tree: classes, raw header fields, defects, the
    unix-from, preamble, epilogue and payloads, recursively; the policy it carries."""
    payload = message.get_payload()
    policy = message.policy
    return (
        type(message).__name__,
        (type(policy).__name__, policy.linesep, getattr(policy, "utf8", None)),
        message.get_unixfrom(),
        list(message.raw_items()),
        [(type(d).__name__, str(d)) for d in message.defects],
        message.preamble,
        message.epilogue,
        [shape(p) for p in payload] if isinstance(payload, list) else payload,
    )


def reads_as(message: Message) -> Any:
    """What the fields of ``message`` come to when read: each header as text (through the
    policy's header classes, with their defects), and what the server asks of a message."""
    fields = []
    for name in dict.fromkeys(key.lower() for key in message):
        values = outcome(
            lambda name=name: [
                (str(h), [type(d).__name__ for d in getattr(h, "defects", ())])
                for h in message.get_all(name, [])
            ]
        )
        fields.append((name, values))
    return (
        fields,
        outcome(message.get_content_type),
        outcome(message.get_boundary),
        outcome(message.get_filename),
        outcome(message.get_content_charset),
        outcome(message.is_multipart),
    )


def whole(message: Message) -> Any:
    """A tree, what its fields read as, and the bytes it is written as."""
    return shape(message), reads_as(message), outcome(message.as_bytes)


def headers_of(message: Message) -> Any:
    """What a headers-only parse decides: the fields and what they read as, not the payload."""
    return (
        list(message.raw_items()),
        message.get_unixfrom(),
        [(type(d).__name__, str(d)) for d in message.defects],
        reads_as(message),
        message.keys(),
    )


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #


def traced_peak(work: Callable[[], Any]) -> tuple[int, Any]:
    """``(the most Python memory work() held above what was held before it, what it returned)``."""
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = work()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return peak - before, result


def times(peak: int, raw: bytes) -> str:
    return f"{peak / len(raw):.2f} x the message ({peak / MIB:.1f} of {len(raw) / MIB:.1f} MiB)"


def test_one_parse_of_a_message_costs_about_the_message(big: bytes, gc_quiet: None) -> None:
    """Was 6.2 x: the whole message as a ``str``, again in a ``StringIO`` at 4 bytes a character,
    then the tree. The tree is 1.0 x; the rest is one part's lines at a time."""
    peak, message = traced_peak(lambda: parse_bytes(big))
    assert message.is_multipart() and len(list(message.iter_parts())) == 9
    assert peak <= 1.5 * len(big), times(peak, big)


def test_the_structure_check_costs_about_the_message(big: bytes, gc_quiet: None) -> None:
    peak, _ = traced_peak(lambda: check_mime_structure(big))
    assert peak <= 1.5 * len(big), times(peak, big)


def test_reading_a_message_costs_the_tree_and_the_decoded_attachments(
    big: bytes, gc_quiet: None
) -> None:
    """``parse_message``: the tree (1.0 x), the decoded attachments (0.73 x) it returns the bytes
    of, and the little that is in flight. It was 6.2 x (the parse's own, before any attachment)."""
    peak, parsed = traced_peak(lambda: parse_message(big))
    assert len(parsed.attachments) == 8
    assert peak <= 2.6 * len(big), times(peak, big)


def test_a_headers_only_read_of_a_whole_message_costs_nothing(big: bytes, gc_quiet: None) -> None:
    """Was 7.6 x: it decoded and copied all of ``big``, and kept its body as the payload."""
    peak, headers = traced_peak(lambda: parse_headers(big))
    assert str(headers["subject"]) == "Photos"
    assert peak < 0.05 * len(big), times(peak, big)


def test_the_parser_is_fed_the_header_block_and_no_more(big: bytes) -> None:
    """The lock probe sees what the stdlib's feed parser is given: the block, up to the blank
    line that ends it, and nothing of the body."""
    block = big[: big.index(b"\r\n\r\n") + 4]
    with lock_probe(threshold=1) as probe:
        parse_headers(big)
    assert [(op.size, op.headers_only) for op in probe.parses()] == [(len(block), True)]


def test_the_parser_is_fed_in_pieces_of_64_kib(big: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """``BytesParser.parsebytes`` hands the feed parser the whole message as one ``str``. The
    pieces are the whole message, in order, none of them over 64 KiB."""
    fed: list[bytes] = []
    original = BytesFeedParser.feed

    def spy(self: BytesFeedParser, data: Any) -> None:
        fed.append(bytes(data))
        original(self, data)

    monkeypatch.setattr(BytesFeedParser, "feed", spy)
    parse_bytes(big)

    assert b"".join(fed) == big
    assert max(map(len, fed)) <= 64 * 1024
    assert len(fed) == -(-len(big) // (64 * 1024))


def test_a_full_parse_is_a_feed_parser_made_in_headerguard(monkeypatch: pytest.MonkeyPatch) -> None:
    """``test_mime_structure``'s ``never_parsed`` stands for "the full parse ran" as
    ``headerguard.BytesFeedParser`` being built. Pin that it is: the structure check builds one for
    a message that can hold entities and none for one that cannot, and ``parse_bytes`` always."""
    built: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> BytesFeedParser:
        built.append(kwargs.get("policy"))
        return BytesFeedParser(*args, **kwargs)

    monkeypatch.setattr(headerguard, "BytesFeedParser", spy)
    check_mime_structure(CORPUS["plain"])
    assert built == []
    check_mime_structure(CORPUS["multipart/mixed"])
    assert len(built) == 1
    parse_bytes(CORPUS["plain"])
    assert len(built) == 2


# --------------------------------------------------------------------------- #
# A tree is freed when its last user lets go of it
# --------------------------------------------------------------------------- #


@contextmanager
def watched_messages() -> Iterator[list[weakref.ref[Message]]]:
    """A weak reference to every ``Message`` made inside the block (by any parse)."""
    made: list[weakref.ref[Message]] = []
    original = Message.__init__

    def init(self: Message, *args: Any, **kwargs: Any) -> None:
        made.append(weakref.ref(self))
        original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Message, "__init__", init)
        yield made


def alive(made: list[weakref.ref[Message]]) -> int:
    return sum(1 for ref in made if ref() is not None)


@contextmanager
def recursion_limit_above_here(frames: int) -> Iterator[None]:
    """The interpreter's recursion limit lowered to ``frames`` deeper than the caller is now."""
    depth = 0
    frame: Any = sys._getframe()
    while frame is not None:
        depth += 1
        frame = frame.f_back
    saved = sys.getrecursionlimit()
    sys.setrecursionlimit(depth + frames)
    try:
        yield
    finally:
        sys.setrecursionlimit(saved)


@pytest.mark.parametrize("policy", POLICIES.values(), ids=POLICIES)
def test_a_parsed_tree_is_freed_by_counting_references_alone(policy: Any, gc_quiet: None) -> None:
    """The collector is off: the tree dies when ``del`` drops the last reference. It was held by
    a cycle: message -> policy -> the parse's entity counter -> its root, the message."""
    raw = CORPUS["nested message/rfc822"]
    with watched_messages() as made:
        message = parse_bytes(raw, policy)
        parts = list(message.walk())
        assert len(parts) >= 5
        del parts
        ref = weakref.ref(message)
        del message
    assert made and ref() is None
    assert alive(made) == 0, f"{alive(made)} of {len(made)} entities of the tree are still alive"


def test_a_tree_whose_long_headers_were_read_is_freed_too(gc_quiet: None) -> None:
    """A header of more than 512 characters is read by the linear reader, which makes a header
    class tied to the parse's registry (a cycle of its own). The tree does not hang on it."""
    raw = CORPUS["a long recipient list (read linearly)"]
    with watched_messages() as made:
        message = parse_bytes(raw)
        assert len(str(message["to"])) > 512
        assert type(message["to"]).__name__.endswith("LinearAddresses")
        ref = weakref.ref(message)
        del message
    assert made and ref() is None and alive(made) == 0


@pytest.mark.parametrize(("limit", "kept"), [(3, 2), (1, 0)])
def test_a_tree_cut_short_by_the_entity_limit_is_freed_too(
    limit: int, kept: int, gc_quiet: None
) -> None:
    """What a truncated parse returns is the root the counter held: it must still be returned, and
    be freed with its last user."""
    with watched_messages() as made:
        message = parse_bytes(_many_parts(50), max_parts=limit)
        assert message["from"] == "a@b.c" and len(list(message.iter_parts())) == kept
        del message
    assert made and alive(made) == 0


def test_a_tree_cut_short_by_the_recursion_limit_is_freed_too(gc_quiet: None) -> None:
    raw = _nested(900, messages=True)
    with watched_messages() as made, recursion_limit_above_here(250):
        message = parse_bytes(raw, max_parts=100_000)
        assert message["from"] == "a@b.c"
        del message
    assert made and alive(made) == 0


@pytest.mark.parametrize("policy", POLICIES.values(), ids=POLICIES)
def test_a_parse_that_raises_leaves_no_tree_alive(policy: Any, gc_quiet: None) -> None:
    """Whatever ends a parse, the tree it had built is not kept by the counter."""

    def refuse(self: Any, sourcelines: list[str]) -> Any:
        raise KeyError("a header the policy refuses")

    with watched_messages() as made, pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(policy), "header_source_parse", refuse)
        with pytest.raises(KeyError):
            parse_bytes(CORPUS["multipart/mixed"], policy)
    assert made and alive(made) == 0


def test_the_structure_check_leaves_no_tree_alive(big: bytes, gc_quiet: None) -> None:
    """Passed, refused for its entity count, and refused for its depth: no tree is left."""
    with watched_messages() as made:
        check_mime_structure(big)
    assert made and alive(made) == 0
    with watched_messages() as made, pytest.raises(MimePartsLimitError):
        check_mime_structure(_many_parts(600))
    assert made and alive(made) == 0
    with watched_messages() as made, pytest.raises(MimePartsLimitError):
        check_mime_structure(CORPUS["multipart/mixed"], 3)
    assert made and alive(made) == 0
    with (
        watched_messages() as made,
        recursion_limit_above_here(250),
        pytest.raises(MimePartsLimitError),
    ):
        check_mime_structure(_nested(900, messages=True), 100_000)
    assert made and alive(made) == 0


@pytest.mark.parametrize("name", ["multipart/mixed", "nested message/rfc822", "plain"])
def test_reading_a_message_leaves_no_tree_alive(name: str, gc_quiet: None) -> None:
    with watched_messages() as made:
        parsed = parse_message(CORPUS[name])
    assert parsed.subject
    assert made and alive(made) == 0


def test_reading_a_message_of_megabytes_holds_nothing_but_its_result(
    big: bytes, gc_quiet: None
) -> None:
    """The whole point: after ``parse_message`` the tree's 8 MiB are not kept for a collection.
    (What is left, a quarter of a MiB, is the stdlib's header registry: it makes a class for each
    header it reads, and a class is cyclic garbage.)"""
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        parsed = parse_message(big)
        attachments = sum(len(a.content) for a in parsed.attachments)
        del parsed
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert attachments > 5 * MIB
    assert held < 0.1 * len(big), f"{held / MIB:.1f} MiB still held after parse_message"


def test_parsing_in_a_loop_does_not_pile_up_trees(gc_quiet: None) -> None:
    """Before the change every parse left its tree (a cycle) for the collector: a round of
    ``parse_bytes`` and ``parse_message`` of a megabyte left two trees, 2 x the message, behind it.
    With the collector off, what a loop holds grows by a few hundred KB a round (the stdlib's header
    registry makes a class for each header name it reads, and a class is cyclic garbage), not by
    the message."""
    raw = phone_message(photos=3, photo_bytes=256 * 1024)
    rounds = 10
    gc.collect()
    tracemalloc.start()
    try:
        parse_bytes(raw)
        parse_message(raw)
        floor = tracemalloc.get_traced_memory()[0]
        for _ in range(rounds):
            parse_bytes(raw)
            parse_message(raw)
        grown = tracemalloc.get_traced_memory()[0] - floor
    finally:
        tracemalloc.stop()
    assert grown < 0.5 * len(raw) * rounds, f"{grown / rounds / MIB:.2f} MiB left by each round"


# --------------------------------------------------------------------------- #
# Nothing else changed: the tree is the stdlib's
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", list(EVERY))
def test_the_tree_is_the_one_parsebytes_builds(name: str, gc_quiet: None) -> None:
    """For each message, each policy and each entity limit: the same tree, the same header fields
    and what they read as, the same defects, the same bytes when it is written."""
    raw = EVERY[name]
    for policy_name, policy in POLICIES.items():
        for limit in PART_LIMITS:
            now = parse_bytes(raw, policy, max_parts=limit)
            then = old_parse_bytes(raw, policy, max_parts=limit)
            assert whole(now) == whole(then), (policy_name, limit)


@pytest.mark.parametrize("name", list(EVERY))
def test_the_structure_check_answers_as_before(name: str, gc_quiet: None) -> None:
    """The same refusal (or none) for each limit: too many entities, too deep, or a part whose own
    header block is over the limit."""
    raw = EVERY[name]
    for limits, max_parts in CHECKS:
        assert refusal(check_mime_structure, raw, max_parts, limits) == refusal(
            old_check_mime_structure, raw, max_parts, limits
        ), (limits, max_parts)


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 4093])
def test_the_tree_does_not_depend_on_where_the_pieces_are_cut(
    size: int, monkeypatch: pytest.MonkeyPatch, gc_quiet: None
) -> None:
    """Pieces of one byte cut every line break, boundary and header in two; the feed parser joins
    them as it joins the lines of what it is handed whole."""
    monkeypatch.setattr(headerguard, "FEED_CHUNK_BYTES", size)
    for name, raw in CORPUS.items():
        for policy_name, policy in POLICIES.items():
            for limit in (DEFAULT_MAX_MIME_PARTS, 3):
                now = parse_bytes(raw, policy, max_parts=limit)
                then = old_parse_bytes(raw, policy, max_parts=limit)
                assert whole(now) == whole(then), (name, policy_name, limit, size)
        for limits, max_parts in CHECKS[:2] + CHECKS[5:6]:
            assert refusal(check_mime_structure, raw, max_parts, limits) == refusal(
                old_check_mime_structure, raw, max_parts, limits
            ), (name, max_parts, size)


def test_the_big_message_reads_the_same(big: bytes, gc_quiet: None) -> None:
    now = parse_bytes(big)
    assert shape(now) == shape(old_parse_bytes(big))
    assert reads_as(now) == reads_as(old_parse_bytes(big))


@pytest.mark.parametrize("size", [1, 5, 64, 4093, 65536])
def test_random_messages_read_the_same_wherever_the_pieces_are_cut(
    size: int, monkeypatch: pytest.MonkeyPatch, gc_quiet: None
) -> None:
    """240 messages made of what the parser has opinions about, in two policies, as the parser
    builds them from the whole text, and as ``parse_bytes`` builds them from pieces of 1 byte
    to 64 KiB (the whole of such a message is one piece, then): the same trees, the same
    defects, the same answers from the structure check."""
    monkeypatch.setattr(headerguard, "FEED_CHUNK_BYTES", size)
    for index, raw in enumerate(RANDOM):
        for policy_name in ("default", "compat32"):
            policy = POLICIES[policy_name]
            for limit in (DEFAULT_MAX_MIME_PARTS, 3):
                now = parse_bytes(raw, policy, max_parts=limit)
                then = old_parse_bytes(raw, policy, max_parts=limit)
                assert whole(now) == whole(then), (index, policy_name, limit, raw)
        for limits, max_parts in CHECKS[:2] + CHECKS[5:6]:
            assert refusal(check_mime_structure, raw, max_parts, limits) == refusal(
                old_check_mime_structure, raw, max_parts, limits
            ), (index, max_parts, raw)


def test_random_messages_have_the_same_header_fields_from_their_block(gc_quiet: None) -> None:
    """Whatever the line ends, folds, garbage lines and blank lines: the block of a message is
    where the parser ends its headers, and gives what the whole message gives."""
    for index, raw in enumerate(RANDOM):
        for policy_name in ("default", "compat32"):
            policy = POLICIES[policy_name]
            now, then = parse_headers(raw, policy), old_parse_headers(raw, policy)
            assert headers_of(now) == headers_of(then), (index, policy_name, raw)
        assert createitem._is_parsable_mime(raw) is old_is_parsable_mime(raw), (index, raw)


def depth_of(message: Any) -> int:
    """How many levels of first children a tree has."""
    levels = 0
    while True:
        payload = message.get_payload()
        if not isinstance(payload, list) or not payload:
            return levels
        message, levels = payload[0], levels + 1


@pytest.mark.parametrize("messages", [True, False], ids=["message/rfc822", "multipart"])
def test_a_parse_nested_past_the_recursion_limit_is_cut_short_not_raised(
    messages: bool, gc_quiet: None
) -> None:
    """The stdlib's own nesting limit (a ``RecursionError``) is mapped as before: the parse
    returns the entities built before it. Where exactly it strikes depends on the stack under
    it, which is a few frames lighter now, so the depths agree to a level or two."""
    raw = _nested(900, messages=messages)
    with recursion_limit_above_here(250):
        now = parse_bytes(raw, max_parts=100_000)
        then = old_parse_bytes(raw, max_parts=100_000)
    assert now["from"] == then["from"] == "a@b.c"
    assert 20 < depth_of(then) < 900
    assert abs(depth_of(now) - depth_of(then)) <= 3, (depth_of(now), depth_of(then))


def test_the_structure_check_maps_the_recursion_limit_as_before() -> None:
    raw = _nested(900)
    with recursion_limit_above_here(250):
        now = outcome(lambda: check_mime_structure(raw, 100_000))
        then = outcome(lambda: old_check_mime_structure(raw, 100_000))
    assert now == then and now[:2] == ("raised", "MimePartsLimitError")
    with recursion_limit_above_here(250), pytest.raises(MimePartsLimitError) as caught:
        check_mime_structure(raw, 100_000)
    assert (caught.value.what, caught.value.limit) == ("depth", 100_000)


@pytest.mark.parametrize("limit", [DEFAULT_MAX_MIME_PARTS, 3])
def test_the_counter_of_a_finished_parse_holds_no_message(limit: int) -> None:
    """The cycle was message -> policy -> counter -> root: the counter is empty once the parse is
    over, whether it ran to its end or was cut short."""
    message = parse_bytes(_many_parts(50), max_parts=limit)
    counter = message.policy.message_factory
    assert isinstance(counter, _EntityCounter)
    assert counter.root is None
    assert counter.count > 1


# --------------------------------------------------------------------------- #
# Headers only: the block of a message, as the whole message's headers read
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", list(EVERY))
def test_the_header_block_alone_gives_the_headers_of_the_whole_message(
    name: str, gc_quiet: None
) -> None:
    raw = EVERY[name]
    for policy_name, policy in POLICIES.items():
        now, then = parse_headers(raw, policy), old_parse_headers(raw, policy)
        assert headers_of(now) == headers_of(then), policy_name


def test_the_default_policy_is_the_default() -> None:
    raw = CORPUS["encoded words"]
    assert headers_of(parse_headers(raw)) == headers_of(old_parse_headers(raw))


EIGHT_BIT = {
    "UTF-8 names and subject": (
        "From: Zoë <zoe@example.invalid>\r\nTo: 日本 <j@example.invalid>\r\n"
        "Subject: café\r\nContent-Type: text/plain; charset=utf-8\r\n\r\ncafé\r\n"
    ).encode(),
    "Latin-1, not UTF-8": (
        b"From: Zo\xeb <zoe@example.invalid>\r\nSubject: caf\xe9\r\n"
        b"Content-Type: text/plain; charset=iso-8859-1\r\n\r\ncaf\xe9\r\n"
    ),
    "Shift-JIS, its charset in a part of the body": (
        b"From: \x95\x5c <sjis@example.invalid>\r\nTo: \x95\x5c\x8c\xbb <a@example.invalid>, "
        b"\x95\x5c <b@example.invalid>\r\nSubject: \x95\x5c\x8c\xbb\r\n"
        b'Content-Type: multipart/mixed; boundary="S"\r\n\r\n--S\r\n'
        b"Content-Type: text/plain; charset=shift_jis\r\n\r\n\x95\x5c\x8c\xbb\r\n--S--\r\n"
    ),
    "a stray 0xff in a folded header": (
        b"Subject: a\r\n \xffb\r\nTo: x@example.invalid\r\n\r\nbody\xff\r\n"
    ),
    "8-bit in the body only": HEAD + b"\r\n" + bytes(range(128, 256)) + b"\r\n",
    "8-bit in a header block with no blank line": b"Subject: caf\xe9\r\nTo: a@b.c",
}


@pytest.mark.parametrize("name", list(EIGHT_BIT))
def test_8_bit_headers_read_the_same_from_the_block_alone(name: str, gc_quiet: None) -> None:
    """The parser reads a byte as ASCII or as a lone surrogate (``surrogateescape``), whatever
    comes after it: a header value never depends on the body, nor on the charset it declares.
    (``parse_message`` does depend on it: it decodes a block that is not UTF-8 with the charset
    of the first text entity, so ``parse_header_block`` reads such a message whole. It is
    untouched.)"""
    raw = EIGHT_BIT[name]
    for policy_name, policy in POLICIES.items():
        now, then = parse_headers(raw, policy), old_parse_headers(raw, policy)
        assert headers_of(now) == headers_of(then), policy_name


def test_a_block_that_was_already_cut_is_read_as_it_was() -> None:
    """``parse_headers(header_section(raw))`` is what the bounce and the OOF guard call: the block
    comes back whole, its blank line included, so the parse is of the same bytes."""
    raw = CORPUS["multipart/mixed"]
    block = header_section(raw)
    with lock_probe(threshold=1) as probe:
        parse_headers(block, COMPAT32_POLICY)
        parse_headers(block[:-4], COMPAT32_POLICY)  # the block with no blank line after it
    assert [(op.size, op.headers_only) for op in probe.parses()] == [
        (len(block), True),
        (len(block) - 4, True),
    ]
    assert headers_of(parse_headers(block)) == headers_of(old_parse_headers(block))


@pytest.mark.parametrize(
    "raw",
    [
        b"A: b\r\n\r\nbody",
        b"A: b\n\nbody",
        b"A: b\r\rbody",
        b"A: b\n\r\nbody",
        b"A: b\r\n\nbody",
        b"A: b\r\n\rbody",
        b"A: b\r\n \r\nC: d\r\n\r\nbody",
        b"A: b\r\nC: d\r\n\r\n\r\n\r\nbody",
        b"\r\nA: b\r\n\r\nbody",
        b"\nA: b\n\nbody",
        b"A: b",
        b"",
    ],
    ids=repr,
)
def test_every_kind_of_blank_line_ends_the_block_where_the_parser_ends_it(raw: bytes) -> None:
    assert headers_of(parse_headers(raw)) == headers_of(old_parse_headers(raw))


def test_what_a_headers_only_parse_leaves_of_the_body_is_nothing() -> None:
    """The payload of a headers-only message is not the body any more (a caller that reads it is
    not a caller of ``parse_headers``: see the callers below); the fields are."""
    raw = HEAD + TEXT + b"\r\nthe body\r\n"
    assert old_parse_headers(raw).get_payload() == "the body\r\n"
    assert parse_headers(raw).get_payload() == ""


# --------------------------------------------------------------------------- #
# Every caller that handed ``parse_headers`` a whole message reads headers only
# --------------------------------------------------------------------------- #


def _item(raw: bytes) -> Any:
    """A stored message with its MIME in memory, as a transient item (no session). Its ``size`` is
    what ``compose._headers_of`` asks to tell a message that is large to the store (the header block
    is cut from the bytes the item holds, or read from the database a piece at a time when it holds
    none) from a small one. ``big`` is the first, the corpus the
    second."""
    return Item(mime_blob=raw, size=len(raw))


CALLERS: dict[str, Callable[[bytes], Any]] = {
    # smtp/duplicates.py: the Message-ID of an inbound message
    "message_id_of": lambda raw: duplicates.message_id_of(raw),
    # smtp/greylist.py: the From addresses of an inbound message
    "greylist _from_addresses": lambda raw: greylist._from_addresses(raw),
    # compose.py: References, Importance, Sensitivity and the content type of a stored message
    "compose _headers_of": lambda raw: compose._headers_of(_item(raw)),
    # compose.py: the headers a recomposed draft carries over from its previous MIME
    "compose _previous_headers": lambda raw: compose._previous_headers(raw),
    # web/apps/mail/drafts.py: the In-Reply-To of a stored draft
    "drafts _in_reply_to": lambda raw: drafts._in_reply_to(_item(raw)),
    # admin/reparse.py: whether a stored message is S/MIME
    "reparse skip_reason": lambda raw: reparse.skip_reason(cast(Any, SimpleNamespace(raw=raw))),
    # ews/operations/createitem.py: whether the MIME of a CreateItem is a message at all
    "createitem _is_parsable_mime": lambda raw: createitem._is_parsable_mime(raw),
}


@pytest.mark.parametrize("caller", list(CALLERS))
def test_a_caller_of_the_headers_costs_nothing_of_the_body(
    caller: str, big: bytes, gc_quiet: None
) -> None:
    """Each of them reads header fields (``Message-ID``, ``From``, ``References``, ``In-Reply-To``,
    importance, the content type, whether there is any header) and none of them the body. Handed a
    message of 8 MiB, none holds a fraction of it."""
    configure_mappers()  # (the first item made, by ``_item``, would configure them: not measured)
    peak, _ = traced_peak(lambda: CALLERS[caller](big))
    assert peak < 0.05 * len(big), f"{caller}: {times(peak, big)}"


def _comparable(value: Any) -> Any:
    """A caller's answer as data: a message as what its headers say."""
    return headers_of(value) if isinstance(value, Message) else value


@pytest.mark.parametrize("name", list(CORPUS))
def test_the_callers_answer_as_before(name: str, gc_quiet: None) -> None:
    """The same answers over the old reading of the headers (the whole message, headers only)."""
    raw = CORPUS[name]
    now = {caller: _comparable(outcome(lambda c=caller: CALLERS[c](raw))) for caller in CALLERS}
    with pytest.MonkeyPatch.context() as patch:
        for module in (duplicates, greylist, compose, drafts, reparse):
            patch.setattr(module, "parse_headers", old_parse_headers)
        patch.setattr(createitem, "_is_parsable_mime", old_is_parsable_mime)
        then = {
            caller: _comparable(outcome(lambda c=caller: CALLERS[c](raw))) for caller in CALLERS
        }
    assert now == then


# --------------------------------------------------------------------------- #
# EWS: is the MIME of a CreateItem a message at all
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw",
    [
        *CORPUS.values(),
        b" ",
        b"\r\n",
        b"\t \r\n \x0b\x0c",
        b"   \r\nSubject: x\r\n\r\n",
        b"\r\n\r\nSubject: x\r\n\r\nbody",
        b"no colon in this line at all",
        b"just some text\r\n\r\nmore text",
        b"x" * 1000,
        b"\xff\xfe\x00",
    ],
    ids=lambda raw: repr(raw[:30]),
)
def test_a_mime_is_a_message_as_before(raw: bytes, gc_quiet: None) -> None:
    assert createitem._is_parsable_mime(raw) is old_is_parsable_mime(raw)


def test_a_message_that_ends_in_a_line_break_is_not_copied_to_ask_if_it_is_empty(
    big: bytes, gc_quiet: None
) -> None:
    """``raw.strip()`` copies a whole message that has a CRLF at its end."""
    assert big.endswith(b"\r\n")
    peak, answer = traced_peak(lambda: createitem._is_parsable_mime(big))
    assert answer is True
    assert peak < 0.05 * len(big), times(peak, big)
