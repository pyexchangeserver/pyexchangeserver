"""Per-class EWS field maps onto the stored EAS property bag.

The store keeps PIM fields as :class:`~pyexchangeserver.store.ItemProperty`
rows keyed by EAS tag (``eas:{DataClass}:{Tag}``); the EAS data-class modules
(:mod:`pyexchangeserver.eas.dataclasses.contacts` / ``tasks`` / ``calendar``)
define the exact keys. This module is the EWS-side counterpart: for each item
class an ordered table of :class:`FieldMap` rows names the EWS element
([MS-OXWSCONT] / [MS-OXWSTASK] / [MS-OXWSMTGS]), the stored key(s) it reads,
and the transform from the stored EAS text to the EWS text. Tables follow the
schema sequence of their EWS type, so :mod:`.serializers` emits them verbatim.

Read transforms are tolerant by contract: a stored value that does not parse
yields None and the element is omitted — bad data must never fault a GetItem.

The write direction (CreateItem/UpdateItem) is table-driven too:
:class:`WriteMap` rows map the EWS FieldURIs back onto the stored keys,
:func:`parse_pim_item` turns a typed t:Contact/t:Task/t:CalendarItem element
into store-ready values, :func:`indexed_field` resolves t:IndexedFieldURI
into the contact dictionaries, and :func:`apply_property_changes` applies
keyed writes onto an item's property bag the same way the EAS data classes
do. Write transforms are strict where the read ones are tolerant: an
unusable value raises :class:`InvalidFieldValueError` (rejected, never
silently dropped).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import cast
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from .. import contactfields, itemactions, taskstate
from ..compose import (
    IMPORTANCE_NAMES,
    MSG_DELIVERY_RECEIPT,
    MSG_IMPORTANCE,
    MSG_IN_REPLY_TO,
    MSG_READ_RECEIPT,
    MSG_REFERENCES,
    MSG_RESPONSE_REQUESTED,
    MSG_SENSITIVITY,
    SENSITIVITY_NAMES,
)
from ..content import allday, timefmt
from ..content.calzone import CalendarZone, local_to_utc_compact
from ..content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY,
    MONTHLY_NTH,
    WEEKDAYS,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
    parse_instant,
)
from ..eas.dataclasses.calendar import RECURRENCE_KEY
from ..eas.dataclasses.contacts import CATEGORIES_KEY as CONTACT_CATEGORIES_KEY
from ..eas.dataclasses.contacts import CHILDREN_KEY as CONTACT_CHILDREN_KEY
from ..eas.dataclasses.notes import CATEGORIES_KEY as NOTE_CATEGORIES_KEY
from ..eas.dataclasses.tasks import CATEGORIES_KEY as TASK_CATEGORIES_KEY
from ..meetings import (
    CONFERENCE_TYPE_KEY,
    ENHANCED_LOCATION_KEY,
    LOCATION_KEY,
    MWS_URL_KEY,
    NETSHOW_URL_KEY,
    ONLINE_MEETING_KEY,
    SCALAR_LOCATION_KEY,
)
from ..meetings import location_changes as location_changes
from ..store import ItemProperty, Recipient, RecipientType
from ..store.constants import CATEGORIES_KEY as CALENDAR_CATEGORIES_KEY
from ..store.constants import CATEGORIES_KEY as MESSAGE_CATEGORIES_KEY
from ..store.properties import apply_property_changes as apply_property_changes
from ..taskstate import TaskRecurrenceExtras
from . import timezones
from .extended_property import ExtendedFieldURI
from .soap import first_child, local_name

logger = logging.getLogger(__name__)

#: Stored-key prefixes; the tag names come from the EAS data-class modules.
_CONTACTS = "eas:Contacts"
_CONTACTS2 = "eas:Contacts2"
_TASKS = "eas:Tasks"
_CALENDAR = "eas:Calendar"

#: Prefixes of the EWS-only fields: valid EWS properties the EAS data classes have no tag for (a
#: contact's Initials or Profession, a task's Mileage ...). They are stored beside the EAS keys so
#: they round-trip over EWS; no EAS Sync serializes, replaces or deletes them. Same ``ews:``
#: convention as :data:`DLIST_MEMBERS_KEY`.
_EWS_CONTACT = "ews:contact"
_EWS_TASK = "ews:task"
_EWS_CALENDAR = "ews:calendar"

#: Stored keys the calendar and meeting-message serializers read outside the
#: scalar tables.
CALENDAR_START_TIME = f"{_CALENDAR}:StartTime"
CALENDAR_END_TIME = f"{_CALENDAR}:EndTime"
CALENDAR_ORGANIZER_EMAIL = f"{_CALENDAR}:OrganizerEmail"
CALENDAR_ORGANIZER_NAME = f"{_CALENDAR}:OrganizerName"
#: The calendar item's zone: the EAS TimeZone blob (the key the EAS serializer emits as
#: calendar:Timezone and meetings.enqueue_invite derives its VTIMEZONE from). Every EWS zone
#: element — MeetingTimeZone, StartTimeZone, EndTimeZone, *TimeZoneId — maps onto this one key.
CALENDAR_TIMEZONE = f"{_CALENDAR}:Timezone"
#: The IANA zone macOS records beside every event it creates (the named string property
#: ``CalendarTimeZone``, ``Europe/London``): its own statement of the zone the event is in, kept
#: as an ordinary extended property. An all-day event made before the date model stored no zone
#: of its own, and this is where its zone still is (:func:`.serializers._stored_zone`).
APPLE_CALENDAR_TIMEZONE_KEY = allday.APPLE_ZONE_KEY
CALENDAR_ALL_DAY = f"{_CALENDAR}:AllDayEvent"
#: Which occurrence a delivered REQUEST for ONE occurrence of a series is about (canonical compact
#: UTC, the exception key); absent on any other meeting message.
CALENDAR_RECURRENCE_ID = f"{_CALENDAR}:RecurrenceId"
#: Whether the organizer asked for a response ("1"/"0"), stored on a delivered meeting request.
CALENDAR_RESPONSE_REQUESTED = f"{_CALENDAR}:ResponseRequested"
#: The ATTENDEE addresses a delivered meeting request names (a JSON list; server-internal, so
#: underscore-keyed like the recurrence JSON): the guest list an EWS ``t:MeetingRequest`` serves.
CALENDAR_INVITED = f"{_CALENDAR}:_invited"
#: The guest list of a delivered meeting request with who each is, called what and in which role
#: (a JSON list of ``Email`` / ``Name`` / ``Type`` 1 required, 2 optional, 3 resource / ``Status``;
#: server-internal): the attendee lists an EWS ``t:MeetingRequest`` serves, names and all.
CALENDAR_GUESTS = f"{_CALENDAR}:_guests"
#: The busy status (0-4) the organizer intends the attendee's copy to have, stored on a delivered
#: request: ``t:IntendedFreeBusyStatus``.
CALENDAR_INTENDED_BUSY = f"{_CALENDAR}:IntendedBusyStatus"
#: When the organizer last changed the meeting (iCalendar DTSTAMP, compact UTC) a delivered meeting
#: message carries: ``t:DateTimeStamp``.
CALENDAR_MESSAGE_STAMP = f"{_CALENDAR}:_dtstamp"
#: Marks the informational copy of a meeting message given to a delegate (``t:IsDelegated``).
CALENDAR_DELEGATE_COPY = f"{_CALENDAR}:_delegated"

#: The appointment's location as ONE string -- :func:`..meetings.location_text`, the single
#: resolution of the structured and the scalar location -- injected by the serializer under this key
#: for the ``Location`` row below (never stored, like the task ``_eff_`` keys).
CALENDAR_EFF_LOCATION_KEY = f"{_CALENDAR}:_eff_location"

#: Server-owned appointment identity keys CreateItem fills when absent.
CALENDAR_UID = f"{_CALENDAR}:UID"
CALENDAR_DTSTAMP = f"{_CALENDAR}:DtStamp"

#: New-time-proposal keys. DisallowNewTimeProposal is the EAS-canonical negative
#: sense ([MS-ASCAL] 2.2.2.19, the inverse of EWS t:AllowNewTimeProposal), so an
#: absent value means proposals are allowed (the spec default). ProposedStart/
#: ProposedEnd carry an attendee's counter-proposed time on a stored meeting
#: response ([MS-OXWSMTGS] §2.2.4.13).
CALENDAR_DISALLOW_NEW_TIME_PROPOSAL = f"{_CALENDAR}:DisallowNewTimeProposal"
CALENDAR_PROPOSED_START = f"{_CALENDAR}:ProposedStart"
CALENDAR_PROPOSED_END = f"{_CALENDAR}:ProposedEnd"

#: MAPI PtypString — the property type the EAS data classes store PIM text
#: under (see :mod:`pyexchangeserver.eas.dataclasses.flat`).
PT_UNICODE = 0x1F

#: DistributionList membership — one JSON-encoded ``[{"Name":..,"EmailAddress":..},
#: ...]`` row in the ``ews:*`` namespace ([MS-OXWSDLIST] §2.2.4.1 t:Members),
#: matching the ``MSG_REFERENCES`` precedent (:data:`.serializers.MSG_REFERENCES`).
#: Members are stored verbatim as the client sent them; never resolved.
DLIST_MEMBERS_KEY = contactfields.DLIST_MEMBERS_KEY


@dataclass(frozen=True, slots=True)
class FieldMap:
    """One scalar EWS field sourced from the stored property bag.

    ``keys`` are tried in order and the first non-empty stored value wins;
    ``default`` substitutes when none is present (None omits the element).
    ``transform`` maps the stored EAS text to the EWS text; returning None
    omits the element, so a malformed stored value degrades to absence.
    ``array`` marks a t:ArrayOfStringsType element (Children, Companies): the
    stored text is a JSON list, rendered as ``t:String`` children.
    """

    field: str
    keys: tuple[str, ...]
    transform: Callable[[str], str | None] | None = None
    default: str | None = None
    array: bool = False


# --------------------------------------------------------------------------- #
# Value transforms (stored EAS text -> EWS text)
# --------------------------------------------------------------------------- #

#: A stored dateTime (EAS compact UTC, [MS-ASDTYPE] 2.3.1; punctuated with milliseconds, 2.3.2; and
#: their second-precision / Z-less variants, read as UTC) is read by the shared
#: :func:`pyexchangeserver.content.recurrence.parse_instant`. The old name stays
#: for the tests that import it.
_parse_datetime = parse_instant


def ews_datetime(value: str) -> str | None:
    """Stored EAS dateTime -> xs:dateTime UTC (2026-07-10T14:00:00Z), or None."""
    parsed = _parse_datetime(value)
    return timefmt.strftime(parsed, "%Y-%m-%dT%H:%M:%SZ") if parsed is not None else None


def ews_date(value: str) -> str | None:
    """Stored EAS dateTime -> xs:date UTC (2026-07-10Z), or None."""
    parsed = _parse_datetime(value)
    return timefmt.strftime(parsed, "%Y-%m-%dZ") if parsed is not None else None


#: The calendar DATE a stored/received instant stands for (a birthday, an anniversary): the rule and
#: its reasoning live in :func:`pyexchangeserver.contactfields.calendar_date`.
calendar_date = contactfields.calendar_date


def ews_calendar_date(value: str) -> str | None:
    """Stored birthday/anniversary -> xs:dateTime at midnight UTC of its calendar date, or None."""
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    return timefmt.strftime(calendar_date(parsed), "%Y-%m-%dT00:00:00Z")


def ews_bool(value: str) -> str:
    """EAS boolean text ("0"/"1") -> xs:boolean."""
    return "true" if value.strip() == "1" else "false"


def string_list(value: str | None) -> list[str]:
    """A stored JSON list of strings (categories, children, companies), tolerant: junk is []."""
    if not value:
        return []
    try:
        loaded = json.loads(value)
    except ValueError:
        return []
    return [name for name in loaded if isinstance(name, str)] if isinstance(loaded, list) else []


#: SensitivityChoicesType ([MS-OXWSCDATA]) by the EAS Sensitivity digit ([MS-ASCAL] 2.2.2.38 /
#: [MS-ASTASK] 2.2.2.35: 0 normal, 1 personal, 2 private, 3 confidential).
_SENSITIVITY = {"0": "Normal", "1": "Personal", "2": "Private", "3": "Confidential"}


def sensitivity_name(value: str) -> str | None:
    """EAS Sensitivity (0-3) -> SensitivityChoicesType, or None."""
    return _SENSITIVITY.get(value.strip())


def allow_new_time_proposal(value: str) -> str:
    """Stored DisallowNewTimeProposal ("0"/"1") -> t:AllowNewTimeProposal (inverse).

    The stored sense is negated ([MS-ASCAL] DisallowNewTimeProposal), so a stored
    "1" (disallowed) serializes as AllowNewTimeProposal false and anything else —
    including the absent default — as true (proposals allowed, [MS-OXWSMTGS]).
    """
    return "false" if value.strip() == "1" else "true"


_IMPORTANCE = {"0": "Low", "1": "Normal", "2": "High"}


def importance_name(value: str) -> str | None:
    """EAS Importance (0/1/2) -> ImportanceChoicesType, or None."""
    return _IMPORTANCE.get(value.strip())


#: Task completion stored keys. Complete/DateCompleted are the [MS-ASTASK] wire
#: tags shared with the EAS surface; _status/_percent are EWS-only refinements
#: (reserved, leading-underscore local part like RECURRENCE_KEY) that let the
#: richer TaskStatusType and a fractional PercentComplete round-trip through
#: GetItem. The two _eff_* keys are serializer-injected effective values, never
#: stored (:func:`effective_task_completion`).
TASK_COMPLETE_KEY = taskstate.COMPLETE_KEY
TASK_DATE_COMPLETED_KEY = taskstate.DATE_COMPLETED_KEY
TASK_STATUS_KEY = taskstate.STATUS_KEY
TASK_PERCENT_KEY = taskstate.PERCENT_KEY
TASK_RECURRENCE_KEY = taskstate.RECURRENCE_KEY
TASK_RECURRENCE_EXT_KEY = taskstate.RECURRENCE_EXT_KEY
_TASK_EFF_STATUS_KEY = f"{_TASKS}:_eff_status"
_TASK_EFF_PERCENT_KEY = f"{_TASKS}:_eff_percent"

#: TaskStatusType names ([MS-OXWSTASK] §2.2.5.1); Completed is the only value
#: that maps to a set Complete flag, the rest keep the task not-complete.
_TASK_STATUS_NAMES = frozenset(
    {"NotStarted", "InProgress", "Completed", "WaitingOnOthers", "Deferred"}
)
_NON_COMPLETE_STATUSES = frozenset(_TASK_STATUS_NAMES - {"Completed"})

#: The interrelated completion elements ([MS-OXWSTASK] §2.2.4.6): a write routes
#: these through :func:`apply_task_completion`, not the scalar write table,
#: because setting one derives the others. The URIs are their SetItemField
#: FieldURIs; the keys are every stored key the state governs (cleared together
#: on a DeleteItemField).
TASK_COMPLETION_ELEMENTS = frozenset({"CompleteDate", "IsComplete", "PercentComplete", "Status"})
TASK_COMPLETION_URIS = frozenset(
    {"task:CompleteDate", "task:IsComplete", "task:PercentComplete", "task:Status"}
)
TASK_COMPLETION_KEYS = (
    TASK_COMPLETE_KEY,
    TASK_DATE_COMPLETED_KEY,
    TASK_STATUS_KEY,
    TASK_PERCENT_KEY,
)


def effective_task_completion(values: dict[str, str | None]) -> dict[str, str]:
    """The GetItem-effective Status/PercentComplete under the injected _eff keys.

    Reconciles the EWS-only _status/_percent refinements with the canonical
    Complete flag so a task completed through the EAS surface (which sets only
    Complete) still reads Completed/100, and a stale refinement never
    contradicts a not-complete task ([MS-OXWSTASK] §2.2.4.6 derivation).
    """
    complete = (values.get(TASK_COMPLETE_KEY) or "").strip()
    if complete == "1":
        return {_TASK_EFF_STATUS_KEY: "Completed", _TASK_EFF_PERCENT_KEY: "100"}
    status = (values.get(TASK_STATUS_KEY) or "").strip()
    percent = (values.get(TASK_PERCENT_KEY) or "").strip()
    return {
        _TASK_EFF_STATUS_KEY: status if status in _NON_COMPLETE_STATUSES else "NotStarted",
        _TASK_EFF_PERCENT_KEY: percent if percent.isdigit() else "0",
    }


_FREE_BUSY = {"0": "Free", "1": "Tentative", "2": "Busy", "3": "OOF", "4": "WorkingElsewhere"}

#: ``t:LegacyFreeBusyStatus`` NoData ([MS-OXWSCDATA] 2.2.5.17: "there is no data for that
#: recipient"). The MAPI busy status ([MS-OXOCAL] 2.2.1.2) and [MS-ASCAL] BusyStatus 2.2.2.9 have
#: no such value (0 Free .. 4 Working elsewhere), so an item EWS marks NoData stores the status
#: every other reader understands -- 0, Free: an item with no free/busy data blocks nothing, in
#: GetUserAvailability, in the iMIP it mails (FREE / TRANSPARENT) and as the BusyStatus an iPhone
#: reads -- and this marker (bag-only, ``"1"``) beside it, which only EWS reads back. It counts
#: only while the status is still Free: another client that changes the status takes the NoData
#: with it.
CALENDAR_BUSY_NO_DATA = f"{_CALENDAR}:_busy_nodata"
CALENDAR_BUSY_STATUS = f"{_CALENDAR}:BusyStatus"

#: The online-meeting facts of a calendar item ([MS-OXWSMTGS] 2.2.4.6 ConferenceType,
#: IsOnlineMeeting, MeetingWorkspaceUrl, NetShowUrl), kept as bag-only rows (no [MS-ASCAL] tag
#: carries them). They ride the invitation as [MS-OXCICAL] X-MS-OLK-CONFTYPE (2.1.3.1.1.20.53),
#: X-MS-OLK-CONFCHECK (.52, "conferencing is enabled on this appointment": the closest property
#: the protocols name for IsOnlineMeeting), X-MS-OLK-MWSURL (.55) and X-MS-OLK-NETSHOWURL (.56),
#: so the attendee's copy and the meeting request hold them too.
CALENDAR_CONFERENCE_TYPE = CONFERENCE_TYPE_KEY
CALENDAR_ONLINE_MEETING = ONLINE_MEETING_KEY
CALENDAR_MWS_URL = MWS_URL_KEY
CALENDAR_NETSHOW_URL = NETSHOW_URL_KEY
#: ``t:When`` -- the text the creator gave for when the item occurs, served back on the organizer's
#: own copy only (a received copy and a meeting request carry none: MTGS R299 / R1047).
CALENDAR_WHEN = f"{_CALENDAR}:_when"
#: ``t:EnhancedLocation`` (Exchange 2013+, [MS-OXWSMTGS] 2.2.4.12): a JSON object with
#: ``DisplayName`` / ``Annotation`` and the ``PostalAddress`` children. [MS-OXCICAL] defines no
#: property for it, so it does not travel in an invitation; an attendee's copy and the meeting
#: messages are served the DisplayName they can know -- the invitation's LOCATION.
CALENDAR_ENHANCED_LOCATION = ENHANCED_LOCATION_KEY
_NO_DATA = "NoData"


def free_busy_status(value: str) -> str | None:
    """EAS BusyStatus -> LegacyFreeBusyStatusType (or NoData, as :func:`calendar_busy_value`
    spells it), or None."""
    text = value.strip()
    return text if text == _NO_DATA else _FREE_BUSY.get(text)


def calendar_busy_value(stored_status: str | None, marker: str | None) -> str | None:
    """The stored busy status as :func:`free_busy_status` reads it: NoData where EWS marked the
    item so and it is still Free (see :data:`CALENDAR_BUSY_NO_DATA`), else the status itself."""
    if marker == "1" and (stored_status or "").strip() == "0":
        return _NO_DATA
    return stored_status


def reminder_is_set(value: str) -> str:
    """ "true" whenever a Reminder (minutes) value is stored at all."""
    return "true" if value.strip() else "false"


def reminder_minutes(value: str) -> str | None:
    """The stored Reminder minutes verbatim, when numeric."""
    text = value.strip()
    return text if text.isdigit() else None


# --------------------------------------------------------------------------- #
# t:Contact ([MS-OXWSCONT] §2.2.4.3, IPM.Contact)
# --------------------------------------------------------------------------- #

#: The contact's FileAs / DisplayName computed from its name parts when nothing stored one -- see
#: :func:`effective_contact_names`. Injected by the serializer under these keys (never stored), so
#: the two rows below read "the stored FileAs, else the computed one" with no special case.
CONTACT_EFF_FILE_AS_KEY = f"{_CONTACTS}:_eff_file_as"
CONTACT_EFF_DISPLAY_NAME_KEY = f"{_CONTACTS}:_eff_display_name"


def effective_contact_names(values: Mapping[str, str | None]) -> dict[str, str]:
    """The FileAs and DisplayName an EWS client expects of a contact that has none stored.

    An ActiveSync contact carries First/Middle/Last/Suffix/Company and no FileAs (iOS sends none,
    and [MS-ASCNTC] lets a server compute it), so over EWS it used to come back nameless. The rule
    is :func:`pyexchangeserver.contactfields.effective_names`. READ side of EWS only -- nothing is
    stored, and the EAS serializer never sees these (it must not invent a field the client did
    not send: MS-ASCMD R879). Keys are the injected :data:`CONTACT_EFF_FILE_AS_KEY` /
    :data:`CONTACT_EFF_DISPLAY_NAME_KEY`; a part-less contact yields neither.
    """
    file_as, display = contactfields.effective_names(values)
    names: dict[str, str] = {}
    if file_as:
        names[CONTACT_EFF_FILE_AS_KEY] = file_as
    if display:
        names[CONTACT_EFF_DISPLAY_NAME_KEY] = display
    return names


def contact_display_name(values: Mapping[str, str | None]) -> str:
    """The DisplayName an EWS client reads for a contact (``t:DisplayName``; it mirrors the stored
    FileAs, else it is the effective one :func:`effective_contact_names` computes), or ``""``."""
    names = effective_contact_names(values)
    return values.get(f"{_CONTACTS}:FileAs") or names.get(CONTACT_EFF_DISPLAY_NAME_KEY) or ""


#: ``t:FileAsMappingType`` ([MS-OXWSCONT] 3.1.4.1.2.4), as stored beside the contact (EWS only).
FILE_AS_MAPPING_KEY = contactfields.FILE_AS_MAPPING_KEY
FILE_AS_MAPPINGS = frozenset(
    {
        "None",
        "LastCommaFirst",
        "FirstSpaceLast",
        "Company",
        "LastCommaFirstCompany",
        "CompanyLastFirst",
        "LastFirst",
        "LastFirstCompany",
        "CompanyLastCommaFirst",
        "LastFirstSuffix",
        "LastSpaceFirstCompany",
        "CompanyLastSpaceFirst",
        "LastSpaceFirst",
        "DisplayName",
        "FirstName",
        "LastFirstMiddleSuffix",
        "LastName",
        "Empty",
    }
)


def eas_file_as_mapping(value: str) -> str:
    """t:FileAsMappingType -> the stored mapping name (an unknown one is an invalid value)."""
    text = value.strip()
    if text not in FILE_AS_MAPPINGS:
        raise InvalidFieldValueError(value)
    return text


#: The FileAs string a mapping constructs from the contact's name parts, or ``""``
#: (:func:`pyexchangeserver.contactfields.compose_file_as`).
compose_file_as = contactfields.compose_file_as


def complete_name_xml(values: Mapping[str, str | None]) -> str | None:
    """``t:CompleteName`` ([MS-OXWSCONT] 3.1.4.1.1.5) for a contact with name parts, else None.

    A read-side view of stored parts only: nothing is stored or invented, and the EAS serializer
    never sees it (MS-ASCMD R879). ``FullName`` is the parts in reading order.
    """

    def part(key: str) -> str:
        return (values.get(key) or "").strip()

    first, middle, last, suffix = (
        part(f"{_CONTACTS}:FirstName"),
        part(f"{_CONTACTS}:MiddleName"),
        part(f"{_CONTACTS}:LastName"),
        part(f"{_CONTACTS}:Suffix"),
    )
    nickname = part(f"{_CONTACTS2}:NickName") or part(f"{_CONTACTS}:Alias")
    if not any((first, middle, last, suffix)):
        return None
    fields = (
        ("FirstName", first),
        ("MiddleName", middle),
        ("LastName", last),
        ("Suffix", suffix),
        ("Initials", part(f"{_EWS_CONTACT}:Initials")),
        ("FullName", " ".join(name for name in (first, middle, last, suffix) if name)),
        ("Nickname", nickname),
    )
    inner = "".join(f"<t:{tag}>{escape(text)}</t:{tag}>" for tag, text in fields if text)
    return f"<t:CompleteName>{inner}</t:CompleteName>"


#: Scalars preceding the dictionary blocks. DisplayName mirrors FileAs -- the
#: EAS class stores no separate display name, and clients always write FileAs.
#: Nickname is [MS-ASCNTC] Contacts2:NickName; it used to be mapped onto Alias
#: ([MS-ASCNTC]'s e-mail alias), so a contact a Mac saved before that was fixed
#: still reads its nickname from there (the second key).
CONTACT_FIELDS_NAMES: tuple[FieldMap, ...] = (
    FieldMap("FileAs", (f"{_CONTACTS}:FileAs", CONTACT_EFF_FILE_AS_KEY)),
    # Only when an EWS client stored one: a contact the phone made has no mapping to echo.
    FieldMap("FileAsMapping", (FILE_AS_MAPPING_KEY,)),
    FieldMap("DisplayName", (f"{_CONTACTS}:FileAs", CONTACT_EFF_DISPLAY_NAME_KEY)),
    FieldMap("GivenName", (f"{_CONTACTS}:FirstName",)),
    FieldMap("Initials", (f"{_EWS_CONTACT}:Initials",)),
    FieldMap("MiddleName", (f"{_CONTACTS}:MiddleName",)),
    FieldMap("Nickname", (f"{_CONTACTS2}:NickName", f"{_CONTACTS}:Alias")),
)
#: ... CompleteName sits between Nickname and CompanyName in ContactItemType (the serializer).
CONTACT_FIELDS_COMPANY: tuple[FieldMap, ...] = (
    FieldMap("CompanyName", (f"{_CONTACTS}:CompanyName",)),
)
CONTACT_FIELDS_HEAD: tuple[FieldMap, ...] = CONTACT_FIELDS_NAMES + CONTACT_FIELDS_COMPANY

#: t:EmailAddresses entries (EmailAddressKeyType -> stored key).
CONTACT_EMAIL_ENTRIES: tuple[tuple[str, str], ...] = (
    ("EmailAddress1", f"{_CONTACTS}:Email1Address"),
    ("EmailAddress2", f"{_CONTACTS}:Email2Address"),
    ("EmailAddress3", f"{_CONTACTS}:Email3Address"),
)

#: t:PhysicalAddresses entries (PhysicalAddressKeyType -> stored key prefix).
CONTACT_ADDRESS_ENTRIES: tuple[tuple[str, str], ...] = (
    ("Business", f"{_CONTACTS}:BusinessAddress"),
    ("Home", f"{_CONTACTS}:HomeAddress"),
    ("Other", f"{_CONTACTS}:OtherAddress"),
)

#: Address entry children in schema sequence (EWS local name -> key suffix).
CONTACT_ADDRESS_PARTS: tuple[tuple[str, str], ...] = (
    ("Street", "Street"),
    ("City", "City"),
    ("State", "State"),
    ("CountryOrRegion", "Country"),
    ("PostalCode", "PostalCode"),
)

#: t:PhoneNumbers entries: every PhoneNumberKeyType key of [MS-OXWSCONT] 2.2.3.14 that Exchange 2007
#: has (19; the four later ones -- BusinessMobile, IPPhone, Mms, Msn -- are not served). The twelve
#: ActiveSync has a number tag for use it, so the phone shows them; the other seven (Callback, Isdn,
#: OtherFax, OtherTelephone, PrimaryPhone, Telex, TtyTddPhone) are EWS-only rows -- macOS Contacts'
#: "main" and "other" numbers among them -- kept so they round-trip over EWS instead of vanishing.
CONTACT_PHONE_ENTRIES: tuple[tuple[str, str], ...] = (
    ("AssistantPhone", f"{_CONTACTS}:AssistantPhoneNumber"),
    ("BusinessFax", f"{_CONTACTS}:BusinessFaxNumber"),
    ("BusinessPhone", f"{_CONTACTS}:BusinessPhoneNumber"),
    ("BusinessPhone2", f"{_CONTACTS}:Business2PhoneNumber"),
    ("Callback", f"{_EWS_CONTACT}:phone:Callback"),
    ("CarPhone", f"{_CONTACTS}:CarPhoneNumber"),
    ("CompanyMainPhone", f"{_CONTACTS2}:CompanyMainPhone"),
    ("HomeFax", f"{_CONTACTS}:HomeFaxNumber"),
    ("HomePhone", f"{_CONTACTS}:HomePhoneNumber"),
    ("HomePhone2", f"{_CONTACTS}:Home2PhoneNumber"),
    ("Isdn", f"{_EWS_CONTACT}:phone:Isdn"),
    ("MobilePhone", f"{_CONTACTS}:MobilePhoneNumber"),
    ("OtherFax", f"{_EWS_CONTACT}:phone:OtherFax"),
    ("OtherTelephone", f"{_EWS_CONTACT}:phone:OtherTelephone"),
    ("Pager", f"{_CONTACTS}:PagerNumber"),
    ("PrimaryPhone", f"{_EWS_CONTACT}:phone:PrimaryPhone"),
    ("RadioPhone", f"{_CONTACTS}:RadioPhoneNumber"),
    ("Telex", f"{_EWS_CONTACT}:phone:Telex"),
    ("TtyTddPhone", f"{_EWS_CONTACT}:phone:TtyTddPhone"),
)

#: t:ImAddresses entries (ImAddressKeyType -> stored key): [MS-ASCNTC] Contacts2:IMAddress/2/3.
CONTACT_IM_ENTRIES: tuple[tuple[str, str], ...] = (
    ("ImAddress1", f"{_CONTACTS2}:IMAddress"),
    ("ImAddress2", f"{_CONTACTS2}:IMAddress2"),
    ("ImAddress3", f"{_CONTACTS2}:IMAddress3"),
)

#: ContactItemType scalars between the dictionary blocks, in schema sequence. The three groups
#: surround the two further containers that sit among them (t:Children, t:ImAddresses), which the
#: serializer renders from the stored list / :data:`CONTACT_IM_ENTRIES`. Birthday and
#: WeddingAnniversary are DATES carried as dateTimes: they read as midnight UTC of the calendar
#: date whichever instant was stored (:func:`calendar_date`).
CONTACT_FIELDS_BEFORE_CHILDREN: tuple[FieldMap, ...] = (
    FieldMap("AssistantName", (f"{_CONTACTS}:AssistantName",)),
    FieldMap("Birthday", (f"{_CONTACTS}:Birthday",), transform=ews_calendar_date),
    FieldMap("BusinessHomePage", (f"{_CONTACTS}:WebPage",)),
)
CONTACT_FIELDS_BEFORE_IM: tuple[FieldMap, ...] = (
    FieldMap("Department", (f"{_CONTACTS}:Department",)),
    FieldMap("Generation", (f"{_CONTACTS}:Suffix",)),
)
CONTACT_FIELDS_AFTER_IM: tuple[FieldMap, ...] = (
    FieldMap("JobTitle", (f"{_CONTACTS}:JobTitle",)),
    FieldMap("Manager", (f"{_CONTACTS2}:ManagerName",)),
    FieldMap("OfficeLocation", (f"{_CONTACTS}:OfficeLocation",)),
    FieldMap("PostalAddressIndex", (f"{_EWS_CONTACT}:PostalAddressIndex",)),
    FieldMap("Profession", (f"{_EWS_CONTACT}:Profession",)),
    FieldMap("SpouseName", (f"{_CONTACTS}:Spouse",)),
    FieldMap("Surname", (f"{_CONTACTS}:LastName",)),
    FieldMap("WeddingAnniversary", (f"{_CONTACTS}:Anniversary",), transform=ews_calendar_date),
)

#: Every scalar following the dictionary blocks (the three groups above, in order).
CONTACT_FIELDS_TAIL: tuple[FieldMap, ...] = (
    CONTACT_FIELDS_BEFORE_CHILDREN + CONTACT_FIELDS_BEFORE_IM + CONTACT_FIELDS_AFTER_IM
)

#: The stored list behind t:Children (an EAS ``Children`` container).
CONTACT_CHILDREN_FIELD = FieldMap("Children", (CONTACT_CHILDREN_KEY,), array=True)


# --------------------------------------------------------------------------- #
# t:Task ([MS-OXWSTASK] §2.2.4.6, IPM.Task)
# --------------------------------------------------------------------------- #

#: ItemType-level Importance and reminder pair first, then the TaskType
#: sequence. The dual-key dates prefer the UTC variant clients send alongside
#: the local one; IsComplete reads the canonical Complete flag while
#: Status/PercentComplete read the injected effective keys, which reconcile the
#: _status/_percent refinements with that flag (:func:`effective_task_completion`).
#: ActualWork, BillingInformation, Companies, Mileage and TotalWork have no [MS-ASTASK]
#: counterpart: they are EWS-only rows (``ews:task:``) that round-trip over EWS.
TASK_FIELDS: tuple[FieldMap, ...] = (
    FieldMap("Importance", (f"{_TASKS}:Importance",), transform=importance_name),
    FieldMap("ReminderDueBy", (f"{_TASKS}:ReminderTime",), transform=ews_datetime),
    FieldMap("ReminderIsSet", (f"{_TASKS}:ReminderSet",), transform=ews_bool, default="0"),
    FieldMap("ActualWork", (f"{_EWS_TASK}:ActualWork",)),
    FieldMap("BillingInformation", (f"{_EWS_TASK}:BillingInformation",)),
    FieldMap("Companies", (f"{_EWS_TASK}:Companies",), array=True),
    FieldMap("CompleteDate", (TASK_DATE_COMPLETED_KEY,), transform=ews_datetime),
    FieldMap("DueDate", (f"{_TASKS}:UtcDueDate", f"{_TASKS}:DueDate"), transform=ews_datetime),
    FieldMap("IsComplete", (TASK_COMPLETE_KEY,), transform=ews_bool, default="0"),
    FieldMap("Mileage", (f"{_EWS_TASK}:Mileage",)),
    FieldMap("PercentComplete", (_TASK_EFF_PERCENT_KEY,)),
    FieldMap(
        "StartDate", (f"{_TASKS}:UtcStartDate", f"{_TASKS}:StartDate"), transform=ews_datetime
    ),
    FieldMap("Status", (_TASK_EFF_STATUS_KEY,)),
    FieldMap("TotalWork", (f"{_EWS_TASK}:TotalWork",)),
)


# --------------------------------------------------------------------------- #
# t:CalendarItem ([MS-OXWSMTGS] §2.2.4.6, IPM.Appointment)
# --------------------------------------------------------------------------- #

#: ItemType-level reminder pair, then the CalendarItemType sequence through
#: Location. IsRecurring, Organizer, the attendee lists and Recurrence follow
#: in the serializer — they read recipients and the recurrence JSON, not
#: scalar properties.
CALENDAR_FIELDS: tuple[FieldMap, ...] = (
    FieldMap("ReminderIsSet", (f"{_CALENDAR}:Reminder",), transform=reminder_is_set, default=""),
    # The minutes an item keeps while its reminder is off come second, so they show only then.
    FieldMap(
        "ReminderMinutesBeforeStart",
        (f"{_CALENDAR}:Reminder", f"{_EWS_CALENDAR}:ReminderMinutes"),
        transform=reminder_minutes,
    ),
    FieldMap("UID", (CALENDAR_UID,)),
    FieldMap("Start", (CALENDAR_START_TIME,), transform=ews_datetime),
    FieldMap("End", (CALENDAR_END_TIME,), transform=ews_datetime),
    FieldMap("IsAllDayEvent", (f"{_CALENDAR}:AllDayEvent",), transform=ews_bool, default="0"),
    FieldMap(
        "LegacyFreeBusyStatus",
        (CALENDAR_BUSY_STATUS,),
        transform=free_busy_status,
        default="2",
    ),
    FieldMap("Location", (CALENDAR_EFF_LOCATION_KEY,)),
)

#: ``t:IsResponseRequested`` sits between MeetingRequestWasSent and Organizer in the
#: CalendarItemType sequence, so the serializer appends it there; it is the organizer's "please
#: respond" flag, kept as [MS-ASCAL] ``ResponseRequested`` (a delivered invitation stashes it under
#: the same key). An appointment nobody said otherwise about asks for responses, as Exchange's do.
CALENDAR_RESPONSE_FIELDS: tuple[FieldMap, ...] = (
    FieldMap(
        "IsResponseRequested", (CALENDAR_RESPONSE_REQUESTED,), transform=ews_bool, default="1"
    ),
)

#: CalendarItemType fields that sit LATE in the schema sequence — after
#: Recurrence and the attendee lists ([MS-OXWSMTGS] §2.2.4.6, AllowNewTimeProposal
#: at position ~126) — so the serializer appends them after that structured block
#: (shared with the MeetingRequest read path, which carries the same element).
#: default="0" makes AllowNewTimeProposal always present and true (allowed) unless
#: DisallowNewTimeProposal was stored, matching the [MS-OXWSMTGS] default.
CALENDAR_TAIL_FIELDS: tuple[FieldMap, ...] = (
    FieldMap(
        "AllowNewTimeProposal",
        (CALENDAR_DISALLOW_NEW_TIME_PROPOSAL,),
        transform=allow_new_time_proposal,
        default="0",
    ),
)


# --------------------------------------------------------------------------- #
# t:MeetingRequest / t:MeetingResponse ([MS-OXWSMTGS] §2.2.4.12 / §2.2.4.13,
# IPM.Schedule.Meeting.*)
# --------------------------------------------------------------------------- #

#: Scalar calendar fields a meeting request surfaces after MeetingRequestType
#: and before CalendarItemType, read from the eas:Calendar properties stashed on
#: the stored request at delivery (:mod:`pyexchangeserver.delivery`). The
#: structured neighbours (AssociatedCalendarItemId, CalendarItemType,
#: Organizer) live in the serializer.
MEETING_REQUEST_FIELDS: tuple[FieldMap, ...] = (
    FieldMap("Start", (CALENDAR_START_TIME,), transform=ews_datetime),
    FieldMap("End", (CALENDAR_END_TIME,), transform=ews_datetime),
    FieldMap("Location", (f"{_CALENDAR}:Location",)),
)

#: Scalar calendar fields a meeting response surfaces after ResponseType/UID.
#: ProposedStart/ProposedEnd follow Start/End (Location/Recurrence/CalendarItemType
#: sit between them in the schema but are never populated), carrying an attendee's
#: counter-proposed time on a ProposeNewTime response ([MS-OXWSMTGS] §2.2.4.13).
MEETING_RESPONSE_FIELDS: tuple[FieldMap, ...] = (
    FieldMap("Start", (CALENDAR_START_TIME,), transform=ews_datetime),
    FieldMap("End", (CALENDAR_END_TIME,), transform=ews_datetime),
    FieldMap("ProposedStart", (CALENDAR_PROPOSED_START,), transform=ews_datetime),
    FieldMap("ProposedEnd", (CALENDAR_PROPOSED_END,), transform=ews_datetime),
)


# --------------------------------------------------------------------------- #
# Write path (EWS text -> stored EAS text)
# --------------------------------------------------------------------------- #


class InvalidFieldValueError(Exception):
    """A write's value cannot be represented in the stored property bag.

    ``field`` names the offending element once a caller that knows it has stamped
    it (:func:`parse_pim_item` does, for the CreateItem rejected-field WARNING);
    the exception's argument is the raw VALUE, which is never logged. ``code`` is the
    ResponseCodeType a CreateItem / UpdateItem refusing the value answers with.
    """

    field: str | None = None
    code: str = "ErrorInvalidValueForProperty"


class InvalidRecurrenceError(InvalidFieldValueError):
    """A t:Recurrence whose structure cannot be a recurrence: an Interval or a count out of its
    range, a day that is not on the calendar, a pattern or range the schema does not have
    ([MS-OXWSMTGS] 3.1.4.2: ErrorCalendarInvalidRecurrence -- "the internal structure of the
    objects that represent the recurrence is invalid"). The write is refused, never stored as the
    different series a coerced value would make."""

    code = "ErrorCalendarInvalidRecurrence"


class InvalidWeeklyDaysError(InvalidRecurrenceError):
    """A weekly pattern whose DaysOfWeek are not days of the week (empty, or Day / Weekday /
    WeekendDay, which only the relative patterns have): [MS-OXWSMTGS] 3.1.4.2
    ErrorCalendarInvalidDayForWeeklyRecurrence."""

    code = "ErrorCalendarInvalidDayForWeeklyRecurrence"


@dataclass(frozen=True, slots=True)
class WriteMap:
    """One writable scalar EWS field targeting stored property-bag key(s).

    ``keys`` all receive the same stored text by default. ``transform`` maps
    the EWS text to the stored EAS text: returning None means nothing is
    stored (a SetItemField clears the keys instead — the calendar
    ReminderIsSet=false path), and an unusable value raises
    :class:`InvalidFieldValueError`.

    ``key_transforms``, when set, overrides ``transform`` per key (same
    length/order as ``keys``; a None entry falls back to ``transform``) — the
    Task dual UTC-instant/local-midnight date keys ([MS-ASTASK] 2.2.2.9/
    2.2.2.36: ``UtcDueDate`` is the exact UTC instant, ``DueDate`` is the
    local date at midnight, and the two must NOT share one stored value).

    ``element_transform``, when set, replaces the text transform for a field whose value is a
    structure rather than text (an ArrayOfStringsType list): it reads the value element and
    returns the one stored text (the list as JSON; None stores nothing). ``legacy_keys`` are rows
    an earlier mapping of the same field used: they are read as a fallback and cleared whenever the
    field is written or deleted, so an old value cannot resurface behind a new one (Nickname used
    to be stored as Alias).
    """

    keys: tuple[str, ...]
    transform: Callable[[str], str | None] | None = None
    key_transforms: tuple[Callable[[str], str | None] | None, ...] | None = None
    element_transform: Callable[[Element], str | None] | None = None
    legacy_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.key_transforms is not None and len(self.key_transforms) != len(self.keys):
            raise ValueError("key_transforms must have the same length as keys")


def _parse_ews_datetime(value: str) -> datetime | None:
    """EWS xs:dateTime / xs:date (optional Z or offset) -> aware UTC, or None."""
    text = value.strip()
    if len(text) == 11 and text.endswith("Z"):  # xs:date with the Z designator
        text = text[:-1]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def eas_compact_datetime(value: str) -> str:
    """EWS dateTime -> the stored compact UTC form (Calendar, [MS-ASDTYPE] §2.3.1)."""
    parsed = _parse_ews_datetime(value)
    if parsed is None:
        raise InvalidFieldValueError(value)
    return timefmt.strftime(parsed, "%Y%m%dT%H%M%SZ")


#: The longest a calendar item may last, in years ([MS-OXWSMTGS] ErrorCalendarDurationIsTooLong).
MAX_CALENDAR_YEARS = 5


def calendar_window_error(start: str | None, end: str | None) -> str | None:
    """The ResponseCodeType a calendar item's stored (compact UTC) start/end earns, or None.

    ``ErrorCalendarEndDateIsEarlierThanStartDate`` when the end is before the start (an equal
    start and end is a zero-length event, which Exchange and macOS Calendar both allow) and
    ``ErrorCalendarDurationIsTooLong`` past :data:`MAX_CALENDAR_YEARS` (both are in the
    [MS-OXWSMTGS] "Messages" section).
    Either side missing or unparseable is None -- the window is only judged when both are known.
    """
    first, last = parse_instant(start), parse_instant(end)
    if first is None or last is None:
        return None
    if last < first:
        return "ErrorCalendarEndDateIsEarlierThanStartDate"
    try:
        limit = first.replace(year=first.year + MAX_CALENDAR_YEARS)
    except ValueError:  # 29 February: the limit falls on the 28th of a non-leap year
        try:
            limit = first.replace(year=first.year + MAX_CALENDAR_YEARS, day=28)
        except ValueError:  # five years on is past year 9999: no end can exceed it
            return None
    if last > limit:
        return "ErrorCalendarDurationIsTooLong"
    return None


def eas_punctuated_datetime(value: str) -> str:
    """EWS dateTime -> the stored punctuated UTC form (Tasks/Contacts, §2.3.2)."""
    parsed = _parse_ews_datetime(value)
    if parsed is None:
        raise InvalidFieldValueError(value)
    return timefmt.strftime(parsed, "%Y-%m-%dT%H:%M:%S.000Z")


def eas_task_local_date(value: str) -> str:
    """EWS task Start/DueDate (UTC dateTime) -> the stored EAS *local* date at
    midnight ([MS-ASTASK] 2.2.2.9/2.2.2.36: DueDate is the local date at 00:00,
    UtcDueDate is the UTC instant). We lack the client's timezone, so recover the
    intended calendar date from the UTC instant of local-midnight by taking
    ``(utc + 12h).date()`` — exact for any offset in (-12h, +12h], i.e. every
    timezone except a few far-Pacific ones (UTC+12:45/+13/+14, UTC-12), which
    round one day off. Emitted at nominal midnight with a Z, per the spec shape."""
    parsed = _parse_ews_datetime(value)
    if parsed is None:
        raise InvalidFieldValueError(value)
    local_date = (parsed + timedelta(hours=12)).date()
    return timefmt.strftime(local_date, "%Y-%m-%dT00:00:00.000Z")


def eas_bool(value: str) -> str:
    """xs:boolean -> EAS boolean text ("1"/"0"), tolerant like its read twin."""
    return "1" if value.strip() in ("true", "1") else "0"


def eas_conference_type(value: str) -> str:
    """t:ConferenceType (xs:int; 0 video conference, 1 presentation, 2 chat) -> stored digits."""
    text = value.strip()
    if not re.fullmatch(r"[+-]?\d{1,9}", text):
        raise InvalidFieldValueError(value)
    return str(int(text))


#: The PostalAddress children of t:EnhancedLocation, in schema order
#: ([MS-OXWSPERS] PersonaPostalAddressType); the numeric ones are xs:double.
_POSTAL_ADDRESS_CHILDREN = (
    "Street",
    "City",
    "State",
    "Country",
    "PostalCode",
    "PostOfficeBox",
    "Type",
    "Latitude",
    "Longitude",
    "Accuracy",
    "Altitude",
    "AltitudeAccuracy",
    "FormattedAddress",
    "LocationUri",
    "LocationSource",
)
_POSTAL_ADDRESS_NUMBERS = frozenset(
    {"Latitude", "Longitude", "Accuracy", "Altitude", "AltitudeAccuracy"}
)


def enhanced_location_json(element: Element) -> str | None:
    """A t:EnhancedLocation value -> the stored JSON (``DisplayName`` / ``Annotation`` /
    ``PostalAddress``), or None when it says nothing (the stored row is then removed).

    Children the schema does not name are dropped; a numeric PostalAddress child that is not a
    number is refused (``InvalidFieldValueError``) rather than stored as text the schema would
    reject on the way back out.
    """
    stored: dict[str, object] = {}
    for tag in ("DisplayName", "Annotation"):
        child = next((c for c in element if local_name(c.tag) == tag), None)
        if child is not None and (child.text or "").strip():
            stored[tag] = child.text or ""
    address = next((c for c in element if local_name(c.tag) == "PostalAddress"), None)
    if address is not None:
        parts: dict[str, str] = {}
        for tag in _POSTAL_ADDRESS_CHILDREN:
            child = next((c for c in address if local_name(c.tag) == tag), None)
            text = (child.text or "").strip() if child is not None else ""
            if not text:
                continue
            if tag in _POSTAL_ADDRESS_NUMBERS:
                try:
                    float(text)
                except ValueError:
                    raise InvalidFieldValueError(text) from None
            parts[tag] = text
        if parts:
            stored["PostalAddress"] = parts
    return json.dumps(stored) if stored else None


def enhanced_location_xml(stored: str | None, derived_name: str = "") -> str | None:
    """The ``t:EnhancedLocation`` element for a stored value, else for a bare ``derived_name``
    (the location text a received invitation carries), else None."""
    loaded: dict[str, object] = {}
    if stored:
        try:
            value = json.loads(stored)
        except ValueError:
            value = None
        loaded = value if isinstance(value, dict) else {}
    if not loaded and derived_name.strip():
        loaded = {"DisplayName": derived_name.strip()}
    if not loaded:
        return None
    parts: list[str] = []
    for tag in ("DisplayName", "Annotation"):
        text = loaded.get(tag)
        if isinstance(text, str):
            parts.append(f"<t:{tag}>{escape(text)}</t:{tag}>")
    address = loaded.get("PostalAddress")
    if isinstance(address, dict):
        postal = cast("dict[str, object]", address)
        inner = "".join(
            f"<t:{tag}>{escape(str(postal[tag]))}</t:{tag}>"
            for tag in _POSTAL_ADDRESS_CHILDREN
            if tag in postal
        )
        if inner:
            parts.append(f"<t:PostalAddress>{inner}</t:PostalAddress>")
    return f"<t:EnhancedLocation>{''.join(parts)}</t:EnhancedLocation>" if parts else None


def eas_calendar_date(value: str) -> str:
    """EWS Birthday/WeddingAnniversary -> the stored punctuated midnight UTC of its calendar date
    (see :func:`calendar_date`: a UTC+1 Mac's local midnight, ``1990-05-16T23:00:00Z``, is the
    17th). Stored as a plain date so an EAS client reads the same day the Mac chose."""
    parsed = _parse_ews_datetime(value)
    if parsed is None:
        raise InvalidFieldValueError(value)
    return timefmt.strftime(calendar_date(parsed), "%Y-%m-%dT00:00:00.000Z")


def eas_sensitivity(value: str) -> str:
    """SensitivityChoicesType -> EAS Sensitivity digit (0-3)."""
    number = _SENSITIVITY_NUMBER.get(value.strip())
    if number is None:
        raise InvalidFieldValueError(value)
    return number


def eas_work_minutes(value: str) -> str:
    """task:ActualWork / task:TotalWork (xs:int minutes) -> the stored digits."""
    text = value.strip()
    if not text.isdigit():
        raise InvalidFieldValueError(value)
    return text


_PHYSICAL_ADDRESS_INDEXES = frozenset({"None", "Business", "Home", "Other"})


def eas_physical_address_index(value: str) -> str:
    """contacts:PostalAddressIndex (PhysicalAddressIndexType) -> the stored text."""
    text = value.strip()
    if text not in _PHYSICAL_ADDRESS_INDEXES:
        raise InvalidFieldValueError(value)
    return text


def strings_json(element: Element) -> str | None:
    """A t:ArrayOfStringsType value (``t:String`` children) -> a JSON list, or None when empty
    (nothing stored: a cleared Categories / Children list removes the row)."""
    names = [(child.text or "") for child in element if local_name(child.tag) == "String"]
    names = [name for name in names if name]
    return json.dumps(names) if names else None


def eas_timezone_blob(value: str) -> str:
    """A bare zone Id (``StartTimeZoneId``) -> the stored TimeZone blob.

    An unrecognised Id is kept as a name-only zone rather than rejected: a calendar write
    must never fail over a zone we cannot do arithmetic in (see :mod:`.timezones`). The
    structured zone elements (``MeetingTimeZone``/``StartTimeZone``/``EndTimeZone``) are
    handled apart by their callers; this is the table entry they share for DeleteItemField.
    """
    zone = timezones.zone_from_id(value, datetime.now(UTC).year)
    if zone is None:
        raise InvalidFieldValueError(value)
    return zone.blob


def eas_disallow_new_time_proposal(value: str) -> str:
    """t:AllowNewTimeProposal (xs:boolean) -> stored DisallowNewTimeProposal (inverse)."""
    return "0" if value.strip() in ("true", "1") else "1"


_IMPORTANCE_NUMBER = {name: number for number, name in _IMPORTANCE.items()}


def eas_importance(value: str) -> str:
    """ImportanceChoicesType -> EAS Importance (0/1/2)."""
    number = _IMPORTANCE_NUMBER.get(value.strip())
    if number is None:
        raise InvalidFieldValueError(value)
    return number


_SENSITIVITY_NUMBER = {name: number for number, name in _SENSITIVITY.items()}

_FREE_BUSY_NUMBER = {name: number for number, name in _FREE_BUSY.items()}


def eas_free_busy(value: str) -> str:
    """LegacyFreeBusyStatusType -> EAS BusyStatus (0-4); NoData, which EAS has no value for, is
    0, Free (see :data:`CALENDAR_BUSY_NO_DATA`)."""
    text = value.strip()
    number = "0" if text == _NO_DATA else _FREE_BUSY_NUMBER.get(text)
    if number is None:
        raise InvalidFieldValueError(value)
    return number


def busy_no_data_marker(value: str) -> str | None:
    """The :data:`CALENDAR_BUSY_NO_DATA` marker a LegacyFreeBusyStatus write leaves: ``"1"`` for
    NoData, else None (a write of any other status clears it)."""
    return "1" if value.strip() == _NO_DATA else None


def _now_punctuated() -> str:
    """The current UTC instant in the stored punctuated form (Tasks, §2.3.2)."""
    return taskstate.now_punctuated()


def apply_task_completion(state: dict[str, str | None], element: str, text: str) -> None:
    """Fold one completion element (Status/PercentComplete/CompleteDate/IsComplete)
    onto the running stored-key ``state``.

    Called in the TaskType schema order (CompleteDate < IsComplete <
    PercentComplete < Status), so the last-processed element determines the
    result ([MS-OXWSTASK] §2.2.4.6 / MS-OXWSTASK_R67002). ``state`` maps stored
    keys to text, or None to clear (DateCompleted). Raises
    :class:`InvalidFieldValueError` on an unusable value.
    """
    value = text.strip()
    if element == "Status":
        if value not in _TASK_STATUS_NAMES:
            raise InvalidFieldValueError(text)
        if value == "Completed":
            taskstate.mark_completed(state, None)
        elif value == "NotStarted":
            taskstate.mark_not_started(state)
        else:  # InProgress / WaitingOnOthers / Deferred keep any prior percent
            state[TASK_COMPLETE_KEY] = "0"
            state[TASK_STATUS_KEY] = value
            state[TASK_DATE_COMPLETED_KEY] = None
    elif element == "PercentComplete":
        try:
            percent = float(value)
        except ValueError:
            raise InvalidFieldValueError(text) from None
        if not 0 <= percent <= 100:
            raise InvalidFieldValueError(text)
        if percent >= 100:
            taskstate.mark_completed(state, None)
        elif percent == 0:
            taskstate.mark_not_started(state)
        else:
            state[TASK_COMPLETE_KEY] = "0"
            state[TASK_STATUS_KEY] = "InProgress"
            state[TASK_PERCENT_KEY] = str(int(percent))
            state[TASK_DATE_COMPLETED_KEY] = None
    elif element == "CompleteDate":
        taskstate.mark_completed(state, eas_punctuated_datetime(value))
    elif element == "IsComplete":
        if value in ("true", "1"):
            taskstate.mark_completed(state, None)
        else:
            taskstate.mark_not_started(state)


def eas_reminder_minutes(value: str) -> str:
    """ReminderMinutesBeforeStart -> the stored Calendar Reminder minutes."""
    text = value.strip()
    if not text.isdigit():
        raise InvalidFieldValueError(value)
    return text


#: The stored Calendar reminder: the minutes before the start while it is ON, absent while it is
#: off. EAS serves exactly this (a device with no ``Reminder`` has no alert).
CALENDAR_REMINDER_KEY = f"{_CALENDAR}:Reminder"
#: The minutes the reminder keeps while it is off ([MS-OXWSCORE] ReminderMinutesBeforeStart is
#: independent of ReminderIsSet): EWS-only, so turning it on again arms it with them.
CALENDAR_REMINDER_KEPT_KEY = f"{_EWS_CALENDAR}:ReminderMinutes"
#: What the two reminder writes are staged under until :func:`settle_calendar_reminder` folds
#: them onto the stored keys. Never stored: a write that stages one must settle it.
_REMINDER_IS_SET_STAGE = f"{_EWS_CALENDAR}:_ReminderIsSet"
_REMINDER_MINUTES_STAGE = f"{_EWS_CALENDAR}:_ReminderMinutes"
CALENDAR_REMINDER_STAGE_KEYS = (_REMINDER_IS_SET_STAGE, _REMINDER_MINUTES_STAGE)

#: The reminder an item gets when it is armed with no minutes stated or kept (Exchange's default).
DEFAULT_REMINDER_MINUTES = "15"


def eas_reminder_flag(value: str) -> str:
    """Calendar ReminderIsSet staged as ``"1"`` / ``"0"`` (see :func:`settle_calendar_reminder`)."""
    return "1" if value.strip() in ("true", "1") else "0"


def settle_calendar_reminder(
    changes: dict[str, str | None], stored: Mapping[str, str | None] | None = None
) -> None:
    """Fold a write's staged ReminderIsSet / ReminderMinutesBeforeStart onto the stored keys.

    The two are separate EWS fields over one stored value, so their order in a request must not
    matter: ``ReminderIsSet=false`` with ``ReminderMinutesBeforeStart=30`` is an item with no
    alert that remembers 30 ([MS-OXWSCORE]: the minutes are kept while the reminder is off).
    ``stored`` is the item's bag before the write (None for a new item). Afterwards ``changes``
    holds the real keys: the minutes under :data:`CALENDAR_REMINDER_KEY` while it is on (what EAS
    serves), under :data:`CALENDAR_REMINDER_KEPT_KEY` while it is off. A staged None (a
    DeleteItemField of either) clears both.
    """
    staged = [key for key in CALENDAR_REMINDER_STAGE_KEYS if key in changes]
    if not staged:
        return
    values = {key: changes.pop(key) for key in staged}
    if any(value is None for value in values.values()):
        # A DeleteItemField of either: no reminder, and nothing kept.
        changes[CALENDAR_REMINDER_KEY] = None
        changes[CALENDAR_REMINDER_KEPT_KEY] = None
        return
    held = stored or {}
    armed = held.get(CALENDAR_REMINDER_KEY) or None
    flag = values.get(_REMINDER_IS_SET_STAGE)
    stated = values.get(_REMINDER_MINUTES_STAGE)
    # No ReminderIsSet in the write: minutes alone arm the reminder (what a client that only
    # names a lead time means); a stated flag decides, whatever the order of the two.
    on = (stated is not None or armed is not None) if flag is None else flag == "1"
    minutes = stated or armed or held.get(CALENDAR_REMINDER_KEPT_KEY)
    if on:
        changes[CALENDAR_REMINDER_KEY] = minutes or DEFAULT_REMINDER_MINUTES
        changes[CALENDAR_REMINDER_KEPT_KEY] = None
    else:
        changes[CALENDAR_REMINDER_KEY] = None
        changes[CALENDAR_REMINDER_KEPT_KEY] = minutes or None


#: The tag of an occurrence's exception entry that keeps the minutes of its reminder while the
#: reminder is off (PD-13, per occurrence). EWS-only: the EAS Exception serializer has a fixed
#: list of tags and never serves it.
OCCURRENCE_REMINDER_KEPT_TAG = "ReminderKept"


def occurrence_reminder(
    entry: Mapping[str, object] | None, series_armed: str | None, series_kept: str | None
) -> tuple[str | None, str | None]:
    """The reminder of one occurrence as ``(armed minutes, kept minutes)``, like the two stored keys
    of an item (:data:`CALENDAR_REMINDER_KEY`, :data:`CALENDAR_REMINDER_KEPT_KEY`).

    An entry without a ``Reminder`` inherits the series'. ``Reminder`` with minutes is the
    occurrence's own alert. ``Reminder`` empty is the occurrence's alert OFF (the empty
    ``<Reminder/>`` of [MS-ASCAL] 2.2.2.38, what EAS serves): it keeps its own minutes, else the
    series' (armed or kept), for the day it is turned on again."""
    own = entry.get("Reminder") if entry else None
    if not isinstance(own, str):
        return series_armed, series_kept
    if own:
        return own, None
    kept = entry.get(OCCURRENCE_REMINDER_KEPT_TAG) if entry else None
    return None, (kept if isinstance(kept, str) and kept else None) or series_armed or series_kept


def _categories_write(key: str) -> WriteMap:
    """``item:Categories`` onto a class's stored category list (see :func:`categories_key`)."""
    return WriteMap((key,), element_transform=strings_json)


#: t:Contact write fields (SetItemField/DeleteItemField FieldURIs). The
#: surface mirrors the read tables — a write outside them would be invisible
#: to GetItem. The dictionaries (emails/addresses/phones/IM addresses) are addressed by
#: t:IndexedFieldURI instead (:func:`indexed_field`). Where [MS-ASCNTC] has a tag for the field
#: it is the EAS key (the phone shows what the Mac saved); otherwise an ``ews:contact:`` row.
CONTACT_WRITE_URIS: dict[str, WriteMap] = {
    "contacts:FileAs": WriteMap((f"{_CONTACTS}:FileAs",)),
    "contacts:FileAsMapping": WriteMap((FILE_AS_MAPPING_KEY,), transform=eas_file_as_mapping),
    "contacts:GivenName": WriteMap((f"{_CONTACTS}:FirstName",)),
    "contacts:Initials": WriteMap((f"{_EWS_CONTACT}:Initials",)),
    "contacts:MiddleName": WriteMap((f"{_CONTACTS}:MiddleName",)),
    "contacts:Nickname": WriteMap((f"{_CONTACTS2}:NickName",), legacy_keys=(f"{_CONTACTS}:Alias",)),
    "contacts:CompanyName": WriteMap((f"{_CONTACTS}:CompanyName",)),
    "contacts:AssistantName": WriteMap((f"{_CONTACTS}:AssistantName",)),
    "contacts:Birthday": WriteMap((f"{_CONTACTS}:Birthday",), transform=eas_calendar_date),
    "contacts:BusinessHomePage": WriteMap((f"{_CONTACTS}:WebPage",)),
    "contacts:Children": WriteMap((CONTACT_CHILDREN_KEY,), element_transform=strings_json),
    "contacts:Department": WriteMap((f"{_CONTACTS}:Department",)),
    "contacts:DisplayName": WriteMap((f"{_CONTACTS}:FileAs",)),
    "contacts:Generation": WriteMap((f"{_CONTACTS}:Suffix",)),
    "contacts:JobTitle": WriteMap((f"{_CONTACTS}:JobTitle",)),
    "contacts:Manager": WriteMap((f"{_CONTACTS2}:ManagerName",)),
    "contacts:OfficeLocation": WriteMap((f"{_CONTACTS}:OfficeLocation",)),
    "contacts:PostalAddressIndex": WriteMap(
        (f"{_EWS_CONTACT}:PostalAddressIndex",), transform=eas_physical_address_index
    ),
    "contacts:Profession": WriteMap((f"{_EWS_CONTACT}:Profession",)),
    "contacts:SpouseName": WriteMap((f"{_CONTACTS}:Spouse",)),
    "contacts:Surname": WriteMap((f"{_CONTACTS}:LastName",)),
    "contacts:WeddingAnniversary": WriteMap(
        (f"{_CONTACTS}:Anniversary",), transform=eas_calendar_date
    ),
    "item:Categories": _categories_write(CONTACT_CATEGORIES_KEY),
}

#: t:Task write fields. The four interrelated completion fields
#: (Status/PercentComplete/CompleteDate/IsComplete) are routed through
#: :func:`apply_task_completion`, not their WriteMap transforms — their entries
#: only declare the stored keys the state governs so a DeleteItemField clears
#: them together (the write/parse paths intercept them by FieldURI/element name).
TASK_WRITE_URIS: dict[str, WriteMap] = {
    "item:Importance": WriteMap((f"{_TASKS}:Importance",), transform=eas_importance),
    "item:ReminderDueBy": WriteMap((f"{_TASKS}:ReminderTime",), transform=eas_punctuated_datetime),
    "item:ReminderIsSet": WriteMap((f"{_TASKS}:ReminderSet",), transform=eas_bool),
    "task:CompleteDate": WriteMap(TASK_COMPLETION_KEYS),
    # keys[0] is the UTC instant (exact); keys[1] is the local date at midnight
    # ([MS-ASTASK] 2.2.2.9/2.2.2.36) — they must NOT share one stored value.
    "task:DueDate": WriteMap(
        (f"{_TASKS}:UtcDueDate", f"{_TASKS}:DueDate"),
        key_transforms=(eas_punctuated_datetime, eas_task_local_date),
    ),
    "task:IsComplete": WriteMap(TASK_COMPLETION_KEYS),
    "task:PercentComplete": WriteMap(TASK_COMPLETION_KEYS),
    "task:StartDate": WriteMap(
        (f"{_TASKS}:UtcStartDate", f"{_TASKS}:StartDate"),
        key_transforms=(eas_punctuated_datetime, eas_task_local_date),
    ),
    "task:Status": WriteMap(TASK_COMPLETION_KEYS),
    # No [MS-ASTASK] tag for these five: EWS-only rows (reads: TASK_FIELDS).
    "task:ActualWork": WriteMap((f"{_EWS_TASK}:ActualWork",), transform=eas_work_minutes),
    "task:BillingInformation": WriteMap((f"{_EWS_TASK}:BillingInformation",)),
    "task:Companies": WriteMap((f"{_EWS_TASK}:Companies",), element_transform=strings_json),
    "task:Mileage": WriteMap((f"{_EWS_TASK}:Mileage",)),
    "task:TotalWork": WriteMap((f"{_EWS_TASK}:TotalWork",), transform=eas_work_minutes),
    "item:Sensitivity": WriteMap((f"{_TASKS}:Sensitivity",), transform=eas_sensitivity),
    "item:Categories": _categories_write(TASK_CATEGORIES_KEY),
}

#: t:CalendarItem write fields. calendar:Recurrence is structured, not scalar,
#: so UpdateItem handles it apart (via :func:`recurrence_from_ews`); the
#: server-owned UID is create-only (:func:`parse_pim_item`), never updatable.
CALENDAR_WRITE_URIS: dict[str, WriteMap] = {
    "item:ReminderIsSet": WriteMap((_REMINDER_IS_SET_STAGE,), transform=eas_reminder_flag),
    "item:ReminderMinutesBeforeStart": WriteMap(
        (_REMINDER_MINUTES_STAGE,), transform=eas_reminder_minutes
    ),
    "calendar:Start": WriteMap((CALENDAR_START_TIME,), transform=eas_compact_datetime),
    "calendar:End": WriteMap((f"{_CALENDAR}:EndTime",), transform=eas_compact_datetime),
    "calendar:IsAllDayEvent": WriteMap((f"{_CALENDAR}:AllDayEvent",), transform=eas_bool),
    "calendar:LegacyFreeBusyStatus": WriteMap(
        (CALENDAR_BUSY_STATUS, CALENDAR_BUSY_NO_DATA),
        key_transforms=(eas_free_busy, busy_no_data_marker),
    ),
    # The structured airsyncbase:Location the 16.x phone keeps rides along on every write of this
    # field (:func:`location_changes`): UpdateItem derives it from the stored one, CreateItem
    # builds it.
    "calendar:Location": WriteMap((SCALAR_LOCATION_KEY,)),
    # Stored in the EAS-canonical negative sense (DisallowNewTimeProposal) so the
    # organizer's flag rides the invite as X-MICROSOFT-DISALLOW-COUNTER.
    "calendar:AllowNewTimeProposal": WriteMap(
        (CALENDAR_DISALLOW_NEW_TIME_PROPOSAL,), transform=eas_disallow_new_time_proposal
    ),
    "calendar:IsResponseRequested": WriteMap((CALENDAR_RESPONSE_REQUESTED,), transform=eas_bool),
    # The online-meeting facts and the creator's When text (see CALENDAR_CONFERENCE_TYPE): bag-only
    # rows EWS round-trips; the first four ride the invitation as X-MS-OLK-* ([MS-OXCICAL]
    # 2.1.3.1.1.20.52-56). IsOnlineMeeting is writable here: "In Exchange 2007, Exchange 2010, and
    # Exchange 2013, this element is not read-only" ([MS-OXWSMTGS] 2.2.4.6 <17>).
    "calendar:ConferenceType": WriteMap((CALENDAR_CONFERENCE_TYPE,), transform=eas_conference_type),
    "calendar:IsOnlineMeeting": WriteMap((CALENDAR_ONLINE_MEETING,), transform=eas_bool),
    "calendar:MeetingWorkspaceUrl": WriteMap((CALENDAR_MWS_URL,)),
    "calendar:NetShowUrl": WriteMap((CALENDAR_NETSHOW_URL,)),
    "calendar:When": WriteMap((CALENDAR_WHEN,)),
    "calendar:EnhancedLocation": WriteMap(
        (CALENDAR_ENHANCED_LOCATION,), element_transform=enhanced_location_json
    ),
    "item:Sensitivity": WriteMap((f"{_CALENDAR}:Sensitivity",), transform=eas_sensitivity),
    "item:Categories": _categories_write(CALENDAR_CATEGORIES_KEY),
    # The zone elements are structured (attributes + Periods/Transitions), so CreateItem and
    # UpdateItem parse them with :mod:`.timezones`; they are listed here so the FieldURIs are
    # recognised as writable (no whole-change ErrorInvalidPropertySet) and DeleteItemField
    # clears the stored blob. All five target the item's single stored zone.
    "calendar:MeetingTimeZone": WriteMap((CALENDAR_TIMEZONE,), transform=eas_timezone_blob),
    "calendar:StartTimeZone": WriteMap((CALENDAR_TIMEZONE,), transform=eas_timezone_blob),
    "calendar:EndTimeZone": WriteMap((CALENDAR_TIMEZONE,), transform=eas_timezone_blob),
    "calendar:StartTimeZoneId": WriteMap((CALENDAR_TIMEZONE,), transform=eas_timezone_blob),
    "calendar:EndTimeZoneId": WriteMap((CALENDAR_TIMEZONE,), transform=eas_timezone_blob),
}

#: The FieldURIs above that name a zone (see :data:`CALENDAR_TIMEZONE`), in the
#: start-side-first preference order used when one change carries several.
CALENDAR_ZONE_URIS: tuple[str, ...] = (
    "calendar:StartTimeZone",
    "calendar:StartTimeZoneId",
    "calendar:MeetingTimeZone",
    "calendar:EndTimeZone",
    "calendar:EndTimeZoneId",
)

#: The three attendee lists of a t:CalendarItem and the ``Recipient.attendee_type`` each stands for
#: (1 required / 2 optional / 3 resource, [MS-OXWSMTGS] 2.2.4.3). Structured (t:Attendee/t:Mailbox),
#: so UpdateItem replaces the rows apart from the scalar write tables (and CreateItem builds them in
#: its own helper): one SetItemField replaces ONE list, a DeleteItemField empties it.
CALENDAR_ATTENDEE_URIS: dict[str, int] = {
    "calendar:RequiredAttendees": 1,
    "calendar:OptionalAttendees": 2,
    "calendar:Resources": 3,
}

#: IPM.StickyNote: Subject and Body ride the generic promoted-column path; the one stored field
#: beside them is the category list ([MS-ASNOTE] 2.2.2.2).
NOTE_WRITE_URIS: dict[str, WriteMap] = {"item:Categories": _categories_write(NOTE_CATEGORIES_KEY)}


def _choice_write(key: str, names: tuple[str, ...]) -> WriteMap:
    """An enumerated message property (Importance, Sensitivity) stored as its EWS name."""

    def transform(value: str) -> str:
        name = value.strip()
        if name not in names:
            raise InvalidFieldValueError(value)
        return name

    return WriteMap((key,), transform=transform)


def _flag_write(key: str) -> WriteMap:
    """An xs:boolean message property, stored as the lower-case word the CreateItem path stores."""

    def transform(value: str) -> str:
        text = value.strip().lower()
        if text not in ("true", "false", "1", "0"):
            raise InvalidFieldValueError(value)
        return "true" if text in ("true", "1") else "false"

    return WriteMap((key,), transform=transform)


def _text_write(key: str) -> WriteMap:
    """A message property kept as the text the client sent (References, InReplyTo)."""

    def transform(value: str) -> str:
        return value.strip()

    return WriteMap((key,), transform=transform)


#: A mail message (IPM.Note, the meeting messages ...): its categories are the email list the EAS
#: ``email:Categories`` container serves ([MS-ASEMAIL] 2.2.2.9). The other scalar fields a client
#: may write ([MS-OXWSCORE] ItemType / [MS-OXWSMSG] MessageType) are stored beside it as
#: ``ews:msg:*`` rows -- the same rows CreateItem fills -- and recomposed into the draft's MIME
#: headers (:func:`pyexchangeserver.compose.compose_from_store`). The recipient lists (ToRecipients,
#: CcRecipients, BccRecipients, ReplyTo, From) are rows of their own, written by UpdateItem apart
#: from this table (:data:`MESSAGE_RECIPIENT_URIS`), and Subject / Body / IsRead are promoted
#: columns; the follow-up flag and extended properties take their own paths.
MESSAGE_WRITE_URIS: dict[str, WriteMap] = {
    "item:Categories": _categories_write(MESSAGE_CATEGORIES_KEY),
    "item:Importance": _choice_write(MSG_IMPORTANCE, IMPORTANCE_NAMES),
    "item:Sensitivity": _choice_write(MSG_SENSITIVITY, SENSITIVITY_NAMES),
    "item:InReplyTo": _text_write(MSG_IN_REPLY_TO),
    "message:References": _text_write(MSG_REFERENCES),
    "message:IsReadReceiptRequested": _flag_write(MSG_READ_RECEIPT),
    "message:IsDeliveryReceiptRequested": _flag_write(MSG_DELIVERY_RECEIPT),
    "message:IsResponseRequested": _flag_write(MSG_RESPONSE_REQUESTED),
}

#: What a DeleteItemField on these leaves STORED instead of removing the row: the composer keeps the
#: headers of the previous MIME when an item states nothing, so "delete" has to state the default
#: (Normal importance, no receipt request, no threading) for the header to go.
MESSAGE_CLEARED_VALUES: dict[str, str] = {
    "item:Importance": "Normal",
    "item:Sensitivity": "Normal",
    "message:IsReadReceiptRequested": "false",
    "item:InReplyTo": "",
    "message:References": "",
}

#: The message recipient FieldURIs and the rows each one is: ToRecipients / CcRecipients /
#: BccRecipients / ReplyTo are lists of t:Mailbox, From is one ([MS-OXWSMSG] MessageType).
MESSAGE_RECIPIENT_URIS: dict[str, RecipientType] = {
    "message:ToRecipients": RecipientType.TO,
    "message:CcRecipients": RecipientType.CC,
    "message:BccRecipients": RecipientType.BCC,
    "message:ReplyTo": RecipientType.REPLY_TO,
    "message:From": RecipientType.ORIG,
}

#: Message properties that cannot change once the message has been sent
#: ([MS-OXWSCDATA] ErrorInvalidPropertyUpdateSentMessage names the two receipt requests).
MESSAGE_SENT_READ_ONLY: frozenset[str] = frozenset(
    {"message:IsReadReceiptRequested", "message:IsDeliveryReceiptRequested"}
)

_WRITE_URIS_BY_CLASS_PREFIX: tuple[tuple[str, dict[str, WriteMap]], ...] = (
    ("IPM.Appointment", CALENDAR_WRITE_URIS),
    ("IPM.Contact", CONTACT_WRITE_URIS),
    ("IPM.Task", TASK_WRITE_URIS),
    ("IPM.StickyNote", NOTE_WRITE_URIS),
)


def write_uris_for_class(message_class: str) -> dict[str, WriteMap] | None:
    """The FieldURI write table for a message class (or dotted subclass), or None."""
    for prefix, table in _WRITE_URIS_BY_CLASS_PREFIX:
        if message_class == prefix or message_class.startswith(prefix + "."):
            return table
    return None


def apply_write_keyed(
    write: WriteMap, text: str, element: Element | None = None
) -> list[tuple[str, str | None]]:
    """The per-key stored text for one write, as ``(key, value)`` pairs.

    Every ``write.keys`` entry gets its own value: ``key_transforms[i]`` when
    present (falling back to ``write.transform``/identity for a None entry),
    else the single ``write.transform`` — so a plain single-transform
    :class:`WriteMap` (every non-Task-date map today) yields the same stored
    text for each of its keys, one pair per key. A value of None means that
    key stores nothing (callers skip it, or it clears the key on an update).
    A structured field (``write.element_transform``) is read from ``element`` (the value element)
    instead of ``text``. The write's ``legacy_keys`` follow as ``(key, None)`` pairs: whatever an
    earlier mapping stored there goes.
    Raises :class:`InvalidFieldValueError` when a value is unusable.
    """
    if write.element_transform is not None:
        if element is None:
            raise InvalidFieldValueError("")
        pairs = [(write.keys[0], write.element_transform(element))]
    else:
        transforms = write.key_transforms or (write.transform,) * len(write.keys)
        pairs = []
        for key, key_transform in zip(write.keys, transforms, strict=True):
            transform = key_transform if key_transform is not None else write.transform
            pairs.append((key, transform(text) if transform is not None else text))
    pairs.extend((key, None) for key in write.legacy_keys)
    return pairs


# --------------------------------------------------------------------------- #
# Contact dictionary entries (t:IndexedFieldURI)
# --------------------------------------------------------------------------- #

#: FieldIndex -> stored key/prefix lookups, derived from the read-side tables.
_EMAIL_KEY_BY_INDEX = dict(CONTACT_EMAIL_ENTRIES)
_PHONE_KEY_BY_INDEX = dict(CONTACT_PHONE_ENTRIES)
_IM_KEY_BY_INDEX = dict(CONTACT_IM_ENTRIES)
_ADDRESS_PREFIX_BY_INDEX = dict(CONTACT_ADDRESS_ENTRIES)
_ADDRESS_SUFFIX_BY_PART = dict(CONTACT_ADDRESS_PARTS)


@dataclass(frozen=True, slots=True)
class IndexedField:
    """One contact dictionary entry addressed by t:IndexedFieldURI."""

    #: Stored ItemProperty key.
    key: str
    #: The dictionary container element inside t:Contact.
    container: str
    #: The Entry child carrying the value (PhysicalAddresses only; None means
    #: the Entry element's own text).
    part: str | None = None


def indexed_field(field_uri: str, field_index: str) -> IndexedField | None:
    """Resolve a t:IndexedFieldURI ``(FieldURI, FieldIndex)`` pair, or None."""
    if field_uri == "contacts:EmailAddress":
        key = _EMAIL_KEY_BY_INDEX.get(field_index)
        return IndexedField(key, "EmailAddresses") if key is not None else None
    if field_uri == "contacts:PhoneNumber":
        key = _PHONE_KEY_BY_INDEX.get(field_index)
        return IndexedField(key, "PhoneNumbers") if key is not None else None
    if field_uri == "contacts:ImAddress":
        key = _IM_KEY_BY_INDEX.get(field_index)
        return IndexedField(key, "ImAddresses") if key is not None else None
    head, _, part = field_uri.rpartition(":")
    if head == "contacts:PhysicalAddress":
        prefix = _ADDRESS_PREFIX_BY_INDEX.get(field_index)
        suffix = _ADDRESS_SUFFIX_BY_PART.get(part)
        if prefix is not None and suffix is not None:
            return IndexedField(prefix + suffix, "PhysicalAddresses", part)
    return None


# --------------------------------------------------------------------------- #
# Typed-element parsing (CreateItem)
# --------------------------------------------------------------------------- #

#: ``Item.native_body_type`` values (see :class:`pyexchangeserver.store.models.Item`).
_NATIVE_BODY_PLAIN = 1
_NATIVE_BODY_HTML = 2

#: Element-name-keyed write tables for parsing typed item elements — the
#: FieldURI local part is the element local name for every mapped field.
_CONTACT_WRITE_ELEMENTS = {uri.rsplit(":", 1)[-1]: wm for uri, wm in CONTACT_WRITE_URIS.items()}
_TASK_WRITE_ELEMENTS = {uri.rsplit(":", 1)[-1]: wm for uri, wm in TASK_WRITE_URIS.items()}
_CALENDAR_WRITE_ELEMENTS = {uri.rsplit(":", 1)[-1]: wm for uri, wm in CALENDAR_WRITE_URIS.items()}

_NOTE_WRITE_ELEMENTS = {uri.rsplit(":", 1)[-1]: wm for uri, wm in NOTE_WRITE_URIS.items()}

_PIM_CLASS_BY_ELEMENT: dict[str, tuple[str, dict[str, WriteMap]]] = {
    "Contact": ("IPM.Contact", _CONTACT_WRITE_ELEMENTS),
    "Task": ("IPM.Task", _TASK_WRITE_ELEMENTS),
    "CalendarItem": ("IPM.Appointment", _CALENDAR_WRITE_ELEMENTS),
    # Post ([MS-OXWSPOST]) and DistributionList ([MS-OXWSDLIST]) carry no
    # scalar EWS field surface the store maps yet, so their write tables are
    # empty — CreateItem stores t:Subject/t:Body (the ItemType promoted columns)
    # and the class, enough for the create/get/copy/move/update round trips.
    # DistributionList's one structured field, t:Members, is not a scalar
    # WriteMap either — it is captured by its own arm in parse_pim_item's
    # loop (below) straight into DLIST_MEMBERS_KEY.
    "PostItem": ("IPM.Post", {}),
    "DistributionList": ("IPM.DistList", {}),
}

#: Children :func:`parse_pim_item` leaves out without comment: the class marker that picked the
#: parse, and the ExtendedProperty rows (CreateItem stores those itself, on every item type, after
#: the parse: ``_store_extended_properties``).
_SILENTLY_UNSTORED = frozenset({"ItemClass", "ExtendedProperty"})
#: Children :mod:`.operations.createitem` builds itself after the parse (a meeting's attendees).
_HANDLED_BY_CREATEITEM = frozenset({"RequiredAttendees", "OptionalAttendees", "Resources"})

_CONTACT_CONTAINERS = ("EmailAddresses", "PhysicalAddresses", "PhoneNumbers", "ImAddresses")


@dataclass(slots=True)
class ParsedPimItem:
    """Store-ready values parsed from one typed EWS item element."""

    message_class: str
    subject: str
    body: str | None
    native_body_type: int | None
    properties: list[ItemProperty]
    #: Children the class has no stored form for (and dictionary entries with an unserved key,
    #: ``PhoneNumbers[Mms]``): CreateItem stores the rest without them and logs the names.
    dropped: list[str] = field(default_factory=list)


def attendee_rows(list_element: Element, attendee_type: int) -> list[Recipient]:
    """Recipient rows for one t:RequiredAttendees / t:OptionalAttendees / t:Resources element
    ([MS-OXWSMTGS] §2.2.4.3).

    Each t:Attendee carries a t:Mailbox; entries without an EmailAddress are skipped (nothing to
    invite). ``attendee_type`` (1 required / 2 optional / 3 resource) is the list's, and every row
    starts with no answer (it reads "Unknown" on the organizer's copy) -- a caller that keeps an
    earlier answer overwrites it.
    """
    rows: list[Recipient] = []
    for child in list_element:
        if local_name(child.tag) != "Attendee":
            continue
        box = first_child(child, "Mailbox")
        if box is None:
            continue
        email_el = first_child(box, "EmailAddress")
        address = (email_el.text or "").strip() if email_el is not None else ""
        if not address:
            continue
        name_el = first_child(box, "Name")
        name = (name_el.text or "").strip() if name_el is not None else ""
        rows.append(
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=address,
                display_name=name,
                attendee_status=None,
                attendee_type=attendee_type,
            )
        )
    return rows


