"""EAS Email class serialization ([MS-ASEMAIL] + AirSyncBase body/attachments).

Projects a stored email :class:`~pyexchangeserver.store.models.Item` into the
``ApplicationData`` element a Sync response carries. Body handling honors the
client's BodyPreference (plain / HTML / MIME) and truncation; the raw MIME stays
authoritative and is served verbatim for Type 4 (MIME).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import mimetypes
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Literal

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

# Drafts-over-Sync composes a mime_blob then stores it by delivering into Drafts.
# delivery.py imports only content/store (never eas), so importing deliver here
# creates no cycle.
from ... import itemactions, outgoing, replystate
from ...compose import (
    IMPORTANCE_NAMES,
    MSG_IMPORTANCE,
    AttachedFiles,
    compose_rewritten_from_store,
    message_importance,
    served_mime,
)
from ...content import timefmt
from ...content.conversation import (
    conversation_guid,
    conversation_id_hex,
    root_index,
    thread_topic,
)
from ...content.globalobjid import encode_global_obj_id
from ...content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    HeaderLimits,
    MessageLimitError,
    RunsError,
    SkeletonMessage,
    parse_bytes,
    parse_skeleton,
)
from ...content.mime import (
    ParsedMessage,
    defang_headers,
    fit_addresses,
    format_address,
    parse_header_block,
    parse_message,
    straighten_headers,
)
from ...content.recurrence import WEEKLY, Recurrence, nth_week, parse_instant
from ...content.textconv import html_to_text, text_to_html
from ...delivery import PreparedDelivery, deliver, prepare_delivery, store_delivery
from ...meetinganswers import request_is_out_of_date
from ...meetings import own_addresses
from ...occurrences import INSTANCE_MASTER, message_instance_kind, stated_pattern
from ...outgoing import DraftSnapshot
from ...store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    touch_item,
    update_item,
)
from ...store.blobstore import Blob, Mime

# The category property key + type moved store-side (single source of truth) so
# the delivery-time rules engine stamps the SAME row without importing eas/.
from ...store.constants import CATEGORIES_KEY, PT_UNICODE
from ...store.constants import FLAG_KEY as FLAG_KEY
from ..protocol import version_at_least
from ..wbxml import Element
from .base import DataClass
from .datatypes import format_email_datetime, parse_int
from .timezone import utc_blob

logger = logging.getLogger(__name__)

AIRSYNC = "AirSync"
EMAIL = "Email"
EMAIL2 = "Email2"
CALENDAR = "Calendar"
TASKS = "Tasks"
BASE = "AirSyncBase"

#: ``PT_UNICODE``/``CATEGORIES_KEY``/``FLAG_KEY`` are re-imported above from
#: :mod:`pyexchangeserver.store.constants` (moved store-side for the rules
#: engine; single source of truth).
#: Property-bag key the delivery layer stores the derived MeetingMessageType under
#: ([MS-ASEMAIL] 2.2.2.47); restated verbatim in :mod:`pyexchangeserver.delivery`
#: (which does not import this package) and imported by ``ews.serializers``.
MEETING_MESSAGE_TYPE_KEY = "eas:Email2:MeetingMessageType"

MEETING_REQUEST_CLASS = "IPM.Schedule.Meeting.Request"
MEETING_CANCEL_CLASS = "IPM.Schedule.Meeting.Canceled"
# MeetingMessageType ([MS-ASEMAIL] 2.2.2.47): 1 = initial meeting request, 4 = outdated.
MEETING_MESSAGE_INITIAL = "1"
MEETING_MESSAGE_OUTDATED = "4"
# Recurrence JSON property key — same value as RECURRENCE_KEY in .calendar
# (redefined here because that module imports this one).
RECURRENCE_KEY = "eas:Calendar:_recurrence"

# Body types ([MS-ASAIRS] 2.2.2.22): 1 plain, 2 HTML, 3 RTF, 4 MIME.
BODY_PLAIN = 1
BODY_HTML = 2
BODY_MIME = 4


#: airsync:MIMESupport ([MS-ASCMD] 2.2.3.110): 0 never send MIME data, 1 MIME for S/MIME messages
#: only (a regular body for every other message), 2 MIME for all messages. Absent means 0.
MIME_NEVER = 0
MIME_SMIME_ONLY = 1
MIME_ALL = 2

#: airsync:MIMETruncation ([MS-ASCMD] 2.2.3.111) -> the most MIME bytes to send (``None``: all).
_MIME_TRUNCATION: dict[int, int | None] = {
    0: 0,
    1: 4096,
    2: 5120,
    3: 7168,
    4: 10240,
    5: 20480,
    6: 51200,
    7: 102400,
    8: None,
}


@dataclass(slots=True)
class BodyPreference:
    """One airsyncbase:BodyPreference of an Options block, with the block's MIME options.

    Build it with :func:`parse_body_preferences` from a request; a preference made by hand takes the
    protocol defaults (no MIME, no preview, truncation as given).
    """

    type: int
    truncation_size: int | None = None
    #: AirSyncBase AllOrNone ([MS-ASAIRS] 2.2.2.4): when 1 (TRUE) the server must
    #: not return a truncated body for this Type — if the data exceeds
    #: ``truncation_size`` it reports the item truncated but omits Data. ``None``
    #: is "not specified", which behaves as FALSE. Only the Sync/ItemOperations/
    #: Search request parsers that read this element populate it; today none do,
    #: so the flag is honored end-to-end only once a parser sets it.
    all_or_none: bool | None = None
    #: airsyncbase:Preview ([MS-ASAIRS] 2.2.2.35.4): the most characters (0-255) of plain-text
    #: preview the client wants beside the body; ``None``/0 asks for none.
    preview: int | None = None
    #: airsync:MIMESupport of the Options block this came in ([MS-ASCMD] 2.2.3.110): decides
    #: whether a Type 4 preference may be answered with MIME (:data:`MIME_NEVER` when absent).
    mime_support: int = MIME_NEVER
    #: airsync:MIMETruncation of the Options block ([MS-ASCMD] 2.2.3.111), ``None`` when absent.
    mime_truncation: int | None = None


def _option_int(options: Element, tag: str) -> int | None:
    element = options.find(tag)
    return parse_int(element.text) if element is not None else None


def parse_body_preferences(options: Element | None) -> list[BodyPreference]:
    """The body preferences one Options element (Sync, ItemOperations Fetch or Search) declares.

    The single parser for all three: every BodyPreference (a missing or non-numeric Type is
    skipped), each carrying the block's MIMESupport (default 0) and MIMETruncation. A second
    MIMESupport/MIMETruncation is "undefined" ([MS-ASCMD] 2.2.3.110.3) and answered without error:
    the first wins.
    """
    if options is None:
        return []
    mime_support = _option_int(options, "MIMESupport")
    if mime_support not in (MIME_SMIME_ONLY, MIME_ALL):
        mime_support = MIME_NEVER
    mime_truncation = _option_int(options, "MIMETruncation")
    if mime_truncation not in _MIME_TRUNCATION:
        mime_truncation = None
    prefs: list[BodyPreference] = []
    for pref in options.children:
        if pref.tag != "BodyPreference":
            continue
        type_el = pref.find("Type")
        body_type = parse_int(type_el.text) if type_el is not None else None
        if body_type is None:  # missing or non-numeric Type: skip this preference
            continue
        trunc = pref.find("TruncationSize")
        truncation = parse_int(trunc.text) if trunc is not None else None
        preview = pref.find("Preview")
        preview_size = parse_int(preview.text) if preview is not None else None
        prefs.append(
            BodyPreference(
                type=body_type,
                # (both are unsigned in the schema; a negative size must not slice from the end)
                truncation_size=max(truncation, 0) if truncation is not None else None,
                preview=min(max(preview_size, 0), 255) if preview_size is not None else None,
                mime_support=mime_support,
                mime_truncation=mime_truncation,
            )
        )
    return prefs


@dataclass(slots=True)
class BodyPartPreference:
    """One airsyncbase:BodyPartPreference of an Options block ([MS-ASAIRS] 2.2.2.11).

    It asks for the message part as ``airsyncbase:BodyPart`` (2.2.2.10) beside -- never instead of
    -- the ``Body`` a :class:`BodyPreference` asks for; the two lists are parsed and applied
    separately, so a request without a BodyPartPreference is served exactly as before. Only Type 2
    (HTML) is a valid part type here.
    """

    type: int = BODY_HTML
    #: TruncationSize in bytes; ``None`` (absent) returns the entire content ([MS-ASAIRS] R294).
    truncation_size: int | None = None
    #: AllOrNone (2.2.2.3.1): with a TruncationSize, a part that would be truncated is reported
    #: truncated and carries no Data. Ignored when TruncationSize is absent (R400).
    all_or_none: bool = False
    #: Preview (2.2.2.35.3): at most this many characters (0-255) of plain-text preview.
    preview: int | None = None


def parse_body_part_preferences(options: Element | None) -> list[BodyPartPreference]:
    """The BodyPartPreference elements of one Options element (Sync, ItemOperations or Search).

    Children are read by name, so the order the spec's own example uses (AllOrNone before
    TruncationSize) works as well as the schema's. A missing or non-numeric Type skips the
    preference; one explicit preference per Type -- the first wins.
    """
    if options is None:
        return []
    prefs: list[BodyPartPreference] = []
    seen: set[int] = set()
    for pref in options.children:
        if pref.tag != "BodyPartPreference":
            continue
        type_el = pref.find("Type")
        body_type = parse_int(type_el.text) if type_el is not None else None
        if body_type is None or body_type in seen:
            continue
        seen.add(body_type)
        trunc = pref.find("TruncationSize")
        truncation = parse_int(trunc.text) if trunc is not None else None
        preview = pref.find("Preview")
        preview_size = parse_int(preview.text) if preview is not None else None
        all_or_none = pref.find("AllOrNone")
        prefs.append(
            BodyPartPreference(
                type=body_type,
                truncation_size=max(truncation, 0) if truncation is not None else None,
                all_or_none=all_or_none is not None
                and (all_or_none.text or "").strip().lower() in ("1", "true"),
                preview=min(max(preview_size, 0), 255) if preview_size is not None else None,
            )
        )
    return prefs


def _recipients(item: Item, kind: RecipientType) -> list[Recipient]:
    return [r for r in item.recipients if r.recipient_type == kind]


#: Characters that make a display name an RFC 5322 quoted-string rather than a bare phrase. The
#: comma and semicolon matter most: an address list is joined with them ([MS-ASEMAIL] 2.2.2.79).
_NEEDS_QUOTES = re.compile(r'[,;<>()\[\]:@\\"]')


def _name_address(name: str, address: str) -> str:
    """``Name <address>`` (the name quoted when it holds specials), or the bare address."""
    if not name:
        return address
    if _NEEDS_QUOTES.search(name):
        name = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{name} <{address}>"


def _formatted(recipient: Recipient) -> str:
    return _name_address(recipient.display_name, recipient.email_address)


_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_SMIME_CONTENT_TYPE = re.compile(
    rb"^content-type:\s*(?:multipart/signed|application/(?:x-)?pkcs7-(?:mime|signature))",
    re.IGNORECASE | re.MULTILINE,
)


def _native_type(item: Item) -> int:
    """The type the stored body is in: HTML, or plain for everything else."""
    return BODY_HTML if (item.native_body_type or BODY_PLAIN) == BODY_HTML else BODY_PLAIN


def _body_as(item: Item, body_type: int) -> str:
    """The stored body converted to ``body_type`` (1 plain / 2 HTML), a body already in that
    format untouched. [MS-ASAIRS] 2.2.2.32: the server converts when the client's preference
    differs from the native format -- plain text is escaped and keeps its line breaks, HTML is
    reduced to its readable text."""
    stored = item.body or ""
    if not stored:
        return ""  # nothing to convert: an item with no text stays without a Body Data
    native_html = _native_type(item) == BODY_HTML
    if body_type == BODY_HTML:
        return stored if native_html else text_to_html(stored)
    return html_to_text(stored) if native_html else stored


def _is_smime(item: Item) -> bool:
    """Whether the message is S/MIME (signed or enveloped): what MIMESupport 1 sends as MIME."""
    if item.message_class.startswith("IPM.Note.SMIME"):
        return True
    # (the first 4 KiB, read from the row's header block and the start of its body: the message is
    # not loaded to look at them)
    start = Item.mime_blob.prefix(item, 4096)
    return bool(start and _SMIME_CONTENT_TYPE.search(start))


def _mime_allowed(item: Item, pref: BodyPreference) -> bool:
    """[MS-ASCMD] 2.2.3.110: MIME goes out when MIMESupport is 2, or 1 for an S/MIME message."""
    if pref.mime_support >= MIME_ALL:
        return True
    return pref.mime_support == MIME_SMIME_ONLY and _is_smime(item)


@dataclass(slots=True)
class _Chosen:
    """What :func:`_choose_body` decided to answer."""

    type: int
    #: The body in that type (MIME as raw bytes, text as str).
    content: str | bytes
    #: The preference whose truncation governs it (``None``: the request carried none).
    pref: BodyPreference | None
    #: The client asked for formats this message cannot be given (Type 4 without MIMESupport):
    #: the Body reports the native type and size and carries no Data.
    withheld: bool = False


def pick_preference(
    prefs: list[BodyPreference],
    native: int,
    servable: tuple[int, ...] = (BODY_PLAIN, BODY_HTML),
) -> BodyPreference | None:
    """The preference to answer among those whose Type the server can produce.

    [MS-ASAIRS] 2.2.2.3.2: the body is returned for the Type matching the item's native storage
    format when the client listed it; otherwise the first servable one in the client's order (the
    body is converted). ``None`` when the client listed nothing the server can produce.
    """
    by_type: dict[int, BodyPreference] = {}
    for pref in prefs:
        if pref.type in servable:
            by_type.setdefault(pref.type, pref)
    if native in by_type:
        return by_type[native]
    return next(iter(by_type.values()), None)


def _choose_body(item: Item, prefs: list[BodyPreference], *, mail: bool = True) -> _Chosen:
    """Pick the response body among the client's preferences.

    [MS-ASAIRS] 2.2.2.3.2: by default the body is returned in the type that matches the item's
    native storage format, converted ([MS-ASAIRS] 2.2.2.32) to the one asked for when that is not
    among the preferences. MIME (Type 4) is answered only when the Options' MIMESupport allows it
    for this message ([MS-ASCMD] 2.2.3.110) and only for mail: a calendar item, contact, task or
    note has no MIME, so a Type 4 preference there is skipped and the next one served -- the
    item's notes are never emptied because MIME was offered. RTF (Type 3) is not produced for
    mail or PIM bodies, so it is skipped too.
    """
    if not prefs:
        return _Chosen(BODY_PLAIN, _body_as(item, BODY_PLAIN), None)
    native = _native_type(item)
    mime = next((pref for pref in prefs if pref.type == BODY_MIME), None)
    if mail and mime is not None and _mime_allowed(item, mime):
        served = served_mime(item)
        if served is not None:
            return _Chosen(BODY_MIME, served, mime)
    chosen = pick_preference(prefs, native)
    if chosen is not None:
        return _Chosen(chosen.type, _body_as(item, chosen.type), chosen)
    # Nothing the client listed can be served. A mail message reports its native type and size
    # without Data (what Exchange answers a Type 4 request that MIMESupport does not allow,
    # MSASCMD_S08_TC08); anything else just gives its text.
    return _Chosen(native, _body_as(item, native), None, withheld=mail)


def _wire_bytes(content: str | bytes) -> bytes:
    """The body's on-the-wire byte run. AirSyncBase measures EstimatedDataSize and
    TruncationSize in *bytes* ([MS-ASAIRS] 2.2.2.20.1 / 2.2.2.40.2), so a text body
    is sized as UTF-8, not by its (UTF-16) character count. MIME (Type 4) is
    already a byte run and is measured as-is."""
    return content if isinstance(content, bytes) else content.encode("utf-8")


def _truncation_limit(chosen: _Chosen) -> int | None:
    """The most bytes of the body to send: the preference's TruncationSize and, for MIME, the
    Options' MIMETruncation ([MS-ASCMD] 2.2.3.111), whichever is smaller."""
    pref = chosen.pref
    if pref is None:
        return None
    limits = [pref.truncation_size] if pref.truncation_size is not None else []
    if chosen.type == BODY_MIME and pref.mime_truncation is not None:
        mime_limit = _MIME_TRUNCATION[pref.mime_truncation]
        if mime_limit is not None:
            limits.append(mime_limit)
    return min(limits) if limits else None


