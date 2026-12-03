"""The large-send slots go back to two at once.

A message of ``HUGE_SEND_BYTES`` (16 MiB) or more was sent ALONE (an earlier rule, kept
until the peak was lowered): it waited until no other large message was inside, none got in
while it ran, and a message that waited to run alone was not overtaken. That was the price of a
send that peaked at 14 to 34 times its message (1.1 to 1.2 GiB for the 62 MiB an EAS body may
carry): two of those would pass the service's 2 GB cap. Later work brought the peak to 3.0 to
4.7 times through EAS and EWS (the harness pass of 2026-10-28: 227 MiB for 61.6 MiB through EAS
SendMail, 292 MiB for the worst of them, SmartForward), so a message of any size now takes ONE
of the ``MAX_LARGE_SENDS`` slots, and the front door lets as many huge request bodies in as
there are slots. These tests pin:

* **the keeper:** two huge messages hold the two slots at once and a third waits, with the keeper's
  one log line; a huge message and a large one are inside together, in either order; a slot that
  comes free goes to a waiter of either size (a waiting huge message holds a waiting large one off
  no longer); ``wait=False`` takes a free slot for a huge message; a huge message that waits too
  long goes ahead without a slot, as any other; a send inside a slot still passes under it; the
  handle of the web's Send holds one slot; the limits hold under load; the alone state is gone;
* **the allocator trim:** it still fires once, a second after the last of two huge messages is
  given back, in a thread of its own, and not before;
* **the front door:** it lets in as many huge request bodies as there are slots, the next waits its
  turn and gets it in order, a waiter that is cancelled gives up its place, and a turn is given back
  once; through the real transports two bodies are read together and a third is not;
* **both together:** two huge EAS SendMail requests are inside their slots at once (each waits for
  the other at a barrier inside the slot);
* **SendItem:** the drafts a request prepares together stay at one huge message's worth;
* **the arithmetic of the decision:** two sends at the worst peak measured, and the bodies
  the door lets in beside them, fit 0.75 GiB, and a third slot would not.

The slot tests use sizes, not megabytes (the keeper only reads the number). No test cancels the
allocator trim a slot's end schedules (``TRIM_DELAY``): each lets it fire, and waits for
it, so that it never reaches the next test's stand-in for ``malloc_trim``.
"""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import itertools
import logging
import random
import sys
import threading
import time
import types
from collections.abc import AsyncIterator, Iterator
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import pytest_asyncio

from inprocess_server import Account, InProcessServer
from pyexchangeserver import httpguard
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sendmail as eas_sendmail
from pyexchangeserver.ews.operations import senditem
from pyexchangeserver.httpguard import FrontDoor
from pyexchangeserver.smtp import submission
from sending.test_front_door import (  # noqa: F401  (``lab`` is the fixture)
    GRACE,
    PATIENCE,
    Lab,
    eas_send,
    ews_send,
    lab,
    queued,
    until,
)

MIB = 1024 * 1024
#: The thresholds of the slots, written out: ``test_the_sizes_and_counts`` pins the module's own.
LARGE = MIB
HUGE = 16 * MIB
#: A thread parked inside a slot lets go by itself after this long, so a failed test never hangs.
PARK_LIMIT = 30.0
#: The trim thread's name.
TRIM_THREAD = "malloc-trim"

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="malloc_trim is glibc's: Linux only"
)


# --------------------------------------------------------------------------- #
# The trim: let it fire, never cancel it
# --------------------------------------------------------------------------- #


def trim_timers() -> list[threading.Timer]:
    """The trim timers that wait or run: each is a daemon thread named ``TRIM_THREAD``."""
    return [
        t for t in threading.enumerate() if t.name == TRIM_THREAD and isinstance(t, threading.Timer)
    ]


