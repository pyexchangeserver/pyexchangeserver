"""Shared ``t:``-namespace element builders for folders and items.

GetFolder and SyncFolderHierarchy must emit identical folder XML, and
SyncFolderItems/GetItem (later FindItem) identical item XML, so the concrete
element builders live here as the single source of truth. Fragments use the
``t:`` prefix declared once on the response envelope (:mod:`.soap`).

The full (non-IdOnly) shape carries the Message read path — Body, recipients,
MimeContent — for GetItem, plus rich per-class Contact/Task/CalendarItem
bodies (dictionaries, attendees, recurrence) mapped from the stored EAS
property bag through the ordered field tables in :mod:`.fieldmaps`.

An item's response shape is the request's BaseShape plus its AdditionalProperties
(:mod:`.itemshape`): :func:`serialize_item` builds the children the Default set carries
(``_legacy_fragments``) and the ones only a request asks for (``_EXTRA_BUILDERS``), selects by
shape, and emits them in the XSD sequence of the concrete item type.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, timedelta
from typing import cast
from xml.sax.saxutils import escape as _sax_escape
from xml.sax.saxutils import quoteattr as _sax_quoteattr

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, selectinload

from .. import contactfields, itemactions
from ..compose import (
    IMPORTANCE_NAMES,
    MSG_DELIVERY_RECEIPT,
    MSG_IN_REPLY_TO,
    MSG_READ_RECEIPT,
    MSG_REFERENCES,
    MSG_RESPONSE_REQUESTED,
    message_importance,
    message_sensitivity,
    served_mime,
    served_size,
)
from ..content import allday, timefmt
from ..content.calzone import (
    UTC_ZONE,
    CalendarZone,
    local_date_of_utc,
    utc_to_local_compact,
    zone_from_blob,
)
from ..content.conversation import conversation_guid, conversation_id_hex, thread_topic
from ..content.htmlbody import HtmlRewrite
from ..content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY,
    MONTHLY_NTH,
    WEEKDAYS,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    parse_instant,
    stated,
)
from ..content.textconv import html_to_text, text_to_html
from ..delivery import meeting_message_is_out_of_date
from ..eas.dataclasses.calendar import RECURRENCE_KEY, deleted_instances
from ..eas.dataclasses.contacts import normalize_picture_base64
from ..eas.dataclasses.email import FLAG_KEY, MEETING_MESSAGE_TYPE_KEY
from ..eas.dataclasses.tasks import served_recurrence
from ..meetings import (
    CANCELLED_BIT,
    MEETING_BIT,
    MEETING_CANCELLATION_CLASS,
    RECEIVED_BIT,
    RESPONSE_ACCEPTED,
    RESPONSE_DECLINED,
    RESPONSE_TENTATIVE,
    attendee_proposals,
    calendar_prop,
    existing_appointment,
    is_organizer_meeting,
    item_importance,
    location_text,
    meeting_request_was_sent,
    meeting_status,
    occurrence_proposals,
    own_addresses,
    response_times,
    served_attendee_status,
    served_response_type,
)
from ..occurrences import OCCURRENCE_EDITS, UNPLACEABLE, Series, series_of
from ..store import (
    Attachment,
    Folder,
    Item,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    current_watermark,
    user_by_address,
)
from ..store.constants import MSG_MODIFIED as MSG_MODIFIED
from ..store.service import folder_by_role
from ..unreadable import UNREADABLE
from . import fieldmaps, timezones
from .attachments import PHOTO_ATTACH_NUMBER, encode_attachment_id
from .computed_properties import (
    MF_FAI,
    MF_HAS_ATTACH,
    MF_READ,
    MF_SUBMITTED,
    MF_UNMODIFIED,
    MF_UNSENT,
    child_folder_count,
    folder_item_counts,
    folder_property_xml,
    is_entry_id_uri,
    is_message_flags_uri,
    item_property_xml,
)
from .extended_property import ExtendedFieldURI, extended_property_xml
from .extended_property import store_key as extended_store_key
from .folders import DISTINGUISHED_NAME_BY_ROLE, encode_change_key, encode_folder_id
from .itemmime import export_kind, export_mime
from .items import encode_item_id, is_private
from .itemshape import SEQUENCES, TAIL_ELEMENTS, ItemShape
from .occurrences import (
    CalendarViewEntry,
    OccurrenceView,
    calendar_view,
    occurrence_id_attrs,
    view_of,
)
from .oxwsitemid import encode_conversation_id
from .permission_set import serialize_permission_set
from .soap import DEFAULT_REQUEST_VERSION, XML_ILLEGAL, xml_clean

logger = logging.getLogger(__name__)


def _series_of(item: Item) -> Series | None:
    """:func:`..occurrences.series_of`, where a series the calendar cannot read at all (it runs
    past year 9999 and has edits) reads as no series: the optional elements built from it are
    left out of the answer, never an error."""
    try:
        return series_of(item)
    except UNPLACEABLE:
        logger.warning("serializing: cannot read the series of item %s", item.id)
        return None


def xml_text(text: str) -> str:
    """Element text for the response: illegal characters removed, ``& < >`` escaped.

    The one way every string that comes from stored data enters the XML; never splice such a
    string into a fragment any other way."""
    return _sax_escape(xml_clean(text))


def xml_attr(text: str) -> str:
    """An attribute value for the response, quotes included: illegal characters removed, escaped
    and quoted (``&quot;`` when it holds both kinds of quote)."""
    return _sax_quoteattr(xml_clean(text))


#: Concrete folder element by MAPI container class ([MS-OXWSFOLD] §2.2.4;
#: matched on the class or any dotted subclass). Everything else is a generic
#: ``t:Folder`` — the only folder type that carries UnreadCount.
_FOLDER_ELEMENT_BY_CLASS_PREFIX: tuple[tuple[str, str], ...] = (
    ("IPF.Appointment", "CalendarFolder"),
    ("IPF.Contact", "ContactsFolder"),
    ("IPF.Task", "TasksFolder"),
)

#: EffectiveRightsType ([MS-OXWSCDATA] §2.2.4.29) for the mailbox owner — full
#: rights, in the fixed schema order. Emitted only when explicitly requested via
#: folder:EffectiveRights (so Default/AllProperties responses stay byte-identical).
#: A delegate surface will vary these from the folder ACL later.
_OWNER_EFFECTIVE_RIGHTS = (
    "<t:EffectiveRights>"
    "<t:CreateAssociated>true</t:CreateAssociated>"
    "<t:CreateContents>true</t:CreateContents>"
    "<t:CreateHierarchy>true</t:CreateHierarchy>"
    "<t:Delete>true</t:Delete>"
    "<t:Modify>true</t:Modify>"
    "<t:Read>true</t:Read>"
    "<t:ViewPrivateItems>true</t:ViewPrivateItems>"
    "</t:EffectiveRights>"
)

#: folder:* FieldURI -> BaseFolderType element local-name (the properties a
#: FolderShape's AdditionalProperties can pull into an otherwise-IdOnly response).
FOLDER_FIELD_URIS: dict[str, str] = {
    "folder:ParentFolderId": "ParentFolderId",
    "folder:FolderClass": "FolderClass",
    "folder:DisplayName": "DisplayName",
    "folder:TotalCount": "TotalCount",
    "folder:ChildFolderCount": "ChildFolderCount",
    "folder:EffectiveRights": "EffectiveRights",
    "folder:PermissionSet": "PermissionSet",
    "folder:UnreadCount": "UnreadCount",
    "folder:DistinguishedFolderId": "DistinguishedFolderId",
    "folder:SharingEffectiveRights": "SharingEffectiveRights",
}
# (The rest of FolderResponseShape's URIs -- folder:ManagedFolderInformation, folder:PolicyTag,
# folder:ArchiveTag, folder:ReplicaList, folder:SearchParameters -- name properties this server's
# folders never have: no managed folders, no retention tags, no public-folder replicas, no search
# folders. They are accepted and, as on Exchange for a folder without one, simply not answered.)

#: Concrete item element by MAPI message class ([MS-OXWSCORE] §2.2.4; matched
#: on the class or any dotted subclass). Everything else is a ``t:Message``.
#: The meeting messages extend MessageType ([MS-OXWSMTGS] §2.2.4.11 cancellation
#: / §2.2.4.12 request / §2.2.4.13 response), so they carry the full Message
#: surface (Body/From/IsRead/...) plus the meeting fields; other
#: IPM.Schedule.Meeting subclasses still serve as plain Messages until they grow
#: a typed serialization.
_ITEM_ELEMENT_BY_CLASS_PREFIX: tuple[tuple[str, str], ...] = (
    ("IPM.Appointment", "CalendarItem"),
    ("IPM.Contact", "Contact"),
    ("IPM.DistList", "DistributionList"),
    ("IPM.Task", "Task"),
    ("IPM.Post", "PostItem"),
    ("IPM.Schedule.Meeting.Request", "MeetingRequest"),
    ("IPM.Schedule.Meeting.Resp", "MeetingResponse"),
    ("IPM.Schedule.Meeting.Canceled", "MeetingCancellation"),
)

#: Item elements sharing the MessageType field surface. PostItem and
#: DistributionList (mapped above) match none of the field-bearing branches, so
#: they serialize the ItemType base (ItemId/ItemClass/Subject/Body/Size) plus
#: whatever their own `else`-branch class arm adds — PostItemType stays base
#: only; DistributionListType additionally emits t:Members (built,
#: :func:`_distribution_list_fields`) when membership is stored, schema-valid
#: only because DisplayName/FileAs/ContactSource (all minOccurs=0) are omitted
#: ([MS-OXWSPOST] §2.2.4.1 / [MS-OXWSDLIST] §2.2.4.1).
_MESSAGE_ELEMENTS = frozenset(
    {"Message", "MeetingRequest", "MeetingResponse", "MeetingCancellation"}
)

#: ResponseTypeType by response message class ([MS-OXWSMTGS] §2.2.4.13; matched
#: like the element table). A Resp subclass outside the three canonical forms
#: serves as Unknown rather than being dropped.
_RESPONSE_TYPE_BY_CLASS_PREFIX: tuple[tuple[str, str], ...] = (
    ("IPM.Schedule.Meeting.Resp.Pos", "Accept"),
    ("IPM.Schedule.Meeting.Resp.Neg", "Decline"),
    ("IPM.Schedule.Meeting.Resp.Tent", "Tentative"),
)


def _element_name(value: str, prefixes: tuple[tuple[str, str], ...], default: str) -> str:
    for prefix, name in prefixes:
        if value == prefix or value.startswith(prefix + "."):
            return name
    return default


def is_message_class(message_class: str) -> bool:
    """True iff an item of this class serializes on the MessageType branch, i.e. it
    can emit t:Flag back (IPM.Note*, IPM.Schedule.*, and unknown classes). Post,
    DistList and the PIM classes are excluded — they have no t:Flag read path, so
    UpdateItem must reject an item:Flag write on them rather than swallow it."""
    name = _element_name(message_class, _ITEM_ELEMENT_BY_CLASS_PREFIX, "Message")
    return name in _MESSAGE_ELEMENTS


def _iso_utc(value: datetime) -> str:
    """ISO 8601 UTC with the ``Z`` designator, the xs:dateTime form EWS emits."""
    return timefmt.strftime(value.astimezone(UTC), "%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Folder serialization
# --------------------------------------------------------------------------- #


def _folder_id_attrs(folder: Folder) -> str:
    return (
        f'Id="{encode_folder_id(folder.mailbox_id, folder.fid)}" '
        f'ChangeKey="{encode_change_key(folder.change_number)}"'
    )


def _parent_folder(session: Session, folder: Folder) -> Folder | None:
    if folder.parent_fid is None:
        return None
    return session.scalar(
        select(Folder).where(
            Folder.mailbox_id == folder.mailbox_id, Folder.fid == folder.parent_fid
        )
    )


def _folder_extended_properties(
    session: Session, folder: Folder, extended_field_uris: Sequence[ExtendedFieldURI]
) -> list[str]:
    """The ``t:ExtendedProperty`` elements a folder answers for the requested URIs, in request
    order; a property asked for twice is answered once, and one the server has no value for is
    omitted."""
    answers: list[str] = []
    for uri in extended_field_uris:
        answer = folder_property_xml(session, folder, uri)
        if answer is not None and answer not in answers:
            answers.append(answer)
    return answers


def serialize_folder(
    session: Session,
    folder: Folder,
    shape: str,
    extra_fields: frozenset[str] = frozenset(),
    extended_field_uris: Sequence[ExtendedFieldURI] = (),
) -> str:
    """One concrete ``t:*Folder`` element in the requested shape.

    Children follow the BaseFolderType sequence ([MS-OXWSFOLD] §2.2.4): FolderId,
    ParentFolderId, FolderClass, DisplayName, TotalCount, ChildFolderCount,
    EffectiveRights, DistinguishedFolderId, then each concrete type's tail (PermissionSet and
    UnreadCount on a generic or Tasks folder, SharingEffectiveRights on Calendar and Contacts).
    IdOnly stops after the FolderId ([MS-OXWSCDATA] DefaultShapeNamesType) —
    matching the id-only item shape SyncFolderHierarchy's R2573 checks — except
    that any element named in ``extra_fields`` (a FolderShape's
    AdditionalProperties, by local-name) is pulled in even under IdOnly.
    EffectiveRights and PermissionSet are emitted ONLY when requested, so
    responses that do not ask for them stay byte-identical.

    ``extended_field_uris`` are the ``t:ExtendedFieldURI`` entries of the same AdditionalProperties.
    Each one the server can answer (PidTagEntryId, PidTagAttributeHidden --
    :mod:`.computed_properties`) becomes a ``t:ExtendedProperty`` in its BaseFolderType slot, right
    after ChildFolderCount, in any shape, IdOnly included; the others are left out.
    """
    name = _element_name(folder.folder_class, _FOLDER_ELEMENT_BY_CLASS_PREFIX, "Folder")
    full = shape != "IdOnly"

    def want(field: str, *, in_default: bool = True) -> bool:
        return (full and in_default) or field in extra_fields

    parts = [f"<t:FolderId {_folder_id_attrs(folder)}/>"]
    if want("ParentFolderId"):
        parent = _parent_folder(session, folder)
        if parent is not None:
            parts.append(f"<t:ParentFolderId {_folder_id_attrs(parent)}/>")
    # The two root rows have no container class (Exchange's msgfolderroot / root carry none), and
    # t:FolderClass is optional ([MS-OXWSFOLD] 2.2.4.12): an empty class is omitted, not sent empty.
    if want("FolderClass") and folder.folder_class:
        parts.append(f"<t:FolderClass>{xml_text(folder.folder_class)}</t:FolderClass>")
    if want("DisplayName"):
        parts.append(f"<t:DisplayName>{xml_text(folder.display_name)}</t:DisplayName>")
    if want("TotalCount") or want("UnreadCount"):
        total, unread = folder_item_counts(session, folder)
    if want("TotalCount"):
        parts.append(f"<t:TotalCount>{total}</t:TotalCount>")
    if want("ChildFolderCount"):
        parts.append(
            f"<t:ChildFolderCount>{child_folder_count(session, folder)}</t:ChildFolderCount>"
        )
    # t:ExtendedProperty (BaseFolderType) sits between ChildFolderCount and EffectiveRights.
    parts.extend(_folder_extended_properties(session, folder, extended_field_uris))
    if want("EffectiveRights", in_default=False):
        parts.append(_OWNER_EFFECTIVE_RIGHTS)
    # DistinguishedFolderId (BaseFolderType, after EffectiveRights): the well-known name of a
    # distinguished folder, only on request; a user-created folder has none.
    distinguished_name = DISTINGUISHED_NAME_BY_ROLE.get(folder.special_role or "")
    if distinguished_name is not None and want("DistinguishedFolderId", in_default=False):
        parts.append(f"<t:DistinguishedFolderId>{distinguished_name}</t:DistinguishedFolderId>")
    # What follows is each concrete type's own tail. SharingEffectiveRights (Calendar, Contacts):
    # a folder the caller can resolve is readable in full -- the same owner-grade answer
    # EffectiveRights gives. PermissionSet, emitted only for a folder:PermissionSet request so
    # ordinary folder responses stay byte-identical (FOLD S07 asks for it explicitly), is on the
    # generic Folder, TasksFolder (which extends FolderType) and ContactsFolder, ahead of
    # UnreadCount, which only FolderType and TasksFolder carry (Calendar's own PermissionSet is a
    # different type and not served).
    if name in ("CalendarFolder", "ContactsFolder") and want(
        "SharingEffectiveRights", in_default=False
    ):
        parts.append("<t:SharingEffectiveRights>FullDetails</t:SharingEffectiveRights>")
    if name in ("Folder", "TasksFolder", "ContactsFolder") and want(
        "PermissionSet", in_default=False
    ):
        parts.append(serialize_permission_set(session, folder))
    if name in ("Folder", "TasksFolder") and want("UnreadCount"):
        parts.append(f"<t:UnreadCount>{unread}</t:UnreadCount>")
    return xml_clean(f"<t:{name}>{''.join(parts)}</t:{name}>")


# --------------------------------------------------------------------------- #
# Item serialization
# --------------------------------------------------------------------------- #


#: ``Item.native_body_type`` value for an HTML body (1=plain, 2=HTML, 3=RTF,
#: NULL=none — see :class:`pyexchangeserver.store.models.Item`).
_NATIVE_BODY_HTML = 2


def _item_id_attrs(item: Item, occurrence: OccurrenceView | None = None) -> str:
    if occurrence is not None:
        return occurrence_id_attrs(item, occurrence.original_start)
    return (
        f'Id="{encode_item_id(item.mailbox_id, item.mid)}" '
        f'ChangeKey="{encode_change_key(item.change_number)}"'
    )


# The stored-property keys for MessageType scalars not carried in composed MIME nor as their own
# columns ([MS-OXWSMSG] §2.2.4.10 / [MS-OXOMSG]) -- MSG_REFERENCES, MSG_READ_RECEIPT,
# MSG_DELIVERY_RECEIPT, MSG_RESPONSE_REQUESTED -- are written by CreateItem / UpdateItem and read
# back here, so a MessageType round-trips over Create->Get. They live in
# :mod:`pyexchangeserver.compose` (the composer writes them into the MIME headers too).


def _recipients(item: Item, kind: RecipientType) -> list[Recipient]:
    return [r for r in item.recipients if r.recipient_type == kind]


def _msg_prop(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _conversation_id_guid(item: Item) -> bytes:
    """The 16-byte conversation guid (the item-2(d) seed rule) — the same value
    the EAS ``email2:ConversationId`` emits as hex, for every item stored or legacy."""
    seed = item.internet_message_id or item.conversation_id or str(item.mid)
    hex_id = item.conversation_id or conversation_id_hex(conversation_guid(seed))
    try:
        raw = bytes.fromhex(hex_id)
    except ValueError:
        raw = b""
    return raw if len(raw) == 16 else conversation_guid(seed)


def _conversation_id_attr(item: Item) -> str:
    """The t:ConversationId/@Id — an [MS-OXWSITEMID] storage-type-4 blob encoding
    the conversation guid. The suite validates every ItemIdType @Id's storage
    type, so a raw hex string is rejected; the encoded @Id is recoverable to the
    same guid the EAS ``email2:ConversationId`` hex carries (cross-protocol parity
    is now same-guid, not same-string)."""
    return encode_conversation_id(item.mailbox_id, _conversation_id_guid(item))


def _flag_element(item: Item) -> str | None:
    """A ``t:Flag`` (ItemType) element from the stored FLAG_KEY bag, or None.

    Runs on every Message GetItem/FindItem, so it never raises: a missing,
    unparseable, or unrecognized bag omits the element entirely. Child order is
    FlagStatus < StartDate < DueDate < CompleteDate. StartDate/DueDate are the
    EWS-only bag keys; the stored dates are read through the tolerant
    :func:`.fieldmaps.ews_datetime`.
    """
    bag = itemactions.flag_bag(_msg_prop(item, FLAG_KEY))
    if bag is None:
        return None
    status = bag.get("Status")
    parts: list[str] = []
    if status == "2":
        parts.append("<t:FlagStatus>Flagged</t:FlagStatus>")
        for tag, key in (("StartDate", "StartDate"), ("DueDate", "DueDate")):
            when = fieldmaps.ews_datetime(bag.get(key) or "")
            if when is not None:
                parts.append(f"<t:{tag}>{when}</t:{tag}>")
    elif status == "1":
        parts.append("<t:FlagStatus>Complete</t:FlagStatus>")
        when = fieldmaps.ews_datetime(bag.get("CompleteTime") or bag.get("DateCompleted") or "")
        if when is not None:
            parts.append(f"<t:CompleteDate>{when}</t:CompleteDate>")
    else:
        return None
    return f"<t:Flag>{''.join(parts)}</t:Flag>"


def _flag_status_digit(item: Item) -> str | None:
    """The PidTagFlagStatus digit from the FLAG_KEY bag (Status "1"/"2"), or None.

    This is what a 0x1090 read answers with — the bag's Status IS the tag value.
    Never raises: garbage or out-of-domain Status reads as absent.
    """
    bag = itemactions.flag_bag(_msg_prop(item, FLAG_KEY))
    if bag is None:
        return None
    status = bag.get("Status")
    return status if status in ("1", "2") else None


def _extended_value(item: Item, uri: ExtendedFieldURI) -> str | None:
    """A ``t:ExtendedProperty`` element for a requested URI, or None to omit it.

    PidTagEntryId (0x0FFF, Binary) is computed from the item's ids (:mod:`.computed_properties`),
    whatever a client may once have stored under that tag. A recognized PidTagFlagStatus (0x1090)
    URI answers from the FLAG_KEY bag
    ONLY — never a stored ews:xprop row — so an EAS unflag (which removes the bag
    but cannot purge an xprop row) can never leave a stale row answering
    "flagged" while the same response omits t:Flag. Every other URI answers from
    its stored row exactly as before.
    """
    if is_entry_id_uri(uri):  # PidTagEntryId (0x0FFF Binary) is computed, never a stored row
        return item_property_xml(item, uri)
    if is_message_flags_uri(uri):  # PidTagMessageFlags (0x0E07) is computed, never a stored row
        return extended_property_xml(uri, str(message_flags(item)))
    if fieldmaps.is_flag_status_uri(uri):
        status = _flag_status_digit(item)
        return extended_property_xml(uri, status) if status is not None else None
    stored = _msg_prop(item, extended_store_key(uri))
    return extended_property_xml(uri, stored) if stored is not None else None


def _mailbox_element(name: str, email: str, *, mailbox_type: str | None = None) -> str:
    """A t:Mailbox in EmailAddressType order (Name, EmailAddress, RoutingType,
    MailboxType). ``mailbox_type`` is emitted only for MessageType recipients —
    [MS-OXWSMSG] R2912 asserts it on 2013+ — so calendar Organizer/Attendee
    boxes stay byte-identical."""
    parts = []
    if name:
        parts.append(f"<t:Name>{xml_text(name)}</t:Name>")
    if email:
        parts.append(f"<t:EmailAddress>{xml_text(email)}</t:EmailAddress>")
    if mailbox_type is not None:
        parts.append(f"<t:MailboxType>{mailbox_type}</t:MailboxType>")
    return f"<t:Mailbox>{''.join(parts)}</t:Mailbox>"


def _message_mailbox(recipient: Recipient) -> str:
    """A MessageType recipient's t:Mailbox, carrying MailboxType=Mailbox."""
    return _mailbox_element(recipient.display_name, recipient.email_address, mailbox_type="Mailbox")


