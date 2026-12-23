"""The shared meeting workflow over the stored ``eas:Calendar`` property bag.

Both protocol front-ends project meetings onto the same stored item, so the
protocol-independent logic lives here (like :mod:`.delivery`) rather than in
either protocol package:

* Organizer side — :func:`mark_meeting` fills the server-owned meeting
  identity (organizer = mailbox owner, UID, MeetingStatus) and
  :func:`enqueue_invite` queues the iMIP ``REQUEST``/``CANCEL`` to the
  attendees; :func:`make_meeting` is both. A meeting can be saved without being
  sent (:func:`mark_meeting` alone -- EWS ``SendToNone``): it is the organizer's
  meeting all the same, and what records that its REQUEST has not gone out is
  :data:`INVITED_KEY`. Used by the EAS Sync Add ([MS-ASCAL] 16.1) and the EWS
  CreateItem/UpdateItem/DeleteItem meeting paths ([MS-OXWSMTGS]).
* Attendee side — :func:`materialise_appointment` /
  :func:`decline_appointment` turn a stored meeting request
  (:data:`MEETING_REQUEST_CLASS`) into the calendar appointment (or remove
  it) and :func:`enqueue_reply` queues the iMIP ``REPLY`` to the organizer.
  Used by the EAS MeetingResponse command and the EWS AcceptItem /
  TentativelyAcceptItem / DeclineItem response objects.

This module imports only :mod:`.content`, :mod:`.store`, and :mod:`.delivery`
(a peer lower layer, for handing an invite to a local attendee) — never the EAS
or EWS packages (which both import it), so the few tiny EAS-format helpers it
needs are restated here with cross-references, mirroring :mod:`.delivery`.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload, sessionmaker, undefer

from .content import allday, calspan, timefmt
from .content.calzone import (
    CalendarZone,
    iana_for_zone,
    utc_to_local_compact,
    year_changes,
    year_runs,
    zone_from_blob,
)
from .content.imip import (
    OccurrenceOverride,
    Online,
    Party,
    build_meeting_email,
    build_vcalendar,
    meeting_body_text,
)
from .content.recurrence import (
    Recurrence,
    canonical_instance_id,
    last_start_bound,
    parse_instant,
    recurrences_equal,
    starting_date,
    to_rrule,
)
from .content.textconv import html_plain_text, tidy_plain
from .content.wintz import (
    TimeZoneRules,
    build_vtimezone,
    decode_timezone_blob,
    local_compact,
    tzid_for,
)
from .delivery import (
    DayName,
    PreparedDelivery,
    SeriesKept,
    absorb_single_days,
    calendar_copy_subject,
    calendar_copy_text,
    copy_about,
    guest_recipients,
    meeting_by_uid,
    orphan_instance,
    prepare_delivery,
    put_the_day_on,
    repeats,
    spoken_of,
    store_delivery,
)
from .store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_item,
    delete_item,
    move_item,
    session_scope,
    touch_item,
    update_item,
    user_by_address,
)
from .store.blobstore import Mime, as_stored
from .store.service import folder_by_role

if TYPE_CHECKING:
    # (imported where it is used: pendingsend loads the submission code, and with it the EAS
    # package, which this layer must not load -- tests/rules/test_delivery_rules.py pins it)
    from .pendingsend import ComposeSpec, Turn

logger = logging.getLogger(__name__)

#: MAPI PtypString — the property type the EAS data classes store PIM text under.
PT_UNICODE = 0x1F

#: Recurrence JSON property key — the canonical definition; re-exported by
#: :mod:`pyexchangeserver.eas.dataclasses.calendar` (which documents the model).
RECURRENCE_KEY = "eas:Calendar:_recurrence"

#: Per-occurrence exceptions JSON property key ([MS-ASCAL] 2.2.2.20) — same value as
#: ``EXCEPTIONS_KEY`` in :mod:`pyexchangeserver.eas.dataclasses.calendar`, restated
#: here (like ``RECURRENCE_KEY``) so this lower layer needs no EAS-package import.
EXCEPTIONS_KEY = "eas:Calendar:_exceptions"

#: The structured airsyncbase:Location ([MS-ASAIRS] 2.2.2.27) sub-fields as a JSON object,
#: and the scalar calendar:Location ([MS-ASCAL] 2.2.2.19) text — the canonical keys,
#: re-exported by :mod:`pyexchangeserver.eas.dataclasses.calendar`. EAS 16.x clients write
#: the former, <16 clients / EWS the latter; :func:`location_text` reads both.
LOCATION_KEY = "eas:Calendar:_location"
SCALAR_LOCATION_KEY = "eas:Calendar:Location"

#: The online-meeting facts of a meeting ([MS-OXWSMTGS] 2.2.4.6 ConferenceType, IsOnlineMeeting,
#: MeetingWorkspaceUrl, NetShowUrl) and its EnhancedLocation (2.2.4.12, JSON: DisplayName,
#: Annotation, PostalAddress). Bag-only rows: no [MS-ASCAL] tag carries them. The first four ride an
#: invitation as [MS-OXCICAL] X-MS-OLK-CONFTYPE / -CONFCHECK / -MWSURL / -NETSHOWURL
#: (2.1.3.1.1.20.53 / .52 / .55 / .56); [MS-OXCICAL] defines no property for the EnhancedLocation.
CONFERENCE_TYPE_KEY = "eas:Calendar:_conference_type"
ONLINE_MEETING_KEY = "eas:Calendar:_online_meeting"
MWS_URL_KEY = "eas:Calendar:_mws_url"
NETSHOW_URL_KEY = "eas:Calendar:_netshow_url"
ENHANCED_LOCATION_KEY = "eas:Calendar:_enhanced_location"

#: When each attendee last answered, as a JSON object lower-cased address -> compact UTC. It
#: backs EWS ``t:LastResponseTime`` (the EAS Attendee has no such field) and sits in the bag
#: beside ``Recipient.attendee_status``, which holds the answer itself.
RESPONSE_TIMES_KEY = "eas:Calendar:_responses"

#: iMIP PARTSTAT -> ``Recipient.attendee_status`` ([MS-ASCAL] 2.2.2.5 AttendeeStatus:
#: 2 tentative, 3 accept, 4 decline). 5 (not responded) is what an attendee reads as until
#: one of these arrives; any other PARTSTAT (NEEDS-ACTION, DELEGATED) changes nothing.
ATTENDEE_STATUS_BY_PARTSTAT = {"TENTATIVE": 2, "ACCEPTED": 3, "DECLINED": 4}

#: ``Recipient.attendee_status`` of an attendee who has not answered ([MS-ASCAL] 2.2.2.5: 5;
#: EWS ResponseTypeType NoResponseReceived) -- what every attendee goes back to when the
#: organizer's change moves the meeting. (An attendee nobody has heard from yet -- a fresh
#: invitation, a newly added invitee -- has NO stored status and is served as
#: :data:`ATTENDEE_UNKNOWN`; see :func:`served_attendee_status`.)
ATTENDEE_NOT_RESPONDED = 5
#: What the organizer's copy shows for an attendee with no answer yet: [MS-ASCAL] 2.2.2.5
#: AttendeeStatus 0 ("Response unknown"; EWS ResponseTypeType Unknown), as Exchange serves a
#: fresh invitation.
ATTENDEE_UNKNOWN = 0
_ANSWERED_STATUSES = frozenset(ATTENDEE_STATUS_BY_PARTSTAT.values())

#: The new time each attendee proposes for the meeting, as a JSON object lower-cased address ->
#: ``[start, end, dtstamp]`` (compact UTC; the DTSTAMP is the proposing message's). The analogue of
#: the attendee row's PidTagRecipientProposed / ProposedStartTime / ProposedEndTime
#: ([MS-OXOCAL] 2.2.4.10.4-6, 3.1.4.8.5.3): set by a COUNTER, undone by a later answer that
#: proposes nothing, voided with the answers when the organizer moves the meeting. It backs EWS
#: ``t:Attendee`` ProposedStart / ProposedEnd (Exchange 2013+; the EAS Attendee has no such field).
#: A proposal for ONE occurrence of a series is kept beside them under ``"address|InstanceId"``
#: (canonical compact UTC), as the reply marks are: the value is carried by "the single-instance
#: Meeting object or Exception object" ([MS-OXOCAL] 2.2.4.10.5). Bag-only.
PROPOSALS_KEY = "eas:Calendar:_proposals"

#: The version (SEQUENCE, DTSTAMP) of the answer each attendee last gave, as a JSON object:
#: lower-cased address -> ``[sequence | null, dtstamp]`` for the whole meeting, and
#: ``"address|InstanceId"`` for one occurrence of it. A REPLY older than the one recorded is
#: outdated and changes nothing ([MS-OXOCAL] 3.1.4.8.5.2, 3.1.5.2). Bag-only.
REPLY_MARKS_KEY = "eas:Calendar:_reply_marks"

#: The SEQUENCE of the latest message about the WHOLE series that went to every attendee (an
#: occurrence's message does not count): an answer to an older one answers an older meeting.
#: Bag-only, written by :func:`enqueue_invite`.
SERIES_SEQUENCE_KEY = "eas:Calendar:_series_seq"

#: Whether the organizer's REQUEST has been sent to the attendees -- the analogue of
#: PidLidFInvited ([MS-OXOCAL] 2.2.4.4: "whether invitations have been sent for the meeting";
#: once TRUE it MUST NOT be changed): ``"1"`` once :func:`enqueue_invite` has queued a REQUEST to
#: attendees, ``"0"`` on a meeting that was saved without one (:func:`mark_meeting`; EWS
#: ``SendToNone``). ABSENT on a meeting stored before the flag existed: those read as sent when
#: they list attendees (see :func:`meeting_request_was_sent`). Bag-only; backs EWS
#: ``t:MeetingRequestWasSent``.
INVITED_KEY = "eas:Calendar:_invited"

#: Message class of a stored inbound meeting invitation (see :mod:`.delivery`).
MEETING_REQUEST_CLASS = "IPM.Schedule.Meeting.Request"
#: The class of a received meeting cancellation message ([MS-OXWSMTGS] MeetingCancellation).
MEETING_CANCELLATION_CLASS = "IPM.Schedule.Meeting.Canceled"

#: ResponseType of the organizer's own copy ([MS-ASCAL] 2.2.2.40: 1 = Organizer).
_RESPONSE_ORGANIZER = 1

#: ResponseType values a MeetingResponse writes on the attendee's copy ([MS-ASCAL] 2.2.2.40);
#: 5 (not responded) is what a freshly placed invitation reads as.
RESPONSE_TENTATIVE = 2
RESPONSE_ACCEPTED = 3
RESPONSE_DECLINED = 4
RESPONSE_NOT_RESPONDED = 5

#: Per-occurrence SEQUENCE JSON property key (canonical InstanceId -> the SEQUENCE of the latest
#: one-occurrence REQUEST that carried it) -- the same value as ``INSTANCE_SEQUENCE_KEY`` in
#: :mod:`.delivery`, which writes it.
INSTANCE_SEQUENCE_KEY = "eas:Calendar:_instance_seq"

#: MeetingStatus bit flags ([MS-ASCAL] 2.2.2.29): 1 = organizer's meeting,
#: 3 = received (attendee) copy, 5/7 = the cancelled forms of each.
MEETING_BIT = 1
RECEIVED_BIT = 2
CANCELLED_BIT = 4
MEETING_ORGANIZER = MEETING_BIT
MEETING_ATTENDEE = MEETING_BIT | RECEIVED_BIT

#: Calendar properties the ATTENDEE owns on their copy of a meeting -- an invitation never writes
#: them -- so rebuilding the copy from a (re-)sent invitation leaves them as they were: the
#: reminder they set (EAS ``Reminder``; it backs EWS ``ReminderIsSet`` /
#: ``ReminderMinutesBeforeStart``). Their categories live outside the ``eas:Calendar:`` namespace
#: the rebuild clears (``store.CATEGORIES_KEY``), so they were never at risk. Restated as
#: ``_USER_OWNED_TAGS`` in :mod:`.delivery`, which rebuilds the auto-placed copy.
USER_OWNED_CALENDAR_TAGS = ("Reminder",)

#: Calendar properties carried from a meeting request onto the appointment an
#: accept/tentative response materialises.
_CARRIED = (
    "StartTime",
    "EndTime",
    "Location",
    "UID",
    "OrganizerEmail",
    "OrganizerName",
    "AllDayEvent",
    "Sequence",
    "_invited",
    # The organizer's own TZID spelling, and which occurrence a one-occurrence REQUEST is about:
    # the REPLY to either names the occurrence in the organizer's form (enqueue_reply).
    "_tzid",
    "_name_zone",
    "RecurrenceId",
    # What the invite carried for the attendee's copy: its reminder and privacy class, and when
    # the organizer sent it (the second key of the iTIP order, after SEQUENCE).
    "Reminder",
    "Sensitivity",
    "_dtstamp",
    # The busy status the organizer intends the copy to have once accepted: an answer given from
    # the calendar copy (the iPhone's Calendar app) reads it off the copy.
    "IntendedBusyStatus",
    # The online-meeting facts of the invitation (X-MS-OLK-*): the Meeting object copies them
    # from the request ([MS-OXOCAL] 3.1.4.7.2.2, [MS-OXCICAL] 2.1.3.1.1.20.52-56).
    "_conference_type",
    "_online_meeting",
    "_mws_url",
    "_netshow_url",
    # Whether the organizer asked for answers: the Meeting object copies it from the request
    # ([MS-OXOCAL] 3.1.4.7.2.2 / 2.2.1.36 PidTagResponseRequested), as the auto-placed copy does.
    "ResponseRequested",
)


def _key(tag: str) -> str:
    return f"eas:Calendar:{tag}"


def _prop(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def calendar_prop(item: Item, tag: str) -> str | None:
    """The stored ``eas:Calendar:{tag}`` property value, or None."""
    return _prop(item, _key(tag))


def anchor_zone(item: Item) -> CalendarZone | None:
    """The zone an all-day appointment's dates are turned into instants in: what it stores, else
    what the Mac recorded for it, else None (UTC); see :func:`.content.allday.anchor_zone`."""
    start = calendar_prop(item, "StartTime") or ""
    return allday.anchor_zone(
        calendar_prop(item, "Timezone"),
        _prop(item, allday.APPLE_ZONE_KEY),
        int(start[:4]) if start[:4].isdigit() else _created_of(item).year,
    )


def _created_of(item: Item) -> datetime:
    """The instant ``item`` was created: the one stable thing an appointment with no times can be
    placed by. A row that was never stored has no creation instant yet -- it is being created
    now, which is the only time that can be said of it."""
    return item.created_at or _now()


def stored_times(item: Item) -> tuple[str, str]:
    """The ``(StartTime, EndTime)`` of an appointment, as stored (an all-day one as stored too).

    An appointment is created with both ends: :func:`ensure_times` stores what a client left
    out. A row written before that, which has neither or only one, is completed from what the
    row holds -- its other end, else its creation instant (:func:`..content.calspan.complete_span`)
    -- and never from the clock: asked twice, a meeting says the same time twice, and an update
    that changes nothing else is not read as a move.
    """
    start, end = calendar_prop(item, "StartTime"), calendar_prop(item, "EndTime")
    if start and end:
        return start, end
    return calspan.complete_span(
        start,
        end,
        created=_created_of(item),
        all_day=calendar_prop(item, "AllDayEvent") == "1",
        zone=anchor_zone(item),
    )


def ensure_times(item: Item) -> bool:
    """Store the Start / End a client left out of a NEW appointment; whether anything was stored.

    [MS-OXOCAL] 2.2.1.5 / 2.2.1.6: an appointment has both (Start <= End). The EWS schemas let a
    CreateItem omit them, and an EAS Add can leave them out or send them empty, so the server
    keeps its own, ONCE, in the one rule of :func:`..content.calspan.complete_span`: the other
    end, else the creation instant. Called when a client CREATES an appointment (a Change that
    clears a time is not a create: the row is read through :func:`stored_times`, which derives
    the same values); the caller flushes. A value the client did send is never touched.
    """
    start, end = calendar_prop(item, "StartTime"), calendar_prop(item, "EndTime")
    if start and end:
        return False
    first, last = stored_times(item)
    if not start:
        _set_prop(item, "StartTime", first)
    if not end:
        _set_prop(item, "EndTime", last)
    return True


def item_times(item: Item) -> tuple[str, str]:
    """The ``(StartTime, EndTime)`` of an appointment, an all-day one as its DATES.

    A row from before the date model keeps its own local-midnight instants (a Mac's
    ``20261021T230000Z`` for 22 October in London), and a message that spells the event as dates
    must write the 22nd, not the 21st
    (:func:`~pyexchangeserver.content.allday.floating_span`); everything else is as stored. A
    recurring series is left as stored: its occurrences' keys (InstanceIds, an exception's times)
    were stepped from those very instants, so only ``pyexchange-admin repair-all-day`` can move
    the whole series at once. An end the row lacks is :func:`stored_times`'s.
    """
    start, end = stored_times(item)
    if calendar_prop(item, "AllDayEvent") == "1" and not _prop(item, RECURRENCE_KEY):
        return allday.floating_span(start, end, anchor_zone(item))
    return start, end


def _set_prop(item: Item, tag: str, value: str) -> None:
    key = _key(tag)
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    item.properties.append(ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value))


def _uni(key: str, value: str) -> ItemProperty:
    return ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)


def _set_prop_by_key(item: Item, key: str, value: str) -> None:
    """Set (updating in place, else appending) an item property by its full key."""
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    item.properties.append(_uni(key, value))


def _load_exceptions_json(raw: str | None) -> dict[str, object]:
    """Parse an ``EXCEPTIONS_KEY`` JSON blob to a dict, never raising.

    A corrupt or non-object row logs a warning and reads as no exceptions — this
    load runs on every re-accept/refresh merge, and a raise would 500-loop the
    device (the B3.0/B3.1 robustness mandate: a corrupt row must never raise).
    """
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("ignoring corrupt %s during appointment refresh merge", EXCEPTIONS_KEY)
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _merge_exceptions(stored_raw: str | None, inbound_raw: str | None) -> dict[str, object]:
    """``existing | inbound`` exception entries, inbound winning per canonical InstanceId."""
    merged = _load_exceptions_json(stored_raw)
    merged.update(_load_exceptions_json(inbound_raw))
    return merged


def _now() -> datetime:
    """The current UTC instant -- this module's one clock, so a test can freeze it (like
    ``eas.commands.sync._now``) when "has this meeting already happened?" matters."""
    return datetime.now(UTC)


def _now_compact() -> str:
    """The current UTC time in the EAS compact dateTime (yyyyMMddTHHmmssZ).

    Same as :func:`pyexchangeserver.eas.dataclasses.timezone.now_utc_compact`,
    restated so this module stays outside the EAS package (see module docstring).
    """
    return _now().strftime("%Y%m%dT%H%M%SZ")


def _utc_blob() -> str:
    """The UTC TIME_ZONE_INFORMATION blob — the all-zero struct (Bias 0, no DST).

    Byte-identical to :func:`pyexchangeserver.eas.dataclasses.timezone.utc_blob`
    (172 zero bytes), restated for the same layering reason as :func:`_now_compact`.
    """
    return base64.b64encode(b"\x00" * 172).decode("ascii")


def _local_mailbox(session: Session, address: str) -> Mailbox | None:
    """The local mailbox for ``address``, or None if it is a remote recipient.

    Same lookup :func:`pyexchangeserver.smtp.submission._local_mailbox` uses.
    """
    user = user_by_address(session, address)
    if user is None:
        return None
    return session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))


def _is_appointment(item: Item) -> bool:
    cls = item.message_class
    return cls == "IPM.Appointment" or cls.startswith("IPM.Appointment.")


def meeting_status(item: Item) -> int:
    """The item's parsed MeetingStatus (0 for a non-appointment or unset/garbage)."""
    if not _is_appointment(item):
        return 0
    text = (calendar_prop(item, "MeetingStatus") or "").strip()
    return int(text) if text.isdigit() else 0


def is_organizer_meeting(item: Item) -> bool:
    """The item is a meeting organized from its own mailbox (cancelled or not).

    Organizer = the meeting bit set without the received bit — an attendee's
    materialised copy (MeetingStatus 3/7) is never eligible for organizer
    fan-out (invites, updates, cancellations).
    """
    status = meeting_status(item)
    return bool(status & MEETING_BIT) and not status & RECEIVED_BIT


def invitations_pending(item: Item) -> bool:
    """A meeting this mailbox organizes whose REQUEST has never been sent (saved, not sent yet).

    [MS-OXOCAL] 3.1.4.2: the organizer's meeting with PidLidFInvited FALSE -- "a Meeting Request
    object has never been sent" -- which nobody but the organizer holds. Only a flag written
    ``"0"`` says so: a meeting stored before the flag existed is not pending.
    """
    return is_organizer_meeting(item) and _prop(item, INVITED_KEY) == "0"


def meeting_request_was_sent(item: Item) -> bool:
    """Whether the organizer's meeting has been sent to its attendees (EWS
    ``t:MeetingRequestWasSent``, [MS-OXWSMTGS] 2.2.4.6; PidLidFInvited, [MS-OXOCAL] 2.2.4.4).

    The stored flag where there is one. A meeting stored before the flag existed has none, and
    reads as sent when it lists attendees -- as it was served until then. Not the organizer's
    meeting (a personal appointment, an attendee's copy): False.
    """
    if not is_organizer_meeting(item):
        return False
    flag = _prop(item, INVITED_KEY)
    if flag is not None:
        return flag == "1"
    return any(r.recipient_type == RecipientType.TO for r in item.recipients)


