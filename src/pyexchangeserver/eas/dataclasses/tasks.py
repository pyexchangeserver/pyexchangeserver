"""The Tasks data class ([MS-ASTASK]) — iOS Reminders.

Flat scalar fields (subject, dates, completion, reminder) round-trip through the
property bag; the nested ``Recurrence`` element maps to/from the shared
:class:`Recurrence` model (JSON in a reserved property), mirroring Calendar.
Tasks-only recurrence sub-fields the shared model does not carry (``Start``,
``Regenerate``, ``DeadOccur``, ``CalendarType``, ``IsLeapMonth``) live in a second reserved
property (:class:`TaskRecurrenceExtras`), so Calendar's use of the shared model is untouched.

``Categories`` ([MS-ASTASK] 2.2.2.2) rides beside the recurrence as a JSON list under
:data:`CATEGORIES_KEY`, the row EWS ``item:Categories`` reads and writes. Like the recurrence it
lives outside the flat bag: a Change that carries the container replaces the set (an empty
``<Categories/>`` clears it) and one that omits it leaves the stored tags alone, so a phone that
never sends them does not wipe what the Mac tagged.

Completing an instance of a repeating task advances it ([MS-ASTASK] 2.2.2.21 Regenerate / 2.2.2.11
DeadOccur): see :func:`advance_on_completion`, which the EWS UpdateItem path calls as well.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from ... import taskstate
from ...content.recurrence import WEEKLY, Recurrence, nth_week
from ...store import Folder, Item, ItemProperty
from ...taskstate import COMPLETE_KEY as COMPLETE_KEY
from ...taskstate import DATE_COMPLETED_KEY as DATE_COMPLETED_KEY
from ...taskstate import PERCENT_KEY as PERCENT_KEY
from ...taskstate import RECURRENCE_EXT_KEY as RECURRENCE_EXT_KEY
from ...taskstate import RECURRENCE_KEY as RECURRENCE_KEY
from ...taskstate import STATUS_KEY as STATUS_KEY
from ...taskstate import Advanced as Advanced
from ...taskstate import TaskRecurrenceExtras as TaskRecurrenceExtras
from ...taskstate import advance_on_completion as advance_on_completion
from ...taskstate import extras_of
from ...taskstate import skip_occurrence as skip_occurrence
from ..echo import request_echo
from ..wbxml import Element
from .calendar import _del_prop, _prop, _set_prop, parse_recurrence
from .datatypes import format_email_datetime, parse_int
from .email import BodyPreference, UnsupportedChangeError
from .flat import Field, FlatDataClass

logger = logging.getLogger(__name__)

NS = "Tasks"
PT_UNICODE = 0x1F
#: The date elements an advancing task moves (kept under the old name for its importers).
_MOVING_DATES = taskstate.MOVING_DATES
#: The task's category names (JSON list), the stored form of ``tasks:Categories``.
CATEGORIES_KEY = "eas:Tasks:_categories"
REMINDER_SET_KEY = "eas:Tasks:ReminderSet"
REMINDER_TIME_KEY = "eas:Tasks:ReminderTime"
#: What a Change that omits them does NOT delete ([MS-ASTASK] 3.2.5.3.1 / 3.2.5.3.2): "if the
#: Importance element is not included as a child element of the airsync:Change element ... the
#: server MUST NOT delete the element from its message store, but rather keep its value
#: unchanged", and the same for a ReminderSet "previously set on a task". Every other task element
#: a Change leaves out is deleted ([MS-ASCMD] 2.2.3.24). Real clients do omit them -- the spec
#: carves them out for exactly that -- so a Reminders edit that sends only a new title must not
#: drop the priority or the alert.
_KEPT_WHEN_OMITTED = frozenset({"Importance", "ReminderSet"})

_TAGS = (
    "Importance",
    "StartDate",
    "UtcStartDate",
    "DueDate",
    "UtcDueDate",
    "Complete",
    "DateCompleted",
    "ReminderSet",
    "ReminderTime",
    "Sensitivity",
)

#: Recurrence sub-fields shared with the Calendar model, in the order [MS-ASTASK] 2.2.2.20 lists the
#: Recurrence children: Type, Start, then these, then the Tasks-only ones, then FirstDayOfWeek
#: (:func:`serialize_recurrence` weaves them together).
_PATTERN_FIELDS = (
    ("Until", "until"),
    ("Occurrences", "occurrences"),
    ("Interval", "interval"),
    ("DayOfWeek", "day_of_week"),
    ("DayOfMonth", "day_of_month"),
    ("WeekOfMonth", "week_of_month"),
    ("MonthOfYear", "month_of_year"),
)
#: The recurrence Types whose response carries a CalendarType ([MS-ASTASK] 2.2.2.4): monthly,
#: monthly-nth, yearly and yearly-nth; the default calendar is 0.
_CALENDAR_TYPE_RECURRENCES = frozenset({2, 3, 5, 6})
DEFAULT_CALENDAR_TYPE = 0

#: Tasks-only children, after MonthOfYear and before FirstDayOfWeek.
_EXTRA_FIELDS = (
    ("Regenerate", "regenerate"),
    ("DeadOccur", "dead_occur"),
    ("CalendarType", "calendar_type"),
    ("IsLeapMonth", "is_leap_month"),
)

#: A stored task dateTime: the compact form (``20260713T090000[Z]``) or the extended one
#: (``2026-07-13T09:00:00[.000][Z]``) -- tasks keep what the device sent.
_DATETIME = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})T(\d{2}):?(\d{2}):?(\d{2})(?:\.(\d{1,6}))?Z?")


#: Recurrence Types ([MS-ASTASK] 2.2.2.29) and the children each allows. The element lists are
#: the "MUST only be included when the Type is ..." sentences of 2.2.2.9 (DayOfMonth), 2.2.2.10
#: (DayOfWeek), 2.2.2.4 (CalendarType) and 2.2.2.31 (WeekOfMonth).
_DAY_OF_MONTH_TYPES = frozenset({2, 5})
_WEEK_OF_MONTH_TYPES = frozenset({3, 6})


def invalid_task_reason(app_data: Element, *, adding: bool) -> str | None:
    """Why a client's task is refused (per-command Status 6), or None when it is acceptable.

    The narrow set [MS-ASTASK] words as "the server responds with a status 6 error": a
    ``ReminderSet`` other than 0 or 1 (2.2.2.22); inside a ``Recurrence``, a ``DayOfMonth`` unless
    Type is 2 or 5, a ``DayOfWeek`` when it is 2 or 5, a ``WeekOfMonth`` unless it is 3 or 6, a
    ``CalendarType`` unless it is 2, 3, 5 or 6, a ``FirstDayOfWeek`` outside 0..6, and a
    ``Recurrence`` with no ``Type`` (2.2.2.29; an Add only -- a Change that sends part of the
    pattern is left to the replace rules). An empty ``ReminderSet`` / ``Recurrence`` is the
    "clear this field" form and is accepted. The reason names the rule, never the value.
    """
    reminder = app_data.find("ReminderSet")
    if reminder is not None and (reminder.text or "").strip() not in ("", "0", "1"):
        return "ReminderSet is neither 0 nor 1"
    recurrence = app_data.find("Recurrence")
    if recurrence is None or not recurrence.children:
        return None
    type_el = recurrence.find("Type")
    if type_el is None:
        return "Recurrence has no Type" if adding else None
    kind = parse_int(type_el.text)
    if kind is None:
        return "Recurrence Type is not a number"
    if recurrence.find("DayOfMonth") is not None and kind not in _DAY_OF_MONTH_TYPES:
        return "DayOfMonth outside a Type 2 or 5 Recurrence"
    if recurrence.find("DayOfWeek") is not None and kind in _DAY_OF_MONTH_TYPES:
        return "DayOfWeek in a Type 2 or 5 Recurrence"
    if recurrence.find("WeekOfMonth") is not None and kind not in _WEEK_OF_MONTH_TYPES:
        return "WeekOfMonth outside a Type 3 or 6 Recurrence"
    if recurrence.find("CalendarType") is not None and kind not in _CALENDAR_TYPE_RECURRENCES:
        return "CalendarType outside a Type 2, 3, 5 or 6 Recurrence"
    first_day = recurrence.find("FirstDayOfWeek")
    if first_day is not None and first_day.text:
        day = parse_int(first_day.text)
        if day is None or not 0 <= day <= 6:
            return "FirstDayOfWeek outside 0..6"
    return None


def _stored_categories(item: Item) -> list[str]:
    raw = next((p.value_text for p in item.properties if p.prop_key == CATEGORIES_KEY), None)
    try:
        names = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def _xs_datetime(text: str | None) -> str | None:
    """A stored task dateTime as xs:dateTime (``yyyy-MM-ddTHH:mm:ss.fffZ``), None if it is not one.

    Tasks.xsd types ``Recurrence/Start`` as xs:dateTime; a device may have sent (and the item
    kept verbatim) the compact calendar form. The wall-clock fields are carried over unchanged,
    since StartDate/DueDate are *local* dates and Start "specifies the local start date for the
    recurrence" ([MS-ASTASK] 2.2.2.25)."""
    match = _DATETIME.fullmatch((text or "").strip())
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction = match.groups()
    try:
        datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
    except ValueError:
        return None
    millis = (fraction or "0").ljust(3, "0")[:3]
    return f"{year}-{month}-{day}T{hour}:{minute}:{second}.{millis}Z"


