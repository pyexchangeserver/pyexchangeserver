"""One header block, at every level of the message.

Item 2-28 made the server and every receiver read one header block for one shape: the first block
of a message, and the obsolete syntax (``Bcc : x``). The standard library's feed parser decides
where a header block ends, and which of its lines are fields, in ways of its own, and it does so
for **every entity** of a message: each part of a multipart at any depth, an embedded
``message/rfc822`` and its parts. A client reads each of them by RFC 5322 (and its obsolete
syntax), or leniently. On the code before the item (``git show 7da00eb``), where the two differ,
the server acts on one structure and the people the message goes to read another:

* ``Content-Disposition : attachment; filename=a.exe`` in a part: the parser ends the part's header
  block at that line and reads a ``text/plain`` part with no attachment, where a client reads an
  attachment. Every reader of the server sees the wrong structure: the attachment rows (EAS, EWS,
  the web, and the iPhone's list), the TNEF predicate (a ``winmail.dat`` behind ``Content-Type :
  application/ms-tnef`` is no TNEF), the parts limit (a ``Content-Type : multipart/mixed`` hides
  any number of parts from the count), the spam check and the Sent copy (the bytes are the
  client's), the defang (it reads up to the first blank line, which is the parser's block only when
  the parser agrees);
* a line that is no header line (no colon; a name with an 8-bit byte, a control byte, NUL, a space
  in it) ends the block for the parser, and a lenient client reads on: the fields after it are the
  body's to the server, and header fields to the client (a Bcc not stripped, a second From the gate
  never saw);
* a line that begins with a colon, a ``From `` line, a first line that begins with white space: the
  parser skips them (``InvalidHeaderDefect``, ``MisplacedEnvelopeHeaderDefect``,
  ``FirstHeaderLineIsContinuationDefect``) and reads on, where Postfix ends the block at each;
* a line of white space only: a continuation to the parser, to Postfix and to dkimpy;
* a carriage return that no line feed follows: a line end to the parser and to the wire
  (aiosmtplib), and a character of the line to a receiver that reads CRLF and LF. In a message with
  no LF at all every line end is one: the header block is one line to such a receiver, and was one
  block to ``defang_headers``, which rewrote the encoded words of the body (F7 of the review of 2-22
  and 2-23).

The rule (``content.headerblocks``, ``content.mime.straighten_headers``): **write down what the
parser reads**, in every block of the message, before anything reads it, at every door; a message
with none of the shapes keeps its exact bytes. Where the parser ends the block at a line that is not
blank, a blank line is written there (Postfix's cleanup writes one); a line the parser skips is
removed; a lone CR is written CRLF. A door does not refuse: a client keeps a refused send in its
Outbox for ever, and the Sent copy has to be the wire. What reads a message that no door has written
(``defang_headers``, the decoding of a block) reads the block where the parser ends it
(``headerblocks.head_end``).

What these tests pin, and (``git show 7da00eb``) which of them fail on the code before the item (a
test that passes there says so, and why it is here):

* **the shapes**, each at every level (the message, a part, a nested part, an embedded message, a
  part of an embedded message), as exact bytes;
* the structure: the boundaries as the parser reads them, a ``Content-Type`` read after it is
  written, an embedded message, a digest, a delivery status, what is left as it is;
* **a property over random structures** with the shapes at random levels, against an independent
  oracle: the standard library's own parser, run with its input instrumented, and a strict RFC 5322
  reader of each block it reads. After the door every block the parser reads is the one the strict
  reader reads; what the parser read before it is read after it; straightening twice changes
  nothing; a message with none of the shapes is the same object; an obsolete line is the same
  message as the twin written in the current syntax; ``head_end`` is the parser's;
* **a message with a lone CR for every line end**, at every level and every door and on port 25
  from the internet: the blocks are written and no byte of a body changes;
* **the seven doors** of 2-28's tests, each shape at each level: a message is sent as its twin is
  (the same answers, the same recipients, the same wire message, Bob's copy and Sent copy) and what
  the parser reads of the wire and of the copies is what a strict reader reads;
* **inbound**: DKIM and ARC are verified over the bytes as received (a pass is kept), DMARC reads
  every From of the header block the clients read (and is judged for a message dkimpy cannot read),
  an attachment behind an obsolete part header is in the rows, and the parts limit counts the parts
  behind an obsolete ``Content-Type``;
* **the bound**: tens of MiB, many parts, deep nesting, lines made to be slow;
* **the count-only probe** of stored mail;
* the two residuals of 2-28: ``_any_local_recipient`` reads what the commit reads, and the bound of
  the run follows the configured header limit.

Names the item adds are imported where they are used, so that each test fails by itself on the code
before it.
"""

from __future__ import annotations

import base64
import gc
import importlib
import random
import re
import tracemalloc
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, SubElement

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mime_fixtures import sent_now
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, HeaderLimits, parse_bytes
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.store import Attachment, Item, Mailbox, SpecialFolder, session_scope

# The doors' harness is 2-28's: a world of Alice and Bob, the seven ways in, and what a send left.
from sending.test_header_faults import (  # noqa: F401 - world_template is the module's fixture
    ALICE,
    DOORS,
    NS_T,
    PASSWORD,
    answered_with,
    deliver_from_the_internet,
    eas_sender,
    items_in,
    new_world,
    open_door,
    seen,
    smtp_envelope,
    smtp_session,
    stored_draft,
    stored_in,
    unstamped,
    values_of,
    world_template,
)

CRLF = b"\r\n"

# --------------------------------------------------------------------------- #
# The oracle: the standard library's parser, instrumented, and a strict reader
# --------------------------------------------------------------------------- #

# (the parts of ``email.feedparser`` that the typeshed stubs do not have: the input of the parser,
# which is what the oracle watches, and its internals)
_feedparser: Any = importlib.import_module("email.feedparser")
BufferedSubFile: Any = _feedparser.BufferedSubFile
BytesFeedParser: Any = _feedparser.BytesFeedParser
NeedMoreData: Any = _feedparser.NeedMoreData


class _Spy(BufferedSubFile):
    """The input of the feed parser, counting what the parser consumes (a line pushed back is not
    consumed)."""

    def __init__(self) -> None:
        super().__init__()
        self.at = 0

    def readline(self) -> Any:
        line = super().readline()
        if line is not NeedMoreData and line != "":
            self.at += len(line)
        return line

    def unreadline(self, line: Any) -> None:
        super().unreadline(line)
        self.at -= len(line)


class _SpyParser(BytesFeedParser):
    """``BytesFeedParser`` that notes, for every entity it builds, where its header block begins,
    the lines it collected for it, where the parser stood after them, and the entities above it."""

    def __init__(self) -> None:
        super().__init__(policy=DEFAULT_POLICY)
        self._input = _Spy()
        self.blocks: list[dict[str, Any]] = []

    def _new_message(self) -> None:
        super()._new_message()
        self.blocks.append(
            {
                "entity": self._cur,
                "start": self._input.at,
                "lines": None,
                "after": None,
                "ancestors": list(self._msgstack[:-1]),
            }
        )

    def _parse_headers(self, lines: list[str]) -> None:
        block = self.blocks[-1]
        block["lines"] = list(lines)
        block["after"] = self._input.at
        super()._parse_headers(lines)


def _left_as_it_is(entity: Any) -> bool:
    """An entity whose inside the walk does not write (``content.headerblocks``, the module
    docstring): a delivery status (its blocks are not message headers) and a ``message/*`` part
    whose transfer encoding is not 7bit, 8bit or binary (RFC 2046 section 5.2.1 allows none)."""
    if entity.get_content_type() == "message/delivery-status":
        return True
    return entity.get_content_maintype() == "message" and str(
        entity.get("content-transfer-encoding", "7bit")
    ).lower() not in ("7bit", "8bit", "binary")


@dataclass(frozen=True)
class ReadBlock:
    """One header block as the parser read it: where it begins, its lines as bytes, what the parser
    took off after them (the blank line, or nothing) and the entity it made."""

    start: int
    text: bytes
    terminator: bytes
    entity: Any
    #: how many entities are above it
    depth: int = 0


def blocks_read_by_the_parser(raw: bytes, *, everything: bool = False) -> list[ReadBlock]:
    """Every header block the standard library's parser reads in ``raw``, in order (those inside an
    entity the walk leaves as it is, left out unless ``everything``)."""
    parser = _SpyParser()
    parser.feed(raw)
    parser.close()
    found = []
    for block in parser.blocks:
        if not everything and any(_left_as_it_is(above) for above in block["ancestors"]):
            continue
        text = "".join(block["lines"]).encode("ascii", "surrogateescape")
        found.append(
            ReadBlock(
                block["start"],
                text,
                raw[block["start"] + len(text) : block["after"]],
                block["entity"],
                len(block["ancestors"]),
            )
        )
    return found


_FIELD_NAME = rb"[\x21-\x39\x3b-\x7e]"
_BLOCK_DEFECTS = (
    "MissingHeaderBodySeparatorDefect",
    "InvalidHeaderDefect",
    "MisplacedEnvelopeHeaderDefect",
    "FirstHeaderLineIsContinuationDefect",
)


def problems_of(block: ReadBlock) -> list[str]:
    """What a **strict RFC 5322 reader** finds wrong with ``block``, as the parser read it: a reader
    for whom a line ends in CRLF or LF (a lone CR is a character of the line); a line is a field
    (``name:`` and no white space before the colon: the obsolete syntax is the writer's to retire)
    or a continuation that continues a field and says something; the block ends at a blank line (a
    line end and nothing) or where a part ends; the first line may be an mbox ``From `` line. Empty
    when the strict reader reads the fields the parser read, and nothing else. (A message that is
    CR throughout is asked for the same reading: the parser reads its header blocks, and so must a
    reader that reads CRLF and LF.)"""
    problems: list[str] = []
    names_of_defects = [type(defect).__name__ for defect in block.entity.defects]
    problems += [bad for bad in _BLOCK_DEFECTS if bad in names_of_defects]
    if re.search(rb"\r(?!\n)", block.text + block.terminator):
        problems.append("a lone CR")
    if block.terminator not in (b"", b"\r\n", b"\n"):
        problems.append(f"the block ends with {block.terminator!r}")
    lines = re.split(rb"\r\n|\n", block.text)
    if lines and lines[-1] == b"":
        lines.pop()
    fields: list[tuple[bytes, list[bytes]]] = []
    for line in lines:
        if line[:1] in (b" ", b"\t"):
            if not fields:
                problems.append("a continuation of nothing")
            elif not line.strip(b" \t"):
                problems.append("a line of white space")
            else:
                fields[-1][1].append(line)
            continue
        named = re.match(_FIELD_NAME + rb"+:", line)
        if named is None:
            problems.append(f"line {line[:30]!r} is no field")
            continue
        fields.append((line[: named.end() - 1], [line[named.end() :]]))
    strict = [
        (name.decode("latin-1"), " ".join(b" ".join(value).decode("latin-1").split()))
        for name, value in fields
    ]
    parser = [(name, " ".join(str(value).split())) for name, value in block.entity.raw_items()]
    if strict != parser:
        problems.append(f"the strict reader reads {strict}, the parser {parser}")
    return problems


def parsers_first_block_end(raw: bytes) -> int:
    """Where the parser ends the first header block of ``raw``: the lines it collected for it, less
    the ``From `` line that it pushes back to the body when that is the last of them (the oracle
    notes the lines before the parser does)."""
    lines = blocks_read_by_the_parser(raw)[0].text.splitlines(keepends=True)
    if len(lines) > 1 and lines[-1].startswith(b"From "):
        lines.pop()
    return sum(map(len, lines))


def problems_in(raw: bytes) -> list[tuple[int, list[str]]]:
    """``(where, what)`` for every header block of ``raw`` that the parser reads and a strict
    reader reads otherwise: ``[]`` is one header block, at every level."""
    return [
        (block.start, found)
        for block in blocks_read_by_the_parser(raw)
        if (found := problems_of(block))
    ]


def reading_of(raw: bytes) -> list[tuple[Any, ...]]:
    """What the parser makes of ``raw``, entity by entity: type, fields (white space collapsed),
    payload, preamble and epilogue. What the writing keeps."""
    root = parse_bytes(raw, DEFAULT_POLICY)
    out = []
    for part in root.walk():
        out.append(
            (
                " ".join(part.get_content_type().split()),
                tuple((k.lower(), " ".join(str(v).split())) for k, v in part.raw_items()),
                None if part.is_multipart() else part.get_payload(),
                part.preamble,
                part.epilogue,
            )
        )
    return out


# --------------------------------------------------------------------------- #
# A message with a shape at a level
# --------------------------------------------------------------------------- #

#: The levels a header block is at: the message's own, a part's, a part of a part's, an embedded
#: message's, and a part of an embedded message.
LEVELS = ["top", "part", "nested", "embedded", "embedded-part"]
TEXT_PART = b'Content-Type: text/plain; charset="us-ascii"'


def join(lines: list[bytes], eol: bytes = CRLF) -> bytes:
    return b"".join(line + eol for line in lines)


#: An RFC 2047 encoded word whose text holds a line break (``a LF b``): a header word that
#: ``defang_headers`` rewrites, and the text of a body, where nothing may.
WORD = b"=?utf-8?q?a=0Ab?="


def build(level: str, block: list[bytes], eol: bytes = CRLF, *, words: bool = False) -> bytes:
    """A message whose header block at ``level`` is ``block`` (its lines; ``b""`` is a blank line in
    the middle of it), the other blocks fine: every level has a body, and a text part before it.
    With ``words`` every body line ends with :data:`WORD`."""
    head = [b"From: Alice <alice@example.com>", b"To: Bob <bob@example.com>", b"MIME-Version: 1.0"]
    blank = [b""]
    tail = b" " + WORD if words else b""
    body = [b"the file" + tail]
    if level == "top":
        return join(block, eol) + eol + join([b"Hello, Bob." + tail], eol)
    if level == "part":
        outer = [*head, b'Content-Type: multipart/mixed; boundary="OUT"']
        return (
            join([*outer, *blank, b"--OUT", TEXT_PART, *blank, b"the text" + tail, b"--OUT"], eol)
            + join(block, eol)
            + eol
            + join([*body, b"--OUT--"], eol)
        )
    if level == "nested":
        outer = [*head, b'Content-Type: multipart/mixed; boundary="OUT"']
        inner = [b'Content-Type: multipart/alternative; boundary="IN"']
        return (
            join([*outer, *blank, b"--OUT", *inner, *blank, b"--IN", TEXT_PART, *blank], eol)
            + join([b"the text" + tail, b"--IN"], eol)
            + join(block, eol)
            + eol
            + join([*body, b"--IN--", b"--OUT--"], eol)
        )
    if level == "embedded":
        outer = [*head, b'Content-Type: multipart/mixed; boundary="OUT"']
        return (
            join([*outer, *blank, b"--OUT", b"Content-Type: message/rfc822", *blank], eol)
            + join(block, eol)
            + eol
            + join([b"the embedded text" + tail, b"--OUT--"], eol)
        )
    if level == "embedded-part":
        outer = [*head, b"Content-Type: message/rfc822"]
        inner = [b"Subject: inside", b'Content-Type: multipart/mixed; boundary="IN"']
        return (
            join(
                [*outer, *blank, *inner, *blank, b"--IN", TEXT_PART, *blank, b"the text" + tail],
                eol,
            )
            + join([b"--IN"], eol)
            + join(block, eol)
            + eol
            + join([*body, b"--IN--"], eol)
        )
    raise AssertionError(level)


