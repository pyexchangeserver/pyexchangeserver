"""Answering an invitation: Accept, Maybe or Decline, for the whole meeting or one occurrence.

The iPhone (EAS ``MeetingResponse``), the Mac (EWS ``AcceptItem`` / ``TentativelyAcceptItem`` /
``DeclineItem``) and the web (the Invitations list, the event panel, the Mail bar) each used to
carry their own copy of the same sequence over the :mod:`pyexchangeserver.meetings` helpers.
It lives here once; what stays in each front-end is the wire (ids, status codes, the
disposition, the comment's source, the messages) and the order in which its own refusals are
judged around the two shared calls:

1. :func:`answer_precheck`: the target is a meeting an attendee may answer
   (:func:`~pyexchangeserver.meetings.is_respondable`), is not a request a newer version of the
   meeting has replaced (:func:`request_is_out_of_date`, [MS-OXOCAL] 3.1.4.8.1), and an occurrence
   is not being named over an invitation MESSAGE (the message is the whole series);
2. :func:`answer_invitation`: one occurrence of the attendee's recurring copy
   (:func:`~pyexchangeserver.meetings.answer_occurrence`), or the whole meeting in the one order
   all three front-ends write: the organizer's REPLY (and a COUNTER), the request leaves the Inbox
   (:func:`~pyexchangeserver.meetings.retire_meeting_request`), the calendar copy is removed or
   made, and an answer given on the calendar copy retires the requests waiting in the Inbox.

Every refusal is judged before the first write, so a refused answer leaves everything as it was.
This module reads time only through :mod:`pyexchangeserver.meetings` and imports no protocol or
web package.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import NamedTuple

from sqlalchemy.orm import Session

from .content.recurrence import canonical_instance_id, parse_instant
from .delivery import meeting_message_is_out_of_date, orphan_instance, standing_days_of
from .meetings import (
    MEETING_REQUEST_CLASS,
    RECURRENCE_KEY,
    PreparedReply,
    answer_occurrence,
    calendar_prop,
    decline_appointment,
    enqueue_counter,
    enqueue_reply,
    is_respondable,
    materialise_appointment,
    retire_invitations_for,
    retire_meeting_request,
)
from .occurrences import names_occurrence, series_of
from .store import Folder, Item, Mailbox, SpecialFolder
from .store.service import folder_by_role


class Response(NamedTuple):
    """One of the three answers: the Calendar ``ResponseType`` it records, the iCalendar PARTSTAT
    the REPLY carries, and whether it makes (or refreshes) the attendee's calendar copy."""

    response_type: int
    partstat: str
    makes_copy: bool


#: The answers by name, the EAS ``UserResponse`` values 1, 2, 3 (each front-end keys them its own
#: way: ``"1"``, ``AcceptItem``, ``accept``).
RESPONSES = {
    "accept": Response(3, "ACCEPTED", True),
    "tentative": Response(2, "TENTATIVE", True),
    "decline": Response(4, "DECLINED", False),
}


class Refusal(StrEnum):
    """Why an answer was not given; the front-end words it its own way (a status, an error code, a
    message). Nothing has been written when one is returned."""

    NOT_RESPONDABLE = "not-respondable"  # plain mail, or the organizer's own appointment
    OUT_OF_DATE = "out-of-date"  # a newer version of the meeting has been sent
    OCCURRENCE_ON_REQUEST = "occurrence-on-request"  # an invitation message holds no occurrences
    NOT_RECURRING = "not-recurring"  # the copy does not repeat: no occurrence to answer
    NOT_AN_OCCURRENCE = "not-an-occurrence"  # an instant the series does not have
    OCCURRENCE_DELETED = "occurrence-deleted"  # the occurrence was deleted already
    NO_TIMES = "no-times"  # an accept cannot make an appointment without its times
    NO_CALENDAR = "no-calendar"  # no calendar folder to put the copy in


