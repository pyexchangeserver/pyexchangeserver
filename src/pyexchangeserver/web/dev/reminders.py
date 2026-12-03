"""Dev-instance seed data for Reminders (owned by its lane): the default list and two more, an
overdue reminder, some due today (with and without a time), scheduled ones, completed ones, a
repeating one, priorities and notes. Dates are relative to today in London (the zone a user has
until their browser reports its own). Written through the Reminders model (``store.service``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ...store import Mailbox
from ..apps.reminders import model

ZONE = ZoneInfo("Europe/London")


def seed(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Add the Reminders fixtures to one user's mailbox through the model (``store.service``)."""
    today = model.today_in(ZONE)
    user_id = mailbox.owner_user_id
    shopping = model.create_list(session, mailbox.id, user_id, "Shopping", "green")
    work = model.create_list(session, mailbox.id, user_id, "Office", "purple")
    assert shopping is not None and work is not None

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    def add(title: str, **fields: Any) -> model.Reminder:
        saved = model.create_reminder(
            session,
            mailbox.id,
            ZONE,
            model.ReminderInput(title=title, **fields),
        )
        assert saved.reminder is not None, saved.errors
        return saved.reminder

    add(
        "Renew passport", due_date=day(-3), priority=model.PRIORITY_HIGH, notes="Photo and form D1."
    )
    add("Pay the electricity bill", due_date=day(-1), due_time="17:00")
    add("Call the dentist", due_date=day(0), due_time="09:30", notes="Ask about the crown.")
    add("Water the plants", due_date=day(0), repeat="daily")
    add("Reply to Sam", due_date=day(0), priority=model.PRIORITY_LOW)
    add("Book the flights", due_date=day(1))
    add("Take out the bins", due_date=day(3), due_time="07:30", repeat="weekly")
    add("Plan the summer trip", due_date=day(9), notes="Check the visa rules first.")
    add("Read a book")
    add("Milk", list_fid=shopping.fid)
    add("Bread", list_fid=shopping.fid, due_date=day(0))
    add("Coffee beans", list_fid=shopping.fid, priority=model.PRIORITY_HIGH)
    add(
        "Send the quarterly report",
        list_fid=work.fid,
        due_date=day(2),
        priority=model.PRIORITY_HIGH,
    )
    add("Book the meeting room", list_fid=work.fid, due_date=day(5), due_time="14:00")
    add("Monthly invoice run", list_fid=work.fid, due_date=day(12), repeat="monthly")

    for title, days_ago in (
        ("Buy stamps", 1),
        ("Return the library book", 2),
        ("Order the cake", 6),
    ):
        done = add(title, due_date=day(-days_ago - 1))
        model.set_completed(
            session, mailbox.id, ZONE, done.mid, True, datetime.now(UTC) - timedelta(days=days_ago)
        )
