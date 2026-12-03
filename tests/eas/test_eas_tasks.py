"""Tasks (iOS Reminders) Sync round-trip tests."""

from __future__ import annotations

import json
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


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _tasks_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.TASKS.value,
            )
        )
        assert fid is not None
        return str(fid)


async def test_client_creates_and_completes_a_reminder(eas: Fixture) -> None:
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text="Buy milk"))
    app.add(Element("Tasks", "DueDate", text="20260710T090000"))
    app.add(Element("Tasks", "Complete", text="0"))
    result = await eas_client.sync_add(fid, key, "cli-t1", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        assert task.subject == "Buy milk"
        props = {p.prop_key: p.value_text for p in task.properties}
        assert props["eas:Tasks:DueDate"] == "20260710T090000"
        assert props["eas:Tasks:Complete"] == "0"

    # Mark complete (client Change).
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Tasks", "Subject", text="Buy milk"))
    change_app.add(Element("Tasks", "Complete", text="1"))
    change_app.add(Element("Tasks", "DateCompleted", text="20260710T100000"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, key0, commands=commands, body_type=1)

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        props = {p.prop_key: p.value_text for p in task.properties}
        assert props["eas:Tasks:Complete"] == "1"
        assert props["eas:Tasks:DateCompleted"] == "20260710T100000"


async def test_recurring_task_roundtrips(eas: Fixture) -> None:
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text="Water plants"))
    app.add(Element("Tasks", "DueDate", text="20260713T090000"))
    rec = app.add(Element("Tasks", "Recurrence"))
    rec.add(Element("Tasks", "Type", text="1"))  # weekly
    rec.add(Element("Tasks", "Interval", text="1"))
    rec.add(Element("Tasks", "DayOfWeek", text="2"))  # Monday
    rec.add(Element("Tasks", "Occurrences", text="10"))
    rec.add(Element("Tasks", "Regenerate", text="0"))  # a Tasks-only child, stored beside the model
    await eas_client.sync_add(fid, key, "cli-rec1", app)

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        props = {p.prop_key: p.value_text for p in task.properties}
        recurrence = json.loads(props["eas:Tasks:_recurrence"] or "{}")
        assert recurrence["type"] == 1
        assert recurrence["day_of_week"] == 2
        assert recurrence["occurrences"] == 10

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    rec_out = _child(out, "Recurrence")
    assert _text(rec_out, "Type") == "1"
    assert _text(rec_out, "Interval") == "1"
    assert _text(rec_out, "DayOfWeek") == "2"
    assert _text(rec_out, "Occurrences") == "10"
    # Client omitted FirstDayOfWeek; the server MUST supply it for a weekly pattern.
    assert _text(rec_out, "FirstDayOfWeek") == "0"

    # A Change that omits <Recurrence> ghosts it — the recurrence must survive.
    key1 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    server_id = _text(_child(read, "Commands", "Add"), "ServerId")
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Tasks", "Complete", text="1"))
    change_app.add(Element("Tasks", "DateCompleted", text="20260713T100000"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, key1, commands=commands, body_type=1)

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        props = {p.prop_key: p.value_text for p in task.properties}
        assert props["eas:Tasks:Complete"] == "1"
        recurrence = json.loads(props["eas:Tasks:_recurrence"] or "{}")
        assert recurrence["occurrences"] == 10


async def test_non_recurring_task_serializes_without_recurrence(eas: Fixture) -> None:
    """A task added without <Recurrence> stores none and syncs back with none."""
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text="One-off errand"))
    app.add(Element("Tasks", "DueDate", text="20260711T090000"))
    app.add(Element("Tasks", "Complete", text="0"))
    await eas_client.sync_add(fid, key, "cli-plain1", app)

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        assert all(p.prop_key != "eas:Tasks:_recurrence" for p in task.properties)

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(out, "Subject") == "One-off errand"
    assert out.find("Recurrence") is None


async def test_task_without_complete_still_serializes_complete_zero(eas: Fixture) -> None:
    """MS-ASTASK_R119 mirror: Complete is a required element whose value MUST be
    0 or 1. A task the client added without a Complete element (the shape every
    enabled ASTASK case uses) must still serialize back with <Complete>0</Complete>
    and no DateCompleted — the conformance client types Complete as byte?, so an
    omitted element reads as null and fails the 0-or-1 check."""
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text="No completion field"))
    app.add(Element("Tasks", "Importance", text="1"))
    await eas_client.sync_add(fid, key, "cli-nocomplete", app)

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(out, "Complete") == "0"
    assert out.find("DateCompleted") is None