def _inline_mime_text(full: bytes, part: bytes) -> str | None:
    """``part`` (a prefix of the MIME ``full``) as the text of an inline WBXML string, or ``None``
    when only OPAQUE bytes can carry it.

    A WBXML string is UTF-8 text without XML-illegal control characters. 7-bit MIME qualifies
    byte for byte; 8-bit MIME qualifies when it is valid UTF-8 (the string then IS the bytes: the
    client's UTF-8 decode returns the original). Anything else -- a Latin-1 or GB2312 8-bit body,
    the ESC bytes of ISO-2022-JP -- would be altered by a string (decoded as Latin-1 and
    re-encoded, it is double-encoded; the controls are stripped), so it rides as OPAQUE.
    """
    try:
        text = full.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if _ILLEGAL_XML.search(text):
        return None
    return part.decode("utf-8", errors="ignore")


def _data_element(content: str | bytes, limit: int | None) -> Element | None:
    """The airsyncbase:Data of the (possibly truncated) body, ``None`` when there is nothing."""
    if isinstance(content, bytes):
        part = content if limit is None else content[:limit]
        if not part:
            return None
        # Body Data is a WBXML inline string where it can be, even for raw MIME (Type 4). The
        # Interop client's WBXML decoder wraps OPAQUE in a CDATA section and then strips that
        # wrapper before deserializing, so raw MIME carrying '<' (a numeric Message-ID
        # <17..@host>, an address <a@b>) would parse as markup and blow up the response
        # ([MS-ASCMD] S19_TC18/TC44); an inline string is XML-escaped by the decoder instead.
        text = _inline_mime_text(content, part)
        return (
            Element(BASE, "Data", text=text)
            if text is not None
            else Element(BASE, "Data", data=part)
        )
    if limit is None:
        return Element(BASE, "Data", text=content) if content else None
    # A byte cut may split a trailing multi-byte UTF-8 run in a text body;
    # that partial code point is dropped (what a client reconstructs too).
    text = content.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    return Element(BASE, "Data", text=text) if text else None


def _preview_text(item: Item, limit: int) -> str:
    """The plain-text preview of the message, at most ``limit`` characters."""
    preview = item.body_preview or " ".join(_body_as(item, BODY_PLAIN).split())
    return preview[:limit]


def _serialize_body(item: Item, prefs: list[BodyPreference], *, mail: bool = True) -> Element:
    chosen = _choose_body(item, prefs, mail=mail)
    raw = _wire_bytes(chosen.content)
    full_size = len(raw)
    limit = _truncation_limit(chosen)
    truncated = limit is not None and full_size > limit
    pref = chosen.pref

    body = Element(BASE, "Body")
    body.add(Element(BASE, "Type", text=str(chosen.type)))
    # EstimatedDataSize is the FULL (untruncated) body size in bytes, required in
    # the response whenever Truncated is TRUE (MS-ASAIRS_R402); we always emit it.
    body.add(Element(BASE, "EstimatedDataSize", text=str(full_size)))
    if chosen.withheld:
        body.add(Element(BASE, "Truncated", text="1" if full_size else "0"))
        return body
    body.add(Element(BASE, "Truncated", text="1" if truncated else "0"))
    if truncated and pref is not None and pref.all_or_none:
        # AllOrNone=1 with data exceeding TruncationSize: the item is still
        # reported truncated, but no partial Data is returned ([MS-ASAIRS]
        # 2.2.2.4, MS-ASAIRS_R376/R377). Body ends after Truncated.
        return body
    data = _data_element(chosen.content, limit if truncated else None)
    if data is not None:
        body.add(data)
    # Preview ([MS-ASAIRS] 2.2.2.35.1): the plain-text preview the client asked for, never beside
    # plain-text Data (the Data already is the text).
    if mail and pref is not None and pref.preview and not (chosen.type == BODY_PLAIN and data):
        preview = _preview_text(item, pref.preview)
        if preview:
            body.add(Element(BASE, "Preview", text=preview))
    return body


_STATUS_BODY_PART_OK = "1"


def _serialize_body_parts(item: Item, parts: Sequence[BodyPartPreference]) -> list[Element]:
    """The ``airsyncbase:BodyPart`` elements a request's BodyPartPreferences ask for.

    [MS-ASAIRS] 2.2.2.10: Status, Type, EstimatedDataSize, Truncated, Data, Preview, in that
    order. Only the HTML part (Type 2) is produced: the stored body converted to HTML when it is
    plain text, as a Body of Type 2 would be. Truncation is by bytes (``TruncationSize``);
    ``AllOrNone`` with a part that exceeds it reports the part truncated and sends no Data
    (R376/R377); without a TruncationSize the whole part goes whatever AllOrNone says (R294,
    R400). The Preview is the plain-text preview of the message, at most the characters asked.
    """
    out: list[Element] = []
    for pref in parts:
        if pref.type != BODY_HTML:
            continue
        content = _body_as(item, BODY_HTML)
        full_size = len(_wire_bytes(content))
        limit = pref.truncation_size
        truncated = limit is not None and full_size > limit
        part = Element(BASE, "BodyPart")
        part.add(Element(BASE, "Status", text=_STATUS_BODY_PART_OK))
        part.add(Element(BASE, "Type", text=str(pref.type)))
        part.add(Element(BASE, "EstimatedDataSize", text=str(full_size)))
        part.add(Element(BASE, "Truncated", text="1" if truncated else "0"))
        if not (truncated and pref.all_or_none):
            data = _data_element(content, limit if truncated else None)
            if data is not None:
                part.add(data)
        if pref.preview:
            preview = _preview_text(item, pref.preview)
            if preview:
                part.add(Element(BASE, "Preview", text=preview))
        out.append(part)
    return out


def attachment_file_reference(item: Item, attachment: Attachment) -> str:
    """The airsyncbase:FileReference of a stored attachment (``mid:ordinal``).

    One scheme for every surface that names an attachment to a device: the item's
    ``airsyncbase:Attachment`` list, the ClientId acknowledgement of a draft
    attachment Add, and the ItemOperations Fetch / draft attachment Delete that
    present it back.
    """
    return f"{item.mid}:{attachment.attach_number}"


def _attachment_method(attachment: Attachment) -> int:
    """airsyncbase:Method ([MS-ASAIRS] 2.2.2.31): 5 for an embedded message (a forwarded ``.eml``,
    whose ItemOperations Fetch still returns the message's bytes), else the stored method."""
    if attachment.content_type.lower() == "message/rfc822":
        return _ATTACH_METHOD_EMBEDDED_MESSAGE
    return int(attachment.method)


def _serialize_attachments(item: Item) -> Element:
    # No ContentType here: it is not a child of a server-sent Attachment
    # ([MS-ASAIRS] 2.2.2.2 — only the 16.x client Add carries it); clients
    # learn the type from the ItemOperations fetch Properties instead.
    attachments = Element(BASE, "Attachments")
    for att in item.attachments:
        node = attachments.add(Element(BASE, "Attachment"))
        node.add(Element(BASE, "DisplayName", text=att.name))
        node.add(Element(BASE, "FileReference", text=attachment_file_reference(item, att)))
        node.add(Element(BASE, "Method", text=str(_attachment_method(att))))
        node.add(Element(BASE, "EstimatedDataSize", text=str(att.size)))
        if att.content_id:
            node.add(Element(BASE, "ContentId", text=att.content_id))
        node.add(Element(BASE, "IsInline", text="1" if att.is_inline else "0"))
    return attachments


def _meeting_prop(item: Item, tag: str) -> str | None:
    key = f"eas:Calendar:{tag}"
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _meeting_message_type(item: Item) -> str:
    """The ``email2:MeetingMessageType`` value ([MS-ASEMAIL] 2.2.2.47).

    4 (outdated: "a newer meeting request or meeting update was received after this message")
    when the calendar copy it is about already stands at a later version of the meeting
    ([MS-OXOCAL] 3.1.5.2, :func:`~pyexchangeserver.delivery.meeting_message_is_out_of_date`) --
    Exchange marks the older message so, though the value is not change-tracked (a client already
    holding the message is not told). Otherwise the value the delivery layer derived and stored
    (1 = initial request, 2 = full update); unstored, per message class -- a cancellation emits
    ``"0"`` (2.2.2.47 defines no cancellation value; 0 = unspecified, and the request-path ``"1"``
    fallback must never leak onto a cancellation), any other meeting message falls back to ``"1"``
    (initial request).
    """
    if request_is_out_of_date(item):
        return MEETING_MESSAGE_OUTDATED
    stored = _property_text(item, MEETING_MESSAGE_TYPE_KEY)
    if stored is not None:
        return stored
    if item.message_class == MEETING_CANCEL_CLASS:
        return "0"
    return MEETING_MESSAGE_INITIAL


#: The ``email:Recurrence`` children in Email.xsd order ([MS-ASEMAIL] 2.2.2.60): not the Calendar
#: namespace's -- Until before Occurrences, the week / day / month fields in another order -- and
#: the last three are Email2 elements.
_EMAIL_RECURRENCE_FIELDS: tuple[tuple[str, str, str], ...] = (
    (EMAIL, "Type", "type"),
    (EMAIL, "Interval", "interval"),
    (EMAIL, "Until", "until"),
    (EMAIL, "Occurrences", "occurrences"),
    (EMAIL, "WeekOfMonth", "week_of_month"),
    (EMAIL, "DayOfMonth", "day_of_month"),
    (EMAIL, "DayOfWeek", "day_of_week"),
    (EMAIL, "MonthOfYear", "month_of_year"),
    (EMAIL2, "CalendarType", "calendar_type"),
    (EMAIL2, "IsLeapMonth", "is_leap_month"),
    (EMAIL2, "FirstDayOfWeek", "first_day_of_week"),
)
#: The Types whose Recurrence carries a CalendarType ([MS-ASCAL] 2.2.2.10): monthly, monthly-nth,
#: yearly, yearly-nth; 0 is the Gregorian-based default.
_CALENDAR_TYPE_PATTERNS = frozenset({2, 3, 5, 6})


def _serialize_recurrences(rec: Recurrence) -> Element:
    """``email:Recurrences`` ([MS-ASEMAIL] 2.2.2.62): the series pattern of a meeting request,
    the same stored model the Calendar class serves as ``calendar:Recurrence``. Occurrences and
    Until are mutually exclusive (the count wins, [MS-ASCAL] 3.2.5.3); a weekly pattern carries
    FirstDayOfWeek (Sunday unless it says) and a monthly or yearly one its CalendarType."""
    recurrence = Element(EMAIL, "Recurrence")
    for namespace, tag, attr in _EMAIL_RECURRENCE_FIELDS:
        value = getattr(rec, attr)
        if tag == "FirstDayOfWeek" and value is None and rec.type == WEEKLY:
            value = 0
        if tag == "WeekOfMonth" and value is None:
            value = nth_week(rec)
        if tag == "CalendarType" and value is None and rec.type in _CALENDAR_TYPE_PATTERNS:
            value = 0
        if tag == "Until" and rec.occurrences is not None:
            continue
        if value is not None:
            recurrence.add(Element(namespace, tag, text=str(value)))
    recurrences = Element(EMAIL, "Recurrences")
    recurrences.add(recurrence)
    return recurrences


def _organizer_text(item: Item) -> str | None:
    """``email:Organizer``: the organizer as the sender is named in ``email:From`` -- ``Name
    <address>`` where the invitation gave a name (the [MS-ASEMAIL] 4.1.5 samples), the bare address
    where it gave none."""
    address = _meeting_prop(item, "OrganizerEmail")
    if address is None:
        return None
    return _name_address(_meeting_prop(item, "OrganizerName") or "", address)


#: ``email:Reminder`` is an xs:unsignedShort of seconds ([MS-ASEMAIL] 2.2.2.63); the longest alert
#: it can carry is a little under eighteen hours.
_MAX_EMAIL_REMINDER = 65535


def _reminder_seconds(item: Item) -> int | None:
    """The alert the invitation carried (stored as minutes before the start) in the seconds
    ``email:Reminder`` counts; None when it carried none or it is longer than the element can hold
    (a wrong alert would be worse than none -- the calendar copy has the real one)."""
    text = (_meeting_prop(item, "Reminder") or "").strip()
    if not text.isdigit():
        return None
    seconds = int(text) * 60
    return seconds if seconds <= _MAX_EMAIL_REMINDER else None


