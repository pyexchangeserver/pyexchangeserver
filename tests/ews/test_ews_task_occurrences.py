"""A repeating task over EWS: the recurring-task icon and deleting one occurrence.

[MS-OXWSCORE] ``IconIndex`` is ``TaskRecur`` for a task that repeats,
and [MS-OXWSTASK] ``AffectedTaskOccurrences`` ``SpecifiedOccurrenceOnly`` on a DeleteItem deletes
just the current occurrence: the task stays, on the next occurrence's dates, with no finished copy
filed. The last occurrence (and a task that does not repeat) goes like ``AllOccurrences``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import taskstate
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'tasks.db'}")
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


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _task(occurrences: int | None) -> str:
    """A daily task from 13 July 2026, ``occurrences`` long (None: it does not repeat)."""
    dates = (
        "<t:Subject>Water the plants</t:Subject>"
        "<t:StartDate>2026-07-13T00:00:00Z</t:StartDate><t:DueDate>2026-07-13T00:00:00Z</t:DueDate>"
    )
    if occurrences is None:
        return dates
    return (
        f"{dates}<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-07-13Z</t:StartDate>"
        f"<t:NumberOfOccurrences>{occurrences}</t:NumberOfOccurrences></t:NumberedRecurrence>"
        "</t:Recurrence>"
    )


async def _create(ews_client: EwsClient, occurrences: int | None) -> str:
    (message,) = await ews_client.create_pim_item("Task", _task(occurrences))
    node = message.find(f".//{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


async def _delete(ews_client: EwsClient, item_id: str, affected: str | None) -> Element:
    attribute = f" AffectedTaskOccurrences={quoteattr(affected)}" if affected else ""
    response = await ews_client.call(
        f'<m:DeleteItem DeleteType="HardDelete"{attribute}>'
        f"<m:ItemIds><t:ItemId Id={quoteattr(item_id)}/></m:ItemIds></m:DeleteItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('DeleteItemResponseMessage')}")
    return message


async def _task_dates(ews_client: EwsClient, item_id: str) -> tuple[str, str] | None:
    """``(StartDate, DueDate)`` of the task, or None once it is gone."""
    (message,) = await ews_client.get_item(item_id, shape="AllProperties")
    if message.get("ResponseClass") != "Success":
        return None
    task = message.find(f".//{_t('Task')}")
    assert task is not None
    start, due = task.find(_t("StartDate")), task.find(_t("DueDate"))
    assert start is not None and due is not None
    return start.text or "", due.text or ""


def _tasks_in_folder(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.special_role == SpecialFolder.TASKS.value)
            )
            or 0
        )


def _icon(message: Element) -> str | None:
    node = message.find(f".//{_t('Task')}/{_t('IconIndex')}")
    return node.text if node is not None else None


async def test_a_repeating_task_wears_the_recurring_task_icon(ews: Fixture) -> None:
    """[MS-OXWSCORE] CORE S07_TC17: IconIndex is TaskRecur for a task that repeats; a task that
    does not repeat carries none (the schema default, Default, is what a client reads)."""
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    repeating = await _create(ews_client, 5)
    single = await _create(ews_client, None)

    (message,) = await ews_client.get_item(repeating, shape="AllProperties")
    assert _icon(message) == "TaskRecur"
    (message,) = await ews_client.get_item(single, shape="AllProperties")
    assert _icon(message) is None


async def test_deleting_one_occurrence_moves_the_task_on(ews: Fixture) -> None:
    """[MS-OXWSTASK] TASK S02_TC01: SpecifiedOccurrenceOnly leaves the task, one day on."""
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    item_id = await _create(ews_client, 3)

    message = await _delete(ews_client, item_id, "SpecifiedOccurrenceOnly")
    assert message.get("ResponseClass") == "Success"
    assert await _task_dates(ews_client, item_id) == (
        "2026-07-14T00:00:00Z",
        "2026-07-14T00:00:00Z",
    )
    assert _tasks_in_folder(factory) == 1, "the skipped occurrence is not filed as a finished task"

    # AllOccurrences (and an absent attribute) delete the task itself.
    assert (await _delete(ews_client, item_id, "AllOccurrences")).get("ResponseClass") == "Success"
    assert await _task_dates(ews_client, item_id) is None
    assert _tasks_in_folder(factory) == 0


async def test_deleting_the_last_occurrence_deletes_the_task(ews: Fixture) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    item_id = await _create(ews_client, 2)

    await _delete(ews_client, item_id, "SpecifiedOccurrenceOnly")
    assert await _task_dates(ews_client, item_id) is not None  # the second of two is left
    await _delete(ews_client, item_id, "SpecifiedOccurrenceOnly")
    assert await _task_dates(ews_client, item_id) is None
    assert _tasks_in_folder(factory) == 0


async def test_a_task_that_does_not_repeat_is_simply_deleted(ews: Fixture) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    item_id = await _create(ews_client, None)

    assert (await _delete(ews_client, item_id, "SpecifiedOccurrenceOnly")).get(
        "ResponseClass"
    ) == "Success"
    assert await _task_dates(ews_client, item_id) is None
    assert _tasks_in_folder(factory) == 0


def _task_rows(factory: sessionmaker[Session]) -> list[dict[str, str | None]]:
    """What is stored for every task in the folder, oldest first."""
    with session_scope(factory) as session:
        rows = session.scalars(
            select(Item)
            .join(Folder, Folder.id == Item.folder_id)
            .where(Folder.special_role == SpecialFolder.TASKS.value)
            .order_by(Item.id)
        )
        return [
            {
                "body": item.body,
                "complete": bag.get(taskstate.COMPLETE_KEY),
                "completed": bag.get(taskstate.DATE_COMPLETED_KEY),
                "due": bag.get("eas:Tasks:DueDate"),
            }
            for item in rows
            for bag in [{p.prop_key: p.value_text for p in item.properties}]
        ]


async def _item_ids(ews_client: EwsClient) -> list[str]:
    (message,) = await ews_client.find_item("tasks")
    return [node.get("Id") or "" for node in message.iter(_t("ItemId"))]


async def test_deleting_a_finished_occurrence_deletes_just_that_task(ews: Fixture) -> None:
    """The copy filed on completion keeps the recurrence, but it is no part of the series: a
    SpecifiedOccurrenceOnly delete of it must not reopen it beside the repeating task."""
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    item_id = await _create(ews_client, 5)
    await ews_client.update_item(item_id, {"task:IsComplete": "true"})
    (finished,) = [other for other in await _item_ids(ews_client) if other != item_id]

    message = await _delete(ews_client, finished, "SpecifiedOccurrenceOnly")
    assert message.get("ResponseClass") == "Success"
    assert await _item_ids(ews_client) == [item_id]
    assert [row["complete"] for row in _task_rows(factory)] == ["0"]


async def test_two_repeating_tasks_with_the_same_subject_and_dates_each_file_their_history(
    ews: Fixture,
) -> None:
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    ids = []
    for body in ("Blue pill", "Red pill"):
        (message,) = await ews_client.create_pim_item(
            "Task", _task(5) + f'<t:Body BodyType="Text">{body}</t:Body>'
        )
        node = message.find(f".//{_t('ItemId')}")
        assert node is not None
        ids.append(node.get("Id") or "")
    for item_id in ids:
        await ews_client.update_item(item_id, {"task:IsComplete": "true"})
    finished = [row for row in _task_rows(factory) if row["complete"] == "1"]
    assert sorted(str(row["body"]) for row in finished) == ["Blue pill", "Red pill"]


async def test_a_stated_complete_date_wins_over_a_status_of_the_same_change(
    ews: Fixture,
) -> None:
    """CompleteDate then Status=Completed in one ItemChange keeps the date the client gave
    (and a task that regenerates counts from it), and so does the other order."""
    factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    regenerating = (
        "<t:Subject>Pills</t:Subject><t:StartDate>2026-07-13T00:00:00Z</t:StartDate>"
        "<t:DueDate>2026-07-13T00:00:00Z</t:DueDate><t:Recurrence><t:DailyRegeneration>"
        "<t:Interval>3</t:Interval></t:DailyRegeneration><t:NoEndRecurrence>"
        "<t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
    )
    for fields in (
        {"task:CompleteDate": "2026-07-10T00:00:00Z", "task:Status": "Completed"},
        {"task:Status": "Completed", "task:CompleteDate": "2026-07-10T00:00:00Z"},
    ):
        (created,) = await ews_client.create_pim_item("Task", regenerating)
        node = created.find(f".//{_t('ItemId')}")
        assert node is not None
        await ews_client.update_item(node.get("Id") or "", fields)
    rows = _task_rows(factory)
    finished = [row for row in rows if row["complete"] == "1"]
    assert [str(row["completed"])[:10] for row in finished] == ["2026-07-10", "2026-07-10"]
    # Three days after the 10th, not after the day the server ran.
    reopened = [row for row in rows if row["complete"] == "0"]
    assert [str(row["due"])[:10] for row in reopened] == ["2026-07-13", "2026-07-13"]