async def test_completed_task_carries_datecompleted_incomplete_drops_it(eas: Fixture) -> None:
    """[MS-ASTASK] 2.2.2.9: DateCompleted appears in the response only when
    Complete is 1. A Complete=1 task keeps its DateCompleted; a task whose stored
    DateCompleted is inconsistent with Complete=0 drops it on serialize."""
    factory, client = eas
    fid = _tasks_fid(factory)
    with session_scope(factory) as session:
        from pyexchangeserver.store import ItemProperty, create_item

        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == session.scalar(select(Mailbox.id)),
                Folder.special_role == SpecialFolder.TASKS.value,
            )
        )
        assert folder is not None
        # A stored-but-inconsistent pair: Complete=0 yet a DateCompleted lingers.
        create_item(
            session,
            folder=folder,
            message_class="IPM.Task",
            subject="Stale completion",
            properties=[
                ItemProperty(prop_key="eas:Tasks:Complete", prop_type=0x1F, value_text="0"),
                ItemProperty(
                    prop_key="eas:Tasks:DateCompleted",
                    prop_type=0x1F,
                    value_text="2026-01-01T10:00:00.000Z",
                ),
            ],
        )
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(out, "Complete") == "0"
    assert out.find("DateCompleted") is None  # dropped: inconsistent with Complete=0

    # A genuinely completed task keeps its DateCompleted.
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    add_app = Element("AirSync", "ApplicationData")
    add_app.add(Element("Tasks", "Subject", text="Finished"))
    add_app.add(Element("Tasks", "Complete", text="1"))
    add_app.add(Element("Tasks", "DateCompleted", text="2026-02-02T09:00:00.000Z"))
    await eas_client.sync_add(fid, key0, "cli-done", add_app)
    key1 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key1, body_type=1)
    for add in _child(read, "Commands").children:
        if add.tag != "Add":
            continue
        body = _child(add, "ApplicationData")
        if _text(body, "Subject") == "Finished":
            assert _text(body, "Complete") == "1"
            assert _text(body, "DateCompleted") == "2026-02-02T09:00:00.000Z"
            break
    else:
        raise AssertionError("added completed task not found in sync")


async def test_task_serializes_back_to_client(eas: Fixture) -> None:
    factory, client = eas
    fid = _tasks_fid(factory)
    with session_scope(factory) as session:
        from pyexchangeserver.store import ItemProperty, create_item

        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.TASKS.value,
            )
        )
        assert folder is not None
        complete = ItemProperty(prop_key="eas:Tasks:Complete", prop_type=0x1F, value_text="0")
        create_item(
            session,
            folder=folder,
            message_class="IPM.Task",
            subject="Call dentist",
            properties=[complete],
        )
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync(fid, key, body_type=1)
    app = _child(result, "Commands", "Add", "ApplicationData")
    assert _text(app, "Subject") == "Call dentist"
    assert _text(app, "Complete") == "0"


# --- Tasks-only Recurrence children and the required Start ([MS-ASTASK] 2.2.2.20) ------


async def _add_task(eas: Fixture, app: Element, client_id: str = "cli-r") -> tuple[EasClient, str]:
    """Add ``app`` as a new task; returns the client and the Tasks folder id."""
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_add(fid, key, client_id, app)
    return eas_client, fid


async def _served(eas_client: EasClient, fid: str) -> Element:
    """The task's ApplicationData as a fresh device downloads it."""
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key, body_type=1)
    return _child(read, "Commands", "Add", "ApplicationData")


def _task(subject: str, **dates: str) -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text=subject))
    for tag, value in dates.items():
        app.add(Element("Tasks", tag, text=value))
    return app


def _recurrence(app: Element, **children: str) -> Element:
    """Append a Tasks Recurrence; ``children`` keep their order (Type first)."""
    rec = app.add(Element("Tasks", "Recurrence"))
    for tag, value in children.items():
        rec.add(Element("Tasks", tag, text=value))
    return rec


def _order(rec: Element) -> list[str]:
    return [child.tag for child in rec.children]


