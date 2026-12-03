"""Two edge cases of the web's expansion of a window: a pattern nobody can read is
judged before the time limit, and an occurrence of a series from before year 1000 is named with a
four-digit year, so its address can be read back."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.meetings import RECURRENCE_KEY
from pyexchangeserver.store import Item, ItemProperty, SpecialFolder, create_item, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar import expand as expand_module
from pyexchangeserver.web.apps.calendar.expand import ExpansionCache, expand_window

from ..harness import WebFactory
from ..helpers import parse
from .support import by_class, calendar_web


@pytest.fixture(autouse=True)
def fresh_expansions() -> None:
    expand_module.EXPANSIONS.clear()


def _item(item_id: int, pairs: list[tuple[str, str]]) -> Item:
    found = Item(id=item_id, mid=item_id, subject=f"s{item_id}")
    found.properties = [
        ItemProperty(prop_key=key, prop_type=0x1F, value_text=value) for key, value in pairs
    ]
    return found


def test_a_pattern_nobody_can_read_is_placed_once_even_with_no_time_left() -> None:
    """The pattern is checked before the budget: an unreadable one reads as the one-off its own
    times make it, whatever time is left (it used to be listed as "takes too long")."""
    broken = _item(
        1,
        [
            (RECURRENCE_KEY, "{not json"),
            ("eas:Calendar:StartTime", "20261026T090000Z"),
            ("eas:Calendar:EndTime", "20261026T100000Z"),
        ],
    )
    window = (datetime(2026, 10, 26, tzinfo=UTC), datetime(2026, 10, 27, tzinfo=UTC))
    result = expand_window(
        [broken], window, (date(2026, 10, 26), date(2026, 10, 27)), budget=0, cache=ExpansionCache()
    )
    assert [(p.item.mid, p.original_start) for p in result.placed] == [(1, None)]
    assert result.skipped == []


def test_a_series_that_does_need_expanding_still_waits_for_time() -> None:
    plain = _item(
        2,
        [
            (RECURRENCE_KEY, Recurrence(type=WEEKLY, interval=1, day_of_week=2).to_json()),
            ("eas:Calendar:StartTime", "20261026T090000Z"),
            ("eas:Calendar:EndTime", "20261026T100000Z"),
        ],
    )
    window = (datetime(2026, 10, 26, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC))
    result = expand_window(
        [plain], window, (date(2026, 10, 26), date(2026, 11, 2)), budget=0, cache=ExpansionCache()
    )
    assert result.placed == [] and [i.mid for i in result.skipped] == [2]


async def test_an_occurrence_of_a_series_from_before_year_1000_opens_in_the_panel(
    make_web: WebFactory,
) -> None:
    """Mondays from 7 Jan 999; the 14 Jan 999 one is moved to 6 Jan 1000. Its address names the
    original start (year 999) and must read back."""
    cal = await calendar_web(make_web, zone="UTC")
    exceptions = {
        "09990114T090000Z": {"StartTime": "10000106T090000Z", "EndTime": "10000106T100000Z"}
    }
    pairs = {
        "eas:Calendar:StartTime": "09990107T090000Z",
        "eas:Calendar:EndTime": "09990107T100000Z",
        RECURRENCE_KEY: Recurrence(type=WEEKLY, interval=1, day_of_week=2).to_json(),
        "eas:Calendar:_exceptions": json.dumps(exceptions),
    }
    with session_scope(cal.harness.factory) as session:
        calendar = folder_by_role(session, cal.account.mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        item = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Old series",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in pairs.items()
            ],
        )
        mid = item.mid
    response = await cal.get("/calendar?view=week&date=1000-01-06")
    assert response.status == 200
    page = parse(await response.text())
    events = [e for e in by_class(page, "cal-event") if e.get("hx-get")]
    # the series' own Monday 6 Jan 1000, and the occurrence moved onto the same hour
    assert sorted(e.get("data-event") for e in events) == [
        f"{mid}:09990114T090000Z",
        f"{mid}:10000106T090000Z",
    ]
    for event in events:
        panel = await cal.get(event.get("hx-get"), htmx=True)
        assert panel.status == 200 and "Old series" in await panel.text(), event.get("data-event")
