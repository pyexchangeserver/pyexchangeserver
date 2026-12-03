"""What a Reminders edit does to a task's priority, alert and completion date.

* [MS-ASTASK] 3.2.5.3.1 / 3.2.5.3.2: a Change that does not include ``Importance`` (or a
  ``ReminderSet`` that was set) "MUST NOT delete the element ... but rather keep its value
  unchanged". Every other task element a Change leaves out IS deleted ([MS-ASCMD] 2.2.3.24). The
  server deleted all of them, so a rename silently dropped the priority and the alert
* [MS-ASTASK] 2.2.2.8: ``DateCompleted`` "MUST be included in the response if Complete is
  1"; a Change that only says ``Complete`` 1 was served back with no date.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

REMINDER = "2026-07-10T08:00:00.000Z"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str:
    found = element.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _tasks_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.TASKS.value
            )
        )
        assert fid is not None
        return str(fid)


def _task(fields: dict[str, str]) -> Element:
    app = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        app.add(Element("Tasks", tag, text=value))
    return app


async def _add(client: EasClient, fid: str, fields: dict[str, str]) -> tuple[str, str]:
    key = _text(await client.sync(fid, "0"), "SyncKey")
    result = await client.sync_add(fid, key, "cli-task", _task(fields))
    responses = result.find("Responses")
    assert responses is not None
    add = responses.find("Add")
    assert add is not None
    return _text(add, "ServerId"), _text(result, "SyncKey")


async def _change(
    client: EasClient, fid: str, key: str, server_id: str, fields: dict[str, str]
) -> str:
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(_task(fields))
    return _text(await client.sync(fid, key, commands=commands, body_type=1), "SyncKey")


def _props(factory: sessionmaker[Session]) -> dict[str, str | None]:
    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        return {p.prop_key: p.value_text for p in task.properties}


async def _served(client: EasClient, fid: str) -> Element:
    key = _text(await client.sync(fid, "0"), "SyncKey")
    read = await client.sync(fid, key, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    add = commands.find("Add")
    assert add is not None
    data = add.find("ApplicationData")
    assert data is not None
    return data


# --------------------------------------------------------------------------- #
# A Change keeps the priority and the alert
# --------------------------------------------------------------------------- #

_FULL = {
    "Subject": "Pay rent",
    "Importance": "2",
    "ReminderSet": "1",
    "ReminderTime": REMINDER,
    "DueDate": "2026-07-10T09:00:00.000Z",
    "Complete": "0",
}


async def test_a_rename_keeps_the_priority_and_the_alert(eas: Fixture) -> None:
    """The audit repro: a Change with only the title lost both."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, _FULL)

    await _change(client, fid, key, server_id, {"Subject": "Pay the rent", "Complete": "0"})

    props = _props(factory)
    assert props["eas:Tasks:Importance"] == "2"  # kept: 3.2.5.3.1
    assert props["eas:Tasks:ReminderSet"] == "1"  # kept: 3.2.5.3.2
    assert props["eas:Tasks:ReminderTime"] == REMINDER  # a kept alert still has its time
    served = await _served(client, fid)
    assert _text(served, "Subject") == "Pay the rent"
    assert _text(served, "Importance") == "2"
    assert _text(served, "ReminderSet") == "1"
    assert _text(served, "ReminderTime") == REMINDER


async def test_every_other_omitted_task_element_is_still_deleted(eas: Fixture) -> None:
    """The carve-out is exactly two elements: the rest of 2.2.3.24 (replace) stands."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, _FULL)

    await _change(client, fid, key, server_id, {"Subject": "Pay rent", "Complete": "0"})

    props = _props(factory)
    assert "eas:Tasks:DueDate" not in props


async def test_an_explicit_value_still_changes_them(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, _FULL)

    await _change(
        client,
        fid,
        key,
        server_id,
        {
            "Subject": "Pay rent",
            "Importance": "0",
            "ReminderSet": "0",
            "Complete": "0",
        },
    )

    props = _props(factory)
    assert props["eas:Tasks:Importance"] == "0"
    assert props["eas:Tasks:ReminderSet"] == "0"  # switched off by saying so
    assert "eas:Tasks:ReminderTime" not in props  # and its time goes with it (not kept: 0)


async def test_an_empty_reminder_set_clears_the_alert(eas: Fixture) -> None:
    """The empty-element "clear this field" form is not an omission."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, _FULL)

    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    app = _task({"Subject": "Pay rent", "Complete": "0"})
    app.add(Element("Tasks", "ReminderSet"))  # empty tag
    change.add(app)
    await client.sync(fid, key, commands=commands, body_type=1)

    props = _props(factory)
    assert not props.get("eas:Tasks:ReminderSet")
    assert "eas:Tasks:ReminderTime" not in props


async def test_a_new_reminder_time_replaces_the_kept_one(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, _FULL)

    later = "2026-07-10T08:30:00.000Z"
    await _change(
        client, fid, key, server_id, {"Subject": "Pay rent", "ReminderTime": later, "Complete": "0"}
    )

    props = _props(factory)
    assert props["eas:Tasks:ReminderSet"] == "1"
    assert props["eas:Tasks:ReminderTime"] == later


