"""TNEF ([MS-OXTNEF]) decoding: the attachments and body packed in an Outlook ``winmail.dat``.

Outlook (and Exchange, for senders set to "Rich Text") wraps a message's attachments, and often its
body, in one ``application/ms-tnef`` part, conventionally named ``winmail.dat``. Apple Mail and the
iPhone cannot open it, so :func:`unwrap_tnef` replaces that part by the files inside it, and — when
the message has no other body — adopts the TNEF body, at delivery. The stored original message bytes
are never touched (DKIM/ARC and EWS MIME content depend on them); the unwrapped files live as
attachment rows beside them, which is where both protocols read attachments from.

Why a decoder of our own and not ``tnefparse``: it is LGPL-3 and pure Python (acceptable), but its
last PyPI release is January 2021 and it is unsafe on hostile input, which an SMTP listener must
assume. A 31-byte TNEF whose MAPI-property count is ``0xFFFFFFFF`` keeps ``decode_mapi`` spinning
(measured: still running after 20 s) because the property loop has no bound; a multi-valued
``PT_SHORT`` with a huge count does the same while growing memory; and the object loop re-slices the
whole remaining buffer per attribute, so 100,000 empty attributes (1.1 MB) already cost 7 s and the
cost is quadratic. This decoder needs only the attachments and the body, so it is small, linear in
its input, and bounds everything (:data:`MAX_TNEF_BYTES`, :data:`MAX_ATTACHMENTS`,
:data:`MAX_OBJECTS`, :data:`MAX_PROPERTIES`, :data:`MAX_RTF_BYTES`).

Fail-safe: anything it cannot decode raises :class:`TnefError`, and the caller keeps the part
exactly as before (the opaque attachment). The error text is a short reason and never wire content,
so a log line built from it never holds message content.
"""

from __future__ import annotations

import codecs
import mimetypes
import re
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .mime import ParsedAttachment, ParsedMessage, is_tnef_entity, read_tree
from .textconv import html_to_text

#: Largest TNEF part decoded; the SMTP listener's own message limit (aiosmtpd's 32 MiB default), so
#: this only ever stops a message that could not have arrived.
MAX_TNEF_BYTES = 32 * 1024 * 1024
#: Most attachments extracted from one message (all its TNEF parts together).
MAX_ATTACHMENTS = 100
#: Most TNEF attributes walked in one part (a real message has a few per attachment).
MAX_OBJECTS = 20_000
#: Most MAPI properties walked in one attribute.
MAX_PROPERTIES = 20_000
#: Largest decompressed RTF body kept.
MAX_RTF_BYTES = 8 * 1024 * 1024
#: Deepest RTF group nesting the text extractor follows.
_MAX_RTF_DEPTH = 256

_SIGNATURE = 0x223E9F78
_LEVEL_MESSAGE, _LEVEL_ATTACHMENT = 1, 2

# TNEF attribute ids ([MS-OXTNEF] 2.1.3.2): the low 16 bits of the attribute id.
_ATT_BODY = 0x800C
_ATT_ATTACH_DATA = 0x800F
_ATT_ATTACH_TITLE = 0x8010
_ATT_ATTACH_RENDDATA = 0x9002
_ATT_MAPI_PROPS = 0x9003
_ATT_ATTACHMENT = 0x9005
_ATT_OEM_CODEPAGE = 0x9007

# MAPI property ids ([MS-OXPROPS]) read from the message / attachment property blocks.
_PR_BODY = 0x1000
_PR_RTF_COMPRESSED = 0x1009
_PR_BODY_HTML = 0x1013  # PR_BODY_HTML (string) and PR_HTML (binary) share the id
_PR_INTERNET_CPID = 0x3FDE
_PR_DISPLAY_NAME = 0x3001
_PR_ATTACH_DATA = 0x3701  # PR_ATTACH_DATA_BIN (binary) / PR_ATTACH_DATA_OBJ (object)
_PR_ATTACH_FILENAME = 0x3704
_PR_ATTACH_METHOD = 0x3705
_PR_ATTACH_LONG_FILENAME = 0x3707
_PR_ATTACH_MIME_TAG = 0x370E
_MESSAGE_PROPERTIES = frozenset({_PR_BODY, _PR_RTF_COMPRESSED, _PR_BODY_HTML, _PR_INTERNET_CPID})
_ATTACHMENT_PROPERTIES = frozenset(
    {
        _PR_DISPLAY_NAME,
        _PR_ATTACH_DATA,
        _PR_ATTACH_FILENAME,
        _PR_ATTACH_METHOD,
        _PR_ATTACH_LONG_FILENAME,
        _PR_ATTACH_MIME_TAG,
    }
)

