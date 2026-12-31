"""Send later: a message held until its time, and sent then (docs/send-later.md).

A scheduled message is **two things that are one**: the message, kept as a mail item in the
mailbox's **Outbox** (where Exchange keeps a message with a deferred-send time until it is due), and
an :class:`~pyexchangeserver.store.OutboundMessage` row in the state ``scheduled`` whose
``next_attempt_at`` is the due time (UTC) and whose ``compose_spec`` says which item it is
(``{"scheduled": {"item_id", "due", "by", "bytes"}}``). The relay's query is
``state = 'queued'``, so it never sees a held row; its pass releases the due ones first
(:func:`due_ids`, :func:`release_steps`). Nothing in the schema is new.

**Holding** (:func:`hold`, in the caller's write transaction): the due time must be inside the
window (:func:`check_due`), the user may hold at most :data:`MAX_SCHEDULED` messages and
:data:`MAX_SCHEDULED_BYTES` bytes of them, and the item moves to the Outbox with the property
``PidTagDeferredSendTime`` (0x3FEF) set, which is also what an Outlook client reads and writes.
**Cancelling** (:func:`cancel`) is the reverse in one transaction: the item back to Drafts, the row
deleted. Both need the row to be ``scheduled``, and so does the release's commit: SQLite has one
writer, so a cancel and a release are strictly one before the other, and whichever is second finds
the state it needs gone and changes nothing.

**Releasing** is a send like any other (:func:`~pyexchangeserver.outgoing.prepare_send`, then
:func:`~pyexchangeserver.smtp.submission.commit_submission` and the Sent copy), and it re-checks,
at the moment of sending, what was checked when the message was scheduled: the account is active
and has a mailbox, the message is still in the Outbox and has not been changed since the claim,
the From is one the account owns *as it stands now* (the identity gate here REFUSES where an
immediate send rewrites: a message must never go out under another identity than the one it was
scheduled with), the sender's domain is still one this server hosts, the recipients are within
the limit, and the account has not sent more than its hourly limit (counted now, from the rows it
has sent: scheduling is no way round it). A refusal ends the row ``failed`` and puts the message
back in Drafts. Releasing is **claimed** first, in one UPDATE with the state and the due test in
its ``WHERE``, which moves ``next_attempt_at`` to the end of a lease; the final transaction checks
the claim again and does the send, the Sent copy, the deletion of the Outbox item and the row's
move to ``sent`` all at once, so a crash leaves either a claimed row (taken over when the lease
ends) or a finished send, never a second send and never a lost message.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from . import outgoing
from .compose import is_mail_note
from .config import Config
from .content.headeredit import edit_headers
from .content.headerguard import DEFAULT_LIMITS
from .content.mime import defang_headers, straighten_headers
from .delivery import file_sent_copy, prepare_delivery
from .sendidentity import (
    CallerIdentity,
    aligned_envelope_sender,
    decide_send_identity,
    read_caller_identity,
    read_identity_headers,
)
from .slotsteps import Steps, need_slot
from .smtp.submission import commit_submission, prepare_submission
from .store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    MailDomain,
    OutboundMessage,
    OutboundState,
    RecipientType,
    SpecialFolder,
    User,
    allocate_change_number,
    session_scope,
)
from .store.constants import PT_UNICODE
from .store.service import (
    SCHEDULED_SPEC_PREFIX,
    delete_item,
    drop_scheduled_hold,
    folder_by_role,
    has_scheduled_hold,
    move_item,
)

logger = logging.getLogger(__name__)

#: A time this far in the past is forgiven (a clock a little behind, a form left open): the message
#: goes out at the next pass. Further back is refused.
PAST_GRACE = timedelta(minutes=2)
#: The furthest ahead a message may be scheduled.
MAX_AHEAD = timedelta(days=365)
#: Scheduled messages one account may hold, and the bytes they may weigh together.
MAX_SCHEDULED = 50
MAX_SCHEDULED_BYTES = 50 * 1024 * 1024
#: How long a claim holds a row; after it, the next pass takes the release over.
LEASE = timedelta(minutes=10)
#: Claims of one row (each one crashed, or met a transient error) before it is failed.
MAX_ATTEMPTS = 5
#: A message the hourly limit holds back is tried again this often, and given up after this long
#: past its time.
LIMIT_RETRY = timedelta(minutes=5)
LIMIT_GIVE_UP = timedelta(days=1)
#: The window the hourly limit counts over.
HOURLY_WINDOW = timedelta(hours=1)

#: ``PidTagDeferredSendTime`` ([MS-OXOMSG] 2.2.1.51), as the EWS layer keys it (a tag number
#: spelled ``0x3fef``, no property set), and its MAPI type (``PtypTime``).
DEFERRED_TAG = 0x3FEF
DEFERRED_KEY = "ews:xprop:||0x3fef||"
DEFERRED_TYPE = 0x40
_XPROP = "ews:xprop:"

_SPEC_PREFIX = SCHEDULED_SPEC_PREFIX

#: The property that says an Outbox item is the one a row holds: a random token made at the hold
#: (an item id can be reused by SQLite once its item is gone, a token cannot).
TOKEN_KEY = "pyx:hold-token"
_WEB_MESSAGE_ID = re.compile(r"<web\.[0-9a-f]{16,64}@[^>]+>\Z")


class _Hooks:
    """What another front end teaches the release (this module imports nothing of ``web``)."""

    #: ``(bytes, Message-ID) -> bytes``: the web's finishing of a message it composed (a plain-text
    #: part before the HTML one, its compose Message-ID). Set by the web app when it is built; a
    #: process without the web sends such a message as it was stored.
    web_finalize: Callable[[bytes, str], bytes] | None = None


HOOKS = _Hooks()

#: What a refusal says. ``code`` is for the callers (the web page, the EWS response code).
REFUSALS = {
    "past": "That time has already passed.",
    "too_far": "A message can be scheduled at most one year ahead.",
    "not_sendable": "This message cannot be scheduled.",
    "no_recipients": "Add at least one recipient.",
    "too_many_recipients": "That message has more recipients than one message may have.",
    "too_many": f"You can have at most {MAX_SCHEDULED} scheduled messages.",
    "too_big": "Your scheduled messages are too large together. Send or cancel some first.",
    "not_yours": "Only the owner of a mailbox can schedule a message in it.",
}


class ScheduleRefusedError(Exception):
    """A message cannot be scheduled: ``code`` is a key of :data:`REFUSALS`."""

    def __init__(self, code: str) -> None:
        super().__init__(REFUSALS.get(code, code))
        self.code = code


class NotScheduledError(Exception):
    """The row is not (or is no longer) a scheduled message of this mailbox. ``sent`` says that it
    has gone out meanwhile (the answer to a cancel that came too late)."""

    def __init__(self, *, sent: bool = False) -> None:
        super().__init__("sent" if sent else "gone")
        self.sent = sent


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def now_utc() -> datetime:
    return datetime.now(UTC)


def check_due(due: datetime, now: datetime) -> datetime:
    """``due`` as UTC, if it is inside the window: at most :data:`PAST_GRACE` before ``now`` and at
    most :data:`MAX_AHEAD` after it. A time with no zone is refused (it would be read in the zone
    of the server): callers convert from the user's zone first."""
    if due.tzinfo is None:
        raise ScheduleRefusedError("past")
    try:
        moment = due.astimezone(UTC)
    except OverflowError:
        raise ScheduleRefusedError("too_far") from None
    if moment < now - PAST_GRACE:
        raise ScheduleRefusedError("past")
    if moment > now + MAX_AHEAD:
        raise ScheduleRefusedError("too_far")
    return moment


