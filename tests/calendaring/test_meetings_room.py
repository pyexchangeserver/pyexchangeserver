"""Resource (room) mailbox auto-accept at the delivery/meetings layer.

A resource mailbox (a bookable Room) runs Exchange's Resource Booking Attendant:
when a meeting REQUEST is delivered it books the room on the room's own calendar
and replies ACCEPTED to the organizer, unless the room is already booked for an
overlapping window — then it replies DECLINED and books nothing. These tests
drive the low-level :func:`pyexchangeserver.delivery.deliver` hook directly with
iMIP REQUEST mail, so they exercise the auto-accept + conflict logic without the
EWS/EAS front-ends (that end-to-end flow lives in test_ews_room_resource).
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import EXCEPTIONS_KEY, RECURRENCE_KEY, calendar_prop
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

_ORGANIZER = "organizer@example.com"
_ROOM = "room1@example.com"


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'room.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ORGANIZER, "pw", display_name="Olivia Organizer")
        create_user(session, _ROOM, "pw", display_name="Room One", mailbox_type="Room")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _invite(uid: str, start: str, end: str, *, subject: str = "Sprint review") -> bytes:
    """A minimal iMIP REQUEST inviting the room, from the organizer."""
    organizer = Party(email=_ORGANIZER, name="Olivia Organizer")
    room = Party(email=_ROOM, name="Room One")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart=start,
        dtend=end,
        summary=subject,
        organizer=organizer,
        attendees=[room],
        location="HQ",
        method="REQUEST",
    )
    return build_meeting_email(
        organizer=organizer, attendees=[room], subject=subject, vcalendar=vcalendar
    )


def _room_appointments(session: Session, room: Mailbox) -> list[Item]:
    calendar = folder_by_role(session, room.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )


def _organizer_reply_classes(session: Session) -> list[str]:
    """Message classes of the meeting responses delivered to the organizer's Inbox."""
    organizer = _mailbox(session, _ORGANIZER)
    inbox = folder_by_role(session, organizer.id, SpecialFolder.INBOX)
    assert inbox is not None
    return [
        item.message_class
        for item in session.scalars(select(Item).where(Item.folder_id == inbox.id))
        if item.message_class.startswith("IPM.Schedule.Meeting.Resp")
    ]