def _file_attachment(item: Item, attachment: Attachment) -> str:
    """One ``t:FileAttachment`` metadata element ([MS-OXWSATT] §2.2.4.2).

    Children follow the AttachmentType sequence: AttachmentId, Name,
    ContentType, ContentId, ContentLocation, Size, IsInline. Content is
    deliberately absent — fetching the bytes is GetAttachment's job.
    """
    encoded = encode_attachment_id(item.mailbox_id, item.mid, attachment.attach_number)
    parts = [
        f'<t:AttachmentId Id="{encoded}"/>',
        f"<t:Name>{xml_text(attachment.name)}</t:Name>",
        f"<t:ContentType>{xml_text(attachment.content_type)}</t:ContentType>",
    ]
    if attachment.content_id:
        parts.append(f"<t:ContentId>{xml_text(attachment.content_id)}</t:ContentId>")
    if attachment.content_location:
        parts.append(
            f"<t:ContentLocation>{xml_text(attachment.content_location)}</t:ContentLocation>"
        )
    parts.append(f"<t:Size>{attachment.size}</t:Size>")
    parts.append(f"<t:IsInline>{'true' if attachment.is_inline else 'false'}</t:IsInline>")
    return f"<t:FileAttachment>{''.join(parts)}</t:FileAttachment>"


def _attachments_element(item: Item, photo: str | None = None) -> str:
    """``t:Attachments`` with the item's attachments in ordinal order, plus an
    optional synthetic trailer (the contact-photo bridge, ``photo`` — a
    rendered ``t:FileAttachment`` fragment or None) appended LAST. The photo's
    reserved high sentinel ordinal (:data:`.attachments.PHOTO_ATTACH_NUMBER`)
    sorts after every real ``attach_number`` anyway, so this is also the
    natural ordinal order.

    Every stored attachment is a FileAttachment — the store keeps all
    attachments by value (:class:`pyexchangeserver.store.models.AttachMethod`);
    ItemAttachment arrives with embedded-message support.
    """
    ordered = sorted(item.attachments, key=lambda a: a.attach_number)
    rendered = "".join(_file_attachment(item, attachment) for attachment in ordered)
    if photo is not None:
        rendered += photo
    return f"<t:Attachments>{rendered}</t:Attachments>"


#: The EAS property-bag key backing a Contact's photo ([MS-ASCNTC] Picture
#: element; stored as base64 TEXT via the flat-dataclass upsert idiom,
#: :mod:`pyexchangeserver.eas.dataclasses.flat`). The one canonical home for
#: the bytes both EAS and this bridge's synthetic EWS FileAttachment read.
CONTACT_PICTURE_KEY = "eas:Contacts:Picture"


def _contact_photo_bag(item: Item) -> str | None:
    """The Contact's stored Picture bag (base64 TEXT), or None when the item
    is not a Contact or carries no photo. The single gate every photo-bridge
    seam (synthetic FileAttachment, HasPicture hint, GetAttachment content
    serve) shares, so the enabled ATT/CONT interop cases — which never touch a
    photo — stay byte-identical."""
    if item.message_class != "IPM.Contact":
        return None
    return _msg_prop(item, CONTACT_PICTURE_KEY)


def _decode_contact_photo(bag: str, item: Item) -> tuple[str, bytes] | None:
    """``bag`` normalized (whitespace stripped) and decoded, as
    ``(normalized_text, decoded_bytes)``, or None when it is not well-formed
    base64.

    ``bag`` is ``xs:base64Binary`` text, whose lexical space permits ASCII
    whitespace between quartets (MIME's 76-column line-wrapping is a common,
    fully conformant instance), so it is normalized with
    :func:`~pyexchangeserver.eas.dataclasses.contacts.normalize_picture_base64`
    before decoding — the same normalization the write side now applies
    before storing, so a legacy row saved before that existed can still carry
    (and still read back as) wrapped-but-valid base64. The write paths that
    fill ``CONTACT_PICTURE_KEY`` (this bridge's
    :func:`pyexchangeserver.ews.operations.createattachment._store_contact_photo`
    and the EAS ``Picture`` create guard,
    :meth:`pyexchangeserver.eas.dataclasses.contacts.ContactsClass.create`)
    both now reject genuinely non-base64 text too, but a row written before
    that guard existed can still hold one. Rather than let a bad row fault
    every later GetItem/FindItem that touches this contact, every
    photo-surface reader (the synthetic FileAttachment and the HasPicture
    hint, both below) treats it as absent — log-and-drop, the same fail-soft
    posture :func:`_distribution_list_fields` and
    ``expanddl._stored_members`` already use for a corrupt stored blob.
    """
    normalized = normalize_picture_base64(bag)
    try:
        decoded = base64.b64decode(normalized, validate=True)
    except ValueError:  # binascii.Error is a ValueError subclass
        logger.warning("ignoring undecodable %s on item %s", CONTACT_PICTURE_KEY, item.id)
        return None
    return normalized, decoded


def _contact_photo_file_attachment(item: Item, *, with_content: bool = False) -> str | None:
    """A synthetic ``t:FileAttachment`` for a Contact's photo, or None.

    The photo lives in the EAS property bag, not a real
    :class:`~pyexchangeserver.store.models.Attachment` row, so this builds the
    element on the fly rather than reading a stored row. The AttachmentId
    encodes the reserved high sentinel ordinal
    (:data:`.attachments.PHOTO_ATTACH_NUMBER`), which never collides with a
    real attachment's ordinal (those allocate from 0 upward). Children follow
    the FileAttachmentType sequence: the AttachmentType base fields, then
    IsContactPhoto, then (only when ``with_content`` — GetAttachment's
    content-serve path) Content.

    A bag that doesn't decode (see :func:`_decode_contact_photo`) makes this
    return None exactly like a photo-less contact — never raise.

    ``with_content=True`` emits the NORMALIZED base64 TEXT (whitespace
    stripped, see :func:`_decode_contact_photo`) as ``t:Content`` — the bag
    already holds base64 of the raw bytes, exactly what ``t:Content`` wants,
    so decoding then re-encoding here would double-encode it. It is escaped
    as belt-and-braces (the write-side base64 validation is the real fix —
    it keeps unsafe characters like ``<``/``>``/``&`` from ever being stored
    — this only protects a row written before that validation existed).
    """
    bag = _contact_photo_bag(item)
    if not bag:
        return None
    result = _decode_contact_photo(bag, item)
    if result is None:
        return None
    normalized, decoded = result
    encoded = encode_attachment_id(item.mailbox_id, item.mid, PHOTO_ATTACH_NUMBER)
    parts = [
        f'<t:AttachmentId Id="{encoded}"/>',
        "<t:Name>ContactPicture.jpg</t:Name>",
        "<t:ContentType>image/jpeg</t:ContentType>",
        f"<t:Size>{len(decoded)}</t:Size>",
        "<t:IsInline>false</t:IsInline>",
        "<t:IsContactPhoto>true</t:IsContactPhoto>",
    ]
    if with_content:
        # xml_text() is defense-in-depth: valid base64 never contains XML
        # metacharacters, but a validated-then-mutated bag must not be able
        # to break out of the element even in principle.
        parts.append(f"<t:Content>{xml_text(normalized)}</t:Content>")
    return f"<t:FileAttachment>{''.join(parts)}</t:FileAttachment>"


def _body_element(
    item: Item,
    body_type: str | None,
    override: tuple[str, bool] | None = None,
    rewrite: HtmlRewrite | None = None,
) -> str | None:
    """``t:Body`` in the requested BodyType (Best/HTML/Text, default Best).

    Best serves the native body under its own label; Text converts a native-HTML
    body to plain text (:func:`~pyexchangeserver.content.textconv.html_to_text`);
    HTML converts a native-plain body to HTML (escaped, line breaks kept,
    :func:`~pyexchangeserver.content.textconv.text_to_html`) -- the same two
    conversions the EAS body selection uses
    (:mod:`pyexchangeserver.eas.dataclasses.email`).
    ``override`` is ``(text, is_html)``: the notes of one edited occurrence in place of the item's.
    ``rewrite`` is what the request's ItemShape asked of an HTML body (ConvertHtmlCodePageToUTF8,
    AddBlankTargetToLinks; :mod:`pyexchangeserver.content.htmlbody`); None leaves it as stored.
    """
    body, native_html = override or (item.body, item.native_body_type == _NATIVE_BODY_HTML)
    if body is None:
        return None
    requested = body_type if body_type in ("HTML", "Text") else "Best"
    if requested == "Best":
        requested = "HTML" if native_html else "Text"
    if not body:
        content = body
    elif requested == "Text" and native_html:
        content = html_to_text(body)
    elif requested == "HTML" and not native_html:
        content = text_to_html(body)
    else:
        content = body
    if rewrite is not None and requested == "HTML" and content:
        content = rewrite.apply(content)
    return f'<t:Body BodyType="{requested}">{xml_text(content)}</t:Body>'


# --------------------------------------------------------------------------- #
# Per-class PIM fields (Contact / Task / CalendarItem)
# --------------------------------------------------------------------------- #


