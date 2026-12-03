# ruff: noqa: F811  (the eas fixture is imported from its home and used as an argument)
"""v1-01: an invitation carries the organizer's reminder as a VALARM.

[MS-OXCICAL] 2.1.3.1.1.20.62: "If PidLidReminderSet is TRUE, then a VALARM component MUST be
exported" -- TRIGGER a duration of PidLidReminderDelta minutes, ACTION DISPLAY, DESCRIPTION
Reminder -- and the relevance table (2.1.3.1.1) has it on a REQUEST (and not on a REPLY or COUNTER).
The attendee's copy then carries the alert ([MS-ASEMAIL] 2.2.2.63 ``email:Reminder``, in seconds;
EWS ``ReminderMinutesBeforeStart``). MS-ASEMAIL S04_TC02 (R687): the organizer sets 10 minutes, the
attendee's MeetingRequest says 600.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from eas.test_eas_organizer_meetings import (  # noqa: F401  (eas is the fixture)
    BOB,
    CAROL,
    SECOND_MONDAY,
    SERIES_END,
    SERIES_START,
    Fixture,
    _before_the_meetings,  # noqa: F401  (autouse: the meetings are in July 2026)
    _phone,
    _text,
    alice_appointments,
    eas,  # noqa: F401
    meeting_app,
    received,
    sent,
)
from meeting_fidelity_support import ews_as, folder_items, t
from pyexchangeserver.content.imip import (
    OccurrenceOverride,
    Party,
    build_vcalendar,
    parse_vcalendar,
)
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import Folder, Mailbox, session_scope, user_by_address

ORG = Party(email="org@example.test", name="Org")
GUEST = Party(email="guest@example.test", name="Guest")
VALARM = [
    "BEGIN:VALARM",
    "ACTION:DISPLAY",
    "DESCRIPTION:Reminder",
    "TRIGGER;RELATED=START:-PT10M",
    "END:VALARM",
]


def _build(**extra: Any) -> str:
    args: dict[str, Any] = {
        "uid": "v1",
        "dtstamp": "20261001T000000Z",
        "dtstart": "20261020T150000Z",
        "dtend": "20261020T160000Z",
        "summary": "Sync",
        "organizer": ORG,
        "attendees": [GUEST],
    }
    args.update(extra)
    return build_vcalendar(**args)


def _no_reminder(app: Element) -> Element:
    app.children = [c for c in app.children if c.tag != "Reminder"]
    return app


# --------------------------------------------------------------------------- #
# The export
# --------------------------------------------------------------------------- #


def test_a_request_with_a_reminder_carries_one_valarm_in_the_vevent() -> None:
    lines = _build(reminder_minutes=10).split("\r\n")
    start = lines.index("BEGIN:VALARM")
    assert lines[start : start + 5] == VALARM
    assert lines.index("BEGIN:VEVENT") < start < lines.index("END:VEVENT")
    assert lines.count("BEGIN:VALARM") == 1
    assert parse_vcalendar(_build(reminder_minutes=10))["reminder"] == "10"


@pytest.mark.parametrize("minutes", [0, 5, 15, 1440, 10080])
def test_the_trigger_is_the_reminder_in_minutes(minutes: int) -> None:
    assert f"TRIGGER;RELATED=START:-PT{minutes}M" in _build(reminder_minutes=minutes)
    assert parse_vcalendar(_build(reminder_minutes=minutes))["reminder"] == str(minutes)


def test_no_reminder_is_byte_identical_to_today() -> None:
    assert "VALARM" not in _build()
    assert _build(reminder_minutes=None) == _build()


@pytest.mark.parametrize("method", ["CANCEL", "REPLY", "COUNTER"])
def test_only_a_request_carries_the_alarm(method: str) -> None:
    with_alarm = _build(method=method, reminder_minutes=10)
    assert "VALARM" not in with_alarm
    assert with_alarm == _build(method=method)


def test_every_vevent_of_a_series_message_carries_it() -> None:
    overrides = [
        OccurrenceOverride(
            recurrence_id="20261027T150000Z",
            dtstart="20261027T160000Z",
            dtend="20261027T170000Z",
            summary="Sync (moved)",
        )
    ]
    ical = _build(rrule="FREQ=WEEKLY;COUNT=4", overrides=overrides, reminder_minutes=10)
    assert ical.count("BEGIN:VEVENT") == 2 and ical.count("BEGIN:VALARM") == 2


# --------------------------------------------------------------------------- #
# End to end over EAS: the S04_TC02 flow
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def ews_over_eas(eas: Fixture) -> AsyncIterator[TestClient]:  # noqa: F811
    factory, _client = eas
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


async def _bob_folder_message(eas: Fixture, role: str) -> tuple[str, Element]:
    factory, client = eas
    with session_scope(factory) as session:
        user = user_by_address(session, BOB)
        assert user is not None
        fid = session.scalar(
            select(Folder.fid)
            .join(Mailbox, Mailbox.id == Folder.mailbox_id)
            .where(Mailbox.owner_user_id == user.id, Folder.special_role == role)
        )
        assert fid is not None
    bob = EasClient(client, username=BOB, password="pw")
    key = _text(await bob.sync(str(fid), "0"), "SyncKey")
    read = await bob.sync(str(fid), key, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    (add,) = commands.children
    data = add.find("ApplicationData")
    assert data is not None
    return str(fid), data


async def test_s04_tc02_the_organizers_10_minutes_reach_the_attendee_as_600_seconds(
    eas: Fixture, ews_over_eas: TestClient
) -> None:
    phone, factory = await _phone(eas)
    # user1 adds a meeting with user2 and a 10-minute reminder (Sync Add, calendar:Reminder)
    await phone.add(meeting_app(attendees=((BOB, "Bob"),), reminder="10"))

    (invite,) = received(factory, BOB)
    assert invite.method == "REQUEST"
    start = invite.ical.index("BEGIN:VALARM")
    assert invite.ical[start : start + 100].split("\n")[:5] == VALARM

    # user2's Inbox: email:MeetingRequest/email:Reminder is 600 (seconds)
    _fid, request = await _bob_folder_message(eas, "inbox")
    meeting_request = request.find("MeetingRequest")
    assert meeting_request is not None
    assert _text(meeting_request, "Reminder") == "600"

    # ...and the copy on user2's calendar has the alert too (calendar:Reminder, minutes)
    _fid, copy = await _bob_folder_message(eas, "calendar")
    assert _text(copy, "Reminder") == "10"

    # EWS reads the same alert on the request and on the calendar item
    bob = ews_as(ews_over_eas, BOB)
    (message,) = await folder_items(bob, "inbox", "IPM.Schedule.Meeting.Request")
    assert message.findtext(t("ReminderIsSet")) == "true"
    assert message.findtext(t("ReminderMinutesBeforeStart")) == "10"
    (event,) = await folder_items(bob, "calendar", "IPM.Appointment")
    assert event.findtext(t("ReminderMinutesBeforeStart")) == "10"


async def test_a_remote_guest_gets_the_alarm_in_the_mailed_request(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    await phone.add(meeting_app(reminder="30"))
    (mail,) = sent(factory)
    assert mail.to == [CAROL]
    assert mail.lines("TRIGGER") == ["TRIGGER;RELATED=START:-PT30M"]
    assert mail.ical.count("BEGIN:VALARM") == 1


async def test_a_meeting_with_no_reminder_has_no_alarm_and_no_email_reminder(
    eas: Fixture,
) -> None:
    phone, factory = await _phone(eas)
    await phone.add(_no_reminder(meeting_app(attendees=((BOB, "Bob"),))))
    (invite,) = received(factory, BOB)
    assert "VALARM" not in invite.ical
    _fid, request = await _bob_folder_message(eas, "inbox")
    meeting_request = request.find("MeetingRequest")
    assert meeting_request is not None and meeting_request.find("Reminder") is None


async def test_the_cancellation_carries_no_alarm(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=((BOB, "Bob"),), reminder="10"))
    await phone.delete(server_id)
    assert [m.method for m in received(factory, BOB)] == ["REQUEST", "CANCEL"]
    assert "VALARM" in received(factory, BOB)[0].ical
    assert "VALARM" not in received(factory, BOB)[1].ical


async def test_a_recurring_series_and_its_updates_carry_the_alarm(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(
        meeting_app(
            "Weekly",
            start=SERIES_START,
            end=SERIES_END,
            recurrence=True,
            attendees=((CAROL, "Carol"),),
            reminder="10",
        )
    )
    await phone.change_occurrence(
        server_id,
        SECOND_MONDAY,
        Subject="Weekly (moved)",
        StartTime="20260720T100000Z",
        EndTime="20260720T103000Z",
    )
    series, occurrence = sent(factory)
    assert "RRULE" in series.ical and series.ical.count("TRIGGER;RELATED=START:-PT10M") == 1
    assert "RECURRENCE-ID" in occurrence.ical
    assert occurrence.ical.count("TRIGGER;RELATED=START:-PT10M") == 1


async def test_a_mac_style_item_with_the_reminder_stored_as_minutes_maps_the_same(
    eas: Fixture,
) -> None:
    """The Mac creates over EWS (ReminderMinutesBeforeStart 15); it is stored as the same
    calendar:Reminder minutes, so the invitation says PT15M."""
    phone, factory = await _phone(eas)
    await phone.add(meeting_app(reminder="15"))
    (props,) = alice_appointments(factory)
    assert props["eas:Calendar:Reminder"] == "15"
    (mail,) = sent(factory)
    assert "TRIGGER;RELATED=START:-PT15M" in mail.ical
