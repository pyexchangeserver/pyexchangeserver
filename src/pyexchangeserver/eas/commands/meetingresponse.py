"""MeetingResponse ([MS-ASCMD] 2.2.1.11) — accept / tentative / decline an invite.

The client references a meeting-request email by CollectionId + RequestId. On
accept or tentative the server materialises the appointment in the Calendar
folder and returns its server ID as ``CalendarId`` (omitted on decline). When the
request carries ``SendResponse`` the server queues an iMIP ``METHOD:REPLY`` back
to the organizer carrying the responder's PARTSTAT (and, when ``SendResponse`` holds a
``Body``, the responder's text as the REPLY's COMMENT and the mail's body). The request may
name its meeting by ``search:LongId`` ("fid:mid") instead of CollectionId + RequestId. The
attendee-side mechanics (materialise/refresh/decline, the REPLY) are the protocol-shared helpers
in :mod:`pyexchangeserver.meetings`, also driven by the EWS response objects.

The responder's text is the one thing in a MeetingResponse that has no size of its own: it is any
size the request could be (the request body is capped at 64 MiB, not the text), and the REPLY that
carries it is composed of it (converted to plain text, written into the iCalendar COMMENT and into
the mail's body, the message read for the organizer's copy). Like the sends, the command is three
phases and the write transaction
does none of that work:

* READ (no write transaction): each Request is judged as the handler judges it
  (:func:`_resolve`), and for the ones that will mail a REPLY with a text -- or one with none whose
  title and place, the organizer's, are large (:data:`pyexchangeserver.meetings.LARGE_REPLY_FACTS`)
  -- the facts the REPLY is made of are read
  (:func:`pyexchangeserver.meetings.reply_facts`);
* COMPUTE (no session at all, in a large-message slot sized from the texts): the text converted,
  the REPLY composed and read (:func:`pyexchangeserver.meetings.prepare_reply`);
* COMMIT (the handler, in the write transaction): the answers are given as they always were, and
  the REPLY of a Request is the one prepared if it is still the message the answer would make
  (the facts read again are the facts it was made of), composed there otherwise.
"""

from __future__ import annotations

import sys
from contextlib import ExitStack
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...meetinganswers import (
    RESPONSES,
    Refusal,
    ReplyOptions,
    Response,
    answer_invitation,
    answer_precheck,
    is_recurring,
    names_an_occurrence,
)
from ...meetings import (
    LARGE_REPLY_FACTS,
    MEETING_REQUEST_CLASS,
    RESPONSE_DECLINED,
    PreparedReply,
    ReplyFacts,
    occurrence_to_answer,
    plain_text,
    prepare_reply,
    reply_facts,
    reply_facts_size,
    reply_is_stored_here,
    reply_wanted,
)
from ...smtp.submission import HUGE_SEND_BYTES, large_message_slot
from ...store import Item, Mailbox, SpecialFolder, User
from ...store.service import folder_by_role
from ..dataclasses.calendar import occurrence_named, server_sends_meeting_mail
from ..dataclasses.datatypes import parse_int
from ..protocol import version_at_least
from ..query import EasQuery
from ..wbxml import Element
from .base import (
    INSTANCE_ID_RE,
    EasContext,
    Preparer,
    ReadContext,
    command,
    folder_by_fid,
    mailbox_for,
)

MR = "MeetingResponse"

#: The most the REPLYs prepared before the transaction may come to together, as the size of their
#: texts: the first one is always prepared there, a later one only while the sum stays within this
#: (and the others are composed one at a time inside the transaction, as they always were). A
#: request of up to 64 MiB may hold a hundred Requests with a text each, and every prepared REPLY
#: stands in memory, with the message read for its copy, until the transaction has committed.
PREPARED_TOGETHER_BYTES = HUGE_SEND_BYTES

#: [MS-ASCMD] 3.1.5.10 Limiting Size of Command Requests: more than 100 Request elements are
#: all refused, each with Result Status 103 (R5650, S09_TC07); none of them is applied.
MAX_REQUESTS = 100


