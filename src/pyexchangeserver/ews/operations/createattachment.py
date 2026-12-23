"""CreateAttachment ([MS-OXWSATT] §3.1.4.1) — attach files to an existing item.

Each ``t:FileAttachment`` under m:Attachments (Name / ContentType / ContentId /
ContentLocation / IsInline / base64 Content) becomes an Attachment row on the m:ParentItemId
item via :func:`pyexchangeserver.store.service.add_attachment`, which
allocates the next never-reused ordinal and bumps the parent's change number.
A draft ([MS-OXWSCORE]: a message still being composed) has its MIME recomposed from its rows
(:func:`pyexchangeserver.compose.refresh_mime`), so the attachment is in the message a client
reads back with IncludeMimeContent and in the mail SendItem sends.
The response returns the new ``t:AttachmentId`` carrying the parent's identity
in its RootItemId/RootItemChangeKey attributes — the ChangeKey a client must
use for subsequent UpdateItem/SendItem calls on the parent.

The three phases of an edit of a draft (:mod:`.draftplan`). The
recomposition reads and encodes every file of the draft, and it ran inside the request's write
transaction once for each file the request added, so every other writer waited for it (0.6 s at
10 MiB of files on a quiet box, 2.5 to 2.8 s in a test pass). A request that
adds files to a draft is now prepared before the transaction opens, by the transport (the
:class:`~.base.Preparer` registered with the handler):

* READ (:func:`_read_step`, a read-only session, short): the parent, whether it is a draft whose
  MIME is rewritten from its rows, the files of the request as the client wrote them, and what the
  message will weigh with them (the columns' lengths and the header block of the stored MIME).
* LOAD (:func:`_load_step`): the request takes its large-message slot, waiting for it if it must,
  with no transaction open, and only then reads the draft as plain data.
* COMPUTE (:func:`_compute_step`, no session): every ``t:Content`` is decoded, and the draft's new
  MIME is composed ONCE, from the draft's files and all those the request adds.
* COMMIT (:func:`handle_create_attachment`, the write transaction): the parent is found again. A
  draft that still has the change number and the owner address the plan was made for takes the
  planned MIME, with the rows and the change numbers each file takes, in one write of the item
  (:class:`~pyexchangeserver.compose.PlannedEdit`). One that changed since is composed again from
  its rows, as every request did, and the log says so. A parent that is gone fails every entry with
  ErrorItemNotFound, as ever. The answers are the code before's, in the order the files were named:
  the AttachmentIds, the ChangeKey each file left, the response codes.

A handler called without a prepared result (a test; a parent that is no such draft) does all three
inline, in the caller's transaction: there is one code path.

Batch semantics apply per attachment: an unresolvable parent fails every
entry with ErrorItemNotFound, while an undecodable t:Content or an unsupported
child (t:ItemAttachment — embedded messages are a later milestone, matching
the store's by-value-only AttachMethod) fails alone with ErrorInvalidArgument.

The contact-photo write-back bridge: a ``t:FileAttachment``
carrying ``<t:IsContactPhoto>true</t:IsContactPhoto>`` on an ``IPM.Contact``
parent is routed BEFORE the normal path into the same EAS
``eas:Contacts:Picture`` property-bag row the read bridge
(:mod:`..serializers`) and EAS Sync (:mod:`pyexchangeserver.eas.dataclasses.contacts`)
both read — one canonical home for the bytes, two protocol projections. It
never creates a real :class:`~pyexchangeserver.store.models.Attachment` row;
the response carries the same reserved high sentinel AttachmentId
(:data:`..attachments.PHOTO_ATTACH_NUMBER`) the read bridge serves. The normal
file path (no IsContactPhoto child, or a non-Contact parent) is untouched.
"""

from __future__ import annotations

import base64
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from xml.etree.ElementTree import Element

from sqlalchemy.orm import Session, sessionmaker

