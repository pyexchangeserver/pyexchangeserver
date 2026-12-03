"""At most two large sends are in flight at once, by whatever path they came.

Attacker: any account that can send a message with an attachment, which is every account (its own
mail, ordinary use: this is a cost of the shared send path, not a privilege).

Every send -- EAS SendMail, SmartReply and SmartForward, EWS CreateItem and SendItem, the web
compose Send, authenticated SMTP on 587, 465 and 25, and the rule engine's forwards (composed after
the delivery's commit) -- passes through ``smtp/submission.py``
(``submit``, or its two halves), which re-read and re-wrote the whole message at each step. A send
peaked at about 20 times the message in memory when this bound was written: 21 times the MIME (29
times the attachment) at 1, 2 and 4 MiB of attachment, through EAS SendMail with a Sent copy. That
was about 0.7 GiB for the 25 MiB of attachment the web takes (a 33 MiB MIME) and about 1.3 GiB for
the 64 MiB an EAS body may hold, against the ``MemoryHigh=1536M`` and ``MemoryMax=2G`` the service
runs under: three of the first at once reached the kill. The canary
``test_dos_send_attachment_memory_multiplier.py`` measured the multiplier and stayed out of the
suite until the pipeline was rewritten (a message is read once and held in few copies). It
passes now, at 8.58 times the attachment in a cold process and 6.44 after a warm-up (its bound is
10), and it is in the suite. This test is the other half of the finding: how many sends are in
flight at once.

Secure behaviour asserted: a send of at least ``submission.LARGE_SEND_BYTES`` (a named threshold,
1 MiB) takes one of ``submission.MAX_LARGE_SENDS`` (two) slots for as long as ``submit`` runs, in
the whole process, whichever path it came by; the next one waits for a slot and then completes. A
send under the threshold never waits. A single large send is answered exactly as before and leaves
no slot held. A send that is already inside a slot (a rule forward composed by the thread that
delivered the message, after its commit) runs under that slot: it would otherwise wait for the
slot it sits in. A wait ends: after
``submission.LARGE_SEND_WAIT`` seconds the send goes ahead without a slot, and the log says so (it
says as much when a send has to wait at all).

Each path takes its slot BEFORE its write
transaction, waiting if it must, and holds it through the commit; ``submit`` is what is called
INSIDE a transaction (UpdateItem's send; a rule's forward used to be one too)
and takes a slot only if one is free at once, never waiting there, where the write lock is held.
The path tests below are as they were. The tests that drive the bound with direct calls take the
slot the way the paths do: ``send_in_a_slot``.

The instrument is ``submission._prepare_for_transmission``, which ``submit`` and
``prepare_submission`` call once per send: the tests count the sends inside it, hold the ones
marked to be held, and look at which got in.

Why the sends below are in different databases. A request's transaction begins with ``BEGIN
IMMEDIATE`` (``store/database.py``) and its send runs inside it, so in ONE database only one send is
ever inside the step: four large sends at once through EAS SendMail, EWS CreateItem and SMTP
submission, and two through the web Send (its per-session limit), were each measured with one inside
at a time, the rest waiting at the write lock (``busy_timeout`` 5 s, then "database is locked"). The
bound is on the process, so these tests give every send a database of its own, where nothing else
keeps them apart. With the one database the server has, the bound does not come into play.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import aiosmtplib
import pytest
import pytest_asyncio
import trustme
from aiohttp import FormData
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from inprocess_server import Account, InProcessServer
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.msa import (
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory

SENDER = "alice@example.com"
PASSWORD = "pw"
#: No mailbox here: a message to it is queued for relay, and nothing is delivered.
REMOTE = "carol@remote.example"

#: A header that has the instrumented step hold the message until the test lets it go, and one that
#: makes the step fail.
PARK = b"X-Dos4-Park: yes"
FAIL = b"X-Dos4-Fail: yes"
#: How far into a message the step looks for the headers above and the Subject.
PEEK = 2048
#: A held send lets go by itself after this long, so a test that fails never hangs the suite.
PARK_LIMIT = 30.0
#: How long a send that has been put to wait is watched for getting in anyway.
GRACE = 0.2
#: Databases made for the direct sends: the six of the first test.
WORLDS = 6
#: The limit the plan approved: large sends in flight at once.
LIMIT = 2
#: What the threshold is checked against: a send peaks at about this many times its MIME (measured:
#: 21 at 1, 2 and 4 MiB through EAS SendMail), at most this many sends run at once (the default
#: pool's six threads and the web's four), and the service is held to ``MemoryHigh`` (1536 MiB)
#: while it uses about 200 MiB day to day.
PEAK_MULTIPLE = 21
MOST_AT_ONCE = 10
MEMORY_HIGH = 1536 * 1024 * 1024
DAY_TO_DAY = 200 * 1024 * 1024


def large() -> int:
    """The size from which a send is large (the fix's name for it, read when a test runs)."""
    return submission.LARGE_SEND_BYTES


@dataclass(frozen=True)
class World:
    """A database with some accounts' mailboxes. Sends in different worlds share no write lock,
    so they can overlap; two sends in one world cannot (module docstring)."""

    engine: Engine
    factory: sessionmaker[Session]
    mailbox_ids: dict[str, int]


def make_world(directory: Path, *addresses: str) -> World:
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_db_engine(f"sqlite+pysqlite:///{directory / 'world.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    mailbox_ids: dict[str, int] = {}
    with session_scope(factory) as session:
        for address in addresses:
            user = create_user(session, address, PASSWORD)
            assert user.mailbox is not None
            mailbox_ids[address] = user.mailbox.id
    return World(engine, factory, mailbox_ids)


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[World]]:
    made = [make_world(tmp_path_factory.mktemp(f"world{n}"), SENDER) for n in range(WORLDS)]
    yield made
    for world in made:
        world.engine.dispose()


def _raw(
    label: str, size: int, *, to: str = REMOTE, sender: str = SENDER, extra: bytes = b""
) -> bytes:
    """A complete message of exactly ``size`` bytes: CRLF throughout, a Date and a Message-ID, a
    plain-text body of 76-character lines. Nothing in it needs stamping or stripping, so ``submit``
    sends the bytes on as they are."""
    head = (
        (
            f"From: {sender}\r\nTo: {to}\r\nSubject: {label}\r\n"
            "Date: Sun, 25 Oct 2026 08:00:00 +0000\r\n"
            f"Message-ID: <{label.replace(' ', '-')}@example.com>\r\n"
            "Content-Type: text/plain; charset=us-ascii\r\n"
        ).encode("ascii")
        + (extra + b"\r\n" if extra else b"")
        + b"\r\n"
    )
    lines, rest = divmod(size - len(head), 78)
    return head + (b"x" * 76 + b"\r\n") * lines + b"x" * rest


_SUBJECT = re.compile(rb"(?im)^Subject:[ \t]*(.*?)\r?$")


def _label(raw: bytes) -> str:
    found = _SUBJECT.search(raw[:PEEK])
    return found.group(1).decode("ascii", "replace") if found else ""


class Step:
    """``submission._prepare_for_transmission``, instrumented. ``submit`` calls it once per send,
    inside whatever bound it keeps: ``inside`` is how many sends are in it now, ``peak`` the most
    there have been, ``entered`` the Subjects in the order they got in. A message with the
    :data:`PARK` header is held in it until ``release`` is set; one with :data:`FAIL` fails in it;
    any other stays ``hold`` seconds, so that sends meant to overlap do.

    The keywords of a call are passed on: a SmartReply or SmartForward gives the step the threading
    fields it writes with the wire message's own header edit (``thread=``), where it used to thread
    its message in a copy before the step."""

    def __init__(self, original: Callable[..., tuple[bytes, list[str]]]) -> None:
        self._original = original
        self._lock = threading.Lock()
        self.inside = 0
        self.peak = 0
        self.parked = 0
        self.entered: list[str] = []
        self.sizes: dict[str, int] = {}
        self.release = threading.Event()
        self.hold = 0.0

    def __call__(self, raw: bytes, sender_domain: str, **keywords: Any) -> tuple[bytes, list[str]]:
        label = _label(raw)
        with self._lock:
            self.inside += 1
            self.peak = max(self.peak, self.inside)
            self.entered.append(label)
            self.sizes[label] = len(raw)
        try:
            head = raw[:PEEK]
            if FAIL in head:
                raise RuntimeError("the step failed (a test)")
            if PARK in head:
                with self._lock:
                    self.parked += 1
                self.release.wait(timeout=PARK_LIMIT)
            elif self.hold:
                time.sleep(self.hold)
            return self._original(raw, sender_domain, **keywords)
        finally:
            with self._lock:
                self.inside -= 1


@pytest.fixture
def step(monkeypatch: pytest.MonkeyPatch) -> Iterator[Step]:
    probe = Step(submission._prepare_for_transmission)
    monkeypatch.setattr(submission, "_prepare_for_transmission", probe)
    # No wait outlasts a test that has failed by long (the tests that mean to wait set their own).
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 20.0)
    yield probe
    probe.release.set()


