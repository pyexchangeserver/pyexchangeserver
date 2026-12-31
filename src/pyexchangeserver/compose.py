"""Compose RFC 5322 bytes from a stored mail item's fields + attachments.

A top-level seam (sibling of :mod:`pyexchangeserver.delivery` /
:mod:`pyexchangeserver.meetings`) that freely imports ``store`` but MUST NOT
import the ``ews`` package — it is called both by EWS SendItem's from-store
fallback and by the EAS drafts-over-Sync build (``eas/dataclasses/email.py``),
so an ``ews`` import would cycle. ``MSG_REFERENCES`` is restated as a local
literal here for the same reason (the :mod:`pyexchangeserver.delivery`
``RECURRENCE_KEY``-redefinition precedent); keep the two literals grep-linked.
"""

from __future__ import annotations

import binascii
import io
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from email.message import EmailMessage, Message
from email.utils import parseaddr
from typing import Any, Literal

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.attributes import set_committed_value

from .content.conversation import message_id_tokens
from .content.headeredit import CRLF, crlf_endings, crlf_length, write_crlf
from .content.headerguard import DEFAULT_POLICY, parse_headers
from .content.mime import (
    HEADER_BREAKS,
    ParsedAttachment,
    ParsedMessage,
    fit_addresses,
    format_address,
    header_safe,
    header_section,
    parse_message,
)
from .content.reading import MessageReading
from .content.textconv import html_to_text
from .content.tnef import TnefOutcome
from .content.tnefmime import (
    BodyPlan,
    ExpansionError,
    FileSpec,
    PartPlan,
    expand_mime,
    expanded_size,
)
from .store import (
    Attachment,
    Item,
    ItemProperty,
    Mailbox,
    RecipientType,
    SpecialFolder,
    allocate_change_number,
    allocate_change_numbers,
    delete_attachment,
    insert_attachment,
)
from .store.accessor import holding
from .store.blobio import is_large
from .store.blobstore import Mime

logger = logging.getLogger(__name__)

#: Property-bag key the message References header round-trips through — the same
#: value as ``MSG_REFERENCES`` in :mod:`pyexchangeserver.ews.serializers`
#: (restated here because this module must not import the ``ews`` package).
MSG_REFERENCES = "ews:msg:References"

#: The other ``ews:msg:*`` message properties (restated by :mod:`pyexchangeserver.ews.serializers`
#: -- keep the literals grep-linked).
MSG_READ_RECEIPT = "ews:msg:IsReadReceiptRequested"
MSG_DELIVERY_RECEIPT = "ews:msg:IsDeliveryReceiptRequested"
MSG_RESPONSE_REQUESTED = "ews:msg:IsResponseRequested"
#: The importance / sensitivity a client SET on a message, as the EWS names ("Low" / "Normal" /
#: "High"; "Normal" / "Personal" / "Private" / "Confidential"). Absent: the message's own headers
#: say (:func:`header_importance`, :func:`header_sensitivity`), else Normal.
MSG_IMPORTANCE = "ews:msg:Importance"
MSG_SENSITIVITY = "ews:msg:Sensitivity"
#: The In-Reply-To a client SET (``item:InReplyTo``); absent: the header of the stored MIME.
MSG_IN_REPLY_TO = "ews:msg:InReplyTo"

#: Property-bag key of the record left on a message whose ``winmail.dat`` was unwrapped at delivery
#: (JSON, see :func:`mark_tnef_expansion`). Its presence is what makes :func:`served_mime` hand out
#: the TNEF-expanded MIME instead of the stored bytes.
TNEF_MARKER = "mail:tnef"
_PT_UNICODE = 0x1F


def keep_default_body_part(message: EmailMessage) -> None:
    """Make a header-less single-part message safe to turn multipart without losing its body.

    A message with no ``Content-*`` header at all is legal and means ``text/plain;
    charset=us-ascii`` (RFC 2045 5.2), but the standard library's ``make_mixed`` moves only
    ``Content-*`` headers into the first subpart: with none to move it sets the payload to ``[]``
    and the body is dropped. So such a message is given ``Content-Type: text/plain`` first (no
    charset: that is the default's meaning, and it does not relabel 8-bit text). A message that
    already has a Content-Type, is multipart or has no body is left alone.
    """
    if message.is_multipart() or "Content-Type" in message or not message.get_payload():
        return
    message["Content-Type"] = "text/plain"


def _extra_attachments(attachments: list[Attachment], embedded: int) -> list[Attachment]:
    """The rows past the first ``embedded`` ones, by ascending ordinal: the ones to append."""
    # An unsaved row has no ordinal yet: it keeps the position it was given.
    ordered = sorted(enumerate(attachments), key=lambda pair: (pair[1].attach_number or 0, pair[0]))
    return [att for _, att in ordered][embedded:]


def _attachment_arguments(att: Attachment) -> dict[str, Any]:
    """What ``add_attachment`` is told of a row besides its bytes: the type, the name, the
    disposition, the Content-ID and the Content-Location. The one place they are decided, for the
    eager form (:func:`append_attachments`) and the lean one (:class:`AttachedFiles`)."""
    # What names an attachment is text the sender chose (an RFC 2231 file name decoding to a
    # vertical tab, say): header-safe before it goes into a header, or the standard library
    # refuses the whole message.
    maintype, _, subtype = header_safe(att.content_type).partition("/")
    location = header_safe(att.content_location or "")
    content_id = header_safe(att.content_id or "")
    return {
        "maintype": maintype or "application",
        "subtype": subtype or "octet-stream",
        "filename": header_safe(att.name or "") or None,
        "disposition": "inline" if att.is_inline else "attachment",
        "cid": f"<{content_id}>" if content_id else None,
        "headers": (f"Content-Location: {location}",) if location else (),
    }


def append_attachments(message: EmailMessage, attachments: list[Attachment], embedded: int) -> bool:
    """Append the stored attachment rows past index ``embedded`` onto ``message``.

    The first ``embedded`` rows (by ascending ordinal) already live inside the
    parsed MIME — CreateItem stored them from the draft's own MIME parts with
    ordinals 0..embedded-1 — so only the higher-ordinal rows CreateAttachment
    appended later are emitted. Returns True iff any were appended.

    Each file goes into the tree as base64 text, so the tree holds every file encoded (1.33 x
    its bytes) until it is serialized. That is the form for a caller that serializes the tree
    itself; a composer of megabytes uses :class:`AttachedFiles`, which the six composers
    do (:func:`compose_from_store`, SmartForward's merge, a rule's inline forward,
    EWS's ForwardItem and CreateItem from fields, and a draft added over Sync).
    """
    extra = _extra_attachments(attachments, embedded)
    if extra:
        keep_default_body_part(message)
    for att in extra:
        message.add_attachment(att.content or b"", **_attachment_arguments(att))
    return bool(extra)


# --- appending files without holding their encoded text ----------------------------------------
#
# ``append_attachments`` and ``as_bytes()`` hold a message of megabytes several times over: each
# file is base64 text in the tree (1.33 x its bytes), then the generator writes every part into a
# buffer of its own, joins the buffers to choose a boundary, writes them out into another, and
# ``getvalue()`` hands that on (4 to 5 x the files above the rows).
# :class:`AttachedFiles` serializes the same tree with a small placeholder in each file's part,
# which is the whole of the generator's work (the headers, the boundary, the client's body), and
# writes each file's base64 in place of its placeholder, in pieces, into one buffer.

