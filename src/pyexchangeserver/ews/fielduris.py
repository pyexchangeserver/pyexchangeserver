"""Which FieldURIs name a real property, and which of those a client may write.

UpdateItem ([MS-OXWSCORE] 3.1.4.9) maps the FieldURIs the stored property bag can represent
(:mod:`.fieldmaps`). For the others there are two different answers, and a client cannot tell
them apart by guessing, so this module does:

* a FieldURI that is **not a property of the item** -- not in [MS-OXWSCDATA]'s FieldURIType at all
  (a typo, a made-up name), one of another item class's (``task:Status`` on a contact), or a
  **read-only** one the client may not set (``item:DateTimeReceived``, ``contacts:HasPicture``) --
  is an invalid property set, ``ErrorInvalidPropertySet``, for the whole ItemChange;
* a **valid, writable property the server just does not model** (``item:Sensitivity`` on a contact,
  ``contacts:Alias`` ...) is not the client's mistake: the rest of the change is applied, that field
  is skipped and logged. Rejecting the whole change for it would throw away every other edit that
  rode along (macOS Contacts sends dozens of fields per save).

Pure data and two small functions; no imports from the rest of the package.
"""

from __future__ import annotations

from typing import Literal

#: Every FieldURI of [MS-OXWSCDATA] UnindexedFieldURIType that belongs to an item, by family
#: (the part before the colon). The persona / conversation / folder / network families are not item
#: properties and are not listed.
_BY_FAMILY: dict[str, frozenset[str]] = {
    "item": frozenset(
        (
            "item:ItemId",
            "item:ParentFolderId",
            "item:ItemClass",
            "item:MimeContent",
            "item:Attachments",
            "item:Subject",
            "item:DateTimeReceived",
            "item:Size",
            "item:Categories",
            "item:HasAttachments",
            "item:Importance",
            "item:InReplyTo",
            "item:InternetMessageHeaders",
            "item:IsAssociated",
            "item:IsDraft",
            "item:IsFromMe",
            "item:IsResend",
            "item:IsSubmitted",
            "item:IsUnmodified",
            "item:DateTimeSent",
            "item:DateTimeCreated",
            "item:Body",
            "item:ResponseObjects",
            "item:Sensitivity",
            "item:ReminderDueBy",
            "item:ReminderIsSet",
            "item:ReminderNextTime",
            "item:ReminderMinutesBeforeStart",
            "item:DisplayTo",
            "item:DisplayCc",
            "item:Culture",
            "item:EffectiveRights",
            "item:LastModifiedName",
            "item:LastModifiedTime",
            "item:ConversationId",
            "item:UniqueBody",
            "item:Flag",
            "item:StoreEntryId",
            "item:InstanceKey",
            "item:NormalizedBody",
            "item:EntityExtractionResult",
            "item:PolicyTag",
            "item:ArchiveTag",
            "item:RetentionDate",
            "item:Preview",
            "item:NextPredictedAction",
            "item:GroupingAction",
            "item:PredictedActionReason",
            "item:IsClutter",
            "item:RightsManagementLicenseData",
            "item:BlockStatus",
            "item:HasBlockedImages",
            "item:WebClientReadFormQueryString",
            "item:WebClientEditFormQueryString",
            "item:TextBody",
            "item:IconIndex",
            "item:MimeContentUTF8",
            "item:Hashtags",
            "item:Mentions",
            "item:MentionedMe",
            "item:PendingSocialActivityTagIds",
        )
    ),
    "message": frozenset(
        (
            "message:ConversationIndex",
            "message:ConversationTopic",
            "message:InternetMessageId",
            "message:IsRead",
            "message:IsResponseRequested",
            "message:IsReadReceiptRequested",
            "message:IsDeliveryReceiptRequested",
            "message:ReceivedBy",
            "message:ReceivedRepresenting",
            "message:References",
            "message:ReplyTo",
            "message:From",
            "message:Sender",
            "message:ToRecipients",
            "message:CcRecipients",
            "message:BccRecipients",
            "message:ApprovalRequestData",
            "message:VotingInformation",
            "message:ReminderMessageData",
        )
    ),
    "calendar": frozenset(
        (
            "calendar:Start",
            "calendar:End",
            "calendar:OriginalStart",
            "calendar:StartWallClock",
            "calendar:EndWallClock",
            "calendar:StartTimeZoneId",
            "calendar:EndTimeZoneId",
            "calendar:IsAllDayEvent",
            "calendar:LegacyFreeBusyStatus",
            "calendar:Location",
            "calendar:EnhancedLocation",
            "calendar:When",
            "calendar:IsMeeting",
            "calendar:IsCancelled",
            "calendar:IsRecurring",
            "calendar:MeetingRequestWasSent",
            "calendar:IsResponseRequested",
            "calendar:CalendarItemType",
            "calendar:MyResponseType",
            "calendar:Organizer",
            "calendar:RequiredAttendees",
            "calendar:OptionalAttendees",
            "calendar:Resources",
            "calendar:ConflictingMeetingCount",
            "calendar:AdjacentMeetingCount",
            "calendar:ConflictingMeetings",
            "calendar:AdjacentMeetings",
            "calendar:InboxReminders",
            "calendar:Duration",
            "calendar:TimeZone",
            "calendar:AppointmentReplyTime",
            "calendar:AppointmentSequenceNumber",
            "calendar:AppointmentState",
            "calendar:Recurrence",
            "calendar:FirstOccurrence",
            "calendar:LastOccurrence",
            "calendar:ModifiedOccurrences",
            "calendar:DeletedOccurrences",
            "calendar:MeetingTimeZone",
            "calendar:ConferenceType",
            "calendar:AllowNewTimeProposal",
            "calendar:IsOnlineMeeting",
            "calendar:MeetingWorkspaceUrl",
            "calendar:NetShowUrl",
            "calendar:UID",
            "calendar:RecurrenceId",
            "calendar:DateTimeStamp",
            "calendar:StartTimeZone",
            "calendar:EndTimeZone",
            "calendar:JoinOnlineMeetingUrl",
            "calendar:OnlineMeetingSettings",
            "calendar:IsOrganizer",
        )
    ),
    "task": frozenset(
        (
            "task:ActualWork",
            "task:AssignedTime",
            "task:BillingInformation",
            "task:ChangeCount",
            "task:Companies",
            "task:CompleteDate",
            "task:Contacts",
            "task:DelegationState",
            "task:Delegator",
            "task:DueDate",
            "task:IsAssignmentEditable",
            "task:IsComplete",
            "task:IsRecurring",
            "task:IsTeamTask",
            "task:Mileage",
            "task:Owner",
            "task:PercentComplete",
            "task:Recurrence",
            "task:StartDate",
            "task:Status",
            "task:StatusDescription",
            "task:TotalWork",
        )
    ),
    "contacts": frozenset(
        (
            "contacts:Alias",
            "contacts:AssistantName",
            "contacts:Birthday",
            "contacts:BusinessHomePage",
            "contacts:Children",
            "contacts:Companies",
            "contacts:CompanyName",
            "contacts:CompleteName",
            "contacts:ContactSource",
            "contacts:Culture",
            "contacts:Department",
            "contacts:DisplayName",
            "contacts:DirectoryId",
            "contacts:DirectReports",
            "contacts:EmailAddresses",
            "contacts:AbchEmailAddresses",
            "contacts:FileAs",
            "contacts:FileAsMapping",
            "contacts:Generation",
            "contacts:GivenName",
            "contacts:ImAddresses",
            "contacts:Initials",
            "contacts:JobTitle",
            "contacts:Manager",
            "contacts:ManagerMailbox",
            "contacts:MiddleName",
            "contacts:Mileage",
            "contacts:MSExchangeCertificate",
            "contacts:Nickname",
            "contacts:Notes",
            "contacts:OfficeLocation",
            "contacts:PhoneNumbers",
            "contacts:PhoneticFullName",
            "contacts:PhoneticFirstName",
            "contacts:PhoneticLastName",
            "contacts:Photo",
            "contacts:PhysicalAddresses",
            "contacts:PostalAddressIndex",
            "contacts:Profession",
            "contacts:SpouseName",
            "contacts:Surname",
            "contacts:WeddingAnniversary",
            "contacts:UserSMIMECertificate",
            "contacts:HasPicture",
            "contacts:AccountName",
            "contacts:IsAutoUpdateDisabled",
            "contacts:IsMessengerEnabled",
            "contacts:Comment",
            "contacts:ContactShortId",
            "contacts:ContactType",
            "contacts:CreatedBy",
            "contacts:Gender",
            "contacts:IsHidden",
            "contacts:ObjectId",
            "contacts:PassportId",
            "contacts:IsPrivate",
            "contacts:SourceId",
            "contacts:TrustLevel",
            "contacts:Urls",
            "contacts:Cid",
            "contacts:SkypeAuthCertificate",
            "contacts:SkypeContext",
            "contacts:SkypeId",
            "contacts:XboxLiveTag",
            "contacts:SkypeRelationship",
            "contacts:YomiNickname",
            "contacts:InviteFree",
            "contacts:HidePresenceAndProfile",
            "contacts:IsPendingOutbound",
            "contacts:SupportGroupFeeds",
            "contacts:UserTileHash",
            "contacts:UnifiedInbox",
            "contacts:Mris",
            "contacts:Wlid",
            "contacts:AbchContactId",
            "contacts:NotInBirthdayCalendar",
            "contacts:ShellContactType",
            "contacts:ImMri",
            "contacts:PresenceTrustLevel",
            "contacts:OtherMri",
            "contacts:ProfileLastChanged",
            "contacts:MobileIMEnabled",
            "contacts:PartnerNetworkProfilePhotoUrl",
            "contacts:PartnerNetworkThumbnailPhotoUrl",
        )
    ),
    "meeting": frozenset(
        (
            "meeting:AssociatedCalendarItemId",
            "meeting:IsDelegated",
            "meeting:IsOutOfDate",
            "meeting:HasBeenProcessed",
            "meeting:ResponseType",
            "meeting:ProposedStart",
            "meeting:ProposedEnd",
        )
    ),
    "meetingRequest": frozenset(
        (
            "meetingRequest:MeetingRequestType",
            "meetingRequest:IntendedFreeBusyStatus",
            "meetingRequest:ChangeHighlights",
        )
    ),
    "postitem": frozenset(("postitem:PostedTime",)),
    "distributionlist": frozenset(("distributionlist:Members",)),
}

