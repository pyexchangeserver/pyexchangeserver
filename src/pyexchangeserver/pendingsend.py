"""A rule's forward, redirect or reply: recorded by the delivery, composed after it.

A matched forward, forward-as-attachment, redirect or reply-with-template used to be composed and
submitted inside the delivery's write transaction, by :func:`~pyexchangeserver.smtp.submission.
submit`: SQLite's one write lock was held for the whole composition (a 23 MiB message held it 3.6 s
before this change, and 20 s on a loaded box). Now the rule engine
(:mod:`pyexchangeserver.rules.engine`) decides everything it always decided, inside the transaction
and against the same state, and then only **records** the send: an outbound row in the state
``composing`` (``mime_blob`` is ``b""``, ``envelope_to`` is ``[]``) whose ``compose_spec`` column
says what to compose (:class:`ComposeSpec`), and a :class:`PendingSend` that holds the bytes the
delivery still has.

The message is composed after the delivery commits, outside the lock, by whoever gets there
first, and **exactly one of them does**:

* the caller of the delivery, in its own thread right after its commit
  (:func:`compose_pending_sends`: inbound SMTP, an authenticated submission, an EAS or EWS send
  whose local delivery fired a recipient's rule), from the bytes it holds, with the engine's own
  builders. The web's Send does the same from another thread: its commit runs in a write function
  whose transaction ends only when the function has returned, so it hands the sends it recorded
  out in its outcome (``SendOutcome.recorded``) and the route composes them on the web's executor
  once the write has returned (:func:`compose_sends`, through ``DbWork.settle``);
* the relay's next pass (:func:`compose_stored_send`), for a row nobody composed (a stopped server,
  a failure after the commit, a caller that has no composing step), from the stored message read by
  the source item's id.

**The claim.** Composing takes a long time and must never run twice, so it is claimed first, in
one UPDATE with the state in its WHERE, before anything is built (:func:`_claim`). The claim moves
``next_attempt_at`` to the end of a lease (:data:`LEASE`) and counts itself in ``attempts``. The
delivery's own caller may claim at once, because it recorded the row and knows its spec (the spec
carries a token, so a stale record can never claim another delivery's row that reused the id of a
rolled-back one); the relay claims only a row that is due, which is one whose grace
(:data:`GRACE`, from the recording) or lease has run out, so it does not race the caller that is
about to compose it from memory. The fill, in the short write transaction at the end, checks that
the row is still ``composing`` and still this claim's (its ``attempts``), and does nothing
otherwise: a claimer that lost its lease to the relay (it took longer than :data:`LEASE`) wastes
its work, and cannot send twice. A claim that dies with the process is taken over when its lease
runs out. After :data:`MAX_ATTEMPTS` claims of one row it is failed.

**What the claimer does** (:func:`_run`), as :func:`~pyexchangeserver.smtp.auth.submit_as` does for
a send: hold a large-message slot first (waiting for it, outside any transaction and on the event
loop, as steps, unless the thread is already inside the delivery's own), compose, read what the
envelope needs in a short read,
prepare the wire message (the redirect's ARC seal, which hashes the whole message, is made there),
and fill the row in one short write transaction: the local recipients get their copy
(``hooks=False``: a local target's own rules never fire on it), the others are queued for relay.

**When there is nothing to send.** The source message is gone (deleted since), or the template of a
reply is, or the mailbox: the row ends ``failed`` with the reason in ``last_error``, and nothing is
sent. Today's code composed inside the delivery's transaction, so the message could never be gone,
and a deletion made after the commit did not recall the forward already queued: only a row left
for the relay (a stopped server) can meet this. A message that cannot be composed at all (the
builders raise) also ends ``failed``; the delivery, which had committed, is unaffected, and so are
the rule's other actions. A transient error (the database is busy) is retried later.

**The previous release** (what a failed deploy or a rollback runs) has no ``compose_spec`` and
ignores the column, and a ``composing`` row waits for the release that composes it. Every query of
the table it makes: the relay's ``_load_due`` (``state = 'queued'``) and its reads by id of the rows
that query found (``_read_blob``, ``_settle``, ``_generate_dsn``, the streamed ``BlobSource``);
EAS SendMail's ClientId look-up (``device_id`` and ``client_id``, both NULL on a rule's row);
``remove_devices``' UPDATE by ``device_id``; ``empty-mailbox``'s counts and its DELETE of QUEUED
rows; the inserts of the iMIP, OOF, SRS-relay and submission code, which name their columns; and
the monitor's counts by state (``deployment/ops``). None of them builds an ``OutboundState`` from
a stored state (the column is a plain string), so none fails on ``composing``, and none selects
the new column.

**The meeting fan-out and the OOF reply ride the same rails**. An
organizer's REQUEST and CANCEL (:func:`~pyexchangeserver.meetings.enqueue_invite`) and an
out-of-office reply (:func:`~pyexchangeserver.oof.maybe_oof_reply`) were composed inside the write
transaction of the request or the delivery that decided them, from content of any size (an
appointment's description, an OOF text: 8 MiB of either held the lock 13 to 35 s). They decide
there still -- who is told, the sequence number, the once-per-sender record -- and **record** the
send like a rule's: a ``composing`` row whose spec (:class:`ComposeSpec` with its ``detail``) says
which item, which method, which attendees, which sequence, and never the content. The message is
composed after the commit by the same claimers, from the item as it is **then** (the descriptions
and the texts are read in a short read of their own), and its copies are stored in short write
transactions of their own that fill the row (:class:`Composer`: a message of megabytes sent to
five attendees holds the lock for one copy at a time, and the row keeps which copies are stored, so
that a fill taken up again after a crash stores no copy twice). A caller that does not compose
after its commit (a test that calls the engine on a session of its own, the dev seeding) does not
get a row: the session says so (:func:`compose_after_commit`), and without it the send is composed
where it was decided, as it always was. An attendee's COUNTER, and the REPLY that nothing is
prepared or filed beside, say the title and the place of the invitation, which are the
organizer's and unbounded: their rows carry those facts (read in the transaction: the invitation
may leave the Inbox in it) and are composed the same way.
"""

