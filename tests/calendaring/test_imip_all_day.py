"""Inbound iMIP all-day events: every way a sender spells one is the same stored DATE range.

``VALUE=DATE`` is the usual form (Google, Apple, Outlook.com) and is stored as the floating date.
Exchange 2003-2010 and Outlook 2007 send date-times with ``X-MICROSOFT-CDO-ALLDAYEVENT:TRUE``, and
[MS-OXCICAL] 2.1.3.1.1.20.10 says a floating midnight-to-midnight pair is all-day too: those are
read for the dates they stand for, with no zone (a date has none to give).
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.imip import parse_vcalendar


def _vevent(*lines: str) -> str:
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "METHOD:REQUEST", "BEGIN:VEVENT", "UID:u1", *lines, "END:VEVENT"]
    )


def test_a_value_date_event_is_the_floating_date() -> None:
    data = parse_vcalendar(_vevent("DTSTART;VALUE=DATE:20261022", "DTEND;VALUE=DATE:20261023"))
    assert data["allday"] == "1"
    assert (data["dtstart"], data["dtend"]) == ("20261022T000000Z", "20261023T000000Z")
    assert "timezone" not in data


def test_a_value_date_event_with_no_end_lasts_its_day_and_with_a_duration_that_long() -> None:
    day = parse_vcalendar(_vevent("DTSTART;VALUE=DATE:20261022"))
    assert (day["dtstart"], day["dtend"]) == ("20261022T000000Z", "20261023T000000Z")
    three = parse_vcalendar(_vevent("DTSTART;VALUE=DATE:20261022", "DURATION:P3D"))
    assert three["dtend"] == "20261025T000000Z"


@pytest.mark.parametrize(
    ("lines", "start", "end"),
    [
        # Outlook 2007 / Exchange 2010: floating times and the flag
        (
            ["DTSTART:20261022T000000", "DTEND:20261023T000000"],
            "20261022T000000Z",
            "20261023T000000Z",
        ),
        # ...with a zone the sender gave (the date is the local one, the zone is not kept)
        (
            [
                "DTSTART;TZID=Europe/London:20261022T000000",
                "DTEND;TZID=Europe/London:20261023T000000",
            ],
            "20261022T000000Z",
            "20261023T000000Z",
        ),
        # ...a bare Windows Id is a zone too, and makes no difference to a date
        (
            [
                "DTSTART;TZID=GMT Standard Time:20261022T000000",
                "DTEND;TZID=GMT Standard Time:20261023T000000",
            ],
            "20261022T000000Z",
            "20261023T000000Z",
        ),
        # ...or in UTC: London's local midnight, 23:00Z the day before, is the 22nd
        (
            ["DTSTART:20261021T230000Z", "DTEND:20261022T230000Z"],
            "20261022T000000Z",
            "20261023T000000Z",
        ),
        # ...New York's, 04:00Z
        (
            ["DTSTART:20261022T040000Z", "DTEND:20261023T040000Z"],
            "20261022T000000Z",
            "20261023T000000Z",
        ),
    ],
)
def test_the_all_day_flag_makes_any_spelling_a_date_range(
    lines: list[str], start: str, end: str
) -> None:
    data = parse_vcalendar(_vevent("X-MICROSOFT-CDO-ALLDAYEVENT:TRUE", *lines))
    assert data["allday"] == "1"
    assert (data["dtstart"], data["dtend"]) == (start, end)
    assert "timezone" not in data  # no zone blob: a date has none to expand a series by


def test_the_msn_flavour_of_the_flag_counts_too() -> None:
    data = parse_vcalendar(
        _vevent(
            "X-MICROSOFT-MSNCALENDAR-ALLDAYEVENT:TRUE",
            "DTSTART:20261022T000000",
            "DTEND:20261023T000000",
        )
    )
    assert data["allday"] == "1"


def test_the_flag_is_not_a_property_of_the_result() -> None:
    data = parse_vcalendar(
        _vevent(
            "X-MICROSOFT-CDO-ALLDAYEVENT:TRUE", "DTSTART:20261022T000000", "DTEND:20261023T000000"
        )
    )
    assert not [key for key in data if "alldayevent" in key]


def test_a_floating_midnight_pair_is_all_day_without_a_flag() -> None:
    data = parse_vcalendar(_vevent("DTSTART:20261022T000000", "DTEND:20261023T000000"))
    assert data["allday"] == "1"
    assert (data["dtstart"], data["dtend"]) == ("20261022T000000Z", "20261023T000000Z")


@pytest.mark.parametrize(
    "lines",
    [
        ["DTSTART:20261022T090000", "DTEND:20261022T100000"],  # floating but not midnight
        ["DTSTART:20261022T000000", "DTEND:20261023T000000Z"],  # one end is UTC
        ["DTSTART;TZID=Europe/London:20261022T000000", "DTEND;TZID=Europe/London:20261023T000000"],
        ["DTSTART:20261022T000000"],  # no end: nothing says it is a whole day
    ],
)
def test_other_midnights_are_timed_events(lines: list[str]) -> None:
    assert "allday" not in parse_vcalendar(_vevent(*lines))


def test_an_explicit_false_flag_keeps_a_floating_midnight_pair_timed() -> None:
    data = parse_vcalendar(
        _vevent(
            "X-MICROSOFT-CDO-ALLDAYEVENT:FALSE", "DTSTART:20261022T000000", "DTEND:20261023T000000"
        )
    )
    assert "allday" not in data
    assert data["dtstart"] == "20261022T000000Z"


def test_a_series_of_all_day_events_keys_its_exceptions_by_date() -> None:
    """RECURRENCE-ID / EXDATE of an all-day series are dates (RFC 5545 3.8.4.4), and so is UNTIL."""
    master = [
        "DTSTART;VALUE=DATE:20261018",
        "DTEND;VALUE=DATE:20261019",
        "RRULE:FREQ=WEEKLY;UNTIL=20261108",
        "EXDATE;VALUE=DATE:20261101",
    ]
    data = parse_vcalendar(_vevent(*master))
    assert data["allday"] == "1"
    assert data["exdate"] == "20261101T000000Z"
    assert "UNTIL=20261108T000000Z" in data["rrule"]
    one = parse_vcalendar(
        _vevent(
            "RECURRENCE-ID;VALUE=DATE:20261025",
            "DTSTART;VALUE=DATE:20261026",
            "DTEND;VALUE=DATE:20261027",
        )
    )
    assert one["recurrenceid"] == "20261025T000000Z"
    assert one["dtstart"] == "20261026T000000Z"


FLAG = "X-MICROSOFT-CDO-ALLDAYEVENT:TRUE"


@pytest.mark.parametrize(
    ("lines", "named"),
    [
        # One day of a timed series is made an all-day event: the day is still named by the time
        # the series has.
        pytest.param(
            ("RECURRENCE-ID:20261025T090000Z", "DTSTART;VALUE=DATE:20261025",
             "DTEND;VALUE=DATE:20261026"),
            "20261025T090000Z", id="a date, the name in UTC",
        ),
        pytest.param(
            ("RECURRENCE-ID;TZID=Europe/London:20261018T090000",
             "DTSTART;TZID=Europe/London:20261018T000000",
             "DTEND;TZID=Europe/London:20261019T000000"),
            "20261018T080000Z", id="midnights and the name in a zone",
        ),
        pytest.param(
            ("RECURRENCE-ID;TZID=Asia/Singapore:20261025T090000", "DTSTART;VALUE=DATE:20261025",
             "DTEND;VALUE=DATE:20261026"),
            "20261025T010000Z", id="an hour past midnight in UTC, nine in Singapore",
        ),
        pytest.param(
            ("RECURRENCE-ID:20261025T230000Z", "DTSTART;VALUE=DATE:20261025",
             "DTEND;VALUE=DATE:20261026"),
            "20261025T230000Z", id="...and seven in the evening in New York",
        ),
        # A day of a series of all-day events that is spelled in date-times.
        pytest.param(
            ("RECURRENCE-ID;TZID=Europe/London:20261018T000000",
             "DTSTART;TZID=Europe/London:20261020T000000",
             "DTEND;TZID=Europe/London:20261021T000000"),
            "20261018T000000Z", id="a series of midnights",
        ),
        pytest.param(
            ("RECURRENCE-ID:20261018T230000Z", "DTSTART:20261026T000000Z",
             "DTEND:20261027T000000Z"),
            "20261019T000000Z", id="...in UTC, moved over the change of the clocks",
        ),
        pytest.param(
            ("RECURRENCE-ID:20261017T230000Z", "DTSTART;TZID=Europe/London:20261018T000000",
             "DTEND;TZID=Europe/London:20261019T000000"),
            "20261018T000000Z", id="...the name in UTC, the times in a zone",
        ),
    ],
)  # fmt: skip
def test_the_name_of_an_all_day_day_is_the_series(lines: tuple[str, ...], named: str) -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.20: a RECURRENCE-ID is a date when the recurring PARENT is
    all-day; the flag is of the one day."""
    data = parse_vcalendar(_vevent(FLAG, *lines))
    assert (data["allday"], data["recurrenceid"]) == ("1", named)
    assert data["dtstart"].endswith("T000000Z")


def test_a_flagged_series_is_keyed_by_date_too() -> None:
    data = parse_vcalendar(
        _vevent(
            "X-MICROSOFT-CDO-ALLDAYEVENT:TRUE",
            "DTSTART;TZID=Europe/London:20261018T000000",
            "DTEND;TZID=Europe/London:20261019T000000",
            "RRULE:FREQ=WEEKLY",
            "EXDATE;TZID=Europe/London:20261101T000000",
        )
    )
    assert data["exdate"] == "20261101T000000Z"
