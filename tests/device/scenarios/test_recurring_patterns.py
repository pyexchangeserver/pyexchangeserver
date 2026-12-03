"""Recurring events: every pattern, every way of ending, both directions.

Catalogue: Calendar, "Recurring: daily, weekly (several weekdays), monthly by date + by weekday,
yearly; end never / on date / after N" -> "same occurrences on both".

* iPhone -> Mac: the phone's EAS Recurrence reaches the Mac as the matching EWS pattern and
  range, and the Mac can address the occurrences (``OccurrenceItemId`` + ``InstanceIndex``) and
  see where the series ends (``LastOccurrence``). The oracle is the hand-written date list of each
  row -- not the server's own expansion.
* Mac -> iPhone: the pattern the Mac writes reaches the phone as the matching EAS Recurrence --
  including the end-date edge, a series that ends ON a date keeps that day's occurrence.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    World,
    mac_occurrence,
    occurrence_infos,
    occurrence_item,
    recurrence_of,
    recurring_event,
)
from scenarios.test_time_zones import LONDON_MEETING_TIME_ZONE

LONDON_BLOB = encode_timezone("Europe/London", year=2026)


@dataclass(frozen=True)
class Row:
    """One catalogue pattern: what the phone sends, what the Mac must see, the dates it means."""

    name: str
    start: str  # compact UTC of the first occurrence
    recurrence: dict[str, str]
    pattern: str  # the EWS pattern element
    range_element: str  # NumberedRecurrence / EndDateRecurrence / NoEndRecurrence
    #: UTC dates (YYYY-MM-DD) of the first occurrences, by InstanceIndex 1..n.
    dates: tuple[str, ...]
    #: The last occurrence's date for a series that ends, else None.
    last: str | None = None


ROWS = [
    Row(
        "daily-every-2-days-4-times",
        "20260713T090000Z",
        {"Type": "0", "Interval": "2", "Occurrences": "4"},
        "DailyRecurrence",
        "NumberedRecurrence",
        ("2026-07-13", "2026-07-15", "2026-07-17", "2026-07-19"),
        last="2026-07-19",
    ),
    Row(
        "weekly-mon-wed-fri-until-a-date",
        "20260713T090000Z",
        {
            "Type": "1",
            "Interval": "1",
            "DayOfWeek": "42",  # Monday | Wednesday | Friday
            "FirstDayOfWeek": "0",
            "Until": "20260724T235959Z",
        },
        "WeeklyRecurrence",
        "EndDateRecurrence",
        ("2026-07-13", "2026-07-15", "2026-07-17", "2026-07-20", "2026-07-22", "2026-07-24"),
        last="2026-07-24",
    ),
    Row(
        "monthly-on-the-31st-4-times",
        "20260731T090000Z",
        {"Type": "2", "Interval": "1", "DayOfMonth": "31", "Occurrences": "4"},
        "AbsoluteMonthlyRecurrence",
        "NumberedRecurrence",
        ("2026-07-31", "2026-08-31", "2026-09-30", "2026-10-31"),  # September has 30 days
        last="2026-10-31",
    ),
    Row(
        "monthly-second-tuesday-never-ends",
        "20260714T090000Z",
        {"Type": "3", "Interval": "1", "WeekOfMonth": "2", "DayOfWeek": "4"},
        "RelativeMonthlyRecurrence",
        "NoEndRecurrence",
        ("2026-07-14", "2026-08-11", "2026-09-08", "2026-10-13"),
    ),
    Row(
        "yearly-on-a-date-3-times",
        "20260713T090000Z",
        {"Type": "5", "Interval": "1", "MonthOfYear": "7", "DayOfMonth": "13", "Occurrences": "3"},
        "AbsoluteYearlyRecurrence",
        "NumberedRecurrence",
        ("2026-07-13", "2027-07-13", "2028-07-13"),
        last="2028-07-13",
    ),
    Row(
        "yearly-fourth-thursday-of-november-until-a-date",
        "20261126T090000Z",
        {
            "Type": "6",
            "Interval": "1",
            "WeekOfMonth": "4",
            "DayOfWeek": "16",
            "MonthOfYear": "11",
            "Until": "20281231T000000Z",
        },
        "RelativeYearlyRecurrence",
        "EndDateRecurrence",
        ("2026-11-26", "2027-11-25", "2028-11-23"),
        last="2028-11-23",
    ),
]


@pytest.mark.parametrize("row", ROWS, ids=[row.name for row in ROWS])
async def test_c06_pattern_from_the_iphone_is_the_same_series_on_the_mac(
    world: World, row: Row
) -> None:
    end = row.start[:9] + "100000Z"
    await world.iphone.add(
        "Calendar",
        recurring_event("Series", row.start, end, uid=f"c06-{row.name}", recurrence=row.recurrence),
    )

    series = await world.mac.item("calendar", "Series")

    recurrence = series.node.find(f"{{{NS_T}}}Recurrence")
    assert recurrence is not None
    assert [child.tag.rsplit("}", 1)[1] for child in recurrence] == [row.pattern, row.range_element]
    assert series.fields["CalendarItemType"] == "RecurringMaster"
    # The Mac can address every occurrence the row lists, and gets the date the row says.
    for index, date in enumerate(row.dates, start=1):
        occurrence = occurrence_item(await mac_occurrence(world.mac, series, index))
        assert occurrence.fields["OriginalStart"][:10] == date, (row.name, index)
        assert occurrence.fields["Start"][:10] == date
        assert occurrence.fields["CalendarItemType"] == "Occurrence"
    # ... and where the series ends (or that it does not).
    (first,) = occurrence_infos(series, "FirstOccurrence")
    assert first["OriginalStart"][:10] == row.dates[0]
    last = occurrence_infos(series, "LastOccurrence")
    assert [info["OriginalStart"][:10] for info in last] == ([row.last] if row.last else [])


MAC_ROWS = [
    # (name, EWS pattern + range, expected EAS Recurrence children, dates by InstanceIndex, last)
    (
        "daily-every-3-days-4-times",
        "<t:DailyRecurrence><t:Interval>3</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-07-13Z</t:StartDate>"
        "<t:NumberOfOccurrences>4</t:NumberOfOccurrences></t:NumberedRecurrence>",
        {"Type": "0", "Interval": "3", "Occurrences": "4"},
        ("2026-07-13", "2026-07-16", "2026-07-19", "2026-07-22"),
        "2026-07-22",
    ),
    (
        "weekly-mondays-until-31-aug",
        "<t:WeeklyRecurrence><t:Interval>1</t:Interval><t:DaysOfWeek>Monday</t:DaysOfWeek>"
        "</t:WeeklyRecurrence><t:EndDateRecurrence><t:StartDate>2026-07-13Z</t:StartDate>"
        "<t:EndDate>2026-08-31Z</t:EndDate></t:EndDateRecurrence>",
        {"Type": "1", "Interval": "1", "DayOfWeek": "2"},
        ("2026-07-13", "2026-07-20", "2026-07-27", "2026-08-03"),
        "2026-08-31",  # a Monday: the day the series ends ON still has its occurrence
    ),
    (
        "absolute-monthly-the-15th",
        "<t:AbsoluteMonthlyRecurrence><t:Interval>1</t:Interval><t:DayOfMonth>15</t:DayOfMonth>"
        "</t:AbsoluteMonthlyRecurrence><t:NoEndRecurrence><t:StartDate>2026-07-15Z</t:StartDate>"
        "</t:NoEndRecurrence>",
        {"Type": "2", "Interval": "1", "DayOfMonth": "15"},
        ("2026-07-15", "2026-08-15", "2026-09-15"),
        None,
    ),
    (
        "relative-monthly-second-tuesday",
        "<t:RelativeMonthlyRecurrence><t:Interval>1</t:Interval><t:DaysOfWeek>Tuesday</t:DaysOfWeek>"
        "<t:DayOfWeekIndex>Second</t:DayOfWeekIndex></t:RelativeMonthlyRecurrence>"
        "<t:NoEndRecurrence><t:StartDate>2026-07-14Z</t:StartDate></t:NoEndRecurrence>",
        {"Type": "3", "Interval": "1", "WeekOfMonth": "2", "DayOfWeek": "4"},
        ("2026-07-14", "2026-08-11", "2026-09-08"),
        None,
    ),
    (
        "absolute-yearly-13-july",
        "<t:AbsoluteYearlyRecurrence><t:DayOfMonth>13</t:DayOfMonth><t:Month>July</t:Month>"
        "</t:AbsoluteYearlyRecurrence><t:NumberedRecurrence><t:StartDate>2026-07-13Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence>",
        {"Type": "5", "MonthOfYear": "7", "DayOfMonth": "13", "Occurrences": "3"},
        ("2026-07-13", "2027-07-13", "2028-07-13"),
        "2028-07-13",
    ),
    (
        "relative-yearly-fourth-thursday-of-november",
        "<t:RelativeYearlyRecurrence><t:DaysOfWeek>Thursday</t:DaysOfWeek>"
        "<t:DayOfWeekIndex>Fourth</t:DayOfWeekIndex><t:Month>November</t:Month>"
        "</t:RelativeYearlyRecurrence><t:NoEndRecurrence>"
        "<t:StartDate>2026-11-26Z</t:StartDate></t:NoEndRecurrence>",
        {"Type": "6", "WeekOfMonth": "4", "DayOfWeek": "16", "MonthOfYear": "11"},
        ("2026-11-26", "2027-11-25", "2028-11-23"),
        None,
    ),
]


@pytest.mark.parametrize("row", MAC_ROWS, ids=[row[0] for row in MAC_ROWS])
async def test_c06_pattern_from_the_mac_is_the_same_series_on_the_iphone(
    world: World, row: tuple[str, str, dict[str, str], tuple[str, ...], str | None]
) -> None:
    name, recurrence_xml, expected, dates, last = row
    first = dates[0]
    start = f"{first}T09:00:00Z"
    await world.mac.create(
        "CalendarItem",
        f"<t:Subject>{name}</t:Subject><t:Start>{start}</t:Start>"
        f"<t:End>{first}T10:00:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>"
        f"<t:Recurrence>{recurrence_xml}</t:Recurrence>{LONDON_MEETING_TIME_ZONE}",
    )

    (event,) = await world.iphone.sync("Calendar")

    served = recurrence_of(event)
    assert served is not None
    assert {tag: served[tag] for tag in expected} == expected
    assert event.get("StartTime") == start.replace("-", "").replace(":", "")
    # The Mac reads its own series back the way it wrote it, with the same occurrences.
    series = await world.mac.item("calendar", name)
    for index, date in enumerate(dates, start=1):
        occurrence = occurrence_item(await mac_occurrence(world.mac, series, index))
        assert occurrence.fields["OriginalStart"][:10] == date, (name, index)
    ends = occurrence_infos(series, "LastOccurrence")
    assert [info["OriginalStart"][:10] for info in ends] == ([last] if last else [])


async def test_c06_series_that_ends_on_a_date_keeps_that_days_occurrence_on_the_iphone(
    world: World,
) -> None:
    """The end-date edge: an EWS EndDate is the LAST DAY of the series, so the phone's Until must
    not fall before that day's occurrence (Thursday 31 Dec 2026, 09:00 London)."""
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Thursdays</t:Subject><t:Start>2026-12-24T09:00:00Z</t:Start>"
        "<t:End>2026-12-24T10:00:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Thursday</t:DaysOfWeek></t:WeeklyRecurrence>"
        "<t:EndDateRecurrence><t:StartDate>2026-12-24Z</t:StartDate>"
        "<t:EndDate>2026-12-31Z</t:EndDate></t:EndDateRecurrence></t:Recurrence>"
        f"{LONDON_MEETING_TIME_ZONE}",
    )

    (event,) = await world.iphone.sync("Calendar")

    served = recurrence_of(event)
    assert served is not None
    until = served["Until"]
    assert until >= "20261231T090000Z", until  # not before the last occurrence it must show
    series = await world.mac.item("calendar", "Thursdays")
    (last,) = occurrence_infos(series, "LastOccurrence")
    assert last["OriginalStart"] == "2026-12-31T09:00:00Z"
    end = occurrence_infos(series, "FirstOccurrence")[0]["OriginalStart"]
    assert end == "2026-12-24T09:00:00Z"


async def test_c06_london_series_keeps_its_wall_clock_in_the_occurrences_the_mac_can_address(
    world: World,
) -> None:
    """The occurrences are expanded on the series' clock: 09:00 London is 08:00Z in BST and 09:00Z
    after the clocks go back on 25 October."""
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "London weekly",
            "20261012T080000Z",
            "20261012T090000Z",
            uid="c06-london",
            recurrence={"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"},
            timezone=LONDON_BLOB,
        ),
    )
    series = await world.mac.item("calendar", "London weekly")

    starts = [
        occurrence_item(await mac_occurrence(world.mac, series, index)).fields["Start"]
        for index in (1, 2, 3, 4)
    ]

    assert starts == [
        "2026-10-12T08:00:00Z",
        "2026-10-19T08:00:00Z",
        "2026-10-26T09:00:00Z",  # after the change: still 09:00 on the London clock
        "2026-11-02T09:00:00Z",
    ]
