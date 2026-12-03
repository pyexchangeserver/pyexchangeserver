"""The Mac's online-meeting facts survive the iPhone's edits of the same meeting.

ConferenceType, IsOnlineMeeting, MeetingWorkspaceUrl, NetShowUrl and the EnhancedLocation have no
[MS-ASCAL] tag, so the phone never sees or sends them; an EAS Change that resends the whole item
must not lose them for the Mac (the bag-only rows are not the phone's to rewrite).
"""

from __future__ import annotations

from scenarios.devices import World, meeting


async def test_m5_a_phone_edit_leaves_the_macs_online_facts_alone(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Webinar</t:Subject><t:Start>2026-07-27T09:00:00Z</t:Start>"
        "<t:End>2026-07-27T10:00:00Z</t:End>"
        "<t:ConferenceType>1</t:ConferenceType>"
        "<t:IsOnlineMeeting>true</t:IsOnlineMeeting>"
        "<t:MeetingWorkspaceUrl>https://ws.example/a</t:MeetingWorkspaceUrl>"
        "<t:NetShowUrl>https://join.example/b</t:NetShowUrl>",
    )
    before = await world.mac.item("calendar", "Webinar")
    assert before.fields["ConferenceType"] == "1"
    (event,) = (await world.iphone.sync("Calendar")).added
    assert event.subject == "Webinar"

    await world.iphone.change(
        "Calendar",
        event.server_id,
        meeting("Webinar (retitled)", "20260727T090000Z", "20260727T100000Z"),
    )

    after = await world.mac.item("calendar", "Webinar (retitled)")
    assert after.fields["ConferenceType"] == "1"
    assert after.fields["IsOnlineMeeting"] == "true"
    assert after.fields["MeetingWorkspaceUrl"] == "https://ws.example/a"
    assert after.fields["NetShowUrl"] == "https://join.example/b"
