"""The Calendar data class ([MS-ASCAL]) — appointments, recurrence, meetings.

Scalar appointment fields round-trip as a flat property bag; the nested
``Recurrence`` element maps to/from the shared :class:`Recurrence` model (JSON in
a reserved property); ``Attendees`` map to/from :class:`Recipient` rows. Creating
an item with attendees makes it a meeting -- so does a Change that gives a plain
appointment attendees: from 16.0 the server fills the organizer (the mailbox owner)
and UID and enqueues iMIP invitations, via the protocol-shared
:func:`pyexchangeserver.meetings.make_meeting`, and mails the updates and cancellations
too (before 16.0 the client sends its own; see :func:`server_sends_meeting_mail`). A meeting EWS
saved without sending it (SendToNone) is served as any organizer's meeting -- MeetingStatus 1,
the owner as organizer, its attendee rows; the phone's first meeting-relevant Change to it is the
first send (:func:`pyexchangeserver.meetings.notify_meeting_change`). Recurrence
exceptions use the 16.x Change+InstanceId model and serialize back down as the
per-occurrence ``Exceptions`` stream (``Exception`` + ``airsyncbase:InstanceId``).

``Categories`` ([MS-ASCAL] 2.2.2.8) is kept under the store's ``CATEGORIES_KEY`` -- deliberately
outside the ``eas:Calendar:`` namespace a re-sent invitation rebuilds, so an attendee's tags
survive it -- the row EWS ``item:Categories`` reads and writes. A Change that carries the container
replaces the set (an empty ``<Categories/>`` clears it); one that omits it keeps the stored tags.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ... import appointments
from ...appointments import finish_new_appointment, meeting_before_change, tell_attendees_of_change
from ...content import allday, timefmt
from ...content.recurrence import WEEKLY, Recurrence, in_the_weeks_of, nth_week
from ...delivery import orphan_instance
from ...meetings import (
    LOCATION_KEY,
    RECURRENCE_KEY,
    SCALAR_LOCATION_KEY,
    anchor_zone,
    ensure_times,
    meeting_status,
    record_occurrence_response,
    served_attendee_status,
    stored_times,
)
from ...occurrences import KEEP, carry_exceptions, stated_pattern
from ...store import (
    Folder,
    Item,
    ItemProperty,
    Recipient,
    RecipientType,
)
from ...store.constants import CATEGORIES_KEY
from ..echo import request_echo
from ..protocol import version_at_least
from ..wbxml import Element
from .datatypes import parse_int
from .email import BodyPreference
from .flat import Field, FlatDataClass

logger = logging.getLogger(__name__)

NS = "Calendar"
AIRSYNCBASE = "AirSyncBase"
PT_UNICODE = 0x1F
#: Per-occurrence exceptions on a recurring master: a JSON object mapping the
#: 16.x ``airsyncbase:InstanceId`` (the occurrence's original start) to either
#: the changed scalar fields or ``{"Deleted": true}`` for a removed occurrence.
EXCEPTIONS_KEY = "eas:Calendar:_exceptions"
#: The client's own id for an item it added ([MS-ASCAL] 2.2.2.13 ClientUid), kept so a re-sent Add
#: of the same item can be recognised. A bookkeeping row: never served.
CLIENT_UID_KEY = "eas:Calendar:_client_uid"
# The structured airsyncbase:Location ([MS-ASAIRS] 2.2.2.27) that at 16.0/16.1
# replaces the scalar calendar:Location ([MS-ASCAL] 2.2.2.19). We persist its
# populated sub-fields as a JSON object under LOCATION_KEY; the scalar calendar:Location
# (still sent by <16 clients and our scalar tests) persists under SCALAR_LOCATION_KEY and
# maps onto DisplayName when serialized in 16.x shape. Both keys are defined in
# :mod:`pyexchangeserver.meetings` (imported above) with ``location_text``, the one place
# that resolves them to a display string.
#: airsyncbase:Location child elements, in AirSyncBase.xsd declaration order.
_LOCATION_FIELDS = (
    "DisplayName",
    "Annotation",
    "Street",
    "City",
    "State",
    "Country",
    "PostalCode",
    "Latitude",
    "Longitude",
    "Accuracy",
    "Altitude",
    "AltitudeAccuracy",
    "LocationUri",
)

# Location is deliberately absent: at 16.x it round-trips as the STRUCTURED
# airsyncbase:Location, which shares the tag "Location" with the scalar
# calendar:Location and so cannot be told apart by the namespace-agnostic flat
# helper. CalendarClass parses and serializes Location itself (_store_location /
# _serialize_location). "Location" stays in the occurrence-exception capture set.
_SCALAR_TAGS = (
    "Timezone",
    "AllDayEvent",
    "BusyStatus",
    "DtStamp",
    "StartTime",
    "EndTime",
    "Reminder",
    "Sensitivity",
    "UID",
    "MeetingStatus",
    "OrganizerEmail",
    "OrganizerName",
    "ResponseRequested",
    # Whether an attendee may counter-propose a time ([MS-ASCAL] 2.2.2.17): delivery stores it
    # from an invite's X-MICROSOFT-DISALLOW-COUNTER and EWS writes it; it was never served.
    "DisallowNewTimeProposal",
    "ResponseType",
    # When the attendee answered the invitation: set by the server on their calendar copy when
    # they accept or tentatively accept, absent until then ([MS-ASCAL] 2.2.2.2).
    "AppointmentReplyTime",
)
# calendar:ClientUid is a client-generated correlation id sent on Add ([MS-ASCAL]
# 2.2.2.13); the server keeps it (CLIENT_UID_KEY) to recognise a re-sent Add, but never echoes it.
# It is deliberately absent from _SCALAR_TAGS so it is never serialized back into a Sync response
# ApplicationData (where the XSD forbids it -- S18_TC03, S19_TC24 both add a calendar item
# carrying ClientUid).

#: The only scalar tags serialized as children of a ``calendar:Exception`` at
#: 16.x. A stored entry may hold any captured scalar (``Subject``/``Location`` +
#: ``_SCALAR_TAGS``), but the rest (``Timezone``, ``UID``, ``Organizer*``,
#: ``ResponseRequested``) are schema-invalid inside ``calendar:Exception`` and stay in
#: storage — an invalid child (an iOS occurrence edit commonly echoes Timezone)
#: can wedge a device in a sync loop ([MS-ASCAL] 2.2.2.20 Exception). Location is
#: handled separately as the structured ``airsyncbase:Location``.
_EXCEPTION_SCALARS = (
    "Subject",
    "StartTime",
    "EndTime",
    "BusyStatus",
    "AllDayEvent",
    "Reminder",
    "Sensitivity",
    "DtStamp",
    "MeetingStatus",
    "ResponseType",
)

_RECURRENCE_FIELDS = (
    ("Type", "type"),
    ("Interval", "interval"),
    ("Occurrences", "occurrences"),
    ("Until", "until"),
    ("DayOfWeek", "day_of_week"),
    ("DayOfMonth", "day_of_month"),
    ("WeekOfMonth", "week_of_month"),
    ("MonthOfYear", "month_of_year"),
    ("CalendarType", "calendar_type"),
    ("IsLeapMonth", "is_leap_month"),
    ("FirstDayOfWeek", "first_day_of_week"),
)

#: The recurrence Types whose response carries a CalendarType ([MS-ASCAL] 2.2.2.10): monthly,
#: monthly-nth, yearly and yearly-nth. 0 is the default (Gregorian-based) calendar.
_CALENDAR_TYPE_RECURRENCES = frozenset({2, 3, 5, 6})
DEFAULT_CALENDAR_TYPE = 0
#: CalendarType values a request may not carry ([MS-ASCAL] 3.2.5.3: Status 6).
RESERVED_CALENDAR_TYPES = frozenset({13, 16, 17, 18, 19, 21, 22, 23})


def serialize_recurrence(rec: Recurrence) -> Element:
    element = Element(NS, "Recurrence")
    for tag, attr in _RECURRENCE_FIELDS:
        value = getattr(rec, attr)
        # MS-ASCAL 2.2.2.37: FirstDayOfWeek MUST be present for a weekly pattern; a
        # client may omit it on Add, so default to Sunday (0) when serializing back.
        if tag == "FirstDayOfWeek" and value is None and rec.type == WEEKLY:
            value = 0
        if tag == "WeekOfMonth" and value is None:  # (2.2.2.37.1: required with Type 3 and 6)
            value = nth_week(rec)
        # [MS-ASCAL] 2.2.2.10: "A command response has a minimum of one CalendarType child element
        # per Recurrence element when the Type element value is 2, 3, 5, or 6": the one the device
        # sent, else the default calendar.
        if tag == "CalendarType" and value is None and rec.type in _CALENDAR_TYPE_RECURRENCES:
            value = DEFAULT_CALENDAR_TYPE
        # [MS-ASCAL] 3.2.5.3 / 2.2.2.47: Occurrences and Until are mutually exclusive and the
        # count wins -- whoever stored the pattern (a device, an iMIP invite, the Mac over EWS).
        if tag == "Until" and rec.occurrences is not None:
            continue
        if value is not None:
            element.add(Element(NS, tag, text=str(value)))
    return element


def parse_recurrence(element: Element) -> Recurrence:
    def _int(tag: str) -> int | None:
        child = element.find(tag)
        if child is None or not child.text:
            return None
        try:
            return int(child.text)
        except ValueError:
            return None

    until = element.find("Until")
    interval = _int("Interval")
    return Recurrence(
        type=_int("Type") or 0,
        # Interval is optional (default 1) but 0 is a valid value — don't coerce it.
        interval=1 if interval is None else interval,
        occurrences=_int("Occurrences"),
        until=until.text if until is not None else None,
        day_of_week=_int("DayOfWeek"),
        day_of_month=_int("DayOfMonth"),
        week_of_month=_int("WeekOfMonth"),
        month_of_year=_int("MonthOfYear"),
        first_day_of_week=_int("FirstDayOfWeek"),
        calendar_type=_int("CalendarType"),
        is_leap_month=_int("IsLeapMonth"),
    )


def find_by_client_uid(session: Session, folder: Folder, client_uid: str) -> Item | None:
    """The item in ``folder`` an earlier Add stored under this ClientUid, if one is still there.

    [MS-ASCAL] 2.2.2.13: "The server will use this value to detect if the item being added already
    exists on the user's calendar." The ClientId table only recognises a retransmit that repeats
    its ClientId; a phone that lost its sync state resends the Add under a NEW ClientId, and the
    ClientUid is what is still the same."""
    return session.scalar(
        select(Item)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .where(
            Item.folder_id == folder.id,
            Item.message_class == "IPM.Appointment",
            ItemProperty.prop_key == CLIENT_UID_KEY,
            ItemProperty.value_text == client_uid,
        )
        .limit(1)
    )


def _set_prop(item: Item, key: str, value: str) -> None:
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    item.properties.append(ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value))


def _prop(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _stored_categories(item: Item) -> list[str]:
    raw = _prop(item, CATEGORIES_KEY)
    try:
        names = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def _del_prop(item: Item, key: str) -> None:
    for prop in item.properties:
        if prop.prop_key == key:
            item.properties.remove(prop)
            return


def _find_ns(parent: Element, ns: str, tag: str) -> Element | None:
    """First direct child matching BOTH namespace and tag.

    Element.find() is namespace-agnostic; the scalar calendar:Location and the
    structured airsyncbase:Location share the tag "Location" and can only be
    distinguished by their code-page namespace, hence this stricter lookup.
    """
    return next((c for c in parent.children if c.ns == ns and c.tag == tag), None)


#: The element that says which day an orphan instance is: of a Sync response alone ([MS-ASAIRS]
#: 2.2.2.25). What a Search or an ItemOperations Fetch answers has no place for it.
SYNC_ONLY = (AIRSYNCBASE, "InstanceId")


def _canon_instance_id(text: str) -> str:
    """Canonicalize an ``airsyncbase:InstanceId`` to compact UTC (yyyyMMddTHHmmssZ).

    The InstanceId names one occurrence by its ORIGINAL start. Real 16.x devices send
    it as a dotted-ISO UTC dateTime with milliseconds — ``"2026-07-20T09:00:00.000Z"``
    ([MS-ASCMD] 2.2.3.87.2, matching ``commands.base.INSTANCE_ID_RE``) — while stored
    StartTime and our fixtures use the compact form; both must key the SAME exception
    entry. A dotted-ISO id (with or without the millisecond fraction) normalizes to
    compact, an already-compact id passes through, and anything parsing as neither is
    returned verbatim. Never raises: a garbage id must not 500 the Change/Delete path
    (nor, post-B3.1, the serializer).
    """
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return timefmt.strftime(datetime.strptime(text, fmt), "%Y%m%dT%H%M%SZ")
        except ValueError:
            continue
    return text


def occurrence_named(item: Item, instance_id: str | None) -> str | None:
    """The occurrence of the series ``item`` that a Change or a Delete names, None for a command
    about the item itself: one that names none, or that names a single day of somebody's series by
    the InstanceId that day is served with (:func:`~pyexchangeserver.delivery.orphan_instance`)."""
    if not instance_id or orphan_instance(item) == _canon_instance_id(instance_id):
        return None
    return instance_id


def _instance_id_to_dotted(key: str) -> str:
    """Inverse of :func:`_canon_instance_id` for serialization.

    Maps a canonical compact InstanceId back to the dotted-ISO UTC form 16.x devices
    expect inside an emitted ``calendar:Exception`` ([MS-ASCMD] 2.2.3.87.2). A key that
    is not compact — an already-dotted or garbage legacy key — is returned verbatim;
    never raises.
    """
    try:
        return timefmt.strftime(datetime.strptime(key, "%Y%m%dT%H%M%SZ"), "%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        return key


def _serialize_exception_body(body: object) -> Element | None:
    """Build the ``airsyncbase:Body`` child for one stored exception entry.

    ``body`` is the entry's ``"Body"`` value — a ``{"Data": str, "Type": int}``
    dict captured by :meth:`CalendarClass._update_occurrence`, or anything else
    a corrupt/legacy row might hold. ``_serialize_body`` (email.py) is not
    reusable here: it operates on ``Item.body`` + a ``BodyPreference`` list, but
    an occurrence body is raw stored text with no truncation preference — so
    this emits only Type/EstimatedDataSize/Data, mirroring its shape without
    its truncation logic. Never raises: a non-dict/empty ``body`` yields no
    element (this runs on every Calendar Sync fetch of a recurring master).
    """
    if not isinstance(body, dict):
        return None
    data = body.get("Data")
    text = str(data) if data else ""
    raw = text.encode("utf-8")
    body_type = body.get("Type")
    element = Element(AIRSYNCBASE, "Body")
    element.add(Element(AIRSYNCBASE, "Type", text=str(body_type if body_type is not None else 1)))
    element.add(Element(AIRSYNCBASE, "EstimatedDataSize", text=str(len(raw))))
    if text:
        element.add(Element(AIRSYNCBASE, "Data", text=text))
    # A stored body with no text is the occurrence's body DELETED ([MS-ASCAL] 3.2.5.3.2): it is
    # sent as an empty body (airsyncbase:Body requires its Type, so that is all an empty one is)
    # so the phone stops inheriting the series' notes.
    return element


def _serialize_exception_attendees(attendees: object) -> Element | None:
    """Build the ``calendar:Attendees`` child for one stored exception entry.

    ``attendees`` is the entry's ``"Attendees"`` value — a list of
    ``{"Email","Name","AttendeeStatus","AttendeeType"}`` dicts captured by
    :meth:`CalendarClass._update_occurrence`. Mirrors
    :meth:`CalendarClass._serialize_attendees` (Email/Name always emitted,
    Status/Type only when present). Never raises: a non-list/non-dict entry
    yields no element or skips that row.
    """
    if not isinstance(attendees, list):
        return None
    valid = [a for a in attendees if isinstance(a, dict)]
    element = Element(NS, "Attendees")
    if not valid:
        return element  # an empty list is the occurrence's guests DELETED: an empty Attendees
    for raw in valid:
        node = element.add(Element(NS, "Attendee"))
        node.add(Element(NS, "Email", text=str(raw.get("Email") or "")))
        node.add(Element(NS, "Name", text=str(raw.get("Name") or raw.get("Email") or "")))
        status = raw.get("AttendeeStatus")
        if status is not None:
            node.add(Element(NS, "AttendeeStatus", text=str(status)))
        atype = raw.get("AttendeeType")
        if atype is not None:
            node.add(Element(NS, "AttendeeType", text=str(atype)))
    return element


def _load_exceptions(item: Item) -> dict[str, dict[str, object]]:
    """Load the per-occurrence exception map, canonicalizing every InstanceId key.

    Keys are canonicalized through :func:`_canon_instance_id` at READ time (no stored
    row rewrite): pre-B3 rows stored the InstanceId VERBATIM, so a real device may
    already hold a dotted-ISO key while new edits store compact — canonicalizing on
    read unifies both everywhere (merge rules, serializer, delete). When two raw keys
    canonicalize to the same id the lexicographically-later raw key wins
    (deterministic — ascending iteration writes it last). A corrupt row must NEVER
    raise (post-B3.1 this runs on every Calendar Sync fetch — a raise 500-loops the
    device): a non-object or unparseable blob logs a warning and reads as no
    exceptions, and :func:`_canon_instance_id` passes any garbage key through verbatim.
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
    return {_canon_instance_id(key): loaded[key] for key in sorted(loaded)}