def _serialize_meeting_request(item: Item, protocol_version: str | None = None) -> Element:
    """Build the ``email:MeetingRequest`` element ([MS-ASEMAIL] 2.2.2.48).

    Populated from the Calendar properties stashed on the request item at delivery.
    ``GlobalObjId`` is the base64 of the [MS-OXOCAL] Global Object ID — the value a
    client uses to correlate this invite with its calendar copy and any updates. What kind of
    meeting it is says ``InstanceType`` (0 single, 1 series, 2 / 3 / 4 one occurrence, an exception
    or an orphan, :func:`~pyexchangeserver.occurrences.message_instance_kind`); a series carries
    its ``Recurrences``, a message about one occurrence its ``RecurrenceId`` ("the server MUST
    include this element ... to indicate a single instance exception", 2.2.2.61). The invitation's
    alert (``Reminder``, in seconds), privacy class (``Sensitivity``) and intended busy status
    (``BusyStatus``) ride too, and whether the organizer allows counter-proposals.

    The shape depends on the protocol version ([MS-ASEMAIL] 2.2.2.48). Before 16.0 the block
    carries ``email:Location`` and ``email:GlobalObjId``, with ``email2:MeetingMessageType`` and
    ``calendar:UID`` beside it on the item. At 16.0 and 16.1 "the calendar:UID element is used
    instead of the email:GlobalObjId element; the airsyncbase:Location element is used instead
    of the email:Location element": ``DisallowNewTimeProposal``, ``MeetingMessageType`` and the
    required ``calendar:UID`` close the block (Email.xsd's second ``xs:choice`` branch), and
    GlobalObjId is not sent. ``None`` means the server's own version (16.1).
    """
    sixteen = version_at_least(protocol_version, "16.0")
    mr = Element(EMAIL, "MeetingRequest")
    mr.add(Element(EMAIL, "AllDayEvent", text=_meeting_prop(item, "AllDayEvent") or "0"))
    # Email.xsd sequence order is AllDayEvent, StartTime, DtStamp, EndTime; all
    # three times are xs:dateTime (extended yyyy-MM-ddTHH:mm:ss.fffZ), NOT the
    # compact calendar form the properties are stashed in.
    start = _meeting_prop(item, "StartTime")
    end = _meeting_prop(item, "EndTime")
    if start is not None:
        mr.add(Element(EMAIL, "StartTime", text=_compact_to_xsd(start)))
    # DtStamp: when the organizer last stamped the meeting (the invitation's DTSTAMP); a message
    # that carries none is stamped by when it arrived.
    stamp = parse_instant(_meeting_prop(item, "_dtstamp"))
    if stamp is not None:
        mr.add(Element(EMAIL, "DtStamp", text=format_email_datetime(stamp)))
    elif item.date_received is not None:
        mr.add(Element(EMAIL, "DtStamp", text=format_email_datetime(item.date_received)))
    if end is not None:
        mr.add(Element(EMAIL, "EndTime", text=_compact_to_xsd(end)))
    # InstanceType ([MS-ASEMAIL] 2.2.2.39).
    kind = message_instance_kind(item)
    mr.add(Element(EMAIL, "InstanceType", text=str(kind)))
    location = _meeting_prop(item, "Location")
    if location is not None:
        if sixteen:
            loc = Element("AirSyncBase", "Location")
            if location:
                loc.add(Element("AirSyncBase", "DisplayName", text=location))
            mr.add(loc)
        else:
            mr.add(Element(EMAIL, "Location", text=location))
    organizer = _organizer_text(item)
    if organizer is not None:
        mr.add(Element(EMAIL, "Organizer", text=organizer))
    # A message about ONE occurrence says which: where the pattern put it, as an xs:dateTime.
    instance = _meeting_prop(item, "RecurrenceId")
    if instance is not None and parse_instant(instance) is not None:
        mr.add(Element(EMAIL, "RecurrenceId", text=_compact_to_xsd(instance)))
    reminder = _reminder_seconds(item)
    if reminder is not None:
        mr.add(Element(EMAIL, "Reminder", text=str(reminder)))
    # Email.xsd tail order (after Organizer/RecurrenceId/Reminder): ResponseRequested,
    # Recurrences, Sensitivity, BusyStatus, TimeZone, GlobalObjId, DisallowNewTimeProposal.
    mr.add(
        Element(EMAIL, "ResponseRequested", text=_meeting_prop(item, "ResponseRequested") or "1")
    )
    series = _property_text(item, RECURRENCE_KEY)
    if kind == INSTANCE_MASTER and series:
        try:
            mr.add(_serialize_recurrences(stated_pattern(item, series)))
        except (ValueError, TypeError):
            logger.warning("meeting request %s carries an unreadable recurrence", item.id)
    sensitivity = _meeting_prop(item, "Sensitivity") or ""
    mr.add(Element(EMAIL, "Sensitivity", text=sensitivity if sensitivity.isdigit() else "0"))
    busy = _meeting_prop(item, "IntendedBusyStatus") or ""
    mr.add(Element(EMAIL, "BusyStatus", text=busy if busy.isdigit() else "2"))
    # TimeZone is a required child ([MS-ASEMAIL] 2.2.2.78); times are compact UTC. The blob
    # is the zone the invite's TZID named (stored at delivery) — the UTC blob when it named
    # none — so the client interprets a recurring request in the organizer's zone.
    mr.add(Element(EMAIL, "TimeZone", text=_meeting_prop(item, "Timezone") or utc_blob()))
    uid = _meeting_prop(item, "UID")
    # Whether the attendee may propose another time (2.2.2.27: 0, the default, allows).
    disallowed = _meeting_prop(item, "DisallowNewTimeProposal") == "1"
    if sixteen:
        mr.add(Element(EMAIL, "DisallowNewTimeProposal", text="1" if disallowed else "0"))
        mr.add(Element(EMAIL2, "MeetingMessageType", text=_meeting_message_type(item)))
        if uid is not None:
            mr.add(Element(CALENDAR, "UID", text=uid))
    elif uid is not None:
        goid = base64.b64encode(encode_global_obj_id(uid)).decode("ascii")
        mr.add(Element(EMAIL, "GlobalObjId", text=goid))
        mr.add(Element(EMAIL, "DisallowNewTimeProposal", text="1" if disallowed else "0"))
    return mr


def _compact(value: datetime) -> str:
    return timefmt.strftime(value, "%Y%m%dT%H%M%SZ")


