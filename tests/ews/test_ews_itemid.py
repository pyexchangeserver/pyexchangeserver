"""[MS-OXWSITEMID] id codec: round-trips, wire layout, and kind/mailbox guards.

The Interop MS-OXWSCORE suite base64-decodes every ``Id`` we return and walks
the [MS-OXWSITEMID] §2.1.3 byte layout (``MS_OXWSITEMIDAdapter.ParseItemId``),
so beyond our own round-trip contract these tests assert the structural
invariants the suite checks. :func:`_suite_parse_item_id` is a port of the
suite's parser, used as an oracle: every id we mint must survive its walk and
the MS-OXWSCORE capture checks layered on top (R37/R39/R63/R66).
"""

from __future__ import annotations

import base64
import struct
import uuid
from typing import NamedTuple

from sqlalchemy.orm import Session

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.attachments import (
    attachment_for_id,
    decode_attachment_id,
    encode_attachment_id,
)
from pyexchangeserver.ews.folders import (
    decode_folder_id,
    encode_folder_id,
    folder_for_folder_id,
)
from pyexchangeserver.ews.items import (
    decode_item_id,
    encode_item_id,
    item_for_item_id,
    mid_for_item_id,
)
from pyexchangeserver.ews.oxwsitemid import (
    _ATTACH_KEYSTREAM,
    _OBJECT_KEYSTREAM,
    _mask,
)
from pyexchangeserver.store import Mailbox, create_user

MAILBOX = 7
MID = 123_456_789
FID = 42
ATTACH = 3

# [MS-OXWSITEMID] §2.1.3 wire constants (values from the suite's Enums.cs).
_STORAGE_TYPES = frozenset(range(6))  # IdStorageType
_MONIKER_STORAGE_TYPES = frozenset({0, 3, 4})  # Smtp/MailboxGuid/ConversationGuid based
_GUID_STORAGE_TYPES = frozenset({3, 4})  # ItemIdId.MonikerGuid applies
_MAILBOX_ITEM_MAILBOX_GUID_BASED = 3
_PROCESSING_TYPES = frozenset(range(3))  # IdProcessingInstructionType
_PROCESSING_NORMAL = 0


class SuiteParsedId(NamedTuple):
    """What the suite's ``ItemIdId`` retains after a successful parse."""

    compression: int
    storage_type: int
    moniker_guid: uuid.UUID | None
    processing_instruction: int | None
    store_id: bytes
    attachment_ids: tuple[bytes, ...] | None


def _suite_parse_item_id(encoded: str) -> SuiteParsedId:
    """Port of the Interop suite's ``MS_OXWSITEMIDAdapter.ParseItemId``.

    Follows the C# walk byte for byte — ``Convert.FromBase64String``,
    ``BitConverter.ToInt16`` (little-endian ``<h``), ``new Guid(utf8)`` — with
    ``Site.Assert`` failures becoming test assertions. RLE decompression is
    omitted: a compression byte of 1 is itself a failure, we never compress.
    """
    blob = base64.b64decode(encoded, validate=True)  # Convert.FromBase64String
    index = 0
    compression = blob[index]
    assert compression == 0, "we only mint uncompressed ids"
    index += 1
    storage_type = blob[index]
    assert storage_type in _STORAGE_TYPES, "Enum.IsDefined(IdStorageType)"
    index += 1
    assert storage_type in _MONIKER_STORAGE_TYPES, "we only mint mailbox-moniker shapes"
    (moniker_length,) = struct.unpack_from("<h", blob, index)
    index += 2
    moniker = blob[index : index + moniker_length]
    assert len(moniker) == moniker_length, "moniker bytes present"
    index += moniker_length
    moniker_guid = None
    if storage_type in _GUID_STORAGE_TYPES:
        moniker_guid = uuid.UUID(moniker.decode("utf-8"))  # ItemIdId.MonikerGuid
        assert moniker_length != 0, "MS-OXWSITEMID_R37"
    instruction = blob[index]
    assert instruction in _PROCESSING_TYPES, "Enum.IsDefined(IdProcessingInstructionType)"
    index += 1
    (store_id_length,) = struct.unpack_from("<h", blob, index)
    index += 2
    store_id = blob[index : index + store_id_length]
    assert len(store_id) == store_id_length and store_id_length != 0, "MS-OXWSITEMID_R39"
    index += store_id_length
    attachment_ids: tuple[bytes, ...] | None = None
    if index < len(blob):
        count = blob[index]
        index += 1
        entries = []
        for _ in range(count):
            (attach_length,) = struct.unpack_from("<h", blob, index)
            index += 2
            entries.append(blob[index : index + attach_length])
            assert len(entries[-1]) == attach_length
            index += attach_length
        attachment_ids = tuple(entries)
    assert index == len(blob), "There should be no bytes left after parsing item id!"
    return SuiteParsedId(
        compression, storage_type, moniker_guid, instruction, store_id, attachment_ids
    )