def parse_recurrence_extras(element: Element) -> TaskRecurrenceExtras:
    """The Tasks-only children of a ``Recurrence`` element a device sent."""

    def _int(tag: str) -> int | None:
        child = element.find(tag)
        return parse_int(child.text) if child is not None else None

    start = element.find("Start")
    return TaskRecurrenceExtras(
        start=start.text if start is not None and start.text else None,
        regenerate=_int("Regenerate"),
        dead_occur=_int("DeadOccur"),
        calendar_type=_int("CalendarType"),
        is_leap_month=_int("IsLeapMonth"),
    )


def serialize_recurrence(rec: Recurrence, extras: TaskRecurrenceExtras, start: str) -> Element:
    """Mirror of calendar's serializer with Tasks-namespace tags, children in [MS-ASTASK]
    2.2.2.20's order. ``Start`` is REQUIRED in a response (2.2.2.25); the caller resolves it."""
    element = Element(NS, "Recurrence")

    def _leaf(tag: str, value: object) -> None:
        if value is not None:
            element.add(Element(NS, tag, text=str(value)))

    _leaf("Type", rec.type)
    _leaf("Start", start)
    for tag, attr in _PATTERN_FIELDS:
        value = getattr(rec, attr)
        _leaf(tag, nth_week(rec) if tag == "WeekOfMonth" and value is None else value)
    for tag, attr in _EXTRA_FIELDS:
        value = getattr(extras, attr)
        if attr == "calendar_type" and value is None and rec.type in _CALENDAR_TYPE_RECURRENCES:
            # [MS-ASTASK] 2.2.2.4: a response carries at least one CalendarType for Type 2, 3, 5
            # and 6 -- 0 is the default (Gregorian-based) calendar when the device sent none.
            value = DEFAULT_CALENDAR_TYPE
        _leaf(tag, value)
    # [MS-ASTASK] 2.2.2.16: FirstDayOfWeek MUST be present for a weekly
    # pattern; a client may omit it on Add, so default to Sunday (0).
    first_day = rec.first_day_of_week
    if first_day is None and rec.type == WEEKLY:
        first_day = 0
    _leaf("FirstDayOfWeek", first_day)
    return element