def served_attendee_status(item: Item, recipient: Recipient) -> int | None:
    """The AttendeeStatus ([MS-ASCAL] 2.2.2.5) / ResponseType shown for ``recipient`` on ``item``.

    The stored answer when there is one (2 tentative, 3 accept, 4 decline, 5 not responded after a
    reschedule). An attendee nobody has heard from has none stored, and on a meeting this mailbox
    ORGANIZES (:func:`is_organizer_meeting`, cancelled or not) that reads as
    :data:`ATTENDEE_UNKNOWN` (0), as Exchange serves a fresh invitation -- chosen at serve time so
    meetings that already exist get it too. An attendee's OWN copy of someone else's meeting, and a
    personal appointment, keep serving no status. Not an answer, so it never carries a
    last-response time.
    """
    status = recipient.attendee_status
    if status is None and is_organizer_meeting(item):
        return ATTENDEE_UNKNOWN
    return status


def served_response_type(item: Item, entry: Mapping[str, object] | None = None) -> int | None:
    """The ResponseType ([MS-ASCAL] 2.2.2.40) the mailbox's owner has to ``item``, or None.

    1 (Organizer) on a meeting this mailbox organizes. On an attendee's copy of someone else's
    meeting, the answer stored on it (``eas:Calendar:ResponseType``: 2 tentative, 3 accept,
    4 decline), 5 (not responded) until one is given -- also where nothing is stored, as a
    placed invitation always reads. ``entry`` is the stored exception of ONE occurrence of a
    recurring copy: the occurrence answered individually has its own, and anything else shows the
    series'. EWS ``t:MyResponseType`` and the EAS ``calendar:ResponseType`` (and its twin in each
    ``calendar:Exception``) read these same stored values. A personal appointment has none.
    """
    if is_organizer_meeting(item):
        return _RESPONSE_ORGANIZER
    if not meeting_status(item) & RECEIVED_BIT:
        return None
    own = entry.get("ResponseType") if entry is not None else None
    for stored in (own, calendar_prop(item, "ResponseType")):
        text = str(stored).strip() if stored is not None else ""
        if text.isdigit() and int(text) in (
            RESPONSE_TENTATIVE,
            RESPONSE_ACCEPTED,
            RESPONSE_DECLINED,
            RESPONSE_NOT_RESPONDED,
        ):
            return int(text)
    return RESPONSE_NOT_RESPONDED


def _sequence(item: Item) -> int:
    """The stored iMIP SEQUENCE (0 when absent or non-numeric).

    Inbound SEQUENCE values are stored verbatim, so a garbage
    value reads as 0 rather than raising — the isdigit-or-0 guard mirrors
    :func:`meeting_status`.
    """
    text = (calendar_prop(item, "Sequence") or "").strip()
    return int(text) if text.isdigit() else 0


def _instance_sequence(item: Item, instance_id: str) -> int:
    """The SEQUENCE of the latest one-occurrence REQUEST for ``instance_id`` (0 when none came).

    Recorded on the attendee's copy by :mod:`.delivery`; the series' own SEQUENCE
    (:func:`_sequence`) may be older than the version the organizer last sent that occurrence.
    """
    loaded = _load_exceptions_json(_prop(item, INSTANCE_SEQUENCE_KEY))
    value = loaded.get(instance_id)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def bump_sequence(item: Item) -> None:
    """Increment the meeting's stored iMIP SEQUENCE (organizer reschedule/cancel).

    The sequence lives bag-only under ``eas:Calendar:Sequence`` — never a declared
    wire-schema field, which the EAS 16.x flat-replace delete-on-omit loop would
    wipe on every meeting edit, silently resetting outbound SEQUENCE and
    reintroducing the wrong-meeting-time bug. RFC 5546 §2.1.4: every organizer-side
    change bumps it so external attendees (Google/Outlook.com) apply the reschedule
    (or cancellation) instead of discarding it as a duplicate.
    """
    _set_prop(item, "Sequence", str(_sequence(item) + 1))


# --------------------------------------------------------------------------- #
# The text an invite carries: LOCATION and DESCRIPTION
# --------------------------------------------------------------------------- #


def location_text(item: Item) -> str:
    """The appointment's location as one display string — the single resolution rule.

    A 16.x client stores the structured ``airsyncbase:Location`` (JSON under
    :data:`LOCATION_KEY`); its ``DisplayName`` is the text. An EWS client or a <16
    EAS client stores the scalar :data:`SCALAR_LOCATION_KEY` instead, which is the
    fallback when there is no structured DisplayName. Everything that needs "where is
    this meeting" as one string (the iMIP ``LOCATION`` of every REQUEST/CANCEL, change
    detection) reads it through here, so the two stores can never disagree about it.

    A meeting an EWS client gave only an EnhancedLocation (Exchange 2013+, ``t:EnhancedLocation``)
    is held at that location's ``DisplayName``: the invitation's LOCATION is the one place
    [MS-OXCICAL] has for where the meeting is.
    """
    name = _display_name_in(_prop(item, LOCATION_KEY))
    if name:
        return name
    scalar = (_prop(item, SCALAR_LOCATION_KEY) or "").strip()
    return scalar or _display_name_in(_prop(item, ENHANCED_LOCATION_KEY))


def location_changes(scalar: str | None, structured_json: str | None) -> dict[str, str | None]:
    """The stored keys one write of a location sets: the scalar text AND the structured
    ``DisplayName`` the 16.x phone shows first, so the two stores can never disagree about it.

    ``structured_json`` is the item's stored ``airsyncbase:Location`` (a JSON object of its
    populated sub-fields) or None. Every other sub-field (Street, City, coordinates ...) is kept
    as the phone sent it; only DisplayName follows the write. ``scalar`` None or empty is a clear:
    the scalar goes and so does DisplayName; the structured row itself goes when nothing is left.
    The Mac's UpdateItem/CreateItem and the web editor write a location through here
    (the web's text is already one trimmed line, so ``strip`` is a no-op there).
    """
    try:
        loaded = json.loads(structured_json) if structured_json else {}
    except ValueError:
        loaded = {}
    fields: dict[str, object] = loaded if isinstance(loaded, dict) else {}
    text = (scalar or "").strip()
    if text:
        fields["DisplayName"] = text
    else:
        fields.pop("DisplayName", None)
    return {
        SCALAR_LOCATION_KEY: scalar or None,
        LOCATION_KEY: json.dumps(fields) if fields else None,
    }


def _display_name_in(raw: str | None) -> str:
    """The ``DisplayName`` of a stored location JSON (structured or enhanced), else ``""``."""
    if not raw:
        return ""
    try:
        fields = json.loads(raw)
    except ValueError:
        return ""
    name = fields.get("DisplayName") if isinstance(fields, dict) else None
    return name.strip() if isinstance(name, str) else ""


_BODY_PLAIN = 1
_BODY_HTML = 2


def plain_text(body: str, body_type: int | None) -> str:
    """A body as plain text for an iMIP ``DESCRIPTION``.

    Plain (Type 1) passes through; HTML (Type 2) is converted by the one converter every body
    surface shares (:func:`pyexchangeserver.content.textconv.html_to_text`: head/style/script
    content dropped, entities decoded, paragraphs and line breaks kept, list items bulleted, a
    link's target printed after its text), so an invite's DESCRIPTION reads as the same notes do
    on every other surface; RTF/MIME bodies yield nothing -- raw RTF in a calendar invite is
    noise, and an appointment never carries MIME. Line ends are normalised, trailing spaces and
    runs of blank lines tidied.

    The tidying makes no object per line (:class:`pyexchangeserver.content.textconv.TextTidy`):
    a body of tens of MiB of short lines cost up to 21 x its size in memory when every line was a
    string of its own.
    """
    kind = body_type or _BODY_PLAIN
    if kind == _BODY_HTML:
        return html_plain_text(body)
    if kind == _BODY_PLAIN:
        return tidy_plain(body)
    return ""


def plain_text_within(body: str, body_type: int | None, max_bytes: int) -> str | None:
    """:func:`plain_text` of ``body``, or None when it is longer than ``max_bytes`` in UTF-8.

    For a caller that refuses a text of that length: the body is read only as far as it takes to
    tell, and not made into a text of tens of MiB first. What it answers is exactly what
    ``plain_text`` and a count of the bytes would (None when, and only when, the count is over),
    since the text written when the limit is passed is the start of the answer whatever follows
    it (see :class:`pyexchangeserver.content.textconv.TextTidy`).
    """
    kind = body_type or _BODY_PLAIN
    if kind == _BODY_HTML:
        return html_plain_text(body, max_bytes=max_bytes)
    if kind == _BODY_PLAIN:
        return tidy_plain(body, max_bytes=max_bytes)
    return ""


def description_text(item: Item) -> str:
    """The appointment's notes as plain text (the iMIP ``DESCRIPTION``); see :func:`plain_text`."""
    return plain_text(item.body or "", item.native_body_type)


# --------------------------------------------------------------------------- #
# What counts as a meeting-relevant change
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class MeetingSnapshot:
    """The meeting-relevant state of an organizer's appointment at one moment.

    An EAS 16.x Change resends the WHOLE item, so "the client sent a Change" says nothing
    about whether the attendees have anything to learn: an alarm, ``BusyStatus`` or category
    edit arrives as a full item too. Attendees are mailed only when one of THESE fields
    differs between the snapshot taken before the Change and the one after it.

    Deliberately NOT here (never worth mailing): ``Reminder``, ``BusyStatus``,
    ``Sensitivity``, categories, ``ResponseRequested``, an attendee's name / type, and the
    time zone of a one-off meeting (its instants do not move with it; only a recurring series is
    expanded in the zone). A one-off's zone is written on every message that IS sent
    (:func:`enqueue_invite`), but changing it alone -- a phone that crossed a time zone and
    re-sent the item -- is not worth a message of its own.
    """

    start: str
    end: str
    all_day: bool
    subject: str
    location: str
    description: str
    recurrence: str | None
    #: The day a RECURRING meeting starts on by its own clock: what its pattern is read with.
    first_day: date | None
    #: The decoded rules of the item's zone for a RECURRING meeting (it fixes the local
    #: wall time of every occurrence), else None; the raw blob when it does not decode.
    zone: TimeZoneRules | str | None
    #: lower-cased address -> the attendee, in the order the item lists them.
    attendees: Mapping[str, Party]
    #: The online-meeting facts an invitation carries (:func:`item_online`): a new Meeting
    #: Workspace or conferencing type is something the attendees are told.
    online: Online | None = None


def _attendee_parties(item: Item) -> dict[str, Party]:
    parties: dict[str, Party] = {}
    for recipient in item.recipients:
        address = (recipient.email_address or "").strip()
        if recipient.recipient_type == RecipientType.TO and address:
            parties.setdefault(
                address.lower(),
                Party(
                    email=address,
                    name=recipient.display_name,
                    attendee_type=recipient.attendee_type,
                ),
            )
    return parties


#: The stored PidTagImportance (a MAPI long) and the name an EWS client wrote for a message's
#: importance: the two places an item can carry one, restated here like the EAS keys above (this
#: layer imports neither protocol package). A calendar item written by today's clients carries
#: neither -- EAS has no Importance on an appointment -- and reads as normal.
_IMPORTANCE_LONG_KEY = "tag:0x0017"
_IMPORTANCE_NAME_KEY = "ews:msg:Importance"
_IMPORTANCE_BY_NAME = {"low": 0, "normal": 1, "high": 2}
#: The names a received invitation's importance is kept under (Normal is kept as nothing).
_IMPORTANCE_BY_NAME_ROWS = frozenset({"Low", "High"})


def item_sensitivity(item: Item) -> int:
    """The item's sensitivity digit (0 normal, 1 personal, 2 private, 3 confidential), else 0.

    What an invitation's ``CLASS`` says about the meeting ([MS-OXCICAL] 2.1.3.1.1.20.4): the
    stored ``calendar:Sensitivity``; a missing or unreadable value reads as normal.
    """
    text = (calendar_prop(item, "Sensitivity") or "").strip()
    return int(text) if text in ("0", "1", "2", "3") else 0


def item_importance(item: Item) -> int:
    """The item's importance (0 low, 1 normal, 2 high), else 1: an invitation's ``PRIORITY``."""
    text = (_prop(item, _IMPORTANCE_LONG_KEY) or "").strip()
    if text in ("0", "1", "2"):
        return int(text)
    return _IMPORTANCE_BY_NAME.get((_prop(item, _IMPORTANCE_NAME_KEY) or "").strip().lower(), 1)


def item_response_requested(item: Item) -> bool:
    """Whether the organizer wants answers (``IsResponseRequested``): true unless stored as 0."""
    return (calendar_prop(item, "ResponseRequested") or "1").strip() != "0"


def item_reminder_minutes(item: Item) -> int | None:
    """Minutes before the start of the organizer's reminder, None when none is set.

    The stored ``calendar:Reminder`` (EAS minutes; it backs EWS ``ReminderIsSet`` /
    ``ReminderMinutesBeforeStart``): what an invitation's ``VALARM`` carries ([MS-OXCICAL]
    2.1.3.1.1.20.62). A missing or non-numeric value is no reminder.
    """
    text = (calendar_prop(item, "Reminder") or "").strip()
    return int(text) if text.isdigit() else None


def item_online(item: Item) -> Online | None:
    """The online-meeting facts an invitation for ``item`` carries (``X-MS-OLK-*``,
    [MS-OXCICAL] 2.1.3.1.1.20.52-56), or None when the meeting has none."""
    kind = (_prop(item, CONFERENCE_TYPE_KEY) or "").strip()
    flag = (_prop(item, ONLINE_MEETING_KEY) or "").strip()
    online = Online(
        conference_type=int(kind) if re.fullmatch(r"[+-]?\d{1,9}", kind) else None,
        enabled=(flag == "1") if flag in ("0", "1") else None,
        workspace_url=(_prop(item, MWS_URL_KEY) or "").strip(),
        netshow_url=(_prop(item, NETSHOW_URL_KEY) or "").strip(),
    )
    return online if online.lines() else None


def own_addresses(mailbox: Mailbox) -> frozenset[str]:
    """Every address that reaches ``mailbox``'s owner: the primary and the aliases (lower-cased).

    The organizer of a meeting is never one of its recipients, however the client spelled
    their own address in the attendee list -- see :func:`enqueue_invite`.
    """
    owner = mailbox.owner
    return frozenset(
        address.strip().lower()
        for address in (owner.primary_address, *(alias.address for alias in owner.addresses))
        if address and address.strip()
    )


def _fanout_parties(mailbox: Mailbox, item: Item) -> dict[str, Party]:
    """The attendees a message about ``item`` can reach: the listed ones minus the organizer."""
    own = own_addresses(mailbox)
    return {key: party for key, party in _attendee_parties(item).items() if key not in own}


def meeting_snapshot(item: Item) -> MeetingSnapshot:
    """Capture :class:`MeetingSnapshot` for ``item`` (call it BEFORE applying a Change)."""
    recurrence = _prop(item, RECURRENCE_KEY) or None
    zone: TimeZoneRules | str | None = None
    blob = calendar_prop(item, "Timezone")
    # (an all-day series is dates: whatever zone it was given is not what the attendees see)
    if recurrence and blob and calendar_prop(item, "AllDayEvent") != "1":
        try:
            zone = decode_timezone_blob(blob)
        except ValueError:
            zone = blob
    all_day = calendar_prop(item, "AllDayEvent") == "1"
    start = calendar_prop(item, "StartTime") or ""
    return MeetingSnapshot(
        start=start,
        end=calendar_prop(item, "EndTime") or "",
        all_day=all_day,
        subject=(item.subject or "").strip(),
        location=location_text(item),
        description=description_text(item),
        recurrence=recurrence,
        first_day=starting_date(start, blob, all_day=all_day) if recurrence else None,
        zone=zone,
        attendees=_attendee_parties(item),
        online=item_online(item),
    )


def meeting_fields_changed(before: MeetingSnapshot, after: MeetingSnapshot) -> bool:
    """Whether any non-attendee meeting-relevant field differs (see :class:`MeetingSnapshot`)."""
    return (
        before.start != after.start
        or before.end != after.end
        or before.all_day != after.all_day
        or before.subject != after.subject
        or before.location != after.location
        or before.description != after.description
        or not recurrences_equal(before.recurrence, after.recurrence, starting=after.first_day)
        or before.zone != after.zone
        or before.online != after.online
    )


def meeting_moved(before: MeetingSnapshot, after: MeetingSnapshot) -> bool:
    """Whether a change MOVES the meeting: its start, end, all-day flag, recurrence pattern, or
    (for a recurring series) the zone its wall-clock times are expanded in.

    The same line :func:`pyexchangeserver.delivery._time_changed` draws on the attendee side:
    a new place, notes or title leaves everybody's answer standing, a new time makes
    it void -- they have to answer the meeting at its new time (Exchange does the same).
    """
    if before.start != after.start or before.end != after.end or before.all_day != after.all_day:
        return True
    if not recurrences_equal(before.recurrence, after.recurrence, starting=after.first_day):
        return True
    # An all-day event has no zone shift; a one-off's instants are UTC (see MeetingSnapshot).
    return bool(after.recurrence) and not after.all_day and before.zone != after.zone


def _reset_exception_attendees(item: Item, instance_id: str | None) -> None:
    """Put the attendee rows of occurrence exceptions back to not responded.

    ``instance_id`` names the one occurrence (its canonical InstanceId); None is every
    occurrence. Only an exception that carries its own attendee list has rows to reset.
    """
    exceptions = _load_exceptions_json(_prop(item, EXCEPTIONS_KEY))
    changed = False
    for key, entry in exceptions.items():
        rows = entry.get("Attendees") if isinstance(entry, dict) else None
        if (instance_id is not None and key != instance_id) or not isinstance(rows, list):
            continue
        for row in rows:
            fields = cast("dict[str, object]", row) if isinstance(row, dict) else {}
            if fields and fields.get("AttendeeStatus") != ATTENDEE_NOT_RESPONDED:
                fields["AttendeeStatus"] = ATTENDEE_NOT_RESPONDED
                changed = True
    if changed:
        _set_prop_by_key(item, EXCEPTIONS_KEY, json.dumps(exceptions))


def restart_responses(
    item: Item,
    own: frozenset[str],
    *,
    everyone: bool = False,
    added: Sequence[str] = (),
    instance_id: str | None = None,
) -> None:
    """Put attendees back to "not responded" on the organizer's copy after an updated REQUEST.

    ``everyone`` (the change MOVED the meeting, :func:`meeting_moved`) clears every attendee --
    their answer was to the old time -- on the series and on every occurrence exception that
    carries attendees; ``added`` (lower-cased addresses) are the attendees the change added,
    who start with no answer. The organizer's own addresses (``own``) are never attendees. The
    recorded reply times (:data:`RESPONSE_TIMES_KEY`) follow: only an attendee who currently
    holds an answer keeps one.

    ``instance_id`` limits it to ONE occurrence: that occurrence's exception rows only, the
    series' own answers stay (an occurrence move does not void the answer to the series).
    """
    if instance_id is not None:
        _reset_exception_attendees(item, instance_id)
        # (a new time proposed for the old one is as void as the answer it came with)
        held = _load_marks(_prop(item, PROPOSALS_KEY))
        suffix = f"{_OCCURRENCE_KEY_SEPARATOR}{instance_id}"
        kept = {key: value for key, value in held.items() if not key.endswith(suffix)}
        if kept != held:
            _set_prop_by_key(item, PROPOSALS_KEY, json.dumps(kept))
        return
    fresh = {key.strip().lower() for key in added}
    for recipient in item.recipients:
        key = (recipient.email_address or "").strip().lower()
        if recipient.recipient_type != RecipientType.TO or not key or key in own:
            continue
        if key in fresh:
            recipient.attendee_status = None  # never asked about the old time: unknown, not 5
        elif everyone:
            recipient.attendee_status = ATTENDEE_NOT_RESPONDED
    answered = {
        (r.email_address or "").strip().lower()
        for r in item.recipients
        if r.recipient_type == RecipientType.TO and r.attendee_status in _ANSWERED_STATUSES
    }
    times = response_times(item)
    kept = {key: when for key, when in times.items() if key in answered}
    if kept != times:
        _set_prop_by_key(item, RESPONSE_TIMES_KEY, json.dumps(kept))
    if everyone:
        _reset_exception_attendees(item, None)
        # (A new time proposed for the old one is as void as the answer it came with.)
        item.properties[:] = [p for p in item.properties if p.prop_key != PROPOSALS_KEY]


_COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")


def live_organizer_meeting(item: Item) -> bool:
    """A meeting this mailbox organizes and has not cancelled — the only kind that fans out.

    The one spelling of ``is_organizer_meeting(item) and not meeting_status(item) & CANCELLED_BIT``
    (the iPhone's Change and Delete, the Mac's UpdateItem fan-out and DeleteItem, the web's save
    and delete all gate on it)."""
    return is_organizer_meeting(item) and not meeting_status(item) & CANCELLED_BIT