def _property_values(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _mapped_fields(
    values: dict[str, str | None], fields: tuple[fieldmaps.FieldMap, ...]
) -> list[str]:
    """Render one ordered scalar table; empty stored values count as absent."""
    parts: list[str] = []
    for fm in fields:
        raw = next((value for key in fm.keys if (value := values.get(key))), fm.default)
        if raw is None:
            continue
        if fm.array:
            array = _string_array(fm.field, fieldmaps.string_list(raw))
            if array is not None:
                parts.append(array)
            continue
        text = fm.transform(raw) if fm.transform is not None else raw
        if text is None:
            continue
        parts.append(f"<t:{fm.field}>{xml_text(text)}</t:{fm.field}>")
    return parts


def _string_array(name: str, names: Sequence[str]) -> str | None:
    """A t:ArrayOfStringsType element (Categories, Children, Companies), or None when empty."""
    if not names:
        return None
    strings = "".join(f"<t:String>{xml_text(text)}</t:String>" for text in names)
    return f"<t:{name}>{strings}</t:{name}>"


def categories_of(item: Item) -> list[str]:
    """The item's category names, from its class-specific stored list (the key per class is the
    one ``item:Categories`` writes, :mod:`.fieldmaps`); empty for an untagged item."""
    table = fieldmaps.write_uris_for_class(item.message_class)
    if table is None and is_message_class(item.message_class):
        table = fieldmaps.MESSAGE_WRITE_URIS
    write = table.get("item:Categories") if table is not None else None
    if write is None:
        return []
    stored = next((p.value_text for p in item.properties if p.prop_key == write.keys[0]), None)
    return list(fieldmaps.string_list(stored))


def _categories_element(item: Item) -> str | None:
    """``t:Categories`` (an ItemType element: after Size, before Importance), or None when the
    item has none -- so an untagged item reads exactly as before."""
    return _string_array("Categories", categories_of(item))


def body_text(item: Item) -> str:
    """The item's body as plain text (an HTML one converted), or ``""``."""
    body = item.body or ""
    return html_to_text(body) if item.native_body_type == _NATIVE_BODY_HTML and body else body


#: The EAS Sensitivity row of the classes that store one ([MS-ASCAL] / [MS-ASTASK]).
_SENSITIVITY_KEY_BY_CLASS = (
    ("IPM.Appointment", "eas:Calendar:Sensitivity"),
    ("IPM.Task", "eas:Tasks:Sensitivity"),
    # ...and a meeting REQUEST or CANCELLATION: the privacy class (CLASS) the invitation carried.
    ("IPM.Schedule.Meeting.Request", "eas:Calendar:Sensitivity"),
    ("IPM.Schedule.Meeting.Canceled", "eas:Calendar:Sensitivity"),
)


def _sensitivity_element(item: Item, override: str | None = None) -> str | None:
    """``t:Sensitivity`` (an ItemType element: between Subject and Body), or None when the class
    stores none or the stored digit is not 0-3. ``override`` is one edited occurrence's own."""
    for prefix, key in _SENSITIVITY_KEY_BY_CLASS:
        if item.message_class == prefix or item.message_class.startswith(prefix + "."):
            stored = override or next(
                (p.value_text for p in item.properties if p.prop_key == key), None
            )
            name = fieldmaps.sensitivity_name(stored) if stored else None
            return f"<t:Sensitivity>{name}</t:Sensitivity>" if name else None
    return None


def _dictionary_element(
    values: dict[str, str | None],
    name: str,
    entries: tuple[tuple[str, str], ...],
    only: frozenset[str] | None = None,
) -> str | None:
    """A keyed-Entry dictionary (t:EmailAddresses / t:PhoneNumbers), or None.

    ``only`` limits it to the entries with these keys -- what an IndexedFieldURI asks for.
    """
    rendered = [
        f'<t:Entry Key="{key}">{xml_text(value)}</t:Entry>'
        for key, prop_key in entries
        if (only is None or key in only) and (value := values.get(prop_key))
    ]
    if not rendered:
        return None
    return f"<t:{name}>{''.join(rendered)}</t:{name}>"


def _physical_addresses(
    values: dict[str, str | None], only: dict[str, frozenset[str]] | None = None
) -> str | None:
    """t:PhysicalAddresses with structured Business/Home/Other entries, or None.

    ``only`` is ``{entry key: child names}`` -- the parts of the entries an IndexedFieldURI
    (``contacts:PhysicalAddress:Street`` + ``Business``) asks for; the rest are left out.
    """
    entries: list[str] = []
    for key, prefix in fieldmaps.CONTACT_ADDRESS_ENTRIES:
        if only is not None and key not in only:
            continue
        parts = [
            f"<t:{tag}>{xml_text(value)}</t:{tag}>"
            for tag, suffix in fieldmaps.CONTACT_ADDRESS_PARTS
            if (only is None or tag in only[key]) and (value := values.get(prefix + suffix))
        ]
        if parts:
            entries.append(f'<t:Entry Key="{key}">{"".join(parts)}</t:Entry>')
    if not entries:
        return None
    return f"<t:PhysicalAddresses>{''.join(entries)}</t:PhysicalAddresses>"


def _contact_fields(item: Item, shape: ItemShape | None = None) -> list[str]:
    """The ContactItemType children in schema sequence ([MS-OXWSCONT] §2.2.4.3).

    ``shape`` (an IdOnly request addressing dictionary entries by IndexedFieldURI) limits
    EmailAddresses / PhoneNumbers / ImAddresses / PhysicalAddresses to the entries asked for.

    ``t:HasPicture`` sits right after WeddingAnniversary (and the two ``...Local`` dates, not
    served) in the real ContactItemType sequence, so it follows the last
    CONTACT_FIELDS_TAIL entry; gated on the same Picture-bag validity as the
    synthetic FileAttachment (:func:`_decode_contact_photo`), so a photo-less
    contact emits nothing here and stays byte-identical to `main`, and a
    contact whose bag doesn't decode reads as having no photo consistently —
    never a true HasPicture hint pointing at an attachment that can't be
    served.
    """
    values = _property_values(item)
    values.update(fieldmaps.effective_contact_names(values))  # FileAs / DisplayName if none stored
    only_email = shape.entry_keys("EmailAddresses") if shape is not None else None
    only_phone = shape.entry_keys("PhoneNumbers") if shape is not None else None
    only_im = shape.entry_keys("ImAddresses") if shape is not None else None
    only_address = shape.address_parts() if shape is not None else None
    parts = _mapped_fields(values, fieldmaps.CONTACT_FIELDS_NAMES)
    complete_name = fieldmaps.complete_name_xml(values)
    if complete_name is not None:
        parts.append(complete_name)
    parts.extend(_mapped_fields(values, fieldmaps.CONTACT_FIELDS_COMPANY))
    blocks = (
        _dictionary_element(values, "EmailAddresses", fieldmaps.CONTACT_EMAIL_ENTRIES, only_email),
        _physical_addresses(values, only_address),
        _dictionary_element(values, "PhoneNumbers", fieldmaps.CONTACT_PHONE_ENTRIES, only_phone),
    )
    parts.extend(block for block in blocks if block is not None)
    # ContactItemType order: ... PhoneNumbers, AssistantName, Birthday, BusinessHomePage, Children,
    # Companies, ContactSource, Department, Generation, ImAddresses, JobTitle, Manager, ...
    parts.extend(_mapped_fields(values, fieldmaps.CONTACT_FIELDS_BEFORE_CHILDREN))
    parts.extend(_mapped_fields(values, (fieldmaps.CONTACT_CHILDREN_FIELD,)))
    parts.extend(_mapped_fields(values, fieldmaps.CONTACT_FIELDS_BEFORE_IM))
    im_addresses = _dictionary_element(values, "ImAddresses", fieldmaps.CONTACT_IM_ENTRIES, only_im)
    if im_addresses is not None:
        parts.append(im_addresses)
    parts.extend(_mapped_fields(values, fieldmaps.CONTACT_FIELDS_AFTER_IM))
    picture_bag = _contact_photo_bag(item)
    if picture_bag and _decode_contact_photo(picture_bag, item) is not None:
        parts.append("<t:HasPicture>true</t:HasPicture>")
    # ResolveNames answers with these fragments without going through serialize_item.
    return [xml_clean(part) for part in parts]


def _distribution_list_fields(item: Item) -> list[str]:
    """The DistributionListType t:DisplayName and t:Members children ([MS-OXWSDLIST] §2.2.4.1).

    t:DisplayName is the list's name -- the subject it is stored under (a list with none says
    nothing). Reads the ``DLIST_MEMBERS_KEY`` blob CreateItem stored
    (:func:`fieldmaps.parse_pim_item`) and echoes each ``{"Name",
    "EmailAddress"}`` row back as a ``t:Member/t:Mailbox``, in stored order.

    **Byte-identity contract:** emits no ``<t:Members/>`` -- not even an empty one -- when
    the blob is absent, empty, or corrupt, so a members-less DistList response stays what it was
    (plus its name). A corrupt
    ``value_text`` degrades the same way :func:`.eas.dataclasses.calendar
    ._load_exceptions` does: log-and-drop, never fault GetItem — one bad row
    must not fail the whole item read.
    """
    # The list's name leads the type; it is the subject the list was stored under.
    name = [f"<t:DisplayName>{xml_text(item.subject)}</t:DisplayName>"] if item.subject else []
    rows = contactfields.read_members(_msg_prop(item, fieldmaps.DLIST_MEMBERS_KEY))
    if rows is None:
        logger.warning("ignoring corrupt %s on item %s", fieldmaps.DLIST_MEMBERS_KEY, item.id)
        return name
    members = "".join(
        f"<t:Member><t:Mailbox>"
        f"<t:Name>{xml_text(member_name)}</t:Name>"
        f"<t:EmailAddress>{xml_text(email)}</t:EmailAddress>"
        f"</t:Mailbox></t:Member>"
        for member_name, email in rows
    )
    return [*name, f"<t:Members>{members}</t:Members>"] if members else name


def _task_fields(item: Item) -> list[str]:
    """The TaskType children, plus the ItemType ones a task carries (Importance, the reminder
    pair, IconIndex), each as its own fragment; :func:`serialize_item` puts them in schema
    sequence ([MS-OXWSTASK] §2.2.4.6).

    Status and PercentComplete read effective values reconciled with the stored
    Complete flag (:func:`fieldmaps.effective_task_completion`), injected under
    their own keys so the ordered table stays purely stored-key-driven.
    """
    values = _property_values(item)
    values = {**values, **fieldmaps.effective_task_completion(values)}
    repeat = _task_recurrence_element(item)
    parts: list[str] = []
    for field_map in fieldmaps.TASK_FIELDS:
        parts.extend(_mapped_fields(values, (field_map,)))
        # A task that repeats wears the recurring-task icon ([MS-OXWSCORE] IconIndexType TaskRecur).
        if field_map.field == "ReminderIsSet" and repeat is not None:
            parts.append("<t:IconIndex>TaskRecur</t:IconIndex>")
        # IsRecurring follows IsComplete and Recurrence follows PercentComplete in TaskType.
        if repeat is not None and field_map.field == "IsComplete":
            parts.append("<t:IsRecurring>true</t:IsRecurring>")
        elif repeat is not None and field_map.field == "PercentComplete":
            parts.append(repeat)
    return parts


def _task_recurrence_element(item: Item) -> str | None:
    """A task's t:Recurrence ([MS-OXWSTASK] TaskRecurrenceType), or None when it does not repeat
    (or its pattern has no EWS spelling).

    The pattern is a calendar one, or -- when the task regenerates ([MS-ASTASK] 2.2.2.21: "repeat
    after completion") -- the regenerating one for its Type, which carries only the Interval. The
    range starts at the recurrence ``Start`` and ends by Occurrences, Until, or never."""
    served = served_recurrence(item)
    if served is None:
        return None
    rec, extras, start = served
    regeneration = {rec_type: name for name, rec_type in fieldmaps.TASK_REGENERATION_PATTERNS}
    pattern: str | None
    if extras.regenerate == 1 and rec.type in regeneration:
        name = regeneration[rec.type]
        pattern = f"<t:{name}><t:Interval>{rec.interval or 1}</t:Interval></t:{name}>"
    else:
        pattern = _recurrence_pattern(rec)
    start_date = fieldmaps.ews_date(start)
    if pattern is None or start_date is None:
        return None
    end_date = fieldmaps.ews_date(rec.until or "") if rec.until else None
    if rec.occurrences is not None:
        range_element = (
            f"<t:NumberedRecurrence><t:StartDate>{start_date}</t:StartDate>"
            f"<t:NumberOfOccurrences>{rec.occurrences}</t:NumberOfOccurrences></t:NumberedRecurrence>"
        )
    elif end_date is not None:
        range_element = (
            f"<t:EndDateRecurrence><t:StartDate>{start_date}</t:StartDate>"
            f"<t:EndDate>{end_date}</t:EndDate></t:EndDateRecurrence>"
        )
    else:
        range_element = (
            f"<t:NoEndRecurrence><t:StartDate>{start_date}</t:StartDate></t:NoEndRecurrence>"
        )
    return f"<t:Recurrence>{pattern}{range_element}</t:Recurrence>"


#: ``Recipient.attendee_status`` (EAS AttendeeStatus, [MS-ASCAL] 2.2.2.5) -> ResponseTypeType
#: ([MS-OXWSMTGS] ResponseTypeType). A status outside this table is not served.
_ATTENDEE_RESPONSE_TYPE = {
    0: "Unknown",
    2: "Tentative",
    3: "Accept",
    4: "Decline",
    5: "NoResponseReceived",
}
#: The statuses that are an actual answer, i.e. have a last-response time.
_ANSWERED = (2, 3, 4)

#: The ResponseType ([MS-ASCAL] 2.2.2.40) a user has to a meeting -> ``t:ResponseTypeType``
#: ([MS-OXWSMTGS]), for ``t:MyResponseType``.
_MY_RESPONSE_TYPE = {
    1: "Organizer",
    2: "Tentative",
    3: "Accept",
    4: "Decline",
    5: "NoResponseReceived",
}


def _response_type_name(served: int | None) -> str | None:
    """The ``t:ResponseTypeType`` name of a :func:`~pyexchangeserver.meetings.served_response_type`
    value, or None where there is none (a personal appointment)."""
    return _MY_RESPONSE_TYPE.get(served or 0)


def _my_response_type(item: Item, entry: Mapping[str, object] | None = None) -> str | None:
    """``<t:MyResponseType>`` for ``item`` (the occurrence's ``entry`` over the series' answer), or
    None where the user has no response to a meeting (a personal appointment): the schema element
    is optional. See :func:`~pyexchangeserver.meetings.served_response_type`.

    The ONE place the element is built: the Default / AllProperties calendar fields and the
    meeting request's copy of it use it, and an ``IdOnly`` request for ``calendar:MyResponseType``
    takes the very same fragment (``serialize_item`` picks it out of the Default fragments) -- there
    is no second, shape-only builder that could disagree."""
    return _my_response_element(served_response_type(item, entry))


def _my_response_element(served: int | None) -> str | None:
    """The ``<t:MyResponseType>`` fragment of a served response, or None where there is none."""
    response = _response_type_name(served)
    return f"<t:MyResponseType>{response}</t:MyResponseType>" if response is not None else None


def _copy_response(copy: Item, request_values: Mapping[str, str | None]) -> int | None:
    """The user's served response ([MS-ASCAL] 2.2.2.40) on the calendar ``copy`` a meeting REQUEST
    is about: for a request naming ONE occurrence (its RECURRENCE-ID), that occurrence's own
    answer, else the series'. The meeting request's ``t:MyResponseType``, ``t:ResponseType`` and
    ``t:HasBeenProcessed`` all read this one value; the calendar copy's own
    ``t:MyResponseType`` is the same (:func:`_my_response_type`)."""
    instance = request_values.get(fieldmaps.CALENDAR_RECURRENCE_ID)
    series = _series_of(copy) if instance else None
    return served_response_type(copy, series.exceptions.get(instance) if series else None)


def _requested_response(request: Item) -> int | None:
    """:func:`_copy_response` for a stored meeting request message (None: its copy is gone -- a
    declined meeting is removed from the calendar -- so it says nothing)."""
    values = _property_values(request)
    copy = _associated_calendar_item(request, values.get(fieldmaps.CALENDAR_UID))
    return _copy_response(copy, values) if copy is not None else None


def _attendee_element(
    item: Item,
    recipient: Recipient,
    replied_at: dict[str, str],
    proposals: Mapping[str, tuple[str, str]] | None = None,
) -> str:
    """One t:Attendee in AttendeeType order: Mailbox, ResponseType, LastResponseTime,
    ProposedStart, ProposedEnd.

    The organizer's copy of a meeting carries each attendee's answer (an iMIP REPLY filed it
    on the recipient row); an attendee nobody has heard from reads "Unknown" there, as Exchange
    serves a fresh invitation (:func:`~pyexchangeserver.meetings.served_attendee_status`), with no
    LastResponseTime -- Unknown is not an answer. Elsewhere (a copy someone else organizes, a
    personal appointment) such an attendee serves no ResponseType at all.
    """
    parts = [_mailbox_element(recipient.display_name, recipient.email_address)]
    status = served_attendee_status(item, recipient)
    response = _ATTENDEE_RESPONSE_TYPE.get(status) if status is not None else None
    if response is not None:
        parts.append(f"<t:ResponseType>{response}</t:ResponseType>")
        when = replied_at.get((recipient.email_address or "").strip().lower())
        stamp = fieldmaps.ews_datetime(when) if when and status in _ANSWERED else None
        if stamp is not None:
            parts.append(f"<t:LastResponseTime>{stamp}</t:LastResponseTime>")
    # The new time the attendee proposed with their answer ([MS-OXWSMTGS] 2.2.4.4 AttendeeType,
    # Exchange 2013 and later; [MS-OXOCAL] 2.2.4.10.4-6): beside the response, never instead of it.
    proposed = (proposals or {}).get((recipient.email_address or "").strip().lower())
    if proposed is not None:
        start, end = (fieldmaps.ews_datetime(value) for value in proposed)
        if start is not None and end is not None:
            parts.append(f"<t:ProposedStart>{start}</t:ProposedStart>")
            parts.append(f"<t:ProposedEnd>{end}</t:ProposedEnd>")
    return f"<t:Attendee>{''.join(parts)}</t:Attendee>"


def _event_year(values: dict[str, str | None]) -> int:
    """The year an event's zone rules are evaluated for: the year it starts in."""
    start = values.get(fieldmaps.CALENDAR_START_TIME) or ""
    return int(start[:4]) if start[:4].isdigit() else datetime.now(UTC).year


def _stored_zone(values: dict[str, str | None]) -> CalendarZone | None:
    """The zone the item's stored ``Timezone`` blob names (any zone, UTC included), or None.

    An all-day event that has none but carries the zone the Mac recorded for it
    (``CalendarTimeZone``) is in that zone (:func:`~pyexchangeserver.content.allday.anchor_zone`):
    a Mac's all-day event made before the date model kept its own local-midnight instants and
    dropped the zone, and this is the one it gave (``pyexchange-admin repair-all-day`` stores it
    for good).
    """
    blob = values.get(fieldmaps.CALENDAR_TIMEZONE)
    if values.get(fieldmaps.CALENDAR_ALL_DAY) != "1":
        return zone_from_blob(blob) if blob else None
    return allday.anchor_zone(
        blob, values.get(fieldmaps.APPLE_CALENDAR_TIMEZONE_KEY), _event_year(values)
    )


def _calendar_zone(values: dict[str, str | None]) -> tuple[CalendarZone | None, int]:
    """The zone a TIMED event's local dates and wall times are read in (None when absent,
    unreadable, plain UTC or an all-day event) and the year its rules are evaluated for.

    An all-day event's recurrence is dates: no zone shifts them. The zone it does carry (the one
    its client gave) is the anchor of its instants, :func:`serve_instants`, and is named by
    :func:`_zone_of_item`; an item with no zone information serializes its recurrence exactly as
    before.
    """
    year = _event_year(values)
    if values.get(fieldmaps.CALENDAR_ALL_DAY) == "1":
        return None, year
    zone = _stored_zone(values)
    if zone is None or zone.is_plain_utc:
        return None, year
    return zone, year


def _zone_of_item(values: dict[str, str | None]) -> tuple[CalendarZone, int]:
    """The zone the item's Start and End are expressed in on the wire, and the rules year: the
    stored zone, else UTC -- an item nobody named a zone for (an iPhone's all-day event, an
    invitation in UTC) is in UTC, and Exchange says so (``StartTimeZone Id="UTC"``)."""
    return _stored_zone(values) or UTC_ZONE, _event_year(values)


def serve_instants(values: dict[str, str | None]) -> None:
    """Turn an all-day event's stored DATES into the instants EWS speaks (in place).

    Start and End of an all-day CalendarItem are the instants of local midnight in the item's
    zone ([MS-OXWSMTGS] IsAllDayEvent; what the Mac sent for its own event): the stored zone, UTC
    when there is none. A row from before the date model (a Mac's own local-midnight instants, no
    zone) is read for the dates it stands for first. Timed events are served as stored.
    """
    start = values.get(fieldmaps.CALENDAR_START_TIME)
    if values.get(fieldmaps.CALENDAR_ALL_DAY) != "1" or not start:
        return
    zone = _stored_zone(values)
    first, last = start, values.get(fieldmaps.CALENDAR_END_TIME) or ""
    if not values.get(RECURRENCE_KEY):  # a series is left as stored (see meetings.item_times)
        first, last = allday.floating_span(first, last, zone)
    values[fieldmaps.CALENDAR_START_TIME], values[fieldmaps.CALENDAR_END_TIME] = allday.to_instants(
        first, last, zone
    )


def _calendar_values(item: Item, occurrence: OccurrenceView | None = None) -> dict[str, str | None]:
    """An appointment's stored values with its times as EWS serves them: an all-day event's dates
    as local-midnight instants, and an occurrence's own times (already instants) over them."""
    values = _property_values(item)
    serve_instants(values)
    # A busy status EWS marked NoData reads back as such (the stored status is Free for every
    # other reader; see fieldmaps.CALENDAR_BUSY_NO_DATA).
    busy_key = fieldmaps.CALENDAR_BUSY_STATUS
    values[busy_key] = fieldmaps.calendar_busy_value(
        values.get(busy_key), values.get(fieldmaps.CALENDAR_BUSY_NO_DATA)
    )
    if occurrence is not None:
        _occurrence_values(values, occurrence)
    return values


#: The calendar properties an occurrence's stored edit can override ([MS-ASCAL] 2.2.2.20
#: Exception), by the tag the edit is stored under.
_OCCURRENCE_OVERRIDES = {
    "BusyStatus": "eas:Calendar:BusyStatus",
    "AllDayEvent": fieldmaps.CALENDAR_ALL_DAY,
    "Sensitivity": "eas:Calendar:Sensitivity",
}


def _entry_text(entry: Mapping[str, object] | None, tag: str) -> str | None:
    value = entry.get(tag) if entry else None
    return value if isinstance(value, str) else None


def _occurrence_values(values: dict[str, str | None], view: OccurrenceView) -> None:
    """Lay one occurrence's own times and edits over the master's stored values (in place)."""
    values[fieldmaps.CALENDAR_START_TIME] = timefmt.strftime(view.start, "%Y%m%dT%H%M%SZ")
    values[fieldmaps.CALENDAR_END_TIME] = timefmt.strftime(view.end, "%Y%m%dT%H%M%SZ")
    for tag, key in _OCCURRENCE_OVERRIDES.items():
        if text := _entry_text(view.entry, tag):
            values[key] = text
    # The reminder: an empty one is the occurrence's alert OFF, not "inherit" (PD-13).
    armed, kept = fieldmaps.occurrence_reminder(
        view.entry,
        values.get(fieldmaps.CALENDAR_REMINDER_KEY) or None,
        values.get(fieldmaps.CALENDAR_REMINDER_KEPT_KEY) or None,
    )
    values[fieldmaps.CALENDAR_REMINDER_KEY] = armed
    values[fieldmaps.CALENDAR_REMINDER_KEPT_KEY] = kept


def _occurrence_body(view: OccurrenceView | None) -> tuple[str, bool] | None:
    """An occurrence's own notes ``(text, is_html)`` -- the ``Body`` its edit carries."""
    body = view.entry.get("Body") if view is not None and view.entry else None
    data = body.get("Data") if isinstance(body, dict) else None
    if not data or not isinstance(body, dict):
        return None
    return str(data), body.get("Type") == 2


def _occurrence_info(item: Item, series: Series, original: datetime, tag: str) -> str:
    """One ``t:OccurrenceInfoType`` element (``FirstOccurrence``, ``LastOccurrence``,
    ``Occurrence``): the occurrence's ItemId, where it is now, and where the pattern put it."""
    view = view_of(item, series, original)
    return (
        f"<t:{tag}><t:ItemId {occurrence_id_attrs(item, original)}/>"
        f"<t:Start>{_iso_utc(view.start)}</t:Start><t:End>{_iso_utc(view.end)}</t:End>"
        f"<t:OriginalStart>{_iso_utc(view.original_instant)}</t:OriginalStart></t:{tag}>"
    )


def _occurrence_details(item: Item, series: Series) -> list[str]:
    """FirstOccurrence, LastOccurrence and ModifiedOccurrences of a series (see
    :func:`_series_occurrences`); raises :data:`..occurrences.UNPLACEABLE` for one the calendar
    cannot place."""
    parts: list[str] = []
    first, last = series.bounds()
    if first is not None:
        parts.append(_occurrence_info(item, series, first, "FirstOccurrence"))
    if last is not None:
        parts.append(_occurrence_info(item, series, last, "LastOccurrence"))
    edited = [
        instant
        for key, entry in sorted(series.exceptions.items())
        if not entry.get("Deleted") and (instant := parse_instant(key)) is not None
    ]
    if edited:
        rows = "".join(_occurrence_info(item, series, at, "Occurrence") for at in edited)
        parts.append(f"<t:ModifiedOccurrences>{rows}</t:ModifiedOccurrences>")
    return parts


def _series_occurrences(item: Item, series: Series | None) -> list[str]:
    """The master-only recurrence detail, in CalendarItemType order: FirstOccurrence,
    LastOccurrence, ModifiedOccurrences, then DeletedOccurrences ([MS-OXWSMTGS] 2.2.4.6).

    First/Last are the first and last occurrence still in the series (Last only for a series
    that ends); ModifiedOccurrences lists the edited ones, the DeletedOccurrences the removed.
    """
    parts: list[str] = []
    if series is not None:
        try:
            parts.extend(_occurrence_details(item, series))
        except UNPLACEABLE:  # these optional elements are left out
            logger.warning("serializing: cannot place the occurrences of item %s", item.id)
            parts = []
    removed = sorted(series.deleted()) if series is not None else deleted_instances(item)

    def shown(instance: str) -> str:
        """The instant a removed occurrence's key is shown as (all-day: its local midnight)."""
        when = parse_instant(instance)
        if series is None or when is None:
            return instance
        return timefmt.strftime(series.real(when), "%Y%m%dT%H%M%SZ")

    gone = [
        f"<t:DeletedOccurrence><t:Start>{when}</t:Start></t:DeletedOccurrence>"
        for instance in removed
        if (when := fieldmaps.ews_datetime(shown(instance))) is not None
    ]
    if gone:
        parts.append(f"<t:DeletedOccurrences>{''.join(gone)}</t:DeletedOccurrences>")
    return parts


def _online_fragments(values: Mapping[str, str | None]) -> list[str]:
    """``t:ConferenceType`` / ``t:IsOnlineMeeting`` / ``t:MeetingWorkspaceUrl`` / ``t:NetShowUrl``
    ([MS-OXWSMTGS] 2.2.4.6) of an item that holds them -- an EWS client wrote them, or the
    invitation carried them ([MS-OXCICAL] 2.1.3.1.1.20.52-56). An item without them (everything an
    Apple client makes) serves none, so its shape is as it was."""
    parts: list[str] = []
    kind = (values.get(fieldmaps.CALENDAR_CONFERENCE_TYPE) or "").strip()
    if kind:
        parts.append(f"<t:ConferenceType>{xml_text(kind)}</t:ConferenceType>")
    flag = (values.get(fieldmaps.CALENDAR_ONLINE_MEETING) or "").strip()
    if flag in ("0", "1"):
        parts.append(f"<t:IsOnlineMeeting>{_bool(flag == '1')}</t:IsOnlineMeeting>")
    for tag, key in (
        ("MeetingWorkspaceUrl", fieldmaps.CALENDAR_MWS_URL),
        ("NetShowUrl", fieldmaps.CALENDAR_NETSHOW_URL),
    ):
        text = values.get(key)
        if text:
            parts.append(f"<t:{tag}>{xml_text(text)}</t:{tag}>")
    return parts


def _wall_clock_fragments(values: Mapping[str, str | None], generation: int) -> list[str]:
    """``t:StartWallClock`` / ``t:EndWallClock`` (Exchange 2013+, [MS-OXWSMTGS] 2.2.4.6): the start
    and end as the wall clock of the item's zone reads (no zone designator: ``10:00`` in London
    in July is ``T10:00:00``, not ``T09:00:00Z``). ``values`` carry the instants as EWS serves them
    (an all-day event: the local midnights)."""
    if generation < 2013:
        return []
    zone, _year = _zone_of_item(dict(values))
    parts: list[str] = []
    for tag, key in (
        ("StartWallClock", fieldmaps.CALENDAR_START_TIME),
        ("EndWallClock", fieldmaps.CALENDAR_END_TIME),
    ):
        compact = values.get(key)
        if not compact:
            continue
        try:
            local = utc_to_local_compact(compact, zone)
            moment = datetime.strptime(local, "%Y%m%dT%H%M%S")
        except ValueError:
            continue
        parts.append(f"<t:{tag}>{timefmt.strftime(moment, '%Y-%m-%dT%H:%M:%S')}</t:{tag}>")
    return parts


def _enhanced_location_fragments(
    values: Mapping[str, str | None], generation: int, derived: str = ""
) -> list[str]:
    """``t:EnhancedLocation`` (Exchange 2013+, [MS-OXWSMTGS] 2.2.4.12): what the item stores for
    it (DisplayName, Annotation, PostalAddress), else -- for an item or message whose location
    came by invitation, which can carry only LOCATION ([MS-OXCICAL] defines no property for the
    rest) -- the ``derived`` location text as its DisplayName."""
    if generation < 2013:
        return []
    element = fieldmaps.enhanced_location_xml(
        values.get(fieldmaps.CALENDAR_ENHANCED_LOCATION), derived
    )
    return [element] if element is not None else []


def _calendar_fields(
    item: Item,
    generation: int = 2013,
    occurrence: OccurrenceView | None = None,
) -> list[str]:
    """The CalendarItemType children, plus the ItemType reminder pair, each as its own fragment
    (:func:`serialize_item` puts them in schema sequence, [MS-OXWSMTGS] §2.2.4.6).

    ``generation`` (2007/2010/2013, from the request's RequestServerVersion) picks which
    time-zone elements an item with a stored zone carries: ``t:MeetingTimeZone`` (2007) or
    ``t:StartTimeZone``/``t:EndTimeZone`` (2010+) between Recurrence and AllowNewTimeProposal,
    and ``t:StartTimeZoneId``/``t:EndTimeZoneId`` (2013+) after it.

    A recurring master carries ``t:CalendarItemType`` RecurringMaster, its ``t:Recurrence`` and the
    First/Last/Modified/Deleted occurrence detail; with ``occurrence`` the same item is shown as
    that ONE occurrence (``Occurrence``, or ``Exception`` if it was edited): the occurrence's own
    Start/End/OriginalStart/RecurrenceId and edits over the master's fields, and none of the
    master-only recurrence elements.
    """
    stored = _property_values(item)
    values = _calendar_values(item, occurrence)
    # One location whichever protocol wrote it (the phone's structured DisplayName, else the
    # scalar): the same resolution the iMIP invitation uses.
    values[fieldmaps.CALENDAR_EFF_LOCATION_KEY] = location_text(item)
    own_location = _entry_text(occurrence.entry if occurrence else None, "Location")
    if own_location is not None:
        values[fieldmaps.CALENDAR_EFF_LOCATION_KEY] = own_location
    parts: list[str] = []
    for field in fieldmaps.CALENDAR_FIELDS:
        parts.extend(_mapped_fields(values, (field,)))
        if occurrence is not None and field.field == "UID":
            parts.append(
                f"<t:RecurrenceId>{_iso_utc(occurrence.original_instant)}</t:RecurrenceId>"
            )
        elif occurrence is not None and field.field == "End":
            parts.append(
                f"<t:OriginalStart>{_iso_utc(occurrence.original_instant)}</t:OriginalStart>"
            )
    rec_json = values.get(RECURRENCE_KEY)
    # Meeting truth ([MS-OXWSMTGS] §2.2.4.6): IsMeeting/IsCancelled precede
    # IsRecurring, MeetingRequestWasSent follows it, AppointmentState follows the
    # attendee lists. A personal appointment (MeetingStatus 0) reads all-false/0.
    status = meeting_status(item)
    attendees = _recipients(item, RecipientType.TO)
    parts.append(f"<t:IsMeeting>{'true' if status & MEETING_BIT else 'false'}</t:IsMeeting>")
    parts.append(f"<t:IsCancelled>{'true' if status & CANCELLED_BIT else 'false'}</t:IsCancelled>")
    parts.append(f"<t:IsRecurring>{'true' if rec_json else 'false'}</t:IsRecurring>")
    # The stored "invitations were sent" flag (PidLidFInvited): a meeting saved with SendToNone is
    # a meeting whose request was not sent. One stored before the flag existed has none and reads
    # as sent when it lists attendees.
    request_sent = meeting_request_was_sent(item)
    parts.append(
        f"<t:MeetingRequestWasSent>{'true' if request_sent else 'false'}</t:MeetingRequestWasSent>"
    )
    parts.extend(_mapped_fields(values, fieldmaps.CALENDAR_RESPONSE_FIELDS))
    series = _series_of(item) if rec_json and occurrence is None else None
    if occurrence is not None:
        kind = occurrence.kind
    else:
        kind = "RecurringMaster" if rec_json else "Single"
    parts.append(f"<t:CalendarItemType>{kind}</t:CalendarItemType>")
    mine = _my_response_type(item, occurrence.entry if occurrence is not None else None)
    if mine is not None:
        parts.append(mine)
    organizer_name = values.get(fieldmaps.CALENDAR_ORGANIZER_NAME) or ""
    organizer_email = values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL) or ""
    if not (organizer_name or organizer_email) and not status & RECEIVED_BIT:
        # An appointment nobody else organizes (a personal one, or one stored before the server
        # stamped its organizer) is the mailbox owner's own: Exchange names them on every item.
        organizer_name, organizer_email = _owner_identity(item)
    if organizer_name or organizer_email:
        box = _mailbox_element(organizer_name, organizer_email)
        parts.append(f"<t:Organizer>{box}</t:Organizer>")
    # attendee_type 2 is optional, 3 is a resource (a booked room — [MS-ASCAL]
    # AttendeeType / [MS-OXWSMTGS] Resources); anything else — including the EAS
    # rows that never set it — serves as required. Resources follow the two
    # attendee lists in the CalendarItemType schema sequence.
    # A received copy of a meeting organized on this server lists no Resources (the room is the
    # organizer's business, MTGS S01_TC08 R191; see :func:`_resources_shown`).
    received = bool(status & RECEIVED_BIT)
    show_resources = not received or _resources_shown(item, organizer_email)
    lists = (
        ("RequiredAttendees", [r for r in attendees if r.attendee_type not in (2, 3)]),
        ("OptionalAttendees", [r for r in attendees if r.attendee_type == 2]),
        ("Resources", [r for r in attendees if r.attendee_type == 3] if show_resources else []),
    )
    replied_at = response_times(item)
    # What attendees proposed (Exchange 2013+): for the series or a single meeting, theirs; for ONE
    # occurrence of a series, the new times proposed for that occurrence ([MS-OXOCAL] 2.2.4.10.5).
    proposals: dict[str, tuple[str, str]] | None = None
    if generation >= 2013:
        proposals = (
            occurrence_proposals(
                item, timefmt.strftime(occurrence.original_start.astimezone(UTC), "%Y%m%dT%H%M%SZ")
            )
            if occurrence is not None
            else attendee_proposals(item)
        )
    for tag, group in lists:
        if group:
            boxes = "".join(_attendee_element(item, r, replied_at, proposals) for r in group)
            parts.append(f"<t:{tag}>{boxes}</t:{tag}>")
    # AppointmentState carries the raw MeetingStatus bits (AppointmentStateType
    # 1/2/4 share the [MS-ASCAL] meanings); it follows the attendee lists and
    # precedes Recurrence in the schema sequence.
    parts.append(f"<t:AppointmentState>{status}</t:AppointmentState>")
    zone, year = _calendar_zone(values)
    if rec_json and occurrence is None:
        # The range starts on the STORED start (an all-day series' own date, not the instant its
        # zone's midnight is).
        recurrence = _recurrence_element(rec_json, stored.get(fieldmaps.CALENDAR_START_TIME), zone)
        if recurrence is not None:
            parts.append(recurrence)
            # What the series did to individual occurrences follows the pattern (CalendarItemType
            # order: Recurrence, FirstOccurrence, LastOccurrence, ModifiedOccurrences,
            # DeletedOccurrences, MeetingTimeZone).
            parts.extend(_series_occurrences(item, series))
    # Every item is IN a zone, and Exchange names it: the stored one, else UTC.
    item_zone, item_year = _zone_of_item(values)
    zone_before, zone_after = timezones.zone_elements_xml(item_zone, generation, item_year)
    # CalendarItemType order: Recurrence, ..., MeetingTimeZone, StartTimeZone, EndTimeZone,
    # ConferenceType, AllowNewTimeProposal, ..., StartTimeZoneId, EndTimeZoneId.
    parts.extend(zone_before)
    parts.extend(_mapped_fields(values, fieldmaps.CALENDAR_TAIL_FIELDS))
    parts.extend(zone_after)
    # The online-meeting facts, the creator's When text (the organizer's own copy only: a received
    # copy carries none, MTGS R1047), the EnhancedLocation, the wall clock, the busy status the
    # organizer intends for a received copy (Exchange 2013+), and when the attendee answered.
    parts.extend(_online_fragments(stored))
    when = stored.get(fieldmaps.CALENDAR_WHEN)
    if when and not received:
        parts.append(f"<t:When>{xml_text(when)}</t:When>")
    location = values.get(fieldmaps.CALENDAR_EFF_LOCATION_KEY) or ""
    parts.extend(_enhanced_location_fragments(stored, generation, location if received else ""))
    parts.extend(_wall_clock_fragments(values, generation))
    intended = stored.get(fieldmaps.CALENDAR_INTENDED_BUSY)
    if generation >= 2013 and intended and (name := fieldmaps.free_busy_status(intended)):
        parts.append(f"<t:IntendedFreeBusyStatus>{name}</t:IntendedFreeBusyStatus>")
    replied = stored.get("eas:Calendar:AppointmentReplyTime")
    if replied and (stamp := fieldmaps.ews_datetime(replied)) is not None:
        parts.append(f"<t:AppointmentReplyTime>{stamp}</t:AppointmentReplyTime>")
    return parts


