"""UpdateItem ([MS-OXWSCORE] §3.1.4.9) — apply field-level changes to items.

Three ItemChangeDescription kinds are honored: t:SetItemField (replace),
t:DeleteItemField (clear), and t:AppendToItemField (concatenate). The
promoted-column allow-list macOS Mail actually writes — message:IsRead (the
read flag), item:Subject, item:Body — maps onto store columns; the per-class
Contact/Task/CalendarItem field paths map through the write tables of
:mod:`..fieldmaps` onto stored EAS property-bag keys, including
t:IndexedFieldURI for the contact dictionaries (emails/addresses/phones) and
the structured calendar:Recurrence and the calendar time-zone elements
(calendar:MeetingTimeZone / StartTimeZone / EndTimeZone / StartTimeZoneId /
EndTimeZoneId, parsed by :mod:`..timezones` into the item's one stored TimeZone blob;
a zone-less calendar:Start/End is read in the request's t:TimeZoneContext zone, or the
zone set by the same change). t:AppendToItemField appends to item:Body
(the only append target the [MS-OXWSCORE] update-success cases exercise, and
the one property whose append is well-defined across every item class). A
t:ExtendedFieldURI directive (a MAPI named/tagged property) is honored too: a
SetItemField stores the value under the path URI's identity and a
DeleteItemField removes it, so an edit bundling an extended property with
ordinary fields applies atomically instead of poisoning the whole ItemChange. The one exception is
PidTagEntryId (0x0FFF, Binary), which the server computes (:mod:`..computed_properties`): writing
or deleting it is read-only, so it fails the ItemChange with ErrorInvalidPropertySet like any other
read-only property.
A change addressed to ONE occurrence of a recurring appointment (t:OccurrenceItemId, or an
occurrence's ItemId) is validated the same way but written as an exception on the master -- the
shape EAS stores -- see :mod:`..occurrences`.
A calendar:RequiredAttendees / OptionalAttendees / Resources set replaces ONE attendee list
(a delete empties it); an attendee who stays keeps the answer the organizer's copy holds, a new
one starts unanswered. A FieldURI that is not a property of the item (unknown, another class's, or
read-only: :mod:`..fielduris`) -- or a malformed update -- fails that ItemChange with
ErrorInvalidPropertySet rather than faulting the request; a valid, writable property of a
Contact/Task/CalendarItem/note the server does not model is skipped (and logged) while the rest of
the change applies, so one field macOS sends that has no mapping cannot cost the edit everything
else it carried. On a Message each field IS the change (a draft's recipients, importance ...), so
one the server cannot store (item:Culture, the reminder fields ...) fails the ItemChange with
ErrorInvalidPropertySet: never a Success that changed nothing. A Message writes To / Cc / Bcc /
ReplyTo / From (Set, Append, Delete), Importance, Sensitivity, InReplyTo, References and the
receipt / response requests, through :data:`..fieldmaps.MESSAGE_WRITE_URIS` and
:data:`..fieldmaps.MESSAGE_RECIPIENT_URIS`; the receipt requests of an already sent message are
ErrorInvalidPropertyUpdateSentMessage. An edited draft's MIME is recomposed from its rows in the
same change (:func:`pyexchangeserver.compose.refresh_mime`). A change description
whose typed item lists more than one property fails with ErrorIncorrectUpdatePropertyCount
([MS-OXWSCDATA] 2.2.5.24). Two deliberate
extended-property loosenesses: an invalid PathToExtendedFieldType attribute
combination answers with the same ErrorInvalidPropertySet (not CreateItem's
ErrorInvalidExtendedProperty — no enabled case pins UpdateItem's code, and a
second error channel is not worth it), and the inner t:ExtendedProperty's own
ExtendedFieldURI is not cross-validated against the path URI (the path URI
supplies the store key). ConflictResolution
picks how the ItemId's ChangeKey is judged (:func:`..folders.change_key_conflicts`): NeverOverwrite
and AutoResolve (the store keeps no per-property versions, so there is nothing to resolve with) keep
the strict owner rule -- a stale or absent key is ErrorIrresolvableConflict -- and an explicit
AlwaysOverwrite writes whatever the key says ([MS-OXWSCORE] ConflictResolutionType).
MessageDisposition SendOnly / SendAndSaveCopy send the updated message
(:func:`_send_updated_message`, :mod:`.sending`); SaveOnly (or absent) keeps the change.

All fields of one ItemChange are applied atomically: the whole change set is
computed (and validated) before anything is written, property rows go through
the same bag mechanism the EAS data classes use
(:func:`..fieldmaps.apply_property_changes`), and one
:func:`pyexchangeserver.store.update_item` call bumps a single ChangeKey
covering the whole change.

When the SendMeetingInvitationsOrCancellations attribute asks for a send and
the changed item is a live meeting its owner organizes, the updated iMIP
REQUEST is re-queued after the change applies ([MS-OXWSMTGS] §3.1.4.9). WHO it goes to is the
attribute's value ([MS-OXWSMTGS] §2.2.5.3 CalendarItemUpdateOperationType, see :class:`_Send`):

* SendOnlyToAll / SendToAllAndSaveCopy: "the meeting update is sent to all attendees". An
  attendee the change REMOVED is not left with a stale meeting: they get a CANCEL of their own
  (naming just them). A change that MOVES the meeting (start, end, all-day, recurrence, or a
  recurring series' zone) sends every attendee back to "not responded" on the organizer's copy
  with that re-send; any other change keeps the answers. SendToAllAndSaveCopy also files the
  REQUEST in the organizer's Sent Items ("a copy of the updated meeting request is saved in the
  Sent Items folder"), as CreateItem does.
* SendOnlyToChanged / SendToChangedAndSaveCopy: "the meeting update is sent only to attendees
  that were added and/or deleted because of the update" (SendToChangedAndSaveCopy: "to all
  attendees that were added and/or deleted as a result of the update, and a copy of the updated
  meeting request is saved in the Sent Items folder"). We read that for a change to the GUEST
  LIST. When only the guest list changed, the attendees ADDED get the REQUEST (the whole
  meeting, ATTENDEE list included), the ones REMOVED a CANCEL, and an attendee who stays gets
  NOTHING and keeps their answer. When the MEETING itself changed (start, end, all-day, title,
  place, notes, recurrence, a series' zone) the update is for everyone -- the spec text names who
  is *added or deleted*, not who may be left on the old time -- so it is sent exactly as
  send-to-all (everyone the REQUEST, the removed a CANCEL, answers restarted if it moved).
  Rationale: which value macOS sends for a reschedule is unproven, and leaving the attendees who
  stay on the old time is silent data loss where mailing them is only noise. An update that
  changes neither mails nobody and leaves SEQUENCE alone. (This is our reading; it is not
  verified against what Exchange does.)

A personal appointment that GAINS attendees under any send becomes the owner's meeting, as on
the EAS side (every attendee is "added"); without a send it keeps the guests it is given, a
meeting not sent yet (the same as CreateItem's SendToNone) -- and a later send value invites all
of them. Other non-meeting items are unaffected.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from xml.etree.ElementTree import Element

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ... import contactfields, outgoing, replystate, scheduledsend
from ...accesslog import sanitize
from ...compose import (
    MIME_COLUMNS,
    MIME_PROPERTY_KEYS,
    body_preview,
    is_unsent_note,
    refresh_mime,
    refreshes_mime,
)
from ...content import allday
from ...content.calzone import CalendarZone, zone_from_blob
from ...content.recurrence import Recurrence, in_the_weeks_of, parse_instant
from ...eas.dataclasses.calendar import EXCEPTIONS_KEY, RECURRENCE_KEY
from ...eas.dataclasses.email import FLAG_KEY
from ...meetings import (
    MeetingSnapshot,
    bump_sequence,
    enqueue_invite,
    has_guests,
    invitations_pending,
    is_organizer_meeting,
    is_plain_appointment,
    live_organizer_meeting,
    make_meeting,
    mark_meeting,
    meeting_fields_changed,
    meeting_moved,
    meeting_snapshot,
    own_addresses,
    promote_to_meeting,
    restart_responses,
    settle_unsent_meeting,
)
from ...occurrences import KEEP, carry_exceptions
from ...slotsteps import Steps, run_blocking
from ...smtp.submission import large_message_slot
from ...store import Item, Recipient, RecipientType, update_item
from ...store.blobstore import Mime, as_stored
from ...taskstate import advance_on_completion
from .. import fieldmaps, fielduris, timezones
from ..access import Right
from ..computed_properties import (
    MF_READ,
    is_entry_id_uri,
    is_message_flags_uri,
    parse_message_flags,
)
from ..extended_property import parse_field_uri, read_value, store_key, tag_number
from ..fieldmaps import _CONTACTS
from ..folders import change_key_conflicts
from ..messagefields import (
    InvalidRecipientsError,
    mailbox_rows,
    set_recipients,
    single_mailbox_row,
)
from ..occurrences import (
    NOT_FOUND,
    Reference,
    edit_occurrence,
    edit_window_error,
    entry_edits,
    notes_of,
    references,
    resolve,
)
from ..serializers import MSG_MODIFIED, is_message_class, serialize_item
from ..soap import first_child, local_name, operation_response, response_message
from . import draftplan
from .base import EwsContext, EwsReadContext, Preparer, operation
from .deferral import refusal_code
from .sending import SendRefusedError, resolve_saved_folder, send_stored_item_steps

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Send:
    """What one CalendarItemUpdateOperationType value asks UpdateItem to send.

    ``changed_only``: the value limits the send to the attendees the update ADDED (REQUEST) or
    REMOVED (CANCEL) -- [MS-OXWSMTGS] §2.2.5.3, SendOnlyToChanged: "the meeting update is sent
    only to attendees that were added and/or deleted because of the update" -- but only for an
    update of the guest list: when the meeting itself changed too, everyone is told as for
    send-to-all (see the module docstring for why). Not ``changed_only``: every attendee gets the
    REQUEST ("the meeting update is sent to all attendees"). ``save_copy``: a copy of the updated
    REQUEST is filed in the organizer's Sent Items ("a copy of the updated meeting request is
    saved in the Sent Items folder").
    """

    changed_only: bool
    save_copy: bool


#: CalendarItemUpdateOperationType values that queue a send ([MS-OXWSMTGS]
#: §2.2.5.3); SendToNone (or absent) keeps UpdateItem silent.
_SENDS: dict[str, _Send] = {
    "SendOnlyToAll": _Send(changed_only=False, save_copy=False),
    # R6401: SendToAllAndSaveCopy files a Sent Items copy of the update, as CreateItem does.
    "SendToAllAndSaveCopy": _Send(changed_only=False, save_copy=True),
    "SendOnlyToChanged": _Send(changed_only=True, save_copy=False),
    "SendToChangedAndSaveCopy": _Send(changed_only=True, save_copy=True),
}

#: ``Item.native_body_type`` values (see :class:`pyexchangeserver.store.models.Item`).
_NATIVE_BODY_PLAIN = 1
_NATIVE_BODY_HTML = 2

#: The MessageDisposition values that send the updated message ([MS-OXWSMSG] 2.2.5.1); SaveOnly (or
#: absent) just keeps the change.
_SENDING_DISPOSITIONS = frozenset({"SendOnly", "SendAndSaveCopy"})
_DISPOSITIONS = _SENDING_DISPOSITIONS | {"SaveOnly"}

#: The structured calendar field UpdateItem maps outside the scalar tables.
_RECURRENCE_URI = "calendar:Recurrence"
_TASK_RECURRENCE_URI = "task:Recurrence"

#: ``Recipient.attendee_type`` of the three attendee lists, and the FieldURI of each.
_REQUIRED, _OPTIONAL, _RESOURCE = 1, 2, 3
_ATTENDEE_URI_BY_LIST = {kind: uri for uri, kind in fieldmaps.CALENDAR_ATTENDEE_URIS.items()}

#: Stored contact name keys (fieldmaps ``_CONTACTS`` prefix): the R879-safe
#: DisplayName-write synthesis below (see ``_apply_item_change``) checks these
#: are all empty/absent in the merged post-update state before adding a
#: synthesized FirstName.
_CONTACT_FIRST_NAME_KEY = f"{_CONTACTS}:FirstName"
_CONTACT_LAST_NAME_KEY = f"{_CONTACTS}:LastName"
_CONTACT_COMPANY_NAME_KEY = f"{_CONTACTS}:CompanyName"
_CONTACT_NAME_KEYS = (_CONTACT_FIRST_NAME_KEY, _CONTACT_LAST_NAME_KEY, _CONTACT_COMPANY_NAME_KEY)

#: FieldURI -> the cleared column values for t:DeleteItemField.
_DELETE_DEFAULTS: dict[str, dict[str, object]] = {
    "item:Subject": {"subject": ""},
    "item:Body": {"body": None, "native_body_type": None},
    "message:IsRead": {"is_read": False},
}

#: (column changes, property-bag changes); a property value of None removes it.
_Changes = tuple[dict[str, object], dict[str, str | None]]

#: ... and the attendee lists a change replaces (type -> its new rows; an empty list empties it).
_AttendeeLists = dict[int, list[Recipient]]

#: ... and the message recipient lists a change writes: kind -> (its rows, whether they are ADDED to
#: the list a t:AppendToItemField) -- or replace it, which an empty list does to empty it.
_RecipientEdits = dict[RecipientType, tuple[list[Recipient], bool]]


@dataclass(frozen=True, slots=True)
class _UpdateZones:
    """The calendar zones in play for one ItemChange (all None for a non-appointment)."""

    #: The item's stored zone.
    stored: CalendarZone | None = None
    #: The zone set by a zone SetItemField in this change (start side preferred).
    new: CalendarZone | None = None
    #: The request's t:TimeZoneContext zone.
    context: CalendarZone | None = None

    @property
    def naive(self) -> CalendarZone | None:
        """The zone a zone-less calendar:Start/End in this change is local to."""
        return self.context or self.new

    @property
    def recurrence(self) -> CalendarZone | None:
        """The zone an EndDateRecurrence's EndDate is local to."""
        return self.new or self.stored or self.context


