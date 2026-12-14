"""Reminders: the typed layer over the store, owned by the CRN lane.

A reminder is an ``IPM.Task`` in an ``IPF.Task`` folder (the default Tasks folder and every list
the user made). WRITE TABLE: ``E`` is the EAS data class
(``eas/dataclasses/tasks.py``), ``W`` the EWS write map (``ews/fieldmaps.py`` ``TASK_WRITE_URIS``).
The parity tests (``tests/web/crn/test_reminders_parity.py``) compare each row with an EWS
CreateItem / UpdateItem and read the result back over EAS and EWS.

=================================== ============================== ============================
stored key                          format                         written by
=================================== ============================== ============================
Item.subject                        the title                      E Subject; W t:Subject
Item.body + native_body_type 1      plain text (the notes)         E Body Type 1; W t:Body
eas:Tasks:Importance                ``0`` low, ``1`` normal,       E; W item:Importance
                                    ``2`` high
eas:Tasks:UtcDueDate                the due instant, UTC,          E; W task:DueDate (exact
                                    ``2026-07-13T09:00:00.000Z``   instant)
eas:Tasks:DueDate                   the due LOCAL DATE at 00:00,   E; W task:DueDate
                                    ``2026-07-13T00:00:00.000Z``   ((utc + 12h).date())
eas:Tasks:ReminderSet               ``1`` when "remind me at a     E; W item:ReminderIsSet
                                    time", else ``0``
eas:Tasks:ReminderTime              the alert instant, UTC         E; W item:ReminderDueBy
eas:Tasks:Complete                  ``0`` / ``1``                  E; W task:IsComplete
eas:Tasks:DateCompleted             UTC instant when done          E; W task:CompleteDate
eas:Tasks:_status / _percent        ``NotStarted``/``Completed``   W task:Status / PercentComplete
                                    and ``0``/``100``              (the EWS refinements)
eas:Tasks:_recurrence               ``content.recurrence`` JSON    E Recurrence; W t:Recurrence
eas:Tasks:_recurrence_ext           ``{"start":..., "dead_occur"}`` E; W the range's StartDate
eas:Tasks:_filed_from               id of the repeating task a      (internal, never served)
                                    finished copy was filed from
=================================== ============================== ============================

Dates are two values, a local calendar date and an instant: a date alone is "that day in
the user's zone" (``DueDate`` = the date, ``UtcDueDate`` = its local midnight in UTC); a date with
a time sets ``UtcDueDate`` to the instant, ``DueDate`` to the local date, and arms the alert
(``ReminderSet`` 1, ``ReminderTime`` = the instant). The EWS bridge recovers the local date as
``(utc + 12h).date()``, which is exact for a local midnight; the web knows the user's zone and
writes the true local date for a time of day as well. Reading, the date is ``DueDate`` when it is
a midnight value (the specification's form), else the local date of the instant (what the iPhone
writes when a time is set).

Completing is the EWS sequence (:func:`mark_completed`); completing a repeating reminder moves it
to its next occurrence and files the finished one as a task of its own
(``taskstate.advance_on_completion``, with "the day it was done" taken in the user's zone). Keys
the web never touches (``StartDate``, Sensitivity, Categories, the EWS-only task rows) stay as they
are on every save.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .... import folderactions, taskstate
from ....content.recurrence import DAILY, MONTHLY, WEEKLY, YEARLY, Recurrence, parse_instant
from ....content.textconv import html_to_text
from ....content.timefmt import strftime
from ....eas.dataclasses.tasks import (
    COMPLETE_KEY,
    DATE_COMPLETED_KEY,
    NS,
    PT_UNICODE,
    RECURRENCE_EXT_KEY,
    RECURRENCE_KEY,
    REMINDER_SET_KEY,
    REMINDER_TIME_KEY,
)
from ....store import (
    Folder,
    Item,
    ItemProperty,
    SpecialFolder,
    child_folder_named,
    create_folder,
    create_item,
    current_watermark,
    delete_folder,
    delete_item,
    move_item,
    touch_item,
    update_folder,
    update_item,
)
from ....store import properties as store_properties
from ....store.service import folder_by_role
from ...core.prefs import delete_pref, get_prefs, set_pref
from ...core.textinput import parse_uint, strip_xml_illegal

TASK_CLASS = "IPM.Task"
LIST_CLASS = "IPF.Task"

IMPORTANCE = f"eas:{NS}:Importance"
DUE_DATE = f"eas:{NS}:DueDate"
UTC_DUE_DATE = f"eas:{NS}:UtcDueDate"

#: Priority is Exchange Importance: three levels, "normal" shown as no priority (iOS sends 1 for a
#: reminder without one and 2 for High). Order of the menu.
PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH = 0, 1, 2
PRIORITIES = ((PRIORITY_NORMAL, "None"), (PRIORITY_LOW, "Low"), (PRIORITY_HIGH, "High"))
PRIORITY_MARKS = {PRIORITY_LOW: "!", PRIORITY_HIGH: "!!!"}

#: What "Repeat" offers; ``custom`` is a stored pattern the form cannot express (kept as it is).
REPEAT_NONE, REPEAT_CUSTOM = "", "custom"
REPEATS = (
    ("daily", "Every Day"),
    ("weekly", "Every Week"),
    ("biweekly", "Every 2 Weeks"),
    ("monthly", "Every Month"),
    ("yearly", "Every Year"),
)
REPEAT_NAMES = dict(REPEATS)

#: The list colours (iCloud's seven) and the class suffix each has.
COLOURS = ("red", "orange", "yellow", "green", "blue", "purple", "brown")
COLOUR_PREFIX = "reminders.colour."
DEFAULT_COLOUR = "orange"

#: Smart lists: (slug, title).
SMART_LISTS = (
    ("today", "Today"),
    ("scheduled", "Scheduled"),
    ("all", "All"),
    ("completed", "Completed"),
)

TITLE_LIMIT = 256
NOTES_LIMIT = 20_000
NAME_LIMIT = 100

_TASK_KEYS = (
    IMPORTANCE,
    DUE_DATE,
    UTC_DUE_DATE,
    REMINDER_SET_KEY,
    REMINDER_TIME_KEY,
    COMPLETE_KEY,
    DATE_COMPLETED_KEY,
    RECURRENCE_KEY,
    RECURRENCE_EXT_KEY,
)
#: Every key a form save replaces.
MANAGED_KEYS = (
    IMPORTANCE,
    DUE_DATE,
    UTC_DUE_DATE,
    REMINDER_SET_KEY,
    REMINDER_TIME_KEY,
)
#: The completion refinements and the keys an advancing task moves: the shared ones.
STATUS_KEY = taskstate.STATUS_KEY
PERCENT_KEY = taskstate.PERCENT_KEY
_MOVING_DATES = taskstate.MOVING_DATES

_SUNDAY_FIRST_BITS = (1, 2, 4, 8, 16, 32, 64)  # [MS-ASCAL] DayOfWeek: Sunday = 1


# ---- dates: the local + UTC pair -----------------------------------------------------------------

_PUNCTUATED = "%Y-%m-%dT%H:%M:%S.000Z"

#: The years a due date may have (as the web Calendar's, ``calendar.times.FIRST_DAY``/``LAST_DAY``):
#: a zone offset moves an instant at either end of ``datetime`` (years 1 and 9999) out of range.
FIRST_YEAR = 1000
LAST_YEAR = 9000


def punctuated(instant: datetime) -> str:
    """An instant as tasks store it, UTC: ``2026-07-13T09:00:00.000Z``."""
    return strftime(instant.astimezone(UTC), _PUNCTUATED)


def local_date_text(day: date) -> str:
    """A local calendar date as ``DueDate`` stores it: that date at 00:00 (``Z`` is nominal)."""
    return f"{day.isoformat()}T00:00:00.000Z"


def parse_stored(text: str | None) -> datetime | None:
    """A stored task dateTime as an aware UTC instant, or None (also for junk): every spelling
    ``content.recurrence.parse_instant`` reads."""
    return parse_instant(text)


@dataclass(frozen=True, slots=True)
class Due:
    """A reminder's day and, when it has one, its time of day, both in the user's zone."""

    day: date
    at: time | None = None


def _in_zone(instant: datetime, zone: ZoneInfo) -> datetime | None:
    """``instant`` in ``zone``; None when the zone's offset moves it out of the years 1..9999 (a
    stored year-1 alert seen from the west: the caller then shows the stored day, no time)."""
    try:
        return instant.astimezone(zone)
    except OverflowError:
        return None


def due_of(values: Mapping[str, str | None], zone: ZoneInfo) -> Due | None:
    """The due day (and time) a stored task has, as the user sees it in ``zone``.

    With an armed alert (``ReminderSet`` 1 and a ``ReminderTime``) the alert is the moment: its
    local date and time. Otherwise the day is ``DueDate`` when that is a midnight value (a calendar
    date, no zone), else the local date of the instant (the iPhone writes the instant in both when
    a time is set); that instant's time of day is shown unless it is the local midnight."""
    alert = parse_stored(values.get(REMINDER_TIME_KEY))
    if values.get(REMINDER_SET_KEY) == "1" and alert is not None:
        local = _in_zone(alert, zone)
        if local is None:
            return Due(alert.date())
        return Due(local.date(), local.time().replace(second=0, microsecond=0))
    local_due = parse_stored(values.get(DUE_DATE))
    utc_due = parse_stored(values.get(UTC_DUE_DATE))
    if local_due is not None and local_due.time() == time(0, 0):
        return Due(local_due.date())
    instant = utc_due or local_due
    if instant is None:
        return None
    local = _in_zone(instant, zone)
    if local is None:
        return Due(instant.date())
    if local.time() == time(0, 0):
        return Due(local.date())
    return Due(local.date(), local.time().replace(second=0, microsecond=0))


