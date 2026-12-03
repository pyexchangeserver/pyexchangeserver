"""Calendar appointment (non-recurring) Sync round-trip tests."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.calendar import (
    EXCEPTIONS_KEY,
    _canon_instance_id,
    _instance_id_to_dotted,
    _load_exceptions,
)
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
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


async def test_client_creates_appointment_roundtrips(eas: Fixture) -> None:
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Team standup"))
    app.add(Element("Calendar", "StartTime", text="20260710T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260710T093000Z"))
    app.add(Element("Calendar", "Location", text="Room 1"))
    app.add(Element("Calendar", "BusyStatus", text="2"))
    app.add(Element("Calendar", "AllDayEvent", text="0"))
    app.add(Element("Calendar", "UID", text="evt-123"))
    # A client-generated correlation id: the server parses and ignores it and
    # must NOT echo it back (the Sync ApplicationData XSD forbids ClientUid).
    app.add(Element("Calendar", "ClientUid", text="client-corr-1"))
    result = await eas_client.sync_add(fid, key, "cli-e1", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.subject == "Team standup"
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260710T090000Z"
        assert props["eas:Calendar:Location"] == "Room 1"

    # Sync back down.
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(out, "Subject") == "Team standup"
    assert _text(out, "StartTime") == "20260710T090000Z"
    assert _text(out, "EndTime") == "20260710T093000Z"
    assert _text(out, "BusyStatus") == "2"
    assert out.find("ClientUid") is None


async def test_recurring_appointment_roundtrips(eas: Fixture) -> None:
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Weekly sync"))
    app.add(Element("Calendar", "StartTime", text="20260713T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
    app.add(Element("Calendar", "UID", text="rec-1"))
    rec = app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))  # weekly
    rec.add(Element("Calendar", "Interval", text="1"))
    rec.add(Element("Calendar", "DayOfWeek", text="2"))  # Monday
    rec.add(Element("Calendar", "Occurrences", text="10"))
    await eas_client.sync_add(fid, key, "cli-rec1", app)

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    rec_out = _child(out, "Recurrence")
    assert _text(rec_out, "Type") == "1"
    assert _text(rec_out, "DayOfWeek") == "2"
    assert _text(rec_out, "Occurrences") == "10"
    # Client omitted FirstDayOfWeek; the server MUST supply it for a weekly pattern.
    assert _text(rec_out, "FirstDayOfWeek") == "0"


async def test_recurring_meeting_invite_carries_vtimezone_local_times(eas: Fixture) -> None:
    """A recurring meeting emits DTSTART;TZID local times + VTIMEZONE, not UTC-Z."""
    from email import message_from_bytes
    from email.policy import default as default_policy

    from pyexchangeserver.eas.dataclasses.timezone import encode_timezone
    from pyexchangeserver.store import OutboundMessage

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Timezone", text=encode_timezone("America/New_York", year=2026)))
    app.add(Element("Calendar", "Subject", text="Weekly review"))
    # 14:00 UTC = 10:00 EDT in July; occurrences must stay 10:00 local across DST.
    app.add(Element("Calendar", "StartTime", text="20260713T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T143000Z"))
    rec = app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))  # weekly
    rec.add(Element("Calendar", "Interval", text="1"))
    rec.add(Element("Calendar", "DayOfWeek", text="2"))  # Monday
    attendees = app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    await eas_client.sync_add(fid, key, "cli-rectz1", app)

    with session_scope(factory) as session:
        invite = session.scalar(select(OutboundMessage))
        assert invite is not None
        message = message_from_bytes(bytes(invite.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        ical = part.get_content()
        # Local wall time with TZID, backed by a VTIMEZONE with both DST rules.
        assert "DTSTART;TZID=UTC-0500-DST:20260713T100000" in ical
        assert "DTEND;TZID=UTC-0500-DST:20260713T103000" in ical
        assert "BEGIN:VTIMEZONE" in ical and "TZID:UTC-0500-DST" in ical
        assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU" in ical  # DAYLIGHT rule
        assert "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU" in ical  # STANDARD rule
        assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in ical  # the meeting recurrence itself
        assert "DTSTART:20260713T140000Z" not in ical  # UTC-Z form no longer used


async def test_non_recurring_meeting_invite_is_local_time_with_tzid(eas: Fixture) -> None:
    """A single meeting the organizer placed in a zone is mailed in that zone too: local time with
    a TZID and its VTIMEZONE ([MS-OXCICAL] 2.1.3.1.1.20.8 / .10), not compact UTC. (b19-02: this
    test used to pin UTC-Z, which made every attendee's copy of a one-off zone-less.)"""
    from email import message_from_bytes
    from email.policy import default as default_policy

    from pyexchangeserver.eas.dataclasses.timezone import encode_timezone
    from pyexchangeserver.store import OutboundMessage

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Timezone", text=encode_timezone("America/New_York", year=2026)))
    app.add(Element("Calendar", "Subject", text="One-off"))
    app.add(Element("Calendar", "StartTime", text="20260715T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260715T150000Z"))
    attendees = app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    await eas_client.sync_add(fid, key, "cli-oneoff1", app)

    with session_scope(factory) as session:
        invite = session.scalar(select(OutboundMessage))
        assert invite is not None
        message = message_from_bytes(bytes(invite.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        ical = part.get_content()
        # 14:00 UTC = 10:00 EDT on 15 July.
        assert "DTSTART;TZID=UTC-0500-DST:20260715T100000" in ical
        assert "DTEND;TZID=UTC-0500-DST:20260715T110000" in ical
        assert "BEGIN:VTIMEZONE" in ical and "TZID:UTC-0500-DST" in ical
        assert "DTSTART:20260715T140000Z" not in ical
        assert "RRULE:FREQ=WEEKLY" not in ical  # still a one-off


async def test_creating_a_meeting_queues_imip_invites(eas: Fixture) -> None:
    from pyexchangeserver.store import OutboundMessage, Recipient

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Project kickoff"))
    app.add(Element("Calendar", "StartTime", text="20260715T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260715T150000Z"))
    app.add(Element("Calendar", "Location", text="Boardroom"))
    app.add(Element("Calendar", "BusyStatus", text="2"))
    attendees = app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    a1.add(Element("Calendar", "AttendeeType", text="1"))
    await eas_client.sync_add(fid, key, "cli-mtg1", app)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        # Attendee stored, organizer + UID + MeetingStatus filled by the server.
        recips = session.scalars(select(Recipient).where(Recipient.item_id == appt.id)).all()
        assert [r.email_address for r in recips] == ["bob@remote.example"]
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:OrganizerEmail"] == "alice@example.com"
        assert props["eas:Calendar:MeetingStatus"] == "1"
        assert props["eas:Calendar:UID"]

        # An iMIP REQUEST is queued to the attendee.
        invite = session.scalar(select(OutboundMessage))
        assert invite is not None
        assert invite.envelope_from == "alice@example.com"
        from email import message_from_bytes
        from email.policy import default as default_policy

        message = message_from_bytes(bytes(invite.mime_blob), policy=default_policy)
        calendar_part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        assert calendar_part.get_param("method") == "REQUEST"
        # unfolded: the ATTENDEE line is longer than 75 octets and is folded (RFC 5545 3.1)
        ical = re.sub(r"\r?\n[ \t]", "", calendar_part.get_content())
        assert "METHOD:REQUEST" in ical
        assert "SUMMARY:Project kickoff" in ical
        assert "DTSTART:20260715T140000Z" in ical
        assert "ATTENDEE;CN=Bob" in ical and "mailto:bob@remote.example" in ical
        assert "ORGANIZER;CN=" in ical

    # The meeting serializes back with its attendee.
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    attendee = _child(out, "Attendees", "Attendee")
    assert _text(attendee, "Email") == "bob@remote.example"
    assert _text(out, "MeetingStatus") == "1"


async def test_corrupt_timezone_blob_falls_back_to_utc_invite(eas: Fixture) -> None:
    """A 172-byte blob with out-of-range fields must not fail the Sync Add."""
    import base64
    import struct
    from email import message_from_bytes
    from email.policy import default as default_policy

    from pyexchangeserver.store import OutboundMessage

    raw = bytearray(172)
    struct.pack_into("<l", raw, 0, 300)
    struct.pack_into("<8H", raw, 68, 0, 11, 0, 1, 2, 0, 0, 0)
    struct.pack_into("<8H", raw, 152, 0, 13, 9, 0, 25, 0, 0, 0)  # month=13 dow=9 hour=25
    struct.pack_into("<l", raw, 168, -60)
    bad_blob = base64.b64encode(bytes(raw)).decode("ascii")

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Timezone", text=bad_blob))
    app.add(Element("Calendar", "Subject", text="Robust"))
    app.add(Element("Calendar", "StartTime", text="20260713T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T143000Z"))
    rec = app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))
    rec.add(Element("Calendar", "DayOfWeek", text="2"))
    attendees = app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    result = await eas_client.sync_add(fid, key, "cli-bad-tz", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"  # not a 500

    with session_scope(factory) as session:
        invite = session.scalar(select(OutboundMessage))
        assert invite is not None
        message = message_from_bytes(bytes(invite.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        ical = part.get_content()
        assert "DTSTART:20260713T140000Z" in ical  # UTC-Z fallback
        assert "BEGIN:VTIMEZONE" not in ical


async def _add_weekly_series(eas_client: EasClient, fid: str) -> tuple[str, str]:
    """Add a 10-occurrence weekly series; return (server_id, next sync key)."""
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Weekly sync"))
    app.add(Element("Calendar", "StartTime", text="20260713T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
    app.add(Element("Calendar", "Location", text="Room 1"))
    rec = app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))  # weekly
    rec.add(Element("Calendar", "Interval", text="1"))
    rec.add(Element("Calendar", "DayOfWeek", text="2"))  # Monday
    rec.add(Element("Calendar", "Occurrences", text="10"))
    result = await eas_client.sync_add(fid, key, "cli-series1", app)
    add_resp = _child(result, "Responses", "Add")
    return _text(add_resp, "ServerId"), _text(result, "SyncKey")


async def _series_change(
    eas_client: EasClient,
    fid: str,
    new_key: str,
    server_id: str,
    *,
    subject: str = "Weekly sync",
    start: str = "20260713T090000Z",
    end: str = "20260713T093000Z",
    interval: str = "1",
    occurrences: str = "10",
    first_day_of_week: str | None = None,
) -> None:
    """Send a 16.x series-level Change (no InstanceId): the full item + recurrence."""
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text=subject))
    change_app.add(Element("Calendar", "StartTime", text=start))
    change_app.add(Element("Calendar", "EndTime", text=end))
    change_app.add(Element("Calendar", "Location", text="Room 1"))
    rec = change_app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))  # weekly
    rec.add(Element("Calendar", "Interval", text=interval))
    rec.add(Element("Calendar", "DayOfWeek", text="2"))
    rec.add(Element("Calendar", "Occurrences", text=occurrences))
    if first_day_of_week is not None:
        rec.add(Element("Calendar", "FirstDayOfWeek", text=first_day_of_week))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)