from __future__ import annotations

import enum
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, defer, sessionmaker

from .config import Config
from .content.mime import ParsedMessage
from .slotsteps import Steps, need_slot, run_blocking
from .smtp.submission import (
    commit_submission,
    prepare_submission,
    resolve_envelope_sender,
)
from .store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    session_scope,
    user_by_address,
)
from .store.models import Attachment

logger = logging.getLogger(__name__)

#: How long after it is recorded a ``composing`` row is left to the caller of its delivery, which
#: composes it from memory within milliseconds. Only the relay waits for it (a row is due for the
#: relay when its ``next_attempt_at`` has passed), so that it does not race that caller for a row
#: it would have to compose from the stored message. A row nobody composes in this time is the
#: relay's: a stopped server, or a caller that has no composing step (the web's dev seeding).
GRACE = timedelta(seconds=10)
#: How long a claim holds a row. Longer than the slowest composition: a message of 64 MiB takes
#: about 40 s to compose, after at most :data:`~pyexchangeserver.smtp.submission.LARGE_SEND_WAIT`
#: (120 s) waiting for a large-message slot. A claim older than this was abandoned (the process
#: stopped), and the next relay pass takes the row over.
LEASE = timedelta(minutes=10)
#: Claims of one row (each one crashed, or met a transient error) before it is failed.
MAX_ATTEMPTS = 5
#: The wait before a row that met a transient error is tried again, times the claim's number.
RETRY_DELAY = timedelta(seconds=30)

_PENDING_KEY = "pyexchange.pending_rule_sends"
_AFTER_COMMIT_KEY = "pyexchange.composes_after_commit"


class PendingAction(enum.StrEnum):
    """What a recorded send is. The rule actions' values are the rule's own action keys
    (:class:`~pyexchangeserver.store.InboxRule` ``actions_json``); the others are this module's
    """

    FORWARD = "forward"
    FORWARD_AS_ATTACHMENT = "forwardAsAttachment"
    REDIRECT = "redirect"
    REPLY = "replyWithMessage"
    #: An organizer's iMIP REQUEST to attendees (:mod:`pyexchangeserver.meetings`).
    MEETING_REQUEST = "meetingRequest"
    #: An organizer's iMIP CANCEL (:mod:`pyexchangeserver.meetings`).
    MEETING_CANCEL = "meetingCancel"
    #: An attendee's iMIP COUNTER, a proposal of a new time (:mod:`pyexchangeserver.meetings`).
    MEETING_COUNTER = "meetingCounter"
    #: An attendee's iMIP REPLY that nothing is filed beside (:mod:`pyexchangeserver.meetings`).
    MEETING_REPLY = "meetingReply"
    #: An out-of-office auto-reply (:mod:`pyexchangeserver.oof`).
    OOF_REPLY = "oofReply"


#: The sends that are not a rule's. They compose from the item or the settings as they are after
#: the commit, or from the facts their spec says, in the module that decided them, and hold no
#: :class:`HeldFacts`.
MEETING_ACTIONS = frozenset(
    {
        PendingAction.MEETING_REQUEST,
        PendingAction.MEETING_CANCEL,
        PendingAction.MEETING_COUNTER,
        PendingAction.MEETING_REPLY,
    }
)
OWN_ACTIONS = MEETING_ACTIONS | {PendingAction.OOF_REPLY}


@dataclass(frozen=True, slots=True)
class ComposeSpec:
    """What a ``composing`` row is to compose, as the ``compose_spec`` column stores it (JSON).

    ``recipients`` are the addresses the rule resolved (the engine dropped the owner, the original
    sender, duplicates); ``item_id`` is the primary key of the source item, the message the rule
    matched. ``srs_from`` is a redirect's envelope sender, the SRS address the engine already
    minted; ``template_id`` is a reply's template item. ``token`` is unique to one recording: it
    lets the delivery's caller claim only the row it recorded.

    ``detail`` is what a send that is not a rule's says besides (an object of JSON values, whose
    shape its module owns): the method, the sequence and the attendees of a meeting message, who
    an OOF reply is to and which of the two texts it carries. Never the content: that is read from
    the store when the message is composed. (A CANCEL of a whole meeting is the one exception, and
    carries the item as it was cancelled: the same transaction may remove the item.)
    """

    action: PendingAction
    recipients: tuple[str, ...]
    item_id: int
    token: str
    srs_from: str | None = None
    template_id: int | None = None
    detail: Mapping[str, Any] | None = None

    def dumps(self) -> str:
        data: dict[str, Any] = {
            "v": 1,
            "token": self.token,
            "action": self.action.value,
            "item": self.item_id,
            "recipients": list(self.recipients),
            "srs_from": self.srs_from,
            "template": self.template_id,
        }
        if self.detail is None:
            return json.dumps(data, separators=(",", ":"))
        data["detail"] = self.detail
        # (not ASCII-only: a snapshot's text is megabytes, and every accent would cost six bytes)
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def loads(cls, text: str) -> ComposeSpec:
        """The spec ``text`` says. Raises ``ValueError`` (or ``KeyError`` / ``TypeError``) for a
        column that is not one: the row is failed, never composed from a guess."""
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("v") != 1:
            raise ValueError("not a compose_spec of version 1")
        recipients = data["recipients"]
        if not isinstance(recipients, list) or not all(isinstance(a, str) for a in recipients):
            raise ValueError("compose_spec recipients are not a list of addresses")
        srs_from, template, detail = data.get("srs_from"), data.get("template"), data.get("detail")
        if detail is not None and not isinstance(detail, dict):
            raise ValueError("compose_spec detail is not an object")
        return cls(
            action=PendingAction(data["action"]),
            recipients=tuple(recipients),
            item_id=int(data["item"]),
            token=str(data["token"]),
            srs_from=None if srs_from is None else str(srs_from),
            template_id=None if template is None else int(template),
            detail=detail,
        )


