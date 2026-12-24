"""The DNS checker: every verdict and diagnosis, against a fake resolver."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pyexchangeserver.adminops.dnscheck import (
    Answer,
    DnsChecker,
    DomainReport,
    DomainSpec,
    answer_txt,
    answer_values,
    bind_zone,
    expected_records,
    first_difference,
    provider_hint,
)

from .fake_dns import AUTH_IP, PUBLIC_IPS, FakeResolver

IPV4 = "203.0.113.10"
IPV6 = "2001:db8::10"


@pytest.fixture(scope="module")
def keys() -> tuple[bytes, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, base64.b64encode(der).decode()


def make_spec(keys: tuple[bytes, str], **kw: Any) -> DomainSpec:
    pem, pub = keys
    base: dict[str, Any] = {
        "name": "example.com",
        "mail_host": "mail.example.com",
        "webmail_host": "webmail.example.com",
        "selector": "default",
        "dkim_public_key": pub,
        "ipv4": IPV4,
        "ipv6": IPV6,
        "helo_name": "mail.example.com",
        "is_primary": True,
        "dkim_private_key_pem": pem,
    }
    base.update(kw)
    return DomainSpec(**base)


def good_dns(spec: DomainSpec, fake: FakeResolver) -> None:
    """Publish every expected record correctly, with NS records for the zone."""
    fake.set("example.com", "NS", answer_values("ns1.dns.test."))
    fake.set("ns1.dns.test", "A", answer_values(AUTH_IP))
    fake.set("mail.example.com", "A", answer_values(IPV4))
    fake.set("mail.example.com", "AAAA", answer_values(IPV6))
    fake.set("webmail.example.com", "CNAME", answer_values("mail.example.com."))
    fake.set("example.com", "MX", answer_values("10 mail.example.com."))
    fake.set("example.com", "TXT", answer_txt("v=spf1 a:mail.example.com -all"))
    pub = spec.dkim_public_key
    fake.set(
        "default._domainkey.example.com",
        "TXT",
        answer_txt(("v=DKIM1; k=rsa; p=" + pub[:200], pub[200:])),
    )
    fake.set("_dmarc.example.com", "TXT", answer_txt("v=DMARC1; p=none"))
    fake.set("autodiscover.example.com", "CNAME", answer_values("webmail.example.com."))
    fake.set("10.113.0.203.in-addr.arpa", "PTR", answer_values("mail.example.com."))
    fake.set(
        "0.1.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa",
        "PTR",
        answer_values("mail.example.com."),
    )


async def run(spec: DomainSpec, fake: FakeResolver) -> DomainReport:
    return await DnsChecker(fake, cache_seconds=0).check(spec)


def rec(report: DomainReport, key: str):
    return next(r for r in report.records if r.expected.key == key)


def codes(report: DomainReport, key: str) -> set[str]:
    return {d.code for d in rec(report, key).diagnoses}


async def test_everything_right_is_ok(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    report = await run(spec, fake)
    bad = {
        r.expected.key: (r.verdict, [d.code for d in r.diagnoses])
        for r in report.records
        if r.verdict != "ok"
    }
    assert bad == {}
    assert report.settled
    assert report.auth_servers == (f"ns1.dns.test ({AUTH_IP})",)
    # authoritative servers are asked with recursion off, public ones with it on
    asked = {(s, rd) for s, n, t, rd in fake.calls if n == "example.com" and t == "MX"}
    assert (AUTH_IP, False) in asked and ("1.1.1.1", True) in asked


async def test_expected_records_primary_and_secondary(keys) -> None:
    primary = [r.key for r in expected_records(make_spec(keys))]
    assert primary[-1] == "mx"
    assert {
        "a:mail.example.com",
        "aaaa:mail.example.com",
        "webmail",
        "spf",
        "dkim",
        "dmarc",
        "autodiscover",
        "caa",
    } <= set(primary)
    assert sum(k.startswith("ptr:") for k in primary) == 2
    # The addresses are written once, at the mail host: no A / AAAA record for any other name.
    assert not {"a:webmail.example.com", "aaaa:webmail.example.com"} & set(primary)
    other = [r.key for r in expected_records(make_spec(keys, name="other.org", is_primary=False))]
    assert other == ["spf", "dkim", "dmarc", "autodiscover", "mx"]


async def test_missing_and_publish_last(keys) -> None:
    spec = make_spec(keys, inbound_ready=False)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "MX", Answer("nodata"))
    fake.set("_dmarc.example.com", "TXT", Answer("nxdomain"))
    report = await run(spec, fake)
    assert rec(report, "mx").verdict == "missing"
    assert rec(report, "mx").publish_last
    assert rec(report, "dmarc").verdict == "missing"
    assert not report.settled  # dmarc still missing
    fake.set("_dmarc.example.com", "TXT", answer_txt("v=DMARC1; p=none"))
    assert (await run(spec, fake)).settled  # only the publish-last MX remains


async def test_propagating_with_ttl_left(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set_on("8.8.8.8", "mail.example.com", "A", answer_values("198.51.100.1", ttl=1800))
    fake.set_on("9.9.9.9", "mail.example.com", "A", Answer("nxdomain"))
    report = await run(spec, fake)
    r = rec(report, "a:mail.example.com")
    assert r.verdict == "propagating"
    assert r.ttl_left == 1800
    assert {c.status for c in r.cells} == {"ok", "wrong", "missing"}


async def test_wrong_address_and_timeouts(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("mail.example.com", "A", answer_values("198.51.100.9"))
    assert rec(await run(spec, fake), "a:mail.example.com").verdict == "wrong"
    for ip in (AUTH_IP, *PUBLIC_IPS):
        fake.set_on(ip, "webmail.example.com", "CNAME", None)
        fake.set_on(ip, "webmail.example.com", "A", None)
    r = rec(await run(spec, fake), "webmail")
    assert r.verdict == "unknown"
    assert "timeout" in {d.code for d in r.diagnoses}


async def test_public_timeout_alone_does_not_spoil_ok(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set_on("9.9.9.9", "mail.example.com", "A", None)
    r = rec(await run(spec, fake), "a:mail.example.com")
    assert r.verdict == "ok"
    assert "unknown" in {c.status for c in r.cells}


async def test_spf_two_records_plus_all_and_missing_ip(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "TXT", answer_txt("v=spf1 ip4:1.2.3.4 -all", "v=spf1 -all"))
    assert "spf-two" in codes(await run(spec, fake), "spf")
    fake.set("example.com", "TXT", answer_txt("v=spf1 +all"))
    r = await run(spec, fake)
    assert "spf-plus-all" in codes(r, "spf") and rec(r, "spf").verdict == "wrong"
    fake.set("example.com", "TXT", answer_txt("v=spf1 ip4:198.51.100.0/24 -all"))
    r = await run(spec, fake)
    assert {"spf-ip-missing"} <= codes(r, "spf")
    # a range that covers us is fine even if it is not the expected text
    fake.set("example.com", "TXT", answer_txt("v=spf1 ip4:203.0.113.0/24 ip6:2001:db8::/32 ~all"))
    assert rec(await run(spec, fake), "spf").verdict == "ok"


async def test_spf_lookup_counting_and_old_provider(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    includes = " ".join(f"include:i{n}.example.net" for n in range(11))
    fake.set("example.com", "TXT", answer_txt(f"v=spf1 ip4:{IPV4} ip6:{IPV6} {includes} -all"))
    for n in range(11):
        fake.set(f"i{n}.example.net", "TXT", answer_txt("v=spf1 ip4:192.0.2.0/24 -all"))
    r = await run(spec, fake)
    assert "spf-too-many-lookups" in codes(r, "spf")
    assert rec(r, "spf").verdict == "wrong"
    # nested lookups are counted too
    fake.set(
        "example.com",
        "TXT",
        answer_txt(f"v=spf1 ip4:{IPV4} ip6:{IPV6} include:_spf.google.com -all"),
    )
    fake.set(
        "_spf.google.com",
        "TXT",
        answer_txt("v=spf1 " + " ".join(f"include:n{n}.g.test" for n in range(10)) + " ~all"),
    )
    for n in range(10):
        fake.set(f"n{n}.g.test", "TXT", answer_txt("v=spf1 -all"))
    r = await run(spec, fake)
    assert {"spf-too-many-lookups", "spf-old-provider"} <= codes(r, "spf")
    # an include of a previous provider alone is a warning, not a failure
    fake.set("_spf.google.com", "TXT", answer_txt("v=spf1 ip4:192.0.2.0/24 ~all"))
    r = await run(spec, fake)
    assert rec(r, "spf").verdict == "ok"
    assert codes(r, "spf") == {"spf-old-provider"}


async def test_spf_a_mx_and_broken_include(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "TXT", answer_txt(f"v=spf1 mx a:mail.example.com/24 ip6:{IPV6} -all"))
    fake.set("example.com", "MX", answer_values("10 mail.example.com."))
    assert rec(await run(spec, fake), "spf").verdict == "ok"
    fake.set(
        "example.com",
        "TXT",
        answer_txt(f"v=spf1 ip4:{IPV4} ip6:{IPV6} include:nothing.example.net -all"),
    )
    assert "spf-broken-include" in codes(await run(spec, fake), "spf")


async def test_dkim_ok_joins_strings_and_signs(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    r = rec(await run(spec, fake), "dkim")
    assert r.verdict == "ok" and r.diagnoses == ()
    # published as one string with spaces inside p= (legal) is still the same key
    pub = spec.dkim_public_key
    fake.set("default._domainkey.example.com", "TXT", answer_txt("v=DKIM1; k=rsa; p=" + pub))
    assert rec(await run(spec, fake), "dkim").verdict == "ok"


async def test_dkim_truncated_stray_and_different(keys) -> None:
    spec = make_spec(keys)
    pub = spec.dkim_public_key
    fake = FakeResolver()
    good_dns(spec, fake)
    name = "default._domainkey.example.com"
    fake.set(name, "TXT", answer_txt("v=DKIM1; k=rsa; p=" + pub[:255]))
    r = await run(spec, fake)
    assert rec(r, "dkim").verdict == "wrong" and "dkim-truncated" in codes(r, "dkim")
    fake.set(name, "TXT", answer_txt('v=DKIM1; k=rsa; p="' + pub + '"'))
    r = await run(spec, fake)
    assert (
        "dkim-stray" in codes(r, "dkim") and "quotation marks" in rec(r, "dkim").diagnoses[0].text
    )
    fake.set(name, "TXT", answer_txt("v=DKIM1; k=rsa; p=" + pub[:100] + " " + pub[100:]))
    assert "dkim-stray" in codes(await run(spec, fake), "dkim")
    fake.set(name, "TXT", answer_txt("v=DKIM1; k=rsa; p=" + pub[:100] + "A" + pub[101:]))
    r = await run(spec, fake)
    assert "dkim-different" in codes(r, "dkim")
    assert "character 101" in rec(r, "dkim").diagnoses[0].text
    fake.set(name, "TXT", answer_txt("v=DKIM1; k=rsa; p="))
    assert "dkim-revoked" in codes(await run(spec, fake), "dkim")


async def test_doubled_name_is_found(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.zone.pop(("default._domainkey.example.com", "TXT"))
    fake.set("default._domainkey.example.com.example.com", "TXT", answer_txt("v=DKIM1; p=x"))
    r = await run(spec, fake)
    assert rec(r, "dkim").verdict == "missing"
    assert {"missing", "doubled-name"} <= codes(r, "dkim")
    assert 'only "default._domainkey"' in rec(r, "dkim").diagnoses[1].text
    assert any(c[1] == "default._domainkey.example.com.example.com" for c in fake.calls)


async def test_mx_leftovers_cname_and_foreign(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "MX", answer_values("10 mail.example.com.", "1 aspmx.l.google.com."))
    r = await run(spec, fake)
    assert rec(r, "mx").verdict == "wrong"
    assert {"old-provider-mx", "mx-mixed"} <= codes(r, "mx")
    assert "Google" in rec(r, "mx").diagnoses[0].text
    fake.set("example.com", "MX", answer_values("10 mx.elsewhere.test."))
    assert "foreign-mx" in codes(await run(spec, fake), "mx")
    fake.set("example.com", "MX", answer_values("10 mail.example.com."))
    fake.set("mail.example.com", "CNAME", answer_values("box.hosting.test."))
    r = await run(spec, fake)
    assert rec(r, "mx").verdict == "wrong" and "mx-cname" in codes(r, "mx")


async def test_dmarc_cases(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("_dmarc.example.com", "TXT", answer_txt("v=DMARC1; rua=mailto:x@example.com"))
    assert "dmarc-policy" in codes(await run(spec, fake), "dmarc")
    fake.set(
        "_dmarc.example.com", "TXT", answer_txt("v=DMARC1; p=reject; rua=mailto:r@reports.test")
    )
    r = await run(spec, fake)
    assert rec(r, "dmarc").verdict == "ok" and "dmarc-rua-external" in codes(r, "dmarc")
    fake.set("example.com._report._dmarc.reports.test", "TXT", answer_txt("v=DMARC1"))
    assert codes(await run(spec, fake), "dmarc") == set()
    # RFC 7489 section 6.4: any case and blanks around the "=", but DMARC1 as it is
    for record in ("v=DMARC1; p=REJECT", "V=DMARC1; P=reject", "v = DMARC1 ; p = reject"):
        fake.set("_dmarc.example.com", "TXT", answer_txt(record))
        assert rec(await run(spec, fake), "dmarc").verdict == "ok", record
    fake.set("_dmarc.example.com", "TXT", answer_txt("v=dmarc1; p=reject"))
    assert codes(await run(spec, fake), "dmarc") == {"dmarc-absent"}


async def test_ptr_wrong_and_unconfirmed(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    key = f"ptr:{IPV4}"
    fake.set("10.113.0.203.in-addr.arpa", "PTR", answer_values("static-203-0-113-10.isp.test."))
    r = await run(spec, fake)
    assert rec(r, key).verdict == "wrong" and "ptr-wrong" in codes(r, key)
    assert "hosting company" in rec(r, key).diagnoses[0].text
    fake.set("10.113.0.203.in-addr.arpa", "PTR", answer_values("mail.example.com."))
    fake.set("mail.example.com", "A", answer_values("198.51.100.1"))
    assert "ptr-unconfirmed" in codes(await run(spec, fake), key)


async def test_caa_blocks_and_absent_is_fine(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    assert rec(await run(spec, fake), "caa").verdict == "ok"
    fake.set("example.com", "CAA", answer_values('0 issue "digicert.com"'))
    r = await run(spec, fake)
    assert rec(r, "caa").verdict == "wrong" and "caa-blocks" in codes(r, "caa")
    fake.set("example.com", "CAA", answer_values('0 issue "letsencrypt.org"'))
    assert rec(await run(spec, fake), "caa").verdict == "ok"


async def test_autodiscover_cname_or_address(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.zone.pop(("autodiscover.example.com", "CNAME"))
    fake.set("autodiscover.example.com", "A", answer_values(IPV4))
    assert rec(await run(spec, fake), "autodiscover").verdict == "ok"
    fake.set("autodiscover.example.com", "A", answer_values("198.51.100.2"))
    assert rec(await run(spec, fake), "autodiscover").verdict == "wrong"


async def test_untrusted_strings_are_capped(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    huge = "x" * 100_000
    fake.set("example.com", "MX", answer_values("10 " + huge + "\x1b[31m"))
    r = await run(spec, fake)
    for c in rec(r, "mx").cells:
        assert all(len(v) <= 512 for v in c.values)
    assert all(len(d.text) < 800 and "\x1b" not in d.text for d in rec(r, "mx").diagnoses)


async def test_cache_and_inflight_and_concurrency(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    now = [100.0]
    checker = DnsChecker(fake, clock=lambda: now[0], concurrency=3)
    fake.delay = 0.001
    first, second = await __import__("asyncio").gather(checker.check(spec), checker.check(spec))
    assert first is second
    n = len(fake.calls)
    assert await checker.check(spec) is first and len(fake.calls) == n  # cached
    now[0] += 16
    third = await checker.check(spec)
    assert third is not first and len(fake.calls) > n
    assert fake.max_active <= 3
    # a changed spec is never served from the cache
    assert await checker.check(make_spec(keys, helo_name="other.example.com")) is not third


def test_bind_zone_export_splits_txt(keys) -> None:
    zone = bind_zone(expected_records(make_spec(keys)), "example.com")
    dkim_line = next(ln for ln in zone.splitlines() if ln.startswith("default._domainkey"))
    assert '" "' in dkim_line  # a 2048-bit key needs more than one 255-char piece
    assert "10 mail.example.com." in zone
    assert "autodiscover.example.com.\t3600\tIN\tCNAME\tmail.example.com." in zone
    assert zone.count("\n") == len(zone.splitlines())


def hint_name(hosts: list[str]) -> str:
    hint = provider_hint(hosts)
    assert hint is not None
    return hint.name


def test_provider_hints_and_first_difference() -> None:
    assert hint_name(["dns1.registrar-servers.com."]) == "Namecheap"
    assert hint_name(["bob.ns.cloudflare.com"]) == "Cloudflare"
    assert hint_name(["ns-1.awsdns-10.org"]) == "Amazon Route 53"
    assert hint_name(["ns01.domaincontrol.com"]) == "GoDaddy"
    assert hint_name(["hydrogen.ns.hetzner.com"]) == "Hetzner"
    assert hint_name(["ns.example.net"]) == "your DNS host"
    assert provider_hint([]) is None
    assert "character 4" in first_difference("abcdef", "abcXef")


async def test_report_carries_provider_hint(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "NS", answer_values("dns1.registrar-servers.com."))
    fake.set("dns1.registrar-servers.com", "A", answer_values(AUTH_IP))
    report = await run(spec, fake)
    assert report.provider is not None and report.provider.name == "Namecheap"


def test_spf_with_no_known_address_still_authorises_the_mail_host(keys) -> None:
    """Published as shown, ``v=spf1 -all`` would have all of the domain's mail refused."""
    spec = make_spec(keys, ipv4=None, ipv6=None)
    spf = next(r for r in expected_records(spec) if r.kind == "spf")
    assert spf.value == f"v=spf1 a:{spec.mail_host} -all"


