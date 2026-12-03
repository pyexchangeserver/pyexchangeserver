"""An iPhone-organized meeting sends updates and cancellations; invites carry text.

At EAS 16.x the SERVER mails a meeting's attendees ([MS-ASCAL] 3.1.4.4), and a Sync Change
resends the whole item, so the server has to decide WHETHER a Change is worth mailing. These
tests pin that rule (compare what the attendees can see before and after; SEQUENCE moves only
when mail goes out), the attendee add/remove fan-out (REQUEST to the current list, CANCEL to
just the removed), the Sync Delete CANCEL, the one-occurrence REQUEST/CANCEL (16.x InstanceId ->
RECURRENCE-ID) and the LOCATION / DESCRIPTION every invite built from an appointment carries.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import meetings
from pyexchangeserver.content.imip import (
    Party,
    build_meeting_email,
    build_vcalendar,
    parse_vcalendar,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.timezone import encode_timezone
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import (
    cancel_meeting,
    description_text,
    location_text,
    plain_text,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"  # a LOCAL attendee
CAROL = "carol@remote.example"
DAVE = "dave@remote.example"
START, END = "20260715T140000Z", "20260715T150000Z"
SERIES_START, SERIES_END = "20260713T090000Z", "20260713T093000Z"  # a Monday
SECOND_MONDAY = "20260720T090000Z"
THIRD_MONDAY = "20260727T090000Z"


@pytest.fixture(autouse=True)
def _before_the_meetings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every meeting here is in July 2026. The server does not CANCEL a meeting deleted from a
    phone once it is over, so the clock stands before them: these tests are about what
    is mailed for a meeting that has not happened, not about the real date."""
    monkeypatch.setattr(meetings, "_now", lambda: datetime(2026, 7, 1, tzinfo=UTC))


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _text(element: Element, tag: str) -> str:
    child = element.find(tag)
    assert child is not None and child.text is not None, f"missing <{tag}>"
    return child.text


def _subject_of(command: Element) -> str | None:
    """The Subject in a Sync command's ApplicationData, if it has one."""
    data = command.find("ApplicationData")
    subject = data.find("Subject") if data is not None else None
    return subject.text if subject is not None else None


def _alice_calendar_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert folder is not None
        return str(folder.fid)


@dataclass
class Mail:
    """One iMIP message the server sent: its METHOD, who it went to, and the VCALENDAR."""

    method: str
    to: list[str]
    ical: str

    def lines(self, prefix: str) -> list[str]:
        return [line for line in self.ical.split("\n") if line.startswith(prefix)]

    def line(self, prefix: str) -> str:
        (found,) = self.lines(prefix)
        return found

    @property
    def sequence(self) -> int:
        return int(self.line("SEQUENCE:").split(":", 1)[1])

    def attendees(self) -> list[str]:
        return [line.rsplit("mailto:", 1)[1] for line in self.lines("ATTENDEE")]