@dataclass(frozen=True, slots=True)
class HeldAttachment:
    """One attachment row of the source item as an inline forward reads it
    (:class:`~pyexchangeserver.compose.AttachedFiles`, like
    :func:`~pyexchangeserver.compose.append_attachments`): the same attributes, no ORM row."""

    attach_number: int
    name: str
    content_type: str
    content_id: str | None
    content_location: str | None
    is_inline: bool
    content: bytes | None


@dataclass(frozen=True, slots=True)
class HeldTemplate:
    """The reply template as ``_build_reply_from_template`` reads it."""

    subject: str | None
    body: str | None
    native_body_type: int | None


@dataclass(frozen=True, slots=True)
class HeldFacts:
    """What the builders read of the source item and its mailbox, in plain data.

    The delivery's caller holds these (they are the very bytes it stored: nothing is read from the
    database again); the relay makes them from the stored message
    (:func:`compose_stored_send`). ``raw`` is the source message (``b""`` for a reply, which does
    not use it), ``subject`` the item's, ``attachments`` those an inline forward appends,
    ``original_message_id`` the item's Message-ID, ``template`` a reply's template, and
    ``owner_address`` the primary address of the mailbox's owner, which every forward and reply
    is From. ``original`` is, for an inline forward whose delivery's caller holds the reading of
    ``raw``, that reading less its attachments: the sender, date, subject and
    recipients of the forward's preamble, and the body, so that the forward is composed without
    parsing the original again. The relay, which has no reading, leaves it ``None``, and the
    builder reads ``raw``.

    A send that carries its reading reads none of the original's bytes, so it carries none: ``raw``
    is ``b""`` and ``size`` is the length of the original, which the large-message slot is sized
    by and the reading is matched to (``original.size``, the length of what it was made of).
    ``None``, as for every other send, is the length of ``raw``: :attr:`source_size` says which.
    """

    owner_address: str
    raw: bytes
    subject: str = ""
    attachments: tuple[HeldAttachment, ...] = ()
    original_message_id: str | None = None
    template: HeldTemplate | None = None
    original: ParsedMessage | None = None
    size: int | None = None

    @property
    def source_size(self) -> int:
        """How long the source message is, held or not."""
        return len(self.raw) if self.size is None else self.size


@dataclass(slots=True)
class PendingSend:
    """A recorded send: its row, what it is, and the bytes the delivery holds for it.

    The bytes are the composer's to take, once (:meth:`take_held`), and nothing else holds them
    afterwards: a forward of megabytes is composed from the message and the files this holds, and
    is then stamped, read and stored with those already let go of (they
    were 0.7 x the message more at the peak of every step after the composing, and unread)."""

    row_id: int
    spec: ComposeSpec
    held: HeldFacts | None
    #: How long the content is that a send which is not a rule's composes from (a description, an
    #: OOF text: in characters, as the store counts them): what its large-message slot is sized by
    #: before anything is read. A rule's send weighs the facts it holds.
    weight: int = 0
    #: ``spec.dumps()``, when the recording made it already (a spec that carries a snapshot is
    #: megabytes, and the claim compares the column with it).
    text: str | None = None

    def take_held(self) -> HeldFacts:
        """The facts the builders read, which this no longer holds."""
        held, self.held = self.held, None
        if held is None:
            raise ValueError("the facts of this send were taken already")
        return held


def record_pending_send(
    session: Session,
    mailbox: Mailbox,
    held: HeldFacts,
    *,
    action: PendingAction,
    recipients: Sequence[str],
    item_id: int,
    srs_from: str | None = None,
    template_id: int | None = None,
) -> PendingSend:
    """Record a send in ``session``'s transaction: one ``composing`` outbound row, due for the
    relay after :data:`GRACE`. Nothing is composed, parsed or serialized.

    The envelope sender of a redirect is its SRS address, final; that of a forward or a reply is
    the owner's primary address for now, and the fill puts in the one
    :func:`~pyexchangeserver.smtp.submission.resolve_envelope_sender` gives for the message.
    """
    spec = ComposeSpec(action, tuple(recipients), item_id, uuid4().hex, srs_from, template_id)
    row = OutboundMessage(
        mailbox_id=mailbox.id,
        envelope_from=srs_from if srs_from is not None else held.owner_address,
        envelope_to="[]",
        mime_blob=b"",
        state=OutboundState.COMPOSING,
        next_attempt_at=datetime.now(UTC) + GRACE,
        compose_spec=spec.dumps(),
    )
    session.add(row)
    session.flush()
    return PendingSend(row.id, spec, held)