async def test_regenerating_task_keeps_every_tasks_only_recurrence_child(eas: Fixture) -> None:
    """Regenerate ("repeat after completion"), DeadOccur, CalendarType, IsLeapMonth and Start
    come back as the device sent them, in [MS-ASTASK] 2.2.2.20's order."""
    app = _task("Pay rent", DueDate="2026-07-13T09:00:00.000Z")
    _recurrence(
        app,
        Type="2",
        Start="2026-07-13T09:00:00.000Z",
        Until="2027-07-13T09:00:00.000Z",
        Interval="1",
        DayOfMonth="13",
        Regenerate="1",
        DeadOccur="1",
        CalendarType="1",
        IsLeapMonth="0",
    )
    eas_client, fid = await _add_task(eas, app)

    rec = _child(await _served(eas_client, fid), "Recurrence")
    assert _order(rec) == [
        "Type",
        "Start",
        "Until",
        "Interval",
        "DayOfMonth",
        "Regenerate",
        "DeadOccur",
        "CalendarType",
        "IsLeapMonth",
    ]
    assert _text(rec, "Start") == "2026-07-13T09:00:00.000Z"
    assert _text(rec, "Regenerate") == "1"
    assert _text(rec, "DeadOccur") == "1"
    assert _text(rec, "CalendarType") == "1"
    assert _text(rec, "IsLeapMonth") == "0"


async def test_tasks_only_children_are_stored_beside_the_shared_model(eas: Fixture) -> None:
    """Calendar's Recurrence JSON must stay what Calendar's model reads: the Tasks-only children
    go in their own property, and the shared one still loads as a plain Recurrence."""
    from pyexchangeserver.content.recurrence import Recurrence

    app = _task("Water plants", StartDate="2026-07-13T09:00:00.000Z")
    _recurrence(app, Type="1", Start="2026-07-13T09:00:00.000Z", DayOfWeek="2", Regenerate="1")
    await _add_task(eas, app)

    with session_scope(eas[0]) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        props = {p.prop_key: p.value_text for p in task.properties}
        shared = Recurrence.from_json(props["eas:Tasks:_recurrence"] or "")
        assert shared.type == 1 and shared.day_of_week == 2
        assert "regenerate" not in json.loads(props["eas:Tasks:_recurrence"] or "{}")
        assert json.loads(props["eas:Tasks:_recurrence_ext"] or "{}") == {
            "start": "2026-07-13T09:00:00.000Z",
            "regenerate": 1,
        }


async def test_start_is_derived_from_startdate_when_the_device_sent_none(eas: Fixture) -> None:
    """Start is required in a response ([MS-ASTASK] 2.2.2.25). A recurrence that arrived without
    one serves the task's StartDate -- as xs:dateTime, whatever form the date was stored in."""
    app = _task("No start", StartDate="20260713T090000", DueDate="2026-07-20T09:00:00.000Z")
    _recurrence(app, Type="0", Interval="1")
    eas_client, fid = await _add_task(eas, app)

    rec = _child(await _served(eas_client, fid), "Recurrence")
    assert _text(rec, "Start") == "2026-07-13T09:00:00.000Z"
    assert _order(rec)[:2] == ["Type", "Start"]


async def test_start_falls_back_to_duedate_when_there_is_no_startdate(eas: Fixture) -> None:
    app = _task("Due only", DueDate="20260713T090000")
    _recurrence(app, Type="0", Interval="1")
    eas_client, fid = await _add_task(eas, app)

    assert _text(_child(await _served(eas_client, fid), "Recurrence"), "Start") == (
        "2026-07-13T09:00:00.000Z"
    )


async def test_a_dateless_recurring_task_still_serves_a_start(eas: Fixture) -> None:
    app = _task("No dates at all")
    _recurrence(app, Type="0", Interval="1")
    eas_client, fid = await _add_task(eas, app)

    start = _text(_child(await _served(eas_client, fid), "Recurrence"), "Start")
    assert start.endswith("Z") and "T" in start  # created_at, as xs:dateTime


