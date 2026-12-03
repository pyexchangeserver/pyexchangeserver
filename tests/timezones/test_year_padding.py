"""A year before 1000 is served with four digits, on every platform.

``strftime("%Y")`` is the C library's: glibc prints year 1 as ``1``, Windows as ``0001``. The server
runs on Linux and its CI on Windows, so a value at the edge of the calendar (an inbound invite at
year 1) used to be served as ``1-01-01T00:00:00.000Z`` -- not an xs:dateTime -- and the same code
passed the Windows run. Every ``strftime`` the server SERVES (EAS, EWS, iMIP) or keys by (an
occurrence's InstanceId) goes through ``content.timefmt.strftime`` now.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from pyexchangeserver.content import timefmt
from pyexchangeserver.content.calzone import local_date_of_utc, zone_for_name
from pyexchangeserver.content.recurrence import canonical_instance_id
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import decode_timezone_blob, local_compact, utc_from_local
from pyexchangeserver.eas.dataclasses.calendar import _canon_instance_id, _instance_id_to_dotted
from pyexchangeserver.eas.dataclasses.datatypes import format_email_datetime
from pyexchangeserver.eas.dataclasses.email import _compact as email_compact
from pyexchangeserver.ews.fieldmaps import ews_date, ews_datetime
from pyexchangeserver.ews.timezones import localize_naive
from pyexchangeserver.freebusy import iso

NEW_YORK = decode_timezone_blob(encode_timezone("America/New_York", year=2026))


@pytest.mark.parametrize(
    ("moment", "fmt", "expected"),
    [
        (datetime(1, 1, 1), "%Y%m%dT%H%M%SZ", "00010101T000000Z"),
        (datetime(999, 12, 31, 23, 59, 59), "%Y-%m-%dT%H:%M:%S", "0999-12-31T23:59:59"),
        (datetime(1, 1, 1, 0, 0, 0, 123000), "%Y-%m-%dT%H:%M:%S.%f", "0001-01-01T00:00:00.123000"),
        (datetime(2026, 10, 25, 1, 30), "%Y%m%dT%H%M%SZ", "20261025T013000Z"),
        (datetime(9999, 12, 31, 23, 59, 59), "%Y%m%dT%H%M%SZ", "99991231T235959Z"),
        (date(1, 2, 3), "%Y-%m-%d", "0001-02-03"),
        (date(2026, 10, 25), "%Y-%m-%dZ", "2026-10-25Z"),
        (datetime(1, 1, 1), "%H:%M", "00:00"),  # no %Y at all
    ],
)
def test_strftime_pads_the_year_to_four_digits(moment: date, fmt: str, expected: str) -> None:
    assert timefmt.strftime(moment, fmt) == expected


# --------------------------------------------------------------------------- #
# What the server serves
# --------------------------------------------------------------------------- #


def test_the_eas_email_datetime_has_a_four_digit_year() -> None:
    assert format_email_datetime(datetime(1, 1, 1, tzinfo=UTC)) == "0001-01-01T00:00:00.000Z"
    assert format_email_datetime(datetime(999, 6, 7, 8, 9, 10, tzinfo=UTC)) == (
        "0999-06-07T08:09:10.000Z"
    )
    assert format_email_datetime(datetime(2026, 7, 20, 9, tzinfo=UTC)) == "2026-07-20T09:00:00.000Z"
    assert format_email_datetime(datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)) == (
        "9999-12-31T23:59:59.000Z"
    )


def test_the_eas_email_compact_form_has_a_four_digit_year() -> None:
    assert email_compact(datetime(1, 1, 1, tzinfo=UTC)) == "00010101T000000Z"
    assert email_compact(datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)) == "99991231T235959Z"


def test_an_eas_instance_id_keeps_its_four_digit_year_both_ways() -> None:
    assert _instance_id_to_dotted("00010101T000000Z") == "0001-01-01T00:00:00.000Z"
    assert _canon_instance_id("0001-01-01T00:00:00.000Z") == "00010101T000000Z"
    assert _canon_instance_id("0001-01-01T00:00:00Z") == "00010101T000000Z"
    assert canonical_instance_id("0001-01-01T00:00:00.000Z") == "00010101T000000Z"
    assert _instance_id_to_dotted("99991231T235959Z") == "9999-12-31T23:59:59.000Z"


def test_the_ews_faces_have_a_four_digit_year() -> None:
    assert ews_datetime("00010101T000000Z") == "0001-01-01T00:00:00Z"
    assert ews_date("00010101T000000Z") == "0001-01-01Z"
    assert ews_datetime("99991231T235959Z") == "9999-12-31T23:59:59Z"
    assert ews_datetime("20261025T013000Z") == "2026-10-25T01:30:00Z"


def test_the_free_busy_instant_has_a_four_digit_year() -> None:
    assert iso(datetime(1, 1, 1, tzinfo=UTC)) == "0001-01-01T00:00:00Z"
    assert iso(datetime(2026, 10, 25, 1, tzinfo=UTC)) == "2026-10-25T01:00:00Z"


def test_the_wall_clock_conversions_have_a_four_digit_year() -> None:
    """New York at year 1 converts the same on glibc and on Windows (it used to be refused on
    glibc: the unpadded year was no compact dateTime)."""
    assert utc_from_local("00010101T000000", NEW_YORK) == "00010101T050000Z"
    assert local_compact("00010101T050000Z", NEW_YORK) == "00010101T000000"
    assert utc_from_local("20261028T140000", NEW_YORK) == "20261028T180000Z"
    zone = zone_for_name("Eastern Standard Time", 2026)
    assert zone is not None
    assert local_date_of_utc("00010101T120000Z", zone) == "0001-01-01"
    assert localize_naive("0001-01-01T12:00:00", zone) == "0001-01-01T17:00:00Z"
