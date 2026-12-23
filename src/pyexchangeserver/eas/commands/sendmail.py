"""SendMail / SmartReply / SmartForward ([MS-ASCMD] 2.2.1.17/19/20).

EAS clients submit outbound mail over the protocol; the server injects it into
the outbound queue. Success is an empty HTTP 200 (no body). A retried send
carrying a seen ClientId is answered with Status 118 (MessagePreviouslySent)
rather than re-sent, and a message naming no recipient at all draws Status 119
and is never submitted. A request that gives no ClientId is known by the Message-ID the client
wrote in its message and by what it says (:mod:`~pyexchangeserver.smtp.sendkey`): its
retry is answered as the first send was, with the empty 200, and nothing is made
again.

SmartReply/SmartForward reference an original item through their Source: a
malformed InstanceId is Status 104 (format check only — recurrence-instance
resolution is a later refinement), and an ItemId that no longer exists in the
mailbox is Status 150. A valid source relays the client-composed MIME as-is
(the client typically includes the quoted original); server-side merge of the
original body is a later refinement. The one documented exception is an
absence-gated threading-header stamp: when the client MIME carries NEITHER
In-Reply-To NOR References, the source message's Message-ID is best-effort stamped
as both so a minimal client's reply still threads (iOS composes its own headers,
so this fires only for minimal clients); any parse/serialize failure relays the
original bytes untouched (threading is enrichment, delivery is the contract).

An AccountId naming anything but the primary account draws Status 166
([MS-ASCMD] 2.2.3.162.8) — after the message is sent, matching Exchange.

Request validation ([MS-ASCMD] 2.2.2 common statuses): a ClientId over the schema's 40 characters
is 103; a Source ItemId / LongId that cannot be parsed is 106 (one that parses but names nothing
is 150); a LongId together with an ItemId or FolderId, or an InstanceId with no item to apply it
to, is 105; MIME with no header at all is 107.

SmartForward of a calendar item ([MS-ASCMD] 2.2.1.19): with the client's MIME the server attaches
the appointment (an ``invite.ics``) unless ReplaceMime says the client's MIME is the whole message;
the 16.x ``Forwardees`` + ``airsyncbase:Body`` form (no MIME at all) is composed here -- the
recipients from the Forwardees, the comment from the Body, the appointment attached. An InstanceId
on a forwarded item that does not recur is 146, one that names no occurrence is 150; the
Forwardees form combined with Mime / SaveInSentItems / ReplaceMime / TemplateID is 178, and one
that cannot be read (or is aimed at something that is not a calendar item) is 179. A comment of
more than 1 MiB (the Body's plain text, in UTF-8) is 120: no client sends one, and a Body is
read only as far as it takes to tell (:func:`~pyexchangeserver.meetings.plain_text_within`).

The three phases of a send. A message of
megabytes takes seconds to parse, check, rewrite and read, and a write transaction that did it held
the database's one write lock for all of them, so every other writer gave up at its 5 s timeout. So
the three commands are split, and the work is done before the transaction opens:

* READ (:func:`_read`, short): the request's own checks, then the facts the send depends on, from a
  read-only session that is closed before anything else runs: the source item, who the caller is
  (:class:`~pyexchangeserver.sendidentity.CallerIdentity`), whether the device already used the
  ClientId. Header-block parses and indexed queries only.
* COMPUTE (:func:`_compute`, no session): the header limits, the threading stamp, SmartForward's
  attachment merge, the identity rewrite and the whole message made ready to send
  (:func:`~pyexchangeserver.smtp.submission.prepare_submission`). A large message holds its
  large-send slot from here until the transaction has ended.
* COMMIT (:func:`_commit`, the write transaction): re-check what may have changed since (the
  source, the ClientId, the caller's identity) and store what was prepared
  (:func:`~pyexchangeserver.smtp.submission.commit_submission`). A fact that changed is read and
  prepared again, inside the transaction, which is what every send did before.

The Forwardees form has the same three phases with facts of its own (:func:`_read_form`,
:func:`_compute_form`, :func:`_commit_form`). It was the last send
composed inside the write transaction, and the Body it converts is a text of the size of the
request: tens of MiB of it were made into text (a second of CPU a MiB for HTML dense in tags, up
to 21 x its size in memory for a text of short lines) with every other writer waiting.

The transport runs the first two (the :class:`~.base.Preparer` registered at the end of this
module) and hands the result to the handler as ``ctx.prepared``. A handler called without it (a
test, or a request the read step left to the handler) does all three itself, in the caller's
transaction: one code path.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from email.message import EmailMessage
from email.utils import parseaddr

from sqlalchemy import select
from sqlalchemy.orm import Session

from ... import replystate
from ...compose import AttachedFiles, header_safe, keep_default_body_part
from ...content.headeredit import edit_headers, has_content
from ...content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_POLICY,
    SMTP_POLICY,
    HeaderLimits,
    MessageLimitError,
    parse_bytes,
    parse_headers,
)
from ...content.mime import (
    defang_headers,
    fit_addresses,
    format_address,
    header_section,
    parse_message,
    straighten_headers,
)
from ...content.reading import MessageReading
from ...content.recurrence import parse_instant
from ...meetings import RECURRENCE_KEY, calendar_item_ics, own_addresses, plain_text_within
from ...sendidentity import (
    CallerIdentity,
    aligned_envelope_sender,
    gate_changes_headers,
    gate_send_identity,
    read_caller_identity,
)
from ...smtp.sendkey import AlreadySentError, fingerprint_of
from ...smtp.submission import (
    PreparedSubmission,
    commit_submission,
    large_message_slot,
    prepare_submission,
)
from ...store import (
    Attachment,
    Folder,
    Item,
    OutboundMessage,
    RecipientType,
    User,
    user_by_address,
)
from ..dataclasses.calendar import occurrence_named
from ..dataclasses.datatypes import parse_int
from ..wbxml import Element
from .base import (
    INSTANCE_ID_RE,
    PRIMARY_ACCOUNT_ID,
    EasContext,
    Preparer,
    ReadContext,
    command,
    mailbox_for,
)

logger = logging.getLogger(__name__)

COMPOSE = "ComposeMail"

#: ComposeMail.xsd caps a ClientId at 40 characters ([MS-ASCMD] 2.2.3.28.1).
MAX_CLIENT_ID_LENGTH = 40

#: Message classes of the items a 16.x ``Forwardees`` forward may aim at: calendar items
#: ([MS-ASCMD] 2.2.3.169), i.e. an appointment or a meeting message.
_CALENDAR_CLASSES = ("IPM.Appointment", "IPM.Schedule.Meeting")

#: The longest comment a ``Forwardees`` forward takes: the plain text of its Body (the text, or the
#: HTML turned into text), at most 1 MiB in UTF-8. No client sends more than a few lines, and the
#: form cost about 18 x its comment in memory (62 x for the dearest text), in the request's write
#: transaction: two comments of 60 MiB at once from a signed-in device
#: reached the service's MemoryMax. A longer one is answered Status 120 (MailSubmissionFailed), as
#: a message over the header limits is. The owner's decision, 2026-10-30. The Body is read only as
#: far as it takes to tell that its text is longer, so a Body of any size costs about
#: what a comment at the cap does.
FORWARDEES_COMMENT_MAX_BYTES = 1024 * 1024

#: How many characters of a text :func:`_utf8_size` encodes at a time.
_UTF8_PIECE_CHARS = 1 << 16


def _mime_bytes(request: Element) -> bytes | None:
    mime = request.find("Mime")
    if mime is None:
        return None
    if mime.data is not None:
        return mime.data
    if mime.text is not None:
        return mime.text.encode("utf-8")
    return None


def _client_id_used(session: Session, device_id: int, client_id: str) -> bool:
    """Whether the device has sent a message under this ClientId: the row of that send is the
    retry-dedupe record (:class:`~pyexchangeserver.store.OutboundMessage`, never deleted)."""
    return (
        session.scalar(
            select(OutboundMessage).where(
                OutboundMessage.device_id == device_id,
                OutboundMessage.client_id == client_id,
            )
        )
        is not None
    )


def _already_sent(ctx: EasContext, client_id: str) -> bool:
    return _client_id_used(ctx.session, ctx.device.id, client_id)


def _status(command_tag: str, status: str) -> Element:
    response = Element(COMPOSE, command_tag)
    response.add(Element(COMPOSE, "Status", text=status))
    return response


def _recurs(item: Item) -> bool:
    return any(p.prop_key == RECURRENCE_KEY and p.value_text for p in item.properties)


def _instance_status(item: Item, instance_text: str, command_tag: str) -> str | None:
    """The status an InstanceId draws against the item it is applied to, or None when it is fine.

    SmartForward of an occurrence of something that does not recur is 146 ([MS-ASCMD] status
    table: "tried to forward an occurrence of a meeting that has no recurrence"); an InstanceId
    that names no occurrence of a recurring item -- or one that was deleted -- is 150 ("the
    InstanceId ... could not be found in the mailbox"). SmartReply is spec'd only for the second:
    an InstanceId on a reply to a non-recurring item is left alone, as it always was. A single day
    of somebody's series is served with the InstanceId that is its own: that names the item.
    """
    if occurrence_named(item, instance_text) is None:
        return None
    if not _recurs(item):
        return "146" if command_tag == "SmartForward" else None
    from ...occurrences import series_of  # lazy: occurrences imports meetings

    series = series_of(item)
    at = parse_instant(instance_text)
    if series is None or at is None:
        return None  # a pattern this server cannot expand: nothing to judge it against
    entry = series.entry(at)
    if not series.is_occurrence(at) or (entry is not None and entry.get("Deleted")):
        return "150"
    return None


#: The classes whose items are messages a reply or forward can mark (not a calendar item).
_MAIL_CLASSES = ("IPM.Note", "IPM.Schedule")


def _answer_verb(
    command_tag: str,
    recipients: Iterable[tuple[int, str]],
    answered: frozenset[str],
    own: frozenset[str],
) -> int:
    """The reply state SmartReply / SmartForward leaves on the source message ([MS-OXOMSG]
    2.2.1.14). SmartReply does not say whether it is a reply to all, so the answer is: a reply that
    is also addressed to someone the source went to, beyond the sender and the owner, is a reply to
    all; otherwise a reply to the sender.

    A pure function of plain facts, so that the send can work it out before its transaction:
    ``recipients`` are the source's ``(recipient type, address)`` rows, ``answered`` the lower-cased
    To and Cc addresses of the message sent, ``own`` the owner's addresses
    (:func:`~pyexchangeserver.meetings.own_addresses`)."""
    if command_tag == "SmartForward":
        return replystate.FORWARD
    sender = {address.strip().lower() for kind, address in recipients if kind == RecipientType.ORIG}
    others = (
        {
            address.strip().lower()
            for kind, address in recipients
            if kind in (RecipientType.TO, RecipientType.CC)
        }
        - own
        - sender
    )
    return replystate.REPLY_TO_ALL if others & answered else replystate.REPLY_TO_SENDER


def _smart_source_status(
    session: Session, user: User, request: Element, command_tag: str
) -> tuple[str | None, Item | None]:
    """Validate a SmartReply/SmartForward Source ([MS-ASCMD] 2.2.3.173).

    Returns ``(status, source_item)``: a non-None status short-circuits the
    handler, and the resolved source ``Item`` (when one resolves) feeds the
    threading-header fallback, the SmartForward attachments and the calendar forward in
    :func:`_read`. It only reads, so ``session`` may be a read-only one.

    An InstanceId whose FORMAT is invalid is Status 104 ([MS-ASCMD] R578, S18_TC03). A LongId
    next to an ItemId or FolderId ("MUST NOT be present"), or an InstanceId with no ItemId /
    LongId to apply to, is 105; an ItemId or LongId that cannot be parsed into an id is 106
    ("different from an ID in the proper format that does not resolve"); one that parses but
    names nothing in the mailbox is 150 ([MS-ASCMD] R4930, S21_TC13). A well-formed InstanceId is
    then judged against the item (:func:`_instance_status`). A Source with neither ItemId nor
    LongId (a FolderId alone) resolves nothing and the request relays.
    """
    source = request.find("Source")
    if source is None:
        return None, None
    instance_el = source.find("InstanceId")
    if instance_el is not None and (
        instance_el.text is None or INSTANCE_ID_RE.fullmatch(instance_el.text) is None
    ):
        return "104", None
    item_el = source.find("ItemId")
    long_el = source.find("LongId")
    has_item = item_el is not None and bool(item_el.text)
    has_long = long_el is not None and bool(long_el.text)
    if has_long and (has_item or source.find("FolderId") is not None):
        return "105", None
    if instance_el is not None and not (has_item or has_long):
        return "105", None
    if not (has_item or has_long):
        return None, None
    mailbox = mailbox_for(session, user)
    if has_item:
        # The ItemId is a mailbox-unique ServerId (str(mid)), so resolve it directly
        # by mid within the mailbox. Source FolderId is only a hint and must not gate
        # the lookup: a Sync item ServerId carries no collection id, so a client that
        # derives the Source FolderId from it puts the mid there rather than a real
        # folder id (MS-ASHTTP S01_TC05/TC06 SmartForward/SmartReply an item the
        # SaveInSent copy just created).
        assert item_el is not None
        mid = parse_int(item_el.text)
        if mid is None:
            return "106", None
        item = session.scalar(select(Item).where(Item.mailbox_id == mailbox.id, Item.mid == mid))
    else:
        assert long_el is not None
        fid_text, _sep, mid_text = (long_el.text or "").partition(":")
        fid, mid = parse_int(fid_text), parse_int(mid_text)
        if fid is None or mid is None:
            return "106", None
        item = session.scalar(
            select(Item)
            .join(Folder, Item.folder_id == Folder.id)
            .where(Item.mailbox_id == mailbox.id, Folder.fid == fid, Item.mid == mid)
        )
    # A mid that resolves to no item in the mailbox is Status 150 (MS-ASCMD S21_TC13 deletes the
    # source first); anything else relays.
    if item is None:
        return "150", None
    if instance_el is not None and instance_el.text:
        status = _instance_status(item, instance_el.text, command_tag)
        if status is not None:
            return status, None
    return None, item


def _threading_stamp(raw: bytes, source_msgid: str) -> tuple[tuple[str, str], ...]:
    """The fields :func:`_thread_from_source` writes (In-Reply-To and References, both the source's
    Message-ID), or none when the client MIME carries one of them already or its header block
    cannot be read. Read from the header block alone."""
    try:
        head = parse_bytes(header_section(raw), SMTP_POLICY)
        # (a field with nothing in it is no threading: the stamp replaces it)
        if has_content(head, "In-Reply-To") or has_content(head, "References"):
            return ()  # client already threaded -> relay untouched
    except Exception:  # noqa: BLE001 - best-effort enrichment; never fail a send
        return ()
    return (("In-Reply-To", source_msgid), ("References", source_msgid))


def _thread_from_source(raw: bytes, source_msgid: str) -> bytes:
    """Stamp In-Reply-To/References from ``source_msgid`` iff the client MIME
    carries NEITHER — best-effort, relaying the ORIGINAL bytes on any failure.

    The stamp is two fields written last in the HEADER BLOCK
    (:func:`~pyexchangeserver.content.headeredit.edit_headers`), and nothing else changes: every
    other field and the whole body keep their bytes. Whether the client threaded the message
    already is read from its header block too: the message is not parsed whole for either.

    ``enforce_send_identity`` short-circuits byte-identical on the common
    authorized path, so this changes the bytes where none changed
    before — precisely for the minimal clients whose MIME is most likely
    malformed; hence the broad guard (threading is enrichment, delivery is the
    contract). The stamp is the source msgid alone, not Exchange's full ancestor
    chain (the direct parent is still found locally; external MUAs see a
    shallower References chain — accepted).

    A reply whose message nothing else changes before the wire message is made does not come
    through here at all: its fields are written by the wire message's own header edit
    (:func:`_compute`, ``prepare_submission(thread=...)``), the same bytes without a copy of the
    message beside it.
    """
    fields = _threading_stamp(raw, source_msgid)
    if not fields:
        return raw
    try:
        return edit_headers(raw, add=fields)
    except Exception:  # noqa: BLE001 - best-effort enrichment; never fail a send
        return raw


def _threads_with_the_wire_message(identity: CallerIdentity, source: _Source, raw: bytes) -> bool:
    """Whether the threading stamp can be written by the wire message's own header edit rather than
    in a copy of the message: nothing between the two changes the
    header block. That is the case when no attachment merge follows (the merge is made of the
    threaded message) and the identity gate leaves the header block as it is (it writes its From
    and Sender last, after the stamp). :func:`~pyexchangeserver.smtp.submission.prepare_submission`
    sees to the rest (line ends, an encoded word in the stamp)."""
    return (
        not source.attachments
        and source.calendar is None
        and not gate_changes_headers(identity, raw)
    )


def _replace_mime(request: Element) -> bool:
    """True iff the request carries ReplaceMime ([MS-ASCMD] 2.2.3.128.1).

    ReplaceMime is a SmartForward-only presence flag (ComposeMail code page
    0x21/0x09, a direct child of the command element alongside Source/Mime/
    ClientId) telling the server the client's MIME is authoritative and
    REPLACES the original message outright — the server must not merge/append
    anything from the source item. Presence-only, like ``SaveInSentItems``
    just below in :func:`_handle`; its text/value (if any) is irrelevant.
    """
    return request.find("ReplaceMime") is not None


def _has_calendar_part(message: EmailMessage) -> bool:
    return any(part.get_content_type() == "text/calendar" for part in message.walk())


def _is_appointment(item: Item) -> bool:
    return item.message_class.startswith("IPM.Appointment")


def _merge_forward_attachments(
    raw: bytes, source_item: Item | _Source, calendar: tuple[str, str] | None = None
) -> bytes:
    """SmartForward: re-attach the source item's stored attachments onto the
    client's forwarded MIME (the client inlines the quoted body; the attachments
    are what the server must supply), and -- for a forwarded appointment -- the appointment
    itself as ``invite.ics`` (``calendar`` is its ``(VCALENDAR, METHOD)``;
    [MS-ASCMD] 2.2.1.19: the server includes the original with the outgoing message when
    SmartForward is applied to an appointment). Best-effort: on any parse/serialize failure
    relay the client bytes unchanged, but LOG a warning -- a silent failure here
    re-introduces the exact data loss this fixes.

    ``source_item`` is the stored item, or the facts the read step copied from it
    (:class:`_Source`): all this reads is its ``mid`` and ``attachments``.

    The merged message is composed without a tree that holds the files encoded
    (:class:`~pyexchangeserver.compose.AttachedFiles`): the client's MIME is
    parsed (it is the quoted text, kilobytes), each source file gets a placeholder in its part, and
    the files are written, base64, in pieces into the one buffer the merged message is. At 45 MiB
    of photos the merge peaked at 4.7 x the message with the encoded text in the tree and the
    generator's buffers; it is now the message and a piece above what holds the files. What holds
    them while it runs is the rows ``source_item`` carries (the read step's copies, their bytes
    shared with the store's rows): the message is the one new copy.
    """
    if not source_item.attachments and calendar is None:
        return raw
    try:
        # SMTP_POLICY: the same policy _thread_from_source parses under.
        message = parse_bytes(raw, SMTP_POLICY)
        assert isinstance(message, EmailMessage)
        files = AttachedFiles(message)
        if source_item.attachments:
            files.append(list(source_item.attachments), 0)
        if calendar is not None and not _has_calendar_part(message):
            _attach_calendar(message, *calendar)
        return files.as_bytes()
    except Exception:  # noqa: BLE001 - best-effort; never fail a send over this
        logger.warning(
            "SmartForward attachment merge failed for mid=%s; relaying without originals",
            source_item.mid,
        )
        return raw


def _attach_calendar(message: EmailMessage, vcalendar: str, method: str) -> None:
    """Attach a calendar item as ``invite.ics``: an attachment, never the message's own iCalendar
    part -- the forwarder is not the organizer, and iMIP (RFC 6047) lets only the organizer send
    the REQUEST itself."""
    keep_default_body_part(message)  # a client MIME with no Content-* header would lose its body
    message.add_attachment(
        vcalendar, subtype="calendar", filename="invite.ics", params={"method": method}
    )


def _source_instance(request: Element) -> str | None:
    """The Source's InstanceId text, if it names one."""
    source = request.find("Source")
    instance_el = source.find("InstanceId") if source is not None else None
    return instance_el.text if instance_el is not None else None


def _forwardees_form(request: Element) -> bool:
    """Whether this SmartForward is the 16.x form that carries no MIME: ``Forwardees`` and/or
    ``airsyncbase:Body`` ([MS-ASCMD] 2.2.3.169)."""
    return request.find("Forwardees") is not None or request.find("Body") is not None


def _forwardees(request: Element) -> list[tuple[str, str]] | None:
    """The ``(name, address)`` of every Forwardee, or None when the element cannot be read
    (no Forwardee in it, a Forwardee without a usable Email)."""
    container = request.find("Forwardees")
    if container is None:
        return []
    people: list[tuple[str, str]] = []
    for forwardee in container.children:
        if forwardee.tag != "Forwardee":
            return None
        email_el, name_el = forwardee.find("Email"), forwardee.find("Name")
        address = parseaddr((email_el.text or "").strip() if email_el is not None else "")[1]
        if not re.fullmatch(r"[^@\s]+@[^@\s]+", address):
            return None
        people.append(((name_el.text or "").strip() if name_el is not None else "", address))
    return people or None


def _forward_body(request: Element) -> tuple[int, str] | None:
    """The ``airsyncbase:Body`` of the Forwardees form as ``(Type, Data)``: Type 1 is text and Type
    2 HTML, and ``(1, "")`` is no Body, or one with no Data. None when the Body cannot be read
    (another Type, a Type that is no number).

    This only reads the request, and the text is the very string the request's tree holds (the
    Data of tens of MiB the request carried): its conversion to the comment is the compute step's
    (:func:`_compute_form`), which reads it only as far as the cap on the comment lets it.
    """
    body = request.find("Body")
    if body is None:
        return 1, ""
    type_el = body.find("Type")
    kind = 1 if type_el is None else parse_int(type_el.text)
    if kind is None or kind not in (1, 2):
        return None
    data = body.find("Data")
    if data is None or not data.text:
        return kind, ""
    return kind, data.text


def _utf8_size(text: str) -> int:
    """The length of ``text`` in UTF-8, counted a piece at a time: the text may be tens of MiB and
    about to be refused for being so, and encoded whole it would be one copy of it more.
    (``surrogatepass``: a count never raises, whatever the text holds.)"""
    return sum(
        len(text[start : start + _UTF8_PIECE_CHARS].encode("utf-8", "surrogatepass"))
        for start in range(0, len(text), _UTF8_PIECE_CHARS)
    )


def _forward_subject(subject: str) -> str:
    stripped = subject.strip()
    return stripped if re.match(r"(?i)(fw|fwd)\s*:", stripped) else f"FW: {stripped}"


# --------------------------------------------------------------------------- #
# The three phases of a send (see the module docstring)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Source:
    """What the read step copied from the SmartReply / SmartForward source item: plain data that
    outlives the read-only session, and the item's ``change_number`` the commit checks it by (every
    change to an item stamps a new one).

    ``recipients`` are the ``(recipient type, address)`` rows of a SmartReply's source, for
    :func:`_answer_verb`. ``attachments`` and ``calendar`` are only read for a SmartForward that
    merges the source into the client's message (not ReplaceMime): the attachments as TRANSIENT
    rows, which no session ever saw (:class:`~pyexchangeserver.compose.AttachedFiles` reads their
    columns and nothing else), and the appointment's ``(VCALENDAR, METHOD)``.

    The compute step lets go of the attachments' bytes once the merge has used them
    (:func:`_let_go_of_the_files`); the rows stay, without their ``content``.

    ``calendar_error`` is what working the appointment out raised, if it did. The old handler did
    that only once the message had passed 120, 118, 107 and 119 and been stamped for threading; the
    read step does it before any of them, so a request one of them answers must still get its
    answer. :func:`_compute` raises the exception at the point the old handler would have.
    """

    mid: int
    change_number: int
    internet_message_id: str | None
    message_class: str
    recipients: tuple[tuple[int, str], ...]
    attachments: tuple[Attachment, ...]
    calendar: tuple[str, str] | None
    calendar_error: Exception | None = None


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found, for a request that is a send: all the compute step needs, and
    all the commit checks again.

    ``raw`` is the client's MIME as it came. ``client_used`` is whether the device had already sent
    under this ClientId (False for a device not seen yet). ``read_copy`` is whether a copy of the
    message will be stored here (a Sent copy was asked for, or a recipient the header block names
    has a mailbox here), which tells the compute step to read the message in advance for it; it is
    only a guess for the recipients, as the commit works out who is local from the database as it
    stands. ``identity`` is who the caller is for the identity gate, and ``own`` the mailbox
    owner's own addresses for the reply state.
    """

    command_tag: str
    client_id: str | None
    raw: bytes
    save: bool
    invalid_account: bool
    client_used: bool
    read_copy: bool
    identity: CallerIdentity
    own: frozenset[str]
    source: _Source | None
    header_limits: HeaderLimits


@dataclass(slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`. ``status`` is the answer reached without a
    send (120, 118, 107 or 119), else ``submission`` is the message made ready and ``verb`` the
    reply state its source is left with (None when it has no source, or one that is no message).

    The commit takes ``submission`` out of this object once it has stored it (:func:`_commit`),
    which the request's context holds until the request ends: the wire message and the decoded
    files of its reading (1.8 x the message of a forward of photos) must not be alive while the
    source's row is rebuilt to mark it answered, which costs twice that row's MIME in SQLite's
    memory."""

    facts: _Facts
    status: str | None = None
    submission: PreparedSubmission | None = None
    verb: int | None = None


@dataclass(frozen=True, slots=True)
class _Answer:
    """A request the read step answers with a Status: nothing is prepared."""

    status: str


@dataclass(frozen=True, slots=True)
class _FormFacts:
    """What the read step found, for a SmartForward in its ``Forwardees`` form that the cheap
    answers (178, 179, 119, 118) let through: all the compute step needs, and what the commit
    checks again.

    ``body`` is the Body's Data as the request's tree holds it (the very string, not a copy: it may
    be tens of MiB) and ``body_type`` its Type. The rest is plain data of the appointment and of the
    caller: the ``subject`` the forward is titled by, the owner's ``owner_name`` and
    ``owner_address`` (the From), the source's ``source_mid`` and ``source_change_number`` (the
    commit's check that it is the appointment that was read), and the appointment as ``calendar``,
    its ``(VCALENDAR, METHOD)``, worked out here with the session that has it. ``calendar_error``
    is what working it out raised, if it did: the old form did that after the cap on the comment,
    so a refusal for the cap must still be told as one, and the compute step raises it where the
    old form did. ``identity`` is who the caller is for the identity gate.
    """

    client_id: str | None
    people: tuple[tuple[str, str], ...]
    body_type: int
    body: str
    subject: str
    owner_name: str
    owner_address: str
    source_mid: int
    source_change_number: int
    calendar: tuple[str, str] | None
    calendar_error: Exception | None
    identity: CallerIdentity
    invalid_account: bool


@dataclass(slots=True)
class _FormPrepared:
    """What the compute step made of :class:`_FormFacts`. ``status`` is 120 when the comment is over
    the cap, else ``submission`` is the message made ready, which the commit takes out of this
    object as it stores it (as :class:`_Prepared`'s)."""

    facts: _FormFacts
    status: str | None = None
    submission: PreparedSubmission | None = None


def _any_local_recipient(session: Session, raw: bytes) -> bool:
    """Whether a To / Cc / Bcc address in ``raw``'s header block has a mailbox here.

    Only a guess, made from the header block alone (a whole-message parse is for the compute step)
    and left unmade for a block over the default limit, which the compute step refuses. The
    compute step uses it to read the message in advance when a copy of it will be stored; the
    commit does not depend on it (it works out who is local itself, and reads the message then if
    the guess was wrong).
    """
    block = header_section(raw)
    if len(block) > DEFAULT_MAX_HEADER_BYTES:
        return False
    try:
        parsed = parse_message(defang_headers(block))
    except Exception:  # noqa: BLE001 - a guess: the compute step meets a message that cannot be read
        return False
    seen: set[str] = set()
    for person in (*parsed.to, *parsed.cc, *parsed.bcc):
        key = person.address.lower()
        if key not in seen:
            seen.add(key)
            if user_by_address(session, person.address) is not None:
                return True
    return False


def _transient_attachment(row: Attachment) -> Attachment:
    """A copy of ``row`` that belongs to no session: the columns
    :class:`~pyexchangeserver.compose.AttachedFiles` reads, with the content bytes shared. Never
    given an item or added to a session (it would be written)."""
    return Attachment(
        attach_number=row.attach_number,
        name=row.name,
        content_type=row.content_type,
        content_id=row.content_id,
        content_location=row.content_location,
        is_inline=row.is_inline,
        content=row.content,
    )


def _source_facts(
    rc: ReadContext, item: Item, request: Element, command_tag: str, *, merge: bool
) -> _Source:
    """The plain facts of the source ``item``. ``merge``: the compute step will merge its
    attachments (and, for an appointment, the appointment itself) into the client's message."""
    attachments: tuple[Attachment, ...] = ()
    calendar: tuple[str, str] | None = None
    calendar_error: Exception | None = None
    if merge and command_tag == "SmartForward" and not _replace_mime(request):
        attachments = tuple(_transient_attachment(row) for row in item.attachments)
        if _is_appointment(item):
            mailbox = mailbox_for(rc.session, rc.user)
            try:
                calendar = calendar_item_ics(mailbox, item, instance_id=_source_instance(request))
            except Exception as exc:  # noqa: BLE001 - kept for _compute to raise where it always did
                calendar_error = exc
    recipients: tuple[tuple[int, str], ...] = ()
    if command_tag == "SmartReply":
        recipients = tuple((int(r.recipient_type), r.email_address or "") for r in item.recipients)
    return _Source(
        mid=item.mid,
        change_number=item.change_number,
        internet_message_id=item.internet_message_id,
        message_class=item.message_class,
        recipients=recipients,
        attachments=attachments,
        calendar=calendar,
        calendar_error=calendar_error,
    )


def _let_go_of_the_files(source: _Source) -> None:
    """Drop the bytes of the source's attachment rows, once the merge has made its message of them.

    The rows are the read step's copies (:func:`_transient_attachment`: no session ever saw them,
    their bytes are the store's rows' own), kept in the facts for the whole request, and nothing
    reads them after the merge: the message that is sent carries the files, and the reading of it
    (:func:`~pyexchangeserver.smtp.submission.prepare_submission`) decodes them again. Held through
    that reading they were 0.7 x the message more at the send's peak (2.9 x with them, 2.2 x
    without, for a phone's SmartForward of 8 MiB of photos). A preparation
    made again inside the transaction reads the source anew, so these rows are not used twice.
    """
    for row in source.attachments:
        row.content = None


def _read(rc: ReadContext, command_tag: str) -> _Facts | _FormFacts | _Answer:
    """READ: the request's own checks, then the facts of a send. Reads only (cheap queries and
    header-block parses), so ``rc.session`` may be read-only and is closed straight after.

    The checks run in the order the answers always had: 104, 103 (ClientId), the Source's statuses,
    the Forwardees form (:func:`_read_form`: 178, 179, 119, 118), 103 (no Mime), 107 (empty Mime).
    What they leave is answered after :func:`_compute` has done 120, 118, 107 and 119, in that
    order.
    """
    request = rc.request
    if request is None:
        return _Answer("104")  # invalid content
    client_el = request.find("ClientId")
    client_id = client_el.text if client_el is not None else None
    if client_id is not None and len(client_id) > MAX_CLIENT_ID_LENGTH:
        # ComposeMail.xsd: a ClientId is at most 40 characters ([MS-ASCMD] 2.2.3.28.1) -- the
        # request does not follow the schema (common Status 103).
        return _Answer("103")
    source_item: Item | None = None
    if command_tag != "SendMail":
        source_status, source_item = _smart_source_status(rc.session, rc.user, request, command_tag)
        if source_status is not None:
            return _Answer(source_status)
    if command_tag == "SmartForward" and _forwardees_form(request):
        return _read_form(rc, request, source_item, client_id)
    if request.find("Mime") is None:
        # The required Mime element is absent: the request XML does not follow
        # the schema -> common Status 103 ([MS-ASCMD] R4817, S21_TC08).
        return _Answer("103")
    raw = _mime_bytes(request)
    if not raw:
        return _Answer("107")  # Mime present but empty
    # Every header block of the message is written as the parser reads it before anything reads the
    # message: SendMail, SmartReply and SmartForward all
    # take their MIME here.
    raw = straighten_headers(raw, rc.header_limits)

    account_el = request.find("AccountId")
    # A retry of a send already made: answered 118 by the compute step, which then has no use for
    # the rest (the iPhone retries a send that took long, and the source's attachments can be tens
    # of MiB).
    client_used = bool(
        client_id and rc.device is not None and _client_id_used(rc.session, rc.device.id, client_id)
    )
    source = None
    if source_item is not None:
        source = _source_facts(rc, source_item, request, command_tag, merge=not client_used)
    save = request.find("SaveInSentItems") is not None
    return _Facts(
        command_tag=command_tag,
        client_id=client_id,
        raw=raw,
        save=save,
        invalid_account=account_el is not None and account_el.text != PRIMARY_ACCOUNT_ID,
        client_used=client_used,
        read_copy=not client_used and (save or _any_local_recipient(rc.session, raw)),
        identity=read_caller_identity(rc.session, rc.user),
        own=(
            own_addresses(mailbox_for(rc.session, rc.user))
            if source is not None and command_tag == "SmartReply"
            else frozenset()
        ),
        source=source,
        header_limits=rc.header_limits,
    )


def _read_form(
    rc: ReadContext, request: Element, source_item: Item | None, client_id: str | None
) -> _FormFacts | _Answer:
    """READ for SmartForward in its 16.x ``Forwardees`` form: the recipients are the Forwardees,
    the text is the Body, the appointment rides as ``invite.ics``, and a copy is filed in Sent
    Items. ``Mime`` / ``SaveInSentItems`` / ``ReplaceMime`` / ``rm:TemplateID`` MUST NOT accompany
    these elements (Status 178), which are valid only when forwarding a calendar item and must be
    readable (Status 179).

    The answers that need nothing but the request, the source and the ClientId are given here, in
    the order they always had: 178, 179, 119 (a Body and nobody to send it to), 118 (the ClientId
    was used). The cap on the comment (120) is the next answer and comes after those: the retry of
    a send made before the cap existed (a comment of any size was sent then) is still told it was
    sent, never that it failed. It needs the Body converted, which is the compute step's.

    The appointment is worked out here (``calendar_item_ics``), with the session that has it: a
    detached item would fail on the first relationship nobody loaded. It is the cost of the
    appointment and not of the Body, which is what the cap is for.
    """
    if any(
        request.find(tag) is not None
        for tag in ("Mime", "SaveInSentItems", "ReplaceMime", "TemplateID")
    ):
        return _Answer("178")
    if source_item is None or not source_item.message_class.startswith(_CALENDAR_CLASSES):
        return _Answer("179")
    people = _forwardees(request)
    body = _forward_body(request)
    if people is None or body is None:
        return _Answer("179")
    if not people:
        return _Answer("119")  # a Body and nobody to send it to
    if client_id and rc.device is not None and _client_id_used(rc.session, rc.device.id, client_id):
        return _Answer("118")
    mailbox = mailbox_for(rc.session, rc.user)
    owner = mailbox.owner
    calendar: tuple[str, str] | None = None
    calendar_error: Exception | None = None
    try:
        calendar = calendar_item_ics(mailbox, source_item, instance_id=_source_instance(request))
    except Exception as exc:  # noqa: BLE001 - kept for _compute_form to raise where the form did
        calendar_error = exc
    account_el = request.find("AccountId")
    return _FormFacts(
        client_id=client_id,
        people=tuple(people),
        body_type=body[0],
        body=body[1],
        subject=source_item.subject or "",
        owner_name=owner.display_name or "",
        owner_address=owner.primary_address,
        source_mid=source_item.mid,
        source_change_number=source_item.change_number,
        calendar=calendar,
        calendar_error=calendar_error,
        identity=read_caller_identity(rc.session, rc.user),
        invalid_account=account_el is not None and account_el.text != PRIMARY_ACCOUNT_ID,
    )


def _encoded_size(attachments: Iterable[Attachment]) -> int:
    """About what the ``attachments`` come to once they are base64 in a message: 4/3 of their
    bytes."""
    return sum(len(row.content or b"") for row in attachments) * 4 // 3


def _slot_size(facts: _Facts | _FormFacts) -> int:
    """The size of the message the send will make ready, which its large-send slot is taken by: the
    client's MIME and, for a SmartForward that merges the source in, the source's attachments as
    they will be encoded; for the Forwardees form, the memory of the Body's Data (a text of the size
    of the request, which the tree holds) and the appointment's text. What the transport waits for
    its slot by, on the event loop, before the compute step (:data:`SEND_PREPARER`), and what the
    compute step asks for again when a fact changed and the send is prepared inside the
    transaction."""
    if isinstance(facts, _FormFacts):
        calendar_size = len(facts.calendar[0]) if facts.calendar is not None else 0
        return sys.getsizeof(facts.body) + calendar_size
    source = facts.source
    return len(facts.raw) + (_encoded_size(source.attachments) if source is not None else 0)


def _compute(facts: _Facts, held: ExitStack, *, wait: bool = True) -> _Prepared:
    """COMPUTE: everything that took the write lock for seconds, with no session at all.

    Its answers keep the order they always had, after the ones :func:`_read` makes: 120 (over the
    header limits), 118 (the ClientId was used), 107 (no header field), 119 (no recipient); then the
    message is made ready to send. Where the old code stopped at the first, so does this.

    A message of 1 MiB or more takes its large-send slot before any of the work, entered on
    ``held`` so that it is let go only when the write transaction is over (:func:`_slot_size`).
    The transport has waited for it already, on the event loop, and this finds the thread inside
    it: the ask passes. ``wait`` is whether to wait for a slot where the thread is not inside one:
    a preparation made inside the transaction (:func:`_commit`'s second try) never does, since the
    transaction holds the write lock every other writer needs.
    """
    tag = facts.command_tag
    source = facts.source
    held.enter_context(large_message_slot(_slot_size(facts), wait=wait))
    limits = facts.header_limits
    reading: MessageReading | None = None
    try:
        # The message is read ONCE, and the structure check is made as
        # it is read: the same errors at the same limits as `limits.check`. A retry that is
        # answered 118 reads nothing: it is checked as it was (the check alone) and answered.
        if facts.client_used:
            limits.check(facts.raw)
        else:
            limits.check_block(facts.raw)
    except MessageLimitError as exc:
        # Over the header limit (Exchange's MaxHeaderSize / per-header cap). [MS-ASCMD] has no
        # "message too large" SendMail Status (122 is for an attachment), and the MIME does parse,
        # so it is not 107: the server declines to SUBMIT it, which is 120 MailSubmissionFailed
        # ("The server failed to submit the message for delivery"). Sizes only are logged.
        logger.warning("EAS %s refused: %s", tag, exc)
        return _Prepared(facts, status="120")
    # A header word that decodes to a line break (RFC 2047 =0D=0A) reads as a space: SendMail,
    # SmartReply and SmartForward all take their MIME here, and the parse and rewrites below
    # (identity, threading, attachment merge) must not meet one.
    raw = defang_headers(facts.raw)

    if facts.client_used:
        return _Prepared(facts, status="118")  # MessagePreviouslySent

    if not parse_headers(raw, COMPAT32_POLICY).keys():
        # Not one header field: this is not an RFC 5322 message at all (common Status 107
        # InvalidMIME -- "MIME that could not be parsed"), not merely one with no recipient.
        return _Prepared(facts, status="107")
    try:
        reading = MessageReading.of(facts.raw, limits=limits)
    except MessageLimitError as exc:
        logger.warning("EAS %s refused: %s", tag, exc)
        return _Prepared(facts, status="120")
    parsed = reading.parsed
    if not (parsed.to or parsed.cc or parsed.bcc):
        # No To/Cc/Bcc recipient at all: Status 119 and the message is NOT
        # sent ([MS-ASCMD] R4853, S21_TC09 parses the Status from the body).
        return _Prepared(facts, status="119")

    # A phone that gave a ClientId is known by it (the commit's `used_now`, Status 118). A request
    # that gave none is known by the Message-ID the client wrote in the message, by the message and
    # by its people: its retry is the same send. Taken from what the
    # client sent, before the server rewrites it: the multipart boundary of a forward's merged
    # attachments, for one, is another at every try.
    known_by = None if facts.client_id else fingerprint_of(raw)

    # Best-effort threading-header fallback (SmartReply/SmartForward only): stamp
    # the source msgid BEFORE the send so external recipients and the Sent copy
    # both benefit. Forwards thread into the parent conversation too (Exchange
    # behavior, deliberate). Fires only when a source resolved and it carries an
    # internet_message_id.
    thread: tuple[tuple[str, str], ...] = ()
    if source is not None and source.internet_message_id:
        thread = _threading_stamp(raw, source.internet_message_id)
        if thread and not _threads_with_the_wire_message(facts.identity, source, raw):
            raw = _thread_from_source(raw, source.internet_message_id)
            thread = ()

    # SmartForward only: the client inlines the quoted body but never re-uploads
    # the original's attachment bytes (that's the whole point of choosing
    # SmartForward over SendMail) -- the server supplies them here. Nothing was read for a
    # ReplaceMime: that flag makes the client's MIME authoritative and the server must not merge
    # anything into it (MS-ASCMD S17_TC07). A forwarded APPOINTMENT also goes along, as an
    # invite.ics ([MS-ASCMD] 2.2.1.19). Without either, this returns the bytes as they are. Working
    # the appointment out failed, if it did, here: after the answers above, as it always did.
    if source is not None:
        if source.calendar_error is not None:
            raise source.calendar_error
        merged = _merge_forward_attachments(raw, source, source.calendar)
        if merged is not raw:
            reading = None  # (the attachments are in it now: a new message, read for its copies)
        raw = merged
        del merged
        _let_go_of_the_files(source)

    # After all failure Statuses -- a rejected message must echo the client's
    # bytes, but everything that submits carries a server-vouched originator.
    raw = gate_send_identity(facts.identity, raw)
    sender = aligned_envelope_sender(facts.identity, raw)
    # What the reply state needs of the client's message is read from its reading now (it is a
    # pure function of the addresses), so that nothing in this frame needs the reading, or the
    # decoded files it holds, once the preparation has it.
    verb = None
    if source is not None and source.message_class.startswith(_MAIL_CLASSES):
        answered = frozenset(a.address.strip().lower() for a in (*parsed.to, *parsed.cc))
        verb = _answer_verb(tag, source.recipients, answered, facts.own)
    del parsed
    # The message and its reading go into the preparation in lists that are emptied as they are
    # taken, so that this frame no longer holds either. A merged SmartForward or a threaded reply is
    # a message of its own (the client's MIME is `facts.raw`), and once the wire copy is made
    # nothing reads it, but it was alive through the reading of the wire copy, a whole message more
    # at the peak. The reading of a client's message with LF line ends
    # cannot be shared with its wire copy, which is CRLF, and was alive through the reading of that
    # copy too, 0.7 x the message more (3.6 x the message at 8 MiB of photos): the preparation lets
    # go of it before the copy is read, when this frame does not hold it (a draft and the
    # client's own MIME are let go of the same way).
    handed = [raw]
    held_reading = [reading]
    del raw, reading
    submission = prepare_submission(
        handed.pop(),
        sender=sender,
        read_wire_copy=facts.read_copy,
        reading=held_reading.pop(),
        thread=thread,
        fingerprint=known_by,
    )
    return _Prepared(facts, submission=submission, verb=verb)


def _compute_form(facts: _FormFacts, held: ExitStack, *, wait: bool = True) -> _FormPrepared:
    """COMPUTE for the Forwardees form: the Body made into the comment, and the message composed
    and made ready to send, with no session at all.

    The slot comes first, as for every send, and is sized from the request: the memory of the Body's
    Data (a text of the size of the request, which the tree holds) and the appointment's text. A
    Body of tens of MiB is then converted two at a time at most, however many are sent, and with no
    write transaction open.

    The comment is read only as far as the cap lets it (:func:`~pyexchangeserver.meetings.
    plain_text_within`): over it is Status 120 and nothing is composed, queued or filed. The
    appointment's error, if working it out failed, is raised after that, where the form did.
    ``wait`` is as for :func:`_compute`.
    """
    held.enter_context(large_message_slot(_slot_size(facts), wait=wait))
    comment = plain_text_within(facts.body, facts.body_type, FORWARDEES_COMMENT_MAX_BYTES)
    if comment is not None and _utf8_size(comment) > FORWARDEES_COMMENT_MAX_BYTES:
        comment = None  # (the cap is the law, whatever counted the text on its way: counted again)
    if comment is None:
        # Sizes only are logged, as for the header limits: never an address or a word of the text.
        logger.warning(
            "EAS SmartForward refused: Forwardees comment over the limit of %d bytes "
            "(a Body of %d characters)",
            FORWARDEES_COMMENT_MAX_BYTES,
            len(facts.body),
        )
        return _FormPrepared(facts, status="120")
    if facts.calendar_error is not None:
        raise facts.calendar_error
    assert facts.calendar is not None
    vcalendar, method = facts.calendar
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = format_address(header_safe(facts.owner_name), facts.owner_address)
    message["To"] = ", ".join(
        format_address(header_safe(name), address) for name, address in facts.people
    )
    message["Subject"] = header_safe(_forward_subject(facts.subject))
    fit_addresses(message)
    message.set_content(comment)
    # (the comment is a text of 1 MiB at most: the tree and the text are let go of as soon as the
    # message is written, so that the message is what is alive while it is made ready and read for
    # its Sent copy)
    del comment
    _attach_calendar(message, vcalendar, method)
    composed = message.as_bytes()
    del message
    raw = gate_send_identity(facts.identity, composed)
    del composed
    sender = aligned_envelope_sender(facts.identity, raw)
    handed = [raw]  # (as in _compute: this frame no longer holds the message once it is handed on)
    del raw
    # (a Sent copy is always filed by this form: the wire message is read here, not in the commit)
    submission = prepare_submission(handed.pop(), sender=sender, read_wire_copy=True)
    return _FormPrepared(facts, submission=submission)


def _prepare_here(
    ctx: EasContext, command_tag: str, held: ExitStack
) -> _Prepared | _FormPrepared | _Answer:
    """READ and COMPUTE on the handler's own session, inside its transaction: what a handler does
    when nothing was prepared for it (the request came without a preparation, or a fact changed
    since it was made)."""
    found = _read(
        ReadContext(ctx.session, ctx.user, ctx.device, ctx.query, ctx.request, ctx.header_limits),
        command_tag,
    )
    if isinstance(found, _Facts):
        return _compute(found, held, wait=False)
    if isinstance(found, _FormFacts):
        return _compute_form(found, held, wait=False)
    return found


def _answered(command_tag: str, found: _Answer) -> Element | None:
    return _status(command_tag, found.status)


def _let_go_of_the_clients_mime(ctx: EasContext, prepared: _Prepared) -> _Facts:
    """Let go of the client's MIME, which nothing reads from here: the request's ``Mime`` element
    and the facts hold it (the very bytes), and the commit stores the wire message made of it.
    Where the wire message is another message (a Bcc header to strip, a From the gate rewrote) the
    client's was alive beside it through the INSERT of the copies, a message of megabytes more at
    the statement where SQLite holds the text of a large body twice.
    Where the two are the same bytes nothing is freed, and nothing is lost. Returns the facts the
    commit goes on with (those without the MIME)."""
    request = ctx.request
    mime = request.find("Mime") if request is not None else None
    if mime is not None:
        mime.data = None
        mime.text = None
    for made in (prepared, ctx.prepared):  # (the request's own, and the one a second try replaced)
        if isinstance(made, _Prepared):
            made.facts = replace(made.facts, raw=b"")
    return prepared.facts


def _commit(
    ctx: EasContext, command_tag: str, prepared: _Prepared, held: ExitStack
) -> Element | None:
    """COMMIT: the write transaction. Re-check what the preparation rests on, then store it.

    Three things may have changed since the facts were read, and each is looked at again with the
    same cheap reads:

    * the source item: gone is Status 150; changed (its ``change_number`` moved: an attachment
      added or removed, the item edited, moved or deleted and re-made) means the message sent must
      be the one the source holds now, so everything is read and prepared again, here;
    * the ClientId: another request from the device may have sent under it meanwhile (Status 118,
      checked after the header limits as it always was, and before the ones that need a parse);
    * the caller's identity: an alias or a grant that came or went changes what From the gate lets
      through, so a changed :class:`CallerIdentity` is prepared again too.

    A second preparation inside the transaction is what every send did before this was split, and
    cannot find anything changed again: nothing else writes while the transaction holds the lock.
    """
    session = ctx.session
    facts = prepared.facts
    mailbox = mailbox_for(session, ctx.user)
    source_item: Item | None = None
    changed: list[str] = []
    if facts.source is not None:
        source_item = session.scalar(
            select(Item).where(Item.mailbox_id == mailbox.id, Item.mid == facts.source.mid)
        )
        if source_item is None:
            return _status(command_tag, "150")  # deleted since it was read
        if source_item.change_number != facts.source.change_number:
            changed.append("the source")
    used_now = bool(facts.client_id and _already_sent(ctx, facts.client_id))
    if read_caller_identity(session, ctx.user) != facts.identity:
        changed.append("the caller's addresses")
    if prepared.status == "118" and not used_now:
        changed.append("the ClientId")  # (a 118 that was only a fact when read must still hold)
    if changed:
        # The one case in which the heavy work still runs inside the transaction: worth a line.
        logger.info(
            "EAS %s is prepared again inside its transaction: %s changed since it was read",
            command_tag,
            " and ".join(changed),
        )
        found = _prepare_here(ctx, command_tag, held)
        if isinstance(found, _Answer):
            return _answered(command_tag, found)
        assert isinstance(found, _Prepared)  # (the request does not change into the other form)
        prepared, facts = found, found.facts

    if prepared.status == "120":
        return _status(command_tag, "120")
    if used_now:
        return _status(command_tag, "118")  # MessagePreviouslySent
    if prepared.status is not None:
        return _status(command_tag, prepared.status)
    assert prepared.submission is not None
    stored, prepared.submission = prepared.submission, None
    facts = _let_go_of_the_clients_mime(ctx, prepared)
    try:
        commit_submission(
            session,
            mailbox,
            stored,
            client_id=facts.client_id,
            device_id=ctx.device.id,
            save_to_sent=facts.save,
        )
    except AlreadySentError:
        # The retry of a send that gave no ClientId, made already:
        # answered as the first was, and nothing more is done, the source not marked answered a
        # second time included.
        return _status(command_tag, "166") if facts.invalid_account else None
    del stored  # (the rows are written: nothing reads the wire message or its reading again)
    if source_item is not None and prepared.verb is not None:
        # The message just answered or forwarded shows it (email2:LastVerbExecuted, [MS-ASEMAIL]
        # 2.2.2.44), here and on every other device: a Change for the source item. (Only a message
        # can be answered: the verb is worked out for the source's mail classes.)
        replystate.record_verb(session, source_item, prepared.verb)
    if facts.invalid_account:
        # Exchange reports the invalid AccountId ([MS-ASCMD] R724) yet still
        # sends the message — MS-ASCMD S15_TC02 asserts both the 166 and the
        # mail's arrival in the recipient's inbox — hence the send above.
        return _status(command_tag, "166")
    return None  # empty 200 = success


def _commit_form(ctx: EasContext, prepared: _FormPrepared, held: ExitStack) -> Element | None:
    """COMMIT for the Forwardees form: the write transaction. Re-check what the preparation rests
    on, then store it, as :func:`_commit` does for the other sends:

    * the source appointment: gone is Status 150, changed (its ``change_number`` moved) means the
      forward must carry the appointment as it is now, so the form is read and prepared again here;
    * the caller: an alias or a grant that came or went (:class:`CallerIdentity`), or a new name or
      address (the From the message is written with), is prepared again too;
    * the ClientId: another request from the device may have sent under it meanwhile, which is
      Status 118. In this form that answer comes BEFORE the cap (120), as it always did, so it is
      looked at for a comment that was found over the cap too.

    A second preparation inside the transaction is what the form always did, and cannot find
    anything changed again: nothing else writes while the transaction holds the lock.
    """
    session = ctx.session
    facts = prepared.facts
    mailbox = mailbox_for(session, ctx.user)
    source_item = session.scalar(
        select(Item).where(Item.mailbox_id == mailbox.id, Item.mid == facts.source_mid)
    )
    if source_item is None:
        return _status("SmartForward", "150")  # deleted since it was read
    changed: list[str] = []
    if source_item.change_number != facts.source_change_number:
        changed.append("the source")
    owner = mailbox.owner
    if (
        read_caller_identity(session, ctx.user) != facts.identity
        or (owner.display_name or "") != facts.owner_name
        or owner.primary_address != facts.owner_address
    ):
        changed.append("the caller's addresses")
    used_now = bool(facts.client_id and _already_sent(ctx, facts.client_id))
    if changed:
        # The one case in which the heavy work still runs inside the transaction: worth a line.
        logger.info(
            "EAS SmartForward is prepared again inside its transaction: %s changed since it was "
            "read",
            " and ".join(changed),
        )
        found = _prepare_here(ctx, "SmartForward", held)
        if isinstance(found, _Answer):
            return _answered("SmartForward", found)
        assert isinstance(found, _FormPrepared)  # (the request does not change into the other form)
        prepared, facts = found, found.facts

    if used_now:
        return _status("SmartForward", "118")  # MessagePreviouslySent
    if prepared.status is not None:
        return _status("SmartForward", prepared.status)
    assert prepared.submission is not None
    stored, prepared.submission = prepared.submission, None
    commit_submission(
        session,
        mailbox,
        stored,
        client_id=facts.client_id,
        device_id=ctx.device.id,
        save_to_sent=True,
    )
    del stored  # (the rows are written: nothing reads the wire message or its reading again)
    if facts.invalid_account:
        return _status("SmartForward", "166")  # sent all the same, as for the other forwards
    return None  # empty 200 = success


def _handle(ctx: EasContext, command_tag: str) -> Element | None:
    with ExitStack() as held:  # a preparation made here holds its slot to the end of the commit
        prepared = ctx.prepared if isinstance(ctx.prepared, _Prepared | _FormPrepared) else None
        if prepared is None:
            found = _prepare_here(ctx, command_tag, held)
            if isinstance(found, _Answer):
                return _answered(command_tag, found)
            prepared = found
        if isinstance(prepared, _FormPrepared):
            return _commit_form(ctx, prepared, held)
        return _commit(ctx, command_tag, prepared, held)


def _read_step(rc: ReadContext) -> _Facts | _FormFacts | None:
    """The transport's READ: the facts of a send. A request the read step answers with a Status is
    left to the handler (``None``): it is cheap, and the handler gives the same answer it always
    did from the same request."""
    found = _read(rc, rc.query.command)
    return found if isinstance(found, _Facts | _FormFacts) else None


def _compute_step(facts: _Facts | _FormFacts, held: ExitStack) -> _Prepared | _FormPrepared:
    """The transport's COMPUTE: before the write transaction opens. The transport has waited for
    the slot already (``weigh``), on the event loop, so the ask for it here passes under it."""
    if isinstance(facts, _FormFacts):
        return _compute_form(facts, held, wait=True)
    return _compute(facts, held, wait=True)


#: What the transport runs before the write transaction of each command here (module docstring).
#: It waits for the slot of a large message by ``weigh`` (:func:`_slot_size`), on the event loop.
SEND_PREPARER = Preparer(read=_read_step, compute=_compute_step, weigh=_slot_size)


@command("SendMail", preparer=SEND_PREPARER)
def handle_send_mail(ctx: EasContext) -> Element | None:
    return _handle(ctx, "SendMail")


@command("SmartReply", preparer=SEND_PREPARER)
def handle_smart_reply(ctx: EasContext) -> Element | None:
    return _handle(ctx, "SmartReply")


@command("SmartForward", preparer=SEND_PREPARER)
def handle_smart_forward(ctx: EasContext) -> Element | None:
    return _handle(ctx, "SmartForward")
