"""MD1 A4: the weekly digest names each domain when more than one reported."""

from __future__ import annotations

from pyxops import dmarc_digest

from .test_ops_dmarc_digest import summary


def _by_domain() -> dict[str, dict[str, object]]:
    return {
        "example.org": {"messages": 120, "dmarc_pass": 120, "policy": {"p": "none"}},
        "example.net": {"messages": 8, "dmarc_pass": 7, "policy": {"p": "none"}},
    }


def test_the_digest_lists_each_domain() -> None:
    _title, message, _priority, _tags = dmarc_digest.build_message(
        summary(domains=["example.net", "example.org"], by_domain=_by_domain())
    )
    assert "Per domain: example.net 8 (87.5%, p=none), example.org 120 (100.0%, p=none)." in message


def test_a_failing_digest_still_names_the_domains() -> None:
    title, message, priority, _tags = dmarc_digest.build_message(
        summary(
            domains=["example.net", "example.org"],
            by_domain=_by_domain(),
            failing={
                "messages": 1,
                "sources": [{"ip": "203.0.113.5", "rdns": None, "messages": 1}],
            },
        )
    )
    assert priority == "high" and "1 failing" in title
    assert "Per domain: example.net 8" in message
    assert "203.0.113.5 x1" in message


def test_a_single_domain_digest_is_unchanged() -> None:
    _title, message, _priority, _tags = dmarc_digest.build_message(summary())
    assert "Per domain" not in message
    _title, message, _priority, _tags = dmarc_digest.build_message(
        summary(by_domain={"example.org": {"messages": 143, "dmarc_pass": 143}})
    )
    assert "Per domain" not in message
