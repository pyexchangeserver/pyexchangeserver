"""iMIP parsing/normalization and Global Object ID encoding (pure functions)."""

from __future__ import annotations

import json

import pytest

from pyexchangeserver.content.globalobjid import decode_global_obj_id, encode_global_obj_id
from pyexchangeserver.content.imip import (
    Party,
    build_vcalendar,
    extract_meeting_cancellation,
    extract_meeting_reply,
    extract_meeting_request,
    parse_vcalendar,
)


def _vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VCALENDAR", "METHOD:REQUEST", "BEGIN:VEVENT", *lines, "END:VEVENT"])


def test_tzid_time_normalizes_to_utc() -> None:
    # 09:00 America/New_York in July (EDT, UTC-4) -> 13:00 UTC.
    data = parse_vcalendar(
        _vevent(
            "DTSTART;TZID=America/New_York:20260720T090000",
            "DTEND;TZID=America/New_York:20260720T100000",
        )
    )
    assert data["dtstart"] == "20260720T130000Z"
    assert data["dtend"] == "20260720T140000Z"
    assert "allday" not in data


def test_utc_z_time_passes_through() -> None:
    data = parse_vcalendar(_vevent("DTSTART:20260720T160000Z", "DTEND:20260720T170000Z"))
    assert data["dtstart"] == "20260720T160000Z"
    assert data["dtend"] == "20260720T170000Z"


def test_all_day_date_normalizes_and_flags() -> None:
    data = parse_vcalendar(_vevent("DTSTART;VALUE=DATE:20260720", "DTEND;VALUE=DATE:20260721"))
    assert data["dtstart"] == "20260720T000000Z"
    assert data["dtend"] == "20260721T000000Z"
    assert data["allday"] == "1"


def test_floating_time_treated_as_utc() -> None:
    data = parse_vcalendar(_vevent("DTSTART:20260720T090000"))
    assert data["dtstart"] == "20260720T090000Z"


def test_unknown_tzid_falls_back_without_raising() -> None:
    # This used to feed "Eastern Standard Time" and pin the UTC label; a Windows Id is a zone
    # now (next test), so the fallback is shown with a name nothing knows.
    data = parse_vcalendar(_vevent("DTSTART;TZID=Nowhere Standard Time:20260720T090000"))
    assert data["dtstart"] == "20260720T090000Z"  # best-effort: labelled UTC


def test_bare_windows_tzid_is_read_as_the_windows_zone() -> None:
    """A Windows Id with no VTIMEZONE is that zone, not UTC.
    09:00 Eastern Standard Time on a July day is EDT (UTC-4): 13:00Z."""
    data = parse_vcalendar(
        _vevent(
            "DTSTART;TZID=Eastern Standard Time:20260720T090000",
            "DTEND;TZID=Eastern Standard Time:20260720T100000",
        )
    )
    assert data["dtstart"] == "20260720T130000Z"
    assert data["dtend"] == "20260720T140000Z"
    # ...and the verbatim TZID is kept for the answer's RECURRENCE-ID (RFC 5546 3.2.3)
    assert data["tzid"] == "Eastern Standard Time"


def test_bare_windows_tzid_in_winter_uses_the_winter_offset() -> None:
    data = parse_vcalendar(_vevent("DTSTART;TZID=Pacific Standard Time:20261201T090000"))
    assert data["dtstart"] == "20261201T170000Z"  # PST, UTC-8


def test_the_invites_own_vtimezone_still_beats_the_windows_table() -> None:
    """A conformant sender's VTIMEZONE is authoritative over the table's reading of its name."""
    lines = [
        "BEGIN:VCALENDAR",
        "METHOD:REQUEST",
        "BEGIN:VTIMEZONE",
        "TZID:Pacific Standard Time",
        "BEGIN:STANDARD",
        "DTSTART:16010101T000000",
        "TZOFFSETFROM:+0300",
        "TZOFFSETTO:+0300",
        "END:STANDARD",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "DTSTART;TZID=Pacific Standard Time:20261201T090000",
        "END:VEVENT",
    ]
    data = parse_vcalendar("\r\n".join(lines))
    assert data["dtstart"] == "20261201T060000Z"  # the invite's +03:00, not the table's -08:00


def test_organizer_with_colon_in_quoted_cn() -> None:
    data = parse_vcalendar(_vevent('ORGANIZER;CN="Carol: Boss":mailto:carol@example.com'))
    assert data["organizer"] == "carol@example.com"


