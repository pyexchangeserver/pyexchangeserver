"""The send-identity gate reads a From as every reader of it does (smtp-submission-1).

``From: own@example.com <other@example.com>`` is read by the stdlib's modern parser as the leading
address-spec (with a defect), by RFC 5322 readers and by receivers as the angle-addr. The gate must
not take it for the caller's own From: it is rewritten to the caller's primary address.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.sendidentity import CallerIdentity, gate_send_identity

ALICE = "alice@example.com"


@pytest.mark.parametrize(
    "value",
    [
        "alice@example.com <ceo@example.com>",
        "alice@example.com (CEO) <ceo@example.com>",
        "alice@example.com <ceo@bank.example>",
    ],
)
def test_a_from_that_readers_read_differently_is_not_the_callers(value: str) -> None:
    identity = CallerIdentity(
        user_id=1, primary_address=ALICE, owned=frozenset({ALICE}), on_behalf=()
    )
    raw = f"From: {value}\r\nTo: x@example.net\r\nSubject: s\r\n\r\nbody\r\n".encode()
    gated = gate_send_identity(identity, raw)
    assert gated != raw
    assert b"ceo@" not in gated.split(b"\r\n\r\n")[0]


def test_a_plain_owned_from_still_passes_untouched() -> None:
    identity = CallerIdentity(
        user_id=1, primary_address=ALICE, owned=frozenset({ALICE}), on_behalf=()
    )
    raw = b"From: Alice A <alice@example.com>\r\nTo: x@example.net\r\n\r\nbody\r\n"
    assert gate_send_identity(identity, raw) == raw
