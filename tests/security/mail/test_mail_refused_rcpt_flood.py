"""Refused RCPT commands are never counted or limited on the MX listener.

Attacker: an anonymous internet client on port 25 (model 1), no credentials.

The 100-recipient cap and the 200-messages-an-hour cap both count something the client has to
*succeed* at (an accepted recipient, a MAIL FROM). A recipient that is refused (550) is neither,
so one transaction can carry an unbounded number of refused RCPT commands: each one is a free
probe of "does this mailbox exist" (250 vs 550 5.1.1) or "is this SRS return path valid"
(250 vs 550 5.7.0).

Expected secure behaviour: after a modest number of refused recipients in one session the
listener stops answering with plain 550s (a 4xx/421 throttle, a tarpit, or a hang-up). The
threshold below (500) is five times the RFC 5321 recipient floor and far above anything a real
sending MTA does; Postfix's smtpd_hard_error_limit is 20.

The listener is the production one (``_inbound_smtp_factory`` with the production-default
``SmtpGuard``, loopback NOT exempt), on 127.0.0.1 with an ephemeral port and a throwaway database.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard, SmtpLimits
from pyexchangeserver.store import create_user, session_scope

OUR_DOMAIN = "ours.example"
SECRET = "sec1-mail2-srs-secret"

#: How many refused recipients one session may collect before the listener must push back.
CUTOFF = 500
#: How many the test is prepared to send to find out.
FLOOD = 1200
CHUNK = 50


@dataclass
class Mx:
    port: int


@pytest_asyncio.fixture
async def mx(factory: sessionmaker[Session]) -> AsyncIterator[Mx]:
    with session_scope(factory) as session:
        create_user(session, f"owner@{OUR_DOMAIN}", "pw")
    config = Config(srs_secret=SECRET, srs_domain=OUR_DOMAIN)
    guard = SmtpGuard(SmtpLimits(), exempt_loopback=False)
    handler = InboundHandler(factory, bus=None, config=config, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield Mx(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


async def _reply(reader: asyncio.StreamReader) -> str | None:
    """One reply line, ``"timeout"`` when the server stalls, ``None`` when it hung up."""
    try:
        line = await asyncio.wait_for(reader.readline(), 3)
    except TimeoutError:
        return "timeout"
    except ConnectionError:
        return None
    return line.decode("ascii", "replace").rstrip() if line else None


async def _flood(port: int, addresses: list[str]) -> list[str]:
    """One MAIL FROM, then every address as an RCPT in pipelined chunks; the replies seen."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    replies: list[str] = []
    try:
        await _reply(reader)  # greeting
        writer.write(b"EHLO prober.example\r\n")
        await writer.drain()
        while (line := await _reply(reader)) is not None and line[3:4] == "-":
            pass
        writer.write(b"MAIL FROM:<prober@remote.example>\r\n")
        await writer.drain()
        assert (await _reply(reader) or "").startswith("250")
        for start in range(0, len(addresses), CHUNK):
            chunk = addresses[start : start + CHUNK]
            try:
                writer.write(b"".join(f"RCPT TO:<{a}>\r\n".encode() for a in chunk))
                await writer.drain()
            except ConnectionError:
                break
            for _ in chunk:
                line = await _reply(reader)
                if line is None or line == "timeout":
                    return replies + ([line] if line else [])
                replies.append(line)
    finally:
        writer.close()
    return replies


def _wrong_srs_mac(i: int) -> str:
    return f"SRS0={i:04d}=AB=outside.example=someone@{OUR_DOMAIN}"


def _unknown_mailbox(i: int) -> str:
    return f"nobody{i}@{OUR_DOMAIN}"


@pytest.mark.parametrize(
    "make",
    [_wrong_srs_mac, _unknown_mailbox],
    ids=["wrong-srs-mac", "unknown-mailbox"],
)
async def test_refused_recipients_are_throttled_per_session(
    mx: Mx, make: Callable[[int], str]
) -> None:
    replies = await _flood(mx.port, [make(i) for i in range(FLOOD)])

    # Where did the listener first stop answering with an ordinary refusal?
    cut = next(
        (i for i, r in enumerate(replies) if not r.startswith("550")),
        len(replies) if len(replies) < FLOOD else None,
    )
    summary = dict(Counter(r[:3] for r in replies))
    assert cut is not None and cut <= CUTOFF, (
        f"one anonymous session sent {len(replies)} refused RCPT commands in a single "
        f"transaction and every one was answered (reply codes {summary}); the listener never "
        f"throttled or hung up (expected within {CUTOFF}). Refused recipients are not counted by "
        f"the recipient cap (accepted only) nor by the hourly cap (MAIL FROM only)"
    )
