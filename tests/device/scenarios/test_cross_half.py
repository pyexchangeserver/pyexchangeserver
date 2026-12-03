"""Where the two halves meet: one series edited from BOTH devices.

The occurrence work (EWS ``OccurrenceItemId`` / ``ModifiedOccurrences``) and the EAS
Change work (ghosting, server-owned identity, the echo) were built apart and write the very
same per-occurrence exception entry. These scenarios drive them against each other:

* a master Change from the phone (a partial one, a whole-item resend) keeps the exceptions the Mac
  wrote through ``OccurrenceItemId``, and a master edit on the Mac keeps the phone's -- unless it
  moves the series' start, which renames every occurrence on either protocol;
* the phone hears a Mac occurrence edit/delete from its next ordinary Sync -- the change-number
  bump of the write, not the echo, which is for what the SERVER does to an item beyond the
  device's own Change;
* the master the Mac reads is right whoever wrote the exceptions (the phone's InstanceId, an iMIP
  override, an occurrence answer);
* the identity the server stamps on a phone-added event (UID, organizer, MeetingStatus 0) reads on
  the Mac as the owner's own appointment, and that event can still become a meeting from either
  device;
* UpdateItem checks an occurrence reference, the rejection policy and the task hook in an order that
  keeps an occurrence id out of the task path and a task id out of the occurrence path.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element as XmlElement

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import (
    World,
    mac_delete_occurrence,
    mac_edit_occurrence,
    mac_occurrence,
    mac_update,
    mac_update_ok,
    meeting,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    recurring_event,
    repeating_reminder,
    response_code,
    set_field,
)

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
SECOND_DOTTED = "2026-07-13T09:00:00.000Z"
THIRD_DOTTED = "2026-07-20T09:00:00.000Z"
FOURTH_DOTTED = "2026-07-27T09:00:00.000Z"
GMAIL = "sam@gmail.example"
TITLE = "Water the plants"
FIRST = "2026-07-13T09:00:00.000Z"
FIRST_UTC = "2026-07-13T09:00:00Z"
WEEKLY_TASK = {"Type": "1", "Start": FIRST, "Interval": "1", "DayOfWeek": "2"}


async def _series(world: World, *, subject: str = "Standup", uid: str = "f8-weekly") -> str:
    return await world.iphone.add(
        "Calendar",
        recurring_event(subject, START, END, uid=uid, recurrence=WEEKLY_MONDAYS),
    )


def _resend(subject: str, *, until: str | None = None) -> Element:
    """The phone's whole-item Change of the series: every field again, the same pattern."""
    recurrence = {**WEEKLY_MONDAYS, **({"Until": until} if until else {})}
    return recurring_event(subject, START, END, uid="f8-weekly", recurrence=recurrence)


# -- exceptions the Mac wrote survive the phone's master Change ------------------------------


async def test_f8_mac_exceptions_survive_a_whole_item_resend_from_the_phone(world: World) -> None:
    server_id = await _series(world)
    series = await world.mac.item("calendar", "Standup")
    await mac_edit_occurrence(
        world.mac,
        series,
        3,
        set_field("item:Subject", "<t:Subject>Standup, Annex</t:Subject>", element="CalendarItem"),
    )
    await mac_delete_occurrence(world.mac, series, 4)
    await world.iphone.sync("Calendar")  # the phone has heard both

    await world.iphone.change("Calendar", server_id, _resend("Standup v2"))

    refreshed = await world.mac.item("calendar", "Standup v2")
    assert [i["OriginalStart"] for i in occurrence_infos(refreshed, "ModifiedOccurrences")] == [
        "2026-07-20T09:00:00Z"
    ]
    assert refreshed.deleted_occurrences() == ["2026-07-27T09:00:00Z"]
    (phone,) = (await world.iphone.resync("Calendar")).added
    edited = phone.exception(THIRD_DOTTED)
    assert edited is not None and edited["Subject"] == "Standup, Annex"
    assert phone.deleted_occurrences() == [FOURTH_DOTTED]


