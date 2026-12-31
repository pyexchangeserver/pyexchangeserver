"""``pyexchange-admin reparse-mail`` -- re-read the stored MIME of mail an older parser delivered.

Delivery now walks the whole MIME tree (``content/mime.py``): nested attachments,
HTML split around an attachment, single-part attachments, ``message/rfc822`` named after its
subject, 8-bit headers, ``IsInline`` by Content-ID. Mail that arrived BEFORE that still has the
attachment rows, body and preview the old parser made of it, although the message itself is stored
intact (``Item.mime_blob``). This module reads each such message again with exactly the code
delivery runs -- :func:`~pyexchangeserver.content.mime.parse_message`, then the winmail.dat
unwrapping a received note gets (:func:`~pyexchangeserver.content.tnef.unwrapped_copy`, which
:func:`~pyexchangeserver.delivery.prepare_delivery` also calls) -- and reconciles the item with the
result.

What it never touches: the stored MIME, ids, the folder, and anything a client set (read state,
flag, categories). What it changes, for a RECEIVED plain mail note only:

* **Attachment rows.** A row whose content the new parse also produces is KEPT -- its row id and
  ``attach_number`` (hence the EWS AttachmentId and the EAS FileReference a client may hold) do not
  move; only its metadata (name, type, Content-ID, ``IsInline``) is brought to what delivery would
  write now. A missing attachment is ADDED with the next ordinal (never a reused one). A row the new
  parse does not produce is left alone (a TNEF-extracted file, a client's own attachment, anything
  unknown) -- except, with ``prune_stale``, a row the OLD parser made that the new one deliberately
  does not (the 0-byte ``multipart/mixed`` phantom, a text part now read as the body): those the
  old-parser reading of the same bytes proves are its artifacts. An attachment the old parser DID
  find but the item no longer has was removed by a client and is not put back.
* **Body, native type, preview** -- only while the stored body is still what delivery derived (by
  the old parser or the new one); a body a client edited since is left alone.
* **Subject and recipient display names**, only to repair U+FFFD replacement characters an 8-bit
  header produced.
* The **TNEF expansion record** (``mail:tnef``) for a winmail.dat that delivery would now unwrap.

Skipped on purpose: anything authored here (Drafts, Outbox, Sent), anything that is not a plain
``IPM.Note`` (meeting messages, reports), associated (hidden) items, S/MIME (signed or encrypted
bytes are relayed exactly), and messages without a stored MIME.

A changed item gets a new change number through the store's normal path
(:func:`~pyexchangeserver.store.service.touch_item`), so EAS Sync sends it as a ``Change`` with its
new ``airsyncbase:Attachments`` and EWS SyncFolderItems as an ``Update``.

Locking: every store transaction takes SQLite's write lock (``BEGIN IMMEDIATE``), so the work is cut
into short ones. A batch is READ in one transaction (snapshots only), PARSED with no transaction
open, and -- under ``--apply`` -- written in a second one that first checks the item has not changed
since it was read. Batches are bounded by message count and by bytes, and a run by ``limit``
changed messages. A second run over the same messages changes nothing.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..compose import _PROTECTED_TYPES, TNEF_MARKER, mark_tnef_expansion
from ..content.headerguard import DEFAULT_POLICY, parse_bytes, parse_headers
from ..content.mime import ParsedAttachment, ParsedMessage, _attachment, _decode_text, read_tree
from ..content.tnef import TnefOutcome, unwrapped_copy
from ..store import (
    Attachment,
    Folder,
    Item,
    Recipient,
    RecipientType,
    SpecialFolder,
    session_scope,
)
from ..store.service import touch_item, update_item

#: Messages per batch, and the most message bytes read into one batch (an attachment-heavy mailbox
#: is cut by bytes first). A batch is one short read transaction and one short write transaction.
DEFAULT_BATCH_SIZE = 25
BATCH_BYTES = 24 * 1024 * 1024
#: The most changed messages one run handles unless told otherwise (a re-run continues).
DEFAULT_LIMIT = 1000

_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"
#: Folder roles whose items are authored on this server, not received.
_AUTHORED = frozenset(
    {SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value, SpecialFolder.SENT.value}
)


# --------------------------------------------------------------------------- #
# Snapshots (what is read from the store) and plans (what would change)
# --------------------------------------------------------------------------- #


def _digest(content: bytes | None) -> bytes:
    return hashlib.blake2b(content or b"", digest_size=16).digest()


@dataclass(slots=True)
class RowSnap:
    """One stored attachment row, as read."""

    attach_number: int
    name: str
    content_type: str
    content_id: str | None
    is_inline: bool
    size: int
    digest: bytes


@dataclass(slots=True)
class ItemSnap:
    """One stored message, as read: everything a plan needs, no live ORM objects."""

    item_id: int
    mid: int
    change_number: int
    folder_label: str
    subject: str
    native_body_type: int
    body: str
    preview: str
    raw: bytes
    rows: list[RowSnap]
    has_tnef_record: bool
    #: (recipient row id, recipient type, address, display name) of rows with a replacement char.
    garbled_names: list[tuple[int, int, str, str]]


@dataclass(slots=True)
class Candidate:
    """A message the metadata pass found worth reading."""

    item_id: int
    mid: int
    size: int


@dataclass(slots=True)
class RowUpdate:
    attach_number: int
    expected: ParsedAttachment
    changes: list[str]


@dataclass(slots=True)
class Plan:
    """What reconciling one message with its re-parse would do (empty = nothing)."""

    item_id: int
    mid: int
    change_number: int
    label: str
    #: Why nothing was planned at all.
    skip: str | None = None
    parsed: ParsedMessage | None = None
    outcome: TnefOutcome | None = None
    #: Attachments the new parse has no row for, and the ordinals their rows will take (the next
    #: ones after the highest the item has ever shown, so no ordinal is reused).
    adds: list[ParsedAttachment] = field(default_factory=list)
    add_numbers: list[int] = field(default_factory=list)
    #: Rows kept whose metadata moves.
    updates: list[RowUpdate] = field(default_factory=list)
    #: expected attachment id() -> the attach_number of the row that stands for it.
    kept: dict[int, int] = field(default_factory=dict)
    #: attach_numbers to delete (only with prune_stale).
    removes: list[int] = field(default_factory=list)
    #: Rows only the old parser made, left in place (no prune_stale).
    stale_kept: list[RowSnap] = field(default_factory=list)
    #: Rows neither parser accounts for (TNEF files, a client's own), left in place.
    unknown_kept: list[RowSnap] = field(default_factory=list)
    #: Attachments the old parser found and the item no longer has: removed by a client.
    withheld: list[ParsedAttachment] = field(default_factory=list)
    body: tuple[int, str, str] | None = None
    preview: str | None = None
    #: A body that is neither parse's: left alone.
    body_foreign: bool = False
    subject: str | None = None
    names: list[tuple[int, str]] = field(default_factory=list)
    tnef_record: bool = False
    has_attachments_before: bool = False
    has_attachments_after: bool = False
    #: Per-row notes for the report, in order.
    lines: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(
            self.skip is None
            and (
                self.adds
                or self.updates
                or self.removes
                or self.body is not None
                or self.preview is not None
                or self.subject is not None
                or self.names
                or self.tnef_record
            )
        )


def snapshot(item: Item, folder: Folder) -> ItemSnap | None:
    """Read ``item`` into a snapshot (``None`` when it has no stored MIME)."""
    raw = item.mime_blob
    if not raw:
        return None
    return ItemSnap(
        item_id=item.id,
        mid=item.mid,
        change_number=item.change_number,
        folder_label=folder.display_name or folder.special_role or "?",
        subject=item.subject or "",
        native_body_type=item.native_body_type or 1,
        body=item.body or "",
        preview=item.body_preview or "",
        raw=raw,
        rows=[
            RowSnap(
                a.attach_number,
                a.name,
                a.content_type,
                a.content_id,
                bool(a.is_inline),
                a.size,
                _digest(a.content),
            )
            for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ],
        has_tnef_record=any(p.prop_key == TNEF_MARKER for p in item.properties),
        garbled_names=[
            (r.id, int(r.recipient_type), r.email_address, r.display_name)
            for r in item.recipients
            if _REPLACEMENT in (r.display_name or "")
        ],
    )


# --------------------------------------------------------------------------- #
# The two readings of a stored message
# --------------------------------------------------------------------------- #


def delivery_reading(raw: bytes) -> tuple[ParsedMessage, TnefOutcome]:
    """The message as delivery reads a received note: parsed, winmail.dat unwrapped.

    The very reading :func:`~pyexchangeserver.delivery.prepare_delivery` makes for a received note
    (``ReceivedNote``: :func:`~pyexchangeserver.content.tnef.unwrapped_copy` of
    :func:`~pyexchangeserver.content.mime.parse_message`); a message with no winmail.dat comes
    back as it was parsed, with an outcome that did nothing. Only the part that reads the bytes is
    run: the iMIP answers and OOF's loop guards are no concern of a re-parse.

    The message is read ONCE, and the TNEF entity that stands in for a message that is nothing but
    a winmail.dat is that reading's own (:attr:`~pyexchangeserver.content.mime.TreeReading.top`),
    as delivery's is (:meth:`~pyexchangeserver.content.reading.MessageReading.top_tnef`): a message
    that ``parse_message`` leaves no attachment for because it is a winmail.dat has the entity
    here, and is unwrapped, whatever its name is made of (a second
    reading of the bytes as received, which this made, did not find the entity of a name that only
    the defang makes ``winmail.dat``, and the message stayed as it was lost).
    """
    read = read_tree(raw)

    def standing_in(_raw: bytes) -> ParsedAttachment | None:
        return None if read.top is None else replace(read.top)

    return unwrapped_copy(read.parsed, raw, top_of=standing_in)


@dataclass(slots=True)
class LegacyReading:
    """The message as delivery read it BEFORE delivery walked the whole MIME tree: the body the
    stdlib's ``get_body`` picks, and the attachments ``iter_attachments`` yields (the top level of a
    multipart only, a multipart container or two included)."""

    native_body_type: int
    body: str
    attachments: list[ParsedAttachment]


def legacy_reading(raw: bytes) -> LegacyReading:
    message = parse_bytes(raw, DEFAULT_POLICY)
    assert isinstance(message, EmailMessage)

    def text(subtype: str) -> str | None:
        part = message.get_body(preferencelist=(subtype,))
        return _decode_text(part) if isinstance(part, EmailMessage) else None

    shadow = ParsedMessage()
    shadow.set_body(text("plain"), text("html"))
    found: list[ParsedAttachment] = []
    for part in message.iter_attachments():
        if not isinstance(part, EmailMessage):
            continue
        att = _attachment(part)
        att.name = part.get_filename() or "attachment"
        found.append(att)
    return LegacyReading(shadow.native_body_type, shadow.native_body, found)


class _Lazy:
    """The pre-B1 reading of a message, made on first use."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self._reading: LegacyReading | None = None

    @property
    def reading(self) -> LegacyReading:
        if self._reading is None:
            self._reading = legacy_reading(self._raw)
        return self._reading


