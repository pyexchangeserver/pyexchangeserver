"""A calendar item whose reminder is off keeps its minutes, whatever order they were written in.

[MS-OXWSCORE] ReminderIsSet and ReminderMinutesBeforeStart are two fields: an item can have
``ReminderIsSet=false`` and 30 minutes, and turning the reminder on again arms it with them. The
server stores one value for both, so a request that carried the pair used to arm the alert (the
minutes won) or to forget the minutes (the flag won), depending on the order of its elements. The
iPhone's view of an item whose reminder is off has no ``Reminder`` at all ([MS-ASCAL] 2.2.2.38).
"""

from __future__ import annotations

import pytest

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    EwsItem,
    World,
    delete_field,
    eas_fields,
    mac_edit_occurrence,
    mac_occurrence,
    mac_update_ok,
    occurrence_edit,
    occurrence_item,
    recurring_event,
    set_field,
)

_TIMES = "<t:Start>2026-08-01T10:00:00Z</t:Start><t:End>2026-08-01T11:00:00Z</t:End>"
_IS_SET = "<t:ReminderIsSet>{}</t:ReminderIsSet>"
_MINUTES = "<t:ReminderMinutesBeforeStart>{}</t:ReminderMinutesBeforeStart>"


def _set(uri: str, value_xml: str) -> str:
    return set_field(uri, value_xml, element="CalendarItem")


def _is_set(value: str) -> str:
    return _set("item:ReminderIsSet", _IS_SET.format(value))


def _minutes(value: str) -> str:
    return _set("item:ReminderMinutesBeforeStart", _MINUTES.format(value))


@pytest.mark.parametrize("minutes_first", [False, True])
async def test_a_created_item_with_its_reminder_off_stays_off(
    world: World, minutes_first: bool
) -> None:
    pair = [_IS_SET.format("false"), _MINUTES.format("30")]
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject>"
        + "".join(reversed(pair) if minutes_first else pair)
        + _TIMES,
    )

    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["ReminderIsSet"] == "false"
    assert event.fields["ReminderMinutesBeforeStart"] == "30"
    assert "ReminderDueBy" not in event.fields
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert "Reminder" not in eas_fields(phone)


@pytest.mark.parametrize("minutes_first", [False, True])
async def test_an_update_that_turns_the_reminder_off_with_minutes_leaves_it_off(
    world: World, minutes_first: bool
) -> None:
    await world.mac.create("CalendarItem", "<t:Subject>Dentist</t:Subject>" + _TIMES)
    event = await world.mac.item("calendar", "Dentist")
    pair = [_is_set("false"), _minutes("30")]

    await mac_update_ok(world.mac, event, *(reversed(pair) if minutes_first else pair))

    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["ReminderIsSet"] == "false"
    assert event.fields["ReminderMinutesBeforeStart"] == "30"
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert "Reminder" not in eas_fields(phone)


async def test_turning_a_reminder_off_and_on_again_keeps_its_minutes(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject>" + _IS_SET.format("true") + _MINUTES.format("45") + _TIMES,
    )
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert eas_fields(phone)["Reminder"] == "45"

    await mac_update_ok(world.mac, await world.mac.item("calendar", "Dentist"), _is_set("false"))
    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["ReminderIsSet"] == "false"
    assert event.fields["ReminderMinutesBeforeStart"] == "45"
    (off,) = (await world.iphone.sync("Calendar")).changed
    assert "Reminder" not in eas_fields(off)

    await mac_update_ok(world.mac, event, _is_set("true"))
    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["ReminderIsSet"] == "true"
    assert event.fields["ReminderMinutesBeforeStart"] == "45"
    (on,) = (await world.iphone.sync("Calendar")).changed
    assert eas_fields(on)["Reminder"] == "45"


