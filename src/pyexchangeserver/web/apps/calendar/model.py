"""Calendar: the typed layer over the store.

Reading: every ``IPF.Appointment`` folder of the mailbox is a calendar; its ``IPM.Appointment``
items are events (a recurring one is ONE item, the master, expanded for a view by
:mod:`.expand`). Writing goes through ``store.service`` and the shared modules only
(:mod:`.writes`). This docstring is the WRITE TABLE: per stored field, its key, its
stored format, and the EAS Calendar tag / EWS field that writes the same row.

* **title** -- ``Item.subject``, text. EAS ``Subject``; EWS ``t:Subject``.
* **notes** -- ``Item.body`` with ``native_body_type`` 1, plain text (an unchanged body is left
  alone). EAS ``Body``; EWS ``t:Body`` with ``BodyType="Text"``.
* **start, end of a timed event** -- ``eas:Calendar:StartTime`` / ``EndTime``, compact UTC
  ``YYYYMMDDTHHMMSSZ``. EAS ``StartTime`` / ``EndTime``; EWS ``t:Start`` / ``t:End``.
* **start, end of an all-day event** -- the same two keys, ``YYYYMMDDT000000Z`` for the first day
  and for the midnight AFTER the last day (``content.allday``, X-01). EAS ``StartTime`` /
  ``EndTime`` (dates); EWS ``t:Start`` / ``t:End`` with the zone Id.
* **all-day** -- ``eas:Calendar:AllDayEvent``, ``"1"`` or ``"0"``. EAS ``AllDayEvent``; EWS
  ``t:IsAllDayEvent``.
* **time zone** -- ``eas:Calendar:Timezone``, the 172-byte blob of ``calzone.zone_for_iana`` (timed
  events only: an all-day event made here has none). EAS ``Timezone``; EWS ``t:StartTimeZone`` /
  ``t:MeetingTimeZone``.
* **location** -- ``eas:Calendar:Location`` (text) and ``eas:Calendar:_location`` (JSON
  ``{"DisplayName": text}``, other sub-fields kept), both together as EWS ``location_changes``
  writes them. EAS ``airsyncbase:Location`` / ``calendar:Location``; EWS ``t:Location``.
* **repeat** -- ``eas:Calendar:_recurrence`` (``meetings.RECURRENCE_KEY``),
  ``Recurrence.to_json()``. EAS ``Recurrence``; EWS ``t:Recurrence``.
* **one occurrence** -- ``eas:Calendar:_exceptions`` (``meetings.EXCEPTIONS_KEY``), JSON
  ``{InstanceId: entry}``; the entry's tags are ``Subject StartTime EndTime AllDayEvent BusyStatus
  Reminder Location Body``; a removed occurrence is ``{"Deleted": true}``. EAS ``Exception`` with
  ``airsyncbase:InstanceId``; EWS ``edit_occurrence`` / ``delete_occurrence``.
* **alert** -- ``eas:Calendar:Reminder``, minutes before the start (absent: no alert). EAS
  ``Reminder``; EWS ``item:ReminderMinutesBeforeStart``.
* **free / busy** -- ``eas:Calendar:BusyStatus``, ``"0"`` free ... ``"3"`` out of office. EAS
  ``BusyStatus``; EWS ``t:LegacyFreeBusyStatus``.
* **identity** -- UID, DtStamp, OrganizerEmail, OrganizerName, MeetingStatus 0 by
  ``meetings.stamp_appointment``. EAS ``CalendarClass.create``; EWS ``handle_create_item``.
* **which calendar** -- ``Item.folder_id`` by ``move_item(assign_new_mid=True)``. EAS Sync Move;
  EWS ``MoveItem``.
* **delete** -- a move to Deleted Items with a new id. EAS ``DeletesAsMoves``; EWS
  ``DeleteItem`` ``MoveToDeletedItems``.

Calendar folders: ``create_folder(folder_class="IPF.Appointment")`` under the mailbox root (EAS
FolderCreate type 13, EWS CreateFolder), ``update_folder`` to rename, ``delete_folder`` (a
distinguished calendar refuses). Colours and visibility are web preferences, not stored in
Exchange: ``calendar.colour.<fid>`` (a palette name) and ``calendar.visible.<fid>`` (``"0"``
hidden; anything else shown), through ``web.core.prefs``.

The values a form reads and writes are wall-clock times in the zone the form names (the
event's own zone, else the viewer's); the viewer's zone only decides how events are DRAWN.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Exists, exists, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ....content.calzone import CalendarZone, zone_for_iana
from ....content.recurrence import Recurrence, parse_instant
from ....meetings import CANCELLED_BIT as MEETING_CANCELLED_BIT
from ....meetings import (
    LOCATION_KEY,
    MEETING_REQUEST_CLASS,
    RECEIVED_BIT,
    RECURRENCE_KEY,
    SCALAR_LOCATION_KEY,
    calendar_prop,
    description_text,
    is_organizer_meeting,
    item_reminder_minutes,
    location_text,
    meeting_status,
    served_attendee_status,
    served_response_type,
)
from ....occurrences import real_times, series_of
from ....store import (
    Folder,
    Item,
    ItemProperty,
    RecipientType,
    SpecialFolder,
    User,
    current_watermark,
)
from ....store.search import gal_users
from ....store.service import folder_by_role
from ...core.prefs import get_prefs
from . import expand as expand_module
from .digits import alert_of, number_of
from .expand import Placed, expand_window, floating_span, is_all_day
from .repeat import (
    ENDS,
    MAX_COUNT,
    MAX_INTERVAL,
    MONTH_MODES,
    REPEAT_KINDS,
    UNITS,
    RepeatInput,
    describe_repeat,
    repeat_of,
)
from .times import (
    FIRST_DAY,
    LAST_DAY,
    clip_instant,
    compact_utc,
    day_in_range,
    instant_in_range,
    local_day_bounds,
    local_wall,
    stored_zone,
    zone_iana,
    zone_year,
)

#: Apple's seven calendar colours (the ``.cal-<name>`` classes of ``grid.css``), in picker order.
PALETTE = ("red", "orange", "yellow", "green", "blue", "purple", "brown")

COLOUR_PREFIX = "calendar.colour."
VISIBLE_PREFIX = "calendar.visible."
#: ``calendar.default_alert`` (minutes, or ``"none"``) and ``calendar.default_calendar`` (a fid).
DEFAULT_ALERT_PREF = "calendar.default_alert"
DEFAULT_CALENDAR_PREF = "calendar.default_calendar"

CALENDAR_CLASS = "IPF.Appointment"
APPOINTMENT_CLASS = "IPM.Appointment"

VIEWS = ("day", "week", "month")
#: EAS ``BusyStatus`` ([MS-ASCAL] 2.2.2.8) and the words the editor shows.
BUSY_CHOICES = ((0, "Free"), (1, "Tentative"), (2, "Busy"), (3, "Out of Office"))
BUSY = 2
#: The alert choices of the editor (minutes before the start), like iCloud's.
ALERT_CHOICES = (0, 5, 15, 30, 60, 120, 1440, 2880)

#: Most events a search or a view reads in one go.
MAX_SEARCH_RESULTS = 200

TITLE_LIMIT = 1024
LOCATION_LIMIT = 1024
NOTES_LIMIT = 100_000
CALENDAR_NAME_LIMIT = 64

INSTANCE_FORMAT = "%Y%m%dT%H%M%SZ"

DATE_RANGE_TEXT = f"Dates run from the year {FIRST_DAY.year} to {LAST_DAY.year}."


def one_line(text: str) -> str:
    """A single-line field as the editor posts it: surrounding blanks go and every run of
    whitespace (a line break a Mac or a phone stored, a double space) is one space."""
    return " ".join(text.split())


def notes_text(text: str) -> str:
    """The notes as the editor posts them: LF line ends and no blank line at either end."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def calendar_key(tag: str) -> str:
    """The stored key of an EAS Calendar tag: ``eas:Calendar:StartTime``."""
    return f"eas:Calendar:{tag}"


