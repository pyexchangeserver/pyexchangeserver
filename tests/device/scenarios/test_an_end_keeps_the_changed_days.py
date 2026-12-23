"""Giving a series an end keeps what was done to its single days, whoever made it, whoever ends it.

An iPhone says on which day its week begins (Monday in much of the world) in every weekly rule
it writes, and it writes "the last day of the month" with a WeekOfMonth. Webmail's form and the
Mac's requests say neither: webmail used to write its own setting for the first, and the Mac's rule
had none. "The first day of the month" is an iPhone's rule too, and day 1 in webmail. The server
took the difference for another pattern, whose occurrences have other names, and dropped every
change of a single day: deleted days were back and renamed ones as before, on every device, with no
message. Where the first day of the week does decide the dates (every second
weekend) the same edit moved the Sundays by a week, and a series that starts on none of its own days
moved altogether.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date

import pytest
from lxml import html
from sqlalchemy import select

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Item, session_scope
from scenarios.devices import (
    World,
    mac_availability,
    mac_delete_occurrence,
    mac_update_ok,
    occurrence_edit,
    recurring_event,
    response_code,
    set_field,
)

RULES: dict[str, dict[str, str]] = {
    "weekly, the week begins on Monday": {
        "Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "1",
    },
    "weekly, the week begins on Sunday": {
        "Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0",
    },
    "every second weekend": {
        "Type": "1", "Interval": "2", "DayOfWeek": "65", "FirstDayOfWeek": "1",
    },
    "every second Monday, from a Sunday on": {
        "Type": "1", "Interval": "2", "DayOfWeek": "2", "FirstDayOfWeek": "1",
    },
    "the last day of the month": {
        "Type": "3", "Interval": "1", "DayOfWeek": "127", "WeekOfMonth": "5",
    },
    "the first day of the month": {
        "Type": "3", "Interval": "1", "DayOfWeek": "127", "WeekOfMonth": "1",
    },
    "the second day of July": {
        "Type": "6", "Interval": "1", "DayOfWeek": "127", "WeekOfMonth": "2", "MonthOfYear": "7",
    },
}  # fmt: skip
#: Of each rule: the first day, the day that is renamed, the day that is deleted, the last day the
#: series is given, and the days that are then left.
DAYS: dict[str, tuple[str, str, str, str, list[str]]] = {
    "weekly, the week begins on Monday": (
        "2026-07-06", "2026-07-13", "2026-07-20", "2026-08-03",
        ["2026-07-06", "2026-07-13", "2026-07-27", "2026-08-03"],
    ),
    "weekly, the week begins on Sunday": (
        "2026-07-06", "2026-07-13", "2026-07-20", "2026-08-03",
        ["2026-07-06", "2026-07-13", "2026-07-27", "2026-08-03"],
    ),
    "every second weekend": (
        "2026-07-04", "2026-07-05", "2026-07-18", "2026-08-02",
        ["2026-07-04", "2026-07-05", "2026-07-19", "2026-08-01", "2026-08-02"],
    ),
    "every second Monday, from a Sunday on": (
        "2026-07-05", "2026-07-13", "2026-07-27", "2026-08-24",
        ["2026-07-13", "2026-08-10", "2026-08-24"],
    ),
    "the last day of the month": (
        "2026-07-31", "2026-08-31", "2026-09-30", "2026-11-30",
        ["2026-07-31", "2026-08-31", "2026-10-31", "2026-11-30"],
    ),
    "the first day of the month": (
        "2026-07-01", "2026-08-01", "2026-09-01", "2026-11-01",
        ["2026-07-01", "2026-08-01", "2026-10-01", "2026-11-01"],
    ),
    "the second day of July": (
        "2026-07-02", "2027-07-02", "2028-07-02", "2029-07-02",
        ["2026-07-02", "2027-07-02", "2029-07-02"],
    ),
}  # fmt: skip


async def _edited_in_webmail(world: World, **changed: str | tuple[str, ...]) -> None:
    """The edit form of the series as the server fills it in, sent back with ``changed`` fields."""
    assert world.browser is not None
    with session_scope(world.server.factory) as session:
        mid = session.scalar(select(Item.mid).where(Item.message_class == "IPM.Appointment"))
    page = html.fromstring(await (await world.browser.get(f"/calendar/event/{mid}/edit")).text())
    (form,) = [f for f in page.forms if f.xpath(".//*[@name='rep_ends']")]
    given = [
        (name, "custom" if name == "repeat" else value)
        for name, value in form.form_values()
        if name not in (*changed, "csrf_token")
    ]
    fields = [
        (name, value)
        for name, values in changed.items()
        for value in ((values,) if isinstance(values, str) else values)
    ]
    answer = await world.browser.post(f"/calendar/event/{mid}", [*given, *fields])
    assert answer.status == 303, (await answer.text())[:1000]


async def _ended_in_webmail(world: World, rule: str, last: str) -> None:
    """Webmail's form can keep "the last day of the month" but not end it: its owner says "every
    month on day 31", which gives the same days. So it is with the first."""
    said_anew = {}
    if RULES[rule]["Type"] != "1":
        unit = "year" if RULES[rule]["Type"] == "6" else "month"
        said_anew = {"rep_unit": unit, "rep_every": "1", "rep_month_mode": "date"}
    await _edited_in_webmail(world, rep_ends="until", rep_until=last, **said_anew)


