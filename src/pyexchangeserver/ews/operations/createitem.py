"""CreateItem ([MS-OXWSCORE] §3.1.4.2) — save and/or send new items.

A t:Message arrives either as ready-made MIME (t:MimeContent, the path macOS
uses) or as structured fields, from which a minimal RFC 5322 message is
composed. MessageDisposition picks the action: SaveOnly stores the item in
m:SavedItemFolderId (default Drafts) via the delivery pipeline; SendOnly
queues it for relay with no local copy; SendAndSaveCopy queues it and stores a
copy in m:SavedItemFolderId (default Sent Items), returning the saved copy's
ItemId. The saved copy is delivered here (not via ``submit(save_to_sent=)``)
so its ItemId can be returned.

A bare t:Item is the base ItemType: it is saved as an IPM.Note and answers as a t:Message
([MS-OXWSCORE] R102000000), going down the same path as a t:Message -- except the generic note
macOS Notes sends (ItemClass IPM.StickyNote), which is a PIM item below. Before either path an
ItemClass that contradicts the element carrying it is ErrorObjectTypeChanged, and an element the
spec calls read-only on a create (:data:`..fielduris.CREATE_READ_ONLY`) is ErrorInvalidPropertySet.

A response object (t:AcceptItem ...) without a MessageDisposition is
ErrorMessageDispositionRequired.

A t:Contact / t:Task / t:CalendarItem — or a generic t:Item note (ItemClass
IPM.StickyNote, the shape macOS Notes sends) — is parsed through the shared
write tables (:func:`..fieldmaps.parse_pim_item`) into the stored EAS property
bag and saved to m:SavedItemFolderId, defaulting to the class's well-known
folder (Contacts / Tasks / Calendar / Notes); MessageDisposition does not
apply and is ignored. A t:CalendarItem carrying attendee lists becomes the owner's meeting
([MS-OXWSMTGS] §3.1.4.7): the server fills the organizer/UID/MeetingStatus
(:func:`..meetings.mark_meeting`) and, when the SendMeetingInvitations attribute asks for a send,
queues the iMIP REQUEST through the protocol-shared :mod:`pyexchangeserver.meetings` helpers
(the same fan-out the EAS Sync Add uses). With SendToNone (or absent) it is still a meeting --
IsMeeting true, MeetingRequestWasSent false -- saved and not sent yet, and a later UpdateItem
with a send value invites the attendees. A
window that ends before it starts is ErrorCalendarEndDateIsEarlierThanStartDate and one over
five years ErrorCalendarDurationIsTooLong ([MS-OXWSMTGS] "Messages"). A t:Contact saved into a
folder that is not a Contacts folder is ErrorCannotCreateContactInNonContactFolder ([MS-OXWSCONT]).

The meeting response objects ride CreateItem too ([MS-OXWSMTGS] §2.2.4):
t:AcceptItem / t:TentativelyAcceptItem / t:DeclineItem reference a stored
meeting request by t:ReferenceItemId, queue the iMIP REPLY to the organizer,
and (for accept/tentative) materialise the Calendar appointment, whose
ItemId is returned. The reference may also name ONE occurrence of a recurring
meeting -- the occurrence ItemId a GetItem / ModifiedOccurrences carries, which is how
a client answers "this event only" -- or a request message for one occurrence: the answer
is then recorded on that occurrence alone and the REPLY carries its RECURRENCE-ID
(:func:`pyexchangeserver.meetings.answer_occurrence`). Any of the three may also carry
t:ProposedStart/t:ProposedEnd — Outlook's real new-time-proposal flow — which threads an iMIP
COUNTER to the organizer in addition to the REPLY; the standalone
t:ProposeNewTime verb does the same via COUNTER alone. t:CancelCalendarItem
references the organizer's own meeting, queues the iMIP CANCEL and marks the
item cancelled. The Body of an Accept / TentativelyAccept / DeclineItem is the responder's
comment (the REPLY's COMMENT and the mail's body), and MessageDisposition decides what happens
to the REPLY: SendOnly mails it, SendAndSaveCopy mails it and files a copy, SaveOnly saves it as
a draft without mailing it. An organizer who asked for no responses is mailed none either
([MS-OXOCAL] 3.1.4.8.4), whatever the disposition; the answer is still given.

The message response objects are built by the server from t:ReferenceItemId
(:mod:`..responses`): t:ReplyToItem / t:ReplyAllToItem / t:ForwardItem compose the reply or
forward and file / send it per MessageDisposition like any new message, and mark the message
answered once it is sent; t:RemoveItem clears a received meeting cancellation;
t:SuppressReadReceipt acknowledges. Any other item kind fails with
ErrorInvalidItemForOperationCreateItem.

A structured t:Message keeps what the client stated: its t:Attachments (a file attachment per
t:FileAttachment, content location and inline flag as sent; anything the store cannot keep is
ErrorInvalidArgument, never dropped), t:Importance / t:Sensitivity (stored, and written into the
``Importance`` / ``X-Priority`` / ``Sensitivity`` headers), t:InReplyTo and the read-receipt
request. A send disposition needs someone to send to: ErrorInvalidRecipients when there is no
one ([MS-OXWSCDATA] ErrorMissingRecipients says CreateItem answers it so), and t:MimeContent that
is not a message at all is ErrorMimeContentInvalid.

The three phases of a message item. A message of megabytes takes seconds to decode, check, gate,
stamp, parse and read, and a
write transaction that did it held the database's one write lock for all of them, so every other
writer gave up at its 5 s timeout. So every message item of a CreateItem (a t:Message, or the bare
t:Item that is saved as one; sent, or saved as MIME or as structured fields alike) is prepared
before the transaction opens:

* READ (:func:`_read_step`, short): from a read-only session that is closed before anything else
  runs, the request's own checks, which folder ``m:SavedItemFolderId`` names, who the caller is for
  the identity gate (:class:`~pyexchangeserver.ews.access.EwsSendIdentity`, impersonation included)
  and, per message item, how large it is and whether a recipient is local. Header-block parses and
  indexed queries only.
* COMPUTE (:func:`_compute`, no session): per message item, exactly the steps the handler always
  took and the refusals they ended in, in their order: the MIME decoded (or composed from the
  fields, its attachments decoded once and kept for the item), the header limit, the gate, the
  envelope, the Date and Message-ID stamp, the wire bytes
  (:func:`~pyexchangeserver.smtp.submission.prepare_submission`) and the reading of the copy that
  is filed (:func:`~pyexchangeserver.delivery.prepare_delivery`). A large request holds its
  large-send slot from here until the write transaction has ended.
* COMMIT (:class:`_Messages`, the write transaction): re-check what may have changed since (the
  saved folder is resolved again, the caller's identity read again) and store what was prepared
  (:func:`~pyexchangeserver.smtp.submission.commit_submission`,
  :func:`~pyexchangeserver.delivery.store_delivery`). A fact that changed is read and prepared
  again, inside the transaction, which is what every message did before this was split.

**The response objects** (t:ReplyToItem, t:ReplyAllToItem, t:ForwardItem)
have the same three phases, and a fourth between the first two. They were composed, gated,
made ready and read inside the transaction, from a message of the store whose files were read as
they were encoded: a forward of 45 MiB held the lock for as long as that takes. Now:

* READ also finds the message each one answers (its row, how large it weighs from the columns'
  lengths alone, the caller's own addresses) and decides which are prepared in advance: the first
  always, a later one only while all together stay under :data:`PREPARED_TOGETHER_BYTES`, as
  SendItem's drafts do. A request that names more is prepared by the transaction, one at a time.
* LOAD (:func:`_load_step`) takes the request's large-send slot, **waiting for it if it must, with
  no transaction open**, and only then reads each message as a plain-data snapshot
  (:class:`~pyexchangeserver.ews.responses.ResponseSource`; for a forward with its files) through a
  short read-only session of its own.
* COMPUTE composes the response (:func:`~pyexchangeserver.ews.responses.build_response`: the
  identity gate is the decision over the caller's identity read in advance), stamps it, and makes it
  ready like any other send.
* COMMIT re-reads the message (gone is the error a message that was never there is; one whose
  ``change_number`` moved is read and prepared again, inside), the caller's identity and own
  addresses and the saved folder, then stores what was prepared like a message item and marks the
  message answered.

**The meeting responses** (t:AcceptItem, t:TentativelyAcceptItem, t:DeclineItem) that
carry a t:Body are the third thing prepared. Their text is the one part of the REPLY with no size
of its own (the request, not the text, is capped), and composing a REPLY of it -- the text made
plain, written into the COMMENT and into the mail's body, the message read for the copy that is
filed or delivered -- is whole-message work. READ (:func:`_meeting_replies`) judges each response as
:func:`_respond_to_meeting` does and reads the facts the REPLY is made of
(:func:`~pyexchangeserver.meetings.reply_facts`); COMPUTE (:func:`_prepare_meeting_reply`, in the
request's slot, sized with its texts) makes the REPLY and reads it
(:func:`~pyexchangeserver.meetings.prepare_reply`); COMMIT hands it to the answer, which stores it
when it is still the message the answer would make: the facts are read again where the REPLY is
queued and compared (:func:`~pyexchangeserver.meetings.enqueue_reply`), so a meeting changed in
between, an alias that came or went, or an organizer who moved make the REPLY be composed there,
as it always was. The rest of the answer (the calendar copy, the request leaving the Inbox, the
COUNTER) is small and untouched.

**A message item that carries a t:MimeContent is sent once however often it is sent**: Mac Mail
keeps a message it got no answer for in its Outbox and sends it
again, and EWS has no id to know the send by. The send is known by the Message-ID the client wrote,
by the message as it sent it and by its people, per mailbox
(:mod:`~pyexchangeserver.smtp.sendkey`); COMPUTE takes the fingerprint before the stamp, COMMIT
looks for the send in the write transaction (``commit_submission``), and a retry is answered as
the first send was (``NoError``, no item id, [MS-OXWSMSG] 2.2.5.1) with nothing made again, no Sent
copy included. A message composed from fields and a response object carry no Message-ID of the
client's and are made every time.

The transport runs the first three (the :class:`~.base.Preparer` registered with the handler) and
hands the result to the handler as ``ctx.prepared``. A handler called without it (a test, or a
request the read step left to the handler) prepares each message itself, in the caller's
transaction, when its turn comes: one code path. What is not a message item, a response object or
a meeting response with a text (the PIM items, the rest of the meeting responses, the refusals of
the loop) is untouched and runs in the transaction, in the order of the request.
"""

from __future__ import annotations

import base64
import binascii
import enum
import hashlib
import logging
import sys
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.message import EmailMessage
from xml.etree.ElementTree import Element

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ... import outgoing, replystate, scheduledsend
from ...accesslog import sanitize
from ...appointments import finish_new_appointment
from ...compose import (
    IMPORTANCE_NAMES,
    MSG_IMPORTANCE,
    MSG_IN_REPLY_TO,
    MSG_SENSITIVITY,
    SENSITIVITY_NAMES,
    AttachedFiles,
    header_safe,
    write_priority_headers,
    write_receipt_header,
)
from ...config import Config
from ...content import recurrence as rec_engine
from ...content import timefmt
from ...content.conversation import message_id_tokens
from ...content.headerblocks import straighten_head
from ...content.headeredit import edit_headers
from ...content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    MessageLimitError,
    parse_headers,
)
from ...content.mime import (
    HEADER_BREAKS,
    ParsedAttachment,
    ParsedMessage,
    defang_headers,
    fit_addresses,
    format_address,
    header_section,
    parse_header_block,
    straighten_headers,
)
from ...content.reading import MessageReading
from ...content.textconv import html_to_text
from ...delivery import (
    CANCELLED_DAYS_KEY,
    DayName,
    PreparedDelivery,
    meetings_by_uid,
    prepare_delivery,
    repeats,
    store_delivery,
)
from ...eas.dataclasses.email import FLAG_KEY
from ...meetinganswers import (
    RESPONSES,
    Refusal,
    ReplyOptions,
    Response,
    answer_invitation,
    answer_precheck,
    is_recurring,
    names_an_occurrence,
    request_is_out_of_date,
)
from ...meetings import (
    CANCELLED_BIT,
    LARGE_REPLY_FACTS,
    MEETING_CANCELLATION_CLASS,
    MEETING_REQUEST_CLASS,
    PreparedReply,
    ReplyFacts,
    calendar_prop,
    cancel_meeting,
    enqueue_counter,
    existing_appointment,
    is_organizer_meeting,
    is_respondable,
    meeting_status,
    occurrence_from_entry,
    occurrence_to_answer,
    own_addresses,
    prepare_reply,
    reply_facts,
    reply_facts_size,
    reply_is_stored_here,
    reply_wanted,
)
from ...occurrences import UNPLACEABLE, series_of
from ...smtp.duplicates import message_ids_of
from ...smtp.sendkey import AlreadySentError, fingerprint_of
from ...smtp.submission import (
    HUGE_SEND_BYTES,
    PreparedSubmission,
    body_is_crlf,
    commit_submission,
    large_message_slot,
    prepare_submission,
    stamp_for_sender,
)
from ...store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_item,
    folder_within,
    user_by_address,
)
from ...store.service import folder_by_role, move_item, update_item
from .. import fieldmaps, fielduris, timezones
from ..access import EwsSendIdentity, Right, SendIdentityError, read_send_identity
from ..computed_properties import (
    MF_READ,
    MF_UNSENT,
    is_entry_id_uri,
    is_message_flags_uri,
    parse_message_flags,
)
from ..extended_property import ExtendedFieldURI, parse_field_uri, read_value, store_key
from ..idcodes import item_id_error
from ..items import item_for_item_id
from ..messagefields import InvalidAttachmentError, file_attachments
from ..occurrences import OccurrenceView, resolve_item_id, view_of
from ..responses import (
    RESPONSE_ELEMENTS,
    ResponseRefusedError,
    ResponseSource,
    build_response,
    is_forward,
    read_response_source,
    response_envelope,
    response_original,
    response_size,
)
from ..sendmime import envelope_sender, gate_send_identity
from ..serializers import (
    MSG_DELIVERY_RECEIPT,
    MSG_READ_RECEIPT,
    MSG_REFERENCES,
    MSG_RESPONSE_REQUESTED,
    MSG_UNSENT,
    is_message_class,
    serialize_item,
)
from ..soap import first_child, local_name, operation_response, response_message
from .base import EwsContext, EwsReadContext, Preparer, operation
from .deferral import deferred_time_in_request, in_the_future, refusal_code
from .sending import resolve_saved_folder, saved_folder_of, sent_copy_mailbox

logger = logging.getLogger(__name__)

#: MessageDispositionType ([MS-OXWSCORE] §2.2.5); absent defaults to SaveOnly.
_DISPOSITIONS = frozenset({"SaveOnly", "SendOnly", "SendAndSaveCopy"})

#: CalendarItemCreateOrDeleteOperationType ([MS-OXWSMTGS] §2.2.5.2); absent
#: defaults to SendToNone — no invitations are queued (a CalendarItem with
#: attendees is still the owner's meeting, just not sent yet).
_SEND_INVITATIONS = frozenset({"SendToNone", "SendOnlyToAll", "SendToAllAndSaveCopy"})

#: Response object element -> (Calendar ResponseType, iCalendar PARTSTAT,
#: creates appt?) — the EWS spelling of the EAS MeetingResponse UserResponse map.
_RESPONSE_OBJECTS: dict[str, Response] = {
    "AcceptItem": RESPONSES["accept"],
    "TentativelyAcceptItem": RESPONSES["tentative"],
    "DeclineItem": RESPONSES["decline"],
}

#: t:RequiredAttendees/t:OptionalAttendees/t:Resources -> stored
#: Recipient.attendee_type (1 required / 2 optional / 3 resource). A resource is
#: a bookable room; it is invited like an attendee ([MS-OXWSMTGS] §2.2.4.3) and
#: auto-accepts on delivery (:func:`pyexchangeserver.meetings.auto_accept_resource`).
_ATTENDEE_LISTS: tuple[tuple[str, int], ...] = (
    ("RequiredAttendees", 1),
    ("OptionalAttendees", 2),
    ("Resources", 3),
)