async def test_occurrence_change_preserves_recurring_master(eas: Fixture) -> None:
    """A 16.x Change + airsyncbase:InstanceId edits ONE occurrence: the master's
    recurrence and scalars must survive, and the edit lands as an exception."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        cn_before = appt.change_number

    # Move the 2026-07-20 occurrence by one hour and retitle it.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Weekly sync (moved)"))
    change_app.add(Element("Calendar", "StartTime", text="20260720T100000Z"))
    change_app.add(Element("Calendar", "EndTime", text="20260720T103000Z"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    # [MS-ASAIRS] 2.2.2.25: the InstanceId is a child of the Change, beside the ServerId.
    change.add(Element("AirSyncBase", "InstanceId", text="20260720T090000Z"))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        # The recurring master is untouched: series pattern and scalars intact.
        recurrence = json.loads(props["eas:Calendar:_recurrence"] or "{}")
        assert recurrence["type"] == 1
        assert recurrence["day_of_week"] == 2
        assert recurrence["occurrences"] == 10
        assert appt.subject == "Weekly sync"
        assert props["eas:Calendar:StartTime"] == "20260713T090000Z"
        assert props["eas:Calendar:Location"] == "Room 1"
        # The occurrence edit landed as an exception keyed by InstanceId.
        exceptions = json.loads(props["eas:Calendar:_exceptions"] or "{}")
        entry = exceptions["20260720T090000Z"]
        assert entry["Subject"] == "Weekly sync (moved)"
        assert entry["StartTime"] == "20260720T100000Z"
        assert entry["EndTime"] == "20260720T103000Z"
        # The item re-syncs: the store service bumped its change number.
        assert appt.change_number > cn_before

    # A second edit of the same occurrence updates its exception in place.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "StartTime", text="20260720T110000Z"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    # [MS-ASAIRS] 2.2.2.25: the InstanceId is a child of the Change, beside the ServerId.
    change.add(Element("AirSyncBase", "InstanceId", text="20260720T090000Z"))
    change.add(change_app)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props["eas:Calendar:_exceptions"] or "{}")
        assert list(exceptions) == ["20260720T090000Z"]
        assert exceptions["20260720T090000Z"]["StartTime"] == "20260720T110000Z"
        assert exceptions["20260720T090000Z"]["Subject"] == "Weekly sync (moved)"


async def test_occurrence_delete_preserves_recurring_master(eas: Fixture) -> None:
    """A 16.x Delete + airsyncbase:InstanceId removes ONE occurrence: the master
    survives with a Deleted exception instead of losing the whole series."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=server_id))
    delete.add(Element("AirSyncBase", "InstanceId", text="20260727T090000Z"))
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None  # the master was not deleted (nor moved to Trash)
        assert appt.subject == "Weekly sync"
        props = {p.prop_key: p.value_text for p in appt.properties}
        recurrence = json.loads(props["eas:Calendar:_recurrence"] or "{}")
        assert recurrence["occurrences"] == 10
        exceptions = json.loads(props["eas:Calendar:_exceptions"] or "{}")
        assert exceptions["20260727T090000Z"] == {"Deleted": True}