def _normalize_completion(app: Element, item: Item) -> None:
    """Coerce the completion pair into a spec-legal shape.

    [MS-ASTASK] 2.2.2.5: Complete is a REQUIRED element whose value MUST be 0
    or 1. The conformance client types it ``byte?`` (Common/Common/Task.cs), so
    an omitted Complete deserializes to null and fails the
    ``Complete == 0 || Complete == 1`` check (MS-ASTASK_R119) — a task the client
    never marked complete still needs an explicit ``<Complete>0</Complete>``.
    [MS-ASTASK] 2.2.2.9: DateCompleted appears in the response only when Complete
    is 1, so drop a stray DateCompleted when the task is not complete -- and 2.2.2.8: it
    "MUST be included in the response if the Complete element value is 1", so a completed task
    stored without one (before :func:`stamp_completion` dated every completion, or written by a
    path that did not) is served with the time it last changed, the closest thing the store knows.
    """
    complete = app.find("Complete")
    value = "1" if (complete is not None and complete.text == "1") else "0"
    if complete is None:
        app.add(Element(NS, "Complete", text=value))
    else:
        complete.text = value
    if value != "1":
        app.children = [child for child in app.children if child.tag != "DateCompleted"]
        return
    dated = app.find("DateCompleted")
    if dated is None:
        app.add(Element(NS, "DateCompleted", text=format_email_datetime(item.updated_at)))
    elif not dated.text:
        dated.text = format_email_datetime(item.updated_at)


