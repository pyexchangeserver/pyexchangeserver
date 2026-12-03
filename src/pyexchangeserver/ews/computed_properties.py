"""MAPI properties the server computes, served as ``t:ExtendedProperty`` on folders and items.

A client names a property it wants in a shape's ``AdditionalProperties`` with a
``t:ExtendedFieldURI`` ([MS-OXWSXPROP] 2.2.4.1). Items can carry client-set properties (stored,
:mod:`pyexchangeserver.ews.extended_property`); a folder cannot, and some properties are not
anyone's to set -- Exchange computes them. macOS 27 Mail (``AppleExchangeWebServices/844 Mail``)
asks for two of them on every folder in its first SyncFolderHierarchy and exits about a second after
an answer that has neither:

* ``PropertyTag 0x0FFF`` ``Binary`` -- PidTagEntryId ([MS-OXPROPS] 2.684): the folder's Folder
  EntryID, or an item's Message EntryID (:mod:`pyexchangeserver.ews.entryid`). Computed for an item
  too, and so not the client's to set: an UpdateItem write or delete of it is refused with
  ErrorInvalidPropertySet and a CreateItem that carries it drops it (see :func:`is_entry_id_uri`).
* ``PropertyTag 0x10F4`` ``Boolean`` -- PidTagAttributeHidden ([MS-OXPROPS] 2.611): whether the
  folder is hidden, from the folder's special role (:func:`pyexchangeserver.store.special_folders
  .is_hidden_folder`); a user-created folder is not.

Exchange also answers the folder properties that are plain columns of the folder row, and so does
this module (:func:`folder_property_value`): PidTagDisplayName 0x3001 (String), PidTagContainerClass
0x3613 (String; none for a folder without a class), PidTagFolderType 0x3601 (Integer: 0 root, 1
generic), PidTagContentCount 0x3602 and PidTagContentUnreadCount 0x3603 (Integer) and
PidTagSubfolders 0x360A (Boolean). The same lookup is what a FindFolder ``m:Restriction`` on an
ExtendedFieldURI reads.

The tag may be written in any form :func:`~pyexchangeserver.ews.extended_property.tag_number`
reads (hex or decimal), and is echoed back exactly as the client wrote it. A property the server has
no value for -- another tag, a named property, the wrong ``PropertyType`` -- is simply omitted, as
Exchange omits an unset property; it is never an error.
"""

from __future__ import annotations

import base64

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..store import Folder, Item
from ..store.special_folders import ROOT_ROLES, SpecialFolder, is_hidden_folder
from .entryid import encode_folder_entryid, encode_message_entryid
from .extended_property import ExtendedFieldURI, extended_property_xml, names_tag

#: PidTagEntryId ([MS-OXPROPS] 2.684) -- property id 0x0FFF, PtypBinary.
PID_TAG_ENTRY_ID = 0x0FFF
#: PidTagAttributeHidden ([MS-OXPROPS] 2.611) -- property id 0x10F4, PtypBoolean.
PID_TAG_ATTRIBUTE_HIDDEN = 0x10F4


def is_entry_id_uri(uri: ExtendedFieldURI) -> bool:
    """True iff ``uri`` names PidTagEntryId (0x0FFF, Binary) in any spelling of the tag."""
    return names_tag(uri, PID_TAG_ENTRY_ID, "Binary")


#: PidTagMessageFlags ([MS-OXPROPS] 2.789, [MS-OXCMSG] 2.2.1.6) -- 0x0E07, PtypInteger32.
PID_TAG_MESSAGE_FLAGS = 0x0E07
#: PidTagMessageFlags bits the server computes or accepts ([MS-OXCMSG] 2.2.1.6).
MF_READ = 0x1
MF_UNMODIFIED = 0x2
MF_SUBMITTED = 0x4
MF_UNSENT = 0x8
MF_HAS_ATTACH = 0x10
MF_FAI = 0x40
# mfFromMe (0x20), mfNotifyRead / mfNotifyUnread (0x100 / 0x200) and the other bits are NOT
# computed: mfFromMe needs the mailbox's addresses and the sender (a query per item), the
# notification bits belong to read receipts, which this server never sends (owner rule).


def parse_message_flags(text: str) -> int | None:
    """The integer a PidTagMessageFlags value holds: decimal first (``"01"`` is a valid xs:int),
    then ``0x`` hex; None when it is neither."""
    text = text.strip()
    for base in (10, 0):
        try:
            return int(text, base)
        except ValueError:
            continue
    return None


def is_message_flags_uri(uri: ExtendedFieldURI) -> bool:
    """True iff ``uri`` names PidTagMessageFlags (0x0E07, Integer) in any spelling of the tag.

    It is not an opaque property: mfRead is the item's ``is_read`` and the other bits are computed
    from the item (:func:`pyexchangeserver.ews.serializers.message_flags`). A write sets
    ``is_read`` only; nothing is ever stored under it."""
    return names_tag(uri, PID_TAG_MESSAGE_FLAGS, "Integer")


