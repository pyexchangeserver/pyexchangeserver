"""Trusted forwarders, the pure part: which envelope senders match a listed address, whether a
provider's ``Authentication-Results`` vouches for the DMARC pass, and the setting that adds
providers."""

from __future__ import annotations

import pytest

from pyexchangeserver.config import Config
from pyexchangeserver.smtp.forwarders import (
    BUILTIN_PROVIDERS,
    envelope_matches,
    provider_of,
    provider_table,
    provider_vouches,
)

MS = "mx.microsoft.com"
GOOGLE = "mx.google.com"

# The shape Outlook.com forwarding delivers (local parts anonymised).
MICROSOFT_HEAD = (
    "Return-Path: <forwarder+SRS=AbCdE=K1=microsoft.com=microsoft-noreply@outlook.com>\r\n"
    "arc-authentication-results: i=1; mx.microsoft.com 1; spf=none; dmarc=none; dkim=none;\r\n"
    " arc=none\r\n"
    "authentication-results: mx.microsoft.com 1; spf=pass (sender IP is 192.0.2.77)\r\n"
    " smtp.mailfrom=microsoft.com; dkim=pass (signature was verified)\r\n"
    " header.d=microsoft.com;dmarc=pass action=none header.from=microsoft.com;compauth=pass\r\n"
    " reason=100\r\n"
    "From: Microsoft <microsoft-noreply@microsoft.com>\r\n"
    "Subject: hello\r\n"
)

GMAIL_HEAD = (
    "Authentication-Results: mx.google.com;\r\n"
    "       dkim=pass header.i=@example.com header.s=sel header.b=abc;\r\n"
    "       spf=pass (google.com: domain of x@example.com designates 192.0.2.1 as permitted"
    " sender) smtp.mailfrom=x@example.com;\r\n"
    "       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.com\r\n"
    "From: Someone <someone@example.com>\r\n"
)


def _head(*fields: str, sep: bool = True) -> bytes:
    return ("".join(f + "\r\n" for f in fields) + ("From: a@example.com\r\n\r\nbody")).encode()


def _vouches(head: str | bytes, authserv: str = MS, domain: str = "microsoft.com") -> bool:
    raw = head.encode() if isinstance(head, str) else head
    return provider_vouches(raw + b"\r\nbody", authserv, domain)


# ---- the header check ---------------------------------------------------------------------


def test_the_microsoft_forwarding_header_vouches() -> None:
    assert _vouches(MICROSOFT_HEAD)


def test_the_gmail_header_vouches() -> None:
    assert _vouches(GMAIL_HEAD, GOOGLE, "example.com")


def test_a_pass_only_inside_a_comment_does_not_count() -> None:
    head = (
        "Authentication-Results: mx.microsoft.com 1; spf=pass smtp.mailfrom=x.example;"
        " dmarc=fail header.from=microsoft.com (dmarc=pass header.from=microsoft.com (nested))\r\n"
    )
    assert not _vouches(head)
    only = (
        "Authentication-Results: mx.microsoft.com 1; spf=pass"
        " (dmarc=pass header.from=microsoft.com) smtp.mailfrom=x.example\r\n"
    )
    assert not _vouches(only)


def test_a_forged_pass_beside_the_providers_real_fail_does_not_vouch() -> None:
    forged = "Authentication-Results: mx.microsoft.com 1; dmarc=pass header.from=microsoft.com\r\n"
    real = "Authentication-Results: mx.microsoft.com 1; dmarc=fail header.from=microsoft.com\r\n"
    assert not _vouches(forged + real)
    assert not _vouches(real + forged)


def test_a_provider_field_without_a_dmarc_result_fails_the_test() -> None:
    no_dmarc = "Authentication-Results: mx.microsoft.com 1; spf=pass smtp.mailfrom=x.example\r\n"
    good = "Authentication-Results: mx.microsoft.com 1; dmarc=pass header.from=microsoft.com\r\n"
    assert not _vouches(no_dmarc)
    assert not _vouches(good + no_dmarc)


def test_several_dmarc_results_in_one_field_must_all_pass() -> None:
    head = (
        "Authentication-Results: mx.microsoft.com 1; dmarc=pass header.from=microsoft.com;"
        " dmarc=fail header.from=microsoft.com\r\n"
    )
    assert not _vouches(head)


def test_no_provider_field_means_no() -> None:
    assert not _vouches("Subject: hi\r\n")
    assert not _vouches("Authentication-Results: mx.example.net; dmarc=pass header.from=a.example")


def test_another_authserv_ids_field_is_ignored() -> None:
    other = "Authentication-Results: mx.example.net; dmarc=fail header.from=microsoft.com\r\n"
    good = "Authentication-Results: mx.microsoft.com 1; dmarc=pass header.from=microsoft.com\r\n"
    assert _vouches(other + good)
    # ... and another id's pass does not stand in for the provider's
    assert not _vouches(good.replace("mx.microsoft.com 1", "mx.example.net"))


def test_header_from_must_be_the_domain_dmarc_judged() -> None:
    assert not _vouches(MICROSOFT_HEAD, MS, "example.org")
    assert not _vouches(MICROSOFT_HEAD, MS, "microsoft.com.example.org")


