"""The online-meeting facts, When and EnhancedLocation round-trip over EWS.

[MS-OXWSMTGS] 2.2.4.6 CalendarItemType: ConferenceType, IsOnlineMeeting, MeetingWorkspaceUrl,
NetShowUrl, When, EnhancedLocation (2013+). The first four ride the invitation as [MS-OXCICAL]
X-MS-OLK-CONFTYPE / -CONFCHECK / -MWSURL / -NETSHOWURL (2.1.3.1.1.20.53 / .52 / .55 / .56), so the
attendee's copy and the meeting request hold them; [MS-OXCICAL] defines no property for the
EnhancedLocation and none for When, so an attendee's copy and the meeting messages are served the
DisplayName their LOCATION gives (Exchange 2013+ only) and no When (MTGS R299 / R1047).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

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
from pyexchangeserver.content.imip import parse_vcalendar
from pyexchangeserver.store import Item, session_scope

WORKSPACE = "https://workspace.example/sites/meeting"
NETSHOW = "https://join.example/meet/xxx"
WHEN = "10/15/2026 9:17:15 PM to 10/15/2026 11:17:15 PM"
ENHANCED = (
    "<t:EnhancedLocation><t:DisplayName>Boardroom</t:DisplayName>"
    "<t:Annotation>second floor</t:Annotation>"
    "<t:PostalAddress><t:Street>1 High St</t:Street><t:City>Leeds</t:City>"
    "<t:Latitude>53.8</t:Latitude><t:LocationSource>PhonebookServices</t:LocationSource>"
    "</t:PostalAddress></t:EnhancedLocation>"
)


def _meeting(*, when: str | None = None, enhanced: str | None = None) -> str:
    return cal_xml(
        uid=new_uid(),
        location="Room 1",
        required=[ATT],
        conference=2,
        online=True,
        workspace=WORKSPACE,
        netshow=NETSHOW,
        when=when,
        enhanced=enhanced,
    )


async def test_m5_the_organizers_copy_serves_back_what_it_was_given(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org = ews_as(client, ORG)
    message, item_id = await create(org, _meeting(when=WHEN, enhanced=ENHANCED), "SendToNone")
    assert message.get("ResponseClass") == "Success"
    _msg, item = await get(org, item_id)
    assert item is not None
    assert item.findtext(t("ConferenceType")) == "2"
    assert item.findtext(t("IsOnlineMeeting")) == "true"
    assert item.findtext(t("MeetingWorkspaceUrl")) == WORKSPACE
    assert item.findtext(t("NetShowUrl")) == NETSHOW
    assert item.findtext(t("When")) == WHEN
    place = item.find(t("EnhancedLocation"))
    assert place is not None
    assert place.findtext(t("DisplayName")) == "Boardroom"
    assert place.findtext(t("Annotation")) == "second floor"
    assert place.findtext(f"{t('PostalAddress')}/{t('LocationSource')}") == "PhonebookServices"
    assert place.findtext(f"{t('PostalAddress')}/{t('Street')}") == "1 High St"


async def test_m5_false_and_zero_round_trip_too(duo: Fixture) -> None:  # noqa: F811
    """MTGS S01_TC01: ConferenceType 0 and IsOnlineMeeting false are values, not absence."""
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, item_id = await create(
        org, cal_xml(uid=new_uid(), conference=0, online=False), "SendToNone"
    )
    _msg, item = await get(org, item_id)
    assert item is not None
    assert item.findtext(t("ConferenceType")) == "0"
    assert item.findtext(t("IsOnlineMeeting")) == "false"


async def test_m5_an_item_with_none_of_it_serves_none_of_it(duo: Fixture) -> None:  # noqa: F811
    """What every Apple client makes: the shape is as it was (no online elements, no When)."""
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, item_id = await create(org, cal_xml(uid=new_uid(), location="Cafe"), "SendToNone")
    _msg, item = await get(org, item_id)
    assert item is not None
    for tag in ("ConferenceType", "IsOnlineMeeting", "MeetingWorkspaceUrl", "NetShowUrl", "When"):
        assert item.find(t(tag)) is None, tag
    assert item.find(t("EnhancedLocation")) is None  # (the organizer's own: nothing was stored)


async def test_m5_the_attendee_gets_the_online_facts_but_not_the_when(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, _meeting(when=WHEN, enhanced=ENHANCED))

    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    copy = await one(att, "calendar", "IPM.Appointment")
    for item in (request, copy):
        assert item.findtext(t("ConferenceType")) == "2"
        assert item.findtext(t("IsOnlineMeeting")) == "true"
        assert item.findtext(t("MeetingWorkspaceUrl")) == WORKSPACE
        assert item.findtext(t("NetShowUrl")) == NETSHOW
        assert item.find(t("When")) is None  # MTGS R299 / R1047
        # no property of [MS-OXCICAL] carries the EnhancedLocation: the invitation's LOCATION is
        # all the attendee has, listed as the DisplayName (2013+)
        place = item.find(t("EnhancedLocation"))
        assert place is not None and place.findtext(t("DisplayName")) == "Room 1"
        assert place.find(t("Annotation")) is None

    with session_scope(factory) as session:
        sent = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        ).all()
        calendars = [bytes(i.mime_blob or b"").decode("utf-8", "replace") for i in sent]
    text = "\n".join(calendars).replace("\r", "")
    assert "X-MS-OLK-CONFTYPE:2" in text and "X-MS-OLK-CONFCHECK:TRUE" in text
    assert f"X-MS-OLK-MWSURL:{WORKSPACE}" in text and "X-MS-OLK-NETSHOWURL:" in text


async def test_m5_a_location_given_only_as_an_enhanced_location_is_the_invitations_location(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT], enhanced=ENHANCED))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert request.findtext(t("Location")) == "Boardroom"
    mine = await one(org, "calendar", "IPM.Appointment")
    assert mine.findtext(t("Location")) == "Boardroom"


async def test_m5_the_meeting_messages_list_the_place_for_a_2013_caller_only(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, _meeting(enhanced=ENHANCED))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    (accepted,) = await att.accept_item(item_id_of(request))
    assert accepted.get("ResponseClass") == "Success"
    response = await one(org, "inbox", "IPM.Schedule.Meeting.Resp")
    # (the answer is about the organizer's own meeting, whose EnhancedLocation is stored)
    assert response.findtext(f"{t('EnhancedLocation')}/{t('DisplayName')}") == "Boardroom"
    (cancelled,) = await org.cancel_calendar_item(org_id)
    assert cancelled.get("ResponseClass") == "Success"
    cancellation = await one(att, "inbox", "IPM.Schedule.Meeting.Canceled")
    assert cancellation.findtext(f"{t('EnhancedLocation')}/{t('DisplayName')}") == "Room 1"

    # An Exchange 2010 caller's schema has no EnhancedLocation: it is not sent one.
    old = ews_as(client, ATT, "Exchange2010_SP2")
    (message,) = await old.get_item(item_id_of(cancellation), shape="AllProperties")
    served = message.find(f".//{t('MeetingCancellation')}")
    assert served is not None and served.find(t("EnhancedLocation")) is None


@pytest.mark.parametrize("version", ["Exchange2007_SP1", "Exchange2010_SP2"])
async def test_m5_an_older_caller_is_served_no_2013_elements(duo: Fixture, version: str) -> None:  # noqa: F811
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, org_id = await create(org, _meeting(enhanced=ENHANCED), "SendToNone")
    old = ews_as(client, ORG, version)
    (message,) = await old.get_item(org_id, shape="AllProperties")
    item = message.find(f".//{t('CalendarItem')}")
    assert item is not None
    assert item.find(t("EnhancedLocation")) is None
    assert item.find(t("StartWallClock")) is None
    # ConferenceType and the rest are 2007-era elements
    assert item.findtext(t("ConferenceType")) == "2"


async def test_m5_an_update_of_the_online_facts_reaches_the_attendees(duo: Fixture) -> None:  # noqa: F811
    """A new Meeting Workspace is something the attendees are told: UpdateItem sends it on."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, _meeting())
    response = await org.call(
        '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AlwaysOverwrite" '
        'SendMeetingInvitationsOrCancellations="SendToAllAndSaveCopy"><m:ItemChanges>'
        f'<t:ItemChange><t:ItemId Id="{org_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="calendar:MeetingWorkspaceUrl"/><t:CalendarItem>'
        "<t:MeetingWorkspaceUrl>https://workspace.example/new</t:MeetingWorkspaceUrl>"
        "</t:CalendarItem></t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    assert {e.get("ResponseClass") for e in response.iter() if e.get("ResponseClass")} == {
        "Success"
    }
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("MeetingWorkspaceUrl")) == "https://workspace.example/new"
    mails = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert len(mails) == 1  # (the update replaced the first request)


def test_m5_the_invitation_parser_reads_the_online_facts() -> None:
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:u1",
            "DTSTART:20261102T100000Z",
            "DTEND:20261102T110000Z",
            "X-MS-OLK-CONFTYPE:1",
            "X-MS-OLK-CONFCHECK:TRUE",
            "X-MS-OLK-MWSURL:https://w.example/a\\,b",
            "X-MS-OLK-NETSHOWURL:https://n.example/x",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    parsed = parse_vcalendar(text)
    assert parsed["conftype"] == "1" and parsed["confcheck"] == "1"
    assert parsed["mwsurl"] == "https://w.example/a,b"
    assert parsed["netshowurl"] == "https://n.example/x"
    assert "x-ms-olk-conftype" not in parsed
