"""The Calendar page: Day, Week and Month, the sidebar, navigation, search, live refresh."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import (
    assert_clean_markup,
    assert_cross_mailbox_404,
    assert_live_panes_ask_with_since,
    parse,
)
from .support import (
    CalendarWeb,
    add_user,
    all_day,
    by_class,
    calendar_web,
    default_fid,
    invite,
    save,
    texts,
    timed,
)

#: The page's clock: Tuesday 20 October 2026, 12:25 in London (BST).
NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)


async def seeded(make_web: WebFactory, *, clock: str = "12", week_start: int = 0) -> CalendarWeb:
    web = await calendar_web(make_web, clock=clock, week_start=week_start)
    with session_scope(web.harness.factory) as session:
        fid = default_fid(session, web.account)
    factory, account = web.harness.factory, web.account
    save(factory, account, timed("Standup", date(2026, 10, 20), time(9), time(10), fid=fid))
    save(factory, account, timed("Design", date(2026, 10, 20), time(9, 30), time(11), fid=fid))
    save(factory, account, timed("Review", date(2026, 10, 20), time(10, 30), time(11, 30), fid=fid))
    save(factory, account, all_day("Holiday", date(2026, 10, 22), date(2026, 10, 23), fid=fid))
    save(
        factory,
        account,
        timed("Dinner", date(2026, 10, 24), time(19), time(21), fid=fid, location="Pasta Place"),
    )
    return web


async def test_the_page_opens_on_this_week_in_the_users_zone(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    response = await web.get("/calendar")
    assert response.status == 200
    page = parse(await response.text())
    assert_clean_markup(await (await web.get("/calendar")).text())
    assert texts(page, "cal-title") == ["October 2026"]
    heads = texts(page, "cal-day-head")
    assert heads == ["18 Sun", "19 Mon", "20 Tue", "21 Wed", "22 Thu", "23 Fri", "24 Sat"]
    today = by_class(page, "is-today")
    assert [
        " ".join(e.text_content().split()) for e in today if "cal-day-head" in e.get("class", "")
    ] == ["20 Tue"]
    assert [e.get("aria-current") for e in by_class(page, "segment")] == [None, "true", None]
    assert texts(page, "segment") == ["Day", "Week", "Month"]


async def test_week_start_decides_the_first_column(make_web: WebFactory) -> None:
    web = await seeded(make_web, week_start=1)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    assert texts(page, "cal-day-head")[0] == "19 Mon"
    assert texts(page, "cal-day-head")[-1] == "25 Sun"


async def test_hours_follow_the_12_or_24_hour_setting(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    labels = texts(await web.page("/calendar"), "cal-hour-label")
    assert labels[:3] == ["", "1 AM", "2 AM"] and labels[12] == "Noon" and labels[23] == "11 PM"
    web24 = await seeded(make_web, clock="24")
    labels = texts(await web24.page("/calendar"), "cal-hour-label")
    assert labels[1] == "01:00" and labels[13] == "13:00"


async def test_events_are_placed_by_class_with_overlaps_side_by_side(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    tuesday = page.xpath("//div[contains(@class,'cal-col')][@data-date='2026-10-20']")[0]
    placed = {
        " ".join(
            e.xpath(".//span[contains(@class,'cal-event-title')]")[0].text_content().split()
        ): e.get("class")
        for e in tuesday.xpath(".//a[contains(@class,'cal-event')]")
    }
    # Standup 09:00-10:00 (row 37, 4 rows); Design 09:30-11:00 overlaps it and Review 10:30-11:30
    assert (
        "r-37" in placed["Standup"] and "s-4" in placed["Standup"] and "c-1-2" in placed["Standup"]
    )
    assert "c-2-2" in placed["Design"] and "r-39" in placed["Design"] and "s-6" in placed["Design"]
    assert "c-1-2" in placed["Review"] and "cal-red" in placed["Review"]


async def test_the_all_day_row_holds_all_day_events_on_their_days(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    cells = page.xpath("//div[contains(@class,'cal-allday-cell')]")
    filled = {c.get("data-date"): " ".join(c.text_content().split()) for c in cells}
    # the form's last day is inclusive: 22 and 23 October
    assert filled["2026-10-22"] == "Holiday" and filled["2026-10-23"] == "Holiday"
    assert sum(1 for text in filled.values() if text) == 2


async def test_the_current_time_is_a_red_line_in_todays_column_only(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    assert texts(page, "cal-now-label") == ["12:25 PM"]
    (line,) = by_class(page, "cal-now")
    # 12:25 is row 50 (12 * 4 + 1 = 49 is 12:00, 12:15 is 50), 10 minutes into it
    assert {"r-50", "s-1", "now-off-10"} <= set(line.get("class", "").split())
    (label,) = by_class(page, "cal-now-label")
    assert {"r-50", "s-1", "now-off-10"} <= set(label.get("class", "").split())
    assert label.xpath("ancestor::div[@class='cal-hours']")
    (column,) = page.xpath("//div[contains(@class,'cal-col')][contains(@class,'is-today')]")
    assert column.get("data-date") == "2026-10-20"
    other = await web.page("/calendar?view=week&date=2026-11-10")
    assert by_class(other, "cal-now") == []


async def test_month_view_lists_events_with_dots_and_counts_the_rest(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    fid = default_fid_of(web)
    for n in range(5):
        save(
            web.harness.factory,
            web.account,
            timed(f"Extra {n}", date(2026, 10, 27), time(8 + n), time(9 + n), fid=fid),
        )
    page = await web.page("/calendar?view=month&date=2026-10-20")
    cells = page.xpath("//div[contains(@class,'cal-cell')]")
    assert len(cells) == 35  # 27 September .. 31 October: five weeks
    other = [c for c in cells if "is-other-month" in c.get("class", "")]
    assert [c.get("data-date") for c in other][:2] == ["2026-09-27", "2026-09-28"]
    by_date = {c.get("data-date"): c for c in cells}
    tuesday = " ".join(by_date["2026-10-20"].text_content().split())
    assert "Standup" in tuesday and "9:00 AM" in tuesday and "Holiday" not in tuesday
    assert "is-today" in by_date["2026-10-20"].get("class", "")
    assert "Holiday" in by_date["2026-10-22"].text_content()
    busy = " ".join(by_date["2026-10-27"].text_content().split())
    assert "Extra 3" in busy and "Extra 4" not in busy and "1 more" in busy
    assert texts(page, "cal-month-dayname") == ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    assert [e.get("class") for e in by_class(page, "is-sunday")] == ["cal-month-dayname is-sunday"]
    assert_clean_markup(await (await web.get("/calendar?view=month&date=2026-10-20")).text())


async def test_a_month_cell_puts_all_day_chips_in_their_own_rows_above_the_timed_lines(
    make_web: WebFactory,
) -> None:
    web = await seeded(make_web)
    fid = default_fid_of(web)
    save(
        web.harness.factory,
        web.account,
        all_day("Conference", date(2026, 10, 27), date(2026, 10, 29), fid=fid),
    )
    save(
        web.harness.factory,
        web.account,
        timed("Lunch with Sam", date(2026, 10, 28), time(12), time(13), fid=fid),
    )
    page = await web.page("/calendar?view=month&date=2026-10-20")
    (cell,) = page.xpath("//div[contains(@class,'cal-cell')][@data-date='2026-10-28']")
    (chips,) = cell.xpath(".//ul[contains(@class,'cal-cell-allday')]")
    (lines,) = cell.xpath(".//ul[contains(@class,'cal-cell-events')]")
    assert "Conference" in chips.text_content() and "Lunch" not in chips.text_content()
    assert "Lunch with Sam" in lines.text_content() and "Conference" not in lines.text_content()
    # the all-day rows come first in the cell, each timed event is ONE line: dot, title, time
    kids = [k.get("class", "").split()[0] for k in cell.xpath("./*")]
    assert kids.index("cal-cell-allday") < kids.index("cal-cell-events")
    (line,) = lines.xpath(".//a[contains(@class,'cal-line')]")
    assert [c.get("class") for c in line.xpath("./span")] == [
        "cal-line-dot",
        "cal-line-title",
        "cal-line-time",
    ]


async def test_month_overflow_counts_chips_and_lines_together(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    fid = default_fid_of(web)
    for n in range(2):
        save(
            web.harness.factory,
            web.account,
            all_day(f"Away {n}", date(2026, 10, 27), date(2026, 10, 27), fid=fid),
        )
    for n in range(4):
        save(
            web.harness.factory,
            web.account,
            timed(f"Slot {n}", date(2026, 10, 27), time(8 + n), time(9 + n), fid=fid),
        )
    page = await web.page("/calendar?view=month&date=2026-10-20")
    (cell,) = page.xpath("//div[contains(@class,'cal-cell')][@data-date='2026-10-27']")
    text = " ".join(cell.text_content().split())
    assert "Away 0" in text and "Away 1" in text and "Slot 1" in text
    assert "Slot 2" not in text and "2 more" in text


async def test_the_hour_label_under_the_red_now_label_is_hidden(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = await seeded(make_web)
    # 22:50 London (BST, 21:50Z): the now label sits on "11 PM"
    monkeypatch.setattr(
        calendar_routes, "utc_now", lambda: datetime(2026, 10, 20, 21, 50, tzinfo=UTC)
    )
    page = await web.page("/calendar?view=week&date=2026-10-20")
    covered = page.xpath("//div[contains(@class,'cal-hour')][contains(@class,'is-covered')]")
    assert [" ".join(c.text_content().split()) for c in covered] == ["11 PM"]
    # 12:25: the nearest hour is 12 but 35 minutes is too far to touch it; nothing is hidden
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    assert page.xpath("//div[contains(@class,'is-covered')]") == []
    # today is not on the page: nothing is hidden
    monkeypatch.setattr(
        calendar_routes, "utc_now", lambda: datetime(2026, 10, 20, 21, 50, tzinfo=UTC)
    )
    other = await web.page("/calendar?view=week&date=2026-11-10")
    assert other.xpath("//div[contains(@class,'is-covered')]") == []


def default_fid_of(web: CalendarWeb) -> int:
    with session_scope(web.harness.factory) as session:
        return default_fid(session, web.account)


async def test_day_view_has_the_big_date_the_mini_month_and_no_event_selected(
    make_web: WebFactory,
) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=day&date=2026-10-20")
    assert texts(page, "cal-big-num") == ["20"] and texts(page, "cal-big-name") == ["Tuesday"]
    assert texts(page, "cal-no-event") == ["No Event Selected"]
    assert texts(page, "cal-mini-title") == ["October 2026"]
    assert len(by_class(page, "cal-mini-day")) == 35
    dotted = [
        e.xpath("string(.//span[contains(@class,'cal-mini-num')])")
        for e in by_class(page, "cal-mini-day")
        if e.xpath(".//span[contains(@class,'cal-mini-dot')]")
    ]
    assert dotted == ["20", "22", "23", "24"]  # the holiday covers 22 and 23
    assert len(by_class(page, "cal-col")) == 1
    assert_clean_markup(await (await web.get("/calendar?view=day&date=2026-10-20")).text())


async def test_navigation_links_move_by_the_view_and_today_goes_home(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    for view, previous, following in [
        ("day", "2026-10-19", "2026-10-21"),
        ("week", "2026-10-13", "2026-10-27"),
        ("month", "2026-09-20", "2026-11-20"),
    ]:
        page = await web.page(f"/calendar?view={view}&date=2026-10-20")
        hrefs = {
            " ".join(a.text_content().split()) or a.get("aria-label"): a.get("href")
            for a in by_class(page, "cal-nav")[0].xpath(".//a")
        }
        assert hrefs["Previous"] == f"/calendar?view={view}&date={previous}"
        assert hrefs["Next"] == f"/calendar?view={view}&date={following}"
        assert hrefs["Today"] == f"/calendar?view={view}&date=2026-10-20"
    # month arithmetic clamps the day: 31 March, previous month
    page = await web.page("/calendar?view=month&date=2026-03-31")
    prev = by_class(page, "cal-nav")[0].xpath(".//a")[0].get("href")
    assert prev == "/calendar?view=month&date=2026-02-28"


async def test_a_bad_view_or_date_falls_back_to_this_week(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=year&date=not-a-date")
    assert texts(page, "cal-title") == ["October 2026"] and len(by_class(page, "cal-day-head")) == 7


async def test_sidebar_lists_calendars_with_colour_and_the_invitation_count(
    make_web: WebFactory,
) -> None:
    web = await seeded(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    made = save(
        web.harness.factory,
        bob,
        timed("Sync", date(2026, 10, 21), time(15), time(16), fid=_fid(web, bob)),
    )
    invite(web.harness.factory, bob, made.mid, web.account)
    page = await web.page("/calendar")
    assert texts(page, "cal-row-name") == ["Calendar"]
    (check,) = by_class(page, "cal-check")
    assert page.xpath('//aside[@id="cal-sidebar"]//form[@role="search"]')
    assert page.xpath('//a[@href="#cal-sidebar"]') and page.xpath('//a[@href="#cal-pane"]')
    assert page.xpath('//aside[@id="cal-sidebar"]//a[@href="/calendar/settings"]')
    assert len(by_class(page, "in-week")) == 7
    assert texts(page, "cal-add") == ["New event"]
    assert "cal-red" in check.get("class", "") and "is-on" in check.get("class", "")
    assert texts(page, "cal-badge") == ["1"]
    assert texts(page, "cal-invitation-title") == ["Sync"]
    assert "From Bob" in texts(page, "cal-invitation")[0]
    # the invitation's calendar copy is on the calendar too (tentative)
    week = await web.page("/calendar?view=week&date=2026-10-21")
    assert "Sync" in " ".join(texts(week, "cal-event-title"))


def _fid(web: CalendarWeb, who) -> int:  # noqa: ANN001
    with session_scope(web.harness.factory) as session:
        return default_fid(session, who)


async def test_search_lists_matching_titles_and_locations(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20&q=pasta")
    assert texts(page, "cal-results-head")[0].startswith("Results for “pasta”")
    assert [t.split(" Pasta")[0] for t in texts(page, "cal-result")][0].startswith("Dinner")
    none = await web.page("/calendar?q=zzz")
    assert texts(none, "cal-no-results") == ["No events found."]
    both = await web.page("/calendar?q=s")
    assert len(by_class(both, "cal-result")) >= 3


async def test_an_event_opens_in_the_panel_from_a_link_and_from_htmx(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    (link,) = [a for a in by_class(page, "cal-event") if "Dinner" in a.text_content()]
    assert link.get("hx-target") == "#event-panel" and link.get("data-edit-url", "").endswith(
        "/edit"
    )
    href = link.get("href")
    opened = await web.page(href or "")
    assert texts(opened, "cal-panel-title") == ["Dinner"]
    assert "Pasta Place" in texts(opened, "cal-facts")[0]
    assert "Sat, Oct 24, 2026 · 7:00 PM – 9:00 PM" in texts(opened, "cal-facts")[0]
    assert "is-selected" in [
        a for a in by_class(opened, "cal-event") if "Dinner" in a.text_content()
    ][0].get("class", "")
    # the panel on its own, as htmx asks for it
    response = await web.get(
        link.get("hx-get") or "",
        htmx=True,
        **{"HX-Current-URL": "http://x/calendar?view=week&date=2026-10-20"},
    )
    fragment = await response.text()
    assert (
        response.status == 200
        and fragment.startswith('<div id="event-panel"')
        and "<html" not in fragment
    )
    assert_clean_markup(fragment)


async def test_the_plain_event_address_shows_the_day_the_event_is_on(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar")
    (link,) = [a for a in by_class(page, "cal-event") if "Dinner" in a.text_content()]
    mid = (link.get("hx-get") or "").rsplit("/", 1)[1]
    far = await web.page(f"/calendar/event/{mid}")
    assert texts(far, "cal-panel-title") == ["Dinner"]
    assert texts(far, "cal-title") == ["October 2026"]
    assert len(by_class(far, "cal-day-head")) == 7


async def test_a_page_request_by_htmx_is_a_fragment(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    response = await web.get("/calendar?view=month&date=2026-10-20", htmx=True)
    text = await response.text()
    assert response.status == 200 and "<html" not in text and 'id="cal-pane"' in text
    assert "Month - " not in text


async def test_the_pane_refreshes_only_when_the_calendar_changed(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    pane = by_class(page, "live-pane")[0]
    assert_live_panes_ask_with_since(page)
    watermark = pane.get("data-watermark")
    assert (await web.get(f"/calendar?view=week&date=2026-10-20&since={watermark}")).status == 204
    save(
        web.harness.factory,
        web.account,
        timed("New", date(2026, 10, 21), time(8), time(9), fid=default_fid_of(web)),
    )
    changed = await web.get(f"/calendar?view=week&date=2026-10-20&since={watermark}")
    assert changed.status == 200 and "New" in await changed.text()


async def test_the_page_loads_its_own_stylesheet_and_script_only(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    text = await (await web.get("/calendar")).text()
    assert "css/calendar.css" in text and "js/calendar.js" in text and "css/grid.css" in text
    assert "css/mail.css" not in text and "js/mail.js" not in text


async def test_an_event_of_another_mailbox_is_a_plain_404(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid")
    # mids count per mailbox: give Bob enough events that his last one is a mid Alice has not got
    for n in range(10):
        made = save(
            web.harness.factory,
            bob,
            timed(f"Secret {n}", date(2026, 10, 20), time(9), time(10), fid=_fid(web, bob)),
        )
    for suffix in ("", "/edit", "/delete"):
        await assert_cross_mailbox_404(
            web.client,
            f"/calendar/event/{made.mid}{suffix}",
            f"/calendar/event/999999{suffix}",
        )
    other = await web.get(f"/calendar?event={made.mid}")
    assert "Secret" not in await other.text()


async def test_a_visitor_without_a_session_is_sent_to_sign_in(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.get("/calendar", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")


async def test_a_series_repeats_in_the_week(make_web: WebFactory) -> None:
    web = await seeded(make_web)
    save(
        web.harness.factory,
        web.account,
        timed(
            "Gym",
            date(2026, 10, 19),
            time(7),
            time(8),
            fid=default_fid_of(web),
            repeat=RepeatInput(kind="daily"),
        ),
    )
    page = await web.page("/calendar?view=week&date=2026-10-20")
    assert len([a for a in by_class(page, "cal-event") if "Gym" in a.text_content()]) == 6


async def test_every_calendar_page_and_panel_is_free_of_style_attributes_and_inline_script(
    make_web: WebFactory,
) -> None:
    web = await seeded(make_web)
    fid = default_fid_of(web)
    series = save(
        web.harness.factory,
        web.account,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    paths = [
        "/calendar",
        "/calendar?view=day&date=2026-10-20",
        "/calendar?view=week&date=2026-10-20",
        "/calendar?view=month&date=2026-10-20",
        "/calendar?view=week&date=2026-10-20&q=dinner",
        "/calendar?view=week&date=2026-10-20&new_calendar=1",
        f"/calendar?view=week&date=2026-10-20&edit_calendar={fid}",
        "/calendar/event/new?date=2026-10-27",
        f"/calendar/event/{series.mid}?occ=20261026T090000Z",
        f"/calendar/event/{series.mid}/edit?occ=20261026T090000Z",
        f"/calendar/event/{series.mid}/delete?occ=20261026T090000Z",
        f"/calendar/calendars/{fid}/delete",
        "/calendar/settings",
        "/calendar/settings?section=formats",
        "/calendar/settings?section=events",
    ]
    for path in paths:
        response = await web.get(path)
        assert response.status == 200, path
        assert_clean_markup(await response.text())


def test_a_month_line_is_a_row_not_the_stacked_event_block() -> None:
    """``.cal-line`` is also a ``.cal-event`` (a column of title and time); its own rule must say
    row, left-aligned, so the month shows one line per event with the time small at the right."""
    from pyexchangeserver.web.core.static import STATIC_ROOT

    css = (STATIC_ROOT / "css" / "calendar.css").read_text("utf-8")
    rule = next(line for line in css.splitlines() if line.startswith(".cal-line {"))
    assert "flex-direction: row" in rule and "text-align: left" in rule
    assert ".cal-line-time { flex: none; margin-left: auto;" in css


def test_the_invitations_popover_floats_over_the_grid_instead_of_inside_the_sidebar() -> None:
    """The sidebar scrolls (``overflow: auto``), which clips an absolutely positioned popover (the
    Decline button was cut off). The popover is fixed to the viewport, under the inbox button, and
    scrolls itself when it is taller than the window."""
    from pyexchangeserver.web.core.static import STATIC_ROOT

    css = (STATIC_ROOT / "css" / "calendar.css").read_text("utf-8")
    start = css.index(".cal-invitations {")
    rule = css[start : css.index("}", start)]
    assert "position: fixed" in rule and "overflow: auto" in rule
    assert "width: min(340px" in rule and "max-height: calc(100vh" in rule
    assert ".cal-invitation-list { max-height" not in css  # one scroller: the popover
