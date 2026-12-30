"""Delivering an RFC 5322 message into a mailbox.

Parses raw MIME (see :mod:`.content.mime`) and creates the stored item via the
mutation service, keeping the raw bytes authoritative. Used by inbound SMTP and
by tests that inject messages.

A ``method=REQUEST`` meeting invite delivered into the Inbox also auto-creates a
tentative appointment in the mailbox's Calendar folder (real Exchange places the
meeting on the attendee's calendar before they RSVP), carrying the invite's UID
so a later MeetingResponse correlates. The attendee-side response mechanics live
in :mod:`.meetings`; the tiny bit of appointment shaping this needs is restated
here (like the ``RECURRENCE_KEY``/``_REQUEST_TO_CALENDAR`` maps below) so the
delivery layer keeps its self-contained, lower-layer position — :mod:`.meetings`
imports *this* module to deliver invites to local attendees.

Delivery is two halves: :func:`prepare_delivery` reads the message ONCE, with no
session -- the parse, the iMIP answers, OOF's loop guards, the winmail.dat of a received note -- and
:func:`store_delivery` files that reading in a folder, with the database. :func:`deliver` is both,
for the callers that hold only bytes. A reading is never changed after it is made, so one of them
serves every copy of the same bytes: each delegate's copy of a meeting message, the Sent copy beside
the recipient's Inbox copy.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from .compose import (
    IMPORTANCE_NAMES,
    MSG_IMPORTANCE,
    TnefExpansion,
    add_tnef_expansion,
    build_tnef_expansion,
)
from .config import Config
from .content.conversation import (
    child_index,
    conversation_guid,
    conversation_id_hex,
    message_id_tokens,
    root_index,
)
from .content.imip import (
    MeetingReply,
    cancelled_meeting_title,
    dtstamp_of,
    sequence_of,
)
from .content.mime import ParsedAttachment, ParsedMessage
from .content.reading import MessageReading, read_for
from .content.recurrence import (
    canonical_instance_id,
    from_rrule,
    parse_instant,
    recurrences_equal,
    same_series,
    starting_date,
)
from .content.tnef import TnefOutcome, is_tnef, unwrapped_copy
from .mailaddr import fold_address
from .store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    create_item,
    delete_item,
    list_delegates,
    update_item,
    user_by_address,
)
from .store.accessor import holding
from .store.blobstore import Blob, Mime, as_stored
from .store.constants import CATEGORIES_KEY
from .store.service import folder_by_role

if TYPE_CHECKING:
    from .pendingsend import PendingSend

logger = logging.getLogger(__name__)

_PT_UNICODE = 0x1F
# TNEF — Outlook's proprietary attachment envelope ([MS-OXTNEF] §1.3), sent as a
# single application/(vnd.)ms-tnef part conventionally named winmail.dat
# ([MS-OXCMAIL] §2.1.3.1). An inbound note's TNEF part is unwrapped at delivery
# (:func:`pyexchangeserver.content.tnef.unwrap_tnef`): the files inside become the
# item's attachment rows. The stored message bytes are never rewritten. A part that
# cannot be unwrapped stays an opaque attachment and logs a WARNING.
#: Folder roles whose items are authored on this server (a Sent copy, a draft), not received.
_AUTHORED_ROLES = (SpecialFolder.SENT.value, SpecialFolder.DRAFTS.value)
# Recurrence JSON property key — same value as RECURRENCE_KEY in
# pyexchangeserver.eas.dataclasses.calendar (redefined here so the delivery layer
# does not depend on the EAS layer).
RECURRENCE_KEY = "eas:Calendar:_recurrence"
# Per-occurrence exceptions JSON property key — same value as EXCEPTIONS_KEY in
# pyexchangeserver.eas.dataclasses.calendar (redefined here for the same reason: the
# delivery layer stores/merges exceptions under this key without importing the EAS
# layer; the same-series predicate it merges by lives in content.recurrence).
EXCEPTIONS_KEY = "eas:Calendar:_exceptions"
# MeetingMessageType property key ([MS-ASEMAIL] 2.2.2.47) — same value as
# MEETING_MESSAGE_TYPE_KEY in pyexchangeserver.eas.dataclasses.email (restated here
# so the delivery layer does not depend on the EAS layer).
MEETING_MESSAGE_TYPE_KEY = "eas:Email2:MeetingMessageType"
# Message class of a stored inbound meeting invitation (see meetings.py).
_MEETING_REQUEST_CLASS = "IPM.Schedule.Meeting.Request"
# Message class of a stored inbound meeting cancellation ([MS-OXWSMTGS] §2.2.4.11).
_MEETING_CANCEL_CLASS = "IPM.Schedule.Meeting.Canceled"
# MeetingStatus bit flags ([MS-ASCAL] 2.2.2.29), restated here (the delivery layer
# does not import the meetings layer): 1 = a meeting, 2 = received (attendee) copy,
# 4 = cancelled. A meeting without the received bit is one this mailbox organizes.
_MEETING_BIT = 1
_RECEIVED_BIT = 2
_CANCELLED_BIT = 4

#: A method=REPLY meeting response's message class, by the responder's PARTSTAT
#: ([MS-OXWSMTGS] §2.2.4.13 ResponseTypeType: accept/decline/tentative).
_RESP_CLASS_BY_PARTSTAT = {
    "ACCEPTED": "IPM.Schedule.Meeting.Resp.Pos",
    "DECLINED": "IPM.Schedule.Meeting.Resp.Neg",
    "TENTATIVE": "IPM.Schedule.Meeting.Resp.Tent",
}
# iCalendar VEVENT property -> Calendar property tag stored on the request item, so
# a later MeetingResponse can materialise the appointment without re-parsing MIME.
_REQUEST_TO_CALENDAR = {
    "dtstart": "StartTime",
    "dtend": "EndTime",
    "location": "Location",
    "organizer": "OrganizerEmail",
    "allday": "AllDayEvent",
    # iMIP SEQUENCE (RFC 5546): stored verbatim (bag-only eas:Calendar:Sequence,
    # never wire-schema) so an outbound REPLY/bump can echo it; readers apply the
    # isdigit-or-0 guard.
    "sequence": "Sequence",
    # Whether the organizer asked for a response ([MS-OXCICAL] X-MICROSOFT-
    # ISRESPONSEREQUESTED / ATTENDEE RSVP, parsed by content.imip.parse_vcalendar):
    # "1" or "0", stored so eas.commands.meetingresponse can notify the organizer
    # on an accept/decline even when the client omits SendResponse (field-captured
    # iOS 16.1 bug — see meetingresponse.py). Note ``request.get(src)`` below is
    # truthy for the string "0" too, so both values store correctly.
    "responserequested": "ResponseRequested",
    # The EAS TimeZone blob for the zone the invite's DTSTART;TZID named
    # (content.imip._event_zone) — absent for UTC/floating/all-day/unresolvable times, so
    # those keep the UTC blob. Stored on the request so BOTH placements (the auto-placed
    # tentative appointment here and the MeetingResponse accept in meetings.py) carry it.
    "timezone": "Timezone",
    # The TZID text DTSTART carried, verbatim (content.imip._project_vevent): an answer to ONE
    # occurrence spells its RECURRENCE-ID in the organizer's own TZID (meetings.enqueue_reply).
    "tzid": "_tzid",
    # The zone (an EAS TimeZone blob) the RECURRENCE-ID of an all-day event was written in, when
    # that is a time and not a date: one day of a series that is not all-day. Bag-only.
    "namezone": "_name_zone",
    # The ATTENDEE addresses the organizer invited (JSON list), so a response is sent FROM the
    # address the invitation named when it is one of the mailbox's own (an alias) -- see
    # meetings.reply_address. Server-internal (underscore), like the recurrence/exceptions JSON.
    "attendees": "_invited",
    # The organizer's display name (ORGANIZER;CN=), so the attendee's copy shows who organized
    # it and not a bare address, and a REPLY names the organizer back.
    "organizername": "OrganizerName",
    # The delegate the first invitation named (ORGANIZER;SENT-BY=): the only SENT-BY a later update
    # of the held copy may use (see _from_organizer). Server-internal.
    "sentby": "_sentby",
    # The reminder the invite carries (VALARM, minutes before the start) and its privacy class
    # (CLASS -> Sensitivity, 0 normal / 1 personal / 2 private / 3 confidential): what the
    # attendee's copy opens with ([MS-OXCICAL] 2.1.3.1.1.20.62 / .4).
    "reminder": "Reminder",
    "sensitivity": "Sensitivity",
    # When the organizer last changed the meeting (DTSTAMP, compact UTC): the second key, after
    # SEQUENCE, of the iTIP ordering ([MS-OXOCAL] 3.1.5.2, RFC 5546 section 2.1.4). Bag-only.
    "dtstamp": "_dtstamp",
    # The busy status the organizer intends the attendee's copy to have once it is accepted
    # (0-4; X-MICROSOFT-CDO-INTENDEDSTATUS, else the organizer's own status, [MS-OXCICAL]
    # 2.1.3.1.1.20.34): EWS ``t:IntendedFreeBusyStatus`` and the BusyStatus an accept sets
    # ([MS-OXOCAL] 3.1.4.8.1). Bag-only.
    "intendedbusy": "IntendedBusyStatus",
    # The online-meeting facts the invitation carries ([MS-OXCICAL] 2.1.3.1.1.20.53 X-MS-OLK-
    # CONFTYPE, .52 CONFCHECK, .55 MWSURL, .56 NETSHOWURL): EWS t:ConferenceType / IsOnlineMeeting /
    # MeetingWorkspaceUrl / NetShowUrl on the request and on the attendee's copy. Bag-only.
    "conftype": "_conference_type",
    "confcheck": "_online_meeting",
    "mwsurl": "_mws_url",
    "netshowurl": "_netshow_url",
}
# Calendar tags carried from a stored meeting request onto the auto-placed
# tentative appointment (same set meetings.appointment_properties carries).
_APPOINTMENT_CARRY = (
    "StartTime",
    "EndTime",
    "Location",
    "UID",
    "OrganizerEmail",
    "OrganizerName",
    "_sentby",
    "AllDayEvent",
    "Sequence",
    "_invited",
    "_tzid",
    "_name_zone",
    "RecurrenceId",
    "Reminder",
    "Sensitivity",
    "_dtstamp",
    "IntendedBusyStatus",
    # The online-meeting facts of the invitation (X-MS-OLK-*, see _REQUEST_TO_CALENDAR).
    "_conference_type",
    "_online_meeting",
    "_mws_url",
    "_netshow_url",
    # Whether the organizer asked for answers (PidTagResponseRequested): the Meeting object is
    # created by copying the request's properties onto it ([MS-OXOCAL] 3.1.4.7.2.2, 2.2.1.36), so
    # a request that asked for none leaves a copy that asks for none (EWS t:IsResponseRequested,
    # EAS calendar:ResponseRequested; MS-OXWSMTGS R737).
    "ResponseRequested",
)


#: PidTagImportance as a stored message carries it (a MAPI long: 0 low, 2 high; the same key as
#: ``IMPORTANCE_KEY`` in :mod:`pyexchangeserver.eas.dataclasses.email`, restated for the layering
#: reason the other keys here are), and :data:`~pyexchangeserver.compose.MSG_IMPORTANCE`, the name
#: EWS reads and writes (``Low`` / ``High``).
_IMPORTANCE_LONG_KEY = "tag:0x0017"
_PT_LONG = 0x3


def _importance_rows(level: str | None, *, message: bool = False) -> list[ItemProperty]:
    """The rows that give a received meeting the importance its invitation states.

    ``level`` is the parsed digit (``0`` low, ``1`` normal, ``2`` high: [MS-OXCICAL]
    2.1.3.1.1.20.17 PRIORITY, X-MICROSOFT-CDO-IMPORTANCE). Normal is stored as nothing, like every
    other message's. The invitation MESSAGE (``message=True``) carries both spellings -- EAS
    ``email:Importance`` reads the long, EWS ``t:Importance`` the name; the calendar copy only the
    name, which is what an EWS client edits ([MS-OXOCAL] 3.1.4.7.2.2 copies the request's
    properties, PidTagImportance among them, onto the Meeting object).
    """
    if level not in ("0", "2"):
        return []
    rows = [_uni(MSG_IMPORTANCE, IMPORTANCE_NAMES[int(level)])]
    if message:
        rows.append(
            ItemProperty(prop_key=_IMPORTANCE_LONG_KEY, prop_type=_PT_LONG, value_text=level)
        )
    return rows


def _copied_importance(request_item: Item) -> list[ItemProperty]:
    """:func:`_importance_rows` for the calendar copy, from the stored invitation (or copy)."""
    name = _prop_value(request_item, MSG_IMPORTANCE)
    return [_uni(MSG_IMPORTANCE, name)] if name in IMPORTANCE_NAMES else []


def _meeting_request_properties(
    request: dict[str, str], parsed: ParsedMessage | None = None
) -> list[ItemProperty]:
    props = [
        ItemProperty(prop_key=f"eas:Calendar:{tag}", prop_type=_PT_UNICODE, value_text=request[src])
        for src, tag in _REQUEST_TO_CALENDAR.items()
        if request.get(src)
    ]
    if parsed is not None:
        props.extend(_calendar_text_properties(request, parsed))
    props.extend(_importance_rows(request.get("importance"), message=True))
    # The guest list (who, called what, in which role): the attendee's calendar copy lists them,
    # so a later MeetingResponse accept can build the same rows (see :func:`guest_recipients`).
    if request.get("guests"):
        props.append(_uni(_GUESTS_KEY, request["guests"]))
    # A UID must exist for correlation (GlobalObjId) and response dedup; a request
    # that omitted it (some third-party senders) gets a stable synthetic one.
    props.append(
        ItemProperty(
            prop_key="eas:Calendar:UID",
            prop_type=_PT_UNICODE,
            value_text=request.get("uid") or uuid4().hex,
        )
    )
    # MeetingStatus bit0 meeting + bit1 not-organizer = 3 (attendee's copy).
    props.append(
        ItemProperty(prop_key="eas:Calendar:MeetingStatus", prop_type=_PT_UNICODE, value_text="3")
    )
    # A REQUEST for ONE occurrence of a series (RECURRENCE-ID, no master VEVENT) says which one
    # (canonical compact UTC, the exception key). An answer to this message answers that
    # occurrence alone -- never the series -- and its REPLY names the occurrence back
    # (meetings.enqueue_reply, RFC 5546 §3.2.3).
    if request.get("recurrenceid"):
        props.append(_uni("eas:Calendar:RecurrenceId", request["recurrenceid"]))
    # The organizer's X-MICROSOFT-DISALLOW-COUNTER (inverse of AllowNewTimeProposal)
    # is stored so the EWS read path can suppress the ProposeNewTime response object.
    if request.get("disallowcounter") == "TRUE":
        props.append(
            ItemProperty(
                prop_key="eas:Calendar:DisallowNewTimeProposal",
                prop_type=_PT_UNICODE,
                value_text="1",
            )
        )
    # A recurring invite: keep the RRULE as the shared Recurrence JSON so a later
    # MeetingResponse materialises a recurring appointment, not a one-off.
    if request.get("rrule"):
        recurrence = from_rrule(request["rrule"])
        if recurrence is not None:
            props.append(
                ItemProperty(
                    prop_key=RECURRENCE_KEY,
                    prop_type=_PT_UNICODE,
                    value_text=recurrence.to_json(),
                )
            )
    # Per-occurrence exceptions ([MS-ASCAL] 2.2.2.20): B3.3 parses RECURRENCE-ID
    # overrides and master EXDATEs into the shared B3.0 JSON shape (already keyed by
    # canonical compact-UTC InstanceId). Stored verbatim so the placement merge (c)
    # keeps them and the EAS serializer (B3.1) emits them back down.
    if request.get("exceptions"):
        props.append(
            ItemProperty(
                prop_key=EXCEPTIONS_KEY,
                prop_type=_PT_UNICODE,
                value_text=request["exceptions"],
            )
        )
        if request.get("versions"):
            props.extend(_versions_said(request).rows())
    return props


#: The occurrences a stored CANCEL of several names, comma-separated. Bag-only.
CANCELLED_DAYS_KEY = "eas:Calendar:_cancelled_days"


def _meeting_cancel_properties(cancel: dict[str, str]) -> list[ItemProperty]:
    """Calendar rows for a meeting cancellation filed from an inbound iMIP CANCEL.

    The same ``_REQUEST_TO_CALENDAR`` projection as :func:`_meeting_request_properties`,
    but with NO synthetic-UID fallback — a fabricated UID would mis-correlate the
    cancellation, so ``deliver`` only takes the CANCEL branch when the VEVENT carries
    a truthy ``uid`` (thus ``cancel["uid"]`` is always present here). MeetingStatus
    7 = meeting | received | cancelled (the attendee's cancelled copy). No
    MeetingMessageType is stored (the serializer's ``"0"`` is fixed).
    """
    props = [
        ItemProperty(prop_key=f"eas:Calendar:{tag}", prop_type=_PT_UNICODE, value_text=cancel[src])
        for src, tag in _REQUEST_TO_CALENDAR.items()
        if cancel.get(src)
    ]
    props.append(
        ItemProperty(prop_key="eas:Calendar:UID", prop_type=_PT_UNICODE, value_text=cancel["uid"])
    )
    props.append(
        ItemProperty(prop_key="eas:Calendar:MeetingStatus", prop_type=_PT_UNICODE, value_text="7")
    )
    # Which occurrence a CANCEL of ONE occurrence names (the first, when it names several), and the
    # pattern of a CANCEL of the whole series: what EWS ``t:RecurrenceId`` / ``t:Recurrence`` and
    # the EAS RecurrenceId / Recurrences of the cancellation message serve.
    if cancel.get("recurrenceid"):
        props.append(_uni("eas:Calendar:RecurrenceId", cancel["recurrenceid"]))
        if cancel.get("recurrenceids"):  # (all of them, for whoever clears the message away)
            props.append(_uni(CANCELLED_DAYS_KEY, cancel["recurrenceids"]))
    elif cancel.get("rrule") and (recurrence := from_rrule(cancel["rrule"])) is not None:
        props.append(_uni(RECURRENCE_KEY, recurrence.to_json()))
    # The cancellation message's own importance ([MS-OXCICAL] 2.1.3.1.1.20.17: PidTagImportance
    # comes from the X-MICROSOFT-CDO-IMPORTANCE / PRIORITY of whatever iCalendar object is
    # imported, a CANCEL included -- Outlook sends its cancellations High).
    props.extend(_importance_rows(cancel.get("importance"), message=True))
    return props


def _meeting_counter_properties(counter: dict[str, str]) -> list[ItemProperty]:
    """Calendar rows for a meeting response filed from an inbound iMIP COUNTER.

    A COUNTER (ProposeNewTime) carries the proposed new times in DTSTART/DTEND;
    they are stored as ProposedStart/ProposedEnd so the EWS MeetingResponse read
    path surfaces t:ProposedStart/t:ProposedEnd, with the UID kept for
    correlation ([MS-OXWSMTGS] §2.2.4.13).
    """
    props: list[ItemProperty] = []
    for src, tag in (
        ("dtstart", "ProposedStart"),
        ("dtend", "ProposedEnd"),
        ("uid", "UID"),
        ("recurrenceid", "RecurrenceId"),
        ("sequence", "Sequence"),
        ("dtstamp", "_dtstamp"),
    ):
        value = counter.get(src)
        if value:
            props.append(
                ItemProperty(
                    prop_key=f"eas:Calendar:{tag}", prop_type=_PT_UNICODE, value_text=value
                )
            )
    props.extend(_importance_rows(counter.get("importance"), message=True))
    return props


def _meeting_reply_properties(reply: MeetingReply) -> list[ItemProperty]:
    """Calendar rows for a meeting response filed from an inbound iMIP REPLY.

    The correlation: the UID (and the RECURRENCE-ID of an occurrence-level answer), so the
    stored response says which meeting it answers ([MS-OXWSMTGS] §2.2.4.10 MeetingMessageType),
    and the importance the REPLY states ([MS-OXCICAL] 2.1.3.1.1.20.17).
    """
    props: list[ItemProperty] = []
    for tag, value in (
        ("UID", reply.uid),
        ("RecurrenceId", reply.recurrence_id),
        # the version of the meeting it answers, and when the attendee answered
        ("Sequence", "" if reply.sequence is None else str(reply.sequence)),
        ("_dtstamp", reply.dtstamp),
    ):
        if value:
            props.append(
                ItemProperty(
                    prop_key=f"eas:Calendar:{tag}", prop_type=_PT_UNICODE, value_text=value
                )
            )
    props.extend(_importance_rows(reply.importance, message=True))
    return props


def _prop_value(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


#: Marks the informational copy of a meeting message a delegate was given
#: (:func:`_fan_out_meeting_message`), not one addressed to their own mailbox. Bag-only.
DELEGATE_COPY_KEY = "eas:Calendar:_delegated"

#: What the invite calls the meeting (SUMMARY), when that is not the mail's Subject: the attendee's
#: calendar copy and every answer to it are titled by it. Bag-only, on the stored request.
_SUMMARY_KEY = "eas:Calendar:_summary"
#: The notes the invite carries (``{"Type": 1|2, "Data": ..., "Plain": ...}``) when they are not the
#: mail's body: DESCRIPTION, or its HTML rendition X-ALT-DESC. Bag-only, on the stored request.
_NOTES_KEY = "eas:Calendar:_notes"
#: The invite's guest list as JSON (``Email`` / ``Name`` / ``Type`` / ``Status``), written to the
#: calendar copy as attendee rows. Bag-only, on the stored request.
_GUESTS_KEY = "eas:Calendar:_guests"

#: The longest title an appointment keeps ([MS-OXCICAL] 2.1.3.1.1.20.24), and the line breaks it
#: is stripped of (one space stands for a run of them).
_MAX_SUBJECT = 255
_LINE_BREAKS = re.compile(r"[\r\n]+")


def _calendar_summary(request: dict[str, str], parsed: ParsedMessage) -> str | None:
    """The title the attendee's copy takes from SUMMARY, or None to keep the mail's Subject.

    [MS-OXCICAL] 2.1.3.1.1.20.24: SUMMARY, stripped of line breaks and cut to 255 characters, is
    the appointment's subject. A mail Subject is something else (Google's is "Invitation: X @ Tue
    Oct 20, 2026 11am (BST) (alice@example.com)"), so it is only the fallback for an invite with no
    SUMMARY. When the Subject spells the SUMMARY the same up to letter case, the Subject's spelling
    stands (the rule a CANCEL's title follows too: [MS-ASCAL] S02_TC05 looks the item up by it).
    """
    # Split and join, not one substitution with blanks around the break: that pattern is quadratic
    # on a long run of blanks (an inbound invite's SUMMARY is the sender's), and holds the GIL.
    pieces = _LINE_BREAKS.split(request.get("summary", ""))
    summary = " ".join(piece.strip(" \t") for piece in pieces)[:_MAX_SUBJECT].strip()
    mail = parsed.subject.strip()
    if not summary or summary == mail or summary.casefold() == mail.casefold():
        return None
    return summary


def _calendar_notes(request: dict[str, str], parsed: ParsedMessage) -> str | None:
    """The notes the attendee's copy takes from the invite (JSON), or None to keep the mail body.

    [MS-OXCICAL] 2.1.3.1.1.20.11 / .27: DESCRIPTION is the appointment's body, X-ALT-DESC
    (``text/html``) its HTML rendition. An Exchange / Outlook invite (PRODID Microsoft) is the
    exception: its MIME body IS the appointment body, richer than the plain DESCRIPTION, so it
    stays unless it is empty. Any other producer's mail body is a notification (Google's invitation
    card with its RSVP links, Apple's one-liner), and an invite with no DESCRIPTION has no notes.
    """
    html = request.get("htmldescription", "")
    text = request.get("description", "").strip()
    if "microsoft" in request.get("prodid", "").lower() and (
        parsed.native_body.strip() or not (html.strip() or text)
    ):
        return None
    if html.strip():
        return json.dumps({"Type": 2, "Data": html, "Plain": text})
    return json.dumps({"Type": 1, "Data": text})


def _calendar_text_properties(request: dict[str, str], parsed: ParsedMessage) -> list[ItemProperty]:
    """The bag rows saying what title and notes the attendee's calendar copy shows (see above)."""
    props: list[ItemProperty] = []
    if (summary := _calendar_summary(request, parsed)) is not None:
        props.append(_uni(_SUMMARY_KEY, summary))
    if (notes := _calendar_notes(request, parsed)) is not None:
        props.append(_uni(_NOTES_KEY, notes))
    return props


@dataclass(frozen=True, slots=True)
class CalendarText:
    """The title and the notes of the calendar copy an invite makes (columns of the item)."""

    subject: str
    native_body_type: int | None
    body: str | None
    body_preview: str | None


def calendar_copy_text(request_item: Item) -> CalendarText:
    """The title and notes the attendee's calendar copy of ``request_item`` shows.

    What the invite said (:func:`_calendar_text_properties`, stored at delivery) when it said
    anything apart from the mail; else the mail's own Subject and body, which is also what a
    request stored before the invite's text was kept, and a calendar copy answering itself, hold.
    """
    subject = _prop_value(request_item, _SUMMARY_KEY) or request_item.subject
    raw = _prop_value(request_item, _NOTES_KEY)
    if raw:
        try:
            notes = json.loads(raw)
        except ValueError:
            notes = None
        if isinstance(notes, dict):
            data = str(notes.get("Data") or "")
            shown = ParsedMessage()
            if notes.get("Type") == 2:
                shown.set_body(str(notes.get("Plain") or "") or None, data)
            else:
                shown.set_body(data, None)
            return CalendarText(
                subject, shown.native_body_type, shown.native_body, shown.body_preview
            )
    return CalendarText(
        subject, request_item.native_body_type, request_item.body, request_item.body_preview
    )


def calendar_copy_subject(request_item: Item) -> str:
    """The title of the calendar copy an invite makes: :func:`calendar_copy_text`'s subject, which
    needs none of the notes. A REPLY or a COUNTER names the meeting by its title and reads nothing
    else of the text (the notes of an invite may be megabytes)."""
    return _prop_value(request_item, _SUMMARY_KEY) or request_item.subject


def _own_addresses(mailbox: Mailbox) -> frozenset[str]:
    """Every address of ``mailbox``'s owner, lower-cased (see ``meetings.own_addresses``)."""
    owner = mailbox.owner
    return frozenset(
        address.strip().lower()
        for address in (owner.primary_address, *(alias.address for alias in owner.addresses))
        if address and address.strip()
    )


def _guest_rows(request_item: Item) -> list[dict[str, object]]:
    """The invite's guest list as stored on the request, never raising."""
    raw = _prop_value(request_item, _GUESTS_KEY)
    try:
        loaded = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [row for row in loaded if isinstance(row, dict)] if isinstance(loaded, list) else []


def guest_recipients(request_item: Item, mailbox: Mailbox) -> list[Recipient]:
    """The attendee rows of the calendar copy of ``request_item``: every guest the invite names.

    [MS-OXCICAL] 2.1.3.1.1.20.2: each ATTENDEE becomes a recipient called by its CN, required /
    optional / resource by ROLE and CUTYPE, with what it has answered (PARTSTAT) as its status. The
    mailbox owner's own row carries no status: their answer is the copy's ResponseType. Both
    protocols serve these rows (EWS ``RequiredAttendees`` etc., EAS ``calendar:Attendees``).
    """
    own = _own_addresses(mailbox)
    rows: list[Recipient] = []
    for row in _guest_rows(request_item):
        address = str(row.get("Email") or "").strip()
        if not address:
            continue
        kind, status = row.get("Type"), row.get("Status")
        rows.append(
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=address,
                display_name=str(row.get("Name") or ""),
                attendee_type=kind if isinstance(kind, int) else 1,
                attendee_status=status
                if isinstance(status, int) and address.lower() not in own
                else None,
            )
        )
    return rows


def _cal_prop(item: Item, tag: str) -> str | None:
    return _prop_value(item, f"eas:Calendar:{tag}")


def first_day_of(item: Item) -> date | None:
    """The day a meeting's copy starts on by its own clock: what a repeat rule is read with."""
    all_day = _cal_prop(item, "AllDayEvent") == "1"
    start, zone = _cal_prop(item, "StartTime"), _cal_prop(item, "Timezone")
    return starting_date(start, zone, all_day=all_day)


def _sequence_of(item: Item) -> int:
    """The stored iMIP SEQUENCE (0 when absent or garbage) -- see ``meetings._sequence``."""
    text = (_cal_prop(item, "Sequence") or "").strip()
    return int(text) if text.isdigit() else 0


def _meeting_status(item: Item) -> int:
    text = (_cal_prop(item, "MeetingStatus") or "").strip()
    return int(text) if text.isdigit() else 0


_COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")


def _stamp_of(item: Item) -> str:
    """The organizer's DTSTAMP the stored copy / message stands at (compact UTC; ``""`` if none)."""
    text = _cal_prop(item, "_dtstamp") or ""
    return text if _COMPACT_UTC.fullmatch(text) else ""


def _is_outdated(sequence: int, stamp: str, held_sequence: int, held_stamp: str) -> bool:
    """Whether a REQUEST / CANCEL at (``sequence``, ``stamp``) is older than the copy's version.

    The organizer's own order of its versions ([MS-OXOCAL] 3.1.5.2, RFC 5546 section 2.1.4): a lower
    SEQUENCE, or the same SEQUENCE and an earlier DTSTAMP (the owner's last critical change). A
    stamp that either side does not carry decides nothing, and equal versions are not outdated:
    a re-send is the same version again, not an old one.
    """
    if sequence != held_sequence:
        return sequence < held_sequence
    return bool(stamp and held_stamp and stamp < held_stamp)


def _is_newer(sequence: int, stamp: str, held_sequence: int, held_stamp: str) -> bool:
    """Whether (``sequence``, ``stamp``) is later than the held version ([MS-OXOCAL] 3.1.5.3)."""
    if sequence != held_sequence:
        return sequence > held_sequence
    return bool(stamp and held_stamp and stamp > held_stamp)


def _merged_stamp(held_sequence: int, held_stamp: str, sequence: int, stamp: str) -> str:
    """The DTSTAMP a copy stands at after a message at (``sequence``, ``stamp``) was applied."""
    if sequence > held_sequence:
        return stamp
    if sequence == held_sequence:
        return max(stamp, held_stamp)
    return held_stamp


def _message_handle(parsed: ParsedMessage) -> str:
    """A short stable handle for a message in a log line: a hash of its Message-ID, never the
    Subject, a display name or any body text (the admin Logs panel prints the journal). A message
    with no Message-ID has nothing to hash, and the line says so."""
    if not parsed.internet_message_id:
        return "(no Message-ID)"
    return hashlib.sha256(parsed.internet_message_id.encode("utf-8", "replace")).hexdigest()[:12]


def _one_line(text: str) -> str:
    """``text`` with line breaks (and whitespace runs) folded to single spaces, for a log line."""
    return " ".join(text.split())


def _uni(key: str, value: str) -> ItemProperty:
    return ItemProperty(prop_key=key, prop_type=_PT_UNICODE, value_text=value)


def _set_prop_by_key(item: Item, key: str, value: str) -> None:
    """Set (updating in place, else appending) an item property by its full key."""
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    item.properties.append(_uni(key, value))


def _load_exceptions_json(raw: str | None) -> dict[str, object]:
    """Parse an ``EXCEPTIONS_KEY`` JSON blob to a dict, never raising.

    A corrupt or non-object row logs a warning and reads as no exceptions — post-B3
    this load runs on every meeting redelivery/merge, and a raise would 500-loop the
    device (the B3.0/B3.1 robustness mandate: a corrupt row must never raise).
    """
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("ignoring corrupt %s during meeting delivery merge", EXCEPTIONS_KEY)
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _merge_exceptions(stored_raw: str | None, inbound_raw: str | None) -> dict[str, object]:
    """``existing | inbound`` exception entries, inbound winning per canonical InstanceId.

    Both sides are already keyed by the canonical compact-UTC InstanceId — inbound by
    B3.3's ``_normalize_dt``, stored by the EAS ``_update_occurrence`` canonicalization
    — so a plain per-key overwrite honours the "inbound wins per canonical InstanceId"
    rule (the EAS serializer re-canonicalizes any legacy dotted key at read time).
    """
    merged = _load_exceptions_json(stored_raw)
    merged.update(_load_exceptions_json(inbound_raw))
    return merged


def restated_exceptions(stored_raw: str | None, inbound_raw: str | None) -> dict[str, object]:
    """The exceptions after a full REQUEST that RESTATES the series' occurrence edits.

    The organizer's series-level REQUEST carries a ``RECURRENCE-ID`` VEVENT for every edited
    occurrence and an ``EXDATE`` for every removed one (RFC 5546 §3.2.2), on every update, so
    most of what arrives is what the copy already holds. Inbound still wins per canonical
    InstanceId (:func:`_merge_exceptions`) -- except that the attendee's own answer to an
    occurrence (``ResponseType`` / ``BusyStatus``, see :data:`_ANSWER_TAGS`) is theirs and stays
    with an occurrence the restated override does not MOVE. Only a moved occurrence voids the
    answer to it, as only a moved meeting voids the answer to the series.
    """
    merged = _merge_exceptions(stored_raw, inbound_raw)
    stored = _load_exceptions_json(stored_raw)
    for key, restated in _load_exceptions_json(inbound_raw).items():
        had = stored.get(key)
        if not (isinstance(restated, dict) and isinstance(had, dict)):
            continue
        entry, held = cast("dict[str, object]", restated), cast("dict[str, object]", had)
        if entry.get("Deleted") or held.get("Deleted"):
            continue
        if (held.get("StartTime"), held.get("EndTime")) != (
            entry.get("StartTime"),
            entry.get("EndTime"),
        ):
            continue  # the occurrence moved: they have to answer it again
        answers = {tag: held[tag] for tag in _ANSWER_TAGS if tag in held}
        if answers:
            merged[key] = {**entry, **answers}
    return merged


def _now_compact() -> str:
    """Current UTC in the EAS compact dateTime (yyyyMMddTHHmmssZ) — see meetings.py."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _utc_blob() -> str:
    """The all-zero UTC TIME_ZONE_INFORMATION blob (172 bytes) — see meetings.py."""
    return base64.b64encode(b"\x00" * 172).decode("ascii")


def _tentative_appointment_properties(request_item: Item) -> list[ItemProperty]:
    """Calendar rows for the tentative appointment an inbound invite auto-places.

    Mirrors :func:`meetings.appointment_properties` but for the pre-RSVP state:
    MeetingStatus 3 (meeting, attendee copy), BusyStatus 1 (Tentative) -- unless the organizer
    intends the meeting to be Free, which it then is ([MS-OXOCAL] 3.1.4.7.2.2 / 3.1.4.7.4.2: "set
    PidLidBusyStatus to olTentative, unless the value of PidLidIntendedBusyStatus is olFree, in
    which case it MUST be set to olFree"; the answered copy follows the same rule,
    :func:`meetings._answered_busy_status`) -- and ResponseType 5 (NotResponded) so a later
    Accept/Tentative visibly changes it.
    """
    props = [
        _uni(f"eas:Calendar:{tag}", value)
        for tag in _APPOINTMENT_CARRY
        if (value := _cal_prop(request_item, tag)) is not None
    ]
    recurrence = _prop_value(request_item, RECURRENCE_KEY)
    if recurrence is not None:
        props.append(_uni(RECURRENCE_KEY, recurrence))
    # Carry per-occurrence exceptions exactly like the recurrence carry, so an invite
    # that already bundled a RECURRENCE-ID override (B3.3) auto-places with the
    # exception; the placement merge (c) then reconciles it with any stored one.
    exceptions = _prop_value(request_item, EXCEPTIONS_KEY)
    if exceptions is not None:
        props.append(_uni(EXCEPTIONS_KEY, exceptions))
    props.extend(spoken_of(request_item))
    props.extend(_copied_importance(request_item))
    props.append(_uni("eas:Calendar:MeetingStatus", "3"))
    intended_free = (_cal_prop(request_item, "IntendedBusyStatus") or "").strip() == "0"
    props.append(_uni("eas:Calendar:BusyStatus", "0" if intended_free else "1"))
    props.append(_uni("eas:Calendar:ResponseType", "5"))
    props.append(_uni("eas:Calendar:DtStamp", _now_compact()))
    if _cal_prop(request_item, "Sensitivity") is None:  # the invite's CLASS, else normal
        props.append(_uni("eas:Calendar:Sensitivity", "0"))
    all_day = _cal_prop(request_item, "AllDayEvent")
    if all_day is None:
        props.append(_uni("eas:Calendar:AllDayEvent", "0"))
    if all_day != "1":
        # The invite's own zone when it named one (so the client expands a recurring
        # series in that zone and keeps its wall-clock time across DST); else UTC.
        props.append(
            _uni("eas:Calendar:Timezone", _cal_prop(request_item, "Timezone") or _utc_blob())
        )
    return props


def repeats(item: Item) -> bool:
    """Whether a calendar copy is a series."""
    return bool(_prop_value(item, RECURRENCE_KEY))


def _is_cancelled(item: Item) -> bool:
    return bool(_meeting_status(item) & _CANCELLED_BIT)


def orphan_instance(item: Item) -> str | None:
    """The day a calendar copy stands for when it is ONE day of somebody's series and the calendar
    does not hold the series: its canonical InstanceId. None for every other item.

    An "orphan instance" ([MS-OXOCAL] 1.1). Somebody invited to single days of a series ("this
    event only") has an item for each, all with the UID of the series ([MS-ASEMAIL] 3.1.4.7: "in the
    case that a user has been invited to multiple orphan instances, multiple calendar items will
    exist with the same unique identifier"), and the day is what tells them apart.
    """
    named = _cal_prop(item, "RecurrenceId")
    if not named or repeats(item) or parse_instant(named) is None:
        return None  # (a name that is no instant says nothing of a day)
    return canonical_instance_id(named)


def meetings_by_uid(session: Session, calendar: Folder, uid: str) -> list[Item]:
    """Every MEETING item of the calendar with this iMIP UID, oldest first: usually one, several
    where the owner was invited to single days of a series (:func:`orphan_instance`)."""
    rows = session.scalars(
        select(Item)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .where(
            Item.folder_id == calendar.id,
            Item.message_class.like("IPM.Appointment%"),
            ItemProperty.prop_key == "eas:Calendar:UID",
            ItemProperty.value_text == uid,
        )
        .order_by(Item.id)
    ).all()
    return [row for row in rows if _meeting_status(row) & _MEETING_BIT]


@dataclass(frozen=True, slots=True)
class DayName:
    """How a message names the day of a series it is about, and what it says to read the name by."""

    #: Its original start (canonical InstanceId): in a series of all-day events a date.
    instance: str
    #: The EAS TimeZone blob the message carries (of an all-day event: that its name is written
    #: in); None, or UTC: it does not say.
    zone: str | None = None
    #: Whether the message is about an all-day event.
    all_day: bool = False

    @classmethod
    def of(cls, item: Item) -> DayName | None:
        """The day a stored message, or a calendar copy, is about; None for one that names none,
        or names it by what is no time."""
        zone = _cal_prop(item, "_name_zone") or _cal_prop(item, "Timezone")
        return cls._read(
            _cal_prop(item, "RecurrenceId"), zone, _cal_prop(item, "AllDayEvent") == "1"
        )

    @classmethod
    def in_event(cls, event: Mapping[str, str]) -> DayName | None:
        """The day a parsed VEVENT is about (:meth:`of`)."""
        zone = event.get("namezone") or event.get("timezone")
        return cls._read(event.get("recurrenceid"), zone, event.get("allday") == "1")

    @classmethod
    def _read(cls, named: str | None, zone: str | None, all_day: bool) -> DayName | None:
        if not named or parse_instant(named) is None:
            return None
        return cls(canonical_instance_id(named), zone, all_day)

    def is_of_the_day_of(self, copy: Item) -> bool:
        """Whether this names the day that ``copy``, a single day held by itself, is, by another
        hour: the date is the same.

        The date is all Exchange knows such a day by ([MS-OXOCAL] 2.2.1.27, [MS-OXCICAL]
        2.1.3.1.1.20.26: that of the RECURRENCE-ID "in its local time zone"), and it has to be known
        by that when the organizer moves the whole series to another hour, or makes it one of
        all-day events: every day is then named anew.

        An organizer who writes in UTC does not say by which clock the dates are: 00:30 and 23:30 of
        one date are two evenings in America. Then the two are of one day when less than half a day
        apart.
        """
        held = DayName.of(copy)
        if held is None:
            return False
        first, second = held._date(self.zone), self._date(held.zone)
        if first is not None and second is not None:
            return first == second
        at, named = parse_instant(held.instance), parse_instant(self.instance)
        if at is None or named is None:  # pragma: no cover - neither is a name then
            return False
        if first is not None or second is not None:  # a date, and an hour of who knows where
            return at.date() == named.date()
        return abs(at - named) < timedelta(hours=12)

    def _date(self, other_zone: str | None) -> date | None:
        """The date this names, by its own clock or else by that of ``other_zone``; None when
        neither is known."""
        if self.all_day and self.instance.endswith("T000000Z"):
            return starting_date(self.instance, None, all_day=True)
        zone = next((z for z in (self.zone, other_zone) if z and z != _utc_blob()), None)
        return starting_date(self.instance, zone, all_day=False) if zone else None


def meeting_by_uid(
    session: Session,
    calendar: Folder,
    uid: str | None,
    *,
    day: DayName | None = None,
    organized: bool = False,
) -> Item | None:
    """The calendar's copy of the MEETING with this iMIP UID, or None.

    Only a meeting item answers: one with the MeetingStatus meeting bit ([MS-ASCAL] 2.2.2.29) --
    the attendee's copy this server placed from the invitation (the received bit too), or the
    organizer's own meeting. A user-authored appointment that happens to share the UID (a plain
    event, MeetingStatus 0: an invitation's .ics imported by hand, say) is never "the copy": an
    answer, an update or a cancellation of the meeting must not rewrite, cancel or delete it, and
    a meeting message about the UID is placed beside it instead. Where both kinds exist the
    attendee's copy is the one a message from the organizer is about; ``organized=True`` asks for
    the mailbox's own meeting alone, which is what an attendee's REPLY is about.

    ``day`` is the day of a series a message names, None for one about the meeting as a whole,
    which has no copy where only single days are held (:func:`_received_copy` says which copy a day
    has).

    Shared by the tentative-placement idempotency check, the inbound-CANCEL mark and every
    answer. Lives here, below :mod:`.meetings` (which re-exports it as ``existing_appointment``),
    because that module imports this one.
    """
    if not uid:
        return None
    meetings = meetings_by_uid(session, calendar, uid)
    own = next((row for row in meetings if not _meeting_status(row) & _RECEIVED_BIT), None)
    if organized:
        return own
    about = _received_copy(meetings, day)
    return about if about is not None else own


def _received_copy(meetings: Sequence[Item], day: DayName | None) -> Item | None:
    """The copy, among the ``meetings`` of one UID, that a message from the organizer about ``day``
    is about (None: about the meeting as a whole).

    The series is the copy of a message about one of its days, an exception of it. Where the
    calendar holds no series, the item of that very day is (:func:`orphan_instance`): what is said
    of 10 August is not about 3 August because both are days of one series ([MS-ASEMAIL] 3.1.4.7;
    [MS-OXOCAL] 4.2.2.7: the series is searched for first, then the orphan instance). The day may
    have another name by now (:meth:`DayName.is_of_the_day_of`).

    A cancelled series is still on the calendar until its owner removes it. A day held beside it
    was invited to since, and comes first. A meeting that does not repeat is the copy of a message
    about a day only when it takes place at that very time.
    """
    received = [row for row in meetings if _meeting_status(row) & _RECEIVED_BIT]
    whole = [row for row in received if orphan_instance(row) is None]
    if day is None:
        return whole[0] if whole else None
    series = next((row for row in whole if repeats(row)), None)
    if series is not None and not _is_cancelled(series):
        return series
    single = [row for row in received if orphan_instance(row) is not None]
    for row in single:
        if orphan_instance(row) == day.instance:
            return row
    renamed = [row for row in single if day.is_of_the_day_of(row)]
    if len(renamed) == 1:
        return renamed[0]
    if series is not None:
        return series
    return next((row for row in whole if _cal_prop(row, "StartTime") == day.instance), None)


def copy_about(session: Session, calendar: Folder, message: Item) -> Item | None:
    """The calendar's copy of the meeting ``message`` is about, by its UID and the day it names
    (:func:`meeting_by_uid`), None for one it does not hold.

    An answer may be given on an event of the calendar itself, which is then the copy, whatever
    else has its UID. And a series that was cancelled for its guest is no copy of an invitation to
    one of its days that was sent afterwards: they need not come every week, but on that day.
    """
    if message.folder_id == calendar.id and message.message_class.startswith("IPM.Appointment"):
        return message
    uid, day = _cal_prop(message, "UID"), DayName.of(message)
    held = meeting_by_uid(session, calendar, uid, day=day)
    return None if held is not None and _anew_since(message, held) else held


def _anew_since(message: Item, held: Item) -> bool:
    """Whether ``message`` is about one day of the series ``held`` and was sent after somebody else
    cancelled that series for its owner, or along with it (see :func:`copy_about`)."""
    if DayName.of(message) is None or not repeats(held) or not _is_cancelled(held):
        return False
    return bool(_meeting_status(held) & _RECEIVED_BIT) and not _said_later(held, message)


def _derive_meeting_message_type(
    session: Session, mailbox: Mailbox, request: dict[str, str]
) -> str:
    """MeetingMessageType ([MS-ASEMAIL] 2.2.2.47) for a delivered iMIP REQUEST.

    ``"1"`` (initial request) when this invite's UID is not on the mailbox's calendar yet, or it
    has no UID to correlate by. Otherwise it is an update, and which one is [MS-OXOCAL] 3.1.4.7.3.1:
    ``"2"`` (full update) when the user has not answered the meeting yet, or the update changes it
    significantly -- its time, its recurrence, a guest added, a cancelled meeting taken up again --
    and ``"3"`` (informational update, "a change that does not require attendees to respond
    again, such as additional agenda details") when the meeting is answered and nothing like that
    changed. A request for ONE occurrence is judged against that occurrence: its own answer and
    where the series puts it now. Values 4 (outdated: told when the message is read, as it
    depends on what arrives after it), 5 and 6 (delegation) are not derived here.

    MUST be derived BEFORE :func:`_place_tentative_appointment` places or refreshes the
    appointment, or every invite would self-match its own placed copy and read as an update. Only
    ever called for genuine inbound delivery (``into_inbox``) -- the organizer's Sent copy must not
    self-match its own calendar.
    """
    uid = request.get("uid")
    if not uid:
        return "1"
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return "1"
    existing = meeting_by_uid(session, calendar, uid, day=DayName.in_event(request))
    if existing is None:
        return "1"
    return "2" if _update_needs_an_answer(existing, request) else "3"


def _update_needs_an_answer(existing: Item, request: dict[str, str]) -> bool:
    """Whether an update to the meeting on ``existing`` is a FULL update (see
    :func:`_derive_meeting_message_type`) rather than an informational one."""
    status = _meeting_status(existing)
    if status & _MEETING_BIT and not status & _RECEIVED_BIT:
        return True  # (the organizer's own meeting: a reflected copy, never applied)
    if status & _CANCELLED_BIT:
        return True  # a cancelled meeting taken up again
    # lazy: occurrences imports this module
    from .occurrences import UNPLACEABLE, series_of

    series = series_of(existing)
    instance = request.get("recurrenceid")
    entry: dict[str, object] = {}
    if instance and series is not None:
        raw = series.exceptions.get(instance)
        entry = dict(raw) if raw is not None else {}
    answer = str(entry.get("ResponseType") or _cal_prop(existing, "ResponseType") or "").strip()
    if answer not in ("2", "3", "4"):  # not answered: tentative / accepted / declined are answers
        return True
    # a guest added
    held = {r.email_address.strip().lower() for r in existing.recipients}
    try:
        loaded = json.loads(request.get("guests") or "[]")
    except ValueError:
        loaded = []
    named = {str(g.get("Email") or "").strip().lower() for g in loaded if isinstance(g, dict)} - {
        ""
    }
    if named - held:
        return True
    # a significant change: where it is, or how it repeats
    if instance and series is not None:
        try:
            view = series.occurrence_at(parse_instant(instance) or series.start)
        except UNPLACEABLE:  # it ends past the calendar's last instant
            return True
        moved_from = (_compact_of(view.start), _compact_of(view.end))
        return moved_from != (
            request.get("dtstart"),
            request.get("dtend") or request.get("dtstart"),
        )
    if (_cal_prop(existing, "AllDayEvent") == "1") != (request.get("allday") == "1"):
        return True
    if request.get("dtstart") != _cal_prop(existing, "StartTime"):
        return True
    if request.get("dtend") and request.get("dtend") != _cal_prop(existing, "EndTime"):
        return True
    inbound = from_rrule(request["rrule"]) if request.get("rrule") else None
    return not recurrences_equal(
        _prop_value(existing, RECURRENCE_KEY),
        inbound.to_json() if inbound is not None else None,
        starting=first_day_of(existing),
    )


def _compact_of(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _retitle_cancelled(
    existing: Item, cancel_item: Item, summary: str, *, already_cancelled: bool
) -> bool:
    """Give the attendee's calendar copy its cancelled title; whether the subject changed.

    The rule is :func:`~pyexchangeserver.content.imip.cancelled_meeting_title`. ``summary`` is the
    CANCEL VEVENT's SUMMARY; the cancel mail's own subject (``cancel_item``) stays what it was in
    the Inbox and is consulted only for the spelling of a SUMMARY it matches up to case.
    """
    title = cancelled_meeting_title(
        existing.subject or "",
        summary,
        cancel_item.subject or "",
        already_cancelled=already_cancelled,
    )
    if title == existing.subject:
        return False
    existing.subject = title
    return True


def _mark_appointment_cancelled(
    session: Session, mailbox: Mailbox, cancel_item: Item, summary: str = ""
) -> None:
    """Mark the mailbox's calendar copy of the meeting cancelled for an inbound CANCEL of the whole
    of it: the series or the one meeting, and every single day of it the owner was invited to
    (:func:`orphan_instance`), which go with the series they are days of.

    ONLY attendee/room copies (the received bit is set). An inbound CANCEL must never touch a
    meeting this mailbox ORGANIZES (status 1/5): a self-addressed, bounce-embedded, or
    spoofed CANCEL matching an organizer meeting would otherwise silently kill a
    live meeting with no fan-out. The room case is covered by the same received-bit
    check (a booked room copy is MeetingStatus 3); marking cancelled frees the slot
    (``meetings._room_has_conflict`` skips the cancelled bit). A missing UID or no matching
    appointment is a no-op (the email is still filed).
    """
    uid = _cal_prop(cancel_item, "UID")
    if not uid:
        return
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return
    for held in meetings_by_uid(session, calendar, uid):
        if not _meeting_status(held) & _RECEIVED_BIT:
            continue  # organizer's own meeting -- never cancel it from an inbound message
        with_its_series = orphan_instance(held) is not None
        _cancel_copy(session, held, cancel_item, summary, with_its_series=with_its_series)


def _said_later(message: Item, other: Item) -> bool:
    """Whether the organizer sent ``message`` after what ``other`` stands at, where one of the two
    is about a series and the other about a single day of it.

    By their DTSTAMPs: the two may be counted apart (the SEQUENCE belongs to one calendar component,
    RFC 5546 section 2.1.4), so that a day which was changed more often than its series says
    nothing against a later cancellation of them all. By the SEQUENCE where a stamp is missing or
    both are of one second.
    """
    stamp, held_stamp = _stamp_of(message), _stamp_of(other)
    if stamp and held_stamp and stamp != held_stamp:
        return stamp > held_stamp
    return _sequence_of(message) > _sequence_of(other)


def _cancel_copy(
    session: Session,
    existing: Item,
    cancel_item: Item,
    summary: str,
    *,
    with_its_series: bool = False,
) -> bool:
    """Mark one attendee copy cancelled; whether that changed it.

    ``MeetingStatus |= 4`` (attendee copy 3 -> 7) and the cancelled title ("Canceled: X",
    :func:`_retitle_cancelled`; ``summary`` is the CANCEL's SUMMARY), so the change syncs. Mark,
    never delete -- real Exchange leaves the cancelled meeting for the user's own removal. A
    repeated CANCEL that changes nothing (status, SEQUENCE and title already hold) writes nothing,
    and nor does one that is older than the copy.

    ``with_its_series``: the copy is a single day and the CANCEL is of the series. The day keeps
    its own SEQUENCE, by which the organizer goes on counting its versions, and takes the time the
    CANCEL was sent (:func:`_said_later`).
    """
    status = _meeting_status(existing)
    held_sequence, held_stamp = _sequence_of(existing), _stamp_of(existing)
    sequence, stamp = _sequence_of(cancel_item), _stamp_of(cancel_item)
    if with_its_series:
        outdated = _said_later(existing, cancel_item)
        stands_at = held_sequence, max(held_stamp, stamp)
    else:
        outdated = _is_outdated(sequence, stamp, held_sequence, held_stamp)
        merged = _merged_stamp(held_sequence, held_stamp, sequence, stamp)
        stands_at = max(held_sequence, sequence), merged
    if outdated:
        # A cancellation of an older version than the copy holds ([MS-OXOCAL] 3.1.4.9.2.1: the
        # Meeting object is not updated; RFC 5546 section 2.1.4): the mail is filed, the copy stays.
        logger.info(
            "iMIP: an outdated CANCEL (SEQUENCE %d < %d) was filed, not applied",
            sequence,
            held_sequence,
        )
        return False
    changed = _retitle_cancelled(
        existing, cancel_item, summary, already_cancelled=bool(status & _CANCELLED_BIT)
    )
    # The copy now stands at the cancellation's version, so a REQUEST that crossed it in the mail
    # (an older version of the meeting) cannot bring it back -- see :func:`_leaves_as_it_is`.
    marks = [
        ("eas:Calendar:MeetingStatus", str(status | _CANCELLED_BIT)),
        ("eas:Calendar:Sequence", str(stands_at[0])),
    ]
    if stands_at[1]:
        marks.append(("eas:Calendar:_dtstamp", stands_at[1]))
    for key, value in marks:
        if _prop_value(existing, key) != value:
            _set_prop_by_key(existing, key, value)
            changed = True
    if changed:
        update_item(session, existing)  # bumps change_number so the mark syncs
    return changed


def _leaves_as_it_is(held: Item, request_item: Item) -> bool:
    """Whether a REQUEST changes nothing on the copy ``held`` because it is too old: older than the
    version the copy stands at ([MS-OXOCAL] 3.1.5.2), or no newer than its cancellation, which only
    a NEWER version takes back (3.1.5.3: the same version as the cancellation is a duplicate of the
    request that was cancelled).

    A single day may have been cancelled with its series, whose SEQUENCE is another count: a
    REQUEST that was sent before that cancellation is none after it, whatever its SEQUENCE.
    """
    sequence, stamp = _sequence_of(request_item), _stamp_of(request_item)
    held_sequence, held_stamp = _sequence_of(held), _stamp_of(held)
    if _is_outdated(sequence, stamp, held_sequence, held_stamp):
        return True
    if not _is_cancelled(held):
        return False
    if not _is_newer(sequence, stamp, held_sequence, held_stamp):
        return True
    return orphan_instance(held) is not None and bool(stamp and held_stamp and stamp < held_stamp)


def _time_changed(existing: Item, request_item: Item) -> bool:
    """Whether a re-sent invitation moves the meeting: its start, end, all-day flag or recurrence.

    This is the line Exchange draws between an update the attendee must look at again (the
    time or the pattern changed -> their answer is void) and one they need not (a new
    location or notes -> their answer stands). The zone of a RECURRING series counts too: it
    fixes the wall-clock time of every occurrence.
    """
    if _cal_prop(existing, "StartTime") != _cal_prop(request_item, "StartTime"):
        return True
    if _cal_prop(existing, "EndTime") != _cal_prop(request_item, "EndTime"):
        return True
    if (_cal_prop(existing, "AllDayEvent") == "1") != (
        _cal_prop(request_item, "AllDayEvent") == "1"
    ):
        return True
    stored, inbound = (
        _prop_value(existing, RECURRENCE_KEY),
        _prop_value(request_item, RECURRENCE_KEY),
    )
    if not recurrences_equal(stored, inbound, starting=first_day_of(existing)):
        return True
    if inbound is None or _cal_prop(request_item, "AllDayEvent") == "1":
        return False
    return (_cal_prop(existing, "Timezone") or _utc_blob()) != (
        _cal_prop(request_item, "Timezone") or _utc_blob()
    )


#: The attendee's own answer on their calendar copy: an update that does not move the meeting
#: leaves these as they are (see :func:`_place_tentative_appointment`).
_ANSWER_TAGS = ("ResponseType", "BusyStatus")
#: When the attendee answered ([MS-ASCAL] 2.2.2.2); kept or dropped together with the answer.
_REPLY_TIME_KEY = "eas:Calendar:AppointmentReplyTime"

#: Calendar properties the ATTENDEE owns on their copy -- the invitation never writes them -- so
#: an updated REQUEST that rebuilds the copy leaves them as they were: the reminder they set
#: (EAS ``Reminder``, which backs EWS ``ReminderIsSet`` / ``ReminderMinutesBeforeStart``). Their
#: categories live outside the ``eas:Calendar:`` namespace the rebuild clears (``CATEGORIES_KEY``),
#: so they were never at risk. Mirrors ``meetings.USER_OWNED_CALENDAR_TAGS``.
_USER_OWNED_TAGS = ("Reminder",)


def _cancel_occurrences(
    session: Session,
    mailbox: Mailbox,
    cancel_item: Item,
    titles: Mapping[str, str],
) -> Item | None:
    """Record an inbound CANCEL of ONE or a few occurrences as Deleted exceptions on the series.

    RFC 5546 §3.2.5: a CANCEL carrying RECURRENCE-ID cancels just those instances and leaves the
    rest of the series. They are recorded exactly as an EAS occurrence Delete records them
    (``{canonical InstanceId: {"Deleted": true}}`` under ``EXCEPTIONS_KEY``; an edited occurrence
    that is then cancelled becomes Deleted), so the phone's ``calendar:Exceptions`` stream and the
    Mac's ``t:DeletedOccurrences`` both lose them. The attendee's copy only: a meeting this
    mailbox organizes (no received bit) never changes on an inbound message, a copy already
    cancelled has nothing left to remove, and a UID or occurrence we do not hold is a no-op.
    A day the owner was invited to by itself, without the series, is an item of its own
    (:func:`orphan_instance`): the one that IS the named occurrence is cancelled whole, wherever
    the organizer had moved it, and the other days are not touched. ``titles`` are the occurrences
    the CANCEL names, by their InstanceIds, with the SUMMARY it gives each.
    """
    uid = _cal_prop(cancel_item, "UID")
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if not uid or calendar is None:
        return None
    existing = meeting_by_uid(session, calendar, uid)
    if existing is None or not repeats(existing) or _is_cancelled(existing):
        meetings = meetings_by_uid(session, calendar, uid)
        last = None
        zone = _cal_prop(cancel_item, "_name_zone") or _cal_prop(cancel_item, "Timezone")
        all_day = _cal_prop(cancel_item, "AllDayEvent") == "1"
        for instance_id, title in titles.items():
            day = _received_copy(meetings, DayName(instance_id, zone, all_day))
            if day is not None and not repeats(day):
                last = day if _cancel_copy(session, day, cancel_item, title) else last
        return last
    if not _meeting_status(existing) & _RECEIVED_BIT:
        return None
    sequence, stamp = _sequence_of(cancel_item), _stamp_of(cancel_item)
    exceptions = _load_exceptions_json(_prop_value(existing, EXCEPTIONS_KEY))
    gone: dict[str, object] = {"Deleted": True}
    marks = _InstanceMarks.of(existing)
    newer = [i for i in titles if not marks.outdated(i, sequence, stamp, arrives=True)]
    # The occurrence now stands at the cancellation's version: an older edit of it that arrives
    # late, or is answered, must not bring it back, even if its guest had taken it off already.
    for instance_id in newer:
        marks.note(instance_id, sequence, stamp)
    marks.write(existing)
    fresh = [i for i in newer if exceptions.get(i) != gone]
    if not fresh:
        return None  # a duplicate CANCEL, or an older version of the occurrence: nothing new
    for instance_id in fresh:
        exceptions[instance_id] = dict(gone)
    _set_prop_by_key(existing, EXCEPTIONS_KEY, json.dumps(exceptions))
    return update_item(session, existing)  # bumps change_number so both protocols re-sync it


#: Per-occurrence SEQUENCE JSON property: canonical InstanceId -> the SEQUENCE of the latest VEVENT
#: about that one occurrence (in a one-occurrence REQUEST, in the CANCEL that removed it, or beside
#: the series in the invitation to all of it). Bag-only (never on a wire schema), like ``_invited``.
INSTANCE_SEQUENCE_KEY = "eas:Calendar:_instance_seq"
#: ...and the DTSTAMP of that VEVENT (canonical InstanceId -> compact UTC): the second key of the
#: order of one occurrence's versions. Without a SEQUENCE beside it, that of the series, whose
#: invitation says that the occurrence is off (an EXDATE).
INSTANCE_STAMP_KEY = "eas:Calendar:_instance_stamp"


def _load_marks(raw: str | None) -> dict[str, object]:
    """A bag-only JSON object (InstanceId -> mark), never raising: garbage reads as empty."""
    try:
        loaded = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


@dataclass(slots=True)
class _InstanceMarks:
    """The version (SEQUENCE, DTSTAMP) each occurrence of a series copy last stood at.

    An occurrence that was ever changed is a calendar component of its own, with a SEQUENCE and a
    DTSTAMP of its own (RFC 5546 section 2.1.4), be it mailed by itself or beside the series. So the
    answer to it needs its own record, and so does the order of two messages about it ([MS-OXOCAL]
    3.1.5.2): an older one that arrives after a newer one is outdated and changes nothing. That the
    occurrence is off can be said by the series alone (an EXDATE), at the time the series says.

    Stored on a calendar copy, and on an invitation to a series for the occurrences it speaks of
    (:func:`spoken_of`).
    """

    sequences: dict[str, object]
    stamps: dict[str, object]

    @classmethod
    def of(cls, item: Item) -> _InstanceMarks:
        return cls(
            _load_marks(_prop_value(item, INSTANCE_SEQUENCE_KEY)),
            _load_marks(_prop_value(item, INSTANCE_STAMP_KEY)),
        )

    def outdated(
        self, instance_id: str, sequence: int | None, stamp: str, *, arrives: bool = False
    ) -> bool:
        """Whether a message at (``sequence``, ``stamp``) about this occurrence is older than the
        newest one seen. An occurrence nothing is known of is never outdated.

        Older is what has a lower SEQUENCE and no later DTSTAMP, or an earlier DTSTAMP and no higher
        SEQUENCE. The two may disagree: an organizer's program may begin to count an occurrence anew
        when the series changes, and another may write the DTSTAMP of the occurrence's last change
        on the message that cancels it. Then what came last counts: the message if it ``arrives``
        now, and what has been said since if it is one from the mailbox that is answered."""
        known, held_stamp = self.known(instance_id)
        later = (stamp > held_stamp) - (stamp < held_stamp) if stamp and held_stamp else 0
        higher = (
            (sequence > known) - (sequence < known)
            if sequence is not None and known is not None
            else 0
        )
        if later * higher < 0:
            return not arrives
        return later + higher < 0

    def known(self, instance_id: str) -> tuple[int | None, str]:
        """The SEQUENCE and the DTSTAMP this occurrence stands at (None, ``""``: not known)."""
        sequence, stamp = self.sequences.get(instance_id), self.stamps.get(instance_id)
        return (
            sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else None,
            stamp if isinstance(stamp, str) else "",
        )

    def rows(self) -> list[ItemProperty]:
        """The marks as the rows of a new item."""
        by_key = ((INSTANCE_SEQUENCE_KEY, self.sequences), (INSTANCE_STAMP_KEY, self.stamps))
        return [_uni(key, json.dumps(marks)) for key, marks in by_key if marks]

    def write(self, item: Item) -> None:
        """Store the marks on ``item``."""
        for key, marks in (
            (INSTANCE_SEQUENCE_KEY, self.sequences),
            (INSTANCE_STAMP_KEY, self.stamps),
        ):
            if marks or _prop_value(item, key) is not None:
                _set_prop_by_key(item, key, json.dumps(marks))

    def note(self, instance_id: str, sequence: int | None, stamp: str) -> bool:
        """Record (``sequence``, ``stamp``) as the version of ``instance_id`` the organizer last
        sent, that of a message that arrives now, unless it is older than the one known; whether
        that changed the marks."""
        if self.outdated(instance_id, sequence, stamp, arrives=True):
            return False
        before = self.known(instance_id)
        self.set(instance_id, sequence, stamp or before[1])
        return self.known(instance_id) != before

    def set(self, instance_id: str, sequence: int | None, stamp: str) -> None:
        """Record a version whatever was known."""
        self.sequences.pop(instance_id, None)
        if sequence is not None:
            self.sequences[instance_id] = sequence
        self.stamps[instance_id] = stamp


@dataclass(frozen=True, slots=True)
class SeriesKept:
    """What the calendar copy of a series held before it is rebuilt from an invitation, and what it
    takes back when that names the SAME series (:func:`same_series`: the pattern, semantically, and
    the start; a rewritten pattern or a moved start has other occurrences, and the invitation says
    all there is to say of those)."""

    recurrence: str | None
    start: str | None
    exceptions: str | None
    marks: _InstanceMarks

    @classmethod
    def of(cls, copy: Item) -> SeriesKept:
        return cls(
            _prop_value(copy, RECURRENCE_KEY),
            _cal_prop(copy, "StartTime"),
            _prop_value(copy, EXCEPTIONS_KEY),
            _InstanceMarks.of(copy),
        )

    def put_back(self, copy: Item, *, arrives: bool) -> None:
        """Give ``copy``, which now holds what the invitation says, its earlier exceptions back: the
        invitation's own win (:func:`restated_exceptions`), but for an occurrence of which a newer
        version has been seen. ``arrives``: the invitation is new, not an earlier one that is
        answered now.

        The versions are kept too, or an older message about an occurrence that is off by now would
        bring it back. An invitation that leaves an occurrence at its time makes no new version of
        it: it says again what the occurrence's own said, which may still wait for an answer.
        """
        if not same_series(
            self.recurrence,
            _prop_value(copy, RECURRENCE_KEY),
            self.start,
            _cal_prop(copy, "StartTime"),
            starting=first_day_of(copy),
        ):
            return
        said = _load_exceptions_json(_prop_value(copy, EXCEPTIONS_KEY))
        held, spoken = _load_exceptions_json(self.exceptions), _InstanceMarks.of(copy)
        marks = _InstanceMarks(dict(self.marks.sequences), dict(self.marks.stamps))
        current: dict[str, object] = {}
        for day, entry in said.items():
            version = spoken.known(day)
            if self.marks.outdated(day, *version, arrives=arrives):
                continue
            current[day] = entry
            if version != (None, "") and not _at_the_same_time(day, held.get(day), entry):
                marks.set(day, *version)
        merged = restated_exceptions(self.exceptions, json.dumps(current))
        if merged or said:
            _set_prop_by_key(copy, EXCEPTIONS_KEY, json.dumps(merged))
        marks.write(copy)


def _at_the_same_time(instance: str, held: object, said: object) -> bool:
    """Whether two exception entries (None: the occurrence is as the pattern says) have the
    occurrence ``instance`` take place at the same time. One that is off does not."""

    def when(entry: object) -> tuple[object, object] | None:
        values = cast("dict[str, object]", entry) if isinstance(entry, dict) else {}
        if values.get("Deleted"):
            return None
        return values.get("StartTime") or instance, values.get("EndTime")

    first, second = when(held), when(said)
    if first is None or second is None or first[0] != second[0]:
        return False
    return first[1] == second[1] or None in (first[1], second[1])


def _versions_said(request: dict[str, str]) -> _InstanceMarks:
    """The version an invitation has of each occurrence it speaks of besides the series: that of the
    occurrence's own VEVENT, and the DTSTAMP of the series for one that is off (an EXDATE)."""
    marks = _InstanceMarks({}, {})
    own, of_series = _load_marks(request.get("versions")), dtstamp_of(request)
    for day in _load_exceptions_json(request.get("exceptions")):
        version = own.get(day)
        if isinstance(version, list) and len(version) == 2:
            sequence, stamp = version
            marks.set(day, sequence if isinstance(sequence, int) else None, str(stamp or ""))
        else:
            marks.set(day, None, of_series)
    return marks


def _said_of_days(request_item: Item) -> _InstanceMarks:
    """:func:`_versions_said` of a stored message; one that was stored before they were kept, or is
    about one day alone, has the version of the message for each."""
    marks = _InstanceMarks.of(request_item)
    if not marks.stamps:
        one_day = not repeats(request_item)
        for day in _load_exceptions_json(_prop_value(request_item, EXCEPTIONS_KEY)):
            marks.set(day, _sequence_of(request_item) if one_day else None, _stamp_of(request_item))
    return marks


def spoken_of(request_item: Item) -> list[ItemProperty]:
    """The marks a calendar copy has when it is made from the invitation to a series."""
    if not repeats(request_item):
        return []
    if not request_item.message_class.startswith(_MEETING_REQUEST_CLASS):
        return []  # (a copy that answers for itself keeps its own)
    return _said_of_days(request_item).rows()


def calendar_copy_of(message: Item) -> Item | None:
    """The mailbox's calendar appointment ``message`` (a meeting request, response or cancellation)
    is about (:func:`copy_about`), or None -- no UID, nothing placed, or the meeting was declined
    away."""
    session = object_session(message)
    if not _cal_prop(message, "UID") or session is None:
        return None
    calendar = folder_by_role(session, message.mailbox_id, SpecialFolder.CALENDAR)
    return copy_about(session, calendar, message) if calendar is not None else None


def meeting_message_is_out_of_date(
    message: Item, copy: Item | None = None, *, arrives: bool = False
) -> bool:
    """Whether a meeting message (a request, a cancellation or a response) is out of date: the
    calendar copy it is about already stands at a later version of the meeting.

    [MS-OXOCAL] 3.1.5.2: it is out of date when the Meeting object's SEQUENCE is greater than the
    message's, or the same and the message's DTSTAMP (its owner critical change) is the earlier --
    the very order :func:`_place_tentative_appointment` applies to an arriving REQUEST, so a
    message the copy refused is out of date, and so is one a newer version replaced. A message
    about ONE occurrence of a series copy is judged by that occurrence's own version
    (:class:`_InstanceMarks`). A request is also out of date when the copy is cancelled and the
    request is not a NEWER version ([MS-OXOCAL] 3.1.5.3: only a newer one brings it back), which
    for one occurrence of a cancelled series is one that was sent later (:func:`copy_about`). So it
    is with an occurrence the series no longer has, now that all of it is at another hour.
    No copy (declined, never placed) is never out of date, and nor is a request or cancellation
    about the organizer's own meeting (a message from the organizer never rewrites it). ``copy``
    is the appointment when the caller already holds it. A message about several single days is out
    of date when nothing it says still stands (:func:`standing_days_of`). ``arrives``: it is just
    being delivered (:meth:`_InstanceMarks.outdated`).
    """
    if copy is None and len(single_days_of(message)) > 1:
        return not standing_days_of(message)
    held = copy if copy is not None else calendar_copy_of(message)
    if held is None:
        return False
    status = _meeting_status(held)
    is_request = message.message_class.startswith(_MEETING_REQUEST_CLASS)
    from_organizer = is_request or message.message_class == _MEETING_CANCEL_CLASS
    if from_organizer and status & _MEETING_BIT and not status & _RECEIVED_BIT:
        return False
    sequence, stamp = _sequence_of(message), _stamp_of(message)
    instance = _cal_prop(message, "RecurrenceId")
    if instance and repeats(held):
        gone = _is_cancelled(held) or not _has_day(held, instance)
        if is_request and gone and _said_later(held, message):
            return True
        return _InstanceMarks.of(held).outdated(instance, sequence, stamp, arrives=arrives)
    if is_request:
        return _leaves_as_it_is(held, message)
    return _is_outdated(sequence, stamp, _sequence_of(held), _stamp_of(held))


def _has_day(copy: Item, instance: str) -> bool:
    """Whether the copy of a series has the occurrence ``instance``: by its rule, or since a message
    about that day alone."""
    from .occurrences import names_occurrence, series_of  # lazy: occurrences imports this module

    series, start = series_of(copy), parse_instant(instance)
    return series is None or start is None or names_occurrence(series, start)


def standing_days_of(request: Item) -> list[Item]:
    """The days a REQUEST for single days names (:func:`single_days_of`) without those of which its
    word is out of date: the organizer may have changed one of several since. For any other message,
    that message."""
    session = object_session(request)
    days = single_days_of(request)
    if len(days) < 2 or session is None:
        return days
    calendar = folder_by_role(session, request.mailbox_id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return days
    copies = [(day, copy_about(session, calendar, day)) for day in days]
    return [
        day for day, copy in copies if copy is None or not meeting_message_is_out_of_date(day, copy)
    ]


def _copies_about(session: Session, calendar: Folder, request: Item) -> list[Item]:
    """:func:`copy_about` of every day a request names, those that are held."""
    copies = (copy_about(session, calendar, day) for day in single_days_of(request))
    return [copy for copy in copies if copy is not None]


def retire_superseded_requests(session: Session, mailbox: Mailbox, newest: Item) -> int:
    """Move the meeting requests ``newest`` has made out of date out of the Inbox.

    Exchange's calendar attendant removes the meeting messages a newer one replaces
    (``RemoveOldMeetingMessages``, on by default): an attendee holding the original invitation
    and its update sees only the update, and the old one is in Deleted Items, recoverable. What
    goes is what the out-of-date rule calls out of date ([MS-OXOCAL] 3.1.5.2 -- "a Meeting Request
    object or Meeting Update object becomes out-of-date when a more recent version is received and
    processed", :func:`meeting_message_is_out_of_date`) among the OTHER requests in the Inbox
    about the same meeting (the same UID), judged against the calendar copy ``newest`` was just
    placed on: an older SEQUENCE of the series, an older version of the same occurrence. A series
    request is not out of date because an occurrence of it was edited (the copy's own SEQUENCE
    stands), and an occurrence request is not because another occurrence was: where the two days
    are items of their own, only a request about the same item is judged. Each goes the way
    an answered request does (:func:`pyexchangeserver.meetings.retire_meeting_request`: read, then
    a soft move, so EWS and EAS both see it leave the Inbox).

    Nothing is retired when ``newest`` is itself out of date (a late duplicate changes nothing,
    so it replaces nothing) or has no calendar copy to be judged against. Returns how many left.
    """
    uid = _cal_prop(newest, "UID")
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if not uid or inbox is None or calendar is None:
        return 0
    placed = _copies_about(session, calendar, newest)
    if not placed or meeting_message_is_out_of_date(newest, arrives=True):
        return 0
    session.flush()
    earlier = session.scalars(
        select(Item)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .where(
            Item.folder_id == inbox.id,
            Item.id != newest.id,
            Item.message_class.startswith(_MEETING_REQUEST_CLASS),
            ItemProperty.prop_key == "eas:Calendar:UID",
            ItemProperty.value_text == uid,
        )
        .order_by(Item.id)
    ).all()
    # Imported lazily: meetings.py imports this module.
    from .meetings import retire_meeting_request

    gone = [
        old
        for old in earlier
        if any(copy in placed for copy in _copies_about(session, calendar, old))
        and meeting_message_is_out_of_date(old)
    ]
    for old in gone:
        retire_meeting_request(session, mailbox, old, new_id=True)
    return len(gone)


def retire_cancelled_requests(
    session: Session, mailbox: Mailbox, cancel: Item, instance_ids: Iterable[str] = ()
) -> int:
    """Move the meeting requests an inbound CANCEL has made out of date out of the Inbox.

    The cancellation is the newest version of the meeting ([MS-OXOCAL] 3.1.5.3 counts a Meeting
    Cancellation, like a Meeting Request, as a version), so every request it follows is out of
    date ([MS-OXOCAL] 3.1.5.2: "a Meeting Request object or Meeting Update object becomes
    out-of-date when a more recent version is received and processed") -- and Exchange's calendar
    attendant removes the meeting messages a newer one replaces (``RemoveOldMeetingMessages``, on by
    default: it covers an update AND a cancellation), as :func:`retire_superseded_requests` does
    for an update. An attendee holding an invitation and the cancellation of it sees the
    cancellation, not an invitation to a meeting that is gone; the invitation is in Deleted Items,
    recoverable.

    The scope is the cancellation's. A cancellation of the WHOLE meeting (no ``instance_ids``)
    retires the series' requests and every request for one of its occurrences; one of named
    occurrences retires only the requests for THOSE occurrences -- the series' own invitation still
    stands (with the occurrence gone from it), and so does one to several days of which another is
    on. A request NEWER than the cancellation (a re-sent invitation that crossed it, the meeting
    taken up again) stays. Each goes the way an answered request does
    (:func:`pyexchangeserver.meetings.retire_meeting_request`: read, then a soft move
    with a new ItemId, so EWS and EAS both see it leave the Inbox).

    Nothing is retired when the cancellation is itself out of date (an older version than the
    calendar copy holds changes nothing, so it replaces nothing), for the mailbox's own meeting (a
    cancellation that looped back is nobody's news) or for a resource mailbox. Call it after the
    copy has been marked cancelled. Returns how many requests left.
    """
    uid = _cal_prop(cancel, "UID")
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if not uid or inbox is None or calendar is None or mailbox.is_resource:
        return 0
    copy = copy_about(session, calendar, cancel)
    if copy is not None:
        status = _meeting_status(copy)
        if status & _MEETING_BIT and not status & _RECEIVED_BIT:
            return 0
        if meeting_message_is_out_of_date(cancel, copy, arrives=True):
            return 0
    named = {instance for instance in instance_ids if instance}
    sequence, stamp = _sequence_of(cancel), _stamp_of(cancel)
    single_day = copy if copy is not None and orphan_instance(copy) is not None else None
    copies_about = partial(_copies_about, session, calendar)

    def cancels(old: Item) -> bool:
        day = _cal_prop(old, "RecurrenceId")
        if day and not named:
            # (A day cancelled with its series, which is counted apart. Not every program says when
            # it cancelled: a higher SEQUENCE is enough.)
            return _said_later(cancel, old) or sequence > _sequence_of(old)
        if (
            named
            and day not in named
            and (single_day is None or single_day not in copies_about(old))
        ):
            return False  # (it is about another day, not about the same by another name)
        return not _is_newer(_sequence_of(old), _stamp_of(old), sequence, stamp)

    session.flush()
    earlier = session.scalars(
        select(Item)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .where(
            Item.folder_id == inbox.id,
            Item.id != cancel.id,
            Item.message_class.startswith(_MEETING_REQUEST_CLASS),
            ItemProperty.prop_key == "eas:Calendar:UID",
            ItemProperty.value_text == uid,
        )
        .order_by(Item.id)
    ).all()
    # Imported lazily: meetings.py imports this module.
    from .meetings import retire_meeting_request

    gone = [old for old in earlier if all(cancels(day) for day in standing_days_of(old))]
    for old in gone:
        retire_meeting_request(session, mailbox, old, new_id=True)
    return len(gone)


def _place_tentative_appointment(
    session: Session,
    mailbox: Mailbox,
    request_item: Item,
    *,
    override_only: bool = False,
) -> None:
    """Auto-place (or refresh) the attendee's tentative Calendar appointment.

    Real Exchange puts a meeting on the attendee's calendar as soon as the
    request is delivered, before they respond ([MS-OXOCAL]); MS-ASCMD S09/S18
    Sync the Calendar folder for the invite and time out without it. The
    appointment carries the invite's UID so a subsequent MeetingResponse
    correlates. Idempotent: a re-sent invite refreshes the same item
    rather than duplicating it (:func:`meeting_by_uid` says which one it is about).

    It is never placed over a meeting this mailbox ORGANIZES
    ([MS-OXOCAL] 3.1.4.7.4.2: the organizer's Meeting object is not updated from a Meeting Update),
    and an update older than the copy is filed in the Inbox but not applied (3.1.5.2).

    ``override_only`` (the invite carried a RECURRENCE-ID -- it is about ONE day of a series, B3.3):

    * **the series is held** -> the day becomes an exception of it
      (:func:`_merge_occurrence_edits`); a single moved/edited occurrence never
      collapses the stored series ([MS-ASCAL] per-occurrence exception model).
    * **it is not**, or was cancelled before this was sent (:func:`copy_about`) -> the owner is
      invited to that day alone. The day is an item of its own (:func:`orphan_instance`), placed
      and later updated like any meeting (:func:`_place_copy`), beside those of other days.

    Without it the invite is the whole meeting: placed or refreshed (:func:`_place_copy`), and when
    it is a series, the single days of it held until now become exceptions of it
    (:func:`absorb_single_days`).
    """
    uid = _cal_prop(request_item, "UID")
    # MS-ASCAL requires StartTime/EndTime for an appointment, and the UID is what
    # a later MeetingResponse matches on; skip placement if any is missing.
    invited = [day for day in single_days_of(request_item) if _has_times(day)]
    if not uid or not invited:
        return
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return
    existing = (
        copy_about(session, calendar, request_item)
        if override_only
        else meeting_by_uid(session, calendar, uid)
    )
    if existing is not None and not _meeting_status(existing) & _RECEIVED_BIT:
        # The meeting is this mailbox's own (a looped or reflected copy of the invitation reached
        # its organizer): the organizer's Meeting object is never updated from a message about it,
        # or it would stop being theirs and its attendees would stop hearing from it. The mail
        # still files in the Inbox.
        logger.info("iMIP: a REQUEST for a meeting this mailbox organizes was filed, not applied")
        return
    if not override_only:
        copy = _place_copy(session, mailbox, calendar, existing, request_item)
        if copy is not None:
            absorb_single_days(session, copy, request_item, arrives=True)
        return
    if existing is not None and repeats(existing):
        _merge_occurrence_edits(session, existing, request_item)
        return
    held = meetings_by_uid(session, calendar, uid)
    for day in invited:
        copy = _received_copy(held, DayName.of(day))
        if copy is not None and repeats(copy):
            copy = None  # (cancelled before this was sent, as above)
        _place_copy(session, mailbox, calendar, copy, day)


def _has_times(request_item: Item) -> bool:
    return bool(_cal_prop(request_item, "StartTime") and _cal_prop(request_item, "EndTime"))


def single_days_of(request_item: Item) -> list[Item]:
    """The days a REQUEST for single days of a series names, each as a message about that day; for
    any other message, that message.

    Nearly always there is one, and it is the message itself. What is stored of a message with
    several (:func:`~pyexchangeserver.content.imip._select_result`) is the first; the times, the
    title and the place of the others are its exception entries. Those made here belong to no
    session.
    """
    if not (
        request_item.message_class.startswith(_MEETING_REQUEST_CLASS)
        and _cal_prop(request_item, "RecurrenceId")
    ):
        return [request_item]
    entries = _load_exceptions_json(_prop_value(request_item, EXCEPTIONS_KEY))
    if len(entries) < 2:
        return [request_item]
    said = {p.prop_key: p.value_text for p in request_item.properties if p.value_text is not None}
    versions = _said_of_days(request_item)
    # (Every day is named in the zone of the series, and so are the times of one that is no
    # all-day event.)
    zone = _cal_prop(request_item, "_name_zone") or _cal_prop(request_item, "Timezone")
    days: list[Item] = []
    for instance, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        its = {
            f"eas:Calendar:{tag}": entry.get(tag) for tag in ("StartTime", "EndTime", "Location")
        }
        sequence, stamp = versions.known(instance)
        its |= {
            "eas:Calendar:RecurrenceId": instance,
            "eas:Calendar:Sequence": str(sequence or 0),
            "eas:Calendar:_dtstamp": stamp or None,
            EXCEPTIONS_KEY: json.dumps({instance: entry}),
            INSTANCE_SEQUENCE_KEY: None,
            INSTANCE_STAMP_KEY: None,
        }
        if entry.get("AllDayEvent"):  # (it is not as the first)
            all_day = entry.get("AllDayEvent") == "1"
            its |= {
                "eas:Calendar:AllDayEvent": entry.get("AllDayEvent"),
                "eas:Calendar:Timezone": None if all_day else zone,
                "eas:Calendar:_name_zone": zone if all_day else None,
            }
        its[_SUMMARY_KEY] = entry.get("Subject") or said.get(_SUMMARY_KEY)
        rows = {key: value for key, value in {**said, **its}.items() if isinstance(value, str)}
        days.append(
            Item(
                message_class=request_item.message_class,
                subject=request_item.subject,
                native_body_type=request_item.native_body_type,
                body=request_item.body,
                body_preview=request_item.body_preview,
                properties=[_uni(key, value) for key, value in rows.items()],
            )
        )
    return days


def _merge_occurrence_edits(session: Session, existing: Item, request_item: Item) -> None:
    """A REQUEST for ONE occurrence of the series ``existing`` holds: the edit of that occurrence.

    NO strip (that collapses a recurring booking to a single instance -- the S-tier hole): the
    inbound exception entries are merged into the stored ``EXCEPTIONS_KEY`` (inbound winning per
    canonical InstanceId), leaving scalars/recurrence/response state untouched. A merge that
    changes nothing skips the ``change_number`` bump so a duplicate redelivery
    causes no device re-download.
    """
    stored_exceptions = _prop_value(existing, EXCEPTIONS_KEY)
    inbound = _load_exceptions_json(_prop_value(request_item, EXCEPTIONS_KEY))
    # An occurrence the organizer has since sent a NEWER version of (two updates to it
    # that crossed in the mail) keeps the newer one: the older is filed, not applied. So is one
    # about an occurrence that is gone since the whole series moved.
    late = {
        _cal_prop(day, "RecurrenceId")
        for day in single_days_of(request_item)
        if meeting_message_is_out_of_date(day, existing, arrives=True)
    }
    fresh = {k: v for k, v in inbound.items() if k not in late}
    if not fresh:
        return
    marks, said = _InstanceMarks.of(existing), _said_of_days(request_item)
    merged_json = json.dumps(_merge_exceptions(stored_exceptions, json.dumps(fresh)))
    exceptions_changed = merged_json != json.dumps(_load_exceptions_json(stored_exceptions))
    if exceptions_changed:
        _set_prop_by_key(existing, EXCEPTIONS_KEY, merged_json)
    # The version this message gave its occurrence(s): the answer to one of them carries its
    # SEQUENCE (RFC 5546 §3.2.3), and the series' own may be older.
    versions_changed = [k for k in fresh if marks.note(k, *said.known(k))]
    if not (exceptions_changed or versions_changed):
        return  # a duplicate override redelivery: nothing changed, no re-sync
    marks.write(existing)
    update_item(session, existing)  # bumps change_number


def put_the_day_on(series: Item, request_item: Item) -> None:
    """The reader of ``request_item`` accepts its invitation to ONE day of the series they hold:
    that day is on their calendar then, as the invitation says it.

    Nearly always it is, since the invitation came. But they may have declined or deleted the day: a
    ``Deleted`` exception, on which no answer is recorded. A message about the whole series may have
    come later and made its days anew, without a word about this one. And an invitation that a rule
    or the spam filter kept out of the Inbox has changed nothing yet. (One that is out of date is
    never accepted: :func:`pyexchangeserver.meetinganswers.answer_precheck`.)
    """
    day = DayName.of(request_item)
    if day is None:
        return
    exceptions = _load_exceptions_json(_prop_value(series, EXCEPTIONS_KEY))
    held = exceptions.get(day.instance)
    kept = cast("dict[str, object]", held) if isinstance(held, dict) else {}
    marks, version = _InstanceMarks.of(series), _said_of_days(request_item).known(day.instance)
    if marks.known(day.instance) == version and not kept.get("Deleted"):
        return
    said = _load_exceptions_json(_prop_value(request_item, EXCEPTIONS_KEY)).get(day.instance)
    told = cast("dict[str, object]", said) if isinstance(said, dict) else {}
    exceptions[day.instance] = told if kept.get("Deleted") else {**kept, **told}
    _set_prop_by_key(series, EXCEPTIONS_KEY, json.dumps(exceptions))
    marks.set(day.instance, *version)
    marks.write(series)


def _place_copy(
    session: Session, mailbox: Mailbox, calendar: Folder, existing: Item | None, request_item: Item
) -> Item | None:
    """Make the attendee's copy of the meeting ``request_item`` invites to, or rebuild ``existing``
    from it: the copy, None when the message is older than it and changes nothing.

    The copy is titled and described by what the invite says (SUMMARY, DESCRIPTION:
    :func:`calendar_copy_text`), lists its guests (:func:`guest_recipients`) and opens with the
    invite's reminder and privacy class.

    A rebuild strips what the last version said; the stored exceptions of a series are KEPT
    (merged, inbound wins) when the request names the SAME series (the B3.0 predicate -- semantic
    Recurrence compare + unchanged StartTime); a rewritten pattern or moved start drops them in
    favour of inbound-only.
    """
    text = calendar_copy_text(request_item)
    if existing is None:
        return create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=text.subject,
            date_received=datetime.now(UTC),
            # Real Exchange puts the invite's body (typically the description /
            # a Teams "Join" link) on the attendee's calendar item too, so it is
            # still visible once the request is gone from the Inbox.
            native_body_type=text.native_body_type,
            body=text.body,
            body_preview=text.body_preview,
            recipients=guest_recipients(request_item, mailbox),
            properties=_tentative_appointment_properties(request_item),
        )

    # RFC 5546 §2.1.4: SEQUENCE orders the organizer's versions of a
    # meeting (then DTSTAMP, [MS-OXOCAL] 3.1.5.2), so one OLDER than the copy already on the
    # calendar (a late duplicate, a request that crossed a cancellation) is outdated and must not
    # rewrite it or void the attendee's answer; the Inbox still holds the message.
    if _leaves_as_it_is(existing, request_item):
        return None

    # Keep the strip/rebuild, but preserve the stored exceptions when the inbound request names
    # the SAME series (B3.0 predicate). Snapshot them BEFORE any strip — unreadable after it.
    kept_series = SeriesKept.of(existing)
    inbound_exceptions = _prop_value(request_item, EXCEPTIONS_KEY)
    props = _tentative_appointment_properties(request_item)
    # The attendee's own answer (ResponseType, BusyStatus) is theirs, not the organizer's: a
    # re-send, or an update that leaves the time and the pattern alone, keeps it. Only a meeting
    # that MOVED goes back to NotResponded / Tentative -- they have to answer the new time
    # (Exchange does the same). Equal-SEQUENCE duplicates are never "moved".
    moved = _time_changed(existing, request_item)
    if not moved:
        # (A copy nobody has answered keeps the busy status it has -- the user may have set it --
        # unless the organizer's intended status changed: then it follows the invitation again,
        # Tentative, or Free when the organizer now intends Free.)
        answered = _prop_value(existing, "eas:Calendar:ResponseType") not in (None, "5")
        intent_changed = _cal_prop(existing, "IntendedBusyStatus") != _cal_prop(
            request_item, "IntendedBusyStatus"
        )
        for prop in props:
            tag = prop.prop_key.removeprefix("eas:Calendar:")
            if tag in _ANSWER_TAGS and (answered or not intent_changed or tag != "BusyStatus"):
                kept = _prop_value(existing, prop.prop_key)
                if kept is not None:
                    prop.value_text = kept
        # ...and so is the time they gave it (AppointmentReplyTime goes with the answer).
        replied = _prop_value(existing, _REPLY_TIME_KEY)
        if replied is not None:
            props.append(_uni(_REPLY_TIME_KEY, replied))
    # ...and so is the alert they set on it: the rebuild writes the organizer's facts, not the
    # attendee's own settings, so those rows survive (an invite never carries them). The invite's
    # own alert only seeds a copy that has none.
    owned = {f"eas:Calendar:{tag}" for tag in _USER_OWNED_TAGS}
    held = {p.prop_key for p in existing.properties}
    props = [p for p in props if p.prop_key not in owned or p.prop_key not in held]
    guests = guest_recipients(request_item, mailbox)
    if (
        _sequence_of(request_item) == _sequence_of(existing)
        and not moved
        and _is_resend(
            existing, request_item, props, kept_series.exceptions, inbound_exceptions, guests
        )
    ):
        return existing  # nothing the copy does not already hold: store nothing, re-sync nothing
    existing.properties[:] = [
        p
        for p in existing.properties
        if p.prop_key in owned
        or not (p.prop_key.startswith("eas:Calendar:") or p.prop_key == MSG_IMPORTANCE)
    ]
    session.flush()  # clear old rows before re-adding to avoid a UNIQUE collision
    existing.properties.extend(props)
    if guests:  # the update's own guest list replaces the one the copy listed
        existing.recipients[:] = guests
    kept_series.put_back(existing, arrives=True)
    update_item(  # bumps change_number
        session,
        existing,
        subject=text.subject,
        # Carry the (possibly updated) invite body onto the calendar item too,
        # same as the create branch above — a re-sent invite's new Join link
        # must reach the appointment, not just the Inbox copy.
        native_body_type=text.native_body_type,
        body=text.body,
        body_preview=text.body_preview,
    )
    return existing


def absorb_single_days(
    session: Session, series: Item, invitation: Item, *, arrives: bool = False
) -> None:
    """Make exceptions of ``series``, a calendar copy just made from its ``invitation``, out of the
    single days of it that the calendar holds as items of their own (:func:`orphan_instance`), and
    delete those items.

    [MS-OXOCAL] 3.1.4.7.2.2: when the invitation to the series arrives, the client "searches the
    folder for orphan instances of the meeting", "converts any orphan instances that are found into
    exceptions and deletes the orphan instances", with their busy status. Somebody invited to one
    day first, and then to all of them, has that day once, with the answer they gave to it
    (:func:`_exception_of_single_day`). The files and the categories they gave it go to the series:
    an exception has no place for them, and a mail of somebody else's must not delete them.
    ``arrives``: the invitation is just being delivered (:meth:`_InstanceMarks.outdated`).
    """
    uid = _cal_prop(series, "UID")
    if not uid or not _prop_value(series, RECURRENCE_KEY):
        return
    days = [
        (day, instance)
        for day in meetings_by_uid(session, series.folder, uid)
        if _meeting_status(day) & _RECEIVED_BIT and (instance := orphan_instance(day)) is not None
    ]
    if not days:
        return
    exceptions = _load_exceptions_json(_prop_value(series, EXCEPTIONS_KEY))
    before = json.dumps(exceptions)
    said = _load_exceptions_json(_prop_value(invitation, EXCEPTIONS_KEY))
    versions, marks = _said_of_days(invitation), _InstanceMarks.of(series)
    for day, instance in days:
        # What the invitation to the series says of the day counts if it is no older than what the
        # day's own said last.
        own = _InstanceMarks({instance: _sequence_of(day)}, {instance: _stamp_of(day)})
        restated = said.get(instance)
        version = versions.known(instance)
        if restated is not None and own.outdated(instance, *version, arrives=arrives):
            restated = None
        entry = _exception_of_single_day(series, day, instance, restated)
        if entry is None:
            exceptions.pop(instance, None)
        else:
            exceptions[instance] = entry
        times = {"StartTime": _cal_prop(day, "StartTime"), "EndTime": _cal_prop(day, "EndTime")}
        if restated is None or _at_the_same_time(instance, times, restated):
            marks.set(instance, *own.known(instance))  # (see SeriesKept.put_back)
        _hand_over_files_and_categories(session, day, series)
        delete_item(session, day)
    if json.dumps(exceptions) != before:
        _set_prop_by_key(series, EXCEPTIONS_KEY, json.dumps(exceptions))
    marks.write(series)
    update_item(session, series)


def _hand_over_files_and_categories(session: Session, day: Item, series: Item) -> None:
    """Give ``series`` the files and, where it has none, the categories of a single ``day`` of it
    that is about to be deleted."""
    after = max((file.attach_number for file in series.attachments), default=-1) + 1
    files = sorted(day.attachments, key=lambda file: file.attach_number)
    for number, file in enumerate(files, after):
        file.attach_number = number
        file.item = series
    session.flush()  # (the rows are the series' before the day goes)
    names = _prop_value(day, CATEGORIES_KEY)
    if names and not _prop_value(series, CATEGORIES_KEY):
        _set_prop_by_key(series, CATEGORIES_KEY, names)


def _exception_of_single_day(
    series: Item, day: Item, instance: str, restated: object
) -> dict[str, object] | None:
    """The exception of ``series`` that the single ``day`` becomes, None for a day that is just
    what the pattern says. ``restated`` is what the invitation to the series says of that day, None
    when it says nothing, or nothing newer.

    The invitation to the day says what it is, unless the one to the series says so too. That it
    says nothing of the day proves nothing: some organizers' programs write every changed day into
    the series' message (RFC 5546 §3.2.2), others mail each by itself
    ([MS-OXOCAL] 3.1.4.7.3.5). What the owner said of the day stays with it unless it has moved
    since: their answer, a busy status they chose, another alert than that of the series. A day
    that is private stays so in any case.
    """
    # Imported lazily: occurrences.py imports this module.
    from .occurrences import names_occurrence, series_of

    first, last = (parse_instant(_cal_prop(series, tag)) for tag in ("StartTime", "EndTime"))
    at = parse_instant(instance)
    try:
        ends = _compact_of(at + (last - first)) if at and first and last else None
    except OverflowError:  # past the calendar's last instant
        ends = None
    pattern = {"StartTime": instance, "EndTime": ends}
    times = {"StartTime": _cal_prop(day, "StartTime"), "EndTime": _cal_prop(day, "EndTime")}
    later = _said_later(series, day)
    stated: dict[str, object] = {}
    if isinstance(restated, dict):
        stated |= cast("dict[str, object]", restated)
    elif _meeting_status(day) & _CANCELLED_BIT:
        # Off again for the owner -- or on after all, when they were invited to all days since.
        return None if later else {"Deleted": True}
    else:
        expanded = series_of(series)
        if later and expanded and at and not names_occurrence(expanded, at):
            return None  # the series has no such day any more
        own = _load_exceptions_json(_prop_value(day, EXCEPTIONS_KEY)).get(instance)
        said = cast("dict[str, object]", own) if isinstance(own, dict) else {}
        # Only what differs from the series: a day that repeats the title or the place follows
        # them no more when the organizer changes them for all days.
        same = {"Subject": series.subject, "Location": _cal_prop(series, "Location")}
        stated |= {k: v for k, v in said.items() if k not in times and same.get(k) != v}
        if times != pattern:
            stated |= times
        all_day = _cal_prop(day, "AllDayEvent") or "0"
        if all_day != (_cal_prop(series, "AllDayEvent") or "0"):
            stated["AllDayEvent"] = all_day
    if stated.get("Deleted"):
        return stated
    if times == {**pattern, **{tag: stated[tag] for tag in times if tag in stated}}:
        if (_cal_prop(day, "ResponseType") or "5") != "5":
            kept = _ANSWER_TAGS
        else:  # (Tentative, or Free where the organizer intends that, is nobody's choice)
            unanswered = "0" if _cal_prop(day, "IntendedBusyStatus") == "0" else "1"
            kept = ("BusyStatus",) if _cal_prop(day, "BusyStatus") != unanswered else ()
        stated |= {tag: value for tag in kept if (value := _cal_prop(day, tag)) is not None}
        alert = _cal_prop(day, "Reminder")
        if alert is not None and alert != _cal_prop(series, "Reminder"):
            stated["Reminder"] = alert
    privacy = _cal_prop(day, "Sensitivity") or "0"
    if privacy != "0" and privacy != _cal_prop(series, "Sensitivity"):
        stated["Sensitivity"] = privacy
    return stated or None


def _is_resend(
    existing: Item,
    request_item: Item,
    props: list[ItemProperty],
    stored_exceptions: str | None,
    inbound_exceptions: str | None,
    guests: list[Recipient],
) -> bool:
    """Whether the invitation adds nothing to the calendar copy already held.

    Every Calendar value the rebuild would write (the DtStamp aside -- it is "now" each time -- and
    the organizer's DTSTAMP and the versions of single days, which say when it was sent, not what)
    is already on the copy, the title, the notes and the guest list are the same, and the series
    exceptions would merge to what is stored. Values on the copy that the invite does not write --
    the user's own alert -- do not matter: they are not touched either way.
    """
    held = {p.prop_key: p.value_text for p in existing.properties}
    when = {"eas:Calendar:DtStamp", "eas:Calendar:_dtstamp"}
    when |= {INSTANCE_SEQUENCE_KEY, INSTANCE_STAMP_KEY}
    if any(held.get(p.prop_key) != p.value_text for p in props if p.prop_key not in when):
        return False
    text = calendar_copy_text(request_item)
    if (
        existing.subject != text.subject
        or existing.body != text.body
        or existing.native_body_type != text.native_body_type
    ):
        return False
    if guests and _guest_signature(existing.recipients) != _guest_signature(guests):
        return False
    return restated_exceptions(stored_exceptions, inbound_exceptions) == _load_exceptions_json(
        stored_exceptions
    )


def _guest_signature(
    rows: Iterable[Recipient],
) -> list[tuple[str, str, int | None, int | None]]:
    """The attendee rows as comparable tuples (address lower-cased), in order."""
    return [
        (r.email_address.strip().lower(), r.display_name, r.attendee_type, r.attendee_status)
        for r in rows
        if r.recipient_type == RecipientType.TO
    ]


def _address_domain(address: str) -> str:
    """The domain of ``address`` in the one spelling the stored addresses have. A domain can be
    written in several (in its own letters, with another full stop between its labels), and
    :func:`user_by_address` finds the person under each of them."""
    return fold_address(address).rpartition("@")[2]


def _held_copy(session: Session, mailbox: Mailbox, event: dict[str, str]) -> Item | None:
    """The mailbox's copy of the meeting this message is about that an invitation placed, or None
    (no UID, no copy, or the mailbox's own meeting).

    Asked for who organizes the meeting, which is one answer for a series and all its days: where
    only other days of it are held (:func:`orphan_instance`), one of those answers."""
    uid = event.get("uid", "")
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if not uid or calendar is None:
        return None
    about = meeting_by_uid(session, calendar, uid, day=DayName.in_event(event))
    copies = [about] if about is not None else meetings_by_uid(session, calendar, uid)
    return next((held for held in copies if _meeting_status(held) & _RECEIVED_BIT), None)


def _from_organizer(
    session: Session, mailbox: Mailbox, parsed: ParsedMessage, event: dict[str, str]
) -> bool:
    """Whether a REQUEST / CANCEL comes from the meeting's ORGANIZER (or the delegate it names).

    The message's From -- or its distinct Sender -- is the ORGANIZER's address, or the SENT-BY
    address of the ORGANIZER line (a delegate acting for them, RFC 5545 section 3.2.18); for local
    users any address of the same mailbox counts (an alias, the primary). An invite that names no
    organizer has nobody to compare the sender with and is let through.

    SENT-BY is the sender's own claim, so it is not taken on its word: for a meeting the mailbox
    already holds it must be the delegate the first invitation recorded; for a first invitation it
    must be of the organizer's own domain (a delegate elsewhere cannot be told from a forger).
    """
    organizer = event.get("organizer", "").strip().lower()
    if not organizer:
        return True
    allowed = {organizer}
    sentby = event.get("sentby", "").strip().lower()
    if sentby:
        held = _held_copy(session, mailbox, event)
        if held is not None:
            if sentby == (_cal_prop(held, "_sentby") or "").strip().lower():
                allowed.add(sentby)
        elif _address_domain(sentby) == _address_domain(organizer):
            allowed.add(sentby)
    senders = [
        party.address.strip().lower()
        for party in (parsed.sender, parsed.actual_sender)
        if party is not None and party.address.strip()
    ]
    if any(sender in allowed for sender in senders):
        return True
    named = {user.id for address in allowed if (user := user_by_address(session, address))}
    return any(
        (user := user_by_address(session, sender)) is not None and user.id in named
        for sender in senders
    )


def _claims_hosted_sender(session: Session, parsed: ParsedMessage) -> bool:
    """Whether the From (or Sender) of ``parsed`` is an address of a domain this server hosts, or
    one that names a user here in any other way: whoever :func:`_same_party` and
    :func:`_from_organizer` would take for a colleague."""
    addresses = [
        party.address
        for party in (parsed.sender, parsed.actual_sender)
        if party is not None and "@" in party.address
    ]
    if any(user_by_address(session, address) is not None for address in addresses):
        return True
    domains = {_address_domain(address) for address in addresses}
    domains.discard("")
    for domain in domains:
        suffix = f"@{domain}"
        hosted = session.scalar(
            select(User.id)
            .where(func.lower(User.primary_address).endswith(suffix, autoescape=True))
            .limit(1)
        ) or session.scalar(
            select(UserAddress.id)
            .where(func.lower(UserAddress.address).endswith(suffix, autoescape=True))
            .limit(1)
        )
        if hosted is not None:
            return True
    return False


def _same_party(session: Session, first: str, second: str) -> bool:
    """Whether two addresses name the same party: equal ignoring case, or two addresses (an alias,
    the primary) of the same local user."""
    first, second = first.strip().lower(), second.strip().lower()
    if first == second:
        return True
    one = user_by_address(session, first)
    other = user_by_address(session, second) if one is not None else None
    return other is not None and one is not None and one.id == other.id


def _organizer_of_held_copy(session: Session, mailbox: Mailbox, event: dict[str, str]) -> bool:
    """Whether a REQUEST / CANCEL names the ORGANIZER that the mailbox's copy of the meeting holds.

    :func:`_from_organizer` compares the sender with the ORGANIZER of the message itself, which the
    sender wrote: on its own it lets anyone who knows a meeting's UID name themself the organizer
    and send the update from their own address. The attendee's copy this server placed from the
    first invitation records who organized the meeting, and only that organizer (or a delegate
    sending for them, whose SENT-BY the first check has matched) may change or cancel it (RFC 5546
    section 1.4: the organizer owns the event). A UID with no copy yet, a copy that recorded no
    organizer, or the mailbox's own meeting (which no inbound message rewrites) leaves the decision
    to the first check.
    """
    held = _held_copy(session, mailbox, event)
    if held is None:
        return True
    recorded = (_cal_prop(held, "OrganizerEmail") or "").strip()
    if not recorded:
        return True
    return _same_party(session, recorded, event.get("organizer", ""))


def _conversation_for(
    session: Session,
    mailbox: Mailbox,
    parsed: ParsedMessage,
    received: datetime,
) -> tuple[str | None, bytes | None]:
    """Synthesize ``(conversation_id, conversation_index)`` for a delivered message.

    Threading is derived once, at ingest — the only moment the parent relationship
    is known — via :mod:`.content.conversation` (never a third derivation). All
    lookups are mailbox-scoped and folder-agnostic (a reply must match the original
    in the owner's Sent folder; a moved/archived parent must still match). Three
    tiers:

    * a stored parent (by indexed internet_message_id) -> inherit its id and append
      a child block. The seed rule matches the EAS serializer's, so a reply to a
      PRE-fix parent (NULL columns) inherits the very id that parent has been
      synthesizing to devices all along — this is what regroups replies to old mail.
    * no parent stored but References/In-Reply-To name one -> mint from the thread
      ROOT token, so fresh-install continuity and deleted-parent siblings converge
      on the same id a delivered parent would have minted.
    * no threading headers at all -> a thread root: mint from this message's own
      Message-ID (byte-identical to the old serializer synthesis for fresh mail),
      or ``(None, None)`` when it has no Message-ID either.

    Cross-MAILBOX id equality is free: the sender's Sent copy and every local
    recipient's Inbox copy mint/inherit from the same Message-ID string, so the
    sha-derived ConversationId matches everywhere without a cross-mailbox lookup.
    ConversationIndex is per-copy (stamps differ); ConversationId is the cross-copy
    invariant clients group by. Thread-Index/Thread-Topic MAPI headers and
    subject heuristics are deliberately NOT parsed here (backlog).
    """
    tokens = message_id_tokens(parsed.in_reply_to) + list(
        reversed(message_id_tokens(parsed.references))
    )
    seen: dict[str, None] = {}
    for token in tokens:
        seen.setdefault(token, None)
    candidates = list(seen)[:10]  # bound the indexed point-query count

    parent: Item | None = None
    for candidate in candidates:
        parent = session.scalars(
            select(Item)
            .where(Item.mailbox_id == mailbox.id, Item.internet_message_id == candidate)
            .order_by(Item.mid.desc())
        ).first()
        if parent is not None:
            break

    if parent is not None:  # tier 1: inherit
        parent_seed = parent.internet_message_id or str(parent.mid)
        conv_id = parent.conversation_id or conversation_id_hex(conversation_guid(parent_seed))
        parent_index = parent.conversation_index or root_index(
            conversation_guid(parent_seed), parent.date_received or parent.created_at
        )
        conv_index = child_index(parent_index, received, parsed.internet_message_id or conv_id)
        return conv_id, conv_index

    if candidates:  # tier 2: mint from the thread-root token
        refs = message_id_tokens(parsed.references)
        root_token = refs[0] if refs else message_id_tokens(parsed.in_reply_to)[0]
        root_guid = conversation_guid(root_token)
        conv_id = conversation_id_hex(root_guid)
        conv_index = child_index(
            root_index(root_guid, None), received, parsed.internet_message_id or conv_id
        )
        return conv_id, conv_index

    if parsed.internet_message_id:  # tier 3: this message is a thread root
        guid = conversation_guid(parsed.internet_message_id)
        return conversation_id_hex(guid), root_index(guid, received)
    return None, None  # no Message-ID: columns stay NULL, serializer falls back to mid


@dataclass(frozen=True, slots=True)
class ReceivedNote:
    """A message that carries a winmail.dat, read as a RECEIVED NOTE files it.

    A received note's winmail.dat is unwrapped: the files inside become its attachment rows and,
    when the message has no body of its own, the TNEF's body is its body
    (:func:`~pyexchangeserver.content.tnef.unwrapped_copy`). ``parsed`` is the message with that
    done -- a COPY, so that the reading it was made from keeps the winmail.dat for the copies of the
    same bytes that are not unwrapped (a Sent copy, a draft, a meeting message). ``outcome`` says
    what was done and which TNEF parts stayed opaque, and ``expansion`` is the record the item is
    left with (None when nothing was unwrapped), built here because building the expanded MIME just
    to record its size is whole-message work, and ``store_delivery`` runs inside the transaction.
    """

    parsed: ParsedMessage
    outcome: TnefOutcome
    expansion: TnefExpansion | None


class Carried:
    """The bytes of a reading, hashed once and carried to every row that is stored from it.

    The blob store finds a message's body and a file by their SHA-256, and hashing 61 MiB of
    message and 45 MiB of files is about 0.2 s (562 MB/s, as the design measured it). A row that
    is given bytes hashes them in the flush, which
    is inside the write transaction: an EAS send has three rows that hold its message and two that
    hold each file, an inbound message to three mailboxes has three, and so the lock was held for
    the hashing of the same bytes again and again. A reading is made before the transaction, from
    the bytes and with no session, so that is where its bytes are hashed: the message cut and hashed
    (:class:`~pyexchangeserver.store.blobstore.Mime`) and each decoded file
    (:class:`~pyexchangeserver.store.blobstore.Blob`), by :meth:`settle`. :func:`store_delivery`
    gives every copy the same objects, and the flush puts them without hashing them again.

    **A digest never goes with other bytes than its own.** What is carried is looked up by the file
    or the message it was made of, and handed out only while that still holds the very bytes it was
    built from (:meth:`message`, :meth:`file`): a file whose bytes were replaced since (the files
    an LF client's message sets aside while the wire copy is read, and takes back) is given as the
    bytes it holds now, which the flush hashes as any other bytes. Nothing here can make a row that
    holds one thing carry the hash of another. A reading that was made without it (a test builds
    ``PreparedDelivery(...)`` by hand) carries nothing, and stores as it always did.
    """

    __slots__ = ("_files", "mime")

    def __init__(self) -> None:
        self.mime: Mime | None = None
        #: id(file) -> (the file the blob was made of, the blob)
        self._files: dict[int, tuple[ParsedAttachment, Blob]] = {}

    def settle(
        self,
        raw: bytes,
        *readings: ParsedMessage,
        mime: Mime | None = None,
        like: Carried | None = None,
    ) -> Carried:
        """Hash the message ``raw`` (``mime`` is it already cut and hashed: a wire message the
        submission made) and the decoded files of ``readings``, the ones not hashed yet.

        ``like`` is what another reading of the same message carries: a file that holds the bytes
        of one of its files (the very object, else equal bytes: one comparison, not a hash) is given
        the blob that file has, so that a Sent copy that keeps the client's Bcc header and the wire
        copy it was sent as, two readings of the same photos, hash each photo once."""
        if self.mime is None or not self.mime.is_of(raw):
            self.mime = mime if mime is not None and mime.is_of(raw) else Mime(raw)
        donors: dict[int, list[Blob]] = {}
        for _file, blob in like._files.values() if like is not None else ():
            donors.setdefault(blob.size, []).append(blob)
        for parsed in readings:
            for file in parsed.attachments:
                content = file.content
                if type(content) is bytes and id(file) not in self._files:
                    shared = next(
                        (b for b in donors.get(len(content), ()) if b.is_of(content)), None
                    )
                    self._files[id(file)] = (file, shared if shared is not None else Blob(content))
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Carried:
        """What a copy of a reading carries: the same hashes, for the copies of its files. A copy
        of a file is another object than the one a blob was made of, and the blob follows the copy
        that ``memo`` made of it (the blobs and the ``Mime`` cannot change, so they are shared)."""
        twin = Carried()
        memo[id(self)] = twin
        twin.mime = self.mime
        for file, blob in self._files.values():
            made = deepcopy(file, memo)
            twin._files[id(made)] = (made, blob)
        return twin

    def message(self, raw: bytes) -> bytes | Mime:
        """``raw`` as its row is to be given it: the carried ``Mime`` of it, if there is one."""
        return as_stored(raw, self.mime)

    def file(self, file: ParsedAttachment) -> bytes | Blob:
        """The content of ``file`` as its row is to be given it: the carried ``Blob`` of it, if
        there is one and it was made of the bytes the file holds now."""
        found = self._files.get(id(file))
        if found is not None and found[0] is file and found[1].is_of(file.content):
            return found[1]
        return file.content


@dataclass(frozen=True, slots=True)
class PreparedDelivery:
    """What :func:`deliver` derives from a message's bytes alone: ONE reading, for every copy.

    Made by :func:`prepare_delivery` and never changed after it: not by :func:`store_delivery`, not
    by the hooks that run inside it. Stored into several mailboxes and folders (each delegate's
    copy of a meeting message, a Sent copy beside the recipient's Inbox copy) it gives each of them
    the rows a ``deliver()`` of the same bytes would. It is plain data (no session, no ORM object):
    the rows of a copy -- recipients, attachments, properties -- are made from it for THAT copy
    and never shared (the attachments' ``content`` bytes are, and so are their hashes: see
    :class:`Carried`).

    ``raw`` is the message as received, stored as the item's MIME. ``parsed`` is what
    :func:`~pyexchangeserver.content.mime.parse_message` makes of it, whatever the folder.
    ``request``, ``cancellation``, ``counter`` and ``reply`` are the iMIP answers of
    :func:`~pyexchangeserver.content.imip.read_calendar` (whether a copy files as a meeting message
    still depends on who sent it, which needs the database: :func:`_from_organizer`).
    ``suppresses_auto_reply`` is OOF's loop-guard answer
    (:func:`pyexchangeserver.oof._suppresses_auto_reply`), or None when it could not be settled
    here and OOF has to ask itself. ``received_note`` is the reading a RECEIVED note takes, None
    when the message has no winmail.dat (then ``parsed`` is it).
    """

    raw: bytes
    parsed: ParsedMessage
    request: dict[str, str] | None
    cancellation: dict[str, str] | None
    counter: dict[str, str] | None
    reply: MeetingReply | None
    suppresses_auto_reply: bool | None
    received_note: ReceivedNote | None
    #: The reading ``parsed`` and the answers above were made from, which a copy of ``raw`` that
    #: differs from it in its header block only is read from (:func:`prepare_delivery`'s
    #: ``reading``): not part of what the delivery stores, so neither compared nor shown.
    reading: MessageReading | None = field(default=None, compare=False, repr=False)
    #: The message and the files, hashed before the transaction (:class:`Carried`).
    carried: Carried = field(default_factory=Carried, compare=False, repr=False)

    def carry(
        self, mime: Mime | None = None, *, like: PreparedDelivery | None = None
    ) -> PreparedDelivery:
        """Hash the message and the decoded files of this reading, the ones that are not hashed
        yet (:meth:`Carried.settle`); ``mime`` is the message cut and hashed already, ``like``
        another reading of the same files, whose blobs are used for the files that are the same.
        Done by :func:`prepare_delivery` when it makes the reading; a caller that asked it not to
        (``carry=False``) calls this when it has done what it was going to do to the files."""
        note = self.received_note
        self.carried.settle(
            self.raw,
            self.parsed,
            *([note.parsed] if note is not None else []),
            mime=mime,
            like=like.carried if like is not None else None,
        )
        return self


def prepare_delivery(
    raw_mime: bytes,
    *,
    reading: MessageReading | None = None,
    fallback: MessageReading | None = None,
    mime: Mime | None = None,
    carry: bool = True,
    like: PreparedDelivery | None = None,
) -> PreparedDelivery:
    """Read ``raw_mime`` once, for every copy that will be made of it. Pure: no session.

    ``reading`` is the reading of a message the caller has read already (a send reads its message
    once, for
    its checks, its envelope and every copy). When
    ``raw_mime`` is that message with another header block (the identity gate's From, the Bcc
    strip, the stamps) it is not read again: the reading is made from the copy's own final header
    block and what the first reading kept of the body, which is the reading a fresh one of
    ``raw_mime`` makes. Where that cannot be shown ``raw_mime`` is read in full, as it always was.
    ``fallback`` is the reading of another copy of the message, tried when ``reading`` cannot be
    shared (a send's two copies, whose line ends were made CRLF together, are read once between
    them).

    Everything :func:`store_delivery` needs from the bytes themselves: the parse, the four iMIP
    answers and the scheduling method (one walk of the calendar parts), OOF's loop-guard answer (the
    header block and that method), and the received-note variant of a message with a winmail.dat.
    Whole-message work, which is why it is a half of its own: a delivery that holds the write lock
    must not do it.

    It fails where :func:`deliver` always did (a message the parser cannot read), and nowhere new:
    OOF's guards, which only run for a mailbox with OOF on and raise on an odd header (a raw 8-bit
    byte in ``Precedence``), are settled here only when they do not raise; otherwise
    ``suppresses_auto_reply`` is None and the OOF hook meets the same error inside its savepoint.

    **The bytes are hashed here** (:class:`Carried`): the message, cut
    at its blank line with its body hashed, and each decoded file, once, so that no row stored from
    this reading hashes them in the write transaction. ``mime`` is the message cut and hashed
    already, when the caller has it (the submission's wire message); ``like`` is another reading of
    the same files (the wire copy beside a Sent copy that keeps the client's Bcc header), whose
    blobs a file with the same bytes is given; ``carry`` False leaves all of it undone, for a
    caller that is about to change the files it holds and calls :meth:`PreparedDelivery.carry` when
    it has done.
    """
    read = read_for(raw_mime, reading, fallback, why="a copy of it")
    parsed = read.parsed
    calendar = read.calendar()
    note_reading, outcome = unwrapped_copy(parsed, raw_mime, top_of=read.top_tnef)
    note = None
    if outcome.unwrapped or outcome.opaque:
        expansion = (
            build_tnef_expansion(raw_mime, outcome, note_reading) if outcome.unwrapped else None
        )
        note = ReceivedNote(note_reading, outcome, expansion)
    from .oof import _suppresses_auto_reply  # lazy: oof imports this module

    suppresses: bool | None
    try:
        suppresses = _suppresses_auto_reply(raw_mime, calendar.method)
    except Exception:  # noqa: BLE001 - the hook asks again where it always asked, in its savepoint
        suppresses = None
    prepared = PreparedDelivery(
        raw=raw_mime,
        parsed=parsed,
        request=calendar.request,
        cancellation=calendar.cancellation,
        counter=calendar.counter,
        reply=calendar.reply,
        suppresses_auto_reply=suppresses,
        received_note=note,
        reading=read,
    )
    return prepared.carry(mime, like=like) if carry else prepared


def file_sent_copy(
    session: Session,
    mailbox: Mailbox,
    message: bytes,
    *,
    blind: Iterable[tuple[str, str]] = (),
    folder: Folder | None = None,
    config: Config | None = None,
    prepared: PreparedDelivery | None = None,
) -> Item:
    """File the Sent copy of a message that was just sent, and return it.

    ``message`` is the wire message (the Bcc header already stripped), delivered into ``folder``
    or, when that is ``None``, ``mailbox``'s Sent role. ``blind`` is the ``(address, display name)``
    of each Bcc person: the wire message does not name them, so they live on the copy as BCC
    recipient rows only ([MS-OXOMSG] 2.2.1.3: the sender's own copy keeps its Bcc recipients, which
    the iPhone serves as ``email2:Bcc`` and the Mac as ``t:BccRecipients``). The rows are appended
    exactly as given: no dedupe, no reordering, no change-number bump, so a caller copying a draft's
    rows (EWS SendItem, the web Send) gets what it copied.

    ``prepared`` is the reading of ``message`` when the caller holds it already (the
    send has read its wire bytes once, for every copy): it must be the reading of exactly those
    bytes, and is refused otherwise rather than stored under bytes it did not read.
    """
    if prepared is None:
        copy = deliver(
            session, mailbox, message, folder_role=SpecialFolder.SENT, folder=folder, config=config
        )
    else:
        if prepared.raw is not message and prepared.raw != message:
            raise ValueError("the prepared reading is not a reading of this message")
        copy = store_delivery(
            session,
            mailbox,
            prepared,
            folder_role=SpecialFolder.SENT,
            folder=folder,
            config=config,
        )
    for address, display_name in blind:
        copy.recipients.append(
            Recipient(
                recipient_type=RecipientType.BCC,
                email_address=address,
                display_name=display_name,
            )
        )
    return copy


def deliver(
    session: Session,
    mailbox: Mailbox,
    raw_mime: bytes,
    *,
    folder_role: SpecialFolder = SpecialFolder.INBOX,
    folder: Folder | None = None,
    received_at: datetime | None = None,
    hooks: bool = True,
    wake: list[tuple[int, int]] | None = None,
    config: Config | None = None,
) -> Item:
    """Deliver ``raw_mime`` into a mailbox folder and return the created item.

    ``folder`` (when given) names the exact destination — EWS CreateItem saves
    into an arbitrary SavedItemFolderId — overriding ``folder_role``.

    A ``method=REQUEST`` meeting invite arriving in the Inbox also auto-places a
    tentative appointment on the mailbox's calendar. Only genuine inbound
    delivery to the Inbox qualifies: the organizer's Sent copy
    (``folder_role=SENT``) and an EWS save into an explicit ``folder`` do not. A
    *resource* (Room) mailbox instead auto-books and replies ACCEPTED/DECLINED
    (:func:`pyexchangeserver.meetings.auto_accept_resource`) rather than leaving
    the invite pending an RSVP.

    A meeting REQUEST or CANCEL is a meeting message only when it comes from the meeting's
    ORGANIZER (or the delegate its ``SENT-BY`` names, :func:`_from_organizer`); from anybody else
    -- an attendee's forward, a stranger who holds the UID -- it files as an ordinary note and
    never touches a calendar. An update older than the calendar copy (SEQUENCE, then DTSTAMP) is
    filed too, but not applied, and nothing is ever applied over a meeting this mailbox organizes.

    ``hooks`` is the delivery-time hook seam: ``True`` (the default every primary
    delivery uses) admits the auto-reply/fan-out hooks; ``False`` marks a
    secondary, server-generated delivery — an OOF auto-reply or a delegate copy —
    so those hooks never re-enter on it (loop safety). On an Inbox delivery with
    ``hooks`` on, the :func:`pyexchangeserver.oof.maybe_oof_reply` engine may
    auto-reply to the sender; the delegate meeting-message fan-out (a later B4
    item) rides the same seam. The whole hook block runs inside a SAVEPOINT, so a
    misbehaving hook never bounces the primary delivery.

    ``wake`` — when a list is passed — collects the ``(mailbox_id, folder_fid)``
    wake keys for any secondary local delivery the hooks made, so the caller can
    notify a waiting Ping/IDLE on those recipients. Callers that do not care (the
    default ``None``) discard the keys; the SMTP ingress passes its ``keys`` list.

    ``config`` is threaded into the delivery-time inbox-rule engine
    (:func:`pyexchangeserver.rules.engine.maybe_apply_rules`) as the SRS source
    for a RedirectToRecipients action. ``None`` (the default) means a redirect
    rule cannot fire on this delivery — a documented non-goal for callers other
    than the SMTP inbound path (``smtp/inbound.py``), which is the primary
    redirect trigger and passes its live config.

    A rule's forward, redirect or reply is RECORDED in the caller's transaction (an outbound row
    in the state ``composing``) and composed after it commits, outside the write lock
    (:mod:`pyexchangeserver.pendingsend`). A caller that delivers and then
    commits calls :func:`pyexchangeserver.pendingsend.compose_pending_sends` with its session once
    it has (inbound SMTP, authenticated submission, an EAS or EWS send that delivers locally); the
    web's Send, which is not given its session, carries the recorded sends out of its commit and
    composes them with :func:`pyexchangeserver.pendingsend.compose_sends` once its write has
    returned; one that does neither leaves the row to the relay, whose next pass
    composes it from the stored message.

    .. warning::
       The returned :class:`Item` may be session-deleted by the time this
       returns: the delegate meeting-message fan-out tombstones the
       owner's own copy on the ``DelegatesOnly`` suppression path once a delegate
       copy is stored. Every current ``into_inbox`` caller that can reach
       suppression (``smtp/submission.py``, ``meetings.py`` local-attendee
       delivery) ignores the return; do NOT start consuming it on such a path
       without re-checking this seam.
    """
    return store_delivery(
        session,
        mailbox,
        prepare_delivery(raw_mime),
        folder_role=folder_role,
        folder=folder,
        received_at=received_at,
        hooks=hooks,
        wake=wake,
        config=config,
    )


def store_delivery(
    session: Session,
    mailbox: Mailbox,
    prepared: PreparedDelivery,
    *,
    folder_role: SpecialFolder = SpecialFolder.INBOX,
    folder: Folder | None = None,
    received_at: datetime | None = None,
    hooks: bool = True,
    wake: list[tuple[int, int]] | None = None,
    config: Config | None = None,
    external: bool = False,
    from_aligned: bool = False,
) -> Item:
    """File ``prepared`` in a mailbox folder and return the created item: the half of
    :func:`deliver` that needs the database, in the order ``deliver`` always did it.

    ``external``: the message came from outside on port 25 (the MX path), which authenticated no
    one: a Room mailbox does not book itself for it. Out-of-Office requires ``from_aligned``
    on this path, the receiving server's SPF or DKIM result for the From domain.

    ``deliver`` documents every keyword and what the delivery does (the meeting placement, the
    hooks, the returned item that may be deleted again). This takes the reading
    (:func:`prepare_delivery`) instead of the bytes, and makes nothing of the message again: the
    folder, who sent a meeting message (:func:`_from_organizer`), its MeetingMessageType before the
    placement, the thread, the item with THIS copy's rows, the winmail.dat record, the placement,
    then the hooks. ``prepared`` is not changed -- the same reading may be stored into any number of
    mailboxes and folders -- and every copy gets its own rows (a request with no UID is given
    one per copy, as two deliveries of it would).
    """
    into_inbox = folder is None and folder_role == SpecialFolder.INBOX
    if folder is None:
        folder = folder_by_role(session, mailbox.id, folder_role)
        if folder is None:  # pragma: no cover - default folders always exist
            raise LookupError(f"mailbox {mailbox.id} has no {folder_role.value} folder")

    raw_mime = prepared.raw
    parsed = prepared.parsed

    # An arriving text/calendar; method=REQUEST turns the mail into a meeting request
    # ([MS-OXCICAL]); EAS surfaces it as email:MeetingRequest ([MS-ASEMAIL] 2.2.2.48).
    request = prepared.request
    cancel = prepared.cancellation
    event = request if request is not None else cancel or {}
    # Mail from port 25 that names one of our own domains as its sender can only be a forgery (our
    # users send through submission, which does not come here as ``external``): the From is
    # protected there by DMARC alone, which the documented p=none does not enforce.
    spoofs_local = external and _claims_hosted_sender(session, parsed)
    if (request is not None or cancel is not None) and (
        spoofs_local
        or not (
            _from_organizer(session, mailbox, parsed, event)
            and _organizer_of_held_copy(session, mailbox, event)
        )
    ):
        # A REQUEST or CANCEL speaks for the meeting only from the ORGANIZER (or the delegate its
        # SENT-BY names): anyone else holding the UID -- an attendee's forward, a looped copy, a
        # stranger -- cannot place, rewrite or cancel someone's meeting by mailing its UID
        # (RFC 6047 section 3, RFC 5546 section 1.4), nor can one who names themself the
        # organizer of a meeting the calendar already holds from somebody else. It files as
        # ordinary mail, calendar part and all, and the calendar copy is left alone.
        logger.info(
            "iMIP: a meeting message from a sender who is not its organizer was filed as mail"
        )
        request = cancel = None
    answer: MeetingReply | None = None  # who answered which meeting (a REPLY, or a COUNTER)
    proposal: tuple[str, str] | None = None  # the new time a COUNTER proposes with its answer
    if request is not None:
        message_class = _MEETING_REQUEST_CLASS
        properties = _meeting_request_properties(request, parsed)
        # MeetingMessageType ([MS-ASEMAIL] 2.2.2.47) is derived only for genuine
        # inbound delivery: the organizer's Sent copy must not self-match its own
        # calendar and read as an update. Derived here, before the tentative
        # placement below refreshes/creates the appointment (which would otherwise
        # make every invite look like a full update).
        if into_inbox:
            properties.append(
                _uni(
                    MEETING_MESSAGE_TYPE_KEY,
                    _derive_meeting_message_type(session, mailbox, request),
                )
            )
    elif cancel is not None and cancel.get("uid"):
        # A method=CANCEL for a correlatable meeting files as a cancellation
        # ([MS-OXWSMTGS] §2.2.4.11). A UID-less CANCEL cannot correlate — a
        # fabricated UID would mis-mark another meeting — so it falls through to
        # the plain-email else branch and files as IPM.Note; the Canceled class is
        # only ever assigned together with a stored eas:Calendar:UID.
        message_class = _MEETING_CANCEL_CLASS
        properties = _meeting_cancel_properties(cancel)
    elif (counter := prepared.counter) is not None:
        # A new-time proposal files as a MeetingResponse carrying ProposedStart/End, of the class
        # its PARTSTAT gives it ([MS-OXCICAL] 2.1.3.1.1.1: COUNTER;TENTATIVE is Resp.Tent, and the
        # PARTSTAT of a COUNTER is exported from the response's class, 2.1.3.1.1.20.2.3): Outlook's
        # Propose New Time is a tentative response, but "Decline and propose a new time" is a
        # decline and an Accept that proposes a time stays an Accept. No PARTSTAT (or one that is
        # no answer) reads as the tentative response a bare proposal is.
        counter_partstat = counter.get("partstat", "")
        if counter_partstat not in _RESP_CLASS_BY_PARTSTAT:
            counter_partstat = "TENTATIVE"
        message_class = _RESP_CLASS_BY_PARTSTAT[counter_partstat]
        properties = _meeting_counter_properties(counter)
        if counter.get("dtstart") and counter.get("dtend"):
            proposal = (counter["dtstart"], counter["dtend"])
        answer = MeetingReply(
            counter_partstat,
            counter.get("attendee", ""),
            counter.get("uid", ""),
            counter.get("recurrenceid", ""),
            sequence_of(counter),
            dtstamp_of(counter),
        )
    elif (reply := prepared.reply) is not None:
        message_class = _RESP_CLASS_BY_PARTSTAT.get(reply.partstat, "IPM.Schedule.Meeting.Resp.Pos")
        properties = _meeting_reply_properties(reply)
        answer = reply
    else:
        message_class = "IPM.Note"
        properties = []
    if spoofs_local and answer is not None:
        # an attendee's answer (or counter-proposal) from a forged own-domain sender changes no
        # calendar: it is filed as the mail it is
        logger.info(
            "iMIP: a meeting answer claiming a hosted sender arrived from outside; not applied"
        )
        answer = proposal = None

    recipients: list[Recipient] = []
    if parsed.sender is not None:
        recipients.append(
            Recipient(
                recipient_type=RecipientType.ORIG,
                email_address=parsed.sender.address,
                display_name=parsed.sender.name,
            )
        )
    # Send-on-behalf: the distinct Sender is stored alongside the From (ORIG) so
    # the two identities round-trip back onto <t:Sender>/<t:From> on read.
    if parsed.actual_sender is not None:
        recipients.append(
            Recipient(
                recipient_type=RecipientType.SENDER,
                email_address=parsed.actual_sender.address,
                display_name=parsed.actual_sender.name,
            )
        )
    for address in parsed.to:
        recipients.append(
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=address.address,
                display_name=address.name,
            )
        )
    for address in parsed.cc:
        recipients.append(
            Recipient(
                recipient_type=RecipientType.CC,
                email_address=address.address,
                display_name=address.name,
            )
        )
    # Reply-To ([RFC 5322] 3.6.2): where a reply is addressed (a mailing list's address, say),
    # kept as REPLY_TO rows so EAS ([MS-ASEMAIL] email:ReplyTo) and EWS (t:ReplyTo) both serve it.
    for address in parsed.reply_to:
        recipients.append(
            Recipient(
                recipient_type=RecipientType.REPLY_TO,
                email_address=address.address,
                display_name=address.name,
            )
        )

    # Outlook's winmail.dat: unwrapped into attachment rows for a received note (the message bytes
    # stored below stay exactly as received); any TNEF part that stays opaque is reported loudly
    # (owner ruling) -- the client-visible content is then incomplete. A Sent copy or a draft is
    # authored here, not received: EWS SendItem appends every attachment row past the MIME's own
    # parts, so expanded rows on a draft would be sent twice. The unwrapping itself was done
    # beforehand, on a copy of the reading (:class:`ReceivedNote`): this decides whether THIS copy
    # takes it.
    expansion: TnefExpansion | None = None
    opaque: list[tuple[ParsedAttachment, str]]
    if message_class == "IPM.Note" and folder.special_role not in _AUTHORED_ROLES:
        note = prepared.received_note
        if note is None:  # no winmail.dat in the message
            opaque = []
        else:
            parsed, expansion = note.parsed, note.expansion
            if note.outcome.unwrapped:
                logger.info(
                    "TNEF (winmail.dat) unwrapped: %d part(s), %d attachment(s) extracted",
                    note.outcome.unwrapped,
                    note.outcome.extracted,
                )
            opaque = note.outcome.opaque
    else:
        opaque = [(att, "not a received note") for att in parsed.attachments if is_tnef(att)]
    for _part, reason in opaque:
        logger.warning(
            "TNEF (winmail.dat) attachment stored unparsed from %s — message %s; "
            "attachments inside are inaccessible to clients "
            "(%s)",
            _one_line(parsed.sender.address if parsed.sender is not None else "<unknown sender>"),
            _message_handle(parsed),
            reason,
        )

    # (a file is given as the blob it was hashed to when the reading was made, if it was, and the
    # flush puts it without hashing it again: the same bytes are in the rows of every copy)
    carried = prepared.carried
    attachments = [
        Attachment(
            name=att.name,
            content_type=att.content_type,
            content_id=att.content_id,
            is_inline=att.is_inline,
            content=carried.file(att),
            size=len(att.content),
        )
        for att in parsed.attachments
    ]

    # Hoist the receive stamp so the minted ConversationIndex and the stored
    # date_received are the SAME datetime (a second now() would make the byte
    # -identity assertions flake across a second boundary). Runs for every
    # deliver() — inbound, local fan-out, Sent/Drafts copies —
    # deliberately NOT gated on into_inbox: those copies must thread too, and this
    # single seam is the whole "where does the Sent-copy stamp go" answer.
    received = received_at or datetime.now(UTC)
    conversation_id, conversation_index = _conversation_for(session, mailbox, parsed, received)
    item = create_item(
        session,
        folder=folder,
        # A Sent copy is authored by the mailbox owner and is therefore already
        # read — a sent message must never show as unread. Inbound and every other
        # deliver() destination keep create_item's unread default.
        is_read=folder.special_role == SpecialFolder.SENT.value,
        message_class=message_class,
        subject=parsed.subject,
        date_received=received,
        date_sent=parsed.date_sent,
        internet_message_id=parsed.internet_message_id,
        conversation_id=conversation_id,
        conversation_index=conversation_index,
        native_body_type=parsed.native_body_type,
        body=parsed.native_body,
        body_preview=parsed.body_preview,
        size=parsed.size,
        mime_blob=carried.message(raw_mime),
        recipients=recipients,
        attachments=attachments,
        properties=properties,
    )
    if expansion is not None:
        # Leave the record the clients that read MIME (macOS Mail, an EAS Type 4 body) are served
        # the expansion by. The stored bytes above stay as received.
        add_tnef_expansion(item, expansion)
    if request is not None and into_inbox and hooks:
        # ``hooks`` gates placement too: a secondary, server-generated
        # delivery (an OOF reply, a delegate meeting-message copy) carries
        # ``hooks=False`` and must NOT place a tentative appointment on the
        # recipient's calendar nor trigger a Room auto-accept — a delegate's copy
        # of an ``IPM.Schedule.Meeting.Request`` is informational only.
        # A RECURRENCE-ID override REQUEST (B3.3) carries the ``recurrenceid`` signal;
        # both placement branches must merge it WITHOUT collapsing the stored series.
        override_only = bool(request.get("recurrenceid"))
        if mailbox.is_resource and external:
            # A room books itself only for its own organization, as Exchange's resource
            # mailboxes do by default (external meeting messages are not processed): mail from
            # outside on port 25 authenticated no one, and its ORGANIZER may be anybody. The
            # invitation stays in the room's Inbox for a person to answer.
            logger.info("room %s did not book an invitation from outside", mailbox.id)
        elif mailbox.is_resource:
            # A room auto-books and replies on delivery instead of holding a
            # tentative RSVP. Imported lazily: meetings.py imports this module, so
            # a top-level import would cycle (both are fully loaded by call time).
            from .meetings import auto_accept_resource

            auto_accept_resource(session, mailbox, item, override_only=override_only)
        else:
            _place_tentative_appointment(session, mailbox, item, override_only=override_only)
            retire_superseded_requests(session, mailbox, item)
    elif cancel is not None and cancel.get("uid") and into_inbox:
        # An inbound CANCEL marks the attendee's (or room's) copy cancelled by UID;
        # it never places or books an appointment (mark, never delete/book). A CANCEL for
        # ONE occurrence (RECURRENCE-ID -- an organizer deleting a single instance, which
        # this server now sends) must NOT cancel the whole series: it is recorded as a
        # deleted exception on the series, which stays.
        occurrences: dict[str, str] = {}
        if cancel.get("recurrenceid"):
            for named, entry in _load_exceptions_json(cancel.get("exceptions")).items():
                title = entry.get("Subject") if isinstance(entry, dict) else None
                occurrences[named] = str(title or "")
            gone = _cancel_occurrences(session, mailbox, item, occurrences)
            if gone is not None and wake is not None:
                wake.append((mailbox.id, gone.folder.fid))
        else:
            _mark_appointment_cancelled(session, mailbox, item, summary=cancel.get("summary", ""))
        if hooks and (occurrences or not cancel.get("recurrenceid")):
            # ...and the invitations it cancels leave the Inbox, as an update's predecessor does.
            # (One that names an occurrence by what is no time cancels nothing.)
            retire_cancelled_requests(session, mailbox, item, occurrences)
    elif answer is not None and into_inbox and hooks:
        # An attendee's answer reaches the ORGANIZER's calendar: the meeting shows who accepted
        # ([MS-OXWSMTGS] §2.2.4.13 t:ResponseType), but only the attendee who SENT it is tracked
        # (the From must be the ATTENDEE it names, as Exchange does -- meetings.apply_attendee_
        # response). A secondary copy (hooks=False -- a delegate's) never touches a calendar.
        # Imported lazily: meetings.py imports this module.
        from .meetings import apply_attendee_response

        changed = apply_attendee_response(
            session,
            mailbox,
            uid=answer.uid,
            attendee=answer.attendee,
            partstat=answer.partstat,
            sender=parsed.sender.address if parsed.sender is not None else "",
            recurrence_id=answer.recurrence_id,
            when=received,
            sequence=answer.sequence,
            dtstamp=answer.dtstamp,
            proposal=proposal,
        )
        if changed is not None and wake is not None:
            wake.append((mailbox.id, changed.folder.fid))

    if hooks and into_inbox:
        # Delivery-time inbox rules ([MS-OXORULE] engine over the [MS-OXWSRULES]
        # -written InboxRule rows). Runs in its OWN, INDEPENDENT SAVEPOINT
        # — deliberately SEPARATE from the OOF/fan-out savepoint below, never
        # nested in or sharing its try/except: two independent best-effort
        # engines must never share one all-or-nothing. An OOF uq_oof_reply_log
        # IntegrityError must not roll back a completed rule move, and a failing
        # rule action (e.g. a Move to a since-deleted folder) must not roll back
        # a committed OOF reply and its reply-once row. A rules failure rolls
        # back ONLY this savepoint, is logged, and never re-raises — delivery
        # must complete. The engine gates itself to non-meeting IPM.Note items,
        # so a rule move/delete can never strand the tentative placement above
        # (:758) or race the DelegatesOnly owner-copy delete in the fan-out
        # below. The hooks gate keeps secondary (hooks=False) deliveries from
        # ever running rules (loop safety).
        rules_savepoint = session.begin_nested()
        try:
            # Lazy: the engine imports ews.aqs, whose package init pulls in the
            # operation modules that import this module (createitem) — a
            # top-level import here would cycle.
            from .rules.engine import maybe_apply_rules

            # A rule that forwards or copies the message reads it off the stored item. A large one
            # was written with blob I/O and its rows have let go of the bytes (create_item): the
            # bytes this delivery still holds are put back on them for the rules, as they always
            # read them, and not loaded from the database a second time.
            held = [
                (row, att.content) for row, att in zip(attachments, parsed.attachments, strict=True)
            ]
            with holding(item, raw_mime, held):
                # A rule's forward, redirect or reply is only RECORDED here, as a ``composing``
                # outbound row: the message is composed after the
                # transaction commits, by the caller of this delivery (``compose_pending_sends``)
                # or else by the relay, so that no composition holds the write lock. ``suppressed``
                # is the reading's own answer of the autoresponder guards for the reply action,
                # and the reading handed over is the one of the STORED bytes (not the variant a
                # winmail.dat's expansion makes): an inline forward reads its preamble and body
                # from it instead of parsing the message again.
                sends = maybe_apply_rules(
                    session,
                    mailbox,
                    item,
                    prepared.parsed,
                    config=config,
                    suppressed=prepared.suppresses_auto_reply,
                )
            rules_savepoint.commit()
            if sends:
                # Noted only once the savepoint is released: a rules pass that raised rolled its
                # rows back, and the caller must not try to compose rows that are not there.
                from .pendingsend import note_pending_sends  # lazy, as the engine is

                note_pending_sends(session, sends)
        except Exception:
            rules_savepoint.rollback()
            logger.exception(
                "inbox-rule evaluation failed for mailbox %s — sender '%s', message %s; "
                "primary delivery is unaffected",
                mailbox.id,
                _one_line(
                    parsed.sender.address if parsed.sender is not None else "<unknown sender>"
                ),
                _message_handle(parsed),
            )

        # Delivery-time hook seam (B4). A genuine inbound Inbox delivery may spawn
        # secondary, server-generated deliveries: an OOF auto-reply to the sender,
        # and delegate meeting-message copies. Every such delivery is itself a
        # deliver() call with hooks=False, so it never re-enters this seam — an
        # OOF-replies-to-OOF or delegate-refans loop is a release blocker
        # ([RFC 3834] §2 loop suppression).
        #
        # Isolation: the entire block runs in a SAVEPOINT. The primary delivery is
        # already stored above and commits regardless; a hook that raises (a bug,
        # or the belt-and-braces uq_oof_reply_log IntegrityError under a concurrent
        # duplicate) rolls the savepoint back to ZERO writes — no orphaned reply-log
        # row silently muting a sender, no half-finished fan-out (no 1-of-2 delegate
        # copies, no owner copy tombstoned without its delegate copies) — and never
        # bounces real mail. Errors are logged, never swallowed silently.
        savepoint = session.begin_nested()
        try:
            from .oof import maybe_oof_reply  # lazy: oof imports this module
            from .pendingsend import composes_after_commit, note_pending_sends  # lazy, as above

            # The reply is only RECORDED here when the caller of this delivery composes after its
            # commit: the decision and the once-per-sender record are
            # this transaction's, the OOF text is read and the reply made after it.
            replies: list[PendingSend] | None = [] if composes_after_commit(session) else None
            keys = []
            if not external or from_aligned:
                keys = maybe_oof_reply(
                    session,
                    mailbox,
                    raw_mime,
                    parsed,
                    prepared.suppresses_auto_reply,
                    replies,
                    item.id,
                )
            # Delegate meeting-message fan-out ([MS-OXODLGT]/[MS-OXWSDLGM]):
            # a meeting message delivered to a user mailbox is copied to
            # its receive-copies delegates. Rooms auto-process rather than route.
            if item.message_class.startswith("IPM.Schedule.Meeting") and not mailbox.is_resource:
                keys = keys + _fan_out_meeting_message(session, mailbox, item, prepared)
            savepoint.commit()
            if replies:
                # Noted only once the savepoint is released, as the rules' sends are: a hook that
                # raised rolled its rows back, and the caller must not compose rows that are gone.
                note_pending_sends(session, replies)
        except Exception:
            savepoint.rollback()
            logger.exception(
                "delivery hook failed for mailbox %s — sender '%s', message %s; "
                "primary delivery is unaffected",
                mailbox.id,
                _one_line(
                    parsed.sender.address if parsed.sender is not None else "<unknown sender>"
                ),
                _message_handle(parsed),
            )
            keys = []
        # wake is None on every caller except the SMTP ingress; the keys are then
        # deliberately discarded (next-poll lag), never `wake.extend` on a None.
        if wake is not None:
            wake.extend(keys)
    return item


def _fan_out_meeting_message(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    prepared: PreparedDelivery,
) -> list[tuple[int, int]]:
    """Copy a meeting message just delivered to ``mailbox`` to its delegates.

    The delivery-time half of the [MS-OXODLGT]/[MS-OXWSDLGM] delegate rule: when
    a mailbox has delegate grants flagged ``receive_copies_of_meeting_messages``,
    each such delegate gets an informational copy of an inbound meeting message
    (``IPM.Schedule.Meeting.*`` — ``.Request``, ``.Canceled``, ``.Resp.*``), and
    under the ``DelegatesOnly`` policy the owner's own inbox copy is tombstoned
    once at least one delegate copy is stored. Returns the ``(mailbox_id,
    inbox_fid)`` wake keys for the copies made (empty when nothing fanned out).

    Only ever called from the ``hooks and into_inbox`` seam for a non-resource
    mailbox on an ``IPM.Schedule.Meeting`` item, inside that seam's SAVEPOINT so
    the fan-out and any owner-copy suppression are all-or-nothing. Every copy is
    delivered ``hooks=False`` (loop safety): a delegate's copy must
    not re-fan, place a tentative appointment on the delegate's calendar, or
    trigger a Room auto-accept. Every copy is stored from the SAME reading
    (``prepared``, the one the owner's copy was stored from): the message is not read
    again for each delegate.

    Loop/duplicate guards, each canonicalizing identity via ``user_by_address``
    (primary OR alias, case-folded — never raw string equality):

    * ``NoForward`` policy -> no fan-out at all;
    * delegate == owner (a self-grant) -> skip (never self-copy);
    * delegate == sender -> skip (the delegate sent it; no bounce-back);
    * delegate already a direct To/Cc recipient -> skip (they got it directly;
      a second copy would share the original Message-ID).
    """
    scope = mailbox.deliver_meeting_requests
    if scope == "NoForward":
        return []

    parsed = prepared.parsed
    # Sender identity for the delegate==sender loop guard.
    sender_user = None
    if parsed.sender is not None and parsed.sender.address:
        sender_user = user_by_address(session, parsed.sender.address)

    # Local users named directly on To/Cc — the double-copy guard. The organizer
    # commonly invites the owner and a delegate on the same message; the delegate
    # already has a direct copy (its own envelope delivery), so the fan-out must
    # not hand them a second item with the same Message-ID. An external (None)
    # resolution never matches a grantee.
    direct_recipient_ids: set[int] = set()
    for addr in list(parsed.to) + list(parsed.cc):
        if not addr.address:
            continue
        recipient_user = user_by_address(session, addr.address)
        if recipient_user is not None:
            direct_recipient_ids.add(recipient_user.id)

    keys: list[tuple[int, int]] = []
    for grant in list_delegates(session, mailbox.id):
        if not grant.receive_copies_of_meeting_messages:
            continue
        if grant.grantee_user_id == mailbox.owner_user_id:
            continue
        if sender_user is not None and sender_user.id == grant.grantee_user_id:
            continue
        if grant.grantee_user_id in direct_recipient_ids:
            continue
        grantee = session.get(User, grant.grantee_user_id)
        if grantee is None or grantee.mailbox is None:  # pragma: no cover - FK guarantees a user
            continue
        delegate_mailbox = grantee.mailbox
        inbox = folder_by_role(session, delegate_mailbox.id, SpecialFolder.INBOX)
        if inbox is None:  # pragma: no cover - default folders always exist
            continue
        # hooks=False: informational copy only — no re-fan, no tentative placement
        # on the delegate's calendar, no Room auto-accept.
        delegate_copy = store_delivery(session, delegate_mailbox, prepared, hooks=False)
        # ...and says so: EWS ``t:IsDelegated`` ([MS-OXWSMTGS] 2.2.4.15, "a meeting message that
        # belongs to a mailbox of an account that has delegate access").
        _set_prop_by_key(delegate_copy, DELEGATE_COPY_KEY, "1")
        keys.append((delegate_mailbox.id, inbox.fid))

    # Owner-inbox suppression (DelegatesOnly, honoring deliver_meeting_requests).
    # FINAL statement: tombstone the owner copy ONLY after every intended delegate
    # copy is stored (``keys`` non-empty), and NEVER for a ``.Resp.*`` — the owner
    # is the organizer of a response and must keep it. Zero delegates or every
    # delegate skipped leaves ``keys`` empty and the owner copy untouched: the
    # model default is "DelegatesOnly", so a delegate-less mailbox must not lose
    # its invites. The tentative appointment placed earlier stays on the owner's
    # calendar (delegates manage it).
    is_response = item.message_class.startswith("IPM.Schedule.Meeting.Resp")
    if scope == "DelegatesOnly" and keys and not is_response:
        delete_item(session, item)
    return keys
