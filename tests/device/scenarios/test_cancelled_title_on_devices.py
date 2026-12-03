"""A cancelled meeting reads "Canceled: X" on the attendee's phone AND Mac.

Catalogue: Calendar, "Attendee: organizer update / cancel / single-occurrence cancel" (C17) and
"Organizer: reschedule / add + remove attendee / cancel" (C14). Owner decision, 2026-10-13: the
attendee's calendar item takes the cancelled title ("Canceled: X", the Outlook form), not just
MeetingStatus 7, so iPhone Calendar (EAS) and Mac Calendar (EWS) both show the meeting struck out
by name. The title lives in the store, so both protocols read the one subject; the CANCEL email in
the Inbox keeps its own subject.

Every way a CANCEL reaches an attendee's copy is covered: an outside organizer (Google's SUMMARY
"X" under its own long mail subject), an organizer on this server cancelling from the Mac
(CancelCalendarItem, DeleteItem with SendMeetingCancellations) or from the iPhone (Sync Delete).
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import SECOND_ADDRESS, World, meeting

UID = "c17-design-review"
GOOGLE_SUBJECT = "Canceled event: Design review @ Mon Jul 27"
START, END = "20260727T090000Z", "20260727T100000Z"


def _changes(message):  # type: ignore[no-untyped-def]
    changes = message.find(f"{{{NS_M}}}Changes")
    assert changes is not None
    return list(changes)


async def _mac_state(world: World) -> str:
    """Prime the Mac's SyncFolderItems of the Calendar; the SyncState it would carry on."""
    (message,) = await world.mac.ews.sync_folder_items("calendar")
    state = message.find(f"{{{NS_M}}}SyncState")
    assert state is not None and state.text
    return state.text


async def test_c17_a_cancelled_meeting_is_retitled_on_the_phone_and_the_mac(world: World) -> None:
    world.deliver_request(uid=UID, summary="Design review")
    (placed,) = await world.iphone.sync("Calendar")
    assert placed.subject == "Design review" and placed.get("MeetingStatus") == "3"
    mac_state = await _mac_state(world)
    on_the_mac = await world.mac.item("calendar", "Design review")

    # Google's CANCEL: SUMMARY stays "Design review"; its mail Subject is a different, longer thing.
    world.deliver_cancel(uid=UID, summary="Design review", mail_subject=GOOGLE_SUBJECT)

    # iPhone (EAS Sync): a Change carrying the new title and MeetingStatus 7.
    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.subject == "Canceled: Design review"
    assert changed.get("MeetingStatus") == "7"
    assert [e.subject for e in world.iphone.view("Calendar")] == ["Canceled: Design review"]

    # Mac (EWS): FindItem lists the new title only, GetItem by the SAME id reads it...
    cancelled = await world.mac.item("calendar", "Canceled: Design review")
    assert cancelled.fields["IsCancelled"] == "true"
    assert [i.subject for i in await world.mac.items("calendar")] == ["Canceled: Design review"]
    (got,) = await world.mac.ews.get_item(on_the_mac.item_id)
    assert got.findtext(f".//{{{NS_T}}}Subject") == "Canceled: Design review"
    # ...and SyncFolderItems reports it as an update of that item, not a new one.
    (synced,) = await world.mac.ews.sync_folder_items("calendar", mac_state)
    (update,) = _changes(synced)
    assert update.tag == f"{{{NS_T}}}Update"
    assert update.findtext(f".//{{{NS_T}}}Subject") == "Canceled: Design review"

    # The CANCEL email in the Inbox keeps its own subject.
    assert GOOGLE_SUBJECT in {i.subject for i in await world.mac.items("inbox")}


