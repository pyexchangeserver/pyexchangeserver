"""The Reminders dev seed: lists, overdue, today, scheduled, completed, repeating, priorities."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver.store import Mailbox
from pyexchangeserver.web.apps.reminders import model as m
from pyexchangeserver.web.dev.reminders import seed

from .conftest import Box

LONDON = ZoneInfo("Europe/London")


def test_the_seed_fills_the_reminders_app(box: Box) -> None:
    with box.factory.begin() as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == box.mailbox_id))
        assert mailbox is not None
        seed(session, mailbox, address="alice@example.invalid", peer="bob@example.invalid")
    page = box.read(lambda s, mb: m.reminders_page(s, mb, box.user_id, LONDON))
    assert [x.name for x in page.lists][1:] == ["Office", "Shopping"] and page.lists[0].is_default
    counts = page.counts()
    assert counts["today"] >= 4 and counts["completed"] >= 3 and counts["all"] >= 12
    assert counts["scheduled"] < counts["all"]  # some have no date
    overdue = [r for r in page.reminders if r.overdue(page.today)]
    assert len(overdue) >= 2
    assert {r.priority for r in page.reminders} == {0, 1, 2}
    assert {r.repeat for r in page.reminders} >= {"daily", "weekly", "monthly"}
    assert any(r.alert for r in page.reminders) and any(r.notes for r in page.reminders)
    assert len({r.fid for r in page.reminders}) == 3  # reminders in all three lists