async def _week_begins_on_monday_in_webmail(world: World) -> None:
    assert world.browser is not None
    regional = {"timezone": "Europe/London", "clock": "24", "week_start": "1"}
    assert (await world.browser.post("/settings/regional", regional)).status < 400


async def _ended_on_the_mac(world: World, rule: str, last: str) -> None:
    """The rule as the server says it, with an end: what the Mac can send back."""
    (series,) = await world.mac_2013.items("calendar")
    pattern = {
        "every second weekend": "<t:WeeklyRecurrence><t:Interval>2</t:Interval>"
        "<t:DaysOfWeek>Sunday Saturday</t:DaysOfWeek></t:WeeklyRecurrence>",
        "every second Monday, from a Sunday on": "<t:WeeklyRecurrence><t:Interval>2</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>",
        "the last day of the month": "<t:RelativeMonthlyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Day</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
        "</t:RelativeMonthlyRecurrence>",
        "the first day of the month": "<t:AbsoluteMonthlyRecurrence><t:Interval>1</t:Interval>"
        "<t:DayOfMonth>1</t:DayOfMonth></t:AbsoluteMonthlyRecurrence>",
        "the second day of July": "<t:AbsoluteYearlyRecurrence><t:DayOfMonth>2</t:DayOfMonth>"
        "<t:Month>July</t:Month></t:AbsoluteYearlyRecurrence>",
    }.get(
        rule,
        "<t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>",
    )
    first = DAYS[rule][0]
    end = (
        f"<t:EndDateRecurrence><t:StartDate>{first}</t:StartDate>"
        f"<t:EndDate>{last}</t:EndDate></t:EndDateRecurrence>"
    )
    recurrence = f"<t:Recurrence>{pattern}{end}</t:Recurrence>"
    await mac_update_ok(
        world.mac_2013,
        series,
        set_field("calendar:Recurrence", recurrence, element="CalendarItem"),
        send="SendToNone",
    )


CASES = [
    pytest.param(rule, ended, id=f"{rule}, {where}")
    for where, ended in (("webmail", _ended_in_webmail), ("the Mac", _ended_on_the_mac))
    for rule in RULES
]


@pytest.mark.parametrize(("rule", "ended"), CASES)
async def test_an_end_keeps_the_changed_and_the_deleted_day(
    web_world: World, rule: str, ended: Callable[[World, str, str], Awaitable[None]]
) -> None:
    world = web_world
    first, renamed, deleted, last, left = DAYS[rule]
    compact = first.replace("-", "")
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event(
            "Choir", f"{compact}T090000Z", f"{compact}T093000Z", uid="r1", recurrence=RULES[rule]
        ),
    )
    changed = f"{renamed}T09:00:00.000Z"
    await world.iphone.change("Calendar", server_id, occurrence_edit(changed, Subject="Concert"))
    await world.iphone.delete("Calendar", server_id, instance_id=f"{deleted}T09:00:00.000Z")

    await ended(world, rule, last)

    (series,) = (await world.iphone.resync("Calendar")).added
    assert series.deleted_occurrences() == [f"{deleted}T09:00:00.000Z"]
    assert (series.exception(changed) or {}).get("Subject") == "Concert"
    rows, _digits = await mac_availability(
        world.mac, world.address, "2026-07-01T00:00:00", "2026-08-12T00:00:00"
    )
    within = [day for day in left if date.fromisoformat(day) < date(2026, 8, 12)]
    assert [start[:10] for start, _end, _busy in rows] == within


