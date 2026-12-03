"""DST audit: recurrence expansion across the 2026 clock changes.

A series repeats in the WALL CLOCK of its time zone: a weekly 10:00 London meeting is 09:00Z while
London is on BST and 10:00Z from Sunday 25 October, 14:00 New York is 18:00Z until Sunday 1
November and 19:00Z after it. ``content/recurrence.expand`` (one engine behind free/busy, EWS
occurrence ids and EAS ghosting) does that expansion from the item's stored TimeZone blob, and an
occurrence's identity -- the EAS ``InstanceId`` / iCalendar ``RECURRENCE-ID`` -- is its ORIGINAL
start as a UTC instant. These tests pin both against ``zoneinfo`` for series crossing 25 October
and 1 November, including the week between the two when the two zones are 4 hours apart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    Recurrence,
    bounding_occurrences,
    canonical_instance_id,
    expand,
    is_occurrence_start,
    nth_occurrence_start,
)
from pyexchangeserver.content.tzblob import encode_timezone

_COMPACT = "%Y%m%dT%H%M%SZ"
LONDON = encode_timezone("Europe/London", year=2026)
NEW_YORK = encode_timezone("America/New_York", year=2026)

# DayOfWeek masks ([MS-ASCAL] 2.2.2.15): Sunday 1, Monday 2, ... Wednesday 8, ... Saturday 64.
SUNDAY, MONDAY, WEDNESDAY = 1, 2, 8


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _local_to_utc(
    key: str, year: int, month: int, day: int, hour: int, minute: int = 0
) -> datetime:
    """The oracle: a wall time in a zone (``fold=0``: first of a repeated time, before a gap)."""
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(key)).astimezone(UTC)


def _starts(
    master_start: datetime,
    master_end: datetime,
    rec: Recurrence,
    blob: str | None,
    window: tuple[datetime, datetime],
    exceptions: dict[str, dict[str, object]] | None = None,
    *,
    all_day: bool = False,
) -> list[datetime]:
    found = expand(master_start, master_end, rec, exceptions, *window, blob, all_day=all_day)
    return [occurrence.start for occurrence in found]


def _weekly(day_mask: int) -> Recurrence:
    return Recurrence(type=WEEKLY, interval=1, day_of_week=day_mask, first_day_of_week=0)


# --------------------------------------------------------------------------- #
# A weekly 10:00 London series across 25 October
# --------------------------------------------------------------------------- #

#: Monday 13 July 2026, 10:00-11:00 BST, as the instants an iPhone sends.
LONDON_START, LONDON_END = _utc(2026, 7, 13, 9), _utc(2026, 7, 13, 10)


def test_a_weekly_10_00_london_series_stays_10_00_local_after_25_october() -> None:
    found = _starts(
        LONDON_START, LONDON_END, _weekly(MONDAY), LONDON, (_utc(2026, 10, 12), _utc(2026, 11, 10))
    )
    expected = [_local_to_utc("Europe/London", 2026, m, d, 10) for m, d in
                ((10, 12), (10, 19), (10, 26), (11, 2), (11, 9))]  # fmt: skip
    assert found == expected
    # Spelled out: the UTC instant moves by an hour at the change, the wall clock does not.
    assert [value.strftime("%H:%M") for value in found] == [
        "09:00",
        "09:00",
        "10:00",
        "10:00",
        "10:00",
    ]


def test_the_occurrence_ids_after_the_change_are_the_new_utc_instants() -> None:
    """InstanceId / RECURRENCE-ID are the ORIGINAL start in UTC: 26 October is ...T100000Z."""
    window = (_utc(2026, 10, 19), _utc(2026, 11, 3))
    found = expand(LONDON_START, LONDON_END, _weekly(MONDAY), None, *window, LONDON)
    assert [o.instance_id for o in found] == [
        "20261019T090000Z",
        "20261026T100000Z",
        "20261102T100000Z",
    ]
    # The dotted-ISO form a 16.x device sends names the same occurrence.
    assert canonical_instance_id("2026-10-26T10:00:00.000Z") == "20261026T100000Z"


def test_a_series_whose_occurrence_falls_on_the_change_day_itself() -> None:
    """Sundays at 10:00 London: 18 October is BST (09:00Z), 25 October (the change day, 02:00
    BST -> 01:00 GMT) is already GMT at 10:00, so 10:00Z."""
    start = _local_to_utc("Europe/London", 2026, 7, 12, 10)  # Sunday 12 July
    found = _starts(
        start,
        start + timedelta(hours=1),
        _weekly(SUNDAY),
        LONDON,
        (_utc(2026, 10, 17), _utc(2026, 11, 2)),  # fmt: skip
    )
    assert found == [
        _local_to_utc("Europe/London", 2026, 10, 18, 10),
        _local_to_utc("Europe/London", 2026, 10, 25, 10),
        _local_to_utc("Europe/London", 2026, 11, 1, 10),
    ]
    assert [v.strftime("%d %H:%M") for v in found] == ["18 09:00", "25 10:00", "01 10:00"]


def test_a_daily_series_steps_the_wall_clock_over_the_change() -> None:
    start = _local_to_utc("Europe/London", 2026, 10, 22, 10)
    found = _starts(
        start,
        start + timedelta(hours=1),
        Recurrence(type=DAILY, interval=1),
        LONDON,
        (_utc(2026, 10, 22), _utc(2026, 10, 28)),  # fmt: skip
    )
    assert found == [_local_to_utc("Europe/London", 2026, 10, day, 10) for day in range(22, 28)]
    assert [v.strftime("%d %H") for v in found] == [
        "22 09",
        "23 09",
        "24 09",
        "25 10",
        "26 10",
        "27 10",
    ]


def test_the_series_in_utc_has_no_zone_to_follow_so_it_does_not_shift() -> None:
    """With no TimeZone blob (or a UTC one) the series is a fixed UTC time of day -- the
    pre-bundle-C behaviour the zone work fixed for anything that names a zone."""
    found = _starts(
        LONDON_START, LONDON_END, _weekly(MONDAY), None, (_utc(2026, 10, 12), _utc(2026, 11, 3))
    )
    assert {value.strftime("%H:%M") for value in found} == {"09:00"}


def test_a_counted_series_keeps_counting_through_the_change() -> None:
    """Eight Mondays from 5 October: the 8th is 23 November, 10:00 London = 10:00Z."""
    start = _local_to_utc("Europe/London", 2026, 10, 5, 10)
    rec = Recurrence(
        type=WEEKLY, interval=1, day_of_week=MONDAY, first_day_of_week=0, occurrences=8
    )
    end = start + timedelta(hours=1)
    found = _starts(start, end, rec, LONDON, (_utc(2026, 10, 1), _utc(2027, 3, 1)))
    assert len(found) == 8
    assert found[-1] == _local_to_utc("Europe/London", 2026, 11, 23, 10)
    assert nth_occurrence_start(start, rec, LONDON, 8) == found[-1]
    assert nth_occurrence_start(start, rec, LONDON, 9) is None
    first, last = bounding_occurrences(start, rec, LONDON)
    assert (first, last) == (found[0], found[-1])


def test_an_until_at_the_end_of_the_local_day_keeps_the_last_occurrence() -> None:
    """Until = 23:59:59 on 25 October London (GMT by then): the Sunday 25th 10:00 occurrence is in,
    the 1st of November is out."""
    start = _local_to_utc("Europe/London", 2026, 10, 11, 10)
    until = _local_to_utc("Europe/London", 2026, 10, 25, 23, 59).replace(second=59)
    rec = Recurrence(
        type=WEEKLY, interval=1, day_of_week=SUNDAY, first_day_of_week=0,
        until=until.strftime(_COMPACT),
    )  # fmt: skip
    found = _starts(
        start, start + timedelta(hours=1), rec, LONDON, (_utc(2026, 10, 1), _utc(2026, 12, 1))
    )
    assert found == [
        _local_to_utc("Europe/London", 2026, 10, 11, 10),
        _local_to_utc("Europe/London", 2026, 10, 18, 10),
        _local_to_utc("Europe/London", 2026, 10, 25, 10),
    ]


def test_a_monthly_nth_weekday_series_follows_the_clock_in_both_directions() -> None:
    """The second Tuesday of every month at 10:00 London, across the October change AND the March
    2027 one (28 March 2027)."""
    start = _local_to_utc("Europe/London", 2026, 9, 8, 10)  # the second Tuesday of September
    rec = Recurrence(type=MONTHLY_NTH, interval=1, day_of_week=4, week_of_month=2)  # Tuesday
    found = _starts(
        start, start + timedelta(hours=1), rec, LONDON, (_utc(2026, 9, 1), _utc(2027, 5, 1))
    )
    wanted = [
        (2026, 9, 8), (2026, 10, 13), (2026, 11, 10), (2026, 12, 8),
        (2027, 1, 12), (2027, 2, 9), (2027, 3, 9), (2027, 4, 13),
    ]  # fmt: skip
    assert found == [_local_to_utc("Europe/London", y, m, d, 10) for y, m, d in wanted]


def test_a_yearly_series_set_in_summer_returns_in_winter_at_the_same_clock_time() -> None:
    start = _local_to_utc("Europe/London", 2025, 10, 24, 9)  # 24 October 2025, BST
    rec = Recurrence(type=YEARLY, interval=1, month_of_year=10, day_of_month=24)
    found = _starts(
        start, start + timedelta(hours=1), rec, LONDON, (_utc(2025, 10, 1), _utc(2028, 1, 1))
    )
    assert found == [_local_to_utc("Europe/London", year, 10, 24, 9) for year in (2025, 2026, 2027)]


# --------------------------------------------------------------------------- #
# A New York organizer's series, and the week between the changes
# --------------------------------------------------------------------------- #

#: Wednesday 21 October 2026, 14:00-15:00 EDT.
NY_START = _local_to_utc("America/New_York", 2026, 10, 21, 14)


def test_a_weekly_14_00_new_york_series_is_18_00z_in_the_week_between_and_19_00z_after() -> None:
    found = _starts(
        NY_START,
        NY_START + timedelta(hours=1),
        _weekly(WEDNESDAY),
        NEW_YORK,
        (_utc(2026, 10, 20), _utc(2026, 11, 12)),  # fmt: skip
    )
    assert found == [_local_to_utc("America/New_York", 2026, m, d, 14) for m, d in
                     ((10, 21), (10, 28), (11, 4), (11, 11))]  # fmt: skip
    assert [v.strftime("%d %H:%M") for v in found] == [
        "21 18:00",
        "28 18:00",
        "04 19:00",
        "11 19:00",
    ]


def test_the_same_wall_clock_in_london_and_new_york_is_four_hours_apart_for_one_week() -> None:
    """14:00 New York and 18:00 London every Wednesday are the SAME instant only in the week
    between the changes (28 October); on 21 October it is 18:00Z vs 17:00Z and on 4 November
    19:00Z vs 18:00Z."""
    ny = _starts(NY_START, NY_START + timedelta(hours=1), _weekly(WEDNESDAY), NEW_YORK,
                 (_utc(2026, 10, 20), _utc(2026, 11, 12)))  # fmt: skip
    london_start = _local_to_utc("Europe/London", 2026, 10, 21, 18)
    london = _starts(london_start, london_start + timedelta(hours=1), _weekly(WEDNESDAY), LONDON,
                     (_utc(2026, 10, 20), _utc(2026, 11, 12)))  # fmt: skip
    same = [a == b for a, b in zip(ny, london, strict=True)]
    assert same == [False, True, False, False]


def test_a_sunday_series_on_the_us_change_day() -> None:
    """Sundays 09:00 New York: 25 October EDT (13:00Z), 1 November (the change day, 02:00 EDT ->
    01:00 EST) is EST by 09:00, so 14:00Z, and 8 November 14:00Z."""
    start = _local_to_utc("America/New_York", 2026, 10, 18, 9)
    found = _starts(start, start + timedelta(hours=1), _weekly(SUNDAY), NEW_YORK,
                    (_utc(2026, 10, 24), _utc(2026, 11, 9)))  # fmt: skip
    assert [v.strftime("%d %H:%M") for v in found] == ["25 13:00", "01 14:00", "08 14:00"]


def test_a_us_series_across_the_march_change_too() -> None:
    """Weekly Monday 09:00 New York across 8 March 2026: 2 March is EST (14:00Z), 9 March EDT
    (13:00Z)."""
    start = _local_to_utc("America/New_York", 2026, 1, 5, 9)
    found = _starts(start, start + timedelta(hours=1), _weekly(MONDAY), NEW_YORK,
                    (_utc(2026, 3, 1), _utc(2026, 3, 16)))  # fmt: skip
    assert [v.strftime("%d %H:%M") for v in found] == ["02 14:00", "09 13:00"]


# --------------------------------------------------------------------------- #
# Edited and deleted occurrences after the change
# --------------------------------------------------------------------------- #


def test_an_edit_to_a_post_change_occurrence_is_keyed_by_its_new_utc_instant() -> None:
    """The iPhone edits Monday 26 October ("this event only") to start at 11:00 London: its
    InstanceId is the OLD slot ...T100000Z, its StartTime the new ...T110000Z."""
    exceptions: dict[str, dict[str, object]] = {
        "20261026T100000Z": {"Subject": "Moved", "StartTime": "20261026T110000Z",
                             "EndTime": "20261026T120000Z"},
        "20261102T100000Z": {"Deleted": True},
    }  # fmt: skip
    found = expand(LONDON_START, LONDON_END, _weekly(MONDAY), exceptions,
                   _utc(2026, 10, 19), _utc(2026, 11, 10), LONDON)  # fmt: skip
    assert [(o.original_start, o.start, o.exception is not None) for o in found] == [
        (_utc(2026, 10, 19, 9), _utc(2026, 10, 19, 9), False),
        (_utc(2026, 10, 26, 10), _utc(2026, 10, 26, 11), True),
        (_utc(2026, 11, 9, 10), _utc(2026, 11, 9, 10), False),  # 2 November is deleted
    ]


def test_only_the_post_change_slot_names_a_post_change_occurrence() -> None:
    """A device's InstanceId for 26 October is 10:00Z; 09:00Z (the BST slot) is no occurrence."""
    assert is_occurrence_start(LONDON_START, _weekly(MONDAY), LONDON, _utc(2026, 10, 26, 10))
    assert not is_occurrence_start(LONDON_START, _weekly(MONDAY), LONDON, _utc(2026, 10, 26, 9))
    assert is_occurrence_start(LONDON_START, _weekly(MONDAY), LONDON, _utc(2026, 10, 19, 9))
    assert not is_occurrence_start(LONDON_START, _weekly(MONDAY), LONDON, _utc(2026, 10, 19, 10))


