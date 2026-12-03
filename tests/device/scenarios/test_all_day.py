"""The same all-day event on the Mac, the iPhone and the iMIP invite.

The live repro (2026-10-14): the Mac, in London, made an all-day event on 22 October. It sent
``Start 2026-10-21T23:00:00Z`` / ``End 2026-10-22T23:00:00Z`` in ``GMT Standard Time``
(``tests/fixtures/exchangesync844-createitem-allday-london.req.xml``, verbatim), the server kept
the instants and dropped the zone, and every other zone read the 21st. The owner's model
the server keeps the date range and the zone the client gave; EWS serves the
instants of local midnight in that zone, EAS 16.x the dates with no zone ([MS-ASCAL] 2.2.2.1), and
an invitation goes out as ``VALUE=DATE``.

The expected instants are first principles: London is BST (UTC+1) until Sunday 25 October 02:00,
GMT after, so its 22 October starts at 21 Oct 23:00Z and its 26 October at 26 Oct 00:00Z.
"""

from __future__ import annotations

import re
from pathlib import Path
from xml.etree.ElementTree import Element as XmlElement

from sqlalchemy import select

from pyexchangeserver.admin import repair_all_day
from pyexchangeserver.content.calzone import identify, zone_from_blob
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import (
    World,
    iphone_resolve,
    mac_availability,
    mac_edit_occurrence,
    mac_occurrence,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    set_field,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
LONDON = encode_timezone("Europe/London", year=2026)
ZONES = '<t:StartTimeZone Id="GMT Standard Time"/><t:EndTimeZone Id="GMT Standard Time"/>'


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _macs_all_day_fields(subject: str | None = None) -> str:
    """The children of the t:CalendarItem the Mac really sent (AD1: 22 October, London)."""
    text = (FIXTURES / "exchangesync844-createitem-allday-london.req.xml").read_text("utf-8")
    match = re.search(r"<t:CalendarItem>(.*)</t:CalendarItem>", text)
    assert match is not None
    fields = match.group(1)
    return fields.replace("pyx AD1 all-day 22 Oct", subject) if subject else fields


def _zone_ids(node: XmlElement, tags: tuple[str, ...]) -> list[str | None]:
    found: list[str | None] = []
    for tag in tags:
        element = node.find(_t(tag))
        found.append(None if element is None else (element.get("Id") or element.text))
    return found


def _phone_all_day(
    subject: str,
    start: str,
    end: str,
    *,
    uid: str,
    timezone: str | None = None,
    recurrence: dict[str, str] | None = None,
) -> Element:
    """An all-day event as iOS 16.x sends it: dates with no time of day, and no TimeZone
    ([MS-ASCAL] 2.2.2.1) unless ``timezone`` says it sent one all the same."""
    data = Element("AirSync", "ApplicationData")
    if timezone is not None:
        data.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "1"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("UID", uid),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    if recurrence is not None:
        holder = data.add(Element("Calendar", "Recurrence"))
        for tag, value in recurrence.items():
            holder.add(Element("Calendar", tag, text=value))
    return data


# --------------------------------------------------------------------------- #
# The repro: one event, three readers
# --------------------------------------------------------------------------- #


async def test_x01_the_macs_london_all_day_event_is_the_22nd_on_the_iphone(world: World) -> None:
    await world.mac.create("CalendarItem", _macs_all_day_fields())

    (event,) = (await world.iphone.sync("Calendar")).added

    assert event.get("AllDayEvent") == "1"
    assert event.get("StartTime") == "20261022T000000Z"  # the 22nd, not 21 October 23:00Z
    assert event.get("EndTime") == "20261023T000000Z"
    assert event.get("Timezone") is None  # [MS-ASCAL] 2.2.2.1: no TimeZone on an all-day event


async def test_x01_the_mac_reads_its_own_event_back_in_its_own_zone(world: World) -> None:
    await world.mac.create("CalendarItem", _macs_all_day_fields())

    for mac, zone_elements in (
        (world.mac, ["MeetingTimeZone"]),
        (world.mac_2013, ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]),
    ):
        event = await mac.item("calendar", "pyx AD1 all-day 22 Oct")
        assert event.fields["IsAllDayEvent"] == "true"
        assert event.fields["Start"] == "2026-10-21T23:00:00Z"
        assert event.fields["End"] == "2026-10-22T23:00:00Z"
        names = [c.tag.rsplit("}", 1)[-1] for c in event.node]
        assert [n for n in names if "TimeZone" in n] == zone_elements
    modern = await world.mac_2013.item("calendar", "pyx AD1 all-day 22 Oct")
    assert _zone_ids(modern.node, ("StartTimeZone", "EndTimeZone")) == ["GMT Standard Time"] * 2


