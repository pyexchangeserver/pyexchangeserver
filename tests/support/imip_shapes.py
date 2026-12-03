"""Meeting mail in the shapes real calendar clients send.

Outlook.com / Exchange Online, Google Calendar and Apple Calendar each write the same meeting
differently: Windows time zone ids with a VTIMEZONE and ``X-MICROSOFT-*`` riders (Teams join text
in the notes), IANA ids with a notification card for a mail body and a ``Sender:`` of Google's own,
``EMAIL=`` / ``SENT-BY=`` parameters and an alarm. These builders write those shapes by hand from
what the protocols and the live 2026-10-13/14 Outlook.com round trips showed; no real mail is
copied in. Every address is on a ``.example`` domain.

Each ``*_mail`` returns the raw RFC 5322 message; ``*_calendar`` returns just the VCALENDAR text
(for parser tests).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, session_scope, user_by_address

# --------------------------------------------------------------------------- #
# Outlook.com / Exchange Online
# --------------------------------------------------------------------------- #

#: The Windows "GMT Standard Time" VTIMEZONE an Exchange invite carries ([MS-OXCICAL] 2.1.3.1.1.19).
GMT_STANDARD_TIME = (
    "BEGIN:VTIMEZONE",
    "TZID:GMT Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16010101T020000",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010101T010000",
    "TZOFFSETFROM:+0000",
    "TZOFFSETTO:+0100",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
)

OUTLOOK_ORGANIZER = "olivia.outlook@outlook.example"
GOOGLE_ORGANIZER = "gus.google@gmail.example"
APPLE_ORGANIZER = "ada.apple@icloud.example"

TEAMS_URL = "https://teams.microsoft.example/l/meetup-join/19%3ameeting_AbC123%40thread.v2/0"


def outlook_calendar(
    *,
    uid: str,
    summary: str,
    attendees: Sequence[tuple[str, str]],
    method: str = "REQUEST",
    sequence: int = 0,
    dtstamp: str = "20261013T231000Z",
    start: str = "20261020T110000",
    end: str = "20261020T113000",
    organizer: tuple[str, str] = (OUTLOOK_ORGANIZER, "Olivia Outlook"),
    teams: bool = True,
    recurrence_id: str | None = None,
    rrule: str | None = None,
    location: str = "Microsoft Teams Meeting",
    alarm: str | None = "-PT15M",
    importance_class: str = "PUBLIC",
) -> str:
    """An Exchange Online meeting as its iMIP writes it: ``GMT Standard Time`` with its VTIMEZONE,
    ``CN=<address>`` attendee lines, the ``X-MICROSOFT-*`` riders, a Teams join block in
    DESCRIPTION and a ``VALARM``. ``alarm`` is the TRIGGER (None: no alarm)."""
    notes = "Agenda: roadmap review.\\n\\n"
    if teams:
        notes += (
            "________________________________________________________________________________\\n"
            "Microsoft Teams meeting\\nJoin on your computer or mobile app\\n"
            f"Click here to join the meeting<{TEAMS_URL}>\\n"
        )
    lines = [
        "BEGIN:VCALENDAR",
        f"METHOD:{method}",
        "PRODID:Microsoft Exchange Server 2010",
        "VERSION:2.0",
        *GMT_STANDARD_TIME,
        "BEGIN:VEVENT",
        f"ORGANIZER;CN={organizer[1]}:MAILTO:{organizer[0]}",
        *(
            f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE;CN={name}:"
            f"MAILTO:{address}"
            for address, name in attendees
        ),
        f"DESCRIPTION;LANGUAGE=en-US:{notes}",
        f"UID:{uid}",
        f"SUMMARY;LANGUAGE=en-US:{summary}",
        *([f"RECURRENCE-ID;TZID=GMT Standard Time:{recurrence_id}"] if recurrence_id else []),
        f"DTSTART;TZID=GMT Standard Time:{start}",
        f"DTEND;TZID=GMT Standard Time:{end}",
        *([f"RRULE:{rrule}"] if rrule else []),
        f"CLASS:{importance_class}",
        "PRIORITY:5",
        f"DTSTAMP:{dtstamp}",
        "TRANSP:OPAQUE",
        "STATUS:CONFIRMED" if method != "CANCEL" else "STATUS:CANCELLED",
        f"SEQUENCE:{sequence}",
        f"LOCATION;LANGUAGE=en-US:{location}",
        f"X-MICROSOFT-CDO-APPT-SEQUENCE:{sequence}",
        "X-MICROSOFT-CDO-OWNERAPPTID:2114520421",
        "X-MICROSOFT-CDO-BUSYSTATUS:TENTATIVE",
        "X-MICROSOFT-CDO-INTENDEDSTATUS:BUSY",
        "X-MICROSOFT-CDO-ALLDAYEVENT:FALSE",
        "X-MICROSOFT-CDO-IMPORTANCE:1",
        "X-MICROSOFT-CDO-INSTTYPE:0",
        "X-MICROSOFT-ONLINEMEETINGCONFLINK:" + TEAMS_URL,
        "X-MICROSOFT-SKYPETEAMSMEETINGURL:" + TEAMS_URL,
        'X-MICROSOFT-SKYPETEAMSPROPERTIES:{"cid":"19:meeting_AbC123@thread.v2",'
        '"private":true,"type":0,"mid":0,"rid":0,"uid":null}',
        "X-MICROSOFT-DONOTFORWARDMEETING:FALSE",
        "X-MICROSOFT-DISALLOW-COUNTER:FALSE",
        "X-MICROSOFT-REQUESTEDATTENDANCEMODE:DEFAULT",
        "X-MICROSOFT-ISRESPONSEREQUESTED:TRUE",
        *(
            [
                "BEGIN:VALARM",
                "DESCRIPTION:REMINDER",
                f"TRIGGER;RELATED=START:{alarm}",
                "ACTION:DISPLAY",
                "END:VALARM",
            ]
            if alarm
            else []
        ),
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)


def outlook_mail(
    to: str,
    *,
    sender: str = OUTLOOK_ORGANIZER,
    sender_name: str = "Olivia Outlook",
    subject: str | None = None,
    summary: str = "Roadmap review",
    html_notes: str | None = None,
    **calendar: Any,
) -> bytes:
    """An Exchange Online invite: text/plain + text/html + text/calendar, whose HTML body is the
    appointment body (the Teams block as a link), under the plain Subject = SUMMARY."""
    calendar.setdefault("attendees", [(to, to)])
    ical = outlook_calendar(summary=summary, **calendar)
    html = html_notes or (
        "<html><body><p>Agenda: roadmap review.</p>"
        f'<p>Microsoft Teams meeting <a href="{TEAMS_URL}">Click here to join the meeting</a></p>'
        "</body></html>"
    )
    return _assemble(
        sender=sender,
        sender_name=sender_name,
        to=to,
        subject=subject if subject is not None else summary,
        plain="Agenda: roadmap review.\nMicrosoft Teams meeting\n" + TEAMS_URL + "\n",
        html=html,
        ical=ical,
        method=str(calendar.get("method", "REQUEST")),
    )


# --------------------------------------------------------------------------- #
# Google Calendar
# --------------------------------------------------------------------------- #


def google_calendar(
    *,
    uid: str,
    summary: str,
    attendees: Sequence[tuple[str, str]],
    method: str = "REQUEST",
    sequence: int = 0,
    dtstamp: str = "20261013T120000Z",
    start: str = "20261020T110000",
    end: str = "20261020T113000",
    organizer: tuple[str, str] = (GOOGLE_ORGANIZER, "Gus Google"),
    description: str | None = "Weekly sync\\nJoin: https://meet.google.example/abc-defg-hij",
    location: str = "HQ Room 4",
    rooms: Sequence[tuple[str, str]] = (),
    optional: Sequence[tuple[str, str]] = (),
    accepted: Sequence[tuple[str, str]] = (),
    alarm: str | None = "-P0DT0H10M0S",
    privacy: str | None = None,
    transp: str = "OPAQUE",
    tzid: str = "Europe/London",
    recurrence_id: str | None = None,
    rrule: str | None = None,
) -> str:
    """A Google Calendar invite: IANA TZID (no VTIMEZONE needed, Google ships one anyway), the
    organizer among the attendees, ``X-NUM-GUESTS``, a room as a RESOURCE, optional guests, a
    guest who has already ACCEPTED, and an alarm written ``-P0DT0H10M0S``."""

    def guest(address: str, name: str, *, role: str, partstat: str, cutype: str) -> str:
        return (
            f"ATTENDEE;CUTYPE={cutype};ROLE={role};PARTSTAT={partstat};RSVP=TRUE;"
            f"CN={name};X-NUM-GUESTS=0:mailto:{address}"
        )

    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"DTSTART;TZID={tzid}:{start}",
        f"DTEND;TZID={tzid}:{end}",
        *([f"RECURRENCE-ID;TZID={tzid}:{recurrence_id}"] if recurrence_id else []),
        *([f"RRULE:{rrule}"] if rrule else []),
        f"DTSTAMP:{dtstamp}",
        f"ORGANIZER;CN={organizer[1]}:mailto:{organizer[0]}",
        f"UID:{uid}",
        guest(
            organizer[0],
            organizer[1],
            role="REQ-PARTICIPANT",
            partstat="ACCEPTED",
            cutype="INDIVIDUAL",
        ),
        *(
            guest(a, n, role="REQ-PARTICIPANT", partstat="NEEDS-ACTION", cutype="INDIVIDUAL")
            for a, n in attendees
        ),
        *(
            guest(a, n, role="OPT-PARTICIPANT", partstat="NEEDS-ACTION", cutype="INDIVIDUAL")
            for a, n in optional
        ),
        *(
            guest(a, n, role="REQ-PARTICIPANT", partstat="ACCEPTED", cutype="INDIVIDUAL")
            for a, n in accepted
        ),
        *(
            guest(a, n, role="NON-PARTICIPANT", partstat="ACCEPTED", cutype="RESOURCE")
            for a, n in rooms
        ),
        "CREATED:20261001T090000Z",
        *([f"DESCRIPTION:{description}"] if description is not None else []),
        "LAST-MODIFIED:20261013T120000Z",
        f"LOCATION:{location}",
        f"SEQUENCE:{sequence}",
        "STATUS:CONFIRMED" if method != "CANCEL" else "STATUS:CANCELLED",
        f"SUMMARY:{summary}",
        f"TRANSP:{transp}",
        *([f"CLASS:{privacy}"] if privacy else []),
        *(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                "DESCRIPTION:This is an event reminder",
                f"TRIGGER:{alarm}",
                "END:VALARM",
            ]
            if alarm
            else []
        ),
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)


def google_mail(
    to: str,
    *,
    summary: str = "Standup",
    subject: str | None = None,
    sender: str = GOOGLE_ORGANIZER,
    sender_name: str = "Gus Google",
    **calendar: Any,
) -> bytes:
    """A Google Calendar invitation: the Subject is a notification title ("Invitation: Standup @
    Tue Oct 20, 2026 11am - 11:30am (BST) (<you>)"), the mail body is Google's HTML card with RSVP
    links, ``Sender:`` is Google's notification address -- and SUMMARY is the real title."""
    calendar.setdefault("attendees", [(to, "Pyx Attendee")])
    ical = google_calendar(summary=summary, **calendar)
    title = subject or f"Invitation: {summary} @ Tue Oct 20, 2026 11am - 11:30am (BST) ({to})"
    card = (
        '<html><body><div class="card"><h3>Invitation from Google Calendar</h3>'
        f"<p>{summary}</p><p>When: Tue Oct 20, 2026 11am</p>"
        '<a href="https://calendar.google.example/calendar/event?action=RESPOND&rst=1">Yes</a> '
        '<a href="https://calendar.google.example/calendar/event?action=RESPOND&rst=2">No</a>'
        "<p>You are receiving this email because you are an attendee. Invitation from Google "
        "Calendar: https://calendar.google.example/calendar/ </p></div></body></html>"
    )
    return _assemble(
        sender=sender,
        sender_name=sender_name,
        to=to,
        subject=title,
        plain=f"Invitation from Google Calendar\n\n{summary}\n\nReply for {to}: Yes No Maybe\n",
        html=card,
        ical=ical,
        method=str(calendar.get("method", "REQUEST")),
        headers={"Sender": "Google Calendar <calendar-notification@google.example>"},
    )


# --------------------------------------------------------------------------- #
# Apple Calendar (iCloud)
# --------------------------------------------------------------------------- #


def apple_calendar(
    *,
    uid: str,
    summary: str,
    attendees: Sequence[tuple[str, str]],
    method: str = "REQUEST",
    sequence: int = 0,
    dtstamp: str = "20261013T130000Z",
    start: str = "20261020T110000",
    end: str | None = "20261020T120000",
    duration: str | None = None,
    all_day: bool = False,
    organizer: tuple[str, str] = (APPLE_ORGANIZER, "Ada Apple"),
    sent_by: str | None = None,
    alarm: str | None = "-PT1H",
    privacy: str | None = None,
    notes: str | None = None,
    tzid: str = "Europe/London",
) -> str:
    """An Apple Calendar invitation: IANA TZID plus its own VTIMEZONE, ``EMAIL=`` on every party,
    ``X-APPLE-*`` riders and an alarm. ``all_day`` writes ``VALUE=DATE`` starts (and, with ``end``
    None, no DTEND at all); ``duration`` writes ``DURATION`` in place of DTEND; ``sent_by`` makes
    the ORGANIZER a person someone else is sending for."""
    date = ";VALUE=DATE" if all_day else f";TZID={tzid}"
    sent = f';SENT-BY="mailto:{sent_by}"' if sent_by else ""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Apple Inc.//iOS 26.0//EN",
        "CALSCALE:GREGORIAN",
        f"METHOD:{method}",
        "BEGIN:VTIMEZONE",
        f"TZID:{tzid}",
        "BEGIN:DAYLIGHT",
        "TZOFFSETFROM:+0000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
        "DTSTART:19810329T010000",
        "TZNAME:BST",
        "TZOFFSETTO:+0100",
        "END:DAYLIGHT",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0100",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
        "DTSTART:19961027T020000",
        "TZNAME:GMT",
        "TZOFFSETTO:+0000",
        "END:STANDARD",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dtstamp}",
        f"DTSTART{date}:{start[:8] if all_day else start}",
        *(
            [f"DTEND{date}:{end[:8] if all_day else end}"]
            if end is not None and duration is None
            else []
        ),
        *([f"DURATION:{duration}"] if duration else []),
        f"SUMMARY:{summary}",
        f"ORGANIZER;CN={organizer[1]};EMAIL={organizer[0]}{sent}:mailto:{organizer[0]}",
        *(
            f"ATTENDEE;CN={name};CUTYPE=INDIVIDUAL;EMAIL={address};PARTSTAT=NEEDS-ACTION;"
            f"ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:{address}"
            for address, name in attendees
        ),
        *([f"DESCRIPTION:{notes}"] if notes else []),
        *([f"CLASS:{privacy}"] if privacy else []),
        f"SEQUENCE:{sequence}",
        "TRANSP:OPAQUE",
        "X-APPLE-TRAVEL-ADVISORY-BEHAVIOR:AUTOMATIC",
        *(
            [
                "BEGIN:VALARM",
                "X-WR-ALARMUID:5F4B6C3A-1111-4222-8333-444455556666",
                "UID:5F4B6C3A-1111-4222-8333-444455556666",
                f"TRIGGER:{alarm}",
                "ATTACH;VALUE=URI:Chord",
                "ACTION:AUDIO",
                "END:VALARM",
            ]
            if alarm
            else []
        ),
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)