# --------------------------------------------------------------------------- #
# All-day series: dates, not instants
# --------------------------------------------------------------------------- #


def test_an_all_day_weekly_series_does_not_drift_across_either_change() -> None:
    """An all-day event is a date ([MS-ASCAL] 2.2.2.1: midnight to midnight, "regardless of the
    time zone used", and a 16.x client sends no TimeZone): every occurrence is midnight UTC of its
    date, whatever zone blob the item happens to carry."""
    start, end = _utc(2026, 10, 19), _utc(2026, 10, 20)
    window = (_utc(2026, 10, 18), _utc(2026, 11, 10))
    for blob in (None, LONDON, NEW_YORK):
        found = _starts(start, end, _weekly(MONDAY), blob, window, all_day=True)
        assert found == [
            _utc(2026, 10, 19),
            _utc(2026, 10, 26),
            _utc(2026, 11, 2),
            _utc(2026, 11, 9),
        ]
    # ... and an occurrence ON the change day is still that date's midnight.
    sunday = _starts(_utc(2026, 10, 18), _utc(2026, 10, 19), _weekly(SUNDAY), LONDON, window,
                     all_day=True)  # fmt: skip
    assert _utc(2026, 10, 25) in sunday and _utc(2026, 11, 1) in sunday


# --------------------------------------------------------------------------- #
# The odd hours inside a series
# --------------------------------------------------------------------------- #