async def test_a_change_with_a_new_recurrence_replaces_the_extras_too(eas: Fixture) -> None:
    """Turning "repeat after completion" off: the new Recurrence has no Regenerate, so the stored
    one goes with the old pattern (a container replaces as a whole)."""
    app = _task("Replace me")
    _recurrence(app, Type="0", Start="2026-07-13T09:00:00.000Z", Interval="1", Regenerate="1")
    eas_client, fid = await _add_task(eas, app)
    served = await _served(eas_client, fid)
    assert _text(_child(served, "Recurrence"), "Regenerate") == "1"

    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(read, "Commands", "Add"), "ServerId")
    change = _task("Replace me")
    _recurrence(change, Type="0", Start="2026-07-13T09:00:00.000Z", Interval="2")
    commands = Element("AirSync", "Commands")
    entry = commands.add(Element("AirSync", "Change"))
    entry.add(Element("AirSync", "ServerId", text=server_id))
    entry.add(change)
    await eas_client.sync(fid, _text(read, "SyncKey"), commands=commands, body_type=1)

    rec = _child(await _served(eas_client, fid), "Recurrence")
    assert _text(rec, "Interval") == "2"
    assert rec.find("Regenerate") is None


async def test_an_empty_recurrence_in_a_change_ends_the_repetition(eas: Fixture) -> None:
    """The empty-element form of clearing a field: "Repeat: Never" leaves a one-off task."""
    app = _task("Stop repeating", DueDate="2026-07-13T09:00:00.000Z")
    _recurrence(app, Type="0", Start="2026-07-13T09:00:00.000Z", Interval="1", Regenerate="1")
    eas_client, fid = await _add_task(eas, app)

    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key, body_type=1)
    server_id = _text(_child(read, "Commands", "Add"), "ServerId")
    change = _task("Stop repeating", DueDate="2026-07-13T09:00:00.000Z")
    change.add(Element("Tasks", "Recurrence"))
    commands = Element("AirSync", "Commands")
    entry = commands.add(Element("AirSync", "Change"))
    entry.add(Element("AirSync", "ServerId", text=server_id))
    entry.add(change)
    await eas_client.sync(fid, _text(read, "SyncKey"), commands=commands, body_type=1)

    assert (await _served(eas_client, fid)).find("Recurrence") is None
    with session_scope(eas[0]) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        keys = {p.prop_key for p in task.properties}
        assert "eas:Tasks:_recurrence" not in keys
        assert "eas:Tasks:_recurrence_ext" not in keys


# --- defaults the response must carry (MS-ASTASK S01_TC01 / TC15 / TC20-TC23) ---------


async def test_sensitivity_defaults_to_normal(eas: Fixture) -> None:
    """[MS-ASTASK] 2.2.2.24 / R264: the default Sensitivity is 0 (normal); a task the device sent
    none for is served with it, and one it marked private keeps its value."""
    eas_client, fid = await _add_task(eas, _task("Plain"))
    assert _text(await _served(eas_client, fid), "Sensitivity") == "0"

    private = _task("Private")
    private.add(Element("Tasks", "Sensitivity", text="2"))
    eas_client2, fid2 = await _add_task(eas, private, client_id="cli-private")
    key = _text(await eas_client2.sync(fid2, "0"), "SyncKey")
    read = await eas_client2.sync(fid2, key, body_type=1)
    served = {
        _text(_child(add, "ApplicationData"), "Subject"): _text(
            _child(add, "ApplicationData"), "Sensitivity"
        )
        for add in _child(read, "Commands").children
        if add.tag == "Add"
    }
    assert served == {"Plain": "0", "Private": "2"}


async def test_calendar_type_is_served_for_the_calendar_dependent_patterns(eas: Fixture) -> None:
    """[MS-ASTASK] 2.2.2.4 / R82, R8211-R8213: a response carries a CalendarType for Type 2, 3,
    5 and 6 whether or not the device sent one (0 = the default calendar), after the pattern
    children and ahead of FirstDayOfWeek/IsLeapMonth."""
    cases = {
        "2": {"DayOfMonth": "10"},
        "3": {"DayOfWeek": "2", "WeekOfMonth": "2"},
        "5": {"DayOfMonth": "10", "MonthOfYear": "5"},
        "6": {"DayOfWeek": "2", "WeekOfMonth": "2", "MonthOfYear": "5"},
    }
    for rec_type, children in cases.items():
        app = _task(f"Type {rec_type}")
        _recurrence(app, Type=rec_type, Start="2026-07-13T09:00:00.000Z", **children)
        eas_client, fid = await _add_task(eas, app, client_id=f"cli-cal{rec_type}")
        rec = _child(await _served_one(eas_client, fid, f"Type {rec_type}"), "Recurrence")
        assert _text(rec, "CalendarType") == "0", rec_type
        assert _order(rec)[-1] == "CalendarType", rec_type  # no FirstDayOfWeek/IsLeapMonth