# --------------------------------------------------------------------------------------------
# Shapes
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CalendarInfo:
    fid: int
    name: str
    colour: str
    visible: bool
    is_default: bool
    #: The folder's ``change_number`` (the rename form's check compares it).
    change_number: int = 0


@dataclass(frozen=True, slots=True)
class Invitee:
    name: str
    email: str
    #: ``Recipient.attendee_status`` as served: 2 maybe, 3 accepted, 4 declined, else no reply.
    status: int | None
    #: 1 required, 2 optional, 3 resource.
    kind: int

    @property
    def answer(self) -> str:
        return {2: "Maybe", 3: "Accepted", 4: "Declined"}.get(self.status or 0, "No reply")


_PLAIN_NAME = re.compile(r"^[\w .'-]+$")


def address_text(name: str, email: str) -> str:
    """``Name <a@b>`` as a form field carries it (a name with a comma, quote or other punctuation
    is quoted, so :func:`.forms.invitee_of` reads it back as it was); the bare address for none."""
    if not name:
        return email
    if _PLAIN_NAME.match(name):
        return f"{name} <{email}>"
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + f'" <{email}>'


@dataclass(frozen=True, slots=True)
class InviteeInput:
    """One person the editor invites: the address, and the name shown for it (may be empty)."""

    email: str
    name: str = ""

    @property
    def label(self) -> str:
        return self.name or self.email

    @property
    def text(self) -> str:
        return address_text(self.name, self.email)


#: The most people one event invites (a form with more is refused, never cut).
MAX_INVITEES = 100
EMAIL_LIMIT = 254
_ADDRESS = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+$")


@dataclass(frozen=True, slots=True)
class EventRow:
    """One event, or one occurrence of a series, as a view lists it."""

    mid: int
    fid: int
    calendar_name: str
    colour: str
    title: str
    location: str
    #: Aware UTC. An all-day event: the UTC midnights of its first day and of the day after.
    start: datetime
    end: datetime
    all_day: bool
    #: The occurrence's InstanceId (compact UTC); ``""`` for a one-off.
    instance: str
    repeats: bool
    edited: bool
    #: ``"none"`` (personal), ``"organizer"`` or ``"attendee"``.
    role: str
    #: An attendee copy's own answer (2 maybe, 3 accepted, 4 declined, 5 not answered).
    response: int | None
    cancelled: bool
    #: The ``change_number`` the row was read at (a drag posts it back as its conflict check).
    change_number: int = 0
    #: People a change to this event would be mailed to (an organizer's live meeting), else 0.
    guests: int = 0
    #: It reaches past the years the calendar can draw (see :mod:`.times`): ``start`` / ``end`` are
    #: kept inside them, so they are not the event's own and a drag must not rewrite them.
    clipped: bool = False

    @property
    def key(self) -> str:
        return f"{self.mid}:{self.instance}" if self.instance else str(self.mid)

    @property
    def movable(self) -> bool:
        """Whether a drag may change it: not an attendee's copy, not a cancelled meeting, not
        one drawn clipped."""
        return self.role != "attendee" and not self.cancelled and not self.clipped

    @property
    def first_day(self) -> date:
        return self.start.date()

    @property
    def last_day(self) -> date:
        return max(self.start.date(), (self.end - timedelta(seconds=1)).date())