def _contact_container_values(name: str, container: Element, dropped: list[str]) -> dict[str, str]:
    """Stored values from one t:EmailAddresses/t:PhysicalAddresses/t:PhoneNumbers/t:ImAddresses;
    an entry whose key the server does not serve is added to ``dropped`` as ``Container[Key]``."""
    values: dict[str, str] = {}
    for entry in container:
        if local_name(entry.tag) != "Entry":
            continue
        index = entry.get("Key", "")
        if name == "PhysicalAddresses":
            prefix = _ADDRESS_PREFIX_BY_INDEX.get(index)
            if prefix is None:
                dropped.append(f"{name}[{index}]")
                continue
            for part in entry:
                suffix = _ADDRESS_SUFFIX_BY_PART.get(local_name(part.tag))
                if suffix is not None:
                    values[prefix + suffix] = part.text or ""
        else:
            table = {
                "EmailAddresses": _EMAIL_KEY_BY_INDEX,
                "PhoneNumbers": _PHONE_KEY_BY_INDEX,
                "ImAddresses": _IM_KEY_BY_INDEX,
            }[name]
            key = table.get(index)
            if key is not None:
                values[key] = entry.text or ""
            else:
                dropped.append(f"{name}[{index}]")
    return values


def _dlist_members_json(members: Element) -> str | None:
    """A t:Members container's Member/Mailbox children as a JSON row, or None.

    Local-name-walks each t:Member -> t:Mailbox -> t:Name/t:EmailAddress text
    (mirroring the ``parse_pim_item`` walk in this module — never importing
    ``createitem._mailbox_address``). A member without a usable t:Mailbox or
    t:EmailAddress is malformed and contributes no row (never faults
    CreateItem); t:Name is optional and stored as "" when absent. None means
    no usable member was found — the caller stores no key at all (the
    members-less byte-identity guard).
    """
    rows: list[tuple[str, str]] = []
    for member in members:
        if local_name(member.tag) != "Member":
            continue
        mailbox = first_child(member, "Mailbox")
        if mailbox is None:
            continue
        email_el = first_child(mailbox, "EmailAddress")
        email = (email_el.text or "").strip() if email_el is not None else ""
        if not email:
            continue
        name_el = first_child(mailbox, "Name")
        name = (name_el.text or "").strip() if name_el is not None else ""
        rows.append((name, email))
    return contactfields.members_json(rows)


