"""The null reverse-path (``MAIL FROM:<>``) has ONE spelling inside the server.

aiosmtpd hands ``MAIL FROM:<>`` to the handler as the literal text ``<>``. :func:`check_spf` reads
an EMPTY sender as "no MAIL FROM: check the HELO identity" ([RFC 7208] section 2.4,
``postmaster@<helo>``) but read ``<>`` as an address whose domain is ``<>``: a bounce was never
checked against the host that sent it, and its DMARC alignment used a domain that is no domain. The
handler now normalises the null sender to ``""`` where it first reads it for a delivery.

Every test drives the real ``InboundHandler`` (``handle_DATA`` with the literal ``<>`` as aiosmtpd
sends it); SPF/DKIM/DMARC DNS is faked exactly as ``test_inbound_auth.py`` does.
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler, normalize_reverse_path
from pyexchangeserver.store import (
    Folder,
    InboxRule,
    Item,
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)

BOB = "bob@example.com"
HELO = "mx.bounce.example"
#: The literal aiosmtpd passes for MAIL FROM:<>.
NULL = "<>"


class Spf:
    """A fake SPF resolver: ``pass`` for the one host it authorises, else ``fail``, and it records
    the (client IP, sender, HELO) it was asked about -- what pyspf would have been asked."""

    def __init__(self, authorised: str = HELO) -> None:
        self.authorised = authorised
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, i: str, s: str, h: str) -> tuple[str, str]:
        self.calls.append((i, s, h))
        # RFC 7208 section 2.4: with no sender the identity checked is postmaster@<helo>
        identity_domain = (s or f"postmaster@{h}").rsplit("@", 1)[-1]
        if identity_domain == self.authorised:
            return ("pass", "authorised")
        return ("fail", "not authorised")


@pytest.fixture
def auth(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> tuple[InboundHandler, Spf]:
    spf = Spf()
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", spf)
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
    )
    with session_scope(factory) as session:
        create_user(session, BOB, "pw", display_name="Bob Example")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    return InboundHandler(factory, bus=None, config=config), spf


def _bounce(from_addr: str = "MAILER-DAEMON@bounce.example") -> bytes:
    return (
        f"From: {from_addr}\r\nTo: {BOB}\r\nSubject: Undelivered Mail Returned to Sender\r\n"
        f"Message-ID: <{uuid4().hex}@bounce.example>\r\n\r\nyour message bounced\r\n"
    ).encode()


async def _send(
    handler: InboundHandler, content: bytes, *, mail_from: str, helo: str = HELO
) -> str:
    smtp_session = SmtpSession(asyncio.get_running_loop())
    smtp_session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
    smtp_session.host_name = helo
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.content = content
    assert await handler.handle_RCPT(None, smtp_session, envelope, BOB, []) == "250 OK"
    return str(await handler.handle_DATA(None, smtp_session, envelope))


def _stored(factory: sessionmaker[Session]) -> list[tuple[str, bytes]]:
    """``(folder role, MIME)`` of everything delivered to Bob."""
    with session_scope(factory) as session:
        user = user_by_address(session, BOB)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        rows = session.execute(
            select(Folder.special_role, Item)
            .join(Item, Item.folder_id == Folder.id)
            .where(Item.mailbox_id == mailbox.id)
            .order_by(Item.id)
        ).all()
        return [(str(role), item.mime_blob or b"") for role, item in rows]


def _authentication_results(blob: bytes) -> str:
    head = blob.split(b"\r\n\r\n", 1)[0].decode()
    unfolded = head.replace("\r\n ", " ")
    return next(ln for ln in unfolded.split("\r\n") if ln.startswith("Authentication-Results:"))


def test_the_null_sender_has_one_spelling() -> None:
    assert normalize_reverse_path("<>") == ""
    assert normalize_reverse_path("") == ""
    assert normalize_reverse_path(" <> ") == ""
    assert normalize_reverse_path(None) is None
    assert normalize_reverse_path("alice@sender.example") == "alice@sender.example"
    assert normalize_reverse_path(normalize_reverse_path("<>")) == ""  # idempotent


# --------------------------------------------------------------------------- #
# SPF on a bounce is evaluated against the HELO identity
# --------------------------------------------------------------------------- #


async def test_a_bounce_is_spf_checked_against_the_helo_domain_pass(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    await _send(handler, _bounce(), mail_from=NULL, helo=HELO)
    assert spf.calls == [("203.0.113.9", "", HELO)]  # no sender: pyspf checks postmaster@HELO
    ((_role, blob),) = _stored(factory)
    results = _authentication_results(blob)
    assert f"spf=pass smtp.helo={HELO}" in results
    assert "smtp.mailfrom" not in results and "<>" not in results


async def test_a_bounce_is_spf_checked_against_the_helo_domain_fail(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    await _send(handler, _bounce(), mail_from=NULL, helo="mx.elsewhere.example")
    assert spf.calls == [("203.0.113.9", "", "mx.elsewhere.example")]
    ((_role, blob),) = _stored(factory)
    assert "spf=fail smtp.helo=mx.elsewhere.example" in _authentication_results(blob)


async def test_the_empty_spelling_checks_the_same(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    await _send(handler, _bounce(), mail_from="", helo=HELO)
    assert spf.calls == [("203.0.113.9", "", HELO)]


# --------------------------------------------------------------------------- #
# DMARC on a bounce uses that result
# --------------------------------------------------------------------------- #


async def test_a_bounce_from_an_aligned_authorised_host_passes_dmarc(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    """From: MAILER-DAEMON@bounce.example from a HELO host of bounce.example that SPF authorises:
    the HELO identity is the SPF identifier of a bounce (RFC 7489 section 3.1.2) and aligns. Before,
    the identifier was ``<>`` -- never aligned -- so the bounce failed DMARC (p=reject) and went to
    Junk."""
    handler, _spf = auth
    await _send(handler, _bounce("MAILER-DAEMON@bounce.example"), mail_from=NULL, helo=HELO)
    ((role, blob),) = _stored(factory)
    assert "dmarc=pass" in _authentication_results(blob)
    assert role == SpecialFolder.INBOX.value


async def test_a_bounce_whose_helo_spf_fails_fails_dmarc(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, _spf = auth
    await _send(
        handler,
        _bounce("MAILER-DAEMON@bounce.example"),
        mail_from=NULL,
        helo="mx.elsewhere.example",
    )
    ((role, blob),) = _stored(factory)
    assert "dmarc=fail" in _authentication_results(blob)
    assert role == SpecialFolder.JUNK.value


async def test_a_bounce_whose_helo_does_not_align_with_the_from_fails_dmarc(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    """SPF passes for the HELO host, but the bounce claims to be From another domain."""
    handler, _spf = auth
    await _send(handler, _bounce("postmaster@other.example"), mail_from=NULL, helo=HELO)
    ((role, blob),) = _stored(factory)
    assert "spf=pass" in _authentication_results(blob)
    assert "dmarc=fail" in _authentication_results(blob)
    assert role == SpecialFolder.JUNK.value


# --------------------------------------------------------------------------- #
# A normal sender is unchanged
# --------------------------------------------------------------------------- #


async def test_a_normal_sender_is_checked_as_it_always_was(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    spf.authorised = "sender.example"
    content = (
        f"From: alice@sender.example\r\nTo: {BOB}\r\nSubject: Hi\r\n"
        f"Message-ID: <{uuid4().hex}@sender.example>\r\n\r\nhello\r\n"
    ).encode()
    await _send(handler, content, mail_from="alice@sender.example", helo="mail.sender.example")
    assert spf.calls == [("203.0.113.9", "alice@sender.example", "mail.sender.example")]
    ((role, blob),) = _stored(factory)
    results = _authentication_results(blob)
    assert "spf=pass smtp.mailfrom=alice@sender.example" in results
    assert "dmarc=pass" in results
    assert role == SpecialFolder.INBOX.value
    assert blob.startswith(b"Return-Path: <alice@sender.example>\r\n")


# --------------------------------------------------------------------------- #
# Return-Path and the loop guards still see a null sender
# --------------------------------------------------------------------------- #


async def test_the_return_path_of_a_bounce_is_still_null(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, _spf = auth
    await _send(handler, _bounce(), mail_from=NULL)
    await _send(handler, _bounce(), mail_from="")
    assert all(blob.startswith(b"Return-Path: <>\r\n") for _role, blob in _stored(factory))


async def test_the_oof_guard_fires_for_a_bounce(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    with session_scope(factory) as session:
        owner = user_by_address(session, BOB)
        assert owner is not None
        session.add(
            OofSettings(
                user_id=owner.id,
                state=OofState.ENABLED,
                internal_reply="Away.",
                external_reply="Away.",
                internal_enabled=True,
                internal_body_type="TEXT",
                external_body_type="TEXT",
                external_audience="all",
                activation_id=1,
            )
        )
    # a non-system sender, so only the null reverse-path can mark this automatic
    await _send(handler, _bounce("mail-system@bounce.example"), mail_from=NULL)
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []
    # and a real sender is still answered (SPF now authorises its domain, so it reaches the Inbox)
    spf.authorised = "bounce.example"
    content = (
        f"From: carol@bounce.example\r\nTo: {BOB}\r\nSubject: Hi\r\n"
        f"Message-ID: <{uuid4().hex}@bounce.example>\r\n\r\nhello\r\n"
    ).encode()
    await _send(handler, content, mail_from="carol@bounce.example")
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


async def test_the_forward_guard_fires_for_a_bounce(
    factory: sessionmaker[Session], auth: tuple[InboundHandler, Spf]
) -> None:
    handler, spf = auth
    with session_scope(factory) as session:
        user = user_by_address(session, BOB)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id=uuid4().hex,
                display_name="forward everything",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": ["dave@forward.example"]}]),
            )
        )
    await _send(handler, _bounce("mail-system@bounce.example"), mail_from=NULL)
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []
    spf.authorised = "bounce.example"
    content = (
        f"From: carol@bounce.example\r\nTo: {BOB}\r\nSubject: Hi\r\n"
        f"Message-ID: <{uuid4().hex}@bounce.example>\r\n\r\nhello\r\n"
    ).encode()
    await _send(handler, content, mail_from="carol@bounce.example")
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


async def test_the_nested_mail_check_still_sees_a_null_sender(
    factory: sessionmaker[Session],
) -> None:
    """The normalisation is NOT done in handle_MAIL: aiosmtpd refuses a second MAIL command by
    testing ``envelope.mail_from`` for truthiness, which an empty string would defeat."""
    handler = InboundHandler(factory)
    smtp_session = SmtpSession(asyncio.get_running_loop())
    envelope = Envelope()
    assert await handler.handle_MAIL(None, smtp_session, envelope, NULL, []) == "250 OK"
    assert envelope.mail_from == NULL and envelope.mail_from  # still truthy
