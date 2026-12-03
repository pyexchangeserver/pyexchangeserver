"""MTGS attendee-delivery lifecycle (Phase 5 case-widening).

The multi-user meeting flow the MS-OXWSMTGS S01 cases exercise, built up locally
before the Interop gate: an organizer creates a meeting with an attendee ->
the attendee's Inbox receives the MeetingRequest and the organizer's Sent Items
holds a copy -> the attendee accepts -> the organizer's Inbox receives the
MeetingResponse. Two mailboxes, driven over real SOAP.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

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


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'mtgs.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "organizer@example.com", "pw", display_name="Olivia Organizer")
        create_user(session, "attendee@example.com", "pw", display_name="Andy Attendee")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _client(client: TestClient, address: str) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _find_by_class(messages: list, item_class: str) -> tuple[str, str] | None:
    """(ItemId, ItemClass) of the first found item whose ItemClass starts with
    ``item_class``, across FindItem response messages."""
    for message in messages:
        root = message.find(_m("RootFolder"))
        items = root.find(_t("Items")) if root is not None else None
        for item in items if items is not None else ():
            cls = item.find(_t("ItemClass"))
            item_id = item.find(_t("ItemId"))
            if (
                cls is not None
                and cls.text
                and cls.text.startswith(item_class)
                and item_id is not None
            ):
                return item_id.get("Id", ""), cls.text
    return None


async def test_meeting_request_delivered_accepted_and_answered(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, "organizer@example.com")
    attendee = _client(client, "attendee@example.com")

    # 1. Organizer creates a meeting inviting the attendee.
    (created,) = await organizer.create_calendar_meeting(
        "Project sync",
        "2026-08-01T15:00:00Z",
        "2026-08-01T16:00:00Z",
        required=["attendee@example.com"],
        location="Room A",
    )
    assert created.get("ResponseClass") == "Success"

    # The organizer keeps the appointment in the Calendar and a MeetingRequest in Sent Items.
    org_calendar = await organizer.find_item("calendar")
    assert _find_by_class(org_calendar, "IPM.Appointment") is not None
    org_sent = await organizer.find_item("sentitems")
    assert _find_by_class(org_sent, "IPM.Schedule.Meeting.Request") is not None

    # 2. The attendee's Inbox received the MeetingRequest.
    att_inbox = await attendee.find_item("inbox")
    request = _find_by_class(att_inbox, "IPM.Schedule.Meeting.Request")
    assert request is not None, "attendee did not receive the meeting request"
    request_id = request[0]

    # 3. The attendee accepts.
    (accepted,) = await attendee.accept_item(request_id)
    assert accepted.get("ResponseClass") == "Success"

    # 4. The organizer's Inbox received the positive MeetingResponse.
    org_inbox = await organizer.find_item("inbox")
    response = _find_by_class(org_inbox, "IPM.Schedule.Meeting.Resp.Pos")
    assert response is not None, "organizer did not receive the acceptance response"


async def _create_and_receive(organizer: EwsClient, attendee: EwsClient) -> str:
    """Organizer invites the attendee; return the MeetingRequest's ItemId in the
    attendee's Inbox."""
    (created,) = await organizer.create_calendar_meeting(
        "Weekly",
        "2026-08-02T15:00:00Z",
        "2026-08-02T16:00:00Z",
        required=["attendee@example.com"],
    )
    assert created.get("ResponseClass") == "Success"
    inbox = await attendee.find_item("inbox")
    request = _find_by_class(inbox, "IPM.Schedule.Meeting.Request")
    assert request is not None
    return request[0]


async def test_meeting_decline_delivers_negative_response(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, "organizer@example.com")
    attendee = _client(client, "attendee@example.com")
    request_id = await _create_and_receive(organizer, attendee)
    (declined,) = await attendee.decline_item(request_id)
    assert declined.get("ResponseClass") == "Success"
    org_inbox = await organizer.find_item("inbox")
    assert _find_by_class(org_inbox, "IPM.Schedule.Meeting.Resp.Neg") is not None


async def test_meeting_tentative_delivers_tentative_response(ews: Fixture) -> None:
    _factory, client = ews
    organizer = _client(client, "organizer@example.com")
    attendee = _client(client, "attendee@example.com")
    request_id = await _create_and_receive(organizer, attendee)
    (tentative,) = await attendee.accept_item(request_id, tentative=True)
    assert tentative.get("ResponseClass") == "Success"
    org_inbox = await organizer.find_item("inbox")
    assert _find_by_class(org_inbox, "IPM.Schedule.Meeting.Resp.Tent") is not None
