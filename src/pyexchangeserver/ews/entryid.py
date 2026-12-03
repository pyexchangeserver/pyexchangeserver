"""MAPI EntryIDs for folders and messages ([MS-OXCDATA] section 2.2.4).

``PidTagEntryId`` (0x0FFF, Binary) is the identifier a MAPI client keeps for a folder or message.
Real Exchange returns it as an EWS extended property for every folder and item, and macOS 27 Mail
(``AppleExchangeWebServices/844 Mail``) asks for it in its very first SyncFolderHierarchy -- so it
must be a well-formed EntryID, not a stand-in. Two layouts are implemented, both with every
multi-byte field written exactly as the spec's tables show (offsets are from the start of the
EntryID):

Folder EntryID, 46 bytes ([MS-OXCDATA] 2.2.4.1)::

    0   Flags          4  = 0 (a long-term EntryID)
    4   ProviderUID   16  the mailbox's GUID (private store: the RopLogon MailboxGuid)
    20  FolderType     2  = 0x0001 eitLTPrivateFolder, little-endian
    22  DatabaseGuid  16  the store GUID the folder's ReplicaId maps to
    38  GlobalCounter  6  the folder's id (our ``fid``), big-endian
    44  Pad            2  = 0

Message EntryID, 70 bytes ([MS-OXCDATA] 2.2.4.2)::

    0   Flags                 4  = 0
    4   ProviderUID          16  the mailbox's GUID
    20  MessageType           2  = 0x0007 eitLTPrivateMessage, little-endian
    22  FolderDatabaseGuid   16
    38  FolderGlobalCounter   6  the id (``fid``) of the folder the message resides in
    44  Pad                   2  = 0
    46  MessageDatabaseGuid  16
    62  MessageGlobalCounter  6  the message's id (our ``mid``)
    68  Pad                   2  = 0

The last 24 bytes of a folder EntryID and the two 24-byte tails of a message EntryID are a
LongTermID ([MS-OXCDATA] 2.2.1.3.1): a Global Identifier (GUID + 6-byte counter) plus 2 pad bytes.
A GlobalCounter is a GLOBCNT ([MS-OXCFXICS] 2.2.2.5), whose most significant byte comes first.

GUIDs. Every 16-byte UID/GUID field is a FlatUID -- the GUID in its little-endian
("mixed-endian") layout, :attr:`uuid.UUID.bytes_le` ([MS-OXCDATA] 2.5.1) -- which is also how
Exchange writes a MailboxGuid and how a .NET ``Guid.ToByteArray()`` lays one out.

* ProviderUID is :func:`~pyexchangeserver.ews.oxwsitemid.mailbox_guid` -- the very GUID the
  [MS-OXWSITEMID] moniker of every FolderId/ItemId already carries. On a real server the EWS id's
  moniker and the EntryID's ProviderUID are the same MailboxGuid; reusing one function keeps them so
  here. It is a pure function of the mailbox id, so it is stable across restarts and backups and
  differs per mailbox, and it decodes back to that mailbox id.
* DatabaseGuid is :func:`database_guid`: a version-5 UUID over a fixed namespace and the mailbox id.
  Nothing in the store carries a GUID column, and a column would need a migration and a backfill for
  no gain: this derivation never changes for a mailbox, survives a restart or a restore of the
  database file, and differs per mailbox. The namespace constant below MUST NEVER change -- doing so
  changes every EntryID already handed to a client.

The ids themselves are the store's own: a folder's ``fid`` and an item's ``mid`` come from one
per-mailbox allocator that starts at 1, so a GlobalCounter never collides within a mailbox. Both fit
the 48 bits a GlobalCounter has by many orders of magnitude; :func:`global_counter_bytes` refuses a
value that does not rather than truncate it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from .oxwsitemid import mailbox_guid

#: ObjectType values ([MS-OXCDATA] 2.2.4): the private-store folder and message.
EIT_PRIVATE_FOLDER = 0x0001
EIT_PRIVATE_MESSAGE = 0x0007

#: Encoded sizes.
FOLDER_ENTRYID_LENGTH = 46
MESSAGE_ENTRYID_LENGTH = 70

_FLAGS = b"\x00\x00\x00\x00"
_PAD = b"\x00\x00"
_GUID_LENGTH = 16
_COUNTER_LENGTH = 6
_MAX_COUNTER = (1 << (8 * _COUNTER_LENGTH)) - 1

#: Fixed namespace of the DatabaseGuid derivation. Random, minted once; NEVER change it.
_DATABASE_NAMESPACE = uuid.UUID("c3b1f0a2-6e4d-4f8a-9d57-2a7e5b19c0d4")


def database_guid(mailbox_id: int) -> uuid.UUID:
    """The DatabaseGuid of a mailbox's folders and messages (see the module docstring)."""
    return uuid.uuid5(_DATABASE_NAMESPACE, f"database/{mailbox_id}")