def _reencode(blob: bytes) -> str:
    """Base64 a (possibly tampered) blob back into id form."""
    return base64.b64encode(blob).decode("ascii")


def _blob(encoded: str) -> bytes:
    return base64.b64decode(encoded, validate=True)


# --- (a) exact round-trips ---


def test_item_id_round_trips() -> None:
    assert decode_item_id(encode_item_id(MAILBOX, MID)) == (MAILBOX, MID)
    assert decode_item_id(encode_item_id(1, 1)) == (1, 1)
    big = 2**63 - 1
    assert decode_item_id(encode_item_id(big, big)) == (big, big)


def test_folder_id_round_trips() -> None:
    assert decode_folder_id(encode_folder_id(MAILBOX, FID)) == (MAILBOX, FID)
    assert decode_folder_id(encode_folder_id(1, 1)) == (1, 1)


def test_attachment_id_round_trips() -> None:
    assert decode_attachment_id(encode_attachment_id(MAILBOX, MID, ATTACH)) == (
        MAILBOX,
        MID,
        ATTACH,
    )
    assert decode_attachment_id(encode_attachment_id(1, 1, 0)) == (1, 1, 0)
    assert decode_attachment_id(encode_attachment_id(1, 1, 2**32 - 1)) == (1, 1, 2**32 - 1)


def test_ids_are_deterministic() -> None:
    """Protocol ids derive from stable columns and are never re-minted."""
    assert encode_item_id(MAILBOX, MID) == encode_item_id(MAILBOX, MID)
    assert encode_folder_id(MAILBOX, FID) == encode_folder_id(MAILBOX, FID)
    assert encode_attachment_id(MAILBOX, MID, ATTACH) == encode_attachment_id(MAILBOX, MID, ATTACH)


# --- (b) the wire bytes match the adopted [MS-OXWSITEMID] structure ---


def _assert_leading_structure(blob: bytes, type_byte: bytes, object_id: int) -> None:
    """The §2.1.3 fields shared by all three id kinds, at fixed offsets."""
    assert blob[0] == 0  # Compression Type: none
    assert blob[1] == _MAILBOX_ITEM_MAILBOX_GUID_BASED  # Id Storage Type
    assert struct.unpack_from("<H", blob, 2) == (36,)  # Moniker Length, little-endian
    uuid.UUID(blob[4:40].decode("ascii"))  # Moniker Bytes: canonical GUID string
    assert blob[40] == _PROCESSING_NORMAL  # Id Processing Instruction
    assert struct.unpack_from("<H", blob, 41) == (9,)  # Store Id Bytes Length
    assert blob[43:44] == type_byte  # our id-kind discriminator
    # store id tail is the big-endian mid/fid XOR-masked (kept run-free for R19)
    assert int.from_bytes(_mask(blob[44:52], _OBJECT_KEYSTREAM), "big") == object_id


def test_item_id_wire_structure() -> None:
    encoded = encode_item_id(MAILBOX, MID)
    blob = _blob(encoded)  # standard-alphabet base64: validate=True rejects urlsafe
    assert encoded == base64.b64encode(blob).decode("ascii")  # canonical, padded
    _assert_leading_structure(blob, b"I", MID)
    assert len(blob) == 52  # no attachment trailer


def test_folder_id_wire_structure() -> None:
    blob = _blob(encode_folder_id(MAILBOX, FID))
    _assert_leading_structure(blob, b"F", FID)
    assert len(blob) == 52


def test_attachment_id_wire_structure() -> None:
    blob = _blob(encode_attachment_id(MAILBOX, MID, ATTACH))
    _assert_leading_structure(blob, b"A", MID)
    assert blob[52] == 1  # Attachment Id Count ([MS-OXWSITEMID] §2.1.3.3)
    assert struct.unpack_from("<H", blob, 53) == (4,)  # Attachment Id Bytes Length
    assert int.from_bytes(_mask(blob[55:59], _ATTACH_KEYSTREAM), "big") == ATTACH
    assert len(blob) == 59