async def test_minutes_alone_arm_the_reminder_but_a_stated_off_keeps_it_off(
    world: World,
) -> None:
    await world.mac.create(
        "CalendarItem", "<t:Subject>Dentist</t:Subject>" + _MINUTES.format("20") + _TIMES
    )
    assert (await world.mac.item("calendar", "Dentist")).fields["ReminderIsSet"] == "true"
    await world.mac.create(
        "CalendarItem", "<t:Subject>Plain</t:Subject>" + _IS_SET.format("false") + _TIMES
    )

    await mac_update_ok(world.mac, await world.mac.item("calendar", "Plain"), _minutes("10"))

    plain = await world.mac.item("calendar", "Plain")
    assert plain.fields["ReminderIsSet"] == "true"
    assert plain.fields["ReminderMinutesBeforeStart"] == "10"
    await mac_update_ok(world.mac, plain, _minutes("5"), _is_set("false"))
    off = await world.mac.item("calendar", "Plain")
    assert off.fields["ReminderIsSet"] == "false"
    assert off.fields["ReminderMinutesBeforeStart"] == "5"


async def test_deleting_the_reminder_clears_the_minutes_too(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject>" + _IS_SET.format("false") + _MINUTES.format("30") + _TIMES,
    )

    await mac_update_ok(
        world.mac,
        await world.mac.item("calendar", "Dentist"),
        delete_field("item:ReminderIsSet"),
    )

    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["ReminderIsSet"] == "false"
    assert "ReminderMinutesBeforeStart" not in event.fields


# --- one occurrence of a series (PD-13 per occurrence) ----------------------------------------- #

_WEEKLY = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}  # Mondays
_SECOND = "2026-07-20T09:00:00.000Z"  # the 2nd Monday's InstanceId; the Mac's InstanceIndex is 2
_SECOND_KEY = "20260720T090000Z"


async def _series_at_15(world: World) -> EwsItem:
    """A weekly series whose reminder is 15 minutes, on the iPhone and the Mac."""
    data = recurring_event(
        "Standup",
        "20260713T090000Z",
        "20260713T093000Z",
        uid="rem-off-series",
        recurrence=_WEEKLY,
    )
    data.add(Element("Calendar", "Reminder", text="15"))
    await world.iphone.add("Calendar", data)
    await world.iphone.resync("Calendar")
    return await world.mac.item("calendar", "Standup")


async def _occurrence(world: World, series: EwsItem, index: int) -> tuple[str, str | None]:
    fields = occurrence_item(await mac_occurrence(world.mac, series, index)).fields
    return fields["ReminderIsSet"], fields.get("ReminderMinutesBeforeStart")


async def _edit_second(world: World, series: EwsItem, *updates: str) -> None:
    message = await mac_edit_occurrence(world.mac, series, 2, *updates)
    assert message.get("ResponseClass") == "Success"


async def _exception_on_the_phone(world: World) -> dict[str, str] | None:
    (phone,) = (await world.iphone.resync("Calendar")).added
    exception = phone.exception(_SECOND)
    assert phone.get("Reminder") == "15"  # the series keeps its alert whatever an occurrence does
    return exception


async def test_an_occurrence_whose_reminder_is_turned_off_stays_off_and_keeps_its_minutes(
    world: World,
) -> None:
    series = await _series_at_15(world)
    await _edit_second(world, series, _is_set("true"), _minutes("30"))
    assert await _occurrence(world, series, 2) == ("true", "30")

    await _edit_second(world, series, _is_set("false"))

    assert await _occurrence(world, series, 2) == ("false", "30")
    # The series and the occurrences around it are untouched.
    assert await _occurrence(world, series, 1) == ("true", "15")
    assert await _occurrence(world, series, 3) == ("true", "15")
    assert (await world.mac.item("calendar", "Standup")).fields["ReminderIsSet"] == "true"
    # The iPhone is told "no alert" for that occurrence: an empty Reminder, and never the kept 30.
    exception = await _exception_on_the_phone(world)
    assert exception is not None and exception["Reminder"] == ""
    assert "ReminderKept" not in exception

    await _edit_second(world, series, _is_set("true"))  # turning it on restores its own minutes
    assert await _occurrence(world, series, 2) == ("true", "30")
    assert await _occurrence(world, series, 3) == ("true", "15")


async def test_an_occurrence_with_no_minutes_of_its_own_turns_on_again_at_the_series(
    world: World,
) -> None:
    series = await _series_at_15(world)
    await _edit_second(world, series, _is_set("false"))
    assert await _occurrence(world, series, 2) == ("false", "15")
    assert await _occurrence(world, series, 1) == ("true", "15")

    await _edit_second(world, series, _is_set("true"))

    assert await _occurrence(world, series, 2) == ("true", "15")


