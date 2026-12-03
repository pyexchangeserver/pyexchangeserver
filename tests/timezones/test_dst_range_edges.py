"""DST audit: zone conversions at the edge of the calendar fail as ValueError.

A zone-less ``xs:dateTime`` at the edge of the calendar (``0001-01-01T00:00:00``,
``9999-12-31T23:59:59``) read under a named zone (a ``TimeZoneContext`` header, a ``StartTimeZone``)
overflowed ``datetime`` arithmetic with an ``OverflowError`` -- or, for year 1, a ``strftime`` that
does not zero-pad the year made a compact string the parser refuses. Every caller that guards a
time-zone conversion guards ``ValueError`` (``recurrence._instant``, ``meetings.enqueue_invite``,
``fieldmaps._end_of_local_day``), so the overflow went through them -- and, in ``localize_naive``,
which had no guard at all, out of CreateItem as an HTTP 500. The conversions now raise
``ValueError`` at the edges, and ``localize_naive`` -- whose contract is that a value it cannot
convert passes through untouched for the strict parser to judge -- keeps that contract.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.calzone import zone_for_name
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import decode_timezone_blob, local_compact, utc_from_local
from pyexchangeserver.ews.fieldmaps import calendar_window_error
from pyexchangeserver.ews.timezones import localize_naive

NEW_YORK = decode_timezone_blob(encode_timezone("America/New_York", year=2026))
TOKYO = decode_timezone_blob(encode_timezone("Asia/Tokyo", year=2026))


@pytest.mark.parametrize(
    ("rules", "utc"),
    [(NEW_YORK, "00010101T000000Z"), (TOKYO, "99991231T235959Z")],
    ids=["new-york-at-year-1", "tokyo-at-year-9999"],
)
def test_utc_to_local_past_the_calendar_edge_is_a_value_error(rules, utc: str) -> None:
    with pytest.raises(ValueError):
        local_compact(utc, rules)


@pytest.mark.parametrize(
    ("rules", "local"),
    [(NEW_YORK, "99991231T235959"), (NEW_YORK, "99991231T220000"), (TOKYO, "00010101T000000")],
    ids=["new-york-at-year-9999", "new-york-late", "tokyo-at-year-1"],
)
def test_local_to_utc_past_the_calendar_edge_is_a_value_error(rules, local: str) -> None:
    with pytest.raises(ValueError):
        utc_from_local(local, rules)


def test_the_last_convertible_moments_still_convert() -> None:
    assert local_compact("99991231T235959Z", NEW_YORK) == "99991231T185959"
    assert utc_from_local("99991231T185959", NEW_YORK) == "99991231T235959Z"
    assert local_compact("99991231T145959Z", TOKYO) == "99991231T235959"


@pytest.mark.parametrize(
    ("zone_name", "value"),
    [
        ("Eastern Standard Time", "9999-12-31T23:59:59"),
        ("Eastern Standard Time", "9999-12-31T22:00:00"),
        ("Tokyo Standard Time", "0001-01-01T00:00:00"),
        ("Tokyo Standard Time", "0001-01-01T08:59:59"),
    ],
)
def test_a_zone_less_value_at_the_edge_passes_through_untouched(zone_name: str, value: str) -> None:
    """Only values whose conversion overflows on EVERY platform: New York at year 1 converts
    cleanly where ``strftime`` zero-pads the year (Windows) and is left alone where it does not
    (glibc), so it is not pinned either way."""
    zone = zone_for_name(zone_name, 2026)
    assert zone is not None
    assert localize_naive(value, zone) == value


# --------------------------------------------------------------------------- #
# The five-year duration limit near year 9999
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("99991231T220000Z", "99991231T235959Z"),
        ("99950301T000000Z", "99950301T010000Z"),  # five years on is year 10000
        ("99960229T000000Z", "99960229T010000Z"),  # 29 February: the 28th of a non-leap year...
    ],
)
def test_an_event_in_the_last_years_of_the_calendar_has_no_duration_limit_to_exceed(
    start: str, end: str
) -> None:
    """``calendar_window_error`` computes "start + 5 years" for ErrorCalendarDurationIsTooLong;
    past year 9999 that date does not exist, so no end can exceed it -- and the check must not
    raise (it ran inside CreateItem/UpdateItem and answered HTTP 500)."""
    assert calendar_window_error(start, end) is None


def test_the_duration_limit_still_applies_where_it_can() -> None:
    assert calendar_window_error("99900101T000000Z", "99991231T000000Z") == (
        "ErrorCalendarDurationIsTooLong"
    )
    assert calendar_window_error("20260101T000000Z", "20300101T000000Z") is None
    assert calendar_window_error("20260101T000000Z", "20310102T000000Z") == (
        "ErrorCalendarDurationIsTooLong"
    )
    assert calendar_window_error("20260102T000000Z", "20260101T000000Z") == (
        "ErrorCalendarEndDateIsEarlierThanStartDate"
    )
