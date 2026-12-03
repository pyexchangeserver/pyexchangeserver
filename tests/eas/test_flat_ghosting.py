"""Sync Change replace semantics and ghosting ([MS-ASCMD] R879, 2.2.3.184).

An in-schema property absent from a Change is actively deleted from the item
(replace semantics). Ghosting is one exception, driven by the airsync:Supported
element on the priming Sync (MSASCMD_S19_TC39): no Supported element ghosts
nothing (R5906); a Supported element with children makes exactly those children
non-ghosted and preserves the rest (R5907/R5911); an empty Supported ghosts
everything. R878 is the other exception: Body, Data and contacts:Picture are
never deleted by omission (MSASCMD_S19_TC27), and Exchange also preserves the
contact FileAs anchor (MSASCMD_S19_TC39). A property that IS sent (even empty)
is always overwritten. Calendar keeps 16.x full-replace semantics and is pinned
here too.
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


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


async def _prime(eas_client: EasClient, fid: str, supported: Element | None = None) -> str:
    """Initial Sync (SyncKey 0), optionally declaring an airsync:Supported set."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text="0"))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    if supported is not None:
        collection.add(supported)
    response = await eas_client.send("Sync", request)
    assert response is not None
    return _text(_child(response, "Collections", "Collection"), "SyncKey")


async def _change(
    eas_client: EasClient, fid: str, sync_key: str, server_id: str, app_data: Element
) -> Element:
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(app_data)
    return await eas_client.sync(fid, sync_key, commands=commands, body_type=1)


def _contact_app(**fields: str) -> Element:
    app = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        app.add(Element("Contacts", tag, text=value))
    return app


