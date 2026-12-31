"""RFC 5322 / MIME parsing into the store's item projection ([MS-OXCMAIL] role).

The raw MIME is kept authoritative on the item; this extracts the promoted fields
and child rows (recipients, attachments, body) the protocols serve without
re-parsing. Uses the stdlib ``email`` modern API under ``policy.default``.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import hashlib
import importlib
import logging
import re
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.message import EmailMessage, MIMEPart
from email.utils import formataddr, getaddresses, parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from ..mailaddr import domain_a_label
from .conversation import message_id
from .headerblocks import head_end, straighten
from .headerguard import (
    DEFAULT_POLICY,
    UNUSABLE_CHARSET,
    DecodedMessage,
    HeaderLimits,
    Skeleton,
    body_offset,
    parse_bytes,
    parse_checked,
    parse_header_text,
    parse_headers,
    parse_skeleton,
)
from .textconv import html_to_text

logger = logging.getLogger(__name__)

_WS = re.compile(r"\s+")

#: Content types that name a TNEF part ([MS-OXCMAIL] 2.1.3.1); a ``winmail.dat`` file name is the
#: other signal (some gateways relabel the part ``application/octet-stream``). :mod:`.tnef`
#: unwraps them.
TNEF_CONTENT_TYPES = frozenset({"application/ms-tnef", "application/vnd.ms-tnef"})


def is_tnef_entity(content_type: str, name: str) -> bool:
    """Whether a MIME entity of this content type and file name is a TNEF part to unwrap: THE
    predicate, asked by every place that decides it.

    **Of one reading.** The type and the name are always those the tree of
    ``defang_headers(raw)`` gives (:func:`read_tree`): the reading :func:`parse_message` is made
    from, and so the one every name and type a client is shown comes from (an attachment row is a
    :class:`ParsedAttachment` of that tree). That is the reading to ask of, and not the bytes as
    received, because it is the only one the answer can be about the same entity in: a header word
    that decodes to a control character reads as a name without it (``win=01mail.dat`` is
    ``winmail.dat`` once the word is defanged), the rows hold that name, and a part the rows would
    call ``winmail.dat`` and the unwrapping did not take for one is a part lost. Asked of two
    readings, it was: :func:`parse_message` dropped a message that is one such entity from its
    attachments because it read ``winmail.dat``, and ``top_level_tnef`` read the bytes as received
    and a prefilter over them (a literal ``tnef`` or ``winmail.dat`` in the first 64 KiB, which a
    name written as an encoded word, as RFC 2231 sections or with a control character does not
    contain), found no TNEF to unwrap: neither kept nor unwrapped. The three places that ask it
    now ask it of the one reading: the drop and the entity it stands in for
    (:func:`_top_entity`, in :func:`_read_message`), the unwrapping of the rows
    (:func:`~pyexchangeserver.content.tnef.is_tnef`), and the expansion of the stored bytes for the
    clients that read MIME (``tnefmime``, whose root header block is defanged the same way)."""
    return content_type in TNEF_CONTENT_TYPES or name.lower() == "winmail.dat"


@dataclass(slots=True)
class ParsedAddress:
    name: str
    address: str

    def formatted(self) -> str:
        return readable_address(self.name, self.address)


@dataclass(slots=True)
class ParsedAttachment:
    name: str
    content_type: str
    content_id: str | None
    is_inline: bool
    content: bytes


@dataclass(slots=True)
class ParsedMessage:
    subject: str = ""
    #: The ``From`` originator (kept this name for back-compat; it is the From).
    sender: ParsedAddress | None = None
    #: The RFC 5322 ``Sender`` — the actual submitter when it differs from From
    #: (send-on-behalf). None when the message carries no distinct Sender.
    actual_sender: ParsedAddress | None = None
    to: list[ParsedAddress] = field(default_factory=list)
    cc: list[ParsedAddress] = field(default_factory=list)
    bcc: list[ParsedAddress] = field(default_factory=list)
    #: The RFC 5322 ``Reply-To`` addresses -- where a reply to this message is addressed.
    reply_to: list[ParsedAddress] = field(default_factory=list)
    date_sent: datetime | None = None
    internet_message_id: str | None = None
    references: str | None = None
    in_reply_to: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    native_body_type: int = 1  # 1 plain, 2 HTML
    body_preview: str = ""
    attachments: list[ParsedAttachment] = field(default_factory=list)
    size: int = 0

    @property
    def native_body(self) -> str:
        if self.native_body_type == 2:
            return self.body_html or ""
        return self.body_text or ""

    def copy(self) -> ParsedMessage:
        """A copy that can be changed (``set_body``, new ``attachments``) without changing this one.

        The lists are the copy's own. The addresses and attachments in them are shared: nothing
        changes those (:func:`~pyexchangeserver.content.tnef.unwrap_tnef` builds new attachments and
        a new list). One reading serves every copy made from the same bytes, so whatever has to
        change a reading changes a copy.
        """
        return replace(
            self,
            to=list(self.to),
            cc=list(self.cc),
            bcc=list(self.bcc),
            reply_to=list(self.reply_to),
            attachments=list(self.attachments),
        )

    def set_body(self, text: str | None, html: str | None) -> None:
        """Set the plain/HTML body and derive the native type + preview from them.

        The one place the body projection is decided: HTML makes the native type 2 (its preview
        is the plain text when there is one, else the tag-stripped HTML), otherwise plain.
        """
        self.body_text = text
        self.body_html = html
        if html:
            self.native_body_type = 2
            preview_source = text or html_to_text(html, links=False, limit=4 * _PREVIEW_CHARS)
        else:
            self.native_body_type = 1
            preview_source = text or ""
        self.body_preview = _preview(preview_source)


#: An RFC 2047 encoded word as it stands in a header: ``=?charset?B|Q?text?=``.
_ENCODED_WORD = re.compile(rb"=\?[^?\s]+\?[bBqQ]\?[^?\s]*\?=")
#: The decoder ``policy.default``'s header parser calls on every encoded word (see
#: :func:`_decoded_word`). It has no typeshed stub, hence the dynamic import.
_ENCODED_WORDS = importlib.import_module("email._encoded_words")
#: What may not appear in a header value: a line break would start another header (every boundary
#: ``str.splitlines`` knows, which is what the standard library refuses in a header value: CR, LF,
#: VT, FF, U+001C..U+001E, NEL, U+2028, U+2029), NUL ends the text in C-string consumers. The one
#: definition: ``compose``, the iMIP writer and the EWS draft writers all use it.
HEADER_BREAKS = re.compile("[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029\x00]+")
#: The other C0 controls but TAB: not text, dropped from a header value.
HEADER_CONTROLS = re.compile("[\x01-\x08\x0e-\x1b\x1f]")


def header_safe(value: str) -> str:
    """``value`` as one header line: a line-break run (CR, LF, VT, FF, NEL, U+2028, ... or NUL)
    becomes one space, a TAB a space, any other C0 control is dropped.

    ``EmailMessage`` refuses a header value holding a line break -- of any of the kinds
    ``str.splitlines`` knows, not only CR and LF (a ``ValueError``, which would surface as an HTTP
    500) -- and a subject or display name is client text, or text an external sender chose:
    ``Name&#13;&#10;Bcc: x`` must neither fail the request nor start a header of its own, and an
    RFC 2047 word that decodes to a vertical tab must not make every reply to the message fail.
    """
    text = HEADER_BREAKS.sub(" ", value).replace("\t", " ")
    return HEADER_CONTROLS.sub("", text).strip()


def readable_address(name: str, address: str) -> str:
    """``Name <address>`` as people read it, for the text of a mail or a page. A header field takes
    :func:`format_address`, which writes a name beyond ASCII in the code of a header."""
    return f"{name} <{address}>" if name else address


def format_address(name: str, address: str) -> str:
    """``Name <address>`` for a header field, as ``email.utils.formataddr`` writes it, and the
    address as it is when that is not ASCII. (In a text it is :func:`readable_address`.)

    ``formataddr`` quotes a display name holding specials and RFC 2047-encodes a non-ASCII one, but
    it refuses a non-ASCII address with a ``UnicodeEncodeError``. Such an address is no fault of a
    message: it is an internationalized one (RFC 6531: ``jose@exämple.com``), or the raw 8-bit
    bytes of a sender's header, and the reader of the server keeps and writes it as it is
    (``headerguard._address_wire``). The web's Send of a stored draft, EWS CreateItem and
    SendItem, the EAS draft writer and the iMIP writer all answered an HTTP 500 for a recipient row
    that holds one. The name is written exactly as ``formataddr`` writes it; the one rule, here.
    """
    try:
        return formataddr((name, address))
    except UnicodeEncodeError:
        if not name:
            return address
        return formataddr((name, "x"))[: -len("<x>")] + f"<{address}>"


#: The fields of a message that hold addresses a composer writes (RFC 5322 section 3.6.2 and 3.6.3).
_ADDRESS_FIELDS = ("From", "Sender", "To", "Cc", "Bcc", "Reply-To")


def fit_addresses(message: EmailMessage) -> EmailMessage:
    """Make the address fields of a message that was composed from strings fit the wire, in place.

    The standard library writes an address it cannot put in ASCII as RFC 2047 encoded words
    (``=?utf-8?b?...?=@=?utf-8?b?...?=``, not an address any reader takes). For an internationalised
    address (RFC 6531) this does what it needs: an address whose domain alone is internationalised
    is written with the domain as its **A-label** (valid with or without SMTPUTF8), and a message
    with an address whose local part is not ASCII is written under a ``utf8`` clone of its policy
    (raw UTF-8 headers, RFC 6532), which the relay sends only to a hop that offers SMTPUTF8. A
    message with only ASCII addresses is not touched. Call it once the fields are set and before the
    message is written.
    """
    utf8 = False
    for name in _ADDRESS_FIELDS:
        values = message.get_all(name)
        if not values:
            continue
        pairs = getaddresses([str(value) for value in values])
        if all(address.isascii() for _name, address in pairs):
            continue
        fitted: list[str] = []
        for display, address in pairs:
            local, at, domain = address.rpartition("@")
            if at and not domain.isascii():
                with contextlib.suppress(ValueError):  # (else as it is: the relay refuses it)
                    address = f"{local}@{domain_a_label(domain)}"
            if not address.rpartition("@")[0].isascii():
                utf8 = True
            fitted.append(format_address(display, address) if address else display)
        message.replace_header(name, ", ".join(fitted))
    policy: Any = message.policy
    if utf8 and not policy.utf8:
        message.policy = policy.clone(utf8=True)
    return message


def _decoded_word(word: bytes) -> str | None:
    """The text one encoded word stands for, or None when it cannot be decoded.

    Reads the word the way the header parser of ``policy.default`` does -- this IS that parser's
    decoder -- so a word the parser turns into a CR, LF or NUL is a word seen here as one. Bad or
    missing base64 padding, stray characters in base64 and an unusable charset are judged as the
    parser judges them. ``email.header.decode_header`` is not used for this: it refuses base64 that
    the parser reads, so a hostile ``=?utf-8?b?DQ*?=`` (a CR) would slip through unseen.

    Never raises: ``word`` is whatever a sender put between ``=?`` and ``?=``, and the decoder may
    refuse it in any of its ways (a ``ValueError`` for a charset no codec can use as text, a NUL in
    the charset name, ...). A word that cannot be read is a word the parser does not read either,
    so the caller leaves it exactly as it came.
    """
    try:
        # "surrogateescape": a raw 8-bit byte in the word is what ``message_from_bytes`` hands the
        # parser as a surrogate, and the decoder turns it back into the byte.
        text, _charset, _language, _defects = _ENCODED_WORDS.decode(
            word.decode("ascii", "surrogateescape")
        )
    except Exception:  # noqa: BLE001 - one hostile word must not fail the message it came in
        return None
    return str(text)


def header_section(raw: bytes) -> bytes:
    """``raw`` up to its first blank line, closed by one: the headers, which is all an envelope or
    a Bcc list reads (a whole message parsed for them decodes every attachment).

    A message with no blank line is returned whole. Shared by the web send, ``outgoing`` and
    :func:`pyexchangeserver.smtp.submission.submit`. Not
    :func:`pyexchangeserver.content.headers.header_block`, which splits a message byte-for-byte
    into three pieces for the inbound rewriters; this one hands a parser a closed header block.
    """
    ends = [end for end in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if end >= 0]
    return raw[: min(ends)] + b"\r\n\r\n" if ends else raw


def defang_headers(raw: bytes) -> bytes:
    """``raw`` with no RFC 2047 encoded word in its header block that decodes to a line break
    (of any kind ``str.splitlines`` knows) or to another control character.

    ``=?utf-8?q?Bob=0D=0ABcc=3A_x?=`` is a legal header on the wire, but read as text it is a
    display name holding a CR and an LF: the standard library refuses to build an address from it
    (a ValueError, an HTTP 500 from a send), and a program that wrote the decoded text back into
    a header would start a header of its own. Each word whose text holds a CR, LF or NUL run is
    replaced by an equal encoded word with that run as ONE space ([MS-OXCMAIL] 2.1.3: a writer
    RFC 2047-encodes the text it is given; nothing in it may become a line break), the way
    :func:`pyexchangeserver.compose.header_safe` treats a name a client types. Nothing else
    changes, and ``raw`` itself is returned when there was nothing to change, so a message that
    is fine keeps its exact bytes (a DKIM signature over it survives).

    Never raises. A word that cannot be decoded (bad base64, a charset nothing can use, ...) is
    left as it came, which is what the message did before this function existed.

    The block is the one the parser reads (:func:`~pyexchangeserver.content.headerblocks.head_end`),
    which is the block a door has written, and it is only that: a message with a lone CR for a line
    end (the header block of a message that is CR throughout ended at no blank line this function
    looked for, and the encoded words of its body were rewritten), or with a line that is no header
    line in the block (its body begins at it), has the bytes of its body as they came.
    """
    split = head_end(raw)
    if raw.find(b"=?", 0, split) < 0:
        return raw
    block = raw[:split]
    changed = False

    def replace(match: re.Match[bytes]) -> bytes:
        nonlocal changed
        text = _decoded_word(match.group(0))
        if text is None or not (HEADER_BREAKS.search(text) or HEADER_CONTROLS.search(text)):
            return match.group(0)
        changed = True
        clean = HEADER_CONTROLS.sub("", HEADER_BREAKS.sub(" ", text))
        # "replace": a charset such as utf-7 can decode to a lone surrogate, which UTF-8 refuses.
        return b"=?utf-8?b?" + base64.b64encode(clean.encode("utf-8", "replace")) + b"?="

    defanged = _ENCODED_WORD.sub(replace, block)
    return defanged + raw[split:] if changed else raw


def straighten_headers(raw: bytes, limits: HeaderLimits | None = None) -> bytes:
    """``raw`` with **every header block of the message** written as the parser reads it, the very
    object when there is nothing to write, so that a message that is fine keeps its exact bytes (a
    DKIM signature over it survives). Never raises.

    **Item 2-28** wrote the fields of the first block that are in the obsolete syntax
    (``Bcc : x``, ``From<TAB>: x``) in the current one. RFC 5322 section 4.5 tells a receiver to
    accept ``field-name *WSP ":"`` and read the field it names; the standard library does not: its
    parser takes a line for a header line only when the colon comes straight after the name
    (``email.feedparser.headerRE``), ends the header block at the first line that is not one, and
    takes ``From : x`` for an mbox line and drops it. So the server read one header block and the
    people it sends to read another: a Bcc neither enveloped nor stripped, an identity gate that
    passed the From it read while the recipient's client showed another, a From that DMARC never
    checked.

    **Item 2-28b** does it for every block of the message and for every shape the two read
    differently (:mod:`~pyexchangeserver.content.headerblocks` has the shapes, what each reader
    reads, the rule for each and the walk of the structure). The parts of a multipart at any depth,
    an embedded message and its parts are read as the parser reads them, a part's ``Content-Type``
    after it is written, so that an attachment behind ``Content-Disposition : attachment`` is the
    attachment every client reads, and a nested multipart behind ``Content-Type : multipart/mixed``
    is counted by the parts limit. The rule is to write down what the parser reads, and not to
    refuse (the syntax is legal, or is mail a sender made; a refused send stays in a client's Outbox
    for ever, and the Sent copy has to be the wire).

    ``limits`` are the ingress limits of the caller (the doors give theirs): no block is read longer
    than ``limits.max_bytes`` allows, and no more blocks than ``limits.max_parts``, which is all
    the reader reads either; the limits refuse a message that goes beyond them. The default is the
    product's.

    Counts only are logged (INFO), once, when something was written.
    """
    written = straighten(raw, limits)
    if written.raw is raw:
        return raw
    shapes = written.shapes
    only_obsolete = set(shapes) <= {"top.obsolete_syntax"}
    if only_obsolete:
        # (a message that has the fault is not one a client writes: said once, in counts only)
        logger.info(
            "%d header field(s) in the obsolete syntax written in the current one, in a message of "
            "%d bytes",
            sum(shapes.values()),
            len(raw),
        )
    else:
        logger.info(
            "header block(s) written as the parser reads them (%s), in a message of %d bytes",
            ", ".join(f"{shape} x{count}" for shape, count in sorted(shapes.items())),
            len(raw),
        )
    return written.raw


#: The threads a message's header blocks are written on when the caller is on the event loop
#: (:func:`straighten_headers_off_the_loop`). Not workers of the default executor, which the
#: transports and the deliveries share and which the large-message readings do not need either
#: a walk that waited for one of its workers, in front of a reading
#: that waits for nothing, would be a wait the reading was built not to have.
_walkers: ThreadPoolExecutor | None = None
_walkers_made = threading.Lock()


def _walker_threads() -> ThreadPoolExecutor:
    """The pool of the threads the header blocks are written on, made when the first message needs
    it."""
    global _walkers
    with _walkers_made:
        if _walkers is None:
            _walkers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="header-blocks")
        return _walkers


async def straighten_headers_off_the_loop(raw: bytes, limits: HeaderLimits | None = None) -> bytes:
    """:func:`straighten_headers`, made on a thread of its own pool: for the doors that run on the
    event loop. A walk of a message of megabytes is a scan of it, and of a hostile one with deep
    nesting or a flood of lines a good deal more; its C-level calls are bounded (a window of the
    message at a time), so the loop goes on between them."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_walker_threads(), straighten_headers, raw, limits)


