"""SRS reverse path: the RCPT-time decode/reject gate and the
DATA-time relay-enqueue hook on ``InboundHandler``.

``srs_forward`` itself is exercised in test_srs.py as a pure codec; here it
is only used to mint a realistic ``SRS0=...`` recipient the way an external
forwarder's bounce would arrive. The forward direction has no live caller
yet (redirect rules come later) — this file covers only the reverse path,
which is wired into ``InboundHandler`` now.

Mirrors the ``InboundHandler``-driving idiom in test_inbound_auth.py's
"Config gate + wire-up" section (real handle_RCPT/handle_DATA calls against
a real per-test DB, via the shared ``factory`` fixture from conftest.py).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.smtp import srs
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.store import OutboundMessage, OutboundState, session_scope

SECRET = "srs-inbound-test-secret"
OUR_DOMAIN = "example.org"


def _bounce_content() -> bytes:
    return (
        b"From: MAILER-DAEMON@relaying-mta.example\r\n"
        b"Subject: Undelivered Mail Returned to Sender\r\n"
        b"\r\n"
        b"bounce body\r\n"
    )


def _smtp_session() -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    # aiosmtpd's own type hint claims `str`, but at runtime this is populated
    # from `transport.get_extra_info("peername")` — a tuple; the handler's
    # `session.peer[0]` extraction (smtp/inbound.py) assumes that shape too
    # (see test_inbound_auth.py's identical suppression).
    session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
    session.host_name = "relaying-mta.example"
    return session


async def test_valid_srs_rcpt_is_accepted_and_relayed(factory: sessionmaker[Session]) -> None:
    """A genuine bounce for an SRS0 address we minted decodes at RCPT time,
    is accepted, and DATA-time enqueues a pure relay OutboundMessage back to
    the true original sender — never landing in a local mailbox."""
    config = Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, bus=None, config=config)

    wrapped = srs_forward("orig@ext.com", OUR_DOMAIN, SECRET)
    recipient = f"{wrapped.split('@', 1)[0]}@{OUR_DOMAIN}"
    bounce = _bounce_content()  # (kept here: the handler lets go of the envelope's copy)
    envelope = Envelope()
    envelope.mail_from = ""  # a bounce is MAIL FROM:<>
    envelope.content = bounce

    rcpt_reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert rcpt_reply == "250 OK"
    assert envelope.rcpt_tos == [recipient]

    data_reply = await handler.handle_DATA(None, _smtp_session(), envelope)
    assert data_reply == "250 Message accepted for delivery"

    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.mailbox_id is None
        assert row.envelope_from == ""
        assert json.loads(row.envelope_to) == ["orig@ext.com"]
        assert row.mime_blob == bounce
        assert row.state == OutboundState.QUEUED


async def test_forged_srs_mac_is_rejected_at_rcpt_and_nothing_enqueued(
    factory: sessionmaker[Session],
) -> None:
    """A tampered MAC is the anti-backscatter guarantee: refused before DATA
    with 550 5.7.0, never queued for relay."""
    config = Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, bus=None, config=config)

    wrapped = srs_forward("orig@ext.com", OUR_DOMAIN, SECRET)
    local = wrapped.split("@", 1)[0]
    tag, mac, tt, domain, origlocal = local.split("=", 4)
    tampered_mac = ("A" if mac[0] != "A" else "B") + mac[1:]
    forged = f"{tag}={tampered_mac}={tt}={domain}={origlocal}@{OUR_DOMAIN}"

    envelope = Envelope()
    envelope.mail_from = ""
    envelope.content = _bounce_content()

    rcpt_reply = await handler.handle_RCPT(None, _smtp_session(), envelope, forged, [])
    assert rcpt_reply == f"550 5.7.0 <{forged}>: SRS validation failed"
    assert envelope.rcpt_tos == []  # never accepted

    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []


async def test_srs_looking_recipient_but_structurally_malformed_is_plain_550(
    factory: sessionmaker[Session],
) -> None:
    """SRS0=-prefixed but too few "=" fields to parse: indistinguishable from
    any other unknown recipient (never leaks "this almost looked like SRS")."""
    config = Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, bus=None, config=config)
    recipient = f"SRS0=only=one@{OUR_DOMAIN}"

    envelope = Envelope()
    envelope.mail_from = ""
    envelope.content = _bounce_content()

    rcpt_reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert rcpt_reply == f"550 5.1.1 <{recipient}>: recipient not found"
    assert envelope.rcpt_tos == []


async def test_srs_off_nonlocal_srs_looking_rcpt_is_plain_550(
    factory: sessionmaker[Session],
) -> None:
    """No ``srs_secret`` configured (SRS off): an SRS0-shaped but non-local
    recipient falls straight through to the ordinary unknown-recipient
    reject — the SRS branch is never taken."""
    handler = InboundHandler(factory, bus=None, config=Config())
    wrapped = srs_forward("orig@ext.com", OUR_DOMAIN, SECRET)
    recipient = f"{wrapped.split('@', 1)[0]}@{OUR_DOMAIN}"

    envelope = Envelope()
    envelope.mail_from = ""
    envelope.content = _bounce_content()

    rcpt_reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert rcpt_reply == f"550 5.1.1 <{recipient}>: recipient not found"
    assert envelope.rcpt_tos == []


async def test_srs_relay_leaves_local_recipient_stamping_intact(
    factory: sessionmaker[Session],
) -> None:
    """One SRS relay recipient + one ordinary local recipient in the same
    DATA: the local recipient still gets delivered/waked normally, and only
    the SRS recipient produces an OutboundMessage relay row."""
    from pyexchangeserver.store import Folder, Item, Mailbox, SpecialFolder, create_user

    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN)
    handler = InboundHandler(factory, bus=None, config=config)

    wrapped = srs_forward("orig@ext.com", OUR_DOMAIN, SECRET)
    srs_recipient = f"{wrapped.split('@', 1)[0]}@{OUR_DOMAIN}"

    keys = handler._deliver(["bob@example.com", srs_recipient], _bounce_content())

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1  # bob got the message locally
        assert keys == [(mailbox.id, inbox.fid)]  # no notify key for the relayed recipient

        rows = session.scalars(select(OutboundMessage)).all()
        assert len(rows) == 1
        assert rows[0].mailbox_id is None
        assert json.loads(rows[0].envelope_to) == ["orig@ext.com"]


# --------------------------------------------------------------------------- #
# A return path takes bounces only, and only at our SRS domain
# --------------------------------------------------------------------------- #


def _return_path(original: str = "orig@ext.com", domain: str = OUR_DOMAIN) -> str:
    """A genuine SRS0 recipient for ``original``, addressed to ``domain``."""
    wrapped = srs_forward(original, OUR_DOMAIN, SECRET)
    return f"{wrapped.split('@', 1)[0]}@{domain}"


def _envelope(mail_from: str | None) -> Envelope:
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.content = _bounce_content()
    return envelope


@pytest.mark.parametrize("null_sender", ["", "<>"])
async def test_a_return_path_is_taken_from_the_null_sender_in_either_spelling(
    factory: sessionmaker[Session], null_sender: str
) -> None:
    """aiosmtpd hands MAIL FROM:<> to the handler as the text ``<>``; a genuine bounce is taken."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    recipient = _return_path()
    envelope = _envelope(null_sender)
    assert await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, []) == "250 OK"
    assert envelope.rcpt_tos == [recipient]