async def test_contact_change_deletes_omitted_fields_keeps_body(eas: Fixture) -> None:
    """No Supported element -> nothing is ghosted (R5906): a Change carrying
    only FileAs actively deletes the other fields (R879/R5912). The body is
    exempt: R878 keeps Body/Data/Picture unchanged when absent (the
    MSASCMD_S19_TC27 shape)."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid)

    app = _contact_app(
        FileAs="Carol", FirstName="Carol", MiddleName="M", LastName="Jones", JobTitle="VP"
    )
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="likes tea"))
    result = await eas_client.sync_add(fid, key, "cli-g1", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    await _change(eas_client, fid, key, server_id, _contact_app(FileAs="Caroline"))

    with session_scope(factory) as session:
        contact = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert contact is not None
        props = {p.prop_key: p.value_text for p in contact.properties}
        assert props["eas:Contacts:FileAs"] == "Caroline"  # sent -> applied
        assert "eas:Contacts:FirstName" not in props  # omitted -> deleted
        assert "eas:Contacts:MiddleName" not in props
        assert "eas:Contacts:LastName" not in props
        assert "eas:Contacts:JobTitle" not in props
        assert contact.body == "likes tea"  # omitted Body -> unchanged (R878)


async def test_contact_change_keeps_omitted_picture_and_body(eas: Fixture) -> None:
    """[MS-ASCMD] R878: Body, Data and contacts:Picture remain unchanged when
    a Change omits them — MSASCMD_S19_TC27 adds a contact with a picture and a
    body, changes only FileAs, and requires both to survive."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid)

    app = _contact_app(FileAs="Carol", FirstName="Carol", Picture="aW1hZ2UtYnl0ZXM=")
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="likes tea"))
    result = await eas_client.sync_add(fid, key, "cli-g8", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    await _change(eas_client, fid, key, server_id, _contact_app(FileAs="Caroline"))

    listed = await eas_client.sync(fid, "0")
    listed = await eas_client.sync(fid, _text(listed, "SyncKey"), body_type=1)
    app_data = _child(listed, "Commands", "Add", "ApplicationData")
    assert _text(app_data, "FileAs") == "Caroline"
    assert _text(app_data, "Picture") == "aW1hZ2UtYnl0ZXM="  # omitted -> unchanged
    assert _text(_child(app_data, "Body"), "Data").strip() == "likes tea"
    assert app_data.find("FirstName") is None  # ordinary field: omitted -> deleted


async def test_contact_fileas_survives_not_ghosted_omission(eas: Fixture) -> None:
    """FileAs is exempt from replace-semantics deletion: Exchange preserves it
    when a Change omits it even with nothing ghosted — MSASCMD_S19_TC39 looks
    the contact up by its original FileAs right after a JobTitle-only Change
    sent with no Supported element."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid)

    app = _contact_app(FileAs="Carol", FirstName="Carol", LastName="Jones", JobTitle="VP")
    result = await eas_client.sync_add(fid, key, "cli-g7", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    await _change(eas_client, fid, key, server_id, _contact_app(JobTitle="President"))

    with session_scope(factory) as session:
        contact = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert contact is not None
        props = {p.prop_key: p.value_text for p in contact.properties}
        assert props["eas:Contacts:FileAs"] == "Carol"  # omitted but kept
        assert props["eas:Contacts:JobTitle"] == "President"  # sent -> applied
        assert "eas:Contacts:FirstName" not in props  # omitted -> deleted
        assert "eas:Contacts:LastName" not in props


async def test_contact_change_with_supported_ghosts_unlisted_fields(eas: Fixture) -> None:
    """Supported with children (MSASCMD_S19_TC39): listed tags are NOT ghosted
    (deleted when omitted, R5907); unlisted ghostable tags are preserved
    (R5911)."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    supported = Element("AirSync", "Supported")
    supported.add(Element("Contacts", "JobTitle"))
    key = await _prime(eas_client, fid, supported)

    app = _contact_app(FileAs="Carol", FirstName="Carol", LastName="Jones", JobTitle="VP")
    result = await eas_client.sync_add(fid, key, "cli-g2", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    await _change(eas_client, fid, key, server_id, _contact_app(FileAs="Caroline"))

    with session_scope(factory) as session:
        contact = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert contact is not None
        props = {p.prop_key: p.value_text for p in contact.properties}
        assert props["eas:Contacts:FileAs"] == "Caroline"  # sent -> applied
        assert "eas:Contacts:JobTitle" not in props  # listed in Supported -> deleted
        assert props["eas:Contacts:FirstName"] == "Carol"  # unlisted -> ghosted
        assert props["eas:Contacts:LastName"] == "Jones"


async def test_contact_change_with_empty_supported_ghosts_everything(eas: Fixture) -> None:
    """An empty Supported element ghosts every ghostable element: omitted
    fields all survive the Change."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CONTACTS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid, Element("AirSync", "Supported"))

    app = _contact_app(FileAs="Carol", FirstName="Carol", MobilePhoneNumber="+15551234567")
    result = await eas_client.sync_add(fid, key, "cli-g3", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    await _change(eas_client, fid, key, server_id, _contact_app(FileAs="Caroline"))

    with session_scope(factory) as session:
        contact = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert contact is not None
        props = {p.prop_key: p.value_text for p in contact.properties}
        assert props["eas:Contacts:FileAs"] == "Caroline"  # sent -> applied
        assert props["eas:Contacts:FirstName"] == "Carol"  # ghosted
        assert props["eas:Contacts:MobilePhoneNumber"] == "+15551234567"  # ghosted


async def test_task_change_deletes_omitted_fields(eas: Fixture) -> None:
    """Tasks follow the same replace semantics (Supported only names contact
    and calendar elements, so nothing is ever ghosted for tasks) -- except the two elements
    [MS-ASTASK] 3.2.5.3.1 / 3.2.5.3.2 carve out: an omitted Importance (and a set ReminderSet) is
    kept, never deleted (tests/eas/test_tasks.py)."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.TASKS)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Tasks", "Subject", text="File taxes"))
    app.add(Element("Tasks", "Importance", text="2"))
    app.add(Element("Tasks", "DueDate", text="20260710T090000"))
    app.add(Element("Tasks", "Complete", text="0"))
    result = await eas_client.sync_add(fid, key, "cli-g4", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Tasks", "Subject", text="File taxes"))
    change_app.add(Element("Tasks", "Complete", text="1"))
    change_app.add(Element("Tasks", "DateCompleted", text="20260710T100000"))
    await _change(eas_client, fid, key, server_id, change_app)

    with session_scope(factory) as session:
        task = session.scalar(select(Item).where(Item.message_class == "IPM.Task"))
        assert task is not None
        assert task.subject == "File taxes"  # sent -> kept
        props = {p.prop_key: p.value_text for p in task.properties}
        assert props["eas:Tasks:Complete"] == "1"  # sent -> applied
        assert props["eas:Tasks:DateCompleted"] == "20260710T100000"  # sent -> added
        assert props["eas:Tasks:Importance"] == "2"  # omitted -> KEPT ([MS-ASTASK] 3.2.5.3.1)
        assert "eas:Tasks:DueDate" not in props  # omitted -> deleted


async def test_note_change_with_empty_subject_clears_it(eas: Fixture) -> None:
    """Sent-but-empty is a clear; the omitted Body is preserved (R878)."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.NOTES)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = await _prime(eas_client, fid)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Notes", "Subject", text="Draft"))
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="scribbles"))
    result = await eas_client.sync_add(fid, key, "cli-g5", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Notes", "Subject"))  # present but empty -> clear
    await _change(eas_client, fid, key, server_id, change_app)

    with session_scope(factory) as session:
        note = session.scalar(select(Item).where(Item.message_class == "IPM.StickyNote"))
        assert note is not None
        assert note.subject == ""  # sent empty -> cleared
        assert note.body == "scribbles"  # omitted Body -> unchanged (R878)


async def test_calendar_change_keeps_full_replace_semantics(eas: Fixture) -> None:
    """A calendar element the client declared in airsync:Supported is NOT ghosted, so a Change
    that omits it deletes it ([MS-ASCMD] 2.2.3.179 rule 2). Without a Supported element a 16.x
    Change ghosts every calendar element instead (tests/eas/test_eas_calendar_ghosting.py):
    [MS-ASCMD] 2.2.3.24 / [MS-ASCAL] "all top-level Calendar class elements are ghosted when
    they are not present". This test used to send no Supported element and pin the full
    replace that is now the declared-Supported behaviour."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    supported = Element("AirSync", "Supported")
    for tag in ("Subject", "StartTime", "EndTime", "Location"):
        supported.add(Element("Calendar", tag))
    key = await _prime(eas_client, fid, supported)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Kickoff"))
    app.add(Element("Calendar", "StartTime", text="20260715T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260715T150000Z"))
    app.add(Element("Calendar", "Location", text="Room 1"))
    result = await eas_client.sync_add(fid, key, "cli-g6", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    # Change without Location, which the client declared (not ghosted): replaced, not merged.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Kickoff"))
    change_app.add(Element("Calendar", "StartTime", text="20260716T140000Z"))
    change_app.add(Element("Calendar", "EndTime", text="20260716T150000Z"))
    await _change(eas_client, fid, key, server_id, change_app)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260716T140000Z"  # change applied
        assert "eas:Calendar:Location" not in props  # replaced, not merged