def _compact_to_xsd(compact: str) -> str:
    """Convert a compact EAS dateTime (yyyyMMddTHHmmssZ) to the xs:dateTime
    extended form (yyyy-MM-ddTHH:mm:ss.fffZ) the Email.xsd requires. Passes a
    value that is already extended (contains a '-') through unchanged."""
    if "-" in compact:
        return compact
    try:
        parsed = datetime.strptime(compact, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return compact
    return format_email_datetime(parsed)


def _property_text(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _stored_categories(item: Item) -> list[str]:
    raw = _property_text(item, CATEGORIES_KEY)
    return json.loads(raw) if raw else []


def _stored_flag(item: Item) -> dict[str, str]:
    return itemactions.flag_bag(_property_text(item, FLAG_KEY)) or {}


def _stable_guid(item: Item) -> bytes:
    """A deterministic 16-byte identity for the message, used to synthesize the
    conversation fields when the store carries no real thread state.

    The seed rule (internet_message_id -> conversation_id -> mid) is the shared
    contract delivery's tier-1 inherit reproduces so a reply to a pre-fix parent
    inherits the very id the parent has been serializing all along; the byte
    derivation lives in :mod:`...content.conversation`.
    """
    seed = item.internet_message_id or item.conversation_id or str(item.mid)
    return conversation_guid(seed)


def _conversation_index_value(item: Item) -> str:
    """The email2:ConversationIndex string ([MS-ASEMAIL] 2.2.2.20).

    Returns the stored PidTagConversationIndex when present. Otherwise a
    schema-valid 22-byte header ([MS-OXOMSG] 2.2.1.3) synthesized deterministically
    from the message — we may hold no thread state, but the element is required in
    every server response (R350) and a given item must always report the same value.
    """
    if item.conversation_index:
        return base64.b64encode(item.conversation_index).decode("ascii")
    when = item.date_received or item.created_at
    return base64.b64encode(root_index(_stable_guid(item), when)).decode("ascii")


def _conversation_id_value(item: Item) -> str:
    """The email2:ConversationId string ([MS-ASEMAIL] 2.2.2.19), from the store
    when known, else a deterministic GUID derived from the message."""
    return item.conversation_id or conversation_id_hex(_stable_guid(item))


def _conversation_index_bytes(item: Item) -> bytes:
    """The wire bytes for email2:ConversationIndex.

    [MS-ASEMAIL] 2.2.2.20 types ConversationIndex as ``Bytes`` ([MS-ASDTYPE]
    2.6) — it MUST ride the wire as WBXML OPAQUE (0xC3), never as an inline
    STR_I string. An iOS client that receives it (or ConversationId) as text
    fails to parse the item and the whole Sync response is rejected, which is
    why every email in the collection disappeared client-side. Same value
    :func:`_conversation_index_value` base64-encodes for callers that need the
    string form (e.g. EWS); decoded back here so the two never drift.
    """
    return base64.b64decode(_conversation_index_value(item))


def _conversation_id_bytes(item: Item) -> bytes:
    """The wire bytes for email2:ConversationId — see
    :func:`_conversation_index_bytes` for why this MUST be WBXML OPAQUE, not
    inline text. Same 16-byte GUID :func:`_conversation_id_value` renders as
    hex text.

    Mirrors the EWS analogue's guard (``ews.serializers._conversation_id_guid``):
    a stored ``conversation_id`` that fails to decode as hex, or that decodes to
    anything other than 16 bytes, would otherwise raise ValueError (aborting the
    ENTIRE Sync response — total inbox loss) or emit a wrong-length
    ConversationId that iOS rejects. Either failure falls back to the same
    16-byte stable guid the serializer already uses for a missing
    conversation_id.
    """
    try:
        raw = bytes.fromhex(_conversation_id_value(item))
    except ValueError:
        raw = b""
    return raw if len(raw) == 16 else _stable_guid(item)


#: The children of email:Flag in [MS-ASEMAIL] 2.2.2.34 order, as (namespace, tag): the stored bag
#: ``FLAG_KEY`` holds each present one under its tag name.
_FLAG_CHILDREN: tuple[tuple[str, str], ...] = (
    (TASKS, "Subject"),
    (EMAIL, "Status"),
    (EMAIL, "FlagType"),
    (TASKS, "DateCompleted"),
    (EMAIL, "CompleteTime"),
    (TASKS, "StartDate"),
    (TASKS, "DueDate"),
    (TASKS, "UtcStartDate"),
    (TASKS, "UtcDueDate"),
    (TASKS, "ReminderSet"),
    (TASKS, "ReminderTime"),
    (TASKS, "OrdinalDate"),
    (TASKS, "SubOrdinalDate"),
)


def _serialize_flag(item: Item) -> Element:
    """Build the email:Flag element ([MS-ASEMAIL] 2.2.2.34).

    An empty container is emitted when no follow-up flag is set — Exchange
    always includes ``<Flag/>`` in that case (R439). A stored flag is projected
    with every child it holds (up to the thirteen the schema allows: Status,
    FlagType, the completion times, the start/due dates and their UTC twins,
    the reminder, the ordinal dates and the flag's subject); the Tasks-namespaced
    ones are ``tasks:`` refs. A flag written with only local ``StartDate``/``DueDate`` (the
    EWS side stores UTC instants) gets the UTC twins the schema pairs them with.
    """
    flag = Element(EMAIL, "Flag")
    stored = _stored_flag(item)
    for ns, tag in _FLAG_CHILDREN:
        value = stored.get(tag)
        if value is None and tag in ("UtcStartDate", "UtcDueDate"):
            local = stored.get(tag.replace("Utc", ""))
            value = local if local is not None and local.endswith("Z") else None
        if value is not None:
            flag.add(Element(ns, tag, text=value))
    return flag


def _set_property(item: Item, key: str, value: str) -> None:
    row = next((p for p in item.properties if p.prop_key == key), None)
    if row is not None:
        row.value_text = value
    else:
        item.properties.append(ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value))


def _remove_property(item: Item, key: str) -> None:
    row = next((p for p in item.properties if p.prop_key == key), None)
    if row is not None:
        item.properties.remove(row)


def _apply_categories(item: Item, categories_el: Element) -> None:
    """A Change carrying a Categories element replaces the whole set: a populated
    container sets it, an empty one clears it ([MS-ASEMAIL] 2.2.2.9 / R318/R319).
    An omitted Categories (this helper not called) preserves the set (R320)."""
    names = [c.text or "" for c in categories_el.children if c.tag == "Category"]
    if names:
        _set_property(item, CATEGORIES_KEY, json.dumps(names))
    else:
        _remove_property(item, CATEGORIES_KEY)


def _apply_flag(item: Item, flag_el: Element) -> None:
    """A Change carrying a Flag element replaces the flag ([MS-ASEMAIL] 2.2.2.27).

    An empty Flag or a Flag whose Status is 0 clears it (S03 clear cases); any
    other Flag stores the recognized follow-up fields verbatim so they round-trip.
    """
    status = flag_el.find("Status")
    if not flag_el.children or (status is not None and status.text == "0"):
        _remove_property(item, FLAG_KEY)
        return
    fields = {tag: el.text for _ns, tag in _FLAG_CHILDREN if (el := flag_el.find(tag)) is not None}
    _set_property(item, FLAG_KEY, json.dumps({k: v for k, v in fields.items() if v is not None}))


def _is_sent_folder(item: Item) -> bool:
    """The item lives in the Sent Items folder."""
    folder = item.folder
    return folder is not None and folder.special_role == SpecialFolder.SENT.value


def _is_draft_folder(item: Item) -> bool:
    """The item lives in the Drafts folder."""
    folder = item.folder
    return folder is not None and folder.special_role == SpecialFolder.DRAFTS.value


def _bcc_visible(item: Item) -> bool:
    """Whether email2:Bcc is projected to the wire — the composer's own copy only.

    Bcc rides Sent Items (the sent copy) and Drafts (the composer editing a draft
    sees their own Bcc); recipients must never learn a message's Bcc list, so an
    Inbox/received copy omits it even when a BCC recipient row survived.
    """
    return _is_sent_folder(item) or _is_draft_folder(item)


_UTF8_CODE_PAGE = 65001


def importance_of(item: Item) -> int:
    """The item's importance (0 low / 1 normal / 2 high), as the first of these says it:

    1. the name a client SET (EWS ``t:Importance``, the draft Add/Change: ``ews:msg:Importance``);
    2. the stored PidTagImportance (a received meeting message, a draft from a device);
    3. what the stored MIME's own headers state (``Importance`` / ``X-Priority`` / ``Priority`` /
       ``X-MSMail-Priority``, the same reading EWS ``t:Importance`` makes), else normal.

    Reading the headers at serve time, not only at delivery, is what keeps mail that arrived
    before this reading existed consistent with EWS without a backfill ([MS-ASEMAIL] 2.2.2.38,
    [MS-OXCMAIL] 2.1.3.2.7)."""
    named = _property_text(item, MSG_IMPORTANCE)
    if named in IMPORTANCE_NAMES:
        return IMPORTANCE_NAMES.index(named)
    stored = _property_text(item, IMPORTANCE_KEY)
    if (stored or "").strip() in _IMPORTANCES:
        return _IMPORTANCES[(stored or "").strip()]
    return IMPORTANCE_NAMES.index(message_importance(item))


def _content_class(item: Item) -> str:
    """email:ContentClass ([MS-ASEMAIL] 2.2.2.20): ``urn:content-classes:message`` for mail, and
    ``urn:content-classes:calendarmessage`` for a meeting request, response or cancellation
    (the [MS-ASEMAIL] 4.x meeting-request sample)."""
    if item.message_class.startswith("IPM.Schedule.Meeting"):
        return "urn:content-classes:calendarmessage"
    return "urn:content-classes:message"


def _populate_email(
    app: Element,
    item: Item,
    prefs: list[BodyPreference],
    protocol_version: str | None = None,
    body_parts: Sequence[BodyPartPreference] = (),
) -> None:
    orig = _recipients(item, RecipientType.ORIG)
    sender_role = _recipients(item, RecipientType.SENDER)
    to = _recipients(item, RecipientType.TO)
    cc = _recipients(item, RecipientType.CC)
    bcc = _recipients(item, RecipientType.BCC)
    reply_to = _recipients(item, RecipientType.REPLY_TO)
    if orig:
        app.add(Element(EMAIL, "From", text=_formatted(orig[0])))
    # email2:Sender ([MS-ASEMAIL] 2.2.2.68) carries the submitting identity only
    # for send-on-behalf mail — a Sender distinct from From (PidTagSender* vs
    # PidTagSentRepresenting*). The store only records a SENDER role when the two
    # differ, but guard for identity anyway so an equal pair is never emitted.
    # Applicable in protocol versions 14.1/16.0/16.1; both advertised versions
    # (16.0, 16.1 — SUPPORTED_VERSIONS) include it, so no version gate is needed.
    if sender_role and (not orig or sender_role[0].email_address != orig[0].email_address):
        app.add(Element(EMAIL2, "Sender", text=_formatted(sender_role[0])))
    # Address lists: To/Cc are "separated by commas" ([MS-ASEMAIL] 2.2.2.79 / 2.2.2.18); Bcc
    # (2.2.2.9) names no separator and is the same kind of list. DisplayTo (2.2.2.29) and ReplyTo
    # (2.2.2.66) are the two the spec separates with semi-colons.
    if to:
        app.add(Element(EMAIL, "To", text=", ".join(_formatted(r) for r in to)))
    # email:DisplayTo ([MS-ASEMAIL] 2.2.2.29) and ThreadTopic (2.2.2.77) ride every message
    # Exchange serves (the 4.x samples), a message with no To included.
    app.add(
        Element(EMAIL, "DisplayTo", text="; ".join(r.display_name or r.email_address for r in to))
    )
    app.add(Element(EMAIL, "ThreadTopic", text=thread_topic(item.subject)))
    if cc:
        app.add(Element(EMAIL, "Cc", text=", ".join(_formatted(r) for r in cc)))
    # email2:Bcc ([MS-ASEMAIL] 2.2.2.7) — composer's own copy only (Sent or
    # Drafts; see _bcc_visible). Added in protocol version 16.0; both advertised
    # versions (16.0, 16.1) include it, so it stays schema-valid without a gate.
    if bcc and _bcc_visible(item):
        app.add(Element(EMAIL2, "Bcc", text=", ".join(_formatted(r) for r in bcc)))
    app.add(Element(EMAIL, "Subject", text=item.subject))
    # email:ReplyTo ([MS-ASEMAIL] 2.2.2.66): where the message's replies are addressed by default
    # (a mailing list, say); iOS addresses its reply composer from it. Stored as REPLY_TO rows.
    if reply_to:
        app.add(Element(EMAIL, "ReplyTo", text="; ".join(_formatted(r) for r in reply_to)))
    if item.date_received is not None:
        app.add(Element(EMAIL, "DateReceived", text=format_email_datetime(item.date_received)))
    app.add(Element(EMAIL, "Importance", text=str(importance_of(item))))
    app.add(Element(EMAIL, "Read", text="1" if item.is_read else "0"))
    app.add(Element(EMAIL, "MessageClass", text=item.message_class))
    # email2:IsDraft ([MS-ASEMAIL] 2.2.2.40): emitted "1" ONLY on a Drafts-role
    # item. Deliberately never emitted (not even "0") elsewhere — that keeps zero
    # exposure to the enabled non-Drafts MS-ASEMAIL/MS-ASCMD email cases.
    if _is_draft_folder(item):
        app.add(Element(EMAIL2, "IsDraft", text="1"))
    # A delivered cancellation (IPM.Schedule.Meeting.Canceled, stored by delivery's
    # CANCEL branch) carries the same MeetingRequest block so iOS can correlate off
    # GlobalObjId and strike the meeting ([MS-ASEMAIL] 2.2.2.48). The check is an
    # explicit two-class test, NOT the shared "IPM.Schedule.Meeting" prefix — that
    # would sweep the IPM.Schedule.Meeting.Resp.* response classes into carrying a
    # MeetingRequest block they must not have.
    if item.message_class.startswith(MEETING_REQUEST_CLASS) or (
        item.message_class == MEETING_CANCEL_CLASS
    ):
        app.add(_serialize_meeting_request(item, protocol_version))
        if not version_at_least(protocol_version, "16.0"):
            # Before 16.0 MeetingMessageType and calendar:UID ride beside the block; from 16.0
            # they are children of it ([MS-ASEMAIL] 2.2.2.47/2.2.2.48).
            app.add(Element(EMAIL2, "MeetingMessageType", text=_meeting_message_type(item)))
            uid = _meeting_prop(item, "UID")
            if uid is not None:
                app.add(Element(CALENDAR, "UID", text=uid))
    # InternetCPID ([MS-ASEMAIL] 2.2.2.40, "required"): the stored code page when there is one,
    # else UTF-8 -- the text this server serves is UTF-8 whatever the message's own charset.
    # (A charset-name -> code-page table is declined.)
    cpid = item.internet_cpid if item.internet_cpid is not None else _UTF8_CODE_PAGE
    app.add(Element(EMAIL, "InternetCPID", text=str(cpid)))
    app.add(Element(EMAIL, "ContentClass", text=_content_class(item)))
    # Categories: an empty container when the message carries none (R318),
    # populated otherwise ([MS-ASEMAIL] 2.2.2.9). Order among these top-level
    # Email/Email2 children is free (Email.xsd AllProps is an xs:choice).
    categories = app.add(Element(EMAIL, "Categories"))
    for name in _stored_categories(item):
        categories.add(Element(EMAIL, "Category", text=name))
    app.add(_serialize_flag(item))
    # email2:ConversationIndex is required in every 14.0+ email response (R350);
    # ConversationId accompanies it. Both are synthesized when the store has no
    # real thread state (see helpers). Both are Bytes ([MS-ASDTYPE] 2.6) and MUST
    # be emitted as WBXML OPAQUE (data=), never inline STR_I text (see
    # _conversation_index_bytes) — an iOS client rejects the whole item otherwise.
    app.add(Element(EMAIL2, "ConversationId", data=_conversation_id_bytes(item)))
    app.add(Element(EMAIL2, "ConversationIndex", data=_conversation_index_bytes(item)))
    # email2:LastVerbExecuted / LastVerbExecutionTime ([MS-ASEMAIL] 2.2.2.44 / 2.2.2.45, 14.0+):
    # the reply state the client draws its replied / forwarded arrow from; only a message that
    # has one carries them.
    reply_state = replystate.eas_state(item)
    if reply_state is not None:
        app.add(Element(EMAIL2, "LastVerbExecuted", text=str(reply_state[0])))
        if reply_state[1] is not None:
            app.add(
                Element(EMAIL2, "LastVerbExecutionTime", text=format_email_datetime(reply_state[1]))
            )

    app.add(_serialize_body(item, prefs))
    for part in _serialize_body_parts(item, body_parts):
        app.add(part)
    app.add(Element(BASE, "NativeBodyType", text=str(item.native_body_type or BODY_PLAIN)))
    if item.attachments:
        app.add(_serialize_attachments(item))


def serialize_email(
    item: Item,
    prefs: list[BodyPreference],
    protocol_version: str | None = None,
    body_parts: Sequence[BodyPartPreference] = (),
) -> Element:
    """Serialize an email item into an ``AirSync:ApplicationData`` element.

    ``protocol_version`` shapes ``email:MeetingRequest`` (see :func:`_serialize_meeting_request`);
    ``None`` is the server's own version. The server accepts only 16.0 and 16.1, so every served
    message takes the 16.x shape; the pre-16.0 shape stays for callers that name an older version.
    """
    app = Element(AIRSYNC, "ApplicationData")
    _populate_email(app, item, prefs, protocol_version, body_parts)
    return app


def serialize_for_request(
    data_class: DataClass,
    item: Item,
    prefs: list[BodyPreference],
    body_parts: Sequence[BodyPartPreference] = (),
) -> Element:
    """``data_class.serialize(item, prefs)``, plus the BodyPart elements a request's
    BodyPartPreferences ask for when the class is the email one. With no body-part preferences
    this is exactly the plain two-argument call every other class gets."""
    if body_parts and isinstance(data_class, EmailClass):
        return data_class.serialize(item, prefs, body_parts=body_parts)
    return data_class.serialize(item, prefs)


def serialize_email_properties(
    item: Item,
    prefs: list[BodyPreference],
    protocol_version: str | None = None,
    body_parts: Sequence[BodyPartPreference] = (),
) -> Element:
    """Serialize an email item into an ``ItemOperations:Properties`` element."""
    properties = Element("ItemOperations", "Properties")
    _populate_email(properties, item, prefs, protocol_version, body_parts)
    return properties


# Body types of a draft's own text ([MS-ASAIRS] 2.2.2.22): plain (1) or HTML (2). A draft whose
# airsyncbase:Body is MIME (4) is the whole message -- see :func:`_mime_draft`; RTF (3) is refused.
_DRAFT_BODY_TYPES = frozenset({BODY_PLAIN, BODY_HTML})

#: The message's importance as MAPI keeps it (PidTagImportance, [MS-OXCMSG] 2.2.1.11): 0 low,
#: 1 normal, 2 high -- the values email:Importance ([MS-ASEMAIL] 2.2.2.38) carries. Stored only
#: when it is not normal, so the large majority of messages carry no row.
IMPORTANCE_KEY = "tag:0x0017"
PT_LONG = 0x3
IMPORTANCE_NORMAL = 1
_IMPORTANCES = {"0": 0, "1": 1, "2": 2}
#: What the Importance / X-Priority headers of a message carry, by importance.
_IMPORTANCE_HEADERS = {0: ("low", "5 (Lowest)"), 2: ("high", "1 (Highest)")}

#: Characters that must never survive into a MIME header from client-controlled
#: WBXML — a client trying to smuggle extra headers through a draft compose.
_HEADER_INJECTION_CHARS = ("\r", "\n", "\x00")


def _has_header_injection(value: str) -> bool:
    return any(ch in value for ch in _HEADER_INJECTION_CHARS)


def _valid_addr_spec(address: str) -> bool:
    """A basic addr-spec sanity check (exactly one ``@``, non-empty local and
    domain parts, no whitespace or control chars) — defense in depth beside the
    header-injection reject, since parsed addresses flow into MIME headers."""
    if not address or _has_header_injection(address) or any(c.isspace() for c in address):
        return False
    local, sep, domain = address.partition("@")
    return bool(sep and local and domain) and "@" not in domain


#: The entries of a list of addresses: what stands between its commas, but for those in quotes.
_ENTRIES = re.compile(r'(?:[^",]|"(?:[^"\\]|\\.)*"?)+')


def _parse_addresses(
    app_data: Element, tag: str, held: Sequence[Recipient] = ()
) -> list[tuple[str, str]] | None:
    """Parse an EAS formatted-address element (email:To/Cc, email2:Bcc): a
    comma-separated list of formatted addresses ([MS-ASEMAIL] 2.2.2.79 — the
    separator :func:`_populate_email` emits). A ``;`` between addresses is also
    accepted: the text is split on ``;`` first and each piece then on commas, so
    a quoted display name holding a comma (``"Doe, John" <j@x>``) survives but
    one holding a ``;`` is cut in two and rejected. Returns the (display_name,
    address) pairs, or ``None`` if any display name carries a header-injection
    char or any address fails addr-spec sanity.

    ``held`` are the recipients the draft has. Somebody may have been typed there who has no
    address yet ("Ben"): the device was given that entry, and may give it back."""
    el = app_data.find(tag)
    if el is None or not el.text:
        return []
    known = {
        _formatted(r): (r.display_name, r.email_address)
        for r in held
        if not _valid_addr_spec(r.email_address)
    }
    pairs: list[tuple[str, str]] = []
    for fragment in el.text.split(";"):
        stripped = fragment.strip()
        if not stripped:
            continue
        for entry in _ENTRIES.findall(stripped) if known else [stripped]:
            if entry.strip() in known:
                pairs.append(known[entry.strip()])
                continue
            for name, address in getaddresses([entry]):
                if _has_header_injection(name) or not _valid_addr_spec(address):
                    return None
                pairs.append((name, address))
    return pairs


def _parse_draft_body(app_data: Element) -> tuple[int, str] | None:
    """Parse a draft's airsyncbase:Body: returns (native_body_type, text) for a
    plain/HTML body (absent Body -> empty plain), or ``None`` for an unsupported
    Type 3 (RTF) / 4 (MIME)."""
    body_el = app_data.find("Body")
    if body_el is None:
        return BODY_PLAIN, ""
    type_el = body_el.find("Type")
    native = parse_int(type_el.text, BODY_PLAIN) if type_el is not None else BODY_PLAIN
    if native not in _DRAFT_BODY_TYPES:
        return None
    data_el = body_el.find("Data")
    if data_el is None:
        return native, ""
    text = data_el.text
    if text is None and data_el.data is not None:
        text = data_el.data.decode("utf-8", "replace")
    return native, text or ""


# --------------------------------------------------------------------------- #
# Draft attachments over Sync ([MS-ASAIRS] 2.2.2.8 airsyncbase:Attachments > Add / Delete)
# --------------------------------------------------------------------------- #

#: airsyncbase:Method ([MS-ASAIRS] 2.2.2.31): 1 = a normal attachment, 5 = an embedded message
#: (the Content is a complete RFC 5322 message and no ContentType is sent for it).
_ATTACH_METHOD_EMBEDDED_MESSAGE = 5

#: An RFC 2045 ``type/subtype`` made of ``token`` characters only — all that is ever copied from
#: the wire into a Content-Type header.
_MEDIA_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+")


@dataclass(slots=True)
class AddedAttachment:
    """One ``airsyncbase:Attachments > Add`` the server answers: the client's temporary
    ``ClientId`` and the ``FileReference`` it was given, which the Sync response hands back
    ([MS-ASAIRS] 2.2.2.7 ClientId / 2.2.2.24.1 FileReference).

    ``attach_number`` is the ordinal behind the reference. ``is_new`` is False for an Add the
    server had already stored (a replayed request): it is answered with the original reference
    and stores nothing."""

    client_id: str
    file_reference: str
    attach_number: int
    is_new: bool = True


@dataclass(slots=True)
class AttachmentEdits:
    """The attachment changes in a draft Add/Change, parsed and validated but not yet applied.

    ``adds`` pairs each client attachment's ``ClientId`` (None: the client sent none, so there is
    nothing to acknowledge) with the transient row to store; ``deletes`` holds the
    ``FileReference``s to remove."""

    adds: list[tuple[str | None, Attachment]] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)