def test_same_mailbox_ids_share_one_moniker_guid() -> None:
    """The moniker encodes the mailbox, not the object: one GUID per mailbox."""
    item_guid = _blob(encode_item_id(MAILBOX, MID))[4:40]
    folder_guid = _blob(encode_folder_id(MAILBOX, FID))[4:40]
    other_mailbox_guid = _blob(encode_item_id(MAILBOX + 1, MID))[4:40]
    assert item_guid == folder_guid
    assert item_guid != other_mailbox_guid


def test_suite_parser_accepts_all_id_kinds() -> None:
    """Every id kind survives the ported ParseItemId walk and its assertions."""
    for encoded in (
        encode_item_id(MAILBOX, MID),
        encode_folder_id(MAILBOX, FID),
        encode_attachment_id(MAILBOX, MID, ATTACH),
    ):
        parsed = _suite_parse_item_id(encoded)
        # MS-OXWSITEMID_R63: mailbox items carry IdStorageType MailboxItemMailboxGuidBased.
        assert parsed.storage_type == _MAILBOX_ITEM_MAILBOX_GUID_BASED
        # MS-OXWSITEMID_R37: the moniker parses as new Guid(utf8 string).
        assert parsed.moniker_guid is not None
        # MS-OXWSITEMID_R66: IdProcessingInstruction is Normal.
        assert parsed.processing_instruction == _PROCESSING_NORMAL
        # MS-OXWSITEMID_R39: non-empty store id bytes.
        assert len(parsed.store_id) == 9


def test_suite_parser_sees_attachment_trailer() -> None:
    parsed = _suite_parse_item_id(encode_attachment_id(MAILBOX, MID, ATTACH))
    assert parsed.attachment_ids is not None and len(parsed.attachment_ids) == 1
    # the suite keeps the trailer opaque; we embed the masked big-endian number.
    assert int.from_bytes(_mask(parsed.attachment_ids[0], _ATTACH_KEYSTREAM), "big") == ATTACH
    # Item and folder ids carry no trailer.
    assert _suite_parse_item_id(encode_item_id(MAILBOX, MID)).attachment_ids is None
    assert _suite_parse_item_id(encode_folder_id(MAILBOX, FID)).attachment_ids is None


# --- (c) cross-mailbox guard ---


def test_item_id_does_not_resolve_for_other_mailbox() -> None:
    encoded = encode_item_id(MAILBOX, MID)
    assert mid_for_item_id(MAILBOX, encoded) == MID
    assert mid_for_item_id(MAILBOX + 1, encoded) is None
    # decode_* still reports the minting mailbox for the resolvers' guard.
    assert decode_item_id(encoded) == (MAILBOX, MID)


def test_resolvers_reject_foreign_mailbox_ids(session: Session) -> None:
    """Ids minted for Alice resolve for Alice and never for Bob (store-backed)."""
    alice = create_user(session, "alice@example.com", "pw").mailbox
    bob = create_user(session, "bob@example.com", "pw").mailbox
    assert isinstance(alice, Mailbox) and isinstance(bob, Mailbox)
    raw = (
        b"From: carol@example.net\r\nTo: alice@example.com\r\n"
        b"Subject: hi\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        b"--b\r\nContent-Type: application/pdf\r\n"
        b'Content-Disposition: attachment; filename="a.pdf"\r\n\r\n%PDF\r\n--b--\r\n'
    )
    item = deliver(session, alice, raw)
    attachment = item.attachments[0]

    item_id = encode_item_id(alice.id, item.mid)
    folder_id = encode_folder_id(alice.id, item.folder.fid)
    attachment_id = encode_attachment_id(alice.id, item.mid, attachment.attach_number)

    assert item_for_item_id(session, alice, item_id) is item
    assert folder_for_folder_id(session, alice, folder_id) is item.folder
    assert attachment_for_id(session, alice, attachment_id) is attachment

    assert item_for_item_id(session, bob, item_id) is None
    assert folder_for_folder_id(session, bob, folder_id) is None
    assert attachment_for_id(session, bob, attachment_id) is None


# --- (d) kind separation and strict decode ---


def test_id_kinds_never_cross_decode() -> None:
    item_id = encode_item_id(MAILBOX, MID)
    folder_id = encode_folder_id(MAILBOX, FID)
    attachment_id = encode_attachment_id(MAILBOX, MID, ATTACH)

    assert decode_item_id(folder_id) is None
    assert decode_item_id(attachment_id) is None
    assert decode_folder_id(item_id) is None
    assert decode_folder_id(attachment_id) is None
    assert decode_attachment_id(item_id) is None
    assert decode_attachment_id(folder_id) is None


