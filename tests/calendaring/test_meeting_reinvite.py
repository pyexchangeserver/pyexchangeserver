"""SEQUENCE-aware re-invites on the attendee's calendar.

A REQUEST for a UID already on the attendee's calendar used to rebuild the copy from scratch, so
every duplicate (a retry, a forwarded copy, a no-op "update") put an accepted meeting back to
NotResponded / Tentative. RFC 5546 §2.1.4 orders the organizer's versions by SEQUENCE: an OLDER one
is outdated and must not touch the copy; an equal or newer one keeps the attendee's answer
(ResponseType, BusyStatus) unless it MOVES the meeting (start, end, all-day, recurrence, a recurring
series' zone).
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import calendar_prop, materialise_appointment
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.constants import CATEGORIES_KEY
from pyexchangeserver.store.service import folder_by_role, set_categories

ORGANIZER = "carol@remote.example"
ATTENDEE = "alice@example.com"
UID = "reinvite-uid"
START, END = "20260801T150000Z", "20260801T160000Z"
_PT = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reinvite.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTENDEE, "pw", display_name="Alice Attendee")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ATTENDEE)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _invite(
    *,
    sequence: int = 0,
    start: str = START,
    end: str = END,
    summary: str = "Sprint review",
    location: str = "HQ",
    rrule: str | None = None,
    tzid: str | None = None,
    vtimezone: list[str] | None = None,
) -> bytes:
    organizer = Party(email=ORGANIZER, name="Carol Organizer")
    guest = Party(email=ATTENDEE, name="Alice")
    vcalendar = build_vcalendar(
        uid=UID,
        dtstamp="20260801T090000Z",
        dtstart=start,
        dtend=end,
        summary=summary,
        organizer=organizer,
        attendees=[guest],
        location=location,
        rrule=rrule,
        sequence=sequence,
        tzid=tzid,
        vtimezone=vtimezone,
    )
    return build_meeting_email(
        organizer=organizer, attendees=[guest], subject=summary, vcalendar=vcalendar
    )


def _copy(session: Session, mailbox: Mailbox) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    (appointment,) = session.scalars(
        select(Item).where(Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment")
    ).all()
    return appointment


def _answered(copy: Item, *, reminder: str | None = None) -> None:
    """The attendee accepts on their device: ResponseType 3, BusyStatus 2 (and an alert)."""
    for prop in copy.properties:
        if prop.prop_key == "eas:Calendar:ResponseType":
            prop.value_text = "3"
        elif prop.prop_key == "eas:Calendar:BusyStatus":
            prop.value_text = "2"
    if reminder is not None:
        copy.properties.append(
            ItemProperty(prop_key="eas:Calendar:Reminder", prop_type=_PT, value_text=reminder)
        )


def _answer(copy: Item) -> tuple[str | None, str | None]:
    return calendar_prop(copy, "ResponseType"), calendar_prop(copy, "BusyStatus")


def test_the_placed_copy_starts_unanswered_and_stores_the_sequence(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite(sequence=4))
        copy = _copy(session, mailbox)
        assert _answer(copy) == ("5", "1")  # NotResponded / Tentative
        assert calendar_prop(copy, "Sequence") == "4"


def test_an_identical_resend_keeps_the_answer_and_does_not_resync(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy, reminder="15")
        session.flush()
        change_number = copy.change_number

        deliver(session, mailbox, _invite())
        deliver(session, mailbox, _invite())

        assert _answer(copy) == ("3", "2")
        assert calendar_prop(copy, "Reminder") == "15"  # the user's own alert is untouched too
        assert copy.change_number == change_number  # nothing to redownload


def test_a_newer_sequence_that_changes_other_fields_keeps_the_answer(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()
        change_number = copy.change_number

        deliver(
            session, mailbox, _invite(sequence=1, summary="Sprint review (room 4)", location="R4")
        )

        assert _answer(copy) == ("3", "2")
        assert copy.subject == "Sprint review (room 4)"  # the update itself did land
        assert calendar_prop(copy, "Location") == "R4"
        assert calendar_prop(copy, "Sequence") == "1"
        assert copy.change_number > change_number


def test_a_newer_sequence_that_moves_the_meeting_asks_again(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()

        deliver(session, mailbox, _invite(sequence=1, start="20260802T150000Z", end=END))
        assert _answer(copy) == ("5", "1")
        assert calendar_prop(copy, "StartTime") == "20260802T150000Z"

        _answered(copy)
        deliver(
            session, mailbox, _invite(sequence=2, start="20260802T150000Z", end="20260802T170000Z")
        )
        assert _answer(copy) == ("5", "1")  # a new END moves it too


def test_a_new_recurrence_pattern_asks_again(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite(rrule="FREQ=WEEKLY;BYDAY=SA"))
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()

        deliver(session, mailbox, _invite(sequence=1, rrule="FREQ=WEEKLY;BYDAY=SA"))
        assert _answer(copy) == ("3", "2")  # same pattern: kept

        deliver(session, mailbox, _invite(sequence=2, rrule="FREQ=WEEKLY;INTERVAL=2;BYDAY=SA"))
        assert _answer(copy) == ("5", "1")  # a different pattern: moved


def test_a_zone_change_of_a_recurring_series_asks_again(tmp_path: Path) -> None:
    london = [
        "BEGIN:VTIMEZONE",
        "TZID:Europe/London",
        "BEGIN:STANDARD",
        "DTSTART:19701025T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
        "TZOFFSETFROM:+0100",
        "TZOFFSETTO:+0000",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:19700329T010000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
        "TZOFFSETFROM:+0000",
        "TZOFFSETTO:+0100",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        weekly = "FREQ=WEEKLY;BYDAY=SA"
        deliver(session, mailbox, _invite(rrule=weekly))  # UTC series
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()

        # Same instants, same pattern -- but now expanded in London time: the wall clock moves.
        deliver(
            session,
            mailbox,
            _invite(
                sequence=1,
                rrule=weekly,
                start="20260801T140000",
                end="20260801T150000",
                tzid="Europe/London",
                vtimezone=london,
            ),
        )
        assert _answer(copy) == ("5", "1")


def test_an_older_sequence_is_outdated_and_changes_nothing(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite(sequence=2, start="20260802T150000Z", summary="Moved"))
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()
        change_number = copy.change_number

        late = deliver(session, mailbox, _invite(sequence=1))  # crossed in the mail
        session.flush()

        assert late.message_class == "IPM.Schedule.Meeting.Request"  # still filed in the Inbox
        assert copy.subject == "Moved"
        assert calendar_prop(copy, "StartTime") == "20260802T150000Z"
        assert calendar_prop(copy, "Sequence") == "2"
        assert _answer(copy) == ("3", "2")
        assert copy.change_number == change_number


def test_an_older_request_cannot_resurrect_a_cancelled_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        cancel_vcal = build_vcalendar(
            uid=UID,
            dtstamp="20260801T100000Z",
            dtstart=START,
            dtend=END,
            summary="Sprint review",
            organizer=Party(email=ORGANIZER),
            attendees=[Party(email=ATTENDEE)],
            method="CANCEL",
            sequence=1,
        )
        deliver(
            session,
            mailbox,
            build_meeting_email(
                organizer=Party(email=ORGANIZER),
                attendees=[Party(email=ATTENDEE)],
                subject="Canceled",
                vcalendar=cancel_vcal,
                method="CANCEL",
            ),
        )
        assert calendar_prop(copy, "MeetingStatus") == "7"

        deliver(session, mailbox, _invite())  # the original request, delivered late

        assert calendar_prop(copy, "MeetingStatus") == "7"  # still cancelled


def test_equal_sequence_with_a_different_time_is_an_update_not_a_resend(tmp_path: Path) -> None:
    """An organizer that forgets to bump SEQUENCE still moved the meeting: ask again."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy)
        session.flush()

        deliver(session, mailbox, _invite(start="20260802T150000Z", end="20260802T160000Z"))

        assert calendar_prop(copy, "StartTime") == "20260802T150000Z"
        assert _answer(copy) == ("5", "1")