def test_organizer_without_params() -> None:
    data = parse_vcalendar(_vevent("ORGANIZER:mailto:carol@example.com"))
    assert data["organizer"] == "carol@example.com"


def test_transp_tracks_busy_status() -> None:
    def transp(busy: int) -> str:
        v = build_vcalendar(
            uid="u",
            dtstamp="20260101T000000Z",
            dtstart="20260101T000000Z",
            dtend="20260101T010000Z",
            summary="s",
            organizer=Party("o@x"),
            attendees=[Party("a@y")],
            busy_status=busy,
        )
        return next(line for line in v.splitlines() if line.startswith("TRANSP:"))

    assert transp(0) == "TRANSP:TRANSPARENT"  # Free
    assert transp(4) == "TRANSP:TRANSPARENT"  # WorkingElsewhere
    assert transp(1) == "TRANSP:OPAQUE"  # Tentative
    assert transp(2) == "TRANSP:OPAQUE"  # Busy


def _seq_event(*, method: str = "REQUEST", sequence: int = 0) -> str:
    return build_vcalendar(
        uid="u",
        dtstamp="20260101T000000Z",
        dtstart="20260101T000000Z",
        dtend="20260101T010000Z",
        summary="s",
        organizer=Party("o@x"),
        attendees=[Party("a@y")],
        method=method,
        sequence=sequence,
    )


def test_sequence_defaults_to_zero_and_parameterizes() -> None:
    assert "SEQUENCE:0" in _seq_event()  # default: the initial REQUEST
    assert "SEQUENCE:3" in _seq_event(sequence=3)  # an organizer's third bump


def test_cancel_method_emits_status_cancelled() -> None:
    # RFC 5546 §3.2.5: only a CANCEL carries STATUS:CANCELLED (Google/Outlook.com
    # key cancellation processing off it); a REQUEST must not.
    cancel = _seq_event(method="CANCEL", sequence=1)
    assert "METHOD:CANCEL" in cancel
    assert "STATUS:CANCELLED" in cancel
    assert "SEQUENCE:1" in cancel
    assert "STATUS:CANCELLED" not in _seq_event(method="REQUEST")


def test_inbound_sequence_is_surfaced_verbatim() -> None:
    # RFC 5546 §2.1.4: the organizer's SEQUENCE is surfaced for storage so an
    # outbound REPLY/bump echoes it. Stored verbatim (readers apply isdigit-or-0).
    assert parse_vcalendar(_vevent("UID:u", "SEQUENCE:3"))["sequence"] == "3"
    # A non-numeric value is kept as-is rather than raising (the reader guards it).
    assert parse_vcalendar(_vevent("UID:u", "SEQUENCE:bogus"))["sequence"] == "bogus"
    # Absent SEQUENCE surfaces no key (readers treat the absence as 0).
    assert "sequence" not in parse_vcalendar(_vevent("UID:u"))


def _minimal_vcalendar(
    organizer: Party, attendee: Party, *, summary: str = "Sync", location: str = ""
) -> str:
    return build_vcalendar(
        uid="u-param",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary=summary,
        organizer=organizer,
        attendees=[attendee],
        location=location,
    )


def test_cn_with_comma_or_colon_is_quoted_and_roundtrips() -> None:
    # RFC 5545: a parameter value containing :;, must be DQUOTE-wrapped — TEXT
    # backslash escaping (CN=Smith\, John) would corrupt the line.
    ical = _minimal_vcalendar(
        Party("john@example.com", "Smith, John"), Party("carol@example.com", "Carol: Boss")
    )
    assert 'ORGANIZER;CN="Smith, John":mailto:john@example.com' in ical
    assert 'ATTENDEE;CN="Carol: Boss";' in ical
    data = parse_vcalendar(ical)
    assert data["organizer"] == "john@example.com"  # quoted CN did not break parsing


def test_cn_caret_encodes_double_quotes() -> None:
    # RFC 6868: a literal DQUOTE cannot appear in a parameter value; caret-encode it.
    ical = _minimal_vcalendar(Party("bob@example.com", 'Bob "Bobby" B'), Party("a@example.com"))
    assert "ORGANIZER;CN=Bob ^'Bobby^' B:mailto:bob@example.com" in ical
    assert parse_vcalendar(ical)["organizer"] == "bob@example.com"


