"""A DKIM (or ARC) key lookup that fails TEMPORARILY is ``temperror``, never ``fail``.

The simulation: the server's own lookup code (``_default_dkim_dnsfunc``, ``dns.resolver``, a real
UDP socket) asks a small authoritative name server in this process (``tests/support/fake_dns.py``)
that answers, per name, the real key, NXDOMAIN, SERVFAIL, REFUSED, nothing at all (a timeout), or
nothing for a while and then the key. Real dkimpy-signed messages go through
``authenticate_inbound`` and through ``InboundHandler._deliver`` with a temporary database: the
stamped ``Authentication-Results``, the DMARC result, the folder and the time taken are checked.

What stays permanent: a key that does not exist (NXDOMAIN, or a name with no TXT record) is
``dkim=fail`` as it was, and so are a tampered body and a wrong key. dkimpy turns a
``DnsTimeoutError`` of a ``dnsfunc`` into a failed signature; that is covered here too, with the
function injected.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Iterator
from typing import Any

import dkim
import dns.exception
import dns.resolver
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fake_dns import FakeDns, Flaky, Rule
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import (
    AUTH_DKIM_DEADLINE,
    AUTH_TOTAL_DEADLINE,
    InboundHandler,
    authenticate_inbound,
    check_arc,
    check_dkim,
    check_dkim_signatures,
)
from pyexchangeserver.store import Item, Mailbox, SpecialFolder, create_user, session_scope
from pyexchangeserver.store.service import folder_by_role

AUTHOR = b"author.example"
RELAY = b"relay.example"
KEY_NAME = "sel._domainkey.author.example"
RELAY_KEY_NAME = "sel._domainkey.relay.example"
BODY = (
    b"From: Alice <alice@author.example>\r\nTo: bob@example.com\r\nSubject: hi\r\n"
    b"Message-ID: <one@author.example>\r\n\r\nbody\r\n"
)

# the lookup budget of the simulation: short, so the tests are quick, and the same code paths
LOOKUP = 0.8  # DNS_LOOKUP_TIMEOUT: the resolver's whole time for one lookup
TRY = 0.2  # the resolver's time for one query before it sends the next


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


KEY_PEM, KEY_RECORD = _key()
OTHER_PEM, OTHER_RECORD = _key()


def _sign(message: bytes, domain: bytes = AUTHOR, pem: bytes = KEY_PEM) -> bytes:
    sig = dkim.sign(message, b"sel", domain, pem, include_headers=[b"from", b"subject"])
    return sig + message


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDns]:
    """The name server, and the server's key lookup (and its lookup budget) pointed at it."""
    with FakeDns() as fake:

        def resolver() -> dns.resolver.Resolver:
            made = dns.resolver.Resolver(configure=False)
            made.nameservers = ["127.0.0.1"]
            made.port = fake.port
            made.timeout = TRY
            return made

        monkeypatch.setattr(inbound_module, "_new_dkim_resolver", resolver)
        monkeypatch.setattr(inbound_module, "DNS_LOOKUP_TIMEOUT", LOOKUP)
        yield fake


# --- the lookup itself -------------------------------------------------------------------------


def test_the_default_lookup_answers_the_key_or_none_for_a_key_that_does_not_exist(
    server: FakeDns,
) -> None:
    server.rules = {KEY_NAME: KEY_RECORD, "empty.example": "empty"}
    name = KEY_NAME.encode() + b"."
    assert inbound_module._default_dkim_dnsfunc(name) == KEY_RECORD
    assert inbound_module._default_dkim_dnsfunc(b"gone.example.") is None  # NXDOMAIN
    assert inbound_module._default_dkim_dnsfunc(b"empty.example.") is None  # no TXT


@pytest.mark.parametrize("rule", ["servfail", "refused", "drop"])
def test_the_default_lookup_raises_where_it_could_not_be_answered(
    server: FakeDns, rule: Rule
) -> None:
    server.rules = {KEY_NAME: rule}
    with pytest.raises((dns.resolver.NoNameservers, dns.exception.Timeout)):
        inbound_module._default_dkim_dnsfunc(KEY_NAME.encode() + b".")


# --- authenticate_inbound ----------------------------------------------------------------------

