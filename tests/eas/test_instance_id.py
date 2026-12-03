""" "this event only" -- where airsyncbase:InstanceId sits on a Sync Change.

[MS-ASAIRS] 2.2.2.25 and [MS-ASCMD] 2.2.3.24 make it a child of the ``Change`` itself, beside the
``ServerId``; the ApplicationData carries only the occurrence's changed fields. The server used to
read it only from INSIDE the ApplicationData -- the placement its own tests used -- so the one a
phone is told to use turned a single-occurrence edit into an edit of the whole series (the master
was retitled and moved, every earlier occurrence vanished). Both placements are read now
(which one iOS really sends is not yet known from a capture).
"""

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

MONDAYS = ("20260713T090000Z", "20260720T090000Z", "20260727T090000Z")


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


def _calendar_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert fid is not None
        return str(fid)


async def _series(client: EasClient, fid: str) -> tuple[str, str]:
    """A weekly Monday 09:00Z series, 10 occurrences; returns (ServerId, next SyncKey)."""
    key = _text(await client.sync(fid, "0"), "SyncKey")
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Weekly sync"))
    app.add(Element("Calendar", "StartTime", text=MONDAYS[0]))
    app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
    rec = app.add(Element("Calendar", "Recurrence"))
    for tag, value in (("Type", "1"), ("Interval", "1"), ("DayOfWeek", "2"), ("Occurrences", "10")):
        rec.add(Element("Calendar", tag, text=value))
    result = await client.sync_add(fid, key, "cli-series", app)
    add = result.find("Responses")
    assert add is not None
    add_el = add.find("Add")
    assert add_el is not None
    return _text(add_el, "ServerId"), _text(result, "SyncKey")


def _edit(subject: str, start: str, end: str) -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text=subject))
    app.add(Element("Calendar", "StartTime", text=start))
    app.add(Element("Calendar", "EndTime", text=end))
    return app


async def _change(
    client: EasClient,
    fid: str,
    key: str,
    server_id: str,
    app: Element,
    *,
    beside: str | None = None,
) -> Element:
    """Send a Change; ``beside`` is an InstanceId placed as a child of the Change itself."""
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    if beside is not None:
        change.add(Element("AirSyncBase", "InstanceId", text=beside))
    change.add(app)
    return await client.sync(fid, key, commands=commands, body_type=1)


def _stored(factory: sessionmaker[Session]) -> tuple[Item, dict[str, str | None], dict]:
    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props.get("eas:Calendar:_exceptions") or "{}")
        session.expunge(appt)
        return appt, props, exceptions


async def test_a_change_with_the_instance_id_beside_the_server_id_edits_one_occurrence(
    eas: Fixture,
) -> None:
    """The audit repro: the master must stay a series starting 13 July."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    server_id, key = await _series(client, fid)

    await _change(
        client,
        fid,
        key,
        server_id,
        _edit("Moved one", "20260727T110000Z", "20260727T113000Z"),
        beside="2026-07-27T09:00:00.000Z",  # as 16.x devices spell it: dotted, in UTC
    )

    appt, props, exceptions = _stored(factory)
    assert appt.subject == "Weekly sync"  # the series is not retitled ...
    assert props["eas:Calendar:StartTime"] == MONDAYS[0]  # ... nor moved
    assert json.loads(props["eas:Calendar:_recurrence"] or "{}")["occurrences"] == 10
    assert exceptions == {
        MONDAYS[2]: {
            "Subject": "Moved one",
            "StartTime": "20260727T110000Z",
            "EndTime": "20260727T113000Z",
        }
    }


async def test_the_instance_id_inside_the_application_data_still_works(eas: Fixture) -> None:
    """The other placement (the ApplicationData form the server itself serves an orphan in)."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    server_id, key = await _series(client, fid)

    inside = _edit("Moved one", "20260720T110000Z", "20260720T113000Z")
    inside.add(Element("AirSyncBase", "InstanceId", text=MONDAYS[1]))
    await _change(client, fid, key, server_id, inside)

    appt, props, exceptions = _stored(factory)
    assert appt.subject == "Weekly sync"
    assert props["eas:Calendar:StartTime"] == MONDAYS[0]
    assert exceptions[MONDAYS[1]]["Subject"] == "Moved one"


