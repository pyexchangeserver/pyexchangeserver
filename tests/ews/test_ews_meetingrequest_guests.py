"""An EWS ``t:MeetingRequest`` serves the guest list its invitation carried.

[MS-OXWSMTGS] §2.2.4.12 puts ``RequiredAttendees`` / ``OptionalAttendees`` / ``Resources`` on a
MeetingRequestMessageType after ``Organizer``. A request in an attendee's Inbox (and the copy in
the organizer's Sent Items) used to serve none of them, so a client -- and the Microsoft
MS-OXWSMTGS suite, S02_TC07 / TC08 -- could not tell who the meeting was sent to. The invitation
names every guest on an ATTENDEE line in the one role it is built with, so they read as required.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import CALENDAR_GUESTS, CALENDAR_INVITED
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
START, END = "2026-07-20T16:00:00Z", "2026-07-20T17:00:00Z"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'guests.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (ALICE, BOB, CAROL):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _caller(client: TestClient, address: str) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


async def _request_in(client: TestClient, address: str, folder: str) -> Element:
    """The one ``t:MeetingRequest`` GetItem serves from ``address``'s ``folder``."""
    caller = _caller(client, address)
    (found,) = await caller.find_item(folder)
    reference = found.find(f".//{{{NS_T}}}MeetingRequest/{{{NS_T}}}ItemId")
    assert reference is not None
    (message,) = await caller.get_item(reference.get("Id") or "")
    request = message.find(f".//{{{NS_T}}}MeetingRequest")
    assert request is not None
    return request


def _served(request: Element, tag: str) -> list[str | None]:
    return [
        a.findtext(f"{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
        for a in request.findall(f"{{{NS_T}}}{tag}/{{{NS_T}}}Attendee")
    ]


async def test_an_invitee_reads_the_guest_list_on_the_request_in_their_inbox(
    ews: Fixture,
) -> None:
    _factory, client = ews
    await _caller(client, ALICE).create_calendar_meeting(
        "Planning", START, END, required=[BOB, CAROL], send_meeting_invitations="SendOnlyToAll"
    )

    request = await _request_in(client, CAROL, "inbox")

    assert _served(request, "RequiredAttendees") == [BOB, CAROL]
    assert request.find(f"{{{NS_T}}}OptionalAttendees") is None
    # The schema order puts the guest list after Organizer and before AllowNewTimeProposal.
    tags = [child.tag.rsplit("}", 1)[1] for child in request]
    assert tags.index("Organizer") < tags.index("RequiredAttendees")
    assert tags.index("RequiredAttendees") < tags.index("AllowNewTimeProposal")


async def test_the_organizers_sent_copy_serves_it_too(ews: Fixture) -> None:
    _factory, client = ews
    await _caller(client, ALICE).create_calendar_meeting(
        "Planning", START, END, required=[BOB], send_meeting_invitations="SendToAllAndSaveCopy"
    )

    request = await _request_in(client, ALICE, "sentitems")

    assert _served(request, "RequiredAttendees") == [BOB]


async def test_a_damaged_stored_guest_list_serves_none_instead_of_failing(ews: Fixture) -> None:
    factory, client = ews
    organizer = Party(email="dan@remote.example", name="Dan")
    guest = Party(email=ALICE)
    vcalendar = build_vcalendar(
        uid="damaged-guests",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Broadcast",
        organizer=organizer,
        attendees=[guest],
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(
            session,
            mailbox,
            build_meeting_email(
                organizer=organizer, attendees=[guest], subject="Broadcast", vcalendar=vcalendar
            ),
        )
        stored = next(p for p in item.properties if p.prop_key == CALENDAR_INVITED)
        assert json.loads(stored.value_text or "") == [ALICE]  # delivery kept the ATTENDEE list
        # Both rows that hold the guest list are damaged (a request now keeps it twice: the bare
        # addresses, and with their names in ``_guests``, which is what the message is served from).
        for row in item.properties:
            if row.prop_key in (CALENDAR_INVITED, CALENDAR_GUESTS):
                row.value_text = "not json"

    request = await _request_in(client, ALICE, "inbox")

    assert request.find(f"{{{NS_T}}}RequiredAttendees") is None