def _read_ical(blob: bytes) -> tuple[str, str]:
    message = message_from_bytes(blob, policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    text = part.get_content().replace("\r\n", "\n")
    return str(part.get_param("method")), re.sub(r"\n[ \t]", "", text)  # RFC 5545 unfold


def sent(factory: sessionmaker[Session]) -> list[Mail]:
    """Every message queued for the relay (the REMOTE recipients), oldest first."""
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        mails = []
        for row in rows:
            method, ical = _read_ical(bytes(row.mime_blob))
            mails.append(Mail(method, json.loads(row.envelope_to), ical))
        return mails


def received(factory: sessionmaker[Session], address: str) -> list[Mail]:
    """Every iMIP message delivered into a LOCAL mailbox, oldest first: those still in the Inbox
    and the requests the server retired to Deleted Items when a newer version arrived."""
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folders = [
            folder_by_role(session, mailbox.id, role)
            for role in (SpecialFolder.INBOX, SpecialFolder.DELETED)
        ]
        items = session.scalars(
            select(Item)
            .where(Item.folder_id.in_([f.id for f in folders if f is not None]))
            .where(Item.message_class.startswith("IPM.Schedule.Meeting"))
            .order_by(Item.id)
        )
        mails = []
        for item in items:
            assert item.mime_blob is not None
            method, ical = _read_ical(bytes(item.mime_blob))
            mails.append(Mail(method, [address], ical))
        return mails


def alice_appointments(factory: sessionmaker[Session]) -> list[dict[str, str | None]]:
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        items = session.scalars(
            select(Item).where(
                Item.mailbox_id == mailbox.id, Item.message_class == "IPM.Appointment"
            )
        ).all()
        return [{p.prop_key: p.value_text for p in item.properties} for item in items]


def meeting_app(
    subject: str = "Kickoff",
    *,
    start: str = START,
    end: str = END,
    attendees: Sequence[tuple[str, str]] = ((CAROL, "Carol"),),
    location: str | None = "Boardroom",
    scalar_location: str | None = None,
    notes: str | None = None,
    notes_html: bool = False,
    reminder: str = "15",
    busy: str = "2",
    sensitivity: str = "0",
    recurrence: bool = False,
    timezone: str | None = None,
) -> Element:
    """What an iPhone sends for a meeting (a full item): structured Location, Body, Attendees."""
    app = Element("AirSync", "ApplicationData")
    if timezone is not None:
        app.add(Element("Calendar", "Timezone", text=timezone))
    app.add(Element("Calendar", "Subject", text=subject))
    app.add(Element("Calendar", "StartTime", text=start))
    app.add(Element("Calendar", "EndTime", text=end))
    app.add(Element("Calendar", "AllDayEvent", text="0"))
    app.add(Element("Calendar", "BusyStatus", text=busy))
    app.add(Element("Calendar", "Sensitivity", text=sensitivity))
    app.add(Element("Calendar", "Reminder", text=reminder))
    if location is not None:
        structured = app.add(Element("AirSyncBase", "Location"))
        structured.add(Element("AirSyncBase", "DisplayName", text=location))
    if scalar_location is not None:
        app.add(Element("Calendar", "Location", text=scalar_location))
    if notes is not None:
        body = app.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="2" if notes_html else "1"))
        body.add(Element("AirSyncBase", "Data", text=notes))
    if recurrence:
        rec = app.add(Element("Calendar", "Recurrence"))
        rec.add(Element("Calendar", "Type", text="1"))  # weekly
        rec.add(Element("Calendar", "Interval", text="1"))
        rec.add(Element("Calendar", "DayOfWeek", text="2"))  # Monday
        rec.add(Element("Calendar", "Occurrences", text="10"))
    people = app.add(Element("Calendar", "Attendees"))
    for email, name in attendees:
        person = people.add(Element("Calendar", "Attendee"))
        person.add(Element("Calendar", "Email", text=email))
        person.add(Element("Calendar", "Name", text=name))
        person.add(Element("Calendar", "AttendeeType", text="1"))
    return app


class Phone:
    """Alice's iPhone, as far as Calendar commands go: it keeps the collection's SyncKey."""

    def __init__(self, client: EasClient, fid: str) -> None:
        self.client = client
        self.fid = fid
        self.key = ""
        self._ids = 0

    async def prime(self) -> None:
        self.key = _text(await self.client.sync(self.fid, "0"), "SyncKey")

    async def _commands(self, commands: Element) -> Element:
        result = await self.client.sync(self.fid, self.key, commands=commands, body_type=1)
        self.key = _text(result, "SyncKey")
        return result

    async def add(self, app: Element) -> str:
        self._ids += 1
        result = await self.client.sync_add(self.fid, self.key, f"cli-{self._ids}", app)
        self.key = _text(result, "SyncKey")
        response = result.find("Responses")
        assert response is not None
        add = response.find("Add")
        assert add is not None and _text(add, "Status") == "1"
        return _text(add, "ServerId")

    async def change(self, server_id: str, app: Element, instance_id: str | None = None) -> None:
        commands = Element("AirSync", "Commands")
        change = commands.add(Element("AirSync", "Change"))
        change.add(Element("AirSync", "ServerId", text=server_id))
        if instance_id is not None:  # a child of the Change, beside the ServerId ([MS-ASAIRS])
            change.add(Element("AirSyncBase", "InstanceId", text=instance_id))
        change.add(app)
        await self._commands(commands)

    async def change_occurrence(self, server_id: str, instance_id: str, **fields: str) -> None:
        app = Element("AirSync", "ApplicationData")
        for tag, value in fields.items():
            app.add(Element("Calendar", tag, text=value))
        await self.change(server_id, app, instance_id)

    async def delete(self, server_id: str, instance_id: str | None = None) -> None:
        commands = Element("AirSync", "Commands")
        delete = commands.add(Element("AirSync", "Delete"))
        delete.add(Element("AirSync", "ServerId", text=server_id))
        if instance_id is not None:
            delete.add(Element("AirSyncBase", "InstanceId", text=instance_id))
        await self._commands(commands)


async def _phone(eas: Fixture) -> tuple[Phone, sessionmaker[Session]]:
    factory, client = eas
    phone = Phone(EasClient(client, username=ALICE, password="pw"), _alice_calendar_fid(factory))
    await phone.prime()
    return phone, factory