def wait_for_trims(timeout: float = 15.0) -> None:
    """Wait until no trim timer is left: each has fired, and its trim has run or been skipped. The
    bound is far over the delay (a second at most) for a box at a load of 6 to 11 on two vCPUs: a
    timer's thread needs only a moment of CPU."""
    deadline = time.monotonic() + timeout
    while timers := trim_timers():
        assert time.monotonic() < deadline, f"{len(timers)} trim timer(s) did not fire"
        timers[0].join(0.05)


@pytest.fixture(autouse=True)
def _leave_no_trim_behind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A slot given back with none left schedules a trim ``TRIM_DELAY`` later. The tests below end
    that way all the time, so the delay is short here (the one test of the trim sets the real one),
    and every test waits for the trims before it and after it: an earlier test's trim is over
    before this one starts, and this one's before the next starts."""
    monkeypatch.setattr(submission, "TRIM_DELAY", 0.05)
    wait_for_trims()
    yield
    wait_for_trims()


class Trim(NamedTuple):
    """One call of the stand-in ``malloc_trim``: the thread that made it, its argument, when."""

    name: str
    pad: int
    when: float


def fake_glibc(monkeypatch: pytest.MonkeyPatch) -> list[Trim]:
    """Linux with a ``libc.so.6`` whose ``malloc_trim`` records each call. The list is what was
    called, in order."""
    calls: list[Trim] = []

    def malloc_trim(pad: int) -> int:
        calls.append(Trim(threading.current_thread().name, pad, time.monotonic()))
        return 1

    libc = types.SimpleNamespace(malloc_trim=malloc_trim)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda name, *args, **kwargs: libc)
    return calls


# --------------------------------------------------------------------------- #
# The keeper: who is inside, who waits, what it says
# --------------------------------------------------------------------------- #