@dataclass(slots=True)
class EventInput:
    """What the editor holds: the write input. Times are WALL CLOCK in ``zone``."""

    title: str = ""
    location: str = ""
    calendar_fid: int = 0
    all_day: bool = False
    start_date: date | None = None
    start_time: time | None = None
    end_date: date | None = None
    end_time: time | None = None
    #: The IANA name the wall-clock times are read in (``""``: the viewer's zone).
    zone: str = ""
    repeat: RepeatInput = field(default_factory=RepeatInput)
    #: Minutes before the start; ``None`` = no alert.
    alert: int | None = None
    busy: int = BUSY
    notes: str = ""
    #: The ``change_number`` the form was built from (the edit is refused when it moved).
    change_number: int = 0
    #: ``"all"`` (the whole event or series) or ``"this"`` (one occurrence of a series).
    scope: str = "all"
    occurrence: str = ""
    #: The people invited (an occurrence edit leaves them alone: the guest list is the series').
    invitees: tuple[InviteeInput, ...] = ()
    #: The person was asked "Send update to N invitees?" and said Send (O16).
    send_update: bool = False
    #: A drag's exact start and end (UTC instants). The wall-clock times above name the same
    #: moments, but a wall time in the hour the clocks repeat cannot say WHICH of the two; when
    #: these are set they win, so a move keeps the event's elapsed length.
    start_instant: datetime | None = None
    end_instant: datetime | None = None

    def validate(self, *, calendar_fids: Collection[int]) -> dict[str, str]:
        """Field errors for the form, keyed by field name (empty when the input is fine)."""
        errors: dict[str, str] = {}
        if len(self.title) > TITLE_LIMIT:
            errors["title"] = f"The title is at most {TITLE_LIMIT} characters."
        if len(self.location) > LOCATION_LIMIT:
            errors["location"] = f"The location is at most {LOCATION_LIMIT} characters."
        if len(self.notes) > NOTES_LIMIT:
            errors["notes"] = "The notes are too long."
        if self.calendar_fid not in calendar_fids:
            errors["calendar"] = "Choose one of your calendars."
        if self.busy not in {value for value, _ in BUSY_CHOICES}:
            errors["busy"] = "Choose Free, Tentative, Busy or Out of Office."
        if self.alert is not None and not 0 <= self.alert <= 40_320:
            errors["alert"] = "The alert is up to four weeks before."
        if self.scope not in ("all", "this"):
            errors["scope"] = "Choose This event or All events."
        if self.start_date is None:
            errors["start_date"] = "Enter the start date."
        elif not day_in_range(self.start_date):
            errors["start_date"] = DATE_RANGE_TEXT
        if self.end_date is None:
            errors["end_date"] = "Enter the end date."
        elif not day_in_range(self.end_date):
            errors["end_date"] = DATE_RANGE_TEXT
        if not self.all_day:
            if self.start_time is None:
                errors["start_time"] = "Enter the start time."
            if self.end_time is None:
                errors["end_time"] = "Enter the end time."
            if (
                self.zone
                and (self.start_date is None or day_in_range(self.start_date))
                and zone_for_iana(self.zone, _year_of(self.start_date)) is None
            ):
                errors["zone"] = "That time zone is not known."
        if self.start_date and self.end_date and "start_time" not in errors:
            first = datetime.combine(self.start_date, self.start_time or time(0))
            last = datetime.combine(self.end_date, self.end_time or time(0))
            ends_early = last < first if not self.all_day else self.end_date < self.start_date
            if ends_early and "end_time" not in errors:
                errors["end_date"] = "The event ends before it starts."
        errors.update(_repeat_errors(self))
        errors.update(_invitee_errors(self.invitees))
        return errors


def _invitee_errors(invitees: Sequence[InviteeInput]) -> dict[str, str]:
    if len(invitees) > MAX_INVITEES:
        return {"invitees": f"At most {MAX_INVITEES} people can be invited."}
    for person in invitees:
        if len(person.email) > EMAIL_LIMIT or not _ADDRESS.match(person.email):
            return {"invitees": f"\u201c{person.email[:80]}\u201d is not an e-mail address."}
    return {}


def _year_of(day: date | None) -> int:
    return day.year if day is not None else datetime.now(UTC).year


def _repeat_errors(data: EventInput) -> dict[str, str]:
    repeat = data.repeat
    if repeat.kind not in REPEAT_KINDS:
        return {"repeat": "Choose how the event repeats."}
    if data.scope == "this" or repeat.kind != "custom":
        return {}
    errors: dict[str, str] = {}
    if repeat.unit not in UNITS:
        return {"repeat": "Choose Day, Week, Month or Year."}
    if not 1 <= repeat.every <= MAX_INTERVAL[repeat.unit]:
        errors["rep_every"] = f"Repeat every 1 to {MAX_INTERVAL[repeat.unit]}."
    if repeat.month_mode not in MONTH_MODES:
        errors["repeat"] = "Choose the day of the month or the weekday."
    if any(day not in range(7) for day in repeat.days):
        errors["repeat"] = "Choose days of the week."
    if repeat.ends not in ENDS:
        errors["rep_ends"] = "Choose when the repeat ends."
    elif repeat.ends == "count" and not 1 <= repeat.count <= MAX_COUNT:
        errors["rep_count"] = f"Repeat 1 to {MAX_COUNT} times."
    elif repeat.ends == "until":
        if repeat.until is None:
            errors["rep_until"] = "Enter the last day."
        elif not day_in_range(repeat.until):
            errors["rep_until"] = DATE_RANGE_TEXT
        elif data.start_date is not None and repeat.until < data.start_date:
            errors["rep_until"] = "The repeat ends before the event starts."
    return errors


@dataclass(frozen=True, slots=True)
class EventDetail:
    """One event (or one occurrence) read for the details panel and the editor."""

    mid: int
    fid: int
    calendar_name: str
    colour: str
    title: str
    location: str
    notes: str
    #: Aware UTC; an all-day event: the UTC midnights of its first day and of the day after.
    start: datetime
    end: datetime
    all_day: bool
    instance: str
    repeats: bool
    repeat_text: str
    edited: bool
    alert: int | None
    busy: int
    #: The event's own zone: its IANA name (``None`` when it has none or a custom one).
    zone_name: str | None
    organizer: str
    role: str
    response: int | None
    cancelled: bool
    invitees: tuple[Invitee, ...]
    change_number: int
    #: ``""`` when the event can be edited here; otherwise why not.
    locked: str
    #: People a change to it would be mailed to (see :attr:`EventRow.guests`).
    guests: int
    #: The editor's initial values (wall clock in ``form.zone``).
    form: EventInput
    #: It reaches past the years the calendar can draw: ``start`` / ``end`` are kept inside them
    #: and the event can be deleted here but not changed (:data:`BEYOND_TEXT`).
    beyond: bool = False

    @property
    def key(self) -> str:
        return f"{self.mid}:{self.instance}" if self.instance else str(self.mid)

    @property
    def first_day(self) -> date:
        return self.start.date()

    @property
    def last_day(self) -> date:
        return max(self.start.date(), (self.end - timedelta(seconds=1)).date())


@dataclass(frozen=True, slots=True)
class Invitation:
    """An unanswered meeting request in the Inbox."""

    mid: int
    title: str
    organizer: str
    start: datetime | None
    end: datetime | None
    all_day: bool
    location: str
    repeats: bool


@dataclass(frozen=True, slots=True)
class ViewSpec:
    """What the page was asked to show."""

    view: str
    day: date
    query: str = ""

    def days(self, week_start: int) -> tuple[date, date]:
        """The first day shown and the day after the last (the grid's days)."""
        return view_days(self.view, self.day, week_start)


@dataclass(frozen=True, slots=True)
class SkippedEvent:
    """An event the page does not draw (see :attr:`PageData.skipped`)."""

    mid: int
    title: str