TWO_REMOTE = ((CAROL, "Carol"), (DAVE, "Dave"))


# --------------------------------------------------------------------------- #
# Change: a meeting-relevant edit mails the CURRENT attendees, SEQUENCE + 1
# --------------------------------------------------------------------------- #


async def test_rescheduling_mails_one_request_with_the_next_sequence(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=TWO_REMOTE))
    (invite,) = sent(factory)
    assert (invite.method, invite.sequence) == ("REQUEST", 0)

    await phone.change(
        server_id,
        meeting_app(start="20260716T140000Z", end="20260716T150000Z", attendees=TWO_REMOTE),
    )

    update = sent(factory)[1:]
    assert len(update) == 1
    assert update[0].method == "REQUEST" and update[0].sequence == 1
    assert update[0].to == [CAROL, DAVE]
    assert update[0].attendees() == [CAROL, DAVE]
    assert "DTSTART:20260716T140000Z" in update[0].ical
    assert update[0].line("UID:") == invite.line("UID:")  # the same meeting, not a new one


async def test_each_relevant_change_advances_sequence_again(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app())
    await phone.change(server_id, meeting_app(subject="Kickoff v2"))
    await phone.change(server_id, meeting_app(subject="Kickoff v3"))
    assert [(m.method, m.sequence) for m in sent(factory)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
        ("REQUEST", 2),
    ]
    assert "SUMMARY:Kickoff v3" in sent(factory)[-1].ical


async def test_every_meeting_relevant_field_triggers_an_update(eas: Fixture) -> None:
    """Start, End, Subject, Location and notes each differ -> one REQUEST each; AllDay too."""
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(notes="Agenda"))
    edits = [
        meeting_app(notes="Agenda", end="20260715T160000Z"),  # End
        meeting_app(notes="Agenda", end="20260715T160000Z", subject="Renamed"),  # Subject
        meeting_app(notes="Agenda", end="20260715T160000Z", subject="Renamed", location="Cafe"),
        meeting_app(
            notes="Agenda v2", end="20260715T160000Z", subject="Renamed", location="Cafe"
        ),  # notes
    ]
    for edit in edits:
        await phone.change(server_id, edit)
    methods = [(m.method, m.sequence) for m in sent(factory)]
    assert methods == [("REQUEST", n) for n in range(5)]
    last = sent(factory)[-1]
    assert "LOCATION:Cafe" in last.ical and "DESCRIPTION:Agenda v2" in last.ical


async def test_recurrence_change_is_a_meeting_change(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(start=SERIES_START, end=SERIES_END, recurrence=True))
    assert "RRULE:" in sent(factory)[0].ical
    changed = meeting_app(start=SERIES_START, end=SERIES_END, recurrence=True)
    rec = changed.find("Recurrence")
    assert rec is not None
    occurrences = rec.find("Occurrences")
    assert occurrences is not None
    occurrences.text = "5"
    await phone.change(server_id, changed)
    assert [m.sequence for m in sent(factory)] == [0, 1]
    assert "COUNT=5" in sent(factory)[1].ical


# --------------------------------------------------------------------------- #
# Change: nothing the attendees can see -> no mail, SEQUENCE untouched
# --------------------------------------------------------------------------- #


async def test_a_noop_change_mails_nobody(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(notes="Agenda", attendees=TWO_REMOTE))
    await phone.change(server_id, meeting_app(notes="Agenda", attendees=TWO_REMOTE))
    assert len(sent(factory)) == 1
    (props,) = alice_appointments(factory)
    assert props.get("eas:Calendar:Sequence") in (None, "0")  # SEQUENCE bumps only with mail


async def test_alarm_busystatus_and_sensitivity_changes_mail_nobody(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app())
    await phone.change(server_id, meeting_app(reminder="60"))
    await phone.change(server_id, meeting_app(reminder="60", busy="0"))
    await phone.change(server_id, meeting_app(reminder="60", busy="0", sensitivity="2"))
    assert len(sent(factory)) == 1
    (props,) = alice_appointments(factory)
    assert props["eas:Calendar:Reminder"] == "60"  # the edits still applied
    assert props["eas:Calendar:BusyStatus"] == "0"
    assert props.get("eas:Calendar:Sequence") in (None, "0")


async def test_html_notes_that_read_the_same_are_not_a_change(eas: Fixture) -> None:
    """Plain 'Agenda' re-saved as HTML <p>Agenda</p> says the same thing -> no update."""
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(notes="Agenda"))
    await phone.change(server_id, meeting_app(notes="<html><p>Agenda</p></html>", notes_html=True))
    assert len(sent(factory)) == 1