async def test_the_change_level_instance_id_wins_when_both_are_present(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    server_id, key = await _series(client, fid)

    both = _edit("Which one", "20260720T110000Z", "20260720T113000Z")
    both.add(Element("AirSyncBase", "InstanceId", text=MONDAYS[2]))
    await _change(client, fid, key, server_id, both, beside=MONDAYS[1])

    _appt, _props, exceptions = _stored(factory)
    assert list(exceptions) == [MONDAYS[1]]


async def test_a_change_without_any_instance_id_is_still_a_series_edit(eas: Fixture) -> None:
    """Control: nothing names an occurrence, so the Change is the whole item as before."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    server_id, key = await _series(client, fid)

    await _change(
        client, fid, key, server_id, _edit("Renamed series", MONDAYS[0], "20260713T093000Z")
    )

    appt, _props, exceptions = _stored(factory)
    assert appt.subject == "Renamed series"
    assert exceptions == {}


async def test_the_served_exception_carries_the_instance_id_the_phone_named(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    server_id, key = await _series(client, fid)
    await _change(
        client,
        fid,
        key,
        server_id,
        _edit("Moved one", "20260720T110000Z", "20260720T113000Z"),
        beside=MONDAYS[1],
    )

    fresh = _text(await client.sync(fid, "0"), "SyncKey")
    read = await client.sync(fid, fresh, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    add = commands.find("Add")
    assert add is not None
    data = add.find("ApplicationData")
    assert data is not None
    exceptions = data.find("Exceptions")
    assert exceptions is not None
    exception = exceptions.find("Exception")
    assert exception is not None
    assert _text(exception, "Subject") == "Moved one"
    assert _text(exception, "InstanceId") == "2026-07-20T09:00:00.000Z"


async def test_a_failed_occurrence_change_names_the_occurrence_in_its_response(
    eas: Fixture,
) -> None:
    """[MS-ASAIRS] 2.2.2.25: the InstanceId rides back beside the ServerId (SyncResponse.xsd:
    Responses/Change is Class?, ServerId, InstanceId?, Status)."""
    factory, http = eas
    client = EasClient(http, username="alice@example.com", password="pw")
    fid = _calendar_fid(factory)
    _server_id, key = await _series(client, fid)

    result = await _change(
        client,
        fid,
        key,
        "999999",  # no such item
        _edit("Moved one", "20260720T110000Z", "20260720T113000Z"),
        beside=MONDAYS[1],
    )

    responses = result.find("Responses")
    assert responses is not None
    change = responses.find("Change")
    assert change is not None
    assert [child.tag for child in change.children] == ["ServerId", "InstanceId", "Status"]
    assert _text(change, "InstanceId") == MONDAYS[1]
    assert _text(change, "Status") == "8"


def test_the_data_class_takes_the_instance_id_as_an_argument(
    factory: sessionmaker[Session],
) -> None:
    """``CalendarClass.update(instance_id=)`` is what the Sync handler passes."""
    from pyexchangeserver.eas.dataclasses.calendar import CALENDAR

    with session_scope(factory) as session:
        user = create_user(session, "bob@example.com", "pw")
        session.flush()
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert folder is not None
        series = Element("AirSync", "ApplicationData")
        series.add(Element("Calendar", "Subject", text="Series"))
        series.add(Element("Calendar", "StartTime", text=MONDAYS[0]))
        series.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
        rec = series.add(Element("Calendar", "Recurrence"))
        for tag, value in (("Type", "1"), ("DayOfWeek", "2"), ("Occurrences", "5")):
            rec.add(Element("Calendar", tag, text=value))
        item = CALENDAR.create(session, folder, series, protocol_version="16.1")
        session.flush()

        one = Element("AirSync", "ApplicationData")
        one.add(Element("Calendar", "Subject", text="Edited"))
        CALENDAR.update(session, item, one, protocol_version="16.1", instance_id=MONDAYS[1])
        session.flush()
        assert item.subject == "Series"
        exceptions = next(
            p.value_text for p in item.properties if p.prop_key == "eas:Calendar:_exceptions"
        )
        assert json.loads(exceptions or "{}")[MONDAYS[1]]["Subject"] == "Edited"