def due_changes(due: Due | None, zone: ZoneInfo) -> dict[str, str | None]:
    """The stored keys of a due day (and time) written from the web, as EWS writes
    ``task:DueDate`` (the exact UTC instant, and the local date at midnight) plus the alert."""
    if due is None:
        return {
            UTC_DUE_DATE: None,
            DUE_DATE: None,
            REMINDER_SET_KEY: "0",
            REMINDER_TIME_KEY: None,
        }
    midnight = datetime.combine(due.day, time(0, 0), tzinfo=zone)
    if due.at is None:
        return {
            UTC_DUE_DATE: punctuated(midnight),
            DUE_DATE: local_date_text(due.day),
            REMINDER_SET_KEY: "0",
            REMINDER_TIME_KEY: None,
        }
    instant = datetime.combine(due.day, due.at, tzinfo=zone)
    return {
        UTC_DUE_DATE: punctuated(instant),
        DUE_DATE: local_date_text(due.day),
        REMINDER_SET_KEY: "1",
        REMINDER_TIME_KEY: punctuated(instant),
    }


def today_in(zone: ZoneInfo, now: datetime | None = None) -> date:
    """ "Today" in the user's zone (never UTC's)."""
    return (now or datetime.now(UTC)).astimezone(zone).date()


# ---- repeat -------------------------------------------------------------------


