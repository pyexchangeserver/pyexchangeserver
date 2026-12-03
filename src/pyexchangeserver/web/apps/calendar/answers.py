"""Answering an invitation: Accept, Maybe or Decline, with or without a reply to the organizer.

The web's side of the one answering path the iPhone (EAS ``MeetingResponse``) and the Mac (EWS
response objects) share, :mod:`pyexchangeserver.meetinganswers`, held to them by the
parity tests. What is the web's own is the target, the refusals' wording and the REPLY decision:

1. the target is the meeting request message in a mail folder (the Inbox; Deleted Items once it
   was answered: the id is stable across that move; a folder a rule filed it in -- EAS takes the
   folder from the client, the web finds the message by its id; not Sent Items, Drafts or the
   Outbox, which hold the user's own requests) or the attendee's own calendar copy; anything else
   -- a plain mail, the organizer's own appointment -- is not answerable;
2. ``meetinganswers.answer_precheck``: a request a newer version of the meeting has replaced is
   refused and changes nothing;
3. the organizer's REPLY is queued only when the person chose to reply AND the organizer wants
   answers (``reply_wanted``: an invitation that asked for none is answered locally and mails
   nobody); the person's own words ride it as the COMMENT;
4. ``meetinganswers.answer_invitation``: the REPLY, the request message leaves the Inbox, a
   decline removes the calendar copy and an accept or maybe makes or refreshes it -- refused up
   front when the request lost its times, so the web leaves everything as it was -- and an answer
   given on the calendar copy retires the requests waiting in the Inbox for that meeting too.

One occurrence of an attendee's recurring copy lands on that occurrence's exception (the REPLY
carries its RECURRENCE-ID). The key must be an instant that IS an occurrence of the series (EAS
refuses only a malformed one, Status 104; the web also refuses a well-formed instant the series
does not have).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .... import meetinganswers
from ....meetinganswers import Refusal, ReplyOptions
from ....meetings import (
    MEETING_REQUEST_CLASS,
    RESPONSE_DECLINED,
    reply_wanted,
)
from ....store import Folder, Item, Mailbox, SpecialFolder
from .model import APPOINTMENT_CLASS, CALENDAR_CLASS

#: The folders that hold what the user sent: a meeting request there is theirs, not an invitation.
_OUTGOING = frozenset(
    {SpecialFolder.SENT.value, SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value}
)


_NO_OCCURRENCES = "Only an event that repeats has occurrences to answer."


@dataclass(frozen=True, slots=True)
class AnswerResult:
    """``answered``; ``not-found`` (no such invitation in this mailbox, or the occurrence is
    gone); ``refused`` (``message`` says why: not answerable, out of date, no times)."""

    status: str
    message: str = ""
    #: The attendee's calendar copy after an accept or maybe.
    mid: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "answered"


def _target(session: Session, mailbox_id: int, mid: int) -> Item | None:
    """The item an answer is about: a meeting request in the Inbox or Deleted Items, or an
    appointment in one of the mailbox's calendars."""
    item = session.scalar(
        select(Item)
        .where(Item.mailbox_id == mailbox_id, Item.mid == mid)
        .options(selectinload(Item.properties), selectinload(Item.recipients))
    )
    if item is None:
        return None
    folder = session.get(Folder, item.folder_id)
    if folder is None:
        return None
    if item.message_class.startswith(MEETING_REQUEST_CLASS):
        # Any mail folder, like EAS (a rule may have filed the request in a folder of its own, and
        # Mail's bar offers the answer wherever the request is read) -- but not the user's own
        # outgoing mail: the request they sent as an organizer is no invitation to answer.
        mail = not (folder.folder_class or "").startswith(CALENDAR_CLASS)
        return item if mail and folder.special_role not in _OUTGOING else None
    if item.message_class.startswith(APPOINTMENT_CLASS) and (
        (folder.folder_class or "").startswith(CALENDAR_CLASS)
    ):
        return item
    return None


def answer_meeting(
    session: Session,
    mailbox_id: int,
    mid: int,
    response: str,
    *,
    send_reply: bool,
    comment: str = "",
    instance: str = "",
) -> AnswerResult:
    """Answer the invitation ``mid`` (see the module docstring); ``instance`` names ONE occurrence
    of the attendee's recurring copy."""
    wanted = meetinganswers.RESPONSES.get(response)
    mailbox = session.get(Mailbox, mailbox_id)
    request = _target(session, mailbox_id, mid)
    if request is None or mailbox is None:
        return AnswerResult("not-found", "This invitation is no longer there.")
    if wanted is None:
        return AnswerResult("refused", "Choose Accept, Maybe or Decline.")
    refusal = meetinganswers.answer_precheck(request, naming_occurrence=bool(instance))
    if refusal is Refusal.NOT_RESPONDABLE:
        return AnswerResult("refused", "This is not an invitation you can answer.")
    if refusal is Refusal.OUT_OF_DATE:
        return AnswerResult(
            "refused", "A newer version of this meeting has been sent. Answer that one."
        )
    if refusal is not None:  # an occurrence named over an invitation message
        return AnswerResult("refused", _NO_OCCURRENCES)
    answered = meetinganswers.answer_invitation(
        session,
        mailbox,
        request,
        wanted,
        ReplyOptions(send=send_reply and reply_wanted(mailbox, request), comment=comment),
        instance=instance or None,
    )
    if answered.refusal is Refusal.NOT_RECURRING:
        return AnswerResult("refused", _NO_OCCURRENCES)
    if answered.refusal is Refusal.NOT_AN_OCCURRENCE:
        return AnswerResult("not-found", "That occurrence is not part of this event.")
    if answered.refusal is Refusal.OCCURRENCE_DELETED:
        return AnswerResult("not-found", "That occurrence was deleted.")
    if answered.refusal is Refusal.NO_TIMES:
        return AnswerResult("refused", "This invitation has no time, so it cannot be accepted.")
    if answered.refusal is not None:  # NO_CALENDAR
        return AnswerResult("not-found", "There is no calendar to put it in.")
    if instance:
        declined = wanted.response_type == RESPONSE_DECLINED
        return AnswerResult("answered", mid=None if declined else mid)
    if answered.copy is None:
        return AnswerResult("answered")
    session.flush()
    return AnswerResult("answered", mid=answered.copy.mid)