def base_for(level: str) -> list[bytes]:
    """The two fields a block has beside the lines of a case (a message's own block has its
    From and To)."""
    if level == "top":
        return [b"From: Alice <alice@example.com>", b"To: Bob <bob@example.com>"]
    return [
        b'Content-Type: application/octet-stream; name="a.bin"',
        b'Content-Disposition: attachment; filename="a.bin"',
    ]


def placed(level: str, where: str, lines: list[bytes]) -> list[bytes]:
    """``lines`` at the start, in the middle or at the end of the level's block."""
    first, second = base_for(level)
    return {
        "start": [*lines, first, second],
        "middle": [first, *lines, second],
        "end": [first, second, *lines],
    }[where]


@dataclass(frozen=True)
class Shape:
    """A shape of a header block: its ``name`` as the walk counts it (``content.headerblocks``),
    where in the block the ``lines`` are put, and the lines the block is written as."""

    name: str
    what: str
    where: str
    lines: list[bytes]
    wanted: list[bytes]

    def __str__(self) -> str:
        return f"{self.name}: {self.what}"


SHAPES = [
    Shape("obsolete_syntax", "a space", "middle", [b"X-Obs : 1"], [b"X-Obs: 1"]),
    Shape(
        "obsolete_syntax",
        "a tab, the attachment's own field",
        "end",
        [b"Content-Disposition\t: attachment; filename=x.exe"],
        [b"Content-Disposition: attachment; filename=x.exe"],
    ),
    Shape(
        "obsolete_syntax",
        "several, the type, first",
        "start",
        [b"Content-Type  \t : text/html"],
        [b"Content-Type: text/html"],
    ),
    Shape("stray_line", "no colon", "middle", [b"junk"], [b"", b"junk"]),
    Shape("stray_line", "no colon, last", "end", [b"junk"], [b"", b"junk"]),
    Shape("stray_line", "an 8-bit name", "end", ["Näme: x".encode()], [b"", "Näme: x".encode()]),
    Shape("stray_line", "a control byte", "middle", [b"na\x01me: x"], [b"", b"na\x01me: x"]),
    Shape("stray_line", "a NUL", "middle", [b"na\x00me: x"], [b"", b"na\x00me: x"]),
    Shape("stray_line", "a space in the name", "end", [b"Foo Bar: x"], [b"", b"Foo Bar: x"]),
    Shape(
        "stray_line",
        "a name, and its colon folded onto the next line",
        "middle",
        [b"X-Name", b" : x"],
        [b"", b"X-Name", b" : x"],
    ),
    Shape(
        "empty_name", "in the middle, with a continuation", "middle", [b": no name", b" more"], []
    ),
    Shape("empty_name", "first", "start", [b": no name"], []),
    Shape("empty_name", "last, with a continuation", "end", [b": no name", b"\tmore"], []),
    Shape("envelope_line", "an mbox line first", "start", [b"From a@b Mon Jan  1 00:00:00"], []),
    Shape(
        "envelope_line",
        "an mbox line first, a fold under it",
        "start",
        [b"From a@b Mon Jan  1 00:00:00 2026", b" under it"],
        [],
    ),
    Shape("misplaced_from", "an mbox line", "middle", [b"From a@b Mon Jan  1 00:00:00 2026"], []),
    Shape(
        "misplaced_from", "an mbox line, last", "end", [b"From a@b Mon Jan  1 00:00:00 2026"], []
    ),
    Shape("orphan_continuation", "the first line", "start", [b" orphan"], []),
    Shape("orphan_continuation", "under a skipped line", "middle", [b": x", b" under"], []),
    Shape("blank_whitespace_line", "spaces", "middle", [b"   "], []),
    Shape("blank_whitespace_line", "a tab", "end", [b"\t"], []),
    Shape(
        "blank_whitespace_line",
        "a fold of white space inside a field",
        "middle",
        [b" ", b" real continuation"],
        [b" real continuation"],
    ),
]


def written(level: str, where: str, lines: list[bytes], eol: bytes = CRLF) -> bytes:
    return build(level, placed(level, where, lines), eol)


def key(level: str, name: str) -> str:
    """How the walk counts a shape: ``top.<shape>`` for the message's block, else ``nested.``."""
    return f"{'top' if level == 'top' else 'nested'}.{name}"


# --------------------------------------------------------------------------- #
# The shapes, each at every level
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("shape", SHAPES, ids=str)
def test_a_shape_is_written_as_the_parser_reads_it_at_every_level(level: str, shape: Shape) -> None:
    """The header block of the message, of a part, of a part of a part, of an embedded message, and
    of a part of an embedded message, with a line that the parser reads differently from a client
    (the module docstring): the line is written as the parser reads it, and nothing else changes. On
    the code before the item the first block alone was read, and only for the obsolete syntax."""
    from pyexchangeserver.content.mime import header_shapes, straighten_headers

    raw = written(level, shape.where, shape.lines)
    wanted = written(level, shape.where, shape.wanted)
    got = straighten_headers(raw)
    assert got == wanted
    # the parser read a block that a strict reader reads otherwise, and now reads the one it reads
    assert problems_in(raw), "the case is a shape"
    assert problems_in(got) == []
    # ... it is counted, once, where it is
    assert header_shapes(raw).get(key(level, shape.name), 0) >= 1
    assert all(
        name.startswith("top." if level == "top" else "nested.") for name in header_shapes(raw)
    )
    # ... and it is written once
    assert straighten_headers(got) is got
    assert header_shapes(got) == {}


@pytest.mark.parametrize("level", LEVELS)
def test_a_message_with_none_of_the_shapes_is_the_very_same_object(level: str) -> None:
    from pyexchangeserver.content.mime import header_shapes, straighten_headers

    raw = build(level, base_for(level))
    assert problems_in(raw) == []
    assert straighten_headers(raw) is raw
    assert header_shapes(raw) == {}


@pytest.mark.parametrize("level", LEVELS)
def test_the_lines_of_a_block_that_are_fine_keep_their_bytes_beside_a_shape(level: str) -> None:
    """Only the lines that have a shape change: the fields beside them, the body of every part and
    every byte outside a header block are the bytes that came."""
    from pyexchangeserver.content.mime import straighten_headers

    odd = [b"X-Obs \t : value", b"X-Fine:value-with-no-space", b"X-Folded: a", b"\tb"]
    raw = build(level, [*base_for(level), *odd])
    got = straighten_headers(raw)
    assert got == raw.replace(b"X-Obs \t :", b"X-Obs:")
    assert len(raw) - len(got) == 3


# --------------------------------------------------------------------------- #
# A carriage return that no line feed follows
# --------------------------------------------------------------------------- #


def lenient_fields(raw: bytes) -> list[bytes]:
    """The names of the fields a reader finds that reads CRLF and LF as line ends and a lone CR as
    a character of the line (Postfix, dkimpy and the RFC 5322 text read so; Python's parser does
    not)."""
    names = []
    for line in re.split(rb"\r?\n", raw):
        if not line:
            break
        if line[:1] in b" \t":
            continue
        found = re.match(_FIELD_NAME + rb"+[ \t]*:", line)
        if found is None:
            break
        names.append(found.group(0).rstrip(b" \t:").lower())
    return names


@pytest.mark.parametrize("level", LEVELS)
def test_a_lone_cr_in_a_block_is_written_crlf(level: str) -> None:
    """A lone CR is a line end to the parser and to the wire (aiosmtplib writes it CRLF), and a
    character of the line to a reader that reads CRLF and LF: ``X-A: 1<CR>X-B: 2`` is two fields to
    the parser and one to such a reader. Written CRLF, there is one reading. (The message here is
    an LF one; one that is CR throughout is written the same way, below.)"""
    from pyexchangeserver.content.mime import straighten_headers

    lf = written(level, "middle", [b"X-A: 1", b"X-B: 2"], eol=b"\n")
    raw = lf.replace(b"X-A: 1\n", b"X-A: 1\r")
    assert b"\r" in raw and problems_in(raw) != []
    got = straighten_headers(raw)
    assert got == lf.replace(b"X-A: 1\n", b"X-A: 1\r\n")
    assert problems_in(got) == []
    if level == "top":  # (one field to a lenient reader, two to the parser)
        assert b"x-b" not in lenient_fields(raw) and b"x-b" in lenient_fields(got)


def test_a_cr_before_a_line_end_hid_a_header_from_the_parser() -> None:
    """``X-A: 1<CR><CR><LF>Bcc: dan``: the second CR ends the block for the parser (a blank line),
    and a reader of CRLF and LF reads the Bcc as the next field. The parser's Bcc strip never saw
    it: the recipients' clients would have read who was blind-copied. Written CRLF the blank line
    is a blank line to both."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"From: a@b\r\nTo: c@d\r\nX-A: 1\r\r\nBcc: dan@remote.example\r\n\r\nbody\r\n"
    assert [name.lower() for name, _ in parse_bytes(raw, DEFAULT_POLICY).items()] == [
        "from",
        "to",
        "x-a",
    ]
    assert lenient_fields(raw) == [b"from", b"to", b"x-a", b"bcc"]
    got = straighten_headers(raw)
    assert got == b"From: a@b\r\nTo: c@d\r\nX-A: 1\r\n\r\nBcc: dan@remote.example\r\n\r\nbody\r\n"
    assert lenient_fields(got) == [b"from", b"to", b"x-a"]
    assert [name.lower() for name, _ in parse_bytes(got, DEFAULT_POLICY).items()] == [
        "from",
        "to",
        "x-a",
    ]


def test_a_cr_inside_a_line_hid_the_rest_of_the_block_from_the_parser() -> None:
    """``Subject: hi<CR>there<CRLF>Bcc: dan``: the parser reads ``there`` as a line that is no
    header line and ends the block there (everything after it is text to the server); a lenient
    reader reads one Subject and goes on to the Bcc."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"From: a@b\r\nSubject: hi\rthere\r\nBcc: dan@remote.example\r\n\r\nbody\r\n"
    assert lenient_fields(raw) == [b"from", b"subject", b"bcc"]
    got = straighten_headers(raw)
    assert (
        got == b"From: a@b\r\nSubject: hi\r\n\r\nthere\r\nBcc: dan@remote.example\r\n\r\nbody\r\n"
    )
    assert lenient_fields(got) == [b"from", b"subject"]
    assert problems_in(got) == []


#: The F7 message of the review of 2-22 and 2-23: a lone CR for every line end, and a body that
#: holds a word ``defang_headers`` rewrites.
CR_MESSAGE = (
    b"From: a@example.com\rTo: b@example.com\rSubject: s\rContent-Type: text/plain\r\r"
    b"Body " + WORD + b" end\r"
)


def test_a_message_that_is_cr_throughout_is_written_and_its_body_left_alone() -> None:
    """A message with a lone CR for every line end. What reads it how (the sources are quoted in
    ``content.headerblocks``): the standard library's parser reads its lines (CR, LF and CRLF all
    end a line: ``BufferedSubFile``), so it has a header block of four fields and a body;
    Postfix reads one line of it (``smtp_get_noexcept`` ends a line at an LF, and
    ``cleanup_replace_stray_cr_lf``, on by default, turns each stray CR into a space), dkimpy
    reads one line of it (``rfc822_parse`` splits at ``\\r?\\n``), and RFC 5322 has a bare CR in
    the obsolete text only (``obs-unstruct``), never as a line end. The rule is the one for every
    lone CR in a header block: write the parser's reading, the line ends CRLF. The body is no
    header block: its bytes, its CRs, and the words in it, are as they came. And what finds the end
    of the block (``defang_headers`` read none in this message, so it read the message as one
    block and rewrote the words of the body) reads the one the parser reads."""
    from pyexchangeserver.content.mime import (
        defang_headers,
        header_section,
        parse_message,
        straighten_headers,
    )

    got = straighten_headers(CR_MESSAGE)
    assert got == (
        b"From: a@example.com\r\nTo: b@example.com\r\nSubject: s\r\n"
        b"Content-Type: text/plain\r\n\r\nBody " + WORD + b" end\r"
    )
    assert problems_in(CR_MESSAGE) != [] and problems_in(got) == []
    assert straighten_headers(got) is got
    # what reads the block by its blank line finds the block the parser reads
    assert header_section(got) == got.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
    # nothing rewrites a byte of the body, written or not
    assert defang_headers(CR_MESSAGE) is CR_MESSAGE and defang_headers(got) is got
    assert parse_message(CR_MESSAGE).body_text == "Body " + WORD.decode() + " end\r"
    assert parse_message(got).body_text == parse_message(CR_MESSAGE).body_text


def test_a_message_that_is_cr_throughout_and_has_a_shape_is_written_all_the_same() -> None:
    """The shapes of the other tests, in a message with a lone CR for a line end throughout."""
    from pyexchangeserver.content.mime import straighten_headers

    spaced = b"From: a@b\rBcc : c@d\r\rbody\r"
    assert straighten_headers(spaced) == b"From: a@b\r\nBcc: c@d\r\n\r\nbody\r"
    stray = b"From: a@b\rjunk\rTo: c@d\r\rbody\r"
    assert straighten_headers(stray) == b"From: a@b\r\n\r\njunk\rTo: c@d\r\rbody\r"
    orphan = b" a\rFrom: a@b\r\rbody\r"
    assert straighten_headers(orphan) == b"From: a@b\r\n\r\nbody\r"
    # (a blank line that is a lone CR ends as the line before it does)
    mixed = b"From: a@b\nTo: c@d\n\rbody\n"
    assert straighten_headers(mixed) == b"From: a@b\nTo: c@d\n\nbody\n"


@pytest.mark.parametrize("level", LEVELS)
def test_a_message_that_is_cr_throughout_is_written_at_every_level(level: str) -> None:
    """Every header block of a message with a lone CR for every line end is written: the only change
    is the line ends of the blocks (an LF after the CR), so the bodies, the boundary lines and the
    words in the bodies are the bytes that came."""
    from pyexchangeserver.content.mime import defang_headers, straighten_headers

    raw = build(level, base_for(level), b"\r", words=True)
    got = straighten_headers(raw)
    assert got != raw and got.replace(b"\r\n", b"\r") == raw
    assert problems_in(raw) != [] and problems_in(got) == []
    assert straighten_headers(got) is got
    assert got.count(WORD) == raw.count(WORD) >= 1
    assert defang_headers(raw) is raw and defang_headers(got) is got
    assert what_the_parser_reads(got) == what_the_parser_reads(raw)


#: Messages whose first header block ends in each of the ways it can (the blank line in each of its
#: spellings, a line that is no header line, the end of the message): what ``head_end`` answers is
#: where the parser puts the end.
BLOCK_ENDS = {
    "a CRLF blank line": b"A: 1\r\nB: 2\r\n\r\nbody\r\n",
    "an LF blank line": b"A: 1\nB: 2\n\nbody\n",
    "a CR blank line": b"A: 1\rB: 2\r\rbody\r",
    "a CRLF blank line after an LF line": b"A: 1\nB: 2\n\r\nbody\r\n",
    "an LF blank line after a CRLF line": b"A: 1\r\nB: 2\r\n\nbody\n",
    "a CR blank line after an LF line": b"A: 1\nB: 2\n\rbody\n",
    "no blank line": b"A: 1\r\nB: 2\r\n",
    "no line end at the end": b"A: 1\r\nB: 2",
    "a blank line first": b"\r\nA: 1\r\n\r\nbody\r\n",
    "a line that is no header line": b"A: 1\r\njunk\r\nB: 2\r\n\r\nbody\r\n",
    "a line of the obsolete syntax": b"A: 1\r\nB : 2\r\n\r\nbody\r\n",
    "a line that begins with a colon": b"A: 1\r\n: 2\r\n\r\nbody\r\n",
    "an mbox line first": b"From x@y Mon Jan  1\r\nA: 1\r\n\r\nbody\r\n",
    "a continuation of a field": b"A: 1\r\n  more\r\nB: 2\r\n\r\nbody\r\n",
    "a line of white space only": b"A: 1\r\n \r\nB: 2\r\n\r\nbody\r\n",
    "nothing": b"",
}