async def test_changing_an_attendee_display_name_is_not_a_change(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app())
    await phone.change(server_id, meeting_app(attendees=((CAROL.upper(), "Carol E."),)))
    assert len(sent(factory)) == 1  # same person (addresses compare case-insensitively)


async def test_location_moving_between_scalar_and_structured_is_not_a_change(
    eas: Fixture,
) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(location="Boardroom"))
    await phone.change(server_id, meeting_app(location=None, scalar_location="Boardroom"))
    assert len(sent(factory)) == 1  # the SAME place, written the other way


async def test_a_plain_appointment_change_and_an_attendee_copy_change_mail_nobody(
    eas: Fixture,
) -> None:
    phone, factory = await _phone(eas)
    plain = await phone.add(meeting_app("Dentist", attendees=()))
    await phone.change(
        plain, meeting_app("Dentist (moved)", start="20260801T090000Z", attendees=())
    )
    assert sent(factory) == []

    # An external organizer's meeting sits on Alice's calendar as HER attendee copy.
    organizer = Party(email=CAROL, name="Carol")
    vcal = build_vcalendar(
        uid="carols-meeting",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Carol's review",
        organizer=organizer,
        attendees=[Party(email=ALICE, name="Alice")],
    )
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        deliver(
            session,
            mailbox,
            build_meeting_email(
                organizer=organizer,
                attendees=[Party(email=ALICE)],
                subject="Carol's review",
                vcalendar=vcal,
            ),
        )
    key = _text(await phone.client.sync(phone.fid, "0"), "SyncKey")
    synced = await phone.client.sync(phone.fid, key, body_type=1)
    commands = synced.find("Commands")
    assert commands is not None
    (attendee_copy,) = [c for c in commands.children if _subject_of(c) == "Carol's review"]
    phone.key = _text(synced, "SyncKey")
    await phone.change(
        _text(attendee_copy, "ServerId"),
        meeting_app("Carol's review", start="20260721T160000Z", attendees=((ALICE, "Alice"),)),
    )
    assert sent(factory) == []  # a received meeting is never fanned out by its attendee


# --------------------------------------------------------------------------- #
# Change: the attendee list
# --------------------------------------------------------------------------- #


async def test_removed_attendee_gets_a_cancel_the_rest_get_the_update(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=TWO_REMOTE))
    await phone.change(server_id, meeting_app(attendees=((CAROL, "Carol"),)))  # Dave dropped

    request, cancel = sent(factory)[1:]
    assert request.method == "REQUEST" and request.to == [CAROL]
    assert request.attendees() == [CAROL]
    assert cancel.method == "CANCEL" and cancel.to == [DAVE]  # to that one only
    assert cancel.attendees() == [DAVE]  # and it does not list the others
    assert "STATUS:CANCELLED" in cancel.ical
    assert cancel.line("UID:") == request.line("UID:")
    assert request.sequence == cancel.sequence == 1  # one bump covers the whole edit


async def test_added_attendee_gets_the_request_like_everyone(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=((CAROL, "Carol"),)))
    await phone.change(server_id, meeting_app(attendees=TWO_REMOTE))  # only the list changed
    (update,) = sent(factory)[1:]
    assert update.method == "REQUEST" and update.sequence == 1
    assert update.to == [CAROL, DAVE] and update.attendees() == [CAROL, DAVE]


async def test_swapping_attendees_cancels_the_old_and_invites_the_new(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=((CAROL, "Carol"),)))
    await phone.change(server_id, meeting_app(attendees=((DAVE, "Dave"),)))
    request, cancel = sent(factory)[1:]
    assert (request.method, request.to) == ("REQUEST", [DAVE])
    assert (cancel.method, cancel.to) == ("CANCEL", [CAROL])


async def test_removing_every_attendee_cancels_them_all_and_keeps_the_meeting(
    eas: Fixture,
) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=TWO_REMOTE))
    await phone.change(server_id, meeting_app(attendees=()))
    (cancel,) = sent(factory)[1:]
    assert cancel.method == "CANCEL" and cancel.to == [CAROL, DAVE]
    (props,) = alice_appointments(factory)
    assert props["eas:Calendar:MeetingStatus"] == "1"  # still hers; adding someone re-invites
    await phone.change(server_id, meeting_app(attendees=((DAVE, "Dave"),)))
    assert [(m.method, m.to) for m in sent(factory)[2:]] == [("REQUEST", [DAVE])]


