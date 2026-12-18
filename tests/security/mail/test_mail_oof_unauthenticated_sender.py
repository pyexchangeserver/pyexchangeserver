"""Out-of-Office replies to Internet mail require an aligned SPF or DKIM pass.

A forged From can still reach the Inbox when the domain has no DMARC record or uses p=none.
Only the receiver's own verdict can authorize a reply. A failed check must leave the reply-once
record available for the real sender.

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
    Item,
    OofReplyLog,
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
async def mx(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[Mx]:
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
    config = Config(
        inbound_auth_enabled=getattr(request, "param", True), authserv_id="mx.ours.example"
    )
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


async def _send(
    mx: Mx, claimed_from: str, subject: str, serial: int, *, envelope: str = ATTACKER_ENVELOPE
) -> None:
    content = (
        f"From: Someone <{claimed_from}>\r\n"
        "Authentication-Results: mx.ours.example; dmarc=pass header.from=target.example\r\n"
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
        await client.mail(envelope)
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
    await _send(mx, "boss@reject.example", "control subject", 1)
    assert _queued_replies(mx) == [], "control failed: a p=reject spoof drew an auto-reply"

    # The Inbox delivery must also leave the reply-once ledger untouched.
    await _send(mx, "partner@target.example", "Urgent: call +1-555-0100 about your invoice", 2)
    replies = _queued_replies(mx)
    assert replies == [], (
        f"an unauthenticated message claiming From: partner@target.example (SPF unaligned, "
        f"no DKIM, "
        f"no DMARC policy) drew an OOF reply queued for relay as (envelope from, to, Subject): "
        f"{replies}"
    )

    with session_scope(mx.factory) as session:
        assert session.scalar(select(OofReplyLog)) is None
    await _send(mx, "partner@target.example", "Real question", 3, envelope="mail@target.example")
    await _send(mx, "partner@target.example", "Again", 4, envelope="mail@target.example")
    assert _queued_replies(mx) == [
        (OWNER, "partner@target.example", "Automatic reply: Real question")
    ]


@pytest.mark.parametrize("mx", [False], indirect=True)
async def test_no_reply_with_inbound_auth_disabled(mx: Mx) -> None:
    await _send(mx, "partner@target.example", "Question", 1, envelope="mail@target.example")
    with session_scope(mx.factory) as session:
        assert session.scalar(select(Item)) is not None
        assert session.scalar(select(OofReplyLog)) is None
    assert _queued_replies(mx) == []


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ("v=DMARC1; p=none", True),
        ("v=DMARC1; p=none; aspf=s", False),
        ("timeout", False),
    ],
)
async def test_reply_respects_alignment_policy_and_dns_errors(
    mx: Mx, monkeypatch: pytest.MonkeyPatch, policy: str, expected: bool
) -> None:
    def resolve(name: str) -> str:
        if policy == "timeout":
            raise TimeoutError
        return policy

    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", resolve)
    await _send(mx, "partner@target.example", "Question", 1, envelope="mail@sub.target.example")
    with session_scope(mx.factory) as session:
        assert session.scalar(select(Item)) is not None
    assert bool(_queued_replies(mx)) is expected


async def test_a_later_aligned_dkim_pass_allows_a_reply(
    mx: Mx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        inbound_module,
        "check_dkim_signatures",
        lambda *args, **kwargs: [
            ("pass", "relay.example", "dkim=pass header.d=relay.example"),
            ("pass", "target.example", "dkim=pass header.d=target.example"),
        ],
    )
    await _send(mx, "partner@target.example", "Question", 1)
    assert _queued_replies(mx) == [(OWNER, "partner@target.example", "Automatic reply: Question")]