def repeat_kind(values: Mapping[str, str | None]) -> str:
    """Which repeat of the form the stored pattern is; ``custom`` for any other, ``""`` for none."""
    raw = values.get(RECURRENCE_KEY)
    if not raw:
        return REPEAT_NONE
    try:
        rec = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return REPEAT_CUSTOM
    extras = taskstate.extras_of(values.get(RECURRENCE_EXT_KEY))
    if (
        extras.regenerate
        or rec.until
        or rec.occurrences
        or rec.type
        not in (
            DAILY,
            WEEKLY,
            MONTHLY,
            YEARLY,
        )
    ):
        return REPEAT_CUSTOM
    single_day = rec.day_of_week in _SUNDAY_FIRST_BITS
    if rec.type == DAILY and rec.interval == 1:
        return "daily"
    if rec.type == WEEKLY and single_day and rec.interval in (1, 2):
        return "weekly" if rec.interval == 1 else "biweekly"
    if rec.type == MONTHLY and rec.interval == 1 and rec.day_of_month:
        return "monthly"
    if rec.type == YEARLY and rec.day_of_month and rec.month_of_year:
        return "yearly"
    return REPEAT_CUSTOM


def repeat_changes(kind: str, day: date) -> dict[str, str | None]:
    """The stored keys of a repeat anchored on ``day`` (the due day), as EWS stores a
    ``t:Recurrence`` (the pattern, and the range's start date as the extras' ``Start``); ``""``
    removes both."""
    if kind == REPEAT_NONE:
        return {RECURRENCE_KEY: None, RECURRENCE_EXT_KEY: None}
    weekday = _SUNDAY_FIRST_BITS[(day.weekday() + 1) % 7]
    rec = {
        "daily": Recurrence(type=DAILY, interval=1),
        "weekly": Recurrence(type=WEEKLY, interval=1, day_of_week=weekday),
        "biweekly": Recurrence(type=WEEKLY, interval=2, day_of_week=weekday),
        "monthly": Recurrence(type=MONTHLY, interval=1, day_of_month=day.day),
        "yearly": Recurrence(
            type=YEARLY, interval=1, day_of_month=day.day, month_of_year=day.month
        ),
    }[kind]
    return {
        RECURRENCE_KEY: rec.to_json(),
        RECURRENCE_EXT_KEY: taskstate.TaskRecurrenceExtras(start=local_date_text(day)).to_json(),
    }