def record_send(
    session: Session,
    mailbox: Mailbox,
    *,
    action: PendingAction,
    recipients: Sequence[str],
    item_id: int,
    envelope_from: str,
    detail: Mapping[str, Any],
    weight: int,
    device_id: int | None = None,
) -> PendingSend:
    """Record, in ``session``'s transaction, a send that is not a rule's (a meeting REQUEST or
    CANCEL, an OOF reply): one ``composing`` row, due for the relay after :data:`GRACE`, and the
    :class:`PendingSend` that stands for it. Nothing is composed, parsed or serialized.

    ``envelope_from`` and ``device_id`` are those the row has once it is filled (the relay's row
    for a message the organizer's device sent keeps its device, as the queued iMIP row always
    did); ``recipients`` the addresses the message is to, ``detail`` what only its module reads,
    ``weight`` the length of the content it will be composed from.
    """
    spec = ComposeSpec(action, tuple(recipients), item_id, uuid4().hex, detail=detail)
    text = spec.dumps()
    row = OutboundMessage(
        mailbox_id=mailbox.id,
        device_id=device_id,
        envelope_from=envelope_from,
        envelope_to="[]",
        mime_blob=b"",
        state=OutboundState.COMPOSING,
        next_attempt_at=datetime.now(UTC) + GRACE,
        compose_spec=text,
    )
    session.add(row)
    session.flush()
    return PendingSend(row.id, spec, None, weight, text)


def compose_after_commit(session: Session) -> None:
    """Say that whoever opened ``session`` composes the sends its transaction records once it has
    committed (:func:`compose_pending_sends`, or the web's route through
    :func:`take_pending_sends` and :func:`compose_sends`): the transports, the inbound delivery and
    the submission do, each in the thread that holds the request's large-message slot.

    The meeting fan-out and the OOF reply look here. On a session that did not say so they are
    composed and stored where they are decided, as they always were: a caller with no composing
    step (a test on a session of its own, the dev seeding) gets what it always got, and not a row
    it would have to leave to the relay. (A rule's send is always recorded: its engine has no other
    way.)"""
    session.info[_AFTER_COMMIT_KEY] = True


def composes_after_commit(session: Session) -> bool:
    """Whether the caller of ``session``'s transaction composes what it records
    (:func:`compose_after_commit`)."""
    return bool(session.info.get(_AFTER_COMMIT_KEY))


def note_pending_sends(session: Session, sends: Sequence[PendingSend]) -> None:
    """Remember on ``session`` the sends its transaction recorded, for the caller that composes
    them once the transaction has committed (:func:`compose_pending_sends`). A caller that never
    does leaves them to the relay."""
    if sends:
        session.info.setdefault(_PENDING_KEY, []).extend(sends)


def take_pending_sends(session: Session) -> list[PendingSend]:
    """The sends noted on ``session``, which are no longer noted: composed once, by one caller."""
    taken: list[PendingSend] = session.info.pop(_PENDING_KEY, [])
    return taken


def forget_pending_sends(session: Session) -> None:
    """Forget the sends noted on ``session``: its transaction was rolled back (the web asks before
    it mails, writes, finds that mail would go and rolls back), and the rows they stand for are
    gone with it."""
    session.info.pop(_PENDING_KEY, None)


def compose_pending_sends(
    factory: sessionmaker[Session],
    session: Session,
    *,
    config: Config | None = None,
    reader: sessionmaker[Session] | None = None,
) -> None:
    """:func:`compose_pending_sends_steps` run to its end in this thread, which waits in itself for
    a large-message slot a send needs and the thread is not inside (a caller with no event loop).
    The transports, the inbound delivery and the submission run the steps."""
    run_blocking(compose_pending_sends_steps(factory, session, config=config, reader=reader))


def compose_pending_sends_steps(
    factory: sessionmaker[Session],
    session: Session,
    *,
    config: Config | None = None,
    reader: sessionmaker[Session] | None = None,
) -> Steps[None]:
    """Compose and queue the sends ``session``'s transaction recorded, which has committed.

    Called by the caller of a delivery right after its commit, in the thread that made the
    delivery and so under the large-message slot that thread holds, with nothing locked (the
    inbound delivery's lock is let go first). A send that needs a slot where the delivery took none
    (its message is small, and the forward of it is not: an inline forward is a third longer)
    waits for one of its own, as steps, on the event loop. It never
    raises: the delivery committed, and what cannot be done here is the relay's, which finds the
    row (:func:`compose_stored_send`). ``reader`` is the read-only session factory the short reads
    go through (``None``: ``factory``); ``config`` is what a redirect's ARC seal needs.
    """
    yield from compose_sends_steps(
        factory, take_pending_sends(session), config=config, reader=reader
    )


def compose_sends(
    factory: sessionmaker[Session],
    sends: Sequence[PendingSend],
    *,
    config: Config | None = None,
    reader: sessionmaker[Session] | None = None,
) -> None:
    """:func:`compose_sends_steps` run to its end in this thread, which waits in itself for a
    large-message slot a send needs and the thread is not inside (a caller with no event loop, and
    the web's step, which has waited for it on the loop already: its thread counts as inside)."""
    run_blocking(compose_sends_steps(factory, sends, config=config, reader=reader))