def test_summary_and_location_text_escaping_roundtrips() -> None:
    summary = "Q3; plan, review \\ retro"
    location = "Bldg 5, room 2; annex\nfloor 3"
    ical = _minimal_vcalendar(
        Party("o@example.com", "O"),
        Party("a@example.com", "A"),
        summary=summary,
        location=location,
    )
    data = parse_vcalendar(ical)
    assert data["summary"] == summary  # '\,'/'\;'/'\\'/'\n' reversed on inbound
    assert data["location"] == location


def test_extract_meeting_request_survives_unknown_charset() -> None:
    ical = _vevent(
        "UID:charset-uid",
        "DTSTART:20260720T160000Z",
        "DTEND:20260720T170000Z",
        "SUMMARY:Design review",
    )
    raw = (
        b"From: carol@remote.example\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Design review\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: text/calendar; charset="x-bogus-charset"; method=REQUEST\r\n'
        b"\r\n" + ical.encode("ascii")
    )
    data = extract_meeting_request(raw)
    assert data is not None  # the bad charset did not raise or drop the invite
    assert data["uid"] == "charset-uid"
    assert data["dtstart"] == "20260720T160000Z"


def _invite_email(*, extra_headers: str = "") -> bytes:
    """A minimal single-part ``text/calendar; method=REQUEST`` invite email."""
    ical = _vevent("UID:embed-uid", "DTSTART:20260720T160000Z", "DTEND:20260720T170000Z")
    return (
        b"From: carol@remote.example\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Design review\r\n"
        b"MIME-Version: 1.0\r\n" + extra_headers.encode("ascii") + b"Content-Type: text/calendar; "
        b"method=REQUEST\r\n"
        b"\r\n" + ical.encode("ascii")
    )


def _wrap(original: bytes, *, top_content_type: str) -> bytes:
    """Wrap ``original`` as an embedded ``message/rfc822`` part (bounce/forward)."""
    boundary = "==bnd=="
    return (
        b"From: mailer@remote.example\r\n"
        b"To: carol@remote.example\r\n"
        b"Subject: wrapper\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: "
        + top_content_type.encode("ascii")
        + b'; boundary="'
        + boundary.encode()
        + b'"\r\n\r\n'
        b"--" + boundary.encode() + b"\r\n"
        b"Content-Type: text/plain\r\n\r\nA human-readable explanation.\r\n"
        b"--" + boundary.encode() + b"\r\n"
        b"Content-Type: message/rfc822\r\n\r\n" + original + b"\r\n"
        b"--" + boundary.encode() + b"--\r\n"
    )


def test_plain_invite_extracts_as_control() -> None:
    # Positive control: the un-wrapped invite the guard tests below embed does parse.
    assert extract_meeting_request(_invite_email()) is not None


def test_auto_submitted_invite_is_not_a_meeting_message() -> None:
    # RFC 3834 §2: an automatic message (Auto-Submitted != no) must never be read
    # as a meeting message — otherwise an auto-forwarded invite re-files calendars.
    auto = _invite_email(extra_headers="Auto-Submitted: auto-generated\r\n")
    assert extract_meeting_request(auto) is None
    # The exempt value "no" still parses.
    exempt = _invite_email(extra_headers="Auto-Submitted: no\r\n")
    assert extract_meeting_request(exempt) is not None


def test_bounced_invite_ndr_is_not_a_meeting_message() -> None:
    # An external MTA's full-copy bounce (multipart/report embedding the original
    # invite as message/rfc822) must file as plain mail — descending into the
    # embedded original would rewrite the organizer's own appointment by UID.
    ndr = _wrap(_invite_email(), top_content_type="multipart/report; report-type=delivery-status")
    assert extract_meeting_request(ndr) is None


def test_forwarded_original_invite_is_skipped() -> None:
    # Even a non-report forward (multipart/mixed embedding the invite as
    # message/rfc822) must not classify the carrier as a meeting message.
    forward = _wrap(_invite_email(), top_content_type="multipart/mixed")
    assert extract_meeting_request(forward) is None


def test_global_obj_id_roundtrips_unicode_without_collision() -> None:
    one = encode_global_obj_id("café-uid")
    two = encode_global_obj_id("cafè-uid")
    assert one != two  # distinct UIDs must not collide
    assert decode_global_obj_id(one) == "café-uid"
    assert decode_global_obj_id(two) == "cafè-uid"


