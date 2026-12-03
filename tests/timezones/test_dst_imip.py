"""DST audit: iMIP time zones, out and in, around the 2026 clock changes.

Out: a recurring meeting carries local ``DTSTART;TZID=...`` times plus a VTIMEZONE whose STANDARD
and DAYLIGHT sub-components are RRULE-based ("last Sunday of October"), never one fixed offset --
so an attendee's calendar keeps the wall clock across the change. The VTIMEZONE is read here by a
small evaluator written for the test (independent of ``content/wintz``) and compared with
``zoneinfo``.

In: an Outlook / Google / Apple invite names its zone by an IANA key, or by a Windows Id with its
own VTIMEZONE; the instants must come out right in the week between the EU and US changes
(14:00 New York on 28 October is 18:00Z, 19:00Z from 1 November).
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.content.imip import parse_vcalendar
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.content.wintz import build_vtimezone, decode_timezone_blob, tzid_for

_WEEKDAYS = {"SU": 6, "MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5}  # Python weekday()


# --------------------------------------------------------------------------- #
# A VTIMEZONE evaluator, independent of the server's
# --------------------------------------------------------------------------- #


def _offset_minutes(text: str) -> int:
    sign = -1 if text.startswith("-") else 1
    return sign * (int(text[1:3]) * 60 + int(text[3:5]))


def _components(lines: list[str]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in lines:
        if line in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            current = {"kind": line.split(":")[1]}
        elif line in ("END:STANDARD", "END:DAYLIGHT") and current is not None:
            found.append(current)
            current = None
        elif current is not None and ":" in line:
            name, value = line.split(":", 1)
            current[name] = value
    return found


def _nth(year: int, month: int, byday: str) -> datetime:
    """``BYDAY=-1SU`` / ``1SU`` / ``2SU`` of a month, at midnight."""
    nth, day_name = int(byday[:-2]), byday[-2:]
    days = [
        datetime(year, month, d)
        for d in range(1, calendar.monthrange(year, month)[1] + 1)
        if datetime(year, month, d).weekday() == _WEEKDAYS[day_name]
    ]
    return days[nth] if nth < 0 else days[nth - 1]


def _vtimezone_offset(components: list[dict[str, str]], utc: datetime) -> int:
    """The offset (minutes, east positive) the VTIMEZONE gives at a naive-UTC instant: the target
    of the latest transition (RRULE-expanded for each year) at or before it."""
    transitions: list[tuple[datetime, int]] = []
    for component in components:
        start = datetime.strptime(component["DTSTART"], "%Y%m%dT%H%M%S")
        before, after = (
            _offset_minutes(component["TZOFFSETFROM"]),
            _offset_minutes(component["TZOFFSETTO"]),
        )
        rule = (
            dict(part.split("=") for part in component["RRULE"].split(";"))
            if "RRULE" in component
            else None
        )
        if rule is None:
            transitions.append((start - timedelta(minutes=before), after))
            continue
        assert rule["FREQ"] == "YEARLY"
        for year in (utc.year - 1, utc.year, utc.year + 1):
            day = _nth(year, int(rule["BYMONTH"]), rule["BYDAY"])
            local = day + timedelta(hours=start.hour, minutes=start.minute)
            transitions.append((local - timedelta(minutes=before), after))
    # (a rule-less component only fires once, at its own DTSTART)
    return max((t for t in transitions if t[0] <= utc), key=lambda t: t[0])[1]


def _oracle(key: str, utc: datetime) -> int:
    offset = utc.replace(tzinfo=UTC).astimezone(ZoneInfo(key)).utcoffset()
    assert offset is not None
    return int(offset.total_seconds() // 60)


def _around_2026_changes(key: str) -> list[datetime]:
    zone, points = ZoneInfo(key), []
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    previous = moment.astimezone(zone).utcoffset()
    while moment < datetime(2027, 1, 1, tzinfo=UTC):
        offset = moment.astimezone(zone).utcoffset()
        if offset != previous:
            points += [moment - timedelta(minutes=1), moment]
            previous = offset
        moment += timedelta(hours=1)
    points += [datetime(2026, month, 15, 12, tzinfo=UTC) for month in range(1, 13)]
    return [p.replace(tzinfo=None) for p in points]


# --------------------------------------------------------------------------- #
# Out: the VTIMEZONE we write
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "key", ["Europe/London", "America/New_York", "Europe/Berlin", "Australia/Sydney"]
)
def test_the_vtimezone_we_write_is_rrule_based_and_follows_the_clock(key: str) -> None:
    rules = decode_timezone_blob(encode_timezone(key, year=2026))
    lines = build_vtimezone(rules, tzid_for(rules))
    components = _components(lines)
    assert sorted(c["kind"] for c in components) == ["DAYLIGHT", "STANDARD"]
    for component in components:
        # RRULE-based, "Nth <weekday> of <month>" -- not a fixed date and not one fixed offset.
        assert re.fullmatch(r"FREQ=YEARLY;BYMONTH=\d+;BYDAY=-?\d[A-Z]{2}", component["RRULE"])
    wrong = [
        (p.isoformat(), _oracle(key, p), _vtimezone_offset(components, p))
        for p in _around_2026_changes(key)
        if _oracle(key, p) != _vtimezone_offset(components, p)
    ]
    assert wrong == []


def test_the_london_and_new_york_vtimezones_state_the_rule_the_way_calendars_expect() -> None:
    london = build_vtimezone(decode_timezone_blob(encode_timezone("Europe/London", year=2026)), "L")
    assert "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU" in london  # back to GMT: last Sunday of Oct
    assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU" in london
    assert "TZOFFSETFROM:+0100" in london and "TZOFFSETTO:+0000" in london
    new_york = build_vtimezone(
        decode_timezone_blob(encode_timezone("America/New_York", year=2026)), "N"
    )
    assert "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU" in new_york  # back to EST: first Sunday of Nov
    assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU" in new_york
    assert "TZOFFSETFROM:-0400" in new_york and "TZOFFSETTO:-0500" in new_york


def test_a_zone_without_dst_has_one_fixed_standard_component() -> None:
    lines = build_vtimezone(decode_timezone_blob(encode_timezone("Asia/Tokyo", year=2026)), "T")
    (only,) = _components(lines)
    assert only["kind"] == "STANDARD" and "RRULE" not in only
    assert only["TZOFFSETFROM"] == only["TZOFFSETTO"] == "+0900"


# --------------------------------------------------------------------------- #
# In: invites from Outlook, Google and Apple
# --------------------------------------------------------------------------- #


def _vcalendar(event: list[str], *, timezone: list[str] | None = None) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *(timezone or []),
            "BEGIN:VEVENT",
            "UID:dst-uid-1",
            "SUMMARY:Sync",
            "ORGANIZER;CN=Nora:mailto:nora@ny.example",
            "ATTENDEE;CN=Me:mailto:me@uk.example",
            "DTSTAMP:20261001T000000Z",
            *event,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


#: What Outlook / Exchange emit for "Eastern Standard Time": a STANDARD + a DAYLIGHT, 1601-based.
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

#: What Google Calendar / Apple Calendar emit: an IANA TZID whose VTIMEZONE restates the rules.
GOOGLE_NEW_YORK = [
    "BEGIN:VTIMEZONE",
    "TZID:America/New_York",
    "X-LIC-LOCATION:America/New_York",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "TZNAME:EDT",
    "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "TZNAME:EST",
    "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]


@pytest.mark.parametrize(
    ("tzid", "timezone"),
    [
        ("Eastern Standard Time", OUTLOOK_EASTERN),  # a Windows Id, resolved by its VTIMEZONE
        ("America/New_York", GOOGLE_NEW_YORK),  # an IANA key
        ("America/New_York", None),  # an IANA key with no VTIMEZONE at all
    ],
    ids=["outlook-windows-id", "google-iana", "bare-iana"],
)
@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("20261021T140000", "20261021T180000Z"),  # EDT, London still on BST: 5 h apart
        ("20261028T140000", "20261028T180000Z"),  # EDT, London on GMT: only 4 h apart
        ("20261031T233000", "20261101T033000Z"),  # the Saturday night before the US change
        ("20261104T140000", "20261104T190000Z"),  # EST
    ],
)
def test_a_new_york_organizer_lands_at_the_right_utc_instant(
    tzid: str, timezone: list[str] | None, local: str, utc: str
) -> None:
    parsed = parse_vcalendar(
        _vcalendar(
            [f"DTSTART;TZID={tzid}:{local}", f"DTEND;TZID={tzid}:{local[:8]}T235959"],
            timezone=timezone,
        )
    )
    assert parsed["dtstart"] == utc
    # The item carries New York's rules, so a phone expands a series in New York time.
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.bias, rules.daylight_bias) == (300, -60)
    assert (rules.standard_date.month, rules.standard_date.week) == (11, 1)
    assert (rules.daylight_date.month, rules.daylight_date.week) == (3, 2)


def test_a_london_invite_in_the_week_after_the_eu_change() -> None:
    event = [
        "DTSTART;TZID=Europe/London:20261026T100000",
        "DTEND;TZID=Europe/London:20261026T110000",
    ]
    parsed = parse_vcalendar(_vcalendar(event))
    assert parsed["dtstart"] == "20261026T100000Z" and parsed["dtend"] == "20261026T110000Z"
    before = parse_vcalendar(
        _vcalendar(
            [
                "DTSTART;TZID=Europe/London:20261019T100000",
                "DTEND;TZID=Europe/London:20261019T110000",
            ]
        )
    )
    assert before["dtstart"] == "20261019T090000Z"


def test_the_occurrence_override_after_the_change_is_keyed_by_its_utc_instant() -> None:
    """A weekly Wednesday 14:00 New York series with the 4 November occurrence moved: the
    RECURRENCE-ID names the original slot in the series' own zone (19:00Z after the US change)."""
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:series-1",
            "SUMMARY:Weekly",
            "ORGANIZER;CN=Nora:mailto:nora@ny.example",
            "ATTENDEE;CN=Me:mailto:me@uk.example",
            "DTSTART;TZID=America/New_York:20261021T140000",
            "DTEND;TZID=America/New_York:20261021T150000",
            "RRULE:FREQ=WEEKLY;BYDAY=WE",
            "SEQUENCE:1",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-1",
            "SUMMARY:Weekly (moved)",
            "ORGANIZER;CN=Nora:mailto:nora@ny.example",
            "RECURRENCE-ID;TZID=America/New_York:20261104T140000",
            "DTSTART;TZID=America/New_York:20261104T160000",
            "DTEND;TZID=America/New_York:20261104T170000",
            "SEQUENCE:1",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    parsed = parse_vcalendar(text)
    assert parsed["dtstart"] == "20261021T180000Z"
    import json

    exceptions = json.loads(parsed["exceptions"])
    assert list(exceptions) == ["20261104T190000Z"]
    assert exceptions["20261104T190000Z"]["StartTime"] == "20261104T210000Z"