# --------------------------------------------------------------------------- #
# Planning one message
# --------------------------------------------------------------------------- #


def _clean(text: str, limit: int = 60) -> str:
    """``text`` for a terminal line: printable, one line, shortened."""
    shown = "".join(c if c.isprintable() else "?" for c in text)
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


def skip_reason(snap: ItemSnap) -> str | None:
    """Why a message read from the store is out of scope (S/MIME: its exact bytes are relayed)."""
    headers = parse_headers(snap.raw)
    if headers.get_content_type() in _PROTECTED_TYPES:
        return "S/MIME (signed or encrypted)"
    return None


def _claim(pool: list[ParsedAttachment], digest: bytes) -> ParsedAttachment | None:
    for index, att in enumerate(pool):
        if _digest(att.content) == digest:
            return pool.pop(index)
    return None


def _metadata_changes(row: RowSnap, want: ParsedAttachment) -> list[str]:
    changes: list[str] = []
    if row.name != want.name:
        changes.append(f"name {_clean(row.name, 40)!r} -> {_clean(want.name, 40)!r}")
    if row.content_type != want.content_type:
        changes.append(f"type {row.content_type} -> {want.content_type}")
    if row.content_id != want.content_id:
        changes.append(f"Content-ID {row.content_id!r} -> {want.content_id!r}")
    if row.is_inline != want.is_inline:
        changes.append(f"IsInline {int(row.is_inline)} -> {int(want.is_inline)}")
    return changes


