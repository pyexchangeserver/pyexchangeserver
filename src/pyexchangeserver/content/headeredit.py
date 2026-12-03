"""Header changes on the header block alone.

A send changes a header or two of a message of megabytes: the identity gate its From and Sender, the
envelope its Bcc and Date and Message-ID, a reply its threading. Each used to parse the WHOLE
message and write it again (``parse_bytes`` and ``as_bytes()``): a whole parse (1.2 x the message),
a whole new copy (1.0 x), and every long header refolded on the way. :func:`edit_headers` makes the
change on the header block. The fields that stay keep their source bytes, the fields it writes are
written as the SMTP policy folds each (what ``as_bytes()`` writes for the same field), and the body
is the source's own bytes behind the new block, never parsed or written again.

Two safeguards keep it as safe as the whole-message way, which a parser reads differently from a
byte splitter (:mod:`~pyexchangeserver.content.headers`):

* **The line ends are made CRLF**, by byte passes, and only when the message is not CRLF
  throughout. A lone CR ends a line for the parser and not for a splitter that looks for ``\\n``:
  ``Subject: hi<CR>Bcc: x`` is two fields to the parser, and it is the parser's reading (the
  envelope's, the stamps') that decides what a message has. ``as_bytes()`` writes every line end as
  CRLF as well, so the whole message was CRLF after any change. The header block is read from the
  first piece of the message made CRLF; the body is made CRLF piece by piece as it is copied behind
  the new block, into a buffer of the size the new message will be, so
  that a message that needs its line ends changed and a stamp is ONE copy and not two (a copy made
  CRLF, and the copy behind the new block).
* **A field is a field where the parser says so.** The block is split the way the standard
  library's feed parser reads it: a line is a header line when it holds a field name (no space
  before the colon: ``Bcc : x`` is not one, and ends the block, as it did for the whole-message
  way) or a continuation; the first line that is neither ends the block, a blank line or not; and
  the fields are removed by the names the parser stored. A line of the block that the parser reads
  as no field at all (a unix-from line, a continuation with no field above it, a line that begins
  with a colon, a ``From`` line past the first) is left out of its fields, and ``as_bytes()`` drops
  it: a message with such a line keeps the whole-message way, byte for byte. (``Bcc : x`` is a
  field to the clients and the other mail servers, RFC 5322 section 4.5; the doors write it
  ``Bcc: x`` before anything reads the message, :func:`~pyexchangeserver.content.mime.
  straighten_headers`, so this edit does not meet it in a message that is sent.)

The edit is then read once more, as the parser reads the new header block: the fields must be the
fields that were asked for, in order, with the fields that stay exactly as they were, and the
fields written parsing to what was set (no Bcc or Resent-Bcc is left; the From and Sender are what
the gate set). If anything differs, the whole message is parsed and written the old way and one
WARNING says so, with no address in it.

What the new way does not do is what the old way did on the way: a long header is not refolded,
``Name:value`` stays as it came, a multipart with no closing boundary does not get one, padding
after a boundary line stays, raw 8-bit header bytes are not turned into ``=?unknown-8bit?`` words.
The fields and values are the same, as the parser reads them; the bytes of a changed message are
not the bytes ``as_bytes()`` made (a decision, not a question).
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO

from .headerguard import SMTP_POLICY, has_header, parse_bytes
from .mime import header_section

logger = logging.getLogger(__name__)

CRLF = b"\r\n"

#: How much of a message is read to find the end of its header block. The ingress limits refuse a
#: block of a quarter of this (``HeaderLimits``); a longer one is left to the whole-message way.
MAX_BLOCK = 1 << 20

#: What the feed parser takes for a line of the header block (``email.feedparser.headerRE``), on
#: bytes: ``From `` (a unix-from line), a field name and its colon (printable ASCII, no space, no
#: colon), or a continuation (a space or a tab first). The first line that is none of these ends the
#: block.
_HEADER_LINE = re.compile(rb"From |[\x21-\x39\x3b-\x7e]*:|[\t ]")


@dataclass(frozen=True, slots=True)
class _Field:
    """One header field of the block: the name the parser stores for it, and the bytes it takes up
    (its first line to its last continuation, line ends included)."""

    name: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _Block:
    """The header block of a CRLF message: its ``fields``, where its header lines ``end`` (the blank
    line, the first line that is not a header line, or the end of the message) and where the
    ``body`` begins (past the blank line when there is one)."""

    fields: tuple[_Field, ...]
    end: int
    body: int


def crlf_endings(raw: bytes) -> bytes:
    """``raw`` with every line end CRLF: a CRLF, a bare LF and a lone CR each end a line, as the
    parser (and the generator of ``as_bytes()``) take them. Three passes at most, none per line."""
    data = raw.replace(b"\r\n", b"\n") if b"\r\n" in raw else raw
    if b"\r" in data:
        data = data.replace(b"\r", b"\n")
    return data.replace(b"\n", CRLF)


def crlf_throughout(raw: bytes) -> bool:
    """Whether every LF and every CR of ``raw`` is half of a CRLF (counts, no copy)."""
    return raw.count(b"\n") == raw.count(CRLF) == raw.count(b"\r")


#: How much of a message that is not CRLF throughout is made CRLF first, to read its header block
#: from (a block is a few KB: a larger piece is tried when the block does not end in this one, up
#: to :data:`_HEAD_BYTES`). The rest of the body is made CRLF as it is copied into the new message
#: (:func:`_joined`), one piece at a time.
_FIRST_HEAD_BYTES = 64 * 1024
#: The longest first piece: the longest block there is (:data:`MAX_BLOCK`) and a line more.
_HEAD_BYTES = MAX_BLOCK + 4096
#: How much of the body is made CRLF at a time.
_PIECE_BYTES = 256 * 1024


def _cut_after_line(raw: bytes, start: int, size: int) -> int:
    """Where a piece of ``raw`` that begins at ``start`` and is about ``size`` bytes long ends: just
    past an LF, so that no CRLF is cut in half (the pieces made CRLF one by one are then the whole
    made CRLF), or at the end of ``raw`` when no LF is left to cut after."""
    found = raw.find(b"\n", start + size)
    return len(raw) if found < 0 else found + 1


def crlf_length(raw: bytes, start: int = 0, end: int | None = None) -> int:
    """``len(crlf_endings(raw[start:end]))``, by counts: every bare LF and every lone CR gains a
    byte, a CRLF is two bytes already. Exact for a piece that begins just past a line end and ends
    just past one (or at the end of ``raw``), so that no CRLF is cut in half."""
    stop = len(raw) if end is None else end
    pairs = raw.count(CRLF, start, stop)
    bare_lf = raw.count(b"\n", start, stop) - pairs
    lone_cr = raw.count(b"\r", start, stop) - pairs
    return stop - start + bare_lf + lone_cr


def write_crlf(out: BinaryIO, raw: bytes, start: int, end: int | None = None) -> None:
    """Write ``raw[start:end]`` made CRLF into ``out``, a piece at a time (:data:`_PIECE_BYTES`,
    cut just past an LF): the bytes of ``crlf_endings(raw[start:end])`` for a piece that begins
    just past a line end and ends just past one (or at the end of ``raw``), without the copy of
    the whole of it that ``crlf_endings`` makes."""
    stop = len(raw) if end is None else end
    at = start
    while at < stop:
        piece = min(_cut_after_line(raw, at, _PIECE_BYTES), stop)
        out.write(crlf_endings(raw[at:piece]))
        at = piece


def _joined(first: bytes, head: memoryview, raw: bytes, cut: int) -> bytes:
    """``first``, ``head`` and ``raw[cut:]`` made CRLF, as ONE message: written in pieces into a
    buffer of the size it will be (one allocation, as ``AttachedFiles._fill`` makes), so that the
    body is copied once, not made CRLF into a copy of its own and then copied again behind the new
    block."""
    size = len(first) + len(head) + crlf_length(raw, cut)
    out = io.BytesIO()
    out.seek(size - 1)
    out.write(b"\0")
    out.seek(0)
    out.write(first)
    out.write(head)
    write_crlf(out, raw, cut)
    if out.tell() != size:  # pragma: no cover - the count above is the length of what is written
        raise RuntimeError("the message was not written to the length that was counted")
    out.truncate()
    return out.getvalue()


def _read_block(data: bytes) -> _Block | None:
    """The header block of ``data`` (CRLF throughout) as the parser reads it, or None when a line of
    it is one the parser leaves out of the fields, or when it runs past :data:`MAX_BLOCK`."""
    fields: list[_Field] = []
    size = len(data)
    pos = 0
    while pos < size:
        if pos >= MAX_BLOCK:
            return None
        if _HEADER_LINE.match(data, pos) is None:
            break  # a blank line, or the first line of a body that has no blank line before it
        eol = data.find(CRLF, pos)
        end = size if eol < 0 else eol + 2
        if data[pos] in (0x20, 0x09):  # a continuation
            if not fields:
                return None  # (the first header line a continuation: the parser drops it)
            last = fields[-1]
            fields[-1] = _Field(last.name, last.start, end)
        elif data.startswith(b"From ", pos):
            return None  # (a unix-from line, or one misplaced: the parser drops it)
        else:
            colon = data.find(b":", pos, end)
            if colon == pos:
                return None  # (no field name: the parser drops it)
            fields.append(_Field(data[pos:colon].decode("ascii"), pos, end))
        pos = end
    return _Block(tuple(fields), pos, pos + len(CRLF) if data.startswith(CRLF, pos) else pos)


def _read_head(raw: bytes) -> tuple[bytes, int, _Block | None]:
    """The header block of ``raw``, which is not CRLF throughout, read from its first piece made
    CRLF: ``(that piece, where in raw it ends, the block)``. The piece is cut just past an LF, so
    it is a prefix of what :func:`crlf_endings` makes of the whole of ``raw``; it ends at the end of
    ``raw`` when ``raw`` is short. A block that does not end inside the piece (it runs to the last
    line of it) is read again from a larger one, up to :data:`_HEAD_BYTES`, where
    :func:`_read_block` has the last word on how long a block may be."""
    size = _FIRST_HEAD_BYTES
    while True:
        end = _cut_after_line(raw, 0, size)
        data = crlf_endings(raw[:end] if end < len(raw) else raw)
        block = _read_block(data)
        if end >= len(raw) or block is None or block.end < len(data) or size >= _HEAD_BYTES:
            return data, end, block
        size = min(size * 8, _HEAD_BYTES)


def has_content(head: Any, name: str) -> bool:
    """Whether ``head`` holds a ``name`` field with something in it. A field that has nothing in
    it says nothing -- an empty one, one of white space only (a fold of it among them), one the
    reader reads as nothing (an empty encoded word, in a field whose value the reader decodes: a
    Message-ID's, an address's) -- and is no field for a send: ``Date:`` is the
    Date a send has not got, ``Message-ID:`` the Message-ID it has not, ``In-Reply-To:`` the
    threading it has not. This is the one place that says so: the
    decisions to stamp a field ask it, and the edit that writes the field replaces what is there
    (:func:`blank_names`)."""
    return any(str(value).strip() for value in head.get_all(name, []))


def blank_names(head: Any, names: Iterable[str]) -> list[str]:
    """The ``names`` (lower-cased, once each) of which ``head`` holds fields and none of them has
    anything in it (:func:`has_content`): what an edit that writes a field of that name replaces,
    where the field that is there would stop it (``ValueError``: at most one Date)."""
    return [
        name
        for name in dict.fromkeys(name.lower() for name in names)
        if head.get_all(name, []) and not has_content(head, name)
    ]


def _whole_message(raw: bytes, removed: Sequence[str], added: Sequence[tuple[str, str]]) -> bytes:
    """What every header change did before the item: the whole message parsed under the SMTP
    policy, the fields deleted and set on the tree, the tree written with ``as_bytes()``. A field
    that is added replaces the fields of its name that have nothing in them
    (:func:`blank_names`)."""
    message = parse_bytes(raw, SMTP_POLICY)
    for name in removed:
        del message[name]
    for name in blank_names(message, (name for name, _ in added)):
        del message[name]
    for name, value in added:
        message[name] = value
    return message.as_bytes()


def _fall_back(
    raw: bytes, removed: Sequence[str], added: Sequence[tuple[str, str]], why: str
) -> bytes:
    """The whole-message way, after a header edit that did not check out. Logs the size and the
    reason, never a header or an address."""
    logger.warning(
        "the header edit of a %d-byte message did not check out (%s): "
        "the message is parsed and written whole instead",
        len(raw),
        why,
    )
    return _whole_message(raw, removed, added)


def _names_present(raw: bytes, names: Iterable[str]) -> bool:
    """Whether the header block of ``raw`` names any of ``names`` as a field."""
    head = parse_bytes(header_section(raw), SMTP_POLICY)
    return any(has_header(head, name) for name in names)


def _fold_added(head: Any, first: int) -> bytes:
    """The fields of ``head`` from the ``first``-th on, written as its policy writes a field: what
    the generator of ``as_bytes()`` writes for each."""
    return b"".join(
        head.policy.fold_binary(name, value) for name, value in list(head.raw_items())[first:]
    )


def _checks_out(head: Any, kept: int, new_block: bytes) -> bool:
    """The header block that was written, read once more: the same fields as ``head`` (the fields
    that stay, then the fields that were added), the fields that stay with the very values they
    had, and each added field reading as what was set."""
    final = parse_bytes(new_block + CRLF, SMTP_POLICY)
    wanted = list(head.raw_items())
    seen = list(final.raw_items())
    if [name for name, _ in seen] != [name for name, _ in wanted]:
        return False
    if seen[:kept] != wanted[:kept]:
        return False
    return all(
        str(final.policy.header_fetch_parse(name, got)) == str(value)
        for (name, value), (_, got) in zip(wanted[kept:], seen[kept:], strict=True)
    )


class _NotShownError(Exception):
    """The header edit did not check out: ``str(self)`` says why. :func:`edit_headers` parses and
    writes the whole message the old way then; :func:`edit_headers_in_one_copy` does not edit."""


def _new_block(
    data: bytes,
    block: _Block,
    cut: list[_Field],
    removed: Sequence[str],
    added: Sequence[tuple[str, str]],
) -> bytes:
    """The header block that ``data``'s ``block`` becomes when the fields named in ``removed`` (the
    ``cut`` ones) are gone and the fields of ``added`` are written last: every line ends in CRLF,
    the fields that stay keep their bytes. ``data`` is the message, or just its header lines.

    :class:`_NotShownError` where the parser's reading of the block is not the scanner's, or the
    new block does not read back as asked. ``ValueError`` as ``message[name] = value`` raises it."""
    # The parser's own reading of the block does the changing, so that what it refuses (a value
    # with a line break, a second Date) is refused as before; the bytes of the fields that stay
    # are the source's.
    head = parse_bytes(data[: block.end] + CRLF, SMTP_POLICY)
    if [name for name, _ in head.raw_items()] != [field.name for field in block.fields]:
        raise _NotShownError("the fields of the block are not the parser's")
    for name in removed:
        del head[name]
    # A field that is added replaces the fields of its name that have nothing in them: they are
    # cut like the ones that were asked for.
    blank = blank_names(head, (name for name, _ in added))
    if blank:
        for name in blank:
            del head[name]
        cut = sorted(
            {*cut, *(field for field in block.fields if field.name.lower() in blank)},
            key=lambda field: field.start,
        )
    for name, value in added:
        head[name] = value
    kept = len(block.fields) - len(cut)
    if len(list(head.raw_items())) != kept + len(added):
        raise _NotShownError("the fields left are not the fields asked for")

    pieces: list[bytes] = []
    at = 0
    for field in cut:
        pieces.append(data[at : field.start])
        at = field.end
    pieces.append(data[at : block.end])
    survivors = b"".join(pieces)
    if survivors and not survivors.endswith(CRLF):
        survivors += CRLF  # (a block with no line end after its last field)
    new_block = survivors + _fold_added(head, kept)
    try:
        sound = _checks_out(head, kept, new_block)
    except Exception:  # noqa: BLE001 - a header block the parser cannot read back is not sound
        sound = False
    if not sound:
        raise _NotShownError("the new block does not read as asked")
    return new_block


def edit_headers(
    raw: bytes,
    *,
    remove: Iterable[str] = (),
    add: Sequence[tuple[str, str]] = (),
) -> bytes:
    """``raw`` with the fields named in ``remove`` gone (every field of each name, in any case) and
    the fields of ``add`` (``(name, value)``) written last in the header block; the new message is
    the new header block and then the body's own bytes.

    The very same object when nothing changes: no field to remove is there, nothing is added and
    the message is CRLF throughout (a rule's redirect needs that, for the original's DKIM
    signature). Otherwise the line ends are CRLF (see the module docstring), the fields that stay
    are the source's to the byte, and the body is the source's, its line ends aside. A message with
    no blank line gets one, as ``as_bytes()`` writes one.

    A field is added as ``message[name] = value`` adds it: ``ValueError`` for a value with a line
    break and for a second field of a name that may be there once (a ``Date`` with something in
    it), just as the whole-message way raised them. The fields of that name that have nothing in
    them (``Date:`` with no value) are no field, and the one that is added replaces them
    (:func:`blank_names`; they raised the ``ValueError`` too, a 500 at
    every door that stamps a Date or a Message-ID).
    """
    removed = tuple(remove)
    added = tuple(add)
    uniform = crlf_throughout(raw)
    if uniform and not removed and not added:
        return raw
    # The header block is read from the first piece of the message made CRLF (all of it when it is
    # CRLF already, or small); the body is made CRLF where it is copied, behind the new block.
    if uniform:
        data, made, block = raw, len(raw), _read_block(raw)
    else:
        data, made, block = _read_head(raw)
    if block is None:
        # A line the parser leaves out of the fields, or a block too long to walk: the whole message
        # is read the old way, unless there is nothing to change.
        if uniform and not added and not _names_present(raw, removed):
            return raw
        return _whole_message(raw, removed, added)
    gone = {name.lower() for name in removed}
    cut = [field for field in block.fields if field.name.lower() in gone]
    if uniform and not cut and not added:
        return raw

    try:
        new_block = _new_block(data, block, cut, removed, added)
    except _NotShownError as why:
        return _fall_back(raw, removed, added, str(why))

    body = memoryview(data)[block.body :]
    if made >= len(raw):
        return b"".join([new_block, CRLF, body])
    return _joined(new_block + CRLF, body, raw, made)


def edit_headers_in_one_copy(
    raw: bytes,
    first: tuple[Iterable[str], Sequence[tuple[str, str]]],
    then: Callable[[Any], tuple[Iterable[str], Sequence[tuple[str, str]]]],
) -> bytes | None:
    """``edit_headers`` of ``edit_headers(raw, remove=first[0], add=first[1])``, made as ONE copy of
    the message: the second edit is made on the header block of the first one's result, and the body
    is copied once behind the last block (a SmartReply's threading stamp
    and the wire message's Bcc strip and stamps were two copies of a message of megabytes).

    ``then`` is given that header block read under the SMTP policy (what a caller of the second edit
    reads its fields from) and answers the ``(remove, add)`` of the second edit. The bytes are the
    bytes of the two edits one after the other: the first result is CRLF throughout (its body made
    CRLF where ``raw`` was not), so the second edit sees what it saw, a message whose header block
    is the first block and whose body it never reads; the header block of the first result closes
    with the blank line that begins the body, and is that message's header section.

    ``None`` where that cannot be shown: either edit would parse and write the whole message the old
    way (a line the parser leaves out of the fields, a block too long to walk, a block that does not
    read back as asked), either edit raises (a value with a line break, a second ``Date``), or the
    first edit changes nothing. The caller then makes the two edits, which fall back and raise as
    they always did."""
    removed1, added1 = tuple(first[0]), tuple(first[1])
    uniform = crlf_throughout(raw)
    if uniform:
        data, made, block = raw, len(raw), _read_block(raw)
    else:
        data, made, block = _read_head(raw)
    if block is None or not added1:
        return None
    try:
        gone = {name.lower() for name in removed1}
        cut = [field for field in block.fields if field.name.lower() in gone]
        first_block = _new_block(data, block, cut, removed1, added1)
        closed = first_block + CRLF  # the header section of the first result
        remove, add = then(parse_bytes(closed, SMTP_POLICY))
        removed2, added2 = tuple(remove), tuple(add)
        second = _read_block(closed)
        if second is None:
            return None
        gone = {name.lower() for name in removed2}
        cut = [field for field in second.fields if field.name.lower() in gone]
        last_block = (
            _new_block(closed, second, cut, removed2, added2) if cut or added2 else first_block
        )
    except Exception:  # noqa: BLE001 - not shown: the caller makes the two edits, which raise as ever
        return None
    body = memoryview(data)[block.body :]
    if made >= len(raw):
        return b"".join([last_block, CRLF, body])
    return _joined(last_block + CRLF, body, raw, made)