def notify_meeting_change(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    before: MeetingSnapshot,
    *,
    device_id: int | None = None,
) -> bool:
    """Mail the attendees about an organizer-side change, iff it is meeting-relevant.

    ``before`` is :func:`meeting_snapshot` taken before the change was applied. When a
    meeting-relevant field or the attendee set differs: SEQUENCE is bumped once, the
    CURRENT attendees (the newly added ones included) get the updated REQUEST, and every
    attendee the change REMOVED gets a CANCEL (a CANCEL listing just them, RFC 5546
    §3.2.5, so the rest of the list is not leaked to them). A change that touches nothing
    an attendee sees mails nobody and leaves SEQUENCE alone. Returns whether mail was sent.

    The updated REQUEST also restarts the answers the organizer's copy tracks
    (:func:`restart_responses`): a change that MOVES the meeting (:func:`meeting_moved`) sends
    every attendee back to "not responded", any other change keeps what they said, and an
    attendee the change added starts with no answer.

    A meeting that was saved and not sent (:func:`invitations_pending`) has nobody to update: a
    meeting-relevant Change sends it to everyone as its first REQUEST (no SEQUENCE bump, no
    CANCEL for a guest it removed -- none was ever told), a Change that touches nothing the
    attendees would see mails nobody, and one that takes off every guest turns it back into a
    personal appointment (:func:`settle_unsent_meeting`).
    """
    if not live_organizer_meeting(item):
        return False
    own = own_addresses(mailbox)
    after = meeting_snapshot(item)
    # The organizer listed (or unlisted) among the attendees is not news to anyone else.
    previous = {key: party for key, party in before.attendees.items() if key not in own}
    current = {key: party for key, party in after.attendees.items() if key not in own}
    removed = [party for key, party in previous.items() if key not in current]
    added = any(key not in previous for key in current)
    if not (meeting_fields_changed(before, after) or added or removed):
        return False
    if settle_unsent_meeting(mailbox, item, had_guests=bool(previous)):
        return False  # an unsent meeting left with no guest is the owner's appointment again
    if not (current or removed):
        return False  # nobody to tell: no mail, so no SEQUENCE bump either
    if invitations_pending(item):
        # A meeting saved and never sent: this Change is the first anyone hears of it. They get
        # the meeting as a new REQUEST (SEQUENCE 0, like any first send), nobody is cancelled
        # ([MS-OXOCAL] 3.1.4.7.3: an UPDATE is for a meeting that has already been sent out).
        enqueue_invite(session, mailbox, item, device_id=device_id)
        return True
    bump_sequence(item)
    if current:
        restart_responses(
            item,
            own,
            everyone=meeting_moved(before, after),
            added=[key for key in current if key not in previous],
        )
        enqueue_invite(session, mailbox, item, device_id=device_id)
    if removed:
        enqueue_invite(
            session, mailbox, item, method="CANCEL", recipients=removed, device_id=device_id
        )
    return True


# --------------------------------------------------------------------------- #
# Plain appointment -> meeting, and "is it already over?"
# --------------------------------------------------------------------------- #


def is_plain_appointment(item: Item) -> bool:
    """A personal appointment: no meeting identity yet (MeetingStatus 0/absent, no other organizer).

    The only kind that can BECOME the owner's meeting. An attendee's copy (received bit, an
    organizer who is somebody else), a meeting already organized here, and a cancelled one all
    carry an identity and are not plain. The server stamps the mailbox owner as the organizer of
    EVERY appointment a device adds (:func:`stamp_appointment`, [MS-ASCAL] 2.2.2.35), so the owner
    named as organizer of a MeetingStatus-0 item is still the personal appointment it was.
    """
    if not _is_appointment(item) or meeting_status(item) != 0:
        return False
    organizer = (calendar_prop(item, "OrganizerEmail") or "").strip().lower()
    return not organizer or organizer in own_addresses(item.folder.mailbox)


def promote_to_meeting(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    before: MeetingSnapshot,
    *,
    save_copy: bool = False,
) -> bool:
    """Make a plain appointment that GAINED attendees the mailbox owner's meeting.

    The iPhone's "Add Invitees" on an existing event is an ordinary Change that now lists
    attendees: the event takes on the meeting identity (:func:`make_meeting`) and the REQUEST
    goes to them, exactly as if it had been created with them. ``before`` is the snapshot taken
    before the Change; it must have had nobody to invite (the organizer's own addresses never
    count), and the Change must leave someone -- an event that was already a guest list is not
    suddenly mailed by an unrelated edit. ``save_copy`` also files the REQUEST in the
    organizer's Sent Items. Returns whether it became a meeting.
    """
    own = own_addresses(mailbox)
    if any(key not in own for key in before.attendees):
        return False
    if not is_plain_appointment(item) or not _fanout_parties(mailbox, item):
        return False
    make_meeting(session, mailbox, item, save_copy=save_copy)
    return True


def _compact_instant(compact: str | None) -> datetime | None:
    try:
        return datetime.strptime(compact or "", "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _last_end_bound(rec_json: str, start: datetime, length: timedelta) -> datetime | None:
    """An UPPER BOUND on when a series' last occurrence ends (:func:`last_start_bound` plus the
    meeting's ``length``), or None when there is no end to show.

    A pattern that does not read has none; neither has one the calendar cannot hold -- a count and
    interval that carry the bound past year 9999, or an end within a meeting's length of the
    calendar's last instant. The date arithmetic is guarded itself,
    the sum as well as the bound: clamping the bound alone would leave the sum to overflow.
    """
    try:
        bound = last_start_bound(Recurrence.from_json(rec_json), start)
        return None if bound is None else bound + length
    except (ValueError, TypeError, OverflowError):
        return None


def meeting_has_ended(item: Item, now: datetime | None = None) -> bool:
    """Whether every occurrence of the meeting is over -- there is nobody left to cancel it for.

    A one-off has ended when its EndTime is in the past; a recurring series only when it HAS a
    definite end (``Until`` or ``Occurrences``) and the last occurrence has ended -- an open-ended
    series never has, and neither does anything whose times do not parse or whose end lies past
    the calendar's last instant (a repeat count or interval that large; when in doubt, the
    attendees are told). The last occurrence is bounded, not computed (see
    :func:`last_start_bound`), so a long-finished count-based series may still read as running.
    """
    moment = now or _now()
    start = _compact_instant(calendar_prop(item, "StartTime"))
    end = _compact_instant(calendar_prop(item, "EndTime")) or start
    if end is None:
        return False
    rec_json = _prop(item, RECURRENCE_KEY)
    if not rec_json:
        return end < moment
    last_end = _last_end_bound(rec_json, start or end, end - (start or end))
    return last_end is not None and last_end < moment


def occurrence_has_ended(
    item: Item,
    instance_id: str,
    entry: Mapping[str, object] | None = None,
    now: datetime | None = None,
) -> bool:
    """Whether ONE occurrence of a recurring meeting is already over.

    It runs from its start (``instance_id``, or the time an edit moved it to) for the series'
    length, or until the end the edit gave it. An id that is not a compact-UTC instant is not
    over (it cannot be placed in time, so the attendees are told); an end past the calendar's last
    instant cannot be placed either, and the start alone decides.
    """
    occurrence = occurrence_from_entry(instance_id, entry)
    start = _compact_instant(occurrence.start or instance_id)
    if start is None:
        return False
    end = _compact_instant(
        occurrence.end or _shift(occurrence.start or instance_id, _series_duration(item))
    )
    return (end or start) < (now or _now())


# --------------------------------------------------------------------------- #
# Occurrence level: one occurrence of a recurring organizer meeting
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One occurrence of a recurring meeting, for a REQUEST/CANCEL carrying RECURRENCE-ID.

    ``instance_id`` is the occurrence's ORIGINAL start (canonical compact UTC — the EAS
    ``InstanceId``). The other fields are the occurrence's overrides; ``None`` means "as the
    series has it" (``""`` means the override cleared the value).
    """

    instance_id: str
    start: str | None = None
    end: str | None = None
    subject: str | None = None
    location: str | None = None
    description: str | None = None


def _shift(compact: str, delta: timedelta | None) -> str:
    """``compact`` moved on by ``delta``; ``compact`` itself when it cannot be (no ``delta``, not
    an instant, or a result off the calendar)."""
    if delta is None:
        return compact
    try:
        moment = datetime.strptime(compact, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return compact
    try:
        shifted = moment + delta
    except OverflowError:
        # The end cannot be placed: the occurrence's own start decides, and an instant at the
        # calendar's edge is never wrongly "over".
        return compact
    return timefmt.strftime(shifted, "%Y%m%dT%H%M%SZ")


def _series_duration(item: Item) -> timedelta | None:
    start, end = calendar_prop(item, "StartTime"), calendar_prop(item, "EndTime")
    if not start or not end:
        return None
    try:
        return datetime.strptime(end, "%Y%m%dT%H%M%SZ") - datetime.strptime(start, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None


def _entry_text(entry: Mapping[str, object], tag: str) -> str | None:
    value = entry.get(tag)
    return value.strip() if isinstance(value, str) else None


def _entry_description(entry: Mapping[str, object]) -> str | None:
    body = entry.get("Body")
    if not isinstance(body, dict):
        return None
    body_type = body.get("Type")
    return plain_text(str(body.get("Data") or ""), body_type if isinstance(body_type, int) else 1)


def occurrence_from_entry(instance_id: str, entry: Mapping[str, object] | None) -> Occurrence:
    """The :class:`Occurrence` a stored per-occurrence exception entry describes."""
    entry = entry or {}
    return Occurrence(
        instance_id=instance_id,
        start=_entry_text(entry, "StartTime") or None,
        end=_entry_text(entry, "EndTime") or None,
        subject=_entry_text(entry, "Subject") or None,  # a blank title inherits the series'
        location=_entry_text(entry, "Location"),
        description=_entry_description(entry),
    )


def _effective_occurrence(
    item: Item, instance_id: str, entry: Mapping[str, object] | None
) -> tuple[str, ...]:
    """The meeting-relevant values one occurrence has: its overrides over the series'.

    An occurrence nobody has edited starts when ``instance_id`` says and lasts as long as the
    series, so a device that echoes those back on an exception edit reads as unchanged.
    """
    occurrence = occurrence_from_entry(instance_id, entry)
    start = occurrence.start or instance_id
    end = occurrence.end or _shift(start, _series_duration(item))
    all_day = (entry or {}).get("AllDayEvent", calendar_prop(item, "AllDayEvent"))
    return (
        start,
        end,
        "1" if all_day == "1" else "0",
        item.subject.strip() if occurrence.subject is None else occurrence.subject,
        location_text(item) if occurrence.location is None else occurrence.location,
        description_text(item) if occurrence.description is None else occurrence.description,
    )


def _occurrence_fanout(mailbox: Mailbox, item: Item, instance_id: str) -> bool:
    """Whether an occurrence-level message can go out for ``instance_id`` at all.

    A live organizer meeting that recurs, whose REQUEST has gone out, and has someone to tell,
    and an ``instance_id`` that really names an occurrence (a garbage id cannot be a
    RECURRENCE-ID).
    """
    return (
        live_organizer_meeting(item)
        and not invitations_pending(item)  # nobody holds the series yet: nothing to amend
        and bool(_prop(item, RECURRENCE_KEY))
        and bool(_COMPACT_UTC.fullmatch(instance_id))
        and bool(_fanout_parties(mailbox, item))
    )


def notify_occurrence_change(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    instance_id: str,
    before: Mapping[str, object] | None,
    after: Mapping[str, object],
    *,
    device_id: int | None = None,
) -> bool:
    """Mail the attendees a one-occurrence REQUEST (RECURRENCE-ID), iff the edit is relevant.

    ``before``/``after`` are the occurrence's stored exception entry around the edit (``before``
    is None for the first edit of that occurrence). Only a recurring, live organizer meeting
    with attendees sends anything, and only when the occurrence's start / end / all-day /
    subject / location / notes differ from what it had (an alarm or BusyStatus edit does not).
    """
    if not _occurrence_fanout(mailbox, item, instance_id):
        return False
    resurrected = bool(before and before.get("Deleted"))
    was = _effective_occurrence(item, instance_id, before)
    now = _effective_occurrence(item, instance_id, after)
    if not resurrected and was == now:
        return False
    bump_sequence(item)
    if was[:3] != now[:3]:
        # The occurrence MOVED (start, end, all-day): whoever answered it answered the old time.
        # Only its own attendee rows restart; the series' answers stand.
        restart_responses(item, own_addresses(mailbox), instance_id=instance_id)
    enqueue_invite(
        session,
        mailbox,
        item,
        occurrence=occurrence_from_entry(instance_id, after),
        device_id=device_id,
    )
    return True


def notify_occurrence_cancel(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    instance_id: str,
    previous: Mapping[str, object] | None,
    *,
    device_id: int | None = None,
    save_copy: bool = False,
) -> bool:
    """Mail the attendees a CANCEL for ONE occurrence (RECURRENCE-ID); the series stays.

    ``previous`` is the occurrence's exception entry before this delete, so a moved
    occurrence is cancelled at the time the attendees hold it, and deleting one that is
    already deleted mails nothing a second time. ``save_copy`` also files the cancellation in
    the organizer's Sent Items (EWS ``SendMeetingCancellations="SendToAllAndSaveCopy"``).
    """
    if not _occurrence_fanout(mailbox, item, instance_id):
        return False
    if previous and previous.get("Deleted"):
        return False
    bump_sequence(item)
    enqueue_invite(
        session,
        mailbox,
        item,
        method="CANCEL",
        occurrence=occurrence_from_entry(instance_id, previous),
        device_id=device_id,
        save_copy=save_copy,
    )
    return True


def _occurrence_values(item: Item, occurrence: Occurrence) -> tuple[str, str, str, str, str]:
    """``(start, end, summary, location, description)`` ONE occurrence of ``item`` shows.

    Its own overrides where the edit gave it any, the series' values everywhere else: an
    occurrence starts where ``instance_id`` says (or where an edit moved it), lasts as long as the
    series (or until the end the edit gave it), and a blank override title is the series' own.
    Times are compact UTC. The one rendering behind a one-occurrence message and behind each
    override a series message restates (:func:`_series_edits`).
    """
    start = occurrence.start or occurrence.instance_id
    end = occurrence.end or _shift(start, _series_duration(item))
    summary = occurrence.subject or item.subject
    location = location_text(item) if occurrence.location is None else occurrence.location
    description = (
        description_text(item) if occurrence.description is None else occurrence.description
    )
    return start, end, summary, location, description


def _entry_busy_status(entry: Mapping[str, object], default: int) -> int:
    """The BusyStatus an occurrence's exception entry carries, else ``default`` (the series')."""
    text = _entry_text(entry, "BusyStatus")
    return int(text) if text and text.isdigit() else default


def _series_edits(item: Item, busy_status: int) -> tuple[list[OccurrenceOverride], list[str]]:
    """The occurrence edits a SERIES message restates: ``(overrides, removed InstanceIds)``.

    A series-level REQUEST (a reschedule, a new invitee, a "this and all future events" cut, a new
    place or notes) replaces what an attendee holds, so it has to carry every edit the organizer
    made to single occurrences before (RFC 5546 §3.2.2): one :class:`OccurrenceOverride` per
    stored exception that differs from the unedited occurrence, and one InstanceId per
    ``{"Deleted": true}`` exception (an ``EXDATE`` on the master). Both come back earliest first,
    as compact UTC -- the caller spells them in the master's own form.

    An exception that lies outside the series (the series was cut short, or ends earlier) names no
    occurrence any more and is dropped (:func:`pyexchangeserver.occurrences.series_of`). So is an
    exception that says nothing an attendee can see -- an alarm or sensitivity edit, or a device
    echoing the occurrence's own times back. An item that is not a recurring series this server
    can expand has nothing to restate.
    """
    from .occurrences import series_of  # lazy: occurrences imports this module

    series = series_of(item)
    if series is None:
        return [], []
    overrides: list[OccurrenceOverride] = []
    removed: list[str] = []
    for instance_id in sorted(series.exceptions):
        entry = series.exceptions[instance_id]
        if entry.get("Deleted"):
            removed.append(instance_id)
            continue
        busy = _entry_busy_status(entry, busy_status)
        if busy == busy_status and _effective_occurrence(item, instance_id, entry) == (
            _effective_occurrence(item, instance_id, None)
        ):
            continue
        start, end, summary, location, description = _occurrence_values(
            item, occurrence_from_entry(instance_id, entry)
        )
        overrides.append(
            OccurrenceOverride(
                recurrence_id=instance_id,
                dtstart=start,
                dtend=end,
                summary=summary,
                location=location,
                description=description,
                busy_status=busy,
            )
        )
    return overrides, removed


_UNTIL_INSTANT = re.compile(r"(UNTIL=\d{8})T\d{6}Z?")


def _until_as_date(rrule: str | None) -> str | None:
    """An all-day series' ``RRULE`` with its ``UNTIL`` as a DATE (RFC 5545 §3.3.10: an UNTIL has
    DTSTART's value type, and an all-day DTSTART is a date). The stored ``Until`` is an instant."""
    return _UNTIL_INSTANT.sub(r"\1", rrule) if rrule else rrule


def _all_day_span(start: str, end: str) -> tuple[str, str]:
    """The DATE ``(start, end)`` of an all-day event from its EAS instants.

    iCalendar's DTEND is exclusive, as the protocol's EndTime is (midnight after the last day), so
    the dates carry over as they are; an end that is not after the start is made a one-day event.
    """
    first, last = start[:8], end[:8]
    if last <= first:
        # Not a date at all, or the calendar's last day: send what the item holds.
        with suppress(ValueError, OverflowError):
            last = timefmt.strftime(
                datetime.strptime(first, "%Y%m%d") + timedelta(days=1), "%Y%m%d"
            )
    return first, last


def _respelled(
    spell: Callable[[str], str],
    all_day: bool,
    dtstart: str,
    dtend: str,
    recurrence_id: str | None,
    removed: Sequence[str],
    overrides: Sequence[OccurrenceOverride],
) -> tuple[str, str, str | None, list[str], list[OccurrenceOverride]]:
    """Every instant a series message carries, spelled in the master's own form.

    ``spell`` writes one compact UTC instant in that form (the local wall time of the series' zone,
    or its date when ``all_day``). Nothing is returned until ALL of them are written, so a value
    that cannot be (ValueError) leaves the message exactly as it was.
    """

    def times(start: str, end: str) -> tuple[str, str]:
        first, last = spell(start), spell(end)
        return _all_day_span(first, last) if all_day else (first, last)

    new_start, new_end = times(dtstart, dtend)
    moved: list[OccurrenceOverride] = []
    for override in overrides:
        start, end = times(override.dtstart, override.dtend)
        moved.append(
            replace(override, recurrence_id=spell(override.recurrence_id), dtstart=start, dtend=end)
        )
    return (
        new_start,
        new_end,
        spell(recurrence_id) if recurrence_id else None,
        [spell(instant) for instant in removed],
        moved,
    )


def _zone_year(item: Item) -> int | None:
    """The year of an item's start: where the rules a message spells out for its zone begin."""
    start = calendar_prop(item, "StartTime") or ""
    return int(start[:4]) if start[:4].isdigit() else None


def _zone_spelling(
    tz_blob: str, literal: str | None = None, year: int | None = None
) -> tuple[TimeZoneRules, str, list[str]] | None:
    """The zone ``tz_blob`` names, as an iCalendar message spells it: ``(rules, TZID, VTIMEZONE)``.

    None for plain UTC. The TZID is the one the organizer wrote when ``literal`` is given (an
    answer repeats it); else a zone with a real name keeps it -- Europe/London, which every
    calendar client resolves -- and an anonymous EAS blob keeps a synthesized one. A garbage blob
    raises ValueError (``decode_timezone_blob`` range-validates every SYSTEMTIME field).

    ``year`` is the year of the item's start. A zone known by its IANA key whose rules change
    between that year and ten years on has a VTIMEZONE that says the rules of each year
    (:func:`~pyexchangeserver.content.wintz.build_vtimezone`); any other zone one rule, exactly
    as ever. The ``rules`` are those of the blob: the rule of the event's year, which is all an
    EAS blob holds (see :mod:`pyexchangeserver.content.tzblob`).
    """
    rules = decode_timezone_blob(tz_blob)
    if rules.is_utc:
        return None
    zone = zone_from_blob(tz_blob)
    tzid = literal or (iana_for_zone(zone) if zone is not None else None) or tzid_for(rules)
    runs = year_runs(zone, year) if zone is not None and year is not None else None
    changes = year_changes(zone, year) if runs and zone is not None and year is not None else None
    return rules, tzid, build_vtimezone(rules, tzid, runs, changes)


@dataclass(frozen=True, slots=True)
class _Form:
    """How a calendar item's instants are written on an iCalendar message: UTC (the default), the
    local wall time of a zone (``tzid`` + its ``vtimezone``), or a date (``all_day``)."""

    all_day: bool = False
    rules: TimeZoneRules | None = None
    tzid: str | None = None
    vtimezone: list[str] | None = None
    #: The zone ``rules`` came from: its own rules of each year do the arithmetic.
    zone: CalendarZone | None = None
    #: Whether an all-day event is one day of a series that is not: its name is a time then.
    named_by_hour: bool = False

    def spell_name(self, compact: str) -> str:
        """The original start of the one day this is about, as its RECURRENCE-ID says it."""
        return replace(self, all_day=self.all_day and not self.named_by_hour).spell(compact)

    def spell(self, compact: str) -> str:
        """One compact UTC instant in this form."""
        if self.all_day:
            return compact[:8]
        if self.zone is not None:
            return utc_to_local_compact(compact, self.zone)
        if self.rules is not None:
            return local_compact(compact, self.rules)
        return compact


def _form_of(item: Item) -> _Form:
    """The form ``item``'s organizer wrote its instants in: a DATE for an all-day event, the
    zone's wall time when DTSTART named one (the TZID text itself, when it was kept), else UTC.

    This is the form an answer to one occurrence repeats (RFC 5546 §3.2.3: the REPLY identifies the
    instance by the RECURRENCE-ID the REQUEST used), whatever the same zone is called elsewhere.
    """
    if calendar_prop(item, "AllDayEvent") == "1":
        day = calendar_prop(item, "RecurrenceId")
        if day is None or day.endswith("T000000Z"):
            return _Form(all_day=True)
        zone = _form_in_zone(item, calendar_prop(item, "_name_zone"))
        return replace(zone, all_day=True, named_by_hour=True)
    return _form_in_zone(item, calendar_prop(item, "Timezone"))


