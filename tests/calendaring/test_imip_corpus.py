"""iMIP wire-corpus round-trip tests.

The review of this feature asked for behavior "from captured Google/Outlook.com
invites". The corpus below ships as realistic **synthetic** captures modeled on the
real wire shapes those clients emit — multipart/alternative envelopes, RFC 5545
line folding, IANA-TZID (Google) and Windows-TZID (Outlook.com) VTIMEZONEs, the
``X-MICROSOFT-CDO-*`` riders, and RFC 3464 bounce envelopes — not literal customer
captures. The owner's async real-invite field-pass (after merging)
is the compensating control: if a real capture later contradicts a fixture, the
fixture is fixed in a follow-up; an assertion is never weakened to match.

Each fixture drives :func:`pyexchangeserver.delivery.deliver` end-to-end and asserts
the round-trip behaviors: the filed ``message_class``, the stored
iMIP ``Sequence`` and ``MeetingMessageType``, and the calendar
side-effect (placed / refreshed / marked-cancelled / untouched). The
two bounce fixtures assert the bounce/forward guard: a full-copy NDR of an
invite or a cancel files as plain ``IPM.Note`` with ZERO calendar side-effects.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import _meeting_message_type
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

_ATTENDEE = "alice@example.com"
_GOOGLE_ORGANIZER = "carol.organizer@gmail.com"
_OUTLOOK_ORGANIZER = "dave.organizer@outlook.com"
_GOOGLE_UID = "0987abcd-1234-5678-9abc-def012345678@google.com"
_OUTLOOK_UID = "040000008200E00074C5B7101A82E0080000000010203040@outlook.com"
_MEETING_MESSAGE_TYPE_KEY = "eas:Email2:MeetingMessageType"


# --------------------------------------------------------------------------- #
# Fixture builders — realistic Google/Outlook.com wire shapes as raw MIME.
# --------------------------------------------------------------------------- #
def _mime(*lines: str) -> bytes:
    """Join content lines with CRLF and encode — the on-the-wire byte form."""
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _google_request() -> bytes:
    """(a) A Google Calendar REQUEST: multipart/alternative, folded SUMMARY,
    IANA-TZID (America/New_York) VTIMEZONE, SEQUENCE:0."""
    return _mime(
        f"From: Carol Organizer <{_GOOGLE_ORGANIZER}>",
        f"To: {_ATTENDEE}",
        "Subject: Invitation: Q3 Planning Sync @ Sat Aug 1, 2026 10am - 11am (EDT)",
        "Date: Fri, 31 Jul 2026 09:00:00 -0400",
        f"Message-ID: <req-000@{_GOOGLE_ORGANIZER.split('@')[1]}>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/alternative; boundary="----=_goog_req"',
        "",
        "------=_goog_req",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        "You have been invited to Q3 Planning Sync.",
        "",
        "------=_goog_req",
        "Content-Type: text/calendar; charset=UTF-8; method=REQUEST",
        "Content-Transfer-Encoding: 7bit",
        "",
        "BEGIN:VCALENDAR",
        "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        "METHOD:REQUEST",
        "BEGIN:VTIMEZONE",
        "TZID:America/New_York",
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
        "BEGIN:VEVENT",
        "DTSTART;TZID=America/New_York:20260801T100000",
        "DTEND;TZID=America/New_York:20260801T110000",
        "DTSTAMP:20260731T130000Z",
        f"UID:{_GOOGLE_UID}",
        f"ORGANIZER;CN=Carol Organizer:mailto:{_GOOGLE_ORGANIZER}",
        f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE;CN=Alice"
        f"\r\n Attendee:mailto:{_ATTENDEE}",
        "SEQUENCE:0",
        "STATUS:CONFIRMED",
        "LOCATION:HQ Room 4",
        # A folded long SUMMARY (RFC 5545 §3.1): continuation begins with a space.
        "SUMMARY:Q3 Planning Sync with the extended platform and infrastructure\r\n  working group",
        "END:VEVENT",
        "END:VCALENDAR",
        "------=_goog_req--",
    )


def _google_update() -> bytes:
    """(b) A Google UPDATE: same UID, SEQUENCE:1, DTSTART moved a week later."""
    return _mime(
        f"From: Carol Organizer <{_GOOGLE_ORGANIZER}>",
        f"To: {_ATTENDEE}",
        "Subject: Updated invitation: Q3 Planning Sync @ Sat Aug 8, 2026 11am (EDT)",
        "Date: Sat, 01 Aug 2026 09:00:00 -0400",
        f"Message-ID: <req-001@{_GOOGLE_ORGANIZER.split('@')[1]}>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/alternative; boundary="----=_goog_upd"',
        "",
        "------=_goog_upd",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        "This event has been updated.",
        "",
        "------=_goog_upd",
        "Content-Type: text/calendar; charset=UTF-8; method=REQUEST",
        "Content-Transfer-Encoding: 7bit",
        "",
        "BEGIN:VCALENDAR",
        "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
        "VERSION:2.0",
        "METHOD:REQUEST",
        "BEGIN:VTIMEZONE",
        "TZID:America/New_York",
        "BEGIN:DAYLIGHT",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0400",
        "DTSTART:19700308T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
        "END:DAYLIGHT",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:-0400",
        "TZOFFSETTO:-0500",
        "DTSTART:19701101T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
        "END:STANDARD",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "DTSTART;TZID=America/New_York:20260808T110000",
        "DTEND;TZID=America/New_York:20260808T120000",
        "DTSTAMP:20260801T130000Z",
        f"UID:{_GOOGLE_UID}",
        f"ORGANIZER;CN=Carol Organizer:mailto:{_GOOGLE_ORGANIZER}",
        f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{_ATTENDEE}",
        "SEQUENCE:1",
        "STATUS:CONFIRMED",
        "LOCATION:HQ Room 4",
        "SUMMARY:Q3 Planning Sync",
        "END:VEVENT",
        "END:VCALENDAR",
        "------=_goog_upd--",
    )


def _google_cancel() -> bytes:
    """(c) A Google CANCEL: METHOD:CANCEL, STATUS:CANCELLED, SEQUENCE:1, trimmed
    ATTENDEE list, and — as Google emits — no DTEND."""
    return _mime(
        f"From: Carol Organizer <{_GOOGLE_ORGANIZER}>",
        f"To: {_ATTENDEE}",
        "Subject: Canceled: Q3 Planning Sync",
        "Date: Sat, 01 Aug 2026 12:00:00 -0400",
        f"Message-ID: <req-002@{_GOOGLE_ORGANIZER.split('@')[1]}>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/alternative; boundary="----=_goog_cnl"',
        "",
        "------=_goog_cnl",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        "This event has been canceled.",
        "",
        "------=_goog_cnl",
        "Content-Type: text/calendar; charset=UTF-8; method=CANCEL",
        "Content-Transfer-Encoding: 7bit",
        "",
        "BEGIN:VCALENDAR",
        "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
        "VERSION:2.0",
        "METHOD:CANCEL",
        "BEGIN:VEVENT",
        "DTSTART;TZID=America/New_York:20260808T110000",
        "DTSTAMP:20260801T160000Z",
        f"UID:{_GOOGLE_UID}",
        f"ORGANIZER;CN=Carol Organizer:mailto:{_GOOGLE_ORGANIZER}",
        f"ATTENDEE;CN=Alice Attendee:mailto:{_ATTENDEE}",
        "SEQUENCE:1",
        "STATUS:CANCELLED",
        "SUMMARY:Q3 Planning Sync",
        "END:VEVENT",
        "END:VCALENDAR",
        "------=_goog_cnl--",
    )


def _outlook_request() -> bytes:
    """(d) An Outlook.com REQUEST: Windows-TZID ("Eastern Standard Time") VTIMEZONE
    + X-MICROSOFT-CDO-* props. _normalize_dt resolves the non-IANA TZID via the
    invite's own VTIMEZONE (existing code — no alias table needed)."""
    return _mime(
        f"From: Dave Organizer <{_OUTLOOK_ORGANIZER}>",
        f"To: {_ATTENDEE}",
        "Subject: Design review",
        "Date: Fri, 31 Jul 2026 12:00:00 -0400",
        f"Message-ID: <req-100@{_OUTLOOK_ORGANIZER.split('@')[1]}>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/alternative; boundary="----=_ol_req"',
        "",
        "------=_ol_req",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        "When: Saturday, August 01, 2026 2:00 PM-3:00 PM (UTC-05:00) Eastern Time.",
        "",
        "------=_ol_req",
        "Content-Type: text/calendar; charset=UTF-8; method=REQUEST",
        "Content-Transfer-Encoding: 7bit",
        "",
        "BEGIN:VCALENDAR",
        "PRODID:Microsoft Exchange Server 2010",
        "VERSION:2.0",
        "METHOD:REQUEST",
        "BEGIN:VTIMEZONE",
        "TZID:Eastern Standard Time",
        "BEGIN:STANDARD",
        "DTSTART:16011104T020000",
        "TZOFFSETFROM:-0400",
        "TZOFFSETTO:-0500",
        "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010311T020000",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0400",
        "RRULE:FREQ=YEARLY;BYDAY=2SU;BYMONTH=3",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "DTSTART;TZID=Eastern Standard Time:20260801T140000",
        "DTEND;TZID=Eastern Standard Time:20260801T150000",
        "DTSTAMP:20260731T160000Z",
        f"UID:{_OUTLOOK_UID}",
        f"ORGANIZER;CN=Dave Organizer:mailto:{_OUTLOOK_ORGANIZER}",
        f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{_ATTENDEE}",
        "SEQUENCE:0",
        "SUMMARY:Design review",
        "LOCATION:Building 9",
        "X-MICROSOFT-CDO-BUSYSTATUS:BUSY",
        "X-MICROSOFT-CDO-IMPORTANCE:1",
        "X-MICROSOFT-CDO-ALLDAYEVENT:FALSE",
        "X-MICROSOFT-DISALLOW-COUNTER:FALSE",
        "END:VEVENT",
        "END:VCALENDAR",
        "------=_ol_req--",
    )


