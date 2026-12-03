"""An event at the edge of the calendar, and a pattern that names a month there is not: anyone
can mail an instant no zone can move, and the Invitations list and the auto-placed copy are on
every page."""

from __future__ import annotations

from datetime import date, time

import pytest

from pyexchangeserver.store import session_scope, update_item
from pyexchangeserver.web.apps.calendar.model import event_item, invitations_of
from pyexchangeserver.web.apps.calendar.writes import END_KEY, START_KEY, apply_changes

from ..harness import WebFactory
from ..helpers import parse
from .crafted import copy_mid, deliver_request, drop_request_mails
from .support import by_class, calendar_web, default_fid, event_form, save, stored, timed

# --------------------------------------------------------------------------------------------
# An event at the edge of the calendar
# --------------------------------------------------------------------------------------------

EDGES = {
    "year-1": ["DTSTART:00010101T000000Z", "DTEND:00010101T010000Z"],
    "all-time": ["DTSTART:00010101T000000Z", "DTEND:99991231T230000Z"],
    "timed-to-9999": ["DTSTART:20261026T090000Z", "DTEND:99991231T230000Z"],
    "all-day-to-9999": ["DTSTART;VALUE=DATE:20261026", "DTEND;VALUE=DATE:99991231"],
    "all-day-all-time": ["DTSTART;VALUE=DATE:00010101", "DTEND;VALUE=DATE:99991231"],
    "all-day-series-from-year-1": [
        "DTSTART;VALUE=DATE:00010101",
        "DTEND;VALUE=DATE:00010102",
        "RRULE:FREQ=YEARLY",
    ],
    "series-from-year-1": [
        "DTSTART:00010101T090000Z",
        "DTEND:00010101T100000Z",
        "RRULE:FREQ=WEEKLY;BYDAY=MO",
    ],
    "series-ending-in-9999": [
        "DTSTART:99991201T230000Z",
        "DTEND:99991231T233000Z",
        "RRULE:FREQ=DAILY",
    ],
}


@pytest.mark.parametrize("zone", ["America/New_York", "Pacific/Kiritimati"])
@pytest.mark.parametrize("name", list(EDGES))
async def test_an_invitation_at_the_edge_of_the_calendar_leaves_every_page_working(
    make_web: WebFactory, name: str, zone: str
) -> None:
    """Anyone can mail an instant no zone can move (year 1, or 9999): with the request still in
    the Inbox (the Invitations list is on every page) and as the auto-placed tentative copy."""
    cal = await calendar_web(make_web, zone=zone)
    deliver_request(cal, "edge", EDGES[name])
    for view in ("day", "week", "month"):
        response = await cal.get(f"/calendar?view={view}&date=2026-10-26")
        assert response.status == 200, (view, response.status)
    drop_request_mails(cal)  # only the calendar copy is left
    for view in ("day", "week", "month"):
        assert (await cal.get(f"/calendar?view={view}&date=2026-10-26")).status == 200
    assert (await cal.get("/calendar?view=week&date=2026-10-26&q=Crafted")).status == 200