@dataclass(frozen=True, slots=True)
class WindowRows:
    """The rows of a window, and the events left out of it."""

    rows: list[EventRow]
    skipped: list[SkippedEvent]


@dataclass(frozen=True, slots=True)
class PageData:
    calendars: tuple[CalendarInfo, ...]
    rows: tuple[EventRow, ...]
    invitations: tuple[Invitation, ...]
    #: The days of the mini-month that have events (the Day view's right column).
    dots: frozenset[date]
    watermark: int
    #: Search results (``None`` when the page is not a search).
    results: tuple[EventRow, ...] | None
    #: ``fid`` of the Inbox (live refresh also watches invitations).
    inbox_fid: int | None
    #: Repeating events left out of the page (the time to expand them ran out, or the calendar
    #: cannot place them): listed instead of drawn.
    skipped: tuple[SkippedEvent, ...] = ()


# --------------------------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------------------------


def week_first_day(day: date, week_start: int) -> date:
    """The first day of the week containing ``day`` (``week_start``: Sunday 0 ... Saturday 6)."""
    return day - timedelta(days=((day.weekday() + 1) % 7 - week_start) % 7)


def month_first(day: date) -> date:
    return day.replace(day=1)


def month_days(day: date) -> tuple[date, date]:
    """The first day of ``day``'s month and the first day of the next."""
    first = month_first(day)
    after = (first + timedelta(days=32)).replace(day=1)
    return first, after


def view_days(view: str, day: date, week_start: int) -> tuple[date, date]:
    """The days a view shows: Day one, Week seven, Month five or six whole weeks."""
    if view == "day":
        return day, day + timedelta(days=1)
    if view == "week":
        first = week_first_day(day, week_start)
        return first, first + timedelta(days=7)
    first_of_month, after_month = month_days(day)
    first = week_first_day(first_of_month, week_start)
    weeks = -(-((after_month - first).days) // 7)
    return first, first + timedelta(days=7 * weeks)


# --------------------------------------------------------------------------------------------
# Calendars
# --------------------------------------------------------------------------------------------


def calendars_of(session: Session, mailbox_id: int, user_id: int) -> list[CalendarInfo]:
    """The mailbox's calendars (default first), with their colour and visibility."""
    folders = list(
        session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id, Folder.folder_class.startswith(CALENDAR_CLASS)
            )
        )
    )
    prefs = get_prefs(session, user_id, "calendar.")
    by_creation = {folder.fid: index for index, folder in enumerate(sorted(folders, key=_fid))}
    folders.sort(
        key=lambda folder: (
            folder.special_role != SpecialFolder.CALENDAR.value,
            folder.display_name.casefold(),
            folder.fid,
        )
    )
    result = []
    for folder in folders:
        stored = prefs.get(f"{COLOUR_PREFIX}{folder.fid}", "")
        colour = stored if stored in PALETTE else PALETTE[by_creation[folder.fid] % len(PALETTE)]
        result.append(
            CalendarInfo(
                fid=folder.fid,
                name=folder.display_name,
                colour=colour,
                visible=prefs.get(f"{VISIBLE_PREFIX}{folder.fid}", "1") != "0",
                is_default=folder.special_role == SpecialFolder.CALENDAR.value,
                change_number=folder.change_number,
            )
        )
    return result


def _fid(folder: Folder) -> int:
    return folder.fid


def default_calendar(calendars: Sequence[CalendarInfo], prefs: dict[str, str]) -> CalendarInfo:
    """The calendar a new event goes to: the user's choice, else the default one."""
    wanted = prefs.get(DEFAULT_CALENDAR_PREF, "")
    for info in calendars:
        if str(info.fid) == wanted:
            return info
    return next((info for info in calendars if info.is_default), calendars[0])


# --------------------------------------------------------------------------------------------
# Rows
# --------------------------------------------------------------------------------------------


def _text(entry: Mapping[str, object] | None, tag: str) -> str | None:
    value = entry.get(tag) if entry is not None else None
    return value if isinstance(value, str) else None


def _role(item: Item) -> str:
    if is_organizer_meeting(item):
        return "organizer"
    if meeting_status(item) & RECEIVED_BIT:
        return "attendee"
    return "none"


def _row(placed: Placed, calendar: CalendarInfo) -> EventRow:
    item, entry = placed.item, placed.entry
    title = _text(entry, "Subject") if entry is not None else None
    location = _text(entry, "Location") if entry is not None else None
    # An invitation can name any instant of the calendar, year 1 or 9999 included, where a zone
    # offset has no instant to move it to: everything past the drawable years is kept inside them.
    start, end = clip_instant(placed.start), clip_instant(placed.end)
    return EventRow(
        mid=item.mid,
        fid=calendar.fid,
        calendar_name=calendar.name,
        colour=calendar.colour,
        title=title if title else item.subject,
        location=location_text(item) if location is None else location,
        start=start,
        end=end,
        all_day=placed.all_day,
        instance=placed.instance,
        repeats=placed.original_start is not None,
        edited=bool(entry),
        role=_role(item),
        response=served_response_type(item, entry),
        cancelled=bool(meeting_status(item) & MEETING_CANCELLED_BIT),
        change_number=item.change_number,
        guests=_guests_told(item),
        clipped=(start, end) != (placed.start, placed.end),
    )


def _guests_told(item: Item) -> int:
    """How many people a change to ``item`` would be mailed to: its attendees but the organizer,
    when this mailbox organizes it and has not cancelled it; else none."""
    if not is_organizer_meeting(item) or meeting_status(item) & MEETING_CANCELLED_BIT:
        return 0
    organizer = (calendar_prop(item, "OrganizerEmail") or "").strip().lower()
    people = {
        (row.email_address or "").strip().lower()
        for row in item.recipients
        if row.recipient_type == RecipientType.TO and (row.email_address or "").strip()
    }
    return len(people - {organizer})


def _prop_exists(key: str, *conditions: ColumnElement[bool]) -> Exists:
    return exists().where(
        ItemProperty.item_id == Item.id, ItemProperty.prop_key == key, *conditions
    )