async def _fetch_appointment(eas_client: EasClient, fid: str) -> Element:
    """Fresh Sync(0)→Sync round-trip; return the appointment's ApplicationData."""
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    return _child(read, "Commands", "Add", "ApplicationData")


def _seed_exceptions(factory: sessionmaker[Session], raw: str) -> None:
    """Set the stored EXCEPTIONS_KEY on the sole appointment to a raw JSON string."""
    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        prop = next((p for p in appt.properties if p.prop_key == EXCEPTIONS_KEY), None)
        if prop is None:
            appt.properties.append(
                ItemProperty(prop_key=EXCEPTIONS_KEY, prop_type=0x1F, value_text=raw)
            )
        else:
            prop.value_text = raw


async def test_occurrence_change_serializes_exceptions_element(eas: Fixture) -> None:
    """An occurrence edit serializes back as a calendar:Exception carrying the
    dotted airsyncbase:InstanceId and the edited whitelisted scalars."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Weekly sync (moved)"))
    change_app.add(Element("Calendar", "StartTime", text="20260720T100000Z"))
    change_app.add(Element("Calendar", "EndTime", text="20260720T103000Z"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    # [MS-ASAIRS] 2.2.2.25: the InstanceId is a child of the Change, beside the ServerId.
    change.add(Element("AirSyncBase", "InstanceId", text="20260720T090000Z"))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    out = await _fetch_appointment(eas_client, fid)
    # The master is still recurring, and the edit rides as a per-occurrence Exception.
    assert out.find("Recurrence") is not None
    exceptions = _child(out, "Exceptions")
    exc = _child(exceptions, "Exception")
    # InstanceId is emitted in the dotted-ISO form real 16.x devices send.
    assert _text(exc, "InstanceId") == "2026-07-20T09:00:00.000Z"
    assert _text(exc, "Subject") == "Weekly sync (moved)"
    assert _text(exc, "StartTime") == "20260720T100000Z"
    assert _text(exc, "EndTime") == "20260720T103000Z"
    assert exc.find("Deleted") is None


async def test_occurrence_delete_serializes_deleted_exception(eas: Fixture) -> None:
    """A deleted occurrence serializes as an Exception carrying Deleted "1"."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=server_id))
    delete.add(Element("AirSyncBase", "InstanceId", text="20260727T090000Z"))
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    out = await _fetch_appointment(eas_client, fid)
    exc = _child(out, "Exceptions", "Exception")
    assert _text(exc, "Deleted") == "1"
    assert _text(exc, "InstanceId") == "2026-07-27T09:00:00.000Z"


