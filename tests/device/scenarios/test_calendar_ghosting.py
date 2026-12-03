"""A calendar Change keeps what it does not mention, and the server owns the item's identity.

[MS-ASCMD] 2.2.3.24: "If an element specifying a calendar property is not present in the client
request, the calendar property will remain unchanged on the calendar item. This case does not
apply to protocol versions 2.5, 12.0, 12.1, 14.0, and 14.1"; [MS-ASCAL] (Sync command request):
"In protocol version 16.0 and 16.1, all top-level Calendar class elements are ghosted when they are
not present." The server used to replace the whole item, so a Change that sent only what was
edited wiped the attendees, the location and the alert. An element is now replaced when the Change
carries it and CLEARED by sending it empty ([MS-ASCAL] 2.2.2.38: a 16.x client sends an empty
``Reminder`` for "no alert").

Every Add also gets the server-owned fields it did not send: DtStamp, UID, the organizer (the
mailbox owner) and MeetingStatus 0.
"""

from __future__ import annotations

from collections.abc import Sequence

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import (
    World,
    eas_attendees,
    eas_fields,
    eas_text,
    event,
    meeting,
    occurrence_edit,
)

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"
#: The first Monday occurrence, as a 16.x phone names it.
MONDAY = "2026-07-27T09:00:00.000Z"


def _partial(**fields: str) -> Element:
    """A Change that carries only these Calendar leaves (a client sending what it edited)."""
    data = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        data.add(Element("Calendar", tag, text=value))
    return data


def _mailed(world: World, since: int = 0) -> list[tuple[str, str]]:
    """(method, recipient) of every iMIP message queued after the first ``since``, sorted."""
    return sorted((m.method, to) for m in world.relayed()[since:] for to in m.to)


def _planning(*, attendees: Sequence[str] = (GMAIL, PAT), weekly: bool = False) -> Element:
    return meeting(
        "Planning",
        START,
        END,
        attendees=attendees,
        location="Boardroom",
        notes="Agenda",
        reminder="15",
        weekly=weekly,
    )


# -- a partial Change keeps the rest -----------------------------------------------------------


async def test_f3_a_change_that_names_only_the_subject_keeps_everything_else(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())
    assert _mailed(world) == [("REQUEST", PAT), ("REQUEST", GMAIL)]
    sent = len(world.relayed())

    await world.iphone.change("Calendar", server_id, _partial(Subject="Planning v2"))

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.subject == "Planning v2"
    assert set(eas_attendees(phone)) == {GMAIL, PAT}  # was wiped by the full replace
    assert eas_text(phone, "Location", "DisplayName") == "Boardroom"
    assert phone.get("Reminder") == "15"
    assert eas_text(phone, "Body", "Data") == "Agenda"
    assert phone.get("StartTime") == START and phone.get("EndTime") == END

    mac = await world.mac.item("calendar", "Planning v2")
    assert mac.fields["Location"] == "Boardroom"
    assert mac.fields["ReminderMinutesBeforeStart"] == "15"

    # The attendees the Change did not mention are still the ones told: the retitle is mailed.
    assert _mailed(world, sent) == [("REQUEST", PAT), ("REQUEST", GMAIL)]


async def test_f3_a_change_to_a_field_attendees_cannot_see_mails_nobody(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())
    before = len(world.relayed())

    await world.iphone.change("Calendar", server_id, _partial(BusyStatus="1"))

    assert len(world.relayed()) == before
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.get("BusyStatus") == "1" and set(eas_attendees(phone)) == {GMAIL, PAT}


async def test_f3_a_partial_change_moves_the_meeting_and_keeps_its_guests(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())

    await world.iphone.change(
        "Calendar", server_id, _partial(StartTime="20260728T090000Z", EndTime="20260728T100000Z")
    )

    assert _mailed(world, 1) == [("REQUEST", PAT), ("REQUEST", GMAIL)]  # both guests are told
    update = world.relayed()[-1]
    assert "DTSTART:20260728T090000Z" in update.ical and "LOCATION:Boardroom" in update.ical


# -- sending an element empty clears it ------------------------------------------------------


async def test_f3_an_empty_reminder_is_no_alert(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning(attendees=[]))
    assert (await world.mac.item("calendar", "Planning")).fields["ReminderIsSet"] == "true"

    await world.iphone.change("Calendar", server_id, _partial(Reminder=""))

    mac = await world.mac.item("calendar", "Planning")
    assert mac.fields["ReminderIsSet"] == "false"
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert "Reminder" not in eas_fields(phone)
    assert eas_text(phone, "Location", "DisplayName") == "Boardroom"  # the rest is untouched