async def test_local_attendee_receives_the_update_and_the_cancel(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    both = ((BOB, "Bob"), (CAROL, "Carol"))
    server_id = await phone.add(meeting_app(attendees=both))
    await phone.change(
        server_id, meeting_app(start="20260716T140000Z", end="20260716T150000Z", attendees=both)
    )
    assert [(m.method, m.sequence) for m in received(factory, BOB)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    with session_scope(factory) as session:  # his tentative copy followed the reschedule
        user = user_by_address(session, BOB)
        assert user is not None
        calendar = session.scalar(
            select(Folder)
            .join(Mailbox, Mailbox.id == Folder.mailbox_id)
            .where(Mailbox.owner_user_id == user.id, Folder.special_role == "calendar")
        )
        assert calendar is not None
        (copy,) = session.scalars(select(Item).where(Item.folder_id == calendar.id)).all()
        props = {p.prop_key: p.value_text for p in copy.properties}
        assert props["eas:Calendar:StartTime"] == "20260716T140000Z"
        assert props["eas:Calendar:MeetingStatus"] == "3"

    await phone.change(server_id, meeting_app(start="20260716T140000Z", attendees=((CAROL, "C"),)))
    assert received(factory, BOB)[-1].method == "CANCEL"
    assert [m.method for m in received(factory, BOB)] == ["REQUEST", "REQUEST", "CANCEL"]


# --------------------------------------------------------------------------- #
# Delete
# --------------------------------------------------------------------------- #


async def test_deleting_an_organizer_meeting_cancels_the_attendees(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(attendees=((BOB, "Bob"), (CAROL, "Carol"))))
    await phone.delete(server_id)
    (cancel,) = [m for m in sent(factory) if m.method == "CANCEL"]
    assert cancel.to == [CAROL]
    assert cancel.sequence == 1 and "STATUS:CANCELLED" in cancel.ical
    assert "LOCATION:Boardroom" in cancel.ical
    assert [m.method for m in received(factory, BOB)] == ["REQUEST", "CANCEL"]
    (props,) = alice_appointments(factory)  # moved to Deleted Items, stamped cancelled
    assert props["eas:Calendar:MeetingStatus"] == "5"


async def test_deleting_a_cancelled_meeting_or_a_plain_appointment_mails_nobody(
    eas: Fixture,
) -> None:
    phone, factory = await _phone(eas)
    plain = await phone.add(meeting_app("Dentist", attendees=()))
    await phone.delete(plain)
    assert sent(factory) == []

    meeting = await phone.add(meeting_app("Offsite"))
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Offsite"))
        assert item is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == item.mailbox_id))
        assert mailbox is not None
        cancel_meeting(session, mailbox, item)  # already cancelled (e.g. by EWS)
    await phone.delete(meeting)
    assert [m.method for m in sent(factory)] == ["REQUEST", "CANCEL"]  # not a second CANCEL


# --------------------------------------------------------------------------- #
# One occurrence of a recurring meeting (16.x InstanceId)
# --------------------------------------------------------------------------- #


async def _series(
    eas: Fixture, *, timezone: str | None = None
) -> tuple[Phone, sessionmaker[Session], str]:
    phone, factory = await _phone(eas)
    server_id = await phone.add(
        meeting_app(
            "Weekly sync",
            start=SERIES_START,
            end=SERIES_END,
            location="Room 1",
            notes="Standing agenda",
            recurrence=True,
            attendees=TWO_REMOTE,
            timezone=timezone,
        )
    )
    return phone, factory, server_id


async def test_moving_one_occurrence_mails_a_recurrence_id_request(eas: Fixture) -> None:
    phone, factory, server_id = await _series(eas)
    await phone.change_occurrence(
        server_id,
        "2026-07-20T09:00:00.000Z",  # the dotted form a real device sends
        Subject="Weekly sync (moved)",
        StartTime="20260720T100000Z",
        EndTime="20260720T103000Z",
    )
    (mail,) = sent(factory)[1:]
    assert mail.method == "REQUEST" and mail.to == [CAROL, DAVE] and mail.sequence == 1
    assert mail.line("RECURRENCE-ID:") == f"RECURRENCE-ID:{SECOND_MONDAY}"  # the ORIGINAL start
    assert "DTSTART:20260720T100000Z" in mail.ical and "DTEND:20260720T103000Z" in mail.ical
    assert "SUMMARY:Weekly sync (moved)" in mail.ical
    assert "RRULE" not in mail.ical  # an override never repeats
    assert mail.line("UID:") == sent(factory)[0].line("UID:")
    assert "LOCATION:Room 1" in mail.ical  # inherited from the series
    assert "DESCRIPTION:Standing agenda" in mail.ical