#: The dictionary FieldURIs of DictionaryURIType (addressed with t:IndexedFieldURI + a FieldIndex).
INDEXED_FIELD_URIS = frozenset(
    {
        "item:InternetMessageHeader",
        "contacts:ImAddress",
        "contacts:PhysicalAddress:Street",
        "contacts:PhysicalAddress:City",
        "contacts:PhysicalAddress:State",
        "contacts:PhysicalAddress:CountryOrRegion",
        "contacts:PhysicalAddress:PostalCode",
        "contacts:PhoneNumber",
        "contacts:EmailAddress",
        "distributionlist:Members:Member",
    }
)

#: Properties a client may read but not set ([MS-OXWSCORE] 2.2.4: computed by the server or fixed
#: at creation). Deliberately the unambiguous ones only -- anything not listed here that the server
#: has no table row for is treated as a writable property it does not model.
READ_ONLY: frozenset[str] = frozenset(
    {
        # ItemType: identity, timestamps, computed flags and renderings.
        "item:ItemId",
        "item:ParentFolderId",
        "item:MimeContent",
        "item:MimeContentUTF8",
        "item:Attachments",
        "item:DateTimeReceived",
        "item:DateTimeSent",
        "item:DateTimeCreated",
        "item:Size",
        "item:HasAttachments",
        "item:InternetMessageHeaders",
        "item:IsAssociated",
        "item:IsDraft",
        "item:IsFromMe",
        "item:IsResend",
        "item:IsSubmitted",
        "item:IsUnmodified",
        "item:ResponseObjects",
        "item:ReminderNextTime",
        "item:DisplayTo",
        "item:DisplayCc",
        "item:EffectiveRights",
        "item:LastModifiedName",
        "item:LastModifiedTime",
        "item:ConversationId",
        "item:UniqueBody",
        "item:NormalizedBody",
        "item:TextBody",
        "item:Preview",
        "item:StoreEntryId",
        "item:InstanceKey",
        "item:WebClientReadFormQueryString",
        "item:WebClientEditFormQueryString",
        "item:IconIndex",
        "item:RightsManagementLicenseData",
        # MessageType: set when the message was sent / received.
        "message:InternetMessageId",
        "message:Sender",
        "message:ReceivedBy",
        "message:ReceivedRepresenting",
        "message:ConversationTopic",
        "message:ConversationIndex",
        # ContactItemType.
        "contacts:HasPicture",
        "contacts:CompleteName",
        "contacts:ContactSource",
        "contacts:DirectoryId",
        "contacts:DirectReports",
        "contacts:ManagerMailbox",
        # CalendarItemType: derived meeting state, occurrence lists, and the identity that is
        # fixed when the appointment is created.
        "calendar:UID",
        "calendar:RecurrenceId",
        "calendar:DateTimeStamp",
        "calendar:OriginalStart",
        "calendar:IsMeeting",
        "calendar:IsCancelled",
        "calendar:IsRecurring",
        "calendar:IsOrganizer",
        "calendar:MeetingRequestWasSent",
        "calendar:CalendarItemType",
        "calendar:MyResponseType",
        "calendar:Organizer",
        "calendar:ConflictingMeetingCount",
        "calendar:AdjacentMeetingCount",
        "calendar:ConflictingMeetings",
        "calendar:AdjacentMeetings",
        "calendar:Duration",
        "calendar:AppointmentReplyTime",
        "calendar:AppointmentSequenceNumber",
        "calendar:AppointmentState",
        "calendar:FirstOccurrence",
        "calendar:LastOccurrence",
        "calendar:ModifiedOccurrences",
        "calendar:DeletedOccurrences",
        # TaskType.
        "task:ChangeCount",
        "task:IsRecurring",
        "task:IsAssignmentEditable",
        "task:DelegationState",
        "task:Delegator",
        "task:AssignedTime",
        # PostItemType and the meeting messages describe a message's state, not an editable field.
        "postitem:PostedTime",
        "meeting:AssociatedCalendarItemId",
        "meeting:IsDelegated",
        "meeting:IsOutOfDate",
        "meeting:HasBeenProcessed",
        "meeting:ResponseType",
        "meeting:ProposedStart",
        "meeting:ProposedEnd",
        "meetingRequest:MeetingRequestType",
        "meetingRequest:IntendedFreeBusyStatus",
        "meetingRequest:ChangeHighlights",
    }
)

