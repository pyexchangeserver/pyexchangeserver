"""The strict readers the three apps share for what arrives in a request
(``web/core/textinput.py``). The apps' own tests check what they do with junk ids and numbers (C6)
and with control characters (C1)."""

from __future__ import annotations

from pyexchangeserver.web.core.textinput import parse_int, parse_uint, strip_xml_illegal

#: Digits that are not ASCII: ``str.isdigit()`` is true for each, ``int()`` raises for some.
UNICODE_DIGITS = ("²", "٣", "５", "①")
LONG = "9" * 5000


def test_strip_xml_illegal_drops_what_xml_cannot_carry_and_keeps_the_rest() -> None:
    assert strip_xml_illegal("a\x00b\x01c\x08d\x0be\x0cf\x0eg\x1fh") == "abcdefgh"
    assert strip_xml_illegal("a\ud800b\udfffc￾d￿e") == "abcde"
    assert strip_xml_illegal("tab\there\r\nnext\nline") == "tab\there\r\nnext\nline"
    assert strip_xml_illegal("café 中文 \U0001f600 \u007f\u0085 �") == (
        "café 中文 \U0001f600 \u007f\u0085 �"
    )  # DEL and C1 controls are legal XML 1.0; so is U+FFFD and anything outside the BMP
    assert strip_xml_illegal("") == ""


def test_parse_uint_accepts_ascii_digits_only_and_at_most_eighteen() -> None:
    assert parse_uint("0") == 0 and parse_uint("123456789012345678") == 123456789012345678
    for junk in (
        "",
        " 5",
        "5 ",
        "-5",
        "+5",
        "1.5",
        "1_0",
        "1234567890123456789",
        LONG,
        *UNICODE_DIGITS,
    ):
        assert parse_uint(junk) is None, junk
    assert parse_uint(None) is None and parse_uint(5) is None and parse_uint(b"5") is None


def test_parse_int_takes_a_sign_and_falls_back_to_the_default() -> None:
    assert parse_int("-5") == -5 and parse_int("7") == 7 and parse_int("0") == 0
    for junk in ("", "--5", "-", "+5", "5-", LONG, "-" + LONG, *UNICODE_DIGITS):
        assert parse_int(junk, 42) == 42, junk
    assert parse_int(None, -1) == -1