class _FieldError(Exception):
    """A directive the item's write tables cannot apply.

    The raise sites carry no detail; :func:`_changes_for` stamps :attr:`directive` (the
    t:SetItemField/t:DeleteItemField/t:AppendToItemField being processed) on the way out so the
    outcome can be logged with the offending field named. :attr:`reason` says why, when the raise
    site knows (``read_only`` / ``wrong_class`` / ``unknown_field``).
    """

    directive: Element | None = None
    reason: str | None = None


class _UnsupportedFieldError(_FieldError):
    """An update names something that is not a property of the item (a FieldURI outside the
    schema, another class's, a read-only one), or is malformed: the whole ItemChange fails."""


class _CodedFieldError(_UnsupportedFieldError):
    """A directive refused with a response code of its own rather than ErrorInvalidPropertySet:
    ``ErrorInvalidPropertyUpdateSentMessage`` (a property a sent message cannot change) or
    ``ErrorInvalidRecipients`` (a t:Mailbox that names no usable address)."""

    code = "ErrorInvalidPropertySet"


def _recurrence_refused(exc: fieldmaps.InvalidRecurrenceError) -> _CodedFieldError:
    """The refusal of a recurrence that cannot be one: its own response code, the whole change
    failed (a coerced pattern would store a different series than the client asked for)."""
    error = _CodedFieldError()
    error.code = exc.code
    return error


class _IncorrectPropertyCountError(_UnsupportedFieldError):
    """A change description that lists more than one property to update ([MS-OXWSCDATA] 2.2.5.24
    ErrorIncorrectUpdatePropertyCount: "each change description in an UpdateItem ... MUST list only
    one property to be updated")."""


class _UnmodelledFieldError(_FieldError):
    """An update names a real, writable property the server has no stored form for: that
    directive is skipped (and logged); the rest of the change applies."""


_REJECT_REASON = {
    "read_only": "read_only",
    "other_class": "wrong_class",
    "unknown": "unknown_field",
}


def _is_message_table(message_class: str) -> bool:
    """Whether the class is written through the Message table (a mail note, a meeting message)."""
    return fieldmaps.write_uris_for_class(message_class) is None and is_message_class(message_class)


def _unmapped(field_uri: str, message_class: str, *, indexed: bool = False) -> _FieldError:
    """The error for a FieldURI the item's write tables have no row for.

    A writable property of the class the server does not model (:func:`..fielduris.classify`) is
    skipped -- the rest of the change applies -- for the PIM classes, where one client save carries
    dozens of fields and one without a stored form must not cost the user every other edit. On a
    Message each field IS the change ([MS-OXWSCORE] 3.1.4.9: a draft's recipients, importance ...),
    so one the server cannot store is refused (ErrorInvalidPropertySet), never answered with a
    Success that changed nothing. Anything else is rejected.
    """
    kind = fielduris.classify(field_uri, message_class, indexed=indexed)
    if kind == "writable" and not _is_message_table(message_class):
        return _UnmodelledFieldError()
    error = _UnsupportedFieldError()
    error.reason = "unmodelled" if kind == "writable" else _REJECT_REASON[kind]
    return error


#: ExtendedFieldURI attributes worth naming in a rejection log, in display order.
_EXTENDED_URI_ATTRIBUTES = (
    "DistinguishedPropertySetId",
    "PropertySetId",
    "PropertyName",
    "PropertyId",
    "PropertyTag",
    "PropertyType",
)


def _describe_field(directive: Element) -> str:
    """The FieldURI a directive addresses, for the rejected-field WARNING.

    Names the path only -- never a value from the request body.
    """
    indexed = first_child(directive, "IndexedFieldURI")
    if indexed is not None:
        return f"{indexed.get('FieldURI', '')}[{indexed.get('FieldIndex', '')}]"
    ext = first_child(directive, "ExtendedFieldURI")
    if ext is not None:
        attributes = ",".join(
            f"{name}={ext.get(name)}" for name in _EXTENDED_URI_ATTRIBUTES if ext.get(name)
        )
        return f"ExtendedFieldURI({attributes})"
    node = first_child(directive, "FieldURI")
    return node.get("FieldURI", "") if node is not None else ""


def _log_rejected_field(message_class: str, exc: _UnsupportedFieldError) -> None:
    """WARNING naming the op, item class and offending field of an UpdateItem
    ErrorInvalidPropertySet -- the evidence for what clients write that the write
    tables do not map. Every wire-sourced part goes through :func:`sanitize`."""
    directive = exc.directive
    field = _describe_field(directive) if directive is not None else None
    if field == "distributionlist:Members":
        return  # already announced by the dedicated deferral tripwire in _property_set_changes
    cause = exc.__cause__
    if isinstance(cause, fieldmaps.InvalidFieldValueError):
        reason = "invalid_value"
    else:
        reason = exc.reason or "unmapped"
    logger.warning(
        "EWS UpdateItem rejected field (ErrorInvalidPropertySet): "
        "op=UpdateItem class=%s directive=%s field=%s reason=%s",
        sanitize(message_class),
        sanitize(local_name(directive.tag) if directive is not None else None),
        sanitize(field, 120),
        reason,
    )


def _log_skipped_field(message_class: str, exc: _UnmodelledFieldError) -> None:
    """WARNING for a valid, writable property the server has no stored form for: the change is
    applied without it and answers Success. Same fields as the rejection line (the evidence of
    what real clients write that is still unmapped), same sanitising."""
    directive = exc.directive
    logger.warning(
        "EWS UpdateItem skipped unmodelled field (rest of the change applied): "
        "op=UpdateItem class=%s directive=%s field=%s reason=unmodelled",
        sanitize(message_class),
        sanitize(local_name(directive.tag) if directive is not None else None),
        sanitize(_describe_field(directive) if directive is not None else None, 120),
    )


def _field_uri(directive: Element) -> str:
    node = first_child(directive, "FieldURI")
    if node is None:
        raise _UnsupportedFieldError
    return node.get("FieldURI", "")


def _typed_element(directive: Element) -> Element:
    """A SetItemField's typed item element (t:Message/t:Contact/t:Task/...).

    It is the directive child that is not the path element (t:FieldURI or
    t:IndexedFieldURI).
    """
    typed = next(
        (child for child in directive if not local_name(child.tag).endswith("FieldURI")), None
    )
    if typed is None:
        raise _UnsupportedFieldError
    return typed


def _require_one_property(directive: Element) -> None:
    """Raise :class:`_IncorrectPropertyCountError` when a change description's typed item element
    (t:Message/t:Contact/...) lists more than one property."""
    typed = next(
        (child for child in directive if not local_name(child.tag).endswith("FieldURI")), None
    )
    if typed is not None and len(typed) > 1:
        raise _IncorrectPropertyCountError


def _value_element(directive: Element, field_uri: str) -> Element:
    """The value inside a SetItemField's typed item element.

    The value is the typed element's child whose local name matches the
    FieldURI's local part.
    """
    value = first_child(_typed_element(directive), field_uri.rsplit(":", 1)[-1])
    if value is None:
        raise _UnsupportedFieldError
    return value


