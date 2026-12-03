"""One calendar, an iPhone and a Mac, across the 25 October and 1 November changes.

The EU clocks go
back on Sunday 25 October 2026 (London 02:00 BST -> 01:00 GMT) and the US ones on Sunday
1 November (New York 02:00 EDT -> 01:00 EST), so for one week London and New York are 4 hours
apart instead of 5. What the two Apple clients must agree on in that window, and what the server
must hand each of them:

* a weekly 10:00 London series made on the iPhone is 09:00Z until 25 October and 10:00Z from then
  on -- the same ten o'clock on the iPhone and on the Mac, before and after;
* a New York organizer's 14:00 meeting is 18:00Z on 28 October (18:00 in London that week) and
  19:00Z from 1 November (19:00 in London);
* an all-day event on 25 October is the DATE 25 October on both devices, whatever the zone;
* an event at 01:30 on the change night (happens twice in London) and one at 01:30 on the EU spring
  night (does not happen) are stored, served and read back without an error;
* a 15 minute alert is 15 minutes before the occurrence, after the change too;
* a repeating reminder (a task) due across the change keeps its local date.

Every expected instant is computed with ``zoneinfo`` here, never with the server's own code.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from xml.etree.ElementTree import Element as XmlElement
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.recurrence import canonical_instance_id
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import (
    World,
    iphone_resolve,
    mac_availability,
    mac_edit_occurrence,
    mac_occurrence,
    occurrence_edit,
    occurrence_infos,
    occurrence_item,
    recurring_event,
    repeating_reminder,
    set_field,
    weekly_occurrences_utc,
)

LONDON = encode_timezone("Europe/London", year=2026)
NEW_YORK = encode_timezone("America/New_York", year=2026)
WEEKLY_MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}
WEEKLY_SUNDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "1", "FirstDayOfWeek": "0"}

#: The Monday the series starts: 13 July 2026, 10:00-11:00 on a London clock (BST, 09:00Z).
START, END = "20260713T090000Z", "20260713T100000Z"


def _utc(key: str, year: int, month: int, day: int, hour: int, minute: int = 0) -> str:
    """The oracle: a wall time in a zone as EWS spells the instant (``fold=0``)."""
    when = datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(key))
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _eas(instant: str) -> str:
    """An EWS xs:dateTime as the compact form EAS carries."""
    return instant.replace("-", "").replace(":", "")


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _calendar_item(
    subject: str,
    start: str,
    end: str,
    *,
    uid: str,
    timezone: str | None = None,
    all_day: bool = False,
    reminder: str | None = None,
    recurrence: dict[str, str] | None = None,
) -> Element:
    """A calendar item as iOS 16.x sends it. An all-day one carries no TimeZone and dates with no
    time component ([MS-ASCAL] 2.2.2.1)."""
    data = Element("AirSync", "ApplicationData")
    if timezone is not None and not all_day:
        data.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "1" if all_day else "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("UID", uid),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    if reminder is not None:
        data.add(Element("Calendar", "Reminder", text=reminder))
    if recurrence is not None:
        holder = data.add(Element("Calendar", "Recurrence"))
        for tag, value in recurrence.items():
            holder.add(Element("Calendar", tag, text=value))
    return data


def _wbxml_text(parent: Element, tag: str) -> str | None:
    child = parent.find(tag)
    assert child is not None, f"no <{tag}>"
    return child.text


def _zone_elements(item_node: XmlElement) -> list[str]:
    return [
        child.tag.rsplit("}", 1)[-1]
        for child in item_node
        if "TimeZone" in child.tag.rsplit("}", 1)[-1]
    ]


# --------------------------------------------------------------------------- #
# A weekly 10:00 London series, iPhone -> Mac, before and after 25 October
# --------------------------------------------------------------------------- #


async def _london_standup(world: World) -> str:
    return await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup", START, END, uid="c10-dst-a", recurrence=WEEKLY_MONDAYS, timezone=LONDON
        ),
    )


async def test_c10_dst_the_mac_reads_the_series_at_ten_oclock_before_and_after_the_change(
    world: World,
) -> None:
    await _london_standup(world)
    series = await world.mac.item("calendar", "Standup")

    # 15th occurrence = Mon 19 Oct (still BST), 16th = Mon 26 Oct (GMT), 17th = Mon 2 Nov, ...
    for index, (month, day) in {15: (10, 19), 16: (10, 26), 17: (11, 2), 22: (12, 7)}.items():
        occurrence = occurrence_item(await mac_occurrence(world.mac, series, index))
        start = _utc("Europe/London", 2026, month, day, 10)
        assert occurrence.fields["Start"] == start
        assert occurrence.fields["End"] == _utc("Europe/London", 2026, month, day, 11)
        assert occurrence.fields["OriginalStart"] == start
        assert occurrence.fields["RecurrenceId"] == start
    # In words: 09:00Z on 19 October, 10:00Z a week later.
    assert _utc("Europe/London", 2026, 10, 19, 10).endswith("T09:00:00Z")
    assert _utc("Europe/London", 2026, 10, 26, 10).endswith("T10:00:00Z")


async def test_c10_dst_both_ews_dialects_are_told_the_series_zone(world: World) -> None:
    await _london_standup(world)

    legacy = await world.mac.item("calendar", "Standup")  # macOS: Exchange2007_SP1
    assert _zone_elements(legacy.node) == ["MeetingTimeZone"]
    meeting_zone = legacy.node.find(_t("MeetingTimeZone"))
    assert meeting_zone is not None and meeting_zone.get("TimeZoneName") == "GMT Standard Time"
    modern = await world.mac_2013.item("calendar", "Standup")
    assert _zone_elements(modern.node) == ["StartTimeZone", "EndTimeZone", "StartTimeZoneId",
                                           "EndTimeZoneId"]  # fmt: skip
    assert modern.fields["StartTimeZoneId"] == "GMT Standard Time"
    # The recurrence's StartDate is the London DATE of the first occurrence.
    assert legacy.node.findtext(
        f"{_t('Recurrence')}/{_t('NoEndRecurrence')}/{_t('StartDate')}"
    ) == ("2026-07-13Z")


async def test_c10_dst_the_availability_panel_and_the_attendee_picker_agree_across_the_change(
    world: World,
) -> None:
    await _london_standup(world)

    rows, mac_digits = await mac_availability(
        world.mac, world.address, "2026-10-19T00:00:00Z", "2026-10-28T00:00:00Z", interval=30
    )
    assert rows == [
        (_utc("Europe/London", 2026, 10, 19, 10), _utc("Europe/London", 2026, 10, 19, 11), "Busy"),
        (_utc("Europe/London", 2026, 10, 26, 10), _utc("Europe/London", 2026, 10, 26, 11), "Busy"),
    ]
    busy = [index for index, digit in enumerate(mac_digits) if digit == "2"]
    # Half-hour slots from Mon 19 Oct 00:00Z: 09:00Z is slot 18, and a week later 10:00Z is 20.
    assert busy == [18, 19, 7 * 48 + 20, 7 * 48 + 21]

    (answer,) = await iphone_resolve(
        world.iphone, [world.address], start="2026-10-19T00:00:00.000Z",
        end="2026-10-28T00:00:00.000Z",
    )  # fmt: skip
    assert answer["MergedFreeBusy"] == mac_digits  # one picture on both devices


async def test_c10_dst_an_iphone_edit_of_a_post_change_occurrence_is_keyed_by_its_utc_start(
    world: World,
) -> None:
    server_id = await _london_standup(world)

    # "This event only" on Monday 26 October: moved to 11:00 London. The phone names the
    # occurrence by its ORIGINAL start (10:00Z -- GMT already) and sends the new times.
    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit(
            "2026-10-26T10:00:00.000Z", Subject="Standup (late)",
            StartTime="20261026T110000Z", EndTime="20261026T120000Z",
        ),
    )  # fmt: skip

    series = await world.mac.item("calendar", "Standup")
    (edited,) = occurrence_infos(series, "ModifiedOccurrences")
    assert edited["OriginalStart"] == _utc("Europe/London", 2026, 10, 26, 10)
    assert edited["Start"] == _utc("Europe/London", 2026, 10, 26, 11)
    third = occurrence_item(await mac_occurrence(world.mac, series, 16))
    assert third.fields["CalendarItemType"] == "Exception" and third.subject == "Standup (late)"
    # The neighbours keep their own slots (the 19th is BST, the 2nd GMT).
    before = occurrence_item(await mac_occurrence(world.mac, series, 15))
    after = occurrence_item(await mac_occurrence(world.mac, series, 17))
    assert before.fields["Start"] == _utc("Europe/London", 2026, 10, 19, 10)
    assert after.fields["Start"] == _utc("Europe/London", 2026, 11, 2, 10)
    # A fresh phone is handed the same exception, keyed by the same instant.
    (fresh,) = (await world.iphone.resync("Calendar")).added
    exception = fresh.exception("2026-10-26T10:00:00.000Z")
    assert exception is not None
    assert (exception["StartTime"], exception["EndTime"]) == (
        "20261026T110000Z",
        "20261026T120000Z",
    )


async def test_c10_dst_a_mac_edit_of_a_post_change_occurrence_reaches_the_iphone_keyed_by_it(
    world: World,
) -> None:
    server_id = await _london_standup(world)
    series = await world.mac.item("calendar", "Standup")

    # The 17th occurrence is Monday 2 November: the Mac moves it to 12:00 London (12:00Z).
    await mac_edit_occurrence(
        world.mac, series, 17,
        set_field("calendar:Start", "<t:Start>2026-11-02T12:00:00Z</t:Start>",
                  element="CalendarItem"),
        set_field("calendar:End", "<t:End>2026-11-02T13:00:00Z</t:End>", element="CalendarItem"),
    )  # fmt: skip

    (changed,) = (await world.iphone.sync("Calendar")).changed
    assert changed.server_id == server_id
    exception = changed.exception(
        _utc("Europe/London", 2026, 11, 2, 10).replace("Z", ".000Z")  # the ORIGINAL 10:00 slot
    )
    assert exception is not None
    assert exception["StartTime"] == _eas(_utc("Europe/London", 2026, 11, 2, 12))


async def test_c10_dst_item_operations_fetch_serves_the_same_blob_and_exceptions_as_sync(
    world: World,
) -> None:
    server_id = await _london_standup(world)
    await world.iphone.change(
        "Calendar",
        server_id,
        occurrence_edit("2026-10-26T10:00:00.000Z", StartTime="20261026T110000Z",
                        EndTime="20261026T120000Z"),
    )  # fmt: skip
    (synced,) = (await world.iphone.resync("Calendar")).added

    fetched = await world.iphone.eas.fetch_item(world.iphone.folder_id("Calendar"), server_id)

    properties = fetched.find("Properties")
    assert properties is not None
    assert _wbxml_text(properties, "Timezone") == synced.get("Timezone") == LONDON
    assert _wbxml_text(properties, "StartTime") == START
    holder = properties.find("Exceptions")
    assert holder is not None
    (exception,) = holder.children
    assert _wbxml_text(exception, "InstanceId") == "2026-10-26T10:00:00.000Z"
    assert _wbxml_text(exception, "StartTime") == "20261026T110000Z"


# --------------------------------------------------------------------------- #
# A New York organizer, the week between the changes
# --------------------------------------------------------------------------- #

NORA = "nora@ny.example"


def _ny_invite(uid: str, *, tzid: str, vtimezone: list[str], rrule: str | None, start: str) -> str:
    """A REQUEST from a New York organizer to the world's mailbox (a Wednesday 14:00-15:00)."""
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//ny//EN",
            "METHOD:REQUEST",
            *vtimezone,
            "BEGIN:VEVENT",
            f"UID:{uid}",
            "DTSTAMP:20261001T000000Z",
            "SEQUENCE:0",
            "SUMMARY:NY sync",
            f"ORGANIZER;CN=Nora:mailto:{NORA}",
            "ATTENDEE;CN=Me;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:user-a@example.org",
            f"DTSTART;TZID={tzid}:{start}T140000",
            f"DTEND;TZID={tzid}:{start}T150000",
            *([f"RRULE:{rrule}"] if rrule else []),
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