def header_shapes(raw: bytes, limits: HeaderLimits | None = None) -> dict[str, int]:
    """How many times each shape of a header block (:mod:`~pyexchangeserver.content.headerblocks`)
    is in ``raw``, by ``top.<shape>`` (the header block of the message itself) and
    ``nested.<shape>`` (any other): ``{}`` for a message that :func:`straighten_headers` returns as
    it is. What the count-only probe of a stored mailbox asks (``admin/header_shapes.py``)."""
    return dict(straighten(raw, limits).shapes)


def _addresses(message: EmailMessage, header: str) -> list[ParsedAddress]:
    try:
        values = [str(v) for v in message.get_all(header, [])]
    except (ValueError, IndexError):
        # Not a line break out of an encoded word (:func:`defang_headers` has dealt with those):
        # an address the standard library will not build (a ValueError), or an encoded word with no
        # text in it (``=?utf-8?q??=``), which its header parser meets with an IndexError. A header
        # that cannot be read names nobody.
        return []
    return [ParsedAddress(name=name, address=addr) for name, addr in getaddresses(values) if addr]


#: The most characters of preview kept with a message (the EAS ``airsyncbase:Preview`` maximum).
_PREVIEW_CHARS = 255


def _preview(text: str, limit: int = _PREVIEW_CHARS) -> str:
    """The first ``limit`` characters of ``text`` with each run of white space as one space and none
    at either end: ``_WS.sub(" ", text).strip()[:limit]``, read from the start of the text alone.

    Collapsing the white space of a text of megabytes to keep 255 characters of it builds a piece
    for each of its words (a text of short words and line ends was 13 x its size at that moment).
    The collapsed start of a text is the start of its collapsed text
    (a run of white space is one space whether the cut is inside it or after it), and the text
    strips at most one space off either end (its runs are single spaces): so once the collapsed
    start holds a character more than the preview, after a space that is stripped, that is the
    preview, whatever follows. Otherwise the start is made longer; the whole text is collapsed
    only when the whole text is what is left."""
    window = max(4 * limit, 64)
    while limit > 0 and window < len(text):
        head = _WS.sub(" ", text[:window])
        lead = 1 if head[:1] == " " else 0
        if len(head) > lead + limit:
            return head[lead : lead + limit]
        window *= 4
    return _WS.sub(" ", text).strip()[:limit]