class Said(logging.Handler):
    """What the keeper said (``submission.logger``), with a way to wait for a line."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._records: list[logging.LogRecord] = []
        self._changed = threading.Condition()

    def emit(self, record: logging.LogRecord) -> None:
        with self._changed:
            self._records.append(record)
            self._changed.notify_all()

    def lines(self, level: int | None = None) -> list[str]:
        with self._changed:
            return [r.getMessage() for r in self._records if level in (None, r.levelno)]

    def waits(self, size: int) -> list[str]:
        """The lines that say the message of ``size`` bytes (sizes differ) was put to wait."""
        return [x for x in self.lines() if x.startswith(f"a send of {size} bytes waits for")]

    def found_no_free_slot(self, size: int) -> bool:
        return any(
            x.startswith(f"a send of {size} bytes found no free large-send slot")
            for x in self.lines(logging.INFO)
        )

    def wait_for(self, text: str, timeout: float = 10.0) -> bool:
        with self._changed:
            return self._changed.wait_for(
                lambda: any(text in r.getMessage() for r in self._records), timeout
            )


class Occupant:
    """A thread asking for a slot for a message of ``size`` bytes; once inside it stays until it is
    released."""

    def __init__(self, size: int, *, wait: bool = True) -> None:
        self.size = size
        self.wait = wait
        self.entered = threading.Event()
        self.left = threading.Event()
        self.error: BaseException | None = None
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"occupant-{size}", daemon=True)

    def start(self) -> Occupant:
        self._thread.start()
        return self

    def _run(self) -> None:
        try:
            with submission.large_message_slot(self.size, wait=self.wait):
                self.entered.set()
                self._release.wait(PARK_LIMIT)
        except BaseException as error:  # noqa: BLE001 - the test reads it
            self.error = error
        finally:
            self.left.set()

    def release(self) -> None:
        self._release.set()

    def finish(self) -> None:
        self.release()
        assert self.left.wait(10), f"the occupant of {self.size} bytes did not leave"
        assert self.error is None, self.error


class Crowd:
    """The occupants of one test, the keeper they share, and what it said."""

    def __init__(self, said: Said, keeper: submission._SlotKeeper) -> None:
        self.said = said
        self.keeper = keeper
        self._crowd: list[Occupant] = []

    def occupy(self, size: int, *, wait: bool = True) -> Occupant:
        occupant = Occupant(size, wait=wait).start()
        self._crowd.append(occupant)
        return occupant

    def enter(self, size: int, *, wait: bool = True) -> Occupant:
        """A message that gets in at once (with a slot, or without one when it may not wait): not
        one that waited."""
        occupant = self.occupy(size, wait=wait)
        deadline = time.monotonic() + 10
        while not occupant.entered.is_set():
            assert not self.said.waits(size), f"the message of {size} bytes had to wait"
            assert time.monotonic() < deadline, f"the message of {size} bytes was not let in"
            time.sleep(0.002)
        assert not self.said.waits(size), f"the message of {size} bytes had to wait"
        return occupant

    def held_off(self, size: int) -> Occupant:
        """A message that is put to wait: it says so, and is not inside."""
        occupant = self.occupy(size)
        assert self.said.wait_for(f"a send of {size} bytes waits for"), (
            f"the message of {size} bytes did not wait"
        )
        assert not occupant.entered.is_set(), f"the message of {size} bytes got in"
        return occupant

    def dismiss(self) -> None:
        for occupant in self._crowd:
            occupant.release()
        for occupant in self._crowd:
            occupant.left.wait(10)


@pytest.fixture
def crowd(monkeypatch: pytest.MonkeyPatch) -> Iterator[Crowd]:
    """A keeper of its own (nothing another test left parked is in the way), with the log of what
    it says, and no wait that outlasts a failing test by long."""
    keeper = submission._SlotKeeper()
    monkeypatch.setattr(submission, "_keeper", keeper)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    said = Said()
    logger = submission.logger
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(said)
    made = Crowd(said, keeper)
    try:
        yield made
    finally:
        made.dismiss()
        logger.removeHandler(said)
        logger.setLevel(level)


def test_the_sizes_and_counts() -> None:
    """Unchanged by the item, on the numbers of the harness pass of 2026-10-28 (see the arithmetic
    below): a message is large from 1 MiB, huge from 16 MiB (the size from which the front door
    holds a request body), two slots, and a wait of 120 s, more than twice the longest reply to the
    61.6 MiB send (33 s on the harness's loaded box, 51 s for SmartReply)."""
    assert submission.LARGE_SEND_BYTES == LARGE
    assert submission.HUGE_SEND_BYTES == HUGE
    assert submission.MAX_LARGE_SENDS == 2
    assert submission.LARGE_SEND_WAIT == 120.0


def test_the_alone_state_is_gone(crowd: Crowd) -> None:
    keeper = crowd.keeper
    assert not hasattr(keeper, "_alone") and not hasattr(keeper, "_alone_waiting")
    assert "alone" not in inspect.signature(keeper.take).parameters
    assert "alone" not in inspect.signature(keeper.give_back).parameters


def test_two_huge_messages_hold_the_two_slots_at_once_and_a_third_waits(crowd: Crowd) -> None:
    first = crowd.enter(HUGE)
    second = crowd.enter(HUGE + 1)  # in beside the first: it waited for nothing
    assert crowd.keeper._held == 2
    assert crowd.said.lines() == [], "nobody waited, nothing was said"

    third = crowd.held_off(HUGE + 2)
    (line,) = crowd.said.waits(HUGE + 2)
    assert line == f"a send of {HUGE + 2} bytes waits for a large-send slot (all 2 are in use)"
    assert "alone" not in line

    first.release()
    assert third.entered.wait(5), "it takes the slot the first gave back"
    assert crowd.said.wait_for(f"a send of {HUGE + 2} bytes got a large-send slot after ")
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 2
    second.release()


@pytest.mark.parametrize(
    ("first_size", "second_size"),
    [(HUGE, LARGE), (LARGE, HUGE), (HUGE + 5, HUGE - 1)],
    ids=["huge then large", "large then huge", "huge then the biggest large"],
)
def test_a_huge_message_and_a_large_one_are_inside_together(
    crowd: Crowd, first_size: int, second_size: int
) -> None:
    crowd.enter(first_size)
    crowd.enter(second_size)
    assert crowd.keeper._held == 2
    crowd.held_off(LARGE + 3)  # both slots are taken, whichever sizes hold them


def test_a_slot_that_comes_free_goes_to_a_waiter_of_either_size(
    crowd: Crowd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both slots are held, a huge message waits and a large one waits after it. A slot comes free:
    one of them has it at once (a waiting huge message no longer keeps the large one behind it for
    every slot), and when the other slot comes free the other has it. Nobody waits for a slot that
    is free, and never more than two are inside."""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 30.0)  # (a wait that ran out would muddle)
    first = crowd.enter(LARGE)
    second = crowd.enter(LARGE + 1)
    huge = crowd.held_off(HUGE)
    late = crowd.held_off(LARGE + 7)

    first.release()
    deadline = time.monotonic() + 5
    while not (huge.entered.is_set() or late.entered.is_set()):
        assert time.monotonic() < deadline, "a slot was free and a message waited for it"
        time.sleep(0.002)
    time.sleep(0.2)  # (room for a second to get in, if the keeper let it: it must not)
    assert huge.entered.is_set() != late.entered.is_set(), "one slot, and not one message in it"
    assert crowd.keeper._held == 2

    second.release()
    assert huge.entered.wait(5) and late.entered.wait(5), "the other has the second slot"
    assert crowd.said.lines(logging.WARNING) == []


def test_wait_false_takes_a_free_slot_for_a_huge_message(crowd: Crowd) -> None:
    """A send made inside a write transaction asks for a slot without waiting: for a huge message
    one slot that is free is enough (it needed every slot to be free before)."""
    held = crowd.enter(LARGE)
    huge = crowd.enter(HUGE, wait=False)
    assert not crowd.said.found_no_free_slot(HUGE), "a slot was free: it took it"
    assert crowd.keeper._held == 2

    crowd.enter(LARGE + 2, wait=False)  # both are taken: ahead without one
    assert crowd.said.found_no_free_slot(LARGE + 2)
    assert crowd.keeper._held == 2
    huge.finish()
    held.finish()


def test_a_huge_message_gives_up_after_the_wait_like_any_other(
    crowd: Crowd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.5)
    crowd.enter(LARGE)
    crowd.enter(LARGE + 1)

    started = time.monotonic()
    with submission.large_message_slot(HUGE):
        waited = time.monotonic() - started
        assert crowd.keeper._held == 2, "it went ahead without a slot: it holds none"
    assert waited >= 0.5

    (warning,) = crowd.said.lines(logging.WARNING)
    assert warning.startswith(f"a send of {HUGE} bytes got no large-send slot in ")
    assert warning.endswith("; sending it without one")
    assert crowd.keeper._held == 2, "and it gave none back"


def test_a_thread_inside_a_huge_message_passes_through_and_holds_one_slot(crowd: Crowd) -> None:
    """A rule forward composed by the thread that delivered a huge message is part of that send: it
    takes no slot and gives none back. The huge message holds ONE slot: the other is free."""
    with submission.large_message_slot(HUGE):
        assert crowd.keeper._held == 1
        started = time.monotonic()
        for size in (LARGE + 2, HUGE, HUGE + 1):
            for wait in (True, False):
                with submission.large_message_slot(size, wait=wait):
                    pass
        assert time.monotonic() - started < 2.0, "a nested send waited"
        assert crowd.said.lines() == []
        assert crowd.keeper._held == 1

        beside = crowd.enter(LARGE + 4)  # the second slot is free
        crowd.held_off(LARGE + 5)  # and now both are held
        beside.release()


def test_the_handle_of_the_webs_send_holds_one_slot_for_a_huge_message(crowd: Crowd) -> None:
    """``LargeMessageSlot`` (taken on one thread, released on another): one slot for a huge message,
    given back once."""
    first, second, third = (submission.LargeMessageSlot() for _ in range(3))
    assert first.take(HUGE) and crowd.keeper._held == 1
    assert second.take(HUGE + 1) and crowd.keeper._held == 2
    assert not third.take(HUGE + 2, wait=False), "none is free: it goes ahead without one"
    assert crowd.said.found_no_free_slot(HUGE + 2)

    first.release()
    first.release()  # (again: a release is given once)
    assert crowd.keeper._held == 1
    second.release()
    third.release()  # (it holds nothing)
    assert crowd.keeper._held == 0


def test_the_slots_hold_their_limits_under_load(
    crowd: Crowd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many threads ask at once for slots of every size: never more than two messages inside, of
    whatever sizes, and every one of them gets through."""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 60.0)
    guard = threading.Lock()
    inside = {"now": 0, "most": 0, "huge_now": 0, "most_huge": 0}
    finished: list[int] = []

    def work(size: int) -> None:
        with submission.large_message_slot(size):
            if size >= LARGE:
                with guard:
                    inside["now"] += 1
                    inside["most"] = max(inside["most"], inside["now"])
                    if size >= HUGE:
                        inside["huge_now"] += 1
                        inside["most_huge"] = max(inside["most_huge"], inside["huge_now"])
                time.sleep(0.002)
                with guard:
                    inside["now"] -= 1
                    if size >= HUGE:
                        inside["huge_now"] -= 1
        with guard:
            finished.append(size)

    sizes = [0, LARGE - 1, LARGE, LARGE + 5, HUGE - 1, HUGE, HUGE + 9]
    rng = random.Random(11)
    threads = [
        threading.Thread(target=work, args=(rng.choice(sizes),), daemon=True) for _ in range(60)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert inside["most"] <= submission.MAX_LARGE_SENDS, inside
    assert inside["most_huge"] <= submission.MAX_LARGE_SENDS, inside
    assert len(finished) == len(threads) and not [t for t in threads if t.is_alive()]
    assert crowd.keeper._held == 0


# --------------------------------------------------------------------------- #
# The allocator trim
# --------------------------------------------------------------------------- #


@linux_only
@pytest.mark.parametrize(
    ("first_size", "second_size"),
    [(HUGE, HUGE + 1), (HUGE, LARGE)],
    ids=["two huge", "huge, large"],
)
def test_the_trim_fires_once_a_second_after_the_last_of_two_is_given_back(
    crowd: Crowd, monkeypatch: pytest.MonkeyPatch, first_size: int, second_size: int
) -> None:
    """Two messages hold both slots. The first to end leaves the other running: no trim is
    scheduled. The last to end leaves no large message in the process: ONE trim runs, at least
    ``TRIM_DELAY`` (the real second) after that slot went back, in a thread named ``malloc-trim``,
    and none before it. Nothing is cancelled: the test waits for the trim (bound 15 s)."""
    monkeypatch.setattr(submission, "TRIM_DELAY", 1.0)  # the production value
    calls = fake_glibc(monkeypatch)
    first = crowd.enter(first_size)
    second = crowd.enter(second_size)

    first.finish()
    assert trim_timers() == [], "the other message still holds its slot"
    assert calls == []

    # The bound holds under any load: the trim is scheduled after this moment, and a timer never
    # fires before its delay.
    before_the_last_goes_back = time.monotonic()
    second.finish()
    wait_for_trims()

    assert len(calls) == 1, f"one trim, of everything: {calls}"
    (trim,) = calls
    assert trim.pad == 0 and trim.name == TRIM_THREAD
    assert trim.when - before_the_last_goes_back >= submission.TRIM_DELAY, "sooner than the delay"


# --------------------------------------------------------------------------- #
# The front door
# --------------------------------------------------------------------------- #


def test_the_door_and_the_slots_count_the_same() -> None:
    """The front door reads this module's constants only through this test (it does not import the
    send pipeline): as many huge request bodies at once as there are slots, from the size at which a
    message is huge."""
    assert httpguard.HUGE_REQUESTS_AT_ONCE == submission.MAX_LARGE_SENDS == 2
    assert httpguard.HUGE_REQUEST_BYTES == submission.HUGE_SEND_BYTES == HUGE


async def test_the_door_lets_in_as_many_huge_bodies_as_there_are_slots_and_the_next_waits() -> None:
    door = FrontDoor()
    order: list[str] = []
    gate = asyncio.Event()

    async def run(name: str) -> None:
        async with door.turn(None):
            order.append(f"in:{name}")
            await gate.wait()
            order.append(f"out:{name}")

    tasks = [asyncio.create_task(run(name)) for name in "abc"]
    await asyncio.sleep(0.05)
    assert order == ["in:a", "in:b"], "two are let in, in the order they came"
    assert door.in_progress and door.holding == 2 and door.waiting == 1

    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order.index("in:c") > min(order.index("out:a"), order.index("out:b"))
    assert not door.in_progress and door.holding == 0 and door.waiting == 0


async def test_the_door_serves_waiters_in_order_and_a_cancelled_one_gives_up_its_place() -> None:
    door = FrontDoor()
    order: list[str] = []
    gate = asyncio.Event()

    async def run(name: str) -> None:
        async with door.turn(None):
            order.append(name)
            await gate.wait()

    names = ("a", "b", "middle", "last")
    a, b, middle, last = (asyncio.create_task(run(name)) for name in names)
    await asyncio.sleep(0.05)
    assert order == ["a", "b"] and door.waiting == 2
    middle.cancel()  # the one in front of "last" gives up while it waits
    await asyncio.sleep(0.05)
    assert door.waiting == 1 and order == ["a", "b"]

    gate.set()
    await asyncio.wait_for(asyncio.gather(a, b, last), 5)
    assert order == ["a", "b", "last"] and not door.in_progress
    assert middle.cancelled()


async def test_a_turn_is_given_back_once_with_others_around() -> None:
    """The early release, a second one and the end of the ``async with`` give ONE place back: the
    second and third must not free the hold of a request that took the place after the first."""
    door = FrontDoor()
    order: list[str] = []
    released = asyncio.Event()
    leave = asyncio.Event()

    async def first() -> None:
        async with door.turn(None) as turn:
            await released.wait()
            turn.body_read(1)  # the release: a place is free
            turn.body_read(1)  # again: nothing
            turn.release()  # and again: nothing, and nothing raised
            order.append("first-released")
            await leave.wait()

    async def other(name: str) -> None:
        async with door.turn(None):
            order.append(f"{name}-in")
            await leave.wait()

    tasks = [asyncio.create_task(first()), asyncio.create_task(other("second"))]
    await asyncio.sleep(0.02)  # (the door is full: the first and the second)
    tasks += [asyncio.create_task(other("third")), asyncio.create_task(other("fourth"))]
    await asyncio.sleep(0.05)
    assert door.holding == 2 and door.waiting == 2 and order == ["second-in"]

    released.set()
    await asyncio.sleep(0.2)
    # ONE place came free: the third has it, the fourth still waits though the first released three
    # times.
    assert order == ["second-in", "first-released", "third-in"], order
    assert door.holding == 2 and door.waiting == 1

    leave.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order[3:] == ["fourth-in"] and door.holding == 0 and door.waiting == 0


def test_a_new_event_loop_can_use_the_door_too() -> None:
    """The door is the process's and a process has one loop; a test run has one per test. A
    semaphore that has had to make a request wait is bound to its loop: the next loop must not find
    the door broken, nor a place held by the last."""
    door = FrontDoor()

    async def contended() -> None:
        gate = asyncio.Event()

        async def hold() -> None:
            async with door.turn(None):
                await gate.wait()

        held = [asyncio.create_task(hold()) for _ in range(2)]
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(hold())  # waits: the semaphore is now bound to this loop
        await asyncio.sleep(0.01)
        assert door.waiting == 1 and door.holding == 2
        gate.set()
        await asyncio.wait_for(asyncio.gather(*held, waiting), 5)

    asyncio.run(contended())
    asyncio.run(contended())
    assert door.holding == 0


async def test_through_the_transports_two_huge_bodies_are_read_together_and_a_third_is_not(
    lab: Lab,  # noqa: F811  (the fixture, imported above)
) -> None:
    """EAS and EWS on one app, the door at its default (two): the bodies of the first two requests
    are read while both are parked in their handlers; the third is read only after one of them has
    been answered. All three are sent."""
    rig = await lab.serve()
    lab.park = {"alice", "bob"}
    a = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked", timeout=10)
    b = lab.spawn(ews_send(rig, "bob"))
    await until(
        lambda: "bob" in lab.parked,
        "the second request to be parked: it was let in beside the first",
        timeout=10,
    )
    c = lab.spawn(eas_send(rig, "carol"))
    await until(lambda: lab.seen("signed-in:carol"), "the third request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:carol"), (
        "the third huge body was read while two were in progress: " + lab.story()
    )
    assert not (a.done() or b.done() or c.done())

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(a, b, c), PATIENCE)
    assert lab.before("answered:alice:200", "read-start:carol") or lab.before(
        "answered:bob:200", "read-start:carol"
    ), lab.story()
    assert queued(rig) == 3


# --------------------------------------------------------------------------- #
# Both together: two huge sends inside their slots at once
# --------------------------------------------------------------------------- #

OWNER = "alice@example.com"
OTHER = "bob@example.com"
REMOTE = "carol@remote.example"
PASSWORD = "pw"
#: The size from which a message is huge, large, in this test (the door and the keeper both read
#: it), and the size of the messages.
SMALL_HUGE = 60_000
SMALL_LARGE = 30_000


def _mail(*, sender: str, size: int, subject: str) -> bytes:
    """A message of at least ``size`` bytes from ``sender`` to Carol: a line of text and a file of
    random bytes."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = REMOTE
    message["Subject"] = subject
    message.set_content("The file is attached.\n")
    message.add_attachment(
        random.Random(1).randbytes(size * 3 // 4 + 100),
        maintype="application",
        subtype="octet-stream",
        filename="file.bin",
    )
    raw = message.as_bytes()
    assert len(raw) >= size
    return raw


@pytest_asyncio.fixture
async def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[InProcessServer]:
    """EAS and the store as ``__main__`` builds them, Alice and Bob, with the thresholds of the
    slots and of the door lowered to a few tens of KB, the door's turn fresh, and a wait that a
    failing test does not sit through for two minutes."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "HUGE_SEND_BYTES", SMALL_HUGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 30.0)
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())
    monkeypatch.setattr(httpguard, "HUGE_REQUEST_BYTES", SMALL_HUGE)
    monkeypatch.setattr(httpguard, "FRONT_DOOR", httpguard.FrontDoor())
    accounts = [Account(OWNER, PASSWORD), Account(OTHER, PASSWORD)]
    async with InProcessServer(tmp_path / "server", accounts) as running:
        yield running