async def test_non_recurring_item_never_serializes_exceptions(eas: Fixture) -> None:
    """Exceptions is schema-invalid on a non-recurring item — even a stray
    stored EXCEPTIONS_KEY must not surface an Exceptions element."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="One-off"))
    app.add(Element("Calendar", "StartTime", text="20260710T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260710T093000Z"))
    await eas_client.sync_add(fid, key, "cli-oneoff", app)
    _seed_exceptions(factory, '{"20260710T090000Z": {"Subject": "stray"}}')

    out = await _fetch_appointment(eas_client, fid)
    assert out.find("Recurrence") is None
    assert out.find("Exceptions") is None


async def test_exception_omits_non_whitelisted_scalars(eas: Fixture) -> None:
    """Only the whitelisted scalars are emitted inside an Exception; a stored
    Timezone (schema-invalid child that can wedge a device) stays in storage. The
    scalar Location rides as a structured airsyncbase:Location/DisplayName."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    await _add_weekly_series(eas_client, fid)
    _seed_exceptions(
        factory,
        json.dumps(
            {
                "20260720T090000Z": {
                    "Subject": "moved",
                    "Timezone": "some-blob",
                    "UID": "rec-1",
                    "Location": "Room 9",
                }
            }
        ),
    )

    out = await _fetch_appointment(eas_client, fid)
    exc = _child(out, "Exceptions", "Exception")
    assert _text(exc, "Subject") == "moved"
    assert exc.find("Timezone") is None
    assert exc.find("UID") is None
    # Location rides as the structured airsyncbase:Location container.
    assert _text(_child(exc, "Location"), "DisplayName") == "Room 9"