# --------------------------------------------------------------------------- #
# A multi-era VTIMEZONE (it was fixed, and the first test's xfail came off)
# --------------------------------------------------------------------------- #

#: A VTIMEZONE that lists the zone's HISTORY first, as Lotus Notes, Zimbra and libical do: US
#: rules to 2006 (last Sunday of October ends DST; first Sunday of April starts it), then the
#: 2007+ rules (first Sunday of November / second Sunday of March).
MULTI_ERA_EASTERN = [
    "BEGIN:VTIMEZONE",
    "TZID:Custom Eastern",
    "BEGIN:STANDARD",
    "DTSTART:19671029T020000",
    "RRULE:FREQ=YEARLY;UNTIL=20061029T060000Z;BYMONTH=10;BYDAY=-1SU",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "END:STANDARD",
    "BEGIN:STANDARD",
    "DTSTART:20071104T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:19870405T020000",
    "RRULE:FREQ=YEARLY;UNTIL=20060402T070000Z;BYMONTH=4;BYDAY=1SU",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "END:DAYLIGHT",
    "BEGIN:DAYLIGHT",
    "DTSTART:20070311T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


def test_a_vtimezone_with_old_eras_first_is_read_in_its_current_era() -> None:
    parsed = parse_vcalendar(
        _vcalendar(
            [
                "DTSTART;TZID=Custom Eastern:20261028T140000",
                "DTEND;TZID=Custom Eastern:20261028T150000",
            ],
            timezone=MULTI_ERA_EASTERN,
        )
    )
    assert parsed["dtstart"] == "20261028T180000Z"


# The pieces of a New York VTIMEZONE in two eras, as Apple Calendar / Lotus / Zimbra write it.
_STD_OLD = [
    "BEGIN:STANDARD",
    "DTSTART:19671029T020000",
    "RRULE:FREQ=YEARLY;UNTIL=20061029T060000Z;BYMONTH=10;BYDAY=-1SU",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "TZNAME:EST",
    "END:STANDARD",
]
_STD_NEW = [
    "BEGIN:STANDARD",
    "DTSTART:20071104T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "TZOFFSETFROM:-0400",
    "TZOFFSETTO:-0500",
    "TZNAME:EST",
    "END:STANDARD",
]
_DST_OLD = [
    "BEGIN:DAYLIGHT",
    "DTSTART:19870405T020000",
    "RRULE:FREQ=YEARLY;UNTIL=20060402T070000Z;BYMONTH=4;BYDAY=1SU",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "TZNAME:EDT",
    "END:DAYLIGHT",
]
_DST_NEW = [
    "BEGIN:DAYLIGHT",
    "DTSTART:20070311T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "TZOFFSETFROM:-0500",
    "TZOFFSETTO:-0400",
    "TZNAME:EDT",
    "END:DAYLIGHT",
]
_ERA_ORDERS = {
    "old-first": (_STD_OLD, _STD_NEW, _DST_OLD, _DST_NEW),
    "newest-first": (_DST_NEW, _DST_OLD, _STD_NEW, _STD_OLD),
    "interleaved": (_DST_NEW, _STD_OLD, _DST_OLD, _STD_NEW),
}


def _eastern_eras(tzid: str, order: str) -> list[str]:
    """New York's VTIMEZONE with both eras of each kind, in the given order."""
    pieces = [line for piece in _ERA_ORDERS[order] for line in piece]
    return ["BEGIN:VTIMEZONE", f"TZID:{tzid}", *pieces, "END:VTIMEZONE"]


def _in_zone(tzid: str, local: str, timezone: list[str], *extra: str) -> dict[str, str]:
    """Parse an invite whose DTSTART / DTEND are ``local`` (+1 h) in ``tzid``."""
    end = datetime.strptime(local, "%Y%m%dT%H%M%S") + timedelta(hours=1)
    return parse_vcalendar(
        _vcalendar(
            [
                f"DTSTART;TZID={tzid}:{local}",
                f"DTEND;TZID={tzid}:{end:%Y%m%dT%H%M%S}",
                *extra,
            ],
            timezone=timezone,
        )
    )


@pytest.mark.parametrize("order", list(_ERA_ORDERS))
@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("20261021T140000", "20261021T180000Z"),  # EDT, London still on BST
        ("20261025T140000", "20261025T180000Z"),  # the EU change day: EDT
        ("20261028T140000", "20261028T180000Z"),  # the week between: EDT, 4 h from London
        ("20261031T233000", "20261101T033000Z"),  # the Saturday night before the US change
        ("20261101T140000", "20261101T190000Z"),  # the US change day, after 02:00: EST
        ("20261104T140000", "20261104T190000Z"),  # EST
    ],
)
def test_an_apple_shaped_new_york_in_two_eras_is_read_in_the_era_of_the_event(
    order: str, local: str, utc: str
) -> None:
    """The 1987-2006 rules and the 2007+ ones, in whichever order they are listed: an event of
    2026 follows the 2007+ rules (the US change on 1 November), never the 2006 ones (25 October)."""
    parsed = _in_zone("Eastern Standard Time", local, _eastern_eras("Eastern Standard Time", order))
    assert parsed["dtstart"] == utc
    # ... and the zone blob an iPhone expands the series by is the 2007+ rule.
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.standard_date.month, rules.standard_date.week) == (11, 1)
    assert (rules.daylight_date.month, rules.daylight_date.week) == (3, 2)


