"""An Outlook.com / Google invitation arrives with its guests on both devices.

Catalogue: Calendar, "Attendee: external invite -> Inbox + tentative event". The attendee's calendar
copy used to have a title taken from the mail Subject ("Invitation: Standup @ Tue Oct 20, 2026 11am
..."), no guest list, a bare organizer address and no alert; both protocols read the same stored
item, so the iPhone and the Mac showed the same poor copy. Now the copy carries what the
invitation says ([MS-OXCICAL] 2.1.3.1.1.20.x): SUMMARY as its title, DESCRIPTION as its notes, every
ATTENDEE with its CN and role, the ORGANIZER's CN, the VALARM as the reminder and CLASS as the
sensitivity. The shapes are in ``tests/support/imip_shapes.py``.
"""

from __future__ import annotations

from imip_shapes import GOOGLE_ORGANIZER, OUTLOOK_ORGANIZER, deliver_raw, google_mail, outlook_mail
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import EasItem, EwsItem, World, eas_text

UNKNOWN_ACCEPTED = "3"


def _deliver(world: World, raw: bytes) -> None:
    deliver_raw(world.server.factory, world.address, raw)


def _eas_guests(event: EasItem) -> dict[str, tuple[str | None, str | None, str | None]]:
    """address -> (Name, AttendeeType, AttendeeStatus) as the phone gets the Attendees."""
    holder = event.data.find("Attendees") if event.data is not None else None
    people: dict[str, tuple[str | None, str | None, str | None]] = {}
    for person in holder.children if holder is not None else []:
        fields = {child.tag: child.text for child in person.children}
        people[fields["Email"] or ""] = (
            fields.get("Name"),
            fields.get("AttendeeType"),
            fields.get("AttendeeStatus"),
        )
    return people


def _ews_guests(item: EwsItem) -> dict[str, dict[str, str]]:
    """list name -> address -> Name, as the Mac gets the attendee lists."""
    lists: dict[str, dict[str, str]] = {}
    for name in ("RequiredAttendees", "OptionalAttendees", "Resources"):
        holder = item.node.find(f"{{{NS_T}}}{name}")
        if holder is None:
            continue
        lists[name] = {
            a.findtext(f"{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress") or "": a.findtext(
                f"{{{NS_T}}}Mailbox/{{{NS_T}}}Name"
            )
            or ""
            for a in holder
        }
    return lists


async def test_c16_a_google_invite_shows_its_guests_title_and_alert_on_the_iphone(
    world: World,
) -> None:
    _deliver(
        world,
        google_mail(
            world.address,
            summary="Standup",
            uid="c16-google",
            attendees=[(world.address, "Pyx Attendee")],
            optional=[("opal@x.example", "Opal Optional")],
            rooms=[("room4@resource.example", "HQ Room 4")],
            privacy="PRIVATE",
            alarm="-PT30M",
        ),
    )
    (event,) = await world.iphone.sync("Calendar")

    assert event.subject == "Standup"  # not "Invitation: Standup @ Tue Oct 20, 2026 11am ..."
    assert event.get("OrganizerName") == "Gus Google"
    assert event.get("OrganizerEmail") == GOOGLE_ORGANIZER
    assert event.get("Reminder") == "30"
    assert event.get("Sensitivity") == "2"
    assert event.data is not None
    # the description is the notes, not Google's card
    assert "Join: https://meet.google.example" in (eas_text(event, "Body", "Data") or "")
    guests = _eas_guests(event)
    assert guests["opal@x.example"] == ("Opal Optional", "2", None)
    assert guests["room4@resource.example"][1] == "3"  # a room is a resource
    assert guests[world.address][:2] == ("Pyx Attendee", "1")
    assert guests[GOOGLE_ORGANIZER][0] == "Gus Google"
    assert guests[GOOGLE_ORGANIZER][2] == UNKNOWN_ACCEPTED  # Google lists the organizer, accepted


async def test_c16_the_same_invite_shows_the_same_on_the_mac(world: World) -> None:
    _deliver(
        world,
        google_mail(
            world.address,
            summary="Standup",
            uid="c16-google-mac",
            attendees=[(world.address, "Pyx Attendee")],
            optional=[("opal@x.example", "Opal Optional")],
            rooms=[("room4@resource.example", "HQ Room 4")],
            privacy="PRIVATE",
            alarm="-PT30M",
        ),
    )
    appointment = await world.mac.item("calendar", "Standup")

    organizer = appointment.node.find(f"{{{NS_T}}}Organizer/{{{NS_T}}}Mailbox")
    assert organizer is not None
    assert organizer.findtext(f"{{{NS_T}}}Name") == "Gus Google"
    assert organizer.findtext(f"{{{NS_T}}}EmailAddress") == GOOGLE_ORGANIZER
    guests = _ews_guests(appointment)
    assert guests["RequiredAttendees"][world.address] == "Pyx Attendee"
    assert guests["OptionalAttendees"] == {"opal@x.example": "Opal Optional"}
    assert guests["Resources"] == {"room4@resource.example": "HQ Room 4"}
    assert appointment.fields["ReminderIsSet"] == "true"
    assert appointment.fields["ReminderMinutesBeforeStart"] == "30"
    assert appointment.fields["Sensitivity"] == "Private"


async def test_c16_an_outlook_com_invite_has_its_alert_and_keeps_its_rich_notes(
    world: World,
) -> None:
    _deliver(world, outlook_mail(world.address, uid="c16-outlook", summary="Roadmap review"))
    (event,) = await world.iphone.sync("Calendar")

    assert event.subject == "Roadmap review"
    assert event.get("OrganizerName") == "Olivia Outlook"
    assert event.get("OrganizerEmail") == OUTLOOK_ORGANIZER
    assert event.get("Reminder") == "15"
    assert event.get("Sensitivity") == "0"
    assert _eas_guests(event) == {world.address: (world.address, "1", None)}
    # the mail's own body (the Teams block), not a notification: it is the appointment body
    text = eas_text(event, "Body", "Data") or ""
    assert "Agenda: roadmap review." in text and "join the meeting" in text


async def test_c16_accepting_keeps_the_guests_the_alert_and_the_title(world: World) -> None:
    _deliver(
        world,
        google_mail(world.address, summary="Standup", uid="c16-accept", alarm="-PT30M"),
    )
    (request,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")
    answer = await world.iphone.respond(request.server_id, 1)
    assert answer["Status"] == "1" and answer["CalendarId"] == event.server_id

    await world.iphone.sync("Calendar")
    (accepted,) = world.iphone.view("Calendar")
    assert accepted.subject == "Standup" and accepted.get("Reminder") == "30"
    assert accepted.get("ResponseType") == "3"
    assert _eas_guests(accepted)[GOOGLE_ORGANIZER][0] == "Gus Google"
    # and the REPLY the organizer reads is titled "Accepted: Standup", naming the organizer back
    (reply,) = world.relayed()
    assert reply.subject == "Accepted: Standup"
    assert reply.line("SUMMARY:") == "SUMMARY:Standup"
    assert reply.line("ORGANIZER") == f"ORGANIZER;CN=Gus Google:mailto:{GOOGLE_ORGANIZER}"
