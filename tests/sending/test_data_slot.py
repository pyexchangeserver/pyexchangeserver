"""The reading of a large message at the end of SMTP's DATA holds a
large-message slot, and an unedited LF draft is sent at 3 x the message or less.

**(a) The DATA-time reading and the slots.** At first the whole parse of an inbound message
ran in ``_deliver`` inside ``large_message_slot``: two at once at most (``MAX_LARGE_SENDS``). It was
then moved to the end of DATA (``smtp.auth.read_and_check``, one reading made with the header
check, for port 25, which anyone on the internet reaches, and for the MSA on 587 and 465), outside
any slot and bounded only by the default executor's six workers. A message that is one large text
part costs the parser 13.9 x its size (its line objects and the payload text; base64 parts are
decoded as their lines arrive): at 32 MiB, six of them at once are 2.7 GiB, past the service's
``MemoryMax=2G``. Now the reading of a message of ``LARGE_SEND_BYTES`` or more holds a slot while it
is made, and gives it back when it is made, before the rspamd and DNS waits (the delivery takes its
own slot, as it did). The wait for the slot is made on the event loop (``take_on_the_loop``): a wait
in a worker would hold one of the six workers that the EAS/EWS transports and the deliveries need,
and a send whose commit runs on another worker than its preparation could not give its slot back.
The reading itself runs on a thread of its own pool (as many threads as slots), never a worker of
the default executor: a slot held by a reading that waited for a worker, while every worker waited
for a slot, would be a deadlock until the patience ran out.

These tests pin: the slot is held while the reading is made and given back before rspamd is asked
(all three doors: the MSA, authenticated port 25, and mail from outside); a third message waits for
a slot without occupying a worker (the default executor is one thread, and it stays free); small
messages never wait; the patience fallback goes ahead without a slot and gives none back; no
deadlock against sends whose halves run on different workers, nor against a worker-starved default
executor, nor against a delivery that holds a slot; many waiting handlers leave the loop free and
never more than ``MAX_LARGE_SENDS`` readings run at once; a cancelled or a failed reading leaves no
slot and no waiter; the allocator trim fires as it did, and one that fires between the
reading and the delivery is harmless; what a client sees and what is stored is what it was (the
recorded digests, with the thresholds low enough that the shapes take slots); and the memory of
six large text messages at once is that of two (read with the runs of text lines off, as the
parser reads a text part when they are: the lean reading takes one at 1 x, and six then cost six).

**(b) An unedited LF draft.** A draft the server made itself (a structured CreateItem) is stored
with LF line ends, and an EWS SendItem or UpdateItem that sends it without editing it relays the
stored MIME, which the wire copy (CRLF) is not a copy of: the stored MIME was read for the decision
(``blob_is_current``) and the wire copy had to be read again, with the first reading, the stored
MIME and the stamped copy all alive: 3.56 to 3.77 x the message. Now the first reading is let go
of before the wire copy is made (it cannot be shared with a copy whose body is not its message's),
and the stored MIME once the copy exists, before it is read in full
(``prepare_submission(spend=...)``, ``outgoing.let_go_of_message``): 2.12 to 2.33 x. Gated in
``test_gates.py`` (``EXTRA_PATHS``); here: what is alive when the wire copy is made and
read, the byte identity of everything stored and sent against 3cd90d2 over a corpus of LF drafts
(``GOLDEN20``, recorded with ``PYX_GOLDEN_DIR`` on a ``git archive`` of 3cd90d2), the shared case
still shared, and the line the second read logs.

**(c) A measurement, not a gate.** With ``PYX_TEXT_TABLE=<file>`` the last tests measure each send
path's peak for a message that is one large text part (ASCII, and beyond Latin-1), a multipart one
with a large text part, and the web's largest body, and the peak of one DATA reading, for a
report. They are skipped otherwise, and assert nothing about the figures.

Each test says whether it fails on 3cd90d2. Names the item adds are used where they are needed
(never at import), so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import re
import sys
import threading
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select

import one_reading_scenarios as sc
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.smtp import auth as auth_module
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.auth import read_and_check
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import Item, SpecialFolder, session_scope
from sending import test_gates as gates
from sending.test_gates import peak_of_send
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_inbound_prepares_once import Parked
from sending.test_one_reading import (
    ALICE,
    BOB,
    CAROL,
    KIB,
    MIB,
    SENDER,
    SRS_DOMAIN,
    SRS_SECRET,
    Rig,
    Send,
    World,
    _smtp_session,
    inbound_message,
    photos_message,
    store,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_one_reading import world as world  # noqa: F401
from sending.test_two_slots import (
    TRIM_THREAD,
    Crowd,
    Said,
    fake_glibc,
    wait_for_trims,
)
from sending.test_two_slots import (
    _leave_no_trim_behind as _leave_no_trim_behind,  # noqa: F401
)
from sending.test_two_slots import crowd as crowd  # noqa: F401

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="malloc_trim is glibc's: Linux only"
)

#: The reply a message that was taken in is answered with.
ACCEPTED = "250 Message accepted for delivery"
#: The size from which a message is large in the tests below (the real one is 1 MiB: a megabyte of
#: mail per test would be slow, and the keeper only reads the number).
SMALL_LARGE = 30_000
#: How long a test waits for something that happens by itself, on a box that runs other work.
PATIENCE = 60.0


@pytest.fixture
def small_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slots that a few tens of KB fill."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)


@pytest.fixture(autouse=True)
def _own_reading_threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test makes its own pool of reading threads (``smtp.auth._reader_threads``: as many as
    there are slots, which some tests change) and ends it, so that no test finds the threads of
    another, or leaves any. (``raising=False``: the code before the item has no such pool, and
    each test says by itself that it fails there.)"""
    monkeypatch.setattr(auth_module, "_readers", None, raising=False)
    yield
    pool = getattr(auth_module, "_readers", None)
    if pool is not None:
        pool.shutdown(wait=True)


# --------------------------------------------------------------------------- #
# The three doors, and what the tests below watch
# --------------------------------------------------------------------------- #

#: The MSA (587 and 465), port 25 with AUTH (the scanner), and port 25 from outside.
DOORS = ("msa", "mx_auth", "mx")


def message_of(size: int, *, seed: int = 3, to: str = BOB) -> bytes:
    """A phone-like message (eight photos) of about ``size`` bytes, with a Message-ID of its own
    (``seed``) so that two of them are two messages (a retry of one is dropped as a duplicate)."""
    return inbound_message(size, to=to, seed=seed)


def text_message(
    size: int,
    *,
    seed: int = 1,
    wide: bool = False,
    sender: str = SENDER,
    line: str | None = None,
) -> bytes:
    """A message of ``size`` bytes that is ONE text part, of short lines: the shape the parser
    holds 13.9 x of (15.2 x measured here at 2 MiB for lines of 3 characters; 4.7 x for lines of
    76, 18.5 x for lines of 1: what it holds above the payload is a line object for every line).
    ``wide``: text beyond Latin-1 (CJK: three bytes of the message a character, two of memory once
    it is a ``str``). ``line``: the text of each line, where the default is "abc" ("日本語")."""
    head = (
        f"From: Olivia <{sender}>\r\nTo: {BOB}\r\nSubject: text {seed}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <text-{seed}@remote.example>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\n"
    ).encode("ascii")
    row = ((line or ("日本語" if wide else "abc")) + "\r\n").encode()
    return head + row * ((size - len(head)) // len(row))


class Door:
    """One way into DATA: a handler (made on the world), a way to send ``raw`` through it, and the
    step after the reading that takes the message's own slot (what the tests watch)."""

    def __init__(self, world: World, name: str) -> None:
        self.name = name
        self.world = world
        if name == "msa":
            self.handler: MsaHandler | InboundHandler = MsaHandler(
                world.factory, read_factory=world.read_factory
            )
        else:
            self.handler = InboundHandler(
                world.factory,
                read_factory=world.read_factory,
                config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN),
            )

    async def open(self, raw: bytes) -> tuple[Envelope, SmtpSession]:
        """The envelope and session of a message about to be sent, up to the end of DATA: for port
        25 from outside its RCPT has been made, which asks the database and the default executor
        (a test that parks a transaction or holds the executor's workers makes it first)."""
        envelope = Envelope()
        envelope.content = raw
        if self.name == "mx":
            envelope.mail_from = SENDER
            envelope.rcpt_tos = []
            session = _smtp_session()
            assert isinstance(self.handler, InboundHandler)
            assert await self.handler.handle_RCPT(None, session, envelope, BOB, []) == "250 OK"
            return envelope, session
        envelope.mail_from = ALICE
        envelope.rcpt_tos = [BOB, CAROL]
        return envelope, _smtp_session(auth=ALICE)

    async def data(self, envelope: Envelope, session: SmtpSession) -> str:
        """``handle_DATA`` of the message, as the SMTP session calls it."""
        return await self.handler.handle_DATA(None, session, envelope)  # ty: ignore[invalid-argument-type]

    async def send(self, raw: bytes) -> str:
        """``raw`` through ``handle_DATA`` as the SMTP session would hand it over."""
        return await self.data(*await self.open(raw))


@pytest.fixture(params=DOORS)
def door(request: pytest.FixtureRequest, world: World) -> Door:  # noqa: F811
    return Door(world, request.param)


class Rspamd:
    """Stands in for rspamd (and the reverse-DNS look-up before it): says what the keeper holds
    when it is asked, and answers when the test lets it (it fails open: no verdict)."""

    def __init__(self, keeper: submission._SlotKeeper, *, gate: asyncio.Event | None = None):
        self.keeper = keeper
        self.gate = gate
        self.held_when_asked: list[int] = []
        self.asked = asyncio.Event()

    async def check(self, content: bytes, **kwargs: Any) -> None:
        self.held_when_asked.append(self.keeper._held)  # noqa: SLF001
        self.asked.set()
        if self.gate is not None:
            await self.gate.wait()


def with_rspamd(
    handler: InboundHandler,
    keeper: submission._SlotKeeper,
    monkeypatch: pytest.MonkeyPatch,
    *,
    gate: asyncio.Event | None = None,
) -> Rspamd:
    stub = Rspamd(keeper, gate=gate)
    handler._rspamd = stub  # ty: ignore[invalid-assignment]  # noqa: SLF001

    async def no_reverse_name(_ip: str) -> None:
        return None

    monkeypatch.setattr(inbound_module, "forward_confirmed_rdns", no_reverse_name)
    return stub