# MAPI property types.
_PT_STRING8, _PT_UNICODE, _PT_BINARY, _PT_OBJECT, _PT_LONG = 0x1E, 0x1F, 0x102, 0x0D, 0x03
_MULTI_VALUE = 0x1000
#: Fixed-size property types -> bytes per value.
_FIXED_SIZES = {
    0x02: 2,  # PT_SHORT
    0x03: 4,  # PT_LONG
    0x04: 4,  # PT_FLOAT
    0x05: 8,  # PT_DOUBLE
    0x06: 8,  # PT_CURRENCY
    0x07: 8,  # PT_APPTIME
    0x0A: 4,  # PT_ERROR
    0x0B: 2,  # PT_BOOLEAN
    0x14: 8,  # PT_I8
    0x40: 8,  # PT_SYSTIME
    0x48: 16,  # PT_CLSID
}
#: Variable-length property types (a length-prefixed, 4-byte padded value each).
_VARIABLE = frozenset({0x00, _PT_OBJECT, _PT_STRING8, _PT_UNICODE, _PT_BINARY})

# PR_ATTACH_METHOD values ([MS-OXCMSG] 2.2.2.9).
_ATTACH_BY_VALUE, _ATTACH_EMBEDDED_MESSAGE, _ATTACH_OLE = 1, 5, 6

_OBJECT_HEADER = struct.Struct("<HHI")  # attribute id, attribute type, data length
_U32 = struct.Struct("<I")


class TnefError(ValueError):
    """The TNEF part cannot be decoded safely. The text is a short reason, never wire content."""


@dataclass(slots=True)
class TnefFile:
    """One attachment taken out of a TNEF part."""

    name: str
    content: bytes
    content_type: str


@dataclass(slots=True)
class TnefContents:
    """What a TNEF part holds that a client can use."""

    files: list[TnefFile] = field(default_factory=list)
    #: Attachments present but not extractable here (an embedded message, an OLE object, no data).
    skipped: int = 0
    body_text: str | None = None
    body_html: str | None = None
    #: The decompressed RTF body — only when the TNEF has neither an HTML nor a plain body.
    rtf: bytes | None = None


@dataclass(slots=True)
class _Draft:
    """An attachment while its attributes are still arriving."""

    title: bytes | None = None
    data: bytes | None = None
    props: dict[int, tuple[int, bytes]] = field(default_factory=dict)


def _pad4(length: int) -> int:
    return (length + 3) & ~3


