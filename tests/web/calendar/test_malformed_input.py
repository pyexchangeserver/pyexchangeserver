"""Malformed input answers a 4xx or a default, never a 500.

Every case is a value a browser would not send but anyone can: a Unicode digit (``str.isdigit()`` is
true for ``"²"``, ``int()`` refuses it), thousands of digits, dates at either end of the calendar, a
time that carries an offset."""

from __future__ import annotations

from datetime import date, time

import pytest

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar.digits import alert_of, is_number, number_of
from pyexchangeserver.web.apps.calendar.forms import time_of
from pyexchangeserver.web.apps.calendar.model import EventInput

from ..harness import WebFactory
from .crafted import EDGE_DAYS
from .support import calendar_web, default_fid, event_form, save, stored, timed

BIG = "9" * 5000


@pytest.mark.parametrize(
    "path",
    [
        "/calendar?view=month&date=9999-12-15",
        "/calendar?view=week&date=9999-12-31",
        "/calendar?view=day&date=9999-12-31",
        "/calendar?view=week&date=0001-01-01",
        "/calendar?view=day&date=0001-01-01",
        "/calendar?view=month&date=0001-01-01",
        "/calendar/event/%C2%B2",  # a Unicode digit passes str.isdigit(), int() refuses it
        "/calendar/event/%C2%B2/edit",
        "/calendar/event/%C2%B2/delete",
        f"/calendar/event/{BIG}",
        "/calendar?event=%C2%B2",
        f"/calendar?event={BIG}",
        "/calendar?event=1:%C2%B2%C2%B2%C2%B2%C2%B2%C2%B2%C2%B2%C2%B2%C2%B2T000000Z",
        "/calendar?edit_calendar=%C2%B2",
        f"/calendar?edit_calendar={BIG}",
        "/calendar/event/new?date=9999-12-31",
        "/calendar/event/new?date=0001-01-01",
        "/calendar/event/new?start=09:00%2B05:00",
        "/calendar/calendars/%C2%B2/delete",
        "/calendar/settings?section=events",
    ],
)
async def test_get_input_is_never_a_500(make_web: WebFactory, path: str) -> None:
    cal = await calendar_web(make_web)
    response = await cal.get(path)
    assert response.status < 500, (path, response.status)


@pytest.mark.parametrize("view", ["day", "week", "month"])
@pytest.mark.parametrize("day", EDGE_DAYS)
async def test_a_page_at_either_end_of_the_calendar_is_drawn(
    make_web: WebFactory, view: str, day: str
) -> None:
    """The date is kept inside the years the calendar draws; the page is still a page."""
    cal = await calendar_web(make_web, zone="Pacific/Kiritimati")
    response = await cal.get(f"/calendar?view={view}&date={day}")
    assert response.status == 200
    assert ("1000" in await response.text()) == (day.startswith("0001"))


@pytest.mark.parametrize(
    "fields",
    [
        {"alert": "²"},
        {"alert": BIG},
        {"rep_days": "²", "repeat": "custom", "rep_unit": "week"},
        {"rep_every": "²", "repeat": "custom"},
        {"rep_every": "--5", "repeat": "custom"},
        {"rep_count": BIG, "repeat": "custom", "rep_ends": "count"},
        {"change_number": "²"},
        {"busy": "²"},
        {"calendar": "²"},
        {"start_date": "9999-12-31", "end_date": "9999-12-31"},
        {"start_date": "0001-01-01", "end_date": "0001-01-01"},
        {"repeat": "custom", "rep_ends": "until", "rep_until": "9999-12-31"},
        {"start_time": "09:00+05:00"},
        {"end_time": "10:00-01:00"},
        {"all_day": "1", "start_date": "9999-12-31", "end_date": "9999-12-31"},
    ],
    ids=lambda fields: ",".join(f"{k}={str(v)[:12]}" for k, v in fields.items()),
)
async def test_a_posted_event_with_a_malformed_field_is_a_4xx(
    make_web: WebFactory, fields: dict[str, str]
) -> None:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    response = await cal.post("/calendar/event/new", {**event_form(fid), **fields})
    assert response.status < 500, response.status
    assert response.status in (303, 422), response.status


@pytest.mark.parametrize(
    ("day", "at"),
    [
        ("9999-12-31", "23:30"),
        ("0001-01-01", "00:00"),
        ("9000-12-31", "23:30"),
        ("2026-10-27", "09:00+05:00"),
        ("²", "09:00"),
    ],
)
@pytest.mark.parametrize("gesture", ["move", "resize"])
async def test_a_drag_to_the_edge_of_the_calendar_or_nonsense_is_a_4xx(
    make_web: WebFactory, day: str, at: str, gesture: str
) -> None:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    made = save(
        cal.harness.factory, cal.account, timed("x", date(2026, 10, 20), time(9), time(10), fid=fid)
    )
    cn = stored(cal.harness.factory, cal.account, made.mid)["change_number"]
    fields = (
        {"start_date": day, "start_time": at}
        if gesture == "move"
        else {"end_date": day, "end_time": at}
    )
    response = await cal.post(
        f"/calendar/event/{made.mid}/{gesture}",
        {**fields, "change_number": cn},
        Accept="application/json",
    )
    assert response.status < 500, response.status
    after = stored(cal.harness.factory, cal.account, made.mid)
    if response.status != 200:  # refused: nothing moved
        assert after["change_number"] == cn


async def test_settings_with_a_unicode_digit_is_a_4xx(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    for fields in (
        {"default_alert": "²", "default_calendar": ""},
        {"default_alert": BIG, "default_calendar": ""},
        {"default_alert": "none", "default_calendar": "²"},
        {"default_alert": "none", "default_calendar": BIG},
    ):
        response = await cal.post("/calendar/settings", {"section": "events", **fields})
        assert response.status in (303, 422), (fields, response.status)


async def test_answering_with_a_malformed_id_or_occurrence_is_a_4xx(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    for path in ("/calendar/invitations/%C2%B2/answer", f"/calendar/invitations/{BIG}/answer"):
        response = await cal.post(path, {"response": "accept"})
        assert response.status == 404
    response = await cal.post(
        "/calendar/invitations/1/answer", {"response": "accept", "scope": "this", "occ": "²" * 16}
    )
    assert response.status == 404


def test_a_time_with_an_offset_is_no_wall_clock_time() -> None:
    assert time_of("09:00") == time(9)
    assert time_of("09:00+05:00") is None
    assert time_of("09:00Z") is None
    assert time_of("25:00") is None


def test_numbers_are_ascii_digits_of_a_sane_length() -> None:
    assert is_number("12") and not is_number("") and not is_number("²") and not is_number("١٢")
    assert not is_number("1" * 19) and is_number("1" * 18)
    assert number_of("-5") == -5 and number_of("--5", 7) == 7 and number_of("²", 3) == 3
    assert number_of(BIG, 4) == 4
    assert alert_of("15") == 15 and alert_of("none") is None and alert_of("²") is None
    assert alert_of(BIG) == 10**9  # out of range, so the editor says so


def test_an_event_with_dates_outside_the_calendars_years_is_invalid() -> None:
    data = EventInput(
        calendar_fid=1,
        start_date=date(9999, 12, 31),
        end_date=date(9999, 12, 31),
        start_time=time(9),
        end_time=time(10),
        zone="Europe/London",
    )
    errors = data.validate(calendar_fids={1})
    assert set(errors) == {"start_date", "end_date"}
    assert "year 1000" in errors["start_date"]
