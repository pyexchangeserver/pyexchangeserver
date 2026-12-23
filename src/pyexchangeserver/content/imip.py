"""iMIP (iCalendar-over-email) generation for meeting invitations.

Builds a ``text/calendar; method=REQUEST`` VEVENT from a meeting per [MS-OXCICAL],
wrapped in an email for the outbound queue. Datetimes are the EAS compact form
(``yyyyMMddTHHmmssZ``), which is already valid iCalendar UTC.
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage, MIMEPart
from email.utils import format_datetime, make_msgid
from functools import cached_property
from itertools import islice
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import allday, timefmt
from .calzone import (
    CalendarZone,
    iana_for_windows_name,
    local_to_utc_compact,
    zone_for_name,
    zone_for_rules,
)
from .headerguard import DEFAULT_POLICY, CalendarMessage, parse_bytes
from .mime import fit_addresses, format_address, header_safe, part_text
from .recurrence import parse_instant
from .wintz import (
    YEARS_PROPERTY,
    TimeZoneRules,
    TransitionRule,
    rules_from_offsets,
    utc_from_local,
    year_end_rule,
    year_start_rule,
)

logger = logging.getLogger(__name__)

_BUSY = {0: "FREE", 1: "TENTATIVE", 2: "BUSY", 3: "OOF", 4: "WORKINGELSEWHERE"}
# TRANSP tracks free/busy: only Free (0) and WorkingElsewhere (4) are TRANSPARENT
# ([MS-OXCICAL] 2.1.3.1.1.20.25) — Tentative is OPAQUE like Busy/OOF.
_TRANSPARENT = {0, 4}
_WANTED = {
    "METHOD",
    "UID",
    "DTSTART",
    "DTEND",
    "SUMMARY",
    "LOCATION",
    "RRULE",
    "RECURRENCE-ID",
    "EXDATE",
    "ORGANIZER",
    "ATTENDEE",
    "X-MICROSOFT-DISALLOW-COUNTER",
    "X-MICROSOFT-ISRESPONSEREQUESTED",
    # An all-day event spelled as date-times: Exchange 2003-2010 and Outlook 2007 send DTSTART /
    # DTEND as times with this flag TRUE ([MS-OXCICAL] 2.1.3.1.1.20.28 / .41).
    "X-MICROSOFT-CDO-ALLDAYEVENT",
    "X-MICROSOFT-MSNCALENDAR-ALLDAYEVENT",
    "SEQUENCE",
    # What the attendee's copy shows of the invite ([MS-OXCICAL] 2.1.3.1.1.20): the notes, their
    # HTML rendition, when the organizer last changed the meeting (the second key of the iTIP
    # ordering, RFC 5546 section 2.1.4), the length when there is no DTEND, the privacy class and
    # the reminder (VALARM, which :func:`parse_vcalendar` hands down as ``VALARM-TRIGGER``).
    "DESCRIPTION",
    "X-ALT-DESC",
    "DTSTAMP",
    "DURATION",
    "CLASS",
    "VALARM-TRIGGER",
    # The busy status the organizer intends the attendee's copy to have once it is accepted
    # ([MS-OXCICAL] 2.1.3.1.1.20.34 / .44): from X-MICROSOFT-CDO-INTENDEDSTATUS, else the
    # organizer's own status (X-MICROSOFT-CDO-BUSYSTATUS, else TRANSP, 2.1.3.1.1.20.25 / .31).
    "X-MICROSOFT-CDO-INTENDEDSTATUS",
    # The online-meeting facts of the meeting ([MS-OXCICAL] 2.1.3.1.1.20.53 / .52 / .55 / .56):
    # the conferencing type, whether conferencing is enabled, the Meeting Workspace URL and the
    # NetShow URL -- EWS ConferenceType / IsOnlineMeeting / MeetingWorkspaceUrl / NetShowUrl.
    "X-MS-OLK-CONFTYPE",
    "X-MS-OLK-CONFCHECK",
    "X-MS-OLK-MWSURL",
    "X-MS-OLK-NETSHOWURL",
    "X-MICROSOFT-MSNCALENDAR-INTENDEDSTATUS",
    "X-MICROSOFT-CDO-BUSYSTATUS",
    "X-MICROSOFT-MSNCALENDAR-BUSYSTATUS",
    "TRANSP",
    # The last place a busy status can come from ([MS-OXCICAL] 2.1.3.1.1.20.23: STATUS is imported
    # when neither TRANSP nor a BUSYSTATUS gives one), and the importance of the meeting
    # (2.1.3.1.1.20.17 PRIORITY, .32 / .43 X-MICROSOFT-CDO-IMPORTANCE / -MSNCALENDAR-IMPORTANCE).
    "STATUS",
    "PRIORITY",
    "X-MICROSOFT-CDO-IMPORTANCE",
    "X-MICROSOFT-MSNCALENDAR-IMPORTANCE",
}


@dataclass(slots=True)
class Party:
    email: str
    name: str = ""
    partstat: str = "NEEDS-ACTION"  # participation status; set on REPLY attendees
    #: The attendee's kind as the item stores it (``Recipient.attendee_type``: 1 required,
    #: 2 optional, 3 resource; None = not known, which reads as required). It picks the ATTENDEE's
    #: ROLE / CUTYPE ([MS-OXCICAL] 2.1.3.1.1.20.2.2 / .4). Not part of a Party's identity: two
    #: parties are equal when the people are, whichever role a copy of the item gave them.
    attendee_type: int | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class Online:
    """The online-meeting facts an invitation carries ([MS-OXCICAL] 2.1.3.1.1.20.52-56): the
    conferencing type (``X-MS-OLK-CONFTYPE``, an integer: 0 video conference, 1 presentation, 2
    chat), whether conferencing is enabled (``X-MS-OLK-CONFCHECK``, the nearest property the
    protocols name for EWS ``IsOnlineMeeting``), the Meeting Workspace URL (``X-MS-OLK-MWSURL``)
    and the NetShow URL (``X-MS-OLK-NETSHOWURL``). What is None / empty is not written."""

    conference_type: int | None = None
    enabled: bool | None = None
    workspace_url: str = ""
    netshow_url: str = ""

    def lines(self) -> list[str]:
        out: list[str] = []
        if self.conference_type is not None:
            out.append(f"X-MS-OLK-CONFTYPE:{self.conference_type}")
        if self.enabled is not None:
            out.append(f"X-MS-OLK-CONFCHECK:{'TRUE' if self.enabled else 'FALSE'}")
        if self.workspace_url:
            out.append(f"X-MS-OLK-MWSURL:{_escape(self.workspace_url)}")
        if self.netshow_url:
            out.append(f"X-MS-OLK-NETSHOWURL:{_escape(self.netshow_url)}")
        return out


@dataclass(frozen=True, slots=True)
class MeetingReply:
    """What an inbound ``METHOD:REPLY`` says: who answered which meeting, and how.

    ``attendee`` is the ATTENDEE line the PARTSTAT rides on (RFC 5546 §3.2.3: a REPLY carries
    exactly one) as a bare address, ``uid`` the meeting it answers and ``recurrence_id`` the one
    occurrence it answers (compact UTC; ``""`` when it answers the whole meeting). ``sequence`` is
    the SEQUENCE of the request it answers (None when the REPLY names none) and ``dtstamp`` when
    the attendee answered (compact UTC; ``""`` when it says nothing): the two keys that order
    answers ([MS-OXOCAL] 3.1.5.2, RFC 5546 section 2.1.4). ``importance`` is the digit the REPLY
    states (``"0"`` low, ``"1"`` normal, ``"2"`` high: X-MICROSOFT-CDO-IMPORTANCE / PRIORITY,
    :func:`importance_of_event`), None when it states none.
    """

    partstat: str
    attendee: str
    uid: str
    recurrence_id: str = ""
    sequence: int | None = None
    dtstamp: str = ""
    importance: str | None = None


def _escape(text: str) -> str:
    """RFC 5545 TEXT escaping; a CRLF or lone CR is a line break like LF (never a raw CR)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return (
        normalized.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """RFC 5545 §3.1 line folding: at most 75 octets per physical line, never splitting a
    multi-byte UTF-8 character; a continuation line starts with one space (counted)."""
    if len(line.encode("utf-8")) <= 75:
        return line
    parts: list[str] = []
    current: list[str] = []
    size = 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            parts.append("".join(current))
            current, size = [], 1
        current.append(char)
        size += width
    parts.append("".join(current))
    return "\r\n ".join(parts)


def _unescape(text: str) -> str:
    """Reverse :func:`_escape` (RFC 5545 TEXT unescaping) for inbound values."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            nxt = text[index + 1]
            if nxt in ("n", "N"):
                out.append("\n")
                index += 2
                continue
            if nxt in ("\\", ";", ","):
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _param(value: str) -> str:
    """Encode an iCalendar PARAMETER value (RFC 6868 caret escaping + RFC 5545 quoting).

    Parameter values must not use TEXT backslash escaping: ``^``/newline/``"`` are
    caret-encoded, and a value containing ``:``/``;``/``,`` is DQUOTE-wrapped.
    """
    encoded = value.replace("^", "^^").replace("\n", "^n").replace('"', "^'")
    if any(char in encoded for char in ":;,"):
        return f'"{encoded}"'
    return encoded


@dataclass(frozen=True, slots=True)
class OccurrenceOverride:
    """One edited occurrence of a series, riding on the series REQUEST as its own VEVENT.

    RFC 5546 §3.2.2: a REQUEST that updates a recurring meeting restates the WHOLE object -- the
    master plus a ``RECURRENCE-ID`` VEVENT for every occurrence that differs from the pattern --
    so an attendee's client that replaces what it holds by what it is sent keeps the
    organizer's earlier occurrence edits. ``recurrence_id`` is the occurrence's ORIGINAL start
    and ``dtstart``/``dtend`` where it is now (moved or not), both in the master's own form
    (compact UTC, local wall time of its ``tzid``, or a ``YYYYMMDD`` date for an all-day
    series). The text fields carry the master's value wherever the edit did not override it:
    an override is a complete VEVENT, not a patch.
    """

    recurrence_id: str
    dtstart: str
    dtend: str
    summary: str
    location: str = ""
    description: str = ""
    busy_status: int = 2


#: Sensitivity (PidTagSensitivity, the stored ``Sensitivity`` digit) -> CLASS ([MS-OXCICAL]
#: 2.1.3.1.1.20.4). Personal (1) goes out as PRIVATE, as Outlook 2003 does ([MS-OXCICAL] footnote
#: 111): "X-PERSONAL" / "PERSONAL" are not CLASS values other calendars know, and an unknown one
#: reads as PRIVATE there anyway (RFC 5545 section 3.8.1.3) -- never as public.
_CLASS_BY_SENSITIVITY = {0: "PUBLIC", 1: "PRIVATE", 2: "PRIVATE", 3: "CONFIDENTIAL"}

#: Importance (PidTagImportance: 0 low, 1 normal, 2 high) -> PRIORITY ([MS-OXCICAL]
#: 2.1.3.1.1.20.17: 0x00000002 is 1, 0x00000001 is 5, 0x00000000 is 9).
_PRIORITY_BY_IMPORTANCE = {0: 9, 1: 5, 2: 1}


def _cn(party: Party) -> str:
    """The ``;CN=...`` parameter of a party, or nothing when it has no name.

    A name that is blank is no CN at all: ``CN=`` with nothing after it (what a name-less
    organizer or attendee used to print) is an empty display name that some clients show as
    such, where an absent one falls back to the address. A name holding ``:`` ``;`` or ``,`` is
    quoted by :func:`_param` (RFC 5545 section 3.2: such a value is a quoted-string).
    """
    name = party.name.strip()
    return f";CN={_param(name)}" if name else ""


def _attendee_role(attendee: Party) -> str:
    """The ``ROLE`` / ``CUTYPE`` parameters of an invited attendee, from how the item stores it.

    [MS-OXCICAL] 2.1.3.1.1.20.2.4 and .2: an optional attendee (type 2) is OPT-PARTICIPANT, a
    resource (type 3) a NON-PARTICIPANT of CUTYPE RESOURCE, and everybody else REQ-PARTICIPANT
    (the value Exchange writes where the specification says "omit").
    """
    if attendee.attendee_type == 3:
        return ";CUTYPE=RESOURCE;ROLE=NON-PARTICIPANT"
    if attendee.attendee_type == 2:
        return ";ROLE=OPT-PARTICIPANT"
    return ";ROLE=REQ-PARTICIPANT"


def _attendee_line(attendee: Party, *, method: str, response_requested: bool) -> str:
    """One ATTENDEE content line.

    A REQUEST or CANCEL names an invited person: who, in which role, and whether the organizer
    expects an answer (RSVP, [MS-OXCICAL] 2.1.3.1.1.20.2.5: the item's ResponseRequested). A REPLY
    or COUNTER names the one attendee that is answering (RFC 5546 sections 3.2.3 / 3.2.7): who
    and PARTSTAT -- the role and the RSVP expectation belong to the invitation, not the answer.
    """
    if method in ("REPLY", "COUNTER"):
        params = f"{_cn(attendee)};PARTSTAT={attendee.partstat}"
    else:
        rsvp = "TRUE" if response_requested else "FALSE"
        params = (
            f"{_cn(attendee)}{_attendee_role(attendee)};RSVP={rsvp};PARTSTAT={attendee.partstat}"
        )
    return f"ATTENDEE{params}:mailto:{attendee.email}"


def _vevent_lines(
    *,
    uid: str,
    dtstamp: str,
    dtstart: str,
    dtend: str,
    summary: str,
    organizer: Party,
    attendees: Sequence[Party],
    location: str,
    description: str,
    rrule: str | None,
    exdates: Sequence[str],
    busy_status: int,
    method: str,
    dt_param: str,
    zone_param: str,
    disallow_counter: bool,
    sequence: int,
    recurrence_id: str | None,
    comment: str = "",
    sensitivity: int = 0,
    importance: int = 1,
    response_requested: bool = True,
    online: Online | None = None,
    reminder_minutes: int | None = None,
) -> list[str]:
    """The lines of ONE VEVENT -- the master, a one-occurrence message or an override alike.

    The lines come back UNFOLDED; :func:`build_vcalendar` folds every line of the calendar (RFC
    5545 section 3.1) in one place, so no property can be left out of it.
    """
    # (An all-day event may be one day of a series that is not all-day: it is still named by the
    # hour of that series, in the zone of the series or in UTC.)
    timed = "" if (recurrence_id or "").endswith("Z") else zone_param
    name_param = timed if "T" in (recurrence_id or "") else dt_param
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dtstamp}",
        *([f"RECURRENCE-ID{name_param}:{recurrence_id}"] if recurrence_id else []),
        f"DTSTART{dt_param}:{dtstart}",
        f"DTEND{dt_param}:{dtend}",
        f"SUMMARY:{_escape(summary)}",
    ]
    if location:
        lines.append(f"LOCATION:{_escape(location)}")
    if comment:
        # The responder's own words to the organizer ([MS-OXCICAL] 2.1.3.1.1.20.5): Outlook exports
        # a response's body as both COMMENT and DESCRIPTION, and the Exchange versions that read
        # only one of the two each find it.
        lines.append(f"COMMENT:{_escape(comment)}")
        if not description:
            lines.append(f"DESCRIPTION:{_escape(comment)}")
    if description:
        lines.append(f"DESCRIPTION:{_escape(description)}")
    lines.append(f"ORGANIZER{_cn(organizer)}:mailto:{organizer.email}")
    lines.extend(
        _attendee_line(attendee, method=method, response_requested=response_requested)
        for attendee in attendees
    )
    if rrule:
        lines.append(f"RRULE:{rrule}")
    # One EXDATE per removed occurrence: each stays far inside the 75-octet fold, and a series
    # that lost many occurrences never builds one unreadably long line.
    lines.extend(f"EXDATE{dt_param}:{removed}" for removed in exdates)
    if disallow_counter:
        lines.append("X-MICROSOFT-DISALLOW-COUNTER:TRUE")
    if online is not None and method in ("REQUEST", "CANCEL"):
        lines.extend(online.lines())
    if method == "CANCEL":
        # RFC 5546 §3.2.5: a CANCEL VEVENT carries STATUS:CANCELLED so the
        # attendee's client removes the meeting rather than treating it as an edit.
        lines.append("STATUS:CANCELLED")
    # A cancelled meeting blocks no time: the Meeting Cancellation's PidLidBusyStatus is olFree
    # ([MS-OXOCAL] 3.1.4.9.1), and TRANSP follows the busy status ([MS-OXCICAL] 2.1.3.1.1.20.25).
    shown = 0 if method == "CANCEL" else busy_status
    lines.append(f"X-MICROSOFT-CDO-BUSYSTATUS:{_BUSY.get(shown, 'BUSY')}")
    if method == "REQUEST":
        # The status the organizer intends the attendee's copy to have once it is accepted: "if
        # the METHOD property is REQUEST, PidLidIntendedBusyStatus SHOULD be exported as
        # X-MICROSOFT-CDO-INTENDEDSTATUS using the same export mapping as X-MICROSOFT-CDO-
        # BUSYSTATUS" ([MS-OXCICAL] 2.1.3.1.1.20.34) -- the organizer's own status at the time
        # ([MS-OXOCAL] 2.2.6.4), so a meeting marked Free arrives Free. (A Meeting Cancellation's
        # is olFree and is not exported: it is not a REQUEST.)
        lines.append(f"X-MICROSOFT-CDO-INTENDEDSTATUS:{_BUSY.get(busy_status, 'BUSY')}")
    lines += [
        # The item's own privacy class and importance ([MS-OXCICAL] 2.1.3.1.1.20.4 / .17): a
        # Private appointment is never mailed to its guests as PUBLIC.
        f"CLASS:{_CLASS_BY_SENSITIVITY.get(sensitivity, 'PUBLIC')}",
        f"PRIORITY:{_PRIORITY_BY_IMPORTANCE.get(importance, 5)}",
        f"SEQUENCE:{sequence}",
        f"TRANSP:{'TRANSPARENT' if shown in _TRANSPARENT else 'OPAQUE'}",
    ]
    if reminder_minutes is not None and method == "REQUEST":
        # The organizer's reminder rides the invitation ([MS-OXCICAL] 2.1.3.1.1.20.62: "if
        # PidLidReminderSet is TRUE, then a VALARM component MUST be exported" with TRIGGER a
        # duration of PidLidReminderDelta minutes, ACTION DISPLAY, DESCRIPTION Reminder), which is
        # how the attendee's copy comes to carry it ([MS-ASEMAIL] email:Reminder).
        lines += [
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "DESCRIPTION:Reminder",
            f"TRIGGER;RELATED=START:-PT{reminder_minutes}M",
            "END:VALARM",
        ]
    lines.append("END:VEVENT")
    return lines


def _fold_lines(lines: Sequence[str]) -> list[str]:
    """Every content line folded to 75 octets (RFC 5545 section 3.1).

    A line a caller handed over already folded (a VTIMEZONE built elsewhere) is unfolded first, so
    folding it again can neither double the break nor split it somewhere new.
    """
    return [_fold(line.replace("\r\n ", "").replace("\n ", "")) for line in lines]


def build_vcalendar(
    *,
    uid: str,
    dtstamp: str,
    dtstart: str,
    dtend: str,
    summary: str,
    organizer: Party,
    attendees: list[Party],
    location: str = "",
    rrule: str | None = None,
    busy_status: int = 2,
    method: str = "REQUEST",
    tzid: str | None = None,
    vtimezone: list[str] | None = None,
    disallow_counter: bool = False,
    sequence: int = 0,
    description: str = "",
    recurrence_id: str | None = None,
    all_day: bool = False,
    exdates: Sequence[str] = (),
    overrides: Sequence[OccurrenceOverride] = (),
    comment: str = "",
    sensitivity: int = 0,
    importance: int = 1,
    response_requested: bool = True,
    online: Online | None = None,
    reminder_minutes: int | None = None,
) -> str:
    """Build a VCALENDAR/VEVENT string for a meeting request/cancel/counter.

    Without ``tzid``, ``dtstart``/``dtend`` are compact UTC (``...Z``). With
    ``tzid``, they are LOCAL wall times (no ``Z``) referencing the ``vtimezone``
    component lines, which are emitted before the VEVENT — the wall-clock-correct
    form for recurring meetings across DST ([MS-OXCICAL] 2.1.3.1.1.20.8).

    ``all_day`` makes every date-time ``VALUE=DATE`` (RFC 5545 §3.3.4): the caller passes
    ``YYYYMMDD`` for ``dtstart``/``dtend`` (DTEND is the day AFTER the last one, as the
    protocol has it) and ``recurrence_id``/``exdates``/override times alike, and no ``tzid``. Only
    the ``recurrence_id`` of an all-day event in a series that is not one is a time, in UTC or in
    ``tzid``.

    ``disallow_counter`` emits ``X-MICROSOFT-DISALLOW-COUNTER:TRUE`` — the Outlook
    iCalendar property carrying the organizer's "attendees may not propose a new
    time" flag (PidLidAppointmentNotAllowPropose), the inverse of the EWS
    t:AllowNewTimeProposal — so the attendee side can suppress ProposeNewTime.

    ``busy_status`` is the organizer's own status for the meeting: a REQUEST states it as
    ``X-MICROSOFT-CDO-BUSYSTATUS``, ``X-MICROSOFT-CDO-INTENDEDSTATUS`` (the status the attendee's
    copy is meant to have once accepted, [MS-OXCICAL] 2.1.3.1.1.20.34) and the matching ``TRANSP``;
    a CANCEL is Free whatever it was ([MS-OXOCAL] 3.1.4.9.1). No ``STATUS`` is exported on a REQUEST
    ([MS-OXCICAL] 2.1.3.1.1.20.23: "SHOULD NOT be exported").

    ``sequence`` is the iMIP ``SEQUENCE`` (RFC 5546 §2.1.4): an organizer bumps it
    on every reschedule/cancel so external attendees (Google/Outlook.com) apply
    the change instead of discarding it as a duplicate; a REPLY/COUNTER echoes the
    request's value. A ``method == "CANCEL"`` additionally emits ``STATUS:CANCELLED``
    in the VEVENT (RFC 5546 §3.2.5 — Google/Outlook.com key cancellation off it).

    ``description`` is the plain-text notes (``DESCRIPTION``, escaped and folded to 75 octets).
    ``recurrence_id`` turns the VEVENT into ONE occurrence of a recurring series
    ([MS-OXCICAL] 2.1.3.1.1.20.9): the occurrence's ORIGINAL start, in the same form as
    ``dtstart`` (compact UTC, or local wall time when ``tzid`` is set); ``dtstart``/``dtend``
    are then that occurrence's (possibly moved) times and the caller passes no ``rrule``. With
    ``method="CANCEL"`` it cancels just that occurrence (RFC 5546 §3.2.5).

    ``exdates`` and ``overrides`` make a SERIES message state its occurrence edits (RFC 5545
    §3.8.4.4, RFC 5546 §3.2.2): each ``exdates`` value is an occurrence taken out of the series
    (an ``EXDATE`` on the master) and each :class:`OccurrenceOverride` one occurrence edited
    (its own ``RECURRENCE-ID`` VEVENT after the master, carrying the master's UID, ORGANIZER,
    ATTENDEE lines and SEQUENCE). All are in the same form as ``dtstart``.

    ``comment`` is the text a REPLY / COUNTER carries from the responder to the organizer (the
    ``COMMENT`` property, with the same text as ``DESCRIPTION`` when the message has no notes of
    its own).

    ``sensitivity`` (the item's PidTagSensitivity digit: 0 normal, 1 personal, 2 private, 3
    confidential) is the ``CLASS`` and ``importance`` (0 low, 1 normal, 2 high) the ``PRIORITY``
    of every VEVENT ([MS-OXCICAL] 2.1.3.1.1.20.4 / .17). ``response_requested`` is the
    ``RSVP`` of each invited ATTENDEE; whose role it is (``ROLE`` / ``CUTYPE``) is the party's
    own :attr:`Party.attendee_type`. A name-less party has no ``CN``, and a name that needs
    quoting is quoted. ``online`` is the meeting's online-meeting facts (:class:`Online`); a
    REQUEST and a CANCEL carry them, a REPLY / COUNTER does not. Every line of the result is
    folded to 75 octets.

    ``reminder_minutes`` is the organizer's reminder (minutes before the start; None = none set):
    a REQUEST carries it as a ``VALARM`` in every VEVENT ([MS-OXCICAL] 2.1.3.1.1.20.62); a
    CANCEL / REPLY / COUNTER never does.
    """
    zone_param = f";TZID={_param(tzid)}" if tzid else ""
    dt_param = ";VALUE=DATE" if all_day else zone_param

    def vevent(
        *,
        dtstart: str,
        dtend: str,
        summary: str,
        location: str,
        description: str,
        busy_status: int,
        recurrence_id: str | None,
        rrule: str | None = None,
        exdates: Sequence[str] = (),
    ) -> list[str]:
        return _vevent_lines(
            uid=uid,
            dtstamp=dtstamp,
            dtstart=dtstart,
            dtend=dtend,
            summary=summary,
            organizer=organizer,
            attendees=attendees,
            location=location,
            description=description,
            rrule=rrule,
            exdates=exdates,
            busy_status=busy_status,
            method=method,
            dt_param=dt_param,
            zone_param=zone_param,
            disallow_counter=disallow_counter,
            sequence=sequence,
            recurrence_id=recurrence_id,
            comment=comment,
            sensitivity=sensitivity,
            importance=importance,
            response_requested=response_requested,
            online=online,
            reminder_minutes=reminder_minutes,
        )

    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//pyexchangeserver//EN",
        "VERSION:2.0",
        f"METHOD:{method}",
        *(vtimezone or []),
        *vevent(
            dtstart=dtstart,
            dtend=dtend,
            summary=summary,
            location=location,
            description=description,
            busy_status=busy_status,
            recurrence_id=recurrence_id,
            rrule=rrule,
            exdates=exdates,
        ),
    ]
    for override in overrides:
        lines += vevent(
            dtstart=override.dtstart,
            dtend=override.dtend,
            summary=override.summary,
            location=override.location,
            description=override.description,
            busy_status=override.busy_status,
            recurrence_id=override.recurrence_id,
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_lines(lines)) + "\r\n"


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _moment(value: str) -> datetime | None:
    """A compact ``yyyyMMdd[Thhmmss[Z]]`` value as a naive datetime of its own fields, or None."""
    text = value.strip().rstrip("Zz")
    try:
        if len(text) == 8:
            return datetime.strptime(text, "%Y%m%d")
        return datetime.strptime(text[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None


def _day_text(moment: datetime) -> str:
    return f"{_WEEKDAYS[moment.weekday()]}, {moment.day} {_MONTHS[moment.month - 1]} {moment.year}"


def when_text(dtstart: str, dtend: str, *, tzid: str | None = None, all_day: bool = False) -> str:
    """A person-readable "when" for the plain part of a meeting message.

    ``dtstart`` / ``dtend`` are as :func:`build_vcalendar` takes them (compact UTC, a local wall
    time of ``tzid``, or ``YYYYMMDD`` dates for an all-day event, whose end is the day AFTER the
    last). What it writes is what the iCalendar part says, spelled out ("Tuesday, 20 October 2026,
    16:00 - 17:00 (UTC)"), because the plain part is the only one a mail client that does not read
    calendars shows. A value it cannot read is printed as it is.
    """
    start, end = _moment(dtstart), _moment(dtend)
    if start is None or end is None:
        return f"{dtstart} - {dtend}"
    if all_day:
        last = end - timedelta(days=1)
        if last <= start:
            return f"{_day_text(start)} (all day)"
        return f"{_day_text(start)} to {_day_text(last)} (all day)"
    zone = tzid if tzid else "UTC"
    if start.date() == end.date():
        return f"{_day_text(start)}, {start:%H:%M} - {end:%H:%M} ({zone})"
    return f"{_day_text(start)}, {start:%H:%M} to {_day_text(end)}, {end:%H:%M} ({zone})"


#: What a response says its sender did, by PARTSTAT.
_PARTSTAT_VERB = {
    "ACCEPTED": "has accepted",
    "DECLINED": "has declined",
    "TENTATIVE": "has tentatively accepted",
}


def meeting_body_text(
    *,
    method: str,
    summary: str,
    organizer: Party,
    responder: Party | None = None,
    dtstart: str,
    dtend: str,
    tzid: str | None = None,
    all_day: bool = False,
    location: str = "",
    description: str = "",
    comment: str = "",
    sequence: int = 0,
    recurring: bool = False,
    occurrence: bool = False,
) -> str:
    """The plain-text part of a meeting message, worded for its METHOD.

    A REQUEST says who invited you (or, from SEQUENCE 1 on, who updated the meeting), a CANCEL
    that the meeting is canceled, a REPLY who accepted / declined / tentatively accepted it, a
    COUNTER who proposes a new time. Under it the meeting itself: its subject, when, where, and
    the organizer's notes (REQUEST / CANCEL) or the responder's own words (``comment``, REPLY /
    COUNTER). ``occurrence`` marks a message about ONE occurrence of a series. ``responder`` is
    the answering party of a REPLY / COUNTER (``organizer`` otherwise names the sender).
    """
    sender = responder if responder is not None else organizer
    who = sender.name.strip() or sender.email
    scope = "one occurrence of this meeting" if occurrence else "this meeting"
    if method == "CANCEL":
        headline = f"{who} has canceled {scope}."
    elif method == "REPLY":
        verb = _PARTSTAT_VERB.get(sender.partstat.upper(), "has replied to")
        headline = f"{who} {verb} {scope}."
    elif method == "COUNTER":
        headline = f"{who} has proposed a new time for {scope}."
    elif occurrence:
        headline = f"{who} has changed one occurrence of a recurring meeting."
    elif sequence > 0:
        headline = f"{who} has updated a meeting."
    else:
        headline = f"{who} has invited you to a meeting."
    lines = [headline, "", f"Subject: {summary}"]
    lines.append(f"When: {when_text(dtstart, dtend, tzid=tzid, all_day=all_day)}")
    if location.strip():
        lines.append(f"Where: {location.strip()}")
    if recurring and not occurrence:
        lines.append("This is a recurring meeting.")
    if method in ("REQUEST", "CANCEL") and description.strip():
        lines += ["", description.strip()]
    if method in ("REPLY", "COUNTER") and comment.strip():
        lines += ["", comment.strip()]
    return "\n".join(lines) + "\n"


#: The Content-Class of a calendar message: what Outlook and Exchange write on an iMIP message
#: (CDO's ``calendarmessage``), which Outlook reads to treat the mail as a meeting message
#: ([MS-OXCMAIL] 2.2.3.2.15 copies the header to PidNameContentClass).
CALENDAR_CONTENT_CLASS = "urn:content-classes:calendarmessage"


def _fallback_body(method: str, subject: str) -> str:
    """The plain part when a caller names none: one line, worded for the METHOD."""
    if method == "CANCEL":
        return f"This meeting has been canceled: {subject}\n"
    if method == "REPLY":
        return f"Response to a meeting request: {subject}\n"
    if method == "COUNTER":
        return f"New time proposed for a meeting: {subject}\n"
    return f"Meeting request: {subject}\n"


def _address_list(parties: Sequence[Party]) -> str:
    """An RFC 5322 address-list header value naming each party: ``Name <address>``.

    The name is what the ATTENDEE line's CN carries ([MS-OXCICAL] 2.1.3.1.1.20.2), so the To line of
    a meeting message reads as the guest list does. ``formataddr`` quotes a name holding specials
    ("Doe, John") so the header stays one mailbox per party, and RFC 2047-encodes a non-ASCII one
    (RFC 5322 section 3.2.3, RFC 2047 section 5); a line break in a client-supplied name becomes a
    space (an EmailMessage header cannot hold one, and a name must not start a header of its own). A
    party with no name, or a name that is only its address, is the bare address; an address that
    cannot be spelled in a header (non-ASCII) is written as it is, with its name
    (:func:`~pyexchangeserver.content.mime.format_address`).
    """
    entries: list[str] = []
    for party in parties:
        name = header_safe(party.name)
        if name.casefold() == party.email.strip().casefold():
            name = ""
        entries.append(format_address(name, party.email))
    return ", ".join(entries)


def build_meeting_email(
    *,
    organizer: Party,
    attendees: list[Party],
    subject: str,
    vcalendar: str,
    method: str = "REQUEST",
    body: str | None = None,
) -> bytes:
    """Wrap a VCALENDAR in a MIME email (plain + text/calendar alternative).

    ``body`` is the plain-text part (:func:`meeting_body_text` writes one worded for the method);
    without it, a one-line note for the method ("Meeting request: <subject>" for a REQUEST). The
    message carries ``Content-Class: urn:content-classes:calendarmessage``, which is how Outlook
    and Exchange mark an iMIP message.

    Date and Message-ID are stamped here, at BUILD time: :mod:`pyexchangeserver.meetings`
    queues this output for the relay, delivers it to local attendees and files it in
    Sent without it ever passing through ``smtp.submission._prepare_for_transmission``
    (which backfills both for client submissions), and every one of those copies must
    carry the SAME Message-ID. ``organizer`` is the From party, so its domain is the
    sender's domain.
    """
    domain = organizer.email.split("@", 1)[1] if "@" in organizer.email else "localhost"
    message = EmailMessage(policy=DEFAULT_POLICY)
    # formataddr quotes a display name that holds specials ("Doe, John", an address-as-name), so the
    # header stays ONE mailbox; a bare f-string made "Doe, John <a@b>" two addresses.
    message["From"] = format_address(header_safe(organizer.name), organizer.email)
    message["To"] = _address_list(attendees)
    fit_addresses(message)
    # The subject is built from the event's SUMMARY ("Accepted: <summary>"), which an external
    # organizer chose: a vertical tab or U+2028 in it must not fail the answer to the invite.
    message["Subject"] = header_safe(subject)
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(_fallback_body(method, subject) if body is None else body)
    # method is a Content-Type parameter on the text/calendar part.
    message.add_alternative(vcalendar, subtype="calendar", params={"method": method})
    # After the alternative: making the message multipart moves every ``Content-*`` header onto
    # its first part, and the Content-Class belongs to the message.
    message["Content-Class"] = CALENDAR_CONTENT_CLASS
    return message.as_bytes()


#: A quoted string (its closing quote may be missing: it then runs to the end) or the separator.
_QUOTED_OR_COLON = re.compile(r'"[^"]*"?|:')
_QUOTED_OR_SEMICOLON = re.compile(r'"[^"]*"?|;')


def _split_unquoted(text: str, tokens: re.Pattern[str], most: int = -1) -> list[str]:
    """``text`` split at every separator that is not inside a quoted string (at the first ``most``
    of them), in one pass. ``tokens`` is one of the two patterns above."""
    parts: list[str] = []
    start = 0
    for token in tokens.finditer(text):
        if len(parts) == most:
            break
        if not token.group().startswith('"'):
            parts.append(text[start : token.start()])
            start = token.end()
    parts.append(text[start:])
    return parts


def _content_line(line: str) -> tuple[str, dict[str, str], str]:
    """Split an iCalendar content line into (NAME, params, value), quote-aware.

    A parameter value may itself contain a colon (e.g. ``CN="Carol: Boss"``), so a
    naive ``split(":")`` mis-parses the property value; this respects quoting.

    A line with no name (``:oops``, nothing before the colon) answers the empty NAME, and its
    params and value as for any line. No reader matches an empty name (they look for BEGIN, END,
    ATTENDEE and the like), so such a line is skipped the way a reader skips a line it does not
    understand; it must never fail the delivery of the message that carries it.
    """
    name_part, *rest = _split_unquoted(line, _QUOTED_OR_COLON, most=1)
    value = rest[0] if rest else ""
    segments = _split_unquoted(name_part, _QUOTED_OR_SEMICOLON)
    params: dict[str, str] = {}
    for segment in segments[1:]:
        if "=" in segment:
            key, val = segment.split("=", 1)
            params[key.strip().upper()] = val.strip().strip('"')
    return segments[0].strip().upper(), params, value.strip()


def _strip_mailto(value: str) -> str:
    return value[7:] if value[:7].lower() == "mailto:" else value


#: The properties of one STANDARD / DAYLIGHT sub-component of a VTIMEZONE
#: (name -> (params, value)).
_TzProps = dict[str, tuple[dict[str, str], str]]


@dataclass
class _Observance:
    """One STANDARD / DAYLIGHT sub-component of a VTIMEZONE. What it says of its time is worked out
    once, however many events ask."""

    kind: str
    props: _TzProps = field(default_factory=dict)

    @cached_property
    def era(self) -> _Era:
        return _era_of(self.props)

    @cached_property
    def years(self) -> tuple[int, int | None] | None:
        return _years_of(self.props)


@dataclass(frozen=True, slots=True)
class _ResolvedTzid:
    """What a ``TZID`` parameter denotes: an IANA zone or the invite's own rule set."""

    zone: ZoneInfo | None  # IANA zone
    rules: TimeZoneRules | None  # the invite's own VTIMEZONE rules


class _Zones:
    """The VTIMEZONEs of one VCALENDAR, by TZID.

    Every date of every event asks what its TZID denotes, and a VTIMEZONE may list a zone's whole
    history: the answer depends on the event's own date alone (:func:`_resolve_tzid`), and is
    worked out once for each.
    """

    def __init__(self) -> None:
        self._observances: dict[str, list[_Observance]] = {}
        self._denoted: dict[tuple[str, datetime], _ResolvedTzid | None] = {}

    def add(self, tzid: str, observances: list[_Observance]) -> None:
        # Kept as sub-components, not built into rules yet: which era of a multi-era
        # VTIMEZONE applies depends on the date of the event that names it.
        if _rules_from_vtimezone(observances) is not None:
            self._observances[tzid] = observances

    def resolve(self, tzid: str, era: datetime) -> _ResolvedTzid | None:
        asked = (tzid, era)
        if asked not in self._denoted:
            self._denoted[asked] = _resolve_tzid(tzid, self._observances.get(tzid), era)
        return self._denoted[asked]


def _resolve_tzid(
    tzid: str, observances: list[_Observance] | None, era: datetime
) -> _ResolvedTzid | None:
    """Resolve a TZID: an IANA key first, then the invite's own VTIMEZONE (``observances``).

    ``era`` is the event's own local date (see :func:`_rules_from_vtimezone`); it only matters
    to a multi-era VTIMEZONE, which is read for the era in effect then.

    Then a WINDOWS zone Id (``Pacific Standard Time``) sent without its VTIMEZONE, which
    [MS-OXCICAL] 2.1.3.1.1.19 forbids but .NET iCalendar libraries and some Windows-centric
    apps send all the same: it is read as that zone,
    through the server's own Windows -> IANA table, instead of labelling the local time UTC and
    landing the meeting hours off.

    Anything else -- a name nothing here knows -- returns None and the caller labels the local
    time as UTC (the best effort left); such an event carries no zone blob either, so instants
    and blob can never disagree.
    """
    try:
        return _ResolvedTzid(ZoneInfo(tzid), None)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        pass  # not an IANA name — try the invite's own VTIMEZONE
    rules = _rules_from_vtimezone(observances, era) if observances is not None else None
    if rules is not None:
        return _ResolvedTzid(None, rules)
    windows = _windows_zone(tzid)
    return _ResolvedTzid(windows, None) if windows is not None else None


def _windows_zone(name: str) -> ZoneInfo | None:
    """The IANA zone a Windows zone Id (or its display string) names, or None."""
    key = iana_for_windows_name(name)
    if key is None:
        return None
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _compact(moment: datetime) -> str:
    """``yyyyMMddTHHmmssZ`` of a naive/aware datetime's own fields (four-digit year)."""
    return timefmt.strftime(moment, "%Y%m%dT%H%M%SZ")


def _local_to_utc(naive: datetime, raw: str, resolved: _ResolvedTzid) -> str:
    """Compact UTC of the local time ``naive`` (``raw`` is its compact text) in a resolved zone.

    Raises ValueError for a time the zone cannot place on the calendar: at the very edge (year 1
    or 9999) its offset pushes the instant off it (an OverflowError inside ``datetime``).
    """
    if resolved.zone is not None:
        try:
            return _compact(naive.replace(tzinfo=resolved.zone).astimezone(UTC))
        except OverflowError as exc:
            raise ValueError(f"{raw[:15]!r} has no UTC instant in its zone: out of range") from exc
    if resolved.rules is not None:
        return utc_from_local(raw[:15], resolved.rules)  # ValueError at the edge
    raise ValueError("no zone")  # pragma: no cover - _resolve_tzid returns one or the other


_ALL_DAY_FLAGS = frozenset({"X-MICROSOFT-CDO-ALLDAYEVENT", "X-MICROSOFT-MSNCALENDAR-ALLDAYEVENT"})
_FLOATING_MIDNIGHT = re.compile(r"\d{8}T000000")


def _spelled_all_day(lines: list[tuple[str, dict[str, str], str]]) -> bool:
    """Whether a VEVENT whose DTSTART is NOT a DATE is an all-day event all the same.

    [MS-OXCICAL] 2.1.3.1.1.20.10: "If DTSTART and DTEND are both specified in floating time, and if
    both occur at midnight of their respective days, then the appointment SHOULD be imported as an
    all-day appointment ... this logic SHOULD also be triggered by X-MICROSOFT-CDO-ALLDAYEVENT and
    X-MICROSOFT-MSNCALENDAR-ALLDAYEVENT" -- the way Exchange 2003 to 2010 and Outlook 2007 send one.
    """
    flags = [value.strip().upper() for name, _p, value in lines if name in _ALL_DAY_FLAGS]
    if flags:  # the sender says so, either way
        return "TRUE" in flags
    ends = {name: (params, value) for name, params, value in lines if name in ("DTSTART", "DTEND")}
    return len(ends) == 2 and all(
        not params.get("TZID")
        and params.get("VALUE", "").upper() != "DATE"
        and _FLOATING_MIDNIGHT.fullmatch(value.strip()) is not None
        for params, value in ends.values()
    )


_COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")


def _at_midnight(name: str, named: str, begins: str | None) -> bool:
    """Whether the RECURRENCE-ID ``name`` of an all-day event is that of a day in a series of
    all-day events. ``named`` is the instant it stands for, ``begins`` that of the event's DTSTART,
    None for one that is a date.

    The all-day flag is the event's, the name is the series': when one day of a 9 o'clock series is
    made an all-day event it is still named "9 o'clock" ([MS-OXCICAL] 2.1.3.1.1.20.20: the
    RECURRENCE-ID is a date when "the recurring parent is all-day"). In a series of all-day events
    spelled in date-times it says midnight, or in UTC the hour the DTSTART says, which is another
    by one where the clocks have changed between the two.
    """
    if _COMPACT_UTC.fullmatch(named) is None:
        return False
    if not name.strip().upper().endswith("Z"):  # (by the clock of its own zone)
        return name.strip()[9:] == "000000"
    if begins is None or _COMPACT_UTC.fullmatch(begins) is None:
        return False
    named_at, begins_at = (int(at[9:11]) * 60 + int(at[11:13]) for at in (named, begins))
    return (named_at - begins_at) % 1440 in (0, 60, 1380)


def _day_of(raw: str, params: dict[str, str]) -> str | None:
    """The stored date (``YYYYMMDDT000000Z``) a time of an all-day event written as date-times
    stands for: the local date of a floating or ``TZID`` time, the nearest midnight of a UTC one.
    None for something that is not a time."""
    if raw.endswith(("Z", "z")):
        day = allday.day_of_instant(raw[:15].upper() + "Z", None)
        return allday.floating_of(day) if day is not None else None
    if params.get("VALUE", "").upper() == "DATE" or ("T" not in raw and len(raw) == 8):
        return f"{raw[:8]}T000000Z" if raw[:8].isdigit() else None
    try:
        datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return f"{raw[:8]}T000000Z"


def _normalize_dt(
    value: str,
    params: dict[str, str],
    zones: _Zones,
    era: datetime | None = None,
    *,
    as_date: bool = False,
) -> tuple[str, bool]:
    """Normalize an iCalendar DTSTART/DTEND to compact UTC (``yyyyMMddTHHmmssZ``).

    Returns ``(compact_utc, is_all_day)``. Handles a UTC ``Z`` time, a ``TZID``
    local time (converted via the IANA zone, or via the invite's own VTIMEZONE
    rules when the TZID is not an IANA name — Outlook Windows names and our own
    synthetic TZIDs), a floating local time (labelled UTC), and a
    ``VALUE=DATE`` all-day date. The client reads compact datetimes as UTC, so leaving
    a bare local/DATE value through would surface the meeting at the wrong time;
    unparseable input is returned verbatim rather than raising, and a time that has no instant
    in its zone because it is at the edge of the calendar (year 1 / 9999) is labelled UTC.

    ``era`` is the local date of the VEVENT's DTSTART: a multi-era VTIMEZONE is read for the era
    in effect then, for every value of that VEVENT (DTSTART, DTEND, RECURRENCE-ID, EXDATE) so
    they agree with the zone blob; None reads it for this value's own date. ``as_date`` says the
    VEVENT is an all-day event spelled in date-times (:func:`_spelled_all_day`): every value is the
    DATE it stands for, as a ``VALUE=DATE`` one is.
    """
    raw = value.strip()
    is_date = params.get("VALUE", "").upper() == "DATE" or ("T" not in raw and len(raw) == 8)
    if is_date:
        return f"{raw[:8]}T000000Z", True
    if as_date and (day := _day_of(raw, params)) is not None:
        return day, True  # an all-day event written as date-times (see _spelled_all_day)
    if raw.endswith("Z"):
        return raw, False
    try:
        naive = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return raw, False
    tzid = params.get("TZID")
    if tzid:
        resolved = zones.resolve(tzid, naive if era is None else era)
        if resolved is not None:
            try:
                return _local_to_utc(naive, raw, resolved), False
            except ValueError:
                # The very edge of the calendar (year 1 / 9999): the zone's offset puts the
                # instant off it. Malformed input must never fail delivery, so it is treated like
                # a zone we cannot place -- the local time labelled UTC, and no zone blob
                # (:func:`_event_zone` refuses it too). Logged without the invite's content.
                logger.info("iMIP: a date at the edge of the calendar has no instant in its zone")
        # A name nothing here knows and no VTIMEZONE defines, or a time with no instant in its
        # zone: best effort, label as UTC. (A bare Windows Id IS known: _resolve_tzid.)
    return _compact(naive), False


def _event_zone(
    value: str,
    params: dict[str, str],
    zones: _Zones,
    era: datetime | None = None,
) -> CalendarZone | None:
    """The zone a ``DTSTART;TZID=...`` local time is expressed in, or None.

    None for everything that keeps the pre-existing UTC blob: a UTC ``Z`` time, a floating
    time, an all-day DATE, an unresolvable TZID, and a zone that is plain UTC. The zone
    is evaluated for the event's own year (the blob carries one annual DST rule).
    """
    raw = value.strip()
    tzid = params.get("TZID")
    if not tzid or raw.endswith("Z") or params.get("VALUE", "").upper() == "DATE":
        return None
    try:
        local = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    year = local.year
    resolved = zones.resolve(tzid, local if era is None else era)
    if resolved is None:
        return None
    try:
        _local_to_utc(local, raw, resolved)
    except ValueError:
        return None  # no instant in the zone (the edge of the calendar): read as UTC, no blob
    zone: CalendarZone | None
    if resolved.rules is not None:
        # The invite's own VTIMEZONE rules are authoritative; carry the TZID as the zone
        # Id (its canonical Windows spelling when it is one we recognise) so EWS can echo it.
        named = zone_for_name(tzid, year)
        zone = zone_for_rules(resolved.rules, named.name if named is not None else tzid)
    else:
        # An IANA key, else the Windows Id (or display string) the TZID is -- kept under the
        # Id the invite used, as a Windows client's own zone is.
        zone = zone_for_name(tzid, year)
    if zone is None or zone.rules.is_utc:
        return None
    return zone


def _normalize_until(rrule: str, zone: CalendarZone | None) -> str:
    """Express a floating/DATE ``UNTIL`` as a UTC instant when the event has a zone.

    RFC 5545 requires UNTIL to be UTC when DTSTART carries a TZID, so the normal case is
    already an instant and passes through. A local ``yyyyMMddTHHmmss`` or bare ``yyyyMMdd``
    UNTIL from a lenient sender names the end of that LOCAL moment/day in the event's zone;
    stored verbatim it would be read as UTC and drop (or admit) the last occurrence. With
    no zone (UTC, floating, all-day) the value is left exactly as before.
    """
    if zone is None:
        return rrule
    parts = rrule.split(";")
    for index, part in enumerate(parts):
        name, sep, val = part.partition("=")
        if not sep or name.strip().upper() != "UNTIL":
            continue
        text = val.strip()
        if text.endswith(("Z", "z")):
            return rrule
        if len(text) == 8 and text.isdigit():
            text += "T235959"
        try:
            datetime.strptime(text[:15], "%Y%m%dT%H%M%S")
        except ValueError:
            return rrule
        try:
            parts[index] = f"{name}={local_to_utc_compact(text[:15], zone)}"
        except ValueError:  # an UNTIL at the edge of the calendar (UNTIL=99991231 as "forever")
            return rrule
        return ";".join(parts)
    return rrule


_DATE_UNTIL = re.compile(r"(UNTIL=\d{8})(?![\dT])")


def _all_day_until(rrule: str) -> str:
    """A DATE ``UNTIL`` of an all-day series, as the instant the server keeps an end date as.

    RFC 5545 §3.3.10: an ``UNTIL`` has the value type of ``DTSTART``, so an all-day series ends on
    a date (``UNTIL=20260727``). The stored ``Until`` ([MS-ASCAL] 2.2.2.37) is an instant, and a
    bare date there is MIDNIGHT UTC of that day, whose end date is inclusive
    (``content.recurrence._until_limit``); a date left as it is cannot be read as an instant.
    """
    return _DATE_UNTIL.sub(r"\1T000000Z", rrule)


_NTH_BYDAY = {"SU": 0, "MO": 1, "TU": 2, "WE": 3, "TH": 4, "FR": 5, "SA": 6}


def _transition_from_component(
    props: dict[str, tuple[dict[str, str], str]],
) -> TransitionRule | None:
    """Map a STANDARD/DAYLIGHT sub-component's RRULE + DTSTART to a rule."""
    rrule = props.get("RRULE")
    dtstart = props.get("DTSTART")
    if rrule is None or dtstart is None:
        return None
    parts = dict(part.split("=", 1) for part in rrule[1].upper().split(";") if "=" in part)
    byday = parts.get("BYDAY", "")
    bymonth = parts.get("BYMONTH", "")
    day_name = byday[-2:]
    if day_name not in _NTH_BYDAY or not bymonth.isdigit():
        return None
    try:
        nth = int(byday[:-2]) if byday[:-2] else 1
        when = datetime.strptime(dtstart[1].strip()[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return TransitionRule(
        month=int(bymonth),
        day_of_week=_NTH_BYDAY[day_name],
        week=5 if nth == -1 else nth,
        hour=when.hour,
        minute=when.minute,
    )


def _offset_minutes(value: str) -> int | None:
    """Parse an iCalendar UTC offset (±HHMM[SS]) into minutes."""
    text = value.strip()
    if len(text) < 5 or text[0] not in "+-":
        return None
    try:
        minutes = int(text[1:3]) * 60 + int(text[3:5])
    except ValueError:
        return None
    return -minutes if text[0] == "-" else minutes


def _local_datetime(text: str) -> datetime | None:
    """A local iCalendar DATE-TIME (``yyyyMMddTHHmmss``) or DATE as a naive datetime, or None."""
    raw = text.strip()
    try:
        if "T" in raw.upper():
            return datetime.strptime(raw[:15].upper(), "%Y%m%dT%H%M%S")
        return datetime.strptime(raw[:8], "%Y%m%d")
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _Era:
    """One STANDARD / DAYLIGHT sub-component as a span of the zone's history."""

    props: _TzProps
    start: datetime  # its DTSTART: the first onset of this era's rule (local time)
    until: datetime | None  # the last onset its RRULE allows (local time); None = still running
    recurring: bool  # it has an RRULE (an RDATE / one-off sub-component does not)

    def covers(self, when: datetime) -> bool:
        return self.start <= when and (self.until is None or self.until >= when)


def _until_local(props: _TzProps) -> datetime | None:
    """The last onset a sub-component's RRULE ``UNTIL`` allows, in local time (None: no UNTIL)."""
    rrule = props.get("RRULE")
    if rrule is None:
        return None
    parts = dict(part.split("=", 1) for part in rrule[1].upper().split(";") if "=" in part)
    raw = parts.get("UNTIL", "").strip()
    until = _local_datetime(raw) if raw else None
    if until is None:
        return None
    if len(raw) == 8:
        return until + timedelta(days=1, seconds=-1)  # a bare date names the whole day
    if raw.endswith("Z"):
        # RFC 5545 gives a VTIMEZONE UNTIL in UTC; the onset it names is in the local time of
        # the offset BEFORE the change (TZOFFSETFROM).
        before = props.get("TZOFFSETFROM")
        offset = _offset_minutes(before[1]) if before else None
        if offset is not None:
            try:
                return until + timedelta(minutes=offset)
            except OverflowError:  # an UNTIL at the edge of the calendar
                return until
    return until


def _era_of(props: _TzProps) -> _Era:
    dtstart = props.get("DTSTART")
    start = _local_datetime(dtstart[1]) if dtstart else None
    return _Era(props, start or datetime.min, _until_local(props), "RRULE" in props)


def _era_in_effect(
    observances: list[_Observance], kind: str, when: datetime | None
) -> _TzProps | None:
    """The sub-component of ``kind`` (STANDARD / DAYLIGHT) that holds for the local time ``when``.

    A VTIMEZONE may list a zone's history as several sub-components of one kind, one per era
    (Apple Calendar, Lotus Notes, Zimbra, libical: America/New_York as 1987-2006 rules, then the
    2007+ ones). The one in effect has ``DTSTART <= when`` and no ``UNTIL`` before ``when``; the
    latest such ``DTSTART`` wins, so the order they are listed in does not matter. Failing that, the
    latest era with no ``UNTIL``, and failing that the first one listed (the long-standing
    behaviour, which is also all a ``when`` of None asks for). A sub-component with no RRULE (an
    RDATE / one-off era) is passed over while a recurring era holds.
    """
    eras = [observance.era for observance in observances if observance.kind == kind]
    if not eras:
        return None
    if when is not None:
        for fits in (
            lambda e: e.recurring and e.covers(when),
            lambda e: e.covers(when),
            lambda e: e.recurring and e.until is None,
            lambda e: e.until is None,
        ):
            found = [era for era in eras if fits(era)]
            if found:
                return max(found, key=lambda era: era.start).props
    return eras[0].props


def _years_of(props: _TzProps) -> tuple[int, int | None] | None:
    """The ``(first, last)`` years of a per-year observance (``last`` None: it runs on), or None
    for one that does not say (every observance a foreign client writes)."""
    raw = props.get(YEARS_PROPERTY)
    if raw is None:
        return None
    first, sep, last = raw[1].strip().partition("-")
    if not sep or not first.isdigit() or (last and not last.isdigit()):
        return None
    return int(first), int(last) if last else None


def _yearly_transition(props: _TzProps, year: int) -> TransitionRule | None:
    """The rule of a per-year observance in ``year``: its RRULE's weekday rule, the year's own
    edge (an RRULE on a calendar date, :func:`year_start_rule` / :func:`year_end_rule`), or --
    a single onset -- the weekday occurrence its DTSTART falls on."""
    dtstart = props.get("DTSTART")
    if dtstart is None:
        return None
    rrule = props.get("RRULE")
    parts = (
        dict(part.split("=", 1) for part in rrule[1].upper().split(";") if "=" in part)
        if rrule is not None
        else {}
    )
    if "BYMONTHDAY" in parts:
        return year_end_rule(year) if parts.get("BYMONTH") == "12" else year_start_rule(year)
    if rrule is not None:
        return _transition_from_component(props)
    when = _local_datetime(dtstart[1])
    if when is None:
        return None
    last_week = when.day + 7 > calendar.monthrange(when.year, when.month)[1]
    return TransitionRule(
        month=when.month,
        day_of_week=(when.weekday() + 1) % 7,
        week=5 if last_week else (when.day - 1) // 7 + 1,
        hour=when.hour,
        minute=when.minute,
    )


def _rules_of_year(observances: list[_Observance], year: int) -> TimeZoneRules | None:
    """The annual rules of ``year`` out of a VTIMEZONE of per-year observances
    (:func:`~pyexchangeserver.content.wintz.build_vtimezone` with runs), or None when no
    observance of it holds for ``year``.

    The observances that hold for the year are its onsets. Both kinds: the pair of rules. Only a
    DAYLIGHT onset: DST starts in the year and runs on (the year-end edge); only a STANDARD one
    that really changes the offset: DST was running and ends in it (the year-start edge); a
    STANDARD that changes nothing: no DST.
    """
    holding: dict[str, _TzProps] = {}
    for observance in observances:
        span = observance.years
        if span is not None and span[0] <= year and (span[1] is None or year <= span[1]):
            holding[observance.kind] = observance.props
    standard, daylight = holding.get("STANDARD"), holding.get("DAYLIGHT")
    if standard is None and daylight is None:
        return None

    def offset(props: _TzProps | None, name: str) -> int | None:
        raw = props.get(name) if props is not None else None
        return _offset_minutes(raw[1]) if raw else None

    if daylight is None:
        assert standard is not None
        std_offset, from_offset = offset(standard, "TZOFFSETTO"), offset(standard, "TZOFFSETFROM")
        if std_offset is None:
            return None
        if from_offset is None or from_offset == std_offset:
            return rules_from_offsets(std_offset)
        std_rule = _yearly_transition(standard, year)
        if std_rule is None:
            return rules_from_offsets(std_offset)
        return _paired(std_offset, from_offset, std_rule, year_start_rule(year))
    dst_offset, from_offset = offset(daylight, "TZOFFSETTO"), offset(daylight, "TZOFFSETFROM")
    dst_rule = _yearly_transition(daylight, year)
    if dst_offset is None or dst_rule is None:
        return None
    if standard is None:
        if from_offset is None:
            return None
        return _paired(from_offset, dst_offset, year_end_rule(year), dst_rule)
    std_offset = offset(standard, "TZOFFSETTO")
    std_rule = _yearly_transition(standard, year)
    if std_offset is None or std_rule is None:
        return None
    return _paired(std_offset, dst_offset, std_rule, dst_rule)


def _paired(
    std_offset: int, dst_offset: int, std_rule: TransitionRule, dst_rule: TransitionRule
) -> TimeZoneRules | None:
    try:
        return rules_from_offsets(std_offset, dst_offset, std_rule, dst_rule)
    except ValueError:
        return rules_from_offsets(std_offset)


def _rules_from_vtimezone(
    observances: list[_Observance], when: datetime | None = None
) -> TimeZoneRules | None:
    """Build TimeZoneRules out of a VTIMEZONE's STANDARD/DAYLIGHT sub-components.

    ``when`` is the local DTSTART of the event the rules are for. A VTIMEZONE that lists several
    eras of one kind is read in the era in effect at ``when`` (see :func:`_era_in_effect`); a
    single-era VTIMEZONE (Outlook, Google) reads the same whatever ``when`` is.

    The zone model carries ONE annual rule per series (the EAS TimeZone blob), so for a recurring
    series ``when`` is the series' DTSTART: an occurrence that falls in a later era is still
    expanded by the rule of the era the series started in.
    """
    if when is not None and any(observance.years for observance in observances):
        yearly = _rules_of_year(observances, when.year)
        if yearly is not None:
            return yearly
    standard = _era_in_effect(observances, "STANDARD", when)
    daylight = _era_in_effect(observances, "DAYLIGHT", when)
    if standard is None:
        return None
    std_to = standard.get("TZOFFSETTO")
    std_offset = _offset_minutes(std_to[1]) if std_to else None
    if std_offset is None:
        return None
    if daylight is None:
        return rules_from_offsets(std_offset)
    dst_to = daylight.get("TZOFFSETTO")
    dst_offset = _offset_minutes(dst_to[1]) if dst_to else None
    std_rule = _transition_from_component(standard)
    dst_rule = _transition_from_component(daylight)
    if dst_offset is None or std_rule is None or dst_rule is None:
        return rules_from_offsets(std_offset)  # offsets known, rules not: fixed zone
    try:
        return rules_from_offsets(std_offset, dst_offset, std_rule, dst_rule)
    except ValueError:
        return rules_from_offsets(std_offset)


def _unparam(value: str) -> str:
    """Reverse :func:`_param` for an inbound parameter value (RFC 6868 caret decoding)."""
    if "^" not in value:
        return value
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "^" and index + 1 < len(value):
            nxt = value[index + 1]
            decoded = {"n": "\n", "N": "\n", "'": '"', "^": "^"}.get(nxt)
            if decoded is not None:
                out.append(decoded)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


_DURATION = re.compile(
    r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.IGNORECASE
)


def _parse_duration(text: str) -> timedelta | None:
    """An RFC 5545 section 3.3.6 DURATION value (``PT1H``, ``-P1D``, ``P2W``) as a timedelta, or
    None when it is not one (a value with no component, or too long to hold)."""
    match = _DURATION.fullmatch(text.strip())
    if match is None or not any(match.group(index) for index in range(2, 7)):
        return None
    weeks, days, hours, minutes, seconds = (int(group or 0) for group in match.groups()[1:])
    try:
        delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    except OverflowError:
        return None
    return -delta if match.group(1) == "-" else delta


def _shifted(compact: str, delta: timedelta) -> str | None:
    """``compact`` (``yyyyMMddTHHmmssZ``) moved by ``delta``, or None when either is unusable."""
    try:
        return _compact(datetime.strptime(compact[:15], "%Y%m%dT%H%M%S") + delta)
    except (ValueError, OverflowError):
        return None


def _implied_end(dtstart: str, duration: str | None, all_day: bool) -> str | None:
    """The DTEND an event without one has ([MS-OXCICAL] 2.1.3.1.1.20.12, RFC 5545 section 3.6.1).

    DTSTART plus DURATION when the event carries one; else a date-only DTSTART lasts one day and a
    date-time DTSTART lasts no time at all (it ends where it starts). None when DTSTART itself is
    not a usable instant.
    """
    delta = _parse_duration(duration) if duration else None
    if delta is None or delta < timedelta(0):
        delta = timedelta(days=1) if all_day else timedelta(0)
    return _shifted(dtstart, delta)


#: The longest reminder lead kept, in minutes: far past anything a calendar offers, short of a
#: value that would overflow the 32-bit field the protocols carry it in.
_MAX_REMINDER_MINUTES = 5_999_040


def _reminder_minutes(value: str, params: dict[str, str], dtstart: str | None) -> int | None:
    """Minutes before the start a VALARM ``TRIGGER`` signals ([MS-OXCICAL] 2.1.3.1.1.20.62).

    A DURATION trigger is the absolute number of minutes it names; a DATE-TIME trigger is its
    distance from DTSTART. None when it is neither (the reminder then is not set).
    """
    text = value.strip()
    absolute = params.get("VALUE", "").upper() == "DATE-TIME" or bool(
        re.fullmatch(r"\d{8}T\d{6}Z?", text.upper())
    )
    if absolute:
        if not dtstart:
            return None
        try:
            trigger = datetime.strptime(text[:15].upper(), "%Y%m%dT%H%M%S")
            start = datetime.strptime(dtstart[:15], "%Y%m%dT%H%M%S")
        except ValueError:
            return None
        minutes = abs(int((start - trigger).total_seconds() // 60))
    else:
        delta = _parse_duration(text)
        if delta is None:
            return None
        minutes = abs(int(delta.total_seconds() // 60))
    return minutes if minutes <= _MAX_REMINDER_MINUTES else None


#: iCalendar PARTSTAT -> EAS AttendeeStatus ([MS-OXCICAL] 2.1.3.1.1.20.2): only an answer counts.
_PARTSTAT_STATUS = {"ACCEPTED": 3, "DECLINED": 4, "TENTATIVE": 2}

#: CLASS -> Sensitivity ([MS-OXCICAL] 2.1.3.1.1.20.4); PERSONAL is Exchange's own spelling of 1.
#: X-MICROSOFT-CDO-BUSYSTATUS / -INTENDEDSTATUS text -> the BusyStatus digit ([MS-OXCICAL]
#: 2.1.3.1.1.20.31).
_BUSY_DIGIT = {"FREE": "0", "TENTATIVE": "1", "BUSY": "2", "OOF": "3", "WORKINGELSEWHERE": "4"}
#: TRANSP -> BusyStatus when no X-MICROSOFT-CDO-BUSYSTATUS says ([MS-OXCICAL] 2.1.3.1.1.20.25).
_TRANSP_DIGIT = {"TRANSPARENT": "0", "OPAQUE": "2"}
#: STATUS -> BusyStatus when neither of those says ([MS-OXCICAL] 2.1.3.1.1.20.23).
_STATUS_DIGIT = {"CANCELLED": "0", "TENTATIVE": "1", "CONFIRMED": "2"}


def intended_busy_status(
    intended: str | None, busy: str | None, transp: str | None, status: str | None = None
) -> str:
    """The BusyStatus digit the organizer intends the attendee's copy to have.

    [MS-OXCICAL] 2.1.3.1.1.20.34: X-MICROSOFT-CDO-INTENDEDSTATUS when the invite carries it;
    absent, PidLidIntendedBusyStatus copies the organizer's own BusyStatus, "defaulting to
    0x00000002" (Busy) when that was not set either. That status comes from X-MICROSOFT-CDO-
    BUSYSTATUS, else TRANSP (``TRANSPARENT`` is Free: Google's "Free" events carry nothing else),
    else STATUS (``TENTATIVE`` is Tentative, ``CONFIRMED`` Busy, ``CANCELLED`` Free; 2.1.3.1.1.20.23
    "if PidLidBusyStatus cannot be imported from TRANSP, X-MICROSOFT-CDO-BUSYSTATUS or
    X-MICROSOFT-MSNCALENDAR-BUSYSTATUS").
    """
    for source, table in (
        (intended, _BUSY_DIGIT),
        (busy, _BUSY_DIGIT),
        (transp, _TRANSP_DIGIT),
        (status, _STATUS_DIGIT),
    ):
        digit = table.get((source or "").strip().upper())
        if digit is not None:
            return digit
    return "2"


#: PRIORITY -> PidTagImportance ([MS-OXCICAL] 2.1.3.1.1.20.17): 1-4 high (2), 5 normal (1), 6-9 low
#: (0); 0 is "unset" and so reads as nothing.
_IMPORTANCE_BY_PRIORITY = {1: "2", 2: "2", 3: "2", 4: "2", 5: "1", 6: "0", 7: "0", 8: "0", 9: "0"}


def importance_of_event(priority: str | None, cdo_importance: str | None) -> str | None:
    """The importance digit (``"0"`` low, ``"1"`` normal, ``"2"`` high) an invitation states, or
    None when it states none.

    [MS-OXCICAL] 2.1.3.1.1.20.17: PidTagImportance comes from X-MICROSOFT-CDO-IMPORTANCE (0 / 1 / 2,
    .32) or its MSNCALENDAR twin (.43) when the invitation carries one, "otherwise" from PRIORITY by
    the table above. A value that is neither a defined one nor a number is nothing.
    """
    named = (cdo_importance or "").strip()
    if named in ("0", "1", "2"):
        return named
    text = (priority or "").strip()
    return _IMPORTANCE_BY_PRIORITY.get(int(text)) if text.isdigit() else None


_CLASS_SENSITIVITY = {
    "PUBLIC": "0",
    "X-PERSONAL": "1",
    "PERSONAL": "1",
    "PRIVATE": "2",
    "CONFIDENTIAL": "3",
}


def _attendee_type(params: dict[str, str]) -> int:
    """The attendee's kind from ROLE and CUTYPE: 1 required, 2 optional, 3 resource.

    The first row of the [MS-OXCICAL] 2.1.3.1.1.20.2 table that fits: CHAIR and REQ-PARTICIPANT
    are required, OPT-PARTICIPANT optional, then a RESOURCE / ROOM or a NON-PARTICIPANT is a
    resource, and anyone else is required.
    """
    role = params.get("ROLE", "").upper()
    if role in ("CHAIR", "REQ-PARTICIPANT"):
        return 1
    if role == "OPT-PARTICIPANT":
        return 2
    if params.get("CUTYPE", "").upper() in ("RESOURCE", "ROOM") or role == "NON-PARTICIPANT":
        return 3
    return 1


#: The VEVENT properties that say what busy status a meeting has or is meant to have, by role.
_BUSY_SOURCES = {
    "X-MICROSOFT-CDO-INTENDEDSTATUS": "intended",
    "X-MICROSOFT-MSNCALENDAR-INTENDEDSTATUS": "intended",
    "X-MICROSOFT-CDO-BUSYSTATUS": "busy",
    "X-MICROSOFT-MSNCALENDAR-BUSYSTATUS": "busy",
    "TRANSP": "transp",
    "STATUS": "status",
}
#: The VEVENT properties that say how important the meeting is ([MS-OXCICAL] .17 / .32 / .43).
_IMPORTANCE_SOURCES = {
    "PRIORITY": "priority",
    "X-MICROSOFT-CDO-IMPORTANCE": "cdo",
    "X-MICROSOFT-MSNCALENDAR-IMPORTANCE": "cdo",
}


def sequence_of(data: dict[str, str]) -> int | None:
    """The SEQUENCE a parsed VEVENT carries (None when it has none or it is not a number)."""
    text = data.get("sequence", "").strip()
    return int(text) if text.isdigit() else None


_COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")


def dtstamp_of(data: dict[str, str]) -> str:
    """The DTSTAMP a parsed VEVENT carries, as compact UTC (``""`` if it has none or no instant)."""
    text = data.get("dtstamp", "")
    return text if _COMPACT_UTC.fullmatch(text) else ""


#: What one calendar part may hold and still be read as a meeting. It is read while the message is
#: being delivered, and each of these costs work of its own. All are far above what calendar
#: programs write: a series with its changed days, the history of the zones it names, the deleted
#: days of a daily series, the guest list repeated for every changed day.
MAX_EVENTS = 1_000
MAX_OBSERVANCES = 2_000
MAX_EXDATES = 10_000
MAX_ATTENDEES = 20_000
#: ...and how many calendar parts of one message are looked at.
MAX_CALENDAR_PARTS = 10

#: The METHOD :func:`parse_vcalendar` answers for a part past one of those limits: none that a
#: reader of invitations and answers knows, so the message is filed as the mail it is. The one the
#: part names itself is given beside it, as ``named``: whether the mail is scheduling traffic at all
#: (:func:`_first_method`) does not depend on how much of it is read.
_NOT_READ = "X-NOT-READ"


def _unfold(text: str) -> str:
    """RFC 5545 line unfolding: a CRLF followed by a space/tab continues the line."""
    return text.replace("\r\n", "\n").replace("\n ", "").replace("\n\t", "")


def parse_vcalendar(text: str) -> dict[str, str]:
    """Parse the properties we care about out of a VEVENT ([MS-OXCICAL] inbound).

    Component-aware: VEVENT properties are read only from inside ``BEGIN:VEVENT``
    (a VTIMEZONE's own DTSTART/RRULE lines must not leak into the event), and
    VTIMEZONE components are parsed into DST rules used to resolve non-IANA TZIDs.
    Returns a flat dict keyed by the (lower-cased) property name for the subset in
    :data:`_WANTED`; DTSTART/DTEND are normalized to compact UTC and set ``allday``
    when they are DATE values; ``organizer`` drops the ``mailto:`` scheme. A DTSTART whose
    ``TZID`` names a non-UTC zone (IANA key, Windows Id, or the invite's own VTIMEZONE) also
    yields ``timezone`` — the EAS TimeZone blob for that zone (see
    :mod:`pyexchangeserver.content.calzone`); UTC, floating, all-day and unresolvable zones
    yield none, so the pre-existing UTC-blob placement is unchanged for them.

    Multi-VEVENT aware ([MS-OXCICAL] 2.1.3.1.1.20.x): a recurring invite arrives as
    one master VEVENT plus sibling ``RECURRENCE-ID`` override VEVENTs (Google's normal
    shape). The master's own scalars are the flat result; each UID-matched override and
    each master ``EXDATE`` fold into ``result["exceptions"]`` — a JSON object in the
    B3.0 stored-exception shape (canonical compact-UTC InstanceId → changed scalars, or
    ``{"Deleted": true}``) that :mod:`pyexchangeserver.delivery` merges without
    re-parsing. An override-only REQUEST (no master) projects its first override flat,
    keeping ``recurrenceid`` as the override-only signal. Deliberately permissive — a
    malformed part yields ``{}`` rather than raising, so a bad invite never blocks
    delivery of the carrying email; one that holds more than :data:`MAX_EVENTS` and its
    neighbours allow is not read at all.
    """
    unfolded = _unfold(text)

    # Pass 1: component-aware scan. Collect EACH VEVENT's raw lines in its own list
    # (master + per-occurrence override siblings) and every VTIMEZONE's TZID +
    # sub-component properties.
    stack: list[str] = []
    vevents: list[list[tuple[str, dict[str, str], str]]] = []
    zones = _Zones()
    current_tzid: str | None = None
    observances: list[_Observance] = []
    held = Counter[str]()
    named = ""
    for line in unfolded.split("\n"):
        if ":" not in line:
            continue
        name, params, value = _content_line(line)
        if name == "BEGIN":
            stack.append(value.upper())
            if stack[-1] == "VEVENT":
                vevents.append([])
                held["events"] += 1
            elif (
                stack[-1] in ("STANDARD", "DAYLIGHT")
                and len(stack) >= 2
                and stack[-2] == "VTIMEZONE"
            ):
                observances.append(_Observance(stack[-1]))
                held["observances"] += 1
            if held["events"] > MAX_EVENTS or held["observances"] > MAX_OBSERVANCES:
                return _not_read(held, named)
            continue
        if name == "END":
            if value.upper() == "VTIMEZONE":
                if current_tzid:
                    zones.add(current_tzid, observances)
                current_tzid = None
                observances = []
            if stack:
                stack.pop()
            continue
        if not stack:
            continue
        if stack[-1] == "VEVENT":
            vevents[-1].append((name, params, value))
            if name == "EXDATE":
                held["exdates"] += value.count(",") + 1
            elif name == "ATTENDEE":
                held["attendees"] += 1
            if held["exdates"] > MAX_EXDATES or held["attendees"] > MAX_ATTENDEES:
                return _not_read(held, named)
        elif stack[-1] == "VALARM" and name == "TRIGGER" and len(stack) >= 2 and vevents:
            # The reminder ([MS-OXCICAL] 2.1.3.1.1.20.62): the alarm's own DESCRIPTION / ACTION stay
            # out of the event, so only its TRIGGER is handed down, under a name no property has.
            if stack[-2] == "VEVENT":
                vevents[-1].append(("VALARM-TRIGGER", params, value))
        elif name == "METHOD" and len(stack) == 1:
            named = value
        elif stack[-1] == "VTIMEZONE" and name == "TZID":
            current_tzid = value
        elif stack[-1] in ("STANDARD", "DAYLIGHT") and observances:
            observances[-1].props[name] = (params, value)

    # Pass 2: project each VEVENT, then select the master + its UID-scoped overrides.
    # Only the event that becomes the flat result (the master; with none, the first) carries its
    # time-zone blob out: building one scans a whole year, so an invitation of thousands of
    # VEVENTs, each in a different zone, must not do that for every one of them.
    flat = next(
        (i for i, lines in enumerate(vevents) if all(n != "RECURRENCE-ID" for n, _p, _v in lines)),
        0,
    )
    result = _select_result(
        [_project_vevent(lines, zones, with_zone=i == flat) for i, lines in enumerate(vevents)]
    )
    # METHOD is a calendar-level property, outside the VEVENT.
    top_level = _top_level(unfolded)
    method = next((v for n, _p, v in top_level if n == "METHOD"), None)
    if method is not None:
        result["method"] = method
    # ...and so is PRODID: who produced the object (an Exchange / Outlook invite is told apart
    # from a Google or Apple one by it, see :func:`pyexchangeserver.delivery._calendar_notes`).
    prodid = next((v for n, _p, v in top_level if n == "PRODID"), None)
    if prodid is not None:
        result["prodid"] = prodid
    return result


def _not_read(held: Mapping[str, int], named: str) -> dict[str, str]:
    """What stands for a part past the limits (:data:`_NOT_READ`), and a line in the log that says
    how far it had been read."""
    logger.warning("iMIP: a calendar part past the limits was not read: %s", dict(held))
    return {"method": _NOT_READ, "named": named}


def _project_vevent(
    lines: list[tuple[str, dict[str, str], str]],
    zones: _Zones,
    *,
    with_zone: bool = True,
) -> dict[str, str]:
    """Project one VEVENT's :data:`_WANTED` lines into the flat result, resolving TZIDs.

    Shared by the master event and every RECURRENCE-ID override in a multi-VEVENT
    VCALENDAR. ``RECURRENCE-ID`` normalizes like DTSTART/DTEND (honouring TZID/VALUE=DATE
    via :func:`_normalize_dt`) and lands under ``recurrenceid`` — the per-occurrence
    override key; a ``RANGE=THISANDFUTURE`` param is logged and then treated as a plain
    single-occurrence override (the series split is not done — RFC 5545
    §3.8.4.4). ``EXDATE`` values (multiple lines, comma-separated values, and TZID params
    all occur in the wild) are each normalized and comma-joined under ``exdate``.

    ``attendees`` is the JSON list of the ATTENDEE addresses (``mailto:`` dropped), if any.

    ``responserequested`` (``"1"``/``"0"``) is derived rather than copied verbatim, in
    this precedence: (1) ``X-MICROSOFT-ISRESPONSEREQUESTED`` if present — Outlook's
    authoritative flag; (2) else, if any ``ATTENDEE`` line carries ``RSVP=TRUE``, ``"1"``,
    or ``"0"`` when attendees exist but none does; (3) else (no signal at all) ``"1"`` — a
    missed organizer notification is worse than a redundant one. Computed for every
    VEVENT (REQUEST/COUNTER/CANCEL/REPLY-adjacent projections alike since they all flow
    through this shared projector), but only :func:`extract_meeting_request`'s result is
    ever read for it (:mod:`pyexchangeserver.delivery`'s ``_REQUEST_TO_CALENDAR``) — an
    extra key on a COUNTER/CANCEL projection is inert.
    """
    result: dict[str, str] = {}
    exdates: list[str] = []
    has_attendee = False
    any_rsvp_true = False
    attendee_addresses: list[str] = []
    guests: dict[str, dict[str, object]] = {}
    trigger: tuple[dict[str, str], str] | None = None
    html_notes: str | None = None
    response_requested_raw: str | None = None
    busy_raw: dict[str, str] = {}
    importance_raw: dict[str, str] = {}
    event_zone: CalendarZone | None = None
    # The local date of DTSTART picks the era of a multi-era VTIMEZONE for every value below.
    begins, its_params = next(((v, p) for n, p, v in lines if n == "DTSTART"), ("", {}))
    era = _local_datetime(begins)
    spelled = _spelled_all_day(lines)
    for name, params, value in lines:
        if name not in _WANTED:
            continue
        if name in ("DTSTART", "DTEND"):
            compact, is_date = _normalize_dt(value, params, zones, era, as_date=spelled)
            result[name.lower()] = compact
            if is_date:
                result["allday"] = "1"
            elif name == "DTSTART" and with_zone:
                # The zone DTSTART's TZID names rides out as the EAS TimeZone blob; times
                # stay UTC instants (the blob only tells the client how to expand the series).
                event_zone = _event_zone(value, params, zones, era)
                if event_zone is not None:
                    result["timezone"] = event_zone.blob
                    # ...and the TZID text the organizer wrote it under, kept verbatim: an
                    # answer to one occurrence names its RECURRENCE-ID in that very spelling
                    # (RFC 5546 §3.2.3), which the zone behind the blob cannot reproduce --
                    # Outlook's "GMT Standard Time" and Google's "Europe/London" are one zone.
                    result["tzid"] = params["TZID"]
        elif name == "RECURRENCE-ID":
            if params.get("RANGE", "").upper() == "THISANDFUTURE":
                # RANGE=THISANDFUTURE splits the series at this occurrence; with no
                # occurrence-expansion engine (B5) we record only the single override.
                logger.warning("RECURRENCE-ID RANGE=THISANDFUTURE treated as single override")
            compact, named_by_date = _normalize_dt(value, params, zones, era)
            starts, is_date = _normalize_dt(begins, its_params, zones, era)
            if spelled and _at_midnight(value, compact, None if is_date else starts):
                compact, named_by_date = _normalize_dt(value, params, zones, era, as_date=True)
            result["recurrenceid"] = compact
            if (spelled or is_date) and not named_by_date and with_zone:
                # An all-day event that is named by an hour: DTSTART says nothing of the zone.
                zone = _event_zone(value, params, zones, era)
                if zone is not None:
                    result["namezone"], result["tzid"] = zone.blob, params["TZID"]
        elif name == "EXDATE":
            for part in value.split(","):
                if part.strip():
                    compact, _is_date = _normalize_dt(part, params, zones, era, as_date=spelled)
                    exdates.append(compact)
        elif name == "ORGANIZER":
            result["organizer"] = _strip_mailto(value)
            if params.get("CN"):
                result["organizername"] = _unparam(params["CN"]).strip()
            if params.get("SENT-BY"):
                # The delegate who sent it for the organizer (RFC 5545 section 3.2.18).
                result["sentby"] = _strip_mailto(params["SENT-BY"]).strip()
        elif name in ("SUMMARY", "LOCATION", "DESCRIPTION"):
            # TEXT values: reverse the RFC 5545 backslash escaping for storage.
            result[name.lower()] = _unescape(value)
        elif name == "X-ALT-DESC":
            # The HTML rendition of DESCRIPTION; any other format is not one this reads.
            if html_notes is None and params.get("FMTTYPE", "").lower() == "text/html":
                html_notes = _unescape(value)
        elif name == "DTSTAMP":
            result["dtstamp"], _is_date = _normalize_dt(value, params, zones, era)
        elif name == "CLASS":
            sensitivity = _CLASS_SENSITIVITY.get(value.strip().upper())
            if sensitivity is not None:
                result["sensitivity"] = sensitivity
        elif name == "VALARM-TRIGGER":
            # One reminder per event (the first VALARM); resolved against DTSTART below.
            if trigger is None:
                trigger = (params, value)
        elif name == "ATTENDEE":
            has_attendee = True
            address = _strip_mailto(value).strip()
            attendee_addresses.append(address)
            if params.get("RSVP", "").upper() == "TRUE":
                any_rsvp_true = True
            if "@" in address and address.lower() not in guests:
                # The guest list the attendee's own copy shows: who, called what, in which role,
                # and what they have already answered ([MS-OXCICAL] 2.1.3.1.1.20.2).
                guests[address.lower()] = {
                    "Email": address,
                    "Name": _unparam(params.get("CN", "")).strip(),
                    "Type": _attendee_type(params),
                    "Status": _PARTSTAT_STATUS.get(params.get("PARTSTAT", "").upper()),
                }
        elif name in _ALL_DAY_FLAGS:
            continue  # read up front (_spelled_all_day), never a property of the result
        elif name == "X-MICROSOFT-DISALLOW-COUNTER":
            result["disallowcounter"] = value.strip().upper()
        elif name == "X-MICROSOFT-ISRESPONSEREQUESTED":
            response_requested_raw = value.strip()
        elif name == "X-MS-OLK-CONFTYPE":
            if re.fullmatch(r"[+-]?\d{1,9}", value.strip()):
                result["conftype"] = str(int(value.strip()))
        elif name == "X-MS-OLK-CONFCHECK":
            result["confcheck"] = "1" if value.strip().upper() == "TRUE" else "0"
        elif name == "X-MS-OLK-MWSURL":
            result["mwsurl"] = _unescape(value)
        elif name == "X-MS-OLK-NETSHOWURL":
            result["netshowurl"] = _unescape(value)
        elif name in _BUSY_SOURCES:
            # (the MSNCALENDAR spellings are synonyms; the CDO one wins when both come)
            busy_raw.setdefault(_BUSY_SOURCES[name], value)
        elif name in _IMPORTANCE_SOURCES:
            importance_raw.setdefault(_IMPORTANCE_SOURCES[name], value)
        else:
            result[name.lower()] = value
    if exdates:
        result["exdate"] = ",".join(exdates)
    if html_notes is not None:
        result["htmldescription"] = html_notes
    if guests:
        result["guests"] = json.dumps(list(guests.values()))
    if (
        "dtstart" in result
        and "dtend" not in result
        and ("duration" in result or "recurrenceid" not in result)
    ):
        # No DTEND: the event is as long as its DURATION says, else a day (a date) or nothing. (An
        # occurrence's override that names neither is as long as the series says: it has no
        # length of its own to supply.)
        end = _implied_end(result["dtstart"], result.get("duration"), result.get("allday") == "1")
        if end is not None:
            result["dtend"] = end
    if trigger is not None:
        reminder = _reminder_minutes(trigger[1], trigger[0], result.get("dtstart"))
        if reminder is not None:
            result["reminder"] = str(reminder)
    if attendee_addresses:
        # Who the organizer invited, as a JSON list: the address a mailbox's owner answers FROM
        # is the one the invitation named (:func:`pyexchangeserver.meetings.reply_address`).
        result["attendees"] = json.dumps(attendee_addresses)
    if "rrule" in result:
        result["rrule"] = _normalize_until(result["rrule"], event_zone)
        if result.get("allday") == "1":
            result["rrule"] = _all_day_until(result["rrule"])
    result["intendedbusy"] = intended_busy_status(
        busy_raw.get("intended"),
        busy_raw.get("busy"),
        busy_raw.get("transp"),
        busy_raw.get("status"),
    )
    if (
        importance := importance_of_event(importance_raw.get("priority"), importance_raw.get("cdo"))
    ) is not None:
        result["importance"] = importance
    if response_requested_raw is not None:
        result["responserequested"] = "1" if response_requested_raw.upper() == "TRUE" else "0"
    elif has_attendee:
        result["responserequested"] = "1" if any_rsvp_true else "0"
    else:
        result["responserequested"] = "1"
    return result


def _exception_entry(projection: dict[str, str]) -> dict[str, str]:
    """A B3.0 exception entry from an override's flat projection.

    Only the scalars the override actually carries are recorded, under the EAS Calendar
    tag names the stored model uses (``EXCEPTIONS_KEY`` in ``eas.dataclasses.calendar``):
    dtstart→StartTime, dtend→EndTime, summary→Subject, location→Location. Per-occurrence
    Body/Attendees are not supported (the entry shape is scalars + Deleted only).
    """
    entry: dict[str, str] = {}
    for src, tag in (
        ("dtstart", "StartTime"),
        ("dtend", "EndTime"),
        ("summary", "Subject"),
        ("location", "Location"),
    ):
        if src in projection:
            entry[tag] = projection[src]
    return entry


def _version_of(projection: dict[str, str]) -> list[object]:
    return [sequence_of(projection), dtstamp_of(projection)]


def _names_an_instant(override: dict[str, str]) -> bool:
    """Whether the RECURRENCE-ID of an override is one: text that is no time names no occurrence,
    and would be handed on to the devices as the name of one."""
    return parse_instant(override.get("recurrenceid")) is not None


def _select_result(projections: list[dict[str, str]]) -> dict[str, str]:
    """Pick the master VEVENT and fold its UID-scoped overrides into ``exceptions``.

    Master = the first VEVENT WITHOUT a ``recurrenceid``; a VEVENT WITH one is a
    per-occurrence override, attached ONLY when its UID matches the master's — a
    forwarded/published VCALENDAR carrying an unrelated second event must not attach
    foreign overrides ([MS-OXCICAL] 2.1.3.1.1.20.x). Each attached override becomes one
    exception entry keyed by its canonical compact-UTC InstanceId; each master EXDATE
    value becomes ``{"Deleted": true}``. With NO master (an override-only REQUEST) the
    first override projects as the flat result — keeping its ``recurrenceid`` as the
    override-only signal for delivery — and every override of its UID supplies its exception
    entry, so the B3.4 merge is never a silent no-op: one message may carry several days of a series
    (RFC 5546 §3.2.2; sabre/dav servers such as Nextcloud write all the days somebody is invited
    to into one). One that is an all-day event beside days that are not, or the other way round,
    says so in its entry. ``versions`` beside them is each override's own SEQUENCE and DTSTAMP
    (``{InstanceId: [n or null, stamp]}``), which are not the series'. ``exceptions`` is omitted
    when empty; the
    stored JSON matches the B3.0 shape (``eas.dataclasses.calendar.EXCEPTIONS_KEY``).
    """
    if not projections:
        return {}
    master = next((p for p in projections if "recurrenceid" not in p), None)
    overrides = [p for p in projections if "recurrenceid" in p]
    if master is None:
        result = overrides[0]
        days: dict[str, dict[str, str]] = {}
        versions: dict[str, list[object]] = {}
        for override in overrides:
            if override.get("uid") == result.get("uid") and _names_an_instant(override):
                entry = _exception_entry(override)
                if override.get("allday") != result.get("allday"):  # (the flat result's is said)
                    entry["AllDayEvent"] = override.get("allday", "0")
                days.setdefault(override["recurrenceid"], entry)
                versions.setdefault(override["recurrenceid"], _version_of(override))
        if days:
            result["exceptions"] = json.dumps(days)
        # A CANCEL naming several occurrences of one series carries one VEVENT each; the
        # flat result is the first, so list every occurrence it names (same UID) here.
        if len(days) > 1:
            result["recurrenceids"] = ",".join(days)
            result["versions"] = json.dumps(versions)
        return result
    exceptions: dict[str, object] = {}
    versions = {}
    for override in overrides:
        if override.get("uid") != master.get("uid"):
            logger.warning(
                "ignoring RECURRENCE-ID override UID %r != master UID %r",
                override.get("uid"),
                master.get("uid"),
            )
            continue
        if _names_an_instant(override):
            exceptions[override["recurrenceid"]] = _exception_entry(override)
            versions[override["recurrenceid"]] = _version_of(override)
    for value in master.get("exdate", "").split(","):
        if parse_instant(value) is not None:
            exceptions[value] = {"Deleted": True}
            versions.pop(value, None)
    if exceptions:
        master["exceptions"] = json.dumps(exceptions)
        master["versions"] = json.dumps(versions)
    return master


def _top_level(unfolded: str) -> list[tuple[str, dict[str, str], str]]:
    """Content lines directly inside VCALENDAR (not in any sub-component)."""
    stack: list[str] = []
    lines: list[tuple[str, dict[str, str], str]] = []
    for line in unfolded.split("\n"):
        if ":" not in line:
            continue
        name, params, value = _content_line(line)
        if name == "BEGIN":
            stack.append(value.upper())
        elif name == "END":
            if stack:
                stack.pop()
        elif stack == ["VCALENDAR"]:
            lines.append((name, params, value))
    return lines


def _is_automatic(message: MIMEPart) -> bool:
    """Whether ``message`` is itself a bounce or automatic mail: a ``multipart/report`` NDR, or an
    ``Auto-Submitted`` header other than ``no``. The extractors read nothing from such a message
    (see :func:`_calendar_texts`)."""
    if message.get_content_type() == "multipart/report":
        return True
    auto_submitted = message.get("Auto-Submitted")
    return auto_submitted is not None and auto_submitted.strip().lower() != "no"


def _calendar_texts(raw_mime: bytes) -> Iterator[tuple[str, str]]:
    """Yield ``(text, content_type_method)`` for each real ``text/calendar`` part.

    The shared walk behind the meeting-message extractors: it decodes each
    ``text/calendar`` body (charset-fallback so a misspelled charset never blocks
    delivery of the carrying email) and pairs it with the upper-cased Content-Type
    ``method`` parameter, so a caller confirms the iMIP method from the MIME header
    or the VCALENDAR ``METHOD``.

    **Bounce/forward guard** (RFC 3834 §2 — an automatic message must never be read
    as a meeting message): yields nothing when the message is itself a
    ``multipart/report`` NDR or carries an ``Auto-Submitted`` header other than
    ``no`` (:func:`_is_automatic`), and never descends into a ``message/rfc822`` /
    ``message/global`` sub-part. A bounced or forwarded original embeds the full
    invite/cancel; letting it classify the carrier would re-file the organizer's own
    appointment as an attendee copy (or, for a CANCEL, cancel-mark it) by UID. Mirrors
    the DSN loop-suppression at :func:`pyexchangeserver.smtp.dsn.build_dsn`.
    """
    message = parse_bytes(raw_mime, DEFAULT_POLICY)
    if _is_automatic(message):
        return
    yield from _first_calendar_parts(message)


def _first_calendar_parts(message: MIMEPart) -> Iterator[tuple[str, str]]:
    """The ``text/calendar`` parts of a message that are looked at (:data:`MAX_CALENDAR_PARTS`)."""
    return islice(_walk_calendar_parts(message), MAX_CALENDAR_PARTS)


def _walk_calendar_parts(part: MIMEPart) -> Iterator[tuple[str, str]]:
    """Depth-first ``text/calendar`` walk that stops at an embedded message part."""
    content_type = part.get_content_type()
    if content_type in ("message/rfc822", "message/global"):
        # A forwarded/bounced original: its calendar parts belong to *that*
        # message, not the carrier — never let them classify the carrier.
        return
    if content_type == "text/calendar":
        text = part_text(part)  # (a charset no codec has must not block delivery of the email)
        yield text, str(part.get_param("method") or "").upper()
        return
    if part.is_multipart():
        for sub in part.iter_parts():
            yield from _walk_calendar_parts(sub)


def _method_of(data: dict[str, str], header_method: str) -> str:
    """The iMIP method of one calendar part: the VCALENDAR's own ``METHOD`` when it has one,
    else the Content-Type ``method`` parameter.

    RFC 6047 section 2.4 has the two agree; when a sender's do not (a client that stamps every
    calendar part ``method=REQUEST`` whatever it carries), the calendar object is what says what
    the message does -- a CANCEL in a ``method=REQUEST`` header is a cancellation, not an invite.
    """
    return data.get("method", "").upper() or header_method


def scheduling_method(raw_mime: bytes) -> str:
    """The iTIP METHOD (upper-case) of the first ``text/calendar`` part of ``raw_mime``, else "".

    "Is this a scheduling message at all" -- a REQUEST, REPLY, CANCEL, COUNTER or any other method
    -- asked of the mail as it is, which the extractors above deliberately do not answer for
    automatic mail (they read nothing from an ``Auto-Submitted`` message or a bounce, so as never
    to turn one into a calendar entry). An embedded ``message/rfc822`` is never entered: a forwarded
    original's calendar part belongs to that message. A calendar part that names no METHOD (a
    plain ``.ics`` attachment, a VEVENT export) is not a scheduling message, and a message the
    reader cannot make sense of is "" too -- never an exception.
    """
    try:
        return _first_method(_first_calendar_parts(parse_bytes(raw_mime, DEFAULT_POLICY)))
    except Exception:  # noqa: BLE001 - a question about a message must never fail its delivery
        logger.debug("scheduling_method could not read a calendar part", exc_info=True)
    return ""


#: The calendar parts of a message as :func:`_calendar_texts` yields them, and what reads one
#: part's VCALENDAR (:func:`parse_vcalendar`, or a memo of it when several questions are asked of
#: the same part: see :func:`read_calendar`).
_CalendarTexts = Iterable[tuple[str, str]]
_ParseCalendar = Callable[[str], dict[str, str]]


def _first_method(texts: _CalendarTexts, parse: _ParseCalendar = parse_vcalendar) -> str:
    """The first iMIP method (:func:`_method_of`) any of the calendar parts ``texts`` names, be it
    one whose events are too many to be read."""
    for text, param_method in texts:
        data = parse(text)
        if data.get("method") == _NOT_READ:
            data = {"method": data.get("named", "")}
        method = _method_of(data, param_method)
        if method:
            return method
    return ""


# The four readers behind the ``extract_meeting_*`` functions, over any walk of the calendar parts:
# the public functions give them a lazy walk of one message, :func:`read_calendar` the one walk it
# made for all of them.


def _request_in(
    texts: _CalendarTexts, parse: _ParseCalendar = parse_vcalendar
) -> dict[str, str] | None:
    for text, param_method in texts:
        data = parse(text)
        if _method_of(data, param_method) == "REQUEST":
            return data
    return None


def _counter_in(
    texts: _CalendarTexts, parse: _ParseCalendar = parse_vcalendar
) -> dict[str, str] | None:
    for text, param_method in texts:
        data = parse(text)
        if _method_of(data, param_method) == "COUNTER":
            partstat, attendee = _responding_attendee(text)
            # (a copy: ``parse`` may hand the same VEVENT to the other readers of this part)
            counter = dict(data)
            if attendee:
                counter["attendee"] = attendee
            if partstat:
                counter["partstat"] = partstat
            return counter
    return None


def _cancellation_in(
    texts: _CalendarTexts, parse: _ParseCalendar = parse_vcalendar
) -> dict[str, str] | None:
    for text, param_method in texts:
        data = parse(text)
        if _method_of(data, param_method) == "CANCEL":
            return data
    return None


def _reply_in(
    texts: _CalendarTexts, parse: _ParseCalendar = parse_vcalendar
) -> MeetingReply | None:
    for text, param_method in texts:
        event = parse(text)
        partstat, address = _responding_attendee(text)
        if _method_of(event, param_method) == "REPLY" and partstat is not None:
            return MeetingReply(
                partstat=partstat,
                attendee=address,
                uid=event.get("uid", ""),
                recurrence_id=event.get("recurrenceid", ""),
                sequence=sequence_of(event),
                dtstamp=dtstamp_of(event),
                importance=event.get("importance"),
            )
    return None


def extract_meeting_request(raw_mime: bytes) -> dict[str, str] | None:
    """Return the parsed VEVENT if ``raw_mime`` carries a ``method=REQUEST`` invite.

    Recognises the calendar part by MIME (``text/calendar``) and confirms REQUEST from the
    VCALENDAR ``METHOD`` (see :func:`_method_of`), or the Content-Type ``method`` parameter
    when the calendar names none.
    """
    return _request_in(_calendar_texts(raw_mime))


def extract_meeting_counter(raw_mime: bytes) -> dict[str, str] | None:
    """The parsed VEVENT if ``raw_mime`` carries a ``method=COUNTER`` (new-time
    proposal), else None.

    A COUNTER's DTSTART/DTEND are the *proposed* new times ([MS-OXCICAL] the
    iMIP counter-proposal): :func:`parse_vcalendar` normalizes them to compact
    UTC and returns them under ``dtstart``/``dtend`` (plus ``uid`` for
    correlation), the shape :mod:`pyexchangeserver.delivery` files as a meeting
    response carrying ProposedStart/ProposedEnd. ``attendee`` is the address of the
    proposing ATTENDEE (absent when the COUNTER names none) and ``partstat`` its PARTSTAT (absent
    when the line has none): the response the proposal rides with. A Meeting Response that
    proposes a time is exported as a COUNTER whose PARTSTAT is the response's own class
    ([MS-OXCICAL] 2.1.3.1.1.20.2.3: "the PARTSTAT parameter MUST be exported based on the
    PidTagMessageClass"; 2.1.3.1.1.1), so Outlook's "Decline and propose a new time" arrives as
    ``COUNTER;PARTSTAT=DECLINED``.
    """
    return _counter_in(_calendar_texts(raw_mime))


def extract_meeting_cancellation(raw_mime: bytes) -> dict[str, str] | None:
    """The parsed VEVENT if ``raw_mime`` carries a ``method=CANCEL`` cancellation,
    else None.

    Mirror of :func:`extract_meeting_counter`, keyed on ``METHOD:CANCEL``. A CANCEL
    VEVENT carries ``STATUS:CANCELLED`` (RFC 5546 §3.2.5); :mod:`pyexchangeserver.delivery`
    files it as ``IPM.Schedule.Meeting.Canceled`` (only when it carries a UID) and
    marks the attendee's tentative appointment cancelled ([MS-OXWSMTGS] §2.2.4.11).
    """
    return _cancellation_in(_calendar_texts(raw_mime))


#: How a title already says "cancelled" (matched case-insensitively at its start): the Outlook form
#: and its UK spelling, and Google's "Canceled event: X @ ..." mail subject.
_CANCEL_TITLE_PREFIXES = ("canceled:", "cancelled:", "canceled event:")

#: What the attendee's copy of a cancelled meeting is titled with, ahead of the meeting's own title
#: (the Outlook form, US spelling).
CANCELLED_TITLE_PREFIX = "Canceled:"


def _already_titled_cancelled(title: str, current: str) -> bool:
    """Whether ``title`` already says it is cancelled (see :func:`cancelled_meeting_title`)."""
    if title.casefold().startswith(_CANCEL_TITLE_PREFIXES):
        return True
    # A localized organizer prefix ("Abgesagt: X"): the copy's title with a colon-terminated label
    # ahead of it. The colon keeps a renamed meeting ("Weekly Review", once "Review") out of it.
    if current and len(title) > len(current) and title.endswith(current):
        return title[: -len(current)].rstrip().endswith((":", "\uff1a"))
    return False


def cancelled_meeting_title(
    current: str, summary: str, mail_subject: str = "", *, already_cancelled: bool = False
) -> str:
    """The title an attendee's calendar item takes when the organizer cancels the meeting.

    ``current`` is the item's subject now, ``summary`` the CANCEL VEVENT's SUMMARY (not the mail
    Subject: Google's is "Canceled event: X @ <date> (<attendee>)", which would make an ugly title)
    and ``mail_subject`` the CANCEL mail's Subject, consulted for one thing only (below).

    1. The base is ``summary`` when it is non-empty and differs from ``current`` -- what an
       Exchange/Outlook organizer sends ("Canceled: X") -- else ``current``, which is what Google
       and Apple leave in the SUMMARY ("X"). When the mail Subject spells ``summary`` the same up
       to letter case, its spelling is the one used: [MS-ASCAL] S02_TC05 sends SUMMARY "Cancelled:X"
       under the Subject "CANCELLED:X" and looks the calendar item up by that Subject.
    2. A base that already says cancelled is kept as it is: it starts, ignoring case, with
       "canceled:", "cancelled:" or "canceled event:", or it is longer than ``current`` and
       ends with it behind a colon-terminated label (a localized organizer prefix, "Abgesagt: X").
    3. Otherwise ``Canceled: `` goes in front. An empty title becomes ``Canceled:`` (no trailing
       space).

    So "Canceled: X" is never doubled, and a repeated CANCEL gives back the title it already set.
    ``already_cancelled`` (the copy carries the cancelled bit) makes that hold for a localized or
    renamed title as well: a CANCEL that says nothing new about the title leaves ``current`` alone.
    """
    held = current.strip()
    named = summary.strip()
    if already_cancelled and named in ("", held):
        return current
    from_summary = bool(named) and named != held
    base = named if from_summary else held
    spelled = mail_subject.strip()
    if from_summary and spelled != named and spelled.casefold() == named.casefold():
        base = spelled
    if _already_titled_cancelled(base, held):
        return base
    return f"{CANCELLED_TITLE_PREFIX} {base}".rstrip()


def _responding_attendee(text: str) -> tuple[str | None, str]:
    """``(PARTSTAT, address)`` of the ATTENDEE line carrying a PARTSTAT in one VCALENDAR.

    A REPLY / COUNTER names its sender in a single ATTENDEE line (RFC 5546 §3.2.3); with
    several, the last one carrying a PARTSTAT wins. ``(None, "")`` when none does.
    """
    unfolded = _unfold(text)
    partstat: str | None = None
    address = ""
    for line in unfolded.split("\n"):
        if ":" not in line:
            continue
        name, params, value = _content_line(line)
        if name == "ATTENDEE" and "PARTSTAT" in params:
            partstat = params["PARTSTAT"].upper()
            address = _strip_mailto(value).strip()
    return partstat, address


def extract_meeting_reply(raw_mime: bytes) -> MeetingReply | None:
    """The :class:`MeetingReply` if ``raw_mime`` carries a ``method=REPLY`` meeting response,
    else None.

    A MeetingResponse's message class (Resp.Pos / Resp.Neg / Resp.Tent) is derived from the
    PARTSTAT on the REPLY's single ATTENDEE line; the UID and the RECURRENCE-ID (when it
    answers one occurrence) correlate it with the organizer's meeting. A REPLY without a
    PARTSTAT is not a response at all.
    """
    return _reply_in(_calendar_texts(raw_mime))


@dataclass(frozen=True, slots=True)
class CalendarReading:
    """What the calendar parts of one message say, read from one walk of it.

    Each field is the answer of the function of the same name: ``request``
    :func:`extract_meeting_request`, ``cancellation`` :func:`extract_meeting_cancellation`,
    ``counter`` :func:`extract_meeting_counter`, ``reply`` :func:`extract_meeting_reply`, and
    ``method`` :func:`scheduling_method`. The dicts are the reading's own: nothing changes them.
    """

    request: dict[str, str] | None
    cancellation: dict[str, str] | None
    counter: dict[str, str] | None
    reply: MeetingReply | None
    method: str


def calendar_parts(message: MIMEPart) -> tuple[tuple[str, str], ...]:
    """The ``(text, content-type method)`` of the real ``text/calendar`` parts of a parsed message,
    in order (:func:`_first_calendar_parts`): what a reading of the message keeps of its calendar,
    to answer for every copy of it (:func:`read_calendar_parts`)."""
    return tuple(_first_calendar_parts(message))


def is_automatic(message: MIMEPart) -> bool:
    """:func:`_is_automatic` for a reader outside this module: a message (or the header block of
    one, parsed alone) that is itself a bounce or automatic mail."""
    return _is_automatic(message)


def read_calendar_parts(
    texts: tuple[tuple[str, str], ...],
    automatic: bool,
    memo: dict[str, dict[str, str]] | None = None,
) -> CalendarReading:
    """The five calendar answers about a message from its calendar parts ``texts``
    (:func:`calendar_parts`) and whether it is itself automatic mail (:func:`is_automatic`), which
    is the one thing about it that a copy's header block can change. ``memo`` holds each part's
    VCALENDAR as it is read (``text -> parse_vcalendar(text)``), so that the copies of one message
    read each part once; the dicts in it are shared and nothing changes them.

    The guards are the ones of :func:`read_calendar`: the extractors see nothing of an automatic
    message, while the scheduling method is asked of the parts as they are, and a part that cannot
    be read leaves ``method`` empty."""
    read = memo if memo is not None else {}

    def parse(text: str) -> dict[str, str]:
        if text not in read:
            read[text] = parse_vcalendar(text)
        return read[text]

    try:
        method = _first_method(texts, parse)
    except Exception:  # noqa: BLE001 - a question about a message must never fail its delivery
        logger.debug("scheduling_method could not read a calendar part", exc_info=True)
        method = ""
    heard = () if automatic else texts
    return CalendarReading(
        request=_request_in(heard, parse),
        cancellation=_cancellation_in(heard, parse),
        counter=_counter_in(heard, parse),
        reply=_reply_in(heard, parse),
        method=method,
    )


def read_calendar(raw_mime: bytes) -> CalendarReading:
    """The five calendar answers about ``raw_mime`` from ONE parse and ONE walk of its parts.

    Each answer calls for the whole message parsed again (the four extractors and
    :func:`scheduling_method` each walk it from the top); here the message is parsed once, the
    ``text/calendar`` parts decoded once, and each part's VCALENDAR read once (a message without a
    calendar part reads nothing). The guards stay what they were: the extractors see nothing of a
    ``multipart/report`` or an ``Auto-Submitted`` message (:func:`_is_automatic`), while the
    scheduling method is asked of the message as it is, and neither enters a ``message/rfc822``.
    A part that cannot be read leaves ``method`` empty, as :func:`scheduling_method` does; the
    walk itself fails as the extractors' always did.

    The tree it walks keeps the text of a ``text/calendar`` part and no other part's (nothing else
    is asked of any): a message of photos costs the one part in flight, not the message again
    next to the reading ``prepare_delivery`` holds.

    A caller that has read the message already (``prepare_delivery`` has: the reading of
    :mod:`~pyexchangeserver.content.reading` keeps the calendar parts of the tree it made) asks
    :func:`read_calendar_parts` and parses nothing.
    """
    message = parse_bytes(raw_mime, DEFAULT_POLICY, factory=CalendarMessage)
    return read_calendar_parts(calendar_parts(message), _is_automatic(message))