def _recurrence_element(
    rec_json: str, start_time: str | None, zone: CalendarZone | None = None
) -> str | None:
    """t:Recurrence from the stored JSON, or None when it cannot be mapped.

    A garbage JSON blob, an unparseable StartTime (the range's StartDate), or
    an unmappable pattern all degrade to omitting t:Recurrence — the item still
    serves with IsRecurring=true rather than faulting. With the item's ``zone`` the range
    dates are the zone-LOCAL dates (a 23:30 New York start is the 5th there, the 6th in UTC).
    """
    try:
        rec = Recurrence.from_json(rec_json)
    except (ValueError, TypeError):
        return None
    start_date = _range_date(start_time, zone)
    if start_date is None:
        return None
    # An invitation's rule may leave the day to the start; no pattern of EWS can.
    return recurrence_to_ews(stated(rec, date.fromisoformat(start_date[:10])), start_date, zone)


def _range_date(compact: str | None, zone: CalendarZone | None) -> str | None:
    """An xs:date (``2026-07-10Z``) for a stored instant: its zone-local date when the item
    has a zone, else the UTC date (the zone-less behaviour)."""
    if zone is not None and compact:
        local = local_date_of_utc(compact, zone)
        if local is not None:
            return f"{local}Z"
    return fieldmaps.ews_date(compact or "")


# --------------------------------------------------------------------------- #
# Meeting messages (MeetingRequest / MeetingResponse / MeetingCancellation)
# --------------------------------------------------------------------------- #


def _associated_calendar_item(item: Item, uid: str | None) -> Item | None:
    """The mailbox's Calendar appointment sharing the request's UID, or None.

    A prior Accept/TentativelyAccept (either protocol) materialised the copy.
    The lookup runs through the item's own session — every serialized item is
    session-attached — so :func:`serialize_item` keeps its session-free
    signature.
    """
    if not uid:
        return None
    session = object_session(item)
    if session is None:  # pragma: no cover - serialized items are session-attached
        return None
    calendar = folder_by_role(session, item.mailbox_id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return None
    return existing_appointment(session, calendar, uid)


@dataclass(slots=True)
class _Meeting:
    """What one stored meeting message says about its meeting, read once per serialization."""

    #: The message's stored ``eas:Calendar:*`` rows (the invitation's own facts).
    values: dict[str, str | None]
    uid: str | None
    #: The mailbox's calendar appointment for this UID; None when there is none (declined away).
    copy: Item | None
    #: The occurrence a message about ONE occurrence names (its RECURRENCE-ID), else None.
    instance: datetime | None
    #: The series pattern (the stored Recurrence JSON) a message about a whole series carries.
    series_json: str | None
    #: ``values`` with the times as EWS speaks them: an all-day invitation's stored DATES as the
    #: instants of local midnight in its zone (:func:`serve_instants`), exactly as a CalendarItem
    #: serves them; a timed one as stored.
    served: dict[str, str | None] = dataclass_field(default_factory=dict)
    #: The rows that say whether the meeting is all-day and in which zone it is: the message's own,
    #: or -- for a message that carries no times of its own (a response) -- its calendar copy's.
    basis: dict[str, str | None] = dataclass_field(default_factory=dict)


def _meeting(c: _Ctx) -> _Meeting:
    """The :class:`_Meeting` of the item being serialized (built once, then shared by every
    builder of the same response)."""
    cached = c.memo.get("meeting")
    if isinstance(cached, _Meeting):
        return cached
    values = _property_values(c.item)
    uid = values.get(fieldmaps.CALENDAR_UID)
    copy = _associated_calendar_item(c.item, uid)
    # What says whether the meeting is all-day, and where: the message's own rows -- the copy in
    # the ORGANIZER's Sent Items taking the zone of the organizer's own meeting when the
    # invitation (VALUE=DATE) named none, so that both read the same instants -- or, for a message
    # that carries no times of its own (a response), the calendar copy's.
    basis = dict(values)
    if copy is not None and values.get(fieldmaps.CALENDAR_ALL_DAY) is None:
        basis = _property_values(copy)
    elif (
        copy is not None
        and values.get(fieldmaps.CALENDAR_ALL_DAY) == "1"
        and not values.get(fieldmaps.CALENDAR_TIMEZONE)
        and is_organizer_meeting(copy)
    ):
        held = _property_values(copy)
        for key in (fieldmaps.CALENDAR_TIMEZONE, fieldmaps.APPLE_CALENDAR_TIMEZONE_KEY):
            basis[key] = held.get(key)
    served = dict(values)
    for key in (fieldmaps.CALENDAR_TIMEZONE, fieldmaps.APPLE_CALENDAR_TIMEZONE_KEY):
        served[key] = basis.get(key)
    serve_instants(served)
    meeting = _Meeting(
        values=values,
        uid=uid,
        copy=copy,
        instance=parse_instant(values.get(fieldmaps.CALENDAR_RECURRENCE_ID)),
        series_json=values.get(RECURRENCE_KEY) or None,
        served=served,
        basis=basis,
    )
    c.memo["meeting"] = meeting
    return meeting


def _shown_instant(m: _Meeting, moment: datetime) -> datetime:
    """A stored moment of the meeting (an occurrence's original start) as the instant EWS speaks:
    itself for a timed meeting, the local midnight in its zone of the DATE an all-day meeting's
    floating moment names -- what B4's CalendarItem serves for ``RecurrenceId`` /
    ``OriginalStart`` (:func:`serve_instants`)."""
    if m.basis.get(fieldmaps.CALENDAR_ALL_DAY) != "1":
        return moment
    shown = allday.to_instant(timefmt.strftime(moment, "%Y%m%dT%H%M%SZ"), _stored_zone(m.basis))
    return parse_instant(shown) or moment


def _bool(flag: bool) -> str:
    return "true" if flag else "false"


def _resources_shown(item: Item, organizer_address: str | None) -> bool:
    """Whether a meeting message or received copy lists its Resources.

    The Meeting object an attendee holds has none: "Sendable, Resource object: 0x03 (only on the
    Meeting object in the organizer's Calendar folder)" ([MS-OXOCAL] 2.2.4.10.7; MTGS S01_TC08 R191,
    S01_TC02 R319) -- so a meeting organized by a mailbox of THIS server shows its room to its
    organizer alone. An invitation that came in by iCalendar from outside keeps the rows its
    ``ATTENDEE;CUTYPE=RESOURCE`` lines import as ([MS-OXCICAL] 2.1.3.1.1.20.2: type 0x03): a
    Google invite's room is still listed. The organizer's own copy of anything lists them."""
    if _owned_by_me(item, organizer_address):
        return True
    session = object_session(item)
    address = (organizer_address or "").strip()
    return not (session is not None and address and user_by_address(session, address) is not None)


def _owned_by_me(item: Item, address: str | None) -> bool:
    """Whether ``address`` is one of the addresses of the mailbox ``item`` sits in."""
    session = object_session(item)
    mailbox = session.get(Mailbox, item.mailbox_id) if session is not None else None
    if not address or mailbox is None:
        return False
    return address.strip().lower() in own_addresses(mailbox)


def _associated_attrs(m: _Meeting, *, occurrence: bool) -> str | None:
    """``t:AssociatedCalendarItemId`` attributes: the calendar copy a message is about -- or, for a
    message about ONE occurrence of a series the copy holds, that occurrence's own id (not with
    ``occurrence`` False: a cancelled occurrence has no id left, its message names the series)."""
    if m.copy is None:
        return None
    if occurrence and m.instance is not None and _series_of(m.copy) is not None:
        return occurrence_id_attrs(m.copy, m.instance)
    return _item_id_attrs(m.copy)


def _is_organizer_fragment(c: _Ctx, m: _Meeting) -> list[str]:
    """``t:IsOrganizer`` of a meeting message: the mailbox's owner organizes the meeting it is
    about. A request or cancellation names its organizer (the copy in the organizer's own Sent
    Items is theirs, an invitation received is not); an attendee's answer is addressed to the
    organizer, so it is the owner's when the calendar holds their own meeting."""
    if c.item.message_class.startswith("IPM.Schedule.Meeting.Resp"):
        mine = m.copy is not None and is_organizer_meeting(m.copy)
    else:
        mine = _owned_by_me(c.item, m.values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL))
    return [f"<t:IsOrganizer>{_bool(mine)}</t:IsOrganizer>"]


