"""Inbound spam lands in Junk, and is there on both devices.

Catalogue: Mail, "Inbound DMARC-fail / spam lands in Junk on both devices". The mail arrives over
SMTP (the catalogue's ``SRV`` side: the port-25 handler with a content filter in front of it -- a
fake rspamd standing in for the real one), and the iPhone (EAS) and the Mac (EWS) are each asked
what they now hold: the spam is in Junk Email on both, the ordinary mail is in the Inbox on both.
A message rspamd says to reject is refused at SMTP, so it is on neither device, anywhere.
"""

from __future__ import annotations

import asyncio

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession

from fake_rspamd import FakeRspamd
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler
from scenarios.devices import World

#: The standard GTUBE test string (https://spamassassin.apache.org/gtube/): any spam filter that
#: knows it scores the message as certain spam.
GTUBE = "XJS*C4JDBQADN1.NSBN3*2IDNEN*GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL*C.34X"


def _handler(world: World, fake: FakeRspamd, **settings: object) -> InboundHandler:
    config = Config(
        rspamd_url=fake.url,
        rspamd_controller_url=fake.url,
        rspamd_timeout=2.0,
        helo_name="mx.example.org",
        **settings,  # ty: ignore[invalid-argument-type]
    )
    return InboundHandler(world.server.factory, config=config)


async def _smtp_in(handler: InboundHandler, world: World, subject: str, body: str) -> str:
    """One internet message to the world's mailbox, through the port-25 handler's DATA hook."""
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 4242)  # ty: ignore[invalid-assignment]
    session.host_name = "mail.remote.example"
    envelope = Envelope()
    envelope.mail_from = "carol@remote.example"
    envelope.rcpt_tos = [world.address]
    envelope.content = (
        f"From: Carol Example <carol@remote.example>\r\nTo: {world.address}\r\n"
        f"Subject: {subject}\r\nDate: Tue, 21 Jul 2026 09:30:00 +0000\r\n\r\n{body}\r\n"
    ).encode()
    return await handler.handle_DATA(None, session, envelope)


async def test_m24_spam_lands_in_junk_on_both_devices(
    world: World, fake_rspamd: FakeRspamd
) -> None:
    fake_rspamd.marks[b"CHEAP-PILLS"] = ("add header", 8.5)
    handler = _handler(world, fake_rspamd)

    assert (await _smtp_in(handler, world, "Cheap pills", "CHEAP-PILLS now")).startswith("250")
    assert (await _smtp_in(handler, world, "Lunch on Friday?", "See you at noon.")).startswith(
        "250"
    )

    junk_on_phone = await world.iphone.sync("Junk Email")
    inbox_on_phone = await world.iphone.sync("Inbox")
    assert [i.subject for i in junk_on_phone.added] == ["Cheap pills"]
    assert [i.subject for i in inbox_on_phone.added] == ["Lunch on Friday?"]

    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]
    assert [i.subject for i in await world.mac.items("inbox")] == ["Lunch on Friday?"]


async def test_m24_spam_arriving_after_the_phone_synced_is_pushed_to_its_junk_folder(
    world: World, fake_rspamd: FakeRspamd
) -> None:
    fake_rspamd.marks[b"CHEAP-PILLS"] = ("rewrite subject", 9.0)
    handler = _handler(world, fake_rspamd)
    assert (await world.iphone.sync("Junk Email")).added == []  # the phone tracks Junk, empty

    await _smtp_in(handler, world, "Cheap pills", "CHEAP-PILLS now")

    assert [i.subject for i in (await world.iphone.sync("Junk Email")).added] == ["Cheap pills"]
    assert (await world.iphone.sync("Inbox")).added == []


async def test_m24_gtube_is_refused_at_smtp_and_is_on_neither_device(
    world: World, fake_rspamd: FakeRspamd
) -> None:
    fake_rspamd.marks[GTUBE.encode()] = ("reject", 99.0)
    handler = _handler(world, fake_rspamd)

    reply = await _smtp_in(handler, world, "Test", GTUBE)

    assert reply.startswith("550 5.7.1")
    assert (await world.iphone.sync("Inbox")).added == []
    assert (await world.iphone.sync("Junk Email")).added == []
    assert await world.mac.items("inbox") == []
    assert await world.mac.items("junkemail") == []


async def test_m24_dmarc_failure_lands_in_junk_on_both_devices(
    world: World, fake_rspamd: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the row: a spoofed sender (SPF fail, no DKIM, ``p=reject``) is Junk on both
    devices although the content filter likes the message."""
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("fail", "x"))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module, "_default_dmarc_resolver", lambda name: "v=DMARC1; p=reject; aspf=r"
    )
    handler = _handler(world, fake_rspamd, inbound_auth_enabled=True, authserv_id="mx.example.org")

    assert (await _smtp_in(handler, world, "Your invoice", "Pay here")).startswith("250")

    assert [i.subject for i in (await world.iphone.sync("Junk Email")).added] == ["Your invoice"]
    assert [i.subject for i in await world.mac.items("junkemail")] == ["Your invoice"]
    assert await world.mac.items("inbox") == []