@pytest.fixture
def pool(step: Step) -> Iterator[ThreadPoolExecutor]:
    """The threads the direct sends run on (the server's worker threads, for these tests)."""
    executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dos4")
    yield executor
    step.release.set()  # whatever a failed test left held goes
    executor.shutdown(wait=True)


class Sent(NamedTuple):
    """What ``submit`` made of a message: its outbound row."""

    state: OutboundState
    envelope_from: str
    envelope_to: list[str]
    wire: bytes


def send(world: World, raw: bytes, *, who: str = SENDER) -> Sent:
    """``submit`` as a front end calls it, in its own transaction in ``world``, and then what a
    front end does once that has committed: composes the sends the delivery to a local recipient
    recorded (a rule's forward: it is composed outside the transaction)."""
    from pyexchangeserver.pendingsend import compose_pending_sends

    with session_scope(world.factory) as session:
        mailbox = session.get(Mailbox, world.mailbox_ids[who])
        assert mailbox is not None
        outbound = submission.submit(session, mailbox, raw, save_to_sent=False)
        sent = Sent(
            outbound.state,
            outbound.envelope_from,
            json.loads(outbound.envelope_to),
            outbound.mime_blob,
        )
    compose_pending_sends(world.factory, session)
    return sent


def send_in_a_slot(world: World, raw: bytes, *, who: str = SENDER) -> Sent:
    """``send`` the way the converted paths make theirs: the large-message slot is taken, waiting if
    it must, BEFORE the transaction opens, and held through its commit. ``submit`` itself no longer
    waits for one (it is called inside write transactions), so a test of the bound that
    needs a send which waits takes the slot as the paths do."""
    with submission.large_message_slot(len(raw)):
        return send(world, raw, who=who)