def test_a_cancelled_copy_needs_a_newer_version_to_come_back(tmp_path: Path) -> None:
    """An organizer that never bumps SEQUENCE cancels at the SAME number as the request: the
    duplicate of that request must not undo the cancellation."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        organizer, guest = Party(email=ORGANIZER), Party(email=ATTENDEE)
        cancel = build_vcalendar(
            uid=UID,
            dtstamp="20260801T100000Z",
            dtstart=START,
            dtend=END,
            summary="Sprint review",
            organizer=organizer,
            attendees=[guest],
            method="CANCEL",
            sequence=0,
        )
        deliver(
            session,
            mailbox,
            build_meeting_email(
                organizer=organizer,
                attendees=[guest],
                subject="Canceled",
                vcalendar=cancel,
                method="CANCEL",
            ),
        )
        deliver(session, mailbox, _invite())
        assert calendar_prop(copy, "MeetingStatus") == "7"

        deliver(session, mailbox, _invite(sequence=1))  # a genuinely newer version reinstates it
        assert calendar_prop(copy, "MeetingStatus") == "3"


# --------------------------------------------------------------------------- #
# What the attendee set on their own copy survives an update
# --------------------------------------------------------------------------- #


def test_a_newer_update_keeps_the_attendees_own_alert(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy, reminder="30")  # the attendee accepted and asked for a 30-minute alert
        session.flush()

        deliver(session, mailbox, _invite(sequence=1, location="R4"))

        assert calendar_prop(copy, "Location") == "R4"  # the update itself landed
        assert calendar_prop(copy, "Reminder") == "30"  # ...without taking their alert
        assert _answer(copy) == ("3", "2")


def test_a_rescheduling_update_keeps_the_alert_but_asks_again(tmp_path: Path) -> None:
    """The alert is relative to the start ("30 minutes before"), so it follows the meeting."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy, reminder="30")
        session.flush()

        deliver(session, mailbox, _invite(sequence=1, start="20260802T150000Z", end=END))

        assert calendar_prop(copy, "StartTime") == "20260802T150000Z"
        assert _answer(copy) == ("5", "1")
        assert calendar_prop(copy, "Reminder") == "30"


def test_an_update_leaves_a_copy_with_no_alert_without_one(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        deliver(session, mailbox, _invite(sequence=1, location="R4"))
        assert calendar_prop(copy, "Reminder") is None  # nothing is invented for them


def test_the_attendees_categories_survive_an_update(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        set_categories(session, copy, ["Work", "Planning"])
        session.flush()

        deliver(session, mailbox, _invite(sequence=1, start="20260802T150000Z", end=END))

        stored = next(p.value_text for p in copy.properties if p.prop_key == CATEGORIES_KEY)
        assert json.loads(stored or "[]") == ["Work", "Planning"]


def test_the_alert_survives_answering_a_resent_invitation(tmp_path: Path) -> None:
    """Accepting from the (updated) request email materialises the copy again: same rule."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _invite())
        copy = _copy(session, mailbox)
        _answered(copy, reminder="30")
        session.flush()
        update = deliver(session, mailbox, _invite(sequence=1, location="R4"))
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None

        materialise_appointment(session, calendar, update, 3)

        assert calendar_prop(copy, "Location") == "R4"
        assert calendar_prop(copy, "Reminder") == "30"