def _pair_rows(rows: list[RowSnap], expected: list[ParsedAttachment]) -> list[int | None]:
    """For each expected attachment, the index of the stored row with the same content that stands
    for it (a row of the same name and type first, then any), each row once.

    An embedded message is stored as the server writes it, and versions up to 0.1.7 wrote the long
    ids in its header as encoded words. A row left over that has its type and its name, or the one
    the old parser gave it, stands for it: it would be added beside itself otherwise."""
    taken: set[int] = set()
    chosen: list[int | None] = [None] * len(expected)
    digests = [_digest(e.content) for e in expected]
    for exact in (True, False):
        for i, want in enumerate(expected):
            if chosen[i] is not None:
                continue
            for j, row in enumerate(rows):
                if j in taken or row.digest != digests[i]:
                    continue
                if exact and (row.name, row.content_type) != (want.name, want.content_type):
                    continue
                chosen[i] = j
                taken.add(j)
                break
    for i, want in enumerate(expected):
        if chosen[i] is not None or not want.content_type.startswith("message/"):
            continue
        for j, row in enumerate(rows):
            if j in taken or row.content_type != want.content_type:
                continue
            if row.name in (want.name, "attachment"):
                chosen[i] = j
                taken.add(j)
                break
    return chosen


def plan_message(snap: ItemSnap, *, prune_stale: bool = False) -> Plan:
    """Compare the stored message with a fresh reading of its MIME; change nothing."""
    plan = Plan(snap.item_id, snap.mid, snap.change_number, snap.folder_label)
    reason = skip_reason(snap)
    if reason is not None:
        plan.skip = reason
        return plan
    try:
        parsed, outcome = delivery_reading(snap.raw)
    except Exception as exc:  # a message that cannot be read is reported, never fatal
        plan.skip = f"cannot be parsed ({type(exc).__name__})"
        return plan
    plan.parsed, plan.outcome = parsed, outcome
    # The pre-B1 reading is only needed to judge what does not match (mail already right never
    # asks for it), and reading it costs as much as the parse above.
    old = _Lazy(snap.raw)

    # --- attachment rows -------------------------------------------------------------------
    expected = parsed.attachments
    chosen = _pair_rows(snap.rows, expected)
    paired = {j for j in chosen if j is not None}
    loose = len(paired) != len(snap.rows) or len(paired) != len(expected)
    old_pool = list(old.reading.attachments) if loose else []
    for i, want in enumerate(expected):
        j = chosen[i]
        if j is None:
            continue
        row = snap.rows[j]
        plan.kept[id(want)] = row.attach_number
        _claim(old_pool, row.digest)  # the old parse's counterpart of a row that is kept
        moves = _metadata_changes(row, want)
        if moves:
            plan.updates.append(RowUpdate(row.attach_number, want, moves))
            plan.lines.append(
                f"~ attachment #{row.attach_number} {_clean(row.name)!r}: " + "; ".join(moves)
            )
    for i, want in enumerate(expected):
        if chosen[i] is not None:
            continue
        if _claim(old_pool, _digest(want.content)) is not None:
            # delivery found it the old way too, so a client removed this row: not put back
            plan.withheld.append(want)
            plan.lines.append(
                f"= attachment {_clean(want.name)!r} was removed by a client; not put back"
            )
        else:
            plan.adds.append(want)
            inline = f", inline cid:{_clean(want.content_id or '', 30)}" if want.is_inline else ""
            plan.lines.append(
                f"+ attachment {_clean(want.name)!r} "
                f"({want.content_type}, {len(want.content)} bytes{inline})"
            )
    for j, row in enumerate(snap.rows):
        if j in paired:
            continue
        shown = (
            f"attachment #{row.attach_number} {_clean(row.name)!r} "
            f"({row.content_type}, {row.size} bytes)"
        )
        if _claim(old_pool, row.digest) is not None:
            if prune_stale:
                plan.removes.append(row.attach_number)
                plan.lines.append(f"- {shown}: made by the old parser, not by the new one")
            else:
                plan.stale_kept.append(row)
                plan.lines.append(
                    f"= {shown} is an artifact of the old parser (--prune-stale removes it)"
                )
        else:
            plan.unknown_kept.append(row)
            plan.lines.append(f"= {shown} is not in the message; left alone")
    first_free = max((row.attach_number for row in snap.rows), default=-1) + 1
    plan.add_numbers = list(range(first_free, first_free + len(plan.adds)))
    plan.has_attachments_before = bool(snap.rows)
    plan.has_attachments_after = len(snap.rows) - len(plan.removes) + len(plan.adds) > 0
    if plan.has_attachments_before != plan.has_attachments_after:
        plan.lines.append(
            f"HasAttachments {str(plan.has_attachments_before).lower()} -> "
            f"{str(plan.has_attachments_after).lower()}"
        )

    # --- body, native type, preview ----------------------------------------------------------
    stored = (snap.native_body_type, snap.body)
    target = (parsed.native_body_type, parsed.native_body)
    if stored == target:
        if snap.preview != parsed.body_preview:
            plan.preview = parsed.body_preview
            plan.lines.append(
                f"preview {_clean(snap.preview, 30)!r} -> {_clean(parsed.body_preview, 30)!r}"
            )
    elif stored == (old.reading.native_body_type, old.reading.body):
        plan.body = (parsed.native_body_type, parsed.native_body, parsed.body_preview)
        plan.lines.append(
            f"body {'html' if stored[0] == 2 else 'text'} {len(stored[1])} chars -> "
            f"{'html' if target[0] == 2 else 'text'} {len(target[1])} chars"
        )
    else:
        plan.body_foreign = True
        plan.lines.append("= body is neither the old nor the new reading (edited?); left alone")

    # --- subject and names: only U+FFFD repairs ----------------------------------------------
    if (
        _REPLACEMENT in snap.subject
        and _REPLACEMENT not in parsed.subject
        and parsed.subject != snap.subject
    ):
        plan.subject = parsed.subject
        plan.lines.append(f"subject {_clean(snap.subject)!r} -> {_clean(parsed.subject)!r}")
    people = {
        RecipientType.ORIG: [parsed.sender] if parsed.sender else [],
        RecipientType.SENDER: [parsed.actual_sender] if parsed.actual_sender else [],
        RecipientType.TO: parsed.to,
        RecipientType.CC: parsed.cc,
        RecipientType.REPLY_TO: parsed.reply_to,
    }
    for row_id, kind, address, name in snap.garbled_names:
        for candidate in people.get(RecipientType(kind), []):
            if (
                candidate.address.casefold() == address.casefold()
                and candidate.name
                and _REPLACEMENT not in candidate.name
            ):
                plan.names.append((row_id, candidate.name))
                plan.lines.append(
                    f"name of {address}: {_clean(name, 30)!r} -> {_clean(candidate.name, 30)!r}"
                )
                break

    # --- the TNEF expansion record -----------------------------------------------------------
    if outcome.unwrapped and not snap.has_tnef_record:
        final = plan.body or (snap.native_body_type, snap.body)
        plan.tnef_record = _tnef_record_works(plan, snap, final[0], final[1])
        if plan.tnef_record:
            plan.lines.append("winmail.dat: expansion record added")
    return plan