def _items_in_window(
    session: Session, mailbox_id: int, fids: Sequence[int], window: tuple[datetime, datetime]
) -> list[Item]:
    """The appointments of the mailbox's calendar folders ``fids`` that may show in the window:
    every series master, and every one-off whose stored span (give or take two days of zone and
    floating slack) overlaps it. Stored times are compact UTC text, which sorts as time; a value
    in another spelling (``2026-10-26T09:00:00.000Z``) is always read, then judged exactly.

    Fids are per mailbox (every default calendar has the same one), so BOTH the folders and the
    items are pinned to ``mailbox_id`` -- never to "the item's own mailbox", which would read, and
    make the caller expand, every user's calendar on every page view."""
    if not fids:
        return []
    low = compact_utc(window[0] - timedelta(days=2))
    high = compact_utc(window[1] + timedelta(days=2))
    start_key, end_key = calendar_key("StartTime"), calendar_key("EndTime")
    punctuated = ItemProperty.value_text.like("____-__-__%")
    starts_before = _prop_exists(start_key, or_(ItemProperty.value_text < high, punctuated))
    ends_after = or_(
        _prop_exists(end_key, or_(ItemProperty.value_text > low, punctuated)),
        ~_prop_exists(end_key),
    )
    query = (
        select(Item)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.folder_id.in_(
                select(Folder.id).where(Folder.mailbox_id == mailbox_id, Folder.fid.in_(fids))
            ),
            Item.message_class.startswith(APPOINTMENT_CLASS),
            or_(_prop_exists(RECURRENCE_KEY), (starts_before) & ends_after),
        )
        .options(selectinload(Item.properties), selectinload(Item.recipients))
    )
    return list(session.scalars(query))


def _timed_window(days: tuple[date, date], zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The days ``[first, after)`` as the viewer's UTC instants."""
    first, after = days
    return (
        local_day_bounds(first, zone)[0],
        local_day_bounds(after - timedelta(days=1), zone)[1],
    )


def window_rows(
    session: Session,
    mailbox_id: int,
    calendars: Sequence[CalendarInfo],
    days: tuple[date, date],
    zone: ZoneInfo,
    *,
    budget: float | None = None,
) -> WindowRows:
    """The events of the visible calendars on the days ``[first, after)``, drawn for ``zone``,
    and the repeating events there was no time (or no way) to expand for them."""
    visible = {info.fid: info for info in calendars if info.visible}
    if not visible:
        return WindowRows([], [])
    window = _timed_window(days, zone)
    folder_by_id = {
        folder.id: folder.fid
        for folder in session.scalars(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid.in_(list(visible)))
        )
    }
    items = _items_in_window(session, mailbox_id, list(visible), window)
    by_folder = {item.id: folder_by_id.get(item.folder_id) for item in items}
    expansion = expand_window(items, window, days, budget=budget)
    rows: list[EventRow] = []
    for placed in expansion.placed:
        fid = by_folder[placed.item.id]
        if fid is not None:
            rows.append(_row(placed, visible[fid]))
    skipped = [SkippedEvent(item.mid, item.subject or "") for item in expansion.skipped]
    return WindowRows(rows, skipped)


def rows_between(
    session: Session,
    mailbox_id: int,
    calendars: Sequence[CalendarInfo],
    days: tuple[date, date],
    zone: ZoneInfo,
) -> list[EventRow]:
    """The events of the visible calendars on the days ``[first, after)``, drawn for ``zone``."""
    return window_rows(session, mailbox_id, calendars, days, zone).rows


def rows_overlapping(
    rows: Sequence[EventRow], days: tuple[date, date], zone: ZoneInfo
) -> list[EventRow]:
    """The rows of a wider window that overlap the days ``[first, after)``: what expanding those
    days alone would have found (the same test as :func:`.expand.expand_window`), so a page that
    needs a month and one of its days expands once."""
    first, after = days
    window_start, window_end = _timed_window(days, zone)
    day_start = datetime(first.year, first.month, first.day, tzinfo=UTC)
    day_end = datetime(after.year, after.month, after.day, tzinfo=UTC)
    return [
        row
        for row in rows
        if (
            (row.start < day_end and row.end > day_start)
            if row.all_day
            else (row.start < window_end and row.end > window_start)
        )
    ]


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_rows(
    session: Session,
    mailbox_id: int,
    calendars: Sequence[CalendarInfo],
    query: str,
) -> list[EventRow]:
    """Events of the visible calendars whose title or location contains ``query`` (SQL), by start.

    A series shows once, at its first occurrence."""
    return search_window(session, mailbox_id, calendars, query).rows


def search_window(
    session: Session,
    mailbox_id: int,
    calendars: Sequence[CalendarInfo],
    query: str,
    *,
    budget: float | None = None,
) -> WindowRows:
    """:func:`search_rows`, and the series there was no time (or no way) to find the first
    occurrence of: finding it walks the pattern, as expanding a window does."""
    visible = {info.fid: info for info in calendars if info.visible}
    text = query.strip()
    if not visible or not text:
        return WindowRows([], [])
    pattern = f"%{_like_escape(text)}%"
    location_match = exists().where(
        ItemProperty.item_id == Item.id,
        ItemProperty.prop_key.in_([SCALAR_LOCATION_KEY, LOCATION_KEY]),
        ItemProperty.value_text.ilike(pattern, escape="\\"),
    )
    folders = {
        folder.id: folder.fid
        for folder in session.scalars(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid.in_(list(visible)))
        )
    }
    items = list(
        session.scalars(
            select(Item)
            .where(
                Item.folder_id.in_(list(folders)),
                Item.message_class.startswith(APPOINTMENT_CLASS),
                or_(Item.subject.ilike(pattern, escape="\\"), location_match),
            )
            .options(selectinload(Item.properties), selectinload(Item.recipients))
            .limit(MAX_SEARCH_RESULTS * 3)
        )
    )
    rows: list[EventRow] = []
    skipped: list[SkippedEvent] = []
    deadline = monotonic() + (expand_module.EXPANSION_BUDGET if budget is None else budget)
    for item in items:
        fid = folders.get(item.folder_id)
        if fid is None:
            continue
        repeating = any(p.prop_key == RECURRENCE_KEY and p.value_text for p in item.properties)
        try:
            if repeating and monotonic() >= deadline:
                raise OverflowError  # no time left to walk another pattern
            first = _first_placement(item)
        except (OverflowError, ValueError):
            skipped.append(SkippedEvent(item.mid, item.subject or ""))
            continue
        if first is None:
            continue
        row = _row(first, visible[fid])
        needle = text.lower()
        if needle in row.title.lower() or needle in row.location.lower():
            rows.append(row)
    rows.sort(key=lambda row: (row.start, row.mid))
    return WindowRows(rows[:MAX_SEARCH_RESULTS], skipped)


