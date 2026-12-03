"""A recurring CalendarItem created with a Recurrence and no Start/End.

The MS-OXWSCORE meeting cases (S05_TC17/18/22) create a series from a
Recurrence alone and then address its first occurrence. Without a Start the series had no first
occurrence to serve, so the first GetItem had no FirstOccurrence: a recurring appointment with no
Start begins on the day its range starts, at midnight, and lasts no time. An item that names its
own Start/End is untouched.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'series.db'}")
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


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _text(parent: Element, path: str) -> str:
    node = parent.find(path)
    assert node is not None and node.text is not None, path
    return node.text


_DAILY = "<t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
_RANGES = {
    "numbered": (
        "<t:NumberedRecurrence><t:StartDate>{date}</t:StartDate>"
        "<t:NumberOfOccurrences>5</t:NumberOfOccurrences></t:NumberedRecurrence>"
    ),
    "end date": (
        "<t:EndDateRecurrence><t:StartDate>{date}</t:StartDate>"
        "<t:EndDate>2026-10-17Z</t:EndDate></t:EndDateRecurrence>"
    ),
    "no end": "<t:NoEndRecurrence><t:StartDate>{date}</t:StartDate></t:NoEndRecurrence>",
}


@pytest.mark.parametrize("date", ["2026-10-13", "2026-10-13Z", "2026-10-13+02:00"])
@pytest.mark.parametrize("range_kind", sorted(_RANGES))
async def test_a_series_without_a_start_begins_on_its_range_start(
    ews: Fixture, range_kind: str, date: str
) -> None:
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    recurrence = f"<t:Recurrence>{_DAILY}{_RANGES[range_kind].format(date=date)}</t:Recurrence>"
    (created,) = await ews_client.create_pim_item(
        "CalendarItem", f"<t:Subject>Series</t:Subject>{recurrence}"
    )
    assert created.get("ResponseClass") == "Success"
    master_id = created.find(f".//{_t('ItemId')}")
    assert master_id is not None

    (fetched,) = await ews_client.get_item(master_id.get("Id") or "", shape="AllProperties")
    calendar = fetched.find(f".//{_t('CalendarItem')}")
    assert calendar is not None
    assert _text(calendar, _t("Start")) == "2026-10-13T00:00:00Z"
    assert _text(calendar, _t("End")) == "2026-10-13T00:00:00Z"
    assert _text(calendar, _t("CalendarItemType")) == "RecurringMaster"
    first = calendar.find(_t("FirstOccurrence"))
    assert first is not None and _text(first, _t("Start")) == "2026-10-13T00:00:00Z"

    # The first occurrence is addressable the way the interop cases do it.
    response = await ews_client.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape><m:ItemIds>"
        f"<t:OccurrenceItemId RecurringMasterId={quoteattr(master_id.get('Id') or '')} "
        'InstanceIndex="1"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    assert message.get("ResponseClass") == "Success"
    occurrence = message.find(f".//{_t('CalendarItem')}")
    assert occurrence is not None and _text(occurrence, _t("CalendarItemType")) == "Occurrence"


async def test_a_series_that_names_its_start_keeps_it(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    (created,) = await ews_client.create_pim_item(
        "CalendarItem",
        "<t:Subject>Series</t:Subject><t:Start>2026-10-13T09:00:00Z</t:Start>"
        "<t:End>2026-10-13T10:00:00Z</t:End>"
        f"<t:Recurrence>{_DAILY}{_RANGES['numbered'].format(date='2026-10-13Z')}</t:Recurrence>",
    )
    item_id = created.find(f".//{_t('ItemId')}")
    assert item_id is not None
    (fetched,) = await ews_client.get_item(item_id.get("Id") or "", shape="AllProperties")
    calendar = fetched.find(f".//{_t('CalendarItem')}")
    assert calendar is not None
    assert _text(calendar, _t("Start")) == "2026-10-13T09:00:00Z"
    assert _text(calendar, _t("End")) == "2026-10-13T10:00:00Z"