def _form_in_zone(item: Item, tz_blob: str | None) -> _Form:
    """The wall time of ``tz_blob``, under the TZID ``item``'s organizer wrote; UTC without one."""
    if not tz_blob:
        return _Form()
    try:
        named = _zone_spelling(tz_blob, calendar_prop(item, "_tzid"), _zone_year(item))
    except ValueError:
        return _Form()
    if named is None:
        return _Form()
    rules, tzid, vtimezone = named
    return _Form(rules=rules, tzid=tzid, vtimezone=vtimezone, zone=zone_from_blob(tz_blob))


# --------------------------------------------------------------------------- #
# Organizer side: meeting identity + iMIP REQUEST/CANCEL fan-out
# --------------------------------------------------------------------------- #


def stamp_appointment(item: Item, mailbox: Mailbox) -> None:
    """Fill the server-owned fields of an appointment a device has just ADDED, where it sent none.

    [MS-ASCAL] has the server own an item's identity, not the client: ``DtStamp`` (2.2.2.18, when
    the item was stamped -- now), ``UID`` (2.2.2.46, minted), ``OrganizerEmail`` /
    ``OrganizerName`` (2.2.2.35/36 -- the mailbox owner organizes what they add) and
    ``MeetingStatus`` 0 (2.2.2.29: not a meeting) -- so every calendar item the server serves
    carries them, not just the meetings. A value the client did send is kept;
    :func:`make_meeting` later turns the status into 1.
    """
    owner = mailbox.owner
    if not (calendar_prop(item, "DtStamp") or "").strip():
        _set_prop(item, "DtStamp", _now_compact())
    if not (calendar_prop(item, "UID") or "").strip():
        _set_prop(item, "UID", uuid4().hex)
    if not (calendar_prop(item, "OrganizerEmail") or "").strip():
        _set_prop(item, "OrganizerEmail", owner.primary_address)
        if owner.display_name and not (calendar_prop(item, "OrganizerName") or "").strip():
            _set_prop(item, "OrganizerName", owner.display_name)
    if not (calendar_prop(item, "MeetingStatus") or "").strip():
        _set_prop(item, "MeetingStatus", "0")


def mark_meeting(item: Item, mailbox: Mailbox) -> None:
    """Give an appointment with attendees the organizer's meeting identity, and mail nobody.

    The server -- not the client -- fills it ([MS-ASCAL] 16.1): the organizer is the mailbox
    owner, a UID is minted when absent, MeetingStatus becomes 1 (meeting, organizer; [MS-ASCAL]
    2.2.2.29) and the organizer's own ResponseType 1. That is all a meeting SAVED WITHOUT A SEND
    is (EWS ``SendToNone``, [MS-OXWSMTGS] CalendarItemCreateOrDeleteOperationType: "the meeting
    is created in the organizer's Calendar folder ... no meeting request is sent to attendees"):
    IsMeeting true, MeetingRequestWasSent false. :data:`INVITED_KEY` starts ``"0"`` on an item
    that was not the organizer's meeting yet; :func:`enqueue_invite` sets it ``"1"`` when the
    REQUEST really goes out. The caller flushes.
    """
    owner = mailbox.owner
    if not is_organizer_meeting(item):
        _set_prop_by_key(item, INVITED_KEY, "0")
    if not calendar_prop(item, "UID"):
        _set_prop(item, "UID", uuid4().hex)
    _set_prop(item, "OrganizerEmail", owner.primary_address)
    _set_prop(item, "OrganizerName", owner.display_name)
    _set_prop(item, "MeetingStatus", str(MEETING_ORGANIZER))
    # The organizer's own ResponseType is 1 ([MS-ASCAL] 2.2.2.40): no reply is required of
    # them. Server-owned -- a client request MUST NOT carry it.
    _set_prop(item, "ResponseType", str(_RESPONSE_ORGANIZER))


def make_meeting(
    session: Session, mailbox: Mailbox, item: Item, *, save_copy: bool = False
) -> None:
    """Turn an appointment with attendee recipients into the organizer's meeting and invite them.

    :func:`mark_meeting` (the meeting identity), then the iMIP REQUEST is queued to the attendee
    recipients (``save_copy`` also files it in the organizer's Sent Items). The caller flushes.
    """
    mark_meeting(item, mailbox)
    enqueue_invite(session, mailbox, item, save_copy=save_copy)


def has_guests(mailbox: Mailbox, item: Item) -> bool:
    """Whether the item lists anybody a message about it could reach (the organizer excepted)."""
    return bool(_fanout_parties(mailbox, item))


def settle_unsent_meeting(mailbox: Mailbox, item: Item, *, had_guests: bool) -> bool:
    """An unsent meeting whose guests were all taken off is a personal appointment again.

    [MS-OXOCAL] 3.1.4.2: while no Meeting Request has been sent (PidLidFInvited FALSE) the client
    can set asfMeeting back to 0 -- the Meeting object reverts to an Appointment object; after
    one has gone out it MUST NOT, "even if all attendees are later removed". ``had_guests``: the
    item listed somebody before the change being settled (an unsent meeting that never had a
    guest -- only the organizer on its list -- is left as it is). Returns whether it reverted.
    """
    if not (had_guests and live_organizer_meeting(item) and invitations_pending(item)):
        return False
    if has_guests(mailbox, item):
        return False
    _set_prop(item, "MeetingStatus", "0")
    for key in (_key("ResponseType"), INVITED_KEY):
        for prop in item.properties:
            if prop.prop_key == key:
                item.properties.remove(prop)
                break
    return True


def enqueue_invite(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    *,
    method: str = "REQUEST",
    device_id: int | None = None,
    save_copy: bool = False,
    recipients: Sequence[Party] | None = None,
    occurrence: Occurrence | None = None,
    only_to: Sequence[Party] | None = None,
) -> None:
    """Build and queue the iMIP REQUEST (or CANCEL) for a meeting's attendees.

    ``save_copy`` files a copy of the invitation in the organizer's Sent Items —
    the EWS ``SendToAllAndSaveCopy`` disposition ([MS-OXWSMTGS] S01 asserts an
    ``IPM.Schedule.Meeting.Request`` lands there).

    ``recipients`` restricts the message to a subset of people (default: every attendee on
    the item): they are its To line, its ATTENDEE lines and its only deliveries. It is how a
    CANCEL reaches attendees an edit REMOVED — they are no longer on the item — without the
    rest of the list. ``only_to`` narrows only WHO GETS the message: the ATTENDEE lines still
    name every attendee, as a REQUEST must (RFC 5546 §3.2.2), but the To line and the
    deliveries are these people alone — an invitee an update ADDED is sent the whole meeting,
    and the attendees already holding it are not mailed again. ``occurrence`` turns the
    message into one occurrence of a recurring series (RECURRENCE-ID, no RRULE; see
    :class:`Occurrence`).

    LOCATION is :func:`location_text` (structured DisplayName, else the scalar) and
    DESCRIPTION is the item's body as plain text, whoever created the appointment.

    The organizer's own addresses (:func:`own_addresses`) are never recipients, even when the
    client lists them as attendees: see the guard below.

    **Decided here, composed after the commit**. Who is told, the
    SEQUENCE and the two marks the item keeps (:data:`SERIES_SEQUENCE_KEY`, :data:`INVITED_KEY`)
    are settled in the caller's transaction, against its state. The message -- the description
    twice over, the calendar part, the copies stored for the local attendees -- is composed from
    content of any size, and when the caller composes after its commit
    (:func:`~pyexchangeserver.pendingsend.compose_after_commit`: the transports, the web) it is
    only RECORDED here, as a ``composing`` outbound row (:mod:`pyexchangeserver.pendingsend`) whose
    spec names the item, the method, the SEQUENCE and who is addressed. It is composed from the
    item as it is after the commit (:func:`compose_recorded_invite`), so a meeting changed again
    meanwhile is sent as it then is, under the SEQUENCE this call settled; its REQUEST of the next
    change follows it, and an attendee ends with the meeting as it is. A CANCEL of the whole
    meeting carries the item as it was cancelled, because the transaction may remove the item.
    Without that declaration (a test's own session) the message is composed and stored here, as it
    always was.
    """
    organizer = Party(email=mailbox.owner.primary_address, name=mailbox.owner.display_name)
    # The organizer's own addresses (primary + aliases) never receive the fan-out -- not as a
    # local delivery (which would rewrite the organizer's meeting into an attendee copy and
    # end its updates/cancellations), not through the relay, not as an ATTENDEE line (the
    # organizer is the ORGANIZER). The item keeps them in its stored attendee list.
    own = own_addresses(mailbox)
    wanted = list(recipients) if recipients is not None else list(_attendee_parties(item).values())
    attendees = [party for party in wanted if party.email.strip().lower() not in own]
    if not attendees:
        return
    addressed = attendees
    if only_to is not None:
        chosen = {party.email.strip().lower() for party in only_to}
        addressed = [party for party in attendees if party.email.strip().lower() in chosen]
        if not addressed:
            return
    plan = InvitePlan(
        method=method,
        sequence=_sequence(item),
        addressed=tuple(addressed),
        attendees=tuple(attendees) if recipients is not None else None,
        instance_id=occurrence.instance_id if occurrence is not None else None,
        occurrence=occurrence,
        save_copy=save_copy,
    )
    if method == "REQUEST" and occurrence is None and only_to is None and recipients is None:
        # Every attendee now holds the meeting at this version: an answer to an older one (a REPLY
        # that crossed this update in the mail) answers a meeting that has since changed.
        _set_prop_by_key(item, SERIES_SEQUENCE_KEY, str(_sequence(item)))
    if method == "REQUEST":
        # The attendees now hold the meeting (PidLidFInvited TRUE, [MS-OXOCAL] 2.2.4.4): it is
        # no longer a meeting that was saved and not sent, and it stays sent for good.
        _set_prop_by_key(item, INVITED_KEY, "1")
    if _after_commit(session):
        _record_invite(session, mailbox, item, plan, device_id=device_id)
        return
    email = compose_invite(item, organizer, own, plan)
    file_invite(
        session, mailbox, plan, email, None, organizer_email=organizer.email, device_id=device_id
    )


# --------------------------------------------------------------------------- #
# The message of a REQUEST / CANCEL, and what is done with it
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class InvitePlan:
    """A REQUEST or CANCEL, decided: everything about it that is not read from the item.

    ``sequence`` is the SEQUENCE the message carries (the item's when :func:`enqueue_invite`
    settled it), ``addressed`` the people it is mailed to (its To line and its deliveries),
    ``attendees`` the ATTENDEE lines when the caller named them (a CANCEL to whoever an edit
    removed: they are no longer on the item) and None for the item's own. ``instance_id`` names
    the occurrence a one-occurrence message is about, and ``occurrence`` carries that occurrence's
    values when they cannot be read from the item (a CANCEL: the exception it cancels is replaced
    by a ``Deleted`` mark), else None, and they are read from the item's exception for
    ``instance_id``.
    """

    method: str
    sequence: int
    addressed: tuple[Party, ...]
    attendees: tuple[Party, ...] | None = None
    instance_id: str | None = None
    occurrence: Occurrence | None = None
    save_copy: bool = False

    def occurrence_of(self, item: Item) -> Occurrence | None:
        """The occurrence the message is about: the values the plan carries, else the item's
        stored exception for the instance as it is now (a series message about nothing else is
        None)."""
        if self.occurrence is not None or self.instance_id is None:
            return self.occurrence
        entry = _load_exceptions_json(_prop(item, EXCEPTIONS_KEY)).get(self.instance_id)
        return occurrence_from_entry(
            self.instance_id, cast("dict[str, object]", entry) if isinstance(entry, dict) else None
        )


def _gone(reason: str) -> Exception:
    """What the source of a recorded message being gone is, to the claimer that composes it (the
    row ends ``failed`` with ``reason``): :class:`~pyexchangeserver.pendingsend.GoneError`."""
    from .pendingsend import GoneError  # lazy: see the import guard at the top

    return GoneError(reason)


def _after_commit(session: Session) -> bool:
    """Whether the caller of ``session``'s transaction composes the sends it records once it has
    committed (:func:`~pyexchangeserver.pendingsend.compose_after_commit`)."""
    from .pendingsend import composes_after_commit  # lazy: see the import guard at the top

    return composes_after_commit(session)


def compose_invite(item: Item, organizer: Party, own: frozenset[str], plan: InvitePlan) -> bytes:
    """The iMIP REQUEST or CANCEL of ``plan`` for the meeting ``item`` is, as MIME: pure, whole-
    message work (the description made plain and written twice, the calendar part folded), so a
    write transaction must not run it. ``item`` is the live row inside the caller's transaction, or
    a detached copy of it read after the commit (:func:`compose_recorded_invite`); it is only read.
    Raises :class:`~pyexchangeserver.pendingsend.GoneError` when the meeting lists nobody to
    tell."""
    method, occurrence = plan.method, plan.occurrence_of(item)
    if plan.attendees is not None:
        attendees = list(plan.attendees)
    else:
        attendees = [
            party
            for party in _attendee_parties(item).values()
            if party.email.strip().lower() not in own
        ]
        if not attendees:
            raise _gone("the meeting lists nobody to tell any more")
    addressed = list(plan.addressed)
    rec_json = _prop(item, RECURRENCE_KEY)
    rrule = to_rrule(Recurrence.from_json(rec_json)) if rec_json else None
    recurring = bool(rrule)
    dtstart, dtend = item_times(item)
    summary = item.subject
    location = location_text(item)
    recurrence_id: str | None = None
    if occurrence is not None:
        # One occurrence: its ORIGINAL start names it (RECURRENCE-ID); DTSTART/DTEND are its
        # own (moved or not) times, and it never repeats.
        recurrence_id = occurrence.instance_id
        dtstart, dtend, summary, location, description = _occurrence_values(item, occurrence)
        rrule = None
    else:
        description = description_text(item)
    busy_status = int(calendar_prop(item, "BusyStatus") or "2")
    # A SERIES REQUEST restates the occurrence edits made before it (RFC 5546 §3.2.2): the
    # override VEVENTs and the EXDATEs of the occurrences taken out. A CANCEL or a one-occurrence
    # message carries none.
    overrides: list[OccurrenceOverride] = []
    removed: list[str] = []
    if recurring and occurrence is None and method == "REQUEST":
        overrides, removed = _series_edits(item, busy_status)
    # A meeting the organizer placed in a zone carries LOCAL times + a VTIMEZONE: MUST for a
    # recurring one, so every occurrence stays wall-clock correct across DST, and SHOULD for a
    # single one ([MS-OXCICAL] 2.1.3.1.1.20.8 / .10: "Non-recurring non-all-day appointments
    # SHOULD be specified as a local time with a TZID parameter"). Without it an attendee's copy
    # of a single meeting is created in UTC and the organizer's zone is lost -- the zone of a
    # one-off is what the attendee's calendar names it in, and what a later move or reschedule
    # is read against. A meeting nobody named a zone for (no blob, or the UTC blob) is written in
    # UTC-Z as before. Derive the rules from the client blob.
    # The whole derivation is guarded and applied atomically: a garbage blob or an
    # unparseable client StartTime falls back to the UTC-Z form rather than
    # failing the create (decode range-validates every SYSTEMTIME field, so
    # ValueError is the complete failure mode here). An occurrence of a series is
    # expressed in the series' zone too (RECURRENCE-ID shares DTSTART's form).
    # The overrides and EXDATEs of a series message are spelled the way its DTSTART is (the same
    # UTC / TZID / DATE form, RFC 5545 §3.8.4.4), under the same VTIMEZONE.
    tzid: str | None = None
    vtimezone: list[str] | None = None
    tz_blob = calendar_prop(item, "Timezone")
    all_day = calendar_prop(item, "AllDayEvent") == "1"
    if all_day:
        # An all-day event is a date, not an instant: VALUE=DATE, in no zone (the stored
        # StartTime/EndTime are its midnights), and so is the UNTIL of its RRULE.
        dtstart, dtend, recurrence_id, removed, overrides = _respelled(
            lambda compact: compact[:8], True, dtstart, dtend, recurrence_id, removed, overrides
        )
        rrule = _until_as_date(rrule)
    elif tz_blob:
        try:
            named = _zone_spelling(tz_blob, None, _zone_year(item))
            if named is not None:
                rules, zone_id, zone_lines = named
                series_zone = zone_from_blob(tz_blob)
                local = _respelled(
                    lambda compact: (
                        utc_to_local_compact(compact, series_zone)
                        if series_zone is not None
                        else local_compact(compact, rules)
                    ),
                    False,
                    dtstart,
                    dtend,
                    recurrence_id,
                    removed,
                    overrides,
                )
                tzid, vtimezone = zone_id, zone_lines
                dtstart, dtend, recurrence_id, removed, overrides = local
        except ValueError:
            tzid = vtimezone = None  # fall back to UTC-Z, times unchanged
    vcalendar = build_vcalendar(
        uid=calendar_prop(item, "UID") or uuid4().hex,
        dtstamp=_now_compact(),
        dtstart=dtstart,
        dtend=dtend,
        summary=summary,
        organizer=organizer,
        attendees=attendees,
        location=location,
        description=description,
        rrule=rrule,
        recurrence_id=recurrence_id,
        busy_status=busy_status,
        method=method,
        tzid=tzid,
        vtimezone=vtimezone,
        all_day=all_day,
        exdates=removed,
        overrides=overrides,
        # The organizer's "no new-time proposals" flag rides the invite as
        # X-MICROSOFT-DISALLOW-COUNTER so the attendee side can suppress
        # ProposeNewTime (the inverse of EWS t:AllowNewTimeProposal).
        disallow_counter=calendar_prop(item, "DisallowNewTimeProposal") == "1",
        # The initial REQUEST ships SEQUENCE:0; every organizer-side change (EWS
        # UpdateItem fan-out, EAS Change/Delete, cancel_meeting) raises the stored
        # value first, and only when it actually mails.
        sequence=plan.sequence,
        sensitivity=item_sensitivity(item),
        importance=item_importance(item),
        response_requested=item_response_requested(item),
        online=item_online(item),
        reminder_minutes=item_reminder_minutes(item),
    )
    subject = summary if method == "REQUEST" else f"Canceled: {summary}"
    return build_meeting_email(
        organizer=organizer,
        attendees=addressed,
        subject=subject,
        vcalendar=vcalendar,
        method=method,
        body=meeting_body_text(
            method=method,
            summary=summary,
            organizer=organizer,
            dtstart=dtstart,
            dtend=dtend,
            tzid=tzid,
            all_day=all_day,
            location=location,
            description=description,
            sequence=plan.sequence,
            recurring=recurring,
            occurrence=occurrence is not None,
        ),
    )


def _row_message(email: bytes, mime: Mime | None, reading: PreparedDelivery | None) -> bytes | Mime:
    """``email`` as a queued row is given it: the message cut and
    hashed when it was composed (``mime``, or the one its reading carries), if there is one and it
    was made of these bytes; else the bytes, which the flush hashes."""
    if mime is None and reading is not None:
        mime = reading.carried.mime
    return as_stored(email, mime)


def file_invite(
    session: Session,
    mailbox: Mailbox,
    plan: InvitePlan,
    email: bytes,
    reading: PreparedDelivery | None,
    *,
    organizer_email: str,
    device_id: int | None = None,
    mime: Mime | None = None,
) -> str:
    """Store the copies of a composed REQUEST or CANCEL and queue it for whoever is not here;
    where it went, in words -- all in the caller's transaction, which is what a caller that does
    not compose after its commit gets (:func:`enqueue_invite`); a recorded message is filled by
    :func:`fill_recorded_invite`, a few copies to a transaction.

    Local attendees get the invite delivered straight into their Inbox -- the same delivery inbound
    SMTP uses -- so it arrives (and, for a REQUEST, auto-places their tentative calendar item)
    without depending on a smarthost that routes back to us, mirroring
    :func:`pyexchangeserver.smtp.submission.submit` for ordinary mail. Only genuinely remote
    attendees are queued for the outbound relay, in one row. ``plan.save_copy`` files a copy in the
    organizer's Sent Items first. Every copy is stored from ONE reading of the message
    (``reading``, or made here by the first copy). ``mime`` is the message cut and hashed when it
    was composed: the queued row and the reading made here are given
    it, and nothing is hashed in the transaction.
    """
    shared = reading

    def copy_reading() -> PreparedDelivery:
        nonlocal shared
        if shared is None:
            shared = prepare_delivery(email, mime=mime)
        return shared

    if plan.save_copy:
        store_delivery(session, mailbox, copy_reading(), folder_role=SpecialFolder.SENT)
    remote: list[str] = []
    for attendee in plan.addressed:
        target = _local_mailbox(session, attendee.email)
        if target is None:
            remote.append(attendee.email)
        else:
            store_delivery(session, target, copy_reading())
    if not remote:
        return "delivered locally"
    session.add(
        OutboundMessage(
            mailbox_id=mailbox.id,
            device_id=device_id,
            envelope_from=organizer_email,
            envelope_to=json.dumps(remote),
            mime_blob=_row_message(email, mime, shared),
            state=OutboundState.QUEUED,
            next_attempt_at=datetime.now(UTC),
        )
    )
    return "queued for relay"


# --------------------------------------------------------------------------- #
# A REQUEST / CANCEL recorded in a transaction and composed after it
# --------------------------------------------------------------------------- #


def _party_json(party: Party) -> list[object]:
    return [party.email, party.name, party.attendee_type]


def _party_of(data: Sequence[Any]) -> Party:
    email, name, kind = data
    return Party(email=str(email), name=name, attendee_type=kind if isinstance(kind, int) else None)


def _occurrence_json(occurrence: Occurrence) -> dict[str, object]:
    return {
        "instance_id": occurrence.instance_id,
        "start": occurrence.start,
        "end": occurrence.end,
        "subject": occurrence.subject,
        "location": occurrence.location,
        "description": occurrence.description,
    }


