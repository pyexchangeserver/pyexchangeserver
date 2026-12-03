"""DeleteItem of a calendar item must say what becomes of the attendees.

[MS-OXWSCORE] 3.1.4.3 DeleteItem / [MS-OXWSCDATA] ErrorSendMeetingCancellationsRequired: "Occurs
during a DeleteItem call, when the SendMeetingCancellations property is missing from the request and
the item to delete is a calendar item" (MTGS S01_TC21). The spec says calendar item -- not meeting:
a one-off appointment and an occurrence of a series are refused as well. macOS Calendar always
sends the attribute; mail, meeting messages, tasks and contacts need none.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    first_item_id,
    folder_items,
    item_id_of,
    new_uid,
    one,
    t,
)
from pyexchangeserver.ews.soap import NS_M

_REFUSED = "ErrorSendMeetingCancellationsRequired"


def _code(message) -> str:  # type: ignore[no-untyped-def]
    return message.findtext(f"{{{NS_M}}}ResponseCode") or ""


async def test_m8_a_meeting_deleted_without_saying_is_refused(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT]))

    (refused,) = await org.delete_item(org_id)

    assert refused.get("ResponseClass") == "Error"
    assert _code(refused) == _REFUSED
    # nothing happened: the meeting is still there and nobody was told
    assert len(await folder_items(org, "calendar", "IPM.Appointment")) == 1
    assert await folder_items(att, "inbox", "IPM.Schedule.Meeting.Canceled") == []


async def test_m8_a_plain_appointment_needs_the_attribute_too(duo: Fixture) -> None:  # noqa: F811
    """The spec says "calendar item": an appointment with no attendees is one."""
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, org_id = await create(org, cal_xml(uid=new_uid()))

    (refused,) = await org.delete_item(org_id)
    assert _code(refused) == _REFUSED
    for hard in ("HardDelete", "SoftDelete", "MoveToDeletedItems"):
        (again,) = await org.delete_item(org_id, delete_type=hard)
        assert _code(again) == _REFUSED, hard

    (done,) = await org.delete_item(org_id, send_meeting_cancellations="SendToNone")
    assert done.get("ResponseClass") == "Success"
    assert await folder_items(org, "calendar", "IPM.Appointment") == []


async def test_m8_an_occurrence_of_a_series_is_refused_without_the_attribute(
    duo: Fixture,  # noqa: F811
) -> None:
    """MTGS S01_TC21: deleting an occurrence of a recurring item without it."""
    _factory, client = duo
    org = ews_as(client, ORG)
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        f"<t:NumberedRecurrence><t:StartDate>{start:%Y-%m-%d}Z</t:StartDate>"
        "<t:NumberOfOccurrences>4</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    _message, master_id = await create(
        org,
        cal_xml(
            uid=new_uid(),
            start=f"{start:%Y-%m-%dT%H:%M:%S}Z",
            end=f"{start + timedelta(hours=1):%Y-%m-%dT%H:%M:%S}Z",
            recurrence=recurrence,
        ),
        "SendToNone",
    )
    response = await org.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape><m:ItemIds>"
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
        "</m:ItemIds></m:GetItem>"
    )
    occurrence_id = response.find(f".//{t('ItemId')}")
    assert occurrence_id is not None
    occurrence = occurrence_id.get("Id", "")

    (refused,) = await org.delete_item(occurrence)
    assert refused.get("ResponseClass") == "Error" and _code(refused) == _REFUSED

    (done,) = await org.delete_item(occurrence, send_meeting_cancellations="SendToNone")
    assert done.get("ResponseClass") == "Success"


async def test_m8_things_that_are_not_calendar_items_need_no_attribute(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT]))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")  # a meeting MESSAGE
    (done,) = await att.delete_item(item_id_of(request))
    assert done.get("ResponseClass") == "Success"

    (message_created,) = await org.create_item("SaveOnly", subject="Note", body="body", to=[ATT])
    mail_id = first_item_id(message_created)
    (done,) = await org.delete_item(mail_id)
    assert done.get("ResponseClass") == "Success"


async def test_m8_a_batch_is_judged_item_by_item(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, meeting_id = await create(org, cal_xml(uid=new_uid()))
    (mail,) = await org.create_item("SaveOnly", subject="Note", body="body", to=[ATT])
    mail_id = first_item_id(mail)

    refused, done = await org.delete_item(meeting_id, mail_id)

    assert (refused.get("ResponseClass"), _code(refused)) == ("Error", _REFUSED)
    assert done.get("ResponseClass") == "Success"