from ...compose import PlannedEdit, attach_to_draft
from ...eas.dataclasses.contacts import (
    EWS_PHOTO_MAX_BASE64,
    normalize_picture_base64,
    valid_picture_base64,
)
from ...outgoing import DraftAttachment, DraftSnapshot
from ...smtp.submission import large_message_slot
from ...store import Attachment, Item, ItemProperty, touch_item
from ...store.blobstore import Blob, as_stored
from ...store.constants import PT_UNICODE
from ..attachments import PHOTO_ATTACH_NUMBER, encode_attachment_id
from ..folders import encode_change_key
from ..items import encode_item_id, item_for_item_id
from ..serializers import CONTACT_PICTURE_KEY
from ..soap import first_child, local_name, operation_response, response_message
from . import draftplan
from .base import EwsContext, EwsReadContext, Preparer, operation


def _parent_id(request: Element) -> str | None:
    """m:ParentItemId's ``Id`` attribute (None: the request names no parent)."""
    node = first_child(request, "ParentItemId")
    return None if node is None else node.get("Id", "")


def _parent_item(ctx: EwsContext) -> Item | None:
    """Resolve m:ParentItemId's ``Id`` attribute, or None."""
    value = _parent_id(ctx.request)
    if value is None:
        return None
    return item_for_item_id(ctx.session, ctx.mailbox, value)


def _child_text(element: Element, local: str) -> str:
    node = first_child(element, local)
    return (node.text or "").strip() if node is not None else ""


def _content_text(element: Element) -> str:
    """The text of t:Content as the client wrote it (absent means empty)."""
    node = first_child(element, "Content")
    return (node.text or "") if node is not None else ""


def _decoded(text: str) -> bytes | None:
    """The bytes of a t:Content's text; None means bad base64."""
    try:
        return base64.b64decode(text)
    except ValueError:
        return None


def _decoded_content(element: Element) -> bytes | None:
    """t:Content's decoded bytes (absent means empty); None means bad base64."""
    return _decoded(_content_text(element))


# AttachmentInfoResponseMessageType REQUIRES <m:Attachments> even on error (no minOccurs=0 in
# MS-OXWSATT), so every CreateAttachment error message carries the empty element — exactly as
# GetAttachment already does (#24, R1339) — or Microsoft's XSD validation rejects the response.
_ERROR_ATTACHMENTS = "<m:Attachments/>"


def _error(code: str) -> str:
    return response_message("CreateAttachment", "Error", code, _ERROR_ATTACHMENTS)


#: The children of ``t:ItemAttachmentType`` that name the attached item (its xs:choice,
#: [MS-OXWSATT] 2.2.4.6); every other child is an attribute of the attachment itself.
_ITEM_CHOICES = frozenset(
    {
        "Item",
        "Message",
        "CalendarItem",
        "Contact",
        "MeetingMessage",
        "MeetingRequest",
        "MeetingResponse",
        "MeetingCancellation",
        "Task",
        "PostItem",
        "RoleMember",
        "Network",
        "Person",
    }
)

#: The meeting messages an item attachment cannot hold ([MS-OXWSATT] R318001).
_MEETING_MESSAGES = frozenset(
    {"MeetingMessage", "MeetingRequest", "MeetingResponse", "MeetingCancellation"}
)


def _item_attachment_error(element: Element) -> str:
    """The response code for a ``t:ItemAttachment`` (embedded items are not stored, so every one
    fails, but each for its reason).

    [MS-OXWSATT] 3.1.4.1: with none of the ItemAttachmentType's item children the server MUST
    return ErrorMissingItemForCreateItemAttachment (R78002); a meeting message as the child
    (MeetingMessage, MeetingRequest, MeetingResponse, MeetingCancellation) is
    ErrorInvalidItemForOperationCreateItemAttachment (R318001). A well-formed other item stays
    unsupported (ErrorInvalidArgument).
    """
    children = [
        local_name(child.tag) for child in element if local_name(child.tag) in _ITEM_CHOICES
    ]
    if not children:
        return _error("ErrorMissingItemForCreateItemAttachment")
    if any(name in _MEETING_MESSAGES for name in children):
        return _error("ErrorInvalidItemForOperationCreateItemAttachment")
    return _error("ErrorInvalidArgument")


