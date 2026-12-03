"""A "This event" delete names a real occurrence of the series, or it is refused.

The page only offers "Delete This Event Only" for a series and always posts the occurrence it is
showing. A crafted POST with ``scope=this`` and no occurrence, a made-up one, one that is not part
of the series, one already deleted, or on an event that does not repeat used to delete the whole
event when the key did not parse (or the event was not a series). It is now ``not-found`` ("This
event was deleted elsewhere."), as the Mac's refusal of the same request is, and nothing changes.
"""

from __future__ import annotations

import json
from datetime import date, time

import pytest

from pyexchangeserver.meetings import EXCEPTIONS_KEY
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from .support import CalendarWeb, calendar_web, default_fid, save, stored, texts, timed

SECOND = "20261027T090000Z"  # 9:00 GMT on Tuesday 27 October (the clocks went back on the 25th)
STARTS = date(2026, 10, 20)
GONE = "This event was deleted elsewhere."


async def series(make_web: WebFactory) -> tuple[CalendarWeb, int]:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    made = save(
        cal.harness.factory,
        cal.account,
        timed("Standup", STARTS, time(9), time(10), fid=fid, repeat=RepeatInput(kind="weekly")),
    )
    return cal, made.mid


async def delete_this(cal: CalendarWeb, mid: int, occ: str):  # noqa: ANN201
    change = stored(cal.harness.factory, cal.account, mid)["change_number"]
    return await cal.post(
        f"/calendar/event/{mid}/delete",
        {
            "change_number": change,
            "scope": "this",
            "occ": occ,
            "view": "week",
            "date": "2026-10-26",
        },
    )


def exceptions_of(cal: CalendarWeb, mid: int) -> dict[str, object]:
    raw = stored(cal.harness.factory, cal.account, mid).get(EXCEPTIONS_KEY)
    return json.loads(raw) if raw else {}


@pytest.mark.parametrize(
    "occ",
    [
        "",  # no occurrence named: used to delete the whole series
        "not-a-time",  # does not parse
        "20261021T090000Z",  # parses, a Wednesday: the series is on Tuesdays
        "20261027T093000Z",  # parses, the right day, the wrong time
    ],
)
async def test_a_this_event_delete_that_names_no_occurrence_deletes_nothing(
    make_web: WebFactory, occ: str
) -> None:
    cal, mid = await series(make_web)
    before = stored(cal.harness.factory, cal.account, mid)
    response = await delete_this(cal, mid, occ)
    assert response.status == 404
    assert GONE in await response.text()
    assert stored(cal.harness.factory, cal.account, mid) == before  # not even a change number
    assert (await cal.get(f"/calendar/event/{mid}")).status == 200  # the series is still there
    assert (await cal.get(f"/calendar/event/{mid}?occ={SECOND}")).status == 200


async def test_deleting_an_occurrence_twice_deletes_it_once(make_web: WebFactory) -> None:
    cal, mid = await series(make_web)
    assert (await delete_this(cal, mid, SECOND)).status == 303
    after_first = stored(cal.harness.factory, cal.account, mid)
    response = await delete_this(cal, mid, SECOND)  # a stale page posts it again
    assert response.status == 404 and GONE in await response.text()
    assert stored(cal.harness.factory, cal.account, mid) == after_first
    assert exceptions_of(cal, mid) == {SECOND: {"Deleted": True}}
    assert (await cal.get(f"/calendar/event/{mid}")).status == 200


async def test_a_this_event_delete_on_an_event_that_does_not_repeat_deletes_nothing(
    make_web: WebFactory,
) -> None:
    cal = await calendar_web(make_web)
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
    made = save(
        cal.harness.factory, cal.account, timed("Dentist", STARTS, time(9), time(10), fid=fid)
    )
    for occ in ("", SECOND):
        response = await delete_this(cal, made.mid, occ)
        assert response.status == 404 and GONE in await response.text(), occ
        assert (await cal.get(f"/calendar/event/{made.mid}")).status == 200


async def test_a_this_event_delete_of_a_real_occurrence_still_deletes_just_that_one(
    make_web: WebFactory,
) -> None:
    cal, mid = await series(make_web)
    response = await delete_this(cal, mid, SECOND)
    assert response.status == 303
    assert exceptions_of(cal, mid) == {SECOND: {"Deleted": True}}
    assert (await cal.get(f"/calendar/event/{mid}?occ={SECOND}")).status == 404
    assert (await cal.get(f"/calendar/event/{mid}?occ=20261103T090000Z")).status == 200
    assert (await cal.get(f"/calendar/event/{mid}")).status == 200


async def test_a_series_opened_without_an_occurrence_offers_only_all_events(
    make_web: WebFactory,
) -> None:
    """The "Not shown in this view" notice opens a series with no occurrence: its delete dialog
    must not offer "This Event Only" (which would be refused), and "Delete All Events" works."""
    cal, mid = await series(make_web)
    page = await cal.page(f"/calendar/event/{mid}/delete")
    assert texts(page, "dialog-button")[:2] == ["Delete All Events", "Cancel"]
    change = stored(cal.harness.factory, cal.account, mid)["change_number"]
    done = await cal.post(
        f"/calendar/event/{mid}/delete", {"change_number": change, "scope": "all", "occ": ""}
    )
    assert done.status == 303
    assert (await cal.get(f"/calendar/event/{mid}")).status == 404


async def test_a_series_opened_with_an_occurrence_offers_both_deletes(
    make_web: WebFactory,
) -> None:
    cal, mid = await series(make_web)
    page = await cal.page(f"/calendar/event/{mid}/delete?occ={SECOND}")
    assert texts(page, "dialog-button")[:3] == [
        "Delete This Event Only",
        "Delete All Events",
        "Cancel",
    ]
