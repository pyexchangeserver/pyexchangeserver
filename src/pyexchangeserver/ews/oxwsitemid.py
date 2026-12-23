"""[MS-OXWSITEMID] wire codec shared by the ItemId/FolderId/AttachmentId schemes.

The Interop test suites (MS-OXWSCORE via its MS-OXWSITEMID adapter) base64-decode
every ``Id`` attribute we return and assert the byte layout below, so all three
id kinds are minted in this shape. Multi-byte length fields are little-endian
Int16 (the parser reads them with .NET ``BitConverter``); the integers *we*
embed inside the opaque payloads are big-endian, fixed width, then masked (see
below).

Blob layout (52 bytes for items/folders, 59 for attachments)::

    [Byte]    Compression Type            = 0    (never RLE-compressed)
    [Byte]    Id Storage Type             = 3    (MailboxItemMailboxGuidBased)
    [Short]   Moniker Length              = 36   (little-endian)
    [36 byte] Moniker Bytes               = UTF-8 canonical GUID string whose
                                            16 raw bytes are the 8-byte magic
                                            b"PyExMbx*" + the 8-byte big-endian
                                            mailbox_id XOR-masked (see below)
    [Byte]    Id Processing Instruction   = 0    (Normal; 1, Recurrence, for an occurrence id)
    [Short]   Store Id Bytes Length       = 9    (little-endian)
    [9 byte]  Store Id Bytes              = 1 id-type byte ("I" item, "F" folder,
                                            "A" attachment) + 8-byte big-endian
                                            mid/fid XOR-masked
    -- attachments only ([MS-OXWSITEMID] §2.1.3.3 trailer) --
    [Byte]    Attachment Id Count         = 1
    [Short]   Attachment Id Bytes Length  = 4    (little-endian)
    [4 byte]  Attachment Id Bytes         = big-endian attach_number XOR-masked

Why the masks and the no-``\\x00`` magic: the suite's MS-OXWSITEMID adapter runs
its RLE compressor over the whole blob and, for a Compression Type of 0, asserts
the blob does *not* shrink (MS-OXWSITEMID_R19 — a real server would have set the
byte to 1 had RLE helped). RLE only nets savings on a run of >=4 equal bytes.
Small ids embedded big-endian are mostly leading ``\\x00`` (and a zero-padded
mailbox GUID stringifies to long runs of ``'0'``), which the suite's compressor
collapses — so an unmasked blob fails R19. XOR-masking each embedded integer
with a fixed keystream of distinct non-zero bytes maps those leading zeros onto
distinct bytes, and makes equal adjacent input bytes decode to *different*
output bytes, so no run of 4 survives (verified by a sweep in the tests). The
masks are pure bijections, so encode<->decode stays symmetric.

The base64 uses the standard alphabet with padding (what .NET
``Convert.FromBase64String`` accepts), not the urlsafe variant. Decoding is
strict: a blob whose id-type byte, trailer presence, or any structural field
disagrees with the expected kind resolves to None, preserving the old
``i1``/``f1``/``a1`` separation — a FolderId can never decode as an ItemId.
See :mod:`pyexchangeserver.ews.items` for what is faithful to the spec versus
approximated.
"""

from __future__ import annotations

import base64
import struct
import uuid
from typing import NamedTuple

#: Store-id type byte: the first store-id byte, keeping the id kinds
#: mutually undecodable (the old i1/f1/a1 tags reborn as a type byte).
ID_TYPE_ITEM = 0x49  # "I"
ID_TYPE_FOLDER = 0x46  # "F"
ID_TYPE_ATTACHMENT = 0x41  # "A"
ID_TYPE_CONVERSATION = 0x43  # "C"
ID_TYPE_OCCURRENCE = 0x4F  # "O"

#: Wire constants from [MS-OXWSITEMID] §2.1.3.
_COMPRESSION_NONE = 0
_STORAGE_MAILBOX_GUID_BASED = 3  # MailboxItemMailboxGuidBased
#: The suite's IdStorageType enum value the MS-OXWSCORE adapter's VerifyItemId
#: validates for a t:ConversationId/@Id (ConversationIdMailboxGuidBased); the
#: envelope is identical to storage type 3 (moniker GUID + PI + store id, R75).
_STORAGE_CONVERSATION_GUID_BASED = 4  # ConversationIdMailboxGuidBased
_PROCESSING_NORMAL = 0
#: Id Processing Instruction of an id that "represents an OccurenceStoreObjectId" ([MS-OXWSITEMID]
#: 2.1.2 IdProcessingInstruction.Recurrence): the id of ONE occurrence of a recurring appointment.
_PROCESSING_RECURRENCE = 1

