"""Alerts: none / 15 min / custom, both directions ("Alert: None" sticks).

Catalogue: Calendar, "Alerts: none / 15 min / custom ... (\"Alert: None\" sticks)" -> Reminder
fields. The phone's alert is the EAS ``Reminder`` (minutes before start, absent = no alert); the
Mac's is ReminderIsSet + ReminderMinutesBeforeStart. Whatever one device chose, the other shows,
and "None" stays none through the other device's later edits.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    World,
    eas_fields,
    mac_update_ok,
    meeting,
    set_field,
)

START, END = "20260727T090000Z", "20260727T100000Z"


def _event(subject: str = "Standup", *, alert: str | None) -> Element:
    return meeting(subject, START, END, reminder=alert)


def _alert_none(subject: str = "Standup") -> Element:
    """The full item of an event whose Alert was just set to None, as a 16.x phone sends it: the
    Reminder element EMPTY ([MS-ASCAL] 2.2.2.38: "the client can send a request with an empty
    Reminder element" for no reminder). Now a Change that leaves an element out keeps it
    ([MS-ASCMD] 2.2.3.24), so leaving the Reminder out would not take the alert away."""
    data = _event(subject, alert=None)
    data.add(Element("Calendar", "Reminder"))
    return data


async def _mac_alert(world: World, subject: str = "Standup") -> tuple[str, str | None]:
    item = await world.mac.item("calendar", subject)
    return item.fields["ReminderIsSet"], item.fields.get("ReminderMinutesBeforeStart")


async def test_c11_iphone_alert_values_show_on_the_mac(world: World) -> None:
    for subject, alert, shown in (
        ("None", None, ("false", None)),
        ("Fifteen", "15", ("true", "15")),
        ("Custom", "90", ("true", "90")),
        ("AtStart", "0", ("true", "0")),
    ):
        await world.iphone.add("Calendar", _event(subject, alert=alert))
        assert await _mac_alert(world, subject) == shown, subject


async def test_c11_mac_alert_values_show_on_the_iphone(world: World) -> None:
    for subject, fields in (
        ("None", "<t:ReminderIsSet>false</t:ReminderIsSet>"),
        (
            "Thirty",
            "<t:ReminderIsSet>true</t:ReminderIsSet>"
            "<t:ReminderMinutesBeforeStart>30</t:ReminderMinutesBeforeStart>",
        ),
    ):
        await world.mac.create(
            "CalendarItem",
            f"<t:Subject>{subject}</t:Subject>{fields}"
            f"<t:Start>2026-07-27T09:00:00Z</t:Start><t:End>2026-07-27T10:00:00Z</t:End>",
        )
    added = {item.subject: item for item in await world.iphone.sync("Calendar")}
    assert "Reminder" not in eas_fields(added["None"])
    assert eas_fields(added["Thirty"])["Reminder"] == "30"


async def test_c11_alert_none_set_on_the_iphone_sticks(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _event(alert="15"))
    assert await _mac_alert(world) == ("true", "15")

    await world.iphone.change("Calendar", server_id, _alert_none())  # Alert: None
    assert await _mac_alert(world) == ("false", None)

    # An unrelated Mac edit does not bring an alert back.
    item = await world.mac.item("calendar", "Standup")
    await mac_update_ok(
        world.mac, item, set_field("item:Subject", "<t:Subject>Standup!</t:Subject>")
    )
    assert await _mac_alert(world, "Standup!") == ("false", None)
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert "Reminder" not in eas_fields(phone)


async def test_c11_alert_none_set_on_the_mac_sticks(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _event(alert="15"))
    item = await world.mac.item("calendar", "Standup")

    await mac_update_ok(
        world.mac,
        item,
        set_field(
            "item:ReminderIsSet", "<t:ReminderIsSet>false</t:ReminderIsSet>", element="CalendarItem"
        ),
    )
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert "Reminder" not in eas_fields(phone)
    # Off, and the minutes it had are kept for a later "on" (as Exchange keeps them; PD-13).
    assert await _mac_alert(world) == ("false", "15")

    # The phone re-sends the event without an alert (as it does on any edit): still none.
    await world.iphone.change("Calendar", server_id, _event("Standup", alert=None))
    assert await _mac_alert(world) == ("false", "15")


async def test_c11_a_custom_alert_changed_on_the_mac(world: World) -> None:
    await world.iphone.add("Calendar", _event(alert="15"))
    item = await world.mac.item("calendar", "Standup")

    await mac_update_ok(
        world.mac,
        item,
        set_field(
            "item:ReminderMinutesBeforeStart",
            "<t:ReminderMinutesBeforeStart>120</t:ReminderMinutesBeforeStart>",
            element="CalendarItem",
        ),
    )

    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert eas_fields(phone)["Reminder"] == "120"
