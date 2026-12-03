"""A meeting saved without a send is still a meeting.

``CreateItem t:CalendarItem`` with attendees and ``SendMeetingInvitations="SendToNone"`` (or no
attribute), and an ``UpdateItem`` that gives a personal appointment attendees without a send
value, keep the guests -- "save the meeting, send it later". It used to keep them on the personal
appointment B2 stamps (MeetingStatus 0), which is self-contradictory: [MS-ASCAL] 2.2.2.29 says
MeetingStatus 0 is "an appointment, which has no attendees". [MS-OXWSMTGS]
CalendarItemCreateOrDeleteOperationType SendToNone is a MEETING whose request was not sent:
IsMeeting true, the owner the organizer, MeetingStatus 1 on the phone, and MeetingRequestWasSent
false ([MS-OXOCAL] 2.2.4.4 PidLidFInvited, "whether invitations have been sent"). The first send --
an UpdateItem with a send value, or a meeting-relevant Change from the phone -- invites everyone
(SEQUENCE 0, nobody is cancelled: none was told); a meeting nobody has been told about can go back
to being an appointment ([MS-OXOCAL] 3.1.4.2), one that has been sent cannot.
"""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.store import Item, session_scope
from scenarios.devices import (
    SECOND_ADDRESS,
    EwsItem,
    World,
    delete_field,
    eas_attendees,
    ews_attendees,
    mac_edit_occurrence,
    mac_update_ok,
    meeting,
    response_code,
    set_field,
)

GMAIL = "sam@gmail.example"
PAT = "pat@gmail.example"
SEND = "SendToAllAndSaveCopy"
START, END = "20260727T090000Z", "20260727T100000Z"


def _attendees(tag: str, *addresses: str) -> str:
    boxes = "".join(
        f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
        for a in addresses
    )
    return f"<t:{tag}>{boxes}</t:{tag}>"


def _set_required(*addresses: str) -> str:
    return set_field(
        "calendar:RequiredAttendees",
        _attendees("RequiredAttendees", *addresses),
        element="CalendarItem",
    )


async def _create(world: World, *required: str, send: str = "SendToNone") -> EwsItem:
    (message,) = await world.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=list(required),
        send_meeting_invitations=send,
    )
    assert message.get("ResponseClass") == "Success"
    return await world.mac.item("calendar", "Planning")


def _stored(world: World, subject: str = "Planning") -> dict[str, str]:
    with session_scope(world.server.factory) as session:
        item = session.scalar(
            select(Item).where(Item.message_class == "IPM.Appointment", Item.subject == subject)
        )
        assert item is not None
        return {p.prop_key: p.value_text or "" for p in item.properties}


def _organizer(item: EwsItem) -> str | None:
    return item.node.findtext(f"{{{NS_T}}}Organizer/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")


def _nothing_sent(world: World) -> bool:
    return world.relayed() == [] and world.inbox(SECOND_ADDRESS) == []


async def test_a_meeting_saved_with_sendtonone_is_a_meeting_nobody_was_sent(
    world_ab: World,
) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)

    assert created.fields["IsMeeting"] == "true"
    assert created.fields["IsCancelled"] == "false"
    assert created.fields["MeetingRequestWasSent"] == "false"
    assert created.fields["AppointmentState"] == "1"  # asfMeeting
    assert _organizer(created) == world_ab.address
    assert created.fields["UID"]
    assert created.fields["MyResponseType"] == "Organizer"
    assert ews_attendees(created)["RequiredAttendees"] == {
        SECOND_ADDRESS: "Unknown",  # nobody has been heard from, as on any organizer's copy
        GMAIL: "Unknown",
    }
    assert _nothing_sent(world_ab)  # saved, nobody told


async def test_no_attribute_is_the_same_as_sendtonone(world_ab: World) -> None:
    await world_ab.mac.create(
        "CalendarItem",
        "<t:Subject>Planning</t:Subject><t:Start>2026-07-27T09:00:00Z</t:Start>"
        "<t:End>2026-07-27T10:00:00Z</t:End>"
        "<t:RequiredAttendees><t:Attendee><t:Mailbox>"
        f"<t:EmailAddress>{GMAIL}</t:EmailAddress></t:Mailbox></t:Attendee></t:RequiredAttendees>",
    )

    created = await world_ab.mac.item("calendar", "Planning")

    assert (created.fields["IsMeeting"], created.fields["MeetingRequestWasSent"]) == (
        "true",
        "false",
    )
    assert _nothing_sent(world_ab)