#: PidTagDisplayName ([MS-OXPROPS] 2.667) -- 0x3001, PtypString.
PID_TAG_DISPLAY_NAME = 0x3001
#: PidTagFolderType ([MS-OXPROPS] 2.727) -- 0x3601, PtypInteger32: 0 root, 1 generic, 2 search.
PID_TAG_FOLDER_TYPE = 0x3601
#: PidTagContentCount ([MS-OXPROPS] 2.642) -- 0x3602, PtypInteger32.
PID_TAG_CONTENT_COUNT = 0x3602
#: PidTagContentUnreadCount ([MS-OXPROPS] 2.643) -- 0x3603, PtypInteger32.
PID_TAG_CONTENT_UNREAD_COUNT = 0x3603
#: PidTagSubfolders ([MS-OXPROPS] 2.1040) -- 0x360A, PtypBoolean.
PID_TAG_SUBFOLDERS = 0x360A
#: PidTagContainerClass ([MS-OXPROPS] 2.636) -- 0x3613, PtypString.
PID_TAG_CONTAINER_CLASS = 0x3613

#: Message-class prefixes of the PIM items. They are never "unread mail": Exchange reports a
#: Calendar, Contacts, Tasks, Notes or Journal folder's unread count as 0 whatever their read
#: flag says (the store defaults a new item's flag to unread).
_PIM_CLASS_PREFIXES = (
    "IPM.Appointment",
    "IPM.Contact",
    "IPM.DistList",
    "IPM.Task",
    "IPM.StickyNote",
    "IPM.Activity",
)

#: Folders whose contents are drafts being composed, not mail received: their items carry no
#: unread count ([MS-OXWSFOLD] UnreadCount: the Message items "that have IsRead false" -- a
#: draft is the client's own text, read by definition).
_NO_UNREAD_ROLES = frozenset({SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value})


def folder_item_counts(session: Session, folder: Folder) -> tuple[int, int]:
    """``(TotalCount, UnreadCount)`` of a folder -- normal items only, FAI items are invisible.

    The unread count is that of the MAIL in the folder ([MS-OXWSFOLD] 3.1.4.1: "the sum of all
    MessageType and PostItemType items with IsRead false"): never a draft (the Drafts and Outbox
    folders count none) and never a PIM item (:data:`_PIM_CLASS_PREFIXES`).
    """
    total = session.scalar(
        select(func.count())
        .select_from(Item)
        .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
    )
    if folder.special_role in _NO_UNREAD_ROLES:
        return total or 0, 0
    unread = session.scalar(
        select(func.count())
        .select_from(Item)
        .where(
            Item.folder_id == folder.id,
            Item.is_associated.is_(False),
            Item.is_read.is_(False),
            *(~Item.message_class.startswith(prefix) for prefix in _PIM_CLASS_PREFIXES),
        )
    )
    return total or 0, unread or 0


def child_folder_count(session: Session, folder: Folder) -> int:
    """The number of folders directly under ``folder`` (ChildFolderCount)."""
    count = session.scalar(
        select(func.count())
        .select_from(Folder)
        .where(Folder.mailbox_id == folder.mailbox_id, Folder.parent_fid == folder.fid)
    )
    return count or 0


def folder_property_value(session: Session, folder: Folder, uri: ExtendedFieldURI) -> str | None:
    """The value of the folder property a ``t:ExtendedFieldURI`` names, as the string it is served
    with, or None when the server has no value for it (another tag, a named property, the wrong
    ``PropertyType``, a folder without a container class).

    One lookup for both users: ``t:ExtendedProperty`` answers (:func:`folder_property_xml`) and the
    FindFolder restriction evaluator (:mod:`pyexchangeserver.ews.folder_restriction`).
    """
    if is_entry_id_uri(uri):
        return base64.b64encode(encode_folder_entryid(folder.mailbox_id, folder.fid)).decode(
            "ascii"
        )
    if names_tag(uri, PID_TAG_ATTRIBUTE_HIDDEN, "Boolean"):
        return "true" if is_hidden_folder(folder.special_role) else "false"
    if names_tag(uri, PID_TAG_DISPLAY_NAME, "String"):
        return folder.display_name
    if names_tag(uri, PID_TAG_CONTAINER_CLASS, "String"):
        return folder.folder_class or None
    if names_tag(uri, PID_TAG_FOLDER_TYPE, "Integer"):
        return "0" if folder.special_role in {role.value for role in ROOT_ROLES} else "1"
    if names_tag(uri, PID_TAG_CONTENT_COUNT, "Integer"):
        return str(folder_item_counts(session, folder)[0])
    if names_tag(uri, PID_TAG_CONTENT_UNREAD_COUNT, "Integer"):
        return str(folder_item_counts(session, folder)[1])
    if names_tag(uri, PID_TAG_SUBFOLDERS, "Boolean"):
        return "true" if child_folder_count(session, folder) else "false"
    return None


def folder_property_xml(session: Session, folder: Folder, uri: ExtendedFieldURI) -> str | None:
    """The ``t:ExtendedProperty`` for a requested URI on a folder, or None to omit it."""
    value = folder_property_value(session, folder, uri)
    return extended_property_xml(uri, value) if value is not None else None


def item_property_xml(item: Item, uri: ExtendedFieldURI) -> str | None:
    """The ``t:ExtendedProperty`` for a requested URI on an item that the server computes, or None.

    Only PidTagEntryId is computed for an item: the Message EntryID of the item's own id inside the
    folder it resides in. Everything else a client asks for is a stored property
    (:func:`pyexchangeserver.ews.serializers._extended_value`).
    """
    if not is_entry_id_uri(uri):
        return None
    entry_id = encode_message_entryid(item.mailbox_id, item.folder.fid, item.mid)
    return extended_property_xml(uri, base64.b64encode(entry_id).decode("ascii"))
