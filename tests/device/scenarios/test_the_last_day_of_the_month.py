"""An event "on the last day of every month" says "last" to the phone, whoever made it.

The server keeps that rule without a WeekOfMonth when the Mac or an invitation gives it, and with
one (5) when a phone does. [MS-ASCAL] 2.2.2.37.1 requires the element with Type 3 and 6, and with
all seven days it is what says WHICH day of the month is meant. The phone was sent the rule as it
was stored: an event, an invitation and a reminder on "a day of the month".
"""

from __future__ import annotations

import pytest

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import EasItem, World, recurring_event

LAST_DAY = (
    "<t:RelativeMonthlyRecurrence><t:Interval>1</t:Interval><t:DaysOfWeek>Day</t:DaysOfWeek>"
    "<t:DayOfWeekIndex>Last</t:DayOfWeekIndex></t:RelativeMonthlyRecurrence>"
)
NO_END = (
    "<t:NoEndRecurrence><t:StartDate>2026-07-31</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)


def _told(item: EasItem, *path: str) -> dict[str, str | None]:
    node: Element | None = item.data
    for tag in path:
        assert node is not None
        node = node.find(tag)
    assert node is not None
    return {child.tag: child.text for child in node.children}


def _says_the_last_day(rule: dict[str, str | None]) -> bool:
    return (rule.get("DayOfWeek"), rule.get("WeekOfMonth")) == ("127", "5")


async def test_an_event_made_on_the_mac(world: World) -> None:
    await world.mac_2013.create(
        "CalendarItem",
        "<t:Subject>Accounts</t:Subject>"
        "<t:Start>2026-07-31T09:00:00Z</t:Start><t:End>2026-07-31T10:00:00Z</t:End>"
        f"<t:Recurrence>{LAST_DAY}{NO_END}",
    )
    (event,) = (await world.iphone.sync("Calendar")).added
    assert _says_the_last_day(_told(event, "Recurrence"))


@pytest.mark.parametrize(
    "rule", ["FREQ=MONTHLY;BYMONTHDAY=-1", "FREQ=YEARLY;BYMONTH=7;BYMONTHDAY=-1"]
)
async def test_an_invitation_and_its_event(world: World, rule: str) -> None:
    world.deliver_request(uid="a1", start="20260731T090000Z", end="20260731T100000Z", rrule=rule)
    (request,) = (await world.iphone.sync("Inbox")).added
    assert _says_the_last_day(_told(request, "MeetingRequest", "Recurrences", "Recurrence"))
    (event,) = (await world.iphone.sync("Calendar")).added
    assert _says_the_last_day(_told(event, "Recurrence"))


async def test_a_reminder_made_on_the_mac(world: World) -> None:
    await world.mac_2013.create(
        "Task",
        "<t:Subject>Accounts</t:Subject><t:DueDate>2026-07-31T00:00:00Z</t:DueDate>"
        f"<t:Recurrence>{LAST_DAY}{NO_END}<t:StartDate>2026-07-31T00:00:00Z</t:StartDate>",
    )
    (task,) = (await world.iphone.sync("Tasks")).added
    assert _says_the_last_day(_told(task, "Recurrence"))


async def test_the_phones_next_edit_does_not_undo_the_single_days(world: World) -> None:
    """The phone sends the rule back as it was given it, now with the week: the same rule still."""
    await world.mac_2013.create(
        "CalendarItem",
        "<t:Subject>Accounts</t:Subject>"
        "<t:Start>2026-07-31T09:00:00Z</t:Start><t:End>2026-07-31T10:00:00Z</t:End>"
        f"<t:Recurrence>{LAST_DAY}{NO_END}",
    )
    (event,) = (await world.iphone.sync("Calendar")).added
    skipped = "2026-08-31T09:00:00.000Z"
    await world.iphone.delete("Calendar", event.server_id, instance_id=skipped)
    rule = {tag: text for tag, text in _told(event, "Recurrence").items() if text is not None}
    renamed = recurring_event(
        "Accounts and payroll", "20260731T090000Z", "20260731T100000Z", uid="x", recurrence=rule
    )
    await world.iphone.change("Calendar", event.server_id, renamed)
    (series,) = (await world.iphone.resync("Calendar")).added
    assert (series.subject, series.deleted_occurrences()) == ("Accounts and payroll", [skipped])