async def test_the_iphone_is_served_the_unsent_meeting_as_a_meeting(world_ab: World) -> None:
    await _create(world_ab, SECOND_ADDRESS, GMAIL)

    (phone,) = (await world_ab.iphone.sync("Calendar")).added

    assert phone.fields["MeetingStatus"] == "1"  # a meeting, the user is the organizer
    assert phone.fields["OrganizerEmail"] == world_ab.address
    assert phone.fields["UID"]
    assert sorted(eas_attendees(phone)) == sorted([SECOND_ADDRESS, GMAIL])
    assert _nothing_sent(world_ab)


async def test_a_later_update_with_a_send_value_invites_everyone(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)
    uid = created.fields["UID"]

    await mac_update_ok(
        world_ab.mac,
        created,
        set_field(
            "item:Subject", "<t:Subject>Planning (final)</t:Subject>", element="CalendarItem"
        ),
        send=SEND,
    )

    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    (to_gmail,) = world_ab.relayed()
    for invite in (to_b, to_gmail):
        # the FIRST anybody hears of it: a REQUEST, SEQUENCE 0, for the whole list
        assert (invite.method, invite.sequence) == ("REQUEST", 0)
        assert invite.attendees() == [SECOND_ADDRESS, GMAIL]
        assert f"UID:{uid}" in invite.ical and "SUMMARY:Planning (final)" in invite.ical
    assert to_gmail.to == [GMAIL]
    sent = await world_ab.mac.item("calendar", "Planning (final)")
    assert (sent.fields["IsMeeting"], sent.fields["MeetingRequestWasSent"]) == ("true", "true")
    assert sent.fields["UID"] == uid
    assert _stored(world_ab, "Planning (final)")[meetings.INVITED_KEY] == "1"


async def test_even_a_changed_only_send_is_the_first_send_to_everyone(world_ab: World) -> None:
    """Nobody holds the meeting, so every guest is "new": SendOnlyToChanged cannot mean less."""
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)

    await mac_update_ok(
        world_ab.mac,
        created,
        set_field("calendar:Location", "<t:Location>Park</t:Location>", element="CalendarItem"),
        send="SendOnlyToChanged",
    )

    assert [m.method for m in world_ab.inbox(SECOND_ADDRESS)] == ["REQUEST"]
    assert [m.method for m in world_ab.relayed()] == ["REQUEST"]


async def test_an_update_without_a_send_leaves_it_unsent(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS)

    await mac_update_ok(
        world_ab.mac,
        created,
        set_field("item:Subject", "<t:Subject>Planning v2</t:Subject>", element="CalendarItem"),
    )

    after = await world_ab.mac.item("calendar", "Planning v2")
    assert (after.fields["IsMeeting"], after.fields["MeetingRequestWasSent"]) == ("true", "false")
    assert _nothing_sent(world_ab)