def hold(pool: ThreadPoolExecutor, worlds: list[World], count: int = LIMIT) -> list[Future[Sent]]:
    """``count`` large sends, each in a world of its own, to be held inside the step."""
    return [
        pool.submit(send, worlds[n], _raw(f"hold-{n}", large(), extra=PARK)) for n in range(count)
    ]


def wait_for(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


async def until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def is_waiting(caplog: pytest.LogCaptureFixture) -> bool:
    """Whether the log says a send is waiting for a slot (the only one that can is the one the
    test sends: the sends it holds were let in)."""
    return any("waits for a large-send slot" in record.getMessage() for record in caplog.records)


def queued(factory: sessionmaker[Session]) -> list[str]:
    """The Subjects of the messages waiting for relay in a database."""
    with session_scope(factory) as session:
        return sorted(_label(row.mime_blob) for row in session.scalars(select(OutboundMessage)))


# -- the numbers ------------------------------------------------------------------------------


def test_dos4_the_limit_is_two_large_sends() -> None:
    assert submission.MAX_LARGE_SENDS == LIMIT


def test_dos4_the_threshold_leaves_room_for_the_sends_below_it() -> None:
    """A send under the threshold is not bounded, so the threshold is as high as the sends under
    it can be, all at once, in what the service has beside its day-to-day use; and not so low
    that ordinary mail (a few KiB, photos from 100 KiB) counts as large."""
    assert submission.LARGE_SEND_BYTES >= 64 * 1024
    assert MOST_AT_ONCE * PEAK_MULTIPLE * submission.LARGE_SEND_BYTES <= MEMORY_HIGH - DAY_TO_DAY


# -- the bound, on the direct calls -----------------------------------------------------------


def test_dos4_no_more_than_two_large_sends_are_in_flight_at_once(
    step: Step, pool: ThreadPoolExecutor, worlds: list[World]
) -> None:
    """Six large sends start together, each in a database of its own: never more than two are inside
    the step, and all six complete."""
    step.hold = 0.5
    start = threading.Barrier(len(worlds))

    def go(world: World, label: str) -> Sent:
        start.wait(timeout=30)
        return send_in_a_slot(world, _raw(label, large()))

    labels = [f"large-{n}" for n in range(len(worlds))]
    futures = [pool.submit(go, world, label) for world, label in zip(worlds, labels, strict=True)]
    results = [future.result(timeout=120) for future in futures]

    assert step.peak <= LIMIT, (
        f"{step.peak} large sends were inside the send step at once ({len(worlds)} were sent "
        f"together); the limit is {LIMIT}"
    )
    assert sorted(step.entered) == labels, "every send waiting for its turn got one"
    assert [sent.state for sent in results] == [OutboundState.QUEUED] * len(worlds)


def test_dos4_a_third_large_send_waits_for_a_slot_and_then_completes(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both slots held: a third large send does not get in beside them, the log says it waits, and
    it completes once they go."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    holders = hold(pool, worlds)
    wait_for(lambda: step.parked == LIMIT, "two large sends held inside the send step")

    third = pool.submit(send_in_a_slot, worlds[2], _raw("third", large()))
    # It either gets in (the fault) or is put to wait, and the log says so: no time to guess.
    wait_for(lambda: "third" in step.entered or is_waiting(caplog), "the third send to get in")
    time.sleep(GRACE)
    assert "third" not in step.entered, (
        f"a third large send got into the send step beside two others ({step.inside} inside at "
        f"once); the limit is {LIMIT}"
    )
    assert not third.done()

    step.release.set()
    assert third.result(timeout=60).state is OutboundState.QUEUED
    assert [holder.result(timeout=60).state for holder in holders] == [OutboundState.QUEUED] * LIMIT
    assert step.peak == LIMIT, "the two held sends were inside together"
    said = [r.getMessage() for r in caplog.records if r.name == submission.logger.name]
    assert any("large-send slot" in line for line in said), (
        "a send that has to wait says so in the log: " + repr(said)
    )


def test_dos4_a_send_under_the_threshold_is_not_delayed_by_large_ones(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both slots held and a large send waiting behind them: a send one byte under the threshold
    still completes, while they are all held. The large send really waits: it takes its slot the
    way the paths do (``send_in_a_slot``), and is still waiting, outside the step, when the small
    ones are back."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    holders = hold(pool, worlds)
    wait_for(lambda: step.parked == LIMIT, "two large sends held inside the send step")
    waiting = pool.submit(send_in_a_slot, worlds[2], _raw("waiting", large()))
    # It either gets in (the fault) or is put to wait, and the log says so: no time to guess.
    wait_for(lambda: "waiting" in step.entered or is_waiting(caplog), "the large send to wait")

    small = pool.submit(send, worlds[3], _raw("small", large() - 1))
    tiny = pool.submit(send, worlds[4], _raw("tiny", 1024))
    # Well inside the 20 s a wait may last here: a send that had to wait would not be back.
    assert small.result(timeout=10).state is OutboundState.QUEUED
    assert tiny.result(timeout=10).state is OutboundState.QUEUED
    assert not step.release.is_set(), "they completed with both slots still held"
    assert "waiting" not in step.entered and not waiting.done(), (
        "the large send did not wait: it got into the send step beside the two held ones"
    )

    step.release.set()
    for future in (waiting, *holders):
        assert future.result(timeout=60).state is OutboundState.QUEUED


def test_dos4_a_single_large_send_is_answered_as_before_and_leaves_nothing_held(
    step: Step, pool: ThreadPoolExecutor, worlds: list[World]
) -> None:
    raw = _raw("alone", 2 * large())
    assert send(worlds[0], raw) == Sent(OutboundState.QUEUED, SENDER, [REMOTE], raw)
    assert step.entered == ["alone"]
    assert step.peak == 1

    # Both slots are free again: two more large sends are inside together.
    holders = hold(pool, worlds)
    wait_for(lambda: step.parked == LIMIT, "two large sends inside the step (a slot leaked)", 5)
    step.release.set()
    for holder in holders:
        assert holder.result(timeout=60).state is OutboundState.QUEUED


def test_dos4_a_send_that_fails_gives_its_slot_back(
    step: Step, pool: ThreadPoolExecutor, worlds: list[World]
) -> None:
    """As many large sends fail inside the step as there are slots; two more still fit."""
    for n in range(LIMIT):
        with pytest.raises(RuntimeError, match="the step failed"):
            send(worlds[n], _raw(f"fails-{n}", large(), extra=FAIL))

    holders = hold(pool, worlds)
    wait_for(lambda: step.parked == LIMIT, "two large sends inside the step (a slot leaked)", 5)
    step.release.set()
    for holder in holders:
        assert holder.result(timeout=60).state is OutboundState.QUEUED


def test_dos4_a_rule_forward_made_inside_a_large_send_runs_under_its_slot(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A large message delivered to a mailbox with a forward rule is forwarded by a second send,
    which the delivery's rule only records and the front end composes right after its commit (the
    rule engine used to make it inside the first ``submit``, with ``deliver``). The
    forward is made by a thread that is still inside the first send's slot, as every front end's is
    (the outer send takes its slot the way the paths do, ``send_in_a_slot``), so it runs under that
    slot and takes none of its own: with another large send holding the other slot, the keeper is
    asked once, by the outer send, and the log has no line about a send that waited or went ahead
    without a slot. (A forward that was not admitted would ask for a slot of its own, and wait
    outside any transaction: nothing would hang, but it would be a second ask.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 60.0)  # waiting for a slot would show
    bob = "bob@example.com"
    world = make_world(tmp_path / "nested", SENDER, bob)
    with session_scope(world.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=world.mailbox_ids[bob],
                rule_id=uuid4().hex,
                display_name="forward",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": [REMOTE]}]),
            )
        )
    holder = pool.submit(send, worlds[0], _raw("hold-0", large(), extra=PARK))
    wait_for(lambda: step.parked == 1, "a large send held inside the send step")
    # Every ask of the keeper from here on: the holder has its slot already.
    asked: list[int] = []
    take = submission._keeper.take
    monkeypatch.setattr(
        submission._keeper, "take", lambda size, **kw: asked.append(size) or take(size, **kw)
    )

    outer = pool.submit(send_in_a_slot, world, _raw("outer", 2 * large(), to=bob))
    sent = outer.result(timeout=20)  # a TimeoutError here: the forward waits for a slot

    assert sent.state is OutboundState.SENT and sent.envelope_to == []
    assert step.sizes["FW: outer"] >= large(), "the forward is a large send too"
    # The outer send was delivered to Bob here, so its row is only the record of the send and keeps
    # no copy of the message: its label is empty, and Bob's mailbox holds
    # the message. The forward's row is queued, and it is the forward of that message.
    assert queued(world.factory) == ["", "FW: outer"]
    with session_scope(world.factory) as session:
        held = session.scalars(
            select(Item.subject).where(Item.mailbox_id == world.mailbox_ids[bob])
        )
        assert list(held) == ["outer"]
    assert asked == [2 * large()], (
        f"the forward made inside the large send asked the keeper for a slot of its own: {asked}"
    )
    said = [r.getMessage() for r in caplog.records if r.name == submission.logger.name]
    assert not any("large-send slot" in line for line in said), (
        "the forward made inside the large send waited or went ahead without a slot: " + repr(said)
    )
    step.release.set()
    assert holder.result(timeout=60).state is OutboundState.QUEUED


def test_dos4_a_wait_is_bounded_and_the_log_says_when_it_ran_out(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With both slots held for good, a third large send waits ``LARGE_SEND_WAIT`` seconds and is
    then sent, without a slot, as it would be if nothing were bounded: it is never lost."""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 1.0)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    holders = hold(pool, worlds)
    wait_for(lambda: step.parked == LIMIT, "two large sends held inside the send step")

    started = time.monotonic()
    sent = send_in_a_slot(worlds[2], _raw("late", large()))
    waited = time.monotonic() - started

    assert waited >= submission.LARGE_SEND_WAIT, f"it waited {waited:.2f} s for a slot"
    assert sent.state is OutboundState.QUEUED
    assert "late" in step.entered and not step.release.is_set()
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == submission.logger.name and r.levelno == logging.WARNING
    ]
    assert any("large-send slot" in line for line in warnings), repr(warnings)

    step.release.set()
    for holder in holders:
        assert holder.result(timeout=60).state is OutboundState.QUEUED


# -- every path takes its turn ----------------------------------------------------------------


async def takes_its_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    label: str,
    send_it: Callable[[], Coroutine[Any, Any, object]],
) -> None:
    """Two large sends are held inside the step. The large send ``send_it`` makes through one of
    the front ends must wait for them, not get in beside them; once they are let go it completes."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    holders = hold(pool, worlds)
    await until(lambda: step.parked == LIMIT, "two large sends held inside the send step")

    attempt = asyncio.create_task(send_it())
    # It either gets in (the fault) or is put to wait, and the log says so: no time to guess, which
    # on a slow machine would let a send that got in later pass for one that waited.
    await until(
        lambda: label in step.entered or is_waiting(caplog) or attempt.done(),
        f"the send {label!r} to get in or to wait",
    )
    await asyncio.sleep(GRACE)
    assert label not in step.entered, (
        f"the large send {label!r} got into the send step beside two others ({step.inside} inside "
        f"at once); the limit is {LIMIT}"
    )
    assert not attempt.done(), f"the send {label!r} ended before the slots were free: {attempt}"

    step.release.set()
    await asyncio.wait_for(attempt, 60)
    assert label in step.entered
    for holder in holders:
        sent = await asyncio.wait_for(asyncio.wrap_future(holder), 60)
        assert sent.state is OutboundState.QUEUED
    assert step.peak <= LIMIT


@pytest.mark.parametrize("command", ["SendMail", "SmartReply", "SmartForward"])
async def test_dos4_eas_compose_commands_take_their_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    command: str,
) -> None:
    async with InProcessServer(tmp_path / "eas", [Account(SENDER, PASSWORD)]) as server:
        eas = EasClient(server.http(), username=SENDER, password=PASSWORD)
        with session_scope(server.factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            original = deliver(session, mailbox, _raw("original", 1024, sender=REMOTE, to=SENDER))
            folder_id, item_id = str(original.folder.fid), str(original.mid)
        label = f"path-eas-{command.lower()}"
        request = Element("ComposeMail", command)
        request.add(Element("ComposeMail", "ClientId", text="dos4-eas"))
        if command != "SendMail":
            source = request.add(Element("ComposeMail", "Source"))
            source.add(Element("ComposeMail", "FolderId", text=folder_id))
            source.add(Element("ComposeMail", "ItemId", text=item_id))
        request.add(Element("ComposeMail", "SaveInSentItems"))
        request.add(Element("ComposeMail", "Mime", data=_raw(label, large())))
        await takes_its_turn(step, pool, worlds, caplog, label, lambda: eas.send(command, request))
        assert queued(server.factory) == [label]


async def test_dos4_ews_createitem_takes_its_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    async with InProcessServer(tmp_path / "ews", [Account(SENDER, PASSWORD)]) as server:
        ews = EwsClient(server.http(), username=SENDER, password=PASSWORD)
        raw = _raw("path-ews-create", large())

        async def send_it() -> None:
            (message,) = await ews.create_item("SendAndSaveCopy", mime=raw)
            assert message.get("ResponseClass") == "Success"

        await takes_its_turn(step, pool, worlds, caplog, "path-ews-create", send_it)
        assert queued(server.factory) == ["path-ews-create"]


async def test_dos4_ews_senditem_takes_its_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    async with InProcessServer(tmp_path / "ews", [Account(SENDER, PASSWORD)]) as server:
        ews = EwsClient(server.http(), username=SENDER, password=PASSWORD)
        (created,) = await ews.create_item(
            "SaveOnly", mime=_raw("path-ews-send", 2 * large()), saved_folder="drafts"
        )
        item = created.find(f"{{{NS_M}}}Items/{{{NS_T}}}Message/{{{NS_T}}}ItemId")
        assert item is not None
        draft_id = item.get("Id")
        assert draft_id

        async def send_it() -> None:
            (message,) = await ews.send_item(draft_id, save_to_sent=True)
            assert message.get("ResponseClass") == "Success"

        await takes_its_turn(step, pool, worlds, caplog, "path-ews-send", send_it)
        assert queued(server.factory) == ["path-ews-send"]


@dataclass(frozen=True)
class Msa:
    world: World
    starttls_port: int  # the 587 role
    implicit_port: int  # the 465 role
    client_context: ssl.SSLContext


@pytest_asyncio.fixture
async def msa(tmp_path: Path) -> AsyncIterator[Msa]:
    world = make_world(tmp_path / "msa", SENDER)
    ca = trustme.CA()
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_context)
    client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_context)
    handler = MsaHandler(world.factory)
    loop = asyncio.get_running_loop()
    starttls = await loop.create_server(
        submission_smtp_factory(handler, server_context), host="127.0.0.1", port=0
    )
    implicit = await loop.create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_context
    )
    try:
        yield Msa(
            world,
            starttls.sockets[0].getsockname()[1],
            implicit.sockets[0].getsockname()[1],
            client_context,
        )
    finally:
        starttls.close()
        implicit.close()
        await starttls.wait_closed()
        await implicit.wait_closed()
        world.engine.dispose()