@pytest.mark.parametrize("name", BLOCK_ENDS)
def test_the_end_of_a_block_for_the_readers_of_a_stored_message_is_where_the_parser_ends_it(
    name: str,
) -> None:
    """``head_end``, which ``defang_headers`` and the decoding of a block read, is the end of the
    first block for the parser."""
    from pyexchangeserver.content.headerblocks import head_end

    raw = BLOCK_ENDS[name]
    assert head_end(raw) == parsers_first_block_end(raw), name


@pytest.mark.parametrize("name", BLOCK_ENDS)
def test_defang_headers_rewrites_the_words_of_the_block_the_parser_reads_and_no_others(
    name: str,
) -> None:
    """A word in the first field and a word as the last line of the message: the first is in the
    block when the parser says it is, and then only it is rewritten, and every byte after the block
    is as it came (the old reading ended the block at the first ``CRLF CRLF`` or ``LF LF``: none in
    a message with CR line ends, a line later than the parser's where a line ends the block that is
    no header line)."""
    from pyexchangeserver.content.headerblocks import head_end
    from pyexchangeserver.content.mime import defang_headers

    marked = BLOCK_ENDS[name].replace(b"A: 1", b"A: " + WORD, 1) + b"\r\nX: " + WORD
    end = head_end(marked)
    got = defang_headers(marked)
    assert got.endswith(marked[end:]), name
    assert WORD not in got[: len(got) - len(marked) + end], name
    assert (got != marked) == (WORD in marked[:end]), name


def test_a_from_line_that_ends_a_block_is_the_first_line_of_the_body_to_the_parser() -> None:
    """``From x`` as the last line of the block: the parser pushes it back, and it is the body's."""
    from pyexchangeserver.content.headerblocks import head_end
    from pyexchangeserver.content.mime import defang_headers

    raw = b"A: 1\r\nFrom x@y " + WORD + b"\r\n\r\nbody\r\n"
    assert head_end(raw) == len(b"A: 1\r\n")
    assert defang_headers(raw) is raw, (
        "the word is in the body, which the parser starts at that line"
    )
    first = b"From x@y\r\nA: " + WORD + b"\r\n\r\nbody\r\n"
    assert head_end(first) == len(first) - len(b"\r\nbody\r\n")
    assert defang_headers(first) is not first


# --------------------------------------------------------------------------- #
# The structure: the parts of a multipart, an embedded message, as the parser reads them
# --------------------------------------------------------------------------- #


def lines(*items: bytes, eol: bytes = CRLF) -> bytes:
    return b"".join(item + eol for item in items)


TOP = [b"From: Alice <alice@example.com>", b"To: Bob <bob@example.com>", b"MIME-Version: 1.0"]


def attachments_of(raw: bytes) -> list[str]:
    return [attachment.name for attachment in parse_message(raw).attachments]


def test_a_container_behind_an_obsolete_content_type_is_walked_for_its_own_blocks() -> None:
    """The fault of the item. ``Content-Type : multipart/mixed`` in a part: the parser ends the
    part's block there, reads a text part, and the structure behind it (any number of parts, an
    attachment, a TNEF) is text to the server and a multipart to every client. A part's
    ``Content-Type`` is read after the block is written."""
    from pyexchangeserver.content.headerguard import MimePartsLimitError
    from pyexchangeserver.content.mime import straighten_headers

    raw = lines(
        *TOP,
        b'Content-Type: multipart/mixed; boundary="OUT"',
        b"",
        b"--OUT",
        b"Content-Type : multipart/mixed; boundary=IN",
        b"",
        b"--IN",
        b"Content-Type : application/octet-stream; name=a.exe",
        b"Content-Disposition\t: attachment; filename=a.exe",
        b"Content-Transfer-Encoding: base64",
        b"",
        b"TVqQAAMAAAAEAAAA",
        b"--IN--",
        b"--OUT--",
    )
    got = straighten_headers(raw)
    wanted = raw.replace(b"Content-Type : ", b"Content-Type: ").replace(
        b"Disposition\t:", b"Disposition:"
    )
    assert got == wanted and got.count(b"\r\n") == raw.count(b"\r\n")
    # what the readers of the server made of it: no attachment where every client reads one ...
    assert attachments_of(raw) == [] and attachments_of(got) == ["a.exe"]
    # ... and a structure of two entities where there are three (a limit of two let it in)
    assert len(blocks_read_by_the_parser(raw)) == 2 and len(blocks_read_by_the_parser(got)) == 3
    HeaderLimits(max_parts=2).check(raw)
    with pytest.raises(MimePartsLimitError):
        HeaderLimits(max_parts=2).check(got)
    assert problems_in(got) == []


def test_a_winmail_dat_behind_an_obsolete_part_header_is_a_tnef_part_to_the_predicate() -> None:
    """The TNEF predicate (``is_tnef_entity``) is asked of the tree of the message as
    it is read: a ``Content-Type : application/ms-tnef`` part was a text part there, and not
    unwrapped."""
    from pyexchangeserver.content.mime import read_tree, straighten_headers

    raw = lines(
        *TOP,
        b'Content-Type: multipart/mixed; boundary="OUT"',
        b"",
        b"--OUT",
        b"Content-Type : application/ms-tnef; name=winmail.dat",
        b"Content-Transfer-Encoding: base64",
        b"",
        b"eJQ=",
        b"--OUT--",
    )
    assert [a.content_type for a in read_tree(raw).parsed.attachments] == []
    got = straighten_headers(raw)
    assert [a.content_type for a in read_tree(got).parsed.attachments] == ["application/ms-tnef"]


@dataclass(frozen=True)
class Structure:
    """A message whose last part has ``X-Late : 1`` in the obsolete syntax, behind a structure the
    walk has to read as the parser reads it to get there; and the same message with it written."""

    name: str
    raw: bytes
    #: other bytes that read like the shape and must stay (a preamble, an epilogue, a text)
    stays: tuple[bytes, ...] = ()
    #: other writes the structure needs (CRLF spelling): the blank line before a stray line
    writes: tuple[tuple[bytes, bytes], ...] = ()

    def __str__(self) -> str:
        return self.name


def _multi(boundary_line: bytes, *parts: list[bytes], close: bytes | None = None) -> bytes:
    """``parts`` (each: header lines, a blank line, body lines) behind ``boundary_line``."""
    boundary = boundary_line.strip()
    out = b""
    for part in parts:
        out += lines(boundary_line, *part)
    return out + (lines(close) if close is not None else lines(boundary + b"--"))


_LATE = [b"X-Late : 1", b"", b"the last part"]
_TEXT = [b"Content-Type: text/plain", b"", b"the text"]
STRUCTURES = [
    Structure(
        "white space after the boundary lines",
        lines(*TOP, b'Content-Type: multipart/mixed; boundary="B"', b"")
        + lines(b"--B \t", *_TEXT, b"--B  ", *_LATE, b"--B-- \t"),
    ),
    Structure(
        "a double boundary line",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(b"--B", b"--B", *_TEXT, b"--B", b"--B", *_LATE, b"--B--"),
    ),
    Structure(
        "a preamble and an epilogue that read like the shape",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(b"X-Pre : 1", b"--B", *_TEXT, b"--B", *_LATE, b"--B--", b"X-Epi : 1"),
        stays=(b"X-Pre : 1", b"X-Epi : 1"),
    ),
    Structure(
        "the closing boundary with no line end",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(b"--B", *_TEXT, b"--B", *_LATE)
        + b"--B--",
    ),
    Structure(
        "a boundary with characters that need quotes",
        lines(*TOP, b'Content-Type: multipart/mixed; boundary="a:b =c"', b"")
        + lines(b"--a:b =c", *_TEXT, b"--a:b =c", *_LATE, b"--a:b =c--"),
    ),
    Structure(
        "the type folded, the boundary on the next line, the type in capitals",
        lines(*TOP, b"CONTENT-TYPE: MULTIPART/Mixed;", b'\tboundary="B"', b"")
        + lines(b"--B", *_TEXT, b"--B", *_LATE, b"--B--"),
    ),
    Structure(
        "lines of a text that begin like the boundary and are not its lines",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(
            b"--B",
            b"Content-Type: text/plain",
            b"",
            b"--Bx",
            b"--B x",
            b"-- B",
            b"X-In-Text : 1",
            b"--B",
            *_LATE,
            b"--B--",
        ),
        stays=(b"X-In-Text : 1",),
    ),
    Structure(
        "an inner boundary that begins with the outer's",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(
            b"--B",
            b"Content-Type: multipart/mixed; boundary=B1",
            b"",
            b"--B1",
            *_TEXT,
            b"--B1--",
            b"--B",
            *_LATE,
            b"--B--",
        ),
    ),
    Structure(
        "an outer boundary ends the part inside it, whatever the inner boundary is",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(
            b"--B",
            b"Content-Type: multipart/mixed; boundary=B",
            b"",
            b"--B",
            *_LATE,
            b"--B--",
        ),
    ),
    Structure(
        "a part whose block is cut by the next boundary line",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(b"--B", b"X-Cut : 1", b"--B", *_LATE, b"--B--"),
    ),
    Structure(
        "a part with no header block, only text",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(b"--B", b"just text", b"X-In-Text : 1", b"", b"--B", *_LATE, b"--B--"),
        stays=(b"X-In-Text : 1",),
        # (the parser reads "just text" as the line that ends the part's block: a blank line first)
        writes=((b"--B\r\njust text", b"--B\r\n\r\njust text"),),
    ),
    Structure(
        "a digest: its parts are messages",
        lines(*TOP, b"Content-Type: multipart/digest; boundary=D", b"")
        + lines(
            b"--D", b"", b"Subject : an embedded message", b"X-Late : 1", b"", b"the text", b"--D--"
        ),
    ),
    Structure(
        "an embedded message and the parts of it",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(
            b"--B",
            b"Content-Type: message/rfc822",
            b"",
            b"Subject : embedded",
            b"Content-Type : multipart/mixed; boundary=I",
            b"",
            b"--I",
            *_LATE,
            b"--I--",
            b"--B--",
        ),
    ),
    Structure(
        "the message is a message",
        lines(*TOP[:2], b"Content-Type: message/rfc822", b"")
        + lines(b"Subject : embedded", b"Content-Type : multipart/mixed; boundary=I", b"")
        + lines(b"--I", *_LATE, b"--I--"),
    ),
    Structure(
        "behind a delivery status, which is left as it is",
        lines(*TOP, b"Content-Type: multipart/report; boundary=R", b"")
        + lines(
            b"--R",
            b"Content-Type: message/delivery-status",
            b"",
            b"Reporting-MTA: dns; mx.example",
            b"",
            b"Final-Recipient: rfc822; a@example.com",
            b"Action : failed",
            b"",
            b"--R",
            *_LATE,
            b"--R--",
        ),
        stays=(b"Action : failed",),
    ),
    Structure(
        "behind an embedded message whose transfer encoding is not plain, which is left as it is",
        lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"")
        + lines(
            b"--B",
            b"Content-Type: message/rfc822",
            b"Content-Transfer-Encoding: base64",
            b"",
            b"junk that is no header line",
            b"Subject : not a header",
            b"",
            b"--B",
            *_LATE,
            b"--B--",
        ),
        stays=(b"Subject : not a header",),
    ),
]