def test_a_01_30_series_reaching_the_missing_hour_lands_after_the_gap() -> None:
    """Sundays 01:30 London from 22 March: on 29 March 01:30 does not exist; it is read before
    the gap (01:30Z = 02:30 BST), exactly where a device puts it -- so the server's InstanceId and
    the device's agree."""
    start = _local_to_utc("Europe/London", 2026, 3, 22, 1, 30)
    found = _starts(start, start + timedelta(hours=1), _weekly(SUNDAY), LONDON,
                    (_utc(2026, 3, 20), _utc(2026, 4, 6)))  # fmt: skip
    assert found == [_local_to_utc("Europe/London", 2026, 3, d, 1, 30) for d in (22, 29)] + [
        _local_to_utc("Europe/London", 2026, 4, 5, 1, 30)
    ]
    assert found[1] == _utc(2026, 3, 29, 1, 30)


def test_a_01_30_series_reaching_the_repeated_hour_takes_the_first_one() -> None:
    """Sundays 01:30 London from 18 October: on 25 October 01:30 happens twice; the series takes
    the first (BST) one, 00:30Z, and 1 November 01:30 is plain GMT."""
    start = _local_to_utc("Europe/London", 2026, 10, 18, 1, 30)
    found = _starts(start, start + timedelta(hours=1), _weekly(SUNDAY), LONDON,
                    (_utc(2026, 10, 17), _utc(2026, 11, 3)))  # fmt: skip
    assert [v.strftime("%d %H:%M") for v in found] == ["18 00:30", "25 00:30", "01 01:30"]