async def test_an_occurrence_edit_nobody_can_see_mails_nobody(eas: Fixture) -> None:
    phone, factory, server_id = await _series(eas)
    # An alarm edit, and a device echoing the occurrence's own times back unchanged.
    await phone.change_occurrence(server_id, SECOND_MONDAY, Reminder="5", BusyStatus="0")
    await phone.change_occurrence(
        server_id,
        SECOND_MONDAY,
        StartTime=SECOND_MONDAY,
        EndTime="20260720T093000Z",
        Subject="Weekly sync",
    )
    assert len(sent(factory)) == 1
    (props,) = alice_appointments(factory)
    assert props.get("eas:Calendar:Sequence") in (None, "0")


async def test_an_occurrence_location_edit_from_a_16x_device_is_mailed(eas: Fixture) -> None:
    """The structured airsyncbase:Location (DisplayName child) lands in the exception."""
    phone, factory, server_id = await _series(eas)
    app = Element("AirSync", "ApplicationData")
    location = app.add(Element("AirSyncBase", "Location"))
    location.add(Element("AirSyncBase", "DisplayName", text="Cafe"))
    await phone.change(server_id, app, SECOND_MONDAY)
    (mail,) = sent(factory)[1:]
    assert mail.line("RECURRENCE-ID:") == f"RECURRENCE-ID:{SECOND_MONDAY}"
    assert "LOCATION:Cafe" in mail.ical
    (props,) = alice_appointments(factory)
    assert (
        json.loads(props["eas:Calendar:_exceptions"] or "{}")[SECOND_MONDAY]["Location"] == "Cafe"
    )


async def test_deleting_one_occurrence_mails_a_recurrence_id_cancel(eas: Fixture) -> None:
    phone, factory, server_id = await _series(eas)
    await phone.delete(server_id, "2026-07-27T09:00:00.000Z")
    (cancel,) = sent(factory)[1:]
    assert cancel.method == "CANCEL" and cancel.to == [CAROL, DAVE] and cancel.sequence == 1
    assert cancel.line("RECURRENCE-ID:") == f"RECURRENCE-ID:{THIRD_MONDAY}"
    assert "STATUS:CANCELLED" in cancel.ical
    assert "DTSTART:20260727T090000Z" in cancel.ical and "RRULE" not in cancel.ical
    (props,) = alice_appointments(factory)
    assert props["eas:Calendar:MeetingStatus"] == "1"  # the series itself lives on

    await phone.delete(server_id, "20260727T090000Z")  # the same occurrence again
    assert len(sent(factory)) == 2  # nothing more is said


async def test_a_moved_occurrence_is_cancelled_at_the_time_attendees_hold_it(
    eas: Fixture,
) -> None:
    phone, factory, server_id = await _series(eas)
    await phone.change_occurrence(
        server_id, SECOND_MONDAY, StartTime="20260720T100000Z", EndTime="20260720T103000Z"
    )
    await phone.delete(server_id, SECOND_MONDAY)
    cancel = sent(factory)[-1]
    assert cancel.method == "CANCEL"
    assert cancel.line("RECURRENCE-ID:") == f"RECURRENCE-ID:{SECOND_MONDAY}"
    assert "DTSTART:20260720T100000Z" in cancel.ical
    assert cancel.sequence == 2


async def test_an_unnameable_occurrence_or_an_empty_audience_mails_nobody(eas: Fixture) -> None:
    phone, factory, server_id = await _series(eas)
    # A garbage InstanceId cannot be a RECURRENCE-ID: the exception is stored, nothing is sent.
    await phone.change_occurrence(server_id, "not-a-date", Subject="Weekly sync (moved)")
    await phone.delete(server_id, "also-not-a-date")
    assert len(sent(factory)) == 1

    # Once everyone has been taken off a series there is no one to tell about its occurrences.
    await phone.change(
        server_id,
        meeting_app(
            "Weekly sync",
            start=SERIES_START,
            end=SERIES_END,
            location="Room 1",
            notes="Standing agenda",
            recurrence=True,
            attendees=(),
        ),
    )
    assert [m.method for m in sent(factory)] == ["REQUEST", "CANCEL"]
    await phone.change_occurrence(server_id, SECOND_MONDAY, Subject="Weekly sync (moved)")
    await phone.delete(server_id, THIRD_MONDAY)
    assert len(sent(factory)) == 2
    (props,) = alice_appointments(factory)
    assert props["eas:Calendar:Sequence"] == "1"  # only the CANCEL above advanced it