async def until(condition: Callable[[], bool], what: str, *, timeout: float = 20.0) -> None:
    """Wait (on the loop) until ``condition()``: something that happens within milliseconds, so
    twenty seconds on a loaded box is a failure, not a slow run."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


def waiting_lines(said: Said) -> list[str]:
    """The lines that say a message was put to wait for a slot."""
    return [line for line in said.lines() if "waits for a large-send slot" in line]


class Readings:
    """What the readings of messages see: every call of ``MessageReading.of`` with the thread that
    made it, how many were running, and what the keeper held when it began."""

    def __init__(self, keeper: submission._SlotKeeper, *, pause: float = 0.0) -> None:
        self.keeper = keeper
        self.pause = pause
        self.calls: list[tuple[int, int, str, float]] = []
        self.running = 0
        self.most_at_once = 0
        self._guard = threading.Lock()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Readings:
        real = MessageReading.__dict__["of"].__func__
        me = self

        def watched(cls: type[MessageReading], raw: bytes, **kwargs: Any) -> MessageReading:
            with me._guard:
                me.running += 1
                me.most_at_once = max(me.most_at_once, me.running)
                me.calls.append(
                    (
                        len(raw),
                        me.keeper._held,  # noqa: SLF001
                        threading.current_thread().name,
                        time.monotonic(),
                    )
                )
            try:
                if me.pause:
                    time.sleep(me.pause)
                return real(cls, raw, **kwargs)
            finally:
                with me._guard:
                    me.running -= 1

        monkeypatch.setattr(MessageReading, "of", classmethod(watched))
        return self


# --------------------------------------------------------------------------- #
# (a) The reading holds a slot while it is made, and gives it back before the next wait
# --------------------------------------------------------------------------- #


@big_body
async def test_the_reading_of_a_large_message_holds_a_slot_and_gives_it_back_before_rspamd(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port 25 from outside, a message of 61 KB where the threshold is 30 KB. The reading is made
    with one slot held; the slot is given back by the time rspamd is asked (a message that waited
    on rspamd and DNS for seconds held it for all of them, and a slot is for work); the delivery
    then takes its own, as it did: the keeper reads 1, 0, 1. (Fails on 3cd90d2: nothing is held
    while the message is read.)"""
    door = Door(world, "mx")
    assert isinstance(door.handler, InboundHandler)
    rspamd = with_rspamd(door.handler, crowd.keeper, monkeypatch)
    readings = Readings(crowd.keeper).install(monkeypatch)
    held_at_the_delivery: list[int] = []
    real_prepare = inbound_module.prepare_delivery

    def preparing(*args: Any, **kwargs: Any) -> Any:
        held_at_the_delivery.append(crowd.keeper._held)  # noqa: SLF001
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(inbound_module, "prepare_delivery", preparing)
    raw = message_of(60_000)

    assert await door.send(raw) == ACCEPTED

    assert readings.calls[0][:2] == (len(raw), 1), "the first reading is the DATA's: one slot held"
    assert rspamd.held_when_asked == [0], "the slot was given back before rspamd was asked"
    assert held_at_the_delivery == [1], "the delivery holds its own slot, as it did"
    assert crowd.keeper._held == 0  # noqa: SLF001
    assert crowd.said.lines() == [], "nobody waited, nothing was said"


@pytest.mark.parametrize("door_name", ["msa", "mx_auth"])
@big_body
async def test_the_reading_of_a_large_submission_holds_a_slot_and_the_submission_its_own(
    door_name: str,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MSA and port 25 with AUTH: the reading holds a slot, gives it back, and ``submit_as``
    takes its own for the whole of its preparation and commit (nothing is held between them that
    is not a slot of one message). (Fails on 3cd90d2: the reading holds none.)"""
    door = Door(world, door_name)
    readings = Readings(crowd.keeper).install(monkeypatch)
    held_at_the_submission: list[int] = []
    real_prepare = auth_module.prepare_submission

    def preparing(*args: Any, **kwargs: Any) -> Any:
        held_at_the_submission.append(crowd.keeper._held)  # noqa: SLF001
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(auth_module, "prepare_submission", preparing)
    raw = message_of(60_000)

    assert await door.send(raw) == ACCEPTED

    assert readings.calls[0][:2] == (len(raw), 1)
    assert held_at_the_submission and set(held_at_the_submission) == {1}
    assert crowd.keeper._held == 0  # noqa: SLF001


@big_body
async def test_a_small_message_never_waits_and_holds_no_slot(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both slots are held, and a message under the threshold is read and taken in at once, with no
    word from the keeper (a message that needs no slot never waits for one). (Passes on
    3cd90d2: it never did; the test keeps it so.)"""
    readings = Readings(crowd.keeper).install(monkeypatch)
    crowd.enter(SMALL_LARGE + 1)
    crowd.enter(SMALL_LARGE + 2)
    raw = message_of(5_000)
    assert len(raw) < SMALL_LARGE

    reply = await asyncio.wait_for(door.send(raw), 30)

    assert reply == ACCEPTED
    assert readings.calls and readings.calls[0][:2] == (len(raw), 2), (
        "read with the slots as they were"
    )
    assert crowd.keeper._held == 2  # noqa: SLF001
    assert waiting_lines(crowd.said) == []


# --------------------------------------------------------------------------- #
# (a) A message waits on the loop, not in a worker
# --------------------------------------------------------------------------- #


@big_body
async def test_a_large_message_waits_for_a_slot_without_occupying_a_worker_thread(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both slots are held. A third large message waits, says so once, and the default executor,
    made of ONE worker for the test, stays free: a job run through ``asyncio.to_thread`` finishes
    while the message waits (a wait in a worker holds it for up to ``LARGE_SEND_WAIT``: with six
    workers and six messages the transports and the deliveries would have none). When a slot is
    given back the message goes through. (Fails on 3cd90d2: the message does not wait at all.)"""
    loop = asyncio.get_running_loop()
    only_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="the-only-worker")
    loop.set_default_executor(only_worker)
    readings = Readings(crowd.keeper).install(monkeypatch)
    first = crowd.enter(SMALL_LARGE + 1)
    second = crowd.enter(SMALL_LARGE + 2)
    raw = message_of(60_000)
    task = asyncio.create_task(door.send(raw))
    try:
        await until(lambda: len(waiting_lines(crowd.said)) == 1, "the message to wait for a slot")
        (line,) = waiting_lines(crowd.said)
        assert line == f"a send of {len(raw)} bytes waits for a large-send slot (all 2 are in use)"
        assert not task.done() and readings.calls == [], "nothing was read while it waited"

        ran = await asyncio.wait_for(asyncio.to_thread(lambda: "the worker was free"), 5)
        assert ran == "the worker was free"
        assert not task.done()

        first.release()
        assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
        assert any(
            line.startswith(f"a send of {len(raw)} bytes got a large-send slot after ")
            for line in crowd.said.lines()
        )
        assert crowd.said.lines(logging.WARNING) == []
    finally:
        task.cancel()
        second.release()
    assert readings.calls[0][:2] == (len(raw), 2), "read in the slot it was given: both held"


@big_body
async def test_a_large_reading_does_not_need_a_worker_of_the_default_executor(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reading runs on a thread that is not one of the default executor's: with that executor's
    only worker held by a job that waits for the test, a large message is still read (and the slot
    it holds given back), and the reading's thread is not named like a worker. A reading that needed
    a worker while holding a slot, with every worker waiting for a slot, would be a deadlock until
    the patience ran out. The step after the reading, which does use a worker, goes on when the
    worker is free. (Fails on 3cd90d2: the reading is a worker's job, and waits for the one that is
    held.)"""
    loop = asyncio.get_running_loop()
    only_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="the-only-worker")
    loop.set_default_executor(only_worker)
    readings = Readings(crowd.keeper).install(monkeypatch)
    raw = message_of(60_000)
    envelope, session = await door.open(raw)  # (port 25's RCPT needs a worker: before it is held)
    release_worker = threading.Event()
    worker_held = loop.run_in_executor(None, release_worker.wait, PATIENCE)
    task = asyncio.create_task(door.data(envelope, session))
    try:
        await until(lambda: len(readings.calls) == 1, "the reading to be made")
        thread = readings.calls[0][2]
        assert not thread.startswith("the-only-worker"), f"read on {thread}, a default worker"
        assert not task.done(), "the step after the reading needs the worker, which is held"
    finally:
        release_worker.set()
    await worker_held
    assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
    assert crowd.keeper._held == 0  # noqa: SLF001


@big_body
async def test_after_the_patience_a_large_message_goes_ahead_without_a_slot(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait longer than ``LARGE_SEND_WAIT`` goes ahead without a slot (delayed, never refused or
    lost), as a send does: the reading is made only after the patience, the keeper warns once, by
    size, with the words it always used, and the message holds no slot so gives none back (the two
    that hold them are still in). (Fails on 3cd90d2: the reading is not held back at all.)"""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.5)
    readings = Readings(crowd.keeper).install(monkeypatch)
    first = crowd.enter(SMALL_LARGE + 1)
    second = crowd.enter(SMALL_LARGE + 2)
    raw = message_of(60_000)
    began = time.monotonic()

    reply = await asyncio.wait_for(door.send(raw), 60)

    assert reply == ACCEPTED
    first_read = readings.calls[0]
    assert first_read[0] == len(raw) and first_read[3] - began >= 0.5, (
        "read before the patience ran out"
    )
    assert first_read[1] == 2, "read with no slot of its own: the two that were held are all"
    warnings = crowd.said.lines(logging.WARNING)
    assert warnings, "the keeper said nothing"
    assert warnings[0].startswith(f"a send of {len(raw)} bytes got no large-send slot in ")
    assert warnings[0].endswith("; sending it without one")
    assert crowd.keeper._held == 2, "it gave back no slot it did not hold"  # noqa: SLF001
    first.finish()
    second.finish()


# --------------------------------------------------------------------------- #
# (a) No deadlock: a send's halves on different workers, a delivery that holds a slot
# --------------------------------------------------------------------------- #


@big_body
async def test_no_deadlock_when_the_halves_of_the_sends_that_hold_the_slots_run_on_other_workers(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two EAS/EWS sends hold the slots: each took its slot on one worker (its preparation) and
    gives it back on another (its commit, ``LargeMessageSlot`` handed from thread to thread). The
    default executor has TWO workers; six large messages wait for a slot. If a wait took a worker,
    two of them would hold both and the commits could never run: the slots would not come back
    until the patience ran out (5 s here, 120 s in production). Now the commits run at once and
    every message goes through. (Fails on 3cd90d2: no message waits for a slot at DATA.)"""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2, thread_name_prefix="two-workers"))
    handler = Door(world, "mx")
    slots = [submission.LargeMessageSlot(), submission.LargeMessageSlot()]
    for size, slot in zip((SMALL_LARGE + 1, SMALL_LARGE + 2), slots, strict=True):
        assert await asyncio.to_thread(slot.take, size), "the preparation took its slot"
    messages = [message_of(60_000, seed=10 + n) for n in range(6)]
    tasks = [asyncio.create_task(handler.send(raw)) for raw in messages]
    try:
        await until(lambda: len(waiting_lines(crowd.said)) == 6, "all six messages to wait")
        assert not any(task.done() for task in tasks)

        began = time.monotonic()
        await asyncio.wait_for(
            asyncio.gather(*(asyncio.to_thread(slot.release) for slot in slots)), 5
        )
        assert time.monotonic() - began < 2.0, "the commits waited for a worker"

        replies = await asyncio.wait_for(asyncio.gather(*tasks), PATIENCE)
    finally:
        for slot in slots:
            slot.release()
        for task in tasks:
            task.cancel()
    assert replies == [ACCEPTED] * 6
    assert crowd.said.lines(logging.WARNING) == [], "nobody ran out of patience"
    assert crowd.keeper._held == 0  # noqa: SLF001