def test_trailer_must_match_kind() -> None:
    """An item blob with a bolted-on trailer (and vice versa) decodes as nothing."""
    item_blob = _blob(encode_item_id(MAILBOX, MID))
    attachment_blob = _blob(encode_attachment_id(MAILBOX, MID, ATTACH))
    # Item store id + attachment trailer: wrong for both kinds.
    hybrid = _reencode(item_blob + attachment_blob[52:])
    assert decode_item_id(hybrid) is None
    assert decode_attachment_id(hybrid) is None
    # Attachment store id with the trailer sheared off: also wrong for both.
    sheared = _reencode(attachment_blob[:52])
    assert decode_attachment_id(sheared) is None
    assert decode_item_id(sheared) is None


def test_decode_rejects_garbage_and_tampering() -> None:
    encoded = encode_item_id(MAILBOX, MID)
    assert decode_item_id("") is None
    assert decode_item_id("!!!not-base64!!!") is None
    assert decode_item_id(base64.b64encode(b"i1.7.99").decode("ascii")) is None  # old scheme
    blob = bytearray(_blob(encoded))
    blob[1] = 0  # storage type -> MailboxItemSmtpAddressBased: not a shape we mint
    assert decode_item_id(_reencode(bytes(blob))) is None
    truncated = _reencode(_blob(encoded)[:-1])
    assert decode_item_id(truncated) is None


# --- (e) MS-OXWSITEMID_R19: the blob must not be RLE-compressible ---


def _suite_rle_compress(stream_in: bytes, compressor_id: int = 1) -> bytes:
    """Port of the Interop suite's ``MS_OXWSITEMIDAdapter.Compress`` (RLE).

    Byte for byte the same as the C#: a run of equal bytes is written twice then
    a ``run length - 2`` count, and the ``index == length`` guards bail out
    returning the input unchanged. ``VerifyRLECompress`` feeds our raw blob
    through this and, for a Compression Type of 0, asserts the result is no
    shorter (MS-OXWSITEMID_R19) — i.e. RLE could not have helped.
    """
    n = len(stream_in)
    out = bytearray(n)
    index = 0
    out[index] = compressor_id
    index += 1
    if index == n:
        return bytes(stream_in)
    run_start = 1
    while run_start < n:
        out[index] = stream_in[run_start]
        index += 1
        if index == n:
            return bytes(stream_in)
        max_run = min(255 + 2, n - run_start)
        run_length = 1
        while run_length < max_run and stream_in[run_start] == stream_in[run_start + run_length]:
            run_length += 1
        if run_length > 1:
            out[index] = stream_in[run_start]
            index += 1
            if index == n:
                return bytes(stream_in)
            out[index] = (run_length - 2) & 0xFF
            index += 1
            if index == n:
                return bytes(stream_in)
        run_start += run_length
    return bytes(out[:index])


def _r19_sample_ids() -> list[str]:
    """A spread of emitted ids: small sequential (what the suite creates plus
    the edges and repeated-byte patterns most likely to form runs the RLE
    compressor could collapse."""
    edges = [0, 1, 2, 255, 256, 2**32 - 1, 2**48, 2**63 - 1]
    patterns = [0x0101010101010101, 0x00000000000000FF, 0xFF00FF00FF00FF00]
    values = list(range(1, 300)) + edges + patterns
    ids: list[str] = []
    for mailbox in (1, 2, 7, 255, 2**63 - 1):
        for obj in values:
            ids.append(encode_item_id(mailbox, obj))
            ids.append(encode_folder_id(mailbox, obj))
            ids.append(encode_attachment_id(mailbox, obj, obj & 0xFFFFFFFF))
    return ids


def test_blobs_are_not_rle_compressible() -> None:
    """MS-OXWSITEMID_R19: the Compression Type of 0 is honest only if the
    suite's own RLE compressor cannot shrink the blob."""
    for encoded in _r19_sample_ids():
        blob = _blob(encoded)
        assert blob[0] == 0  # Compression Type: none
        compressed = _suite_rle_compress(blob, 1)
        assert len(compressed) == len(blob), f"R19: {encoded} is RLE-compressible"


def test_blobs_have_no_long_byte_runs() -> None:
    """The structural reason R19 holds: no run of >=4 equal bytes (the only run
    length the suite's RLE nets savings on). The compressor scans from index 1."""
    for encoded in _r19_sample_ids():
        body = _blob(encoded)[1:]
        run = 1
        for prev, cur in zip(body, body[1:], strict=False):
            run = run + 1 if cur == prev else 1
            assert run < 4, f"run of {run} in {encoded}"
