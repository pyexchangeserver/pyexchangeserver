"""WBXML codec for Exchange ActiveSync ([MS-ASWBXML]).

EAS speaks a WBXML 1.3 profile: no attributes, no string table, no entities.
The document is a tree of namespaced elements whose text is carried as inline
strings (``STR_I``) or opaque data (``OPAQUE``). Element tags are one byte —
a token (>= 0x05) within the *current code page*; ``SWITCH_PAGE`` changes page,
and each code page corresponds to one XML namespace (see :mod:`.codepages`).

This module is deliberately standalone and dependency-free: it is the foundation
every EAS command handler builds on, and it doubles as the codec for our own EAS
test client, so it round-trips exactly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .codepages import CODE_PAGE_NAMESPACES, CODE_PAGE_TOKENS

# WBXML global tokens used by EAS.
_SWITCH_PAGE = 0x00
_END = 0x01
_STR_I = 0x03
_OPAQUE = 0xC3
_CONTENT_BIT = 0x40  # set on a tag token when the element has content
_TAG_MASK = 0x3F

# Bounds on one decoded document, so that a request body cannot build a tree far
# larger than itself: every tag byte becomes a ~170-byte ``Element``, and a gzip'd body is only a
# few hundred bytes on the wire. All sit far above anything real: recorded traffic stops at 319
# elements, 10 levels and 947 tokens; the EAS tests at 4,005 elements (a MoveItems of 1,001), 11
# levels and 11,014 tokens; 300 contacts plus 300 events with every field are 149,000 elements and
# 430,000 tokens. The token budget bounds the loop itself, which tokens that build nothing (page
# switches) would otherwise keep running for as long as the body lasts.
MAX_ELEMENTS = 250_000  # most elements in one document
MAX_DEPTH = 128  # deepest nesting of elements in one document (the root is level 1)
MAX_TOKENS = 4 * MAX_ELEMENTS  # most tokens in one document (a tag, string, END, page switch each)
_MB_U_INT32_MAX_BYTES = 5  # an unsigned 32-bit value needs at most five 7-bit groups

# Characters illegal as XML 1.0 text content ([XML 1.0] §2.2 `Char` permits only
# #x9, #xA, #xD, #x20-#xD7FF, #xE000-#xFFFD, #x10000-#x10FFFF). WBXML is a binary
# encoding OF an XML infoset, so inline-string (`STR_I`) text must already satisfy
# this even though the wire format carries no literal markup to escape:
#   - The C0 controls other than tab/LF/CR (i.e. #x0-#x8, #xB, #xC, #xE-#x1F,
#     which includes NUL) are outside the `Char` production entirely.
#   - Lone surrogates (#xD800-#xDFFF) are excluded from `Char` by definition (a
#     valid XML character is a Unicode *scalar value*) and Python's strict UTF-8
#     codec refuses to encode them at all — `.encode("utf-8")` below would raise
#     `UnicodeEncodeError` instead of producing malformed WBXML.
#   - #xFFFE and #xFFFF sit just past the #xE000-#xFFFD range and so are also
#     excluded.
# NUL is the most dangerous instance of this: `STR_I` is a NUL-terminated
# inline string on the wire (see `_encode_element` below), so a NUL embedded in
# `el.text` truncates the string early and everything the encoder meant to write
# afterward — sibling elements, END tokens, the rest of the document — gets
# reinterpreted as WBXML tokens instead of string bytes. The decoder desyncs for
# the remainder of the document, not just the one field. The other characters
# above don't corrupt the wire framing, but a client that turns the decoded
# infoset into literal XML (or simply follows the WBXML spec) would still choke
# on them, so all of them are sanitized here, at the one place every EAS text
# field (Subject, Body, DisplayName, every contact/calendar/task field, ...)
# passes through on its way to the wire.
_ILLEGAL_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _sanitize_text(text: str) -> str:
    """Strip characters illegal in XML 1.0 text content (see `_ILLEGAL_XML_CHARS`).

    A `.search()` pre-check lets the overwhelmingly common case — text with no
    illegal character — return `text` unchanged (same object, zero allocation)
    instead of paying for a substitution pass. `_encode_element` runs once per
    element per item per Sync response, across all four EAS interop suites, so
    that difference matters; only text that actually contains an illegal
    character pays for the `.sub()` call.
    """
    if _ILLEGAL_XML_CHARS.search(text) is None:
        return text
    return _ILLEGAL_XML_CHARS.sub("", text)


# Document header: version 1.3, public id 1 (unknown), charset UTF-8 (0x6A=106),
# empty string table.
_VERSION = 0x03
_PUBLIC_ID = 0x01
_CHARSET_UTF8 = 0x6A


class WbxmlError(ValueError):
    """Malformed or unsupported WBXML."""


@dataclass(slots=True)
class Element:
    """A namespaced element node.

    ``ns`` is the code-page namespace short-name (e.g. ``"AirSync"``). Exactly
    one of ``text``/``data`` is typically set on a leaf; container elements carry
    ``children``.
    """

    ns: str
    tag: str
    text: str | None = None
    data: bytes | None = None
    children: list[Element] = field(default_factory=list)

    def add(self, child: Element) -> Element:
        self.children.append(child)
        return child

    def find(self, tag: str) -> Element | None:
        """First direct child with ``tag`` (namespace-agnostic), or None."""
        return next((c for c in self.children if c.tag == tag), None)


# --------------------------------------------------------------------------- #
# Lookup tables (built once from the code-page data)
# --------------------------------------------------------------------------- #

# (namespace, tag) -> (code_page, token)
_ENCODE: dict[tuple[str, str], tuple[int, int]] = {}
# code_page -> { token -> tag }
_DECODE: dict[int, dict[int, str]] = CODE_PAGE_TOKENS

for _page, _tokens in CODE_PAGE_TOKENS.items():
    _ns = CODE_PAGE_NAMESPACES[_page]
    for _token, _tag in _tokens.items():
        _ENCODE[(_ns, _tag)] = (_page, _token)


def _mb_u_int32(value: int) -> bytes:
    """Encode an unsigned int as a WBXML multi-byte integer (base-128, big-end)."""
    if value < 0:
        raise WbxmlError("cannot encode negative length")
    out = bytearray([value & 0x7F])
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.reverse()
    return bytes(out)


# --------------------------------------------------------------------------- #
# Encoder
# --------------------------------------------------------------------------- #


def encode(root: Element) -> bytes:
    """Encode an :class:`Element` tree to WBXML bytes."""
    out = bytearray([_VERSION, _PUBLIC_ID, _CHARSET_UTF8, 0x00])  # 0x00 = empty string table
    # Decoding starts on code page 0, so encoding does too — no SWITCH_PAGE is
    # emitted unless the first element lives on another page.
    _encode_element(root, out, current_page=0)
    return bytes(out)


def _encode_element(el: Element, out: bytearray, current_page: int) -> int:
    try:
        page, token = _ENCODE[(el.ns, el.tag)]
    except KeyError as exc:
        raise WbxmlError(f"unknown element {el.ns}:{el.tag}") from exc

    if page != current_page:
        out += bytes([_SWITCH_PAGE, page])
        current_page = page

    has_content = el.text is not None or el.data is not None or bool(el.children)
    out.append(token | _CONTENT_BIT if has_content else token)
    if not has_content:
        return current_page

    if el.text is not None:
        out.append(_STR_I)
        out += _sanitize_text(el.text).encode("utf-8")
        out.append(0x00)
    if el.data is not None:
        out.append(_OPAQUE)
        out += _mb_u_int32(len(el.data))
        out += el.data
    for child in el.children:
        current_page = _encode_element(child, out, current_page)

    out.append(_END)
    return current_page


# --------------------------------------------------------------------------- #
# Decoder
# --------------------------------------------------------------------------- #


class _Reader:
    __slots__ = ("_view", "data", "pos")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        #: Inline strings are decoded from this, not from a slice of ``data``: a text of tens of MiB
        #: (a Body's Data) would otherwise stand in memory three times at once, the document, its
        #: slice and the text.
        self._view = memoryview(data)

    def byte(self) -> int:
        if self.pos >= len(self.data):
            raise WbxmlError("unexpected end of WBXML")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def mb_u_int32(self) -> int:
        value = 0
        for _ in range(_MB_U_INT32_MAX_BYTES):
            b = self.byte()
            value = (value << 7) | (b & 0x7F)
            if not (b & 0x80):
                return value
        # A longer run is no 32-bit value, and every further byte makes the next shift dearer.
        raise WbxmlError("multi-byte integer longer than 5 bytes")

    def str_i(self) -> str:
        # STR_I is NUL-terminated on the wire, so an inbound NUL is never
        # ambiguous: it always means "end of string" and `.find` above locates
        # it correctly. A short buffer (`end < 0`) is caught below. The one gap
        # was invalid UTF-8 between `start` and the terminator — `.decode`
        # raised a bare UnicodeDecodeError, which isn't in the `(EasQueryError,
        # WbxmlError)` tuple transport.py catches, so a malformed/malicious
        # client would draw an unhandled-exception 500 instead of the clean
        # HTTP 400 every other structural-corruption case gets. Wrapped to
        # match.
        start = self.pos
        end = self.data.find(b"\x00", start)
        if end < 0:
            raise WbxmlError("unterminated inline string")
        self.pos = end + 1
        try:
            return str(self._view[start:end], "utf-8")
        except UnicodeDecodeError as exc:
            raise WbxmlError("invalid UTF-8 in inline string") from exc

    def take(self, n: int) -> bytes:
        # A copy, on purpose: an OPAQUE value is the message itself (a SendMail's ``Mime``) and
        # every consumer downstream reads ``bytes`` (a view would keep the whole body alive and be
        # copied by the first one that needs bytes). So the body and the slice coexist while the
        # document is decoded; the caller then lets go of the body
        # (``eas.transport._process_command``) and one copy of the message is alive.
        if self.pos + n > len(self.data):
            raise WbxmlError("opaque length exceeds buffer")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk


def decode(data: bytes) -> Element:
    """Decode WBXML bytes to an :class:`Element` tree.

    Raises :class:`WbxmlError` for a malformed document and for one with more than
    :data:`MAX_ELEMENTS` elements, nested more than :data:`MAX_DEPTH` deep or longer than
    :data:`MAX_TOKENS` tokens, refused before the tree (or the work) is that big."""
    r = _Reader(data)
    if r.byte() != _VERSION:
        raise WbxmlError("unsupported WBXML version")
    r.mb_u_int32()  # public identifier
    r.mb_u_int32()  # charset (assumed UTF-8)
    string_table_len = r.mb_u_int32()
    r.take(string_table_len)  # EAS uses an empty string table

    page = 0
    root: Element | None = None
    stack: list[Element] = []
    count = 0  # elements built so far
    tokens = 0  # tokens read so far
    more_text: dict[int, list[str]] = {}  # id of an element -> its inline strings, past the first

    while r.pos < len(data):
        token = r.byte()
        tokens += 1
        if tokens > MAX_TOKENS:
            raise WbxmlError(f"more than {MAX_TOKENS} tokens")

        if token == _SWITCH_PAGE:
            page = r.byte()
            continue
        if token == _END:
            if not stack:
                raise WbxmlError("unbalanced END token")
            finished = stack.pop()
            if (parts := more_text.pop(id(finished), None)) is not None:
                finished.text = "".join(parts)
            if not stack:
                root = finished
            continue
        if token == _STR_I:
            if not stack:
                raise WbxmlError("inline string outside any element")
            top = stack[-1]
            piece = r.str_i()
            if top.text is None:
                top.text = piece
            else:  # a further string in one element is joined once, when it closes
                more_text.setdefault(id(top), [top.text]).append(piece)
            continue
        if token == _OPAQUE:
            if not stack:
                raise WbxmlError("opaque data outside any element")
            stack[-1].data = r.take(r.mb_u_int32())
            continue

        # The bounds are checked before the element is built: a hostile body costs MAX_ELEMENTS of
        # them at most, however long it is.
        if count == MAX_ELEMENTS:
            raise WbxmlError(f"more than {MAX_ELEMENTS} elements")
        if len(stack) >= MAX_DEPTH:
            raise WbxmlError(f"elements nested more than {MAX_DEPTH} deep")
        count += 1

        # Tag token. An unknown token (or unknown code page) does not abort the
        # decode: it becomes a placeholder element so a command's strict-schema
        # check still runs against a tree. Exchange answers a FolderSync whose
        # body carries an out-of-schema element (the suite encodes an
        # airsyncbase:FileReference as an unknown token, [MS-ASCMD] S21_TC07)
        # with WBXML Status 102, not HTTP 400; leaving a node here lets
        # foldersync.py reach that path. Structural corruption — truncation, an
        # unbalanced END, an unterminated string — still raises WbxmlError.
        has_content = bool(token & _CONTENT_BIT)
        tag_id = token & _TAG_MASK
        ns = CODE_PAGE_NAMESPACES.get(page, f"CodePage{page}")
        tag = _DECODE.get(page, {}).get(tag_id) or f"Tag0x{tag_id:02X}"
        el = Element(ns=ns, tag=tag)

        if stack:
            stack[-1].children.append(el)
        if has_content:
            stack.append(el)
        elif not stack:
            root = el  # a content-less root (degenerate but valid)

    if root is None:
        raise WbxmlError("no root element decoded")
    if stack:
        raise WbxmlError("unterminated elements at end of document")
    return root