@pytest.mark.parametrize("eol", [CRLF, b"\n"], ids=["CRLF", "LF"])
@pytest.mark.parametrize("structure", STRUCTURES, ids=str)
def test_the_structure_is_read_as_the_parser_reads_it(structure: Structure, eol: bytes) -> None:
    """The last part of each message has a field in the obsolete syntax, behind the structure: it is
    reached through the boundaries, the nesting, the embedded messages and the preamble and the
    epilogue as the standard library reaches it, written, and nothing that merely reads like it
    (a text, an epilogue, a delivery status) is."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = structure.raw if eol == CRLF else structure.raw.replace(b"\r\n", b"\n")
    got = straighten_headers(raw)
    # the lines in the obsolete syntax are written, but those that only read like the shape
    pieces = []
    for line in raw.splitlines(keepends=True):
        content = line.rstrip(b"\r\n")
        if content in structure.stays:
            pieces.append(line)
        else:
            pieces.append(re.sub(rb"^(" + _FIELD_NAME + rb"+)[ \t]+:", rb"\1:", line))
    assert b"".join(pieces) != raw, "the case has a field in the obsolete syntax"
    wanted = b"".join(pieces)
    for old, new in structure.writes:
        wanted = (
            wanted.replace(old, new)
            if eol == CRLF
            else wanted.replace(old.replace(b"\r\n", b"\n"), new.replace(b"\r\n", b"\n"))
        )
    assert got == wanted
    # the field behind the structure is a field the parser reads now, and the blocks it reads are
    # the blocks a strict reader reads
    assert any("x-late" in block.entity for block in blocks_read_by_the_parser(got))
    assert not any("x-late" in block.entity for block in blocks_read_by_the_parser(raw))
    assert problems_in(got) == []
    assert straighten_headers(got) is got


def test_a_multipart_the_reader_reads_as_text_is_text_and_nothing_inside_it_is_written() -> None:
    """The parser reads all of it as text when the type names no boundary, or one it cannot read
    (an unquoted boundary with a colon), or when the type itself is one it does not read as a
    multipart (a comment before it: the reader takes the comment for part of the type): nothing
    inside it is a header block, and nothing inside it is written. (That a client reads such a type
    otherwise, and sees parts and attachments the reader never lists, is a difference of the
    reading of a ``Content-Type`` and not of a header block: it is left, a known limitation.)"""
    from pyexchangeserver.content.mime import straighten_headers

    inside = lines(b"--a:b", b"Content-Type : text/plain", b"", b"the text", b"--a:b--")
    for head in (
        b"Content-Type: multipart/mixed",
        b"Content-Type: multipart/mixed; boundary=a:b",
        b"Content-Type: (a comment) multipart/mixed; boundary=a:b",
    ):
        raw = lines(*TOP, head, b"") + inside
        assert parse_bytes(raw, DEFAULT_POLICY).is_multipart() is False, head
        assert straighten_headers(raw) is raw, head


def test_a_text_part_full_of_lines_that_look_like_headers_is_not_read() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    text = [b"Subject : x", b"From a@b", b": nothing", b" lone fold", b"Bcc : y", b"", b"junk"]
    raw = lines(
        *TOP,
        b"Content-Type: multipart/mixed; boundary=B",
        b"",
        b"--B",
        b"Content-Type: text/plain",
        b"",
        *text,
        b"--B--",
    )
    assert straighten_headers(raw) is raw
    plain = lines(*TOP, b"Content-Type: text/plain", b"", *text)
    assert straighten_headers(plain) is plain


def test_the_entities_the_reader_reads_are_the_ones_that_are_written() -> None:
    """The reader reads no more entities than the limit (``HeaderLimits.max_parts``, 500 by
    default): the walk stops where it stops, and a message beyond it is refused by the limit."""
    from pyexchangeserver.content.mime import straighten_headers

    parts = b"".join(lines(b"--B", f"X-N{n} : {n}".encode(), b"", b"text") for n in range(5))
    raw = lines(*TOP, b"Content-Type: multipart/mixed; boundary=B", b"") + parts + lines(b"--B--")
    got = straighten_headers(raw, HeaderLimits(max_parts=3))
    # the message and its first two parts are entities 1 to 3; the rest the reader reads no further
    assert b"X-N0: 0" in got and b"X-N1: 1" in got and b"X-N2 : 2" in got
    assert got.count(b" : ") == 3
    assert straighten_headers(raw).count(b" : ") == 0


def test_a_block_longer_than_the_limit_is_left_and_the_blocks_before_it_are_written() -> None:
    """``max_bytes`` bounds a block (and this item's read of it): the limits refuse a block beyond
    it. A message with such a block keeps its bytes from there on; what was written before it is
    written."""
    from pyexchangeserver.content.mime import straighten_headers

    big = [f"X-Filler-{n}: {'y' * 60}".encode() for n in range(400)]
    raw = lines(
        b"From : a@b",
        b"Content-Type: multipart/mixed; boundary=B",
        b"",
        b"--B",
        *big,
        b"X-After : 1",
        b"",
        b"text",
        b"--B--",
    )
    got = straighten_headers(raw, HeaderLimits(max_bytes=1000))
    assert got.startswith(b"From: a@b\r\n") and b"X-After : 1" in got
    assert straighten_headers(raw, HeaderLimits(max_bytes=64 * 1024)).count(b" : ") == 0


# --------------------------------------------------------------------------- #
# A property over random structures, with the shapes at random levels
# --------------------------------------------------------------------------- #

_JUNK = [
    b"junk text without a colon",
    "Näme: 8-bit".encode(),
    b"na\x01me: control",
    b"nul\x00: byte",
    b"a b: space in the name",
    b"Fro",
    b"--",
    b"----",
    b"Content-Type",
    b"From",
]
_NAMES = ["X-One", "X-Two", "Subject", "Date", "Message-ID", "Content-ID", "Keywords"]
_BOUNDARIES = [b"B", b"BB", b"B1", b"----=_Part_1", b"a:b", b"x-1", b"outer", b"outer2", b"in ner"]
ALL_SHAPES = frozenset(
    {"obsolete", "stray", "empty_name", "misplaced_from", "orphan", "ws_only", "lone_cr"}
)


@dataclass(frozen=True)
class Mix:
    """What a random message is made of."""

    shapes: frozenset[str] = ALL_SHAPES
    #: the chance that a block has shapes
    rate: float = 0.35
    eol: bytes = CRLF
    depth: int = 4
    parts: int = 4
    #: write the fields in the obsolete syntax (a twin with the same structure has none)
    obsolete: bool = True
    #: shapes of the structure itself that make a line the generator meant for a header block text
    #: instead (a part with no blank line, a boundary used at two levels)
    quirks: bool = True


class RandomMessage:
    """A tree of entities (a text, an attachment, a multipart of any of the kinds, an embedded
    message, a delivery status) written out with shapes at random levels. The draws do not depend
    on ``Mix.obsolete``, so the same seed makes a message and its twin without the obsolete
    syntax."""

    def __init__(self, seed: int, mix: Mix) -> None:
        self.rng = random.Random(seed)
        self.mix = mix
        self.entities = 0

    # -- header blocks

    def fields(self, extra: list[bytes]) -> list[bytes]:
        rng = self.rng
        found = []
        for _ in range(rng.randrange(4)):
            line = f"{rng.choice(_NAMES)}: value {rng.randrange(100)}".encode()
            if (
                rng.random() < 0.2
            ):  # a field and its fold are one unit (`join` puts the line end in)
                line += b"@@EOL@@ folded continuation"
            found.append(line)
        for line in extra:
            found.insert(rng.randrange(len(found) + 1), line)
        return found

    def shape(self, block: list[bytes]) -> list[bytes]:
        rng = self.rng
        if rng.random() >= self.mix.rate:
            return block
        block = list(block)
        picks: list[tuple[float, bytes]] = []
        for _ in range(rng.randrange(1, 3)):
            kind = rng.choice(sorted(self.mix.shapes))
            at = rng.randrange(len(block) + 1)
            white = rng.choice([b" ", b"\t", b"  ", b" \t "])
            pick = rng.random()
            if kind == "obsolete":
                picks.append((pick, white))  # (written last, on the lines as they stand then)
            elif kind == "stray":
                block.insert(at, rng.choice(_JUNK))
            elif kind == "empty_name":
                block.insert(at, b": nameless")
                if rng.random() < 0.5:
                    block.insert(at + 1, b" and its continuation")
            elif kind == "misplaced_from":
                block.insert(at, b"From someone@example.com Mon Jan  1 00:00:00 2026")
            elif kind == "orphan":
                block.insert(0 if rng.random() < 0.5 else at, b" orphan continuation")
            elif kind == "ws_only":
                block.insert(at, rng.choice([b" ", b"\t", b"   "]))
        # (an mbox line is followed by a field: the parser puts one that ends a block back in the
        # body, and the walk takes it out, so the two readings would differ by that line)
        at = 1
        while at < len(block):
            if block[at].startswith(b"From ") and (
                at + 1 >= len(block) or not re.match(_FIELD_NAME + rb"+:", block[at + 1])
            ):
                block.insert(at + 1, b"X-After: from")
            at += 1
        candidates = [
            i
            for i, line in enumerate(block)
            if b":" in line
            and line[:1] not in b" \t"
            and not line.startswith(b"From ")
            and b" " not in line.partition(b":")[0]
        ]
        chosen: set[int] = set()
        for pick, white in picks:
            if not candidates:
                break
            i = candidates[int(pick * len(candidates))]
            if i not in chosen and self.mix.obsolete:
                name, _, rest = block[i].partition(b":")
                block[i] = name + white + b":" + rest
            chosen.add(i)
        return block

    def join(self, block: list[bytes]) -> bytes:
        out = b""
        for number, line in enumerate(block):
            end = self.mix.eol
            # (not the last line: a lone CR and the LF of an LF blank line are one CRLF, which
            # leaves the block with no blank line and the first line of the body in it)
            if (
                "lone_cr" in self.mix.shapes
                and self.rng.random() < 0.05
                and number < len(block) - 1
            ):
                end = b"\r"
            out += line.replace(b"@@EOL@@", end) + end
        return out

    # -- bodies

    def text(self, boundaries: list[bytes]) -> bytes:
        rng = self.rng
        out = b""
        for number in range(rng.randrange(6)):
            roll = rng.random() if number else 1.0  # (the first line is plain: it may be the first
            # line of an embedded message, where a line that looks like a field is one)
            if roll < 0.08 and boundaries:  # a near miss of a boundary line
                line = b"--" + rng.choice(boundaries) + rng.choice([b"x", b" y", b"--x", b" --"])
            elif roll < 0.14:
                line = b"--"
            elif roll < 0.2:
                line = b"Header-Looking: " + str(rng.randrange(9)).encode()
            elif roll < 0.25:
                line = b"From someone@example.com"
            elif roll < 0.28:
                line = b"Obsolete-Looking : " + str(rng.randrange(9)).encode()
            else:
                line = b"text line " + str(rng.randrange(1000)).encode()
            out += line + self.mix.eol
        return out

    def boundary(self, outer: list[bytes]) -> bytes:
        rng = self.rng
        if outer and rng.random() < 0.15 and self.mix.quirks:
            return rng.choice(outer)  # the same boundary at two levels
        choice = rng.choice(_BOUNDARIES)
        if not self.mix.quirks and choice in outer:
            choice = next(b for b in _BOUNDARIES if b not in outer)
        return choice

    def container(self, kind: bytes, boundary: bytes) -> list[bytes]:
        """A multipart's ``Content-Type`` field, in the spellings that are met."""
        rng = self.rng
        quoted = any(c in boundary for c in b": =") or rng.random() < 0.4
        value = b'"' + boundary + b'"' if quoted else boundary
        name = rng.choice([b"Content-Type", b"Content-Type", b"CONTENT-TYPE", b"content-type"])
        kind = rng.choice([kind, kind.upper()])
        if rng.random() < 0.25:  # folded (one unit: the line end is put in by `join`)
            return [name + b": multipart/" + kind + b";@@EOL@@\tboundary=" + value]
        if rng.random() < 0.1 and self.mix.quirks:
            # (a type the reader reads as text: the parts it holds are text to it, and stay text)
            return [
                name + b":  (a comment) multipart/" + kind + b" ; boundary=" + value + b" ; x=y"
            ]
        return [name + b": multipart/" + kind + b"; boundary=" + value]

    # -- entities

    def entity(self, depth: int, outer: list[bytes], *, default: str = "text/plain") -> bytes:
        """The header block, blank line and body of one entity (a part or an embedded message)."""
        rng = self.rng
        eol = self.mix.eol
        self.entities += 1
        kinds = ["leaf", "leaf", "attachment"]
        if depth < self.mix.depth:
            kinds += ["mixed", "alternative", "digest", "message", "nobound", "dsn", "message64"]
        kind = rng.choice(kinds)
        if default == "message/rfc822" and rng.random() < 0.5:
            kind = "digest-child"
        extra: list[bytes] = []
        body = b""
        if kind == "leaf":
            extra = [TEXT_PART] if rng.random() < 0.6 else []
            body = self.text(outer)
        elif kind == "attachment":
            extra = [
                b'Content-Type: application/octet-stream; name="x.bin"',
                b'Content-Disposition: attachment; filename="x.bin"',
                b"Content-Transfer-Encoding: base64",
            ]
            body = b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" + eol
        elif kind == "nobound":
            extra = [b"Content-Type: multipart/mixed"]
            body = self.text(outer)
        elif kind == "dsn":
            extra = [b"Content-Type: message/delivery-status"]
            body = (
                b"Reporting-MTA: dns; mx.example" + eol + eol
                + b"Final-Recipient: rfc822; a@example.com" + eol + b"Action: failed" + eol + eol
                + b"Final-Recipient: rfc822; b@example.com" + eol
            )  # fmt: skip
        elif kind in ("mixed", "alternative", "digest"):
            boundary = self.boundary(outer)
            extra = self.container(kind.encode(), boundary)
            body = self.multipart(depth, outer, boundary, digest=kind == "digest")
        elif kind == "message":
            extra = [b"Content-Type: message/rfc822"]
            if rng.random() < 0.3:
                extra.append(
                    b"Content-Transfer-Encoding: " + rng.choice([b"7bit", b"8bit", b"binary"])
                )
            body = self.entity(depth + 1, outer)
        elif kind == "message64":  # a message/* part the walk leaves as it is
            extra = [b"Content-Type: message/rfc822", b"Content-Transfer-Encoding: base64"]
            body = self.text(outer)
        elif kind == "digest-child":
            body = self.entity(depth + 1, outer)  # no Content-Type: a message by default
        head = self.join(self.shape(self.fields(extra)))
        blank = eol if "lone_cr" not in self.mix.shapes or rng.random() > 0.05 else b"\r"
        if rng.random() < 0.04 and self.mix.quirks:
            # a part with no blank line: its body follows its header lines
            blank = b""
            body = b"plain text first" + eol + body
        return head + blank + body

    def multipart(self, depth: int, outer: list[bytes], boundary: bytes, *, digest: bool) -> bytes:
        rng = self.rng
        eol = self.mix.eol
        inner = [*outer, boundary]
        out = b"This is a multi-part message." + eol if rng.random() < 0.4 else b""
        for _ in range(rng.randrange(self.mix.parts + 1)):
            out += b"--" + boundary + rng.choice([b"", b"", b" ", b"\t"]) + eol
            if rng.random() < 0.05:
                out += b"--" + boundary + eol  # a double boundary line
            if self.entities > 60:
                out += eol
                continue
            if (
                rng.random() < 0.05 and self.mix.quirks
            ):  # a part of text only, right after the boundary
                out += b"plain text first" + eol + self.text(inner)
            else:
                out += self.entity(
                    depth + 1, inner, default="message/rfc822" if digest else "text/plain"
                )
            out += eol  # (the line end before a boundary belongs to the boundary)
        if rng.random() < 0.9:
            out += b"--" + boundary + b"--" + (eol if rng.random() < 0.9 else b"")
            if rng.random() < 0.3:
                out += b"epilogue" + eol
        return out

    def message(self) -> bytes:
        rng = self.rng
        eol = self.mix.eol
        self.entities += 1
        kind = rng.choice(["mixed", "alternative", "leaf", "message", "mixed", "digest", "mixed"])
        extra = [b"From: a@example.com", b"To: b@example.com"]
        body = b""
        if kind == "leaf":
            body = self.text([])
        elif kind == "message":
            extra.append(b"Content-Type: message/rfc822")
            body = self.entity(1, [])
        else:
            boundary = self.boundary([])
            extra += self.container(kind.encode(), boundary)
            body = self.multipart(0, [], boundary, digest=kind == "digest")
        return self.join(self.shape(self.fields(extra))) + eol + body


def random_message(seed: int, **mix: Any) -> bytes:
    return RandomMessage(seed, Mix(**mix)).message()


def _drop_envelope_line(text: Any) -> Any:
    """``text`` without its first line if that is an mbox line (the parser puts one that ends a
    header block back in the body; the walk takes it out)."""
    if isinstance(text, str) and text.startswith("From "):
        return text.split("\n", 1)[1] if "\n" in text else ""
    return text


def what_the_parser_reads(raw: bytes) -> list[tuple[Any, ...]]:
    """:func:`reading_of`, less an envelope line that the parser takes for a body's first line."""
    return [
        (kind, fields, _drop_envelope_line(payload), _drop_envelope_line(preamble), epilogue)
        for kind, fields, payload, preamble, epilogue in reading_of(raw)
    ]


#: The mixes the properties run over, with the seed each starts from.
MIXES = {
    "CRLF": {},
    "LF": {"eol": b"\n"},
    "many shapes": {"rate": 0.8},
    "deep": {"depth": 8, "parts": 3, "rate": 0.6},
    "many shapes, LF": {"rate": 0.9, "eol": b"\n"},
    "CR throughout": {"eol": b"\r", "rate": 0.6},
}
SEEDS = 250
SHAPE_NAMES = (
    "obsolete_syntax",
    "stray_line",
    "empty_name",
    "envelope_line",
    "misplaced_from",
    "orphan_continuation",
    "blank_whitespace_line",
)


@pytest.mark.parametrize(("base", "mix"), list(enumerate(MIXES.values())), ids=list(MIXES))
def test_after_the_door_every_block_the_parser_reads_is_the_one_a_strict_reader_reads(
    base: int, mix: dict[str, Any]
) -> None:
    """Over random structures with the shapes at random levels: every header block that the
    standard library's parser reads in the written message (an oracle of its own: the parser with
    its input instrumented) is read by a strict RFC 5322 reader as the parser reads it; the message
    that had none of the shapes is the same object, and the one that had is not; writing it again
    changes nothing."""
    from pyexchangeserver.content.mime import header_shapes, straighten_headers

    changed = unchanged = 0
    shapes_seen: Counter[str] = Counter()
    for seed in range(base * 10_000, base * 10_000 + SEEDS):
        raw = random_message(seed, **mix)
        got = straighten_headers(raw)
        assert problems_in(got) == [], (seed, raw)
        assert straighten_headers(got) is got, (seed, raw)
        assert (got is raw) == (problems_in(raw) == []), (seed, raw)
        if got is raw:
            unchanged += 1
        else:
            changed += 1
            shapes_seen.update(header_shapes(raw))
    # (a message that is CR throughout has a lone CR in every block: every one is written)
    assert changed > SEEDS // 4 and (unchanged > 0 or mix.get("eol") == b"\r"), (changed, unchanged)
    if mix.get("rate", 0.35) >= 0.8:
        # the generator reaches every shape, at the message itself and below it
        wanted = {f"{level}.{shape}" for level in ("top", "nested") for shape in SHAPE_NAMES}
        assert wanted <= set(shapes_seen), sorted(wanted - set(shapes_seen))


@pytest.mark.parametrize(("base", "mix"), list(enumerate(MIXES.values())), ids=list(MIXES))
def test_the_end_of_the_first_block_for_the_readers_of_a_stored_message_is_the_parsers(
    base: int, mix: dict[str, Any]
) -> None:
    """Over random structures, in every spelling of a line end and with every shape: ``head_end`` of
    the message as it came is where the parser ends its first block; and in the message written the
    readers that look for the blank line (``header_section``) find the end of the same block."""
    from pyexchangeserver.content.headerblocks import head_end
    from pyexchangeserver.content.mime import header_section, straighten_headers

    for seed in range(base * 10_000, base * 10_000 + SEEDS):
        raw = random_message(seed, **mix)
        assert head_end(raw) == parsers_first_block_end(raw), (seed, raw)
        got = straighten_headers(raw)
        end = head_end(got)
        assert end == parsers_first_block_end(got), (seed, raw)
        if 0 < end < len(got):
            cut = header_section(got)
            block = got[:end].rstrip(b"\r\n")
            assert cut.startswith(block), (seed, raw)
            if got[:end].endswith(b"\r\n") == got[end:].startswith(b"\r\n"):
                # (one style of line end at the blank line: CRLF CRLF, or LF LF)
                assert cut == block + b"\r\n\r\n", (seed, raw)


@pytest.mark.parametrize(
    ("base", "mix"),
    [
        (base, MIXES[name])
        for base, name in enumerate(("CRLF", "LF", "many shapes", "CR throughout"))
    ],
    ids=("CRLF", "LF", "many shapes", "CR throughout"),
)
def test_what_the_parser_read_is_what_it_reads_after_the_writing(
    base: int, mix: dict[str, Any]
) -> None:
    """Nothing the parser read is lost: for a message with none of the obsolete syntax (whose lines
    were not fields to the parser, and are now), the parser's reading of the written message is its
    reading of the message, entity by entity: the same types, the same fields (white space
    collapsed), the same bodies, preambles and epilogues."""
    from pyexchangeserver.content.mime import straighten_headers

    for seed in range(1_000_000 + base * 10_000, 1_000_000 + base * 10_000 + SEEDS):
        raw = random_message(seed, obsolete=False, **mix)
        got = straighten_headers(raw)
        assert what_the_parser_reads(got) == what_the_parser_reads(raw), (seed, raw)


@pytest.mark.parametrize("eol", [CRLF, b"\n", b"\r"], ids=["CRLF", "LF", "CR"])
def test_a_field_in_the_obsolete_syntax_is_the_message_its_twin_is(eol: bytes) -> None:
    """At any level: a message with fields in the obsolete syntax is written as the same message
    with them in the current one. (The twin's structure is the message's: a part's ``Content-Type``
    is read after it is written, or the parts behind ``Content-Type : multipart/mixed`` would not
    be reached.) Structures that make a line meant for a header block into text are left out."""
    from pyexchangeserver.content.mime import straighten_headers

    mix = {"shapes": frozenset({"obsolete"}), "quirks": False, "rate": 0.8, "eol": eol}
    differing = 0
    for seed in range(2_000_000, 2_000_000 + SEEDS):
        raw = random_message(seed, **mix)
        twin = random_message(seed, obsolete=False, **mix)
        differing += raw != twin
        assert straighten_headers(raw) == straighten_headers(twin), (seed, raw)
    assert differing > SEEDS // 2


def test_the_generator_makes_messages_of_every_kind() -> None:
    """The property tests above are as good as the messages: structures with nesting, embedded
    messages, digests, delivery statuses and the parts the walk leaves as they are, at depth."""
    kinds: Counter[str] = Counter()
    deepest = 0
    for seed in range(300):
        for block in blocks_read_by_the_parser(random_message(seed, rate=0.3), everything=True):
            kinds[" ".join(block.entity.get_content_type().split()).split(" ")[0]] += 1
            deepest = max(deepest, block.depth)
    assert {
        "text/plain",
        "multipart/mixed",
        "multipart/alternative",
        "multipart/digest",
        "message/rfc822",
        "message/delivery-status",
        "application/octet-stream",
    } <= set(kinds), sorted(kinds)
    assert deepest >= 4


# --------------------------------------------------------------------------- #
# The doors
# --------------------------------------------------------------------------- #

SENDER_BLOCK = [
    b"From: Alice <alice@example.com>",
    b"To: Bob <bob@example.com>",
    b"Cc: Carol <carol@remote.example>",
    b"Subject: Hello",
    b"Date: Mon, 26 Oct 2026 10:00:00 +0000",
    b"Message-ID: <client-1@example.com>",
    b"MIME-Version: 1.0",
]
FILE_PART = [
    b"Content-Type : application/octet-stream; name=a.bin",
    b"Content-Disposition\t: attachment; filename=a.bin",
    b"Content-Transfer-Encoding: base64",
    b"",
    b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
]


def door_message(*parts: list[bytes], top: list[bytes] | None = None) -> bytes:
    """A message from Alice to Bob and Carol with ``parts`` (each: header lines, a blank line, body
    lines), whose own block is ``top`` (the fields of a send, then its Content-Type)."""
    block = top or [*SENDER_BLOCK, b'Content-Type: multipart/mixed; boundary="B"']
    out = lines(*block, b"")
    for part in parts:
        out += lines(b"--B", *part)
    return out + lines(b"--B--")


def twin_of(raw: bytes) -> bytes:
    """``raw`` with the lines in the obsolete syntax written in the current one: what the rule
    makes of a message whose only shape is that (the twins of the other shapes are given)."""
    return re.sub(rb"(?m)^(" + _FIELD_NAME + rb"+)[ \t]+:", rb"\1:", raw)


@dataclass(frozen=True)
class DoorCase:
    """A message that a client sends and the same message written as the rule writes it."""

    id: str
    raw: bytes
    twin: bytes
    #: the files every copy of the message lists
    files: tuple[str, ...] = ()
    #: the answer of the door, when it is not an acceptance
    refused: bool = False

    def __str__(self) -> str:
        return self.id


def _many_parts(count: int) -> list[bytes]:
    return [
        line
        for n in range(count)
        for line in (b"--I", b"Content-Type: text/plain", b"", b"part %d" % n)
    ]


_HIDDEN = [b"Content-Type : multipart/mixed; boundary=I", b""]
DOOR_CASES = [
    DoorCase(
        "a file behind an obsolete part header",
        raw=door_message([TEXT_PART, b"", b"the text"], FILE_PART),
        twin=twin_of(door_message([TEXT_PART, b"", b"the text"], FILE_PART)),
        files=("a.bin",),
    ),
    DoorCase(
        "files in a part behind an obsolete Content-Type",
        raw=door_message(
            [TEXT_PART, b"", b"the text"],
            [
                *_HIDDEN,
                b"--I",
                *FILE_PART,
                b"--I",
                *[line.replace(b"a.bin", b"b.bin") for line in FILE_PART],
                b"--I--",
            ],
        ),
        twin=twin_of(
            door_message(
                [TEXT_PART, b"", b"the text"],
                [
                    *_HIDDEN,
                    b"--I",
                    *FILE_PART,
                    b"--I",
                    *[line.replace(b"a.bin", b"b.bin") for line in FILE_PART],
                    b"--I--",
                ],
            )
        ),
        files=("a.bin", "b.bin"),
    ),
    DoorCase(
        "a stray line in a part header",
        raw=door_message(
            [TEXT_PART, b"X-Junk", b'Content-Disposition: attachment; filename="c.txt"', b"", b"c"]
        ),
        twin=door_message(
            [
                TEXT_PART,
                b"",
                b"X-Junk",
                b'Content-Disposition: attachment; filename="c.txt"',
                b"",
                b"c",
            ]
        ),
    ),
    DoorCase(
        "an mbox line, an empty name, a fold and a line of white space in a part header",
        raw=door_message(
            [
                b"Content-Type: text/plain",
                b"From x@y Mon Jan  1 00:00:00 2026",
                b": nameless",
                b" under it",
                b"   ",
                b"X-A: 1",
                b"",
                b"the text",
            ],
            FILE_PART,
        ),
        twin=door_message(
            [b"Content-Type: text/plain", b"X-A: 1", b"", b"the text"],
            FILE_PART,
        ),
        files=("a.bin",),
    ),
    DoorCase(
        "a stray line at the top hides a second From and a Bcc",
        # (the Date and the Message-ID are above the line: the send has nothing to stamp, which
        # would shut the block there, as the code before the item did when it had to)
        raw=lines(
            *SENDER_BLOCK,
            b"junk",
            b"From: CEO <ceo@bank.example>",
            b"Bcc: Dan <dan@remote.example>",
            b"Content-Type: text/plain",
            b"",
            b"Hello, Bob.",
        ),
        twin=lines(
            *SENDER_BLOCK,
            b"",
            b"junk",
            b"From: CEO <ceo@bank.example>",
            b"Bcc: Dan <dan@remote.example>",
            b"Content-Type: text/plain",
            b"",
            b"Hello, Bob.",
        ),
    ),
    DoorCase(
        "a first line that continues nothing",
        raw=b" orphan\r\n" + lines(*SENDER_BLOCK, b"Content-Type: text/plain", b"", b"Hello, Bob."),
        twin=lines(*SENDER_BLOCK, b"Content-Type: text/plain", b"", b"Hello, Bob."),
    ),
    DoorCase(
        "parts behind an obsolete Content-Type that no limit counted",
        raw=door_message([*_HIDDEN, *_many_parts(520), b"--I--"]),
        twin=twin_of(door_message([*_HIDDEN, *_many_parts(520), b"--I--"])),
        refused=True,
    ),
]


@pytest.mark.parametrize("case", DOOR_CASES, ids=str)
@pytest.mark.parametrize("name", DOORS)
async def test_a_message_with_a_shape_is_sent_as_its_twin_is_at_every_door(
    name: str, case: DoorCase, tmp_path: Path
) -> None:
    """Every door writes the header blocks of a message before it reads it: the answer, the
    recipients, the wire message, Bob's copy and the Sent copy are those of the twin written as the
    rule writes it, the blocks of each are read by a strict reader as the parser reads them, and
    the files of the message are listed in every copy: a file behind ``Content-Disposition :
    attachment`` was a text part to the server, and a parts limit counted what it could see."""
    results = {}
    for label, raw in (("message", case.raw), ("twin", case.twin)):
        async with open_door(name, tmp_path / label) as door:
            answer = await door.send(raw)
            results[label] = (answer, unstamped(seen(door.factory)))
    assert results["message"] == results["twin"]
    answer, got = results["message"]
    if case.refused:
        assert answer != "ok" and not got.wire and not got.bob
        return
    assert answer == "ok", answer
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("Sent", got.sent),
    ):
        if not copy:
            continue
        assert problems_in(copy) == [], label
        if case.files:
            assert set(case.files) <= set(attachments_of(copy)), label