async def test_x01_an_invitation_for_the_macs_all_day_event_goes_out_as_dates(
    world: World,
) -> None:
    """The third reader (E12's Outlook.com): ``VALUE=DATE`` for the 22nd, not instants."""
    (created,) = await world.mac_2013.ews.create_calendar_meeting(
        "Offsite",
        "2026-10-21T23:00:00Z",
        "2026-10-22T23:00:00Z",
        required=["sam@gmail.example"],
        zone_xml=ZONES,
        all_day=True,
    )
    assert created.get("ResponseClass") == "Success"

    (invite,) = world.relayed()

    assert invite.line("DTSTART") == "DTSTART;VALUE=DATE:20261022"
    assert invite.line("DTEND") == "DTEND;VALUE=DATE:20261023"
    assert not invite.lines("TZID")  # a date has no zone


async def test_x01_the_dst_change_day_stays_one_date_on_every_reader(world: World) -> None:
    """AD2 (Sunday 25 October, 25 hours long in London), as captured."""
    text = (FIXTURES / "exchangesync844-createitem-allday-dst-change-day.req.xml").read_text(
        encoding="utf-8"
    )
    match = re.search(r"<t:CalendarItem>(.*)</t:CalendarItem>", text)
    assert match is not None
    await world.mac.create("CalendarItem", match.group(1))

    (event,) = (await world.iphone.sync("Calendar")).added
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261025T000000Z",
        "20261026T000000Z",
    )
    on_the_mac = await world.mac_2013.item("calendar", "pyx AD2 all-day on DST change day 25 Oct")
    assert on_the_mac.fields["Start"] == "2026-10-24T23:00:00Z"
    assert on_the_mac.fields["End"] == "2026-10-26T00:00:00Z"


# --------------------------------------------------------------------------- #
# Made on the phone
# --------------------------------------------------------------------------- #


async def test_x01_an_iphone_all_day_event_is_in_utc_for_the_mac(world: World) -> None:
    """No zone was ever named for it: its dates are UTC midnights, and the Mac is told so."""
    await world.iphone.add(
        "Calendar",
        _phone_all_day("Holiday", "20261022T000000Z", "20261023T000000Z", uid="x01-phone"),
    )

    event = await world.mac_2013.item("calendar", "Holiday")

    assert event.fields["Start"] == "2026-10-22T00:00:00Z"
    assert event.fields["End"] == "2026-10-23T00:00:00Z"
    assert _zone_ids(event.node, ("StartTimeZone", "StartTimeZoneId")) == ["UTC", "UTC"]


async def test_x01_a_phone_that_sends_its_zone_with_an_all_day_event_is_not_told_it_back(
    world: World,
) -> None:
    """A non-conformant 16.x client (a TimeZone with an all-day event) has it kept as the zone the
    client gave -- the Mac gets it in that zone -- but the phone is served none ([MS-ASCAL])."""
    await world.iphone.add(
        "Calendar",
        _phone_all_day(
            "Holiday", "20261022T000000Z", "20261023T000000Z", uid="x01-zoned", timezone=LONDON
        ),
    )

    (event,) = (await world.iphone.resync("Calendar")).added
    assert event.get("Timezone") is None
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    on_the_mac = await world.mac_2013.item("calendar", "Holiday")
    assert on_the_mac.fields["Start"] == "2026-10-21T23:00:00Z"
    assert _zone_ids(on_the_mac.node, ("StartTimeZone",)) == ["GMT Standard Time"]


