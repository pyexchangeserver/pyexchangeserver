"""Sending a stored draft -- the one path EWS SendItem / UpdateItem-send and the web Send share
([MS-OXWSCORE] 3.1.4.8 / 3.1.4.9, MessageDisposition).

A stored message is sent AS IT IS NOW: its rows (subject, body, recipients, attachments, the stored
importance / sensitivity / receipt properties) are the truth, so the bytes that go out are
recomposed from them (:func:`pyexchangeserver.compose.compose_from_store`, carrying over the
client's own headers) unless the stored message still says what the rows say (and, sent from
webmail, can go as it is), or cannot be rewritten (signed, encrypted). A meeting / iMIP message
(IPM.Schedule.*) may be exempt from that -- its method-bearing calendar bytes are authoritative and
relay as they are (a front-end's ``relay_meetings`` choice) -- but from nothing else: its From goes
through the identity gate like any message's, since the class says nothing about who may send it.

Two phases, so that each front-end keeps its own steps in their places:

* :func:`prepare_send` -- the bytes, the header limits, the send-identity gate, the SMTP envelope.
  It raises :class:`SendRefused` and changes nothing.
* :func:`complete_send` -- ``submit`` and the Sent copy (the draft's Bcc rows kept). It does NOT
  delete the draft: the front-end does, after whatever it records in between.

A front-end that prepares a send before its write transaction opens
cannot hand :func:`prepare_send` the stored draft: its ORM
rows belong to a read session that must be closed before the whole-message work starts. It reads a
:class:`DraftSnapshot` instead (:func:`read_draft_snapshot`: plain data, everything this module and
:mod:`pyexchangeserver.compose` read from a draft and its mailbox) and makes a TRANSIENT item of it
(:func:`draft_from_snapshot`: never in a session), which :func:`outgoing_mime` and
:func:`prepare_send` read exactly as they read the stored one.

The snapshot of a draft is read AFTER its large-message slot is taken. A
send is sized first from the columns' lengths alone (:func:`draft_sizes`: no blob is read), takes
its slot, and only then reads the draft (:func:`load_draft_for_send`), so that a send waiting for
its slot holds none of it. And it reads the draft's files only if it will compose the MIME from
them: a draft whose stored MIME says what its rows say is relayed as it is, and its snapshot is the
MIME and the rows' columns, without a byte of any file (``files_read`` False).

What stays a front-end's: which gate (EWS REFUSES a From the caller may not use, the web, like EAS,
REWRITES it), which messages are sent, the Sent copy's folder and mailbox, and the words of a
refusal. Imports only shared modules, never ``eas``, ``ews`` or ``web``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from typing import Literal

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from .compose import (
    blob_is_current,
    can_recompose,
    compose_crlf_from_store,
    compose_from_store,
    is_mail_note,
)
from .config import Config
from .content.headeredit import edit_headers
from .content.headerguard import (
    SMTP_POLICY,
    HeaderLimits,
    MessageLimitError,
    Skeleton,
    has_header,
    parse_bytes,
)
from .content.mime import ParsedMessage, header_section, parse_header_block, parse_message
from .content.reading import MessageReading, header_fields
from .delivery import file_sent_copy
from .smtp import submission
from .smtp.outbound import unsafe_envelope_address
from .store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    User,
)
from .store.blobio import is_large

#: Meeting/iMIP messages (``IPM.Schedule.Meeting.Request`` and the wider IPM.Schedule.* family
#: stored by :mod:`pyexchangeserver.meetings`) carry a method-bearing calendar body whose exact
#: bytes are authoritative -- recomposing would break the iMIP structure -- so they relay verbatim
#: (the identity gate leaves them as they are when the From is the sender's own).
MEETING_CLASS_PREFIX = "IPM.Schedule"


class SendRefused(Exception):  # noqa: N818 - the name the spec gives it
    """The send cannot happen; ``reason`` says why and the front-end words it."""

    def __init__(
        self,
        reason: Literal["not_sendable", "headers_too_long", "send_as_denied", "no_recipients"],
    ) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Finalized:
    """What a front-end's ``finalize`` made of the message it was given: the ``wire`` bytes and,
    when it wrote them from the skeleton of the message (a send that is given one), the ``reading``
    of those bytes, made from that skeleton and not from them."""

    wire: bytes
    reading: MessageReading | None = None


@dataclass(slots=True)
class PreparedSend:
    """What :func:`prepare_send` decided: the bytes to submit (after the identity gate and the
    front-end's ``finalize``), the SMTP envelope, and whether the message is a relayed meeting
    (whose envelope ``submit`` reads from its own headers).

    The bytes can be big (attachments): :meth:`take_raw` hands them over and forgets them, so what
    holds them once the wire message is made is that message and no one else.
    """

    raw: bytes | None
    recipients: list[str]
    meeting: bool
    #: The one reading of the message: made with the header limits'
    #: check of the bytes before the gate, and what every copy of the message that is sent is read
    #: from (the gate, the finalize and the stamps are changes the reading survives, or are read
    #: again: :func:`~pyexchangeserver.content.reading.read_for`).
    reading: MessageReading | None = None

    def take_raw(self) -> bytes:
        """The bytes to submit; this object no longer holds them afterwards."""
        raw, self.raw = self.raw, None
        assert raw is not None
        return raw

    def take_reading(self) -> MessageReading | None:
        """The reading of the message, if there is one; this object no longer holds it afterwards,
        as with :meth:`take_raw`: a send whose wire copy cannot share it lets go of it before the
        copy is read in full, which it can only do if nothing else holds it."""
        reading, self.reading = self.reading, None
        return reading


@dataclass(frozen=True, slots=True)
class DraftRecipient:
    """A recipient row of a draft, with the columns a send reads: its role (:class:`RecipientType`
    as the integer the column holds), address and display name."""

    recipient_type: int
    email_address: str
    display_name: str


@dataclass(frozen=True, slots=True)
class DraftAttachment:
    """An attachment row of a draft, with the columns a send reads. ``content`` is the file's bytes
    (the one place a snapshot is big), ``size`` the column the check of the MIME against the rows
    reads, ``attach_number`` the ordinal the composer sorts by."""

    attach_number: int
    name: str
    content_type: str
    content_id: str | None
    content_location: str | None
    is_inline: bool
    size: int
    content: bytes | None


@dataclass(frozen=True, slots=True)
class DraftProperty:
    """A property row of a draft, with the columns a send reads: the stored ``ews:msg:*`` values
    (importance, sensitivity, read receipt, References, In-Reply-To) the composer writes into the
    headers."""

    prop_key: str
    value_text: str | None


@dataclass(slots=True)
class Decision:
    """What the load step decided of a stored draft's MIME and carries to the compute step:
    ``relays`` whether the send goes out with the stored MIME as it is (True)
    or composes it from the rows (False), so that :func:`outgoing_mime` does not ask the stored MIME
    again; and, for a draft that is relayed, the one reading of that MIME that the decision was
    made from (:meth:`take_reading`), with ``limits`` the header limits it was checked with and
    ``error`` the limit it was found to be over, if any (the reading was then made once more
    without the limits: the decision needs the tree, and the refusal is raised where the check
    always was, in :func:`prepare_send`).

    The reading is taken by whoever uses it, once: a send that makes another message of the draft
    (the web's ``multipart/alternative``) lets go of it, and one that is prepared again reads the
    draft in full. It is the check of the send only if it was made with the limits the send
    enforces: any other is read again."""

    relays: bool
    reading: MessageReading | None = None
    error: MessageLimitError | None = None
    limits: HeaderLimits | None = None
    #: The skeleton of the stored MIME (:class:`~pyexchangeserver.content.headerguard.Skeleton`),
    #: when the load step was asked to keep it: what a send that writes another message of the draft
    #: (the web's) rewrites, with the bytes of its attachments, instead of the draft.
    skeleton: Skeleton | None = None

    def take_reading(self) -> MessageReading | None:
        reading, self.reading = self.reading, None
        return reading

    def take_skeleton(self) -> Skeleton | None:
        skeleton, self.skeleton = self.skeleton, None
        return skeleton


@dataclass(frozen=True, slots=True)
class DraftSnapshot:
    """A stored draft as plain data: everything :func:`outgoing_mime`,
    :func:`~pyexchangeserver.compose.compose_from_store`, the checks they call,
    :func:`prepare_send`, :func:`envelope_addresses` and :func:`complete_send` read from the item
    and its mailbox.

    No ORM object is in it and nothing in it is lazy, so it outlives the session it was read with
    (the web's ``DbWork`` refuses a result that holds an ORM object, and a read snapshot kept open
    through the whole-message work would stop every checkpoint). ``change_number`` is what a commit
    checks it by: every change to a draft, its rows included, stamps a new one. ``folder_role`` is
    the draft's folder's special role and ``owner_address`` the primary address of the owner of the
    mailbox it is in (the From of a draft with no originator row). The rows are in the order the
    store returns them, which the composer and the envelope depend on.
    """

    item_id: int
    mid: int
    change_number: int
    message_class: str
    subject: str
    body: str | None
    native_body_type: int | None
    mime_blob: bytes | None
    folder_role: str | None
    owner_address: str
    recipients: tuple[DraftRecipient, ...]
    attachments: tuple[DraftAttachment, ...]
    properties: tuple[DraftProperty, ...]
    #: Whether each attachment's ``content`` was read. False: the draft is read for a send that
    #: relays its stored MIME as it is, which reads no file (the rows' columns are all it needs), so
    #: every ``content`` is ``None``, which is NOT an empty file. Such a snapshot is never composed
    #: from (:func:`outgoing_mime`).
    files_read: bool = True
    #: What the load step decided of the MIME (None: not decided here). Not part of the draft, so
    #: neither compared nor shown.
    decision: Decision | None = field(default=None, compare=False, repr=False)

    @property
    def wire_size(self) -> int:
        """About how large the message that goes out will be: the stored MIME, or what the rows come
        to once written into a message (the body, and each file as base64) when that is more -- a
        file added after the MIME was stored is in the message sent. For a draft read without its
        files, the stored MIME or the body, which is what is relayed."""
        rows = len(self.body or "") + sum(len(a.content or b"") * 4 // 3 for a in self.attachments)
        return max(len(self.mime_blob or b""), rows)


@dataclass(frozen=True, slots=True)
class DraftSizes:
    """What a draft weighs, from its columns' lengths alone (no blob is read): the stored MIME in
    bytes, the body in characters and the files' content in bytes. What a send's large-message slot
    is sized by BEFORE the draft is read (:func:`draft_sizes`)."""

    mime: int
    body: int
    files: int

    def wire(self, *, body: int | None = None, extra_files: int = 0) -> int:
        """About how large the message that goes out will be: :attr:`DraftSnapshot.wire_size`'s rule
        on these lengths. ``body`` is the number of characters the page is about to give the draft
        instead of what it holds (a save), ``extra_files`` the bytes of a file about to be added
        (an upload)."""
        rows = (self.body if body is None else body) + (self.files + extra_files) * 4 // 3
        return max(self.mime, rows)


def draft_sizes(session: Session, item_id: int, *, without: int | None = None) -> DraftSizes:
    """The :class:`DraftSizes` of the item with this ``id``. ``without`` is the ordinal of a file
    that is about to go (a removal). The length of a message is a column of its row, the size of a
    file the size of its blob (a row of the previous release's form: SQLite answers the length of
    its old column from the record's header, without reading it); the body, which is text, is read
    to count its characters."""
    mime, body = session.execute(
        select(
            func.coalesce(Item.mime_blob.size_sql(), 0), func.coalesce(func.length(Item.body), 0)
        ).where(Item.id == item_id)
    ).one()
    files = select(func.coalesce(func.sum(Attachment.content.size_sql()), 0)).where(
        Attachment.item_id == item_id
    )
    if without is not None:
        files = files.where(Attachment.attach_number != without)
    return DraftSizes(mime, body, session.scalar(files) or 0)


def _readable_alone(head: bytes) -> bool:
    """Whether the header block ``head`` is read the same without the rest of its message: it is
    ASCII or valid UTF-8. A block with raw 8-bit bytes that are not UTF-8 (a legacy mailer's names)
    is decoded with the charset of the message's text, which is in the body
    (:func:`~pyexchangeserver.content.mime.parse_header_block`)."""
    if head.isascii():
        return True
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def stored_head_only(raw: bytes) -> bytes:
    """``raw``, a stored MIME, cut after the blank line that ends its header block, or ``raw``
    itself when it is small or cutting it could change what is read of it.

    A message that is composed from its rows reads of the MIME it replaces the header block and
    nothing else (the fields it carries over, whether it is signed, the Bcc a draft saved as MIME
    names): the rest of it, megabytes with a draft's files, need not be held while it is composed
    The cut is a prefix of ``raw``, so every reader of the header block
    (``header_section``, the parser's own end of the block) finds the block it found. A block that
    is not read alone (:func:`_readable_alone`) leaves the MIME whole. Only a MIME that is large to
    the store (:data:`~pyexchangeserver.store.blobio.LARGE_BLOB_BYTES`) is cut: below that it is
    kept as it is, as it is read."""
    if not is_large(len(raw)):
        return raw
    ends = [end for end in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if end >= 0]
    if not ends:
        return raw
    first = min(ends)
    head = raw[: first + (4 if raw[first] == 13 else 2)]
    return head if _readable_alone(head) else raw


def _stored_mime(session: Session, item_id: int, *, head_only: bool) -> bytes | None:
    """The MIME of the item with this ``id``: all of it, or with ``head_only`` what
    :func:`stored_head_only` makes of it, read a piece at a time up to the blank line so that the
    rest of a large one is never read."""
    if head_only:
        head = Item.mime_blob.read_head_row(session, item_id)
        if head is None or _readable_alone(head):
            return head
    return Item.mime_blob.read_row(session, item_id)


def read_draft_snapshot(
    session: Session,
    item: Item,
    *,
    files: bool = True,
    head_only: bool = False,
    without: Collection[int] = (),
) -> DraftSnapshot:
    """The :class:`DraftSnapshot` of ``item``, read through ``session`` (a read-only one is enough:
    nothing is written). The deferred columns -- the MIME, the body, each attachment's content --
    are loaded here; the rows are read in the order they were stored.

    The MIME and the content of each attachment are read with SQLite's incremental blob I/O when
    they are large (:mod:`~pyexchangeserver.store.blobio`): straight from the database's pages into
    the one ``bytes`` the snapshot holds, on the session's own connection (so a draft changed in
    this transaction is read as it is now). Loaded through the ORM, SQLite assembles each blob in
    memory first and pysqlite copies it: the snapshot would peak at twice what it holds. The
    attachments are read as columns, not as ORM rows, which would keep their bytes until the
    session ends.

    ``files`` False reads the rows' columns and no content at all: the statement does not name the
    column (``files_read`` False on the snapshot). For a send that relays the MIME it stores.

    ``head_only`` reads the stored MIME as :func:`stored_head_only` cuts it (its header block, read
    a piece at a time): for a send that composes its message from the rows, which reads nothing else
    of the MIME it replaces.

    ``without`` names the ordinals of files the draft is about to lose: they are not read, and are
    not in the snapshot, which is the draft as it will be (the
    composition after a file is taken off needs the files that are left, and a file of megabytes
    that is going would be read to be thrown away)."""
    owner = session.scalar(
        select(User.primary_address)
        .join(Mailbox, Mailbox.owner_user_id == User.id)
        .where(Mailbox.id == item.mailbox_id)
    )
    assert owner is not None  # (a mailbox always has its owner)
    folder_role = session.scalar(select(Folder.special_role).where(Folder.id == item.folder_id))
    recipients = session.scalars(
        select(Recipient).where(Recipient.item_id == item.id).order_by(Recipient.id)
    ).all()
    columns = (
        Attachment.id,
        Attachment.attach_number,
        Attachment.name,
        Attachment.content_type,
        Attachment.content_id,
        Attachment.content_location,
        Attachment.is_inline,
        Attachment.size,
    )
    query = select(*columns).where(Attachment.item_id == item.id)
    if without:
        query = query.where(Attachment.attach_number.not_in(list(without)))
    rows = session.execute(query.order_by(Attachment.id)).all()
    properties = session.scalars(
        select(ItemProperty).where(ItemProperty.item_id == item.id).order_by(ItemProperty.id)
    ).all()
    return DraftSnapshot(
        item_id=item.id,
        mid=item.mid,
        change_number=item.change_number,
        message_class=item.message_class,
        subject=item.subject,
        body=item.body,
        native_body_type=item.native_body_type,
        mime_blob=_stored_mime(session, item.id, head_only=head_only),
        folder_role=folder_role,
        owner_address=owner,
        recipients=tuple(
            DraftRecipient(int(r.recipient_type), r.email_address, r.display_name)
            for r in recipients
        ),
        attachments=tuple(
            DraftAttachment(
                f.attach_number,
                f.name,
                f.content_type,
                f.content_id,
                f.content_location,
                f.is_inline,
                f.size,
                Attachment.content.read_row(session, f.id) if files else None,
            )
            for f in rows
        ),
        properties=tuple(DraftProperty(p.prop_key, p.value_text) for p in properties),
        files_read=files,
    )


def read_draft_files(session: Session, snapshot: DraftSnapshot) -> DraftSnapshot:
    """``snapshot`` (read without its files) with the files, read through ``session``, which must
    be the one it was read with or see the same draft (nothing else writes inside a write
    transaction; a read-only session sees the snapshot it began with)."""
    if snapshot.files_read:
        return snapshot
    attachments = []
    for attachment in snapshot.attachments:
        row_id = session.scalar(
            select(Attachment.id).where(
                Attachment.item_id == snapshot.item_id,
                Attachment.attach_number == attachment.attach_number,
            )
        )
        content = None if row_id is None else Attachment.content.read_row(session, row_id)
        attachments.append(replace(attachment, content=content))
    return replace(snapshot, attachments=tuple(attachments), files_read=True)


#: The most characters that a line of a mail may have, its line end aside (RFC 5321 section
#: 4.5.3.1.6). A mail server does not have to take more, and some refuse the mail.
_MAX_LINE = 998
_CHARSET = re.compile(rb"charset", re.IGNORECASE)
_HOLDS_A_MESSAGE = re.compile(rb"^content-type[ \t]*:\s*message/", re.IGNORECASE | re.MULTILINE)


def _has_long_line(raw: bytes) -> bool:
    """Whether a line of ``raw`` is longer than :data:`_MAX_LINE`. (It goes from the last line end
    of a thousand bytes to that of the next: a message has a million lines.)"""
    start = 0
    while len(raw) - start > _MAX_LINE:
        end = raw.rfind(b"\n", start, start + _MAX_LINE + 1)
        if end < 0:
            if not raw.startswith(b"\r\n", start + _MAX_LINE):
                return True
            end = start + _MAX_LINE + 1
        start = end + 1
    return False


def _can_go_as_it_is(raw: bytes) -> bool:
    """Whether ``raw``, the stored MIME of a draft that nobody changed, can go out to the byte. Not
    one with a line that no mail server has to take: some programs write a text in one line. Not one
    with letters beyond ASCII and no word about their charset, which the other side has to guess.
    Composed from its rows it has the same text, files and pictures.

    One that holds a mail, or the report in a bounce, goes as it is all the same: the composer
    cannot write those as they were."""
    if not _has_long_line(raw) and (raw.isascii() or _CHARSET.search(raw)):
        return True
    return _HOLDS_A_MESSAGE.search(raw) is not None


def decide_relay(
    snapshot: DraftSnapshot,
    *,
    relay_meetings: bool,
    limits: HeaderLimits | None = None,
    keep_skeleton: bool = False,
    anew: bool = False,
) -> Decision:
    """Whether the send of ``snapshot``'s draft goes out with its stored MIME as it is, or is
    refused for lack of a message to send, so that the draft's files are not needed: the answer
    :func:`outgoing_mime` gives without composing. A meeting message that relays; a draft that is no
    mail note (it is refused); one whose stored MIME is signed or encrypted, or still says what its
    rows say. False: the MIME is composed from the rows, and needs the files.

    ``anew``: a stored MIME that cannot go as it is (:func:`_can_go_as_it_is`) is no better than
    none. That is for what is sent from webmail, now or when its time comes. A program that sends
    its own draft gets what it wrote.

    It reads the stored MIME (:func:`~pyexchangeserver.compose.blob_is_current`), so it runs with
    no session open: a snapshot is read, the session is closed, and this decides. The reading it
    makes of the MIME is the one reading of the draft that is sent as stored, and is kept in the
    decision (with ``limits``, it is also the check of the MIME: see :class:`Decision`)."""
    item = draft_from_snapshot(snapshot)
    raw = item.mime_blob
    if relay_meetings and item.message_class.startswith(MEETING_CLASS_PREFIX):
        return Decision(True)
    if not is_mail_note(item):
        return Decision(True)
    if raw is None:
        return Decision(False)
    if not can_recompose(item):
        return Decision(True)
    if anew and not _can_go_as_it_is(raw):
        return Decision(False)
    reading, error = read_stored_mime(raw, limits, keep=keep_skeleton)
    if blob_is_current(item, reading):
        return Decision(True, reading, error, limits, reading.take_skeleton())
    return Decision(False)


def read_stored_mime(
    raw: bytes, limits: HeaderLimits | None, *, keep: bool = False
) -> tuple[MessageReading, MessageLimitError | None]:
    """The one reading of ``raw`` (a stored MIME), made with the check of ``limits`` on the way; and
    the limit it is over, if it is (then it is read again without them: whoever asked needs the
    message read either way, and says no only where the check always said it)."""
    if limits is None:
        return MessageReading.of(raw, keep=keep), None
    try:
        return MessageReading.of(raw, limits=limits, keep=keep), None
    except MessageLimitError as exc:
        return MessageReading.of(raw), exc


def relays_stored_mime(
    snapshot: DraftSnapshot, *, relay_meetings: bool, anew: bool = False
) -> bool:
    """:func:`decide_relay`'s answer alone."""
    return decide_relay(snapshot, relay_meetings=relay_meetings, anew=anew).relays


def read_draft_for_send(
    session: Session,
    item: Item,
    *,
    relay_meetings: bool,
    limits: HeaderLimits | None = None,
    keep_skeleton: bool = False,
    anew: bool = False,
) -> DraftSnapshot:
    """The draft ``item`` for a send, in ONE session (a write transaction that prepares a send
    inside itself: nothing waits there for a slot, and nothing else writes): the MIME and the rows'
    columns, then the files only if the send will compose the MIME from them
    (:func:`decide_relay`), with that decision in the snapshot."""
    lean = read_draft_snapshot(session, item, files=False)
    decision = decide_relay(
        lean,
        relay_meetings=relay_meetings,
        limits=limits,
        keep_skeleton=keep_skeleton,
        anew=anew,
    )
    if decision.relays:
        return replace(lean, decision=decision)
    # (composed from the rows: of the stored MIME the send reads its header block and no more)
    return replace(
        read_draft_files(session, lean),
        decision=decision,
        mime_blob=lean.mime_blob if lean.mime_blob is None else stored_head_only(lean.mime_blob),
    )


def read_recomposed_draft(
    session: Session, item: Item, *, limits: HeaderLimits | None = None
) -> DraftSnapshot:
    """The draft ``item`` for a send whose stored MIME was written from its rows a moment ago, in
    this transaction (UpdateItem's sending dispositions after the edit that recomposed it): the
    rows' columns, the files, and the header block of the stored MIME; the send composes its message
    from them, in one buffer with CRLF line ends, as a send of a draft edited since it was stored
    does (:func:`load_draft_for_send`).

    The stored MIME is not read, and not read for the question whether it still says what the rows
    say: it is what the composer wrote from these rows a moment ago (or is to be: UpdateItem leaves
    the rewrite to a send that is refused, see :func:`_as_recomposed`), and composing again from the
    rows, with the header block of that MIME to carry over, gives the same message (the composer is
    idempotent on its own output: ``tests/sending/test_untested_paths.py`` holds it to
    that, on its corpus of drafts and on random header blocks), with CRLF line ends where
    the stored one has LF. Reading the MIME to find out would be a whole parse of a message that is
    then not the message sent (the copies of one cannot be read from the other's reading, whose line
    ends differ), and its bytes in memory beside the message composed from them. The decision is
    ``Decision(False)``: compose.

    A draft that cannot be composed from its rows after all (a signed or encrypted message: the
    edit did not rewrite its MIME, and the stored bytes are what is sent) is read as any stored
    draft is (:func:`read_draft_for_send`)."""
    if not can_recompose(item):
        return read_draft_for_send(session, item, relay_meetings=True, limits=limits)
    return _as_recomposed(read_draft_snapshot(session, item, head_only=True))


def _as_recomposed(snapshot: DraftSnapshot) -> DraftSnapshot:
    """``snapshot`` of a draft whose message is composed from its rows: that decision, and the
    stored MIME as the recompose of it leaves it, as far as a send reads it.

    A send reads two things of the MIME it replaces: the header fields the rows do not own, which
    the composer carries over, and who it names as Bcc, which joins the envelope (a draft saved as
    ready-made MIME before its blind recipients were kept as rows names them there only). The
    recompose writes no Bcc header (a stored draft keeps its blind recipients as rows only), so a
    send of a draft whose edit has rewritten its MIME names no one by it, and one whose edit has
    not yet (UpdateItem's, which leaves the rewrite to a send that is refused) must not either.
    Nothing else of the header block changes the message or its envelope."""
    head = snapshot.mime_blob
    if head is not None and has_header(parse_bytes(header_section(head), SMTP_POLICY), "Bcc"):
        head = edit_headers(head, remove=("Bcc",))
    return replace(snapshot, mime_blob=head, decision=Decision(False))


def load_draft_for_send[T](
    reader: Callable[[], AbstractContextManager[Session]],
    item_id: int,
    *,
    relay_meetings: bool,
    probe: Callable[[Session, DraftSnapshot], T] | None = None,
    limits: HeaderLimits | None = None,
    keep_skeleton: bool = False,
    anew: bool = False,
) -> tuple[DraftSnapshot, T | None] | None:
    """The draft with this ``id`` for a send, read AFTER the send's large-message slot is taken and
    through short read transactions of its own (``reader`` makes a read-only session; none is open
    across the parse): ``None`` if the draft is gone.

    The first reads the MIME and the rows' columns, and ``probe`` (a cheap look at the draft with
    the session still open: EWS's guess whether a recipient is local) is run on them. The session is
    closed, and the MIME is read to tell whether the send relays it as it is
    (:func:`decide_relay`): if so that is the snapshot (``files_read`` False), with the one reading
    of the MIME in it. If not, the draft is read again whole, the files included, in a second
    transaction: a draft that changed between the two is the draft as it is now, and the commit
    checks its change number as ever. The first snapshot is let go of before the second is read, so
    the MIME is not held twice."""
    with reader() as session:
        item = session.get(Item, item_id)
        if item is None:
            return None
        lean = read_draft_snapshot(session, item, files=False)
        found = probe(session, lean) if probe is not None else None
    decision = decide_relay(
        lean,
        relay_meetings=relay_meetings,
        limits=limits,
        keep_skeleton=keep_skeleton,
        anew=anew,
    )
    if decision.relays:
        return replace(lean, decision=decision), found
    del lean
    with reader() as session:
        item = session.get(Item, item_id)
        if item is None:
            return None
        # (composed from the rows: of the stored MIME the send reads its header block and no more)
        snapshot = read_draft_snapshot(session, item, head_only=True)
        return replace(snapshot, decision=decision), found


def load_recomposed_draft[T](
    reader: Callable[[], AbstractContextManager[Session]],
    item_id: int,
    *,
    probe: Callable[[Session, DraftSnapshot], T] | None = None,
    limits: HeaderLimits | None = None,
) -> tuple[DraftSnapshot, T | None] | None:
    """:func:`read_recomposed_draft` for a send that reads its draft after the transaction that
    edited it has ended (UpdateItem's sending dispositions): the draft
    with this ``id`` as a short read transaction of its own finds it, ``None`` if it is gone.

    The send composes its message from the rows (the edit rewrote the draft's MIME from them, or is
    about to be, and the rows are what is sent either way), so the stored MIME is read as its header
    block alone and is not asked whether it still says what the rows say; one that cannot be
    composed from its rows (a signed or encrypted message) is read as any stored draft is
    (:func:`load_draft_for_send`). ``probe`` is run on the draft with the session still open, as
    there."""
    with reader() as session:
        item = session.get(Item, item_id)
        if item is None:
            return None
        if can_recompose(item):
            snapshot = _as_recomposed(read_draft_snapshot(session, item, head_only=True))
            found = probe(session, snapshot) if probe is not None else None
            return snapshot, found
    return load_draft_for_send(reader, item_id, relay_meetings=True, probe=probe, limits=limits)


def draft_from_snapshot(snapshot: DraftSnapshot) -> Item:
    """A TRANSIENT :class:`~pyexchangeserver.store.Item` made of ``snapshot``, for the functions
    that read a stored draft (:func:`outgoing_mime`, :func:`prepare_send`, the composers) to read it
    with no session at all.

    The item, its recipient, attachment and property rows, its folder, the mailbox (``item.folder.
    mailbox``: pass it where those functions want the mailbox) and that mailbox's owner are made
    here and belong to no session; none may ever be added to one (it would write them). The bytes
    are the snapshot's own, not copies. Only the columns the snapshot carries are set: the others
    read as ``None``, which nothing in a send looks at.

    The objects are linked one way, down (the item to its rows and its folder, the folder to its
    mailbox, the mailbox to its owner), with ``set_committed_value`` and not by the relationships'
    own assignment, which also sets the way back (a row's ``item``, a folder's ``items``) and so
    makes reference cycles: a graph in a cycle is freed when the cyclic collector next runs, and the
    megabytes it holds (the MIME, each file) would stay for as long as that takes. This one is freed
    when the last reference goes.
    """
    owner = User(primary_address=snapshot.owner_address)
    mailbox = Mailbox()
    set_committed_value(mailbox, "owner", owner)
    folder = Folder(special_role=snapshot.folder_role)
    set_committed_value(folder, "mailbox", mailbox)
    item = Item(
        id=snapshot.item_id,
        mid=snapshot.mid,
        change_number=snapshot.change_number,
        message_class=snapshot.message_class,
        subject=snapshot.subject,
        body=snapshot.body,
        native_body_type=snapshot.native_body_type,
        mime_blob=snapshot.mime_blob,
    )
    set_committed_value(item, "folder", folder)
    set_committed_value(
        item,
        "recipients",
        [
            Recipient(
                recipient_type=r.recipient_type,
                email_address=r.email_address,
                display_name=r.display_name,
            )
            for r in snapshot.recipients
        ],
    )
    set_committed_value(
        item,
        "attachments",
        [
            Attachment(
                attach_number=a.attach_number,
                name=a.name,
                content_type=a.content_type,
                content_id=a.content_id,
                content_location=a.content_location,
                is_inline=a.is_inline,
                size=a.size,
                content=a.content,
            )
            for a in snapshot.attachments
        ],
    )
    set_committed_value(
        item,
        "properties",
        [ItemProperty(prop_key=p.prop_key, value_text=p.value_text) for p in snapshot.properties],
    )
    return item


def let_go_of_bodies(snapshot: DraftSnapshot, item: Item) -> None:
    """Drop what the message of a send has taken of the draft, from ``item`` and from ``snapshot``
    the bytes of its files, once they are in the message composed from
    them, and the stored MIME, once what is read of it has been read. The snapshot loses its MIME
    (a header block, for a draft that is composed, or the stored message itself when it is relayed),
    and the item keeps the header block alone: the envelope reads it for the Bcc of a draft saved
    as MIME.

    ``item`` is the TRANSIENT item :func:`draft_from_snapshot` made of ``snapshot``: it belongs to
    no session, so clearing its rows writes nothing (a row of a session would be written). Its rows
    and the snapshot's hold the very bytes the store read; the snapshot is held by the request's
    facts until the send is prepared, so it is emptied here, in place. What is left of it is the
    draft read without its files and without a MIME, which cannot be composed from nor relayed
    (:func:`outgoing_mime` refuses it): the files are gone, and a header block is not a message.
    Held through the reading and the wire message of an 8 MiB send the files were 0.7 x the
    message more at its peak, and the stored MIME of a draft the web relays 1.0 x."""
    _empty(snapshot, item)
    if item.mime_blob is not None:
        item.mime_blob = stored_head_only(item.mime_blob)


def let_go_of_message(snapshot: DraftSnapshot, item: Item) -> None:
    """Drop all that is left of the draft's message, from ``item`` and from ``snapshot``, once the
    send has been prepared from them and nothing reads either again:
    :func:`let_go_of_bodies` for the end of the preparation. It leaves the stored MIME of a draft
    that is relayed as it is stored, which :func:`let_go_of_bodies` does not touch while the send is
    prepared (the stored MIME IS the message then, and the wire message is made of it), and the
    header block that is all a draft composed from its rows has left.

    An unedited draft the server composed itself is stored with LF line ends; its wire message is
    another message, CRLF, made from the stored one, and the stored MIME (1.0 x the message) stood
    in the snapshot, which the request's facts hold, and in the item made of it, beside the wire
    message and the reading of the wire message: 3.6 to 3.8 x the message at 8 MiB of photos."""
    _empty(snapshot, item)
    item.mime_blob = None


def _empty(snapshot: DraftSnapshot, item: Item) -> None:
    """The files of the draft and the snapshot's MIME, let go of in the snapshot, in place, and in
    the transient ``item`` made of it (:func:`let_go_of_bodies`, :func:`let_go_of_message`)."""
    if not inspect(item).transient:
        raise ValueError("the files of a draft that belongs to a session are not let go of")
    for row in item.attachments:
        row.content = None
    object.__setattr__(
        snapshot,
        "attachments",
        tuple(replace(attachment, content=None) for attachment in snapshot.attachments),
    )
    object.__setattr__(snapshot, "mime_blob", None)
    object.__setattr__(snapshot, "files_read", False)


def outgoing_mime(
    mailbox: Mailbox,
    item: Item,
    *,
    relay_meetings: bool,
    files_read: bool = True,
    decision: Decision | None = None,
    crlf: bool = False,
    date: str | None = None,
    anew: bool = False,
) -> bytes | None:
    """The RFC 5322 bytes to submit for a stored item, or None if it cannot be sent.

    With ``relay_meetings`` a meeting/iMIP message relays its stored bytes. A mail note whose stored
    MIME still says what its rows say is relayed exactly as stored; one that was edited since, or
    (``anew``) cannot go as it is, is recomposed from its rows (a note without any MIME is composed
    from them too) -- unless its MIME is signed or encrypted, which a rewrite would break. Anything
    else -- a contact, a task, a post, and without ``relay_meetings`` a meeting -- is unsendable
    ([MS-OXWSCDATA] ErrorInvalidItemForOperationSendItem: only IPM.Note items can be sent).

    ``files_read`` False: the item is made of a snapshot read without its files
    (:attr:`DraftSnapshot.files_read`), because the send relays the MIME it stores. Its rows have no
    content, so nothing is composed from them: the stored MIME goes out, and a draft that would be
    composed instead is an error (the reader of the snapshot decides that with
    :func:`decide_relay`, and reads the files when it must).

    ``decision`` is what the load step decided of the stored MIME (:class:`Decision`): the question
    whether it says what the rows say is not asked of it again, and the MIME is not read for it.

    ``crlf``: a message composed from the rows is written with CRLF line ends
    (:func:`~pyexchangeserver.compose.compose_crlf_from_store`), the bytes of ``crlf_endings`` of
    the one :func:`~pyexchangeserver.compose.compose_from_store` composes, with ``date`` in the
    place of its Date. The stored MIME that is relayed is returned as it is stored.
    """
    raw = item.mime_blob
    if relay_meetings and item.message_class.startswith(MEETING_CLASS_PREFIX):
        return raw  # meeting/iMIP bytes are authoritative -- never recompose
    if not is_mail_note(item):
        return None
    if raw is not None and (
        not files_read
        or not can_recompose(item)
        or (
            decision.relays
            if decision is not None
            else (not anew or _can_go_as_it_is(raw)) and blob_is_current(item)
        )
    ):
        return raw  # nothing was edited since it was stored (or it is signed): exactly as stored
    if not files_read:  # pragma: no cover - the snapshot's reader reads the files of such a draft
        raise RuntimeError("a draft read without its files cannot be composed from its rows")
    if crlf:
        return compose_crlf_from_store(mailbox, item, previous=raw, bcc_header=False, date=date)
    return compose_from_store(mailbox, item, previous=raw, bcc_header=False)


def envelope_addresses(
    item: Item, raw: bytes, *, header_only: bool, reading: MessageReading | None = None
) -> list[str]:
    """The SMTP envelope for a stored message: the message's header addresses ∪ the recipient rows.

    The rows-only contract keeps Bcc out of the stored blob -- a Bcc-carrying draft holds its blind
    recipients ONLY as ``RecipientType.BCC`` rows -- so a header-derived envelope silently drops
    them. The union (never rows-only) also keeps a message whose MIME still carries a Bcc header
    correct. Header-derived addresses come first (To+Cc+Bcc order -- submission parity), then the
    rows-only additions in row order, then the Bcc header of the stored blob (a draft saved as
    ready-made MIME before its Bcc was kept as rows names its blind recipients there only);
    duplicates collapse by casefolded address, the first occurrence's casing winning. An address
    that could not travel in one SMTP command (a line break or NUL in it) is left out, as
    :func:`submit` would.

    ``header_only``: the web reads only the header block of each message (a whole message
    parsed for them decodes every attachment) and also leaves out an empty address; EWS
    parses the whole message, as it always did. The header block is read by
    :func:`~pyexchangeserver.content.mime.parse_header_block`, which gives the addresses the whole
    message does: the block alone when it is ASCII or valid UTF-8, the whole message when it is
    neither (a legacy-charset mailer's raw headers are decoded with the charset of the body's text
    part, which the block alone does not have: read without it, a Shift-JIS name ending in 表 turns
    three recipients into one piece of junk).

    ``reading`` is the reading of the message ``raw`` and the stored MIME are copies of: the
    addresses are those of each one's own header block, read from it, and nothing is parsed. Without
    one, EWS (``header_only`` False) read each whole, as it always did, and the addresses were the
    same: the header block is all they are in.
    """

    def parsed(blob: bytes) -> ParsedMessage:
        if reading is not None:
            return header_fields(blob, reading)
        return parse_header_block(blob) if header_only else parse_message(blob)

    message = parsed(raw)
    rows = [
        r.email_address
        for r in item.recipients
        if r.recipient_type in (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
    ]
    stored = parsed(item.mime_blob) if item.mime_blob is not None else None
    blind = [a.address for a in stored.bcc] if stored is not None else []
    found: list[str] = []
    seen: set[str] = set()
    for address in [a.address for a in (message.to + message.cc + message.bcc)] + rows + blind:
        key = address.casefold()
        if header_only and not address:
            continue
        if key not in seen and not unsafe_envelope_address(address):
            seen.add(key)
            found.append(address)
    return found


def prepare_send(
    mailbox: Mailbox,
    item: Item,
    *,
    header_limits: HeaderLimits,
    identity_gate: Callable[[bytes], bytes],
    relay_meetings: bool,
    header_only: bool,
    finalize: Callable[..., bytes | Finalized] | None = None,
    files_read: bool = True,
    decision: Decision | None = None,
    keep_skeleton: bool = False,
    date: str | None = None,
    spend: Callable[[], None] | None = None,
) -> PreparedSend:
    """Steps 1-4 of a send: the bytes, the header limits, the identity gate, the envelope.

    In this order, raising :class:`SendRefused` at the first that fails: ``not_sendable`` (no
    bytes), ``headers_too_long`` (over ``header_limits``), ``send_as_denied`` (``identity_gate``
    raised it: the gate is a parameter because EWS refuses where EAS and the web rewrite),
    ``no_recipients`` (an empty envelope).

    The gate runs on a relayed meeting's bytes too: the class is a label any draft can
    carry, and the ORGANIZER line is no stand-in for the sender (a reply or a counter-proposal names
    someone else as ORGANIZER). The gate hands the bytes back as they are when the From is the
    sender's own, so the organizer's meeting still relays untouched.

    ``finalize`` (the web's ``multipart/alternative`` and compose Message-ID; EWS passes none) is
    applied right after the gate, and not to a relayed meeting, so the envelope is read from the
    bytes that will be sent. Nothing is stored. ``files_read``: see :func:`outgoing_mime`.

    **One reading**. The bytes are read once, and that is the header
    limits' check as well (a refusal is where it always was: after ``not_sendable``, before the
    gate). A stored MIME the load step has read already for its decision is that reading
    (``decision``, :class:`Decision`: and the limit it found it over is raised here); any other
    message, such as one composed from the rows, is read here. The envelope, the identity gate and
    the copies all go on from it (:attr:`PreparedSend.reading`).

    ``keep_skeleton`` (the web's): the reading keeps the skeleton of the message it reads, and
    ``finalize`` is called with it, ``finalize(held, skeleton)``, when the gate has left the header
    block as it was. ``held`` is a list that holds the message, which ``finalize`` may empty: the
    message is not read again once its skeleton is (the rewrite does not need it, and a failure
    of it can rebuild it from the skeleton), and nothing else holds it then, so that it is not alive
    while the wire message is written. ``finalize`` may answer a :class:`Finalized`, the wire bytes
    and the reading of them that it made from the skeleton, so that neither the draft nor the wire
    message is read again.

    ``date`` takes the place of the Date of a message that is composed from the rows (so that no
    other copy of it is made for that: ``prepare_submission`` writes it into a stored MIME that is
    relayed).

    ``spend`` is called once, as soon as the draft's own bytes are not read again: right after the
    message is composed from the rows (the files are in it), or, before ``finalize`` is given a
    skeleton, for a stored MIME that is rewritten (what is read of it has been read: its reading and
    its skeleton). The caller, who holds the snapshot, lets go of its holdings
    (:func:`let_go_of_bodies`); a stored MIME that is relayed as it is is the message itself and is
    never spent.
    """
    # (A message composed from the rows is written with CRLF line ends, in the one buffer it is
    # written to: the wire message is CRLF, and the step that makes it so (the identity gate or the
    # stamp) copies a body it has not read, so that the message is read again for every copy. It is
    # the message the reading is of, and the wire message is its header block changed.)
    raw = outgoing_mime(
        mailbox,
        item,
        relay_meetings=relay_meetings,
        files_read=files_read,
        decision=decision,
        crlf=True,
        date=date,
    )
    if raw is None:
        raise SendRefused("not_sendable")
    spent = False
    if spend is not None and raw is not item.mime_blob:
        spend()
        spent = True
    try:
        stored = decision.take_reading() if decision is not None else None
        kept = decision.take_skeleton() if decision is not None else None
        if (
            stored is not None
            and raw is item.mime_blob
            and decision is not None
            and decision.limits == header_limits
        ):
            if decision.error is not None:
                raise decision.error
            reading, skeleton = stored, kept
        else:
            reading = MessageReading.of(
                raw, limits=header_limits, keep=keep_skeleton and finalize is not None
            )
            skeleton = reading.take_skeleton()
    except MessageLimitError as exc:
        raise SendRefused("headers_too_long") from exc
    stored = kept = None
    meeting = relay_meetings and item.message_class.startswith(MEETING_CLASS_PREFIX)
    gated = identity_gate(raw)
    if gated is not raw or not keep_skeleton:
        skeleton = None  # (the header block is not the one the skeleton is of)
    raw = gated
    if finalize is not None and not meeting:
        # (what finalize makes of the message is another message, not this one with another header
        # block: the reading of this one is of no use to its copies, and is let go of before the
        # tree finalize builds. It writes the wire message from the skeleton of this one, when it is
        # given it, and then reads it from that skeleton: it is the reading of the wire message.)
        reading = None
        if skeleton is not None:
            if spend is not None and not spent:
                spend()  # (the stored MIME is read: its header block is all the item keeps)
            held = [raw]
            del raw, gated  # (the message is the finalizer's now, for as long as it needs it)
            done = finalize(held, skeleton)
        else:
            done = finalize(raw)
        if isinstance(done, Finalized):
            raw, reading = done.wire, done.reading
        else:
            raw = done
    skeleton = None
    recipients = envelope_addresses(item, raw, header_only=header_only, reading=reading)
    if not recipients:
        raise SendRefused("no_recipients")
    return PreparedSend(raw=raw, recipients=recipients, meeting=meeting, reading=reading)


def complete_send(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    prepared: PreparedSend,
    *,
    save_copy: bool,
    copy_mailbox: Mailbox | None,
    saved_folder: Folder | None,
    config: Config | None,
) -> tuple[OutboundMessage | None, Item | None]:
    """Submit the prepared message and, when ``save_copy``, file the Sent copy; return
    ``(outbound, copy)``.

    :func:`~pyexchangeserver.smtp.submission.submit` written out from its two halves, so that the
    Sent copy is filed from the wire bytes the first half made and not from the outbound row, which
    holds ``b""`` when no recipient is left to relay to (and, for a large message, has let go of
    what it stored). The bytes are taken out of ``prepared`` and dropped as soon as the wire message
    exists, so that while the copy is filed nothing but ``wire_mime`` holds them. A
    relayed meeting passes no envelope: it is read from the method-bearing bytes' headers.

    The copy is the wire message (Bcc header stripped, Date / Message-ID stamped) in
    ``copy_mailbox``'s ``saved_folder`` (the Sent role when None), with ``item``'s BCC rows kept on
    it exactly as they are: the blind recipients live there only. The draft is not deleted here.
    """
    raw = prepared.take_raw()
    with submission.large_message_slot(len(raw), wait=False):
        ready = submission.prepare_submission(
            raw,
            sender=submission.resolve_envelope_sender(session, mailbox, raw),
            recipients=None if prepared.meeting else prepared.recipients,
            read_wire_copy=False,
            reading=prepared.reading,
        )
        del raw
        outbound = submission.commit_submission(session, mailbox, ready, save_to_sent=False)
    if not save_copy:
        return outbound, None
    assert copy_mailbox is not None
    copy = file_sent_copy(
        session,
        copy_mailbox,
        ready.wire_mime,
        blind=[
            (row.email_address, row.display_name)
            for row in item.recipients
            if row.recipient_type == RecipientType.BCC
        ],
        folder=saved_folder,
        config=config,
    )
    return outbound, copy