def compose_sends_steps(
    factory: sessionmaker[Session],
    sends: Sequence[PendingSend],
    *,
    config: Config | None = None,
    reader: sessionmaker[Session] | None = None,
) -> Steps[None]:
    """Compose and queue ``sends``, which a transaction that has committed recorded: the work of
    :func:`compose_pending_sends_steps`, for a caller that was handed the sends and not the session.

    The web's Send is one: its commit runs inside ``DbWork.write``, which owns the session, so the
    sends come out in its outcome and a step of the web's executor composes them.
    The thread that calls this is the one that composes: if the message that made the delivery
    holds a large-message slot, that thread has to count as inside it
    (``LargeMessageSlot.admitting``), or a large forward would wait for the slot its own message
    holds. A send that needs a slot of its own asks for it with ``yield from need_slot``: the
    request that runs these steps holds it from there until they end, and the sends after it pass
    under it. Never raises, as above.
    """
    # Every row is claimed before the first is composed: composing takes seconds for a large
    # message, and a row the relay finds due meanwhile (the grace is ten seconds) would be composed
    # by the relay from the stored message beside this thread, which holds the bytes.
    claimed: list[tuple[PendingSend, _Claim]] = []
    for send in sends:
        try:
            claim = _claim(
                factory,
                send.row_id,
                spec_text=send.text if send.text is not None else send.spec.dumps(),
            )
        except Exception:
            logger.exception(
                "rule send %d could not be claimed after its delivery; the relay will find it",
                send.row_id,
            )
            continue
        if claim is None:
            logger.debug("rule send %d is not ours to compose any more", send.row_id)
            continue
        claimed.append((send, claim))
    for send, claim in claimed:
        try:
            yield from _run(
                factory,
                reader if reader is not None else factory,
                _Job(send.row_id, claim.attempt, send.spec, claim.mailbox_id),
                _slot_size(send.spec.action, _held_size(send)),
                None if send.spec.action in OWN_ACTIONS else send.take_held,
                config,
            )
        except Exception:
            logger.exception(
                "send %d (%s) could not be composed after its commit; the relay will find it",
                send.row_id,
                send.spec.action.value,
            )


def _held_size(send: PendingSend) -> int:
    """How long the source of ``send`` is, held or not (the facts are not taken): the message of a
    rule's send, the content of the others."""
    if send.spec.action in OWN_ACTIONS:
        return send.weight
    held = send.held
    if held is None:
        raise ValueError("the facts of this send were taken already")
    return held.source_size


def slot_size_of(sends: Sequence[PendingSend]) -> int:
    """The size a large-message slot is asked for by the largest of ``sends`` (none: 0), which
    they are composed one after the other under. What a caller that is not a thread of the steps
    (the web's route, which hands them to a worker of its executor) waits for the slot by, on the
    event loop, before it hands them over."""
    return max((_slot_size(send.spec.action, _held_size(send)) for send in sends), default=0)


def due_pending_ids(reader: sessionmaker[Session], limit: int) -> list[int]:
    """The ids of the ``composing`` rows the relay may claim now, oldest first: none is claimed
    (a live claim has its lease ahead of it), and the grace of the delivery that recorded it has
    run out."""
    now = datetime.now(UTC)
    with session_scope(reader) as db:
        return list(
            db.scalars(
                select(OutboundMessage.id)
                .where(
                    OutboundMessage.state == OutboundState.COMPOSING,
                    or_(
                        OutboundMessage.next_attempt_at.is_(None),
                        OutboundMessage.next_attempt_at <= now,
                    ),
                )
                .order_by(OutboundMessage.id)
                .limit(limit)
            )
        )


def compose_stored_send(
    factory: sessionmaker[Session],
    reader: sessionmaker[Session],
    row_id: int,
    *,
    config: Config | None = None,
) -> bool:
    """:func:`compose_stored_send_steps` run to its end in this thread, which waits in itself for
    the large-message slot the message needs (a caller with no event loop). The relay runs the
    steps, and waits on the event loop."""
    return run_blocking(compose_stored_send_steps(factory, reader, row_id, config=config))


def compose_stored_send_steps(
    factory: sessionmaker[Session],
    reader: sessionmaker[Session],
    row_id: int,
    *,
    config: Config | None = None,
) -> Steps[bool]:
    """Claim the ``composing`` row ``row_id`` and compose it from the stored message, which is
    read by the source item's id. True when this call claimed it, False when it was not due or
    someone else had it. The relay's pass calls this for each row :func:`due_pending_ids` finds.
    The slot a large message needs is waited for as steps, on the event loop, after the claim and
    the size are known and before the message is read.

    Never raises for what is wrong with the row: a spec that cannot be read, a message or a
    template that is gone, too many claims. Each ends the row ``failed`` with the reason in
    ``last_error``, and nothing is sent.
    """
    claim = _claim(factory, row_id)
    if claim is None:
        return False
    try:
        spec = ComposeSpec.loads(claim.spec_text or "")
    except (ValueError, KeyError, TypeError):
        _end(factory, row_id, claim.attempt, "the compose_spec of the row cannot be read")
        return True
    job = _Job(row_id, claim.attempt, spec, claim.mailbox_id)
    if claim.attempt > MAX_ATTEMPTS:
        _end(factory, row_id, claim.attempt, f"gave up after {MAX_ATTEMPTS} attempts")
        return True
    try:
        stored = _stored_size(reader, spec, claim.mailbox_id)
        if stored is None:
            raise _GoneError("the source message is gone")
        size = _slot_size(spec.action, stored)
    except _GoneError as gone:
        _end(factory, row_id, claim.attempt, gone.reason)
        return True
    except Exception as exc:  # noqa: BLE001 - a read that failed is retried, or failed in time
        _fail_or_retry(factory, job, exc)
        return True
    load = None if spec.action in OWN_ACTIONS else lambda: _load_stored(reader, job)
    yield from _run(factory, reader, job, size, load, config)
    return True


# --------------------------------------------------------------------------- #
# The claim and the end of a row
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Claim:
    attempt: int
    spec_text: str | None
    mailbox_id: int | None


@dataclass(frozen=True, slots=True)
class _Job:
    """One claimed row: which claim it is (``attempt``: what the fill and the end check), what to
    compose, and for whom."""

    row_id: int
    attempt: int
    spec: ComposeSpec
    mailbox_id: int | None