def test_global_obj_id_layout() -> None:
    blob = encode_global_obj_id("evt-1")
    assert blob[:16].hex() == "040000008200e00074c5b7101a82e008"
    assert int.from_bytes(blob[36:40], "little") == len(blob) - 40  # declared size == data len


def _own_invite_ical() -> str:
    """An invite in our own outbound format: non-IANA TZID backed by a VTIMEZONE."""
    from pyexchangeserver.content.imip import build_vcalendar
    from pyexchangeserver.content.wintz import build_vtimezone, decode_timezone_blob, tzid_for
    from pyexchangeserver.eas.dataclasses.timezone import encode_timezone

    rules = decode_timezone_blob(encode_timezone("America/New_York", year=2026))
    tzid = tzid_for(rules)
    return build_vcalendar(
        uid="u-tz",
        dtstamp="20260709T120000Z",
        dtstart="20260713T100000",  # local wall time (EDT)
        dtend="20260713T103000",
        summary="Weekly review",
        organizer=Party("alice@example.com", "Alice"),
        attendees=[Party("bob@example.com", "Bob")],
        rrule="FREQ=WEEKLY;BYDAY=MO",
        tzid=tzid,
        vtimezone=build_vtimezone(rules, tzid),
    )


def test_non_iana_tzid_resolved_via_vtimezone() -> None:
    # Our own invites use TZID=UTC-0500-DST; round-tripping through parse must
    # use the accompanying VTIMEZONE, not fall back to "treat local as UTC".
    data = parse_vcalendar(_own_invite_ical())
    assert data["dtstart"] == "20260713T140000Z"  # 10:00 EDT -> 14:00 UTC
    assert data["dtend"] == "20260713T143000Z"


def test_non_iana_tzid_resolved_in_winter_offset() -> None:
    ical = (
        _own_invite_ical().replace("20260713T10", "20260112T10").replace("20260713T14", "ignored")
    )
    data = parse_vcalendar(ical)
    assert data["dtstart"] == "20260112T150000Z"  # 10:00 EST -> 15:00 UTC


def test_vtimezone_lines_do_not_leak_into_vevent() -> None:
    # The VTIMEZONE's own DTSTART/RRULE must never be read as event properties.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VTIMEZONE",
            "TZID:X",
            "BEGIN:STANDARD",
            "DTSTART:19701101T020000",
            "TZOFFSETFROM:-0400",
            "TZOFFSETTO:-0500",
            "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
            "END:STANDARD",
            "END:VTIMEZONE",
            "BEGIN:VEVENT",
            "UID:leak-test",
            "DTSTART:20260720T160000Z",
            "SUMMARY:No leak",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    data = parse_vcalendar(ical)
    assert data["dtstart"] == "20260720T160000Z"  # the VEVENT's, not 1970
    assert "rrule" not in data  # the VTIMEZONE's yearly rule must not appear
    assert data["method"] == "REQUEST"


# --- B3.3: multi-VEVENT / RECURRENCE-ID / EXDATE parse ([MS-OXCICAL] 2.1.3.1.1.20.x) ---


def test_master_plus_override_single_vcalendar() -> None:
    # Google's normal recurring shape: one master VEVENT + a RECURRENCE-ID override
    # in a single VCALENDAR. The override must NOT clobber the master's DTSTART; it
    # folds into result["exceptions"] in the B3.0 stored shape instead.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:series-1",
            "DTSTART:20260720T160000Z",
            "DTEND:20260720T170000Z",
            "SUMMARY:Weekly sync",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-1",
            "RECURRENCE-ID:20260727T160000Z",
            "DTSTART:20260727T180000Z",
            "DTEND:20260727T190000Z",
            "SUMMARY:Weekly sync (moved)",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    data = parse_vcalendar(ical)
    assert data["dtstart"] == "20260720T160000Z"  # master's own start intact
    assert data["rrule"] == "FREQ=WEEKLY;BYDAY=MO"
    assert "recurrenceid" not in data  # the flat result is the master, not an override
    assert json.loads(data["exceptions"]) == {
        "20260727T160000Z": {
            "StartTime": "20260727T180000Z",
            "EndTime": "20260727T190000Z",
            "Subject": "Weekly sync (moved)",
        }
    }