@pytest.mark.parametrize("implicit", [False, True], ids=["587", "465"])
async def test_dos4_authenticated_smtp_submission_takes_its_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    msa: Msa,
    implicit: bool,
) -> None:
    label = "path-smtp-465" if implicit else "path-smtp-587"
    raw = _raw(label, large())

    async def send_it() -> None:
        if implicit:
            client = aiosmtplib.SMTP(
                hostname="127.0.0.1",
                port=msa.implicit_port,
                use_tls=True,
                tls_context=msa.client_context,
            )
        else:
            client = aiosmtplib.SMTP(
                hostname="127.0.0.1",
                port=msa.starttls_port,
                start_tls=True,
                tls_context=msa.client_context,
            )
        async with client:
            await client.ehlo()
            await client.auth_plain(SENDER, PASSWORD)
            await client.sendmail(SENDER, [REMOTE], raw)

    await takes_its_turn(step, pool, worlds, caplog, label, send_it)
    assert queued(msa.world.factory) == [label]


async def test_dos4_web_compose_send_takes_its_turn(
    step: Step,
    pool: ThreadPoolExecutor,
    worlds: list[World],
    caplog: pytest.LogCaptureFixture,
    make_web: WebFactory,  # noqa: F811
) -> None:
    harness = await make_web()
    compose_id = "0123456789abcdef0123456789abcdef"

    async def post(path: str, data: object) -> dict[str, object]:
        token = await harness.csrf_token(harness.client)
        response = await harness.client.post(
            path, data=data, headers={"Origin": ORIGIN, "X-CSRF-Token": token}
        )
        assert response.status == 200
        return await response.json()

    def fields(**more: object) -> list[tuple[str, str]]:
        return [
            ("compose_id", compose_id),
            ("subject", "path-web"),
            ("body", "<div>hi</div>"),
            ("to", REMOTE),
            *((name, str(value)) for name, value in more.items()),
        ]

    saved = await post("/mail/compose/save", fields())
    upload = FormData()
    upload.add_field("compose_id", compose_id)
    upload.add_field("mid", str(saved["mid"]))
    upload.add_field("cn", str(saved["cn"]))
    upload.add_field(
        "file",
        bytes(range(256)) * (large() // 256),
        filename="big.bin",
        content_type="application/octet-stream",
    )
    attached = await post("/mail/compose/attach", upload)

    async def send_it() -> None:
        sent = await post("/mail/compose/send", fields(mid=saved["mid"], cn=attached["cn"]))
        assert sent["sent"]

    await takes_its_turn(step, pool, worlds, caplog, "path-web", send_it)
    assert queued(harness.factory) == ["path-web"]