async def test_x01_an_old_style_all_day_add_with_local_midnight_instants_is_read_for_its_day(
    world: World,
) -> None:
    """A 14.x-shaped client: the device's TimeZone and midnight in it, written in UTC. The server
    keeps the day (and the zone, for EWS), and tells the phone what it kept: it holds the
    instants it sent until the next Sync sends the item back."""
    await world.iphone.add(
        "Calendar",
        _phone_all_day(
            "Holiday", "20261021T230000Z", "20261022T230000Z", uid="x01-old", timezone=LONDON
        ),
    )

    (event,) = (await world.iphone.sync("Calendar")).changed  # the echo of what was kept

    assert event.data is not None  # (``fields`` keeps what the phone sent: read what was served)
    assert event.data.find("Timezone") is None
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    on_the_mac = await world.mac_2013.item("calendar", "Holiday")
    assert on_the_mac.fields["Start"] == "2026-10-21T23:00:00Z"  # London's own midnight


async def test_x01_a_timed_event_turned_all_day_stops_serving_its_zone(world: World) -> None:
    """The Change that makes a London event all-day sends the dates and no TimeZone; the old
    zone is not served any more (it used to ride along with an all-day event), and the Mac still
    gets the London local midnights."""
    server_id = await world.iphone.add(
        "Calendar",
        _timed("Dentist", "20261022T140000Z", "20261022T150000Z", uid="x01-k58", timezone=LONDON),
    )
    assert world.iphone.view("Calendar")[0].get("Timezone") == LONDON

    await world.iphone.change(
        "Calendar",
        server_id,
        _phone_all_day("Dentist", "20261022T000000Z", "20261023T000000Z", uid="x01-k58"),
    )

    (event,) = (await world.iphone.resync("Calendar")).added
    assert event.get("AllDayEvent") == "1"
    assert event.get("Timezone") is None  # it served the London blob before
    on_the_mac = await world.mac_2013.item("calendar", "Dentist")
    assert on_the_mac.fields["IsAllDayEvent"] == "true"
    assert on_the_mac.fields["Start"] == "2026-10-21T23:00:00Z"  # the zone it had is kept
    assert on_the_mac.fields["End"] == "2026-10-22T23:00:00Z"


async def test_x01_a_change_that_only_flips_all_day_takes_the_days_the_event_touched(
    world: World,
) -> None:
    server_id = await world.iphone.add(
        "Calendar",
        _timed("Dentist", "20261022T140000Z", "20261022T150000Z", uid="x01-flip", timezone=LONDON),
    )
    flip = Element("AirSync", "ApplicationData")
    flip.add(Element("Calendar", "AllDayEvent", text="1"))

    await world.iphone.change("Calendar", server_id, flip)

    (event,) = (await world.iphone.resync("Calendar")).added
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert event.get("Timezone") is None


async def test_x01_an_all_day_event_turned_timed_serves_its_zone_again(world: World) -> None:
    server_id = await world.iphone.add(
        "Calendar",
        _phone_all_day(
            "Holiday", "20261022T000000Z", "20261023T000000Z", uid="x01-back", timezone=LONDON
        ),
    )
    await world.iphone.change(
        "Calendar",
        server_id,
        _timed("Holiday", "20261022T090000Z", "20261022T100000Z", uid="x01-back", timezone=LONDON),
    )

    (event,) = (await world.iphone.resync("Calendar")).added

    assert event.get("AllDayEvent") == "0"
    assert event.get("Timezone") == LONDON
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261022T090000Z",
        "20261022T100000Z",
    )