def test_override_only_request_keeps_signal_and_entry() -> None:
    # An override-only REQUEST (no master VEVENT): project the override flat AND keep
    # its recurrenceid signal, and STILL emit its own exception entry — delivery merges
    # exclusively from result["exceptions"], so without the entry the B3.4 merge no-ops.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:series-2",
            "RECURRENCE-ID:20260727T160000Z",
            "DTSTART:20260727T180000Z",
            "DTEND:20260727T190000Z",
            "SUMMARY:Moved occurrence",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    data = parse_vcalendar(ical)
    assert data["recurrenceid"] == "20260727T160000Z"  # the override-only signal
    assert data["dtstart"] == "20260727T180000Z"  # flat scalars create the orphan
    assert json.loads(data["exceptions"]) == {
        "20260727T160000Z": {
            "StartTime": "20260727T180000Z",
            "EndTime": "20260727T190000Z",
            "Subject": "Moved occurrence",
        }
    }


def test_foreign_uid_override_not_attached(caplog: pytest.LogCaptureFixture) -> None:
    # A forwarded/published VCALENDAR carrying an unrelated second event: its override
    # has a different UID and must NOT attach to our master's exceptions.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:mine",
            "DTSTART:20260720T160000Z",
            "DTEND:20260720T170000Z",
            "SUMMARY:My series",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:someone-else",
            "RECURRENCE-ID:20260727T160000Z",
            "DTSTART:20260727T180000Z",
            "SUMMARY:Not mine",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    with caplog.at_level("WARNING", logger="pyexchangeserver.content.imip"):
        data = parse_vcalendar(ical)
    assert data["dtstart"] == "20260720T160000Z"
    assert "exceptions" not in data  # the foreign override attached nothing
    assert any("master UID" in message for message in caplog.messages)


def test_exdate_multi_value_and_tzid_become_deleted_entries() -> None:
    # EXDATE arrives as comma-separated values, TZID params, AND repeated lines — all
    # three occur in the wild; each value normalizes to a Deleted exception entry.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:series-3",
            "DTSTART:20260720T160000Z",
            "DTEND:20260720T170000Z",
            "SUMMARY:Daily standup",
            "RRULE:FREQ=DAILY",
            "EXDATE;TZID=America/New_York:20260721T120000,20260722T120000",  # 12:00 EDT
            "EXDATE:20260723T160000Z",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    data = parse_vcalendar(ical)
    assert json.loads(data["exceptions"]) == {
        "20260721T160000Z": {"Deleted": True},  # 12:00 EDT -> 16:00 UTC
        "20260722T160000Z": {"Deleted": True},
        "20260723T160000Z": {"Deleted": True},
    }


def test_range_thisandfuture_tolerated_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    # RANGE=THISANDFUTURE splits the series (RFC 5546 §3.2.6); with no expansion engine
    # we record only the single override and log the deferral rather than raising.
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:series-4",
            "DTSTART:20260720T160000Z",
            "DTEND:20260720T170000Z",
            "SUMMARY:Series",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:series-4",
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260727T160000Z",
            "DTSTART:20260727T180000Z",
            "SUMMARY:From here on",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    with caplog.at_level("WARNING", logger="pyexchangeserver.content.imip"):
        data = parse_vcalendar(ical)
    exceptions = json.loads(data["exceptions"])
    assert exceptions["20260727T160000Z"]["StartTime"] == "20260727T180000Z"
    assert any("THISANDFUTURE" in message for message in caplog.messages)


def test_recurrence_id_non_iana_tzid_via_vtimezone() -> None:
    # A RECURRENCE-ID named in a non-IANA (Windows/synthetic) TZID must resolve through
    # the invite's own VTIMEZONE rules, not the "treat local as UTC" fallback.
    from pyexchangeserver.content.wintz import build_vtimezone, decode_timezone_blob, tzid_for
    from pyexchangeserver.eas.dataclasses.timezone import encode_timezone

    rules = decode_timezone_blob(encode_timezone("America/New_York", year=2026))
    tzid = tzid_for(rules)
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            *build_vtimezone(rules, tzid),
            "BEGIN:VEVENT",
            "UID:tz-series",
            f"DTSTART;TZID={tzid}:20260713T100000",
            f"DTEND;TZID={tzid}:20260713T103000",
            "SUMMARY:Weekly review",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:tz-series",
            f"RECURRENCE-ID;TZID={tzid}:20260720T100000",  # occurrence's original start
            f"DTSTART;TZID={tzid}:20260720T140000",  # moved to the afternoon
            "SUMMARY:Weekly review (afternoon)",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    data = parse_vcalendar(ical)
    exceptions = json.loads(data["exceptions"])
    # 10:00 EDT -> 14:00 UTC keys the entry; the moved start 14:00 EDT -> 18:00 UTC.
    assert exceptions["20260720T140000Z"] == {
        "StartTime": "20260720T180000Z",
        "Subject": "Weekly review (afternoon)",
    }


