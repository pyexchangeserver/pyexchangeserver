"""Shared helpers for the B14 meeting-fidelity tests.

Two local mailboxes (an organizer and an attendee) behind one in-process EWS app, raw
``t:CalendarItem`` bodies in the XSD order, and finders that go FindItem -> GetItem the way the
MS-OXWSMTGS test suite does. Responses are validated against the XSDs by the suite's conftest.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)

ORG = "organizer@example.com"
ATT = "attendee@example.com"
BOSS = "boss@example.com"
ROOM = "room1@example.com"

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def duo(tmp_path: Path) -> AsyncIterator[Fixture]:
    """An organizer, an attendee, a second attendee and a room, behind one EWS app."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b14.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ORG, "pw", display_name="Olivia Organizer")
        create_user(session, ATT, "pw", display_name="Andy Attendee")
        create_user(session, BOSS, "pw", display_name="Bea Boss")
        create_user(session, ROOM, "pw", display_name="Room One", mailbox_type="Room")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def ews_as(client: TestClient, address: str, version: str = "Exchange2013_SP1") -> EwsClient:
    return EwsClient(client, username=address, password="pw", version=version)


def _attendees(tag: str, addresses: Sequence[str]) -> str:
    boxes = "".join(
        f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
        for a in addresses
    )
    return f"<t:{tag}>{boxes}</t:{tag}>"


def cal_xml(
    *,
    subject: str = "Planning",
    uid: str | None = None,
    start: str = "2026-11-02T10:00:00Z",
    end: str = "2026-11-02T11:00:00Z",
    all_day: bool | None = None,
    legacy: str | None = None,
    location: str | None = None,
    when: str | None = None,
    resp_req: bool | None = None,
    required: Sequence[str] = (),
    optional: Sequence[str] = (),
    resources: Sequence[str] = (),
    recurrence: str | None = None,
    conference: int | None = None,
    allow_new_time: bool | None = None,
    online: bool | None = None,
    workspace: str | None = None,
    netshow: str | None = None,
    enhanced: str | None = None,
    zone: str | None = None,
) -> str:
    """A ``t:CalendarItem`` in the CalendarItemType sequence order (see the XSD)."""

    def b(value: bool) -> str:
        return "true" if value else "false"

    parts = [f"<t:Subject>{escape(subject)}</t:Subject>"]
    if uid is not None:
        parts.append(f"<t:UID>{uid}</t:UID>")
    parts += [f"<t:Start>{start}</t:Start>", f"<t:End>{end}</t:End>"]
    if all_day is not None:
        parts.append(f"<t:IsAllDayEvent>{b(all_day)}</t:IsAllDayEvent>")
    if legacy is not None:
        parts.append(f"<t:LegacyFreeBusyStatus>{legacy}</t:LegacyFreeBusyStatus>")
    if location is not None:
        parts.append(f"<t:Location>{escape(location)}</t:Location>")
    if when is not None:
        parts.append(f"<t:When>{escape(when)}</t:When>")
    if resp_req is not None:
        parts.append(f"<t:IsResponseRequested>{b(resp_req)}</t:IsResponseRequested>")
    if required:
        parts.append(_attendees("RequiredAttendees", required))
    if optional:
        parts.append(_attendees("OptionalAttendees", optional))
    if resources:
        parts.append(_attendees("Resources", resources))
    if recurrence is not None:
        parts.append(recurrence)
    if zone is not None:
        parts.append(zone)
    if conference is not None:
        parts.append(f"<t:ConferenceType>{conference}</t:ConferenceType>")
    if allow_new_time is not None:
        parts.append(f"<t:AllowNewTimeProposal>{b(allow_new_time)}</t:AllowNewTimeProposal>")
    if online is not None:
        parts.append(f"<t:IsOnlineMeeting>{b(online)}</t:IsOnlineMeeting>")
    if workspace is not None:
        parts.append(f"<t:MeetingWorkspaceUrl>{escape(workspace)}</t:MeetingWorkspaceUrl>")
    if netshow is not None:
        parts.append(f"<t:NetShowUrl>{escape(netshow)}</t:NetShowUrl>")
    if enhanced is not None:
        parts.append(enhanced)
    return "<t:CalendarItem>" + "".join(parts) + "</t:CalendarItem>"


