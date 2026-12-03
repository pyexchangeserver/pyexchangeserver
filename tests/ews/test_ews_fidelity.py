"""EWS <-> EAS field fidelity beyond the contact rows.

item:Categories on every item class, item:Sensitivity where the EAS class has one, the task
fields EAS has no tag for, t:IsResponseRequested, and the CreateItem side of the newly mapped
contact fields. Driven through the same two-device world the scenarios use.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.fieldmaps import (
    InvalidFieldValueError,
    eas_calendar_date,
    ews_calendar_date,
    location_changes,
)
from pyexchangeserver.meetings import LOCATION_KEY, SCALAR_LOCATION_KEY
from scenarios.devices import (
    World,
    delete_field,
    eas_fields,
    eas_strings,
    ews_entries,
    ews_strings,
    mac_update_ok,
    meeting,
    reminder,
    set_field,
    start_world,
)

CATEGORIES = "<t:Categories><t:String>Blue</t:String><t:String>Red</t:String></t:Categories>"
START, END = "20260727T090000Z", "20260727T100000Z"


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server") as ready:
        yield ready


# --------------------------------------------------------------------------- #
# Categories on every class
# --------------------------------------------------------------------------- #


async def test_categories_on_a_mail_message_round_trip_over_ews_and_eas(world: World) -> None:
    await world.deliver_mail("Hello")
    (inbox_item,) = await world.iphone.sync("Inbox")
    (mail,) = await world.mac.items("inbox")
    assert ews_strings(mail, "Categories") == []

    await mac_update_ok(
        world.mac, mail, set_field("item:Categories", CATEGORIES, element="Message")
    )

    (after,) = await world.mac.items("inbox")
    assert ews_strings(after, "Categories") == ["Blue", "Red"]
    (changed,) = (await world.iphone.sync("Inbox")).changed
    assert changed.server_id == inbox_item.server_id
    assert eas_strings(changed, "Categories") == ["Blue", "Red"]

    await mac_update_ok(world.mac, after, delete_field("item:Categories"))
    (cleared,) = await world.mac.items("inbox")
    assert ews_strings(cleared, "Categories") == []


async def test_categories_on_a_calendar_item_round_trip(world: World) -> None:
    server_id = await world.iphone.add("Calendar", meeting("Standup", START, END))
    assert ews_strings(await world.mac.item("calendar", "Standup"), "Categories") == []

    item = await world.mac.item("calendar", "Standup")
    await mac_update_ok(
        world.mac, item, set_field("item:Categories", CATEGORIES, element="CalendarItem")
    )

    assert ews_strings(await world.mac.item("calendar", "Standup"), "Categories") == [
        "Blue",
        "Red",
    ]
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert eas_strings(changed, "Categories") == ["Blue", "Red"]

    # The phone re-sends the event without categories: the Mac's tags stay; an empty one clears.
    await world.iphone.change("Calendar", server_id, meeting("Standup", START, END))
    assert ews_strings(await world.mac.item("calendar", "Standup"), "Categories") == [
        "Blue",
        "Red",
    ]
    empty = meeting("Standup", START, END)
    empty.add(Element("Calendar", "Categories"))
    await world.iphone.change("Calendar", server_id, empty)
    assert ews_strings(await world.mac.item("calendar", "Standup"), "Categories") == []


async def test_categories_on_a_contact_created_on_the_mac(world: World) -> None:
    await world.mac.create(
        "Contact", f"<t:GivenName>Grace</t:GivenName>{CATEGORIES}<t:Surname>Hopper</t:Surname>"
    )

    (phone,) = await world.iphone.sync("Contacts")
    assert eas_strings(phone, "Categories") == ["Blue", "Red"]
    (on_mac,) = await world.mac.items("contacts")
    assert ews_strings(on_mac, "Categories") == ["Blue", "Red"]


# --------------------------------------------------------------------------- #
# Sensitivity, IsResponseRequested
# --------------------------------------------------------------------------- #


async def test_sensitivity_of_an_appointment_and_a_task(world: World) -> None:
    private = meeting("Dentist", START, END)
    for sensitivity in private.children:
        if sensitivity.tag == "Sensitivity":
            sensitivity.text = "2"  # private
    await world.iphone.add("Calendar", private)
    event = await world.mac.item("calendar", "Dentist")
    assert event.fields["Sensitivity"] == "Private"

    await mac_update_ok(
        world.mac,
        event,
        set_field(
            "item:Sensitivity",
            "<t:Sensitivity>Confidential</t:Sensitivity>",
            element="CalendarItem",
        ),
    )
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert eas_fields(changed)["Sensitivity"] == "3"

    await world.iphone.add("Tasks", reminder("Call"))
    task = await world.mac.item("tasks", "Call")
    assert task.fields["Sensitivity"] == "Normal"  # none stored: every item has one
    await mac_update_ok(
        world.mac,
        task,
        set_field("item:Sensitivity", "<t:Sensitivity>Personal</t:Sensitivity>", element="Task"),
    )
    assert (await world.mac.item("tasks", "Call")).fields["Sensitivity"] == "Personal"
    (task_changed,) = (await world.iphone.sync("Tasks")).changed
    assert eas_fields(task_changed)["Sensitivity"] == "1"


async def test_is_response_requested_round_trip(world: World) -> None:
    quiet = meeting("FYI", START, END)
    quiet.add(Element("Calendar", "ResponseRequested", text="0"))
    await world.iphone.add("Calendar", quiet)
    event = await world.mac.item("calendar", "FYI")
    assert event.fields["IsResponseRequested"] == "false"

    await mac_update_ok(
        world.mac,
        event,
        set_field(
            "calendar:IsResponseRequested",
            "<t:IsResponseRequested>true</t:IsResponseRequested>",
            element="CalendarItem",
        ),
    )
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert eas_fields(changed)["ResponseRequested"] == "1"


# --------------------------------------------------------------------------- #
# Task fields EAS has no tag for
# --------------------------------------------------------------------------- #


async def test_ews_only_task_fields_round_trip_over_ews(world: World) -> None:
    await world.mac.create(
        "Task",
        "<t:Subject>Audit</t:Subject>"
        "<t:ActualWork>30</t:ActualWork><t:BillingInformation>PO-17</t:BillingInformation>"
        "<t:Companies><t:String>Acme</t:String><t:String>Initech</t:String></t:Companies>"
        "<t:Mileage>12 km</t:Mileage><t:TotalWork>90</t:TotalWork>",
    )

    task = await world.mac.item("tasks", "Audit")
    assert task.fields["ActualWork"] == "30" and task.fields["TotalWork"] == "90"
    assert task.fields["BillingInformation"] == "PO-17" and task.fields["Mileage"] == "12 km"
    assert ews_strings(task, "Companies") == ["Acme", "Initech"]

    await mac_update_ok(
        world.mac,
        task,
        set_field("task:ActualWork", "<t:ActualWork>45</t:ActualWork>", element="Task"),
        delete_field("task:Mileage"),
    )
    edited = await world.mac.item("tasks", "Audit")
    assert edited.fields["ActualWork"] == "45" and "Mileage" not in edited.fields

    # ... and the phone's later edit of the reminder does not touch them.
    (added,) = await world.iphone.sync("Tasks")
    await world.iphone.change("Tasks", added.server_id, reminder("Audit it"))
    again = await world.mac.item("tasks", "Audit it")
    assert again.fields["ActualWork"] == "45" and again.fields["BillingInformation"] == "PO-17"


# --------------------------------------------------------------------------- #
# CreateItem of the newly mapped contact fields
# --------------------------------------------------------------------------- #


async def test_create_contact_with_the_newly_mapped_fields(world: World) -> None:
    await world.mac.create(
        "Contact",
        "<t:FileAs>Hopper, Grace</t:FileAs><t:GivenName>Grace</t:GivenName>"
        "<t:Initials>GBMH</t:Initials><t:Nickname>Gracie</t:Nickname>"
        "<t:PhoneNumbers>"
        '<t:Entry Key="PrimaryPhone">1</t:Entry><t:Entry Key="OtherTelephone">2</t:Entry>'
        '<t:Entry Key="Mms">3</t:Entry>'  # a key the server does not serve: dropped, no error
        "</t:PhoneNumbers>"
        '<t:ImAddresses><t:Entry Key="ImAddress1">g@im.example</t:Entry></t:ImAddresses>'
        "<t:PostalAddressIndex>Home</t:PostalAddressIndex>"
        "<t:Profession>Admiral</t:Profession><t:SpouseName>Vincent</t:SpouseName>"
        "<t:Surname>Hopper</t:Surname>",
    )

    (card,) = await world.mac.items("contacts")
    assert ews_entries(card, "PhoneNumbers") == {"PrimaryPhone": "1", "OtherTelephone": "2"}
    assert ews_entries(card, "ImAddresses") == {"ImAddress1": "g@im.example"}
    assert card.fields["PostalAddressIndex"] == "Home"
    assert card.fields["Initials"] == "GBMH" and card.fields["SpouseName"] == "Vincent"


# --------------------------------------------------------------------------- #
# The calendar-date rule (Birthday / WeddingAnniversary)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("instant", "date"),
    [
        ("1990-05-17T00:00:00.000Z", "1990-05-17"),  # midnight UTC
        ("1990-05-16T23:00:00.000Z", "1990-05-17"),  # local midnight in UTC+1
        ("1990-05-16T22:00:00Z", "1990-05-17"),  # ... UTC+2
        ("1990-05-17T12:00:00Z", "1990-05-17"),  # a noon "floating date"
        ("1990-05-17T05:00:00Z", "1990-05-17"),  # local midnight in UTC-5
        ("19900517T000000Z", "1990-05-17"),  # the compact form
    ],
)
def test_calendar_date_rule(instant: str, date: str) -> None:
    assert ews_calendar_date(instant) == f"{date}T00:00:00Z"
    assert eas_calendar_date(instant) == f"{date}T00:00:00.000Z"


def test_a_bare_xs_date_is_a_calendar_date_on_write() -> None:
    assert eas_calendar_date("1990-05-17Z") == "1990-05-17T00:00:00.000Z"
    assert eas_calendar_date("1990-05-17") == "1990-05-17T00:00:00.000Z"


def test_calendar_date_tolerates_garbage_on_read_and_rejects_it_on_write() -> None:
    assert ews_calendar_date("not a date") is None
    with pytest.raises(InvalidFieldValueError):
        eas_calendar_date("not a date")


# --------------------------------------------------------------------------- #
# One location
# --------------------------------------------------------------------------- #


def test_a_location_write_moves_the_structured_display_name_and_keeps_the_rest() -> None:
    stored = json.dumps({"DisplayName": "Boardroom", "Street": "1 Main St"})

    changes = location_changes("Annex", stored)

    assert changes[SCALAR_LOCATION_KEY] == "Annex"
    assert json.loads(changes[LOCATION_KEY] or "") == {
        "DisplayName": "Annex",
        "Street": "1 Main St",
    }


def test_clearing_a_location_drops_the_display_name_and_the_row_when_nothing_is_left() -> None:
    kept = location_changes(None, json.dumps({"DisplayName": "Boardroom", "Street": "1 Main St"}))
    assert kept[SCALAR_LOCATION_KEY] is None
    assert json.loads(kept[LOCATION_KEY] or "") == {"Street": "1 Main St"}

    assert location_changes(None, json.dumps({"DisplayName": "Boardroom"})) == {
        SCALAR_LOCATION_KEY: None,
        LOCATION_KEY: None,
    }
    assert location_changes("Annex", "not json") == {
        SCALAR_LOCATION_KEY: "Annex",
        LOCATION_KEY: json.dumps({"DisplayName": "Annex"}),
    }
