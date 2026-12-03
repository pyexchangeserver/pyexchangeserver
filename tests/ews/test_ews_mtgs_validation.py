"""[MS-OXWSMTGS] validation codes: calendar window, MessageDisposition on response objects.

A calendar window that ends before it starts
(``ErrorCalendarEndDateIsEarlierThanStartDate``) or lasts over five years
(``ErrorCalendarDurationIsTooLong``), on create and on update, and a meeting response object with no
``MessageDisposition`` (``ErrorMessageDispositionRequired``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews import fieldmaps
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'r6i.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _created(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    item = next(iter(items), None)
    assert item is not None, "no item in <m:Items>"
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _count_items(factory: sessionmaker[Session], role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.special_role == role.value)
            )
            or 0
        )


# --------------------------------------------------------------------------- #
# [MS-OXWSMTGS] validation codes
# --------------------------------------------------------------------------- #


def test_calendar_window_error_rules() -> None:
    check = fieldmaps.calendar_window_error
    assert check("20261101T100000Z", "20261101T110000Z") is None
    assert check("20261101T100000Z", "20261101T100000Z") is None  # zero-length is allowed
    assert check("20261101T100000Z", "20261101T095900Z") == (
        "ErrorCalendarEndDateIsEarlierThanStartDate"
    )
    assert check("20261101T100000Z", "20311101T100000Z") is None  # exactly five years
    assert check("20261101T100000Z", "20311101T100001Z") == "ErrorCalendarDurationIsTooLong"
    assert check("20240229T100000Z", "20290228T100000Z") is None  # leap-day start
    assert check("20240229T100000Z", "20290228T100001Z") == "ErrorCalendarDurationIsTooLong"
    assert check(None, "20261101T100000Z") is None
    assert check("20261101T100000Z", None) is None
    assert check("garbage", "20261101T100000Z") is None


def _appointment(start: str, end: str) -> str:
    return f"<t:Subject>Window</t:Subject><t:Start>{start}</t:Start><t:End>{end}</t:End>"


async def test_create_calendar_item_window_codes(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)

    (inverted,) = await ews_client.create_pim_item(
        "CalendarItem", _appointment("2026-11-02T10:00:00Z", "2026-11-02T09:00:00Z")
    )
    assert _code(inverted) == "ErrorCalendarEndDateIsEarlierThanStartDate"

    (too_long,) = await ews_client.create_pim_item(
        "CalendarItem", _appointment("2026-11-02T10:00:00Z", "2032-11-02T10:00:00Z")
    )
    assert _code(too_long) == "ErrorCalendarDurationIsTooLong"
    assert _count_items(factory, SpecialFolder.CALENDAR) == 0

    for start, end in (
        ("2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z"),
        ("2026-11-02T10:00:00Z", "2026-11-02T10:00:00Z"),
        ("2026-11-02T00:00:00Z", "2026-11-03T00:00:00Z"),
    ):
        (ok,) = await ews_client.create_pim_item("CalendarItem", _appointment(start, end))
        assert ok.get("ResponseClass") == "Success", (start, end, _code(ok))


async def test_update_calendar_item_window_codes(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item(
        "CalendarItem", _appointment("2026-11-02T10:00:00Z", "2026-11-02T11:00:00Z")
    )
    item_id = _item_id(_created(created))

    def end_only(value: str) -> dict[str, str]:
        return {"calendar:End": f"<t:End>{value}</t:End>"}

    (early,) = await ews_client.update_item(
        item_id, {}, set_xml=end_only("2026-11-02T09:59:00Z"), change_key=None
    )
    assert _code(early) == "ErrorCalendarEndDateIsEarlierThanStartDate"
    (long,) = await ews_client.update_item(
        item_id, {}, set_xml=end_only("2032-11-02T10:00:00Z"), change_key=None
    )
    assert _code(long) == "ErrorCalendarDurationIsTooLong"

    # A reschedule sets both ends: judged on the window it leaves, in any directive order.
    (moved,) = await ews_client.update_item(
        item_id,
        {},
        set_xml={
            "calendar:Start": "<t:Start>2026-12-01T10:00:00Z</t:Start>",
            "calendar:End": "<t:End>2026-12-01T11:00:00Z</t:End>",
        },
        change_key=None,
    )
    assert _code(moved) == "NoError"

    # An edit that leaves the window alone is never judged on it.
    (retitled,) = await ews_client.update_item(item_id, {"item:Subject": "Renamed"})
    assert _code(retitled) == "NoError"


async def test_response_objects_need_a_message_disposition(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _make_client(client)

    def accept(attribute: str) -> str:
        return (
            f"<m:CreateItem{attribute}><m:Items><t:{{}}><t:ReferenceItemId Id='nope'/>"
            "</t:{}></m:Items></m:CreateItem>"
        )

    for element in ("AcceptItem", "TentativelyAcceptItem", "DeclineItem", "CancelCalendarItem"):
        body = accept("").replace("{}", element)
        response = await ews_client.call(body)
        (without,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
        assert _code(without) == "ErrorMessageDispositionRequired", element

        body = accept(' MessageDisposition="SendAndSaveCopy"').replace("{}", element)
        response = await ews_client.call(body)
        (with_it,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
        # Past the gate: the reference id ("nope") is made up -- not an id at all, so it is
        # ErrorInvalidIdMalformed (this said ErrorItemNotFound, which is a well-formed id of
        # something that is gone).
        assert _code(with_it) == "ErrorInvalidIdMalformed", element