def _tnef_slots(plan: Plan) -> list[ParsedAttachment] | None:
    """The attachment list the TNEF record is written against: the attachment of every ordinal the
    item will have (anything not in the message a placeholder nothing refers to) -- or ``None``
    when a file the record needs has no row (a client removed it)."""
    assert plan.parsed is not None and plan.outcome is not None
    placed = dict(plan.kept)
    placed.update(
        (id(want), number) for want, number in zip(plan.adds, plan.add_numbers, strict=True)
    )
    if any(id(f) not in placed for part in plan.outcome.parts for f in part.files):
        return None
    top = max(placed.values(), default=-1) + 1
    slots = [ParsedAttachment("", "", None, False, b"") for _ in range(top)]
    for want in plan.parsed.attachments:
        if id(want) in placed:
            slots[placed[id(want)]] = want
    return slots


def _tnef_record_works(plan: Plan, snap: ItemSnap, body_type: int, body: str) -> bool:
    """Whether the expansion record can be written for this item as it will be: tried on a
    throw-away copy of it, so a plan only promises what :func:`apply_plan` then does."""
    slots = _tnef_slots(plan)
    if slots is None or plan.outcome is None:
        return False
    trial = Item(mid=snap.mid, mime_blob=snap.raw, native_body_type=body_type, body=body)
    trial.attachments = [
        Attachment(
            attach_number=number,
            name=att.name,
            content_type=att.content_type,
            content=att.content,
        )
        for number, att in enumerate(slots)
    ]
    return mark_tnef_expansion(trial, plan.outcome, slots)