def test_a_series_never_raises_for_any_time_of_day_around_the_changes() -> None:
    """Every half hour of the day, for series starting a week before each change."""
    for key, blob, first in (
        ("Europe/London", LONDON, _utc(2026, 10, 18)),
        ("America/New_York", NEW_YORK, _utc(2026, 10, 25)),
        ("Europe/London", LONDON, _utc(2026, 3, 22)),
        ("America/New_York", NEW_YORK, _utc(2026, 3, 1)),
    ):
        for half_hours in range(48):
            start = first + timedelta(minutes=30 * half_hours)
            mask = 1 << ((start.weekday() + 1) % 7)
            window = (first, first + timedelta(days=21))
            found = _starts(start, start + timedelta(hours=1), _weekly(mask), blob, window)
            assert found, (key, start)


# --------------------------------------------------------------------------- #
# Differential: every half hour of the day, series crossing each change
# --------------------------------------------------------------------------- #


def _oracle_series(key: str, first: datetime, step_days: int, count: int) -> list[datetime]:
    """What a device does: keep the wall clock of ``first`` (naive local), step ``step_days`` at a
    time, read each local time with ``fold=0`` (the first of a repeated time, the offset before a
    gap), convert to UTC."""
    zone = ZoneInfo(key)
    return [
        (first + timedelta(days=step_days * k)).replace(tzinfo=zone).astimezone(UTC)
        for k in range(count)
    ]


