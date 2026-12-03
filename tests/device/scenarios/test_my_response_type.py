"""``t:MyResponseType`` on the attendee's copy of a meeting.

The test mailbox's copy of an Outlook-organised series answered ``calendar:MyResponseType`` with
nothing ([MS-OXWSMTGS] ResponseTypeType). It is ``NoResponseReceived`` until the user answers, then
``Accept`` / ``Tentative`` / ``Decline`` -- the series as a whole, and per occurrence for an
occurrence answered on its own -- and ``Organizer`` on a meeting the mailbox organises. It reads the
very stored value the iPhone is sent as ``calendar:ResponseType`` (and, per exception, inside
``calendar:Exception``), so the two protocols cannot disagree.
"""

from __future__ import annotations

from scenarios.devices import (
    EwsItem,
    World,
    mac_occurrence,
    occurrence_infos,
    occurrence_item,
    response_code,
)
from scenarios.test_outlook_occurrence_replies import (
    OUTLOOK,
    SUBJECT,
    WEEKLY_TO_3_NOV,
    _vevent,
    deliver_outlook_series,
    send,
)

NOT_YET = "NoResponseReceived"


def _mine(item: EwsItem) -> str | None:
    return item.fields.get("MyResponseType")


async def _occurrence(world: World, master: EwsItem, index: int) -> EwsItem:
    return occurrence_item(await mac_occurrence(world.mac, master, index))


async def _series_of_three(world: World) -> EwsItem:
    """Three Tuesdays, nothing edited: the attendee's tentative copy."""
    send(
        world,
        "REQUEST",
        _vevent(
            OUTLOOK,
            dtstart="20261020T110000",
            dtend="20261020T120000",
            sequence=0,
            rrule=WEEKLY_TO_3_NOV,
        ),
    )
    return await world.mac.item("calendar", SUBJECT)


async def test_an_unanswered_copy_and_its_occurrences_have_no_response_yet(world: World) -> None:
    series = await _series_of_three(world)

    assert _mine(series) == NOT_YET
    assert series.fields["CalendarItemType"] == "RecurringMaster"
    for index in (1, 2, 3):
        assert _mine(await _occurrence(world, series, index)) == NOT_YET


async def test_the_series_answer_reads_back_on_the_series_and_its_occurrences(
    world: World,
) -> None:
    series = await _series_of_three(world)
    (request,) = [
        i for i in await world.mac.items("inbox") if i.item_class.endswith("Meeting.Request")
    ]
    # The request message itself says so too, before and after.
    assert request.fields.get("MyResponseType") == NOT_YET

    (answered,) = await world.mac.ews.accept_item(request.item_id, tentative=True)
    assert answered.get("ResponseClass") == "Success", response_code(answered)

    series = await world.mac.item("calendar", SUBJECT)
    assert _mine(series) == "Tentative"
    assert _mine(await _occurrence(world, series, 2)) == "Tentative"  # inherits the series'
    (event,) = await world.iphone.sync("Calendar")
    assert event.get("ResponseType") == "2"  # the same stored value, as the phone is told it

    (answered,) = await world.mac.ews.accept_item(series.item_id)  # now accept it outright
    assert answered.get("ResponseClass") == "Success", response_code(answered)
    assert _mine(await world.mac.item("calendar", SUBJECT)) == "Accept"