# ---- read shapes --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reminder:
    mid: int
    change_number: int
    fid: int
    title: str
    notes: str
    complete: bool
    completed_at: datetime | None
    priority: int
    due: Due | None
    repeat: str
    #: The alert is armed (a time was chosen).
    alert: bool

    def overdue(self, today: date) -> bool:
        return not self.complete and self.due is not None and self.due.day < today


@dataclass(frozen=True, slots=True)
class ReminderList:
    fid: int
    name: str
    is_default: bool
    colour: str
    open_count: int


@dataclass(frozen=True, slots=True)
class RemindersPage:
    """Everything the Reminders page reads, in one snapshot."""

    reminders: tuple[Reminder, ...]
    lists: tuple[ReminderList, ...]
    today: date
    watermark: int

    def counts(self) -> dict[str, int]:
        """The smart lists' counts: Today (due today or overdue), Scheduled, All, Completed."""
        open_ones = [r for r in self.reminders if not r.complete]
        return {
            "today": sum(1 for r in open_ones if r.due is not None and r.due.day <= self.today),
            "scheduled": sum(1 for r in open_ones if r.due is not None),
            "all": len(open_ones),
            "completed": len(self.reminders) - len(open_ones),
        }


def task_folders(session: Session, mailbox_id: int) -> list[Folder]:
    """The user's lists: every ``IPF.Task`` folder, the default one first, then by name."""
    folders = list(
        session.scalars(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.folder_class == LIST_CLASS)
        )
    )
    return sorted(
        folders,
        key=lambda f: (
            f.special_role != SpecialFolder.TASKS.value,
            f.display_name.casefold(),
            f.fid,
        ),
    )


def task_folder_fids(session: Session, mailbox_id: int) -> list[int]:
    return [f.fid for f in task_folders(session, mailbox_id)]


def notes_text(body: str | None, native_body_type: int | None) -> str:
    """The notes as text (an HTML note from the Mac is read as the text it shows)."""
    text = body or ""
    if native_body_type == 2:
        text = html_to_text(text).strip()
    return text.replace("\r\n", "\n").strip("\n")


def _reminder_of(item_id_row: tuple, values: Mapping[str, str | None], zone: ZoneInfo) -> Reminder:
    mid, change_number, fid, subject, body, native = item_id_row
    complete = values.get(COMPLETE_KEY) == "1"
    notes = notes_text(body, native)
    importance = values.get(IMPORTANCE)
    priority = int(importance) if importance in ("0", "1", "2") else PRIORITY_NORMAL
    return Reminder(
        mid=mid,
        change_number=change_number,
        fid=fid,
        title=subject,
        notes=notes,
        complete=complete,
        completed_at=parse_stored(values.get(DATE_COMPLETED_KEY)) if complete else None,
        priority=priority,
        due=due_of(values, zone),
        repeat=repeat_kind(values),
        alert=values.get(REMINDER_SET_KEY) == "1",
    )


def colours_of(session: Session, user_id: int) -> dict[int, str]:
    """``fid -> colour name`` the user chose (``web_pref``); unknown values are dropped."""
    chosen = {}
    for key, value in get_prefs(session, user_id, COLOUR_PREFIX).items():
        fid = parse_uint(key.removeprefix(COLOUR_PREFIX))
        if fid is not None and value in COLOURS:
            chosen[fid] = value
    return chosen


