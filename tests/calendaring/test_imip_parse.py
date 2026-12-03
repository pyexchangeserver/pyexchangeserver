"""What an inbound invite says, parsed in full.

``parse_vcalendar`` used to keep a handful of VEVENT properties and drop the rest: the title and
the notes (SUMMARY / DESCRIPTION: the delivery layer used the MAIL's Subject and body instead),
the guest list with its names and roles, the organizer's name, the reminder (VALARM), the privacy
class, when the organizer last changed the meeting (DTSTAMP) and an event's length when it has
no DTEND. The shapes below are what Outlook.com, Google Calendar and Apple Calendar write
(``tests/support/imip_shapes.py``); the expectations are [MS-OXCICAL] 2.1.3.1.1.20.x.
"""

from __future__ import annotations

import json

import pytest

from imip_shapes import apple_calendar, google_calendar, outlook_calendar
from pyexchangeserver.content.imip import (
    Party,
    build_vcalendar,
    dtstamp_of,
    extract_meeting_reply,
    parse_vcalendar,
    sequence_of,
)

ME = "user-a@example.org"


def _guests(data: dict[str, str]) -> list[dict[str, object]]:
    return json.loads(data["guests"])


def _vevent(*lines: str, method: str = "REQUEST") -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            f"METHOD:{method}",
            "BEGIN:VEVENT",
            "UID:u",
            "DTSTART:20261020T100000Z",
            *lines,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


# --- the three clients ------------------------------------------------------------------------ #


def test_an_outlook_com_invite_is_read_in_full() -> None:
    data = parse_vcalendar(
        outlook_calendar(
            uid="ol-1", summary="Roadmap review", attendees=[(ME, ME), ("bea@x.example", "Bea")]
        )
    )
    assert data["summary"] == "Roadmap review"  # SUMMARY;LANGUAGE=en-US:...
    assert data["description"].startswith("Agenda: roadmap review.\n\n")
    assert "Microsoft Teams meeting\nJoin on your computer or mobile app" in data["description"]
    assert data["organizer"] == "olivia.outlook@outlook.example"
    assert data["organizername"] == "Olivia Outlook"
    assert data["prodid"] == "Microsoft Exchange Server 2010"
    assert data["dtstamp"] == "20261013T231000Z"
    assert data["sensitivity"] == "0"  # CLASS:PUBLIC
    assert data["reminder"] == "15"  # VALARM TRIGGER;RELATED=START:-PT15M
    assert data["dtstart"] == "20261020T100000Z"  # 11:00 GMT Standard Time in October = BST
    assert _guests(data) == [
        {"Email": ME, "Name": ME, "Type": 1, "Status": None},  # Outlook's CN is the address
        {"Email": "bea@x.example", "Name": "Bea", "Type": 1, "Status": None},
    ]
    # the alarm's own DESCRIPTION ("REMINDER") never leaks into the event
    assert "REMINDER" not in data["description"]


def test_a_google_invite_is_read_in_full() -> None:
    data = parse_vcalendar(
        google_calendar(
            uid="g-1",
            summary="Standup",
            attendees=[(ME, "Pyx A")],
            optional=[("opt@x.example", "Opal Optional")],
            accepted=[("acc@x.example", "Abe Accepted")],
            rooms=[("room4@resource.example", "HQ Room 4")],
            privacy="PRIVATE",
        )
    )
    assert data["summary"] == "Standup"
    assert data["description"] == "Weekly sync\nJoin: https://meet.google.example/abc-defg-hij"
    assert data["organizername"] == "Gus Google"
    assert data["sensitivity"] == "2"  # CLASS:PRIVATE
    assert data["reminder"] == "10"  # TRIGGER:-P0DT0H10M0S
    guests = {g["Email"]: g for g in _guests(data)}
    # the organizer is among Google's attendees, already ACCEPTED (status 3)
    assert guests["gus.google@gmail.example"]["Status"] == 3
    assert (guests[ME]["Type"], guests[ME]["Status"]) == (1, None)  # NEEDS-ACTION: no answer
    assert guests["opt@x.example"]["Type"] == 2  # OPT-PARTICIPANT
    assert (guests["acc@x.example"]["Name"], guests["acc@x.example"]["Status"]) == (
        "Abe Accepted",
        3,
    )
    assert (guests["room4@resource.example"]["Type"]) == 3  # a room / NON-PARTICIPANT is a resource