# (what the name server answers for the key) -> (dkim, dmarc, folder under p=reject)
MODES: dict[str, tuple[Rule, str, str, SpecialFolder]] = {
    "key": (KEY_RECORD, "pass", "pass", SpecialFolder.INBOX),
    "nxdomain": ("nxdomain", "fail", "fail", SpecialFolder.JUNK),
    "no-txt": ("empty", "fail", "fail", SpecialFolder.JUNK),
    "wrong-key": (OTHER_RECORD, "fail", "fail", SpecialFolder.JUNK),
    "servfail": ("servfail", "temperror", "temperror", SpecialFolder.JUNK),
    "refused": ("refused", "temperror", "temperror", SpecialFolder.JUNK),
    "timeout": ("drop", "temperror", "temperror", SpecialFolder.JUNK),
    "timeout-once": (Flaky(KEY_RECORD, hold=1.0), "pass", "pass", SpecialFolder.INBOX),
}


def _authenticate(
    message: bytes, *, policy: str = "reject", **extra: Any
) -> tuple[str, SpecialFolder, float]:
    """The ``Authentication-Results`` line, the folder and the seconds ``authenticate_inbound`` took
    with the real key lookup (SPF and the DMARC policy are answered locally)."""
    started = time.monotonic()
    stamped, folder = authenticate_inbound(
        message,
        peer_ip="203.0.113.9",
        helo="mx.relay.example",
        mail_from="bounces@relay.example",  # SPF passes for the relay, which is not the From
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("pass", "authorized"),
        dmarc_resolver=lambda name: (
            f"v=DMARC1; p={policy}" if name == "_dmarc.author.example" else None
        ),
        **extra,
    )
    took = time.monotonic() - started
    assert isinstance(stamped, bytes)
    head = stamped.split(b"\r\n\r\n", 1)[0].decode()
    line = next(ln for ln in head.split("\r\n") if ln.startswith("Authentication-Results:"))
    return line, folder, took


@pytest.mark.parametrize("mode", list(MODES))
def test_authenticate_inbound_against_a_real_name_server(server: FakeDns, mode: str) -> None:
    rule, dkim_result, dmarc_result, folder = MODES[mode]
    server.rules = {KEY_NAME: rule}
    line, got_folder, took = _authenticate(_sign(BODY))
    assert f"dkim={dkim_result} header.d=author.example" in line, line
    assert f"dmarc={dmarc_result} header.from=author.example" in line, line
    assert got_folder is folder
    assert took < AUTH_DKIM_DEADLINE < AUTH_TOTAL_DEADLINE  # inside the budgets, timeout or not
    queries = server.count(KEY_NAME)
    if mode in ("servfail", "refused"):
        assert queries == 2  # asked, failed, asked once more (and no more)
    elif mode in ("timeout", "timeout-once"):
        assert queries >= 2 and took >= LOOKUP  # the resolver's tries, and the retry after them
    else:
        assert queries == 1  # a permanent verdict is not repeated


def test_a_timeout_takes_two_lookups_and_no_more(server: FakeDns) -> None:
    server.rules = {KEY_NAME: "drop"}
    line, _folder, took = _authenticate(_sign(BODY))
    assert "dkim=temperror" in line
    assert 2 * LOOKUP * 0.9 <= took < 2 * (LOOKUP + 4 * TRY) + 1.0, took


def test_a_tampered_body_is_a_fail_with_the_key_in_place(server: FakeDns) -> None:
    server.rules = {KEY_NAME: KEY_RECORD}
    line, folder, _took = _authenticate(_sign(BODY).replace(b"body", b"BODY"))
    assert "dkim=fail header.d=author.example" in line
    assert "dmarc=fail" in line and folder is SpecialFolder.JUNK
    assert server.count(KEY_NAME) == 1


def test_a_temperror_under_p_none_stays_in_the_inbox(server: FakeDns) -> None:
    server.rules = {KEY_NAME: "servfail"}
    line, folder, _took = _authenticate(_sign(BODY), policy="none")
    assert "dkim=temperror" in line and "dmarc=temperror" in line
    assert folder is SpecialFolder.INBOX


def test_an_aligned_signature_that_could_not_be_checked_beside_a_passing_relay_one(
    server: FakeDns,
) -> None:
    """The forwarded message: the relay's signature verifies, the author's key lookup SERVFAILs."""
    server.rules = {KEY_NAME: "servfail", RELAY_KEY_NAME: KEY_RECORD}
    message = _sign(_sign(BODY), domain=RELAY)
    line, folder, _took = _authenticate(message)
    assert "dkim=pass header.d=relay.example" in line
    assert "dkim=temperror header.d=author.example" in line
    assert "dmarc=temperror" in line and folder is SpecialFolder.JUNK
    # the other way round: the author's key is there, the relay's is not: the aligned one passes
    server.rules = {KEY_NAME: KEY_RECORD, RELAY_KEY_NAME: "servfail"}
    line, folder, _took = _authenticate(message)
    assert "dmarc=pass" in line and folder is SpecialFolder.INBOX