def reminders_page(
    session: Session,
    mailbox_id: int,
    user_id: int,
    zone: ZoneInfo,
    now: datetime | None = None,
) -> RemindersPage:
    """All reminders of the mailbox (every list) and the lists, in one read."""
    folders = task_folders(session, mailbox_id)
    by_id = {f.id: f for f in folders}
    heads = (
        session.execute(
            select(
                Item.id,
                Item.mid,
                Item.change_number,
                Folder.fid,
                Item.subject,
                Item.body,
                Item.native_body_type,
            )
            .join(Folder, Folder.id == Item.folder_id)
            .where(Item.folder_id.in_(list(by_id)), Item.message_class.like(f"{TASK_CLASS}%"))
        ).all()
        if by_id
        else []
    )
    values_of: dict[int, dict[str, str | None]] = {head.id: {} for head in heads}
    if heads:
        for item_id, key, value in session.execute(
            select(ItemProperty.item_id, ItemProperty.prop_key, ItemProperty.value_text).where(
                ItemProperty.item_id.in_(list(values_of)), ItemProperty.prop_key.in_(_TASK_KEYS)
            )
        ):
            values_of[item_id][key] = value
    reminders = tuple(
        _reminder_of(
            (
                head.mid,
                head.change_number,
                head.fid,
                head.subject,
                head.body,
                head.native_body_type,
            ),
            values_of[head.id],
            zone,
        )
        for head in heads
    )
    chosen = colours_of(session, user_id)
    opened: dict[int, int] = {}
    for reminder in reminders:
        if not reminder.complete:
            opened[reminder.fid] = opened.get(reminder.fid, 0) + 1
    lists = tuple(
        ReminderList(
            f.fid,
            f.display_name,
            f.special_role == SpecialFolder.TASKS.value,
            chosen.get(
                f.fid,
                DEFAULT_COLOUR
                if f.special_role == SpecialFolder.TASKS.value
                else COLOURS[f.fid % len(COLOURS)],
            ),
            opened.get(f.fid, 0),
        )
        for f in folders
    )
    return RemindersPage(
        reminders, lists, today_in(zone, now), current_watermark(session, mailbox_id)
    )


def sorted_open(reminders: list[Reminder]) -> list[Reminder]:
    """Open reminders by due day and time (none last), then in the order they were made."""
    return sorted(
        reminders,
        key=lambda r: (
            r.due is None,
            r.due.day if r.due else date.max,
            (r.due.at or time(0, 0)) if r.due else time(0, 0),
            r.mid,
        ),
    )


def sorted_done(reminders: list[Reminder]) -> list[Reminder]:
    """Completed reminders, the last one done first."""
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return sorted(reminders, key=lambda r: (r.completed_at or epoch, r.mid), reverse=True)


def in_smart_list(page: RemindersPage, slug: str) -> list[Reminder]:
    """The reminders of a smart list, in the order its page shows them."""
    reminders = list(page.reminders)
    if slug == "completed":
        return sorted_done([r for r in reminders if r.complete])
    opened = [r for r in reminders if not r.complete]
    if slug == "today":
        opened = [r for r in opened if r.due is not None and r.due.day <= page.today]
    elif slug == "scheduled":
        opened = [r for r in opened if r.due is not None]
    return sorted_open(opened)


# ---- write inputs -------------------------------------------------------------


@dataclass(slots=True)
class ReminderInput:
    """What the Details form (or the quick add) sends."""

    title: str = ""
    notes: str = ""
    #: ISO dates / ``HH:MM`` times as the browser sends them; ``""`` for none.
    due_date: str = ""
    due_time: str = ""
    priority: int = PRIORITY_NORMAL
    repeat: str = REPEAT_NONE
    #: The list's ``fid`` (0: the default list).
    list_fid: int = 0


def input_of(reminder: Reminder) -> ReminderInput:
    return ReminderInput(
        title=reminder.title,
        notes=reminder.notes,
        due_date=reminder.due.day.isoformat() if reminder.due else "",
        due_time=reminder.due.at.strftime("%H:%M") if reminder.due and reminder.due.at else "",
        priority=reminder.priority,
        repeat=reminder.repeat,
        list_fid=reminder.fid,
    )