# --------------------------------------------------------------------------- #
# Applying one plan
# --------------------------------------------------------------------------- #


def apply_plan(session: Session, item: Item, plan: Plan) -> bool:
    """Write ``plan`` to ``item`` and give it a new change number; False (nothing written) when
    the item changed after it was read. Rows are only added, updated or (``removes``) deleted."""
    if item.change_number != plan.change_number:
        return False
    rows = {a.attach_number: a for a in item.attachments}
    for update in plan.updates:
        row = rows[update.attach_number]
        row.name = update.expected.name
        row.content_type = update.expected.content_type
        row.content_id = update.expected.content_id
        row.is_inline = update.expected.is_inline
    for want, number in zip(plan.adds, plan.add_numbers, strict=True):
        item.attachments.append(
            Attachment(
                attach_number=number,
                name=want.name,
                content_type=want.content_type,
                content_id=want.content_id,
                is_inline=want.is_inline,
                content=want.content,
                size=len(want.content),
            )
        )
    for number in plan.removes:
        item.attachments.remove(rows[number])
    for row_id, name in plan.names:
        recipient = session.get(Recipient, row_id)
        if recipient is not None:
            recipient.display_name = name
    columns: dict[str, object] = {}
    if plan.body is not None:
        columns["native_body_type"], columns["body"], columns["body_preview"] = plan.body
    if plan.preview is not None:
        columns["body_preview"] = plan.preview
    if plan.subject is not None:
        columns["subject"] = plan.subject
    if columns:
        update_item(session, item, **columns)
    else:
        touch_item(session, item)
    if plan.tnef_record and plan.outcome is not None:
        # (after the body: a record that adopts the TNEF body expands against the body as it is now)
        slots = _tnef_slots(plan)
        if slots is not None:
            mark_tnef_expansion(item, plan.outcome, slots)
    return True