#: What a **CreateItem** refuses as read-only ([MS-OXWSCORE] 2.2.4.24: "if specified in a CreateItem
#: or UpdateItem request, an ErrorInvalidPropertySet will be returned"; the message and contact
#: elements below are the interop suites' read-only cases). Narrower than :data:`READ_ONLY` on
#: purpose: a create legitimately carries ``item:MimeContent`` (the shape macOS Mail sends),
#: ``item:Attachments``, ``message:Sender`` (a send-on-behalf), ``message:InternetMessageId``,
#: ``calendar:UID`` and the like, which an update may not touch -- and ``item:StoreEntryId`` is
#: ignored on a create by Exchange 2013 and later. ``item:BlockStatus`` is refused only here (an
#: update may set it). Anything not listed is stored, skipped or dropped as before, never refused.
CREATE_READ_ONLY: frozenset[str] = frozenset(
    {
        "item:ItemId",
        "item:ParentFolderId",
        "item:DateTimeReceived",
        "item:DateTimeSent",
        "item:DateTimeCreated",
        "item:Size",
        "item:DisplayTo",
        "item:EffectiveRights",
        "item:LastModifiedName",
        "item:InstanceKey",
        "item:NormalizedBody",
        "item:Preview",
        "item:TextBody",
        "item:IconIndex",
        "item:RightsManagementLicenseData",
        "item:WebClientReadFormQueryString",
        "item:WebClientEditFormQueryString",
        "item:BlockStatus",
        "message:ConversationIndex",
        "message:ConversationTopic",
        "message:ReceivedBy",
        "message:ReceivedRepresenting",
        "contacts:HasPicture",
        "task:DelegationState",
    }
)

