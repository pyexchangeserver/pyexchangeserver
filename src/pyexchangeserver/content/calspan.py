"""The times of an appointment that was written without them (audit set 4, set4-03).

A calendar item has a Start and an End: [MS-OXOCAL] 2.2.1.5 / 2.2.1.6 (PidLidAppointmentStartWhole
/ EndWhole) say the first MUST be less than or equal to the second, and every consumer of the item
-- a meeting request, a calendar view, free/busy, a phone -- needs both. The EWS schemas make
``t:Start`` / ``t:End`` optional on a create ([MS-OXWSMTGS] 2.2.4.6, minOccurs 0), EAS Add and
Change can leave them out or empty, and none of the specifications gives a value for what is
missing, so the server decides ONCE, when the item is written, and stores the answer: every later
read, send, view and answer then agrees. Something computed again at each use (the clock at the
moment a request is mailed) would put a different time in every message about the same meeting.

The choice, and why:

* **End missing, Start known: the event ends where it starts** -- an all-day event lasts its one
  day. This is the rule [MS-OXCICAL] 2.1.3.1.1.20.10 gives for an iCalendar VEVENT with a DTSTART
  and neither DTEND nor DURATION ("the end time is treated as being equal to the value of DTSTART"
  for a date-time, "DTSTART + 1 day" for a date; RFC 5545 section 3.6.1), the same one
  :func:`..content.imip._implied_end` applies to an inbound invitation, and what a recurring
  appointment created without times already gets over EWS ([MS-OXWSCORE] CORE S05: it starts at
  midnight of its range's first day and lasts no time). A zero-length event is valid: Start <= End.
* **Start missing, End known: the event starts where it ends** (an all-day one is the day before
  that End, which is the exclusive midnight after its last day). Nothing else is known about when
  it began, and the other choices would either invent a duration or put Start after End.
* **Neither: the item's CREATION instant, no length** (an all-day event is the day of its creation,
  one day long). It is what the EAS read side has always served for such an item
  (``CalendarClass._ensure_times``: "the item's creation time as a stable, schema-valid Compact
  DateTime"), so storing it changes no byte a phone sees, and it is DATA the store already holds
  (``Item.created_at``): a row written before this fix, which has no times, derives the very same
  value on every read instead of the clock of the moment.

The module is pure string / datetime arithmetic on the compact (``YYYYMMDDTHHMMSSZ``) form, like
:mod:`.allday`, whose floating-date model it follows for an all-day item.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from . import allday, timefmt
from .calzone import CalendarZone

_COMPACT = "%Y%m%dT%H%M%SZ"


def instant_of(moment: datetime) -> str:
    """The compact UTC form of an instant (naive values are read as UTC)."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return timefmt.strftime(moment, _COMPACT)


def complete_span(
    start: str | None,
    end: str | None,
    *,
    created: datetime,
    all_day: bool,
    zone: CalendarZone | None,
) -> tuple[str, str]:
    """The ``(start, end)`` of an appointment, a missing end filled in as the module doc says.

    ``start`` / ``end`` are the stored compact values (None or empty when absent); both present
    are returned as they are -- this decides what is MISSING, it does not judge what is there.
    ``created`` is the moment the item was created and ``zone`` the zone an all-day item's date is
    read in (None is UTC): an all-day event made at 23:30 in London on the 21st is the 21st.
    """
    first, last = (start or "").strip(), (end or "").strip()
    if first and last:
        return first, last
    if all_day:
        if not first and not last:
            local = allday.local_clock(instant_of(created), zone) or created.replace(tzinfo=None)
            first = allday.floating_of(local)
            return first, allday.settled_end(first, None)
        if not first:
            # Only an end, and an all-day end is the midnight AFTER the last day.
            before = allday.local_clock(last, None)
            if before is None:
                return last, last
            return allday.floating_of(before - timedelta(days=1)), last
        # A bare midnight is a date: one day. Anything else is an instant a client wrote for its
        # local midnight (:func:`.allday.span_of_instants`), which its own reading makes a day.
        return first, allday.settled_end(first, None) if allday.is_floating(first) else first
    if first:
        return first, first
    if last:
        return last, last
    created_at = instant_of(created)
    return created_at, created_at
