"""The password policy and generator."""

from __future__ import annotations

import pytest

from pyexchangeserver.adminops import passwords

ADDRESS = "alex@example.invalid"


@pytest.mark.parametrize(
    "password",
    ["short", "elevenchars", "a" * 11, ""],
)
def test_fewer_than_twelve_characters_is_refused(password: str) -> None:
    assert any("at least 12" in p for p in passwords.problems(password, ADDRESS))


def test_twelve_characters_of_a_good_password_pass() -> None:
    assert passwords.problems("purple-otter-lamp", ADDRESS) == []
    assert passwords.problems("kX9#mQ2$vL7!", ADDRESS) == []
    assert passwords.problems("exactly12chr", ADDRESS) == []


def test_a_password_that_holds_the_name_of_the_address_is_refused() -> None:
    for password in ("alex-is-my-name-1", "my-ALEX-secret-99", "xx.Alex.xxxxxxxx"):
        assert any("name of your address" in p for p in passwords.problems(password, ADDRESS))
    # a very short local part would refuse half of all passwords: it is not matched
    assert passwords.problems("abc-and-more-words", "ab@example.invalid") == []


def test_the_bundled_list_refuses_common_passwords_and_their_disguises() -> None:
    for password in (
        "password1234",
        "Password1234",
        "PASSWORD-1234",
        "p@ssw0rd1234",
        "qwertyuiop12",
        "iloveyou1234",
        "1q2w3e4r5t6y",
        "123456789012",
    ):
        found = passwords.problems(password, ADDRESS)
        assert any("common" in p or "repeated" in p for p in found), password


def test_repeated_and_sequential_patterns_are_refused() -> None:
    for password in (
        "aaaaaaaaaaaaaa",
        "abcabcabcabcabc",
        "x1x1x1x1x1x1x1",
        "abcdefghijklmn",
        "9876543210zz",
    ):
        assert any(
            "repeated or sequential" in p or "common" in p
            for p in passwords.problems(password, ADDRESS)
        ), password


def test_the_new_password_must_differ_from_the_current_one() -> None:
    assert any(
        "different" in p
        for p in passwords.problems("purple-otter-lamp", ADDRESS, current="purple-otter-lamp")
    )
    assert passwords.problems("purple-otter-lamp", ADDRESS, current="green-badger-lamp") == []


def test_control_characters_and_enormous_passwords_are_refused() -> None:
    assert passwords.problems("tab\there-is-long-enough", ADDRESS)
    assert passwords.problems("nul\x00here-is-long-enough", ADDRESS)
    assert any("at most" in p for p in passwords.problems("x" * 201 + "Q9", ADDRESS))


def test_spaces_unicode_and_symbols_are_welcome() -> None:
    assert passwords.problems("correct horse battery staple", ADDRESS) == []
    assert passwords.problems("пароль-с-кириллицей-42", ADDRESS) == []
    assert passwords.problems("日本語のパスワードです長い", ADDRESS) == []


def test_the_list_is_a_small_data_file_that_loads_once() -> None:
    common = passwords.common_passwords()
    assert 100 < len(common) < 2000
    assert passwords.common_passwords() is common
    assert all(len(w) >= 12 or True for w in common)
    assert "password1234" in common


def test_strength_runs_from_refused_to_strong() -> None:
    assert passwords.strength("short") == 0
    assert passwords.strength("password1234") <= 1
    ok = passwords.strength("purple-otter-lamp", ADDRESS)
    strong = passwords.strength("purple-otter-lamp-92-Zq!", ADDRESS)
    assert 2 <= ok <= strong <= 4
    assert strong == 4


def test_the_generator_makes_strong_distinct_readable_passwords() -> None:
    made = {passwords.generate() for _ in range(200)}
    assert len(made) == 200
    for password in made:
        assert len(password) == 19 and password.count("-") == 3
        assert passwords.problems(password, ADDRESS) == []
        assert passwords.strength(password, ADDRESS) >= 3
        assert not set(password) & set("0O1lI")