@dataclass(frozen=True, slots=True)
class CalendarZones:
    """The zones in play for one t:CalendarItem create (see :func:`calendar_zones`)."""

    #: The zone to store on the item (its own, else the TimeZoneContext header's), or None.
    store: CalendarZone | None = None
    #: The zones zone-less Start / End values are local to.
    start: CalendarZone | None = None
    end: CalendarZone | None = None
    #: ``IsAllDayEvent`` is true: Start / End are the instants of LOCAL midnight in the item's
    #: zone, stored as the dates they are (:mod:`..content.allday`).
    all_day: bool = False


def _start_year(element: Element) -> int:
    """The year of a CalendarItem's Start (the rules year for its zone), else this year."""
    text = _child_text(element, "Start")
    return int(text[:4]) if text[:4].isdigit() else datetime.now(UTC).year


def calendar_zones(element: Element, context: CalendarZone | None) -> CalendarZones:
    """Resolve the zones of a t:CalendarItem being created.

    Zone-less Start/End are local to the ``t:TimeZoneContext`` header's zone when the request
    carries one, else to the item's own zone (``StartTimeZone``/``MeetingTimeZone``/...; End
    prefers the end-side element), else they stay UTC as before. The zone stored on the item is
    its own, defaulting to the header's -- an all-day event's too: it is the zone the client gave,
    which EWS serves back with the local midnights.
    """
    all_day = _child_text(element, "IsAllDayEvent").lower() in ("true", "1")
    year = _start_year(element)
    own = timezones.item_zone(element, year)
    own_end = timezones.item_zone(element, year, prefer_end=True)
    return CalendarZones(
        store=own or context,
        start=context or own,
        end=context or own_end,
        all_day=all_day,
    )