async def test_c17_an_outlook_cancel_is_not_doubled(world: World) -> None:
    world.deliver_request(uid=UID, summary="Design review")
    await world.iphone.sync("Calendar")

    # Exchange/Outlook: SUMMARY and the mail Subject both read "Canceled: Design review".
    world.deliver_cancel(
        uid=UID, summary="Canceled: Design review", mail_subject="Canceled: Design review"
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.subject == "Canceled: Design review"
    assert (await world.mac.item("calendar", "Canceled: Design review")).fields["IsCancelled"] == (
        "true"
    )


async def test_c17_a_repeated_cancel_is_no_second_change(world: World) -> None:
    world.deliver_request(uid=UID, summary="Design review")
    await world.iphone.sync("Calendar")
    world.deliver_cancel(uid=UID, summary="Design review")
    await world.iphone.sync("Calendar")
    mac_state = await _mac_state(world)

    world.deliver_cancel(uid=UID, summary="Design review")  # the same CANCEL arrives again

    changes = await world.iphone.sync("Calendar")
    assert changes.changed == [] and changes.added == []
    assert [e.subject for e in world.iphone.view("Calendar")] == ["Canceled: Design review"]
    (synced,) = await world.mac.ews.sync_folder_items("calendar", mac_state)
    assert _changes(synced) == []
    assert [i.subject for i in await world.mac.items("calendar")] == ["Canceled: Design review"]


async def test_c17_one_occurrence_cancel_keeps_the_title(world: World) -> None:
    """Only the whole meeting is retitled: one occurrence is a Deleted exception on the series."""
    world.deliver_request(
        uid=UID,
        summary="Weekly sync",
        start="20260713T090000Z",
        end="20260713T093000Z",
        rrule="FREQ=WEEKLY;BYDAY=MO",
    )
    await world.iphone.sync("Calendar")

    world.deliver_cancel(
        uid=UID,
        summary="Weekly sync",
        start="20260727T090000Z",
        end="20260727T093000Z",
        recurrence_id="20260727T090000Z",
    )

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.subject == "Weekly sync" and changed.get("MeetingStatus") == "3"
    assert (await world.mac.item("calendar", "Weekly sync")).fields["IsCancelled"] == "false"


async def test_c14_a_mac_organizer_cancelling_reaches_the_phone_and_the_mac(
    world_ab: World,
) -> None:
    """user-b's Mac organizes and cancels (CancelCalendarItem) -- local delivery to user-a."""
    organizer = world_ab.others[SECOND_ADDRESS]
    (created,) = await organizer.ews.create_calendar_meeting(
        "Planning", "2026-07-27T09:00:00Z", "2026-07-27T10:00:00Z", required=[world_ab.address]
    )
    assert created.get("ResponseClass") == "Success"
    (placed,) = (await world_ab.iphone.sync("Calendar")).added
    assert placed.subject == "Planning"
    assert (await world_ab.mac.item("calendar", "Planning")).fields["IsCancelled"] == "false"

    mine = await organizer.item("calendar", "Planning")
    (cancelled,) = await organizer.ews.cancel_calendar_item(mine.item_id)
    assert cancelled.get("ResponseClass") == "Success"

    (changed,) = (await world_ab.iphone.sync("Calendar")).changed
    assert changed.subject == "Canceled: Planning" and changed.get("MeetingStatus") == "7"
    on_the_mac = await world_ab.mac.item("calendar", "Canceled: Planning")
    assert on_the_mac.fields["IsCancelled"] == "true"
    # The organizer's own meeting keeps its title and is cancelled (status 5); like Exchange's it
    # now sits in Deleted Items, not on the calendar ([MS-OXWSMTGS] AppointmentState 5).
    assert [i.subject for i in await organizer.items("calendar")] == []
    own = await organizer.item("deleteditems", "Planning")
    assert own.fields["IsCancelled"] == "true"


async def test_c14_a_mac_organizer_deleting_with_cancellations_retitles_the_attendee(
    world_ab: World,
) -> None:
    """DeleteItem with SendMeetingCancellations is the other EWS road to the same CANCEL."""
    organizer = world_ab.others[SECOND_ADDRESS]
    await organizer.ews.create_calendar_meeting(
        "Planning", "2026-07-27T09:00:00Z", "2026-07-27T10:00:00Z", required=[world_ab.address]
    )
    await world_ab.iphone.sync("Calendar")

    mine = await organizer.item("calendar", "Planning")
    (deleted,) = await organizer.ews.delete_item(
        mine.item_id, send_meeting_cancellations="SendToAllAndSaveCopy"
    )
    assert deleted.get("ResponseClass") == "Success"

    (changed,) = (await world_ab.iphone.sync("Calendar")).changed
    assert changed.subject == "Canceled: Planning"
    assert (await world_ab.mac.item("calendar", "Canceled: Planning")).fields["IsCancelled"] == (
        "true"
    )


async def test_c14_an_iphone_organizer_cancelling_retitles_the_attendees_mac(
    world_ab: World,
) -> None:
    """The phone deletes its own meeting (Sync Delete): user-b's Mac reads "Canceled: Planning"."""
    server_id = await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[SECOND_ADDRESS])
    )
    other = world_ab.others[SECOND_ADDRESS]
    assert (await other.item("calendar", "Planning")).fields["IsCancelled"] == "false"

    await world_ab.iphone.delete("Calendar", server_id)

    gone = await other.item("calendar", "Canceled: Planning")
    assert gone.fields["IsCancelled"] == "true"
    assert [i.subject for i in await other.items("calendar")] == ["Canceled: Planning"]