def _meeting_message_fragments(c: _Ctx, m: _Meeting) -> list[str]:
    """The MeetingMessageType children ([MS-OXWSMTGS] 2.2.4.15) every meeting message carries,
    each built only when the shape will carry it: ``AssociatedCalendarItemId`` (the calendar copy,
    or the occurrence of it the message is about), ``IsDelegated`` (the informational copy a
    delegate was given), ``IsOutOfDate`` (a later version of the meeting is already on the
    calendar, :func:`~pyexchangeserver.delivery.meeting_message_is_out_of_date`), ``UID``,
    ``RecurrenceId`` (the occurrence a message about ONE occurrence names), ``DateTimeStamp`` (the
    organizer's DTSTAMP) and ``IsOrganizer`` (a 2013 element: asked for by name it is always
    answered, in the Default set only for a 2013+ request)."""
    parts: list[str] = []
    cancellation = c.item.message_class == MEETING_CANCELLATION_CLASS
    if c.needs("AssociatedCalendarItemId"):
        attrs = _associated_attrs(m, occurrence=not cancellation)
        if attrs is not None:
            parts.append(f"<t:AssociatedCalendarItemId {attrs}/>")
    if c.needs("IsDelegated"):
        delegated = m.values.get(fieldmaps.CALENDAR_DELEGATE_COPY) == "1"
        parts.append(f"<t:IsDelegated>{_bool(delegated)}</t:IsDelegated>")
    if c.needs("IsOutOfDate"):
        stale = meeting_message_is_out_of_date(c.item, m.copy)
        parts.append(f"<t:IsOutOfDate>{_bool(stale)}</t:IsOutOfDate>")
    if m.uid:
        parts.append(f"<t:UID>{xml_text(m.uid)}</t:UID>")
    if m.instance is not None:
        parts.append(f"<t:RecurrenceId>{_iso_utc(_shown_instant(m, m.instance))}</t:RecurrenceId>")
    stamp = fieldmaps.ews_datetime(m.values.get(fieldmaps.CALENDAR_MESSAGE_STAMP) or "")
    if stamp is not None and c.needs("DateTimeStamp"):
        parts.append(f"<t:DateTimeStamp>{stamp}</t:DateTimeStamp>")
    if c.needs("IsOrganizer") and (
        "IsOrganizer" in c.wanted or timezones.server_generation(c.server_version) >= 2013
    ):
        parts.extend(_is_organizer_fragment(c, m))
    return parts


def _request_answer_fragments(c: _Ctx, m: _Meeting) -> list[str]:
    """``t:HasBeenProcessed`` and ``t:ResponseType`` of a meeting REQUEST: the user's answer so far,
    read off the calendar copy the request is about (for a request for ONE occurrence, that
    occurrence's own answer, else the series'). Answered -- accepted, tentative or declined -- is
    processed; a request whose copy is gone (a declined meeting leaves the calendar) says nothing
    of an answer."""
    answered = _copy_response(m.copy, m.values) if m.copy is not None else None
    parts: list[str] = []
    if c.needs("HasBeenProcessed"):
        processed = answered in (RESPONSE_TENTATIVE, RESPONSE_ACCEPTED, RESPONSE_DECLINED)
        parts.append(f"<t:HasBeenProcessed>{_bool(processed)}</t:HasBeenProcessed>")
    name = _response_type_name(answered)
    if c.needs("ResponseType") and name is not None:
        parts.append(f"<t:ResponseType>{name}</t:ResponseType>")
    return parts


def _intended_status(m: _Meeting) -> str:
    """``t:LegacyFreeBusyType`` of the busy status the organizer intends the attendee's copy to
    have ([MS-OXCICAL] 2.1.3.1.1.20.34; Busy when the invitation did not say)."""
    stored = (m.values.get(fieldmaps.CALENDAR_INTENDED_BUSY) or "2").strip()
    return fieldmaps.free_busy_status(stored) or "Busy"


def _guest_entries(values: Mapping[str, str | None]) -> list[tuple[str, str, int]]:
    """``(name, address, kind)`` of every guest the invitation named, in its order: kind 1 required,
    2 optional, 3 resource ([MS-OXCICAL] 2.1.3.1.1.20.2). The guest list stored with its names (the
    ATTENDEE ``CN``) first; a request stored before that held only the addresses, whose guests
    read as required and nameless. Unreadable storage names nobody."""
    for key in (fieldmaps.CALENDAR_GUESTS, fieldmaps.CALENDAR_INVITED):
        raw = values.get(key)
        try:
            loaded = json.loads(raw) if raw else []
        except ValueError:
            continue
        entries: list[tuple[str, str, int]] = []
        for guest in loaded if isinstance(loaded, list) else []:
            if isinstance(guest, dict):
                address = str(guest.get("Email") or "").strip()
                kind = guest.get("Type")
                entry = (str(guest.get("Name") or "").strip(), address, kind)
            else:
                address = guest.strip() if isinstance(guest, str) else ""
                entry = ("", address, 1)
            if address:
                entries.append((entry[0], entry[1], entry[2] if isinstance(entry[2], int) else 1))
        if entries:
            return entries
    return []


def _invited_attendees(values: Mapping[str, str | None], *, resources: bool = True) -> list[str]:
    """``t:RequiredAttendees`` / ``t:OptionalAttendees`` / ``t:Resources`` of an invitation: the
    guests it named, each with the name it gave, by role and in that schema order. The Resources
    are the organizer's to see (``resources``): a request an attendee holds lists none
    ([MS-OXOCAL] 2.2.4.10.7, MTGS S01_TC02 R319)."""
    guests = _guest_entries(values)
    parts: list[str] = []
    for tag, kind in (("RequiredAttendees", 1), ("OptionalAttendees", 2), ("Resources", 3)):
        if kind == 3 and not resources:
            continue
        group = [g for g in guests if (g[2] if g[2] in (2, 3) else 1) == kind]
        if group:
            boxes = "".join(
                f"<t:Attendee>{_mailbox_element(name, address)}</t:Attendee>"
                for name, address, _kind in group
            )
            parts.append(f"<t:{tag}>{boxes}</t:{tag}>")
    return parts


def _occurrence_calendar_type(
    instance: datetime | None, repeats: bool, copy: Item | None, start: datetime | None = None
) -> str:
    """``t:CalendarItemType`` of a meeting message: a series, a meeting that does not repeat, or
    ONE occurrence -- an exception when it is an occurrence the organizer changed (the calendar
    copy's series holds an edit of it, which an organizer's one-occurrence update is merged onto as
    one; with no series to look at, one the message moves off its place in the pattern), else a
    plain occurrence."""
    if instance is None:
        return "RecurringMaster" if repeats else "Single"
    series = _series_of(copy) if copy is not None else None
    if series is not None:
        entry = series.entry(instance) or {}
        return "Exception" if OCCURRENCE_EDITS & entry.keys() else "Occurrence"
    return "Exception" if start is not None and start != instance else "Occurrence"


def _series_fragments(c: _Ctx, m: _Meeting, *, with_detail: bool) -> list[str]:
    """``t:Recurrence`` of a message about a whole series (its stored pattern) and -- for a
    request, which carries them -- the First / Last / Modified / Deleted occurrences. Their ids are
    the calendar copy's occurrence ids when the mailbox holds the series (so they can be read and
    answered), else the message's own."""
    if not m.series_json:
        return []
    detail = with_detail and any(
        c.needs(tag)
        for tag in (
            "FirstOccurrence",
            "LastOccurrence",
            "ModifiedOccurrences",
            "DeletedOccurrences",
        )
    )
    if not (c.needs("Recurrence") or detail):
        return []
    zone, _year = _calendar_zone(m.values)
    start = m.values.get(fieldmaps.CALENDAR_START_TIME)
    recurrence = _recurrence_element(m.series_json, start, zone)
    if recurrence is None:
        return []
    parts = [recurrence]
    if detail:
        holder = m.copy if m.copy is not None and _series_of(m.copy) is not None else c.item
        parts.extend(_series_occurrences(holder, _series_of(c.item)))
    return parts


def _reminder_due_by(start: datetime | None, minutes: str) -> list[str]:
    """``ReminderDueBy``: ``start`` less the reminder's ``minutes``. Left out where there is no such
    instant: anybody can mail a meeting of the calendar's first days with an alert before it."""
    if start is None:
        return []
    try:
        due = start - timedelta(minutes=int(minutes))
    except OverflowError:
        return []
    return _simple("ReminderDueBy", _iso_utc(due))


def _reminder_fragments(m: _Meeting) -> list[str]:
    """The ItemType reminder children of a request: the alert the invitation carried (a VALARM,
    minutes before the start) -- ``ReminderIsSet``, ``ReminderMinutesBeforeStart``,
    ``ReminderDueBy``. An invitation with none leaves them at their "no reminder" defaults."""
    minutes = fieldmaps.reminder_minutes(m.values.get("eas:Calendar:Reminder") or "")
    if minutes is None:
        return []
    parts = [
        "<t:ReminderIsSet>true</t:ReminderIsSet>",
        f"<t:ReminderMinutesBeforeStart>{minutes}</t:ReminderMinutesBeforeStart>",
    ]
    start = parse_instant(m.served.get(fieldmaps.CALENDAR_START_TIME))
    parts.extend(_reminder_due_by(start, minutes))
    return parts


def _meeting_request_fields(c: _Ctx) -> list[str]:
    """The children a MeetingRequest carries past the Message fields: MeetingMessageType's
    (:func:`_meeting_message_fragments`), the request's own ([MS-OXWSMTGS] 2.2.4.12) and the
    ItemType reminder the invitation carried -- read from the ``eas:Calendar`` rows delivery
    stashed on the stored request, the calendar copy it is about and its place in the mailbox.
    ``IsResponseRequested`` is a MessageType element and is emitted in its own slot.

    The request's times and place are the meeting's (a series request: the first occurrence's; a
    request for ONE occurrence: that occurrence's own, with ``RecurrenceId`` and ``OriginalStart``
    naming where the pattern put it). Each child is built only when the shape will carry it, so a
    client that asks for ten of them is not made to wait for the other thirty.
    """
    m = _meeting(c)
    values = m.values
    need = c.needs
    parts = _meeting_message_fragments(c, m)
    parts.extend(_request_answer_fragments(c, m))
    parts.extend(_reminder_fragments(m))
    if need("MeetingRequestType"):
        # Outdated: a later version of the meeting is on the calendar. Else what delivery derived
        # ([MS-OXWSMTGS] MeetingRequestTypeType): FullUpdate (an update, the attendee has not
        # answered yet or it changes the meeting significantly) / InformationalUpdate (the
        # attendee had accepted it and the update asks for no new answer) / NewMeetingRequest.
        if meeting_message_is_out_of_date(c.item, m.copy):
            request_type = "Outdated"
        else:
            request_type = {"2": "FullUpdate", "3": "InformationalUpdate"}.get(
                _msg_prop(c.item, MEETING_MESSAGE_TYPE_KEY) or "", "NewMeetingRequest"
            )
        parts.append(f"<t:MeetingRequestType>{request_type}</t:MeetingRequestType>")
    if need("IntendedFreeBusyStatus"):
        status = _intended_status(m)
        parts.append(f"<t:IntendedFreeBusyStatus>{status}</t:IntendedFreeBusyStatus>")
    parts.extend(_mapped_fields(m.served, fieldmaps.MEETING_REQUEST_FIELDS))
    if m.instance is not None and need("OriginalStart"):
        shown = _shown_instant(m, m.instance)
        parts.append(f"<t:OriginalStart>{_iso_utc(shown)}</t:OriginalStart>")
    if need("IsAllDayEvent"):
        all_day = fieldmaps.ews_bool(values.get(fieldmaps.CALENDAR_ALL_DAY) or "0")
        parts.append(f"<t:IsAllDayEvent>{all_day}</t:IsAllDayEvent>")
    if need("LegacyFreeBusyStatus"):
        # The request message is Tentative until it is answered ([MS-OXOCAL] 3.1.4.7.2.1); the
        # organizer's own copy of it says what the organizer is.
        mine = _owned_by_me(c.item, values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL))
        busy = _intended_status(m) if mine else "Tentative"
        parts.append(f"<t:LegacyFreeBusyStatus>{busy}</t:LegacyFreeBusyStatus>")
    parts.append("<t:IsMeeting>true</t:IsMeeting><t:IsCancelled>false</t:IsCancelled>")
    repeats = bool(m.series_json) or m.instance is not None
    parts.append(f"<t:IsRecurring>{_bool(repeats)}</t:IsRecurring>")
    parts.append("<t:MeetingRequestWasSent>true</t:MeetingRequestWasSent>")
    start = parse_instant(values.get(fieldmaps.CALENDAR_START_TIME))
    kind = _occurrence_calendar_type(m.instance, bool(m.series_json), m.copy, start)
    parts.append(f"<t:CalendarItemType>{kind}</t:CalendarItemType>")
    # The user's answer so far, read off the Calendar copy this request is about (a request for ONE
    # occurrence: that occurrence's own answer, else the series'). A request whose copy is gone
    # (a declined meeting is removed from the calendar) says nothing.
    if m.copy is not None:
        mine_element = _my_response_element(_copy_response(m.copy, values))
        if mine_element is not None:
            parts.append(mine_element)
    organizer_name = values.get(fieldmaps.CALENDAR_ORGANIZER_NAME) or ""
    organizer_email = values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL) or ""
    if organizer_name or organizer_email:
        box = _mailbox_element(organizer_name, organizer_email)
        parts.append(f"<t:Organizer>{box}</t:Organizer>")
    # The guest list the invitation carried, names and roles included (the Resources only on the
    # organizer's own copy of it, in Sent Items).
    parts.extend(_invited_attendees(values, resources=_resources_shown(c.item, organizer_email)))
    shown_start = parse_instant(m.served.get(fieldmaps.CALENDAR_START_TIME))
    shown_end = parse_instant(m.served.get(fieldmaps.CALENDAR_END_TIME))
    if need("Duration") and shown_start is not None and shown_end is not None:
        parts.append(f"<t:Duration>{_xs_duration(shown_end - shown_start)}</t:Duration>")
    if need("AppointmentSequenceNumber"):
        sequence = (values.get("eas:Calendar:Sequence") or "").strip()
        number = sequence if sequence.isdigit() else "0"
        parts.append(f"<t:AppointmentSequenceNumber>{number}</t:AppointmentSequenceNumber>")
    if need("AppointmentState"):
        state = (values.get("eas:Calendar:MeetingStatus") or "").strip()
        state = state if state.isdigit() else "3"
        parts.append(f"<t:AppointmentState>{state}</t:AppointmentState>")
    parts.extend(_series_fragments(c, m, with_detail=True))
    # The zone the meeting is in, as a CalendarItem names it (B4): 2007 MeetingTimeZone, 2010+
    # Start / EndTimeZone, 2013+ the Ids too -- the zone the invitation named, else UTC. (The
    # response and cancellation types have no zone elements in their schemas.)
    before: list[str] = []
    after: list[str] = []
    zone_tags = ("MeetingTimeZone", "StartTimeZone", "EndTimeZone", "StartTimeZoneId")
    if any(need(tag) for tag in (*zone_tags, "EndTimeZoneId")):
        zone, year = _zone_of_item(m.basis)
        generation = timezones.server_generation(c.server_version)
        before, after = timezones.zone_elements_xml(zone, generation, year)
    parts.extend(before)
    # AllowNewTimeProposal is a late CalendarItemType/MeetingRequest field.
    parts.extend(_mapped_fields(values, fieldmaps.CALENDAR_TAIL_FIELDS))
    parts.extend(after)
    # What the invitation says of the online meeting, the place as Exchange 2013+ lists it, the
    # wall clock of the zone the meeting is in and that zone in words ([MS-OXWSMTGS] 2.2.4.17).
    generation = timezones.server_generation(c.server_version)
    parts.extend(_online_fragments(values))
    parts.extend(
        _enhanced_location_fragments(
            values, generation, (values.get(fieldmaps.SCALAR_LOCATION_KEY) or "").strip()
        )
    )
    if need("StartWallClock") or need("EndWallClock"):
        parts.extend(_wall_clock_fragments(m.served, generation))
    if need("TimeZone"):
        zone_for_text, text_year = _zone_of_item(m.basis)
        description = timezones.zone_description(zone_for_text, text_year)
        parts.append(f"<t:TimeZone>{xml_text(description)}</t:TimeZone>")
    return parts


def _allows_new_time_proposal(item: Item) -> bool:
    """Whether the meeting permits attendee new-time proposals (default True).

    Stored in the negative sense (DisallowNewTimeProposal): only an explicit "1"
    suppresses ProposeNewTime; an absent value means proposals are allowed.
    """
    for prop in item.properties:
        if prop.prop_key == fieldmaps.CALENDAR_DISALLOW_NEW_TIME_PROPOSAL:
            return prop.value_text != "1"
    return True


def _response_subject(m: _Meeting) -> tuple[dict[str, str | None], str | None]:
    """The times and place a MeetingResponse shows: its own when it carries them, else those of
    the meeting on the organizer's calendar -- the one occurrence an answer to ONE occurrence names
    (edits and all), else the series' first. All as EWS speaks times (an all-day meeting: the
    instants of its local midnights, as the CalendarItem serves them).
    ``(values to read Start / End from, location)``."""
    values = dict(m.served)
    if m.copy is None or (
        values.get(fieldmaps.CALENDAR_START_TIME) and values.get(fieldmaps.CALENDAR_END_TIME)
    ):
        return values, None
    series = _series_of(m.copy) if m.instance is not None else None
    if series is not None and m.instance is not None:
        try:
            occurrence = series.occurrence_at(m.instance)  # (real instants, whatever the series)
        except UNPLACEABLE:  # (F11) an occurrence past the calendar's end reads as the copy's own
            logger.warning("serializing: cannot place the occurrence of item %s", m.copy.id)
        else:
            compact = "%Y%m%dT%H%M%SZ"
            values[fieldmaps.CALENDAR_START_TIME] = timefmt.strftime(occurrence.start, compact)
            values[fieldmaps.CALENDAR_END_TIME] = timefmt.strftime(occurrence.end, compact)
            return values, _entry_text(occurrence.exception, "Location") or location_text(m.copy)
    about = _calendar_values(m.copy)
    values[fieldmaps.CALENDAR_START_TIME] = about.get(fieldmaps.CALENDAR_START_TIME)
    values[fieldmaps.CALENDAR_END_TIME] = about.get(fieldmaps.CALENDAR_END_TIME)
    return values, location_text(m.copy)


