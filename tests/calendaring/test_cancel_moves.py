"""CancelCalendarItem moves the organizer's meeting to Deleted Items.

[MS-OXWSMTGS] 2.2.4.6 AppointmentState 5: "the meeting corresponding to the organizer's calendar
item has been cancelled. This value is found in the Deleted Items folder of the organizer";
MTGS S02_TC01. The code used to leave it on the calendar and rely on a follow-up DeleteItem.
"""

from __future__ import annotations

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    folder_items,
    item_id_of,
    new_uid,
    one,
    t,
)


async def test_m7_the_cancelled_meeting_leaves_the_calendar_for_deleted_items(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    _message, org_id = await create(org, cal_xml(uid=uid, required=[ATT], location="A"))
    assert len(await folder_items(att, "calendar", "IPM.Appointment")) == 1

    (cancelled,) = await org.cancel_calendar_item(org_id)
    assert cancelled.get("ResponseClass") == "Success"

    assert await folder_items(org, "calendar", "IPM.Appointment") == []
    kept = await one(org, "deleteditems", "IPM.Appointment")
    assert kept.findtext(t("UID")) == uid
    assert kept.findtext(t("AppointmentState")) == "5"  # cancelled, organizer's (R740)
    assert kept.findtext(t("IsCancelled")) == "true"
    assert item_id_of(kept) != org_id  # a soft move: a new ItemId, the old one is gone
    (gone,) = await org.get_item(org_id)
    assert gone.get("ResponseClass") == "Error"
    # and the attendees were told (the CANCEL reached the attendee's calendar copy)
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsCancelled")) == "true"
    assert copy.findtext(t("AppointmentState")) == "7"


async def test_m7_the_save_copy_disposition_still_files_the_cancellation(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT]))
    (cancelled,) = await org.cancel_calendar_item(org_id)
    assert cancelled.get("ResponseClass") == "Success"
    sent = await folder_items(org, "sentitems", "IPM.Schedule.Meeting.Canceled")
    assert len(sent) == 1


async def test_m7_a_cancelled_meeting_is_not_cancelled_twice(duo: Fixture) -> None:  # noqa: F811
    """After the move the old id is gone: a second CancelCalendarItem on it is an item-not-found,
    and the attendees are not sent a second CANCEL."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT]))
    await org.cancel_calendar_item(org_id)
    (again,) = await org.cancel_calendar_item(org_id)
    assert again.get("ResponseClass") == "Error"
    cancellations = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Canceled")
    assert len(cancellations) == 1