#: Save folder for each PIM message class when m:SavedItemFolderId is absent. A
#: distribution list is a contact-family item (Contacts); a post is mail-family
#: (Inbox is where posts live), matching where Exchange files each by default.
_DEFAULT_ROLE_BY_CLASS: dict[str, SpecialFolder] = {
    "IPM.Contact": SpecialFolder.CONTACTS,
    "IPM.DistList": SpecialFolder.CONTACTS,
    "IPM.Task": SpecialFolder.TASKS,
    "IPM.Appointment": SpecialFolder.CALENDAR,
    "IPM.Post": SpecialFolder.INBOX,
    "IPM.StickyNote": SpecialFolder.NOTES,
}


#: The message class each typed item element carries ([MS-OXWSCORE] 2.2.4.24, t:ItemType ItemClass:
#: "if invalid values are set for these items in the CreateItem request, an ErrorObjectTypeChanged
#: response code will be returned"). A subclass (``IPM.Contact.Custom``) is fine; another family
#: is not.
_CLASS_OF_ELEMENT: dict[str, str] = {
    "Contact": "IPM.Contact",
    "Task": "IPM.Task",
    "CalendarItem": "IPM.Appointment",
    "PostItem": "IPM.Post",
    "DistributionList": "IPM.DistList",
}

#: The FieldURI families a new item's schema type adds to ``item:`` -- what
#: :func:`..fielduris.is_create_read_only` looks the element names up in.
_FAMILIES_OF_ELEMENT: dict[str, tuple[str, ...]] = {
    "Message": ("message",),
    "Item": (),
    "Contact": ("contacts",),
    "Task": ("task",),
    "CalendarItem": ("calendar",),
    "PostItem": ("postitem",),
    "DistributionList": ("contacts", "distributionlist"),
}

#: The response objects CreateItem takes besides items ([MS-OXWSMTGS] 2.2.4): each is a message to
#: send, so each needs the MessageDisposition attribute (ErrorMessageDispositionRequired).
_RESPONSE_OBJECT_ELEMENTS = (
    frozenset(_RESPONSE_OBJECTS) | {"CancelCalendarItem"} | RESPONSE_ELEMENTS
)


def _item_class(element: Element) -> str:
    """A new item's t:ItemClass text ('' when absent)."""
    node = first_child(element, "ItemClass")
    return (node.text or "").strip() if node is not None else ""


def _is_class(item_class: str, family: str) -> bool:
    """Whether ``item_class`` is ``family`` or one of its dotted subclasses (case-insensitive)."""
    lowered = item_class.casefold()
    return lowered == family.casefold() or lowered.startswith(family.casefold() + ".")


def _object_type_changed(name: str, element: Element) -> bool:
    """Whether a new item's ItemClass contradicts the element that carries it.

    A typed t:Contact / t:Task / t:CalendarItem / t:PostItem / t:DistributionList must carry its own
    class (or none); a t:Message or a bare t:Item must not carry one of those other families'.
    """
    item_class = _item_class(element)
    if not item_class:
        return False
    own = _CLASS_OF_ELEMENT.get(name)
    if own is not None:
        return not _is_class(item_class, own)
    if name in ("Message", "Item"):
        return any(_is_class(item_class, family) for family in _CLASS_OF_ELEMENT.values())
    return False


def _is_message_shaped(name: str, element: Element) -> bool:
    """Whether CreateItem files this element as a mail message.

    A t:Message, and the bare t:Item ([MS-OXWSCORE] R102000000: "Implementation does return the
    items of type t:ItemType as a t:MessageType type"): the base type is saved as an IPM.Note and
    answers as a t:Message. A bare t:Item whose class is IPM.StickyNote is the macOS Notes shape
    and stays a note.
    """
    if name == "Message":
        return True
    return name == "Item" and not _is_class(_item_class(element), "IPM.StickyNote")


def _read_only_child(name: str, element: Element) -> str | None:
    """The local name of the first child of a new item that is read-only on create, else None."""
    families = _FAMILIES_OF_ELEMENT.get(name)
    if families is None:
        return None
    for child in element:
        child_name = local_name(child.tag)
        if fielduris.is_create_read_only(child_name, families):
            return child_name
    return None


def _header_name(value: str) -> str:
    """A display name made header-safe (:func:`~pyexchangeserver.compose.header_safe`).

    ``EmailMessage`` refuses a header value holding a line break (a ``ValueError``, which
    surfaced as an HTTP 500), and a name is client text: ``Name&#13;&#10;Bcc: x`` must neither
    fail the request nor start a header of its own.
    """
    return header_safe(value)


def _mailbox_address(element: Element) -> str | None:
    """A t:Mailbox element as an RFC 5322 address, or None without a usable address.

    An address holding a line break is unusable (it cannot be written into a header without
    ending the line), so it is skipped like an empty one.
    """
    email_el = first_child(element, "EmailAddress")
    address = (email_el.text or "").strip() if email_el is not None else ""
    if not address or HEADER_BREAKS.search(address):
        return None
    name_el = first_child(element, "Name")
    name = _header_name(name_el.text or "") if name_el is not None else ""
    return format_address(name, address) if name else address


def _recipient_addresses(message: Element, tag: str) -> list[str]:
    """The formatted addresses of a recipient list's t:Mailbox children."""
    node = first_child(message, tag)
    if node is None:
        return []
    addresses: list[str] = []
    for child in node:
        if local_name(child.tag) != "Mailbox":
            continue
        address = _mailbox_address(child)
        if address is not None:
            addresses.append(address)
    return addresses


def _envelope_addresses(message: Element) -> list[str]:
    """The SMTP-envelope addresses of a structured t:Message's recipient elements.

    Walks ToRecipients/CcRecipients/BccRecipients in that order, collecting each
    t:Mailbox child's **bare** t:EmailAddress text (stripped, empties skipped —
    never :func:`_recipient_addresses`, whose formataddr display form is wrong
    for RCPT TO); duplicates collapse by casefolded address, first occurrence's
    casing winning. An address holding a line break is skipped here exactly as
    :func:`_mailbox_address` leaves it out of the headers (in RCPT TO it would be a
    second SMTP command). Element-derived only — :func:`_compose_mime` generates the
    To/Cc headers FROM these same elements, so the element set is a superset of
    the header set by construction and there is no second representation to
    reconcile.
    """
    addresses: list[str] = []
    seen: set[str] = set()
    for tag in ("ToRecipients", "CcRecipients", "BccRecipients"):
        node = first_child(message, tag)
        for child in node if node is not None else ():
            if local_name(child.tag) != "Mailbox":
                continue
            email_el = first_child(child, "EmailAddress")
            address = (email_el.text or "").strip() if email_el is not None else ""
            if not address or HEADER_BREAKS.search(address):
                continue
            key = address.casefold()
            if key not in seen:
                seen.add(key)
                addresses.append(address)
    return addresses


def _union_addresses(*groups: list[str]) -> list[str]:
    """The addresses of ``groups`` in order, each once (case-insensitive, first spelling wins)."""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for address in group:
            key = address.casefold()
            if key not in seen:
                seen.add(key)
                merged.append(address)
    return merged


def _from_beside_mime(identity: EwsSendIdentity, message: Element, raw: bytes) -> bytes:
    """A t:From next to t:MimeContent, put through the same send-identity gate as the MIME's From.

    Exchange applies the elements given beside the MIME as properties of the item, so a t:From the
    caller may not assert ([MS-OXWSDLGM]; :meth:`..access.EwsSendIdentity.send_identity`) is refused
    like a forged From header (:class:`SendIdentityError` -> ErrorSendAsDenied), and a MIME that
    names no From of its own is sent from the element's. The From the wire carries is still the
    MIME's (:func:`..sendmime.gate_send_identity` validates and stamps it next).

    Whether the MIME has a From is read from its header block when that is ASCII or UTF-8
    (:func:`~pyexchangeserver.content.mime.parse_header_block`). Putting the element's in changes
    the header block alone (:func:`~pyexchangeserver.content.headeredit.edit_headers`: the From is
    written last in it), and the body keeps its bytes; the message is not parsed whole for it.
    """
    from_el = first_child(message, "From")
    box = first_child(from_el, "Mailbox") if from_el is not None else None
    email_el = first_child(box, "EmailAddress") if box is not None else None
    requested = (email_el.text or "").strip() if email_el is not None else ""
    if box is None or not requested or HEADER_BREAKS.search(requested):
        return raw
    if parse_header_block(raw).sender is None:
        # (a From field that names nobody, an empty one among them, is no From: it is replaced, as
        # an absent one is written)
        element_from = _mailbox_address(box) or requested
        return edit_headers(raw, remove=["From"], add=[("From", element_from)])
    identity.send_identity(requested)  # raises SendIdentityError when it may not be asserted
    return raw


def _compose_mime(
    identity: EwsSendIdentity, message: Element
) -> tuple[bytes, list[Attachment] | None]:
    """A minimal RFC 5322 message from a t:Message's structured fields, and the client's file
    attachments as the rows they are stored as (None when there is no t:Attachments).

    Honors t:Subject, t:Body (BodyType-aware), t:ToRecipients/t:CcRecipients,
    t:ReplyTo (written as the Reply-To header, addressed exactly like To/Cc), and
    t:From (defaulting to the authenticated user's primary address).

    The attachments are decoded here, once; the rows are the ones the message is written from and
    the ones :func:`_adopt_rows` gives the saved item. They are written into the message by
    :class:`~pyexchangeserver.compose.AttachedFiles`, which never holds a file encoded in a tree.
    """
    composed = EmailMessage(policy=DEFAULT_POLICY)
    subject = first_child(message, "Subject")
    if subject is not None and subject.text:
        # A subject typed with a line break (a CR/LF character reference in the XML) is one line
        # in the header: EmailMessage refuses a value holding one, and it must not start a header.
        composed["Subject"] = header_safe(subject.text)
    requested_from = None
    from_el = first_child(message, "From")
    if from_el is not None:
        box = first_child(from_el, "Mailbox")
        if box is not None:
            requested_from = _mailbox_address(box)
    # The single validator of asserted originator identity (closes the anti-spoof
    # gap): own address / send-as under impersonation -> From only; a
    # send-on-behalf grant -> From=owner + Sender=principal; anything else raises.
    from_address, sender_address = identity.send_identity(requested_from)
    composed["From"] = from_address
    if sender_address is not None:
        composed["Sender"] = sender_address
    for header, tag in (
        ("To", "ToRecipients"),
        ("Cc", "CcRecipients"),
        ("Reply-To", "ReplyTo"),
    ):
        addresses = _recipient_addresses(message, tag)
        if addresses:
            composed[header] = ", ".join(addresses)
    # Thread the reply: t:References may arrive FOLDED (the client copies the
    # original's folded header verbatim), and EmailMessage under policy.default
    # raises on any embedded CR/LF — so tokenize to header-safe <...> tokens
    # (the regex is fold- and injection-proof) rather than assigning raw text,
    # which would turn a valid structured reply into an unhandled 500.
    references = first_child(message, "References")
    if references is not None and references.text:
        refs = message_id_tokens(references.text)
        if refs:
            composed["References"] = " ".join(refs)
            composed["In-Reply-To"] = refs[-1]
    # t:InReplyTo names the message replied to; an explicit one beats the one References implies.
    replied_to = message_id_tokens(_element_text(message, "InReplyTo"))
    if replied_to:
        del composed["In-Reply-To"]
        composed["In-Reply-To"] = replied_to[-1]
    fit_addresses(composed)
    write_priority_headers(
        composed, _element_text(message, "Importance"), _element_text(message, "Sensitivity")
    )
    if _element_text(message, "IsReadReceiptRequested").lower() in ("true", "1"):
        write_receipt_header(composed)
    body = first_child(message, "Body")
    if body is not None:
        subtype = "html" if body.get("BodyType") == "HTML" else "plain"
        composed.set_content(body.text or "", subtype=subtype)
    container = first_child(message, "Attachments")
    try:
        attachments = file_attachments(container)
    except InvalidAttachmentError as exc:
        raise _RefusedError("ErrorInvalidArgument") from exc
    files = AttachedFiles(composed)
    files.append(attachments, 0)
    return files.as_bytes(), (attachments if container is not None else None)