async def test_webmails_own_setting_does_not_bring_a_deleted_day_back(web_world: World) -> None:
    """No iPhone in it: the series says nothing of the week, and the setting was changed since."""
    world = web_world
    await world.mac_2013.create(
        "CalendarItem",
        "<t:Subject>Choir</t:Subject>"
        "<t:Start>2026-07-06T09:00:00Z</t:Start><t:End>2026-07-06T09:30:00Z</t:End>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
        "<t:StartDate>2026-07-06</t:StartDate></t:NoEndRecurrence></t:Recurrence>",
    )
    (series,) = await world.mac_2013.items("calendar")
    assert response_code(await mac_delete_occurrence(world.mac_2013, series, 2)) == "NoError"
    await _week_begins_on_monday_in_webmail(world)

    await _ended_in_webmail(world, "weekly, the week begins on Sunday", "2026-08-03")

    (series,) = await world.mac_2013.items("calendar")
    assert series.deleted_occurrences() == ["2026-07-13T09:00:00Z"]


@pytest.mark.parametrize(
    ("every", "changed", "days"),
    [
        pytest.param("1", {"rep_every": "2"}, [4, 5, 18, 19], id="every second, not every"),
        pytest.param("2", {"rep_every": "3"}, [4, 5, 25, 26], id="every third, not second"),
        pytest.param("2", {"rep_days": ("5", "6", "0")}, [4, 5, 17, 18, 19, 31], id="Fridays too"),
    ],
)
async def test_a_weekend_rule_changed_in_webmail_is_counted_as_webmail_shows_the_week(
    web_world: World, every: str, changed: dict[str, str | tuple[str, ...]], days: list[int]
) -> None:
    """A series in weeks that begin on Sunday, and an owner who sees weeks from Monday on. A rule
    changed there falls on the weekends seen there: a Saturday and its Sunday."""
    world = web_world
    weekends = {"Type": "1", "Interval": every, "DayOfWeek": "65", "FirstDayOfWeek": "0"}
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Choir", "20260704T090000Z", "20260704T093000Z", uid="r1", recurrence=weekends
        ),
    )
    await _week_begins_on_monday_in_webmail(world)

    await _edited_in_webmail(world, **changed)

    rows, _digits = await mac_availability(
        world.mac, world.address, "2026-07-01T00:00:00", "2026-08-01T00:00:00"
    )
    assert [date.fromisoformat(start[:10]).day for start, _end, _busy in rows] == days


@pytest.mark.parametrize(
    ("days", "start", "told"),
    [
        pytest.param("1", "20260705", False, id="Sundays, from a Sunday on: the same days"),
        pytest.param("1", "20260704", True, id="Sundays, from a Saturday on: other days"),
        pytest.param("65", "20260704", True, id="Saturdays and Sundays: other days"),
    ],
)
async def test_the_guest_is_told_of_another_first_day_when_it_moves_a_date(
    world: World, days: str, start: str, told: bool
) -> None:
    """The organizer's phone saves the meeting again, now with a week that begins on Monday."""

    def meeting(first_day: str) -> Element:
        rule = {"Type": "1", "Interval": "2", "DayOfWeek": days, "FirstDayOfWeek": first_day}
        data = recurring_event(
            "Choir", f"{start}T090000Z", f"{start}T093000Z", uid="r1", recurrence=rule
        )
        data.children[:] = [child for child in data.children if child.tag != "UID"]
        guests = data.add(Element("Calendar", "Attendees"))
        guest = guests.add(Element("Calendar", "Attendee"))
        for tag, text in (("Email", "carol@remote.example"), ("Name", "Carol")):
            guest.add(Element("Calendar", tag, text=text))
        guest.add(Element("Calendar", "AttendeeType", text="1"))
        return data

    server_id = await world.iphone.add("Calendar", meeting("0"))
    await world.iphone.change("Calendar", server_id, meeting("1"))
    rules = [mail.line("RRULE:") for mail in world.relayed()]
    assert len(rules) == (2 if told else 1)