def test_gmails_organizational_header_from_vouches_for_a_subdomain() -> None:
    """Gmail names the organizational domain in ``header.from`` (seen: From ``lists.<org>`` with
    ``header.from=<org>``): that domain counts when the caller says it is the From's."""
    head = GMAIL_HEAD.replace("header.from=example.com", "header.from=example.org").encode()
    raw = head + b"\r\nbody"
    assert provider_vouches(raw, GOOGLE, "lists.example.org", "example.org")
    # without the organizational domain, or with another organization's, it is a no
    assert not provider_vouches(raw, GOOGLE, "lists.example.org")
    assert not provider_vouches(raw, GOOGLE, "lists.example.net", "example.net")
    # every field must still pass: a real fail beside it is a no
    fail = GMAIL_HEAD.replace("dmarc=pass", "dmarc=fail").encode()
    assert not provider_vouches(
        fail + head + b"\r\nbody", GOOGLE, "lists.example.org", "example.org"
    )


def test_arc_and_original_authentication_results_do_not_count() -> None:
    for name in ("ARC-Authentication-Results", "Authentication-Results-Original"):
        head = f"{name}: i=1; mx.microsoft.com 1; dmarc=pass header.from=microsoft.com\r\n"
        assert not _vouches(head), name
    # one of them next to a real field does not change that field's verdict
    real_fail = (
        "Authentication-Results: mx.microsoft.com 1; dmarc=fail header.from=microsoft.com\r\n"
    )
    arc = (
        "ARC-Authentication-Results: i=1; mx.microsoft.com 1; dmarc=pass"
        " header.from=microsoft.com\r\n"
    )
    assert not _vouches(arc + real_fail)


def test_folded_fields_are_read() -> None:
    head = (
        "Authentication-Results:\r\n\tmx.microsoft.com\r\n 1;\r\n\tdmarc=pass\r\n"
        "\theader.from=microsoft.com\r\n"
    )
    assert _vouches(head)


def test_case_trailing_dot_and_version_are_ignored() -> None:
    head = "AUTHENTICATION-RESULTS: MX.Microsoft.COM. 1; DMARC=PASS HEADER.FROM=Microsoft.COM.\r\n"
    assert _vouches(head)
    assert _vouches(head, "mx.microsoft.com.")


def test_a_field_after_the_header_block_is_not_read() -> None:
    body_field = "Authentication-Results: mx.microsoft.com 1; dmarc=pass header.from=microsoft.com"
    raw = b"Subject: hi\r\n\r\n" + body_field.encode() + b"\r\n"
    assert not provider_vouches(raw, MS, "microsoft.com")


def test_garbage_in_a_provider_field_is_a_no_not_an_error() -> None:
    assert not _vouches("Authentication-Results: mx.microsoft.com 1 dmarc=pass\r\n")
    assert not _vouches("Authentication-Results: mx.microsoft.com\r\n")


# ---- the envelope match --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mail_from", "listed", "expected"),
    [
        ("forwarder@outlook.com", "forwarder@outlook.com", True),
        ("forwarder+SRS=AbCdE=K1=microsoft.com=noreply@outlook.com", "forwarder@outlook.com", True),
        ("forwarder+caf_=bob=example.org@gmail.com", "forwarder@gmail.com", True),
        ("Forwarder@OUTLOOK.COM", "forwarder@outlook.com", True),
        ("forwarder+tag@outlook.com", "forwarder@outlook.com", True),
        ("forwarder@gmail.com", "forwarder@outlook.com", False),
        ("forwarderx@outlook.com", "forwarder@outlook.com", False),
        ("forwarder-x@outlook.com", "forwarder@outlook.com", False),
        ("forwarder@sub.example.com", "forwarder@example.com", False),
        ("forwarder@outlook.com", "forwarder+tag@outlook.com", False),
        ("", "forwarder@outlook.com", False),
        (None, "forwarder@outlook.com", False),
        ("@outlook.com", "forwarder@outlook.com", False),
        ("forwarder@outlook.com", "@outlook.com", False),
    ],
)
def test_the_envelope_match(mail_from: str | None, listed: str, expected: bool) -> None:
    assert envelope_matches(mail_from, listed) is expected


# ---- providers and the setting -------------------------------------------------------------


def test_the_built_in_providers() -> None:
    assert provider_of("outlook.com", BUILTIN_PROVIDERS) == MS
    assert provider_of("HOTMAIL.CO.UK", BUILTIN_PROVIDERS) == MS
    assert provider_of("live.se", BUILTIN_PROVIDERS) == MS
    assert provider_of("gmail.com", BUILTIN_PROVIDERS) == GOOGLE
    assert provider_of("googlemail.com", BUILTIN_PROVIDERS) == GOOGLE
    assert provider_of("example.org", BUILTIN_PROVIDERS) is None
    assert provider_of("sub.outlook.com", BUILTIN_PROVIDERS) is None
    assert len(BUILTIN_PROVIDERS) == 34


def test_the_operator_adds_to_and_overrides_the_table() -> None:
    table = provider_table((("example.org", GOOGLE), ("gmail.com", "mx.other.example")))
    assert table["example.org"] == GOOGLE
    assert table["gmail.com"] == "mx.other.example"
    assert table["outlook.com"] == MS


def test_the_setting_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PYEXCHANGE_FORWARDER_PROVIDERS",
        " Example.ORG = mx.google.com ,bad,=x,y.example=,z.example=a b,w.example=mx.one.example,"
        "w.example=mx.two.example,@q.example=mx.x",
    )
    config = Config.from_env()
    assert dict(config.forwarder_providers) == {
        "example.org": "mx.google.com",
        "w.example": "mx.two.example",
    }
    assert config.forwarder_providers_ignored == (
        "bad",
        "=x",
        "y.example=",
        "z.example=a b",
        "@q.example=mx.x",
    )


def test_the_setting_defaults_to_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_FORWARDER_PROVIDERS", raising=False)
    config = Config.from_env()
    assert config.forwarder_providers == () and config.forwarder_providers_ignored == ()