@dataclass(frozen=True, slots=True)
class ReplyOptions:
    """What the answer tells the organizer. ``send`` is whether the REPLY is mailed (the caller
    has already decided whether the organizer wants one, ``meetings.reply_wanted``); ``save_to``
    files the responder's own copy of it (EWS dispositions); ``counter`` is a ``(start, end)``
    new-time proposal that rides along (only with ``send``)."""

    send: bool
    comment: str = ""
    save_to: Folder | None = None
    device_id: int | None = None
    counter: tuple[str, str] | None = None
    #: The REPLY composed before the transaction, which
    #: :func:`~pyexchangeserver.meetings.enqueue_reply` stores if it is still the message it would
    #: make. It is made of the comment, so ``comment`` is the one it was made of.
    prepared: PreparedReply | None = None


@dataclass(frozen=True, slots=True)
class AnswerOutcome:
    """The refusal, or what the answer made: the attendee's calendar ``copy`` after an accept or
    a maybe for the whole meeting (None for a decline or an occurrence), and for an occurrence the
    canonical ``instance_id`` it was recorded under."""

    refusal: Refusal | None = None
    copy: Item | None = None
    instance_id: str | None = None

    @property
    def answered(self) -> bool:
        return self.refusal is None


def request_is_out_of_date(item: Item) -> bool:
    """Whether ``item`` is a meeting request MESSAGE a newer version of the meeting has replaced.

    [MS-OXOCAL] 3.1.4.8.1: accepting, tentatively accepting or declining an out-of-date Meeting
    Update does not modify the Meeting object and sends no Meeting Response. An answer given on
    the calendar copy is never out of date: the copy is the Meeting object. Also what
    ``email2:MeetingMessageType`` 4 reads ([MS-ASEMAIL] 2.2.2.47).
    """
    return item.message_class.startswith(MEETING_REQUEST_CLASS) and (
        meeting_message_is_out_of_date(item)
    )


def is_recurring(item: Item) -> bool:
    """Whether the copy ``item`` stores a recurrence pattern (one this server may not expand)."""
    return any(p.prop_key == RECURRENCE_KEY and p.value_text for p in item.properties)


def names_an_occurrence(item: Item, instance_id: str) -> bool:
    """Whether ``instance_id`` (compact UTC) names an occurrence of the recurring copy ``item``:
    one its pattern puts there, or one with an exception of its own. A made-up
    instant would be stored as an exception, mailed to the organizer as a RECURRENCE-ID and later
    served to a device as an InstanceId. A pattern this server cannot expand has nothing to judge
    it by, and an instant at the edge of the calendar cannot be placed: both are "not an
    occurrence". (:func:`pyexchangeserver.meetings._is_occurrence_of` is the organizer's rule for
    a REPLY's RECURRENCE-ID, which takes ids as they come from a series it cannot expand.)"""
    instant = parse_instant(instance_id)
    series = series_of(item)
    if instant is None or series is None:
        return False
    return names_occurrence(series, instant)


def answer_precheck(target: Item, *, naming_occurrence: bool) -> Refusal | None:
    """The refusals common to every front-end, in the order they are judged: not a meeting to
    answer, out of date, an occurrence named over an invitation message. A front-end's own checks
    (a format, a folder, a disposition) go before, between or after these as its protocol says."""
    if not is_respondable(target):
        return Refusal.NOT_RESPONDABLE
    if request_is_out_of_date(target):
        return Refusal.OUT_OF_DATE
    if naming_occurrence and target.message_class.startswith(MEETING_REQUEST_CLASS):
        return Refusal.OCCURRENCE_ON_REQUEST
    return None


