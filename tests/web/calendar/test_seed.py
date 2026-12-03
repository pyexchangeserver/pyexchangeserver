"""The dev instance's Calendar fixtures (``web/dev/calendar.py``)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import Mailbox, session_scope
from pyexchangeserver.web.apps.calendar.model import calendars_of, rows_between
from pyexchangeserver.web.dev.calendar import seed, week_of

from .support import LONDON, Account, add_user


def seeded(factory: sessionmaker[Session], alice: Account) -> Account:
    bob = add_user(factory, "bob@example.invalid", "Bob")
    with session_scope(factory) as session:
        for who, other in ((alice, bob), (bob, alice)):
            mailbox = session.get(Mailbox, who.mailbox_id)
            assert mailbox is not None
            seed(session, mailbox, address=who.address, peer=other.address)
    return bob


def rows(factory: sessionmaker[Session], who: Account, first: date, days: int):
    with session_scope(factory) as session:
        calendars = calendars_of(session, who.mailbox_id, who.user_id)
        return rows_between(
            session, who.mailbox_id, calendars, (first, first + timedelta(days=days)), LONDON
        )


def test_the_seed_gives_two_calendars_and_a_week_of_every_kind_of_event(factory, alice) -> None:
    seeded(factory, alice)
    with session_scope(factory) as session:
        calendars = calendars_of(session, alice.mailbox_id, alice.user_id)
    assert [(c.name, c.colour) for c in calendars] == [("Calendar", "red"), ("Work", "blue")]
    sunday = week_of(datetime.now(UTC).date())
    week = rows(factory, alice, sunday, 16)
    titles = {r.title for r in week}
    assert {
        "Dentist",
        "Lunch with Sam",
        "Call with New York",
        "Morning in Tokyo",
        "Planning",
        "Design review",
        "1:1 with Alex",
        "Public holiday",
        "Conference",
        "Project kickoff",
        "Gym",
    } <= titles
    assert any(r.all_day for r in week) and any(not r.all_day for r in week)
    assert {r.colour for r in week} >= {"red", "blue"}


def test_the_weekly_series_has_an_edited_and_a_deleted_occurrence(factory, alice) -> None:
    seeded(factory, alice)
    sunday = week_of(datetime.now(UTC).date())
    series = [r for r in rows(factory, alice, sunday, 23) if r.title.startswith("Weekly sync")]
    assert [(r.title, r.edited) for r in series] == [
        ("Weekly sync", False),
        ("Weekly sync (moved)", True),
        ("Weekly sync", False),  # the occurrence two weeks on is deleted
    ]
    days = [r.start.astimezone(LONDON).date() for r in series]
    assert days[2] - days[0] == timedelta(days=21)  # the 14th day is missing


def test_the_autumn_series_crosses_the_clock_changes_keeping_its_wall_clock(factory, alice) -> None:
    seeded(factory, alice)
    found = [r for r in rows(factory, alice, date(2026, 10, 23), 14) if r.title == "Autumn standup"]
    assert len(found) == 12
    assert {r.start.astimezone(LONDON).strftime("%H:%M") for r in found} == {"08:30"}
    assert {r.start.strftime("%H:%M") for r in found} == {"07:30", "08:30"}  # BST, then GMT


def test_each_user_organizes_a_meeting_and_holds_the_other_ones_invitation(factory, alice) -> None:
    bob = seeded(factory, alice)
    from pyexchangeserver.web.apps.calendar.model import invitations_of

    for who in (alice, bob):
        with session_scope(factory) as session:
            invitations = invitations_of(session, who.mailbox_id)
        assert [i.title for i in invitations] == ["Project kickoff"]
    sunday = week_of(datetime.now(UTC).date())
    kickoffs = [r for r in rows(factory, alice, sunday, 7) if r.title == "Project kickoff"]
    assert sorted(r.role for r in kickoffs) == ["attendee", "organizer"]


def test_the_seed_reads_back_through_the_store(factory, alice) -> None:
    seeded(factory, alice)
    with session_scope(factory) as session:
        from pyexchangeserver.store import Item

        classes = set(
            session.scalars(select(Item.message_class).where(Item.mailbox_id == alice.mailbox_id))
        )
    assert "IPM.Appointment" in classes
