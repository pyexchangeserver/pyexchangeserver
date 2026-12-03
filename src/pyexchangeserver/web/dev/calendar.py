"""Dev-instance seed data for Calendar (owned by its lane), made through the web's own write layer.

Per user: events this week and next (a timed one with a location, notes and an alert; overlapping
ones; an all-day one and a three-day one), a weekly series with one edited and one deleted
occurrence, a DAILY series that crosses both autumn clock changes (London on 25 October, New York
on 1 November), an event made in another zone (New York) and one in Tokyo, a second calendar
("Work", blue) with an event of its own, a meeting the user organizes and, from the other seeded
user's identical one, an unanswered invitation in the Inbox.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ...meetings import make_meeting
from ...store import Mailbox, Recipient, RecipientType
from ..apps.calendar.calendars import create_calendar
from ..apps.calendar.model import (
    EventInput,
    calendars_of,
    event_detail,
    event_item,
)
from ..apps.calendar.repeat import RepeatInput
from ..apps.calendar.writes import create_event, delete_event, update_event
from ..core.prefs import DEFAULT_TIMEZONE

LONDON = "Europe/London"


def _timed(
    title: str,
    day: date,
    start: time,
    end: time,
    fid: int,
    *,
    zone: str = LONDON,
    repeat: RepeatInput | None = None,
    location: str = "",
    alert: int | None = None,
    notes: str = "",
) -> EventInput:
    return EventInput(
        title=title,
        location=location,
        calendar_fid=fid,
        start_date=day,
        start_time=start,
        end_date=day,
        end_time=end,
        zone=zone,
        repeat=repeat or RepeatInput(),
        alert=alert,
        notes=notes,
    )


def _all_day(title: str, first: date, last: date, fid: int) -> EventInput:
    return EventInput(title=title, calendar_fid=fid, all_day=True, start_date=first, end_date=last)


def seed(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Add Calendar fixtures to one user's mailbox through ``store.service``."""
    viewer = ZoneInfo(DEFAULT_TIMEZONE)
    user_id = mailbox.owner_user_id
    home = next(c.fid for c in calendars_of(session, mailbox.id, user_id) if c.is_default)
    work_made = create_calendar(session, mailbox.id, user_id, "Work", "blue")
    assert work_made.fid is not None
    work = work_made.fid

    def add(data: EventInput) -> int:
        result = create_event(session, mailbox, data, viewer=viewer, week_start=0)
        assert result.mid is not None
        return result.mid

    sunday = week_of(datetime.now(UTC).date())

    def on(offset: int) -> date:
        """The day ``offset`` days after this week's Sunday (1 is Monday, 8 next Monday...)."""
        return sunday + timedelta(days=offset)

    # This week and next: plain, with a location, notes and an alert.
    add(
        _timed(
            "Dentist",
            on(2),
            time(8, 30),
            time(9, 15),
            home,
            location="12 High Street",
            alert=30,
            notes="Bring the forms.\nAsk about the crown.",
        )
    )
    add(_timed("Lunch with Sam", on(3), time(12, 30), time(13, 30), home, location="Café Nero"))
    add(
        _timed("Call with New York", on(4), time(10, 0), time(11, 0), home, zone="America/New_York")
    )
    add(_timed("Morning in Tokyo", on(5), time(9, 0), time(10, 0), home, zone="Asia/Tokyo"))
    add(_timed("Gym", on(9), time(7, 0), time(8, 0), home))
    add(_timed("Team offsite", on(10), time(10, 0), time(16, 0), work, location="Riverside Hotel"))

    # Overlapping events side by side, on Wednesday (a Sunday-first week).
    add(_timed("Design review", on(3), time(9, 0), time(10, 30), work))
    add(_timed("Planning", on(3), time(9, 30), time(11, 0), home))
    add(_timed("1:1 with Alex", on(3), time(10, 0), time(10, 45), work))

    # All day: one day, and three days.
    add(_all_day("Public holiday", on(5), on(5), home))
    add(_all_day("Conference", on(10), on(12), work))

    # A weekly series with one edited and one deleted occurrence.
    weekly = add(
        _timed(
            "Weekly sync",
            on(1),
            time(9, 0),
            time(9, 30),
            work,
            repeat=RepeatInput(kind="weekly"),
        )
    )
    detail = event_detail(session, mailbox.id, user_id, weekly, _instance(on(8), 9), viewer)
    if detail is not None:
        edit = detail.form
        edit.title, edit.scope, edit.start_time, edit.end_time = (
            "Weekly sync (moved)",
            "this",
            time(14, 0),
            time(14, 30),
        )
        update_event(session, mailbox.id, user_id, weekly, edit, viewer=viewer, week_start=0)
    later = event_detail(session, mailbox.id, user_id, weekly, _instance(on(15), 9), viewer)
    if later is not None:
        delete_event(
            session,
            mailbox.id,
            user_id,
            weekly,
            change_number=later.change_number,
            scope="this",
            occurrence=_instance(on(15), 9),
            viewer=viewer,
        )

    # A daily series across the clock changes of the autumn of 2026 (25 October London,
    # 1 November New York): the same wall clock in London, a different hour in UTC.
    add(
        _timed(
            "Autumn standup",
            date(2026, 10, 23),
            time(8, 30),
            time(9, 0),
            home,
            repeat=RepeatInput(kind="custom", unit="day", every=1, ends="count", count=12),
        )
    )

    # A meeting the user organizes (the other user is invited and gets it in the Inbox).
    meeting = add(_timed("Project kickoff", on(4), time(14, 0), time(15, 0), home))
    item = event_item(session, mailbox.id, meeting)
    if item is not None:
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=peer,
                display_name=peer.split("@", 1)[0].title(),
                attendee_type=1,
            )
        )
        session.flush()
        make_meeting(session, mailbox, item)
        session.flush()


def week_of(today: date) -> date:
    """The Sunday on or before ``today``: the first day of the week the Calendar opens on."""
    return today - timedelta(days=(today.weekday() + 1) % 7)


def _instance(day: date, hour: int) -> str:
    """The InstanceId of the occurrence at ``hour`` London time on ``day`` (summer or winter)."""
    local = datetime.combine(day, time(hour), tzinfo=ZoneInfo(LONDON))
    return local.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