def _first_placement(item: Item) -> Placed | None:
    """The event itself, or the first live occurrence of its series."""
    all_day = is_all_day(item)
    series = series_of(item)
    if series is not None:
        first, _last = series.bounds()
        if first is None:
            return None
        occurrence = series.occurrence_at(first)
        if all_day:
            span = floating_span(item)
            if span is None:
                return None
            length = max(span[1] - span[0], timedelta(days=1))
            start = first
            return Placed(item, start, start + length, True, first, occurrence.exception)
        return Placed(item, occurrence.start, occurrence.end, False, first, occurrence.exception)
    if all_day:
        span = floating_span(item)
        return Placed(item, span[0], span[1], True, None, None) if span else None
    times = real_times(item)
    return Placed(item, times[0], times[1], False, None, None) if times else None


# --------------------------------------------------------------------------------------------
# Invitations
# --------------------------------------------------------------------------------------------


def invitations_of(session: Session, mailbox_id: int, limit: int = 50) -> list[Invitation]:
    """The unanswered meeting requests: ``IPM.Schedule.Meeting.Request`` messages still in the
    Inbox (answering one moves it to Deleted Items, ``meetings.retire_meeting_request``)."""
    inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
    if inbox is None:
        return []
    items = session.scalars(
        select(Item)
        .where(Item.folder_id == inbox.id, Item.message_class.startswith(MEETING_REQUEST_CLASS))
        .order_by(Item.date_received.desc(), Item.id.desc())
        .options(selectinload(Item.properties))
        .limit(limit)
    )
    found = []
    for item in items:
        # a time at the edge of the calendar is one the page cannot place in the viewer's zone
        start = instant_in_range(parse_instant(calendar_prop(item, "StartTime")))
        end = instant_in_range(parse_instant(calendar_prop(item, "EndTime")))
        name = calendar_prop(item, "OrganizerName") or calendar_prop(item, "OrganizerEmail") or ""
        found.append(
            Invitation(
                mid=item.mid,
                title=item.subject or "(No title)",
                organizer=name,
                start=start,
                end=end,
                all_day=calendar_prop(item, "AllDayEvent") == "1",
                location=location_text(item),
                repeats=bool(
                    next(
                        (p.value_text for p in item.properties if p.prop_key == RECURRENCE_KEY), ""
                    )
                ),
            )
        )
    return found


def invitation_count(session: Session, mailbox_id: int) -> int:
    inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
    if inbox is None:
        return 0
    return (
        session.scalar(
            select(func.count())
            .select_from(Item)
            .where(Item.folder_id == inbox.id, Item.message_class.startswith(MEETING_REQUEST_CLASS))
        )
        or 0
    )


# --------------------------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------------------------


def load_page(
    session: Session,
    mailbox_id: int,
    user_id: int,
    spec: ViewSpec,
    zone: ZoneInfo,
    week_start: int,
) -> PageData:
    """Everything one page render needs, read in ONE snapshot (the watermark included)."""
    calendars = calendars_of(session, mailbox_id, user_id)
    results = None
    rows: list[EventRow] = []
    dots: set[date] = set()
    if spec.query.strip():
        found = search_window(session, mailbox_id, calendars, spec.query)
        results, skipped = found.rows, found.skipped
    elif spec.view == "day":
        # The mini-month's dots need the whole month, and the day is inside it: expand the month
        # once and take the day from it (a repeating event is never expanded twice per request).
        month_window = view_days("month", spec.day, week_start)
        month = window_rows(session, mailbox_id, calendars, month_window, zone)
        rows = rows_overlapping(month.rows, spec.days(week_start), zone)
        dots = _dots(month.rows, month_window, zone)
        skipped = month.skipped
    else:
        shown = window_rows(session, mailbox_id, calendars, spec.days(week_start), zone)
        rows, skipped = shown.rows, shown.skipped
    inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
    return PageData(
        calendars=tuple(calendars),
        rows=tuple(rows),
        invitations=tuple(invitations_of(session, mailbox_id)),
        dots=frozenset(dots),
        watermark=current_watermark(session, mailbox_id),
        results=tuple(results) if results is not None else None,
        inbox_fid=inbox.fid if inbox is not None else None,
        skipped=tuple(skipped),
    )


def _dots(rows: Sequence[EventRow], days: tuple[date, date], zone: ZoneInfo) -> set[date]:
    """The days of ``[first, after)`` that have an event (the mini-month's dots). Each event is
    walked over the days it has INSIDE the window, however long it is."""
    first, after = days
    dots: set[date] = set()
    for row in rows:
        local_first = row.first_day if row.all_day else row.start.astimezone(zone).date()
        local_last = (
            row.last_day
            if row.all_day
            else ((row.end - timedelta(seconds=1)).astimezone(zone).date())
        )
        day = max(local_first, first)
        last = min(max(local_first, local_last), after - timedelta(days=1))
        while day <= last:
            dots.add(day)
            day += timedelta(days=1)
    return dots


def live_folder_fids(session: Session, mailbox_id: int, user_id: int) -> list[int]:
    """The folders whose change makes the page stale: the visible calendars and the Inbox."""
    fids = [info.fid for info in calendars_of(session, mailbox_id, user_id) if info.visible]
    inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
    return [*fids, inbox.fid] if inbox is not None else fids


# --------------------------------------------------------------------------------------------
# One event
# --------------------------------------------------------------------------------------------


def calendar_folder(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    """A calendar folder of the mailbox by its ``fid`` (never another mailbox's, never a mail
    folder)."""
    return session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id,
            Folder.fid == fid,
            Folder.folder_class.startswith(CALENDAR_CLASS),
        )
    )


def _in_calendars(mailbox_id: int, mid: int) -> tuple[ColumnElement[bool], ...]:
    """The conditions that make ``mid`` an appointment of the mailbox's calendars (and never
    another mailbox's item); the query joins ``Folder``."""
    return (
        Item.mailbox_id == mailbox_id,
        Item.mid == mid,
        Item.message_class.startswith(APPOINTMENT_CLASS),
        Folder.folder_class.startswith(CALENDAR_CLASS),
    )


def event_item(session: Session, mailbox_id: int, mid: int) -> Item | None:
    """An appointment of the mailbox's calendars by ``mid`` (``None`` for anything else)."""
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(*_in_calendars(mailbox_id, mid))
        .options(selectinload(Item.properties), selectinload(Item.recipients))
    )