def _column_set_changes(directive: Element, field_uri: str) -> dict[str, object] | None:
    """Column changes when the FieldURI is a promoted-column field, else None."""
    if field_uri == "item:Subject":
        return {"subject": _value_element(directive, field_uri).text or ""}
    if field_uri == "item:Body":
        value = _value_element(directive, field_uri)
        native = _NATIVE_BODY_HTML if value.get("BodyType") == "HTML" else _NATIVE_BODY_PLAIN
        return {"body": value.text or "", "native_body_type": native}
    if field_uri == "message:IsRead":
        text = (_value_element(directive, field_uri).text or "").strip()
        return {"is_read": text in ("true", "1")}
    return None


def _native_body_of(columns: dict[str, object], item: Item) -> int | None:
    """The native body type the item has once ``columns`` are applied."""
    native = columns.get("native_body_type", item.native_body_type)
    return native if isinstance(native, int) else None


def _write_table(message_class: str) -> dict[str, fieldmaps.WriteMap] | None:
    """The FieldURI write table of an item class: the PIM classes' own, else (a mail message,
    meeting messages ...) the few stored fields a Message has beside its promoted columns."""
    table = fieldmaps.write_uris_for_class(message_class)
    if table is None and is_message_class(message_class):
        return fieldmaps.MESSAGE_WRITE_URIS
    return table


def _property_set_changes(
    directive: Element, field_uri: str, message_class: str, zones: _UpdateZones
) -> dict[str, str | None]:
    """Property-bag changes for a class-mapped t:SetItemField."""
    if field_uri == "distributionlist:Members":
        # Log-only tripwire (static text, nothing forgeable): the URI itself is
        # dlist-scoped. A deferred feature, not a field to skip: it keeps answering
        # ErrorInvalidPropertySet (no IPM.DistList write table), as before.
        logger.warning(
            "DistributionList update carries distributionlist:Members — rejected "
            "unmapped (ErrorInvalidPropertySet); dlist deferral trigger fired"
        )
        raise _UnsupportedFieldError
    table = _write_table(message_class)
    if table is None:
        raise _unmapped(field_uri, message_class)
    if field_uri == _RECURRENCE_URI and table is fieldmaps.CALENDAR_WRITE_URIS:
        try:
            rec = fieldmaps.recurrence_from_ews(
                _value_element(directive, field_uri), zone=zones.recurrence
            )
        except fieldmaps.InvalidRecurrenceError as exc:
            raise _recurrence_refused(exc) from exc
        return {RECURRENCE_KEY: rec.to_json()}
    if field_uri == _TASK_RECURRENCE_URI and table is fieldmaps.TASK_WRITE_URIS:
        # The repeat, with the regenerating patterns, lands on the storage the phone's
        # Tasks:Recurrence uses (pattern + Start/Regenerate), so both devices see it.
        try:
            repeat = fieldmaps.task_recurrence_from_ews(_value_element(directive, field_uri))
        except fieldmaps.InvalidRecurrenceError as exc:
            raise _recurrence_refused(exc) from exc
        return fieldmaps.task_recurrence_changes(*repeat)
    if field_uri in fieldmaps.CALENDAR_ZONE_URIS and table is fieldmaps.CALENDAR_WRITE_URIS:
        # Parsed once for the whole change (see _zones_for); an element naming no usable zone
        # is a no-op, never a whole-change rejection.
        _value_element(directive, field_uri)  # the directive must still carry its value
        return {fieldmaps.CALENDAR_TIMEZONE: zones.new.blob} if zones.new is not None else {}
    if table is fieldmaps.TASK_WRITE_URIS and field_uri in fieldmaps.TASK_COMPLETION_URIS:
        # The interrelated completion fields derive one from another, so a set
        # folds through the shared state instead of a one-key transform.
        completion: dict[str, str | None] = {}
        element = field_uri.rsplit(":", 1)[-1]
        try:
            fieldmaps.apply_task_completion(
                completion, element, _value_element(directive, field_uri).text or ""
            )
        except fieldmaps.InvalidFieldValueError as exc:
            raise _UnsupportedFieldError from exc
        return completion
    write = table.get(field_uri)
    if write is None:
        raise _unmapped(field_uri, message_class)
    value = _value_element(directive, field_uri)
    text = value.text or ""
    if field_uri in ("calendar:Start", "calendar:End"):
        text = timezones.localize_naive(text, zones.naive)
    try:
        pairs = fieldmaps.apply_write_keyed(write, text, value)
    except fieldmaps.InvalidFieldValueError as exc:
        raise _UnsupportedFieldError from exc
    return dict(pairs)


def _indexed_field(indexed: Element, message_class: str) -> fieldmaps.IndexedField:
    """Resolve a t:IndexedFieldURI; only the contact dictionaries carry them. A dictionary entry
    of a contact that has no stored form (a phone key the server does not serve) is skipped, not
    rejected; any other kind of item, or an unknown dictionary, is an invalid property set."""
    uri = indexed.get("FieldURI", "")
    if fieldmaps.write_uris_for_class(message_class) is not fieldmaps.CONTACT_WRITE_URIS:
        raise _unmapped(uri, message_class, indexed=True)
    field = fieldmaps.indexed_field(uri, indexed.get("FieldIndex", ""))
    if field is None:
        raise _unmapped(uri, message_class, indexed=True)
    return field


def _indexed_set_changes(directive: Element, indexed: Element, message_class: str) -> _Changes:
    """The property change for a t:SetItemField addressing a dictionary entry.

    The value sits in the typed element's dictionary container, in the t:Entry
    whose Key matches the FieldIndex — the Entry's own text for emails/phones,
    the named part child (t:Street, ...) for physical addresses.
    """
    field = _indexed_field(indexed, message_class)
    container = first_child(_typed_element(directive), field.container)
    if container is None:
        raise _UnsupportedFieldError
    index = indexed.get("FieldIndex", "")
    entry = next(
        (
            child
            for child in container
            if local_name(child.tag) == "Entry" and child.get("Key") == index
        ),
        None,
    )
    if entry is None:
        raise _UnsupportedFieldError
    value = entry if field.part is None else first_child(entry, field.part)
    if value is None:
        raise _UnsupportedFieldError
    return {}, {field.key: value.text or ""}


def _extended_property_element(directive: Element) -> Element:
    """The t:ExtendedProperty carrying a SetItemField's extended-property value.

    It sits inside the directive's typed item element (t:Message/...), which
    :func:`_typed_element` returns by skipping the path element.
    """
    prop = first_child(_typed_element(directive), "ExtendedProperty")
    if prop is None:
        raise _UnsupportedFieldError
    return prop


#: The two literal ``store_key`` spellings of PidTagFlagStatus (hex + decimal).
#: Every bridge write purges both so a stale pre-B6 xprop row can never shadow
#: the FLAG_KEY bag (an EAS unflag removes the bag but can't purge an xprop row).
_FLAG_XPROP_KEYS = ("ews:xprop:||0x1090||", "ews:xprop:||4240||")


def _flag_bridge_changes(flag_json: str | None) -> _Changes:
    """The property change for a PidTagFlagStatus bridge write: the FLAG_KEY bag
    (or None to clear) plus a purge of both raw-text 0x1090 xprop spellings."""
    properties: dict[str, str | None] = {FLAG_KEY: flag_json}
    for key in _FLAG_XPROP_KEYS:
        properties[key] = None
    return {}, properties


def _extended_set_changes(directive: Element, ext: Element, stored_flag: str | None) -> _Changes:
    """The property change for a t:SetItemField addressing a t:ExtendedFieldURI.

    A recognized PidTagFlagStatus (0x1090) tag bridges to the FLAG_KEY bag — its
    digit IS the EAS Status — rather than storing an ews:xprop row. Otherwise the
    path URI supplies the store key; a conflicting attribute combination raises
    (mapped to ErrorInvalidPropertySet).
    """
    uri = parse_field_uri(ext)
    if uri is None or is_entry_id_uri(uri):  # PidTagEntryId is computed: read-only
        raise _UnsupportedFieldError
    if tag_number(uri) == scheduledsend.DEFERRED_TAG and uri.property_type != "SystemTime":
        # (a SystemTime, here as in CreateItem: no other type reads as a time)
        raise _UnsupportedFieldError
    value = read_value(_extended_property_element(directive))
    if is_message_flags_uri(uri):
        # PidTagMessageFlags: mfRead is the item's read flag (the same column message:IsRead sets,
        # so the change number and sync behave alike); the other bits are not client-settable
        # after save and are ignored. Never stored (a stale opaque row of an older release is
        # ignored when serving, and the data migration removes it).
        flags = parse_message_flags(value)
        if flags is None:  # (CreateItem answers the same, ErrorInvalidPropertySet)
            raise _UnsupportedFieldError
        return {"is_read": bool(flags & MF_READ)}, {}
    if fieldmaps.is_flag_status_uri(uri):
        return _flag_bridge_changes(fieldmaps.flag_status_from_tag(value, stored_flag))
    return {}, {store_key(uri): value}


def _extended_delete_changes(ext: Element) -> _Changes:
    """The property change for a t:DeleteItemField addressing a t:ExtendedFieldURI:
    remove the stored row (a no-op if the identity was never stored). A recognized
    PidTagFlagStatus tag clears the FLAG_KEY bag and purges its xprop spellings."""
    uri = parse_field_uri(ext)
    if uri is None or is_entry_id_uri(uri):  # PidTagEntryId is computed: read-only
        raise _UnsupportedFieldError
    if fieldmaps.is_flag_status_uri(uri):
        return _flag_bridge_changes(None)
    if is_message_flags_uri(uri):
        # PidTagMessageFlags is computed: deleting it is a no-op (it is no edit of the message
        # either).
        return {}, {}
    return {}, {store_key(uri): None}


def _flag_set_changes(directive: Element, stored_flag: str | None) -> _Changes:
    """The FLAG_KEY change for a t:SetItemField addressing item:Flag on a Message.

    t:FlagType is a structured value, so the converter lives in fieldmaps; an
    unusable FlagStatus maps to ErrorInvalidPropertySet (the apply_write_keyed
    precedent), and a NotFlagged write (converter returns None) clears the bag.
    ``stored_flag`` lets the converter keep a FlagType across a complete<->flagged
    toggle.
    """
    value = _value_element(directive, "item:Flag")
    try:
        return {}, {FLAG_KEY: fieldmaps.flag_from_ews(value, stored_flag)}
    except fieldmaps.InvalidFieldValueError as exc:
        raise _UnsupportedFieldError from exc


