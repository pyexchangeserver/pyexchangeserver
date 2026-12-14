"""DMARC organizational domain via the Public Suffix List (RFC 7489 §3.2, §6.6.3).

Relaxed alignment is "equal Organizational Domains" and policy discovery is the From domain
then its Organizational Domain once. The previous approximation (exact-or-parent/child
suffix, plus a 4-label parent walk) failed sibling subdomains of one organization and
queried labels RFC 7489 never queries.
"""

from __future__ import annotations

import time

import dns.resolver
import pytest

from pyexchangeserver.smtp.inbound import (
    _aligned,
    _dmarc_policy_candidates,
    evaluate_dmarc,
    organizational_domain,
)
from pyexchangeserver.store import SpecialFolder

# --- organizational_domain ---------------------------------------------------


@pytest.mark.parametrize(
    "domain,expected",
    [
        ("example.com", "example.com"),
        ("mail.example.com", "example.com"),
        ("a.b.c.mail.example.com", "example.com"),
        ("foo.co.uk", "foo.co.uk"),
        ("a.b.foo.co.uk", "foo.co.uk"),
        ("shop.foo.com.au", "foo.com.au"),
        # PRIVATE-section suffixes: each tenant is its own organization.
        ("alice.github.io", "alice.github.io"),
        ("www.alice.github.io", "alice.github.io"),
        ("x.y.blogspot.com", "y.blogspot.com"),
        # Wildcard / exception rules (*.ck, !www.ck).
        ("a.b.ck", "a.b.ck"),
        ("www.ck", "www.ck"),
        # Not in the list: the implicit "*" rule, i.e. the last two labels.
        ("a.b.zzzz", "b.zzzz"),
        ("host.corp.invalid-tld", "corp.invalid-tld"),
        # Case and the FQDN dot are normalized.
        ("MAIL.Example.COM", "example.com"),
        ("mail.example.com.", "example.com"),
        # IDN, in either form.
        ("shop.münchen.de", "münchen.de"),
        ("shop.xn--mnchen-3ya.de", "xn--mnchen-3ya.de"),
    ],
)
def test_organizational_domain(domain: str, expected: str) -> None:
    assert organizational_domain(domain) == expected


@pytest.mark.parametrize("suffix", ["com", "co.uk", "github.io", "localhost", "ck"])
def test_a_name_with_no_registrable_domain_is_its_own_organization(suffix: str) -> None:
    """A public suffix / single label has nothing above it: it aligns only with itself and
    policy discovery never goes looking above it."""
    assert organizational_domain(suffix) == suffix
    assert _dmarc_policy_candidates(suffix) == [suffix]


@pytest.mark.parametrize(
    "hostile", ["", " ", ".", "a..b.com", "-", "a b.com", "*.com", "\x00", "é"]
)
def test_organizational_domain_never_raises(hostile: str) -> None:
    assert isinstance(organizational_domain(hostile), str)


# --- relaxed / strict alignment ------------------------------------------------


def test_sibling_subdomains_align_when_relaxed_but_not_strict() -> None:
    """The defect: From news.example.com, DKIM d=bounce.example.com (an ESP's layout)."""
    assert _aligned("bounce.example.com", "news.example.com") is True
    assert _aligned("bounce.example.com", "news.example.com", strict=False) is True
    assert _aligned("bounce.example.com", "news.example.com", strict=True) is False


@pytest.mark.parametrize(
    "a,b",
    [
        ("example.com", "mail.example.com"),
        ("mail.example.com", "example.com"),
        ("a.b.example.com", "c.d.example.com"),
        ("news.example.co.uk", "bounce.example.co.uk"),
        ("Bounce.Example.COM.", "news.example.com"),
        ("alice.github.io", "www.alice.github.io"),
    ],
)
def test_same_organization_aligns_relaxed(a: str, b: str) -> None:
    assert _aligned(a, b) is True


