"""Only a 16.x request makes the SERVER mail a meeting's attendees.

[MS-ASCAL] 3.1.4.4 / [MS-ASCMD] 3.1.5.5: from protocol 16.0 the server sends the meeting requests
while it processes the Sync that adds the calendar item (and, by the same ownership, the updates
and cancellations); in 2.5 .. 14.1 the CLIENT sends them itself with SendMail. A server that also
mailed them would invite everyone twice. The Sync commands are applied here with a request context
whose protocol version is chosen, since the transport only advertises 16.0/16.1: the item is stored
all the same, and nothing is mailed below 16.0 -- not on Add, Change, Delete, an occurrence edit or
delete, nor the REPLY of a MeetingResponse. A request that names no version is the server's own,
16.1.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import meetings
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.commands.meetingresponse import handle_meeting_response
from pyexchangeserver.eas.commands.sync import _apply_client_commands
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR, server_sends_meeting_mail
from pyexchangeserver.eas.protocol import version_at_least
from pyexchangeserver.eas.query import EasQuery
from pyexchangeserver.eas.transport import get_or_create_device
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Item,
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

ALICE = "alice@example.com"
CAROL = "carol@remote.example"
START, END = "20260715T140000Z", "20260715T150000Z"


@pytest.fixture(autouse=True)
def _before_the_meetings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(meetings, "_now", lambda: datetime(2026, 7, 1, tzinfo=UTC))


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'gate.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return made


def _app(
    subject: str = "Kickoff",
    *,
    start: str = START,
    end: str = END,
    attendees: tuple[str, ...] = (CAROL,),
    weekly: bool = False,
) -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text=subject))
    app.add(Element("Calendar", "StartTime", text=start))
    app.add(Element("Calendar", "EndTime", text=end))
    app.add(Element("Calendar", "AllDayEvent", text="0"))
    app.add(Element("Calendar", "BusyStatus", text="2"))
    if weekly:
        rec = app.add(Element("Calendar", "Recurrence"))
        for tag, value in (("Type", "1"), ("Interval", "1"), ("DayOfWeek", "2")):
            rec.add(Element("Calendar", tag, text=value))
    if attendees:
        people = app.add(Element("Calendar", "Attendees"))
        for email in attendees:
            person = people.add(Element("Calendar", "Attendee"))
            person.add(Element("Calendar", "Email", text=email))
            person.add(Element("Calendar", "Name", text=email.split("@")[0]))
    return app


class Request:
    """Applies Sync commands to Alice's calendar as a request of the chosen protocol version."""

    def __init__(self, factory: sessionmaker[Session], version: str | None) -> None:
        self.factory = factory
        self.version = version
        self._client_ids = 0

    def _run(self, commands: Element) -> None:
        with session_scope(self.factory) as session:
            user = user_by_address(session, ALICE)
            assert user is not None
            query = EasQuery("Sync", "dev1", "Android", protocol_version=self.version)
            ctx = EasContext(session, user, get_or_create_device(session, user, query), query, None)
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
            assert calendar is not None
            collection = Element("AirSync", "Collection")
            collection.add(commands)
            _apply_client_commands(ctx, collection, calendar, CALENDAR, None, [])

    def add(self, app: Element) -> str:
        self._client_ids += 1
        commands = Element("AirSync", "Commands")
        add = commands.add(Element("AirSync", "Add"))
        add.add(Element("AirSync", "ClientId", text=f"c{self._client_ids}"))
        add.add(app)
        self._run(commands)
        with session_scope(self.factory) as session:
            item = session.scalars(
                select(Item).where(Item.message_class == "IPM.Appointment").order_by(Item.id.desc())
            ).first()
            assert item is not None
            return str(item.mid)

    def change(self, mid: str, app: Element, instance_id: str | None = None) -> None:
        commands = Element("AirSync", "Commands")
        change = commands.add(Element("AirSync", "Change"))
        change.add(Element("AirSync", "ServerId", text=mid))
        if instance_id is not None:  # a child of the Change, beside the ServerId ([MS-ASAIRS])
            change.add(Element("AirSyncBase", "InstanceId", text=instance_id))
        change.add(app)
        self._run(commands)

    def occurrence(self, mid: str, instance_id: str, subject: str) -> None:
        app = Element("AirSync", "ApplicationData")
        app.add(Element("Calendar", "Subject", text=subject))
        self.change(mid, app, instance_id)

    def delete(self, mid: str, instance_id: str | None = None) -> None:
        commands = Element("AirSync", "Commands")
        delete = commands.add(Element("AirSync", "Delete"))
        delete.add(Element("AirSync", "ServerId", text=mid))
        if instance_id is not None:
            delete.add(Element("AirSyncBase", "InstanceId", text=instance_id))
        self._run(commands)