#: GUID prefix marking monikers minted by this server; the remaining 8 raw
#: GUID bytes carry the masked big-endian mailbox_id. No 0x00 byte, so the
#: canonical GUID string carries no run of '0' characters of its own.
_MONIKER_MAGIC = b"PyExMbx\x2a"
#: Canonical GUID string length ("xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx").
_MONIKER_LEN = 36
#: Store id = 1 type byte + 8-byte big-endian object id.
_STORE_ID_LEN = 9
#: Conversation store id = 1 type byte + the 16-byte conversation guid (verbatim,
#: recoverable). The suite reads store-id length generically (no ==9 assert), so
#: this stays structurally valid.
_CONVERSATION_STORE_ID_LEN = 17
#: Occurrence store id = 1 type byte + the 8-byte master mid + the 8-byte original start
#: (Unix seconds), both big-endian and masked.
_OCCURRENCE_STORE_ID_LEN = 17
#: Attachment trailer entry = 4-byte big-endian attach_number.
_ATTACH_ENTRY_LEN = 4

#: Fixed keystreams of distinct non-zero bytes. XOR-masking each embedded
#: big-endian integer with these keeps the blob free of 4+ byte runs (so the
#: Compression Type of 0 is honest per MS-OXWSITEMID_R19) while staying an exact
#: bijection for the decode round-trip. One keystream per field so a mailbox_id
#: and an object_id of the same value mask to different bytes.
_MAILBOX_KEYSTREAM = bytes((0x5A, 0xA5, 0x3C, 0xC3, 0x69, 0x96, 0x0F, 0xF1))
_OBJECT_KEYSTREAM = bytes((0x2D, 0xD2, 0x4B, 0xB4, 0x71, 0x17, 0x8E, 0xE8))
_ATTACH_KEYSTREAM = bytes((0x3B, 0xB3, 0x5D, 0xD5))
_OCCURRENCE_START_KEYSTREAM = bytes((0x6B, 0xB6, 0x1D, 0xD1, 0x47, 0x74, 0x9C, 0xC9))


class _ParsedId(NamedTuple):
    """A structurally valid blob, before the caller's kind/trailer checks."""

    id_type: int
    mailbox_id: int
    object_id: int
    attach_number: int | None


def _mask(raw: bytes, keystream: bytes) -> bytes:
    """XOR ``raw`` with ``keystream`` (equal length); its own inverse."""
    return bytes(b ^ k for b, k in zip(raw, keystream, strict=True))


def _mailbox_moniker(mailbox_id: int) -> bytes:
    """The UTF-8 GUID-string moniker embedding ``mailbox_id``.

    The parser does ``new Guid(Encoding.UTF8.GetString(moniker))``, so the
    bytes must spell a canonical GUID; the magic prefix keeps the embedding
    reversible for the cross-mailbox guard, and the masked tail keeps the GUID
    string free of the zero-runs that would trip MS-OXWSITEMID_R19.
    """
    tail = _mask(mailbox_id.to_bytes(8, "big"), _MAILBOX_KEYSTREAM)
    return str(uuid.UUID(bytes=_MONIKER_MAGIC + tail)).encode("ascii")


def mailbox_guid(mailbox_id: int) -> uuid.UUID:
    """The GUID the moniker of every id minted for ``mailbox_id`` spells.

    A real server's moniker is the mailbox's MailboxGuid, and the ProviderUID of its MAPI EntryIDs
    ([MS-OXCDATA] 2.2.4) is that same GUID; :mod:`pyexchangeserver.ews.entryid` takes it from here
    so the two stay one value. A pure function of ``mailbox_id``: stable, per mailbox, reversible.
    """
    return uuid.UUID(_mailbox_moniker(mailbox_id).decode("ascii"))


def mailbox_id_from_guid(guid: uuid.UUID) -> int | None:
    """The inverse of :func:`mailbox_guid`: the mailbox id a GUID of ours embeds, else None."""
    return _mailbox_id_from_moniker(str(guid).encode("ascii"))


def _mailbox_id_from_moniker(moniker: bytes) -> int | None:
    """Recover the mailbox_id from a moniker, or None if not ours."""
    try:
        raw = uuid.UUID(moniker.decode("ascii")).bytes
    except ValueError:
        return None
    if raw[: len(_MONIKER_MAGIC)] != _MONIKER_MAGIC:
        return None
    return int.from_bytes(_mask(raw[len(_MONIKER_MAGIC) :], _MAILBOX_KEYSTREAM), "big")