# --- a DnsTimeoutError of any dnsfunc ----------------------------------------------------------


def test_a_dns_timeout_error_of_an_injected_dnsfunc_is_a_temperror_and_is_retried() -> None:
    calls: list[bytes] = []

    def dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        calls.append(name)
        raise dkim.DnsTimeoutError("slow")

    message = _sign(BODY)
    assert check_dkim(message, dnsfunc=dnsfunc) == (
        "temperror",
        "author.example",
        "dkim=temperror header.d=author.example",
    )
    assert len(calls) == 1  # (check_dkim has no retry instant)
    calls.clear()
    verdicts = check_dkim_signatures(message, dnsfunc=dnsfunc, retry_until=time.monotonic() + 60)
    assert [v[0] for v in verdicts] == ["temperror"] and len(calls) == 2


def test_a_dns_timeout_error_then_the_key_is_a_pass() -> None:
    state = {"calls": 0}

    def dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        state["calls"] += 1
        if state["calls"] == 1:
            raise dkim.DnsTimeoutError("slow")
        return KEY_RECORD

    (verdict,) = check_dkim_signatures(
        _sign(BODY), dnsfunc=dnsfunc, retry_until=time.monotonic() + 60
    )
    assert verdict[0] == "pass" and state["calls"] == 2


def test_a_dns_timeout_error_through_authenticate_inbound_is_dmarc_temperror() -> None:
    def dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        raise dkim.DnsTimeoutError("slow")

    line, folder, _took = _authenticate(_sign(BODY), dkim_dnsfunc=dnsfunc)
    assert "dkim=temperror" in line and "dmarc=temperror" in line
    assert folder is SpecialFolder.JUNK


def test_a_dnsfunc_that_answers_none_is_still_a_failed_signature() -> None:
    (verdict,) = check_dkim_signatures(_sign(BODY), dnsfunc=lambda name, timeout=5: None)
    assert verdict[0] == "fail"


# --- InboundHandler._deliver, with a temporary database ----------------------------------------


