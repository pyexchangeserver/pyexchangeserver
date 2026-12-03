"""Tests for the EAS query-value codec ([MS-ASHTTP] 2.2.1.1.1)."""

from __future__ import annotations

import base64

import pytest

from pyexchangeserver.eas.protocol import Command, int_to_version, version_to_int
from pyexchangeserver.eas.query import EasQuery, EasQueryError, build_base64_query, parse_query


def test_parse_plain_query() -> None:
    q = parse_query("Cmd=FolderSync&User=alice&DeviceId=Dev1&DeviceType=SmartPhone")
    assert q.command == "FolderSync"
    assert q.device_id == "Dev1"
    assert q.device_type == "SmartPhone"
    assert q.user == "alice"


def test_parse_plain_is_case_insensitive_on_keys() -> None:
    q = parse_query("cmd=Ping&deviceid=D&devicetype=iPhone")
    assert q.command == "Ping"
    assert q.device_id == "D"
    assert q.device_type == "iPhone"


def test_version_int_roundtrip() -> None:
    assert version_to_int("16.1") == 161
    assert version_to_int("14.1") == 141
    assert int_to_version(161) == "16.1"
    assert int_to_version(120) == "12.0"


def test_base64_roundtrip_with_params_and_policy_key() -> None:
    original = EasQuery(
        command="Sync",
        device_id="ApplC02ABC",
        device_type="iPhone",
        protocol_version="16.1",
        policy_key=1234567890,
        locale=1033,
        params={"CollectionId": "5", "Options": "x"},
    )
    encoded = build_base64_query(original)
    decoded = parse_query(encoded)
    assert decoded.command == "Sync"
    assert decoded.device_id == "ApplC02ABC"
    assert decoded.device_type == "iPhone"
    assert decoded.protocol_version == "16.1"
    assert decoded.policy_key == 1234567890
    assert decoded.locale == 1033
    assert decoded.collection_id == "5"
    assert decoded.params["Options"] == "x"


def test_base64_without_policy_key() -> None:
    q = EasQuery(
        command="FolderSync",
        device_id="D",
        device_type="iPhone",
        protocol_version="16.1",
    )
    decoded = parse_query(build_base64_query(q))
    assert decoded.policy_key is None
    assert decoded.command == "FolderSync"


def test_base64_byte_layout_is_spec_shaped() -> None:
    # version(1) command(1) locale(2) idlen(1) id devkeylen(1) typelen(1) type
    encoded = build_base64_query(
        EasQuery(
            command="Provision",
            device_id="AB",
            device_type="iOS",
            protocol_version="16.1",
        )
    )
    raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
    assert raw[0] == 161  # 16.1
    assert raw[1] == int(Command.PROVISION)  # 20
    assert raw[2:4] == b"\x00\x00"  # locale 0, little-endian
    assert raw[4] == 2 and raw[5:7] == b"AB"  # device id length + value
    assert raw[7] == 0  # policy key length 0
    assert raw[8] == 3 and raw[9:12] == b"iOS"  # device type length + value


def test_empty_query_rejected() -> None:
    with pytest.raises(EasQueryError):
        parse_query("")


def test_unknown_command_code_rejected() -> None:
    # version=161, command=99 (unknown), locale=0, idlen=1, id='D', pk=0, typelen=1, 'i'
    raw = bytes([161, 99, 0, 0, 1, ord("D"), 0, 1, ord("i")])
    token = base64.b64encode(raw).decode().rstrip("=")
    with pytest.raises(EasQueryError, match="unknown command"):
        parse_query(token)