async def test_occurrence_mail_keeps_the_series_zone(eas: Fixture) -> None:
    """Bundle C: recurring meetings travel in local time + VTIMEZONE; so do their occurrences."""
    blob = encode_timezone("Europe/London", year=2026)
    phone, factory, server_id = await _series(eas, timezone=blob)
    master = sent(factory)[0]
    tzid = re.search(r"DTSTART;TZID=([^:]+):", master.ical)
    assert tzid is not None and "BEGIN:VTIMEZONE" in master.ical
    zone = tzid.group(1)

    await phone.change_occurrence(
        server_id, SECOND_MONDAY, StartTime="20260720T100000Z", EndTime="20260720T103000Z"
    )
    moved = sent(factory)[1]
    assert "BEGIN:VTIMEZONE" in moved.ical
    assert f"RECURRENCE-ID;TZID={zone}:20260720T100000" in moved.ical  # 09:00Z = 10:00 BST
    assert f"DTSTART;TZID={zone}:20260720T110000" in moved.ical  # 10:00Z = 11:00 BST

    await phone.delete(server_id, THIRD_MONDAY)
    cancel = sent(factory)[2]
    assert f"RECURRENCE-ID;TZID={zone}:20260727T100000" in cancel.ical
    assert "BEGIN:VTIMEZONE" in cancel.ical


async def test_series_update_keeps_the_zone_and_carries_text(eas: Fixture) -> None:
    blob = encode_timezone("Europe/London", year=2026)
    phone, factory, server_id = await _series(eas, timezone=blob)
    await phone.change(
        server_id,
        meeting_app(
            "Weekly sync v2",
            start=SERIES_START,
            end=SERIES_END,
            location="Room 1",
            notes="Standing agenda",
            recurrence=True,
            attendees=TWO_REMOTE,
            timezone=blob,
        ),
    )
    update = sent(factory)[1]
    assert update.sequence == 1 and "SUMMARY:Weekly sync v2" in update.ical
    assert re.search(r"DTSTART;TZID=[^:]+:20260713T100000", update.ical)
    assert "BEGIN:VTIMEZONE" in update.ical and "RRULE:" in update.ical


# --------------------------------------------------------------------------- #
# LOCATION / DESCRIPTION in every invite built from an appointment
# --------------------------------------------------------------------------- #