@pytest.mark.parametrize("order", list(_ERA_ORDERS))
@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("20260308T030000", "20260308T070000Z"),  # the 2nd Sunday, just after the change: EDT
        ("20260315T120000", "20260315T160000Z"),  # between the 2nd and the 4th Sunday: EDT
        ("20260322T120000", "20260322T160000Z"),  # the 4th Sunday: EDT
        ("20260304T120000", "20260304T170000Z"),  # before the 2nd Sunday: EST
        ("20260405T120000", "20260405T160000Z"),  # the 1st Sunday of April, 2006's change day: EDT
    ],
)
def test_a_march_2026_date_between_the_second_and_fourth_sunday_is_daylight_time(
    order: str, local: str, utc: str
) -> None:
    """The 1987-2006 era starts DST on the first Sunday of April, so reading that era for a March
    2026 event would put 15 March on standard time (17:00Z for 12:00)."""
    assert (
        _in_zone("Custom Eastern", local, _eastern_eras("Custom Eastern", order))["dtstart"] == utc
    )


@pytest.mark.parametrize("order", list(_ERA_ORDERS))
@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("20050320T140000", "20050320T190000Z"),  # 2005's DST began on 3 April: still EST
        ("20050615T140000", "20050615T180000Z"),  # EDT
        ("20051102T140000", "20051102T190000Z"),  # 2005's DST ended on 30 October: EST
    ],
)
def test_an_event_dated_in_2005_still_uses_the_old_era(order: str, local: str, utc: str) -> None:
    parsed = _in_zone("Custom Eastern", local, _eastern_eras("Custom Eastern", order))
    assert parsed["dtstart"] == utc
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.standard_date.month, rules.standard_date.week) == (10, 5)  # last Sunday of Oct
    assert (rules.daylight_date.month, rules.daylight_date.week) == (4, 1)  # first Sunday of Apr


