"""A recurring appointment read as a series: its pattern, its zone, its exceptions.

The store keeps a recurring appointment as ONE item -- the master -- with the pattern
(``RECURRENCE_KEY``) and the per-occurrence exceptions (``EXCEPTIONS_KEY``: InstanceId -> the
edited fields, or ``{"Deleted": true}``) beside its first occurrence's times. :class:`Series` is
that, parsed once, with the questions the protocols ask of it: which occurrences fall in a window
(free/busy), which is the n-th (EWS ``InstanceIndex``), which are the first and last (EWS
``FirstOccurrence`` / ``LastOccurrence``), is this instant an occurrence at all. The expansion
itself is :mod:`pyexchangeserver.content.recurrence`; this module only reads the item.

Nothing here raises on stored data: a garbage pattern, zone or exception row reads as "not a
series" or "no exceptions", because this runs on read paths (every serialization of a recurring
master, every availability query).
"""

from __future__ import annotations

import enum
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Final, Literal

from .content import allday, timefmt
from .content import recurrence as rec_engine
from .content.calzone import CalendarZone
from .content.recurrence import ExpandedOccurrence, Recurrence, parse_instant, supports
from .delivery import calendar_copy_of, first_day_of
from .meetings import EXCEPTIONS_KEY, RECURRENCE_KEY, anchor_zone, calendar_prop, item_times
from .store import Item

logger = logging.getLogger(__name__)

_COMPACT = "%Y%m%dT%H%M%SZ"

#: What reading an appointment's series raises when the series, or an occurrence's length, runs
#: past either end of the calendar (year 1 .. 9999) -- an invitation anyone can send. A caller
#: that lists many appointments leaves that one out and logs it (the web's own
#: guard in ``web.apps.calendar.expand``); one that reads a single series answers "not there".
UNPLACEABLE = (OverflowError, ValueError)