def test_an_apple_invite_names_its_sender_and_its_length() -> None:
    data = parse_vcalendar(
        apple_calendar(
            uid="a-1",
            summary="Design crit",
            attendees=[(ME, "Pyx")],
            end=None,
            duration="PT90M",
            sent_by="assistant@icloud.example",
            alarm="-PT1H",
            privacy="CONFIDENTIAL",
        )
    )
    assert data["sentby"] == "assistant@icloud.example"  # ORGANIZER;SENT-BY="mailto:..."
    assert data["organizer"] == "ada.apple@icloud.example"
    assert data["organizername"] == "Ada Apple"
    assert data["sensitivity"] == "3"
    assert data["reminder"] == "60"
    assert data["dtstart"] == "20261020T100000Z"
    assert data["dtend"] == "20261020T113000Z"  # DTSTART + DURATION:PT90M
    assert "description" not in data  # Apple wrote no notes


# --- DURATION and date-only starts -------------------------------------------------------- #


@pytest.mark.parametrize(
    ("duration", "end"),
    [
        ("PT1H", "20261020T110000Z"),
        ("PT45M", "20261020T104500Z"),
        ("P1D", "20261021T100000Z"),
        ("P1W", "20261027T100000Z"),
        ("P1DT2H30M", "20261021T123000Z"),
        ("PT0S", "20261020T100000Z"),
        ("+PT1H", "20261020T110000Z"),
    ],
)
def test_a_duration_gives_the_missing_end(duration: str, end: str) -> None:
    assert parse_vcalendar(_vevent(f"DURATION:{duration}"))["dtend"] == end


def test_a_date_only_start_lasts_one_day() -> None:
    ical = _vevent("DTSTART;VALUE=DATE:20261020").replace("DTSTART:20261020T100000Z\r\n", "")
    data = parse_vcalendar(ical)
    assert (data["dtstart"], data["dtend"], data["allday"]) == (
        "20261020T000000Z",
        "20261021T000000Z",
        "1",
    )


def test_a_date_only_start_with_a_duration_follows_it() -> None:
    ical = _vevent("DTSTART;VALUE=DATE:20261020", "DURATION:P3D").replace(
        "DTSTART:20261020T100000Z\r\n", ""
    )
    assert parse_vcalendar(ical)["dtend"] == "20261023T000000Z"


def test_a_timed_start_with_neither_ends_where_it_starts() -> None:
    assert parse_vcalendar(_vevent())["dtend"] == "20261020T100000Z"  # RFC 5545 section 3.6.1


@pytest.mark.parametrize("junk", ["", "1H", "PT", "P", "-", "PTxH", "P99999999999999999W"])
def test_an_unusable_duration_is_not_a_length(junk: str) -> None:
    data = parse_vcalendar(_vevent(f"DURATION:{junk}"))
    assert data["dtend"] == "20261020T100000Z"


def test_an_explicit_end_is_never_replaced() -> None:
    data = parse_vcalendar(_vevent("DTEND:20261020T120000Z", "DURATION:PT1H"))
    assert data["dtend"] == "20261020T120000Z"


def test_an_occurrence_override_without_an_end_has_no_length_of_its_own() -> None:
    """It is as long as the series says; a zero-length end would shrink the occurrence."""
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:s",
            "DTSTART:20261013T100000Z",
            "DTEND:20261013T110000Z",
            "RRULE:FREQ=WEEKLY",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:s",
            "RECURRENCE-ID:20261020T100000Z",
            "DTSTART:20261020T140000Z",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    entry = json.loads(parse_vcalendar(ical)["exceptions"])["20261020T100000Z"]
    assert entry == {"StartTime": "20261020T140000Z"}