def event_change_number(session: Session, mailbox_id: int, mid: int) -> int | None:
    """The ``change_number`` of the appointment ``mid`` alone (``None`` for anything else, as
    :func:`event_item`): what an open editor's check compares with the number its form holds."""
    return session.scalar(
        select(Item.change_number)
        .join(Folder, Folder.id == Item.folder_id)
        .where(*_in_calendars(mailbox_id, mid))
    )


def calendar_change_number(session: Session, mailbox_id: int, fid: int) -> int | None:
    """The ``change_number`` of the calendar folder ``fid`` (moves when it is renamed; ``None`` for
    anything else, as :func:`calendar_folder`)."""
    return session.scalar(
        select(Folder.change_number).where(
            Folder.mailbox_id == mailbox_id,
            Folder.fid == fid,
            Folder.folder_class.startswith(CALENDAR_CLASS),
        )
    )


def _invitees(item: Item) -> tuple[Invitee, ...]:
    return tuple(
        Invitee(
            name=row.display_name or row.email_address,
            email=row.email_address,
            status=served_attendee_status(item, row),
            kind=row.attendee_type or 1,
        )
        for row in item.recipients
        if row.recipient_type == RecipientType.TO
    )


#: Why an event that reaches past the drawable years cannot be changed here (it can be deleted).
BEYOND_TEXT = "This event reaches beyond the years this calendar can show. It can only be deleted."


def _locked(item: Item, role: str, *, beyond: bool = False) -> str:
    if meeting_status(item) & MEETING_CANCELLED_BIT:
        return "This meeting was cancelled."
    if role == "attendee":
        return "Only the organizer can change this meeting."
    return BEYOND_TEXT if beyond else ""


def _edit_zone(item: Item, viewer: ZoneInfo, year: int) -> tuple[CalendarZone | None, str]:
    """The zone an event's times are edited in: its own, else the viewer's. Returns the zone and
    its IANA name (``""`` never: a custom zone with no IANA name is edited in the viewer's)."""
    own = stored_zone(calendar_prop(item, "Timezone"))
    name = zone_iana(own, year)
    if own is not None and name is not None:
        return own, name
    return zone_for_iana(viewer.key, year), viewer.key


def _stored_rule(raw: str | None) -> Recurrence | None:
    """The stored pattern, ``None`` when there is none or it cannot be read (a client wrote it)."""
    if not raw:
        return None
    try:
        return Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return None


def event_detail(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    instance: str,
    viewer: ZoneInfo,
) -> EventDetail | None:
    """The event ``mid`` (one occurrence of it when ``instance`` names one), or ``None`` when
    there is no such event, or no such occurrence."""
    item = event_item(session, mailbox_id, mid)
    if item is None:
        return None
    folder = session.get(Folder, item.folder_id)
    calendars = {info.fid: info for info in calendars_of(session, mailbox_id, user_id)}
    if folder is None or folder.fid not in calendars:
        return None
    calendar = calendars[folder.fid]
    all_day = is_all_day(item)
    series = series_of(item)
    entry = None
    if series is not None:
        # No occurrence named: the first one still in the series.
        try:
            first_live = series.bounds()[0] or series.start
            original = parse_instant(instance) if instance else first_live
            known = original is not None and series.is_occurrence(original)
        except (OverflowError, ValueError):
            # A series at the very edge of the calendar cannot be walked: only its own first
            # occurrence is known.
            original = parse_instant(instance) if instance else series.start
            known = original == series.start
        if original is None or not known:
            return None
        entry = series.entry(original)
        if entry is not None and entry.get("Deleted"):
            return None
        # An all-day series is read over its floating dates, not the instants of its anchor zone.
        shown = replace(series, zone=None) if all_day else series
        try:
            placed = shown.occurrence_at(original)
            start, end = placed.start, placed.end
        except (OverflowError, ValueError):  # it ends past the calendar's last instant
            start = end = original
    elif instance:
        return None
    elif all_day:
        span = floating_span(item)
        if span is None:
            return None
        start, end = span
    else:
        times = real_times(item)
        if times is None:
            return None
        start, end = times
    # An event at the edge of the calendar is shown (and can be deleted) clipped to the drawable
    # years; no zone can move an instant that is not inside them.
    beyond = (clip_instant(start), clip_instant(end)) != (start, end)
    start, end = clip_instant(start), clip_instant(end)
    year = zone_year(calendar_prop(item, "StartTime"))
    edit_zone, edit_name = _edit_zone(item, viewer, year)
    own_name = zone_iana(stored_zone(calendar_prop(item, "Timezone")), year)
    title = _text(entry, "Subject") if entry is not None else None
    location = _text(entry, "Location") if entry is not None else None
    notes = description_text(item)
    entry_body = entry.get("Body") if entry is not None else None
    if isinstance(entry_body, Mapping):
        body_data = entry_body.get("Data")
        if isinstance(body_data, str):
            notes = body_data
    alert = item_reminder_minutes(item)
    entry_alert = _text(entry, "Reminder") if entry is not None else None
    if entry_alert is not None:
        alert = number_of(entry_alert, -1)
        alert = alert if alert >= 0 else None
    busy_text = (_text(entry, "BusyStatus") if entry is not None else None) or calendar_prop(
        item, "BusyStatus"
    )
    busy = number_of(busy_text, BUSY) if busy_text else BUSY
    role = _role(item)
    invitees = _invitees(item)
    rec_json = next((p.value_text for p in item.properties if p.prop_key == RECURRENCE_KEY), None)
    rule = _stored_rule(rec_json)
    row_title = title if title else item.subject
    row_location = location_text(item) if location is None else location
    start_wall = start.replace(tzinfo=None) if all_day else local_wall(start, edit_zone)
    end_wall = end.replace(tzinfo=None) if all_day else local_wall(end, edit_zone)
    if all_day:  # the stored end is the midnight after the last day; the form shows the last day
        end_wall = max(end_wall - timedelta(days=1), start_wall)
    if series is None:
        master_day = start_wall.date()
    elif all_day:
        master_day = clip_instant(series.start).date()
    else:
        master_day = local_wall(clip_instant(series.start), edit_zone).date()
    repeat = repeat_of(rule, master_day, zone=edit_zone, all_day=all_day)
    form = EventInput(
        title=one_line(row_title),
        location=one_line(row_location),
        calendar_fid=calendar.fid,
        all_day=all_day,
        start_date=start_wall.date(),
        start_time=None if all_day else start_wall.time(),
        end_date=end_wall.date(),
        end_time=None if all_day else end_wall.time(),
        zone=edit_name,
        repeat=repeat,
        alert=alert,
        busy=busy,
        notes=notes_text(notes),
        change_number=item.change_number,
        scope="all",
        occurrence=instance if series is not None else "",
        invitees=tuple(
            InviteeInput(i.email, "" if i.name == i.email else i.name) for i in invitees
        ),
    )
    return EventDetail(
        mid=item.mid,
        fid=calendar.fid,
        calendar_name=calendar.name,
        colour=calendar.colour,
        title=row_title,
        location=row_location,
        notes=notes,
        start=start,
        end=end,
        all_day=all_day,
        instance=instance if series is not None else "",
        repeats=series is not None,
        repeat_text=describe_repeat(rule, zone=edit_zone, all_day=all_day),
        edited=bool(entry),
        alert=alert,
        busy=busy,
        zone_name=own_name,
        organizer=(
            calendar_prop(item, "OrganizerName") or calendar_prop(item, "OrganizerEmail") or ""
        )
        if role != "none"
        else "",
        role=role,
        response=served_response_type(item, entry),
        cancelled=bool(meeting_status(item) & MEETING_CANCELLED_BIT),
        invitees=invitees,
        change_number=item.change_number,
        locked=_locked(item, role, beyond=beyond),
        guests=_guests_told(item),
        form=form,
        beyond=beyond,
    )