def _all_day_bound(text: str, zone: CalendarZone | None) -> str:
    """One Start / End of an all-day CalendarItem as the ``xs:dateTime`` midnight of the DATE it
    names: the nearest local midnight in ``zone`` (the zone the client gave; none reads UTC) of
    an instant, or the date itself for a bare ``xs:date``. A value that is neither is returned
    for the field's own validation to refuse."""
    value = text.strip()
    if "T" not in value:
        match = re.match(r"\d{4}-\d{2}-\d{2}", value)
        return f"{match[0]}T00:00:00Z" if match else text
    parsed = _parse_ews_datetime(value)
    if parsed is None:
        return text
    day = allday.day_of_instant(timefmt.strftime(parsed, "%Y%m%dT%H%M%SZ"), zone)
    return timefmt.strftime(day, "%Y-%m-%dT%H:%M:%SZ") if day is not None else text


def parse_pim_item(
    element: Element, *, context_zone: CalendarZone | None = None
) -> ParsedPimItem | None:
    """Store-ready values from one typed t:Contact / t:Task / t:CalendarItem, or
    a generic t:Item note (IPM.StickyNote).

    The shared CreateItem parse: scalars go through the class's write table,
    the contact dictionaries, the calendar Recurrence, and a DistributionList's
    t:Members through their structured mappings, and t:Subject/t:Body onto the
    promoted columns. Children outside the mapped surface are skipped -- CreateItem stores what it
    can represent -- and named in :attr:`ParsedPimItem.dropped` for the caller to log; a
    mapped field with an unusable value raises :class:`InvalidFieldValueError`.
    None means the element is not a supported PIM class.

    A t:CalendarItem's time-zone elements (MeetingTimeZone / StartTimeZone / EndTimeZone /
    *TimeZoneId) are parsed with :mod:`.timezones` into the one stored TimeZone blob;
    ``context_zone`` is the request's ``t:TimeZoneContext`` zone (see :func:`calendar_zones`).
    An unusable or unknown zone never fails the create: the item is stored zone-less.
    """
    tag = local_name(element.tag)
    entry = _PIM_CLASS_BY_ELEMENT.get(tag)
    if entry is None:
        # A generic t:Item dispatches by its ItemClass child. macOS Notes creates
        # a note as <t:Item><t:ItemClass>IPM.StickyNote</t:ItemClass><t:Subject>..
        # <t:Body>.. (+ the note's colour / size / position ExtendedProperties).
        if tag == "Item":
            item_class_el = first_child(element, "ItemClass")
            item_class = (item_class_el.text or "").strip() if item_class_el is not None else ""
            if item_class == "IPM.StickyNote":
                entry = ("IPM.StickyNote", _NOTE_WRITE_ELEMENTS)
        if entry is None:
            return None
    message_class, table = entry
    subject = ""
    body: str | None = None
    native_body_type: int | None = None
    values: dict[str, str] = {}
    #: Task completion folds across several children in schema order, so it is
    #: accumulated apart and merged once the last one is seen.
    completion: dict[str, str | None] = {}
    #: R879-safe write-side display-name synthesis ([MS-ASCNTC]): captured here
    #: (not inferred from FileAs, and never touched by the EAS read/serialize
    #: path) so a contact born with only a DisplayName still renders on clients
    #: that build the display name from structured name fields. EAS Sync
    #: (Add/Change) never reaches CreateItem, so this cannot resurrect a
    #: FirstName a Sync Change deliberately cleared (MS-ASCMD R879).
    contact_display_name: str | None = None
    #: A FileAs element in the request itself: the client stated the string, so it stays.
    stated_file_as = False
    #: A personal distribution list is named by its DisplayName, which is its subject
    #: ([MS-OXOCNTC] 2.2.2.4.1: PidTagNormalizedSubject MUST equal PidTagDisplayName): a list
    #: created with only a DisplayName is stored under that name.
    list_name: str | None = None
    dropped: list[str] = []
    name = ""  # the child being processed, for InvalidFieldValueError.field
    #: The day a t:Recurrence's range starts the series on: a recurring item's fallback Start.
    series_start: str | None = None
    zones = calendar_zones(element, context_zone) if message_class == "IPM.Appointment" else None
    try:
        for child in element:
            name = local_name(child.tag)
            text = child.text or ""
            if zones is not None and name in ("Start", "End"):
                naive_zone = zones.start if name == "Start" else zones.end
                zone_less = timezones.is_zone_less(text)
                text = timezones.localize_naive(text, naive_zone)
                if zones.all_day:
                    # The instants of local midnight, back to the date: a zone-less value was
                    # just made local to the zone it is read in; one with a Z / offset is read
                    # in the item's own zone.
                    text = _all_day_bound(text, naive_zone if zone_less else zones.store)
            if message_class == "IPM.Contact" and name == "DisplayName":
                contact_display_name = text
            if message_class == "IPM.Contact" and name == "FileAs":
                stated_file_as = True
            if name == "Subject":
                subject = text
            elif name == "Body":
                body = text
                native_body_type = (
                    _NATIVE_BODY_HTML if child.get("BodyType") == "HTML" else _NATIVE_BODY_PLAIN
                )
            elif message_class == "IPM.Contact" and name in _CONTACT_CONTAINERS:
                values.update(_contact_container_values(name, child, dropped))
            elif message_class == "IPM.Appointment" and name == "Recurrence":
                # An all-day series ends on a DATE, whatever zone the item names.
                rec = recurrence_from_ews(
                    child, zone=zones.store if zones is not None and not zones.all_day else None
                )
                values[RECURRENCE_KEY] = rec.to_json()
                series_start = _recurrence_range_start(child)
            elif message_class == "IPM.Appointment" and name in timezones.ZONE_ELEMENTS:
                continue  # resolved up front by calendar_zones; stored once, below
            elif message_class == "IPM.Appointment" and name == "UID":
                values[CALENDAR_UID] = text
            elif message_class == "IPM.Task" and name in TASK_COMPLETION_ELEMENTS:
                apply_task_completion(completion, name, text)
            elif message_class == "IPM.Task" and name == "Recurrence":
                repeat = task_recurrence_from_ews(child)
                values.update(
                    {k: v for k, v in task_recurrence_changes(*repeat).items() if v is not None}
                )
            elif message_class == "IPM.DistList" and name == "Members":
                members_json = _dlist_members_json(child)
                if members_json is not None:
                    values[DLIST_MEMBERS_KEY] = members_json
            elif message_class == "IPM.DistList" and name == "DisplayName":
                list_name = text  # the list's name; see below
            else:
                write = table.get(name)
                if write is None:
                    if name not in _SILENTLY_UNSTORED.union(_HANDLED_BY_CREATEITEM):
                        dropped.append(name)
                    continue
                for key, stored in apply_write_keyed(write, text, child):
                    if stored is None:
                        continue
                    if (
                        message_class == "IPM.Contact"
                        and name == "DisplayName"
                        and key == f"{_CONTACTS}:FileAs"
                        and stated_file_as
                    ):
                        continue  # DisplayName mirrors FileAs; it never replaces a stated one
                    values[key] = stored
    except InvalidFieldValueError as exc:
        exc.field = name
        raise
    # A fresh item has nothing to clear, so keep only the keys the completion
    # state actually set (a None entry means "leave absent").
    values.update({key: stored for key, stored in completion.items() if stored is not None})
    if list_name is not None:
        if subject:
            dropped.append("DisplayName")  # the list already has a name: its Subject
        else:
            subject = list_name
    if series_start is not None and CALENDAR_START_TIME not in values:
        # A recurring appointment with no Start/End ([MS-OXWSCORE] CORE S05 creates one) begins
        # on the day its range starts, at midnight, and lasts no time: without a Start the series
        # has no first occurrence to serve or address.
        values[CALENDAR_START_TIME] = series_start
        values.setdefault(CALENDAR_END_TIME, series_start)
    if zones is not None and zones.all_day and CALENDAR_START_TIME in values:
        # An all-day event lasts at least its own day.
        values[CALENDAR_END_TIME] = allday.settled_end(
            values[CALENDAR_START_TIME], values.get(CALENDAR_END_TIME)
        )
    if message_class == "IPM.Appointment" and values.get(SCALAR_LOCATION_KEY):
        structured = location_changes(values[SCALAR_LOCATION_KEY], None)[LOCATION_KEY]
        if structured is not None:
            values[LOCATION_KEY] = structured
    if zones is not None and zones.store is not None:
        values[CALENDAR_TIMEZONE] = zones.store.blob
    if message_class == "IPM.Appointment":
        settled: dict[str, str | None] = dict(values)
        settle_calendar_reminder(settled)
        values = {key: value for key, value in settled.items() if value is not None}
    if contact_display_name is not None and not any(
        f"{_CONTACTS}:{tag}" in values for tag in ("FirstName", "LastName", "CompanyName")
    ):
        values[f"{_CONTACTS}:FirstName"] = contact_display_name
    if message_class == "IPM.Contact":
        # WRITE-time only ([MS-OXWSCONT] 3.1.4.1.2.4): the mapping constructs the FileAs a client
        # did not state; a stated FileAs is the client's own and stays as written.
        composed = contactfields.recomposed_file_as(
            values,
            values.get(FILE_AS_MAPPING_KEY),
            triggered=not stated_file_as,
            display_name=contact_display_name or "",
        )
        if composed:
            values[f"{_CONTACTS}:FileAs"] = composed
    properties = [
        ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
        for key, value in values.items()
    ]
    return ParsedPimItem(message_class, subject, body, native_body_type, properties, dropped)