OUTLOOK_EASTERN = [
    "BEGIN:VTIMEZONE",
    "TZID:Eastern Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16010101T020000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010101T020000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=2SU;BYMONTH=3",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


async def test_c10_dst_a_new_york_meeting_in_the_week_between_is_18_00_utc_on_both_devices(
    world: World,
) -> None:
    """Wednesday 28 October 14:00 EDT: London is on GMT, so it is 18:00 there (4 h, not 5)."""
    invite = _ny_invite("ny-single", tzid="America/New_York", vtimezone=[], rrule=None,
                        start="20261028")  # fmt: skip
    await world.deliver_invite(invite, subject="NY sync", sender=NORA, sender_name="Nora")

    on_the_mac = await world.mac.item("calendar", "NY sync")
    assert on_the_mac.fields["Start"] == "2026-10-28T18:00:00Z"
    assert on_the_mac.fields["End"] == "2026-10-28T19:00:00Z"
    await world.iphone.sync("Calendar")
    (on_the_phone,) = world.iphone.view("Calendar")
    assert on_the_phone.get("StartTime") == "20261028T180000Z"
    assert on_the_phone.get("EndTime") == "20261028T190000Z"
    # Both read the same instant, and it is 14:00 in New York and 18:00 in London that week.
    start = datetime(2026, 10, 28, 18, tzinfo=UTC)
    assert start.astimezone(ZoneInfo("America/New_York")).hour == 14
    assert start.astimezone(ZoneInfo("Europe/London")).hour == 18


@pytest.mark.parametrize(
    ("tzid", "vtimezone"),
    [("America/New_York", []), ("Eastern Standard Time", OUTLOOK_EASTERN)],
    ids=["iana-tzid", "outlook-windows-id-with-vtimezone"],
)
async def test_c10_dst_a_weekly_new_york_series_moves_to_19_00_utc_after_1_november(
    world: World, tzid: str, vtimezone: list[str]
) -> None:
    invite = _ny_invite("ny-series", tzid=tzid, vtimezone=vtimezone,
                        rrule="FREQ=WEEKLY;BYDAY=WE", start="20261021")  # fmt: skip
    await world.deliver_invite(invite, subject="NY sync", sender=NORA, sender_name="Nora")

    series = await world.mac.item("calendar", "NY sync")
    assert series.fields["Start"] == _utc("America/New_York", 2026, 10, 21, 14)
    wednesdays = ((10, 21), (10, 28), (11, 4), (11, 11))
    for index, (month, day) in enumerate(wednesdays, start=1):
        occurrence = occurrence_item(await mac_occurrence(world.mac, series, index))
        assert occurrence.fields["Start"] == _utc("America/New_York", 2026, month, day, 14)
    # In words: 18:00Z on the 21st and the 28th, 19:00Z from 4 November.
    assert [_utc("America/New_York", 2026, m, d, 14)[11:13] for m, d in wednesdays] == [
        "18", "18", "19", "19",
    ]  # fmt: skip

    # The phone's copy carries New York's rules, so iOS repeats it at 14:00 New York time.
    await world.iphone.sync("Calendar")
    (on_the_phone,) = world.iphone.view("Calendar")
    assert on_the_phone.get("StartTime") == _eas(_utc("America/New_York", 2026, 10, 21, 14))
    blob = on_the_phone.get("Timezone")
    assert blob
    assert weekly_occurrences_utc(blob, on_the_phone.get("StartTime") or "", weeks=4) == [
        _eas(_utc("America/New_York", 2026, m, d, 14)) for m, d in wednesdays
    ]


# --------------------------------------------------------------------------- #
# All-day events: a date, not an instant
# --------------------------------------------------------------------------- #


async def test_c10_dst_an_all_day_event_on_the_change_day_is_that_date_on_both_devices(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        _calendar_item("Clocks go back", "20261025T000000Z", "20261026T000000Z",
                       uid="c10-dst-allday", all_day=True),
    )  # fmt: skip

    for mac in (world.mac, world.mac_2013):
        on_the_mac = await mac.item("calendar", "Clocks go back")
        assert on_the_mac.fields["IsAllDayEvent"] == "true"
        assert on_the_mac.fields["Start"] == "2026-10-25T00:00:00Z"
        assert on_the_mac.fields["End"] == "2026-10-26T00:00:00Z"
        # No zone was named for it ("regardless of the time zone used"): the dates are UTC
        # midnights, and the Mac is told it is in UTC (X-01; it used to be sent no zone at all).
        assert _zone_elements(on_the_mac.node) == (
            ["MeetingTimeZone"]
            if mac is world.mac
            else ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]
        )
    (on_the_phone,) = (await world.iphone.resync("Calendar")).added
    assert on_the_phone.get("AllDayEvent") == "1" and on_the_phone.get("Timezone") is None
    assert on_the_phone.get("StartTime") == "20261025T000000Z"


