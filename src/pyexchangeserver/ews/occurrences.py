"""EWS addressing of ONE occurrence of a recurring appointment.

A recurring appointment is a single item (the master). EWS lets a client name one of its
occurrences three ways ([MS-OXWSCORE] 2.2.4 ``NonEmptyArrayOfBaseItemIdsType``; the Interop
MS-OXWSMTGS suite drives all of them):

* ``t:OccurrenceItemId`` -- ``RecurringMasterId`` + ``InstanceIndex``: the n-th (1-based)
  occurrence of the pattern. A deleted occurrence keeps its index, as in Exchange;
* a plain ``t:ItemId`` whose ``Id`` is an *occurrence id* -- the ``Id`` the master's
  ``FirstOccurrence`` / ``LastOccurrence`` / ``ModifiedOccurrences`` carry, and a GetItem of an
  occurrence returns. It encodes the master's mid and the occurrence's ORIGINAL start
  (:func:`..oxwsitemid.encode_occurrence_id`) -- the same instant an EAS ``InstanceId`` names, so
  it needs no stored state and survives any edit of the occurrence;
* ``t:RecurringMasterItemId`` -- an occurrence id in ``OccurrenceId``, resolving to its master.

:func:`resolve` turns any of these (and ``t:RecurringMasterItemIdRanges``, which names the
master) into a :class:`Reference`: the item, the occurrence if one was named, or the
[MS-OXWSCDATA] response code to answer with. It is session-only (no EwsContext), so the
serializer can share this module without an import cycle.

:func:`calendar_view` is the other direction: the occurrences, exceptions and single items of a
folder's appointments that fall in a time window -- what ``FindItem``'s ``m:CalendarView``
returns ([MS-OXWSSRCH] 3.1.4.2, [MS-OXWSMTGS] 2.2.4.9). It expands each series with the one
engine free/busy uses (:meth:`..occurrences.Series.occurrences`) and hands back
:class:`OccurrenceView` rows, the very objects a GetItem of an occurrence id serializes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.etree.ElementTree import Element

from sqlalchemy.orm import Session

from .. import appointments
from ..accesslog import sanitize
from ..content import timefmt
from ..meetings import (
    SCALAR_LOCATION_KEY,
)
from ..occurrences import (
    UNPLACEABLE,
    Placement,
    Series,
    complete_entry_times,
    place_in_window,
    series_of,
)
from ..store import Item, Mailbox
from . import fieldmaps
from .access import AccessContext, Right
from .folders import encode_change_key
from .idcodes import item_id_error
from .items import decode_item_id, encode_item_id, item_for_item_id
from .oxwsitemid import decode_occurrence_id, encode_occurrence_id
from .soap import local_name

#: The element names of a ``NonEmptyArrayOfBaseItemIdsType`` (GetItem / DeleteItem /
#: ``t:ItemChange``'s choice, which has the first three).
ITEM_REFERENCES = (
    "ItemId",
    "OccurrenceItemId",
    "RecurringMasterItemId",
    "RecurringMasterItemIdRanges",
)

logger = logging.getLogger(__name__)

NOT_FOUND = "ErrorItemNotFound"
#: GetItem/UpdateItem/DeleteItem on an occurrence the series no longer has.
OCCURRENCE_DELETED = "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
#: ``InstanceIndex`` past the series (or below 1).
INDEX_OUT_OF_RANGE = "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"
#: An ``OccurrenceItemId`` whose master is not a recurring appointment.
NOT_A_MASTER = "ErrorCalendarCannotUseIdForRecurringMasterId"
#: A ``RecurringMasterItemId`` whose ``OccurrenceId`` is not an occurrence's id.
NOT_AN_OCCURRENCE = "ErrorCalendarCannotUseIdForOccurrenceId"
#: MoveItem / CopyItem of ONE occurrence: it is not an item of its own, so there is nothing to
#: move or copy (the series is moved or copied through its master).
CANNOT_MOVE_OR_COPY = "ErrorCalendarCannotMoveOrCopyOccurrence"


def references(container: Element | None) -> list[Element]:
    """The item references (any of :data:`ITEM_REFERENCES`) directly under ``container``."""
    if container is None:
        return []
    return [child for child in container if local_name(child.tag) in ITEM_REFERENCES]


@dataclass(frozen=True, slots=True)
class OccurrenceView:
    """One occurrence of a series, as an EWS ``CalendarItem`` shows it."""

    #: The occurrence's own ``t:ItemId/@Id``.
    item_id: str
    #: Where the pattern puts it (what RECURRENCE-ID / an EAS InstanceId name).
    original_start: datetime
    start: datetime
    end: datetime
    #: The stored edits of this occurrence, None for one nobody changed.
    entry: Mapping[str, object] | None
    #: ``original_start`` as the instant EWS SHOWS (``OriginalStart``, ``RecurrenceId``): for an
    #: all-day series the local midnight of its zone, where ``original_start`` is the stored
    #: date's own midnight (the key the occurrence id and the EAS InstanceId are built from).
    #: ``start`` and ``end`` are instants already.
    shown_original: datetime | None = None

    @property
    def original_instant(self) -> datetime:
        return self.shown_original or self.original_start

    @property
    def kind(self) -> str:
        """``t:CalendarItemTypeType``: ``Exception`` if the occurrence was edited."""
        return "Exception" if self.entry else "Occurrence"


def occurrence_id(item: Item, original_start: datetime) -> str:
    """The ``t:ItemId/@Id`` of the occurrence of ``item`` that starts (originally) then."""
    return encode_occurrence_id(item.mailbox_id, item.mid, int(original_start.timestamp()))


def occurrence_id_attrs(item: Item, original_start: datetime) -> str:
    """``Id`` and ``ChangeKey`` attributes of an occurrence's ItemId (the master's change key:
    an edit of any occurrence moves it)."""
    return (
        f'Id="{occurrence_id(item, original_start)}" '
        f'ChangeKey="{encode_change_key(item.change_number)}"'
    )


def view_of(item: Item, series: Series, original_start: datetime) -> OccurrenceView:
    """The :class:`OccurrenceView` of the occurrence originally starting at ``original_start``."""
    occurrence = series.occurrence_at(original_start)
    return OccurrenceView(
        occurrence_id(item, original_start),
        original_start,
        occurrence.start,
        occurrence.end,
        occurrence.exception,
        series.real(original_start),
    )


@dataclass(frozen=True, slots=True)
class CalendarViewEntry:
    """One row of a calendar view: a single appointment, or one occurrence of a series."""

    #: The stored item: the appointment itself, or the MASTER of the series.
    item: Item
    #: The occurrence this row is, None for an appointment that does not repeat.
    occurrence: OccurrenceView | None
    #: Where the row is now (an edited occurrence's own times, not where the pattern put it).
    start: datetime
    end: datetime


def _entries_of(placements: list[Placement]) -> list[CalendarViewEntry]:
    """The rows of one appointment's placements; raises :data:`..occurrences.UNPLACEABLE` for one
    whose occurrence ids or real times the calendar cannot build."""
    rows: list[CalendarViewEntry] = []
    for placed in placements:
        view = None
        if placed.series is not None and placed.original_start is not None:
            view = OccurrenceView(
                occurrence_id(placed.item, placed.original_start),
                placed.original_start,
                placed.start,
                placed.end,
                placed.entry,
                placed.series.real(placed.original_start),
            )
        rows.append(CalendarViewEntry(placed.item, view, placed.start, placed.end))
    return rows


def calendar_view(
    items: Iterable[Item], window_start: datetime, window_end: datetime
) -> list[CalendarViewEntry]:
    """Every appointment, occurrence and exception of ``items`` overlapping the window, by start.

    A row overlaps when ``start < window_end`` and ``end > window_start``. A recurring master
    is NEVER a row ([MS-OXWSMTGS] ``CalendarItemType`` Occurrence / Exception stand for the series
    in a view): its live occurrences are, each with its own occurrence ItemId, an edited
    one with the times of its exception, a deleted one not at all. An exception is judged by
    where it NOW is, so one moved out of the window is absent and one moved in is present
    (:func:`..content.recurrence.expand`). Ties order by end, then by item, then by where the
    pattern put the occurrence, so the order never depends on the store's row order.

    A recurring appointment whose pattern this server cannot expand (garbage in the store) reads
    as the one-off its own times make it -- the answer free/busy gives -- rather than vanishing
    from the calendar or faulting the request. An appointment the calendar cannot place at all (a
    series running past year 9999, an occurrence longer than the calendar) is left out and logged,
    never an error -- the web does the same.
    """
    found = place_in_window(items, (window_start, window_end), series=series_of)
    for failed in found.unplaceable:
        # An event the calendar cannot place at all left out, like the web.
        logger.warning("calendar view: cannot place item %s", failed.item.id)
    for item in found.unexpandable:
        logger.warning("calendar view: item %s repeats in a way it cannot expand", item.id)
    by_item: dict[int, list[Placement]] = {}
    for placed in found.placed:
        by_item.setdefault(placed.item.id, []).append(placed)
    rows: list[CalendarViewEntry] = []
    for placements in by_item.values():
        try:
            rows.extend(_entries_of(placements))
        except UNPLACEABLE:  # one item that cannot be built is left out whole
            logger.warning("calendar view: cannot place item %s", placements[0].item.id)
    rows.sort(
        key=lambda row: (
            row.start,
            row.end,
            row.item.mid,
            row.occurrence.original_start if row.occurrence is not None else row.start,
        )
    )
    return rows


@dataclass(frozen=True, slots=True)
class Reference:
    """What an item reference resolved to."""

    #: The item acted on: a plain item, or the MASTER when an occurrence is named.
    item: Item | None = None
    #: The named occurrence, None when the reference is to the item itself.
    occurrence: OccurrenceView | None = None
    #: The ``ResponseCode`` to answer with when it did not resolve.
    error: str = ""
    #: The series of the master (set with ``occurrence``).
    series: Series | None = None


def _error(code: str) -> Reference:
    return Reference(error=code)


def _series_or_none(item: Item) -> Series | None:
    """:func:`..occurrences.series_of`, where a series the calendar cannot read at all is no
    series (the caller answers "not a series", never an error)."""
    try:
        return series_of(item)
    except UNPLACEABLE:
        logger.warning("occurrence lookup: cannot read the series of item %s", item.id)
        return None


def _occurrence(
    item: Item, series: Series, original_start: datetime, *, by_index: bool = False
) -> Reference:
    entry = series.entry(original_start)
    if entry is not None and entry.get("Deleted"):
        return _error(OCCURRENCE_DELETED)
    try:
        if not by_index and not series.is_occurrence(original_start):
            return _error(NOT_FOUND)
        return Reference(item, view_of(item, series, original_start), series=series)
    except UNPLACEABLE:  # the calendar cannot place it: there is no such occurrence
        return _error(INDEX_OUT_OF_RANGE if by_index else NOT_FOUND)


def _by_index(master: Item, node: Element) -> Reference:
    series = _series_or_none(master)
    if series is None:
        return _error(NOT_A_MASTER)
    try:
        index = int(node.get("InstanceIndex", ""))
    except ValueError:
        return _error(INDEX_OUT_OF_RANGE)
    try:
        original = series.nth(index)
    except UNPLACEABLE:  # the n-th occurrence is past the calendar's end
        original = None
    if original is None:
        return _error(INDEX_OUT_OF_RANGE)
    return _occurrence(master, series, original, by_index=True)


def resolve_item_id(
    session: Session,
    mailbox: Mailbox,
    access: AccessContext | None,
    value: str,
    right: Right,
    *,
    master_only: bool = False,
) -> Reference:
    """Resolve the ``Id`` of a plain ``t:ItemId`` -- an item's own id, or an occurrence id -- to
    the item (and occurrence) it names. What a ``t:ReferenceItemId`` (a response object's target)
    carries is such an id too: the Mac answers "this event only" with the occurrence's.

    ``master_only`` (``t:RecurringMasterItemIdRanges``) resolves an occurrence id to its master.
    """
    parsed = decode_occurrence_id(value)
    if parsed is None:
        item = item_for_item_id(session, mailbox, value, access=access, right=right)
        return Reference(item) if item is not None else _error(item_id_error(value))
    mailbox_id, master_mid, epoch = parsed
    master = item_for_item_id(
        session, mailbox, encode_item_id(mailbox_id, master_mid), access=access, right=right
    )
    series = _series_or_none(master) if master is not None else None
    if master is None or series is None:
        return _error(NOT_FOUND)
    try:
        original = datetime.fromtimestamp(epoch, UTC)
    except (OverflowError, OSError, ValueError):
        return _error(NOT_FOUND)
    if master_only:
        return Reference(master)
    return _occurrence(master, series, original)


def resolve(
    session: Session,
    mailbox: Mailbox,
    access: AccessContext | None,
    node: Element,
    right: Right,
) -> Reference:
    """Resolve one item reference element to the item (and occurrence) it names.

    Never raises on wire data. A well-formed id that names nothing -- deleted, foreign, not
    authorized -- answers :data:`NOT_FOUND` (nothing about other accounts leaks); an id that is
    not one at all answers what Exchange does for it (:mod:`.idcodes`: ``ErrorInvalidIdMalformed``,
    ``ErrorInvalidIdEmpty``, ``ErrorCannotUseFolderIdForItemId``).
    """
    kind = local_name(node.tag)
    if kind == "ItemId":
        return resolve_item_id(session, mailbox, access, node.get("Id", ""), right)
    if kind == "RecurringMasterItemIdRanges":
        return resolve_item_id(
            session, mailbox, access, node.get("Id", ""), right, master_only=True
        )
    if kind == "OccurrenceItemId":
        master_value = node.get("RecurringMasterId", "")
        if decode_occurrence_id(master_value) is not None:
            return _error(NOT_A_MASTER)  # an occurrence's id where the master's belongs
        master = item_for_item_id(session, mailbox, master_value, access=access, right=right)
        if master is None:
            return _error(item_id_error(master_value))
        return _by_index(master, node)
    if kind == "RecurringMasterItemId":
        value = node.get("OccurrenceId", "")
        parsed = decode_occurrence_id(value)
        if parsed is None:
            # A real item id is the wrong kind of id here; anything else names nothing.
            return _error(
                NOT_AN_OCCURRENCE if decode_item_id(value) is not None else item_id_error(value)
            )
        master = item_for_item_id(
            session, mailbox, encode_item_id(parsed[0], parsed[1]), access=access, right=right
        )
        return Reference(master) if master is not None else _error(NOT_FOUND)
    return _error(NOT_FOUND)


# --------------------------------------------------------------------------- #
# Writing one occurrence: an exception on the master, in the shape EAS stores
# --------------------------------------------------------------------------- #

_COMPACT = "%Y%m%dT%H%M%SZ"

#: The stored calendar keys a write to an occurrence can carry, and the tag each is kept under
#: in the master's exception entry -- the very shape the EAS Change+InstanceId path writes
#: (``CalendarClass._update_occurrence``), so the iPhone sees an EWS edit as its own kind of
#: exception and vice versa.
_ENTRY_TAG_BY_KEY = {
    fieldmaps.CALENDAR_START_TIME: "StartTime",
    fieldmaps.CALENDAR_END_TIME: "EndTime",
    fieldmaps.CALENDAR_ALL_DAY: "AllDayEvent",
    "eas:Calendar:BusyStatus": "BusyStatus",
    "eas:Calendar:Reminder": "Reminder",
    "eas:Calendar:Sensitivity": "Sensitivity",
    SCALAR_LOCATION_KEY: "Location",
}

#: ``Body`` types of an exception entry ([MS-ASAIRS] 2.2.2.22: 1 plain, 2 HTML).
_BODY_PLAIN, _BODY_HTML = 1, 2


def entry_edits(
    columns: Mapping[str, object], properties: Mapping[str, str | None]
) -> dict[str, object]:
    """The exception-entry fields an UpdateItem on ONE occurrence amounts to.

    ``columns`` / ``properties`` are what :func:`..operations.updateitem._changes_for` computed
    for the change (validated exactly like an edit of the whole item). An occurrence only
    carries the fields EAS lets an exception carry; the rest (a recurrence, the zone,
    categories, the attendee lists ...) belongs to the series and is left out -- with a log
    line, never a faulted change. A cleared value is stored as ``""`` ("no override").
    """
    edits: dict[str, object] = {}
    for key, value in properties.items():
        tag = _ENTRY_TAG_BY_KEY.get(key)
        if tag is not None:
            edits[tag] = value or ""
        elif key not in (fieldmaps.LOCATION_KEY, fieldmaps.CALENDAR_REMINDER_KEPT_KEY):
            # (the structured twin of the scalar Location; the minutes a reminder keeps while off)
            logger.warning(
                "EWS UpdateItem on one occurrence left out a series-level property (key=%s)",
                sanitize(key, 80),
            )
    if "subject" in columns:
        edits["Subject"] = str(columns["subject"] or "")
    if "body" in columns:
        html = columns.get("native_body_type") == 2  # Item.native_body_type: 2 = HTML
        edits["Body"] = {
            "Data": str(columns["body"] or ""),
            "Type": _BODY_HTML if html else _BODY_PLAIN,
        }
    return edits


def notes_of(view: OccurrenceView, series_notes: str) -> str:
    """The notes in effect for an occurrence: its own, if an edit gave it some, else the series'.

    What a ``t:AppendToItemField`` on an occurrence appends to -- not to the master's notes,
    which the occurrence's own would then silently replace.
    """
    body = view.entry.get("Body") if view.entry is not None else None
    data = body.get("Data") if isinstance(body, Mapping) else None
    return data if isinstance(data, str) else series_notes


def _edit_text(entry: Mapping[str, object], tag: str) -> str | None:
    value = entry.get(tag)
    return value if isinstance(value, str) else None


def edit_window_error(
    series: Series, view: OccurrenceView, edits: Mapping[str, object]
) -> str | None:
    """The response code an edit of ONE occurrence earns for the window it would leave, or None.

    The same judgement an edit of a whole item gets (:func:`..fieldmaps.calendar_window_error`),
    made on the start and end the occurrence will hold once the edit is stored: the end an edit
    leaves out is completed the way :func:`..appointments.write_occurrence_edit` completes it, so
    a start moved past the end the occurrence has is refused, not stored.
    """
    if "StartTime" not in edits and "EndTime" not in edits:
        return None
    key = timefmt.strftime(view.original_start, _COMPACT)
    stored = series.exceptions.get(key)
    previous = dict(stored) if stored is not None else None
    entry: dict[str, object] = {**(previous or {}), **edits}
    complete_entry_times(
        entry, view.original_start, series.duration, previous=previous, edits=edits
    )
    start, end = entry.get("StartTime"), entry.get("EndTime")
    return fieldmaps.calendar_window_error(
        start if isinstance(start, str) else None, end if isinstance(end, str) else None
    )


def edit_occurrence(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    series: Series,
    view: OccurrenceView,
    edits: Mapping[str, object],
    *,
    notify: bool,
) -> None:
    """Record ``edits`` as the exception of one occurrence (the master's own fields untouched).

    A deleted occurrence is not editable (resolution already refused it). With ``notify`` --
    the request asked for invitations -- an organizer's meeting tells its attendees about the
    one occurrence (REQUEST with RECURRENCE-ID) when the edit changed something they can see
    (:func:`..meetings.notify_occurrence_change`; an alarm or BusyStatus edit mails nothing).
    """
    key = timefmt.strftime(view.original_start, _COMPACT)
    exceptions: dict[str, object] = {k: dict(v) for k, v in series.exceptions.items()}
    written = appointments.write_occurrence_edit(
        session, item, key, edits, exceptions=exceptions, duration=series.duration
    )
    if written is not None and notify:
        appointments.notify_occurrence_edit(session, mailbox, item, written)


def delete_occurrence(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    series: Series,
    view: OccurrenceView,
    *,
    notify: bool,
    save_copy: bool = False,
) -> None:
    """Take one occurrence out of the series (``{"Deleted": true}``; the master stays).

    With ``notify`` the attendees of an organizer's meeting get a CANCEL for just that
    occurrence -- unless it is already over, which is housekeeping, not news
    (:func:`..meetings.occurrence_has_ended`; the same rule the EAS side applies). ``save_copy``
    also files the cancellation in the organizer's Sent Items.
    """
    key = timefmt.strftime(view.original_start, _COMPACT)
    exceptions: dict[str, object] = {k: dict(v) for k, v in series.exceptions.items()}
    appointments.delete_occurrence(
        session, mailbox, item, key, exceptions=exceptions, notify=notify, save_copy=save_copy
    )