def _stored(factory: sessionmaker[Session], address: str) -> tuple[SpecialFolder, bytes]:
    """The folder the one message of ``address`` is in, and its stored bytes."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        found = []
        for role in (SpecialFolder.INBOX, SpecialFolder.JUNK):
            folder = folder_by_role(session, mailbox.id, role)
            assert folder is not None
            for item in session.scalars(select(Item).where(Item.folder_id == folder.id)):
                found.append((role, item.mime_blob or b""))
        assert len(found) == 1, found
        return found[0]


def _auth_results(blob: bytes) -> str:
    match = re.search(rb"^Authentication-Results:.*(?:\r\n[ \t].*)*", blob, re.M)
    assert match is not None
    return re.sub(r"\r\n[ \t]+", " ", match.group(0).decode())


@pytest.fixture
def local_spf_and_dmarc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("none", ""))
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject" if name == "_dmarc.author.example" else None,
    )


def _deliver(factory: sessionmaker[Session], message: bytes, **config: Any) -> float:
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    handler = InboundHandler(
        factory,
        bus=None,
        config=Config(inbound_auth_enabled=True, authserv_id="mx.example.net", **config),
    )
    started = time.monotonic()
    handler._deliver(
        ["bob@example.com"],
        message,
        peer_ip="203.0.113.9",
        helo="mail.author.example",
        mail_from="alice@author.example",
    )
    return time.monotonic() - started


@pytest.mark.parametrize("mode", list(MODES))
def test_deliver_files_the_message_by_the_key_lookup_verdict(
    factory: sessionmaker[Session], server: FakeDns, local_spf_and_dmarc: None, mode: str
) -> None:
    rule, dkim_result, dmarc_result, folder = MODES[mode]
    server.rules = {KEY_NAME: rule}
    took = _deliver(factory, _sign(BODY))
    got_folder, blob = _stored(factory, "bob@example.com")
    line = _auth_results(blob)
    assert f"dkim={dkim_result} header.d=author.example" in line, line
    assert f"dmarc={dmarc_result} header.from=author.example" in line, line
    assert got_folder is folder
    assert took < AUTH_TOTAL_DEADLINE


# --- SPF on the same failures (what it does today; not changed) --------------------------------


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        (b"v=spf1 ip4:203.0.113.9 -all", "pass"),
        ("nxdomain", "none"),
        ("servfail", "temperror"),
        ("refused", "temperror"),
        ("drop", "temperror"),
    ],
)
def test_spf_with_the_same_name_server_failures(
    server: FakeDns, monkeypatch: pytest.MonkeyPatch, rule: Rule, expected: str
) -> None:
    server.rules = {"sender.test": rule}
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = ["127.0.0.1"]
    resolver.port = server.port
    resolver.timeout = TRY
    monkeypatch.setattr(dns.resolver, "default_resolver", resolver)
    started = time.monotonic()
    result, _domain, method = inbound_module.check_spf("203.0.113.9", "a@sender.test", "mx.test")
    assert result == expected, method
    assert time.monotonic() - started < 3 * LOOKUP + 2 * TRY


# --- ARC ---------------------------------------------------------------------------------------

ARC_MODES: dict[str, tuple[Rule, str, SpecialFolder]] = {
    "key": (KEY_RECORD, "pass", SpecialFolder.INBOX),  # the trusted sealer's valid chain
    "nxdomain": ("nxdomain", "fail", SpecialFolder.JUNK),
    "no-txt": ("empty", "fail", SpecialFolder.JUNK),
    "servfail": ("servfail", "temperror", SpecialFolder.JUNK),
    "refused": ("refused", "temperror", SpecialFolder.JUNK),
    "timeout": ("drop", "temperror", SpecialFolder.JUNK),
}


def _arc_message() -> bytes:
    """A message the From domain's own DMARC fails (no DKIM, SPF none), carried by a relay whose
    ARC set says it saw ``dmarc=pass``, sealed with the test key."""
    stamped = inbound_module.stamp_inbound(
        BODY,
        authserv_id="mx.relay.example",
        helo="mail.author.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=alice@author.example",
            "dkim=pass header.d=author.example",
            "dmarc=pass header.from=author.example",
        ],
    )
    arc_set = dkim.arc_sign(stamped, b"sel", RELAY, KEY_PEM, srv_id=b"mx.relay.example")
    return b"".join(arc_set) + stamped


@pytest.mark.parametrize("mode", list(ARC_MODES))
def test_arc_against_a_real_name_server(server: FakeDns, mode: str) -> None:
    rule, arc_result, folder = ARC_MODES[mode]
    server.rules = {RELAY_KEY_NAME: rule}
    started = time.monotonic()
    line, got_folder, took = _authenticate(
        _arc_message(), arc_trusted_sealers=frozenset({"relay.example"})
    )
    assert took < AUTH_TOTAL_DEADLINE and time.monotonic() - started < AUTH_TOTAL_DEADLINE
    assert f"arc={arc_result}" in line, line
    assert "dmarc=fail" in line, line  # the override changes the folder, not the DMARC result
    assert got_folder is folder
    if mode == "timeout":
        assert took >= LOOKUP  # the lookup took its budget, once: ARC is not retried


def test_arc_temperror_never_clears_junk_even_for_a_trusted_sealer(server: FakeDns) -> None:
    server.rules = {RELAY_KEY_NAME: "servfail"}
    verdict = check_arc(_arc_message())
    assert verdict == ("temperror", None, False, "arc=temperror")
    assert (
        inbound_module._arc_override_disposition(
            SpecialFolder.JUNK,
            cv_result=verdict[0],
            seal_domain="relay.example",
            original_dmarc_pass=True,
            trusted_sealers=frozenset({"relay.example"}),
        )
        is SpecialFolder.JUNK
    )


@pytest.mark.parametrize("mode", ["key", "servfail", "timeout"])
def test_deliver_with_an_arc_chain(
    factory: sessionmaker[Session], server: FakeDns, local_spf_and_dmarc: None, mode: str
) -> None:
    rule, arc_result, folder = ARC_MODES[mode]
    server.rules = {RELAY_KEY_NAME: rule}
    took = _deliver(factory, _arc_message(), arc_trusted_sealers=frozenset({"relay.example"}))
    got_folder, blob = _stored(factory, "bob@example.com")
    line = _auth_results(blob)
    assert f"arc={arc_result}" in line and "dmarc=fail" in line, line
    assert got_folder is folder
    assert took < AUTH_TOTAL_DEADLINE


@pytest.mark.parametrize(
    "error",
    [dkim.DnsTimeoutError("slow"), RuntimeError("boom")],
    ids=["dns-timeout-error", "other-error"],
)
def test_arc_with_an_injected_dnsfunc_that_raises(error: Exception) -> None:
    def dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        raise error

    assert check_arc(_arc_message(), dnsfunc=dnsfunc) == ("temperror", None, False, "arc=temperror")


def test_arc_with_an_injected_dnsfunc_that_has_no_key_is_a_fail() -> None:
    cv, seal_domain, _dmarc, method = check_arc(
        _arc_message(), dnsfunc=lambda name, timeout=5: None
    )
    assert (cv, seal_domain, method) == ("fail", "relay.example", "arc=fail header.d=relay.example")