def test_an_event_in_the_gap_between_two_eras_takes_the_era_that_is_still_running() -> None:
    """January 2007: the old STANDARD and DAYLIGHT have ended (UNTIL 2006) and the new ones start
    later that year; the open-ended era is the fallback, and January is standard time in both."""
    parsed = _in_zone(
        "Custom Eastern", "20070115T140000", _eastern_eras("Custom Eastern", "old-first")
    )
    assert parsed["dtstart"] == "20070115T190000Z"
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.daylight_date.month, rules.daylight_date.week) == (3, 2)


def test_an_until_given_as_a_bare_date_ends_an_era_at_the_end_of_that_day() -> None:
    old_std = [line.replace("UNTIL=20061029T060000Z", "UNTIL=20061029") for line in _STD_OLD]
    old_dst = [line.replace("UNTIL=20060402T070000Z", "UNTIL=20060402") for line in _DST_OLD]
    timezone = [
        "BEGIN:VTIMEZONE",
        "TZID:Custom Eastern",
        *old_std,
        *_STD_NEW,
        *old_dst,
        *_DST_NEW,
        "END:VTIMEZONE",
    ]
    # 29 October 2006 at 23:00 is the last day of the old era (its UNTIL is that DATE): the old
    # rule has ended DST that morning (04:00Z), the 2007+ rule would not have (03:00Z).
    assert _in_zone("Custom Eastern", "20061029T230000", timezone)["dtstart"] == "20061030T040000Z"
    assert _in_zone("Custom Eastern", "20050320T140000", timezone)["dtstart"] == "20050320T190000Z"
    assert _in_zone("Custom Eastern", "20261028T140000", timezone)["dtstart"] == "20261028T180000Z"


