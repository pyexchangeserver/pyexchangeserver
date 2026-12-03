"""The SRS return path accepts any sender, relays its content, and signs it for us.

Attacker: an anonymous internet client on port 25 (model 2), no credentials, who holds ONE valid
``SRS0=...@<our domain>`` address (the real route to one is a 24-bit MAC guess, see the
refused-RCPT test; the address is also visible in the Return-Path of any message a redirect rule
forwarded).

An SRS return address exists so that the *bounce* of a message we forwarded finds its way back to
the original sender. Today ``InboundHandler`` takes it for any MAIL FROM, queues the DATA verbatim
as a pure relay row (``mailbox_id`` NULL, null reverse path), and the outbound relay then DKIM-signs
that row with our domain key like any message of ours.

Expected secure behaviour, one test each:

1. the SRS return path takes bounces only (``MAIL FROM:<>``, RFC 5321 4.5.5): a recipient that is a
   valid SRS address is refused for any other reverse path, and still taken for ``<>``;
2. what the relay forwards for a third party is not vouched for with our domain's DKIM key;
3. the MAC is wide enough that guessing it is not a 2^24 job.

The listener is the production one (``_inbound_smtp_factory``), on 127.0.0.1 with an ephemeral port
and a throwaway database; the relay's sender is a recording stub (nothing leaves the process).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import aiosmtplib
import dkim
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _dkim_signer, _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard, SmtpLimits
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.smtp.srs import srs_forward

OUR_DOMAIN = "ours.example"
SECRET = "sec1-mail1-srs-secret"
THIRD_PARTY = "someone@outside.example"
SELECTOR = "s1"


def _dkim_material(path: Path) -> bytes:
    """Write a throwaway RSA key to ``path``; return the DKIM DNS TXT value for its public half."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


@dataclass
class Mx:
    port: int
    factory: sessionmaker[Session]
    config: Config
    dns_txt: bytes


@pytest_asyncio.fixture
async def mx(factory: sessionmaker[Session], tmp_path: Path) -> AsyncIterator[Mx]:
    key_path = tmp_path / "dkim.pem"
    dns_txt = _dkim_material(key_path)
    config = Config(
        srs_secret=SECRET,
        srs_domain=OUR_DOMAIN,
        dkim_domain=OUR_DOMAIN,
        dkim_selector=SELECTOR,
        dkim_key_path=key_path,
    )
    guard = SmtpGuard(SmtpLimits(), exempt_loopback=False)
    handler = InboundHandler(factory, bus=None, config=config, guard=guard)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None, None), host="127.0.0.1", port=0
    )
    try:
        yield Mx(server.sockets[0].getsockname()[1], factory, config, dns_txt)
    finally:
        server.close()
        await server.wait_closed()


async def _rcpt_reply(port: int, mail_from: str, recipient: str) -> tuple[int, str]:
    """``MAIL FROM:<mail_from>`` then ``RCPT TO:<recipient>``: the RCPT reply (code, text)."""
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False)
    await client.connect()
    try:
        await client.ehlo()
        await client.mail(mail_from)
        try:
            response = await client.rcpt(recipient)
        except aiosmtplib.SMTPRecipientRefused as refused:
            return refused.code, refused.message
        return response.code, response.message
    finally:
        try:
            await client.quit()
        except aiosmtplib.SMTPException:
            client.close()


async def test_srs_return_path_takes_bounces_only(mx: Mx) -> None:
    """Attacker: anonymous client with one valid SRS address.

    Secure: only ``MAIL FROM:<>`` may use it.
    """
    srs_address = srs_forward(THIRD_PARTY, OUR_DOMAIN, SECRET)

    bounce_code, bounce_text = await _rcpt_reply(mx.port, "", srs_address)
    assert bounce_code == 250, (
        f"control failed: a genuine bounce (MAIL FROM:<>) was refused: {bounce_code} {bounce_text}"
    )

    code, text = await _rcpt_reply(mx.port, "attacker@evil.example", srs_address)
    assert code >= 500, (
        f"RCPT TO:<{srs_address}> was accepted ({code} {text}) after "
        f"MAIL FROM:<attacker@evil.example>: the SRS return path takes mail from any sender, "
        f"not only bounces"
    )


async def test_relayed_srs_content_is_not_signed_with_our_domain_key(mx: Mx) -> None:
    """Attacker: anonymous client with one valid SRS address, sending as the null sender (so
    this holds even once non-bounce senders are refused). Secure: a third party's message that
    we relay is not vouched for with ``d=<our domain>``."""
    srs_address = srs_forward(THIRD_PARTY, OUR_DOMAIN, SECRET)
    content = (
        f"From: Finance Lead <lead@{OUR_DOMAIN}>\r\n"
        f"To: {THIRD_PARTY}\r\n"
        "Subject: a message the sender chose\r\n"
        "Message-ID: <sec1-mail1@probe.example>\r\n"
        "\r\n"
        "body chosen by the sender\r\n"
    ).encode()

    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    try:
        await client.ehlo()
        await client.mail("")
        await client.rcpt(srs_address)
        reply = await client.data(content)
        assert reply.code == 250, reply
        await client.quit()
    finally:
        client.close()

    sent: list[tuple[str, list[str], bytes]] = []

    async def recording(sender: str, recipients: list[str], mime: bytes) -> None:
        sent.append((sender, recipients, mime))

    signer = _dkim_signer(mx.config)
    assert signer is not None
    await OutboundRelay(mx.factory, recording, dkim_signer=signer).process_once()

    ((sender, recipients, mime),) = sent
    assert sender == "" and recipients == [THIRD_PARTY]  # the relay row is what we are judging
    header_block = mime.split(b"\r\n\r\n", 1)[0].decode("ascii", "replace")
    signatures = [
        line
        for line in header_block.replace("\r\n ", " ").split("\r\n")
        if line.lower().startswith("dkim-signature:")
    ]
    dns = {f"{SELECTOR}._domainkey.{OUR_DOMAIN}.".encode(): mx.dns_txt}
    verifies_as_ours = dkim.verify(
        mime,
        dnsfunc=lambda name, timeout=5: dns.get(name if isinstance(name, bytes) else name.encode()),
    )
    assert not verifies_as_ours, (
        f"the relayed message (From: lead@{OUR_DOMAIN}, body chosen by the sender) carries a DKIM "
        f"signature that verifies against our published key for d={OUR_DOMAIN}, so a receiver "
        f"sees DKIM pass aligned with that From: {signatures}"
    )


def test_srs_mac_is_not_a_24_bit_guess() -> None:
    """Attacker: anyone who can ask the RCPT check a question (unmetered). Secure: the MAC
    that gates the return path carries at least 40 bits (it is 4 base64 characters = 24 bits)."""
    mac = srs_forward(THIRD_PARTY, OUR_DOMAIN, SECRET).split("=", 2)[1]
    bits = 6 * len(mac)  # base64: 6 bits per character
    assert bits >= 40, (
        f"the SRS MAC field is {mac!r}: {len(mac)} base64 characters = {bits} bits, i.e. "
        f"{2**bits:,} possible values for a check that answers every guess"
    )