#: CJK/Thai declared-charset -> ordered decode-candidate chain. A mislabel names
#: a strict *subset* codec (the mainstream label) while the bytes use the
#: superset's extension range, so the subset raises ``UnicodeDecodeError`` and the
#: message would fall to latin-1 mojibake. The rescue codec is tried SECOND for
#: every family except Thai: declared-first is monotonic (every payload that
#: decodes today decodes to the identical string, because a superset-first
#: substitution would silently regress correctly-labeled mail on the sequences the
#: two codecs disagree on — e.g. big5 ETEN kana -> big5hkscs circled digits).
#: Thai inverts the order (cp874 first) because ``tis_620`` does NOT raise on its
#: undefined 0x80-0x9F bytes — it silently decodes them to C1 controls — so the
#: mislabel there is a wrong decode, not an exception; ``tis_620`` stays second so
#: the 25 C1 bytes cp874 leaves undefined degrade to exactly today's output.
_CHARSET_CANDIDATES: dict[str, tuple[str, ...]] = {
    "gb2312": ("gb2312", "gb18030"),
    "csgb2312": ("gb2312", "gb18030"),
    "gbk": ("gbk", "gb18030"),
    "cp936": ("gbk", "gb18030"),
    "shift_jis": ("shift_jis", "cp932"),
    "shift-jis": ("shift_jis", "cp932"),
    "sjis": ("shift_jis", "cp932"),
    "csshiftjis": ("shift_jis", "cp932"),
    "ks_c_5601-1987": ("euc_kr", "cp949"),
    "ks_c_5601_1987": ("euc_kr", "cp949"),
    "ksc5601": ("euc_kr", "cp949"),
    "euc-kr": ("euc_kr", "cp949"),
    "euc_kr": ("euc_kr", "cp949"),
    "cseuckr": ("euc_kr", "cp949"),
    "big5": ("big5", "big5hkscs"),
    "csbig5": ("big5", "big5hkscs"),
    "windows-874": ("cp874", "tis_620"),
    "tis-620": ("cp874", "tis_620"),
    "tis620": ("cp874", "tis_620"),
}