def obsolete_line(line: bytes) -> bytes:
    """``Name: value`` as ``Name : value``."""
    return line.replace(b": ", b" : ", 1)


def matrix_pair(level: str, group: str) -> tuple[bytes, bytes]:
    """A message with the shapes of ``group`` in its block at ``level``, and the same message with
    the block written as the parser reads it."""
    first, second = base_for(level)
    # (a message's own block has its Date and Message-ID above the shapes: the send has nothing to
    # stamp, which would shut the block where a line ends it, as the code before the item did)
    stamps = SENDER_BLOCK[4:6] if level == "top" else []
    if group == "lines the parser skips":
        # an mbox line first and in the middle, the obsolete syntax, a name with no colon and its
        # fold, a fold that is a line of white space
        block = [
            b"From a@b Mon Jan  1 00:00:00 2026",
            obsolete_line(first),
            b": nameless",
            b" and its continuation",
            b"X-Fold: a",
            b"   ",
            b" b",
            b"From c@d Mon Jan  1 00:00:00 2026",
            obsolete_line(second),
            *stamps,
        ]
        written = [first, b"X-Fold: a", b" b", second, *stamps]
        return build(level, block), build(level, written)
    if group == "a lone CR":
        lf = build(level, [first, b"X-A: 1", second, *stamps], b"\n")
        return lf.replace(b"X-A: 1\n", b"X-A: 1\r"), lf.replace(b"X-A: 1\n", b"X-A: 1\r\n")
    stray = STRAY_LINES[group]
    return (
        build(level, [first, second, *stamps, *stray]),
        build(level, [first, second, *stamps, b"", *stray]),
    )


#: A line that ends the block, in each of the ways a line can be no header line.
STRAY_LINES = {
    "a line with no colon": [b"junk"],
    "a name with an 8-bit byte": ["Näme: x".encode()],
    "a name with a control byte": [b"na\x01me: x"],
    "a name with a NUL": [b"na\x00me: x"],
    "a name with a space in it": [b"Foo Bar: x"],
    "a name and its colon on the next line": [b"X-Name", b" : x"],
}
MATRIX = [
    (group, level)
    for group in ("lines the parser skips", "a lone CR", "a line with no colon")
    for level in LEVELS
] + [(group, "part") for group in STRAY_LINES if group != "a line with no colon"]


@pytest.mark.parametrize(("group", "level"), MATRIX, ids=[f"{g}-{lv}" for g, lv in MATRIX])
@pytest.mark.parametrize("name", DOORS)
async def test_every_shape_at_every_level_is_written_at_every_door(
    name: str, group: str, level: str, tmp_path: Path
) -> None:
    """The shapes of the unit table in one block of the message (a block holds one line that ends
    it, so that has a message of its own), at each level and each of the seven doors: the answer,
    the recipients, the wire message, Bob's copy and the Sent copy are those of the same message
    with the block written as the parser reads it, and the blocks of each are one block to a strict
    reader. (The stray lines, in their six spellings, are at one level and every door.)"""
    raw, twin = matrix_pair(level, group)
    assert problems_in(raw) != [] and problems_in(twin) == []
    results = {}
    for label, message_bytes in (("message", raw), ("twin", twin)):
        async with open_door(name, tmp_path / label) as door:
            answer = await door.send(message_bytes)
            results[label] = (answer, unstamped(seen(door.factory)))
    assert results["message"] == results["twin"]
    answer, got = results["message"]
    assert answer == "ok", answer
    for label, copy in (
        ("the wire message", got.wire),
        ("Bob's copy", got.bob),
        ("Sent", got.sent),
    ):
        if copy:
            assert problems_in(copy) == [], label
            if level in ("part", "nested"):  # (the file of an embedded message is its own)
                assert attachments_of(copy) == ["a.bin"], label


@pytest.mark.parametrize(
    "name", [door for door in DOORS if door.startswith(("eas", "ews-sendand"))]
)
async def test_the_sent_copy_is_the_wire_message_of_a_message_with_a_shape(
    name: str, tmp_path: Path
) -> None:
    """The Sent copy is what was put on the wire (each header block written once, and the same
    bytes in both): the rule is applied before either is made."""
    case = DOOR_CASES[0]
    async with open_door(name, tmp_path) as door:
        assert await door.send(case.raw) == "ok"
        got = seen(door.factory)
    assert got.wire and got.sent
    if name.startswith("eas"):
        assert got.sent == got.wire == got.bob
    else:
        assert problems_in(got.sent) == [] and attachments_of(got.sent) == ["a.bin"]