def _attachment_bytes(content: Element | None) -> bytes | None:
    """The bytes of an ``airsyncbase:Content``, or ``None`` if they are undecodable.

    Content is a byte array ([MS-ASDTYPE] 2.6): WBXML OPAQUE on the wire, base64 text in the XML
    form. An inline-string Content is therefore read as base64; a missing or empty one is an empty
    file."""
    if content is None:
        return b""
    if content.data is not None:
        return content.data
    text = "".join((content.text or "").split())
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None


def _attachment_content_type(node: Element, name: str, method: int) -> str:
    """The media type to store: an embedded message is always ``message/rfc822``; otherwise the
    client's ContentType when it is a plain ``type/subtype``, else a guess from the file name.

    ``multipart/*`` is never accepted for an attachment (a part that parses as nested MIME would
    stop matching its stored row), so it degrades to ``application/octet-stream`` like a type
    that is not a valid media type at all."""
    if method == _ATTACH_METHOD_EMBEDDED_MESSAGE:
        return "message/rfc822"
    type_el = node.find("ContentType")
    declared = ((type_el.text or "") if type_el is not None else "").split(";")[0].strip().lower()
    if declared and _MEDIA_TYPE.fullmatch(declared) and not declared.startswith("multipart/"):
        return declared
    guessed, _ = mimetypes.guess_type(name)
    if guessed is not None and not guessed.startswith("multipart/"):
        return guessed
    return "application/octet-stream"


def _text_of(node: Element, tag: str) -> str | None:
    """The stripped text of ``node``'s ``tag`` child; None when absent or empty."""
    child = node.find(tag)
    value = child.text.strip() if child is not None and child.text else ""
    return value or None


def _parse_attachment_add(node: Element, number: int) -> tuple[str | None, Attachment] | None:
    """Parse one ``airsyncbase:Add`` into ``(ClientId, row)``, or ``None`` when it is malformed
    (undecodable Content, or a header-injection character in anything copied into a MIME header)."""
    client_id = _text_of(node, "ClientId")
    name = _text_of(node, "DisplayName") or ""
    content_id = _text_of(node, "ContentId")
    content_location = _text_of(node, "ContentLocation")
    if content_id is not None:
        content_id = content_id.strip("<>")
    if any(
        value is not None and _has_header_injection(value)
        for value in (name, content_id, content_location)
    ):
        return None
    content = _attachment_bytes(node.find("Content"))
    if content is None:
        return None
    method = parse_int(_text_of(node, "Method"), 1)
    inline_el = node.find("IsInline")
    # A boolean element sent empty means TRUE ([MS-ASEMAIL] 4.4 marks an inline image with
    # `<IsInline/>`).
    is_inline = inline_el is not None and (inline_el.text or "1").strip().lower() in ("1", "true")
    name = name or "attachment"
    return client_id, Attachment(
        attach_number=number,
        name=name,
        content_type=_attachment_content_type(node, name, method),
        content_id=content_id or None,
        content_location=content_location,
        is_inline=is_inline,
        size=len(content),
        content=content,
    )


def _parse_attachment_edits(app_data: Element) -> AttachmentEdits | None:
    """Parse a draft's ``airsyncbase:Attachments`` (``Add`` / ``Delete`` children); an absent
    container is no edits. ``None`` if any Add is malformed.

    ``airsyncbase:Attachment`` is the server's own response element — a client never sends it —
    so it is ignored here, as is any other child."""
    container = app_data.find("Attachments")
    edits = AttachmentEdits()
    if container is None:
        return edits
    client_ids: set[str] = set()
    for node in container.children:
        if node.tag == "Add":
            parsed = _parse_attachment_add(node, len(edits.adds))
            if parsed is None:
                return None
            if parsed[0] is not None:
                if parsed[0] in client_ids:  # a ClientId names ONE attachment
                    return None
                client_ids.add(parsed[0])
            edits.adds.append(parsed)
        elif node.tag == "Delete":
            reference = _text_of(node, "FileReference")
            if reference is not None:
                edits.deletes.append(reference)
    return edits


def attachment_client_ids(app_data: Element) -> list[str]:
    """The ClientIds of an ApplicationData's ``airsyncbase:Attachments > Add`` entries (document
    order), read without decoding any Content — what the Sync layer needs to look up which of them
    it has already answered."""
    container = app_data.find("Attachments")
    if container is None:
        return []
    return [
        client_id
        for node in container.children
        if node.tag == "Add" and (client_id := _text_of(node, "ClientId")) is not None
    ]


def _parse_file_reference(reference: str) -> tuple[int, int] | None:
    """Split an :func:`attachment_file_reference` into ``(mid, ordinal)``; None if it is not one."""
    head, sep, tail = reference.partition(":")
    if not sep or not head.isascii() or not tail.isascii():
        return None
    if not (head.isdigit() and tail.isdigit()):
        return None
    return int(head), int(tail)


def _apply_attachment_edits(
    item: Item, edits: AttachmentEdits, seen: Mapping[str, int] | None = None
) -> tuple[list[AddedAttachment], bool]:
    """Remove the attachments the client deleted, then store the ones it added.

    A Delete names a FileReference; only one that resolves to an attachment of THIS item counts,
    so a stale or foreign reference removes nothing (deleting what is already gone is success).
    ``seen`` maps the ClientIds the server already stored for this item (on this device) to their
    ordinals: an Add naming one is a replay of a request the server has applied, so it stores
    nothing and is answered with the original reference. New ordinals run above every ordinal the
    item has shown in this request, so a reference handed out earlier can never resolve to a later
    attachment within it.

    Returns the acknowledgements (Adds that carried a ClientId) and whether the item's attachments
    changed. The caller recomposes the MIME and bumps the item."""
    seen = seen or {}
    changed = False
    floor = -1
    for reference in edits.deletes:
        parsed = _parse_file_reference(reference)
        if parsed is None or parsed[0] != item.mid:
            continue
        for row in list(item.attachments):
            if row.attach_number == parsed[1]:
                floor = max(floor, row.attach_number)
                item.attachments.remove(row)
                changed = True
    acknowledged: list[AddedAttachment] = []
    next_number = max([floor, *(row.attach_number for row in item.attachments)]) + 1
    for client_id, row in edits.adds:
        if client_id and client_id in seen:
            number = seen[client_id]
            acknowledged.append(
                AddedAttachment(client_id, f"{item.mid}:{number}", number, is_new=False)
            )
            continue
        row.attach_number = next_number
        next_number += 1
        item.attachments.append(row)
        changed = True
        if client_id:
            acknowledged.append(
                AddedAttachment(client_id, attachment_file_reference(item, row), row.attach_number)
            )
    return acknowledged, changed


def serialize_attachment_acks(added: Sequence[AddedAttachment]) -> Element:
    """The ``ApplicationData`` of a Sync ``Responses > Add`` / ``Responses > Change`` that maps each
    client attachment's ClientId to its server FileReference ([MS-ASEMAIL] 4.4,
    [MS-ASCMD] 2.2.3.7.2 / 2.2.3.24: ApplicationData is allowed there from protocol 16.0)."""
    app = Element(AIRSYNC, "ApplicationData")
    app.add(_attachment_acks(added))
    return app


def _attachment_acks(added: Sequence[AddedAttachment]) -> Element:
    attachments = Element(BASE, "Attachments")
    for ack in added:
        node = attachments.add(Element(BASE, "Attachment"))
        node.add(Element(BASE, "ClientId", text=ack.client_id))
        node.add(Element(BASE, "FileReference", text=ack.file_reference))
    return attachments


def serialize_draft_add_ack(item: Item, added: Sequence[AddedAttachment]) -> Element:
    """The ``ApplicationData`` of the Sync ``Responses > Add`` that answers a new draft.

    [MS-ASEMAIL] 2.2.2.19 / 2.2.2.20: "In protocol versions 16.0 and 16.1: When the client adds a
    new draft item, the server response will contain the email2:ConversationId [and
    email2:ConversationIndex] element for that draft item" -- the identity the server just gave
    the thread, the same values every later Sync of the draft carries (both are Bytes, WBXML
    OPAQUE, like everywhere else they are sent). The draft's attachments follow, if it had any:
    each ClientId with its FileReference (the 4.4 example, in that order)."""
    app = Element(AIRSYNC, "ApplicationData")
    app.add(Element(EMAIL2, "ConversationId", data=_conversation_id_bytes(item)))
    app.add(Element(EMAIL2, "ConversationIndex", data=_conversation_index_bytes(item)))
    if added:
        app.add(_attachment_acks(added))
    return app


class UnsupportedChangeError(Exception):
    """A draft Change the server refuses to apply — a body-less compose Change, a
    header-injection/malformed value, or an email2:Send. The Sync command layer
    answers a per-command Change Status 6 and mutates nothing (raised before any
    mutation, so the draft is left byte-identical)."""


#: Compose-set elements ([MS-ASEMAIL] 2.2.2.79/2.2.2.7/2.2.2.72): a Change
#: carrying any of these on a draft is a full-compose snapshot, not a metadata
#: edit (Bcc is Email2, the rest Email — the namespace-agnostic find keys on tag).
_COMPOSE_TAGS = ("To", "Cc", "Bcc", "Subject")


def _has_compose_fields(app_data: Element) -> bool:
    return any(app_data.find(tag) is not None for tag in _COMPOSE_TAGS)


def _draft_preview(text: str, native: int) -> str:
    projection = html_to_text(text, links=False) if native == BODY_HTML else text
    return projection[:255]


def _replace_recipients(item: Item, parsed: dict[RecipientType, list[tuple[str, str]]]) -> None:
    """Snapshot-rewrite the recipient rows: every existing row of a rewritten kind
    (TO/CC/BCC) is deleted and the parsed set inserted; ORIG/SENDER/REPLY_TO rows
    are preserved (delete-orphan removes the dropped rows)."""
    for row in list(item.recipients):
        if row.recipient_type in parsed:
            item.recipients.remove(row)
    for kind, pairs in parsed.items():
        for name, address in pairs:
            item.recipients.append(
                Recipient(recipient_type=kind, email_address=address, display_name=name)
            )


def _replace_sender(item: Item, stored: bytes) -> None:
    """The rows say that the draft is from whoever its message ``stored`` names in From and Sender.
    The From row is changed in its place, as the rows of a message are read in their order."""
    head = parse_header_block(stored)
    for kind, found in (
        (RecipientType.ORIG, head.sender),
        (RecipientType.SENDER, head.actual_sender),
    ):
        rows = [r for r in item.recipients if r.recipient_type == kind]
        if found is None:
            for row in rows:
                item.recipients.remove(row)
        elif rows:
            rows[0].email_address, rows[0].display_name = found.address, found.name
        else:
            item.recipients.append(
                Recipient(recipient_type=kind, email_address=found.address, display_name=found.name)
            )


def _parse_importance(app_data: Element) -> int | None:
    """The ``email:Importance`` of a draft ([MS-ASEMAIL] 2.2.2.38): 0, 1 or 2; None when the
    element is absent or empty. Anything else is :class:`ValueError` (a malformed compose value,
    like an address that fails sanity: the caller answers Status 6)."""
    element = app_data.find("Importance")
    text = (element.text or "").strip() if element is not None else ""
    if not text:
        return None
    if text not in _IMPORTANCES:
        raise ValueError("Importance is not 0, 1 or 2")
    return _IMPORTANCES[text]


def _store_importance(item: Item, importance: int | None) -> None:
    """Record a draft's importance: a PidTagImportance row for low/high (none for normal), and the
    name EWS reads (``ews:msg:Importance``) for every value, normal included -- a stated normal must
    beat the high header of the MIME it replaces. None leaves it alone."""
    if importance is None:
        return
    row = next((p for p in item.properties if p.prop_key == IMPORTANCE_KEY), None)
    if importance == IMPORTANCE_NORMAL:
        if row is not None:
            item.properties.remove(row)
    elif row is not None:
        row.value_text = str(importance)
    else:
        item.properties.append(
            ItemProperty(prop_key=IMPORTANCE_KEY, prop_type=PT_LONG, value_text=str(importance))
        )
    name = IMPORTANCE_NAMES[importance]
    named = next((p for p in item.properties if p.prop_key == MSG_IMPORTANCE), None)
    if named is not None:
        named.value_text = name
    else:
        item.properties.append(
            ItemProperty(prop_key=MSG_IMPORTANCE, prop_type=PT_UNICODE, value_text=name)
        )