# UserResponse ([MS-ASCMD]) -> (Calendar ResponseType, iCalendar PARTSTAT, creates appt?)
_RESPONSES = {
    "1": RESPONSES["accept"],
    "2": RESPONSES["tentative"],
    "3": RESPONSES["decline"],
}


def _result(
    request_id: str | None,
    status: str,
    calendar_id: str | None = None,
    instance_id: str | None = None,
) -> Element:
    result = Element(MR, "Result")
    if request_id is not None:
        result.add(Element(MR, "RequestId", text=request_id))
    result.add(Element(MR, "Status", text=status))
    if calendar_id is not None:
        result.add(Element(MR, "CalendarId", text=calendar_id))
    if instance_id is not None:
        result.add(Element(MR, "InstanceId", text=instance_id))
    return result


@dataclass(frozen=True, slots=True)
class _Resolved:
    """A Request that names a meeting this user may answer, as :func:`_resolve` found it: the
    mailbox and the invitation (the message, or the attendee's calendar copy) on the session it was
    read through, the answer, and the occurrence it names, if any (``instance_id``, well-formed)."""

    request_id: str | None
    mailbox: Mailbox
    item: Item
    response: Response
    instance_id: str | None


def _respond_to_occurrence(
    ctx: EasContext, found: _Resolved, instance_id: str, options: ReplyOptions
) -> Element:
    """Answer ONE occurrence of a recurring meeting ([MS-ASCMD] 2.2.3.92.1).

    The target must be the attendee's recurring Calendar item (an email meeting request, the
    whole series, was refused before this: Status 2): a meeting that does not recur has no
    occurrences to name (Status 146, NoRecurrenceInCalendar), and the InstanceId must name an
    occurrence the series has (Status 2, as for a deleted one). The answer lands on that
    occurrence's exception (:func:`pyexchangeserver.meetinganswers.answer_invitation`) and the
    organizer gets a REPLY carrying the RECURRENCE-ID, in the form the organizer wrote it -- it is
    not an answer to the series. An occurrence that was already deleted is a nonexistent instance
    (Status 2). The InstanceId is echoed back from 16.0, where the Result may carry it.
    """
    target, request_id, response = found.item, found.request_id, found.response
    answered = answer_invitation(
        ctx.session, found.mailbox, target, response, options, instance=instance_id
    )
    if answered.refusal is Refusal.NOT_RECURRING:
        return _result(request_id, "146")
    if answered.refusal is not None:
        return _result(request_id, "2")
    echoed = instance_id if version_at_least(ctx.query.protocol_version, "16.0") else None
    declined = response.response_type == RESPONSE_DECLINED
    return _result(request_id, "1", None if declined else str(target.mid), echoed)


def _comment_source(req: Element) -> tuple[str, int | None] | None:
    """The body the client sent with the answer, as it was written: ``(Data, Type)``, or None when
    there is none (no ``SendResponse``, no ``Body``, no ``Data``, or an empty one). The text is the
    request's own string: nothing is copied."""
    send = req.find("SendResponse")
    body = send.find("Body") if send is not None else None
    data = body.find("Data") if body is not None else None
    if body is None or data is None or not data.text:
        return None
    type_el = body.find("Type")
    kind = parse_int(type_el.text, default=1) if type_el is not None else 1
    return data.text, kind


def _plain_comment(source: tuple[str, int | None]) -> str:
    """The text of a body :func:`_comment_source` found, as plain text."""
    text, kind = source
    return plain_text(text, kind).strip()


def _response_comment(req: Element) -> str:
    """The text the client wants the organizer to read with the answer, as plain text.

    [MS-ASCMD] 2.2.3.163: "If a SendResponse node is present with an airsyncbase:Body element,
    the email will include the specified body." A Type 1 (plain text) body is the text itself; a
    Type 2 (HTML) one is shown as the text it renders to. Empty when there is none.
    """
    source = _comment_source(req)
    return "" if source is None else _plain_comment(source)


