"""Writing events: create, edit, edit one occurrence, delete, move between calendars.

The web's own version of the pure steps of the EAS ``CalendarClass`` create/update and of the
EWS ``edit_occurrence`` / ``delete_occurrence`` ("calendar fields on write",
"one occurrence"), built on the same shared pieces and held to them by the parity tests:

* every write goes through ``store.service`` (``create_item``, ``update_item``, ``touch_item``,
  ``move_item``); the identity of a new event (UID, DtStamp, organizer, MeetingStatus 0) is
  ``meetings.stamp_appointment``, its missing times ``meetings.ensure_times``;
* an edit carries the ``change_number`` its form was built from; if the item moved on, nothing is
  written and the result says ``conflict``;
* the times of a TIMED event are wall clock in the zone the form names, turned into UTC by the
  shared zone rules (a time in the gap or in the repeated hour follows ``times.resolve_local``,
  and the result's ``notes`` say which time was used); an ALL-DAY event is a date range;
* editing the whole series from one of its occurrences moves the series by the days that
  occurrence moved (and gives every occurrence the new time of day and length); the stored
  per-occurrence edits survive only when the series is the same one (``same_series``: pattern and
  start unmoved, a changed end only cuts it), exactly as an EAS Change decides;
* one occurrence is an entry of the master's exception map in the EAS tag schema, so the iPhone
  and the Mac read a web edit as their own kind of exception; only the fields that changed are
  written, so a later change of the series still reaches the occurrence;
* a meeting is written as the iPhone's EAS Sync writes it, on the same shared pieces: invitees
  are attendee rows and ``make_meeting`` (a new meeting), ``meeting_snapshot`` before and
  ``notify_meeting_change`` / ``promote_to_meeting`` after (a changed one); one occurrence is
  ``appointments.write_occurrence_edit`` /
  ``notify_occurrence_edit`` and ``appointments.delete_occurrence``, a delete
  ``appointments.delete_appointment`` (``cancel_meeting`` inside). A
  meeting that was already over is deleted without telling anybody, as the phone does;
* nothing that would mail the invitees is saved until the person has said Send
  (``EventInput.send_update``): the write runs, finds that mail would go, rolls the transaction
  back and answers ``confirm`` with the number of people it would reach. An attendee's copy
  and a cancelled meeting are not written here: the result is ``refused``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .... import appointments
from ....content import timefmt
from ....content.calzone import CalendarZone
from ....content.recurrence import (
    Recurrence,
    in_the_weeks_of,
    parse_instant,
)
from ....meetings import (
    EXCEPTIONS_KEY,
    LOCATION_KEY,
    PT_UNICODE,
    RECURRENCE_KEY,
    calendar_prop,
    has_guests,
    invitations_pending,
    meeting_snapshot,
    own_addresses,
)
from ....meetings import (
    location_changes as location_changes,
)
from ....occurrences import (
    KEEP,
    carry_exceptions,
    load_exceptions,
    names_occurrence,
    series_of,
)
from ....pendingsend import forget_pending_sends
from ....store import (
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_item,
    move_item,
    update_item,
)
from ....store import properties as store_properties
from ....store.service import folder_by_role
from ...core.dates import clock_time
from .model import (
    APPOINTMENT_CLASS,
    EventDetail,
    EventInput,
    InviteeInput,
    calendar_folder,
    calendar_key,
    calendars_of,
    event_detail,
    event_item,
)
from .repeat import recurrence_of, shifted_pattern
from .times import (
    Resolved,
    compact_utc,
    floating_text,
    local_wall,
    resolve_local,
    stored_zone,
    zone_for_form,
    zone_iana,
)

DEFAULT_TITLE = "New Event"

START_KEY = calendar_key("StartTime")
END_KEY = calendar_key("EndTime")
ALL_DAY_KEY = calendar_key("AllDayEvent")
ZONE_KEY = calendar_key("Timezone")
BUSY_KEY = calendar_key("BusyStatus")
REMINDER_KEY = calendar_key("Reminder")

#: The exception-entry body type of plain text (``[MS-ASAIRS]`` 2.2.2.22).
BODY_PLAIN = 1


@dataclass(frozen=True, slots=True)
class WriteResult:
    """What a write did. ``status``: ``saved``, ``conflict`` (the event changed since the form was
    built), ``not-found``, ``refused`` (``message`` says why), ``confirm`` (nothing was written:
    the change would mail ``invitees`` people and has not been confirmed)."""

    status: str
    mid: int | None = None
    fid: int | None = None
    message: str = ""
    #: Things the person should be told (the time chosen in a clock change).
    notes: tuple[str, ...] = ()
    #: For ``confirm``: how many people the change would be mailed to.
    invitees: int = 0
    #: For ``confirm``: what the mail is, ``invite``, ``update`` or ``cancel``.
    kind: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "saved"


def _refused(message: str) -> WriteResult:
    return WriteResult("refused", message=message)


def _confirm(count: int, kind: str) -> WriteResult:
    return WriteResult("confirm", invitees=count, kind=kind)


def _others(mailbox: Mailbox, invitees: Sequence[InviteeInput]) -> list[InviteeInput]:
    """The people of a guest list who are not the organizer (whose own address is no guest)."""
    own = own_addresses(mailbox)
    return [person for person in invitees if person.email.strip().lower() not in own]


def _told(mailbox: Mailbox, item: Item) -> int:
    """How many people a message about ``item`` reaches: its attendees but the organizer."""
    own = own_addresses(mailbox)
    return len(
        {
            (row.email_address or "").strip().lower()
            for row in item.recipients
            if row.recipient_type == RecipientType.TO and (row.email_address or "").strip()
        }
        - own
    )


def _attendee(person: InviteeInput) -> Recipient:
    """An attendee row as the phone's Add writes it: a TO recipient, no answer yet, type 1."""
    return Recipient(
        recipient_type=RecipientType.TO,
        email_address=person.email,
        display_name=person.name,
        attendee_type=1,
    )


