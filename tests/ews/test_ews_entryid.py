"""The MAPI EntryID codec ([MS-OXCDATA] 2.2.4.1 Folder EntryID, 2.2.4.2 Message EntryID).

Byte offsets are asserted against the spec's tables, the GUID derivations are pinned with golden
values (an EntryID handed to a client must keep meaning the same thing forever), and the decoders
are shown to refuse anything that is not exactly the structure.
"""

from __future__ import annotations

import base64
import uuid

import pytest

from pyexchangeserver.ews.entryid import (
    EIT_PRIVATE_FOLDER,
    EIT_PRIVATE_MESSAGE,
    FOLDER_ENTRYID_LENGTH,
    MESSAGE_ENTRYID_LENGTH,
    FolderEntryId,
    MessageEntryId,
    database_guid,
    decode_folder_entryid,
    decode_message_entryid,
    encode_folder_entryid,
    encode_message_entryid,
    global_counter_bytes,
)
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.oxwsitemid import mailbox_guid, mailbox_id_from_guid

MAX_COUNTER = (1 << 48) - 1


# --------------------------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------------------------- #


def test_folder_entry_id_layout_matches_the_spec_table() -> None:
    entry = encode_folder_entryid(7, 0x0102030405)
    assert len(entry) == FOLDER_ENTRYID_LENGTH == 46
    assert entry[0:4] == b"\x00\x00\x00\x00"  # Flags
    assert entry[4:20] == mailbox_guid(7).bytes_le  # ProviderUID
    assert entry[20:22] == b"\x01\x00"  # FolderType eitLTPrivateFolder (0x0001, little-endian)
    assert entry[22:38] == database_guid(7).bytes_le  # DatabaseGuid
    assert entry[38:44] == b"\x00\x01\x02\x03\x04\x05"  # GlobalCounter, big-endian
    assert entry[44:46] == b"\x00\x00"  # Pad


def test_message_entry_id_layout_matches_the_spec_table() -> None:
    entry = encode_message_entryid(7, 0x0A0B, 0x0102030405)
    assert len(entry) == MESSAGE_ENTRYID_LENGTH == 70
    assert entry[0:4] == b"\x00\x00\x00\x00"  # Flags
    assert entry[4:20] == mailbox_guid(7).bytes_le  # ProviderUID
    assert entry[20:22] == b"\x07\x00"  # MessageType eitLTPrivateMessage (0x0007)
    assert entry[22:38] == database_guid(7).bytes_le  # FolderDatabaseGuid
    assert entry[38:44] == b"\x00\x00\x00\x00\x0a\x0b"  # FolderGlobalCounter
    assert entry[44:46] == b"\x00\x00"  # Pad
    assert entry[46:62] == database_guid(7).bytes_le  # MessageDatabaseGuid
    assert entry[62:68] == b"\x00\x01\x02\x03\x04\x05"  # MessageGlobalCounter
    assert entry[68:70] == b"\x00\x00"  # Pad


def test_a_message_entry_id_embeds_its_folders_long_term_id() -> None:
    folder = encode_folder_entryid(3, 40)
    message = encode_message_entryid(3, 40, 41)
    assert message[22:46] == folder[22:46]  # DatabaseGuid + GlobalCounter + Pad of the folder
    assert message[4:20] == folder[4:20]  # the same ProviderUID


def test_guids_are_written_as_flat_uids_little_endian() -> None:
    """[MS-OXCDATA] 2.5.1: a FlatUID is the GUID in little-endian layout, not the string order."""
    guid = mailbox_guid(1)
    entry = encode_folder_entryid(1, 1)
    assert entry[4:20] == guid.bytes_le != guid.bytes
    assert uuid.UUID(bytes_le=entry[4:20]) == guid


def test_global_counter_is_six_bytes_big_endian() -> None:
    assert global_counter_bytes(0) == b"\x00" * 6
    assert global_counter_bytes(1) == b"\x00\x00\x00\x00\x00\x01"
    assert global_counter_bytes(0x0100) == b"\x00\x00\x00\x00\x01\x00"
    assert global_counter_bytes(MAX_COUNTER) == b"\xff" * 6


@pytest.mark.parametrize("value", [-1, MAX_COUNTER + 1, 1 << 63])
def test_an_id_that_does_not_fit_a_global_counter_is_refused_not_truncated(value: int) -> None:
    with pytest.raises(ValueError):
        global_counter_bytes(value)
    with pytest.raises(ValueError):
        encode_folder_entryid(1, value)
    with pytest.raises(ValueError):
        encode_message_entryid(1, 1, value)
    with pytest.raises(ValueError):
        encode_message_entryid(1, value, 1)


# --------------------------------------------------------------------------------------------- #
# Round trip
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("mailbox_id", [1, 2, 300, 2**40])
@pytest.mark.parametrize("fid", [0, 1, 2, 255, 256, 65_536, MAX_COUNTER])
def test_folder_entry_id_round_trips(mailbox_id: int, fid: int) -> None:
    decoded = decode_folder_entryid(encode_folder_entryid(mailbox_id, fid))
    assert decoded == FolderEntryId(
        provider_uid=mailbox_guid(mailbox_id),
        folder_type=EIT_PRIVATE_FOLDER,
        database_guid=database_guid(mailbox_id),
        global_counter=fid,
    )
    assert decoded is not None and mailbox_id_from_guid(decoded.provider_uid) == mailbox_id


