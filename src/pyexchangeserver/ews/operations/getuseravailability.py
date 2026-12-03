"""GetUserAvailability ([MS-OXWAVLS] §3.1.4.1) — free/busy from stored calendar.

For each requested MailboxData the server reads that mailbox's Calendar folder,
selects the appointments overlapping the request's TimeWindow, and returns a
FreeBusyView (RequestedView type) carrying a CalendarEventArray of their
Start/End/BusyType. A recurring meeting contributes one event per occurrence in the window
(moved and deleted occurrences honoured, expansion bounded); the selection and the merged-digit
string live in :mod:`pyexchangeserver.freebusy`, shared with EAS ResolveRecipients. Free/busy
visibility follows the calendar's Default-principal
folder ACL (``get_folder_permission``): a calendar whose Default is ``None`` (or
a mailbox that does not exist) yields an empty ``None`` view rather than leaking
events — the graceful degrade macOS Calendar expects.

Time zone ([MS-OXWAVLS] 3.1.4.1.3.19): "The TimeZone element in the GetUserAvailabilityRequest
WSDL message represents the time zone in which the DateTime values in the request are specified.
The DateTime values that are returned by this protocol are also in this time zone." So a
zone-less TimeWindow value is LOCAL to the request's ``t:TimeZone`` (its rules apply on the date
in question, so a window across a clock change converts each end with the offset then in force),
a value that carries ``Z`` or an offset is read as given, and -- the other half of the sentence --
the CalendarEvent times come back as zone-less local times in that zone, as the spec's own example
response writes them (``<StartTime>2008-01-21T11:30:00</StartTime>``). The MergedFreeBusy digits
are slots of the requested interval counted in elapsed time from the window's start. No usable
``t:TimeZone`` (or one that is plain UTC, as a client with no zone to name sends) is UTC: zone-less
window values are UTC and the CalendarEvent times keep their ``Z``, exactly as before.

The request root on the wire is ``m:GetUserAvailabilityRequest`` and the response
carries ``m:FreeBusyResponseArray`` (the availability protocol predates the common
response-message pattern): ONE ``m:FreeBusyResponse`` per ``t:MailboxData``, in request order, so a
client matches answers to attendees by position ([MS-OXWAVLS] §3.1.4.1.3.2).

Per [MS-OXWAVLS] the merged string (``t:MergedFreeBusy``) is present for ``MergedOnly``,
``FreeBusyMerged`` and ``DetailedMerged``, over slots of ``MergedFreeBusyIntervalInMinutes`` --
default 30, valid 5..1440; ``MergedOnly`` carries no ``CalendarEventArray``. What cannot be answered
is an Error ``ResponseMessage`` with a ``None`` view for that mailbox alone, with the code the
specification names: ``ErrorMailRecipientNotFound`` (no such mailbox -- its own example 4.4.2),
``ErrorNoFreeBusyAccess`` (its calendar's Default principal may not see free/busy),
``ErrorInvalidMergedFreeBusyInterval`` and ``ErrorInvalidFreeBusyViewType`` (a bad request
option), ``ErrorMissingEmailAddress`` (a ``MailboxData`` with no address).

Two limits keep an answer from growing without bound, each answered the way the specification
says. A request is answered for the first ``MAX_MAILBOX_DATA`` entries ([MS-OXWAVLS]: "restricts
the total number of MailboxData elements to 100 entries by default"); each entry after them gets
``ErrorMailboxDataArrayTooBig`` ([MS-OXWSCDATA]: "more than 100 entries are supplied"). A mailbox
whose calendar holds more than ``MAX_EVENTS_PER_MAILBOX`` events in the window, in any view, gets
``ErrorResultSetTooBig`` ([MS-OXWSCDATA]: "the number of calendar entries for a given recipient
exceeds the allowed limit of 1000. Reduce the window and try again"); its calendar is read only as
far as that, however many series it holds. A calendar named twice (in another case, by an alias) is
read once.
"""

from __future__ import annotations

from datetime import datetime
from xml.etree.ElementTree import Element

from sqlalchemy.orm import Session

from ...content.calzone import CalendarZone, zone_for_rules
from ...content.recurrence import parse_instant
from ...content.wintz import TimeZoneRules, local_compact
from ...freebusy import (
    MAX_MERGED_INTERVAL_MINUTES,
    MAX_MERGED_SLOTS,
    MIN_MERGED_INTERVAL_MINUTES,
    NO_ACCESS,
    busy_events,
    merged_bitmap,
    readable_calendar,
)
from ...store import Folder
from ..fieldmaps import _parse_ews_datetime
from ..soap import first_child, local_name, response_head
from ..timezones import localize_naive, rules_from_serializable_time_zone
from .base import EwsContext, operation

#: Kept under the names this module has always exported (the bitmap and its slot cap now live in
#: :mod:`pyexchangeserver.freebusy`, shared with EAS ResolveRecipients).
_MAX_MERGED_SLOTS = MAX_MERGED_SLOTS
_merged_bitmap = merged_bitmap

