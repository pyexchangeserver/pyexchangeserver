"""The organizer's tracked answers restart when an update MOVES the meeting.

The organizer's copy shows who accepted. An attendee's answer is to the meeting AT ITS
TIME, so an updated REQUEST that moves the meeting -- start, end, all-day, the recurrence pattern,
or a recurring series' zone, the same line the attendee's copy draws -- sends every
attendee back to "not responded" (EAS AttendeeStatus 5, EWS NoResponseReceived) and drops the
recorded reply time. A change that does not move it (title, place, notes) keeps what they said; an
attendee the change adds starts with no answer. One occurrence moved restarts only that
occurrence's attendee rows. The end-to-end view on the phone and the Mac is scenario C15; the EWS
UpdateItem re-send is in ``test_ews_meetings.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.dataclasses.calendar import CALENDAR
from pyexchangeserver.eas.dataclasses.timezone import encode_timezone
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import (
    EXCEPTIONS_KEY,
    apply_attendee_response,
    calendar_prop,
    response_times,
)
from pyexchangeserver.store import (
    Folder,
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
DAVE = "dave@remote.example"
ERIN = "erin@remote.example"
START, END = "20260713T090000Z", "20260713T093000Z"  # a Monday
SECOND, THIRD = "20260720T090000Z", "20260727T090000Z"
NOT_RESPONDED, ACCEPT, DECLINE = 5, 3, 4


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reset.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ALICE)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _calendar(session: Session) -> Folder:
    folder = folder_by_role(session, _mailbox(session).id, SpecialFolder.CALENDAR)
    assert folder is not None
    return folder


def _app(
    subject: str = "Planning",
    *,
    start: str = START,
    end: str = END,
    all_day: bool = False,
    location: str = "Room 1",
    attendees: Sequence[str] = (CAROL, DAVE),
    weekly: int | None = None,
    timezone: str | None = None,
    reminder: str = "15",
) -> Element:
    """The whole item as an iPhone (16.x) sends it, on an Add or on any Change of it."""
    app = Element("AirSync", "ApplicationData")
    if timezone is not None:
        app.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "1" if all_day else "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("Sensitivity", "0"),
        ("Reminder", reminder),
    ):
        app.add(Element("Calendar", tag, text=value))
    app.add(Element("AirSyncBase", "Location")).add(
        Element("AirSyncBase", "DisplayName", text=location)
    )
    if weekly is not None:
        recurrence = app.add(Element("Calendar", "Recurrence"))
        for tag, value in (
            ("Type", "1"),
            ("Interval", "1"),
            ("DayOfWeek", "2"),
            ("Occurrences", str(weekly)),
        ):
            recurrence.add(Element("Calendar", tag, text=value))
    people = app.add(Element("Calendar", "Attendees"))
    for address in attendees:
        person = people.add(Element("Calendar", "Attendee"))
        person.add(Element("Calendar", "Email", text=address))
        person.add(Element("Calendar", "Name", text=address.split("@")[0]))
        person.add(Element("Calendar", "AttendeeType", text="1"))
    return app


def _occurrence(
    instance_id: str, *, attendees: Sequence[tuple[str, int]] = (), **fields: str
) -> Element:
    """A 16.x one-occurrence Change; ``attendees`` are the exception's own (address, status)."""
    app = Element("AirSync", "ApplicationData")
    app.add(Element("AirSyncBase", "InstanceId", text=instance_id))
    for tag, value in fields.items():
        app.add(Element("Calendar", tag, text=value))
    if attendees:
        people = app.add(Element("Calendar", "Attendees"))
        for address, status in attendees:
            person = people.add(Element("Calendar", "Attendee"))
            person.add(Element("Calendar", "Email", text=address))
            person.add(Element("Calendar", "Name", text=address.split("@")[0]))
            person.add(Element("Calendar", "AttendeeStatus", text=str(status)))
            person.add(Element("Calendar", "AttendeeType", text="1"))
    return app


def _add(session: Session, app: Element) -> Item:
    """The phone Adds the meeting; both people are mailed the REQUEST."""
    item = CALENDAR.create(session, _calendar(session), app, protocol_version="16.1")
    session.flush()
    return item


def _answer(session: Session, item: Item, attendee: str, partstat: str) -> None:
    """The attendee's iMIP REPLY reaches the organizer."""
    changed = apply_attendee_response(
        session,
        _mailbox(session),
        uid=calendar_prop(item, "UID") or "",
        attendee=attendee,
        partstat=partstat,
        sender=attendee,
    )
    assert changed is not None