async def test_c10_dst_a_multi_day_all_day_event_across_the_change_keeps_whole_days(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        _calendar_item("Away", "20261023T000000Z", "20261027T000000Z", uid="c10-dst-away",
                       all_day=True),
    )  # fmt: skip

    on_the_mac = await world.mac.item("calendar", "Away")
    start = datetime.fromisoformat(on_the_mac.fields["Start"])
    end = datetime.fromisoformat(on_the_mac.fields["End"])
    assert (start.hour, end.hour) == (0, 0) and (end - start).days == 4  # four whole days, no 23 h


async def test_c10_dst_an_all_day_weekly_series_stays_on_its_dates_through_both_changes(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar",
        _calendar_item("Sunday chores", "20261018T000000Z", "20261019T000000Z",
                       uid="c10-dst-allday-series", all_day=True, recurrence=WEEKLY_SUNDAYS),
    )  # fmt: skip

    series = await world.mac.item("calendar", "Sunday chores")
    sundays = ((1, 10, 18), (2, 10, 25), (3, 11, 1), (4, 11, 8))  # 25 Oct / 1 Nov = change days
    for index, month, day in sundays:
        occurrence = occurrence_item(await mac_occurrence(world.mac, series, index))
        midnight = datetime(2026, month, day, tzinfo=UTC)
        assert occurrence.fields["Start"] == midnight.strftime("%Y-%m-%dT%H:%M:%SZ")
        # midnight to midnight of the next date: a whole 24 h, whatever the clocks did that night
        assert occurrence.fields["End"] == (midnight + timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )


async def test_c10_dst_an_all_day_event_made_on_the_mac_reaches_the_iphone_as_the_same_date(
    world: World,
) -> None:
    fields = (
        "<t:Subject>Mac all day</t:Subject><t:Start>2026-10-25T00:00:00Z</t:Start>"
        "<t:End>2026-10-26T00:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
    )
    await world.mac.create("CalendarItem", fields)

    (event,) = (await world.iphone.sync("Calendar")).added
    assert event.get("AllDayEvent") == "1" and event.get("Timezone") is None
    assert (event.get("StartTime"), event.get("EndTime")) == (
        "20261025T000000Z",
        "20261026T000000Z",
    )


# --------------------------------------------------------------------------- #
# The odd hours: 01:30 on the change night
# --------------------------------------------------------------------------- #


async def test_c10_dst_an_iphone_event_at_01_30_on_the_eu_change_night_is_served_as_made(
    world: World,
) -> None:
    """01:30 happens twice on 25 October in London (00:30Z on the BST clock, 01:30Z on GMT).
    The phone sends the instant it means; both are stored and served unchanged."""
    for uid, subject, start, end in (
        ("c10-dst-first", "01:30 first", "20261025T003000Z", "20261025T010000Z"),
        ("c10-dst-second", "01:30 second", "20261025T013000Z", "20261025T020000Z"),
    ):
        await world.iphone.add(
            "Calendar",
            _calendar_item(subject, start, end, uid=uid, timezone=LONDON),
        )

    first = await world.mac.item("calendar", "01:30 first")
    second = await world.mac.item("calendar", "01:30 second")
    assert first.fields["Start"] == "2026-10-25T00:30:00Z"
    assert second.fields["Start"] == "2026-10-25T01:30:00Z"
    # A London wall clock reads 01:30 for both (BST, then GMT).
    for item in (first, second):
        local = datetime.fromisoformat(item.fields["Start"]).astimezone(ZoneInfo("Europe/London"))
        assert (local.hour, local.minute) == (1, 30)