@pytest.mark.parametrize(
    "sender", ["attacker@evil.example", "orig@ext.com", "MAILER-DAEMON@x.test"]
)
async def test_a_return_path_is_refused_for_every_sender_but_the_null_one(
    factory: sessionmaker[Session], sender: str
) -> None:
    """No genuine bounce has a sender: whoever gives one, even the original sender's own address,
    is refused, and nothing is accepted."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    recipient = _return_path()
    envelope = _envelope(sender)
    reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert reply.startswith("550 5.7.1 ")
    assert envelope.rcpt_tos == []


async def test_the_refusal_of_a_sender_does_not_depend_on_the_check(
    factory: sessionmaker[Session],
) -> None:
    """The sender is judged before the check is looked at, so a non-null sender learns nothing
    about whether the check it guessed was right."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    good = _return_path()
    tag, mac, tt, domain, local = good.split("@", 1)[0].split("=", 4)
    wrong = f"{tag}={'A' * len(mac)}={tt}={domain}={local}@{OUR_DOMAIN}"
    replies = []
    for recipient in (good, wrong):
        envelope = _envelope("attacker@evil.example")
        reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
        replies.append(reply.replace(recipient, "<address>"))
    assert replies[0] == replies[1]
    assert replies[0].startswith("550 5.7.1 ")