#: A UTF-8 text of at least twice this many bytes, with something beyond ASCII in it, is decoded a
#: piece of this size at a time (:func:`_decoded`). (Small enough that a text of a megabyte or two
#: is read at about twice its size, as a text of more is.)
_DECODE_PIECE_BYTES = 1 << 18
_NON_ASCII = re.compile(rb"[^\x00-\x7f]")


#: Codecs of the standard library that are not a mail charset and cost time with the square of the
#: input (``punycode``: a pure-Python decoder). A text part or a header block naming one reads as a
#: charset that is not known.
_REFUSED_CODECS = frozenset({"punycode"})


def _refused_codec(charset: str | None) -> bool:
    """Whether ``charset`` names a codec that is refused as a mail charset (never raises)."""
    if not charset:
        return False
    try:
        return codecs.lookup(charset).name in _REFUSED_CODECS
    except UNUSABLE_CHARSET:
        return False


def _decoded_pieces(payload: bytes | memoryview, charset: str, errors: str) -> list[str]:
    """``str(payload, charset, errors)`` (``payload.decode(charset, errors)``) as the pieces it is
    made of, joined by the caller: one for a text that is decoded whole, many for a large UTF-8 text
    beyond ASCII, which is decoded a piece at a time.

    The standard library decodes UTF-8 into a text of the width of the first non-ASCII character
    it meets, with room for as many characters as the text has bytes: a text of CJK or Cyrillic
    letters costs the bytes, a buffer of two bytes for each of them, and the text that is cut to
    its length, three times the bytes at the peak. The pieces of an
    incremental decoder are the text a piece at a time, and the text is joined from them: twice the
    text, whatever the letters are. The text is the same one (a decoder gives the same characters
    wherever its input is cut, and the same refusal for what is not UTF-8, which the caller
    meets as ever: a ``UnicodeDecodeError``). The caller that owns the bytes can let go of them
    before it joins the pieces (:func:`_decode_text`: the bytes of a quoted-printable text are
    about the size of its text)."""
    if _refused_codec(charset):
        raise LookupError(f"unknown encoding: {charset}")
    if (
        len(payload) >= 2 * _DECODE_PIECE_BYTES
        and codecs.lookup(charset).name == "utf-8"
        and _NON_ASCII.search(payload) is not None
    ):
        decoder = codecs.getincrementaldecoder("utf-8")(errors)
        pieces = [
            decoder.decode(payload[at : at + _DECODE_PIECE_BYTES])
            for at in range(0, len(payload), _DECODE_PIECE_BYTES)
        ]
        pieces.append(decoder.decode(b"", True))
        return pieces
    return [str(payload, charset, errors)]


def _decoded(payload: bytes | memoryview, charset: str, errors: str) -> str:
    """``str(payload, charset, errors)``, made a piece at a time for a large UTF-8 text beyond ASCII
    (:func:`_decoded_pieces`)."""
    return "".join(_decoded_pieces(payload, charset, errors))


def _body_bytes(part: MIMEPart) -> bytes | memoryview | None:
    """The bytes ``part.get_payload(decode=True)`` gives, or, for a leaf of the lean tree that keeps
    runs of text lines (:class:`~pyexchangeserver.content.headerguard.DecodedMessage`), a view of
    the message the tree was parsed from where those bytes are its own: a text part of megabytes
    is not copied to be decoded. None where there is no payload."""
    found = getattr(part, "text_payload", None)
    if found is not None:
        bytes_of_the_text = found()
        if bytes_of_the_text is not None:
            return bytes_of_the_text
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else None


def _decode_text(part: MIMEPart) -> str:
    """Decode a text part robustly (declared/rescue chain -> utf-8 -> latin-1).

    ``get_content()`` raises ``LookupError`` on an unknown/mislabeled charset,
    which would drop a message whose authoritative raw MIME we already keep; this
    never raises. A charset name that cannot be used is one that is not known
    (:data:`~pyexchangeserver.content.headerguard.UNUSABLE_CHARSET`: a name with a NUL in it is
    refused by ``codecs.lookup`` with a ``ValueError``). A declared CJK/Thai label expands to its
    :data:`_CHARSET_CANDIDATES`
    chain (declared codec first, superset rescue second) so mainstream mail
    mislabeled with the subset name decodes instead of falling to latin-1 mojibake;
    every other label passes through unchanged. (Full InternetCPID name->codepage
    normalization is a backlog item.)
    """
    payload = _body_bytes(part)
    if payload is None:
        return ""
    declared = part.get_content_charset()
    declared = declared.lower() if declared else declared
    candidates = _CHARSET_CANDIDATES.get(declared, (declared,)) if declared else ()
    pieces = _text_pieces(payload, candidates)
    # (the bytes of a quoted-printable text are 0.9 x its text, made for this decode: they go
    # before the pieces are joined, so that the bytes, the pieces and the text are not all alive)
    del payload
    return "".join(pieces)


def part_text(part: MIMEPart) -> str:
    """The text of a ``text/*`` part, as ``get_content()`` reads it, and as :func:`_decode_text`
    reads it when ``get_content()`` cannot: a charset no codec has (``LookupError``; a NUL in the
    name is a ``ValueError``, :data:`~pyexchangeserver.content.headerguard.UNUSABLE_CHARSET`).

    The one reading for every caller of ``get_content()``: the web's Send of a stored
    draft with an HTML part of ``charset="decoy.txt"`` answered an HTTP 500, as the iMIP
    classifier's read of a calendar part had had to guard against for itself."""
    if _refused_codec(part.get_content_charset()):
        return _decode_text(part)
    try:
        content = part.get_content()
    except UNUSABLE_CHARSET:
        return _decode_text(part)
    return content if isinstance(content, str) else bytes(content).decode("utf-8", "replace")


def _text_pieces(payload: bytes | memoryview, candidates: tuple[str | None, ...]) -> list[str]:
    """The pieces of the first of ``candidates`` (then ``utf-8``) that decodes ``payload``, else of
    the Latin-1 decode that replaces what it cannot (:func:`_decode_text`)."""
    for charset in (*candidates, "utf-8"):
        if not charset:
            continue
        try:
            return _decoded_pieces(payload, charset, "strict")
        except UNUSABLE_CHARSET:
            continue
    return _decoded_pieces(payload, "latin-1", "replace")


# --------------------------------------------------------------------------- #
# The MIME tree walk: bodies and attachments ([MS-OXCMAIL] 2.1.3.3 / 2.1.3.4)
# --------------------------------------------------------------------------- #

#: Containers nest this deep at most; anything below is not looked at.
_MAX_DEPTH = 64