# --- the reminder (VALARM) --------------------------------------------------------------------- #


def _alarm(*lines: str) -> list[str]:
    return ["BEGIN:VALARM", *lines, "END:VALARM"]


@pytest.mark.parametrize(
    ("trigger", "minutes"),
    [
        ("-PT15M", "15"),
        ("-PT1H", "60"),
        ("-P1D", "1440"),
        ("-P2W", "20160"),
        ("-P0DT0H30M0S", "30"),
        ("PT0S", "0"),
        ("PT10M", "10"),  # the sign is dropped: the absolute value is the lead ([MS-OXCICAL])
    ],
)
def test_a_duration_trigger_is_the_reminder_lead(trigger: str, minutes: str) -> None:
    data = parse_vcalendar(_vevent(*_alarm(f"TRIGGER:{trigger}", "ACTION:DISPLAY")))
    assert data["reminder"] == minutes


def test_an_absolute_trigger_is_its_distance_from_the_start() -> None:
    alarm = _alarm("TRIGGER;VALUE=DATE-TIME:20261020T084500Z", "ACTION:DISPLAY")
    assert parse_vcalendar(_vevent(*alarm))["reminder"] == "75"


def test_the_alarm_may_come_before_the_start() -> None:
    ical = _vevent(*_alarm("TRIGGER;VALUE=DATE-TIME:20261020T090000Z")).replace(
        "DTSTART:20261020T100000Z\r\n", ""
    )
    ical = ical.replace("BEGIN:VALARM", "BEGIN:VALARM", 1).replace(
        "END:VALARM", "END:VALARM\r\nDTSTART:20261020T100000Z"
    )
    assert parse_vcalendar(ical)["reminder"] == "60"


@pytest.mark.parametrize("trigger", ["soon", "", "PT", "TRIGGER"])
def test_an_unreadable_trigger_sets_no_reminder(trigger: str) -> None:
    assert "reminder" not in parse_vcalendar(_vevent(*_alarm(f"TRIGGER:{trigger}")))


def test_no_alarm_means_no_reminder() -> None:
    assert "reminder" not in parse_vcalendar(_vevent())


def test_only_the_first_alarm_counts() -> None:
    both = _alarm("TRIGGER:-PT5M") + _alarm("TRIGGER:-PT1H")
    assert parse_vcalendar(_vevent(*both))["reminder"] == "5"


def test_the_alarms_own_text_stays_out_of_the_event() -> None:
    data = parse_vcalendar(
        _vevent(
            "SUMMARY:Real title",
            "DESCRIPTION:Real notes",
            *_alarm("DESCRIPTION:Alarm text", "SUMMARY:Alarm summary", "TRIGGER:-PT5M"),
        )
    )
    assert (data["summary"], data["description"]) == ("Real title", "Real notes")


# --- notes ------------------------------------------------------------------------------------- #


def test_description_is_unescaped_text() -> None:
    data = parse_vcalendar(_vevent(r"DESCRIPTION:Line one\nLine two\, with a comma\; and \\ slash"))
    assert data["description"] == "Line one\nLine two, with a comma; and \\ slash"


def test_x_alt_desc_html_is_kept_only_for_text_html() -> None:
    html = parse_vcalendar(_vevent(r"X-ALT-DESC;FMTTYPE=text/html:<p>Join <b>here</b></p>\n"))
    assert html["htmldescription"] == "<p>Join <b>here</b></p>\n"
    other = parse_vcalendar(_vevent("X-ALT-DESC;FMTTYPE=text/rtf:{\\rtf1 hi}"))
    bare = parse_vcalendar(_vevent("X-ALT-DESC:<p>no format</p>"))
    assert "htmldescription" not in other and "htmldescription" not in bare