@pytest.mark.parametrize("minutes_first", [False, True])
async def test_one_update_of_an_occurrence_with_the_flag_and_minutes_is_order_free(
    world: World, minutes_first: bool
) -> None:
    series = await _series_at_15(world)
    pair = [_is_set("false"), _minutes("30")]

    await _edit_second(world, series, *(reversed(pair) if minutes_first else pair))

    assert await _occurrence(world, series, 2) == ("false", "30")
    assert await _occurrence(world, series, 3) == ("true", "15")
    exception = await _exception_on_the_phone(world)
    assert exception is not None and exception["Reminder"] == ""
    await _edit_second(world, series, _is_set("true"))
    assert await _occurrence(world, series, 2) == ("true", "30")


async def test_the_iphone_turns_an_occurrences_alert_off_and_on_again(world: World) -> None:
    series = await _series_at_15(world)
    (phone,) = (await world.iphone.resync("Calendar")).added

    await world.iphone.change("Calendar", phone.server_id, occurrence_edit(_SECOND, Reminder=""))

    assert await _occurrence(world, series, 2) == ("false", "15")
    assert await _occurrence(world, series, 1) == ("true", "15")
    exception = await _exception_on_the_phone(world)
    assert exception is not None and exception["Reminder"] == ""

    (phone,) = (await world.iphone.resync("Calendar")).added
    await world.iphone.change("Calendar", phone.server_id, occurrence_edit(_SECOND, Reminder="20"))
    assert await _occurrence(world, series, 2) == ("true", "20")
    assert await _occurrence(world, series, 3) == ("true", "15")
    exception = await _exception_on_the_phone(world)
    assert exception is not None and exception["Reminder"] == "20"


_UNRELATED = {
    "subject": set_field("item:Subject", "<t:Subject>Standup!</t:Subject>", element="CalendarItem"),
    "start": set_field(
        "calendar:Start", "<t:Start>2026-07-20T10:00:00Z</t:Start>", element="CalendarItem"
    ),
    "location": set_field(
        "calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"
    ),
}


@pytest.mark.parametrize("edit", list(_UNRELATED))
async def test_an_unrelated_edit_of_an_occurrence_keeps_its_off_alert_and_its_minutes(
    world: World, edit: str
) -> None:
    """An occurrence whose alert is off with 30 minutes of its own: a subject, a start (the
    occurrence moves, its entry stays) or a location edit says nothing about the reminder, so it
    stays off and still turns on at 30, while the series and the other occurrences keep 15 and the
    phone is still told "no alert" (the empty Reminder), never the kept 30."""
    series = await _series_at_15(world)
    await _edit_second(world, series, _is_set("true"), _minutes("30"))
    await _edit_second(world, series, _is_set("false"))
    assert await _occurrence(world, series, 2) == ("false", "30")

    await _edit_second(world, series, _UNRELATED[edit])

    assert await _occurrence(world, series, 2) == ("false", "30")
    assert await _occurrence(world, series, 1) == ("true", "15")
    assert await _occurrence(world, series, 3) == ("true", "15")
    assert (await world.mac.item("calendar", "Standup")).fields["ReminderIsSet"] == "true"
    exception = await _exception_on_the_phone(world)
    assert exception is not None and exception["Reminder"] == ""
    assert "ReminderKept" not in exception

    await _edit_second(world, series, _is_set("true"))  # no minutes stated: its own 30 returns
    assert await _occurrence(world, series, 2) == ("true", "30")
    assert await _occurrence(world, series, 3) == ("true", "15")


async def test_an_edit_that_gives_an_occurrence_other_minutes_replaces_its_kept_ones(
    world: World,
) -> None:
    series = await _series_at_15(world)
    await _edit_second(world, series, _is_set("true"), _minutes("30"))
    await _edit_second(world, series, _is_set("false"))

    await _edit_second(world, series, _minutes("45"))  # states minutes: it is on again, at 45

    assert await _occurrence(world, series, 2) == ("true", "45")
    await _edit_second(world, series, _is_set("false"))
    await _edit_second(world, series, _is_set("true"))
    assert await _occurrence(world, series, 2) == ("true", "45")  # and 30 is gone for good