def new_event_input(
    session: Session,
    mailbox_id: int,
    user_id: int,
    viewer: ZoneInfo,
    day: date,
    *,
    start_time: time | None,
    all_day: bool = False,
    calendar_fid: int | None = None,
    now: datetime | None = None,
) -> EventInput:
    """The editor's values for a new event on ``day`` (an hour long; the next full hour when
    ``day`` is today and no time was asked for, else 9:00)."""
    calendars = calendars_of(session, mailbox_id, user_id)
    prefs = get_prefs(session, user_id, "calendar.")
    chosen = next((c for c in calendars if c.fid == calendar_fid), None) or default_calendar(
        calendars, prefs
    )
    if start_time is None:
        local_now = (now or datetime.now(UTC)).astimezone(viewer)
        if local_now.date() == day:
            hour = min(local_now.hour + 1, 23)
            start_time = time(hour, 0)
        else:
            start_time = time(9, 0)
    first = datetime.combine(day, start_time)
    last = first + timedelta(hours=1)
    stored_alert = prefs.get(DEFAULT_ALERT_PREF, "none")
    return EventInput(
        calendar_fid=chosen.fid,
        all_day=all_day,
        start_date=day,
        start_time=None if all_day else first.time(),
        end_date=day if all_day else last.date(),
        end_time=None if all_day else last.time(),
        zone=viewer.key,
        alert=alert_of(stored_alert),
        busy=BUSY,
    )


# --------------------------------------------------------------------------------------------
# People to invite
# --------------------------------------------------------------------------------------------

CONTACT_CLASS = "IPM.Contact"
#: The stored keys of a contact's three e-mail addresses and of the name parts (the EAS Contacts
#: tags, ``eas.dataclasses.contacts``), spelled here as the web's own query reads them.
CONTACT_EMAIL_KEYS = tuple(f"eas:Contacts:Email{n}Address" for n in (1, 2, 3))
CONTACT_NAME_KEYS = ("eas:Contacts:FirstName", "eas:Contacts:LastName", "eas:Contacts:FileAs")
SUGGESTION_LIMIT = 8


@dataclass(frozen=True, slots=True)
class Suggestion:
    name: str
    email: str

    @property
    def text(self) -> str:
        return address_text(self.name, self.email)


def _contact_bag(item: Item) -> dict[str, str]:
    return {p.prop_key: p.value_text or "" for p in item.properties}


def _bare_address(text: str) -> str:
    """``Name <a@b>`` or ``a@b`` -> ``a@b`` (what a contact's address field may hold)."""
    match = re.search(r"<([^<>]+)>", text)
    return (match.group(1) if match else text).strip()


def invitee_suggestions(
    session: Session, mailbox_id: int, needle: str, limit: int = SUGGESTION_LIMIT
) -> list[Suggestion]:
    """People matching ``needle``: the user's contacts' e-mail addresses (a match on a name or an
    address), then the directory's users (``store.search.gal_users``). Nothing for an empty
    needle."""
    text = needle.strip()
    if not text:
        return []
    pattern = f"%{_like_escape(text)}%"
    keys = (*CONTACT_EMAIL_KEYS, *CONTACT_NAME_KEYS)
    contacts = session.scalars(
        select(Item)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.message_class.startswith(CONTACT_CLASS),
            or_(
                Item.subject.ilike(pattern, escape="\\"),
                exists().where(
                    ItemProperty.item_id == Item.id,
                    ItemProperty.prop_key.in_(keys),
                    ItemProperty.value_text.ilike(pattern, escape="\\"),
                ),
            ),
        )
        .options(selectinload(Item.properties))
        .order_by(Item.subject, Item.id)
        .limit(limit * 3)
    )
    found: list[Suggestion] = []
    seen: set[str] = set()

    def add(name: str, email: str) -> None:
        key = email.lower()
        if email and key not in seen and len(found) < limit:
            seen.add(key)
            found.append(Suggestion(name if name != email else "", email))

    needle_folded = text.casefold()
    for contact in contacts:
        bag = _contact_bag(contact)
        name = (
            " ".join(
                part
                for part in (bag.get(CONTACT_NAME_KEYS[0]), bag.get(CONTACT_NAME_KEYS[1]))
                if part
            )
            or bag.get(CONTACT_NAME_KEYS[2], "")
            or contact.subject
            or ""
        )
        addresses = [_bare_address(bag.get(key, "")) for key in CONTACT_EMAIL_KEYS]
        name_matches = needle_folded in name.casefold()
        for address in addresses:
            if address and (name_matches or needle_folded in address.casefold()):
                add(name, address)
    for user in gal_users(session, needle_folded):
        add(user.display_name or "", user.primary_address)
    return found


def owner_label(session: Session, user_id: int) -> str:
    """How the organizer row names the signed-in person: their name, else their address."""
    user = session.get(User, user_id)
    if user is None:
        return ""
    return user.display_name or user.primary_address