@pytest.mark.parametrize("name", ["all-time", "year-1", "series-from-year-1", "timed-to-9999"])
async def test_a_copy_past_the_calendars_years_can_be_opened_and_deleted(
    make_web: WebFactory, name: str
) -> None:
    cal = await calendar_web(make_web, zone="America/New_York")
    deliver_request(cal, "edge", EDGES[name])
    drop_request_mails(cal)
    mid = copy_mid(cal, "edge")
    panel = await cal.get(f"/calendar/event/{mid}", htmx=True)
    assert panel.status == 200
    hrefs = [a.get("href") for a in parse(await panel.text()).xpath("//a[@href]")]
    assert f"/calendar/event/{mid}/delete" in hrefs and f"/calendar/event/{mid}/edit" not in hrefs
    editor = await cal.get(f"/calendar/event/{mid}/edit", htmx=True)
    assert editor.status == 200 and "event-form" not in await editor.text()
    ask = await cal.get(f"/calendar/event/{mid}/delete", htmx=True)
    assert ask.status == 200
    cn = stored(cal.harness.factory, cal.account, mid)["change_number"]
    gone = await cal.post(
        f"/calendar/event/{mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
    )
    assert gone.status == 200
    assert (await cal.get(f"/calendar/event/{mid}", htmx=True)).status == 404


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("00010101T000000Z", "99991231T230000Z"),
        ("00010101T000000Z", "00010101T010000Z"),
        ("99991231T000000Z", "99991231T010000Z"),
    ],
    ids=["all-time", "year-1", "year-9999"],
)
async def test_your_own_event_past_the_calendars_years_says_so_and_can_only_be_deleted(
    make_web: WebFactory, start: str, end: str
) -> None:
    cal = await calendar_web(make_web, zone="Pacific/Kiritimati")
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    made = save(
        cal.harness.factory,
        cal.account,
        timed("Mine", date(2026, 10, 26), time(9), time(10), fid=fid),
    )
    with session_scope(cal.harness.factory) as session:
        item = event_item(session, cal.account.mailbox_id, made.mid)
        assert item is not None
        apply_changes(item, {START_KEY: start, END_KEY: end})
        update_item(session, item)
    for view in ("day", "week", "month"):
        assert (await cal.get(f"/calendar?view={view}&date=2026-10-26")).status == 200
    panel = await cal.get(f"/calendar/event/{made.mid}", htmx=True)
    markup = parse(await panel.text())
    assert panel.status == 200 and "beyond the years" in markup.text_content()
    hrefs = [a.get("href") for a in markup.xpath("//a[@href]")]
    assert f"/calendar/event/{made.mid}/delete" in hrefs
    assert f"/calendar/event/{made.mid}/edit" not in hrefs
    # a drag of it, and a save posted by hand, change nothing
    cn = stored(cal.harness.factory, cal.account, made.mid)["change_number"]
    moved = await cal.post(
        f"/calendar/event/{made.mid}/move",
        {"start_date": "2026-10-27", "start_time": "09:00", "change_number": cn},
        Accept="application/json",
    )
    assert moved.status == 422
    posted = await cal.post(
        f"/calendar/event/{made.mid}", event_form(fid, title="Hacked", change_number=cn)
    )
    assert posted.status in (409, 422) or "Hacked" not in stored(
        cal.harness.factory, cal.account, made.mid
    ).get("subject", "")
    after = stored(cal.harness.factory, cal.account, made.mid)
    assert (after[START_KEY], after[END_KEY], after["subject"]) == (start, end, "Mine")
    assert (
        await cal.post(
            f"/calendar/event/{made.mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
        )
    ).status == 200
    assert (await cal.get(f"/calendar/event/{made.mid}", htmx=True)).status == 404


async def test_an_invitation_the_zone_cannot_place_says_nothing_about_when(
    make_web: WebFactory,
) -> None:
    cal = await calendar_web(make_web, zone="America/New_York")
    deliver_request(cal, "edge", EDGES["year-1"])
    with session_scope(cal.harness.factory) as session:
        (invitation,) = invitations_of(session, cal.account.mailbox_id)
    assert invitation.start is None and invitation.end is None
    page = await cal.page("/calendar")
    (item,) = by_class(page, "cal-invitation")
    assert "Crafted" in item.text_content() and "0001" not in item.text_content()


async def test_a_pattern_naming_month_13_leaves_the_event_panel_working(
    make_web: WebFactory,
) -> None:
    cal = await calendar_web(make_web)
    for n, rule in enumerate(
        ["FREQ=YEARLY;BYMONTH=13;BYMONTHDAY=26", "FREQ=YEARLY;BYDAY=4MO;BYMONTH=14"]
    ):
        deliver_request(
            cal,
            f"crafted-{n}",
            ["DTSTART:20261026T090000Z", "DTEND:20261026T100000Z", f"RRULE:{rule}"],
        )
        mid = copy_mid(cal, f"crafted-{n}")
        response = await cal.get(f"/calendar/event/{mid}")
        assert response.status == 200
        assert "Repeats" in await response.text()
