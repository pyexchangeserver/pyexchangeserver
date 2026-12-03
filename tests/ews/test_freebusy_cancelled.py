"""A CANCELLED meeting blocks no time.

The organizer's cancelled copy (``MeetingStatus`` 5) and an attendee's copy of a received
cancellation (7) both stay on the calendar until the user removes them, but neither is an
engagement: neither is a free/busy row. One engine serves EWS GetUserAvailability and EAS
ResolveRecipients (the EAS half is in ``tests/eas/test_eas_resolve_recipients.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

WINDOW = ("2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _seed(
    factory: sessionmaker[Session],
    owner: str,
    start: str,
    end: str,
    *,
    meeting_status: str | None = None,
) -> None:
    props = {
        "eas:Calendar:StartTime": start,
        "eas:Calendar:EndTime": end,
        "eas:Calendar:BusyStatus": "2",
    }
    if meeting_status is not None:
        props["eas:Calendar:MeetingStatus"] = meeting_status
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == owner)
        )
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Sync",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )


def _view(response: Element) -> Element:
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    return view


async def test_k29_the_organizers_cancelled_copy_blocks_no_time(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "alice@example.com", "20260801T100000Z", "20260801T110000Z", meeting_status="5")
    _seed(factory, "alice@example.com", "20260801T140000Z", "20260801T150000Z")
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view="FreeBusyMerged", interval=60
    )
    events = _view(response).findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}")
    assert [e.findtext(_t("StartTime")) for e in events] == ["2026-08-01T14:00:00Z"]
    merged = _view(response).findtext(_t("MergedFreeBusy")) or ""
    assert merged == "".join("2" if i == 14 else "0" for i in range(24))


async def test_k29_an_attendees_received_cancellation_blocks_no_time(ews: Fixture) -> None:
    """MeetingStatus 7 = meeting + received + cancelled: what a delivered CANCEL leaves."""
    factory, client = ews
    _seed(factory, "bob@example.com", "20260801T100000Z", "20260801T110000Z", meeting_status="7")
    (response,) = await _alice(client).get_user_availability(
        "bob@example.com", start=WINDOW[0], end=WINDOW[1], view="FreeBusyMerged", interval=60
    )
    assert _view(response).findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}") == []
    assert set(_view(response).findtext(_t("MergedFreeBusy")) or "") == {"0"}


async def test_k29_a_live_meeting_still_blocks(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "bob@example.com", "20260801T100000Z", "20260801T110000Z", meeting_status="3")
    (response,) = await _alice(client).get_user_availability(
        "bob@example.com", start=WINDOW[0], end=WINDOW[1]
    )
    assert len(_view(response).findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}")) == 1


async def test_k29_cancelling_a_meeting_over_ews_frees_the_slot(ews: Fixture) -> None:
    """End to end: the organizer creates a meeting, sees herself busy, cancels it (the item stays
    on her calendar as cancelled), and the slot reads free."""
    _factory, client = ews
    c = _alice(client)
    (created,) = await c.create_calendar_meeting(
        "Offsite",
        "2026-08-01T10:00:00Z",
        "2026-08-01T11:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendOnlyToAll",
    )
    item = created.find(f"{_m('Items')}/{_t('CalendarItem')}/{_t('ItemId')}")
    assert item is not None
    item_id = item.get("Id")
    assert item_id
    (busy,) = await c.get_user_availability("alice@example.com", start=WINDOW[0], end=WINDOW[1])
    assert len(_view(busy).findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}")) == 1

    await c.cancel_calendar_item(item_id)

    (free,) = await c.get_user_availability("alice@example.com", start=WINDOW[0], end=WINDOW[1])
    assert _view(free).findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}") == []