def _stored_record(
    exceptions: dict[str, dict[str, object]], instance_id: str
) -> dict[str, object] | None:
    """The stored record of one occurrence, or None when there is none or it is not an object
    (a damaged record is absent, as ``occurrences.load_exceptions`` reads it)."""
    record = exceptions.get(instance_id)
    return record if isinstance(record, dict) else None


def server_sends_meeting_mail(protocol_version: str | None) -> bool:
    """Whether the SERVER mails the attendees of a meeting its owner organizes, at this version.

    From 16.0 it does, while processing the Sync that adds, changes or deletes the calendar item
    ([MS-ASCAL] 3.1.4.4; [MS-ASCMD] 3.1.5.5). Before that (2.5 .. 14.1) the CLIENT sends the
    meeting requests itself with SendMail, so a server that also mailed them would invite
    everyone twice: the item is stored and nothing else happens. A request that names no version
    is the server's own, 16.1 (:func:`..protocol.version_at_least`).
    """
    return version_at_least(protocol_version, "16.0")


def deleted_instances(item: Item) -> list[str]:
    """The canonical InstanceIds of the occurrences removed from a recurring master, sorted.

    The one reading of "this occurrence is gone" -- whoever deleted it (the user on a device, the
    organizer's CANCEL) -- for the protocols that spell it differently: EAS emits
    ``calendar:Exception/Deleted``, EWS ``t:DeletedOccurrences``. Never raises (see
    :func:`_load_exceptions`).
    """
    return sorted(
        key
        for key, entry in _load_exceptions(item).items()
        if isinstance(entry, dict) and entry.get("Deleted")
    )