def _outlook_cancel() -> bytes:
    """(e) An Outlook.com CANCEL for the same UID as (d)."""
    return _mime(
        f"From: Dave Organizer <{_OUTLOOK_ORGANIZER}>",
        f"To: {_ATTENDEE}",
        "Subject: Canceled: Design review",
        "Date: Fri, 31 Jul 2026 15:00:00 -0400",
        f"Message-ID: <req-101@{_OUTLOOK_ORGANIZER.split('@')[1]}>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/alternative; boundary="----=_ol_cnl"',
        "",
        "------=_ol_cnl",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        "This meeting has been canceled.",
        "",
        "------=_ol_cnl",
        "Content-Type: text/calendar; charset=UTF-8; method=CANCEL",
        "Content-Transfer-Encoding: 7bit",
        "",
        "BEGIN:VCALENDAR",
        "PRODID:Microsoft Exchange Server 2010",
        "VERSION:2.0",
        "METHOD:CANCEL",
        "BEGIN:VTIMEZONE",
        "TZID:Eastern Standard Time",
        "BEGIN:STANDARD",
        "DTSTART:16011104T020000",
        "TZOFFSETFROM:-0400",
        "TZOFFSETTO:-0500",
        "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010311T020000",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0400",
        "RRULE:FREQ=YEARLY;BYDAY=2SU;BYMONTH=3",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "DTSTART;TZID=Eastern Standard Time:20260801T140000",
        "DTEND;TZID=Eastern Standard Time:20260801T150000",
        "DTSTAMP:20260731T190000Z",
        f"UID:{_OUTLOOK_UID}",
        f"ORGANIZER;CN=Dave Organizer:mailto:{_OUTLOOK_ORGANIZER}",
        f"ATTENDEE;CN=Alice Attendee:mailto:{_ATTENDEE}",
        "SEQUENCE:1",
        "STATUS:CANCELLED",
        "SUMMARY:Design review",
        "END:VEVENT",
        "END:VCALENDAR",
        "------=_ol_cnl--",
    )