async def test_f3_an_empty_attendee_list_removes_the_guests(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())

    data = Element("AirSync", "ApplicationData")
    data.add(Element("Calendar", "Attendees"))
    await world.iphone.change("Calendar", server_id, data)

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert eas_attendees(phone) == {}
    assert _mailed(world, 1) == [("CANCEL", PAT), ("CANCEL", GMAIL)]  # whoever was dropped is told


async def test_f3_an_empty_location_clears_it(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning(attendees=[]))

    data = Element("AirSync", "ApplicationData")
    data.add(Element("AirSyncBase", "Location"))
    await world.iphone.change("Calendar", server_id, data)

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert eas_text(phone, "Location", "DisplayName") is None
    assert "Location" not in (await world.mac.item("calendar", "Planning")).fields
    assert phone.get("Reminder") == "15"  # not mentioned: kept


async def test_f3_an_empty_recurrence_stops_the_series(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning(attendees=[], weekly=True))
    assert (await world.mac.item("calendar", "Planning")).fields["IsRecurring"] == "true"

    data = Element("AirSync", "ApplicationData")
    data.add(Element("Calendar", "Recurrence"))
    await world.iphone.change("Calendar", server_id, data)

    assert (await world.mac.item("calendar", "Planning")).fields["IsRecurring"] == "false"
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.data is not None and phone.data.find("Recurrence") is None


async def test_f3_a_full_item_still_replaces_what_it_carries(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning())

    await world.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "Planning",
            START,
            END,
            attendees=[GMAIL],
            location="Cafe",
            reminder="30",
            notes="Other",
        ),
    )

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert set(eas_attendees(phone)) == {GMAIL}
    assert eas_text(phone, "Location", "DisplayName") == "Cafe"
    assert phone.get("Reminder") == "30" and eas_text(phone, "Body", "Data") == "Other"


# -- a recurring series keeps its exceptions through a partial Change ---------------------------


async def test_f3_a_retitle_of_a_series_keeps_its_occurrence_edits(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning(attendees=[], weekly=True))
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(MONDAY, Subject="Planning (moved room)")
    )

    await world.iphone.change("Calendar", server_id, _partial(Subject="Planning v2"))

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.subject == "Planning v2"
    exception = phone.exception(MONDAY)
    assert exception is not None and exception["Subject"] == "Planning (moved room)"
    assert phone.data is not None and phone.data.find("Recurrence") is not None


async def test_f3_moving_the_series_start_drops_the_occurrence_edits(world: World) -> None:
    server_id = await world.iphone.add("Calendar", _planning(attendees=[], weekly=True))
    await world.iphone.change("Calendar", server_id, occurrence_edit(MONDAY, Subject="One-off"))

    await world.iphone.change(
        "Calendar", server_id, _partial(StartTime="20260803T090000Z", EndTime="20260803T100000Z")
    )

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.exception(MONDAY) is None  # every InstanceId names a different start now
    assert phone.data is not None and phone.data.find("Recurrence") is not None


# -- the server owns the item's identity -------------------------------------------------------


async def test_f3_an_added_event_gets_the_server_owned_fields(world: World) -> None:
    await world.iphone.add("Calendar", meeting("Lunch", START, END))

    (phone,) = (await world.iphone.resync("Calendar")).added
    fields = eas_fields(phone)
    assert fields["DtStamp"].endswith("Z") and len(fields["DtStamp"]) == len("20260727T090000Z")
    assert fields["UID"]  # minted
    assert fields["OrganizerEmail"] == world.address  # the mailbox owner organizes what they add
    assert fields["MeetingStatus"] == "0"  # and it is not a meeting

    mac = await world.mac.item("calendar", "Lunch")
    assert mac.fields["UID"] == fields["UID"]
    assert mac.fields["IsMeeting"] == "false"


async def test_f3_what_the_phone_sent_is_kept(world: World) -> None:
    await world.iphone.add("Calendar", event("Dentist", START, END, uid="from-the-phone"))

    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.get("UID") == "from-the-phone"
    assert phone.get("MeetingStatus") == "0"


async def test_f3_a_stamped_event_still_becomes_a_meeting_when_it_gains_guests(
    world: World,
) -> None:
    server_id = await world.iphone.add("Calendar", meeting("Lunch", START, END))
    assert world.relayed() == []

    await world.iphone.change(
        "Calendar", server_id, meeting("Lunch", START, END, attendees=[GMAIL])
    )

    assert [m.method for m in world.relayed()] == ["REQUEST"]
    (phone,) = (await world.iphone.resync("Calendar")).added
    assert phone.get("MeetingStatus") == "1" and phone.get("OrganizerEmail") == world.address
    assert set(eas_attendees(phone)) == {GMAIL}