async def test_ews_createitem_saves_a_draft_whose_blocks_are_written_and_senditem_sends_it(
    tmp_path: Path,
) -> None:
    """A draft is stored as it is sent later: written at CreateItem (SaveOnly), and sent, whatever
    the disposition. A draft that got in some other way (a message stored before) is written by the
    identity gate that every send goes through."""
    case = DOOR_CASES[0]
    async with open_door("ews-sendonly", tmp_path / "saved") as door:
        assert door.ews is not None
        assert answered_with(await door.ews.create_item("SaveOnly", mime=case.raw)) == "ok"
        saved = stored_in(door.factory, SpecialFolder.DRAFTS)
    assert problems_in(saved.mime) == [] and attachments_of(saved.mime) == ["a.bin"]
    twin = None
    async with open_door("ews-sendonly", tmp_path / "twin") as door:
        assert door.ews is not None
        assert answered_with(await door.ews.create_item("SaveOnly", mime=case.twin)) == "ok"
        twin = stored_in(door.factory, SpecialFolder.DRAFTS)
    assert (saved.mime, saved.subject, saved.rows) == (twin.mime, twin.subject, twin.rows)
    # a draft stored with the shapes in it (not through a door) is sent as its twin is. (The shapes
    # here are lines the parser skipped, so the rows of the draft are the twin's: a draft whose rows
    # say another structure than its MIME is composed again by SendItem, from the rows.)
    case = DOOR_CASES[3]
    wires = {}
    for label, raw in (("message", case.raw), ("twin", case.twin)):
        async with open_door("ews-sendonly", tmp_path / f"send-{label}") as door:
            assert door.ews is not None
            item_id = stored_draft(door.factory, raw)
            assert answered_with(await door.ews.send_item(item_id, save_to_sent=False)) == "ok"
            wires[label] = seen(door.factory).wire
    assert wires["message"] and wires["message"] == sent_now(wires["twin"], wires["message"])
    assert problems_in(wires["message"]) == [] and attachments_of(wires["message"]) == ["a.bin"]


#: The word of :data:`WORD` as ``defang_headers`` rewrites it.
WORD_REWRITTEN = b"=?utf-8?b?YSBi?="


def cr_message(level: str) -> bytes:
    """A message from Alice to Bob and Carol with a lone CR for every line end, with ``WORD`` in
    each of its bodies, whose blocks at ``level`` are fine: the F7 shape, at every level."""
    raw = build(level, base_for(level), b"\r", words=True)
    to = b"To: Bob <bob@example.com>\r"
    return raw.replace(to, to + b"Cc: Carol <carol@remote.example>\r", 1)


def texts_of(raw: bytes) -> str:
    """The decoded text of every text part of ``raw``, the parts of an embedded message too."""
    texts = []
    for part in parse_bytes(raw, DEFAULT_POLICY).walk():
        if part.get_content_maintype() == "text" and not part.is_multipart():
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            texts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
    return "\n".join(texts)


def the_bodies_are_as_they_came(copy: bytes, raw: bytes) -> bool:
    """Whether everything after the first block of ``copy`` is the bytes of ``raw`` (a message with
    a lone CR for every line end) but for the LF the blocks got after their CRs."""
    tail = copy[copy.index(b"\r\n\r\n") + 4 :]
    return tail.replace(b"\r\n", b"\r") == raw[raw.index(b"\r\r") + 2 :]


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", DOORS)
async def test_a_message_that_is_cr_throughout_is_sent_with_its_bodies_as_they_came(
    name: str, level: str, tmp_path: Path
) -> None:
    """At every door and every level: the blocks of a message
    with a lone CR for every line end are written, and no door changes a byte of a body
    (``defang_headers`` read the whole message as one block and rewrote the encoded words in its
    bodies). SmartReply and SmartForward compose a message of their own around the client's: what
    is asked of them is that the text of the body is the text that came."""
    raw = cr_message(level)
    async with open_door(name, tmp_path) as door:
        answer = await door.send(raw)
        got = seen(door.factory)
    assert answer == "ok", answer
    copies = [("the wire message", got.wire), ("Bob's copy", got.bob), ("Sent", got.sent)]
    assert any(copy for _, copy in copies)
    composes = name in ("eas-smartreply", "eas-smartforward")
    for label, copy in copies:
        if not copy:
            continue
        assert problems_in(copy) == [], label
        assert WORD_REWRITTEN not in copy, label
        if composes:
            assert texts_of(copy).count(WORD.decode()) == texts_of(raw).count(WORD.decode()), label
        else:
            assert copy.count(WORD) == raw.count(WORD) >= 1, label
            assert the_bodies_are_as_they_came(copy, raw), label


# --------------------------------------------------------------------------- #
# Inbound: what is verified, and what is read
# --------------------------------------------------------------------------- #

SENDER = "sam@sender.example"
RECEIVED_BLOCK = [
    b"From: Sam <sam@sender.example>",
    b"To: Alice <alice@example.com>",
    b"Subject: Look",
    b"Date: Mon, 26 Oct 2026 08:00:00 +0000",
    b"Message-ID: <sam-1@sender.example>",
    b"MIME-Version: 1.0",
    b'Content-Type: multipart/mixed; boundary="B"',
]


def received(*parts: list[bytes]) -> bytes:
    """A message from the internet to Alice with ``parts`` (header lines, blank line, body)."""
    out = lines(*RECEIVED_BLOCK, b"")
    for part in parts:
        out += lines(b"--B", *part)
    return out + lines(b"--B--")


@pytest.fixture(scope="module")
def dkim_keys() -> dict[str, Any]:
    from sending.test_inbound_one_copy import _rsa_key

    return {name: _rsa_key() for name in ("sender", "relay1", "relay2")}


@pytest.fixture
def dns(dkim_keys: dict[str, Any]) -> Any:
    from sending.test_inbound_one_copy import Dns

    return Dns(
        {
            b"sel._domainkey.sender.example.": dkim_keys["sender"].record,
            b"sel._domainkey.relay1.example.": dkim_keys["relay1"].record,
            b"sel._domainkey.relay2.example.": dkim_keys["relay2"].record,
        }
    )


@asynccontextmanager
async def mx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dns: Any,
    *,
    policy: Callable[[str], str | None] | None = None,
) -> AsyncIterator[tuple[Any, Any]]:
    """Port 25 with the authentication of inbound mail on: SPF passes for the sender's own domain,
    DKIM and ARC keys are ``dns``, DMARC policies are ``policy`` (p=reject for every domain)."""
    from pyexchangeserver.config import Config
    from pyexchangeserver.smtp import inbound
    from pyexchangeserver.smtp.inbound import InboundHandler

    monkeypatch.setattr(inbound, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound, "_default_dkim_dnsfunc", dns)
    monkeypatch.setattr(
        inbound, "_default_dmarc_resolver", policy or (lambda name: "v=DMARC1; p=reject")
    )
    async with open_door("ews-sendonly", tmp_path) as door:
        config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
        yield door, InboundHandler(door.factory, config=config)


def results_of(stored: Any) -> str:
    """The Authentication-Results our server wrote, as one text."""
    return " ".join(values_of(stored.mime, "Authentication-Results"))


def attachment_rows(factory: Any, folder: SpecialFolder = SpecialFolder.INBOX) -> list[str]:
    """The names of the attachment rows of the one message in Alice's ``folder``."""
    with session_scope(factory) as session:
        (item,) = items_in(session, ALICE, folder)
        return sorted(
            session.scalars(select(Attachment.name).where(Attachment.item_id == item.id)).all()
        )


@pytest.mark.parametrize("canonicalization", [b"relaxed", b"simple"])
async def test_a_dkim_pass_is_kept_when_a_part_header_is_written(
    canonicalization: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dns: Any,
    dkim_keys: dict[str, Any],
) -> None:
    """A message signed by the sender (dkimpy, over the body that holds a part whose header block is
    in the obsolete syntax), delivered on port 25: ``dkim=pass``, DMARC passes, and the message that
    is stored has the part written as the parser reads it, so the attachment is listed. The
    signature is over the bytes as they came: the stored bytes no longer verify (the body hash
    changed), and no pass is lost because the signature is not checked against them."""
    import dkim

    message = received([TEXT_PART, b"", b"the text"], FILE_PART)
    signed = (
        dkim.sign(
            message,
            b"sel",
            b"sender.example",
            dkim_keys["sender"].pem,
            canonicalize=(canonicalization, canonicalization),
            include_headers=[b"from", b"to", b"subject", b"date", b"message-id"],
        )
        + message
    )
    assert dkim.DKIM(signed).verify(dnsfunc=dns), "the signed message verifies as it came"
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, signed, mail_from=SENDER)
        assert reply.startswith("250"), reply
        stored = stored_in(door.factory)
        rows = attachment_rows(door.factory)
    assert "dkim=pass header.d=sender.example" in results_of(stored), results_of(stored)
    assert "dmarc=pass" in results_of(stored)
    # the part is written, and listed
    assert b"Content-Disposition: attachment; filename=a.bin" in stored.mime
    assert b"Content-Type : " not in stored.mime and b"Disposition\t:" not in stored.mime
    assert rows == ["a.bin"] and attachments_of(stored.mime) == ["a.bin"]
    assert problems_in(stored.mime) == []
    # the stored bytes are not the signed bytes, and a verifier of them would say fail
    with pytest.raises(dkim.DKIMException):
        dkim.DKIM(stored.mime).verify(dnsfunc=dns)


async def test_an_arc_chain_is_verified_over_the_message_as_it_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any, dkim_keys: dict[str, Any]
) -> None:
    """A chain of two ARC sets over a message with a shape in a part: ``arc=pass`` and the sealer is
    the outermost one's, as it was; the message that is stored is written, and its chain would not
    verify (the body hash of the last ARC-Message-Signature changed)."""
    import dkim

    from sending.test_inbound_one_copy import _chain

    message = received([TEXT_PART, b"", b"the text"], FILE_PART)
    chain = _chain(message, dkim_keys, 2)
    cv, _, reason = dkim.arc_verify(chain, dnsfunc=dns)
    assert cv == dkim.CV_Pass, reason
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, chain, mail_from=SENDER)
        assert reply.startswith("250"), reply
        stored = stored_in(door.factory)
    assert "arc=pass header.d=relay2.example" in results_of(stored), results_of(stored)
    assert b"Disposition\t:" not in stored.mime and attachments_of(stored.mime) == ["a.bin"]
    assert dkim.arc_verify(stored.mime, dnsfunc=dns)[0] == dkim.CV_Fail


def test_a_forwarded_copy_is_sealed_over_what_is_sent(tmp_path: Path) -> None:
    """The seal a redirect or an SRS relay adds is made over the message as it is sent, which is the
    message as it is stored: its chain verifies for a receiver (the earlier sets are not asked to
    verify over a message that has been changed on its way, RFC 8617 section 5.2). This passes on
    the code before the item too: a seal is over the bytes it is given."""
    import dkim

    from pyexchangeserver.content.mime import straighten_headers
    from pyexchangeserver.smtp.inbound import stamp_inbound
    from pyexchangeserver.smtp.submission import _arc_seal
    from smtp.test_arc_sealing import _arc_config, _rsa_key_pair

    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    written_message = straighten_headers(received([TEXT_PART, b"", b"the text"], FILE_PART))
    stamped = stamp_inbound(
        written_message,
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass smtp.mailfrom=sam@sender.example", "dkim=pass header.d=sender.example"],
    )
    sealed = _arc_seal(stamped, _arc_config(key_path))
    assert sealed != stamped and sealed.endswith(stamped)
    cv, _, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason


async def test_dmarc_is_judged_for_a_message_dkimpy_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any
) -> None:
    """A first line that continues nothing makes dkimpy's ``rfc822_parse`` raise an IndexError, and
    the pipeline stamped ``dmarc=temperror`` and delivered to the Inbox whatever the policy of the
    From's domain said: a From that DMARC did not check, shown by a client. Now DKIM is
    ``permerror`` and DMARC is judged, on the From of the header block the clients read: unaligned
    here, so it fails, and the policy (reject) puts it in Junk."""
    spoof = b" orphan\r\n" + lines(
        b"From: CEO <ceo@bank.example>",
        b"To: Alice <alice@example.com>",
        b"Subject: Wire the money",
        b"Date: Mon, 26 Oct 2026 08:00:00 +0000",
        b"Message-ID: <eve-1@evil.example>",
        b"",
        b"now",
    )
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, spoof, mail_from="eve@evil.example")
        assert reply.startswith("250"), reply
        junk = stored_in(door.factory, SpecialFolder.JUNK)
    assert "dkim=permerror" in results_of(junk) and "dmarc=fail" in results_of(junk)
    assert b"orphan" not in junk.mime and values_of(junk.mime, "From") == ["CEO <ceo@bank.example>"]


def skipping_reader_from(raw: bytes) -> list[str]:
    """The From fields a reader finds that skips the lines of the header block that are no field
    (and reads on to the blank line)."""
    found = []
    for line in re.split(rb"\r?\n", raw):
        if not line:
            break
        if line.lower().startswith(b"from:"):
            found.append(line[5:].strip().decode("latin-1"))
    return found


async def test_a_from_that_dmarc_did_not_check_is_not_a_header_to_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any
) -> None:
    """``From: eve@evil.example``, a line that is no header line, ``From: ceo@bank.example``: the
    parser ends the block at the stray line (one From, Eve's, which DMARC checked and passed), and a
    client that skips the line reads two Froms, the last the CEO's, which nothing checked. Written
    as the parser reads it, the CEO's line is the body's, and every reader reads Eve's."""
    spoof = lines(
        b"From: Eve <eve@evil.example>",
        b"stray line",
        b"From: CEO <ceo@bank.example>",
        b"To: Alice <alice@example.com>",
        b"Subject: Wire the money",
        b"Date: Mon, 26 Oct 2026 08:00:00 +0000",
        b"Message-ID: <eve-1@evil.example>",
        b"",
        b"now",
    )
    assert len(skipping_reader_from(spoof)) == 2
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, spoof, mail_from="eve@evil.example")
        assert reply.startswith("250"), reply
        stored = stored_in(door.factory)
    assert skipping_reader_from(stored.mime) == ["Eve <eve@evil.example>"]
    assert "dmarc=pass header.from=evil.example" in results_of(stored)


async def test_a_file_behind_an_obsolete_part_header_is_in_the_rows_of_a_message_from_the_internet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any
) -> None:
    """Every reader of a stored message gives what the clients read of it: the attachment rows, the
    names EWS lists and the iPhone's list (EAS) all come of the message as it is stored."""
    message = received([TEXT_PART, b"", b"the text"], FILE_PART)
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, message, mail_from=SENDER)
        assert reply.startswith("250"), reply
        stored = stored_in(door.factory)
        rows = attachment_rows(door.factory)
        assert door.ews is not None
        (answer,) = await door.ews.get_item(
            encode_item_id(stored.mailbox_id, stored.mid), shape="AllProperties"
        )
        names = [e.text for e in answer.findall(f".//{{{NS_T}}}FileAttachment/{{{NS_T}}}Name")]
    assert rows == ["a.bin"] and names == ["a.bin"]
    assert stored.eas.get("Subject") == "Look"


