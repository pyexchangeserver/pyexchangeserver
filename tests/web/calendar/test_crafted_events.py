"""What an outside sender can do to a user's calendar pages with a crafted invitation: other
mailboxes' events are never loaded, a costly series cannot stall a page, an event at the edge of
the calendar cannot break it, a nonsense pattern cannot break the event panel."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from pyexchangeserver.content.recurrence import ExpandedOccurrence, Recurrence
from pyexchangeserver.meetings import RECURRENCE_KEY
from pyexchangeserver.store import Item, ItemProperty, session_scope
from pyexchangeserver.web.apps.calendar import expand as expand_module
from pyexchangeserver.web.apps.calendar import model
from pyexchangeserver.web.apps.calendar.expand import ExpansionCache, expand_window
from pyexchangeserver.web.apps.calendar.model import (
    EventRow,
    _dots,
    _items_in_window,
    calendars_of,
)
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import parse
from .crafted import LONG_SERIES, deliver_request
from .support import (
    LONDON,
    Account,
    add_user,
    by_class,
    calendar_web,
    default_fid,
    event_form,
    save,
    stored,
    texts,
    timed,
)

#: A plain weekly series on Mondays from 26 October 2026, mailed to the user.
WEEKLY_MONDAYS = [
    "DTSTART:20261026T090000Z",
    "DTEND:20261026T100000Z",
    "RRULE:FREQ=WEEKLY;BYDAY=MO",
]

WINDOW = (datetime(2026, 10, 25, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC))


async def test_the_window_query_reads_only_the_viewers_mailbox(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    bob = add_user(cal.harness.factory, "bob@example.invalid", "Bob")
    deliver_request(
        cal,
        "bob-only",
        ["DTSTART:20261026T090000Z", "DTEND:20261026T100000Z", "RRULE:FREQ=DAILY"],
        who=bob,
    )
    deliver_request(cal, "alice-only", ["DTSTART:20261026T090000Z", "DTEND:20261026T100000Z"])
    with session_scope(cal.harness.factory) as session:
        # fids are per mailbox: both default calendars carry the same one
        assert default_fid(session, cal.account) == default_fid(session, bob)
        fids = [c.fid for c in calendars_of(session, cal.account.mailbox_id, cal.account.user_id)]
        found = _items_in_window(session, cal.account.mailbox_id, fids, WINDOW)
        assert {item.mailbox_id for item in found} == {cal.account.mailbox_id}
        assert len(found) == 1


async def test_a_page_expands_only_the_viewers_own_events(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A series mailed to Bob costs Alice's page nothing: expansion never sees it."""
    cal = await calendar_web(make_web)
    bob = add_user(cal.harness.factory, "bob@example.invalid", "Bob")
    for n in range(3):
        deliver_request(cal, f"bob-{n}", LONG_SERIES, who=bob)
    seen: list[int] = []
    real = model.expand_window

    def spy(items, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        items = list(items)
        seen.extend(item.mailbox_id for item in items)
        return real(items, *args, **kwargs)

    monkeypatch.setattr(model, "expand_window", spy)
    for view in ("day", "week", "month"):
        assert (await cal.get(f"/calendar?view={view}&date=2026-10-26")).status == 200
    assert bob.mailbox_id not in seen


# --------------------------------------------------------------------------------------------
# K1b: what a costly series may cost a request
# --------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_expansions() -> None:
    """The process-wide expansion cache starts empty in every test of this file."""
    expand_module.EXPANSIONS.clear()


def _items(session, who: Account, window: tuple[datetime, datetime]):  # noqa: ANN001, ANN202
    fids = [c.fid for c in calendars_of(session, who.mailbox_id, who.user_id)]
    return _items_in_window(session, who.mailbox_id, fids, window)


async def test_a_day_view_expands_every_series_once(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day view needs the day and the month's dots: that is ONE expansion, of the month."""
    cal = await calendar_web(make_web)
    deliver_request(cal, "weekly", WEEKLY_MONDAYS)
    seen: list[int] = []
    real = expand_module.series_of

    def spy(item):  # noqa: ANN001, ANN202
        seen.append(item.id)
        return real(item)

    monkeypatch.setattr(expand_module, "series_of", spy)
    page = await cal.page("/calendar?view=day&date=2026-10-26")
    assert len(seen) == 1, seen
    assert "Crafted" in " ".join(texts(page, "cal-event-title"))  # Monday 26 Oct has it
    # the month's dots were derived from the same expansion
    assert len(by_class(page, "cal-mini-dot")) == 1  # Monday 26 October (the grid ends 31st)


async def test_a_second_load_of_the_same_window_expands_nothing(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cal = await calendar_web(make_web)
    deliver_request(cal, "weekly", WEEKLY_MONDAYS)
    first = await (await cal.get("/calendar?view=week&date=2026-10-26")).text()
    calls: list[int] = []
    real = expand_module.series_of
    monkeypatch.setattr(
        expand_module, "series_of", lambda item: calls.append(item.id) or real(item)
    )
    again = await (await cal.get("/calendar?view=week&date=2026-10-26")).text()
    assert calls == []
    assert again == first


async def test_an_edit_is_never_hidden_by_the_cache(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    made = save(
        cal.harness.factory,
        cal.account,
        timed(
            "Standup",
            date(2026, 10, 26),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    week = "/calendar?view=week&date=2026-10-26"
    before = texts(await cal.page(week), "cal-event-time")
    assert before and all("9:00" in t for t in before)
    cn = stored(cal.harness.factory, cal.account, made.mid)["change_number"]
    form = event_form(
        fid,
        title="Standup",
        start_date="2026-10-26",
        end_date="2026-10-26",
        start_time="14:00",
        end_time="15:00",
        repeat="weekly",
        change_number=cn,
    )
    assert (await cal.post(f"/calendar/event/{made.mid}", form)).status == 303
    after = texts(await cal.page(week), "cal-event-time")
    assert after and all("2:00" in t for t in after), after


def test_the_cheap_series_are_expanded_first_and_the_rest_are_left_out() -> None:
    """With time for one series, the one that costs nothing is the one expanded, whatever the order
    the database lists them in."""

    def item(item_id: int, mid: int, rule: Recurrence, start: str) -> Item:
        found = Item(id=item_id, mid=mid, subject=f"s{mid}")
        found.properties = [
            ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
            for key, value in (
                (RECURRENCE_KEY, rule.to_json()),
                ("eas:Calendar:StartTime", start),
                ("eas:Calendar:EndTime", start.replace("T09", "T10")),
            )
        ]
        return found

    hostile = item(1, 1, Recurrence(type=1, day_of_week=127, occurrences=10**9), "16000103T090000Z")
    plain = item(2, 2, Recurrence(type=1, day_of_week=2), "20260105T090000Z")
    window = (datetime(2026, 10, 26, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC))
    ticks = iter(range(100))
    cache = ExpansionCache()
    result = expand_window(
        [hostile, plain],
        window,
        (date(2026, 10, 26), date(2026, 11, 2)),
        budget=1.5,
        cache=cache,
        clock=lambda: float(next(ticks)),  # deadline 1.5: the first check passes, the second not
    )
    assert [p.item.mid for p in result.placed] == [2]
    assert [i.mid for i in result.skipped] == [1]
    # what was expanded is remembered: with no time at all it is still served, the other is not
    again = expand_window(
        [hostile, plain], window, (date(2026, 10, 26), date(2026, 11, 2)), budget=0, cache=cache
    )
    assert [p.item.mid for p in again.placed] == [2]
    assert [i.mid for i in again.skipped] == [1]


async def test_a_series_that_does_not_fit_the_budget_is_listed_not_drawn(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    save(
        cal.harness.factory,
        cal.account,
        timed("Lunch", date(2026, 10, 27), time(12), time(13), fid=fid),
    )
    deliver_request(cal, "hostile", LONG_SERIES)
    monkeypatch.setattr(expand_module, "EXPANSION_BUDGET", 0.0)
    response = await cal.get("/calendar?view=week&date=2026-10-26")
    assert response.status == 200
    page = parse(await response.text())
    assert texts(page, "cal-event-title") == ["Lunch"]  # the plain event is still drawn
    (notice,) = by_class(page, "cal-skipped")
    assert "Crafted" in notice.text_content() and "takes too long" in notice.text_content()
    (link,) = notice.xpath(".//a[@href]")
    assert link.get("href").startswith("/calendar/event/")
    # the listed event can still be opened (and so answered or deleted) from the notice
    panel = await cal.get(link.get("href"), htmx=True)
    assert panel.status == 200 and "Crafted" in await panel.text()


async def test_the_next_load_finishes_what_the_last_ran_out_of_time_for(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cal = await calendar_web(make_web)
    deliver_request(cal, "weekly", WEEKLY_MONDAYS)
    monkeypatch.setattr(expand_module, "EXPANSION_BUDGET", 0.0)
    page = parse(await (await cal.get("/calendar?view=week&date=2026-10-26")).text())
    assert by_class(page, "cal-skipped") and not by_class(page, "cal-event")
    monkeypatch.undo()
    page = parse(await (await cal.get("/calendar?view=week&date=2026-10-26")).text())
    assert not by_class(page, "cal-skipped") and by_class(page, "cal-event")


def test_the_cache_is_bounded() -> None:
    cache = ExpansionCache(max_entries=4, max_occurrences=100)
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    one = (ExpandedOccurrence(moment, moment, moment),)
    for n in range(10):
        cache.put(n, one)
    assert len(cache) == 4 and cache.get(0) is None and cache.get(9) == one
    cache.put("big", one * 60)  # more than a quarter of the room: not kept
    assert cache.get("big") is None and len(cache) == 4
    for n in range(10, 14):
        cache.put(n, one * 20)
    assert len(cache) <= 4 and sum(len(cache.get(n) or ()) for n in range(14)) <= 100


# --------------------------------------------------------------------------------------------
# K1c: a long event costs the mini-month nothing
# --------------------------------------------------------------------------------------------


def test_the_dots_of_an_event_that_lasts_for_ever_are_the_windows_days_only() -> None:
    row = EventRow(
        mid=1,
        fid=1,
        calendar_name="Calendar",
        colour="red",
        title="Forever",
        location="",
        start=datetime(1000, 1, 1, tzinfo=UTC),
        end=datetime(9000, 12, 31, tzinfo=UTC),
        all_day=True,
        instance="",
        repeats=False,
        edited=False,
        role="none",
        response=None,
        cancelled=False,
    )
    window = (date(2026, 9, 28), date(2026, 11, 9))
    dots = _dots([row], window, LONDON)
    assert dots == {date(2026, 9, 28) + timedelta(days=n) for n in range(42)}
