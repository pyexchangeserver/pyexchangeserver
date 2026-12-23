"""Free/busy from a mailbox's stored calendar -- one engine for both protocols.

EWS ``GetUserAvailability`` ([MS-OXWAVLS] §3.1.4.1) and EAS ``ResolveRecipients``
Availability ([MS-ASCMD] 2.2.3.103) both ask the same question: when is this person busy? This
module answers it from the Calendar folder: the appointments overlapping a window as
``(StartTime, EndTime, BusyType)`` rows (an ISO-UTC string pair and a ``t:LegacyFreeBusyType``
name), and the classic merged-digit string over fixed-size slots.

A recurring meeting blocks time on EVERY occurrence in the window, not just its first: the series
is expanded (:mod:`pyexchangeserver.occurrences`, bounded -- see
:mod:`pyexchangeserver.content.recurrence`) with its moved and deleted occurrences honoured, and
an occurrence the person accepted tentatively (or marked free) reads as such. Free/busy
visibility follows the calendar's Default-principal folder ACL (``get_folder_permission``): a
calendar whose Default is ``None`` (or a mailbox that does not exist) is withheld, not leaked.

A CANCELLED meeting blocks no time: the organizer's own cancelled copy (MeetingStatus 5) and an
attendee's copy of a received cancellation (7) both stay on the calendar until the user removes
them, but neither is an engagement any more, so neither is a row here. (Exchange's availability
service does not count them either.)
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .content import timefmt
from .content.recurrence import parse_instant
from .meetings import CANCELLED_BIT, calendar_prop, item_times, meeting_status
from .occurrences import UNPLACEABLE, real_times, series_of
from .store import Folder, Item, SpecialFolder, user_by_address
from .store.permissions import get_folder_permission
from .store.service import folder_by_role

logger = logging.getLogger(__name__)

#: eas:Calendar:BusyStatus ([MS-ASCAL] §2.2.2.8) -> t:LegacyFreeBusyType.
BUSY_TYPE = {"0": "Free", "1": "Tentative", "2": "Busy", "3": "OOF", "4": "WorkingElsewhere"}

#: One free/busy row: (StartTime, EndTime, BusyType) -- ISO UTC strings and a BUSY_TYPE name.
BusyEvent = tuple[str, str, str]

#: A window narrower than this is not asked of the recurring expansion in one piece; a request
#: that names no (or only half a) window is answered over this much calendar -- the same 42 days
#: real Exchange computes a free/busy query over by default.
DEFAULT_WINDOW = timedelta(days=42)


def iso(value: datetime) -> str:
    return timefmt.strftime(value, "%Y-%m-%dT%H:%M:%SZ")


def _busy_name(status: str | None) -> str:
    return BUSY_TYPE.get(status or "2", "Busy")


def _recurring_events(
    item: Item, start_w: datetime | None, end_w: datetime | None
) -> list[BusyEvent] | None:
    """The rows of a recurring master: one per occurrence in the window; None when ``item`` is
    not a series this server can expand (the caller then treats it as a one-off)."""
    series = series_of(item)
    if series is None:
        return None
    if start_w is None and end_w is None:
        window = (series.start, series.start + DEFAULT_WINDOW)
    elif start_w is None:
        assert end_w is not None
        window = (end_w - DEFAULT_WINDOW, end_w)
    elif end_w is None:
        window = (start_w, start_w + DEFAULT_WINDOW)
    else:
        window = (start_w, end_w)
    master_busy = calendar_prop(item, "BusyStatus")
    rows: list[BusyEvent] = []
    for occurrence in series.occurrences(*window):
        edited = occurrence.exception or {}
        status = edited.get("BusyStatus")
        busy = _busy_name(status if isinstance(status, str) and status else master_busy)
        rows.append((iso(occurrence.start), iso(occurrence.end), busy))
    return rows


def _one_off_events(
    item: Item, start_w: datetime | None, end_w: datetime | None
) -> list[BusyEvent]:
    """The row of an appointment that does not repeat; none for one with no usable times or
    outside the window."""
    start_text, end_text = item_times(item)  # (an item with no times is placed by its creation)
    start, end = parse_instant(start_text), parse_instant(end_text)
    if calendar_prop(item, "AllDayEvent") == "1":
        # An all-day event busies the day its zone has (local midnight to local midnight), not
        # the UTC day its stored dates are spelled in.
        start, end = real_times(item) or (None, None)
    if start is None or end is None:
        return []
    if (start_w is not None and end <= start_w) or (end_w is not None and start >= end_w):
        return []  # no overlap with the requested window
    return [(iso(start), iso(end), _busy_name(calendar_prop(item, "BusyStatus")))]


#: Why a calendar cannot be read for free/busy: no such mailbox, or its calendar's Default
#: principal has no access ([MS-OXWAVLS]: ``ErrorMailRecipientNotFound`` /
#: ``ErrorNoFreeBusyAccess``).
UNKNOWN_MAILBOX = "unknown"
NO_ACCESS = "denied"


def readable_calendar(session: Session, email: str) -> tuple[Folder | None, str | None]:
    """``(calendar folder, None)`` for a calendar whose free/busy may be shown, else
    ``(None, reason)`` with :data:`UNKNOWN_MAILBOX` or :data:`NO_ACCESS`."""
    user = user_by_address(session, email)
    if user is None or user.mailbox is None:
        return None, UNKNOWN_MAILBOX
    calendar = folder_by_role(session, user.mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:
        return None, UNKNOWN_MAILBOX
    if get_folder_permission(session, calendar) == "None":
        return None, NO_ACCESS
    return calendar, None


def calendar_events(
    session: Session, email: str, start_w: datetime | None, end_w: datetime | None
) -> list[BusyEvent] | None:
    """(StartTime, EndTime, BusyType) for the target's appointments overlapping the window --
    a recurring meeting once per occurrence -- or None if availability is withheld (unknown
    mailbox, or the calendar's Default principal has no access: :func:`readable_calendar` says
    which)."""
    calendar, _reason = readable_calendar(session, email)
    if calendar is None:
        return None
    return busy_events(session, calendar, start_w, end_w)


def busy_events(
    session: Session,
    calendar: Folder,
    start_w: datetime | None,
    end_w: datetime | None,
    *,
    limit: int | None = None,
) -> list[BusyEvent]:
    """The rows of ``calendar`` (already known to be readable) overlapping the window.

    With ``limit``, appointments stop being read once more rows than that are in hand: the caller
    refuses such a calendar, and the list it gets then holds some of the rows, not sorted -- only
    its length says the calendar is over the limit."""
    events: list[BusyEvent] = []
    appointments = session.scalars(
        select(Item).where(
            Item.folder_id == calendar.id,
            Item.message_class.like("IPM.Appointment%"),
            Item.is_associated.is_(False),
        )
    )
    for item in appointments:
        if limit is not None and len(events) > limit:
            break
        if meeting_status(item) & CANCELLED_BIT:
            continue  # a cancelled meeting is not an engagement: it blocks nothing
        try:
            rows = _recurring_events(item, start_w, end_w)
            if rows is None:
                rows = _one_off_events(item, start_w, end_w)
        except UNPLACEABLE:
            # An event the calendar cannot place at all blocks no time we can name.
            logger.warning("free/busy: cannot place item %s", item.id)
            continue
        events.extend(rows)
    events.sort()
    return events


#: Merged-view per-slot busy precedence, lowest to highest (index == classic digit).
MERGED_PRECEDENCE = ("Free", "Tentative", "Busy", "OOF")

#: [MS-OXWSMSHR]/[MS-OXWSAVAIL] ``FreeBusyViewOptionsType.MergedFreeBusyIntervalInMinutes``:
#: real Exchange only accepts 5..1440 (a full day) minutes and rejects anything outside
#: that range. Both bounds are enforced in ``merged_bitmap`` below.
MIN_MERGED_INTERVAL_MINUTES = 5
MAX_MERGED_INTERVAL_MINUTES = 1440

#: Real Exchange caps the availability window a free/busy query is computed over at 42
#: days by default. A ``t:TimeWindow`` has no width limit of its own on the wire (a
#: MailboxData request can legally ask 0001-01-01 to 9999-12-31), so without a ceiling
#: here ``slot_count`` below is attacker-controlled and unbounded: at the smallest legal
#: interval (5 minutes) that full range is ~5.3 billion slots, i.e. tens of GB for a
#: single request (`[0] * slot_count` is one int per slot). Fixing the ceiling at the
#: smallest legal interval over the widest allowed window bounds the allocation this
#: handler will ever make to 42 * 24 * 60 / 5 = 12,096 slots, independent of whatever
#: interval/window combination a request actually sends -- the check below is applied
#: to the *computed* slot_count itself (not to interval or window separately), so it
#: holds for every interval/window combination a request can send, not merely ones
#: where the interval alone happens to be in range.
MAX_MERGED_WINDOW = timedelta(days=42)
MAX_MERGED_SLOTS = MAX_MERGED_WINDOW // timedelta(minutes=MIN_MERGED_INTERVAL_MINUTES)


def merged_bitmap(
    events: list[tuple[str, str, str]],
    start: datetime | None,
    end: datetime | None,
    interval: int | None,
) -> str:
    """Quantize ``[start, end)`` into fixed ``interval``-minute slots and, for each slot,
    emit the max-precedence merged busy digit of any event overlapping it: OOF(3) >
    Busy(2) > Tentative(1) > Free(0); WorkingElsewhere folds to Busy. Empty slot -> '0'.
    ``events`` carries the engine's ISO (StartTime, EndTime, BusyType) rows, re-parsed
    here so the CalendarEventArray rows stay untouched.

    This module's posture throughout is degrade-don't-fault rather than a typed SOAP
    error: a missing/zero interval or a missing window already yields no bitmap (empty
    string) rather than a divide-by-zero or 500. An interval outside the documented
    Exchange range (``MIN_MERGED_INTERVAL_MINUTES``..MAX_MERGED_INTERVAL_MINUTES``) or
    a window that would need more than ``MAX_MERGED_SLOTS`` slots to quantize is treated
    the same way -- no bitmap -- rather than clamped to the nearest bound or silently
    truncated, so a caller never gets a bitmap that looks complete but silently covers
    less than the requested window. The CalendarEventArray (built by the caller,
    ``the response builder``) is unaffected either way: it is sized by the mailbox's real
    stored appointment count, not by the requested interval or window span, so it cannot
    be driven to the same blowup by these inputs.
    """
    if start is None or end is None or not interval:
        return ""
    if not (MIN_MERGED_INTERVAL_MINUTES <= interval <= MAX_MERGED_INTERVAL_MINUTES):
        return ""
    digit_by_name = {name: digit for digit, name in BUSY_TYPE.items()}
    slot_seconds = interval * 60
    slot_count = math.ceil((end - start).total_seconds() / slot_seconds)
    if slot_count <= 0:
        return ""
    if slot_count > MAX_MERGED_SLOTS:
        return ""
    slots = [0] * slot_count
    for iso_start, iso_end, busy_name in events:
        event_start = parse_instant(iso_start)
        event_end = parse_instant(iso_end)
        if event_start is None or event_end is None:
            continue
        precedence_name = "Busy" if busy_name == "WorkingElsewhere" else busy_name
        if precedence_name not in MERGED_PRECEDENCE:
            continue
        precedence = MERGED_PRECEDENCE.index(precedence_name)
        first_slot = max(0, math.floor((event_start - start).total_seconds() / slot_seconds))
        last_slot = min(
            slot_count - 1,
            math.ceil((event_end - start).total_seconds() / slot_seconds) - 1,
        )
        for slot in range(first_slot, last_slot + 1):
            if precedence > slots[slot]:
                slots[slot] = precedence
    return "".join(digit_by_name[MERGED_PRECEDENCE[precedence]] for precedence in slots)