async def test_corrupt_exceptions_row_still_serializes_item(eas: Fixture) -> None:
    """Serialize must never raise on exception data — it runs on every Sync
    fetch of a Calendar folder. A corrupt JSON row drops to no Exceptions; a valid
    entry under a garbage (unparseable) key still serializes with the key verbatim."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    await _add_weekly_series(eas_client, fid)

    # Corrupt JSON blob: the rest of the item still serializes, no Exceptions element.
    _seed_exceptions(factory, "{not valid json")
    out = await _fetch_appointment(eas_client, fid)
    assert _text(out, "Subject") == "Weekly sync"
    assert out.find("Recurrence") is not None
    assert out.find("Exceptions") is None

    # A valid entry under a garbage key: the key passes through verbatim, Sync stays 200.
    _seed_exceptions(factory, json.dumps({"not-a-date": {"Subject": "garbage-key"}}))
    out = await _fetch_appointment(eas_client, fid)
    exc = _child(out, "Exceptions", "Exception")
    assert _text(exc, "InstanceId") == "not-a-date"
    assert _text(exc, "Subject") == "garbage-key"


async def test_occurrence_change_captures_body_and_attendees(eas: Fixture) -> None:
    """A 16.x occurrence Change carrying airsyncbase:Body + calendar:Attendees
    stores Body(Data+Type) and Attendees into the exception entry ([MS-ASCAL] 2.2.2.20)."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Weekly sync (moved)"))
    body = change_app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="Bring the slides"))
    attendees = change_app.add(Element("Calendar", "Attendees"))
    attendee = attendees.add(Element("Calendar", "Attendee"))
    attendee.add(Element("Calendar", "Email", text="bob@example.com"))
    attendee.add(Element("Calendar", "Name", text="Bob"))
    attendee.add(Element("Calendar", "AttendeeStatus", text="2"))
    attendee.add(Element("Calendar", "AttendeeType", text="1"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    # [MS-ASAIRS] 2.2.2.25: the InstanceId is a child of the Change, beside the ServerId.
    change.add(Element("AirSyncBase", "InstanceId", text="20260720T090000Z"))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props[EXCEPTIONS_KEY] or "{}")
        entry = exceptions["20260720T090000Z"]
        assert entry["Subject"] == "Weekly sync (moved)"
        assert entry["Body"] == {"Data": "Bring the slides", "Type": 1}
        assert entry["Attendees"] == [
            {
                "Email": "bob@example.com",
                "Name": "Bob",
                "AttendeeStatus": 2,
                "AttendeeType": 1,
            }
        ]


async def test_exception_serializes_body_and_attendees(eas: Fixture) -> None:
    """A stored Body/Attendees entry round-trips out as airsyncbase:Body and
    calendar:Attendees children INSIDE the calendar:Exception."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    await _add_weekly_series(eas_client, fid)
    _seed_exceptions(
        factory,
        json.dumps(
            {
                "20260720T090000Z": {
                    "Subject": "moved",
                    "Body": {"Data": "Bring the slides", "Type": 1},
                    "Attendees": [
                        {
                            "Email": "bob@example.com",
                            "Name": "Bob",
                            "AttendeeStatus": 2,
                            "AttendeeType": 1,
                        }
                    ],
                }
            }
        ),
    )

    out = await _fetch_appointment(eas_client, fid)
    exc = _child(out, "Exceptions", "Exception")
    assert _text(exc, "Subject") == "moved"
    body = _child(exc, "Body")
    assert _text(body, "Type") == "1"
    assert _text(body, "Data") == "Bring the slides"
    assert _text(body, "EstimatedDataSize") == str(len(b"Bring the slides"))
    attendee = _child(exc, "Attendees", "Attendee")
    assert _text(attendee, "Email") == "bob@example.com"
    assert _text(attendee, "Name") == "Bob"
    assert _text(attendee, "AttendeeStatus") == "2"
    assert _text(attendee, "AttendeeType") == "1"


async def test_scalar_only_exception_emits_no_body_or_attendees(eas: Fixture) -> None:
    """A scalar-only exception emits no Body/Attendees, and a Body/Attendees-
    bearing entry does NOT leak schema-invalid (non-whitelisted) scalar children."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    await _add_weekly_series(eas_client, fid)
    _seed_exceptions(
        factory,
        json.dumps(
            {
                "20260720T090000Z": {"Subject": "moved"},
                "20260727T090000Z": {
                    "Subject": "moved again",
                    "Timezone": "some-blob",
                    "Body": {"Data": "Bring the slides", "Type": 1},
                    "Attendees": [{"Email": "bob@example.com", "Name": "Bob"}],
                },
            }
        ),
    )

    out = await _fetch_appointment(eas_client, fid)
    exceptions = _child(out, "Exceptions")
    scalar_only, body_bearing = exceptions.children
    assert _text(scalar_only, "InstanceId") == "2026-07-20T09:00:00.000Z"
    assert scalar_only.find("Body") is None
    assert scalar_only.find("Attendees") is None

    assert _text(body_bearing, "InstanceId") == "2026-07-27T09:00:00.000Z"
    assert body_bearing.find("Timezone") is None  # non-whitelisted scalar stays in storage
    assert _text(_child(body_bearing, "Body"), "Data") == "Bring the slides"
    assert _text(_child(body_bearing, "Attendees", "Attendee"), "Email") == "bob@example.com"


async def test_series_change_without_instance_id_updates_whole_item(eas: Fixture) -> None:
    """Control: a Change WITHOUT InstanceId keeps 16.x full-replace semantics —
    the master itself (scalars and recurrence) is updated, no exception recorded."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    # 16.x series-level Change: the full item, recurrence included.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Weekly sync v2"))
    change_app.add(Element("Calendar", "StartTime", text="20260713T100000Z"))
    change_app.add(Element("Calendar", "EndTime", text="20260713T103000Z"))
    change_app.add(Element("Calendar", "Location", text="Room 2"))
    rec = change_app.add(Element("Calendar", "Recurrence"))
    rec.add(Element("Calendar", "Type", text="1"))
    rec.add(Element("Calendar", "Interval", text="2"))  # every other week now
    rec.add(Element("Calendar", "DayOfWeek", text="2"))
    rec.add(Element("Calendar", "Occurrences", text="5"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        # The whole item was updated in place, not recorded as an exception.
        assert appt.subject == "Weekly sync v2"
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260713T100000Z"
        assert props["eas:Calendar:Location"] == "Room 2"
        recurrence = json.loads(props["eas:Calendar:_recurrence"] or "{}")
        assert recurrence["interval"] == 2
        assert recurrence["occurrences"] == 5
        assert "eas:Calendar:_exceptions" not in props


async def test_series_change_without_exceptions_is_property_set_noop(eas: Fixture) -> None:
    """No-op guard: on a series Change of an exception-free item (the path every
    calendar Change rides), the snapshot/restore must add no ``_exceptions`` key — the
    resulting property set is identical to today's behaviour."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    # Same recurrence + same StartTime — the same-series branch — but no stored edits.
    await _series_change(eas_client, fid, new_key, server_id, subject="Weekly sync renamed")

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.subject == "Weekly sync renamed"
        props = {p.prop_key: p.value_text for p in appt.properties}
        recurrence = json.loads(props["eas:Calendar:_recurrence"] or "{}")
        assert recurrence["occurrences"] == 10
        assert EXCEPTIONS_KEY not in props  # no exceptions existed, none fabricated


async def test_series_retitle_keeps_stored_occurrence_exceptions(eas: Fixture) -> None:
    """A series-level Change resending the SAME recurrence (a mere retitle)
    must NOT wipe stored per-occurrence edits — the S-tier "reverting across devices"
    hole ([MS-ASCAL] per-occurrence exception model)."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)
    _seed_exceptions(
        factory,
        json.dumps({"20260720T090000Z": {"Subject": "moved", "StartTime": "20260720T100000Z"}}),
    )

    await _series_change(eas_client, fid, new_key, server_id, subject="Weekly sync renamed")

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.subject == "Weekly sync renamed"  # the retitle landed
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props[EXCEPTIONS_KEY] or "{}")
        assert exceptions["20260720T090000Z"]["Subject"] == "moved"  # exception survived
        assert exceptions["20260720T090000Z"]["StartTime"] == "20260720T100000Z"


async def test_series_change_first_day_of_week_echo_keeps_exceptions(eas: Fixture) -> None:
    """Normalization-asymmetry trap: a stored weekly pattern WITHOUT
    FirstDayOfWeek, retitled by a device that echoes back the ``FirstDayOfWeek=0`` we
    serialized, must NOT read as "pattern changed" and drop the exception."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)  # stored: no FirstDayOfWeek
    _seed_exceptions(factory, json.dumps({"20260720T090000Z": {"Subject": "moved"}}))

    await _series_change(
        eas_client, fid, new_key, server_id, subject="Weekly sync v2", first_day_of_week="0"
    )

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props[EXCEPTIONS_KEY] or "{}")
        assert exceptions["20260720T090000Z"]["Subject"] == "moved"


