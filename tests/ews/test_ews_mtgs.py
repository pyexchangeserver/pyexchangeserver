"""EWS meeting-suite (MS-OXWSMTGS) interop mirror.

Mirrors the three own-mailbox MS-OXWSMTGS cases enabled in ``interop-ews.yml``
(the ``MTGS_TESTS`` gate): S03_TC01 (CopySingleCalendar), S04_TC01
(MoveSingleCalendar) and S05_TC01 (GetMultipleCalendarItems). Each drives the
real SOAP handlers over the in-process EwsClient, creating a personal
appointment (a t:CalendarItem with a client UID + Subject, no attendees,
SendToNone) the way TestSuiteBase.CreateSingleCalendarItem does — so it rides
only the CORE-proven CreateItem/CopyItem/MoveItem/GetItem/DeleteItem calendar
paths plus FindItem and the calendar UID round-trip (stored on create, echoed by
GetItem; TestSuiteBase.GetSpecifiedItem matches the found item by t:UID). The
suite's attendee-delivery, room-resource, recurrence, permission and rich-field
cases stay out.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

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

_ORGANIZER = "msoxwsmtgs_user01@pyexchange.test"
_SUBJECT = "Meeting subject"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ORGANIZER, "pw", display_name="Organizer One")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=_ORGANIZER, password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _created_item_id(message: Element) -> str:
    """The opaque ItemId Id of a Create/Copy response's single t:* item."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    assert opaque
    return opaque


def _calendar_items(container: Element | None) -> list[tuple[str, str]]:
    """(ItemId Id, UID) for each t:CalendarItem directly under ``container``."""
    result: list[tuple[str, str]] = []
    for item in container if container is not None else ():
        if item.tag != _t("CalendarItem"):
            continue
        item_id = item.find(_t("ItemId"))
        uid = item.find(_t("UID"))
        assert item_id is not None and item_id.get("Id"), "calendar item without ItemId"
        assert uid is not None and uid.text, "calendar item without UID"
        result.append((item_id.get("Id", ""), uid.text or ""))
    return result


def _found_calendar_items(message: Element) -> list[tuple[str, str]]:
    """(ItemId, UID) pairs from a FindItem response's m:RootFolder/t:Items."""
    root = message.find(_m("RootFolder"))
    assert root is not None, "missing <m:RootFolder>"
    return _calendar_items(root.find(_t("Items")))


async def _create_appointment(c: EwsClient) -> tuple[str, str]:
    """CreateItem a personal appointment into Calendar; return (ItemId, UID)."""
    uid = str(uuid.uuid4())
    fields = f"<t:UID>{escape(uid)}</t:UID><t:Subject>{escape(_SUBJECT)}</t:Subject>"
    (created,) = await c.create_pim_item("CalendarItem", fields)
    assert created.get("ResponseClass") == "Success"
    assert _response_code(created) == "NoError"
    return _created_item_id(created), uid


async def _get_calendar_uid(c: EwsClient, item_id: str) -> str:
    """GetItem an id and return its t:CalendarItem UID (the suite's UID match)."""
    (got,) = await c.get_item(item_id, shape="AllProperties")
    assert got.get("ResponseClass") == "Success"
    (_id, uid) = _calendar_items(got.find(_m("Items")))[0]
    return uid


# --------------------------------------------------------------------------- #
# S03_TC01 — CopySingleCalendar: copy to Drafts, source retained in Calendar
# --------------------------------------------------------------------------- #


async def test_mtgs_s03_tc01_copy_single_calendar(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    source_id, uid = await _create_appointment(c)

    (copied,) = await c.copy_item(source_id, to_folder="drafts")
    assert copied.get("ResponseClass") == "Success"
    assert _response_code(copied) == "NoError"
    copy_id = _created_item_id(copied)
    assert copy_id != source_id  # a copy is a new item with its own ItemId

    # The copy is in Drafts and the source is still in Calendar — both resolve
    # through FindItem -> GetItem by UID, as SearchSingleItem does in each folder.
    (drafts,) = await c.find_item("drafts", shape="AllProperties")
    (calendar,) = await c.find_item("calendar", shape="AllProperties")
    drafts_ids = [i for i, u in _found_calendar_items(drafts) if u == uid]
    calendar_ids = [i for i, u in _found_calendar_items(calendar) if u == uid]
    assert len(drafts_ids) == 1, "the copy should be found in Drafts by UID"
    assert len(calendar_ids) == 1, "the source should remain in Calendar"
    assert await _get_calendar_uid(c, drafts_ids[0]) == uid
    assert await _get_calendar_uid(c, calendar_ids[0]) == uid


# --------------------------------------------------------------------------- #
# S04_TC01 — MoveSingleCalendar: move to Inbox, gone from Calendar
# --------------------------------------------------------------------------- #


async def test_mtgs_s04_tc01_move_single_calendar(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)
    source_id, uid = await _create_appointment(c)

    (moved,) = await c.move_item(source_id, to_folder="inbox")
    assert moved.get("ResponseClass") == "Success"
    assert _response_code(moved) == "NoError"

    # The item is in Inbox and no longer in Calendar — SearchSingleItem(inbox)
    # finds it; SearchDeletedSingleItem(calendar) sees an empty <t:Items/>.
    (inbox,) = await c.find_item("inbox", shape="AllProperties")
    (calendar,) = await c.find_item("calendar", shape="AllProperties")
    inbox_ids = [i for i, u in _found_calendar_items(inbox) if u == uid]
    assert len(inbox_ids) == 1, "the moved item should be found in Inbox by UID"
    assert _found_calendar_items(calendar) == [], "Calendar should be empty after the move"
    assert await _get_calendar_uid(c, inbox_ids[0]) == uid


# --------------------------------------------------------------------------- #
# S05_TC01 — GetMultipleCalendarItems: create 2 (one request), get 2, delete 2
# --------------------------------------------------------------------------- #


async def test_mtgs_s05_tc01_get_multiple_calendar_items(ews: Fixture) -> None:
    _factory, client = ews
    c = _make_client(client)

    uid1, uid2 = str(uuid.uuid4()), str(uuid.uuid4())
    body = (
        "<m:CreateItem>"
        "<m:Items>"
        f"<t:CalendarItem><t:UID>{escape(uid1)}</t:UID>"
        f"<t:Subject>{escape(_SUBJECT)} 1</t:Subject></t:CalendarItem>"
        f"<t:CalendarItem><t:UID>{escape(uid2)}</t:UID>"
        f"<t:Subject>{escape(_SUBJECT)} 2</t:Subject></t:CalendarItem>"
        "</m:Items>"
        "</m:CreateItem>"
    )
    response = await c.call(body)
    created = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert len(created) == 2, "a 2-item CreateItem should return 2 response messages"
    ids = [_created_item_id(message) for message in created]

    # GetItem the two ids in one request -> two calendar items back.
    got = await c.get_item(*ids, shape="AllProperties")
    assert len(got) == 2
    got_uids = {uid for message in got for _id, uid in _calendar_items(message.find(_m("Items")))}
    assert got_uids == {uid1, uid2}

    # DeleteItem the two ids in one request -> two Success messages.
    deleted = await c.delete_item(
        *ids, delete_type="HardDelete", send_meeting_cancellations="SendToNone"
    )
    assert len(deleted) == 2
    for message in deleted:
        assert message.get("ResponseClass") == "Success"
        assert _response_code(message) == "NoError"