#: Valid on a mail message only: a follow-up flag has nowhere to live on a contact or a task, so a
#: write is refused rather than swallowed.
_MESSAGE_ONLY = frozenset({"item:Flag"})

Classification = Literal["writable", "read_only", "other_class", "unknown"]


def known_item_field_uri(field_uri: str) -> bool:
    """Whether ``field_uri`` is an item FieldURI of [MS-OXWSCDATA] UnindexedFieldURIType.

    A read names a property by it (ItemShape/AdditionalProperties); a string that is not in the
    schema names nothing and is ignored, not an error.
    """
    return field_uri in _BY_FAMILY.get(field_uri.partition(":")[0], frozenset())


def _families(message_class: str) -> frozenset[str]:
    """The FieldURI families an item of this class has properties in."""

    def is_a(prefix: str) -> bool:
        return message_class == prefix or message_class.startswith(prefix + ".")

    if is_a("IPM.Appointment"):
        return frozenset({"item", "calendar"})
    if is_a("IPM.Contact"):
        return frozenset({"item", "contacts"})
    if is_a("IPM.DistList"):
        return frozenset({"item", "contacts", "distributionlist"})
    if is_a("IPM.Task"):
        return frozenset({"item", "task"})
    if is_a("IPM.Post"):
        return frozenset({"item", "postitem"})
    if is_a("IPM.StickyNote"):
        return frozenset({"item"})
    if is_a("IPM.Schedule.Meeting"):
        return frozenset({"item", "message", "meeting", "meetingRequest"})
    return frozenset({"item", "message"})  # a mail message, or a class we do not know