def encode_wire_id(
    id_type: int, mailbox_id: int, object_id: int, attach_number: int | None = None
) -> str:
    """The base64 [MS-OXWSITEMID] blob for one of our ids.

    ``attach_number`` must be given exactly when ``id_type`` is
    :data:`ID_TYPE_ATTACHMENT`; it becomes the single §2.1.3.3 trailer entry.
    """
    moniker = _mailbox_moniker(mailbox_id)
    blob = struct.pack("<BBH", _COMPRESSION_NONE, _STORAGE_MAILBOX_GUID_BASED, len(moniker))
    blob += moniker
    blob += struct.pack("<BH", _PROCESSING_NORMAL, _STORE_ID_LEN)
    blob += bytes((id_type,)) + _mask(object_id.to_bytes(8, "big"), _OBJECT_KEYSTREAM)
    if attach_number is not None:
        blob += struct.pack("<BH", 1, _ATTACH_ENTRY_LEN)
        blob += _mask(attach_number.to_bytes(4, "big"), _ATTACH_KEYSTREAM)
    return base64.b64encode(blob).decode("ascii")


def encode_conversation_id(mailbox_id: int, guid: bytes) -> str:
    """The base64 [MS-OXWSITEMID] blob for a ``t:ConversationId/@Id``.

    Storage type 4 (ConversationIdMailboxGuidBased) — the value the MS-OXWSCORE
    suite validates for a ConversationId — with the same mailbox-GUID moniker as
    an ItemId and the 16-byte conversation ``guid`` carried verbatim in the store
    id. Stable per conversation (same guid -> same @Id) and recoverable via
    :func:`decode_conversation_id`. Distinct from the EAS ``email2:ConversationId``
    hex (a different wire form of the same guid).
    """
    if len(guid) != 16:
        raise ValueError("conversation guid must be 16 bytes")
    moniker = _mailbox_moniker(mailbox_id)
    blob = struct.pack("<BBH", _COMPRESSION_NONE, _STORAGE_CONVERSATION_GUID_BASED, len(moniker))
    blob += moniker
    blob += struct.pack("<BH", _PROCESSING_NORMAL, _CONVERSATION_STORE_ID_LEN)
    blob += bytes((ID_TYPE_CONVERSATION,)) + guid
    return base64.b64encode(blob).decode("ascii")


def encode_occurrence_id(mailbox_id: int, master_mid: int, original_start: int) -> str:
    """The base64 [MS-OXWSITEMID] blob for the ``t:ItemId/@Id`` of ONE occurrence of a
    recurring appointment ([MS-OXWSMTGS] ``OccurrenceInfoType/ItemId``).

    Same envelope and mailbox moniker as an ItemId, with a longer store id: the master's mid
    and the occurrence's ORIGINAL start (Unix seconds -- what an EAS ``InstanceId`` names), so
    the id is deterministic, needs no stored state and can only name an occurrence the pattern
    (or an exception) really has. The start is a SIGNED number: a birthday or an anniversary may
    begin before 1970. Decoded by :func:`decode_occurrence_id`; never decodes as an item id
    (:func:`decode_wire_id` insists on the 9-byte store id).
    """
    moniker = _mailbox_moniker(mailbox_id)
    blob = struct.pack("<BBH", _COMPRESSION_NONE, _STORAGE_MAILBOX_GUID_BASED, len(moniker))
    blob += moniker
    blob += struct.pack("<BH", _PROCESSING_RECURRENCE, _OCCURRENCE_STORE_ID_LEN)
    blob += bytes((ID_TYPE_OCCURRENCE,))
    blob += _mask(master_mid.to_bytes(8, "big"), _OBJECT_KEYSTREAM)
    blob += _mask(original_start.to_bytes(8, "big", signed=True), _OCCURRENCE_START_KEYSTREAM)
    return base64.b64encode(blob).decode("ascii")


def decode_occurrence_id(value: str) -> tuple[int, int, int] | None:
    """Recover ``(mailbox_id, master_mid, original_start)`` from an occurrence ``@Id``, or None
    for anything that is not one (an item id, a folder id, garbage)."""
    try:
        blob = base64.b64decode(value.encode("ascii"), validate=True)
    except ValueError:
        return None
    if len(blob) < 4:
        return None
    compression, storage, moniker_len = struct.unpack_from("<BBH", blob)
    if compression != _COMPRESSION_NONE or storage != _STORAGE_MAILBOX_GUID_BASED:
        return None
    offset = 4
    if moniker_len != _MONIKER_LEN or len(blob) < offset + moniker_len + 3:
        return None
    mailbox_id = _mailbox_id_from_moniker(blob[offset : offset + moniker_len])
    if mailbox_id is None:
        return None
    offset += moniker_len
    instruction, store_id_len = struct.unpack_from("<BH", blob, offset)
    offset += 3
    if instruction != _PROCESSING_RECURRENCE or store_id_len != _OCCURRENCE_STORE_ID_LEN:
        return None
    if len(blob) != offset + store_id_len or blob[offset] != ID_TYPE_OCCURRENCE:
        return None
    master_mid = int.from_bytes(_mask(blob[offset + 1 : offset + 9], _OBJECT_KEYSTREAM), "big")
    original_start = int.from_bytes(
        _mask(blob[offset + 9 : offset + 17], _OCCURRENCE_START_KEYSTREAM), "big", signed=True
    )
    return mailbox_id, master_mid, original_start


