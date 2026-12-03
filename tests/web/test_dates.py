"""``web/core/dates.py``: iCloud-style dates in the user's zone."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.web.core.dates import clock_time, list_date, long_date, short_date

LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")
TOKYO = ZoneInfo("Asia/Tokyo")

#: Tuesday 13 Oct 2026, 16:00 UTC: 17:00 in London (BST), 12:00 in New York (EDT).
NOW = datetime(2026, 10, 13, 16, 0, tzinfo=UTC)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    ("when", "clock", "expected"),
    [
        (utc(2026, 10, 13, 14, 33), "12", "3:33 PM"),  # 15:33 BST
        (utc(2026, 10, 13, 14, 33), "24", "15:33"),
        (utc(2026, 10, 13, 23, 5), "12", "12:05 AM"),  # midnight hour is 12 AM
        (utc(2026, 10, 13, 11, 0), "12", "12:00 PM"),  # noon is 12 PM
        (utc(2026, 10, 13, 8, 7), "24", "09:07"),
    ],
)
def test_clock_time(when: datetime, clock: str, expected: str) -> None:
    assert clock_time(when, LONDON, clock) == expected


def test_a_row_is_dated_by_how_long_ago_it_was_in_the_users_zone() -> None:
    assert list_date(utc(2026, 10, 13, 14, 33), LONDON, now=NOW) == "3:33 PM"
    assert list_date(utc(2026, 10, 13, 14, 33), LONDON, clock="24", now=NOW) == "15:33"
    assert list_date(utc(2026, 10, 12, 9, 0), LONDON, now=NOW) == "Yesterday"
    assert list_date(utc(2026, 10, 11, 9, 0), LONDON, now=NOW) == "Sunday"
    assert list_date(utc(2026, 10, 7, 9, 0), LONDON, now=NOW) == "Wednesday"  # six days back
    assert list_date(utc(2026, 10, 6, 9, 0), LONDON, now=NOW) == "06/10/2026"  # a week back
    assert list_date(utc(2025, 1, 2, 9, 0), LONDON, now=NOW) == "02/01/2025"


def test_the_same_instant_is_a_different_day_in_another_zone() -> None:
    when = utc(2026, 10, 13, 2, 0)  # 3:00 AM in London, 10:00 PM on the 12th in New York
    assert list_date(when, LONDON, now=NOW) == "3:00 AM"
    assert list_date(when, NEW_YORK, now=NOW) == "Yesterday"
    # In Tokyo NOW is 1:00 AM on the 14th, so the row (11:00 AM on the 13th) is yesterday.
    assert list_date(when, TOKYO, now=NOW) == "Yesterday"


def test_the_date_form_follows_the_zones_region() -> None:
    old = utc(2026, 3, 4, 12, 0)
    assert short_date(old, LONDON) == "04/03/2026"
    assert short_date(old, ZoneInfo("Europe/Berlin")) == "04/03/2026"
    assert short_date(old, NEW_YORK) == "03/04/2026"
    assert short_date(old, TOKYO) == "03/04/2026"
    assert list_date(old, NEW_YORK, now=NOW) == "03/04/2026"


def test_a_future_date_is_a_date_not_a_weekday() -> None:
    assert list_date(utc(2026, 10, 14, 9, 0), LONDON, now=NOW) == "14/10/2026"


def test_long_form() -> None:
    assert long_date(utc(2026, 10, 13, 14, 33), LONDON) == "Oct 13, 2026 at 3:33 PM"
    assert long_date(utc(2026, 10, 13, 14, 33), LONDON, clock="24") == "Oct 13, 2026 at 15:33"
    assert long_date(utc(2026, 1, 5, 20, 5), NEW_YORK) == "Jan 5, 2026 at 3:05 PM"


def test_a_naive_datetime_is_taken_as_utc() -> None:
    assert clock_time(datetime(2026, 10, 13, 14, 33), LONDON) == "3:33 PM"
    assert list_date(datetime(2026, 10, 13, 14, 33), LONDON, now=NOW) == "3:33 PM"


def test_daylight_saving_changes_move_the_clock_and_never_the_day() -> None:
    # London clocks went back on Sunday 25 Oct 2026 (01:00 UTC): 12:30 UTC is 12:30, 11:30 UTC
    # on the 24th is 12:30 BST. Both are "today" at noon.
    after = datetime(2026, 10, 25, 20, 0, tzinfo=UTC)
    assert clock_time(utc(2026, 10, 25, 12, 30), LONDON) == "12:30 PM"
    assert clock_time(utc(2026, 10, 24, 11, 30), LONDON) == "12:30 PM"
    assert list_date(utc(2026, 10, 24, 11, 30), LONDON, now=after) == "Yesterday"
    # Spring forward: 00:30 UTC on 29 Mar 2026 is 00:30 GMT, 01:30 UTC is 02:30 BST.
    spring = datetime(2026, 3, 29, 12, 0, tzinfo=UTC)
    assert clock_time(utc(2026, 3, 29, 0, 30), LONDON) == "12:30 AM"
    assert clock_time(utc(2026, 3, 29, 1, 30), LONDON) == "2:30 AM"
    # 23:30 UTC on the 28th is 23:30 GMT: still the 28th, so yesterday of the 29th.
    assert list_date(utc(2026, 3, 28, 23, 30), LONDON, now=spring) == "Yesterday"
    # New York at the spring change (8 Mar 2026): 06:59 UTC is 1:59 AM EST, 07:00 is 3:00 AM EDT.
    assert clock_time(utc(2026, 3, 8, 6, 59), NEW_YORK) == "1:59 AM"
    assert clock_time(utc(2026, 3, 8, 7, 0), NEW_YORK) == "3:00 AM"
