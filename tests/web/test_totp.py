"""RFC 6238 codes, the recovery codes and the QR code."""

from __future__ import annotations

import base64
import hmac
import re
from datetime import UTC, datetime

import pytest

from pyexchangeserver.web.core import totp

from .helpers import assert_clean_markup

#: RFC 6238 Appendix B: the SHA-1 secret is the ASCII string "12345678901234567890"; the codes
#: there have eight digits.
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
RFC_VECTORS = [
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
]


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


@pytest.mark.parametrize(("seconds", "expected"), RFC_VECTORS)
def test_rfc_6238_vectors(seconds: int, expected: str) -> None:
    assert totp.code_for_step(RFC_SECRET, totp.step_at(_at(seconds)), digits=8) == expected


@pytest.mark.parametrize(("seconds", "expected"), RFC_VECTORS)
def test_the_six_digit_code_is_the_last_six_digits_of_the_rfc_code(
    seconds: int, expected: str
) -> None:
    six = totp.code_for_step(RFC_SECRET, totp.step_at(_at(seconds)))
    assert six == expected[-6:] and len(six) == totp.DIGITS


def test_one_step_either_side_is_accepted_and_two_are_refused() -> None:
    now = 1234567890
    step = totp.step_at(_at(now))
    for offset, accepted in [(-2, False), (-1, True), (0, True), (1, True), (2, False)]:
        code = totp.code_for_step(RFC_SECRET, step + offset)
        found = totp.match_step(RFC_SECRET, code, _at(now))
        assert found == (step + offset if accepted else None), offset


def test_match_step_returns_the_step_the_code_belongs_to() -> None:
    step = totp.step_at(_at(1111111111))
    code = totp.code_for_step(RFC_SECRET, step - 1)
    assert totp.match_step(RFC_SECRET, code, _at(1111111111)) == step - 1


def test_spaces_and_dashes_in_a_typed_code_do_not_matter() -> None:
    now = _at(1234567890)
    code = totp.code_for_step(RFC_SECRET, totp.step_at(now))
    assert totp.match_step(RFC_SECRET, f" {code[:3]} {code[3:]} ", now) is not None
    assert totp.match_step(RFC_SECRET, f"{code[:3]}-{code[3:]}", now) is not None
    assert totp.match_step(RFC_SECRET, code[:5], now) is None
    assert totp.match_step(RFC_SECRET, "", now) is None
    assert totp.match_step(RFC_SECRET, "\u0661\u0662\u0663\u0664\u0665\u0666", now) is None


def test_every_candidate_step_is_compared_whatever_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No early exit: three comparisons wherever the code matches (or not)."""
    calls: list[int] = []
    real = hmac.compare_digest

    def counting(a: bytes, b: bytes) -> bool:
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", counting)
    now = _at(1234567890)
    step = totp.step_at(now)
    for typed in (
        totp.code_for_step(RFC_SECRET, step - 1),
        totp.code_for_step(RFC_SECRET, step + 1),
        "000000",
    ):
        calls.clear()
        totp.match_step(RFC_SECRET, typed, now)
        assert len(calls) == 3


def test_a_new_secret_is_160_bits_of_valid_base32() -> None:
    secret = totp.new_secret()
    assert len(base64.b32decode(secret)) == 20
    assert totp.is_valid_secret(secret)
    assert secret != totp.new_secret()


@pytest.mark.parametrize("bad", ["", "abc", "ABCDEFGH", "A" * 31, "1" * 32, "A" * 200, "AAAA AAAA"])
def test_a_secret_that_is_not_ours_is_not_valid(bad: str) -> None:
    assert not totp.is_valid_secret(bad)


def test_the_provisioning_uri_names_the_account_and_the_issuer() -> None:
    uri = totp.provisioning_uri(RFC_SECRET, "alice@example.invalid", "webmail.example")
    assert uri.startswith("otpauth://totp/webmail.example:alice%40example.invalid?")
    assert f"secret={RFC_SECRET}" in uri and "issuer=webmail.example" in uri
    assert "digits=6" in uri and "period=30" in uri and "algorithm=SHA1" in uri


def test_the_qr_code_is_an_svg_without_any_style() -> None:
    svg = totp.qr_svg(totp.provisioning_uri(totp.new_secret(), "a@example.invalid", "x"))
    assert svg.startswith("<svg") and "<path" in svg
    assert "style" not in svg.lower()
    assert_clean_markup(svg)


def test_recovery_codes_have_at_least_60_bits_and_are_all_different() -> None:
    codes = [totp.new_recovery_code() for _ in range(200)]
    assert len(set(codes)) == 200
    for code in codes:
        assert re.fullmatch(r"([A-Z2-7]{4}-){3}[A-Z2-7]{4}", code)
        assert len(code.replace("-", "")) * 5 >= 60  # five bits a character


def test_a_recovery_code_hashes_the_same_however_it_is_typed() -> None:
    code = "ABCD-EFGH-IJKL-MNOP"
    assert totp.recovery_hash(code) == totp.recovery_hash("abcdefghijklmnop")
    assert totp.recovery_hash(code) == totp.recovery_hash(" abcd efgh-ijkl mnop ")
    assert totp.recovery_hash(code) != totp.recovery_hash("ABCD-EFGH-IJKL-MNOQ")
    assert re.fullmatch(r"[0-9a-f]{64}", totp.recovery_hash(code))


def test_the_secret_is_grouped_for_reading() -> None:
    assert totp.group_secret("ABCDEFGHIJKLMNOP") == "ABCD EFGH IJKL MNOP"