def _snapshot_json(item: Item) -> dict[str, object]:
    """``item`` as a REQUEST or CANCEL reads it, as plain JSON values: the title, the notes and
    their body type, the properties that hold text, the people on it, when it was made. No
    conversion is made of the notes (the description is made plain when the message is composed),
    so this costs a copy of the text and no more."""
    created = item.created_at
    return {
        "subject": item.subject,
        "body": item.body,
        "body_type": item.native_body_type,
        "class": item.message_class,
        "created": created.isoformat() if created is not None else None,
        "properties": [
            [prop.prop_key, prop.value_text]
            for prop in item.properties
            if prop.value_text is not None
        ],
        "recipients": [
            [int(row.recipient_type), row.email_address, row.display_name, row.attendee_type]
            for row in item.recipients
        ],
    }


def _item_of_snapshot(data: Mapping[str, Any]) -> Item:
    """The item a :func:`_snapshot_json` says: a transient row, in no session, that the readers of
    :func:`compose_invite` take for the item (they read its columns, properties and people, and
    nothing else of it)."""
    created = data.get("created")
    item = Item(
        subject=data["subject"],
        body=data.get("body"),
        native_body_type=data.get("body_type"),
        message_class=data.get("class") or "IPM.Appointment",
        created_at=datetime.fromisoformat(created) if created else None,
    )
    item.properties = [
        ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
        for key, value in data["properties"]
    ]
    item.recipients = [
        Recipient(
            recipient_type=RecipientType(kind),
            email_address=email,
            display_name=name,
            attendee_type=attendee_type,
        )
        for kind, email, name, attendee_type in data["recipients"]
    ]
    return item


def _plan_detail(plan: InvitePlan, snapshot: dict[str, object] | None) -> dict[str, Any]:
    """The ``detail`` of the spec of a recorded REQUEST or CANCEL: the plan, and for the CANCEL of
    a whole meeting the item as it was cancelled. A REQUEST names an occurrence by its instance
    only (its values are the item's exception for it when the message is composed); a CANCEL
    carries them, as the exception it cancels is replaced by a ``Deleted`` mark."""
    carried = plan.method == "CANCEL" and plan.occurrence is not None
    return {
        "method": plan.method,
        "sequence": plan.sequence,
        "save_copy": plan.save_copy,
        "addressed": [_party_json(party) for party in plan.addressed],
        "attendees": (
            None if plan.attendees is None else [_party_json(party) for party in plan.attendees]
        ),
        "instance_id": plan.instance_id,
        "occurrence": (
            _occurrence_json(plan.occurrence) if carried and plan.occurrence is not None else None
        ),
        "item": snapshot,
    }


def _plan_of(spec: ComposeSpec) -> tuple[InvitePlan, dict[str, Any] | None]:
    """The plan a recorded spec says, and the item snapshot it carries (None: the item is read)."""
    detail = spec.detail
    if detail is None:
        raise ValueError("a meeting message is recorded with its detail")
    carried = detail.get("occurrence")
    attendees = detail.get("attendees")
    plan = InvitePlan(
        method=str(detail["method"]),
        sequence=int(detail["sequence"]),
        addressed=tuple(_party_of(entry) for entry in detail["addressed"]),
        attendees=None if attendees is None else tuple(_party_of(entry) for entry in attendees),
        instance_id=detail.get("instance_id"),
        occurrence=None if carried is None else Occurrence(**carried),
        save_copy=bool(detail.get("save_copy")),
    )
    snapshot = detail.get("item")
    return plan, snapshot if isinstance(snapshot, dict) else None


def _record_invite(
    session: Session, mailbox: Mailbox, item: Item, plan: InvitePlan, *, device_id: int | None
) -> None:
    """Record the REQUEST or CANCEL of ``plan`` in the caller's transaction: one ``composing``
    outbound row, and a note on the session for whoever composes after the commit
    (:func:`~pyexchangeserver.pendingsend.compose_pending_sends`). Nothing is composed.

    The CANCEL of a whole meeting records the item as it is, because the same transaction may be
    the one that removes it (a hard delete from the phone, from the Mac, from the web): there would
    be nothing to read after the commit. The one copy of the notes that costs, written once into
    the spec and gone when the row is filled."""
    from .pendingsend import PendingAction, note_pending_sends, record_send  # lazy, as above

    session.flush()  # (the item has its id; the properties above are written)
    whole = plan.method == "CANCEL" and plan.attendees is None and plan.instance_id is None
    snapshot = _snapshot_json(item) if whole else None
    body = snapshot["body"] if snapshot is not None else item.body
    weight = len(body) if isinstance(body, str) else 0
    cancel = plan.method == "CANCEL"
    send = record_send(
        session,
        mailbox,
        action=PendingAction.MEETING_CANCEL if cancel else PendingAction.MEETING_REQUEST,
        recipients=[party.email for party in plan.addressed],
        item_id=item.id,
        envelope_from=mailbox.owner.primary_address,
        detail=_plan_detail(plan, snapshot),
        weight=weight,
        device_id=device_id,
    )
    note_pending_sends(session, [send])


@dataclass(frozen=True, slots=True)
class ComposedInvite:
    """A recorded REQUEST or CANCEL, composed: the message, its reading when a copy of it is going
    to be stored here (the Sent copy, a local attendee), the organizer's address, the plan it was
    composed under (the recorded one, with the people addressed the meeting still lists) and which
    of them have a mailbox here (lower-cased addresses, as they were when it was composed)."""

    email: bytes
    reading: PreparedDelivery | None
    organizer_email: str
    plan: InvitePlan
    local: frozenset[str]
    #: The message cut and its body hashed when it was composed, with no transaction open:
    #: the copies and the queued row are given it, and hash nothing.
    mime: Mime | None = None


