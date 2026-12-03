"""DeleteItem ([MS-OXWSCORE] §3.1.4.3) — delete items by id.

MoveToDeletedItems is the soft path mail clients try first: the item moves to
the Deleted Items folder (a Move in sync terms, so the source folder reports a
Delete and Deleted Items an Add) -- unless it already is in Deleted Items (or a folder
beneath it), where deleting it again removes it for good. HardDelete and SoftDelete both remove the
row and leave a tombstone — the store keeps no dumpster, so the
recoverable-items distinction collapses. Batch semantics apply: one
``m:DeleteItemResponseMessage`` per requested id, so a bad/foreign id in a
batch fails alone (ErrorItemNotFound) while the rest succeed.

When the SendMeetingCancellations attribute asks for a send and a deleted item
is a live meeting its owner organizes, the iMIP CANCEL is queued to the
attendees before the delete ([MS-OXWSMTGS] §3.1.4.3) — a meeting already
cancelled (via t:CancelCalendarItem) sends nothing again. ``SendToAllAndSaveCopy`` also files the
cancellation in the organizer's Sent Items (it used to be sent without a copy, like
SendOnlyToAll). Non-meeting items are unaffected.

A CALENDAR item (an appointment or a meeting, an occurrence of a series included) deleted without
the SendMeetingCancellations attribute at all is refused with
ErrorSendMeetingCancellationsRequired ([MS-OXWSCORE] 3.1.4.3, [MS-OXWSCDATA]): the request must say
what becomes of the attendees, even for an appointment with none. (macOS Calendar always says.)
Anything that is not a calendar item -- mail, meeting messages, contacts, tasks -- needs no such
attribute.

A t:OccurrenceItemId (or an occurrence's ItemId) deletes ONE occurrence of a recurring
appointment: it is recorded as a deleted exception on the master (the same
``{"Deleted": true}`` entry an EAS Delete with an InstanceId writes) and the series stays;
the attendees of an organizer's meeting get a CANCEL for just that occurrence under the same
SendMeetingCancellations rule. See :mod:`..occurrences`.

AffectedTaskOccurrences ``SpecifiedOccurrenceOnly`` on a repeating task ([MS-OXWSTASK]) deletes
just the current occurrence: the task stays, on its next occurrence's dates
(:func:`...taskstate.skip_occurrence`); on the last occurrence, or a task that does not
repeat, it deletes the task like the default ``AllOccurrences``.
"""

from __future__ import annotations

from ... import itemactions
from ...meetings import cancel_meeting, live_organizer_meeting
from ...store import delete_item
from ...taskstate import skip_occurrence
from ..access import Right
from ..occurrences import delete_occurrence, references, resolve
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation

#: DisposalType ([MS-OXWSCORE] §2.2.5) — the DeleteType attribute's domain.
_DELETE_TYPES = frozenset({"HardDelete", "SoftDelete", "MoveToDeletedItems"})

#: The message class of a calendar item (an appointment or a meeting on a calendar). The meeting
#: MESSAGES (``IPM.Schedule.Meeting.*``) are mail, not calendar items.
_CALENDAR_ITEM_CLASS = "IPM.Appointment"

#: CalendarItemCreateOrDeleteOperationType values that queue the CANCEL
#: ([MS-OXWSMTGS] §2.2.5.2); SendToNone (or absent) deletes silently.
_SEND_ON_DELETE = frozenset({"SendOnlyToAll", "SendToAllAndSaveCopy"})


@operation("DeleteItem")
def handle_delete_item(ctx: EwsContext) -> str:
    delete_type = ctx.request.get("DeleteType", "")
    if delete_type not in _DELETE_TYPES:
        message = response_message("DeleteItem", "Error", "ErrorInvalidArgument")
        return operation_response("DeleteItem", [message])

    cancellations_unsaid = ctx.request.get("SendMeetingCancellations") is None
    send_cancellations = ctx.request.get("SendMeetingCancellations") in _SEND_ON_DELETE
    # SendToAllAndSaveCopy also files the CANCEL in the organizer's Sent Items ([MS-OXWSMTGS]).
    save_copy = ctx.request.get("SendMeetingCancellations") == "SendToAllAndSaveCopy"
    one_task_occurrence = ctx.request.get("AffectedTaskOccurrences") == "SpecifiedOccurrenceOnly"
    messages: list[str] = []
    for node in references(first_child(ctx.request, "ItemIds")):
        ref = resolve(ctx.session, ctx.mailbox, ctx.access, node, Right.WRITE)
        item = ref.item
        if item is None:
            messages.append(response_message("DeleteItem", "Error", ref.error))
            continue
        if cancellations_unsaid and item.message_class.startswith(_CALENDAR_ITEM_CLASS):
            # Deleting a calendar item says what becomes of its meeting's attendees, or it is
            # refused ([MS-OXWSCORE] 3.1.4.3 DeleteItem; [MS-OXWSMTGS] 3.1.4.3 / [MS-OXWSCDATA]
            # ErrorSendMeetingCancellationsRequired: "when the SendMeetingCancellations property
            # is missing from the request and the item to delete is a calendar item" -- any
            # calendar item, a one-off appointment and an occurrence of a series included).
            messages.append(
                response_message("DeleteItem", "Error", "ErrorSendMeetingCancellationsRequired")
            )
            continue
        if ref.occurrence is not None and ref.series is not None:
            # One occurrence of a series: an exception on the master, which stays. (DeleteType
            # does not apply -- nothing is moved or removed.) The attendees of an organizer's
            # meeting are told only when the request asks for cancellations.
            delete_occurrence(
                ctx.session,
                ctx.mailbox,
                item,
                ref.series,
                ref.occurrence,
                notify=send_cancellations,
                save_copy=save_copy,
            )
            messages.append(response_message("DeleteItem", "Success", "NoError"))
            continue
        # One occurrence of a repeating task: the task stays and moves on to the next one
        # ([MS-OXWSTASK] AffectedTaskOccurrences). The last occurrence deletes it as usual.
        if (
            one_task_occurrence
            and item.message_class.startswith("IPM.Task")
            and skip_occurrence(ctx.session, item)
        ):
            messages.append(response_message("DeleteItem", "Success", "NoError"))
            continue
        # Organizer meeting delete fan-out: CANCEL the attendees while the
        # recipient rows are still present, before the row is moved/removed —
        # and stamp the cancelled MeetingStatus so a soft-deleted meeting sits
        # in Deleted Items as cancelled, not as a live meeting.
        if send_cancellations and live_organizer_meeting(item):
            cancel_meeting(ctx.session, ctx.mailbox, item, save_copy=save_copy)
        if delete_type == "MoveToDeletedItems":
            # Into the item's own mailbox's Deleted Items (a delegate deleting from a shared
            # folder) with a NEW ItemId, as on Exchange ([MS-OXWSCORE] S01_TC20); what is already
            # in Deleted Items, or in a folder beneath it, is removed for good (Exchange moves it
            # to the dumpster there; the store keeps none, so it is a plain delete).
            itemactions.soft_delete(ctx.session, item, trash_scope="subtree")
        else:
            delete_item(ctx.session, item)
        messages.append(response_message("DeleteItem", "Success", "NoError"))
    return operation_response("DeleteItem", messages)