#: ``_body_inner`` finds where a tag STARTS with a regex and where it ENDS with ``str.find`` (the
#: next ``>``) or, for a ``<head``, with ``_HEAD_CLOSE``. The one-regex forms (``<body\b[^>]*>``,
#: ``<head\b.*?</head\s*>``) scan on to the end of the text from every ``<body`` / ``<head`` whose
#: end is missing: the cost grows with the square of the part's size, with the GIL held. Group 1 of
#: ``_DOCUMENT_FRAME`` is set for ``<head``; every other frame tag ends at the next ``>``.
_BODY_OPEN = re.compile(r"<body\b", re.IGNORECASE)
_BODY_CLOSE = re.compile(r"</body\s*>", re.IGNORECASE)
_HEAD_CLOSE = re.compile(r"</head\s*>", re.IGNORECASE)
_DOCUMENT_FRAME = re.compile(r"<(?:!doctype|/?html\b|(head\b)|meta\b)", re.IGNORECASE)


@dataclass(slots=True)
class _Content:
    """What one MIME entity contributes to the message: its body text chunks (in document order),
    HTML chunks and attachment leaves."""

    plain: list[str] = field(default_factory=list)
    html: list[str] = field(default_factory=list)
    attachments: list[ParsedAttachment] = field(default_factory=list)

    def extend(self, other: _Content) -> None:
        self.plain.extend(other.plain)
        self.html.extend(other.html)
        self.attachments.extend(other.attachments)


def _join_plain(chunks: list[str]) -> str | None:
    """The text chunks of a body as one text: each on its own line, in order.

    The text is made in one allocation (``"".join``): a chunk is a text of megabytes, and the
    ``text += separator + chunk`` this replaces copied it twice (``separator + chunk``, then the
    text so far with that). Whether a line break is wanted before a
    chunk is asked of the text so far, which ends as its last piece does, or is empty."""
    if not chunks:
        return None
    if len(chunks) == 1:
        return chunks[0]
    pieces = [chunks[0]]
    empty = not chunks[0]
    ends_with_break = chunks[0].endswith("\n")
    for chunk in chunks[1:]:
        separator = "" if ends_with_break or empty else "\n"
        pieces += (separator, chunk)
        if chunk:
            ends_with_break = chunk.endswith("\n")
        elif separator:
            ends_with_break = True
        empty = empty and not separator and not chunk
    return "".join(pieces)


def _last_body_close(text: str, start: int = 0) -> re.Match[str] | None:
    """The last ``</body>`` at or after ``start`` (found in one pass, with no list of them all)."""
    last = deque(_BODY_CLOSE.finditer(text, start), maxlen=1)
    return last[0] if last else None


def _without_document_frame(document: str) -> str:
    """``document`` less its ``<!doctype>``, ``<html>``, ``</html>``, ``<head>...</head>`` and
    ``<meta>`` tags.

    One pass over the text: each tag's start is searched for from the end of the one before, its
    end is looked for once, and the scan goes on after it. A tag with no ``>`` after it ends the
    scan (no later tag has one). A ``<head`` with no ``</head>`` after it is left in, and so is
    every later ``<head``; the other tags after it are still cut."""
    pieces: list[str] = []
    copied = scanned = 0  # document[:copied] is in pieces or cut; document[:scanned] was read
    head_unclosed = False
    while (tag := _DOCUMENT_FRAME.search(document, scanned)) is not None:
        scanned = tag.end()
        if tag.lastindex:  # a <head: cut through the first </head>
            close = None if head_unclosed else _HEAD_CLOSE.search(document, scanned)
            if close is None:
                head_unclosed = True
                continue
            end = close.end()
        else:  # cut through the next >
            gt = document.find(">", scanned)
            if gt < 0:
                break
            end = gt + 1
        pieces.append(document[copied : tag.start()])
        copied = scanned = end
    pieces.append(document[copied:])
    return "".join(pieces)


def _body_inner(document: str) -> str:
    """What an HTML document puts between ``<body>`` and ``</body>`` (the whole text if it has
    no body tags, less any document frame)."""
    tag = _BODY_OPEN.search(document)
    # (no ``>`` after the first ``<body`` means none after a later one: there is no body tag)
    gt = document.find(">", tag.end()) if tag is not None else -1
    if gt < 0:
        return _without_document_frame(document)
    last = _last_body_close(document, gt + 1)
    return document[gt + 1 : last.start() if last is not None else len(document)]


def _join_html(chunks: list[str]) -> str | None:
    """The HTML chunks of a body as one document.

    A mail client that puts attachments in the middle of a message (Apple Mail's
    ``mixed(html, image, html)``) splits the HTML around them. The first chunk's document is kept
    and the others' bodies go in at the end of its ``<body>``."""
    if not chunks:
        return None
    first = chunks[0]
    if len(chunks) == 1:
        return first
    rest = "".join(_body_inner(chunk) for chunk in chunks[1:])
    last = _last_body_close(first)
    if last is not None:
        return first[: last.start()] + rest + first[last.start() :]
    return first + rest


def _content_id(part: EmailMessage) -> str | None:
    value = part["content-id"]
    return (str(value).strip().strip("<>") or None) if value else None