def _long_id_target(long_id: str) -> tuple[int, int] | None:
    """The ``(CollectionId, RequestId)`` a Search result's ``LongId`` (``fid:mid``) stands for."""
    fid_text, sep, mid_text = long_id.partition(":")
    fid, mid = parse_int(fid_text), parse_int(mid_text)
    return (fid, mid) if sep and fid is not None and mid is not None else None


def _server_replies(query: EasQuery, mailbox: Mailbox, target: Item) -> bool:
    """Whether the server sends the organizer the iMIP REPLY for this response.

    Only from 16.0 ([MS-ASCMD] 2.2.1.11, 3.1.5.6): before that the client sends its own reply
    with SendMail, so a second one from the server would answer twice. Then: the organizer wants
    one (:func:`~pyexchangeserver.meetings.reply_wanted`; an absent value means an older invite,
    so notify) -- see the long note in :func:`_process_request` for why the client's own
    ``SendResponse`` is not what decides it. An invitation that asked for no responses
    ([MS-OXOCAL] 3.1.4.8.4: the client SHOULD NOT send one) is answered locally and the organizer
    is mailed nothing, whether or not the request carries ``SendResponse``.
    """
    if not server_sends_meeting_mail(query.protocol_version):
        return False
    return reply_wanted(mailbox, target)


def _reply_options(
    ctx: EasContext, req: Element, found: _Resolved, prepared: PreparedReply | None
) -> ReplyOptions:
    """What the answer tells the organizer: the REPLY when the server sends it
    (:func:`_server_replies`), with the client's own words as its COMMENT and this device as the
    one that asked. ``prepared`` is the REPLY composed before the transaction, if there is one for
    this Request; its comment is the text the Request carries, made plain. A REPLY that is not sent
    has no use for the words, and they are not read (a text of megabytes was made plain, inside the
    transaction, to be thrown away)."""
    send = _server_replies(ctx.query, found.mailbox, found.item)
    if prepared is not None:
        words = prepared.comment
    elif send:
        words = _response_comment(req)
    else:
        words = ""
    return ReplyOptions(send=send, comment=words, device_id=ctx.device.id, prepared=prepared)


def _retired_request(session: Session, mailbox: Mailbox, mid: int) -> Item | None:
    """The meeting-request email with this mid if it sits in Deleted Items, else None."""
    deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
    if deleted is None:
        return None
    item = session.scalar(select(Item).where(Item.folder_id == deleted.id, Item.mid == mid))
    if item is not None and item.message_class.startswith(MEETING_REQUEST_CLASS):
        return item
    return None


