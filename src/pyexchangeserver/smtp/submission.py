"""Accepting a client-submitted message for delivery.

EAS clients submit mail over the protocol (SendMail), not SMTP, so the server
owns submission: normalize headers, record the envelope, deliver directly to
local recipients (the inbound-SMTP path), persist the rest to the durable
:class:`OutboundMessage` queue (so a process crash never loses accepted mail),
and optionally save a copy to Sent Items.

Authenticated SMTP submission (the MSA, :mod:`.msa`) reuses the same pipeline —
so a standard mail client's send lands in exactly the same queue as an EAS SendMail —
and shares :func:`enforce_send_identity`, the single server-side originator
gate that closes the anti-spoof hole on every submit surface.

A submission has two halves: :func:`prepare_submission` does the whole-message
work (the wire bytes, the envelope, the Bcc rows, the one reading of the wire copy) and needs no
database, so a send can do it before it opens its write transaction; :func:`commit_submission`
stores the result. :func:`submit` is both, inside the caller's transaction. A large message takes
a slot first (:func:`large_message_slot`): two at once, whatever their size. The reading of a
large message at the end of SMTP's DATA takes one too, for as long as it is made, and waits for it
on the event loop (:meth:`LargeMessageSlot.take_on_the_loop`), never in a thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import Message
from email.utils import format_datetime, make_msgid
from functools import lru_cache
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Config
from ..content.headeredit import (
    crlf_throughout,
    edit_headers,
    edit_headers_in_one_copy,
    has_content,
)
from ..content.headerguard import (
    SMTP_POLICY,
    body_offset,
    has_header,
    header_addresses,
    parse_bytes,
)
from ..content.headers import (
    AuthresBudget,
    authserv_id_claim,
    group_header_lines,
    header_block,
    header_group_name,
    normalize_authserv_id,
    split_header_lines,
)
from ..content.mime import defang_headers, header_section, parse_header_block
from ..content.reading import MessageReading, header_fields
from ..delivery import PreparedDelivery, file_sent_copy, prepare_delivery, store_delivery
from ..sendidentity import gate_send_identity, read_caller_identity
from ..store import (
    Mailbox,
    OutboundMessage,
    OutboundState,
    User,
    user_by_address,
)
from ..store.blobstore import Mime, as_stored
from .arcseal import arc_set
from .instream import dkim_view
from .outbound import unique_addresses, unsafe_envelope_address
from .sendkey import AlreadySentError, MessageFingerprint, SendKey, key_of, previous_send

logger = logging.getLogger(__name__)

#: A message of at least this many bytes is a LARGE send: it takes one of the
#: :data:`MAX_LARGE_SENDS` slots for as long as it is prepared and committed. A send peaked at about
#: twenty times its message before it was made cheaper. A harness pass of 2026-10-28 measured 5.6 to
#: 6.9 times at a message of 1.4 MiB (8 to 10 MiB above the idle process; 15 MiB for a rule's
#: forward). So the sends under this size, at most ten at once (the default pool's six threads and
#: the web's four), come to about 100 MiB: room beside the 200 MB the service uses day to day, under
#: ``MemoryHigh=1536M``.
LARGE_SEND_BYTES = 1024 * 1024
#: A message of at least this many bytes is HUGE. It takes one slot like any large message. It was
#: once sent ALONE: a send then peaked at 14 to 34 times its message, 1.1 to 1.2 GiB for the 62
#: MiB an EAS body may carry, and two of those would pass ``MemoryMax=2G``. In the same pass a send
#: of the largest message peaked at 3.0 to 4.7 times through EAS and EWS (227 MiB for 61.6 MiB
#: through EAS SendMail, 292 MiB for the worst of them, SmartForward), so two fit (see
#: :data:`MAX_LARGE_SENDS`). The size still decides two things outside the keeper:
#: ``httpguard.HUGE_REQUEST_BYTES`` is the same number (a test pins them equal), from which the
#: front door holds a request body, as many at once as there are slots; and
#: ``senditem.PREPARED_TOGETHER_BYTES`` is one huge message's worth of drafts.
HUGE_SEND_BYTES = 16 * 1024 * 1024
#: Large sends inside at once, in the whole process, of any size. Two of the largest cost at most
#: about 0.57 GiB (2 x 292 MiB, the worst path measured; 2 x 227 MiB = 0.44 GiB for two EAS
#: SendMails, each with the relay of its message), under the 0.75 GiB budget.
#: The web's Send, at the 35 MiB of attachments it takes
#: now, would be about 312 MiB at the 6.5 times measured for 25 MiB (0.61 GiB for two). A third
#: slot would not fit (3 x 292 MiB = 0.86 GiB). Those are single sends: the harness's
#: ``eas_two_large`` run is what confirms the sum.
MAX_LARGE_SENDS = 2
#: Seconds a large send waits for a slot before it goes ahead without one. A backstop for a send
#: stuck in its slot, not a limit on the queue: a slot is held for the work on one message, about
#: 0.3 s of CPU a MiB in a worker thread (20 s for the 62 MiB one; its reply took 33 s on the
#: harness's loaded box, 51 s for SmartReply), and 120 s is more than twice the longest of those.
LARGE_SEND_WAIT = 120.0
#: Seconds from the moment no large message is left in the process to the allocator trim that gives
#: its memory back to the system (:mod:`pyexchangeserver.memtrim`). Not at that
#: moment: the request that gave the last slot back still holds what it prepared, and frees it when
#: it returns (a trim made before that left 45 MiB of 5 MiB blocks in the heap). And never in the
#: thread that gave the slot back, which may hold the database's one write lock (a send prepared
#: again inside its transaction, because a fact it rested on changed, gives its slot back there) or
#: be an event loop's (the web's Send).
TRIM_DELAY = 1.0


class _SlotKeeper:
    """Who holds the large-send slots: up to :data:`MAX_LARGE_SENDS` messages at once, of any size
    from :data:`LARGE_SEND_BYTES` up (a ``threading.Condition`` over one counter and a mark;
    everything it says to the log is said outside its lock).

    A message needs one slot, whatever its size. A message of :data:`HUGE_SEND_BYTES` or more once
    needed all of them, and the large messages that came while it waited queued behind it. Now the
    messages that wait are woken together when a slot comes free and the first to take the lock has
    it, whichever size it is; one that finds a slot free takes it at once. Nobody is kept waiting
    for a slot that is free.

    A message waits in one of two ways, and the keeper tells them the same. A thread
    (:meth:`take`) blocks on the condition, which is what a caller with no event loop does (a test
    calling a handler, :func:`~pyexchangeserver.slotsteps.run_blocking`). A coroutine
    (:meth:`take_on_the_loop`: the reading of a message at the end of
    SMTP's DATA, and every send, as steps) is registered as a waiter of its loop and woken
    by the giver of a slot, with the loop free meanwhile: a wait that blocked a worker of the
    default executor would hold one of the six that the transports and the deliveries need, and a
    send whose commit runs on another worker than its preparation could not then give its slot
    back. Neither kind is served before the other: a thread that is waiting takes a slot the
    moment it is given back, and a coroutine takes it when it has been woken and finds it still
    free, so a message that has been accepted already (a delivery, a send) finishes before one
    that has yet to be read, which is the order that keeps what is held in memory down. Every wait
    ends within :data:`LARGE_SEND_WAIT`, whoever else asks.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._held = 0  # slots held
        self._trim_scheduled = False  # a trim waits for its timer (one at a time)
        #: The coroutines that wait for a slot, each as the loop it runs on and the future it
        #: waits for: woken (and forgotten) by the next give-back, which they then try for.
        self._loop_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    def take(self, size: int, *, wait: bool) -> bool:
        """Take a slot for a message of ``size`` bytes. True when it holds one; False when it goes
        ahead without: none was free at once and it may not wait, or it waited
        :data:`LARGE_SEND_WAIT` seconds. Logged by size only."""
        with self._changed:
            if self._held < MAX_LARGE_SENDS:
                self._held += 1
                return True
        why = f"all {MAX_LARGE_SENDS} are in use"
        if not wait:
            logger.info(
                "a send of %d bytes found no free large-send slot (%s); sending it without one",
                size,
                why,
            )
            return False
        patience = LARGE_SEND_WAIT  # fixed when the wait starts
        started = time.monotonic()
        logger.info("a send of %d bytes waits for a large-send slot (%s)", size, why)
        with self._changed:
            held = self._changed.wait_for(lambda: self._held < MAX_LARGE_SENDS, timeout=patience)
            if held:
                self._held += 1
        waited = time.monotonic() - started
        if held:
            logger.info("a send of %d bytes got a large-send slot after %.1f s", size, waited)
        else:
            logger.warning(
                "a send of %d bytes got no large-send slot in %.0f s; sending it without one",
                size,
                waited,
            )
        return held

    async def take_on_the_loop(self, size: int) -> bool:
        """:meth:`take` (``wait=True``) for a coroutine: True when it holds a slot, False when it
        goes ahead without one because it waited :data:`LARGE_SEND_WAIT` seconds. It says the same
        things, by size only.

        The wait is made on the event loop and holds no thread: the coroutine is registered as a
        waiter, and the next :meth:`give_back` wakes it (from whatever thread, or the loop's own)
        to try for the slot again; a slot another waiter took first is waited for again, until the
        patience runs out. It tries once more after the last wake-up, as :meth:`take` does when its
        wait ends. A coroutine that is cancelled while it waits leaves nothing behind (no waiter,
        no slot): the slot is taken, under the lock, in the very step that ends the wait, and the
        coroutine returns without a suspension in between.
        """
        loop = asyncio.get_running_loop()
        patience = LARGE_SEND_WAIT  # fixed when the wait starts
        started = time.monotonic()
        announced = False
        while True:
            waiter: asyncio.Future[None] = loop.create_future()
            with self._changed:
                if self._held < MAX_LARGE_SENDS:
                    self._held += 1
                    break
                self._loop_waiters.append((loop, waiter))
            try:
                remaining = patience - (time.monotonic() - started)
                if remaining <= 0:
                    logger.warning(
                        "a send of %d bytes got no large-send slot in %.0f s; "
                        "sending it without one",
                        size,
                        time.monotonic() - started,
                    )
                    return False
                if not announced:
                    announced = True
                    logger.info(
                        "a send of %d bytes waits for a large-send slot (all %d are in use)",
                        size,
                        MAX_LARGE_SENDS,
                    )
                # (a timeout is not the end: it tries once more, and then says it has waited long
                # enough)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(waiter, remaining)
            finally:
                self._forget(waiter)
        if announced:
            logger.info(
                "a send of %d bytes got a large-send slot after %.1f s",
                size,
                time.monotonic() - started,
            )
        return True

    def _forget(self, waiter: asyncio.Future[None]) -> None:
        """Take ``waiter`` out of the coroutines that wait (it is woken, timed out or cancelled)."""
        with self._changed:
            self._loop_waiters = [w for w in self._loop_waiters if w[1] is not waiter]

    def give_back(self) -> None:
        """Give a slot back and wake the messages that wait for one: the threads on the condition,
        and the coroutines on their loops (each is woken to try, none is handed the slot).

        The slot that leaves the process with no large message in it also schedules the allocator
        trim, which gives the free memory of the message back to the system:
        :data:`TRIM_DELAY` seconds later, in a daemon thread (``malloc-trim``), never in this
        thread. A slot that leaves another message inside schedules nothing: that message's end
        does. One trim is scheduled at a time: a slot given back while one waits adds nothing,
        because the trim looks at the keeper when it fires (:meth:`_trim_if_idle`). A message that
        took no slot never comes here, so a small message never schedules one.

        That includes the reading of a message at the end of DATA, which gives its slot back before
        rspamd and the sender's DNS are asked and before the delivery takes its own: with no other
        large message in the process this schedules a trim, which may fire between the two. That is
        harmless, because the trim looks at the keeper when it fires and frees only what nothing
        holds: it does nothing if the delivery has its slot by then, and if it runs it gives back
        the memory the reading left (its lines and its payload text) a little before the delivery's
        end would have.
        """
        with self._changed:
            self._held -= 1
            schedule = self._held == 0 and not self._trim_scheduled
            if schedule:
                self._trim_scheduled = True
            self._changed.notify_all()
            woken, self._loop_waiters = self._loop_waiters, []
        for loop, waiter in woken:
            _wake(loop, waiter)
        if schedule:
            self._start_trim_timer()

    def _start_trim_timer(self) -> None:
        """Start the timer of the trim that :meth:`give_back` has marked as scheduled. It never
        raises: a trim that cannot be scheduled (no thread to be had) is logged, the mark is
        cleared, and the next idle moment tries again."""
        try:
            timer = threading.Timer(TRIM_DELAY, self._trim_if_idle)
            timer.name = "malloc-trim"
            timer.daemon = True
            timer.start()
        except Exception:
            with self._changed:
                self._trim_scheduled = False
            logger.warning(
                "the allocator trim after a large send could not be scheduled", exc_info=True
            )

    def _trim_if_idle(self) -> None:
        """The timer's work, in its own thread: trim the allocator if no large message is in the
        process. If one is, do nothing: its own end schedules the next trim.

        The mark is cleared in the same hold of the lock as the look at the counters, before it. A
        slot given back after that sees no trim scheduled and schedules one, so none is lost, even
        if it is given back while this trim runs (the trim is made outside the lock). It never
        raises: an error here is logged, not an unhandled thread exception.
        """
        try:
            with self._changed:
                self._trim_scheduled = False
                idle = self._held == 0
            if idle:
                from ..memtrim import trim_free_memory

                trim_free_memory()
        except Exception:
            logger.warning("the allocator trim after a large send failed", exc_info=True)


def _wake(loop: asyncio.AbstractEventLoop, waiter: asyncio.Future[None]) -> None:
    """Wake the coroutine that waits on ``waiter``, from any thread (the loop's own included). A
    loop that is closed has nobody waiting on it: there is nothing to wake and nothing to say."""
    with contextlib.suppress(RuntimeError):  # ("Event loop is closed")
        loop.call_soon_threadsafe(_resolve, waiter)


def _resolve(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():  # (it may have timed out or been cancelled since)
        waiter.set_result(None)


_keeper = _SlotKeeper()
#: ``inside`` is set on a thread while it is inside :func:`large_message_slot` (or a block of
#: :meth:`LargeMessageSlot.admitting`).
_admitted = threading.local()


def inside_a_slot() -> bool:
    """Whether the calling thread counts as inside a large-message slot
    (:func:`large_message_slot`, :meth:`LargeMessageSlot.admitting`): a send it makes passes, where
    it would ask for a slot of its own, and work that would wait for one
    (:func:`~pyexchangeserver.slotsteps.need_slot`) has nothing to wait for."""
    return bool(getattr(_admitted, "inside", False))


class LargeMessageSlot:
    """A large-send slot held by an object instead of by a thread.

    :func:`large_message_slot` holds a slot for the length of one ``with`` block in one thread. The
    web's Send prepares its message on one executor thread and stores it on another, with an
    ``await`` between them, so no block of one thread spans the two. This is the same slot as a
    handle: :meth:`take` where the message is prepared (it may wait there, in that thread, before
    any write transaction), :meth:`release` where the request ends, and :meth:`admitting` around
    the commit, and around the step after it that composes the rule sends the commit recorded (a
    recipient's forward or reply, on a thread of the web's
    executor), so that a send made by that thread is part of this one, as it is inside
    :func:`large_message_slot`, and does not wait for the slot it sits in.

    :meth:`release` may be called from any thread, any number of times, and before :meth:`take` has
    finished: a request that stops while its preparation still waits for a slot must not leave one
    held for ever, so a slot that is given after the release is given straight back.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._released = False
        self._large = False  # the message is large: the thread that commits it is inside
        self._held = False  # the keeper gave this handle a slot, and it has not been given back

    @property
    def taken(self) -> bool:
        """Whether a take was made on this handle for a message that needs a slot, which it holds or
        went ahead without after the patience: what :meth:`admitting` counts a thread as inside, and
        what a second take refuses. A caller that waited for the slot on the event loop before it
        handed the work to a worker tells the work so by this."""
        return self._large

    def take(self, size: int, *, wait: bool = True) -> bool:
        """Take the slot of a message of ``size`` bytes, as :func:`large_message_slot` does (and
        with the same ``wait``). True when this handle holds a slot now; False when none was needed
        (a message under :data:`LARGE_SEND_BYTES`, or a thread already inside a slot), when the
        message goes ahead without one, or when the handle was released. Once per handle."""
        if size < LARGE_SEND_BYTES or getattr(_admitted, "inside", False):
            return False
        with self._guard:
            if self._released:
                return False
            if self._large:
                raise RuntimeError("a large-message slot handle takes a slot once")
            self._large = True
        held = _keeper.take(size, wait=wait)
        return self._kept(held)

    async def take_on_the_loop(self, size: int) -> bool:
        """:meth:`take` (``wait=True``) for a coroutine, which waits on its event loop and holds no
        thread while it does (:meth:`_SlotKeeper.take_on_the_loop`): the reading of a message at
        the end of SMTP's DATA, which must not take a worker of the default executor for the wait
        The same answers: True when this handle holds a slot now; False
        when none was needed (under :data:`LARGE_SEND_BYTES`), when the message goes ahead without
        one after the patience, or when the handle was released. Once per handle. Cancelled while
        it waits, it holds nothing; :meth:`release` after that is harmless.

        Unlike :meth:`take`, it does not ask whether the calling thread is inside a slot: that
        rule is for a send made by a thread that holds a slot (a rule's forward composed under its
        delivery's), which must not wait for the slot its own message holds; a coroutine runs on
        the loop's thread, which no send runs on, and is no such send."""
        if size < LARGE_SEND_BYTES:
            return False
        with self._guard:
            if self._released:
                return False
            if self._large:
                raise RuntimeError("a large-message slot handle takes a slot once")
            self._large = True
        held = await _keeper.take_on_the_loop(size)
        return self._kept(held)

    def _kept(self, held: bool) -> bool:
        """Whether this handle keeps the slot the keeper answered ``held`` for: it does unless the
        handle was released while it waited, in which case a slot that was granted is given
        straight back."""
        with self._guard:
            keep = held and not self._released
            if keep:
                self._held = True
        if held and not keep:
            _keeper.give_back()  # (released while it waited)
        return keep

    def release(self) -> None:
        """Give the slot back, if the handle holds one; nothing is taken after this."""
        with self._guard:
            self._released = True
            held = self._held
            self._held = False
        if held:
            _keeper.give_back()

    @contextmanager
    def admitting(self) -> Iterator[None]:
        """Count the calling thread as inside this slot while the block runs: a send it makes
        passes (:func:`large_message_slot`) instead of waiting for the slot its own send holds.
        Nothing for a message that took no slot because it is small."""
        if not self._large:
            yield
            return
        before = getattr(_admitted, "inside", False)
        _admitted.inside = True
        try:
            yield
        finally:
            _admitted.inside = before


@contextmanager
def large_message_slot(size: int, *, wait: bool = True) -> Iterator[None]:
    """Hold a large-send slot while a message of ``size`` bytes is sent.

    A message under :data:`LARGE_SEND_BYTES` goes straight through, and so does a send made by a
    thread that is already inside a slot: a rule forward composed by the thread that delivered the
    message (:mod:`pyexchangeserver.pendingsend`, just after the delivery's commit; for the web's
    Send, a thread that counts as inside the Send's slot, :meth:`LargeMessageSlot.admitting`) is
    part of the send being made, and a slot of its own would be one that send has to wait for while
    it holds the other.

    From :data:`LARGE_SEND_BYTES` up a message takes one of the :data:`MAX_LARGE_SENDS` slots,
    whatever its size: a message of :data:`HUGE_SEND_BYTES` or more is inside beside another, huge
    or not (it once took all of them and ran alone).

    ``wait`` is what a message does when no slot is free for it. True: it waits, in the thread it
    runs on, and after :data:`LARGE_SEND_WAIT` seconds goes ahead without a slot, so that a send
    is delayed and never refused or lost. False: it takes a slot only when one is free at once and
    otherwise goes ahead without one. Nothing may wait for a slot inside a write transaction, which
    holds the database's one write lock and so every other writer's 5 s busy timeout: a send takes
    its slot, waiting, BEFORE its transaction (and holds it through its commit), and a send made
    inside one passes ``wait=False``. Waits are logged, by size only: no address or subject is in a
    line.

    **No send of the server waits here in a thread any more**. The
    sends are steps (:mod:`pyexchangeserver.slotsteps`) that ask for their slot with ``yield from
    need_slot``, and whoever runs them waits for it on the event loop, with no worker held, and
    runs the rest inside the slot: a thread that held a worker of the default executor (six on the
    box) or one of the web's four for up to :data:`LARGE_SEND_WAIT` stopped everything else behind
    a few large sends. What is left of ``wait=True`` here is for a caller with no event loop
    (:func:`~pyexchangeserver.slotsteps.run_blocking`, a test calling a handler) and the asks that
    pass under a slot the thread is inside already.

    :func:`submit` asks with ``wait=False``: it is what a caller with no phases calls inside its
    write transaction, and a wait inside a transaction holds the write lock for up to
    :data:`LARGE_SEND_WAIT`. It would also lock up against a converted send, which holds its slot
    while it waits for the write lock: the transaction waiting for the slot, the send for the lock,
    until the send gave up at the busy timeout. No send of the server is such a caller any more:
    a rule's forward, redirect or reply (composed after the delivery's
    commit), EAS SmartForward's Forwardees form, EWS's ReplyToItem / ForwardItem and
    UpdateItem's sending dispositions wait for their slot with no transaction open. What
    is prepared again inside a transaction (a fact it rested on changed) goes ahead without a slot
    when none is free, as it always did.

    A send whose preparation and commit run on different threads holds a :class:`LargeMessageSlot`
    instead: this is that, for the length of one block of one thread.
    """
    slot = LargeMessageSlot()
    slot.take(size, wait=wait)
    try:
        with slot.admitting():
            yield
    finally:
        slot.release()


def _smtp_safe(addresses: list[str]) -> list[str]:
    """``addresses`` without any that could not travel in one SMTP command.

    Header-derived addresses cannot contain a line break (the parser unfolds headers and splits
    on every CR/LF), the EAS draft parser rejects them, and CreateItem skips them; this is the
    belt for any caller that hands :func:`submit` an explicit ``recipients`` list. Only the count
    is logged -- an address is wire text.
    """
    safe = [address for address in addresses if not unsafe_envelope_address(address)]
    if len(safe) != len(addresses):
        logger.warning(
            "submit dropped %d envelope recipient(s) holding a line break",
            len(addresses) - len(safe),
        )
    return safe


def enforce_send_identity(session: Session, caller: User, raw: bytes) -> bytes:
    """Normalize From/Sender to an originator identity ``caller`` may assert.

    [MS-ASCMD] 2.2.1.17: "the From: MIME header in the outgoing message is set
    on the server to the primary email address of the authenticated user." The
    same server-owned-originator rule protects every submit surface — EAS
    ComposeMail and authenticated SMTP submission (RFC 6409) alike — so this is
    the single gate both call. It mirrors
    :meth:`pyexchangeserver.ews.access.AccessContext.send_identity`, resolving
    addresses through :func:`user_by_address` (primary or alias, case-folded —
    never raw string equality):

    - a From ``caller`` owns (primary address or alias) passes untouched,
      preserving the client's display name and chosen alias;
    - a From naming a mailbox ``caller`` holds a ``can_send_on_behalf`` grant on
      passes with Sender forced to ``caller`` — the send-on-behalf shape
      (From=owner + Sender=delegate, [MS-OXWSDLGM]);
    - an absent From is stamped, and any other From (unknown, another user's
      without a grant, or a multi-mailbox From group) is REWRITTEN to the
      caller's primary address. The rewrite (rather than a rejection) is what
      2.2.1.17 describes, and it keeps the response contract intact: ComposeMail
      has no send-as-denied Status, and an authenticated SMTP client would
      otherwise re-queue the stranded Outbox item on every retry.

    A Sender header only survives when it canonicalizes to ``caller`` (the one
    submitter this authenticated connection can vouch for); a forged one is
    dropped. The already-authorized path returns ``raw`` byte-identical — the
    header block is changed only when a header actually changes, and then nothing but
    the From and Sender in it (the body keeps its bytes).

    The decision is :func:`~pyexchangeserver.sendidentity.decide_send_identity`, a pure function
    of the caller's identity (read here from ``session``, a few indexed queries) and the From and
    Sender of the header block: a caller that has read the identity before its transaction opens
    uses :func:`~pyexchangeserver.sendidentity.gate_send_identity` and needs no session at all.
    """
    return gate_send_identity(read_caller_identity(session, caller), raw)


def _aligned_envelope_sender(session: Session, mailbox: Mailbox, raw_mime: bytes) -> str | None:
    """The message's own From address, IFF it is safe to use as the SMTP
    envelope sender in :func:`submit` instead of ``mailbox.owner.primary_address``.

    Why this exists: SPF authenticates only the RFC 5321 envelope sender
    (MAIL FROM) domain, never the RFC 5322 From header, but DMARC evaluates
    alignment against the header From domain. So when a mailbox owner also
    owns an alias in a DIFFERENT DNS domain (a :class:`~pyexchangeserver.store.UserAddress`
    such as ``a@example.net`` for the owner of ``alex@example.org``) and sends
    ``From: a@example.net`` — which :func:`enforce_send_identity` already lets
    through untouched, since it is an address the caller owns — pinning the
    envelope sender to the owner's primary address puts SPF on the WRONG
    domain (``example.org``, not ``example.net``): neither SPF nor (with only the primary DKIM
    key) DKIM aligns with the From domain, and DMARC fails at the receiver even though the sender is
    perfectly legitimate. DMARC needs only ONE aligned mechanism to pass, so
    once the operator has published an SPF record for the alias domain
    authorizing this host, deriving the envelope sender from an OWNED From
    aligns the SPF leg; a DKIM key for the alias domain (``PYEXCHANGE_DKIM_KEYS``, signed by
    the From domain in :func:`~pyexchangeserver.smtp.outbound.make_domain_dkim_signer`) aligns
    the other.

    Verified independently of the caller — defense in depth, since
    :func:`enforce_send_identity` (or its EWS counterpart) does not gate
    every :func:`submit` caller; a rule-driven forward or template reply
    composes its own From directly and never runs that gate at all. The From
    is resolved through :func:`user_by_address` (primary address or alias,
    case-folded — never raw string equality, and never trusting anything the
    caller already believes about the message) and must name the SAME user
    that owns ``mailbox``. An absent/multi-mailbox From, an unresolvable
    address, or one naming a different user entirely returns None — the
    caller falls back to ``mailbox.owner.primary_address``, exactly the
    behaviour from before this existed.

    Deliberately excludes the send-on-behalf shape (:func:`enforce_send_identity`,
    From=owner + Sender=delegate, [MS-OXWSDLGM]): a Sender header that
    resolves to a DIFFERENT user than the From is the signal, and on that
    shape this returns None regardless of whose mailbox is submitting,
    leaving the message on today's behaviour. Whose bounces a send-on-behalf
    message returns to is a distinct policy question this change was not
    asked to touch — silently redirecting a grantor's bounces to a delegate's
    alias domain would be a real behaviour change, not a side effect of SPF
    alignment.

    Reads the header block only (:func:`~pyexchangeserver.content.mime.header_section`), which is
    all a From and a Sender are in: parsed whole, a message of megabytes would have every
    attachment decoded for them. The block runs at least to where the parser
    ends the headers, so the addresses are the ones a whole-message parse reads.
    """
    message = parse_bytes(header_section(raw_mime), SMTP_POLICY)
    from_addresses = header_addresses(message, "From")
    if len(from_addresses) != 1:
        return None
    from_user = user_by_address(session, from_addresses[0])
    if from_user is None or from_user.id != mailbox.owner_user_id:
        return None
    sender_addresses = header_addresses(message, "Sender")
    if len(sender_addresses) == 1:
        sender_user = user_by_address(session, sender_addresses[0])
        if sender_user is not None and sender_user.id != from_user.id:
            return None  # send-on-behalf shape (From=owner, Sender=delegate)
    return from_addresses[0]


def resolve_envelope_sender(
    session: Session, mailbox: Mailbox, raw_mime: bytes, *, envelope_from: str | None = None
) -> str:
    """The envelope sender :func:`submit` uses for ``raw_mime`` sent from ``mailbox``.

    ``envelope_from`` wins outright when the caller gives one (a rule redirect's SRS address);
    else the message's own From when the mailbox owner owns it (:func:`_aligned_envelope_sender`);
    else the owner's primary address. The one place this is decided, for :func:`submit`,
    :func:`stamp_date_and_message_id` and the callers that read it before they prepare a send:
    :func:`prepare_submission` has no session to ask, so it is handed the sender.
    """
    if envelope_from is not None:
        return envelope_from
    return _aligned_envelope_sender(session, mailbox, raw_mime) or mailbox.owner.primary_address


def missing_date(head: Message) -> list[tuple[str, str]]:
    """The ``Date`` (UTC) that the header block ``head`` lacks, as the field to add: ``[]`` when it
    has one (a field with nothing in it counts as absent: :func:`~pyexchangeserver.content.
    headeredit.has_content`, and the edit that adds the Date replaces it). For a writer that sets
    its own Message-ID and writes the Date with it, so that the message needs no copy for the stamp
    :func:`_missing_stamps` is this and the Message-ID."""
    return [] if has_content(head, "date") else [("Date", date_of_sending())]


def date_of_sending() -> str:
    """The Date of a message that is sent now: "the date and time at which the creator of the
    message indicated that the message was complete" (RFC 5322 section 3.6.1), such as the press of
    Send. A draft can have one already, the time it was begun on a phone or a Mac, and gets this in
    its place when it is sent. A message that a client hands in finished keeps its Date."""
    return format_datetime(datetime.now(UTC))


def _missing_stamps(head: Message, sender_domain: str) -> list[tuple[str, str]]:
    """The ``Date`` (UTC) and ``Message-ID`` (on ``sender_domain``) that the header block ``head``
    lacks, as the fields to add: ``[]`` when it has both.

    The one place both headers are minted, shared by :func:`_prepare_for_transmission` and
    :func:`stamp_for_sender`. A field with nothing in it counts as absent
    (:func:`~pyexchangeserver.content.headeredit.has_content`), and is replaced when the stamp is
    added (it was a ``ValueError``, "at most 1 Date headers"). A Date or
    Message-ID that says something stays, whatever it says: it is the client's.
    """
    stamps = missing_date(head)
    if not has_content(head, "message-id"):
        stamps.append(("Message-ID", make_msgid(domain=sender_domain)))
    return stamps


def _sender_domain(sender: str) -> str:
    return sender.split("@", 1)[1] if "@" in sender else "localhost"


def stamp_date_and_message_id(session: Session, mailbox: Mailbox, raw_mime: bytes) -> bytes:
    """``raw_mime`` with a missing ``Date``/``Message-ID`` added, for a send that is
    ALSO filed as a Sent copy outside :func:`submit`.

    :func:`submit` stamps these on the wire copy via
    :func:`_prepare_for_transmission`. A caller that hands :func:`submit` the raw
    bytes and then :func:`~pyexchangeserver.delivery.deliver`s a Sent copy of the
    SAME raw bytes (EWS CreateItem SendAndSaveCopy, which needs the saved item's
    id) would otherwise file a copy with no Message-ID while the recipients get a
    freshly minted one. Calling this first, once, makes both copies carry the same
    ones; :func:`submit` then finds them present and keeps them. The domain is the
    one :func:`submit` would pick (:func:`resolve_envelope_sender`).

    Byte-identical (``raw_mime`` returned as-is) when both headers are already
    present; otherwise the missing ones are added to the header block, like the
    From and Sender of :func:`enforce_send_identity`.
    """
    return stamp_for_sender(raw_mime, resolve_envelope_sender(session, mailbox, raw_mime))


def stamp_for_sender(raw_mime: bytes, sender: str) -> bytes:
    """:func:`stamp_date_and_message_id` for a caller that has the envelope ``sender`` already (the
    domain a minted Message-ID is on): no session, so a send can stamp before its write transaction.

    Whether the headers are there is read from the header block, and so is the change: the missing
    ``Date`` and ``Message-ID`` are added to the header block (:func:`~pyexchangeserver.content.
    headeredit.edit_headers`), and the body keeps its bytes. The message is never parsed whole for
    it."""
    head = parse_bytes(header_section(raw_mime), SMTP_POLICY)
    stamps = _missing_stamps(head, _sender_domain(sender))
    if not stamps:
        return raw_mime
    return edit_headers(raw_mime, add=stamps)


def _transmission_edit(
    head: Message, sender_domain: str, date: str | None = None
) -> tuple[list[str], list[tuple[str, str]]]:
    """What the wire message changes in the header block ``head`` (read under the SMTP policy): the
    Bcc and Resent-Bcc fields to strip, and the Date and Message-ID it lacks, as fields to add.
    With a ``date`` that is its Date, whatever it has."""
    strip = [name for name in ("Bcc", "Resent-Bcc") if has_header(head, name)]
    stamps = _missing_stamps(head, sender_domain)
    if date is not None and str(head.get("Date") or "") != date:
        strip.append("Date")
        stamps = [("Date", date), *(stamp for stamp in stamps if stamp[0] != "Date")]
    return strip, stamps


def _threaded(raw: bytes, thread: Sequence[tuple[str, str]]) -> bytes:
    """``raw`` with the fields of ``thread`` written last in its header block, or ``raw`` as it is
    if that fails: threading is enrichment, delivery is the contract
    (:func:`~pyexchangeserver.eas.commands.sendmail._thread_from_source` is this, and the decision
    whether the message is threaded already)."""
    try:
        return edit_headers(raw, add=thread)
    except Exception:  # noqa: BLE001 - a failure leaves the message unthreaded
        return raw


def _stamped_in_one_pass(raw: bytes, thread: Sequence[tuple[str, str]]) -> bool:
    """Whether the wire message of ``raw`` with the threading fields ``thread`` may be made in the
    one pass of :func:`_edit_for_transmission`: the message is CRLF throughout (a message with
    other line ends is made CRLF by the threading, and the recipients and the Bcc rows are read
    from the message as that made it) and the fields hold no encoded word (the defang of the
    header block reads the threaded message, not the one before it)."""
    return crlf_throughout(raw) and not any("=?" in value for _, value in thread)


def _edit_for_transmission(
    raw: bytes,
    sender_domain: str,
    *,
    thread: Sequence[tuple[str, str]] = (),
    date: str | None = None,
) -> bytes:
    """The wire message of ``raw``: the Bcc and Resent-Bcc fields gone, a missing Date and
    Message-ID written last in the header block, the line ends CRLF, and every other field and the
    whole body as they were (:func:`~pyexchangeserver.content.headeredit.edit_headers`). Which of
    them apply is read from the header block, not from a parse of the whole message.

    BYTE-IDENTICAL (``raw`` returned as-is) when none of them do — mirroring
    :func:`enforce_send_identity`'s own "the header block is changed only
    when a header actually changes" contract, immediately above. This is not
    a micro-optimization: every :func:`submit` caller routes through here
    BEFORE ``_arc_seal``, including a rule-driven redirect
    (:mod:`pyexchangeserver.rules.engine._redirect_item`), which builds its
    resend byte-for-byte specifically so an original DKIM signature
    survives. A message being redirected always already
    carries a Date and a Message-ID and normally no Bcc/Resent-Bcc, so this
    is the COMMON case on that path, not a rare one — every OTHER caller
    (fresh EAS/EWS/MSA sends composing a new message) is unaffected either
    way, since they always need at least the Message-ID stamp on first send.
    The old way, a parse and ``as_bytes()`` of the whole message, refolded headers and
    re-encoded the body, which breaks a ``simple``-canonicalized or 8-bit-content signature
    even though the round trip looks like a no-op for ASCII/``relaxed`` mail (see
    ``_redirect_item``'s docstring for the same failure mode it guards against on its own side);
    the header block alone is edited now, so even a message that has to lose a Bcc or gain a
    Date keeps every signed byte it has.

    ``thread`` is a header edit that comes first: fields written last
    in the header block before this edit reads it, a SmartReply's In-Reply-To and References
    (:func:`~pyexchangeserver.eas.commands.sendmail._thread_from_source`). The wire message is
    what the two edits make one after the other, as bytes; made in one pass, the threaded message
    is not a copy of its own beside the wire message (a reply of 8 MiB of photos peaked at 3.8 x the
    message with it, 2.8 x without). Where the one pass cannot be shown to give the same bytes, the
    two edits are made one after the other, the first as ``_thread_from_source`` made it: a failure
    leaves the message unthreaded.

    ``date`` is the Date of a message that was a draft: the time it is sent.
    """
    if thread:
        done = edit_headers_in_one_copy(
            raw, ((), thread), lambda head: _transmission_edit(head, sender_domain, date)
        )
        if done is not None:
            return done
        raw = _threaded(raw, thread)
    head = parse_bytes(header_section(raw), SMTP_POLICY)
    strip, stamps = _transmission_edit(head, sender_domain, date)
    return edit_headers(raw, remove=strip, add=stamps)


def _prepare_for_transmission(
    raw: bytes,
    sender_domain: str,
    *,
    thread: Sequence[tuple[str, str]] = (),
    date: str | None = None,
) -> tuple[bytes, list[str]]:
    """Return (wire MIME, envelope recipients).

    Envelope recipients are taken from To/Cc/Bcc, but the Bcc header is stripped
    from the transmitted message so blind recipients are not disclosed. Date and
    Message-ID are added if missing (:func:`_edit_for_transmission`: what changes is the HEADER
    BLOCK, and nothing else; the body keeps its bytes).

    Recipients are read off the untouched ``raw`` whether or not the header is stripped from the
    wire copy, so that a Bcc recipient is enveloped. They come from the header block alone
    (:func:`~pyexchangeserver.content.mime.parse_header_block`: the addresses a parse of the whole
    message reads, which decodes every attachment for them) -- but for a header block with raw
    8-bit bytes that are not UTF-8, which is read with the charset of the text and so with the whole
    message; a caller that has the message's reading does not come here for those
    (:func:`prepare_submission`). The threading fields of ``thread`` are not recipients' fields.
    """
    raw = defang_headers(raw)  # a no-op (same bytes) unless a header word decodes to a line break
    parsed = parse_header_block(raw)
    recipients = [addr.address for addr in (parsed.to + parsed.cc + parsed.bcc)]
    return _edit_for_transmission(raw, sender_domain, thread=thread, date=date), recipients


def _legacy_header_block(raw: bytes) -> bool:
    """Whether the header block of ``raw`` holds raw 8-bit bytes that are not UTF-8 (a
    legacy-charset mailer's names): the one kind the addresses cannot be read from the block
    alone."""
    block = header_section(raw)
    if block.isascii():
        return False
    try:
        block.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


@lru_cache(maxsize=1)
def _fallback_authserv_id() -> str:
    """Process-lifetime cache of ``socket.getfqdn()`` — the RFC 8601
    authserv-id fallback :func:`resolve_authserv_id` uses when
    ``Config.authserv_id`` is unset.

    ``socket.getfqdn()`` is not a pure in-memory lookup: per the stdlib docs
    it calls ``gethostname()`` and then, when that name has no ``.``,
    ``gethostbyaddr()`` — a reverse-DNS/NSS round trip that can block for a
    noticeable time against a slow or misconfigured resolver
    (:mod:`pyexchangeserver.__main__`'s own startup-warning path already
    flags this box's ``getfqdn()`` as "likely wrong"). The machine's
    hostname cannot change mid-process, so the result is safe to compute
    ONCE per process and reuse — an ``lru_cache(maxsize=1)`` wrapping a
    zero-argument function is the whole mechanism, mirroring
    :mod:`pyexchangeserver.ews.operations.getservertimezones`'s own
    ``lru_cache``-wrapped, dependency-free lookup.

    This is a strict improvement, not a new cost, on BOTH callers of
    :func:`resolve_authserv_id`: :mod:`pyexchangeserver.smtp.inbound`'s
    ``InboundHandler._deliver`` already called ``socket.getfqdn()`` fresh on
    every message delivery before this helper existed (gated on
    ``inbound_auth_enabled``, and already off the event loop inside its
    ``asyncio.to_thread`` frame — so caching it now only removes repeat
    work, never moves work onto a loop that didn't have it). ``_arc_seal``,
    on the outbound-redirect send path, previously never called
    ``socket.getfqdn()`` at all — it no-opped instead whenever
    ``authserv_id`` was unset — so unifying the two call sites WITHOUT this
    cache would have introduced a brand-new per-send DNS-ish call on that
    hot path. The cache is what keeps it from being one in practice: at most
    one real ``getfqdn()`` call per process, ever, across either path.
    """
    return socket.getfqdn()


def resolve_authserv_id(config: Config | None) -> str:
    """The effective RFC 8601 authserv-id for ``config``.

    This is the ONE place both the inbound stamping call site
    (:mod:`pyexchangeserver.smtp.inbound`'s ``InboundHandler._deliver``) and
    the outbound ARC-sealing gate (:func:`_arc_seal`, below) resolve the
    authserv-id, so the two can no longer silently disagree about what it
    is. ``config.authserv_id``, else ``config.helo_name`` (the public name the
    server greets with, which the setup wizard writes), else ``socket.getfqdn()``
    (cached — see :func:`_fallback_authserv_id`) is exactly the fallback
    :mod:`pyexchangeserver.config`'s ``Config.authserv_id`` comment documents.
    The HELO name comes before the host name because in a container the host
    name is the container's random id: it would change with every recreate, and
    a header stamped under the old one would no longer be recognised as this
    server's own (the strip of forged claims and the ARC seal both key on it).

    Before this helper existed, ``_arc_seal`` used a DIFFERENT rule: it
    required ``config.authserv_id`` truthy and returned a no-op otherwise.
    That was a defect — ``authserv_id`` unset is a documented, supported
    configuration, and the inbound stamping call site has always fallen
    back to the FQDN for exactly that case, so a deployment with DKIM
    configured but no explicit ``authserv_id`` had every message stamped
    (under the FQDN) on receipt yet NEVER sealed on redirect, silently.
    Routing both call sites through this one function is what makes
    ``_arc_seal`` look for its input ``Authentication-Results`` header under
    the SAME authserv-id that was actually written to it.

    ``config is None`` still resolves to the FQDN fallback rather than
    raising — several callers default to it — though whether that fallback
    is USED to gate anything at all remains each caller's own decision
    (:func:`_arc_seal` still requires the DKIM triple regardless of what
    this returns).
    """
    if config is not None and config.authserv_id:
        return config.authserv_id
    if config is not None and config.helo_name:
        return config.helo_name
    return _fallback_authserv_id()


#: [RFC 8617] §4.1.3: an ARC-Seal's ``cv=`` tag is legal ONLY as one of
#: these three values. ``dkim.arc_sign`` (dkimpy) derives ``cv=`` verbatim
#: from the ``arc=`` result recorded in the message's OWN
#: ``Authentication-Results`` header, with no validation of its own — see
#: :func:`_sanitize_arc_verdict`, which is what constrains that value to
#: this set BEFORE ``arc_sign`` ever sees it.
_LEGAL_ARC_RESULTS = frozenset({b"none", b"fail", b"pass"})

#: An [RFC 8601] §2.2 ``arc=<result>`` method-result pair, anywhere it
#: appears within an ``Authentication-Results`` header's FULLY JOINED value
#: (every physical line concatenated, folds included — see
#: :func:`_sanitize_arc_verdict`, which always matches against a whole
#: joined header-group, never a single physical line, for exactly this
#: reason: RFC 5322 §2.2 folding never splits inside a token, so the
#: ``arc=<result>`` substring itself is always intact on ONE physical line,
#: but that line is routinely a folded CONTINUATION line, not the header's
#: first). Case-insensitive: RFC 8601 result keywords are conventionally
#: lower-case but not required to be.
_ARC_METHOD_RE = re.compile(rb"(?i)\barc=([A-Za-z0-9]+)")


def _legalize_arc_method(match: re.Match[bytes]) -> bytes:
    """Map one ``arc=<result>`` regex match to itself (already legal) or to
    ``arc=fail`` (anything else) — the :func:`_ARC_METHOD_RE.sub` callback.

    ``fail`` is the correct conservative reading for an illegal/unrecognised
    result (today, only ``temperror`` — :func:`pyexchangeserver.smtp.inbound.
    check_arc`'s DNS/dnsfunc-failure and broad-exception fallback — but this
    maps ANY future, not-yet-invented verdict the same way): we could not
    validate the chain, so the seal must not claim we did. ``none``/``pass``
    would both overclaim; ``fail`` is the only one of the three legal values
    that does not.
    """
    result = match.group(1)
    return match.group(0) if result.lower() in _LEGAL_ARC_RESULTS else b"arc=fail"


def _sanitize_arc_verdict(content: bytes, authserv_id: str) -> bytes:
    """A copy of ``content`` with any ILLEGAL ``arc=`` result, in the
    ``Authentication-Results`` header group bearing OUR ``authserv_id``,
    mapped to ``arc=fail`` (:func:`_legalize_arc_method`) — or ``content``
    itself, byte-identical, when nothing needs changing.

    Exists so :func:`_arc_seal` can hand ``dkim.arc_sign`` a message whose
    recorded ``arc=`` verdict is always one of the three [RFC 8617] §4.1.3
    ``cv=`` values it will copy that verdict into VERBATIM — see
    :func:`_arc_seal`'s own docstring for why an unsanitized ``arc=
    temperror`` reaching ``arc_sign`` produces an illegal, downstream-
    rejected seal.

    THE AUTHSERV-ID MATCH — the security-critical part of "scoped to the
    header group whose authserv-id equals ``authserv_id``" below — uses the
    SAME extraction and normalization as :func:`pyexchangeserver.smtp.
    inbound._strip_own_authres`'s RFC 8601 §5 anti-spoof strip:
    :func:`~pyexchangeserver.content.headers.header_group_authserv_id`
    (CFWS/comment-aware, ``authres``-backed, matching what ``dkim.arc_sign``
    itself reads — dkimpy parses each ``Authentication-Results`` header with
    this project's own ``authres`` dependency too, filtering on authserv-id
    exactly like this function does) to extract the candidate, then
    :func:`~pyexchangeserver.content.headers.normalize_authserv_id` (quoted-
    string unquoting incl. ``quoted-pair`` escapes, single-trailing-dot
    collapse — [RFC 8601] §2.2's ``value = token / quoted-string``) applied
    to BOTH the candidate and ``authserv_id`` itself before the
    case-insensitive compare. This used to be a separate, naive
    first-``;``-or-whitespace scan that stopped at ``(`` — so a comment-form
    header naming our own authserv-id (``(x) mx.example.com; ...; arc=
    pass``) read as "not ours" here while ``dkim.arc_sign`` (via ``authres``)
    and :func:`_strip_own_authres` (via the hardened extraction) both read
    it as ours: an illegal or attacker-forged ``arc=`` value on exactly that
    header sailed past this sanitizer and straight into ``cv=`` unexamined.
    Sharing ONE implementation (see :mod:`pyexchangeserver.content.headers`'s
    module docstring) is what makes that divergence — not just this one
    instance of it — impossible to reintroduce.

    BYTE-PRESERVING, in the same style as :func:`_strip_own_authres`/
    :mod:`pyexchangeserver.rules.engine`'s ``_strip_header_group`` (the
    shared primitives both are built from —
    :func:`~pyexchangeserver.content.headers.header_block`/
    ``split_header_lines``/``group_header_lines``/``header_group_name`` —
    are reused here too): every header OTHER than the matched
    ``Authentication-Results`` group, the header/body separator, and the
    entire body are untouched, including original CRLF/LF choices. Scoped
    to the header group whose authserv-id equals ``authserv_id`` — the ONE
    header ``dkim.arc_sign`` itself will read (it filters on the identical
    authserv-id match internally, dkimpy's ``ARC.sign``) — so this can
    never rewrite an unrelated hop's AR header that happens to carry its
    own ``arc=`` token.

    The regex match is against each candidate group's FULLY JOINED value
    (every physical line concatenated) rather than any single line: the
    stamped AR header this reads is often long enough that
    :func:`_prepare_for_transmission`'s re-serialization (when it fires —
    see that function's own byte-identity fast path) folds it, and the
    ``arc=`` token routinely lands on a continuation line, not the first —
    a match scoped to only the first physical line would silently miss
    that, the common case for a realistically long header, not an edge
    case.

    This builds a SEPARATE copy fed to ``dkim.arc_sign`` — never the bytes
    actually sealed/sent. :func:`_arc_seal` still prepends the resulting
    ARC set onto the UNTOUCHED ``wire_mime``, exactly as before this fix, so
    the byte-preservation this whole path exists for (commit dc0c475 — the
    original sender's DKIM signature over From/To/Subject/Date/body
    surviving a redirect) is undisturbed. This is safe because dkimpy's ARC
    signer's DEFAULT ``ARC-Message-Signature`` header set is the RFC 6376
    recommended/frozen list, which ``Authentication-Results`` is not part
    of (and dkimpy separately refuses to let ``Authentication-Results`` be
    signed at all) — only the ARC-Authentication-Results VALUE and the
    ``cv=`` tag this function controls are derived from it. A corrected
    copy that differs from the real, transmitted bytes ONLY in this one
    header's value therefore produces an ARC-Message-Signature that still
    validates against the real message, and an ARC-Seal whose ``cv=``
    finally tells the truth.
    """
    target = normalize_authserv_id(authserv_id.strip()).lower()
    hdr_block, sep, rest = header_block(content)
    groups = group_header_lines(split_header_lines(hdr_block))

    changed = False
    rebuilt: list[bytes] = []
    budget = AuthresBudget()  # what authres may be handed for this message (see content.headers)
    for group in groups:
        if header_group_name(group).lower() != b"authentication-results":
            rebuilt.extend(group)
            continue
        claims_ours, in_full = authserv_id_claim(group, target, budget)
        if not in_full:
            # Too big to hand ``authres`` whole -- and ``dkim.arc_sign`` would parse it whole, every
            # such header, to find the one that is ours. No real header is this size (the one the
            # stamp wrote is first in the block and a few hundred bytes). It is left out of the
            # copy ``arc_sign`` reads, not out of the message: a foreign one changes nothing
            # ``arc_sign`` writes, and one claiming OUR id can only be a forgery, which now seals
            # nothing instead of being vouched for.
            changed = True
            continue
        if not claims_ours:
            rebuilt.extend(group)
            continue
        joined = b"".join(group)
        patched = _ARC_METHOD_RE.sub(_legalize_arc_method, joined)
        if patched != joined:
            changed = True
        rebuilt.append(patched)

    if not changed:
        return content
    return b"".join(rebuilt) + sep + rest


def _arc_seal(wire_mime: bytes, config: Config | None) -> bytes:
    """Add an ARC set (RFC 8617) over ``wire_mime``, or return it unchanged.

    Fully fail-safe, mirroring :func:`pyexchangeserver.__main__._dkim_signer`'s
    posture: sealing is attempted ONLY when ``config`` carries all of
    ``dkim_domain``/``dkim_selector``/``dkim_key_path`` — any one missing
    (e.g. DKIM not configured on this deployment) returns ``wire_mime``
    byte-identical, no signer invoked at all. An unreadable key or any error
    out of ``dkim.arc_sign`` degrades the same way (logged) — a sealing
    failure must never fail (or even alter) the send.

    ``authserv_id`` is deliberately NOT part of this gate: it is resolved
    via :func:`resolve_authserv_id` (``config.authserv_id or
    socket.getfqdn()``, cached), which can never come back empty, so gating
    on its truthiness here would be meaningless — and, before this fix, was
    actively wrong: requiring ``config.authserv_id`` truthy made
    ``authserv_id`` left unset (supported and documented — see
    :func:`resolve_authserv_id`) silently disable sealing even with DKIM
    fully configured, while the SAME message still got stamped under the
    FQDN fallback on receipt. Resolving it the identical way here is what
    keeps sealing and stamping from disagreeing again.

    ``dkim.arc_sign`` derives its ARC-Authentication-Results entirely from
    the message's OWN ``Authentication-Results`` header whose authserv-id
    equals ``srv_id`` — the header :func:`pyexchangeserver.smtp.inbound.
    stamp_inbound` wrote at receipt, and which the RFC 8601 §5 anti-spoof
    strip guarantees a sender cannot forge. No AAR is hand-built here. When
    no such header is present (inbound-auth was off, or the authserv-id
    doesn't match) ``arc_sign`` returns ``[]`` and this returns the input
    unchanged rather than sealing an empty/meaningless chain.

    ``arc_sign`` is handed a SANITIZED copy of ``wire_mime``'s header block
    (:func:`_sanitize_arc_verdict`), never ``wire_mime`` itself: dkimpy
    copies the ``arc=`` result out of that header VERBATIM into the new
    seal's ``cv=`` tag, with no validation of its own, but [RFC 8617]
    §4.1.3 permits only ``cv=none``/``fail``/``pass`` — and
    :func:`pyexchangeserver.smtp.inbound.check_arc` can legitimately stamp
    ``arc=temperror`` (any DNS/dnsfunc failure verifying an inbound chain,
    or its own broad exception guard). Feeding that straight through would
    seal an ILLEGAL ``cv=temperror`` that a downstream verifier rejects
    outright — worthless on exactly the redirected mail that needed the
    seal most, and silently so, since sealing never raises. The resulting
    ARC set is still prepended onto the UNTOUCHED ``wire_mime`` below,
    exactly as before this fix — see :func:`_sanitize_arc_verdict`'s own
    docstring for why substituting ``arc_sign``'s INPUT this way cannot
    disturb the ARC-Message-Signature's validity against the real, sent
    bytes, which is what keeps this from silently re-breaking the
    byte-preservation fix in commit dc0c475.

    **Made over pieces**: ``dkim.arc_sign`` parsed the whole
    message (3.64 x its size, 8.4 x for a redirect's peak), though all it reads of it but one
    thing is the header block. The header part is sanitized and handed to dkimpy's own
    ``ARC.sign``, and the body hash is taken over the body in pieces
    (:func:`pyexchangeserver.smtp.arcseal.arc_set`): the same three headers as ``arc_sign`` makes of
    the message. What the sealing holds above the message is a piece, and the result, in which the
    ARC headers stand in front of a new copy of it (1.0 x: a ``bytes`` cannot grow in front).
    A lone CR in the body is hashed as the wire carries it, a CRLF, as the relay's DKIM signature
    is (:mod:`pyexchangeserver.smtp.arcseal`): the seal then verifies at the far end.
    """
    if not (
        config is not None and config.dkim_domain and config.dkim_selector and config.dkim_key_path
    ):
        return wire_mime
    authserv_id = resolve_authserv_id(config)

    # dkimpy reads the header block of the message, and its body only for the body hash: the set is
    # made from the header part (sanitized as the whole message was) and the body in pieces, not
    # from a copy of the whole message that it splits into every line.
    header, body = dkim_view(wire_mime)
    header = _sanitize_arc_verdict(header, authserv_id)
    try:
        privkey = config.dkim_key_path.read_bytes()
        arc_headers = arc_set(
            header,
            body,
            selector=config.dkim_selector.encode(),
            domain=config.dkim_domain.encode(),
            private_key=privkey,
            srv_id=authserv_id.encode(),
        )
    except Exception as exc:  # noqa: BLE001 - a sealing failure must never fail the send
        logger.warning("ARC sealing failed for redirect; relaying unsealed: %s", exc)
        return wire_mime
    if not arc_headers:
        return wire_mime
    return b"".join([*arc_headers, wire_mime])


def _blind_rows(raw_mime: bytes, reading: MessageReading | None = None) -> list[tuple[str, str]]:
    """The ``(address, name)`` of each Bcc person the submitted message names, for its Sent copy.

    Read from the header block only when it is ASCII or UTF-8 (a whole message parsed for them
    decodes every attachment), by the parser that builds the envelope, so the copy names exactly who
    was sent to; any other header block is read with the whole message, where the charset of its
    text decides how raw 8-bit names are read, as the envelope reads them
    (:func:`~pyexchangeserver.content.mime.parse_header_block`), or from the reading of the message
    ``raw_mime`` is a copy of when the caller has one, where those need
    no second reading either. An address that could not travel in one SMTP command (NUL, CR, LF) is
    dropped, and a mailbox listed twice under two spellings is one row (first spelling kept).
    """
    seen: set[str] = set()
    rows: list[tuple[str, str]] = []
    for person in header_fields(raw_mime, reading).bcc:
        key = person.address.casefold()
        if key in seen or unsafe_envelope_address(person.address):
            continue
        seen.add(key)
        rows.append((person.address, person.name))
    return rows


def _local_mailbox(session: Session, address: str) -> Mailbox | None:
    user = user_by_address(session, address)
    if user is None:
        return None
    return session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))


@dataclass(frozen=True, slots=True)
class PreparedSubmission:
    """What :func:`submit` makes of a client's bytes alone: plain data, made by
    :func:`prepare_submission` with no session and stored by :func:`commit_submission`.

    ``sender`` is the envelope sender. ``wire_mime`` is the message that goes on the wire and into
    every copy made here (Bcc stripped, Date and Message-ID stamped, ARC-sealed when asked): the
    :class:`OutboundMessage` row holds these very bytes while a recipient is left to relay them to,
    and ``b""`` when there is none. ``envelope_recipients`` are all of the
    envelope's recipients, local or not, one per mailbox however it was spelled; which are local
    is worked out again when the rows are stored, since that can change in between. ``blind`` is
    the ``(address, name)`` of each Bcc person, kept on the Sent copy as rows. ``wire_reading`` is
    the one reading (:func:`~pyexchangeserver.delivery.prepare_delivery`) of ``wire_mime`` that
    every local copy and the Sent copy are stored from; None when it was not made in advance
    (see :func:`prepare_submission`), and then :func:`commit_submission` makes it, once, if a copy
    is stored after all.

    ``send_key`` is what the send is known by when its client gave no id
    (:mod:`~pyexchangeserver.smtp.sendkey`): None for a send that has none, which is made
    every time it is asked for. :func:`commit_submission` looks for it and records it.

    ``wire`` is ``wire_mime`` cut at its blank line with its body hashed: made here, before the
    write transaction, once, and given to every row that holds the message (the outbound row, and
    through ``wire_reading`` each local copy and the Sent copy), so that the flush that stores them
    hashes nothing. None for a submission built by hand (a row given ``wire_mime`` hashes it in the
    flush, as it always did); a ``wire`` that is not made of ``wire_mime`` is not used
    (:meth:`row_message`).
    """

    sender: str
    wire_mime: bytes
    envelope_recipients: tuple[str, ...]
    blind: tuple[tuple[str, str], ...]
    wire_reading: PreparedDelivery | None
    send_key: SendKey | None = None
    wire: Mime | None = field(default=None, compare=False, repr=False)

    def row_message(self) -> bytes | Mime:
        """The wire message as a row is given it: the cut and hashed ``wire`` if it was made of
        the very bytes of ``wire_mime``, else the bytes."""
        return as_stored(self.wire_mime, self.wire)


class _FirstReading:
    """The reading of the message :func:`prepare_submission` was given, as it hands it to
    :func:`~pyexchangeserver.delivery.prepare_delivery` for the wire copy: asked once whether it can
    be shared with the copy (``reading_of``, which is all :func:`~pyexchangeserver.content.reading.
    read_for` asks of a reading) and let go of with the answer, so that when the answer is no and
    the copy is read in full the first reading is not alive beside the new one. ``None`` stands for
    a reading that was let go of earlier (:func:`_body_is_crlf`): it shares nothing, and
    ``read_for`` says, as it always did, that a message that was read is read again."""

    def __init__(self, reading: MessageReading | None) -> None:
        self._reading = reading

    def reading_of(self, raw: bytes) -> MessageReading | None:
        reading, self._reading = self._reading, None
        return reading.reading_of(raw) if reading is not None else None


def body_is_crlf(raw: bytes) -> bool:
    """Whether the body of ``raw``, from where the parser reads it, has CRLF line ends throughout
    (counts, no copy). The wire copy of a message is made CRLF throughout
    (:func:`~pyexchangeserver.content.headeredit.edit_headers`): a message whose body is not has a
    wire copy whose body is not the same bytes, which no reading of the message can be shared with
    (:meth:`~pyexchangeserver.content.reading.MessageReading.reading_of`: the body's length
    differs), so its reading is of no use to the wire copy and may go before the copy is made.

    A message the parser reads another way than the byte splitter does has no body offset to speak
    of (``body_offset`` is None where it pushes a header line back into the body): no copy of it
    shares its reading either, and the answer is the same."""
    start = body_offset(raw)
    if start is None:
        return False
    return raw.count(b"\n", start) == raw.count(b"\r\n", start) == raw.count(b"\r", start)


_body_is_crlf = body_is_crlf  # (an older name, which its tests use)


def _let_go(spend: Callable[[], None] | None) -> None:
    """Tell a caller that asked (``prepare_submission(spend=...)``) that the message it handed over
    is let go of. A courtesy: a hook that raises is logged and never fails the send."""
    if spend is None:
        return
    try:
        spend()
    except Exception:  # noqa: BLE001 - the send goes on, holding what it holds
        logger.warning("the caller's hold on a message could not be let go of", exc_info=True)


def prepare_submission(
    raw_mime: bytes,
    *,
    sender: str,
    recipients: list[str] | None = None,
    config: Config | None = None,
    arc_seal: bool = False,
    read_wire_copy: bool = True,
    reading: MessageReading | None = None,
    thread: Sequence[tuple[str, str]] = (),
    date: str | None = None,
    spend: Callable[[], None] | None = None,
    fingerprint: MessageFingerprint | None = None,
) -> PreparedSubmission:
    """The half of :func:`submit` that needs no database: the wire bytes, the envelope, the Bcc
    rows and the reading of the wire copy. Pure, so that a send can do it before it opens its
    write transaction: it is all whole-message work, and a transaction that holds the database's
    one write lock must not do that.

    ``fingerprint`` is the Message-ID and the digest of the message as the client sent it, taken
    BEFORE the stamps below (:func:`~pyexchangeserver.smtp.sendkey.fingerprint_of`: the stamp of a
    missing Date or Message-ID is another at every try, so a fingerprint of the wire message would
    be another too). A caller whose client gave no id passes it, and the envelope this makes is
    added to it: the send's key (``PreparedSubmission.send_key``), by which
    :func:`commit_submission` knows a retry. A caller that passes none
    (a rule's send, a meeting's, a client that gave an id) has a send that is made every time.

    ``reading`` is the reading of the message the caller has read already (a send's message
    is read once, for its checks, the 119 and the envelope, and every copy is taken from that
    reading). ``raw_mime`` is that message or a copy of it that differs in its
    header block only (the identity gate's From and Sender, the threading stamp); the wire copy
    differs again (the Bcc strip, the stamps). The envelope's header fields, the Bcc rows and the
    reading of the wire copy are made from it with each copy's own final header block, and the
    message is not parsed. A ``raw_mime`` that is not shown to be the message ``reading`` is of (the
    line ends were made CRLF, a forward was merged in) is read in full, once, as before.

    ``thread`` is a header edit that the wire message has made before its own: fields written last
    in the header block, a SmartReply's In-Reply-To and References. The wire message is ``raw_mime``
    threaded and then edited as ever, and made in one pass: a caller that has threaded its message
    itself has a copy of it beside the wire copy. The caller has seen that the identity gate leaves
    the header block as it is (its From and Sender are written after the threading fields otherwise:
    it threads first, as it always did). A message that is not CRLF throughout, or fields that hold
    an encoded word, are threaded first here too (:func:`_stamped_in_one_pass`). The envelope, the
    Bcc rows and the reading are of ``raw_mime``, which differs from the threaded message in fields
    that name no one.

    ``date``: ``raw_mime`` was a stored draft, and this is its Date, the time it is sent
    (:func:`date_of_sending`), in place of the one it has from the time it was begun.

    ``sender`` is the envelope sender, already resolved (:func:`resolve_envelope_sender`: it needs
    the database); the keywords are :func:`submit`'s. The reading is made of the wire bytes
    because every copy stored here is made of them, local recipients' and the Sent copy alike. A
    copy of other bytes (EWS CreateItem's Sent copy keeps the client's Bcc header) is read by
    the caller that makes it.

    The reading is for the copies stored, so a send that knows it stores none (every recipient
    remote, no Sent copy) passes ``read_wire_copy=False`` and the message is not read for
    nothing; :func:`commit_submission` reads it, once, should a copy be stored after all. A
    message the reading cannot handle (a calendar part with a line that has no name raises an
    IndexError) fails the delivery of a copy and nothing else, so such a send has always
    succeeded: a reading that fails here is left None, and the commit fails on it only if it
    stores a copy.

    **What is alive when the wire copy is made and read**. A message
    whose body is not CRLF (a draft the server composed is stored LF) has a wire copy of its own,
    CRLF, which ``reading`` cannot be shared with, and the message, its reading (0.7 x of decoded
    attachments) and the wire copy were alive together while the copy was made, and the first two
    beside the new reading while it was read: an unedited LF draft of 8 MiB of photos peaked at 3.6
    to 3.8 x the message, and at 2.0 x with them let go of. So what is read of ``reading`` (the Bcc
    rows, the addresses of a block with raw 8-bit bytes) is read first, and a ``reading`` that
    cannot be shared with the wire copy (:func:`_body_is_crlf`) is let go of before the copy is
    made; and ``spend`` is called once, when nothing here reads ``raw_mime`` any more (the wire
    message, the envelope and the Bcc rows are made), before the wire copy is read: a caller that
    holds the message elsewhere (a draft's snapshot and item hold its stored MIME) lets go of it
    there. Both only free what nothing else holds: a caller hands over what it has no further use
    for (``prepare_submission(held.pop(), reading=prepared.take_reading(), ...)``), and the hook is
    a courtesy that never fails the send.
    """
    domain = _sender_domain(sender)
    if thread and not _stamped_in_one_pass(raw_mime, thread):
        raw_mime = _threaded(raw_mime, thread)  # (as the caller threaded it before: two edits)
        thread = ()
    # (each is passed only when there is one: whoever watches the two steps sees them as ever)
    edits: dict[str, Any] = {"thread": thread} if thread else {}
    if date is not None:
        edits["date"] = date
    # What is read of the first reading comes first: the Bcc rows, and the addresses of a block the
    # text's charset reads (the reading is what saves a whole parse of the message for them). Then
    # the reading goes where it cannot be shared with the wire copy, which is made CRLF.
    blind = tuple(_blind_rows(raw_mime, reading))
    legacy_recipients: list[str] | None = None
    if reading is not None and _legacy_header_block(raw_mime):
        # (the addresses of such a block are read with the charset of the text: from the reading)
        found = header_fields(defang_headers(raw_mime), reading)
        legacy_recipients = [a.address for a in (found.to + found.cc + found.bcc)]
        del found  # (a projection of the reading: it holds the decoded attachments too)
    had_reading = reading is not None
    if had_reading and not _body_is_crlf(raw_mime):
        reading = None
    if legacy_recipients is not None:
        wire_mime = _edit_for_transmission(defang_headers(raw_mime), domain, **edits)
        header_recipients = legacy_recipients
    else:
        wire_mime, header_recipients = _prepare_for_transmission(raw_mime, domain, **edits)
    # One recipient per mailbox however many spellings the headers or the envelope used: a case-
    # duplicate was relayed twice (the local fan-out in commit_submission already delivers once per
    # mailbox).
    envelope_recipients = unique_addresses(
        _smtp_safe(header_recipients if recipients is None else recipients)
    )
    if arc_seal:
        wire_mime = _arc_seal(wire_mime, config)
    # (nothing below reads the message as it was handed over, only the wire copy made of it: a
    # caller that gave it up, EAS SendMail's `_compute` for a merged forward, has it freed here, the
    # one that holds it elsewhere is told, and the reading of the wire copy is made beside the wire
    # copy alone)
    del raw_mime
    first = _FirstReading(reading)
    del reading
    _let_go(spend)
    # The wire message is cut and its body hashed here, once, before any transaction: the outbound
    # row and every copy (each local recipient's, the Sent copy) are given this and the flush that
    # stores them hashes nothing.
    wire = Mime(wire_mime)
    wire_reading: PreparedDelivery | None = None
    if read_wire_copy:
        try:
            wire_reading = prepare_delivery(
                wire_mime,
                # (read_for asks a reading for `reading_of`, once, and for nothing else: it is
                # given the first reading only if there was one, which it says it read again)
                reading=cast("MessageReading", first) if had_reading else None,
                mime=wire,
            )
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - the commit reads it again where a copy is stored
            logger.debug("the wire copy could not be read in advance", exc_info=True)
    return PreparedSubmission(
        sender=sender,
        wire_mime=wire_mime,
        envelope_recipients=tuple(envelope_recipients),
        blind=blind,
        wire_reading=wire_reading,
        send_key=key_of(fingerprint, envelope_recipients) if fingerprint is not None else None,
        wire=wire,
    )


def commit_submission(
    session: Session,
    mailbox: Mailbox,
    prepared: PreparedSubmission,
    *,
    client_id: str | None = None,
    device_id: int | None = None,
    save_to_sent: bool = True,
    local_delivery_hooks: bool = True,
    row: OutboundMessage | None = None,
) -> OutboundMessage:
    """The half of :func:`submit` that needs the database: store what :func:`prepare_submission`
    made, in the order :func:`submit` always did, and return the :class:`OutboundMessage` row.

    **Raises** :class:`~pyexchangeserver.smtp.sendkey.AlreadySentError`, having stored nothing, for
    a send that was made already: ``prepared.send_key`` is the key of a
    send whose client gave no id, and this mailbox sent that message to those people within
    :data:`~pyexchangeserver.smtp.sendkey.SEND_WINDOW`
    (:func:`~pyexchangeserver.smtp.sendkey.previous_send`). It is the client's retry. The caller
    answers it as the first send was answered and does nothing more: no wire message, no local
    delivery, no rule send, no Sent copy. The look is the first statement here, in the caller's
    write transaction, so two retries that raced each other are decided one after the other under
    the write lock; the key is recorded on the new row, in the same transaction, so a send that
    fails leaves none. A send with no key is never refused.

    Which envelope recipients are local is worked out here (a mailbox is delivered to once however
    many of its addresses are named; the rest are queued for relay), so a recipient who changed
    since the preparation is routed as he is now. Each local copy and the Sent copy are stored from
    ``prepared.wire_reading``, and nothing is read, serialized or decoded. Without one (the
    preparation made none) the first copy stored makes it, once, for all of them: whole-message
    work in the caller's transaction, as it always was. The keywords are :func:`submit`'s.

    The row is the ClientId record of a send, which stays for ever, and the relay's copy of what it
    still has to send. A send with no remote recipient has nothing to relay, so its row holds
    ``b""`` from the start and not a second copy of the message that no one would read: the
    recipients' copies and the Sent copy hold it. The message is stored by the flush
    (:mod:`~pyexchangeserver.store.accessor`): its body is one blob however many copies there are,
    and a body of 256 KiB or more is written with SQLite's incremental blob I/O.

    ``row`` is a row that already exists and is filled instead of one being added: the
    ``composing`` row of a rule's forward, redirect or reply (:mod:`pyexchangeserver.pendingsend`),
    which the delivery recorded and the composing step now queues, or delivers to its local
    recipients exactly as :func:`submit` does. It is filled with what a new row would have (the
    envelope, the message or ``b""``, QUEUED or SENT, due now) and its ``attempts`` and
    ``last_error`` are cleared, since they were composing's and the relay counts its own. A caller
    that passes it checked, in this transaction, that the row is still its to fill.
    """
    key = prepared.send_key
    if key is not None and row is None:
        earlier = previous_send(session, mailbox, key)
        if earlier is not None:
            logger.info(
                "duplicate send suppressed: mailbox=%s message-id=%r (made already, row %d)",
                mailbox.id,
                key.message_id,
                earlier,
            )
            raise AlreadySentError(key, earlier)
    reading = prepared.wire_reading

    def wire_copy_reading() -> PreparedDelivery:
        nonlocal reading
        if reading is None:
            reading = prepare_delivery(prepared.wire_mime, mime=prepared.wire)
        return reading

    remote: list[str] = []
    delivered: set[int] = set()
    for address in prepared.envelope_recipients:
        target = _local_mailbox(session, address)
        if target is None:
            remote.append(address)
        elif target.id not in delivered:  # To+Cc naming one mailbox delivers once
            delivered.add(target.id)
            store_delivery(session, target, wire_copy_reading(), hooks=local_delivery_hooks)

    if row is None:
        message = OutboundMessage(
            mailbox_id=mailbox.id,
            client_id=client_id,
            device_id=device_id,
            envelope_from=prepared.sender,
            envelope_to=json.dumps(remote),
            mime_blob=prepared.row_message() if remote else b"",
            state=OutboundState.QUEUED if remote else OutboundState.SENT,
            next_attempt_at=datetime.now(UTC),
            internet_message_id=key.message_id if key is not None else None,
            send_digest=key.digest if key is not None else None,
        )
    else:
        message = row
        message.envelope_from = prepared.sender
        message.envelope_to = json.dumps(remote)
        message.mime_blob = prepared.row_message() if remote else b""
        message.state = OutboundState.QUEUED if remote else OutboundState.SENT
        message.next_attempt_at = datetime.now(UTC)
        message.attempts = 0
        message.last_error = None  # (a transient error of an earlier claim is not this row's now)
    session.add(message)
    session.flush()

    if save_to_sent:
        # The wire message has no Bcc header; the blind people stay on the copy as rows (F18).
        file_sent_copy(
            session,
            mailbox,
            prepared.wire_mime,
            blind=prepared.blind,
            prepared=wire_copy_reading(),
        )
    return message


def submit(
    session: Session,
    mailbox: Mailbox,
    raw_mime: bytes,
    *,
    client_id: str | None = None,
    device_id: int | None = None,
    save_to_sent: bool = True,
    recipients: list[str] | None = None,
    local_delivery_hooks: bool = True,
    envelope_from: str | None = None,
    config: Config | None = None,
    arc_seal: bool = False,
) -> OutboundMessage:
    """Deliver a submitted message and return its :class:`OutboundMessage` row.

    Both halves, inside the caller's transaction: :func:`prepare_submission` (no database) and
    :func:`commit_submission`. A caller that has converted to the two phases calls them itself,
    the first before its transaction opens; this stays whole for a caller that has none, and the
    server has none left (EWS's ReplyToItem / ForwardItem and UpdateItem's sending dispositions, the
    last two, went through the halves). A rule's forward, redirect or reply does not
    come here: it is recorded by the delivery and composed after its commit
    (:mod:`pyexchangeserver.pendingsend`), through the two halves; nor does EAS SmartForward's
    Forwardees form.

    Recipients with a local mailbox get the message delivered straight into
    their Inbox — the same delivery inbound SMTP uses, so Sync/Ping
    pick it up without depending on a smarthost that routes back to us. Only
    the remaining (remote) recipients are queued for relay. The row is created
    even when nothing is left to relay (state SENT, empty envelope) because it
    doubles as the ClientId send-dedupe record.

    ``recipients`` overrides the recipient set. EAS/EWS callers omit it and the
    recipients are derived from the To/Cc/Bcc headers. The MSA passes the SMTP
    envelope RCPT TO list, which is authoritative (RFC 5321 §3.3 / RFC 6409): a
    MUA routinely puts Bcc recipients ONLY in RCPT TO — never in a header — so a
    header-derived set would silently drop them. The Bcc header is stripped from
    the wire MIME either way.

    ``local_delivery_hooks`` is forwarded to every LOCAL-recipient
    delivery as its ``hooks`` kwarg. Every existing caller (EAS
    SendMail, EWS SendItem, the MSA) submits genuine client mail and keeps the
    default ``True`` — a normal send should trigger OOF/inbox-rule evaluation on
    the recipient exactly like inbound SMTP. A rule-forward
    (:mod:`pyexchangeserver.rules.engine`) passes ``False``: forwarding a
    message TO a local mailbox must not re-enter THAT mailbox's rule engine —
    an unbounded mail loop (rule A forwards to B, rule B forwards back to A) —
    so a rule-driven forward's local delivery is always a secondary,
    server-generated one.

    ``envelope_from`` overrides the envelope sender (both the OutboundMessage
    row's ``envelope_from`` and the address used for the wire Message-ID
    domain fallback) with an address other than the mailbox owner's; an
    explicit value always wins outright, with no further derivation. A
    rule-driven redirect (:mod:`pyexchangeserver.rules.engine`) passes its
    SRS-rewritten address here so bounces route back to us rather than to the
    (unrelated, SPF-misaligned) original sender.

    Omitted (the common case), the sender defaults to
    ``mailbox.owner.primary_address`` UNLESS the message's own From is an
    address the mailbox owner also owns (their primary or an alias) and the
    message is not a send-on-behalf composition — see
    :func:`_aligned_envelope_sender` for the full SPF-alignment rationale and
    exactly what is (and is not) trusted about the caller-supplied MIME.

    ``arc_seal=True`` adds an ARC set (RFC 8617, :func:`_arc_seal`) to the
    final wire MIME — before both local delivery and the queued
    :class:`OutboundMessage`, so every copy (local Inbox and relayed) carries
    the seal identically. Gated on ``config`` carrying DKIM + ``authserv_id``
    (see :func:`_arc_seal`); every existing caller omits it and keeps the
    prior unsealed behaviour. A rule-driven redirect passes it: it resends
    the original bytes verbatim over a hop that necessarily breaks the
    original SPF/DKIM, so an ARC seal lets a downstream receiver trust the
    "passed when WE received it" verdict instead.

    A message of at least :data:`LARGE_SEND_BYTES` is sent inside one of :data:`MAX_LARGE_SENDS`
    slots, in the whole process, whatever its size, when one is free at once. This
    runs inside the caller's write transaction and nothing waits for a slot there: with none free
    the message goes ahead without one, logged by size (:func:`large_message_slot` with
    ``wait=False``). The sends that wait for a slot are the converted ones, which take it before
    their transaction opens and then call :func:`prepare_submission` and
    :func:`commit_submission`. A thread that is already inside a slot passes under it.
    """
    with large_message_slot(len(raw_mime), wait=False):
        sender = resolve_envelope_sender(session, mailbox, raw_mime, envelope_from=envelope_from)
        # The wire copy is read when (and only when) a copy of it is stored, in the commit: a send
        # with only remote recipients and no Sent copy has none, and never read it.
        prepared = prepare_submission(
            raw_mime,
            sender=sender,
            recipients=recipients,
            config=config,
            arc_seal=arc_seal,
            read_wire_copy=False,
        )
        return commit_submission(
            session,
            mailbox,
            prepared,
            client_id=client_id,
            device_id=device_id,
            save_to_sent=save_to_sent,
            local_delivery_hooks=local_delivery_hooks,
        )
