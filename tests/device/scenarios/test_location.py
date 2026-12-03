"""A single event with title, location, notes and alert reaches the other device.

Catalogue: Calendar, "Single event with title, location, notes, alert -> other device" ->
location visible on both. iOS 16.x keeps the location as the structured ``airsyncbase:Location``
(JSON under ``eas:Calendar:_location``) and EWS used to read and write only the scalar one, so an
iPhone-entered location was invisible on the Mac and a Mac edit of it was shadowed on the iPhone by
the stale structured DisplayName. There is one location now, whoever wrote it.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    SECOND_ADDRESS,
    World,
    delete_field,
    eas_text,
    mac_update_ok,
    meeting,
    set_field,
)

START, END = "20260727T090000Z", "20260727T100000Z"


def _located(
    subject: str = "Review", *, location: str = "Boardroom", street: str | None = None
) -> Element:
    """An iPhone event with the structured location, notes and an alert, plus (``street=``) another
    sub-field of the structured location."""
    data = meeting(subject, START, END, location=location, notes="Bring the numbers", reminder="15")
    holder = data.find("Location")
    if street is not None and holder is not None:
        holder.add(Element("AirSyncBase", "Street", text=street))
    return data


async def test_c02_an_iphone_event_shows_title_location_notes_and_alert_on_the_mac(
    world: World,
) -> None:
    await world.iphone.add("Calendar", _located())

    event = await world.mac.item("calendar", "Review")
    assert event.fields["Location"] == "Boardroom"  # was invisible: only the scalar was read
    assert event.fields["ReminderIsSet"] == "true"
    assert event.fields["ReminderMinutesBeforeStart"] == "15"
    assert "Bring the numbers" in event.fields["Body"]


async def test_c02_a_mac_event_shows_title_location_notes_and_alert_on_the_iphone(
    world: World,
) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Review</t:Subject>"
        '<t:Body BodyType="Text">Bring the numbers</t:Body>'
        "<t:ReminderIsSet>true</t:ReminderIsSet>"
        "<t:ReminderMinutesBeforeStart>15</t:ReminderMinutesBeforeStart>"
        "<t:Start>2026-07-27T09:00:00Z</t:Start><t:End>2026-07-27T10:00:00Z</t:End>"
        "<t:Location>Boardroom</t:Location>",
    )

    (phone,) = await world.iphone.sync("Calendar")
    assert phone.subject == "Review"
    assert eas_text(phone, "Location", "DisplayName") == "Boardroom"
    assert phone.get("Reminder") == "15"
    assert "Bring the numbers" in (eas_text(phone, "Body", "Data") or "")


async def test_c02_a_mac_edit_of_an_iphone_location_is_not_shadowed(world_ab: World) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Review",
            START,
            END,
            location="Boardroom",
            attendees=[SECOND_ADDRESS],
            notes="Bring the numbers",
        ),
    )
    event = await world_ab.mac.item("calendar", "Review")

    await mac_update_ok(
        world_ab.mac,
        event,
        set_field("calendar:Location", "<t:Location>Room 12</t:Location>", element="CalendarItem"),
        send="SendToAllAndSaveCopy",
    )

    (changed,) = (await world_ab.iphone.sync("Calendar")).changed
    assert changed.server_id == server_id
    assert eas_text(changed, "Location", "DisplayName") == "Room 12"  # not the stale "Boardroom"
    assert (await world_ab.mac.item("calendar", "Review")).fields["Location"] == "Room 12"
    # ... and so does the invitation the attendee gets.
    assert world_ab.inbox(SECOND_ADDRESS)[-1].line("LOCATION:") == "LOCATION:Room 12"


async def test_c02_a_mac_edit_keeps_the_other_parts_of_the_structured_location(
    world: World,
) -> None:
    await world.iphone.add("Calendar", _located(street="1 Main St"))
    event = await world.mac.item("calendar", "Review")

    await mac_update_ok(
        world.mac,
        event,
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert eas_text(changed, "Location", "DisplayName") == "Annex"
    assert eas_text(changed, "Location", "Street") == "1 Main St"


async def test_c02_clearing_the_location_on_the_mac_clears_it_on_the_iphone(world: World) -> None:
    await world.iphone.add("Calendar", _located(street="1 Main St"))
    event = await world.mac.item("calendar", "Review")

    await mac_update_ok(world.mac, event, delete_field("calendar:Location"))

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert eas_text(changed, "Location", "DisplayName") is None
    assert eas_text(changed, "Location", "Street") == "1 Main St"
    assert "Location" not in (await world.mac.item("calendar", "Review")).fields


async def test_c02_an_iphone_location_change_reaches_the_mac(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _located())
    await world.iphone.change("Calendar", server_id, _located(location="Cafe"))

    assert (await world.mac.item("calendar", "Review")).fields["Location"] == "Cafe"


async def test_c02_an_invitation_location_shows_on_both(world: World) -> None:
    """An inbound iMIP invitation stores the scalar location: the Mac reads it, the phone shows it
    as the DisplayName -- the fallback of the one resolution."""
    world.deliver_request(uid="u-1", summary="Offsite", location="Lisbon")
    (invite,) = await world.mac.items("calendar")
    assert invite.fields["Location"] == "Lisbon"
    (phone,) = (await world.iphone.sync("Calendar")).added
    assert eas_text(phone, "Location", "DisplayName") == "Lisbon"