def _timed(subject: str, start: str, end: str, *, uid: str, timezone: str | None = None) -> Element:
    data = Element("AirSync", "ApplicationData")
    if timezone is not None:
        data.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("UID", uid),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    return data


# --------------------------------------------------------------------------- #
# A series
# --------------------------------------------------------------------------- #

WEEKLY_SUNDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "1", "FirstDayOfWeek": "0"}


async def _macs_weekly_all_day(world: World) -> None:
    """Sundays from 18 October, London, four times: BST on the 18th and 25th (the day the
    clocks go back, which starts in BST), GMT on 1 and 8 November."""
    await world.mac_2013.create(
        "CalendarItem",
        "<t:Subject>Sunday chores</t:Subject><t:Start>2026-10-17T23:00:00Z</t:Start>"
        "<t:End>2026-10-18T23:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek></t:WeeklyRecurrence><t:NumberedRecurrence>"
        "<t:StartDate>2026-10-18Z</t:StartDate><t:NumberOfOccurrences>4</t:NumberOfOccurrences>"
        f"</t:NumberedRecurrence></t:Recurrence>{ZONES}",
    )


async def test_x01_an_all_day_series_is_the_same_dates_on_the_iphone(world: World) -> None:
    await _macs_weekly_all_day(world)

    (series,) = (await world.iphone.sync("Calendar")).added

    assert series.get("AllDayEvent") == "1" and series.get("Timezone") is None
    assert (series.get("StartTime"), series.get("EndTime")) == (
        "20261018T000000Z",
        "20261019T000000Z",
    )
    holder = series.data.find("Recurrence") if series.data is not None else None
    assert holder is not None and holder.find("Occurrences") is not None


async def test_x01_every_occurrence_of_the_series_starts_at_londons_midnight(
    world: World,
) -> None:
    """DST moves the UTC instant of the same local midnight: 23:00Z while BST, 00:00Z after."""
    await _macs_weekly_all_day(world)
    series = await world.mac_2013.item("calendar", "Sunday chores")

    expected = (
        (1, "2026-10-17T23:00:00Z", "2026-10-18T23:00:00Z"),
        (2, "2026-10-24T23:00:00Z", "2026-10-26T00:00:00Z"),  # the 25-hour day
        (3, "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z"),
        (4, "2026-11-08T00:00:00Z", "2026-11-09T00:00:00Z"),
    )
    for index, start, end in expected:
        occurrence = occurrence_item(await mac_occurrence(world.mac_2013, series, index))
        assert occurrence.fields["IsAllDayEvent"] == "true"
        assert (occurrence.fields["Start"], occurrence.fields["End"]) == (start, end)
        assert occurrence.fields["OriginalStart"] == start


async def test_x01_the_series_master_names_its_occurrences_by_the_same_instants(
    world: World,
) -> None:
    await _macs_weekly_all_day(world)
    series = await world.mac_2013.item("calendar", "Sunday chores")

    (first,) = occurrence_infos(series, "FirstOccurrence")
    (last,) = occurrence_infos(series, "LastOccurrence")

    assert (first["Start"], first["OriginalStart"]) == ("2026-10-17T23:00:00Z",) * 2
    assert (last["Start"], last["End"]) == ("2026-11-08T00:00:00Z", "2026-11-09T00:00:00Z")
    recurrence = series.node.find(_t("Recurrence"))
    assert recurrence is not None
    assert recurrence.findtext(f"{_t('NumberedRecurrence')}/{_t('StartDate')}") == "2026-10-18Z"