def clean_input(data: ReminderInput) -> ReminderInput:
    """The input without the characters XML 1.0 cannot carry (see ``core.textinput``): a title
    with U+0001 would make a Mac's EWS answer ill-formed XML. TAB, LF and CR (the notes) stay."""
    return replace(
        data,
        title=strip_xml_illegal(data.title),
        notes=strip_xml_illegal(data.notes),
        due_date=strip_xml_illegal(data.due_date),
        due_time=strip_xml_illegal(data.due_time),
        repeat=strip_xml_illegal(data.repeat),
    )


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def _parse_time(text: str) -> time | None:
    try:
        return time.fromisoformat(text.strip())
    except ValueError:
        return None


def validate(data: ReminderInput) -> dict[str, str]:
    """Field errors, keyed by field; ``{}`` when the input can be saved. Never raises."""
    errors: dict[str, str] = {}
    if not data.title.strip():
        errors["title"] = "Enter a title."
    elif len(data.title) > TITLE_LIMIT:
        errors["title"] = f"At most {TITLE_LIMIT} characters."
    if len(data.notes) > NOTES_LIMIT:
        errors["notes"] = f"At most {NOTES_LIMIT} characters."
    if data.due_date.strip():
        day = _parse_date(data.due_date)
        if day is None or not FIRST_YEAR <= day.year <= LAST_YEAR:
            errors["due_date"] = "Enter a date."
    if data.due_time.strip():
        if not data.due_date.strip():
            errors["due_time"] = "Choose a day to remind at a time."
        elif _parse_time(data.due_time) is None:
            errors["due_time"] = "Enter a time."
    if data.priority not in {p for p, _label in PRIORITIES}:
        errors["priority"] = "Pick one of the priorities offered."
    allowed = {REPEAT_NONE, REPEAT_CUSTOM, *REPEAT_NAMES}
    if data.repeat not in allowed:
        errors["repeat"] = "Pick one of the repeats offered."
    elif data.repeat and not data.due_date.strip():
        errors["repeat"] = "Choose a day to repeat a reminder."
    return errors


# ---- writing ------------------------------------------------------------------


def _apply(item: Item, changes: Mapping[str, str | None]) -> None:
    """Write stored-key changes onto the item's property bag (None removes)."""
    store_properties.apply_property_changes(item, changes)


def _bag(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _list_folder(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    """The list with this ``fid`` (0: the default one); None for any other folder or mailbox."""
    if fid == 0:
        return folder_by_role(session, mailbox_id, SpecialFolder.TASKS)
    folder = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id, Folder.fid == fid, Folder.folder_class == LIST_CLASS
        )
    )
    return folder


def _task_item(session: Session, mailbox_id: int, mid: int) -> Item | None:
    """The reminder with this ``mid``, only when it is in one of this mailbox's lists."""
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Item.message_class.like(f"{TASK_CLASS}%"),
            Folder.folder_class == LIST_CLASS,
        )
    )


def _item_values(session: Session, item: Item, zone: ZoneInfo) -> Reminder:
    folder = session.get(Folder, item.folder_id)
    assert folder is not None
    return _reminder_of(
        (item.mid, item.change_number, folder.fid, item.subject, item.body, item.native_body_type),
        _bag(item),
        zone,
    )


@dataclass(frozen=True, slots=True)
class Saved:
    """The outcome of a write: ``reminder`` when written, else ``problem``
    (``errors`` | ``conflict`` | ``missing`` | ``no-list``)."""

    reminder: Reminder | None = None
    problem: str = ""
    errors: dict[str, str] = field(default_factory=dict)


def _form_changes(
    data: ReminderInput, zone: ZoneInfo, before: Mapping[str, str | None]
) -> dict[str, str | None]:
    day = _parse_date(data.due_date) if data.due_date.strip() else None
    at = _parse_time(data.due_time) if day is not None and data.due_time.strip() else None
    due = Due(day, at) if day is not None else None
    changes: dict[str, str | None] = {IMPORTANCE: str(data.priority), **due_changes(due, zone)}
    if data.repeat != REPEAT_CUSTOM or day is None:
        changes.update(
            repeat_changes(data.repeat if day is not None else REPEAT_NONE, day or date.min)
        )
    return changes


