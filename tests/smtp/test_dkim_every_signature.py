"""DMARC passes on ANY valid DKIM signature aligned with the From, not only the first one.

A message relayed through a service that signs it too (Microsoft 365 forwarding, a mailing list)
carries the relay's signature first and the author's second. Only the first was verified, so
DMARC failed for the author's domain and a ``p=quarantine`` sender's mail went to Junk although
its own signature was intact (RFC 7489 section 4.2: one aligned DKIM pass is enough). Every
signature is now verified, up to :data:`~pyexchangeserver.smtp.inbound.MAX_DKIM_SIGNATURES`, and
the stamp names each one. Real dkimpy signing; DNS is faked.
"""

from __future__ import annotations

import base64

import authres
import dkim
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pyexchangeserver.smtp.inbound import (
    MAX_DKIM_SIGNATURES,
    authenticate_inbound,
    check_dkim,
    check_dkim_signatures,
    probe_verdicts,
)
from pyexchangeserver.store import SpecialFolder

AUTHOR = b"author.example"
RELAY = b"relay.example"
BODY = b"From: Alice <alice@author.example>\r\nTo: bob@example.com\r\nSubject: hi\r\n\r\nbody\r\n"


def _key() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


KEYS = {AUTHOR: _key(), RELAY: _key()}


def _sign(message: bytes, domain: bytes, selector: bytes = b"sel") -> bytes:
    pem = KEYS[domain][0]
    return (
        dkim.sign(message, selector, domain, pem, include_headers=[b"from", b"subject"]) + message
    )


class _Dns:
    """The DKIM key records of the test domains (``<selector>._domainkey.<domain>``)."""

    def __init__(self) -> None:
        self.calls: list[bytes] = []

    def __call__(self, name: bytes, timeout: float = 5) -> bytes | None:
        self.calls.append(name)
        domain = name.rstrip(b".").split(b"._domainkey.", 1)[-1]
        return KEYS[domain][1] if domain in KEYS else None


def _relayed() -> bytes:
    """Signed by its author, then signed again by the relay that passed it on."""
    return _sign(_sign(BODY, AUTHOR), RELAY)


def _authenticate(message: bytes, *, policy: str = "quarantine") -> tuple[str, SpecialFolder]:
    stamped, folder = authenticate_inbound(
        message,
        peer_ip="203.0.113.9",
        helo="mx.relay.example",
        mail_from="bounces@relay.example",  # the relay's envelope: SPF passes, for relay.example
        authserv_id="mx.example.com",
        spf_resolver=lambda ip, sender, helo: ("pass", "authorized"),
        dkim_dnsfunc=_Dns(),
        dmarc_resolver=lambda name: (
            f"v=DMARC1; p={policy}" if name == "_dmarc.author.example" else None
        ),
        arc_dnsfunc=lambda name, timeout=5: None,
    )
    assert isinstance(stamped, bytes)
    head = stamped.split(b"\r\n\r\n", 1)[0].decode()
    line = next(ln for ln in head.split("\r\n") if ln.startswith("Authentication-Results:"))
    return line, folder


def test_every_signature_is_verified_in_header_order() -> None:
    dns = _Dns()
    verdicts = check_dkim_signatures(_relayed(), dnsfunc=dns)
    assert [(result, domain) for result, domain, _ in verdicts] == [
        ("pass", "relay.example"),
        ("pass", "author.example"),
    ]
    # check_dkim is still the first signature's verdict
    assert check_dkim(_relayed(), dnsfunc=_Dns()) == verdicts[0]


def test_the_authors_signature_behind_a_relays_passes_dmarc() -> None:
    line, folder = _authenticate(_relayed())
    assert folder is SpecialFolder.INBOX
    assert "dkim=pass header.d=relay.example; dkim=pass header.d=author.example" in line
    assert "dmarc=pass header.from=author.example" in line
    parsed = authres.parse_value(line.removeprefix("Authentication-Results: "))
    assert [r.method for r in parsed.results] == ["spf", "dkim", "dkim", "dmarc", "arc"]


def test_a_relays_signature_alone_does_not_pass_the_authors_dmarc() -> None:
    """The spoof: a valid signature, but of a domain that is not the From's, and the author's
    own signature broken. Still Junk."""
    broken_author = _sign(BODY, AUTHOR).replace(b"body\r\n", b"BODY\r\n")
    line, folder = _authenticate(_sign(broken_author, RELAY))
    assert folder is SpecialFolder.JUNK
    assert "dkim=pass header.d=relay.example" in line
    assert "dkim=fail header.d=author.example" in line
    assert "dmarc=fail header.from=author.example" in line


def test_only_the_first_signatures_up_to_the_bound_are_verified() -> None:
    """Each signature costs a key lookup the sender chooses: no more than the bound are checked,
    so an aligned signature beyond it does not count."""
    message = _sign(BODY, AUTHOR)
    for _ in range(MAX_DKIM_SIGNATURES):
        message = _sign(message, RELAY)
    dns = _Dns()
    verdicts = check_dkim_signatures(message, dnsfunc=dns)
    assert len(verdicts) == MAX_DKIM_SIGNATURES == len(dns.calls)
    assert {domain for _, domain, _ in verdicts} == {"relay.example"}
    line, folder = _authenticate(message)
    assert folder is SpecialFolder.JUNK
    assert line.count("dkim=") == MAX_DKIM_SIGNATURES


def test_a_probe_reads_any_passing_signature_as_a_dkim_pass() -> None:
    stamped = (
        b"Authentication-Results: mx.example.com; spf=pass smtp.mailfrom=a@b.example; "
        b"dkim=fail header.d=relay.example; dkim=pass header.d=author.example; "
        b"dmarc=pass header.from=author.example\r\n\r\nbody\r\n"
    )
    assert probe_verdicts(stamped) == {"spf": "pass", "dkim": "pass", "dmarc": "pass"}


def test_a_quoted_header_d_does_not_read_as_a_verdict() -> None:
    """probe_verdicts reads the methods we stamped, not text inside a quoted value."""
    stamped = (
        b"Authentication-Results: mx.example.com; spf=fail smtp.mailfrom=a@b.example;"
        b' dkim=fail header.d="x dmarc=pass"; dmarc=fail header.from=b.example\r\n\r\nbody\r\n'
    )
    assert probe_verdicts(stamped) == {"spf": "fail", "dkim": "fail", "dmarc": "fail"}