def _change(session: Session, item: Item, app: Element) -> None:
    CALENDAR.update(session, item, app, protocol_version="16.1")
    session.flush()


def _statuses(item: Item) -> dict[str, int | None]:
    return {r.email_address: r.attendee_status for r in item.recipients}


def _mails(session: Session) -> int:
    return len(session.scalars(select(OutboundMessage)).all())


def _last_ical(session: Session) -> str:
    """The VCALENDAR of the newest message queued for the relay, unfolded."""
    row = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id.desc())).first()
    assert row is not None
    message = message_from_bytes(bytes(row.mime_blob), policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    return re.sub(r"\r?\n[ \t]", "", part.get_content())


def _meeting_with_answers(session: Session, app: Element) -> Item:
    item = _add(session, app)
    _answer(session, item, CAROL, "ACCEPTED")
    _answer(session, item, DAVE, "DECLINED")
    assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}
    assert set(response_times(item)) == {CAROL, DAVE}
    return item


# --------------------------------------------------------------------------- #
# A change that MOVES the meeting restarts every answer
# --------------------------------------------------------------------------- #


def test_rescheduling_sends_everyone_back_to_not_responded(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        mails = _mails(session)

        _change(session, item, _app(start="20260714T090000Z", end="20260714T093000Z"))

        assert _mails(session) == mails + 1  # the updated REQUEST went out...
        assert _statuses(item) == {CAROL: NOT_RESPONDED, DAVE: NOT_RESPONDED}  # ...asking again
        assert response_times(item) == {}  # nobody has answered, so no reply times either


def test_the_first_answer_after_a_reschedule_is_tracked_again(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        _change(session, item, _app(start="20260714T090000Z", end="20260714T093000Z"))

        _answer(session, item, DAVE, "ACCEPTED")

        assert _statuses(item) == {CAROL: NOT_RESPONDED, DAVE: ACCEPT}
        assert set(response_times(item)) == {DAVE}


def test_a_new_end_moves_it(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        _change(session, item, _app(end="20260713T100000Z"))
        assert set(_statuses(item).values()) == {NOT_RESPONDED}


def test_becoming_all_day_moves_it(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        _change(session, item, _app(all_day=True))
        assert set(_statuses(item).values()) == {NOT_RESPONDED}


def test_a_new_recurrence_pattern_moves_it(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app(weekly=10))
        _change(session, item, _app(weekly=5))
        assert set(_statuses(item).values()) == {NOT_RESPONDED}


def test_a_new_zone_moves_a_recurring_series(tmp_path: Path) -> None:
    london, new_york = (
        encode_timezone("Europe/London", year=2026),
        encode_timezone("America/New_York", year=2026),
    )
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app(weekly=10, timezone=london))
        _change(session, item, _app("Planning v2", weekly=10, timezone=london))  # same zone
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}

        _change(session, item, _app(weekly=10, timezone=new_york))
        assert set(_statuses(item).values()) == {NOT_RESPONDED}
        # The REQUEST that asks again still travels in the series' zone, with its text.
        ical = _last_ical(session)
        assert "BEGIN:VTIMEZONE" in ical and "DTSTART;TZID=" in ical
        assert "LOCATION:Room 1" in ical


def test_a_series_move_restarts_the_answers_to_its_occurrences_too(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app(weekly=10))
        _change(
            session,
            item,
            _occurrence(
                SECOND, attendees=[(CAROL, ACCEPT), (DAVE, ACCEPT)], Subject="Planning (second)"
            ),
        )
        # The series is moved by one hour (its pattern and start stay, so the exceptions stay).
        _change(session, item, _app(weekly=10, end="20260713T100000Z"))

        rows = json.loads(calendar_prop(item, "_exceptions") or "{}")[SECOND]["Attendees"]
        assert [row["AttendeeStatus"] for row in rows] == [NOT_RESPONDED, NOT_RESPONDED]


# --------------------------------------------------------------------------- #
# A change that does not move it keeps the answers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("subject", "location"), [("Planning v2", "Room 1"), ("Planning", "Cafe")])
def test_a_new_title_or_place_keeps_the_answers(
    tmp_path: Path, subject: str, location: str
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        mails = _mails(session)
        times = response_times(item)

        _change(session, item, _app(subject, location=location))

        assert _mails(session) == mails + 1  # attendees are told...
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}  # ...and keep their answers
        assert response_times(item) == times


def test_an_edit_nobody_is_told_about_keeps_the_answers(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        mails = _mails(session)
        _change(session, item, _app(reminder="60"))  # an alarm change is not mailed
        assert _mails(session) == mails
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}


def test_adding_an_attendee_keeps_the_answers_and_the_new_one_starts_unanswered(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())

        _change(session, item, _app(attendees=(CAROL, DAVE, ERIN)))

        # Erin has no answer yet: nothing stored, which the organizer's copy serves as
        # "response unknown" (AttendeeStatus 0 / ResponseType Unknown), not as 5.
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE, ERIN: None}
        assert set(response_times(item)) == {CAROL, DAVE}


def test_a_re_added_attendee_does_not_inherit_the_old_answer(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        _change(session, item, _app(attendees=(CAROL,)))  # Dave is removed (and CANCELled)...
        assert _statuses(item) == {CAROL: ACCEPT}
        _change(session, item, _app(attendees=(CAROL, DAVE)))  # ...and invited again

        assert _statuses(item) == {CAROL: ACCEPT, DAVE: None}  # no answer: Dave's old one is gone
        assert set(response_times(item)) == {CAROL}  # Dave's old reply time is gone


def test_moving_the_meeting_while_adding_an_attendee_restarts_the_old_ones_only(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app())
        _change(
            session,
            item,
            _app(start="20260714T090000Z", end="20260714T093000Z", attendees=(CAROL, DAVE, ERIN)),
        )
        # Carol and Dave are asked again about the new time; Erin was never asked about the old one.
        assert _statuses(item) == {CAROL: NOT_RESPONDED, DAVE: NOT_RESPONDED, ERIN: None}


# --------------------------------------------------------------------------- #
# One occurrence
# --------------------------------------------------------------------------- #


def _series_with_occurrence_answers(session: Session) -> Item:
    """A weekly series both accepted, with two occurrences that carry their own attendee rows."""
    item = _meeting_with_answers(session, _app(weekly=10))
    for instance_id in (SECOND, THIRD):
        _change(
            session,
            item,
            _occurrence(
                instance_id,
                attendees=[(CAROL, ACCEPT), (DAVE, ACCEPT)],
                Subject="Planning (edited)",
            ),
        )
    return item


def _exception_statuses(item: Item, instance_id: str) -> list[int | None]:
    exceptions = json.loads(calendar_prop(item, "_exceptions") or "{}")
    assert EXCEPTIONS_KEY == "eas:Calendar:_exceptions"
    return [row["AttendeeStatus"] for row in exceptions[instance_id]["Attendees"]]


def test_moving_one_occurrence_restarts_only_that_occurrences_rows(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _series_with_occurrence_answers(session)
        assert _exception_statuses(item, SECOND) == [ACCEPT, ACCEPT]

        _change(
            session,
            item,
            _occurrence(SECOND, StartTime="20260720T100000Z", EndTime="20260720T103000Z"),
        )

        assert _exception_statuses(item, SECOND) == [NOT_RESPONDED, NOT_RESPONDED]
        assert _exception_statuses(item, THIRD) == [ACCEPT, ACCEPT]  # another occurrence: as it was
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}  # the series' own answers stand


def test_editing_one_occurrence_without_moving_it_keeps_its_rows(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _series_with_occurrence_answers(session)
        mails = _mails(session)

        _change(session, item, _occurrence(SECOND, Subject="Planning (renamed)"))

        assert _mails(session) == mails + 1  # the attendees are told about the new title...
        assert _exception_statuses(item, SECOND) == [ACCEPT, ACCEPT]  # ...and keep their answers


def test_an_occurrence_move_with_no_attendee_rows_leaves_the_series_alone(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _meeting_with_answers(session, _app(weekly=10))
        _change(
            session,
            item,
            _occurrence(SECOND, StartTime="20260720T100000Z", EndTime="20260720T103000Z"),
        )
        assert _statuses(item) == {CAROL: ACCEPT, DAVE: DECLINE}


def test_resending_an_occurrences_own_time_is_not_a_move(tmp_path: Path) -> None:
    """The occurrence already starts and ends there: naming that time again moves nothing."""
    with session_scope(_factory(tmp_path)) as session:
        item = _series_with_occurrence_answers(session)
        _change(
            session,
            item,
            _occurrence(SECOND, StartTime=SECOND, EndTime="20260720T093000Z", Subject="Again"),
        )
        assert _exception_statuses(item, SECOND) == [ACCEPT, ACCEPT]