#: How many lines of a file's base64 one piece holds: 1024 lines are 57 KiB of the file and 77 KiB
#: of text at the usual width, a piece of the buffer's growth and of a file's encoding at a time.
_LINES_PER_PIECE = 1024
#: What a file's placeholder begins with; the rest is the file's number, six digits, so that every
#: placeholder of a composition is a line of the same length and none is a part of another. The
#: placeholders are the same for the same composition (no token drawn from ``random`` or anywhere
#: else): the standard library chooses a boundary by the text it separates, and a test that makes
#: that choice a function of the text, as the web's does, finds the same message twice.
_PLACEHOLDER_PREFIX = "pyx-file-"


def _base64_text(data: bytes, max_line_length: int) -> str:
    """``email.contentmanager._encode_base64``: ``max_line_length // 4 * 3`` bytes to a line, each
    line ended by a newline (what ``set_bytes_content`` stores as the payload of a part)."""
    per_line = max_line_length // 4 * 3
    return "".join(
        binascii.b2a_base64(data[i : i + per_line]).decode("ascii")
        for i in range(0, len(data), per_line)
    )


def _base64_lines(piece: memoryview, per_line: int, terminator: bytes) -> bytes:
    """The text :func:`_base64_text` makes of ``piece`` (a whole number of lines, but for the last
    piece of a file), as bytes, with ``terminator`` ending each line in place of the newline."""
    text = b"".join(
        [binascii.b2a_base64(piece[i : i + per_line]) for i in range(0, len(piece), per_line)]
    )
    return text if terminator == b"\n" else text.replace(b"\n", terminator)