def _attachment_name(part: EmailMessage, data: bytes) -> str:
    """The file name an attachment is listed under: its own, or for a forwarded message the
    forwarded subject (``Subject.eml``), else ``attachment``."""
    declared = part.get_filename()
    if declared:
        return declared
    if part.get_content_type() == "message/rfc822":
        sub_payload = part.get_payload()
        sub = sub_payload[0] if isinstance(sub_payload, list) and sub_payload else None
        subject = str(sub["subject"] or "").strip() if isinstance(sub, EmailMessage) else ""
        subject = " ".join(re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", subject).split())
        return f"{subject}.eml" if subject else "attachment.eml"
    return "attachment"


def _attachment(part: EmailMessage) -> ParsedAttachment:
    # decode=True returns the raw decoded bytes for any content type and never
    # raises on an unknown charset (unlike get_content()). On the tree of ``parse_message`` these
    # are the bytes the parser decoded the part into as it finished it (``DecodedMessage``): the
    # same call, no second decode.
    raw_payload = part.get_payload(decode=True)
    if isinstance(raw_payload, bytes):
        data = raw_payload
    elif part.get_content_maintype() == "message":
        # message/rfc822 (and message/* generally) parts hold a nested Message
        # object, not bytes, so decode=True returns None (RFC 2046 §5.2.1);
        # re-serialize the sub-message so a forwarded .eml keeps its bytes.
        sub_payload = part.get_payload()
        sub = sub_payload[0] if isinstance(sub_payload, list) and sub_payload else None
        try:
            data = sub.as_bytes() if isinstance(sub, EmailMessage) else b""
        except RecursionError:
            # messages nested deeper than the generator goes (a hostile chain of embedded
            # messages): the attachment is listed, its bytes are not
            data = b""
    else:
        data = b""
    return ParsedAttachment(
        name=_attachment_name(part, data),
        content_type=part.get_content_type(),
        content_id=_content_id(part),
        # Whether the body shows it is settled once the whole body is known (see _mark_inline);
        # a part that merely says "inline" is a candidate.
        is_inline=part.get_content_disposition() == "inline",
        content=data,
    )


def _all_as_attachments(part: EmailMessage, depth: int) -> list[ParsedAttachment]:
    """Every leaf under ``part`` as an attachment, whatever its type (the resources of a
    ``multipart/related``: its non-root children are never body text)."""
    if depth > _MAX_DEPTH:
        return []
    if _is_container(part):
        found: list[ParsedAttachment] = []
        for child in part.iter_parts():
            if isinstance(child, EmailMessage):
                found.extend(_all_as_attachments(child, depth + 1))
        return found
    return [_attachment(part)]


def _is_container(part: EmailMessage) -> bool:
    """Whether ``part`` is a ``multipart/*`` whose children are parts to walk (the stdlib also calls
    a ``message/rfc822`` "multipart" because it holds one message; that one is an attachment)."""
    return part.get_content_maintype() == "multipart" and part.is_multipart()


def _is_body_text(part: EmailMessage) -> bool:
    """A ``text/plain`` or ``text/html`` entity that is part of the message text -- not a file the
    sender attached (a ``Content-Disposition: attachment``, or any named part)."""
    return (
        part.get_content_type() in ("text/plain", "text/html")
        and part.get_content_disposition() != "attachment"
        and not part.get_filename()
    )


def _walk(part: EmailMessage, depth: int = 0, *, alternative: bool = False) -> _Content:
    """The body text and attachments of one MIME entity, recursively.

    Every non-multipart leaf is either body text or an attachment: ``text/plain``/``text/html``
    that is not an attached file is body text; a leaf nobody displays as the body (a
    ``text/calendar`` or AMP rendering inside ``multipart/alternative``) is ignored; everything
    else is an attachment, wherever in the tree it sits ([MS-OXCMAIL] 2.1.3.4: any leaf is an
    attachment).
    """
    found = _Content()
    if depth > _MAX_DEPTH:
        return found
    if not _is_container(part):
        maintype = part.get_content_maintype()
        if maintype == "multipart" or _is_body_text(part):
            # (a multipart that does not parse as one -- no boundary -- is read as text)
            text = _decode_text(part)
            (found.html if part.get_content_subtype() == "html" else found.plain).append(text)
            # A body text of the lean tree is read once, and its text is in ``found`` now: it lets
            # go of its own, so that the texts of a message of many parts are not held twice while
            # they are joined (480 parts of 17 KiB were 2.9 x the message). Nothing reads a body
            # text again: the visit of the tree asks for the calendar
            # parts, and those are no body text; and ``_top_entity`` asks for the bytes of a message
            # that is one leaf only if its type or its name says TNEF, which a body text's does not
            # (a multipart with no boundary read as text can: it keeps its text).
            release = getattr(part, "release_text", None)
            if release is not None and _is_body_text(part):
                release()
        elif (
            alternative
            and maintype == "text"
            and part.get_content_disposition() != "attachment"
            and not part.get_filename()
            and not part["content-id"]
        ):
            return found  # another rendering of the same text
        else:
            found.attachments.append(_attachment(part))
        return found

    children = [c for c in part.iter_parts() if isinstance(c, EmailMessage)]
    subtype = part.get_content_subtype()
    if subtype == "alternative":
        # Different renderings of one content: the text and HTML come from the first alternative
        # that has each; the attachments of every alternative count, once.
        seen: set[tuple[str, str, str | None, bytes]] = set()
        have_plain = have_html = False
        for child in children:
            sub = _walk(child, depth + 1, alternative=True)
            if sub.plain and not have_plain:
                found.plain, have_plain = sub.plain, True
            if sub.html and not have_html:
                found.html, have_html = sub.html, True
            for att in sub.attachments:
                key = (att.name, att.content_type, att.content_id, att.content)
                if key not in seen:
                    seen.add(key)
                    found.attachments.append(att)
        return found
    if subtype == "related":
        # A root document plus the resources it uses: the root is named by ``start`` or comes first.
        start = part.get_param("start")
        root_index = 0
        if isinstance(start, str) and start:
            wanted = start.strip().strip("<>")
            root_index = next(
                (i for i, child in enumerate(children) if _content_id(child) == wanted), 0
            )
        for index, child in enumerate(children):
            if index == root_index:
                found.extend(_walk(child, depth + 1, alternative=alternative))
            else:
                found.attachments.extend(_all_as_attachments(child, depth + 1))
        return found
    # mixed / signed / report / digest / parallel / encrypted / unknown: every child in order
    for child in children:
        found.extend(_walk(child, depth + 1, alternative=alternative))
    return found


def _mark_inline(attachments: list[ParsedAttachment], html: str | None) -> None:
    """Settle which attachments are embedded in the body (``IsInline``).

    An attachment is inline when the body can show it in place: it has a Content-ID and is either
    marked ``Content-Disposition: inline`` or referenced by the HTML as ``cid:``. A file that
    merely says "inline" with no Content-ID (Apple Mail's PDFs and photos) cannot be referenced
    from the body, so it is listed as an ordinary attachment.
    """
    lowered = (html or "").lower()
    for att in attachments:
        if att.content_id is None:
            att.is_inline = False
        elif not att.is_inline:
            wanted = att.content_id.lower()
            # (some mailers percent-encode the "@" of a Content-ID in the cid: URL)
            att.is_inline = f"cid:{wanted}" in lowered or f"cid:{quote(wanted, safe='')}" in lowered


def _header_block(raw: bytes) -> bytes:
    """The header block of ``raw`` as the parser reads it, less the line end of its last line (all
    of ``raw`` when the block does not end): the block :func:`_readable_headers` decodes."""
    end = head_end(raw)
    if raw.endswith(b"\r\n", 0, end):
        end -= 2
    elif raw[end - 1 : end] in (b"\r", b"\n"):
        end -= 1
    return raw[:end]


def _readable_headers(raw: bytes, charset: str | None) -> EmailMessage | None:
    """The message's headers re-read as text, when the header block holds raw 8-bit bytes.

    A header carrying 8-bit bytes with no RFC 2047 encoding (a legacy GB2312 / Shift-JIS mailer, or
    RFC 6532 UTF-8) is read by the stdlib as replacement characters. The block is decoded as
    UTF-8 when it is valid UTF-8 (a legacy-charset string almost never is), else as the message's
    own text charset, then GB18030 and finally Windows-1252 (which takes every byte), and parsed
    again as text. ``None`` when the block is plain ASCII.
    """
    block = _header_block(raw)
    if block.isascii():
        return None
    declared = charset.lower() if charset else None
    candidates = _CHARSET_CANDIDATES.get(declared, (declared,)) if declared else ()
    for name in ("utf-8", *candidates, "gb18030", "cp1252"):
        if not name or _refused_codec(name):
            continue
        try:
            text = block.decode(name)
        except UNUSABLE_CHARSET:
            continue
        reread = parse_header_text(text + "\r\n\r\n")
        assert isinstance(reread, EmailMessage)
        return reread
    return None


def _text_charset(message: EmailMessage) -> str | None:
    """The charset the message's first text entity declares."""
    for part in message.walk():
        if part.get_content_maintype() == "text":
            charset = part.get_content_charset()
            if charset:
                return charset
    return None


@dataclass(frozen=True, slots=True)
class BodyFacts:
    """What a reading learned from a message's BODY and its top-level ``Content-*`` fields, which
    every copy of the message that differs from it only in its other header fields shares: the
    charset of its first text part, the ``Content-*`` fields as the parser
    stored them, how long the body is (from where the parser's body begins, :func:`body_offset`)
    and its SHA-256. A message whose header block holds a line the parser pushes back into the
    body has no body to compare: ``body_length`` is -1, and no copy is read from the reading
    (:func:`reproject`). (The TNEF entity a message is, if it is one, is in the reading itself:
    :attr:`TreeReading.top`.)"""

    charset: str | None
    content_fields: tuple[tuple[str, str], ...]
    body_length: int
    body_digest: bytes


@dataclass(slots=True)
class TreeReading:
    """What :func:`read_tree` made of a message: the reading, what is shared by its copies (None
    when it was not asked for), and what the caller's ``visit`` made of the tree before it was let
    go."""

    parsed: ParsedMessage
    facts: BodyFacts | None
    visited: Any = None
    #: The message as the parser was given it, its runs of base64 lines tokens, and the runs: when
    #: the read was asked to keep them (``keep``), and the message had some.
    skeleton: Skeleton | None = None
    #: The header words of the message had to be defanged (:func:`defang_headers` changed its
    #: header block), so the tree ``parsed`` was made from is of other bytes than the message's.
    #: ``parsed`` is what :func:`parse_message` makes of the message, as it always was; what
    #: ``visit`` made is of the tree of the bytes as received (their calendar parts, whether they
    #: are automatic mail: what the earlier code asked of them). No facts
    #: were made and no skeleton was kept. The TNEF entity is not
    #: among the answers about the bytes as received: see :attr:`top`.
    defanged: bool = False
    #: The message as one TNEF attachment, when the message IS one TNEF entity
    #: (:func:`_top_entity`): the entity that ``parsed`` does not list among its attachments (it is
    #: the message, not an attachment of it) and that the unwrapping of a received note stands in
    #: for it (:func:`~pyexchangeserver.content.tnef.unwrap_note_tnef`). Made from the tree
    #: ``parsed`` is made from, defanged or not, by the one predicate (:func:`is_tnef_entity`): a
    #: message ``parsed`` leaves no attachment for because it is a TNEF is a message this has the
    #: TNEF of.
    top: ParsedAttachment | None = None


def _content_fields(message: Any) -> tuple[tuple[str, str], ...]:
    """The ``Content-*`` fields of a header block, as the parser stored them (the entity's type,
    encoding, disposition and ids: everything of the top level the body is read with)."""
    return tuple(
        (name, str(value))
        for name, value in message.raw_items()
        if name.lower().startswith("content-")
    )


def _body_digest(raw: bytes, start: int) -> bytes:
    return hashlib.sha256(memoryview(raw)[start:]).digest()


def _top_entity(message: EmailMessage) -> ParsedAttachment | None:
    """The whole ``message`` as one attachment, when it IS one TNEF entity: it is no container of
    parts (a multipart, or a message holding a message) and its content type and file name pass
    :func:`is_tnef_entity`. Else None.

    Asked of the tree that :func:`parse_message` is made from, once, and it is what decides both
    things that hang on the answer: that ``parsed`` lists no attachment for the message (the
    message is the TNEF, it is not an attachment of itself) and that the unwrapping of a received
    note has this entity to stand in for it. They were two questions once, of two sets
    of bytes (the drop, of this tree; ``top_level_tnef``, of the bytes as received behind a
    prefilter and without any entity of a ``text/*`` type), and a message the first took out and
    the second did not find was lost. The payload of an entity is its decoded body (nothing, for
    the rare entity that has none: it is then offered to the unwrapping like any other, which
    refuses what is not a TNEF)."""
    if message.is_multipart():
        return None
    name = message.get_filename() or "attachment"
    content_type = message.get_content_type()
    if not is_tnef_entity(content_type, name):
        return None
    payload = message.get_payload(decode=True)
    content = payload if isinstance(payload, bytes) else b""
    return ParsedAttachment(name, content_type, None, False, content)


def _fill_header_fields(result: ParsedMessage, message: Any, headers: Any) -> None:
    """The header fields of ``result``: from ``headers`` the ones the legacy-charset reading can
    change (``_readable_headers``), from ``message`` the others. The one place they are read, for
    the reading of a message and for the reading of a copy of it."""
    result.subject = str(headers["subject"] or "")
    from_list = _addresses(headers, "from")
    result.sender = from_list[0] if from_list else None
    sender_list = _addresses(headers, "sender")
    result.actual_sender = sender_list[0] if sender_list else None
    result.to = _addresses(headers, "to")
    result.cc = _addresses(headers, "cc")
    result.bcc = _addresses(headers, "bcc")
    result.reply_to = _addresses(headers, "reply-to")
    result.internet_message_id = message_id(str(message["message-id"] or ""))
    result.references = str(message["references"]) if message["references"] else None
    result.in_reply_to = str(message["in-reply-to"]) if message["in-reply-to"] else None
    result.date_sent = None
    if message["date"]:
        try:
            parsed_date = parsedate_to_datetime(str(message["date"]))
        except (TypeError, ValueError):
            parsed_date = None
        # RFC 5322 "-0000" (and any naive result) means unknown offset -> treat as
        # UTC; the store rejects naive datetimes, so this must never stay naive.
        if parsed_date is not None and parsed_date.tzinfo is None:
            parsed_date = parsed_date.replace(tzinfo=UTC)
        result.date_sent = parsed_date


def read_tree(
    raw: bytes,
    *,
    limits: HeaderLimits | None = None,
    visit: Callable[[EmailMessage], Any] | None = None,
    facts: bool = False,
    keep: bool = False,
) -> TreeReading:
    """Read ``raw`` once: the :class:`ParsedMessage` :func:`parse_message` makes of it and, when
    asked, what its copies share (``facts``) and what ``visit`` makes of the tree while it is alive
    (the iMIP walk of the calendar parts, which :mod:`~pyexchangeserver.content.reading` asks for).

    With ``limits`` the read is also the ingress check of ``limits.check(raw)``, made on the way
    (:func:`~pyexchangeserver.content.headerguard.parse_checked`), and raises what it raises. A
    message whose header words had to be defanged is checked as it was received, its own bytes,
    and read as it is now.

    With ``keep`` the runs of base64 lines the parse took out of the stream are kept, with the
    message as the parser was given it (:class:`~pyexchangeserver.content.headerguard.Skeleton`):
    what a caller that writes another message of this one parses instead of it.

    **A message whose header words had to be defanged** (:attr:`TreeReading.defanged`, noted here,
    once, for every caller) has a tree of other bytes than its own: a header word that decodes to a
    line break, NUL or another control character reads as a space in it. ``parsed`` is still what
    :func:`parse_message` always made of such a message, but what ``visit`` is asked of is the tree
    of ``raw`` itself, read again after the first is let go of (what the earlier code
    asked of the bytes as received: the calendar parts, whether the message is automatic mail),
    and no facts are made and no skeleton is kept: a copy of the message is read in full, and
    whoever would write another message of the skeleton writes it from ``raw``, which keeps the
    words as they came. The TNEF entity of such a message
    (:attr:`TreeReading.top`) is NOT one of the answers about the bytes as received: it is the
    tree ``parsed`` is made from that says whether the message is a TNEF, because that tree is
    what leaves it no attachment (:func:`is_tnef_entity`).
    """
    clean = defang_headers(raw)
    defanged = clean is not raw
    if defanged:
        keep = facts = False
    if limits is None:
        message = parse_bytes(clean, DEFAULT_POLICY, factory=DecodedMessage, keep=keep)
    elif not defanged:
        message = parse_checked(clean, limits, factory=DecodedMessage, keep=keep)
    else:
        limits.check(raw)
        message = parse_bytes(clean, DEFAULT_POLICY, factory=DecodedMessage, keep=keep)
    assert isinstance(message, EmailMessage)
    read = _read_message(
        message,
        clean,
        len(raw),
        visit=None if defanged else visit,
        facts=facts,
        keep=keep,
        defanged=defanged,
    )
    if defanged and visit is not None:
        # (the tree of the defanged words is let go of before the received bytes are read)
        del message
        read.visited = visit(parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage))
    return read


