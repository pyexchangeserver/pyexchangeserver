"""Editing ONE occurrence ("This event") changes its title, location, time, alert, Show as and
notes. All Day, Time Zone, Calendar and Invitees belong to the whole series: the form says so, and a
save that asks to change one of them is refused with a field error instead of dropping it
silently (audit K9b)."""

from __future__ import annotations

import json
from datetime import date, time

import pytest

from pyexchangeserver.meetings import EXCEPTIONS_KEY
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar.calendars import create_calendar
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import parse
from .support import by_class, calendar_web, default_fid, event_form, save, stored, texts, timed

SECOND = "20261027T090000Z"  # 9:00 GMT on Tuesday 27 October (the clocks went back on the 25th)
STARTS = date(2026, 10, 20)


async def weekly(make_web: WebFactory):  # noqa: ANN201
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
        other = create_calendar(
            session, cal.account.mailbox_id, cal.account.user_id, "Work", "blue"
        )
        assert other.fid is not None
    made = save(
        cal.harness.factory,
        cal.account,
        timed("Standup", STARTS, time(9), time(10), fid=fid, repeat=RepeatInput(kind="weekly")),
    )
    return cal, fid, other.fid, made.mid


def occurrence_form(fid: int, mid_change: str, **fields: str) -> dict[str, str]:
    return event_form(
        fid,
        scope="this",
        occ=SECOND,
        repeat="weekly",
        start_date="2026-10-27",
        end_date="2026-10-27",
        change_number=mid_change,
        **fields,
    )


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"zone": "Europe/Paris"}, "zone"),
        ({"all_day": "1"}, "all_day"),
        ({"invitee_add": "ann@example.invalid"}, "invitees"),
        ({"invitee": "ann@example.invalid"}, "invitees"),
    ],
    ids=["time-zone", "all-day", "invitee-typed", "invitee-kept"],
)
async def test_a_change_an_occurrence_cannot_hold_is_refused_and_nothing_is_written(
    make_web: WebFactory, fields: dict[str, str], field: str
) -> None:
    cal, fid, _other, mid = await weekly(make_web)
    before = stored(cal.harness.factory, cal.account, mid)
    form = occurrence_form(fid, before["change_number"], title="Renamed too", **fields)
    response = await cal.post(f"/calendar/event/{mid}", form)
    assert response.status == 422
    errors = " ".join(texts(parse(await response.text()), "form-error"))
    assert "can only be changed for All events." in errors
    after = stored(cal.harness.factory, cal.account, mid)
    assert (after["subject"], after.get(EXCEPTIONS_KEY), after["change_number"]) == (
        before["subject"],
        before.get(EXCEPTIONS_KEY),
        before["change_number"],
    ), field


async def test_moving_one_occurrence_to_another_calendar_is_refused(make_web: WebFactory) -> None:
    cal, fid, other, mid = await weekly(make_web)
    before = stored(cal.harness.factory, cal.account, mid)
    form = occurrence_form(fid, before["change_number"], calendar=str(other))
    response = await cal.post(f"/calendar/event/{mid}", form)
    assert response.status == 422 and "Calendar can only be changed" in await response.text()
    assert stored(cal.harness.factory, cal.account, mid)["change_number"] == before["change_number"]


async def test_what_an_occurrence_can_hold_is_saved_as_before(make_web: WebFactory) -> None:
    cal, fid, _other, mid = await weekly(make_web)
    before = stored(cal.harness.factory, cal.account, mid)
    form = occurrence_form(
        fid,
        before["change_number"],
        title="Standup (long)",
        location="Room 2",
        alert="15",
        busy="1",
    )
    response = await cal.post(f"/calendar/event/{mid}", form)
    assert response.status == 303
    entry = json.loads(stored(cal.harness.factory, cal.account, mid)[EXCEPTIONS_KEY])[SECOND]
    assert entry["Subject"] == "Standup (long)" and entry["Location"] == "Room 2"
    assert entry["Reminder"] == "15" and entry["BusyStatus"] == "1"


async def test_the_same_change_for_all_events_is_accepted(make_web: WebFactory) -> None:
    cal, fid, other, mid = await weekly(make_web)
    before = stored(cal.harness.factory, cal.account, mid)
    form = event_form(
        fid,
        scope="all",
        occ=SECOND,
        repeat="weekly",
        start_date="2026-10-27",
        end_date="2026-10-27",
        change_number=before["change_number"],
        calendar=str(other),
        zone="Europe/Paris",
    )
    assert (await cal.post(f"/calendar/event/{mid}", form)).status == 303


async def test_the_editor_of_a_repeating_event_says_what_this_event_changes(
    make_web: WebFactory,
) -> None:
    cal, _fid, _other, mid = await weekly(make_web)
    page = await cal.page(f"/calendar/event/{mid}/edit?occ={SECOND}")
    (note,) = by_class(page, "cal-scope-note")
    text = note.text_content()
    assert "This event changes only this occurrence" in text
    assert "Calendar" in text and "Invitees" in text and "Time Zone" in text and "All Day" in text
    # a one-off has no scope choice and no note
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    single = save(
        cal.harness.factory, cal.account, timed("Once", STARTS, time(12), time(13), fid=fid)
    )
    page = await cal.page(f"/calendar/event/{single.mid}/edit")
    assert not by_class(page, "cal-scope-note")