def apple_mail(
    to: str,
    *,
    summary: str = "Design crit",
    sender: str = APPLE_ORGANIZER,
    sender_name: str = "Ada Apple",
    **calendar: Any,
) -> bytes:
    """An Apple Calendar invitation: a one-line generated plain body, the .ics as text/calendar."""
    calendar.setdefault("attendees", [(to, "Pyx Attendee")])
    ical = apple_calendar(summary=summary, **calendar)
    return _assemble(
        sender=sender,
        sender_name=sender_name,
        to=to,
        subject=summary,
        plain=f"{sender_name} would like to invite you to an event.\n",
        html=None,
        ical=ical,
        method=str(calendar.get("method", "REQUEST")),
    )


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #


def _assemble(
    *,
    sender: str,
    sender_name: str,
    to: str,
    subject: str,
    plain: str,
    html: str | None,
    ical: str,
    method: str,
    headers: dict[str, str] | None = None,
) -> bytes:
    """text/plain [+ text/html] + text/calendar;method= as multipart/alternative."""
    message = EmailMessage()
    message["From"] = f"{sender_name} <{sender}>"
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime(2026, 10, 13, 23, 10, tzinfo=UTC))
    message["Message-ID"] = make_msgid(domain=sender.split("@")[1])
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(plain)
    if html is not None:
        message.add_alternative(html, subtype="html")
    message.add_alternative(ical, subtype="calendar", params={"method": method})
    return message.as_bytes()


def deliver_raw(factory: sessionmaker[Session], address: str, raw: bytes) -> Item:
    """Deliver ``raw`` into ``address``'s mailbox the way inbound SMTP does; the filed message."""
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        session.expunge(item)
        return item


def date_invitation_mail(lines: list[str], *, method: str = "REQUEST", to: str) -> bytes:
    """A hand-written invitation whose VEVENT carries ``lines`` (the builders above cannot spell an
    all-day meeting's ``VALUE=DATE`` values); organizer carol@remote.example, one required guest."""
    calendar = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
            "VERSION:2.0",
            f"METHOD:{method}",
            "BEGIN:VEVENT",
            "ORGANIZER;CN=Carol Organizer:mailto:carol@remote.example",
            f"ATTENDEE;CN=Alice;ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:{to}",
            "DTSTAMP:20261013T100000Z",
            "SUMMARY:Off-site",
            *lines,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    return (
        "From: Carol Organizer <carol@remote.example>\r\n"
        f"To: {to}\r\nSubject: Off-site\r\nDate: Tue, 13 Oct 2026 10:00:00 +0000\r\n"
        "Message-ID: <date-invitation@remote.example>\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: text/calendar; method={method}; charset=utf-8\r\n\r\n{calendar}"
    ).encode()
