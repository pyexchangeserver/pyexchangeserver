"""A recurrence that cannot be one is refused with its own code, never stored as another.

[MS-OXWSMTGS] 3.1.4.2: ErrorCalendarInvalidRecurrence -- "the internal structure of the objects
that represent the recurrence is invalid" -- and ErrorCalendarInvalidDayForWeeklyRecurrence for a
weekly pattern's days. An Interval of 0 (or "x") used to be read as 1: the client's pattern was
stored as a different series and answered Success.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"

_RANGE = (
    "<t:NumberedRecurrence><t:StartDate>2026-10-20Z</t:StartDate>"
    "<t:NumberOfOccurrences>{count}</t:NumberOfOccurrences></t:NumberedRecurrence>"
)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'recurrence.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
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


def _pattern(name: str, body: str) -> str:
    return f"<t:{name}>{body}</t:{name}>"


def _recurrence(pattern: str, count: int = 5, range_xml: str | None = None) -> str:
    return f"<t:Recurrence>{pattern}{range_xml or _RANGE.format(count=count)}</t:Recurrence>"


def _event(recurrence: str) -> str:
    return (
        "<t:Subject>Series</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start>"
        f"<t:End>2026-10-20T11:00:00Z</t:End>{recurrence}"
    )


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _count(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return len(
            session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        )


_DAILY = "DailyRecurrence"
_WEEKLY = "WeeklyRecurrence"
_MONTHLY = "AbsoluteMonthlyRecurrence"
_RELATIVE_MONTHLY = "RelativeMonthlyRecurrence"
_YEARLY = "AbsoluteYearlyRecurrence"
_RELATIVE_YEARLY = "RelativeYearlyRecurrence"


@pytest.mark.parametrize(
    ("pattern", "code"),
    [
        # An Interval that is not a whole number from 1 up to the pattern's limit
        (_pattern(_DAILY, "<t:Interval>0</t:Interval>"), "ErrorCalendarInvalidRecurrence"),
        (_pattern(_DAILY, "<t:Interval>-2</t:Interval>"), "ErrorCalendarInvalidRecurrence"),
        (_pattern(_DAILY, "<t:Interval>1000</t:Interval>"), "ErrorCalendarInvalidRecurrence"),
        (_pattern(_DAILY, "<t:Interval>x</t:Interval>"), "ErrorCalendarInvalidRecurrence"),
        (_pattern(_DAILY, "<t:Interval></t:Interval>"), "ErrorCalendarInvalidRecurrence"),
        (
            _pattern(_WEEKLY, "<t:Interval>100</t:Interval><t:DaysOfWeek>Monday</t:DaysOfWeek>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(_MONTHLY, "<t:Interval>100</t:Interval><t:DayOfMonth>3</t:DayOfMonth>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        # The weekly pattern's days
        (
            _pattern(_WEEKLY, "<t:Interval>1</t:Interval><t:DaysOfWeek>Random</t:DaysOfWeek>"),
            "ErrorCalendarInvalidDayForWeeklyRecurrence",
        ),
        (
            _pattern(_WEEKLY, "<t:Interval>1</t:Interval><t:DaysOfWeek>Weekday</t:DaysOfWeek>"),
            "ErrorCalendarInvalidDayForWeeklyRecurrence",
        ),
        (
            _pattern(_WEEKLY, "<t:Interval>1</t:Interval><t:DaysOfWeek>Monday Day</t:DaysOfWeek>"),
            "ErrorCalendarInvalidDayForWeeklyRecurrence",
        ),
        (
            _pattern(_WEEKLY, "<t:Interval>1</t:Interval>"),
            "ErrorCalendarInvalidDayForWeeklyRecurrence",
        ),
        # A day that is not on the calendar
        (
            _pattern(_MONTHLY, "<t:Interval>1</t:Interval><t:DayOfMonth>0</t:DayOfMonth>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(_MONTHLY, "<t:Interval>1</t:Interval><t:DayOfMonth>32</t:DayOfMonth>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(_YEARLY, "<t:DayOfMonth>30</t:DayOfMonth><t:Month>February</t:Month>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(_YEARLY, "<t:DayOfMonth>5</t:DayOfMonth><t:Month>Smarch</t:Month>"),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(
                _RELATIVE_MONTHLY,
                "<t:Interval>1</t:Interval><t:DaysOfWeek>Funday</t:DaysOfWeek>"
                "<t:DayOfWeekIndex>First</t:DayOfWeekIndex>",
            ),
            "ErrorCalendarInvalidRecurrence",
        ),
        (
            _pattern(
                _RELATIVE_YEARLY,
                "<t:DaysOfWeek>Monday</t:DaysOfWeek><t:DayOfWeekIndex>Fifth</t:DayOfWeekIndex>"
                "<t:Month>May</t:Month>",
            ),
            "ErrorCalendarInvalidRecurrence",
        ),
    ],
)
async def test_a_create_with_a_pattern_that_cannot_be_one_is_refused_and_stores_nothing(
    ews: Fixture, pattern: str, code: str
) -> None:
    factory, client = ews

    (created,) = await EwsClient(client, username=ALICE, password="pw").create_pim_item(
        "CalendarItem", _event(_recurrence(pattern))
    )

    assert created.get("ResponseClass") == "Error"
    assert _code(created) == code
    assert _count(factory) == 0


@pytest.mark.parametrize("count", ["0", "1000", "-1", "many"])
async def test_a_numbered_range_counts_one_to_999(ews: Fixture, count: str) -> None:
    factory, client = ews

    (created,) = await EwsClient(client, username=ALICE, password="pw").create_pim_item(
        "CalendarItem",
        _event(
            _recurrence(
                _pattern(_DAILY, "<t:Interval>1</t:Interval>"), range_xml=_RANGE.format(count=count)
            )
        ),
    )

    assert _code(created) == "ErrorCalendarInvalidRecurrence"
    assert _count(factory) == 0


async def test_a_recurrence_without_a_pattern_is_invalid(ews: Fixture) -> None:
    factory, client = ews

    (created,) = await EwsClient(client, username=ALICE, password="pw").create_pim_item(
        "CalendarItem", _event(_recurrence("", 3))
    )

    assert _code(created) == "ErrorCalendarInvalidRecurrence"
    assert _count(factory) == 0


@pytest.mark.parametrize(
    "pattern",
    [
        _pattern(_DAILY, "<t:Interval>999</t:Interval>"),
        _pattern(_DAILY, "<t:Interval>1</t:Interval>"),
        _pattern(_WEEKLY, "<t:Interval>99</t:Interval><t:DaysOfWeek>Monday Friday</t:DaysOfWeek>"),
        _pattern(_MONTHLY, "<t:Interval>99</t:Interval><t:DayOfMonth>31</t:DayOfMonth>"),
        _pattern(_YEARLY, "<t:DayOfMonth>29</t:DayOfMonth><t:Month>February</t:Month>"),
        _pattern(
            _RELATIVE_MONTHLY,
            "<t:Interval>2</t:Interval><t:DaysOfWeek>Tuesday</t:DaysOfWeek>"
            "<t:DayOfWeekIndex>Last</t:DayOfWeekIndex>",
        ),
        _pattern(
            _RELATIVE_YEARLY,
            "<t:DaysOfWeek>Weekday</t:DaysOfWeek><t:DayOfWeekIndex>First</t:DayOfWeekIndex>"
            "<t:Month>May</t:Month>",
        ),
    ],
)
async def test_the_limits_themselves_are_fine(ews: Fixture, pattern: str) -> None:
    factory, client = ews

    (created,) = await EwsClient(client, username=ALICE, password="pw").create_pim_item(
        "CalendarItem", _event(_recurrence(pattern, 999))
    )

    assert created.get("ResponseClass") == "Success", _code(created)
    assert _count(factory) == 1


async def test_an_interval_left_out_is_the_default_of_one(ews: Fixture) -> None:
    """Absent is not zero: a client that omits the Interval means every one."""
    factory, client = ews
    ews_client = EwsClient(client, username=ALICE, password="pw")

    (created,) = await ews_client.create_pim_item(
        "CalendarItem", _event(_recurrence(_pattern(_DAILY, "")))
    )

    assert created.get("ResponseClass") == "Success"
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    (got,) = await ews_client.get_item(node.get("Id") or "")
    assert got.findtext(f".//{_t('Recurrence')}/{_t(_DAILY)}/{_t('Interval')}") == "1"


async def test_update_item_refuses_a_bad_recurrence_and_keeps_the_series(ews: Fixture) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username=ALICE, password="pw")
    (created,) = await ews_client.create_pim_item(
        "CalendarItem",
        _event(_recurrence(_pattern(_DAILY, "<t:Interval>3</t:Interval>"))),
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    item_id = node.get("Id") or ""

    (updated,) = await ews_client.update_item(
        item_id,
        {},
        set_xml={
            "calendar:Recurrence": _recurrence(_pattern(_DAILY, "<t:Interval>0</t:Interval>"))
        },
    )
    assert updated.get("ResponseClass") == "Error"
    assert _code(updated) == "ErrorCalendarInvalidRecurrence"

    (weekly,) = await ews_client.update_item(
        item_id,
        {},
        set_xml={
            "calendar:Recurrence": _recurrence(
                _pattern(_WEEKLY, "<t:Interval>1</t:Interval><t:DaysOfWeek>Random</t:DaysOfWeek>")
            )
        },
    )
    assert _code(weekly) == "ErrorCalendarInvalidDayForWeeklyRecurrence"

    (got,) = await ews_client.get_item(item_id)
    assert got.findtext(f".//{_t('Recurrence')}/{_t(_DAILY)}/{_t('Interval')}") == "3"  # untouched

    (fixed,) = await ews_client.update_item(
        item_id,
        {},
        set_xml={
            "calendar:Recurrence": _recurrence(_pattern(_DAILY, "<t:Interval>2</t:Interval>"))
        },
    )
    assert fixed.get("ResponseClass") == "Success"


async def test_a_task_recurrence_is_held_to_the_same_limits(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = EwsClient(client, username=ALICE, password="pw")

    (created,) = await ews_client.create_pim_item(
        "Task",
        "<t:Subject>Water</t:Subject><t:Recurrence><t:DailyRecurrence><t:Interval>0</t:Interval>"
        "</t:DailyRecurrence><t:NoEndRecurrence><t:StartDate>2026-10-20Z</t:StartDate>"
        "</t:NoEndRecurrence></t:Recurrence>",
    )

    assert created.get("ResponseClass") == "Error"
    assert _code(created) == "ErrorCalendarInvalidRecurrence"

    (regenerating,) = await ews_client.create_pim_item(
        "Task",
        "<t:Subject>Water</t:Subject><t:Recurrence><t:DailyRegeneration><t:Interval>1000"
        "</t:Interval></t:DailyRegeneration><t:NoEndRecurrence><t:StartDate>2026-10-20Z"
        "</t:StartDate></t:NoEndRecurrence></t:Recurrence>",
    )
    assert _code(regenerating) == "ErrorCalendarInvalidRecurrence"