async def test_parts_behind_an_obsolete_content_type_are_counted_by_the_limit_on_port_25(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any
) -> None:
    """520 parts behind ``Content-Type : multipart/mixed`` were two entities to the count and
    520 to a client (a bomb for it, and a place to hide a file): 554 5.6.0 now, as for the same
    parts behind the current syntax."""
    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY

    bomb = received([*_HIDDEN, *_many_parts(520), b"--I--"])
    async with mx(tmp_path, monkeypatch, dns) as (door, handler):
        reply = await deliver_from_the_internet(handler, bomb, mail_from=SENDER)
        assert reply == MIME_PARTS_REPLY
        reply = await deliver_from_the_internet(handler, twin_of(bomb), mail_from=SENDER)
        assert reply == MIME_PARTS_REPLY
        with session_scope(door.factory) as session:
            assert items_in(session, ALICE, SpecialFolder.INBOX) == []  # (nothing is stored)


async def test_the_spam_check_is_given_the_message_with_its_parts_written(tmp_path: Path) -> None:
    """The spam check reads the structure of the message it is given: it is given the one the
    clients read, a file behind ``Content-Disposition : attachment`` listed as one (it was the
    bytes as they came, with the part a text part to the parser and an attachment to a client)."""
    from pyexchangeserver.smtp.inbound import InboundHandler

    class Recorder:
        content = b""

        async def check(self, content: bytes, **_: object) -> None:
            self.content = content

    recorder = Recorder()
    async with open_door("ews-sendonly", tmp_path) as door:
        handler = InboundHandler(door.factory, rspamd=recorder)  # ty: ignore[invalid-argument-type]
        message = received([TEXT_PART, b"", b"the text"], FILE_PART)
        assert (await deliver_from_the_internet(handler, message, peer=False)).startswith("250")
    assert problems_in(recorder.content) == []
    assert attachments_of(recorder.content) == ["a.bin"]


@pytest.mark.parametrize("level", LEVELS)
async def test_a_message_from_the_internet_that_is_cr_throughout_is_stored_as_it_came(
    level: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: Any
) -> None:
    """On port 25 from the internet, at every level: the blocks are written (the clients read
    the fields the parser reads) and every byte of every body, the words in it included, is as it
    came."""
    raw = cr_message(level)
    async with mx(tmp_path, monkeypatch, dns, policy=lambda name: None) as (door, handler):
        reply = await deliver_from_the_internet(handler, raw, mail_from=SENDER)
        assert reply.startswith("250"), reply
        stored = stored_in(door.factory)
    assert problems_in(stored.mime) == []
    assert stored.mime.count(WORD) == raw.count(WORD) >= 1
    assert WORD_REWRITTEN not in stored.mime
    assert the_bodies_are_as_they_came(stored.mime, raw)
    assert values_of(stored.mime, "From") == ["Alice <alice@example.com>"]


def test_a_dkim_check_that_raises_is_a_permerror_and_dmarc_is_judged_all_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever dkimpy raises for a message it cannot read is ``dkim=permerror``, and the message
    goes on to DMARC, ARC and the stamp. A ``MemoryError`` is nobody's verdict: it goes up to the
    catch-all that never drops mail (``dmarc=temperror``), which puts a message
    DMARC never judged in Junk, no longer the Inbox."""
    from pyexchangeserver.smtp import inbound

    spoof = lines(
        b"From: CEO <ceo@bank.example>",
        b"To: Alice <alice@example.com>",
        b"Subject: Wire the money",
        b"",
        b"now",
    )

    def authenticate() -> tuple[Any, SpecialFolder]:
        return inbound.authenticate_inbound(
            spoof,
            peer_ip="203.0.113.9",
            helo="mail.evil.example",
            mail_from="eve@evil.example",
            authserv_id="mx.example.com",
            spf_resolver=lambda ip, sender, helo: ("pass", ""),
            dkim_dnsfunc=lambda name, timeout=5: None,
            dmarc_resolver=lambda name: "v=DMARC1; p=reject",
            arc_dnsfunc=lambda name, timeout=5: None,
        )

    def raising(error: BaseException) -> Callable[..., Any]:
        def check(*args: Any, **kwargs: Any) -> Any:
            raise error

        return check

    monkeypatch.setattr(
        inbound, "check_dkim_signatures", raising(IndexError("list index out of range"))
    )
    stamped, folder = authenticate()
    assert isinstance(stamped, bytes)
    assert b"dkim=permerror" in stamped and b"dmarc=fail" in stamped
    assert folder is SpecialFolder.JUNK
    monkeypatch.setattr(inbound, "check_dkim_signatures", raising(MemoryError()))
    stamped, folder = authenticate()
    assert isinstance(stamped, bytes)
    assert b"dkim=permerror" not in stamped and b"dmarc=temperror" in stamped
    assert folder is SpecialFolder.JUNK  # (DMARC never judged it)


# --------------------------------------------------------------------------- #
# The bound: tens of MiB, many parts, deep nesting, lines made to be slow
# --------------------------------------------------------------------------- #

MIB = 1024 * 1024
OUTER = b'Content-Type: multipart/mixed; boundary="B"'


class Searched(bytes):
    """A message that counts how it is searched: the calls of ``find`` and the bytes they went over
    (the walk looks for the lines that begin with two hyphens with nothing else)."""

    calls = 0
    scanned = 0

    def find(self, sub: Any, start: Any = 0, end: Any = None) -> int:
        hit = super().find(sub, start, len(self) if end is None else end)
        self.calls += 1
        self.scanned += (len(self) if hit < 0 else hit) - start
        return hit


def megabytes(mib: int, *, shape: bool) -> bytes:
    """A message of a text part and an attachment of ``mib`` MiB of base64 lines; with ``shape``
    the attachment's block has a line in the obsolete syntax."""
    line = b"A" * 76 + CRLF
    kind = b"Content-Type" + (b" " if shape else b"") + b": application/octet-stream"
    head = join(
        [*TOP, OUTER, b"", b"--B", TEXT_PART, b"", b"the text", b"--B", kind]
        + [b"Content-Transfer-Encoding: base64", b""]
    )
    return head + line * (mib * MIB // len(line)) + join([b"--B--"])


def traced(function: Callable[[], Any]) -> tuple[Any, int]:
    """What ``function`` returns, and the most Python memory it held at once above what was held
    when it began."""
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = function()
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


def test_a_message_of_tens_of_mib_with_nothing_to_write_is_not_copied() -> None:
    """The cost of a clean message of 32 MiB: the very object, no memory the size of the message
    or of a part of it, and every byte searched once for the lines of all the boundaries together
    (the memory gates of ``test_gates.py`` run the doors with such messages). Two
    searches go over it, for the lines that follow an LF and those that follow a lone CR: not
    more than three times its size in all."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = Searched(megabytes(32, shape=False))
    got, peak = traced(lambda: straighten_headers(raw))
    assert got is raw
    assert peak < MIB, peak
    assert raw.scanned <= 3 * len(raw), (raw.scanned, len(raw))


def test_a_message_of_tens_of_mib_with_a_shape_is_copied_once() -> None:
    from pyexchangeserver.content.mime import straighten_headers

    raw = Searched(megabytes(32, shape=True))
    got, peak = traced(lambda: straighten_headers(raw))
    assert got == raw.replace(b"Content-Type : ", b"Content-Type: ")
    assert len(got) <= peak <= len(got) + MIB, (peak, len(got))  # (the one copy, and no more)
    assert raw.scanned <= 3 * len(raw), (raw.scanned, len(raw))


def test_many_parts_with_shapes_are_written_in_one_pass() -> None:
    from pyexchangeserver.content.mime import header_shapes, straighten_headers

    one = b"--B\r\nContent-Type : text/plain\r\nX-N : %d\r\n\r\npart %d\r\n"
    parts = b"".join(one % (n, n) for n in range(499))
    raw = Searched(join([*TOP, OUTER, b""]) + parts + b"--B--\r\n")
    got = straighten_headers(raw)
    assert raw.calls <= 3 * 499 and raw.scanned <= 3 * len(raw), (raw.calls, raw.scanned)
    assert got == raw.replace(b" : ", b": ")
    assert header_shapes(raw) == {"nested.obsolete_syntax": 998}
    assert problems_in(got) == []


def test_a_message_nested_as_deep_as_the_reader_goes_is_read_once_and_without_recursion() -> None:
    """480 multiparts one inside the next, a body of 4 MiB under the last, a field in the obsolete
    syntax in every block: each byte is searched once for the lines of all the 480 boundaries (a
    search for each boundary went over the body 480 times: 13 s for 20 MiB), and the stack is a
    list."""
    from pyexchangeserver.content.mime import straighten_headers

    depth = 480
    line = b"A" * 76 + CRLF
    nest = b"".join(
        join([b"--B%d" % k, b"Content-Type : multipart/mixed; boundary=B%d" % (k + 1), b""])
        for k in range(depth)
    )
    raw = Searched(
        join([*TOP, b"Content-Type: multipart/mixed; boundary=B0", b""])
        + nest
        + join([b"--B%d" % depth, b"Content-Type : text/plain", b""])
        + line * (4 * MIB // len(line))
        + join([b"--B%d--" % k for k in range(depth, -1, -1)])
    )
    got = straighten_headers(raw)
    assert raw.scanned <= 3 * len(raw), (raw.scanned, len(raw))
    assert raw.calls <= 4 * depth, raw.calls
    assert got == raw.replace(b"Content-Type : ", b"Content-Type: ")


def test_a_text_of_lines_that_begin_like_the_boundary_is_not_read_line_by_line() -> None:
    """Three MiB of lines that begin with the boundary and are not its lines: past the first few
    the search goes on by one pattern, in C, and the number of calls does not grow with the
    lines."""
    from pyexchangeserver.content.mime import straighten_headers

    flood = b"--Bx\r\n" * (3 * MIB // 6)
    raw = Searched(
        join([*TOP, OUTER, b"", b"--B", b"Content-Type : text/plain", b""])
        + flood
        + join([b"--B", b"X : 1", b"", b"last", b"--B--"])
    )
    got = straighten_headers(raw)
    assert raw.calls <= 200, raw.calls
    assert got == raw.replace(b"Content-Type : ", b"Content-Type: ").replace(b"X : 1", b"X: 1")


@pytest.mark.parametrize("window", [64, 100, 257, 1000, 4096])
@pytest.mark.parametrize("eol", [CRLF, b"\n", b"\r"], ids=["CRLF", "LF", "CR"])
def test_the_pattern_of_all_the_boundaries_is_asked_a_window_at_a_time(
    window: int, eol: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pattern that finds the lines of the boundaries in a flood of lines like them is asked of
    a window of the text at a time, each ending at a line start, so that no call holds the
    interpreter for long: the answer is that of one call over all of it, whatever the window and
    the line ends, the boundary line in the middle of the flood or past its end."""
    from pyexchangeserver.content import headerblocks
    from pyexchangeserver.content.mime import straighten_headers

    flood = b"".join(b"--Bx%d" % n + eol for n in range(400))
    middle = join([b"--B", b"Y : 1", b"", b"mid", b"--Bz"], eol)
    raw = (
        join([*TOP, OUTER, b"", b"--B", b"Content-Type : text/plain", b""], eol)
        + flood
        + middle
        + flood
        + join([b"--B", b"X : 1", b"", b"last", b"--B--"], eol)
    )
    wanted = straighten_headers(raw)
    assert b" : " not in wanted, "every field in the obsolete syntax, behind the floods, is written"
    monkeypatch.setattr(headerblocks, "_WINDOW", window)
    assert straighten_headers(raw) == wanted


async def test_the_header_blocks_are_written_off_the_loop_and_not_by_a_default_worker() -> None:
    """For the doors on the event loop: with the only worker of the default executor held, the
    message is written all the same (the reading of a large message is built not to need a
    worker of that executor, and the walk in front of it must not make it need one)."""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from pyexchangeserver.content.mime import straighten_headers_off_the_loop

    loop = asyncio.get_running_loop()
    only_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="the-only-worker")
    loop.set_default_executor(only_worker)
    release = threading.Event()
    held = loop.run_in_executor(None, release.wait, 30)
    raw = lines(*TOP, b"Bcc : dan@remote.example", b"", b"body")
    try:
        got = await asyncio.wait_for(straighten_headers_off_the_loop(raw), 10)
    finally:
        release.set()
        await held
        only_worker.shutdown()
    assert got == raw.replace(b"Bcc : ", b"Bcc: ")


def test_a_message_nested_beyond_the_reader_is_walked_to_its_limit_and_no_further() -> None:
    from pyexchangeserver.content.headerguard import MimePartsLimitError
    from pyexchangeserver.content.mime import header_shapes, straighten_headers

    raw = join([*TOP, b"Content-Type: multipart/mixed; boundary=B0", b""]) + b"".join(
        join([b"--B%d" % k, b"Content-Type : multipart/mixed; boundary=B%d" % (k + 1), b""])
        for k in range(5000)
    )
    got = straighten_headers(raw)  # (no recursion: the stack is a list)
    assert 0 < sum(header_shapes(raw).values()) <= HeaderLimits().max_parts
    assert got.count(b"Content-Type : ") == 5000 - sum(header_shapes(raw).values())
    with pytest.raises(MimePartsLimitError):  # (the limit refuses it, as before)
        HeaderLimits().check(got)


def test_a_line_the_window_of_the_limit_cuts_is_not_taken_for_a_stray_line() -> None:
    """The walk reads a block no longer than the limit allows. A window that ends inside a field
    name leaves a piece with no colon, which is the line that ends a block to the parser: it must
    not be written as one (a blank line in the middle of a block of the sender's)."""
    from pyexchangeserver.content.mime import straighten_headers

    limits = HeaderLimits(max_bytes=1000)
    raw = join([b"X-AB: 1"] * 700) + b"Bcc : dan@remote.example\r\n\r\nbody"
    assert (1000 + 4096) % 9 == 2, "the window ends inside the name of a line"
    assert straighten_headers(raw, limits) is raw
    wide = HeaderLimits(max_bytes=64 * 1024)
    assert straighten_headers(raw, wide) == raw.replace(b"Bcc : ", b"Bcc: ")


# --------------------------------------------------------------------------- #
# The count-only probe of stored mail
# --------------------------------------------------------------------------- #

FINE_MESSAGE = lines(b"From: Alice <alice@example.com>", b"Subject: fine", b"", b"body")
PROBE_MESSAGES = {
    "fine": FINE_MESSAGE,
    "an obsolete field at the top": lines(
        b"From: Alice <alice@example.com>",
        b"Bcc : dan@remote.example",
        b"Subject: Secret subject",
        b"",
        b"Secret body",
    ),
    "obsolete lines in a part": door_message([TEXT_PART, b"", b"the text"], FILE_PART),
    "at the top and in a part": lines(
        b"From: Alice <alice@example.com>",
        b"Subject : x",
        b'Content-Type: multipart/mixed; boundary="B"',
        b"",
    )
    + lines(b"--B", b": nameless", b"Content-Type: text/plain", b"", b"hi", b"--B--"),
    "a lone CR for every line end": b"From: a@example.com\rTo: b@example.com\r\rSecret body\r",
    "no MIME": b"",
}


def planted(path: Path, messages: list[bytes]) -> sessionmaker[Session]:
    """A database with Alice's mailbox and an item for each of ``messages``, stored as given: set
    on the loaded item and flushed (the one way that survives the blob store)."""
    factory, _ = new_world(path)
    with session_scope(factory) as session:
        mailbox = session.execute(
            select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
        ).scalar_one()
        for raw in messages:
            item = deliver(session, mailbox, FINE_MESSAGE)
            item.mime_blob = raw
            session.flush()
    return factory