def _meeting_response_fields(c: _Ctx) -> list[str]:
    """The MeetingResponse children past the Message fields ([MS-OXWSMTGS] 2.2.4.13).

    MeetingMessageType's, ``ResponseType`` (the answer, from the message class), what the answer is
    about -- ``Start`` / ``End`` / ``Location`` / ``Recurrence`` / ``CalendarItemType`` of the
    meeting on the organizer's calendar (:func:`_response_subject`) -- and the attendee's
    counter-proposal (``ProposedStart`` / ``ProposedEnd``) when it makes one.
    """
    m = _meeting(c)
    parts = _meeting_message_fragments(c, m)
    response = _element_name(c.item.message_class, _RESPONSE_TYPE_BY_CLASS_PREFIX, "Unknown")
    parts.append(f"<t:ResponseType>{response}</t:ResponseType>")
    shown, location = _response_subject(m)
    parts.extend(_mapped_fields(shown, fieldmaps.MEETING_RESPONSE_FIELDS))
    if location:
        parts.append(f"<t:Location>{xml_text(location)}</t:Location>")
    if m.copy is not None:
        # What the answer is about is the organizer's meeting: its pattern (a series), its kind.
        held_values = _property_values(m.copy)
        held = _Meeting(held_values, m.uid, m.copy, m.instance, held_values.get(RECURRENCE_KEY))
        # (An answer to ONE occurrence still carries the series' pattern beside the RecurrenceId
        # that names the occurrence: MTGS S02_TC03 R909, "Implementation does support Recurrence
        # ... (Exchange 2013 and above follow this behavior)".)
        parts.extend(_series_fragments(c, held, with_detail=False))
        kind = _occurrence_calendar_type(m.instance, bool(held.series_json), m.copy)
        parts.append(f"<t:CalendarItemType>{kind}</t:CalendarItemType>")
    # The place the answer is about, as Exchange 2013+ lists it (DisplayName of the meeting's
    # location; [MS-OXCICAL] has no property for the rest).
    place = location or (location_text(m.copy) if m.copy is not None else "")
    parts.extend(
        _enhanced_location_fragments(
            _property_values(m.copy) if m.copy is not None else {},
            timezones.server_generation(c.server_version),
            place or "",
        )
    )
    return parts


def _meeting_cancellation_fields(c: _Ctx) -> list[str]:
    """The MeetingCancellation children past the Message fields ([MS-OXWSMTGS] 2.2.4.11):
    MeetingMessageType's, then the cancelled meeting's ``Start`` / ``End`` / ``Location``, the
    pattern of a cancelled series (``Recurrence``) and its ``CalendarItemType`` -- a series, a
    meeting that does not repeat, or the one occurrence the cancellation names -- read from the
    ``eas:Calendar`` rows delivery stashed on the stored ``IPM.Schedule.Meeting.Canceled``. No
    ``t:Organizer``: it is a MeetingRequestMessageType child, not a cancellation's.
    """
    m = _meeting(c)
    parts = _meeting_message_fragments(c, m)
    parts.extend(_mapped_fields(m.served, fieldmaps.MEETING_REQUEST_FIELDS))
    parts.extend(_series_fragments(c, m, with_detail=False))
    if c.needs("CalendarItemType"):
        start = parse_instant(m.values.get(fieldmaps.CALENDAR_START_TIME))
        kind = _occurrence_calendar_type(m.instance, bool(m.series_json), m.copy, start)
        parts.append(f"<t:CalendarItemType>{kind}</t:CalendarItemType>")
    # The place as Exchange 2013+ lists it: the cancelled meeting's location as its DisplayName.
    parts.extend(
        _enhanced_location_fragments(
            m.values,
            timezones.server_generation(c.server_version),
            (m.values.get(fieldmaps.SCALAR_LOCATION_KEY) or "").strip(),
        )
    )
    return parts


# --------------------------------------------------------------------------- #
# Recurrence (stored Recurrence model -> t:Recurrence)
# --------------------------------------------------------------------------- #

#: DayOfWeek bitmask bits ([MS-ASCAL] §2.2.2.15) -> DaysOfWeekType names.
_EWS_DAY_BITS = (
    (1, "Sunday"),
    (2, "Monday"),
    (4, "Tuesday"),
    (8, "Wednesday"),
    (16, "Thursday"),
    (32, "Friday"),
    (64, "Saturday"),
)
_DAY_NAMES = tuple(name for _bit, name in _EWS_DAY_BITS)
_WEEKEND = 65  # Sunday | Saturday
_DAY_OF_WEEK_INDEX = {1: "First", 2: "Second", 3: "Third", 4: "Fourth", 5: "Last"}
_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _days_of_week(mask: int) -> str | None:
    """DayOfWeek bitmask -> space-separated t:DaysOfWeek text, or None.

    The composite masks map to the DaysOfWeekType composites the relative
    monthly/yearly patterns use: every day (127) -> Day, Mon-Fri -> Weekday,
    Sat+Sun -> WeekendDay.
    """
    if mask == LAST_DAY_OF_MONTH:
        return "Day"
    if mask == WEEKDAYS:
        return "Weekday"
    if mask == _WEEKEND:
        return "WeekendDay"
    names = [name for bit, name in _EWS_DAY_BITS if mask & bit]
    return " ".join(names) if names else None


def _day_of_week_index(rec: Recurrence) -> str | None:
    """WeekOfMonth -> DayOfWeekIndexType; the last-day-of-month mask implies Last."""
    if rec.week_of_month is None:
        return "Last" if rec.day_of_week == LAST_DAY_OF_MONTH else None
    return _DAY_OF_WEEK_INDEX.get(rec.week_of_month)


def _month_name(month: int | None) -> str | None:
    return _MONTH_NAMES[month - 1] if month is not None and 1 <= month <= 12 else None


def _recurrence_pattern(rec: Recurrence) -> str | None:
    """The concrete t:*Recurrence pattern element, or None.

    Incomplete patterns (a weekly with no days, a monthly with no day) and
    unknown Type values yield None; the caller then omits t:Recurrence rather
    than emitting an element that fails schema validation.
    """
    interval = f"<t:Interval>{rec.interval or 1}</t:Interval>"
    days = _days_of_week(rec.day_of_week or 0)
    index = _day_of_week_index(rec)
    month = _month_name(rec.month_of_year)
    if rec.type == DAILY:
        return f"<t:DailyRecurrence>{interval}</t:DailyRecurrence>"
    if rec.type == WEEKLY and days is not None:
        first = ""
        if rec.first_day_of_week is not None and 0 <= rec.first_day_of_week <= 6:
            first = f"<t:FirstDayOfWeek>{_DAY_NAMES[rec.first_day_of_week]}</t:FirstDayOfWeek>"
        return (
            f"<t:WeeklyRecurrence>{interval}"
            f"<t:DaysOfWeek>{days}</t:DaysOfWeek>{first}</t:WeeklyRecurrence>"
        )
    if rec.type == MONTHLY and rec.day_of_month is not None:
        return (
            f"<t:AbsoluteMonthlyRecurrence>{interval}"
            f"<t:DayOfMonth>{rec.day_of_month}</t:DayOfMonth></t:AbsoluteMonthlyRecurrence>"
        )
    if rec.type == MONTHLY_NTH and days is not None and index is not None:
        return (
            f"<t:RelativeMonthlyRecurrence>{interval}<t:DaysOfWeek>{days}</t:DaysOfWeek>"
            f"<t:DayOfWeekIndex>{index}</t:DayOfWeekIndex></t:RelativeMonthlyRecurrence>"
        )
    if rec.type == YEARLY and rec.day_of_month is not None and month is not None:
        return (
            f"<t:AbsoluteYearlyRecurrence><t:DayOfMonth>{rec.day_of_month}</t:DayOfMonth>"
            f"<t:Month>{month}</t:Month></t:AbsoluteYearlyRecurrence>"
        )
    if rec.type == YEARLY_NTH and days is not None and index is not None and month is not None:
        return (
            f"<t:RelativeYearlyRecurrence><t:DaysOfWeek>{days}</t:DaysOfWeek>"
            f"<t:DayOfWeekIndex>{index}</t:DayOfWeekIndex>"
            f"<t:Month>{month}</t:Month></t:RelativeYearlyRecurrence>"
        )
    return None


def recurrence_to_ews(
    rec: Recurrence, start_date: str, zone: CalendarZone | None = None
) -> str | None:
    """The t:Recurrence element for a stored pattern ([MS-OXWSCDATA] §2.2.4).

    ``start_date`` is the xs:date (2026-07-10Z) the range carries — the model
    stores no start of its own, so callers derive it from the item's start
    time. The range is NumberedRecurrence when Occurrences is set, else
    EndDateRecurrence when Until parses, else NoEndRecurrence; an unmappable
    pattern yields None (tolerant, mirroring :func:`to_rrule`). With the item's ``zone`` an
    EndDate is the zone-local date of Until (the inverse of ``recurrence_from_ews``).
    """
    pattern = _recurrence_pattern(rec)
    if pattern is None:
        return None
    if rec.occurrences is not None:
        range_el = (
            f"<t:NumberedRecurrence><t:StartDate>{start_date}</t:StartDate>"
            f"<t:NumberOfOccurrences>{rec.occurrences}</t:NumberOfOccurrences>"
            f"</t:NumberedRecurrence>"
        )
    elif rec.until is not None and (end_date := _range_date(rec.until, zone)) is not None:
        range_el = (
            f"<t:EndDateRecurrence><t:StartDate>{start_date}</t:StartDate>"
            f"<t:EndDate>{end_date}</t:EndDate></t:EndDateRecurrence>"
        )
    else:
        range_el = f"<t:NoEndRecurrence><t:StartDate>{start_date}</t:StartDate></t:NoEndRecurrence>"
    return f"<t:Recurrence>{pattern}{range_el}</t:Recurrence>"


# --------------------------------------------------------------------------- #
# The response shape applied to one item
# --------------------------------------------------------------------------- #

_TAG = re.compile(r"<t:([A-Za-z0-9]+)")

#: Children :func:`serialize_item` places itself rather than taking from a builder.
_STRUCTURAL = frozenset({"MimeContent", "ItemId", "ExtendedProperty"})

#: ItemType children a task / appointment fills from its stored property bag (the ordered field
#: tables carry them), so they count as part of the class tail even though ItemType declares them.
_TAIL_ITEM_ELEMENTS = frozenset(
    {"Importance", "ReminderDueBy", "ReminderIsSet", "ReminderMinutesBeforeStart"}
)


def _tag_of(fragment: str) -> str:
    """The element local-name a ``<t:Name ...>`` fragment opens with."""
    match = _TAG.match(fragment)
    return match.group(1) if match is not None else ""


class _Fragments:
    """XML fragments grouped by the element they are, in the order they were added."""

    __slots__ = ("by_element",)

    def __init__(self) -> None:
        self.by_element: dict[str, list[str]] = {}

    def add(self, fragment: str) -> None:
        self.by_element.setdefault(_tag_of(fragment), []).append(fragment)

    def extend(self, fragments: Sequence[str]) -> None:
        for fragment in fragments:
            self.add(fragment)


@dataclass(slots=True)
class _Ctx:
    """What a builder needs to know about the item being serialized."""

    item: Item
    name: str
    shape: ItemShape
    #: The children of ``name`` the shape's AdditionalProperties ask for.
    wanted: frozenset[str]
    occurrence: OccurrenceView | None
    body_type: str | None
    server_version: str
    #: What the ItemShape asked of an HTML body (None: serve it as stored).
    html_rewrite: HtmlRewrite | None = None
    #: Whether the viewer may see private items in the item's mailbox (the caller's
    #: ``AccessContext.can_view_private``): what decides if a private calendar item listed beside
    #: this one (a conflicting meeting) is shown or masked. False unless the caller says.
    may_view_private: bool = False
    #: What one builder worked out and the others of the same response can reuse.
    memo: dict[str, object] = dataclass_field(default_factory=dict)

    @property
    def full(self) -> bool:
        return not self.shape.id_only

    def needs(self, element: str) -> bool:
        """Whether the response will carry ``element`` if the item has it."""
        return self.full or element in self.wanted


def item_subject(item: Item) -> str:
    """The Subject an item reads with: its own, else -- for a contact, whose Subject is its name
    ([MS-OXOCNTC] 2.2.1.11.1: the full name and company, PidTagNormalizedSubject) -- the name its
    DisplayName reads with."""
    if item.subject or item.message_class != "IPM.Contact":
        return item.subject
    return fieldmaps.contact_display_name(_property_values(item))


def _legacy_fragments(c: _Ctx) -> dict[str, list[str]]:
    """Every child the Default shape carries for this item, grouped by element name.

    This is the server's Default set per class -- a Message's recipients and flags, a
    CalendarItem's times, attendees and recurrence, a Contact's names ... -- exactly as before the
    response-shape model; :func:`serialize_item` takes all of it for a Default / AllProperties
    shape and only the requested children for IdOnly. Heavy children (Body, Attachments, the
    class tails) are built only when the shape will carry them.
    """
    item, name, occurrence = c.item, c.name, c.occurrence
    out = _Fragments()
    out.add(f"<t:ItemClass>{xml_text(item.message_class)}</t:ItemClass>")
    # An edited occurrence may carry its own title, sensitivity and notes.
    entry = occurrence.entry if occurrence is not None else None
    out.add(
        f"<t:Subject>{xml_text(_entry_text(entry, 'Subject') or item_subject(item))}</t:Subject>"
    )
    # t:Sensitivity only for the classes whose protocol stores one (appointments, tasks).
    sensitivity = _sensitivity_element(item, _entry_text(entry, "Sensitivity"))
    if sensitivity is not None:
        out.add(sensitivity)
    # t:Body is an ItemType-level element ([MS-OXWSCORE] §2.2.4.24), so every concrete item
    # element carries it -- a body reaches Contact/Task/CalendarItem/Post/DistributionList (e.g.
    # after an AppendToItemField), not only the Message family.
    if c.needs("Body"):
        body = _body_element(item, c.body_type, _occurrence_body(occurrence), c.html_rewrite)
        if body is not None:
            out.add(body)
    # The contact-photo bridge: a synthetic FileAttachment is combined with any real rows (sorted
    # first, the photo's high sentinel ordinal last) when either exists.
    # `_contact_photo_file_attachment` self-gates on message_class=="IPM.Contact" + a populated
    # Picture bag, so every other item and every photo-less Contact is unchanged.
    if c.needs("Attachments"):
        photo = _contact_photo_file_attachment(item)
        if item.attachments or photo is not None:
            out.add(_attachments_element(item, photo))
    if item.date_received is not None:
        out.add(f"<t:DateTimeReceived>{_iso_utc(item.date_received)}</t:DateTimeReceived>")
    if c.needs("Size"):  # (an item with no MIME is measured: not for a listing that never asks)
        out.add(f"<t:Size>{served_size(item)}</t:Size>")
    categories = _categories_element(item)
    if categories is not None:
        out.add(categories)
    tail = c.full or bool(c.wanted & (TAIL_ELEMENTS[name] | _TAIL_ITEM_ELEMENTS))
    if name in _MESSAGE_ELEMENTS:
        _message_fragments(c, out, tail)
    elif tail and name == "Contact":
        out.extend(_contact_fields(item, c.shape))
    elif tail and name == "Task":
        out.extend(_task_fields(item))
    elif tail and name == "CalendarItem":
        generation = timezones.server_generation(c.server_version)
        out.extend(_calendar_fields(item, generation, occurrence))
    elif tail and name == "DistributionList":
        out.extend(_distribution_list_fields(item))
    return out.by_element


def _message_fragments(c: _Ctx, out: _Fragments, tail: bool) -> None:
    """The Message family's own children (MessageType, and the meeting messages' additions)."""
    item, name = c.item, c.name
    if item.date_sent is not None:
        out.add(f"<t:DateTimeSent>{_iso_utc(item.date_sent)}</t:DateTimeSent>")
    out.add(f"<t:HasAttachments>{'true' if item.attachments else 'false'}</t:HasAttachments>")
    # t:ConversationId is an ItemType element. Always emitted; @Id is an MS-OXWSITEMID
    # storage-type-4 blob (the suite validates every @Id's storage type) recoverable to the same
    # guid the EAS value carries.
    out.add(f"<t:ConversationId Id={xml_attr(_conversation_id_attr(item))}/>")
    flag = _flag_element(item)
    if flag is not None:
        out.add(flag)
    # t:Sender leads the MessageType sequence. A send-on-behalf item has its own SENDER row; every
    # other message was sent by the person it is from, and Exchange says so (Sender is From) in the
    # Default set. A request that names message:Sender itself (Apple Mail 844 asks for it with every
    # message, IdOnly) is answered with the stored row only, exactly as it has been since the first
    # field pass: that response is kept until a capture shows what Mail does with the synthesized
    # one.
    senders = _recipients(item, RecipientType.SENDER)
    if c.full and not senders:
        senders = _recipients(item, RecipientType.ORIG)
    actual_sender = next(iter(senders), None)
    if actual_sender is not None:
        out.add(f"<t:Sender>{_message_mailbox(actual_sender)}</t:Sender>")
    for tag, kind in (
        ("ToRecipients", RecipientType.TO),
        ("CcRecipients", RecipientType.CC),
        ("BccRecipients", RecipientType.BCC),
    ):
        recipients = _recipients(item, kind)
        if recipients:
            boxes = "".join(_message_mailbox(r) for r in recipients)
            out.add(f"<t:{tag}>{boxes}</t:{tag}>")
    # (the read-receipt answer may need the message's headers: built only for a shape that carries
    # it, so a listing that asks for four columns never reads the MIME)
    if c.needs("IsReadReceiptRequested"):
        out.add(
            f"<t:IsReadReceiptRequested>{_read_receipt_requested(item)}</t:IsReadReceiptRequested>"
        )
    out.add(
        "<t:IsDeliveryReceiptRequested>"
        f"{_msg_prop(item, MSG_DELIVERY_RECEIPT) or 'false'}</t:IsDeliveryReceiptRequested>"
    )
    # t:ConversationIndex only when stored (legacy items stay byte-identical).
    if item.conversation_index is not None:
        encoded_index = base64.b64encode(item.conversation_index).decode("ascii")
        out.add(f"<t:ConversationIndex>{encoded_index}</t:ConversationIndex>")
    sender = next(iter(_recipients(item, RecipientType.ORIG)), None)
    if sender is not None:
        box = _mailbox_element(sender.display_name, sender.email_address)
        out.add(f"<t:From>{box}</t:From>")
    # The angle brackets are part of the stored Message-ID (Exchange emits them).
    if item.internet_message_id:
        out.add(f"<t:InternetMessageId>{xml_text(item.internet_message_id)}</t:InternetMessageId>")
    out.add(f"<t:IsRead>{'true' if item.is_read else 'false'}</t:IsRead>")
    response_requested = _msg_prop(item, MSG_RESPONSE_REQUESTED)
    if response_requested is None and name == "MeetingRequest":
        # IsResponseRequested is a MessageType element, so a MeetingRequest carries it among the
        # message fields. The organizer's request, as delivery stored it (RSVP /
        # X-MICROSOFT-ISRESPONSEREQUESTED), else the default: respond.
        asked = _msg_prop(item, fieldmaps.CALENDAR_RESPONSE_REQUESTED)
        response_requested = "false" if asked == "0" else "true"
    # Every other message: nobody asked for a response unless a client said so.
    out.add(f"<t:IsResponseRequested>{response_requested or 'false'}</t:IsResponseRequested>")
    references = _msg_prop(item, MSG_REFERENCES)
    if references is not None:
        out.add(f"<t:References>{xml_text(references)}</t:References>")
    reply_to = _recipients(item, RecipientType.REPLY_TO)
    if reply_to:
        boxes = "".join(_message_mailbox(r) for r in reply_to)
        out.add(f"<t:ReplyTo>{boxes}</t:ReplyTo>")
    if not tail:
        return
    if name == "MeetingRequest":
        out.extend(_meeting_request_fields(c))
    elif name == "MeetingResponse":
        out.extend(_meeting_response_fields(c))
    elif name == "MeetingCancellation":
        out.extend(_meeting_cancellation_fields(c))


