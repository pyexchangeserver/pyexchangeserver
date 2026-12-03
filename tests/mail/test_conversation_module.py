"""Unit tests for the hoisted conversation-derivation module.

The module is stdlib-only and shared verbatim by delivery.py (ingest stamp) and
eas/dataclasses/email.py (serializer fallback); these pin the byte contract both
sides depend on. The EAS byte-freeze (delegation is a pure refactor) is asserted
by tests/eas/test_eas_email_metadata.py passing unchanged.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from pyexchangeserver.content.conversation import (
    child_index,
    conversation_guid,
    conversation_id_hex,
    message_id_tokens,
    root_index,
)


def test_root_index_is_22_bytes_with_header() -> None:
    guid = conversation_guid("<a@b>")
    when = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
    idx = root_index(guid, when)
    assert len(idx) == 22
    assert idx[0] == 0x01
    assert idx[6:22] == guid


def test_root_index_none_when_zero_ticks() -> None:
    guid = conversation_guid("<a@b>")
    idx = root_index(guid, None)
    assert idx == b"\x01" + b"\x00" * 5 + guid


def test_conversation_id_hex_is_uppercase_32_chars() -> None:
    guid = conversation_guid("<a@b>")
    hexid = conversation_id_hex(guid)
    assert len(hexid) == 32
    assert hexid == guid.hex().upper()


def test_child_index_appends_five_bytes_prefix_property() -> None:
    parent = root_index(conversation_guid("<root@x>"), datetime(2026, 7, 17, tzinfo=UTC))
    child = child_index(parent, datetime(2026, 7, 17, 1, tzinfo=UTC), "<child@x>")
    assert len(child) == len(parent) + 5
    # The prefix property threading clients key on.
    assert child[: len(parent)] == parent


def test_child_index_deterministic_including_timestamp() -> None:
    parent = root_index(conversation_guid("<root@x>"), datetime(2026, 7, 17, tzinfo=UTC))
    when = datetime(2026, 7, 17, 3, 30, tzinfo=UTC)
    a = child_index(parent, when, "<child@x>")
    b = child_index(parent, when, "<child@x>")
    assert a == b
    # The final byte is the sha256-of-seed determinism guarantee.
    assert a[-1] == hashlib.sha256(b"<child@x>").digest()[0]


def test_child_index_code_bit_boundary_at_2_49() -> None:
    # delta_ft = (when_secs - root_secs) * 1e7; the fine/coarse threshold is 2**49.
    # 56294995 s -> delta_ft < 2**49 (code bit clear); 56294996 s -> >= (bit set).
    parent = root_index(conversation_guid("<root@x>"), datetime.fromtimestamp(0, tz=UTC))
    below = child_index(parent, datetime.fromtimestamp(56294995, tz=UTC), "<c@x>")
    at_or_above = child_index(parent, datetime.fromtimestamp(56294996, tz=UTC), "<c@x>")
    # First byte of the appended 4-byte word carries the high (code) bit.
    assert below[len(parent)] & 0x80 == 0x00
    assert at_or_above[len(parent)] & 0x80 == 0x80


def test_child_index_corrupt_parent_guard() -> None:
    when = datetime(2026, 7, 17, tzinfo=UTC)
    short = b"\x01\x00\x00"  # < 22 bytes: no GUID region
    result = child_index(short, when, "<child@x>")
    assert len(result) == 22
    assert result == root_index(conversation_guid("<child@x>"), when)


def test_message_id_tokens_order_preserving_dedupe() -> None:
    tokens = message_id_tokens("<a@x> <b@x>", "<b@x> <c@x>")
    assert tokens == ["<a@x>", "<b@x>", "<c@x>"]


def test_message_id_tokens_ignores_none_and_junk() -> None:
    assert message_id_tokens(None, "no brackets here") == []
    # Folded / CRLF-laced input yields only the bracketed, whitespace-free tokens.
    assert message_id_tokens("<a@x>\n <b@x>") == ["<a@x>", "<b@x>"]
    for token in message_id_tokens("<a@x>\r\n<b@x>"):
        assert "\r" not in token and "\n" not in token