def create_reminder(
    session: Session, mailbox_id: int, zone: ZoneInfo, data: ReminderInput
) -> Saved:
    data = clean_input(data)
    errors = validate(data)
    if errors:
        return Saved(problem="errors", errors=errors)
    folder = _list_folder(session, mailbox_id, data.list_fid)
    if folder is None:
        return Saved(problem="no-list")
    notes = data.notes.strip("\n")
    changes = _form_changes(data, zone, {})
    item = create_item(
        session,
        folder=folder,
        message_class=TASK_CLASS,
        subject=data.title.strip(),
        native_body_type=1 if notes.strip() else None,
        body=notes if notes.strip() else None,
        properties=[
            ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
            for key, value in changes.items()
            if value is not None
        ],
    )
    return Saved(reminder=_item_values(session, item, zone))


def update_reminder(
    session: Session,
    mailbox_id: int,
    zone: ZoneInfo,
    mid: int,
    change_number: int,
    data: ReminderInput,
) -> Saved:
    """Save the Details form, unless the reminder changed elsewhere since the form was made. A new
    list moves the reminder there (it gets a new ``mid``, like every move)."""
    item = _task_item(session, mailbox_id, mid)
    if item is None:
        return Saved(problem="missing")
    if item.change_number != change_number:
        return Saved(problem="conflict")
    data = clean_input(data)
    errors = validate(data)
    if errors:
        return Saved(problem="errors", errors=errors)
    target = _list_folder(session, mailbox_id, data.list_fid) if data.list_fid else item.folder
    if target is None:
        return Saved(problem="no-list")
    notes = data.notes.strip("\n")
    _apply(item, _form_changes(data, zone, _bag(item)))
    columns: dict[str, object] = {"subject": data.title.strip()}
    # the notes are rewritten only when the text shown changed (an HTML note from the Mac stays)
    if notes != notes_text(item.body, item.native_body_type):
        columns.update(body=notes or None, native_body_type=1 if notes.strip() else None)
    update_item(session, item, **columns)
    if target.id != item.folder_id:
        move_item(session, item, target, assign_new_mid=True)
    return Saved(reminder=_item_values(session, item, zone))


def delete_reminder(session: Session, mailbox_id: int, mid: int) -> bool:
    """Delete the reminder for good (a repeating one: the whole series); False when not there."""
    item = _task_item(session, mailbox_id, mid)
    if item is None:
        return False
    delete_item(session, item)
    return True


# ---- completing ---------------------------------------------------------------


def _now_punctuated(now: datetime | None = None) -> str:
    return taskstate.now_punctuated(now)


def _not_started() -> dict[str, str | None]:
    """The completion keys of a reminder that is not done (``taskstate.mark_not_started``)."""
    state: dict[str, str | None] = {}
    taskstate.mark_not_started(state)
    return state


def mark_completed(now: datetime | None = None) -> dict[str, str | None]:
    """The completion keys of a reminder just ticked off, as EWS writes ``IsComplete`` true
    (``taskstate.mark_completed``): complete, status Completed, 100 %, dated now."""
    state: dict[str, str | None] = {}
    taskstate.mark_completed(state, now=now)
    return state


def set_completed(
    session: Session,
    mailbox_id: int,
    zone: ZoneInfo,
    mid: int,
    complete: bool,
    now: datetime | None = None,
    change_number: int | None = None,
) -> Saved:
    """Tick a reminder off, or un-tick it. Ticking off a repeating one moves it to its next day.

    ``change_number`` is the version the tick was made on: when the reminder has moved on since
    (a double click, whose second tick would otherwise complete the NEXT occurrence of a repeating
    reminder too, or a stale tab) nothing is written and the answer is ``conflict``, as for a
    saved form. ``None`` skips the check: for callers that are not answering a form (the dev seed,
    tests of the completion rules)."""
    item = _task_item(session, mailbox_id, mid)
    if item is None:
        return Saved(problem="missing")
    if change_number is not None and item.change_number != change_number:
        return Saved(problem="conflict")
    before = _bag(item)
    if complete and before.get(COMPLETE_KEY) == "1":
        return Saved(reminder=_item_values(session, item, zone))
    _apply(item, mark_completed(now) if complete else _not_started())
    touch_item(session, item)
    if complete:
        taskstate.advance_on_completion(session, item, before, done=today_in(zone, now))
    return Saved(reminder=_item_values(session, item, zone))