async def test_a_task_that_never_had_a_reminder_does_not_get_one(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, {"Subject": "Plain", "Complete": "0"})

    await _change(client, fid, key, server_id, {"Subject": "Plain, renamed", "Complete": "0"})

    props = _props(factory)
    assert "eas:Tasks:ReminderSet" not in props
    assert "eas:Tasks:ReminderTime" not in props
    assert "eas:Tasks:Importance" not in props


# --------------------------------------------------------------------------- #
# A completion is dated
# --------------------------------------------------------------------------- #


async def test_a_completion_that_sends_no_date_is_dated_by_the_server(eas: Fixture) -> None:
    """The audit repro: Change with `Complete 1` alone -> no DateCompleted."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, {"Subject": "Pay rent", "Complete": "0"})

    await _change(client, fid, key, server_id, {"Subject": "Pay rent", "Complete": "1"})

    served = await _served(client, fid)
    assert _text(served, "Complete") == "1"
    completed = _text(served, "DateCompleted")
    assert completed.endswith("Z") and completed[4] == "-"  # xs:dateTime, as Tasks.xsd wants
    assert (
        _props(factory)["eas:Tasks:DateCompleted"] == completed
    )  # stored once, not minted per read


async def test_a_date_the_device_sent_is_kept(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    server_id, key = await _add(client, fid, {"Subject": "Pay rent", "Complete": "0"})

    await _change(
        client,
        fid,
        key,
        server_id,
        {"Subject": "Pay rent", "Complete": "1", "DateCompleted": "2026-02-02T09:00:00.000Z"},
    )

    assert _text(await _served(client, fid), "DateCompleted") == "2026-02-02T09:00:00.000Z"


async def test_a_task_added_already_complete_is_dated_too(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    await _add(client, fid, {"Subject": "Done already", "Complete": "1"})

    assert _text(await _served(client, fid), "DateCompleted")


async def test_an_open_task_is_served_without_a_completion_date(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    await _add(client, fid, {"Subject": "Open", "Complete": "0"})

    served = await _served(client, fid)
    assert _text(served, "Complete") == "0"
    assert served.find("DateCompleted") is None


async def test_a_completed_task_stored_without_a_date_is_served_with_one(eas: Fixture) -> None:
    """Rows written before the stamp (or by another path) still satisfy the MUST on the way out."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    await _add(client, fid, {"Subject": "Old completion", "Complete": "0"})
    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        for prop in task.properties:
            if prop.prop_key == "eas:Tasks:Complete":
                prop.value_text = "1"  # completed, and no DateCompleted row

    assert _text(await _served(client, fid), "DateCompleted")


async def test_the_finished_copy_of_a_repeating_task_is_dated(eas: Fixture) -> None:
    """Completing one instance files the finished occurrence as its own task (it is dated too)."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _tasks_fid(factory)
    app = Element("AirSync", "ApplicationData")
    for tag, value in (
        ("Subject", "Water plants"),
        ("DueDate", "2026-07-10T09:00:00.000Z"),
        ("StartDate", "2026-07-10T09:00:00.000Z"),
        ("Complete", "0"),
    ):
        app.add(Element("Tasks", tag, text=value))
    rec = app.add(Element("Tasks", "Recurrence"))
    for tag, value in (
        ("Type", "0"),
        ("Start", "2026-07-10T09:00:00.000Z"),
        ("Interval", "1"),
        ("Regenerate", "0"),
        ("DeadOccur", "0"),
    ):
        rec.add(Element("Tasks", tag, text=value))
    key = _text(await client.sync(fid, "0"), "SyncKey")
    result = await client.sync_add(fid, key, "cli-rep", app)
    responses = result.find("Responses")
    assert responses is not None
    add = responses.find("Add")
    assert add is not None
    server_id = _text(add, "ServerId")
    key = _text(result, "SyncKey")

    complete = _task(
        {"Subject": "Water plants", "Complete": "1", "DueDate": "2026-07-10T09:00:00.000Z"}
    )
    rec = complete.add(Element("Tasks", "Recurrence"))
    for tag, value in (
        ("Type", "0"),
        ("Start", "2026-07-10T09:00:00.000Z"),
        ("Interval", "1"),
        ("Regenerate", "0"),
        ("DeadOccur", "1"),
    ):
        rec.add(Element("Tasks", tag, text=value))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(complete)
    await client.sync(fid, key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        tasks = session.scalars(select(Item).where(Item.message_class == "IPM.Task")).all()
        finished = [
            t
            for t in tasks
            if {p.prop_key: p.value_text for p in t.properties}.get("eas:Tasks:Complete") == "1"
        ]
        assert len(finished) == 1
        bag = {p.prop_key: p.value_text for p in finished[0].properties}
        assert bag.get("eas:Tasks:DateCompleted")
