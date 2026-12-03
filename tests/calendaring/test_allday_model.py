"""The all-day arithmetic (``content/allday.py``): dates <-> instants in a zone.

The oracle for every instant here is ``zoneinfo``, never the server's own code: London 22 October
2026 starts at 23:00Z the day before (BST), 26 October at 00:00Z (GMT); New York on the same dates
is 04:00Z (EDT); Auckland is twelve or more hours EAST, where only the zone tells the day.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.allday import (
    covering_span,
    day_of_instant,
    floating_span,
    is_floating,
    span_of_instants,
    to_instant,
    to_instants,
)
from pyexchangeserver.content.calzone import CalendarZone, zone_for_iana


def _zone(key: str, year: int = 2026) -> CalendarZone:
    zone = zone_for_iana(key, year)
    assert zone is not None
    return zone


LONDON = _zone("Europe/London")
NEW_YORK = _zone("America/New_York")
AUCKLAND = _zone("Pacific/Auckland")


def _utc(key: str, year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> str:
    local = datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(key))
    return local.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def test_only_a_bare_midnight_is_a_stored_date() -> None:
    assert is_floating("20261022T000000Z")
    assert not is_floating("20261021T230000Z")
    assert not is_floating("20261022T000001Z")
    assert not is_floating("2026-10-22T00:00:00Z")
    assert not is_floating(None)
    assert not is_floating("")


@pytest.mark.parametrize(
    ("zone", "key"), [(LONDON, "Europe/London"), (NEW_YORK, "America/New_York")]
)
@pytest.mark.parametrize("day", [(2026, 3, 29), (2026, 10, 22), (2026, 10, 25), (2026, 10, 26)])
def test_a_date_is_local_midnight_in_its_zone(
    zone: CalendarZone, key: str, day: tuple[int, int, int]
) -> None:
    year, month, number = day
    stored = f"{year}{month:02d}{number:02d}T000000Z"
    assert to_instant(stored, zone) == _utc(key, year, month, number)


def test_a_date_with_no_zone_is_its_own_utc_midnight() -> None:
    assert to_instant("20261022T000000Z", None) == "20261022T000000Z"


def test_the_mac_london_all_day_event_round_trips_through_the_date_range() -> None:
    """The live repro (X-01): the Mac's 22 October, as it sent it."""
    stored = span_of_instants("20261021T230000Z", "20261022T230000Z", LONDON)
    assert stored == ("20261022T000000Z", "20261023T000000Z")
    assert to_instants(*stored, LONDON) == ("20261021T230000Z", "20261022T230000Z")


def test_the_dst_change_day_is_a_25_hour_day() -> None:
    """AD2 of the capture: 25 October 2026 starts at 23:00Z (BST) and ends at 00:00Z (GMT)."""
    stored = span_of_instants("20261024T230000Z", "20261026T000000Z", LONDON)
    assert stored == ("20261025T000000Z", "20261026T000000Z")
    assert to_instants(*stored, LONDON) == ("20261024T230000Z", "20261026T000000Z")


def test_a_multi_day_event_keeps_every_day() -> None:
    stored = span_of_instants("20261021T230000Z", "20261025T000000Z", LONDON)
    assert stored == ("20261022T000000Z", "20261025T000000Z")  # 22, 23 and 24 October


@pytest.mark.parametrize(
    ("zone", "key"),
    [(LONDON, "Europe/London"), (NEW_YORK, "America/New_York"), (AUCKLAND, "Pacific/Auckland")],
)
def test_a_client_that_names_its_zone_is_read_in_it(zone: CalendarZone, key: str) -> None:
    sent = (_utc(key, 2026, 10, 22), _utc(key, 2026, 10, 23))
    assert span_of_instants(*sent, zone) == ("20261022T000000Z", "20261023T000000Z")


@pytest.mark.parametrize(
    "key",
    ["Europe/London", "America/New_York", "Asia/Tokyo", "America/Los_Angeles", "Asia/Kolkata"],
)
def test_a_client_that_does_not_name_its_zone_still_lands_on_its_day(key: str) -> None:
    """Local midnight of any zone within twelve hours of UTC is nearer the right midnight."""
    sent = (_utc(key, 2026, 10, 22), _utc(key, 2026, 10, 23))
    assert span_of_instants(*sent, None) == ("20261022T000000Z", "20261023T000000Z")


def test_a_zone_east_of_twelve_hours_needs_its_zone() -> None:
    """The one case the nearest-midnight reading cannot know: Auckland (+13 in October)."""
    sent = (_utc("Pacific/Auckland", 2026, 10, 22), _utc("Pacific/Auckland", 2026, 10, 23))
    assert span_of_instants(*sent, AUCKLAND) == ("20261022T000000Z", "20261023T000000Z")
    assert span_of_instants(*sent, None)[0] == "20261021T000000Z"  # off by a day without it


def test_an_end_that_is_not_after_the_start_makes_a_one_day_event() -> None:
    assert span_of_instants("20261022T000000Z", "20261022T000000Z", None) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert span_of_instants("20261022T000000Z", "20261021T000000Z", None)[1] == "20261023T000000Z"


def test_a_value_that_is_no_instant_is_returned_for_the_writer_to_refuse() -> None:
    assert span_of_instants("nonsense", "20261022T000000Z", None) == (
        "nonsense",
        "20261022T000000Z",
    )


def test_floating_span_leaves_stored_dates_alone() -> None:
    assert floating_span("20261022T000000Z", "20261023T000000Z", LONDON) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    # a zero-length stored range is the writer's, not rewritten on the way out
    assert floating_span("20261022T000000Z", "20261022T000000Z", LONDON) == (
        "20261022T000000Z",
        "20261022T000000Z",
    )


def test_floating_span_reads_a_legacy_row_by_its_zone_or_by_the_nearest_midnight() -> None:
    """A row the Mac made before the model existed: its instants, no zone."""
    assert floating_span("20261021T230000Z", "20261022T230000Z", LONDON) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert floating_span("20261021T230000Z", "20261022T230000Z", None) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )


def test_floating_span_with_no_end_is_one_day() -> None:
    assert floating_span("20261022T000000Z", "", None) == ("20261022T000000Z", "20261023T000000Z")


def test_covering_span_takes_the_days_a_timed_event_touches() -> None:
    # 09:00-09:30 London on 22 October (08:00Z-08:30Z) becomes the 22nd
    assert covering_span("20261022T080000Z", "20261022T083000Z", LONDON) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    # 22 October 22:00 London to 23 October 02:00 touches both days
    assert covering_span("20261022T210000Z", "20261023T010000Z", LONDON) == (
        "20261022T000000Z",
        "20261024T000000Z",
    )
    # an event ending at exactly midnight does not touch the day after
    assert covering_span("20261022T080000Z", "20261022T230000Z", LONDON) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )


def test_day_of_instant_reads_the_zones_clock() -> None:
    day = day_of_instant("20261021T230000Z", LONDON)
    assert day is not None and day.strftime("%Y%m%d") == "20261022"
    assert day_of_instant("garbage", LONDON) is None