# --------------------------------------------------------------------------- #
# Recurrence (t:Recurrence -> stored Recurrence model)
# --------------------------------------------------------------------------- #

#: Inverse day/week/month name tables. The read direction's tables live in
#: :mod:`.serializers`, which imports this module — hence the duplication.
_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_WEEKEND = 65  # Sunday | Saturday
_DAY_MASK_BY_NAME = {name: 1 << index for index, name in enumerate(_DAY_NAMES)} | {
    "Day": LAST_DAY_OF_MONTH,
    "Weekday": WEEKDAYS,
    "WeekendDay": _WEEKEND,
}
_FIRST_DAY_NUMBER = {name: index for index, name in enumerate(_DAY_NAMES)}
_WEEK_OF_MONTH_NUMBER = {"First": 1, "Second": 2, "Third": 3, "Fourth": 4, "Last": 5}
_MONTH_NUMBER = {
    name: number
    for number, name in enumerate(
        (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        start=1,
    )
}


def _child_text(element: Element, name: str) -> str:
    node = first_child(element, name)
    return (node.text or "").strip() if node is not None else ""


def _child_int(element: Element, name: str) -> int | None:
    try:
        return int(_child_text(element, name))
    except ValueError:
        return None


#: The largest Interval each pattern takes ([MS-OXOCAL] 2.2.1.44.1 Period: daily 999 days, weekly
#: and monthly 99), the most occurrences a numbered range counts, and the days a month can have.
_MAX_DAILY_INTERVAL = 999
_MAX_WEEKLY_INTERVAL = 99
_MAX_MONTHLY_INTERVAL = 99
_MAX_OCCURRENCES = 999
_DAYS_IN_MONTH = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _interval(pattern: Element, maximum: int) -> int:
    """The pattern's Interval, 1..``maximum``. A missing Interval is the default of one; one that
    is there and is not a whole number in range (0, -3, 1000, "x") is an invalid recurrence --
    never quietly a different one."""
    if first_child(pattern, "Interval") is None:
        return 1
    value = _child_int(pattern, "Interval")
    if value is None or not 1 <= value <= maximum:
        raise InvalidRecurrenceError("Interval")
    return value


def _day_of_month(pattern: Element, month: int | None = None) -> int:
    """The pattern's DayOfMonth: 1..31, and for a yearly pattern a day its month has."""
    day = _child_int(pattern, "DayOfMonth")
    limit = _DAYS_IN_MONTH[month - 1] if month is not None else 31
    if day is None or not 1 <= day <= limit:
        raise InvalidRecurrenceError("DayOfMonth")
    return day


def _days_mask(pattern: Element) -> int | None:
    """t:DaysOfWeek (space-separated DaysOfWeekType names) -> bitmask, or None."""
    mask = 0
    for token in _child_text(pattern, "DaysOfWeek").split():
        bit = _DAY_MASK_BY_NAME.get(token)
        if bit is None:
            return None
        mask |= bit
    return mask or None


def _weekly_days_mask(pattern: Element) -> int:
    """A weekly pattern's days: at least one, each a day of the week."""
    mask = 0
    for token in _child_text(pattern, "DaysOfWeek").split():
        if token not in _DAY_NAMES:
            raise InvalidWeeklyDaysError("DaysOfWeek")
        mask |= _DAY_MASK_BY_NAME[token]
    if not mask:
        raise InvalidWeeklyDaysError("DaysOfWeek")
    return mask


def _relative_week(mask: int, week: int) -> int | None:
    """WeekOfMonth for a relative pattern; the EAS canonical last-day-of-month
    form (mask 127, no week) absorbs DaysOfWeek=Day + Index=Last."""
    return None if mask == LAST_DAY_OF_MONTH and week == 5 else week


def _relative_parts(pattern: Element) -> tuple[int, int]:
    """A relative pattern's DaysOfWeek mask and DayOfWeekIndex number."""
    mask = _days_mask(pattern)
    week = _WEEK_OF_MONTH_NUMBER.get(_child_text(pattern, "DayOfWeekIndex"))
    if mask is None:
        raise InvalidRecurrenceError("DaysOfWeek")
    if week is None:
        raise InvalidRecurrenceError("DayOfWeekIndex")
    return mask, week


def _month(pattern: Element) -> int:
    month = _MONTH_NUMBER.get(_child_text(pattern, "Month"))
    if month is None:
        raise InvalidRecurrenceError("Month")
    return month


def _recurrence_pattern_from_ews(element: Element) -> Recurrence | None:
    """The Recurrence for the pattern child, range fields unset; None when the element has no
    pattern child. A pattern that is there but cannot be a recurrence raises
    :class:`InvalidRecurrenceError` (:class:`InvalidWeeklyDaysError` for a weekly one's days)."""
    daily = first_child(element, "DailyRecurrence")
    if daily is not None:
        return Recurrence(type=DAILY, interval=_interval(daily, _MAX_DAILY_INTERVAL))
    weekly = first_child(element, "WeeklyRecurrence")
    if weekly is not None:
        mask = _weekly_days_mask(weekly)
        return Recurrence(
            type=WEEKLY,
            interval=_interval(weekly, _MAX_WEEKLY_INTERVAL),
            day_of_week=mask,
            first_day_of_week=_FIRST_DAY_NUMBER.get(_child_text(weekly, "FirstDayOfWeek")),
        )
    monthly = first_child(element, "AbsoluteMonthlyRecurrence")
    if monthly is not None:
        return Recurrence(
            type=MONTHLY,
            interval=_interval(monthly, _MAX_MONTHLY_INTERVAL),
            day_of_month=_day_of_month(monthly),
        )
    relative_monthly = first_child(element, "RelativeMonthlyRecurrence")
    if relative_monthly is not None:
        mask, week = _relative_parts(relative_monthly)
        return Recurrence(
            type=MONTHLY_NTH,
            interval=_interval(relative_monthly, _MAX_MONTHLY_INTERVAL),
            day_of_week=mask,
            week_of_month=_relative_week(mask, week),
        )
    yearly = first_child(element, "AbsoluteYearlyRecurrence")
    if yearly is not None:
        month = _month(yearly)
        return Recurrence(
            type=YEARLY, day_of_month=_day_of_month(yearly, month), month_of_year=month
        )
    relative_yearly = first_child(element, "RelativeYearlyRecurrence")
    if relative_yearly is not None:
        mask, week = _relative_parts(relative_yearly)
        return Recurrence(
            type=YEARLY_NTH,
            day_of_week=mask,
            week_of_month=_relative_week(mask, week),
            month_of_year=_month(relative_yearly),
        )
    return None


def _end_of_local_day(end_date: str, zone: CalendarZone) -> str | None:
    """Compact UTC of 23:59:59 on the zone-local calendar date ``end_date``, or None."""
    match = re.match(r"\d{4}-\d{2}-\d{2}", end_date.strip())
    if match is None:
        return None
    try:
        local = timefmt.strftime(datetime.strptime(match[0], "%Y-%m-%d"), "%Y%m%dT235959")
        return local_to_utc_compact(local, zone)
    except ValueError:
        return None


def _recurrence_range_start(element: Element) -> str | None:
    """The stored compact-UTC midnight of the day a t:Recurrence's range starts on (its
    ``StartDate``), or None when the range carries none."""
    for range_name in ("NumberedRecurrence", "EndDateRecurrence", "NoEndRecurrence"):
        node = first_child(element, range_name)
        if node is None:
            continue
        match = re.match(r"\d{4}-\d{2}-\d{2}", _child_text(node, "StartDate"))
        if match:
            return match[0].replace("-", "") + "T000000Z"
    return None


def _numbered_count(numbered: Element) -> int:
    """A NumberedRecurrence's NumberOfOccurrences: 1..999."""
    count = _child_int(numbered, "NumberOfOccurrences")
    if count is None or not 1 <= count <= _MAX_OCCURRENCES:
        raise InvalidRecurrenceError("NumberOfOccurrences")
    return count


def recurrence_from_ews(element: Element, *, zone: CalendarZone | None = None) -> Recurrence:
    """A stored :class:`Recurrence` from a t:Recurrence element.

    The inverse of :func:`.serializers.recurrence_to_ews`: the pattern child
    maps to Type and its parts, the range child to Occurrences/Until (the
    range's StartDate is dropped -- the appointment's Start carries it; NoEnd
    stores neither). Raises :class:`InvalidRecurrenceError` for an unknown, incomplete or
    out-of-range pattern or range, so callers refuse the write instead of storing a lossy or
    different pattern.

    An EndDateRecurrence's EndDate is the LOCAL date of the series' last possible
    occurrence. With ``zone`` (the item's time zone) Until is the end of that day in the zone,
    as a UTC instant, so the last occurrence is not cut off by the zone offset; without one
    it is the UTC midnight of that date, exactly as before.
    """
    rec = _recurrence_pattern_from_ews(element)
    if rec is None:
        raise InvalidRecurrenceError("Recurrence")
    numbered = first_child(element, "NumberedRecurrence")
    if numbered is not None:
        rec.occurrences = _numbered_count(numbered)
        return rec
    end_range = first_child(element, "EndDateRecurrence")
    if end_range is not None:
        end_date = _child_text(end_range, "EndDate")
        if zone is not None and not zone.is_plain_utc:
            local_until = _end_of_local_day(end_date, zone)
            if local_until is None:
                raise InvalidRecurrenceError("EndDate")
            rec.until = local_until
            return rec
        until = _parse_ews_datetime(end_date)
        if until is None:
            raise InvalidRecurrenceError("EndDate")
        rec.until = timefmt.strftime(until, "%Y%m%dT%H%M%SZ")
    return rec


#: A task's regenerating ("repeat after completion", [MS-ASTASK] 2.2.2.21) patterns: they carry
#: only an Interval, and store as the plain Type with the Tasks-only ``Regenerate`` flag set.
TASK_REGENERATION_PATTERNS: tuple[tuple[str, int], ...] = (
    ("DailyRegeneration", DAILY),
    ("WeeklyRegeneration", WEEKLY),
    ("MonthlyRegeneration", MONTHLY),
    ("YearlyRegeneration", YEARLY),
)


def _range_start_text(range_element: Element, child: str) -> str | None:
    """A range's xs:date child (``2026-07-13Z``) as the stored task dateTime at that local date's
    midnight (``2026-07-13T00:00:00.000Z``), or None."""
    match = re.match(r"\d{4}-\d{2}-\d{2}", _child_text(range_element, child))
    return f"{match[0]}T00:00:00.000Z" if match else None


def task_recurrence_from_ews(element: Element) -> tuple[Recurrence, TaskRecurrenceExtras]:
    """A task's t:Recurrence ([MS-OXWSTASK] TaskRecurrenceType) -> the stored pattern and the
    Tasks-only children ``Start`` / ``Regenerate`` that sit beside it. Raises
    :class:`InvalidRecurrenceError` for an unknown, incomplete or out-of-range pattern or range,
    so the write is refused instead of stored lossy.

    The pattern is any of the calendar ones or a regenerating one; the range's StartDate is the
    recurrence ``Start`` ([MS-ASTASK] 2.2.2.25) and its end (NumberOfOccurrences / EndDate)
    Occurrences / Until. The task has no time zone, so an EndDate is the date at midnight."""
    extras = TaskRecurrenceExtras()
    rec: Recurrence | None = None
    for name, rec_type in TASK_REGENERATION_PATTERNS:
        pattern = first_child(element, name)
        if pattern is not None:
            rec = Recurrence(type=rec_type, interval=_interval(pattern, 999))
            extras.regenerate = 1
            break
    if rec is None:
        rec = _recurrence_pattern_from_ews(element)
    if rec is None:
        raise InvalidRecurrenceError("Recurrence")
    numbered = first_child(element, "NumberedRecurrence")
    end_range = first_child(element, "EndDateRecurrence")
    if numbered is not None:
        rec.occurrences = _numbered_count(numbered)
        range_element: Element | None = numbered
    elif end_range is not None:
        rec.until = _range_start_text(end_range, "EndDate")
        if rec.until is None:
            raise InvalidRecurrenceError("EndDate")
        range_element = end_range
    else:
        range_element = first_child(element, "NoEndRecurrence")
    if range_element is not None:
        extras.start = _range_start_text(range_element, "StartDate")
    return rec, extras


def task_recurrence_changes(rec: Recurrence, extras: TaskRecurrenceExtras) -> dict[str, str | None]:
    """The stored keys that hold a task's repeat (a None value removes the row)."""
    return {
        TASK_RECURRENCE_KEY: rec.to_json(),
        TASK_RECURRENCE_EXT_KEY: None if extras == TaskRecurrenceExtras() else extras.to_json(),
    }


# --------------------------------------------------------------------------- #
# Follow-up flag (t:Flag <-> the stored FLAG_KEY bag)
# --------------------------------------------------------------------------- #
#
# The bag is the EAS side's contract (eas.dataclasses.email): a JSON object with
# Status/FlagType/DateCompleted/CompleteTime. B6 adds two EWS-only keys
# StartDate/DueDate that round-trip EWS<->EWS only (the EAS serializer reads only
# its four keys, so the wire stays byte-untouched). These converters parse a
# t:Flag element into that bag; the emission twin is serializers._flag_element.


def _complete_bag(stored_json: str | None, complete: str) -> dict[str, str]:
    """The stored bag for a completed follow-up flag (Status 1), stamped ``complete``."""
    return {
        "Status": "1",
        "FlagType": itemactions.kept_flag_type(stored_json),
        "CompleteTime": complete,
        "DateCompleted": complete,
    }


def _flag_child_datetime(element: Element, tag: str) -> str | None:
    """A t:Flag date child (StartDate/DueDate/CompleteDate) in the stored punctuated
    form, or None when absent. Raises InvalidFieldValueError on an unusable value."""
    child = first_child(element, tag)
    text = (child.text or "").strip() if child is not None else ""
    return eas_punctuated_datetime(text) if text else None


def flag_from_ews(element: Element, stored_json: str | None) -> str | None:
    """A t:Flag value element -> the stored FLAG_KEY bag JSON, or None to clear.

    FlagStatus drives the mapping (schema order FlagStatus < StartDate < DueDate
    < CompleteDate): NotFlagged clears; Flagged stores Status 2 plus StartDate/
    DueDate when present; Complete stores Status 1 stamped with the request's
    CompleteDate (or now, as Exchange stamps completion server-side). The FlagType
    is kept from ``stored_json`` across a complete<->flagged toggle, else the iOS
    default. Raises InvalidFieldValueError on an unknown FlagStatus or bad date.
    """
    status_el = first_child(element, "FlagStatus")
    status = (status_el.text or "").strip() if status_el is not None else ""
    if status == "NotFlagged":
        return None
    if status == "Flagged":
        start = _flag_child_datetime(element, "StartDate")
        due = _flag_child_datetime(element, "DueDate")
        return json.dumps(itemactions.flagged_bag(stored_json, start, due))
    if status == "Complete":
        complete = _flag_child_datetime(element, "CompleteDate") or _now_punctuated()
        return json.dumps(_complete_bag(stored_json, complete))
    raise InvalidFieldValueError(status)


#: PidTagFlagStatus (0x1090). Its integer values equal EAS Status digits
#: (1 = complete, 2 = flagged), so an ExtendedFieldURI naming this tag is a
#: routing decision to FLAG_KEY, not a stored ews:xprop row (the Apple-Mail half).
_FLAG_STATUS_TAG = 0x1090


def is_flag_status_uri(uri: ExtendedFieldURI) -> bool:
    """True iff ``uri`` is the PidTagFlagStatus tag (0x1090), hex ("0x1090") or
    decimal ("4240"). Only the tag form bridges — named flag props (PidLidFlagRequest
    0x8530, PidTagFlagCompleteTime 0x1091) stay unbridged."""
    text = uri.property_tag
    if text is None:
        return False
    try:
        return int(text, 0) == _FLAG_STATUS_TAG
    except ValueError:
        try:
            return int(text) == _FLAG_STATUS_TAG
        except ValueError:
            return False


def flag_status_from_tag(value: str, stored_json: str | None) -> str | None:
    """A PidTagFlagStatus digit -> the FLAG_KEY bag JSON, or None to clear.

    The tag's values are the EAS Status digits: exactly "2" flags (keeping any
    stored FlagType per :func:`flag_from_ews`'s rules), exactly "1" completes
    (stamped now, server-side). Every other value — "0", empty, non-digit, and
    out-of-domain digits like "3"/"12" — clears, matching ``_apply_flag``'s
    Status-0 semantics and keeping garbage Status off the EAS wire.
    """
    digit = value.strip()
    if digit == "2":
        return json.dumps(itemactions.flagged_bag(stored_json))
    if digit == "1":
        return json.dumps(_complete_bag(stored_json, _now_punctuated()))
    return None