@big_body
async def test_many_waiting_handlers_leave_the_loop_free_and_never_more_than_the_slots_read(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty large messages wait for a slot while the two are held: the loop answers at once (the
    longest it was kept from a 10 ms tick is far under the half second allowed), a job through the
    executor runs, a small message goes through; then the slots are given back and all forty are
    taken in, with never more than ``MAX_LARGE_SENDS`` readings running at once (each pauses 20 ms
    inside, so that the ones that may overlap do). (Fails on 3cd90d2: they are not held, and the six
    workers read at once.)"""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    readings = Readings(crowd.keeper, pause=0.02).install(monkeypatch)
    handler = Door(world, "msa")
    first = crowd.enter(SMALL_LARGE + 1)
    second = crowd.enter(SMALL_LARGE + 2)
    tasks = [asyncio.create_task(handler.send(message_of(40_000, seed=100 + n))) for n in range(40)]
    try:
        await until(lambda: len(waiting_lines(crowd.said)) == 40, "forty messages to wait")

        worst = 0.0
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            tick = time.monotonic()
            await asyncio.sleep(0.01)
            worst = max(worst, time.monotonic() - tick - 0.01)
        assert worst < 0.5, f"the loop was kept {worst:.2f} s from a 10 ms tick"
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 42), 5) == 42
        small = message_of(5_000, seed=999)
        assert await asyncio.wait_for(handler.send(small), 30) == ACCEPTED
        assert not any(task.done() for task in tasks)

        first.release()
        second.release()
        replies = await asyncio.wait_for(asyncio.gather(*tasks), 5 * PATIENCE)
    finally:
        for task in tasks:
            task.cancel()
    assert replies == [ACCEPTED] * 40
    assert readings.most_at_once <= submission.MAX_LARGE_SENDS, readings.most_at_once
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0  # noqa: SLF001


@big_body
async def test_readings_wait_for_a_delivery_that_holds_a_slot_and_go_through_when_it_is_done(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one slot, a delivery is parked inside its transaction (it holds the slot, the delivery
    lock and the write lock); three large messages arrive and wait on the loop, none is read; the
    delivery goes on and ends, and the three are read, one at a time, and delivered. (Fails on
    3cd90d2: they are read at once, the delivery's slot or not.)"""
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    door = Door(world, "mx")
    assert isinstance(door.handler, InboundHandler)
    parked = Parked(monkeypatch)
    readings = Readings(crowd.keeper).install(monkeypatch)
    # (their RCPTs ask the database, whose write lock the parked delivery will hold: made first)
    arrived = [await door.open(message_of(60_000, seed=30 + n)) for n in range(3)]
    first = message_of(60_000, seed=20)
    delivering = asyncio.create_task(
        asyncio.to_thread(
            door.handler._deliver,  # noqa: SLF001
            [BOB],
            first,
            peer_ip="203.0.113.9",
            helo="relay.remote.example",
            mail_from=SENDER,
        )
    )
    try:
        assert await asyncio.to_thread(parked.inside.wait, 20), "the delivery never got going"
        assert crowd.keeper._held == 1  # noqa: SLF001
        calls_before = len(readings.calls)
        tasks = [asyncio.create_task(door.data(envelope, session)) for envelope, session in arrived]
        await until(lambda: len(waiting_lines(crowd.said)) == 3, "three messages to wait")
        await asyncio.sleep(0.2)
        assert len(readings.calls) == calls_before, "a reading was made while the slot was held"
        assert not any(task.done() for task in tasks)
    finally:
        parked.resume.set()
    await asyncio.wait_for(delivering, PATIENCE)
    replies = await asyncio.wait_for(asyncio.gather(*tasks), 3 * PATIENCE)

    assert replies == [ACCEPTED] * 3
    assert readings.most_at_once == 1
    assert crowd.keeper._held == 0  # noqa: SLF001
    with session_scope(world.factory) as session:
        assert len(session.scalars(select(Item).where(Item.subject == "Photos")).all()) == 4


# --------------------------------------------------------------------------- #
# (a) The keeper's wait on the loop
# --------------------------------------------------------------------------- #

LARGE = submission.LARGE_SEND_BYTES


async def test_a_free_slot_goes_to_a_coroutine_at_once_and_is_given_back_once(
    crowd: Crowd,  # noqa: F811
) -> None:
    """``LargeMessageSlot.take_on_the_loop``: a slot that is free is taken with no wait and no word
    from the keeper; a message under the threshold takes none; a release is given once. (Fails on
    3cd90d2: there is no such method.)"""
    handle = submission.LargeMessageSlot()
    assert await handle.take_on_the_loop(LARGE) is True
    assert crowd.keeper._held == 1  # noqa: SLF001
    handle.release()
    handle.release()
    assert crowd.keeper._held == 0  # noqa: SLF001
    small = submission.LargeMessageSlot()
    assert await small.take_on_the_loop(LARGE - 1) is False
    assert crowd.keeper._held == 0 and crowd.said.lines() == []  # noqa: SLF001


async def test_a_coroutine_waits_on_its_loop_and_is_woken_by_a_give_back_from_a_thread(
    crowd: Crowd,  # noqa: F811
) -> None:
    """Both slots are held by threads. A coroutine that asks says so once, with the words a thread
    uses, and waits without blocking the loop (the ticks go on); when a thread gives a slot back it
    has it. (Fails on 3cd90d2: there is no such method.)"""
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    handle = submission.LargeMessageSlot()
    waiter = asyncio.create_task(handle.take_on_the_loop(LARGE + 2))
    await until(lambda: bool(waiting_lines(crowd.said)), "the coroutine to wait")
    assert waiting_lines(crowd.said) == [
        f"a send of {LARGE + 2} bytes waits for a large-send slot (all 2 are in use)"
    ]
    for _ in range(5):  # (the loop is free: it ticks while the coroutine waits)
        await asyncio.sleep(0.01)
    assert not waiter.done() and crowd.keeper._held == 2  # noqa: SLF001

    first.release()
    assert await asyncio.wait_for(waiter, 5) is True
    assert crowd.keeper._held == 2  # noqa: SLF001
    assert any(
        line.startswith(f"a send of {LARGE + 2} bytes got a large-send slot after ")
        for line in crowd.said.lines()
    )
    handle.release()
    first.finish()
    second.finish()
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_a_give_back_made_on_the_loop_itself_wakes_a_coroutine(
    crowd: Crowd,  # noqa: F811
) -> None:
    """The web's Send gives its slot back from the event loop (``LargeMessageSlot.release``): a
    coroutine that waits is woken by it, in the same loop. (Fails on 3cd90d2.)"""
    holders = [submission.LargeMessageSlot(), submission.LargeMessageSlot()]
    for size, holder in zip((LARGE, LARGE + 1), holders, strict=True):
        assert holder.take(size)
    handle = submission.LargeMessageSlot()
    waiter = asyncio.create_task(handle.take_on_the_loop(LARGE + 2))
    await until(lambda: bool(waiting_lines(crowd.said)), "the coroutine to wait")

    holders[0].release()  # (on the loop's thread)

    assert await asyncio.wait_for(waiter, 5) is True
    holders[1].release()
    handle.release()
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_a_coroutine_that_waits_longer_than_the_patience_goes_ahead_without_a_slot(
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After ``LARGE_SEND_WAIT`` the answer is False (no slot is held), the keeper warns once with
    the words it always used, nothing is left waiting, and what it did not hold it does not give
    back. (Fails on 3cd90d2.)"""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.3)
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    handle = submission.LargeMessageSlot()

    began = time.monotonic()
    assert await handle.take_on_the_loop(LARGE + 2) is False
    assert time.monotonic() - began >= 0.3

    (warning,) = crowd.said.lines(logging.WARNING)
    assert warning.startswith(f"a send of {LARGE + 2} bytes got no large-send slot in ")
    assert warning.endswith("; sending it without one")
    assert crowd.keeper._loop_waiters == []  # noqa: SLF001
    handle.release()
    assert crowd.keeper._held == 2  # noqa: SLF001
    first.finish()
    second.finish()


async def test_a_coroutine_cancelled_while_it_waits_leaves_nothing_behind(
    crowd: Crowd,  # noqa: F811
) -> None:
    """A client that hangs up cancels its handler: it is no longer counted as waiting, holds no
    slot, and a slot that comes free afterwards is free (not spoken for by a coroutine that is
    gone). (Fails on 3cd90d2.)"""
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    handle = submission.LargeMessageSlot()
    waiter = asyncio.create_task(handle.take_on_the_loop(LARGE + 2))
    await until(lambda: bool(waiting_lines(crowd.said)), "the coroutine to wait")

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert crowd.keeper._loop_waiters == []  # noqa: SLF001
    assert crowd.keeper._held == 2  # noqa: SLF001

    first.finish()
    assert crowd.keeper._held == 1  # noqa: SLF001
    third = crowd.enter(LARGE + 3)  # (the freed slot is free: it is let in at once)
    third.finish()
    second.finish()
    handle.release()
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_a_handle_released_while_it_waits_gives_a_slot_it_is_granted_straight_back(
    crowd: Crowd,  # noqa: F811
) -> None:
    """The handle is released (the request ended) while its coroutine still waits: when a slot comes
    free the coroutine takes it, finds the handle released and gives it back; it answers False.
    (Fails on 3cd90d2.)"""
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    handle = submission.LargeMessageSlot()
    waiter = asyncio.create_task(handle.take_on_the_loop(LARGE + 2))
    await until(lambda: bool(waiting_lines(crowd.said)), "the coroutine to wait")

    handle.release()
    first.finish()

    assert await asyncio.wait_for(waiter, 5) is False
    assert crowd.keeper._held == 1  # noqa: SLF001
    second.finish()


def test_a_loop_that_is_gone_does_not_stop_a_give_back(crowd: Crowd) -> None:  # noqa: F811
    """A coroutine waits on a loop that is closed without being stopped properly (a test's loop, a
    process shutting down): the give-back that finds it among the waiters does not raise, and the
    slot is free. (Fails on 3cd90d2.)"""
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    loop = asyncio.new_event_loop()
    handle = submission.LargeMessageSlot()
    waiter = loop.create_task(handle.take_on_the_loop(LARGE + 2))
    try:
        loop.run_until_complete(asyncio.sleep(0.05))
        assert len(crowd.keeper._loop_waiters) == 1  # noqa: SLF001
    finally:
        waiter.cancel()
        loop.run_until_complete(asyncio.gather(waiter, return_exceptions=True))
    stale = loop.create_future()
    crowd.keeper._loop_waiters.append((loop, stale))  # noqa: SLF001
    loop.close()

    first.finish()  # (gives a slot back: wakes the waiter of the closed loop)

    assert crowd.keeper._held == 1  # noqa: SLF001
    second.finish()
    handle.release()


async def test_threads_and_coroutines_contend_for_the_slots_and_every_one_gets_through(
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six threads and six coroutines each take a slot twenty times, with a thread or a coroutine
    always in the way: never more than two are inside, every one of them gets all its turns (no
    waiter is starved, nobody's patience runs out: 60 s here), and no slot is left held. (Fails on
    3cd90d2: the coroutines have no way to ask.)"""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    guard = threading.Lock()
    state = {"inside": 0, "most": 0}

    def enter() -> None:
        with guard:
            state["inside"] += 1
            state["most"] = max(state["most"], state["inside"])

    def leave() -> None:
        with guard:
            state["inside"] -= 1

    def thread_work() -> None:
        for _ in range(20):
            with submission.large_message_slot(LARGE):
                enter()
                time.sleep(0.001)
                leave()

    async def loop_work() -> None:
        for _ in range(20):
            handle = submission.LargeMessageSlot()
            assert await handle.take_on_the_loop(LARGE) is True
            enter()
            await asyncio.sleep(0.001)
            leave()
            handle.release()

    threads = [threading.Thread(target=thread_work, daemon=True) for _ in range(6)]
    for thread in threads:
        thread.start()
    await asyncio.wait_for(asyncio.gather(*(loop_work() for _ in range(6))), 2 * PATIENCE)
    for thread in threads:
        await asyncio.to_thread(thread.join, PATIENCE)

    assert state["most"] <= submission.MAX_LARGE_SENDS, state
    assert not [thread for thread in threads if thread.is_alive()]
    assert crowd.keeper._held == 0  # noqa: SLF001
    assert crowd.said.lines(logging.WARNING) == []


# --------------------------------------------------------------------------- #
# (a) However the reading ends, the slot comes back
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("door_name", ["msa", "mx"])
async def test_a_refused_large_message_gets_the_reply_it_got_and_gives_its_slot_back(
    door_name: str,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message with 501 entities is refused at the end of DATA (``554 5.6.0``), as a small
    message is: with the threshold low enough that it is read in a slot, the reply is the one it
    got and the slot is back. The refusal is made inside the slot. (Fails on 3cd90d2 on the
    assertion about the slot only: none was held while it was read; the reply was the same.)"""
    door = Door(world, door_name)
    raw = sc.many_parts(500)
    reply_without_a_slot = await door.send(raw)  # the real threshold: 27 KB is small
    assert reply_without_a_slot.startswith("554 5.6.0"), reply_without_a_slot
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 20_000)
    readings = Readings(crowd.keeper).install(monkeypatch)

    reply = await door.send(raw)

    assert reply == reply_without_a_slot
    assert readings.calls[0][:2] == (len(raw), 1), "the refused message was read in a slot"
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_a_reading_that_fails_gives_its_slot_back(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reading raises (a bug, a memory error): the error reaches the handler as it did and the
    slot is back before it does. It was held while the reading ran. (Fails on 3cd90d2: no slot was
    held while it ran.)"""
    held: list[int] = []

    def failing(cls: type[MessageReading], raw: bytes, **kwargs: Any) -> MessageReading:
        held.append(crowd.keeper._held)  # noqa: SLF001
        raise RuntimeError("the reading failed")

    monkeypatch.setattr(MessageReading, "of", classmethod(failing))

    with pytest.raises(RuntimeError, match="the reading failed"):
        await door.send(message_of(60_000))

    assert held[0] == 1
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_a_message_that_waits_and_is_cancelled_leaves_no_waiter_and_no_slot(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
) -> None:
    """A client that hangs up while its message waits for a slot: the handler is cancelled, nothing
    waits for it any more and nothing is held for it. (Fails on 3cd90d2: the message does not
    wait.)"""
    first = crowd.enter(SMALL_LARGE + 1)
    second = crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(door.send(message_of(60_000)))
    await until(lambda: bool(waiting_lines(crowd.said)), "the message to wait for a slot")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert crowd.keeper._loop_waiters == []  # noqa: SLF001
    assert crowd.keeper._held == 2  # noqa: SLF001
    first.finish()
    second.finish()


async def test_a_message_cancelled_while_it_is_read_keeps_its_slot_until_the_reading_ends(
    door: Door,
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler is cancelled while its reading runs: the reading goes on in its thread (a thread
    cannot be stopped) and it is still a whole-message parse in memory, so the slot stays held until
    it ends, and no longer. (Fails on 3cd90d2: no slot is held.)"""
    started = threading.Event()
    go_on = threading.Event()
    real = MessageReading.__dict__["of"].__func__

    def slow(cls: type[MessageReading], raw: bytes, **kwargs: Any) -> MessageReading:
        started.set()
        assert go_on.wait(PATIENCE), "the test never let the reading go on"
        return real(cls, raw, **kwargs)

    monkeypatch.setattr(MessageReading, "of", classmethod(slow))
    task = asyncio.create_task(door.send(message_of(60_000)))
    assert await asyncio.to_thread(started.wait, 20), "the reading never started"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert crowd.keeper._held == 1, "the reading still runs: its slot is still held"  # noqa: SLF001

    go_on.set()
    await until(lambda: crowd.keeper._held == 0, "the reading to end and give its slot back")  # noqa: SLF001


# --------------------------------------------------------------------------- #
# (a) The allocator trim
# --------------------------------------------------------------------------- #


@linux_only
async def test_a_trim_between_the_reading_and_the_delivery_is_harmless_and_the_trim_still_fires(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reading gives its slot back with none left, which schedules a trim; rspamd is slow (the
    test holds it), so the timer fires BETWEEN the reading and the delivery, at a moment no large
    message is in the process: one trim, in its thread, and the message, which the trim never
    touches (it frees what nobody holds), goes on to be delivered; the delivery's own end schedules
    the next. Two trims in all, each from a keeper that looked at its counters when it fired.
    (Fails on 3cd90d2: the reading holds no slot, so nothing is scheduled between.)"""
    monkeypatch.setattr(submission, "TRIM_DELAY", 0.05)
    calls = fake_glibc(monkeypatch)
    door = Door(world, "mx")
    assert isinstance(door.handler, InboundHandler)
    gate = asyncio.Event()
    rspamd = with_rspamd(door.handler, crowd.keeper, monkeypatch, gate=gate)
    task = asyncio.create_task(door.send(message_of(60_000)))
    await asyncio.wait_for(rspamd.asked.wait(), PATIENCE)
    assert crowd.keeper._held == 0  # noqa: SLF001

    await asyncio.to_thread(wait_for_trims)
    assert [call.name for call in calls] == [TRIM_THREAD], "the trim after the reading fired, idle"
    gate.set()
    assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
    await asyncio.to_thread(wait_for_trims)

    assert [call.name for call in calls] == [TRIM_THREAD, TRIM_THREAD]
    assert all(call.pad == 0 for call in calls)
    with session_scope(world.factory) as session:
        assert len(session.scalars(select(Item).where(Item.subject == "Photos")).all()) == 1


@linux_only
async def test_a_delivery_that_has_its_slot_when_the_trim_fires_is_not_trimmed_under(
    small_slots: None,
    crowd: Crowd,  # noqa: F811
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the delivery has taken its own slot by the time the reading's trim fires, the trim finds
    a large message in the process and does nothing, and the delivery's own end schedules the next:
    one trim in all, after the delivery. The delivery is parked in its transaction until the timer
    has fired. (Passes on 3cd90d2: the same end state, one trim after the delivery.)"""
    monkeypatch.setattr(submission, "TRIM_DELAY", 0.2)
    calls = fake_glibc(monkeypatch)
    door = Door(world, "mx")
    parked = Parked(monkeypatch)
    task = asyncio.create_task(door.send(message_of(60_000)))
    assert await asyncio.to_thread(parked.inside.wait, 20), "the delivery never got going"
    assert crowd.keeper._held == 1  # noqa: SLF001

    await asyncio.to_thread(wait_for_trims)
    assert calls == [], "the timer fired while a large message was in: nothing is trimmed"
    parked.resume.set()
    assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
    await asyncio.to_thread(wait_for_trims)

    assert [call.name for call in calls] == [TRIM_THREAD]


# --------------------------------------------------------------------------- #
# (a) The memory: six large text messages at once cost what two do
# --------------------------------------------------------------------------- #

TEXT_SIZE = 2 * MIB


async def peak_of_readings(sizes: list[int], *, wide: bool) -> int:
    """The most Python memory ``sizes`` large text messages hold above the start while their
    readings are made at once (``read_and_check``, as six DATA handlers make them), the readings
    kept as the handlers keep them while they wait for rspamd, in every thread."""
    messages = [text_message(size, seed=n, wide=wide) for n, size in enumerate(sizes)]
    envelope = Envelope()
    envelope.mail_from = SENDER
    envelope.rcpt_tos = [BOB]
    session = _smtp_session()
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        results = await asyncio.gather(
            *(read_and_check(session, envelope, raw, DEFAULT_LIMITS, "inbound") for raw in messages)
        )
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert all(refusal is None and reading is not None for refusal, reading in results)
    del results
    return peak


@pytest.mark.parametrize("shape", ["ascii", "wide"])
async def test_six_large_text_messages_read_at_once_cost_what_two_do(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six messages of 2 MiB that are one text part of short lines each, read at once: at most 3.0
    times what one of them costs alone (two readings in their slots, and what the other four kept,
    their payload text: 2.0 to 2.4 x measured), where six workers read them all at once (4.0 to 4.3
    x measured on 3cd90d2, as far as the six overlap). The parser holds 13.9 x a text message (a
    line object for each line and the payload text), so at 32 MiB on port 25 six at once are 2.7
    GiB and past the service's cap; with the slots they are two. ``wide``: the same with
    characters beyond Latin-1. (Fails on 3cd90d2.)

    The parser's cost is the premise of the bound, and it was taken away for a text part: its
    lines are not line objects any more (``headerguard.TEXT_RUNS_ENABLED``), a reading holds what
    it keeps, and six cost six texts (5.8 x one reading for ASCII, 3.5 x beyond Latin-1;
    ``test_text_parts.py`` pins those figures). So the premise is made the way the parser
    still meets it, with the runs of text lines off (their switch; a message they fall back on):
    the bound, the shapes and the slots are as they were."""
    monkeypatch.setattr("pyexchangeserver.content.headerguard.TEXT_RUNS_ENABLED", False)
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())  # noqa: SLF001
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    wide = shape == "wide"
    alone = await peak_of_readings([TEXT_SIZE], wide=wide)
    together = await peak_of_readings([TEXT_SIZE] * 6, wide=wide)
    ratio = together / alone
    assert ratio <= 3.0, (
        f"{together / MIB:.0f} MiB for six, {alone / MIB:.0f} MiB for one: {ratio:.2f} x"
    )
    await asyncio.to_thread(wait_for_trims)


# --------------------------------------------------------------------------- #
# (a) What a client sees, and what is stored, is what it was
# --------------------------------------------------------------------------- #

#: The paths and shapes of the one-reading digests that go through DATA.
DATA_CASES = [
    (path, shape)
    for path, shape in sc.CASES
    if path in ("smtp_587", "smtp_25", "inbound", "inbound_two", "rule_redirect")
]


@pytest.mark.parametrize(("path", "shape"), DATA_CASES, ids=[f"{p}: {s}" for p, s in DATA_CASES])
async def test_what_is_stored_replied_and_relayed_is_what_it_was_with_the_slots_in_play(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-reading scenarios through the three doors, with the threshold at 20 KB so that the
    shapes that are more than that are read in a slot (the real one is 1 MiB, which none of them
    is): the replies, the rows of every copy, the queue and the refusals logged are the digests
    recorded there, which are the digests of the code before the DATA-time reading. (Passes on
    3cd90d2: nothing a client sees changes.)"""
    from sending.test_one_reading import GOLDEN

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 20_000)
    result = await sc.run_case(path, shape, tmp_path, monkeypatch)
    assert sc.digest(result) == GOLDEN[(path, shape)], f"{path} / {shape}"


# --------------------------------------------------------------------------- #
# (b) An unedited draft stored with LF line ends
# --------------------------------------------------------------------------- #

LF_PATHS = (
    "ews_senditem_lf",
    "ews_senditem_lf_sendonly",
    "ews_update_flag_lf_sendonly",
    "ews_update_flag_lf_saved",
)

#: The margin the tests below keep over the target: 3 x the message, less 5 %.
MARGIN = 3.0 * 0.95


@pytest.mark.parametrize("path", LF_PATHS)
@big_body
async def test_an_unedited_lf_draft_is_sent_at_three_times_its_message_less_a_margin(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
) -> None:
    """EWS SendItem and UpdateItem (the draft marked read) of a draft of 8 MiB of photos stored with
    LF line ends, that the send does not edit: what Python and SQLite hold at once, in multiples of
    the largest message the send stored (the CRLF wire copy), at most 2.85 x (3 x less 5 %). The
    gates (``test_gates.py``) hold the target itself. (Fails on 3cd90d2: 3.56 to 3.77 x,
    three runs, spread under 0.01 x.)"""
    rig = await rig_for(path, 8)
    send = await gates.EXTRA_PATHS[path][0](rig)
    peak = await peak_of_send(send, rig.world)
    assert peak.multiple <= MARGIN, peak.describe()


@pytest.mark.parametrize("path", ["ews_senditem_lf", "ews_update_flag_lf_saved"])
@big_body
async def test_when_the_wire_copy_of_an_lf_draft_is_read_nothing_but_it_is_alive(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wire copy of an LF draft (CRLF, a message of its own) cannot be read from the reading of
    the stored MIME, so it is read in full: when that read begins, what Python holds above the start
    of the request is the wire copy and little else, at most 1.3 x the message (the first reading's
    decoded photos, 0.7 x, and the stored MIME, 1.0 x, are let go of: 1.0 x now, 2.7 x on 3cd90d2
    with all three alive). The stored MIME is read first, for the decision. (Fails on 3cd90d2.)"""
    rig = await rig_for(path, 8)
    send = await gates.EXTRA_PATHS[path][0](rig)
    seen: list[tuple[int, int]] = []
    real = MessageReading.__dict__["of"].__func__
    base = 0

    def reading(cls: type[MessageReading], raw: bytes, **kwargs: Any) -> MessageReading:
        gc.collect()
        seen.append((len(raw), tracemalloc.get_traced_memory()[0] - base))
        return real(cls, raw, **kwargs)

    monkeypatch.setattr(MessageReading, "of", classmethod(reading))
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        await send.run()
    finally:
        tracemalloc.stop()
    assert len(seen) == 2, f"two reads, the stored MIME and the wire copy: {seen}"
    (stored, _), (wire, alive) = seen
    assert wire > stored, "the second read is the CRLF wire copy"
    assert alive <= 1.3 * wire, f"{alive / wire:.2f} x the message alive when it was read"


def test_the_first_reading_is_let_go_of_before_the_wire_copy_is_made() -> None:
    """The reading of an LF message cannot be shared with its wire copy (CRLF: its body is longer),
    and is not alive while the copy is made: when the wire message begins to be made, what Python
    holds above the start (the message was made before it) is at most 0.2 x the message, where the
    reading's decoded photos are 0.7 x of it, alive with the message and the copy at the peak of
    2.7 x. (Fails on 3cd90d2: the reading is alive until the copy has been read.)"""
    raw = lf_message(6 * MIB)
    seen: list[int] = []
    real = submission._prepare_for_transmission  # noqa: SLF001
    base = 0

    def making(*args: Any, **kwargs: Any) -> Any:
        gc.collect()
        seen.append(tracemalloc.get_traced_memory()[0] - base)
        return real(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(submission, "_prepare_for_transmission", making)
        gc.collect()
        tracemalloc.start(1)
        try:
            base = tracemalloc.get_traced_memory()[0]
            # (the reading is handed over: the temporary is the call's alone)
            submission.prepare_submission(
                raw, sender=ALICE, read_wire_copy=True, reading=MessageReading.of(raw)
            )
        finally:
            tracemalloc.stop()
    assert len(seen) == 1
    assert seen[0] <= 0.2 * len(raw), f"{seen[0] / len(raw):.2f} x the message alive then"


BODY_ENDS = {
    "CRLF throughout": (b"Subject: x\r\n\r\nline one\r\nline two\r\n", True),
    "no body": (b"Subject: x\r\n\r\n", True),
    "no blank line": (b"Subject: x\r\n", True),
    "an LF body": (b"Subject: x\r\n\r\nline one\nline two\n", False),
    "a lone CR in the body": (b"Subject: x\r\n\r\nline one\rline two\r\n", False),
    "an LF in the body among CRLFs": (b"Subject: x\r\n\r\nline one\r\nline two\n", False),
    # (the header block's own line ends are the edit's to change, not the body's)
    "an LF header block over a CRLF body": (b"Subject: x\n\r\nline one\r\nline two\r\n", True),
    "an LF message": (b"Subject: x\nTo: y\n\nline one\nline two\n", False),
}


@pytest.mark.parametrize("name", list(BODY_ENDS))
def test_the_body_of_a_message_is_crlf_when_every_line_end_of_it_is(name: str) -> None:
    """``_body_is_crlf``, which decides that the wire copy of a message (made CRLF throughout)
    shares no body with it: counts of the body's own line ends, from where the parser reads it
    (a header block with other line ends and a body that is CRLF has its body as it was, so its
    reading may be shared). (Fails on 3cd90d2: there is no such function.)"""
    raw, expected = BODY_ENDS[name]
    assert submission._body_is_crlf(raw) is expected  # noqa: SLF001


def test_a_message_the_parser_reads_another_way_than_the_splitter_has_no_shared_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the parser has no body offset to give (``body_offset`` is None: it pushes a header
    line back into the body) no copy shares the reading, and the answer
    is no. (Fails on 3cd90d2: there is no such function.)"""
    monkeypatch.setattr(submission, "body_offset", lambda raw: None)
    assert submission._body_is_crlf(b"Subject: x\r\n\r\nbody\r\n") is False  # noqa: SLF001


def test_a_reading_found_not_to_be_shareable_at_the_end_goes_before_the_copy_is_read() -> None:
    """The identity gate's copy of an LF draft (a Sender header written, as for a send on behalf:
    the gate makes the line ends CRLF) is what is sent, and the reading is of the LF draft, which
    the copy's body is not: that is found out only when the copy is asked to share it, and the
    reading is let go of then, before the copy is read in full (at most 0.2 x the message alive
    when that read begins, where the reading's decoded photos are 0.7 x). (Fails on 3cd90d2: the
    reading is alive during the read.)"""
    from pyexchangeserver.content.headeredit import edit_headers

    raw = lf_message(6 * MIB)
    gated = edit_headers(raw, add=[("Sender", ALICE)])
    assert gated != raw and b"\n" not in gated.replace(b"\r\n", b"")
    seen: list[int] = []
    real = MessageReading.__dict__["of"].__func__
    base = 0

    def reading(cls: type[MessageReading], data: bytes, **kwargs: Any) -> MessageReading:
        if len(data) == len(gated):
            gc.collect()
            seen.append(tracemalloc.get_traced_memory()[0] - base)
        return real(cls, data, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(MessageReading, "of", classmethod(reading))
        gc.collect()
        tracemalloc.start(1)
        try:
            base = tracemalloc.get_traced_memory()[0]
            ready = submission.prepare_submission(
                gated, sender=ALICE, read_wire_copy=True, reading=MessageReading.of(raw)
            )
        finally:
            tracemalloc.stop()
    assert ready.wire_mime is gated and ready.wire_reading is not None
    assert len(seen) == 1
    assert seen[0] <= 0.2 * len(gated), f"{seen[0] / len(gated):.2f} x the message alive then"


@pytest.mark.parametrize(
    ("path", "said_once"), [("ews_senditem_lf", True), ("ews_senditem", False)]
)
@big_body
async def test_the_second_read_of_an_lf_draft_is_said_once_and_a_crlf_draft_is_read_once(
    path: str,
    said_once: bool,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An LF draft's wire copy is read a second time and the reading logs it (INFO, sizes only,
    from the reading's own logger: ``read_for``'s line, which the operator greps); a CRLF draft
    (the same send, the stored MIME relayed as it is) shares its one reading and says nothing. The
    first reading is let go of where it cannot be shared, and that must not be where the line is
    lost. (Passes on 3cd90d2: the same lines.)"""
    from sending.test_one_reading import make_ews_senditem

    rig = await rig_for(path, 1)
    send = await gates.EXTRA_PATHS[path][0](rig) if said_once else await make_ews_senditem(rig)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.content.reading"):
        await send.run()
    said = [r.getMessage() for r in caplog.records if "is read again" in r.getMessage()]
    if said_once:
        assert len(said) == 1 and re.fullmatch(r"a message of \d+ bytes is read again.*", said[0])
        assert "@" not in said[0], "no address in the log"
    else:
        assert said == []


# --- the pieces: what ``prepare_submission`` lets go of, and when -----------------------------


def lf_message(size: int, *, seed: int = 5) -> bytes:
    """A message of about ``size`` bytes of photos, to Bob and Carol, with LF line ends."""
    return sc.lf(
        sc.with_envelope(sc.photos(count=4, each=size // 5, seed=seed), to=f"{BOB}, {CAROL}")
    )


class Events:
    """What happened, in order, to a message that is prepared for sending: ``spend`` (the caller's
    hook), ``read`` (a whole-message read, ``MessageReading.of``)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        real = MessageReading.__dict__["of"].__func__
        events = self.events

        def reading(cls: type[MessageReading], raw: bytes, **kwargs: Any) -> MessageReading:
            events.append("read")
            return real(cls, raw, **kwargs)

        monkeypatch.setattr(MessageReading, "of", classmethod(reading))

    def spend(self) -> None:
        self.events.append("spend")


def test_the_first_reading_is_let_go_of_before_a_wire_copy_that_cannot_share_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``prepare_submission(spend=...)`` with the reading of an LF message: the wire copy is CRLF, a
    message of its own, the reading cannot be shared with it, and the caller's hook runs BEFORE the
    wire copy is read in full: ``["spend", "read"]``. (Fails on 3cd90d2: there is no ``spend``.)"""
    raw = lf_message(200 * KIB)
    first = MessageReading.of(raw)
    events = Events(monkeypatch)

    ready = submission.prepare_submission(
        raw, sender=ALICE, read_wire_copy=True, reading=first, spend=events.spend
    )

    assert events.events == ["spend", "read"]
    assert ready.wire_reading is not None
    assert ready.wire_mime == raw.replace(b"\n", b"\r\n")


def test_a_reading_that_can_be_shared_is_shared_and_the_hook_runs_once_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The message is CRLF already and the wire copy only differs in its header block (a stamp, a
    Bcc strip): the reading is shared, nothing is read, and the hook runs once, after. (Fails on
    3cd90d2: there is no ``spend``.)"""
    raw = sc.with_envelope(
        sc.photos(count=4, each=40_000, seed=6, stamped=False, bcc=sc.DAN),
        to=f"{BOB}, {CAROL}",
        stamped=False,
    )
    first = MessageReading.of(raw)
    events = Events(monkeypatch)

    ready = submission.prepare_submission(
        raw, sender=ALICE, read_wire_copy=True, reading=first, spend=events.spend
    )

    assert events.events == ["spend"], "no read: the wire copy is read from the first reading"
    assert ready.wire_reading is not None and ready.wire_mime != raw


@pytest.mark.parametrize(
    ("read_wire_copy", "reading"),
    [(False, True), (True, False), (False, False)],
    ids=["no copy asked for", "no reading given", "neither"],
)
def test_the_hook_runs_once_whatever_is_read(
    read_wire_copy: bool, reading: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's hook is told once that the message is let go of, also when no wire copy is read
    (a send that stores no copy) or no reading was handed over. (Fails on 3cd90d2: there is no
    ``spend``.)"""
    raw = lf_message(60 * KIB)
    events = Events(monkeypatch)
    handed = MessageReading.of(raw) if reading else None
    events.events.clear()

    submission.prepare_submission(
        raw, sender=ALICE, read_wire_copy=read_wire_copy, reading=handed, spend=events.spend
    )

    assert events.events.count("spend") == 1


def test_a_hook_that_raises_does_not_fail_the_send(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A caller's hook is a courtesy (it lets go of what the caller holds); a send is not failed by
    one that breaks, and the wire copy is still read in advance, as it was. (Fails on 3cd90d2:
    there is no ``spend``.)"""
    raw = lf_message(60 * KIB)
    first = MessageReading.of(raw)

    def broken() -> None:
        raise RuntimeError("no")

    with caplog.at_level(logging.WARNING):
        ready = submission.prepare_submission(
            raw, sender=ALICE, read_wire_copy=True, reading=first, spend=broken
        )

    assert ready.wire_reading is not None
    assert any("let go of" in r.getMessage() for r in caplog.records)


def test_a_prepared_send_hands_its_reading_over_once() -> None:
    """``PreparedSend.take_reading`` gives the reading and no longer holds it, as ``take_raw`` gives
    the bytes. (Fails on 3cd90d2: there is no such method.)"""
    from pyexchangeserver import outgoing

    reading = MessageReading.of(lf_message(60 * KIB))
    prepared = outgoing.PreparedSend(raw=b"x", recipients=[], meeting=False, reading=reading)

    assert prepared.take_reading() is reading
    assert prepared.reading is None and prepared.take_reading() is None


def test_a_prepared_draft_is_let_go_of_whole_and_the_draft_of_a_session_is_not(
    world: World,  # noqa: F811
) -> None:
    """``let_go_of_message`` empties a draft's snapshot (its files and its MIME) and the transient
    item made of it (its files, and its MIME to the last byte, where ``let_go_of_bodies`` keeps the
    header block for the envelope), and refuses a draft that belongs to a session, whose rows it
    would write. (Fails on 3cd90d2: there is no such function.)"""
    from pyexchangeserver import outgoing

    draft = store(world, photos_message(100 * KIB, photos=2, seed=2), SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session:
        row = session.get(Item, draft.id)
        assert row is not None
        snapshot = outgoing.read_draft_snapshot(session, row)
        item = outgoing.draft_from_snapshot(snapshot)
        assert snapshot.mime_blob and any(a.content for a in snapshot.attachments)

        outgoing.let_go_of_message(snapshot, item)

        assert snapshot.mime_blob is None and snapshot.files_read is False
        assert all(a.content is None for a in snapshot.attachments)
        assert item.mime_blob is None and all(a.content is None for a in item.attachments)
        again = outgoing.read_draft_snapshot(session, row)
        with pytest.raises(ValueError, match="belongs to a session"):
            outgoing.let_go_of_message(again, row)


def test_the_snapshot_of_a_relayed_draft_holds_no_message_once_its_send_is_prepared(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EWS ``prepare_draft`` of an LF draft that is relayed as it is stored: when it returns, the
    snapshot (which the request's facts hold until the end) and the item made of it hold no MIME,
    and the wire copy in what it made is the stored one made CRLF, with the time it is sent for its
    Date. The stored MIME was 1.0 x the message alive beside the wire copy, for the length of the
    request. (Fails on 3cd90d2.)"""
    from pyexchangeserver import outgoing
    from pyexchangeserver.ews.access import read_send_identity
    from pyexchangeserver.ews.operations.sending import prepare_draft
    from sending.test_untested_paths import update_context

    monkeypatch.setattr(
        submission, "format_datetime", lambda _now: "Thu, 15 Oct 2026 08:00:00 +0000"
    )
    raw = lf_message(400 * KIB)
    draft = store(world, raw, SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session:
        ctx = update_context(session)
        item = session.get(Item, draft.id)
        assert item is not None
        snapshot = outgoing.read_draft_for_send(
            session, item, relay_meetings=True, limits=DEFAULT_LIMITS
        )
        assert snapshot.mime_blob == raw and snapshot.decision is not None
        assert snapshot.decision.relays, "the stored MIME is relayed as it is"
        prepared = prepare_draft(
            snapshot,
            read_send_identity(ctx.access),
            DEFAULT_LIMITS,
            read_copy=True,
            mailbox=ctx.mailbox,
        )
    assert prepared.refusal is None and prepared.submission is not None
    head, blank, body = raw.replace(b"\n", b"\r\n").partition(b"\r\n\r\n")
    kept = [line for line in head.split(b"\r\n") if not line.startswith(b"Date:")]
    assert len(kept) == head.count(b"\r\n"), "the draft had one Date"
    dated = b"\r\n".join([*kept, b"Date: Thu, 15 Oct 2026 08:00:00 +0000"])
    assert prepared.submission.wire_mime == dated + blank + body
    assert prepared.submission.wire_reading is not None
    assert snapshot.mime_blob is None, "the snapshot still holds the stored MIME"


# --- the bytes: what is stored and sent of an LF draft is what 3cd90d2 stored and sent -----------

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on a ``git
#: archive`` of 3cd90d2 (with this file copied into its ``tests/``: the scenario world as it is,
#: which pins SRS's clock), it is how ``GOLDEN20`` below was made; run on any version, it gives the
#: dumps to compare when a digest differs.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: The drafts sent as they are stored, by name (``sc.DRAFTS_219``), each stored
#: with LF line ends (:func:`sc.lf`: a draft with other line ends is stored as it is).
LF_DRAFTS = [name for name in sc.DRAFTS_219 if name != "bare LF line ends"]
#: The shapes the shorter lists run on: Bcc rows and header, an alias From, HTML with inline images,
#: files of several sizes around the base64 line, a From the gate rewrites, a meeting, a message
#: whose header words are defanged or 8-bit.
SOME_DRAFTS = [
    "a plain note",
    "a note with a Bcc header and a Bcc row",
    "an alias From and Bcc rows",
    "an alias From and a large message",
    "nine large photos with a Bcc header",
    "html with inline images",
    "From someone else",
    "three photos of 57 bytes",
    "three photos of 58368 bytes",
]
MORE_DRAFTS = [
    *SOME_DRAFTS,
    "a signed message",
    "a calendar request",
    "long folded headers",
    "8-bit headers",
    "a word that decodes to a line break",
    "a winmail.dat",
]

#: (path, shape): ``senditem_saved`` and ``senditem_sendonly`` are SendItem with and without
#: ``SaveItemToFolder``; ``update_flag_saved`` and ``update_flag_sendonly`` an UpdateItem that marks
#: the draft read, sent with and without a Sent copy.
LF_CASES: list[tuple[str, str]] = [
    *(("senditem_saved", name) for name in LF_DRAFTS),
    *(("senditem_sendonly", name) for name in SOME_DRAFTS),
    *(("update_flag_saved", name) for name in MORE_DRAFTS),
    *(("update_flag_sendonly", name) for name in SOME_DRAFTS),
]


async def send_item_of(
    env: sc.Env, raw: bytes, after: Callable[[sc.Env, Item], None] | None, *, save: bool
) -> dict[str, Any]:
    """The draft ``raw`` stored in Drafts (with ``after`` done to its row: Bcc rows) and sent by one
    SendItem, with or without a Sent copy."""
    client = await sc.with_servers(env)
    draft = sc.store(env, raw, SpecialFolder.DRAFTS)
    if after is not None:
        after(env, draft)
    reference = encode_item_id(draft.mailbox_id, draft.mid)
    inner = (
        f'<m:SendItem SaveItemToFolder="{"true" if save else "false"}"><m:ItemIds>'
        f'<t:ItemId Id="{reference}"/></m:ItemIds></m:SendItem>'
    )
    return {"answer": await sc._ews(client, inner)}  # noqa: SLF001


async def run_lf_case(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path on one LF draft, in a fresh world: the answer, the refusals logged, everything
    stored and queued (``sc.dump_world``) and the change numbers it took."""
    from sending.test_untested_paths import numbers_of

    build, after = sc.DRAFTS_219[shape]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        raw = sc.lf(build())  # (inside the world: it pins the generator's random boundaries)
        result: dict[str, Any]
        try:
            if path.startswith("senditem"):
                result = await send_item_of(env, raw, after, save=path.endswith("saved"))
            else:
                update_path = (
                    "ews_update_saved" if path.endswith("saved") else "ews_update_sendonly"
                )
                result = await sc.ews_update_send(env, raw, update_path, f"{shape} / flag")
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {
            **result,
            "logs": sorted(logs),
            **sc.dump_world(env.factory),
            "numbers": numbers_of(env.factory),
        }


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: (path, shape) -> the digest of the dump of 3cd90d2 (recorded twice, on a ``git archive`` of it:
#: the two recordings are the same digests). Those of the paths that send a draft over EWS were
#: recorded again when it got the time it is sent for its Date: that field of the message (and
#: ``date_sent``) is all that differs in the dumps.
GOLDEN20: dict[tuple[str, str], str] = {
    ("senditem_saved", "8-bit headers"): "393ec999119027e552ba4d30",
    ("senditem_saved", "From someone else"): "c4cea189e5d4041637956be6",
    ("senditem_saved", "a calendar request"): "cee91bc539e33c954dba5b11",
    ("senditem_saved", "a header block over the limit"): "b0459e890fdc848ca3d4531d",
    ("senditem_saved", "a note with a Bcc header"): "694a619e26f83c2eab337bad",
    ("senditem_saved", "a note with a Bcc header and a Bcc row"): "d8e4d0da586083ebf48146ad",
    ("senditem_saved", "a note with no Date or Message-ID"): "acaaf4800cf950c4b686a3da",
    ("senditem_saved", "a plain note"): "72aecf2fbd7e0289e478adc0",
    ("senditem_saved", "a signed message"): "f53972bf50e59b5125078831",
    ("senditem_saved", "a winmail.dat"): "d1edc535dd3b9c2b9310a1aa",
    ("senditem_saved", "a word that decodes to a line break"): "d45326f8d54e495ae2f47bef",
    ("senditem_saved", "an alias From and Bcc rows"): "a6b45820af25ff63713f2d20",
    ("senditem_saved", "an alias From and a large message"): "a2622d920221384c2c47011e",
    ("senditem_saved", "html with inline images"): "d088613c2a35c87d6da38d67",
    ("senditem_saved", "lone CR line ends"): "3fae96f0739ad5561c22a58f",
    ("senditem_saved", "long folded headers"): "3ec15ee8720d756c61ab548e",
    ("senditem_saved", "nine large photos with a Bcc header"): "f701cd5364728f960f4d130f",
    ("senditem_saved", "nine large photos with a Bcc row"): "4f5e12d73d4acd87105575d7",
    ("senditem_saved", "nine large photos, no Date or Message-ID"): "d006ee2f42852cb10d472239",
    ("senditem_saved", "nine small photos with a Bcc header"): "b466510096dee9efeaca06c3",
    ("senditem_saved", "nobody to send to"): "713cc887059d85181ac205d4",
    ("senditem_saved", "three photos of 0 bytes"): "ba5f6ef6cabef646460fdd7c",
    ("senditem_saved", "three photos of 1 bytes"): "90571bda63422e66c9c4b7f2",
    ("senditem_saved", "three photos of 1824 bytes"): "8f08de38112552232285f9ac",
    ("senditem_saved", "three photos of 56 bytes"): "ba49f46736e93527ab702780",
    ("senditem_saved", "three photos of 57 bytes"): "2482b275cdbfee24d767edb5",
    ("senditem_saved", "three photos of 58 bytes"): "823dc8273a7cbace8f908eee",
    ("senditem_saved", "three photos of 58368 bytes"): "69a0785fe8c01e51ce9af39c",
    ("senditem_saved", "three photos of 58369 bytes"): "998495ed3e7f115bda763e1a",
    ("senditem_sendonly", "From someone else"): "c4cea189e5d4041637956be6",
    ("senditem_sendonly", "a note with a Bcc header and a Bcc row"): "ba13adbc44ce28881e26ea87",
    ("senditem_sendonly", "a plain note"): "9fe5dbb5f25f61cb59eeeb5b",
    ("senditem_sendonly", "an alias From and Bcc rows"): "7af8b263bedebf76f72832f4",
    ("senditem_sendonly", "an alias From and a large message"): "3eefd1b0536e37ece04ce59a",
    ("senditem_sendonly", "html with inline images"): "19f9738f163ff9e5dccb3241",
    ("senditem_sendonly", "nine large photos with a Bcc header"): "aaa0c22780c421f1614dcd22",
    ("senditem_sendonly", "three photos of 57 bytes"): "8d212e6c1286b275dea7a1bf",
    ("senditem_sendonly", "three photos of 58368 bytes"): "65a95077cd0722ceb8c565e9",
    ("update_flag_saved", "8-bit headers"): "dadbd2a562926da9d4df0db8",
    ("update_flag_saved", "From someone else"): "e481a9cf74fdcc7a06db2950",
    ("update_flag_saved", "a calendar request"): "386c7cf25640f136f1b2607d",
    ("update_flag_saved", "a note with a Bcc header and a Bcc row"): "e97d991f904c870f64b978eb",
    ("update_flag_saved", "a plain note"): "1f2b88dea869066d436b2b2b",
    ("update_flag_saved", "a signed message"): "e0a4e51ed6d6e7751a32b586",
    ("update_flag_saved", "a winmail.dat"): "da4f890456296108df344de2",
    ("update_flag_saved", "a word that decodes to a line break"): "b1b4959a479be156922d5abc",
    ("update_flag_saved", "an alias From and Bcc rows"): "9f8b1cc848669d4393914fea",
    ("update_flag_saved", "an alias From and a large message"): "257611951c86430606cf575e",
    ("update_flag_saved", "html with inline images"): "6e5b8816df3bad14223d6921",
    ("update_flag_saved", "long folded headers"): "1cb5af14e50086e12678ed0c",
    ("update_flag_saved", "nine large photos with a Bcc header"): "6999aa9edd73f1f9bc3e88c9",
    ("update_flag_saved", "three photos of 57 bytes"): "d14c097ed45bb53d9ea2175b",
    ("update_flag_saved", "three photos of 58368 bytes"): "b4bf534b1940e5c78f323c0f",
    ("update_flag_sendonly", "From someone else"): "e481a9cf74fdcc7a06db2950",
    ("update_flag_sendonly", "a note with a Bcc header and a Bcc row"): "8f0f7cf920452c257958238e",
    ("update_flag_sendonly", "a plain note"): "4f472f7ea1692a3614066c86",
    ("update_flag_sendonly", "an alias From and Bcc rows"): "41133e9ce5d94f081ee1e84b",
    ("update_flag_sendonly", "an alias From and a large message"): "27014fe7ea9dcc424bef3a12",
    ("update_flag_sendonly", "html with inline images"): "bc141771497821e03237628d",
    ("update_flag_sendonly", "nine large photos with a Bcc header"): "bb7eecab8277d33e430eac4d",
    ("update_flag_sendonly", "three photos of 57 bytes"): "09c4f09d7eb2b42ce7bf8e8a",
    ("update_flag_sendonly", "three photos of 58368 bytes"): "e520a97ce8e632433e027366",
}


@pytest.mark.parametrize(("path", "shape"), LF_CASES, ids=[f"{p}: {s}" for p, s in LF_CASES])
@big_body
async def test_what_is_stored_and_sent_of_an_lf_draft_is_what_3cd90d2_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every draft of the corpus, stored with LF line ends and sent by SendItem (with and without a
    Sent copy) and by an UpdateItem that marks it read (with and without): the answer, the refusals
    logged, the wire message and the queue, the rows of every copy (item, recipients, attachments,
    properties) and the change numbers, digested; the digests are those of 3cd90d2. The first
    reading and the stored MIME are let go of earlier now, and nothing a client sees or a row holds
    changes. (Passes on 3cd90d2, where the digests were recorded.)"""
    result = await run_lf_case(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN20, "the digests of 3cd90d2 have not been recorded"
    assert digest == GOLDEN20[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_lf_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A shape added to the corpus without being recorded on 3cd90d2 fails here, and so does a
    digest whose scenario is gone. (Passes on 3cd90d2 once the table is recorded.)"""
    assert set(GOLDEN20) == set(LF_CASES)


# --------------------------------------------------------------------------- #
# (c) The peak of each send path for a message of text: a measurement, not a gate
# --------------------------------------------------------------------------- #

#: ``PYX_TEXT_TABLE=<file>`` appends a JSON line for every peak the tests below measure: the
#: path, the shape of the message, both figures (Python and SQLite at once, in
#: multiples of the largest message the send stored). They assert nothing about the numbers: the
#: parse layer's 13.9 x of a large text part is not this file's to fix.
TEXT_TABLE = os.environ.get("PYX_TEXT_TABLE")
needs_a_table = pytest.mark.skipif(
    not TEXT_TABLE, reason="a measurement, not a check: set PYX_TEXT_TABLE=<file>"
)


def multipart_text_message(
    size: int, *, sender: str = SENDER, to: str = BOB, seed: int = 1, line: str = "abc"
) -> bytes:
    """A multipart message with a large text part: a note, ``size`` bytes of text lines (``line``
    each: a part of its own, inline, the body of the message), and a small file."""
    head = (
        f"From: Olivia <{sender}>\r\nTo: {to}\r\nSubject: multipart text {seed}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <mt-{seed}@remote.example>\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B0"\r\n\r\n'
    )
    note = "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nThe notes follow.\r\n"
    big = "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    small = (
        "--B0\r\nContent-Type: image/png\r\nContent-Transfer-Encoding: base64\r\n"
        'Content-Disposition: attachment; filename="p.png"\r\n\r\n' + "QUJD" * 19 + "\r\n"
    )
    row = (line + "\r\n").encode()
    return (head + note + big).encode() + row * (size // len(row)) + (small + "--B0--\r\n").encode()


#: The shapes of the table: a message that is one text part (ASCII, and text beyond Latin-1), and
#: a multipart one with a large text part, each with lines of three characters (the parser's worst
#: shape: a line object for each five bytes) and, for ASCII, of 76 (what mail usually is).
TEXT_SHAPES: dict[str, Callable[[int, str], bytes]] = {
    "one ascii text part, lines of 3": lambda size, sender: text_message(size, sender=sender),
    "one ascii text part, lines of 76": lambda size, sender: text_message(
        size, sender=sender, line="x" * 76
    ),
    "one text part beyond latin-1, lines of 3": lambda size, sender: text_message(
        size, sender=sender, wide=True
    ),
    "multipart with a large text part, lines of 3": lambda size, sender: multipart_text_message(
        size, sender=sender
    ),
    "multipart with a large text part, lines of 76": lambda size, sender: multipart_text_message(
        size, sender=sender, line="x" * 76
    ),
}
TEXT_PATHS = ("mx", "msa", "eas_sendmail", "ews_sendonly")


async def text_send(rig: Rig, path: str, shape: str) -> Send:
    """The send of a message of ``rig.mib`` MiB of text through ``path`` (a warm-up of 300 KiB
    first)."""
    from sending.test_one_reading import (
        _compose_request,
        _create_item,
        _eas_post,
        _ews_post,
        _inbound_send,
        _smtp_send,
    )

    sender = SENDER if path == "mx" else ALICE
    make = TEXT_SHAPES[shape]
    warm, raw = make(300 * KIB, sender), make(rig.mib * MIB, sender)
    client = rig.client
    if path == "mx":
        await _inbound_send(rig.world, warm, (BOB,))
        return Send(lambda: _inbound_send(rig.world, raw, (BOB,)), len(raw))
    if path == "msa":
        await _smtp_send(rig.world, "587", warm)
        return Send(lambda: _smtp_send(rig.world, "587", raw), len(raw))
    assert client is not None
    if path == "eas_sendmail":
        await _eas_post(client, *_compose_request("SendMail", warm, rig.next_id()))
        url, body = _compose_request("SendMail", raw, rig.next_id())
        return Send(lambda: _eas_post(client, url, body), len(raw))
    await _ews_post(client, _create_item(warm, "SendOnly"))
    request = _create_item(raw, "SendOnly")
    return Send(lambda: _ews_post(client, request), len(raw))


def write_row(row: dict[str, Any]) -> None:
    if TEXT_TABLE:
        with open(TEXT_TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")


@needs_a_table
@pytest.mark.parametrize("shape", list(TEXT_SHAPES))
@pytest.mark.parametrize("path", TEXT_PATHS)
@big_body
async def test_measure_the_peak_of_a_send_path_for_a_message_of_text(
    path: str,
    shape: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
) -> None:
    """A message of 8 MiB of text through a send path, with the gates' measure (Python's memory and
    SQLite's together, phase by phase, against the largest message the send stored). Written to
    ``PYX_TEXT_TABLE``; nothing is asserted about the figure."""
    rig = await rig_for(path if path in ("eas_sendmail", "ews_sendonly") else "smtp_587", 8)
    send = await text_send(rig, path, shape)
    peak = await peak_of_send(send, rig.world)
    write_row(
        {
            "path": path,
            "shape": shape,
            "message": peak.message,
            "at_once": peak.measured.at_once,
            "multiple": round(peak.multiple, 3),
            "python": peak.measured.python,
            "sqlite": peak.measured.sqlite,
            "began": peak.measured.began[:60],
            "parses": peak.measured.parses,
        }
    )


@needs_a_table
@pytest.mark.parametrize("shape", list(TEXT_SHAPES))
async def test_measure_the_peak_of_one_data_reading_of_a_message_of_text(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reading of one message of 8 MiB at the end of DATA (``read_and_check``), alone and two
    at once (``MAX_LARGE_SENDS``, what the slots let through): the peak above the start in multiples
    of the message, the readings kept as a handler keeps them while rspamd answers."""
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())  # noqa: SLF001
    make = TEXT_SHAPES[shape]
    messages = [make(8 * MIB, SENDER) for _ in range(2)]
    envelope = Envelope()
    envelope.mail_from = SENDER
    envelope.rcpt_tos = [BOB]
    session = _smtp_session()
    rows: dict[str, float] = {}
    for count in (1, 2):
        gc.collect()
        tracemalloc.start(1)
        try:
            base = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            results = await asyncio.gather(
                *(
                    read_and_check(session, envelope, raw, DEFAULT_LIMITS, "inbound")
                    for raw in messages[:count]
                )
            )
            peak = tracemalloc.get_traced_memory()[1] - base
            held = tracemalloc.get_traced_memory()[0] - base
        finally:
            tracemalloc.stop()
        assert all(reading is not None for _refusal, reading in results)
        del results
        rows[f"x{count}"] = round(peak / len(messages[0]), 3)
        rows[f"kept_x{count}"] = round(held / len(messages[0]), 3)
    write_row({"path": "data_reading", "shape": shape, "message": len(messages[0]), **rows})
    await asyncio.to_thread(wait_for_trims)


@needs_a_table
@pytest.mark.parametrize("shape", ["ascii", "beyond latin-1"])
@big_body
async def test_measure_the_peak_of_the_webs_send_of_a_draft_with_a_large_body(
    shape: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
) -> None:
    """The web's Send of a draft whose body is as long as the page lets a body be
    (``drafts.MAX_BODY_CHARS``, 2,000,000 characters: the web cannot make a message that is one
    text part of 8 MiB), lines of three characters: what it holds at once against the largest
    message the send stored (the web writes the text and the HTML of the body: two parts)."""
    from pyexchangeserver.web.apps.mail import drafts
    from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
    from sending.test_one_reading import _web_send_now, mailbox_of

    wide = shape != "ascii"
    rig = await rig_for("web_send", 8)

    def draft(chars: int, seed: int) -> tuple[int, int, DraftData, int]:
        with session_scope(rig.world.factory) as session:
            mailbox = mailbox_of(session, ALICE)
            mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
        row = "日本語" if wide else "abc"
        markup = "<p>" + (row + "<br>") * (chars // (len(row) + 4)) + "</p>"
        data = DraftData(
            compose_id=f"{seed:032x}",
            sender="",
            to=(Person("", BOB), Person("", CAROL)),
            cc=(),
            bcc=(),
            subject="Text",
            body=drafts.clean_body(markup),
        )
        with session_scope(rig.world.factory) as session:
            saved = drafts.save_draft(
                session, mailbox_id, user_id, data, mid=None, change_number=None
            )
        assert saved.status == "ok" and saved.mid is not None
        return mailbox_id, user_id, data, saved.mid

    _web_send_now(rig.world, draft(30_000, 1))
    big = draft(drafts.MAX_BODY_CHARS, 2)
    send = Send(lambda: asyncio.to_thread(_web_send_now, rig.world, big), 0)
    peak = await peak_of_send(send, rig.world)
    write_row(
        {
            "path": "web_send",
            "shape": f"a body of 2,000,000 characters, {shape}, lines of 3",
            "message": peak.message,
            "at_once": peak.measured.at_once,
            "multiple": round(peak.multiple, 3),
            "python": peak.measured.python,
            "sqlite": peak.measured.sqlite,
            "began": peak.measured.began[:60],
            "parses": peak.measured.parses,
        }
    )