async def test_c10_dst_a_mac_event_at_01_30_on_the_change_nights_is_created_without_an_error(
    world: World,
) -> None:
    """A zone-less 01:30 under a London TimeZoneContext: the repeated hour takes its first
    occurrence (BST); the hour that does not exist (29 March) takes the offset before the gap.
    Neither is an error, and the phone is sent the stored instant with London's zone."""
    context = (
        '<t:TimeZoneContext><t:TimeZoneDefinition Id="GMT Standard Time"/></t:TimeZoneContext>'
    )
    for subject, day in (("Repeated hour", "2026-10-25"), ("Missing hour", "2026-03-29")):
        await world.mac_2013.create(
            "CalendarItem",
            f"<t:Subject>{subject}</t:Subject><t:Start>{day}T01:30:00</t:Start>"
            f"<t:End>{day}T02:30:00</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>",
            header_xml=context,
        )

    events = {e.subject: e for e in (await world.iphone.sync("Calendar")).added}
    assert events["Repeated hour"].get("StartTime") == "20261025T003000Z"  # the first 01:30
    assert events["Missing hour"].get("StartTime") == "20260329T013000Z"  # 02:30 BST, not 00:30
    assert events["Repeated hour"].get("Timezone") and events["Missing hour"].get("Timezone")
    # The Mac reads them back as stored.
    assert (await world.mac_2013.item("calendar", "Repeated hour")).fields["Start"] == (
        "2026-10-25T00:30:00Z"
    )
    assert (await world.mac_2013.item("calendar", "Missing hour")).fields["Start"] == (
        "2026-03-29T01:30:00Z"
    )