def _resolve(session: Session, user: User, req: Element) -> Element | _Resolved:
    """What a Request names, judged as it always was, before anything is written: the Result that
    answers it with a Status (an element), or the meeting it answers (:class:`_Resolved`).

    Reads only, so the transport's read step can ask it too, to find the REPLYs that will have to be
    made (:func:`_read_step`); the handler asks it again in the write transaction, where the
    answer is the one that counts.
    """
    user_response = req.find("UserResponse")
    request_el = req.find("RequestId")
    collection_el = req.find("CollectionId")
    request_id = request_el.text if request_el is not None else None

    mapping = _RESPONSES.get(user_response.text) if user_response is not None else None
    # InstanceId ([MS-ASCMD] 2.2.3.92.1) answers one occurrence. Present-but-empty is "null"
    # (Status 2). Whether a value is well-formed is judged once the target is known (below): an
    # InstanceId aimed at an email meeting request is Status 2 whatever it says.
    instance_el = req.find("InstanceId")
    if instance_el is not None and not instance_el.text:
        return _result(request_id, "2")
    # Guard the ids: a non-numeric CollectionId/RequestId must degrade to Status 2,
    # never raise (which would 500 the whole command for one bad Request).
    fid = parse_int(collection_el.text) if collection_el is not None else None
    mid = parse_int(request_id)
    # search:LongId ([MS-ASCMD] 2.2.3.98.2) names the request a Search result listed, in place of
    # CollectionId + RequestId ("fid:mid", as search.py hands it out).
    long_el = req.find("LongId")
    if collection_el is None and request_el is None and long_el is not None and long_el.text:
        target = _long_id_target(long_el.text.strip())
        if target is not None:
            fid, mid = target
    if mapping is None or mid is None or fid is None:
        return _result(request_id, "2")  # invalid meeting response request
    response = mapping

    mailbox = mailbox_for(session, user)
    folder = folder_by_fid(session, mailbox, fid)
    request_item = (
        session.scalar(select(Item).where(Item.folder_id == folder.id, Item.mid == mid))
        if folder is not None
        else None
    )
    if request_item is None:
        # A request this server already retired (answered, so moved to Deleted Items) is still
        # answerable under the id the client holds: a retry after a lost response, or a change
        # of mind, must not turn into "invalid request" just because the message has left the
        # Inbox. The mid is stable across that move.
        request_item = _retired_request(session, mailbox, mid)
    # Status 2 when the target is not an attendee's meeting -- a plain mail, or the
    # organizer's own appointment (an organizer cannot respond to their own
    # meeting) ([MS-ASCMD] 2.2.3.177.9) -- or a request a newer version of the meeting has
    # replaced (the calendar copy already stands at a later SEQUENCE): [MS-OXOCAL] 3.1.4.8.1 --
    # accepting or declining an out-of-date Meeting Update leaves the Meeting object alone and
    # sends no Meeting Response. MS-ASCMD has no status for it; Status 2 ("Stop sending the item.
    # This is not a transient condition") is the one that says the request cannot be answered.
    # An InstanceId aimed at an email meeting request is Status 2 whatever it says: the request is
    # the whole series, it has no instances to name ("specifies an email meeting request item",
    # R4185/R4186) -- not a format complaint, which is for the Calendar item an occurrence is
    # answered on.
    naming_instance = instance_el is not None and bool(instance_el.text)
    if request_item is None or (
        answer_precheck(request_item, naming_occurrence=naming_instance) is not None
    ):
        return _result(request_id, "2")
    if instance_el is not None and instance_el.text:
        named = occurrence_named(request_item, instance_el.text)
        if named is not None and INSTANCE_ID_RE.fullmatch(named) is None:
            # Not a UTC dateTime with the punctuation: Status 104 (R3195). (A single day named as
            # such is the item itself, however its name is written: a phone writes it without.)
            return _result(request_id, "104")
        return _Resolved(request_id, mailbox, request_item, response, named)
    return _Resolved(request_id, mailbox, request_item, response, None)