class _RefusedError(Exception):
    """The item cannot be created; ``code`` is the response code to answer with."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _element_text(parent: Element, tag: str) -> str:
    """The stripped text of the child ``tag`` ('' when absent)."""
    node = first_child(parent, tag)
    return (node.text or "").strip() if node is not None else ""


def _header_recipients(raw: bytes) -> list[str]:
    """The To / Cc / Bcc header addresses that could travel in one SMTP command.

    Read from the header block alone (a whole message parsed for them decodes every attachment)
    when it is ASCII or UTF-8, and from the whole message otherwise, where the charset of its text
    decides how raw 8-bit names are read, and so which addresses they leave
    (:func:`~pyexchangeserver.content.mime.parse_header_block`)."""
    parsed = parse_header_block(raw)
    return [
        a.address
        for a in (parsed.to + parsed.cc + parsed.bcc)
        if a.address and not HEADER_BREAKS.search(a.address)
    ]


def _is_parsable_mime(raw: bytes) -> bool:
    """Whether ``raw`` is an RFC 5322 message at all: a header block with at least one field.
    ([MS-OXWSCDATA] ErrorMimeContentInvalid: "the MIME content is invalid" -- empty content or
    arbitrary bytes are not a message.)

    Only the header block is read (:func:`~pyexchangeserver.content.headerguard.parse_headers`):
    the stdlib's headers-only parse of the whole message decoded and copied all of it. And the
    emptiness is asked of the bytes, not of ``raw.strip()``, which copies a message that ends in
    a line break."""
    if not raw or raw.isspace():
        return False
    return bool(parse_headers(raw, COMPAT32_POLICY).keys())


def _invalid_message_choice(message: Element) -> str | None:
    """The name of a t:Importance / t:Sensitivity whose value is outside its enumeration."""
    for tag, names in (("Importance", IMPORTANCE_NAMES), ("Sensitivity", SENSITIVITY_NAMES)):
        text = _element_text(message, tag)
        if first_child(message, tag) is not None and text not in names:
            return tag
    return None


def _check_header_block(config: Config | None, raw: bytes) -> None:
    """Refuse a message whose own header block is over the configured limit, before the MIME is
    parsed (the limits of its parts and its structure are checked as it is read:
    :func:`_read_checked`).

    ErrorMessageSizeExceeded ([MS-OXWSCDATA]: "an attempt was made to send a message that exceeds
    the allowed limits") is the typed error Exchange answers when a message is over its size
    limits; the header limit is one of them (Receive connector MaxHeaderSize, default 256 KB, and
    32 KB for one header). Sizes only are logged.
    """
    limits = config.header_limits if config is not None else DEFAULT_LIMITS
    try:
        limits.check_block(raw)
    except MessageLimitError as exc:
        logger.warning("EWS CreateItem refused: %s", exc)
        raise _RefusedError("ErrorMessageSizeExceeded") from exc


def _read_checked(config: Config | None, raw: bytes) -> MessageReading:
    """The one reading of the message, made with the structure check of
    the limits on the way (the whole check, ``HeaderLimits.check``, is what it makes): refused with
    ErrorMessageSizeExceeded, in the same words as the header block is."""
    limits = config.header_limits if config is not None else DEFAULT_LIMITS
    try:
        return MessageReading.of(raw, limits=limits)
    except MessageLimitError as exc:
        logger.warning("EWS CreateItem refused: %s", exc)
        raise _RefusedError("ErrorMessageSizeExceeded") from exc


def _body_start(raw: bytes) -> int:
    """Where the body of ``raw`` starts: just after its first blank line (``\\r\\n\\r\\n`` or a
    bare ``\\n\\n``, whichever comes first), and its length when it has none."""
    best, width = -1, 0
    for separator in (b"\r\n\r\n", b"\n\n"):
        found = raw.find(separator)
        if found != -1 and (best == -1 or found < best):
            best, width = found, len(separator)
    return len(raw) if best == -1 else best + width


class _Mime:
    """What decoding one message item's t:MimeContent made of it, kept for the request.

    The element's text (1.33 x the message) goes the moment it is decoded, and the request body
    went before it, so a message prepared AGAIN inside the transaction (a fact changed since the
    facts were read: the caller's addresses, the saved folder) cannot decode it again. It takes
    this: the decoded MIME, or what the decode ended in (``refusal``: the response code of
    content that is no message or whose header block is over the limit; not valid base64: no
    decoded MIME and no refusal). All of it depends on the text and the configured limits alone,
    never on what may have changed.

    The decoded MIME is the very bytes the item goes on as unless a header had to change (the
    gate's From and Sender, the Date and Message-ID stamp). Then :meth:`settle` keeps only its
    header block and the final message, whose body is the same bytes, so that two whole copies
    of the message are not alive through the work that follows; a body that differs (the
    re-serialization that wrote the headers changed it) keeps the decoded MIME whole.
    :meth:`let_go` ends it all: the write phase calls it once nothing changed (no message will be
    prepared again) and the second preparation calls it when it is done.
    """

    __slots__ = ("cut", "done", "final", "head", "raw", "reading", "refusal", "spent")

    def __init__(self) -> None:
        self.done = False
        self.raw: bytes | None = None
        #: The one reading of the decoded MIME, made with its structure check: what a
        #: message prepared again is read from, and what every copy of it is.
        self.reading: MessageReading | None = None
        self.refusal: str | None = None
        self.head: bytes | None = None
        self.final: bytes | None = None
        self.cut = 0
        self.spent = False

    def settle(self, final: bytes) -> None:
        """``final`` is the message the item goes on as: where it carries the decoded MIME's body
        unchanged, the decoded MIME is no longer kept whole beside it."""
        raw = self.raw
        if raw is None or final is raw:
            return
        start, cut = _body_start(raw), _body_start(final)
        if len(raw) - start == len(final) - cut and final.endswith(memoryview(raw)[start:]):
            self.head, self.final, self.cut = raw[:start], final, cut
            self.raw = None

    def decoded(self) -> bytes | None:
        """The decoded MIME (None: not valid base64), as the decode made it."""
        if self.raw is None and self.head is not None and self.final is not None:
            return self.head + self.final[self.cut :]
        return self.raw

    def let_go(self) -> None:
        self.raw = self.head = self.final = None
        self.reading = None
        self.spent = True


def _decode_mime_content(
    mime: Element, config: Config | None
) -> tuple[bytes, MessageReading] | None:
    """The MIME that t:MimeContent ``mime`` holds, decoded from its text, which the element lets go
    of, and the one reading of it: None when it is not valid base64, :class:`_RefusedError` for
    content that is no message and for one whose header block is over the limit.

    The message is read here, once: the structure check of the limit is
    made as it is read, after the other two refusals, which come first as they always did.

    ``binascii.a2b_base64`` takes the text itself, where ``b64decode`` copied it into ASCII bytes
    (another 1.33 x the message) first: it is that function with the same answers (the same bytes,
    and the same ``ValueError`` for padding, a length no text can have, or a non-ASCII character).
    The text goes before anything else is done with the message: the checks below parse it.
    """
    text = mime.text or ""
    try:
        raw = binascii.a2b_base64(text)
    except ValueError:
        raw = None
    mime.text = None
    del text
    if raw is None:
        return None
    # Every header block of the message is written as the parser reads it before anything reads
    # the message: whatever the disposition, the draft that is saved and the message that is sent
    # are of the header blocks the clients read.
    raw = straighten_headers(raw, config.header_limits if config is not None else DEFAULT_LIMITS)
    _check_header_block(config, raw)
    if not _is_parsable_mime(raw):
        raise _RefusedError("ErrorMimeContentInvalid")
    reading = _read_checked(config, raw)
    # A header word that decodes to a line break reads as a space, in what is stored and relayed.
    return defang_headers(raw), reading


def _mime_content(
    mime: Element, config: Config | None, memo: _Mime
) -> tuple[bytes | None, MessageReading | None]:
    """:func:`_decode_mime_content` once per message item: the first call decodes and reads, and a
    message prepared again takes what that came to (:class:`_Mime`)."""
    if memo.spent:
        raise AssertionError("a message was prepared again after its decode was let go of")
    if not memo.done:
        try:
            decoded = _decode_mime_content(mime, config)
            if decoded is not None:
                memo.raw, memo.reading = decoded
        except _RefusedError as refused:
            memo.refusal = refused.code
        memo.done = True
    if memo.refusal is not None:
        raise _RefusedError(memo.refusal)
    return memo.decoded(), memo.reading


def _raw_mime(
    identity: EwsSendIdentity, config: Config | None, message: Element, memo: _Mime
) -> tuple[bytes | None, list[Attachment] | None, MessageReading | None]:
    """The t:Message's MIME bytes: decoded t:MimeContent, else composed fields; and, for the
    composed ones, the client's attachments as rows (:func:`_compose_mime`); and the one reading
    of the message (None when the content is not valid base64).

    None means t:MimeContent was present but not valid base64; content that decodes but is not a
    message at all is :class:`_RefusedError` (ErrorMimeContentInvalid), and one whose header block
    is over the limit is ErrorMessageSizeExceeded (:func:`_check_header_block`,
    :func:`_read_checked`). ``memo`` is where the decode of a t:MimeContent is kept (the element's
    text goes with it).
    """
    mime = first_child(message, "MimeContent")
    if mime is None:
        composed, attachments = _compose_mime(identity, message)
        # e.g. ten thousand recipients written as To headers
        _check_header_block(config, composed)
        return composed, attachments, _read_checked(config, composed)
    raw, reading = _mime_content(mime, config, memo)
    return raw, None, reading


def _attendee_recipients(element: Element) -> list[Recipient]:
    """Recipient rows for a t:CalendarItem's attendee lists ([MS-OXWSMTGS] §2.2.4.3).

    Each list name sets ``attendee_type`` and every row starts as not-responded
    (:func:`..fieldmaps.attendee_rows`).
    """
    result: list[Recipient] = []
    for tag, attendee_type in _ATTENDEE_LISTS:
        node = first_child(element, tag)
        if node is not None:
            result.extend(fieldmaps.attendee_rows(node, attendee_type))
    return result


def _create_pim_item(
    ctx: EwsContext, element: Element, saved_folder: Folder | None, send_invitations: str
) -> str:
    """Create one t:Contact/t:Task/t:CalendarItem/note (t:Item, IPM.StickyNote);
    return its response message."""
    try:
        parsed = fieldmaps.parse_pim_item(
            element,
            context_zone=timezones.context_zone(
                ctx.header.time_zone_context, datetime.now(UTC).year
            ),
        )
    except fieldmaps.InvalidFieldValueError as exc:
        # The VALUE (the exception argument) is never logged, only the element name.
        logger.warning(
            "EWS CreateItem rejected field (%s): op=CreateItem element=%s field=%s",
            exc.code,
            sanitize(local_name(element.tag)),
            sanitize(exc.field),
        )
        return response_message("CreateItem", "Error", exc.code, "<m:Items/>")
    if parsed is None:
        item_class = first_child(element, "ItemClass")
        logger.warning(
            "EWS CreateItem rejected item (ErrorInvalidItemForOperationCreateItem): "
            "op=CreateItem element=%s item_class=%s",
            sanitize(local_name(element.tag)),
            sanitize(
                item_class.text.strip() if item_class is not None and item_class.text else None
            ),
        )
        return response_message(
            "CreateItem", "Error", "ErrorInvalidItemForOperationCreateItem", "<m:Items/>"
        )
    if parsed.dropped:
        # A client wrote properties the server has no stored form for: the item is created
        # without them (CreateItem stores what it can represent) and the names go to the log --
        # the evidence for what is still unmapped. Names only, never values.
        logger.warning(
            "EWS CreateItem dropped unmodelled children (item created without them): "
            "op=CreateItem element=%s class=%s fields=%s",
            sanitize(local_name(element.tag)),
            sanitize(parsed.message_class),
            sanitize(",".join(parsed.dropped), 300),
        )
    if parsed.message_class == "IPM.Appointment":
        window_error = fieldmaps.calendar_window_error(
            *(
                next((p.value_text for p in parsed.properties if p.prop_key == key), None)
                for key in (fieldmaps.CALENDAR_START_TIME, fieldmaps.CALENDAR_END_TIME)
            )
        )
        if window_error is not None:
            return response_message("CreateItem", "Error", window_error, "<m:Items/>")
    folder = saved_folder
    if folder is None:
        role = _DEFAULT_ROLE_BY_CLASS[parsed.message_class]
        folder = folder_by_role(ctx.session, ctx.mailbox.id, role)
    if folder is None:  # pragma: no cover - the default folders are always provisioned
        return response_message("CreateItem", "Error", "ErrorFolderNotFound", "<m:Items/>")
    if parsed.message_class == "IPM.Contact" and not _is_class(folder.folder_class, "IPF.Contact"):
        # [MS-OXWSCONT] CreateItem: the contact MUST be created in a Contacts folder.
        return response_message(
            "CreateItem", "Error", "ErrorCannotCreateContactInNonContactFolder", "<m:Items/>"
        )
    item = create_item(
        ctx.session,
        folder=folder,
        message_class=parsed.message_class,
        subject=parsed.subject,
        native_body_type=parsed.native_body_type,
        body=parsed.body,
        properties=parsed.properties,
    )
    # Every item type keeps the extended properties a client sets on it ([MS-OXWSXPROP]), a note
    # included: macOS Notes sets its colour, size and position that way (PidLidNoteColor, ...Width,
    # ...Height, ...X, ...Y, [MS-OXONOTE] 2.2.1) and reads them back on the next sync.
    _store_extended_properties(element, item)
    if parsed.message_class == "IPM.Appointment":
        # The server owns an appointment's identity ([MS-ASCAL] 16.x), not the client: the Mac sets
        # a subject and times, and the iPhone that later syncs the event must still be served the
        # DtStamp, UID, the owner as organizer and MeetingStatus 0 every event Exchange holds
        # carries -- exactly what an event the iPhone adds itself gets.
        #
        # t:Start / t:End are optional on a create ([MS-OXWSMTGS] 2.2.4.6): an appointment written
        # without them is given its times now, once, so a meeting request mailed from it today and
        # an update mailed next week carry the same ones (audit set 4, set4-03).
        #
        # Attendees + a send disposition make it a meeting: the attendee rows are stored, the
        # server-owned meeting identity filled, the iMIP REQUEST queued -- the same shared fan-out
        # the EAS Sync Add uses. SendToAllAndSaveCopy additionally files the MeetingRequest in the
        # organizer's Sent Items ([MS-OXWSMTGS] S01). The guests are kept whatever the send value,
        # and the item is the organizer's meeting whatever it is: with SendToNone (or none) it is
        # a meeting whose request was not sent -- "save it, invite later" -- so IsMeeting is true,
        # the organizer is the owner, and MeetingRequestWasSent false until a later UpdateItem
        # with a send value invites them ([MS-OXWSMTGS] CalendarItemCreateOrDeleteOperationType:
        # SendToNone "the meeting is created in the organizer's Calendar folder ... no meeting
        # request is sent to attendees"). The stamp names the FOLDER's mailbox, the meeting (and
        # its mail) the effective one: they differ for a delegate's calendar.
        item.recipients.extend(_attendee_recipients(element))
        finish_new_appointment(
            ctx.session,
            ctx.mailbox,
            item,
            stamp=True,
            stamp_mailbox=folder.mailbox,
            invite="save" if send_invitations == "SendToNone" else "send",
            save_copy=send_invitations == "SendToAllAndSaveCopy",
        )
    items = f"<m:Items>{serialize_item(item, 'IdOnly')}</m:Items>"
    return response_message("CreateItem", "Success", "NoError", items)


def _reference_item_id(element: Element) -> str:
    """The t:ReferenceItemId's Id attribute ('' when absent — resolves to not-found)."""
    node = first_child(element, "ReferenceItemId")
    return node.get("Id", "") if node is not None else ""


def _proposed_time(element: Element, tag: str) -> str | None:
    """A t:ProposedStart/t:ProposedEnd child as stored compact UTC, or None if absent.

    Raises :class:`fieldmaps.InvalidFieldValueError` on an unparseable value.
    """
    node = first_child(element, tag)
    text = (node.text or "").strip() if node is not None else ""
    return fieldmaps.eas_compact_datetime(text) if text else None


def _proposed_window(element: Element) -> tuple[str, str] | None:
    """The (start, end) compact-UTC counter-proposal on a response object, or None.

    A response object may name t:ProposedStart/t:ProposedEnd — the dedicated
    t:ProposeNewTime verb, or (the real-client flow) an Accept/TentativelyAccept/
    DeclineItem carrying a new-time proposal alongside its RSVP. Both endpoints or
    neither: a half-specified window (or an unparseable value) raises
    :class:`fieldmaps.InvalidFieldValueError`.
    """
    start = _proposed_time(element, "ProposedStart")
    end = _proposed_time(element, "ProposedEnd")
    if start is None and end is None:
        return None
    if start is None or end is None:
        raise fieldmaps.InvalidFieldValueError("ProposedStart/ProposedEnd")
    return start, end


def _occurrence_instance(view: OccurrenceView) -> str:
    """The canonical InstanceId (compact UTC) of the occurrence ``view`` shows: its ORIGINAL start,
    which is what an exception is keyed by and a RECURRENCE-ID names."""
    return timefmt.strftime(view.original_start, "%Y%m%dT%H%M%SZ")


def _view_of_request(appointment: Item, request: Item) -> OccurrenceView | None:
    """The occurrence of the recurring ``appointment`` that the REQUEST for one occurrence
    (``request``) is about, or None when ``request`` is not one (or the copy does not repeat, or
    the day has no place on the calendar)."""
    instance = rec_engine.parse_instant(calendar_prop(request, "RecurrenceId"))
    series = series_of(appointment) if instance is not None else None
    if instance is None or series is None:
        return None
    try:
        return view_of(appointment, series, instance)
    except UNPLACEABLE:  # a day at the very end of the calendar, outside the series
        return None


def _comment_source(element: Element) -> tuple[str, bool] | None:
    """The body of a response object as the responder wrote it: ``(text, is_html)``, or None when
    it has none (no t:Body, or an empty or blank one). The text is the request's own string:
    nothing is copied."""
    node = first_child(element, "Body")
    text = (node.text or "") if node is not None else ""
    if node is None or not text or text.isspace():
        return None
    return text, node.get("BodyType") == "HTML"


def _plain_comment(text: str, *, html: bool) -> str:
    """The text of a body :func:`_comment_source` found, as plain text."""
    return (html_to_text(text, links=False) if html else text).strip()


def _response_comment(element: Element) -> str:
    """The text the responder wrote to the organizer: the response object's t:Body as plain text.

    [MS-OXWSMTGS] AcceptItem / TentativelyAcceptItem / DeclineItem extend the message type, so
    "Accept with a comment" is the object's own Body. It is the REPLY's COMMENT and the mail's body
    ([MS-OXCICAL] 2.1.3.1.1.20.5); an HTML body is shown as the text it renders to.
    """
    source = _comment_source(element)
    return "" if source is None else _plain_comment(source[0], html=source[1])


def _reply_destination(
    ctx: EwsContext, disposition: str, saved_folder: Folder | None
) -> Folder | None:
    """Where the responder's own copy of the answer is filed: Drafts for a SaveOnly (the answer is
    not mailed), Sent Items for a SendAndSaveCopy -- ``m:SavedItemFolderId`` instead when the
    request names one -- and nowhere for a SendOnly."""
    if disposition == "SendOnly":
        return None
    if saved_folder is not None:
        return saved_folder
    role = SpecialFolder.DRAFTS if disposition == "SaveOnly" else SpecialFolder.SENT
    return folder_by_role(ctx.session, ctx.mailbox.id, role)


def _respond_to_meeting(
    ctx: EwsContext,
    element: Element,
    kind: str,
    disposition: str = "SendAndSaveCopy",
    saved_folder: Folder | None = None,
    prepared: PreparedReply | None = None,
) -> str:
    """Apply one Accept/TentativelyAccept/Decline response object ([MS-OXWSMTGS]).

    Mirrors the EAS MeetingResponse command over the same shared helpers: the
    reference must be a stored meeting request; the iMIP REPLY goes to the organizer
    (EWS response objects exist to be sent) unless the organizer asked for no responses
    ([MS-OXOCAL] 3.1.4.8.4, :func:`pyexchangeserver.meetings.reply_wanted`: the answer is
    still given and the response item still saved where the disposition says, nothing is
    mailed -- a proposed new time excepted); accept/tentative
    materialise (or refresh) the Calendar appointment and return its ItemId,
    decline removes any previously materialised copy and returns empty Items. Each
    answer takes the request message out of the Inbox (moved to Deleted Items, as
    Exchange does -- see :func:`pyexchangeserver.meetings.retire_meeting_request`).

    The reference is the meeting-request message or the attendee's own Calendar copy
    ([MS-OXWSMTGS]: the response applies to either, and Outlook for Mac answers from the
    event). Answering from the Calendar copy retires the request message(s) waiting in the
    Inbox for the same meeting too -- it is the same answer to the same meeting.

    It may also name ONE occurrence of a recurring meeting by the occurrence ItemId a GetItem
    returns (an occurrence, or an exception -- an edited occurrence): the answer is recorded on
    that occurrence only, creating the exception if it was never edited, the series' own answer is
    untouched, and the REPLY carries the occurrence's RECURRENCE-ID
    (:func:`pyexchangeserver.meetings.answer_occurrence`; an accept returns the occurrence's
    ItemId, a decline removes the occurrence). A request message for one occurrence is answered
    the same way: it IS that occurrence, not the series.
    An occurrence id over a request MESSAGE of a series (the ids GetItem gives it when the calendar
    copy is gone) answers nothing: ErrorInvalidReferenceItem.

    When the response also carries t:ProposedStart/t:ProposedEnd — Outlook's
    actual new-time-proposal flow — an iMIP COUNTER rides along to the organizer
    *in addition to* the REPLY; without them the behaviour is unchanged.

    The response object's t:Body is the responder's comment: the REPLY's COMMENT and the mail's
    body. MessageDisposition says what happens to the REPLY: SendOnly mails it, SendAndSaveCopy
    mails it and files a copy (Sent Items, or ``m:SavedItemFolderId``), SaveOnly keeps it from the
    organizer and saves it as a draft -- the answer itself (the calendar copy, the request leaving
    the Inbox) is recorded in every case.

    ``prepared`` is the REPLY composed before the transaction (:func:`_meeting_replies` and
    :func:`_prepare_meeting_reply`), made of the comment this converts
    to plain text, and used when it is still the message the answer would make
    (:func:`pyexchangeserver.meetings.enqueue_reply`). Without one the comment is converted and the
    REPLY composed here, in the caller's transaction, as they always were.
    """
    response = _RESPONSE_OBJECTS[kind]
    send = disposition != "SaveOnly"
    save_to = _reply_destination(ctx, disposition, saved_folder)
    ref = resolve_item_id(ctx.session, ctx.mailbox, None, _reference_item_id(element), Right.READ)
    request = ref.item
    if request is None:
        return response_message("CreateItem", "Error", ref.error, "<m:Items/>")
    # Not a meeting to answer (ErrorInvalidReferenceItem); a request a newer version has replaced
    # (out of date); or an occurrence id over an invitation MESSAGE (GetItem hands such ids out for
    # a series' request whose calendar copy is gone): the message is the whole series and holds no
    # answers of its own, so it has no occurrence to answer -- as on the iPhone (Status 2) and the
    # web. All judged before anything is written.
    refusal = answer_precheck(request, naming_occurrence=ref.occurrence is not None)
    if refusal is Refusal.OUT_OF_DATE:
        return response_message(
            "CreateItem", "Error", "ErrorCalendarMeetingRequestIsOutOfDate", "<m:Items/>"
        )
    if refusal is not None:
        return response_message("CreateItem", "Error", "ErrorInvalidReferenceItem", "<m:Items/>")
    try:
        counter = _proposed_window(element)
    except fieldmaps.InvalidFieldValueError:
        return response_message("CreateItem", "Error", "ErrorInvalidValueForProperty", "<m:Items/>")
    # The comment is made plain once the answer is known to be given, and only if the REPLY is
    # used: a SendOnly to an organizer who asked for no responses is neither mailed nor filed
    # (:func:`~pyexchangeserver.meetings.enqueue_reply`), and a text of megabytes was converted,
    # inside the transaction, to be thrown away.
    if prepared is not None:
        comment = prepared.comment
    elif disposition == "SendOnly" and not reply_wanted(ctx.mailbox, request):
        comment = ""
    else:
        comment = _response_comment(element)
    answered = answer_invitation(
        ctx.session,
        ctx.mailbox,
        request,
        response,
        ReplyOptions(
            send=send, comment=comment, save_to=save_to, counter=counter, prepared=prepared
        ),
        instance=_occurrence_instance(ref.occurrence) if ref.occurrence is not None else None,
    )
    # (The request leaves the Inbox BEFORE the Calendar is written, as the iPhone and the web
    # answer; the Mac used to write the Calendar first.)
    if answered.refusal is Refusal.OCCURRENCE_DELETED:
        # (deleted since it was resolved: nothing is left to answer)
        return response_message(
            "CreateItem",
            "Error",
            "ErrorCalendarOccurrenceIsDeletedFromRecurrence",
            "<m:Items/>",
        )
    if answered.refusal is Refusal.NO_CALENDAR:  # pragma: no cover - always provisioned
        return response_message("CreateItem", "Error", "ErrorFolderNotFound", "<m:Items/>")
    if answered.refusal is not None:
        # NO_TIMES: a request that lost its times makes no appointment (as EAS). (An id that
        # resolved to an occurrence of a recurring copy always passes the occurrence checks.)
        return response_message("CreateItem", "Error", "ErrorInvalidReferenceItem", "<m:Items/>")
    if not response.makes_copy:
        return response_message("CreateItem", "Success", "NoError", "<m:Items/>")
    if ref.occurrence is not None:
        shown = serialize_item(request, "IdOnly", occurrence=ref.occurrence)
        return response_message("CreateItem", "Success", "NoError", f"<m:Items>{shown}</m:Items>")
    assert answered.copy is not None
    # The answer to a request for ONE occurrence landed on that occurrence of the series.
    shown = serialize_item(
        answered.copy, "IdOnly", occurrence=_view_of_request(answered.copy, request)
    )
    return response_message("CreateItem", "Success", "NoError", f"<m:Items>{shown}</m:Items>")


def _propose_new_time(ctx: EwsContext, element: Element) -> str:
    """Apply one t:ProposeNewTime response object ([MS-OXWSMTGS] ProposeNewTimeType).

    References a stored meeting request by t:ReferenceItemId and carries the
    attendee's t:ProposedStart/t:ProposedEnd; threads an iMIP COUNTER (new-time
    proposal) to the organizer so their mailbox receives a meeting response
    reflecting the proposed time. Like a decline, it materialises no appointment
    and returns empty Items. A request for ONE occurrence, or an occurrence ItemId of the
    attendee's recurring copy, makes it a proposal for that occurrence (its RECURRENCE-ID rides
    the COUNTER).
    """
    ref = resolve_item_id(ctx.session, ctx.mailbox, None, _reference_item_id(element), Right.READ)
    request = ref.item
    if request is None:
        return response_message("CreateItem", "Error", ref.error, "<m:Items/>")
    if ref.occurrence is not None:
        # An occurrence of the attendee's own copy (the Calendar item an occurrence id names).
        if not is_respondable(request):
            return response_message(
                "CreateItem", "Error", "ErrorInvalidReferenceItem", "<m:Items/>"
            )
    elif not request.message_class.startswith(MEETING_REQUEST_CLASS):
        return response_message("CreateItem", "Error", "ErrorInvalidReferenceItem", "<m:Items/>")
    elif request_is_out_of_date(request):
        return response_message(
            "CreateItem", "Error", "ErrorCalendarMeetingRequestIsOutOfDate", "<m:Items/>"
        )
    try:
        window = _proposed_window(element)
    except fieldmaps.InvalidFieldValueError:
        return response_message("CreateItem", "Error", "ErrorInvalidValueForProperty", "<m:Items/>")
    # A ProposeNewTime with no (or a half-specified) window has nothing to propose.
    if window is None:
        return response_message("CreateItem", "Error", "ErrorInvalidValueForProperty", "<m:Items/>")
    occurrence = (
        occurrence_from_entry(_occurrence_instance(ref.occurrence), ref.occurrence.entry)
        if ref.occurrence is not None
        else None
    )
    enqueue_counter(ctx.session, ctx.mailbox, request, *window, occurrence=occurrence)
    return response_message("CreateItem", "Success", "NoError", "<m:Items/>")


def _cancel_calendar_item(ctx: EwsContext, element: Element, disposition: str) -> str:
    """Apply one t:CancelCalendarItem: iMIP CANCEL + the cancelled MeetingStatus, and the
    cancelled meeting goes to the organizer's Deleted Items.

    Exchange does not leave a meeting its organizer has cancelled on the calendar: it is moved to
    Deleted Items, where it reads AppointmentState 5 ("the meeting corresponding to the
    organizer's calendar item has been cancelled. This value is found in the Deleted Items folder
    of the organizer", [MS-OXWSMTGS] 2.2.4.6 AppointmentState; MTGS S02_TC01) -- the same soft move
    a DeleteItem of an organizer's meeting makes, with a new ItemId and change tracking, so the
    Mac's and the phone's calendar both lose it. MessageDisposition: SendOnly mails the
    cancellation, SendAndSaveCopy mails it and files the MeetingCancellation in Sent Items.
    SaveOnly (a cancellation kept as a draft, the meeting not cancelled until it is sent) is not
    built, and is refused rather than answered by cancelling the meeting after all.
    """
    if disposition == "SaveOnly":
        return response_message("CreateItem", "Error", "ErrorInvalidArgument", "<m:Items/>")
    meeting = item_for_item_id(ctx.session, ctx.mailbox, _reference_item_id(element))
    if meeting is None:
        return response_message(
            "CreateItem", "Error", item_id_error(_reference_item_id(element)), "<m:Items/>"
        )
    if not is_organizer_meeting(meeting):
        return response_message("CreateItem", "Error", "ErrorCalendarIsNotOrganizer", "<m:Items/>")
    cancel_meeting(ctx.session, ctx.mailbox, meeting, save_copy=disposition == "SendAndSaveCopy")
    deleted = folder_by_role(ctx.session, meeting.mailbox_id, SpecialFolder.DELETED)
    if deleted is not None and not folder_within(ctx.session, meeting.folder, deleted):
        move_item(ctx.session, meeting, deleted, assign_new_mid=True)
    return response_message("CreateItem", "Success", "NoError", "<m:Items/>")


def _cancelled_days(cancellation: Item) -> list[DayName]:
    """The occurrences a cancellation message names; none for one of the whole meeting."""
    first = DayName.of(cancellation)
    if first is None:
        return []
    several = next(
        (p.value_text for p in cancellation.properties if p.prop_key == CANCELLED_DAYS_KEY), None
    )
    return [replace(first, instance=named) for named in several.split(",")] if several else [first]


def _remove_item(ctx: EwsContext, element: Element) -> str:
    """Apply one t:RemoveItem ([MS-OXWSMTGS] 2.2.4.26): the way a client clears a received meeting
    cancellation. The cancelled meeting leaves the calendar (moved to Deleted Items, so it stays
    recoverable) and the cancellation message leaves the Inbox the same way; a cancellation of one
    occurrence only retires the message (the series stays, with the occurrence already gone) --
    unless the owner was invited to that day alone, which is then the cancelled meeting. A meeting
    that is no longer cancelled, because its owner was invited to it again, stays.
    Anything but a meeting cancellation is ErrorInvalidItemForOperationRemoveItem."""
    cancellation = item_for_item_id(ctx.session, ctx.mailbox, _reference_item_id(element))
    if cancellation is None:
        return response_message(
            "CreateItem", "Error", item_id_error(_reference_item_id(element)), "<m:Items/>"
        )
    if not cancellation.message_class.startswith(MEETING_CANCELLATION_CLASS):
        return response_message(
            "CreateItem", "Error", "ErrorInvalidItemForOperationRemoveItem", "<m:Items/>"
        )
    deleted = folder_by_role(ctx.session, ctx.mailbox.id, SpecialFolder.DELETED)
    calendar = folder_by_role(ctx.session, ctx.mailbox.id, SpecialFolder.CALENDAR)
    uid = calendar_prop(cancellation, "UID")
    if deleted is not None and calendar is not None and uid:
        held = meetings_by_uid(ctx.session, calendar, uid)
        # Never the organizer's own meeting (a cancellation that looped back is not theirs), nor
        # one that is on again: only what is cancelled goes. A cancellation of one or a few days
        # leaves the series; one of the series takes the days along that were held without it.
        cancelled = [
            copy
            for copy in held
            if not is_organizer_meeting(copy) and meeting_status(copy) & CANCELLED_BIT
        ]
        days = _cancelled_days(cancellation)
        if days:
            named = [existing_appointment(ctx.session, calendar, uid, day) for day in days]
            cancelled = [copy for copy in cancelled if copy in named and not repeats(copy)]
        for copy in cancelled:
            move_item(ctx.session, copy, deleted)
    if not cancellation.is_read:
        update_item(ctx.session, cancellation, is_read=True)
    if deleted is not None:
        move_item(ctx.session, cancellation, deleted)
    return response_message("CreateItem", "Success", "NoError", "<m:Items/>")


def _suppress_read_receipt(ctx: EwsContext, element: Element) -> str:
    """Apply one t:SuppressReadReceipt: the answer to "do not send a read receipt for this
    message". The server never sends read receipts, so there is nothing to suppress -- but the
    message must exist and be one."""
    message = item_for_item_id(ctx.session, ctx.mailbox, _reference_item_id(element))
    if message is None:
        return response_message(
            "CreateItem", "Error", item_id_error(_reference_item_id(element)), "<m:Items/>"
        )
    if not is_message_class(message.message_class):
        return response_message("CreateItem", "Error", "ErrorInvalidReferenceItem", "<m:Items/>")
    return response_message("CreateItem", "Success", "NoError", "<m:Items/>")


#: The verb each message response object leaves on the message it answers: once the answer went
#: out, the message shows replied / forwarded, on every device that syncs it
#: (PidTagLastVerbExecuted, [MS-OXOMSG] 2.2.1.14).
_RESPONSE_VERBS = {
    "ReplyToItem": replystate.REPLY_TO_SENDER,
    "ReplyAllToItem": replystate.REPLY_TO_ALL,
    "ForwardItem": replystate.FORWARD,
}


#: t:Message children that round-trip as ItemProperty scalars — the receipt/
#: response flags (booleans) and References — keyed for :mod:`..serializers`.
_MESSAGE_FLAG_PROPS = (
    ("IsReadReceiptRequested", MSG_READ_RECEIPT),
    ("IsDeliveryReceiptRequested", MSG_DELIVERY_RECEIPT),
    ("IsResponseRequested", MSG_RESPONSE_REQUESTED),
)


def _mailbox_recipients(message: Element, tag: str, kind: RecipientType) -> list[Recipient]:
    """Recipient rows for a t:Message recipient list (BccRecipients / ReplyTo)."""
    node = first_child(message, tag)
    rows: list[Recipient] = []
    for child in node if node is not None else ():
        if local_name(child.tag) != "Mailbox":
            continue
        email_el = first_child(child, "EmailAddress")
        address = (email_el.text or "").strip() if email_el is not None else ""
        if not address or HEADER_BREAKS.search(address):
            continue
        name_el = first_child(child, "Name")
        rows.append(
            Recipient(
                recipient_type=kind,
                email_address=address,
                display_name=_header_name(name_el.text or "") if name_el is not None else "",
            )
        )
    return rows


def _enrich_message(message: Element, item: Item, *, sent_copy: bool = False) -> None:
    """Attach the MessageType fields the composed MIME does not carry: BccRecipients
    and ReplyTo (as recipient rows) plus References and the receipt/response flags
    (as stored properties), so a t:Message round-trips over Create -> GetItem."""
    if first_child(message, "MimeContent") is not None:
        # The elements beside a t:MimeContent are properties of the item next to the MIME's own:
        # a To / Cc the MIME's headers do not name is still a recipient (the Bcc ones are below).
        listed = {(r.recipient_type, (r.email_address or "").casefold()) for r in item.recipients}
        for tag, kind in (("ToRecipients", RecipientType.TO), ("CcRecipients", RecipientType.CC)):
            for row in _mailbox_recipients(message, tag, kind):
                other = RecipientType.CC if kind == RecipientType.TO else RecipientType.TO
                held = (kind, (row.email_address or "").casefold()) in listed or (
                    other,
                    (row.email_address or "").casefold(),
                ) in listed
                if not held:
                    item.recipients.append(row)
                    listed.add((kind, (row.email_address or "").casefold()))
    item.recipients.extend(_mailbox_recipients(message, "BccRecipients", RecipientType.BCC))
    # A structured message's ReplyTo is written into its composed MIME as the Reply-To header
    # (:func:`_compose_mime`), so delivery has already stored the rows; adding the element's
    # again would double every address. Only a message whose MIME names no Reply-To (a
    # t:MimeContent without the header, next to a t:ReplyTo element) takes them from the element.
    if not any(r.recipient_type == RecipientType.REPLY_TO for r in item.recipients):
        item.recipients.extend(_mailbox_recipients(message, "ReplyTo", RecipientType.REPLY_TO))
    # t:IsRead is a client-settable MessageType flag (the shared Item.is_read),
    # so a message created with IsRead=true reads back as read ([MS-OXWSMSG] R61).
    is_read = first_child(message, "IsRead")
    if is_read is not None and is_read.text:
        item.is_read = is_read.text.strip().lower() == "true"
    references = first_child(message, "References")
    if references is not None and references.text:
        item.properties.append(
            ItemProperty(
                prop_key=MSG_REFERENCES,
                prop_type=fieldmaps.PT_UNICODE,
                value_text=references.text.strip(),
            )
        )
    for tag, key in _MESSAGE_FLAG_PROPS:
        flag = first_child(message, tag)
        if flag is not None and flag.text:
            item.properties.append(
                ItemProperty(
                    prop_key=key,
                    prop_type=fieldmaps.PT_UNICODE,
                    value_text=flag.text.strip().lower(),
                )
            )
    # What the client stated about the message (Importance, Sensitivity, InReplyTo) is stored as
    # the client's own words, so it reads back as written and a later recompose keeps it; the
    # composed MIME carries the same in its headers.
    for tag, key in (
        ("Importance", MSG_IMPORTANCE),
        ("Sensitivity", MSG_SENSITIVITY),
        ("InReplyTo", MSG_IN_REPLY_TO),
    ):
        text = _element_text(message, tag)
        if text:
            item.properties.append(
                ItemProperty(prop_key=key, prop_type=fieldmaps.PT_UNICODE, value_text=text)
            )
    _store_message_properties(message, item, sent_copy=sent_copy)


def _keep_blind_recipients(parsed: ParsedMessage, item: Item) -> None:
    """A saved message's Bcc recipients are rows ([MS-OXWSMSG] BccRecipients), whichever way they
    arrived: ready-made MIME names them in its ``Bcc`` header, and ``deliver`` stores only the
    To/Cc ones -- without this row a structured client could neither see nor remove the blind
    recipient. The header's Bcc addresses (``parsed``: the reading of the very bytes the item was
    made from) join the ones the ``t:BccRecipients`` element already gave (a t:MimeContent with a
    Bcc header AND a t:BccRecipients beside it names both), each once."""
    held = {
        (r.email_address or "").casefold()
        for r in item.recipients
        if r.recipient_type == RecipientType.BCC
    }
    for address in parsed.bcc:
        if HEADER_BREAKS.search(address.address) or address.address.casefold() in held:
            continue
        held.add(address.address.casefold())
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.BCC,
                email_address=address.address,
                display_name=_header_name(address.name or ""),
            )
        )


def _adopt_rows(ctx: EwsContext, rows: list[Attachment], item: Item) -> None:
    """A structured t:Message's t:Attachments are the item's attachment rows, exactly as sent.

    Delivery re-derives rows from the MIME it was just handed, which has no Content-Location (and
    numbers them by MIME order): the client's attachments are authoritative, so they replace
    those, ordinals 0.. in the order sent. ``rows`` are the ones decoded when the MIME was composed
    (:func:`_compose_mime`), each used once.
    """
    for existing in list(item.attachments):
        item.attachments.remove(existing)
    ctx.session.flush()
    for ordinal, row in enumerate(rows):
        row.attach_number = ordinal
        item.attachments.append(row)


def _extended_field_uris(message: Element) -> list[tuple[Element, ExtendedFieldURI | None]]:
    """(ExtendedProperty element, parsed URI or None-if-invalid) for each t:ExtendedProperty."""
    result: list[tuple[Element, ExtendedFieldURI | None]] = []
    for child in message:
        if local_name(child.tag) != "ExtendedProperty":
            continue
        field_uri = first_child(child, "ExtendedFieldURI")
        result.append((child, parse_field_uri(field_uri) if field_uri is not None else None))
    return result


def has_invalid_extended_property(message: Element) -> bool:
    """True iff any t:ExtendedProperty carries a conflicting ExtendedFieldURI."""
    return any(uri is None for _element, uri in _extended_field_uris(message))


def _accumulate_flag(accumulated: dict[str, str], flag_json: str | None) -> None:
    """Fold a flag projection into the accumulator: a bag sets FLAG_KEY, a clear
    (None) drops any flag accumulated so far — document-order last wins."""
    if flag_json is not None:
        accumulated[FLAG_KEY] = flag_json
    else:
        accumulated.pop(FLAG_KEY, None)


def _message_flags_of(element: Element) -> int | None:
    """The PidTagMessageFlags a CreateItem carries (the last t:ExtendedProperty naming 0x0E07 with
    a readable value), or None when it carries none. A value that is no integer is ignored, as if
    the property were absent (:func:`_bad_message_flags`)."""
    flags: int | None = None
    for child, uri in _extended_field_uris(element):
        if uri is not None and is_message_flags_uri(uri):
            parsed = parse_message_flags(read_value(child))
            if parsed is not None:
                flags = parsed
    return flags


def _bad_message_flags(element: Element) -> bool:
    """True iff a t:ExtendedProperty names 0x0E07 with a value that is no integer. CreateItem
    ignores it (a refusal would fail a send over a harmless property); UpdateItem refuses it."""
    return any(
        uri is not None
        and is_message_flags_uri(uri)
        and parse_message_flags(read_value(child)) is None
        for child, uri in _extended_field_uris(element)
    )


def _apply_flags_read(element: Element, item: Item, *, keep_read: bool = False) -> None:
    """mfRead of the 0x0E07 a CreateItem carries sets the item's read flag, unless

    * an explicit t:IsRead is there: it wins over mfRead whichever comes first (UpdateItem, which
      applies its directives in order, lets the last one win instead);
    * ``keep_read``: the message is the copy a send files, or sits in Sent Items -- what the user
      sent is read by definition (delivery makes it so), whatever flags the client wrote."""
    if _bad_message_flags(element):
        logger.info("EWS CreateItem ignored a PidTagMessageFlags value that is not an integer")
    flags = _message_flags_of(element)
    if flags is None or keep_read:
        return
    explicit = first_child(element, "IsRead")
    if explicit is not None and explicit.text and explicit.text.strip():
        return
    item.is_read = bool(flags & MF_READ)


def _store_extended_properties(element: Element, item: Item) -> None:
    """Persist the valid t:ExtendedProperty children of a new Contact/Task/CalendarItem/... as
    plain extended-property rows (the message bridges -- the 0x1090 flag tag, t:Flag -- are
    :func:`_store_message_properties`'s). Last write wins for a repeated URI. A note keeps the rows
    macOS Notes sends (colour, size, position) like any other item."""
    stored: dict[str, str | None] = {}
    for child in element:
        if local_name(child.tag) != "ExtendedProperty":
            continue
        field_uri = first_child(child, "ExtendedFieldURI")
        uri = parse_field_uri(field_uri) if field_uri is not None else None
        if uri is not None and is_message_flags_uri(uri):  # computed; mfRead sets the read flag
            continue
        if uri is not None and not is_entry_id_uri(uri):  # PidTagEntryId is computed, not stored
            stored[store_key(uri)] = read_value(child)
    _apply_flags_read(element, item)
    if stored:
        fieldmaps.apply_property_changes(item, stored)


def _store_message_properties(message: Element, item: Item, *, sent_copy: bool = False) -> None:
    """Persist the valid t:ExtendedProperty rows plus any t:Flag and t:Categories on the message.

    Children are walked in document order into ONE ``{prop_key: value}`` dict
    (last write wins) before rows are appended, so duplicate keys — two same-URI
    ExtendedProperty children, or a t:Flag colliding with a projected
    PidTagFlagStatus tag — collapse to a single row instead of tripping the
    ``UNIQUE(item_id, prop_key)`` constraint. A recognized 0x1090 tag projects
    onto FLAG_KEY (its digit IS the EAS Status) rather than a raw xprop row, and
    a t:Flag with a valid FlagStatus does likewise (a draft created flagged); a
    clearing value drops any accumulated flag, and an unusable FlagStatus is
    dropped rather than faulting the compose.
    """
    accumulated: dict[str, str] = {}
    for child in message:
        tag = local_name(child.tag)
        if tag == "ExtendedProperty":
            field_uri = first_child(child, "ExtendedFieldURI")
            uri = parse_field_uri(field_uri) if field_uri is not None else None
            if uri is None or is_entry_id_uri(uri):  # PidTagEntryId is computed, not stored
                continue
            if is_message_flags_uri(uri):  # computed; mfRead sets the read flag, nothing is stored
                continue
            if fieldmaps.is_flag_status_uri(uri):
                _accumulate_flag(
                    accumulated, fieldmaps.flag_status_from_tag(read_value(child), None)
                )
            else:
                accumulated[store_key(uri)] = read_value(child)
        elif tag == "Flag":
            try:
                flag_json = fieldmaps.flag_from_ews(child, None)
            except fieldmaps.InvalidFieldValueError:
                flag_json = None
            _accumulate_flag(accumulated, flag_json)
        elif tag == "Categories":
            names_json = fieldmaps.strings_json(child)
            if names_json is not None:
                accumulated[fieldmaps.MESSAGE_CATEGORIES_KEY] = names_json
    in_sent = item.folder is not None and item.folder.special_role == SpecialFolder.SENT.value
    _apply_flags_read(message, item, keep_read=sent_copy or in_sent)
    changes: dict[str, str | None] = dict(accumulated)
    replystate.stamp_client_verb(item, changes)
    fieldmaps.apply_property_changes(item, changes)


# --------------------------------------------------------------------------- #
# The three phases of a message item and of a response object (see the module docstring)
# --------------------------------------------------------------------------- #


class _Kind(enum.Enum):
    """What one child of ``m:Items`` is (:func:`_classify`)."""

    DISPOSITION_REQUIRED = enum.auto()  # a response object, and the request has no disposition
    MEETING_RESPONSE = enum.auto()  # AcceptItem / TentativelyAcceptItem / DeclineItem
    PROPOSE_NEW_TIME = enum.auto()
    CANCEL_CALENDAR_ITEM = enum.auto()
    SMART_RESPONSE = enum.auto()  # ReplyToItem / ReplyAllToItem / ForwardItem
    REMOVE_ITEM = enum.auto()
    SUPPRESS_READ_RECEIPT = enum.auto()
    OBJECT_TYPE_CHANGED = enum.auto()
    READ_ONLY_FIELD = enum.auto()
    INVALID_EXTENDED_PROPERTY = enum.auto()
    PIM_ITEM = enum.auto()  # a contact, task, appointment, note ...
    INVALID_CHOICE = enum.auto()  # an Importance or Sensitivity outside its enumeration
    MESSAGE = enum.auto()  # a message to save and/or send


@dataclass(frozen=True, slots=True)
class _Class:
    """The kind of a child of ``m:Items``, its element name, and for a read-only field (the log
    names it) the field."""

    kind: _Kind
    name: str
    field: str = ""


def _classify(request: Element, child: Element) -> _Class:
    """What one child of ``m:Items`` is: the first of the checks the handler has always made, in
    their order, that holds. The one place that decides it -- the handler answers by it, and the
    read step takes the :attr:`_Kind.MESSAGE` children to prepare -- so the two cannot disagree."""
    name = local_name(child.tag)
    if name in _RESPONSE_OBJECT_ELEMENTS and "MessageDisposition" not in request.attrib:
        return _Class(_Kind.DISPOSITION_REQUIRED, name)
    if name in _RESPONSE_OBJECTS:
        return _Class(_Kind.MEETING_RESPONSE, name)
    if name == "ProposeNewTime":
        return _Class(_Kind.PROPOSE_NEW_TIME, name)
    if name == "CancelCalendarItem":
        return _Class(_Kind.CANCEL_CALENDAR_ITEM, name)
    if name in RESPONSE_ELEMENTS:
        return _Class(_Kind.SMART_RESPONSE, name)
    if name == "RemoveItem":
        return _Class(_Kind.REMOVE_ITEM, name)
    if name == "SuppressReadReceipt":
        return _Class(_Kind.SUPPRESS_READ_RECEIPT, name)
    if _object_type_changed(name, child):
        return _Class(_Kind.OBJECT_TYPE_CHANGED, name)
    read_only = _read_only_child(name, child)
    if read_only is not None:
        return _Class(_Kind.READ_ONLY_FIELD, name, read_only)
    if has_invalid_extended_property(child):
        return _Class(_Kind.INVALID_EXTENDED_PROPERTY, name)
    if not _is_message_shaped(name, child):
        return _Class(_Kind.PIM_ITEM, name)
    if _invalid_message_choice(child) is not None:
        return _Class(_Kind.INVALID_CHOICE, name)
    return _Class(_Kind.MESSAGE, name)


def _message_children(request: Element) -> list[tuple[int, Element]]:
    """The message items of the request with their positions among ALL the children of
    ``m:Items``: the key a prepared message is found by."""
    items_node = first_child(request, "Items")
    return [
        (position, child)
        for position, child in enumerate(items_node if items_node is not None else ())
        if _classify(request, child).kind is _Kind.MESSAGE
    ]


def _response_children(request: Element) -> list[tuple[int, Element, str]]:
    """The response objects of the request (``(position, element, name)``): the children that
    :func:`_classify` calls :attr:`_Kind.SMART_RESPONSE`."""
    items_node = first_child(request, "Items")
    found = []
    for position, child in enumerate(items_node if items_node is not None else ()):
        what = _classify(request, child)
        if what.kind is _Kind.SMART_RESPONSE:
            found.append((position, child, what.name))
    return found


def _meeting_response_children(request: Element) -> list[tuple[int, Element, str]]:
    """The meeting responses of the request (``(position, element, name)``): the children that
    :func:`_classify` calls :attr:`_Kind.MEETING_RESPONSE`. The REPLY of one is prepared when it
    carries a text of the responder's, or says a large title and place
    (:func:`_meeting_replies` judges); the others have none to prepare."""
    items_node = first_child(request, "Items")
    found = []
    for position, child in enumerate(items_node if items_node is not None else ()):
        what = _classify(request, child)
        if what.kind is _Kind.MEETING_RESPONSE:
            found.append((position, child, what.name))
    return found


#: How much of a t:MimeContent's base64 text the read step decodes to find the recipients named in
#: the MIME's header block: 128 KiB of text is 96 KiB of MIME, many times the few KiB a header block
#: is. A block that runs past it is not read (the compute step refuses one over the limit, or reads
#: it whole).
_HEAD_TEXT_CHARS = 128 * 1024


def _mime_head(text: str) -> bytes | None:
    """The header block of the MIME that t:MimeContent ``text`` holds, decoded from the first
    :data:`_HEAD_TEXT_CHARS` characters alone (the decoding of the whole message is the compute
    step's). None when the block does not end inside them or the text cannot be decoded there: the
    caller then assumes the worst."""
    compact = "".join(text[:_HEAD_TEXT_CHARS].split())
    try:
        raw = base64.b64decode(compact[: len(compact) // 4 * 4])
    except ValueError:
        return None
    if len(text) > _HEAD_TEXT_CHARS and b"\r\n\r\n" not in raw and b"\n\n" not in raw:
        return None
    # (the block as the commit reads it, once :func:`_decode_mime_content` has written it as the
    # parser reads it; a line that ends the block for the parser, or
    # that it skips, names no recipient here either)
    return header_section(straighten_head(raw))


def _wire_size(message: Element, *, structured: bool) -> int:
    """About how many bytes the message will be, from the text of the request: a t:MimeContent is
    base64 (three bytes to four characters), and a structured message is its body and its
    attachments, which are base64 in the message as they are in the request. What its large-send
    slot is sized by, before any of it is decoded.

    Reading the text of a t:MimeContent is what joins the pieces the XML parser delivered it in
    (``Element.text`` is the one way to it): 1.33 x the message again, for the moment of the join,
    with the request body already gone, so the join is the most the intake holds (2.67 x). The
    text then stays, as one string, until the message has been decoded
    (:func:`_decode_mime_content`). Not joining it here would move the join, not remove it: only
    decoding the base64 while the XML is parsed would."""
    if not structured:
        mime = first_child(message, "MimeContent")
        return len(mime.text or "") * 3 // 4 if mime is not None else 0
    body = first_child(message, "Body")
    size = len(body.text or "") if body is not None else 0
    attachments = first_child(message, "Attachments")
    for attachment in attachments if attachments is not None else ():
        content = first_child(attachment, "Content")
        size += len(content.text or "") if content is not None else 0
    return size


def _any_local_recipient(session: Session, message: Element, structured: bool) -> bool:
    """Whether a recipient of the message has a mailbox here: the elements' addresses, and for a
    t:MimeContent those its header block names too. Only a guess, made from the header block alone
    and by reading, and True when in doubt: the compute step uses it to read the wire copy in
    advance when a copy of it will be stored; the commit does not depend on it (it works out who is
    local itself, and reads the message then if the guess was wrong)."""
    candidates = _envelope_addresses(message)
    if not structured:
        mime = first_child(message, "MimeContent")
        head = _mime_head(mime.text or "") if mime is not None else None
        try:
            named = _header_recipients(head) if head is not None else None
        except Exception:  # noqa: BLE001 - a guess: the compute step meets a message it cannot read
            named = None
        if named is None:
            return True
        candidates = _union_addresses(named, candidates)
    return any(user_by_address(session, address) is not None for address in candidates)


@dataclass(frozen=True, slots=True)
class _Item:
    """One message item as the read step found it: where it is among the children of ``m:Items``,
    its element (the request is in memory already), about how large it is, whether a recipient
    is local, and where what decoding its t:MimeContent came to is kept (:class:`_Mime`)."""

    position: int
    element: Element
    size: int
    local: bool
    mime: _Mime = field(default_factory=_Mime, compare=False)


#: How many bytes of response objects one request has prepared together before its transaction
#: opens: the first always, a later one only while all together stay under this (SendItem's rule
#: for its drafts, :data:`~pyexchangeserver.ews.operations.senditem.PREPARED_TOGETHER_BYTES`, and
#: for the same reason: a request may name as many messages as the mailbox holds, each as large as
#: the server takes, and read and prepared all at once they would be many times what one send
#: costs). The others are prepared one at a time inside the transaction, when their turn comes, as
#: every response object was before this was split. No client sends more than one response object
#: in a request.
PREPARED_TOGETHER_BYTES = HUGE_SEND_BYTES


@dataclass(frozen=True, slots=True)
class _Response:
    """One response object (t:ReplyToItem, t:ReplyAllToItem, t:ForwardItem) as the read step found
    it: where it is among the children of ``m:Items``, its element, ``name``, the ``reference`` it
    names (the Id of its t:ReferenceItemId) and the row ``source_id`` of the message that reference
    names (None: it names none). ``size`` is about how large the response will be (what the
    request's large-send slot is sized by) and ``in_advance`` whether it is prepared before the
    transaction (:data:`PREPARED_TOGETHER_BYTES`).

    The load step adds ``source``, the message as it stood (None: it is gone, and the transaction
    answers as it does for a message that was never there), and ``local``, whether a recipient
    of the response has a mailbox here, which tells the compute step to read the wire copy in
    advance."""

    position: int
    element: Element
    name: str
    reference: str
    source_id: int | None
    size: int
    in_advance: bool
    local: bool = False
    source: ResponseSource | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class _MeetingReply:
    """The REPLY of one meeting response (t:AcceptItem, t:TentativelyAcceptItem, t:DeclineItem) as
    the read step found it: where the response is among the children of ``m:Items``, what the REPLY
    is made of apart from the responder's text (``facts``), the text as it was written (``text``,
    and whether its t:Body is HTML), how large it is (``size``: its memory, what the request's
    large-send slot is sized by) and whether a copy of the message will be stored here
    (``stored``), which is whether it is read once it is made."""

    position: int
    facts: ReplyFacts
    text: str
    html: bool
    size: int
    stored: bool


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found, for a request with message items, response objects or meeting
    responses: all the compute step needs, and all the commit checks again.

    ``saved_folder_id`` is the id of the folder ``m:SavedItemFolderId`` names (None: it names none),
    ``identity`` who the caller is for the identity gate, ``config`` where the header limits come
    from, ``items`` the message items by position and ``responses`` the response objects (with
    ``own``, the caller's own addresses, which a reply leaves out of what it implies) and
    ``meeting_replies`` the REPLYs of the meeting responses that carry a text."""

    disposition: str
    saved_folder_id: int | None
    identity: EwsSendIdentity
    config: Config | None
    items: tuple[_Item, ...]
    responses: tuple[_Response, ...] = ()
    own: frozenset[str] = frozenset()
    meeting_replies: tuple[_MeetingReply, ...] = ()


@dataclass(frozen=True, slots=True)
class _Ready:
    """A message item made ready to store, or the answer it ends in: ``refusal`` is the response
    code reached without a send (where the handler has always reached it), else ``raw`` is the
    message as it is filed (gated and, for a send, stamped), ``submission`` the send made ready
    (None for a save), ``reading`` the reading of ``raw`` that its copy is stored from (None for a
    SendOnly, which files none) and ``attachments`` the rows of a structured message's file
    attachments, decoded once (None: it names none)."""

    refusal: str | None = None
    raw: bytes | None = None
    submission: PreparedSubmission | None = None
    reading: PreparedDelivery | None = None
    attachments: list[Attachment] | None = None


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`: one :class:`_Ready` per message item, by
    position, and one per response object that was prepared in advance and found its message
    (``responses``; the commit takes each out as it stores it), and the REPLY of each meeting
    response that carries a text (``replies``, taken out the same way)."""

    facts: _Facts
    items: dict[int, _Ready]
    responses: dict[int, _Ready] = field(default_factory=dict)
    replies: dict[int, PreparedReply] = field(default_factory=dict)


def _message_items(
    session: Session,
    children: list[tuple[int, Element]],
    disposition: str,
    *,
    guess: bool,
    earlier: Mapping[int, _Item] | None = None,
) -> tuple[_Item, ...]:
    """The :class:`_Item` of each message child. ``guess``: look for a local recipient (a send's
    read step does; a message prepared inside the transaction reads the wire copy when the commit
    finds one, which is exactly when it is needed).

    ``earlier`` are the items of the first preparation, by position, when a message is prepared
    again: its size and the decode of its t:MimeContent are those of the first (the element's text
    went when it was decoded: :class:`_Mime`)."""
    items = []
    for position, element in children:
        before = earlier.get(position) if earlier is not None else None
        structured = first_child(element, "MimeContent") is None
        local = (
            guess
            and disposition != "SaveOnly"
            and _any_local_recipient(session, element, structured)
        )
        if before is not None:
            items.append(_Item(position, element, before.size, local, before.mime))
        else:
            size = _wire_size(element, structured=structured)
            items.append(_Item(position, element, size, local))
    return tuple(items)


def _read_step(rc: EwsReadContext) -> _Facts | None:
    """The transport's READ: the facts of a request with message items to prepare. Reads only
    (cheap queries and header-block parses), so ``rc.session`` may be read-only.

    A request the handler answers by itself has nothing prepared (None): a disposition or
    invitation value outside its enumeration, a saved folder that does not resolve (a standard
    folder real clients make on first use is made by the write phase, which resolves it again), and
    a request with no message item in it. The handler gives the same answer it always did.
    """
    request = rc.request
    disposition = request.get("MessageDisposition", "SaveOnly")
    if disposition not in _DISPOSITIONS:
        return None
    if request.get("SendMeetingInvitations", "SendToNone") not in _SEND_INVITATIONS:
        return None
    present, folder = saved_folder_of(
        request, rc.session, rc.mailbox, rc.access, create_on_demand=False
    )
    if present and folder is None:
        return None
    children = _message_children(request)
    answers = _response_children(request)
    meetings = _meeting_response_children(request)
    if not children and not answers and not meetings:
        return None
    items = _message_items(rc.session, children, disposition, guess=True)
    responses = _responses(rc.session, rc.mailbox, answers, together=sum(i.size for i in items))
    together = sum(i.size for i in items) + sum(r.size for r in responses if r.in_advance)
    replies = _meeting_replies(rc.session, rc.mailbox, disposition, meetings, together=together)
    if not children and not answers and not replies:
        return None  # (nothing worth preparing: the handler answers the meeting responses itself)
    return _Facts(
        disposition=disposition,
        saved_folder_id=folder.id if folder is not None else None,
        identity=read_send_identity(rc.access),
        config=rc.config,
        items=items,
        responses=responses,
        own=own_addresses(rc.mailbox) if answers else frozenset(),
        meeting_replies=replies,
    )


def _meeting_replies(
    session: Session,
    mailbox: Mailbox,
    disposition: str,
    answers: list[tuple[int, Element, str]],
    *,
    together: int,
) -> tuple[_MeetingReply, ...]:
    """The :class:`_MeetingReply` of each meeting response whose answer mails or files a REPLY
    that carries the responder's text -- or whose REPLY, with none, says a title and a place that
    come to :data:`~pyexchangeserver.meetings.LARGE_REPLY_FACTS` characters or more (they are the
    organizer's, and bounded by nothing but the message that carried them) -- and what each REPLY
    is made of apart from the text.

    Each response is judged as :func:`_respond_to_meeting` judges it, with the same reads (the
    message it names, what an answer to it may be, the proposed time, the occurrence), so that what
    is prepared is what the transaction will ask for; one it answers with an error, or whose REPLY
    has no one to go to, is left to it. (A text is the one part of a REPLY that has no bound of its
    own but the request's: the rest is the meeting as the invitation stored it, which is small
    unless its organizer made it large.)

    The REPLYs are prepared one after another while their texts, with what the request has prepared
    in advance already (``together``), stay within :data:`PREPARED_TOGETHER_BYTES`; the first
    is always prepared. A later one is composed by the transaction, as it always was."""
    found = []
    for position, element, name in answers:
        source = _comment_source(element)
        try:
            facts = _meeting_reply_facts(session, mailbox, disposition, element, name)
        except Exception:  # noqa: BLE001 - a guess: the transaction meets what it cannot read
            continue  # (it answers as it always did: a response is never made an error here)
        if facts is None:
            continue
        if source is None:
            if reply_facts_size(facts) < LARGE_REPLY_FACTS:
                continue
            source = ("", False)
        text, html = source
        size = sys.getsizeof(text) + reply_facts_size(facts)
        if together > 0 and together + size > PREPARED_TOGETHER_BYTES:
            continue
        together += size
        # (a copy of the REPLY is filed unless it is only sent; it is also read when it is
        # delivered into an organizer's mailbox here)
        stored = disposition != "SendOnly" or reply_is_stored_here(session, facts)
        found.append(_MeetingReply(position, facts, text, html, size, stored))
    return tuple(found)


def _meeting_reply_facts(
    session: Session, mailbox: Mailbox, disposition: str, element: Element, name: str
) -> ReplyFacts | None:
    """What the REPLY of one meeting response is made of, read as :func:`_respond_to_meeting` reads
    it; None when that answers with an error, when the invitation names no organizer to answer, or
    when nothing is done with a REPLY (a SendOnly to an organizer who asked for no responses: it is
    not mailed and nowhere filed)."""
    ref = resolve_item_id(session, mailbox, None, _reference_item_id(element), Right.READ)
    request = ref.item
    if request is None:
        return None
    if answer_precheck(request, naming_occurrence=ref.occurrence is not None) is not None:
        return None
    if disposition == "SendOnly" and not reply_wanted(mailbox, request):
        return None
    try:
        _proposed_window(element)
    except fieldmaps.InvalidFieldValueError:
        return None
    occurrence = None
    if ref.occurrence is not None:
        instance = _occurrence_instance(ref.occurrence)
        if not is_recurring(request) or not names_an_occurrence(request, instance):
            return None
        occurrence = occurrence_to_answer(request, instance)
        if occurrence is None:
            return None
    return reply_facts(mailbox, request, _RESPONSE_OBJECTS[name].partstat, occurrence=occurrence)


def _responses(
    session: Session, mailbox: Mailbox, answers: list[tuple[int, Element, str]], *, together: int
) -> tuple[_Response, ...]:
    """The :class:`_Response` of each response object: the message it names is looked up (an
    indexed query) and weighed from its columns' lengths alone, nothing of it is read. ``together``
    is what the request has prepared in advance already (its message items): a response object
    is prepared in advance if nothing else is yet, or if it fits under
    :data:`PREPARED_TOGETHER_BYTES` with all that is."""
    prepared_any = together > 0
    found = []
    for position, element, name in answers:
        reference = _reference_item_id(element)
        source = item_for_item_id(session, mailbox, reference)
        if source is None:  # the transaction answers the error a reference to nothing is
            found.append(_Response(position, element, name, reference, None, 0, False))
            continue
        size = response_size(element, name, outgoing.draft_sizes(session, source.id))
        fits = not prepared_any or together + size <= PREPARED_TOGETHER_BYTES
        if fits:
            together += size
            prepared_any = True
        found.append(_Response(position, element, name, reference, source.id, size, fits))
    return tuple(found)


def _copy_reading(
    raw: bytes,
    submission: PreparedSubmission | None,
    reading: MessageReading | None = None,
    *,
    carry: bool = True,
) -> tuple[PreparedDelivery, PreparedSubmission | None]:
    """The reading of ``raw``, the bytes a copy is delivered from, and the submission to store.

    The copy is the client's MIME with its Bcc header, so unlike the local recipients' copies
    it is not the wire message; where the two are the very same bytes (no Bcc to strip, nothing to
    stamp, uniform line endings) one reading serves both. Where they are not, the copy is the same
    message as the wire message with another header block, and is read from the reading of the
    message: the client's, or that of the wire message when the first
    could not be shared with it (the line ends were made CRLF).

    Its message and files are hashed here with the rest of the reading, unless ``carry`` is False:
    a caller that is going to set the files aside hashes them
    when it has put them back, as it would otherwise keep them alive in the blobs it made."""
    wire_reading = submission.wire_reading if submission is not None else None
    if submission is None or submission.wire_mime != raw:
        other = wire_reading.reading if wire_reading is not None else None
        return (
            prepare_delivery(raw, reading=reading, fallback=other, carry=carry, like=wire_reading),
            submission,
        )
    if wire_reading is None:
        wire_reading = prepare_delivery(raw, reading=reading, mime=submission.wire)
        submission = replace(submission, wire_reading=wire_reading)
    return wire_reading, submission


#: A file of a reading is set aside (:func:`_set_aside`) from this size: what a small message
#: decodes does not pay for the hashing.
_ASIDE_BYTES = 64 * 1024

#: What identifies the bytes of a file: their length and a digest of them.
type _Fingerprint = tuple[int, bytes]


def _fingerprint(content: bytes) -> _Fingerprint:
    return len(content), hashlib.blake2b(content, digest_size=32).digest()


class _Aside:
    """The decoded files of a client's message, set aside while its wire copy is read and put back
    from that reading.

    A send that stores a copy of the client's message with LF line ends (the Sent copy of a
    SendAndSaveCopy keeps the client's Bcc header) reads two messages: that one, and the wire copy,
    which is CRLF and so a message of its own. Both readings decode the same photos. Each file is
    kept here as its row and what identifies its bytes (the length and a digest), and its content
    is let go of; once the wire copy is read, each gets the bytes of the file it has there, the very
    same ``bytes`` (a text file whose line ends the wire copy changed has none: the message is read
    again, in full, as it was read before this was done, for those only). The rows of the copy are
    made of the same files they always were, with the same bytes."""

    __slots__ = ("_files",)

    def __init__(self, files: list[tuple[ParsedAttachment, _Fingerprint]]) -> None:
        self._files = files

    def put_back(self, wire: PreparedDelivery | None, raw: bytes) -> None:
        """Give every file its bytes again: from the wire copy's reading ``wire`` (None: it was not
        read) where it has a file with them, else from a reading of ``raw`` in full."""
        sizes = {key[0] for _, key in self._files}
        donors = _contents(wire.parsed.attachments if wire is not None else (), sizes)
        lacking: list[tuple[ParsedAttachment, _Fingerprint]] = []
        for file, key in self._files:
            content = donors.get(key)
            if content is None:
                lacking.append((file, key))
            else:
                file.content = content
        if lacking:
            again = _contents(MessageReading.of(raw).parsed.attachments, sizes)
            for file, key in lacking:
                content = again.get(key)
                if content is None:
                    raise RuntimeError(
                        f"a file of {key[0]} bytes of the message cannot be put back"
                    )
                file.content = content


def _contents(files: Iterable[ParsedAttachment], sizes: set[int]) -> dict[_Fingerprint, bytes]:
    """The bytes of the ``files`` of one of ``sizes``, by what identifies them."""
    found: dict[_Fingerprint, bytes] = {}
    for file in files:
        if len(file.content) in sizes:
            found.setdefault(_fingerprint(file.content), file.content)
    return found


def _set_aside(copy: PreparedDelivery, reading: MessageReading) -> _Aside | None:
    """Set aside the large files of ``reading``, the client's message, which ``copy`` (made of it)
    holds as well: None where there is nothing to gain (no large file) or the copy holds files of
    its own (it was read in full, not from this reading)."""
    mine = {id(file) for file in reading.parsed.attachments}
    if any(id(file) not in mine for file in copy.parsed.attachments):
        return None
    files = [
        (file, _fingerprint(file.content))
        for file in reading.parsed.attachments
        if len(file.content) >= _ASIDE_BYTES
    ]
    for file, _key in files:
        file.content = b""
    return _Aside(files) if files else None


def _prepare_message(facts: _Facts, item: _Item) -> _Ready:
    """COMPUTE for one message item: the steps the handler has always taken, with no session, and
    the refusals they end in, in their order."""
    disposition, identity = facts.disposition, facts.identity
    message = item.element
    mime = first_child(message, "MimeContent")
    try:
        raw, attachments, reading = _raw_mime(identity, facts.config, message, item.mime)
        # A send disposition submits these bytes for relay, so the From they
        # carry — a raw t:MimeContent From bypasses the compose-path
        # send_identity gate entirely — is validated here too (closes the EWS
        # anti-spoof gap: [MS-ASCMD] 2.2.1.17, mirrored on the EWS surface).
        # SaveOnly is not a submit; a draft's From is validated when SendItem
        # later relays it.
        if raw is not None and disposition != "SaveOnly":
            if mime is not None:
                raw = _from_beside_mime(identity, message, raw)
            raw = gate_send_identity(identity, raw)
    except SendIdentityError:
        return _Ready(refusal="ErrorSendAsDenied")
    except _RefusedError as refused:
        return _Ready(refusal=refused.code)
    if raw is None:
        return _Ready(refusal="ErrorMimeContentInvalidBase64String")
    envelope = None
    if disposition != "SaveOnly":
        elements = _envelope_addresses(message)
        if mime is None:
            envelope = elements or None
            recipients = envelope or _header_recipients(raw)
        else:
            header = _header_recipients(raw)
            # Recipient elements beside t:MimeContent (macOS Mail 844 sends the blind ones ONLY
            # there, its MIME has no Bcc header) are recipients of the item as much as the
            # headers are: the envelope is both, each address once.
            envelope = _union_addresses(header, elements) if elements else None
            recipients = envelope or header
        if not recipients:
            # A send names someone to send to. ([MS-OXWSCDATA] ErrorMissingRecipients: "if the
            # CreateItem method is called with a message disposition that causes the message to be
            # sent, the ErrorInvalidRecipients response code will be generated.")
            return _Ready(refusal="ErrorInvalidRecipients")
    submission = None
    copy: PreparedDelivery | None = None
    if disposition != "SaveOnly":
        # A send's wire copy and its Sent copy must carry the same Message-ID, and submit() stamps
        # a missing Date/Message-ID on the wire copy only, so `raw` is stamped once up front.
        # SaveOnly drafts are left exactly as the client (or _compose_mime) wrote them: a draft has
        # no Date/Message-ID until it is sent.
        # A client's t:MimeContent is known by the Message-ID it wrote, by the message and by its
        # people (Mac Mail sends again a message it got no answer for):
        # taken here, BEFORE the stamp below, which is another one at every try. A message the
        # server composes from fields (no t:MimeContent) has no Message-ID of the client's.
        known_by = fingerprint_of(raw) if mime is not None else None
        raw = stamp_for_sender(raw, envelope_sender(identity, raw))
        # Only the message as it goes on is kept whole from here (see :class:`_Mime`).
        item.mime.settle(raw)
        if disposition == "SendOnly":
            # No Sent copy is asked for, so nothing after the preparation reads the client's
            # reading: it is HANDED over (as a draft's is),
            # and the preparation lets go of it before it reads the wire copy when it cannot
            # share it. A body with LF line ends cannot (the wire copy is CRLF): its reading stood
            # in this frame and in the memo through the reading of the wire copy, 0.7 x the message
            # more, 3.57 x at 8 MiB of photos. The memo lets go of it for such a body (a message
            # prepared again inside the transaction reads it again); a CRLF body's is shared with
            # the wire copy and stays.
            if reading is not None and not body_is_crlf(raw):
                item.mime.reading = None
            held = [reading]
            reading = None
            submission = prepare_submission(
                raw,
                sender=envelope_sender(identity, raw),
                recipients=envelope,
                read_wire_copy=item.local,
                reading=held.pop(),
                fingerprint=known_by,
            )
        else:
            aside = None
            if item.local and reading is not None and not body_is_crlf(raw):
                # The Sent copy keeps the client's message (LF line ends, with its Bcc header) and
                # the others are the wire copy, CRLF: two messages, read twice, and the readings
                # decode the same photos twice (0.7 x the message each), which stood beside the
                # two messages together, 3.58 x at 8 MiB of photos. The Sent copy's rows are made
                # of the client's reading now, and its files are set aside while the wire copy is
                # read, then put back from that reading. Its files are
                # hashed once they are back: a blob made of them
                # before would keep them alive through the reading of the wire copy.
                copy, _ = _copy_reading(raw, None, reading, carry=False)
                aside = _set_aside(copy, reading)
            submission = prepare_submission(
                raw,
                sender=envelope_sender(identity, raw),
                recipients=envelope,
                read_wire_copy=item.local,
                reading=reading,
                fingerprint=known_by,
            )
            if aside is not None:
                aside.put_back(submission.wire_reading, raw)
            if copy is not None:
                copy.carry(like=submission.wire_reading)  # (the same photos: hashed once)
    if disposition != "SendOnly" and copy is None:
        copy, submission = _copy_reading(raw, submission, reading)
    return _Ready(raw=raw, submission=submission, reading=copy, attachments=attachments)


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-send slot is taken by, from what the read step knows: its
    message items, the responses it will prepare in advance (weighed from their columns' lengths)
    and its meeting replies' texts, all held together. What the transport waits for the slot by, on
    the event loop, before the load step (``weigh``). The load step asks for the slot by this, and
    the compute step by the responses that were read (never more), so both find the thread inside
    the slot the transport has waited for."""
    todo = [r for r in facts.responses if r.in_advance and r.source_id is not None]
    return (
        sum(item.size for item in facts.items)
        + sum(r.size for r in todo)
        + sum(reply.size for reply in facts.meeting_replies)
    )


def _compute(facts: _Facts, held: ExitStack, *, wait: bool = True) -> _Prepared:
    """COMPUTE: everything that took the write lock for seconds, with no session at all.

    A request of 1 MiB or more (all its messages together: they are prepared, and held, together)
    takes its large-send slot before any of the work, entered on ``held`` so that it is let go only
    when the write transaction is over (:func:`_slot_size`; the transport has waited for it on the
    event loop, and this finds the thread inside it). ``wait`` is whether to wait for a slot where
    the thread is not inside one: a preparation made inside the transaction
    (:class:`_Messages`' second try) never does, since the transaction holds the write lock every
    other writer needs.
    """
    loaded = [response for response in facts.responses if response.source is not None]
    size = (
        sum(item.size for item in facts.items)
        + sum(response.size for response in loaded)
        + sum(reply.size for reply in facts.meeting_replies)
    )
    held.enter_context(large_message_slot(size, wait=wait))
    return _Prepared(
        facts,
        {item.position: _prepare_message(facts, item) for item in facts.items},
        {response.position: _prepare_response(facts, response) for response in loaded},
        {reply.position: _prepare_meeting_reply(reply) for reply in facts.meeting_replies},
    )


def _prepare_meeting_reply(reply: _MeetingReply) -> PreparedReply:
    """COMPUTE for one meeting response: the text made plain, and the REPLY composed and, when a
    copy of it will be stored here, read, with no session at all."""
    comment = _plain_comment(reply.text, html=reply.html)
    return prepare_reply(reply.facts, comment, read=reply.stored)


def _load_step(
    facts: _Facts, reader: sessionmaker[Session], held: ExitStack, *, wait: bool = True
) -> _Facts:
    """LOAD: the request takes its large-message slot, then reads the messages its response objects
    answer.

    A request with a response object prepared in advance takes its slot before it reads any of them,
    sized by everything it will hold (its message items and the responses it prepares:
    :func:`_slot_size`), and entered on ``held`` so that it is let go only when the write
    transaction is over. The transport has waited for it already, with no transaction open, on the
    event loop; each message is read by a short read-only session of its own, closed before the
    response is composed. A message that has gone since the read step is left unread: the write
    phase answers as it does for one that was never there. A request with none is not touched (its
    compute step takes its slot, as it always did).
    """
    todo = [r for r in facts.responses if r.in_advance and r.source_id is not None]
    if not todo:
        return facts
    held.enter_context(large_message_slot(_slot_size(facts), wait=wait))
    wanted = {r.position for r in todo}
    responses = []
    for response in facts.responses:
        if response.position not in wanted:
            responses.append(response)
            continue
        with reader() as session:
            item = session.get(Item, response.source_id)
            if item is None:
                responses.append(replace(response, in_advance=False))
                continue
            source = read_response_source(session, item, files=is_forward(response.name))
            local = facts.disposition != "SaveOnly" and _response_has_local_recipient(
                session, facts, response, source
            )
        responses.append(replace(response, source=source, local=local))
    return replace(facts, responses=tuple(responses))


def _response_has_local_recipient(
    session: Session, facts: _Facts, response: _Response, source: ResponseSource
) -> bool:
    """Whether a recipient of the response has a mailbox here: only a guess, made from the
    message's recipient rows and what the request lists, and True when in doubt. The compute step
    uses it to read the wire copy in advance when a copy of it will be stored; the commit does not
    depend on it (it works out who is local itself, and reads the message then if the guess was
    wrong)."""
    try:
        envelope = response_envelope(
            response.element, response.name, response_original(source), facts.own
        )
    except ResponseRefusedError:
        return False  # refused when it is composed: nothing is stored
    except Exception:  # noqa: BLE001 - a guess: the compute step meets what it cannot read
        return True
    return any(user_by_address(session, address) is not None for address in envelope)


def _load_step_in_transport(
    facts: _Facts, reader: sessionmaker[Session], held: ExitStack
) -> _Facts:
    """The transport's LOAD: before the write transaction opens. The transport has waited for the
    slot already (``weigh``), on the event loop, so the ask for it here passes under it."""
    return _load_step(facts, reader, held, wait=True)


def _client_files(element: Element) -> list[Attachment] | None:
    """The rows of the t:Attachments a response object carries itself (None: it carries none),
    decoded once. The saved copy has them for its attachments, in the order sent, in place of the
    ones its MIME gave it (:func:`_adopt_rows`), whatever the MIME says."""
    node = first_child(element, "Attachments")
    return file_attachments(node) if node is not None else None


def _prepare_response(facts: _Facts, response: _Response) -> _Ready:
    """COMPUTE for one response object: the steps the handler has always taken, with no session,
    and the refusals they end in, in their order: the message composed
    (:func:`~pyexchangeserver.ews.responses.build_response`: not a message, a From the caller may
    not assert, a recipient with no address), a send with nobody to send to, then the stamp, the
    wire bytes and the reading of the copy, as for a message item."""
    source = response.source
    assert source is not None, "the load step reads the message"
    disposition, identity = facts.disposition, facts.identity
    original = response_original(source)
    try:
        composed = build_response(
            identity.send_identity, facts.own, response.element, response.name, original
        )
    except ResponseRefusedError as refused:
        return _Ready(refusal=refused.code)
    except SendIdentityError:
        return _Ready(refusal="ErrorSendAsDenied")
    # The files are in the message now (a reply has none): their bytes go from the snapshot and the
    # item made of it, which the request's facts hold until the response has been stored.
    outgoing.let_go_of_bodies(source.draft, original)
    del original
    if disposition != "SaveOnly" and not composed.envelope:
        return _Ready(refusal="ErrorInvalidRecipients")
    envelope = composed.envelope or None
    # The message is in a list that is emptied for it, and nothing else holds it: it is one copy of
    # the message, and then one stamped copy of it (a stamp is a copy).
    held = [composed.raw]
    composed.raw = b""
    del composed
    raw = held.pop()
    submission = None
    if disposition != "SaveOnly":
        # A send's wire copy and its Sent copy must carry the same Message-ID, and the wire copy
        # stamps a missing Date/Message-ID on itself only, so `raw` is stamped once up front.
        # SaveOnly drafts are left exactly as composed: a draft has no Date/Message-ID until it is
        # sent.
        raw = stamp_for_sender(raw, envelope_sender(identity, raw))
        submission = prepare_submission(
            raw,
            sender=envelope_sender(identity, raw),
            recipients=envelope,
            read_wire_copy=response.local,
        )
    copy = None
    if disposition != "SendOnly":
        copy, submission = _copy_reading(raw, submission)
    return _Ready(
        raw=raw,
        submission=submission,
        reading=copy,
        attachments=_client_files(response.element),
    )


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """The transport's COMPUTE: before the write transaction opens, so it waits for its slot."""
    return _compute(facts, held, wait=True)


def _store(
    ctx: EwsContext,
    disposition: str,
    saved_folder: Folder | None,
    message: Element,
    ready: _Ready,
) -> str:
    """COMMIT for one message item: store what was prepared; return its
    m:CreateItemResponseMessage. Nothing is read, serialized or decoded here: the send is stored
    from its wire bytes, the copy from its reading, the blind recipients from that reading, the
    attachments from the rows decoded when the MIME was composed."""
    raw, reading = ready.raw, ready.reading
    assert raw is not None
    if disposition != "SaveOnly":
        assert ready.submission is not None
        try:
            commit_submission(ctx.session, ctx.mailbox, ready.submission, save_to_sent=False)
        except AlreadySentError:
            # The retry of a message that was sent already: answered
            # as the first send was, which carries no item id for SendOnly nor for SendAndSaveCopy
            # ([MS-OXWSMSG] 2.2.5.1), and nothing more is made: no copy is filed.
            return response_message("CreateItem", "Success", "NoError", "<m:Items/>")
        if disposition == "SendOnly":
            return response_message("CreateItem", "Success", "NoError", "<m:Items/>")
        copy_mailbox, role = sent_copy_mailbox(ctx, raw), SpecialFolder.SENT
    else:
        copy_mailbox, role = ctx.mailbox, SpecialFolder.DRAFTS
    assert reading is not None
    item = _file_item(
        ctx,
        copy_mailbox,
        saved_folder,
        message,
        ready,
        role=role,
        unsent=_saved_unsent(disposition, saved_folder, message),
        sent_copy=disposition != "SaveOnly",
    )
    if disposition == "SendAndSaveCopy":
        # The message was sent; its saved copy is filed but not handed back ([MS-OXWSMSG] 2.2.5.1
        # SendAndSaveCopy: "an item identifier is not returned"), as SendOnly's answer is.
        return response_message("CreateItem", "Success", "NoError", "<m:Items/>")
    items = f"<m:Items>{serialize_item(item, 'IdOnly')}</m:Items>"
    return response_message("CreateItem", "Success", "NoError", items)


def _saved_unsent(disposition: str, saved_folder: Folder | None, message: Element) -> bool:
    """Whether a SaveOnly message filed outside Drafts is still unsent (mfUnsent, [MS-OXCMSG]
    2.2.1.6): the client sets it until the first save, so a PidTagMessageFlags the request carries
    decides (macOS Mail files its Sent Items copy this way with 0x0E07 = 1: a sent message, not a
    draft); without one, any save outside Drafts counts as unsent."""
    if (
        disposition != "SaveOnly"
        or saved_folder is None
        or saved_folder.special_role == SpecialFolder.DRAFTS.value
    ):
        return False
    flags = _message_flags_of(message)
    return True if flags is None else bool(flags & MF_UNSENT)


def _file_item(
    ctx: EwsContext,
    mailbox: Mailbox,
    saved_folder: Folder | None,
    message: Element,
    ready: _Ready,
    *,
    role: SpecialFolder = SpecialFolder.DRAFTS,
    unsent: bool = False,
    sent_copy: bool = False,
) -> Item:
    """File the message ``ready`` made as an item of ``mailbox`` (in ``saved_folder``, or the
    folder of ``role``): what the client's own properties and its blind recipients add, and the
    rows of its file attachments. ``unsent``: it is a draft by MAPI's mfUnsent ([MS-OXWSCORE]
    2.2.4.24 IsDraft "an item has not been sent"), as one saved or held outside Drafts is."""
    reading = ready.reading
    assert reading is not None
    item = store_delivery(
        ctx.session, mailbox, reading, folder_role=role, folder=saved_folder, config=ctx.config
    )
    _enrich_message(message, item, sent_copy=sent_copy)
    _keep_blind_recipients(reading.parsed, item)
    if unsent:
        item.properties.append(
            ItemProperty(prop_key=MSG_UNSENT, prop_type=fieldmaps.PT_UNICODE, value_text="1")
        )
    if ready.attachments is not None:
        _adopt_rows(ctx, ready.attachments, item)
    ctx.session.flush()
    return item


def _held_already(ctx: EwsContext, outbox: Folder, message_ids: Sequence[str]) -> bool:
    """Whether a message with this Message-ID is held in the Outbox already (a client's retry).
    ``message_ids`` are the forms it may be stored in
    (:func:`~pyexchangeserver.smtp.duplicates.message_ids_of`)."""
    return (
        ctx.session.scalar(
            select(Item.id).where(
                Item.mailbox_id == ctx.mailbox.id,
                Item.folder_id == outbox.id,
                Item.internet_message_id.in_(message_ids),
            )
        )
        is not None
    )


class _Messages:
    """The message items of one CreateItem request, in its write transaction: finds what was
    prepared for each, checks that it still stands, prepares the message here when it does not (or
    when nothing was prepared), and stores it.

    Two things may have changed since the facts were read, and each is looked at again with the
    same cheap reads, once per request:

    * the caller's identity: an alias or a grant that came or went changes what From the gate lets
      through, and so what a message was refused or allowed as;
    * the saved folder: it must resolve to the folder it did (a folder that is gone is answered
      ErrorFolderNotFound at the top of the handler, before any message, as it always was).

    A message prepared again inside the transaction is what every message did before this was
    split, and nothing can change under it again: nothing else writes while the transaction holds
    the lock.
    """

    def __init__(
        self, ctx: EwsContext, disposition: str, saved_folder: Folder | None, held: ExitStack
    ) -> None:
        self._ctx = ctx
        self._disposition = disposition
        self._saved_folder = saved_folder
        self._held = held
        self._prepared = ctx.prepared if isinstance(ctx.prepared, _Prepared) else None
        # What the first preparation made of each message item, for one prepared again.
        self._earlier = (
            {item.position: item for item in self._prepared.facts.items}
            if self._prepared is not None
            else {}
        )
        self._identity: EwsSendIdentity | None = None
        self._own: frozenset[str] | None = None
        self._changes: list[str] | None = None
        # The change number each message answered here was left with by its own verb, by row id:
        # a second response object to the same message finds it moved by the first, and nobody else.
        self._answered: dict[int, int] = {}

    def _identity_now(self) -> EwsSendIdentity:
        if self._identity is None:
            self._identity = read_send_identity(self._ctx.access)
        return self._identity

    def _own_now(self) -> frozenset[str]:
        if self._own is None:
            self._own = own_addresses(self._ctx.mailbox)
        return self._own

    def _saved_folder_id(self) -> int | None:
        return self._saved_folder.id if self._saved_folder is not None else None

    def _changed(self, prepared: _Prepared) -> list[str]:
        """What has changed since the facts were read (read once, and said once)."""
        if self._changes is None:
            facts = prepared.facts
            changes = []
            addresses_changed = self._identity_now() != facts.identity
            if not addresses_changed and facts.responses:
                addresses_changed = self._own_now() != facts.own  # (a reply leaves them out)
            if addresses_changed:
                changes.append("the caller's addresses")
            if self._saved_folder_id() != facts.saved_folder_id:
                changes.append("the saved folder")
            self._changes = changes
            if changes:
                # The one case in which the heavy work still runs inside the transaction: worth a
                # line.
                logger.info(
                    "EWS CreateItem is prepared again inside its transaction: %s changed since "
                    "it was read",
                    " and ".join(changes),
                )
            else:
                # Nothing changed, and nothing can until this transaction is over: no message is
                # prepared again, so what its decode came to need not be kept.
                for item in facts.items:
                    item.mime.let_go()
        return self._changes

    def _prepare_here(
        self, position: int, child: Element, disposition: str | None = None
    ) -> _Ready:
        """READ and COMPUTE for one message item on the handler's own session, inside its
        transaction (``disposition``: that of a save, for a message that is held, not sent)."""
        ctx = self._ctx
        disposition = disposition or self._disposition
        facts = _Facts(
            disposition=disposition,
            saved_folder_id=self._saved_folder_id(),
            identity=self._identity_now(),
            config=ctx.config,
            items=_message_items(
                ctx.session,
                [(position, child)],
                disposition,
                guess=False,
                earlier=self._earlier,
            ),
        )
        try:
            return _compute(facts, self._held, wait=False).items[position]
        finally:
            facts.items[0].mime.let_go()  # (nothing can change under it again)

    def _answer_held(self, position: int, child: Element, due: datetime) -> str:
        """A message that carries a deferred-send time in the future (``PidTagDeferredSendTime``):
        it is not sent. It is filed in the Outbox, as a save would file it, and held there until
        its time (:mod:`pyexchangeserver.scheduledsend`), which sends it as any send, from the item
        as it is then; the answer is that of a send (no item is handed back)."""
        ctx = self._ctx
        outbox = folder_by_role(ctx.session, ctx.mailbox.id, SpecialFolder.OUTBOX)
        if outbox is None:
            return response_message("CreateItem", "Error", "ErrorFolderNotFound", "<m:Items/>")
        ready = self._prepare_here(position, child, "SaveOnly")
        if ready.refusal is not None:
            return response_message("CreateItem", "Error", ready.refusal, "<m:Items/>")
        assert ready.raw is not None
        message_ids = message_ids_of(ready.raw)
        if message_ids and _held_already(ctx, outbox, message_ids):
            # the client's retry of a message that is held already: answered as the first was
            return response_message("CreateItem", "Success", "NoError", "<m:Items/>")
        item = _file_item(ctx, ctx.mailbox, outbox, child, ready, unsent=True)
        saved = self._saved_folder if self._disposition == "SendAndSaveCopy" else None
        try:
            scheduledsend.hold(
                ctx.session,
                ctx.mailbox,
                item,
                due=due,
                config=ctx.config,
                copy=self._disposition == "SendAndSaveCopy",
                copy_folder=saved,
            )
        except scheduledsend.ScheduleRefusedError as refused:
            ctx.session.delete(item)  # (nothing is kept of a message that cannot be held)
            ctx.session.flush()
            return response_message("CreateItem", "Error", refusal_code(refused), "<m:Items/>")
        return response_message("CreateItem", "Success", "NoError", "<m:Items/>")

    def answer(self, position: int, child: Element) -> str:
        """The m:CreateItemResponseMessage of the message item at ``position``."""
        if self._disposition != "SaveOnly":
            due = deferred_time_in_request(child)
            if due is not None and in_the_future(due):
                return self._answer_held(position, child, due)
        ready = None
        if self._prepared is not None:
            ready = self._prepared.items.get(position)
            if ready is not None and self._changed(self._prepared):
                ready = None
        if ready is None:
            ready = self._prepare_here(position, child)
        if ready.refusal is not None:
            return response_message("CreateItem", "Error", ready.refusal, "<m:Items/>")
        if self._disposition == "SendOnly" and ready.raw:
            # A send that keeps no copy reads nothing of the client's message from here: what is
            # stored is the wire message made of it. Where that is another message (a Bcc header
            # stripped, a From gated) the client's stood beside it through the INSERT of the
            # copies, a message of megabytes more at the statement where SQLite holds the text of a
            # large body twice; where it is the very same bytes nothing is freed.
            ready = replace(ready, raw=b"")
            if self._prepared is not None and position in self._prepared.items:
                self._prepared.items[position] = ready
        return _store(self._ctx, self._disposition, self._saved_folder, child, ready)

    def _prepare_response_here(
        self, position: int, child: Element, name: str, original: Item
    ) -> _Ready:
        """READ and COMPUTE for one response object on the handler's own session, inside its
        transaction: the message it answers read as it stands, and the response composed and made
        ready. What a response object does when nothing was prepared for it."""
        ctx = self._ctx
        size = response_size(child, name, outgoing.draft_sizes(ctx.session, original.id))
        source = read_response_source(ctx.session, original, files=is_forward(name))
        response = _Response(
            position,
            child,
            name,
            _reference_item_id(child),
            original.id,
            size,
            True,
            # (the commit reads the wire copy when it finds a recipient here, which is exactly
            # when it is needed)
            False,
            source,
        )
        facts = _Facts(
            disposition=self._disposition,
            saved_folder_id=self._saved_folder_id(),
            identity=self._identity_now(),
            config=ctx.config,
            items=(),
            responses=(response,),
            own=self._own_now(),
        )
        return _compute(facts, self._held, wait=False).responses[position]

    def _prepared_response(self, position: int, original: Item) -> _Ready | None:
        """What was prepared in advance for the response object at ``position``, taken out of the
        request's preparation, if it still stands: None when nothing was prepared for it, or when
        what it rests on has changed (:meth:`_changed`, or the message it answers: another message,
        or its ``change_number`` moved by anything but the verb an earlier response object of this
        request left on it)."""
        prepared = self._prepared
        if prepared is None or position not in prepared.responses:
            return None
        asked = next(r for r in prepared.facts.responses if r.position == position)
        source = asked.source
        assert source is not None, "only a response that found its message is prepared"
        ready = prepared.responses.pop(position)
        changed = bool(self._changed(prepared))
        moved = original.id != source.item_id or original.change_number not in (
            source.change_number,
            self._answered.get(original.id),
        )
        if moved:
            logger.info(
                "EWS CreateItem is prepared again inside its transaction: the message it answers "
                "changed since it was read"
            )
        return None if changed or moved else ready

    def prepared_reply(self, position: int) -> PreparedReply | None:
        """The REPLY composed in advance for the meeting response at ``position``, taken out of the
        request's preparation (None: nothing was prepared for it). Whether it still stands is for
        :func:`pyexchangeserver.meetings.enqueue_reply` to judge, from the facts it reads again
        when the REPLY is stored: it is the message the answer would make or it is not used."""
        prepared = self._prepared
        return prepared.replies.pop(position, None) if prepared is not None else None

    def answer_response(self, position: int, child: Element, name: str) -> str:
        """The m:CreateItemResponseMessage of the response object at ``position``: the message it
        answers is looked up again, the response is stored as prepared when it still stands (and
        prepared here when it does not, or when nothing was prepared), and the message is marked
        answered once the response is sent.

        What may have changed since the facts were read is looked at again with the same cheap
        reads: the message (gone is the error a reference to nothing is; its ``change_number``
        moved means the response must carry the message as it is now), and what :meth:`_changed`
        looks at, once per request."""
        ctx = self._ctx
        reference = _reference_item_id(child)
        original = item_for_item_id(ctx.session, ctx.mailbox, reference)
        if original is None:
            return response_message("CreateItem", "Error", item_id_error(reference), "<m:Items/>")
        ready = self._prepared_response(position, original)
        if ready is None:
            ready = self._prepare_response_here(position, child, name, original)
        if ready.refusal is not None:
            return response_message("CreateItem", "Error", ready.refusal, "<m:Items/>")
        answer = _store(ctx, self._disposition, self._saved_folder, child, ready)
        del ready  # (the rows are written: the message is not read again, and the UPDATE below
        # makes SQLite hold twice the row of the message it answers)
        if self._disposition != "SaveOnly":
            # The answer went out: the message it answers now shows replied / forwarded, on every
            # device that syncs it (PidTagLastVerbExecuted, [MS-OXOMSG] 2.2.1.14).
            replystate.record_verb(ctx.session, original, _RESPONSE_VERBS[name])
            self._answered[original.id] = original.change_number
        return answer


@operation(
    "CreateItem",
    preparer=Preparer(
        read=_read_step, compute=_compute_step, load=_load_step_in_transport, weigh=_slot_size
    ),
)
def handle_create_item(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        # Carry an empty <m:Items/> so the response deserializes as a well-formed
        # ItemInfoResponseMessageType (its Items container is never absent).
        return operation_response(
            "CreateItem", [response_message("CreateItem", "Error", code, "<m:Items/>")]
        )

    disposition = ctx.request.get("MessageDisposition", "SaveOnly")
    if disposition not in _DISPOSITIONS:
        return error("ErrorInvalidArgument")
    send_invitations = ctx.request.get("SendMeetingInvitations", "SendToNone")
    if send_invitations not in _SEND_INVITATIONS:
        return error("ErrorInvalidArgument")
    present, saved_folder = resolve_saved_folder(ctx)
    if present and saved_folder is None:
        return error("ErrorFolderNotFound")

    items_node = first_child(ctx.request, "Items")
    messages: list[str] = []
    with ExitStack() as held:  # the slot of a message prepared here is let go with the request
        sending = _Messages(ctx, disposition, saved_folder, held)
        for position, child in enumerate(items_node if items_node is not None else ()):
            what = _classify(ctx.request, child)
            name = what.name
            if what.kind is _Kind.DISPOSITION_REQUIRED:
                messages.append(
                    response_message(
                        "CreateItem", "Error", "ErrorMessageDispositionRequired", "<m:Items/>"
                    )
                )
            elif what.kind is _Kind.MEETING_RESPONSE:
                messages.append(
                    _respond_to_meeting(
                        ctx,
                        child,
                        name,
                        disposition,
                        saved_folder,
                        sending.prepared_reply(position),
                    )
                )
            elif what.kind is _Kind.PROPOSE_NEW_TIME:
                messages.append(_propose_new_time(ctx, child))
            elif what.kind is _Kind.CANCEL_CALENDAR_ITEM:
                messages.append(_cancel_calendar_item(ctx, child, disposition))
            elif what.kind is _Kind.SMART_RESPONSE:
                messages.append(sending.answer_response(position, child, name))
            elif what.kind is _Kind.REMOVE_ITEM:
                messages.append(_remove_item(ctx, child))
            elif what.kind is _Kind.SUPPRESS_READ_RECEIPT:
                messages.append(_suppress_read_receipt(ctx, child))
            elif what.kind is _Kind.OBJECT_TYPE_CHANGED:
                logger.warning(
                    "EWS CreateItem rejected item (ErrorObjectTypeChanged): op=CreateItem "
                    "element=%s item_class=%s",
                    sanitize(name),
                    sanitize(_item_class(child)),
                )
                messages.append(
                    response_message("CreateItem", "Error", "ErrorObjectTypeChanged", "<m:Items/>")
                )
            elif what.kind is _Kind.READ_ONLY_FIELD:
                logger.warning(
                    "EWS CreateItem rejected field (ErrorInvalidPropertySet): op=CreateItem "
                    "element=%s field=%s reason=read_only",
                    sanitize(name),
                    sanitize(what.field),
                )
                messages.append(
                    response_message("CreateItem", "Error", "ErrorInvalidPropertySet", "<m:Items/>")
                )
            elif what.kind is _Kind.INVALID_EXTENDED_PROPERTY:
                messages.append(
                    response_message(
                        "CreateItem", "Error", "ErrorInvalidExtendedProperty", "<m:Items/>"
                    )
                )
            elif what.kind is _Kind.PIM_ITEM:
                messages.append(_create_pim_item(ctx, child, saved_folder, send_invitations))
            elif what.kind is _Kind.INVALID_CHOICE:
                messages.append(
                    response_message(
                        "CreateItem", "Error", "ErrorInvalidValueForProperty", "<m:Items/>"
                    )
                )
            else:
                messages.append(sending.answer(position, child))
    return operation_response("CreateItem", messages)