async def test_an_occurrence_answered_on_its_own_has_its_own_response(world: World) -> None:
    series = await _series_of_three(world)
    first = await _occurrence(world, series, 1)
    second = await _occurrence(world, series, 2)
    third = await _occurrence(world, series, 3)

    await world.mac.ews.accept_item(first.item_id)
    await world.mac.ews.accept_item(second.item_id, tentative=True)

    assert _mine(await _occurrence(world, series, 1)) == "Accept"
    assert _mine(await _occurrence(world, series, 2)) == "Tentative"
    assert _mine(await _occurrence(world, series, 3)) == NOT_YET  # nobody answered the third
    assert _mine(await world.mac.item("calendar", SUBJECT)) == NOT_YET  # nor the series
    assert third.fields["CalendarItemType"] == "Occurrence"
    # Answering is what makes an occurrence an exception, on the Mac as on the phone.
    assert (await _occurrence(world, series, 1)).fields["CalendarItemType"] == "Exception"
    (event,) = await world.iphone.sync("Calendar")
    assert event.get("ResponseType") == "5"
    accepted = event.exception("2026-10-20T10:00:00.000Z")
    tentative = event.exception("2026-10-27T11:00:00.000Z")
    assert accepted is not None and accepted["ResponseType"] == "3"
    assert tentative is not None and tentative["ResponseType"] == "2"
    assert event.exception("2026-11-03T11:00:00.000Z") is None  # unanswered: no exception


async def test_the_series_answer_is_kept_by_an_occurrence_answered_otherwise(
    world: World,
) -> None:
    series = await _series_of_three(world)
    await world.mac.ews.accept_item(series.item_id)
    second = await _occurrence(world, series, 2)

    await world.mac.ews.accept_item(second.item_id, tentative=True)

    assert _mine(await world.mac.item("calendar", SUBJECT)) == "Accept"
    assert _mine(await _occurrence(world, series, 1)) == "Accept"
    assert _mine(await _occurrence(world, series, 2)) == "Tentative"


async def test_the_moved_occurrences_of_an_outlook_series(world: World) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first, second = occurrence_infos(series, "ModifiedOccurrences")

    assert _mine(series) == NOT_YET
    await world.mac.ews.accept_item(first["Id"])
    await world.mac.ews.decline_item(second["Id"])

    assert _mine(await _occurrence(world, series, 1)) == "Accept"
    # A declined occurrence is gone from the calendar, so there is nothing to ask it.
    gone = await mac_occurrence(world.mac, series, 2)
    assert response_code(gone) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    assert _mine(await world.mac.item("calendar", SUBJECT)) == NOT_YET


async def test_the_occurrence_request_message_follows_the_occurrence_it_is_about(
    world: World,
) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]
    await world.mac.ews.accept_item(first["Id"])

    requests = {
        item.fields["Start"]: item
        for item in await world.mac.items("inbox")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    }

    # The 27 Oct and series messages are unanswered; the answered 20 Oct one left the Inbox, but
    # is still in Deleted Items and still knows what the user said about its occurrence.
    assert {start: item.fields["MyResponseType"] for start, item in requests.items()} == {
        "2026-10-20T10:00:00Z": NOT_YET,
        "2026-10-27T12:00:00Z": NOT_YET,
    }
    answered = next(
        item
        for item in await world.mac.items("deleteditems")
        if item.item_class == "IPM.Schedule.Meeting.Request"
    )
    assert answered.fields["Start"] == "2026-10-20T11:00:00Z"
    assert answered.fields["MyResponseType"] == "Accept"


async def test_the_organizer_of_a_meeting_is_the_organizer(world: World) -> None:
    (created,) = await world.mac.ews.create_calendar_meeting(
        "Mine",
        "2026-10-20T10:00:00Z",
        "2026-10-20T11:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    assert created.get("ResponseClass") == "Success"

    mine = await world.mac.item("calendar", "Mine")

    assert _mine(mine) == "Organizer"
    assert mine.fields["IsMeeting"] == "true"


async def test_a_personal_appointment_has_no_response_to_a_meeting(world: World) -> None:
    (created,) = await world.mac.ews.create_calendar_meeting(
        "Solo",
        "2026-10-20T10:00:00Z",
        "2026-10-20T11:00:00Z",
        send_meeting_invitations="SendToNone",
    )
    assert created.get("ResponseClass") == "Success"

    solo = await world.mac.item("calendar", "Solo")

    assert solo.fields["IsMeeting"] == "false"
    assert _mine(solo) is None