async def test_calendar_type_is_left_out_of_daily_and_weekly_patterns(eas: Fixture) -> None:
    for rec_type, children in (("0", {}), ("1", {"DayOfWeek": "2"})):
        app = _task(f"Plain {rec_type}")
        _recurrence(app, Type=rec_type, Start="2026-07-13T09:00:00.000Z", **children)
        eas_client, fid = await _add_task(eas, app, client_id=f"cli-nocal{rec_type}")
        rec = _child(await _served_one(eas_client, fid, f"Plain {rec_type}"), "Recurrence")
        assert rec.find("CalendarType") is None, rec_type


async def test_a_device_calendar_type_wins_over_the_default(eas: Fixture) -> None:
    app = _task("Hijri")
    _recurrence(app, Type="2", Start="2026-07-13T09:00:00.000Z", DayOfMonth="10", CalendarType="6")
    eas_client, fid = await _add_task(eas, app)
    assert _text(_child(await _served(eas_client, fid), "Recurrence"), "CalendarType") == "6"


async def test_occurrences_win_over_until(eas: Fixture) -> None:
    """[MS-ASTASK] 3.2.5.3.4 / R37013: with both, the server respects Occurrences and ignores
    Until (S01_TC15)."""
    app = _task("Both")
    _recurrence(
        app,
        Type="0",
        Start="2026-07-13T09:00:00.000Z",
        Until="2026-07-18T09:00:00.000Z",
        Occurrences="2",
        Interval="1",
    )
    eas_client, fid = await _add_task(eas, app)
    rec = _child(await _served(eas_client, fid), "Recurrence")
    assert _text(rec, "Occurrences") == "2"
    assert rec.find("Until") is None


async def _served_one(eas_client: EasClient, fid: str, subject: str) -> Element:
    """The ApplicationData of the task named ``subject`` as a fresh device downloads it."""
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key, body_type=1)
    for add in _child(read, "Commands").children:
        if add.tag == "Add" and _text(_child(add, "ApplicationData"), "Subject") == subject:
            return _child(add, "ApplicationData")
    raise AssertionError(f"{subject!r} not in the sync")


# --- the Status 6 rules MS-ASTASK words as "the server responds with a status 6 error" ----


async def _add_status(eas: Fixture, app: Element, client_id: str = "cli-s6") -> tuple[str, int]:
    """Send ``app`` as a client Add; return (the Add's Status, the number of tasks stored)."""
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    result = await eas_client.sync_add(fid, key, client_id, app)
    status = _text(_child(result, "Responses", "Add"), "Status")
    with session_scope(factory) as session:
        stored = len(session.scalars(select(Item).where(Item.message_class == "IPM.Task")).all())
    return status, stored


def _recurring(subject: str, **children: str) -> Element:
    app = _task(subject)
    _recurrence(app, **children)
    return app


async def test_children_that_do_not_belong_to_the_recurrence_type_are_status_6(
    eas: Fixture,
) -> None:
    """S01_TC03 / TC07 / TC13 / TC14: DayOfMonth only with Type 2 or 5 (2.2.2.9), DayOfWeek not
    with Type 2 or 5 (2.2.2.10), WeekOfMonth only with Type 3 or 6 (2.2.2.31), CalendarType only
    with Type 2, 3, 5 or 6 (2.2.2.4) -- and the refused task is not stored."""
    start = "2026-07-13T09:00:00.000Z"
    refused = [
        {"Type": "0", "Start": start, "DayOfMonth": "10"},
        {"Type": "1", "Start": start, "DayOfWeek": "2", "DayOfMonth": "10"},
        {"Type": "3", "Start": start, "DayOfWeek": "2", "WeekOfMonth": "2", "DayOfMonth": "10"},
        {"Type": "6", "Start": start, "DayOfWeek": "2", "WeekOfMonth": "2", "DayOfMonth": "10"},
        {"Type": "2", "Start": start, "DayOfMonth": "10", "DayOfWeek": "1"},
        {"Type": "5", "Start": start, "DayOfMonth": "10", "MonthOfYear": "5", "DayOfWeek": "1"},
        {"Type": "0", "Start": start, "WeekOfMonth": "2"},
        {"Type": "1", "Start": start, "DayOfWeek": "2", "WeekOfMonth": "2"},
        {"Type": "2", "Start": start, "DayOfMonth": "10", "WeekOfMonth": "2"},
        {"Type": "5", "Start": start, "DayOfMonth": "10", "MonthOfYear": "5", "WeekOfMonth": "2"},
        {"Type": "0", "Start": start, "CalendarType": "1"},
        {"Type": "1", "Start": start, "DayOfWeek": "2", "CalendarType": "1"},
    ]
    for n, children in enumerate(refused):
        status, stored = await _add_status(eas, _recurring(f"refused {n}", **children), f"cli-{n}")
        assert (status, stored) == ("6", 0), children