def decode_conversation_id(value: str) -> bytes | None:
    """Recover the 16-byte conversation guid from a ``@Id``, or None if invalid."""
    try:
        blob = base64.b64decode(value.encode("ascii"), validate=True)
    except ValueError:
        return None
    if len(blob) < 4:
        return None
    compression, storage, moniker_len = struct.unpack_from("<BBH", blob)
    if compression != _COMPRESSION_NONE or storage != _STORAGE_CONVERSATION_GUID_BASED:
        return None
    offset = 4
    if moniker_len != _MONIKER_LEN or len(blob) < offset + moniker_len + 3:
        return None
    offset += moniker_len
    instruction, store_id_len = struct.unpack_from("<BH", blob, offset)
    offset += 3
    if instruction != _PROCESSING_NORMAL or store_id_len != _CONVERSATION_STORE_ID_LEN:
        return None
    if len(blob) < offset + store_id_len or blob[offset] != ID_TYPE_CONVERSATION:
        return None
    return blob[offset + 1 : offset + store_id_len]


def decode_wire_id(id_type: int, value: str) -> tuple[int, int] | None:
    """Decode an item/folder id into ``(mailbox_id, object_id)``, or None.

    Blobs of another kind — wrong store-id type byte, or an attachment
    trailer present — decode to None.
    """
    parsed = _parse_wire_id(value)
    if parsed is None or parsed.id_type != id_type or parsed.attach_number is not None:
        return None
    return parsed.mailbox_id, parsed.object_id


def wire_id_kind(value: str) -> int | None:
    """The kind (``ID_TYPE_*``) of a well-formed id of ours -- item, folder, attachment,
    occurrence or conversation -- or None for anything that is not an id at all (garbage, an
    id of another server, a truncated one)."""
    parsed = _parse_wire_id(value)
    if parsed is not None:
        return parsed.id_type
    if decode_occurrence_id(value) is not None:
        return ID_TYPE_OCCURRENCE
    if decode_conversation_id(value) is not None:
        return ID_TYPE_CONVERSATION
    return None


def decode_wire_attachment_id(value: str) -> tuple[int, int, int] | None:
    """Decode an attachment id into ``(mailbox_id, mid, attach_number)``, or None."""
    parsed = _parse_wire_id(value)
    if parsed is None or parsed.id_type != ID_TYPE_ATTACHMENT or parsed.attach_number is None:
        return None
    return parsed.mailbox_id, parsed.object_id, parsed.attach_number


def _parse_wire_id(value: str) -> _ParsedId | None:
    """Parse a base64 blob into its fields, or None on any structural fault.

    Mirrors the suite's ParseItemId walk field by field so any id we accept
    would also survive the suite's assertions.
    """
    try:
        blob = base64.b64decode(value.encode("ascii"), validate=True)
    except ValueError:  # covers binascii.Error and Unicode*Error
        return None
    if len(blob) < 4:
        return None
    compression, storage, moniker_len = struct.unpack_from("<BBH", blob)
    if compression != _COMPRESSION_NONE or storage != _STORAGE_MAILBOX_GUID_BASED:
        return None
    offset = 4
    if moniker_len != _MONIKER_LEN or len(blob) < offset + moniker_len + 3:
        return None
    mailbox_id = _mailbox_id_from_moniker(blob[offset : offset + moniker_len])
    if mailbox_id is None:
        return None
    offset += moniker_len
    instruction, store_id_len = struct.unpack_from("<BH", blob, offset)
    offset += 3
    if instruction != _PROCESSING_NORMAL or store_id_len != _STORE_ID_LEN:
        return None
    if len(blob) < offset + store_id_len:
        return None
    id_type = blob[offset]
    object_id = int.from_bytes(
        _mask(blob[offset + 1 : offset + store_id_len], _OBJECT_KEYSTREAM), "big"
    )
    offset += store_id_len
    if offset == len(blob):
        return _ParsedId(id_type, mailbox_id, object_id, None)
    # Attachment trailer: exactly one entry carrying the 4-byte attach_number.
    if len(blob) != offset + 3 + _ATTACH_ENTRY_LEN:
        return None
    count, attach_len = struct.unpack_from("<BH", blob, offset)
    if count != 1 or attach_len != _ATTACH_ENTRY_LEN:
        return None
    attach_number = int.from_bytes(
        _mask(blob[offset + 3 : offset + 3 + _ATTACH_ENTRY_LEN], _ATTACH_KEYSTREAM), "big"
    )
    return _ParsedId(id_type, mailbox_id, object_id, attach_number)
