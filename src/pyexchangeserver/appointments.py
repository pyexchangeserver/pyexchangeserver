"""The shared write steps of a calendar item: a new appointment, a changed one.

The iPhone (EAS Sync Add/Change), the Mac (EWS CreateItem/UpdateItem) and the web editor each
parse their own wire or form into stored rows; what follows the rows is the same few calls on the
same shared pieces of :mod:`.meetings`, in an order that decides change numbers and which iMIP
goes out first. This module owns those calls:

* :func:`finish_new_appointment` -- the identity the server gives an appointment it has just
  stored (:func:`~.meetings.stamp_appointment`, [MS-ASCAL] 2.2.2.18/28/35/36/46), its missing
  times (:func:`~.meetings.ensure_times`, [MS-OXOCAL] 2.2.1.5), and the organizer's meeting when it
  lists guests (:func:`~.meetings.make_meeting`, or :func:`~.meetings.mark_meeting` for a meeting
  saved without a send, [MS-OXWSMTGS] ``SendToNone``);
* :func:`meeting_before_change` and :func:`tell_attendees_of_change` -- what the attendees can see
  before a whole-event edit, and the update (or the first invitation of a plain appointment that
  gained guests) mailed after it;
* :func:`write_occurrence_edit` and :func:`notify_occurrence_edit` -- ONE occurrence of a series
  edited: its exception stored on the master, then the attendees told (two calls, so the iPhone
  can look at what it holds in between); :func:`delete_occurrence` -- one occurrence deleted;
* :func:`would_cancel` and :func:`delete_appointment` -- a whole appointment deleted: the meeting
  cancelled while its rows still exist, then the item moved to Deleted Items or removed.

What stays in each front-end: parsing into the create arguments and the edits, all validation,
the EAS ClientId dedupe, ghosting and all-day settling, the echo to the device, the EWS extended
properties and its own fan-out ([MS-OXWSMTGS] ``SendMeetingInvitationsOrCancellations``), the
web's lock, conflict and confirm-before-mailing checks. Each front-end passes its own base map of
the stored exceptions (what it keeps of the OTHER occurrences' records differs) and
its own ``instance_id`` spelling (used exactly as given). This module imports only
:mod:`.meetings`, :mod:`.occurrences`, :mod:`.itemactions` and :mod:`.store`: never the ``eas``,
``ews`` or ``web`` packages.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy.orm import Session

from . import itemactions
from .content.recurrence import parse_instant
from .meetings import (
    EXCEPTIONS_KEY,
    MeetingSnapshot,
    cancel_meeting,
    ensure_times,
    is_plain_appointment,
    live_organizer_meeting,
    make_meeting,
    mark_meeting,
    meeting_has_ended,
    meeting_snapshot,
    notify_meeting_change,
    notify_occurrence_cancel,
    notify_occurrence_change,
    occurrence_has_ended,
    promote_to_meeting,
    stamp_appointment,
)
from .occurrences import complete_entry_times
from .store import Folder, Item, Mailbox, RecipientType, delete_item, move_item, touch_item
from .store.properties import apply_property_changes


def finish_new_appointment(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    *,
    stamp: bool,
    invite: Literal["send", "save", "none"],
    save_copy: bool = False,
    stamp_mailbox: Mailbox | None = None,
) -> bool:
    """What follows the rows of a NEW appointment; whether its meeting request was queued.

    In this order: the identity (``stamp``: the iPhone below protocol 16.0 owns its own, so it
    asks for none; ``stamp_mailbox`` is whose owner it names, ``mailbox`` unless given -- the Mac
    stamps the folder's mailbox and mails from the signed-in one), the times a client left out
    (a no-op for the iPhone, which settled them already), a flush, and then, when the item lists
    a guest (any TO row; the caller has already stored them):

    * ``"send"`` -- the organizer's meeting, the REQUEST queued (``save_copy`` also files it in
      Sent Items), and a second flush;
    * ``"save"`` -- the organizer's meeting saved, not sent (``_invited "0"``, mails nobody);
    * ``"none"`` -- the rows stay as they are, nobody is mailed (the iPhone below 16.0).

    The caller wrote the item with :func:`~.store.create_item` (one change number); nothing here
    touches it again.
    """
    if stamp:
        stamp_appointment(item, mailbox if stamp_mailbox is None else stamp_mailbox)
    ensure_times(item)
    session.flush()
    if invite == "none" or not any(r.recipient_type == RecipientType.TO for r in item.recipients):
        return False
    if invite == "save":
        mark_meeting(item, mailbox)
        session.flush()
        return False
    make_meeting(session, mailbox, item, save_copy=save_copy)
    session.flush()
    return True


def meeting_before_change(item: Item) -> tuple[bool, MeetingSnapshot | None]:
    """``(organizer_meeting, snapshot)`` to take BEFORE a whole-event edit changes anything.

    ``organizer_meeting``: a meeting this mailbox organizes and has not cancelled
    (:func:`~.meetings.live_organizer_meeting`). ``snapshot``: what its attendees can see now
    (:func:`~.meetings.meeting_snapshot`), taken only for such a meeting and for a plain
    appointment (which becomes a meeting if the edit gives it guests); ``None`` for an attendee's
    copy or a cancelled meeting, which are never mailed about.
    """
    organizer_meeting = live_organizer_meeting(item)
    before = meeting_snapshot(item) if organizer_meeting or is_plain_appointment(item) else None
    return organizer_meeting, before


def tell_attendees_of_change(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    organizer_meeting: bool,
    before: MeetingSnapshot,
) -> bool:
    """Mail what a whole-event edit changed; whether any mail was queued.

    An organizer's meeting sends its update (:func:`~.meetings.notify_meeting_change`: nothing
    when nobody can see a difference, the answers restarted when it moved); a plain appointment
    that gained guests becomes the organizer's meeting and invites them
    (:func:`~.meetings.promote_to_meeting`). The caller flushed the edit first.
    """
    if organizer_meeting:
        return notify_meeting_change(session, mailbox, item, before)
    return promote_to_meeting(session, mailbox, item, before)


@dataclass(frozen=True, slots=True)
class OccurrenceWrite:
    """What :func:`write_occurrence_edit` stored: the occurrence's ``instance_id`` as given, the
    record it had before (``previous``: ``None`` when it had none, a deep copy) and the record it
    has now (``entry``). :func:`notify_occurrence_edit` takes it to say what changed."""

    instance_id: str
    previous: dict[str, object] | None
    entry: dict[str, object]


def _stored_entry(exceptions: Mapping[str, Any], instance_id: str) -> dict[str, Any] | None:
    """The record stored for one occurrence, or None when there is none or it is not an object
    (a damaged record reads as absent on every front-end)."""
    record = exceptions.get(instance_id)
    return record if isinstance(record, dict) else None


def _store_exceptions(session: Session, item: Item, exceptions: Mapping[str, object]) -> None:
    apply_property_changes(item, {EXCEPTIONS_KEY: json.dumps(exceptions)})
    touch_item(session, item)


def write_occurrence_edit(
    session: Session,
    item: Item,
    instance_id: str,
    edits: Mapping[str, object],
    *,
    exceptions: dict[str, Any],
    duration: timedelta | None,
    resurrect: bool = False,
    write_when_empty: bool = False,
    settle: Callable[[dict[str, object]], object] | None = None,
) -> OccurrenceWrite | None:
    """Store ``edits`` as the exception of ONE occurrence on the master (the master's own fields
    untouched, [MS-ASCAL] 2.2.2.23); the OccurrenceWrite, or None when there was nothing to write.

    ``exceptions`` is the caller's base map of the stored records (the iPhone's keeps a record it
    cannot read, the Mac's and the web's drop it); it is updated in place. ``instance_id`` is
    the key exactly as the caller spells it. The occurrence's new record is its stored one
    (an object, else none) with ``edits`` laid over it, in the order the caller built them.

    * ``resurrect`` -- an edit supersedes an earlier delete of that occurrence (the iPhone); the
      Mac and the web never reach a deleted occurrence, so they leave the flag alone;
    * ``duration`` -- an edit that moved only one end names the other too
      (:func:`~.occurrences.complete_entry_times`, the Mac and the web: the occurrence keeps its
      length, or its start); ``None`` for the iPhone, whose edits carry both;
    * ``settle`` -- the caller's last word on the record (the iPhone's all-day dates), called with
      the record before it is stored;
    * ``write_when_empty`` -- no ``edits`` still stores the record and bumps the change number
      (the iPhone's Change); otherwise nothing is written (the Mac, the web).

    In this order: the record, ``exceptions`` written to the item, the change number bumped. The
    attendees are told by :func:`notify_occurrence_edit`.
    """
    if not edits and not write_when_empty:
        return None
    stored = _stored_entry(exceptions, instance_id)
    previous = copy.deepcopy(stored)
    entry: dict[str, object] = copy.deepcopy(stored) if stored is not None else {}
    if resurrect:
        entry.pop("Deleted", None)
    entry.update(edits)
    if duration is not None:
        original = parse_instant(instance_id)
        if original is not None:
            complete_entry_times(entry, original, duration, previous=stored, edits=edits)
    if settle is not None:
        settle(entry)
    exceptions[instance_id] = entry
    _store_exceptions(session, item, exceptions)
    return OccurrenceWrite(instance_id, previous, entry)


def notify_occurrence_edit(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    written: OccurrenceWrite,
    *,
    device_id: int | None = None,
) -> bool:
    """Tell an organizer meeting's attendees about the one occurrence just written (a REQUEST with
    a RECURRENCE-ID) when the edit changed something they can see
    (:func:`~.meetings.notify_occurrence_change`; an alarm or BusyStatus edit mails nothing);
    whether mail was queued."""
    return notify_occurrence_change(
        session,
        mailbox,
        item,
        written.instance_id,
        written.previous,
        written.entry,
        device_id=device_id,
    )


def delete_occurrence(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    instance_id: str,
    *,
    exceptions: dict[str, Any],
    notify: bool,
    save_copy: bool = False,
    device_id: int | None = None,
) -> bool:
    """Take ONE occurrence out of a series (``{"Deleted": true}``, the master stays); whether a
    CANCEL for it was queued ([MS-ASCMD] 2.2.3.87.2, [MS-OXWSMTGS] DeleteItem).

    ``exceptions`` and ``instance_id`` are the caller's, as for :func:`write_occurrence_edit`.
    With ``notify`` an organizer's meeting tells its attendees (REQUEST/CANCEL with
    RECURRENCE-ID, at the time they hold if the occurrence was moved), unless the occurrence is
    already over, which is housekeeping, not news (:func:`~.meetings.occurrence_has_ended`).
    ``save_copy`` also files the cancellation in Sent Items. In this order: the record written,
    the change number bumped, the CANCEL queued.
    """
    previous = copy.deepcopy(_stored_entry(exceptions, instance_id))
    exceptions[instance_id] = {"Deleted": True}
    _store_exceptions(session, item, exceptions)
    if notify and not occurrence_has_ended(item, instance_id, previous):
        return notify_occurrence_cancel(
            session, mailbox, item, instance_id, previous, device_id=device_id, save_copy=save_copy
        )
    return False


def would_cancel(mailbox: Mailbox, item: Item, *, unless_ended: bool) -> bool:
    """Whether deleting ``item`` cancels a meeting its attendees hold: the organizer's meeting,
    not already cancelled (:func:`~.meetings.live_organizer_meeting`) and, with ``unless_ended``,
    not already over (:func:`~.meetings.meeting_has_ended`: deleting last week's meeting is
    housekeeping, not news; the iPhone and the web say so, the Mac leaves that to its client).
    ``mailbox`` is whose calendar it is (every rule here reads the item's own rows)."""
    del mailbox
    if not live_organizer_meeting(item):
        return False
    return not (unless_ended and meeting_has_ended(item))


def delete_appointment(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    *,
    cancel: bool,
    unless_ended: bool,
    save_copy: bool = False,
    deleted_items: Folder | None,
    hard: bool,
    trash_scope: Literal["subtree", "folder"] | None,
) -> None:
    """Delete a whole appointment: cancel its meeting first, then move or remove it.

    With ``cancel`` and :func:`would_cancel`, the CANCEL is queued and the item stamped cancelled
    (:func:`~.meetings.cancel_meeting`; ``save_copy`` files it in Sent Items) while the item and
    its rows still exist, so a soft-deleted meeting sits in Deleted Items as cancelled. Then the
    item goes: removed for good when ``hard`` or when there is no ``deleted_items`` folder,
    otherwise into it with a NEW mid. ``trash_scope`` says what "already in Deleted Items" means
    (:func:`~.itemactions.soft_delete`: ``"folder"`` the iPhone, ``"subtree"``); ``None`` is the
    web's, which moves it whatever folder it is in.
    """
    if cancel and would_cancel(mailbox, item, unless_ended=unless_ended):
        cancel_meeting(session, mailbox, item, save_copy=save_copy)
    if hard or deleted_items is None:
        delete_item(session, item)
    elif trash_scope is None:
        move_item(session, item, deleted_items, assign_new_mid=True)
    else:
        itemactions.soft_delete(session, item, trash_scope=trash_scope, deleted_items=deleted_items)
