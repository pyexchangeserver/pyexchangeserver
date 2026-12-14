"""A calendar item whose reminder is off keeps its minutes, whatever order they were written in.

[MS-OXWSCORE] ReminderIsSet and ReminderMinutesBeforeStart are two fields: an item can have
``ReminderIsSet=false`` and 30 minutes, and turning the reminder on again arms it with them. The
server stores one value for both, so a request that carried the pair used to arm the alert (the
minutes won) or to forget the minutes (the flag won), depending on the order of its elements. The
iPhone's view of an item whose reminder is off has no ``Reminder`` at all ([MS-ASCAL] 2.2.2.38).
"""

from __future__ import annotations

import pytest

from scenarios.devices import (
    World,
    delete_field,
    eas_fields,
    mac_update_ok,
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
