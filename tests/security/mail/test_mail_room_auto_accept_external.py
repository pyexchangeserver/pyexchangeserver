"""A room mailbox auto-accepts meeting requests from anyone.

Attacker: a hostile external sender on port 25 (model 2), who needs a resource (Room) mailbox to
exist on the server. The reviewer says none is configured in the current single-owner deployment;
that is a fact about the live database this test cannot (and must not) look at, so this test only
proves the code path: IF a Room mailbox exists, what an unauthenticated sender can make it do.

The invitation's ORGANIZER and From are an address the sender merely claims (a third party). The
only organizer check, ``delivery._from_organizer``, compares the From header with the ORGANIZER
line, so a spoof satisfies it. The Resource Booking Attendant then books the room and queues an
iMIP REPLY (``enqueue_reply(..., always=True)``) to the claimed organizer, from the room's address.

Expected secure behaviour (Exchange's default for resource mailboxes is
ProcessExternalMeetingMessages = false): an external sender whose message authenticated nothing
does not get the room booked and the claimed organizer is not mailed an answer by the room.

Real in-process listener on 127.0.0.1 (ephemeral port), throwaway database, DNS from a stub,
`INBOUND_AUTH` on as in production; the reply is only queued, never sent.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import aiosmtplib
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import pyexchangeserver.smtp.inbound as inbound_module
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard, SmtpLimits
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ROOM = "room1@ours.example"
CLAIMED_ORGANIZER = "boss@elsewhere.example"
ATTACKER_ENVELOPE = "attacker@evil.example"


@dataclass
class Mx:
    port: int
    factory: sessionmaker[Session]


@pytest_asyncio.fixture
async def mx(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Mx]:
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)
    with session_scope(factory) as session:
        create_user(session, ROOM, "pw", display_name="Room One", mailbox_type="Room")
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


def _invitation() -> bytes:
    organizer = Party(email=CLAIMED_ORGANIZER, name="Boss")
    room = Party(email=ROOM, name="Room One")
    vcalendar = build_vcalendar(
        uid="sec1-room-1",
        dtstamp="20300101T090000Z",
        dtstart="20300102T150000Z",
        dtend="20300102T160000Z",
        summary="Quarterly review",
        organizer=organizer,
        attendees=[room],
        location="HQ",
        method="REQUEST",
    )
    return build_meeting_email(
        organizer=organizer, attendees=[room], subject="Quarterly review", vcalendar=vcalendar
    )


async def test_room_does_not_auto_answer_an_unauthenticated_external_organizer(mx: Mx) -> None:
    client = aiosmtplib.SMTP(hostname="127.0.0.1", port=mx.port, start_tls=False)
    await client.connect()
    try:
        await client.ehlo()
        await client.mail(ATTACKER_ENVELOPE)
        await client.rcpt(ROOM)
        reply = await client.data(_invitation())
        assert reply.code == 250, reply
        await client.quit()
    finally:
        client.close()

    with session_scope(mx.factory) as session:
        room = user_by_address(session, ROOM)
        assert room is not None and room.mailbox is not None
        queued = [
            (row.envelope_from, json.loads(row.envelope_to))
            for row in session.scalars(
                select(OutboundMessage).where(OutboundMessage.mailbox_id == room.mailbox.id)
            )
        ]
        calendar = folder_by_role(session, room.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        booked = [
            item.subject
            for item in session.scalars(
                select(Item).where(
                    Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
                )
            )
        ]
    assert not queued and not booked, (
        f"an unauthenticated external sender (envelope {ATTACKER_ENVELOPE}, claiming organizer "
        f"{CLAIMED_ORGANIZER}) made the room mailbox book itself {booked} and queue an iMIP answer "
        f"for relay as (envelope from, to): {queued}"
    )