async def test_iphone_add_invite_carries_location_and_description(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    await phone.add(
        meeting_app(location="Boardroom, 2nd floor", notes="Bring the deck;\nsecond line")
    )
    (invite,) = sent(factory)
    assert "LOCATION:Boardroom\\, 2nd floor" in invite.ical  # RFC 5545 escaping
    assert "DESCRIPTION:Bring the deck\\;\\nsecond line" in invite.ical
    parsed = parse_vcalendar(invite.ical)
    assert parsed["location"] == "Boardroom, 2nd floor"


async def test_scalar_location_is_the_fallback(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    await phone.add(meeting_app(location=None, scalar_location="Room 7"))
    assert "LOCATION:Room 7" in sent(factory)[0].ical


async def test_html_notes_become_plain_text_description(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    await phone.add(
        meeting_app(
            notes="<html><body><p>Agenda &amp; goals</p><p>Q&amp;A</p></body></html>",
            notes_html=True,
        )
    )
    assert "DESCRIPTION:Agenda & goals\\n\\nQ&A" in sent(factory)[0].ical  # paragraphs: blank line


async def test_cancel_carries_location_and_description(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    server_id = await phone.add(meeting_app(notes="Agenda"))
    await phone.delete(server_id)
    cancel = sent(factory)[1]
    assert "LOCATION:Boardroom" in cancel.ical and "DESCRIPTION:Agenda" in cancel.ical


async def test_a_long_description_is_folded_and_unfolds_intact(eas: Fixture) -> None:
    phone, factory = await _phone(eas)
    notes = "word " * 200 + "café 会议 " * 30
    await phone.add(meeting_app(notes=notes))
    with session_scope(eas[0]) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None
        message = message_from_bytes(bytes(row.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        raw = part.get_content().replace("\r\n", "\n")
    physical = raw.split("\n")
    start = next(i for i, line in enumerate(physical) if line.startswith("DESCRIPTION:"))
    folded = [physical[start]]
    for line in physical[start + 1 :]:
        if not line.startswith(" "):
            break
        folded.append(line)
    assert len(folded) > 2 and all(len(line.encode("utf-8")) <= 75 for line in folded)
    unfolded = re.sub(r"\n[ \t]", "", raw)
    description = next(line for line in unfolded.split("\n") if line.startswith("DESCRIPTION:"))
    assert description == "DESCRIPTION:" + notes.strip()


# --------------------------------------------------------------------------- #
# the shared helpers
# --------------------------------------------------------------------------- #


def _appointment(*props: tuple[str, str], body: str | None = None, body_type: int = 1) -> Item:
    item = Item(message_class="IPM.Appointment", subject="x", body=body, native_body_type=body_type)
    for key, value in props:
        item.properties.append(ItemProperty(prop_key=key, prop_type=0x1F, value_text=value))
    return item


def test_location_text_prefers_structured_display_name_then_scalar() -> None:
    structured = json.dumps({"DisplayName": "Room A", "Street": "1 Main St"})
    both = _appointment(
        ("eas:Calendar:_location", structured), ("eas:Calendar:Location", "Scalar room")
    )
    assert location_text(both) == "Room A"
    assert location_text(_appointment(("eas:Calendar:Location", " Scalar room "))) == "Scalar room"
    # A structured location with no DisplayName falls back to the scalar; neither -> "".
    no_name = json.dumps({"Street": "1 Main St"})
    assert (
        location_text(
            _appointment(("eas:Calendar:_location", no_name), ("eas:Calendar:Location", "Fallback"))
        )
        == "Fallback"
    )
    assert location_text(_appointment(("eas:Calendar:_location", no_name))) == ""
    assert location_text(_appointment()) == ""
    assert location_text(_appointment(("eas:Calendar:_location", "{not json"))) == ""


def test_plain_text_reduces_html_and_drops_rtf() -> None:
    html = (
        "<html><head><style>p{color:red}</style></head><body>"
        "<p>Hello&nbsp;<b>team</b></p><div>Line&#33;<br>Next &lt;line&gt;</div></body></html>"
    )
    assert plain_text(html, 2) == "Hello team\n\nLine!\nNext <line>"  # <p> then <div>: a blank line
    assert plain_text("a\r\nb\rc", 1) == "a\nb\nc"
    assert plain_text("\\rtf1 junk", 3) == ""
    assert plain_text("kept", None) == "kept"
    assert description_text(_appointment(body="<p>Hi</p>", body_type=2)) == "Hi"
    assert description_text(_appointment()) == ""


def test_build_vcalendar_recurrence_id_and_description() -> None:
    organizer = Party(email=ALICE, name="Alice")
    attendee = Party(email=CAROL, name="Carol")
    ical = build_vcalendar(
        uid="u1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T100000Z",
        dtend="20260720T103000Z",
        summary="s",
        organizer=organizer,
        attendees=[attendee],
        method="CANCEL",
        recurrence_id="20260720T090000Z",
        description="line1\r\nline2",
        sequence=3,
    )
    assert "RECURRENCE-ID:20260720T090000Z\r\n" in ical
    assert "DESCRIPTION:line1\\nline2\r\n" in ical and "STATUS:CANCELLED" in ical
    parsed = parse_vcalendar(ical)
    assert parsed["recurrenceid"] == "20260720T090000Z" and parsed["sequence"] == "3"
    assert parsed["dtstart"] == "20260720T100000Z"
    zoned = build_vcalendar(
        uid="u1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T110000",
        dtend="20260720T113000",
        summary="s",
        organizer=organizer,
        attendees=[attendee],
        tzid="Europe/London",
        recurrence_id="20260720T100000",
    )
    assert "RECURRENCE-ID;TZID=Europe/London:20260720T100000\r\n" in zoned
    assert "RECURRENCE-ID" not in build_vcalendar(
        uid="u2",
        dtstamp="20260709T120000Z",
        dtstart="20260720T110000Z",
        dtend="20260720T113000Z",
        summary="s",
        organizer=organizer,
        attendees=[attendee],
    )


async def test_cancelling_one_occurrence_does_not_cancel_a_local_attendees_series(
    eas: Fixture,
) -> None:
    """Delivery guard: a RECURRENCE-ID CANCEL must not mark Bob's whole series cancelled."""
    phone, factory = await _phone(eas)
    server_id = await phone.add(
        meeting_app(
            "Weekly sync",
            start=SERIES_START,
            end=SERIES_END,
            recurrence=True,
            attendees=((BOB, "Bob"),),
        )
    )
    await phone.delete(server_id, THIRD_MONDAY)
    assert [(m.method) for m in received(factory, BOB)] == ["REQUEST", "CANCEL"]
    with session_scope(factory) as session:
        user = user_by_address(session, BOB)
        assert user is not None
        calendar = session.scalar(
            select(Folder)
            .join(Mailbox, Mailbox.id == Folder.mailbox_id)
            .where(Mailbox.owner_user_id == user.id, Folder.special_role == "calendar")
        )
        assert calendar is not None
        (copy,) = session.scalars(select(Item).where(Item.folder_id == calendar.id)).all()
        status = next(
            p.value_text for p in copy.properties if p.prop_key == "eas:Calendar:MeetingStatus"
        )
        assert status == "3"  # still an active attendee copy
