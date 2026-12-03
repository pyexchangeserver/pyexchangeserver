"""The tentative copy of a meeting the organizer marked Free is Free.

[MS-OXOCAL] 3.1.4.7.2.2 (and 3.1.4.7.4.2 for an update): the attendee's Meeting object gets
PidLidBusyStatus olTentative, "unless the value of PidLidIntendedBusyStatus is olFree, in which
case it MUST be set to olFree". MS-OXWSMTGS S01_TC09 R16501.
"""

from __future__ import annotations

import pytest

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    deliver_imip,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    item_id_of,
    new_uid,
    one,
    t,
)
from pyexchangeserver.content.imip import Party


@pytest.mark.parametrize(
    ("organizer_status", "copy_status"),
    [
        ("Free", "Free"),
        ("Busy", "Tentative"),
        ("Tentative", "Tentative"),
        ("OOF", "Tentative"),  # only Free is special
    ],
)
async def test_m4_the_unanswered_copy_follows_the_intended_status(
    duo: Fixture,  # noqa: F811
    organizer_status: str,
    copy_status: str,
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), legacy=organizer_status, required=[ATT]))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert request.findtext(t("IntendedFreeBusyStatus")) == organizer_status
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("LegacyFreeBusyStatus")) == copy_status
    assert copy.findtext(t("MyResponseType")) == "NoResponseReceived"


async def test_m4_a_tentative_answer_to_a_free_meeting_stays_free(duo: Fixture) -> None:  # noqa: F811
    """[MS-OXOCAL] 3.1.4.8.2: Tentatively accepting is Tentative "unless ... olFree"."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), legacy="Free", required=[ATT]))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    await att.accept_item(item_id_of(request), tentative=True)
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("LegacyFreeBusyStatus")) == "Free"
    assert copy.findtext(t("MyResponseType")) == "Tentative"


async def test_m4_an_update_that_changes_the_intent_moves_an_unanswered_copy(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(
        org, cal_xml(uid=new_uid(), legacy="Free", required=[ATT], location="A")
    )
    assert (await one(att, "calendar", "IPM.Appointment")).findtext(
        t("LegacyFreeBusyStatus")
    ) == "Free"

    response = await org.call(
        '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AlwaysOverwrite" '
        'SendMeetingInvitationsOrCancellations="SendToAllAndSaveCopy"><m:ItemChanges>'
        f'<t:ItemChange><t:ItemId Id="{org_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="calendar:LegacyFreeBusyStatus"/><t:CalendarItem>'
        "<t:LegacyFreeBusyStatus>Busy</t:LegacyFreeBusyStatus></t:CalendarItem>"
        "</t:SetItemField><t:SetItemField>"
        '<t:FieldURI FieldURI="calendar:Location"/><t:CalendarItem>'
        "<t:Location>B</t:Location></t:CalendarItem></t:SetItemField>"
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    classes = {el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")}
    assert classes == {"Success"}
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("Location")) == "B"
    assert copy.findtext(t("LegacyFreeBusyStatus")) == "Tentative"


async def test_m4_a_transparent_invitation_from_outside_is_free(duo: Fixture) -> None:  # noqa: F811
    """An invitation that says TRANSP:TRANSPARENT (Google's "Free") intends Free
    ([MS-OXCICAL] 2.1.3.1.1.20.34 / .25)."""
    factory, client = duo
    att = ews_as(client, ATT)
    organizer = Party(email="carol@remote.example", name="Carol")
    item = deliver_imip(
        factory,
        ATT,
        method="REQUEST",
        uid=new_uid(),
        sender=organizer.email,
        organizer=organizer,
        attendees=[Party(email=ATT)],
        busy_status=0,
    )
    assert item.message_class == "IPM.Schedule.Meeting.Request"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("LegacyFreeBusyStatus")) == "Free"