def _store_contact_photo(ctx: EwsContext, parent: Item, element: Element) -> str:
    """Route an IsContactPhoto FileAttachment into the Picture bag; return its
    m:CreateAttachmentResponseMessage.

    Takes the raw ``t:Content`` base64 TEXT (normalized, not decoded bytes) —
    the bag stores base64, exactly what a synthetic read serves back
    unchanged. ``t:Content`` is ``xs:base64Binary``, whose lexical space
    permits ASCII whitespace between quartets (MIME's 76-column line-wrapping
    is a common, fully conformant instance), so the text is normalized with
    :func:`~pyexchangeserver.eas.dataclasses.contacts.normalize_picture_base64`
    before either check below AND before storing — storing the normalized
    form is load-bearing: it is what guarantees every later reader decodes
    successfully and that a re-emitted ``t:Content`` is whitespace-free.

    The ceiling is 1 MiB of base64 text
    (:data:`pyexchangeserver.eas.dataclasses.contacts.EWS_PHOTO_MAX_BASE64`), measured
    on the NORMALIZED form so a client's line-wrapped payload is not penalized for line
    breaks that carry no photo bytes. It is deliberately NOT EAS's 48 KB ([MS-ASCNTC]
    R384): macOS Contacts sets photos far larger, and refusing them left the Mac with an
    error on every photo edit. The EAS serializer sends an empty Picture for such a photo
    (:meth:`~pyexchangeserver.eas.dataclasses.contacts.ContactsClass.serialize`) and the
    EAS write guard still bounds what a device may send. An oversized OR non-base64
    payload is rejected and the bag left untouched; both surfaces share
    :func:`normalize_picture_base64`/
    :func:`~pyexchangeserver.eas.dataclasses.contacts.valid_picture_base64`, so they agree
    on what a well-formed photo is. The base64 check also protects the read
    bridge: it stores whatever text it's given verbatim, and a value that
    doesn't decode would otherwise make every later GetItem/FindItem touching
    this contact raise (:func:`..serializers._contact_photo_file_attachment`
    now degrades a bad *stored* bag to "no photo" as a second line of
    defense, but a bad value should never be accepted here in the first
    place).
    """
    normalized = normalize_picture_base64(_child_text(element, "Content"))
    if len(normalized) > EWS_PHOTO_MAX_BASE64 or not valid_picture_base64(normalized):
        return _error("ErrorInvalidArgument")
    existing = next((p for p in parent.properties if p.prop_key == CONTACT_PICTURE_KEY), None)
    if existing is not None:
        existing.value_text = normalized
    else:
        parent.properties.append(
            ItemProperty(prop_key=CONTACT_PICTURE_KEY, prop_type=PT_UNICODE, value_text=normalized)
        )
    touch_item(ctx.session, parent)
    encoded_id = encode_attachment_id(ctx.mailbox.id, parent.mid, PHOTO_ATTACH_NUMBER)
    inner = (
        "<m:Attachments><t:FileAttachment>"
        f'<t:AttachmentId Id="{encoded_id}" '
        f'RootItemId="{encode_item_id(ctx.mailbox.id, parent.mid)}" '
        f'RootItemChangeKey="{encode_change_key(parent.change_number)}"/>'
        "</t:FileAttachment></m:Attachments>"
    )
    return response_message("CreateAttachment", "Success", "NoError", inner)


@dataclass(frozen=True, slots=True)
class _File:
    """A ``t:FileAttachment`` of the request as the client wrote it: where it stands among the
    children of m:Attachments (``index``), the columns its row gets, and the text of its
    ``t:Content``, which is the request's own string (it is decoded in the compute step, once)."""

    index: int
    name: str
    content_type: str
    content_id: str | None
    content_location: str | None
    is_inline: bool
    encoded: str

    @classmethod
    def of(cls, index: int, element: Element) -> _File:
        return cls(
            index=index,
            name=_child_text(element, "Name"),
            content_type=_child_text(element, "ContentType") or "application/octet-stream",
            content_id=_child_text(element, "ContentId") or None,
            content_location=_child_text(element, "ContentLocation") or None,
            is_inline=_child_text(element, "IsInline") == "true",
            encoded=_content_text(element),
        )

    def row(self, data: bytes | Blob) -> Attachment:
        """The row this file becomes, holding ``data`` (its decoded content, or the blob the compute
        step hashed it to)."""
        return Attachment(
            name=self.name,
            content_type=self.content_type,
            content_id=self.content_id,
            content_location=self.content_location,
            is_inline=self.is_inline,
            size=len(data),
            content=data,
        )