def _objects(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """``(level, attribute id, payload)`` of every attribute after the 6-byte stream header.

    Linear in the input: each attribute is sliced once. Checksums are not verified (real mail has
    attributes with wrong ones, and the transport already guards the bytes); an attribute cut short
    of its data is an error; fewer than 11 trailing bytes are garbage and ignored.
    """
    size = len(data)
    pos = 6
    count = 0
    while size - pos >= 11:  # level + id + type + length (9) + checksum (2)
        count += 1
        if count > MAX_OBJECTS:
            raise TnefError("too many attributes")
        level = data[pos]
        ident, _kind, length = _OBJECT_HEADER.unpack_from(data, pos + 1)
        start = pos + 9
        end = start + length
        if end > size:
            raise TnefError("truncated attribute")  # a missing final checksum is tolerated
        yield level, ident, data[start:end]
        pos = end + 2


def _mapi_properties(block: bytes, wanted: frozenset[int]) -> dict[int, tuple[int, bytes]]:
    """The ``wanted`` properties of a MAPI property block as ``{id: (type, first value's bytes)}``.

    Every property is walked (to find the next), but only the wanted ones are kept. Counts and
    lengths are checked against the bytes that remain, so a hostile block ends in :class:`TnefError`
    after at most one pass over its own length.
    """
    size = len(block)
    if size < 4:
        raise TnefError("short property block")
    (count,) = _U32.unpack_from(block, 0)
    if count > MAX_PROPERTIES or count * 8 > size - 4:
        raise TnefError("bad property count")
    found: dict[int, tuple[int, bytes]] = {}
    pos = 4
    for _ in range(count):
        if pos + 4 > size:
            raise TnefError("truncated property")
        raw_type, prop_id = struct.unpack_from("<HH", block, pos)
        pos += 4
        if prop_id >= 0x8000:  # a named property: GUID, then a numeric id or a UTF-16 name
            if pos + 20 > size:
                raise TnefError("truncated property name")
            (kind,) = _U32.unpack_from(block, pos + 16)
            pos += 20
            if kind == 0:
                pos += 4
            elif kind == 1:
                if pos + 4 > size:
                    raise TnefError("truncated property name")
                (name_length,) = _U32.unpack_from(block, pos)
                pos += 4 + _pad4(name_length)
            else:
                raise TnefError("unknown property name kind")
            if pos > size:
                raise TnefError("truncated property name")
        base = raw_type & ~_MULTI_VALUE
        multi = bool(raw_type & _MULTI_VALUE)
        if base in _FIXED_SIZES:
            width = _FIXED_SIZES[base]
            values = 1
            if multi:
                if pos + 4 > size:
                    raise TnefError("truncated property")
                (values,) = _U32.unpack_from(block, pos)
                pos += 4
            span = values * width
            if values > size or pos + span > size:
                raise TnefError("truncated property value")
            if prop_id in wanted and prop_id not in found and values:
                found[prop_id] = (base, block[pos : pos + width])
            pos = min(pos + _pad4(span), size)  # 2-byte values are padded out to a multiple of 4
        elif base in _VARIABLE:
            if pos + 4 > size:
                raise TnefError("truncated property")
            (values,) = _U32.unpack_from(block, pos)  # the MV count, or the value count (1)
            pos += 4
            if values > (size - pos) // 4:
                raise TnefError("bad value count")
            for index in range(values):
                if pos + 4 > size:
                    raise TnefError("truncated property value")
                (length,) = _U32.unpack_from(block, pos)
                pos += 4
                if length > size - pos:
                    raise TnefError("truncated property value")
                if index == 0 and prop_id in wanted and prop_id not in found:
                    found[prop_id] = (base, block[pos : pos + length])
                pos = min(pos + _pad4(length), size)
        else:
            raise TnefError("unsupported property type")
    return found


# --- text ------------------------------------------------------------------------------------

#: Windows code pages Python names differently from ``cp<number>``.
_CODECS = {
    20127: "ascii",
    20866: "koi8-r",
    21866: "koi8-u",
    51932: "euc_jp",
    54936: "gb18030",
    65001: "utf-8",
    **{28590 + n: f"iso-8859-{n}" for n in range(1, 10)},
    28605: "iso-8859-15",
}


def _codec(codepage: int | None) -> str:
    """A Python codec for a Windows code page number (cp1252 when unknown)."""
    if codepage:
        for name in (_CODECS.get(codepage), f"cp{codepage}"):
            if name:
                try:
                    return codecs.lookup(name).name
                except LookupError:
                    continue
    return "cp1252"


def _text(raw: bytes, prop_type: int, codepage: str) -> str:
    """A string property's value: UTF-16 for ``PT_UNICODE``, else ``codepage``; no trailing NULs."""
    codec = "utf-16-le" if prop_type == _PT_UNICODE else codepage
    return raw.decode(codec, errors="replace").replace("\x00", "")


def _body_text(prop: tuple[int, bytes], declared: int | None, fallback: str) -> str:
    """A body property's text: UTF-16 for ``PT_UNICODE``; else the declared Internet code page, or
    (none declared) UTF-8 when the bytes are valid UTF-8, else ``fallback``."""
    prop_type, raw = prop
    if prop_type == _PT_UNICODE or declared:
        return _text(raw, prop_type, _codec(declared))
    try:
        return raw.decode("utf-8").replace("\x00", "")
    except UnicodeDecodeError:
        return _text(raw, prop_type, fallback)


def _string(props: dict[int, tuple[int, bytes]], key: int, codepage: str) -> str:
    prop = props.get(key)
    return _text(prop[1], prop[0], codepage) if prop is not None else ""


def _long(prop: tuple[int, bytes] | None) -> int | None:
    if prop is None or prop[0] != _PT_LONG or len(prop[1]) < 4:
        return None
    return _U32.unpack_from(prop[1])[0]


def _file_name(candidates: list[str]) -> str:
    """A safe file name: the first usable candidate, minus directory part and control characters."""
    for candidate in candidates:
        name = re.sub(
            r"[\x00-\x1f\x7f]", "", candidate.replace("\\", "/").rsplit("/", 1)[-1]
        ).strip()
        if name and name not in (".", ".."):
            stem, dot, extension = name.rpartition(".")
            return f"{stem[: 255 - len(extension) - 1]}.{extension}" if dot and stem else name[:255]
    return "attachment"


def _content_type(name: str, tag: str | None) -> str:
    """The attachment's content type: its MIME tag when well formed and specific, else a guess
    from the file name."""
    if tag and re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", tag.strip()):
        tag = tag.strip().lower()
        if tag != "application/octet-stream":
            return tag
    guessed, _encoding = mimetypes.guess_type(name, strict=False)
    return guessed or "application/octet-stream"


# --- RTF -------------------------------------------------------------------------------------

#: The dictionary every compressed-RTF stream starts with ([MS-OXRTFCP] 2.1.3.1.1), 207 bytes.
_RTF_DICTIONARY = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss \\fmodern "
    b"\\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier{\\colortbl\\red0\\green0"
    b"\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)


def decompress_rtf(data: bytes, limit: int = MAX_RTF_BYTES) -> bytes:
    """The RTF inside a ``PR_RTF_COMPRESSED`` value ([MS-OXRTFCP]): LZFu, or stored (``MELA``).

    The output is capped at ``limit`` bytes; the declared sizes and the CRC are not trusted.
    """
    if len(data) < 16:
        raise TnefError("short compressed RTF")
    magic = data[8:12]
    if magic == b"MELA":
        return data[16 : 16 + limit]
    if magic != b"LZFu":
        raise TnefError("unknown RTF compression")
    window = bytearray(_RTF_DICTIONARY.ljust(4096, b" "))
    write = len(_RTF_DICTIONARY)
    out = bytearray()
    pos, size = 16, len(data)
    while pos < size:
        control = data[pos]
        pos += 1
        for bit in range(8):
            if control & (1 << bit):  # a back reference: 12-bit offset, 4-bit length - 2
                if pos + 2 > size:
                    return bytes(out)  # a stream cut short of its end marker: keep what decoded
                high, low = data[pos], data[pos + 1]
                pos += 2
                offset = (high << 4) | (low >> 4)
                if offset == write:  # the end marker: a reference to the write position
                    return bytes(out)
                for _ in range((low & 0x0F) + 2):
                    byte = window[offset]
                    offset = (offset + 1) & 0xFFF
                    out.append(byte)
                    window[write] = byte
                    write = (write + 1) & 0xFFF
            else:
                if pos >= size:
                    break
                byte = data[pos]
                pos += 1
                out.append(byte)
                window[write] = byte
                write = (write + 1) & 0xFFF
            if len(out) > limit:
                raise TnefError("RTF too large")
    return bytes(out)  # no end marker: keep what decoded


#: RTF groups whose content is not body text (their whole group is skipped).
_RTF_SKIPPED = frozenset(
    {
        "fonttbl",
        "colortbl",
        "stylesheet",
        "info",
        "pict",
        "object",
        "header",
        "headerl",
        "headerr",
        "headerf",
        "footer",
        "footerl",
        "footerr",
        "footerf",
        "footnote",
        "annotation",
        "fldinst",
        "listtable",
        "listoverridetable",
        "rsidtbl",
        "generator",
        "themedata",
        "colorschememapping",
        "latentstyles",
        "datastore",
        "xmlnstbl",
    }
)
#: RTF control words that print a character.
_RTF_SYMBOLS = {
    "par": "\n",
    "line": "\n",
    "sect": "\n",
    "page": "\n",
    "row": "\n",
    "nestrow": "\n",
    "tab": "\t",
    "cell": "\t",
    "nestcell": "\t",
    "emdash": "\u2014",
    "endash": "\u2013",
    "bullet": "\u2022",
    "lquote": "\u2018",
    "rquote": "\u2019",
    "ldblquote": "\u201c",
    "rdblquote": "\u201d",
    "emspace": " ",
    "enspace": " ",
}
_RTF_WORD = re.compile(r"\\([A-Za-z]+)(-?\d+)? ?")


def rtf_to_text(rtf: bytes) -> str:
    """Plain text from RTF: a minimal stripper, not a renderer.

    Keeps the text, paragraph and tab breaks, ``\\'hh`` and ``\\uN`` characters; drops font/colour/
    style tables, pictures, objects, headers/footers and every ``\\*`` destination (which includes
    the HTML an Exchange "encapsulated HTML" RTF carries — its RTF rendering of the same text is
    what is kept). Group nesting is capped at :data:`_MAX_RTF_DEPTH`; a deeper document raises
    :class:`TnefError`.
    """
    source = rtf.decode("latin-1")
    out: list[str] = []
    pending: bytearray = bytearray()  # \'hh bytes waiting for their code page
    stack: list[tuple[bool, int]] = []
    skipping = False
    unicode_skip = 1  # \ucN: characters a \uN escape is followed by as a fallback
    fallback = 0  # fallback characters still to drop after a \uN
    codec = "cp1252"
    first = False  # the next token is the first of its group
    pos, size = 0, len(source)

    def flush() -> None:
        if pending:
            out.append(pending.decode(codec, errors="replace"))
            pending.clear()

    while pos < size:
        char = source[pos]
        if char == "{":
            if len(stack) >= _MAX_RTF_DEPTH:
                raise TnefError("RTF nested too deeply")
            stack.append((skipping, unicode_skip))
            first = True
            pos += 1
        elif char == "}":
            if stack:
                skipping, unicode_skip = stack.pop()
            first = False
            pos += 1
        elif char == "\\":
            nxt = source[pos + 1 : pos + 2]
            if nxt == "'":
                digits = source[pos + 2 : pos + 4]
                if re.fullmatch(r"[0-9a-fA-F]{2}", digits):
                    pos += 4
                    if fallback:
                        fallback -= 1
                    elif not skipping:
                        pending.append(int(digits, 16))
                else:
                    pos += 2
                first = False
                continue
            flush()
            match = _RTF_WORD.match(source, pos)
            if match is not None:
                word, param = match.group(1), match.group(2)
                pos = match.end()
                if first and word in _RTF_SKIPPED:
                    skipping = True
                elif word == "bin" and param and int(param) > 0:
                    pos += int(param)  # raw binary follows: not RTF syntax
                elif word == "uc" and param:
                    unicode_skip = max(0, int(param))
                elif word == "ansicpg" and param:
                    codec = _codec(int(param))
                elif word == "u" and param:
                    if not skipping:
                        out.append(chr(int(param) & 0xFFFF))
                    fallback = unicode_skip
                elif word in _RTF_SYMBOLS and not skipping and not fallback:
                    out.append(_RTF_SYMBOLS[word])
            else:
                pos += 2
                if nxt == "*":
                    if first:
                        skipping = True
                    continue  # \* does not end "first": the destination word follows
                if fallback:
                    fallback -= 1
                elif not skipping:
                    if nxt in "\\{}":
                        out.append(nxt)
                    elif nxt in "\r\n":
                        out.append("\n")
                    elif nxt == "~":
                        out.append(" ")
                    elif nxt == "_":
                        out.append("-")
            first = False
        elif char in "\r\n":
            pos += 1
        else:
            if fallback:
                fallback -= 1
            elif not skipping:
                flush()
                out.append(char)
            pos += 1
            first = False
    flush()
    text = "".join(out).encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", "replace")
    return re.sub(r"\n{3,}", "\n\n", text.replace("\xa0", " ").replace("\x00", "")).strip()


# --- decoding --------------------------------------------------------------------------------


def decode_tnef(data: bytes, *, max_attachments: int = MAX_ATTACHMENTS) -> TnefContents:
    """Decode one TNEF stream into its attachments and body, or raise :class:`TnefError`.

    Only by-value file attachments are extracted. An embedded message or OLE object (or an
    attachment with no data) is counted in :attr:`TnefContents.skipped` so the caller can keep the
    original part for it. At most ``max_attachments`` attachments are read.
    """
    if len(data) > MAX_TNEF_BYTES:
        raise TnefError("TNEF part too large")
    if len(data) < 6 or _U32.unpack_from(data, 0)[0] != _SIGNATURE:
        raise TnefError("not a TNEF stream")

    oem_codepage: int | None = None
    message: dict[int, tuple[int, bytes]] = {}
    legacy_body: bytes | None = None
    drafts: list[_Draft] = []
    for level, ident, payload in _objects(data):
        if level == _LEVEL_MESSAGE:
            if ident == _ATT_OEM_CODEPAGE and len(payload) >= 4:
                oem_codepage = _U32.unpack_from(payload)[0]
            elif ident == _ATT_MAPI_PROPS:
                for key, value in _mapi_properties(payload, _MESSAGE_PROPERTIES).items():
                    message.setdefault(key, value)
            elif ident == _ATT_BODY:
                legacy_body = payload
        elif level == _LEVEL_ATTACHMENT:
            if ident == _ATT_ATTACH_RENDDATA:  # each attachment starts with its rendering data
                if len(drafts) >= max_attachments:
                    raise TnefError("too many attachments")
                drafts.append(_Draft())
            elif drafts:
                draft = drafts[-1]
                if ident == _ATT_ATTACH_DATA:
                    draft.data = payload
                elif ident == _ATT_ATTACH_TITLE:
                    draft.title = payload
                elif ident == _ATT_ATTACHMENT:
                    for key, value in _mapi_properties(payload, _ATTACHMENT_PROPERTIES).items():
                        draft.props.setdefault(key, value)

    narrow = _codec(oem_codepage)
    contents = TnefContents()
    for draft in drafts:
        props = draft.props
        method = _long(props.get(_PR_ATTACH_METHOD)) or _ATTACH_BY_VALUE
        binary = props.get(_PR_ATTACH_DATA)
        content = binary[1] if binary is not None and binary[0] == _PT_BINARY else draft.data
        if method in (_ATTACH_EMBEDDED_MESSAGE, _ATTACH_OLE) or content is None:
            contents.skipped += 1
            continue

        name = _file_name(
            [
                _string(props, _PR_ATTACH_LONG_FILENAME, narrow),
                _string(props, _PR_ATTACH_FILENAME, narrow),
                draft.title.decode(narrow, errors="replace").replace("\x00", "")
                if draft.title
                else "",
                _string(props, _PR_DISPLAY_NAME, narrow),
            ]
        )
        mime_tag = _string(props, _PR_ATTACH_MIME_TAG, narrow)
        contents.files.append(TnefFile(name, content, _content_type(name, mime_tag)))

    declared = _long(message.get(_PR_INTERNET_CPID))
    html = message.get(_PR_BODY_HTML)
    if html is not None:
        text = _body_text(html, declared, narrow)
        contents.body_html = text if text.strip() else None
    plain = message.get(_PR_BODY)
    if plain is not None:
        text = _body_text(plain, declared, narrow)
        contents.body_text = text if text.strip() else None
    elif legacy_body:
        text = legacy_body.decode(narrow, errors="replace").replace("\x00", "")
        contents.body_text = text if text.strip() else None
    rtf = message.get(_PR_RTF_COMPRESSED)
    if rtf is not None and contents.body_html is None and contents.body_text is None:
        try:
            contents.rtf = decompress_rtf(rtf[1]) or None
        except TnefError:
            contents.rtf = None  # an unreadable RTF body does not cost the attachments
    return contents


# --- delivery glue ---------------------------------------------------------------------------


def is_tnef(attachment: ParsedAttachment) -> bool:
    """Whether a parsed attachment is (labelled as) a TNEF part: the predicate of
    :func:`~pyexchangeserver.content.mime.is_tnef_entity`, of the type and name that the tree a
    message is parsed from gives the attachment."""
    return is_tnef_entity(attachment.content_type, attachment.name)


def _has_body(parsed: ParsedMessage) -> bool:
    """Whether the message carries visible body text of its own."""
    html = html_to_text(parsed.body_html or "", links=False)
    return bool((parsed.body_text or "").strip() or html.strip())


@dataclass(slots=True)
class TnefPart:
    """One TNEF part that was unwrapped: the record the expanded MIME is rebuilt from."""

    #: Which TNEF-labelled part of the message this was (0 = the first one in document order).
    ordinal: int
    #: Size in bytes of the part's decoded payload, to recognise the same part again.
    size: int
    #: The attachments that took its place, in order (identities, not copies).
    files: list[ParsedAttachment]
    #: The original part stays beside ``files`` (it held something not extracted).
    kept: bool
    #: The part was the whole message (a single-part TNEF), not a child of a multipart.
    top: bool = False


@dataclass(slots=True)
class TnefOutcome:
    """What :func:`unwrap_tnef` did to a message."""

    #: TNEF parts replaced by (or reduced to) their contents.
    unwrapped: int = 0
    #: Attachments extracted in all (``message.rtf`` included).
    extracted: int = 0
    #: TNEF parts left exactly as they were, each with a short reason.
    opaque: list[tuple[ParsedAttachment, str]] = field(default_factory=list)
    #: One record per unwrapped part (see :class:`TnefPart`).
    parts: list[TnefPart] = field(default_factory=list)
    #: The message had no body of its own and took the TNEF's.
    body_adopted: bool = False


def top_level_tnef(raw: bytes) -> ParsedAttachment | None:
    """The whole message as a TNEF attachment, when it is a single-part TNEF; else None.

    :func:`~pyexchangeserver.content.mime.parse_message` lists no attachment for a message that
    *is* one TNEF entity (a ``winmail.dat`` or an ``application/ms-tnef`` with no multipart around
    it): the entity is the message. Returns the entity (decoded payload) so :func:`unwrap_tnef` can
    treat it like any other TNEF part (it stays a row when it stays opaque).

    **It is the reading ``parse_message`` makes** (:attr:`~pyexchangeserver.content.mime.
    TreeReading.top`), asked of the same tree by the same predicate
    (:func:`~pyexchangeserver.content.mime.is_tnef_entity`): what that reading leaves out of
    ``parsed`` is what is found here, and no more. It was a parse of its own, of the bytes as
    received, behind a look at their first 64 KiB for a literal ``tnef`` or ``winmail.dat`` (the
    name of a TNEF written as an encoded word, as RFC 2231 sections, or with a control character a
    defanged header word loses, holds neither), and a ``text/*`` entity was no TNEF to it: a
    message the one dropped and the other did not find was lost. A
    caller that has read the message already asks its reading instead
    (:meth:`~pyexchangeserver.content.reading.MessageReading.top_tnef`): this reads it again.
    """
    return read_tree(raw).top


def unwrap_note_tnef(
    parsed: ParsedMessage,
    raw: bytes,
    *,
    top_of: Callable[[bytes], ParsedAttachment | None] = top_level_tnef,
) -> TnefOutcome:
    """Unwrap the winmail.dat of a received note, as delivery does (and as a re-parse of the stored
    message must): :func:`unwrap_tnef` on ``parsed``, which first stands in a message that is
    nothing but one TNEF entity (:func:`top_level_tnef`). ``parsed`` is changed in place.

    **A TNEF that stays opaque keeps its row**, whether it is the whole message or a
    part of a multipart: a client must be able to see the file that came. It was dropped again for
    a single-part message (no row, "as before"), which a multipart's opaque TNEF never was.

    ``top_of`` finds that entity in ``raw``: :func:`top_level_tnef` reads the whole message for it;
    a caller that has read the message already gives the entity its reading kept
    (:meth:`~pyexchangeserver.content.reading.MessageReading.top_tnef`)."""
    # A message that is nothing but one TNEF entity has no attachments to the MIME parser: stand it
    # in as one, and it is unwrapped like any other, or stays what it is.
    whole = None if parsed.attachments else top_of(raw)
    if whole is not None:
        parsed.attachments.append(whole)
    return unwrap_tnef(parsed, top=whole)


def unwrapped_copy(
    parsed: ParsedMessage,
    raw: bytes,
    *,
    top_of: Callable[[bytes], ParsedAttachment | None] = top_level_tnef,
) -> tuple[ParsedMessage, TnefOutcome]:
    """:func:`unwrap_note_tnef` on a copy of ``parsed``: the message as a received note files it,
    and what was done to it. ``parsed`` is left as it was, so that one reading can serve a received
    note and an authored copy (a Sent copy, a draft) of the same bytes, which keeps its winmail.dat.
    This is the one place that reading is made: delivery and ``reparse-mail`` both use it."""
    reading = parsed.copy()
    return reading, unwrap_note_tnef(reading, raw, top_of=top_of)


def unwrap_tnef(parsed: ParsedMessage, *, top: ParsedAttachment | None = None) -> TnefOutcome:
    """Replace each decodable TNEF part of ``parsed`` by the attachments inside it.

    A part is replaced only when decoding succeeds and it offers something: at least one
    attachment, or a body the message lacks. The body is adopted only when the message has no
    visible body of its own: the TNEF's HTML, else its plain text, else its RTF as plain text (the
    RTF itself becomes ``message.rtf`` when it has no text). When the TNEF also holds something not
    extracted (an embedded message, an OLE object) the original part stays beside the new
    attachments so nothing is lost. Any failure — corrupt, oversized, too many attachments, or
    nothing worth taking — leaves the part untouched and reports it in :attr:`TnefOutcome.opaque`.

    ``parsed`` is changed in place; the message bytes it was parsed from are not. ``top`` names the
    attachment, if any, that stands for the whole message (:func:`top_level_tnef`).
    """
    outcome = TnefOutcome()
    budget = MAX_ATTACHMENTS
    attachments: list[ParsedAttachment] = []
    ordinal = -1
    for attachment in parsed.attachments:
        if not is_tnef(attachment):
            attachments.append(attachment)
            continue
        ordinal += 1
        try:
            contents = decode_tnef(attachment.content, max_attachments=budget)
        except TnefError as exc:
            outcome.opaque.append((attachment, str(exc)))
            attachments.append(attachment)
            continue
        except Exception as exc:  # a decoder bug must never cost the message its delivery
            outcome.opaque.append((attachment, f"decoder error {type(exc).__name__}"))
            attachments.append(attachment)
            continue

        files = [
            ParsedAttachment(f.name, f.content_type, None, False, f.content) for f in contents.files
        ]
        adopt = not _has_body(parsed)
        text, html = contents.body_text, contents.body_html
        if adopt and text is None and html is None and contents.rtf is not None:
            try:
                text = rtf_to_text(contents.rtf) or None
            except Exception:  # a best-effort conversion: the RTF is kept as an attachment instead
                text = None
            if text is None:
                files.append(
                    ParsedAttachment("message.rtf", "application/rtf", None, False, contents.rtf)
                )
        takes_body = adopt and (text is not None or html is not None)
        if not files and not takes_body:
            outcome.opaque.append((attachment, "nothing to take"))
            attachments.append(attachment)
            continue
        if takes_body:
            parsed.set_body(text, html)
            outcome.body_adopted = True
        if contents.skipped:
            attachments.append(attachment)  # keep the original for what was not extracted
        attachments.extend(files)
        budget -= len(files)
        outcome.unwrapped += 1
        outcome.extracted += len(files)
        outcome.parts.append(
            TnefPart(
                ordinal,
                len(attachment.content),
                files,
                kept=bool(contents.skipped),
                top=attachment is top,
            )
        )
    parsed.attachments = attachments
    return outcome