@pytest.mark.parametrize(
    "a,b",
    [
        ("foo.co.uk", "bar.co.uk"),
        ("mail.foo.co.uk", "mail.bar.co.uk"),
        ("foo.co.uk", "co.uk"),
        ("co.uk", "foo.co.uk"),
        ("alice.github.io", "bob.github.io"),
        ("alice.github.io", "github.io"),
        ("example.com", "example.org"),
        ("notexample.com", "example.com"),
        ("example.com.evil.net", "example.com"),
        ("a.zzzz", "b.zzzz"),
    ],
)
def test_different_organizations_never_align(a: str, b: str) -> None:
    assert _aligned(a, b) is False
    assert _aligned(b, a) is False
    assert _aligned(a, b, strict=True) is False


def test_a_domain_aligns_with_itself_even_without_a_registrable_domain() -> None:
    assert _aligned("co.uk", "co.uk") is True
    assert _aligned("localhost", "LOCALHOST.") is True


# --- evaluate_dmarc: alignment end to end ---------------------------------------


def _record(**tags: str) -> str:
    return "; ".join(["v=DMARC1", *(f"{k}={v}" for k, v in tags.items())])


def _only(txt: str):  # noqa: ANN202
    """A resolver publishing ``txt`` at every name it is asked for."""
    return lambda name: txt


def test_sibling_dkim_domain_passes_dmarc_under_reject() -> None:
    """Legitimate ESP mail is no longer junked: News <x@news.example.com> signed by
    d=bounce.example.com."""
    result, method, disposition = evaluate_dmarc(
        "news.example.com",
        "fail",
        "esp.invalid",
        "pass",
        "bounce.example.com",
        resolver=_only(_record(p="reject")),
    )
    assert (result, disposition) == ("pass", SpecialFolder.INBOX)
    assert "dmarc=pass" in method


def test_sibling_spf_domain_passes_dmarc_under_reject() -> None:
    result, _method, disposition = evaluate_dmarc(
        "news.example.com",
        "pass",
        "bounces.example.com",
        "none",
        None,
        resolver=_only(_record(p="reject")),
    )
    assert (result, disposition) == ("pass", SpecialFolder.INBOX)


def test_sibling_alignment_fails_under_strict_modes() -> None:
    dkim = evaluate_dmarc(
        "news.example.com",
        "fail",
        "esp.invalid",
        "pass",
        "bounce.example.com",
        resolver=_only(_record(p="reject", adkim="s")),
    )
    assert dkim[0] == "fail" and dkim[2] == SpecialFolder.JUNK
    spf = evaluate_dmarc(
        "news.example.com",
        "pass",
        "bounces.example.com",
        "fail",
        None,
        resolver=_only(_record(p="reject", aspf="s")),
    )
    assert spf[0] == "fail" and spf[2] == SpecialFolder.JUNK


@pytest.mark.parametrize(
    "from_domain,signer",
    [
        ("foo.co.uk", "bar.co.uk"),
        ("mail.foo.co.uk", "mail.bar.co.uk"),
        ("alice.github.io", "bob.github.io"),
        ("foo.co.uk", "co.uk"),
    ],
)
def test_other_registrations_under_a_public_suffix_never_align(
    from_domain: str, signer: str
) -> None:
    for dkim_domain, spf_domain, spf_result, dkim_result in [
        (signer, "esp.invalid", "fail", "pass"),
        (None, signer, "pass", "none"),
    ]:
        result, _method, disposition = evaluate_dmarc(
            from_domain,
            spf_result,
            spf_domain,
            dkim_result,
            dkim_domain,
            resolver=_only(_record(p="reject")),
        )
        assert (result, disposition) == ("fail", SpecialFolder.JUNK)


def test_a_private_suffix_tenant_aligns_with_its_own_subdomains_only() -> None:
    kwargs = {"resolver": _only(_record(p="reject"))}
    mine = evaluate_dmarc(
        "alice.github.io", "fail", "x.invalid", "pass", "www.alice.github.io", **kwargs
    )
    assert mine[0] == "pass"
    theirs = evaluate_dmarc(
        "alice.github.io", "fail", "x.invalid", "pass", "bob.github.io", **kwargs
    )
    assert theirs[0] == "fail" and theirs[2] == SpecialFolder.JUNK


