"""SyncKey codec unit tests: mint uniqueness, pre-nonce compat, parse edges."""

from __future__ import annotations

from uuid import uuid4

from pyexchangeserver.eas.synckey import (
    PRIMING_KEY,
    encode_sync_key,
    is_priming,
    parse_sync_key,
)

EPOCH = uuid4().hex


def test_every_mint_is_unique_at_the_same_state() -> None:
    # [MS-ASCMD] R5020 (S04 TC08): keys minted at the same (epoch, watermark)
    # — e.g. for two devices at the same hierarchy state — must differ.
    assert encode_sync_key(EPOCH, 7) != encode_sync_key(EPOCH, 7)


def test_minted_key_roundtrips() -> None:
    parsed = parse_sync_key(encode_sync_key(EPOCH, 42), EPOCH)
    assert parsed is not None
    assert parsed.epoch == EPOCH
    assert parsed.watermark == 42


def test_minted_key_fits_the_64_char_synckey_limit() -> None:
    # epoch (32 hex) + watermark + nonce must stay inside the EAS 64-char cap.
    assert len(encode_sync_key(EPOCH, 10**12)) <= 64


def test_pre_nonce_two_part_key_still_parses() -> None:
    parsed = parse_sync_key(f"{EPOCH}.5", EPOCH)
    assert parsed is not None
    assert parsed.watermark == 5


def test_priming_key_parses_to_watermark_zero() -> None:
    assert is_priming(PRIMING_KEY)
    parsed = parse_sync_key(PRIMING_KEY, EPOCH)
    assert parsed is not None
    assert parsed.watermark == 0


def test_epoch_mismatch_and_malformed_keys_are_rejected() -> None:
    assert parse_sync_key(encode_sync_key(EPOCH, 3), uuid4().hex) is None
    for bad in ("", "garbage", f"{EPOCH}.", f"{EPOCH}.notanint.abcd1234"):
        assert parse_sync_key(bad, EPOCH) is None