class _GoneError(Exception):
    """What the send needs is gone: the row ends ``failed`` with this reason, nothing is sent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: The same, for the modules that compose sends of their own (:class:`Composer`).
GoneError = _GoneError


def _claim(
    factory: sessionmaker[Session], row_id: int, *, spec_text: str | None = None
) -> _Claim | None:
    """Claim a ``composing`` row, in one UPDATE with the state in its WHERE: None when it is not
    the claimer's (composed already, claimed by someone, not due, gone).

    The delivery's caller passes the ``spec_text`` it recorded: the row must be unclaimed
    (``attempts`` 0) and carry that very spec, whatever its due time. The relay passes none: the
    row must be due. Either way the claim counts itself in ``attempts`` and puts ``next_attempt_at``
    at the end of the lease.
    """
    now = datetime.now(UTC)
    where = [OutboundMessage.id == row_id, OutboundMessage.state == OutboundState.COMPOSING]
    if spec_text is None:
        where.append(
            or_(OutboundMessage.next_attempt_at.is_(None), OutboundMessage.next_attempt_at <= now)
        )
    else:
        where += [OutboundMessage.compose_spec == spec_text, OutboundMessage.attempts == 0]
    with session_scope(factory) as db:
        result = db.execute(
            update(OutboundMessage)
            .where(*where)
            .values(attempts=OutboundMessage.attempts + 1, next_attempt_at=now + LEASE)
            .execution_options(synchronize_session=False)
        )
        if not (getattr(result, "rowcount", 0) or 0):
            return None
        if spec_text is not None:
            # (the claimer has the spec: a CANCEL's is megabytes, and is not read back)
            attempt, mailbox_id = db.execute(
                select(OutboundMessage.attempts, OutboundMessage.mailbox_id).where(
                    OutboundMessage.id == row_id
                )
            ).one()
            return _Claim(attempt, spec_text, mailbox_id)
        attempt, text, mailbox_id = db.execute(
            select(
                OutboundMessage.attempts, OutboundMessage.compose_spec, OutboundMessage.mailbox_id
            ).where(OutboundMessage.id == row_id)
        ).one()
        return _Claim(attempt, text, mailbox_id)


def _end(factory: sessionmaker[Session], row_id: int, attempt: int, reason: str) -> None:
    """End a claimed row ``failed``, with ``reason`` in ``last_error`` (its message is nothing).
    Only if the claim is still the row's: one the relay took over after a lease ran out is its."""
    logger.warning("rule send %d is not sent: %s", row_id, reason)
    with session_scope(factory) as db:
        db.execute(
            update(OutboundMessage)
            .where(
                OutboundMessage.id == row_id,
                OutboundMessage.state == OutboundState.COMPOSING,
                OutboundMessage.attempts == attempt,
            )
            .values(state=OutboundState.FAILED, last_error=reason[:500], next_attempt_at=None)
            .execution_options(synchronize_session=False)
        )


def _retry_later(
    factory: sessionmaker[Session], job: _Job, reason: str, *, give_up: bool = False
) -> None:
    """Let go of a claim after a transient error: the row is due again after a delay, for the
    relay (this claimer is done with it), or failed after :data:`MAX_ATTEMPTS` claims."""
    if give_up or job.attempt >= MAX_ATTEMPTS:
        _end(factory, job.row_id, job.attempt, f"gave up after {job.attempt} attempts: {reason}")
        return
    due = datetime.now(UTC) + RETRY_DELAY * job.attempt
    with session_scope(factory) as db:
        db.execute(
            update(OutboundMessage)
            .where(
                OutboundMessage.id == job.row_id,
                OutboundMessage.state == OutboundState.COMPOSING,
                OutboundMessage.attempts == job.attempt,
            )
            .values(next_attempt_at=due, last_error=reason[:500])
            .execution_options(synchronize_session=False)
        )


def _fail_or_retry(factory: sessionmaker[Session], job: _Job, exc: BaseException) -> None:
    """What to do with a claimed row whose composing raised ``exc``: a busy database or memory
    that ran out is tried again later; anything else would fail again, and ends the row."""
    reason = f"{type(exc).__name__}"
    try:
        if isinstance(exc, OperationalError | MemoryError):
            logger.warning(
                "rule send %d met %s while composing; trying again later", job.row_id, reason
            )
            _retry_later(factory, job, f"composing met {reason}")
        else:
            logger.error(
                "rule send %d could not be composed (%s)", job.row_id, reason, exc_info=exc
            )
            _end(factory, job.row_id, job.attempt, f"composing failed ({reason})")
    except Exception:
        # The database would not take even this: the lease runs out and the relay tries again.
        logger.exception("rule send %d: could not record how composing ended", job.row_id)


# --------------------------------------------------------------------------- #
# Composing
# --------------------------------------------------------------------------- #


def _run(
    factory: sessionmaker[Session],
    reader: sessionmaker[Session],
    job: _Job,
    size: int,
    load_held: Callable[[], HeldFacts] | None,
    config: Config | None,
) -> Steps[None]:
    """Compose the claimed row ``job`` and fill it, holding a large-message slot for a source
    message of ``size`` bytes (waited for here, outside any transaction, as steps on the event loop
    with no thread held: ``yield from need_slot``; there is nothing to
    wait for when this thread is inside the slot of the delivery that recorded the send, or the
    message is small). The slot, once taken, is the request's and is given back by whoever runs
    the steps when they end. ``load_held`` gives the facts the builders read: from memory, or read
    from the store; ``None`` for a meeting message or an OOF reply, which read what they compose
    from (the item, the settings) themselves. Whatever happens ends the claim: filled, failed, or
    let go for later.

    The copies a meeting message stores for its local recipients are deliveries with their hooks
    (the attendee's rules, a room's answer), and what those record is composed here too, once this
    claim has ended and under the slot it holds, as it was by the request that made the meeting
    before this send was composed after the commit."""
    nested: list[PendingSend] = []
    try:
        yield from need_slot(size)
        if load_held is None:
            nested = _compose_and_fill_own(factory, reader, job)
        else:
            _compose_and_fill(factory, reader, job, load_held(), config)
    except _GoneError as gone:
        _end(factory, job.row_id, job.attempt, gone.reason)
    except Exception as exc:  # noqa: BLE001 - the claim must end however it went wrong
        _fail_or_retry(factory, job, exc)
    if nested:
        yield from compose_sends_steps(factory, nested, config=config, reader=reader)