def _set_changes(
    directive: Element, message_class: str, stored_flag: str | None, zones: _UpdateZones
) -> _Changes:
    """The changes for one t:SetItemField, per the item class's field surface."""
    indexed = first_child(directive, "IndexedFieldURI")
    if indexed is not None:
        return _indexed_set_changes(directive, indexed, message_class)
    ext = first_child(directive, "ExtendedFieldURI")
    if ext is not None:
        return _extended_set_changes(directive, ext, stored_flag)
    field_uri = _field_uri(directive)
    columns = _column_set_changes(directive, field_uri)
    if columns is not None:
        return columns, {}
    # item:Flag routes only for classes that serialize a t:Flag back — no
    # silently-swallowed write on Task/Contact/Post/DistList, which honestly
    # answer ErrorInvalidPropertySet via the class-table miss below.
    if field_uri == "item:Flag" and is_message_class(message_class):
        return _flag_set_changes(directive, stored_flag)
    return {}, _property_set_changes(directive, field_uri, message_class, zones)


def _append_changes(directive: Element, running_body: str) -> _Changes:
    """The changes for one t:AppendToItemField; only item:Body is appendable.

    Concatenates the directive's t:Body text onto ``running_body`` (the body in
    effect so far — a same-change SetItemField's value, else the stored one),
    and takes the appended value's BodyType as the item's native body type.
    """
    if _field_uri(directive) != "item:Body":
        raise _UnsupportedFieldError
    value = _value_element(directive, "item:Body")
    native = _NATIVE_BODY_HTML if value.get("BodyType") == "HTML" else _NATIVE_BODY_PLAIN
    return {"body": running_body + (value.text or ""), "native_body_type": native}, {}


def _delete_changes(directive: Element, message_class: str) -> _Changes:
    """The changes for one t:DeleteItemField: cleared columns or removed keys."""
    indexed = first_child(directive, "IndexedFieldURI")
    if indexed is not None:
        return {}, {_indexed_field(indexed, message_class).key: None}
    ext = first_child(directive, "ExtendedFieldURI")
    if ext is not None:
        return _extended_delete_changes(ext)
    field_uri = _field_uri(directive)
    if field_uri == "item:Flag" and is_message_class(message_class):
        return {}, {FLAG_KEY: None}
    defaults = _DELETE_DEFAULTS.get(field_uri)
    if defaults is not None:
        return dict(defaults), {}
    table = _write_table(message_class)
    if table is None:
        raise _unmapped(field_uri, message_class)
    if field_uri == _RECURRENCE_URI and table is fieldmaps.CALENDAR_WRITE_URIS:
        # Clearing the recurrence turns the series into a single appointment; every
        # stored per-occurrence exception now names a non-existent occurrence, so
        # drop them too (B3.0 predicate — a dropped pattern is never "same series").
        return {}, {RECURRENCE_KEY: None, EXCEPTIONS_KEY: None}
    if field_uri == _TASK_RECURRENCE_URI and table is fieldmaps.TASK_WRITE_URIS:
        # The task stops repeating: its pattern and the Tasks-only children beside it go.
        return {}, {fieldmaps.TASK_RECURRENCE_KEY: None, fieldmaps.TASK_RECURRENCE_EXT_KEY: None}
    write = table.get(field_uri)
    if write is None:
        raise _unmapped(field_uri, message_class)
    removed: dict[str, str | None] = dict.fromkeys((*write.keys, *write.legacy_keys))
    cleared = fieldmaps.MESSAGE_CLEARED_VALUES.get(field_uri)
    if cleared is not None and table is fieldmaps.MESSAGE_WRITE_URIS:
        removed = dict.fromkeys(write.legacy_keys) | dict.fromkeys(write.keys, cleared)
    return {}, removed


def _recipient_kind(directive: Element, message_class: str) -> RecipientType | None:
    """The recipient list (To / Cc / Bcc / Reply-To / From) a directive on a Message addresses, or
    None for any other field."""
    if not _is_message_table(message_class):
        return None
    node = first_child(directive, "FieldURI")
    return (
        fieldmaps.MESSAGE_RECIPIENT_URIS.get(node.get("FieldURI", "")) if node is not None else None
    )


def _recipient_rows(directive: Element, kind: RecipientType) -> list[Recipient]:
    """The rows a SetItemField / AppendToItemField gives one recipient list (its t:Mailbox
    entries); a mailbox without a usable address is ErrorInvalidRecipients."""
    uri = next(uri for uri, wanted in fieldmaps.MESSAGE_RECIPIENT_URIS.items() if wanted == kind)
    value = _value_element(directive, uri)
    try:
        if kind == RecipientType.ORIG:
            return single_mailbox_row(value, kind)
        return mailbox_rows(value, kind, strict=True)
    except InvalidRecipientsError as exc:
        error = _CodedFieldError()
        error.code, error.reason = "ErrorInvalidRecipients", "invalid_recipients"
        raise error from exc


def _field_uri_of(directive: Element) -> str:
    """The unindexed FieldURI a directive names ('' for an extended / indexed one)."""
    node = first_child(directive, "FieldURI")
    return node.get("FieldURI", "") if node is not None else ""


def _attendee_list(directive: Element, message_class: str) -> int | None:
    """The attendee list (1 required / 2 optional / 3 resource) a Set/DeleteItemField on a
    calendar item addresses, or None for any other field."""
    if fieldmaps.write_uris_for_class(message_class) is not fieldmaps.CALENDAR_WRITE_URIS:
        return None
    node = first_child(directive, "FieldURI")
    return (
        fieldmaps.CALENDAR_ATTENDEE_URIS.get(node.get("FieldURI", "")) if node is not None else None
    )


def _attendee_set(directive: Element, attendee_type: int) -> list[Recipient]:
    """The rows a SetItemField gives one attendee list (its t:Attendee/t:Mailbox entries)."""
    uri = _ATTENDEE_URI_BY_LIST[attendee_type]
    return fieldmaps.attendee_rows(_value_element(directive, uri), attendee_type)


def _list_of(recipient: Recipient) -> int:
    """The attendee list a stored row reads in (the EWS serializer's split: optional 2,
    resource 3, everything else -- including rows that never set a type -- required)."""
    if recipient.attendee_type == _OPTIONAL:
        return _OPTIONAL
    return _RESOURCE if recipient.attendee_type == _RESOURCE else _REQUIRED


def _replace_attendees(item: Item, lists: dict[int, list[Recipient]]) -> None:
    """Replace the attendee lists in ``lists`` (type -> its new rows) on the item.

    Lists the change does not name are untouched. An attendee who stays on the item -- in whichever
    list -- keeps the answer the organizer's copy holds for them (what each attendee answered is the
    ATTENDEE's to say, not the organizer client's); one the change adds starts unanswered.
    """
    answers = {
        (r.email_address or "").strip().lower(): r.attendee_status
        for r in item.recipients
        if r.recipient_type == RecipientType.TO and r.attendee_status is not None
    }
    kept = [
        row
        for row in item.recipients
        if row.recipient_type != RecipientType.TO or _list_of(row) not in lists
    ]
    for rows in lists.values():
        for row in rows:
            known = answers.get((row.email_address or "").strip().lower())
            row.attendee_status = known
            kept.append(row)
    item.recipients[:] = kept


def _zones_for(
    updates: Element | None,
    message_class: str,
    stored_blob: str | None,
    context: Element | None,
    year: int,
) -> _UpdateZones:
    """The zones for one ItemChange: the stored one, the one a zone SetItemField sets (the
    start side wins when several are set), and the TimeZoneContext header's.

    Resolved up front because directives apply in document order but a zone may follow the
    Start/Recurrence it governs. Only appointments carry zones.
    """
    if fieldmaps.write_uris_for_class(message_class) is not fieldmaps.CALENDAR_WRITE_URIS:
        return _UpdateZones()
    named: dict[str, CalendarZone] = {}
    for directive in updates if updates is not None else ():
        if local_name(directive.tag) != "SetItemField":
            continue
        try:
            uri = _field_uri(directive)
            if uri not in fieldmaps.CALENDAR_ZONE_URIS or uri in named:
                continue
            zone = timezones.zone_from_element(_value_element(directive, uri), year)
        except _UnsupportedFieldError:
            continue  # reported by the directive's own pass
        if zone is not None:
            named[uri] = zone
    return _UpdateZones(
        stored=zone_from_blob(stored_blob) if stored_blob else None,
        new=next((named[uri] for uri in fieldmaps.CALENDAR_ZONE_URIS if uri in named), None),
        context=timezones.context_zone(context, year),
    )


def _floating_until(properties: dict[str, str | None], zone: CalendarZone | None) -> None:
    """An all-day series written in this change ends on a DATE: the ``EndDate`` of an
    ``EndDateRecurrence`` was read as the end of that local day in the zone
    (:func:`..fieldmaps.recurrence_from_ews`), and the stored ``Until`` of an all-day series is
    that day's own midnight."""
    raw = properties.get(RECURRENCE_KEY)
    if not raw:
        return
    try:
        recurrence = Recurrence.from_json(raw)
    except (ValueError, TypeError):
        return
    if not recurrence.until or allday.is_floating(recurrence.until):
        return
    local = allday.local_clock(recurrence.until, zone)
    if local is not None:
        recurrence.until = allday.floating_of(local)
        properties[RECURRENCE_KEY] = recurrence.to_json()


def _all_day_properties(
    properties: dict[str, str | None],
    stored: Mapping[str, str | None],
    zones: _UpdateZones,
    series_zone: CalendarZone | None = None,
    *,
    series_all_day: bool = False,
) -> None:
    """Keep an all-day event's stored times DATES through an update (in place).

    The change's ``calendar:Start`` / ``calendar:End`` are instants -- the local midnights of the
    item's zone (the one this change names, else the stored one, else the header's) -- and an
    all-day event stores the dates they are. Three things can be going on:

    * the event STAYS all-day: a Start / End the change carries becomes its date; the end the
      change does not carry keeps its stored date (an end left on or before the new start is made
      a one-day event);
    * the event BECOMES all-day: the times the change carries are read as dates; with none, the
      days the timed event touches are the event's ([MS-OXOCAL] an all-day appointment spans
      whole days);
    * the event STOPS being all-day: a Start / End the change carries is the instant it is; the
      one it does not carry is the stored date's local midnight, so the event keeps the hours the
      client was shown (midnight to midnight) instead of two UTC midnights.

    A single occurrence of an all-day series (``series_all_day``, ``series_zone``) only has the
    first of those: its Start / End become dates. Anything that is not an appointment's all-day
    state is left alone.
    """
    start_key, end_key = fieldmaps.CALENDAR_START_TIME, fieldmaps.CALENDAR_END_TIME
    zone = zones.new or series_zone or zones.stored or zones.context
    if series_all_day:
        for key in (start_key, end_key):
            instant = properties.get(key)
            day = allday.day_of_instant(instant, zone) if instant else None
            if day is not None:
                properties[key] = allday.floating_of(day)
        return
    before = stored.get(fieldmaps.CALENDAR_ALL_DAY) == "1"
    flag = properties.get(fieldmaps.CALENDAR_ALL_DAY, stored.get(fieldmaps.CALENDAR_ALL_DAY))
    after = flag == "1"
    if not before and not after:
        return
    if after:
        _floating_until(properties, zone)
    sent_start, sent_end = properties.get(start_key), properties.get(end_key)
    held_start, held_end = stored.get(start_key) or "", stored.get(end_key) or ""
    if start_key in properties and sent_start is None:
        return  # the start was DELETED: nothing to keep the dates of
    if after and before:
        first, last = allday.floating_span(held_start, held_end, zones.stored)
        if sent_start:
            day = allday.day_of_instant(sent_start, zone)
            first = allday.floating_of(day) if day is not None else first
        if sent_end:
            day = allday.day_of_instant(sent_end, zone)
            last = allday.floating_of(day) if day is not None else last
        if sent_start or sent_end:
            properties[start_key], properties[end_key] = first, allday.settled_end(first, last)
    elif after:  # a timed event is made all-day
        if sent_start or sent_end:
            properties[start_key], properties[end_key] = allday.span_of_instants(
                sent_start or held_start, sent_end or held_end or sent_start or held_start, zone
            )
        elif held_start:
            properties[start_key], properties[end_key] = allday.covering_span(
                held_start, held_end or held_start, zone
            )
    elif held_start:  # an all-day event is made timed
        first, last = allday.floating_span(held_start, held_end, zones.stored)
        began, ended = allday.to_instants(first, last, zone)
        properties[start_key] = sent_start or began
        properties[end_key] = sent_end or ended


