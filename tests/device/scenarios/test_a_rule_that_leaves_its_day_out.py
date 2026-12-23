"""An invitation that says "every week" and not on which day: the day is the one it starts on.

Apple's calendars write a simple repeat so ("RRULE:FREQ=WEEKLY;INTERVAL=1"), as RFC 5545 section
3.3.10 allows. The phone was sent the rule as it was stored, without the day [MS-ASCAL] 2.2.2.37.1
requires; the Mac was told that the meeting repeats and not how; and the phone's next edit, which
sends the rule back with its day, was taken for another rule: the days deleted before were back.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import EasItem, World, recurring_event

START, END = "20260803T090000Z", "20260803T100000Z"  # a Monday
#: The rule, what a phone is told of it beyond the Type, the Mac's pattern and one of its days.
RULES = [
    ("FREQ=WEEKLY;INTERVAL=1", {"DayOfWeek": "2"}, "WeeklyRecurrence", "2026-08-17"),
    ("FREQ=MONTHLY", {"DayOfMonth": "3"}, "AbsoluteMonthlyRecurrence", "2026-09-03"),
    (
        "FREQ=YEARLY", {"DayOfMonth": "3", "MonthOfYear": "8"},
        "AbsoluteYearlyRecurrence", "2027-08-03",
    ),
]  # fmt: skip


def _rule(item: EasItem, *path: str) -> dict[str, str]:
    node: Element | None = item.data
    for tag in (*path, "Recurrence"):
        assert node is not None
        node = node.find(tag)
    assert node is not None
    return {child.tag: child.text or "" for child in node.children}


@pytest.mark.parametrize(("rule", "said", "pattern", "day"), RULES)
async def test_the_phone_and_the_mac_are_told_the_day(
    world: World, rule: str, said: dict[str, str], pattern: str, day: str
) -> None:
    world.deliver_request(uid="a1", summary="Club", start=START, end=END, rrule=rule)
    (request,) = (await world.iphone.sync("Inbox")).added
    (event,) = (await world.iphone.sync("Calendar")).added
    for told in (_rule(request, "MeetingRequest", "Recurrences"), _rule(event)):
        assert said.items() <= told.items()
    for folder in ("inbox", "calendar"):
        (item,) = await world.mac_2013.items(folder)
        (node,) = await world.mac_2013.ews.get_item(item.item_id)
        (recurrence,) = node.iter(f"{{{NS_T}}}Recurrence")
        assert [child.tag for child in recurrence] == [
            f"{{{NS_T}}}{pattern}",
            f"{{{NS_T}}}NoEndRecurrence",
        ]


@pytest.mark.parametrize(("rule", "said", "pattern", "day"), RULES)
async def test_an_edit_on_the_phone_keeps_the_deleted_day(
    world: World, rule: str, said: dict[str, str], pattern: str, day: str
) -> None:
    world.deliver_request(uid="a1", summary="Club", start=START, end=END, rrule=rule)
    (event,) = (await world.iphone.sync("Calendar")).added
    deleted = f"{day}T09:00:00.000Z"
    await world.iphone.delete("Calendar", event.server_id, instance_id=deleted)

    edited = recurring_event("Club", START, END, uid="a1", recurrence=_rule(event) | said)
    edited.add(Element("Calendar", "Reminder", text="45"))
    await world.iphone.change("Calendar", event.server_id, edited)

    (series,) = (await world.iphone.resync("Calendar")).added
    assert (series.get("Reminder"), series.deleted_occurrences()) == ("45", [deleted])