async def test_c10_dst_a_zone_less_time_at_the_edge_of_the_calendar_is_not_a_server_error(
    world: World,
) -> None:
    """A zone-less 0001-01-01 / 9999-12-31 under a New York context used to overflow the zone
    conversion (or the five-year duration check) into an HTTP 500; it is now answered like any
    other CreateItem (the caller's strict parser accepts or refuses the value)."""
    context = (
        '<t:TimeZoneContext><t:TimeZoneDefinition Id="Eastern Standard Time"/></t:TimeZoneContext>'
    )
    for start, end in (
        ("9999-12-31T22:00:00", "9999-12-31T23:59:59"),
        ("0001-01-01T00:00:00", "0001-01-01T01:00:00"),
    ):
        messages = await world.mac_2013.ews.create_pim_item(
            "CalendarItem",
            f"<t:Subject>Edge</t:Subject><t:Start>{start}</t:Start><t:End>{end}</t:End>"
            "<t:IsAllDayEvent>false</t:IsAllDayEvent>",
            header_xml=context,
        )
        (message,) = messages
        assert message.get("ResponseClass") in ("Success", "Error")  # an answer, not a 500


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #


async def test_c10_dst_a_15_minute_alert_is_15_minutes_before_the_post_change_occurrence(
    world: World,
) -> None:
    server_id = await world.iphone.add(
        "Calendar",
        _calendar_item("Alerted", START, END, uid="c10-dst-alert", timezone=LONDON,
                       reminder="15", recurrence=WEEKLY_MONDAYS),
    )  # fmt: skip
    # The 2 November occurrence gets its own alert (5 minutes) by an iPhone "this event only" edit.
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit("2026-11-02T10:00:00.000Z", Reminder="5")
    )

    series = await world.mac.item("calendar", "Alerted")
    after = occurrence_item(await mac_occurrence(world.mac, series, 16))  # Mon 26 Oct, GMT
    assert after.fields["Start"] == _utc("Europe/London", 2026, 10, 26, 10)
    # An alert is minutes BEFORE the occurrence -- relative, so the clock change cannot move it.
    assert after.fields["ReminderIsSet"] == "true"
    assert after.fields["ReminderMinutesBeforeStart"] == "15"
    edited = occurrence_item(await mac_occurrence(world.mac, series, 17))
    assert edited.fields["ReminderMinutesBeforeStart"] == "5"
    # The server serves no absolute alert time for an event (ReminderDueBy / ReminderNextTime are
    # for tasks), so there is no stored UTC instant that could go stale at the change.
    assert "ReminderDueBy" not in after.fields and "ReminderNextTime" not in after.fields
    (on_the_phone,) = (await world.iphone.resync("Calendar")).added
    assert on_the_phone.get("Reminder") == "15"
    assert canonical_instance_id("2026-11-02T10:00:00.000Z") == "20261102T100000Z"