async def test_once_sent_an_update_is_an_update_and_it_stays_sent(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS)
    await mac_update_ok(
        world_ab.mac,
        created,
        set_field("item:Subject", "<t:Subject>Planning</t:Subject>", element="CalendarItem"),
        send=SEND,
    )
    meeting_now = await world_ab.mac.item("calendar", "Planning")

    await mac_update_ok(
        world_ab.mac,
        meeting_now,
        set_field("calendar:Location", "<t:Location>Park</t:Location>", element="CalendarItem"),
        send=SEND,
    )

    assert [(m.method, m.sequence) for m in world_ab.received(SECOND_ADDRESS)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    assert _stored(world_ab)[meetings.INVITED_KEY] == "1"


async def test_a_personal_event_given_guests_without_a_send_is_an_unsent_meeting(
    world_ab: World,
) -> None:
    """The update path: the Mac creates the event alone and adds invitees later, here with no
    send value yet."""
    event = await _create(world_ab)  # SendToNone, no attendees: a personal appointment
    assert (event.fields["IsMeeting"], event.fields["AppointmentState"]) == ("false", "0")

    await mac_update_ok(world_ab.mac, event, _set_required(SECOND_ADDRESS, GMAIL))

    saved = await world_ab.mac.item("calendar", "Planning")
    assert saved.fields["IsMeeting"] == "true"
    assert saved.fields["MeetingRequestWasSent"] == "false"
    assert _organizer(saved) == world_ab.address and saved.fields["UID"]
    assert _nothing_sent(world_ab)
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert phone.fields["MeetingStatus"] == "1"
    assert sorted(eas_attendees(phone)) == sorted([SECOND_ADDRESS, GMAIL])

    await mac_update_ok(
        world_ab.mac,
        saved,
        set_field("item:Subject", "<t:Subject>Go</t:Subject>", element="CalendarItem"),
        send=SEND,
    )
    assert [(m.method, m.sequence) for m in world_ab.inbox(SECOND_ADDRESS)] == [("REQUEST", 0)]


async def test_the_mac_flow_of_a_personal_event_is_unchanged(world_ab: World) -> None:
    """ExchangeSync: SendToNone and NO attendees stays a personal appointment; the invitees are
    added by an UpdateItem that carries a send value."""
    event = await _create(world_ab)

    assert event.fields["IsMeeting"] == "false"
    assert event.fields["MeetingRequestWasSent"] == "false"
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert phone.fields["MeetingStatus"] == "0"

    await mac_update_ok(world_ab.mac, event, _set_required(SECOND_ADDRESS), send=SEND)

    meeting_now = await world_ab.mac.item("calendar", "Planning")
    assert (meeting_now.fields["IsMeeting"], meeting_now.fields["MeetingRequestWasSent"]) == (
        "true",
        "true",
    )
    assert [m.method for m in world_ab.inbox(SECOND_ADDRESS)] == ["REQUEST"]


async def test_an_unsent_meeting_that_loses_every_guest_is_an_appointment_again(
    world_ab: World,
) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)

    await mac_update_ok(world_ab.mac, created, delete_field("calendar:RequiredAttendees"))

    appointment = await world_ab.mac.item("calendar", "Planning")
    assert appointment.fields["IsMeeting"] == "false"
    assert appointment.fields["MeetingRequestWasSent"] == "false"
    assert appointment.fields["AppointmentState"] == "0"
    assert ews_attendees(appointment) == {}
    assert _nothing_sent(world_ab)  # nobody was told, so nobody is cancelled
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert phone.fields["MeetingStatus"] == "0" and eas_attendees(phone) == {}
    assert meetings.INVITED_KEY not in _stored(world_ab)

    # ... and it can be a meeting again
    await mac_update_ok(world_ab.mac, appointment, _set_required(GMAIL))
    again = await world_ab.mac.item("calendar", "Planning")
    assert (again.fields["IsMeeting"], again.fields["MeetingRequestWasSent"]) == ("true", "false")


async def test_an_unsent_meeting_that_loses_every_guest_under_a_send_cancels_nobody(
    world_ab: World,
) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)

    await mac_update_ok(
        world_ab.mac, created, delete_field("calendar:RequiredAttendees"), send=SEND
    )

    appointment = await world_ab.mac.item("calendar", "Planning")
    assert appointment.fields["IsMeeting"] == "false"
    assert _nothing_sent(world_ab)


async def test_a_sent_meeting_that_loses_every_guest_stays_a_meeting(world_ab: World) -> None:
    """[MS-OXOCAL] 3.1.4.2: after a meeting request is sent the meeting MUST NOT revert to an
    appointment, "even if all attendees are later removed"; the guests it dropped are cancelled."""
    created = await _create(world_ab, SECOND_ADDRESS, send=SEND)
    assert created.fields["MeetingRequestWasSent"] == "true"

    await mac_update_ok(
        world_ab.mac, created, delete_field("calendar:RequiredAttendees"), send=SEND
    )

    after = await world_ab.mac.item("calendar", "Planning")
    assert after.fields["IsMeeting"] == "true"
    assert after.fields["MeetingRequestWasSent"] == "true"
    assert [m.method for m in world_ab.received(SECOND_ADDRESS)] == ["REQUEST", "CANCEL"]
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert phone.fields["MeetingStatus"] == "1"