async def test_two_huge_eas_sends_are_inside_their_slots_at_once(
    server: InProcessServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two phones send a huge message each, at once. Each, once it holds its slot, waits for the
    other at a barrier in ``prepare_submission`` (the step the slot is held for): the sends can only
    pass it if both are inside their slots together. Before the item the second request's body was
    not even read until the first was answered, and a huge message held every slot."""
    caplog.set_level(logging.INFO)
    # Both requests sign in (an argon2 check each, the first of the user's) and read their body
    # before the barrier: a second or two on the loaded box. Twenty seconds is the margin; a failure
    # costs that long.
    barrier = threading.Barrier(2, timeout=20.0)
    asked = itertools.count()
    real = eas_sendmail.prepare_submission
    held_at_the_barrier: list[int] = []

    def meeting_point(*args: Any, **kwargs: Any) -> Any:
        # (only the first two calls wait: a preparation made again inside the transaction does not)
        if next(asked) < 2:
            barrier.wait()
            held_at_the_barrier.append(submission._keeper._held)
        return real(*args, **kwargs)

    monkeypatch.setattr(eas_sendmail, "prepare_submission", meeting_point)

    async def send(address: str, device: str, subject: str) -> None:
        phone = EasClient(server.http(), username=address, password=PASSWORD, device_id=device)
        raw = _mail(sender=address, size=SMALL_HUGE + 10_000, subject=subject)
        assert await phone.send_mail(raw, client_id=subject, save_to_sent=False) is None

    outcomes = await asyncio.gather(
        send(OWNER, "phone-1", "one"), send(OTHER, "phone-2", "two"), return_exceptions=True
    )

    assert outcomes == [None, None], f"{outcomes!r}: the two sends were never inside together"
    assert held_at_the_barrier == [2, 2], "both held a slot while they met"
    said = [r.getMessage() for r in caplog.records]
    assert not any("waits for a large-send slot" in line for line in said)
    assert not any("front-door turn" in line for line in said)


# --------------------------------------------------------------------------- #
# SendItem, and the arithmetic of the decision
# --------------------------------------------------------------------------- #


def test_the_drafts_a_senditem_prepares_together_are_one_huge_messages_worth() -> None:
    """Kept at 16 MiB: the first draft of a request is always prepared, however large (it is the
    worst a request holds: 230 MiB for 61.6 MiB, measured), and the drafts after it only while all
    of them stay under one huge message's size. The value no longer means "the size from which a
    message is sent alone", and no number measured asks for another."""
    assert senditem.PREPARED_TOGETHER_BYTES == submission.HUGE_SEND_BYTES == HUGE


#: MiB above the idle process at the peak of a send of the largest message its path takes, with the
#: relay of that message (the window ends when the sink has the copy). The latest harness pass,
#: 2026-10-28, ``s2-measure-a.log``: it does not include the later memory work.
EAS_SENDMAIL = 227  # a 61.6 MiB message (3.7 times); EWS SendItem 230
EAS_SMARTFORWARD = 292  # a 61.6 MiB message (4.7 times): the worst path that comes through the door
WEB_SEND = 312  # 35 MiB of attachments, a 48 MiB MIME, at the 6.5 times measured for 25 MiB (222)
RULE_FORWARD = 271  # a 31.5 MiB message and its forward (8.6 times)
BODY = 62  # an EAS request body of the largest message, held once (EWS's: a third more, 64 at cap)
BUDGET = 768  # two of the largest sends and the relay, 0.75 GiB


def test_two_sends_at_the_worst_peak_fit_the_budget_and_a_third_would_not() -> None:
    """Why ``MAX_LARGE_SENDS`` stays two: no measured number asks for another."""
    slots = submission.MAX_LARGE_SENDS
    assert slots * max(EAS_SMARTFORWARD, WEB_SEND) <= BUDGET < (slots + 1) * EAS_SMARTFORWARD
    assert slots * EAS_SENDMAIL <= 0.6 * BUDGET  # two of the largest: 0.44 GiB of the 0.75


def test_the_bodies_the_door_lets_in_beside_two_sends_held_elsewhere_fit_the_budget() -> None:
    """The worst case of letting two bodies in: both slots are held by sends that did not come
    through the door (the web's Send and a rule's forward; SMTP, inbound and SendItem peak lower),
    and the door's bodies wait for a slot, each holding its message once. A door of one would hold
    one body less (62 MiB): that is what two cost."""
    worst = WEB_SEND + RULE_FORWARD + httpguard.HUGE_REQUESTS_AT_ONCE * BODY
    assert worst <= BUDGET, f"{worst} MiB against {BUDGET}"