async def test_series_change_moved_start_drops_exceptions(eas: Fixture) -> None:
    """The same recurrence pattern but a moved series StartTime invalidates
    every absolute-UTC InstanceId, so the stored exceptions are dropped."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)
    _seed_exceptions(factory, json.dumps({"20260720T090000Z": {"Subject": "moved"}}))

    await _series_change(
        eas_client,
        fid,
        new_key,
        server_id,
        start="20260714T090000Z",  # series start moved one day
        end="20260714T093000Z",
    )

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260714T090000Z"
        assert EXCEPTIONS_KEY not in props


async def test_series_change_new_pattern_drops_exceptions(eas: Fixture) -> None:
    """A Change with a genuinely different pattern (Interval/Occurrences)
    renames every occurrence, so the stored exceptions are dropped."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)
    import json

    _seed_exceptions(factory, json.dumps({"20260720T090000Z": {"Subject": "moved"}}))

    await _series_change(
        eas_client, fid, new_key, server_id, interval="2", occurrences="5"
    )  # every other week

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        recurrence = json.loads(props["eas:Calendar:_recurrence"] or "{}")
        assert recurrence["interval"] == 2
        assert EXCEPTIONS_KEY not in props


async def test_change_preserves_server_owned_meeting_props(eas: Fixture) -> None:
    """A 16.x Change (which MUST NOT resend UID/organizer) keeps them intact."""
    from pyexchangeserver.store import Item

    factory, client = eas
    fid = _calendar_fid(factory)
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
    result = await eas_client.sync_add(fid, key, "cli-upd1", app)
    add_resp = _child(result, "Responses", "Add")
    server_id = _text(add_resp, "ServerId")
    new_key = _text(result, "SyncKey")

    # Change: full item, but per 16.x without UID/Organizer/MeetingStatus.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "Subject", text="Kickoff (moved)"))
    change_app.add(Element("Calendar", "StartTime", text="20260716T140000Z"))
    change_app.add(Element("Calendar", "EndTime", text="20260716T150000Z"))
    attendees = change_app.add(Element("Calendar", "Attendees"))
    a1 = attendees.add(Element("Calendar", "Attendee"))
    a1.add(Element("Calendar", "Email", text="bob@remote.example"))
    a1.add(Element("Calendar", "Name", text="Bob"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.subject == "Kickoff (moved)"
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260716T140000Z"  # change applied
        # Server-owned identity survived the property-clearing update.
        assert props["eas:Calendar:UID"]
        assert props["eas:Calendar:OrganizerEmail"] == "alice@example.com"
        assert props["eas:Calendar:MeetingStatus"] == "1"


def _ns_child(element: Element, ns: str, tag: str) -> Element | None:
    return next((c for c in element.children if c.ns == ns and c.tag == tag), None)


async def test_structured_airsyncbase_location_roundtrips(eas: Fixture) -> None:
    """MS-ASCAL S01_TC01 mirror: a 16.1 client adds a STRUCTURED
    airsyncbase:Location (not the scalar calendar:Location); its DisplayName must
    survive the Sync add and come back as airsyncbase:Location/DisplayName, and
    the scalar calendar:Location must NOT be emitted (R2135001)."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Structured location"))
    app.add(Element("Calendar", "AllDayEvent", text="0"))
    location = app.add(Element("AirSyncBase", "Location"))
    location.add(Element("AirSyncBase", "DisplayName", text="Conference Room A"))
    location.add(Element("AirSyncBase", "LocationUri", text="http://loc/room-a"))
    await eas_client.sync_add(fid, key, "cli-loc1", app)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        # The DisplayName is preserved (not flattened into an empty scalar).
        assert "eas:Calendar:_location" in props
        assert "Conference Room A" in (props["eas:Calendar:_location"] or "")
        # The scalar-Location key is not written for a structured Location.
        assert "eas:Calendar:Location" not in props

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    structured = _ns_child(out, "AirSyncBase", "Location")
    assert structured is not None
    assert _text(structured, "DisplayName") == "Conference Room A"
    assert _text(structured, "LocationUri") == "http://loc/room-a"
    # 16.x uses airsyncbase:Location instead of the scalar calendar:Location.
    assert _ns_child(out, "Calendar", "Location") is None
    # AllDayEvent round-trips (MS-ASCAL_R85), and EndTime is always present
    # (MS-ASCAL_R235) even for an item the client gave no times.
    assert _text(out, "AllDayEvent") == "0"
    assert out.find("EndTime") is not None


async def test_location_less_calendar_item_still_emits_location_and_times(eas: Fixture) -> None:
    """MS-ASCAL S01_TC02/TC03 mirror: an item with no Location and no times must
    still come back with an (empty) airsyncbase:Location container — the
    conformance client dereferences it without a null guard — plus StartTime and
    EndTime (MS-ASCAL_R235)."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Sensitivity only"))
    app.add(Element("Calendar", "Sensitivity", text="2"))
    await eas_client.sync_add(fid, key, "cli-noloc1", app)

    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    out = _child(read, "Commands", "Add", "ApplicationData")
    # An airsyncbase:Location container is present but empty (no DisplayName).
    structured = _ns_child(out, "AirSyncBase", "Location")
    assert structured is not None
    assert structured.find("DisplayName") is None
    # StartTime/EndTime synthesized so the response is R235-legal.
    assert out.find("StartTime") is not None
    assert out.find("EndTime") is not None
    assert _text(out, "Sensitivity") == "2"  # scalar round-trip (MS-ASCAL_R612)