# --------------------------------------------------------------------------------------------
# Property bag
# --------------------------------------------------------------------------------------------


def apply_changes(item: Item, changes: Mapping[str, str | None]) -> None:
    """Write stored keys onto an item's property bag (``None`` removes). The caller bumps the
    change number afterwards (``update_item`` / ``touch_item``)."""
    store_properties.apply_property_changes(item, changes)


def _stored(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


# --------------------------------------------------------------------------------------------
# Times
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TimeValues:
    """The stored times of an event, and what the clock change did to them."""

    start: str
    end: str
    #: The zone blob to store (``None``: none; an all-day event made here has no zone).
    zone_blob: str | None
    start_instant: datetime
    end_instant: datetime
    notes: tuple[str, ...]


def _wall(day: date, clock: time | None) -> datetime:
    return datetime.combine(day, clock or time(0))


def _clock_note(resolved: Resolved, wall: datetime, clock: str) -> str | None:
    day = f"{wall.day} {wall.strftime('%b')}"
    asked = clock_time(wall.replace(tzinfo=UTC), ZoneInfo("UTC"), clock)
    if resolved.gap:
        used = clock_time(resolved.shown.replace(tzinfo=UTC), ZoneInfo("UTC"), clock)
        return f"{asked} does not exist on {day} (the clocks go forward); {used} was used instead."
    if resolved.overlap:
        return f"{asked} happens twice on {day} (the clocks go back); the first one was used."
    return None


def times_of(
    data: EventInput,
    *,
    viewer: ZoneInfo,
    keep_blob: str | None = None,
    clock: str = "12",
) -> TimeValues:
    """The stored start and end of a validated input (see the module docstring)."""
    assert data.start_date is not None and data.end_date is not None
    if data.all_day:
        first, last = data.start_date, max(data.end_date, data.start_date)
        start = floating_text(first)
        end = floating_text(last + timedelta(days=1))
        instant = datetime.combine(first, time(0), tzinfo=UTC)
        return TimeValues(start, end, None, instant, instant + timedelta(days=1), ())
    name = data.zone or viewer.key
    year = data.start_date.year
    kept = stored_zone(keep_blob)
    zone: CalendarZone | None = None
    if kept is not None and zone_iana(kept, year) == name:
        zone = kept  # unchanged: the stored blob stays exactly as a client wrote it
    if zone is None:
        zone = zone_for_form(name, year)
    assert zone is not None  # validate() refused an unknown zone
    first_wall = _wall(data.start_date, data.start_time)
    last_wall = _wall(data.end_date, data.end_time)
    first = resolve_local(first_wall, zone)
    last = resolve_local(last_wall, zone)
    if data.start_instant is not None:
        first = replace(first, instant=data.start_instant, gap=False, overlap=False)
    if data.end_instant is not None:
        last = replace(last, instant=data.end_instant, gap=False, overlap=False)
    end_instant = max(last.instant, first.instant)
    notes = tuple(
        note
        for note in (_clock_note(first, first_wall, clock), _clock_note(last, last_wall, clock))
        if note
    )
    return TimeValues(
        compact_utc(first.instant),
        compact_utc(end_instant),
        zone.blob,
        first.instant,
        end_instant,
        notes,
    )


# --------------------------------------------------------------------------------------------
# Create
# --------------------------------------------------------------------------------------------


def _recurrence_json(data: EventInput, times: TimeValues, *, week_start: int) -> str | None:
    assert data.start_date is not None
    rule = recurrence_of(
        data.repeat,
        data.start_date,
        week_start=week_start,
        zone=stored_zone(times.zone_blob),
        all_day=data.all_day,
    )
    return rule.to_json() if rule is not None else None


def create_event(
    session: Session,
    mailbox: Mailbox,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    week_start: int,
    clock: str = "12",
) -> WriteResult:
    """Add an event (``validate()`` has passed) to the calendar it names."""
    folder = calendar_folder(session, mailbox.id, data.calendar_fid)
    if folder is None:
        return WriteResult("not-found", message="That calendar no longer exists.")
    guests = _others(mailbox, data.invitees)
    if guests and not data.send_update:
        return _confirm(len(guests), "invite")
    times = times_of(data, viewer=viewer, clock=clock)
    values: dict[str, str | None] = {
        START_KEY: times.start,
        END_KEY: times.end,
        ALL_DAY_KEY: "1" if data.all_day else "0",
        BUSY_KEY: str(data.busy),
        REMINDER_KEY: str(data.alert) if data.alert is not None else None,
        RECURRENCE_KEY: _recurrence_json(data, times, week_start=week_start),
        ZONE_KEY: times.zone_blob,
        **location_changes(data.location, None),
    }
    item = create_item(
        session,
        folder=folder,
        message_class=APPOINTMENT_CLASS,
        subject=data.title or DEFAULT_TITLE,
        native_body_type=BODY_PLAIN if data.notes else None,
        body=data.notes or None,
        recipients=[_attendee(person) for person in guests],
        properties=[
            ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
            for key, value in values.items()
            if value is not None
        ],
    )
    appointments.finish_new_appointment(session, mailbox, item, stamp=True, invite="send")
    return WriteResult("saved", item.mid, folder.fid, notes=times.notes)


# --------------------------------------------------------------------------------------------
# Edit
# --------------------------------------------------------------------------------------------


def _blocked(detail: EventDetail) -> WriteResult | None:
    return _refused(detail.locked) if detail.locked else None


def _times_changed(data: EventInput, prefill: EventInput) -> bool:
    if data.all_day != prefill.all_day:
        return True
    same_dates = (data.start_date, data.end_date) == (prefill.start_date, prefill.end_date)
    if data.all_day:
        return not same_dates
    return not same_dates or (data.start_time, data.end_time, data.zone) != (
        prefill.start_time,
        prefill.end_time,
        prefill.zone,
    )


def update_event(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    week_start: int,
    clock: str = "12",
) -> WriteResult:
    """Save the editor on event ``mid`` (``validate()`` has passed).

    ``data.scope == "this"`` on a series edits only the occurrence ``data.occurrence``."""
    item = event_item(session, mailbox_id, mid)
    if item is None:
        return WriteResult("not-found", message="This event was deleted elsewhere.")
    if item.change_number != data.change_number:
        return WriteResult("conflict", mid=mid, message="This event changed somewhere else.")
    detail = event_detail(session, mailbox_id, user_id, mid, data.occurrence, viewer)
    if detail is None:
        return WriteResult("not-found", message="This event was deleted elsewhere.")
    if (blocked := _blocked(detail)) is not None:
        return blocked
    if data.scope == "this" and detail.repeats:
        return _update_occurrence(session, item, detail, data, viewer=viewer, clock=clock)
    return _update_whole(
        session, mailbox_id, item, detail, data, viewer=viewer, week_start=week_start, clock=clock
    )


def _series_times(
    detail: EventDetail,
    data: EventInput,
    item: Item,
    series_start: datetime,
    *,
    viewer: ZoneInfo,
    clock: str,
) -> TimeValues:
    """The stored times of a series edited from one occurrence: the master moves by the days that
    occurrence moved and takes the new time of day and length."""
    assert data.start_date is not None and data.end_date is not None
    prefill = detail.form
    assert prefill.start_date is not None
    delta = timedelta(days=(data.start_date - prefill.start_date).days)
    keep_blob = _stored(item, ZONE_KEY)
    own = stored_zone(keep_blob) or zone_for_form(prefill.zone, data.start_date.year)
    # The series' first day as the series itself counts it: its floating date for an all-day
    # series, else the day it starts on in its own zone.
    master_day = series_start.date() if prefill.all_day else local_wall(series_start, own).date()
    if data.all_day:
        first = master_day + delta
        length = (max(data.end_date, data.start_date) - data.start_date).days
        shifted = EventInput(
            all_day=True, start_date=first, end_date=first + timedelta(days=length)
        )
        return times_of(shifted, viewer=viewer, clock=clock)
    zone_name = data.zone or viewer.key
    new_first = datetime.combine(master_day + delta, data.start_time or time(0))
    duration = max(
        _wall(data.end_date, data.end_time) - _wall(data.start_date, data.start_time),
        timedelta(0),
    )
    shifted = EventInput(
        all_day=False,
        start_date=new_first.date(),
        start_time=new_first.time(),
        end_date=(new_first + duration).date(),
        end_time=(new_first + duration).time(),
        zone=zone_name,
    )
    return times_of(shifted, viewer=viewer, keep_blob=keep_blob, clock=clock)


def _update_whole(
    session: Session,
    mailbox_id: int,
    item: Item,
    detail: EventDetail,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    week_start: int,
    clock: str,
) -> WriteResult:
    prefill = detail.form
    series = series_of(item)
    dest = calendar_folder(session, mailbox_id, data.calendar_fid)
    if dest is None:
        return WriteResult("not-found", message="That calendar no longer exists.")
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    # What the attendees can see now, taken before anything changes (the phone's Change does the
    # same): a plain appointment too, since giving it invitees makes it a meeting.
    organizer_meeting, before = appointments.meeting_before_change(item)
    changes: dict[str, str | None] = {}
    columns: dict[str, object] = {}
    notes: tuple[str, ...] = ()
    times: TimeValues | None = None
    moved_times = _times_changed(data, prefill)
    if moved_times:
        if series is not None and detail.repeats:
            times = _series_times(detail, data, item, series.start, viewer=viewer, clock=clock)
        else:
            times = times_of(data, viewer=viewer, keep_blob=_stored(item, ZONE_KEY), clock=clock)
        notes = times.notes
        changes |= {
            START_KEY: times.start,
            END_KEY: times.end,
            ALL_DAY_KEY: "1" if data.all_day else "0",
            ZONE_KEY: times.zone_blob,
        }
    # Repeat: the stored pattern stays when the form still says what it said.
    stored_rule = _stored(item, RECURRENCE_KEY)
    new_rule_json = stored_rule
    prefill_repeat = prefill.repeat
    start_day = _first_day(data, times, item, series is not None)
    if data.repeat.kind == "keep" or data.repeat == prefill_repeat:
        if stored_rule and times is not None:
            old_day = _first_day(prefill, None, item, series is not None)
            new_rule_json = shifted_pattern(
                Recurrence.from_json(stored_rule), old_day, start_day
            ).to_json()
    else:
        zone = stored_zone(times.zone_blob if times else _stored(item, ZONE_KEY))
        rule = recurrence_of(
            data.repeat, start_day, week_start=week_start, zone=zone, all_day=data.all_day
        )
        new_rule_json = in_the_weeks_of(rule, stored_rule).to_json() if rule is not None else None
    if new_rule_json != stored_rule:
        changes[RECURRENCE_KEY] = new_rule_json
    exceptions_raw = _stored(item, EXCEPTIONS_KEY)
    if exceptions_raw is not None:
        carried = _carry_exceptions(item, stored_rule, new_rule_json, exceptions_raw, changes)
        if carried != exceptions_raw:
            changes[EXCEPTIONS_KEY] = carried
    if data.location != prefill.location:
        changes |= location_changes(data.location, _stored(item, LOCATION_KEY))
    if data.alert != prefill.alert:
        changes[REMINDER_KEY] = str(data.alert) if data.alert is not None else None
    if data.busy != prefill.busy:
        changes[BUSY_KEY] = str(data.busy)
    if data.title != prefill.title:
        columns["subject"] = data.title
    if data.notes != prefill.notes:
        columns["body"] = data.notes or None
        columns["native_body_type"] = BODY_PLAIN if data.notes else None
    moving = dest.fid != detail.fid
    guests = _others(mailbox, data.invitees)
    held = [r for r in item.recipients if r.recipient_type == RecipientType.TO]
    guests_changed = {g.email.strip().lower() for g in guests} != {
        (r.email_address or "").strip().lower() for r in held
    } - own_addresses(mailbox)
    if not changes and not columns and not moving and not guests_changed:
        return WriteResult("saved", item.mid, detail.fid)
    apply_changes(item, changes)
    update_item(session, item, **columns)
    if guests_changed:
        _set_guests(item, held, guests)
    if moving:
        move_item(session, item, dest, assign_new_mid=True)
    session.flush()
    if before is not None:
        told = set(before.attendees) | set(meeting_snapshot(item).attendees)
        told -= own_addresses(mailbox)
        mailed = appointments.tell_attendees_of_change(
            session, mailbox, item, organizer_meeting, before
        )
        if mailed and not data.send_update:
            session.rollback()
            forget_pending_sends(session)  # (the messages it recorded went with the rows)
            return _confirm(len(told), "update" if organizer_meeting else "invite")
    return WriteResult("saved", item.mid, dest.fid, notes=notes)


def _set_guests(item: Item, held: Sequence[Recipient], guests: Sequence[InviteeInput]) -> None:
    """The attendee rows after an edit of the guest list: a person who stays keeps their row (and
    so their answer), a new one starts with none; anything that is not an attendee stays."""
    by_address = {(row.email_address or "").strip().lower(): row for row in held}
    rows = [by_address.get(g.email.strip().lower()) or _attendee(g) for g in guests]
    item.recipients[:] = [
        *(r for r in item.recipients if r.recipient_type != RecipientType.TO),
        *rows,
    ]


def _first_day(data: EventInput, times: TimeValues | None, item: Item, repeating: bool) -> date:
    """The first day of the event (its series' first day when it repeats), the day a pattern
    that follows the event's own day is built for."""
    assert data.start_date is not None
    if repeating and times is None:
        start = parse_instant(calendar_prop(item, "StartTime"))
        if calendar_prop(item, "AllDayEvent") == "1":
            return start.date() if start else data.start_date
        zone = stored_zone(calendar_prop(item, "Timezone"))
        return local_wall(start, zone).date() if start else data.start_date
    if times is not None and not data.all_day:
        return local_wall(times.start_instant, stored_zone(times.zone_blob)).date()
    if times is not None:
        return times.start_instant.date()
    return data.start_date


def _carry_exceptions(
    item: Item,
    stored_rule: str | None,
    new_rule: str | None,
    exceptions_raw: str,
    changes: Mapping[str, str | None],
) -> str | None:
    """What an edit leaves of a series' per-occurrence edits: all of them for the same series,
    none when the pattern or the start moved, and the ones inside a new end when only the end did
    (the decision of the EAS Change path, ``same_series`` / ``surviving_exceptions``)."""
    new_start = changes.get(START_KEY, _stored(item, START_KEY))
    carried = carry_exceptions(
        stored_rule,
        new_rule,
        _stored(item, START_KEY),
        new_start,
        exceptions_raw,
        span_start=new_start,
        tz_blob=changes.get(ZONE_KEY, _stored(item, ZONE_KEY)),
        all_day=changes.get(ALL_DAY_KEY, _stored(item, ALL_DAY_KEY)) == "1",
        drop_without_pattern=True,
    )
    return exceptions_raw if carried is KEEP else carried


def _update_occurrence(
    session: Session,
    item: Item,
    detail: EventDetail,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    clock: str,
) -> WriteResult:
    """One occurrence of a series: an exception entry on the master, changed fields only."""
    prefill = detail.form
    series = series_of(item)
    original = parse_instant(data.occurrence)
    if series is None or original is None:
        return WriteResult("not-found", message="That occurrence no longer exists.")
    edits: dict[str, object] = {}
    notes: tuple[str, ...] = ()
    if data.title != prefill.title:
        edits["Subject"] = data.title
    if data.location != prefill.location:
        edits["Location"] = data.location
    if data.alert != prefill.alert:
        edits["Reminder"] = str(data.alert) if data.alert is not None else ""
    if data.busy != prefill.busy:
        edits["BusyStatus"] = str(data.busy)
    if data.notes != prefill.notes:
        edits["Body"] = {"Data": data.notes, "Type": BODY_PLAIN}
    if (data.start_date, data.start_time, data.end_date, data.end_time) != (
        prefill.start_date,
        prefill.start_time,
        prefill.end_date,
        prefill.end_time,
    ):
        shaped = EventInput(
            all_day=detail.all_day,
            start_date=data.start_date,
            start_time=None if detail.all_day else data.start_time,
            end_date=data.end_date,
            end_time=None if detail.all_day else data.end_time,
            zone=prefill.zone,
            start_instant=data.start_instant,
            end_instant=data.end_instant,
        )
        times = times_of(shaped, viewer=viewer, keep_blob=_stored(item, ZONE_KEY), clock=clock)
        edits["StartTime"], edits["EndTime"] = times.start, times.end
        notes = times.notes
    if not edits:
        return WriteResult("saved", item.mid, detail.fid)
    key = timefmt.strftime(original, "%Y%m%dT%H%M%SZ")
    exceptions: dict[str, object] = {k: dict(v) for k, v in load_exceptions(item).items()}
    written = appointments.write_occurrence_edit(
        session, item, key, edits, exceptions=exceptions, duration=series.duration
    )
    assert written is not None
    mailbox = session.get(Mailbox, item.mailbox_id)
    assert mailbox is not None
    # An organizer's recurring meeting tells its attendees about the one occurrence (a REQUEST
    # with a RECURRENCE-ID) when the edit changed something they can see.
    session.flush()
    if (
        appointments.notify_occurrence_edit(session, mailbox, item, written)
        and not data.send_update
    ):
        told = _told(mailbox, item)
        session.rollback()
        forget_pending_sends(session)
        return _confirm(told, "update")
    return WriteResult("saved", item.mid, detail.fid, notes=notes)


# --------------------------------------------------------------------------------------------
# Delete
# --------------------------------------------------------------------------------------------


def delete_event(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    *,
    change_number: int,
    scope: str,
    occurrence: str,
    viewer: ZoneInfo,
    send_update: bool = False,
) -> WriteResult:
    """Delete an event: into Deleted Items (a new id, like the phone and the Mac do), or one
    occurrence of a series as a ``Deleted`` exception on the master."""
    item = event_item(session, mailbox_id, mid)
    if item is None:
        return WriteResult("not-found", message="This event was deleted elsewhere.")
    if item.change_number != change_number:
        return WriteResult("conflict", mid=mid, message="This event changed somewhere else.")
    detail = event_detail(session, mailbox_id, user_id, mid, occurrence, viewer)
    if detail is None:
        return WriteResult("not-found", message="This event was deleted elsewhere.")
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    series = series_of(item)
    original = parse_instant(occurrence)
    if scope == "this":
        # "This event" names one real occurrence of a series; a request that names none (no key,
        # a key that does not parse, an event that does not repeat) deletes nothing -- it never
        # falls through to deleting the whole event.
        if series is None or original is None or not names_occurrence(series, original):
            return WriteResult("not-found", message="This event was deleted elsewhere.")
        key = timefmt.strftime(original, "%Y%m%dT%H%M%SZ")
        exceptions: dict[str, object] = {k: dict(v) for k, v in load_exceptions(item).items()}
        # The attendees get a CANCEL for this one occurrence; one that is already over is deleted
        # quietly, as the phone does.
        told = _told(mailbox, item)
        queued = appointments.delete_occurrence(
            session, mailbox, item, key, exceptions=exceptions, notify=True
        )
        if queued and not send_update:
            session.rollback()
            forget_pending_sends(session)
            return _confirm(told, "cancel")
        return WriteResult("saved", item.mid, detail.fid)
    # Decided once: the confirm below and the cancel after it read the same answer.
    cancelling = appointments.would_cancel(mailbox, item, unless_ended=True)
    if cancelling:
        # Deleting the organizer's meeting cancels it: the attendees get a CANCEL while the item
        # and its rows still exist, and it is stamped cancelled (a meeting never sent mails nobody).
        reaches = has_guests(mailbox, item) and not invitations_pending(item)
        if reaches and not send_update:
            return _confirm(_told(mailbox, item), "cancel")
    deleted = folder_by_role(session, mailbox_id, SpecialFolder.DELETED)
    appointments.delete_appointment(
        session,
        mailbox,
        item,
        cancel=cancelling,
        unless_ended=False,
        deleted_items=deleted,
        hard=False,
        trash_scope=None,
    )
    return WriteResult("saved", None, detail.fid)


# --------------------------------------------------------------------------------------------
# Drag: move and resize
# --------------------------------------------------------------------------------------------

#: The shortest an event can be resized to (one row of the 15-minute grid).
MIN_LENGTH = timedelta(minutes=15)


def reschedule(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    *,
    change_number: int,
    occurrence: str,
    viewer: ZoneInfo,
    week_start: int,
    clock: str = "12",
    send_update: bool = False,
    new_start: datetime | None = None,
    new_end: datetime | None = None,
) -> WriteResult:
    """Move an event (``new_start``) or change where it ends (``new_end``), as the drag does.

    The times are WALL CLOCK in the viewer's zone (what the grid shows). A move keeps the event's
    length in elapsed time, so it is the same length across a clock change; a resize keeps the
    start and is at least :data:`MIN_LENGTH`. An all-day event moves by the days (resizing it is
    refused). An occurrence of a series moves alone (an exception, as "This event" in the editor);
    anything else is the whole event. The write is :func:`update_event`'s, so the conflict check,
    the clock-change notes and the meeting mail (asked first) are the editor's."""
    detail = event_detail(session, mailbox_id, user_id, mid, occurrence, viewer)
    if detail is None:
        return WriteResult("not-found", message="This event was deleted elsewhere.")
    if (blocked := _blocked(detail)) is not None:
        return blocked
    data = replace(detail.form)
    assert data.start_date is not None and data.end_date is not None
    if detail.all_day:
        if new_start is None:
            return _refused("An all-day event cannot be resized.")
        days = timedelta(days=(new_start.date() - detail.start.date()).days)
        data.start_date, data.end_date = data.start_date + days, data.end_date + days
    else:
        if new_start is not None:
            start = new_start.replace(tzinfo=viewer).astimezone(UTC)
            end = start + (detail.end - detail.start)
        elif new_end is not None:
            start = detail.start
            end = max(new_end.replace(tzinfo=viewer).astimezone(UTC), start + MIN_LENGTH)
        else:
            return _refused("Say where the event goes.")
        year = start.astimezone(viewer).year
        zone = zone_for_form(data.zone, year)
        first, last = local_wall(start, zone), local_wall(end, zone)
        data.start_date, data.start_time = first.date(), first.time()
        data.end_date, data.end_time = last.date(), last.time()
        # the exact moments: an end in the repeated hour of the autumn change is not the wall time
        # (which would read as the first of the two) -- the event keeps its elapsed length
        data.start_instant, data.end_instant = start, end
    data.scope = "this" if detail.repeats and occurrence else "all"
    data.occurrence = detail.instance
    data.change_number = change_number
    data.send_update = send_update
    return update_event(
        session, mailbox_id, user_id, mid, data, viewer=viewer, week_start=week_start, clock=clock
    )


# --------------------------------------------------------------------------------------------
# What a form submission does (one transaction: validate, then write)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SaveOutcome:
    """A submitted editor: the field ``errors`` (nothing was written) or the write's ``result``."""

    result: WriteResult | None = None
    errors: dict[str, str] | None = None


def submit_new(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    week_start: int,
    clock: str,
) -> SaveOutcome:
    """The editor's Save for a new event."""
    fids = {info.fid for info in calendars_of(session, mailbox_id, user_id)}
    errors = data.validate(calendar_fids=fids)
    if errors:
        return SaveOutcome(errors=errors)
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    result = create_event(session, mailbox, data, viewer=viewer, week_start=week_start, clock=clock)
    return SaveOutcome(result=result)


#: What an edit of ONE occurrence cannot change (the stored exception has no place for it).
OCCURRENCE_REFUSES = {
    "all_day": "All Day",
    "zone": "Time Zone",
    "calendar": "Calendar",
    "invitees": "Invitees",
}


def _occurrence_errors(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    data: EventInput,
    viewer: ZoneInfo,
) -> dict[str, str]:
    """Field errors for the fields of a "This event" edit that an exception cannot hold -- All Day,
    Time Zone, Calendar and Invitees belong to the whole series, and saving would otherwise drop
    them without a word. Empty for anything that is not an edit of one occurrence."""
    detail = event_detail(session, mailbox_id, user_id, mid, data.occurrence, viewer)
    if detail is None or not detail.repeats:
        return {}
    prefill = detail.form
    changed = {
        "all_day": data.all_day != prefill.all_day,
        "zone": not data.all_day and data.zone != prefill.zone,
        "calendar": data.calendar_fid != prefill.calendar_fid,
        "invitees": {p.email.lower() for p in data.invitees}
        != {p.email.lower() for p in prefill.invitees},
    }
    return {
        field: f"{OCCURRENCE_REFUSES[field]} can only be changed for All events."
        for field, differs in changed.items()
        if differs
    }


def submit_edit(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    data: EventInput,
    *,
    viewer: ZoneInfo,
    week_start: int,
    clock: str,
) -> SaveOutcome:
    """The editor's Save for an existing event (the conflict check is ``update_event``'s)."""
    fids = {info.fid for info in calendars_of(session, mailbox_id, user_id)}
    errors = data.validate(calendar_fids=fids)
    if not errors and data.scope == "this":
        errors = _occurrence_errors(session, mailbox_id, user_id, mid, data, viewer)
    if errors:
        return SaveOutcome(errors=errors)
    result = update_event(
        session, mailbox_id, user_id, mid, data, viewer=viewer, week_start=week_start, clock=clock
    )
    return SaveOutcome(result=result)