async def test_recurrence_without_type_or_with_a_bad_first_day_is_status_6(eas: Fixture) -> None:
    """S01_TC16 (2.2.2.29: no Type is Status 6) and S01_TC08 (R171: FirstDayOfWeek is 0..6)."""
    start = "2026-07-13T09:00:00.000Z"
    status, stored = await _add_status(eas, _recurring("no type", Start=start, Interval="1"))
    assert (status, stored) == ("6", 0)
    bad_day = _recurring("bad day", Type="1", Start=start, DayOfWeek="2", FirstDayOfWeek="7")
    assert await _add_status(eas, bad_day, "cli-day") == ("6", 0)
    not_a_number = _recurring("nan", Type="x", Start=start)
    assert await _add_status(eas, not_a_number, "cli-nan") == ("6", 0)


async def test_reminder_set_other_than_0_or_1_is_status_6(eas: Fixture) -> None:
    """S01_TC11 (R252): ReminderSet is 0 or 1."""
    app = _task("two")
    app.add(Element("Tasks", "ReminderSet", text="2"))
    assert await _add_status(eas, app) == ("6", 0)


async def test_what_ios_sends_is_still_accepted(eas: Fixture) -> None:
    """The patterns Reminders uses -- daily/weekly/monthly-by-day/monthly-nth/yearly with a
    ReminderSet of 1 -- and the "clear this field" empty forms all stay Status 1."""
    start = "2026-07-13T09:00:00.000Z"
    accepted = [
        {"Type": "0", "Start": start, "Interval": "1"},
        {"Type": "1", "Start": start, "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"},
        {"Type": "2", "Start": start, "Interval": "1", "DayOfMonth": "13"},
        {"Type": "3", "Start": start, "Interval": "1", "DayOfWeek": "2", "WeekOfMonth": "2"},
        {"Type": "5", "Start": start, "Interval": "1", "DayOfMonth": "13", "MonthOfYear": "7"},
        {"Type": "6", "Start": start, "DayOfWeek": "2", "WeekOfMonth": "5", "MonthOfYear": "7"},
        {"Type": "2", "Start": start, "DayOfMonth": "13", "CalendarType": "0"},
    ]
    for n, children in enumerate(accepted):
        app = _recurring(f"ok {n}", **children)
        app.add(Element("Tasks", "ReminderSet", text="1"))
        status, _ = await _add_status(eas, app, f"cli-ok{n}")
        assert status == "1", children
    empty = _task("empty forms")
    empty.add(Element("Tasks", "ReminderSet"))
    empty.add(Element("Tasks", "Recurrence"))
    assert (await _add_status(eas, empty, "cli-empty"))[0] == "1"


async def test_a_change_that_breaks_the_rules_is_status_6_and_changes_nothing(
    eas: Fixture,
) -> None:
    factory, client = eas
    fid = _tasks_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    first = await eas_client.sync_add(fid, key, "cli-chg", _task("Original"))
    server_id = _text(_child(first, "Responses", "Add"), "ServerId")

    key2 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    bad = _task("Renamed")
    _recurrence(bad, Type="0", Start="2026-07-13T09:00:00.000Z", DayOfMonth="10")
    commands = Element("AirSync", "Commands")
    entry = commands.add(Element("AirSync", "Change"))
    entry.add(Element("AirSync", "ServerId", text=server_id))
    entry.add(bad)
    result = await eas_client.sync(fid, key2, commands=commands, body_type=1)

    change = _child(result, "Responses", "Change")
    assert _text(change, "ServerId") == server_id
    assert _text(change, "Status") == "6"
    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        assert task.subject == "Original"
        assert all(p.prop_key != "eas:Tasks:_recurrence" for p in task.properties)
