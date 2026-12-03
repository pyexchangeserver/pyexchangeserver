"""The rest of the Exchange 2013 meeting shape: wall clocks, the request's TimeZone,
the intended status on the attendee's copy, the reply time, and no Resources on a received copy.

[MS-OXWSMTGS] 2.2.4.6 / 2.2.4.17: StartWallClock / EndWallClock (Exchange 2013+, "the start time
of the calendar item" in the item's own zone), TimeZone ("a text description of a time zone"),
IntendedFreeBusyStatus (2013+, how the organizer wants the meeting to show up in the attendee's
calendar), AppointmentReplyTime; [MS-OXOCAL] 2.2.4.10.7: a Resource recipient (0x03) is "only on
the Meeting object in the organizer's Calendar folder".
"""

from __future__ import annotations

import pytest

from meeting_fidelity_support import (
    ATT,
    ORG,
    ROOM,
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

LONDON = (
    '<t:MeetingTimeZone TimeZoneName="GMT Standard Time"><t:BaseOffset>PT0S</t:BaseOffset>'
    "<t:Standard><t:Bias>PT0S</t:Bias><t:Time>02:00:00</t:Time><t:DayOrder>5</t:DayOrder>"
    "<t:Month>10</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:Standard>"
    "<t:Daylight><t:Bias>-PT1H</t:Bias><t:Time>01:00:00</t:Time><t:DayOrder>5</t:DayOrder>"
    "<t:Month>3</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek></t:Daylight></t:MeetingTimeZone>"
)


async def test_m6_the_wall_clock_is_the_time_on_the_clock_of_the_items_zone(
    duo: Fixture,  # noqa: F811
) -> None:
    """A July meeting at 09:00Z in London is 10:00 on the wall; a zone-less one is UTC's clock."""
    _factory, client = duo
    org = ews_as(client, ORG, "Exchange2007_SP1")  # the Mac's dialect names the zone (2007 form)
    _msg, london_id = await create(
        ews_as(client, ORG, "Exchange2007_SP1"),
        cal_xml(
            uid=new_uid(),
            start="2026-07-27T09:00:00Z",
            end="2026-07-27T10:30:00Z",
            zone=LONDON,
        ),
        "SendToNone",
    )
    _msg, plain_id = await create(
        org,
        cal_xml(uid=new_uid(), start="2026-11-02T09:00:00Z", end="2026-11-02T10:00:00Z"),
        "SendToNone",
    )
    new = ews_as(client, ORG, "Exchange2013_SP1")
    (london,) = await new.get_item(london_id, shape="AllProperties")
    (plain,) = await new.get_item(plain_id, shape="AllProperties")
    item = london.find(f".//{t('CalendarItem')}")
    other = plain.find(f".//{t('CalendarItem')}")
    assert item is not None and other is not None
    assert item.findtext(t("Start")) == "2026-07-27T09:00:00Z"  # (the instant is as ever)
    assert item.findtext(t("StartWallClock")) == "2026-07-27T10:00:00"
    assert item.findtext(t("EndWallClock")) == "2026-07-27T11:30:00"
    assert other.findtext(t("StartWallClock")) == "2026-11-02T09:00:00"
    assert other.findtext(t("EndWallClock")) == "2026-11-02T10:00:00"


@pytest.mark.parametrize("version", ["Exchange2007_SP1", "Exchange2010_SP2"])
async def test_m6_older_callers_have_no_wall_clock(duo: Fixture, version: str) -> None:  # noqa: F811
    _factory, client = duo
    org = ews_as(client, ORG)
    _msg, item_id = await create(org, cal_xml(uid=new_uid()), "SendToNone")
    (message,) = await ews_as(client, ORG, version).get_item(item_id, shape="AllProperties")
    item = message.find(f".//{t('CalendarItem')}")
    assert item is not None
    assert item.find(t("StartWallClock")) is None and item.find(t("EndWallClock")) is None


async def test_m6_the_meeting_request_carries_the_wall_clock_and_a_time_zone_text(
    duo: Fixture,  # noqa: F811
) -> None:
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(
        org,
        cal_xml(
            uid=new_uid(),
            start="2026-11-02T09:00:00Z",
            end="2026-11-02T10:00:00Z",
            required=[ATT],
        ),
    )
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert request.findtext(t("TimeZone")) == "(UTC) Coordinated Universal Time"
    assert request.findtext(t("StartWallClock")) == "2026-11-02T09:00:00"
    assert request.findtext(t("EndWallClock")) == "2026-11-02T10:00:00"
    # (an Exchange 2010 caller's MeetingRequest has no wall clock, but the TimeZone text is old)
    old = ews_as(client, ATT, "Exchange2010_SP2")
    (message,) = await old.get_item(item_id_of(request), shape="AllProperties")
    served = message.find(f".//{t('MeetingRequest')}")
    assert served is not None and served.find(t("StartWallClock")) is None
    assert served.findtext(t("TimeZone")) == "(UTC) Coordinated Universal Time"


@pytest.mark.parametrize("intended", ["Free", "Busy", "Tentative", "OOF", "WorkingElsewhere"])
async def test_m6_the_attendees_copy_says_what_the_organizer_intends(
    duo: Fixture,  # noqa: F811
    intended: str,
) -> None:
    """MTGS S01_TC10-15 R703 (OOF); [MS-OXWSMTGS] 2.2.4.6 IntendedFreeBusyStatus (2013+)."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), legacy=intended, required=[ATT]))
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IntendedFreeBusyStatus")) == intended
    old = ews_as(client, ATT, "Exchange2010_SP2")
    (message,) = await old.get_item(item_id_of(copy), shape="AllProperties")
    served = message.find(f".//{t('CalendarItem')}")
    assert served is not None and served.find(t("IntendedFreeBusyStatus")) is None
    # the organizer's own copy intends nothing for anyone
    mine = await one(org, "calendar", "IPM.Appointment")
    assert mine.find(t("IntendedFreeBusyStatus")) is None


async def test_m6_the_reply_time_is_there_once_the_attendee_has_answered(
    duo: Fixture,  # noqa: F811
) -> None:
    """MTGS S01_TC08 R205: AppointmentReplyTime on the answered copy (EAS stamps it already)."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT]))
    assert (await one(att, "calendar", "IPM.Appointment")).find(t("AppointmentReplyTime")) is None
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    (accepted,) = await att.accept_item(item_id_of(request))
    assert accepted.get("ResponseClass") == "Success"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("AppointmentReplyTime"))
    assert copy.findtext(t("MyResponseType")) == "Accept"


