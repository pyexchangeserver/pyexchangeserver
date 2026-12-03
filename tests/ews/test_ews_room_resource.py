"""EWS room-resource auto-accept, end-to-end (MS-OXWSMTGS S01 room cases).

Mirrors the S01 room-resource flow the interop suite exercises but never yet
gated: an organizer creates a meeting scheduling a Room resource; the created
CalendarItem round-trips t:Resources (S01_TC08 R191:
``createdCalendarItem.Resources[0].Mailbox.EmailAddress``), the room books
itself and replies ACCEPTED to the organizer (S01_TC02/TC08), and an overlapping
booking is DECLINED. Three provisioned mailboxes (organizer, room, attendee)
driven over real SOAP through the in-process EwsClient.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

_ORGANIZER = "organizer@example.com"
_ATTENDEE = "attendee@example.com"
_ROOM = "room1@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'room.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ORGANIZER, "pw", display_name="Olivia Organizer")
        create_user(session, _ATTENDEE, "pw", display_name="Andy Attendee")
        create_user(session, _ROOM, "pw", display_name="Room One", mailbox_type="Room")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _client(client: TestClient, address: str) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _created_item_id(message: Element) -> str:
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    item_id = item.find(_t("ItemId"))
    assert item_id is not None and item_id.get("Id")
    return item_id.get("Id", "")


def _attendee_addresses(container: Element | None, tag: str) -> list[str]:
    """The EmailAddress of each t:Attendee under a CalendarItem's <t:{tag}> list."""
    if container is None:
        return []
    node = container.find(_t(tag))
    if node is None:
        return []
    result: list[str] = []
    for attendee in node.findall(_t("Attendee")):
        box = attendee.find(_t("Mailbox"))
        email = box.find(_t("EmailAddress")) if box is not None else None
        if email is not None and email.text:
            result.append(email.text)
    return result


def _calendar_item(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    calendar = items.find(_t("CalendarItem"))
    assert calendar is not None, "response carried no <t:CalendarItem>"
    return calendar


def _find_classes(messages: list[Element]) -> list[str]:
    """Every ItemClass across FindItem response messages' RootFolder/Items."""
    classes: list[str] = []
    for message in messages:
        root = message.find(_m("RootFolder"))
        items = root.find(_t("Items")) if root is not None else None
        for item in items if items is not None else ():
            cls = item.find(_t("ItemClass"))
            if cls is not None and cls.text:
                classes.append(cls.text)
    return classes


# --------------------------------------------------------------------------- #
# S01_TC08 R191 — Resources round-trips on create -> get
# --------------------------------------------------------------------------- #


async def test_resources_round_trip_on_created_calendar_item(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, _ORGANIZER)
    (created,) = await organizer.create_calendar_meeting(
        "Design review",
        "2026-09-01T15:00:00Z",
        "2026-09-01T17:00:00Z",
        required=[_ATTENDEE],
        resources=[_ROOM],
        location="HQ",
    )
    assert created.get("ResponseClass") == "Success"
    item_id = _created_item_id(created)

    (got,) = await organizer.get_item(item_id, shape="AllProperties")
    assert got.get("ResponseClass") == "Success"
    calendar = _calendar_item(got)
    # The scheduled room round-trips as Resources[0] (R191), the attendee as a
    # RequiredAttendee — the room is NOT folded into the attendee lists.
    assert _attendee_addresses(calendar, "Resources") == [_ROOM]
    assert _attendee_addresses(calendar, "RequiredAttendees") == [_ATTENDEE]


# --------------------------------------------------------------------------- #
# S01_TC02/TC08 — the room books itself and replies ACCEPTED to the organizer
# --------------------------------------------------------------------------- #


async def test_room_books_and_accepts_over_ews(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, _ORGANIZER)
    room = _client(client, _ROOM)

    (created,) = await organizer.create_calendar_meeting(
        "Planning",
        "2026-09-02T15:00:00Z",
        "2026-09-02T16:00:00Z",
        resources=[_ROOM],
    )
    assert created.get("ResponseClass") == "Success"

    # The room booked the meeting on its own Calendar (an IPM.Appointment).
    room_calendar = await room.find_item("calendar")
    assert "IPM.Appointment" in _find_classes(room_calendar)

    # The organizer received the room's positive (ACCEPTED) meeting response.
    org_inbox = await organizer.find_item("inbox")
    assert "IPM.Schedule.Meeting.Resp.Pos" in _find_classes(org_inbox)


async def test_room_declines_overlapping_booking_over_ews(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, _ORGANIZER)
    room = _client(client, _ROOM)

    (first,) = await organizer.create_calendar_meeting(
        "First hold",
        "2026-09-03T15:00:00Z",
        "2026-09-03T16:00:00Z",
        resources=[_ROOM],
    )
    assert first.get("ResponseClass") == "Success"
    (second,) = await organizer.create_calendar_meeting(
        "Clashing hold",
        "2026-09-03T15:30:00Z",
        "2026-09-03T16:30:00Z",
        resources=[_ROOM],
    )
    assert second.get("ResponseClass") == "Success"

    # The room's Calendar holds exactly one booking (the first meeting).
    room_calendar = await room.find_item("calendar")
    assert _find_classes(room_calendar).count("IPM.Appointment") == 1

    # The organizer received one accept and one decline.
    org_inbox = _find_classes(await organizer.find_item("inbox"))
    assert org_inbox.count("IPM.Schedule.Meeting.Resp.Pos") == 1
    assert org_inbox.count("IPM.Schedule.Meeting.Resp.Neg") == 1