def test_a_series_is_read_in_the_era_of_its_dtstart() -> None:
    """The zone model carries one annual rule per series (the EAS TimeZone blob), so the series'
    DTSTART decides the era; every date of that VEVENT agrees with it."""
    timezone = _eastern_eras("Custom Eastern", "old-first")
    now = _in_zone("Custom Eastern", "20261021T140000", timezone, "RRULE:FREQ=WEEKLY;BYDAY=WE")
    assert now["dtstart"] == "20261021T180000Z"
    assert (decode_timezone_blob(now["timezone"]).standard_date.month,) == (11,)
    old = _in_zone("Custom Eastern", "20050615T140000", timezone, "RRULE:FREQ=WEEKLY;BYDAY=WE")
    assert old["dtstart"] == "20050615T180000Z"
    assert (decode_timezone_blob(old["timezone"]).standard_date.month,) == (10,)


def test_the_override_and_exdate_of_a_multi_era_series_agree_with_its_dtstart() -> None:
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *_eastern_eras("Custom Eastern", "old-first"),
            "BEGIN:VEVENT",
            "UID:series-era",
            "SUMMARY:Weekly",
            "ORGANIZER;CN=Nora:mailto:nora@ny.example",
            "ATTENDEE;CN=Me:mailto:me@uk.example",
            "DTSTART;TZID=Custom Eastern:20261021T140000",
            "DTEND;TZID=Custom Eastern:20261021T150000",
            "RRULE:FREQ=WEEKLY;BYDAY=WE",
            "EXDATE;TZID=Custom Eastern:20261028T140000",
            "SEQUENCE:1",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-era",
            "SUMMARY:Weekly (moved)",
            "ORGANIZER;CN=Nora:mailto:nora@ny.example",
            "RECURRENCE-ID;TZID=Custom Eastern:20261104T140000",
            "DTSTART;TZID=Custom Eastern:20261104T160000",
            "DTEND;TZID=Custom Eastern:20261104T170000",
            "SEQUENCE:1",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    parsed = parse_vcalendar(text)
    assert parsed["dtstart"] == "20261021T180000Z"
    assert parsed["exdate"] == "20261028T180000Z"
    import json

    exceptions = json.loads(parsed["exceptions"])
    assert set(exceptions) == {"20261104T190000Z", "20261028T180000Z"}
    assert exceptions["20261104T190000Z"]["StartTime"] == "20261104T210000Z"