def _bounce(original: bytes, *, subject: str) -> bytes:
    """(f) An RFC 3464 NDR: top-level multipart/report with the full original
    embedded as message/rfc822 — the shape an external MTA's full-copy bounce takes.

    The bounce guard must yield no calendar text from this: _calendar_texts
    skips a multipart/report top level and never descends into message/rfc822.
    """
    body = original.decode("utf-8")
    return _mime(
        "From: Mail Delivery System <MAILER-DAEMON@relay.example>",
        f"To: {_GOOGLE_ORGANIZER}",
        f"Subject: {subject}",
        "Date: Sat, 01 Aug 2026 12:05:00 +0000",
        "Message-ID: <ndr-000@relay.example>",
        "Auto-Submitted: auto-replied",
        "MIME-Version: 1.0",
        'Content-Type: multipart/report; report-type=delivery-status; boundary="----=_ndr"',
        "",
        "------=_ndr",
        "Content-Type: text/plain; charset=UTF-8",
        "",
        f"Delivery to {_ATTENDEE} failed permanently.",
        "",
        "------=_ndr",
        "Content-Type: message/delivery-status",
        "",
        "Reporting-MTA: dns; relay.example",
        "",
        f"Final-Recipient: rfc822; {_ATTENDEE}",
        "Action: failed",
        "Status: 5.1.1",
        "",
        "------=_ndr",
        "Content-Type: message/rfc822",
        "",
        body,
        "------=_ndr--",
    )


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'corpus.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ATTENDEE, "pw", display_name="Alice Attendee")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _appointments(session: Session, mailbox: Mailbox) -> list[Item]:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )


def _appt_by_uid(session: Session, mailbox: Mailbox, uid: str) -> Item:
    match = [a for a in _appointments(session, mailbox) if calendar_prop(a, "UID") == uid]
    assert len(match) == 1, f"expected exactly one appointment for {uid}, got {len(match)}"
    return match[0]


