"""Trusted forwarders through ``InboundHandler._deliver``: a message that is in Junk for DMARC alone
goes to the Inbox of a recipient who lists the account it was forwarded from, and nowhere else.

DNS is answered locally (the pattern of ``test_inbound_auth.py`` and ``test_rspamd.py``)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fake_rspamd import FakeRspamd
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.forwarders import add_forwarder
from pyexchangeserver.store.service import folder_by_role

ENVELOPE = "forwarder+SRS=AbCdE=K1=microsoft.com=noreply@outlook.com"
PROVIDER_FIELD = (
    "authentication-results: mx.microsoft.com 1; spf=pass (sender IP is 192.0.2.77)"
    " smtp.mailfrom=microsoft.com; dkim=pass (signature was verified) header.d=microsoft.com;"
    "dmarc=pass action=none header.from=microsoft.com;compauth=pass reason=100\r\n"
)
PROVIDER_FAIL = PROVIDER_FIELD.replace("dmarc=pass", "dmarc=fail")


def _message(
    *, provider: str = PROVIDER_FIELD, sender: str = "Microsoft <noreply@microsoft.com>"
) -> bytes:
    return (
        "arc-authentication-results: i=1; mx.microsoft.com 1; spf=none; dmarc=none\r\n"
        f"{provider}From: {sender}\r\nTo: bob@example.com\r\nSubject: hello\r\n"
        "Message-ID: <one@microsoft.example>\r\n\r\nbody\r\n"
    ).encode()


@pytest.fixture
def users(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        for address in ("bob@example.com", "carol@example.com"):
            create_user(session, address, "pw")
    return factory


def _list(factory: sessionmaker[Session], address: str, forwarder: str) -> None:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        assert add_forwarder(session, user.id, forwarder, limit=20)


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """What the resolvers answer; a test changes the entries before it delivers."""
    state: dict[str, Any] = {"spf": "pass", "dmarc": "v=DMARC1; p=reject; aspf=r"}
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: (state["spf"], ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: state["dmarc"])
    yield state


def _handler(factory: sessionmaker[Session], **extra: Any) -> InboundHandler:
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.net", **extra)
    return InboundHandler(factory, bus=None, config=config)


def _deliver(
    handler: InboundHandler,
    content: bytes,
    *,
    rcpts: tuple[str, ...] = ("bob@example.com",),
    mail_from: str = ENVELOPE,
) -> list[tuple[int, int]]:
    return handler._deliver(
        list(rcpts), content, peer_ip="192.0.2.77", helo="mail.live.example", mail_from=mail_from
    )


def _count(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return len(session.scalars(select(Item).where(Item.folder_id == folder.id)).all())


def _wake_fid(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> tuple[int, int]:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return (mailbox.id, folder.fid)


def test_a_listed_forwarder_with_the_providers_pass_reaches_the_inbox(
    users: sessionmaker[Session], dns: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.inbound"):
        keys = _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 0
    assert keys == [_wake_fid(users, "bob@example.com", SpecialFolder.INBOX)]
    (line,) = [r.getMessage() for r in caplog.records if "trusted forwarder" in r.getMessage()]
    assert "envelope-domain=outlook.com" in line and "from-domain=microsoft.com" in line
    assert "forwarder" not in line.replace("trusted forwarder", "")  # no address in the log


def test_without_the_list_it_stays_in_junk(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    keys = _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1
    assert keys == [_wake_fid(users, "bob@example.com", SpecialFolder.JUNK)]


def test_another_users_entry_does_not_count(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "carol@example.com", "forwarder@outlook.com")
    _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_a_longer_local_part_does_not_match(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarde@outlook.com")
    _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_two_recipients_one_listed_split(users: sessionmaker[Session], dns: dict[str, Any]) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    keys = _deliver(_handler(users), _message(), rcpts=("bob@example.com", "carol@example.com"))
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1
    assert _count(users, "carol@example.com", SpecialFolder.JUNK) == 1
    assert _count(users, "carol@example.com", SpecialFolder.INBOX) == 0
    assert sorted(keys) == sorted(
        [
            _wake_fid(users, "bob@example.com", SpecialFolder.INBOX),
            _wake_fid(users, "carol@example.com", SpecialFolder.JUNK),
        ]
    )


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"spf": "softfail"}, id="spf-not-pass"),
        pytest.param({"spf": "fail"}, id="spf-fail"),
        pytest.param({"spf": "temperror"}, id="spf-temperror"),
    ],
)
def test_spf_must_pass(
    users: sessionmaker[Session], dns: dict[str, Any], change: dict[str, str]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    dns.update(change)
    _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_the_provider_failing_it_means_junk(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    _deliver(_handler(users), _message(provider=PROVIDER_FAIL))
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_a_forged_pass_beside_the_providers_fail_means_junk(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    _deliver(_handler(users), _message(provider=PROVIDER_FIELD + PROVIDER_FAIL))
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_no_provider_field_means_junk(users: sessionmaker[Session], dns: dict[str, Any]) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    _deliver(_handler(users), _message(provider=""))
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_an_envelope_domain_without_a_provider_means_junk(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@example.org")
    _deliver(_handler(users), _message(), mail_from="forwarder@example.org")
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_an_operator_configured_provider_works(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@example.org")
    field = PROVIDER_FIELD.replace("mx.microsoft.com", "mx.workspace.example")
    handler = _handler(users, forwarder_providers=(("example.org", "mx.workspace.example"),))
    _deliver(handler, _message(provider=field), mail_from="forwarder@example.org")
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1


def test_a_gmail_forward_of_a_subdomain_sender_reaches_the_inbox(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    """Gmail forwarding: envelope ``name+caf_=...@gmail.com``, and Gmail's field names the From's
    organizational domain in ``header.from`` (the shape seen from a university list)."""
    _list(users, "bob@example.com", "forwarder@gmail.com")
    gmail = (
        "Authentication-Results: mx.google.com; dkim=fail header.i=@example.org"
        " header.s=selector2; spf=pass (google.com: domain of x@lists.example.org designates"
        " 192.0.2.7 as permitted sender) smtp.mailfrom=x@lists.example.org;"
        " dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.org\r\n"
    )
    content = _message(provider=gmail, sender="<announce@lists.example.org>")
    _deliver(
        _handler(users),
        content,
        mail_from="forwarder+caf_=bob=example.com@gmail.com",
    )
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 0
    # the same message forwarded by a Gmail account bob does not list stays in Junk
    content = content.replace(b"<one@", b"<two@")
    _deliver(_handler(users), content, mail_from="stranger+caf_=bob=example.com@gmail.com")
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_several_from_domains_mean_junk(users: sessionmaker[Session], dns: dict[str, Any]) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    sender = "Microsoft <noreply@microsoft.com>, other@other.example"
    _deliver(_handler(users), _message(sender=sender))
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_a_structural_from_fault_means_junk(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    content = _message() + b""
    content = content.replace(b"From:", b"From: noreply@microsoft.com\r\nFrom:", 1)
    _deliver(_handler(users), content)
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_a_dmarc_temperror_means_junk(
    users: sessionmaker[Session], dns: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")

    def broken(name: str) -> str:
        raise ValueError("no answer")

    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", broken)
    _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1


def test_mail_that_passes_dmarc_is_unaffected(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    dns["dmarc"] = "v=DMARC1; p=none"
    _list(users, "bob@example.com", "forwarder@outlook.com")
    keys = _deliver(_handler(users), _message())
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1
    assert keys == [_wake_fid(users, "bob@example.com", SpecialFolder.INBOX)]


def test_the_authentication_off_path_is_unchanged(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    handler = InboundHandler(users, bus=None, config=Config(authserv_id="mx.example.net"))
    _deliver(handler, _message())
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1


# ---- rspamd's Junk still wins ----------------------------------------------------------------


async def test_rspamd_junk_beats_a_trusted_forwarder(
    users: sessionmaker[Session], dns: dict[str, Any]
) -> None:
    _list(users, "bob@example.com", "forwarder@outlook.com")
    async with FakeRspamd() as fake:
        config = Config(
            inbound_auth_enabled=True,
            authserv_id="mx.example.net",
            rspamd_url=fake.url,
            rspamd_controller_url=fake.url,
            rspamd_timeout=2.0,
        )
        handler = InboundHandler(users, config=config)
        for action, score in (("no action", 0.5), ("add header", 8.0)):
            fake.default = (action, score)
            session = SmtpSession(asyncio.get_running_loop())
            session.peer = ("192.0.2.77", 4242)  # ty: ignore[invalid-assignment]
            session.host_name = "mail.live.example"
            envelope = Envelope()
            envelope.mail_from = ENVELOPE
            envelope.rcpt_tos = ["bob@example.com"]
            envelope.content = _message().replace(b"Subject: hello", f"Subject: {action}".encode())
            assert (await handler.handle_DATA(None, session, envelope)).startswith("250")
    assert _count(users, "bob@example.com", SpecialFolder.INBOX) == 1  # "no action": rescued
    assert _count(users, "bob@example.com", SpecialFolder.JUNK) == 1  # "add header": Junk
