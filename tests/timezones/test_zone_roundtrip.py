"""b19-02: the zone an organizer mails a meeting in is the zone the attendee's copy is placed in.

Every non-UTC Windows zone the server knows: the stored blob of a meeting in it is spelled as an
iMIP message the way :func:`~pyexchangeserver.meetings.enqueue_invite` writes a SINGLE meeting
(local wall time, ``TZID``, ``VTIMEZONE``; [MS-OXCICAL] 2.1.3.1.1.20.8 / .10), and the inbound parse
of that message gives back the same instant and a blob that names the same zone -- so the
attendee's EWS ``StartTimeZone`` and EAS ``Timezone`` are the organizer's, for any zone, not just
the three of ``tests/device/scenarios/test_attendee_zone.py``.
"""

from __future__ import annotations

import pytest

from pyexchangeserver import meetings
from pyexchangeserver.content.calzone import identify, zone_for_name, zone_from_blob
from pyexchangeserver.content.imip import Party, build_vcalendar, parse_vcalendar
from pyexchangeserver.content.windows_zones import WINDOWS_TZ
from pyexchangeserver.content.wintz import local_compact

#: Mon 13 July 2026, 09:00-10:00 UTC: inside the daylight season of the northern zones and the
#: standard season of the southern ones.
START, END = "20260713T090000Z", "20260713T100000Z"

ZONES = sorted(
    {
        row.windows_id
        for row in WINDOWS_TZ
        if (zone := zone_for_name(row.windows_id, 2026)) is not None and not zone.rules.is_utc
    }
)


def test_the_table_has_the_zones_the_issue_names() -> None:
    assert {"GMT Standard Time", "Pacific Standard Time", "W. Europe Standard Time"} <= set(ZONES)
    assert len(ZONES) > 100  # the whole table, not a sample


@pytest.mark.parametrize("windows_id", ZONES)
def test_a_single_meeting_in_any_zone_is_placed_in_that_zone(windows_id: str) -> None:
    organizer_zone = zone_for_name(windows_id, 2026)
    assert organizer_zone is not None

    spelling = meetings._zone_spelling(organizer_zone.blob)  # noqa: SLF001
    assert spelling is not None, "a zoned meeting must be written in its zone"
    rules, tzid, vtimezone = spelling
    message = build_vcalendar(
        uid="b19-roundtrip",
        dtstamp="20260701T000000Z",
        dtstart=local_compact(START, rules),
        dtend=local_compact(END, rules),
        summary="Zoned",
        organizer=Party(email="organizer@example.test"),
        attendees=[Party(email="attendee@example.test")],
        tzid=tzid,
        vtimezone=vtimezone,
    )
    assert f"DTSTART;TZID={tzid}:" in message and f"TZID:{tzid}\r\n" in message

    placed = parse_vcalendar(message)
    assert placed["dtstart"] == START and placed["dtend"] == END  # the instant, untouched
    blob = placed.get("timezone")
    assert blob, "the attendee's copy got no zone"
    attendee_zone = zone_from_blob(blob)
    assert attendee_zone is not None
    assert identify(attendee_zone, 2026).id == identify(organizer_zone, 2026).id