def _set_importance_headers(message: EmailMessage, importance: int) -> None:
    """Write the importance onto the message the way mail clients read it (RFC 4021
    ``Importance`` and the de-facto ``X-Priority``); normal carries neither."""
    for header in ("Importance", "X-Priority"):
        del message[header]
    if importance in _IMPORTANCE_HEADERS:
        message["Importance"], message["X-Priority"] = _IMPORTANCE_HEADERS[importance]


def _header_importance(message: EmailMessage) -> int | None:
    """The importance a MIME message's own headers declare (None: it declares none)."""
    declared = str(message["Importance"] or "").strip().lower()
    priority = str(message["X-Priority"] or "").strip()[:1]
    if declared in ("high", "urgent") or priority in ("1", "2"):
        return 2
    if declared == "low" or priority in ("4", "5"):
        return 0
    return None


@dataclass(slots=True)
class _MimeDraft:
    """A draft whose ``airsyncbase:Body`` is the whole MIME message (Type 4): the bytes to store,
    what they say, and the importance the draft ends up with (0 / 1 / 2)."""

    raw: bytes
    parsed: ParsedMessage
    importance: int


def _body_type(app_data: Element) -> int | None:
    body = app_data.find("Body")
    type_el = body.find("Type") if body is not None else None
    return parse_int(type_el.text, BODY_PLAIN) if type_el is not None else None


def _mime_draft(
    app_data: Element,
    mailbox: Mailbox,
    importance: int | None = None,
    header_limits: HeaderLimits = DEFAULT_LIMITS,
) -> _MimeDraft | None:
    """A Type 4 draft body as a stored draft's MIME, or None when it is not a message.

    A message whose header block is over ``header_limits`` is not stored either (None): the
    caller answers it like any other MIME it will not take, Status 6.

    [MS-ASEMAIL] 3.1.5.4: a draft whose Body is MIME carries nothing else but Importance,
    Attachments, Read and Flag -- the recipients and the subject are in the message. What the
    client sent is stored as it is, with the things a stored draft never has or must have: no
    ``Bcc`` header (the addresses are recipient rows, EWS parity), a ``From`` that is the mailbox
    owner (a draft is the owner's; an address of theirs, an alias say, is kept) and headers that
    agree with the importance. That is ``importance`` when the request carries the element, else
    what the message's own headers say, else normal: the message is the whole draft, so one that
    declares nothing is a normal one."""
    body = app_data.find("Body")
    data_el = body.find("Data") if body is not None else None
    if data_el is None:
        return None
    raw = data_el.data if data_el.data is not None else (data_el.text or "").encode("utf-8")
    # Every header block of the draft is written as the parser reads it before anything reads the
    # draft: it is sent later, and its rows are what the parser reads.
    raw = straighten_headers(raw, header_limits)
    try:
        header_limits.check(raw)
    except MessageLimitError as exc:
        logger.warning("EAS draft refused: %s", exc)
        return None
    raw = defang_headers(raw)  # a header word that decodes to a line break reads as a space
    # (the tree keeps the runs of base64 lines of the attachments as tokens: only the headers are
    # changed and only they are written again, and the lines are put back into the bytes written)
    message, runs = parse_skeleton(raw, DEFAULT_POLICY, factory=SkeletonMessage)
    if not raw.strip() or not message.keys():
        return None  # not a message: no header block at all
    assert isinstance(message, EmailMessage)
    # The decision is made from the header block alone (the same reading of its fields as the
    # whole message's), so that the whole message is read AFTER the new one is written: the runs
    # are let go of as they are written, and a reading of the attachments (the rows of the draft)
    # is not held beside them.
    head = parse_header_block(raw)
    declared = _header_importance(message)
    final = importance if importance is not None else (declared if declared is not None else 1)
    owns = own_addresses(mailbox)
    from_ok = head.sender is not None and head.sender.address.strip().lower() in owns
    stored = raw
    if head.bcc or not from_ok or final != (declared if declared is not None else 1):
        _stored_draft_headers(message, mailbox, final, from_ok)
        written = message.as_bytes()
        del head
        if runs is None:
            stored = written
        else:
            try:
                stored = runs.fill(written, message.policy.linesep.encode("ascii"))
            except RunsError:
                # (it cannot happen: the draft is read and written whole, as it always was)
                logger.warning(
                    "a draft's attachments could not be put back; the draft is rewritten whole"
                )
                whole = parse_bytes(raw, DEFAULT_POLICY)
                assert isinstance(whole, EmailMessage)
                _stored_draft_headers(whole, mailbox, final, from_ok)
                stored = whole.as_bytes()
        del written
    del message, runs
    return _MimeDraft(stored, parse_message(raw), final)


def _stored_draft_headers(
    message: EmailMessage, mailbox: Mailbox, importance: int, from_ok: bool
) -> None:
    """The headers of a client's draft changed to the stored one's (:func:`_mime_draft`): no
    ``Bcc``, a ``From`` that is the owner's, the importance headers of ``importance``."""
    del message["Bcc"]
    if not from_ok:
        del message["From"]
        message["From"] = mailbox.owner.primary_address
    _set_importance_headers(message, importance)


def _recompose_draft(session: Session, mailbox: Mailbox, item: Item) -> None:
    """Rewrite a draft's ``mime_blob`` from its stored fields and rows, and bump the item.

    Recomposes from the store (carries References for reply drafts and re-appends
    every stored Attachment row, so an EWS-created attachment survives and a Sync-added or
    -deleted one is reflected). Strips the Bcc header the shared composer emits: a stored draft
    carries Bcc as recipient rows only, never a header (EWS parity, matching the item-07
    create path)."""
    blob = _recomposed_blob(mailbox, item)
    item.mime_blob = blob
    item.size = len(blob)
    touch_item(session, item)


def _recomposed_blob(
    mailbox: Mailbox, item: Item, spend: Callable[[], None] | None = None
) -> bytes:
    """A draft's MIME composed from its stored fields and rows: the whole-message work of
    :func:`_recompose_draft`, which needs no session and so can be done before the transaction
    (:func:`plan_draft_change`).

    Only the header block changes between the composer's message and the stored one (no Bcc
    header, the importance the rows state), so that is all that is read and written again: the
    composer hands the message with a placeholder for each file to :func:`_stored_headers` and
    writes the files' lines into the result (:meth:`~pyexchangeserver.compose.AttachedFiles.
    as_bytes`). The whole message was composed, parsed and written out again, three copies of it
    at 8 MiB of photos.

    ``spend`` is called once the message is composed, the files in it: a draft read as a snapshot
    holds its files, which the rows of a session do not (the composer reads those one at a time),
    and held beside the result they were 0.7 x the message more at the peak of a Change."""
    blob = compose_rewritten_from_store(mailbox, item, _stored_headers(importance_of(item)))
    if spend is not None:
        spend()
    return blob


def _stored_headers(importance: int) -> Callable[[bytes], bytes]:
    """The function that makes a composed draft the stored one: its ``Bcc`` header gone (a stored
    draft carries its blind recipients as rows only) and the importance headers of ``importance``
    written (:func:`_set_importance_headers`)."""

    def rewrite(composed: bytes) -> bytes:
        message = parse_bytes(composed, DEFAULT_POLICY)
        assert isinstance(message, EmailMessage)
        del message["Bcc"]
        _set_importance_headers(message, importance)
        return message.as_bytes()

    return rewrite


# --------------------------------------------------------------------------- #
# A draft's Add and Change in three phases
# --------------------------------------------------------------------------- #
#
# A draft the phone saves is made into MIME from its fields (an Add composes it, a Change composes
# it again from the rows it leaves: every file read and base64-encoded again) and read once more to
# be stored (an Add delivers it into Drafts: a whole parse; a Change whose Body is MIME reads the
# message it is given, twice). All of that was done inside the write transaction of the Sync, 0.25
# to 0.6 s per MiB of the database's one write lock. The Sync command now has the three phases of
# the sends (``sync.py`` has the steps):
#
# * READ: which commands of the request are an Add or a Change of a draft, the draft as it is
#   (its change number, the replay record of the ClientIds), what it weighs, and whose it is;
# * COMPUTE, with no session, inside a large-message slot: the message of an Add and its reading
#   (:func:`plan_draft_add`); for a Change, the SAME edit of the draft's rows that the commit makes,
#   run on a transient copy of the draft (:func:`plan_draft_change`), and what it cost recorded;
# * COMMIT: ``EmailClass.create`` and ``update`` make the edit on the real rows exactly as they
#   always did, and take the whole-message work from the plan where it stands.
#
# **One code path.** The edit of a Change is ONE function (:func:`_edit_draft`) that asks its
# ``work`` for each step that costs a draft's size. Called with nothing planned that is
# :class:`_Inline`, which does each step where it is asked, as the code always did. The compute step
# runs the function on a transient draft with a :class:`_Recording`, which does the same and keeps
# the answers; the commit of a request that was planned runs it with a :class:`_Replay`, which
# gives those answers back while the draft is the one they were made for, and does inline whatever
# it holds none for. A plan that does not stand (the draft changed, its owner's addresses, the
# replay record) is not used, and says so in one INFO line that names nothing: the draft is
# composed again in the transaction, which is what every Change did.


@dataclass(frozen=True, slots=True)
class DraftOwner:
    """Whose mailbox a draft is in, as composing it reads her: the primary address (the From of a
    draft that names none) and every address that reaches her (a draft written as MIME may be from
    any of them, :func:`_mime_draft`)."""

    primary: str
    aliases: tuple[str, ...] = ()

    @classmethod
    def of(cls, mailbox: Mailbox) -> DraftOwner:
        owner = mailbox.owner
        return cls(owner.primary_address, tuple(a.address for a in owner.addresses))

    def stand_in(self) -> Mailbox:
        """A TRANSIENT mailbox with this owner, for the compute step (no session): never added to
        one."""
        owner = User(primary_address=self.primary)
        set_committed_value(owner, "addresses", [UserAddress(address=a) for a in self.aliases])
        mailbox = Mailbox()
        set_committed_value(mailbox, "owner", owner)
        return mailbox


@dataclass(slots=True)
class _AddMessage:
    """What an Add makes of its ApplicationData: the message to store, the blind recipients it
    names, the importance it ends with and whether the client sent the whole message (Type 4)."""

    raw: bytes
    bcc: list[tuple[str, str]]
    importance: int | None
    whole_message: bool


def _compose_add(
    app_data: Element,
    mailbox: Mailbox,
    edits: AttachmentEdits,
    importance: int | None,
    header_limits: HeaderLimits,
    *,
    mailbox_id: int | None,
) -> _AddMessage | None:
    """The message of a draft Add, or None when the Add is refused (Status 6): composed from the
    fields it carries, or the client's own message (Type 4, :func:`_mime_draft`). The
    whole-message work of :meth:`EmailClass.create`, which needs no session. ``mailbox_id`` names
    the mailbox in the log of a compose that fails (None: the compute step, which says nothing; the
    commit that composes again does)."""
    if _body_type(app_data) == BODY_MIME:
        mime = _mime_draft(app_data, mailbox, importance, header_limits)
        if mime is None:
            return None  # a Type 4 body that is no message -> Status 6
        return _AddMessage(
            mime.raw,
            [(address.name, address.address) for address in mime.parsed.bcc],
            mime.importance,
            True,
        )
    to = _parse_addresses(app_data, "To")
    cc = _parse_addresses(app_data, "Cc")
    parsed_bcc = _parse_addresses(app_data, "Bcc")
    reply_to = _parse_addresses(app_data, "ReplyTo")
    if to is None or cc is None or parsed_bcc is None or reply_to is None:
        return None  # header-injection / malformed address -> Status 6
    subject_el = app_data.find("Subject")
    subject = (subject_el.text or "") if subject_el is not None else ""
    if _has_header_injection(subject):
        return None
    parsed_body = _parse_draft_body(app_data)
    if parsed_body is None:
        return None  # Body Type 3 (RTF) in a draft Add -> Status 6
    native, body_text = parsed_body
    try:
        composed = EmailMessage(policy=DEFAULT_POLICY)
        composed["From"] = mailbox.owner.primary_address
        if to:
            composed["To"] = ", ".join(format_address(*pair) for pair in to)
        if cc:
            composed["Cc"] = ", ".join(format_address(*pair) for pair in cc)
        if reply_to:
            composed["Reply-To"] = ", ".join(format_address(*pair) for pair in reply_to)
        if subject:
            composed["Subject"] = subject
        if importance is not None:
            _set_importance_headers(composed, importance)
        fit_addresses(composed)
        composed.set_content(body_text, subtype="html" if native == BODY_HTML else "plain")
        files = AttachedFiles(composed)
        files.append([row for _, row in edits.adds], 0)
        raw = files.as_bytes()
    except Exception:
        if mailbox_id is not None:
            logger.warning(
                "draft compose failed for mailbox %s; answering per-command Status 6",
                mailbox_id,
                exc_info=True,
            )
        return None
    return _AddMessage(raw, parsed_bcc, importance, False)


def _hashed(files: Sequence[Blob], data: bytes) -> bytes | Blob:
    """``data``, or the :class:`~pyexchangeserver.store.blobstore.Blob` of those very bytes among
    ``files`` (hashed before the transaction), which a row carries to the flush so that nothing is
    hashed under the lock."""
    for blob in files:
        if blob.size == len(data) and blob.is_of(data):
            return blob
    return data


@dataclass(frozen=True, slots=True)
class DraftAddPlan:
    """What the compute step made of a draft Add (:func:`plan_draft_add`): the message, the reading
    of it that delivering it makes (hashed, with each file of the Add), for the owner and the
    header limits it was made for. Used by :meth:`EmailClass.create` while they stand."""

    owner: DraftOwner
    limits: HeaderLimits
    message: _AddMessage = field(repr=False)
    prepared: PreparedDelivery = field(repr=False)
    files: tuple[Blob, ...] = field(default=(), repr=False)

    def stands(self, mailbox: Mailbox, header_limits: HeaderLimits) -> bool:
        """Whether the plan is for the mailbox as it is now (its owner's addresses) and the limits
        the commit enforces. If not, the Add is composed again in the transaction, and this says
        so in the log with nothing in the line."""
        changed = []
        if self.owner != DraftOwner.of(mailbox):
            changed.append("the mailbox owner's addresses")
        if self.limits != header_limits:
            changed.append("the header limits")
        if not changed:
            return True
        logger.info(
            "an EAS draft Add is composed again inside its transaction: %s changed since it "
            "was read",
            " and ".join(changed),
        )
        return False