def read_skeleton(
    written: bytes,
    runs: Any,
    wire: bytes,
    *,
    visit: Callable[[EmailMessage], Any] | None = None,
    facts: bool = False,
) -> TreeReading | None:
    """The reading of ``wire``, a message written from a skeleton: read from ``written``, the
    skeleton as it was written (its attachments tokens, small), with the bytes of every token from
    ``runs`` (kept), and not from ``wire`` itself. What it makes is what :func:`read_tree` of
    ``wire`` makes. None when ``wire`` has header words that had to be defanged (its reading is
    then made of the defanged bytes, which these are not)."""
    if defang_headers(wire) is not wire:
        return None
    message = parse_skeleton(written, DEFAULT_POLICY, factory=DecodedMessage, replay=runs)[0]
    assert isinstance(message, EmailMessage)
    return _read_message(message, wire, len(wire), visit=visit, facts=facts, keep=False)


def _read_message(
    message: EmailMessage,
    clean: bytes,
    size: int,
    *,
    visit: Callable[[EmailMessage], Any] | None,
    facts: bool,
    keep: bool,
    defanged: bool = False,
) -> TreeReading:
    """The reading of the tree ``message`` that was parsed from ``clean`` (``size`` its bytes)."""
    charset = _text_charset(message)
    # The headers as text: the message itself, or -- when the header block has raw 8-bit bytes --
    # a second reading of it that decodes them.
    headers = _readable_headers(clean, charset) or message

    result = ParsedMessage(size=size)
    _fill_header_fields(result, message, headers)

    # A single-part message's own text/* content (a bare text/calendar invite, say) is the
    # message, not an attachment of it, exactly like another rendering inside an alternative.
    content = _walk(message, alternative=not message.is_multipart())
    result.set_body(_join_plain(content.plain), _join_html(content.html))
    _mark_inline(content.attachments, result.body_html)
    result.attachments = content.attachments
    # A message that IS one TNEF entity is not an attachment of itself: delivery stands the entity
    # in for it (the unwrapping of a received note, :attr:`TreeReading.top`). Whether it is one is
    # asked once, of this tree, and what is dropped and what is stood in are the answer to it.
    top = _top_entity(message)
    if top is not None:
        result.attachments = []
    shared = None
    if facts:
        start = body_offset(clean)
        shared = BodyFacts(
            charset=charset,
            content_fields=_content_fields(message),
            # (no body to compare where the parser's body is not what follows the blank line:
            # no copy of the message is read from this reading)
            body_length=-1 if start is None else len(clean) - start,
            body_digest=b"" if start is None else _body_digest(clean, start),
        )
    runs = getattr(message, "_runs", None)
    skeleton = runs.skeleton() if keep and runs is not None else None
    return TreeReading(
        result, shared, visit(message) if visit is not None else None, skeleton, defanged, top
    )