def _process_request(ctx: EasContext, req: Element, prepared: PreparedReply | None) -> Element:
    """One Request answered: what it names (:func:`_resolve`), then the answer, with the REPLY it
    sends to the organizer. ``prepared`` is the REPLY composed before the transaction for this
    Request, if there is one (:func:`_read_step`); it is used when it is still the message the
    answer would make (:func:`pyexchangeserver.meetings.enqueue_reply`)."""
    found = _resolve(ctx.session, ctx.user, req)
    if isinstance(found, Element):
        return found
    options = _reply_options(ctx, req, found, prepared)
    if found.instance_id is not None:
        return _respond_to_occurrence(ctx, found, found.instance_id, options)
    request_id, mailbox, request_item = found.request_id, found.mailbox, found.item

    # [MS-ASCMD] §2.2.3.163 reads literally as "no SendResponse => no email" — but a
    # real iPhone (iOS 26.5.2, EAS 16.1) accepting an invite sends ONLY UserResponse/
    # CollectionId/RequestId, never SendResponse (field-captured, 27 bytes on the
    # wire). The organizer had set ATTENDEE;RSVP=TRUE and X-MICROSOFT-
    # ISRESPONSEREQUESTED:TRUE, so a strict SendResponse-only gate silently strands
    # every iPhone accept — the organizer never learns the meeting was accepted. Our
    # EWS path (ews/operations/createitem.py) already calls enqueue_reply
    # unconditionally, so macOS/EWS clients were never affected — only EAS. So the
    # invite itself decides: the organizer is mailed the answer when the stored invite
    # requested a response (eas:Calendar:ResponseRequested != "0"; absent means an
    # older/unparsed invite, and the safe default is to notify), SendResponse or not --
    # and is NOT mailed when it asked for none, SendResponse or not ([MS-OXOCAL]
    # 3.1.4.8.4: the client SHOULD NOT send a Meeting Response then; the SendResponse Body
    # still rides a REPLY that is sent).
    answered = answer_invitation(ctx.session, mailbox, request_item, found.response, options)
    if answered.refusal is not None:  # (Status 2; judged before anything was written, F13)
        return _result(request_id, "2")
    # An answered invitation leaves the Inbox: Exchange removes the request once the user has
    # accepted, tentatively accepted or declined it, and an invitation left behind stays bold and
    # badged on iOS and macOS (field-reported 2026-07-31, when it was only marked read). It is
    # MOVED to Deleted Items -- recoverable. The spec text is silent ([MS-ASCMD] 2.2.1.11 covers
    # only the organizer notification), but MS-ASCMD S09_TC02 asserts the move, and it is what
    # Exchange does. This reverses the earlier "mark read, don't delete" choice on purpose
    # (owner-approved). This moves the request EMAIL; a Calendar copy (also
    # respondable, see meetings.is_respondable) is not a message -- its answer is handled by
    # answer_invitation, which also retires the request(s) waiting in the Inbox for that UID (the
    # iPhone's Calendar app answers on the CALENDAR copy: RequestId is the event, not the message).
    return _result(request_id, "1", str(answered.copy.mid) if answered.copy else None)