# --------------------------------------------------------------------------- #
# Running over a mailbox
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Options:
    apply: bool = False
    prune_stale: bool = False
    folders: Sequence[int] | None = None  # folder row ids; None = every folder
    since: datetime | None = None
    before: datetime | None = None
    limit: int = DEFAULT_LIMIT  # changed messages per run; 0 = no limit
    batch_size: int = DEFAULT_BATCH_SIZE
    batch_bytes: int = BATCH_BYTES


@dataclass(slots=True)
class Totals:
    scanned: int = 0
    unchanged: int = 0
    changed: int = 0
    stopped_at_limit: bool = False
    skipped: Counter[str] = field(default_factory=Counter)
    errors: int = 0
    raced: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    stale_kept: int = 0
    unknown_kept: int = 0
    withheld: int = 0
    bodies: int = 0
    previews: int = 0
    subjects: int = 0
    names: int = 0
    tnef_records: int = 0
    gained_attachments: int = 0
    lost_attachments: int = 0


def _candidates(
    session: Session, mailbox_id: int, options: Options, totals: Totals
) -> list[Candidate]:
    """The messages in scope that are worth reading (metadata only -- no MIME is loaded here)."""
    stmt = (
        select(
            Item.id,
            Item.mid,
            Item.size,
            Item.message_class,
            Item.is_associated,
            Folder.special_role,
        )
        .join(Folder, Item.folder_id == Folder.id)
        .where(Item.mailbox_id == mailbox_id)
        .order_by(Item.id)
    )
    if options.folders is not None:
        stmt = stmt.where(Item.folder_id.in_(list(options.folders)))
    if options.since is not None:
        stmt = stmt.where(Item.date_received >= options.since)
    if options.before is not None:
        stmt = stmt.where(Item.date_received < options.before)
    found: list[Candidate] = []
    for item_id, mid, size, message_class, associated, role in session.execute(stmt):
        if role in _AUTHORED:
            totals.skipped[f"authored here ({role})"] += 1
        elif associated:
            totals.skipped["associated (hidden) item"] += 1
        elif message_class != "IPM.Note":
            totals.skipped["not a plain mail note (meeting message, report, calendar, ...)"] += 1
        else:
            found.append(Candidate(item_id, mid, size or 0))
    return found