async def create(
    client: EwsClient, item_xml: str, disposition: str = "SendOnlyToAll"
) -> tuple[Element, str]:
    """CreateItem of one calendar item; (the response message, the new ItemId)."""
    response = await client.call(
        f'<m:CreateItem SendMeetingInvitations="{disposition}">'
        f"<m:Items>{item_xml}</m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{m('ResponseMessages')}/{m('CreateItemResponseMessage')}")
    item_id = message.find(f".//{t('ItemId')}")
    return message, (item_id.get("Id", "") if item_id is not None else "")


async def get(
    client: EwsClient, item_id: str, shape: str = "AllProperties"
) -> tuple[Element, Element | None]:
    """GetItem; (the response message, its single item or None)."""
    (message,) = await client.get_item(item_id, shape=shape)
    items = message.find(m("Items"))
    return message, (next(iter(items), None) if items is not None else None)


async def folder_items(
    client: EwsClient, folder: str, item_class: str | None = None
) -> list[Element]:
    """Every item of ``folder`` (FindItem Default, in the order the server answers), each read
    back with GetItem AllProperties; ``item_class`` keeps those whose ItemClass starts with it."""
    found: list[Element] = []
    for message in await client.find_item(folder, shape="IdOnly"):
        root = message.find(m("RootFolder"))
        items = root.find(t("Items")) if root is not None else None
        for entry in items if items is not None else ():
            item_id = entry.find(t("ItemId"))
            assert item_id is not None
            _message, full = await get(client, item_id.get("Id", ""))
            if full is None:
                continue
            cls = full.findtext(t("ItemClass")) or ""
            if item_class is None or cls.startswith(item_class):
                found.append(full)
    return found


async def one(client: EwsClient, folder: str, item_class: str) -> Element:
    """The one item of that class in the folder (fails otherwise)."""
    matches = await folder_items(client, folder, item_class)
    assert len(matches) == 1, f"{len(matches)} {item_class} in {folder}"
    return matches[0]


def item_id_of(item: Element) -> str:
    node = item.find(t("ItemId"))
    assert node is not None
    return node.get("Id", "")


def first_item_id(message: Element) -> str:
    """The Id of the first ``t:ItemId`` anywhere under a response message."""
    node = message.find(f".//{t('ItemId')}")
    assert node is not None
    return node.get("Id", "")


def new_uid() -> str:
    return str(uuid.uuid4())


def deliver_imip(
    factory: sessionmaker[Session],
    to: str,
    *,
    method: str,
    uid: str,
    sender: str,
    attendees: Sequence[Party],
    organizer: Party,
    start: str = "20261102T100000Z",
    end: str = "20261102T110000Z",
    sequence: int = 0,
    summary: str = "Planning",
    dtstamp: str = "20261101T080000Z",
    recurrence_id: str | None = None,
    rrule: str | None = None,
    busy_status: int = 2,
    response_requested: bool = True,
) -> Item:
    """File an iMIP message ``sender`` mails to ``to`` (as SMTP delivery would); the stored item."""
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp=dtstamp,
        dtstart=start,
        dtend=end,
        summary=summary,
        organizer=organizer,
        attendees=list(attendees),
        method=method,
        sequence=sequence,
        recurrence_id=recurrence_id,
        rrule=rrule,
        busy_status=busy_status,
        response_requested=response_requested,
    )
    raw = build_meeting_email(
        organizer=Party(email=sender),
        attendees=[Party(email=to)],
        subject=summary,
        vcalendar=vcalendar,
        method=method,
    )
    with session_scope(factory) as session:
        user = user_by_address(session, to)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        session.flush()
        session.expunge(item)
        return item
