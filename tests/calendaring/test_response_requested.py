"""IsResponseRequested reaches the attendee's calendar copy.

[MS-OXOCAL] 3.1.4.7.2.2 (the Meeting object copies the request's properties, 2.2.1.36
PidTagResponseRequested among them); MS-OXWSMTGS R737.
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
    get,
    item_id_of,
    new_uid,
    one,
    t,
)

# --------------------------------------------------------------------------- M1


async def test_m1_a_request_that_asked_for_no_answers_leaves_a_copy_that_asks_for_none(
    duo: Fixture,  # noqa: F811
) -> None:
    """[MS-OXOCAL] 3.1.4.7.2.2: the attendee's Meeting object copies the request's properties,
    PidTagResponseRequested (2.2.1.36) among them; [MS-OXWSMTGS] R737."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    message, _id = await create(
        org, cal_xml(uid=uid, resp_req=False, required=[ATT], location="Room 1")
    )
    assert message.get("ResponseClass") == "Success"

    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert request.findtext(t("IsResponseRequested")) == "false"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsResponseRequested")) == "false"


async def test_m1_the_default_still_asks_for_answers(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT]))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert request.findtext(t("IsResponseRequested")) == "true"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsResponseRequested")) == "true"


async def test_m1_the_answered_copy_keeps_it_too(duo: Fixture) -> None:  # noqa: F811
    """Accepting rebuilds the copy from the request (refresh_appointment): it must not forget."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), resp_req=False, required=[ATT]))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    (accepted,) = await att.accept_item(item_id_of(request))
    assert accepted.get("ResponseClass") == "Success"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsResponseRequested")) == "false"
    assert copy.findtext(t("MyResponseType")) == "Accept"


async def test_m1_an_update_that_turns_answers_on_reaches_the_copy(duo: Fixture) -> None:  # noqa: F811
    """The flag is the organizer's: a later version of the meeting restates it on the copy."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), resp_req=False, required=[ATT]))
    assert (await one(att, "calendar", "IPM.Appointment")).findtext(
        t("IsResponseRequested")
    ) == "false"
    update = (
        '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AlwaysOverwrite" '
        'SendMeetingInvitationsOrCancellations="SendToAllAndSaveCopy"><m:ItemChanges>'
        f'<t:ItemChange><t:ItemId Id="{org_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="calendar:IsResponseRequested"/><t:CalendarItem>'
        "<t:IsResponseRequested>true</t:IsResponseRequested></t:CalendarItem>"
        "</t:SetItemField><t:SetItemField>"
        '<t:FieldURI FieldURI="calendar:Location"/><t:CalendarItem>'
        "<t:Location>Room 9</t:Location></t:CalendarItem></t:SetItemField>"
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await org.call(update)
    classes = {el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")}
    assert classes == {"Success"}
    copies = await folder_items(att, "calendar", "IPM.Appointment")
    assert len(copies) == 1
    assert copies[0].findtext(t("IsResponseRequested")) == "true"
    _message, fresh = await get(att, item_id_of(copies[0]))
    assert fresh is not None and fresh.findtext(t("Location")) == "Room 9"
