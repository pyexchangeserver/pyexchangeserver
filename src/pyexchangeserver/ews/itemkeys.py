"""What an item's property is worth when FindItem orders, groups or restricts by it
([MS-OXWSSRCH] 3.1.4.2).

``m:SortOrder`` names the properties a result is ordered by, ``m:GroupBy`` the one it is grouped on
and the one the groups are ordered by. Both need a VALUE per item that sorts the way Exchange sorts
the property -- an importance by its level (Low < Normal < High, not "High" < "Low"), a time by the
instant, a count as a number, text without regard to case -- so this module maps a FieldURI to a
function from an item to that value, and says so when it cannot: a property that has no single
scalar value to order by (the attachments, the headers, a list) is
``ErrorUnsupportedPathForSortGroup`` ([MS-OXWSCDATA]: "the property path cannot be used for sorting
or grouping operations"), never a silent skip that returns a plausible page in the wrong order.

A restriction ([MS-OXWSSRCH] 2.2.3) reads the same values -- through :func:`query_reader_for` --
plus a few that only a test can use (the body's text, a message's From as name AND address, the
categories as a list) and the named levels (an Importance compared with the constant "High").

The values come from the same stored data the item is served from -- the columns, the recipient
rows, and the property bag through the ordered field tables of :mod:`.fieldmaps` -- so an order
agrees with what the client is shown.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from xml.etree.ElementTree import Element

from ..compose import message_importance, message_sensitivity, served_mime, served_size
from ..content.conversation import thread_topic
from ..eas.dataclasses.calendar import RECURRENCE_KEY
from ..meetings import CANCELLED_BIT, MEETING_BIT, location_text, meeting_status
from ..store import Item, RecipientType
from . import fieldmaps
from .computed_properties import is_message_flags_uri
from .extended_property import ExtendedFieldURI, parse_field_uri, store_key
from .fielduris import known_item_field_uri
from .folder_restriction import OpaqueId, Ranked, Texts, Value
from .folders import encode_folder_id
from .items import encode_item_id
from .serializers import (
    body_text,
    categories_of,
    display_list,
    header_lines,
    is_draft,
    is_message_class,
    item_subject,
    message_flags,
    serve_instants,
)
from .soap import first_child, local_name

Getter = Callable[[Item], Value]

#: ResponseCodeType ([MS-OXWSCDATA]): the path names a property no order can be built on.
UNSUPPORTED_PATH = "ErrorUnsupportedPathForSortGroup"
#: ... and the path is no property at all (not in the schema's FieldURI enumeration).
SCHEMA_VALIDATION = "ErrorSchemaValidation"


class PathError(Exception):
    """A path that cannot order or group a result; ``code`` is the ResponseCodeType to answer."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _sort_text(value: Value) -> object:
    return value.casefold() if isinstance(value, str) else value


def comparable(value: Value) -> tuple[bool, object]:
    """A key that orders values of one property (an absent one before any present one, text without
    regard to case) and never compares two different kinds."""
    return (value is not None, _sort_text(value) if value is not None else "")


