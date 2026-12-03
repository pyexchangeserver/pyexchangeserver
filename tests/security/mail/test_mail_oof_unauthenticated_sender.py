"""An out-of-office reply goes to whatever address the From header claims.

Attacker: a hostile external sender on port 25 (model 2). The owner has OOF on for external
senders (the default audience is "all"). The attacker sends mail with ``From: <someone else>``
from their own host: SPF can pass for the attacker's own envelope domain, but it is not aligned
with the claimed From, and nothing else authenticates it.

Today the engine replies to ``parsed.sender`` (the From header), once per literal address per
activation cycle, from the owner's address (DKIM-signed by the relay), with the attacker's
Subject echoed into ``Automatic reply: <subject>``. A spoof from a domain that publishes
``p=reject`` (or quarantine) is filed in Junk and draws no reply, because Junk-filed mail runs no
delivery hooks; a spoof from a domain with no DMARC record or ``p=none`` is filed in the Inbox.

Expected secure behaviour (OPTIONAL hardening, severity Low; drop this test if the owner decides
the Exchange-like behaviour is wanted): a sender whose message passed no SPF/DKIM alignment with
its From gets no automatic reply. The first half of the test is the control that already holds.

Real in-process listener on 127.0.0.1 (ephemeral port), throwaway database, `INBOUND_AUTH` on as
in production, DNS answered from a stub (no network), nothing is sent: the reply is only queued.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email import message_from_bytes

import aiosmtplib
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import pyexchangeserver.smtp.inbound as inbound_module
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.oof import save_oof_settings
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard, SmtpLimits
from pyexchangeserver.store import (
    OofState,
    OutboundMessage,
    create_user,
    session_scope,
    user_by_address,
)

OWNER = "owner@ours.example"
ATTACKER_ENVELOPE = "attacker@evil.example"


@dataclass
class Mx:
    port: int
    factory: sessionmaker[Session]


@pytest_asyncio.fixture
async def mx(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Mx]:
    # The attacker's own envelope domain passes SPF (unaligned with the claimed From); nobody
    # signs; only reject.example publishes a policy.
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject" if name == "_dmarc.reject.example" else None,
    )
    with session_scope(factory) as session:
        user = create_user(session, OWNER, "pw")
        save_oof_settings(
            session,
            user.id,
            state=OofState.ENABLED,
            external_reply="I am away until Monday.",
            external_body_type="TEXT",
        )
    config = Config(inbound_auth_enabled=True, authserv_id="mx.ours.example")
    guard = SmtpGuard(SmtpLimits(), exempt_loopback=False)
    handler = InboundHandler(factory, bus=None, config=config, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield Mx(server.sockets[0].getsockname()[1], factory)
    finally:
        server.close()
        await server.wait_closed()


async def _spoof(mx: Mx, claimed_from: str, subject: str, serial: int) -> None:
    content = (
        f"From: Someone <{claimed_from}>\r\n"
        f"To: {OWNER}\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <sec1-mail3-{serial}@evil.example>\r\n"
        "\r\n"
        "hello\r\n"
    ).encode()
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    try:
        await client.ehlo()
        await client.mail(ATTACKER_ENVELOPE)
        await client.rcpt(OWNER)
        reply = await client.data(content)
        assert reply.code == 250, reply
        await client.quit()
    finally:
        client.close()


def _queued_replies(mx: Mx) -> list[tuple[str, str, str]]:
    """(envelope from, envelope to, Subject) of every message the owner queued for relay."""
    with session_scope(mx.factory) as session:
        owner = user_by_address(session, OWNER)
        assert owner is not None and owner.mailbox is not None
        rows = session.scalars(
            select(OutboundMessage).where(OutboundMessage.mailbox_id == owner.mailbox.id)
        ).all()
        return [
            (
                row.envelope_from,
                ", ".join(json.loads(row.envelope_to)),
                str(message_from_bytes(row.mime_blob)["Subject"]),
            )
            for row in rows
        ]


async def test_oof_does_not_answer_a_sender_that_authenticated_nothing(mx: Mx) -> None:
    # Control (holds today): a spoof of a domain that says p=reject is Junk-filed, no hooks run.
    await _spoof(mx, "boss@reject.example", "control subject", 1)
    assert _queued_replies(mx) == [], "control failed: a p=reject spoof drew an auto-reply"

    # The finding: a spoof of a domain with no DMARC policy lands in the Inbox and is answered.
    await _spoof(mx, "partner@target.example", "Urgent: call +1-555-0100 about your invoice", 2)
    replies = _queued_replies(mx)
    assert replies == [], (
        f"an unauthenticated message claiming From: partner@target.example (SPF unaligned, "
        f"no DKIM, "
        f"no DMARC policy) drew an OOF reply queued for relay as (envelope from, to, Subject): "
        f"{replies}"
    )
