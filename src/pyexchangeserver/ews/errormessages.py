"""The ``m:MessageText`` of an EWS error answer, by ``m:ResponseCode``.

Exchange puts a human-readable ``MessageText`` (and a ``DescriptiveLinkKey``) on every error
``ResponseMessage`` ([MS-OXWSCDATA] 2.2.4.65 ``ResponseMessageType``), and EWS client libraries
surface it as the exception text -- the EWS Managed API and exchangelib show it to the user and
write it to their logs. A bare ``ResponseCode`` leaves a .NET or Python client with only the
enumeration name. The wording follows the messages Exchange itself returns for each code where it is
known; the text is informational (no client parses it), so the table is a best effort, and any
code without an entry still gets a sentence made from its name.
"""

from __future__ import annotations

import re

#: ResponseCode -> MessageText. Every code the server emits has an entry (a test pins that), so
#: the fallback below is for codes added later.
MESSAGE_TEXT: dict[str, str] = {
    "NoError": "",
    "ErrorAccessDenied": "Access is denied. Check credentials and try again.",
    "ErrorBatchProcessingStopped": (
        "Processing of the request stopped before this item was reached; "
        "ask for it again in a smaller request."
    ),
    "ErrorCalendarCannotMoveOrCopyOccurrence": (
        "An occurrence of a recurring calendar item cannot be moved or copied."
    ),
    "ErrorCalendarCannotUseIdForOccurrenceId": (
        "The item id given is not an occurrence id; use an OccurrenceItemId."
    ),
    "ErrorCalendarCannotUseIdForRecurringMasterId": (
        "The item id given is not a recurring master id; use a RecurringMasterItemId."
    ),
    "ErrorCalendarDurationIsTooLong": "The duration of the calendar item is too long.",
    "ErrorCalendarEndDateIsEarlierThanStartDate": (
        "The end date of the calendar item is earlier than its start date."
    ),
    "ErrorCalendarFolderIsInvalidForCalendarView": (
        "A calendar view can only be requested of a calendar folder."
    ),
    "ErrorCalendarInvalidRecurrence": "The recurrence pattern is not valid.",
    "ErrorCalendarInvalidDayForWeeklyRecurrence": (
        "The day of the week given for the weekly recurrence is not valid."
    ),
    "ErrorCalendarIsNotOrganizer": (
        "The user is not the organizer of the meeting; only the organizer can do this."
    ),
    "ErrorCalendarMeetingRequestIsOutOfDate": (
        "The meeting has been updated since this meeting request was sent; "
        "respond to the newer request."
    ),
    "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange": (
        "The occurrence index is outside the range of the recurrence."
    ),
    "ErrorCalendarOccurrenceIsDeletedFromRecurrence": (
        "The occurrence has been deleted from the recurrence."
    ),
    "ErrorCalendarViewRangeTooBig": "The calendar view range is too large.",
    "ErrorCannotUseFolderIdForItemId": "A folder id was given where an item id belongs.",
    "ErrorCannotUseItemIdForFolderId": "An item id was given where a folder id belongs.",
    "ErrorCannotCreateContactInNonContactFolder": (
        "A contact can only be created in a contacts folder."
    ),
    "ErrorCrossMailboxMoveCopy": "Items and folders cannot be moved or copied between mailboxes.",
    "ErrorDelegateAlreadyExists": "The user is already a delegate of this mailbox.",
    "ErrorDelegateCannotAddOwner": "The mailbox owner cannot be added as a delegate.",
    "ErrorDelegateNoUser": "The delegate does not exist or is not a delegate of this mailbox.",
    "ErrorDelegateValidationFailed": "The delegate settings could not be validated.",
    "ErrorDeleteDistinguishedFolder": "A distinguished folder cannot be deleted.",
    "ErrorExceededSubscriptionCount": (
        "The request names more subscriptions than one connection may carry; ask for fewer."
    ),
    "ErrorFolderExists": "A folder with that name already exists.",
    "ErrorFolderNotFound": "The specified folder could not be found in the store.",
    "ErrorFolderSavePropertyError": "The folder property could not be saved.",
    "ErrorImpersonateUserDenied": "The account does not have permission to impersonate the user.",
    "ErrorIncorrectUpdatePropertyCount": ("Each update must name exactly one property to change."),
    "ErrorInboxRulesValidationError": (
        "A validation error occurred while executing the rule operation."
    ),
    "ErrorInvalidArgument": "The request carries an argument that is not valid.",
    "ErrorInvalidAttachmentId": "The attachment id is not valid.",
    "ErrorInvalidExtendedProperty": "The extended property is not valid.",
    "ErrorInvalidFractionalPagingParameters": (
        "The fractional paging parameters are not valid; the numerator must be less than the "
        "denominator."
    ),
    "ErrorInvalidFreeBusyViewType": "The requested free/busy view type is not valid.",
    "ErrorInvalidIdEmpty": "Id must be non-empty.",
    "ErrorInvalidIdMalformed": "Id is malformed.",
    "ErrorInvalidIndexedPagingParameters": "The indexed paging parameters are not valid.",
    "ErrorInvalidItemForOperationCreateItem": (
        "The item cannot be used for the CreateItem operation."
    ),
    "ErrorInvalidItemForOperationRemoveItem": (
        "The item cannot be used for the RemoveItem operation."
    ),
    "ErrorInvalidItemForOperationSendItem": "The item cannot be sent.",
    "ErrorInvalidMergedFreeBusyInterval": (
        "The merged free/busy interval must be between 5 and 1440 minutes."
    ),
    "ErrorInvalidPagingMaxRows": "The maximum number of rows to return is not valid.",
    "ErrorInvalidPropertySet": "The property cannot be set on this item.",
    "ErrorInvalidPropertyUpdateSentMessage": "A sent message cannot be changed.",
    "ErrorInvalidRecipients": "One or more recipients are not valid.",
    "ErrorInvalidReferenceItem": "The item referenced is not valid for this operation.",
    "ErrorInvalidRequest": "The request is not valid.",
    "ErrorInvalidScheduledOofDuration": "The scheduled Out of Office duration is not valid.",
    "ErrorInvalidSendItemSaveSettings": "The save settings for SendItem are not valid.",
    "ErrorInvalidSubscriptionRequest": "The subscription request is not valid.",
    "ErrorInvalidSyncStateData": "The synchronization state data is corrupt or otherwise invalid.",
    "ErrorInvalidUserOofSettings": "The Out of Office settings are not valid.",
    "ErrorInvalidValueForProperty": "The value of the property is not valid.",
    "ErrorInvalidWatermark": "The watermark is not valid.",
    "ErrorIrresolvableConflict": "The item was changed since it was read; update it and retry.",
    "ErrorItemCorrupt": "The item cannot be read.",
    "ErrorItemNotFound": "The specified object was not found in the store.",
    "ErrorItemSave": "The item could not be saved.",
    "ErrorMailboxDataArrayTooBig": (
        "The MailboxDataArray names more mailboxes than one request may; ask about fewer."
    ),
    "ErrorMailRecipientNotFound": "The mailbox could not be found.",
    "ErrorMessageDispositionRequired": "A MessageDisposition is required for this item.",
    "ErrorMessageSizeExceeded": "The message exceeds the maximum supported size.",
    "ErrorMimeContentInvalid": "The MIME content is not valid.",
    "ErrorMimeContentInvalidBase64String": "The MIME content is not valid base64.",
    "ErrorMissingEmailAddress": "A recipient has no email address.",
    "ErrorMissingRecipients": "The message must have at least one recipient.",
    "ErrorMissingItemForCreateItemAttachment": (
        "An item attachment must name the item it attaches."
    ),
    "ErrorInvalidItemForOperationCreateItemAttachment": (
        "This kind of item cannot be attached as an item attachment."
    ),
    "ErrorMoveCopyFailed": "The item or folder could not be moved or copied.",
    "ErrorMoveDistinguishedFolder": "A distinguished folder cannot be moved.",
    "ErrorNameResolutionMultipleResults": "Multiple results were found.",
    "ErrorNameResolutionNoResults": "No results were found.",
    "ErrorNoFreeBusyAccess": "The caller has no permission to read this free/busy information.",
    "ErrorObjectTypeChanged": "The type of the object cannot be changed.",
    "ErrorRequiredPropertyMissing": "A required property is missing.",
    "ErrorRestrictionTooLong": "The restriction is too long.",
    "ErrorResultSetTooBig": (
        "The calendar holds too many entries in the requested window; reduce the window "
        "and try again."
    ),
    "ErrorSchemaValidation": "The request failed schema validation.",
    "ErrorSendAsDenied": "The account does not have permission to send as this user.",
    "ErrorSendMeetingCancellationsRequired": (
        "The SendMeetingCancellations attribute is required when deleting a calendar item."
    ),
    "ErrorServerBusy": "The server cannot service this request right now. Try again later.",
    "ErrorSubscriptionNotFound": "The subscription was not found; it may have expired.",
    "ErrorSyncFolderNotFound": "The folder given for synchronization does not exist.",
    "ErrorUnsupportedPathForQuery": "The property cannot be used in a restriction.",
    "ErrorUnsupportedPathForSortGroup": "The property cannot be used for sorting or grouping.",
    "ErrorUnsupportedQueryFilter": "The query filter is not supported.",
    "ErrorValueOutOfRange": "The value is out of range.",
}

_WORDS = re.compile(r"[A-Z][a-z0-9]*|[A-Z]+(?![a-z])")


def message_text(response_code: str) -> str:
    """The MessageText for ``response_code``: its table entry, else a sentence made of its name.

    ``ErrorFolderCorrupt`` reads "Folder corrupt." -- never empty for an error code, so a client
    library always has something to show.
    """
    known = MESSAGE_TEXT.get(response_code)
    if known is not None:
        return known
    words = _WORDS.findall(response_code.removeprefix("Error"))
    if not words:
        return "The operation failed."
    sentence = " ".join(words).lower()
    return f"{sentence[0].upper()}{sentence[1:]}."