#: What Outlook / Exchange emit for "GMT Standard Time" (London): one era of each kind.
OUTLOOK_LONDON = [
    "BEGIN:VTIMEZONE",
    "TZID:GMT Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16010101T020000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0000",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010101T010000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
    "TZOFFSETFROM:+0000",
    "TZOFFSETTO:+0100",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("20261019T100000", "20261019T090000Z"),  # BST
        ("20261024T233000", "20261024T223000Z"),  # the Saturday night before the EU change: BST
        ("20261026T100000", "20261026T100000Z"),  # the week after: GMT
        ("20261028T140000", "20261028T140000Z"),
        ("20260329T030000", "20260329T020000Z"),  # just after the spring change: BST
        ("20050320T140000", "20050320T140000Z"),  # before 2005's change: GMT
        ("20050615T140000", "20050615T130000Z"),  # an old date reads the same single era: BST
        ("15000615T120000", "15000615T110000Z"),  # before the 1601 DTSTART: still the only era
    ],
)
def test_a_single_era_london_vtimezone_is_read_as_it_always_was(local: str, utc: str) -> None:
    parsed = _in_zone("GMT Standard Time", local, OUTLOOK_LONDON)
    assert parsed["dtstart"] == utc
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.standard_date.month, rules.standard_date.week) == (10, 5)
    assert (rules.daylight_date.month, rules.daylight_date.week) == (3, 5)