def _changes_for(
    updates: Element,
    message_class: str,
    current_body: str,
    stored_flag: str | None,
    zones: _UpdateZones | None = None,
    *,
    sent: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, object], dict[str, str | None], _AttendeeLists, _RecipientEdits]:
    """The accumulated changes for one t:Updates element.

    Everything is computed before anything is written, so a directive that
    raises leaves the item untouched (atomic per ItemChange). Directives apply
    in document order, so a t:AppendToItemField sees the body a prior
    t:SetItemField in the same change set produced. ``stored_flag`` is the item's
    current FLAG_KEY bag, so an item:Flag set can preserve its FlagType. Attendee lists are
    structured rows, not property-bag keys, so they come back as a third channel, and a Message's
    recipient lists as a fourth. ``sent`` says the message has been sent already: the receipt
    requests of one cannot change (ErrorInvalidPropertyUpdateSentMessage). Raises
    :class:`_UnsupportedFieldError` for anything outside the allow-list. ``quiet``: a directive
    skipped as unmodelled is not logged (the preparation of a draft's MIME reads the changes before
    the handler does, and the handler says it once).
    """
    zones = zones if zones is not None else _UpdateZones()
    columns: dict[str, object] = {}
    properties: dict[str, str | None] = {}
    attendees: _AttendeeLists = {}
    recipients: _RecipientEdits = {}
    completed_on: str | None = None  # a CompleteDate this change states, whatever its place
    for directive in updates:
        local = local_name(directive.tag)
        try:
            if local in ("SetItemField", "AppendToItemField"):
                _require_one_property(directive)
            if sent and _field_uri_of(directive) in fieldmaps.MESSAGE_SENT_READ_ONLY:
                error = _CodedFieldError()
                error.code = "ErrorInvalidPropertyUpdateSentMessage"
                error.reason = "sent_message"
                raise error
            recipient_kind = _recipient_kind(directive, message_class)
            if recipient_kind is not None:
                if local == "AppendToItemField" and recipient_kind == RecipientType.ORIG:
                    raise _UnsupportedFieldError  # From holds one mailbox: nothing to add to
                rows = (
                    [] if local == "DeleteItemField" else _recipient_rows(directive, recipient_kind)
                )
                append = local == "AppendToItemField"
                prior_rows, prior_append = recipients.get(recipient_kind, ([], False))
                if append and recipient_kind in recipients:
                    rows, append = prior_rows + rows, prior_append
                recipients[recipient_kind] = (rows, append)
                continue
            attendee_list = (
                _attendee_list(directive, message_class)
                if local in ("SetItemField", "DeleteItemField")
                else None
            )
            if attendee_list is not None:
                attendees[attendee_list] = (
                    _attendee_set(directive, attendee_list) if local == "SetItemField" else []
                )
                continue
            if local == "SetItemField":
                directive_columns, directive_properties = _set_changes(
                    directive, message_class, stored_flag, zones
                )
            elif local == "DeleteItemField":
                directive_columns, directive_properties = _delete_changes(directive, message_class)
            elif local == "AppendToItemField":
                running = str(columns.get("body", current_body) or "")
                directive_columns, directive_properties = _append_changes(directive, running)
            else:
                raise _UnsupportedFieldError
        except _UnmodelledFieldError as exc:
            exc.directive = directive
            if not quiet:
                _log_skipped_field(message_class, exc)
            continue
        except _UnsupportedFieldError as exc:
            exc.directive = directive  # for the rejected-field WARNING in the caller
            raise
        columns.update(directive_columns)
        properties.update(directive_properties)
        if (
            local == "SetItemField"
            and _field_uri_of(directive) == "task:CompleteDate"
            and directive_properties.get(fieldmaps.TASK_DATE_COMPLETED_KEY)
        ):
            completed_on = directive_properties[fieldmaps.TASK_DATE_COMPLETED_KEY]
    if completed_on is not None and properties.get(fieldmaps.TASK_COMPLETE_KEY) == "1":
        # Each completion directive folds its own state, so a Status=Completed after a
        # CompleteDate stamped the server's clock over the date the client gave. The date the
        # client states is the day it was done, whatever the directives' order (a task that
        # regenerates counts its next occurrence from it).
        properties[fieldmaps.TASK_DATE_COMPLETED_KEY] = completed_on
    return columns, properties, attendees, recipients


def _contact_display_name_write(updates: Element) -> str | None:
    """The value of a t:SetItemField(contacts:DisplayName) in ``updates``, else None.

    Scanned by FieldURI, not inferred from the stored FileAs key, so a direct
    contacts:FileAs SetItemField -- which stores that very same key -- never
    triggers the R879-safe synthesis in :func:`_apply_item_change`; only an
    actual contacts:DisplayName write does. Directives apply in document
    order, so the last matching SetItemField in the change set wins, the same
    as ``properties`` itself accumulates.
    """
    value: str | None = None
    for directive in updates:
        if local_name(directive.tag) != "SetItemField":
            continue
        try:
            if _field_uri(directive) == "contacts:DisplayName":
                value = _value_element(directive, "contacts:DisplayName").text or ""
        except _UnsupportedFieldError:
            continue
    return value


def _settle_kept_reminder(
    edits: dict[str, object], item: Item, entry: Mapping[str, object] | None
) -> None:
    """The exception entry gets the EWS-only kept minutes (PD-13 per occurrence) only while its
    alert is off AND it has minutes of its own: ones the series has too are the series' to follow.
    A stale one an earlier off left is emptied when the request changes the reminder (turns it on,
    gives other minutes, deletes it); a request that does not touch the reminder at all (a subject,
    a start, a location) leaves what is stored exactly as it is."""
    tag = fieldmaps.OCCURRENCE_REMINDER_KEPT_TAG
    kept = edits.pop(tag, None)
    if "Reminder" not in edits:
        return
    series = {
        p.value_text
        for p in item.properties
        if p.prop_key in (fieldmaps.CALENDAR_REMINDER_KEY, fieldmaps.CALENDAR_REMINDER_KEPT_KEY)
    }
    if edits.get("Reminder") == "" and isinstance(kept, str) and kept and kept not in series:
        edits[tag] = kept
    elif entry is not None and entry.get(tag):
        edits[tag] = ""


def _apply_occurrence_change(
    ctx: EwsContext,
    ref: Reference,
    columns: dict[str, object],
    properties: dict[str, str | None],
    attendee_lists: _AttendeeLists,
) -> str:
    """Apply an ItemChange addressed to ONE occurrence of a recurring appointment.

    The change was validated like any other (same write tables, same rejections); what it sets
    is written as an exception on the master -- the shape EAS stores -- instead of onto the
    series. The attendee lists, the recurrence and the other series-level properties are not an
    occurrence's to change and are left out (logged). Under any send, an organizer's meeting
    tells its attendees about the occurrence: an occurrence edit changes the meeting, never the
    guest list, so the "changed" variants send it to everyone like send-to-all (see the module
    docstring).
    """
    item, view, series = ref.item, ref.occurrence, ref.series
    assert item is not None and view is not None and series is not None
    if attendee_lists:
        logger.warning(
            "EWS UpdateItem on one occurrence left out the attendee lists (op=UpdateItem "
            "class=%s): attendees belong to the series",
            sanitize(item.message_class),
        )
    send = _SENDS.get(ctx.request.get("SendMeetingInvitationsOrCancellations") or "")
    edits = entry_edits(columns, properties)
    _settle_kept_reminder(edits, item, view.entry)
    window_error = edit_window_error(series, view, edits)
    if window_error is not None:
        return response_message("UpdateItem", "Error", window_error, "<m:Items/>")
    edit_occurrence(ctx.session, ctx.mailbox, item, series, view, edits, notify=send is not None)
    items = f"<m:Items>{serialize_item(item, 'IdOnly', occurrence=view)}</m:Items>"
    return response_message("UpdateItem", "Success", "NoError", items)