async def test_f8_mac_exceptions_survive_a_partial_ghosted_change_from_the_phone(
    world: World,
) -> None:
    server_id = await _series(world)
    series = await world.mac.item("calendar", "Standup")
    await mac_edit_occurrence(
        world.mac,
        series,
        2,
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
    )
    await world.iphone.sync("Calendar")

    partial = Element("AirSync", "ApplicationData")  # a 16.x Change that names only the title
    partial.add(Element("Calendar", "Subject", text="Standup v2"))
    await world.iphone.change("Calendar", server_id, partial)

    refreshed = await world.mac.item("calendar", "Standup v2")
    (listed,) = occurrence_infos(refreshed, "ModifiedOccurrences")
    assert listed["OriginalStart"] == "2026-07-13T09:00:00Z"
    second = occurrence_item(await mac_occurrence(world.mac, refreshed, 2))
    assert second.fields["Location"] == "Annex" and second.subject == "Standup v2"


# -- exceptions the phone wrote survive the Mac's master edits ---------------------------------


async def test_f8_phone_exceptions_survive_the_macs_master_edits(world: World) -> None:
    server_id = await _series(world)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Standup (phone)")
    )
    await world.iphone.delete("Calendar", server_id, instance_id=FOURTH_DOTTED)
    series = await world.mac.item("calendar", "Standup")

    await mac_update_ok(
        world.mac,
        series,
        set_field("item:Subject", "<t:Subject>Standup v2</t:Subject>", element="CalendarItem"),
        set_field(
            "calendar:Recurrence",
            "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
            "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
            "<t:StartDate>2026-07-06Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>",
            element="CalendarItem",
        ),
    )

    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert phone.subject == "Standup v2"
    edited = phone.exception(SECOND_DOTTED)
    assert edited is not None and edited["Subject"] == "Standup (phone)"
    assert phone.deleted_occurrences() == [FOURTH_DOTTED]
    # ... and the Mac can still edit on top of the phone's exception, keeping its fields.
    refreshed = await world.mac.item("calendar", "Standup v2")
    await mac_edit_occurrence(
        world.mac,
        refreshed,
        2,
        set_field("calendar:Location", "<t:Location>Annex</t:Location>", element="CalendarItem"),
    )
    second = occurrence_item(await mac_occurrence(world.mac, refreshed, 2))
    assert second.subject == "Standup (phone)" and second.fields["Location"] == "Annex"


async def test_f8_moving_the_series_time_on_the_mac_drops_the_occurrence_edits(
    world: World,
) -> None:
    """The EAS Change drops a series' exceptions when its start moves (every InstanceId names
    another instant then); an EWS write that moves the start alone -- the pattern is dates, so a
    new time of day is just Start and End -- must do the same, not leave edits that name times the
    series no longer has."""
    server_id = await _series(world)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Standup (phone)")
    )
    series = await world.mac.item("calendar", "Standup")

    await mac_update_ok(
        world.mac,
        series,
        set_field(
            "calendar:Start", "<t:Start>2026-07-06T10:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-07-06T10:30:00Z</t:End>", element="CalendarItem"),
    )

    refreshed = await world.mac.item("calendar", "Standup")
    assert occurrence_infos(refreshed, "ModifiedOccurrences") == []
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert phone.get("StartTime") == "20260706T100000Z"
    assert phone.exception(SECOND_DOTTED) is None
    # A write that leaves the start where it was keeps them.
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit("2026-07-13T10:00:00.000Z", Subject="again")
    )
    await mac_update_ok(
        world.mac,
        refreshed,
        set_field("item:Subject", "<t:Subject>Standup v2</t:Subject>", element="CalendarItem"),
        set_field(
            "calendar:Start", "<t:Start>2026-07-06T10:00:00Z</t:Start>", element="CalendarItem"
        ),
    )
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert phone.exception("2026-07-13T10:00:00.000Z") is not None


# -- the phone hears the Mac's occurrence edits by the ordinary change number ---------------


