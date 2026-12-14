"""A DMARC policy lookup that cannot be answered is ``temperror``, not "no policy".

The simulation: the server's own lookup code (``_default_dmarc_resolver``, ``dns.resolver``, a real
UDP socket) asks a small authoritative name server in this process (``tests/support/fake_dns.py``)
that answers, per ``_dmarc.`` name, a record, NXDOMAIN, no TXT, SERVFAIL, REFUSED or nothing (a
timeout). Messages that fail SPF and DKIM alignment go through ``authenticate_inbound`` and
``InboundHandler._deliver`` (a temporary database): the stamped ``dmarc=`` result and the folder
are checked. SERVFAIL and REFUSED must give what a timeout gives, in every case: one From domain,
the organizational-domain walk, several From domains.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator

import dns.resolver
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fake_dns import FakeDns, Rule
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler, authenticate_inbound
from pyexchangeserver.store import Item, Mailbox, SpecialFolder, create_user, session_scope
from pyexchangeserver.store.service import folder_by_role

LOOKUP = 0.8
TRY = 0.2
REJECT = b"v=DMARC1; p=reject"
INBOX, JUNK = SpecialFolder.INBOX, SpecialFolder.JUNK


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDns]:
    with FakeDns() as fake:

        def resolver() -> dns.resolver.Resolver:
            made = dns.resolver.Resolver(configure=False)
            made.nameservers = ["127.0.0.1"]
            made.port = fake.port
            made.timeout = TRY
            return made

        monkeypatch.setattr(inbound_module, "_new_dmarc_resolver", resolver)
        monkeypatch.setattr(inbound_module, "DNS_LOOKUP_TIMEOUT", LOOKUP)
        monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("none", ""))
        yield fake


def _message(*domains: str) -> bytes:
    froms = ", ".join(f"x@{d}" for d in domains)
    return (
        f"From: {froms}\r\nTo: bob@example.com\r\nSubject: hi\r\n"
        f"Message-ID: <one@{domains[0]}>\r\n\r\nbody\r\n"
    ).encode()


def _authenticate(message: bytes) -> tuple[str, SpecialFolder]:
    stamped, folder = authenticate_inbound(
        message,
        peer_ip="203.0.113.9",
        helo="mx.relay.example",
        mail_from="bounces@relay.example",
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("fail", "not authorized"),
    )
    assert isinstance(stamped, bytes)
    head = stamped.split(b"\r\n\r\n", 1)[0].decode()
    line = next(ln for ln in head.split("\r\n") if ln.startswith("Authentication-Results:"))
    return line, folder


def _dmarc(line: str) -> str:
    match = re.search(r"dmarc=(\w+)", line)
    assert match is not None, line
    return match.group(1)


# (answer at the From domain, answer at the organizational domain) -> (dmarc, folder).
# One From domain, sub.example.com, whose organizational domain is example.com.
SUB = "sub.example.com"
SINGLE: dict[str, tuple[dict[str, Rule], str, SpecialFolder]] = {
    "own record": ({"_dmarc.sub.example.com": REJECT}, "fail", JUNK),
    "own nxdomain, org record": ({"_dmarc.example.com": REJECT}, "fail", JUNK),
    "nothing anywhere (nxdomain)": ({}, "none", INBOX),
    "own no-txt, org no-txt": (
        {"_dmarc.sub.example.com": "empty", "_dmarc.example.com": "empty"},
        "none",
        INBOX,
    ),
    "own servfail": ({"_dmarc.sub.example.com": "servfail"}, "temperror", INBOX),
    "own refused": ({"_dmarc.sub.example.com": "refused"}, "temperror", INBOX),
    "own timeout": ({"_dmarc.sub.example.com": "drop"}, "temperror", INBOX),
    "own servfail, org record": (
        {"_dmarc.sub.example.com": "servfail", "_dmarc.example.com": REJECT},
        "temperror",
        INBOX,
    ),
    "own nxdomain, org servfail": ({"_dmarc.example.com": "servfail"}, "none", INBOX),
    "own nxdomain, org refused": ({"_dmarc.example.com": "refused"}, "none", INBOX),
    "own nxdomain, org timeout": ({"_dmarc.example.com": "drop"}, "none", INBOX),
}


@pytest.mark.parametrize("mode", list(SINGLE))
def test_authenticate_inbound_one_from_domain(server: FakeDns, mode: str) -> None:
    rules, result, folder = SINGLE[mode]
    server.rules = dict(rules)
    started = time.monotonic()
    line, got = _authenticate(_message(SUB))
    assert f"dmarc={result} header.from={SUB}" in line, line
    assert got is folder
    assert time.monotonic() - started < 3 * LOOKUP + 2


@pytest.mark.parametrize("answer", ["servfail", "refused"])
def test_servfail_and_refused_give_the_verdict_and_folder_of_a_timeout(
    server: FakeDns, answer: str
) -> None:
    for name in ("example.com", SUB):
        server.rules = {f"_dmarc.{name}": "drop"}
        timeout = _authenticate(_message(name))
        server.rules = {f"_dmarc.{name}": answer}
        assert _authenticate(_message(name)) == timeout
        assert timeout[1] is INBOX and _dmarc(timeout[0]) == "temperror"


# several From domains: ANY unreadable policy is temperror and Junk (a timeout always was)
MULTI: dict[str, tuple[dict[str, Rule], str, SpecialFolder]] = {
    "records": ({"_dmarc.a.example.com": REJECT, "_dmarc.b.example.org": REJECT}, "fail", JUNK),
    "no policy": ({}, "fail", INBOX),
    "first servfail": ({"_dmarc.a.example.com": "servfail"}, "temperror", JUNK),
    "second servfail": ({"_dmarc.b.example.org": "servfail"}, "temperror", JUNK),
    "second refused": ({"_dmarc.b.example.org": "refused"}, "temperror", JUNK),
    "second timeout": ({"_dmarc.b.example.org": "drop"}, "temperror", JUNK),
}


@pytest.mark.parametrize("mode", list(MULTI))
def test_authenticate_inbound_several_from_domains(server: FakeDns, mode: str) -> None:
    rules, result, folder = MULTI[mode]
    server.rules = dict(rules)
    line, got = _authenticate(_message("a.example.com", "b.example.org"))
    assert f"dmarc={result} header.from=a.example.com" in line, line
    assert got is folder


# --- InboundHandler._deliver, with a temporary database -------------------------------------


def _stored(factory: sessionmaker[Session]) -> tuple[SpecialFolder, bytes]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        found = []
        for role in (INBOX, JUNK):
            folder = folder_by_role(session, mailbox.id, role)
            assert folder is not None
            for item in session.scalars(select(Item).where(Item.folder_id == folder.id)):
                found.append((role, item.mime_blob or b""))
        assert len(found) == 1, found
        return found[0]


@pytest.mark.parametrize("mode", list(SINGLE))
def test_deliver_one_from_domain(
    factory: sessionmaker[Session], server: FakeDns, mode: str
) -> None:
    rules, result, folder = SINGLE[mode]
    server.rules = dict(rules)
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    handler = InboundHandler(
        factory,
        bus=None,
        config=Config(inbound_auth_enabled=True, authserv_id="mx.example.net"),
    )
    handler._deliver(
        ["bob@example.com"],
        _message(SUB),
        peer_ip="203.0.113.9",
        helo="mail.relay.example",
        mail_from="alice@relay.example",
    )
    got, blob = _stored(factory)
    match = re.search(rb"^Authentication-Results:.*(?:\r\n[ \t].*)*", blob, re.M)
    assert match is not None
    line = re.sub(r"\r\n[ \t]+", " ", match.group(0).decode())
    assert f"dmarc={result} header.from={SUB}" in line, line
    assert got is folder


def test_the_default_lookup_answers_a_record_none_for_no_record_and_raises_otherwise(
    server: FakeDns,
) -> None:
    server.rules = {
        "_dmarc.a.example": REJECT,
        "_dmarc.empty.example": "empty",
        "_dmarc.sf.example": "servfail",
        "_dmarc.rf.example": "refused",
        "_dmarc.to.example": "drop",
    }
    lookup = inbound_module._default_dmarc_resolver
    assert lookup("_dmarc.a.example") == REJECT.decode()
    assert lookup("_dmarc.gone.example") is None
    assert lookup("_dmarc.empty.example") is None
    for name in ("sf", "rf", "to"):
        with pytest.raises((dns.resolver.NoNameservers, dns.resolver.LifetimeTimeout)):
            lookup(f"_dmarc.{name}.example")