def _apply_item_change(ctx: EwsContext, change: Element) -> Steps[str]:
    """Apply one t:ItemChange; return its m:UpdateItemResponseMessage.

    Steps: the change that sends a message waits for the large-message
    slot of the draft, after its edit is committed, where it yields; every other change runs
    through without a pause."""
    item_id = next(iter(references(change)), None)
    ref = (
        resolve(ctx.session, ctx.mailbox, ctx.access, item_id, Right.WRITE)
        if item_id is not None
        else Reference(error=NOT_FOUND)
    )
    item = ref.item
    if item is None:
        return response_message("UpdateItem", "Error", ref.error, "<m:Items/>")
    if change_key_conflicts(item_id, item.change_number, ctx.request.get("ConflictResolution")):
        return response_message("UpdateItem", "Error", "ErrorIrresolvableConflict", "<m:Items/>")
    updates = first_child(change, "Updates")
    stored_flag = next((p.value_text for p in item.properties if p.prop_key == FLAG_KEY), None)
    stored = {p.prop_key: p.value_text for p in item.properties}
    start = stored.get(fieldmaps.CALENDAR_START_TIME) or ""
    year = int(start[:4]) if start[:4].isdigit() else datetime.now(UTC).year
    stored_zone_blob = stored.get(fieldmaps.CALENDAR_TIMEZONE)
    if not stored_zone_blob and stored.get(fieldmaps.CALENDAR_ALL_DAY) == "1":
        # An all-day event from before the date model has no zone of its own, but the one the Mac
        # recorded beside it is the zone it gave (content.allday.anchor_zone).
        recorded = allday.anchor_zone(None, stored.get(fieldmaps.APPLE_CALENDAR_TIMEZONE_KEY), year)
        stored_zone_blob = recorded.blob if recorded is not None else None
    zones = _zones_for(
        updates, item.message_class, stored_zone_blob, ctx.header.time_zone_context, year
    )
    # An append goes onto the notes in effect: an occurrence's own if it has some, else the series'.
    notes = item.body or ""
    if ref.occurrence is not None:
        notes = notes_of(ref.occurrence, notes)
    try:
        columns, properties, attendee_lists, recipient_edits = (
            _changes_for(
                updates,
                item.message_class,
                notes,
                stored_flag,
                zones,
                sent=_is_message_table(item.message_class) and not is_unsent_note(item),
            )
            if updates is not None
            else ({}, {}, {}, {})
        )
    except _IncorrectPropertyCountError as exc:
        logger.warning(
            "EWS UpdateItem rejected change (ErrorIncorrectUpdatePropertyCount): "
            "op=UpdateItem class=%s directive=%s field=%s",
            sanitize(item.message_class),
            sanitize(local_name(exc.directive.tag) if exc.directive is not None else None),
            sanitize(_describe_field(exc.directive) if exc.directive is not None else None, 120),
        )
        return response_message(
            "UpdateItem", "Error", "ErrorIncorrectUpdatePropertyCount", "<m:Items/>"
        )
    except _UnsupportedFieldError as exc:
        _log_rejected_field(item.message_class, exc)
        code = exc.code if isinstance(exc, _CodedFieldError) else "ErrorInvalidPropertySet"
        return response_message("UpdateItem", "Error", code, "<m:Items/>")
    if item.message_class == "IPM.Appointment":
        held = stored
        if ref.occurrence is not None:
            # What the occurrence holds, its own entry over the series' (PD-13 per occurrence).
            armed, kept = fieldmaps.occurrence_reminder(
                ref.occurrence.entry,
                stored.get(fieldmaps.CALENDAR_REMINDER_KEY) or None,
                stored.get(fieldmaps.CALENDAR_REMINDER_KEPT_KEY) or None,
            )
            held = {
                **stored,
                fieldmaps.CALENDAR_REMINDER_KEY: armed,
                fieldmaps.CALENDAR_REMINDER_KEPT_KEY: kept,
            }
        fieldmaps.settle_calendar_reminder(properties, held)
        # The times an all-day event stores are dates, whatever instants the client wrote them as
        # (and before the window below is judged, so it compares dates with dates).
        _all_day_properties(
            properties,
            stored,
            zones,
            ref.series.zone if ref.series is not None else None,
            series_all_day=ref.occurrence is not None
            and ref.series is not None
            and ref.series.all_day,
        )
    if ref.occurrence is not None:
        return _apply_occurrence_change(ctx, ref, columns, properties, attendee_lists)
    # A move or resize is judged on the window it leaves behind, so an ItemChange that sets both
    # ends at once (every client reschedule does) is never refused for the order its directives
    # came in.
    if item.message_class == "IPM.Appointment" and (
        fieldmaps.CALENDAR_START_TIME in properties or fieldmaps.CALENDAR_END_TIME in properties
    ):
        window_error = fieldmaps.calendar_window_error(
            *(
                properties.get(key, stored.get(key))
                for key in (fieldmaps.CALENDAR_START_TIME, fieldmaps.CALENDAR_END_TIME)
            )
        )
        if window_error is not None:
            return response_message("UpdateItem", "Error", window_error, "<m:Items/>")
    # One location for both protocols: a write of calendar:Location also moves the structured
    # DisplayName the 16.x phone shows first (keeping its other sub-fields), or the phone would
    # go on showing the old one and the next invitation would carry it.
    if fieldmaps.SCALAR_LOCATION_KEY in properties:
        properties.update(
            fieldmaps.location_changes(
                properties[fieldmaps.SCALAR_LOCATION_KEY], stored.get(fieldmaps.LOCATION_KEY)
            )
        )
    # A SetItemField that rewrites the recurrence to a DIFFERENT pattern (or moves the series'
    # start) renames every occurrence, so its stored per-occurrence exceptions no longer name
    # valid occurrences and B3.1 would serialize them against the wrong master -- drop them. The
    # pattern is dates, so a new time of day is just a new Start/End on the master: a write that
    # moves the start of a series WITHOUT resending its pattern renames every occurrence all the
    # same (the EAS Change drops them for a moved StartTime, whether or not it resends the
    # Recurrence). A rewrite that only moves where the series ENDS keeps the edits that are still
    # inside it (macOS "this and all future events" cuts the old series off with a new EndDate and
    # the occurrences edited before the cut keep their edits); the ones the new end leaves outside
    # go. That is the shared same-series predicate (the B3.0 one) with its ``ignore_range`` reading.
    new_recurrence = properties.get(RECURRENCE_KEY)
    stored_recurrence = stored.get(RECURRENCE_KEY)
    if new_recurrence is not None:
        # The Mac's requests are of a schema version with no t:FirstDayOfWeek.
        written = Recurrence.from_json(new_recurrence)
        if written.first_day_of_week is None:
            new_recurrence = in_the_weeks_of(written, stored_recurrence).to_json()
            properties[RECURRENCE_KEY] = new_recurrence
    moved_start = properties.get(fieldmaps.CALENDAR_START_TIME)
    if moved_start is not None and parse_instant(moved_start) == parse_instant(
        stored.get(fieldmaps.CALENDAR_START_TIME)
    ):
        moved_start = None  # the very instant it already was, however it is spelled
    if new_recurrence is None and moved_start is not None:
        new_recurrence = stored_recurrence  # the pattern stays; only the start may have moved
    if new_recurrence is not None:
        carried = carry_exceptions(
            stored_recurrence,
            new_recurrence,
            stored.get(fieldmaps.CALENDAR_START_TIME),
            moved_start,
            stored.get(EXCEPTIONS_KEY),
            span_start=moved_start or stored.get(fieldmaps.CALENDAR_START_TIME),
            tz_blob=properties.get(
                fieldmaps.CALENDAR_TIMEZONE, stored.get(fieldmaps.CALENDAR_TIMEZONE)
            ),
            all_day=properties.get(
                fieldmaps.CALENDAR_ALL_DAY, stored.get(fieldmaps.CALENDAR_ALL_DAY)
            )
            == "1",
        )
        if carried is not KEEP:
            properties[EXCEPTIONS_KEY] = carried
    # R879-safe write-side display-name synthesis ([MS-ASCNTC]): EAS Sync
    # (Add/Change) never reaches UpdateItem, so this can never resurrect a
    # FirstName a Sync Change deliberately cleared (MS-ASCMD R879 --
    # MSASCMD_S19_TC27_Sync_Change / MSASCMD_S19_TC39_Sync_Supported). The
    # trigger is the DisplayName WRITE itself, not "FileAs ended up set" -- a
    # direct contacts:FileAs SetItemField must not synthesize FirstName --
    # checked against the MERGED post-update name state so an update that
    # also clears GivenName in the same change set is still seen as empty.
    if updates is not None and item.message_class == "IPM.Contact":
        display_name_write = _contact_display_name_write(updates)
        if display_name_write is not None:
            merged = {p.prop_key: p.value_text for p in item.properties}
            merged.update(properties)
            if not any((merged.get(key) or "").strip() for key in _CONTACT_NAME_KEYS):
                properties[_CONTACT_FIRST_NAME_KEY] = display_name_write
    if updates is not None and item.message_class == "IPM.Contact":
        # A FileAsMapping set (or a name part changed under a stored one) re-constructs the FileAs
        # the change did not itself state ([MS-OXWSCONT] 3.1.4.1.2.4); write-time only.
        merged = {p.prop_key: p.value_text for p in item.properties}
        merged.update(properties)
        mapping = merged.get(fieldmaps.FILE_AS_MAPPING_KEY)
        touches = {
            fieldmaps.FILE_AS_MAPPING_KEY,
            *(f"{_CONTACTS}:{tag}" for tag in ("FirstName", "MiddleName", "LastName", "Suffix")),
            _CONTACT_COMPANY_NAME_KEY,
        }
        composed = contactfields.recomposed_file_as(
            merged,
            mapping,
            triggered=bool(touches & properties.keys()) and f"{_CONTACTS}:FileAs" not in properties,
        )
        if composed:
            properties[f"{_CONTACTS}:FileAs"] = composed
    send = _SENDS.get(ctx.request.get("SendMeetingInvitationsOrCancellations") or "")
    sends_update = send is not None
    # What the attendees can see now, to tell afterwards whether this change MOVED the meeting
    # and who it dropped -- and, for a personal appointment, whether it GAINED attendees.
    plain = is_plain_appointment(item)
    organizing = is_organizer_meeting(item)
    before = meeting_snapshot(item) if sends_update and (organizing or plain) else None
    had_guests = has_guests(ctx.mailbox, item) if organizing else False
    if attendee_lists:
        if organizing or plain:
            # A personal appointment keeps the guests it is given even when nothing is sent (the
            # same as CreateItem's SendToNone): a meeting saved now and sent later (below).
            _replace_attendees(item, attendee_lists)
        else:
            # An attendee's copy is not the organizer's to change.
            logger.warning(
                "EWS UpdateItem left out the attendee lists (op=UpdateItem class=%s organizer=%s "
                "send=%s): not a meeting this mailbox organizes",
                sanitize(item.message_class),
                organizing,
                sends_update,
            )
    if properties:
        # macOS Mail marks a reply with 0x1081 alone: give it the time it happened (0x1082).
        replystate.stamp_client_verb(item, properties)
        fieldmaps.apply_property_changes(item, properties)
    for kind, (rows, append) in recipient_edits.items():
        set_recipients(item, kind, rows, append=append)
    if is_message_class(item.message_class) and "body" in columns:
        columns["body_preview"] = body_preview(
            str(columns["body"] or ""), _native_body_of(columns, item)
        )
    # The item's row is written ONCE, by ``update_item``: a draft's new MIME and everything else
    # that changed go in one UPDATE. A flush before it (the lazy load of the MIME that
    # ``refresh_mime`` starts with makes one) would UPDATE the row for the subject alone, which
    # reads the draft's whole old MIME to build the record again.
    recomposed = False
    # (``mime_deferred``: the MIME is not rewritten here. The send that follows composes its
    # message from the rows, and the draft's MIME is rewritten afterwards only if the send is
    # refused, below.)
    mime_deferred = False
    sends_message = ctx.request.get("MessageDisposition") in _SENDING_DISPOSITIONS and (
        is_message_class(item.message_class)
    )
    with ctx.session.no_autoflush:
        if is_unsent_note(item) and (
            MIME_COLUMNS & columns.keys()
            or MIME_PROPERTY_KEYS & properties.keys()
            or recipient_edits
        ):
            # A draft is its rows: the MIME a client reads back (IncludeMimeContent) and SendItem
            # sends must say the subject, body and stated headers the draft has NOW.
            for name, value in columns.items():
                setattr(item, name, value)
            if sends_message:
                # The message the send makes is composed from these rows (outside any transaction),
                # and a draft that is sent is gone: composing the same
                # MIME to store beside it, in this transaction, would hold the write lock for the
                # length of the draft's files. A send that is refused leaves the draft, and it is
                # then that its MIME is rewritten (:func:`_send_updated_message`).
                recomposed = mime_deferred = refreshes_mime(item)
            elif (refreshed := _refresh(ctx, item)) is not None:
                columns["mime_blob"], columns["size"] = refreshed
                recomposed = True
        if is_message_class(item.message_class) and (
            set(columns) - {"is_read"} or set(properties) - {FLAG_KEY} or recipient_edits
        ):
            # A message edited after delivery is no longer IsUnmodified (mfUnmodified,
            # [MS-OXCMSG]); a read toggle or a flag is not an edit of the message.
            fieldmaps.apply_property_changes(item, {MSG_MODIFIED: "1"})
        update_item(ctx.session, item, **columns)
    # (the MIME is written, by blob I/O when it is large, and the row has let go of it: this frame
    # does not hold it either, through the send that may follow)
    columns.pop("mime_blob", None)
    if attendee_lists and organizing:
        # A meeting saved and never sent that this change leaves without a guest is the owner's
        # appointment again ([MS-OXOCAL] 3.1.4.2); one that HAS been sent stays a meeting.
        settle_unsent_meeting(ctx.mailbox, item, had_guests=had_guests)
    elif attendee_lists and plain and not sends_update and has_guests(ctx.mailbox, item):
        # A personal appointment given guests with nothing to send them is a meeting saved to be
        # sent later: the organizer's meeting (IsMeeting true, MeetingRequestWasSent false), mailed
        # to nobody until an UpdateItem with a send value ([MS-OXWSMTGS] SendToNone).
        mark_meeting(item, ctx.mailbox)
    if item.message_class == "IPM.Task":
        # Completing one instance of a repeating task files it as a task of its own and moves the
        # repeating one on to its next occurrence ([MS-ASTASK] 2.2.2.21); the Mac gets both from
        # its next FindItem / SyncFolderItems, the phone from its next Sync.
        advance_on_completion(ctx.session, item, stored)
    # Organizer meeting update fan-out: re-send the (updated) iMIP REQUEST when
    # asked. Guarded to a live meeting this mailbox organizes — a personal
    # appointment, an attendee's copy, or a cancelled meeting sends nothing.
    if send is not None and live_organizer_meeting(item):
        _send_meeting_update(ctx, item, before, send)
    elif send is not None and before is not None and plain:
        # Add Invitees on a personal event: it becomes the owner's meeting and they are invited
        # (all of them are "added", so the "changed" values reach the same people). An event that
        # already holds a guest list nobody was told about (a meeting saved with SendToNone) is
        # sent to all of them the same way.
        own = own_addresses(ctx.mailbox)
        if any(key not in own for key in before.attendees):
            make_meeting(ctx.session, ctx.mailbox, item, save_copy=send.save_copy)
        else:
            promote_to_meeting(ctx.session, ctx.mailbox, item, before, save_copy=send.save_copy)
    if sends_message:
        return (
            yield from _send_updated_message(
                ctx,
                item,
                save_copy=ctx.request.get("MessageDisposition") == "SendAndSaveCopy",
                recomposed=recomposed,
                mime_deferred=mime_deferred,
            )
        )
    try:
        # (a held message saved by its owner: its hold follows the change)
        scheduledsend.reconcile_edit(
            ctx.session, ctx.mailbox, item, written=properties, config=ctx.config
        )
    except scheduledsend.ScheduleRefusedError as refused:
        return response_message("UpdateItem", "Error", refusal_code(refused), "<m:Items/>")
    items = f"<m:Items>{serialize_item(item, 'IdOnly')}</m:Items>"
    return response_message("UpdateItem", "Success", "NoError", items)


