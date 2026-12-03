"""The item response shape: BaseShape plus AdditionalProperties, and the XSD order of every item.

[MS-OXWSCORE] §3.1.4.4 (GetItem) / [MS-OXWSCDATA] ``ItemResponseShapeType``: an ItemShape names a
BaseShape (``IdOnly`` | ``Default`` | ``AllProperties``) and ``AdditionalProperties`` -- "additional
properties to return" -- as ``t:FieldURI``, ``t:IndexedFieldURI`` and ``t:ExtendedFieldURI``
entries. The response carries the BaseShape's properties PLUS every requested property the item
has. That is the whole model, and :class:`ItemShape` is it:

* ``IdOnly`` -- the ItemId and exactly the requested properties (macOS ExchangeSync, which fetches
  with ``IdOnly`` + 38 properties, and Apple Mail, which does the same);
* ``Default`` / ``AllProperties`` -- the server's set for the item (:mod:`.serializers`) plus
  any requested property that set leaves out.

A requested property that does not belong to the item's type (``calendar:Start`` on a Message) or
that the item has no value for is left out silently, as Exchange does; a FieldURI string the
schema does not define names nothing and is ignored.

The second half of this module is the element ORDER. Every concrete item type is an ``xs:sequence``
(ItemType, then the MessageType / CalendarItemType / ContactItemType / TaskType ... additions), so a
response is valid only with its children in that order. :data:`SEQUENCES` is that order per
concrete element, and the serializer emits by walking it -- never by remembering where each
builder happened to be called. ``tests/ews/test_ews_item_shape_model.py`` re-derives every sequence
from the vendored Microsoft XSDs and fails when the two differ.

Pure data and parsing; no store access.
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.etree.ElementTree import Element

from .fielduris import INDEXED_FIELD_URIS, known_item_field_uri
from .soap import first_child, local_name

# --------------------------------------------------------------------------- #
# Element order (the xs:sequence of each concrete type, base type first)
# --------------------------------------------------------------------------- #

#: ``t:ItemType`` ([MS-OXWSCORE] §2.2.4.24) -- the base of every item element.
ITEM_TYPE = (
    "MimeContent",
    "ItemId",
    "ParentFolderId",
    "ItemClass",
    "Subject",
    "Sensitivity",
    "Body",
    "Attachments",
    "DateTimeReceived",
    "Size",
    "Categories",
    "Importance",
    "InReplyTo",
    "IsSubmitted",
    "IsDraft",
    "IsFromMe",
    "IsResend",
    "IsUnmodified",
    "InternetMessageHeaders",
    "DateTimeSent",
    "DateTimeCreated",
    "ResponseObjects",
    "ReminderDueBy",
    "ReminderIsSet",
    "ReminderNextTime",
    "ReminderMinutesBeforeStart",
    "DisplayCc",
    "DisplayTo",
    "HasAttachments",
    "ExtendedProperty",
    "Culture",
    "EffectiveRights",
    "LastModifiedName",
    "LastModifiedTime",
    "IsAssociated",
    "WebClientReadFormQueryString",
    "WebClientEditFormQueryString",
    "ConversationId",
    "UniqueBody",
    "Flag",
    "StoreEntryId",
    "InstanceKey",
    "NormalizedBody",
    "EntityExtractionResult",
    "PolicyTag",
    "ArchiveTag",
    "RetentionDate",
    "Preview",
    "RightsManagementLicenseData",
    "PredictedActionReasons",
    "IsClutter",
    "NextPredictedAction",
    "GroupingAction",
    "BlockStatus",
    "HasBlockedImages",
    "TextBody",
    "IconIndex",
    "MimeContentUTF8",
    "SearchKey",
    "SortKey",
    "Hashtags",
    "Mentions",
    "MentionedMe",
    "PendingSocialActivityTagIds",
)

#: ``t:MessageType`` ([MS-OXWSMSG] §2.2.4.10) beyond ItemType.
_MESSAGE = (
    "Sender",
    "ToRecipients",
    "CcRecipients",
    "BccRecipients",
    "IsReadReceiptRequested",
    "IsDeliveryReceiptRequested",
    "ConversationIndex",
    "ConversationTopic",
    "From",
    "InternetMessageId",
    "IsRead",
    "IsResponseRequested",
    "References",
    "ReplyTo",
    "ReceivedBy",
    "ReceivedRepresenting",
    "ApprovalRequestData",
    "VotingInformation",
    "ReminderMessageData",
)

#: ``t:MeetingMessageType`` ([MS-OXWSMTGS] §2.2.4.10) beyond MessageType.
_MEETING_MESSAGE = (
    "AssociatedCalendarItemId",
    "IsDelegated",
    "IsOutOfDate",
    "HasBeenProcessed",
    "ResponseType",
    "UID",
    "RecurrenceId",
    "DateTimeStamp",
    "IsOrganizer",
)

_MEETING_REQUEST = (
    "MeetingRequestType",
    "IntendedFreeBusyStatus",
    "Start",
    "End",
    "OriginalStart",
    "IsAllDayEvent",
    "LegacyFreeBusyStatus",
    "Location",
    "When",
    "IsMeeting",
    "IsCancelled",
    "IsRecurring",
    "MeetingRequestWasSent",
    "CalendarItemType",
    "MyResponseType",
    "Organizer",
    "RequiredAttendees",
    "OptionalAttendees",
    "Resources",
    "ConflictingMeetingCount",
    "AdjacentMeetingCount",
    "ConflictingMeetings",
    "AdjacentMeetings",
    "Duration",
    "TimeZone",
    "AppointmentReplyTime",
    "AppointmentSequenceNumber",
    "AppointmentState",
    "Recurrence",
    "FirstOccurrence",
    "LastOccurrence",
    "ModifiedOccurrences",
    "DeletedOccurrences",
    "MeetingTimeZone",
    "StartTimeZone",
    "EndTimeZone",
    "ConferenceType",
    "AllowNewTimeProposal",
    "IsOnlineMeeting",
    "MeetingWorkspaceUrl",
    "NetShowUrl",
    "EnhancedLocation",
    "ChangeHighlights",
    "StartWallClock",
    "EndWallClock",
    "StartTimeZoneId",
    "EndTimeZoneId",
)

_MEETING_RESPONSE = (
    "Start",
    "End",
    "Location",
    "Recurrence",
    "CalendarItemType",
    "ProposedStart",
    "ProposedEnd",
    "EnhancedLocation",
)

_MEETING_CANCELLATION = (
    "Start",
    "End",
    "Location",
    "Recurrence",
    "CalendarItemType",
    "EnhancedLocation",
)

#: ``t:CalendarItemType`` ([MS-OXWSMTGS] §2.2.4.6) beyond ItemType.
_CALENDAR_ITEM = (
    "UID",
    "RecurrenceId",
    "DateTimeStamp",
    "Start",
    "End",
    "OriginalStart",
    "IsAllDayEvent",
    "LegacyFreeBusyStatus",
    "Location",
    "When",
    "IsMeeting",
    "IsCancelled",
    "IsRecurring",
    "MeetingRequestWasSent",
    "IsResponseRequested",
    "CalendarItemType",
    "MyResponseType",
    "Organizer",
    "RequiredAttendees",
    "OptionalAttendees",
    "Resources",
    "ConflictingMeetingCount",
    "AdjacentMeetingCount",
    "ConflictingMeetings",
    "AdjacentMeetings",
    "Duration",
    "TimeZone",
    "AppointmentReplyTime",
    "AppointmentSequenceNumber",
    "AppointmentState",
    "Recurrence",
    "FirstOccurrence",
    "LastOccurrence",
    "ModifiedOccurrences",
    "DeletedOccurrences",
    "MeetingTimeZone",
    "StartTimeZone",
    "EndTimeZone",
    "ConferenceType",
    "AllowNewTimeProposal",
    "IsOnlineMeeting",
    "MeetingWorkspaceUrl",
    "NetShowUrl",
    "EnhancedLocation",
    "StartWallClock",
    "EndWallClock",
    "StartTimeZoneId",
    "EndTimeZoneId",
    "IntendedFreeBusyStatus",
    "JoinOnlineMeetingUrl",
    "OnlineMeetingSettings",
    "IsOrganizer",
    "InboxReminders",
)

#: ``t:ContactItemType`` ([MS-OXWSCONT] §2.2.4.3) beyond ItemType.
_CONTACT = (
    "FileAs",
    "FileAsMapping",
    "DisplayName",
    "GivenName",
    "Initials",
    "MiddleName",
    "Nickname",
    "CompleteName",
    "CompanyName",
    "EmailAddresses",
    "PhysicalAddresses",
    "PhoneNumbers",
    "AssistantName",
    "Birthday",
    "BusinessHomePage",
    "Children",
    "Companies",
    "ContactSource",
    "Department",
    "Generation",
    "ImAddresses",
    "JobTitle",
    "Manager",
    "Mileage",
    "OfficeLocation",
    "PostalAddressIndex",
    "Profession",
    "SpouseName",
    "Surname",
    "WeddingAnniversary",
    "BirthdayLocal",
    "WeddingAnniversaryLocal",
    "HasPicture",
    "PhoneticFullName",
    "PhoneticFirstName",
    "PhoneticLastName",
    "Alias",
    "Notes",
    "Photo",
    "UserSMIMECertificate",
    "MSExchangeCertificate",
    "DirectoryId",
    "ManagerMailbox",
    "DirectReports",
    "AccountName",
    "IsAutoUpdateDisabled",
    "IsMessengerEnabled",
    "Comment",
    "ContactShortId",
    "ContactType",
    "Gender",
    "IsHidden",
    "ObjectId",
    "PassportId",
    "IsPrivate",
    "SourceId",
    "TrustLevel",
    "CreatedBy",
    "Urls",
    "AbchEmailAddresses",
    "Cid",
    "SkypeAuthCertificate",
    "SkypeContext",
    "SkypeId",
    "SkypeRelationship",
    "YomiNickname",
    "XboxLiveTag",
    "InviteFree",
    "HidePresenceAndProfile",
    "IsPendingOutbound",
    "SupportGroupFeeds",
    "UserTileHash",
    "UnifiedInbox",
    "Mris",
    "Wlid",
    "AbchContactId",
    "NotInBirthdayCalendar",
    "ShellContactType",
    "ImMri",
    "PresenceTrustLevel",
    "OtherMri",
    "ProfileLastChanged",
    "MobileImEnabled",
    "DisplayNamePrefix",
    "YomiGivenName",
    "YomiSurname",
    "PersonalNotes",
    "PersonId",
)

#: ``t:TaskType`` ([MS-OXWSTASK] §2.2.4.6) beyond ItemType.
_TASK = (
    "ActualWork",
    "AssignedTime",
    "BillingInformation",
    "ChangeCount",
    "Companies",
    "CompleteDate",
    "Contacts",
    "DelegationState",
    "Delegator",
    "DueDate",
    "IsAssignmentEditable",
    "IsComplete",
    "IsRecurring",
    "IsTeamTask",
    "Mileage",
    "Owner",
    "PercentComplete",
    "Recurrence",
    "StartDate",
    "Status",
    "StatusDescription",
    "TotalWork",
)

_POST_ITEM = (
    "ConversationIndex",
    "ConversationTopic",
    "From",
    "InternetMessageId",
    "IsRead",
    "PostedTime",
    "References",
    "Sender",
)

_DISTRIBUTION_LIST = ("DisplayName", "FileAs", "ContactSource", "Members")

#: The children of each concrete item element, in schema order. Keys are the element local names
#: :func:`.serializers.serialize_item` chooses by message class.
SEQUENCES: dict[str, tuple[str, ...]] = {
    "Message": ITEM_TYPE + _MESSAGE,
    "MeetingRequest": ITEM_TYPE + _MESSAGE + _MEETING_MESSAGE + _MEETING_REQUEST,
    "MeetingResponse": ITEM_TYPE + _MESSAGE + _MEETING_MESSAGE + _MEETING_RESPONSE,
    "MeetingCancellation": ITEM_TYPE + _MESSAGE + _MEETING_MESSAGE + _MEETING_CANCELLATION,
    "CalendarItem": ITEM_TYPE + _CALENDAR_ITEM,
    "Contact": ITEM_TYPE + _CONTACT,
    "Task": ITEM_TYPE + _TASK,
    "PostItem": ITEM_TYPE + _POST_ITEM,
    "DistributionList": ITEM_TYPE + _DISTRIBUTION_LIST,
}

#: The children of each concrete element that only its class-specific builders produce: past
#: ItemType, and past MessageType for the Message family (the generic Message branch builds those
#: whenever a message is serialized).
TAIL_ELEMENTS: dict[str, frozenset[str]] = {
    "Message": frozenset(),
    "MeetingRequest": frozenset(_MEETING_MESSAGE + _MEETING_REQUEST),
    "MeetingResponse": frozenset(_MEETING_MESSAGE + _MEETING_RESPONSE),
    "MeetingCancellation": frozenset(_MEETING_MESSAGE + _MEETING_CANCELLATION),
    "CalendarItem": frozenset(_CALENDAR_ITEM),
    "Contact": frozenset(_CONTACT),
    "Task": frozenset(_TASK),
    "PostItem": frozenset(),
    "DistributionList": frozenset(_DISTRIBUTION_LIST),
}

#: The XSD type behind each concrete element (what the cross-check test flattens).
XSD_TYPE: dict[str, str] = {
    "Message": "MessageType",
    "MeetingRequest": "MeetingRequestMessageType",
    "MeetingResponse": "MeetingResponseMessageType",
    "MeetingCancellation": "MeetingCancellationMessageType",
    "CalendarItem": "CalendarItemType",
    "Contact": "ContactItemType",
    "Task": "TaskType",
    "PostItem": "PostItemType",
    "DistributionList": "DistributionListType",
}

#: Where each element sits in its type's sequence, for ordering and membership tests.
_POSITION: dict[str, dict[str, int]] = {
    name: {element: index for index, element in enumerate(sequence)}
    for name, sequence in SEQUENCES.items()
}

#: The FieldURI families ([MS-OXWSCDATA] UnindexedFieldURIType prefixes) whose properties each
#: concrete element has. The meeting messages carry the calendar fields they describe (Start, End,
#: Location, UID ...) and answer a ``calendar:`` FieldURI for the ones their schema type has.
_FAMILIES: dict[str, frozenset[str]] = {
    "Message": frozenset({"item", "message"}),
    "MeetingRequest": frozenset({"item", "message", "meeting", "meetingRequest", "calendar"}),
    "MeetingResponse": frozenset({"item", "message", "meeting", "calendar"}),
    "MeetingCancellation": frozenset({"item", "message", "meeting", "calendar"}),
    "CalendarItem": frozenset({"item", "calendar"}),
    "Contact": frozenset({"item", "contacts"}),
    "Task": frozenset({"item", "task"}),
    "PostItem": frozenset({"item", "postitem", "message"}),
    "DistributionList": frozenset({"item", "contacts", "distributionlist"}),
}

# --------------------------------------------------------------------------- #
# Indexed FieldURIs (dictionary entries)
# --------------------------------------------------------------------------- #

#: The dictionary element an IndexedFieldURI addresses, and (for the address parts) the child of
#: the keyed entry it asks for. ``contacts:PhysicalAddress:Street`` + ``Business`` is the Street
#: of the Business entry of ``t:PhysicalAddresses``.
_INDEXED_ELEMENT: dict[str, tuple[str, str | None]] = {
    "contacts:EmailAddress": ("EmailAddresses", None),
    "contacts:PhoneNumber": ("PhoneNumbers", None),
    "contacts:ImAddress": ("ImAddresses", None),
    "contacts:PhysicalAddress:Street": ("PhysicalAddresses", "Street"),
    "contacts:PhysicalAddress:City": ("PhysicalAddresses", "City"),
    "contacts:PhysicalAddress:State": ("PhysicalAddresses", "State"),
    "contacts:PhysicalAddress:CountryOrRegion": ("PhysicalAddresses", "CountryOrRegion"),
    "contacts:PhysicalAddress:PostalCode": ("PhysicalAddresses", "PostalCode"),
    "item:InternetMessageHeader": ("InternetMessageHeaders", None),
}

# --------------------------------------------------------------------------- #
# The shape
# --------------------------------------------------------------------------- #

BASE_SHAPES = frozenset({"IdOnly", "Default", "AllProperties"})


@dataclass(frozen=True, slots=True)
class ItemShape:
    """An ItemShape's BaseShape and its AdditionalProperties FieldURIs.

    ``fields`` are the unindexed ``t:FieldURI`` strings (``"calendar:Start"``); ``indexed`` the
    ``t:IndexedFieldURI`` pairs ``(FieldURI, FieldIndex)``. ``t:ExtendedFieldURI`` is handled by
    :mod:`.extended_property` and travels separately, as it always has.
    """

    base: str = "Default"
    fields: frozenset[str] = frozenset()
    indexed: frozenset[tuple[str, str]] = frozenset()

    @property
    def id_only(self) -> bool:
        return self.base == "IdOnly"

    def requested(self, element: str) -> frozenset[str]:
        """The children of the concrete item ``element`` this shape asks for by name.

        A FieldURI names the child of the same name when its family belongs to the type and the
        type's schema has such a child (``calendar:Start`` -> ``Start`` on a CalendarItem, nothing
        on a Message); an IndexedFieldURI names its dictionary child. Everything else is dropped.
        """
        families = _FAMILIES.get(element, frozenset())
        position = _POSITION.get(element, {})
        names: set[str] = set()
        for uri in self.fields:
            family, _, name = uri.partition(":")
            if family in families and name in position and known_item_field_uri(uri):
                names.add(name)
        for uri, _index in self.indexed:
            mapped = _INDEXED_ELEMENT.get(uri)
            if mapped is not None and uri.partition(":")[0] in families and mapped[0] in position:
                names.add(mapped[0])
        return frozenset(names)

    def whole(self, element: str) -> bool:
        """Whether the dictionary child ``element`` was asked for whole (an unindexed FieldURI)."""
        return any(uri.partition(":")[2] == element for uri in self.fields)

    def entry_keys(self, element: str) -> frozenset[str] | None:
        """The keys of ``element`` (``EmailAddresses`` ...) an IdOnly shape asks for, else None.

        None means "all of them": the dictionary was requested whole, or the shape is not IdOnly
        (Default / AllProperties already carry every entry). ``InternetMessageHeaders`` keys are
        header names (compare case-insensitively).
        """
        if not self.id_only or self.whole(element):
            return None
        keys = {
            index
            for uri, index in self.indexed
            if _INDEXED_ELEMENT.get(uri, ("", None))[0] == element
        }
        return frozenset(keys) if keys else None

    def address_parts(self) -> dict[str, frozenset[str]] | None:
        """For ``PhysicalAddresses``: ``{entry key: requested child names}`` (IdOnly), else None."""
        if not self.id_only or self.whole("PhysicalAddresses"):
            return None
        parts: dict[str, set[str]] = {}
        for uri, index in self.indexed:
            mapped = _INDEXED_ELEMENT.get(uri)
            if mapped is not None and mapped[0] == "PhysicalAddresses" and mapped[1] is not None:
                parts.setdefault(index, set()).add(mapped[1])
        return {key: frozenset(children) for key, children in parts.items()} or None


def parse_item_shape(item_shape: Element | None, base: str = "Default") -> ItemShape:
    """The :class:`ItemShape` of a request's ``m:ItemShape`` element.

    ``base`` is the already-resolved BaseShape (``base_shape``), kept as given so an unknown value
    behaves as it always has. Only the children of ``AdditionalProperties`` count -- a FieldURI
    inside a SortOrder or Restriction names a sort key or a filter, not a property to return.
    """
    additional = first_child(item_shape, "AdditionalProperties") if item_shape is not None else None
    fields: set[str] = set()
    indexed: set[tuple[str, str]] = set()
    for child in additional if additional is not None else ():
        tag = local_name(child.tag)
        uri = child.get("FieldURI", "")
        if tag == "FieldURI" and uri:
            fields.add(uri)
        elif tag == "IndexedFieldURI" and uri in INDEXED_FIELD_URIS:
            indexed.add((uri, child.get("FieldIndex", "")))
    return ItemShape(base=base, fields=frozenset(fields), indexed=frozenset(indexed))