def stamp_completion(item: Item) -> None:
    """A completed task carries the date it was completed.

    [MS-ASTASK] 2.2.2.8: "The DateCompleted element MUST be included in the response if the
    Complete element value is 1." A client that completes a task sends ``Complete`` 1 and often
    nothing else (the Reminders app does), so the server dates the completion itself -- now, in the
    punctuated form Tasks use -- exactly as EWS does when the Mac completes one. A date the client
    did send is kept."""
    if _prop(item, COMPLETE_KEY) == "1" and not (_prop(item, DATE_COMPLETED_KEY) or "").strip():
        _set_prop(item, DATE_COMPLETED_KEY, format_email_datetime(datetime.now(UTC)))


class TasksClass:
    def __init__(self) -> None:
        self._flat = FlatDataClass(
            message_class="IPM.Task",
            subject=Field(NS, "Subject"),
            has_body=True,
            fields=[Field(NS, tag) for tag in _TAGS],
            keep_on_omit=_KEPT_WHEN_OMITTED,
        )

    def serialize(self, item: Item, prefs: list[BodyPreference]) -> Element:
        app = self._flat.serialize(item, prefs)
        rec_json = _prop(item, RECURRENCE_KEY)
        if rec_json:
            extras = _stored_extras(item)
            app.add(
                serialize_recurrence(
                    Recurrence.from_json(rec_json), extras, _recurrence_start(item, extras)
                )
            )
        categories = _stored_categories(item)
        if categories:
            container = app.add(Element(NS, "Categories"))
            for name in categories:
                container.add(Element(NS, "Category", text=name))
        _normalize_completion(app, item)
        if app.find("Sensitivity") is None:
            # [MS-ASTASK] 2.2.2.24: a task is Normal (0) unless it was marked otherwise.
            app.add(Element(NS, "Sensitivity", text="0"))
        return app

    def create(self, session: Session, folder: Folder, app_data: Element) -> Item | None:
        reason = invalid_task_reason(app_data, adding=True)
        if reason is not None:
            logger.warning("task Add refused: %s", reason)
            return None  # the Sync layer answers the Add with Status 6
        item = self._flat.create(session, folder, app_data)
        self._store_recurrence(session, item, app_data)
        self._store_categories(session, item, app_data)
        stamp_completion(item)
        return item

    @staticmethod
    def _keep_the_reminder(item: Item, app_data: Element, before: Mapping[str, str | None]) -> None:
        """A reminder that is kept (``ReminderSet`` omitted) keeps its time.

        [MS-ASTASK] 3.2.5.3.2: a ``ReminderSet`` the Change leaves out is not deleted, so a task
        that was set to remind stays set. Its ``ReminderTime`` is an ordinary task element the
        Change replaces or drops; dropping it here would leave "remind me" with no time to remind
        at. So when the Change does not mention ``ReminderSet`` and sends no new ``ReminderTime``,
        the stored one stays too. (A Change that says ``ReminderSet`` 0 or sends its own time is
        taken at its word.)"""
        if app_data.find("ReminderSet") is not None or app_data.find("ReminderTime") is not None:
            return
        if _prop(item, REMINDER_SET_KEY) != "1" or _prop(item, REMINDER_TIME_KEY) is not None:
            return
        time = before.get(REMINDER_TIME_KEY)
        if time:
            _set_prop(item, REMINDER_TIME_KEY, time)

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: Sequence[str] | None = None,
    ) -> None:
        reason = invalid_task_reason(app_data, adding=False)
        if reason is not None:
            raise UnsupportedChangeError(reason)  # the Sync layer answers the Change with Status 6
        before = {p.prop_key: p.value_text for p in item.properties}
        self._flat.update(session, item, app_data, supported)
        self._keep_the_reminder(item, app_data, before)
        # A Change is the whole task ([MS-ASCMD] 2.2.3.24: "if an in-schema property is not
        # specified in a change request, the property is actively deleted"; the Supported element
        # names no task element, so nothing is ghosted -- except the two [MS-ASTASK] 3.2.5.3
        # carves out, Importance and ReminderSet, which :data:`_KEPT_WHEN_OMITTED` keeps), so one
        # that leaves <Recurrence> out also ends the repeat: "Repeat: Never" works whether the
        # phone sends the element empty or drops it. Recurrence lives outside the flat bag, hence
        # the explicit rule here. The one exception is the Change that COMPLETES the task: its
        # Recurrence is where a client puts the DeadOccur it MUST send then (2.2.2.11), so a
        # completion that omits it is taken to mean "no news about the repeat", not "stop
        # repeating".
        completing = before.get(COMPLETE_KEY) != "1" and _prop(item, COMPLETE_KEY) == "1"
        self._store_recurrence(
            session,
            item,
            app_data,
            clear_when_omitted=(supported is None or "Recurrence" in supported) and not completing,
        )
        self._store_categories(session, item, app_data)
        stamp_completion(item)  # before the task advances: the finished copy carries the date too
        advanced = advance_on_completion(session, item, before)
        if advanced is not None:
            # The device sent "this reminder is done"; it holds the server's answer only if it
            # is told: the reminder moved on, and the finished one is a task it has never seen.
            request_echo(session, item)
            if advanced.finished is not None:
                request_echo(session, advanced.finished, new=True)

    def _store_categories(self, session: Session, item: Item, app_data: Element) -> None:
        """Store the Change's ``Categories`` container (replace; empty clears); absent keeps."""
        container = app_data.find("Categories")
        if container is None:
            return
        names = [child.text or "" for child in container.children if child.tag == "Category"]
        row = next((p for p in item.properties if p.prop_key == CATEGORIES_KEY), None)
        if names:
            if row is not None:
                row.value_text = json.dumps(names)
            else:
                item.properties.append(
                    ItemProperty(
                        prop_key=CATEGORIES_KEY, prop_type=PT_UNICODE, value_text=json.dumps(names)
                    )
                )
        elif row is not None:
            item.properties.remove(row)
        session.flush()

    def _store_recurrence(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        *,
        clear_when_omitted: bool = False,
    ) -> None:
        """Persist the pattern a device sent, with the Tasks-only children beside it.

        A ``Recurrence`` that carries children REPLACES the stored pattern and its extras
        together (so a Change that drops ``Regenerate`` turns regenerating off). One with no
        children at all is the empty-element form of "clear this field": the task stops
        repeating (iOS "Repeat: Never"). A Change that leaves it out clears it too when
        ``clear_when_omitted`` (see :meth:`update`)."""
        rec_el = app_data.find("Recurrence")
        if rec_el is None:
            if clear_when_omitted:
                _del_prop(item, RECURRENCE_KEY)
                _del_prop(item, RECURRENCE_EXT_KEY)
                session.flush()
            return
        if not rec_el.children:
            _del_prop(item, RECURRENCE_KEY)
            _del_prop(item, RECURRENCE_EXT_KEY)
        else:
            recurrence = parse_recurrence(rec_el)
            # CalendarType / IsLeapMonth are a Tasks-only extra here (TaskRecurrenceExtras,
            # served from there): the shared model keeps them for Calendar, not twice.
            recurrence.calendar_type = recurrence.is_leap_month = None
            if recurrence.occurrences is not None and recurrence.until is not None:
                # [MS-ASTASK] 3.2.5.3.4: with both, the server MUST respect Occurrences and
                # ignore Until.
                recurrence.until = None
            _set_prop(item, RECURRENCE_KEY, recurrence.to_json())
            extras = parse_recurrence_extras(rec_el)
            if extras == TaskRecurrenceExtras():
                _del_prop(item, RECURRENCE_EXT_KEY)
            else:
                _set_prop(item, RECURRENCE_EXT_KEY, extras.to_json())
        session.flush()