async def test_a_return_path_at_another_domain_is_an_unknown_recipient(
    factory: sessionmaker[Session],
) -> None:
    """The domain is checked: a right local part sent to a domain `srs_forward` does not mint
    under is an ordinary recipient that does not exist, even for the null sender."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    recipient = _return_path(domain="elsewhere.example")
    envelope = _envelope("")
    reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert reply == f"550 5.1.1 <{recipient}>: recipient not found"
    assert envelope.rcpt_tos == []


async def test_the_domain_of_a_return_path_is_compared_without_case(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    recipient = _return_path(domain=OUR_DOMAIN.upper())
    envelope = _envelope("")
    assert await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, []) == "250 OK"
    assert envelope.rcpt_tos == [recipient]


async def test_without_an_srs_domain_there_is_no_return_path_to_take(
    factory: sessionmaker[Session],
) -> None:
    """A secret alone mints nothing (the redirect rule needs both), so no address is ours."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET))
    recipient = _return_path()
    envelope = _envelope("")
    reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert reply == f"550 5.1.1 <{recipient}>: recipient not found"
    assert envelope.rcpt_tos == []


@pytest.mark.parametrize("sender", ["attacker@evil.example", "orig@ext.com"])
async def test_delivery_relays_nothing_through_a_return_path_for_a_sender(
    factory: sessionmaker[Session], sender: str
) -> None:
    """Defence in depth: should such a recipient ever get past RCPT, DATA still relays nothing."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    handler._deliver([_return_path()], _bounce_content(), mail_from=sender)
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []


async def test_delivery_relays_nothing_through_a_return_path_at_another_domain(
    factory: sessionmaker[Session],
) -> None:
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    handler._deliver([_return_path(domain="elsewhere.example")], _bounce_content(), mail_from="")
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []


@pytest.mark.parametrize("null_sender", ["", "<>", None])
async def test_delivery_still_relays_a_bounce_through_a_return_path(
    factory: sessionmaker[Session], null_sender: str | None
) -> None:
    """The control: the null sender (in either spelling, or none given) is relayed as before."""
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))
    handler._deliver([_return_path()], _bounce_content(), mail_from=null_sender)
    with session_scope(factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert row.mailbox_id is None
        assert json.loads(row.envelope_to) == ["orig@ext.com"]


async def test_a_return_path_minted_before_the_change_still_takes_a_bounce_until_the_end_date(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 4-character form works while the grace period lasts, for the null sender only, and the
    same address is refused once the period is over."""
    now = datetime.now(UTC)
    tt = srs._timestamp(int(now.timestamp() // 86400))
    old_local = f"SRS0={srs._legacy_mac(SECRET, tt, 'ext.com', 'orig')}={tt}=ext.com=orig"
    recipient = f"{old_local}@{OUR_DOMAIN}"
    handler = InboundHandler(factory, config=Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN))

    monkeypatch.setattr(srs, "LEGACY_MAC_UNTIL", now + timedelta(days=1))
    envelope = _envelope("")
    assert await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, []) == "250 OK"
    envelope = _envelope("attacker@evil.example")
    reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert reply.startswith("550 5.7.1 ")

    monkeypatch.setattr(srs, "LEGACY_MAC_UNTIL", now - timedelta(days=1))
    envelope = _envelope("")
    reply = await handler.handle_RCPT(None, _smtp_session(), envelope, recipient, [])
    assert reply == f"550 5.7.0 <{recipient}>: SRS validation failed"
    assert envelope.rcpt_tos == []