# --- policy discovery (§6.6.3) ----------------------------------------------------


def _recording(published: dict[str, str]):  # noqa: ANN202
    queried: list[str] = []

    def resolver(name: str) -> str | None:
        queried.append(name)
        return published.get(name)

    return resolver, queried


def test_discovery_queries_the_from_domain_then_the_organizational_domain_only() -> None:
    resolver, queried = _recording({})
    evaluate_dmarc("a.b.news.example.co.uk", "fail", "x.invalid", "fail", None, resolver=resolver)
    # Neither the labels in between, nor `_dmarc.co.uk`.
    assert queried == ["_dmarc.a.b.news.example.co.uk", "_dmarc.example.co.uk"]


def test_a_record_on_an_intermediate_label_is_not_discovered() -> None:
    """RFC 7489 §6.6.3 skips `_dmarc.news.example.com`; only the org domain is consulted."""
    resolver, queried = _recording({"_dmarc.news.example.com": _record(p="reject")})
    result, method, disposition = evaluate_dmarc(
        "a.news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert queried == ["_dmarc.a.news.example.com", "_dmarc.example.com"]
    assert (result, disposition) == ("none", SpecialFolder.INBOX)
    assert "dmarc=none" in method


def test_the_own_record_wins_and_the_organizational_domain_is_not_queried() -> None:
    resolver, queried = _recording(
        {
            "_dmarc.news.example.com": _record(p="none"),
            "_dmarc.example.com": _record(p="reject", sp="reject"),
        }
    )
    result, _method, disposition = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert queried == ["_dmarc.news.example.com"]
    assert (result, disposition) == ("fail", SpecialFolder.INBOX)  # its own p=none applies


@pytest.mark.parametrize(
    "from_domain",
    ["example.com", "foo.co.uk", "alice.github.io", "co.uk", "github.io", "localhost"],
)
def test_an_organizational_domain_costs_one_lookup(from_domain: str) -> None:
    resolver, queried = _recording({})
    evaluate_dmarc(from_domain, "fail", "x.invalid", "fail", None, resolver=resolver)
    assert queried == [f"_dmarc.{from_domain}"]


def test_a_public_suffix_policy_is_never_applied_to_a_tenant() -> None:
    """If `_dmarc.github.io` existed it must not govern `alice.github.io`."""
    resolver, queried = _recording({"_dmarc.github.io": _record(p="reject")})
    result, _method, disposition = evaluate_dmarc(
        "alice.github.io", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert queried == ["_dmarc.alice.github.io"]
    assert (result, disposition) == ("none", SpecialFolder.INBOX)


def test_a_deeply_nested_from_domain_costs_two_lookups_at_most() -> None:
    resolver, queried = _recording({})
    evaluate_dmarc("a.b.c.d.e.f.g.paypal.com", "fail", "x.invalid", "fail", None, resolver=resolver)
    assert queried == ["_dmarc.a.b.c.d.e.f.g.paypal.com", "_dmarc.paypal.com"]


def test_ambiguous_from_discovery_is_also_two_lookups_per_candidate() -> None:
    resolver, queried = _recording({"_dmarc.example.org": _record(p="reject")})
    result, _method, disposition = evaluate_dmarc(
        "a.b.example.com",
        "pass",
        "a.b.example.com",
        "none",
        None,
        resolver=resolver,
        extra_from_domains=("x.y.example.org",),
    )
    assert queried == [
        "_dmarc.a.b.example.com",
        "_dmarc.example.com",
        "_dmarc.x.y.example.org",
        "_dmarc.example.org",
    ]
    assert (result, disposition) == ("fail", SpecialFolder.JUNK)


# --- sp= ---------------------------------------------------------------------------


def test_sp_governs_a_subdomain_without_its_own_record() -> None:
    result, method, disposition = evaluate_dmarc(
        "news.example.com",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_only_at({"_dmarc.example.com": _record(p="none", sp="reject")}),
    )
    assert (result, disposition) == ("fail", SpecialFolder.JUNK)
    assert "(p=reject)" in method


def test_sp_none_exempts_subdomains_while_p_reject_binds_the_org_domain() -> None:
    published = {"_dmarc.example.com": _record(p="reject", sp="none")}
    sub = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=_only_at(published)
    )
    assert sub[2] == SpecialFolder.INBOX
    org = evaluate_dmarc(
        "example.com", "fail", "x.invalid", "fail", None, resolver=_only_at(published)
    )
    assert org[2] == SpecialFolder.JUNK


def test_sp_is_absent_so_p_applies_to_subdomains() -> None:
    result, _method, disposition = evaluate_dmarc(
        "www.example.co.uk",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_only_at({"_dmarc.example.co.uk": _record(p="quarantine")}),
    )
    assert (result, disposition) == ("fail", SpecialFolder.JUNK)


def test_sp_is_found_through_the_public_suffix_not_the_last_two_labels() -> None:
    """`www.example.co.uk` must consult `example.co.uk` (the PSL's answer), not `co.uk`."""
    resolver, queried = _recording({"_dmarc.example.co.uk": _record(p="none", sp="reject")})
    result, _method, disposition = evaluate_dmarc(
        "www.example.co.uk", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert queried == ["_dmarc.www.example.co.uk", "_dmarc.example.co.uk"]
    assert (result, disposition) == ("fail", SpecialFolder.JUNK)


def _only_at(published: dict[str, str]):  # noqa: ANN202
    return lambda name: published.get(name)


# --- failure handling / deadline ----------------------------------------------------


def test_an_own_lookup_failure_is_still_temperror() -> None:
    def resolver(name: str) -> str | None:
        raise TimeoutError(name)

    result, _method, disposition = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert (result, disposition) == ("temperror", SpecialFolder.INBOX)


def test_an_organizational_lookup_failure_degrades_to_no_record() -> None:
    def resolver(name: str) -> str | None:
        if name == "_dmarc.news.example.com":
            return None
        raise TimeoutError(name)

    result, _method, disposition = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert (result, disposition) == ("none", SpecialFolder.INBOX)


def test_an_exhausted_deadline_skips_the_organizational_lookup() -> None:
    """The lookup is skipped, and the policy that would have decided the message is
    then unknown, not absent: ``temperror``, where this used to say ``none`` for a domain whose
    organizational record is ``p=reject``. It stays in the Inbox, as a timeout does: the budget of
    a single From domain is not one a sender can spend (the policy of a spoof is somebody
    else's)."""
    resolver, queried = _recording({"_dmarc.example.com": _record(p="reject")})
    result, _method, disposition = evaluate_dmarc(
        "news.example.com",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=resolver,
        deadline=time.monotonic() - 1,
    )
    assert queried == ["_dmarc.news.example.com"]
    assert (result, disposition) == ("temperror", SpecialFolder.INBOX)


def test_the_list_is_bundled_no_network_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Organizational-domain lookups are pure in-memory work."""
    import socket

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    assert organizational_domain("a.b.example.co.uk") == "example.co.uk"
    assert _aligned("news.example.com", "bounce.example.com") is True


def test_a_lookup_nobody_answered_is_a_temperror_as_a_timeout_is() -> None:
    """SERVFAIL (or REFUSED from every server) is dnspython's ``NoNameservers``: the policy could
    not be read, which is not "no record"."""

    def resolver(name: str) -> str | None:
        raise dns.resolver.NoNameservers()

    result, method, disposition = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert (result, disposition) == ("temperror", SpecialFolder.INBOX)
    assert method == "dmarc=temperror header.from=news.example.com"


def test_an_organizational_lookup_nobody_answered_degrades_to_no_record() -> None:
    def resolver(name: str) -> str | None:
        if name == "_dmarc.news.example.com":
            return None
        raise dns.resolver.NoNameservers()

    result, _method, disposition = evaluate_dmarc(
        "news.example.com", "fail", "x.invalid", "fail", None, resolver=resolver
    )
    assert (result, disposition) == ("none", SpecialFolder.INBOX)
