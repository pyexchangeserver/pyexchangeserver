"""A HELO / EHLO that claims to be this server is refused; nothing else is.

RFC 5321 4.1.4: a server MUST NOT refuse a message because the HELO does not match the client's
address. The tests therefore pin both halves: the forgery is a hard ``550 5.7.1`` at MAIL FROM, and
every other oddity (no PTR, dynamic PTR, non-FQDN HELO, HELO that disagrees with the PTR, ``.local``
names, bare addresses of other people) is accepted by us -- rspamd's hfilter scores them.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiosmtplib
import pytest
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from fake_rspamd import FakeRspamd
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import helo as helo_module
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.helo import (
    FORGED_HELO_REPLY,
    HeloGuard,
    local_address,
    normalize_helo,
)
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import UserAddress, create_user, session_scope

FOREIGN = "93.184.216.34"
OUR_IP = "203.0.113.25"
OUR_V6 = "2001:db8:c012:1::1"


@pytest.fixture
def users(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        bob = create_user(session, "bob@example.org", "pw")
        session.add(UserAddress(user_id=bob.id, address="a@example.net"))
        create_user(session, "carol@example.com", "pw")
    return factory


@pytest.fixture(autouse=True)
def no_real_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unresolved(_ip: str, **_kw: Any) -> str | None:
        return None

    monkeypatch.setattr(helo_module, "forward_confirmed_rdns", unresolved)


def _config(**overrides: Any) -> Config:
    settings: dict[str, Any] = {
        "helo_name": "mail.example.org",
        "authserv_id": "mail.example.org",
        "srs_domain": "example.org",
        "dkim_domain": "example.org",
    }
    settings.update(overrides)
    return Config(**settings)


def _guard(users: sessionmaker[Session], **overrides: Any) -> HeloGuard:
    return HeloGuard(users, _config(**overrides))


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "name", "address"),
    [
        ("Mail.Example.ORG", "mail.example.org", None),
        ("mail.example.org.", "mail.example.org", None),
        ("  example.org  ", "example.org", None),
        ("[203.0.113.25]", None, "203.0.113.25"),
        ("[IPv6:2001:db8:c012:1::1]", None, "2001:db8:c012:1::1"),
        ("[ipv6:2001:DB8:C012:1::1]", None, "2001:db8:c012:1::1"),
        ("[not an address]", None, None),
        ("", None, None),
        (None, None, None),
    ],
)
def test_normalize_helo(raw: str | None, name: str | None, address: str | None) -> None:
    got_name, got_address = normalize_helo(raw)
    assert got_name == name
    assert (str(got_address) if got_address is not None else None) == address


# --------------------------------------------------------------------------- #
# What counts as a claim to be us
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("helo", "claim"),
    [
        ("mail.example.org", "host name"),
        ("MAIL.EXAMPLE.ORG.", "host name"),
        ("example.org", "host name"),  # also the SRS / DKIM domain
        ("example.net", "mail domain"),  # a domain only an alias of a local user has
        ("example.com", "mail domain"),
        ("[203.0.113.25]", "address"),
        ("[IPv6:2001:db8:c012:1::1]", "address"),
    ],
)
async def test_a_foreign_client_claiming_to_be_us_is_a_forgery(
    users: sessionmaker[Session], helo: str, claim: str
) -> None:
    guard = _guard(users, helo_own_names=frozenset({"2001:db8:c012:1::1"}))
    assert await guard.forged(helo, FOREIGN, OUR_IP) == claim


@pytest.mark.parametrize(
    "helo",
    [
        "localhost",  # honest-but-wrong names are rspamd's to score, not ours to refuse
        "localhost.localdomain",
        "mailserver",
        "COMPUTER",
        "relay.sender.example",
        "mail.sender.example",
        "smtp.example.org",  # a sibling of our name, not our name
        "evil-example.org",
        "example.org.evil.example",
        "mail.example.org.evil.example",
        "host.lan",
        "something.local",
        "1-2-3-4.dynamic.isp.example",
        "[198.51.100.7]",  # somebody else's address literal
        "[192.168.5.14]",
        "[14.5.168.192]",  # the Canon printer's reversed literal
        "[IPv6:2001:db8::1]",
        "",
        "not a host at all !!",
        "x" * 300,
    ],
)
async def test_everything_else_is_accepted_by_us(users: sessionmaker[Session], helo: str) -> None:
    assert await _guard(users).forged(helo, FOREIGN, OUR_IP) is None


async def test_mail_domains_come_from_the_users_and_their_aliases(
    users: sessionmaker[Session],
) -> None:
    now = [100.0]
    guard = HeloGuard(users, _config(helo_name=None, authserv_id=None), clock=lambda: now[0])
    guard._clock = lambda: now[0]
    assert await guard.forged("later.example", FOREIGN, OUR_IP) is None
    with session_scope(users) as session:
        create_user(session, "dave@later.example", "pw")
    assert await guard.forged("later.example", FOREIGN, OUR_IP) is None  # cached for a minute
    now[0] += 61
    assert await guard.forged("later.example", FOREIGN, OUR_IP) == "mail domain"


# --------------------------------------------------------------------------- #
# Who is "foreign"
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "peer",
    ["127.0.0.1", "::1", "10.0.0.7", "192.168.5.14", "fe80::1", "203.0.113.9", "not an ip", None],
)
async def test_a_non_global_client_is_never_foreign(
    users: sessionmaker[Session], peer: str | None
) -> None:
    assert await _guard(users).forged("mail.example.org", peer, OUR_IP) is None


async def test_this_server_talking_to_itself_is_not_a_forgery(users: sessionmaker[Session]) -> None:
    guard = _guard(users, outbound_source_ip="198.51.100.99")
    # the monitor reaches mail.<domain> over the public address: peer == the address connected to
    assert await guard.forged("mail.example.org", OUR_IP, OUR_IP) is None
    assert await guard.forged("mail.example.org", OUR_V6, OUR_V6) is None
    assert await guard.forged("mail.example.org", "::ffff:" + OUR_IP, OUR_IP) is None
    # the outbound source address is ours too (mail to one of our own domains)
    assert await guard.forged("mail.example.org", "198.51.100.99", OUR_IP) is None
    assert await guard.forged("mail.example.org", FOREIGN, OUR_IP) == "host name"


async def test_a_client_whose_reverse_name_says_it_is_that_host_is_not_a_forgery(
    users: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def confirmed(ip: str, **_kw: Any) -> str | None:
        return {"8.8.8.8": "mail.example.org", "8.8.4.4": "mx2.example.org"}.get(ip)

    monkeypatch.setattr(helo_module, "forward_confirmed_rdns", confirmed)
    guard = _guard(users)
    # a second address of ours with a forward-confirmed PTR of the claimed name
    assert await guard.forged("mail.example.org", "8.8.8.8", OUR_IP) is None
    # a host under the claimed domain
    assert await guard.forged("example.org", "8.8.4.4", OUR_IP) is None
    # but not a different name, nor an address with no confirmed name at all
    assert await guard.forged("mail.example.org", "8.8.4.4", OUR_IP) == "host name"
    assert await guard.forged("mail.example.org", FOREIGN, OUR_IP) == "host name"


# --------------------------------------------------------------------------- #
# The handler
# --------------------------------------------------------------------------- #


def _session(
    peer: tuple[str, int] = (FOREIGN, 4242), helo: str | None = "mail.sender.example"
) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = peer  # ty: ignore[invalid-assignment]
    session.host_name = helo
    return session


async def _mail(
    handler: InboundHandler, session: SmtpSession, address: str = "x@remote.example"
) -> str:
    return await handler.handle_MAIL(None, session, Envelope(), address, [])


async def test_mail_from_is_refused_550_for_a_forged_helo_and_nothing_is_echoed(
    users: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    handler = InboundHandler(users, config=_config())
    with caplog.at_level(logging.INFO):
        reply = await _mail(handler, _session(helo="mail.example.org"))
    assert reply == FORGED_HELO_REPLY and reply.startswith("550 5.7.1 ")
    assert "mail.example.org" not in reply  # whatever the client typed is never reflected
    lines = [r.getMessage() for r in caplog.records if "HELO forgery refused" in r.getMessage()]
    assert len(lines) == 1 and "host name" in lines[0]


@pytest.mark.parametrize("helo", ["mail.sender.example", "localhost", "[198.51.100.7]", "COMPUTER"])
async def test_mail_from_with_any_other_helo_is_accepted(
    users: sessionmaker[Session], helo: str
) -> None:
    handler = InboundHandler(users, config=_config())
    assert await _mail(handler, _session(helo=helo)) == "250 OK"


async def test_an_authenticated_session_may_call_itself_anything(
    users: sessionmaker[Session],
) -> None:
    """The EHLO comes before AUTH: a device that identifies itself with our domain (a printer
    configured with it) is judged by its credentials, not by its greeting."""
    handler = InboundHandler(users, config=_config())
    session = _session(helo="example.org")
    session.auth_data = "bob@example.org"
    assert await _mail(handler, session, "bob@example.org") == "250 OK"


async def test_the_kill_switch_and_a_missing_config_never_refuse(
    users: sessionmaker[Session],
) -> None:
    forged = _session(helo="mail.example.org")
    assert (
        await _mail(InboundHandler(users, config=_config(helo_forgery_reject=False)), forged)
        == "250 OK"
    )
    assert await _mail(InboundHandler(users), forged) == "250 OK"


async def test_a_local_or_private_client_with_our_name_is_accepted(
    users: sessionmaker[Session],
) -> None:
    handler = InboundHandler(users, config=_config())
    for peer in ("127.0.0.1", "192.168.5.14", "::1"):
        assert await _mail(handler, _session((peer, 1), "mail.example.org")) == "250 OK"


def test_config_default_and_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_HELO_FORGERY_REJECT", raising=False)
    monkeypatch.delenv("PYEXCHANGE_HELO_OWN_NAMES", raising=False)
    config = Config.from_env()
    assert config.helo_forgery_reject is True and config.helo_own_names == frozenset()
    monkeypatch.setenv("PYEXCHANGE_HELO_FORGERY_REJECT", "0")
    monkeypatch.setenv("PYEXCHANGE_HELO_OWN_NAMES", " Smtp.Example.org. , 2001:db8:f9::1 ,, ")
    config = Config.from_env()
    assert config.helo_forgery_reject is False
    assert config.helo_own_names == frozenset({"smtp.example.org", "2001:db8:f9::1"})
    monkeypatch.setenv("PYEXCHANGE_HELO_FORGERY_REJECT", "maybe")
    assert "HELO_FORGERY_REJECT" in Config.from_env().hardening_invalid


async def test_own_names_extend_the_identities(users: sessionmaker[Session]) -> None:
    guard = _guard(users, helo_own_names=frozenset({"smtp.example.org", "2606:4700::5"}))
    assert await guard.forged("smtp.example.org", FOREIGN, OUR_IP) == "host name"
    assert await guard.forged("[IPv6:2606:4700::5]", FOREIGN, OUR_IP) == "address"
    # an own-names address is also an address that is not foreign: that host IS this server
    assert await guard.forged("smtp.example.org", "2606:4700::5", OUR_IP) is None


def test_local_address_reads_the_transport_and_never_raises() -> None:
    class Transport:
        def get_extra_info(self, name: str) -> object:
            return (OUR_IP, 25) if name == "sockname" else None

    class Server:
        transport = Transport()

    assert local_address(Server()) == OUR_IP
    assert local_address(object()) is None
    assert local_address(None) is None

    class Broken:
        class transport:  # noqa: N801
            @staticmethod
            def get_extra_info(_name: str) -> object:
                raise RuntimeError("closed")

    assert local_address(Broken()) is None


# --------------------------------------------------------------------------- #
# On the wire (loopback widened to "foreign" for the test)
# --------------------------------------------------------------------------- #


async def test_over_smtp_a_forged_ehlo_gets_550_at_mail_from_and_an_honest_one_delivers(
    users: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helo_module, "foreign", lambda peer: True)
    # loopback stands in for a foreign client; the server's own address is another one
    monkeypatch.setattr(inbound_module, "local_address", lambda server: OUR_IP)
    async with FakeRspamd() as fake:
        handler = InboundHandler(
            users, config=_config(rspamd_url=fake.url, rspamd_controller_url=fake.url)
        )
        server = await asyncio.get_running_loop().create_server(
            lambda: SMTP(handler), host="127.0.0.1", port=0
        )
        port = server.sockets[0].getsockname()[1]
        try:
            forged = aiosmtplib.SMTP(
                hostname="127.0.0.1", port=port, local_hostname="mail.example.org", start_tls=False
            )
            async with forged:
                with pytest.raises(aiosmtplib.SMTPSenderRefused) as refused:
                    await forged.mail("spoof@remote.example")
                assert refused.value.code == 550 and "5.7.1" in refused.value.message
                with pytest.raises(aiosmtplib.SMTPRecipientRefused) as bad_sequence:
                    await forged.rcpt("bob@example.org")
                assert bad_sequence.value.code == 503  # no transaction was ever opened
            assert fake.requests == []  # and rspamd was never asked
            honest = aiosmtplib.SMTP(
                hostname="127.0.0.1", port=port, local_hostname="mx.sender.example", start_tls=False
            )
            async with honest:
                await honest.mail("friend@sender.example")
                await honest.rcpt("bob@example.org")
                reply = await honest.data(
                    b"From: friend@sender.example\r\nSubject: hi\r\n\r\nhello\r\n"
                )
                assert reply.code == 250
        finally:
            server.close()
            await server.wait_closed()


async def test_a_client_the_owner_listed_as_trusted_is_not_judged(
    users: sessionmaker[Session],
) -> None:
    """``PYEXCHANGE_SMTP_LIMIT_EXEMPT`` names the owner's own hosts; one of them that greets with
    the domain name (a cron mailer on another box) must not be refused."""
    guard = _guard(users, smtp_limit_exempt=("93.184.216.0/24", "2606:2800::/32"))
    assert await guard.forged("example.org", FOREIGN, OUR_IP) is None
    assert await guard.forged("mail.example.org", "2606:2800:220:1::1", OUR_IP) is None
    assert await guard.forged("example.org", "8.8.8.8", OUR_IP) == "host name"