def _send_updated_message(
    ctx: EwsContext,
    item: Item,
    *,
    save_copy: bool,
    recomposed: bool = False,
    mime_deferred: bool = False,
) -> Steps[str]:
    """The second half of an UpdateItem with a sending MessageDisposition ([MS-OXWSMSG] 2.2.5.1:
    "how a message item is handled after it is created or updated"): the message, as the change
    just left it, is submitted for delivery -- SendOnly keeps no copy, SendAndSaveCopy files one in
    m:SavedItemFolderId (Sent Items when none is named) and answers its ItemId.

    The change is already applied when the send is refused (no recipient, a From the caller may
    not assert): what the user typed is kept in the draft, the error says the mail did not leave.

    ``recomposed``: the change rewrites the draft's MIME from its rows (``refresh_mime``), so the
    message sent is the one composed from the rows (:func:`.sending.send_stored_item`).
    ``mime_deferred``: it has not been rewritten, as the draft is consumed by a send that is made;
    one that is not made (every refusal, and a draft or folder another request deleted meanwhile)
    leaves the draft, and its MIME is brought up to date then, as the change would have left it.
    """
    item_id = item.id  # (before the send: with a transport it ends the transaction the item is in)
    answer, sent = yield from _try_to_send(ctx, item, save_copy=save_copy, recomposed=recomposed)
    if mime_deferred and not sent:
        _rewrite_the_mime(ctx, item_id)
    return answer


def _try_to_send(
    ctx: EwsContext, item: Item, *, save_copy: bool, recomposed: bool
) -> Steps[tuple[str, bool]]:
    """``(the answer, whether the message was sent)`` of :func:`_send_updated_message`."""
    present, folder = resolve_saved_folder(ctx)
    if save_copy and present and folder is None:
        error = response_message("UpdateItem", "Error", "ErrorFolderNotFound", "<m:Items/>")
        return error, False
    try:
        copy = yield from send_stored_item_steps(
            ctx, item, save_copy=save_copy, saved_folder=folder, recomposed=recomposed
        )
    except SendRefusedError as refused:
        return response_message("UpdateItem", "Error", refused.code, "<m:Items/>"), False
    items = (
        f"<m:Items>{serialize_item(copy, 'IdOnly')}</m:Items>" if copy is not None else "<m:Items/>"
    )
    return response_message("UpdateItem", "Success", "NoError", items), True


def _rewrite_the_mime(ctx: EwsContext, item_id: int) -> None:
    """Write the MIME of the draft with this ``id`` from its rows, as the change would have, had it
    not been left for the send (a draft that is gone has none to write)."""
    draft = ctx.session.scalar(select(Item).where(Item.id == item_id))
    if draft is not None and refresh_mime(ctx.mailbox, draft):
        update_item(ctx.session, draft, mime_blob=draft.mime_blob, size=draft.size)


def _send_meeting_update(
    ctx: EwsContext, item: Item, before: MeetingSnapshot | None, send: _Send
) -> None:
    """Mail the attendees of an organizer's live meeting about the change just applied.

    ``before`` is the snapshot taken ahead of the change. Send-to-all, and a "changed" value
    when the meeting itself changed (:func:`~pyexchangeserver.meetings.meeting_fields_changed`):
    the updated REQUEST goes to everyone, and a CANCEL to whoever the change took off the list.
    A "changed" value when only the guest list changed: the REQUEST goes only to the attendees
    the change ADDED (carrying the whole attendee list), the CANCEL to those it REMOVED, and the
    attendees who stay are not mailed and keep their answers -- see the module docstring for the
    spec text. A "changed" value for an update that changed neither sends nothing, bumps nothing
    and restarts no answers.

    A meeting that was saved and never sent (:func:`~pyexchangeserver.meetings.invitations_pending`)
    has nobody to update: whichever send value this is, it is the first REQUEST and goes to
    everyone on the list (SEQUENCE 0), and no one is cancelled -- none was ever told.
    """
    if invitations_pending(item):
        enqueue_invite(ctx.session, ctx.mailbox, item, save_copy=send.save_copy)
        return
    # Bump SEQUENCE inside the guard so only a real organizer-update fan-out advances it (a
    # SendToNone update, an attendee copy, or an already-cancelled meeting never bumps) --
    # external attendees then apply the reschedule instead of discarding it. RFC 5546 §2.1.4.
    own = own_addresses(ctx.mailbox)
    after = meeting_snapshot(item)
    previous = (
        {key: party for key, party in before.attendees.items() if key not in own}
        if before is not None
        else {}
    )
    current = {key: party for key, party in after.attendees.items() if key not in own}
    added = [party for key, party in current.items() if key not in previous]
    # Whoever the change took off the list is not left holding a meeting that is no longer
    # theirs: a CANCEL naming just them (RFC 5546 §3.2.5; the rest of the list is not leaked).
    gone = [party for key, party in previous.items() if key not in current]
    meeting_changed = before is not None and meeting_fields_changed(before, after)
    if send.changed_only and before is not None and not (meeting_changed or added or gone):
        return
    bump_sequence(item)
    if send.changed_only and not meeting_changed:
        # Only the guest list changed: the attendees who stay keep their answers, they were not
        # asked again.
        if added:
            enqueue_invite(ctx.session, ctx.mailbox, item, only_to=added, save_copy=send.save_copy)
    else:
        # A re-send that moves the meeting asks everyone again: their answers were to the old
        # time ([MS-OXWSMTGS] ResponseType NoResponseReceived); a re-send that does not keeps
        # what they said.
        # An invitee this very change added was never asked about the old time: no answer yet.
        if before is not None and meeting_moved(before, after):
            restart_responses(
                item, own, everyone=True, added=[key for key in current if key not in previous]
            )
        enqueue_invite(ctx.session, ctx.mailbox, item, save_copy=send.save_copy)
    if gone:
        enqueue_invite(ctx.session, ctx.mailbox, item, method="CANCEL", recipients=gone)