# --------------------------------------------------------------------------- #
# A repeating reminder (task) across the change
# --------------------------------------------------------------------------- #


async def test_c10_dst_a_weekly_reminder_ticked_off_before_the_change_is_due_the_same_day_after(
    world: World,
) -> None:
    """Mondays at 09:00 local: the 19th is ticked off; the reminder moves to the 26th. A task's
    due DATE is a local date ([MS-ASTASK] 2.2.2.36) -- it moves by whole days and keeps the
    09:00 it was set to, on the phone and on the Mac."""
    title = "Weekly review"
    repeat = {"Type": "1", "Start": "2026-10-19T09:00:00.000Z", "Interval": "1", "DayOfWeek": "2"}
    server_id = await world.iphone.add(
        "Tasks", repeating_reminder(title, repeat, due="2026-10-19T09:00:00.000Z")
    )

    await world.iphone.change(
        "Tasks",
        server_id,
        repeating_reminder(
            title, {**repeat, "DeadOccur": "1"}, due="2026-10-19T09:00:00.000Z",
            complete_on="2026-10-19T09:30:00.000Z",
        ),
    )  # fmt: skip

    result = await world.iphone.sync("Tasks")
    (series,) = result.changed
    assert series.get("DueDate") == "2026-10-26T09:00:00.000Z"
    assert series.get("Complete") == "0"
    tasks = {t.fields["Status"]: t for t in await world.mac.items("tasks") if t.subject == title}
    assert tasks["NotStarted"].fields["DueDate"] == "2026-10-26T09:00:00Z"
    assert tasks["Completed"].fields["DueDate"] == "2026-10-19T09:00:00Z"


# --------------------------------------------------------------------------- #
# Reported by a Mac-side scenario and fixed since (an all-day meeting is VALUE=DATE in every
# VEVENT). The strict xfail came off when it began to pass; the body is as written.
# --------------------------------------------------------------------------- #


async def test_c10_dst_an_all_day_meeting_goes_out_as_dates(world: World) -> None:
    item = _calendar_item(
        "All-day offsite", "20261025T000000Z", "20261026T000000Z", uid="c10-dst-allday-invite",
        all_day=True,
    )  # fmt: skip
    people = item.add(Element("Calendar", "Attendees"))
    person = people.add(Element("Calendar", "Attendee"))
    person.add(Element("Calendar", "Email", text="sam@gmail.example"))
    person.add(Element("Calendar", "Name", text="sam"))
    person.add(Element("Calendar", "AttendeeType", text="1"))
    await world.iphone.add("Calendar", item)

    (invite,) = world.relayed()

    assert invite.line("DTSTART") == "DTSTART;VALUE=DATE:20261025"
    assert invite.line("DTEND") == "DTEND;VALUE=DATE:20261026"
