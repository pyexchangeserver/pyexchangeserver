"""Tests for password hashing."""

from __future__ import annotations

from pyexchangeserver.security import hash_password, verify_password


def test_hash_and_verify_roundtrip() -> None:
    h = hash_password("correct horse battery staple")
    assert verify_password(h, "correct horse battery staple")


def test_verify_rejects_wrong_password() -> None:
    h = hash_password("s3cret")
    assert not verify_password(h, "guess")


def test_hashes_are_salted_and_differ() -> None:
    assert hash_password("same") != hash_password("same")