def parse_message(raw: bytes) -> ParsedMessage:
    """Parse raw RFC 5322 bytes into a :class:`ParsedMessage`.

    Never raises on a header: an encoded word that decodes to a line break (a spammer's trick, or
    a client's mistake) reads as a space (:func:`defang_headers`), so no name, subject or address
    of the result holds a CR, LF or NUL from the headers.

    The tree it reads is lean (:class:`~pyexchangeserver.content.headerguard.DecodedMessage`):
    each base64 part is decoded the moment the parser has finished it and its text is dropped, so
    the reading costs the decoded attachments and the one part in flight (1.1 x the message for a
    phone's photos), not the tree as well. The tree is a local of this function: it is not
    returned, and is freed when the function returns. It is never written out, but for a
    ``message/rfc822`` attachment, which :func:`_attachment` writes out whole and whose parts keep
    their text for it.
    """
    return read_tree(raw).parsed


def reproject(
    facts: BodyFacts, template: ParsedMessage, raw: bytes
) -> tuple[ParsedMessage, Any] | None:
    """The :class:`ParsedMessage` of ``raw``, a copy of the message ``template`` is the reading of
    (``facts`` is what the reading shared), or None when ``raw`` is not provably that message with
    another header block: its body (as the parser reads it) is not the same bytes, a ``Content-*``
    field is not the same, or a header word of it has to be defanged. The second value is the
    header block of ``raw`` read alone, for the caller's own questions about it.

    The header fields (subject, originator, recipients, ids, date) are read from ``raw``'s own
    header block, as :func:`read_tree` reads them from the tree of a message; everything that
    comes of the body is the reading's. What a reading of the whole of ``raw`` would make is this,
    field for field (``tests/sending/test_one_reading.py`` pins it over a corpus and every
    header edit a send makes).

    None too where the header block of ``raw``, or of the message the reading is of, holds a line
    the parser pushes back into the body (see :func:`body_offset`): its body is then not what
    follows the blank line, and a comparison of the bytes after it says nothing about the body the
    parser reads."""
    if facts.body_length < 0 or defang_headers(raw) is not raw:
        return None
    start = body_offset(raw)
    if start is None or len(raw) - start != facts.body_length:
        return None
    head = parse_headers(raw, DEFAULT_POLICY)
    if _content_fields(head) != facts.content_fields:
        return None
    if _body_digest(raw, start) != facts.body_digest:
        return None
    result = replace(template, size=len(raw), attachments=list(template.attachments))
    _fill_header_fields(result, head, _readable_headers(raw, facts.charset) or head)
    return result, head


def parse_header_block(raw: bytes) -> ParsedMessage:
    """What :func:`parse_message` reads from the headers of ``raw`` (the subject, From, Sender, To,
    Cc, Bcc, Reply-To, dates and ids), reading the whole message only when it has to.

    A message of megabytes parsed for its recipients decodes every attachment, so the header block
    is read alone -- but not always as the whole message reads it. A block with raw 8-bit bytes
    that are not valid UTF-8 (a legacy Shift-JIS or GB2312 mailer) is decoded with the charset of
    the message's first text entity (:func:`_readable_headers`), and in a multipart message that
    entity is in the body, outside the block. Read alone, the same bytes come out as GB18030 or
    Windows-1252, and the addresses can differ: Shift-JIS 表 is the bytes 95 5C, and as
    Windows-1252 its second byte is a backslash that escapes the quote ending the name, so three
    recipients become one piece of junk. These addresses make the envelope, the Bcc rows of a Sent
    copy and the decision whether a message has a From.

    So the block is read alone only when it is ASCII or valid UTF-8, where :func:`_readable_headers`
    decodes as UTF-8 first and no charset of the body plays a part; any other message is parsed
    whole, exactly as :func:`parse_message` does, and only those rare ones pay for it. Only the
    header fields of the result mean the same on both paths: the body, the attachments and the
    size are those of the block alone, or of the whole message.
    """
    block = _header_block(raw)
    if not block.isascii():
        try:
            block.decode("utf-8")
        except UnicodeDecodeError:
            return parse_message(raw)
    return parse_message(block + b"\r\n\r\n")