@dataclass(frozen=True, slots=True)
class _Reply:
    """One Request's REPLY, read: which Request (``index``, its place among the ``Request``
    elements), what the REPLY is made of apart from the text (``facts``), the text as the client
    wrote it (``text`` and its body ``kind``) and whether a copy of the message will be stored
    here (``stored``), which is whether it is read once it is made."""

    index: int
    facts: ReplyFacts
    text: str
    kind: int | None
    stored: bool


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the READ step found: the REPLYs worth preparing before the transaction."""

    replies: tuple[_Reply, ...]


@dataclass(slots=True)
class _Prepared:
    """What the COMPUTE step made: the REPLY of each Request prepared, by the Request's index. The
    handler takes each out as it uses it, so that a REPLY is let go of once it is stored."""

    replies: dict[int, PreparedReply]


def _requests_of(request: Element | None) -> list[Element]:
    """The ``Request`` elements of the command, in the order they are answered."""
    return [] if request is None else [req for req in request.children if req.tag == "Request"]


def _read_step(rc: ReadContext) -> _Facts | None:
    """READ, before the write transaction: the Requests whose answer mails the organizer a REPLY
    that carries the responder's text, and what each REPLY is made of apart from the text.

    Every Request is judged as the handler judges it (:func:`_resolve`, then whether the server
    sends the REPLY at all: :func:`_server_replies`), so that what is prepared is what the handler
    will ask for; one the handler would answer with a Status, or answer without a REPLY, or whose
    REPLY has no text, is left to the handler, which does for it exactly what it always did. (A text
    is the only part of a REPLY that has no bound of its own: the rest is the meeting as the
    invitation stored it.) An answer given to one occurrence is read as the handler will make it:
    a copy that does not repeat, an instant the series does not have and an occurrence deleted
    already are refusals the handler gives, and nothing is prepared for them.

    The REPLYs are prepared one after another while their texts together stay within
    :data:`PREPARED_TOGETHER_BYTES`; the first is always prepared. A later one is left to the
    handler, which composes it in its transaction, as it always did.
    """
    requests = _requests_of(rc.request)
    if not requests or len(requests) > MAX_REQUESTS:
        return None
    if not server_sends_meeting_mail(rc.query.protocol_version):
        return None
    replies: list[_Reply] = []
    together = 0
    for index, req in enumerate(requests):
        source = _comment_source(req)
        try:
            read = _reply_of(rc, req)
        except Exception:  # noqa: BLE001 - a guess: the handler meets what it cannot read
            continue  # (and answers as it always did: a Request is never turned into an error here)
        if read is None:
            continue
        facts, stored = read
        if source is None:
            # No text of the responder's: the REPLY is made of the invitation's title and place,
            # which are the organizer's. Prepared like one with a text when they are large.
            if reply_facts_size(facts) < LARGE_REPLY_FACTS:
                continue
            source = ("", None)
        size = sys.getsizeof(source[0]) + reply_facts_size(facts)
        if replies and together + size > PREPARED_TOGETHER_BYTES:
            continue
        together += size
        replies.append(_Reply(index, facts, source[0], source[1], stored))
    return _Facts(tuple(replies)) if replies else None


def _reply_of(rc: ReadContext, req: Element) -> tuple[ReplyFacts, bool] | None:
    """What the REPLY of one Request is made of, and whether a copy of it will be stored here; None
    when the handler would not mail one (it answers the Request with a Status, the server does not
    send the REPLY, the invitation names no organizer)."""
    found = _resolve(rc.session, rc.user, req)
    if isinstance(found, Element) or not _server_replies(rc.query, found.mailbox, found.item):
        return None
    item = found.item
    occurrence = None
    if found.instance_id is not None:
        if not is_recurring(item) or not names_an_occurrence(item, found.instance_id):
            return None
        occurrence = occurrence_to_answer(item, found.instance_id)
        if occurrence is None:
            return None
    facts = reply_facts(found.mailbox, item, found.response.partstat, occurrence=occurrence)
    if facts is None:
        return None
    return facts, reply_is_stored_here(rc.session, facts)


def _slot_size(facts: _Facts) -> int:
    """The size the REPLYs' large-send slot is taken by: their texts' memory, as the request holds
    them, and the title and place they say. What the transport waits for the slot by, on the event
    loop, before the compute step."""
    return sum(sys.getsizeof(r.text) + reply_facts_size(r.facts) for r in facts.replies)


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE, before the write transaction and with no session at all: each text made plain and
    its REPLY composed and, when a copy of it will be stored here, read.

    The slot comes first, as for every send, sized by the texts (:func:`_slot_size`): a REPLY of 1
    MiB or more waits for one of the two large-send slots, so that texts of tens of MiB are
    converted, composed and read two at a time at most, however many are sent, and while no write
    transaction is open. The transport waits for it on the event loop (``weigh``), and this finds
    the thread inside it; the slot is entered on ``held``, which gives it back only when the write
    transaction is over.
    """
    held.enter_context(large_message_slot(_slot_size(facts)))
    prepared: dict[int, PreparedReply] = {}
    for reply in facts.replies:
        comment = _plain_comment((reply.text, reply.kind))
        prepared[reply.index] = prepare_reply(reply.facts, comment, read=reply.stored)
    return _Prepared(prepared)


#: What the transport runs before the write transaction of the command (module docstring).
MEETING_RESPONSE_PREPARER = Preparer(read=_read_step, compute=_compute_step, weigh=_slot_size)


@command("MeetingResponse", preparer=MEETING_RESPONSE_PREPARER)
def handle_meeting_response(ctx: EasContext) -> Element | None:
    request = ctx.request
    if request is None:
        return None
    response = Element(MR, "MeetingResponse")
    requests = _requests_of(request)
    if len(requests) > MAX_REQUESTS:
        for req in requests:
            id_el = req.find("RequestId")
            response.add(_result(id_el.text if id_el is not None else None, "103"))
        return response
    prepared = ctx.prepared.replies if isinstance(ctx.prepared, _Prepared) else {}
    for index, req in enumerate(requests):
        response.add(_process_request(ctx, req, prepared.pop(index, None)))
    return response