# ---- lists --------------------------------------------------------------------


def subtree_counts(session: Session, mailbox_id: int, fid: int) -> tuple[int, int]:
    """``(folders, items)`` below the folder ``fid``: its subfolders at every depth, and what they
    hold. Deleting a folder deletes this much with it (``store.delete_folder`` takes the whole
    subtree), which a count of the folder's own items would not tell."""
    seen = {fid}
    row_ids: list[int] = []
    frontier = [fid]
    while frontier:
        children = session.execute(
            select(Folder.id, Folder.fid).where(
                Folder.mailbox_id == mailbox_id, Folder.parent_fid.in_(frontier)
            )
        ).all()
        frontier = [child.fid for child in children if child.fid not in seen]
        seen.update(frontier)
        row_ids += [child.id for child in children if child.fid in frontier]
    if not row_ids:
        return 0, 0
    items = session.scalar(select(func.count(Item.id)).where(Item.folder_id.in_(row_ids))) or 0
    return len(row_ids), items


def _name_taken(
    session: Session, mailbox_id: int, parent_fid: int, name: str, *, keep: int | None = None
) -> bool:
    return child_folder_named(session, mailbox_id, parent_fid, name, exclude_fid=keep) is not None


def _root_fid(session: Session, mailbox_id: int) -> int | None:
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    return None if root is None else root.fid


def clean_list_name(name: str) -> str:
    return " ".join(strip_xml_illegal(name).split())[:NAME_LIMIT]


def create_list(
    session: Session, mailbox_id: int, user_id: int, name: str, colour: str
) -> ReminderList | None:
    """A new list (an ``IPF.Task`` folder under the mailbox's top folder, served to the phone and
    the Mac like any list); None for a blank name or one a sibling folder already has."""
    name = clean_list_name(name)
    root = _root_fid(session, mailbox_id)
    if not name or root is None or _name_taken(session, mailbox_id, root, name):
        return None
    folder = create_folder(
        session, mailbox_id=mailbox_id, parent_fid=root, display_name=name, folder_class=LIST_CLASS
    )
    if colour in COLOURS:
        set_pref(session, user_id, f"{COLOUR_PREFIX}{folder.fid}", colour)
    return ReminderList(
        folder.fid, folder.display_name, False, colour if colour in COLOURS else DEFAULT_COLOUR, 0
    )


def edit_list(
    session: Session, mailbox_id: int, user_id: int, fid: int, name: str, colour: str
) -> str:
    """Rename a list / change its colour. ``""`` when done, else ``missing`` | ``default`` (the
    default list keeps its name; its colour can change) | ``name`` (blank or taken)."""
    folder = _list_folder(session, mailbox_id, fid)
    if folder is None or fid == 0:
        return "missing"
    name = clean_list_name(name)
    if folder.special_role is not None:
        if name and name != folder.display_name:
            return "default"
    else:
        # a sibling is a list with the same PARENT (a list a Mac nested keeps its parent)
        parent = (
            folder.parent_fid if folder.parent_fid is not None else _root_fid(session, mailbox_id)
        )
        if not name or parent is None or _name_taken(session, mailbox_id, parent, name, keep=fid):
            return "name"
        if name != folder.display_name:
            update_folder(session, folder, display_name=name)
    if colour in COLOURS:
        set_pref(session, user_id, f"{COLOUR_PREFIX}{fid}", colour)
    return ""


def delete_list(session: Session, mailbox_id: int, user_id: int, fid: int) -> str:
    """Delete a list and the reminders in it. ``""`` when done, else ``missing`` | ``default`` |
    ``protected`` (a built-in folder sits inside it)."""
    folder = _list_folder(session, mailbox_id, fid)
    if folder is None or fid == 0:
        return "missing"
    refusal = folderactions.deletion_refusal(session, folder)
    if refusal is folderactions.Refusal.DISTINGUISHED:
        return "default"
    if refusal is folderactions.Refusal.DISTINGUISHED_BELOW:
        return "protected"
    delete_folder(session, folder)
    delete_pref(session, user_id, f"{COLOUR_PREFIX}{fid}")
    return ""