def deferred_text(moment: datetime) -> str:
    """The stored text of a ``PtypTime`` property, as EWS carries it (UTC)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_deferred(text: str) -> datetime | None:
    """A ``PtypTime`` value as EWS carries it (``2026-11-20T10:00:00Z``, or with an offset, or with
    fractions of a second), as UTC; ``None`` for anything else. A value with no zone is UTC, as
    [MS-OXWSCDATA] says of a ``dateTime`` that has none for a property of this kind."""
    text = text.strip()
    if not text or len(text) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError):  # (a year 1 with a zone ahead of UTC does not fit)
        return None


def _is_deferred_key(key: str) -> bool:
    """Whether ``key`` (an ``ews:xprop:`` row key) is the deferred-send time in any spelling of its
    tag (``0x3fef``, ``0X3FEF``, ``16367``) and with no property set or name."""
    if not key.startswith(_XPROP):
        return False
    parts = key[len(_XPROP) :].split("|")
    if len(parts) != 5 or parts[0] or parts[1] or parts[3] or parts[4]:
        return False
    try:
        return int(parts[2].strip(), 0) == DEFERRED_TAG
    except ValueError:
        try:
            return int(parts[2].strip()) == DEFERRED_TAG
        except ValueError:
            return False


def deferred_time_of(item: Item) -> datetime | None:
    """The deferred-send time stored on ``item`` (``PidTagDeferredSendTime``), as UTC, or ``None``
    when it has none or one that cannot be read."""
    for prop in item.properties:
        if _is_deferred_key(prop.prop_key) and prop.value_text is not None:
            return parse_deferred(prop.value_text)
    return None


def _set_deferred(item: Item, moment: datetime | None) -> None:
    """Put the deferred-send time on ``item``, or take it off. A property the item has already, in
    whatever spelling its client wrote the tag, keeps its spelling and gets the new value (a second
    row of another spelling would outlive the client's clearing of the first); one that has none
    gets the canonical key."""
    found = [prop for prop in item.properties if _is_deferred_key(prop.prop_key)]
    if moment is None:
        for prop in found:
            item.properties.remove(prop)
        return
    for prop in found:
        prop.prop_type = DEFERRED_TYPE
        prop.value_text = deferred_text(moment)
    if not found:
        item.properties.append(
            ItemProperty(
                prop_key=DEFERRED_KEY, prop_type=DEFERRED_TYPE, value_text=deferred_text(moment)
            )
        )


def content_digest(item: Item) -> str:
    """A digest of what a send of ``item`` would say: the subject and body, the message itself, the
    recipients, the files and the properties (not the read flag, not the deferred-send time or
    the hold's own token). Taken when a message is held and read again at its release: a message
    that somebody changed in between is not sent."""
    h = hashlib.sha256()

    def feed(*parts: object) -> None:
        for part in parts:
            h.update(repr(part).encode("utf-8", "surrogatepass") + b"\x00")

    feed(item.message_class, item.subject, item.body, item.native_body_type)
    if item.mime_head is not None:
        feed(bytes(item.mime_head), item.mime_body_id, item.mime_len)
    else:  # (a row of the previous release's form: the bytes are in its old column)
        feed(hashlib.sha256(bytes(item.mime_blob or b"")).hexdigest())
    feed(
        sorted(
            (int(r.recipient_type), r.email_address, r.display_name, r.routing_type)
            for r in item.recipients
        )
    )
    feed(
        sorted(
            (a.attach_number, a.name, a.content_type, a.content_id, a.is_inline, a.size, a.blob_id)
            for a in item.attachments
        )
    )
    feed(
        sorted(
            (
                p.prop_key,
                p.prop_type,
                p.value_text,
                hashlib.sha256(bytes(p.value_blob)).hexdigest() if p.value_blob else None,
            )
            for p in item.properties
            if p.prop_key != TOKEN_KEY and not _is_deferred_key(p.prop_key)
        )
    )
    return h.hexdigest()


def _token_of(item: Item) -> str:
    return next((p.value_text or "" for p in item.properties if p.prop_key == TOKEN_KEY), "")


def _set_token(item: Item, token: str | None) -> None:
    found = [p for p in item.properties if p.prop_key == TOKEN_KEY]
    if token is None:
        for prop in found:
            item.properties.remove(prop)
    elif found:
        found[0].value_text = token
    else:
        item.properties.append(
            ItemProperty(prop_key=TOKEN_KEY, prop_type=PT_UNICODE, value_text=token)
        )


def is_held(session: Session, item: Item) -> bool:
    """Whether ``item`` is a message held for its time."""
    return has_scheduled_hold(session, item)


# --------------------------------------------------------------------------- #
# The spec of a row
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Spec:
    """What a scheduled row says: which item (``item_id`` is the item's primary key), when
    (``due``, UTC), and how many bytes it weighed when it was scheduled."""

    item_id: int
    due: datetime
    by: int
    size: int
    #: Whether a Sent copy is filed when it goes (EWS ``SaveItemToFolder`` / ``SendAndSaveCopy`` may
    #: say not), and in which folder (``copy_fid``: a folder id of the mailbox; ``None``: Sent).
    copy: bool = True
    copy_fid: int | None = None
    #: The identity of the held message (:data:`TOKEN_KEY`) and a digest of what was held
    #: (:func:`content_digest`): the release sends only that message, as it was held.
    token: str = ""
    digest: str = ""

    def dumps(self) -> str:
        body: dict[str, Any] = {
            "item_id": self.item_id,
            "due": deferred_text(self.due),
            "by": self.by,
            "bytes": self.size,
        }
        if not self.copy:
            body["copy"] = False
        if self.copy_fid is not None:
            body["fid"] = self.copy_fid
        body["tok"] = self.token
        body["dg"] = self.digest
        return json.dumps({"scheduled": body}, separators=(",", ":"))

    @classmethod
    def loads(cls, text: str | None) -> Spec | None:
        if not text or not text.startswith(_SPEC_PREFIX):
            return None
        try:
            body = json.loads(text)["scheduled"]
            due = parse_deferred(str(body["due"]))
            if due is None:
                return None
            fid = body.get("fid")
            return cls(
                int(body["item_id"]),
                due,
                int(body["by"]),
                int(body["bytes"]),
                copy=body.get("copy", True) is not False,
                copy_fid=int(fid) if fid is not None else None,
                token=str(body.get("tok", "")),
                digest=str(body.get("dg", "")),
            )
        except (ValueError, KeyError, TypeError):
            return None


def _rowcount(result: object) -> int:
    return cast("CursorResult[Any]", result).rowcount


def _scheduled_rows(session: Session, mailbox_id: int) -> list[tuple[OutboundMessage, Spec]]:
    rows = session.scalars(
        select(OutboundMessage)
        .where(
            OutboundMessage.mailbox_id == mailbox_id,
            OutboundMessage.state == OutboundState.SCHEDULED,
            OutboundMessage.compose_spec.like(_SPEC_PREFIX + "%"),
        )
        .order_by(OutboundMessage.next_attempt_at, OutboundMessage.id)
    ).all()
    held = [(row, spec) for row in rows if (spec := Spec.loads(row.compose_spec)) is not None]
    if not held:  # (nearly always, and it is asked for every item an EWS program changes)
        return []
    # A hold counts only while its message is in the Outbox: a message deleted or moved away has no
    # hold, even if a row was left. The items are asked for by their ids and the mailbox by its
    # folder: a condition on ``Item.mailbox_id`` would let SQLite go through the whole mailbox.
    live = set(
        session.scalars(
            select(Item.id)
            .join(Folder, Folder.id == Item.folder_id)
            .where(
                Item.id.in_({spec.item_id for _row, spec in held}),
                Folder.mailbox_id == mailbox_id,
                Folder.special_role == SpecialFolder.OUTBOX.value,
            )
        )
    )
    return [(row, spec) for row, spec in held if spec.item_id in live]


# --------------------------------------------------------------------------- #
# Holding, cancelling, listing
# --------------------------------------------------------------------------- #


def _envelope_count(item: Item) -> int:
    kinds = (int(RecipientType.TO), int(RecipientType.CC), int(RecipientType.BCC))
    return len({r.email_address.casefold() for r in item.recipients if r.recipient_type in kinds})


def _limits(config: Config | None) -> Config:
    return config if config is not None else Config()


def hold(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    *,
    due: datetime,
    now: datetime | None = None,
    config: Config | None = None,
    copy: bool = True,
    copy_folder: Folder | None = None,
) -> OutboundMessage:
    """Hold ``item`` (a mail message in the Drafts or the Outbox of ``mailbox``) until ``due``.

    Raises :class:`ScheduleRefusedError`. In the caller's write transaction: the item moves to the
    Outbox, carries the deferred-send time, and a row is made for it (or, for an item that is held
    already, the time of its row is changed). Nothing is sent."""
    moment_now = now or now_utc()
    moment = check_due(due, moment_now)
    if item.mailbox_id != mailbox.id or not is_mail_note(item):
        raise ScheduleRefusedError("not_sendable")
    if copy_folder is not None and copy_folder.mailbox_id != mailbox.id:
        # (the copy is filed at the release in a folder of this mailbox, found by its number: a
        # folder of another mailbox is not one that the release could file it in)
        raise ScheduleRefusedError("not_sendable")
    copy_fid = copy_folder.fid if copy_folder is not None else None
    folder = item.folder
    role = folder.special_role if folder is not None else None
    if role not in (SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value):
        raise ScheduleRefusedError("not_sendable")
    recipients = _envelope_count(item)
    if recipients > _limits(config).smtp_auth_recipients_per_message:
        raise ScheduleRefusedError("too_many_recipients")
    size = outgoing.draft_sizes(session, item.id).wire()
    held = _scheduled_rows(session, mailbox.id)
    mine = next(((row, spec) for row, spec in held if spec.item_id == item.id), None)
    others = [(row, spec) for row, spec in held if spec.item_id != item.id]
    if mine is None and len(others) >= MAX_SCHEDULED:
        raise ScheduleRefusedError("too_many")
    if sum(spec.size for _row, spec in others) + size > MAX_SCHEDULED_BYTES:
        raise ScheduleRefusedError("too_big")
    if role != SpecialFolder.OUTBOX.value:
        outbox = folder_by_role(session, mailbox.id, SpecialFolder.OUTBOX)
        if outbox is None:
            raise ScheduleRefusedError("not_sendable")
        move_item(session, item, outbox)
    _set_deferred(item, moment)
    token = (mine[1].token if mine is not None else "") or secrets.token_hex(16)
    _set_token(item, token)
    item.change_number = allocate_change_number(session, mailbox.id)
    spec = Spec(
        item.id,
        moment,
        mailbox.owner_user_id,
        size,
        copy,
        copy_fid,
        token=token,
        digest=content_digest(item),
    )
    if mine is not None:
        row = mine[0]
        row.next_attempt_at = moment
        row.compose_spec = spec.dumps()
        row.attempts = 0
        return row
    row = OutboundMessage(
        mailbox_id=mailbox.id,
        envelope_from=_from_text(item, mailbox),
        envelope_to="[]",
        mime_blob=b"",  # (the message is the Outbox item, not this row)
        state=OutboundState.SCHEDULED,
        next_attempt_at=moment,
        compose_spec=spec.dumps(),
    )
    session.add(row)
    session.flush()
    return row


def _from_text(item: Item, mailbox: Mailbox) -> str:
    for recipient in item.recipients:
        if recipient.recipient_type == RecipientType.ORIG and recipient.email_address:
            return recipient.email_address[:320]
    return mailbox.owner.primary_address[:320]


def _back_to_drafts(session: Session, item: Item) -> None:
    """The item out of the Outbox, back in Drafts, without a deferred-send time."""
    drafts = folder_by_role(session, item.mailbox_id, SpecialFolder.DRAFTS)
    folder = item.folder
    if drafts is not None and folder is not None and folder.special_role != drafts.special_role:
        move_item(session, item, drafts)
    _set_deferred(item, None)
    _set_token(item, None)
    item.change_number = allocate_change_number(session, item.mailbox_id)


def cancel(session: Session, mailbox_id: int, row_id: int) -> Item | None:
    """Cancel the scheduled message ``row_id`` of ``mailbox_id`` (or dismiss a failed one): the item
    goes back to Drafts and the row is deleted, in the caller's transaction. Returns the item (None
    when it was already gone). Raises :class:`NotScheduledError` for a row that is not this
    mailbox's, is not (or is no longer) held (``sent`` says it went out)."""
    row = session.get(OutboundMessage, row_id)
    if row is None or row.mailbox_id != mailbox_id:
        raise NotScheduledError
    spec = Spec.loads(row.compose_spec)
    if spec is None:
        raise NotScheduledError
    if row.state == OutboundState.SENT:
        raise NotScheduledError(sent=True)
    if row.state not in (OutboundState.SCHEDULED, OutboundState.FAILED):
        raise NotScheduledError
    item = session.get(Item, spec.item_id)
    if item is not None and item.mailbox_id != mailbox_id:
        item = None
    # (the row first, in a statement that repeats the state: a release that has committed has moved
    # it to ``sent``, and this one then changes nothing)
    gone = session.execute(
        delete(OutboundMessage)
        .where(OutboundMessage.id == row_id, OutboundMessage.state == row.state)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(gone) != 1:
        raise NotScheduledError
    session.expire(row)
    if item is not None and not has_scheduled_hold(session, item):
        # (only when no other row holds the message: dismissing an old failure must not unschedule
        # the message that was scheduled again since)
        folder = item.folder
        if folder is not None and folder.special_role == SpecialFolder.OUTBOX.value:
            _back_to_drafts(session, item)
    return item


def reconcile_edit(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    *,
    written: dict[str, str | None] | None = None,
    config: Config | None = None,
) -> None:
    """The owner saved a change to ``item`` without sending it (EWS UpdateItem, SaveOnly). When the
    item is a held message the hold follows the edit: the time it now carries (``written`` are the
    property writes of the change: a deferred-send time among them wins over the stored one, in
    whatever spelling of its tag) moves the row's time, the digest is taken again (the owner's
    own change is not a change by somebody else), and a time that is cleared or past ends the hold
    (the message goes back to Drafts). Raises :class:`ScheduleRefusedError` when the new time cannot
    be held (the hold is ended first). In the caller's transaction."""
    row = next(
        (r for r, spec in _scheduled_rows(session, mailbox.id) if spec.item_id == item.id), None
    )
    if row is None:
        return
    spec = Spec.loads(row.compose_spec)
    assert spec is not None
    for key, value in (written or {}).items():
        if _is_deferred_key(key):
            moment = parse_deferred(value) if value is not None else None
            _set_deferred(item, moment)
    due = deferred_time_of(item)
    if due is None or due < now_utc() - PAST_GRACE:
        cancel(session, mailbox.id, row.id)
        return
    copy_folder = (
        session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == spec.copy_fid)
        )
        if spec.copy_fid is not None
        else None
    )
    try:
        hold(
            session, mailbox, item, due=due, config=config, copy=spec.copy, copy_folder=copy_folder
        )
    except ScheduleRefusedError:
        cancel(session, mailbox.id, row.id)
        raise


def forget_hold(session: Session, item: Item) -> None:
    """The message ``item`` is being sent now, by a client that asked for it (EWS SendItem of an
    Outbox item): the row that held it for later is deleted, so that its time does not come to find
    nothing. In the caller's transaction, before it deletes the item."""
    drop_scheduled_hold(session, item)


@dataclass(frozen=True, slots=True)
class Held:
    """A scheduled (or failed) message as a list shows it."""

    row_id: int
    mid: int | None
    state: str
    due: datetime
    subject: str
    recipients: tuple[str, ...]
    sender: str
    error: str


def list_scheduled(
    session: Session, mailbox_id: int, *, failed_for: timedelta | None = None
) -> list[Held]:
    """The mailbox's scheduled messages, soonest first, then its failed ones (newest first, those of
    the last ``failed_for``, a week by default). Only this mailbox's rows, whatever the caller."""
    found = [_held(session, row, spec) for row, spec in _scheduled_rows(session, mailbox_id)]
    since = now_utc() - (failed_for if failed_for is not None else timedelta(days=7))
    failed = session.scalars(
        select(OutboundMessage)
        .where(
            OutboundMessage.mailbox_id == mailbox_id,
            OutboundMessage.state == OutboundState.FAILED,
            OutboundMessage.compose_spec.like(_SPEC_PREFIX + "%"),
            OutboundMessage.created_at >= since,
        )
        .order_by(OutboundMessage.id.desc())
        .limit(MAX_SCHEDULED)
    ).all()
    for row in failed:
        spec = Spec.loads(row.compose_spec)
        if spec is not None:
            found.append(_held(session, row, spec))
    return found


def _held(session: Session, row: OutboundMessage, spec: Spec) -> Held:
    item = session.get(Item, spec.item_id)
    if item is not None and item.mailbox_id != row.mailbox_id:
        item = None
    people: list[str] = []
    mid = None
    subject = ""
    if item is not None:
        mid = item.mid
        subject = item.subject
        people = [
            r.email_address
            for r in item.recipients
            if r.recipient_type
            in (int(RecipientType.TO), int(RecipientType.CC), int(RecipientType.BCC))
        ]
    return Held(
        row_id=row.id,
        mid=mid,
        state=str(row.state),
        due=_utc(row.next_attempt_at) or spec.due
        if row.state == OutboundState.SCHEDULED
        else spec.due,
        subject=subject,
        recipients=tuple(people[:20]),
        sender=row.envelope_from,
        error=(row.last_error or "")[:300],
    )


# --------------------------------------------------------------------------- #
# The release
# --------------------------------------------------------------------------- #


def due_ids(
    reader: Callable[[], AbstractContextManager[Session]], limit: int, now: datetime | None = None
) -> list[int]:
    """The ids of the scheduled rows that are due now, oldest due first, at most ``limit``."""
    moment = now or now_utc()
    with reader() as session:
        return list(
            session.scalars(
                select(OutboundMessage.id)
                .where(
                    OutboundMessage.state == OutboundState.SCHEDULED,
                    OutboundMessage.next_attempt_at.is_not(None),
                    OutboundMessage.next_attempt_at <= moment,
                )
                .order_by(OutboundMessage.next_attempt_at, OutboundMessage.id)
                .limit(limit)
            )
        )


@dataclass(frozen=True, slots=True)
class _Claim:
    attempt: int
    spec: Spec | None
    mailbox_id: int | None
    due: datetime


def _claim(factory: sessionmaker[Session], row_id: int, now: datetime) -> _Claim | None:
    """Claim a due row: one UPDATE with the state and the due test in its WHERE (so nobody else has
    it, and a row that was cancelled or released a moment ago is not claimed)."""
    with session_scope(factory) as session:
        result = session.execute(
            update(OutboundMessage)
            .where(
                OutboundMessage.id == row_id,
                OutboundMessage.state == OutboundState.SCHEDULED,
                OutboundMessage.next_attempt_at.is_not(None),
                OutboundMessage.next_attempt_at <= now,
            )
            .values(attempts=OutboundMessage.attempts + 1, next_attempt_at=now + LEASE)
            .execution_options(synchronize_session=False)
        )
        if _rowcount(result) != 1:
            return None
        attempt, text, mailbox_id = session.execute(
            select(
                OutboundMessage.attempts, OutboundMessage.compose_spec, OutboundMessage.mailbox_id
            ).where(OutboundMessage.id == row_id)
        ).one()
        spec = Spec.loads(text)
        return _Claim(attempt, spec, mailbox_id, spec.due if spec is not None else now)


def _still_ours(session: Session, row_id: int, attempt: int) -> OutboundMessage | None:
    row = session.get(OutboundMessage, row_id, populate_existing=True)
    if row is None or row.state != OutboundState.SCHEDULED or row.attempts != attempt:
        return None
    return row


def _end(
    factory: sessionmaker[Session],
    row_id: int,
    attempt: int,
    reason: str,
    *,
    to_drafts: bool = True,
    drop: bool = False,
) -> None:
    """End a claimed row ``failed`` with ``reason`` (nothing is sent), and put its message back in
    Drafts; with ``drop`` the row is deleted instead (its message was deleted by the user: there
    is nothing left to tell them about). Does nothing when the row is no longer this claim's."""
    with session_scope(factory) as session:
        if drop:
            session.execute(
                delete(OutboundMessage)
                .where(
                    OutboundMessage.id == row_id,
                    OutboundMessage.state == OutboundState.SCHEDULED,
                    OutboundMessage.attempts == attempt,
                )
                .execution_options(synchronize_session=False)
            )
            return
        _fail(session, row_id, attempt, reason, to_drafts=to_drafts)


def _fail(session: Session, row_id: int, attempt: int, reason: str, *, to_drafts: bool) -> bool:
    row = _still_ours(session, row_id, attempt)
    if row is None:
        return False
    spec = Spec.loads(row.compose_spec)
    row.state = OutboundState.FAILED
    row.next_attempt_at = None
    row.last_error = reason[:500]
    logger.info("scheduled send %s failed: %s", row_id, reason)
    if to_drafts and spec is not None and row.mailbox_id is not None:
        item = session.get(Item, spec.item_id)
        if (
            item is not None
            and item.mailbox_id == row.mailbox_id
            and item.folder is not None
            and item.folder.special_role == SpecialFolder.OUTBOX.value
        ):
            _back_to_drafts(session, item)
    return True


def _retry(factory: sessionmaker[Session], row_id: int, attempt: int, when: datetime) -> None:
    """Give the claim back: due again at ``when``, and the attempt not counted."""
    with session_scope(factory) as session:
        session.execute(
            update(OutboundMessage)
            .where(
                OutboundMessage.id == row_id,
                OutboundMessage.state == OutboundState.SCHEDULED,
                OutboundMessage.attempts == attempt,
            )
            .values(attempts=OutboundMessage.attempts - 1, next_attempt_at=when)
            .execution_options(synchronize_session=False)
        )


@dataclass(frozen=True, slots=True)
class _Facts:
    user_id: int
    item_id: int
    change_number: int
    size: int
    message_id: str
    identity: CallerIdentity


class _RefusedError(Exception):
    """The release is refused: ``reason`` ends the row. ``gone``: the message itself no longer
    exists (it was deleted from the Outbox), so there is nothing to show the user and the row is
    removed instead of kept as ``failed``."""

    def __init__(self, reason: str, *, gone: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.gone = gone


def _read_facts(
    reader: Callable[[], AbstractContextManager[Session]], row_id: int, claim: _Claim
) -> _Facts:
    """The facts the release rests on, in a short read: the account is there and active, the item
    is still the one in the Outbox. Raises :class:`_Refused`."""
    spec = claim.spec
    if spec is None or claim.mailbox_id is None:
        raise _RefusedError("The scheduled message could not be read.")
    with reader() as session:
        mailbox = session.get(Mailbox, claim.mailbox_id)
        user = session.get(User, mailbox.owner_user_id) if mailbox is not None else None
        if mailbox is None or user is None:
            raise _RefusedError("The account no longer exists.")
        if not user.is_active:
            raise _RefusedError("The account is disabled.")
        item = session.get(Item, spec.item_id)
        if item is None or item.mailbox_id != mailbox.id:
            raise _RefusedError("The message was deleted.", gone=True)
        if (
            item.folder is None
            or item.folder.special_role != SpecialFolder.OUTBOX.value
            or not is_mail_note(item)
        ):
            raise _RefusedError("The message is no longer in the Outbox.")
        problem = _verify(item, spec)
        if problem is not None:
            raise problem
        return _Facts(
            user_id=user.id,
            item_id=item.id,
            change_number=item.change_number,
            size=outgoing.draft_sizes(session, item.id).wire(),
            message_id=item.internet_message_id or "",
            identity=read_caller_identity(session, user),
        )


def _verify(item: Item, spec: Spec) -> _RefusedError | None:
    """Whether ``item`` is the message the row holds, as it was held: the token it was given (an
    item id that SQLite reused for another message has none: that one is not touched, and the row
    is dropped) and the digest of its content (a message changed by anyone but through the owner's
    own new hold is not sent: it goes back to Drafts and says why)."""
    if not spec.token or _token_of(item) != spec.token:
        return _RefusedError("The scheduled message is no longer there.", gone=True)
    if content_digest(item) != spec.digest:
        return _RefusedError("The message was changed after it was scheduled, so it was not sent.")
    return None


@dataclass(slots=True)
class _Prepared:
    submission: Any
    identity: CallerIdentity
    recipients: int
    sender_domain: str
    blind: tuple[tuple[str, str], ...]
    change_number: int
    refusal: str | None = None


def _hosted(session: Session, address: str) -> bool:
    """Whether the domain of ``address`` is one this server hosts. A server with no domain rows at
    all (a bare test or development database) has no list to check against."""
    domain = address.rpartition("@")[2].lower().rstrip(".")
    if session.scalar(select(func.count()).select_from(MailDomain)) == 0:
        return True
    return (
        session.scalar(select(MailDomain.id).where(func.lower(MailDomain.name) == domain))
        is not None
    )


def _prepare(
    facts: _Facts, snapshot: outgoing.DraftSnapshot, config: Config | None, now: datetime
) -> _Prepared:
    """The message made ready, with no session: the identity gate that refuses, the Date made the
    time of sending, the plain-text part of a web message, the envelope and the wire bytes."""
    identity = facts.identity
    limits = config.header_limits if config is not None else DEFAULT_LIMITS

    def gate(raw: bytes) -> bytes:
        # (the header block is read as the parser and the recipients' clients read it: see
        # :func:`~pyexchangeserver.sendidentity.gate_send_identity`)
        raw = defang_headers(straighten_headers(raw))
        decision = decide_send_identity(identity, read_identity_headers(raw))
        if decision.changes_headers:
            raise outgoing.SendRefused("send_as_denied")
        return edit_headers(raw, remove=["Date"], add=[("Date", format_datetime(now))])

    finalize = None
    web_finalize = HOOKS.web_finalize
    if web_finalize is not None and _WEB_MESSAGE_ID.match(facts.message_id):
        # the web's compose: its plain-text part, as an immediate Send writes it
        message_id = facts.message_id
        finalize = lambda raw, skeleton=None: web_finalize(raw, message_id)  # noqa: E731

    item = outgoing.draft_from_snapshot(snapshot)
    try:
        prepared = outgoing.prepare_send(
            item.folder.mailbox,
            item,
            header_limits=limits,
            identity_gate=gate,
            relay_meetings=False,
            header_only=False,
            finalize=finalize,
            files_read=snapshot.files_read,
            decision=snapshot.decision,
            spend=lambda: outgoing.let_go_of_bodies(snapshot, item),
        )
    except outgoing.SendRefused as refused:
        text = {
            "send_as_denied": "The sender address is no longer one this account may send from.",
            "no_recipients": "The message has no recipients.",
            "headers_too_long": "The message headers are too long.",
        }.get(refused.reason, "The message cannot be sent.")
        return _Prepared(None, identity, 0, "", (), facts.change_number, refusal=text)
    raw = prepared.take_raw()
    sender = aligned_envelope_sender(identity, raw)
    ready = prepare_submission(
        raw,
        sender=sender,
        recipients=prepared.recipients,
        read_wire_copy=True,
        reading=prepared.take_reading(),
    )
    blind = tuple(
        (r.email_address, r.display_name)
        for r in snapshot.recipients
        if r.recipient_type == RecipientType.BCC
    )
    return _Prepared(
        ready,
        identity,
        len(prepared.recipients),
        sender.rpartition("@")[2],
        blind,
        snapshot.change_number,
    )


def sent_last_hour(session: Session, mailbox_id: int, now: datetime) -> int:
    """How many messages the mailbox has sent in the last hour: its client sends (rows with no
    compose spec: every EAS, EWS, web and SMTP send makes one, one to local recipients only too).
    The rows a rule, a meeting or an auto-reply recorded, and the scheduled rows themselves, are
    not counted."""
    return (
        session.scalar(
            select(func.count())
            .select_from(OutboundMessage)
            .where(
                OutboundMessage.mailbox_id == mailbox_id,
                OutboundMessage.compose_spec.is_(None),
                OutboundMessage.created_at >= now - HOURLY_WINDOW,
            )
        )
        or 0
    )


def _commit(
    session: Session,
    row_id: int,
    claim: _Claim,
    facts: _Facts,
    prepared: _Prepared,
    config: Config | None,
    now: datetime,
) -> str:
    """The one write transaction of a release: ``"sent"``; ``"lost"`` (the row is no longer this
    claim's: cancelled, or taken over); ``"changed"`` (the message or the identity changed since it
    was prepared: the claim is given back); ``"limit"`` (the hourly limit); or ``"failed:<why>"``
    (the row is ended). Anything but ``"sent"`` has sent nothing."""
    row = _still_ours(session, row_id, claim.attempt)
    if row is None or claim.spec is None or row.mailbox_id is None:
        return "lost"
    mailbox = session.get(Mailbox, row.mailbox_id)
    user = session.get(User, facts.user_id)
    if mailbox is None or user is None or mailbox.owner_user_id != user.id:
        _fail(session, row_id, claim.attempt, "The account no longer exists.", to_drafts=False)
        return "failed:account"
    if not user.is_active:
        _fail(session, row_id, claim.attempt, "The account is disabled.", to_drafts=False)
        return "failed:disabled"
    item = session.get(Item, claim.spec.item_id)
    if (
        item is None
        or item.mailbox_id != mailbox.id
        or item.folder is None
        or item.folder.special_role != SpecialFolder.OUTBOX.value
    ):
        _fail(
            session,
            row_id,
            claim.attempt,
            "The message is no longer in the Outbox.",
            to_drafts=False,
        )
        return "failed:gone"
    problem = _verify(item, claim.spec)
    if problem is not None:
        _fail(
            session,
            row_id,
            claim.attempt,
            problem.reason,
            to_drafts=not problem.gone,
        )
        return "failed:changed"
    if (
        item.change_number != prepared.change_number
        or read_caller_identity(session, user) != prepared.identity
    ):
        return "changed"
    limits = _limits(config)
    if prepared.recipients > limits.smtp_auth_recipients_per_message:
        _fail(session, row_id, claim.attempt, REFUSALS["too_many_recipients"], to_drafts=True)
        return "failed:recipients"
    if not _hosted(session, f"x@{prepared.sender_domain}"):
        _fail(
            session,
            row_id,
            claim.attempt,
            "The sender's domain is no longer hosted here.",
            to_drafts=True,
        )
        return "failed:domain"
    if sent_last_hour(session, mailbox.id, now) >= limits.smtp_auth_messages_per_hour:
        return "limit"
    ready = prepared.submission
    if ready.wire_reading is None:
        ready = replace(ready, wire_reading=prepare_delivery(ready.wire_mime, mime=ready.wire))
    commit_submission(session, mailbox, ready, save_to_sent=False)
    if claim.spec.copy:
        copy_folder = None
        if claim.spec.copy_fid is not None:
            copy_folder = session.scalar(
                select(Folder).where(
                    Folder.mailbox_id == mailbox.id, Folder.fid == claim.spec.copy_fid
                )
            )
        file_sent_copy(
            session,
            mailbox,
            ready.wire_mime,
            blind=prepared.blind,
            folder=copy_folder,
            config=config,
            prepared=ready.wire_reading,
        )
    row.state = OutboundState.SENT  # (before the delete: a deleted message's hold is dropped)
    row.next_attempt_at = None
    row.last_error = None
    delete_item(session, item)
    return "sent"


def release_steps(
    factory: sessionmaker[Session],
    reader: sessionmaker[Session],
    row_id: int,
    *,
    config: Config | None = None,
    now: datetime | None = None,
) -> Steps[str]:
    """Release the scheduled row ``row_id`` if it is due and nobody has it: the steps of a send
    (the slot a large message needs is waited for on the event loop). Returns what came of it:
    ``"skipped"`` (not due, or someone else's claim), ``"sent"``, ``"retry"`` (held for a later
    pass) or ``"failed"``. Never raises for what is wrong with the row."""
    moment = now or now_utc()
    claim = _claim(factory, row_id, moment)
    if claim is None:
        return "skipped"
    attempt = claim.attempt
    try:
        if attempt > MAX_ATTEMPTS:
            _end(factory, row_id, attempt, f"Gave up after {MAX_ATTEMPTS} attempts.")
            return "failed"
        try:
            facts = _read_facts(reader, row_id, claim)
        except _RefusedError as refused:
            _end(factory, row_id, attempt, refused.reason, drop=refused.gone)
            return "failed"
        yield from need_slot(facts.size)
        loaded = outgoing.load_draft_for_send(
            reader,
            facts.item_id,
            relay_meetings=False,
            limits=config.header_limits if config is not None else None,
            anew=_WEB_MESSAGE_ID.match(facts.message_id) is not None,
        )
        if loaded is None:
            _end(factory, row_id, attempt, "The message was deleted.", drop=True)
            return "failed"
        snapshot = loaded[0]
        del loaded
        prepared = _prepare(facts, snapshot, config, moment)
        del snapshot
        if prepared.refusal is not None:
            _end(factory, row_id, attempt, prepared.refusal)
            return "failed"
        with session_scope(factory) as session:
            outcome = _commit(session, row_id, claim, facts, prepared, config, moment)
        del prepared
    except Exception:  # noqa: BLE001 - a transient trouble (the database is busy): later
        logger.exception("scheduled send %s met an error; it is tried again", row_id)
        _retry_after_error(factory, row_id, attempt, moment)
        return "retry"
    if outcome == "sent":
        return "sent"
    if outcome == "changed":
        _retry(factory, row_id, attempt, moment + timedelta(seconds=5))
        return "retry"
    if outcome == "limit":
        if moment - claim.due > LIMIT_GIVE_UP:
            _end(factory, row_id, attempt, "The hourly sending limit was reached for a whole day.")
            return "failed"
        _retry(factory, row_id, attempt, moment + LIMIT_RETRY)
        return "retry"
    return "failed" if outcome.startswith("failed") else "skipped"


def _retry_after_error(
    factory: sessionmaker[Session], row_id: int, attempt: int, now: datetime
) -> None:
    try:
        with session_scope(factory) as session:
            session.execute(
                update(OutboundMessage)
                .where(
                    OutboundMessage.id == row_id,
                    OutboundMessage.state == OutboundState.SCHEDULED,
                    OutboundMessage.attempts == attempt,
                )
                .values(
                    next_attempt_at=now + timedelta(seconds=30 * attempt),
                    # (generic: the queue shows this to admins, and the detail of an error can hold
                    # bound parameters; it is in the log)
                    last_error="A temporary error; the release is tried again.",
                )
                .execution_options(synchronize_session=False)
            )
    except Exception:  # noqa: BLE001 - the lease runs out and the row is taken over
        logger.exception("scheduled send %s: the retry could not be recorded", row_id)


__all__ = [
    "DEFERRED_KEY",
    "DEFERRED_TAG",
    "LEASE",
    "MAX_AHEAD",
    "MAX_SCHEDULED",
    "MAX_SCHEDULED_BYTES",
    "PAST_GRACE",
    "REFUSALS",
    "Held",
    "NotScheduledError",
    "ScheduleRefusedError",
    "Spec",
    "cancel",
    "check_due",
    "deferred_time_of",
    "due_ids",
    "forget_hold",
    "hold",
    "is_held",
    "reconcile_edit",
    "content_digest",
    "list_scheduled",
    "release_steps",
    "sent_last_hour",
]
