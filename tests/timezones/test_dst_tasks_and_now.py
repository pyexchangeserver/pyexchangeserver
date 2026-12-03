"""DST audit: task dates, OOF windows, sync windows -- the server-side "now" logic.

Three kinds of time live outside the calendar's zone machinery:

* a task's StartDate / DueDate are LOCAL DATES ([MS-ASTASK] 2.2.2.9 / 2.2.2.36). The server has
  no zone for a task; it recovers the date from a UTC instant with the twelve-hour rule
  (``fieldmaps.eas_task_local_date``) and moves a repeating task by whole days. Both must give the
  right DATE on the days around the clock changes, in the zones a Mac can be in;
* an OOF schedule is a pair of UTC instants; however the client wrote them (``Z``, an offset, or
  nothing) they must read as the same instants, and the window must open and close on them
  exactly -- including across the hour the clocks repeat;
* the mail sync window (FilterType) is whole UTC days counted back from "now".

None of it may depend on the host's own TZ: everything runs under several, and "now" is always an
explicit aware instant.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver import oof
from pyexchangeserver.content.recurrence import DAILY, MONTHLY, WEEKLY, Recurrence
from pyexchangeserver.content.task_repeat import move_to, next_in_pattern, regenerated
from pyexchangeserver.eas.commands.base import filter_cutoff
from pyexchangeserver.eas.commands.settings import _parse_wire_datetime
from pyexchangeserver.ews.fieldmaps import eas_task_local_date
from pyexchangeserver.ews.operations.setuseroofsettings import _parse_xs_datetime
from pyexchangeserver.store import OofSettings, OofState

# --------------------------------------------------------------------------- #
# Task dates are dates
# --------------------------------------------------------------------------- #

#: Zones a Mac (or an iPhone) may be in. Local midnight of any of them lies within +-12 h of UTC.
TASK_ZONES = (
    "Europe/London",
    "America/New_York",
    "America/Los_Angeles",
    "Europe/Berlin",
    "Asia/Kolkata",
    "Asia/Tokyo",
    "Australia/Sydney",
    "Pacific/Honolulu",
)


@pytest.mark.parametrize("key", TASK_ZONES)
def test_a_due_date_set_at_local_midnight_is_that_date_on_every_day_around_the_changes(
    key: str,
) -> None:
    """A Mac stores a date-only due date as local midnight written in UTC (23:00Z the day before
    in London on BST, 04:00Z / 05:00Z in New York on EDT / EST). The date the server stores is the
    local date, for each day from 20 October to 8 November -- the two changes included."""
    zone = ZoneInfo(key)
    wrong = []
    for offset in range(20):
        local_date = date(2026, 10, 20) + timedelta(days=offset)
        midnight = datetime(local_date.year, local_date.month, local_date.day, tzinfo=zone)
        sent = midnight.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        stored = eas_task_local_date(sent)
        if stored != f"{local_date.isoformat()}T00:00:00.000Z":
            wrong.append((local_date.isoformat(), sent, stored))
    assert wrong == []


def test_a_due_date_in_the_hour_the_clocks_repeat_or_skip_keeps_its_date() -> None:
    """01:30 on 25 October London (twice) and 02:30 on 29 March London (never) as instants."""
    assert eas_task_local_date("2026-10-25T00:30:00Z") == "2026-10-25T00:00:00.000Z"
    assert eas_task_local_date("2026-10-25T01:30:00Z") == "2026-10-25T00:00:00.000Z"
    assert eas_task_local_date("2026-03-29T01:30:00Z") == "2026-03-29T00:00:00.000Z"


def test_a_repeating_task_moves_by_whole_days_across_both_changes() -> None:
    """Daily, weekly and monthly: the next DATE is plain calendar arithmetic -- the 25th follows
    the 24th and the 2nd of November follows the 1st, whatever the clocks did in between."""
    daily = Recurrence(type=DAILY, interval=1)
    assert next_in_pattern(daily, date(2026, 10, 22), date(2026, 10, 24), None) == date(
        2026, 10, 25
    )
    assert next_in_pattern(daily, date(2026, 10, 22), date(2026, 10, 25), None) == date(
        2026, 10, 26
    )
    assert next_in_pattern(daily, date(2026, 10, 22), date(2026, 10, 31), None) == date(2026, 11, 1)
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=2, first_day_of_week=0)  # Mondays
    assert next_in_pattern(weekly, date(2026, 10, 19), date(2026, 10, 19), None) == date(
        2026, 10, 26
    )
    assert next_in_pattern(weekly, date(2026, 10, 19), date(2026, 10, 26), None) == date(
        2026, 11, 2
    )
    monthly = Recurrence(type=MONTHLY, interval=1, day_of_month=25)
    assert next_in_pattern(monthly, date(2026, 9, 25), date(2026, 10, 25), None) == date(
        2026, 11, 25
    )


def test_repeat_after_completion_counts_from_the_day_it_was_done() -> None:
    daily = Recurrence(type=DAILY, interval=2)
    assert regenerated(daily, date(2026, 10, 24)) == date(2026, 10, 26)  # over the EU change
    assert regenerated(daily, date(2026, 10, 31)) == date(2026, 11, 2)  # over the US change
    assert regenerated(Recurrence(type=WEEKLY, interval=1), date(2026, 10, 25)) == date(2026, 11, 1)


def test_moving_a_stored_task_date_keeps_its_form_and_its_time_of_day() -> None:
    assert move_to("2026-10-19T09:00:00.000Z", date(2026, 10, 26)) == "2026-10-26T09:00:00.000Z"
    assert move_to("20261019T090000", date(2026, 11, 2)) == "20261102T090000"


# --------------------------------------------------------------------------- #
# OOF windows
# --------------------------------------------------------------------------- #

#: Saturday 24 October 17:00 London (BST) to Monday 26 October 09:00 London (GMT), as UTC.
OOF_START = datetime(2026, 10, 24, 16, 0, tzinfo=UTC)
OOF_END = datetime(2026, 10, 26, 9, 0, tzinfo=UTC)


class _FrozenDatetime(datetime):
    """``datetime`` whose ``now`` is a fixed instant (set per test)."""

    frozen: datetime = OOF_START

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls.frozen.astimezone(tz) if tz is not None else cls.frozen.replace(tzinfo=None)


def _active_at(moment: datetime, monkeypatch: pytest.MonkeyPatch) -> bool:
    _FrozenDatetime.frozen = moment
    monkeypatch.setattr(oof, "datetime", _FrozenDatetime)
    settings = OofSettings(state=OofState.SCHEDULED, start_utc=OOF_START, end_utc=OOF_END)
    return oof._oof_active(settings)


@pytest.mark.parametrize(
    ("moment", "active"),
    [
        (datetime(2026, 10, 24, 15, 59, 59, tzinfo=UTC), False),  # a second before 17:00 BST
        (datetime(2026, 10, 24, 16, 0, 0, tzinfo=UTC), True),  # the window opens, inclusive
        (datetime(2026, 10, 25, 0, 30, tzinfo=UTC), True),  # 01:30 BST, the first 01:30
        (datetime(2026, 10, 25, 1, 30, tzinfo=UTC), True),  # 01:30 GMT, the second 01:30
        (datetime(2026, 10, 26, 8, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 10, 26, 9, 0, 0, tzinfo=UTC), False),  # 09:00 GMT: closed, exclusive
    ],
)
def test_a_schedule_across_the_clock_change_opens_and_closes_on_its_instants(
    moment: datetime, active: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _active_at(moment, monkeypatch) is active


@pytest.mark.parametrize("parse", [_parse_xs_datetime, _parse_wire_datetime])
@pytest.mark.parametrize(
    ("written", "instant"),
    [
        ("2026-10-24T16:00:00Z", OOF_START),
        ("2026-10-24T17:00:00+01:00", OOF_START),  # the London BST spelling of the same instant
        ("2026-10-24T12:00:00-04:00", OOF_START),  # ... and the New York EDT one
        ("2026-10-26T09:00:00+00:00", OOF_END),  # London on GMT
        ("2026-10-26T04:00:00-05:00", OOF_END),  # New York on EST
        ("2026-10-26T09:00:00", OOF_END),  # no suffix: UTC, whatever the host's TZ
        ("2026-10-26T09:00:00.000Z", OOF_END),
    ],
)
def test_oof_times_read_as_the_same_utc_instants_however_they_are_written(
    parse, written: str, instant: datetime
) -> None:
    assert parse(written) == instant


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="no time.tzset (Windows)")
@pytest.mark.parametrize("host_tz", ["Europe/London", "America/New_York", "Pacific/Auckland"])
def test_oof_and_task_parsing_ignore_the_host_time_zone(
    host_tz: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", host_tz)
    time.tzset()
    try:
        assert _parse_xs_datetime("2026-10-26T09:00:00") == OOF_END
        assert _parse_wire_datetime("2026-10-25T01:30:00") == datetime(
            2026, 10, 25, 1, 30, tzinfo=UTC
        )
        assert eas_task_local_date("2026-10-24T23:00:00Z") == "2026-10-25T00:00:00.000Z"
        assert filter_cutoff(1, datetime(2026, 10, 25, 1, 30, tzinfo=UTC)) == datetime(
            2026, 10, 24, tzinfo=UTC
        )
    finally:
        monkeypatch.undo()
        time.tzset()


# --------------------------------------------------------------------------- #
# The mail sync window
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("filter_type", "now", "cutoff"),
    [
        # 1 day / 3 days / 1 week / 2 weeks / 1 month, floored to UTC midnight.
        (1, datetime(2026, 10, 25, 1, 30, tzinfo=UTC), datetime(2026, 10, 24, tzinfo=UTC)),
        (2, datetime(2026, 10, 25, 0, 30, tzinfo=UTC), datetime(2026, 10, 22, tzinfo=UTC)),
        (3, datetime(2026, 11, 1, 6, 0, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC)),
        (4, datetime(2026, 11, 1, 5, 59, 59, tzinfo=UTC), datetime(2026, 10, 18, tzinfo=UTC)),
        (5, datetime(2026, 11, 1, 6, 30, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC)),
    ],
)
def test_the_sync_window_is_whole_utc_days_whatever_the_clocks_did(
    filter_type: int, now: datetime, cutoff: datetime
) -> None:
    assert filter_cutoff(filter_type, now) == cutoff
