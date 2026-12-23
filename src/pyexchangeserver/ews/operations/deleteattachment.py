"""DeleteAttachment ([MS-OXWSATT] §3.1.4.2) — remove attachments by id.

Each resolved AttachmentId is removed via
:func:`pyexchangeserver.store.service.remove_attachment`, which bumps the
parent item's change number (its ordinal is never reused, so the deleted Id
can never resolve to a later attachment). A draft has its MIME recomposed from its
remaining rows (:func:`pyexchangeserver.compose.refresh_mime`), so the deleted attachment is
neither read back with IncludeMimeContent nor sent. The response's ``m:RootItemId``
carries the parent's ItemId and its new ChangeKey — the stamp a client needs
to keep operating on the parent without a refetch. Batch semantics apply: a
bad/foreign id in a batch fails alone (ErrorInvalidAttachmentId) while the
rest succeed.

The three phases of an edit of a draft (:mod:`.draftplan`). The
recomposition reads and encodes every file that is left, and it ran inside the request's write
transaction once for each id the request named, so every other writer waited for it. The drafts a
request takes files off are now prepared before the transaction opens, by the transport (the
:class:`~.base.Preparer` registered with the handler):

* READ (:func:`_read_step`, a read-only session, short): each id as the commit will resolve it, the
  drafts they belong to whose MIME is rewritten from its rows, which files of each go, and what each
  message weighs (the columns' lengths and the header block of the stored MIME). The first draft is
  always planned; the next ones only while they stay under
  :data:`~.draftplan.PLANNED_TOGETHER_BYTES` together.
* LOAD (:func:`_load_step`): the request takes its large-message slot, waiting for it if it must,
  with no transaction open, and only then reads each draft as plain data, without the files that go
  (a file of megabytes that is going is not read).
* COMPUTE (:func:`_compute_step`, no session): each draft's new MIME, composed ONCE from the files
  that are left, however many ids of it the request names.
* COMMIT (:func:`handle_delete_attachment`, the write transaction): the ids are resolved again, in
  order, each answered as it was. A draft that still has the change number and the owner address
  its plan was made for takes the planned MIME, with the rows and the change numbers each id
  takes, in one write of the item (:class:`~pyexchangeserver.compose.PlannedEdit`). One that
  changed since is composed again from its rows, as every request did, and the log says so.

A handler called without a prepared result (a test; a request that names no such draft) does all
three inline, in the caller's transaction: there is one code path.

The contact-photo write-back bridge: the reserved high
sentinel AttachmentId (:data:`..attachments.PHOTO_ATTACH_NUMBER`) names no
Attachment row, only a Contact's ``eas:Contacts:Picture`` property-bag row
(the same one the read bridge/EAS Sync read). A well-formed sentinel id whose
resolved Contact carries a populated bag is handled BEFORE the normal
``attachment_for_id`` resolution: the row is kept, empty, and the parent touched.
Any other id (bad, foreign, or a sentinel with no populated bag) falls
through unchanged to the existing path — MS-OXWSATT S01_TC13's bad-id error
shape stays untouched.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ...compose import PlannedEdit, detach_from_draft
from ...outgoing import DraftSnapshot
from ...smtp.submission import large_message_slot
from ...store import Item, touch_item
from ...store.blobstore import as_stored
from ..attachments import PHOTO_ATTACH_NUMBER, attachment_for_id, decode_attachment_id
from ..folders import encode_change_key
from ..items import encode_item_id
from ..serializers import CONTACT_PICTURE_KEY
from ..soap import operation_response, response_message
from . import draftplan
from .base import EwsContext, EwsReadContext, Preparer, operation, requested_attachment_ids


def _error_root_item_id(ctx: EwsContext, value: str) -> str:
    """The ``m:RootItemId`` an error DeleteAttachment must still emit.

    DeleteAttachmentResponseMessageType requires RootItemId (both attributes
    ``use="required"``) even on error (#24). The AttachmentId embeds the parent
    ``mid``, so a deleted attachment still resolves the item it hung on — that
    item usually still exists (only the attachment was removed), giving a real
    ChangeKey.

    Only the acting mailbox is looked up. An id minted for another mailbox answers exactly as one
    for a missing item does (the ``CK0`` placeholder, the id echoed), so the ChangeKey cannot be
    used to learn whether an item exists in someone else's mailbox, or how often it changes.
    """
    decoded = decode_attachment_id(value)
    if decoded is None:
        return '<m:RootItemId RootItemId="" RootItemChangeKey=""/>'
    mailbox_id, mid, _ = decoded
    item = None
    if mailbox_id == ctx.mailbox.id:
        item = ctx.session.scalar(
            select(Item).where(Item.mailbox_id == ctx.mailbox.id, Item.mid == mid)
        )
    change_key = encode_change_key(item.change_number) if item is not None else "CK0"
    return (
        f'<m:RootItemId RootItemId="{encode_item_id(mailbox_id, mid)}" '
        f'RootItemChangeKey="{change_key}"/>'
    )


def _delete_contact_photo(ctx: EwsContext, value: str) -> str | None:
    """Clear the resolved Contact's Picture bag for a well-formed sentinel id (an empty value, as
    when a phone clears its photo, so that the next Sync tells every phone there is none);
    return its Success m:DeleteAttachmentResponseMessage, or None to fall
    through to the ordinary ``attachment_for_id`` resolution (bad/foreign ids,
    non-sentinel ids, and a sentinel whose contact has no populated bag all
    fall through unchanged — the S01_TC13 guard)."""
    decoded = decode_attachment_id(value)
    if decoded is None or decoded[2] != PHOTO_ATTACH_NUMBER or decoded[0] != ctx.mailbox.id:
        return None
    _, mid, _ = decoded
    item = ctx.session.scalar(
        select(Item).where(Item.mailbox_id == ctx.mailbox.id, Item.mid == mid)
    )
    if item is None:
        return None
    row = next((p for p in item.properties if p.prop_key == CONTACT_PICTURE_KEY), None)
    if row is None or not row.value_text:
        return None
    row.value_text = ""
    touch_item(ctx.session, item)
    inner = (
        f'<m:RootItemId RootItemId="{encode_item_id(ctx.mailbox.id, item.mid)}" '
        f'RootItemChangeKey="{encode_change_key(item.change_number)}"/>'
    )
    return response_message("DeleteAttachment", "Success", "NoError", inner)


@dataclass(frozen=True, slots=True)
class _Removal:
    """The files a request takes off one draft: the draft (``item_id``), about what its message
    weighs (``size``: what the request's large-message slot is sized by, with the others'), and the
    ordinals of the files that go, once each, in the order the ids name them. The load step adds
    ``snapshot``, the draft read as plain data without those files (None: it has gone since)."""

    item_id: int
    size: int
    numbers: tuple[int, ...]
    snapshot: DraftSnapshot | None = None


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found for a request that takes files off drafts whose MIME is rewritten
    from its rows: one :class:`_Removal` per draft, in the order the ids first name it."""

    removals: tuple[_Removal, ...]


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`: each draft's new MIME, by its item id (a
    draft that has gone, or whose plan could not be made, has none)."""

    plans: dict[int, draftplan.DraftPlan]


def _read_step(rc: EwsReadContext) -> _Facts | None:
    """The transport's READ: the drafts the ids of a DeleteAttachment take files off, and which.
    Reads only (the rows, the columns' lengths, the header block of the stored MIME), so
    ``rc.session`` may be read-only.

    Each id is resolved as the commit will (:func:`~..attachments.attachment_for_id`); one that
    names no file here (bad, foreign, a contact's photo, a file already named) is the commit's to
    answer. A draft whose MIME is not rewritten from its rows (a received message, a contact, a
    signed draft) is not planned: nothing is composed for it. The first draft is always planned,
    however large; a later one only while the drafts together stay under
    :data:`~.draftplan.PLANNED_TOGETHER_BYTES`, the others being composed one at a time inside the
    transaction, as they always were. None when there is nothing to plan."""
    weights: dict[int, int] = {}
    numbers: dict[int, list[int]] = {}
    left_out: set[int] = set()
    together = 0
    for value in requested_attachment_ids(rc.request):
        attachment = attachment_for_id(rc.session, rc.mailbox, value)
        if attachment is None:
            continue
        item = attachment.item
        if item.id in left_out:
            continue
        if item.id not in numbers:
            weight = draftplan.weigh(rc.session, item) if draftplan.plannable(item) else None
            if weight is None or (numbers and together + weight > draftplan.PLANNED_TOGETHER_BYTES):
                left_out.add(item.id)
                continue
            together += weight
            weights[item.id] = weight
            numbers[item.id] = []
        if attachment.attach_number not in numbers[item.id]:
            numbers[item.id].append(attachment.attach_number)
    if not numbers:
        return None
    return _Facts(tuple(_Removal(i, weights[i], tuple(n)) for i, n in numbers.items()))


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-message slot is taken by: all the drafts together (they are
    planned, and held, together), as the read step weighed them. What the transport waits for the
    slot by, on the event loop, before the load step (``weigh``)."""
    return sum(r.size for r in facts.removals)


def _load_step(facts: _Facts, reader: sessionmaker[Session], held: ExitStack) -> _Facts:
    """LOAD: the request takes its large-message slot (for all the drafts together: they are
    planned, and held, together), then reads each draft as it will be, without the files that go
    (a file of megabytes that is going is not read). A message of 1 MiB or more has waited for a
    slot with no transaction open already (the transport, on the event loop), and holds it, on
    ``held``, until the write transaction is over. A draft that has gone since the read step is
    left without a snapshot: the commit finds no file of it."""
    held.enter_context(large_message_slot(_slot_size(facts), wait=True))
    return _Facts(
        tuple(
            replace(r, snapshot=draftplan.read_snapshot(reader, r.item_id, without=r.numbers))
            for r in facts.removals
        )
    )


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE, with no session: each draft composed once, from the files that are left. The slot is
    held on ``held`` (:func:`_load_step`)."""
    plans: dict[int, draftplan.DraftPlan] = {}
    for removal in facts.removals:
        if removal.snapshot is None:
            continue
        plan = draftplan.plan_removing(removal.snapshot, removal.numbers)
        if plan is not None:
            plans[removal.item_id] = plan
    return _Prepared(plans)


def _planned_edit(
    ctx: EwsContext, parent: Item, edits: dict[int, PlannedEdit | None]
) -> PlannedEdit | None:
    """The edit that stores ``parent``'s planned MIME, if there is a plan for it and it stands for
    the draft as it is now (:func:`draftplan.stands`); None otherwise, and the file is taken off as
    ever, composing the draft again in this transaction. Decided when the draft is first met by the
    request, while it still has the change number it was read with, and kept for its other ids."""
    if parent.id in edits:
        return edits[parent.id]
    prepared = ctx.prepared
    plan = prepared.plans.get(parent.id) if isinstance(prepared, _Prepared) else None
    edit = None
    if plan is not None and draftplan.stands(plan, parent, ctx.mailbox, "DeleteAttachment"):
        edit = PlannedEdit(ctx.session, parent, as_stored(plan.mime, plan.cut))
    edits[parent.id] = edit
    return edit


@operation(
    "DeleteAttachment",
    preparer=Preparer(read=_read_step, compute=_compute_step, load=_load_step, weigh=_slot_size),
)
def handle_delete_attachment(ctx: EwsContext) -> str:
    messages: list[str] = []
    edits: dict[int, PlannedEdit | None] = {}  # by the id of the draft
    for value in requested_attachment_ids(ctx.request):
        photo_message = _delete_contact_photo(ctx, value)
        if photo_message is not None:
            messages.append(photo_message)
            continue
        attachment = attachment_for_id(ctx.session, ctx.mailbox, value)
        if attachment is None:
            messages.append(
                response_message(
                    "DeleteAttachment",
                    "Error",
                    "ErrorInvalidAttachmentId",
                    _error_root_item_id(ctx, value),
                )
            )
            continue
        parent = attachment.item
        edit = _planned_edit(ctx, parent, edits)
        if edit is not None:
            # The draft's MIME was composed beforehand, from the files that are left once every id
            # of the request is through: the row and the two change numbers now, the item with
            # that MIME once the last of its ids is in.
            edit.detach(attachment)
        else:
            # A draft's MIME is its rows composed: a deleted attachment must not stay in the
            # message that is read back (IncludeMimeContent) and sent.
            parent = detach_from_draft(ctx.session, ctx.mailbox, attachment, touch="if_refreshed")
        inner = (
            f'<m:RootItemId RootItemId="{encode_item_id(ctx.mailbox.id, parent.mid)}" '
            f'RootItemChangeKey="{encode_change_key(parent.change_number)}"/>'
        )
        messages.append(response_message("DeleteAttachment", "Success", "NoError", inner))
    for edit in edits.values():
        if edit is not None:
            edit.finish()
    return operation_response("DeleteAttachment", messages)