def weigh_recorded_invite(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> int | None:
    """The length of the notes of the meeting a recorded message is about, in characters, or None
    when the item is gone: what the large-message slot is sized by before the item is read. A
    CANCEL that carries the item says it."""
    _plan, snapshot = _plan_of(spec)
    if snapshot is not None:
        body = snapshot.get("body")
        return len(body) if isinstance(body, str) else 0
    with session_scope(reader) as db:
        row = db.execute(
            select(Item.mailbox_id, func.length(Item.body)).where(Item.id == spec.item_id)
        ).first()
    if row is None or row[0] != mailbox_id:
        return None
    return int(row[1] or 0)


def compose_recorded_invite(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> ComposedInvite:
    """The message a recorded REQUEST or CANCEL is, composed after the commit.

    The meeting is read in a short read of its own, as it is now (a CANCEL of a whole meeting
    brings it), and detached: the read ends before the composing starts, because a read snapshot
    held through seconds of work stops every checkpoint. The SEQUENCE and the method are those the
    transaction settled, and so are the people addressed -- those of them the meeting still lists:
    a REQUEST recorded for somebody a later change took off the meeting is not sent to him (that
    change tells him, by a CANCEL, and a REQUEST composed after it would put him back on a meeting
    he is not on). Raises :class:`~pyexchangeserver.pendingsend.GoneError` when the organizer, the
    meeting or the people it was for are gone."""
    plan, snapshot = _plan_of(spec)
    with session_scope(reader) as db:
        mailbox = db.get(Mailbox, mailbox_id) if mailbox_id is not None else None
        if mailbox is None:
            raise _gone("the mailbox is gone")
        organizer = Party(email=mailbox.owner.primary_address, name=mailbox.owner.display_name)
        own = own_addresses(mailbox)
        if snapshot is not None:
            item = _item_of_snapshot(snapshot)
        else:
            found = db.scalars(
                select(Item)
                .where(Item.id == spec.item_id)
                .options(
                    selectinload(Item.properties), selectinload(Item.recipients), undefer(Item.body)
                )
            ).first()
            if found is None or found.mailbox_id != mailbox.id:
                raise _gone("the meeting is gone")
            item = found
            db.expunge(item)
        plan = _addressed_still_listed(plan, item)
        local = frozenset(
            party.email.strip().lower()
            for party in plan.addressed
            if _local_mailbox(db, party.email) is not None
        )
    email = compose_invite(item, organizer, own, plan)
    stored_here = plan.save_copy or bool(local)
    mime = Mime(email)
    return ComposedInvite(
        email,
        prepare_delivery(email, mime=mime) if stored_here else None,
        organizer.email,
        plan,
        local,
        mime,
    )


def _addressed_still_listed(plan: InvitePlan, item: Item) -> InvitePlan:
    """``plan`` with only the people the meeting ``item`` lists now among those addressed, for a
    REQUEST: the attendees an earlier change took off the meeting are not sent the message that
    was recorded for them before it. A CANCEL says who it is for (they are no longer on the item),
    and is not narrowed. Raises :class:`~pyexchangeserver.pendingsend.GoneError` when nobody is
    left."""
    if plan.method != "REQUEST":
        return plan
    listed = _attendee_parties(item)
    still = tuple(party for party in plan.addressed if party.email.strip().lower() in listed)
    if len(still) == len(plan.addressed):
        return plan
    if not still:
        raise _gone("everybody it was for has been taken off the meeting since")
    logger.info(
        "A meeting REQUEST is addressed to %d of the %d people recorded: the others were taken "
        "off the meeting since",
        len(still),
        len(plan.addressed),
    )
    return replace(plan, addressed=still)


#: The Sent copy, among the copies a recorded REQUEST or CANCEL has stored so far.
_SENT_COPY = "#sent"
#: How many bytes of copies one write transaction of a fill takes, at least one copy: the
#: copies of a message of a megabyte or more go one to a transaction, and those of a small message
#: all together, as they always did.
_COPIES_PER_TRANSACTION = 1024 * 1024


def _copies_stored(row: OutboundMessage) -> list[str]:
    """The copies a ``composing`` REQUEST or CANCEL has stored so far, as its ``envelope_to`` says
    (``[]`` until the first, which a row of this kind has anyway): the Sent copy (``#sent``) and
    the lower-cased address of each local attendee. What lets a fill that is taken up again --
    after a crash, or a busy database -- store the copies it has not stored, and no copy twice."""
    try:
        stored = json.loads(row.envelope_to or "[]")
    except ValueError:
        return []
    return [str(entry) for entry in stored] if isinstance(stored, list) else []


def fill_recorded_invite(turn: Turn, spec: ComposeSpec, composed: ComposedInvite) -> str:
    """The end of a recorded REQUEST or CANCEL: the copies are stored and the row is the queued
    message, or is deleted (a meeting of local attendees leaves nothing in the queue, as it never
    did).

    The copies are stored in as few write transactions as keep each short: one transaction takes
    copies up to a megabyte of message, and one at least (:data:`_COPIES_PER_TRANSACTION`), so that
    five attendees of a message of 16 MiB hold the lock for one copy at a time and not for five.
    The row keeps which copies are stored (``envelope_to``, :func:`_copies_stored`); the last
    transaction relays the message to whoever has no copy -- the remote attendees, and anybody
    local when it was composed who is not any more -- and delivers to the one who became local
    since (the message is read for his copy then, in that transaction). A fill that is taken up
    again after a crash stores what is left."""
    plan, email = composed.plan, composed.email
    shared = composed.reading

    def reading() -> PreparedDelivery:
        nonlocal shared
        if shared is None:
            logger.info(
                "A meeting message is read again inside its transaction: "
                "an attendee became local since it was composed"
            )
            shared = prepare_delivery(email, mime=composed.mime)
        return shared

    def store_copy(db: Session, row: OutboundMessage, what: str) -> None:
        stored = _copies_stored(row)
        if what in stored:
            return
        if what == _SENT_COPY:
            mailbox = db.get(Mailbox, row.mailbox_id) if row.mailbox_id is not None else None
            if mailbox is None:
                raise _gone("the mailbox is gone")
            store_delivery(db, mailbox, reading(), folder_role=SpecialFolder.SENT)
        else:
            target = _local_mailbox(db, what)
            if target is None:
                return  # (not here any more: the last transaction relays it)
            store_delivery(db, target, reading())
        row.envelope_to = json.dumps([*stored, what])

    def finish(db: Session, row: OutboundMessage) -> str:
        stored = _copies_stored(row)
        remote: list[str] = []
        for party in plan.addressed:
            key = party.email.strip().lower()
            if key in stored:
                continue
            target = _local_mailbox(db, party.email)
            if target is None:
                remote.append(party.email)
            else:
                store_delivery(db, target, reading())  # (became local since it was composed)
        if not remote:
            db.delete(row)
            return "delivered locally"
        from .pendingsend import ComposeSpec  # lazy, as above

        row.envelope_from = composed.organizer_email
        row.envelope_to = json.dumps(remote)
        row.mime_blob = _row_message(email, composed.mime, shared)
        row.state = OutboundState.QUEUED
        row.next_attempt_at = datetime.now(UTC)
        row.attempts = 0
        row.last_error = None  # (what an earlier claim met is not the relay's)
        # (what is kept of the spec is where the message came from; the item it carried is gone)
        row.compose_spec = ComposeSpec(
            spec.action, spec.recipients, spec.item_id, spec.token
        ).dumps()
        return "queued for relay"

    copies = [_SENT_COPY] if plan.save_copy else []
    copies += [
        party.email.strip().lower()
        for party in plan.addressed
        if party.email.strip().lower() in composed.local
    ]
    per_transaction = max(1, _COPIES_PER_TRANSACTION // max(len(email), 1))
    steps: list[str | None] = [*copies, None]  # (None: the last, which relays or deletes the row)
    went = ""
    for start in range(0, len(steps), per_transaction):
        with turn() as (db, row):
            for what in steps[start : start + per_transaction]:
                if what is None:
                    went = finish(db, row)
                else:
                    store_copy(db, row, what)
    return went


def export_vcalendar(item: Item, organizer: Party) -> str:
    """The iCalendar text of an appointment as it stands: what ``t:MimeContent`` of a calendar item
    carries ([MS-OXWSCORE] R23091), built with the writer the invitations use.

    One VEVENT, in UTC (an all-day event as dates, a recurring one with its RRULE, a single day of
    somebody's series with its RECURRENCE-ID). A meeting that lists attendees is a REQUEST, anything
    else a PUBLISH ([RFC 5546] 1.4). It queues and mails nothing, and does not touch the item.
    """
    rec_json = _prop(item, RECURRENCE_KEY)
    rrule = to_rrule(Recurrence.from_json(rec_json)) if rec_json else None
    dtstart, dtend = item_times(item)
    day = orphan_instance(item)
    if calendar_prop(item, "AllDayEvent") == "1":
        day = day.removesuffix("T000000Z") if day else None
        dtstart, dtend, *_ = _respelled(
            lambda compact: compact[:8], True, dtstart, dtend, None, [], []
        )
        rrule = _until_as_date(rrule)
    attendees = list(_attendee_parties(item).values())
    return build_vcalendar(
        uid=calendar_prop(item, "UID") or f"{item.mailbox_id}-{item.mid}@pyexchange",
        dtstamp=calendar_prop(item, "DtStamp") or _created_of(item).strftime("%Y%m%dT%H%M%SZ"),
        dtstart=dtstart,
        dtend=dtend,
        summary=item.subject,
        organizer=organizer,
        attendees=attendees,
        location=location_text(item),
        description=description_text(item),
        rrule=rrule,
        recurrence_id=day,
        busy_status=int(calendar_prop(item, "BusyStatus") or "2"),
        method="REQUEST" if attendees else "PUBLISH",
        all_day=calendar_prop(item, "AllDayEvent") == "1",
        sequence=_sequence(item),
        sensitivity=item_sensitivity(item),
        importance=item_importance(item),
        response_requested=item_response_requested(item),
        online=item_online(item),
        reminder_minutes=item_reminder_minutes(item),
    )


def cancel_meeting(
    session: Session, mailbox: Mailbox, item: Item, *, save_copy: bool = False
) -> None:
    """Queue the iMIP CANCEL to the attendees and set the cancelled MeetingStatus bit.

    The item is marked MeetingStatus 5 (meeting cancelled, organizer) and gets a bumped change
    number; where it goes next is the caller's: EWS CancelCalendarItem moves it to Deleted Items
    (:func:`pyexchangeserver.ews.operations.createitem._cancel_calendar_item`), a DeleteItem
    moves or removes it. ``save_copy`` files the cancellation in the
    organizer's Sent Items (EWS CancelCalendarItem with SendAndSaveCopy). A meeting whose
    REQUEST was never sent (:func:`invitations_pending`) mails nothing: it is cancelled for
    the organizer alone.
    """
    if not invitations_pending(item):
        bump_sequence(item)
        enqueue_invite(session, mailbox, item, method="CANCEL", save_copy=save_copy)
    # (A meeting saved and never sent has nobody holding it: there is nobody to cancel it for.)
    _set_prop(item, "MeetingStatus", str(meeting_status(item) | CANCELLED_BIT))
    touch_item(session, item)


# --------------------------------------------------------------------------- #
# Organizer side, inbound: who answered
# --------------------------------------------------------------------------- #


def attendee_proposals(item: Item) -> dict[str, tuple[str, str]]:
    """Each attendee's proposed new time on the organizer's ``item``: lower-cased address ->
    ``(start, end)`` in compact UTC. Never raises; a garbled row reads as no proposals. The
    proposals made for one occurrence of a series are :func:`occurrence_proposals`."""
    return {
        address: window
        for address, window in _proposal_windows(item).items()
        if _OCCURRENCE_KEY_SEPARATOR not in address
    }


def occurrence_proposals(item: Item, instance_id: str) -> dict[str, tuple[str, str]]:
    """The new times attendees proposed for the occurrence ``instance_id`` (canonical compact UTC)
    of the organizer's series ``item``: lower-cased address -> ``(start, end)``."""
    suffix = f"{_OCCURRENCE_KEY_SEPARATOR}{instance_id}"
    return {
        address[: -len(suffix)]: window
        for address, window in _proposal_windows(item).items()
        if address.endswith(suffix)
    }


#: Separates the address from the occurrence in the keys of :data:`PROPOSALS_KEY` and
#: :data:`REPLY_MARKS_KEY` (an address holds no ``|``).
_OCCURRENCE_KEY_SEPARATOR = "|"


def _proposal_windows(item: Item) -> dict[str, tuple[str, str]]:
    windows: dict[str, tuple[str, str]] = {}
    for key, entry in _load_marks(_prop(item, PROPOSALS_KEY)).items():
        if isinstance(entry, list) and len(entry) == 3:
            start, end, _stamp = entry
            if isinstance(start, str) and isinstance(end, str):
                windows[key] = (start, end)
    return windows


def _record_proposal(
    item: Item,
    address: str,
    proposal: tuple[str, str] | None,
    dtstamp: str,
    instance_id: str | None = None,
) -> bool:
    """Keep ``address``'s proposed time on ``item``, or undo it ([MS-OXOCAL] 3.1.4.8.5.3);
    whether anything changed.

    A COUNTER sets it. An answer that proposes nothing undoes the previous proposal -- unless it
    is no later than the proposal it would undo (a REPLY and the COUNTER that rides with it are
    built in one action and can arrive in either order). A recurring series takes none for itself:
    "this value cannot be TRUE for attendees in a recurring series" (2.2.4.10.4) -- but the value
    is for "the single-instance Meeting object or Exception object" (2.2.4.10.5), so a proposal
    for ONE occurrence of it (``instance_id``) is kept under that occurrence.
    """
    key = address if instance_id is None else f"{address}{_OCCURRENCE_KEY_SEPARATOR}{instance_id}"
    held = _load_marks(_prop(item, PROPOSALS_KEY))
    before = json.dumps(held, sort_keys=True)
    if proposal is not None:
        if instance_id is not None or not _prop(item, RECURRENCE_KEY):
            held[key] = [proposal[0], proposal[1], dtstamp]
    elif key in held:
        entry = held[key]
        stamp = entry[2] if isinstance(entry, list) and len(entry) == 3 else ""
        if not (dtstamp and isinstance(stamp, str) and stamp and dtstamp <= stamp):
            del held[key]
    changed = json.dumps(held, sort_keys=True) != before
    if changed:
        _set_prop_by_key(item, PROPOSALS_KEY, json.dumps(held))
    return changed


def response_times(item: Item) -> dict[str, str]:
    """The stored attendee reply times (lower-cased address -> compact UTC), never raising."""
    return {
        key: value
        for key, value in _load_exceptions_json(_prop(item, RESPONSE_TIMES_KEY)).items()
        if isinstance(value, str)
    }


def _exception_attendee(rows: object, address: str) -> dict[str, object] | None:
    """The attendee row of an occurrence exception with this (lower-cased) address, or None."""
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and str(row.get("Email") or "").strip().lower() == address:
            return cast("dict[str, object]", row)
    return None


def _replying_for_itself(session: Session, sender: str, attendee: str) -> bool:
    """Whether a response sent from ``sender`` may speak for ``attendee`` (lower-cased).

    The same address (case-insensitively), or -- for a LOCAL sender -- any address of the
    sender's own mailbox: a user answers from the alias the invitation named or from the primary,
    and both are theirs (:func:`own_addresses`).
    """
    from_address = sender.strip().lower()
    if not from_address:
        return False
    if from_address == attendee:
        return True
    mailbox = _local_mailbox(session, from_address)
    return mailbox is not None and attendee in own_addresses(mailbox)


def _load_marks(raw: str | None) -> dict[str, object]:
    """A bag-only JSON object, never raising: garbage reads as empty."""
    try:
        loaded = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _reply_outdated(sequence: int | None, stamp: str, mark: object) -> bool:
    """Whether a REPLY at (``sequence``, ``stamp``) is older than the answer ``mark`` recorded.

    A lower SEQUENCE, or the same one and an earlier DTSTAMP ([MS-OXOCAL] 3.1.5.2: the response's
    critical-change time against the track-status time already on the attendee). What either
    side does not carry decides nothing, and an equal version is not outdated (the later of two
    equal answers wins, as it always did).
    """
    if not (isinstance(mark, list) and len(mark) == 2):
        return False
    held_sequence, held_stamp = mark
    if isinstance(held_sequence, bool) or not isinstance(held_sequence, int):
        held_sequence = None
    if not isinstance(held_stamp, str):
        held_stamp = ""
    if sequence is not None and held_sequence is not None and sequence != held_sequence:
        return sequence < held_sequence
    return bool(stamp and held_stamp and stamp < held_stamp)


def _series_sequence(item: Item) -> int | None:
    """The SEQUENCE the attendees of the series were last all sent (None before it was kept)."""
    text = (_prop(item, SERIES_SEQUENCE_KEY) or "").strip()
    return int(text) if text.isdigit() else None


def _is_occurrence_of(item: Item, instance_id: str) -> bool:
    """Whether ``instance_id`` names an occurrence of ``item``'s recurring series.

    A series this server cannot expand has no occurrences to check against: its RECURRENCE-IDs
    are taken as they come (they are the ones its own REQUESTs carried).
    """
    from .occurrences import series_of  # lazy: occurrences imports this module

    if not _prop(item, RECURRENCE_KEY):
        return False
    series = series_of(item)
    if series is None:
        return True
    instant = parse_instant(instance_id)
    return instant is not None and series.is_occurrence(instant)


def _apply_occurrence_response(
    session: Session,
    item: Item,
    instance_id: str,
    address: str,
    status: int,
    version: tuple[int | None, str],
    marks: dict[str, object],
    proposal: tuple[str, str] | None = None,
) -> Item | None:
    """Record an attendee's answer to ONE occurrence on the organizer's copy; the item, else None.

    [MS-OXOCAL] 3.1.4.8.5.2: an answer to an occurrence that is already an exception updates that
    exception, and one to an occurrence that is not an exception yet gets the exception made "so
    that the response can be recorded"; an instance deleted from the series has its answer
    discarded. Here the exception carries its own attendee list (EAS ``calendar:Exception`` /
    ``Attendees``); a new one is seeded from the series' guests, each at the status the series
    shows them, and the responder's is the answer. Anyone not on the guest list, and an instant
    the series has no occurrence at, change nothing.

    ``proposal`` is the new time the attendee proposes for THIS occurrence along with the answer
    ([MS-OXOCAL] 3.1.4.8.5.3: the recipient row of the Exception object carries it, 2.2.4.10.5):
    kept beside the answer, whether or not the answer itself changed anything, and undone by a
    later answer that proposes nothing (:func:`_record_proposal`).
    """
    sequence, stamp = version
    loaded = _load_exceptions_json(_prop(item, EXCEPTIONS_KEY))
    exceptions = {canonical_instance_id(key): loaded[key] for key in sorted(loaded)}
    entry = exceptions.get(instance_id)
    if isinstance(entry, dict) and entry.get("Deleted"):
        return None
    mark_key = f"{address}{_OCCURRENCE_KEY_SEPARATOR}{instance_id}"
    if _reply_outdated(sequence, stamp, marks.get(mark_key)):
        return None
    rows = entry.get("Attendees") if isinstance(entry, dict) else None
    if not isinstance(rows, list):
        if not isinstance(entry, dict) and not _is_occurrence_of(item, instance_id):
            return None
        rows = [
            {
                "Email": r.email_address,
                "Name": r.display_name,
                "AttendeeStatus": served_attendee_status(item, r),
                "AttendeeType": r.attendee_type,
            }
            for r in item.recipients
            if r.recipient_type == RecipientType.TO and (r.email_address or "").strip()
        ]
    row = _exception_attendee(rows, address)
    if row is None:
        return None
    answered = row.get("AttendeeStatus") != status
    if answered:
        row["AttendeeStatus"] = status
        exceptions[instance_id] = {**(entry if isinstance(entry, dict) else {}), "Attendees": rows}
        _set_prop_by_key(item, EXCEPTIONS_KEY, json.dumps(exceptions))
        marks[mark_key] = [sequence, stamp]
        _set_prop_by_key(item, REPLY_MARKS_KEY, json.dumps(marks))
    proposed = _record_proposal(item, address, proposal, stamp, instance_id)
    return touch_item(session, item) if answered or proposed else None


def apply_attendee_response(
    session: Session,
    mailbox: Mailbox,
    *,
    uid: str,
    attendee: str,
    partstat: str,
    sender: str,
    recurrence_id: str = "",
    when: datetime | None = None,
    sequence: int | None = None,
    dtstamp: str = "",
    proposal: tuple[str, str] | None = None,
) -> Item | None:
    """Record an attendee's answer on the organizer's meeting; the changed item, else None.

    Called for a delivered iMIP REPLY (and a COUNTER, which arrives as ``TENTATIVE``, RFC 5546
    §3.2.7) so the organizer's calendar shows who accepted. The meeting is found by ``uid`` on
    ``mailbox``'s calendar and must be one this mailbox organizes and has not cancelled -- a
    REPLY that reaches an attendee's copy, a delegate or a stranger changes nothing. The
    replying ``attendee`` (compared case-insensitively) must be on the attendee list; anyone
    else is filed as mail only. The change number moves, so EAS and EWS both re-sync it.

    The response must also come FROM the attendee it names (``sender``, the message's From
    address): Exchange tracks by the sender of the response, so one person cannot answer for
    another. An ATTENDEE that is another address of the sender's own local mailbox (primary or
    alias, :func:`own_addresses`) counts as the sender. A response with no From is no one's.

    ``sequence`` (the SEQUENCE of the request answered) and ``dtstamp`` (when it was answered)
    order the answers ([MS-OXOCAL] 3.1.5.2, RFC 5546 section 2.1.4): one to an older version of the
    meeting than the series was last sent, or older than the answer already recorded for the
    attendee, is outdated -- filed, not recorded. The recorded reply time is the REPLY's own
    DTSTAMP (never later than ``when``, so a wrong clock cannot hold off later answers), else
    ``when``.

    ``recurrence_id`` (the answer is for one occurrence) records it on that occurrence's
    exception (:func:`_apply_occurrence_response`) and leaves the series alone -- an occurrence has
    no attendee status on the item itself.

    ``proposal`` is the ``(start, end)`` new time a COUNTER proposes with its answer: it is
    recorded beside the attendee's response and never changes it ([MS-OXOCAL] 3.1.4.8.4.1,
    3.1.4.8.5.3 -- the attendee Accepted, Tentatively Accepted or Declined AND proposed a time).
    """
    status = ATTENDEE_STATUS_BY_PARTSTAT.get(partstat.strip().upper())
    address = attendee.strip().lower()
    if status is None or not address or not uid:
        return None
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return None
    item = organizers_meeting(session, calendar, uid)
    if item is None or not live_organizer_meeting(item):
        return None
    if not _replying_for_itself(session, sender, address):
        logger.info(
            "meeting response from %s names attendee %s; tracking not updated",
            sender.strip(),
            attendee.strip(),
        )
        return None
    received = (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    answered_at = dtstamp if dtstamp and dtstamp <= received else received
    marks = _load_marks(_prop(item, REPLY_MARKS_KEY))
    if recurrence_id:
        return _apply_occurrence_response(
            session, item, recurrence_id, address, status, (sequence, dtstamp), marks, proposal
        )
    series_sequence = _series_sequence(item)
    if sequence is not None and series_sequence is not None and sequence < series_sequence:
        logger.info(
            "meeting response to an older version of the meeting (SEQUENCE %d) not recorded",
            sequence,
        )
        return None
    if _reply_outdated(sequence, dtstamp, marks.get(address)):
        logger.info("an outdated meeting response (older than the one recorded) was not recorded")
        return None
    recipient = next(
        (
            r
            for r in item.recipients
            if r.recipient_type == RecipientType.TO
            and (r.email_address or "").strip().lower() == address
        ),
        None,
    )
    if recipient is None:
        return None
    recipient.attendee_status = status
    times = _load_exceptions_json(_prop(item, RESPONSE_TIMES_KEY))
    times[address] = answered_at
    _set_prop_by_key(item, RESPONSE_TIMES_KEY, json.dumps(times))
    marks[address] = [sequence, dtstamp]
    _set_prop_by_key(item, REPLY_MARKS_KEY, json.dumps(marks))
    _record_proposal(item, address, proposal, dtstamp)
    return touch_item(session, item)


# --------------------------------------------------------------------------- #
# Attendee side: materialise the appointment + iMIP REPLY
# --------------------------------------------------------------------------- #


def _answered_busy_status(request: Item, response_type: int) -> str:
    """The BusyStatus an answered copy shows ([MS-OXOCAL] 3.1.4.8.1 / 3.1.4.8.2): what the
    organizer intended (PidLidIntendedBusyStatus, Busy unless the invitation said) once accepted;
    Tentative when tentatively accepted, unless the organizer intended Free, which stays Free."""
    intended = (calendar_prop(request, "IntendedBusyStatus") or "2").strip()
    intended = intended if intended.isdigit() else "2"
    if response_type == RESPONSE_TENTATIVE:
        return "0" if intended == "0" else "1"
    return intended


def appointment_properties(request: Item, response_type: int) -> list[ItemProperty]:
    """The Calendar property rows for the appointment an invite response creates."""
    props = [
        _uni(_key(tag), value)
        for tag in _CARRIED
        if (value := calendar_prop(request, tag)) is not None
    ]
    # Carry the recurrence pattern too, so a recurring invite is accepted as a
    # recurring appointment rather than a single occurrence.
    recurrence = _prop(request, RECURRENCE_KEY)
    if recurrence is not None:
        props.append(_uni(RECURRENCE_KEY, recurrence))
    # Carry per-occurrence exceptions ([MS-ASCAL] 2.2.2.20) the same way, so accepting
    # a recurring invite that bundled overrides materialises them; refresh_appointment
    # then reconciles them with any device-made edits under the B3.0 keep-rule.
    exceptions = _prop(request, EXCEPTIONS_KEY)
    if exceptions is not None:
        props.append(_uni(EXCEPTIONS_KEY, exceptions))
    props.extend(spoken_of(request))
    # The importance the invitation states travels with the other facts of the meeting.
    importance = _prop(request, _IMPORTANCE_NAME_KEY)
    if importance in _IMPORTANCE_BY_NAME_ROWS:
        props.append(_uni(_IMPORTANCE_NAME_KEY, importance or ""))
    props.append(_uni(_key("MeetingStatus"), str(MEETING_ATTENDEE)))
    props.append(_uni(_key("ResponseType"), str(response_type)))
    # When the user answered ([MS-ASCAL] 2.2.2.2 AppointmentReplyTime): served from the moment of
    # the answer, and never before it ("if no action has been taken on a meeting request, the
    # server MUST NOT include the AppointmentReplyTime element").
    props.append(_uni(_key("AppointmentReplyTime"), _now_compact()))
    props.append(_uni(_key("BusyStatus"), _answered_busy_status(request, response_type)))
    # Round out the MS-ASCAL appointment minimum (DtStamp/Sensitivity/AllDayEvent;
    # Timezone unless all-day) so the materialised item is not under-populated.
    props.append(_uni(_key("DtStamp"), _now_compact()))
    if calendar_prop(request, "Sensitivity") is None:  # the invite's CLASS, else normal
        props.append(_uni(_key("Sensitivity"), "0"))
    all_day = calendar_prop(request, "AllDayEvent")
    if all_day is None:
        props.append(_uni(_key("AllDayEvent"), "0"))
    if all_day != "1":
        # The zone the invite named (stored on the request by delivery), else UTC.
        props.append(_uni(_key("Timezone"), calendar_prop(request, "Timezone") or _utc_blob()))
    return props


def existing_appointment(
    session: Session, calendar: Folder, uid: str | None, day: DayName | None = None
) -> Item | None:
    """The calendar's copy of the meeting with this UID (a prior response's copy), or None.

    The attendee's copy of someone else's meeting -- else the mailbox's own meeting, which an
    answer must recognise to leave alone. Never a user-authored appointment that shares the UID
    (:func:`pyexchangeserver.delivery.meeting_by_uid`): answering, declining or refreshing the
    copy of an invitation must not touch it. ``day`` is the day the message names, if it is
    about one day of a series: the copy is then the series, or the item of that very day.
    """
    return meeting_by_uid(session, calendar, uid, day=day)


def organizers_meeting(session: Session, calendar: Folder, uid: str | None) -> Item | None:
    """The meeting with this UID that THIS mailbox organizes (cancelled or not), or None: what an
    attendee's REPLY or COUNTER is about. Not an attendee's copy of the same UID, not a plain
    appointment."""
    return meeting_by_uid(session, calendar, uid, organized=True)


def refresh_appointment(
    session: Session, existing: Item, request: Item, response_type: int
) -> None:
    """Replace an existing appointment's Calendar fields from a new invite.

    ``existing`` may *be* ``request`` — when the response targets the attendee's
    own Calendar copy directly ([MS-ASCMD] MeetingResponse on the Calendar
    folder, S09_TC11) the UID lookup resolves to the same item. Snapshot the new
    rows from ``request`` before clearing ``existing`` so that self-reference
    does not read fields already stripped.

    The full ``eas:Calendar:*`` strip would also discard DEVICE-made occurrence
    edits on every re-accept (accept invite → edit one occurrence on the phone →
    organizer re-sends the SAME pattern → re-accept → edit gone — the same
    "reverting across devices" hole B3 closes). So the stored exceptions are
    snapshotted before the strip and merged back (existing | request, request
    winning per InstanceId) iff the request names the SAME series (the B3.0
    predicate); a rewritten pattern or moved start drops them for request-only.
    """
    # Snapshot the exception/series fields BEFORE the strip makes them unreadable.
    kept_series = SeriesKept.of(existing)
    new_props = appointment_properties(request, response_type)
    # Snapshot the title, the body columns and the guest list too (existing may *be* request --
    # see docstring), so a re-sent invite's new description / Join link / guests are carried onto
    # the calendar item like Exchange does, not just the request in the Inbox. (Taken from what
    # the invite SAYS -- its SUMMARY and DESCRIPTION -- not from the mail around it.)
    text = calendar_copy_text(request)
    guests = guest_recipients(request, existing.folder.mailbox)
    # The attendee's own settings on the copy (their reminder) are not the invitation's to
    # rewrite: snapshot them before the strip and put them back after it. The invite's own
    # alert only seeds a copy that has none.
    owned = {_key(tag) for tag in USER_OWNED_CALENDAR_TAGS}
    kept = [
        _uni(p.prop_key, p.value_text)
        for p in existing.properties
        if p.prop_key in owned and p.value_text is not None
    ]
    held_keys = {row.prop_key for row in kept}
    new_props = [p for p in new_props if p.prop_key not in held_keys]
    existing.properties[:] = [
        p
        for p in existing.properties
        if not (p.prop_key.startswith("eas:Calendar:") or p.prop_key == _IMPORTANCE_NAME_KEY)
    ]
    session.flush()  # clear old rows before re-adding to avoid a UNIQUE collision
    existing.properties.extend(new_props)
    taken = {p.prop_key for p in new_props}
    existing.properties.extend(row for row in kept if row.prop_key not in taken)
    existing.subject = text.subject
    if guests:  # the invite's guest list replaces the one the copy listed
        existing.recipients[:] = guests
    # existing | request, request winning per canonical InstanceId -- but their own answer to an
    # occurrence the request's restated override does not move stays, and so does what the
    # organizer has said of one occurrence since that request.
    kept_series.put_back(existing, arrives=False)
    update_item(  # bumps change_number so the client re-syncs it
        session,
        existing,
        native_body_type=text.native_body_type,
        body=text.body,
        body_preview=text.body_preview,
    )


def _answers_one_occurrence_of(series: Item, request: Item) -> bool:
    """Whether ``request`` is a REQUEST for ONE occurrence of the recurring copy ``series``.

    Such a message (:mod:`.delivery` stores the occurrence it names as ``RecurrenceId``) is not
    the series: answering it answers that occurrence alone. A copy that does not repeat (an
    invitation to a single occurrence of someone else's series, placed on its own) is the
    occurrence itself, and an answer to it is the ordinary one.
    """
    return (
        request is not series
        and bool(calendar_prop(request, "RecurrenceId"))
        and bool(_prop(series, RECURRENCE_KEY))
    )


def _occurrence_entry(
    item: Item, instance_id: str
) -> tuple[str, dict[str, object], dict[str, object]]:
    """``(canonical InstanceId, the item's exceptions by canonical InstanceId, the entry of this
    occurrence as it stands)``; the entry is ``{}`` for an occurrence nobody has edited. A copy:
    nothing the caller does to it reaches the item."""
    canonical = canonical_instance_id(instance_id)
    loaded = _load_exceptions_json(_prop(item, EXCEPTIONS_KEY))
    exceptions = {canonical_instance_id(key): loaded[key] for key in sorted(loaded)}
    stored = exceptions.get(canonical)
    previous = cast("dict[str, object]", copy.deepcopy(stored)) if isinstance(stored, dict) else {}
    return canonical, exceptions, previous


def occurrence_to_answer(item: Item, instance_id: str) -> Occurrence | None:
    """The :class:`Occurrence` an answer to ``instance_id`` of the recurring copy ``item`` would
    describe in its REPLY (:func:`answer_occurrence` makes it from what :func:`record_occurrence_
    response` returns), or None when the occurrence is deleted already. Reads only: for the caller
    that composes the REPLY before it answers."""
    canonical, _, previous = _occurrence_entry(item, instance_id)
    if previous.get("Deleted"):
        return None
    return occurrence_from_entry(canonical, previous)


def record_occurrence_response(
    session: Session, item: Item, instance_id: str, response_type: int
) -> tuple[str, dict[str, object]] | None:
    """Record the user's answer to ONE occurrence of their recurring copy ([MS-ASCMD] 2.2.1.11).

    An accept / tentative stores the answer on that occurrence's exception (``ResponseType``, and
    ``BusyStatus`` Busy / Tentative), creating the exception if the occurrence was never edited
    (as Exchange does), and leaves the series' own answer alone; a decline removes the occurrence
    from the calendar, as a Deleted exception, the way Exchange does. Returns the canonical
    InstanceId and the entry as it stood BEFORE (so the REPLY can carry an edited occurrence's own
    times), or None when the occurrence is already deleted -- there is nothing to answer.
    """
    canonical, exceptions, previous = _occurrence_entry(item, instance_id)
    if previous.get("Deleted"):
        return None
    if response_type == RESPONSE_DECLINED:
        exceptions[canonical] = {"Deleted": True}
    else:
        exceptions[canonical] = {
            **previous,
            "ResponseType": str(response_type),
            "BusyStatus": "1" if response_type == RESPONSE_TENTATIVE else "2",
        }
    _set_prop_by_key(item, EXCEPTIONS_KEY, json.dumps(exceptions))
    touch_item(session, item)
    return canonical, previous


def answer_occurrence(
    session: Session,
    mailbox: Mailbox,
    series: Item,
    instance_id: str,
    response_type: int,
    partstat: str,
    *,
    send_reply: bool = True,
    device_id: int | None = None,
    counter: tuple[str, str] | None = None,
    comment: str = "",
    reply_save_to: Folder | None = None,
    prepared: PreparedReply | None = None,
) -> str | None:
    """Answer ONE occurrence of the attendee's recurring copy ``series`` (EAS MeetingResponse with
    an InstanceId, EWS AcceptItem / TentativelyAcceptItem / DeclineItem naming an occurrence).

    The answer lands on that occurrence's exception (:func:`record_occurrence_response`), the
    organizer's REPLY (when ``send_reply``) and ``counter`` -- an optional ``(start, end)`` new-time
    proposal -- are for that occurrence alone (RFC 5546 §3.2.3, RECURRENCE-ID), and the
    one-occurrence REQUEST messages still waiting in the Inbox for it are retired: answering from
    the calendar is the same answer to the same occurrence. ``comment`` is the responder's text for
    the organizer (:func:`enqueue_reply`); ``reply_save_to`` files a copy of the REPLY in a folder
    of the responder's (and, with ``send_reply`` False, keeps it from the organizer: a SaveOnly).
    ``prepared`` is the REPLY composed in advance, which :func:`enqueue_reply` uses if it is the
    message it would make. Returns the canonical InstanceId, or None when the occurrence is
    already deleted.
    """
    recorded = record_occurrence_response(session, series, instance_id, response_type)
    if recorded is None:
        return None
    canonical, previous = recorded
    occurrence = occurrence_from_entry(canonical, previous)
    if send_reply or reply_save_to is not None:
        enqueue_reply(
            session,
            mailbox,
            series,
            partstat,
            device_id=device_id,
            occurrence=occurrence,
            comment=comment,
            send=send_reply,
            save_to=reply_save_to,
            prepared=prepared,
        )
    if counter is not None:
        enqueue_counter(
            session,
            mailbox,
            series,
            *counter,
            device_id=device_id,
            occurrence=occurrence,
            partstat=partstat,
        )
    retire_invitations_for(session, mailbox, calendar_prop(series, "UID"), canonical)
    return canonical


def materialise_appointment(
    session: Session, calendar: Folder, request: Item, response_type: int
) -> Item:
    """Create (or refresh) the attendee's calendar appointment for an invite.

    Same meeting already on the calendar (a re-response, or an updated invite):
    refresh ALL fields from the new request, not just ResponseType, so a
    rescheduled meeting's new time/location is applied. A series takes in the single days of it
    the calendar held until now (:func:`~pyexchangeserver.delivery.absorb_single_days`).
    """
    existing = copy_about(session, calendar, request)
    if existing is not None:
        if existing is not request and is_organizer_meeting(existing):
            # The meeting is this mailbox's own (the invitation is a copy of it that looped
            # back): an answer to it never rewrites the organizer's Meeting object
            # ([MS-OXOCAL] 3.1.4.7.4.2).
            return existing
        if _answers_one_occurrence_of(existing, request):
            # An answer to a REQUEST for ONE occurrence belongs to that occurrence: rebuilding the
            # copy from it would replace the whole series by that single instance.
            instance_id = calendar_prop(request, "RecurrenceId") or ""
            put_the_day_on(existing, request)
            record_occurrence_response(session, existing, instance_id, response_type)
            return existing
        refresh_appointment(session, existing, request, response_type)
        absorb_single_days(session, existing, request)
        return existing
    text = calendar_copy_text(request)
    created = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject=text.subject,
        date_received=datetime.now(UTC),
        # Real Exchange carries the invite's body (description / Join link) onto
        # the attendee's calendar item, so it is still visible once the request
        # is gone from the Inbox.
        native_body_type=text.native_body_type,
        body=text.body,
        body_preview=text.body_preview,
        recipients=guest_recipients(request, calendar.mailbox),
        properties=appointment_properties(request, response_type),
    )
    absorb_single_days(session, created, request)
    return created


def decline_appointment(session: Session, calendar: Folder | None, request: Item) -> None:
    """Remove any calendar appointment a prior accept of this invite created."""
    if calendar is None:
        return
    existing = copy_about(session, calendar, request)
    if existing is None:
        return
    if existing is not request and is_organizer_meeting(existing):
        return  # the organizer's own meeting is not an invitation to decline away
    if _answers_one_occurrence_of(existing, request):
        # Declining ONE occurrence takes that occurrence off the calendar, not the series.
        instance_id = calendar_prop(request, "RecurrenceId") or ""
        record_occurrence_response(session, existing, instance_id, RESPONSE_DECLINED)
        return
    delete_item(session, existing)


_ADDRESSED = (RecipientType.TO, RecipientType.CC)


def reply_address(mailbox: Mailbox, request: Item) -> str:
    """The address the mailbox's owner answers an invitation FROM: the one it was sent to.

    An organizer matches a REPLY's ATTENDEE against the address THEY invited, so an invitation
    addressed to an alias (``a@example.net`` of ``alex@example.org``) is answered from that alias --
    answering from the primary would be a stranger to the organizer's attendee list. The address
    comes from the invitation's ATTENDEE lines (stored by delivery), else the message's To/Cc;
    when none of them is one of the mailbox's own addresses (:func:`own_addresses`) it is the
    primary.
    """
    own = own_addresses(mailbox)
    invited: list[object] = []
    try:
        loaded = json.loads(calendar_prop(request, "_invited") or "[]")
        invited = loaded if isinstance(loaded, list) else []
    except ValueError:
        pass
    addressed = [r.email_address for r in request.recipients if r.recipient_type in _ADDRESSED]
    for candidate in (*invited, *addressed):
        if isinstance(candidate, str) and candidate.strip().lower() in own:
            return candidate.strip()
    return mailbox.owner.primary_address


def retire_meeting_request(
    session: Session, mailbox: Mailbox, request: Item, *, new_id: bool = False
) -> None:
    """Take a meeting request out of the Inbox: read, and in Deleted Items.

    Exchange removes the request once the user has accepted, tentatively accepted or declined
    it -- the answer lives on the calendar from then on, and the message must not sit in the
    Inbox as an unanswered invitation (field-reported on both iOS and macOS: it stayed bold and
    badged) -- and removes one a newer version of the meeting has replaced
    (``RemoveOldMeetingMessages``, :func:`pyexchangeserver.delivery.retire_superseded_requests`).
    It is MOVED, never deleted outright, so it stays recoverable. Only the request MESSAGE: an
    attendee's calendar copy (also respondable) is not touched.

    ``new_id`` gives the moved message a NEW ItemId, as every soft move to Deleted Items does
    (DeleteItem, EmptyFolder, EAS delete-as-move): the id it had in the Inbox leaves the Inbox for
    every client. An answered request keeps its id.
    """
    if not request.message_class.startswith(MEETING_REQUEST_CLASS):
        return
    if not request.is_read:
        update_item(session, request, is_read=True)
    deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
    if deleted is not None:
        move_item(session, request, deleted, assign_new_mid=new_id)


def is_respondable(item: Item) -> bool:
    """The item is a meeting a user may accept / tentatively accept / decline.

    Either an Inbox meeting-request message (:data:`MEETING_REQUEST_CLASS`) or the attendee's own
    Calendar copy -- the auto-placed tentative appointment or a prior response -- which carries
    the received MeetingStatus bit ([MS-ASCMD] 2.2.1.11: MeetingResponse works on the Inbox or
    Calendar folder, S09_TC11; [MS-OXWSMTGS] AcceptItem's ReferenceItemId may be either). An
    organizer's own appointment (meeting bit set, received bit clear) and plain mail are not.
    """
    if item.message_class.startswith(MEETING_REQUEST_CLASS):
        return True
    return bool(meeting_status(item) & RECEIVED_BIT)


def retire_invitations_for(
    session: Session, mailbox: Mailbox, uid: str | None, instance_id: str | None = None
) -> int:
    """Retire every meeting-request message in the Inbox for this meeting.

    Each goes through :func:`retire_meeting_request` (read, then moved to Deleted Items).
    Answering from the Calendar copy -- how the iPhone's Calendar app does it -- answers the
    meeting without naming the invitation, but it is the same answer to the same meeting: the
    request(s) in the Inbox (the original and any update) must not stay behind as unanswered
    invitations. Matched by the meeting's UID, in the Inbox only; returns how many were retired.

    With ``instance_id`` (canonical compact UTC) the answer was to ONE occurrence: only the
    REQUESTs for that occurrence go -- the series' own invitation, and those for other
    occurrences, are still waiting for their answers.
    """
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    if inbox is None or not uid:
        return 0
    requests = session.scalars(
        select(Item)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .where(
            Item.folder_id == inbox.id,
            Item.message_class.startswith(MEETING_REQUEST_CLASS),
            ItemProperty.prop_key == _key("UID"),
            ItemProperty.value_text == uid,
        )
    ).all()
    if instance_id is not None:
        requests = [r for r in requests if calendar_prop(r, "RecurrenceId") == instance_id]
    for request in requests:
        retire_meeting_request(session, mailbox, request)
    return len(requests)


def _answered_occurrence(request: Item, occurrence: Occurrence | None) -> Occurrence | None:
    """The occurrence an answer to ``request`` is about, or None when it answers the whole meeting.

    ``occurrence`` when the caller named one (an answer from the series' Calendar copy). Else a
    REQUEST for ONE occurrence (:mod:`.delivery` stores which as ``RecurrenceId``) -- or the
    Calendar copy placed from one -- is itself about that occurrence, at the times it carries.
    """
    if occurrence is not None:
        return occurrence
    instance_id = calendar_prop(request, "RecurrenceId")
    if not instance_id:
        return None
    return Occurrence(
        instance_id,
        start=calendar_prop(request, "StartTime"),
        end=calendar_prop(request, "EndTime"),
    )


def reply_wanted(mailbox: Mailbox, request: Item) -> bool:
    """Whether the organizer of ``request`` wants a Meeting Response from ``mailbox``'s owner.

    [MS-OXOCAL] 3.1.4.8.4: "The client SHOULD NOT send a Meeting Response object if ... The
    attendee is also the meeting organizer [or] the value of the PidTagResponseRequested property
    on the Meeting Request object is set to FALSE" -- the example it gives is an organizer who
    invited so many people that she does not want her Inbox flooded with replies. The property is
    what the invitation said ([MS-OXCICAL] 2.1.3.1.1.20.2.5: TRUE when any ATTENDEE has RSVP=TRUE;
    ``X-MICROSOFT-ISRESPONSEREQUESTED`` is Outlook's own flag for it) and what the attendee's
    copy keeps (:data:`_CARRIED`); an invitation that said nothing (stored before it was kept)
    asks for answers. ``request`` is the invitation or the attendee's calendar copy of it.

    The answer itself is still given -- the calendar copy changes, the request leaves the Inbox --
    and so is a proposal of a new time ([MS-OXOCAL] 3.1.4.8.4.1; RFC 5546 section 3.2.7 makes a
    COUNTER independent of RSVP): only the REPLY is spared.
    """
    organizer = (calendar_prop(request, "OrganizerEmail") or "").strip().lower()
    return item_response_requested(request) and organizer not in own_addresses(mailbox)


def _send_to_organizer(
    session: Session,
    mailbox: Mailbox,
    responder: Party,
    organizer: Party,
    email: bytes,
    device_id: int | None,
    reading: PreparedDelivery | None = None,
    row: OutboundMessage | None = None,
    mime: Mime | None = None,
) -> str:
    """File ``email`` in a local organizer's Inbox (the same deliver() path :func:`enqueue_invite`
    uses for local attendees), or queue it for the outbound relay when the organizer is remote;
    where it went, in words.
    ``reading`` is the reading of ``email`` when the caller has made it already (a REPLY prepared
    before the transaction): the copy is stored from it and the message is not parsed here.
    ``row`` is the ``composing`` row a transaction recorded (a COUNTER:
    :func:`enqueue_counter`): it is the queued message, or is deleted when the message was
    delivered here. ``mime`` is ``email`` cut and hashed when it was composed: the row and the
    reading made here are given it."""
    target = _local_mailbox(session, organizer.email)
    if target is not None:
        store_delivery(
            session,
            target,
            reading if reading is not None else prepare_delivery(email, mime=mime),
        )
        if row is not None:
            session.delete(row)
        return "delivered locally"
    if row is None:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox.id,
                device_id=device_id,
                envelope_from=responder.email,
                envelope_to=json.dumps([organizer.email]),
                mime_blob=_row_message(email, mime, reading),
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )
    else:
        row.envelope_from = responder.email
        row.envelope_to = json.dumps([organizer.email])
        row.mime_blob = _row_message(email, mime, reading)
        row.state = OutboundState.QUEUED
        row.next_attempt_at = datetime.now(UTC)
        row.attempts = 0
        row.last_error = None  # (what an earlier claim met is not the relay's)
    return "queued for relay"


@dataclass(frozen=True, slots=True)
class ReplyFacts:
    """Everything an iMIP REPLY says but the responder's comment, as plain data: the meeting as the
    REQUEST gave it (its UID, SEQUENCE, title, place, times, and the form they are written in), who
    answers and who is answered, and the answer (``partstat``). Read from the REQUEST being answered
    (:func:`reply_facts`); the message is a function of it and the comment (:func:`compose_reply`).
    Two readings are equal exactly when they make the same message, which is how a REPLY composed in
    advance is known to stand when it is stored (:func:`enqueue_reply`)."""

    partstat: str
    uid: str
    dtstart: str
    dtend: str
    summary: str
    location: str
    sequence: int
    recurrence_id: str | None
    tzid: str | None
    vtimezone: tuple[str, ...] | None
    all_day: bool
    sensitivity: int
    importance: int
    #: The answer is about one occurrence of a series.
    occurrence: bool
    responder: Party
    organizer: Party


#: How many characters the title and the place of an invitation may come to together before a REPLY
#: to it with no text of the responder's own is made like one with a text: prepared before the
#: transaction that gives the answer. They are the
#: ORGANIZER's, and nothing bounds them but the size of the message that carried them (an inbound
#: LOCATION line of 8 MiB is stored as it came), and the REPLY says both.
LARGE_REPLY_FACTS = 64 * 1024


def reply_facts_size(facts: ReplyFacts | CounterFacts) -> int:
    """The characters the title and the place of ``facts`` come to: what a REPLY with no text is as
    large as, and what :data:`LARGE_REPLY_FACTS` is compared with."""
    return len(facts.summary) + len(facts.location)


@dataclass(frozen=True, slots=True)
class PreparedReply:
    """A REPLY composed before the transaction that stores it: ``email``
    is the message :func:`compose_reply` makes of ``facts`` and ``comment``, and ``reading`` the
    reading of it (:func:`~pyexchangeserver.delivery.prepare_delivery`) when a copy of it is to be
    stored here (the organizer has a mailbox, or the responder files a copy). The comment of a REPLY
    is the responder's own text, of any size the request that carried it could be; composing it and
    reading the message are whole-message work."""

    facts: ReplyFacts
    comment: str
    email: bytes
    reading: PreparedDelivery | None = None
    #: ``email`` cut and its body hashed with it.
    mime: Mime | None = None


def reply_facts(
    mailbox: Mailbox, request: Item, partstat: str, *, occurrence: Occurrence | None = None
) -> ReplyFacts | None:
    """The :class:`ReplyFacts` of the REPLY to ``request`` that ``mailbox``'s owner gives with
    ``partstat``, or None when the REQUEST names no organizer (there is no one to answer). Cheap
    reads of the item; ``occurrence`` is as for :func:`enqueue_reply`."""
    organizer_email = calendar_prop(request, "OrganizerEmail")
    if not organizer_email:
        return None
    responder = Party(
        email=reply_address(mailbox, request), name=mailbox.owner.display_name, partstat=partstat
    )
    organizer = Party(email=organizer_email, name=calendar_prop(request, "OrganizerName") or "")
    dtstart, dtend = stored_times(request)
    summary = calendar_copy_subject(request)
    location = location_text(request)
    sequence = _sequence(request)
    recurrence_id: str | None = None
    form = _Form()
    answered = _answered_occurrence(request, occurrence)
    if answered is not None:
        recurrence_id = answered.instance_id
        dtstart = answered.start or recurrence_id
        dtend = answered.end or _shift(dtstart, _series_duration(request))
        summary = answered.subject or summary
        if answered.location is not None:
            location = answered.location
        sequence = max(sequence, _instance_sequence(request, recurrence_id))
        dtstart, dtend, recurrence_id, form = _in_form(request, dtstart, dtend, recurrence_id)
    return ReplyFacts(
        partstat=partstat,
        uid=calendar_prop(request, "UID") or request.internet_message_id or "",
        dtstart=dtstart,
        dtend=dtend,
        summary=summary,
        location=location,
        # RFC 5546: a REPLY echoes the SEQUENCE of the request it answers (stored by the inbound
        # parse; 0 until then).
        sequence=sequence,
        recurrence_id=recurrence_id,
        tzid=form.tzid,
        vtimezone=tuple(form.vtimezone) if form.vtimezone is not None else None,
        all_day=form.all_day,
        sensitivity=item_sensitivity(request),
        importance=item_importance(request),
        occurrence=answered is not None,
        responder=responder,
        organizer=organizer,
    )


def compose_reply(facts: ReplyFacts, comment: str) -> bytes:
    """The iMIP REPLY message of ``facts`` with the responder's ``comment``: pure, so it can be made
    with no session at all. The comment is the REPLY's COMMENT ([MS-OXCICAL] 2.1.3.1.1.20.5) and the
    mail's body ([MS-ASCMD] 2.2.3.163)."""
    vcalendar = build_vcalendar(
        uid=facts.uid,
        dtstamp=_now_compact(),
        dtstart=facts.dtstart,
        dtend=facts.dtend,
        summary=facts.summary,
        organizer=facts.organizer,
        attendees=[facts.responder],
        location=facts.location,
        recurrence_id=facts.recurrence_id,
        method="REPLY",
        tzid=facts.tzid,
        vtimezone=list(facts.vtimezone) if facts.vtimezone is not None else None,
        all_day=facts.all_day,
        sequence=facts.sequence,
        comment=comment,
        sensitivity=facts.sensitivity,
        importance=facts.importance,
    )
    return build_meeting_email(
        organizer=facts.responder,
        attendees=[facts.organizer],
        subject=f"{facts.partstat.title()}: {facts.summary}",
        vcalendar=vcalendar,
        method="REPLY",
        body=meeting_body_text(
            method="REPLY",
            summary=facts.summary,
            organizer=facts.organizer,
            responder=facts.responder,
            dtstart=facts.dtstart,
            dtend=facts.dtend,
            tzid=facts.tzid,
            all_day=facts.all_day,
            location=facts.location,
            comment=comment,
            occurrence=facts.occurrence,
        ),
    )


def prepare_reply(facts: ReplyFacts, comment: str, *, read: bool) -> PreparedReply:
    """The REPLY of ``facts`` and ``comment`` composed, and read when ``read``: whole-message work,
    done with no session at all. ``read`` is whether a copy of it is going to be stored (the
    organizer has a mailbox here, or the responder files a copy); the store reads it, once, if one
    is stored after all."""
    email = compose_reply(facts, comment)
    mime = Mime(email)
    return PreparedReply(
        facts, comment, email, prepare_delivery(email, mime=mime) if read else None, mime
    )


def _reply_changes(prepared: PreparedReply, facts: ReplyFacts, comment: str) -> list[str]:
    """What differs between the REPLY composed in advance and the one that would be made now: the
    names of the :class:`ReplyFacts` fields that are not the same (the meeting, the responder's name
    or address, the organizer) and ``comment``. Empty: the prepared REPLY is that message."""
    changed = [
        field.name
        for field in dataclass_fields(ReplyFacts)
        if getattr(prepared.facts, field.name) != getattr(facts, field.name)
    ]
    if prepared.comment != comment:
        changed.append("comment")
    return changed


def reply_is_stored_here(session: Session, facts: ReplyFacts, *, filed: bool = False) -> bool:
    """Whether a copy of the REPLY of ``facts`` is going to be stored here: the organizer has a
    mailbox on this server (the REPLY is delivered into it), or the responder files a copy of it
    (``filed``). What :func:`prepare_reply` is told as ``read``; a cheap look-up, made before the
    REPLY is composed."""
    return filed or _local_mailbox(session, facts.organizer.email) is not None


def enqueue_reply(
    session: Session,
    mailbox: Mailbox,
    request: Item,
    partstat: str,
    *,
    device_id: int | None = None,
    occurrence: Occurrence | None = None,
    comment: str = "",
    send: bool = True,
    save_to: Folder | None = None,
    always: bool = False,
    prepared: PreparedReply | None = None,
    day: Item | None = None,
) -> Item | None:
    """Queue the iMIP REPLY carrying the responder's PARTSTAT to the organizer.

    An answer to ONE occurrence of a recurring meeting (RFC 5546 §3.2.3) is not an answer to the
    series: its VEVENT carries the RECURRENCE-ID naming the occurrence -- in exactly the form the
    organizer's REQUEST wrote its instants (UTC, the local time of its TZID with that very TZID
    and a VTIMEZONE, or a DATE for an all-day series; :func:`_form_of`) -- and the occurrence's
    own times, in that form too. The UID is the organizer's, and the SEQUENCE the version of the
    REQUEST being answered: the latest one-occurrence REQUEST's, else the series'.

    ``occurrence`` names the occurrence an answer from the series' Calendar copy is for. Without
    it, ``request`` may itself be a REQUEST for one occurrence (see :func:`_answered_occurrence`);
    otherwise this answers the whole meeting. ``request`` is the invitation, or the attendee's
    calendar copy of it; ``day`` is the one of the several days it names that this REPLY is about
    (:func:`~pyexchangeserver.delivery.single_days_of`), and what the REPLY says is said by that.

    The REPLY's SUMMARY is the meeting's title as the INVITE gave it, not the Subject of the mail
    that carried it (Google's "Invitation: X @ Tue ..." would come back as "Accepted: Invitation:
    X @ ..."). ``comment`` is the responder's own text to the organizer ([MS-ASCMD] 2.2.3.163
    SendResponse > Body): the REPLY's COMMENT ([MS-OXCICAL] 2.1.3.1.1.20.5) and the mail's body.

    ``send`` False keeps the REPLY from the organizer (EWS MessageDisposition SaveOnly: the answer
    is recorded but not mailed); ``save_to`` files the message in a folder of the responder's own
    (the Drafts folder for a SaveOnly, Sent Items for a SendAndSaveCopy, or the SavedItemFolderId)
    and returns that item.

    An organizer who asked for no responses is not mailed one either (:func:`reply_wanted`,
    [MS-OXOCAL] 3.1.4.8.4): the REPLY is built and filed where ``save_to`` says -- the answer is
    given all the same -- and goes no further; with nowhere to file it, it is not even built.
    ``always`` is the resource booking attendant's exemption: a room answers whether it took the
    slot whatever the organizer asked of people.

    ``prepared`` is the REPLY composed in advance (:func:`prepare_reply`), before the transaction
    this runs in: it is used when it is the message this call would make, that is when its facts
    are those read now (:func:`reply_facts`) and its comment is ``comment``, and composed here
    otherwise (the meeting was changed meanwhile). Composing a comment of megabytes, reading the
    message for the organizer's copy and for the responder's own are whole-message work that a
    transaction holding the write lock must not do.

    A REPLY that is mailed and filed nowhere, with none prepared or none that stands (a room's
    answer, the web's, an answer with no comment, one whose meeting changed between the phases), is
    made of the invitation's title and place -- which the organizer chose and nothing bounds -- and
    the comment. A caller that composes after its commit
    (:func:`~pyexchangeserver.pendingsend.compose_after_commit`) has it RECORDED here, as a
    ``composing`` row that holds those facts (:func:`_record_answer`: the invitation may leave the
    Inbox in this very transaction) and composed after the commit. The
    message of an answer that is also filed beside (``save_to``: the item is returned) is composed
    here when none stands.
    """
    facts = reply_facts(mailbox, day or request, partstat, occurrence=occurrence)
    if facts is None:
        return None
    if send and not always and not reply_wanted(mailbox, request):
        send = False
    if not send and save_to is None:
        return None  # (nothing is done with the message, so it is not composed)
    email, reading, mime = None, None, None
    changed: list[str] = []
    if prepared is not None:
        changed = _reply_changes(prepared, facts, comment)
        if not changed:
            # (composed in advance: it stands)
            email, reading, mime = prepared.email, prepared.reading, prepared.mime
    if email is None:
        # The one case in which the heavy work is done again: worth a line (field names only:
        # never an address, a title or a word of the text).
        where = "after" if send and save_to is None and _after_commit(session) else "inside"
        if changed:
            logger.info(
                "A meeting REPLY is prepared again %s its transaction: %s changed since it was "
                "read",
                where,
                ", ".join(changed),
            )
        if where == "after":
            # Nothing of the message is stored here: it is only the title and the place of an
            # invitation (the organizer chose them, and nothing bounds them) and the comment, if
            # any. Recorded, and composed after the commit (a message to be filed beside, whose
            # item the answer returns, is composed here).
            _record_answer(session, mailbox, request, facts, comment=comment, device_id=device_id)
            return None
        email = compose_reply(facts, comment)
    if send:
        _send_to_organizer(
            session,
            mailbox,
            facts.responder,
            facts.organizer,
            email,
            device_id,
            reading,
            mime=mime,
        )
    if save_to is None:
        return None
    # Filed beside, not delivered: no hooks (a copy of one's own answer is no new mail) and not
    # into the Inbox, so it neither places an appointment nor records an answer on a calendar.
    return store_delivery(
        session,
        mailbox,
        reading if reading is not None else prepare_delivery(email, mime=mime),
        folder=save_to,
        hooks=False,
    )


def _in_form(
    request: Item, dtstart: str, dtend: str, recurrence_id: str
) -> tuple[str, str, str, _Form]:
    """``dtstart``, ``dtend`` and ``recurrence_id`` (compact UTC) written in the form ``request``'s
    organizer used (:func:`_form_of`), with that form. A value the form cannot write (a time the
    zone has no wall clock for) leaves all three in UTC, as :func:`enqueue_invite` does."""
    form = _form_of(request)
    try:
        start, end, *_rest = _respelled(form.spell, form.all_day, dtstart, dtend, None, (), ())
        return start, end, form.spell_name(recurrence_id), form
    except ValueError:
        return dtstart, dtend, recurrence_id, _Form()


def enqueue_counter(
    session: Session,
    mailbox: Mailbox,
    request: Item,
    proposed_start: str,
    proposed_end: str,
    *,
    device_id: int | None = None,
    occurrence: Occurrence | None = None,
    partstat: str = "TENTATIVE",
) -> None:
    """Queue the iMIP COUNTER carrying the attendee's proposed new time.

    A new-time proposal ([MS-OXWSMTGS] ProposeNewTime) is an iMIP ``COUNTER``
    whose DTSTART/DTEND are the *proposed* times, not the original — so the
    organizer's mailbox receives a meeting response reflecting the new time.
    Mirrors :func:`enqueue_reply` (a local organizer gets it in their Inbox, a
    remote one is queued for relay); ``proposed_start``/``proposed_end`` are the
    stored compact-UTC form.

    The COUNTER's PARTSTAT is the response the proposal goes with ([MS-OXOCAL] 3.1.4.8.4.1: a
    proposal rides "along with the response, whether Accept, Tentatively Accept, or Decline";
    [MS-OXCICAL] 2.1.3.1.1.20.2.3: a COUNTER's PARTSTAT is exported from the class of the Meeting
    Response, so an Accept that proposes a time is ``COUNTER;PARTSTAT=ACCEPTED`` and the organizer
    keeps the answer the attendee gave). Outlook's Propose New Time, on its own, is a *tentative*
    response: the default.

    A proposal for ONE occurrence (``occurrence``, or a ``request`` that is a REQUEST for one --
    :func:`_answered_occurrence`) carries that occurrence's RECURRENCE-ID, spelled as the REPLY's is
    (RFC 5546 §3.5), so the organizer counters the occurrence and not the series.

    The COUNTER carries the invitation's title and place, which the organizer chose and which
    nothing bounds (an inbound LOCATION line may be as long as the message), so a caller that
    composes after its commit (:func:`~pyexchangeserver.pendingsend.compose_after_commit`) has it
    RECORDED here, as a REQUEST is: a ``composing`` row whose spec says
    what the message says (:class:`CounterFacts`, read in this transaction -- the invitation may
    leave the Inbox in it), composed and stored after the commit. Without that declaration it is
    composed and stored here, as it always was.
    """
    facts = counter_facts(
        mailbox, request, proposed_start, proposed_end, occurrence=occurrence, partstat=partstat
    )
    if facts is None:
        return
    if _after_commit(session):
        _record_answer(session, mailbox, request, facts, comment=None, device_id=device_id)
        return
    _send_to_organizer(
        session, mailbox, facts.responder, facts.organizer, compose_counter(facts), device_id
    )


@dataclass(frozen=True, slots=True)
class CounterFacts:
    """Everything an iMIP COUNTER says, as plain data: the meeting as the invitation gave it (its
    UID, SEQUENCE, title, place, the form its instants are written in), the new time proposed,
    who proposes and who is answered. Read from the invitation (:func:`counter_facts`); the message
    is a function of it (:func:`compose_counter`)."""

    uid: str
    dtstart: str
    dtend: str
    summary: str
    location: str
    sequence: int
    recurrence_id: str | None
    tzid: str | None
    vtimezone: tuple[str, ...] | None
    all_day: bool
    sensitivity: int
    importance: int
    occurrence: bool
    responder: Party
    organizer: Party


def counter_facts(
    mailbox: Mailbox,
    request: Item,
    proposed_start: str,
    proposed_end: str,
    *,
    occurrence: Occurrence | None = None,
    partstat: str = "TENTATIVE",
) -> CounterFacts | None:
    """The :class:`CounterFacts` of the COUNTER ``mailbox``'s owner proposes to ``request``'s
    organizer, or None when the invitation names no organizer (there is no one to answer). Cheap
    reads of the item: nothing is composed. ``occurrence`` is as for :func:`enqueue_counter`."""
    organizer_email = calendar_prop(request, "OrganizerEmail")
    if not organizer_email:
        return None
    responder = Party(
        email=reply_address(mailbox, request), name=mailbox.owner.display_name, partstat=partstat
    )
    organizer = Party(email=organizer_email, name=calendar_prop(request, "OrganizerName") or "")
    title = calendar_copy_subject(request)
    location = location_text(request)
    sequence = _sequence(request)
    recurrence_id: str | None = None
    form = _Form()
    answered = _answered_occurrence(request, occurrence)
    if answered is not None:
        sequence = max(sequence, _instance_sequence(request, answered.instance_id))
        proposed_start, proposed_end, recurrence_id, form = _in_form(
            request, proposed_start, proposed_end, answered.instance_id
        )
    return CounterFacts(
        uid=calendar_prop(request, "UID") or request.internet_message_id or "",
        dtstart=proposed_start,
        dtend=proposed_end,
        summary=title,
        location=location,
        # RFC 5546: a COUNTER echoes the request's SEQUENCE (the stored
        # inbound value; 0 until then).
        sequence=sequence,
        recurrence_id=recurrence_id,
        tzid=form.tzid,
        vtimezone=tuple(form.vtimezone) if form.vtimezone is not None else None,
        all_day=form.all_day,
        sensitivity=item_sensitivity(request),
        importance=item_importance(request),
        occurrence=answered is not None,
        responder=responder,
        organizer=organizer,
    )


def compose_counter(facts: CounterFacts) -> bytes:
    """The iMIP COUNTER message of ``facts``: pure, so it can be made with no session at all."""
    vcalendar = build_vcalendar(
        uid=facts.uid,
        dtstamp=_now_compact(),
        dtstart=facts.dtstart,
        dtend=facts.dtend,
        summary=facts.summary,
        organizer=facts.organizer,
        attendees=[facts.responder],
        location=facts.location,
        recurrence_id=facts.recurrence_id,
        method="COUNTER",
        tzid=facts.tzid,
        vtimezone=list(facts.vtimezone) if facts.vtimezone is not None else None,
        all_day=facts.all_day,
        sequence=facts.sequence,
        sensitivity=facts.sensitivity,
        importance=facts.importance,
    )
    return build_meeting_email(
        organizer=facts.responder,
        attendees=[facts.organizer],
        subject=f"New Time Proposed: {facts.summary}",
        vcalendar=vcalendar,
        method="COUNTER",
        body=meeting_body_text(
            method="COUNTER",
            summary=facts.summary,
            organizer=facts.organizer,
            responder=facts.responder,
            dtstart=facts.dtstart,
            dtend=facts.dtend,
            tzid=facts.tzid,
            all_day=facts.all_day,
            location=facts.location,
            occurrence=facts.occurrence,
        ),
    )


def _facts_json(facts: ReplyFacts | CounterFacts) -> dict[str, Any]:
    """The facts of a REPLY or a COUNTER as JSON values (a Party as ``[address, name, partstat]``,
    the VTIMEZONE as a list): what a recorded answer's spec holds."""
    out: dict[str, Any] = {}
    for field in dataclass_fields(facts):
        value = getattr(facts, field.name)
        if isinstance(value, Party):
            value = [value.email, value.name, value.partstat]
        elif isinstance(value, tuple):
            value = list(value)
        out[field.name] = value
    return out


def _facts_of[F: ReplyFacts | CounterFacts](kind: type[F], data: Mapping[str, Any]) -> F:
    """The facts a :func:`_facts_json` says, of the ``kind`` of answer it was made for."""
    values: dict[str, Any] = {}
    for field in dataclass_fields(kind):
        value = data[field.name]
        if field.name in ("responder", "organizer"):
            value = Party(email=value[0], name=value[1], partstat=value[2])
        elif field.name == "vtimezone" and value is not None:
            value = tuple(value)
        values[field.name] = value
    return kind(**values)


def _record_answer(
    session: Session,
    mailbox: Mailbox,
    request: Item,
    facts: ReplyFacts | CounterFacts,
    *,
    comment: str | None,
    device_id: int | None,
) -> None:
    """Record the REPLY (``comment`` is its text) or the COUNTER (``comment`` None) of ``facts`` in
    the caller's transaction: one ``composing`` outbound row and a note on the session for whoever
    composes after the commit. The row holds the facts the message is made of -- the invitation can
    leave the Inbox in this transaction, so it is not read again -- and not the message."""
    from .pendingsend import PendingAction, note_pending_sends, record_send  # lazy, as above

    session.flush()  # (the invitation has its id)
    detail: dict[str, Any] = {"facts": _facts_json(facts)}
    if comment is not None:
        detail["comment"] = comment
    send = record_send(
        session,
        mailbox,
        action=PendingAction.MEETING_COUNTER if comment is None else PendingAction.MEETING_REPLY,
        recipients=[facts.organizer.email],
        item_id=request.id,
        envelope_from=facts.responder.email,
        detail=detail,
        weight=len(facts.summary) + len(facts.location) + len(comment or ""),
        device_id=device_id,
    )
    note_pending_sends(session, [send])


def _answer_of(spec: ComposeSpec) -> tuple[Party, Party, Callable[[], bytes]]:
    """``(the responder, the organizer, the call that composes the message)`` of a recorded REPLY
    or COUNTER."""
    detail = spec.detail
    if detail is None:
        raise ValueError("an answer is recorded with its detail")
    if "comment" in detail:
        reply = _facts_of(ReplyFacts, detail["facts"])
        text = str(detail["comment"])
        return reply.responder, reply.organizer, lambda: compose_reply(reply, text)
    counter = _facts_of(CounterFacts, detail["facts"])
    return counter.responder, counter.organizer, lambda: compose_counter(counter)


@dataclass(frozen=True, slots=True)
class ComposedAnswer:
    """A recorded REPLY or COUNTER, composed: the message, and its reading when the organizer has a
    mailbox here (the copy delivered into it is stored from the reading). ``mime`` is the message
    cut and its body hashed when it was composed."""

    email: bytes
    reading: PreparedDelivery | None
    mime: Mime | None = None


def weigh_recorded_answer(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> int | None:
    """The length of the title, the place and the comment a recorded REPLY or COUNTER carries, in
    characters: what the large-message slot is sized by."""
    del reader, mailbox_id
    detail = spec.detail or {}
    facts = detail.get("facts") or {}
    return sum(len(str(facts.get(key) or "")) for key in ("summary", "location")) + len(
        str(detail.get("comment") or "")
    )


def compose_recorded_answer(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> ComposedAnswer:
    """The message a recorded REPLY or COUNTER is, composed after the commit from the facts its
    spec says (the invitation is not read again: it may be gone)."""
    del mailbox_id
    _responder, organizer, compose = _answer_of(spec)
    with session_scope(reader) as db:
        stored_here = _local_mailbox(db, organizer.email) is not None
    email = compose()
    mime = Mime(email)
    return ComposedAnswer(email, prepare_delivery(email, mime=mime) if stored_here else None, mime)


def fill_recorded_answer(turn: Turn, spec: ComposeSpec, composed: ComposedAnswer) -> str:
    """The write transaction at the end of a recorded REPLY or COUNTER: delivered into a local
    organizer's Inbox (the row is deleted) or the queued message for a remote one."""
    with turn() as (db, row):
        mailbox = db.get(Mailbox, row.mailbox_id) if row.mailbox_id is not None else None
        if mailbox is None:
            raise _gone("the mailbox is gone")
        responder, organizer, _compose = _answer_of(spec)
        went = _send_to_organizer(
            db,
            mailbox,
            responder,
            organizer,
            composed.email,
            row.device_id,
            composed.reading,
            row=row,
            mime=composed.mime,
        )
        if went == "queued for relay":
            from .pendingsend import ComposeSpec  # lazy, as above

            row.compose_spec = ComposeSpec(
                spec.action, spec.recipients, spec.item_id, spec.token
            ).dumps()
        return went


def calendar_item_ics(
    mailbox: Mailbox, item: Item, *, instance_id: str | None = None
) -> tuple[str, str]:
    """``(VCALENDAR, METHOD)`` for a calendar ``item`` going to people who do not hold it.

    This is what a FORWARD of an appointment attaches (EAS SmartForward, [MS-ASCMD] 2.2.1.19: the
    server includes the original appointment with the outgoing message). A meeting -- one this
    mailbox organizes, an attendee's copy of one, or the invitation mail itself -- keeps its own
    ORGANIZER and ATTENDEE lines and is a ``REQUEST``, so a recipient's client can answer the
    organizer; the forwarder is NOT the organizer, which is why the copy rides as an attachment
    and never as the message's own iCalendar part. Anything else is a ``PUBLISH`` by the mailbox
    owner. The instants are written the way :func:`enqueue_invite` writes them (a series in its
    zone's wall time with its VTIMEZONE, an all-day event as dates).

    ``instance_id`` (compact or dotted UTC) names ONE occurrence of a recurring item: its VEVENT
    carries the RECURRENCE-ID, the occurrence's own edits, and no RRULE. Without it a recurring
    item goes out whole, with the edits and removals of its occurrences restated. A single day of a
    series that this mailbox is invited to carries its RECURRENCE-ID too: without it the message
    would be about the whole series.
    """
    from .occurrences import series_of  # lazy: occurrences imports this module

    owner = mailbox.owner
    meeting = bool(meeting_status(item) & MEETING_BIT) or item.message_class.startswith(
        MEETING_REQUEST_CLASS
    )
    if meeting:
        organizer = Party(
            email=calendar_prop(item, "OrganizerEmail") or owner.primary_address,
            name=calendar_prop(item, "OrganizerName") or "",
        )
        attendees = list(_attendee_parties(item).values())
        method = "REQUEST"
    else:
        organizer = Party(email=owner.primary_address, name=owner.display_name)
        attendees = []
        method = "PUBLISH"
    rec_json = _prop(item, RECURRENCE_KEY)
    rrule: str | None = None
    if rec_json:
        with suppress(ValueError, TypeError):  # a garbage pattern reads as "not recurring"
            rrule = to_rrule(Recurrence.from_json(rec_json))
    dtstart, dtend = item_times(item)
    summary, location, description = item.subject, location_text(item), description_text(item)
    busy_status = int(calendar_prop(item, "BusyStatus") or "2")
    recurrence_id: str | None = None
    overrides: list[OccurrenceOverride] = []
    removed: list[str] = []
    if instance_id is not None and rrule:
        canonical = canonical_instance_id(instance_id)
        series = series_of(item)
        entry = series.exceptions.get(canonical) if series is not None else None
        recurrence_id = canonical
        dtstart, dtend, summary, location, description = _occurrence_values(
            item, occurrence_from_entry(canonical, entry)
        )
        rrule = None
    elif rrule:
        overrides, removed = _series_edits(item, busy_status)
    else:
        recurrence_id = orphan_instance(item)
    form = _form_of(item)  # a series, an occurrence, an all-day event or a one-off in a zone
    try:
        named = form.spell_name(recurrence_id) if recurrence_id else None
        dtstart, dtend, _none, removed, overrides = _respelled(
            form.spell, form.all_day, dtstart, dtend, None, removed, overrides
        )
        recurrence_id = named
    except ValueError:  # a time the zone has no wall clock for: send the instants as UTC
        form = _Form()
    if form.all_day:
        rrule = _until_as_date(rrule)
    vcalendar = build_vcalendar(
        uid=calendar_prop(item, "UID") or item.internet_message_id or uuid4().hex,
        dtstamp=_now_compact(),
        dtstart=dtstart,
        dtend=dtend,
        summary=summary,
        organizer=organizer,
        attendees=attendees,
        location=location,
        description=description,
        rrule=rrule,
        recurrence_id=recurrence_id,
        busy_status=busy_status,
        method=method,
        tzid=form.tzid,
        vtimezone=form.vtimezone,
        all_day=form.all_day,
        exdates=removed,
        overrides=overrides,
        sequence=_sequence(item),
        sensitivity=item_sensitivity(item),
        importance=item_importance(item),
        response_requested=item_response_requested(item),
    )
    return vcalendar, method


# --------------------------------------------------------------------------- #
# Resource (room) side: auto-accept a delivered invite
# --------------------------------------------------------------------------- #

#: ResponseType a room stamps on its booked appointment (3 = Accept, [MS-ASCAL]).
_RESPONSE_ACCEPT = 3


def _room_has_conflict(session: Session, calendar: Folder, uid: str, start: str, end: str) -> bool:
    """Does a live appointment on the room's calendar overlap ``[start, end)``?

    Compares the stored compact-UTC (``yyyyMMddTHHmmssZ``) windows — the format is
    fixed-width, so a plain string compare is chronological. The invite's own UID
    is skipped (a re-sent invite refreshes the booking, it does not conflict with
    itself) and a cancelled meeting (MeetingStatus cancelled bit) frees the room.
    Half-open intervals: back-to-back bookings (one's end == the other's start) do
    not conflict.
    """
    appointments = session.scalars(
        select(Item).where(
            Item.folder_id == calendar.id,
            Item.message_class == "IPM.Appointment",
        )
    ).all()
    for appointment in appointments:
        if calendar_prop(appointment, "UID") == uid and meeting_status(appointment) & MEETING_BIT:
            continue  # (the meeting's own copy; a plain appointment sharing the UID is not)
        if meeting_status(appointment) & CANCELLED_BIT:
            continue
        other_start = calendar_prop(appointment, "StartTime")
        other_end = calendar_prop(appointment, "EndTime")
        if not other_start or not other_end:
            continue
        if other_start < end and start < other_end:
            return True
    return False


def auto_accept_resource(
    session: Session, mailbox: Mailbox, request: Item, *, override_only: bool = False
) -> None:
    """A resource (room) mailbox auto-processes a just-delivered meeting REQUEST.

    Real Exchange resource mailboxes run a Resource Booking Attendant that books
    the room and replies the instant the invite arrives, before any human acts
    ([MS-OXWSMTGS] room resource auto-accept). This materialises the appointment
    on the room's Calendar (ResponseType Accept, BusyStatus Busy) and queues an
    iMIP REPLY with PARTSTAT=ACCEPTED to the organizer — UNLESS a live
    appointment already overlaps ``[start, end)``, in which case it queues
    DECLINED and books nothing (the room stays free for the existing booking).

    Idempotent by UID: a re-sent invite refreshes the same booking. Called from
    :func:`pyexchangeserver.delivery.deliver` when the target mailbox is a Room.

    ``override_only`` (a RECURRENCE-ID per-occurrence override, B3.3): for a room
    that already holds a UID-matched recurring booking, merge the exception WITHOUT
    stripping — a strip would collapse the recurring booking to a single instance
    while still replying ACCEPTED — then re-confirm. The override_only rule must
    cover this branch too, not only the non-resource placement path.
    """
    uid = calendar_prop(request, "UID")
    start = calendar_prop(request, "StartTime")
    end = calendar_prop(request, "EndTime")
    # A booking needs a UID (correlation) and a concrete window; without them the
    # room cannot reason about conflicts, so it stays out of the way.
    if not uid or not start or not end:
        return
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if calendar is None:  # pragma: no cover - default folders always exist
        return
    held = copy_about(session, calendar, request)
    if held is not None and is_organizer_meeting(held):
        return  # a meeting this mailbox organizes is never booked over by an invitation to it
    if override_only:
        existing = held
        if existing is not None and repeats(existing):
            # Fold the moved/edited occurrence into the room's existing booking
            # without touching its recurrence/scalars, then re-confirm ACCEPTED.
            merged = _merge_exceptions(
                _prop(existing, EXCEPTIONS_KEY), _prop(request, EXCEPTIONS_KEY)
            )
            _set_prop_by_key(existing, EXCEPTIONS_KEY, json.dumps(merged))
            update_item(session, existing)  # bumps change_number
            enqueue_reply(session, mailbox, request, "ACCEPTED", always=True)
            return
    if _room_has_conflict(session, calendar, uid, start, end):
        enqueue_reply(session, mailbox, request, "DECLINED", always=True)
        return
    materialise_appointment(session, calendar, request, _RESPONSE_ACCEPT)
    enqueue_reply(session, mailbox, request, "ACCEPTED", always=True)