#: RequestedView values that carry per-event detail (a CalendarEventArray).
_DETAIL_VIEWS = frozenset({"FreeBusy", "FreeBusyMerged", "Detailed", "DetailedMerged"})

#: Most t:MailboxData entries one request is answered for: [MS-OXWAVLS]'s default of 100.
MAX_MAILBOX_DATA = 100

#: Most events one mailbox's calendar holds in the window, in any view: [MS-OXWSCDATA]'s 1000.
MAX_EVENTS_PER_MAILBOX = 1000


def _text(parent: Element | None, tag: str) -> str | None:
    child = first_child(parent, tag) if parent is not None else None
    return (child.text or "").strip() if child is not None and child.text else None


def _parse_ascii_int(text: str | None) -> int | None:
    """Parse a wire integer that can never raise.

    ``str.isdigit()`` alone is not a safe int() guard: it accepts non-ASCII decimal
    digits Python's decimal-digit tables recognize as digits but that are not the
    plain digits Exchange (or this server) expects, e.g. ``'١٢'`` (Arabic-Indic,
    parses silently as 12 -- sloppy but not a crash) and, worse, digit-*like*
    characters that fail int() outright, e.g. ``'²'`` (superscript two: isdigit() is
    True, ``int('²')`` raises ValueError). Restricting to ``isascii() and isdigit()``
    rejects both classes up front. That alone still isn't quite enough: an all-ASCII
    string of thousands of digit characters is accepted by both checks yet CPython's
    int-string conversion guard (default_max_str_digits, CPython's fix for
    CVE-2020-10735) raises ValueError past ~4300 digits -- so int() stays in a
    try/except as a second line of defense. Returns None for anything that doesn't
    parse, which callers treat the same as a value that was never sent.
    """
    if not text or not text.isascii() or not text.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _request_zone(request: Element) -> tuple[CalendarZone, TimeZoneRules] | None:
    """The request's non-UTC ``t:TimeZone`` as (zone, rules); None when it is absent, unreadable
    or plain UTC (the zone-less reading is then UTC, as it always was)."""
    element = first_child(request, "TimeZone")
    rules = rules_from_serializable_time_zone(element)
    if rules is None or rules.is_utc:
        return None
    zone = zone_for_rules(rules)
    return (zone, rules) if zone is not None else None


def _window_instant(text: str | None, zone: CalendarZone | None) -> datetime | None:
    """One TimeWindow value as an aware UTC instant: zone-less is local to ``zone`` (UTC when
    there is none); ``Z`` and an explicit offset are read as written."""
    value = (text or "").strip()
    return _parse_ews_datetime(localize_naive(value, zone))


#: [MS-OXWAVLS] §3.1.4.1.3.13 MergedFreeBusyIntervalInMinutes: "Default is 30."
DEFAULT_MERGED_INTERVAL_MINUTES = 30

#: The RequestedView values a request may carry (``None`` is valid only in a response).
_REQUESTABLE_VIEWS = frozenset(
    {"MergedOnly", "FreeBusy", "FreeBusyMerged", "Detailed", "DetailedMerged"}
)

#: The views that carry the merged string ([MS-OXWAVLS] t:FreeBusyView/MergedFreeBusy).
_MERGED_VIEWS = frozenset({"MergedOnly", "FreeBusyMerged", "DetailedMerged"})


def _view_options(
    request: Element, zone: CalendarZone | None = None
) -> tuple[str, datetime | None, datetime | None, int | None]:
    """``(view, window start, window end, merged interval)``; the interval is None when the
    request's value is not an integer (an invalid request, see :func:`_option_error`) and the
    default 30 when the request names none."""
    options = first_child(request, "FreeBusyViewOptions")
    window = first_child(options, "TimeWindow") if options is not None else None
    start = _window_instant(_text(window, "StartTime"), zone)
    end = _window_instant(_text(window, "EndTime"), zone)
    view = _text(options, "RequestedView") or "FreeBusy"
    interval_text = _text(options, "MergedFreeBusyIntervalInMinutes")
    interval = (
        DEFAULT_MERGED_INTERVAL_MINUTES
        if interval_text is None
        else _parse_ascii_int(interval_text)
    )
    return view, start, end, interval


def _option_error(view: str, interval: int | None) -> str | None:
    """The response code for a request option the specification rejects, else None."""
    if view not in _REQUESTABLE_VIEWS:
        return "ErrorInvalidFreeBusyViewType"
    if interval is None or not (
        MIN_MERGED_INTERVAL_MINUTES <= interval <= MAX_MERGED_INTERVAL_MINUTES
    ):
        return "ErrorInvalidMergedFreeBusyInterval"
    return None


