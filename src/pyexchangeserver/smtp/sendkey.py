"""A send whose client gives no id is known by what it is.

**The fault.** A client whose send gets no answer in time sends it again. The iPhone (EAS) sends the
same ClientId, which the server checks (Status 118). Mac Mail (EWS CreateItem) keeps the message in
its Outbox and sends it again, and an SMTP client of the MSA that got no 250 after DATA sends it
again; neither gives an id. The server runs with ``handler_cancellation=False``, so the first
request goes on after its client has left (behind a reverse proxy, which answers the client 504 at
its read timeout while the request is still served; a known limitation), and a send that waits up to
120 s for its large-message slot, or works long, is exactly the one that is sent again. The
recipients got the message twice.

**The key** (:class:`SendKey`) is the Message-ID the client wrote, a digest of the message as it
sent it and of the people it goes to, in the mailbox that sends it, within :data:`SEND_WINDOW`. It
is taken from what the client sent, before the server stamps anything on it
(:func:`fingerprint_of`); it is looked for in the send's write transaction, under the write lock
(:func:`previous_send`, called by :func:`~pyexchangeserver.smtp.submission.commit_submission` as the
EAS ClientId's ``used_now`` is called by the commit), and it is recorded on the send's
``OutboundMessage`` row. Every send makes that row, one to local recipients only as well, and a
settled row is never deleted: the record is kept for good, and looked at for the window.

**What a retry carries** is the same bytes. Mail composes a message once and hands that MIME to
every request that carries it (its SendOnly and the SaveOnly copy of the same message are the same
bytes: ``tests/ews/test_ews_sendpath.py``), and keeps it in its Outbox until
it is answered. An MTA sends the file of its queue, which is the same at every
try (RFC 5321 section 4.5.4.1). The Message-ID and the Date are in those bytes. The repository has
no capture of a retry ("Trigger: a duplicate send reported"), so this
rests on how those clients are built and not on a trace.

**What a deliberate second send carries** is another message. A new compose has a new Message-ID
(RFC 5322 section 3.6.4: the field "refers to a particular version of a particular message", and
"subsequent revisions to the message each receive new message identifiers"; a resend that kept it
was a defect Microsoft fixed, KB 289593: Exchange 5.5 gave a resent message a unique id, Exchange
2000 before SP1 did not) and a new Date. A receiver drops a second copy that has a Message-ID it
knows (Exchange does; so does the inbound check here,
:mod:`~pyexchangeserver.smtp.duplicates`), so a client whose resend is to reach anyone cannot keep
it. Apple's "Send Again" opens the message in a compose window; whether the message it sends has a
new Message-ID is documented nowhere that was found, and the key does not rest on it: the digest
takes every header, the Date among them, and the body, so the same words written again at another
second are another send, and only the same bytes again are the same. The price: a client that
writes a fresh Date at each try and keeps the rest is not recognised, and its retry is made, as it
was before (a duplicate, never a lost send).

**The digest** (:func:`~pyexchangeserver.smtp.duplicates.content_digest`) is every header and
the whole body, byte for byte, apart from the trace fields each hop writes (so a message that went
through a relay first still compares equal), and the envelope's recipients added to it, each once,
lower-cased, in order. The people are in the key because an MTA that was told "later" for some of
its recipients sends the same bytes again to those only, which is a send of its own; a blind copy
that lives only in RCPT TO (or in EWS's ``t:BccRecipients``) is a person like any other.

**The window** is 24 hours. A retry comes any time from the moment the client gave up: at once (a
first request that waits 120 s for its slot and works on runs for minutes), at the next try of a
queue (RFC 5321 4.5.4.1 asks for at least 30 minutes between tries; Postfix backs off from 5
minutes to about an hour, Exim's first retry is 15), or whenever the person next looks at an
Outbox, which can be the next morning. The longer the window the fewer the duplicates. What bounds
it is that the key needs the same Message-ID, the same bytes and the same people, which a deliberate
second send does not have; the only thing a long window can swallow is an automation that sends the
same bytes under a fixed id with no Date, and a message dug out of an Outbox days later is a
deliberate act. 24 hours is a working day and a night. (The inbound check keeps one hour: its
sender is a queue with a known schedule.)

**A message with no Message-ID has no key.** The server stamps one on it
(:func:`~pyexchangeserver.smtp.submission.stamp_for_sender`), another at every try, so the stamp
says nothing about whether two copies are one send; and a guess from the content alone would
swallow a user's deliberate second send of a short note. Such a message is made every time it
comes, as before, and the inbound check never suppresses one either. The same holds for a message
the server composes (a structured ``t:Message``, a response object such as ReplyToItem): the client
wrote no Message-ID. EWS's ``t:InternetMessageId`` would be the place for one; the server does not
read it yet.

**A send that failed leaves no key** (its transaction rolls back with the rest), and **a send the
relay gave up on does not stand in the way** of the user sending it again: a row in the state
``failed`` is not a previous send (the sender was told of the failure by a report).

**Who is not keyed.** The sends that consume a stored draft (EWS SendItem and UpdateItem's sending
dispositions, the web) cannot be made twice: the send and the deletion of the draft are one
transaction, so the second request finds no draft (the web also finds the Sent copy by its compose
Message-ID). EAS keeps its ClientId check, and a send with a ClientId records no key. The sends the
server makes of its own (a rule's forward, redirect and reply, a meeting's invitation, an
out-of-office reply) follow a delivery, which the inbound check keeps from being made twice.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..content.headers import header_block_bounds
from ..store import Mailbox, OutboundMessage, OutboundState
from .duplicates import Fingerprint

logger = logging.getLogger(__name__)

#: How long after a send the same message is still taken for its retry (see the module docstring).
SEND_WINDOW = timedelta(hours=24)

#: A header block longer than this is not read for a key: the digest splits it into its fields in
#: Python, and no message is refused for that. (The doors refuse a block over 256 KiB by default
#: before a message gets here. A "header block" of megabytes, such as a message of lone CRs, which
#: the scan for a blank line does not know, goes through with no key instead of being read.)
_MAX_HEADER_BLOCK = 1 << 20

#: Versions what :func:`key_of` hashes: a change to it is a new number, so that no record of the
#: old kind is ever equal to a key of the new.
_KEY_VERSION = b"pyx-send-key-1"


@dataclass(frozen=True, slots=True)
class MessageFingerprint:
    """The Message-ID of a message as the client wrote it (``<id@host>``) and the digest of the
    message (hex): what :func:`fingerprint_of` takes of the bytes the client sent, before the
    people the message goes to are known."""

    message_id: str
    content: str
    #: what else a row of an earlier version may call it (:func:`~.duplicates.message_ids_of`)
    earlier_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SendKey:
    """What a send is known by: the Message-ID, and the digest (hex SHA-256) of the message and of
    the people it goes to. Recorded on the send's ``OutboundMessage`` row
    (``internet_message_id`` and ``send_digest``)."""

    message_id: str
    digest: str
    #: looked for beside ``message_id``, and never recorded
    earlier_ids: tuple[str, ...] = ()


class AlreadySentError(Exception):
    """The send :func:`~pyexchangeserver.smtp.submission.commit_submission` was asked to store was
    made already: ``key`` names a send of this mailbox within :data:`SEND_WINDOW`, the row
    ``earlier``. It is raised before anything is stored, so the transaction is as it was. The door
    answers the client's retry as the first send was answered and does nothing more. Letting it
    through is an error (the client gets a failure), which is how a door that gives a send a key
    and forgets to look for this is found."""

    def __init__(self, key: SendKey, earlier: int) -> None:
        super().__init__(f"the send {key.message_id!r} was made already (row {earlier})")
        self.key = key
        self.earlier = earlier


def fingerprint_of(raw: bytes) -> MessageFingerprint | None:
    """The fingerprint of ``raw``, the message as the client sent it (after the checks and the
    identity gate, before the server stamps a Date or a Message-ID on it): None when it has no
    Message-ID to know it by (absent, empty, or a header block that is not read).

    The digest is taken over the message where it lies: the body is hashed, not copied, and what is
    read in Python is the header block. It never raises: a send is not refused for want of a key.
    """
    try:
        block_end, _ = header_block_bounds(raw)
        if block_end > _MAX_HEADER_BLOCK:
            return None
        found = Fingerprint(raw)
        if found.message_id is None:
            return None
        return MessageFingerprint(found.message_id, found.digest, found.message_ids[1:])
    except Exception:  # noqa: BLE001 - a key is for a retry; the send it belongs to is made
        logger.warning(
            "a message could not be fingerprinted; it is sent with no key", exc_info=True
        )
        return None


def key_of(fingerprint: MessageFingerprint, envelope: Iterable[str]) -> SendKey:
    """The key of the message ``fingerprint`` is of, sent to ``envelope``: each address once,
    however it is spelled (lower-cased) and in whatever order."""
    people = sorted({address.casefold() for address in envelope})
    digest = hashlib.sha256(_KEY_VERSION)
    digest.update(b"\0" + fingerprint.content.encode("ascii"))
    for person in people:
        digest.update(b"\0" + person.encode("utf-8", "surrogatepass"))
    return SendKey(fingerprint.message_id, digest.hexdigest(), fingerprint.earlier_ids)


def previous_send(
    session: Session, mailbox: Mailbox, key: SendKey, *, now: datetime | None = None
) -> int | None:
    """The id of the row of a send of ``mailbox`` that ``key`` names and that was made within
    :data:`SEND_WINDOW` of ``now`` (the clock, by default), or None.

    A row in the state ``failed`` is not a previous send: the relay gave up on it and the sender
    was told, and sending the message again is what the sender is meant to do. Called in the write
    transaction of the send it decides, so two sends of one message are decided one after the other
    under the write lock; nothing is read of the message, only the row's two key columns.
    """
    cutoff = (now or datetime.now(UTC)) - SEND_WINDOW
    return session.scalar(
        select(OutboundMessage.id)
        .where(
            OutboundMessage.mailbox_id == mailbox.id,
            OutboundMessage.internet_message_id.in_((key.message_id, *key.earlier_ids)),
            OutboundMessage.send_digest == key.digest,
            OutboundMessage.state != OutboundState.FAILED,
            OutboundMessage.created_at >= cutoff,
        )
        .limit(1)
    )
