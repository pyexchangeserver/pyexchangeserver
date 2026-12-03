"""The iPhone organizes a meeting with a local and an external attendee.

Catalogue: Calendar, "Organizer: invite local (user-b) + external (Gmail) attendees" -> "invites
arrive; Gmail accepts (Date/Message-ID, TZID)". At EAS 16.x the phone sends no mail itself: the
server fans the invitation out, so what user-b's Mac shows and what Gmail is sent are both our
doing. Gmail's checks that bit us before are asserted here: a Date and a Message-ID on the
message, the iMIP part carrying LOCATION / DESCRIPTION / a real TZID for a series, and the
very same message reaching the local and the remote attendee.
"""

from __future__ import annotations

import re

from pyexchangeserver.content.tzblob import encode_timezone
from scenarios.devices import SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"  # Mon 27 Jul 2026


async def test_c13_invites_reach_the_local_and_the_external_attendee(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Planning",
            START,
            END,
            attendees=[SECOND_ADDRESS, GMAIL],
            location="Boardroom",
            notes="Agenda: roadmap",
        ),
    )

    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    (to_gmail,) = world_ab.relayed()
    assert to_gmail.to == [GMAIL]  # the local attendee is delivered, never relayed
    for mail in (to_b, to_gmail):
        assert mail.method == "REQUEST" and mail.sequence == 0
        assert mail.headers["Date"] and mail.headers["Message-ID"]
        assert "LOCATION:Boardroom" in mail.ical
        assert "DESCRIPTION:Agenda: roadmap" in mail.ical
        assert mail.attendees() == [SECOND_ADDRESS, GMAIL]
    assert to_b.headers["Message-ID"] == to_gmail.headers["Message-ID"]  # one message, two copies

    # user-b's Mac: the request in the Inbox and the tentative meeting on the calendar.
    other = world_ab.others[SECOND_ADDRESS]
    request = await other.item("inbox", "Planning")
    assert request.item_class == "IPM.Schedule.Meeting.Request"
    tentative = await other.item("calendar", "Planning")
    assert tentative.fields["Location"] == "Boardroom"

    # The organizer's own Mac sees a meeting, not a plain appointment.
    assert (await world_ab.mac.item("calendar", "Planning")).fields["IsMeeting"] == "true"


async def test_c13_a_weekly_series_carries_its_zone_to_gmail(world_ab: World) -> None:
    london = encode_timezone("Europe/London", year=2026)
    await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Weekly planning",
            "20260713T090000Z",  # 10:00 BST
            "20260713T100000Z",
            attendees=[GMAIL],
            timezone=london,
            weekly=True,
            location="Room 1",
        ),
    )
    (invite,) = world_ab.relayed()
    assert invite.headers["Date"] and invite.headers["Message-ID"]
    # Local 10:00 BST, in a zone the message itself defines (an anonymous EAS blob has no
    # IANA name; the synthesized TZID is resolved by the VTIMEZONE that travels with it).
    zone = re.search(r"DTSTART;TZID=([^:]+):20260713T100000", invite.ical)
    assert zone is not None
    assert f"BEGIN:VTIMEZONE\nTZID:{zone.group(1)}\n" in invite.ical
    assert "RRULE:FREQ=WEEKLY" in invite.ical