async def test_x01_the_mac_moves_one_occurrence_and_the_iphone_sees_the_new_dates(
    world: World,
) -> None:
    await _macs_weekly_all_day(world)
    (series_on_phone,) = (await world.iphone.sync("Calendar")).added
    series = await world.mac_2013.item("calendar", "Sunday chores")

    # the 1 November occurrence moves to Monday 2 November: GMT local midnights
    message = await mac_edit_occurrence(
        world.mac_2013,
        series,
        3,
        set_field(
            "calendar:Start", "<t:Start>2026-11-02T00:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2026-11-03T00:00:00Z</t:End>", element="CalendarItem"),
    )
    assert message.get("ResponseClass") == "Success"

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.server_id == series_on_phone.server_id
    exception = changed.exception("2026-11-01T00:00:00.000Z")
    assert exception is not None
    assert (exception["StartTime"], exception["EndTime"]) == (
        "20261102T000000Z",
        "20261103T000000Z",
    )
    again = occurrence_item(await mac_occurrence(world.mac_2013, series, 3))
    assert (again.fields["Start"], again.fields["End"]) == (
        "2026-11-02T00:00:00Z",
        "2026-11-03T00:00:00Z",
    )


async def test_x01_the_iphone_moves_one_occurrence_and_the_mac_sees_london_midnights(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        _phone_all_day(
            "Sunday chores",
            "20261018T000000Z",
            "20261019T000000Z",
            uid="x01-series",
            timezone=LONDON,
            recurrence=WEEKLY_SUNDAYS | {"Occurrences": "4"},
        ),
    )
    (series_on_phone,) = (await world.iphone.resync("Calendar")).added
    await world.iphone.change(
        "Calendar",
        series_on_phone.server_id,
        occurrence_edit(
            "2026-10-25T00:00:00.000Z", StartTime="20261026T000000Z", EndTime="20261027T000000Z"
        ),
    )

    series = await world.mac_2013.item("calendar", "Sunday chores")
    (edited,) = occurrence_infos(series, "ModifiedOccurrences")
    assert (edited["Start"], edited["End"]) == ("2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")
    assert edited["OriginalStart"] == "2026-10-24T23:00:00Z"  # the 25th's own midnight (BST)


# --------------------------------------------------------------------------- #
# Invitations
# --------------------------------------------------------------------------- #