# --------------------------------------------------------------------------- #
# Google REQUEST → UPDATE → CANCEL round trip.
# --------------------------------------------------------------------------- #
def test_google_request_files_and_places_appointment(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(session, attendee, _google_request())
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Request"
        assert calendar_prop(item, "Sequence") == "0"  # initial invite ships SEQUENCE:0
        assert _meeting_message_type(item) == "1"  # initial request

        appt = _appt_by_uid(session, attendee, _GOOGLE_UID)
        assert calendar_prop(appt, "MeetingStatus") == "3"  # meeting, attendee copy
        # IANA TZID resolved: 10:00 America/New_York (EDT) -> 14:00Z.
        assert calendar_prop(appt, "StartTime") == "20260801T140000Z"
        assert calendar_prop(appt, "EndTime") == "20260801T150000Z"


def test_google_update_refreshes_appointment_as_full_update(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _google_request())
        session.flush()

        item = deliver(session, attendee, _google_update())
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Request"
        assert calendar_prop(item, "Sequence") == "1"  # bumped sequence stored
        # Same UID already on the calendar -> full update, not a new invite.
        assert _meeting_message_type(item) == "2"

        # The single appointment is refreshed in place (idempotent by UID), moved.
        assert len(_appointments(session, attendee)) == 1
        appt = _appt_by_uid(session, attendee, _GOOGLE_UID)
        assert calendar_prop(appt, "StartTime") == "20260808T150000Z"  # 11:00 EDT -> 15:00Z
        assert calendar_prop(appt, "MeetingStatus") == "3"


def test_google_cancel_marks_appointment_and_files_cancellation(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _google_request())
        session.flush()
        appt_before = _appt_by_uid(session, attendee, _GOOGLE_UID)
        cn_before = appt_before.change_number

        item = deliver(session, attendee, _google_cancel())
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        assert calendar_prop(item, "Sequence") == "1"  # cancel carries SEQUENCE:1
        # [MS-ASEMAIL] 2.2.2.47 defines no cancellation value -> 0.
        assert not any(p.prop_key == _MEETING_MESSAGE_TYPE_KEY for p in item.properties)
        assert _meeting_message_type(item) == "0"

        # Marked cancelled in place (never deleted, never duplicated).
        assert len(_appointments(session, attendee)) == 1
        appt = _appt_by_uid(session, attendee, _GOOGLE_UID)
        assert calendar_prop(appt, "MeetingStatus") == "7"  # meeting|received|cancelled
        assert appt.change_number > cn_before


# --------------------------------------------------------------------------- #
# Outlook.com REQUEST → CANCEL round trip (Windows-TZID VTIMEZONE path).
# --------------------------------------------------------------------------- #
def test_outlook_request_resolves_windows_tzid_and_places(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(session, attendee, _outlook_request())
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Request"
        assert calendar_prop(item, "Sequence") == "0"
        assert _meeting_message_type(item) == "1"

        appt = _appt_by_uid(session, attendee, _OUTLOOK_UID)
        # "Eastern Standard Time" is not an IANA name — resolved via the invite's own
        # VTIMEZONE (DAYLIGHT in effect Aug 1): 14:00 -> 18:00Z.
        assert calendar_prop(appt, "StartTime") == "20260801T180000Z"
        assert calendar_prop(appt, "EndTime") == "20260801T190000Z"
        assert calendar_prop(appt, "MeetingStatus") == "3"


def test_outlook_cancel_marks_the_outlook_appointment(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _outlook_request())
        session.flush()

        item = deliver(session, attendee, _outlook_cancel())
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        appt = _appt_by_uid(session, attendee, _OUTLOOK_UID)
        assert calendar_prop(appt, "MeetingStatus") == "7"


# --------------------------------------------------------------------------- #
# Bounce/forward guard: a full-copy NDR must never touch the calendar.
# --------------------------------------------------------------------------- #
def test_bounced_request_files_as_plain_note_with_no_calendar_effect(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(
            session,
            attendee,
            _bounce(_google_request(), subject="Undelivered Mail Returned to Sender"),
        )
        session.flush()

        # The embedded REQUEST must not classify the NDR as a meeting message.
        assert item.message_class == "IPM.Note"
        assert _appointments(session, attendee) == []  # zero calendar side-effects


def test_bounced_cancel_does_not_cancel_an_existing_appointment(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        # A genuine invite places the live appointment (MeetingStatus 3).
        deliver(session, attendee, _google_request())
        session.flush()
        cn_before = _appt_by_uid(session, attendee, _GOOGLE_UID).change_number

        # A full-copy bounce embedding a CANCEL for that UID must NOT mark it
        # cancelled — the guard skips the message/rfc822-nested calendar part.
        item = deliver(
            session,
            attendee,
            _bounce(_google_cancel(), subject="Delivery Status Notification (Failure)"),
        )
        session.flush()

        assert item.message_class == "IPM.Note"
        appt = _appt_by_uid(session, attendee, _GOOGLE_UID)
        assert calendar_prop(appt, "MeetingStatus") == "3"  # still live, not 7
        assert appt.change_number == cn_before  # not even a change-number bump
