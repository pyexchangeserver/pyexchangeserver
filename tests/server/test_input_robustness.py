"""Malformed client input degrades to a Status code / default — never an HTTP 500.

Client input is WBXML-decoded element text; the spec-correct rejection is a
Status element in the response body. These tests drive the real app in-process:
the EasClient raises on any non-200, so a passing Status assertion also proves
the handler did not crash.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.recurrence import Recurrence
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.calendar import RECURRENCE_KEY
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    Recipient,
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


async def test_non_numeric_recurrence_interval_degrades_to_default(eas: Fixture) -> None:
    """<Interval>weekly</Interval> must not 500 the Sync; it falls back to 1."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Weekly sync"))
    app.add(Element("Calendar", "StartTime", text="20260713T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
    rec = app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))  # weekly
    rec.add(Element("Calendar", "Interval", text="weekly"))  # non-numeric
    rec.add(Element("Calendar", "DayOfWeek", text="2"))
    rec.add(Element("Calendar", "Occurrences", text="5"))
    result = await eas_client.sync_add(fid, key, "cli-badint", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"  # not a 500

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        rec_json = next(p.value_text for p in appt.properties if p.prop_key == RECURRENCE_KEY)
        assert rec_json is not None
        stored = Recurrence.from_json(rec_json)
        assert stored.interval == 1  # documented default, not a crash
        assert stored.occurrences == 5  # the valid fields still parsed


async def test_non_numeric_attendee_status_degrades_to_none(eas: Fixture) -> None:
    """<AttendeeStatus>maybe</AttendeeStatus> must not 500; the column is nullable."""
    factory, client = eas
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Kickoff"))
    app.add(Element("Calendar", "StartTime", text="20260715T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260715T150000Z"))
    attendees = app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    a1.add(Element("Calendar", "AttendeeStatus", text="maybe"))  # non-numeric
    a1.add(Element("Calendar", "AttendeeType", text="2"))
    result = await eas_client.sync_add(fid, key, "cli-badatt", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"  # not a 500

    with session_scope(factory) as session:
        recipient = session.scalar(select(Recipient))
        assert recipient is not None
        assert recipient.attendee_status is None  # degraded, not crashed
        assert recipient.attendee_type == 2  # the valid sibling still parsed


async def test_sync_non_numeric_collection_id_is_status_12(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    result = await eas_client.sync("not-a-number", "0")
    # A collection the server does not have: the folder hierarchy is out of date ([MS-ASCMD]
    # 2.2.3.177.17 Status 12 -> FolderSync), not an item-scope "object not found" (8); not a 500.
    assert _text(result, "Status") == "12"


async def test_get_item_estimate_non_numeric_collection_id_is_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    result = await eas_client.get_item_estimate("not-a-number", "0")
    assert _text(result, "Status") == "2"  # invalid collection, not a 500


async def test_item_operations_non_numeric_ids_are_status_6(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    fetch = await eas_client.fetch_item("not-a-number", "also-not", body_type=1)
    assert _text(fetch, "Status") == "6"  # not found, not a 500


async def test_meeting_response_non_numeric_ids_are_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    response = await eas_client.meeting_response("not-a-number", "also-not", 1)
    result = _child(response, "Result")
    assert _text(result, "Status") == "2"  # invalid request, not a 500
    assert result.find("CalendarId") is None


def test_unknown_charset_invite_still_delivers(session: Session) -> None:
    """A text/calendar part with a bogus charset must not block/500 delivery."""
    create_user(session, "alice@example.com", "pw")
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None

    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:charset-uid",
            "DTSTART:20260720T160000Z",
            "DTEND:20260720T170000Z",
            "SUMMARY:Design review",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    raw = b"\r\n".join(
        [
            b"From: Carol <carol@remote.example>",
            b"To: alice@example.com",
            b"Subject: Design review",
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/alternative; boundary="B1"',
            b"",
            b"--B1",
            b'Content-Type: text/plain; charset="utf-8"',
            b"",
            b"Meeting request",
            b"--B1",
            b'Content-Type: text/calendar; charset="x-bogus-charset"; method=REQUEST',
            b"",
            ical.encode("ascii"),
            b"--B1--",
            b"",
        ]
    )
    item = deliver(session, mailbox, raw)
    assert item.message_class == "IPM.Schedule.Meeting.Request"  # invite recognised
    props = {p.prop_key: p.value_text for p in item.properties}
    assert props["eas:Calendar:StartTime"] == "20260720T160000Z"
    assert props["eas:Calendar:UID"] == "charset-uid"