async def test_m6_a_received_copy_lists_no_resources_but_the_organizers_does(
    duo: Fixture,  # noqa: F811
) -> None:
    """[MS-OXOCAL] 2.2.4.10.7: Resource recipients are "only on the Meeting object in the
    organizer's Calendar folder" (MTGS S01_TC08 R191, S01_TC02 R319)."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(
        org, cal_xml(uid=new_uid(), required=[ATT], resources=[ROOM]), "SendToAllAndSaveCopy"
    )
    mine = await one(org, "calendar", "IPM.Appointment")
    assert mine.find(f"{t('Resources')}/{t('Attendee')}") is not None
    sent = await one(org, "sentitems", "IPM.Schedule.Meeting.Request")
    assert sent.find(f"{t('Resources')}/{t('Attendee')}") is not None
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    copy = await one(att, "calendar", "IPM.Appointment")
    assert request.find(t("Resources")) is None
    assert copy.find(t("Resources")) is None
    # the people who ARE attendees are all still there
    assert copy.find(f"{t('RequiredAttendees')}/{t('Attendee')}") is not None


async def test_m6_an_invitation_from_outside_keeps_its_room(duo: Fixture) -> None:  # noqa: F811
    """A request that came in as iCalendar from another system lists the room its
    ATTENDEE;CUTYPE=RESOURCE line imports as ([MS-OXCICAL] 2.1.3.1.1.20.2: type 0x03): only a
    meeting organized on this server hides it from its attendees."""
    factory, client = duo
    att = ews_as(client, ATT)
    organizer = Party(email="carol@remote.example", name="Carol")
    deliver_imip(
        factory,
        ATT,
        method="REQUEST",
        uid=new_uid(),
        sender=organizer.email,
        organizer=organizer,
        attendees=[
            Party(email=ATT, name="Andy"),
            Party(email="room4@resource.example", name="HQ Room 4", attendee_type=3),
        ],
    )
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    copy = await one(att, "calendar", "IPM.Appointment")
    for item in (request, copy):
        room = item.find(f"{t('Resources')}/{t('Attendee')}/{t('Mailbox')}/{t('EmailAddress')}")
        assert room is not None and room.text == "room4@resource.example"