def plan_draft_add(
    app_data: Element, owner: DraftOwner, header_limits: HeaderLimits
) -> DraftAddPlan | None:
    """COMPUTE of :meth:`EmailClass.create`, with no session: the draft's message (composed from
    its fields, or the client's own) and the reading delivering it makes. None when the Add is one
    :meth:`~EmailClass.create` refuses (it then answers Status 6 as it always did) or has nothing
    to prepare."""
    if app_data.find("Send") is not None:
        return None
    edits = _parse_attachment_edits(app_data)
    if edits is None:
        return None
    try:
        importance = _parse_importance(app_data)
    except ValueError:
        return None
    message = _compose_add(
        app_data, owner.stand_in(), edits, importance, header_limits, mailbox_id=None
    )
    if message is None:
        return None
    files = tuple(Blob(row.content or b"") for _, row in edits.adds)
    return DraftAddPlan(owner, header_limits, message, prepare_delivery(message.raw), files)


class _Inline:
    """The whole-message work of a draft's Change, each step done where it is asked for."""

    def mime_draft(
        self,
        app_data: Element,
        mailbox: Mailbox,
        importance: int | None,
        header_limits: HeaderLimits,
    ) -> _MimeDraft | None:
        """The client's message of a Type 4 body, read."""
        return _mime_draft(app_data, mailbox, importance, header_limits)

    def given(self, raw: bytes) -> bytes | Mime:
        """The client's message, as the row is given it."""
        return raw

    def file(self, data: bytes) -> bytes | Blob:
        """A file's bytes, as the row is given them."""
        return data

    def preview(self, text: str, native: int) -> str:
        """The preview of a body."""
        return _draft_preview(text, native)

    def recomposed(self, mailbox: Mailbox, item: Item) -> bytes | Mime:
        """The draft composed from its rows."""
        return _recomposed_blob(mailbox, item)


class _Recording(_Inline):
    """:class:`_Inline` that keeps what it did, hashed, for a :class:`DraftChangePlan`. ``spend``
    lets go of the draft's files once the message is composed from them (:func:`_recomposed_blob`);
    the snapshot the draft was made of is emptied with it."""

    def __init__(self, spend: Callable[[], None] | None = None) -> None:
        self._spend = spend
        self.mime: _MimeDraft | None = None
        self.given_mime: Mime | None = None
        self.previewed: tuple[str, int, str] | None = None
        self.blob: Mime | None = None
        self.files: list[Blob] = []

    def mime_draft(
        self,
        app_data: Element,
        mailbox: Mailbox,
        importance: int | None,
        header_limits: HeaderLimits,
    ) -> _MimeDraft | None:
        self.mime = super().mime_draft(app_data, mailbox, importance, header_limits)
        return self.mime

    def given(self, raw: bytes) -> Mime:
        self.given_mime = Mime(raw)
        return self.given_mime

    def file(self, data: bytes) -> Blob:
        blob = Blob(data)
        self.files.append(blob)
        return blob

    def preview(self, text: str, native: int) -> str:
        made = super().preview(text, native)
        self.previewed = (text, native, made)
        return made

    def recomposed(self, mailbox: Mailbox, item: Item) -> Mime:
        self.blob = Mime(_recomposed_blob(mailbox, item, self._spend))
        return self.blob

    @property
    def recorded(self) -> bool:
        """Whether any step that costs a draft's size was done."""
        return (
            self.mime is not None
            or self.given_mime is not None
            or self.previewed is not None
            or self.blob is not None
            or bool(self.files)
        )


@dataclass(frozen=True, slots=True)
class DraftChangePlan:
    """What the compute step made of a draft Change (:func:`plan_draft_change`): the steps that
    cost a draft's size, as the edit of its rows asked for them, hashed. It is for the draft as it
    was read (``change_number``: every change to a draft, its rows and files included, stamps a new
    one), its owner, the header limits, and the replay record of the ClientIds of the Change's
    attachments (``seen``): the edit adds a file or not by that record."""

    change_number: int
    owner: DraftOwner
    limits: HeaderLimits
    seen: tuple[tuple[str, int], ...]
    mime: _MimeDraft | None = field(default=None, repr=False)
    given: Mime | None = field(default=None, repr=False)
    previewed: tuple[str, int, str] | None = field(default=None, repr=False)
    blob: Mime | None = field(default=None, repr=False)
    files: tuple[Blob, ...] = field(default=(), repr=False)

    def stands(
        self,
        item: Item,
        mailbox: Mailbox,
        header_limits: HeaderLimits,
        seen: Mapping[str, int] | None,
    ) -> bool:
        """Whether the plan is for ``item`` as it is now. If not (another request edited, moved or
        sent the draft in between, its owner's addresses or the replay record changed) the Change
        is composed again from the rows as they are, in the transaction, and this says so in the
        log with nothing in the line."""
        changed = []
        if self.change_number != item.change_number:
            changed.append("the draft")
        if self.owner != DraftOwner.of(mailbox):
            changed.append("the mailbox owner's addresses")
        if self.limits != header_limits:
            changed.append("the header limits")
        if self.seen != tuple(sorted((seen or {}).items())):
            changed.append("the record of the attachments it had added")
        if not changed:
            return True
        logger.info(
            "an EAS draft Change is composed again inside its transaction: %s changed since it "
            "was read",
            " and ".join(changed),
        )
        return False


class _Replay(_Inline):
    """:class:`_Inline` that gives back what a :class:`DraftChangePlan` recorded, where the step is
    the one it recorded, and does the rest inline."""

    def __init__(self, plan: DraftChangePlan) -> None:
        self._plan = plan

    def mime_draft(
        self,
        app_data: Element,
        mailbox: Mailbox,
        importance: int | None,
        header_limits: HeaderLimits,
    ) -> _MimeDraft | None:
        if self._plan.mime is not None:
            return self._plan.mime
        return super().mime_draft(app_data, mailbox, importance, header_limits)

    def given(self, raw: bytes) -> bytes | Mime:
        given = self._plan.given
        return given if given is not None and given.is_of(raw) else raw

    def file(self, data: bytes) -> bytes | Blob:
        return _hashed(self._plan.files, data)

    def preview(self, text: str, native: int) -> str:
        made = self._plan.previewed
        if made is not None and made[1] == native and (made[0] is text or made[0] == text):
            return made[2]
        return super().preview(text, native)

    def recomposed(self, mailbox: Mailbox, item: Item) -> bytes | Mime:
        return self._plan.blob if self._plan.blob is not None else super().recomposed(mailbox, item)


_INLINE = _Inline()


def _work_of(
    plan: DraftChangePlan | None,
    item: Item,
    mailbox: Mailbox | None,
    seen: Mapping[str, int] | None,
    header_limits: HeaderLimits,
) -> _Inline:
    """Who does the whole-message work of a Change of ``item``: the plan's record while the plan
    stands for the draft as it is now, else the edit does each step where it is asked for."""
    if plan is not None and mailbox is not None and plan.stands(item, mailbox, header_limits, seen):
        return _Replay(plan)
    return _INLINE


@dataclass(frozen=True, slots=True)
class _Edited:
    """What the edit of a draft's rows leaves for its caller to write: ``recomposed`` (the item's
    MIME was set to a new message), ``touched`` (its rows changed and its MIME is the client's own)
    or ``none`` (nothing a Change was asked to do changed the draft); and whether the Change goes
    on to its metadata (Read, Flag, Categories), which only a Change with no Body does."""

    kind: Literal["recomposed", "touched", "none"]
    metadata: bool


def is_compose_draft(item: Item) -> bool:
    """Whether a Change composes ``item``: an IPM.Note in Drafts. An IPM.Schedule.* iMIP draft's
    method-bearing bytes are authoritative and are NEVER recomposed (the senditem.py
    _MEETING_CLASS_PREFIX guard): it fails the IPM.Note test and falls through to the metadata
    path."""
    folder = item.folder
    return (
        folder is not None
        and folder.special_role == SpecialFolder.DRAFTS.value
        and item.message_class.startswith("IPM.Note")
    )


def _recompose(item: Item, mailbox: Mailbox, work: _Inline) -> None:
    """Set the draft's MIME to the message its rows say (:func:`_recompose_draft` without the
    write)."""
    blob = work.recomposed(mailbox, item)
    item.mime_blob = blob
    item.size = len(blob)


def _edit_draft(
    item: Item,
    mailbox: Mailbox | None,
    app_data: Element,
    added_attachments: list[AddedAttachment] | None,
    seen_attachments: Mapping[str, int] | None,
    header_limits: HeaderLimits,
    work: _Inline,
    flush: Callable[[], None],
) -> _Edited:
    """Everything a Change does to a draft's rows (:meth:`EmailClass.update`), but the write of the
    item: validate the Change, edit the rows, set the draft's MIME. No session is used: the compute
    step runs this on a transient draft, the commit on the stored one, and ``flush`` is the
    commit's ``session.flush`` (the rows of the files a MIME Change replaces are deleted on their
    own before the new ones are inserted) and nothing for a draft that is stored nowhere.

    Raises :class:`UnsupportedChangeError`, before the draft is changed (the Change is parsed and
    validated first, so a refusal leaves it byte-identical)."""
    if app_data.find("Send") is not None:
        raise UnsupportedChangeError("email2:Send in a draft Change is out of scope")
    edits = _parse_attachment_edits(app_data)
    if edits is None:
        raise UnsupportedChangeError("undecodable or header-injecting draft attachment")
    for _client_id, row in edits.adds:
        row.content = work.file(row.content or b"")
    if app_data.find("Body") is not None:
        if mailbox is None:  # pragma: no cover - a stored item always has a mailbox
            raise UnsupportedChangeError("draft has no mailbox")
        return _edit_by_body(
            item,
            mailbox,
            app_data,
            edits,
            added_attachments,
            seen_attachments,
            header_limits,
            work,
            flush,
        )
    if _has_compose_fields(app_data):
        # A compose Change without a Body would hit the snapshot's clear-on-absent semantics and
        # silently wipe user-authored recipients cross-protocol -- refuse rather than partially
        # apply.
        raise UnsupportedChangeError("body-less compose Change on a draft")
    wants_importance = app_data.find("Importance") is not None
    wants_reply_to = app_data.find("ReplyTo") is not None
    if not (edits.adds or edits.deletes or wants_importance or wants_reply_to):
        return _Edited("none", True)
    if mailbox is None:  # pragma: no cover - a stored item always has a mailbox
        raise UnsupportedChangeError("draft has no mailbox")
    try:
        importance = _parse_importance(app_data)
    except ValueError as exc:
        raise UnsupportedChangeError(str(exc)) from exc
    reply_to = _parse_addresses(app_data, "ReplyTo")
    if reply_to is None:
        raise UnsupportedChangeError("header-injection or malformed address")
    acknowledged, changed = _apply_attachment_edits(item, edits, seen_attachments)
    if added_attachments is not None:
        added_attachments.extend(acknowledged)
    # Importance and ReplyTo are not a snapshot (an absent one is kept, not cleared: the other
    # clients that write them are not wiped by a phone that never sends them), so one the Change
    # names is applied by itself.
    if wants_reply_to:
        _replace_recipients(item, {RecipientType.REPLY_TO: reply_to})
        changed = True
    if wants_importance and importance is not None:
        changed = importance != importance_of(item) or changed
        _store_importance(item, importance)
    if not changed:  # stale Deletes and replayed Adds change nothing
        return _Edited("none", True)
    _recompose(item, mailbox, work)
    return _Edited("recomposed", True)


def _edit_by_body(
    item: Item,
    mailbox: Mailbox,
    app_data: Element,
    edits: AttachmentEdits,
    added_attachments: list[AddedAttachment] | None,
    seen_attachments: Mapping[str, int] | None,
    header_limits: HeaderLimits,
    work: _Inline,
    flush: Callable[[], None],
) -> _Edited:
    """A Change that carries a Body: the 16.x full-compose snapshot, or (Type 4) the whole
    message. Parse and validate EVERYTHING before any mutation, so a reject leaves the draft
    byte-identical. Snapshot semantics (16.x): for To/Cc/Bcc/Subject/body, present -> replace,
    absent -> clear. Importance and ReplyTo are the exceptions (an absent one is kept)."""
    try:
        importance = _parse_importance(app_data)
    except ValueError as exc:
        raise UnsupportedChangeError(str(exc)) from exc
    if _body_type(app_data) == BODY_MIME:
        return _edit_by_message(
            item,
            mailbox,
            app_data,
            edits,
            importance,
            added_attachments,
            seen_attachments,
            header_limits,
            work,
            flush,
        )
    to = _parse_addresses(app_data, "To", item.recipients)
    cc = _parse_addresses(app_data, "Cc", item.recipients)
    bcc = _parse_addresses(app_data, "Bcc", item.recipients)
    reply_to = _parse_addresses(app_data, "ReplyTo")
    if to is None or cc is None or bcc is None or reply_to is None:
        raise UnsupportedChangeError("header-injection or malformed address")
    subject_el = app_data.find("Subject")
    subject = (subject_el.text or "") if subject_el is not None else ""
    if _has_header_injection(subject):
        raise UnsupportedChangeError("header-injection in Subject")
    parsed_body = _parse_draft_body(app_data)
    if parsed_body is None:
        raise UnsupportedChangeError("unsupported Body type in a draft Change")
    native, body_text = parsed_body

    rewritten = {RecipientType.TO: to, RecipientType.CC: cc, RecipientType.BCC: bcc}
    if app_data.find("ReplyTo") is not None:
        rewritten[RecipientType.REPLY_TO] = reply_to
    _replace_recipients(item, rewritten)
    item.subject = subject
    item.body = body_text
    item.native_body_type = native
    item.body_preview = work.preview(body_text, native)
    _store_importance(item, importance)
    acknowledged, _ = _apply_attachment_edits(item, edits, seen_attachments)
    if added_attachments is not None:
        added_attachments.extend(acknowledged)
    _recompose(item, mailbox, work)
    return _Edited("recomposed", False)