async def test_a_meeting_stored_before_the_flag_existed_still_reads_as_sent(
    world_ab: World,
) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, send=SEND)
    with session_scope(world_ab.server.factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        for prop in list(item.properties):
            if prop.prop_key == meetings.INVITED_KEY:
                item.properties.remove(prop)
    assert meetings.INVITED_KEY not in _stored(world_ab)

    legacy = await world_ab.mac.item("calendar", "Planning")

    assert legacy.fields["IsMeeting"] == "true"
    assert legacy.fields["MeetingRequestWasSent"] == "true"
    assert legacy.item_id == created.item_id


async def test_a_legacy_meeting_without_attendees_still_reads_as_not_sent(world_ab: World) -> None:
    await _create(world_ab, SECOND_ADDRESS, send=SEND)
    with session_scope(world_ab.server.factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        item.properties[:] = [p for p in item.properties if p.prop_key != meetings.INVITED_KEY]
        item.recipients[:] = []

    legacy = await world_ab.mac.item("calendar", "Planning")

    assert (legacy.fields["IsMeeting"], legacy.fields["MeetingRequestWasSent"]) == ("true", "false")


async def test_a_normal_send_on_create_is_sent(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL, send=SEND)

    assert created.fields["IsMeeting"] == "true"
    assert created.fields["MeetingRequestWasSent"] == "true"
    assert _stored(world_ab)[meetings.INVITED_KEY] == "1"
    assert [m.method for m in world_ab.inbox(SECOND_ADDRESS)] == ["REQUEST"]
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    assert phone.fields["MeetingStatus"] == "1"


async def test_only_the_organizer_listed_sends_nothing_and_is_not_marked_sent(
    world_ab: World,
) -> None:
    created = await _create(world_ab, world_ab.address, send=SEND)

    assert created.fields["IsMeeting"] == "true"
    assert created.fields["MeetingRequestWasSent"] == "false"  # no REQUEST went out
    assert _nothing_sent(world_ab)


async def test_deleting_an_unsent_meeting_cancels_nobody(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, GMAIL)

    (message,) = await world_ab.mac.ews.delete_item(
        created.item_id, delete_type="MoveToDeletedItems", send_meeting_cancellations=SEND
    )

    assert message.get("ResponseClass") == "Success"
    assert _nothing_sent(world_ab)  # nobody holds a meeting that was never sent


async def test_cancelling_an_unsent_meeting_cancels_it_for_the_organizer_alone(
    world_ab: World,
) -> None:
    created = await _create(world_ab, SECOND_ADDRESS)

    (message,) = await world_ab.mac.ews.cancel_calendar_item(created.item_id)

    assert message.get("ResponseClass") == "Success"
    assert _nothing_sent(world_ab)
    assert _stored(world_ab)["eas:Calendar:MeetingStatus"] == "5"


async def test_deleting_a_sent_meeting_still_cancels_it(world_ab: World) -> None:
    created = await _create(world_ab, SECOND_ADDRESS, send=SEND)

    await world_ab.mac.ews.delete_item(
        created.item_id, delete_type="MoveToDeletedItems", send_meeting_cancellations=SEND
    )

    assert [m.method for m in world_ab.received(SECOND_ADDRESS)] == ["REQUEST", "CANCEL"]


# --------------------------------------------------------------------------- #
# The phone edits a meeting that was saved and not sent
# --------------------------------------------------------------------------- #


def _phone_copy(
    *attendees: str,
    subject: str = "Planning",
    location: str | None = None,
    reminder: str | None = None,
) -> Element:
    return meeting(subject, START, END, attendees=attendees, location=location, reminder=reminder)


async def test_a_meeting_relevant_phone_change_is_the_first_send(world_ab: World) -> None:
    """In Exchange an EAS client's Change to an organizer's meeting has the server mail the
    attendees ([MS-ASCAL] 3.1.4.4); nobody has the meeting yet, so what goes out is the whole
    meeting as its first REQUEST (SEQUENCE 0), to everyone, and nobody is cancelled."""
    await _create(world_ab, SECOND_ADDRESS, GMAIL)
    (phone,) = (await world_ab.iphone.sync("Calendar")).added

    await world_ab.iphone.change(
        "Calendar",
        phone.server_id,
        _phone_copy(SECOND_ADDRESS, GMAIL, subject="Planning (retitled)"),
    )

    (to_b,) = world_ab.received(SECOND_ADDRESS)
    (to_gmail,) = world_ab.relayed()
    for invite in (to_b, to_gmail):
        assert (invite.method, invite.sequence) == ("REQUEST", 0)
        assert invite.attendees() == [SECOND_ADDRESS, GMAIL]
        assert "SUMMARY:Planning (retitled)" in invite.ical
    sent = await world_ab.mac.item("calendar", "Planning (retitled)")
    assert (sent.fields["IsMeeting"], sent.fields["MeetingRequestWasSent"]) == ("true", "true")

    # from here it is updated like any sent meeting
    await world_ab.iphone.change(
        "Calendar",
        phone.server_id,
        _phone_copy(SECOND_ADDRESS, GMAIL, subject="Planning (retitled)", location="Park"),
    )
    assert [(m.method, m.sequence) for m in world_ab.received(SECOND_ADDRESS)] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]


async def test_a_phone_change_that_touches_nothing_the_guests_see_mails_nobody(
    world_ab: World,
) -> None:
    await _create(world_ab, SECOND_ADDRESS)
    (phone,) = (await world_ab.iphone.sync("Calendar")).added
    # the phone resends the item as it holds it; only a reminder is new
    await world_ab.iphone.change(
        "Calendar", phone.server_id, _phone_copy(SECOND_ADDRESS, reminder="15")
    )

    assert _nothing_sent(world_ab)
    still = await world_ab.mac.item("calendar", "Planning")
    assert (still.fields["IsMeeting"], still.fields["MeetingRequestWasSent"]) == ("true", "false")


async def test_a_phone_change_that_removes_every_guest_makes_it_an_appointment_again(
    world_ab: World,
) -> None:
    await _create(world_ab, SECOND_ADDRESS, GMAIL)
    (phone,) = (await world_ab.iphone.sync("Calendar")).added

    no_guests = _phone_copy()
    no_guests.add(Element("Calendar", "Attendees"))  # the phone's way of saying "no guests"
    await world_ab.iphone.change("Calendar", phone.server_id, no_guests)

    assert _nothing_sent(world_ab)
    after = await world_ab.mac.item("calendar", "Planning")
    assert (after.fields["IsMeeting"], after.fields["AppointmentState"]) == ("false", "0")
    (echo,) = (await world_ab.iphone.sync("Calendar")).changed
    assert echo.fields["MeetingStatus"] == "0"  # the phone is told what the server did to it


async def test_a_phone_change_that_drops_one_guest_of_an_unsent_meeting_cancels_nobody(
    world_ab: World,
) -> None:
    await _create(world_ab, SECOND_ADDRESS, GMAIL)
    (phone,) = (await world_ab.iphone.sync("Calendar")).added

    await world_ab.iphone.change("Calendar", phone.server_id, _phone_copy(SECOND_ADDRESS))

    assert [(m.method, m.sequence) for m in world_ab.inbox(SECOND_ADDRESS)] == [("REQUEST", 0)]
    assert world_ab.relayed() == []  # Gmail was never invited, so it is not cancelled either


async def test_an_occurrence_edit_of_an_unsent_series_mails_nobody(world_ab: World) -> None:
    """Nobody holds the series, so there is nothing to amend for one occurrence of it."""
    (created,) = await world_ab.mac.ews.create_calendar_meeting(
        "Review",
        "2026-07-06T08:00:00Z",
        "2026-07-06T08:30:00Z",
        required=[GMAIL, SECOND_ADDRESS],
        recurrence_xml=(
            "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
            "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
            "<t:StartDate>2026-07-06Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
        ),
        send_meeting_invitations="SendToNone",
    )
    assert created.get("ResponseClass") == "Success"
    series = await world_ab.mac.item("calendar", "Review")
    assert series.fields["MeetingRequestWasSent"] == "false"

    message = await mac_edit_occurrence(
        world_ab.mac,
        series,
        2,
        set_field("item:Subject", "<t:Subject>Review (moved)</t:Subject>", element="CalendarItem"),
        send="SendOnlyToAll",
    )

    assert response_code(message) == "NoError"
    assert _nothing_sent(world_ab)