def _update_item_steps(ctx: EwsContext) -> Steps[str]:
    """The work of UpdateItem, as steps: a change that sends a message
    waits for the draft's large-message slot after its edit is committed, with the transport's
    worker free (the transport runs these steps, ``operation(steps=...)``); the slot, once taken,
    is the request's, and a later change of the batch that sends passes under it."""
    item_changes = first_child(ctx.request, "ItemChanges")
    disposition = ctx.request.get("MessageDisposition")
    if disposition is not None and disposition not in _DISPOSITIONS:
        return operation_response(
            "UpdateItem",
            [response_message("UpdateItem", "Error", "ErrorInvalidArgument", "<m:Items/>")],
        )
    messages = []
    for change in item_changes if item_changes is not None else ():
        if local_name(change.tag) == "ItemChange":
            messages.append((yield from _apply_item_change(ctx, change)))
    return operation_response("UpdateItem", messages)


# --------------------------------------------------------------------------- #
# A draft's edit in three phases
# --------------------------------------------------------------------------- #
#
# An edit that changes what a draft's MIME says (its body, subject, recipients, importance ...)
# rewrites the MIME from the draft's rows (:func:`~pyexchangeserver.compose.refresh_mime`: every
# file read and base64-encoded again), and did so inside the request's write transaction, so every
# other writer waited for as long as a draft of megabytes takes to compose. The edit is now prepared
# before the transaction opens, by the transport (the :class:`~.base.Preparer` registered with the
# handler; the plan, its read and its re-check are :mod:`.draftplan`'s, shared with
# CreateAttachment and DeleteAttachment):
#
# * READ (:func:`_read_step`, a read-only session, short): each ItemChange as the handler will
#   meet it -- the draft found with the caller's rights (impersonation resolved), the ChangeKey
#   judged by the ConflictResolution, whether the change rewrites the MIME -- and what the
#   message will weigh (the columns' lengths and the new body). The first draft is always prepared;
#   the next ones only while they stay under :data:`~.draftplan.PLANNED_TOGETHER_BYTES`; a second
#   change of one draft is made in its turn, in the transaction, as it always was.
# * LOAD (:func:`_load_step`): the request takes its large-message slot, waiting for it with no
#   transaction open, and only then reads each draft as plain data.
# * COMPUTE (:func:`_compute_step`, no session): the change applied to a transient copy of the
#   draft, exactly as the handler applies it to the rows, and the draft's new MIME composed once.
# * COMMIT (the handler, the write transaction): the item is found again and its ChangeKey judged
#   again, as ever. The planned MIME is stored while the draft still has the change number and the
#   owner address it was made for (:func:`~.draftplan.stands`), with the rows and the change
#   number the edit takes; else the MIME is composed again from the rows as they are, which is
#   what every edit did, and the log says so. A ChangeKey that went stale meanwhile is
#   ErrorIrresolvableConflict, as it would be had the other request come first; a draft that was
#   sent or deleted is ErrorItemNotFound.


@dataclass(frozen=True, slots=True)
class _Planned:
    """An ItemChange that rewrites a draft's MIME: the change, the draft (``item_id``) and about
    what its message will weigh. The load step adds ``snapshot``, the draft read as plain data
    (None: it has gone since)."""

    change: Element
    item_id: int
    size: int
    snapshot: outgoing.DraftSnapshot | None = None


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found for an UpdateItem that rewrites drafts' MIME."""

    changes: tuple[_Planned, ...]


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`: each draft's new MIME, by its item id (a
    draft that has gone, or whose plan could not be made, has none). The handler takes a plan out
    as it uses it."""

    plans: dict[int, draftplan.DraftPlan]


def _message_edit(
    updates: Element, message_class: str, body: str | None, flag: str | None
) -> tuple[dict[str, object], dict[str, str | None], _RecipientEdits] | None:
    """What an ItemChange to a draft changes, as the handler works it out (:func:`_changes_for`),
    when it changes what the draft's MIME says; None when it does not, or the handler will refuse
    it (an error it answers with a code of its own)."""
    try:
        columns, properties, _attendees, recipients = _changes_for(
            updates, message_class, body or "", flag, _UpdateZones(), sent=False, quiet=True
        )
    except _FieldError:
        return None
    if MIME_COLUMNS & columns.keys() or MIME_PROPERTY_KEYS & properties.keys() or recipients:
        return columns, properties, recipients
    return None


def _read_step(rc: EwsReadContext) -> _Facts | None:
    """The transport's READ: the ItemChanges of an UpdateItem that rewrite a draft's MIME.

    Only an edit that is saved is prepared: one that sends the message composes it in its slot
    after the edit's transaction, with no MIME to write. A change the handler will
    answer with an error (an item that is not found or that the caller may not write, a ChangeKey
    judged stale by the ConflictResolution, a field it refuses) or that leaves the MIME as it is
    (a flag, a read mark) is the handler's alone. Reads only, so ``rc.session`` may be read-only.

    The reading is a guess, and a request it cannot make one of is the handler's: UpdateItem is
    most of what a Mac sends (calendar, contacts, flags), and none of it may fail here."""
    try:
        return _read_changes(rc)
    except Exception:  # noqa: BLE001 - a guess: the handler meets what it cannot read
        logger.debug("the drafts of an UpdateItem could not be read in advance", exc_info=True)
        return None


def _read_changes(rc: EwsReadContext) -> _Facts | None:
    disposition = rc.request.get("MessageDisposition")
    if disposition is not None and disposition not in ("SaveOnly",):
        return None
    item_changes = first_child(rc.request, "ItemChanges")
    planned: list[_Planned] = []
    seen: set[int] = set()
    together = 0
    for change in item_changes if item_changes is not None else ():
        if local_name(change.tag) != "ItemChange":
            continue
        node = next(iter(references(change)), None)
        updates = first_child(change, "Updates")
        if node is None or updates is None:
            continue
        ref = resolve(rc.session, rc.mailbox, rc.access, node, Right.WRITE)
        item = ref.item
        if item is None or ref.occurrence is not None or item.id in seen:
            continue
        if change_key_conflicts(node, item.change_number, rc.request.get("ConflictResolution")):
            continue
        if not draftplan.plannable(item):
            continue
        flag = next((p.value_text for p in item.properties if p.prop_key == FLAG_KEY), None)
        edit = _message_edit(updates, item.message_class, item.body, flag)
        if edit is None:
            continue
        columns, _properties, _recipients = edit
        sizes = outgoing.draft_sizes(rc.session, item.id)
        size = sizes.wire(body=len(str(columns["body"] or "")) if "body" in columns else None)
        if planned and together + size > draftplan.PLANNED_TOGETHER_BYTES:
            continue
        together += size
        seen.add(item.id)
        planned.append(_Planned(change, item.id, size))
    return _Facts(tuple(planned)) if planned else None


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-message slot is taken by: all the drafts together (they are
    prepared, and held, together). What the transport waits for the slot by, on the event loop."""
    return sum(p.size for p in facts.changes)


def _load_step(facts: _Facts, reader: sessionmaker[Session], held: ExitStack) -> _Facts:
    """LOAD: the request takes its large-message slot, then reads each draft (a message of 1 MiB
    or more has waited for a slot with no transaction open already, and holds it, on ``held``,
    until the write transaction is over). A draft that has gone since the read step is left without
    a snapshot: the handler answers ErrorItemNotFound for it."""
    held.enter_context(large_message_slot(_slot_size(facts), wait=True))
    return _Facts(
        tuple(
            replace(p, snapshot=draftplan.read_snapshot(reader, p.item_id)) for p in facts.changes
        )
    )


def _plan_edit(snapshot: outgoing.DraftSnapshot, change: Element) -> draftplan.DraftPlan | None:
    """The plan for a draft with an ItemChange applied: the very changes the handler works out,
    made to a transient copy of the draft in the order the handler makes them (the stored
    properties, the recipient lists, the columns), and its MIME composed from the result as
    :func:`~pyexchangeserver.compose.refresh_mime` composes it. None when the change turns out to
    write no MIME."""
    updates = first_child(change, "Updates")
    if updates is None:
        return None
    flag = next((p.value_text for p in snapshot.properties if p.prop_key == FLAG_KEY), None)
    edit = _message_edit(updates, snapshot.message_class, snapshot.body, flag)
    if edit is None:
        return None
    columns, properties, recipients = edit
    draft = outgoing.draft_from_snapshot(snapshot)
    if properties:
        fieldmaps.apply_property_changes(draft, properties)
    for kind, (rows, append) in recipients.items():
        set_recipients(draft, kind, rows, append=append)
    for name, value in columns.items():
        setattr(draft, name, value)
    if not refresh_mime(draft.folder.mailbox, draft):
        return None
    mime = draft.mime_blob
    assert mime is not None
    return draftplan.DraftPlan(snapshot.change_number, snapshot.owner_address, mime, Mime(mime))


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE, with no session: each draft's new MIME, composed once. The slot is held on
    ``held`` (:func:`_load_step`). An edit whose preparation fails is left to the handler, which
    meets the same error in its transaction."""
    plans: dict[int, draftplan.DraftPlan] = {}
    for planned in facts.changes:
        if planned.snapshot is None:
            continue
        try:
            plan = _plan_edit(planned.snapshot, planned.change)
        except Exception:  # noqa: BLE001 - the handler meets it where it always did
            logger.warning("the MIME of an edited draft could not be prepared", exc_info=True)
            continue
        if plan is not None:
            plans[planned.item_id] = plan
    return _Prepared(plans)


def _refresh(ctx: EwsContext, item: Item) -> tuple[bytes | Mime, int] | None:
    """:func:`~pyexchangeserver.compose.refresh_mime` for the handler: the draft's MIME written
    from its rows, as ``(what the row is given, its size)``, or None when it is not rewritten.
    The plan the request's preparation made is stored while it stands for the draft as it is
    (:func:`.draftplan.stands`), else the MIME is composed here."""
    prepared = ctx.prepared
    plan = prepared.plans.pop(item.id, None) if isinstance(prepared, _Prepared) else None
    if plan is not None and draftplan.stands(plan, item, ctx.mailbox, "UpdateItem"):
        stored = as_stored(plan.mime, plan.cut)
        item.mime_blob = stored
        item.size = len(plan.mime)
        return stored, item.size
    if refresh_mime(ctx.mailbox, item):
        assert item.mime_blob is not None
        return item.mime_blob, item.size
    return None


@operation(
    "UpdateItem",
    preparer=Preparer(read=_read_step, compute=_compute_step, load=_load_step, weigh=_slot_size),
    steps=_update_item_steps,
)
def handle_update_item(ctx: EwsContext) -> str:
    """:func:`_update_item_steps` run to its end in this thread, which waits in itself for the
    large-message slot a large draft needs (a handler a test calls). The transport runs the steps
    and waits for the slot on the event loop."""
    return run_blocking(_update_item_steps(ctx))