def _stored_extras(item: Item) -> TaskRecurrenceExtras:
    return extras_of(_prop(item, RECURRENCE_EXT_KEY))


def served_recurrence(item: Item) -> tuple[Recurrence, TaskRecurrenceExtras, str] | None:
    """The task's repeat as it is served on either protocol: the pattern, its Tasks-only
    children and the ``Start`` ([MS-ASTASK] 2.2.2.25) to serve with them; None for a task that
    does not repeat (or whose stored pattern is unreadable)."""
    raw = _prop(item, RECURRENCE_KEY)
    if not raw:
        return None
    try:
        rec = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return None
    extras = _stored_extras(item)
    return rec, extras, _recurrence_start(item, extras)


def _recurrence_start(item: Item, extras: TaskRecurrenceExtras) -> str:
    """The ``Recurrence/Start`` to serve ([MS-ASTASK] 2.2.2.25 makes it required).

    What the device sent; for a task whose recurrence arrived without one (EWS-created, or
    imported), the task's own StartDate, else its DueDate, as the item's local date; the UTC
    forms and finally the creation time keep a date-less task from serving a Recurrence
    without a Start."""
    for candidate in (
        extras.start,
        _prop(item, "eas:Tasks:StartDate"),
        _prop(item, "eas:Tasks:DueDate"),
        _prop(item, "eas:Tasks:UtcStartDate"),
        _prop(item, "eas:Tasks:UtcDueDate"),
    ):
        start = _xs_datetime(candidate)
        if start is not None:
            return start
    return format_email_datetime(item.created_at)


TASKS = TasksClass()