# --------------------------------------------------------------------------- #
# responserequested — did the organizer ask for an accept/decline notification?
# --------------------------------------------------------------------------- #


def test_response_requested_from_attendee_rsvp_true() -> None:
    """RFC 5545 ATTENDEE;RSVP=TRUE is the ordinary "please respond" signal."""
    data = parse_vcalendar(
        _vevent("UID:u", "ATTENDEE;ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:alice@example.com")
    )
    assert data["responserequested"] == "1"


def test_response_requested_false_when_attendees_present_without_rsvp() -> None:
    """Attendees but nobody flagged RSVP -> the organizer wants no reply."""
    data = parse_vcalendar(
        _vevent("UID:u", "ATTENDEE;ROLE=REQ-PARTICIPANT:mailto:alice@example.com")
    )
    assert data["responserequested"] == "0"


def test_x_microsoft_isresponserequested_overrides_rsvp() -> None:
    """Outlook's explicit flag wins over the ATTENDEE RSVP param, both ways."""
    off = parse_vcalendar(
        _vevent(
            "UID:u",
            "ATTENDEE;RSVP=TRUE:mailto:alice@example.com",
            "X-MICROSOFT-ISRESPONSEREQUESTED:FALSE",
        )
    )
    assert off["responserequested"] == "0"
    on = parse_vcalendar(
        _vevent(
            "UID:u",
            "ATTENDEE:mailto:alice@example.com",
            "X-MICROSOFT-ISRESPONSEREQUESTED:TRUE",
        )
    )
    assert on["responserequested"] == "1"


def test_response_requested_defaults_to_one_with_no_signal() -> None:
    """No ATTENDEE and no Outlook flag: default to notifying — a missed organizer
    notification is a worse failure than a redundant one."""
    assert parse_vcalendar(_vevent("UID:u"))["responserequested"] == "1"


def test_extract_meeting_request_carries_response_requested() -> None:
    """The key reaches delivery through the REQUEST extractor (the only reader)."""
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid="rr-uid",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="RSVP check",
        organizer=organizer,
        attendees=[alice],
    )
    mime = b"Content-Type: text/calendar; method=REQUEST\r\n\r\n" + vcalendar.encode()
    parsed = extract_meeting_request(mime)
    assert parsed is not None
    assert parsed["responserequested"] == "1"


def _calendar_mime(header_method: str, body_method: str | None, *event: str) -> bytes:
    """A message whose text/calendar part says ``method=header_method`` while the VCALENDAR says
    ``METHOD:body_method`` (or nothing)."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    if body_method is not None:
        lines.append(f"METHOD:{body_method}")
    lines += ["BEGIN:VEVENT", "UID:method-uid", "DTSTART:20260720T160000Z", *event, "END:VEVENT"]
    lines.append("END:VCALENDAR")
    head = f"Content-Type: text/calendar; method={header_method}\r\n\r\n"
    return head.encode() + "\r\n".join(lines).encode()


def test_the_calendar_method_beats_a_stamped_header_method() -> None:
    """RFC 6047 section 2.4: a client that stamps every calendar part ``method=REQUEST`` (the
    MS-ASCAL / MS-ASEMAIL suites' helper does) still sends a CANCEL or a REPLY when its VCALENDAR
    says so -- that is not a new invitation."""
    cancel = _calendar_mime("REQUEST", "CANCEL", "STATUS:CANCELLED")
    assert extract_meeting_request(cancel) is None
    assert extract_meeting_cancellation(cancel) is not None

    reply = _calendar_mime("REQUEST", "REPLY", "ATTENDEE;PARTSTAT=ACCEPTED:mailto:bob@example.com")
    assert extract_meeting_request(reply) is None
    found = extract_meeting_reply(reply)
    assert found is not None and found.partstat == "ACCEPTED"


def test_the_header_method_stands_when_the_calendar_names_none() -> None:
    invite = _calendar_mime("REQUEST", None)
    assert extract_meeting_request(invite) is not None
    cancel = _calendar_mime("CANCEL", None, "STATUS:CANCELLED")
    assert extract_meeting_cancellation(cancel) is not None
    assert extract_meeting_request(cancel) is None