def answer_invitation(
    session: Session,
    mailbox: Mailbox,
    target: Item,
    response: Response,
    reply: ReplyOptions,
    *,
    instance: str | None = None,
) -> AnswerOutcome:
    """Record the answer ``response`` to ``target`` (an invitation message or the attendee's
    calendar copy that :func:`answer_precheck` let through) and tell the organizer as ``reply``
    says. ``instance`` (compact UTC) names ONE occurrence of the recurring copy.

    One occurrence: the copy must repeat, the instant must be an occurrence of it, and the answer
    lands on that occurrence's exception (:func:`~pyexchangeserver.meetings.answer_occurrence`).

    The whole meeting: an accept or a maybe makes a valid appointment, which needs both times and
    a calendar to put it in (refused here, before anything is written, MS-ASCAL).
    Then the REPLY (only when it is mailed or filed: ``reply.send`` or ``reply.save_to``), the
    COUNTER, the request leaves the Inbox, a decline removes the calendar copy (an accept or maybe
    makes or refreshes it), and an answer given on the calendar copy retires the requests waiting
    in the Inbox for that meeting -- for that very day, where the copy is one single day of a
    series (:func:`~pyexchangeserver.delivery.orphan_instance`): the invitations to other days
    wait for answers of their own. Whether the target is the calendar copy, its UID and its day
    are read once, before any write (a decline removes the copy). ``instance`` may name the day
    such a copy is: that is the copy itself.

    An invitation that names several single days is answered for each that still stands
    (:func:`~pyexchangeserver.delivery.standing_days_of`): every one has a REPLY and a calendar copy
    of its own.
    """
    response_type, partstat, makes_copy = response
    counter = reply.counter if reply.send else None
    if instance is not None and orphan_instance(target) == canonical_instance_id(instance):
        instance = None
    if instance is not None:
        if target.message_class.startswith(MEETING_REQUEST_CLASS):
            return AnswerOutcome(Refusal.OCCURRENCE_ON_REQUEST)
        if not is_recurring(target):
            return AnswerOutcome(Refusal.NOT_RECURRING)
        if not names_an_occurrence(target, instance):
            return AnswerOutcome(Refusal.NOT_AN_OCCURRENCE)
        canonical = answer_occurrence(
            session,
            mailbox,
            target,
            instance,
            response_type,
            partstat,
            send_reply=reply.send,
            device_id=reply.device_id,
            counter=counter,
            comment=reply.comment,
            reply_save_to=reply.save_to,
            prepared=reply.prepared,
        )
        if canonical is None:
            return AnswerOutcome(Refusal.OCCURRENCE_DELETED)
        return AnswerOutcome(instance_id=canonical)

    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    if makes_copy and (
        calendar_prop(target, "StartTime") is None or calendar_prop(target, "EndTime") is None
    ):
        return AnswerOutcome(Refusal.NO_TIMES)
    if makes_copy and calendar is None:  # pragma: no cover - default folders always exist
        return AnswerOutcome(Refusal.NO_CALENDAR)
    from_calendar = not target.message_class.startswith(MEETING_REQUEST_CLASS)
    uid, day = calendar_prop(target, "UID"), orphan_instance(target)
    invited = standing_days_of(target)
    if reply.send or reply.save_to is not None:
        for one in invited:
            enqueue_reply(
                session,
                mailbox,
                target,
                partstat,
                device_id=reply.device_id,
                comment=reply.comment,
                send=reply.send,
                save_to=reply.save_to,
                prepared=reply.prepared if len(invited) == 1 else None,
                day=one if one is not target else None,
            )
    if counter is not None:
        enqueue_counter(
            session, mailbox, target, *counter, device_id=reply.device_id, partstat=partstat
        )
    retire_meeting_request(session, mailbox, target)
    copy: Item | None = None
    for one in invited:
        if not makes_copy:
            decline_appointment(session, calendar, one)
        elif calendar_prop(one, "StartTime") and calendar_prop(one, "EndTime"):
            assert calendar is not None  # (refused above without one)
            made = materialise_appointment(session, calendar, one, response_type)
            copy = copy or made
    if from_calendar:
        retire_invitations_for(session, mailbox, uid, day)
    return AnswerOutcome(copy=copy)