async def test_f8_the_phone_hears_a_mac_occurrence_edit_and_delete_on_its_next_sync(
    world: World,
) -> None:
    server_id = await _series(world)
    series = await world.mac.item("calendar", "Standup")
    # The phone's own Change records its watermark as current; the Mac's write comes after it.
    own = await world.iphone.change(
        "Calendar", server_id, occurrence_edit(SECOND_DOTTED, Subject="Standup (phone)")
    )
    assert own.changed == []  # not echoed back: the server did nothing more to it

    await mac_edit_occurrence(
        world.mac,
        series,
        3,
        set_field("item:Subject", "<t:Subject>Standup (mac)</t:Subject>", element="CalendarItem"),
    )
    (heard,) = (await world.iphone.sync("Calendar")).changed
    assert heard.server_id == server_id
    mac_edit = heard.exception(THIRD_DOTTED)
    assert mac_edit is not None and mac_edit["Subject"] == "Standup (mac)"
    assert heard.exception(SECOND_DOTTED) is not None  # the phone's own edit is still there
    assert (await world.iphone.sync("Calendar")).changed == []  # and nothing more is pending

    await mac_delete_occurrence(world.mac, series, 4)
    (gone,) = (await world.iphone.sync("Calendar")).changed
    assert gone.deleted_occurrences() == [FOURTH_DOTTED]


# -- the master the Mac reads, whoever wrote the exceptions ------------------------------------