@pytest.mark.parametrize("mailbox_id", [1, 2, 300, 2**40])
@pytest.mark.parametrize(("fid", "mid"), [(1, 2), (5, 5), (2, 1), (MAX_COUNTER, MAX_COUNTER)])
def test_message_entry_id_round_trips(mailbox_id: int, fid: int, mid: int) -> None:
    decoded = decode_message_entryid(encode_message_entryid(mailbox_id, fid, mid))
    assert decoded == MessageEntryId(
        provider_uid=mailbox_guid(mailbox_id),
        message_type=EIT_PRIVATE_MESSAGE,
        folder_database_guid=database_guid(mailbox_id),
        folder_global_counter=fid,
        message_database_guid=database_guid(mailbox_id),
        message_global_counter=mid,
    )


# --------------------------------------------------------------------------------------------- #
# Strictness
# --------------------------------------------------------------------------------------------- #


def _with(entry: bytes, offset: int, value: bytes) -> bytes:
    return entry[:offset] + value + entry[offset + len(value) :]


@pytest.mark.parametrize("length", [0, 1, 45, 47, 70])
def test_folder_decode_refuses_the_wrong_length(length: int) -> None:
    good = encode_folder_entryid(1, 2)
    assert decode_folder_entryid((good * 2)[:length]) is None


@pytest.mark.parametrize("length", [0, 46, 69, 71])
def test_message_decode_refuses_the_wrong_length(length: int) -> None:
    good = encode_message_entryid(1, 2, 3)
    assert decode_message_entryid((good * 2)[:length]) is None


def test_folder_decode_refuses_a_short_term_entry_id_a_bad_type_and_dirty_pad() -> None:
    good = encode_folder_entryid(1, 2)
    assert decode_folder_entryid(good) is not None
    assert decode_folder_entryid(_with(good, 0, b"\x01")) is None  # Flags must be zero
    assert decode_folder_entryid(_with(good, 20, b"\x03\x00")) is None  # public folder
    assert decode_folder_entryid(_with(good, 20, b"\x07\x00")) is None  # a message type
    assert decode_folder_entryid(_with(good, 20, b"\x01\x01")) is None
    assert decode_folder_entryid(_with(good, 44, b"\x00\x01")) is None  # Pad must be zero


def test_message_decode_refuses_a_short_term_entry_id_a_bad_type_and_dirty_pad() -> None:
    good = encode_message_entryid(1, 2, 3)
    assert decode_message_entryid(good) is not None
    assert decode_message_entryid(_with(good, 3, b"\x80")) is None  # Flags must be zero
    assert decode_message_entryid(_with(good, 20, b"\x09\x00")) is None  # public message
    assert decode_message_entryid(_with(good, 20, b"\x01\x00")) is None  # a folder type
    assert decode_message_entryid(_with(good, 44, b"\x01\x00")) is None  # first Pad
    assert decode_message_entryid(_with(good, 68, b"\x00\x01")) is None  # second Pad


def test_a_folder_entry_id_is_not_a_message_entry_id_and_back() -> None:
    assert decode_message_entryid(encode_folder_entryid(1, 2)) is None
    assert decode_folder_entryid(encode_message_entryid(1, 2, 3)) is None


# --------------------------------------------------------------------------------------------- #
# The GUIDs: stable forever, distinct per mailbox
# --------------------------------------------------------------------------------------------- #


def test_the_guids_are_pinned_by_golden_values() -> None:
    """These must never change: they are inside every EntryID a client has already stored."""
    assert str(mailbox_guid(1)) == "50794578-4d62-782a-5aa5-3cc369960ff0"
    assert str(mailbox_guid(2)) == "50794578-4d62-782a-5aa5-3cc369960ff3"
    assert str(database_guid(1)) == "30543e22-2799-5017-905b-405283f2db06"
    assert str(database_guid(2)) == "5caaf0f1-1c7a-58ba-a438-9ad6857df2ab"
    assert encode_folder_entryid(1, 2).hex() == (
        "00000000"
        "78457950624d2a785aa53cc369960ff0"
        "0100"
        "223e543099271750905b405283f2db06"
        "000000000002"
        "0000"
    )
    assert encode_message_entryid(1, 2, 14).hex() == (
        "00000000"
        "78457950624d2a785aa53cc369960ff0"
        "0700"
        "223e543099271750905b405283f2db06"
        "000000000002"
        "0000"
        "223e543099271750905b405283f2db06"
        "00000000000e"
        "0000"
    )


def test_the_guids_differ_per_mailbox_and_from_each_other() -> None:
    providers = {mailbox_guid(n) for n in range(1, 200)}
    databases = {database_guid(n) for n in range(1, 200)}
    assert len(providers) == len(databases) == 199
    assert not providers & databases


def test_the_provider_uid_is_the_guid_the_ews_ids_carry() -> None:
    """On a real server the EWS id's moniker and the EntryID's ProviderUID are the same
    MailboxGuid; here both come from one function, and the moniker spells it."""
    blob = base64.b64decode(encode_folder_id(9, 1))
    moniker = blob[4 : 4 + 36].decode("ascii")
    assert uuid.UUID(moniker) == mailbox_guid(9)
    entry = decode_folder_entryid(encode_folder_entryid(9, 1))
    assert entry is not None and str(entry.provider_uid) == moniker


def test_a_guid_that_is_not_ours_names_no_mailbox() -> None:
    assert mailbox_id_from_guid(uuid.uuid4()) is None
    assert mailbox_id_from_guid(database_guid(1)) is None