def test_autodiscover_is_asked_to_point_at_the_mail_host(keys) -> None:
    """The protocols live on the mail host: the webmail host is not where a phone must land."""
    spec = make_spec(keys)
    auto = next(r for r in expected_records(spec) if r.kind == "autodiscover")
    assert auto.value == spec.mail_host


def test_the_address_is_asked_for_in_one_place(keys) -> None:
    """Only the mail host carries the server's addresses: webmail is a CNAME to it, autodiscover
    too, and SPF names the mail host. A move of the server changes the mail host's records."""
    spec = make_spec(keys)
    records = expected_records(spec)
    with_address = {r.name for r in records if r.rtype in ("A", "AAAA")}
    assert with_address == {spec.mail_host}
    webmail = next(r for r in records if r.kind == "webmail")
    assert (webmail.name, webmail.rtype, webmail.value) == (
        spec.webmail_host,
        "CNAME",
        spec.mail_host,
    )
    spf = next(r for r in records if r.kind == "spf")
    assert spf.value == f"v=spf1 a:{spec.mail_host} -all"
    assert IPV4 not in spf.value and IPV6 not in spf.value


async def test_webmail_as_a_cname_to_the_mail_host_is_ok_without_a_note(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    r = rec(await run(spec, fake), "webmail")
    assert r.verdict == "ok"
    assert not r.diagnoses


async def test_webmail_with_the_servers_own_addresses_is_ok_with_a_note(keys) -> None:
    """The earlier advice (A / AAAA records at the webmail name) still works."""
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("webmail.example.com", "CNAME", Answer("nodata"))
    fake.set("webmail.example.com", "A", answer_values(IPV4))
    r = rec(await run(spec, fake), "webmail")
    assert r.verdict == "ok"
    assert codes(await run(spec, fake), "webmail") == {"alias-address"}


async def test_webmail_leading_elsewhere_is_wrong(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("webmail.example.com", "CNAME", answer_values("parked.example.net."))
    r = rec(await run(spec, fake), "webmail")
    assert r.verdict == "wrong"
    assert "autodiscover-wrong" in {d.code for d in r.diagnoses}


async def test_an_spf_record_that_lists_the_addresses_still_passes(keys) -> None:
    spec = make_spec(keys)
    fake = FakeResolver()
    good_dns(spec, fake)
    fake.set("example.com", "TXT", answer_txt(f"v=spf1 ip4:{IPV4} ip6:{IPV6} -all"))
    assert rec(await run(spec, fake), "spf").verdict == "ok"