@pytest.mark.parametrize(
    ("klass", "sensitivity"),
    [
        ("PUBLIC", "0"),
        ("public", "0"),
        ("X-PERSONAL", "1"),
        ("PERSONAL", "1"),
        ("PRIVATE", "2"),
        ("CONFIDENTIAL", "3"),
    ],
)
def test_class_maps_to_sensitivity(klass: str, sensitivity: str) -> None:
    assert parse_vcalendar(_vevent(f"CLASS:{klass}"))["sensitivity"] == sensitivity


def test_an_unknown_class_says_nothing() -> None:
    assert "sensitivity" not in parse_vcalendar(_vevent("CLASS:SECRET-AGENT"))


# --- guests ------------------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("params", "kind"),
    [
        ("", 1),  # no ROLE at all: required
        ("ROLE=REQ-PARTICIPANT", 1),
        ("ROLE=CHAIR", 1),
        ("ROLE=OPT-PARTICIPANT", 2),
        ("ROLE=NON-PARTICIPANT", 3),
        ("CUTYPE=RESOURCE", 3),
        ("CUTYPE=ROOM", 3),
        # the first row of the [MS-OXCICAL] table that fits: REQ-PARTICIPANT comes before RESOURCE
        ("CUTYPE=RESOURCE;ROLE=REQ-PARTICIPANT", 1),
        ("CUTYPE=ROOM;ROLE=OPT-PARTICIPANT", 2),
        ("CUTYPE=INDIVIDUAL;ROLE=BOGUS", 1),
    ],
)
def test_role_and_cutype_make_the_attendee_type(params: str, kind: int) -> None:
    line = (
        f"ATTENDEE;{params};CN=G:mailto:g@x.example"
        if params
        else "ATTENDEE;CN=G:mailto:g@x.example"
    )
    (guest,) = _guests(parse_vcalendar(_vevent(line)))
    assert guest["Type"] == kind


def test_partstat_is_the_status_only_when_it_is_an_answer() -> None:
    lines = [
        f"ATTENDEE;PARTSTAT={state};CN=P {state}:mailto:{state.lower()}@x.example"
        for state in ("ACCEPTED", "DECLINED", "TENTATIVE", "NEEDS-ACTION", "DELEGATED")
    ]
    statuses = {
        str(g["Email"]).split("@")[0]: g["Status"]
        for g in _guests(parse_vcalendar(_vevent(*lines)))
    }
    assert statuses == {
        "accepted": 3,
        "declined": 4,
        "tentative": 2,
        "needs-action": None,
        "delegated": None,
    }


def test_a_quoted_cn_with_special_characters_is_kept_whole() -> None:
    line = 'ATTENDEE;CN="Doe, Jane: Boss";ROLE=REQ-PARTICIPANT:mailto:jane@x.example'
    (guest,) = _guests(parse_vcalendar(_vevent(line)))
    assert guest["Name"] == "Doe, Jane: Boss"


def test_a_caret_encoded_cn_is_decoded() -> None:
    (guest,) = _guests(parse_vcalendar(_vevent("ATTENDEE;CN=Sam ^'Sunny^' Day:mailto:s@x.example")))
    assert guest["Name"] == 'Sam "Sunny" Day'


def test_a_guest_without_a_mail_address_is_left_out() -> None:
    data = parse_vcalendar(
        _vevent("ATTENDEE;CN=Nobody:invalid:nomail", "ATTENDEE;CN=Real:mailto:real@x.example")
    )
    assert [g["Email"] for g in _guests(data)] == ["real@x.example"]


def test_a_repeated_guest_is_listed_once_the_first_time() -> None:
    data = parse_vcalendar(
        _vevent(
            "ATTENDEE;CN=First:mailto:dup@x.example",
            "ATTENDEE;CN=Second:mailto:DUP@x.example",
        )
    )
    assert [(g["Email"], g["Name"]) for g in _guests(data)] == [("dup@x.example", "First")]


def test_an_invite_without_attendees_has_no_guest_list() -> None:
    assert "guests" not in parse_vcalendar(_vevent())