def _queued(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return len(session.scalars(select(OutboundMessage)).all())


def _meeting_props(factory: sessionmaker[Session]) -> dict[str, str | None]:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        return {p.prop_key: p.value_text for p in item.properties}


def _attendee_count(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        return len(item.recipients)


@pytest.mark.parametrize("version", ["16.0", "16.1", None])
def test_from_16_the_server_mails_on_add_change_and_delete(
    factory: sessionmaker[Session], version: str | None
) -> None:
    phone = Request(factory, version)
    mid = phone.add(_app())
    assert _queued(factory) == 1  # the REQUEST
    phone.change(mid, _app(start="20260716T140000Z", end="20260716T150000Z"))
    assert _queued(factory) == 2  # the update
    phone.delete(mid)
    assert _queued(factory) == 3  # the CANCEL


@pytest.mark.parametrize("version", ["2.5", "12.1", "14.0", "14.1"])
def test_below_16_the_item_is_stored_and_nothing_is_mailed(
    factory: sessionmaker[Session], version: str
) -> None:
    phone = Request(factory, version)

    mid = phone.add(_app())  # stored, attendees and all...
    assert _attendee_count(factory) == 1
    assert _queued(factory) == 0  # ...but the client sends the invitation, not the server
    props = _meeting_props(factory)
    assert props.get("eas:Calendar:MeetingStatus") is None  # no identity minted either
    assert props.get("eas:Calendar:OrganizerEmail") is None

    phone.change(
        mid,
        _app(start="20260716T140000Z", end="20260716T150000Z", attendees=(CAROL, "d@x.example")),
    )
    assert _attendee_count(factory) == 2 and _queued(factory) == 0

    phone.delete(mid)
    assert _queued(factory) == 0
    with session_scope(factory) as session:  # and it is deleted (moved to Deleted Items)
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None and item.folder.special_role == SpecialFolder.DELETED.value


@pytest.mark.parametrize("version", ["14.1", "16.1"])
def test_occurrence_edits_and_deletes_follow_the_same_rule(
    factory: sessionmaker[Session], version: str
) -> None:
    # An organizer's weekly meeting, made at 16.1 so it IS a meeting.
    mid = Request(factory, "16.1").add(
        _app(start="20260713T090000Z", end="20260713T093000Z", weekly=True)
    )
    queued = _queued(factory)
    phone = Request(factory, version)

    phone.occurrence(mid, "2026-07-20T09:00:00.000Z", "Moved")
    phone.delete(mid, "2026-07-27T09:00:00.000Z")

    mailed = _queued(factory) - queued
    assert mailed == (2 if version == "16.1" else 0)
    with session_scope(factory) as session:  # the exceptions are recorded either way
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        stored = next(p.value_text for p in item.properties if p.prop_key.endswith("_exceptions"))
        assert "20260720T090000Z" in (stored or "") and "20260727T090000Z" in (stored or "")


def test_a_plain_appointment_gaining_attendees_below_16_is_not_promoted(
    factory: sessionmaker[Session],
) -> None:
    phone = Request(factory, "16.1")
    mid = phone.add(_app(attendees=()))
    Request(factory, "14.1").change(mid, _app(attendees=(CAROL,)))
    assert _queued(factory) == 0
    assert _meeting_props(factory).get("eas:Calendar:MeetingStatus") in (None, "0")


def test_a_meeting_response_below_16_sends_no_reply(factory: sessionmaker[Session]) -> None:
    """The client replies with SendMail before 16.0 ([MS-ASCMD] 3.1.5.6): not the server too."""
    request_id = _inbox_invite(factory)
    for version, replies in (("14.1", 0), ("16.1", 1)):
        with session_scope(factory) as session:
            for message in session.scalars(select(OutboundMessage)).all():
                session.delete(message)
        _respond(factory, version, request_id)
        assert _queued(factory) == replies, version


def _inbox_invite(factory: sessionmaker[Session]) -> str:
    organizer, alice = Party(email=CAROL, name="Carol"), Party(email=ALICE, name="Alice")
    vcalendar = build_vcalendar(
        uid="gate-uid",
        dtstamp="20260709T120000Z",
        dtstart=START,
        dtend=END,
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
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
                organizer=organizer, attendees=[alice], subject="Design review", vcalendar=vcalendar
            ),
        )
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        return str(request.mid)


def _respond(factory: sessionmaker[Session], version: str, request_id: str) -> None:
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
        assert inbox is not None and deleted is not None
        query = EasQuery("MeetingResponse", "dev1", "Android", protocol_version=version)
        request = Element("MeetingResponse", "MeetingResponse")
        entry = request.add(Element("MeetingResponse", "Request"))
        entry.add(Element("MeetingResponse", "UserResponse", text="1"))
        entry.add(Element("MeetingResponse", "CollectionId", text=str(inbox.fid)))
        entry.add(Element("MeetingResponse", "RequestId", text=request_id))
        ctx = EasContext(session, user, get_or_create_device(session, user, query), query, request)
        response = handle_meeting_response(ctx)
        assert response is not None
        result = response.find("Result")
        assert result is not None and result.find("Status") is not None
        status = result.find("Status")
        assert status is not None and status.text == "1"


def test_the_version_comparison() -> None:
    assert version_at_least("16.0", "16.0") and version_at_least("16.1", "16.0")
    assert not version_at_least("14.1", "16.0") and not version_at_least("2.5", "16.0")
    assert version_at_least(None, "16.0")  # no version: the server's own, 16.1
    assert version_at_least("junk", "16.0")  # unparseable: likewise
    assert server_sends_meeting_mail("16.1") and not server_sends_meeting_mail("12.1")
