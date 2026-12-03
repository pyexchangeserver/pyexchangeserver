"""The DNS matrix is a pure htpy function of the checker's dataclasses."""

from __future__ import annotations

import base64
from collections.abc import Callable

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from htpy import Node, fragment

from adminops.fake_dns import FakeResolver
from adminops.test_dnscheck import good_dns, make_spec
from pyexchangeserver.adminops.dnscheck import Answer, DnsChecker, DomainReport, answer_txt
from pyexchangeserver.web.core.components.dnsmatrix import dns_matrix


@pytest.fixture(scope="module")
def keys_fixture() -> tuple[bytes, str]:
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


def _html(node: Node) -> str:
    return str(fragment[node])


async def _report(
    keys: tuple[bytes, str], mutate: Callable[[FakeResolver], None] | None = None
) -> DomainReport:
    spec = make_spec(keys, inbound_ready=False)
    fake = FakeResolver()
    good_dns(spec, fake)
    if mutate:
        mutate(fake)
    return await DnsChecker(fake, cache_seconds=0).check(spec)


async def test_matrix_shows_every_record_with_copy_buttons_and_mx_last(
    keys_fixture: tuple[bytes, str],
) -> None:
    report = await _report(
        keys_fixture, lambda fake: fake.set("example.com", "MX", Answer("nodata"))
    )
    html = _html(dns_matrix(report, zone_url="/step/dns/zone"))
    assert html.count("data-copy=") >= 2 * len(report.records)
    assert "Publish this last" in html  # inbound not ready: MX waits
    assert html.index('data-record="mx"') > html.index('data-record="spf"')
    assert 'href="/step/dns/zone"' in html
    assert "style=" not in html and "<script" not in html
    assert "hx-get" not in html  # no poll url given


async def test_matrix_polls_until_settled(keys_fixture: tuple[bytes, str]) -> None:
    def break_spf(fake: FakeResolver) -> None:
        fake.set("example.com", "TXT", None)

    unsettled = await _report(keys_fixture, break_spf)
    assert not unsettled.settled
    html = _html(dns_matrix(unsettled, poll_url="/step/dns/matrix"))
    assert 'hx-get="/step/dns/matrix"' in html and "every 5s" in html
    settled = await _report(keys_fixture)
    assert settled.settled
    assert "hx-get" not in _html(dns_matrix(settled, poll_url="/step/dns/matrix"))


async def test_a_txt_record_holding_script_is_text(keys_fixture: tuple[bytes, str]) -> None:
    evil = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'

    def inject(fake: FakeResolver) -> None:
        fake.set("_dmarc.example.com", "TXT", answer_txt(evil))
        fake.set("example.com", "TXT", answer_txt("v=spf1 " + evil))

    report = await _report(keys_fixture, inject)
    html = _html(dns_matrix(report, poll_url="/x"))
    assert "<script" not in html.lower().replace("&lt;script", "")
    assert "<img" not in html
    assert "&lt;script&gt;" in html or "script" not in html
