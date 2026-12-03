"""Stored reminder dates: writers, spellings, calendar edges."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver.store import Item, ItemProperty
from pyexchangeserver.web.apps.reminders import model as rm

from .conftest import Box

UTC_ZONE = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")
TOKYO = ZoneInfo("Asia/Tokyo")

# ---- reminders ------------------------------------------------------------------------------


def _make(box: Box, zone: ZoneInfo = UTC_ZONE, **fields: Any) -> rm.Reminder:
    saved = box.write(rm.create_reminder, zone, rm.ReminderInput(title="Call", **fields))
    assert saved.reminder is not None, saved.errors
    return saved.reminder


def _put(box: Box, mid: int, props: dict[str, str]) -> None:
    with box.factory() as session, session.begin():
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        have = {p.prop_key: p for p in item.properties}
        for key, value in props.items():
            if key in have:
                have[key].value_text = value
            else:
                item.properties.append(ItemProperty(prop_key=key, prop_type=0x1F, value_text=value))
        item.change_number += 1


def _bag(box: Box, mid: int) -> dict[str, str | None]:
    with box.factory() as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return {p.prop_key: p.value_text for p in item.properties}


def test_a_year_before_1000_is_refused_with_the_date_message() -> None:
    errors = rm.validate(rm.ReminderInput(title="x", due_date="0999-03-01"))
    assert errors == {"due_date": "Enter a date."}
    assert rm.validate(rm.ReminderInput(title="x", due_date="9001-01-01")) == {
        "due_date": "Enter a date."
    }
    assert rm.validate(rm.ReminderInput(title="x", due_date="1000-01-01")) == {}
    assert rm.validate(rm.ReminderInput(title="x", due_date="9000-12-31")) == {}


def test_the_calendar_edges_are_refused_not_a_crash(box: Box) -> None:
    for day, at, zone in (
        ("0001-01-01", "00:00", TOKYO),
        ("9999-12-31", "23:00", NEW_YORK),
        ("0999-03-01", "09:00", UTC_ZONE),
    ):
        saved = box.write(
            rm.create_reminder, zone, rm.ReminderInput(title="x", due_date=day, due_time=at)
        )
        assert saved.reminder is None and saved.errors == {"due_date": "Enter a date."}


def test_the_writer_pads_the_year_to_four_digits() -> None:
    assert rm.punctuated(datetime(999, 3, 1, 9, tzinfo=UTC)) == "0999-03-01T09:00:00.000Z"
    assert rm._now_punctuated(datetime(999, 3, 1, 9, tzinfo=UTC)) == "0999-03-01T09:00:00.000Z"


def test_a_compact_stored_due_and_alert_show_and_survive_an_unchanged_save(box: Box) -> None:
    made = _make(box, due_date="2026-07-13", due_time="09:00")
    _put(
        box,
        made.mid,
        {
            rm.UTC_DUE_DATE: "20260713T090000.000Z",
            rm.DUE_DATE: "20260713T000000.000Z",
            rm.REMINDER_TIME_KEY: "20260713T090000.000Z",
            rm.REMINDER_SET_KEY: "1",
        },
    )
    page = box.read(lambda s, mb: rm.reminders_page(s, mb, box.user_id, UTC_ZONE))
    shown = next(r for r in page.reminders if r.mid == made.mid)
    assert shown.due == rm.Due(date(2026, 7, 13), time(9, 0))
    form = rm.input_of(shown)
    saved = box.write(rm.update_reminder, UTC_ZONE, made.mid, shown.change_number, form)
    assert saved.reminder is not None, saved.errors
    bag = _bag(box, made.mid)
    assert bag[rm.UTC_DUE_DATE] == "2026-07-13T09:00:00.000Z"
    assert bag[rm.REMINDER_TIME_KEY] == "2026-07-13T09:00:00.000Z"


def test_a_stored_year_1_alert_does_not_break_the_page_for_a_viewer_west_of_utc(
    box: Box,
) -> None:
    made = _make(box, due_date="2026-07-13", due_time="09:00")
    _put(
        box,
        made.mid,
        {
            rm.REMINDER_TIME_KEY: "0001-01-01T00:00:00.000Z",
            rm.REMINDER_SET_KEY: "1",
        },
    )
    page = box.read(lambda s, mb: rm.reminders_page(s, mb, box.user_id, NEW_YORK))
    shown = next(r for r in page.reminders if r.mid == made.mid)
    assert shown.due == rm.Due(date(1, 1, 1))


def test_due_of_shows_the_day_alone_when_the_zone_cannot_hold_the_instant() -> None:
    values = {
        rm.REMINDER_SET_KEY: "1",
        rm.REMINDER_TIME_KEY: "0001-01-01T00:00:00.000Z",
    }
    assert rm.due_of(values, NEW_YORK) == rm.Due(date(1, 1, 1))
    assert rm.due_of(values, UTC_ZONE) == rm.Due(date(1, 1, 1), time(0, 0))