async def test_f8_master_with_exceptions_written_by_the_phone(world: World) -> None:
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup",
            START,
            END,
            uid="f8-bounded",
            recurrence={**WEEKLY_MONDAYS, "Occurrences": "6"},
        ),
    )
    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            SECOND_DOTTED,
            Subject="Standup (late)",
            StartTime="20260714T100000Z",
            EndTime="20260714T103000Z",
        ),
    )
    await world.iphone.delete("Calendar", server_id, instance_id=FOURTH_DOTTED)

    series = await world.mac.item("calendar", "Standup")

    (first,) = occurrence_infos(series, "FirstOccurrence")
    (last,) = occurrence_infos(series, "LastOccurrence")
    assert first["OriginalStart"] == "2026-07-06T09:00:00Z"
    assert last["OriginalStart"] == "2026-08-10T09:00:00Z"  # the 6th Monday
    (edited,) = occurrence_infos(series, "ModifiedOccurrences")
    assert (edited["OriginalStart"], edited["Start"]) == (
        "2026-07-13T09:00:00Z",
        "2026-07-14T10:00:00Z",
    )
    assert series.deleted_occurrences() == ["2026-07-27T09:00:00Z"]
    # The ids the master lists address the very occurrences they describe.
    by_id = occurrence_item(await _get_by_id(world, edited["Id"]))
    assert by_id.subject == "Standup (late)" and by_id.fields["CalendarItemType"] == "Exception"
    # A deleted occurrence keeps its place in the numbering: the 5th Monday is still the 5th.
    fifth = occurrence_item(await mac_occurrence(world.mac, series, 5))
    assert fifth.fields["OriginalStart"] == "2026-08-03T09:00:00Z"
    assert response_code(await mac_occurrence(world.mac, series, 4)) == (
        "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    )


async def test_f8_master_with_exceptions_written_by_imip(world: World) -> None:
    uid = "f8-imip"
    world.deliver_request(
        uid=uid,
        summary="Weekly sync",
        start="20260713T090000Z",
        end="20260713T093000Z",
        rrule="FREQ=WEEKLY;BYDAY=MO;COUNT=6",
    )
    # The organizer moves ONE occurrence (a RECURRENCE-ID override) and cancels another.
    world.deliver_request(
        uid=uid,
        summary="Weekly sync (moved)",
        start="20260728T100000Z",
        end="20260728T103000Z",
        recurrence_id="20260727T090000Z",
        sequence=1,
    )
    world.deliver_cancel(
        uid=uid,
        summary="Weekly sync",
        start="20260803T090000Z",
        end="20260803T093000Z",
        recurrence_id="20260803T090000Z",
        sequence=2,
    )
    series = await world.mac.item("calendar", "Weekly sync")

    (first,) = occurrence_infos(series, "FirstOccurrence")
    (last,) = occurrence_infos(series, "LastOccurrence")
    assert first["OriginalStart"] == "2026-07-13T09:00:00Z"
    assert last["OriginalStart"] == "2026-08-17T09:00:00Z"
    moved = occurrence_infos(series, "ModifiedOccurrences")
    assert [(m["OriginalStart"], m["Start"]) for m in moved] == [
        ("2026-07-27T09:00:00Z", "2026-07-28T10:00:00Z")
    ]
    assert series.deleted_occurrences() == ["2026-08-03T09:00:00Z"]
    # The phone is told the same two things.
    (phone,) = (await world.iphone.sync("Calendar")).added
    moved_on_phone = phone.exception(FOURTH_DOTTED)
    assert moved_on_phone is not None and moved_on_phone["StartTime"] == "20260728T100000Z"
    assert phone.deleted_occurrences() == ["2026-08-03T09:00:00.000Z"]


async def _get_by_id(world: World, occurrence_id: str) -> XmlElement:
    response = await world.mac.ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{occurrence_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    return message


# -- the identity the server stamps on a phone-added event ---------------------------------------


def _organizer(node: XmlElement) -> str | None:
    return node.findtext(f"{{{NS_T}}}Organizer/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")


async def test_f8_a_phone_added_event_reads_as_the_owners_own_appointment_on_the_mac(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        recurring_event("Standup", START, END, uid="f8-own", recurrence=WEEKLY_MONDAYS),
    )
    await world.iphone.add("Calendar", meeting("Lunch", "20260727T120000Z", "20260727T130000Z"))

    for subject in ("Standup", "Lunch"):
        event = await world.mac.item("calendar", subject)
        assert _organizer(event.node) == world.address  # the owner organizes what they add
        assert event.fields["IsMeeting"] == "false"
        assert event.fields["IsCancelled"] == "false"
        assert event.fields["MeetingRequestWasSent"] == "false"
        assert event.fields["AppointmentState"] == "0"
        assert event.fields["UID"]
        assert event.node.find(f"{{{NS_T}}}RequiredAttendees") is None
    # ... and the same through one occurrence of the series.
    series = await world.mac.item("calendar", "Standup")
    third = occurrence_item(await mac_occurrence(world.mac, series, 3))
    assert _organizer(third.node) == world.address
    assert third.fields["IsMeeting"] == "false" and third.fields["UID"] == series.fields["UID"]


async def test_f8_a_stamped_event_edited_on_the_mac_with_a_send_mails_nobody(
    world: World,
) -> None:
    await world.iphone.add("Calendar", meeting("Lunch", "20260727T120000Z", "20260727T130000Z"))
    event = await world.mac.item("calendar", "Lunch")

    await mac_update_ok(
        world.mac,
        event,
        set_field("item:Subject", "<t:Subject>Lunch at one</t:Subject>", element="CalendarItem"),
        send="SendToAllAndSaveCopy",
    )

    assert world.relayed() == []  # a personal appointment has nobody to tell
    refreshed = await world.mac.item("calendar", "Lunch at one")
    assert refreshed.fields["IsMeeting"] == "false"


async def test_f8_a_stamped_event_can_become_a_meeting_from_the_mac(world: World) -> None:
    await world.iphone.add("Calendar", meeting("Lunch", "20260727T120000Z", "20260727T130000Z"))
    event = await world.mac.item("calendar", "Lunch")

    await mac_update_ok(
        world.mac,
        event,
        set_field(
            "calendar:RequiredAttendees",
            f"<t:RequiredAttendees><t:Attendee><t:Mailbox><t:EmailAddress>{GMAIL}"
            "</t:EmailAddress></t:Mailbox></t:Attendee></t:RequiredAttendees>",
            element="CalendarItem",
        ),
        send="SendToAllAndSaveCopy",
    )

    assert [m.method for m in world.relayed()] == ["REQUEST"]
    became = await world.mac.item("calendar", "Lunch")
    assert became.fields["IsMeeting"] == "true" and _organizer(became.node) == world.address
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert phone.get("MeetingStatus") == "1" and phone.get("OrganizerEmail") == world.address


async def test_f8_deleting_a_stamped_event_with_cancellations_sends_none(world: World) -> None:
    await world.iphone.add("Calendar", meeting("Lunch", "20260727T120000Z", "20260727T130000Z"))
    event = await world.mac.item("calendar", "Lunch")

    await world.mac.ews.delete_item(
        event.item_id, delete_type="MoveToDeletedItems", send_meeting_cancellations="SendOnlyToAll"
    )

    assert world.relayed() == []
    assert (await world.iphone.sync("Calendar")).deleted != []


async def test_f8_occurrence_edits_and_deletes_of_a_stamped_series_mail_nobody(
    world: World,
) -> None:
    """The owner is named organizer of what the phone adds, but a personal series has no one to
    tell: an occurrence edit or delete under a send leaves no iMIP behind."""
    await _series(world)
    series = await world.mac.item("calendar", "Standup")

    await mac_edit_occurrence(
        world.mac,
        series,
        2,
        set_field("item:Subject", "<t:Subject>Standup (late)</t:Subject>", element="CalendarItem"),
        send="SendToAllAndSaveCopy",
    )
    deleted = await mac_delete_occurrence(
        world.mac, series, 3, cancellations="SendToAllAndSaveCopy"
    )

    assert response_code(deleted) == "NoError"
    assert world.relayed() == []
    (phone,) = (await world.iphone.sync("Calendar")).changed
    assert phone.exception(SECOND_DOTTED) is not None
    assert phone.deleted_occurrences() == [THIRD_DOTTED]


# -- UpdateItem: occurrence routing, the rejection policy and the task hook ---------------------


def _update_occurrence_xml(master_id: str, change_key: str, index: int, updates: str) -> str:
    return (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="{index}" '
        f'ChangeKey="{change_key}"/>'
        f"<t:Updates>{updates}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def _update_message(world: World, xml: str) -> XmlElement:
    response = await world.mac.ews.call(xml)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return message


async def test_f8_an_occurrence_reference_is_checked_before_it_is_routed(world: World) -> None:
    await _series(world)
    series = await world.mac.item("calendar", "Standup")

    # A field of another class is refused as it would be on the series: nothing is written.
    task_field = set_field("task:Status", "<t:Status>Completed</t:Status>", element="Task")
    message = await _update_message(
        world, _update_occurrence_xml(series.item_id, series.change_key, 2, task_field)
    )
    assert response_code(message) == "ErrorInvalidPropertySet"

    # A stale ChangeKey on the occurrence reference is a conflict, whatever the change says.
    retitle = set_field("item:Subject", "<t:Subject>Stale</t:Subject>", element="CalendarItem")
    stale = await _update_message(
        world, _update_occurrence_xml(series.item_id, "AAAAAAAAAAAAAAAA", 2, retitle)
    )
    assert response_code(stale) == "ErrorIrresolvableConflict"

    # Nothing was written by either refusal.
    refreshed = await world.mac.item("calendar", "Standup")
    assert refreshed.change_key == series.change_key
    assert occurrence_infos(refreshed, "ModifiedOccurrences") == []


async def test_f8_an_occurrence_id_never_reaches_the_task_path_nor_a_task_id_the_calendar_one(
    world: World,
) -> None:
    await world.iphone.add("Tasks", repeating_reminder(TITLE, WEEKLY_TASK, due=FIRST))
    task = await world.mac.item("tasks", TITLE)
    complete = set_field("task:Status", "<t:Status>Completed</t:Status>", element="Task")

    # An OccurrenceItemId naming a task as the "recurring master" is refused as such ...
    message = await _update_message(
        world, _update_occurrence_xml(task.item_id, task.change_key, 1, complete)
    )
    assert response_code(message) == "ErrorCalendarCannotUseIdForRecurringMasterId"
    # ... and the task did not advance, complete or multiply.
    (same,) = [t for t in await world.mac.items("tasks") if t.subject == TITLE]
    assert same.fields["Status"] == "NotStarted" and same.fields["DueDate"] == FIRST_UTC

    # A calendar-only field on the task's plain id is refused by the task's own table.
    location = set_field("calendar:Location", "<t:Location>Hall</t:Location>", element="Task")
    refused = await mac_update(world.mac, task, location)
    assert response_code(refused) == "ErrorInvalidPropertySet"

    # The plain id completes it through the task path: it advances, and the finished one is filed.
    await mac_update_ok(world.mac, task, complete)
    statuses = sorted(
        t.fields["Status"] for t in await world.mac.items("tasks") if t.subject == TITLE
    )
    assert statuses == ["Completed", "NotStarted"]