def _compose_and_fill(
    factory: sessionmaker[Session],
    reader: sessionmaker[Session],
    job: _Job,
    held: HeldFacts,
    config: Config | None,
) -> None:
    """The message, then what ``submit`` does of it, in three steps: the engine's builders
    (no database); a short read (the envelope sender, and whether a recipient is local, so that the
    reading of the wire copy is made here and not in the transaction); the wire message, with a
    redirect's ARC seal; and one short write transaction that fills the row."""
    from .rules.engine import compose_pending  # lazy: the engine imports this module

    spec = job.spec
    wire = compose_pending(spec, held)
    # (what the builders read, the original and the files an inline forward carries, is in the
    # message now, and nothing below reads it: it is let go of before the message is stamped, read
    # and stored, each of which holds a copy of the message or a reading of it)
    del held
    with session_scope(reader) as db:
        mailbox = db.get(Mailbox, job.mailbox_id) if job.mailbox_id is not None else None
        if mailbox is None:
            raise _GoneError("the mailbox is gone")
        sender = resolve_envelope_sender(db, mailbox, wire, envelope_from=spec.srs_from)
        local = any(user_by_address(db, address) is not None for address in spec.recipients)
    redirect = spec.action is PendingAction.REDIRECT
    if redirect and config is None:
        logger.warning(
            "rule send %d is a redirect composed without a config: not ARC-sealed", job.row_id
        )
    # The composed message goes into the preparation in a list that is emptied as it is taken, so
    # that this frame does not hold it: the wire copy is made of it (the stamp), and once that is
    # made nothing reads the composed message, which was alive through the reading of the wire copy.
    handed = [wire]
    del wire
    prepared = prepare_submission(
        handed.pop(),
        sender=sender,
        recipients=list(spec.recipients),
        config=config,
        arc_seal=redirect,
        read_wire_copy=local,
    )
    with session_scope(factory) as db:
        row = db.get(OutboundMessage, job.row_id)
        if row is None or row.state != OutboundState.COMPOSING or row.attempts != job.attempt:
            logger.info("rule send %d was taken over while it was composed; not filled", job.row_id)
            return
        target = db.get(Mailbox, row.mailbox_id) if row.mailbox_id is not None else None
        if target is None:
            raise _GoneError("the mailbox is gone")
        commit_submission(
            db, target, prepared, save_to_sent=False, local_delivery_hooks=False, row=row
        )
        state = row.state
    logger.info(
        "rule send %d (%s) composed after its delivery and %s",
        job.row_id,
        spec.action.value,
        "queued for relay" if state == OutboundState.QUEUED else "delivered locally",
    )


class TakenOver(Exception):  # noqa: N818 - not an error: the end of a claim
    """The claim a fill runs under is no longer its claimer's (the relay took the row over after
    the lease ran out, or the row is gone): what is left of the fill is not done."""


#: One write transaction of a fill: ``with turn() as (db, row):`` opens it on the row of the claim,
#: raising :class:`TakenOver` instead when the claim is no longer the claimer's, and commits (and
#: notes the sends that the deliveries it made recorded) when the block ends.
type Turn = Callable[[], AbstractContextManager[tuple[Session, OutboundMessage]]]


class Composer(NamedTuple):
    """What a module that records sends of its own (:data:`OWN_ACTIONS`) does when the claimer
    reaches one. ``weigh(reader, spec, mailbox_id)`` is the length of the content it will be
    composed from, in a short read and before the content is read (``None``: the source is gone);
    ``compose(reader, spec, mailbox_id)`` reads that content in a short read of its own and makes
    the message, with no session open while it does (it raises :class:`GoneError` for a source that
    is gone); ``fill(turn, spec, composed)`` is the end: the copies are stored and the row filled,
    or deleted when nothing is left to relay, in one write transaction (``turn``, :data:`Turn`) or
    in as many as it needs to keep each one short -- a message of megabytes sent to five attendees
    is five copies, and the lock is held for one of them at a time -- with what it has stored so
    far kept on the row, so that a fill that is taken up again does not store a copy twice. It
    answers where the message went, for the journal."""

    weigh: Callable[[sessionmaker[Session], ComposeSpec, int | None], int | None]
    compose: Callable[[sessionmaker[Session], ComposeSpec, int | None], Any]
    fill: Callable[[Turn, ComposeSpec, Any], str]


def _composer(action: PendingAction) -> Composer:
    """The :class:`Composer` of a send that is not a rule's, made of the three functions its module
    has for it (imported when it is needed: the modules import this one to record, and must not
    be loaded by it, nor load it before they are used)."""
    if action is PendingAction.OOF_REPLY:
        from . import oof

        return Composer(
            oof.weigh_recorded_reply, oof.compose_recorded_reply, oof.fill_recorded_reply
        )
    from . import meetings

    if action in (PendingAction.MEETING_COUNTER, PendingAction.MEETING_REPLY):
        return Composer(
            meetings.weigh_recorded_answer,
            meetings.compose_recorded_answer,
            meetings.fill_recorded_answer,
        )
    return Composer(
        meetings.weigh_recorded_invite,
        meetings.compose_recorded_invite,
        meetings.fill_recorded_invite,
    )