def _encoded_size(length: int, per_line: int, terminator: int) -> int:
    """How many bytes ``length`` bytes of a file come to as :func:`_base64_lines` writes them."""
    lines, rest = divmod(length, per_line)
    characters = lines * (per_line // 3 * 4) + (-(-rest // 3)) * 4
    return characters + (lines + (1 if rest else 0)) * terminator


@dataclass(slots=True)
class _AttachedFile:
    """One file in the tree: its row, the placeholder text its part holds, and the part."""

    attachment: Attachment
    placeholder: bytes
    part: EmailMessage

    def read(self) -> bytes:
        """The file's bytes: the row's own when it holds them (or is no row of a session at all),
        else read from the store, this one row, and not put on the row: the composer lets go of it
        once it is written."""
        att = self.attachment
        state = inspect(att, raiseerr=False)
        if state is not None and state.persistent and not Attachment.content.held(att):
            session = object_session(att)
            if session is not None and state.identity is not None:
                return Attachment.content.read_row(session, state.identity[0]) or b""
        return att.content or b""

    def length(self) -> int:
        """How long the file is, as far as is known without reading it: only the buffer's size
        depends on it, and a wrong figure costs a reallocation, not a wrong message."""
        att = self.attachment
        state = inspect(att, raiseerr=False)
        if state is not None and not Attachment.content.held(att):
            return int(att.size or 0)
        return len(att.content or b"")


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a file's placeholder stands in the serialized skeleton: ``[start, end)`` is the line
    and its terminator, which is what the generator wrote after it."""

    file: _AttachedFile
    start: int
    end: int
    terminator: bytes


class AttachedFiles:
    """A message tree whose attachments are placeholders, serialized with the files' own base64.

    ``append`` adds rows to the tree exactly as :func:`append_attachments` does (the same parts,
    the same headers, in the same order) but puts a small placeholder into each file's part in
    place of its bytes; ``as_bytes`` is ``message.as_bytes()`` with each placeholder's line replaced
    by the file's base64, written in pieces into one buffer. Under the same boundary the bytes are
    what ``append_attachments`` and ``as_bytes()`` give. The tree never holds an encoded file, and
    a file is read just before it is encoded and let go of after (a row that does not hold its
    bytes is read with blob I/O, one row at a time), so a caller that holds the rows' bytes sees
    1.4 x the files above them at the peak where it saw 5.6 x.

    **Why the boundary is as safe.** The generator chooses a multipart boundary that no line of the
    parts' text equals (``--<boundary>`` or ``--<boundary>--``), and here it chooses against the
    skeleton, not against the whole text. A line of base64 has the alphabet ``A-Za-z0-9+/=``, so it
    cannot start with two hyphens; the lines of the files cannot be a boundary line, and every other
    part (the client's body, for one) is in the skeleton. The generator draws a candidate and keeps
    it (or draws again) by that check alone, so it draws the same number of times as before.

    **Why a place is found.** Each placeholder is a line of base64 of its own (``pyx-file-`` and
    the file's number), found in the skeleton exactly once, as a whole line. If any is found zero
    or two times (a client's part that holds the same line, a generator that writes parts another
    way) the message is composed the way it was before: the files encoded into the tree, with a
    WARNING that names no file or address. A client that wrote such a line has made its own message
    slow, as it was, and nothing else: the long way is what the code before did.

    **How a part ends.** The generator writes a part's text with the policy's line ending, but a
    part of type ``message/*`` or ``multipart/*`` as it stands, with the newline of the encoder.
    The terminator of each line is taken from what the generator wrote after the placeholder.
    """

    def __init__(self, message: EmailMessage) -> None:
        self.message = message
        self._files: list[_AttachedFile] = []

    def append(self, attachments: list[Attachment], embedded: int) -> bool:
        """:func:`append_attachments` with placeholders in the parts: True iff any were appended."""
        extra = _extra_attachments(attachments, embedded)
        if extra:
            keep_default_body_part(self.message)
        for att in extra:
            placeholder = f"{_PLACEHOLDER_PREFIX}{len(self._files):06d}".encode("ascii")
            self.message.add_attachment(placeholder, **_attachment_arguments(att))
            parts = self.message.get_payload()
            assert isinstance(parts, list)
            part = parts[-1]  # the one attached just now
            assert isinstance(part, EmailMessage)
            self._files.append(_AttachedFile(att, placeholder, part))
        return bool(extra)

    def as_bytes(
        self, *, crlf: bool = False, rewrite: Callable[[bytes], bytes] | None = None
    ) -> bytes:
        """The message, serialized, with every file's base64 where its placeholder stood.

        ``rewrite``: a function of the serialized message that reads it and writes it out again
        with its headers changed (the stored draft has no Bcc header, and the importance the
        rows state). It is applied to the SKELETON, the message with a placeholder for
        each file, which is what it would be applied to the whole message for: a file is a part of
        base64 lines, which the generator writes out as it is given them, so the placeholder is
        replaced by the file's lines in what ``rewrite`` returns exactly as it was in what it was
        given. The message is read and written out once, small, and the files are written into
        their places once, where the whole message was read and written out twice. Where a place
        is not found the message is composed the long way and ``rewrite`` is applied to all of it.
        Not with ``crlf`` (a send's composer reads no message again).

        ``crlf``: every line end of the message is CRLF, as ``crlf_endings`` of the bytes make them
        (a CRLF, a bare LF and a lone CR each end a line). The message is written so, in the one
        buffer, the skeleton a piece at a time and the files' lines ended CRLF: the message is not
        composed with the policy's LF line ends and then copied to make them CRLF (two messages of
        megabytes at the peak of a send of an edited draft). Composing
        under a policy that writes CRLF would not give these bytes: the generator encodes a body of
        base64 or quoted-printable from text it has joined with the policy's line separator."""
        assert rewrite is None or not crlf
        skeleton = self.message.as_bytes()
        if rewrite is not None:
            skeleton = rewrite(skeleton)
        if not self._files:
            return crlf_endings(skeleton) if crlf else skeleton
        places = self._places(skeleton)
        if places is None:
            whole = self._the_long_way()
            if rewrite is not None:
                whole = rewrite(whole)
            return crlf_endings(whole) if crlf else whole
        return self._fill(skeleton, places, crlf=crlf)

    def _width(self) -> int:
        width = self.message.policy.max_line_length
        assert width is not None  # (``append`` would have met it: the stdlib encodes at this width)
        return width

    def _per_line(self) -> int:
        return self._width() // 4 * 3

    def _places(self, skeleton: bytes) -> list[_Place] | None:
        """Where each placeholder stands in ``skeleton``, in order, or None (after a WARNING) when
        any is found zero or two times, or not as a line of its own."""
        newline = self.message.policy.linesep.encode("ascii")
        places: list[_Place] = []
        wrong = 0
        for file in self._files:
            line = binascii.b2a_base64(file.placeholder, newline=False)
            start = skeleton.find(line)
            if start == -1 or skeleton.find(line, start + 1) != -1:
                wrong += 1
                continue
            end = start + len(line)
            if start == 0 or skeleton[start - 1] != 0x0A:
                wrong += 1
            elif skeleton.startswith(newline, end):
                places.append(_Place(file, start, end + len(newline), newline))
            elif skeleton.startswith(b"\n", end):
                places.append(_Place(file, start, end + 1, b"\n"))
            else:
                wrong += 1
        if wrong:
            logger.warning(
                "the place of %d of %d attached files was not found exactly once in the composed "
                "message; composing it the long way",
                wrong,
                len(self._files),
            )
            return None
        return sorted(places, key=lambda place: place.start)

    def _fill(self, skeleton: bytes, places: list[_Place], *, crlf: bool = False) -> bytes:
        per_line = self._per_line()
        # (``crlf``: the skeleton is cut at the places, which follow a line end and are followed by
        # one, so that each piece made CRLF is part of the whole made CRLF; a file's lines end in
        # CRLF whatever the generator ended the placeholder with)
        if crlf:
            estimate = 0
            at = 0
            for place in places:
                estimate += crlf_length(skeleton, at, place.start)
                estimate += _encoded_size(place.file.length(), per_line, len(CRLF))
                at = place.end
            estimate += crlf_length(skeleton, at, len(skeleton))
        else:
            estimate = len(skeleton) + sum(
                _encoded_size(place.file.length(), per_line, len(place.terminator))
                - (place.end - place.start)
                for place in places
            )
        out = io.BytesIO()
        if estimate > 1:
            # (one allocation of the size the message will be, not 12 % more at a time; the
            # buffer is cut to what was written, so a wrong estimate costs a reallocation)
            out.seek(estimate - 1)
            out.write(b"\0")
            out.seek(0)
        view = memoryview(skeleton)
        at = 0
        for place in places:
            if crlf:
                write_crlf(out, skeleton, at, place.start)
            else:
                out.write(view[at : place.start])
            data = place.file.read()
            body = memoryview(data)
            step = per_line * _LINES_PER_PIECE
            terminator = CRLF if crlf else place.terminator
            for offset in range(0, len(body), step):
                out.write(_base64_lines(body[offset : offset + step], per_line, terminator))
            del body, data
            at = place.end
        if crlf:
            write_crlf(out, skeleton, at)
        else:
            out.write(view[at:])
        out.truncate()
        return out.getvalue()

    def _the_long_way(self) -> bytes:
        """Every file encoded into its part, and the tree serialized: ``append_attachments`` and
        ``as_bytes()`` of the code before the item."""
        width = self._width()
        for file in self._files:
            file.part.set_payload(_base64_text(file.read(), width))
        return self.message.as_bytes()


def formatted_recipients(item: Item, kind: RecipientType) -> str:
    """The item's ``kind`` recipient rows as one RFC 5322 address-list header value ("" if none).

    ``formataddr`` quotes a display name holding specials and RFC 2047-encodes a non-ASCII one,
    so the value is header-safe whatever the stored name.
    """
    return ", ".join(
        format_address(header_safe(r.display_name or ""), r.email_address)
        for r in item.recipients
        if r.recipient_type == kind and _usable_address(r.email_address)
    )


def _usable_address(address: str | None) -> bool:
    """An address that can be written into a header (and an SMTP command): not empty, and holding
    no line break or NUL -- such an address is skipped, never "cleaned" into a different one."""
    return bool(address) and not HEADER_BREAKS.search(address or "")


# --- importance / sensitivity ----------------------------------------------------------------
#
# [MS-OXWSCORE] t:Importance / t:Sensitivity are MAPI properties; on the wire they are the
# ``Importance`` / ``X-Priority`` and ``Sensitivity`` headers ([MS-OXCMAIL] 2.1.3.2.7 / 2.1.3.2.8,
# RFC 2156). A value a client SET is stored on the item (:data:`MSG_IMPORTANCE`); a message that
# was never edited answers with what its own headers say.

IMPORTANCE_NAMES = ("Low", "Normal", "High")
SENSITIVITY_NAMES = ("Normal", "Personal", "Private", "Confidential")

#: EWS importance -> (``Importance`` header, ``X-Priority`` header); Normal writes neither.
_IMPORTANCE_HEADERS = {"High": ("high", "1 (Highest)"), "Low": ("low", "5 (Lowest)")}
#: EWS sensitivity -> the ``Sensitivity`` header value (RFC 2156 spells Confidential this way).
_SENSITIVITY_HEADER = {
    "Personal": "Personal",
    "Private": "Private",
    "Confidential": "Company-Confidential",
}
_SENSITIVITY_BY_HEADER = {
    "personal": "Personal",
    "private": "Private",
    "company-confidential": "Confidential",
    "confidential": "Confidential",
}
#: ``Priority`` (RFC 2156) and ``X-MSMail-Priority`` values -> importance.
_PRIORITY_HEADER = {
    "urgent": "High",
    "high": "High",
    "normal": "Normal",
    "non-urgent": "Low",
    "low": "Low",
}
#: Headers that say the importance (written together, dropped together).
_IMPORTANCE_FIELDS = ("Importance", "X-Priority", "X-MSMail-Priority", "Priority")


def header_importance(message: Message) -> str:
    """The importance a message's headers state, in the order real clients write them: RFC 2156
    ``Importance`` (high / normal / low), ``X-Priority`` (1-2 high, 3 normal, 4-5 low), the
    RFC 2156 ``Priority`` (urgent / normal / non-urgent), then Outlook's ``X-MSMail-Priority``
    (High / Normal / Low). The first one that states a value wins; none states Normal."""
    named = str(message.get("Importance", "")).strip().lower()
    if named in ("high", "low", "normal"):
        return named.title()
    priority = str(message.get("X-Priority", "")).strip().split(" ", 1)[0]
    if priority in ("1", "2"):
        return "High"
    if priority in ("4", "5"):
        return "Low"
    if priority == "3":
        return "Normal"
    urgency = str(message.get("Priority", "")).strip().lower()
    if urgency in _PRIORITY_HEADER:
        return _PRIORITY_HEADER[urgency]
    return _PRIORITY_HEADER.get(str(message.get("X-MSMail-Priority", "")).strip().lower(), "Normal")


def header_sensitivity(message: Message) -> str:
    """The sensitivity a message's ``Sensitivity`` header states (Normal when it has none)."""
    return _SENSITIVITY_BY_HEADER.get(str(message.get("Sensitivity", "")).strip().lower(), "Normal")


def _stored(item: Item, key: str) -> str | None:
    """The value stored under ``key`` (``""`` when a client cleared it), None when none is."""
    return next((p.value_text or "" for p in item.properties if p.prop_key == key), None)


def _headers_of(item: Item) -> Message | None:
    """The header block of the item's stored MIME, or None without any.

    A MIME that is large to the store is read as its header block alone (:func:`stored_head`: a
    piece at a time with SQLite's blob I/O, up to the first blank line). Through the ORM the whole
    of it is loaded onto the item, megabytes in Python (and as many in SQLite) to read a
    ``References``, and kept there for as long as the item is: a reply to a message of 8 MiB held
    its whole MIME when the message was marked answered. A small one is
    loaded as ever, in the one statement that the item's other readers then share (``item.size``,
    the length of the stored MIME, says which it is without a query)."""
    if is_large(item.size or 0):
        head = stored_head(item)
        return None if head is None else parse_headers(head)
    raw = item.mime_blob
    if raw is None:
        return None
    return parse_headers(raw)


def message_references(item: Item) -> str | None:
    """The References a message carries: what a client set, else the header of its stored MIME."""
    stored = _stored(item, MSG_REFERENCES)
    if stored is not None:
        return stored
    headers = _headers_of(item)
    return str(headers.get("References") or "") or None if headers is not None else None


def message_importance(item: Item) -> str:
    """The importance a message has: what a client set, else what its headers say, else Normal."""
    stored = _stored(item, MSG_IMPORTANCE)
    if stored in IMPORTANCE_NAMES:
        return stored
    headers = _headers_of(item)
    return header_importance(headers) if headers is not None else "Normal"


def message_sensitivity(item: Item) -> str:
    """The sensitivity a message has: what a client set, else what its headers say, else Normal."""
    stored = _stored(item, MSG_SENSITIVITY)
    if stored in SENSITIVITY_NAMES:
        return stored
    headers = _headers_of(item)
    return header_sensitivity(headers) if headers is not None else "Normal"


def body_preview(body: str | None, native_body_type: int | None) -> str:
    """The ``body_preview`` column for a body an EWS client just wrote: the readable text of it,
    whitespace collapsed, at most 255 characters (what delivery stores for received mail)."""
    text = body or ""
    if native_body_type == 2:
        text = html_to_text(text, links=False, limit=1024)
    return re.sub(r"\s+", " ", text).strip()[:255]


# --- composing a message from the rows -------------------------------------------------------

#: Headers the item's rows own: a recomposed message states exactly what the rows say, so a
#: stale value of the previous MIME must not survive next to it.
_ROW_HEADERS = frozenset(
    {"from", "sender", "to", "cc", "bcc", "reply-to", "subject", "thread-topic", "references"}
    | {"in-reply-to", "disposition-notification-to", "sensitivity"}
    | {name.lower() for name in _IMPORTANCE_FIELDS}
)
#: What the servers on its way write into a mail: the trace of that transit, signatures, and what
#: a filter made of it.
TRACE_HEADERS = frozenset(
    {"return-path", "received", "received-spf", "authentication-results", "dkim-signature"}
    | {"arc-seal", "arc-message-signature", "arc-authentication-results"}
    | {"x-spam-status", "x-spam-score"}
)
#: Headers of the previous MIME that cannot survive a rewrite: the structure of the message is
#: rebuilt, and a signature or a transit trace of the old bytes would be false for the new ones.
_RETIRED_HEADERS = TRACE_HEADERS | {"mime-version"}


def _previous_headers(previous: bytes | None) -> Message | None:
    if previous is None:
        return None
    return parse_headers(previous)


def _address(item: Item, kind: RecipientType) -> str:
    row = next(
        (
            r
            for r in item.recipients
            if r.recipient_type == kind and _usable_address(r.email_address)
        ),
        None,
    )
    if row is None:
        return ""
    return format_address(header_safe(row.display_name or ""), row.email_address)


def compose_from_store(
    mailbox: Mailbox,
    item: Item,
    *,
    previous: bytes | None = None,
    bcc_header: bool = True,
) -> bytes:
    """Compose RFC 5322 bytes from a mail item's stored fields + attachments.

    The one composer for a message whose rows are the truth: a blob-less draft, an EAS draft Change,
    an EWS-edited draft. The rows say the originator (From / Sender), the recipients (To / Cc /
    Bcc / Reply-To), the subject, the body and every attachment (each with its content), and the
    stored ``ews:msg:*`` properties say References / In-Reply-To, Importance, Sensitivity and the
    read receipt.

    ``previous`` is the MIME the item held until now: every header the rows do not own (Message-ID,
    Date, ``X-Uniform-Type-Identifier`` ...) is carried over from it, and so are the References,
    importance, sensitivity and receipt headers when the item states no value of its own -- a draft
    saved as ready-made MIME keeps what its client wrote. ``bcc_header`` False leaves the Bcc header
    out: a stored draft carries its blind recipients as rows only (they are never in the MIME).

    The files are composed without the tree holding them encoded (:class:`AttachedFiles`):
    each is read when it comes to be written (a row that does not hold its bytes is
    read with blob I/O, one at a time, and left unloaded), so the peak is the message and a piece
    above the rows, where it was 5.6 x the files. What still holds the files while this runs is the
    caller's rows (the bytes they were loaded with); the result is the one copy this makes.

    A send composes with :func:`compose_crlf_from_store`: the same message, with CRLF line ends.
    """
    return _compose_from_store(mailbox, item, previous, bcc_header, crlf=False)


def compose_rewritten_from_store(
    mailbox: Mailbox, item: Item, rewrite: Callable[[bytes], bytes]
) -> bytes:
    """:func:`compose_from_store` of a message whose header block is then changed: ``rewrite`` reads
    the composed message and writes it out again with other headers, as the caller would do to the
    whole of it. It is given the message with a placeholder for each file, not the files, and the
    files' lines are written into what it returns (:meth:`AttachedFiles.as_bytes`): the bytes are
    ``rewrite(compose_from_store(mailbox, item))`` for a ``rewrite`` that reads and writes headers.
    A separate function, so that :func:`compose_from_store` keeps its signature."""
    return _compose_from_store(mailbox, item, None, True, crlf=False, rewrite=rewrite)


def compose_crlf_from_store(
    mailbox: Mailbox,
    item: Item,
    *,
    previous: bytes | None = None,
    bcc_header: bool = True,
    date: str | None = None,
) -> bytes:
    """:func:`compose_from_store` with CRLF line ends: the bytes of ``crlf_endings`` of the message
    it composes (a CRLF, a bare LF and a lone CR each end a line, and are written as CRLF), written
    so in the one buffer the message is composed in (:meth:`AttachedFiles.as_bytes`). What a send
    needs: the wire message is CRLF, and the composer's own line ends are the policy's LF, so that
    the message was composed and then copied to make it so, two messages of megabytes at the peak
    of a send of an edited draft. Made under a policy that writes CRLF
    the message would not be these bytes: the generator encodes a body of base64 or quoted-printable
    from text it has joined with the policy's line separator.

    ``date`` takes the place of the Date that ``previous`` has: a draft is dated when it is sent.
    (One that has none is given it with the other stamps, in the edit that the message needs then.)

    A separate function, so that :func:`compose_from_store` keeps its signature for the callers
    that compose a draft to store it (the web's uploads, an EAS draft Change)."""
    return _compose_from_store(mailbox, item, previous, bcc_header, crlf=True, date=date)


def _compose_from_store(
    mailbox: Mailbox,
    item: Item,
    previous: bytes | None,
    bcc_header: bool,
    *,
    crlf: bool,
    rewrite: Callable[[bytes], bytes] | None = None,
    date: str | None = None,
) -> bytes:
    composed = EmailMessage(policy=DEFAULT_POLICY)
    old = _previous_headers(previous)
    composed["From"] = _address(item, RecipientType.ORIG) or mailbox.owner.primary_address
    sender = _address(item, RecipientType.SENDER)
    if sender:
        composed["Sender"] = sender
    for header, kind in (
        ("To", RecipientType.TO),
        ("Cc", RecipientType.CC),
        ("Bcc", RecipientType.BCC),
        # Reply-To is where a reply is addressed ([RFC 5322] 3.6.2). The REPLY_TO rows are
        # kept on every composed draft (delivery stores them from the header, CreateItem from
        # t:ReplyTo), so a recompose must write them back or the sent mail loses the address.
        ("Reply-To", RecipientType.REPLY_TO),
    ):
        if header == "Bcc" and not bcc_header:
            continue
        addresses = formatted_recipients(item, kind)
        if addresses:
            composed[header] = addresses
    if item.subject:
        composed["Subject"] = header_safe(item.subject)
        if old is not None and old.get("Thread-Topic") is not None:
            composed["Thread-Topic"] = header_safe(item.subject)
    # The stored MSG_REFERENCES is the verbatim t:References text -- possibly folded, which
    # EmailMessage rejects with a CR/LF ValueError. Tokenize to header-safe <...> tokens
    # (identical to CreateItem's _compose_mime) so a folded reference stored at CreateItem does
    # not explode here at SendItem.
    # A value the client stated wins -- an empty one clears the header; none stated keeps what the
    # previous MIME says.
    stated_refs = _stored(item, MSG_REFERENCES)
    refs = message_id_tokens(
        stated_refs
        if stated_refs is not None
        else (str(old.get("References") or "") if old is not None else None)
    )
    if refs:
        composed["References"] = " ".join(refs)
    stated_reply = _stored(item, MSG_IN_REPLY_TO)
    replied_to = message_id_tokens(
        stated_reply
        if stated_reply is not None
        else (str(old.get("In-Reply-To") or "") if old is not None else None)
    )
    if replied_to:
        composed["In-Reply-To"] = replied_to[-1]
    elif refs and stated_reply is None:
        composed["In-Reply-To"] = refs[-1]
    _write_stated_headers(composed, item, old)
    if old is not None:
        _carry_over_headers(composed, old)
    if date is not None and composed["Date"] is not None:
        del composed["Date"]
        composed["Date"] = date
    fit_addresses(composed)
    subtype = "html" if item.native_body_type == 2 else "plain"
    composed.set_content(item.body or "", subtype=subtype)
    files = AttachedFiles(composed)
    files.append(list(item.attachments), 0)
    if crlf:
        return files.as_bytes(crlf=True)
    return files.as_bytes() if rewrite is None else files.as_bytes(rewrite=rewrite)


def write_priority_headers(
    composed: EmailMessage, importance: str | None, sensitivity: str | None
) -> None:
    """Write the ``Importance`` / ``X-Priority`` and ``Sensitivity`` headers a stated importance
    (Low / Normal / High) and sensitivity (Normal / Personal / Private / Confidential) call for;
    Normal writes none."""
    if importance in _IMPORTANCE_HEADERS:
        named, priority = _IMPORTANCE_HEADERS[importance]
        composed["Importance"] = named
        composed["X-Priority"] = priority
    if sensitivity in _SENSITIVITY_HEADER:
        composed["Sensitivity"] = _SENSITIVITY_HEADER[sensitivity]


def write_receipt_header(composed: EmailMessage) -> None:
    """Ask for a read receipt: ``Disposition-Notification-To`` the originator ([RFC 8098] 2.1)."""
    composed["Disposition-Notification-To"] = parseaddr(str(composed["From"]))[1]


def _write_stated_headers(composed: EmailMessage, item: Item, old: Message | None) -> None:
    """Importance, sensitivity and the read-receipt request: what the item states, else what the
    previous MIME said."""
    importance = _stored(item, MSG_IMPORTANCE)
    if importance in IMPORTANCE_NAMES:
        write_priority_headers(composed, importance, None)
    elif old is not None:
        for header in _IMPORTANCE_FIELDS:
            if old.get(header) is not None:
                composed[header] = header_safe(str(old[header]))
    sensitivity = _stored(item, MSG_SENSITIVITY)
    if sensitivity in SENSITIVITY_NAMES:
        write_priority_headers(composed, None, sensitivity)
    elif old is not None and old.get("Sensitivity") is not None:
        composed["Sensitivity"] = header_safe(str(old["Sensitivity"]))
    receipt = _stored(item, MSG_READ_RECEIPT)
    if receipt is not None:
        if receipt == "true":
            write_receipt_header(composed)
    elif old is not None and old.get("Disposition-Notification-To") is not None:
        composed["Disposition-Notification-To"] = header_safe(
            str(old["Disposition-Notification-To"])
        )


def _carry_over_headers(composed: EmailMessage, old: Message) -> None:
    """Copy every header of ``old`` the rows do not own onto ``composed``, in their order."""
    for name, value in old.items():
        lowered = name.lower()
        if lowered in _ROW_HEADERS or lowered in _RETIRED_HEADERS or lowered.startswith("content-"):
            continue
        try:
            composed[name] = header_safe(str(value))
        except (ValueError, TypeError):  # a header the parser read but a writer refuses: drop it
            logger.debug("header %r of the previous MIME not carried over", name)


# --- keeping a draft's MIME in step with its rows --------------------------------------------

_MAIL_CLASS_PREFIX = "IPM.Note"
#: The stored properties whose value is written into the MIME headers: a change to one of them
#: on a draft recomposes it. (The other stored message properties -- flag, categories, response
#: request -- are not in the message.)
MIME_PROPERTY_KEYS = frozenset(
    {MSG_IMPORTANCE, MSG_SENSITIVITY, MSG_IN_REPLY_TO, MSG_REFERENCES, MSG_READ_RECEIPT}
)
#: The item columns the composed MIME carries.
MIME_COLUMNS = frozenset({"subject", "body", "native_body_type"})
#: Top-level types whose bytes are protected by a signature or an envelope: a recomposed copy would
#: be a different (broken) message, so such a message is only ever relayed as stored.
_PROTECTED_TYPES = frozenset(
    {
        "multipart/signed",
        "multipart/encrypted",
        "application/pkcs7-mime",
        "application/x-pkcs7-mime",
    }
)


def protection(content_type: str) -> Literal["", "signed", "sealed"]:
    """How a message whose top-level type is ``content_type`` is protected: ``signed``, its text can
    be read beside the signature; ``sealed``, it is encrypted, or signed in a form that has the text
    in it."""
    if content_type not in _PROTECTED_TYPES:
        return ""
    return "signed" if content_type == "multipart/signed" else "sealed"


def is_mail_note(item: Item) -> bool:
    """An IPM.Note message (a meeting / iMIP message is not one: its calendar bytes are exact)."""
    return item.message_class.startswith(_MAIL_CLASS_PREFIX)


def is_unsent_note(item: Item) -> bool:
    """A mail message still being composed: an IPM.Note in Drafts (or the Outbox)."""
    folder = item.folder
    return (
        is_mail_note(item)
        and folder is not None
        and folder.special_role in (SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value)
    )


def stored_head(item: Item) -> bytes | None:
    """The header block of ``item``'s stored MIME, through its blank line, or ``None`` without a
    MIME: all that writing a message again reads of the one it replaces.

    A MIME the item holds in memory (loaded, or the transient item of a snapshot) is cut as it is.
    One that is still in the database is read from it a piece at a time, up to its first blank
    line (:meth:`~pyexchangeserver.store.accessor.MessageBytes.read_head_row`, which starts from
    the row's header block): the whole of it is megabytes for a draft with files, to read a few
    kilobytes of headers."""
    state = inspect(item)
    session = object_session(item)
    if Item.mime_blob.held(item) or session is None or not state.has_identity:
        raw = item.mime_blob
        return None if raw is None else header_section(raw)
    head = Item.mime_blob.read_head_row(session, item.id)
    return None if head is None else header_section(head)


def _recomposable(item: Item, head: bytes | None) -> bool:
    """:func:`can_recompose`, given the header block of the item's stored MIME."""
    if not is_mail_note(item):
        return False
    return head is None or parse_headers(head).get_content_type() not in _PROTECTED_TYPES


def can_recompose(item: Item) -> bool:
    """Whether the item's MIME may be rewritten from its rows: a mail note whose stored MIME is
    not signed or encrypted."""
    return is_mail_note(item) and _recomposable(item, stored_head(item))


def _addresses(rows: Iterable[str | None]) -> frozenset[str]:
    return frozenset(address.casefold() for address in rows if address)


def _text(value: str | None) -> str:
    """A body compared for sameness: line endings and trailing blank space do not count."""
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()


def blob_is_current(item: Item, reading: MessageReading | None = None) -> bool:
    """Whether the item's stored MIME still says what the item's rows say.

    An untouched draft's MIME is the truth and is relayed exactly as stored (no needless rewrite of
    a client's own bytes); a draft whose rows moved on -- another subject, body, recipients,
    attachments, or a stated importance / sensitivity / receipt / threading header -- is not, and
    is recomposed from them (:func:`compose_from_store`). Judged on exactly what the composer
    writes: so a True answer means a recompose would say the same thing.

    ``reading`` is the reading of that stored MIME when the caller made it already (the send reads
    it once, here for this question and afterwards for the check and the
    copies); the question is asked of it and the message is not parsed.
    """
    raw = item.mime_blob
    if raw is None:
        return False
    parsed = reading.parsed if reading is not None else parse_message(raw)
    if parsed.subject != (item.subject or ""):
        return False
    if (parsed.native_body_type, _text(parsed.native_body)) != (
        item.native_body_type or 1,
        _text(item.body),
    ):
        return False
    rows = {
        kind: _addresses(r.email_address for r in item.recipients if r.recipient_type == kind)
        for kind in (RecipientType.TO, RecipientType.CC, RecipientType.REPLY_TO)
    }
    stored = (
        (RecipientType.TO, parsed.to),
        (RecipientType.CC, parsed.cc),
        (RecipientType.REPLY_TO, parsed.reply_to),
    )
    if any(rows[kind] != _addresses(a.address for a in header) for kind, header in stored):
        return False
    # Blind recipients live in the rows; a Bcc header of the blob may add to them (a draft saved as
    # ready-made MIME) but must not name someone the rows do not -- that recipient was removed.
    blind = _addresses(
        r.email_address for r in item.recipients if r.recipient_type == RecipientType.BCC
    )
    if not _addresses(a.address for a in parsed.bcc) <= blind:
        return False
    originator = next((r for r in item.recipients if r.recipient_type == RecipientType.ORIG), None)
    if (
        originator is not None
        and parsed.sender is not None
        and parsed.sender.address.casefold() != (originator.email_address or "").casefold()
    ):
        return False
    if sorted((a.name or "", len(a.content)) for a in parsed.attachments) != sorted(
        (a.name or "", a.size) for a in item.attachments
    ):
        return False
    return _stated_headers_agree(item, parse_headers(raw))


def _stated_headers_agree(item: Item, headers: Message) -> bool:
    """Whether the importance, sensitivity, receipt request and threading the item STATES (a
    value a client set) are what the MIME headers say; an item that states nothing agrees."""
    importance = _stored(item, MSG_IMPORTANCE)
    if importance in IMPORTANCE_NAMES and importance != header_importance(headers):
        return False
    sensitivity = _stored(item, MSG_SENSITIVITY)
    if sensitivity in SENSITIVITY_NAMES and sensitivity != header_sensitivity(headers):
        return False
    receipt = _stored(item, MSG_READ_RECEIPT)
    if receipt is not None and (receipt == "true") != (
        headers.get("Disposition-Notification-To") is not None
    ):
        return False
    for key, name in ((MSG_REFERENCES, "References"), (MSG_IN_REPLY_TO, "In-Reply-To")):
        value = _stored(item, key)
        if value is not None and message_id_tokens(value) != message_id_tokens(
            str(headers.get(name) or "")
        ):
            return False
    return True


def refreshes_mime(item: Item) -> bool:
    """Whether :func:`refresh_mime` would rewrite ``item``'s MIME from its rows: the question it
    asks first, answered from the header block of the stored MIME alone (a mail note whose MIME is
    not signed or encrypted). For a caller that composes the message from the rows itself and
    rewrites the stored MIME only if it must (UpdateItem's sending
    dispositions)."""
    return _recomposable(item, stored_head(item))


def refresh_mime(mailbox: Mailbox, item: Item) -> bool:
    """Rewrite ``item.mime_blob`` (and ``size``) from the item's rows; True when it was rewritten.

    A draft edited over EWS -- UpdateItem, CreateAttachment, DeleteAttachment -- changes its rows;
    the MIME a client reads (``IncludeMimeContent``) and SendItem relays must say the
    same ([MS-OXWSCORE] 3.1.4.9: the item is what the rows say). The blob's unrelated headers
    survive, its Bcc does not (a stored draft keeps blind recipients as rows only). The caller
    bumps the change number.
    """
    previous = stored_head(item)  # (the composer reads the headers of the old MIME, and no more)
    if not _recomposable(item, previous):
        return False
    blob = compose_from_store(mailbox, item, previous=previous, bcc_header=False)
    item.mime_blob = blob
    item.size = len(blob)
    return True


def attach_to_draft(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    attachment: Attachment,
    *,
    touch: Literal["always", "if_refreshed"],
) -> Attachment:
    """Attach a file to a draft and bring its MIME up to date.

    The row is added (the item's change number bumps), the item's attachments reloaded, and the
    MIME rewritten from the rows (:func:`refresh_mime`), so the message that is read back
    (IncludeMimeContent) and sent has the file. ``touch`` says when the change number bumps a
    second time, for the rewrite: ``"always"`` (the web) or ``"if_refreshed"`` (EWS
    CreateAttachment: only for an unsent note whose MIME was rewritten). Returns ``attachment``
    (its ``attach_number`` is set).

    The item's row is written ONCE, with the number it ends with and the rewritten MIME
    (:func:`_rewrite_draft`).

    The MIME is composed here, in the caller's transaction. A caller that can compose it beforehand
    (EWS CreateAttachment and DeleteAttachment) stores it with a
    :class:`PlannedEdit` instead, and comes back to these two functions for a draft that changed
    since it was composed."""
    # (the bytes the caller holds: the row lets go of them once written)
    content = attachment.content
    insert_attachment(session, item, attachment)
    _rewrite_draft(session, mailbox, item, touch, lent=[(attachment, content)])
    return attachment


def detach_from_draft(
    session: Session,
    mailbox: Mailbox,
    attachment: Attachment,
    *,
    touch: Literal["always", "if_refreshed"],
) -> Item:
    """Remove a file from its draft and bring the MIME up to date; returns the parent item.

    The mirror of :func:`attach_to_draft`: a deleted attachment must not stay in the message that
    is read back and sent. ``touch`` as there."""
    item = delete_attachment(session, attachment)
    _rewrite_draft(session, mailbox, item, touch, lent=[])
    return item


def _rewrite_draft(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    touch: Literal["always", "if_refreshed"],
    *,
    lent: list[tuple[Attachment, bytes | None]],
) -> None:
    """What follows a file added to or removed from ``item`` (its row is pending in ``session``):
    the change number of the edit, the file's row written, the attachments reloaded, the MIME
    rewritten from them, and the second change number when ``touch`` calls for one.

    The two writes it used to make, ``add_attachment`` / ``remove_attachment`` (the row and a
    change number) and then the MIME with the second number, are one UPDATE of the item now,
    carrying the number it ends with: the numbers are the same two, taken in the same order, and
    the item has the last. An UPDATE of a row that holds the draft's MIME rebuilds the record from
    the MIME (twice its size in SQLite), so the first of two would cost that for nothing, and the
    second as much again, even with the MIME written by blob I/O.

    ``lent`` is the file just added, with the bytes the caller still holds: its row has let go of
    them by the time the MIME is composed (they are written, and the row expired), and they are put
    back on it for the composition rather than loaded from the database again."""
    with session.no_autoflush:
        number = allocate_change_number(session, item.mailbox_id)
    # the file's row (INSERT, content by blob I/O, or DELETE); not the item
    session.flush()
    session.refresh(item, ["attachments"])
    with session.no_autoflush, holding(item, None, lent):
        if touch == "always":
            refresh_mime(mailbox, item)
            number = allocate_change_number(session, item.mailbox_id)
        elif is_unsent_note(item) and refresh_mime(mailbox, item):
            number = allocate_change_number(session, item.mailbox_id)
        item.change_number = number
    session.flush()


class PlannedEdit:
    """The writes of :func:`attach_to_draft` and :func:`detach_from_draft`
    (``touch="if_refreshed"``) for any number of files of a draft whose new MIME was composed
    beforehand (EWS CreateAttachment and DeleteAttachment composed it
    inside their write transaction, from every file, once for each file they added or took off).

    **The steps are theirs.** Each :meth:`attach` and :meth:`detach` does what one call of those
    functions does to the rows, in the order a request names the files: the file's row (the next
    ordinal, one more than the highest there is, which a removed file's is not given again; or
    gone) and the two change numbers a draft whose MIME is rewritten takes, the item having the
    second. The ordinals, the numbers and the ``ChangeKey`` that each answer carries
    (:attr:`change_number` after the step) are those of a request that composed the draft each
    time.

    **The item is written once**, at :meth:`finish`, with the number it ends with and ``mime`` (the
    MIME of the draft with ALL the steps made, composed from the files that are left). Each MIME
    the item is written with is hashed and put into the blob store by the flush that writes the row
    (:mod:`~pyexchangeserver.store.accessor`), so an UPDATE for each of K files would cost K of
    them. Until then the item's number is the step's in memory only (``set_committed_value`` marks
    nothing to write): what reads it in between (the answer for an id of a file already gone) sees
    what a request that wrote each step would, and a query's autoflush has no change of the item
    to write. The file's row is written at its step, as it was (its content put into the store), so
    a lookup that follows finds it as it is.

    A caller that finds the draft is not the one the MIME was composed for does not make an edit: it
    calls the two functions, which compose from the rows as they are."""

    def __init__(self, session: Session, item: Item, mime: bytes | Mime) -> None:
        self._session = session
        self._item = item
        # (the draft's MIME as the plan made it: the bytes, or those bytes cut and hashed before
        # the transaction -- which the flush puts as they are)
        self._mime = mime
        self._stored = item.change_number  # what the row holds until finish()
        self._ordinal: int | None = None  # the next file's, found in the rows by the first attach
        self._steps = 0

    @property
    def change_number(self) -> int:
        """The item's change number after the steps made so far."""
        return self._item.change_number

    def attach(self, attachment: Attachment) -> int:
        """Add ``attachment`` to the draft with the next ordinal (returned, and set on the row)."""
        session = self._session
        with session.no_autoflush:
            if self._ordinal is None:
                self._ordinal = session.execute(
                    select(func.coalesce(func.max(Attachment.attach_number) + 1, 0)).where(
                        Attachment.item_id == self._item.id
                    )
                ).scalar_one()
            attachment.attach_number = self._ordinal
            self._ordinal += 1
            attachment.item_id = self._item.id
            session.add(attachment)
            self._step()
        session.flush()  # the file's row; the item has nothing to write yet
        return attachment.attach_number

    def detach(self, attachment: Attachment) -> None:
        """Take ``attachment``, a file of the draft, off it."""
        assert attachment.item_id == self._item.id, "a file of another item"
        with self._session.no_autoflush:
            self._session.delete(attachment)
            self._step()
        self._session.flush()
        # (the highest may be the one that went: the next ordinal is found in the rows again)
        self._ordinal = None

    def _step(self) -> None:
        _, number = allocate_change_numbers(self._session, self._item.mailbox_id, 2)
        set_committed_value(self._item, "change_number", number)
        self._steps += 1

    def finish(self) -> None:
        """Write the item, once: its change number, the MIME and its size. Nothing, for no steps."""
        if not self._steps:
            return
        item = self._item
        number = item.change_number
        set_committed_value(item, "change_number", self._stored)  # (the row holds this one)
        item.change_number = number
        item.mime_blob = self._mime
        item.size = len(self._mime)
        self._session.flush()
        self._session.refresh(item, ["attachments"])
        self._stored = number
        self._steps = 0


# --- TNEF-expanded MIME ------------------------------------------------------------------------
#
# A message whose winmail.dat was unwrapped at delivery keeps its original bytes in ``mime_blob``
# (DKIM/ARC and the relay use them). The clients that read the MIME themselves -- macOS Mail
# over EWS (GetItem + IncludeMimeContent), an EAS Type 4 body -- get the expansion below instead, so
# they see the real files rather than an opaque winmail.dat. Everything that serves MIME to an EAS
# or EWS client goes through :func:`served_mime`.


def _tnef_record(item: Item) -> dict | None:
    """The expansion record stored on ``item`` by :func:`mark_tnef_expansion`, if well formed."""
    text = next((p.value_text for p in item.properties if p.prop_key == TNEF_MARKER), None)
    if not text:
        return None
    try:
        record = json.loads(text)
        parts = record["parts"]
        for part in parts:
            int(part["n"]), int(part["size"]), [int(n) for n in part["rows"]]
    except (ValueError, KeyError, TypeError):
        return None
    return record if record.get("v") == 1 and isinstance(parts, list) and parts else None


def _record_parts(record: dict, file_of: Callable[[int], FileSpec | None]) -> list[PartPlan]:
    """The plan of each part ``record`` describes: ``file_of(n)`` is the file of attachment row
    ``n`` (None: the row is not there)."""
    return [
        PartPlan(
            ordinal=int(part["n"]),
            size=int(part["size"]),
            files=[spec for n in part["rows"] if (spec := file_of(n)) is not None],
            kept=bool(part.get("kept")),
            top=bool(part.get("top")),
        )
        for part in record["parts"]
    ]


def _expand_record(
    raw: bytes,
    record: dict,
    file_of: Callable[[int], FileSpec | None],
    body: BodyPlan | None,
) -> bytes:
    """The expansion of ``raw`` described by ``record``: ``file_of(n)`` is the file of attachment
    row ``n`` (None: the row is not there), ``body`` the body the TNEF supplied, if it did."""
    return expand_mime(raw, _record_parts(record, file_of), body)


def _expand(item: Item, raw: bytes, record: dict) -> bytes:
    """The expansion of ``raw`` described by ``record``, with the files read from ``item``'s rows.

    A row the record names that has since been deleted (DeleteAttachment) is simply left out.
    """
    rows = {a.attach_number: a for a in item.attachments}

    def file_of(number: int) -> FileSpec | None:
        row = rows.get(number)
        return None if row is None else FileSpec(row.name, row.content_type, row.content or b"")

    body = (
        BodyPlan(html=(item.native_body_type or 1) == 2, text=item.body or "")
        if record.get("body")
        else None
    )
    return _expand_record(raw, record, file_of, body)


def served_mime(item: Item) -> bytes | None:
    """The MIME bytes an EAS or EWS client receives for ``item`` (``None`` when it has none).

    The stored ``mime_blob`` exactly, unless the message carries a TNEF expansion record: then the
    TNEF-expanded copy derived from it and the attachment rows, rebuilt on each call (a pure
    function of the stored data). If the stored bytes no longer match the record, the original is
    served -- never an error.
    """
    raw = item.mime_blob
    record = _tnef_record(item) if raw is not None else None
    if raw is None or record is None:
        return raw
    try:
        return _expand(item, raw, record)
    except Exception as exc:  # a read must never fail over the expansion
        reason = str(exc) if isinstance(exc, ExpansionError) else type(exc).__name__
        logger.warning(
            "TNEF expansion not applied for mid=%s (%s); serving stored MIME", item.mid, reason
        )
        return raw


def stored_size(item: Item) -> int:
    """How many bytes an item that has no MIME takes up: what the store holds for it -- subject,
    body, recipients, attachments and every property row (``t:Size``, [MS-OXWSCORE] 2.2.4.24:
    "the size of an item, in bytes"). A contact, task or appointment has nothing else to measure;
    the figure moves with every edit, which is all a client reads it for."""

    def length(text: str | None) -> int:
        return len((text or "").encode("utf-8"))

    return (
        length(item.subject)
        + length(item.body)
        + sum(
            length(p.prop_key) + length(p.value_text) + len(p.value_blob or b"")
            for p in item.properties
        )
        + sum(length(r.display_name) + length(r.email_address) for r in item.recipients)
        + sum(a.size or len(a.content or b"") for a in item.attachments)
    )


def served_size(item: Item) -> int:
    """The size of the MIME :func:`served_mime` hands out: ``item.size`` unless it is expanded.

    For an expanded message the size recorded at delivery is used while every file it was built
    from is still attached; otherwise the expansion is measured. An item the store keeps no MIME
    size for (everything but mail) is measured by :func:`stored_size`.
    """
    record = _tnef_record(item)
    if record is None:
        return item.size or stored_size(item)
    present = {a.attach_number for a in item.attachments}
    recorded = record.get("size")
    if isinstance(recorded, int) and all(n in present for p in record["parts"] for n in p["rows"]):
        return recorded
    served = served_mime(item)
    return len(served) if served is not None else item.size


def _expansion_record(outcome: TnefOutcome, attachments: list[ParsedAttachment]) -> dict:
    """The expansion record of what ``outcome`` unwrapped, without its ``size`` (the length of the
    expansion, which the caller measures). ``attachments`` is the list the item's rows are created
    from, in order (row ``i`` is ``attachments[i]``)."""
    index = {id(att): i for i, att in enumerate(attachments)}
    return {
        "v": 1,
        "body": outcome.body_adopted,
        "parts": [
            {
                "n": part.ordinal,
                "top": part.top,
                "size": part.size,
                "rows": [index[id(f)] for f in part.files],
                "kept": part.kept,
            }
            for part in outcome.parts
        ],
    }


def _why(exc: Exception) -> str:
    """Why an expansion could not be built, for the log: the mismatch, or the error's type."""
    return str(exc) if isinstance(exc, ExpansionError) else type(exc).__name__


@dataclass(frozen=True, slots=True)
class TnefExpansion:
    """The expansion record of a received note, worked out without the item it will be stored on.

    What :func:`mark_tnef_expansion` computes inside the transaction, made beforehand by
    :func:`build_tnef_expansion`: building the expanded MIME just to record its
    size is whole-message work. ``value`` is the JSON for the :data:`TNEF_MARKER` property, or
    ``None`` when the expansion cannot be built from the bytes (``failure`` says why, as the
    warning does).
    """

    value: str | None
    failure: str | None = None


def build_tnef_expansion(raw: bytes, outcome: TnefOutcome, reading: ParsedMessage) -> TnefExpansion:
    """The :class:`TnefExpansion` of a received note read as ``reading`` (the winmail.dat unwrapped,
    ``outcome`` what that did), whose stored MIME is ``raw``. Pure: it reads exactly what
    :func:`mark_tnef_expansion` reads from the item once ``create_item`` has stored ``reading``
    (the rows numbered by position in ``reading.attachments``, the native body type and body).
    """
    rows = reading.attachments
    record = _expansion_record(outcome, rows)

    def file_of(number: int) -> FileSpec | None:
        if not 0 <= number < len(rows):
            return None
        att = rows[number]
        return FileSpec(att.name, att.content_type, att.content or b"")

    body = (
        BodyPlan(html=(reading.native_body_type or 1) == 2, text=reading.native_body or "")
        if record["body"]
        else None
    )
    try:
        # (the expansion is not built to be counted: its length is added up from its plan, three
        # copies of the message fewer at the peak of a delivery)
        record["size"] = expanded_size(raw, _record_parts(record, file_of), body)
    except Exception as exc:
        return TnefExpansion(None, _why(exc))
    return TnefExpansion(json.dumps(record, separators=(",", ":")))


def add_tnef_expansion(item: Item, expansion: TnefExpansion) -> bool:
    """Leave ``expansion`` on the just-delivered ``item``: True when the record was stored, False
    (the stored MIME is then served as is) with the warning when it could not be built."""
    if expansion.value is None:
        logger.warning("TNEF expansion not recorded for mid=%s (%s)", item.mid, expansion.failure)
        return False
    item.properties.append(
        ItemProperty(prop_key=TNEF_MARKER, prop_type=_PT_UNICODE, value_text=expansion.value)
    )
    return True


def mark_tnef_expansion(
    item: Item, outcome: TnefOutcome, attachments: list[ParsedAttachment]
) -> bool:
    """Record on a just-delivered ``item`` that its winmail.dat was unwrapped, so the clients that
    read MIME get the expansion. ``attachments`` is the list the item's rows were created from, in
    order (row ``i`` is ``attachments[i]``). True when the record was stored; False (the stored MIME
    is then served as is) if the expansion cannot be built from the stored bytes.

    Delivery no longer calls this: it stores the record :func:`build_tnef_expansion` made before the
    transaction. ``reparse-mail`` does, for an item whose rows and body are not the delivery's.
    """
    raw = item.mime_blob
    if raw is None or not outcome.parts:
        return False
    record = _expansion_record(outcome, attachments)
    try:
        record["size"] = len(_expand(item, raw, record))
    except Exception as exc:
        return add_tnef_expansion(item, TnefExpansion(None, _why(exc)))
    return add_tnef_expansion(item, TnefExpansion(json.dumps(record, separators=(",", ":"))))