def _batches(candidates: list[Candidate], options: Options) -> Iterator[list[Candidate]]:
    batch: list[Candidate] = []
    weight = 0
    for candidate in candidates:
        if batch and (
            len(batch) >= options.batch_size or weight + candidate.size > options.batch_bytes
        ):
            yield batch
            batch, weight = [], 0
        batch.append(candidate)
        weight += candidate.size
    if batch:
        yield batch


def _read_batch(
    factory: sessionmaker[Session], batch: list[Candidate], totals: Totals
) -> list[ItemSnap]:
    snaps: list[ItemSnap] = []
    with session_scope(factory) as session:
        wanted = [c.item_id for c in batch]
        for item in session.scalars(select(Item).where(Item.id.in_(wanted)).order_by(Item.id)):
            folder = session.get(Folder, item.folder_id)
            snap = snapshot(item, folder) if folder is not None else None
            if snap is None:
                totals.skipped["no stored MIME"] += 1
            else:
                snaps.append(snap)
    return snaps


def _write_batch(
    factory: sessionmaker[Session], plans: list[Plan], totals: Totals, report: Callable[[str], None]
) -> None:
    with session_scope(factory) as session:
        for plan in plans:
            item = session.get(Item, plan.item_id)
            try:
                with session.begin_nested():
                    written = item is not None and apply_plan(session, item, plan)
            except Exception as exc:  # one message's failure rolls back that message only
                totals.errors += 1
                report(
                    f"  mid {plan.mid}: NOT written ({type(exc).__name__}: {_clean(str(exc), 80)})"
                )
                continue
            if not written:
                totals.raced += 1
                report(f"  mid {plan.mid}: changed since it was read; skipped (run again)")


