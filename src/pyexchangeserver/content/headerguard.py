"""Bounded header reading: the cost cap on parsing Internet- and client-supplied MIME headers.

Why this exists. The standard library's header parser
(``email._header_value_parser``, reached through ``policy.default`` / ``policy.SMTP``) is slow and
super-linear on hostile -- and on perfectly ordinary but large -- header values:

* ``Subject: =?utf-8?b?AAAA`` repeated (no separators) is quadratic (``rfc2047_matcher`` scans to
  the end of the value from every ``=?``): 70 KB took 1.2 s, 140 KB 5 s, 40 000 repeats 87 s;
* a plain address list (``a@b.c, `` x 9 000, 64 KB) takes 2.7 s and 256 KB takes 15 s -- the
  parser costs about 60 microseconds per character and is quadratic in places;
* ``To: a.........@b`` (dots), ``Content-Type: text/plain;;;;;`` (semicolons), runs of quotes and
  of ``(`` take minutes at 64 KB, or raise ``RecursionError`` / ``IndexError`` /
  ``AttributeError`` (``Message-ID: <<<`` and ``To: g:a@b.c;g:a@b.c;`` do).

One crafted message could therefore hold a delivery worker -- or, since the regex runs in C with the
GIL held, the whole process -- for minutes. This module is the fix, in two layers:

1. **Limits Exchange itself uses** (:func:`check_header_limits`): the header block may not exceed
   ``MaxHeaderSize`` (Exchange 2016/2019/SE Receive connector default 256 KB; Exchange Online:
   "The current limit is 256 KB. Individual headers are limited to 32KB each", rejected with
   ``552 5.3.4 Header size exceeds fixed maximum size``; [MS-OXSMTP] 3.2.7 HeaderSizeExceeded: reply
   code 552, enhanced status 5.3.4, sent at the end of DATA). Every ingress point refuses an
   oversize header; the limits are configuration values with those defaults. They hold for the
   header block of EVERY entity -- a part, an embedded message -- not only the message's own
   (:func:`check_mime_structure`), and the entity count is the parser's own count.
2. **A bounded parse inside the limit** (:data:`DEFAULT_POLICY`, :data:`SMTP_POLICY`,
   :func:`parse_bytes`): the stdlib parser still reads every header value of up to
   :data:`LINEAR_READ_CHARS` characters (so nothing normal reads differently, and its worst case at
   that size is milliseconds) -- but only :data:`STDLIB_READ_BUDGET` characters of them per
   message, each header once. A longer value, and every value after the budget is spent, is read by
   a linear-time reader here that gives the same text on every well-formed value
   (``tests/mail/test_header_guard.py`` compares the two on generated valid headers, and the whole
   suite has been run with the reader forced on for every header). A header the stdlib cannot read
   at all is read by it too, instead of failing the message. The worst case inside the 256 KB
   limit is a fraction of a second. The MIME structure is bounded likewise
   (:data:`DEFAULT_MAX_MIME_PARTS`).

   The rule the reader is held to: for any input the stdlib reads in time it gives the stdlib's
   result (the same text, the same addresses, the same parameter values); it may differ only
   where the stdlib raises or takes minutes, and then it fails SAFE -- never an identity taken
   for the caller's (:func:`address_header_is_clean`), never a recipient or an attachment silently
   lost, never a CR / LF / NUL in a written header, never an exception into delivery.
   ``tests/mail/test_header_guard_fidelity.py`` pins it. What is left different is a known
   limitation (junk inside ``<>`` is read as an address; ...). "Fails safe" is about
   losing: a DAMAGED address element is read by the stdlib's own parser when the budget allows
   (that is main's reading) and otherwise by its first mailbox, so a recipient main keeps is kept
   -- but the reader can read MORE than main on junk (``a@x.t est`` is ``a@x.test`` to the legacy
   ``getaddresses``, ``a@x.t`` to main; ``\\Alice <a@x.test>`` is a recipient here and not there).
   Identity is the other way round: only a plain list is vouched for.

   The fields of identifiers (:data:`IDENTIFIER_FIELDS`: ``Message-ID``, ``References``, ...) are
   the linear reader's at every length, and are written by it: the stdlib cuts an identifier short
   where it reads one and encodes it where it writes one (:class:`_LinearIdentifiers`).

   The cost: the stdlib reads at most :data:`STDLIB_READ_BUDGET` characters of header values per
   message (about 13 microseconds per character when idle, so at most ~0.4 s idle and a few
   seconds on a loaded machine, whatever the message holds), the linear reader at most
   :data:`LINEAR_READ_BUDGET` (past it a value is read as its first few hundred characters), a
   header field of a stored message is read as its first :data:`FIELD_READ_CHARS`; everything
   else is linear.

Every module that reads or builds MIME with the standard library takes its policy from here
(``tests/mail/test_header_guard.py`` fails on a direct ``email.policy`` import elsewhere in
``src``).
"""

from __future__ import annotations

import base64
import binascii
import bisect
import contextlib
import email.policy as stdlib_policy
import importlib
import io
import logging
import quopri
import re
import secrets
import sys
import urllib.parse
from array import array
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.errors import (
    InvalidBase64CharactersDefect,
    InvalidBase64LengthDefect,
    InvalidBase64PaddingDefect,
    InvalidHeaderDefect,
)
from email.headerregistry import Address, Group, HeaderRegistry
from email.message import EmailMessage, Message
from email.parser import BytesFeedParser, BytesHeaderParser, Parser
from email.policy import Compat32, EmailPolicy
from email.utils import getaddresses
from itertools import accumulate
from types import MappingProxyType
from typing import Any, ClassVar

from .conversation import message_id_tokens

logger = logging.getLogger(__name__)

#: The standard library's input object of the feed parser (the lines it is given, and the
#: predicates that end a part). It has no typeshed stub (see ``_ENCODED_WORDS``).
_FEEDPARSER: Any = importlib.import_module("email.feedparser")
BufferedSubFile: Any = _FEEDPARSER.BufferedSubFile
#: The standard library's generator of a message as bytes, whose private parts (the buffer it
#: writes to, the line end it was given) a leaf that keeps runs of text lines is written with
#: (:class:`_RunsGenerator`).
BytesGenerator: Any = importlib.import_module("email.generator").BytesGenerator

# --------------------------------------------------------------------------- #
# Limits (Exchange's, as configuration defaults)
# --------------------------------------------------------------------------- #

#: Largest header block a message may carry: the whole run of header fields, up to the blank line
#: before the body. Exchange 2016/2019/SE: Receive connector ``MaxHeaderSize`` default 256 KB
#: ("Message size and recipient limits in Exchange Server"); Exchange Online: 256 KB.
DEFAULT_MAX_HEADER_BYTES = 256 * 1024
#: Largest single header field (name, unfolded value and all). Exchange Online: "Individual headers
#: are limited to 32KB each" ("Exchange Online limits", message header size limit).
DEFAULT_MAX_HEADER_FIELD_BYTES = 32 * 1024
#: Most header fields a message may carry. NOT an Exchange limit (Exchange bounds the bytes only):
#: the standard library parses every ``To:`` / ``Cc:`` field of a message separately at roughly
#: 250 microseconds each, so a block of ten thousand tiny fields would cost seconds. A real message
#: has tens of fields (a long relay chain a few hundred).
DEFAULT_MAX_HEADER_FIELDS = 1024

#: Most MIME entities (the message, every part, every embedded message) :func:`parse_bytes` builds.
#: Exchange Online allows 250 attachments / body parts in a multipart message ("Exchange Online
#: limits": file attachments limit, multipart message limit); this counts every entity, containers
#: and bodies included, so it is set to twice that. [MS-OXCMAIL] 4.1.6.2 tells a server to limit
#: nesting depth and entity count to protect itself from stack overflow and heap starvation; the
#: stdlib's own nesting limit (a ``RecursionError`` a few hundred levels down) is treated alike.
DEFAULT_MAX_MIME_PARTS = 500

#: A header value of more than this many characters is read by the linear-time reader (see the
#: module docstring) instead of the standard library's parser. Ordinary headers are far shorter
#: (a subject is a few hundred characters, a recipient list a few dozen); the stdlib parser's
#: super-linear worst case at 512 characters is ~10 ms.
LINEAR_READ_CHARS = 512
#: How many characters of header VALUES the stdlib parser may read for one parsed message
#: (:func:`parse_bytes`): what is read more than once is read once (memoised), and when the budget
#: is spent every further header is read by the linear reader whatever its length -- which gives
#: the same answer on every header main's parser reads in time, so an ordinary message with
#: hundreds of parts reads the same whichever reader a header lands on. The budget bounds the
#: stdlib's worst case: it costs at most ~13 microseconds per character on the hostile 512-character
#: shapes of this module's tests when the box is idle and ~100 under load (17-52 ms per field),
#: i.e. 0.4 s idle, ~3 s under load, for the whole message. A normal message reads 1-3 KB.
STDLIB_READ_BUDGET = 32 * 1024
#: How many characters of header values the LINEAR reader may read for one parsed message
#: (:func:`parse_bytes`), whatever the headers hold: ~5 ms a KB on its worst shape, so a message of
#: part headers and embedded messages cannot hold a thread for minutes. A normal message reads a
#: few KB. Past it a value is read as its first :data:`LINEAR_FLOOR_CHARS` characters.
LINEAR_READ_BUDGET = 1024 * 1024
LINEAR_FLOOR_CHARS = 512
#: The most of one header FIELD that is read from a stored message: Exchange's per-header limit.
#: Ingress refuses a longer one (:class:`HeaderLimits`); a message stored before that limit, or by
#: a path that does not check it, is read as the first 32 KB of the field.
FIELD_READ_CHARS = 32 * 1024
_MEMO_ENTRIES = 4096


class MessageLimitError(ValueError):
    """A message is over one of the limits an ingress enforces (:class:`HeaderLimits`).

    ``what`` names the limit, ``size`` is what was found (a lower bound when the scan stopped at
    the limit) and ``limit`` what is allowed. The text names sizes only -- never message content.
    """

    _NOUNS: ClassVar[dict[str, str]] = {}

    def __init__(self, what: str, size: int, limit: int) -> None:
        self.what = what
        self.size = size
        self.limit = limit
        super().__init__(f"{self._NOUNS[what]} of {size} exceeds the limit of {limit}")


class HeaderLimitError(MessageLimitError):
    """A message's header block is larger than the configured limit: ``what`` is ``"block"`` (the
    whole block), ``"field"`` (one field) or ``"fields"`` (the number of fields)."""

    _NOUNS: ClassVar[dict[str, str]] = {
        "block": "header block",
        "field": "header field",
        "fields": "header field count",
    }


class MimePartsLimitError(MessageLimitError):
    """A message holds more MIME entities than the configured limit (``what`` is ``"parts"``), or
    is nested deeper than the parser goes (``"depth"``)."""

    _NOUNS: ClassVar[dict[str, str]] = {"parts": "MIME entity count", "depth": "MIME nesting"}


#: One line break: CRLF, a bare CR or a bare LF (the feed parser splits on all three). A CR that
#: is followed by an LF is the first half of a CRLF, never a break of its own.
_BREAK = rb"(?:\r\n|\r(?!\n)|\n)"
_BLANK_LINE = re.compile(_BREAK + _BREAK)
_SPLIT_LINES = re.compile(b"(" + _BREAK + b")")


def header_block_end(raw: bytes, *, limit: int | None = None) -> int:
    """The offset where ``raw``'s header block ends (the first blank line), or ``len(raw)``.

    With ``limit`` the scan stops 4 bytes past it, and an offset above ``limit`` is returned (not
    the true end) when no blank line lies inside -- enough to tell a caller the block is over the
    limit without scanning a 32 MB body for a separator that is not there.
    """
    if raw[:1] in (b"\r", b"\n"):
        return 0  # a message that opens with a blank line has no header fields
    stop = sys.maxsize if limit is None else limit + 4
    found = _BLANK_LINE.search(raw, 0, stop)
    if found is not None:
        return found.start()
    return min(len(raw), stop)


def check_header_limits(
    raw: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    max_field_bytes: int = DEFAULT_MAX_HEADER_FIELD_BYTES,
    max_fields: int = DEFAULT_MAX_HEADER_FIELDS,
) -> None:
    """Raise :class:`HeaderLimitError` when ``raw``'s header block is over a limit.

    Linear in the size of the block and independent of the size of the body: the scan looks at no
    more than ``max_bytes`` + 4 bytes. A limit of 0 (or less) switches that check off.
    """
    end = header_block_end(raw, limit=max_bytes if max_bytes > 0 else None)
    if 0 < max_bytes < end:
        raise HeaderLimitError("block", end, max_bytes)
    if end == 0 or (max_field_bytes <= 0 and max_fields <= 0):
        return
    fields = 0
    current = 0
    widest = 0
    # lines and the breaks between them (the capture group keeps each break's own length)
    pieces = _SPLIT_LINES.split(raw[:end])
    pending_break = 0
    for index in range(0, len(pieces), 2):
        line = pieces[index]
        if line[:1] in (b" ", b"\t"):
            current += pending_break + len(line)  # a continuation of the field above
        else:
            fields += 1
            current = len(line)
        widest = max(widest, current)
        pending_break = len(pieces[index + 1]) if index + 1 < len(pieces) else 0
    if 0 < max_field_bytes < widest:
        raise HeaderLimitError("field", widest, max_field_bytes)
    if 0 < max_fields < fields:
        raise HeaderLimitError("fields", fields, max_fields)


@dataclass(frozen=True, slots=True)
class HeaderLimits:
    """The message limits one ingress point enforces (a ``Config`` builds one; the defaults are
    Exchange's): the header block, one header field, the number of header fields -- of the message
    and of every part and embedded message in it -- and the number of MIME entities. A limit of 0
    or less switches that check off."""

    max_bytes: int = DEFAULT_MAX_HEADER_BYTES
    max_field_bytes: int = DEFAULT_MAX_HEADER_FIELD_BYTES
    max_fields: int = DEFAULT_MAX_HEADER_FIELDS
    max_parts: int = DEFAULT_MAX_MIME_PARTS

    @property
    def checks_structure(self) -> bool:
        """Whether :meth:`check` reads the MIME structure at all (it does unless every limit is
        switched off)."""
        return (
            self.max_parts > 0
            or self.max_bytes > 0
            or self.max_field_bytes > 0
            or self.max_fields > 0
        )

    def check_block(self, raw: bytes) -> None:
        """The part of :meth:`check` that reads the bytes of the message's own header block."""
        check_header_limits(
            raw,
            max_bytes=self.max_bytes,
            max_field_bytes=self.max_field_bytes,
            max_fields=self.max_fields,
        )

    def check(self, raw: bytes) -> None:
        """Raise :class:`MessageLimitError` when ``raw`` is over a limit: :class:`HeaderLimitError`
        for the header block, :class:`MimePartsLimitError` for the MIME structure. Nothing else is
        raised, whatever the headers of ``raw`` hold.

        The structure is counted by ``compat32`` (:func:`check_mime_structure`), as it always was.
        ``compat32`` reads a ``Content-Type`` with the standard library's legacy parameter reader,
        which is no total function of a header: a parameter written both ``x*=`` and ``x*0=`` is a
        bare ``TypeError`` out of ``decode_params`` (it sorts ``None`` against a number), and a
        ``boundary*=`` whose charset name holds a NUL a bare ``ValueError`` out of
        ``collapse_rfc2231_value``. A message the check cannot read is no message the server
        cannot, and an exception is no answer to "is it over a limit": it is the answer of one
        reader that has none. The other reader has one: the readers of the server, which read such
        a Content-Type as it is meant (:func:`_assemble`) and count the entities as they read them.
        So where ``compat32`` raises anything but its own refusal, the message is counted by the
        reading that every door makes (:func:`parse_checked`), and what that refuses is refused with
        its error. This is the rule the door itself follows for a message ``compat32`` cannot read
        (:func:`_refused_before`: "what the reader did stands"), and the only place it is made for
        the callers of this method: eas/dataclasses/email.py (a Type 4 draft), smtp/auth.py
        (:func:`~pyexchangeserver.smtp.auth.refuse_oversize_headers`), eas/commands/sendmail.py (a
        retry that is answered 118) and content/mime.py (:func:`~pyexchangeserver.content.mime.
        read_tree`, for a message whose header words were defanged) raised it as a 500 before
        A message ``compat32`` can read is counted as it was: nothing
        else about this check changes."""
        self.check_block(raw)
        if not self.checks_structure:
            return
        try:
            check_mime_structure(raw, self.max_parts, self)
        except (MessageLimitError, MemoryError):
            raise
        except Exception:  # noqa: BLE001 - see above: compat32 has no answer for this message
            logger.debug("compat32 could not read the structure of a message of %d bytes", len(raw))
            # (the tree is let go of at once: only its refusal, if there is one, is wanted)
            parse_checked(raw, self, factory=DecodedMessage)


DEFAULT_LIMITS = HeaderLimits()

#: The SMTP reply for a message whose header block is over a limit, sent at the end of DATA:
#: [MS-OXSMTP] HeaderSizeExceeded ("The SMTP response code MUST be 552 and the enhanced status
#: code MUST be 5.3.4"), RFC 3463 5.3.4 "Message too big for system", with the text Exchange sends.
HEADER_SIZE_REPLY = "552 5.3.4 Header size exceeds fixed maximum size"
#: The reply for a message with more MIME entities than the limit. Exchange refuses a message past
#: its attachment / multipart-part limit (250; "Exchange Online limits") but does not document the
#: reply; RFC 3463 5.6.0 "Other or undefined media error" is the code for a message whose content
#: is the problem and no more specific code fits.
MIME_PARTS_REPLY = "554 5.6.0 MIME structure exceeds the limit"


def limit_reply(error: MessageLimitError) -> str:
    """The SMTP reply that refuses a message for ``error``."""
    return MIME_PARTS_REPLY if isinstance(error, MimePartsLimitError) else HEADER_SIZE_REPLY


# --------------------------------------------------------------------------- #
# The linear-time reader for a header value over LINEAR_READ_CHARS
# --------------------------------------------------------------------------- #

#: ``email._encoded_words`` -- the decoder the stdlib's own parser calls for an RFC 2047 word (no
#: typeshed stub, hence the dynamic import; :mod:`pyexchangeserver.content.mime` does the same).
_ENCODED_WORDS = importlib.import_module("email._encoded_words")
#: An RFC 2047 encoded word. Possessive quantifiers: no backtracking, so a run of ``=?`` starts
#: that never close costs one pass, not one pass per start (the stdlib's ``rfc2047_matcher`` is
#: ``.*?``-based and is what makes ``=?utf-8?b?AAAA`` x N quadratic).
_WORD = re.compile(r"=\?[^?\s]++\?[bBqQ]\?[^?\s]*+\?=")
_WHITESPACE_ONLY = re.compile(r"[ \t\r\n]*+\Z")


def _decode_word(word: str) -> str | None:
    """The text of one encoded word, or None when the stdlib's decoder refuses it."""
    try:
        return str(_ENCODED_WORDS.decode(word)[0])
    except Exception:  # noqa: BLE001 - one hostile word must not fail the header it came in
        return None