def _in_request_zone(utc_iso: str, rules: TimeZoneRules | None) -> str:
    """A CalendarEvent time as the response writes it: ``utc_iso`` (``...Z``) unchanged for a UTC
    request, else the zone-less local time in the request's zone (unchanged if it cannot be
    expressed there)."""
    instant = parse_instant(utc_iso)
    if rules is None or instant is None:
        return utc_iso
    try:
        local = local_compact(instant.strftime("%Y%m%dT%H%M%SZ"), rules)
        return datetime.strptime(local, "%Y%m%dT%H%M%S").strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return utc_iso


def _requested_emails(request: Element) -> list[str | None]:
    """One entry per ``t:MailboxData``, in order: its address, or None when it names none (the
    response array answers the request array one for one)."""
    array = first_child(request, "MailboxDataArray")
    emails: list[str | None] = []
    for data in array if array is not None else ():
        if local_name(data.tag) != "MailboxData":
            continue
        emails.append(_text(first_child(data, "Email"), "Address") or None)
    return emails


def _response(response_class: str, code: str, view_type: str, view_body: str = "") -> str:
    """One ``m:FreeBusyResponse``: the ``ResponseMessage`` and the ``FreeBusyView``."""
    head = response_head(response_class, code)
    return (
        "<m:FreeBusyResponse>"
        f'<m:ResponseMessage ResponseClass="{response_class}">{head}</m:ResponseMessage>'
        f"<m:FreeBusyView><t:FreeBusyViewType>{view_type}</t:FreeBusyViewType>"
        f"{view_body}</m:FreeBusyView>"
        "</m:FreeBusyResponse>"
    )


def _error_response(code: str) -> str:
    """An Error answer for one mailbox: no information (the ``None`` view)."""
    return _response("Error", code, "None")


def _free_busy_response(
    view: str,
    events: list[tuple[str, str, str]],
    start: datetime | None,
    end: datetime | None,
    interval: int,
    rules: TimeZoneRules | None = None,
) -> str:
    merged = ""
    if view in _MERGED_VIEWS:
        digits = _merged_bitmap(events, start, end, interval)
        if digits:
            merged = f"<t:MergedFreeBusy>{digits}</t:MergedFreeBusy>"
    array = ""
    if view in _DETAIL_VIEWS:
        rows = "".join(
            f"<t:CalendarEvent><t:StartTime>{_in_request_zone(s, rules)}</t:StartTime>"
            f"<t:EndTime>{_in_request_zone(e, rules)}</t:EndTime>"
            f"<t:BusyType>{b}</t:BusyType></t:CalendarEvent>"
            for s, e, b in events
        )
        array = f"<t:CalendarEventArray>{rows}</t:CalendarEventArray>"
    return _response("Success", "NoError", view, f"{merged}{array}")


def _calendar_response(
    session: Session,
    calendar: Folder,
    view: str,
    start: datetime | None,
    end: datetime | None,
    interval: int,
    rules: TimeZoneRules | None,
) -> str:
    """The answer for a readable ``calendar``: its view of the window, or ErrorResultSetTooBig
    when the window holds more than :data:`MAX_EVENTS_PER_MAILBOX` events of it."""
    events = busy_events(session, calendar, start, end, limit=MAX_EVENTS_PER_MAILBOX)
    if len(events) > MAX_EVENTS_PER_MAILBOX:
        return _error_response("ErrorResultSetTooBig")
    return _free_busy_response(view, events, start, end, interval, rules)


@operation("GetUserAvailabilityRequest")
def handle_get_user_availability(ctx: EwsContext) -> str:
    request_zone = _request_zone(ctx.request)
    zone, rules = request_zone if request_zone is not None else (None, None)
    view, start_w, end_w, interval = _view_options(ctx.request, zone)
    option_error = _option_error(view, interval)
    # By calendar: one named twice (in another case, or by an alias) is read once.
    answers: dict[int, str] = {}
    responses: list[str] = []
    for position, address in enumerate(_requested_emails(ctx.request)):
        if position >= MAX_MAILBOX_DATA:
            responses.append(_error_response("ErrorMailboxDataArrayTooBig"))
        elif address is None:
            responses.append(_error_response("ErrorMissingEmailAddress"))
        elif option_error is not None:
            responses.append(_error_response(option_error))
        else:
            calendar, reason = readable_calendar(ctx.session, address)
            if calendar is None:
                responses.append(
                    _error_response(
                        "ErrorNoFreeBusyAccess"
                        if reason == NO_ACCESS
                        else "ErrorMailRecipientNotFound"
                    )
                )
                continue
            assert interval is not None  # option_error would have caught it
            if calendar.id not in answers:
                answers[calendar.id] = _calendar_response(
                    ctx.session, calendar, view, start_w, end_w, interval, rules
                )
            responses.append(answers[calendar.id])
    return (
        "<m:GetUserAvailabilityResponse>"
        f"<m:FreeBusyResponseArray>{''.join(responses)}</m:FreeBusyResponseArray>"
        "</m:GetUserAvailabilityResponse>"
    )