def test_a_single_era_new_york_vtimezone_is_read_the_same_for_any_date() -> None:
    """Outlook's 1601-based eras are one era of each kind: a 2005 event is read by the modern
    rules (as it always was), not refused or sent to a fallback."""
    for local, utc in [
        (
            "20050320T140000",
            "20050320T180000Z",
        ),  # 2005's real DST began 3 April; the rule says March
        ("20261028T140000", "20261028T180000Z"),
    ]:
        assert _in_zone("Eastern Standard Time", local, OUTLOOK_EASTERN)["dtstart"] == utc


def test_a_one_off_era_is_ignored_while_a_recurring_era_holds() -> None:
    """A STANDARD with an RDATE and no RRULE (a one-off change of offset) does not displace the
    recurring era that holds for the event, listed before or after it."""
    one_off = [
        "BEGIN:STANDARD",
        "DTSTART:20200101T000000",
        "RDATE:20200101T000000",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0600",
        "END:STANDARD",
    ]
    for pieces in ([*one_off, *_STD_NEW, *_DST_NEW], [*_STD_NEW, *_DST_NEW, *one_off]):
        timezone = ["BEGIN:VTIMEZONE", "TZID:Custom Eastern", *pieces, "END:VTIMEZONE"]
        assert (
            _in_zone("Custom Eastern", "20261028T140000", timezone)["dtstart"] == "20261028T180000Z"
        )
        assert (
            _in_zone("Custom Eastern", "20261104T140000", timezone)["dtstart"] == "20261104T190000Z"
        )


def test_a_one_off_era_holds_when_no_recurring_era_does() -> None:
    """Moscow-shaped: recurring rules to 2010, then one STANDARD with an RDATE and a fixed +0400.
    A 2026 event is read in that fixed era -- where the first-listed rules would say +0300."""
    timezone = [
        "BEGIN:VTIMEZONE",
        "TZID:Custom Moscow",
        "BEGIN:STANDARD",
        "DTSTART:19961027T030000",
        "RRULE:FREQ=YEARLY;UNTIL=20101031T000000Z;BYMONTH=10;BYDAY=-1SU",
        "TZOFFSETFROM:+0400",
        "TZOFFSETTO:+0300",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:19930328T020000",
        "RRULE:FREQ=YEARLY;UNTIL=20100328T230000Z;BYMONTH=3;BYDAY=-1SU",
        "TZOFFSETFROM:+0300",
        "TZOFFSETTO:+0400",
        "END:DAYLIGHT",
        "BEGIN:STANDARD",
        "DTSTART:20110327T020000",
        "RDATE:20110327T020000",
        "TZOFFSETFROM:+0300",
        "TZOFFSETTO:+0400",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
    assert _in_zone("Custom Moscow", "20260115T120000", timezone)["dtstart"] == "20260115T080000Z"
    assert _in_zone("Custom Moscow", "20260715T120000", timezone)["dtstart"] == "20260715T080000Z"
    # 2005 is in the recurring era: +0300 in winter.
    assert _in_zone("Custom Moscow", "20050115T120000", timezone)["dtstart"] == "20050115T090000Z"


# --------------------------------------------------------------------------- #
# Fixed (d5af26b: an all-day series' bare-date UNTIL is stored as the
# end instant, midnight UTC of that day). The strict xfail came off when it began to pass.
# --------------------------------------------------------------------------- #


def test_an_all_day_series_until_date_is_stored_as_a_compact_datetime() -> None:
    from pyexchangeserver.content.recurrence import from_rrule, parse_instant

    parsed = parse_vcalendar(
        _vcalendar(
            [
                "DTSTART;VALUE=DATE:20261019",
                "DTEND;VALUE=DATE:20261020",
                "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261102",
            ]
        )
    )
    assert parsed["allday"] == "1" and parsed["dtstart"] == "20261019T000000Z"
    rec = from_rrule(parsed["rrule"])
    assert rec is not None and parse_instant(rec.until) == datetime(2026, 11, 2, tzinfo=UTC)