def _sanitize(text: str) -> str:
    """``text`` with any raw 8-bit byte (a lone surrogate) as the replacement character, like
    ``email.utils._sanitize`` -- what ``BaseHeader.__new__`` does to every value it builds."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


_BLANKS = " \t"
#: How the stdlib's ``rfc2047_matcher`` begins (``=?charset?q?``): linear here, where the rest of
#: its pattern (``.*?\?=``) is what makes it quadratic -- that part is a ``?=`` anywhere later
#: (``decode_unstructured`` looks for the last ``?=`` of the token with ``rfind``).
_WORD_PREFIX = re.compile(r"=\?[^?]*+\?[qQbB]\?")


_CLOSE = re.compile(r"\?=")
_BLANK = re.compile(r"[ \t]")
#: The longest encoded word read (RFC 2047 allows 75 characters; real mailers write a few hundred).
#: A longer stretch between two ``?=`` is not a word: the stdlib decodes it and pays for the slice
#: and the split at every ``=?`` before it, which is quadratic in a value full of ``=?``.
_MAX_WORD = 8192
_HEX = frozenset("0123456789abcdefABCDEF")


def _word_span(value: str, pos: int, closes: list[int]) -> tuple[str | None, int] | None:
    """``(word, end)``: what the stdlib's ``get_encoded_word`` reads as the encoded word at ``pos``
    (``value[pos:pos+2] == "=?"``) -- the text up to the next ``?=`` anywhere after it, or up to the
    one after that when the first is followed by two hex digits (``=?utf-8?q?=C3``: the ``?=`` after
    the ``q`` is an escape) -- and where it ends; None when there is no ``?=`` at all. ``word`` is
    None for a stretch longer than :data:`_MAX_WORD` (not sliced: nothing real is that long)."""
    index = bisect.bisect_left(closes, pos + 2)
    if index >= len(closes):
        return None
    close = closes[index]
    rest = value[close + 2 : close + 4]
    if (
        len(rest) == 2
        and rest[0] in _HEX
        and rest[1] in _HEX
        and value.count("?", pos + 2, close) < 2
    ):
        index = bisect.bisect_left(closes, close + 2)
        if index >= len(closes):
            end = len(value)
            return (value[pos:] + "?=" if end - pos <= _MAX_WORD else None), end
        close = closes[index]
    end = close + 2
    return (value[pos:end] if end - pos <= _MAX_WORD else None), end


def decode_unstructured(value: str, *, at_word_start: bool = False) -> str:
    """``str(get_unstructured(value))``: ``value`` with each RFC 2047 encoded word decoded.

    A port of the stdlib's loop, in linear time. At the start of a token, the text up to the next
    ``?=`` anywhere after it is one encoded word (``get_encoded_word``): decoded if the decoder
    takes it, else the REST OF THAT TOKEN stays as written. Inside a token that is split at its
    first ``=?`` when a word could be in it. White space between two decoded words is dropped (RFC
    2047 section 6.2); any other text is kept. ``at_word_start`` reads only the words that start a
    token, the way the stdlib reads a quoted string.
    """
    if "=?" not in value:
        return value
    out: list[str] = []
    pos = 0
    size = len(value)
    word_end = -1  # where the last decoded word ended, when it is the last thing written
    pending = ""  # white space seen since then
    closes = [match.start() for match in _CLOSE.finditer(value)]  # every "?=" (bisect: no rescans)
    token_end = -1  # where the white-space-delimited token being read ends (found once per token)
    while pos < size:
        if value[pos] in _BLANKS:
            # a gap: a blank and all the white space after it (``get_fws`` strips it as one)
            end = pos + 1
            while end < size and value[end].isspace():
                end += 1
            pending += value[pos:end]
            pos = end
            continue
        valid = True
        if value.startswith("=?", pos):
            span = _word_span(value, pos, closes)
            if span is not None:
                decoded = _decode_word(span[0]) if span[0] is not None else None
                if decoded is not None:
                    out.append(decoded if word_end >= 0 else pending + decoded)
                    pending = ""
                    word_end = pos = span[1]
                    continue
                valid = False
        if pos >= token_end:
            blank = _BLANK.search(value, pos)
            token_end = blank.start() if blank is not None else size
        cut = token_end - pos
        if valid and not at_word_start:
            # some ``=?charset?q?`` followed later in the token by a ``?=``: the token is split at
            # its first ``=?`` (positions, not slices: the rest of the token is read again next)
            last = value.rfind("?=", pos, token_end)
            if last >= 0 and _WORD_PREFIX.search(value, pos, last) is not None:
                cut = (value.index("=?", pos, token_end) - pos) or cut
        out.append(pending + value[pos : pos + cut])
        pending = ""
        word_end = -1
        pos += cut
    out.append(pending)
    return "".join(out)


#: What the address reader must step over or act on: a quoted string (to its end, or the end of
#: the value), a comment's opening parenthesis, and the characters that structure a list.
_ADDRESS_TOKEN = re.compile(r'"(?:[^"\\]|\\.|\\\Z)*+(?:"|\Z)|[(<>,:;]', re.DOTALL)
_COMMENT_STEP = re.compile(r"\\.|[()]", re.DOTALL)
#: Pairs of private-use characters that bracket a placeholder; the first pair neither of which is in
#: the value is used, so a value that holds one of them literally still reads as it is written.
_SENTINELS = tuple((chr(0xE000 + 2 * i), chr(0xE001 + 2 * i)) for i in range(8))
_PLACEHOLDERS = tuple(re.compile(f"{a}(\\d+){b}") for a, b in _SENTINELS)
#: ``email._header_value_parser.SPECIALS``: a display name holding any of these is quoted.
_SPECIALS = frozenset('()<>@,:;.\\"[]')


def _comment_span(text: str, pos: int) -> tuple[int, bool]:
    """``(end, closed)`` of the comment whose ``(`` is before ``pos``: the offset just past it, and
    whether it was closed (``(len(text), False)`` when it never closes: the stdlib's reading of it
    is a defect, ``end of header inside comment``). Nesting and ``\\`` escapes are honoured; one
    pass, no recursion."""
    depth = 1
    for step in _COMMENT_STEP.finditer(text, pos):
        token = step.group()
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return step.end(), True
    return len(text), False


def _comment_end(text: str, pos: int) -> int:
    """The offset just past the comment whose ``(`` is before ``pos`` (the end of ``text`` when it
    never closes: see :func:`_comment_span`)."""
    return _comment_span(text, pos)[0]


# What an address list element must look like for an IDENTITY to rest on it: one ``addr-spec``, or
# ``[phrase] <addr-spec>`` -- nothing else (RFC 5322 3.4). The stdlib's header parser and its
# legacy ``getaddresses`` read the same junk differently (``"a@b.c"x`` is ``a@b.cx`` to one and
# ``a@b.c`` to the other; ``<a@b.c>,v@y.test[@`` is two addresses to one and one to the other), so
# a list that is not plainly this is never vouched for (see :func:`address_header_is_clean`).
_ATOM = r"[A-Za-z0-9!#$%&'*+\-/=?^_`{|}~\u0080-\ud7ff\uf900-\U0010ffff]++"
_QSTRING = r'"(?:[^"\\]|\\.)*+"'
_ADDR_SPEC = (
    rf"(?:{_ATOM}(?:\.{_ATOM})*+|{_QSTRING})@(?:{_ATOM}(?:\.{_ATOM})*+|\[(?:[^\[\]\\\s]|\\.)*+\])"
)
_PHRASE_WORD = rf"(?:[^\s()<>@\[\]:;,\\\"]++|{_QSTRING})"
_STRICT_MAILBOX = re.compile(
    rf"\s*+(?:{_ADDR_SPEC}|(?:{_PHRASE_WORD}(?:\s++{_PHRASE_WORD})*+\s*+)?<\s*+{_ADDR_SPEC}\s*+>)\s*+",
    re.DOTALL,
)


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


#: Where an encoded word may start: at the start of the text, after a blank, or after other white
#: space (:func:`_after_gap` says whether that white space is a gap).
_WORD_BEGIN = re.compile(r"(?<![^ \t])=\?|(?<=[^\S \t])=\?")
#: What ends an atom (``email._header_value_parser.ATOM_ENDS``): white space and the specials.
_ATOM_END = re.compile(r'[ \t\r\n()<>@,:;.\\"\[\]]')


#: White space inside a decoded encoded word, as the stdlib's ``get_encoded_word`` reads it: a space
#: or a tab starts a ``get_fws`` token, and that token takes EVERY white-space character after it
#: (``str.lstrip``, so a no-break or an em space too) -- a token whose ``value`` is one space.
_WORD_WHITE = re.compile(r"[ \t]\s*")


#: The white space between two encoded words inside a quoted string, up to the second word: the
#: stdlib's ``get_bare_quoted_string`` drops a ``fws`` token that sits between two of them.
_WORD_GAP = re.compile(r"[ \t]\s*(?==\?)")


#: A run of blanks that goes on into other white space (a no-break or an em space), outside a quoted
#: string or a comment. The stdlib's ``get_cfws`` takes the whole run as one gap; the legacy parser,
#: which only knows blanks, would read the rest of it as a word of the name (``John \xa0<j@x.y>``).
#: (``(?<![ \t])``: a run is looked at once, not from each of its blanks.)
_BLANK_RUN = re.compile(r"(?<![ \t])[ \t]++[^\S \t]\s*+")


def _after_gap(text: str, at: int) -> bool:
    """Whether the ``=?`` at ``at``, which follows white space that is not a blank, follows a GAP:
    a run of white space that holds a blank. The stdlib's ``get_fws`` takes a blank and every
    white-space character after it as one gap (``str.lstrip``), so a word starts after
    ``" \\xa0"``; after ``"\\xa0"`` alone the ``=?`` is inside an atom, which is no word."""
    index = at - 1
    while index >= 0 and text[index].isspace():
        if text[index] in _BLANKS:
            return True
        index -= 1
    return False


def _word_value(decoded: str) -> str:
    """``decoded`` as the stdlib's address parser takes its ``value`` OUTSIDE a quoted string: each
    run of white space (see :data:`_WORD_WHITE`) is one space. (A ``fws`` token's ``value`` is
    ``' '``; only ``str()`` of it, which a quoted string and an unstructured header use, is the
    run as it was written.)"""
    return _WORD_WHITE.sub(" ", decoded)


def _swap_words(
    text: str,
    words: list[str],
    opening: str,
    closing: str,
    *,
    fold: bool = False,
    drop_gaps: bool = False,
) -> str:
    """``text`` with each encoded word that starts a word decoded into ``words`` and replaced by a
    placeholder, so the structure is read WITHOUT the decoded text (a decoded comma or quote must
    not split an address) and put back afterwards. A word is what the stdlib's
    ``get_encoded_word`` reads (:func:`_word_span`); one it refuses leaves the rest of its atom as
    written, as ``get_atom`` does.

    ``fold``: the white space inside each decoded word is folded (:func:`_word_value`) -- how the
    stdlib reads a word in a phrase. ``drop_gaps``: the white space between two words is dropped
    (RFC 2047 section 6.2) -- how it reads them inside a quoted string, where it keeps the white
    space INSIDE a word as it is."""
    if "=?" not in text:
        return text
    closes = [match.start() for match in _CLOSE.finditer(text)]
    out: list[str] = []
    copied = 0
    pos = 0
    while True:
        begin = _WORD_BEGIN.search(text, pos)
        if begin is None:
            break
        start = begin.start()
        pos = start + 2
        if start and text[start - 1] not in _BLANKS and not _after_gap(text, start):
            continue
        while True:  # a word, and any word right after it (``get_atom`` reads them in turn)
            span = _word_span(text, start, closes)
            decoded = _decode_word(span[0]) if span is not None and span[0] is not None else None
            if span is None or decoded is None:
                ended = _ATOM_END.search(text, start + 2)
                pos = ended.start() if ended is not None else len(text)
                break
            words.append(_word_value(decoded) if fold else decoded)
            out.append(text[copied:start])
            out.append(f"{opening}{len(words) - 1}{closing}")
            copied = pos = start = span[1]
            if drop_gaps:
                gap = _WORD_GAP.match(text, start)
                if gap is not None:
                    after = _word_span(text, gap.end(), closes)
                    if (
                        after is not None
                        and after[0] is not None
                        and _decode_word(after[0]) is not None
                    ):
                        copied = pos = start = gap.end()  # (the white space is not copied)
            if not text.startswith("=?", start):
                break
    out.append(text[copied:])
    return "".join(out)


def _address_elements(
    value: str, words: list[str], opening: str, closing: str
) -> tuple[list[tuple[str, bool]], bool]:
    """``(elements, closed)``: ``(text, is_group)`` for each element of an address list -- comments
    dropped, encoded words swapped for placeholders (also inside quoted strings, where the stdlib
    decodes them too), split at the commas that separate addresses -- not those inside a quoted
    string, an angle-addr's route, or a group (``Name: a, b;`` is one element) -- and whether every
    comment was closed. One that is not is dropped to the end of the value and nothing of the
    elements says so, while the stdlib's reading of it is a defect (``end of header inside
    comment``): a list with one is not clean. Linear; no recursion."""
    elements: list[tuple[str, bool]] = []
    closed = True
    current: list[str] = []
    pos = 0
    in_angle = in_route = in_group = False
    marked = False  # the element so far holds an "@", "<" or ">" (so a ":" is not a group's)
    while True:
        found = _ADDRESS_TOKEN.search(value, pos)
        plain = _BLANK_RUN.sub(
            " ",
            _swap_words(
                value[pos : found.start()] if found else value[pos:],
                words,
                opening,
                closing,
                fold=True,
            ),
        )
        current.append(plain)
        marked = marked or "@" in plain or "<" in plain or ">" in plain
        if found is None:
            break
        token = found.group()
        pos = found.end()
        mark = token[0]
        if mark == "(":
            pos, ended = _comment_span(value, pos)
            closed = closed and ended
            current.append(" ")
        elif mark == '"':
            if len(token) > 1 and token.endswith('"'):
                token = (
                    '"' + _swap_words(token[1:-1], words, opening, closing, drop_gaps=True) + '"'
                )
            current.append(token)
            marked = marked or "@" in token or "<" in token or ">" in token
        elif mark == "<":
            in_angle = marked = True
            in_route = value[pos : pos + 24].lstrip(" \t").startswith("@")
            current.append(token)
        elif mark == ">":
            in_angle = in_route = False
            marked = True
            current.append(token)
        elif mark == ":":
            if not in_angle and not in_group:
                # a group is "phrase:" -- text with an address or a bracket before the colon is
                # not (``a@b Bcc: c@d`` must not make c@d a recipient)
                in_group = not marked
            current.append(token)
        elif mark == ";":
            current.append(token)
            if in_group:
                elements.append(("".join(current), True))
                current = []
                in_group = marked = False
        elif in_group or in_route:  # ","
            current.append(token)
        else:
            elements.append(("".join(current), False))
            current = []
            in_angle = marked = False
    elements.append(("".join(current), in_group))
    return elements, closed


#: A mailbox at the START of an element: ``[phrase] <addr>`` or a bare ``local@domain`` -- what the
#: stdlib's parser keeps of an element it cannot read to the end.
_BARE_PHRASE = re.compile(r"\s*[^@<>,;:\"()\[\]\\]+\s*")
_ANGLE_FIRST = re.compile(r'\s*(?:"(?:[^"\\]|\\.)*+"|[^<>"@,;:\\]++)?\s*<[^<>]*+>')
_SPEC_FIRST = re.compile(r'\s*[^\s<>,;:()\[\]"\\@]++@[^\s<>,;:()\[\]"\\@]++(?!@)')


_LOCAL_QUOTE_CHARS = frozenset('()<>@,:;\\"[] \t')


_QUOTED_PIECE = re.compile(r'"((?:[^"\\]|\\.)*+)"', re.DOTALL)


def _normalise_address(address: str) -> str:
    """``address`` with its local part written the way the stdlib's ``Address.addr_spec`` writes
    it: quoted pieces are unquoted and joined (``"peter"@x`` is ``peter@x``, ``"a"b@x`` is
    ``ab@x``), and the whole is quoted again only if it holds a character that needs it
    (``"Undisclosed Recipients"@x`` keeps its quotes, and an unquoted ``a b@x`` gets them)."""
    local, at, domain = address.rpartition("@")
    if not at:
        local, domain = address, ""
    # (more than 64 quotes in a local part is junk, and a failed match from each is slow)
    if '"' in local and local.count('"') <= 64:
        local = _QUOTED_PIECE.sub(lambda m: _UNESCAPE.sub(r"\1", m.group(1)), local)
    if not _LOCAL_QUOTE_CHARS.isdisjoint(local):
        local = _quote(local)
    return f"{local}@{domain}" if at else local


def _usable(address: str) -> bool:
    """An address the stdlib's parser would also have kept: a local part and a domain that are not
    empty or made of empty labels, no ``[`` left over from a domain literal that did not parse."""
    if "[" in address or address.startswith("@") or address.endswith("@") or "@@" in address:
        return False
    domain = address.rpartition("@")[2] if "@" in address else ""
    return not domain or not (".." in domain or domain.startswith(".") or domain.endswith("."))


#: Most colons one address-list element may hold for the stdlib's legacy parser to see it. A
#: group has one (a route-addr one more per member); a run of them (``q:<q:<q:<``) is not an
#: address, and that parser is super-linear on it (0.5 s for 32 KB, 2 s for 64 KB).
_MAX_COLONS = 16


_PLAUSIBLE = re.compile(rf"(?:{_ATOM}(?:\.{_ATOM})*+|{_QSTRING})@{_ATOM}(?:\.{_ATOM})*+", re.DOTALL)
#: The longest element handed to the stdlib's own header parser (its worst case at that size is
#: ~10 ms).
ELEMENT_STDLIB_CHARS = 512
#: What one call of the stdlib's parser costs whatever the element (a call is ~100 us): the budget
#: is charged at least this many characters for it.
ELEMENT_COST_FLOOR = 128
_STDLIB_REGISTRY = HeaderRegistry()


def _plausible(address: str) -> bool:
    """Whether ``address`` is a plain ``local@domain``. The legacy ``getaddresses`` hands back
    whatever follows an address too (``a@x.test\\``, ``b@y.test[``), joins ``a@x.t est`` into
    ``a@x.test`` and leaves a local part holding a space unquoted; the stdlib's header parser,
    which is what main reads, does none of that."""
    return _PLAUSIBLE.fullmatch(address) is not None


def _stdlib_pairs(text: str) -> list[tuple[str, str]] | None:
    """The pairs the stdlib's header parser gives for ``text`` -- what main reads -- or None when
    it raises. Only for a short, damaged element, and only within a read budget."""
    try:
        return [(n, a) for n, a in getaddresses([str(_STDLIB_REGISTRY("To", text))]) if a]
    except Exception:  # noqa: BLE001 - IndexError / AttributeError / RecursionError in the parser
        return None


def _element_pairs(
    text: str, is_group: bool, take: Callable[[int], bool] | None = None
) -> list[tuple[str, str]]:
    """The mailboxes of ONE element, read the way the stdlib's own header parser reads them.

    ``getaddresses`` (strict) is exact for a well-formed element. An element it refuses (junk after
    a ``>``, a ``;`` for a ``,``, ``a@b <a@b>``), or reads into something that is not an address
    (``b@y.test[``), is DAMAGED: a short one is read by the stdlib's own parser when ``take`` allows
    the cost, which is by definition what main reads; otherwise its first mailbox is kept (every
    member of a group). Never a whole list lost to one bad element.
    """
    if not text.strip():
        return []
    if text.count(":") > _MAX_COLONS:  # not an address (see _MAX_COLONS)
        return [] if is_group else _first_mailbox(text)
    try:
        strict = getaddresses([text])
    except Exception:  # noqa: BLE001 - the legacy parser is meant not to raise; if it does, lenient
        strict = [("", "")]
    damaged = strict == [("", "")] or not all(_plausible(a) and a in text for _, a in strict if a)
    if (
        damaged
        and len(text) <= ELEMENT_STDLIB_CHARS
        and take is not None
        and take(max(len(text), ELEMENT_COST_FLOOR))
    ):
        main = _stdlib_pairs(text)
        if main is not None:
            return [(name, address) for name, address in main if _usable(address)]
    if strict != [("", "")]:
        pairs = [(name, address) for name, address in strict if address and _usable(address)]
        if len(pairs) == 1 and "@" not in pairs[0][1] and _BARE_PHRASE.fullmatch(text):
            # a phrase with no address in it (``Deal Shopper``): the stdlib reads all of it as
            # a local part
            return [(pairs[0][0], " ".join(text.split()))]
        return pairs
    if is_group:
        try:
            lenient = getaddresses([text], strict=False)
        except Exception:  # noqa: BLE001 - e.g. RecursionError on a run of nested groups
            return []
        return [(name, address) for name, address in lenient if address and _usable(address)]
    return _first_mailbox(text)


def _first_mailbox(text: str) -> list[tuple[str, str]]:
    """The mailbox at the start of ``text`` (``[phrase] <addr>`` or a bare ``local@domain``), as
    the stdlib's parser keeps it of an element it cannot read to the end; [] if there is none."""
    for pattern in (_ANGLE_FIRST, _SPEC_FIRST):
        found = pattern.match(text)
        if found is None:
            continue
        candidates = [found.group()]
        if pattern is _ANGLE_FIRST:  # junk inside the brackets: the first address-spec in them
            inner = _SPEC_FIRST.match(found.group()[found.group().index("<") + 1 : -1])
            if inner is not None:
                candidates.append(inner.group())
        for candidate in candidates:
            try:
                first = getaddresses([candidate])
            except Exception:  # noqa: BLE001 - see above
                continue
            if len(first) == 1 and first[0][1] and _usable(first[0][1]):
                return first
    return []


class _Allowance:
    """A standalone caller's share of the stdlib's parser (a registry has the message's own)."""

    def __init__(self, chars: int = 16 * 1024) -> None:
        self._left = chars

    def __call__(self, size: int) -> bool:
        if size > self._left:
            return False
        self._left -= size
        return True


def read_addresses(
    value: str, take: Callable[[int], bool] | None = None
) -> tuple[list[tuple[str, str]], bool]:
    """``(pairs, clean)``: the ``(display name, address)`` pairs of an RFC 5322 address-list, read
    in linear time the way the stdlib's header parser reads them, and whether the list was CLEAN.

    Comments are dropped, encoded words are decoded AFTER the structure is found (a decoded name
    holding a comma or a quote cannot split an address), groups are listed flat, lone surrogates
    (raw 8-bit bytes) become U+FFFD. A list ``getaddresses`` (strict) reads as it stands, and whose
    comments all close, is clean; one that is read element by element (see :func:`_element_pairs`),
    or has an address dropped, is not -- fine for an envelope or a display, but not something an
    identity can rest on (:func:`address_header_is_clean`). ``take(n)`` says whether n more
    characters of the stdlib's own parser may be spent on damaged elements (default: 16 KB for this
    call).
    """
    pairs, clean, _shape = _read_addresses(value, take)
    return pairs, clean


def _read_addresses(
    value: str, take: Callable[[int], bool] | None = None
) -> tuple[list[tuple[str, str]], bool, list[tuple[str | None, int]]]:
    """:func:`read_addresses`, and the shape of the list: for each element of it the name of the
    group it is (None for a mailbox) and how many of the pairs are its own, in order
    (:attr:`_LinearAddresses.groups`). A group with no member is listed, with none."""
    take = take if take is not None else _Allowance()
    index = next(
        (i for i, (a, b) in enumerate(_SENTINELS) if a not in value and b not in value), None
    )
    if index is None:  # every pair is in the value: an attack on the placeholders, not a header
        for a, b in _SENTINELS:
            value = value.replace(a, "\ufffd").replace(b, "\ufffd")
        index = 0
    opening, closing = _SENTINELS[index]
    words: list[str] = []
    elements, closed = _address_elements(value, words, opening, closing)

    def restore(text: str) -> str:
        if words:
            text = _PLACEHOLDERS[index].sub(lambda m: words[int(m.group(1))], text)
        return _sanitize(text)

    try:
        if any(text.count(":") > _MAX_COLONS for text, _ in elements):
            whole = [("", "")]  # (read element by element: see _MAX_COLONS)
        else:
            whole = getaddresses([", ".join(text for text, _ in elements)])
    except Exception:  # noqa: BLE001 - see _element_pairs
        whole = [("", "")]
    clean = False
    live = [text for text, _ in elements if text.strip()]  # (an empty one holds no address)
    found = [pair for pair in whole if pair[1]]  # (the legacy parser lists a trailing comma too)
    if (
        whole != [("", "")]
        and len(found) == len(live)
        and all(
            _plausible(address) and address in text
            for (_, address), text in zip(found, live, strict=True)
        )
    ):
        pairs = [(name, address) for name, address in found if _usable(address)]
        clean = (
            closed
            and bool(pairs)
            and len(pairs) == len(whole) == len(elements)
            and all(not group and _STRICT_MAILBOX.fullmatch(text) for text, group in elements)
        )
        shape = _whole_shape(elements, len(pairs))
    else:  # (and a phrase with no address in it -- ``Deal Shopper`` -- read element by element)
        pairs = []
        shape = []
        for text, is_group in elements:
            members = _element_pairs(text, is_group, take)
            pairs.extend(members)
            shape.append((_group_name(text) if is_group else None, len(members)))
    return (
        [(restore(name), _normalise_address(restore(address))) for name, address in pairs],
        clean,
        [(None if name is None else restore(name), count) for name, count in shape],
    )


_GROUP_PHRASE = re.compile(r'\s*((?:"(?:[^"\\]|\\.)*+"|[^":])*+):')


def _group_name(element: str) -> str:
    """The name of the group ``element`` is (``Team A: a@x.test, b@x.test;``): the phrase before its
    colon, a quoted string unquoted, as the stdlib's ``Group.display_name``."""
    found = _GROUP_PHRASE.match(element)
    phrase = found.group(1) if found is not None else ""
    return _QUOTED_PIECE.sub(lambda m: _UNESCAPE.sub(r"\1", m.group(1)), phrase).strip()


def _whole_shape(elements: list[tuple[str, bool]], pairs: int) -> list[tuple[str | None, int]]:
    """The shape of a list that ``getaddresses`` read as a whole: a mailbox per pair, where there
    is no group among the elements; else the members of each group as the strict reader counts
    them in its element alone (and every pair a mailbox where those do not add up to the pairs,
    the groups then lost: a list the whole reading and the element by element reading do not
    agree on)."""
    if not any(group for _, group in elements):
        return [(None, 1)] * pairs
    shape: list[tuple[str | None, int]] = []
    for text, is_group in elements:
        if not text.strip() and not is_group:
            continue
        try:
            count = sum(1 for _, address in getaddresses([text]) if address and _usable(address))
        except Exception:  # noqa: BLE001 - the legacy parser is meant not to raise
            return [(None, 1)] * pairs
        shape.append((_group_name(text) if is_group else None, count))
    if sum(count for _, count in shape) != pairs:
        return [(None, 1)] * pairs
    return shape


def address_pairs(value: str) -> list[tuple[str, str]]:
    """The pairs of :func:`read_addresses`."""
    return read_addresses(value)[0]


def address_header_is_clean(header: Any) -> bool:
    """Whether the address header ``header`` can be trusted to say who it names: True for every
    header the stdlib's parser read without calling it invalid (that is the reading everything else
    rests on), and for one the linear reader found well-formed. A header it had to guess at -- junk
    after a ``>``, a ``;`` for a ``,``, an address it dropped -- is not, and an identity check
    (``From`` / ``Sender``) treats it as naming nobody it can vouch for."""
    if isinstance(header, _LinearAddresses):
        return header._clean
    # the stdlib reads ``a@x <b@x>`` as ``a@x`` and logs an InvalidHeaderDefect, where RFC 5322
    # readers and receivers read ``b@x``: a field the parser itself calls invalid is not vouched for
    return not any(
        isinstance(defect, InvalidHeaderDefect) for defect in getattr(header, "defects", ())
    )


def _address_text(pairs: list[tuple[str, str]]) -> str:
    """The canonical text of an address list, the shape ``Address.__str__`` joins with ``, ``."""
    parts = []
    for name, address in pairs:
        if name:
            shown = _quote(name) if not _SPECIALS.isdisjoint(name) else name
            parts.append(f"{shown} <{address}>")
        else:
            parts.append(address)
    return ", ".join(parts)


#: The stdlib's ``ATTRIBUTE_ENDS`` / ``EXTENDED_ATTRIBUTE_ENDS``: what ends a parameter's name, and
#: its (extended) value.
_ATTR = r"[^()<>@,:;\\\"/\[\]?=*'% \t]++"
_EXT_ATTR = r"[^()<>@,:;\\\"/\[\]?=*' \t]++"
_PARAM_SPLIT = re.compile(r'"(?:[^"\\]|\\.|\\\Z)*+(?:"|\Z)|;', re.DOTALL)
_PARAM_VALUE = (
    rf'"(?:[^"\\]|\\.|\\\Z)*+(?:"|\Z)|(?:{_EXT_ATTR})?(?:\'(?:{_ATTR})?\'(?:{_EXT_ATTR})?)?'
)
_PARAM_ITEM = re.compile(
    rf"[ \t]*+(?P<name>{_ATTR})[ \t]*+(?:\*(?P<section>[0-9]++))?(?P<star>\*)?[ \t]*+"
    rf"(?:(?P<eq>=)[ \t]*+(?P<value>{_PARAM_VALUE})?)?",
    re.DOTALL,
)
_UNESCAPE = re.compile(r"\\(.)", re.DOTALL)
_CHARSET_LANG = re.compile(r"(?P<charset>[^']*)'(?P<lang>[^']*)'(?P<text>.*)", re.DOTALL)
_COMMENT_OR_QUOTED = re.compile(r'"(?:[^"\\]|\\.|\\\Z)*+(?:"|\Z)|\(', re.DOTALL)

#: What the linear reader keeps of a long ``Content-Type`` / ``Content-Disposition``. The
#: ``Message`` accessors parse the canonical text again with the legacy ``_parseparam``, which is
#: quadratic in the parameter count and in the semicolons inside a quoted value, so what is handed
#: on is bounded -- by TRUNCATING, never by dropping a parameter: a real header has a handful of
#: parameters (an RFC 2231 file name split into 40-odd segments is the largest), none of them
#: kilobytes long; at these sizes that parser costs a few milliseconds at the worst.
MAX_PARAMETERS = 128
#: The parameters the server acts on: they are kept wherever they are in the header, beyond the
#: caps below (a ``filename`` as the 201st parameter is still the file's name, a ``boundary`` is
#: what makes a message multipart). At most a dozen of them, 2 KB each.
ESSENTIAL_PARAMETERS = frozenset(
    {
        "boundary",
        "charset",
        "name",
        "filename",
        "start",
        "method",
        "format",
        "delsp",
        "micalg",
        "protocol",
        "type",
        "report-type",
    }
)
MAX_PARAMETER_CHARS = 2048
MAX_PARAMETERS_CHARS = 16 * 1024


class _Item:
    """One ``name[*n][*]=value`` as the stdlib's ``Parameter`` token reads it."""

    __slots__ = ("charset", "extended", "section", "value")

    def __init__(self, section: int, extended: bool, value: str, charset: str) -> None:
        self.section = section
        self.extended = extended
        self.value = value
        self.charset = charset


def _strip_comments(text: str) -> str:
    """``text`` with the ``(comments)`` outside quoted strings replaced by a space."""
    if "(" not in text:
        return text
    out: list[str] = []
    pos = 0
    while True:
        found = _COMMENT_OR_QUOTED.search(text, pos)
        if found is None:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos : found.start()])
        if found.group() == "(":
            pos = _comment_end(text, found.end())
            out.append(" ")
        else:
            out.append(found.group())
            pos = found.end()


def _parameter_item(text: str) -> tuple[str, _Item] | None:
    """``(name, item)`` for one parameter's text, or None when it is not a parameter."""
    found = _PARAM_ITEM.match(text)
    if found is None:
        return None
    name = found["name"]
    value = found["value"]
    if found["eq"] is None:
        # no "=": a bare name is a parameter with no value, but only when nothing follows it (the
        # stdlib drops ``name junk``, ``name*`` and ``name*0`` as invalid parameters)
        if found["section"] is None and found["star"] is None and not text[found.end() :].strip():
            return name, _Item(0, False, "", "us-ascii")
        return None
    if not value:  # ``name=`` with no value token after it is an invalid parameter, dropped
        return None
    if not value.startswith('"') and text[found.end() :].startswith("'"):
        return None  # an incomplete ``charset'lang'`` prefix: the stdlib drops the parameter
    section = int(found["section"]) if found["section"] is not None else 0
    extended = found["star"] is not None
    charset = "us-ascii"
    quoted = value.startswith('"')
    if quoted:
        inner = _UNESCAPE.sub(
            r"\1", value[1:-1] if value.endswith('"') and len(value) > 1 else value[1:]
        )
        if extended:
            head = inner.split("'", 1)[0]
            semi = (
                (inner.startswith("'") or ("'" in inner and re.fullmatch(_ATTR, head) is not None))
                if section == 0
                else re.fullmatch(_EXT_ATTR, inner) is not None
            )
            if semi:
                value, quoted = inner, False  # a quoted extended value: read it as the encoded text
        if quoted:
            value = decode_unstructured(inner, at_word_start=True)
    if not quoted and value.startswith("'") and not (extended and section == 0):
        # a plain value that looks like the "'lang'text" tail of an extended one: the stdlib reads
        # it as one and, with no text after the second quote, drops the parameter
        tail = re.fullmatch(r"'[^']*'(?P<text>.+)", value, re.DOTALL)
        if tail is None:
            return None
        value = tail["text"]
    elif not quoted and extended and section == 0:
        split = _CHARSET_LANG.fullmatch(value)
        if split is not None:
            charset = split["charset"] or "us-ascii"
            value = split["text"]
    return name, _Item(section, extended, value, charset)


#: What decoding bytes with a charset NAME a header supplied raises when the name is of no use, and
#: so what reads as "an unknown charset" wherever a header's charset is looked up. A
#: ``LookupError`` is the name no codec has; a ``UnicodeError`` the codec's refusal of
#: the bytes (``utf-7`` on a shift sequence with stray bits, a lone surrogate in the name); and a
#: plain ``ValueError`` is what ``codecs.lookup`` raises for a name with a NUL in it
#: (``embedded null character``), which is neither: ``UnicodeError`` is a ``ValueError``, so this
#: names all three. The one rule, so that no reader of a header meets the third as an exception
#: into delivery: a charset name that cannot be used is a charset name that is not known, and the
#: text reads as it does for one (the raw bytes, escaped).
UNUSABLE_CHARSET: tuple[type[Exception], ...] = (LookupError, ValueError)


def _assemble(parts: list[_Item]) -> str:
    """The value of one parameter from its RFC 2231 sections, as ``MimeParameters.params`` does:
    sorted by section, a gap or a duplicate skipped, each extended section percent-decoded ON ITS
    OWN with the charset of the first (so a character split between sections is put together only
    by the final ``utf-8`` decode of the escaped bytes, exactly as the stdlib's text is). A charset
    name that cannot be used (:data:`UNUSABLE_CHARSET`) reads as an unknown one."""
    parts = sorted(parts, key=lambda item: item.section)
    first = parts[0]
    if not first.extended and len(parts) > 1 and parts[1].section == 0:
        parts = parts[:1]
    pieces: list[str] = []
    expected = 0
    for item in parts[:MAX_PARAMETERS]:
        if item.section != expected and not item.extended:
            continue
        expected += 1
        text = item.value
        if item.extended:
            try:
                raw = urllib.parse.unquote_to_bytes(text)
            except UnicodeEncodeError:
                text = urllib.parse.unquote(text, encoding="latin-1")
            else:
                try:
                    text = raw.decode(first.charset, "surrogateescape")
                except UNUSABLE_CHARSET:
                    # An unknown charset (a name with a NUL in it is one: ``codecs.lookup`` answers
                    # it with a ValueError, not a LookupError), or bytes the codec refuses whatever
                    # the error handler (``utf-7`` on a shift sequence with stray bits is a
                    # UnicodeDecodeError that surrogateescape cannot absorb: its bytes are ASCII):
                    # the raw name, escaped.
                    text = raw.decode("us-ascii", "surrogateescape")
        pieces.append(text)
    return "".join(pieces)


def split_parameters(value: str) -> tuple[str, list[tuple[str, str]]]:
    """``(type, [(name, value), ...])`` of a ``Content-Type`` / ``Content-Disposition`` value, in
    linear time, with the values the stdlib's header parser gives: a quoted value unescaped and its
    encoded words decoded, RFC 2231 sections joined, a duplicate name ignored.

    Over-long input is truncated and parameters past the caps are left out (see
    :data:`MAX_PARAMETERS`), except the essential ones, which are never left out
    (:data:`ESSENTIAL_PARAMETERS`).
    """
    head, semicolon, rest = value.partition(";")
    groups: dict[str, list[_Item]] = {}
    if semicolon:
        segments: list[str] = []
        rest = _strip_comments(rest)
        start = 0
        for token in _PARAM_SPLIT.finditer(rest):
            if token.group() == ";":
                segments.append(rest[start : token.start()])
                start = token.end()
        segments.append(rest[start:])
        for segment in segments:
            found = _parameter_item(segment)
            if found is not None:
                groups.setdefault(found[0], []).append(found[1])
    pairs: list[tuple[str, str]] = []
    kept = 0
    for name, parts in groups.items():
        essential = name.lower() in ESSENTIAL_PARAMETERS
        if not essential and (len(pairs) >= MAX_PARAMETERS or kept > MAX_PARAMETERS_CHARS):
            continue  # (a later parameter may still be an essential one)
        text = _sanitize(_assemble(parts))[:MAX_PARAMETER_CHARS]
        kept += len(name) + len(text)
        pairs.append((name, text))
    return head.strip(), pairs


def _parameters_text(head: str, pairs: list[tuple[str, str]]) -> str:
    """The canonical text: every value quoted, a valueless name bare, like ``MimeParameters``."""
    parts = [head]
    for name, text in pairs:
        parts.append(f"{name}={_quote(text)}" if text else name)
    return "; ".join(parts)


# --------------------------------------------------------------------------- #
# Folding a long header on the way out
# --------------------------------------------------------------------------- #

_TOKENS = re.compile(r"[^ \t]++|[ \t]++")  # (a no-break space is a letter, not a gap)
_LONE_SURROGATE = re.compile("[\udc80-\udcff]")
_FOLD_WORD_BYTES = 45  # 45 bytes -> 60 base64 characters -> a 72-character encoded word


def _encoded_words(run: str, first_bytes: int = _FOLD_WORD_BYTES) -> list[str]:
    """``run`` (text with non-ASCII characters in it) as RFC 2047 encoded words of at most 72
    characters (the first of at most ``first_bytes`` bytes of text, to fit what is left of a
    line). The white space INSIDE the run goes inside the words, where a reader keeps it."""
    if _LONE_SURROGATE.search(run):
        return [run]  # raw 8-bit bytes (a header read from 8-bit mail): leave them as they came
    chunks: list[str] = []
    current = ""
    room = max(first_bytes, 4)
    for char in run:
        if len((current + char).encode("utf-8")) > room:
            chunks.append(current)
            current, room = char, _FOLD_WORD_BYTES
        else:
            current += char
    chunks.append(current)
    return [
        "=?utf-8?b?" + base64.b64encode(chunk.encode("utf-8")).decode("ascii") + "?="
        for chunk in chunks
    ]


_NOT_WIRE = re.compile(r"[\r\n\x00]+")
_NEEDS_ENCODING = re.compile("[^\x00-\x7f\udc80-\udcff]")


def _fold_pieces(
    text: str,
    *,
    utf8: bool,
    limit: int = sys.maxsize,
    wrap_long: bool = False,
    first_room: int = sys.maxsize,
) -> list[tuple[str, str]]:
    """``(white space before, word)`` for each word of ``text``, ready to fold.

    The white space is the run the text has (so a quoted name with two spaces keeps both); the
    first word has a single space, the one after ``Name:``. Each word with non-ASCII characters is
    encoded (unless the policy writes UTF-8); a run of such words with the white space between
    them is ONE stretch of encoded text, because a reader drops the white space between two
    encoded words. With ``wrap_long`` (free text, where a reader joining the pieces is harmless) a
    plain word too long for a line of ``limit`` is cut into encoded words as the stdlib does, so
    no line outgrows the limit; an encoded word is never cut again.
    """
    items: list[tuple[str, str]] = []
    gap = " "
    for token in _TOKENS.findall(text):
        if token[0] in " \t":
            if items:
                gap = token
        else:
            items.append((gap, token))
            gap = " "
    pieces: list[tuple[str, str]] = []
    run: list[tuple[str, str]] = []
    after_word = False  # the last piece is an encoded word

    def encode(gap: str, stretch: str) -> None:
        nonlocal after_word
        if after_word and gap:
            # a reader drops the white space between two encoded words: keep it INSIDE the text
            stretch, gap = gap + stretch, " "
        # the first word of the header: sized to the room left on the line after "Name:"
        first = (first_room - 1 - 12) // 4 * 3 if not pieces else _FOLD_WORD_BYTES
        words = _encoded_words(stretch, first_bytes=first)
        for index, word in enumerate(words):
            pieces.append((gap if index == 0 else " ", word))
        after_word = words[0].startswith("=?utf-8?b?")

    def flush() -> None:
        if run:
            encode(run[0][0], run[0][1] + "".join(space + word for space, word in run[1:]))
            run.clear()

    for space, word in items:
        if wrap_long and word.isascii() and len(word) + 1 > limit and not _WORD.fullmatch(word):
            flush()
            encode(space, word)
        elif utf8 or word.isascii():
            flush()
            pieces.append((space, word))
            after_word = _WORD.fullmatch(word) is not None
        else:
            run.append((space, word))
    flush()
    return pieces


def fold_text(
    name: str,
    text: str,
    *,
    max_line_length: int,
    linesep: str,
    utf8: bool,
    wrap_long: bool = False,
) -> str:
    """``name: text`` wrapped at white space to ``max_line_length``, ending in ``linesep``.

    White space inside the text is kept as it is (a break goes before the last character of a
    run, so unfolding gives the text back); with ``wrap_long`` (free text) a word too long for a
    line is cut into encoded words;
    text with non-ASCII characters is encoded as RFC 2047 words unless the policy writes UTF-8. No
    line break or NUL of ``text`` reaches the result (each run of them is one space), so a value
    can neither end the header block early nor start a header of its own.
    """
    text = _NOT_WIRE.sub(" ", text)
    limit = max_line_length if max_line_length and max_line_length > 0 else sys.maxsize
    label = f"{name}:"
    lines: list[str] = []
    line = label
    pieces = _fold_pieces(
        text, utf8=utf8, limit=limit, wrap_long=wrap_long, first_room=limit - len(label)
    )
    for space, word in pieces:
        if len(line) + len(space) + len(word) > limit and (line != label or wrap_long):
            lines.append(line + space[:-1])
            line = space[-1] + word
        else:
            line += space + word
    lines.append(line)
    return linesep.join(lines) + linesep


#: The most characters a line of a message may have, its line end aside (RFC 5322 section 2.1.1).
_MAX_LINE = 998
#: A word that no line can hold, behind the blank that a folded line begins with.
_OVERLONG_WORD = re.compile(rf"(?<![^ \t])[^ \t]{{{_MAX_LINE},}}+")
#: A word with characters outside ASCII, and an identifier that has none.
_WORD_BEYOND_ASCII = re.compile(r"(?<![^ \t])[!-~]*+[^ \t!-~][^ \t]*+")
_ASCII_IDENTIFIER = re.compile(r"(<[!-;=?-~]+>)")


def fold_identifiers(
    name: str, text: str, *, max_line_length: int, linesep: str, utf8: bool
) -> str:
    """``name: text`` for a field of identifiers, ending in ``linesep``: wrapped at white space
    alone, as the standard library wraps identifiers that fit on a line of ``max_line_length``. One
    that is longer has a line to itself.

    Of a word that no line can hold (:data:`_OVERLONG_WORD`: identifiers with commas and no blanks
    between them, or one made to break a line) what is written is the identifiers in it that a
    line can: a server that holds to the limit would refuse the whole mail for the others. A word
    with characters outside ASCII is no identifier (RFC 5322 section 3.6.4) and is written as in
    any other field (:func:`_fold_pieces`), but not what is an identifier beside it."""
    text = _OVERLONG_WORD.sub(lambda word: " ".join(message_id_tokens(word.group())), text)
    if not utf8:
        text = _WORD_BEYOND_ASCII.sub(
            lambda word: " ".join(filter(None, _ASCII_IDENTIFIER.split(word.group()))), text
        )
    limit = max_line_length if max_line_length and max_line_length > 0 else sys.maxsize
    label = f"{name}:"
    pieces = _fold_pieces(text, utf8=utf8, first_room=limit - len(label))
    whole = "".join(space + word for space, word in pieces)
    if len(whole) <= limit:  # (all of it goes to one line, this one or the next)
        pieces = [(" ", whole[1:])]
    lines: list[str] = []
    line = label
    for space, word in pieces:
        size = len(line) + len(space) + len(word)
        # (a first word that is too long for the next line as well stays behind the name)
        if size > limit and (line != label or len(word) < limit or size > _MAX_LINE):
            lines.append(line + space[:-1])
            line = space[-1] + word
        else:
            line += space + word
    lines.append(line)
    return linesep.join(lines) + linesep


def _address_wire(pairs: list[tuple[str, str]], *, utf8: bool) -> str:
    """An address list as it goes on the wire when it has non-ASCII text in it: the display NAME
    is encoded (or quoted), never the quotes or the address -- folding the whole value as text
    would encode across the quoted string and corrupt the address."""
    parts = []
    for name, address in pairs:
        if not name:
            parts.append(address)
        elif utf8 or name.isascii():
            parts.append(f"{_quote(name) if not _SPECIALS.isdisjoint(name) else name} <{address}>")
        else:
            parts.append(f"{' '.join(_encoded_words(name))} <{address}>")
    return ", ".join(parts)


def _parameters_wire(head: str, pairs: list[tuple[str, str]], *, utf8: bool) -> str:
    """``type; name=value; ...`` for the wire: a value with non-ASCII text goes as an RFC 2231
    ``name*=utf-8''...`` parameter, a plain one quoted when it needs it."""
    parts = [head]
    for name, text in pairs:
        if not text:
            parts.append(name)
        elif utf8 or text.isascii():
            parts.append(f"{name}={_quote(text)}")
        else:
            parts.append(f"{name}*=utf-8''{urllib.parse.quote(text, safe='')}")
    return "; ".join(parts)


# --------------------------------------------------------------------------- #
# Header classes for a value over LINEAR_READ_CHARS
# --------------------------------------------------------------------------- #


def _unfold(value: str) -> str:
    """``value`` without its line breaks, the way ``EmailPolicy.header_fetch_parse`` joins a
    folded field -- an assigned value can still end in a CR / LF."""
    return value.replace("\r", "").replace("\n", "")


class _LinearHeader:
    """Mixin for the headers of the linear reader: ``str`` text and ``fold``. A ``BaseHeader``
    subclass is made from it like the stdlib does. It records NO defect: a defect says the value
    breaks an RFC, and ``email.contentmanager`` refuses a header that has one (a long
    ``Content-Location`` URL must stay a legal value)."""

    max_count: int | None = None
    #: whether the fold may cut a word too long for a line into encoded words (free text only)
    _wrap_long = False

    @classmethod
    def decode(cls, value: str) -> str:
        return decode_unstructured(value)

    @classmethod
    def parse(cls, value: str, kwds: dict[str, Any]) -> None:
        value = _unfold(value)
        cls._fill(value, kwds, cls.decode(value))

    @staticmethod
    def _fill(value: str, kwds: dict[str, Any], decoded: str) -> None:
        kwds["parse_tree"] = None
        kwds["decoded"] = _sanitize(decoded)
        kwds["raw"] = value

    def init(self, name: str, *, raw: str, **kwds: Any) -> None:
        self._raw = raw
        super().init(name, **kwds)  # ty: ignore[unresolved-attribute]

    def _wire(self, *, utf8: bool) -> str:
        """The text the fold lays out: the value as given."""
        return self._raw

    def fold(self, *, policy: EmailPolicy) -> str:
        return fold_text(
            self.name,  # ty: ignore[unresolved-attribute]
            self._wire(utf8=policy.utf8),
            max_line_length=policy.max_line_length or 0,
            linesep=policy.linesep,
            utf8=policy.utf8,
            wrap_long=self._wrap_long,
        )


class _LinearUnstructured(_LinearHeader):
    """Any header with free text (``Subject``, ``Comments``, ``X-*``): encoded words decoded."""

    _wrap_long = True


class _LinearDate(_LinearHeader):
    """A ``Date`` the stdlib could not read at all: the text as written, no ``datetime``."""

    max_count = 1

    @property
    def datetime(self) -> None:
        return None


_HEADER_PARSER = importlib.import_module("email._header_value_parser")
#: What ends a ``token`` for ``Content-Transfer-Encoding`` (``TSPECIALS`` and white space).
_TOKEN_ENDS = frozenset(_HEADER_PARSER.TOKEN_ENDS)


def _decode_words(value: str) -> str:
    """``value`` with the encoded words the stdlib's phrase parser reads decoded, and everything
    between them (white space included) as written."""
    if "=?" not in value:
        return value
    index = next((i for i, (a, b) in enumerate(_SENTINELS) if a not in value and b not in value), 0)
    opening, closing = _SENTINELS[index]
    words: list[str] = []
    swapped = _swap_words(value, words, opening, closing)
    if not words:
        return value
    return _PLACEHOLDERS[index].sub(lambda match: words[int(match.group(1))], swapped)


def _skip_cfws(text: str, pos: int) -> int:
    """The offset after the white space and ``(comments)`` (nested, with ``\\`` escapes) that
    start at ``pos``: one pass, no recursion (the stdlib's ``get_cfws`` recurses per nesting level
    and is quadratic on a long run of them)."""
    size = len(text)
    while pos < size:
        char = text[pos]
        if char in _BLANKS:
            pos += 1
        elif char == "(":
            pos = _comment_end(text, pos + 1)
        else:
            break
    return pos


def transfer_encoding(message: Any, default: str = "") -> str:
    """The transfer encoding of ``message`` as ``Message.get_payload`` reads it: the ``cte`` of the
    header when the field was parsed into a header with one (the standard library of 3.12.16 and
    later does so: comments, blanks, folds and encoded words in the field are understood), else
    the text of the field, stripped and in lower case."""
    cte = message.get("content-transfer-encoding", default)
    if hasattr(cte, "cte"):
        return cte.cte
    return str(cte).strip().lower()


class _LinearTransferEncoding(_LinearHeader):
    """``Content-Transfer-Encoding`` of more than a token's length: its text (the stdlib's own text
    is the whole value, encoded words decoded) and its first token as ``cte``."""

    max_count = 1

    @classmethod
    def parse(cls, value: str, kwds: dict[str, Any]) -> None:
        value = _unfold(value)
        cls._fill(value, kwds, _decode_words(value))
        pos = _skip_cfws(value, 0)
        end = pos
        while end < len(value) and value[end] not in _TOKEN_ENDS:
            end += 1
        kwds["cte"] = _sanitize(value[pos:end].strip().lower()) if end > pos else "7bit"

    def init(self, name: str, *, cte: str, **kwds: Any) -> None:  # ty: ignore[invalid-method-override]
        self._cte = cte
        super().init(name, **kwds)

    @property
    def cte(self) -> str:
        return self._cte


class _LinearMimeVersion(_LinearHeader):
    """``MIME-Version`` of more than a version's length: the text as written, ``major`` / ``minor``
    / ``version`` read the way the stdlib's ``parse_mime_version`` reads them."""

    max_count = 1

    @staticmethod
    def _number(digits: str) -> int | None:
        try:
            return int(digits) if digits.isdigit() else None
        except ValueError:  # (a superscript digit, or more digits than int() takes)
            return None

    @classmethod
    def parse(cls, value: str, kwds: dict[str, Any]) -> None:
        value = _unfold(value)
        cls._fill(value, kwds, value)
        size = len(value)
        pos = _skip_cfws(value, 0)
        start = pos
        while pos < size and value[pos] != "." and value[pos] not in _BLANKS and value[pos] != "(":
            pos += 1
        major = cls._number(value[start:pos])
        pos = _skip_cfws(value, pos)
        minor = None
        if pos < size and value[pos] == ".":
            pos = _skip_cfws(value, pos + 1)
            start = pos
            while pos < size and value[pos] not in _BLANKS and value[pos] != "(":
                pos += 1
            minor = cls._number(value[start:pos]) if pos > start else None
        kwds["major"] = None if minor is None else major
        kwds["minor"] = minor
        kwds["version"] = None if minor is None else f"{major}.{minor}"

    def init(  # ty: ignore[invalid-method-override]
        self,
        name: str,
        *,
        major: int | None,
        minor: int | None,
        version: str | None,
        **kwds: Any,
    ) -> None:
        self._major = major
        self._minor = minor
        self._version = version
        super().init(name, **kwds)

    @property
    def major(self) -> int | None:
        return self._major

    @property
    def minor(self) -> int | None:
        return self._minor

    @property
    def version(self) -> str | None:
        return self._version


class _LinearIdentifiers(_LinearHeader):
    """A field of identifiers (:data:`IDENTIFIER_FIELDS`), whatever its length. Whoever reads one
    compares it with the ids of the messages or files they have, so it must come and go as it is.

    **Read** as the text of the field. The standard library cuts a ``Message-ID`` at the first
    character its grammar does not expect (python/cpython#90550): desktop Outlook's
    ``<...$@jones@example.org>`` became ``<...$@jones>``, which nobody had sent. A word that is an
    encoded word is decoded. They have no place here (RFC 2047 section 5), but this server used to
    write long ids that way, and so do others: the drafts and Sent copies it stored hold them, and
    the answers to those mails quote them. What looks like one inside an identifier is its text.

    **Written** folded at white space alone (:func:`fold_identifiers`). A word that is too long
    for a line of 78 characters is made into encoded words by the standard library
    (python/cpython#79986) and, in free text, by :func:`fold_text`. The ids of Microsoft 365,
    Outlook.com and Amazon SES are all that long, so an answer to such a mail named nothing, and
    started a conversation of its own at the other side."""

    @classmethod
    def decode(cls, value: str) -> str:
        return _NOT_WIRE.sub(" ", decode_unstructured(value, at_word_start=True)).strip()

    def fold(self, *, policy: EmailPolicy) -> str:
        name: str = self.name  # ty: ignore[unresolved-attribute]
        return fold_identifiers(
            name,
            self.decode(self._raw),
            max_line_length=policy.max_line_length or 0,
            linesep=policy.linesep,
            # (a message has to have its own id, so that one goes as it is even beyond ASCII)
            utf8=policy.utf8 or name.lower() == "message-id",
        )


class _LinearContentId(_LinearIdentifiers):
    """The ``Content-ID`` of a part: the text of the mail shows a picture by it. PHPMailer (many
    shops and contact forms) encodes one that is long or beyond ASCII, inside the brackets and in
    several words if it must, ``<=?us-ascii?Q?first?= =?us-ascii?Q?second?=>``, and writes the plain
    one into the text. So every encoded word is decoded, wherever it is."""

    @classmethod
    def decode(cls, value: str) -> str:
        return _NOT_WIRE.sub(" ", decode_unstructured(value)).strip()


class _LinearAddresses(_LinearHeader):
    """An address header (``From``, ``To``, ``Cc``, ``Bcc``, ``Sender``, ``Reply-To``, ...).

    The text is the canonical ``Name <address>, ...`` list (comments dropped, names decoded);
    ``addresses`` and ``groups`` build :class:`~email.headerregistry.Address` and ``Group`` objects
    on demand, as the stdlib's address header has them (``groups`` was missing once, and
    the request of an EWS client that names a From of more than 512 characters met an
    ``AttributeError`` for it, an HTTP 500). A list the reader had to guess at carries a defect, as
    the stdlib's reading of the same junk does: an identity (``ews.access._single_mailbox``) is not
    taken from it.
    """

    @classmethod
    def decode(cls, value: str) -> str:
        return _address_text(address_pairs(value))

    @classmethod
    def parse(cls, value: str, kwds: dict[str, Any]) -> None:
        value = _unfold(value)
        registry = getattr(cls, "_registry", None)
        pairs, clean, shape = _read_addresses(
            value, registry.element_allowance() if registry is not None else None
        )
        cls._fill(value, kwds, _address_text(pairs))
        kwds["pairs"] = pairs
        kwds["clean"] = clean
        kwds["shape"] = shape
        if not clean:
            kwds["defects"].append(InvalidHeaderDefect("an address list read by guesswork"))

    def _wire(self, *, utf8: bool) -> str:
        if _NEEDS_ENCODING.search(self._raw):
            return _address_wire(self._pairs, utf8=utf8)
        return self._raw

    def init(  # ty: ignore[invalid-method-override]
        self,
        name: str,
        *,
        pairs: list[tuple[str, str]],
        clean: bool,
        shape: list[tuple[str | None, int]],
        **kwds: Any,
    ) -> None:
        self._pairs = pairs
        self._clean = clean
        self._shape = shape
        super().init(name, **kwds)

    @staticmethod
    def _address(display_name: str, spec: str) -> Address | None:
        """The address of a pair, from its parts: ``Address(display_name, addr_spec=spec)`` reads
        the spec again with the stdlib's parser, which is quadratic in one address (25 s for a local
        part of 30,000 dots). None for an address the stdlib's own builder refuses: one with no
        ``@`` or no domain (``Address(addr_spec="postmaster")`` is an ``InvalidHeaderDefect``,
        ``"a@"`` an ``IndexError``), which ``Address(local, domain)`` would build without one."""
        local, at, domain = spec.rpartition("@")
        if not at or not domain:
            return None
        if len(local) > 1 and local.startswith('"') and local.endswith('"'):
            local = _UNESCAPE.sub(r"\1", local[1:-1])
        try:
            return Address(display_name, local, domain)
        except (ValueError, IndexError, AttributeError):
            return None

    @property
    def addresses(self) -> tuple[Address, ...]:
        found = (self._address(name, spec) for name, spec in self._pairs)
        return tuple(address for address in found if address is not None)

    @property
    def groups(self) -> tuple[Group, ...]:
        """The list as the stdlib's address header reads it: a group of its own for each mailbox
        (``Group(None, (address,))``) and for each group of the list, with its members."""
        found: list[Group] = []
        at = 0
        for name, count in self._shape:
            members = tuple(
                address
                for address in (self._address(n, spec) for n, spec in self._pairs[at : at + count])
                if address is not None
            )
            at += count
            if name is not None:
                found.append(Group(name, members))
            else:
                found.extend(Group(None, (address,)) for address in members)
        return tuple(found)


class _LinearParameters(_LinearHeader):
    """``Content-Type`` / ``Content-Disposition``: the type and a canonical ``; name="value"`` tail.

    The ``Message`` accessors (``get_content_type``, ``get_param``, ``get_filename``, ...) read
    these through the legacy ``_parseparam`` / ``decode_params``, which the canonical text suits:
    every value is already decoded (RFC 2231 sections joined, encoded words decoded) and quoted,
    as the stdlib's own text is.
    """

    max_count = 1

    @classmethod
    def decode(cls, value: str) -> str:
        head, pairs = split_parameters(value)
        return _parameters_text(head, pairs)

    @classmethod
    def parse(cls, value: str, kwds: dict[str, Any]) -> None:
        value = _unfold(value)
        head, pairs = split_parameters(value)
        cls._fill(value, kwds, _parameters_text(head, pairs))
        kwds["params"] = {_sanitize(n).lower(): v for n, v in pairs}
        kwds["head"] = head
        kwds["pairs"] = pairs

    def init(  # ty: ignore[invalid-method-override]
        self,
        name: str,
        *,
        params: dict[str, str],
        head: str,
        pairs: list[tuple[str, str]],
        **kwds: Any,
    ) -> None:
        self._params = params
        self._head = head
        self._pairs = pairs
        super().init(name, **kwds)

    def _wire(self, *, utf8: bool) -> str:
        if _NEEDS_ENCODING.search(self._raw):
            return _parameters_wire(self._head, self._pairs, utf8=utf8)
        return self._raw

    @property
    def params(self) -> MappingProxyType[str, str]:
        return MappingProxyType(self._params)

    @property
    def content_type(self) -> str:
        head = self._head.lower()
        return head if head.count("/") == 1 else "text/plain"

    @property
    def maintype(self) -> str:
        return self.content_type.split("/")[0]

    @property
    def subtype(self) -> str:
        return self.content_type.split("/")[1]

    @property
    def content_disposition(self) -> str:
        return self._head.lower()


UNREADABLE_ADDRESS = "<unreadable>"


def header_addresses(message: Any, header: str) -> list[str]:
    """Every address of the ``header`` fields of ``message`` -- what an IDENTITY check reads.

    The addresses the stdlib's parser reads (as ever); a field the linear reader had to guess at
    (:func:`address_header_is_clean`) counts as one :data:`UNREADABLE_ADDRESS` instead, so a
    ``From`` / ``Sender`` that is not plainly one clean mailbox is never taken for the caller's.
    """
    values = message.get_all(header, [])
    if all(address_header_is_clean(value) for value in values):
        return [addr for _, addr in getaddresses([str(v) for v in values]) if addr]
    found: list[str] = []
    for value in values:
        if address_header_is_clean(value):
            found.extend(addr for _, addr in getaddresses([str(value)]) if addr)
        else:
            found.append(UNREADABLE_ADDRESS)
    return found


def message_id_cut_short(message: Any) -> str:
    """The ``Message-ID`` of ``message`` as the standard library reads it, which versions up to
    0.1.7 stored: an identifier cut at the first character its grammar does not expect, with the
    blanks and comments behind it. Only to find what those versions stored (a second copy of a
    message comes within hours of the first); :class:`_LinearIdentifiers` reads what was sent."""
    value = next((str(v) for n, v in message.raw_items() if n.lower() == "message-id"), "")
    value = _unfold(value)
    if len(value) <= LINEAR_READ_CHARS:
        with contextlib.suppress(Exception):  # (``<<<`` is an IndexError in the parser)
            return str(_STDLIB_REGISTRY("Message-ID", value))
    return _sanitize(value).strip()


def has_header(message: Any, name: str) -> bool:
    """Whether ``message`` carries a ``name`` field at all, readable or not (no parsing)."""
    lowered = name.lower()
    return any(key.lower() == lowered for key in message)


_ADDRESS_HEADERS = frozenset(
    {
        "sender",
        "resent-sender",
        "to",
        "resent-to",
        "cc",
        "resent-cc",
        "bcc",
        "resent-bcc",
        "from",
        "resent-from",
        "reply-to",
    }
)
_PARAMETER_HEADERS = frozenset({"content-type", "content-disposition"})
#: Headers the stdlib reads cheaply whatever their length (a date that does not parse is not
#: parsed any further): left to it.
_DATE_HEADERS = frozenset({"date", "resent-date", "orig-date"})
_STDLIB_HEADERS = _DATE_HEADERS
#: A version and a transfer encoding are one short token, but the stdlib reads the comments and the
#: text after it too -- quadratically (32 KB of ``(a(b)c)`` took 10 s, and a part's header is not
#: limited to 32 KB): above this many characters they are read by the linear reader.
SHORT_HEADER_CHARS = 64
_SHORT_HEADERS = frozenset({"mime-version", "content-transfer-encoding"})
#: The fields that hold identifiers: of a message (RFC 5322 sections 3.6.4 and 3.6.6, RFC 8098
#: section 3.2.5), of a part (RFC 2045 section 7) and Exchange's of a conversation ([MS-OXCMAIL]
#: 2.2.3.2.8). Read and written by :class:`_LinearIdentifiers` at every length.
IDENTIFIER_FIELDS = frozenset(
    {"message-id", "in-reply-to", "references", "resent-message-id", "original-message-id"}
    | {"content-id", "thread-index"}
)


class BoundedHeaderRegistry(HeaderRegistry):
    """``HeaderRegistry`` that reads a long value with the linear reader (see the module doc).

    A value of at most :data:`LINEAR_READ_CHARS` characters -- every ordinary header -- goes
    through exactly the stdlib class it always did, but for the fields of identifiers
    (:data:`IDENTIFIER_FIELDS`). With a ``budget`` (what :func:`parse_bytes`
    gives each message it parses) the registry also remembers every header it has built (up to
    :data:`_MEMO_ENTRIES` of them: :attr:`forgot` says it ran out of room), so a header read
    twenty times is parsed once, and stops handing values to the stdlib parser once ``budget``
    characters of them have been read.
    """

    def __init__(self, *, budget: int | None = None) -> None:
        super().__init__()
        self._linear_classes: dict[type, type] = {}
        self._budget = budget
        self._linear_budget = LINEAR_READ_BUDGET if budget is not None else None
        self._memo: dict[tuple[str, str], Any] | None = {} if budget is not None else None
        #: A header was read that the memo had no room to remember (:data:`_MEMO_ENTRIES` distinct
        #: values in one parse). The registry gives the same answer to a value read twice only
        #: because it remembers the first; a value it had no room for is read afresh, under the
        #: budgets as they are by then, and the stdlib's reader and the linear reader do not read
        #: every ``Content-Type`` alike (``multipart/=?us-ascii?q?digest?=`` is a digest to the
        #: first and none to the second). :class:`_ShapeCounter` asks an entity again what the
        #: parser asked it, and a parse that forgot is one whose second answer proves nothing.
        self.forgot = False

    def take(self, size: int) -> bool:
        """Spend ``size`` characters of this registry's budget for the stdlib's parser on something
        other than a header value (a damaged address-list element): False when it is spent, and
        always for a registry with no budget of its own (it has nothing to charge: see
        :meth:`element_allowance`)."""
        if self._budget is None or size > self._budget:
            return False
        self._budget -= size
        return True

    def element_allowance(self) -> Callable[[int], bool]:
        """What pays for the stdlib's parser reading the damaged elements of ONE address header.

        A registry with a budget is one message's own (:func:`parse_bytes`): every header of the
        message draws on it, so :meth:`take`. A registry without one (``DEFAULT_POLICY`` /
        ``SMTP_POLICY``, which everything the server composes goes through -- an EWS ``To`` from the
        client's ``EmailAddress`` text, an EAS draft) is shared by every header the process builds
        and has no message to charge, so each header gets an allowance of its own
        (:class:`_Allowance`, 16 KB: a few dozen damaged elements, ~0.2 s at the very worst).
        Charging nothing for an element of at most :data:`ELEMENT_STDLIB_CHARS` characters let
        2000 damaged 400-character elements assigned to one ``To`` take 24 s.
        """
        return self.take if self._budget is not None else _Allowance()

    def _linear(self, name: str, *, failed: bool = False) -> type | None:
        """The linear class for ``name`` -- None for a header the stdlib reads cheaply whatever its
        length (a date, a version, a transfer encoding) unless it ``failed`` to read this one."""
        lowered = name.lower()
        if lowered in _STDLIB_HEADERS and not failed:
            return None
        if lowered in _ADDRESS_HEADERS:
            kind: type = _LinearAddresses
        elif lowered in _PARAMETER_HEADERS:
            kind = _LinearParameters
        elif lowered in IDENTIFIER_FIELDS:
            kind = _LinearContentId if lowered == "content-id" else _LinearIdentifiers
        elif lowered in _DATE_HEADERS:
            kind = _LinearDate
        elif lowered == "mime-version":
            kind = _LinearMimeVersion
        elif lowered == "content-transfer-encoding":
            kind = _LinearTransferEncoding
        else:
            kind = _LinearUnstructured
        made = self._linear_classes.get(kind)
        if made is None:
            made = type("_" + kind.__name__, (kind, self.base_class), {"_registry": self})
            self._linear_classes[kind] = made
        return made

    def __call__(self, name: str, value: Any) -> Any:
        if not isinstance(value, str):
            return super().__call__(name, value)
        memo = self._memo
        if memo is None:
            return self._read(name, value)
        key = (name.lower(), value)
        header = memo.get(key)
        if header is None:
            header = self._read(name, value)
            if len(memo) < _MEMO_ENTRIES:
                memo[key] = header
            else:
                self.forgot = True
        return header

    def _read(self, name: str, value: str) -> Any:
        made = self._linear(name)
        size = len(value)
        threshold = LINEAR_READ_CHARS
        if name.lower() in _SHORT_HEADERS:
            threshold = min(threshold, SHORT_HEADER_CHARS)
        elif name.lower() in IDENTIFIER_FIELDS:
            threshold = -1
        if made is not None and (
            size > threshold or (self._budget is not None and size > self._budget)
        ):
            if self._linear_budget is not None:
                value = value[: max(self._linear_budget, LINEAR_FLOOR_CHARS)]
                self._linear_budget = max(0, self._linear_budget - len(value))
            return made(name, value)
        if made is not None and self._budget is not None:
            self._budget -= size
        try:
            return super().__call__(name, value)
        except Exception:  # noqa: BLE001 - see below
            # The stdlib's header parsers are meant to record defects and never raise, yet
            # ``Message-ID: <<<`` is an IndexError, ``To: g:a@b.c;g:a@b.c;`` an AttributeError and a
            # thousand nested comments (in a ``To``, a ``Content-Type``, a ``Content-Transfer-
            # Encoding``) a RecursionError. A header the stdlib cannot read is read by the linear
            # reader instead of failing the message that carries it.
            failed = self._linear(name, failed=True)
            assert failed is not None
            return failed(name, value)


#: What ``str.splitlines`` takes for the end of a line and a header field may nevertheless hold:
#: VT, FF, FS, GS, RS (raw bytes of the wire) and NEL, LS, PS (decoded text). The parser reads them
#: as text; the standard library's writer cuts a field there.
_SPLITLINES_ONLY = re.compile("[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+")


class _MultipartAsWritten(BytesGenerator):
    """The standard library's ``BytesGenerator``, with a multipart that has no boundary written
    as it was received.

    The parser keeps the text of such a multipart (a defect, ``NoBoundaryInMultipartDefect``) as
    the payload of an entity that is not a list, and the generator writes it with
    ``msg.get_payload()``, which turns every raw 8-bit byte of it into U+FFFD (it decodes the
    bytes with the entity's ``charset``, ``ascii`` when it has none, and replaces what it cannot):
    ``write`` then cannot encode the text, a ``UnicodeEncodeError`` out of any reader that writes
    the message out (the attachment of a forwarded message, ports 25 and 587, an EAS Type 4
    draft). The payload is written itself: the parser's text, whose surrogates are the bytes."""

    def _handle_multipart(self, msg: Any) -> None:
        payload = msg._payload
        if isinstance(payload, str) and not getattr(msg, "_released", False):
            if getattr(
                msg, "_text_pending", False
            ):  # (a lean tree's tokens: the text they stand for)
                msg._expand_text()
                payload = msg._payload
            self.write(payload)
            return
        super()._handle_multipart(msg)


class _WritableMessage(EmailMessage):
    """The entity of every parse of the server: ``EmailMessage``, written out by
    :class:`_MultipartAsWritten`, and with a ``get_body`` that a multipart with no boundary does
    not break."""

    def _find_body(self, part: Any, preferencelist: Any) -> Any:
        """``get_body``'s search, which takes the text of a ``multipart/related`` with no boundary
        (a string for a payload) for its list of parts and asks its first character for its
        disposition: an ``AttributeError`` out of the web's read of a draft and of ``reparse-mail``.
        Such a multipart has no part to look in."""
        if part.get_content_maintype() == "multipart" and isinstance(part._payload, str):
            if part.is_attachment():
                return
            if part.get_content_subtype() == "related" and "related" in preferencelist:
                yield (preferencelist.index("related"), part)
            return
        yield from super()._find_body(part, preferencelist)  # ty: ignore[unresolved-attribute]

    def get_payload(self, i: Any = None, decode: bool = False) -> Any:
        """``Message.get_payload``, whose decode of a uuencoded text is the bounded one
        (:func:`_uudecode`) wherever it is asked for, a lean leaf or not."""
        payload = self._payload  # ty: ignore[unresolved-attribute]
        if (
            decode
            and i is None
            and STREAMING_UU
            and isinstance(payload, str)
            and transfer_encoding(self) in _UUENCODINGS
        ):
            try:
                text = payload.encode("ascii", "surrogateescape")
            except UnicodeError:
                text = payload.encode("raw-unicode-escape")
            # (not ``_uudecoded``: the self-test compares that with the decode of a tree like this)
            try:
                return _uudecode(text)
            except ValueError:
                return text
        return super().get_payload(i, decode)

    def as_bytes(self, unixfrom: bool = False, policy: Any = None) -> bytes:
        policy = self.policy if policy is None else policy
        out = io.BytesIO()
        _MultipartAsWritten(out, mangle_from_=False, policy=policy).flatten(self, unixfrom=unixfrom)
        return out.getvalue()


#: ``email.policy.default`` / ``email.policy.SMTP`` with the bounded header reader. Every
#: ``message_from_bytes`` / ``EmailMessage()`` in the server takes one of these.
class _BoundedEmailPolicy(EmailPolicy):
    """``EmailPolicy`` that stores no more than :data:`FIELD_READ_CHARS` characters of a header
    field it reads, and writes every field it was given.

    **A field with a VT, FF or the like in it is written**. ``EmailPolicy._fold``
    cuts the stored text of a field with ``str.splitlines()`` and joins the lines with the line
    end, and ``splitlines`` also cuts at VT, FF, FS, GS and RS, which the parser reads as text:
    the field then holds a line end that is followed by no white space, and the generator refuses
    it (``HeaderWriteError: folded header contains newline``), at every door that writes a message
    it has read (the attachment of a forwarded message: 5 of 800 of the review's messages, an EAS
    Type 4 draft). Such a character is written as the space it reads as everywhere else a field
    holds a line break (:func:`defang_headers`, :func:`header_safe`: one space for a run).

    **So is a line break the written field would hold** (the same refusal from a second source):
    a field that is refolded (it is long, or has 8-bit text) is read by its header class and
    written from what it decoded, and a CR or LF that an RFC 2231 value (``%0D%0A``) or an encoded
    word decoded to is written in the quoted string it stood in, with no white space after it. Each
    line end of the written field that is not a fold is one space."""

    def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
        name, value = super().header_source_parse(sourcelines)
        return name, value[:FIELD_READ_CHARS]

    def fold(self, name: str, value: str) -> str:
        value = _written_as_text(value)
        if self._utf8_source(value):
            return _folded_whole(self._as_received(name, value), self.linesep)
        try:
            folded = super().fold(name, value)
        except UnicodeError:  # see _as_received
            folded = self._as_received(name, value)
        return _folded_whole(folded, self.linesep)

    def fold_binary(self, name: str, value: str) -> bytes:
        value = _written_as_text(value)
        if self._utf8_source(value):
            received = self._as_received(name, value).encode("utf-8", "surrogateescape")
            return _folded_whole(received, self.linesep.encode())
        try:
            folded = super().fold_binary(name, value)
        except UnicodeError:  # see _as_received
            folded = self._as_received(name, value).encode("utf-8", "surrogateescape")
        return _folded_whole(folded, self.linesep.encode())

    def _utf8_source(self, value: Any) -> bool:  # noqa: ANN401
        """Whether ``value`` is a field as it was read (not one a header class folds) whose raw
        bytes are UTF-8 (RFC 6532: an internationalised header), to be written under a policy that
        is not ``utf8``. The standard library would refold it into ``unknown-8bit`` encoded words,
        which no reader takes for the text it was (an address becomes ``=?...?=@=?...?=``); it is
        written as it was received. A field of another 8-bit charset is not UTF-8 and keeps the
        refold."""
        if self.utf8 or hasattr(value, "name") or not isinstance(value, str) or value.isascii():
            return False
        try:
            value.encode("utf-8", "surrogateescape").decode("utf-8")
        except UnicodeError:
            return False
        return any("\udc80" <= ch <= "\udcff" for ch in value)

    def _as_received(self, name: str, value: str) -> str:
        """A field the standard library cannot refold, written as it was received. Its refold is
        no total function of a field: a word with a raw 8-bit byte beside a character an encoded
        word decoded to is encoded as ``unknown-8bit`` and the encoder cannot take the character
        (``UnicodeEncodeError`` out of ``_fold_as_ew``: 3 of 5,000 of the review's messages at an
        EAS Type 4 draft). The text is written as it is stored; its raw bytes are the ones that
        came.

        Only a ``UnicodeError`` is absorbed, the fault found: a limit error or a
        ``MemoryError`` out of the refold is not a field that cannot be encoded, and leaves."""
        return name + ": " + self.linesep.join(str(value).splitlines()) + self.linesep


def _written_as_text(value: Any) -> Any:
    """The stored text of a field with each run of the characters only ``str.splitlines`` takes
    for a line end made one space; a field read by a header class (it folds itself) as it is."""
    if hasattr(value, "name") or _SPLITLINES_ONLY.search(value) is None:
        return value
    return _SPLITLINES_ONLY.sub(" ", value)


#: A line end of a written field that is no fold: not followed by white space (nor, for the last
#: one, by anything: the line end the field is closed with is not part of it). The standard
#: library's generator refuses these (``NEWLINE_WITHOUT_FWSP``), but for a last one, which starts a
#: field of its own in what follows.
_STRAY_BREAK = re.compile(r"\r\n(?![ \t])|\r(?![ \n])|\n(?![ \t])")
_STRAY_BREAK_BYTES = re.compile(rb"\r\n(?![ \t])|\r(?![ \n])|\n(?![ \t])")


def _folded_whole(folded: Any, linesep: Any) -> Any:
    """``folded``, a written field, with each line end in it that is no fold made one space."""
    body = folded.removesuffix(linesep)
    if isinstance(body, bytes):
        if _STRAY_BREAK_BYTES.search(body) is None:
            return folded
        return _STRAY_BREAK_BYTES.sub(b" ", body) + linesep
    if _STRAY_BREAK.search(body) is None:
        return folded
    return _STRAY_BREAK.sub(" ", body) + linesep


DEFAULT_POLICY = _BoundedEmailPolicy(
    header_factory=BoundedHeaderRegistry(), message_factory=_WritableMessage
)
SMTP_POLICY = _BoundedEmailPolicy(
    linesep="\r\n", header_factory=BoundedHeaderRegistry(), message_factory=_WritableMessage
)


class _GuardedEmailPolicy(_BoundedEmailPolicy):
    """``DEFAULT_POLICY`` that tells a guard about every header field it is given to store: the
    policy of a parse that is also an ingress check (:func:`parse_checked`). The guard is the
    parse's entity counter (:class:`_ShapeCounter`); a policy with none is ``DEFAULT_POLICY``.
    The guard is given the field's lines first, before any copy of them is made (a field over the
    limits is refused as it is), and then its name and value as they are stored (a value of
    :data:`FIELD_READ_CHARS` characters or more is one that was cut, or may have been)."""

    guard: Any = None

    def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
        guard = self.guard
        if guard is not None:
            guard.field(sourcelines)
        name, value = super().header_source_parse(sourcelines)
        if guard is not None:
            guard.stored(name, value)
        return name, value


GUARDED_POLICY = _GuardedEmailPolicy(
    header_factory=BoundedHeaderRegistry(), message_factory=_WritableMessage
)

#: ``email.policy.compat32`` -- what a bare ``message_from_bytes(raw)`` uses. Headers come back as
#: the text written (no structured parse), so there is no header cost to bound; it is exported
#: here so that no other module imports ``email.policy``.
COMPAT32_POLICY: Compat32 = stdlib_policy.compat32


# --------------------------------------------------------------------------- #
# The MIME structure: how many entities, how deeply nested
# --------------------------------------------------------------------------- #


class MimeTooComplexError(MimePartsLimitError):
    """A message holds more MIME entities than the parse allows, or nests deeper than it goes."""

    def __init__(self, what: str, size: int, limit: int) -> None:
        super().__init__(what, size, limit)


class _EntityCounter:
    """The ``message_factory`` of a parse: builds the policy's own message class, counts, and keeps
    the root so that a parse that has to stop leaves the part of the tree it built (until the parse
    is over: :meth:`finish`).

    With ``limits`` it is also the guard of an ingress check: the policy of that parse hands it
    every header field (the ``Compat32`` policy that :func:`check_mime_structure` makes for its
    parse, or :class:`_GuardedEmailPolicy` in :func:`parse_checked`, which also hands it each field
    as it is stored: :meth:`stored`), and the fields of each entity after the first are held to
    the header limits."""

    def __init__(self, make: Any, limit: int, limits: HeaderLimits | None = None) -> None:
        self._make = make
        self._limit = limit
        self._limits = limits
        self.count = 0
        #: the first entity built: the message itself
        self.root: Any = None
        #: the runs of base64 lines of a lean parse (:class:`_Runs`), given to every entity
        self.runs: Any = None
        #: the header registry of the parse (:func:`_for_one_parse`), which the guard of the parse
        #: asks whether it forgot a header (:attr:`BoundedHeaderRegistry.forgot`)
        self.registry: Any = None
        self._block = 0
        self._fields = 0

    def __call__(self, policy: Any = None) -> Any:
        self.settle()
        self.count += 1
        if self.count > self._limit:
            raise MimeTooComplexError("parts", self.count, self._limit)
        self._block = self._fields = 0
        message = self._make(policy=policy)
        if self.runs is not None:
            message._runs = self.runs
        if self.root is None:
            self.root = message
        self.begin(message)
        return message

    def begin(self, entity: Any) -> None:
        """``entity`` was just built and its header block is next (:class:`_ShapeCounter`)."""

    def settle(self) -> None:
        """The entity built last has its whole header block now: the next one is about to be built,
        or the parse is over (:class:`_ShapeCounter`)."""

    def stored(self, name: str, value: str) -> None:
        """The header field ``name`` with ``value`` is about to be stored in the entity being read
        (:class:`_ShapeCounter`)."""

    def field(self, sourcelines: list[str]) -> None:
        """One header field (all its lines) of the entity being read: raise
        :class:`HeaderLimitError` when the field, the entity's header block or its field count is
        over the limit. The message's own header block was checked before the parse."""
        limits = self._limits
        if limits is None or self.count <= 1:
            return
        size = (
            sum(map(len, sourcelines)) - len(sourcelines[-1]) + len(sourcelines[-1].rstrip("\r\n"))
        )
        self._block += size
        self._fields += 1
        if 0 < limits.max_field_bytes < size:
            raise HeaderLimitError("field", size, limits.max_field_bytes)
        if 0 < limits.max_bytes < self._block:
            raise HeaderLimitError("block", self._block, limits.max_bytes)
        if 0 < limits.max_fields < self._fields:
            raise HeaderLimitError("fields", self._fields, limits.max_fields)

    def disarm(self) -> None:
        self._limit = sys.maxsize

    def finish(self) -> None:
        """The parse is over, whatever ended it: stop counting and let go of the root.

        ``message.policy.message_factory`` is this counter, so a counter that keeps its root is a
        reference cycle, message -> policy -> counter -> root, and the finished tree (a megabyte
        of attachments is a megabyte of strings) would live until the cyclic collector next ran:
        a send held four or five of them at its peak. A parse that had to stop takes the root
        from here first (:func:`parse_bytes`)."""
        self.disarm()
        self.root = None
        self.registry = None


def _shape_of(entity: Any) -> tuple[str, str | None]:
    """What the feed parser decides an entity's contents from, as ``entity``'s header says: its
    content type and, for a ``multipart``, its boundary (``Message.get_content_type`` and
    ``get_boundary``, which are what ``feedparser`` asks, whichever policy stored the header)."""
    return (
        entity.get_content_type(),
        entity.get_boundary() if entity.get_content_maintype() == "multipart" else None,
    )


#: The longest ``Content-Type`` of a multipart whose boundary :func:`_compat32_shape` asks
#: ``compat32`` for. The legacy parameter reader is quadratic in the field (``_parseparam`` cuts the
#: text it has read off the front of it, a parameter at a time: 0.2 s for 30 KB of semicolons), and
#: the earlier check paid that for every multipart entity of a message. A multipart type
#: field is a hundred characters long in all the mail there is; one longer than this is left to the
#: check itself, made once (:class:`_ShapeCounter`).
_BOUNDARY_VIEW_CHARS = 1024


def _compat32_shape(value: str) -> tuple[str, str | None] | None:
    """:func:`_shape_of` for a ``Content-Type`` field of this ``value`` as ``compat32`` reads it:
    the policy of the earlier structure check, which kept the field's text
    as it was written (folds and comments in it) and let ``Message`` read it with the legacy
    ``_parseparam``. None for a multipart of more than :data:`_BOUNDARY_VIEW_CHARS` characters."""
    entity = Message()  # (compat32 is the default policy of a Message)
    entity.set_raw("Content-Type", value)
    if entity.get_content_maintype() == "multipart" and len(value) > _BOUNDARY_VIEW_CHARS:
        return None
    return _shape_of(entity)


class _ShapeCounter(_EntityCounter):
    """The counter of a parse that is also the structure check of its message
    (:func:`_parse_checked`): it counts the entities as the READER reads them (``policy.default``
    with the bounded registry, which every reader of the server uses), and notes where ``compat32``
    -- the policy that the earlier check counted with -- might have counted
    otherwise (:attr:`unsure`), so that the message is then checked as it was checked
    (:func:`_refused_before`).

    **Why a message that is not unsure is checked as it was.** The feed parser is one piece of
    code under both policies. It reads the same lines, collects the header block of each entity the
    same way and hands the policy the same source lines of each field (``header_source_parse``
    is one function in both, but for the cut at :data:`FIELD_READ_CHARS`). What it does with an
    entity from then on depends on two answers of its header and on nothing else: the entity's
    content type (``message/*`` holds a message, ``message/delivery-status`` blocks of header
    fields, ``multipart/*`` parts, ``multipart/digest`` parts that are ``message/rfc822`` by
    default) and, for a multipart, its boundary (the lines the entity ends at, the parts' bounds).
    The transfer encoding, every other field and the defects a policy notes change no entity, no
    line an entity ends at and no field the guard is told of. So when, for every entity,
    ``compat32`` gives the content type and the boundary that the reader gives, the two readers
    build the same tree, by induction over the entities in the order the stream gives them: the
    first reads the same header block and decides alike, so the second begins at the same line, and
    so on. The counter then counts the same at every line, the guard is told of the same fields in
    the same order, and the first refusal is the same: its type, its words, its size and its
    limit. What a ``compat32`` check of the message would answer is what this parse answers.

    The two answers are compared, entity by entity: :meth:`stored` takes ``compat32``'s from the
    ``Content-Type`` field's text as the field is stored (the field whole, for one shorter than
    :data:`FIELD_READ_CHARS`; it asks ``compat32`` itself, not a copy of what it does),
    :meth:`settle` takes the reader's from the entity, once it has its whole header block, and
    compares (it asks the entity again what the parser asked it, which is what the parser went by
    only while the registry remembers what it read: see the last case below). That covers a
    Content-Type that the reader read less of than it holds, wherever it cut it: the linear
    reader's budget (:data:`LINEAR_READ_BUDGET`; a field it meets after that is read as its first
    :data:`LINEAR_FLOOR_CHARS` characters) leaves a boundary the reader does not find, and then
    the answers differ; or it does not, and then they are the same. What is not shown by the
    answers is :attr:`unsure`:

    * a ``Content-Type`` of :data:`FIELD_READ_CHARS` characters or more (the reader keeps the first
      32 KB of a field and ``compat32`` read it whole: a boundary after the cut is one that only
      ``compat32`` finds; with the header limits off the field is not bounded, and it is not read
      here at all);
    * a multipart ``Content-Type`` of more than :data:`_BOUNDARY_VIEW_CHARS` characters (asking
      ``compat32`` for its boundary is quadratic in the field, and the check before the item paid
      that for every multipart entity: it is paid once, by the check, and not twice);
    * a field ``compat32`` cannot read (a parameter in both its ``x*=`` and ``x*0=`` forms is a
      ``TypeError`` from the standard library);
    * a registry that had no room to remember a header it read
      (:attr:`BoundedHeaderRegistry.forgot`: more than :data:`_MEMO_ENTRIES` distinct values in the
      parse; an entity asks for two, its ``Content-Type`` and its transfer encoding, so a message
      of :data:`DEFAULT_MAX_MIME_PARTS` entities asks for a quarter of that). A value it forgot is
      read afresh the next time, under the budgets as they are by then, and the stdlib's reader
      and the linear reader do not read every type alike (``multipart/=?us-ascii?q?digest?=`` is a
      digest to the first, none to the second): the answer compared is then not the answer the
      parser went by;
    * answers that differ.

    The message is then checked as it was, once more, by :func:`check_mime_structure`, which reads
    the message the way the reading does (its text lines are runs, :class:`_RunSubFile`): the
    second parse of a message of megabytes costs what the first does, not what the standard
    library's line objects do.

    **Two ``Content-Type`` fields in an entity are no doubt** (they
    used to count as one, which let a sender choose the cost of a second parse). The answer of
    either policy is the answer about the FIRST field and about no other: the feed parser asks the
    entity ``get_content_type()``, ``get_content_maintype()`` and ``get_boundary()``, and
    ``Message.get`` returns the first field of a name, in ``compat32`` and in ``policy.default``
    alike (the same function of the same class; the registry builds a header from the value it is
    given and the second is never given). So the second field decides nothing for any entity the
    parser builds, and the comparison that :meth:`settle` makes is a comparison of the first
    field's two readings, as it is for an entity that has one. (The fields are still counted, and
    held to the limits, by the guard that is given every field: that is the lines of the field,
    which are the same for both policies.)
    """

    #: The most distinct values whose ``compat32`` reading is remembered (and the longest is the
    #: longest a multipart's boundary is asked for: :data:`_BOUNDARY_VIEW_CHARS`).
    _MEMO_VALUES = 256

    def __init__(self, make: Any, limit: int, limits: HeaderLimits | None = None) -> None:
        super().__init__(make, limit, limits)
        #: The readers may have counted the entities of the message differently.
        self.unsure = False
        self._entity: Any = None
        self._compat: tuple[str, str | None] | None = None
        self._types = 0
        self._memo: dict[str, tuple[str, str | None]] = {}

    def begin(self, entity: Any) -> None:
        self._entity = entity
        self._compat = None
        self._types = 0

    def stored(self, name: str, value: str) -> None:
        if self.unsure or name.lower() != "content-type":
            return
        self._types += 1
        if self._types > 1:
            return  # (the entity is read by its first field alone: see the class)
        if len(value) >= FIELD_READ_CHARS:
            self.unsure = True
            return
        known = self._memo.get(value)
        if known is None:
            try:
                known = _compat32_shape(value)
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - what compat32 cannot read is the old check's to say
                known = None
            if known is None:
                self.unsure = True
                return
            if len(value) <= _BOUNDARY_VIEW_CHARS and len(self._memo) < self._MEMO_VALUES:
                self._memo[value] = known
        self._compat = known

    def settle(self) -> None:
        entity, compat = self._entity, self._compat
        self._entity = self._compat = None
        registry = self.registry
        if registry is not None and registry.forgot:
            self.unsure = True
        if entity is None or compat is None or self.unsure:
            return
        try:
            if _shape_of(entity) != compat:
                self.unsure = True
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - an entity the reader cannot be asked of is not shown
            self.unsure = True

    def finish(self) -> None:
        super().finish()
        self._entity = self._compat = None
        self._memo.clear()


def _for_one_parse(policy: Any, counter: _EntityCounter | None) -> Any:
    """``policy`` for ONE parse: its own header registry (with the stdlib read budget and the
    memo of what it has read) and, for a full parse, the entity counter."""
    changes: dict[str, Any] = {}
    if counter is not None:
        changes["message_factory"] = counter
        if isinstance(policy, _GuardedEmailPolicy):
            changes["guard"] = counter
    if isinstance(policy, EmailPolicy):
        registry = BoundedHeaderRegistry(budget=STDLIB_READ_BUDGET)
        changes["header_factory"] = registry
        if counter is not None:
            counter.registry = registry
    return policy.clone(**changes)


# --------------------------------------------------------------------------- #
# A lean tree: entities that one reader walks once and nobody writes back out
# --------------------------------------------------------------------------- #

#: What ``Message.get_payload(decode=True)`` decodes a base64 payload with. It has no typeshed
#: stub (see ``_ENCODED_WORDS``).
_decode_b = _ENCODED_WORDS.decode_b
#: The transfer encodings ``Message.get_payload(decode=True)`` decodes as uuencode.
_UUENCODINGS = frozenset({"x-uuencode", "uuencode", "uue", "x-uue"})
#: A line of a text with its line end (CRLF, CR or LF) and the last one without: the lines that
#: ``bytes.splitlines`` cuts a text into, found one at a time.
_UU_LINES = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
#: A uuencoded text decodes to more than this and more than its own size only if it is no
#: uuencoded text (:func:`_uudecode`). The floor keeps the short texts of the self-test, which a
#: padded line can make longer than they are, equal to the standard library's decode.
UU_DECODED_FLOOR_BYTES = 1024 * 1024


def _uudecode(data: bytes | memoryview) -> bytes:
    """What the standard library decodes a uuencoded text to (``email.message._decode_uu``, which
    ``Message.get_payload(decode=True)`` calls), read a line at a time and written to one buffer.

    The standard library cuts the text into a list of its lines, decodes each into a list of the
    decoded lines and joins them: a text of 8 MiB was 7 x its size. The steps are its
    own: the first line that begins ``begin `` with an octal mode (any ``int(mode, base=8)`` takes),
    the lines after it until one that is ``end`` (blanks around it allowed) or the end of the
    text, a line that is empty is a truncated text, a line ``a2b_uu`` refuses is read again cut to
    the length its first character says. Raises ``ValueError`` as it does.

    **A text that decodes to more than it is is refused the same way**: ``a2b_uu``
    pads a line shorter than the length it declares with zero bytes, so a line that is the length
    byte alone (``M``) is 45 bytes, and 40 MiB of such lines was 600 MiB of body or attachment,
    stored. No encoder writes it: a true text decodes to at most 45/62 of itself. A decode that
    passes :data:`UU_DECODED_FLOOR_BYTES` or the size of the text is a text this decode cannot
    read, and ``_uudecoded`` gives the text itself, as for any other."""
    bound = max(UU_DECODED_FLOOR_BYTES, len(data))
    written = 0
    lines = (found.group().rstrip(b"\r\n") for found in _UU_LINES.finditer(data))
    for line in lines:
        if line.startswith(b"begin "):
            mode, _, _path = line.removeprefix(b"begin ").partition(b" ")
            try:
                int(mode, base=8)
            except ValueError:
                continue
            else:
                break
    else:
        raise ValueError("`begin` line not found")
    out = io.BytesIO()
    for line in lines:
        if not line:
            raise ValueError("Truncated input")
        if line.strip(b" \t\r\n\f") == b"end":
            break
        try:
            decoded = binascii.a2b_uu(line)
        except binascii.Error:
            # Workaround for broken uuencoders by /Fredrik Lundh (as the standard library has it)
            nbytes = (((line[0] - 32) & 63) * 4 + 5) // 3
            decoded = binascii.a2b_uu(line[:nbytes])
        written += len(decoded)
        if written > bound:
            raise ValueError("Decoded text longer than the text")
        out.write(decoded)
    return out.getvalue()


def _uudecoded(data: bytes | memoryview) -> bytes:
    """The bytes ``Message.get_payload(decode=True)`` gives for the uuencoded text ``data``: the
    decode (:func:`_uudecode`), or the text itself where the decode refuses it."""
    try:
        return _uudecode(data)
    except ValueError:
        return bytes(data)


def _streaming_uu_works() -> bool:
    """Whether :func:`_uudecoded` gives what this Python's ``Message.get_payload(decode=True)``
    gives, for texts of every kind the decode meets (a valid one in every line end, a missing
    ``begin`` or ``end``, a mode that is no number, an empty line, a short line, junk), tried once
    when the module is imported: a Python whose decode differs has the standard library decode
    (the leaf is left to its text, as it was)."""
    try:
        import random

        rng = random.Random(7)
        body = [binascii.b2a_uu(rng.randbytes(rng.randint(1, 45))).rstrip(b"\n") for _ in range(6)]
        cut = [line[: rng.randint(2, len(line))] for line in body]
        samples: list[bytes] = []
        for end in (b"\r\n", b"\n", b"\r"):
            samples.append(
                b"begin 644 f.txt" + end + end.join(body) + end + b"`" + end + b"end" + end
            )
        samples += [
            b"begin 644 f\n" + b"\n".join(body) + b"\n`\nend",  # no line end after end
            b"begin 644 f\n" + b"\n".join(body) + b"\n`\n",  # no end
            b"begin 644 f\n" + b"\n".join(body[:3]) + b"\n\n" + b"\n".join(body[3:]) + b"\nend\n",
            b"begin xyz f\n" + body[0] + b"\nbegin 0o644 g\n" + body[1] + b"\nend\n",  # a mode
            b"begin 6_4_4 f\n" + body[0] + b"\nend  \n",
            b"begin 644 f\n" + b"\n".join(cut) + b"\nend\n",  # short lines
            b"begin 644 f\n" + body[0] + b"\n\x80\xff\x7f junk\nend\n",
            b"begin 644 f\n" + body[0][:1] + b"\nend\n",
            b"begin 644 f\r\n" + body[0] + b"\r\n \r\n" + body[1] + b"\r\nend\r\n",
            b"hello\nbegin\nend\n",
            b"begin 644 \n" + body[0] + b"\nEND\n",
            b"",
        ]
        for sample in samples:
            twin = Message()
            twin["Content-Transfer-Encoding"] = "x-uuencode"
            twin.set_payload(sample.decode("ascii", "surrogateescape"))
            if _uudecoded(sample) != twin.get_payload(decode=True):
                return False
            if _uudecoded(memoryview(sample)) != twin.get_payload(decode=True):
                return False
        return True
    except Exception:  # noqa: BLE001 - whatever is different, the standard library decodes
        return False


#: Whether a uuencoded leaf keeps its text as runs and is decoded from them (:func:`_uudecoded`).
STREAMING_UU = _streaming_uu_works()


# --------------------------------------------------------------------------- #
# Runs of base64 lines, taken out of the stream as it arrives
# --------------------------------------------------------------------------- #

#: A run is at least this many whole lines of one width and one line end.
_RUN_LINES = 32
#: Below this size a message is not given runs (its pieces are too small to hold one).
_RUNS_MIN_BYTES = 64 * 1024
#: How much of a message's own text (what is not a run of base64 lines) a parse keeps for its
#: skeleton: past it the message is not one a rewrite is made small by, and none is kept.
_SKELETON_BYTES = 8 * 1024 * 1024
#: Whether a lean parse takes runs out of the stream. The runs lean on the standard library's
#: private feed parser (the method of its input object that they replace, and the ``_input``
#: attribute the parser reads it from): a version of Python without them parses as it always did.
#: Whether it has them is tried once, at the end of the parse functions below (:func:`_runs_work`),
#: and a change in either turns the runs off there, with a warning; it is not an error of a send.
RUNS_ENABLED = hasattr(BufferedSubFile, "pushlines")
#: Whether a lean parse also takes runs of TEXT lines out of the stream.
#: They lean on more of the feed parser than the runs of base64 lines do (which entity it is
#: reading the header block of, and with which loop: :meth:`_RunSubFile.watch`), tried once beside
#: :data:`RUNS_ENABLED` (:func:`_text_runs_work`); this switch alone turns them off, the runs of
#: base64 lines stay.
TEXT_RUNS_ENABLED = True
#: A run of text lines is at least this many characters (the lines of one piece of the stream, the
#: leading ones that the parser is sure to read as the text of one part). A smaller stretch is kept
#: as the lines it is: the cost of a line object is the cost of a small text, and a text of
#: megabytes is a few runs.
_TEXT_RUN_BYTES = 4096
#: A stretch of the lines of a leaf of base64, before, between or after its runs of base64 lines, is
#: taken as a run of text lines when the line objects it would be cost this many bytes:
#: about what its token costs (the line that holds it, its places in the tables of the runs, and
#: its piece of the list the decode reads: 230 bytes). A line is an object of 49 bytes and a pointer
#: in a list, :data:`_LINE_COST` besides its characters, so lines of three characters are worth a
#: token from four of them and lines of 76 from two; below that they are kept as they are (a stray
#: line among the thousands of an attachment's), and no stretch that is kept costs more than this.
#: (An attachment of runs of 32 lines of 76 characters with 4000 characters in lines of five
#: between them kept every line between the runs as a line object: 8.9 x the message at 8 MiB.)
_STRETCH_COST = 256
_LINE_COST = 57
#: The most that the runs of text lines of a leaf of base64 may stand for, all of them, for the leaf
#: to be decoded as its plain lines are, the stretches given back (:meth:`_Runs.decode`): the few
#: lines at the end of an attachment, in a piece of less than a run. Above it the leaf is decoded in
#: pieces from the message, which holds the runs' bytes beside its own.
_GIVE_BACK_BYTES = 256 * 1024

#: A line made of base64 characters alone, with its line end: a line of a run, maybe.
_RUN_LINE = re.compile(r"[A-Za-z0-9+/]{16,998}(?:\r\n|\n)")
#: The first such line at a line start.
_RUN_CANDIDATE = re.compile(r"(?<![^\r\n])([A-Za-z0-9+/]{16,998})(\r\n|\n)")
_BASE64_SEGMENT = re.compile(r"[A-Za-z0-9+/]*")
_BASE64_END = re.compile(r"[A-Za-z0-9+/]*={0,2}")
#: The 64 characters of the base64 alphabet.
_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_RUN_PATTERNS: dict[tuple[int, str], re.Pattern[str]] = {}


_WRAPPING: dict[int, re.Pattern[bytes]] = {}


def _wrapping(width: int) -> re.Pattern[bytes]:
    """The ``width`` characters of a line of base64 text."""
    found = _WRAPPING.get(width)
    if found is None:
        found = re.compile(b".{" + str(width).encode("ascii") + b"}", re.DOTALL)
        _WRAPPING[width] = found
    return found


def _run_pattern(width: int, eol: str) -> re.Pattern[str]:
    """Lines of exactly ``width`` base64 characters and the line end ``eol``, :data:`_RUN_LINES` of
    them or more."""
    key = (width, eol)
    found = _RUN_PATTERNS.get(key)
    if found is None:
        line = "[A-Za-z0-9+/]{" + str(width) + "}" + re.escape(eol)
        found = re.compile("(?:" + line + "){" + str(_RUN_LINES) + ",}")
        _RUN_PATTERNS[key] = found
    return found


def _eol_of(line: str) -> str:
    """The line end of ``line`` (``""`` where it has none), found without a copy of the line (a line
    of megabytes stripped of its line end was one more of them)."""
    if line.endswith("\r\n"):
        return "\r\n"
    return line[-1:] if line[-1:] in ("\r", "\n") else ""


class RunsError(RuntimeError):
    """The runs of a parse could not be given back as the text they stood for: the message is
    parsed again without them (:func:`parse_bytes`)."""


#: The shape of a run of text lines (it has no width, and no line end of its own).
_NO_SHAPE = (0, "")


class _Where:
    """Where runs are in the message: a run's number -> ``(start, end)``. A dict of tuples of ints
    costs a run 210 bytes, and a message of the smallest runs there are (32 lines of 16 characters,
    576 bytes) has 1800 of them to the megabyte (0.4 x the message); two arrays of 8 bytes for each
    run number (-1 where it has no place) cost 16."""

    __slots__ = ("_count", "_end", "_start")

    def __init__(self) -> None:
        self._start = array("q")
        self._end = array("q")
        self._count = 0

    def __setitem__(self, number: int, where: tuple[int, int]) -> None:
        missing = number + 1 - len(self._start)
        if missing > 0:
            self._start.extend(array("q", [-1]) * missing)
            self._end.extend(array("q", [-1]) * missing)
        if self._start[number] < 0:
            self._count += 1
        self._start[number], self._end[number] = where

    def __contains__(self, number: object) -> bool:
        return (
            isinstance(number, int) and 0 <= number < len(self._start) and self._start[number] >= 0
        )

    def get(self, number: int) -> tuple[int, int] | None:
        if 0 <= number < len(self._start) and self._start[number] >= 0:
            return self._start[number], self._end[number]
        return None

    def __getitem__(self, number: int) -> tuple[int, int]:
        found = self.get(number)
        if found is None:
            raise KeyError(number)
        return found

    def __len__(self) -> int:
        return self._count

    def values(self) -> Iterator[tuple[int, int]]:
        for start, end in zip(self._start, self._end, strict=True):
            if start >= 0:
                yield start, end


class _Runs:
    """The runs of base64 lines of ONE lean parse, taken out of the stream as it arrives.

    The standard library keeps the lines of a part in a list, joins them into one text, and the lean
    reader then encodes that text, strips its line breaks and decodes it: for a part of one large
    file (a 36 MiB attachment) the parse held 3.6 x the message at its peak, a line object (about
    twice its characters) for each of 650 thousand lines, the joined text and its copies. A run of
    base64 lines that all have one width and one line end is decoded where it arrives, a piece of
    the stream at a time, and the parser is given ONE line in its place: the :attr:`mark` and the
    run's number. The text of a leaf is then a few tokens and the lines that are not in a run, the
    decoded pieces wait here, and nothing holds the text of the part.

    **What a token stands for** is the run's own lines, exactly: a run is only taken out when every
    line of it is ``width`` characters of the base64 alphabet and the lines are all ended alike, so
    its decoded bytes encode back to the very text (:meth:`expand`; no padding is in it, every group
    is whole). A leaf the lean reader decodes takes its pieces (:meth:`decode`) when the plain lines
    between its tokens are valid base64 of their own and whole groups; any other leaf, and any leaf
    the fast way cannot be shown to decode as the text would, takes the text back
    (:meth:`expand`) and goes on as it always did. A token that is still in a message when the parse
    is over (:meth:`leaked`) is a mistake: the message is parsed again without runs.

    **Runs of text lines** are the same idea for a part that is text
    (for the lines of any part that is no base64, and for the preamble and the epilogue
    of a multipart). The parser holds its lines as a line object each (46 bytes for a line of three
    characters: 9 x the part, 15 x with the list, the joined text and the copies that reading it
    makes), and a reader asks for its bytes (once more the size of the part) before it asks for its
    characters. A run of text lines is not copied at all: it is a place in the message the parser
    is given (:attr:`source`), the token stands for it (:meth:`add_text`), and the reader that asks
    the leaf for its bytes gets a view of the message itself (:meth:`text_bytes`). Which lines may
    be taken is the stream's to say (:class:`_RunSubFile`: the ones a loop of the parser is sure to
    read as the text of a part); what a token stands for is exactly those lines, checked when the
    run is taken, and a token in the text of a leaf that does not keep it is given back as the text
    it stands for (:meth:`expand`, as for a run of base64 lines).

    The :attr:`mark` is random for each parse and is not found in the message.
    """

    __slots__ = (
        "_leaves",
        "_places",
        "_shape_of",
        "_shapes",
        "_spans",
        "_texts",
        "_token",
        "_recorded",
        "_values",
        "keep",
        "mark",
        "parsing",
        "pieces",
        "source",
        "stream",
        "text",
    )

    def __init__(self, mark: str, *, keep: bool = False, text: bool = False) -> None:
        self.mark = mark
        #: The parse these runs belong to is not over (:func:`_parse_bytes` says when it is): the
        #: parser reads the epilogue of a multipart it has just finished to take the last line end
        #: off it (RFC 2046: the line end before a boundary belongs to the boundary), and is given
        #: the tokens as they are stored; whoever reads the tree afterwards is given the text.
        self.parsing = True
        self._token = re.compile(re.escape(mark) + r"(\d+)")
        #: Whether runs of text lines are taken. Never with ``keep``: a skeleton writes its tokens
        #: out again and gives them lines of base64 back, which a place in the message is not.
        self.text = text and not keep
        #: The message the parser is given, once it takes text runs from it (:class:`_RunSubFile`).
        self.source: memoryview | None = None
        #: Where each text run is in :attr:`source`: its number -> ``(start, end)``, the text of its
        #: lines but for the line end of the last one (which the token's own line ends with).
        self._texts = _Where()
        #: Where each run of base64 lines was in :attr:`source`, as far as the stream could tell
        #: its number -> ``(start, end)`` as for a run of text lines. A run that is
        #: given back as lines (a preamble, a leaf of text) is then given back as the stretch of the
        #: message it was, a run of text lines, when the lines it would be made again are the
        #: stretch's own (:meth:`give_base64_back`).
        self._places = _Where()
        #: the decoded bytes of each run (None once they are taken)
        self.pieces: list[bytes | None] = []
        #: ``(width, line end)`` of each run; the few shapes there are are one tuple each.
        self._shapes: list[tuple[int, str]] = []
        self._shape_of: dict[tuple[int, str], tuple[int, str]] = {}
        #: The runs are kept for a rewrite of the message (a send that builds another message of a
        #: draft): ``stream`` is the text the parser was given, runs as tokens (the skeleton of the
        #: message), the bytes of a run stay where the leaf that took them has them (``_spans`` in
        #: ``_values``), and a leaf read again from the same tokens is the very bytes (``_leaves``).
        self.keep = keep
        self._recorded = 0
        self.stream: list[str] = []
        self._spans: dict[int, tuple[int, int, int]] = {}
        self._values: list[bytes] = []
        self._leaves: dict[str, tuple[int, list[type]]] = {}

    @classmethod
    def for_message(cls, raw: bytes, factory: Any, *, keep: bool = False) -> _Runs | None:
        """The runs for the parse of ``raw`` with entities of class ``factory``: only a lean
        :class:`DecodedMessage` parse of a message large enough to hold some takes them. (The parse
        of a skeleton takes runs of base64 lines alone: :attr:`text`.)"""
        if not RUNS_ENABLED or len(raw) < _RUNS_MIN_BYTES:
            return None
        if not (
            isinstance(factory, type)
            and (issubclass(factory, DecodedMessage) or issubclass(factory, SkeletonMessage))
        ):
            return None
        text = TEXT_RUNS_ENABLED and not keep and issubclass(factory, DecodedMessage)
        for _ in range(4):
            mark = "\x00pyx-" + secrets.token_hex(8) + "-"
            if mark.encode("ascii") not in raw:
                return cls(mark, keep=keep, text=text)
        return None  # pragma: no cover - a 64-bit random mark that is in the message

    @classmethod
    def for_check(cls, raw: bytes) -> _Runs | None:
        """The runs for the parse of ``raw`` that checks its structure
        (:func:`check_mime_structure`): runs of text lines alone, of any part, for a message large
        enough to hold some. Nobody reads that tree; the lines of a part are only kept to be let go
        of. (None with the runs off, as for :meth:`for_message`.)"""
        if not RUNS_ENABLED or not TEXT_RUNS_ENABLED or len(raw) < _RUNS_MIN_BYTES:
            return None
        for _ in range(4):
            mark = "\x00pyx-" + secrets.token_hex(8) + "-"
            if mark.encode("ascii") not in raw:
                return cls(mark, text=True)
        return None  # pragma: no cover - a 64-bit random mark that is in the message

    def add(self, data: bytes, width: int, eol: str, place: tuple[int, int] | None = None) -> str:
        """Take a decoded run in; the token that stands for it. ``place`` is where its lines are in
        :attr:`source`, where the stream knows it (:attr:`_places`)."""
        self.pieces.append(data)
        shape = (width, eol)
        self._shapes.append(self._shape_of.setdefault(shape, shape))
        if place is not None:
            self._places[len(self.pieces) - 1] = place
        return f"{self.mark}{len(self.pieces) - 1}"

    def add_text(self, start: int, end: int) -> str:
        """Take a run of text lines in: the token that stands for ``source[start:end]``. The numbers
        are the base64 runs' (a token is a token to :meth:`expand`); nothing is held but the
        place."""
        number = len(self.pieces)
        self.pieces.append(None)
        self._shapes.append(_NO_SHAPE)
        self._texts[number] = (start, end)
        return f"{self.mark}{number}"

    def view(self, number: int) -> bytes | memoryview:
        """The decoded bytes of run ``number``: its own, or, once a leaf has taken them, the part of
        the leaf's bytes they are (kept runs only)."""
        piece = self.pieces[number]
        if piece is not None:
            return piece
        where = self._spans.get(number)
        if where is None:
            raise RunsError("a run was taken twice")
        index, offset, length = where
        return memoryview(self._values[index])[offset : offset + length]

    def _text_of(self, number: int) -> str:
        where = self._texts.get(number)
        if where is not None:
            if self.source is None:
                raise RunsError("a run of text lines has no message to be read from")
            return str(self.source[where[0] : where[1]], "ascii", "surrogateescape")
        piece = self.view(number)
        width, eol = self._shapes[number]
        if not self.keep:
            self.pieces[number] = None
        encoded = binascii.b2a_base64(piece, newline=False).decode("ascii")
        return eol.join(encoded[at : at + width] for at in range(0, len(encoded), width))

    def record(self, text: str) -> None:
        """Keep a piece of the stream for the skeleton, unless there is too much of it for a
        skeleton to be small: then nothing is kept."""
        self._recorded += len(text)
        if self._recorded > _SKELETON_BYTES:
            self.keep = False
            self.stream.clear()
            self._spans.clear()
            self._values.clear()
            self._leaves.clear()
        else:
            self.stream.append(text)

    def skeleton(self) -> Skeleton | None:
        """The skeleton of the message: its text as the parser was given it, with each run a token,
        and these runs. None when nothing was kept, or there was nothing to take out."""
        if not self.keep or not self._shapes:
            return None
        return Skeleton("".join(self.stream).encode("ascii", "surrogateescape"), self)

    def has(self, text: str) -> bool:
        return self.mark in text

    def fill(self, written: bytes, linesep: bytes) -> bytes:
        """``written`` (a message a skeleton tree was written out as) with the lines every token
        stands for in its place, each line ended ``linesep``: the very bytes the tree would have
        been written as with the text of its attachments in it. One copy of the message, made in one
        allocation; the pieces are let go of as they are written."""
        mark = self.mark.encode("ascii")
        if mark not in written:
            return written
        places = list(re.finditer(re.escape(mark) + rb"(\d+)", written))
        size = len(written)
        for place in places:
            piece = self.view(int(place.group(1)))
            width = self._shapes[int(place.group(1))][0]
            lines = len(piece) * 4 // 3 // width
            size += len(piece) * 4 // 3 + (lines - 1) * len(linesep) - len(place.group())
        out = io.BytesIO()
        out.seek(size - 1)
        out.write(b"\0")
        out.seek(0)
        view = memoryview(written)
        at = 0
        for place in places:
            out.write(view[at : place.start()])
            number = int(place.group(1))
            piece = self.view(number)
            if not self.keep:
                self.pieces[number] = None
            width = self._shapes[number][0]
            step = width // 4 * 3 * 1024
            wrap = _wrapping(width)
            body = memoryview(piece)
            for offset in range(0, len(body), step):
                chunk = binascii.b2a_base64(body[offset : offset + step], newline=False)
                wrapped = wrap.sub(rb"\g<0>" + linesep, chunk)
                # (a line end after every line but the last of the run: the token's own follows)
                out.write(wrapped[: -len(linesep)] if offset + step >= len(body) else wrapped)
            del body, piece
            at = place.end()
        out.write(view[at:])
        if out.tell() != size:
            raise RunsError("a message was not written to the length that was counted")
        out.truncate()
        return out.getvalue()

    def expand(self, text: str) -> str:
        """``text`` with every token replaced by the lines it stands for (without the line end of
        the run's last line, which the token's own line end is)."""
        return self._token.sub(lambda found: self._text_of(int(found.group(1))), text)

    def decode(self, text: str) -> tuple[bytes, list[Any]] | None:
        """What ``text`` (the text of a base64 leaf, tokens and plain lines) decodes to, with the
        defects the decode notes, as ``_decode_b`` of the whole text would give them; None when a
        token is no run to be taken (the caller gives the text back and decodes it as it always
        did). The pieces are taken when the answer is given.

        The plain lines between the runs, each a base64 of its own in whole groups, are decoded
        where they are. Any other text (a line of an odd length, a blank, an 8-bit byte, a padding
        that is not at the end: one stray line among the thousands of an attachment's) is read
        a piece at a time (:meth:`_decode_with_text`) and not made whole, as the text of a leaf is
        that holds runs of text lines. (A rewrite's runs, ``keep``, are the first kind alone: the
        bytes of each stay where the leaf that took them has them.)"""
        key = ""
        if self.keep:
            key = text.replace("\r", "").replace("\n", "")
            known = self._leaves.get(key)
            if known is not None:
                index, kinds = known  # (the same leaf, read again: the very bytes)
                return self._values[index], [kind() for kind in kinds]
        parts = self._token.split(text)
        if self._texts and any(int(part) in self._texts for part in parts[1::2]):
            # A few lines between the runs of an attachment that the stream took as a run of text
            # (the end of the leaf, in a piece of less than a run) are given back and decoded where
            # they are, as they were: the runs' bytes are let go of as they are joined, where the
            # decode in pieces holds them beside its own.
            merged = self._without_small_stretches(parts)
            if merged is not None:
                found = self._decode_whole_lines(merged, key)
                del merged
                if found is not None:
                    return found
            return self._decode_with_text(parts)
        found = self._decode_whole_lines(parts, key)
        if found is None and not self.keep:
            return self._decode_with_text(parts)
        return found

    def _without_small_stretches(self, parts: list[str]) -> list[str] | None:
        """``parts`` (a leaf's text split at its tokens) with the runs of text lines given back as
        the lines they stand for, joined to the plain lines about them, if every one of them is a
        few lines (at most :data:`_STRETCH_BYTES` each and :data:`_GIVE_BACK_BYTES` in all); None
        where there is none, or one is more."""
        source = self.source
        if source is None:
            return None
        total = 0
        for position in range(1, len(parts), 2):
            where = self._texts.get(int(parts[position]))
            if where is not None:
                total += where[1] - where[0]
                if where[1] - where[0] > _STRETCH_BYTES or total > _GIVE_BACK_BYTES:
                    return None
        if not total:
            return None
        merged: list[str] = []
        current = [parts[0]]
        for position in range(1, len(parts), 2):
            where = self._texts.get(int(parts[position]))
            if where is not None:
                current.append(str(source[where[0] : where[1]], "ascii", "surrogateescape"))
                current.append(parts[position + 1])
            else:
                merged.append("".join(current))
                merged.append(parts[position])
                current = [parts[position + 1]]
        merged.append("".join(current))
        return merged

    def _decode_whole_lines(self, parts: list[str], key: str) -> tuple[bytes, list[Any]] | None:
        """The decode of a leaf whose plain lines are each base64 of their own in whole groups
        (the last, whole groups or the one short group the text as a whole would note): the runs'
        bytes and theirs, joined. None for any other text."""
        last = len(parts) - 1
        plain_values: dict[int, bytes] = {}
        defects: list[Any] = []
        for position, part in enumerate(parts):
            if position % 2:
                try:
                    self.view(int(part))
                except RunsError:
                    return None
                continue
            plain = part.replace("\r", "").replace("\n", "")
            if not plain:
                continue
            ends = position == last
            if not (_BASE64_END if ends else _BASE64_SEGMENT).fullmatch(plain):
                return None
            if not ends and len(plain) % 4:
                return None
            try:
                value, noted = _decode_b(plain.encode("ascii"))
            except Exception:  # noqa: BLE001 - the text is decoded as it always was, by the caller
                return None
            # Only the end of a leaf may be a short group, and then only the one defect the text
            # as a whole would note (``_decode_b`` of a length that is one more than whole groups
            # gives back the text itself, with ALL of the leaf's text: not a piece's to answer).
            if noted and not (
                ends
                and len(plain) % 4 in (2, 3)
                and all(isinstance(defect, InvalidBase64PaddingDefect) for defect in noted)
            ):
                return None
            plain_values[position] = value
            defects.extend(noted)
        # The bytes are joined as the pieces are let go of, one after the other: the leaf and what
        # is left of its pieces are the size of the leaf, not twice that (a join of a list holds the
        # list and the result).
        joined = io.BytesIO()
        index = len(self._values)
        for position, part in enumerate(parts):
            if position % 2:
                number = int(part)
                piece = self.view(number)
                if self.keep:
                    self._spans[number] = (index, joined.tell(), len(piece))
                joined.write(piece)
                self.pieces[number] = None
            elif position in plain_values:
                joined.write(plain_values[position])
        value = joined.getvalue()
        if self.keep:
            self._values.append(value)
            self._leaves[key] = (index, [type(defect) for defect in defects])
        return value, defects

    def _decode_with_text(self, parts: list[str]) -> tuple[bytes, list[Any]] | None:
        """What ``_decode_b`` of the whole text gives, the value and the defects it notes, for a
        base64 leaf whose text holds runs of text lines: the lines of a base64 that is
        wrapped at no one width, or is no base64. ``parts`` is the text split at its tokens, plain
        lines at the even places and a token's number at the odd ones. None where the answer cannot
        be given (a token that is no run: the text is given back, by the caller).

        The text is never made whole in the way the standard library takes it (``b"".join(
        bpayload.splitlines())``, a list of a line object for each line, then a copy of the text
        for each step of ``decode_b``). It is read a piece at a time (:meth:`_decode_in_pieces`):
        the line ends taken out, whole groups of four characters decoded as they come. Where the
        text is anything but the 64 characters of the alphabet, with at most two ``=`` at its very
        end, the answer is not shown piecewise: the text is made once, as bytes with no line ends
        (:meth:`_cleaned`), and ``_decode_b`` itself answers, as it does for any text."""
        if self.source is None and any(int(number) in self._texts for number in parts[1::2]):
            return None
        try:
            found = self._decode_in_pieces(parts)
            if found is None:
                found = _decode_b(self._cleaned(parts))
        except RunsError:
            return None
        for number in parts[1::2]:
            if int(number) not in self._texts:
                self.pieces[int(number)] = None  # (the bytes of a run are the value's now)
        return found

    def _stretch(self, number: int) -> Iterator[bytes]:
        """The bytes of the run of text lines ``number`` in the message, a piece at a time."""
        source = self.source
        assert source is not None
        at, end = self._texts[number]
        while at < end:
            stop = min(end, at + _STRETCH_BYTES)
            yield bytes(source[at:stop])
            at = stop

    def _cleaned(self, parts: list[str]) -> bytes:
        """The text of a base64 leaf as ``Message.get_payload(decode=True)`` hands it to
        ``decode_b``: the bytes of the lines with every line end taken out (``bytes.splitlines``
        breaks at CR and LF alone). The text is made once."""
        out = io.BytesIO()
        for position, part in enumerate(parts):
            if not position % 2:
                if part:
                    out.write(part.encode("ascii", "surrogateescape").translate(None, b"\r\n"))
                continue
            number = int(part)
            if number in self._texts:
                for piece in self._stretch(number):
                    out.write(piece.translate(None, b"\r\n"))
            else:
                out.write(binascii.b2a_base64(bytes(self.view(number)), newline=False))
        return out.getvalue()

    def _decode_in_pieces(self, parts: list[str]) -> tuple[bytes, list[Any]] | None:
        """The answer of ``_decode_b`` for a text that is made of the 64 characters of the
        alphabet and either at most two ``=`` at its very end, or bytes that are none of them (and
        no ``=`` at all), decoded as it is read; None for any other text.

        The text of the alphabet and its padding: the standard library's answer is the decode of
        its whole groups of four characters, and then of what is left (up to three characters and
        the padding) as it stands at the end of the text: the groups are independent of each
        other, so what is decoded as it comes is what is decoded at the end. What is left is given
        to ``_decode_b`` as the text it is, and the answer is used only when it is the standard
        library's answer for the text as a whole: no defect, or the one defect of a short last
        group (the same call as :meth:`decode` makes of the last line of a leaf). A text of one
        character more than whole groups is the one case the standard library tries four ways and
        gives the text itself for: the text, and the one defect.

        The text with bytes that are none of the alphabet (blanks, 8-bit bytes, any junk) cannot
        be decoded strictly, and the standard library's second try is the one that answers: it
        decodes the characters of the alphabet and discards the others, and what is left of a last
        group is padded (the third try) or, a character alone, the text itself (the fourth)."""
        out = io.BytesIO()
        carry = b""  # characters of the alphabet that are not a whole group yet
        pads = b""  # the ``=`` that end the text
        junk = False  # bytes that are none of the alphabet were met

        def feed(chunk: bytes) -> bool:
            nonlocal carry, pads, junk
            if not chunk:
                return True
            if pads:  # only more padding can follow it, and no more than two in all
                if not junk and chunk.count(b"=") == len(chunk) and len(pads) + len(chunk) <= 2:
                    pads += chunk
                    return True
                return False
            beyond = chunk.translate(None, _ALPHABET)
            if beyond:
                if b"=" in beyond:
                    if (
                        junk
                        or len(beyond) > 2
                        or beyond.count(b"=") != len(beyond)
                        or not chunk.endswith(beyond)
                    ):
                        return False
                    pads = beyond
                    chunk = chunk[: -len(beyond)]
                else:
                    junk = True
                    chunk = chunk.translate(None, beyond)
            data = carry + chunk if carry else chunk
            cut = len(data) - len(data) % 4
            if cut:
                out.write(binascii.a2b_base64(data[:cut]))
            carry = data[cut:]
            return True

        for position, part in enumerate(parts):
            if not position % 2:
                if part and not feed(
                    part.encode("ascii", "surrogateescape").translate(None, b"\r\n")
                ):
                    return None
                continue
            number = int(part)
            if number in self._texts:
                for piece in self._stretch(number):
                    if not feed(piece.translate(None, b"\r\n")):
                        return None
                continue
            run = self.view(number)  # a run of base64 lines: whole groups, decoded already
            if not carry and not pads:
                out.write(run)
            elif not feed(binascii.b2a_base64(bytes(run), newline=False)):
                return None
        if not pads and len(carry) == 1:
            # (one character more than whole groups: no way to decode it; the text is the answer)
            out.close()
            return self._cleaned(parts), [InvalidBase64LengthDefect()]
        if junk:
            noted_junk: list[Any] = [InvalidBase64CharactersDefect()]
            if carry:
                out.write(binascii.a2b_base64(carry + b"=="))
                noted_junk.append(InvalidBase64PaddingDefect())
            return out.getvalue(), noted_junk
        tail = carry + pads
        defects: list[Any] = []
        if tail:
            value, noted = _decode_b(tail)
            if noted and not (
                len(tail) % 4 in (2, 3)
                and all(isinstance(defect, InvalidBase64PaddingDefect) for defect in noted)
            ):
                return None
            out.write(value)
            defects = noted
        return out.getvalue(), defects

    def holds_only_text(self, payload: str) -> bool:
        """Whether ``payload`` holds tokens and every one of them is a run of text lines."""
        numbers = self._token.findall(payload)
        return bool(numbers) and all(int(number) in self._texts for number in numbers)

    def has_text(self, payload: str) -> bool:
        """Whether ``payload`` holds a token that is a run of text lines."""
        return bool(self._texts) and any(
            int(number) in self._texts for number in self._token.findall(payload)
        )

    def give_base64_back(self, payload: str) -> str:
        """``payload`` with every run of base64 lines in it given back, and the runs of text lines
        left as they are. A run is given back as a run of text lines when the stream knew where its
        lines were in the message and they are what the run would be made again as (the
        first piece of a message is read before the parser is known to be reading a preamble or a
        text, and the lines of base64 in it were a run; given back as lines they made a text of
        megabytes of a preamble of megabytes), else as the lines (:meth:`expand`)."""
        return self._token.sub(
            lambda found: (
                found.group(0)
                if int(found.group(1)) in self._texts
                else self._as_text(int(found.group(1)))
            ),
            payload,
        )

    def _as_text(self, number: int) -> str:
        """Run ``number`` of base64 lines as a token of a run of text lines at its place, if it has
        one and the message holds the very lines the run stands for; else as its lines."""
        text = self._text_of(number)
        where = self._places.get(number)
        source = self.source
        if where is not None and source is not None:
            start, end = where
            try:
                if source[start:end] == text.encode("ascii"):
                    return self.add_text(start, end)
            except UnicodeEncodeError:  # pragma: no cover - base64 lines are ASCII
                pass
        return text

    def text_bytes(self, payload: str) -> memoryview | bytes:
        """``expand(payload)`` as the bytes the parser had it from (``encode("ascii",
        "surrogateescape")``: what ``get_payload(decode=True)`` of a leaf of 7bit or 8bit text
        gives), for a payload that holds text runs and no other. A view of the message itself where
        the payload is one stretch of it, as the lines of a leaf are (the plain lines between its
        tokens are checked to be the bytes of the message at that place); the bytes joined, a copy,
        where it is not."""
        source = self.source
        if source is None:
            raise RunsError("a run of text lines has no message to be read from")
        parts = self._token.split(payload)
        first, end = self._texts[int(parts[1])]
        lead = parts[0].encode("ascii", "surrogateescape")
        begin = first - len(lead)
        one_stretch = begin >= 0 and source[begin:first] == lead
        at = end
        for position in range(2, len(parts)):
            if not one_stretch:
                break
            part = parts[position]
            if position % 2:
                start, finish = self._texts[int(part)]
                one_stretch = start == at
                at = finish
            elif part:
                data = part.encode("ascii", "surrogateescape")
                one_stretch = source[at : at + len(data)] == data
                at += len(data)
        if one_stretch:
            return source[begin:at]
        return b"".join(
            source[self._texts[int(part)][0] : self._texts[int(part)][1]]
            if position % 2
            else part.encode("ascii", "surrogateescape")
            for position, part in enumerate(parts)
        )

    def write_text(self, payload: str, out: Any, newline: bytes) -> None:
        """Write ``payload`` (the text of a leaf that keeps runs of text lines: tokens and the lines
        between them) to ``out`` as the generator writes its text: every line end of it, CRLF, a
        lone CR or a lone LF, as ``newline``, and no line end added. The bytes of a run are written
        from the message a piece at a time (a piece never ends between the CR and the LF of one line
        end), where the generator cuts a text into a list of its lines to write them one by one.
        Raises :class:`RunsError` where a token is not a run of text lines."""
        source = self.source
        if source is None:
            raise RunsError("a run of text lines has no message to be read from")
        parts = self._token.split(payload)
        for position, part in enumerate(parts):
            if not position % 2:
                if part:
                    out.write(_LINE_ENDS.sub(newline, part.encode("ascii", "surrogateescape")))
                continue
            where = self._texts.get(int(part))
            if where is None:
                raise RunsError("a token that is no run of text lines was written")
            at, end = where
            while at < end:
                stop = min(end, at + _STRETCH_BYTES)
                if stop < end and source[stop - 1] == 13 and source[stop] == 10:
                    stop += 1  # (a CR and the LF after it are one line end)
                out.write(_LINE_ENDS.sub(newline, source[at:stop]))
                at = stop

    def leaked(self, root: Any) -> bool:
        """Whether a token is left in the text of an entity of the tree under ``root``. A leaf that
        keeps runs of text lines as such (:class:`DecodedMessage`) has them in its text, and a
        preamble or an epilogue that holds nothing else is made the text it stands for when it is
        read (:class:`_RunsEntity`): they are no mistake."""
        stack = [root]
        while stack:
            entity = stack.pop()
            payload = entity._payload
            if isinstance(payload, list):
                stack.extend(payload)
            elif (
                isinstance(payload, str)
                and self.mark in payload
                and not (entity._text_pending and self.holds_only_text(payload))
            ):
                return True
            for text in (entity._preamble_text, entity._epilogue_text):
                if isinstance(text, str) and self.mark in text and not self.holds_only_text(text):
                    return True
        return False


def _find_runs(text: str) -> list[tuple[int, int, int, str]]:
    """The runs of whole base64 lines in ``text`` (the lines of a piece of the stream, joined):
    ``(start, end, width, eol)``, each starting at a line start and ending after a line end."""
    found: list[tuple[int, int, int, str]] = []
    at = 0
    while True:
        candidate = _RUN_CANDIDATE.search(text, at)
        if candidate is None:
            return found
        width, eol = len(candidate.group(1)), candidate.group(2)
        run = _run_pattern(width, eol).match(text, candidate.start()) if width % 4 == 0 else None
        if run is None:
            at = candidate.end()
            continue
        found.append((run.start(), run.end(), width, eol))
        at = run.end()


@dataclass(slots=True)
class Skeleton:
    """A message as the parser was given it, its runs of base64 lines tokens (``text``, small), and
    the runs (:class:`_Runs`, kept) that hold what the tokens stand for: what a send that rewrites
    a draft's body parses, writes out and reads again, instead of the draft."""

    text: bytes
    runs: _Runs


#: The matcher of the feed parser that ends a block of a ``message/delivery-status`` at a blank
#: line.
_BLANK_LINE_MATCHER: Any = getattr(getattr(_FEEDPARSER, "NLCRE", None), "match", None)
#: What the stream records of a matcher on the stack that takes a blank line (the end of a block of
#: a ``message/delivery-status``). The other kind it knows is the text of a boundary delimiter
#: (``"--"`` and the boundary), a ``str``: see :meth:`_RunSubFile.push_eof_matcher`.
_BLANK_LINES = object()

#: The lines of a text as the input of the feed parser cuts it (``StringIO(newline="")``): a line
#: ends at CRLF, at a lone CR or at a lone LF, and the last one may end at none.
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
#: A partial line of this many characters or more (a line of megabytes, whose end has not come) is
#: not left in the standard library's ``StringIO``: it widens what it holds to four bytes a
#: character when the line ends (:meth:`_RunSubFile.push`).
_LONG_PARTIAL = 256 * 1024
#: The start of a line that begins with ``--``, as every boundary line does.
_DASH_LINE = re.compile(r"(?<![^\r\n])--")
#: How much of a stretch of text the stream compares with the message, and writes, at a time.
_STRETCH_BYTES = 64 * 1024
#: The line ends of a text, as the generator turns each into the policy's.
_LINE_ENDS = re.compile(rb"\r\n|\r|\n")


class _ProbeMessage(Message):
    """The entity of the parse that tells which matcher the feed parser makes of a boundary
    (:func:`_boundary_matcher`): the boundary it says is the one it was given."""

    def __init__(self, boundary: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._probe_boundary = boundary

    def get_boundary(self, failobj: Any = None) -> Any:
        return self._probe_boundary


class _MatcherSpy(BufferedSubFile):
    """The input of that parse: it keeps the matchers the parser pushes on its stack."""

    def __init__(self) -> None:
        super().__init__()
        self.pushed: list[Any] = []

    def push_eof_matcher(self, pred: Any) -> None:
        self.pushed.append(pred)
        super().push_eof_matcher(pred)


def _boundary_matcher(boundary: str) -> Any:
    """The matcher the feed parser makes of ``boundary``, to end the part it is reading at a line
    of the multipart (the one it pushes on the stack of its input when a part begins), as the
    parser makes it and not as this module thinks it does: a tiny multipart of that boundary is
    parsed and the matcher the parser pushed is the answer. None where it pushed none (a boundary
    that is no line: it holds a line end) or the parse failed.

    The matcher of the multipart whose preamble the parser is reading is not on the stack yet
    (:meth:`_RunSubFile._in_preamble`), and this is how its lines are told from the text."""
    try:
        parser = _FEEDPARSER.FeedParser(
            lambda policy: _ProbeMessage(boundary, policy=policy), policy=COMPAT32_POLICY
        )
        spy = _MatcherSpy()
        parser._input = spy
        parser.feed("Content-Type: multipart/mixed\r\n\r\n--" + boundary + "\r\n\r\nx\r\n")
        parser.close()
    except Exception:  # noqa: BLE001 - whatever the parser does with it, the lines are not taken
        return None
    return spy.pushed[0] if len(spy.pushed) == 1 else None


def _takes_a_delimiter(matcher: Any, delimiter: str) -> bool:
    """Whether ``matcher`` takes the lines of the boundary delimiter ``delimiter`` (``"--"`` and a
    boundary) -- the delimiter alone, with the closing dashes, with trailing blanks, with any
    line end -- and not a line that does not begin with it. The stream relies on the second half:
    a line that does not begin with the delimiter is no boundary line of that multipart, so it is
    text. The standard library makes the matcher of the delimiter, and nothing else tells what
    it takes, so this asks it; a matcher that answers otherwise is not known."""
    try:
        takes = ("", "\r\n", "\n", "\r", "--\n", "--\r\n", "  \t\n", "--  \r\n")
        if not all(matcher(delimiter + tail) for tail in takes):
            return False
        leaves = (
            " " + delimiter + "\n",
            "\t" + delimiter + "\n",
            "x" + delimiter + "\n",
            "-" + delimiter,
            delimiter + "x\n",
            delimiter[:-1] + "\n",
            delimiter[1:] + "\n",
        )
        swapped = delimiter.swapcase()
        if swapped != delimiter:
            leaves += (swapped + "\n",)
        return not any(matcher(line) for line in leaves)
    except Exception:  # noqa: BLE001 - a matcher that cannot be asked is not known
        return False


class _RunSubFile(BufferedSubFile):
    """The input of a lean parse: the lines the feed parser reads, with each run of base64 lines
    taken out as it arrives and one line in its place (:class:`_Runs`).

    **Runs of text lines** are taken the same way from the lines that a
    loop of the parser is sure to read as the text of a part, whatever they say. The parser reads
    that text in a loop (``for line in self._input``) that does nothing with a line but keep it:
    the text of a leaf, the lines of an epilogue, what a multipart with no boundary has for a
    payload. The loop ends at the first line that one of the matchers on the stack of the input
    takes (the boundary lines of the multiparts it is inside, a blank line inside a
    ``message/delivery-status``), and at nothing else. So when the parser waits for the next piece
    of the stream inside such a loop, the leading lines of that piece that no matcher takes are
    lines it will read and keep: one token stands for them (:meth:`_taking_text`).

    That the parser is in such a loop is known from what it tells the stream: the read that was
    answered last was an iteration of the input (the loops that scan for a boundary call
    ``readline`` themselves), and it is not collecting the header block of an entity, which it does
    in the same kind of loop (:meth:`watch`: the start of an entity, and the end of its header
    block). A parser that is not in such a loop is given every line as it is. Where the parser or
    the stack is not what this was written for, nothing is taken: the lines go as they always did.

    **Which matchers are on the stack** is not read from the matchers (a function of the standard
    library whose make changed between 3.12 and 3.13: a ``match`` of a compiled pattern, then a
    closure) but recorded when the parser pushes them (:meth:`push_eof_matcher`): the matcher of a
    delivery-status block takes blank lines, the matcher of a multipart takes the lines of the
    boundary the parser asked the entity for, which begin with ``"--"`` and the boundary
    (:func:`_takes_a_delimiter` asks the matcher itself, and what it does not take is text). A
    matcher that is neither is not known, and nothing is taken while it is on the stack.

    **The preamble of a multipart** is read by ``readline``, a line at a time, up to
    the first line of the multipart's own boundary, whose matcher is not on the stack yet (the
    parser pushes it when the first part begins): it keeps the lines before that. The stream tells
    that the parser is in that loop from the entity (the last whose header block ended is the one
    the parser is reading, it asked that entity for its boundary, no line has been read back and no
    loop ended since: :meth:`_in_preamble`) and takes the lines that neither the stack's matchers
    nor the multipart's own take, the matcher the standard library makes of that boundary
    (:func:`_boundary_matcher`).

    **Blank lines** are text to every loop that keeps lines. (The one place a parser treats the
    first line of what it keeps alone is the strip of a line end at the front of an epilogue, and
    what it strips is the empty string that stands for the line end of the closing boundary: it is
    never a blank line of the text.)

    **A line of megabytes** is not cut into lines by the standard library's ``StringIO``, which
    holds a text four bytes a character when it is read (:meth:`push`), and its bytes are compared
    with the message a piece at a time.
    """

    def __init__(self, runs: _Runs, raw: bytes | None = None, *, check: bool = False) -> None:
        super().__init__()
        self._runs = runs
        #: Whether runs of text lines are taken from this stream, which is the message ``raw``.
        self._text = False
        if runs.text and raw is not None:
            self._text = True
            runs.source = memoryview(raw)
        #: The stream of a structure check (:func:`check_mime_structure`): nobody reads the text of
        #: a leaf, so the lines of any part are taken, and runs of base64 lines are text like the
        #: rest (nothing is decoded).
        self._check = check
        #: Where in the message the lines pushed so far end.
        self._at = 0
        #: The read answered last was an iteration of the input, not a call to ``readline``.
        self._iterating = False
        #: The parser is collecting the header block of an entity.
        self._heading = True
        #: The parser the stream is watching (:meth:`watch`).
        self._parser: Any = None
        #: The entity whose header block the parser finished last, and whether it has read a line
        #: back, or a read has ended (a matcher took the line, or there was no more), since.
        self._headed: Any = None
        self._unread = False
        self._left = False
        #: What each matcher on the stack takes (:meth:`push_eof_matcher`), in the order of the
        #: stack: ``_BLANK_LINES``, the delimiter of a boundary, or None for a matcher not known.
        self._kinds: list[Any] = []
        #: The matcher the standard library makes of a boundary (:func:`_boundary_matcher`).
        self._matchers: dict[str, Any] = {}
        #: What the entity the parser is reading is read as, for the entity it was asked of:
        #: ``(entity, its lines are text, it is a leaf of base64)`` (:meth:`_classify`).
        self._reading: tuple[Any, bool, bool] | None = None
        #: A partial line of megabytes, the pieces it came in (:meth:`push`).
        self._long: list[str] | None = None

    def watch(self, parser: Any) -> None:
        """Hear from ``parser`` when it starts an entity and when it has the header block of one,
        until :meth:`unwatch`, and keep it to ask which entity it is reading. A parser that cannot
        be heard from (the standard library's has no such methods) is given no text runs."""
        if not self._text:
            return
        try:
            started = parser._new_message
            headed = parser._parse_headers
            parser._cur  # noqa: B018 - (the entity it is reading: asked at every piece)
        except AttributeError:
            self._text = False
            return

        def new_message() -> Any:
            self._heading = True
            return started()

        def parse_headers(lines: list[str]) -> Any:
            self._heading = False
            self._headed = parser._cur
            self._unread = self._left = False
            return headed(lines)

        parser._new_message = new_message
        parser._parse_headers = parse_headers
        self._parser = parser

    def unwatch(self, parser: Any) -> None:
        """Take back what :meth:`watch` set on ``parser``: the two functions refer to the stream and
        to the parser's own methods, and the stream to the parser, which are reference cycles that
        would keep the last part of the tree alive until the collector next ran."""
        for name in ("_new_message", "_parse_headers"):
            parser.__dict__.pop(name, None)
        self._parser = self._headed = self._reading = None

    def _reads_text(self) -> bool:
        """Whether the lines of the entity the parser is reading are lines for the stream to take
        as runs of text: its type is no ``message/*`` (whose lines are the header block and the
        body of another entity, never a payload) and holds no encoded word (which could decode to
        another), and it is not a leaf that declares ``base64`` and nothing else
        (:meth:`_reads_base64`: the lean reader decodes that from the runs of base64 lines, which
        are the stream's other kind of run, and from runs of text where its lines are none).
        (The stream of a structure check reads no part, and takes the lines of any.)

        The type of the entity does not matter beyond that: a part that is no text (an
        ``application/octet-stream`` of 8-bit lines, a ``binary`` image) is asked for its bytes,
        and the bytes of its lines are the message's own, as the text of a ``text/*`` part is.
        (Once only ``text/*`` and ``multipart/*`` were read this way, and any other
        type of a sender's choosing kept a line object for each line: 11.8 x the message.)

        Neither does the transfer encoding matter, whichever the lean reader reads: a leaf it
        decodes (base64, with a comment after it or in an encoded word, quoted-printable,
        uuencoded) is decoded from the stretches of the message the tokens stand for, one it does
        not is given them as its bytes. (Once a transfer encoding that named base64
        in any form but the word alone kept a line object for each line: 12.8 x the message.) A
        multipart that has its boundary (the parser asked for it: :meth:`_in_preamble`) is read as
        text whatever its transfer encoding says: its encoding is nothing the parser decodes, and
        its preamble and its epilogue are the text of the lines.

        It is asked of the entity's header fields as they were stored: no header is read for it
        (a header read is charged to the parse's budgets, and it would be read at another moment
        than it was). So a type that holds an encoded word is not read as text, and neither is an
        entity the parser cannot be asked of. It is asked once of an entity: its fields do not
        change after its header block."""
        entity = getattr(self._parser, "_cur", None)
        if entity is None:
            return False
        if self._check:
            return True
        return self._classify(entity)[0]

    def _reads_base64(self) -> bool:
        """Whether the entity the parser is reading is a leaf whose transfer encoding is ``base64``
        and nothing else (one field, that word, in any case, with no blanks around it: then the
        lean reader's answer to the same question is the same too): its lines are taken as runs of
        base64 lines, as the lean reader decodes them where they arrive, and what is not one as
        runs of text lines, and the leaf is decoded from them a piece at a time
        (:meth:`_Runs.decode`)."""
        entity = getattr(self._parser, "_cur", None)
        if entity is None or self._check:
            return False
        return self._classify(entity)[1]

    def _classify(self, entity: Any) -> tuple[bool, bool]:
        """``(read as text, read as base64)`` of ``entity``, from its header fields as stored, asked
        once of an entity."""
        known = self._reading
        if known is not None and known[0] is entity:
            return known[1], known[2]
        type_odd = False  # a type that is no entity of lines: a message/*, an encoded word
        encoding_odd = False  # an encoding the stream cannot tell: an encoded word
        multipart = False
        exact = False  # the encoding is the word base64 alone
        fields = 0
        for name, value in entity.raw_items():
            lowered = name.lower()
            if lowered == "content-transfer-encoding":
                fields += 1
                if not isinstance(value, str) or "=?" in value:
                    encoding_odd = True
                else:
                    exact = value.strip().lower() == "base64"
            elif lowered == "content-type":
                if not isinstance(value, str) or "=?" in value:
                    type_odd = True
                else:
                    kind = value.lstrip().lower()
                    if kind.startswith("message/"):
                        type_odd = True
                    elif kind.startswith("multipart/"):
                        multipart = True
        with_boundary = multipart and isinstance(getattr(entity, "_boundary_seen", None), str)
        leaf_base64 = (
            not type_odd and not with_boundary and not encoding_odd and fields == 1 and exact
        )
        text = not type_odd and not leaf_base64
        self._reading = (entity, text, leaf_base64)
        return text, leaf_base64

    def readline(self) -> Any:
        self._iterating = False
        line = super().readline()
        if line == "":
            self._left = True  # (a matcher took the line, or the message is over: a loop ended)
        return line

    def __next__(self) -> Any:
        line = self.readline()
        self._iterating = True  # (``readline`` said it was not: this is the iteration's)
        if line == "":
            raise StopIteration
        return line

    def unreadline(self, line: str) -> None:
        self._unread = True
        super().unreadline(line)

    def push_eof_matcher(self, pred: Any) -> None:
        super().push_eof_matcher(pred)
        # (what is asked about is what is on the stack, which is what ``readline`` asks of lines)
        top = self._eofstack[-1] if self._eofstack else pred
        self._kinds.append(self._kind_of(top) if self._text else None)

    def pop_eof_matcher(self) -> Any:
        pred = super().pop_eof_matcher()
        if self._kinds:
            self._kinds.pop()
        return pred

    def _kind_of(self, pred: Any) -> Any:
        """What the matcher the parser pushed takes, as far as the stream relies on it:
        ``_BLANK_LINES`` for the matcher of a delivery-status block, the delimiter (``"--"`` and the
        boundary) for the matcher of a multipart, whose boundary is the one the parser asked of the
        entity it pushes the matcher for, if the matcher takes the lines of that delimiter and no
        line that does not begin with it. None for any other matcher: it is not known."""
        if pred == _BLANK_LINE_MATCHER:
            return _BLANK_LINES
        boundary = getattr(getattr(self._parser, "_cur", None), "_boundary_seen", None)
        if isinstance(boundary, str) and _takes_a_delimiter(pred, "--" + boundary):
            return "--" + boundary
        return None

    def push(self, data: str) -> None:
        """The standard library's ``push``, except for a line of megabytes: the text it keeps of a
        partial line is a ``StringIO``, which holds it as it came until the line ends and then four
        bytes a character (a line of 8 MiB was 5 x the message at that moment, whatever came of
        it), so a partial line past :data:`_LONG_PARTIAL` is kept as the pieces it came in, and
        cut into lines when it ends, in one place and one text (:meth:`_crack`)."""
        pieces = self._long
        if pieces is not None:
            pieces.append(data)
            if "\n" in data or "\r" in data:
                self._long = None
                self._crack(pieces)
            return
        if "\n" in data or "\r" in data or self._partial.tell() + len(data) <= _LONG_PARTIAL:
            super().push(data)
            return
        self._long = [self._partial.getvalue(), data]
        self._partial.seek(0)
        self._partial.truncate()

    def _crack(self, pieces: list[str]) -> None:
        """The lines of the text the ``pieces`` make, the last of which is kept as the partial line
        if it does not end in a line feed (the standard library keeps a last line that ends in a
        carriage return, which a line feed may follow in the next piece).

        A line of megabytes is held once at a time: the pieces are let go of when they are joined,
        and the text when it is cut (a line of 8 MiB followed by an empty line and a boundary was
        held as the pieces, the text, its line cut from it and the join the stream makes of the
        lines: 4 x the message)."""
        text = "".join(pieces)
        pieces.clear()
        parts = _LINES.findall(text)
        del text
        if parts and not parts[-1].endswith("\n"):
            rest = parts.pop()
            if len(rest) > _LONG_PARTIAL:
                self._long = [rest]
            else:
                self._partial.write(rest)
        self.pushlines(parts)

    def close(self) -> None:
        if self._long is None:
            super().close()
            return
        pieces, self._long = self._long, None
        text = "".join(pieces)
        pieces.clear()
        lines = _LINES.findall(text)
        del text
        self.pushlines(lines)
        self._closed = True

    def pushlines(self, lines: list[str]) -> None:
        # (the lines the parser is sure to read as text are the text runs' and, where there are
        # none, the lines of base64 are the base64 runs': a text of lines that look like base64 is
        # no base64)
        out = self._taking_text(lines) if self._text else lines
        if out is lines and not self._check:
            out = self._taking(lines, self._leading(lines, base64=True) if self._text else None)
        if self._text:
            self._at += sum(map(len, lines))
        if self._runs.keep:
            self._runs.record("".join(out))
        super().pushlines(out)

    def _stack(self) -> tuple[tuple[str, ...], bool] | None:
        """What the matchers on the stack take: ``(the delimiters of the boundary lines, whether
        blank lines)``. None when one of them is not known (:meth:`push_eof_matcher`), or the stack
        is not what the stream recorded: it is not known to take no other line."""
        kinds = self._kinds
        if len(kinds) != len(self._eofstack):
            return None
        delimiters: list[str] = []
        blanks = False
        for kind in kinds:
            if kind is _BLANK_LINES:
                blanks = True
            elif isinstance(kind, str):
                delimiters.append(kind)
            else:
                return None
        return tuple(delimiters), blanks

    def _in_preamble(self) -> str | None:
        """The boundary of the multipart whose preamble the parser is waiting to read, else None.

        The parser reads the preamble with ``readline`` (the loop scans for the boundary line, whose
        matcher it pushes once the first part begins), and there is no other state in which it
        waits after a header block with only ``readline`` calls behind it. It is in that state when
        the entity it is reading is the one whose header block ended last (a part, once begun, has
        a block of its own), it has asked that entity for its boundary (the multipart branch does,
        and that is the boundary it scans for: the entity keeps what it answered first,
        ``_boundary_seen``), it has not read a line back (the first line of the boundary is, when
        the preamble ends) and no read has ended since (a line taken by a matcher of the stack, or
        the end of the message, ends the loop)."""
        entity = getattr(self._parser, "_cur", None)
        if entity is None or entity is not self._headed or self._unread or self._left:
            return None
        boundary = getattr(entity, "_boundary_seen", None)
        return boundary if isinstance(boundary, str) else None

    def _matcher_of(self, boundary: str) -> Any:
        """The matcher of the multipart of ``boundary`` as the standard library makes it
        (:func:`_boundary_matcher`), if it takes the lines of its delimiter and no other; else
        None."""
        known = self._matchers
        if boundary not in known:
            found = _boundary_matcher(boundary)
            if found is not None and not _takes_a_delimiter(found, "--" + boundary):
                found = None
            if len(known) >= 64:
                known.clear()
            known[boundary] = found
        return known[boundary]

    def _taking_text(self, lines: list[str]) -> list[str]:
        """``lines`` with the leading ones that the parser will read and keep as the text of a part
        (or of a preamble, or an epilogue) taken out, one line in their place (the very list when
        there is none).

        The parser waits for these lines inside a loop that keeps what it reads (see the class),
        and the loop ends at the first line a matcher takes: ``readline`` asks the matchers of the
        stack of every line, so these are asked here, of the lines they could take (those that begin
        with the delimiter of a boundary on the stack, a blank line when the stack has the matcher
        of a delivery-status block). In a preamble the multipart's own matcher is asked too. The
        lines before the first one a matcher takes are the stretch, blank lines at its start
        included; a stretch shorter than :data:`_TEXT_RUN_BYTES` is not taken.

        The token stands for the stretch but for the line end of its last line, which ends the
        token's own line, as for a run of base64 lines; what it stands for is the message itself
        from ``self._at``, and is compared with the lines before the token is made, a piece at a
        time."""
        found = self._leading(lines)
        if found is None:
            return lines
        end, text, starts = found
        if starts[end] < _TEXT_RUN_BYTES:
            return lines
        first, last = self._at, self._at + starts[end]
        if not self._same_as_source(text, starts[end], first):
            self._text = False  # (the lines are not where they were taken to be: no more are taken)
            return lines
        eol = _eol_of(lines[end - 1])
        token = self._runs.add_text(first, last - len(eol)) + eol
        return [token, *lines[end:]]

    def _leading(
        self, lines: list[str], *, base64: bool = False
    ) -> tuple[int, str, list[int]] | None:
        """The lines at the front of ``lines`` that the parser is sure to read and keep, as ``(end,
        text, starts)``: ``end`` is the index of the first line a matcher takes (``len(lines)`` when
        none does), ``text`` the lines joined and ``starts`` where each begins in it. None where the
        parser is not waiting for such lines: it collects a header block, lines are queued that it
        has not read, the entity is not one whose lines these are (``base64`` asks for a leaf that
        declares base64, else for lines of text: :meth:`_classify`), the stack of matchers is not
        known, or a piece of less than :data:`_TEXT_RUN_BYTES` has nothing to take."""
        source = self._runs.source
        if not lines or source is None or self._lines or self._heading:
            return None
        if base64 and (not self._iterating or not self._reads_base64()):
            return None
        if sum(map(len, lines)) < _TEXT_RUN_BYTES:
            return None
        own = None
        delimiters: tuple[str, ...] = ()
        if not self._iterating:
            boundary = self._in_preamble()
            own = None if boundary is None else self._matcher_of(boundary)
            if boundary is None or own is None:
                return None
            delimiters = ("--" + boundary,)
        if not base64 and not self._reads_text():
            return None
        stack = self._stack()
        if stack is None:
            return None
        delimiters += stack[0]
        blanks = stack[1]
        text = "".join(lines)
        starts = list(accumulate(map(len, lines), initial=0))
        end = len(lines)
        if blanks or (delimiters and "--" in text):
            takers = [*reversed(self._eofstack)]
            if own is not None:
                takers.append(own)
            end = self._first_taken(lines, text, starts, delimiters, blanks, takers)
        return end, text, starts

    @staticmethod
    def _first_taken(
        lines: list[str],
        text: str,
        starts: list[int],
        delimiters: tuple[str, ...],
        blanks: bool,
        takers: list[Any],
    ) -> int:
        """The index of the first of ``lines`` that one of ``takers`` takes, else ``len(lines)``.
        Only a line that begins with a delimiter, or is blank where blank lines are taken, is asked:
        the lines that begin with ``--`` are found in the text without a visit to the others."""
        if not blanks:
            for found in _DASH_LINE.finditer(text):
                index = bisect.bisect_right(starts, found.start()) - 1
                line = lines[index]
                if line.startswith(delimiters) and any(taker(line) for taker in takers):
                    return index
            return len(lines)
        for index, line in enumerate(lines):
            if (line[:1] in ("\r", "\n") or line.startswith(delimiters)) and any(
                taker(line) for taker in takers
            ):
                return index
        return len(lines)

    def _same_as_source(self, text: str, length: int, first: int, begin: int = 0) -> bool:
        """Whether ``length`` characters of ``text`` from ``begin`` are the bytes of the message
        from ``first`` (compared a piece at a time: a line of megabytes is no copy of itself)."""
        source = self._runs.source
        assert source is not None
        try:
            for at in range(0, length, _STRETCH_BYTES):
                piece = text[begin + at : begin + min(length, at + _STRETCH_BYTES)]
                if source[first + at : first + at + len(piece)] != piece.encode(
                    "ascii", "surrogateescape"
                ):
                    return False
        except UnicodeEncodeError:
            return False
        return True

    def _taking(
        self, lines: list[str], leading: tuple[int, str, list[int]] | None = None
    ) -> list[str]:
        """``lines`` with each run of base64 lines in them taken out, one line in its place (the
        very list when there is none).

        ``leading`` is what :meth:`_leading` says of the piece when the parser waits for it inside
        the body of a leaf that declares base64: the lines before ``end`` are lines it
        keeps. What of them is not a run of base64 lines, before it, between two and after it, is
        taken as a run of text lines where it is :data:`_TEXT_RUN_BYTES` or more: base64 that is
        not wrapped at one width, or is no base64, costs the stretch of the message it is and not
        a line object for each line. (The lean reader decodes the leaf from the pieces, runs and
        stretches alike: :meth:`_Runs.decode`.)"""
        count = len(lines)
        end, text, starts = leading if leading is not None else (0, None, None)
        spans: list[tuple[int, int, int, int, int, str]] = []
        if count >= _RUN_LINES:
            # Five lines of the piece are looked at before the piece is searched: a run of
            # _RUN_LINES lines or more in a piece of hundreds of lines is nearly always across one
            # of them, and a piece of text (a large HTML body, say) is not searched at all.
            probes = (
                lines[0],
                lines[count // 4],
                lines[count // 2],
                lines[count * 3 // 4],
                lines[-1],
            )
            if any(_RUN_LINE.fullmatch(line) for line in probes):
                if text is None:
                    text = "".join(lines)
                found = _find_runs(text)
                if found:
                    if starts is None:
                        starts = list(accumulate(map(len, lines), initial=0))
                    for start, stop, width, eol in found:
                        first = bisect.bisect_left(starts, start)
                        last = bisect.bisect_left(starts, stop)
                        if starts[first] != start or starts[last] != stop:  # pragma: no cover
                            return lines
                        spans.append((first, last, start, stop, width, eol))
        if not spans and not end:
            return lines
        assert text is not None and starts is not None
        out: list[str] = []
        at = 0
        changed = False
        for first, last, start, stop, width, eol in spans:
            changed |= self._keep(out, lines, text, starts, at, first, end)
            data = binascii.a2b_base64(text[start:stop].encode("ascii").translate(None, b"\r\n"))
            place = (self._at + start, self._at + stop - len(eol)) if self._text else None
            out.append(self._runs.add(data, width, eol, place) + eol)
            changed = True
            at = last
        changed |= self._keep(out, lines, text, starts, at, count, end)
        return out if changed else lines

    def _keep(
        self,
        out: list[str],
        lines: list[str],
        text: str,
        starts: list[int],
        begin: int,
        stop: int,
        end: int,
    ) -> bool:
        """Add ``lines[begin:stop]`` to ``out``: those before ``end`` (the lines a leaf that
        declares base64 keeps) as one run of text lines if the line objects they would be cost
        :data:`_STRETCH_COST` bytes or more (:data:`_LINE_COST` for each and their characters) and
        they are the message's own lines, else as they are. Whether it took a run."""
        mid = min(stop, end)
        if (
            mid > begin
            and (mid - begin) * _LINE_COST + starts[mid] - starts[begin] >= _STRETCH_COST
        ):
            first = self._at + starts[begin]
            if self._same_as_source(text, starts[mid] - starts[begin], first, starts[begin]):
                eol = _eol_of(lines[mid - 1])
                out.append(self._runs.add_text(first, self._at + starts[mid] - len(eol)) + eol)
                out.extend(lines[mid:stop])
                return True
            self._text = False  # (the lines are not where they were taken to be: no more are taken)
        out.extend(lines[begin:stop])
        return False


class LeanTreeError(RuntimeError):
    """A lean tree was asked for what it let go of (the text of a leaf), or to be written out."""


class _RunsEntity(_WritableMessage):
    """An entity of a parse that may have runs of base64 lines (:class:`_Runs`): the preamble and
    the epilogue of a multipart are given the lines of the runs back (:meth:`_with_lines`), and so
    is the text of a leaf unless the entity is one that keeps them as tokens or decodes them.

    **A preamble or an epilogue that is runs of text lines alone** stays the tokens
    until it is read, and is made the text then, once: nothing reads either of a tree the
    reading walks (they are written out by the generator, and compared by the self-test), so a
    multipart with a preamble or an epilogue of megabytes costs what its tokens do."""

    #: The runs of base64 lines taken out of the stream of this parse (:class:`_Runs`), or None.
    _runs: Any = None
    _preamble_text: Any = None
    _epilogue_text: Any = None
    #: The text of this leaf is tokens that stand for runs of text lines of the message, which its
    #: reader is given as the message's own bytes (:meth:`DecodedMessage.text_payload`).
    _text_pending = False
    #: The boundary the parser asked this entity for first, which is the one it scans for the lines
    #: of this multipart with (:meth:`_RunSubFile._in_preamble`).
    _boundary_seen: str | None = None
    #: The generator that writes this multipart asks for its preamble and epilogue as they are
    #: stored, tokens and all, and writes the runs from the message (:class:`_RunsGenerator`).
    _edges_raw = False

    def get_boundary(self, failobj: Any = None) -> Any:
        found = super().get_boundary(failobj)
        if self._boundary_seen is None and isinstance(found, str):
            self._boundary_seen = found
        return found

    def _with_lines(self, text: Any) -> Any:
        """``text`` as the parser read it: the lines of the runs in it, if any, back in place."""
        runs = self._runs
        if runs is not None and isinstance(text, str) and runs.has(text):
            return runs.expand(text)
        return text

    def _lazy_lines(self, text: Any) -> Any:
        """``text`` as the parser read it, where it holds runs of base64 lines: the lines back in
        place (as the stretch of the message they were, where the stream knew it). Runs of text
        lines alone stay what they are, tokens that stand for the message's own lines, until the
        text is read."""
        runs = self._runs
        if runs is not None and isinstance(text, str) and runs.has(text):
            text = runs.give_base64_back(text)
            return text if runs.holds_only_text(text) else runs.expand(text)
        return text

    def _stored(self, text: Any) -> bool:
        """Whether a preamble or an epilogue is asked for as it is stored, tokens and all: by the
        generator that writes it from the message, and by the parser that is still building the tree
        (it takes the last line end off the epilogue of the multipart it has finished; the line end
        is the last character of the tokens' text as well as of the text)."""
        runs = self._runs
        return self._edges_raw or (runs is not None and runs.parsing and isinstance(text, str))

    @property
    def preamble(self) -> Any:
        text = self._preamble_text
        if (
            not self._stored(text)
            and self._runs is not None
            and isinstance(text, str)
            and self._runs.has(text)
        ):
            text = self._preamble_text = self._runs.expand(text)
        return text

    @preamble.setter
    def preamble(self, text: Any) -> None:
        self._preamble_text = self._lazy_lines(text)

    @property
    def epilogue(self) -> Any:
        text = self._epilogue_text
        if (
            not self._stored(text)
            and self._runs is not None
            and isinstance(text, str)
            and self._runs.has(text)
        ):
            text = self._epilogue_text = self._runs.expand(text)
        return text

    @epilogue.setter
    def epilogue(self, text: Any) -> None:
        self._epilogue_text = self._lazy_lines(text)


class _CheckMessage(Message):
    """The entity of the parse that checks the structure of a message
    (:func:`check_mime_structure`): the plain ``Message`` of ``compat32``, which keeps the boundary
    the parser asked of it first, as a :class:`_RunsEntity` does."""

    _boundary_seen: str | None = None

    def get_boundary(self, failobj: Any = None) -> Any:
        found = super().get_boundary(failobj)
        if self._boundary_seen is None and isinstance(found, str):
            self._boundary_seen = found
        return found


class _RunsGenerator(_MultipartAsWritten):
    """The standard library's ``BytesGenerator``, which writes the text of a leaf that keeps runs of
    text lines (:class:`DecodedMessage`) from the message the tree was parsed from, and any other
    large text a piece at a time. Everything else, the header block of every entity, the
    boundaries, the nesting, is the standard library's own code.

    The text of a leaf is written by ``_write_lines``, which cuts it into a list of its lines and
    writes each with the policy's line end (a list of a line object for each line: 13.9 x a text of
    lines of three characters, and the same for the preamble and the epilogue of a multipart); that
    is the same bytes as the text with each line end made the policy's, and :meth:`_Runs.write_text`
    and :meth:`_write_lines` write those a piece at a time. (For a policy whose transfer encoding is
    ``8bit`` and a text whose ``From `` lines are not mangled: a policy that asks for ``7bit`` has
    the generator encode a text that holds 8-bit bytes, with a copy of the leaf, which a lean tree
    does not give, and such a tree is refused as it was.)"""

    #: The runs of the parse, while the preamble and the epilogue of a multipart are written
    #: (:meth:`_handle_multipart`).
    _edges_of: Any = None

    def _handle_multipart(self, msg: Any) -> None:
        """A multipart's preamble and epilogue that are runs of text lines are written from the
        message, a piece at a time, and never made the text (a forwarded message whose
        multipart had a preamble and an epilogue of 4 MiB each held both as texts beside the
        message it wrote, 2.6 x). The rest is the standard library's."""
        runs = getattr(msg, "_runs", None)
        if runs is None or self._mangle_from_ or not hasattr(msg, "_edges_raw"):
            super()._handle_multipart(msg)
            return
        msg._edges_raw = True
        self._edges_of = runs
        try:
            super()._handle_multipart(msg)
        finally:
            msg._edges_raw = False
            self._edges_of = None

    def _write_lines(self, lines: str) -> None:
        runs = self._edges_of
        if runs is not None and lines and runs.has(lines):
            runs.write_text(lines, self._fp, self._encoded_NL)
            return
        if not lines or len(lines) < 2 * _STRETCH_BYTES:
            super()._write_lines(lines)
            return
        size, at = len(lines), 0
        while at < size:
            stop = min(size, at + _STRETCH_BYTES)
            if stop < size and lines[stop - 1] == "\r" and lines[stop] == "\n":
                stop += 1  # (a CR and the LF after it are one line end)
            piece = lines[at:stop].encode("ascii", "surrogateescape")
            self._fp.write(_LINE_ENDS.sub(self._encoded_NL, piece))
            at = stop

    def _handle_text(self, msg: Any) -> None:
        if getattr(msg, "_text_pending", False):
            if self._mangle_from_ or self.policy.cte_type != "8bit":
                raise LeanTreeError(
                    "a leaf that keeps its text as a place in the message it was parsed from is "
                    "written by a policy of 8-bit text that does not mangle From lines"
                )
            msg._runs.write_text(msg._payload, self._fp, self._encoded_NL)
            return
        super()._handle_text(msg)

    _writeBody = _handle_text  # noqa: N815 - the standard library's name for the default handler


class LeanMessage(_RunsEntity):
    """An entity of a tree that ONE reader walks once and nobody writes back out: a leaf lets go of
    its text as soon as the parser has set it, keeping only what that reader will ask of it
    (:meth:`_let_go`).

    The tree of a message of megabytes holds every base64 part as text (1.0 x the message), and
    the reader decodes each part from it (4.4 x the part while that runs, and its bytes besides):
    2.2 x the message at the peak for a phone's photos, 5.5 x for one large attachment. With each
    leaf let go of where the parser leaves it, a reading costs what the reader keeps of the parts
    before it and the one part in flight.

    A leaf that let go of its text does not give it back (:class:`LeanTreeError`), and so neither
    does ``as_bytes()``, ``as_string()`` or ``str()`` of any message above it (the generator asks
    each leaf for its text): a lean tree that is written out by mistake fails, it does not give a
    message with its attachments missing. Only a reader that asks for one by name (``factory=`` of
    :func:`parse_bytes`) has one, and it never leaves that reader.

    **A leaf that keeps its text as runs of text lines** (:class:`DecodedMessage`) is written by
    ``as_bytes()`` from the message the tree was parsed from, a piece at a time
    (:class:`_RunsGenerator`): the embedded message of a forward is written out whole to be an
    attachment (``mime._attachment``), and the generator's own way to write a text is to cut it
    into a list of its lines (15 x the text for lines of three characters). ``as_string()`` of
    such a tree is still refused: nothing writes one.
    """

    _payload: Any
    #: The bytes a leaf's text was decoded into (None: not decoded, or nothing to decode).
    _decoded: bytes | None = None
    #: The leaf let go of its text.
    _released = False

    def _let_go(self) -> None:
        """Let go of what the reader will not ask of this leaf, which holds its text (a ``str``) in
        ``_payload``. It either lets go or leaves the leaf as it is: never half of each."""

    def _expand_text(self) -> None:
        """Give a leaf that keeps runs of text lines (:class:`DecodedMessage`) the text its tokens
        stand for: a leaf of text like any other."""
        self._payload = self._runs.expand(self._payload)
        self._text_pending = False

    def set_payload(self, payload: Any, charset: Any = None) -> None:
        super().set_payload(payload, charset)
        del payload  # (the text is ``_payload`` now: not a second reference to it, while it goes)
        if charset is None and isinstance(self._payload, str):
            try:
                self._let_go()
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - the leaf keeps its text, below
                # A parse that runs out of stack is read as "cut short" (:func:`parse_bytes`), so an
                # error let through here would leave a leaf with neither its text nor its bytes.
                # The leaf has its text: the reader decodes it as it always did, and meets the
                # error, if there is one, where it always met it.
                pass
            # A leaf that did not use the runs in its text takes the lines back: its text is the
            # text the parser read. (One that keeps runs of text lines as such gives them when it
            # is asked for the bytes or the text: DecodedMessage.)
            if not self._text_pending:
                self._payload = self._with_lines(self._payload)

    def get_payload(self, i: Any = None, decode: bool = False) -> Any:
        if self._released and i is None:
            if decode and self._decoded is not None:
                return self._decoded  # (the very bytes: no second decode)
            raise LeanTreeError(
                "this part let go of its text when it was parsed: a lean tree is read once and "
                "is never written out"
            )
        return super().get_payload(i, decode)

    def _refuse_if_written_with_runs(self) -> None:
        """Raise :class:`LeanTreeError` if a leaf under this entity holds its text as tokens. The
        generator reads a leaf's ``_payload`` itself, and would write the tokens."""
        if any(part._text_pending for part in self.walk()):
            raise LeanTreeError(
                "this tree holds the text of a part as a place in the message it was parsed from: "
                "a lean tree is read once and is never written out"
            )

    def as_string(self, *args: Any, **kwargs: Any) -> str:
        self._refuse_if_written_with_runs()
        return super().as_string(*args, **kwargs)

    def as_bytes(self, unixfrom: bool = False, policy: Any = None) -> bytes:
        """``Message.as_bytes``, with a leaf that keeps runs of text lines written from the message
        and any other large text a piece at a time (:class:`_RunsGenerator`). Where that cannot be
        done (a token that is no run, a message the tree no longer has) the leaves are given their
        text and the standard library writes the tree."""
        policy = self.policy if policy is None else policy
        out = io.BytesIO()
        try:
            _RunsGenerator(out, mangle_from_=False, policy=policy).flatten(self, unixfrom=unixfrom)
            return out.getvalue()
        except RunsError:
            del out
            for part in self.walk():
                if part._text_pending:
                    part._expand_text()
        return super().as_bytes(unixfrom, policy)


class DecodedMessage(LeanMessage):
    """A lean entity whose base64 leaves are decoded when the parser sets them: the decoded bytes
    stand in place of the text, and ``get_payload(decode=True)`` gives them. For
    :func:`~pyexchangeserver.content.mime.parse_message`, which reads every part once and keeps
    the bytes of the attachments.

    What is decoded is what a later ``get_payload(decode=True)`` would decode, to the byte (the
    same ``decode_b``, the same defects noted), so the reader cannot tell. What is not:

    * a part that is not base64 (quoted-printable too: the parser takes the last line break off a
      part after setting it, which a decode of that text would see, and its bytes are about as
      large as its text, so there is nothing to save);
    * a base64 part inside a ``message/*`` entity: a forwarded message is an attachment written
      out whole, by ``as_bytes()``, and needs the text of every part in it (a part of text keeps
      its runs, and ``as_bytes()`` writes them from the message: see below).

    Each is left as it is, for the reader to decode. (A part with a raw 8-bit byte in its text, a
    surrogate, is decoded like any other now: the byte is put back, as the standard
    library puts it back, and the junk is discarded as ``decode_b`` discards it. Until then it was
    left to the reader, which made the text of the whole part: 28.4 x the message at 8 MiB for
    lines of four characters.)

    **A leaf of text that holds runs of text lines** keeps them as the tokens they are:
    its ``_payload`` is a few tokens and the lines between them, which stand for a stretch of the
    message the tree was parsed from (:class:`_Runs`). The parser may still change that text after
    it set it (it takes the last line break off a part when the next boundary comes), which the
    tokens allow: they are text. The reader's questions are answered from it:
    ``get_payload(decode=True)`` gives the bytes of the stretch (:meth:`text_payload` a view of the
    message itself, for the reader that decodes them), ``get_payload()`` expands the tokens once
    and the leaf is a leaf of text like any other from then on. ``as_bytes()`` of a tree that
    holds such a leaf writes the tokens from the message (:class:`_RunsGenerator`); the text of a
    leaf inside a ``message/*`` is kept this way too, which is what makes a forward of a large text
    cost what the text does (its attachment is the embedded message written out whole);
    ``as_string()`` of it is refused.
    """

    #: This entity is inside a ``message/*`` entity (set when its parent takes it, :meth:`attach`).
    _nested = False

    def attach(self, payload: Any) -> None:
        super().attach(payload)
        if isinstance(payload, DecodedMessage):
            payload._nested = self._nested or self.get_content_maintype() == "message"

    def text_payload(self) -> memoryview | bytes | None:
        """The bytes ``get_payload(decode=True)`` gives, for a leaf that keeps runs of text lines:
        the stretch of the message the leaf stands for, as a view of the message where the leaf is
        one stretch of it (nothing is copied), the quoted-printable decode of it for a
        quoted-printable leaf. None for any other leaf."""
        if not self._text_pending:
            return None
        encoding = transfer_encoding(self)
        if encoding == "base64" or (encoding in _UUENCODINGS and not STREAMING_UU):
            # (a leaf inside a message keeps its runs whatever its encoding: nothing asks it for
            # bytes, and the standard library decodes the text it is given)
            self._expand_text()
            return None
        view = self._runs.text_bytes(self._payload)
        if encoding in _UUENCODINGS:
            return _uudecoded(view)
        if encoding == "quoted-printable":
            return quopri.decodestring(view)
        return view

    def get_payload(self, i: Any = None, decode: bool = False) -> Any:
        if self._text_pending and i is None:
            if not decode:
                self._expand_text()
            else:
                found = self.text_payload()
                if found is not None:
                    return found if isinstance(found, bytes) else bytes(found)
        return super().get_payload(i, decode)

    def release_text(self) -> None:
        """Let go of the text of this leaf, which its reader has read: it is asked for it no more
        (a leaf of a lean tree that let go of its text does not give it back, as one that was
        decoded does not: :class:`LeanTreeError`)."""
        if not self._released:
            self._payload = ""
            self._text_pending = False
            self._released = True

    def _keep_runs_of_text(self, encoding: str | None) -> None:
        """Keep the runs of text lines in this leaf's text as they are, if it holds some:
        ``encoding`` is its transfer encoding, which is not base64. Runs of base64 lines in it (the
        stream takes the first piece of a message before it knows what the parser is reading) are
        given back as the lines they stand for (as the stretch of the message they were, where the
        stream knew it). A uuencoded leaf keeps its runs too, and is decoded from them a line at a
        time (:func:`_uudecoded`); where this Python's decode is not the one that was tried
        (:data:`STREAMING_UU`) it is left to the text, which the standard library decodes.

        A leaf inside a message has no encoding asked of it here (``None``): its text is written out
        with the message, never decoded, and the header of a leaf that nobody reads is not read."""
        runs = self._runs
        if (
            runs is not None
            and runs.text
            and (encoding is None or encoding not in _UUENCODINGS or STREAMING_UU)
            and runs.has_text(self._payload)
        ):
            self._payload = runs.give_base64_back(self._payload)
            self._text_pending = True

    def _let_go(self) -> None:
        if self._nested:
            self._keep_runs_of_text(None)
            return
        encoding = transfer_encoding(self)
        if encoding != "base64":
            self._keep_runs_of_text(encoding)
            return
        runs = self._runs
        if runs is not None and runs.has(self._payload):
            # The runs of this leaf were decoded where they arrived: its bytes are theirs and the
            # few lines between them. Where that cannot be shown to be what the text decodes to, the
            # text is put back and decoded below.
            found = runs.decode(self._payload)
            if found is not None:
                value, defects = found
                for defect in defects:
                    self.policy.handle_defect(self, defect)
                self._payload = ""
                self._decoded = value
                self._released = True
                return
            self._payload = runs.expand(self._payload)
        # ``get_payload(decode=True)`` of the standard library, step by step, but for one thing:
        # every line break is taken out with ``translate``, which is what ``b"".join(splitlines())``
        # does to a byte string (``bytes.splitlines`` breaks at CR and LF only) without a list of
        # a line object for each line. And the text goes as soon as it is bytes, and the bytes as
        # soon as they are cleaned, so that no more than two copies of the part are ever alive.
        # (The bytes of the text are what the standard library makes of it: a byte that is not ASCII
        # is the surrogate the parser made of it, and goes back to the byte it was. A character
        # that is none of those is the standard library's to answer, as it always was: the reader
        # decodes the text of a base64 leaf with junk in it, 8-bit bytes too, as it decodes any.)
        try:
            held = self._payload.encode("ascii", "surrogateescape")
        except UnicodeEncodeError:
            return
        self._payload = ""
        try:
            held = held.translate(None, b"\r\n")
            value, defects = _decode_b(held)
            for defect in defects:
                self.policy.handle_defect(self, defect)
        except Exception as failure:  # noqa: BLE001 - the leaf keeps its text, below
            # Put the text back (without its line breaks, which decode to what they did) and let the
            # reader decode it where it always did: the leaf is intact, whatever stopped this. (Not
            # an error in memory, which is the parse's: it is raised as it would be anywhere.)
            self._payload = held.decode("ascii", "surrogateescape")
            if isinstance(failure, MemoryError):
                raise
            return
        self._decoded = value
        self._released = True


class CalendarMessage(LeanMessage):
    """A lean entity for the reader of a message's calendar parts
    (:func:`~pyexchangeserver.content.imip.read_calendar`): the text of a ``text/calendar`` leaf
    stays, and every other leaf lets go of its text, which that reader never asks for. The
    shape of the tree and every header are as they are."""

    def _let_go(self) -> None:
        if self.get_content_type() != "text/calendar":
            self._payload = ""
            self._released = True


class SkeletonMessage(_RunsEntity):
    """An entity of a full tree of a message that is changed and written out again, whose
    attachments are not held as the megabytes of text they are: the runs of base64 lines in a
    leaf that is no text stay the tokens that stand for them (:class:`_Runs`), the tree writes
    the tokens, and :meth:`_Runs.fill` gives the lines back to the text that was written.

    Every other leaf, the preamble and the epilogue are what the parser read: a text part (the HTML
    body a send reads and rewrites) has its lines back as the parser sets it. The tree is the tree
    of the message it is a skeleton of, to the byte, once the lines are given back.
    """

    def set_payload(self, payload: Any, charset: Any = None) -> None:
        super().set_payload(payload, charset)
        del payload
        runs = self._runs
        if (
            runs is not None
            and charset is None
            and isinstance(self._payload, str)
            and runs.has(self._payload)
            and not (
                transfer_encoding(self) == "base64"
                and self.get_content_maintype() not in ("text", "multipart", "message")
            )
        ):
            self._payload = runs.expand(self._payload)


#: Messages already reported as too complex, so a message that is parsed again and again (every
#: client fetch re-reads the stored message) is logged once, not once per parse.
_REPORTED: dict[tuple[int, int], None] = {}
_REPORTED_MAX = 256


def _report_truncation(raw: bytes, why: str, kept: int) -> None:
    key = (len(raw), hash(raw[:512] + raw[-512:]))
    if key in _REPORTED:
        return
    if len(_REPORTED) >= _REPORTED_MAX:
        _REPORTED.pop(next(iter(_REPORTED)))
    _REPORTED[key] = None
    logger.warning(
        "MIME structure too complex (%s): only the first %d entities of a %d-byte message are read",
        why,
        kept,
        len(raw),
    )


#: How much of a message the standard library's feed parser is given at a time.
#: ``BytesParser.parsebytes(raw)`` decodes the WHOLE message to a ``str`` (1 x the message), copies
#: that into a ``StringIO`` that keeps 4 bytes a character (4 x) and only then reads the first line:
#: 6.2 x the message in memory for as long as the parse runs, on top of the tree it builds (1 x).
#: The feed parser that ``parsebytes`` drives takes the same text a piece at a time and builds the
#: same tree.
FEED_CHUNK_BYTES = 64 * 1024


def _feed_in_pieces(parser: BytesFeedParser, raw: bytes) -> Any:
    """``raw`` through ``parser`` in pieces of :data:`FEED_CHUNK_BYTES`; the root message.

    What ``BytesParser(policy=policy).parsebytes(raw)`` does, without its two whole-message copies:
    the same ``FeedParser`` (the policy, and the message factory the policy names) is fed the same
    text, and it joins a line that two pieces cut as it joins the ones ``parsebytes`` hands it, so
    the tree, its defects and what is raised are the same.
    """
    for start in range(0, len(raw), FEED_CHUNK_BYTES):
        parser.feed(raw[start : start + FEED_CHUNK_BYTES])
    return parser.close()


def _check_parse(raw: bytes, counter: _EntityCounter, runs: _Runs | None) -> None:
    """The parse of ``raw`` that counts its entities and holds their header blocks to the limits of
    ``counter`` (:func:`check_mime_structure`): ``compat32``, nothing parsed in the headers, the
    entities made by ``counter`` (of :class:`_CheckMessage`). With ``runs`` the text of its parts
    is taken out of the stream (:class:`_RunSubFile`). The counter is finished when it is over,
    whatever ended it."""

    class _Guarded(Compat32):
        """``compat32`` that tells the counter about every header field it is given to store."""

        def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
            counter.field(sourcelines)
            return super().header_source_parse(sourcelines)

    parser = BytesFeedParser(policy=_Guarded(message_factory=counter))
    stream: _RunSubFile | None = None
    if runs is not None:
        stream = _RunSubFile(runs, raw, check=True)
        parser._input = stream  # ty: ignore[unresolved-attribute]
        stream.watch(parser)
    try:
        _feed_in_pieces(parser, raw)
    finally:
        counter.finish()
        if stream is not None:
            stream.unwatch(parser)


def parse_bytes(
    raw: bytes,
    policy: Any = DEFAULT_POLICY,
    *,
    max_parts: int = DEFAULT_MAX_MIME_PARTS,
    factory: Callable[..., Any] | None = None,
    keep: bool = False,
) -> Any:
    """``email.message_from_bytes(raw, policy=policy)`` with the structure and the header cost
    bounded.

    A message of more than ``max_parts`` entities, or nested deeper than the stdlib parser goes
    (a ``RecursionError``), is read as far as the bound: the entities built before it stay (their
    attachments are listed), the rest of the message is not read, and a warning (counts only) is
    logged once per message. The parse never raises for the structure; its cost is bounded by
    ``max_parts``. The headers of the returned message (and of its parts) are read through a
    registry of their own with a :data:`STDLIB_READ_BUDGET`.

    The message is fed to the parser in pieces (:data:`FEED_CHUNK_BYTES`), so a parse costs the
    tree and a piece, not six times the message; and the tree is freed when its last user lets go
    of it (:meth:`_EntityCounter.finish`), not at the next full garbage collection.

    ``factory`` makes the entities of the tree: the class of the ``policy`` by default. A lean
    class (:class:`DecodedMessage`, :class:`CalendarMessage`) lets each leaf go of its text as the
    parser finishes it, which is what makes a reading of megabytes cost about the message and not
    two and a half times that. Its tree is for the one reader that asked for it: it cannot be
    written out (:class:`LeanTreeError`), so a caller that serializes the tree, or hands it on,
    keeps the default.

    The lean tree of a message of megabytes takes the runs of base64 lines out of the stream as
    they arrive (:class:`_Runs`), so that a large attachment costs its bytes and not three times its
    text; a message in which that goes wrong in any way is read again as it always was.
    """
    return parse_skeleton(raw, policy, max_parts=max_parts, factory=factory, keep=keep)[0]


def parse_skeleton(
    raw: bytes,
    policy: Any = DEFAULT_POLICY,
    *,
    max_parts: int = DEFAULT_MAX_MIME_PARTS,
    factory: Callable[..., Any] | None = None,
    keep: bool = False,
    replay: _Runs | None = None,
) -> tuple[Any, _Runs | None]:
    """:func:`parse_bytes` that says what it took out of the stream: the tree and the runs of base64
    lines in it (None when there are none). With ``factory`` :class:`SkeletonMessage` the tree keeps
    the attachments' lines as tokens, and ``runs.fill(written, linesep)`` gives the lines back to
    the bytes it was written out as; with a lean factory the runs are the reader's own, and are
    given back to the leaves (a message in which that goes wrong is read again as it always was).

    ``keep``: the runs keep the skeleton of the message and the bytes of every leaf, for a caller
    that rewrites the message (:class:`Skeleton`). ``replay``: the runs of an earlier parse, kept,
    whose tokens ``raw`` holds (the skeleton, or a message written out from it): nothing is taken
    out of the stream, the tokens are given back (or the leaves' bytes) from those runs.
    """
    if replay is not None:
        return _parse_bytes(raw, policy, max_parts, factory, replay, replaying=True), replay
    runs = _Runs.for_message(raw, factory, keep=keep)
    if runs is not None:
        try:
            return _parse_bytes(raw, policy, max_parts, factory, runs), runs
        except RunsError:
            logger.warning(
                "runs of base64 lines could not be given back; the message is read whole"
            )
    return _parse_bytes(raw, policy, max_parts, factory, None), None


def _parse_bytes(
    raw: bytes,
    policy: Any,
    max_parts: int,
    factory: Callable[..., Any] | None,
    runs: _Runs | None,
    *,
    replaying: bool = False,
) -> Any:
    base = factory or policy.message_factory or Message
    counter = _EntityCounter(base, max_parts)
    counter.runs = runs
    parser = BytesFeedParser(policy=_for_one_parse(policy, counter))
    stream: _RunSubFile | None = None
    if runs is not None and not replaying:
        stream = _RunSubFile(runs, raw)
        parser._input = stream  # ty: ignore[unresolved-attribute]
        stream.watch(parser)
    try:
        message = _feed_in_pieces(parser, raw)
    except (MimeTooComplexError, RecursionError) as exc:
        message = counter.root
        if message is None:  # (not reachable: the bound is above the one entity of a root)
            return BytesHeaderParser(policy=_for_one_parse(policy, None)).parsebytes(raw)
        _report_truncation(raw, type(exc).__name__, counter.count - 1)
    finally:
        counter.finish()
        if stream is not None:
            stream.unwatch(parser)
        if runs is not None:
            runs.parsing = False
    keeps_tokens = isinstance(base, type) and issubclass(base, SkeletonMessage)
    if runs is not None and not keeps_tokens and runs.leaked(message):
        raise RunsError("a run of base64 lines was left in the text of a message")
    return message


def _runs_work() -> bool:
    """Whether the feed parser of this interpreter takes runs of base64 lines out of the stream
    the way a lean parse depends on (:class:`_RunSubFile`): a message of :data:`_RUN_LINES` + 8
    lines is parsed with a run and without, and both give the leaf's bytes, one run having been
    taken. The runs lean on what the standard library does not promise: the ``pushlines`` method
    of its input object (its signature and that every line goes through it), and that the
    parser reads its input from ``_input``. An upgrade that changes either is found here, once, when
    this module is imported, and the runs are off (:data:`RUNS_ENABLED`); never an error in the
    middle of a send."""
    try:
        if not hasattr(BufferedSubFile, "pushlines"):
            return False
        data = bytes(n % 251 for n in range(57 * (_RUN_LINES + 8)))
        encoded = base64.b64encode(data)
        lines = [encoded[at : at + 76] for at in range(0, len(encoded), 76)]
        raw = (
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Transfer-Encoding: base64\r\n\r\n" + b"\r\n".join(lines) + b"\r\n"
        )
        runs = _Runs("\x00pyx-self-test-")
        taken = _parse_bytes(raw, DEFAULT_POLICY, DEFAULT_MAX_MIME_PARTS, DecodedMessage, runs)
        whole = _parse_bytes(raw, DEFAULT_POLICY, DEFAULT_MAX_MIME_PARTS, DecodedMessage, None)
        return (
            len(runs.pieces) == 1
            and taken.get_payload(decode=True) == data
            and whole.get_payload(decode=True) == data
        )
    except Exception:  # noqa: BLE001 - whatever is wrong with the internals, the runs are off
        return False


if RUNS_ENABLED and not _runs_work():
    RUNS_ENABLED = False
    logger.warning(
        "this Python's feed parser does not take runs of base64 lines out of the stream as the "
        "lean parse expects; messages are read as they always were (headerguard.RUNS_ENABLED)"
    )


def _same_tree(a: Any, b: Any) -> bool:
    """Whether two parses of one message built the same tree, as far as a reader can tell: every
    entity's header fields, preamble, epilogue and defects, and the bytes and the text of every
    leaf (the leaves of ``a`` give their text last, and so give up any run of text lines they
    keep)."""
    first, second = list(a.walk()), list(b.walk())
    if len(first) != len(second):
        return False
    for x, y in zip(first, second, strict=True):
        if (
            list(x.raw_items()) != list(y.raw_items())
            or (x.preamble, x.epilogue) != (y.preamble, y.epilogue)
            or x.is_multipart() != y.is_multipart()
            or [type(d) for d in x.defects] != [type(d) for d in y.defects]
        ):
            return False
        if not x.is_multipart():
            if x.get_payload(decode=True) != y.get_payload(decode=True):
                return False
            # (a leaf that was decoded let go of its text: its bytes are all it has)
            if not (x._released or y._released) and x.get_payload() != y.get_payload():
                return False
    return True


def _text_runs_work() -> bool:
    """Whether the feed parser of this interpreter lets a lean parse take runs of text lines out of
    the stream the way it depends on (:class:`_RunSubFile`): messages of three pieces of the stream
    whose text is made of lines that a header block would take (a loop that keeps lines is told
    from the one that reads a header block by what the parser tells the stream, not by what the
    lines say) are parsed with runs and without. Both build the same tree, and runs were taken:

    * one text part alone, and one whose header block runs into its text (the parser reads the
      first line of the text back);
    * one before the boundary line of a multipart and its epilogue;
    * the preamble of a multipart, with lines that begin like its boundary and are none, and
      one that is cut short by the boundary of the multipart it is in (the parser reads the
      first boundary line back: the preamble is the one loop it reads with ``readline``, and a
      Python that read it by iteration would have the stream take the boundary line into the text);
    * one inside a ``message/delivery-status`` that ends at a blank line;
    * the text of a message inside a message, which is written out as the standard library writes
      it, and the same message through the structure check.

    Beyond what the runs of base64 lines lean on, these lean on the methods the parser calls when it
    starts an entity and when it has its header block, on the boundary it asks of an entity, on what
    it pushes on the stack of the input and on which loops iterate the input; a change in any is
    found here, once, when this module is imported, and the runs of text lines are off
    (:data:`TEXT_RUNS_ENABLED`); never an error in the middle of a send. (None of them leans on
    what a matcher of the standard library is made of: it is asked.)"""
    try:
        if not RUNS_ENABLED or _BLANK_LINE_MATCHER is None:
            return False
        piece = FEED_CHUNK_BYTES
        # (long lines: the import pays for the lines it makes, a hundred and ninety for a message)
        keyed = ("Key: " + "x" * 1000 + "\r\n").encode()
        plain = ("x" * 1000 + "\r\n").encode()
        body = keyed * (3 * piece // len(keyed))
        multipart = b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n--B\r\n'
        part = b"--B\r\nContent-Type: text/plain\r\n\r\ntail\r\n--B--\r\n"
        lookalikes = b"--Bx\r\n--B-\r\n--b\r\n -- B\r\n--\r\n\r\n"
        # (a preamble whose first boundary line ends the third piece: the parser has read the line
        # back and waits for the part behind it, whose lines the fourth piece brings)
        top = b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        space = 3 * piece - len(top) - len(b"--B\r\n")
        lines_of_keys = space // len(keyed) - 1
        filler = b"p" * (space - lines_of_keys * len(keyed) - 2) + b"\r\n"
        at_the_edge = (
            top
            + keyed * lines_of_keys
            + filler
            + b"--B\r\nContent-Type: text/plain\r\n\r\n"
            + plain * 6
            + b"--B--\r\n"
        )
        # (a leaf of base64 whose lines are of five widths, with a blank and an 8-bit byte among
        # them and a character more than whole groups at its end, which no group of its lines
        # decodes of its own: the text of the stretches of the message is decoded in pieces, junk
        # discarded and the last group padded; and a uuencoded leaf: each is a run of text lines
        # of the stream, and is decoded from it)
        wide = binascii.b2a_base64(bytes(range(256)) * (3 * piece // 680), newline=False)
        cuts = [0]
        while cuts[-1] < len(wide):
            cuts.append(cuts[-1] + (60, 64, 68, 72, 76)[len(cuts) % 5])
        irregular = b"\r\n".join(wide[a:b] for a, b in zip(cuts, cuts[1:], strict=False))
        irregular = irregular[:1000] + b" \xe9" + irregular[1000:] + b"A"
        uu_lines = b"\r\n".join(
            binascii.b2a_uu(bytes(range(45))).rstrip(b"\n") for _ in range(3 * piece // 128)
        )
        encoded = (
            multipart
            + b"Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + irregular
            + b"\r\n--B\r\nContent-Type: text/plain\r\n"
            + b"Content-Transfer-Encoding: x-uuencode\r\n\r\n"
            + b"begin 644 f\r\n"
            + uu_lines
            + b"\r\n`\r\nend\r\n--B--\r\n"
        )
        #: (the message, and whether it is written out as the standard library writes it)
        messages = [
            (b"Content-Type: text/plain\r\n\r\n" + body, False),
            (encoded, False),
            # (no blank line after the header block: the first line of the text is read back)
            (b"Content-Type: text/plain\r\n" + plain * (3 * piece // len(plain)), False),
            (multipart + b"Content-Type: text/plain\r\n\r\n" + body + part + body, False),
            (top + body + lookalikes + body + part, False),
            (at_the_edge, False),
            (
                multipart
                + b"Content-Type: message/delivery-status\r\n\r\nAction: failed\r\n"
                + plain * (3 * piece // len(plain))
                + b"\r\nAction: delayed\r\n--B--\r\n",
                True,
            ),
            (
                multipart
                + b"Content-Type: message/rfc822\r\n\r\nSubject: inner\r\n"
                + b"Content-Type: text/plain\r\n\r\n"
                + body
                + b"\r\n--B--\r\n",
                True,
            ),
        ]
        for raw, written in messages:
            runs = _Runs("\x00pyx-text-self-test-", text=True)
            taken = _parse_bytes(raw, DEFAULT_POLICY, DEFAULT_MAX_MIME_PARTS, DecodedMessage, runs)
            whole = _parse_bytes(raw, DEFAULT_POLICY, DEFAULT_MAX_MIME_PARTS, DecodedMessage, None)
            if (
                len(runs._texts) < 2
                or runs.leaked(taken)
                or not _same_tree(taken, whole)
                or (written and taken.as_bytes() != whole.as_bytes())
            ):
                return False
            # the structure check: the same entities, the same refusals
            checked = _Runs("\x00pyx-text-self-test-", text=True)
            counts = []
            for use in (checked, None):
                counter = _EntityCounter(_CheckMessage, sys.maxsize)
                _check_parse(raw, counter, use)
                counts.append(counter.count)
            if len(checked._texts) < 2 or counts[0] != counts[1]:
                return False
        return True
    except Exception:  # noqa: BLE001 - whatever is wrong with the internals, the runs are off
        return False


if not RUNS_ENABLED:
    TEXT_RUNS_ENABLED = False  # (no runs of any kind)
elif TEXT_RUNS_ENABLED and not _text_runs_work():
    TEXT_RUNS_ENABLED = False
    logger.warning(
        "this Python's feed parser does not let the lean parse take runs of text lines out of the "
        "stream as it expects; messages are read as they always were "
        "(headerguard.TEXT_RUNS_ENABLED)"
    )


def _holds_entities(raw: bytes) -> bool:
    """Whether the parser can find an entity inside ``raw`` at all: only a message whose own
    ``Content-Type`` is ``multipart/*`` (its parts) or ``message/*`` (an embedded message, the
    header blocks of a ``message/delivery-status``) has any. The standard library's feed parser
    reads every other body as ONE payload however many lines of it look like a boundary or a header
    (a plain ``-- `` signature, a quoted ``--boundary``, the text ``message/rfc822``) -- so the
    answer is read from the top-level header block alone, by the same ``compat32`` reading the
    count itself uses, and a 31 MB plain message is never read line by line."""
    headers = BytesHeaderParser(policy=Compat32()).parsebytes(raw[: header_block_end(raw)])
    return headers.get_content_maintype() in ("multipart", "message")


def check_mime_structure(
    raw: bytes,
    max_parts: int = DEFAULT_MAX_MIME_PARTS,
    limits: HeaderLimits | None = None,
) -> None:
    """Raise :class:`MessageLimitError` when ``raw`` holds more than ``max_parts`` MIME entities
    (:class:`MimePartsLimitError`), nests deeper than the parser goes, or has an entity (a part, or
    an embedded message) whose header block is over ``limits`` (:class:`HeaderLimitError`).

    The count is the parser's own: the message is read once by the cheapest policy (``compat32``,
    nothing parsed in the headers) with a message factory that counts and stops at the limit, so
    a part that is itself a ``message/rfc822`` (two entities), a ``message/delivery-status`` of
    many blocks and every other shape count as the reader that reads the message later counts
    them. A message that is not ``multipart/*`` or ``message/*`` (:func:`_holds_entities`) can only
    be one entity -- its header block was checked on its own -- and is not read at all.

    This is the check of the places that check a message they do not read
    (:meth:`HeaderLimits.check`), and the answer of
    :func:`parse_checked` wherever the check that parse makes on the way, with the reader's policy,
    might count the entities differently (:class:`_ShapeCounter`).

    **It is ``compat32``'s answer, and ``compat32`` has none for some messages**: asked for the
    boundary of an entity, the standard library's legacy parameter reader raises a bare
    ``TypeError`` (a parameter written both ``x*=`` and ``x*0=``) or ``ValueError`` (a
    ``boundary*=`` whose charset name holds a NUL). They are raised from here, as the stdlib
    raises them: this function is the old check, and the oracle of the tests that compare the
    door with it. What the callers want is :meth:`HeaderLimits.check` and :func:`_refused_before`,
    which take such an exception for "no answer" and let the readers' count decide.
    """
    if not _holds_entities(raw):
        return
    counter = _EntityCounter(_CheckMessage, max_parts if max_parts > 0 else sys.maxsize, limits)
    try:
        # (nobody reads the tree of this parse: the text of its parts is let go of at once, as the
        # runs of text lines it is, and a message of megabytes costs a few tokens)
        _check_parse(raw, counter, _Runs.for_check(raw))
    except MimeTooComplexError as exc:
        raise MimePartsLimitError("parts", exc.size, exc.limit) from None
    except RecursionError:
        raise MimePartsLimitError("depth", max_parts + 1, max_parts) from None


def check_mime_parts(raw: bytes, max_parts: int = DEFAULT_MAX_MIME_PARTS) -> None:
    """:func:`check_mime_structure` for the entity count alone."""
    check_mime_structure(raw, max_parts)


def parse_checked(
    raw: bytes,
    limits: HeaderLimits,
    *,
    factory: Callable[..., Any] | None = None,
    keep: bool = False,
) -> Any:
    """``parse_bytes(raw, DEFAULT_POLICY, factory=factory)`` that is at the same time
    ``limits.check(raw)``: the one reading of a message that also checks it, where the check was a
    parse of its own.

    Raises what :meth:`HeaderLimits.check` raises, with the same sizes, in the same order: the
    header block's limits first (:meth:`HeaderLimits.check_block`, bytes alone), then the
    structure's as the parse meets them (an entity past ``max_parts``, nesting past the parser's
    reach, a part whose header block, field or field count is over its limit).

    The structure is checked by the parser's own count, as :func:`check_mime_structure` does, and
    only for a message that has entities at all (:func:`_holds_entities`). The check there is made
    with ``compat32`` and the plain ``Message``; here it is made while the tree the reader asked for
    is built, under ``policy.default`` and the bounded registry, which every reader of the server
    reads with. The two readers do not read every ``Content-Type`` alike, and where they do not
    they count different entities:

    * the reader finds a boundary (or a type) that ``compat32`` does not: a comment among the
      parameters (before them, between them or after them), an encoded word as the boundary or in
      the type, parameters with no ``;`` between them or a ``,`` for it, a NUL after a quoted
      boundary, a backslash escape in a quoted boundary, a second ``boundary=`` with no ``;``;
    * ``compat32`` finds one that the reader does not: an unquoted boundary with a space or any of
      ``= / : ? ( ) , @ < > [ ] \\ " '`` in it (``----=_Part_1``, ``a b``), the RFC 2231 forms of
      those, ``boundary=a b ; ``;
    * the reader reads less of the field than ``compat32`` does: a ``Content-Type`` of 32 KB or
      more is read as its first :data:`FIELD_READ_CHARS` characters, and one the linear reader
      meets after its budget is spent (:data:`LINEAR_READ_BUDGET`) as its first
      :data:`LINEAR_FLOOR_CHARS`, so that a boundary behind the cut is not found;
    * ``compat32`` cannot read a field the reader reads (a parameter written both ``x*=`` and
      ``x*0=``: a bare ``TypeError`` from the standard library).

    Where the readers might count alike or not, :class:`_ShapeCounter` notes it (it explains why
    the rest count alike), and the check of ``compat32`` is made as well, once more
    (:func:`_refused_before`). A message is refused when either check refuses it, and the error is
    the one ``compat32`` raised where it refused (type, words, size and limit): what
    :meth:`HeaderLimits.check` raised before the item. Two differences from it are kept:

    * a boundary only the reader finds (the first class above) counts: a message over the entity
      limit that way is refused, where ``compat32`` counted one entity and the message was stored
      and then read by every reader as far as the limit, cut short;
    * a message ``compat32`` cannot read (the last class) is read as the reader reads it, and
      accepted if the reader's count allows, where the check raised a ``TypeError`` out of the
      door. :meth:`HeaderLimits.check`, which the other ways in call, does the same since item
      2-23: where ``compat32`` has no answer, this reading is the answer.

    A last class is not one of counting: the reader's header parser raises a foreign exception
    (not a limit error) where ``compat32``, which reads no header, never meets it. It was the
    ``ValueError`` of ``codecs.lookup`` for a NUL in the charset name of an RFC 2231 parameter
    (``x*0*=u<NUL>s-ascii''y``), which the registry's fallback and ``_assemble`` let go; item
    2-23 made that reading total (:data:`UNUSABLE_CHARSET`: a charset name that cannot be used
    reads as an unknown one), and no input of the header grammar is known to reach this any more.
    It stays as the defence of a reader that has a bug: the parse stops where it met the exception,
    before the entities ``compat32`` counts behind it, and so nothing it saw is an answer about
    the limits. The check of ``compat32`` is made then (:func:`_refused_before`). A message it
    refuses is refused with its error, as before the item (``552``/``554`` at the end of DATA, EAS
    Status 120, EWS ``ErrorMessageSizeExceeded``), and not by the exception; a message it accepts
    raises the exception, the very object, as the parse after the check raised it. A
    ``MemoryError`` is raised at once. A ``RunsError`` takes the same way, and reaches the fallback
    above when the check accepts.

    Where the check cannot be made on the way, it is made first by compat32
    (:func:`_refused_before`, which is :func:`check_mime_structure` for a message it can read and no
    answer for one it cannot: that one is read as the readers read it), and the message is then
    read: a ``max_parts`` that is not within what the reading keeps (``DEFAULT_MAX_MIME_PARTS``, at
    which it cuts a tree short and does not refuse), which is a configuration of the operator's.
    """
    limits.check_block(raw)
    if not limits.checks_structure or not _holds_entities(raw):
        return parse_bytes(raw, DEFAULT_POLICY, factory=factory, keep=keep)
    if not 0 < limits.max_parts <= DEFAULT_MAX_MIME_PARTS:
        # (compat32's answer, which is none for a message it cannot read: that one is read as the
        # readers read it, as everywhere else: :func:`_refused_before`)
        refused = _refused_before(raw, limits)
        if refused is not None:
            raise refused from None
        return parse_bytes(raw, DEFAULT_POLICY, factory=factory, keep=keep)
    runs = _Runs.for_message(raw, factory, keep=keep)
    if runs is not None:
        try:
            return _parse_checked(raw, limits, factory, runs)
        except RunsError:
            logger.warning(
                "runs of base64 lines could not be given back; the message is read whole"
            )
    return _parse_checked(raw, limits, factory, None)


def _refused_before(raw: bytes, limits: HeaderLimits) -> MessageLimitError | None:
    """What the earlier structure check (``compat32``, the header fields as
    written: :func:`check_mime_structure`) raises for ``raw``, or None if it accepts it, or cannot
    read it: a limit error is the answer of a check that read the message, and a ``TypeError`` out
    of the standard library (a parameter written both ``x*=`` and ``x*0=``) or its ``ValueError``
    (a ``boundary*=`` whose charset name holds a NUL) is not an answer, so what the reader did
    stands (its count, or the exception it raised)."""
    try:
        check_mime_structure(raw, limits.max_parts, limits)
    except MessageLimitError as refused:
        return refused
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - see above
        logger.debug("compat32 could not read the structure of a message of %d bytes", len(raw))
    return None


def _parse_checked(
    raw: bytes, limits: HeaderLimits, factory: Callable[..., Any] | None, runs: _Runs | None
) -> Any:
    base = factory or DEFAULT_POLICY.message_factory or Message
    counter = _ShapeCounter(base, limits.max_parts, limits)
    counter.runs = runs
    parser = BytesFeedParser(policy=_for_one_parse(GUARDED_POLICY, counter))
    stream: _RunSubFile | None = None
    if runs is not None:
        stream = _RunSubFile(runs, raw)
        parser._input = stream  # ty: ignore[unresolved-attribute]
        stream.watch(parser)
    refused: MessageLimitError | None = None
    asked = False  # the check of compat32 was made, and ``refused`` is its answer
    message: Any = None
    try:
        message = _feed_in_pieces(parser, raw)
    except MimeTooComplexError as exc:
        refused = MimePartsLimitError("parts", exc.size, exc.limit)
    except RecursionError:
        refused = MimePartsLimitError("depth", limits.max_parts + 1, limits.max_parts)
    except MessageLimitError as exc:
        refused = exc
    except MemoryError:
        raise
    except Exception:
        # The reader raised something that is no limit (its header parser, asked for the type of
        # an entity; before this check the ``ValueError`` of ``codecs.lookup`` for a NUL in the
        # charset name of an RFC 2231 parameter was one, which the registry's fallback did not
        # catch: it reads as an unknown charset now, and a bug in the reader is what is left).
        # The parse stops there, before the entities that compat32 counts behind it have been
        # met, and what it saw proves nothing about the limits. compat32 reads no header and may
        # never have met what the reader fell over: the check before the item refused such a
        # message (an entity count, a part's header block) before it parsed it, and so is it
        # refused now. Where that check accepts it, the exception is raised as it was, the very
        # object: it is what the parse after the check raised. (Not held in a local: this frame is
        # in its traceback.)
        asked = True
        refused = _refused_before(raw, limits)
        if refused is None:
            raise
    finally:
        counter.settle()
        counter.finish()
        if stream is not None:
            stream.unwatch(parser)
    if refused is None and runs is not None and runs.leaked(message):
        raise RunsError("a run of base64 lines was left in the text of a message")
    if counter.unsure and not asked:
        # (the readers may have counted alike or not: the check of compat32 is the answer where it
        # refuses; where it does not, the reader's refusal, if any, stands)
        refused = _refused_before(raw, limits) or refused
    if refused is not None:
        raise refused from None
    return message


#: A line the feed parser takes for a line of the header block (``email.feedparser.headerRE``): a
#: unix-from line, a field name (printable ASCII, no space, no colon) and its colon, or a
#: continuation line (a space or a tab first). Lines end in CRLF, a lone CR or a lone LF. The last
#: line of the run is group ``line``.
_HEADER_RUN = re.compile(
    rb"(?:(?P<line>(?:From |[\x21-\x39\x3b-\x7e]*:|[\t ])[^\r\n]*(?:\r\n|\r|\n|\Z)))*"
)


def body_offset(raw: bytes) -> int | None:
    """Where the body of ``raw`` begins, as the feed parser reads it: after the run of header
    lines (:data:`_HEADER_RUN`) and the blank line that ends it. None where the parser's body is
    not what follows that blank line, which is where it pushes a line of the header region back
    into the body:

    * the last line of the run is a ``From `` line that is not the first (the first is the
      message's unix-from line, taken off; a last one "is probably the first line of the body", the
      parser says, and puts it back in front of the body, with the blank line after it gone);
    * the line after the run is neither a blank line nor the end of the message: a header block
      with no blank line before the text has the text for its body, with a defect, and the
      reading of such a message is not shared (a copy of it is read in full).

    Not :func:`header_block_end`, which is where the first blank line is, whatever lies before it:
    a line before it that is neither a field nor a continuation is the body for the parser, and a
    comparison of two messages' bodies must start where the parser's starts. A message that this
    gives None for is one whose body cannot be compared that way at all, and the classifier of
    ``tests/sending/test_one_reading_parity.py`` pins that it is never an offset that is not the
    parser's."""
    found = _HEADER_RUN.match(raw)
    assert found is not None  # (it matches the empty run)
    at = found.end()
    last = found.start("line")  # (-1: no line at all)
    if last > 0 and raw.startswith(b"From ", last):
        return None
    for blank in (b"\r\n", b"\n", b"\r"):
        if raw.startswith(blank, at):
            return at + len(blank)
    return at if at == len(raw) else None


def _header_block(raw: bytes) -> bytes:
    """``raw`` up to and including the blank line that ends its header block; all of ``raw`` when
    it has no blank line.

    What a headers-only parse of ``raw`` reads: the header fields are the lines before the first
    blank line, by the feed parser's own idea of a line (:data:`_BREAK`), and what follows is only
    ever kept as the payload. A message that begins with a blank line has no fields at all (its
    block is empty)."""
    end = header_block_end(raw)
    if end >= len(raw):
        return raw
    blank = _BLANK_LINE.match(raw, end)
    return raw[: blank.end()] if blank is not None else raw[:end]


def parse_headers(raw: bytes, policy: Any = DEFAULT_POLICY) -> Any:
    """The header fields of ``raw`` (``BytesHeaderParser``), read under the same bounds.

    Only the header block is read, so ``raw`` may be a whole message: the stdlib's
    ``parsebytes(raw, headersonly=True)`` decodes ALL of it, copies it into a ``StringIO`` at 4
    bytes a character and keeps the body as the payload, 7.6 times the message to look at a
    ``Message-ID``. The fields, their defects and the unix-from line are those of the whole
    message (a header value is the text of its lines, never read with anything of the body: a raw
    8-bit byte is a lone surrogate whatever follows it); the PAYLOAD is not the body. A caller
    that reads the body is not a caller of this, and reads the message whole (:func:`parse_bytes`).
    A block that is already cut (``content.mime.header_section``) is read as it is.
    """
    return BytesHeaderParser(policy=_for_one_parse(policy, None)).parsebytes(_header_block(raw))


def parse_header_text(text: str, policy: Any = DEFAULT_POLICY) -> Any:
    """A header block given as text (``Parser.parsestr`` headers only), read under the same
    bounds."""
    return Parser(policy=_for_one_parse(policy, None)).parsestr(text, headersonly=True)