def test_room_auto_books_and_accepts(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        deliver(session, room, _invite("uid-1", "20260801T150000Z", "20260801T160000Z"))
        session.flush()

        # The room booked the appointment on its own calendar: Accepted, Busy.
        appointments = _room_appointments(session, room)
        assert len(appointments) == 1
        booked = appointments[0]
        assert calendar_prop(booked, "UID") == "uid-1"
        assert calendar_prop(booked, "ResponseType") == "3"  # Accepted
        assert calendar_prop(booked, "BusyStatus") == "2"  # Busy

        # The organizer received a positive (ACCEPTED) meeting response.
        assert _organizer_reply_classes(session) == ["IPM.Schedule.Meeting.Resp.Pos"]


def test_room_declines_on_conflict_and_does_not_book(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        # First booking succeeds.
        deliver(session, room, _invite("uid-1", "20260801T150000Z", "20260801T160000Z"))
        session.flush()
        # A second, overlapping meeting (different UID) must be declined.
        deliver(session, room, _invite("uid-2", "20260801T153000Z", "20260801T163000Z"))
        session.flush()

        # Only the first meeting is on the room's calendar.
        appointments = _room_appointments(session, room)
        assert [calendar_prop(a, "UID") for a in appointments] == ["uid-1"]

        # The organizer got one accept (uid-1) and one decline (uid-2).
        assert _organizer_reply_classes(session) == [
            "IPM.Schedule.Meeting.Resp.Pos",
            "IPM.Schedule.Meeting.Resp.Neg",
        ]


def test_room_books_back_to_back_non_overlapping(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        # Half-open windows: 15:00-16:00 then 16:00-17:00 do not overlap.
        deliver(session, room, _invite("uid-1", "20260801T150000Z", "20260801T160000Z"))
        session.flush()
        deliver(session, room, _invite("uid-2", "20260801T160000Z", "20260801T170000Z"))
        session.flush()

        appointments = _room_appointments(session, room)
        assert {calendar_prop(a, "UID") for a in appointments} == {"uid-1", "uid-2"}
        assert _organizer_reply_classes(session) == [
            "IPM.Schedule.Meeting.Resp.Pos",
            "IPM.Schedule.Meeting.Resp.Pos",
        ]


def test_resent_invite_refreshes_same_booking(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        deliver(session, room, _invite("uid-1", "20260801T150000Z", "20260801T160000Z"))
        session.flush()
        # A re-sent invite for the SAME UID must not self-conflict; it re-books.
        deliver(session, room, _invite("uid-1", "20260801T150000Z", "20260801T160000Z"))
        session.flush()

        appointments = _room_appointments(session, room)
        assert [calendar_prop(a, "UID") for a in appointments] == ["uid-1"]
        # Both deliveries accepted (idempotent booking, no spurious decline).
        assert _organizer_reply_classes(session) == [
            "IPM.Schedule.Meeting.Resp.Pos",
            "IPM.Schedule.Meeting.Resp.Pos",
        ]


def test_normal_mailbox_still_gets_tentative_placement(tmp_path: Path) -> None:
    """A non-resource mailbox keeps the pre-RSVP tentative-placement behaviour."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        organizer = _mailbox(session, _ORGANIZER)  # a normal (User) mailbox
        assert organizer.is_resource is False
        deliver(session, organizer, _invite("uid-9", "20260801T150000Z", "20260801T160000Z"))
        session.flush()

        # Placed as a tentative (BusyStatus 1) appointment, NOT auto-accepted...
        appointments = _room_appointments(session, organizer)
        assert len(appointments) == 1
        assert calendar_prop(appointments[0], "BusyStatus") == "1"  # Tentative
        assert calendar_prop(appointments[0], "ResponseType") == "5"  # NotResponded
        # ...and no auto-reply was sent back to the organizer address.
        assert _organizer_reply_classes(session) == []


# --- B3.4(c): a per-occurrence override must not collapse a room's recurring booking --- #


def _full_prop(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _recurring_room_invite(uid: str, *, rrule: str = "FREQ=WEEKLY;COUNT=6") -> bytes:
    """A recurring iMIP REQUEST booking the room."""
    organizer = Party(email=_ORGANIZER, name="Olivia Organizer")
    room = Party(email=_ROOM, name="Room One")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart="20260803T150000Z",
        dtend="20260803T160000Z",
        summary="Weekly standup",
        organizer=organizer,
        attendees=[room],
        location="HQ",
        method="REQUEST",
        rrule=rrule,
    )
    return build_meeting_email(
        organizer=organizer, attendees=[room], subject="Weekly standup", vcalendar=vcalendar
    )


def _override_only_room_invite(uid: str) -> bytes:
    """An override-only REQUEST (a single moved occurrence, no master VEVENT)."""
    organizer = Party(email=_ORGANIZER, name="Olivia Organizer")
    room = Party(email=_ROOM, name="Room One")
    vevent = "\r\n".join(
        [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            "DTSTAMP:20260804T090000Z",
            "RECURRENCE-ID:20260810T150000Z",
            "DTSTART:20260810T170000Z",
            "DTEND:20260810T180000Z",
            "SUMMARY:Weekly standup (moved)",
            f"ORGANIZER;CN=Olivia:mailto:{_ORGANIZER}",
            f"ATTENDEE;CN=Room One;ROLE=REQ-PARTICIPANT;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:"
            f"mailto:{_ROOM}",
            "END:VEVENT",
        ]
    )
    vcalendar = (
        "\r\n".join(
            ["BEGIN:VCALENDAR", "PRODID:-//test//EN", "VERSION:2.0", "METHOD:REQUEST", vevent]
            + ["END:VCALENDAR"]
        )
        + "\r\n"
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[room],
        subject="Weekly standup (moved)",
        vcalendar=vcalendar,
        method="REQUEST",
    )


def test_room_override_merges_without_collapsing_series(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        # A recurring booking on the room's calendar.
        deliver(session, room, _recurring_room_invite("uid-rec"))
        session.flush()
        assert _full_prop(_room_appointments(session, room)[0], RECURRENCE_KEY) is not None

        # An override-only REQUEST for the same series: the Resource Booking Attendant
        # must merge the moved occurrence WITHOUT stripping the recurring booking to a
        # single instance, and still re-confirm ACCEPTED.
        deliver(session, room, _override_only_room_invite("uid-rec"))
        session.flush()

        bookings = _room_appointments(session, room)
        assert len(bookings) == 1  # not collapsed / duplicated
        booking = bookings[0]
        assert _full_prop(booking, RECURRENCE_KEY) is not None  # recurrence intact
        assert calendar_prop(booking, "StartTime") == "20260803T150000Z"  # series start intact
        exceptions = json.loads(_full_prop(booking, EXCEPTIONS_KEY) or "{}")
        assert "20260810T150000Z" in exceptions  # the override merged in
        # Both deliveries replied ACCEPTED (initial booking + override re-confirm).
        assert _organizer_reply_classes(session) == [
            "IPM.Schedule.Meeting.Resp.Pos",
            "IPM.Schedule.Meeting.Resp.Pos",
        ]


def test_room_override_reply_names_the_occurrence_it_confirms(tmp_path: Path) -> None:
    # m4b-01: the room's ACCEPTED for a one-occurrence REQUEST answers that occurrence
    # (RFC 5546 §3.2.3 -- the REPLY carries the RECURRENCE-ID), as the series' own does not.
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        deliver(session, room, _recurring_room_invite("uid-rec"))
        deliver(session, room, _override_only_room_invite("uid-rec"))
        session.flush()

        organizer = _mailbox(session, _ORGANIZER)
        inbox = folder_by_role(session, organizer.id, SpecialFolder.INBOX)
        assert inbox is not None
        answers = [
            calendar_prop(item, "RecurrenceId")
            for item in session.scalars(
                select(Item).where(Item.folder_id == inbox.id).order_by(Item.id)
            )
            if item.message_class.startswith("IPM.Schedule.Meeting.Resp")
        ]
        assert answers == [None, "20260810T150000Z"]
