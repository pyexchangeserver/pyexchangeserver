"""Every header block of a message, written as the parser reads it.

**The fault.** The standard library's feed parser decides where a header block ends, and which of
its lines are fields, by rules of its own (``email.feedparser``: ``headerRE``, ``_parsegen``,
``_parse_headers``). Mail clients and other mail servers follow RFC 5322, with the obsolete syntax
it tells a receiver to accept (section 4.5), and each in its own way where the RFC says nothing.
Where the two read a block differently, the server acts on one header block and the people the
message goes to read another: a Bcc that was not enveloped or stripped, an identity gate that passed
the From it read while the recipient's client showed another, a From that DMARC did not check, an
attachment the reader never listed (the parser ends a *part's* header block at
``Content-Disposition : attachment`` and reads a text part with no attachment where a client reads
an attachment), a structure behind ``Content-Type : multipart/mixed`` that the parts limit never
counted. Item 2-28 did it for the first block of a message and the obsolete syntax alone; this
module does it for **every header block of the message, at any depth, and for every shape the two
read differently**.

**The rule** (the project's: the parser's reading is the one reading, and the bytes say it): the
header block is written as the parser reads it, so that any other reader reads the same. A door
does not refuse instead: a refused send stays in a client's Outbox for ever, the Sent copy has to be
what went on the wire, and a message from the internet that is refused is lost for a fault of its
sender's. Per shape of a block (quoted as read: the standard library's ``email.feedparser`` of
Python 3.12, Postfix's ``is_header.c``, ``mime_state.c``, ``cleanup_message.c`` and
``smtp_stream.c`` of its master branch, dkimpy 1.1.8's ``rfc822_parse``, aiosmtplib 5.1.2,
RFC 5322):

* ``obsolete_syntax``: ``Bcc : x``, white space between the name and the colon. The parser reads
  no header line there (``headerRE`` wants the colon at once): the block ends, or, as the first
  line, ``From : x`` is the mbox line. RFC 5322 section 4 says a conformant receiver MUST accept the
  obsolete syntax and section 4.5 that "any amount of white space is allowed before the ':'"
  (``obs-optional``, ``obs-from``); Postfix reads it as the field (``is_header_buf``: "RFC 2822
  Section 4.5"; ``mime_state.c``: "Normalize obsolete 'name space colon' syntax"). dkimpy reads
  none (its name pattern ``([\\x21-\\x7e]+?):`` fails: ``MessageFormatError``). Written: the white
  space is removed (for every block).
* ``stray_line``: a line that is no header line (no colon, or a name with a byte outside
  ``[\\x21-\\x39\\x3b-\\x7e]``: 8-bit, a control byte, NUL or a space) ends the block for the
  parser, and everything from it on is the body (``MissingHeaderBodySeparatorDefect``). Postfix
  ends it there too (``is_header_buf`` is 0 for each), and in the primary block it writes the blank
  line ("Force output of one blank line and jump to the body state",
  ``non_empty_end_of_header_action`` ``fix_quietly``, the default); in a part it only stops reading
  the block, to leave a signature over the part valid. dkimpy raises on it. A client that is
  lenient reads on, and the fields after the line are header fields to it and body text to the
  server: a Bcc not stripped, a second From the identity gate never saw. Written: a blank line
  before the line, in the style of the line before it.
* ``empty_name``: a line that begins with a colon. The parser skips it, and the continuation lines
  under it (``InvalidHeaderDefect``), and reads on; Postfix ends the block there (``:x`` is not a
  header: ``is_header_buf`` 0); dkimpy raises. Written: the line and its continuations are removed.
* ``envelope_line`` and ``misplaced_from``: a ``From `` line (an mbox line). As the first line the
  parser takes it off as the envelope line; later it skips it (``MisplacedEnvelopeHeaderDefect``)
  and reads on, or, as the last line of the block, puts it back as the first line of the body.
  dkimpy skips ``From `` lines wherever they are; Postfix ends the block at the line (the label
  "From x" has a space and a word: not a header). A trace field that a door or the delivery puts
  above a message makes the first line one that is not, so the first line is written too. Removed.
* ``orphan_continuation``: a line that begins with white space and continues no field (the first
  line of the block, or the lines under a line that is skipped). The parser skips it
  (``FirstHeaderLineIsContinuationDefect``); Postfix ends the block (a line that begins with white
  space, with no header above it, is not a header); dkimpy raises ``IndexError`` on a first line
  like that, and inbound mail with one was delivered to the Inbox with ``dmarc=temperror``,
  whatever the policy said (``authenticate_inbound``). Removed.
* ``blank_whitespace_line``: a line of white space only. The parser, Postfix (``mime_state.c``,
  ``IS_SPACE_TAB``) and dkimpy read a continuation; RFC 5322 section 3.2.2 does not allow such a
  line in a folded field, and the obsolete syntax does (section 4.2, ``obs-FWS``). No reader in the
  evidence ends the block at it. Removed all the same: it costs a field some trailing white space,
  and a reader of the current syntax that does read it as a blank line would end the block.
* ``lone_cr``: a carriage return that no line feed follows. A line end to the parser (CR, LF and
  CRLF all end a line: ``BufferedSubFile``); a character of the line to dkimpy
  (``re.split(b"\\r?\\n")``) and to Postfix, which reads up to an LF and strips a CR only in front
  of it (``smtp_get_noexcept``: "We remove bare CR if received before CRLF, and leave it alone
  otherwise") and, by default, turns each stray CR or LF in a record into a space
  (``cleanup_replace_stray_cr_lf``); RFC 5322 allows it as text only (section 2.3,
  ``obs-unstruct``). aiosmtplib writes it CRLF on the wire (``LINE_ENDINGS_REGEX``), so what is
  sent is the parser's reading, not what is stored and signed. Written CRLF in every header block,
  **of a message that is CR throughout too**: a header block that is four lines to the parser is
  one line to the others, and what looks for the blank line to end the block
  (``defang_headers`` did) found none and read the body as a header block. The body is no header
  block: its bytes, its CRs, are as they came. A blank line that was a lone CR ends as the line
  before it does.

A message that has none of the shapes is returned as the very same object, and nothing but these
lines changes in one that has: not the body of any part, not a field, not a byte of a line that is
a field.

**The end of the first block for the readers of a stored message** (:func:`head_end`): a message
that no door has written (stored before, or a draft) is read by readers that find the end of the
block themselves. They find the parser's, that is all: the block ends where the parser ends it, and
the bytes after it are the body's, whatever they look like.

**The structure** is read as the parser reads it: the same boundaries (a line that is exactly
``--boundary``, or ``--boundary--``, with white space after it, at the start of a line, whose
end is CRLF, a lone CR or LF), the same stack of them (a line that ends an outer part ends the part
inside it), the same preamble, epilogue and double boundary lines, a ``multipart/digest`` whose
parts are messages, an embedded ``message/*`` whose own header block follows its parts's, and a
part's ``Content-Type`` is read **after its block is written**, with the parser's own reading of the
field (:func:`~pyexchangeserver.content.headerguard.parse_headers`), so a part whose type is
written ``Content-Type : multipart/mixed`` is the multipart that every client reads, and its parts
are walked. The body of a part that is not a container is never read line by line: the next line
that ends it is found by a search for the boundary strings, which is as fast as the search for a
byte.

**What it does not rewrite.** The block of an embedded ``message/*`` whose transfer encoding is not
7bit, 8bit or binary (RFC 2046 section 5.2.1 allows none; a client that decodes it reads another
text than the parser does, so there is no second reading of its lines to write down), the field
blocks of a ``message/delivery-status`` (RFC 3464: they are not message headers), and everything
after the entity limit, as the reader itself reads no further. A walk that cannot finish (a block
longer than the ingress limit allows, or a line that the window of that limit cuts, more lines to
write than a message within the limits can hold) writes the blocks before the one it could not read
and leaves the rest as it came: the limits refuse such a message.

**The bound.** Memory: a message with nothing to write is not copied (the very object comes back),
and one with something is copied once (the pieces are joined from views of the original), whatever
its size. Time: every byte of the message is searched once. The lines that end a part are found by
one search for all the boundaries that are open, however many: a search for ``LF--`` and ``CR--``
(in C, remembering where it found the next) and a dictionary of the boundaries asked of each line
that begins with two hyphens, so that a message nested to the depth the reader goes to with a body
of megabytes under it is read once and not once for each boundary; a text of many lines that begin
with two hyphens and are no boundary's goes on by one pattern of all of them. The body of a part
that is not a container is never read line by line. The blocks are read line by line only when
they have a shape (a cheap test of each: a few searches of a few KB), and no block is read longer
than the configured header limit (``HeaderLimits.max_bytes``, up to 1 MiB) allows. No recursion:
the stack of parts is a list, and the reader goes as deep as its entity limit
(``HeaderLimits.max_parts``, 500).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum, auto

from .headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_MAX_MIME_PARTS,
    DEFAULT_POLICY,
    HeaderLimits,
    parse_headers,
    transfer_encoding,
)

#: A character of a field name (RFC 5322 section 3.6.8, ``ftext``): printable ASCII but the colon.
_FIELD_NAME = rb"[\x21-\x39\x3b-\x7e]"
#: A line of a header block: what the feed parser takes for one (``email.feedparser.headerRE``: a
#: unix-from line, a field name and its colon, a continuation) and what RFC 5322 section 4.5 adds
#: (a field name, white space and the colon). A line ends in CRLF, a lone CR, a lone LF, or the end
#: of the message.
_HEADER_LINE = (
    rb"(?:From |"
    + _FIELD_NAME
    + rb"*:|[\t ]|"
    + _FIELD_NAME
    + rb"+[\t ]+:)[^\r\n]*(?:\r\n|\r|\n|\Z)"
)
#: The run of them, which the first line that is none of them ends. (Possessive, so that a run of a
#: million lines keeps no state for each.)
_RUN = re.compile(rb"(?:" + _HEADER_LINE + rb")*+")
#: The name of a field in the obsolete syntax at the start of a line, and its colon.
_OBSOLETE = re.compile(rb"(" + _FIELD_NAME + rb"+)[\t ]+(?=:)")
#: A line, with its end.
_LINE = re.compile(rb"([^\r\n]*)(\r\n|\r|\n)?")
#: A character of a line end.
_LINE_END = re.compile(rb"[\r\n]")
#: What a block has that the walk writes (the cheap test that lets a block without any go
#: unread line by line), searched in the lines of the block after the first: a line that begins
#: with a colon, a ``From `` line, a line of white space only, a field in the obsolete syntax, and
#: a carriage return that no line feed follows anywhere.
_DIRTY = re.compile(
    rb"(?:\n|\r(?!\n))(?::|From |[\t ]+(?:\r\n|\r|\n|\Z)|" + _FIELD_NAME + rb"+[\t ]+:)|\r(?!\n)"
)
#: The same for the first line: white space (a continuation of nothing), a colon, an envelope line,
#: a field in the obsolete syntax.
_DIRTY_FIRST = re.compile(rb"\A(?:[\t ]|:|From |" + _FIELD_NAME + rb"+[\t ]+:)")

#: The ``Content-Type`` fields of a block (the first line and the lines folded onto it).
_CONTENT_TYPE = re.compile(
    rb"(?:\A|(?<=[\r\n]))content-type:[^\r\n]*(?:(?:\r\n|\r|\n)[\t ][^\r\n]*)*", re.IGNORECASE
)
#: What a ``Content-Type`` that is a container (or reads as one in a way that needs the parser's own
#: reading of it) has: the words, or an encoded word.
_CONTAINER = re.compile(rb"multipart|message|=\?", re.IGNORECASE)

#: A blank line, whatever its end, for the parser: ``NLCRE.match`` on the line.
_BLANK_START = (0x0D, 0x0A)
#: The transfer encodings that leave the text of a ``message/*`` part as it is.
_PLAIN_ENCODINGS = frozenset({"7bit", "8bit", "binary"})
#: The most lines the walk writes in all (a message within the ingress limits has at most
#: ``max_fields`` x ``max_parts`` fields in its blocks; this is far more than any message that is
#: not refused by them). Past it the walk gives up and the message is left as it came.
_MAX_WRITTEN_LINES = 2_000_000
#: The most blocks the walk reads when the limits say none (``max_parts`` 0) or more than the reader
#: reads: the reader's own (:data:`~pyexchangeserver.content.headerguard.DEFAULT_MAX_MIME_PARTS`).
_MAX_ENTITIES = DEFAULT_MAX_MIME_PARTS
#: The longest block read when the limits say none, or more than this (``edit_headers`` reads none
#: longer: ``headeredit.MAX_BLOCK``).
_MAX_BLOCK_BYTES = 1 << 20
#: How far past the limit a block is read (a line that goes beyond it is the limit's to refuse).
_BLOCK_SLACK = 4096
#: How many lines that begin with two hyphens, and are the lines of no boundary that is open, the
#: search for a boundary line looks at, one by one, before it goes on by a pattern of the lines of
#: all the boundaries that are open (a text of lines like that is read in C).
_NEAR_MISSES = 128
#: What follows a boundary on its line: the two hyphens of the closing line, white space, a line
#: end.
_TAIL = re.compile(rb"(?:--)?[\t ]*(?:\r\n|\r|\n|\Z)")
#: How much of a text the pattern of all the boundaries is asked of at a time: a call is not
#: interrupted, so it is as long as the interpreter is held (a quarter of a MiB of lines like
#: these is some 20 ms).
_WINDOW = 256 * 1024


class _Abandon(Exception):  # noqa: N818 - control flow, not an error
    """The walk cannot finish (see the module docstring): the message is left as it came."""


class _Kind(Enum):
    """What follows the lines of a block that the parser reads."""

    EOF = auto()  # the end of the message
    STOP = auto()  # a line that ends the part (a boundary line of a part that is open)
    BLANK = auto()  # the blank line that ends the block (the parser takes it off)
    STRAY = auto()  # a line that is none of a block's: the body begins with it


@dataclass(slots=True)
class Written:
    """What :func:`straighten` made of a message: ``raw`` (the very object when nothing is written)
    and ``shapes``, how many times each shape was written down, by ``top.<shape>`` (the message's
    own header block) and ``nested.<shape>`` (any other)."""

    raw: bytes
    shapes: Counter[str] = field(default_factory=Counter)


# --------------------------------------------------------------------------- #
# One block
# --------------------------------------------------------------------------- #


def _write_block(
    region: bytes,
    kind: _Kind,
    term: bytes,
    style: bytes,
    shapes: Counter[str],
) -> tuple[bytes, bytes] | None:
    """The block ``region`` (its lines, as the parser reads them) written as the parser reads it:
    ``(its lines, the blank line that ends it)``, where the blank line is ``term`` (``kind`` BLANK)
    or the one the parser reads where it ends the block at a line of the body (``kind`` STRAY,
    written with the line end ``style``: the stray line's own, unless a line is kept before it), and
    nothing for a block that ends in a boundary line or at the end of the message. None when the
    block says it already.

    One pass over the lines, in the order of ``email.feedparser``'s ``_parse_headers``, which keeps
    the state that decides what the lines under a line that is skipped are: nothing. ``shapes``
    counts each line that is not kept as it was. A lone CR that ends a line (or the blank line) is
    written CRLF, in a block of any message, a message that has no LF at all included; a blank line
    that was a lone CR ends as the line before it does."""
    out: list[bytes] = []
    pos = 0
    size = len(region)
    field_open = False  # a field is open: a continuation line continues something
    first = True
    changed = False

    def written(end: bytes) -> bytes:
        nonlocal style, changed
        if end == b"\r":
            shapes["lone_cr"] += 1
            changed = True
            end = b"\r\n"
        style = end or style
        return end

    while pos < size:
        found = _LINE.match(region, pos)
        assert found is not None  # (it matches the empty line)
        text, end = found.group(1), found.group(2) or b""
        pos = found.end()
        if text[:1] in (b" ", b"\t"):
            if not field_open:
                shapes["orphan_continuation"] += 1
                changed = True
            elif not text.strip(b" \t"):
                shapes["blank_whitespace_line"] += 1
                changed = True
            else:
                out.append(text + written(end))
            first = False
            continue
        field_open = False
        marked = _OBSOLETE.match(text)
        if marked is not None:
            text = marked.group(1) + text[marked.end() :]
            shapes["obsolete_syntax"] += 1
            changed = True
        if text.startswith(b"From "):
            shapes["envelope_line" if first else "misplaced_from"] += 1
            changed = True
        elif text.startswith(b":"):
            shapes["empty_name"] += 1
            changed = True
        else:
            out.append(text + written(end))
            field_open = True
        first = False
    blank = b""
    if kind is _Kind.STRAY:
        blank = style
        shapes["stray_line"] += 1
        changed = True
    elif kind is _Kind.BLANK:
        if term == b"\r":
            shapes["lone_cr"] += 1
            changed = True
            blank = style  # (the end of the last line kept; CRLF if no line is)
        else:
            blank = term
    return (b"".join(out), blank) if changed else None


def _may_be_dirty(region: bytes, kind: _Kind, term: bytes) -> bool:
    """Whether a block might have a shape: the cheap test (a few searches of a block of a few KB)
    that lets the block that has none go unread line by line."""
    if kind is _Kind.STRAY or term == b"\r":
        return True
    if _DIRTY_FIRST.match(region) is not None:
        return True
    return _DIRTY.search(region, 1) is not None if region else False


# --------------------------------------------------------------------------- #
# The boundary lines
# --------------------------------------------------------------------------- #


class _Boundary:
    """The lines that end a part: ``--boundary`` or ``--boundary--``, white space, a line end."""

    __slots__ = ("text",)

    def __init__(self, text: bytes | None) -> None:
        #: ``--`` and the boundary; None for one that no line can match (a boundary with a letter
        #: outside ASCII: the parser reads lines as ASCII with surrogates for the other bytes)
        self.text = text

    def matches(self, raw: bytes, at: int) -> bool:
        """Whether the line at ``at`` (a line start) is a line of this boundary."""
        return (
            self.text is not None
            and raw.startswith(self.text, at)
            and _TAIL.match(raw, at + len(self.text)) is not None
        )

    def is_end(self, raw: bytes, at: int) -> bool:
        """Whether the line at ``at``, which :meth:`matches`, is the closing line (``--b--``)."""
        assert self.text is not None
        return raw.startswith(b"--", at + len(self.text))


class _Boundaries:
    """The boundaries of the parts that are open, and the search for the next line of any of them.

    The parser ends a part at a line of the boundary of any part that is open, however deep (RFC
    2046 section 5.1.2: an outer boundary is recognised at any level of nesting). The search is one
    search for all of them, whatever their number: it looks for the lines that begin with two
    hyphens (a search for ``LF--`` and for ``CR--``, in C, that remembers where it found the next:
    the walk only goes forward) and asks of each whether it is a line of a boundary that is open,
    by the text of the line (a dictionary). A message nested to the depth the reader goes to, with
    a body of megabytes under it, is read once, not once for each boundary. A text of many lines
    that begin with two hyphens and are the lines of no boundary is read, past the first
    :data:`_NEAR_MISSES` of them, by one pattern of all the boundaries (in C)."""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.size = len(raw)
        #: the texts of the boundaries that are open, with how many times each is
        self.texts: dict[bytes, int] = {}
        #: the lengths of those texts, with how many each
        self.lengths: dict[int, int] = {}
        #: for ``LF--`` and ``CR--``: where the last search began and the line it found
        self._memo = [(-1, -1), (-1, -1)]

    def push(self, boundary: _Boundary) -> None:
        text = boundary.text
        if text is not None:
            self.texts[text] = self.texts.get(text, 0) + 1
            self.lengths[len(text)] = self.lengths.get(len(text), 0) + 1

    def pop(self, boundary: _Boundary) -> None:
        text = boundary.text
        if text is None:
            return
        if self.texts[text] == 1:
            del self.texts[text]
        else:
            self.texts[text] -= 1
        length = len(text)
        if self.lengths[length] == 1:
            del self.lengths[length]
        else:
            self.lengths[length] -= 1

    # -- the lines that begin with two hyphens

    def _next(self, slot: int, needle: bytes, at: int) -> int:
        began, found = self._memo[slot]
        if began >= 0 and began <= at <= found:
            return found
        hit = self.raw.find(needle, at - 1 if at > 0 else 0)
        found = hit + 1 if hit >= 0 else self.size + 1
        self._memo[slot] = (at, found)
        return found

    def _dashes(self, at: int) -> int:
        """The start of the first line at or after ``at`` (a line start) that begins with two
        hyphens, or -1."""
        if at == 0 and self.raw.startswith(b"--"):
            return 0
        found = min(self._next(0, b"\n--", at), self._next(1, b"\r--", at))
        return found if found <= self.size else -1

    # -- the lines of the boundaries

    def kind(self, at: int, own: _Boundary | None) -> int:
        """1 when the line at ``at`` is a line of a boundary that is open, 2 when it is one of
        ``own`` (the boundary of the multipart whose parts are being read, which is not open until
        a part is) and of no other, 0 when it is none."""
        raw = self.raw
        if self.texts:
            head = raw[at : at + max(self.lengths) + 2]
            for length in self.lengths:
                if head[:length] in self.texts and _TAIL.match(raw, at + length) is not None:
                    return 1
        if own is not None and own.matches(raw, at):
            return 2
        return 0

    def first_line(self, pos: int, last: int, own: _Boundary | None = None) -> tuple[int, bool]:
        """The first line that begins at or after ``pos`` and at or before ``last`` (line starts)
        and is a line of a boundary that is open or of ``own``: ``(where it begins, whether it is
        ``own``'s alone)``, or ``(-1, False)``."""
        if not self.texts and (own is None or own.text is None):
            return -1, False
        at = pos
        for _ in range(_NEAR_MISSES + 1):
            found = self._dashes(at)
            if found < 0 or found > last:
                return -1, False
            kind = self.kind(found, own)
            if kind:
                return found, kind == 2
            at = found + 2
        # (a text full of lines that begin with two hyphens and are no boundary's: by a pattern)
        texts = [*self.texts]
        if own is not None and own.text is not None:
            texts.append(own.text)
        pattern = re.compile(
            rb"(?:\n|\r(?!\n))(?:" + b"|".join(map(re.escape, texts)) + rb")" + _TAIL.pattern
        )
        stop = _line_end(self.raw, last) if last < self.size else self.size
        begin = at - 1
        while True:
            # (a window of the text at a time, ending at a line start: one call of the pattern
            # over megabytes of lines like these is seconds, with the interpreter held)
            end = stop
            if stop - begin > _WINDOW:
                end = min(stop, _line_start(self.raw, begin + _WINDOW))
            hit = pattern.search(self.raw, begin, end)
            if hit is not None:
                found = hit.start() + 1
                if found > last:
                    return -1, False
                return found, self.kind(found, own) == 2
            if end >= stop:
                return -1, False
            begin = end - 1


def _line_end(raw: bytes, at: int) -> int:
    """Where the line that begins at ``at`` ends (past its line end)."""
    found = _LINE.match(raw, at)
    assert found is not None
    return found.end()


def _line_start(raw: bytes, at: int) -> int:
    """The start of the first line that begins at or after ``at`` (the end of ``raw`` if none)."""
    ends = _LINE_END.search(raw, at)
    if ends is None:
        return len(raw)
    return _line_end(raw, ends.start())


def _boundary_of(text: str | None) -> _Boundary | None:
    """The :class:`_Boundary` for the parameter ``boundary`` the parser read (None: no boundary)."""
    if text is None:
        return None
    try:
        return _Boundary(b"--" + text.encode("ascii", "surrogateescape"))
    except UnicodeEncodeError:
        return _Boundary(None)


# --------------------------------------------------------------------------- #
# What a block says of its entity
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Shape:
    """What the parser makes of an entity from its header block: ``main`` (the first half of its
    content type, ``leaf`` for one that holds nothing), whether it is a ``digest`` or a
    ``delivery_status`` block, its ``boundary`` and whether its transfer encoding leaves the text as
    it is."""

    main: str
    digest: bool = False
    delivery_status: bool = False
    boundary: str | None = None
    plain: bool = True


_LEAF = _Shape("leaf")


def _shape_of(block: bytes, default: str) -> _Shape:
    """What the parser's reading of the lines of ``block`` (the block as it is written) makes of the
    entity: its content type (``default`` when it has none the parser can read), its boundary
    and its transfer encoding.

    Read by the parser's own header reader (:func:`parse_headers`, the one policy every reader of
    the server uses) for a block that may be a container; a block whose ``Content-Type`` fields say
    neither ``multipart`` nor ``message`` nor hold an encoded word cannot be one, and an entity with
    no ``Content-Type`` is of the default type."""
    fields = [found.group(0) for found in _CONTENT_TYPE.finditer(block)]
    if not fields:
        if default != "message/rfc822":
            return _LEAF
    elif default != "message/rfc822" and not any(_CONTAINER.search(field) for field in fields):
        return _LEAF
    head = parse_headers(block, DEFAULT_POLICY)
    head.set_default_type(default)
    content_type = head.get_content_type()
    main = content_type.partition("/")[0]
    if main == "multipart":
        return _Shape(
            main,
            digest=content_type == "multipart/digest",
            boundary=head.get_boundary(),
            plain=transfer_encoding(head, "7bit") in _PLAIN_ENCODINGS,
        )
    if main == "message":
        return _Shape(
            main,
            delivery_status=content_type == "message/delivery-status",
            plain=transfer_encoding(head, "7bit") in _PLAIN_ENCODINGS,
        )
    return _LEAF


# --------------------------------------------------------------------------- #
# The walk
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Open:
    """A multipart whose parts are being read."""

    own: _Boundary
    digest: bool
    before_first: bool = True  # still in the preamble: the first boundary line is read twice
    in_part: bool = False  # a part is being read, and the boundary is on the stack


class _Walk:
    """Reads the structure of a message as ``email.feedparser`` does and writes each block."""

    def __init__(self, raw: bytes, limits: HeaderLimits) -> None:
        self.raw = raw
        self.size = len(raw)
        if 0 < limits.max_bytes <= _MAX_BLOCK_BYTES:
            self.cap = limits.max_bytes + _BLOCK_SLACK
        else:
            self.cap = _MAX_BLOCK_BYTES + _BLOCK_SLACK
        self.max_entities = (
            limits.max_parts if 0 < limits.max_parts <= _MAX_ENTITIES else _MAX_ENTITIES
        )
        self.edits: list[tuple[int, int, bytes]] = []
        self.shapes: Counter[str] = Counter()
        #: The boundaries of the parts being read: a line of one ends the part inside it, whatever
        #: the part is.
        self.boundaries = _Boundaries(raw)
        self.entities = 0
        self.lines = 0

    # -- the lines that end a part

    def next_stop(self, pos: int) -> int:
        """Where the part being read ends: the first line at or after ``pos`` that is a boundary
        line of any part that is open (the end of the message if none)."""
        found, _ = self.boundaries.first_line(pos, self.size)
        return self.size if found < 0 else found

    # -- a block

    def block(self, pos: int, default: str, level: str) -> tuple[int, _Shape]:
        """The header block of the entity that begins at ``pos``: read as the parser reads it and
        written, and what it says of the entity. Returns where the body begins and that."""
        raw = self.raw
        limit = min(self.size, pos + self.cap)
        run = _RUN.match(raw, pos, limit)
        assert run is not None
        end = run.end()
        if limit < self.size and (end >= limit or _LINE_END.search(raw, end, limit) is None):
            # (a block longer than the limits let in; or a line the window cut, which is none of a
            # block's now and would be taken for the line that ends it)
            raise _Abandon
        stop = self.boundaries.first_line(pos, end)[0] if self.boundaries.texts else -1
        if stop >= 0:
            end, kind = stop, _Kind.STOP
        elif end >= self.size:
            end, kind = self.size, _Kind.EOF
        else:
            kind = _Kind.BLANK if raw[end] in _BLANK_START else _Kind.STRAY
        region = raw[pos:end]
        term = b""
        after = end
        if kind is _Kind.BLANK:
            after = _line_end(raw, end)
            term = raw[end:after]
        # (a STOP or EOF end writes nothing; STRAY gets its blank line, BLANK keeps its own)
        lines = region
        if _may_be_dirty(region, kind, term):
            self.lines += region.count(b"\n") + region.count(b"\r") + 1
            if self.lines > _MAX_WRITTEN_LINES:
                raise _Abandon
            counted: Counter[str] = Counter()
            style = b"\r\n"
            if kind is _Kind.STRAY:
                # (the blank line ends as the stray line does, unless a line is kept before it)
                stray = _LINE.match(raw, end)
                assert stray is not None
                stray_end = stray.group(2) or b""
                style = (b"\r\n" if stray_end == b"\r" else stray_end) or style
            written = _write_block(region, kind, term, style, counted)
            if written is not None:
                lines, blank = written
                self.edits.append((pos, after, lines + blank))
                for shape, count in counted.items():
                    self.shapes[f"{level}.{shape}"] += count
        # (the lines the parser reads, as written: the blank line that ends the block is no field)
        return after, _shape_of(lines, default)

    # -- the entities

    def run(self) -> None:
        raw = self.raw
        size = self.size
        frames: list[_Open] = []
        pos = 0
        default = "text/plain"
        level = "top"
        state = "entity"
        while True:
            if state == "entity":
                self.entities += 1
                if self.entities > self.max_entities:
                    return  # (the reader reads no further)
                pos, shape = self.block(pos, default, level)
                default, level = "text/plain", "nested"
                if shape.main == "message" and not shape.delivery_status:
                    if shape.plain:
                        continue  # the embedded message's own block is next
                    pos = self.next_stop(pos)
                    state = "return"
                elif shape.main == "multipart":
                    boundary = _boundary_of(shape.boundary)
                    if boundary is None:
                        pos = self.next_stop(pos)  # (no boundary: all of it is text)
                        state = "return"
                    else:
                        frames.append(_Open(boundary, shape.digest))
                        state = "scan"
                else:
                    pos = self.next_stop(pos)
                    state = "return"
            elif state == "scan":
                frame = frames[-1]
                own, ours = self.boundaries.first_line(pos, size, frame.own)
                if not ours:
                    # (the multipart ends at a line that ends an outer part, or at the end)
                    pos = size if own < 0 else own
                    frames.pop()
                    state = "return"
                    continue
                line = _line_end(raw, own)
                if frame.own.is_end(raw, own):
                    pos = self.next_stop(line)  # (the closing line, and the epilogue after it)
                    frames.pop()
                    state = "return"
                    continue
                if frame.before_first:
                    frame.before_first = False  # (the parser reads this line again, as a separator)
                    pos = own
                    continue
                pos = line
                while pos < size and self.boundaries.kind(pos, frame.own) == 2:
                    pos = _line_end(raw, pos)  # (a line of this boundary right after: no part)
                self.boundaries.push(frame.own)
                frame.in_part = True
                default = "message/rfc822" if frame.digest else "text/plain"
                state = "entity"
            else:  # a part (or the multipart that was one) ended at `pos`
                if not frames:
                    return
                frame = frames[-1]
                if frame.in_part:
                    self.boundaries.pop(frame.own)
                    frame.in_part = False
                state = "scan"


def straighten(raw: bytes, limits: HeaderLimits | None = None) -> Written:
    """``raw`` with every header block of the message written as the parser reads it (see the module
    docstring), the very object when nothing is written. Never raises."""
    limits = DEFAULT_LIMITS if limits is None else limits
    walk = _Walk(raw, limits)
    try:
        walk.run()
    except _Abandon:
        pass  # (the blocks before the one that could not be read are written; the rest is as is)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - the walk is no reason to fail a message
        return Written(raw)
    if not walk.edits:
        return Written(raw)
    pieces: list[bytes | memoryview] = []
    view = memoryview(raw)
    at = 0
    for start, end, new in walk.edits:
        pieces.append(view[at:start])
        pieces.append(new)
        at = end
    pieces.append(view[at:])
    return Written(b"".join(pieces), walk.shapes)


def straighten_head(raw: bytes, limits: HeaderLimits | None = None) -> bytes:
    """``raw`` with the header block of the message itself written as the parser reads it (the
    first block of :func:`straighten`, and no more of the structure), the very object when nothing
    is written: for a reader of the head alone."""
    limits = DEFAULT_LIMITS if limits is None else limits
    try:
        walk = _Walk(raw, limits)
        walk.block(0, "text/plain", "top")
    except _Abandon:
        return raw
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - see straighten
        return raw
    if not walk.edits:
        return raw
    ((_, end, new),) = walk.edits
    return b"".join([new, memoryview(raw)[end:]])


#: The lines of a header block as the standard library's parser takes them (``headerRE`` of
#: ``email.feedparser``: a unix-from line, a field name and its colon with no white space before
#: it, a continuation). A line in the obsolete syntax is none of them: the parser ends the block
#: at it. (Possessive, so that a block of a million lines keeps no state for each.)
_PARSER_RUN = re.compile(rb"(?:(?:From |" + _FIELD_NAME + rb"*:|[\t ])[^\r\n]*(?:\r\n|\r|\n|\Z))*+")


def head_end(raw: bytes) -> int:
    """Where the header block of the message itself ends for the standard library's parser: the
    offset of the first line that is not one of the block (its blank line, or a line that is no
    header line), or the length of ``raw``. The block is ``raw[:head_end(raw)]``, line ends of its
    last line included.

    The one reading of where the block ends for the readers of the server that read a message as it
    is stored, a message that no door has written (``defang_headers`` and what decodes a block): a
    message with a blank line that is a lone CR (a message that is CR throughout has no
    ``CRLF CRLF`` or ``LF LF`` in it) or a line that ends the block without being blank has its
    block end where the parser puts it, and no byte of a body is a byte of a block. A ``From ``
    line that is the last line of the block is the first line of the body to the parser, and it is
    here."""
    run = _PARSER_RUN.match(raw)
    assert run is not None  # (it matches nothing, too)
    end = run.end()
    if end:
        last = end  # (where the last line's own line end begins)
        if raw.endswith(b"\r\n", 0, end):
            last -= 2
        elif raw[end - 1] in (10, 13):
            last -= 1
        first = max(raw.rfind(b"\n", 0, last), raw.rfind(b"\r", 0, last)) + 1
        if first and raw.startswith(b"From ", first):
            end = first
    return end