def reparse_mailbox(
    factory: sessionmaker[Session],
    mailbox_id: int,
    options: Options,
    report: Callable[[str], None] = print,
) -> Totals:
    """Reconcile the mailbox's received mail with a fresh reading of its stored MIME."""
    totals = Totals()
    with session_scope(factory) as session:
        candidates = _candidates(session, mailbox_id, options, totals)
    for batch in _batches(candidates, options):
        snaps = _read_batch(factory, batch, totals)
        plans: list[Plan] = []
        for snap in snaps:  # no transaction is open while the messages are parsed
            if options.limit and totals.changed >= options.limit:
                totals.stopped_at_limit = True
                break
            totals.scanned += 1
            try:
                plan = plan_message(snap, prune_stale=options.prune_stale)
            except Exception as exc:  # a bug in one message's plan must not end the run
                totals.errors += 1
                report(f"mid {snap.mid}: NOT read ({type(exc).__name__}: {_clean(str(exc), 80)})")
                continue
            if plan.skip is not None:
                totals.skipped[plan.skip] += 1
                continue
            _tally(plan, totals)
            if not plan.changed:
                totals.unchanged += 1
                continue
            totals.changed += 1
            plans.append(plan)
            report(f"mid {plan.mid}  [{_clean(plan.label, 30)}]  {_clean(snap.subject, 50)!r}")
            for line in plan.lines:
                report(f"    {line}")
        if options.apply and plans:
            _write_batch(factory, plans, totals, report)
        if totals.stopped_at_limit:
            break
    return totals


def _tally(plan: Plan, totals: Totals) -> None:
    if plan.changed:
        totals.added += len(plan.adds)
        totals.updated += len(plan.updates)
        totals.removed += len(plan.removes)
        totals.bodies += plan.body is not None
        totals.previews += plan.preview is not None
        totals.subjects += plan.subject is not None
        totals.names += len(plan.names)
        totals.tnef_records += plan.tnef_record
        if not plan.has_attachments_before and plan.has_attachments_after:
            totals.gained_attachments += 1
        if plan.has_attachments_before and not plan.has_attachments_after:
            totals.lost_attachments += 1
    totals.stale_kept += len(plan.stale_kept)
    totals.unknown_kept += len(plan.unknown_kept)
    totals.withheld += len(plan.withheld)


def summary_lines(totals: Totals, options: Options) -> list[str]:
    """The totals, worded for a dry run or an applied run."""
    verb = "" if options.apply else "would be "
    lines = [
        f"{totals.scanned} message(s) read, {totals.changed} {verb}changed, "
        f"{totals.unchanged} already right"
    ]
    if totals.changed:
        parts = [
            (totals.added, "attachment row(s) added"),
            (totals.updated, "attachment row(s) renamed/re-flagged"),
            (totals.removed, "stale attachment row(s) removed"),
            (totals.gained_attachments, "message(s) gain their first attachment"),
            (totals.lost_attachments, "message(s) lose their last attachment"),
            (totals.bodies, "body/preview rewritten"),
            (totals.previews, "preview only"),
            (totals.subjects, "subject(s) repaired"),
            (totals.names, "display name(s) repaired"),
            (totals.tnef_records, "winmail.dat record(s) added"),
        ]
        shown = "; ".join(f"{n} {what}" for n, what in parts if n)
        lines.append(f"  {shown}" if options.apply else f"  (dry run, not written) {shown}")
    if totals.stale_kept:
        lines.append(
            f"  {totals.stale_kept} attachment row(s) only the old parser made were left in place "
            "(--prune-stale removes them)"
        )
    if totals.unknown_kept:
        lines.append(
            f"  {totals.unknown_kept} attachment row(s) not in the message were left alone"
        )
    if totals.withheld:
        lines.append(f"  {totals.withheld} attachment(s) a client had removed were not put back")
    for reason, count in sorted(totals.skipped.items()):
        lines.append(f"  skipped {count}: {reason}")
    if totals.raced:
        lines.append(f"  {totals.raced} message(s) changed while the run was going; run again")
    if totals.errors:
        lines.append(f"  {totals.errors} message(s) could not be written")
    if totals.stopped_at_limit:
        lines.append(
            f"  stopped at the limit of {options.limit} changed message(s); run again for the rest"
        )
    return lines