# --------------------------------------------------------------------------- #
# Requested properties the Default set leaves out
# --------------------------------------------------------------------------- #
#
# A builder here answers ONE child of the schema sequence for an item whose shape asked for it by
# name and whose Default fragments did not already carry it: either a child Default never serves
# (ParentFolderId, DateTimeCreated, LastModifiedTime ...) or one Default serves only when stored
# but every Exchange item has (Sensitivity, Importance, an empty Body, IsRecurring on a task).
# A builder returns no fragments for an item it has no answer for; the element is then simply left
# out of the response.


def _simple(tag: str, text: str) -> list[str]:
    return [f"<t:{tag}>{xml_text(text)}</t:{tag}>"]


def _x_parent_folder_id(c: _Ctx) -> list[str]:
    """``t:ParentFolderId``: the item's folder, ChangeKey and all -- the id GetFolder answers."""
    folder = c.item.folder
    return [f"<t:ParentFolderId {_folder_id_attrs(folder)}/>"] if folder is not None else []


def _x_date_time_created(c: _Ctx) -> list[str]:
    return _simple("DateTimeCreated", _iso_utc(c.item.created_at))


def _x_last_modified_time(c: _Ctx) -> list[str]:
    """``t:LastModifiedTime``: every mutation stamps the item row, so this moves with an edit."""
    return _simple("LastModifiedTime", _iso_utc(c.item.updated_at))


def _has_attachments(item: Item) -> bool:
    """Whether the item has attachments -- a contact's photo is one ([MS-OXWSCONT])."""
    return bool(item.attachments) or _contact_photo_file_attachment(item) is not None


def _x_has_attachments(c: _Ctx) -> list[str]:
    return _simple("HasAttachments", "true" if _has_attachments(c.item) else "false")


def _x_date_time_sent(c: _Ctx) -> list[str]:
    sent = c.item.date_sent
    return _simple("DateTimeSent", _iso_utc(sent)) if sent is not None else []


def _x_sensitivity(c: _Ctx) -> list[str]:
    """Every item has a sensitivity; one that was never set is Normal. A mail message answers with
    what a client set, else what its ``Sensitivity`` header says."""
    mail = c.name in _MESSAGE_ELEMENTS
    return _simple("Sensitivity", message_sensitivity(c.item) if mail else "Normal")


def _x_importance(c: _Ctx) -> list[str]:
    """Every item has an importance. A mail message answers with what a client set, else what its
    ``Importance`` / ``X-Priority`` header says (the EAS surface serves a constant Normal); a
    task's is served from its stored one before this is reached. A calendar item answers with the
    importance of the meeting -- the one its invitation stated ([MS-OXCICAL] 2.1.3.1.1.20.17) or an
    EWS client set -- and Normal when it has none."""
    if c.name == "CalendarItem":
        return _simple("Importance", IMPORTANCE_NAMES[item_importance(c.item)])
    mail = c.name in _MESSAGE_ELEMENTS
    return _simple("Importance", message_importance(c.item) if mail else "Normal")


def _x_body(c: _Ctx) -> list[str]:
    """An item with no body still HAS one (an empty one), in the BodyType asked for."""
    kind = c.body_type if c.body_type in ("HTML", "Text") else "Text"
    return [f'<t:Body BodyType="{kind}"></t:Body>']


def _x_reminder_is_set(c: _Ctx) -> list[str]:
    """Items that carry no reminder of their own (mail, contacts ...) have it unset."""
    return _simple("ReminderIsSet", "false")


def _x_reminder_due_by(c: _Ctx) -> list[str]:
    """A calendar item's ReminderDueBy: its start less ReminderMinutesBeforeStart."""
    if c.name != "CalendarItem":
        return []
    values = _calendar_values(c.item, c.occurrence)
    minutes = fieldmaps.reminder_minutes(values.get("eas:Calendar:Reminder") or "")
    start = parse_instant(values.get(fieldmaps.CALENDAR_START_TIME) or "")
    return _reminder_due_by(start, minutes) if minutes is not None else []


def _folder_role(item: Item) -> str | None:
    return item.folder.special_role if item.folder is not None else None


#: The folders a message sits in that it did not arrive in: what the user wrote (Drafts), sent
#: (Sent Items) or is about to send (Outbox).
_AUTHORED_ROLES = frozenset(
    {SpecialFolder.DRAFTS.value, SpecialFolder.SENT.value, SpecialFolder.OUTBOX.value}
)


def _x_is_submitted(c: _Ctx) -> list[str]:
    """``t:IsSubmitted``: the item sits in the folder messages are submitted from -- the Outbox
    ([MS-OXWSCORE] 2.2.4.24)."""
    return _simple("IsSubmitted", "true" if _folder_role(c.item) == "outbox" else "false")


#: Message properties the EWS surface keeps for the two flags MAPI keeps in PidTagMessageFlags
#: (mfUnsent, mfUnmodified; [MS-OXCMSG] 2.2.1.6): a message CreateItem saved without sending it
#: anywhere but Drafts is still unsent, and a delivered message a client later edited is modified.
MSG_UNSENT = "ews:msg:Unsent"


def is_draft(item: Item) -> bool:
    """A message not yet sent ([MS-OXWSCORE] 2.2.4.24 IsDraft): in Drafts, or saved unsent into
    some other folder (CreateItem SaveOnly with a SavedItemFolderId)."""
    return _folder_role(item) == "drafts" or _msg_prop(item, MSG_UNSENT) == "1"


def is_unmodified(item: Item) -> bool:
    """A message nobody has edited since it was delivered or sent ([MS-OXWSCORE] 2.2.4.24
    IsUnmodified): an unsent draft is not, a message a client changed after delivery is not."""
    return not is_draft(item) and _msg_prop(item, MSG_MODIFIED) != "1"


def message_flags(item: Item) -> int:
    """PidTagMessageFlags ([MS-OXCMSG] 2.2.1.6) computed from the item, for every item class:
    mfRead, mfUnmodified, mfSubmitted (the Outbox, as t:IsSubmitted), mfUnsent, mfHasAttach and
    mfFAI (an associated item). mfFromMe (0x20) is left out: it needs the mailbox's addresses and
    the sender, which is a query per item, not a cheap read; mfNotifyRead / mfNotifyUnread belong
    to read receipts, which are never sent."""
    flags = 0
    if item.is_read:
        flags |= MF_READ
    if is_unmodified(item):
        flags |= MF_UNMODIFIED
    if _folder_role(item) == "outbox":
        flags |= MF_SUBMITTED
    if is_draft(item):
        flags |= MF_UNSENT
    if _has_attachments(item):
        flags |= MF_HAS_ATTACH
    if item.is_associated:
        flags |= MF_FAI
    return flags


def _x_is_draft(c: _Ctx) -> list[str]:
    """``t:IsDraft``; an item of any kind other than a message never is."""
    if c.name in _MESSAGE_ELEMENTS:
        if c.item.folder is None:
            return []
        return _simple("IsDraft", "true" if is_draft(c.item) else "false")
    return _simple("IsDraft", "false")


def _x_is_unmodified(c: _Ctx) -> list[str]:
    """``t:IsUnmodified``: true for a received or sent message that has not been edited; the
    other item kinds keep the flag false."""
    if c.name in _MESSAGE_ELEMENTS and c.item.folder is not None:
        return _simple("IsUnmodified", "true" if is_unmodified(c.item) else "false")
    return _simple("IsUnmodified", "false")


def _x_is_from_me(c: _Ctx) -> list[str]:
    """``t:IsFromMe``: the user who received the message also sent it ([MS-OXCMSG] mfFromMe --
    mail they sent themselves, not the copy filed in Sent Items or a draft)."""
    item = c.item
    if c.name not in _MESSAGE_ELEMENTS or _folder_role(item) in _AUTHORED_ROLES:
        return _simple("IsFromMe", "false")
    sender = next(iter(_recipients(item, RecipientType.ORIG)), None)
    session = object_session(item)
    mailbox = session.get(Mailbox, item.mailbox_id) if session is not None else None
    ours = own_addresses(mailbox) if mailbox is not None else frozenset()
    mine = sender is not None and (sender.email_address or "").strip().lower() in ours
    return _simple("IsFromMe", "true" if mine else "false")


def _x_false(tag: str) -> Callable[[_Ctx], list[str]]:
    """A builder for an ItemType flag this server never sets (``IsResend``, ``IsUnmodified``):
    a delivered or saved item is not a resend and counts as modified."""

    def build(c: _Ctx) -> list[str]:
        return _simple(tag, "false")

    return build


def _x_is_associated(c: _Ctx) -> list[str]:
    return _simple("IsAssociated", "true" if c.item.is_associated else "false")


def _recipient_display_name(session: Session | None, recipient: Recipient) -> str:
    """How a recipient reads in a ``DisplayTo`` / ``DisplayCc`` list: the name the item carries,
    else the name of the local mailbox the address belongs to (the directory resolves a bare
    address, as it does on Exchange), else the address."""
    name = (recipient.display_name or "").strip()
    if name:
        return name
    address = (recipient.email_address or "").strip()
    user = user_by_address(session, address) if session is not None and address else None
    return (user.display_name if user is not None else "").strip() or address


def display_list(item: Item, kind: RecipientType) -> str:
    """The display names of the recipients of one kind, joined by ``"; "`` ([MS-OXWSCORE]
    2.2.4.24 DisplayTo / DisplayCc)."""
    session = object_session(item)
    names = (_recipient_display_name(session, r) for r in _recipients(item, kind))
    return XML_ILLEGAL.sub("", "; ".join(name for name in names if name))


def _x_display_to(c: _Ctx) -> list[str]:
    return _simple("DisplayTo", display_list(c.item, RecipientType.TO)) if _is_mail(c) else []


def _x_display_cc(c: _Ctx) -> list[str]:
    return _simple("DisplayCc", display_list(c.item, RecipientType.CC)) if _is_mail(c) else []


def _is_mail(c: _Ctx) -> bool:
    return c.name in _MESSAGE_ELEMENTS


def _read_receipt_requested(item: Item) -> str:
    """``"true"``/``"false"``: what a client set, else whether the message asks for a read receipt
    (a ``Disposition-Notification-To`` header)."""
    stored = _msg_prop(item, MSG_READ_RECEIPT)
    if stored is not None:
        return stored
    raw = served_mime(item)
    asked = raw is not None and any(
        name.lower() == "disposition-notification-to" for name, _value in header_lines(raw)
    )
    return "true" if asked else "false"


def _x_conversation_topic(c: _Ctx) -> list[str]:
    """``t:ConversationTopic``: the subject without its Re:/Fw: prefixes -- what every message
    of the conversation has in common."""
    if not _is_mail(c):
        return []
    return _simple("ConversationTopic", XML_ILLEGAL.sub("", thread_topic(c.item.subject)))


def _message_verbs(c: _Ctx) -> list[str]:
    """The ways a message can be answered as a MESSAGE: Reply, Reply All and Forward (not for a
    draft or an outbox item, which nobody has sent yet); SuppressReadReceipt too while a read
    receipt it asked for is still owed."""
    item = c.item
    if _folder_role(item) in ("drafts", "outbox"):
        return []
    verbs = ["ReplyToItem", "ReplyAllToItem", "ForwardItem"]
    if not item.is_read and _read_receipt_requested(item) == "true":
        verbs.append("SuppressReadReceipt")
    return verbs


def _meeting_message_verbs(c: _Ctx) -> list[str]:
    """What a meeting message offers beyond the message verbs ([MS-OXWSMTGS] 2.2.4.17 / .11).

    A REQUEST received in the mailbox can be answered: Accept, Tentatively Accept and Decline, and
    ProposeNewTime unless the organizer disallowed counter-proposals. Not one that is out of date
    (answering it is :data:`ErrorCalendarMeetingRequestIsOutOfDate`), not the organizer's own copy
    in Sent Items and not the informational copy a delegate holds. A received CANCELLATION offers
    RemoveItem, which takes the cancelled meeting off the calendar.
    """
    item = c.item
    received = _folder_role(item) not in _AUTHORED_ROLES
    delegated = _msg_prop(item, fieldmaps.CALENDAR_DELEGATE_COPY) == "1"
    if not received or delegated:
        return []
    if c.name == "MeetingCancellation":
        return ["RemoveItem"]
    if c.name != "MeetingRequest":
        return []
    m = _meeting(c)
    if meeting_message_is_out_of_date(item, m.copy) or _owned_by_me(
        item, m.values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL)
    ):
        return []
    verbs = ["AcceptItem", "TentativelyAcceptItem", "DeclineItem"]
    if _allows_new_time_proposal(item):
        verbs.append("ProposeNewTime")
    return verbs


def _calendar_verbs(c: _Ctx) -> list[str]:
    """What an appointment offers ([MS-OXWSMTGS]): an attendee's copy of a meeting (that is not
    cancelled) can be answered -- Accept, Tentatively Accept, Decline; the organizer's sent meeting
    can be cancelled (CancelCalendarItem). A personal appointment, a cancelled meeting, one
    occurrence of the organizer's series and an unsent meeting offer nothing."""
    item = c.item
    status = meeting_status(item)
    if not status & MEETING_BIT or status & CANCELLED_BIT:
        return []
    if status & RECEIVED_BIT:
        return ["AcceptItem", "TentativelyAcceptItem", "DeclineItem"]
    if c.occurrence is None and meeting_request_was_sent(item):
        return ["CancelCalendarItem"]
    return []


def _x_response_objects(c: _Ctx) -> list[str]:
    """``t:ResponseObjects``: the response objects an item can be answered with -- the verbs
    the server can perform on it, by what it is and who the mailbox's owner is to it (see
    :func:`_message_verbs`, :func:`_meeting_message_verbs`, :func:`_calendar_verbs`). An item with
    none says nothing."""
    item = c.item
    if c.name == "CalendarItem":
        verbs = _calendar_verbs(c)
    elif c.name in ("MeetingRequest", "MeetingCancellation", "MeetingResponse"):
        verbs = [*_meeting_message_verbs(c), *_message_verbs(c)]
    elif c.name == "Message" and item.message_class.startswith("IPM.Note"):
        verbs = _message_verbs(c)
    else:
        return []
    if not verbs:
        return []
    return [f"<t:ResponseObjects>{''.join(f'<t:{verb}/>' for verb in verbs)}</t:ResponseObjects>"]


def _owner_identity(item: Item) -> tuple[str, str]:
    """``(display name, address)`` of the mailbox ``item`` sits in -- ``("", "")`` when unknown."""
    session = object_session(item)
    mailbox = session.get(Mailbox, item.mailbox_id) if session is not None else None
    if mailbox is None:
        return "", ""
    return mailbox.owner.display_name or "", mailbox.owner.primary_address


def _owner_box(item: Item) -> str | None:
    """The ``t:Mailbox`` of the mailbox the item is filed in (its owner), or None."""
    session = object_session(item)
    mailbox = session.get(Mailbox, item.mailbox_id) if session is not None else None
    if mailbox is None:
        return None
    owner = mailbox.owner
    return _mailbox_element(
        owner.display_name or owner.primary_address, owner.primary_address, mailbox_type="Mailbox"
    )


def _received(tag: str) -> Callable[[_Ctx], list[str]]:
    """A builder for ``t:ReceivedBy`` / ``t:ReceivedRepresenting`` -- the mailbox a delivered
    message was delivered to (no delegate is involved, so both name the owner); a draft, a sent
    copy or a message the server never delivered has neither."""

    def build(c: _Ctx) -> list[str]:
        item = c.item
        if not _is_mail(c) or item.date_received is None or _folder_role(item) in _AUTHORED_ROLES:
            return []
        box = _owner_box(item)
        return [f"<t:{tag}>{box}</t:{tag}>"] if box is not None else []

    return build


#: ``t:EffectiveRights`` of an item ([MS-OXWSCDATA] 2.2.4.29) for the mailbox owner: read, change
#: and delete it; it cannot hold other items.
_OWNER_ITEM_RIGHTS = (
    "<t:EffectiveRights>"
    "<t:CreateAssociated>false</t:CreateAssociated>"
    "<t:CreateContents>false</t:CreateContents>"
    "<t:CreateHierarchy>false</t:CreateHierarchy>"
    "<t:Delete>true</t:Delete>"
    "<t:Modify>true</t:Modify>"
    "<t:Read>true</t:Read>"
    "<t:ViewPrivateItems>true</t:ViewPrivateItems>"
    "</t:EffectiveRights>"
)


def _x_effective_rights(c: _Ctx) -> list[str]:
    return [_OWNER_ITEM_RIGHTS]


def header_lines(raw: bytes) -> list[tuple[str, str]]:
    """The ``(name, unfolded value)`` header fields of RFC 5322 bytes, in message order.

    Decoded leniently (a header may hold raw 8-bit text) and stripped of what XML cannot carry; a
    line that is not ``name: value`` is skipped.
    """
    block = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
    text = XML_ILLEGAL.sub("", block.decode("utf-8", errors="replace"))
    unfolded = re.sub(r"\r?\n(?=[ \t])", "", text)
    fields: list[tuple[str, str]] = []
    for line in re.split(r"\r?\n", unfolded):
        name, colon, value = line.partition(":")
        if colon and name and not name[0].isspace() and " " not in name:
            fields.append((name, value.strip()))
    return fields


def _x_internet_message_headers(c: _Ctx) -> list[str]:
    """``t:InternetMessageHeaders``: the message's header fields (all of them, or the ones an
    IndexedFieldURI ``item:InternetMessageHeader`` named by header name)."""
    raw = served_mime(c.item) if c.name in _MESSAGE_ELEMENTS else None
    if raw is None:
        return []
    only = c.shape.entry_keys("InternetMessageHeaders")
    lowered = {name.lower() for name in only} if only is not None else None
    headers = "".join(
        f"<t:InternetMessageHeader HeaderName={xml_attr(name)}>{xml_text(value)}"
        "</t:InternetMessageHeader>"
        for name, value in header_lines(raw)
        if lowered is None or name.lower() in lowered
    )
    return [f"<t:InternetMessageHeaders>{headers}</t:InternetMessageHeaders>"] if headers else []


def _x_mime_header(tag: str, header: str) -> Callable[[_Ctx], list[str]]:
    """A builder for a message child the stored MIME carries as a header (``References``,
    ``In-Reply-To``): received mail has the header although only EWS-created mail has the
    stored property Default reads."""

    def build(c: _Ctx) -> list[str]:
        raw = served_mime(c.item) if c.name in _MESSAGE_ELEMENTS else None
        if raw is None:
            return []
        value = next((v for n, v in header_lines(raw) if n.lower() == header), "")
        return _simple(tag, value) if value else []

    return build


def _x_in_reply_to(c: _Ctx) -> list[str]:
    """``t:InReplyTo``: what a client set on the message, else the header of its stored MIME."""
    stored = _msg_prop(c.item, MSG_IN_REPLY_TO) if c.name in _MESSAGE_ELEMENTS else None
    if stored:
        return _simple("InReplyTo", stored)
    return _x_mime_header("InReplyTo", "in-reply-to")(c)


def _x_original_start(c: _Ctx) -> list[str]:
    """``t:OriginalStart`` of an item that is not an occurrence: where it started."""
    if c.name != "CalendarItem":
        return []
    when = fieldmaps.ews_datetime(_calendar_values(c.item).get(fieldmaps.CALENDAR_START_TIME) or "")
    return _simple("OriginalStart", when) if when is not None else []


def _x_appointment_reply_time(c: _Ctx) -> list[str]:
    """``t:AppointmentReplyTime``: when the user answered, once they have."""
    if c.name != "CalendarItem":
        return []
    stored = _msg_prop(c.item, "eas:Calendar:AppointmentReplyTime")
    when = fieldmaps.ews_datetime(stored) if stored else None
    return _simple("AppointmentReplyTime", when) if when is not None else []