def _prop(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def load_exceptions(item: Item) -> dict[str, Mapping[str, object]]:
    """The item's exception entries keyed by canonical InstanceId, never raising.

    Only object entries are kept (a non-object value is garbage and reads as no exception);
    two raw keys that canonicalize alike resolve to the later one, deterministically.
    """
    raw = _prop(item, EXCEPTIONS_KEY)
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        logger.warning("ignoring corrupt %s on item %s", EXCEPTIONS_KEY, item.id)
        return {}
    return {
        rec_engine.canonical_instance_id(key): loaded[key]
        for key in sorted(loaded)
        if isinstance(loaded[key], dict)
    }


def _text(entry: Mapping[str, object], tag: str) -> str | None:
    value = entry.get(tag)
    return value.strip() if isinstance(value, str) else None


#: How far an exception's key may lie before the series' first occurrence / past its last one and
#: still count as inside it (see :func:`_in_span`).
_SLACK_BEFORE_START = timedelta(days=1)
_SLACK_PAST_END = timedelta(hours=12)


def _in_span[V](
    exceptions: Mapping[str, V],
    recurrence: Recurrence,
    start: datetime,
    tz_blob: str | None,
    all_day: bool,
) -> dict[str, V]:
    """The entries of ``exceptions`` that do not lie OUTSIDE the series.

    An exception names an occurrence by its original start, so one before the series begins, or
    after its last occurrence, names nothing: it is what a series that was cut short ("this and
    all future events", a smaller count) leaves behind. Judged against the span only -- slack at
    both ends, whatever the zone -- never against the pattern's exact instants, so an edit inside
    the series is never dropped over a rounding of the time of day. The slack past the end is half
    a day, not a whole one: a daily series' next occurrence is a day after its last, and the
    first day a cut takes away must go with the rest. A key that is not an instant is not a
    position in the series at all and goes too. The distance to an end is compared, never an end
    moved by its slack: a series may begin on the calendar's first day or end on its last (a
    sender's "forever"), and there is no instant beyond those.
    """
    try:
        last = rec_engine.bounding_occurrences(start, recurrence, tz_blob, all_day=all_day)[1]
    except UNPLACEABLE:  # no last occurrence can be worked out: nothing lies past it
        last = None
    kept: dict[str, V] = {}
    for key, entry in exceptions.items():
        at = rec_engine.parse_instant(key)
        if at is None or start - at > _SLACK_BEFORE_START:
            continue
        if last is not None and at - last > _SLACK_PAST_END:
            continue
        kept[key] = entry
    return kept


def surviving_exceptions(
    raw: str | None,
    recurrence_json: str,
    start: str | None,
    tz_blob: str | None,
    *,
    all_day: bool,
) -> str | None:
    """The stored exceptions (JSON) that still name occurrences of a series whose pattern was
    just rewritten with the SAME shape but another end: the JSON of those that fall inside it,
    or None when none do. Garbage in, nothing out (never raises)."""
    try:
        recurrence = Recurrence.from_json(recurrence_json)
    except (ValueError, TypeError):
        return None
    first = rec_engine.parse_instant(start)
    if not raw or first is None or not rec_engine.supports(recurrence):
        return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    canonical = {rec_engine.canonical_instance_id(key): loaded[key] for key in sorted(loaded)}
    kept = _in_span(canonical, recurrence, first, tz_blob, all_day)
    return json.dumps(kept) if kept else None


class Carried(enum.Enum):
    """The one non-JSON answer of :func:`carry_exceptions` (``None`` means "drop the row")."""

    KEEP = "keep"


#: What :func:`carry_exceptions` answers when the stored exceptions stay exactly as they are.
KEEP: Final = Carried.KEEP


def carry_exceptions(
    stored_rule: str | None,
    new_rule: str | None,
    stored_start: str | None,
    new_start: str | None,
    exceptions_raw: str | None,
    *,
    span_start: str | None,
    tz_blob: str | None,
    all_day: bool,
    drop_without_pattern: bool = False,
) -> str | None | Literal[Carried.KEEP]:
    """What a whole-series edit leaves of the series' stored per-occurrence exceptions.

    The same series (the pattern unchanged apart from where it ends, the start unmoved,
    :func:`~pyexchangeserver.content.recurrence.same_series` with ``ignore_range``): all of them
    stay (:data:`KEEP`), or, when only the end moved, just the ones the new end leaves inside
    (:func:`surviving_exceptions`). Anything else renames every occurrence: ``None``, drop the
    stored row. The answer is the JSON to store, :data:`KEEP`, or ``None``; each caller writes it
    its own way (the iPhone's ``_set_prop``, the Mac's property map, the web's change map).

    ``new_start`` is the start the edit WRITES (``None``: it did not, which counts as unmoved);
    ``span_start`` is the series' start once the edit is stored, the one the surviving
    occurrences are measured from. ``drop_without_pattern`` is the web's rule: an
    edit that leaves the event with no pattern drops its leftover exceptions; the iPhone and the
    Mac leave them unless the same-series test says otherwise (their callers decide whether to
    ask at all when there is no pattern).
    """
    if new_rule is None and drop_without_pattern:
        return None
    starting = rec_engine.starting_date(span_start, tz_blob, all_day=all_day)
    if not rec_engine.same_series(
        stored_rule, new_rule, stored_start, new_start, ignore_range=True, starting=starting
    ):
        return None
    if new_rule is None or rec_engine.recurrences_equal(stored_rule, new_rule, starting=starting):
        return KEEP
    return surviving_exceptions(exceptions_raw, new_rule, span_start, tz_blob, all_day=all_day)


def complete_entry_times(
    entry: dict[str, object],
    original: datetime,
    duration: timedelta,
    *,
    previous: Mapping[str, object] | None = None,
    edits: Mapping[str, object] | None = None,
) -> None:
    """Make an exception that moved ONE end of its occurrence name the other end too.

    A client (the Mac, the web) may set only a start (the occurrence keeps its length) or only
    an end (it keeps its start); a device is sent the exception with both, the way an EAS edit
    always carries them. Edits ``entry`` (the record with the edit already laid over it) in place.

    Which half the edit left out is decided by the keys ``edits`` STATES, never by comparing
    values: an edit stating both ends (a resize, the web form) is stored as stated. What the
    occurrence keeps is what it was BEFORE the edit: ``previous``, its stored record, names its
    current start and end when it has them; with no stored record (or one missing an end) the
    series' own length (``duration``) and the occurrence's place in the pattern (``original``)
    stand in. ``edits`` None means the record itself says what is stated (only the ends it holds).
    """
    stated = entry if edits is None else edits
    start_text, end_text = entry.get("StartTime"), entry.get("EndTime")
    start = rec_engine.parse_instant(start_text if isinstance(start_text, str) else None)
    end = rec_engine.parse_instant(end_text if isinstance(end_text, str) else None)
    stated_start = start is not None and "StartTime" in stated
    stated_end = end is not None and "EndTime" in stated
    before_start, before_end = _entry_instants(previous)
    if stated_start and not stated_end and start is not None:
        length = (
            before_end - before_start
            if before_start is not None and before_end is not None
            else duration
        )
        entry["EndTime"] = timefmt.strftime(start + max(length, timedelta(0)), _COMPACT)
    elif stated_end and not stated_start:
        entry["StartTime"] = timefmt.strftime(before_start or original, _COMPACT)


def _entry_instants(entry: Mapping[str, object] | None) -> tuple[datetime | None, datetime | None]:
    """The start and end an exception record names (None for an end it does not)."""
    if entry is None:
        return None, None
    start, end = entry.get("StartTime"), entry.get("EndTime")
    return (
        rec_engine.parse_instant(start if isinstance(start, str) else None),
        rec_engine.parse_instant(end if isinstance(end, str) else None),
    )


def names_occurrence(series: Series, instant: datetime) -> bool:
    """Whether ``series`` has an occurrence at ``instant``: one its pattern puts there, or one
    with an exception of its own. An instant at the edge of the calendar, which cannot be walked
    (:data:`UNPLACEABLE`), is not one. The one membership rule behind the web's "This event"
    delete and an answer to one occurrence of an invitation.
    """
    try:
        return series.is_occurrence(instant)
    except UNPLACEABLE:
        return False


def stored_zone(item: Item) -> CalendarZone | None:
    """The zone an all-day item's dates are anchored in (:func:`.meetings.anchor_zone`): the zone
    its client gave -- stored, or recorded by the Mac beside it -- or None (UTC)."""
    return anchor_zone(item)


def real_times(item: Item) -> tuple[datetime, datetime] | None:
    """``(start, end)`` of a single appointment as the REAL instants it occupies, or None when it
    has no usable times. A timed event's are the stored instants; an all-day event's stored
    dates are the local midnights of its zone (UTC when it has none) -- what free/busy and a
    calendar view must compare a window with. A legacy all-day row (one that kept its own
    local-midnight instants) is read for the dates it stands for first
    (:func:`~pyexchangeserver.meetings.item_times`)."""
    start_text, end_text = item_times(item)
    if calendar_prop(item, "AllDayEvent") == "1" and start_text:
        start_text, end_text = allday.to_instants(start_text, end_text or "", stored_zone(item))
    start = rec_engine.parse_instant(start_text)
    if start is None:
        return None
    return start, max(rec_engine.parse_instant(end_text) or start, start)


@dataclass(frozen=True, slots=True)
class Series:
    """A recurring appointment's schedule (aware UTC instants for the master's first occurrence).

    An ALL-DAY series is kept in floating dates (midnight ``Z``: every ``original_start``, the
    master's ``start`` / ``end``, an exception's times), so the pattern steps over the calendar
    with no zone to shift it. What it hands out is a different matter: :meth:`occurrences` and
    :meth:`occurrence_at` return the REAL instants (local midnights in :attr:`zone`) of
    ``start`` / ``end``, and keep ``original_start`` as the key it is (an InstanceId, a
    RECURRENCE-ID, an EWS occurrence id).
    """

    recurrence: Recurrence
    start: datetime
    end: datetime
    #: The EAS TimeZone blob the series repeats in; None for UTC.
    tz_blob: str | None
    all_day: bool
    #: Canonical InstanceId -> stored exception entry (edited or ``{"Deleted": true}``).
    exceptions: Mapping[str, Mapping[str, object]]
    #: An all-day series' anchor zone (the one its client gave); None reads UTC.
    zone: CalendarZone | None = None

    def real(self, moment: datetime) -> datetime:
        """The REAL instant of a stored moment: itself for a timed series, the local midnight
        in :attr:`zone` of the date an all-day series' floating moment names."""
        if not self.all_day or self.zone is None or self.zone.rules.is_utc:
            return moment
        shown = rec_engine.parse_instant(
            allday.to_instant(timefmt.strftime(moment, _COMPACT), self.zone)
        )
        return shown or moment

    @property
    def duration(self) -> timedelta:
        return max(self.end - self.start, timedelta(0))

    def deleted(self) -> frozenset[str]:
        """The canonical InstanceIds of the occurrences taken out of the series."""
        return frozenset(key for key, entry in self.exceptions.items() if entry.get("Deleted"))

    def occurrences(
        self,
        window_start: datetime,
        window_end: datetime,
        *,
        limit: int = rec_engine.MAX_EXPANDED_OCCURRENCES,
    ) -> list[ExpandedOccurrence]:
        """The live occurrences overlapping ``[window_start, window_end)`` (real instants),
        earliest first."""
        if not self.all_day or self.zone is None or self.zone.rules.is_utc:
            return rec_engine.expand(
                self.start,
                self.end,
                self.recurrence,
                self.exceptions,
                window_start,
                window_end,
                self.tz_blob,
                all_day=self.all_day,
                max_occurrences=limit,
            )
        # An all-day series expands over floating dates; its window is real instants. A date's
        # local midnight is less than a day away from its own midnight, whatever the zone, so
        # expanding a day either side and judging the real overlap afterwards loses nothing.
        slack = timedelta(days=1)
        shown: list[ExpandedOccurrence] = []
        for occurrence in rec_engine.expand(
            self.start,
            self.end,
            self.recurrence,
            self.exceptions,
            window_start - slack,
            window_end + slack,
            self.tz_blob,
            all_day=True,
            max_occurrences=limit,
        ):
            start, end = self.real(occurrence.start), self.real(occurrence.end)
            if end > window_start and start < window_end:
                shown.append(replace(occurrence, start=start, end=end))
        return shown

    def nth(self, index: int) -> datetime | None:
        """The original start of the ``index``-th occurrence of the pattern (1-based), or None."""
        return rec_engine.nth_occurrence_start(
            self.start, self.recurrence, self.tz_blob, index, all_day=self.all_day
        )

    def is_occurrence(self, original_start: datetime) -> bool:
        """Whether the pattern (or a stored exception) puts an occurrence at this instant."""
        return timefmt.strftime(original_start, _COMPACT) in self.exceptions or (
            rec_engine.is_occurrence_start(
                self.start, self.recurrence, self.tz_blob, original_start, all_day=self.all_day
            )
        )

    def bounds(self) -> tuple[datetime | None, datetime | None]:
        """The first and last live occurrence's original start; the last is None when the
        series never ends (or is too long to walk)."""
        return rec_engine.bounding_occurrences(
            self.start, self.recurrence, self.tz_blob, gone=self.deleted(), all_day=self.all_day
        )

    def entry(self, original_start: datetime) -> Mapping[str, object] | None:
        """The stored exception entry of the occurrence at this original start, if any."""
        return self.exceptions.get(timefmt.strftime(original_start, _COMPACT))

    def occurrence_at(self, original_start: datetime) -> ExpandedOccurrence:
        """The occurrence the pattern puts at ``original_start``, with its edits applied."""
        entry = self.entry(original_start)
        edited = entry if entry is not None and not entry.get("Deleted") else None
        start = end = None
        if edited is not None:
            start = rec_engine.parse_instant(_text(edited, "StartTime"))
            end = rec_engine.parse_instant(_text(edited, "EndTime"))
        start = start or original_start
        end = max(end or start + self.duration, start)
        return ExpandedOccurrence(original_start, self.real(start), self.real(end), edited)


def _read_series(
    item: Item,
) -> tuple[Recurrence, datetime, datetime, str | None, bool] | None:
    """``(pattern, first start, first end, zone blob, all-day)`` of a recurring appointment this
    server can expand, else None."""
    raw = _prop(item, RECURRENCE_KEY)
    if not raw:
        return None
    try:
        recurrence = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return None
    if not rec_engine.supports(recurrence):
        return None
    start = rec_engine.parse_instant(calendar_prop(item, "StartTime"))
    end = rec_engine.parse_instant(calendar_prop(item, "EndTime")) or start
    if start is None or end is None:
        return None
    return (
        recurrence,
        start,
        end,
        calendar_prop(item, "Timezone") or None,
        calendar_prop(item, "AllDayEvent") == "1",
    )


def stated_pattern(item: Item, raw: str) -> Recurrence:
    """The pattern ``raw`` (JSON) of a series or of the invitation to it, as a device is told it:
    with what it leaves to its start (:func:`~pyexchangeserver.content.recurrence.stated`)."""
    recurrence, first = Recurrence.from_json(raw), first_day_of(item)
    return rec_engine.stated(recurrence, first) if first is not None else recurrence


def series_of(item: Item) -> Series | None:
    """The :class:`Series` a recurring appointment is, or None when ``item`` is not one -- no
    pattern, a pattern of a Type this server cannot expand, or times that do not parse.

    Its exceptions are those that lie inside the series (a series that was ended earlier leaves
    none of its past edits outside it to confuse a view)."""
    parsed = _read_series(item)
    if parsed is None:
        return None
    recurrence, start, end, tz_blob, all_day = parsed
    exceptions = load_exceptions(item)
    if exceptions:
        exceptions = _in_span(exceptions, recurrence, start, tz_blob, all_day)
    return Series(
        recurrence, start, end, tz_blob, all_day, exceptions, stored_zone(item) if all_day else None
    )


def series_end(series: Series) -> datetime | None:
    """The REAL instant a series is over for good: the end of its last live occurrence, edits
    applied (an occurrence moved later counts at its new end). None when it never ends -- no
    count or end date, or too long to walk -- and when it has no live occurrence left it ends where
    its master does."""
    first, last = series.bounds()
    if first is None:
        return series.real(series.end)
    if last is None:
        return None
    end = series.occurrence_at(last).end
    for key, entry in series.exceptions.items():
        if entry.get("Deleted"):
            continue
        at = rec_engine.parse_instant(key)
        if at is not None:
            end = max(end, series.occurrence_at(at).end)
    return end


def ends_at(item: Item) -> datetime | None:
    """The instant an appointment is over for good, or None when it never is.

    A one-off ends where it ends (:func:`real_times`); a recurring one where its last occurrence
    does (:func:`series_end`). None -- "never over" -- is also what an appointment this server
    cannot date reads as: a series whose pattern it cannot expand, or one with no times. This is
    the instant a sync window ([MS-ASCMD] 2.2.3.68.2 FilterType) compares with its start: an
    appointment still to come, or a series that has an occurrence in or after the window, is in it.
    """
    if _prop(item, RECURRENCE_KEY):
        series = series_of(item)
        return series_end(series) if series is not None else None
    times = real_times(item)
    return times[1] if times is not None else None


#: The kinds of meeting a meeting message can be about, as [MS-ASEMAIL] 2.2.2.39 InstanceType
#: numbers them: one that does not repeat, a series, ONE occurrence of a series, an occurrence the
#: organizer changed (an exception), an occurrence whose series the mailbox does not hold.
INSTANCE_SINGLE, INSTANCE_MASTER, INSTANCE_OCCURRENCE, INSTANCE_EXCEPTION, INSTANCE_ORPHAN = range(
    5
)


#: The stored fields of an occurrence's exception entry that are edits of the occurrence (or its
#: removal); its other fields -- the answers recorded on it: ``ResponseType``, ``BusyStatus``,
#: ``Attendees`` -- are not.
OCCURRENCE_EDITS = frozenset(
    {"Subject", "StartTime", "EndTime", "AllDayEvent", "Reminder", "Sensitivity", "Location"}
    | {"Body", "Deleted"}
)


def message_instance_kind(message: Item) -> int:
    """What a meeting message (request or cancellation) is about, as an InstanceType (0-4).

    A message naming no occurrence is about a series (it carries the pattern) or a meeting that does
    not repeat. One that names ONE occurrence (``RecurrenceId``) is about an exception when the
    mailbox's series copy holds an edit for it -- an organizer's one-occurrence REQUEST is merged
    onto that copy as an edit, a one-occurrence CANCEL as a deleted one -- about a plain occurrence
    when the copy holds none, and about an orphan when the mailbox holds no series for it.
    """
    instance = rec_engine.parse_instant(calendar_prop(message, "RecurrenceId"))
    if instance is None:
        return INSTANCE_MASTER if _prop(message, RECURRENCE_KEY) else INSTANCE_SINGLE
    copy = calendar_copy_of(message)
    series = series_of(copy) if copy is not None else None
    if series is None:
        return INSTANCE_ORPHAN
    entry = series.entry(instance) or {}
    return INSTANCE_EXCEPTION if OCCURRENCE_EDITS & entry.keys() else INSTANCE_OCCURRENCE


# --------------------------------------------------------------------------------------------
# Placing a calendar's appointments in a window
# --------------------------------------------------------------------------------------------


def floating_span(item: Item) -> tuple[datetime, datetime] | None:
    """The first day's and the day-after-last's UTC midnights of a one-off all-day event (at
    least one day), whatever zone it was anchored in; None when it has no start."""
    start_text, end_text = item_times(item)
    first, last = allday.floating_span(start_text, end_text, None)
    start, end = parse_instant(first), parse_instant(last)
    if start is None:
        return None
    try:
        return start, max(end or start, start + timedelta(days=1))
    except OverflowError:  # the last day of the calendar has no day after it
        return start, end or start


class ExpansionCache:
    """A small bounded LRU of the occurrences a series has in a window.

    The key is what the event STORES (a digest of its id, creation time and every text property:
    the pattern, the times, the zone, the exceptions) and the window, so it can never serve a
    stale answer: an edit from any front-end changes the digest. Bounded by entries and by the
    occurrences held in all of them, so a hostile mailbox cannot grow it."""

    def __init__(self, max_entries: int = 256, max_occurrences: int = 20_000) -> None:
        self.max_entries = max_entries
        self.max_occurrences = max_occurrences
        self._entries: OrderedDict[object, tuple[ExpandedOccurrence, ...]] = OrderedDict()
        self._held = 0
        self._lock = threading.Lock()

    def get(self, key: object) -> tuple[ExpandedOccurrence, ...] | None:
        with self._lock:
            found = self._entries.get(key)
            if found is not None:
                self._entries.move_to_end(key)
            return found

    def put(self, key: object, value: tuple[ExpandedOccurrence, ...]) -> None:
        if len(value) > self.max_occurrences // 4:
            return  # one huge answer would push everything else out
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._held -= len(old)
            self._entries[key] = value
            self._held += len(value)
            while self._entries and (
                len(self._entries) > self.max_entries or self._held > self.max_occurrences
            ):
                _, dropped = self._entries.popitem(last=False)
                self._held -= len(dropped)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._held = 0

    def __len__(self) -> int:
        return len(self._entries)


#: The one cache of the process (every request, every user: the key names the item).
EXPANSIONS = ExpansionCache()


class OutOfTimeError(Exception):
    """The request's expansion budget is spent."""


@dataclass(frozen=True, slots=True)
class Placement:
    """One appointment, or one occurrence of a series, inside a window."""

    #: The stored item: the appointment itself, or the MASTER of the series.
    item: Item
    start: datetime
    end: datetime
    all_day: bool
    #: Where the pattern put the occurrence (its InstanceId); ``None`` for a one-off.
    original_start: datetime | None
    #: The stored edit of this occurrence, ``None`` for one nobody changed (or a one-off).
    entry: Mapping[str, object] | None
    #: The series it is an occurrence of; None for a one-off, and for an answer served from the
    #: cache (only a caller that passes no cache can rely on it).
    series: Series | None = None


@dataclass(frozen=True, slots=True)
class Unplaceable:
    """An appointment the calendar cannot place at all; ``series`` says whether it
    was the series that failed to expand rather than a one-off's times."""

    item: Item
    series: bool


@dataclass(slots=True)
class WindowPlacements:
    """What :func:`place_in_window` found, in the order it found it (callers sort)."""

    placed: list[Placement] = field(default_factory=list)
    #: Series the time ran out for, and events the calendar cannot place.
    skipped: list[Item] = field(default_factory=list)
    #: The part of ``skipped`` that cannot be placed at all, for the caller to log in its own words.
    unplaceable: list[Unplaceable] = field(default_factory=list)
    #: Items that repeat in a way this server cannot expand and were placed as the one-off their
    #: own times make them (only those that have times), for the caller to log if it wants to.
    unexpandable: list[Item] = field(default_factory=list)


def _digest(item: Item) -> bytes:
    """What the event stores, as a 16-byte digest: the id and creation time (they place an event
    that has no times) and every text property (all a series is read from)."""
    props = sorted((p.prop_key, p.value_text or "") for p in item.properties)
    material = repr((item.id, item.created_at, props)).encode("utf-8", "surrogatepass")
    return hashlib.blake2b(material, digest_size=16).digest()


def _scan_days(item: Item, window_start: datetime) -> int:
    """How many days the engine walks to reach the window: a series with a COUNT is counted from
    its first day, one without jumps to the window. The cheap ones are expanded first."""
    raw = _prop(item, RECURRENCE_KEY)
    try:
        counted = Recurrence.from_json(raw).occurrences is not None if raw else False
    except (ValueError, TypeError):
        return 0
    start = parse_instant(calendar_prop(item, "StartTime"))
    if not counted or start is None:
        return 0
    return max((window_start - start).days, 0)


def _has_expandable_pattern(item: Item) -> bool:
    """Whether the item's stored pattern parses and is of a Type this server can expand. Only the
    pattern is read (never the series: that is the expensive step the budget guards)."""
    raw = _prop(item, RECURRENCE_KEY)
    try:
        return bool(raw) and supports(Recurrence.from_json(raw))
    except (ValueError, TypeError):
        return False


def _probe(window: tuple[datetime, datetime]) -> tuple[datetime, datetime]:
    """The window the engine is asked about: it has no empty window (end <= start expands to
    nothing), so an empty one asks for what spans the instant; the overlap rule judges the rows."""
    start, end = window
    return (start, end) if end > start else (start, start + timedelta(microseconds=1))


def _occurrences_of(
    item: Item,
    window: tuple[datetime, datetime],
    days: tuple[datetime, datetime] | None,
    series_reader: Callable[[Item], Series | None],
    cache: ExpansionCache | None,
    out_of_time: Callable[[], bool],
) -> tuple[tuple[ExpandedOccurrence, ...], Series | None] | None:
    """The occurrences of ``item`` in the window, or ``None`` when it is not a series this server
    can expand. Raises :class:`OutOfTimeError` when it would have to expand and the time is up."""
    floating = days is not None and calendar_prop(item, "AllDayEvent") == "1"
    judged = days if floating and days is not None else window
    key = (_digest(item), window, days) if cache is not None else None
    if cache is not None:
        cached = cache.get(key)
        if cached is not None:
            return _overlapping(cached, judged), None
    if not _has_expandable_pattern(item):
        return None  # judged before the time limit: reading the pattern costs nothing (F12)
    if out_of_time():
        raise OutOfTimeError
    series = series_reader(item)
    if series is None:
        return None
    if floating and days is not None:
        # floating dates: the zone dropped, judged against the day window
        found = tuple(replace(series, zone=None).occurrences(*_probe(days)))
    else:
        found = tuple(series.occurrences(*_probe(window)))
    if cache is not None:
        cache.put(key, found)
    return _overlapping(found, judged), series


def _overlapping(
    found: tuple[ExpandedOccurrence, ...], judged: tuple[datetime, datetime]
) -> tuple[ExpandedOccurrence, ...]:
    """The occurrences that start before the window ends and end after it starts."""
    start, end = judged
    return tuple(o for o in found if o.start < end and o.end > start)


def _place_one_off(
    result: WindowPlacements,
    item: Item,
    window: tuple[datetime, datetime],
    days: tuple[datetime, datetime] | None,
    *,
    unexpandable: bool = False,
) -> None:
    window_start, window_end = window
    try:
        if days is not None and calendar_prop(item, "AllDayEvent") == "1":
            span = floating_span(item)
            if span is not None:
                if unexpandable:
                    result.unexpandable.append(item)
                if span[0] < days[1] and span[1] > days[0]:
                    result.placed.append(Placement(item, span[0], span[1], True, None, None))
            return
        times = real_times(item)  # an all-day event: the local midnights of its zone
        if times is None:
            return  # nowhere on the calendar to put it
        if unexpandable:
            result.unexpandable.append(item)
        if times[0] < window_end and times[1] > window_start:
            all_day = calendar_prop(item, "AllDayEvent") == "1"
            result.placed.append(Placement(item, times[0], times[1], all_day, None, None))
    except UNPLACEABLE:
        result.skipped.append(item)
        result.unplaceable.append(Unplaceable(item, False))


def place_in_window(
    items: Iterable[Item],
    window: tuple[datetime, datetime],
    *,
    series: Callable[[Item], Series | None],
    floating_days: tuple[date, date] | None = None,
    budget: float | None = None,
    cache: ExpansionCache | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> WindowPlacements:
    """Every appointment, occurrence and exception of ``items`` in the window, unsorted.

    ``window`` is the REAL instants asked about; a row overlaps when it starts before the window
    ends and ends after it starts. A recurring master is never a placement of its own: its live
    occurrences are, each at the times of its edit if it has one, a deleted one not at all. An
    appointment whose pattern cannot be expanded is placed as the one-off its own times make it.

    ``series`` reads an item's series (each caller passes its own module's ``series_of``, looked
    up when it calls). ``floating_days`` (first day, day after the last) is the web's: all-day
    events are then floating dates judged against those days; without it they are the real local
    midnights of their zone (EWS). One-offs are placed in item order, then series cheapest first,
    each within ``budget`` seconds of expansion (None: no limit); the series left over, and those
    the calendar cannot place at all, come back in ``skipped`` (never an error). ``cache`` (None:
    none) remembers what a series has in a window."""
    days: tuple[datetime, datetime] | None = None
    if floating_days is not None:
        first, after = floating_days
        days = (
            datetime(first.year, first.month, first.day, tzinfo=UTC),
            datetime(after.year, after.month, after.day, tzinfo=UTC),
        )
    deadline = None if budget is None else clock() + budget
    result = WindowPlacements()
    repeating: list[Item] = []
    for item in items:
        if any(p.prop_key == RECURRENCE_KEY and p.value_text for p in item.properties):
            repeating.append(item)
        else:
            _place_one_off(result, item, window, days)
    repeating.sort(key=lambda item: (_scan_days(item, window[0]), item.id))
    for item in repeating:
        try:
            found = _occurrences_of(
                item,
                window,
                days,
                series,
                cache,
                lambda: deadline is not None and clock() >= deadline,
            )
        except OutOfTimeError:
            result.skipped.append(item)
            continue
        except UNPLACEABLE:
            result.skipped.append(item)
            result.unplaceable.append(Unplaceable(item, True))
            continue
        if found is None:  # a pattern this server cannot expand reads as a one-off
            _place_one_off(result, item, window, days, unexpandable=True)
            continue
        occurrences, read = found
        all_day = calendar_prop(item, "AllDayEvent") == "1"
        result.placed.extend(
            Placement(item, o.start, o.end, all_day, o.original_start, o.exception, read)
            for o in occurrences
        )
    return result