def _compose_and_fill_own(
    factory: sessionmaker[Session], reader: sessionmaker[Session], job: _Job
) -> list[PendingSend]:
    """A meeting message or an OOF reply, in two steps: compose it (the content read in a short
    read, the message made with no session open), and fill: short write transactions
    (:class:`Composer`) that store its copies and fill or delete the row, each one checking first
    that the row is still this claim's.

    Each transaction is one whose caller composes after its commit (:func:`compose_after_commit`):
    the copies it delivers fire their recipients' hooks, and what those record (a room's answer)
    is the sends it answers with, which the claimer composes once the fill is over (returned)."""
    spec = job.spec
    composer = _composer(spec.action)
    composed = composer.compose(reader, spec, job.mailbox_id)
    nested: list[PendingSend] = []

    @contextmanager
    def turn() -> Iterator[tuple[Session, OutboundMessage]]:
        with session_scope(factory) as db:
            compose_after_commit(db)
            # (the spec of a CANCEL holds the meeting, megabytes: not read for this)
            row = db.get(OutboundMessage, job.row_id, options=[defer(OutboundMessage.compose_spec)])
            if row is None or row.state != OutboundState.COMPOSING or row.attempts != job.attempt:
                raise TakenOver
            yield db, row
        nested.extend(take_pending_sends(db))  # (not reached when the block raised)

    try:
        went = composer.fill(turn, spec, composed)
    except TakenOver:
        logger.info(
            "send %d was taken over while it was composed; the rest is not filled", job.row_id
        )
    else:
        logger.info(
            "send %d (%s) composed after its commit and %s", job.row_id, spec.action.value, went
        )
    return nested


def _stored_size(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> int | None:
    """The size of the source message of ``spec`` in bytes, from the length its row holds (the
    message itself is not read), or None when the item is gone. What the large-message slot is
    taken by (:func:`_slot_size`), before the message is read. For a send that is not a rule's,
    the length of its content (:attr:`Composer.weigh`)."""
    if spec.action in OWN_ACTIONS:
        return _composer(spec.action).weigh(reader, spec, mailbox_id)
    with session_scope(reader) as db:
        row = db.execute(
            select(Item.mailbox_id, Item.mime_blob.size_sql()).where(Item.id == spec.item_id)
        ).first()
    if row is None or row[0] != mailbox_id:
        return None
    return int(row[1] or 0)


def _slot_size(action: PendingAction, source: int) -> int:
    """The size a large-message slot is asked for, by the source message of ``source`` bytes: the
    memory the composition takes follows the message it makes, which is not known before it is made.

    A redirect is the original with a header line changed, and a forward as attachment is the
    original nested in a short message (a ``message/rfc822`` part is not re-encoded): the same size.
    An inline forward re-encodes what it carries, and an 8-bit text part becomes base64 or quoted
    printable, up to a third larger, so a source just under the large size can make a forward over
    it (the case of ``submit`` before this item, which sized its slot by the message it was handed).
    A reply is the template's text and nothing of the original.

    The sends that are not a rule's are sized by the length of their content in characters
    (``source``): a meeting message says a description twice, as the text of the message and as the
    DESCRIPTION of the calendar part, and an OOF reply says its text once, as base64 or quoted
    printable when it is not ASCII (a third longer).
    """
    if action is PendingAction.REPLY:
        return 0
    if action in MEETING_ACTIONS:
        return 2 * source
    if action is PendingAction.OOF_REPLY:
        return source + source // 3
    return source + source // 3 if action is PendingAction.FORWARD else source


def _load_stored(reader: sessionmaker[Session], job: _Job) -> HeldFacts:
    """What the builders read, as the store has it: the source item by its id, its message and
    (for an inline forward) its attachments read with SQLite's blob I/O, the owner's address, a
    reply's template. A read-only session, closed before anything is built from it.

    The attachments are read all at once (0.7 x the message together), where the delivery's own
    caller holds the bytes it decoded: they are plain data once the session is gone, and a read
    through a short session for each file as it is encoded would hold less. That is left to this,
    the relay's rare recomposition of a send nobody composed. Nor is there a
    reading of the message here: an inline forward parses the original, as its builder does for a
    reading it was not given."""
    spec = job.spec
    with session_scope(reader) as db:
        item = db.get(Item, spec.item_id)
        if item is None or item.mailbox_id != job.mailbox_id:
            raise _GoneError("the source message is gone")
        mailbox = db.get(Mailbox, item.mailbox_id)
        if mailbox is None:
            raise _GoneError("the mailbox is gone")
        owner = mailbox.owner.primary_address
        raw = b""
        if spec.action is not PendingAction.REPLY:
            raw = Item.mime_blob.read_row(db, item.id) or b""
            if not raw:
                raise _GoneError("the source message is empty")
        attachments: tuple[HeldAttachment, ...] = ()
        if spec.action is PendingAction.FORWARD:
            attachments = tuple(
                HeldAttachment(
                    attach_number=att.attach_number,
                    name=att.name,
                    content_type=att.content_type,
                    content_id=att.content_id,
                    content_location=att.content_location,
                    is_inline=att.is_inline,
                    content=Attachment.content.read_row(db, att.id),
                )
                for att in item.attachments
            )
        template: HeldTemplate | None = None
        if spec.action is PendingAction.REPLY:
            found = db.get(Item, spec.template_id) if spec.template_id is not None else None
            if (
                found is None
                or found.mailbox_id != item.mailbox_id
                or not (found.subject or found.body)
            ):
                raise _GoneError("the reply template is gone or empty")
            template = HeldTemplate(found.subject, found.body, found.native_body_type)
        return HeldFacts(
            owner_address=owner,
            raw=raw,
            subject=item.subject,
            attachments=attachments,
            original_message_id=item.internet_message_id,
            template=template,
        )