def test_the_addresses_list_used_to_route_replies_is_unchanged() -> None:
    data = parse_vcalendar(
        _vevent("ATTENDEE;CN=A:mailto:a@x.example", "ATTENDEE;CN=B:mailto:b@x.example")
    )
    assert json.loads(data["attendees"]) == ["a@x.example", "b@x.example"]


# --- ordering inputs --------------------------------------------------------------------------- #


def test_dtstamp_is_compact_utc() -> None:
    assert parse_vcalendar(_vevent("DTSTAMP:20261013T231000Z"))["dtstamp"] == "20261013T231000Z"


def test_dtstamp_and_sequence_accessors() -> None:
    data = parse_vcalendar(_vevent("DTSTAMP:20261013T231000Z", "SEQUENCE:7"))
    assert (dtstamp_of(data), sequence_of(data)) == ("20261013T231000Z", 7)
    assert (dtstamp_of({}), sequence_of({})) == ("", None)
    assert (dtstamp_of({"dtstamp": "yesterday"}), sequence_of({"sequence": "x"})) == ("", None)


def test_a_reply_carries_its_sequence_and_time() -> None:
    reply = build_vcalendar(
        uid="r",
        dtstamp="20261013T231500Z",
        dtstart="20261020T100000Z",
        dtend="20261020T110000Z",
        summary="re",
        organizer=Party(email="o@x.example"),
        attendees=[Party(email=ME, partstat="ACCEPTED")],
        method="REPLY",
        sequence=4,
    )
    mime = (
        "From: p@x.example\r\nTo: o@x.example\r\nSubject: re\r\nMIME-Version: 1.0\r\n"
        'Content-Type: text/calendar; method=REPLY; charset="utf-8"\r\n\r\n' + reply
    ).encode()
    found = extract_meeting_reply(mime)
    assert found is not None
    assert (found.sequence, found.dtstamp) == (4, "20261013T231500Z")


# --- the outbound side: a response's COMMENT -------------------------------------------- #


def test_a_reply_with_a_comment_carries_it_as_comment_and_description() -> None:
    ical = build_vcalendar(
        uid="r",
        dtstamp="20261013T231500Z",
        dtstart="20261020T100000Z",
        dtend="20261020T110000Z",
        summary="Standup",
        organizer=Party(email="o@x.example", name="Ola"),
        attendees=[Party(email=ME, partstat="DECLINED")],
        method="REPLY",
        comment="Sorry, clash; back next week",
    )
    unfolded = ical.replace("\r\n ", "")
    assert "COMMENT:Sorry\\, clash\\; back next week\r\n" in unfolded
    assert "DESCRIPTION:Sorry\\, clash\\; back next week\r\n" in unfolded  # Outlook reads either


def test_a_long_comment_is_folded_to_75_octets() -> None:
    ical = build_vcalendar(
        uid="r",
        dtstamp="20261013T231500Z",
        dtstart="20261020T100000Z",
        dtend="20261020T110000Z",
        summary="Standup",
        organizer=Party(email="o@x.example"),
        attendees=[Party(email=ME, partstat="ACCEPTED")],
        method="REPLY",
        comment="word " * 60,
    )
    lines = ical.split("\r\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("COMMENT:"))
    folded = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.startswith(" "):
            break
        folded.append(line)
    assert len(folded) > 1 and all(len(line.encode()) <= 75 for line in folded)
    assert ("COMMENT:" + "word " * 60).strip() in ical.replace("\r\n ", "")


def test_no_comment_adds_no_comment_property() -> None:
    ical = build_vcalendar(
        uid="r",
        dtstamp="20261013T231500Z",
        dtstart="20261020T100000Z",
        dtend="20261020T110000Z",
        summary="Standup",
        organizer=Party(email="o@x.example"),
        attendees=[Party(email=ME, partstat="ACCEPTED")],
        method="REPLY",
    )
    assert "COMMENT" not in ical