# (zone, blob, first local day of the series, days between occurrences, how many)
CROSSINGS = (
    ("Europe/London", LONDON, datetime(2026, 10, 21), 1, 8),  # daily over 25 Oct (back)
    ("America/New_York", NEW_YORK, datetime(2026, 10, 29), 1, 8),  # daily over 1 Nov (back)
    ("Europe/London", LONDON, datetime(2026, 3, 26), 1, 8),  # daily over 29 Mar (forward)
    ("America/New_York", NEW_YORK, datetime(2026, 3, 5), 1, 8),  # daily over 8 Mar (forward)
    ("Europe/London", LONDON, datetime(2026, 10, 18), 7, 4),  # weekly Sundays over 25 Oct
    ("America/New_York", NEW_YORK, datetime(2026, 10, 25), 7, 4),  # weekly Sundays over 1 Nov
)


def test_a_series_started_at_any_half_hour_matches_a_device_through_every_change() -> None:
    mismatches: list[tuple[str, str, str]] = []
    for key, blob, day, step, count in CROSSINGS:
        rec = (
            Recurrence(type=DAILY, interval=1)
            if step == 1
            else _weekly(1 << ((day.weekday() + 1) % 7))
        )
        for half_hour in range(48):
            first = day + timedelta(minutes=30 * half_hour)
            expected = _oracle_series(key, first, step, count)
            window = (expected[0] - timedelta(hours=1), expected[-1] + timedelta(hours=1))
            # The series starts on an ordinary day (never inside an odd hour), so the master's own
            # instant is unambiguous; only LATER occurrences can fall in a gap or a repeated hour.
            found = _starts(expected[0], expected[0] + timedelta(hours=1), rec, blob, window)
            if found != expected:
                mismatches.append((key, first.isoformat(), f"{len(found)} of {len(expected)}"))
    assert mismatches == []