async def test_calendar_add_without_end_time_returns_add_status_6(eas: Fixture) -> None:
    """S19_TC24 mirror ([MS-ASCMD] R4440): a calendar Add whose EndTime is
    empty (the suite sends <EndTime/>) is a malformed item — the per-command
    Responses>Add carries Status 6 and no ServerId, and nothing is created."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="No end"))
    app.add(Element("Calendar", "Location", text="Room 11"))
    app.add(Element("Calendar", "EndTime"))  # present but empty
    result = await eas_client.sync_add(fid, key, "cli-noend-1", app)

    add_resp = _child(result, "Responses", "Add")
    assert [c.tag for c in add_resp.children] == ["ClientId", "Status"]
    assert _text(add_resp, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item).where(Item.message_class == "IPM.Appointment")) is None


# --- B3.0 stored-exception model: InstanceId canon + robust load ------------- #


def test_canon_instance_id_accepts_both_forms() -> None:
    # Real 16.x devices send dotted-ISO with milliseconds ([MS-ASCMD] 2.2.3.87.2).
    assert _canon_instance_id("2026-07-20T09:00:00.000Z") == "20260720T090000Z"
    # Dotted-ISO without the millisecond fraction also normalizes.
    assert _canon_instance_id("2026-07-20T09:00:00Z") == "20260720T090000Z"
    # An already-compact id (our fixtures, stored StartTime) passes through.
    assert _canon_instance_id("20260720T090000Z") == "20260720T090000Z"
    # Anything parsing as neither is returned verbatim, never raising.
    assert _canon_instance_id("not-a-date") == "not-a-date"


def test_instance_id_to_dotted_is_inverse() -> None:
    assert _instance_id_to_dotted("20260720T090000Z") == "2026-07-20T09:00:00.000Z"
    # A non-compact (already-dotted or garbage) key passes through verbatim.
    assert _instance_id_to_dotted("2026-07-20T09:00:00.000Z") == "2026-07-20T09:00:00.000Z"
    assert _instance_id_to_dotted("not-a-date") == "not-a-date"


def _item_with_exceptions(raw: str) -> Item:
    return Item(properties=[ItemProperty(prop_key=EXCEPTIONS_KEY, prop_type=0x1F, value_text=raw)])


def test_load_exceptions_canonicalizes_dotted_keys() -> None:
    item = _item_with_exceptions('{"2026-07-20T09:00:00.000Z": {"Subject": "moved"}}')
    assert _load_exceptions(item) == {"20260720T090000Z": {"Subject": "moved"}}


def test_load_exceptions_collision_lexicographically_later_raw_key_wins() -> None:
    # A dotted legacy key and a new compact key name the SAME occurrence; they unify
    # to one entry and the lexicographically-later raw key ("2026..." < "2026072...")
    # wins deterministically.
    item = _item_with_exceptions(
        '{"2026-07-20T09:00:00.000Z": {"Subject": "dotted"},'
        ' "20260720T090000Z": {"Subject": "compact"}}'
    )
    loaded = _load_exceptions(item)
    assert list(loaded) == ["20260720T090000Z"]
    assert loaded["20260720T090000Z"] == {"Subject": "compact"}


def test_load_exceptions_corrupt_row_never_raises() -> None:
    # A corrupt/non-object blob must read as no exceptions, not raise (post-B3.1 this
    # runs on every Calendar Sync fetch — a raise would 500-loop the device).
    assert _load_exceptions(_item_with_exceptions("{not valid json")) == {}
    assert _load_exceptions(_item_with_exceptions("[1, 2, 3]")) == {}
    assert _load_exceptions(_item_with_exceptions("")) == {}


async def test_legacy_dotted_exception_unifies_with_compact_occurrence_edit(eas: Fixture) -> None:
    """A pre-B3 row stored the InstanceId verbatim, so a device may hold a dotted-ISO
    key. Occurrence-editing the SAME occurrence with a compact id must land ONE entry,
    not two — the dotted entry survives and merges into the compact edit."""
    import json

    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id, new_key = await _add_weekly_series(eas_client, fid)

    # Seed a legacy dotted-key exception directly on the stored master.
    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        appt.properties.append(
            ItemProperty(
                prop_key=EXCEPTIONS_KEY,
                prop_type=0x1F,
                value_text=json.dumps({"2026-07-20T09:00:00.000Z": {"Subject": "seeded"}}),
            )
        )

    # Now edit the same occurrence with the COMPACT InstanceId, changing only the time.
    change_app = Element("AirSync", "ApplicationData")
    change_app.add(Element("Calendar", "StartTime", text="20260720T100000Z"))
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    # [MS-ASAIRS] 2.2.2.25: the InstanceId is a child of the Change, beside the ServerId.
    change.add(Element("AirSyncBase", "InstanceId", text="20260720T090000Z"))
    change.add(change_app)
    await eas_client.sync(fid, new_key, commands=commands, body_type=1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        exceptions = json.loads(props[EXCEPTIONS_KEY] or "{}")
        # ONE unified entry under the canonical compact key: seeded Subject survived
        # AND the compact edit's StartTime merged in.
        assert list(exceptions) == ["20260720T090000Z"]
        assert exceptions["20260720T090000Z"]["Subject"] == "seeded"
        assert exceptions["20260720T090000Z"]["StartTime"] == "20260720T100000Z"


async def test_recurrence_first_day_of_week_outside_0_to_6_is_status_6(eas: Fixture) -> None:
    """[MS-ASCAL] R53914 (S01_TC23): FirstDayOfWeek is 0..6; 7 is a per-command Add Status 6 and
    nothing is stored. 0..6 stay accepted."""
    factory, client = eas
    fid = _calendar_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    statuses = []
    for n, first_day in enumerate(["7", "-1", "x", "0", "6"]):
        app = Element("AirSync", "ApplicationData")
        app.add(Element("Calendar", "Subject", text=f"first day {first_day}"))
        app.add(Element("Calendar", "StartTime", text="20260713T090000Z"))
        app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
        rec = app.add(Element("Calendar", "Recurrence"))
        rec.add(Element("Calendar", "Type", text="1"))
        rec.add(Element("Calendar", "Interval", text="1"))
        rec.add(Element("Calendar", "DayOfWeek", text="2"))
        rec.add(Element("Calendar", "FirstDayOfWeek", text=first_day))
        result = await eas_client.sync_add(fid, key, f"cli-fdow{n}", app)
        statuses.append(_text(_child(result, "Responses", "Add"), "Status"))
        key = _text(result, "SyncKey")
    assert statuses == ["6", "6", "6", "1", "1"]
    with session_scope(factory) as session:
        subjects = sorted(
            item.subject or ""
            for item in session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
        )
    assert subjects == ["first day 0", "first day 6"]