ICAL_ALL_DAY = "\r\n".join(
    [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        "UID:x01-invite",
        "DTSTAMP:20261014T080000Z",
        "DTSTART;VALUE=DATE:20261022",
        "DTEND;VALUE=DATE:20261023",
        "SUMMARY:Team offsite",
        "ORGANIZER;CN=Carol:mailto:carol@remote.example",
        "ATTENDEE;CN=Alice;RSVP=TRUE:mailto:alice@example.com",
        "SEQUENCE:0",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
)


async def test_x01_an_inbound_all_day_invite_is_the_same_date_everywhere(world: World) -> None:
    """``VALUE=DATE`` is a floating date: the iPhone gets 22 October, the Mac the 22nd's UTC
    midnights (no zone was ever given), and the answer goes back on the same date."""
    await world.deliver_invite(ICAL_ALL_DAY, subject="Team offsite")

    on_the_mac = await world.mac_2013.item("calendar", "Team offsite")
    assert on_the_mac.fields["IsAllDayEvent"] == "true"
    assert on_the_mac.fields["Start"] == "2026-10-22T00:00:00Z"
    assert on_the_mac.fields["End"] == "2026-10-23T00:00:00Z"
    (on_the_phone,) = (await world.iphone.sync("Calendar")).added
    assert on_the_phone.get("AllDayEvent") == "1"
    assert (on_the_phone.get("StartTime"), on_the_phone.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert on_the_phone.get("Timezone") is None


async def test_x01_a_bare_windows_tzid_invite_lands_at_the_organizers_hour(world: World) -> None:
    """End to end: a timed invite with TZID=GMT Standard Time and no VTIMEZONE is 10:00 in
    London (09:00Z), not 10:00Z, on the phone and the Mac."""
    ical = ICAL_ALL_DAY.replace(
        "DTSTART;VALUE=DATE:20261022", "DTSTART;TZID=GMT Standard Time:20260713T100000"
    )
    ical = ical.replace("DTEND;VALUE=DATE:20261023", "DTEND;TZID=GMT Standard Time:20260713T110000")
    await world.deliver_invite(ical, subject="Team offsite")

    (on_the_phone,) = (await world.iphone.sync("Calendar")).added
    assert on_the_phone.get("StartTime") == "20260713T090000Z"
    zone = zone_from_blob(on_the_phone.get("Timezone") or "")
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"
    on_the_mac = await world.mac_2013.item("calendar", "Team offsite")
    assert on_the_mac.fields["Start"] == "2026-07-13T09:00:00Z"


# --------------------------------------------------------------------------- #
# Availability: the day the zone has
# --------------------------------------------------------------------------- #


async def test_x01_availability_blocks_londons_22nd_not_the_utc_one(world: World) -> None:
    await world.mac.create("CalendarItem", _macs_all_day_fields())

    rows, _merged = await mac_availability(
        world.mac_2013, world.address, "2026-10-21T00:00:00Z", "2026-10-24T00:00:00Z"
    )

    assert rows == [("2026-10-21T23:00:00Z", "2026-10-22T23:00:00Z", "Busy")]


async def test_x01_the_iphone_sees_the_same_busy_time_as_the_mac(world: World) -> None:
    """EAS ResolveRecipients availability is the same engine: the 22nd in London, in half-hour
    slots from midnight UTC on the 21st (BST: busy from 23:00Z, so from slot 46 for 48 slots)."""
    await world.mac.create("CalendarItem", _macs_all_day_fields())

    (answer,) = await iphone_resolve(
        world.iphone,
        [world.address],
        start="2026-10-21T00:00:00.000Z",
        end="2026-10-24T00:00:00.000Z",
    )

    assert answer["MergedFreeBusy"] == "0" * 46 + "2" * 48 + "0" * 50


# --------------------------------------------------------------------------- #
# Rows from before the model: they keep working, and the repair sends them once
# --------------------------------------------------------------------------- #

APPLE_ZONE = "ews:xprop:|A7B529B5-4B75-47A7-A24F-20743D6C55CD||CalendarTimeZone|"


def _seed_legacy(world: World, subject: str, *, zone_record: str | None = "Europe/London") -> None:
    """What the Mac's CreateItem of 22 October (London) left in the store before the model."""
    props = {
        "eas:Calendar:StartTime": "20261021T230000Z",
        "eas:Calendar:EndTime": "20261022T230000Z",
        "eas:Calendar:AllDayEvent": "1",
        "eas:Calendar:BusyStatus": "2",
        "eas:Calendar:UID": f"legacy-{subject}",
    }
    if zone_record is not None:
        props[APPLE_ZONE] = zone_record
    with session_scope(world.server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert folder is not None
        create_item(
            session,
            folder=folder,
            message_class="IPM.Appointment",
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )


async def test_x01_a_legacy_row_reads_as_the_22nd_on_the_iphone_and_unchanged_on_the_mac(
    world: World,
) -> None:
    _seed_legacy(world, "Legacy")

    (event,) = (await world.iphone.sync("Calendar")).added
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert event.get("Timezone") is None
    on_the_mac = await world.mac_2013.item("calendar", "Legacy")
    assert (on_the_mac.fields["Start"], on_the_mac.fields["End"]) == (
        "2026-10-21T23:00:00Z",
        "2026-10-22T23:00:00Z",
    )
    assert _zone_ids(on_the_mac.node, ("StartTimeZone",)) == ["GMT Standard Time"]


async def test_x01_repair_sends_each_device_the_corrected_event_once(world: World) -> None:
    _seed_legacy(world, "Legacy")
    # the phone synced it before the fix and holds the date it was served then
    (before,) = (await world.iphone.sync("Calendar")).added
    macs_view = await world.mac_2013.item("calendar", "Legacy")
    with session_scope(world.server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        mailbox_id = mailbox.id

    totals = repair_all_day.repair_mailbox(
        world.server.factory, mailbox_id, repair_all_day.Options(apply=True)
    )

    assert totals.changed == 1
    result = await world.iphone.sync("Calendar")
    (changed,) = result.changed
    assert changed.server_id == before.server_id
    assert (changed.get("StartTime"), changed.get("EndTime")) == (
        "20261022T000000Z",
        "20261023T000000Z",
    )
    assert not (await world.iphone.sync("Calendar")).changed  # once
    again = await world.mac_2013.item("calendar", "Legacy")
    assert (again.fields["Start"], again.fields["End"]) == (
        macs_view.fields["Start"],
        macs_view.fields["End"],
    )  # the Mac sees the instants it always saw
    assert _zone_ids(again.node, ("StartTimeZone",)) == ["GMT Standard Time"]


def _ical(method: str, *event_lines: str, sequence: int, stamp: str) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
            f"METHOD:{method}",
            "BEGIN:VEVENT",
            "UID:x01-series",
            f"DTSTAMP:{stamp}",
            "SUMMARY:Sunday chores",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            "ATTENDEE;CN=Alice;RSVP=TRUE:mailto:alice@example.com",
            f"SEQUENCE:{sequence}",
            *event_lines,
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )


async def test_x01_an_inbound_all_day_series_with_one_occurrence_moved_and_one_cancelled(
    world: World,
) -> None:
    """The organizer's series (``VALUE=DATE``), then a REQUEST for ONE occurrence (a
    ``RECURRENCE-ID;VALUE=DATE``) and a CANCEL of another: dates all the way, on both devices."""
    series = [
        "DTSTART;VALUE=DATE:20261018",
        "DTEND;VALUE=DATE:20261019",
        "RRULE:FREQ=WEEKLY;COUNT=4;BYDAY=SU",
    ]
    world.deliver_ical(
        _ical("REQUEST", *series, sequence=0, stamp="20261014T080000Z"),
        subject="Sunday chores",
        sender="carol@remote.example",
    )
    world.deliver_ical(
        _ical(
            "REQUEST",
            "RECURRENCE-ID;VALUE=DATE:20261025",
            "DTSTART;VALUE=DATE:20261026",
            "DTEND;VALUE=DATE:20261027",
            sequence=1,
            stamp="20261014T090000Z",
        ),
        subject="Sunday chores",
        sender="carol@remote.example",
    )
    world.deliver_ical(
        _ical(
            "CANCEL",
            "RECURRENCE-ID;VALUE=DATE:20261101",
            "DTSTART;VALUE=DATE:20261101",
            "DTEND;VALUE=DATE:20261102",
            sequence=2,
            stamp="20261014T100000Z",
        ),
        subject="Canceled: Sunday chores",
        sender="carol@remote.example",
        method="CANCEL",
    )

    (on_the_phone,) = (await world.iphone.sync("Calendar")).added
    assert on_the_phone.get("AllDayEvent") == "1" and on_the_phone.get("Timezone") is None
    assert on_the_phone.get("StartTime") == "20261018T000000Z"
    moved = on_the_phone.exception("2026-10-25T00:00:00.000Z")
    assert moved is not None
    assert (moved["StartTime"], moved["EndTime"]) == ("20261026T000000Z", "20261027T000000Z")
    assert on_the_phone.deleted_occurrences() == ["2026-11-01T00:00:00.000Z"]
    on_the_mac = await world.mac_2013.item("calendar", "Sunday chores")
    (edited,) = occurrence_infos(on_the_mac, "ModifiedOccurrences")
    assert (edited["Start"], edited["End"]) == ("2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")
    assert edited["OriginalStart"] == "2026-10-25T00:00:00Z"
    assert on_the_mac.deleted_occurrences() == ["2026-11-01T00:00:00Z"]


async def test_x01_an_inbound_all_day_cancel_removes_the_event(world: World) -> None:
    world.deliver_ical(
        ICAL_ALL_DAY, subject="Team offsite", sender="carol@remote.example", sender_name="Carol"
    )
    world.deliver_ical(
        ICAL_ALL_DAY.replace("METHOD:REQUEST", "METHOD:CANCEL").replace(
            "SEQUENCE:0", "SEQUENCE:1\r\nSTATUS:CANCELLED"
        ),
        subject="Canceled: Team offsite",
        sender="carol@remote.example",
        method="CANCEL",
    )
    on_the_mac = await world.mac_2013.item("calendar", "Canceled: Team offsite")
    assert on_the_mac.fields["IsCancelled"] == "true"
    assert on_the_mac.fields["Start"] == "2026-10-22T00:00:00Z"  # still the 22nd, cancelled


async def test_x01_an_all_day_series_and_one_moved_occurrence_go_out_as_dates(
    world: World,
) -> None:
    """Outbound, the third reader of E12: the organizer's series REQUEST, then the REQUEST for ONE
    moved occurrence -- ``VALUE=DATE`` in DTSTART, DTEND, RECURRENCE-ID and the series' UNTIL."""
    data = _phone_all_day(
        "Sunday chores",
        "20261018T000000Z",
        "20261019T000000Z",
        uid="x01-out",
        recurrence=WEEKLY_SUNDAYS | {"Occurrences": "4"},
    )
    people = data.add(Element("Calendar", "Attendees"))
    person = people.add(Element("Calendar", "Attendee"))
    person.add(Element("Calendar", "Email", text="sam@gmail.example"))
    person.add(Element("Calendar", "Name", text="sam"))
    person.add(Element("Calendar", "AttendeeType", text="1"))
    server_id = await world.iphone.add("Calendar", data)
    (series_invite,) = world.relayed()
    assert series_invite.line("DTSTART") == "DTSTART;VALUE=DATE:20261018"
    assert series_invite.line("DTEND") == "DTEND;VALUE=DATE:20261019"
    assert "RRULE:FREQ=WEEKLY" in series_invite.line("RRULE")

    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            "2026-10-25T00:00:00.000Z", StartTime="20261026T000000Z", EndTime="20261027T000000Z"
        ),
    )

    *_earlier, occurrence_invite = world.relayed()
    assert occurrence_invite.line("RECURRENCE-ID") == "RECURRENCE-ID;VALUE=DATE:20261025"
    assert occurrence_invite.line("DTSTART") == "DTSTART;VALUE=DATE:20261026"
    assert occurrence_invite.line("DTEND") == "DTEND;VALUE=DATE:20261027"


async def test_x01_an_old_style_occurrence_edit_of_an_all_day_series_is_read_for_its_day(
    world: World,
) -> None:
    """An exception of an all-day series keeps dates too: a client that writes the instants of its
    local midnight (London, 26 October: 25 Oct 23:00Z in BST ... here the series' own zone)."""
    await world.iphone.add(
        "Calendar",
        _phone_all_day(
            "Sunday chores",
            "20261018T000000Z",
            "20261019T000000Z",
            uid="x01-old-exc",
            timezone=LONDON,
            recurrence=WEEKLY_SUNDAYS | {"Occurrences": "4"},
        ),
    )
    (series,) = (await world.iphone.resync("Calendar")).added
    await world.iphone.change(
        "Calendar",
        series.server_id,
        occurrence_edit(
            "2026-10-25T00:00:00.000Z", StartTime="20261025T230000Z", EndTime="20261026T230000Z"
        ),
    )

    (again,) = (await world.iphone.resync("Calendar")).added
    exception = again.exception("2026-10-25T00:00:00.000Z")
    assert exception is not None
    assert (exception["StartTime"], exception["EndTime"]) == (
        "20261026T000000Z",
        "20261027T000000Z",
    )