class CalendarClass:
    def __init__(self) -> None:
        self._flat = FlatDataClass(
            message_class="IPM.Appointment",
            subject=Field(NS, "Subject"),
            has_body=True,
            fields=[Field(NS, tag) for tag in _SCALAR_TAGS],
        )

    def serialize(self, item: Item, prefs: list[BodyPreference]) -> Element:
        app = self._flat.serialize(item, prefs)
        self._add_defaults(item, app)
        self._serve_all_day(item, app)
        rec_json = _prop(item, RECURRENCE_KEY)
        if rec_json:
            app.add(serialize_recurrence(stated_pattern(item, rec_json)))
            # Exceptions are schema-valid only on a recurring master, so emit
            # them inside the recurrence guard ([MS-ASCAL] 2.2.2.20).
            exceptions = self._serialize_exceptions(item)
            if exceptions is not None:
                app.add(exceptions)
        elif (day := orphan_instance(item)) is not None:
            # One day of somebody's series, held without the series: its UID is the series', and
            # [MS-ASAIRS] 2.2.2.25 has the server say which day it is, "a child element of the
            # airsync:ApplicationData element in a Sync command response for an orphan instance".
            # It is what a phone tells two such days apart by ([MS-ASEMAIL] 3.1.4.7).
            app.add(Element(*SYNC_ONLY, text=_instance_id_to_dotted(day)))
        attendees = self._serialize_attendees(item)
        if attendees is not None:
            app.add(attendees)
        categories = _stored_categories(item)
        if categories:
            container = app.add(Element(NS, "Categories"))
            for name in categories:
                container.add(Element(NS, "Category", text=name))
        self._ensure_times(item, app)
        app.add(self._serialize_location(item))
        return app

    @staticmethod
    def _serve_all_day(item: Item, app: Element) -> None:
        """An all-day event as 16.x serves it ([MS-ASCAL] 2.2.2.1): dates with no time of day and NO
        ``TimeZone``.

        "If the server includes an Add element or a Change element in a Sync command response
        with AllDayEvent set to 1, the server will not include the TimeZone element... a client
        SHOULD interpret this event to be at the given date(s) regardless of the time zone used."
        The zone an all-day item holds (the one its client gave, or the timed event's it was
        made all-day from) is the anchor EWS spells its instants in; it is not what a phone is
        told (a timed event turned all-day went on serving its old zone). A row from
        before the date model, whose times are its own local-midnight instants, is served as the
        dates they stand for (:func:`pyexchangeserver.content.allday.floating_span`).
        """
        if _prop(item, "eas:Calendar:AllDayEvent") != "1":
            return
        app.children[:] = [c for c in app.children if not (c.ns == NS and c.tag == "Timezone")]
        start, end = app.find("StartTime"), app.find("EndTime")
        if start is None or not start.text or _prop(item, RECURRENCE_KEY):
            return  # (a series' occurrences were stepped from its stored times: left as stored)
        first, last = allday.floating_span(
            start.text, (end.text if end is not None else "") or "", anchor_zone(item)
        )
        start.text = first
        if end is not None and end.text:
            end.text = last

    @staticmethod
    def _add_defaults(item: Item, app: Element) -> None:
        """The elements Exchange sends on every calendar item, whether or not anything stored them.

        An event made over EWS (the Mac), imported, or received sets only what its author said, and
        was served with just that: no AllDayEvent, BusyStatus or Sensitivity, no
        ResponseRequested / DisallowNewTimeProposal on a meeting. Exchange has a value for
        each -- not all-day, Busy, Normal; a meeting asks for a response and allows a counter
        proposal -- and a phone that reads a missing BusyStatus as Free would show the slot open.
        Chosen at serve time so items that already exist get them too (the same choice the
        organizer's AttendeeStatus and a task's Sensitivity make)."""
        defaults = {"AllDayEvent": "0", "BusyStatus": "2", "Sensitivity": "0"}
        if meeting_status(item) != 0 or any(
            r.recipient_type == RecipientType.TO for r in item.recipients
        ):
            defaults |= {"ResponseRequested": "1", "DisallowNewTimeProposal": "0"}
        for tag, value in defaults.items():
            element = app.find(tag)
            if element is None:
                app.add(Element(NS, tag, text=value))
            elif not element.text:
                element.text = value

    def serialize_add_ack(self, item: Item) -> Element:
        """The ``ApplicationData`` of the Sync ``Responses > Add`` that answers a new calendar item.

        [MS-ASCAL] 2.2.2.46: at 16.0 and 16.1 the client sends no UID, and "the server will
        generate a unique identifier for the calendar item and return the identifier in the UID
        element of the Sync command response for an add operation". The DtStamp the server stamped
        with it goes along; the rest of what the server filled in (the organizer, a meeting's
        MeetingStatus and ResponseType) reaches the phone as the Change :meth:`create` asks for."""
        app = Element("AirSync", "ApplicationData")
        for tag in ("UID", "DtStamp"):
            value = _prop(item, f"eas:Calendar:{tag}")
            if value:
                app.add(Element(NS, tag, text=value))
        return app

    def create(
        self,
        session: Session,
        folder: Folder,
        app_data: Element,
        *,
        protocol_version: str | None = None,
    ) -> Item:
        item = self._flat.create(session, folder, app_data)
        # An Add that left StartTime / EndTime out (or sent them empty) gets its times now, once, so
        # every later read and every meeting mailed from it agrees (set4-03); the phone is served
        # the creation instant it always was.
        ensure_times(item)
        if self._settle_all_day(item, was_all_day=False, sent_times=True):
            request_echo(session, item)  # the phone holds the times it sent, not the dates kept
        client_uid = app_data.find("ClientUid")
        if client_uid is not None and client_uid.text:
            # Not served, never: it only lets a re-sent Add be recognised (find_by_client_uid).
            _set_prop(item, CLIENT_UID_KEY, client_uid.text)
        self._store_recurrence(session, item, app_data)
        self._store_location(session, item, app_data)
        self._store_categories(session, item, app_data)
        # From 16.0 the server owns the item's identity ([MS-ASCAL] 2.2.2.18/28/35/36/46): fill
        # what the client did not send, so a plain event carries DtStamp, UID, an organizer and
        # MeetingStatus 0 like every item Exchange serves, not just the meetings. Before 16.0 the
        # client sends its own and mails its own invitations (see server_sends_meeting_mail).
        # (And the attendee rows it sent: below 16.0 they are stored and nobody is mailed.)
        sends_mail = server_sends_meeting_mail(protocol_version)
        item.recipients.extend(self._parse_attendees(app_data))
        if finish_new_appointment(
            session, folder.mailbox, item, stamp=sends_mail, invite="send" if sends_mail else "none"
        ):
            # The device sent an appointment and now holds a meeting it did not describe: the
            # organizer, MeetingStatus 1, its own ResponseType, every attendee's status. Tell
            # it with the next Sync (the Add response carries only the UID).
            request_echo(session, item)
        return item

    #: Server-owned properties a 16.x client MUST NOT send on Change ([MS-ASCAL]); a Change that
    #: replaces everything (before 16.0, nothing ghosted) must not strip them.
    _SERVER_OWNED = (
        "eas:Calendar:UID",
        "eas:Calendar:OrganizerEmail",
        "eas:Calendar:OrganizerName",
        "eas:Calendar:MeetingStatus",
        "eas:Calendar:ResponseType",
        "eas:Calendar:AppointmentReplyTime",
        "eas:Calendar:DtStamp",
    )

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: Sequence[str] | None = None,
        *,
        protocol_version: str | None = None,
        instance_id: str | None = None,
    ) -> None:
        """Apply a Change; what it does not mention stays as it was (ghosting).

        [MS-ASCMD] 2.2.3.24: "If an element specifying a calendar property is not present in the
        client request, the calendar property will remain unchanged on the calendar item. This case
        does not apply to protocol versions 2.5, 12.0, 12.1, 14.0, and 14.1" -- and [MS-ASCAL]
        (Sync command request): "In protocol version 16.0 and 16.1, all top-level Calendar class
        elements are ghosted when they are not present." So at 16.x a partial Change (a client
        that sends only what it edited, or a full item minus an attendee list it never held) must
        not wipe the attendees, the location, the alert ...: an element is replaced when the Change
        carries it, and CLEARED by sending it empty (``<Reminder/>`` is how a 16.x client says
        "no alert", [MS-ASCAL] 2.2.2.38). An older version (2.5 .. 14.1) ghosts through the
        ``airsync:Supported`` the client declared on the priming Sync ([MS-ASCMD] 2.2.3.179): no
        element -> nothing is ghosted (an absent element is deleted), a list -> exactly the
        listed elements are replaced and the rest are kept. A 16.x client that does declare a
        Supported list gets the same rule for the elements it names.
        ``Exceptions`` is never touched by omission ([MS-ASCMD] 2.2.3.24) and ``Body`` is kept
        unless sent (R878).

        ``instance_id`` is the ``airsyncbase:InstanceId`` of the Change command: [MS-ASAIRS]
        2.2.2.25 puts it "a child element of the airsync:Change element ... in a Sync command
        request" beside the ServerId, and [MS-ASCAL] 2.2.2.20 has the client "include the
        airsyncbase:InstanceId element along with the airsync:ServerId element to change an
        exception". The Sync handler passes that one. The same element INSIDE the
        ApplicationData is accepted too (an earlier reading of the spec, and the placement the
        server itself serves an orphan instance in), so a device that uses either edits the one
        occurrence; the Change-level one wins when both are present.
        """
        # A 16.x single-occurrence edit names the occurrence by its InstanceId; its
        # ApplicationData describes ONE occurrence, so the flat replace below would overwrite the
        # recurring master -- and its recurrence -- with that single occurrence. Record an
        # exception instead.
        if not instance_id:
            instance_el = app_data.find("InstanceId")  # find() is namespace-agnostic
            instance_id = instance_el.text if instance_el is not None else None
        instance_id = occurrence_named(item, instance_id)
        if instance_id:
            self._update_occurrence(
                session, item, instance_id, app_data, protocol_version=protocol_version
            )
            return
        sixteen = version_at_least(protocol_version, "16.0")

        def replaces(tag: str) -> bool:
            """Whether ``tag``, if the Change omits it, is deleted (True) or kept (ghosted)."""
            return (not sixteen) if supported is None else tag in supported

        # At 16.x with no Supported element every element is ghosted: the flat helper reads an
        # empty list as "ghost everything" and None as "ghost nothing".
        flat_supported = supported if supported is not None else ([] if sixteen else None)
        # At 16.x the SERVER mails the attendees of a meeting its owner organizes
        # ([MS-ASCAL] 3.1.4.4). Whether a Change is worth mailing is decided by
        # comparing what the attendees can see before and after, so snapshot it now. A plain
        # appointment is snapshotted too: if the Change gives it attendees it becomes a meeting.
        # Below 16.0 the client mails them itself, so there is nothing to compare.
        mailbox = item.folder.mailbox
        organizer_meeting, before = (
            meeting_before_change(item)
            if server_sends_meeting_mail(protocol_version)
            else (False, None)
        )
        # The server-owned meeting identity the client is barred from resending: a Change that
        # replaces everything (no ghosting) would otherwise strip UID/organizer/MeetingStatus.
        preserved = {key: value for key in self._SERVER_OWNED if (value := _prop(item, key))}
        answered = {
            (r.email_address or "").strip().lower(): r.attendee_status
            for r in item.recipients
            if r.recipient_type == RecipientType.TO and r.attendee_status is not None
        }
        # Snapshot the series identity BEFORE the flat update touches it: the stored
        # recurrence pattern, its per-occurrence exceptions, and the series StartTime.
        # A mere series retitle (or any Change that resends the SAME pattern) must NOT
        # destroy stored occurrence edits — that is the S-tier "reverting across
        # devices" hole ([MS-ASCAL] per-occurrence exception model). The exceptions
        # are kept iff this Change names the same series; a genuine pattern rewrite (or a
        # moved series start, which re-keys every occurrence) renames every occurrence and
        # they are dropped. A Change that only moves where the series ENDS is the iPhone's
        # "this and all future events": the old series is cut off and the edits made before the
        # cut stay (see :meth:`_carry_exceptions`).
        stored_recurrence = _prop(item, RECURRENCE_KEY)
        stored_exceptions = _prop(item, EXCEPTIONS_KEY)
        stored_start = _prop(item, "eas:Calendar:StartTime")
        was_all_day = _prop(item, "eas:Calendar:AllDayEvent") == "1"
        self._flat.update(session, item, app_data, flat_supported)
        # An element sent EMPTY is "clear this field"; the flat bag keeps the empty text, which a
        # scalar tag must not serve back (an empty StartTime or BusyStatus is not a value).
        for tag in _SCALAR_TAGS:
            sent = app_data.find(tag)
            if sent is not None and not sent.text:
                _del_prop(item, f"eas:Calendar:{tag}")
        # Recurrence and Location live outside the flat bag. Sent -> replaced (an empty
        # Recurrence stops the series); omitted -> kept, or deleted where nothing is ghosted.
        if app_data.find("Recurrence") is not None or replaces("Recurrence"):
            _del_prop(item, RECURRENCE_KEY)
        if (
            _find_ns(app_data, NS, "Location") is not None
            or _find_ns(app_data, AIRSYNCBASE, "Location") is not None
            or replaces("Location")
        ):
            # Either spelling supersedes both stored ones (the scalar one a <16 client sends, the
            # structured one a 16.x client does); the one sent is stored again just below.
            _del_prop(item, LOCATION_KEY)
            _del_prop(item, SCALAR_LOCATION_KEY)
        session.flush()
        sent_times = app_data.find("StartTime") is not None or app_data.find("EndTime") is not None
        if self._settle_all_day(item, was_all_day=was_all_day, sent_times=sent_times):
            request_echo(session, item)
        self._store_recurrence(session, item, app_data, stored_recurrence)
        if stored_exceptions is not None:
            inbound_start = app_data.find("StartTime")
            self._carry_exceptions(
                item,
                stored_recurrence,
                stored_exceptions,
                stored_start,
                # what the Change's start is once stored (an all-day start is its date)
                _prop(item, "eas:Calendar:StartTime")
                if inbound_start is not None and inbound_start.text
                else None,
            )
        self._store_location(session, item, app_data)
        self._store_categories(session, item, app_data)
        for key, value in preserved.items():
            if _prop(item, key) is None:
                _set_prop(item, key, value)
        # What each attendee answered is the SERVER's to say (iMIP REPLYs set it; a 16.x client
        # MUST NOT send AttendeeStatus, [MS-ASCAL] 2.2.2.5), so the item the client sends must
        # not wipe it: an attendee who stays on the list keeps the stored answer. (Whether the
        # answers still stand is decided below, once the Change is known to be mailed:
        # notify_meeting_change sends everyone back to "not responded" when the Change MOVES the
        # meeting, and starts a newly added attendee unanswered.)
        if app_data.find("Attendees") is not None or replaces("Attendees"):
            attendees = self._parse_attendees(app_data)
            for attendee in attendees:
                kept = answered.get((attendee.email_address or "").strip().lower())
                if kept is not None:
                    attendee.attendee_status = kept
            item.recipients[:] = attendees
        session.flush()
        if before is not None:
            # What the device holds after ITS Change, to tell below whether the server then did
            # more to the item than the device asked for (answers reset, meeting identity taken).
            held = self.serialize(item, [])
            tell_attendees_of_change(session, mailbox, item, organizer_meeting, before)
            if self.serialize(item, []) != held:
                request_echo(session, item)

    @staticmethod
    def _settle_all_day(item: Item, *, was_all_day: bool, sent_times: bool) -> bool:
        """Keep an all-day item's stored times DATES, whatever a client wrote (X-01).

        [MS-ASCAL] 2.2.2.1: at 16.x an all-day event's StartTime and EndTime have "no time
        component", and no TimeZone is sent: those are the dates, stored as they are. A client that
        sends a time of day all the same (an older shape: local-midnight instants, with or
        without the TimeZone it names) is read for the day it means -- in the zone it gave
        (kept as the item's zone) or, with none, the nearest midnight
        (:func:`~pyexchangeserver.content.allday.floating_span`). A timed event MADE all-day by a
        Change that sends no times takes the days it touched, and an all-day event made timed
        without new times keeps midnight-to-midnight in its zone (what EWS shows for it).

        Returns whether the stored times differ from what the client sent: it holds its own
        spelling until told (:func:`~pyexchangeserver.eas.echo.request_echo`).
        """
        start_key, end_key = "eas:Calendar:StartTime", "eas:Calendar:EndTime"
        now = _prop(item, "eas:Calendar:AllDayEvent") == "1"
        if not now and not was_all_day:
            return False
        start, end = _prop(item, start_key), _prop(item, end_key)
        if not start:
            return False
        zone = anchor_zone(item)
        if now and not was_all_day and not sent_times:
            first, last = allday.covering_span(start, end or start, zone)
        elif now:
            first, last = allday.floating_span(start, end or "", zone)
        elif was_all_day and not sent_times:
            first, last = allday.to_instants(*allday.floating_span(start, end or start, zone), zone)
        else:
            return False
        if (first, last) == (start, end):
            return False
        _set_prop(item, start_key, first)
        _set_prop(item, end_key, last)
        return True

    @staticmethod
    def _carry_exceptions(
        item: Item,
        stored_recurrence: str | None,
        stored_exceptions: str,
        stored_start: str | None,
        inbound_start: str | None,
    ) -> None:
        """Decide what the Change leaves of the series' stored per-occurrence exceptions.

        The same series (the pattern unchanged, the start unmoved): all of them stay. A rewritten
        pattern, or a moved start, renames every occurrence: none do. A Change that only moves
        where the series ENDS (a new ``Until`` or ``Occurrences``) is what iOS sends to the old
        series for "this and all future events": the occurrences edited before the cut keep their
        edits and the ones the new end leaves outside the series go -- stored, and so served. (The
        iMIP merges keep the strict reading: an organizer's REQUEST is the whole series, restated.)
        """
        carried = carry_exceptions(
            stored_recurrence,
            _prop(item, RECURRENCE_KEY),
            stored_start,
            inbound_start,
            stored_exceptions,
            span_start=_prop(item, "eas:Calendar:StartTime"),
            tz_blob=_prop(item, "eas:Calendar:Timezone"),
            all_day=_prop(item, "eas:Calendar:AllDayEvent") == "1",
        )
        if carried is KEEP:
            return
        if carried is None:
            _del_prop(item, EXCEPTIONS_KEY)
        else:
            _set_prop(item, EXCEPTIONS_KEY, carried)

    def delete(
        self,
        session: Session,
        item: Item,
        *,
        deleted_items: Folder | None,
        hard: bool,
        protocol_version: str | None = None,
    ) -> None:
        """Sync Delete of a calendar item: an organizer meeting is CANCELled first, then it goes.

        Mirrors EWS DeleteItem ([MS-OXWSMTGS] 3.1.4.3): the iMIP CANCEL goes to the
        attendees while the item and its recipients still exist, and the item is stamped
        cancelled (MeetingStatus 5) so a soft-deleted meeting sits in Deleted Items as
        cancelled. A meeting already cancelled, an attendee's copy and a plain appointment
        send nothing -- and neither does a meeting that is already OVER (a one-off whose EndTime
        has passed, a series with a definite end whose last occurrence has): deleting last
        week's meeting from the phone is housekeeping, not news to the attendees. (EWS
        DeleteItem leaves that choice to the client, via SendMeetingCancellations.) Below 16.0
        the client sends its own cancellations. Then the item moves to ``deleted_items`` with a
        new ServerId (removed for good from that folder itself), or is removed when ``hard``
        or when there is no such folder (:func:`..appointments.delete_appointment`).
        """
        appointments.delete_appointment(
            session,
            item.folder.mailbox,
            item,
            cancel=server_sends_meeting_mail(protocol_version),
            unless_ended=True,
            deleted_items=deleted_items,
            hard=hard,
            trash_scope="folder",
        )

    # --- occurrence exceptions (16.x Change/Delete + InstanceId) ------------- #

    def _update_occurrence(
        self,
        session: Session,
        item: Item,
        instance_id: str,
        app_data: Element,
        *,
        protocol_version: str | None = None,
    ) -> None:
        """Record a single-occurrence Change as an exception on the master.

        The master's scalars, recurrence, and attendees stay untouched; the
        occurrence's changed scalar fields — plus a per-occurrence
        ``airsyncbase:Body`` and ``calendar:Attendees`` when the Change carries
        them — are stored per-InstanceId under ``EXCEPTIONS_KEY`` and serialize
        back down as the 16.x per-occurrence ``Exceptions`` stream
        (:meth:`_serialize_exceptions`). The change_number bump still re-syncs
        the item.
        """
        instance_id = _canon_instance_id(instance_id)
        exceptions = _load_exceptions(item)
        edits: dict[str, object] = {}
        for tag in ("Subject", *_SCALAR_TAGS):
            if tag == "ResponseType":
                continue  # server-owned ([MS-ASCAL] 2.2.2.40): MeetingResponse writes it, not Sync
            child = app_data.find(tag)
            if child is not None:
                edits[tag] = child.text or ""
        # "Location" is captured explicitly: it is no longer a flat scalar tag (see
        # _SCALAR_TAGS). A 16.x client sends the STRUCTURED airsyncbase:Location, whose text
        # is its DisplayName child (the element itself has none); a <16 client sends the
        # scalar calendar:Location. Either lands in the exception as plain text.
        structured = _find_ns(app_data, AIRSYNCBASE, "Location")
        scalar = _find_ns(app_data, NS, "Location")
        if structured is not None:
            name = structured.find("DisplayName")
            if name is not None and name.text:
                edits["Location"] = name.text
            elif not structured.children:
                edits["Location"] = ""  # an empty tag: the occurrence's location is deleted
            # else: a location the exception has no display name for (a street alone, say) is not
            # a deleted one; it is left as it was
        elif scalar is not None:
            edits["Location"] = scalar.text or ""
        # airsyncbase:Body: mirror the read shape in flat.py's _parse (Data text
        # + Type int child); only overwritten when the Change carries a Body.
        body_el = app_data.find("Body")
        if body_el is not None:
            data_el = body_el.find("Data")
            type_el = body_el.find("Type")
            edits["Body"] = {
                "Data": data_el.text if data_el is not None and data_el.text else "",
                "Type": parse_int(type_el.text, default=1) if type_el is not None else 1,
            }
        # calendar:Attendees: mirror _parse_attendees' per-child read shape,
        # but as plain JSON-able dicts (this is occurrence data, not the item's
        # Recipient rows); only overwritten when the Change carries Attendees.
        attendees_el = app_data.find("Attendees")
        if attendees_el is not None:
            attendee_rows: list[dict[str, str | int | None]] = []
            for att in attendees_el.children:
                if att.tag != "Attendee":
                    continue
                email = att.find("Email")
                name = att.find("Name")
                status = att.find("AttendeeStatus")
                atype = att.find("AttendeeType")
                attendee_rows.append(
                    {
                        "Email": email.text if email is not None and email.text else "",
                        "Name": name.text if name is not None and name.text else "",
                        "AttendeeStatus": parse_int(status.text) if status is not None else None,
                        "AttendeeType": parse_int(atype.text) if atype is not None else None,
                    }
                )
            edits["Attendees"] = attendee_rows

        def settle(entry: dict[str, object]) -> None:
            if self._settle_entry_times(item, entry):
                request_echo(session, item)

        # (an edit with nothing in it still stores the record and bumps the change number)
        written = appointments.write_occurrence_edit(
            session,
            item,
            instance_id,
            edits,
            exceptions=exceptions,
            duration=None,
            resurrect=True,
            write_when_empty=True,
            settle=settle,
        )
        assert written is not None
        # An organizer's recurring meeting tells its attendees about the one occurrence
        # (REQUEST with RECURRENCE-ID) when the edit changed something they can see.
        if server_sends_meeting_mail(protocol_version):
            held = self.serialize(item, [])
            appointments.notify_occurrence_edit(session, item.folder.mailbox, item, written)
            if self.serialize(item, []) != held:
                request_echo(session, item)  # the moved occurrence's answers went back to 5

    @staticmethod
    def _settle_entry_times(item: Item, entry: dict[str, object]) -> bool:
        """An exception of an ALL-DAY series keeps dates too ([MS-ASCAL] 2.2.2.1: the exception's
        AllDayEvent matches the master's): a time of day a client sends with it is read for the day
        it means, in the series' zone."""
        flag = entry.get("AllDayEvent")
        if (
            flag if isinstance(flag, str) and flag else _prop(item, "eas:Calendar:AllDayEvent")
        ) != "1":
            return False
        zone = anchor_zone(item)
        changed = False
        for tag in ("StartTime", "EndTime"):
            value = entry.get(tag)
            if isinstance(value, str) and value and not allday.is_floating(value):
                day = allday.day_of_instant(value, zone)
                if day is not None:
                    entry[tag] = allday.floating_of(day)
                    changed = True
        return changed

    def delete_occurrence(
        self,
        session: Session,
        item: Item,
        instance_id: str,
        *,
        protocol_version: str | None = None,
    ) -> None:
        """Record a single-occurrence Delete as a Deleted exception (master kept).

        On an organizer's recurring meeting the attendees get a CANCEL for just that
        occurrence (RECURRENCE-ID); the series itself stays. An occurrence that is already over
        is deleted quietly -- there is nothing to tell anyone about last week's meeting.
        """
        appointments.delete_occurrence(
            session,
            item.folder.mailbox,
            item,
            _canon_instance_id(instance_id),
            exceptions=_load_exceptions(item),
            notify=server_sends_meeting_mail(protocol_version),
        )

    def respond_to_occurrence(
        self, session: Session, item: Item, instance_id: str, response_type: int
    ) -> tuple[str, dict[str, object]] | None:
        """Record the user's answer to ONE occurrence of a recurring meeting ([MS-ASCMD] 2.2.1.11).

        An accept / tentative stores the answer on that occurrence's exception
        (``ResponseType``, and ``BusyStatus`` Busy / Tentative) and leaves the series' own answer
        alone; a decline removes the occurrence from the calendar, as a Deleted exception, the way
        Exchange does. Returns the canonical InstanceId and the entry as it stood BEFORE (so the
        REPLY can carry an edited occurrence's own times), or None when the occurrence is already
        deleted -- there is nothing to answer.
        """
        return record_occurrence_response(session, item, instance_id, response_type)

    def _serialize_exceptions(self, item: Item) -> Element | None:
        """Emit the 16.x ``calendar:Exceptions`` stream for a recurring master.

        One ``calendar:Exception`` per stored entry, sorted by canonical
        InstanceId for determinism. A removed occurrence emits
        ``calendar:Deleted`` "1"; every exception carries
        ``airsyncbase:InstanceId`` in the dotted-ISO form the device sent (the
        occurrence's ORIGINAL start). Only the ``_EXCEPTION_SCALARS`` whitelist,
        the structured ``airsyncbase:Location``, and (per B3.5) a captured
        ``airsyncbase:Body`` / ``calendar:Attendees`` are serialized — other
        stored keys stay in storage, since an invalid child can wedge a device
        in a sync loop. At 16.x the scalar ``calendar:Location`` stays null
        (R2135001), so an occurrence's Location rides as an
        ``airsyncbase:Location`` with a ``DisplayName`` child, mirroring
        :meth:`_serialize_location`. Never raises: :func:`_load_exceptions`
        absorbs a corrupt JSON row (warning, not raise), the InstanceId helper
        passes any garbage key through verbatim, and
        :func:`_serialize_exception_body` / :func:`_serialize_exception_attendees`
        tolerate a non-dict/non-list entry value — this runs on EVERY Calendar
        Sync fetch. [MS-ASCAL] 2.2.2.20.
        """
        exceptions = _load_exceptions(item)
        if not exceptions:
            return None
        container = Element(NS, "Exceptions")
        for key in sorted(exceptions):
            entry = exceptions[key]
            exc = container.add(Element(NS, "Exception"))
            if isinstance(entry, dict) and entry.get("Deleted"):
                exc.add(Element(NS, "Deleted", text="1"))
            exc.add(Element(AIRSYNCBASE, "InstanceId", text=_instance_id_to_dotted(key)))
            if not isinstance(entry, dict):
                continue
            for tag in _EXCEPTION_SCALARS:
                value = entry.get(tag)
                if value is not None:
                    exc.add(Element(NS, tag, text=str(value)))
            location = entry.get("Location")
            if location is not None and isinstance(location, str):
                # A non-empty location rides as the structured Location; an empty one is the
                # occurrence's location DELETED, sent as an empty element so the phone does not go
                # on inheriting the series' ([MS-ASCAL] 3.2.5.3.2: "the server MUST send an empty
                # tag for this element").
                loc = exc.add(Element(AIRSYNCBASE, "Location"))
                if location:
                    loc.add(Element(AIRSYNCBASE, "DisplayName", text=location))
            body_element = _serialize_exception_body(entry.get("Body"))
            if body_element is not None:
                exc.add(body_element)
            attendees_element = _serialize_exception_attendees(entry.get("Attendees"))
            if attendees_element is not None:
                exc.add(attendees_element)
        return container

    # --- recurrence --------------------------------------------------------- #

    def _store_recurrence(
        self, session: Session, item: Item, app_data: Element, replaced: str | None = None
    ) -> None:
        """Persist the pattern a device sent. A ``Recurrence`` with no children at all is the
        empty-element form of "clear this field" (the event stops repeating), not a daily one.
        ``replaced`` is the series' pattern before this Change (its JSON)."""
        rec_el = app_data.find("Recurrence")
        if rec_el is None:
            return
        if not rec_el.children:
            _del_prop(item, RECURRENCE_KEY)
        else:
            recurrence = parse_recurrence(rec_el)
            if recurrence.occurrences is not None and recurrence.until is not None:
                # [MS-ASCAL] 3.2.5.3: "If both the Occurrences and Until elements are included in a
                # Sync command request, the server MUST respect the value of the Occurrences
                # element and ignore the value of the Until element."
                recurrence.until = None
            if recurrence.first_day_of_week is None:
                recurrence = in_the_weeks_of(recurrence, replaced)
            _set_prop(item, RECURRENCE_KEY, recurrence.to_json())
        session.flush()

    # --- location / times --------------------------------------------------- #

    def _store_location(self, session: Session, item: Item, app_data: Element) -> None:
        """Persist Location from an Add/Change.

        The scalar calendar:Location and the structured airsyncbase:Location
        share the tag "Location" but differ by namespace, so match on both. A
        16.x client sends the structured form (its sub-fields persist as JSON);
        a <16 client / our scalar tests send the scalar form.
        """
        scalar = _find_ns(app_data, NS, "Location")
        if scalar is not None:
            _set_prop(item, SCALAR_LOCATION_KEY, scalar.text or "")
        structured = _find_ns(app_data, AIRSYNCBASE, "Location")
        if structured is not None:
            fields = {
                tag: child.text
                for tag in _LOCATION_FIELDS
                if (child := structured.find(tag)) is not None and child.text
            }
            _set_prop(item, LOCATION_KEY, json.dumps(fields))
        session.flush()

    def _store_categories(self, session: Session, item: Item, app_data: Element) -> None:
        """Store the item's ``Categories`` container (replace; empty clears); absent keeps."""
        container = app_data.find("Categories")
        if container is None:
            return
        names = [child.text or "" for child in container.children if child.tag == "Category"]
        if names:
            _set_prop(item, CATEGORIES_KEY, json.dumps(names))
        else:
            _del_prop(item, CATEGORIES_KEY)
        session.flush()

    def _serialize_location(self, item: Item) -> Element:
        """Always emit the structured airsyncbase:Location (16.0/16.1).

        [MS-ASCAL] 2.2.2.19 replaces the scalar calendar:Location with the
        structured airsyncbase:Location at 16.0+, and Exchange emits the
        container for every calendar item. The conformance client dereferences
        ``Calendar.Location1`` without a null guard (MS-ASCAL CaptureCode
        ~1804, R2135001), so an omitted element NREs even for a location-less
        item — hence emit it even when empty (schema-legal: every sub-element is
        optional). A scalar calendar:Location (from <16 clients / scalar tests)
        maps onto DisplayName. The scalar element itself is NOT emitted at 16.x,
        so calendar:Location stays null as R2135001 requires.
        """
        element = Element(AIRSYNCBASE, "Location")
        raw = _prop(item, LOCATION_KEY)
        fields: dict[str, str] = json.loads(raw) if raw else {}
        if "DisplayName" not in fields:
            scalar = _prop(item, SCALAR_LOCATION_KEY)
            if scalar:
                fields["DisplayName"] = scalar
        for tag in _LOCATION_FIELDS:
            value = fields.get(tag)
            if value:
                element.add(Element(AIRSYNCBASE, tag, text=value))
        return element

    def _ensure_times(self, item: Item, app: Element) -> None:
        """Guarantee top-level StartTime and EndTime elements.

        [MS-ASCAL] 2.2.2.18: the EndTime element MUST be present in a Sync
        response, even for an all-day or time-less item (MS-ASCAL_R235, an
        unconditional presence check); StartTime pairs with it. An Add stores the times a client
        leaves out (:func:`..meetings.ensure_times`), so this only meets an item written before
        that, or one a Change cleared: it is served what the row stands for --
        :func:`..meetings.stored_times`, the other end or the creation instant, the same value
        every other reader derives. Values the client did send pass through untouched.
        """
        start = app.find("StartTime")
        end = app.find("EndTime")
        if start is not None and start.text and end is not None and end.text:
            return
        first, last = stored_times(item)
        start_val = start.text if (start is not None and start.text) else first
        if start is None:
            app.add(Element(NS, "StartTime", text=start_val))
        elif not start.text:
            start.text = start_val
        end_val = end.text if (end is not None and end.text) else last
        if end is None:
            app.add(Element(NS, "EndTime", text=end_val))
        elif not end.text:
            end.text = end_val

    # --- attendees / meetings ---------------------------------------------- #

    def _parse_attendees(self, app_data: Element) -> list[Recipient]:
        attendees_el = app_data.find("Attendees")
        if attendees_el is None:
            return []
        result: list[Recipient] = []
        for att in attendees_el.children:
            if att.tag != "Attendee":
                continue
            email = att.find("Email")
            name = att.find("Name")
            status = att.find("AttendeeStatus")
            atype = att.find("AttendeeType")
            result.append(
                Recipient(
                    recipient_type=RecipientType.TO,
                    email_address=email.text if email is not None and email.text else "",
                    display_name=name.text if name is not None and name.text else "",
                    attendee_status=parse_int(status.text) if status is not None else None,
                    attendee_type=parse_int(atype.text) if atype is not None else None,
                )
            )
        return result

    def _serialize_attendees(self, item: Item) -> Element | None:
        attendees = [r for r in item.recipients if r.recipient_type == RecipientType.TO]
        if not attendees:
            return None
        element = Element(NS, "Attendees")
        for recipient in attendees:
            node = element.add(Element(NS, "Attendee"))
            node.add(Element(NS, "Email", text=recipient.email_address))
            # [MS-ASCAL] 2.2.2.30: the Name is required; an attendee with no display name is
            # served by their address, as Exchange does, not as an empty element.
            node.add(Element(NS, "Name", text=recipient.display_name or recipient.email_address))
            status = served_attendee_status(item, recipient)
            if status is not None:
                node.add(Element(NS, "AttendeeStatus", text=str(status)))
            if recipient.attendee_type is not None:
                node.add(Element(NS, "AttendeeType", text=str(recipient.attendee_type)))
        return element


CALENDAR = CalendarClass()