def _files_of(request: Element) -> tuple[_File, ...]:
    """The ``t:FileAttachment`` children of m:Attachments, in order."""
    node = first_child(request, "Attachments")
    return tuple(
        _File.of(index, child)
        for index, child in enumerate(node if node is not None else ())
        if local_name(child.tag) == "FileAttachment"
    )


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found for a request that adds files to a draft: the draft (``item_id``),
    about what its message will weigh with the files (``size``: what its large-message slot is sized
    by), and the files of the request. The load step adds ``snapshot``, the draft read as plain data
    (None: it has gone since)."""

    item_id: int
    size: int
    files: tuple[_File, ...]
    snapshot: DraftSnapshot | None = None


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`: the content of each file that decodes, by its
    place in the request (``None`` for one that does not: bad base64), and the draft's new MIME
    (``plan``; None when it has gone, or the plan could not be made). The decoded files are the
    request's own bytes, handed to the rows; the commit does not decode them again."""

    contents: dict[int, bytes | None]
    plan: draftplan.DraftPlan | None
    #: Each decoded file hashed in the compute step, by its place in the request, so that the row
    #: that holds it hashes nothing under the lock.
    blobs: dict[int, Blob] = field(default_factory=dict)


def _read_step(rc: EwsReadContext) -> _Facts | None:
    """The transport's READ: the facts of a CreateAttachment that adds files to a draft whose MIME
    is rewritten from its rows. Reads only (the parent, the columns' lengths, the header block of
    the stored MIME), so ``rc.session`` may be read-only.

    Anything else is answered by the handler alone (None): a request with no parent, one whose
    parent is not found or is no such draft (a received message, a contact, a signed draft: nothing
    is composed), one with no file in it. The handler gives the same answers it always did."""
    value = _parent_id(rc.request)
    parent = item_for_item_id(rc.session, rc.mailbox, value) if value is not None else None
    if parent is None or not draftplan.plannable(parent):
        return None
    files = _files_of(rc.request)
    if not files:
        return None
    # (the content, decoded: three quarters of its text, give or take the white space in it)
    added = sum(len(f.encoded) * 3 // 4 for f in files)
    return _Facts(parent.id, draftplan.weigh(rc.session, parent, extra_files=added), files)


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-message slot is taken by: about what the draft's message will
    weigh with the files (the read step's). What the transport waits for the slot by, on the event
    loop, before the load step (``weigh``)."""
    return facts.size


def _load_step(facts: _Facts, reader: sessionmaker[Session], held: ExitStack) -> _Facts:
    """LOAD: the request takes its large-message slot, then reads the draft. A message of 1 MiB or
    more has waited for a slot with no transaction open already (the transport, on the event loop:
    the read step's is closed, and the draft is read through a short read-only session of its own),
    and holds it, on ``held``, until the write transaction is over. A draft that has gone since the
    read step is left out: the commit answers ErrorItemNotFound for it."""
    held.enter_context(large_message_slot(_slot_size(facts), wait=True))
    return replace(facts, snapshot=draftplan.read_snapshot(reader, facts.item_id))


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE, with no session: every file's content decoded, and the draft composed once with
    all of those that decode added to it, numbered as the rows will be. The slot is held on
    ``held`` (:func:`_load_step`)."""
    contents = {f.index: _decoded(f.encoded) for f in facts.files}
    blobs = {index: Blob(data) for index, data in contents.items() if data is not None}
    snapshot = facts.snapshot
    if snapshot is None:
        return _Prepared(contents, None, blobs)
    ordinal = draftplan.next_ordinal(snapshot)
    added: list[DraftAttachment] = []
    for file in facts.files:
        data = contents[file.index]
        if data is None:
            continue
        added.append(
            DraftAttachment(
                ordinal,
                file.name,
                file.content_type,
                file.content_id,
                file.content_location,
                file.is_inline,
                len(data),
                data,
            )
        )
        ordinal += 1
    return _Prepared(contents, draftplan.plan_adding(snapshot, added), blobs)


def _planned_edit(ctx: EwsContext, parent: Item | None) -> PlannedEdit | None:
    """The edit that stores the planned MIME, if the plan stands for the parent as it is now
    (:func:`draftplan.stands`); None otherwise, and the files are added as ever, composing the draft
    again in this transaction."""
    prepared = ctx.prepared
    if parent is None or not isinstance(prepared, _Prepared) or prepared.plan is None:
        return None
    if not draftplan.stands(prepared.plan, parent, ctx.mailbox, "CreateAttachment"):
        return None
    return PlannedEdit(ctx.session, parent, as_stored(prepared.plan.mime, prepared.plan.cut))


def _create_one(
    ctx: EwsContext, parent: Item, element: Element, index: int, edit: PlannedEdit | None
) -> str:
    """Attach one t:FileAttachment; return its m:CreateAttachmentResponseMessage."""
    if _child_text(element, "IsContactPhoto") == "true" and parent.message_class == "IPM.Contact":
        return _store_contact_photo(ctx, parent, element)
    prepared = ctx.prepared
    if isinstance(prepared, _Prepared) and index in prepared.contents:
        data = prepared.contents[index]  # (decoded by the compute step)
    else:
        data = _decoded_content(element)
    if data is None:
        return _error("ErrorInvalidArgument")
    hashed = prepared.blobs.get(index) if isinstance(prepared, _Prepared) else None
    attachment = _File.of(index, element).row(
        hashed if hashed is not None and hashed.is_of(data) else data
    )
    if edit is not None:
        # The draft's MIME was composed beforehand, from all the files of the request: the row, the
        # two change numbers, and (once the last file is in) the item with that MIME.
        number = edit.attach(attachment)
    else:
        # A draft's MIME is its rows composed: the attachment must be in the message that is read
        # back (IncludeMimeContent) and sent, not only in the attachment list.
        attach_to_draft(ctx.session, ctx.mailbox, parent, attachment, touch="if_refreshed")
        number = attachment.attach_number
    encoded_id = encode_attachment_id(ctx.mailbox.id, parent.mid, number)
    inner = (
        "<m:Attachments><t:FileAttachment>"
        f'<t:AttachmentId Id="{encoded_id}" '
        f'RootItemId="{encode_item_id(ctx.mailbox.id, parent.mid)}" '
        f'RootItemChangeKey="{encode_change_key(parent.change_number)}"/>'
        "</t:FileAttachment></m:Attachments>"
    )
    return response_message("CreateAttachment", "Success", "NoError", inner)


@operation(
    "CreateAttachment",
    preparer=Preparer(read=_read_step, compute=_compute_step, load=_load_step, weigh=_slot_size),
)
def handle_create_attachment(ctx: EwsContext) -> str:
    parent = _parent_item(ctx)
    attachments_node = first_child(ctx.request, "Attachments")
    edit = _planned_edit(ctx, parent)
    messages: list[str] = []
    for index, child in enumerate(attachments_node if attachments_node is not None else ()):
        if parent is None:
            messages.append(_error("ErrorItemNotFound"))
        elif local_name(child.tag) == "ItemAttachment":
            messages.append(_item_attachment_error(child))
        elif local_name(child.tag) != "FileAttachment":
            messages.append(_error("ErrorInvalidArgument"))
        else:
            messages.append(_create_one(ctx, parent, child, index, edit))
    if edit is not None:
        edit.finish()
    return operation_response("CreateAttachment", messages)
