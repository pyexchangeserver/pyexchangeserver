"""The one place a task is completed, un-completed and advanced.

EAS (Sync Change), EWS (UpdateItem / DeleteItem) and the web Reminders each carried a copy of
"what a completed task looks like" and of "completing one instance of a repeating task moves it on
and files the finished one" ([MS-ASTASK] 2.2.2.21 Regenerate / 2.2.2.11 DeadOccur,
[MS-OXWSTASK] 2.2.4.6). This is that body, once. It imports only ``store`` and ``content`` (never
``eas/``, ``ews/`` or ``web/``) and writes stored keys through
:func:`~pyexchangeserver.store.properties.apply_property_changes`.

What stays in each front-end: EAS's millisecond ``DateCompleted`` stamp, its echo to the device
and its replace semantics; EWS's ``IPM.Task`` gate and its field-by-field completion parsing; the
web's lookup, version check and "already complete" no-op. "The day it was done" of a task that
repeats after completion is a parameter: EAS/EWS pass nothing (the UTC day of the stamp, else
today in UTC), the web passes the day in the user's zone.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .content import timefmt
from .content.recurrence import Recurrence
from .content.task_repeat import REGENERATING_TYPES, day_of, move_to, next_in_pattern, regenerated
from .store import Item, ItemProperty, create_item, touch_item
from .store import properties as store_properties
from .store.constants import PT_UNICODE

RECURRENCE_KEY = "eas:Tasks:_recurrence"
#: The Tasks-only Recurrence children (:class:`TaskRecurrenceExtras`), beside RECURRENCE_KEY.
RECURRENCE_EXT_KEY = "eas:Tasks:_recurrence_ext"
#: The completion state: Complete / DateCompleted are the [MS-ASTASK] wire elements, _status and
#: _percent the EWS refinements beside them (the same keys as ``ews.fieldmaps.TASK_*_KEY``).
COMPLETE_KEY = "eas:Tasks:Complete"
DATE_COMPLETED_KEY = "eas:Tasks:DateCompleted"
STATUS_KEY = "eas:Tasks:_status"
PERCENT_KEY = "eas:Tasks:_percent"
#: On a finished occurrence copy: the id of the repeating task it was filed from. It names the
#: source exactly, so two tasks that repeat with the same subject and dates keep one finished
#: copy each (:func:`_already_filed`).
FILED_FROM_KEY = "eas:Tasks:_filed_from"
#: The date elements an advancing task moves to its next occurrence (all but the reminder are the
#: task's own dates; the reminder keeps its distance from the due date).
MOVING_DATES = tuple(
    f"eas:Tasks:{tag}"
    for tag in ("StartDate", "UtcStartDate", "DueDate", "UtcDueDate", "ReminderTime")
)
_START_DATE = "eas:Tasks:StartDate"
_UTC_START_DATE = "eas:Tasks:UtcStartDate"
_DUE_DATE = "eas:Tasks:DueDate"
_UTC_DUE_DATE = "eas:Tasks:UtcDueDate"

_PUNCTUATED = "%Y-%m-%dT%H:%M:%S.000Z"


@dataclass(slots=True)
class TaskRecurrenceExtras:
    """The Tasks-only ``Recurrence`` children ([MS-ASTASK] 2.2.2.20) the shared
    :class:`Recurrence` model does not carry -- Calendar has no such elements, so they are
    stored beside it (``eas:Tasks:_recurrence_ext``) instead of widening that model.

    ``regenerate`` is "repeat after completion" (a completed instance regenerates), 2.2.2.21;
    ``dead_occur`` marks the task an instance of a recurring task, 2.2.2.11; ``start`` is kept
    exactly as the device sent it and canonicalised only when served."""

    start: str | None = None
    regenerate: int | None = None
    dead_occur: int | None = None
    calendar_type: int | None = None
    is_leap_month: int | None = None

    def to_json(self) -> str:
        return json.dumps({k: v for k, v in asdict(self).items() if v is not None})

    @classmethod
    def from_json(cls, raw: str) -> TaskRecurrenceExtras:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in json.loads(raw).items() if k in known})


def extras_of(raw: str | None) -> TaskRecurrenceExtras:
    """The stored extras; a missing or corrupt row reads as "none stored" (never raises)."""
    if not raw:
        return TaskRecurrenceExtras()
    try:
        return TaskRecurrenceExtras.from_json(raw)
    except (ValueError, TypeError, AttributeError):  # a corrupt row serves as "none stored"
        return TaskRecurrenceExtras()


def now_punctuated(now: datetime | None = None) -> str:
    """An instant (default: now) as tasks store it, UTC: ``2026-07-13T09:00:00.000Z``."""
    return timefmt.strftime((now or datetime.now(UTC)).astimezone(UTC), _PUNCTUATED)


def mark_completed(
    state: dict[str, str | None], date_completed: str | None = None, *, now: datetime | None = None
) -> None:
    """Fold a "completed" hint onto the running task state (Complete, Completed, 100 %).

    An explicit ``date_completed`` wins; otherwise a completion that carries no date stamps the
    current instant (``now``, default the clock), but never overwrites one an earlier directive in
    the same write already set.
    """
    state[COMPLETE_KEY] = "1"
    state[STATUS_KEY] = "Completed"
    state[PERCENT_KEY] = "100"
    if date_completed is not None:
        state[DATE_COMPLETED_KEY] = date_completed
    elif not state.get(DATE_COMPLETED_KEY):
        state[DATE_COMPLETED_KEY] = now_punctuated(now)


def mark_not_started(state: dict[str, str | None]) -> None:
    """Fold a "not started" hint onto the running task state (clears the date)."""
    state[COMPLETE_KEY] = "0"
    state[STATUS_KEY] = "NotStarted"
    state[PERCENT_KEY] = "0"
    state[DATE_COMPLETED_KEY] = None


@dataclass(frozen=True, slots=True)
class Advanced:
    """What :func:`advance_on_completion` did: the task moved on, and ``finished`` is the
    completed occurrence it filed as a task of its own (None when an identical one was already
    there)."""

    finished: Item | None


@dataclass(frozen=True, slots=True)
class _Next:
    """Where a repeating task goes on completion: the day-shift of its dates, the pattern it
    keeps (a regenerating one with an Occurrences count has one fewer left) and, for a task that
    repeats after completion, the date its recurrence now counts from."""

    days: int
    recurrence: Recurrence
    anchor: date | None


def _today() -> date:
    return datetime.now(UTC).date()


def _bag(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _next_occurrence(
    rec: Recurrence, extras: TaskRecurrenceExtras, props: Mapping[str, str | None], done: date
) -> _Next | None:
    """The occurrence after the one just completed; None when the series has no more.

    A regenerating task falls due again ``Interval`` days/weeks/months/years after the day it was
    DONE ([MS-ASTASK] 2.2.2.21); any other follows its pattern from the occurrence it was on (its
    due date, else its start date), counted from the recurrence ``Start`` so Occurrences and Until
    end it where the pattern says. A task with no date to move on from does not advance."""
    start = day_of(props.get(_START_DATE))
    current = (
        day_of(props.get(_DUE_DATE))
        or start
        or day_of(props.get(_UTC_DUE_DATE))
        or day_of(props.get(_UTC_START_DATE))
    )
    if current is None:
        return None
    until = day_of(rec.until)
    if extras.regenerate == 1 and rec.type in REGENERATING_TYPES:
        following = regenerated(rec, done)
        if following is None or (until is not None and following > until):
            return None
        left = rec.occurrences
        if left is not None and left <= 1:
            return None
        days = (following - current).days
        kept = rec if left is None else replace(rec, occurrences=left - 1)
        return _Next(days, kept, start + timedelta(days=days) if start else following)
    following = next_in_pattern(rec, day_of(extras.start) or start or current, current, until)
    return None if following is None else _Next((following - current).days, rec, None)


def advance_on_completion(
    session: Session, item: Item, before: Mapping[str, str | None], *, done: date | None = None
) -> Advanced | None:
    """Completing one instance of a repeating task: file it as its own task, move the task on.

    Called right after a change (EAS Change, EWS UpdateItem, web tick) was applied to ``item``;
    ``before`` is its property bag as it was. When the change took a repeating task from
    not-complete to complete and the series has a next occurrence:

    * the completed occurrence becomes a task of its own -- a copy of the task as the change left
      it, flagged ``DeadOccur`` ([MS-ASTASK] 2.2.2.11: "an instance of a recurring task"), which
      is what Exchange does (PidLidTaskDeadOccurrence: "when you copy a task to generate a new
      instance, this property is set to TRUE on the copy, which is the completed instance");
    * ``item`` itself, the repeating task, moves its dates to the next occurrence and is not
      complete: the next date of its pattern, or for ``Regenerate`` = 1 the completion date plus
      the interval, which also restarts the recurrence from there.

    ``done`` is "the day it was done" for a repeat-after-completion task: None is the EAS/EWS rule
    (the UTC day of the stored DateCompleted, else today in UTC), the web passes the day in the
    user's zone.

    A series with no next occurrence (its Occurrences used up, its Until passed) just stays
    completed and is marked ``DeadOccur``. Returns what was done, or None when nothing advanced
    (not a completion, not a repeating task, a series already over, or the last one). The caller
    tells the device that made the change when there is one to tell.
    """
    props = _bag(item)
    if before.get(COMPLETE_KEY) == "1" or props.get(COMPLETE_KEY) != "1":
        return None
    raw = props.get(RECURRENCE_KEY)
    if not raw:
        return None
    try:
        rec = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return None
    if extras_of(before.get(RECURRENCE_EXT_KEY)).dead_occur:
        return None  # the series was already over
    extras = extras_of(props.get(RECURRENCE_EXT_KEY))
    if done is None:
        done = day_of(props.get(DATE_COMPLETED_KEY)) or _today()
    following = _next_occurrence(rec, extras, props, done)
    if following is None:
        store_properties.apply_property_changes(
            item, {RECURRENCE_EXT_KEY: replace(extras, dead_occur=1).to_json()}
        )
        return None
    finished = None
    if not _already_filed(session, item, props):
        finished = _file_finished(session, item, extras)
    _move_on(session, item, props, extras, following)
    return Advanced(finished)


def _move_on(
    session: Session,
    item: Item,
    props: Mapping[str, str | None],
    extras: TaskRecurrenceExtras,
    following: _Next,
) -> None:
    """The repeating task itself moves to its next occurrence, open again."""
    changes: dict[str, str | None] = {}
    for key in MOVING_DATES:
        text = props.get(key)
        day = day_of(text)
        if text and day is not None:
            changes[key] = move_to(text, day + timedelta(days=following.days))
    changes[COMPLETE_KEY] = "0"
    changes.update({DATE_COMPLETED_KEY: None, STATUS_KEY: None, PERCENT_KEY: None})
    changes[RECURRENCE_KEY] = following.recurrence.to_json()
    moved = replace(extras, dead_occur=None)
    if following.anchor is not None and extras.start:
        moved.start = move_to(extras.start, following.anchor)
    changes[RECURRENCE_EXT_KEY] = None if moved == TaskRecurrenceExtras() else moved.to_json()
    store_properties.apply_property_changes(item, changes)
    touch_item(session, item)


def skip_occurrence(session: Session, item: Item, *, today: date | None = None) -> bool:
    """Delete just the current occurrence of a repeating task: the task moves on to the next one.

    [MS-OXWSTASK] AffectedTaskOccurrences ``SpecifiedOccurrenceOnly``. The skipped occurrence is
    not completed, so no finished copy is filed (unlike :func:`advance_on_completion`); the task
    is open again on the next occurrence's dates, counted from ``today`` (default: today in UTC)
    for a regenerating one. False when the task does not repeat, when it is a finished occurrence
    (a copy :func:`advance_on_completion` filed, which keeps the recurrence but is no part of the
    series any more), or when the series has no next occurrence: there is nothing to move on to,
    and the caller deletes the task, as deleting the last occurrence does.
    """
    props = _bag(item)
    raw = props.get(RECURRENCE_KEY)
    if not raw:
        return False
    try:
        rec = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return False
    extras = extras_of(props.get(RECURRENCE_EXT_KEY))
    if props.get(COMPLETE_KEY) == "1" and extras.dead_occur:
        return False  # a finished occurrence is a task of its own: deleting it is a plain delete
    following = _next_occurrence(rec, extras, props, today if today is not None else _today())
    if following is None:
        return False
    _move_on(session, item, props, extras, following)
    return True


def _already_filed(session: Session, item: Item, props: Mapping[str, str | None]) -> bool:
    """Whether an identical finished occurrence of THIS task is already in its folder.

    A Sync Change the server did not answer in time is sent again by the device with the dates it
    still holds, which would complete (and file) the same occurrence a second time; the task still
    moves on to the same next date, but the finished one is not filed twice."""
    for other in session.scalars(
        select(Item).where(
            Item.folder_id == item.folder_id,
            Item.message_class == item.message_class,
            Item.subject == item.subject,
            Item.id != item.id,
        )
    ):
        theirs = _bag(other)
        finished = (
            theirs.get(COMPLETE_KEY) == "1" and extras_of(theirs.get(RECURRENCE_EXT_KEY)).dead_occur
        )
        if (
            finished
            and theirs.get(FILED_FROM_KEY) == str(item.id)
            and all(
                theirs.get(key) == props.get(key)
                for key in (DATE_COMPLETED_KEY, _DUE_DATE, _START_DATE)
            )
        ):
            return True
    return False


def _file_finished(session: Session, item: Item, extras: TaskRecurrenceExtras) -> Item:
    """The completed occurrence: everything the change left, as its own (finished) task."""
    return create_item(
        session,
        folder=item.folder,
        message_class=item.message_class,
        subject=item.subject,
        native_body_type=item.native_body_type,
        body=item.body,
        date_received=item.date_received,
        properties=[
            ItemProperty(
                prop_key=p.prop_key,
                prop_type=p.prop_type,
                value_text=p.value_text,
                value_blob=p.value_blob,
            )
            for p in item.properties
            if p.prop_key not in (RECURRENCE_EXT_KEY, FILED_FROM_KEY)
        ]
        + [
            ItemProperty(prop_key=FILED_FROM_KEY, prop_type=PT_UNICODE, value_text=str(item.id)),
            ItemProperty(
                prop_key=RECURRENCE_EXT_KEY,
                prop_type=PT_UNICODE,
                value_text=replace(extras, dead_occur=1).to_json(),
            ),
        ],
    )