def _edit_by_message(
    item: Item,
    mailbox: Mailbox,
    app_data: Element,
    edits: AttachmentEdits,
    importance: int | None,
    added_attachments: list[AddedAttachment] | None,
    seen_attachments: Mapping[str, int] | None,
    header_limits: HeaderLimits,
    work: _Inline,
    flush: Callable[[], None],
) -> _Edited:
    """A draft Change whose Body is MIME (Type 4): the message REPLACES the draft's content.

    The sender, recipients, subject, body and the attachments the message holds are taken from it
    (:func:`_mime_draft`), exactly as a draft added that way would have them, and the draft keeps
    its ServerId, its conversation and its place. Attachments the Change adds or deletes besides
    apply after it."""
    mime = work.mime_draft(app_data, mailbox, importance, header_limits)
    if mime is None:
        raise UnsupportedChangeError("a MIME Body that is not a message")
    parsed = mime.parsed
    found = {
        RecipientType.TO: parsed.to,
        RecipientType.CC: parsed.cc,
        RecipientType.BCC: parsed.bcc,
        RecipientType.REPLY_TO: parsed.reply_to,
    }
    # The draft's own files go first, and are deleted on their own: the message's files take the
    # same ordinals (0..), and one flush that INSERTed them before it DELETEd these broke the
    # unique key (item, ordinal) for a draft that already held files (an HTTP 500). Nothing else
    # about the item is written yet, so this flush does not touch its row, which holds the old
    # MIME: every UPDATE of that row reads it back (twice its size in SQLite).
    for existing in list(item.attachments):
        item.attachments.remove(existing)
    flush()
    _replace_recipients(
        item, {kind: [(a.name, a.address) for a in people] for kind, people in found.items()}
    )
    _replace_sender(item, mime.raw)  # (what is stored: the client may have named somebody else)
    item.subject = parsed.subject
    item.body = parsed.native_body
    item.native_body_type = parsed.native_body_type
    item.body_preview = parsed.body_preview
    given = work.given(mime.raw)
    item.mime_blob = given
    item.size = len(given)
    for number, part in enumerate(parsed.attachments):
        item.attachments.append(
            Attachment(
                attach_number=number,
                name=part.name,
                content_type=part.content_type,
                content_id=part.content_id,
                is_inline=part.is_inline,
                content=work.file(part.content),
                size=len(part.content),
            )
        )
    _store_importance(item, mime.importance)
    acknowledged, changed = _apply_attachment_edits(item, edits, seen_attachments)
    if added_attachments is not None:
        added_attachments.extend(acknowledged)
    if changed:
        _recompose(item, mailbox, work)
        return _Edited("recomposed", False)
    return _Edited("touched", False)


def draft_change_replaces_files(app_data: Element) -> bool:
    """Whether a Change of a draft throws away the files the draft holds and takes the message's
    own parts for its files: its Body is the whole message (Type 4, :func:`_edit_by_message`). The
    files of the draft are not read for such a Change, which would hold them (0.7 x the message)
    through the compute step for nothing."""
    return app_data.find("Send") is None and _body_type(app_data) == BODY_MIME


def draft_change_recomposes(app_data: Element) -> bool:
    """Whether a Change of a draft may write its MIME, judged from the request alone (the cheap
    test the read step makes before it looks at a draft): it names a Body, or none and then a file
    to add or take off, an Importance or a ReplyTo; and is not one that is refused up front."""
    if app_data.find("Send") is not None:
        return False
    if app_data.find("Body") is not None:
        return True
    if _has_compose_fields(app_data):
        return False
    container = app_data.find("Attachments")
    names_files = container is not None and any(
        node.tag in ("Add", "Delete") for node in container.children
    )
    return (
        names_files
        or app_data.find("Importance") is not None
        or app_data.find("ReplyTo") is not None
    )


def plan_draft_change(
    snapshot: DraftSnapshot,
    owner: DraftOwner,
    app_data: Element,
    seen: Mapping[str, int],
    header_limits: HeaderLimits,
) -> DraftChangePlan | None:
    """COMPUTE of :meth:`EmailClass.update` for a draft, with no session: the Change run on a
    transient copy of the draft ``snapshot`` (the very edit the commit makes, :func:`_edit_draft`),
    and the steps that cost its size kept. None when the Change is refused, or writes no message
    (the commit answers as it always did)."""
    draft = outgoing.draft_from_snapshot(snapshot)
    if not is_compose_draft(draft):
        return None
    # (the files are let go of, in the snapshot and in the draft made of it, once the message is
    # composed from them: the facts of the request hold the snapshot through the whole compute step)
    work = _Recording(lambda: outgoing.let_go_of_bodies(snapshot, draft))
    try:
        _edit_draft(draft, owner.stand_in(), app_data, [], seen, header_limits, work, lambda: None)
    except UnsupportedChangeError:
        return None
    if not work.recorded:
        return None
    return DraftChangePlan(
        snapshot.change_number,
        owner,
        header_limits,
        tuple(sorted(seen.items())),
        work.mime,
        work.given_mime,
        work.previewed,
        work.blob,
        tuple(work.files),
    )


class EmailClass:
    """The Email data class ([MS-ASEMAIL]).

    Client Add composes a draft over Sync (Drafts collection only); Change
    handles the read/flag/categories toggles plus the drafts snapshot rewrite.
    """

    def serialize(
        self,
        item: Item,
        prefs: list[BodyPreference],
        protocol_version: str | None = None,
        body_parts: Sequence[BodyPartPreference] = (),
    ) -> Element:
        return serialize_email(item, prefs, protocol_version, body_parts)

    def create(
        self,
        session: Session,
        folder: Folder,
        app_data: Element,
        added_attachments: list[AddedAttachment] | None = None,
        header_limits: HeaderLimits = DEFAULT_LIMITS,
        plan: DraftAddPlan | None = None,
    ) -> Item | None:
        """Create a draft from a client Sync Add — the iOS draft auto-save path.

        Only a Drafts-role collection composes a draft; an Add into any other
        email collection returns ``None`` -> per-command Status 6 (the
        MSASCMD_S19_TC25 Inbox-Add shape). The ``mime_blob`` is composed at save
        exactly as EWS CreateItem SaveOnly does (From = owner primary, To/Cc
        headers, no Bcc header, no Message-ID/Date stamping) so the draft renders
        intact cross-protocol (EWS GetItem/SendItem). email:Importance and
        email:ReplyTo ([MS-ASEMAIL] 3.1.5.4) are kept: the importance as PidTagImportance (and the
        Importance/X-Priority headers), the reply addresses as ``Reply-To`` rows and header.
        A draft whose Body is MIME (Type 4) is stored as the message it is, see
        :func:`_mime_draft`. email2:Send in a draft Add is out of scope -> Status 6.

        Each ``airsyncbase:Attachments > Add`` ([MS-ASAIRS] 2.2.2.8) becomes a part of
        the composed MIME and an :class:`~pyexchangeserver.store.models.Attachment` row;
        ``added_attachments`` (when given) receives the ClientId -> FileReference pair
        for each one, which the Sync response returns. A malformed attachment is
        Status 6 like any other malformed compose value.

        The message is composed and read (a whole parse) before the transaction when the Sync
        was prepared: ``plan`` is what :func:`plan_draft_add` made of
        this Add, used while it stands. Without one (a direct caller, or a mailbox whose owner's
        addresses changed meanwhile) it is all done here, as it always was."""
        if folder.special_role != SpecialFolder.DRAFTS.value:
            return None  # only Drafts composes a draft; else Status 6 (TC25 shape)
        if app_data.find("Send") is not None:
            return None  # send-a-draft over Sync is out of scope -> Status 6
        edits = _parse_attachment_edits(app_data)
        if edits is None:
            return None  # undecodable / header-injecting attachment -> Status 6
        mailbox = session.get(Mailbox, folder.mailbox_id)
        if mailbox is None:  # pragma: no cover - a folder always has a mailbox
            return None
        try:
            importance = _parse_importance(app_data)
        except ValueError:
            return None  # an Importance that is not 0, 1 or 2 -> Status 6
        planned = plan if plan is not None and plan.stands(mailbox, header_limits) else None
        message = (
            planned.message
            if planned is not None
            else _compose_add(
                app_data, mailbox, edits, importance, header_limits, mailbox_id=folder.mailbox_id
            )
        )
        if message is None:
            return None  # a refusal: Status 6
        raw, bcc, whole_message = message.raw, message.bcc, message.whole_message
        if whole_message:
            importance = message.importance
        if planned is not None:
            for _client_id, row in edits.adds:
                row.content = _hashed(planned.files, row.content or b"")

        # Store by delivering into Drafts (folder= -> into_inbox False, so no
        # hooks/placement run). Bcc lives as recipient rows only (no header, EWS
        # parity), and a self-authored draft is marked read — no unread badge on
        # your own draft (Exchange marks drafts read).
        if planned is not None:
            item = store_delivery(session, mailbox, planned.prepared, folder=folder)
        else:
            item = deliver(session, mailbox, raw, folder=folder)
        if item.message_class != "IPM.Note":
            # deliver() classes any message carrying a METHOD'd text/calendar part as a meeting
            # message — here that is only an .ics the user ATTACHED to their own draft. The draft
            # stays a plain note (an IPM.Schedule.* draft is never recomposed or edited), and the
            # meeting properties deliver() derived from the attachment go with the class.
            item.message_class = "IPM.Note"
            item.properties.clear()
        if edits.adds and not whole_message:
            # The client's attachments are authoritative, not what deliver() re-derived from the
            # MIME it was just handed (no Content-Location, no Method): swap in the parsed rows,
            # ordinals 0.. in the order sent, so a ClientId maps to exactly one row. (A draft the
            # client sent as a whole MIME message already holds its own parts as rows; what it
            # adds besides goes after them.) The old rows are deleted FIRST, on their own: the new
            # ones take the same ordinals.
            for existing in list(item.attachments):
                item.attachments.remove(existing)
            session.flush()
        # The new rows are written by ONE flush at the end, their content put into the blob store
        # with it.
        with session.no_autoflush:
            if edits.adds:
                next_number = max((row.attach_number for row in item.attachments), default=-1) + 1
                for client_id, row in edits.adds:
                    row.attach_number = next_number
                    next_number += 1
                    item.attachments.append(row)
                    if client_id and added_attachments is not None:
                        added_attachments.append(
                            AddedAttachment(
                                client_id, attachment_file_reference(item, row), row.attach_number
                            )
                        )
            for name, address in bcc:
                item.recipients.append(
                    Recipient(
                        recipient_type=RecipientType.BCC, email_address=address, display_name=name
                    )
                )
            _store_importance(item, importance)
            item.is_read = True
        session.flush()
        return item

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: Sequence[str] | None = None,
        added_attachments: list[AddedAttachment] | None = None,
        seen_attachments: Mapping[str, int] | None = None,
        header_limits: HeaderLimits = DEFAULT_LIMITS,
        plan: DraftChangePlan | None = None,
    ) -> None:
        """Apply a client Change to a mail item.

        A Drafts-role IPM.Note item carrying an airsyncbase:Body takes the 16.x
        full-compose snapshot path (recipient-list rewrite + recompose). A compose
        Change WITHOUT a Body, or any email2:Send, raises
        :class:`UnsupportedChangeError` -> per-command Status 6 (never a silent
        partial wipe). Everything else — Read/Flag/Categories anywhere, an
        IPM.Schedule.* iMIP draft whose bytes are authoritative — takes the
        metadata path, preserving the enabled S01 TC07/TC08 asserts. ``supported``
        ghosting does not apply to the snapshot path (a draft Change is the full
        compose state, so it beats ghosting).

        ``airsyncbase:Attachments > Add / Delete`` on a draft are deltas, not a snapshot
        ([MS-ASAIRS] 2.2.2.8): an attachment the Change does not mention stays. They apply
        with or without a Body (the MIME is recomposed from the stored rows either way) and
        ``added_attachments`` (when given) receives the ClientId -> FileReference pair of each
        Add. ``seen_attachments`` (ClientId -> ordinal, from the Sync layer's replay record) makes
        a replayed Add store nothing and answer with the original reference. Outside a Drafts
        IPM.Note — the Inbox, an iMIP draft — they are not applied: only Read/Flag/Categories are
        ([MS-ASCMD] 2.2.3.24).

        A Change of a draft that makes a message (every one that names a Body, and an attachment, an
        Importance or a ReplyTo besides) does the work that costs the draft's size before the
        transaction when the Sync was prepared: ``plan`` is what
        :func:`plan_draft_change` made of this Change, used while the draft is the one it was made
        for. Without one it is all done here, as it always was."""
        # A draft's row is written ONCE, by the touch that ends the change (:func:`touch_item`):
        # its new MIME and the content of its new files go in by blob I/O, which a flush before it
        # (any query makes one: a lazy load of the recipients, the properties) would pre-empt by
        # binding them to an UPDATE and INSERTs, twice their size in SQLite each, and which would
        # leave the row to be UPDATEd again, reading the MIME back to build its record again.
        with session.no_autoflush:
            if self._is_draft_compose_target(item):
                mailbox = session.get(Mailbox, item.mailbox_id)
                work = _work_of(plan, item, mailbox, seen_attachments, header_limits)
                edited = _edit_draft(
                    item,
                    mailbox,
                    app_data,
                    added_attachments,
                    seen_attachments,
                    header_limits,
                    work,
                    session.flush,
                )
                if edited.kind != "none":
                    touch_item(session, item)
                if not edited.metadata:
                    return
                read_only = edited.kind == "none"
            else:
                read_only = True
        self._apply_metadata(session, item, app_data, read_only)

    @staticmethod
    def _is_draft_compose_target(item: Item) -> bool:
        return is_compose_draft(item)

    def _apply_metadata(
        self, session: Session, item: Item, app_data: Element, read_only: bool = False
    ) -> None:
        # Read/Flag/Categories replace-in-place ([MS-ASCMD] R873/R875 / [MS-ASEMAIL]
        # "Sending E-Mail Changes to the Client"): any other element is ignored,
        # never applied or deleted, so `supported` ghosting does not apply. Each
        # present element replaces its value; an empty Flag/Categories clears it.
        touched = False
        read = app_data.find("Read")
        if read is not None and read.text is not None:
            if read_only and [child.tag for child in app_data.children] == ["Read"]:
                # A Change that carries the read state ALONE is a read-state toggle: a number
                # that EWS reports as t:ReadFlagChange (see :func:`update_item`).
                update_item(session, item, is_read=read.text == "1")
                return
            item.is_read = read.text == "1"
            touched = True
        flag_el = app_data.find("Flag")
        if flag_el is not None:
            _apply_flag(item, flag_el)
            touched = True
        categories_el = app_data.find("Categories")
        if categories_el is not None:
            _apply_categories(item, categories_el)
            touched = True
        if touched:
            touch_item(session, item)