def classify(field_uri: str, message_class: str, *, indexed: bool = False) -> Classification:
    """What a FieldURI the server has no write mapping for is, for an item of ``message_class``.

    ``"unknown"``: not a FieldURI at all; ``"other_class"``: a property of some other kind of item
    (or of a mail message only); ``"read_only"``: a property the client may not set; ``"writable"``:
    a real, settable property of this class that the server does not model. ``indexed`` selects the
    dictionary FieldURIs of ``t:IndexedFieldURI`` instead of the plain ones.
    """
    family = field_uri.partition(":")[0]
    if indexed:
        if field_uri not in INDEXED_FIELD_URIS:
            return "unknown"
    elif field_uri not in _BY_FAMILY.get(family, frozenset()):
        return "unknown"
    families = _families(message_class)
    if family not in families or (field_uri in _MESSAGE_ONLY and "message" not in families):
        return "other_class"
    return "read_only" if field_uri in READ_ONLY else "writable"


def is_create_read_only(element: str, families: tuple[str, ...]) -> bool:
    """Whether a child element of a new item (its local name) is one a CreateItem refuses.

    ``families`` are the FieldURI families the item's schema type adds to ``item:`` (``message`` for
    a t:Message, ``contacts`` for a t:Contact ...).
    """
    return any(f"{family}:{element}" in CREATE_READ_ONLY for family in ("item", *families))