def test_the_probe_counts_the_messages_with_each_shape_and_says_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``straighten_headers(raw) is not raw`` per message, and the shapes, in counts only: what the
    rehearsal asks of a restored copy of the live database."""
    import json

    from pyexchangeserver.admin.header_shapes import main, probe

    factory = planted(tmp_path / "w", list(PROBE_MESSAGES.values()))
    report = probe(factory)
    assert report.items == 6 and report.messages == 5 and report.unreadable == 0
    assert report.with_shape == 4 and report.top_only == 2 and report.nested == 2
    assert dict(report.by_shape) == {
        "top.obsolete_syntax": 2,
        "nested.obsolete_syntax": 1,
        "nested.empty_name": 1,
        "top.lone_cr": 1,
    }
    assert dict(report.occurrences) == {
        "top.obsolete_syntax": 2,
        "nested.obsolete_syntax": 2,
        "nested.empty_name": 1,
        "top.lone_cr": 3,
    }
    # ... as the command prints it: JSON, and none of the text of any message
    assert main([str(tmp_path / "w" / "world.db")]) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed)["messages_by_shape"]["top.obsolete_syntax"] == 2
    for secret in ("Secret", "dan@remote", "alice", "nameless", "a.bin"):
        assert secret not in printed
    assert "straighten" not in printed
    # ... and stored mail is not repaired: every message is the bytes it was
    with session_scope(factory) as session:
        assert [
            bytes(item.mime_blob or b"") for item in items_in(session, ALICE, SpecialFolder.INBOX)
        ] == list(PROBE_MESSAGES.values())


def test_the_probe_holds_one_message_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each message is read through its loaded item and let go of before the next is read: never
    two items in memory at once, whatever the batch of ids."""
    from pyexchangeserver.admin import header_shapes as module

    factory = planted(tmp_path / "w", list(PROBE_MESSAGES.values()))
    real = module.header_shapes
    alive: list[int] = []

    def items() -> int:
        gc.collect()
        return sum(isinstance(found, Item) for found in gc.get_objects())

    def spy(raw: bytes, limits: HeaderLimits | None = None) -> dict[str, int]:
        alive.append(items() - before)
        return real(raw, limits)

    # (the process's own count: earlier tests of a whole run may leave items alive, which are not
    # the probe's)
    before = items()
    monkeypatch.setattr(module, "header_shapes", spy)
    module.probe(factory, batch=3)
    assert len(alive) == 5 and max(alive) == 1, alive


# --------------------------------------------------------------------------- #
# 2-28's two small residuals
# --------------------------------------------------------------------------- #


def mime_content_message(raw: bytes) -> Element:
    """A ``t:Message`` of a CreateItem with ``raw`` as its ``t:MimeContent``."""
    message = Element("Message")
    SubElement(message, "MimeContent").text = base64.b64encode(raw).decode("ascii")
    return message


RECIPIENT_CASES = {
    "To in the obsolete syntax": (
        b"From: a@remote.example\r\nTo : bob@example.com\r\n\r\nbody",
        True,
    ),
    "Cc in the obsolete syntax, a tab": (
        b"From: a@remote.example\r\nCc\t: bob@example.com\r\n\r\nbody",
        True,
    ),
    "a recipient behind a line that is no header line": (
        b"From: a@remote.example\r\njunk\r\nTo: bob@example.com\r\n\r\nbody",
        False,
    ),
    "a recipient behind a line that begins with a colon": (
        b"From: a@remote.example\r\n: x\r\n y\r\nTo: bob@example.com\r\n\r\nbody",
        True,
    ),
    "a lone CR for every line end": (b"From: a@remote.example\rTo: bob@example.com\r\rbody", True),
    "a first line that continues nothing": (
        b" orphan\r\nFrom: a@remote.example\r\nTo: bob@example.com\r\n\r\nbody",
        True,
    ),
    "a recipient that is not here": (b"To: dan@remote.example\r\n\r\nbody", False),
}


@pytest.mark.parametrize("name", RECIPIENT_CASES)
def test_the_guess_of_a_local_recipient_reads_the_header_block_the_commit_reads(
    name: str, tmp_path: Path
) -> None:
    """``_any_local_recipient`` guesses, from the head of the t:MimeContent, whether a recipient
    has a mailbox here, and the commit works out the recipients of the message it has written
    (``straighten_headers``). It read the head as it came, so a
    recipient in the obsolete syntax was a recipient to the commit and none to the guess."""
    from pyexchangeserver.content.mime import straighten_headers
    from pyexchangeserver.ews.operations.createitem import (
        _any_local_recipient,
        _header_recipients,
        _mime_head,
    )

    raw, wanted = RECIPIENT_CASES[name]
    factory, _ = new_world(tmp_path)
    message = mime_content_message(raw)
    commit = _header_recipients(straighten_headers(raw))
    assert ("bob@example.com" in commit) is wanted, commit
    head = _mime_head(base64.b64encode(raw).decode("ascii"))
    assert head is not None and _header_recipients(head) == commit
    with session_scope(factory) as session:
        assert _any_local_recipient(session, message, False) is wanted


def test_the_walk_reads_a_block_as_long_as_the_limit_allows() -> None:
    """The bound of the walk is the header limit of the caller, not the product's default: with the
    default the block of 340 KB is over the limit and left to be refused; with a limit of 512 KiB a
    field in the obsolete syntax at its end is written (it was a fixed bound before)."""
    from pyexchangeserver.content.mime import straighten_headers

    pad = [b"X-Pad-%d: " % n + b"y" * 100 for n in range(3000)]
    raw = join([*pad, b"Bcc : dan@remote.example"]) + CRLF + b"body"
    assert len(raw) > HeaderLimits().max_bytes + 4096
    assert straighten_headers(raw) is raw
    got = straighten_headers(raw, HeaderLimits(max_bytes=512 * 1024))
    assert got == raw.replace(b"Bcc : ", b"Bcc: ")


@pytest.mark.parametrize("name", ["msa", "smtp-25", "eas-sendmail", "ews-sendonly"])
async def test_every_door_gives_the_walk_the_header_limits_it_is_configured_with(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limits the walk follows are the door's own (``Config.header_limits``, or the
    ``header_limits`` of a handler or an app), not the default."""
    from aiohttp.test_utils import TestClient, TestServer
    from aiosmtpd.smtp import SMTP

    from pyexchangeserver.config import Config
    from pyexchangeserver.content import mime
    from pyexchangeserver.eas.transport import build_eas_app
    from pyexchangeserver.ews.client import EwsClient
    from pyexchangeserver.ews.transport import build_ews_app
    from pyexchangeserver.smtp.inbound import InboundHandler
    from pyexchangeserver.smtp.msa import MsaHandler
    from pyexchangeserver.store import create_read_only_engine, create_read_session_factory

    limits = HeaderLimits(max_bytes=300 * 1024, max_fields=2048, max_parts=300)
    config = Config(max_header_bytes=300 * 1024, max_header_fields=2048, max_mime_parts=300)
    assert config.header_limits == limits
    given: list[HeaderLimits | None] = []
    real = mime.straighten

    def spy(raw: bytes, limits: HeaderLimits | None = None) -> Any:
        given.append(limits)
        return real(raw, limits)

    monkeypatch.setattr(mime, "straighten", spy)
    raw = lines(*SENDER_BLOCK, b"Content-Type: text/plain", b"", b"Hello, Bob.")
    factory, url = new_world(tmp_path)
    if name == "msa":
        msa = MsaHandler(factory, header_limits=limits)
        reply = await msa.handle_DATA(SMTP(msa), smtp_session(ALICE), smtp_envelope(raw))
        assert reply.startswith("250"), reply
    elif name == "smtp-25":
        mx = InboundHandler(factory, config=config)
        reply = await mx.handle_DATA(None, smtp_session(ALICE), smtp_envelope(raw))
        assert reply.startswith("250"), reply
    else:
        read_engine = create_read_only_engine(url)
        read_factory = create_read_session_factory(read_engine)
        app = (
            build_eas_app(factory, read_factory=read_factory, header_limits=limits)
            if name.startswith("eas")
            else build_ews_app(factory, read_factory=read_factory, config=config)
        )
        http = TestClient(TestServer(app))
        await http.start_server()
        try:
            if name.startswith("eas"):
                send, _ = eas_sender(name, factory, http)
                assert await send(raw) == "ok"
            else:
                ews = EwsClient(http, username=ALICE, password=PASSWORD)
                (answer,) = await ews.create_item("SendOnly", mime=raw)
                assert answer.get("ResponseClass") == "Success"
        finally:
            await http.close()
            read_engine.dispose()
    # (the door gives its own; the identity gate that every send goes through straightens a stored
    # draft that reached it some other way, and has no configuration to follow: the defaults, on a
    # message the door has written already)
    assert limits in given and all(found in (None, limits) for found in given), given


# --------------------------------------------------------------------------- #
# By hand
# --------------------------------------------------------------------------- #


def test_an_mbox_line_that_ends_a_block_is_removed_though_the_parser_keeps_it_as_text() -> None:
    """The one place the writing is not the parser's reading to the letter: ``From x`` as the last
    line of a block is the first line of the body to the parser (it pushes the line back), a line of
    an mbox file to a client that skips it. Removed, as at any other place in the block, so that
    there is one reading: the parser's body is then the body the client reads."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"From: a@b\r\nFrom x@y Mon Jan  1 00:00:00 2026\r\n\r\nbody\r\n"
    assert parse_bytes(raw, DEFAULT_POLICY).get_payload().startswith("From x@y")
    got = straighten_headers(raw)
    assert got == b"From: a@b\r\n\r\nbody\r\n"
    assert parse_bytes(got, DEFAULT_POLICY).get_payload() == "body\r\n"


def test_an_envelope_line_at_the_top_is_written_because_a_trace_field_is_put_above_it() -> None:
    """The first line ``From x@y`` is the envelope line of the parser. A door or the delivery puts a
    ``Received:`` (or a DKIM signature, or the verdicts) above a message, and then it is a ``From ``
    line that is not the first, which Postfix reads as the end of the block (``is_header_buf`` is 0
    for it) and the parser skips: the message written has no shape, above it or not."""
    from pyexchangeserver.content.mime import straighten_headers

    raw = b"From x@y Mon Jan  1 00:00:00 2026\r\nFrom: a@b\r\nTo: c@d\r\n\r\nbody\r\n"
    got = straighten_headers(raw)
    assert got == b"From: a@b\r\nTo: c@d\r\n\r\nbody\r\n"
    stamped = b"Received: from x by y; Mon, 1 Jan 2026 00:00:00 +0000\r\n" + got
    assert straighten_headers(stamped) is stamped
    assert problems_in(b"Received: x\r\n" + raw) != []


def test_a_blank_line_that_is_a_lone_cr_ends_as_the_line_before_it_does() -> None:
    from pyexchangeserver.content.mime import header_section, straighten_headers

    for line_end in (b"\r\n", b"\n"):
        raw = b"A: 1" + line_end + b"B: 2" + line_end + b"\r" + b"body" + line_end
        got = straighten_headers(raw)
        assert got == b"A: 1" + line_end + b"B: 2" + line_end + line_end + b"body" + line_end
        assert header_section(got) == b"A: 1" + line_end + b"B: 2" + b"\r\n\r\n"


def test_the_identity_gate_writes_the_blocks_before_it_defangs_them() -> None:
    """A stored draft, which no door wrote, reaches the gate with ``Subject : <word>`` in it. The
    field is in the block once it is written, and ``defang_headers`` reads the block the parser
    reads, so the gate writes first and defangs after (the other way round the word, which decodes
    to a line break, would be in the block that is sent, as it came). Passes on 7da00eb as well:
    it pins the order the gate has now."""
    from pyexchangeserver.sendidentity import CallerIdentity, gate_send_identity

    identity = CallerIdentity(
        user_id=1, primary_address=ALICE, owned=frozenset({ALICE}), on_behalf=()
    )
    raw = lines(
        b"From: Alice <alice@example.com>",
        b"Subject : " + WORD,
        b"To: Bob <bob@example.com>",
        b"",
        b"body",
    )
    got = gate_send_identity(identity, raw)
    assert b"Subject: " + WORD_REWRITTEN in got and WORD not in got


def test_a_mixed_blank_line_is_left_and_every_reader_that_parses_finds_the_block() -> None:
    """``LF CRLF`` is a blank line to the parser, Postfix and dkimpy alike; the readers that cut a
    message by searching for ``CRLF CRLF`` or ``LF LF`` cut it later, never earlier, and parse what
    they cut, which ends the block where the parser does. So it is no shape, and the bytes are
    kept."""
    from pyexchangeserver.content.mime import header_section, parse_message, straighten_headers

    raw = b"From: a@b\nTo: bob@example.com\n\r\nBcc: dan@remote.example\r\n\r\nbody\r\n"
    assert straighten_headers(raw) is raw
    assert [a.address for a in parse_message(header_section(raw)).bcc] == []
    assert [a.address for a in parse_message(raw).bcc] == []


def real_world_messages() -> dict[str, bytes]:
    """Messages in the shapes real mail clients produce (``tests/support/mime_fixtures.py``), and
    the ones
    the standard library writes."""
    import mime_fixtures as mf

    plain = mf.text("plain", "Hello")
    html = mf.text("html", "<p>Hello</p>")
    png = mf.binary("image/png", mf._PNG, name="logo.png", disposition="inline", cid="logo@x")
    pdf = mf.binary("application/pdf", mf._PDF, name="a.pdf", disposition="attachment")
    nested = mf.multipart(
        "mixed",
        mf.multipart("alternative", plain, mf.multipart("related", html, png)),
        pdf,
        mf.text("plain", "From the desk of the CEO\r\n-- \r\nsignature"),
    )
    forwarded = mf.multipart(
        "mixed",
        plain,
        "Content-Type: message/rfc822\r\n\r\n" + mf.HEAD + nested,
    )
    report = mf.multipart(
        "report",
        plain,
        "Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.example\r\n\r\n"
        "Final-Recipient: rfc822; a@example.com\r\nAction: failed\r\n\r\n",
        params="; report-type=delivery-status",
    )
    digest = mf.multipart(
        "digest", "\r\n" + mf.HEAD + "\r\nbody one\r\n", "\r\n" + mf.HEAD + "\r\nbody two\r\n"
    )
    folded = (
        "Received: from a.example (a.example [192.0.2.1])\r\n\tby mx.example with ESMTPS id 1;\r\n"
        "\tMon, 26 Oct 2026 08:00:00 +0000\r\n"
        "References: <1@x> <2@x>\r\n <3@x>\r\n"
        "Subject: =?utf-8?q?caf=C3=A9?= and\r\n a long folded subject\r\n"
    )
    return {
        "text": mf.message(plain),
        "alternative": mf.message(mf.multipart("alternative", plain, html)),
        "nested": mf.message(nested),
        "forwarded": mf.message(forwarded),
        "report": mf.message(report),
        "digest": mf.message(digest),
        "calendar": mf.message(mf.multipart("alternative", plain, mf.CALENDAR_ALTERNATIVE)),
        "folded fields": mf.message(plain, headers=mf.HEAD + folded),
        "LF line ends": mf.message(plain).replace(b"\r\n", b"\n"),
        "8-bit text": mf.message(mf.text("plain", "café")),
    }


@pytest.mark.parametrize("name", list(real_world_messages()))
def test_a_message_in_the_shape_real_clients_write_is_returned_as_it_is(name: str) -> None:
    from pyexchangeserver.content.mime import straighten_headers

    raw = real_world_messages()[name]
    assert problems_in(raw) == [], name
    assert straighten_headers(raw) is raw