def _x_appointment_sequence_number(c: _Ctx) -> list[str]:
    """``t:AppointmentSequenceNumber``: the iMIP SEQUENCE the meeting is at (0 until revised)."""
    if c.name != "CalendarItem":
        return []
    text = (calendar_prop(c.item, "Sequence") or "").strip()
    return _simple("AppointmentSequenceNumber", text if text.isdigit() else "0")


def _x_is_recurring(c: _Ctx) -> list[str]:
    """A task that does not repeat says so (Default only says so when it does)."""
    return _simple("IsRecurring", "false") if c.name == "Task" else []


def _xs_duration(delta: timedelta) -> str:
    """``xs:duration`` of a span: ``PT1H30M``, ``P1D`` (a negative span reads as none)."""
    total = max(0, int(delta.total_seconds()))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    time = "".join(f"{n}{unit}" for n, unit in ((hours, "H"), (minutes, "M"), (seconds, "S")) if n)
    return "P" + (f"{days}D" if days else "") + (f"T{time}" if time else "" if days else "T0S")


def _x_duration(c: _Ctx) -> list[str]:
    """``t:Duration`` of an appointment: how long it lasts, from its (or its occurrence's) Start
    and End."""
    if c.name != "CalendarItem":
        return []
    values = _calendar_values(c.item, c.occurrence)
    start = parse_instant(values.get(fieldmaps.CALENDAR_START_TIME) or "")
    end = parse_instant(values.get(fieldmaps.CALENDAR_END_TIME) or "")
    if start is None or end is None:
        return []
    return _simple("Duration", _xs_duration(end - start))


def _x_date_time_stamp(c: _Ctx) -> list[str]:
    """``t:DateTimeStamp`` of an appointment: when it was last stamped (iCalendar DTSTAMP)."""
    if c.name != "CalendarItem":
        return []
    stamp = fieldmaps.ews_datetime(calendar_prop(c.item, "DtStamp") or "")
    return _simple("DateTimeStamp", stamp) if stamp is not None else []


def _x_is_organizer(c: _Ctx) -> list[str]:
    """``t:IsOrganizer`` of an appointment: the user organizes it -- every appointment that
    names no other organizer, as a personal one. A 2013 element: asked for by name it is always
    answered, among the Default set only for a 2013+ request."""
    if c.name != "CalendarItem":
        return []
    if "IsOrganizer" not in c.wanted and timezones.server_generation(c.server_version) < 2013:
        return []
    organizer = (_property_values(c.item).get(fieldmaps.CALENDAR_ORGANIZER_EMAIL) or "").strip()
    session = object_session(c.item)
    mailbox = session.get(Mailbox, c.item.mailbox_id) if session is not None else None
    mine = not organizer or (mailbox is not None and organizer.lower() in own_addresses(mailbox))
    return _simple("IsOrganizer", "true" if mine else "false")


#: The most appointments a calendar may hold for the meetings next to a meeting to be worked out
#: (each answer reads the whole calendar once; a response that lists thousands skips it).
_MAX_NEIGHBOUR_SCAN = 5000

#: BusyStatus digits that leave the time free ([MS-ASCAL] 2.2.2.8: 0 Free, 4 Working elsewhere): an
#: appointment shown so does not conflict with, or sit next to, a meeting.
_NOT_BUSY = ("0", "4")


def _calendar_appointments(session: Session, mailbox_id: int) -> list[Item]:
    """The mailbox's calendar appointments, read once per state of the mailbox.

    Every answer about the meetings next to a meeting scans them all; a response that serializes
    many items (a listing asking for the counts) must not read the calendar again for each. The
    list is kept on the session under the mailbox's change watermark, so the first change made in
    it (any mutation allocates a change number) retires it.
    """
    calendar = folder_by_role(session, mailbox_id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return []
    key = (mailbox_id, current_watermark(session, mailbox_id))
    cache: dict[tuple[int, int], list[Item]] = session.info.setdefault("ews_calendar_scan", {})
    if key not in cache:
        cache.clear()
        cache[key] = list(
            session.scalars(
                select(Item)
                .where(
                    Item.folder_id == calendar.id, Item.message_class.startswith("IPM.Appointment")
                )
                .options(selectinload(Item.properties))
                .limit(_MAX_NEIGHBOUR_SCAN + 1)
            )
        )
    return cache[key]


#: The conflicting and the adjacent calendar items of a meeting (see :func:`_neighbours`).
_Neighbours = tuple[list[CalendarViewEntry], list[CalendarViewEntry]]


def _neighbours(c: _Ctx) -> _Neighbours | None:
    """The calendar items that CONFLICT with the meeting being serialized (overlap its time) and
    those ADJACENT to it (end when it starts or start when it ends), each by start; None when
    that cannot be said -- a response that is not about a time, or a calendar too large to scan.

    [MS-OXWSMTGS] 2.2.4.6 / .12: the calendar items that conflict with, and are next to, the
    meeting. The meeting itself (its own calendar copy, by UID, for a request) and anything
    cancelled or shown as free are not neighbours; a series' occurrences are, one by one.
    """
    if "neighbours" in c.memo:
        return cast("_Neighbours | None", c.memo["neighbours"])
    result: _Neighbours | None = None
    item = c.item
    session = object_session(item)
    if c.name == "MeetingRequest":
        values = _meeting(c).served  # (the times as served: an all-day meeting's real instants)
    elif c.name == "CalendarItem":
        values = _calendar_values(item, c.occurrence)
    else:
        values = {}
    start = parse_instant(values.get(fieldmaps.CALENDAR_START_TIME))
    end = parse_instant(values.get(fieldmaps.CALENDAR_END_TIME))
    uid = values.get(fieldmaps.CALENDAR_UID)
    if (
        session is not None
        and start is not None
        and end is not None
        and not meeting_status(item) & CANCELLED_BIT
    ):
        appointments = _calendar_appointments(session, item.mailbox_id)
        if len(appointments) <= _MAX_NEIGHBOUR_SCAN:
            others = [
                a
                for a in appointments
                if a.id != item.id
                and not (uid and calendar_prop(a, "UID") == uid and meeting_status(a) & MEETING_BIT)
                and not meeting_status(a) & CANCELLED_BIT
                and (calendar_prop(a, "BusyStatus") or "2") not in _NOT_BUSY
            ]
            near = timedelta(seconds=1)
            try:
                rows = calendar_view(others, start - near, end + near)
            except UNPLACEABLE:
                # A meeting at the very edge of the calendar has no neighbours to name (F11):
                # no counts are served.
                logger.warning("serializing: cannot find the neighbours of item %s", item.id)
            else:
                conflicting = [r for r in rows if r.start < end and r.end > start]
                adjacent = [r for r in rows if r.end == start or r.start == end]
                result = (conflicting, adjacent)
    c.memo["neighbours"] = result
    return result


def _x_conflicting_meeting_count(c: _Ctx) -> list[str]:
    neighbours = _neighbours(c)
    if neighbours is None:
        return []
    return _simple("ConflictingMeetingCount", str(len(neighbours[0])))


def _x_adjacent_meeting_count(c: _Ctx) -> list[str]:
    neighbours = _neighbours(c)
    if neighbours is None:
        return []
    return _simple("AdjacentMeetingCount", str(len(neighbours[1])))


#: What a conflicting / adjacent meeting is listed with: enough to say what and when. (Not the
#: whole item: its own conflict lists would be listed in turn.)
_NEIGHBOUR_SHAPE = ItemShape(
    base="IdOnly",
    fields=frozenset(
        {
            "item:ItemClass",
            "item:Subject",
            "calendar:Start",
            "calendar:End",
            "calendar:IsAllDayEvent",
            "calendar:LegacyFreeBusyStatus",
            "calendar:Location",
            "calendar:IsMeeting",
            "calendar:CalendarItemType",
            "calendar:MyResponseType",
            "calendar:Organizer",
        }
    ),
)


def _neighbour_list(c: _Ctx, tag: str, index: int) -> list[str]:
    """``t:ConflictingMeetings`` / ``t:AdjacentMeetings``: the calendar items themselves, listed
    when the shape asks for them by name (or asks for everything); none, no element -- the array
    cannot be empty. A private neighbour is listed in full for a viewer who may see private
    items in this mailbox (its owner, an impersonator, a delegate with ViewPrivateItems --
    :meth:`~pyexchangeserver.ews.access.AccessContext.can_view_private`, the rule GetItem and
    FindItem apply) and masked for anyone else."""
    if tag not in c.wanted and c.shape.base != "AllProperties":
        return []
    neighbours = _neighbours(c)
    if neighbours is None or not neighbours[index]:
        return []
    items = "".join(
        serialize_item(
            row.item,
            _NEIGHBOUR_SHAPE,
            occurrence=row.occurrence,
            mask_private=is_private(row.item) and not c.may_view_private,
        )
        for row in neighbours[index]
    )
    return [f"<t:{tag}>{items}</t:{tag}>"]


def _x_conflicting_meetings(c: _Ctx) -> list[str]:
    return _neighbour_list(c, "ConflictingMeetings", 0)


def _x_adjacent_meetings(c: _Ctx) -> list[str]:
    return _neighbour_list(c, "AdjacentMeetings", 1)


#: Child element -> builder, consulted for a requested child the Default fragments lack.
_EXTRA_BUILDERS: dict[str, Callable[[_Ctx], list[str]]] = {
    "ParentFolderId": _x_parent_folder_id,
    "Sensitivity": _x_sensitivity,
    "Body": _x_body,
    "Importance": _x_importance,
    "IsSubmitted": _x_is_submitted,
    "IsDraft": _x_is_draft,
    "IsFromMe": _x_is_from_me,
    "IsResend": _x_false("IsResend"),
    "IsUnmodified": _x_is_unmodified,
    "IsAssociated": _x_is_associated,
    "DisplayTo": _x_display_to,
    "DisplayCc": _x_display_cc,
    "ConversationTopic": _x_conversation_topic,
    "ResponseObjects": _x_response_objects,
    "ReceivedBy": _received("ReceivedBy"),
    "ReceivedRepresenting": _received("ReceivedRepresenting"),
    "EffectiveRights": _x_effective_rights,
    "Duration": _x_duration,
    "DateTimeStamp": _x_date_time_stamp,
    "IsOrganizer": _x_is_organizer,
    "InternetMessageHeaders": _x_internet_message_headers,
    "InReplyTo": _x_in_reply_to,
    "References": _x_mime_header("References", "references"),
    "DateTimeSent": _x_date_time_sent,
    "DateTimeCreated": _x_date_time_created,
    "ReminderDueBy": _x_reminder_due_by,
    "ReminderIsSet": _x_reminder_is_set,
    "HasAttachments": _x_has_attachments,
    "LastModifiedTime": _x_last_modified_time,
    "OriginalStart": _x_original_start,
    "IsRecurring": _x_is_recurring,
    "AppointmentReplyTime": _x_appointment_reply_time,
    "AppointmentSequenceNumber": _x_appointment_sequence_number,
    "ConflictingMeetingCount": _x_conflicting_meeting_count,
    "AdjacentMeetingCount": _x_adjacent_meeting_count,
    "ConflictingMeetings": _x_conflicting_meetings,
    "AdjacentMeetings": _x_adjacent_meetings,
}


#: The ItemType (and MessageType) children Exchange puts in every Default / AllProperties answer
#: whether or not anything was stored for them: the builders above answer them, and
#: answer them truthfully -- a flag the server never sets is false, the importance of an item that
#: never had one is Normal. A builder with nothing to say for an item's class (a contact has no
#: DisplayTo) says nothing. The class-specific ones (a Message's Sender, a CalendarItem's
#: IsResponseRequested ...) are built with the class's own fragments.
_ALWAYS_SENT = frozenset(
    {
        "ParentFolderId",
        "Sensitivity",
        "Importance",
        "IsSubmitted",
        "IsDraft",
        "IsFromMe",
        "IsResend",
        "IsUnmodified",
        "DateTimeCreated",
        "ResponseObjects",
        "ReminderIsSet",
        "DisplayCc",
        "DisplayTo",
        "HasAttachments",
        "LastModifiedTime",
        "IsAssociated",
        "ConversationTopic",
        "ReceivedBy",
        "ReceivedRepresenting",
        "Duration",
        "DateTimeStamp",
        "IsOrganizer",
        "ConflictingMeetingCount",
        "AdjacentMeetingCount",
        "ConflictingMeetings",
        "AdjacentMeetings",
    }
)


def _exported_mime(item: Item) -> bytes | None:
    """The MIME of a contact / task / list / appointment / post, produced from the stored item
    (:func:`.itemmime.export_mime`) for the request that asks for MimeContent of one."""
    values = _property_values(item)
    owner = _owner_identity(item)
    organizer = (
        values.get(fieldmaps.CALENDAR_ORGANIZER_NAME) or "",
        values.get(fieldmaps.CALENDAR_ORGANIZER_EMAIL) or "",
    )
    return export_mime(item, owner, organizer if organizer[1] else owner)


def serialize_listed_item(
    item: Item,
    shape: ItemShape,
    *,
    mask_private: bool,
    may_view_private: bool,
    extended_field_uris: Sequence[ExtendedFieldURI],
    server_version: str,
    occurrence: OccurrenceView | None = None,
) -> str:
    """:func:`serialize_item` for one item of a list (FindItem, SyncFolderItems). An item that
    cannot be read (:mod:`..unreadable`) is listed by its id alone: the rest of the folder arrives,
    and a GetItem of that id says what is wrong with it."""
    try:
        return serialize_item(
            item,
            shape,
            mask_private=mask_private,
            may_view_private=may_view_private,
            extended_field_uris=extended_field_uris,
            server_version=server_version,
            occurrence=occurrence,
        )
    except UNREADABLE:
        logger.exception("listing: item %s cannot be read, only its id is served", item.id)
        return serialize_item(item, "IdOnly", occurrence=occurrence)


def serialize_item(
    item: Item,
    shape: str | ItemShape,
    *,
    include_mime: bool = False,
    body_type: str | None = None,
    mask_private: bool = False,
    may_view_private: bool = False,
    extended_field_uris: Sequence[ExtendedFieldURI] = (),
    server_version: str = DEFAULT_REQUEST_VERSION,
    occurrence: OccurrenceView | None = None,
    html_rewrite: HtmlRewrite | None = None,
) -> str:
    """One concrete ``t:*`` item element in the requested shape.

    ``shape`` is the request's :class:`~.itemshape.ItemShape` -- its BaseShape and the
    AdditionalProperties it names -- or just a BaseShape name (``"IdOnly"`` for the id-only answer
    a mutation returns). The response is the BaseShape's children PLUS every requested child the
    item has ([MS-OXWSCORE] §3.1.4.4): ``IdOnly`` is the ItemId and exactly those children;
    ``Default`` and ``AllProperties`` are the server's Default set for the item's class
    (:func:`_legacy_fragments`) and whatever the request names beyond it. A requested child that
    does not belong to the item's type, or that the item has no value for, is left out. The
    children come out in the schema sequence of the concrete type (:data:`.itemshape.SEQUENCES`).

    ``t:MimeContent`` and ``t:Size`` describe the MIME :func:`~pyexchangeserver.compose.served_mime`
    hands out -- the stored bytes, or the TNEF-expanded copy of a message whose winmail.dat was
    unwrapped at delivery (macOS Mail reads attachments from the MIME, not from ``t:Attachments``).
    MimeContent follows ``include_mime`` (§3.1.4.4: independently of BaseShape) or a
    ``item:MimeContent`` FieldURI; ``t:ExtendedProperty`` comes from ``extended_field_uris``.

    ``may_view_private`` is whether the viewer may see private items in this item's mailbox (the
    owner, an impersonator, a delegate with ViewPrivateItems): the private calendar items listed
    beside a meeting (``ConflictingMeetings`` / ``AdjacentMeetings``) are masked for anyone else.
    It is separate from ``mask_private``, which says whether THIS item is masked.

    ``server_version`` is the request's RequestServerVersion; it selects the calendar
    time-zone elements a CalendarItem with a stored zone carries (see ``_calendar_fields``).
    ``occurrence`` shows a recurring master as one of its occurrences (a GetItem addressed by
    ``t:OccurrenceItemId`` or an occurrence ItemId): its own ItemId, times and edits.

    The element name is chosen by message class (CalendarItem/Contact/Task/
    MeetingRequest/MeetingResponse, else Message). Contact, Task and CalendarItem append their
    class fields from :mod:`.fieldmaps` ([MS-OXWSCONT] / [MS-OXWSTASK] / [MS-OXWSMTGS]), mapped
    out of the stored EAS property bag; the meeting messages append theirs after the Message
    fields, extending MessageType per [MS-OXWSMTGS].
    """
    request = shape if isinstance(shape, ItemShape) else ItemShape(base=shape)
    name = _element_name(item.message_class, _ITEM_ELEMENT_BY_CLASS_PREFIX, "Message")
    wanted = request.requested(name)
    full = not request.id_only
    id_attrs = _item_id_attrs(item, occurrence)
    if mask_private:
        # Delegate without ViewPrivateItems: a stub carrying only identity, with the
        # subject masked and body/recipients/attachments withheld (B1, locked). An IdOnly request
        # gets the stub's children it asked for. This holds whatever else the request carries:
        # IncludeMimeContent would hand out the stored MIME, which holds the private content.
        stub = [f"<t:ItemId {id_attrs}/>"]
        if full or "ItemClass" in wanted:
            stub.append(f"<t:ItemClass>{xml_text(item.message_class)}</t:ItemClass>")
        if full or "Subject" in wanted:
            stub.append("<t:Subject>Private Appointment</t:Subject>")
        return xml_clean(f"<t:{name}>{''.join(stub)}</t:{name}>")

    ctx = _Ctx(
        item=item,
        name=name,
        shape=request,
        wanted=wanted,
        occurrence=occurrence,
        body_type=body_type,
        server_version=server_version,
        html_rewrite=html_rewrite,
        may_view_private=may_view_private,
    )
    # t:ExtendedProperty for each requested AdditionalProperties URI (the 0x1090 flag bridge and
    # plain xprops). mask_private items never emit them (parity with the Default-shape mask stub,
    # which withholds xprops).
    ext_parts = (
        []
        if mask_private
        else [
            value
            for uri in extended_field_uris
            if (value := _extended_value(item, uri)) is not None
        ]
    )
    served = served_mime(item) if include_mime or "MimeContent" in wanted else None
    if served is None and (include_mime or "MimeContent" in wanted) and export_kind(item):
        served = _exported_mime(item)
    legacy = _legacy_fragments(ctx) if full or wanted else {}

    parts: list[str] = []
    for element in SEQUENCES[name]:
        if element == "MimeContent":
            if served is not None:
                encoded = base64.b64encode(served).decode("ascii")
                parts.append(f'<t:MimeContent CharacterSet="UTF-8">{encoded}</t:MimeContent>')
        elif element == "ItemId":
            parts.append(f"<t:ItemId {id_attrs}/>")
        elif element == "ExtendedProperty":
            parts.extend(ext_parts)
        else:
            asked = element in wanted
            fragments = legacy.get(element) if full or asked else None
            if (
                not fragments
                and (asked or (full and element in _ALWAYS_SENT))
                and (builder := _EXTRA_BUILDERS.get(element)) is not None
            ):
                fragments = builder(ctx)
            parts.extend(fragments or ())
    known = set(SEQUENCES[name])
    orphans = [fragment for tag, group in legacy.items() if tag not in known for fragment in group]
    if orphans:  # pragma: no cover - the order cross-check test keeps this empty
        logger.warning(
            "%s built children outside its schema sequence: %s",
            name,
            sorted({_tag_of(fragment) for fragment in orphans}),
        )
        parts.extend(orphans)
    # Every stored string went through xml_text(); this is the net for the ones that reach the
    # fragment by another route (the field tables in :mod:`.fieldmaps`, an extended property).
    return xml_clean(f"<t:{name}>{''.join(parts)}</t:{name}>")