def group_index(value: Value) -> str:
    """The ``t:GroupIndex`` text of a value: what the group is called."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def group_identity(value: Value) -> object:
    """What makes two values the same group: text ignoring case, anything else as it is."""
    return _sort_text(value)


# --------------------------------------------------------------------------- #
# Item-level properties (columns, recipients, flags)
# --------------------------------------------------------------------------- #

_IMPORTANCE = {"Low": 0, "Normal": 1, "High": 2}
_SENSITIVITY = {"Normal": 0, "Personal": 1, "Private": 2, "Confidential": 3}
_TASK_IMPORTANCE_KEY = "eas:Tasks:Importance"
_STORED_SENSITIVITY = (
    ("IPM.Appointment", "eas:Calendar:Sensitivity"),
    ("IPM.Task", "eas:Tasks:Sensitivity"),
)


def _bag(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _digit(stored: str | None, default: int, high: int) -> int:
    return (
        int(stored) if stored is not None and stored.isdigit() and int(stored) <= high else default
    )


def _importance(item: Item) -> int:
    if is_message_class(item.message_class):
        return _IMPORTANCE.get(message_importance(item), 1)
    return _digit(_bag(item, _TASK_IMPORTANCE_KEY), 1, 2)


def _sensitivity(item: Item) -> int:
    if is_message_class(item.message_class):
        return _SENSITIVITY.get(message_sensitivity(item), 0)
    for prefix, key in _STORED_SENSITIVITY:
        if item.message_class == prefix or item.message_class.startswith(prefix + "."):
            return _digit(_bag(item, key), 0, 3)
    return 0


def _person(item: Item, kinds: tuple[RecipientType, ...]) -> str:
    """The name (else the address) of the first recipient row of the first kind that has one."""
    for kind in kinds:
        for row in item.recipients:
            if row.recipient_type == kind:
                return row.display_name or row.email_address
    return ""


_ITEM_KEYS: dict[str, Getter] = {
    "item:DateTimeReceived": lambda item: item.date_received,
    "item:DateTimeSent": lambda item: item.date_sent,
    "item:DateTimeCreated": lambda item: item.created_at,
    "item:LastModifiedTime": lambda item: item.updated_at,
    "item:Subject": item_subject,
    "item:Size": served_size,
    "item:ItemClass": lambda item: item.message_class,
    "item:HasAttachments": lambda item: bool(item.attachments),
    "item:IsAssociated": lambda item: item.is_associated,
    "item:IsDraft": is_draft,
    "item:DisplayTo": lambda item: display_list(item, RecipientType.TO),
    "item:DisplayCc": lambda item: display_list(item, RecipientType.CC),
    "message:IsRead": lambda item: item.is_read,
    "message:From": lambda item: _person(item, (RecipientType.ORIG,)),
    "message:Sender": lambda item: _person(item, (RecipientType.SENDER, RecipientType.ORIG)),
    # What the To / Cc columns of a mail list show are the DisplayTo / DisplayCc strings.
    "message:ToRecipients": lambda item: display_list(item, RecipientType.TO),
    "message:CcRecipients": lambda item: display_list(item, RecipientType.CC),
    "message:InternetMessageId": lambda item: item.internet_message_id,
    "message:ConversationTopic": lambda item: thread_topic(item.subject),
}


# --------------------------------------------------------------------------- #
# The class fields the property bag holds (Contact / Task / CalendarItem)
# --------------------------------------------------------------------------- #

#: Numbers, booleans and ordered names among the FieldMap fields; every other one is text (or an
#: ISO instant, which orders as text).
_INTEGER_FIELDS = frozenset(
    {"ActualWork", "TotalWork", "PercentComplete", "ReminderMinutesBeforeStart"}
)
_BOOLEAN_FIELDS = frozenset({"ReminderIsSet", "IsComplete", "IsAllDayEvent"})
_RANKED_FIELDS = {
    "Importance": _IMPORTANCE,
    "Status": {
        "NotStarted": 0,
        "InProgress": 1,
        "Completed": 2,
        "WaitingOnOthers": 3,
        "Deferred": 4,
    },
    "LegacyFreeBusyStatus": {
        "Free": 0,
        "Tentative": 1,
        "Busy": 2,
        "OOF": 3,
        "WorkingElsewhere": 4,
        "NoData": 5,
    },
}
#: The calendar field maps' URIs are prefixed ``calendar:``, the task ones ``task:``, the contact
#: ones ``contacts:`` ([MS-OXWSCDATA] UnindexedFieldURIType).
_FIELD_TABLES: tuple[tuple[str, tuple[fieldmaps.FieldMap, ...]], ...] = (
    ("calendar", fieldmaps.CALENDAR_FIELDS),
    ("task", fieldmaps.TASK_FIELDS),
    (
        "contacts",
        fieldmaps.CONTACT_FIELDS_HEAD
        + fieldmaps.CONTACT_FIELDS_BEFORE_CHILDREN
        + fieldmaps.CONTACT_FIELDS_BEFORE_IM
        + fieldmaps.CONTACT_FIELDS_AFTER_IM
        + fieldmaps.CONTACT_FIELDS_TAIL,
    ),
)
#: ItemType fields the task and appointment tables carry under the ``item:`` prefix.
_ITEM_PREFIXED = frozenset({"ReminderIsSet", "ReminderMinutesBeforeStart", "ReminderDueBy"})


def _bag_values(item: Item) -> dict[str, str | None]:
    """The item's property bag with the effective values the read side adds (the contact names,
    the task completion state, the one location) -- what :mod:`.serializers` serves from."""
    values: dict[str, str | None] = {p.prop_key: p.value_text for p in item.properties}
    if item.message_class.startswith("IPM.Contact"):
        values.update(fieldmaps.effective_contact_names(values))
    elif item.message_class.startswith("IPM.Task"):
        values.update(fieldmaps.effective_task_completion(values))
    elif item.message_class.startswith(("IPM.Appointment", "IPM.Schedule.Meeting")):
        # (a meeting request / response carries the calendar values it stashed, the location too)
        values[fieldmaps.CALENDAR_EFF_LOCATION_KEY] = location_text(item)
        if item.message_class.startswith("IPM.Appointment"):
            serve_instants(values)  # an all-day event is ordered and restricted by its instants
    return values


def _field_getter(field_map: fieldmaps.FieldMap) -> Getter:
    name = field_map.field

    def get(item: Item) -> Value:
        values = _bag_values(item)
        raw = next((value for key in field_map.keys if (value := values.get(key))), None)
        if raw is None:
            raw = field_map.default
        if raw is None:
            return None
        text = field_map.transform(raw) if field_map.transform is not None else raw
        if text is None:
            return None
        if name in _RANKED_FIELDS:
            return _RANKED_FIELDS[name].get(text)
        if name in _INTEGER_FIELDS:
            try:
                return int(text)
            except ValueError:
                return None
        if name in _BOOLEAN_FIELDS:
            return text == "true"
        return text

    return get


def _first_present(getters: list[Getter]) -> Getter:
    """The value of the first of several same-named class fields that the item has one for (a
    task's and an appointment's ReminderIsSet are both ``item:ReminderIsSet``)."""

    def get(item: Item) -> Value:
        for getter in getters:
            value = getter(item)
            if value is not None:
                return value
        return None

    return get


def _build_field_keys() -> dict[str, Getter]:
    getters: dict[str, list[Getter]] = {}
    for family, table in _FIELD_TABLES:
        for field_map in table:
            if field_map.array or field_map.field == "Importance":
                continue  # a list has no single value to order by; Importance is item:Importance
            prefix = "item" if field_map.field in _ITEM_PREFIXED else family
            getters.setdefault(f"{prefix}:{field_map.field}", []).append(_field_getter(field_map))
    return {uri: _first_present(found) for uri, found in getters.items()}


_FIELD_KEYS = _build_field_keys()


# --------------------------------------------------------------------------- #
# What a property is worth: ordering, grouping, restricting
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Key:
    """How one property reads: ``get`` orders and groups (None: no single scalar value to order
    by), ``query`` is what a restriction compares (default: ``get``), ``names`` the levels a
    restriction constant may name, ``at`` the value on one occurrence of a series (a calendar
    view's row)."""

    get: Getter | None
    query: Getter | None = None
    names: Mapping[str, int] | None = None
    at: Callable[[Item, datetime, datetime], Value] | None = None


def _ranked(names: Mapping[str, int], get: Getter) -> Key:
    def query(item: Item) -> Value:
        value = get(item)
        return (
            Ranked(value, names)
            if isinstance(value, int) and not isinstance(value, bool)
            else value
        )

    return Key(get, query, names)


def _emails_and_names(item: Item, kinds: tuple[RecipientType, ...]) -> Texts:
    return Texts(
        text
        for kind in kinds
        for row in item.recipients
        if row.recipient_type == kind
        for text in (row.display_name, row.email_address)
        if text
    )


def _categories(item: Item) -> Value:
    names = categories_of(item)
    return Texts(names) if names else None


def _header_values(item: Item, header: str) -> Value:
    raw = served_mime(item) if is_message_class(item.message_class) else None
    values = [v for n, v in header_lines(raw) if n.lower() == header.lower()] if raw else []
    return Texts(values) if values else None


def _is_recurring(item: Item) -> Value:
    return (
        bool(_bag(item, RECURRENCE_KEY))
        if item.message_class.startswith("IPM.Appointment")
        else None
    )


def _meeting_bit(bit: int) -> Getter:
    def get(item: Item) -> Value:
        if not item.message_class.startswith("IPM.Appointment"):
            return None
        return bool(meeting_status(item) & bit)

    return get


_QUERY_ONLY: dict[str, Key] = {
    "item:Body": Key(None, body_text),
    "item:Categories": Key(None, _categories),
    "item:ParentFolderId": Key(
        None,
        lambda item: (
            OpaqueId(encode_folder_id(item.mailbox_id, item.folder.fid))
            if item.folder is not None
            else None
        ),
    ),
    "item:ItemId": Key(None, lambda item: OpaqueId(encode_item_id(item.mailbox_id, item.mid))),
    "message:From": Key(
        _ITEM_KEYS["message:From"],
        lambda item: _emails_and_names(item, (RecipientType.ORIG,)) or None,
    ),
    "message:Sender": Key(
        _ITEM_KEYS["message:Sender"],
        lambda item: _emails_and_names(item, (RecipientType.SENDER, RecipientType.ORIG)) or None,
    ),
    "message:ToRecipients": Key(
        _ITEM_KEYS["message:ToRecipients"],
        lambda item: _emails_and_names(item, (RecipientType.TO,)) or None,
    ),
    "message:CcRecipients": Key(
        _ITEM_KEYS["message:CcRecipients"],
        lambda item: _emails_and_names(item, (RecipientType.CC,)) or None,
    ),
    "message:BccRecipients": Key(
        None, lambda item: _emails_and_names(item, (RecipientType.BCC,)) or None
    ),
    "calendar:IsRecurring": Key(_is_recurring),
    "calendar:IsMeeting": Key(_meeting_bit(MEETING_BIT)),
    "calendar:IsCancelled": Key(_meeting_bit(CANCELLED_BIT)),
}


def _contact_name(item: Item) -> str:
    """A contact's display key -- the stored FileAs, else the one its name parts give, else the
    subject (a distribution list's name lives there)."""
    values = _bag_values(item)
    return (
        values.get(fieldmaps.CONTACT_FIELDS_HEAD[0].keys[0])
        or values.get(fieldmaps.CONTACT_EFF_FILE_AS_KEY)
        or item.subject
        or ""
    )


def _occurrence_start(item: Item, start: datetime, end: datetime) -> Value:
    return start


def _occurrence_end(item: Item, start: datetime, end: datetime) -> Value:
    return end


def _build_keys() -> dict[str, Key]:
    keys: dict[str, Key] = {uri: Key(get) for uri, get in _FIELD_KEYS.items()}
    keys.update({uri: Key(get) for uri, get in _ITEM_KEYS.items()})
    keys["contacts:FileAs"] = Key(_contact_name)
    # Ordered by the display key (the address-book order), tested against the name it reads with.
    keys["contacts:DisplayName"] = Key(
        _contact_name,
        lambda item: fieldmaps.contact_display_name(_bag_values(item)) or item.subject or None,
    )
    # The named levels: a restriction says "High", the order is the level.
    keys["item:Importance"] = _ranked(_IMPORTANCE, _importance)
    keys["item:Sensitivity"] = _ranked(_SENSITIVITY, _sensitivity)
    for family, table in _FIELD_TABLES:
        for field_map in table:
            names = _RANKED_FIELDS.get(field_map.field)
            uri = f"{family}:{field_map.field}"
            if names is not None and uri in keys and field_map.field != "Importance":
                keys[uri] = _ranked(names, _FIELD_KEYS[uri])
    keys.update(_QUERY_ONLY)
    for uri, at in (("calendar:Start", _occurrence_start), ("calendar:End", _occurrence_end)):
        keys[uri] = Key(keys[uri].get, keys[uri].query, keys[uri].names, at)
    return keys


_KEYS: dict[str, Key] = _build_keys()


# --------------------------------------------------------------------------- #
# Stored extended properties
# --------------------------------------------------------------------------- #

_INTEGER_TYPES = frozenset({"Integer", "Long", "Short", "Byte"})
_FLOAT_TYPES = frozenset({"Double", "Float", "Currency"})


def _extended_getter(uri: ExtendedFieldURI) -> Getter:
    if is_message_flags_uri(uri):  # PidTagMessageFlags is computed, never a stored row
        return message_flags
    key = store_key(uri)
    kind = uri.property_type or "String"

    def get(item: Item) -> Value:
        stored = _bag(item, key)
        if stored is None:
            return None
        try:
            if kind in _INTEGER_TYPES:
                return int(stored)
            if kind in _FLOAT_TYPES:
                return float(stored)
        except ValueError:
            return None
        if kind == "Boolean":
            return stored.strip().lower() in ("true", "1")
        return stored

    return get


# --------------------------------------------------------------------------- #
# A path element -> its reader
# --------------------------------------------------------------------------- #

#: ResponseCodeType: the path cannot be used within a restriction ([MS-OXWSCDATA]).
UNSUPPORTED_PATH_FOR_QUERY = "ErrorUnsupportedPathForQuery"


def _key_for(path: Element, code: str, unknown_code: str) -> Key:
    tag = local_name(path.tag)
    if tag == "FieldURI":
        uri = path.get("FieldURI", "")
        key = _KEYS.get(uri)
        if key is None:
            raise PathError(code if known_item_field_uri(uri) else unknown_code)
        return key
    if tag == "ExtendedFieldURI":
        extended = parse_field_uri(path)
        if extended is None or extended.is_array:
            raise PathError(code)
        return Key(_extended_getter(extended))
    if tag == "IndexedFieldURI":
        indexed = _indexed_key(path)
        if indexed is not None:
            return indexed
    raise PathError(code)


def _indexed_key(path: Element) -> Key | None:
    """The value of one entry of a dictionary: a contact's e-mail address / phone / IM / address
    part, or one named internet header of a message (a header can repeat: a list of its values)."""
    uri, index = path.get("FieldURI", ""), path.get("FieldIndex", "")
    if uri == "item:InternetMessageHeader":
        return Key(None, lambda item: _header_values(item, index))
    entry = fieldmaps.indexed_field(uri, index)
    if entry is None:
        return None
    return Key(None, lambda item: _bag(item, entry.key) or None)


def getter_for(path: Element) -> Getter:
    """The value function of a ``t:FieldURI`` / ``t:IndexedFieldURI`` / ``t:ExtendedFieldURI`` to
    ORDER or GROUP by.

    Raises :class:`PathError` -- ErrorUnsupportedPathForSortGroup for a property no order can be
    built on, ErrorSchemaValidation for a FieldURI that is not a property at all.
    """
    key = _key_for(path, UNSUPPORTED_PATH, SCHEMA_VALIDATION)
    if key.get is None:
        raise PathError(UNSUPPORTED_PATH)
    return key.get


@dataclass(frozen=True, slots=True)
class Row:
    """What a restriction tests: an item, and -- for a row of a calendar view -- where this
    occurrence of it starts and ends."""

    item: Item
    start: datetime | None = None
    end: datetime | None = None


def query_reader_for(path: Element) -> Callable[[Row], Value]:
    """The reader of the value a restriction compares, for a property path.

    Raises :class:`PathError` (ErrorUnsupportedPathForQuery) for a property a restriction cannot
    be about -- never a reader that quietly matches everything."""
    key = _key_for(path, UNSUPPORTED_PATH_FOR_QUERY, UNSUPPORTED_PATH_FOR_QUERY)
    read = key.query or key.get
    if read is None:
        raise PathError(UNSUPPORTED_PATH_FOR_QUERY)
    at = key.at

    def value(row: Row) -> Value:
        if at is not None and row.start is not None and row.end is not None:
            return at(row.item, row.start, row.end)
        return read(row.item)

    return value


def path_child(element: Element) -> Element:
    """The path a FieldOrder / GroupBy names: its first FieldURI / IndexedFieldURI /
    ExtendedFieldURI child."""
    for name in ("FieldURI", "IndexedFieldURI", "ExtendedFieldURI"):
        node = first_child(element, name)
        if node is not None:
            return node
    raise PathError(SCHEMA_VALIDATION)