def global_counter_bytes(value: int) -> bytes:
    """A GlobalCounter: the 6-byte big-endian form of a folder or message id."""
    if not 0 <= value <= _MAX_COUNTER:
        raise ValueError(f"id {value} does not fit a 6-byte GlobalCounter")
    return value.to_bytes(_COUNTER_LENGTH, "big")


def _long_term_id(mailbox_id: int, counter: int) -> bytes:
    """A LongTermID ([MS-OXCDATA] 2.2.1.3.1): DatabaseGuid, GlobalCounter, Pad -- 24 bytes."""
    return database_guid(mailbox_id).bytes_le + global_counter_bytes(counter) + _PAD


def encode_folder_entryid(mailbox_id: int, fid: int) -> bytes:
    """The 46-byte Folder EntryID of folder ``fid`` in mailbox ``mailbox_id`` (PidTagEntryId)."""
    return (
        _FLAGS
        + mailbox_guid(mailbox_id).bytes_le
        + EIT_PRIVATE_FOLDER.to_bytes(2, "little")
        + _long_term_id(mailbox_id, fid)
    )


def encode_message_entryid(mailbox_id: int, fid: int, mid: int) -> bytes:
    """The 70-byte Message EntryID of message ``mid`` residing in folder ``fid`` (PidTagEntryId)."""
    return (
        _FLAGS
        + mailbox_guid(mailbox_id).bytes_le
        + EIT_PRIVATE_MESSAGE.to_bytes(2, "little")
        + _long_term_id(mailbox_id, fid)
        + _long_term_id(mailbox_id, mid)
    )


@dataclass(frozen=True, slots=True)
class FolderEntryId:
    """A decoded Folder EntryID."""

    provider_uid: uuid.UUID
    folder_type: int
    database_guid: uuid.UUID
    global_counter: int


@dataclass(frozen=True, slots=True)
class MessageEntryId:
    """A decoded Message EntryID."""

    provider_uid: uuid.UUID
    message_type: int
    folder_database_guid: uuid.UUID
    folder_global_counter: int
    message_database_guid: uuid.UUID
    message_global_counter: int


def _guid(raw: bytes) -> uuid.UUID:
    return uuid.UUID(bytes_le=raw)


def _counter(raw: bytes) -> int:
    return int.from_bytes(raw, "big")


def decode_folder_entryid(data: bytes) -> FolderEntryId | None:
    """Parse a Folder EntryID, or None if it is not one: wrong length, non-zero Flags or Pad, or a
    FolderType that is not the private-store folder."""
    if len(data) != FOLDER_ENTRYID_LENGTH:
        return None
    if data[0:4] != _FLAGS or data[44:46] != _PAD:
        return None
    folder_type = int.from_bytes(data[20:22], "little")
    if folder_type != EIT_PRIVATE_FOLDER:
        return None
    return FolderEntryId(
        provider_uid=_guid(data[4:20]),
        folder_type=folder_type,
        database_guid=_guid(data[22:38]),
        global_counter=_counter(data[38:44]),
    )


def decode_message_entryid(data: bytes) -> MessageEntryId | None:
    """Parse a Message EntryID, or None if it is not one: wrong length, non-zero Flags or Pad, or
    a MessageType that is not the private-store message."""
    if len(data) != MESSAGE_ENTRYID_LENGTH:
        return None
    if data[0:4] != _FLAGS or data[44:46] != _PAD or data[68:70] != _PAD:
        return None
    message_type = int.from_bytes(data[20:22], "little")
    if message_type != EIT_PRIVATE_MESSAGE:
        return None
    return MessageEntryId(
        provider_uid=_guid(data[4:20]),
        message_type=message_type,
        folder_database_guid=_guid(data[22:38]),
        folder_global_counter=_counter(data[38:44]),
        message_database_guid=_guid(data[46:62]),
        message_global_counter=_counter(data[62:68]),
    )
