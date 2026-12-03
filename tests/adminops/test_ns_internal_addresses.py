"""Name servers that resolve to a private, loopback or link-local address are not queried.

Whoever controls a stored domain's zone could point its NS records at 127.0.0.1 or the cloud
metadata address and make the checker query them, and what they answered decided the verdicts."""

from __future__ import annotations

import pytest

from pyexchangeserver.adminops.dnscheck import (
    DnsChecker,
    DomainSpec,
    answer_values,
    not_globally_routable,
)

from .fake_dns import AUTH_IP, FakeResolver

SPEC = DomainSpec(
    name="hostile.example",
    mail_host="mail.hostile.example",
    webmail_host="webmail.hostile.example",
    selector="mail",
    dkim_public_key="AAAA",
    ipv4="192.0.2.1",
    ipv6=None,
    helo_name="mail.hostile.example",
    is_primary=True,
)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "127.1.2.3",
        "169.254.169.254",
        "10.0.0.5",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::5",
        "fd12:3456::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
    ],
)
def test_internal_addresses_are_not_globally_routable(ip: str) -> None:
    assert not_globally_routable(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", AUTH_IP, "203.0.113.7", "2606:4700::1111"])
def test_public_and_documentation_addresses_are_kept(ip: str) -> None:
    assert not not_globally_routable(ip)


async def test_hostile_ns_addresses_are_never_queried_and_are_explained() -> None:
    r = FakeResolver()
    r.set("hostile.example", "NS", answer_values("ns1.hostile.example.", "ns2.hostile.example."))
    r.set("ns1.hostile.example", "A", answer_values("127.0.0.1"))
    r.set("ns2.hostile.example", "A", answer_values("169.254.169.254"))
    report = await DnsChecker(r, cache_seconds=0).check(SPEC)
    queried = {call[0] for call in r.calls}
    assert "127.0.0.1" not in queried and "169.254.169.254" not in queried
    assert report.auth_servers == ()
    assert not any(c.authoritative for rec in report.records for c in rec.cells)
    codes = {d.code for d in report.notes}
    assert codes == {"ns_not_routable"}
    text = " ".join(d.text for d in report.notes)
    assert "ns1.hostile.example" in text and "127.0.0.1" in text and "ignored" in text
    # a record that had no authoritative server left says so itself
    assert all(
        any(d.code == "ns_not_routable" for d in rec.diagnoses)
        for rec in report.records
        if rec.expected.kind != "ptr"
    )


async def test_a_good_server_beside_a_hostile_one_is_still_used() -> None:
    r = FakeResolver()
    r.set("hostile.example", "NS", answer_values("ns1.hostile.example.", "ns2.hostile.example."))
    r.set("ns1.hostile.example", "A", answer_values("10.1.2.3"))
    r.set("ns2.hostile.example", "A", answer_values(AUTH_IP))
    report = await DnsChecker(r, cache_seconds=0).check(SPEC)
    assert report.auth_servers == (f"ns2.hostile.example ({AUTH_IP})",)
    assert "10.1.2.3" not in {call[0] for call in r.calls}
    assert [d.code for d in report.notes] == ["ns_not_routable"]


async def test_nothing_is_said_when_every_server_is_fine() -> None:
    r = FakeResolver()
    r.set("hostile.example", "NS", answer_values("ns1.hostile.example."))
    r.set("ns1.hostile.example", "A", answer_values(AUTH_IP))
    report = await DnsChecker(r, cache_seconds=0).check(SPEC)
    assert report.notes == ()
