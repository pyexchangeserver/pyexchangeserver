"""The memory of a large message goes back to the system, a second after
the last large message is done.

An earlier change set ``MALLOC_MMAP_THRESHOLD_=131072`` for the service so that glibc would unmap
every freed block of 128 KiB or more. Measured with the parse layer lean, it saved 2 to 8 % of a
send's peak and left 10 MiB resident afterwards (24 to 69 MiB without it), but every large block
became an ``mmap`` of fresh pages: 15 % more CPU for a send and 40 to 75 % more time in its parses.
This change gives the memory back once instead, with glibc's ``malloc_trim(0)`` through ``ctypes``.
The first version trimmed inside ``_SlotKeeper.give_back``, as the last slot went back. It missed
what the request still held then (its prepared message and the decoded attachments, freed when it
returns: up to 45 MiB of 5 MiB blocks), and a send that gives its slot back inside a write
transaction (a rule's forward) ran the trim inside SQLite's one write lock. Now the last slot going
back schedules the trim ``TRIM_DELAY`` (a second) later, in a daemon thread named ``malloc-trim``,
never in the thread that gave the slot back. These tests pin:

* **When it is scheduled.** By the last of two large sends to end, not while the other still holds
  its slot; by a huge message (it once ran alone, and now holds one slot like
  any other: ``tests/sending/test_two_slots.py`` has the trim after two of them); never by
  a message under ``LARGE_SEND_BYTES``, by one that
  passes because its thread is already inside a slot (a rule's forward), or by one that went ahead
  without a slot. One trim at a time: a second idle moment inside the delay schedules nothing.
* **When and where it runs.** ``give_back`` returns before any trim; the trim runs once, at least
  ``TRIM_DELAY`` after the last slot went back, in a thread that is neither the giver's nor the
  event loop's (the web's Send gives its slot back on the loop, ``compose_routes._send_alone``'s
  ``finally``), and outside the keeper's lock. When the timer fires and a large message is in
  flight, nothing is trimmed, and that message's own end schedules the next trim. A slot given back
  while the trim runs gets its own (the mark is cleared before the look at the keeper, so no trim is
  lost). A slot given back inside a lock (a stand-in for the write lock) is trimmed after the lock
  is released.
* **That it cannot hurt a send.** Without glibc (a missing libc, a libc without ``malloc_trim``, a
  platform that is not Linux) it is a no-op, never an error; an error in the trim is logged at
  WARNING and is never an unhandled thread exception; a trim that cannot be scheduled (no thread to
  be had) is logged and does not fail the send.
* **That it says what it did:** one DEBUG line, with the resident size before and after and how long
  it took.
* **That it works:** in a fresh process, 64 MiB allocated and freed in blocks of 1 MiB stay resident
  under glibc's default settings, and a slot's end gives most of them back once the trim has run.

The trim is recorded through a stand-in for ``libc.so.6`` (``ctypes.CDLL`` is replaced), so that
nothing about the OS is assumed. Most tests set the delay to an hour and fire the timer by hand
(:func:`fire_now`: its own work, run in the test's thread), so that they wait for nothing and
depend on no clock; the ones that pin a thread or a time let the timer fire. No timer outlives its
test (``keeper`` cancels it, and the one a test before it left), so a late trim never reaches
another test's stand-in. The last test uses the real libc. Names the change adds are imported where
they are used, so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from pyexchangeserver.smtp import submission

MiB = 1024 * 1024
MEMTRIM_LOGGER = "pyexchangeserver.memtrim"
#: The name of the thread a trim runs in, and of the timer thread that starts it.
TRIM_THREAD = "malloc-trim"
#: A delay no test sits through: a timer that a test neither fires by hand nor lowers never fires.
NEVER = 3600.0
#: A delay short enough to wait for.
SHORT = 0.2

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="malloc_trim is glibc's: Linux only"
)


def _glibc() -> bool:
    """Whether this process runs on glibc (``confstr`` knows its version; musl does not)."""
    try:
        return bool(os.confstr("CS_GNU_LIBC_VERSION"))
    except (AttributeError, ValueError, OSError):
        return False


needs_glibc_and_proc = pytest.mark.skipif(
    not (_glibc() and Path("/proc/self/statm").exists()),
    reason="needs glibc and /proc/self/statm (the resident size)",
)


class Trim(NamedTuple):
    """One call of the stand-in ``malloc_trim``: the thread that made it (ident and name), its
    argument, and when (``time.monotonic``)."""

    thread: int
    name: str
    pad: int
    when: float


def trim_timers() -> list[threading.Timer]:
    """The trim timers that wait or run: each is a daemon thread named ``TRIM_THREAD``."""
    return [
        t for t in threading.enumerate() if t.name == TRIM_THREAD and isinstance(t, threading.Timer)
    ]


def cancel_trims() -> None:
    """Leave no trim behind: cancel the timers that wait, wait for the trims that run (one that
    runs may schedule the next, so look again until none is left)."""
    deadline = time.monotonic() + 10
    while timers := trim_timers():
        assert time.monotonic() < deadline, "a trim timer would not end"
        for timer in timers:
            timer.cancel()
            timer.join(1)
    assert not [t for t in threading.enumerate() if t.name == TRIM_THREAD]


def wait_for_trims(timeout: float = 10.0) -> None:
    """Wait until no trim timer is left: each has fired, and its trim has run or been skipped."""
    deadline = time.monotonic() + timeout
    while timers := trim_timers():
        assert time.monotonic() < deadline, f"{len(timers)} trim timer(s) did not fire"
        timers[0].join(0.05)


def fire_now() -> None:
    """Make the one scheduled timer fire now, not in an hour: its work, run in this thread."""
    timers = trim_timers()
    assert len(timers) == 1, f"one trim should be scheduled, found {len(timers)}"
    (timer,) = timers
    timer.cancel()
    timer.join(10)
    timer.function(*timer.args, **timer.kwargs)


def lower_the_delay(monkeypatch: pytest.MonkeyPatch, seconds: float = SHORT) -> None:
    """Let the timers fire by themselves, ``seconds`` after the last slot goes back."""
    monkeypatch.setattr(submission, "TRIM_DELAY", seconds, raising=False)


@pytest.fixture
def keeper(monkeypatch: pytest.MonkeyPatch) -> Iterator[submission._SlotKeeper]:
    """A keeper of its own (nothing another test left held is in the way), whose trim timer does not
    fire by itself (the delay is an hour). Nothing is left behind: a timer another test left is
    cancelled before this one starts, and one this test leaves after it ends."""
    cancel_trims()
    fresh = submission._SlotKeeper()
    monkeypatch.setattr(submission, "_keeper", fresh)
    monkeypatch.setattr(submission, "TRIM_DELAY", NEVER, raising=False)
    yield fresh
    cancel_trims()


def fake_glibc(
    monkeypatch: pytest.MonkeyPatch, *, effect: Callable[[], object] | None = None
) -> list[Trim]:
    """Linux with a ``libc.so.6`` whose ``malloc_trim`` records each call and then runs ``effect``
    (which may raise). The list is what was called, in order."""
    calls: list[Trim] = []

    def malloc_trim(pad: int) -> int:
        calls.append(
            Trim(threading.get_ident(), threading.current_thread().name, pad, time.monotonic())
        )
        if effect is not None:
            effect()
        return 1

    libc = types.SimpleNamespace(malloc_trim=malloc_trim)  # (a function takes ctypes' argtypes)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda name, *args, **kwargs: libc)
    return calls


class Holder:
    """A thread that sits in a large-message slot until it is told to leave: a send in progress."""

    def __init__(self, size: int) -> None:
        self.entered = threading.Event()
        self.leave = threading.Event()
        self.left = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(size,), daemon=True)
        self.thread.start()
        assert self.entered.wait(10), "the holder did not get its slot"

    def _run(self, size: int) -> None:
        with submission.large_message_slot(size):
            self.entered.set()
            self.leave.wait(30)
        self.left.set()

    def finish(self) -> None:
        self.leave.set()
        assert self.left.wait(10), "the holder did not leave"
        self.thread.join(10)


# --------------------------------------------------------------------------- #
# When it is scheduled
# --------------------------------------------------------------------------- #


@linux_only
def test_the_last_of_two_large_sends_to_end_schedules_the_trim(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """Two large sends hold both slots. The first to end leaves the other running: nothing is
    scheduled. The last to end leaves no large message in the process: a trim is scheduled, and when
    it fires it is one trim, of everything (``malloc_trim(0)``)."""
    calls = fake_glibc(monkeypatch)
    first = Holder(submission.LARGE_SEND_BYTES)
    second = Holder(submission.LARGE_SEND_BYTES + 1)
    assert keeper._held == 2

    first.finish()
    assert trim_timers() == [], "the other send still holds its slot"
    second.finish()
    assert len(trim_timers()) == 1, "the last one to end schedules the trim"
    assert calls == [], "and it is not made then"

    fire_now()
    assert [call.pad for call in calls] == [0], "one trim, of everything"


@linux_only
def test_the_slots_of_handles_count_the_same_way(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The web's Send holds its slot in a handle (``LargeMessageSlot``) taken on one thread and
    released on another: the same keeper, the same rule."""
    calls = fake_glibc(monkeypatch)
    first, second = submission.LargeMessageSlot(), submission.LargeMessageSlot()
    assert first.take(submission.LARGE_SEND_BYTES) and second.take(submission.LARGE_SEND_BYTES)

    first.release()
    first.release()  # (again: a release is given once)
    assert trim_timers() == []
    second.release()
    (timer,) = trim_timers()
    second.release()
    assert trim_timers() == [timer], "a release that gives nothing back schedules nothing"
    fire_now()
    assert len(calls) == 1


@linux_only
def test_a_huge_message_schedules_the_trim_when_it_ends(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    calls = fake_glibc(monkeypatch)
    with submission.large_message_slot(submission.HUGE_SEND_BYTES):
        assert keeper._held == 1
        assert trim_timers() == [], "not while it runs"
    assert len(trim_timers()) == 1
    fire_now()
    assert [call.pad for call in calls] == [0]
    assert keeper._held == 0


@linux_only
def test_a_message_under_the_large_size_never_schedules_a_trim(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    calls = fake_glibc(monkeypatch)
    for size in (0, 1, submission.LARGE_SEND_BYTES - 1):
        with submission.large_message_slot(size):
            pass
        with submission.large_message_slot(size, wait=False):
            pass
        slot = submission.LargeMessageSlot()
        assert not slot.take(size)
        slot.release()
    assert trim_timers() == [] and calls == []

    # ... and one that ends while a large one is still held schedules nothing: the large one's does
    held = submission.LargeMessageSlot()
    assert held.take(submission.LARGE_SEND_BYTES)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES - 1):
        pass
    assert trim_timers() == []
    held.release()
    fire_now()
    assert len(calls) == 1


@linux_only
def test_a_send_inside_a_slot_does_not_count_as_one(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """A rule's forward, made by a thread that is already inside a slot, takes none: its end is not
    the end of the last large message, the outer send's is."""
    calls = fake_glibc(monkeypatch)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        with submission.large_message_slot(submission.LARGE_SEND_BYTES + 5):
            assert keeper._held == 1
        assert trim_timers() == []
    assert len(trim_timers()) == 1
    fire_now()
    assert len(calls) == 1


@linux_only
def test_a_send_that_goes_ahead_without_a_slot_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """Both slots are taken, and ``wait=False`` sends without one: it gives none back, so its end is
    nothing to trim after."""
    calls = fake_glibc(monkeypatch)
    first = Holder(submission.LARGE_SEND_BYTES)
    second = Holder(submission.LARGE_SEND_BYTES)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES, wait=False):
        pass
    assert trim_timers() == []
    first.finish()
    second.finish()
    fire_now()
    assert len(calls) == 1


def test_the_delay_is_a_second() -> None:
    assert submission.TRIM_DELAY == 1.0


# --------------------------------------------------------------------------- #
# When and where it runs
# --------------------------------------------------------------------------- #


@linux_only
def test_give_back_returns_before_the_trim_which_runs_a_delay_later_in_a_thread_of_its_own(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The production delay, a real timer: when the slot has gone back no trim has run, a daemon
    thread named ``malloc-trim`` waits, and the trim it makes comes at least ``TRIM_DELAY`` after
    the slot went back, once, in a thread that is not the giver's."""
    monkeypatch.setattr(submission, "TRIM_DELAY", 1.0)  # (the production value: its own test)
    calls = fake_glibc(monkeypatch)
    seen: dict[str, Any] = {}

    def send() -> None:
        seen["giver"] = threading.get_ident()
        with submission.large_message_slot(submission.LARGE_SEND_BYTES):
            seen["left"] = time.monotonic()  # (before the slot goes back: a bound that holds)
        seen["calls_on_return"] = list(calls)
        seen["timers_on_return"] = [(t.name, t.daemon) for t in trim_timers()]

    giver = threading.Thread(target=send)
    giver.start()
    giver.join(10)

    assert seen["calls_on_return"] == [], "give_back returned after a trim"
    assert seen["timers_on_return"] == [(TRIM_THREAD, True)], "a daemon timer waits"
    wait_for_trims()
    assert len(calls) == 1, "one trim"
    (trim,) = calls
    assert trim.pad == 0
    assert trim.thread != seen["giver"], "in the giver's thread"
    assert trim.name == TRIM_THREAD
    assert trim.when - seen["left"] >= submission.TRIM_DELAY, "sooner than the delay"


@linux_only
async def test_a_slot_given_back_on_the_event_loop_is_trimmed_in_another_thread(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The web's Send takes its slot on an executor thread and gives it back in a ``finally`` on the
    event loop. The trim walks every arena and holds each for a moment: the loop must not do it."""
    lower_the_delay(monkeypatch)
    calls = fake_glibc(monkeypatch)
    loop_thread = threading.get_ident()
    slot = submission.LargeMessageSlot()
    assert slot.take(submission.LARGE_SEND_BYTES)

    slot.release()  # on the loop's thread, as ``_send_alone`` does

    deadline = time.monotonic() + 10
    while not calls:
        assert time.monotonic() < deadline, "the trim never ran"
        await asyncio.sleep(0.01)
    assert len(calls) == 1
    assert calls[0].thread != loop_thread, "the trim ran on the event loop's thread"
    assert calls[0].name == TRIM_THREAD


@linux_only
async def test_a_slot_given_back_on_an_executor_thread_is_trimmed_in_another_thread(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The sends of EAS, EWS and SMTP hold their slot on a worker thread and give it back there: the
    trim is made in neither that thread nor the loop's."""
    lower_the_delay(monkeypatch)
    calls = fake_glibc(monkeypatch)
    loop_thread = threading.get_ident()

    def send() -> int:
        with submission.large_message_slot(submission.LARGE_SEND_BYTES):
            pass
        return threading.get_ident()

    worker = await asyncio.to_thread(send)
    deadline = time.monotonic() + 10
    while not calls:
        assert time.monotonic() < deadline, "the trim never ran"
        await asyncio.sleep(0.01)
    assert len(calls) == 1
    assert calls[0].thread not in (worker, loop_thread)
    assert calls[0].name == TRIM_THREAD


@linux_only
def test_the_trim_runs_outside_the_keepers_lock(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """While the trim runs, another thread can take the keeper's lock (to ask for a slot, or to give
    one back). If the trim ran inside the lock, that thread would wait for the whole of it."""
    outcome: list[bool] = []

    def other_thread_takes_the_lock() -> None:
        def take() -> None:
            got = keeper._changed.acquire(timeout=5)
            outcome.append(got)
            if got:
                keeper._changed.release()

        thread = threading.Thread(target=take, daemon=True)
        thread.start()
        thread.join(10)

    calls = fake_glibc(monkeypatch, effect=other_thread_takes_the_lock)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    fire_now()
    assert len(calls) == 1, "the trim ran"
    assert outcome == [True], "another thread could take the keeper's lock while it ran"


@linux_only
def test_a_large_send_that_starts_inside_the_delay_and_runs_on_is_not_trimmed_under(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The last slot goes back and a trim is scheduled. A large send starts inside the delay and is
    still running when the timer fires: nothing is trimmed (its pages are in use), and nothing is
    scheduled in its place, because its own end will. When it ends, the next trim is scheduled."""
    calls = fake_glibc(monkeypatch)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    assert len(trim_timers()) == 1

    running = Holder(submission.LARGE_SEND_BYTES + 1)  # starts inside the delay ...
    fire_now()  # ... and runs when the timer fires
    assert calls == [], "the trim ran under a large send in flight"
    assert trim_timers() == [], "nothing is scheduled for it: its own end will"

    running.finish()
    assert len(trim_timers()) == 1, "its end schedules the next trim"
    fire_now()
    assert len(calls) == 1


@linux_only
def test_the_same_with_the_timer_firing_by_itself(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The case above with real timers (the production second: the send starts a few microseconds
    after the slot went back, and a loaded box may stall it): the first timer fires under the
    running send and trims nothing, the next one, scheduled by that send's end, trims once."""
    lower_the_delay(monkeypatch, 1.0)
    calls = fake_glibc(monkeypatch)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    running = Holder(submission.LARGE_SEND_BYTES + 1)

    wait_for_trims()  # the first timer has fired, and found the send in flight
    assert calls == [], "the trim ran under a large send in flight"

    running.finish()
    wait_for_trims()
    assert len(calls) == 1


@linux_only
def test_two_idle_moments_inside_one_delay_are_one_trim(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    calls = fake_glibc(monkeypatch)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    (first,) = trim_timers()

    with submission.large_message_slot(submission.LARGE_SEND_BYTES):  # idle again, inside the delay
        pass
    with submission.large_message_slot(submission.HUGE_SEND_BYTES):
        pass
    assert trim_timers() == [first], "one trim is scheduled at a time"

    fire_now()
    assert len(calls) == 1
    assert trim_timers() == []


@linux_only
def test_a_slot_given_back_while_the_trim_runs_gets_a_trim_of_its_own(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """The mark that says a trim is scheduled is cleared before the look at the keeper, not after
    the trim: a send that ends while the trim runs (after the look) finds none scheduled and
    schedules the next. Otherwise its memory would wait for the end of some later send."""
    lower_the_delay(monkeypatch)
    done: list[int] = []

    def a_send_ends_during_the_trim() -> None:
        if not done:  # (once: the second trim's own send would end in a third)
            done.append(1)
            with submission.large_message_slot(submission.LARGE_SEND_BYTES):
                pass

    calls = fake_glibc(monkeypatch, effect=a_send_ends_during_the_trim)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    wait_for_trims()
    assert len(calls) == 2, "a trim was lost"
    assert not keeper._trim_scheduled


@linux_only
def test_a_slot_given_back_inside_a_lock_is_trimmed_after_the_lock_is_released(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """A stand-in for SQLite's one write lock: a send that gives its slot back inside its write
    transaction (a rule's forward, ``complete_send``: ``wait=False``). The trim must not run in
    that critical section, where it would lengthen the lock's hold: it runs after the lock is
    released."""
    lower_the_delay(monkeypatch, 1.0)  # (the lock is held for microseconds: room for a stall)
    write_lock = threading.Lock()
    locked_during_the_trim: list[bool] = []

    def note_the_lock() -> None:
        locked_during_the_trim.append(write_lock.locked())

    calls = fake_glibc(monkeypatch, effect=note_the_lock)

    with write_lock:
        with submission.large_message_slot(submission.LARGE_SEND_BYTES, wait=False):
            pass  # its slot goes back inside the transaction
        assert calls == [], "the trim ran inside the write lock"
    released = time.monotonic()

    wait_for_trims()
    assert locked_during_the_trim == [False], "the write lock was held while the trim ran"
    assert calls[0].when >= released


# --------------------------------------------------------------------------- #
# It cannot hurt a send
# --------------------------------------------------------------------------- #


@linux_only
def test_a_missing_libc_makes_the_trim_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """musl and every other system without ``libc.so.6``: ``CDLL`` cannot open it."""
    asked: list[str] = []

    def no_libc(name: str, *args: object, **kwargs: object) -> object:
        asked.append(name)
        raise OSError(f"{name}: cannot open shared object file: No such file or directory")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", no_libc)
    caplog.set_level(logging.DEBUG)

    ran = []
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        ran.append("the send")
    fire_now()
    with submission.large_message_slot(submission.HUGE_SEND_BYTES):
        ran.append("the huge send")
    fire_now()

    assert ran == ["the send", "the huge send"]
    assert asked == ["libc.so.6", "libc.so.6"], "it looked for glibc, and found none"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert keeper._held == 0


@linux_only
def test_a_libc_without_malloc_trim_makes_the_trim_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A libc that opens but has no ``malloc_trim`` (its symbol lookup raises AttributeError)."""
    asked: list[str] = []

    def other_libc(name: str, *args: object, **kwargs: object) -> object:
        asked.append(name)
        return types.SimpleNamespace()  # no malloc_trim

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", other_libc)
    caplog.set_level(logging.DEBUG)

    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    fire_now()

    assert asked == ["libc.so.6"], "it looked for glibc"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert keeper._held == 0


def test_where_the_platform_is_not_linux_nothing_is_even_looked_for(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    """macOS and Windows (the interop suites run the server on windows-latest): no library is
    opened (on Windows a bare name is searched for in the DLL path), nothing is called. The same
    send on Linux does look for glibc: the control that makes the rest mean something."""
    opened: list[str] = []

    def no_libc(name: str, *args: object, **kwargs: object) -> object:
        opened.append(name)
        raise OSError(f"{name}: cannot open shared object file")

    monkeypatch.setattr(ctypes, "CDLL", no_libc)
    monkeypatch.setattr(sys, "platform", "linux")
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    fire_now()
    assert opened == ["libc.so.6"], "on Linux the trim looks for glibc"

    opened.clear()
    for platform in ("darwin", "win32", "freebsd14"):
        monkeypatch.setattr(sys, "platform", platform)
        with submission.large_message_slot(submission.LARGE_SEND_BYTES):
            pass
        fire_now()
        with submission.large_message_slot(submission.HUGE_SEND_BYTES):
            pass
        fire_now()
    assert opened == [], "elsewhere it looks for nothing"
    assert keeper._held == 0


@linux_only
@pytest.mark.parametrize("error", [OSError("trim failed"), RuntimeError("boom"), ValueError("x")])
def test_an_error_in_the_trim_is_logged_and_is_never_an_unhandled_thread_exception(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    lower_the_delay(monkeypatch)
    unhandled: list[object] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: unhandled.append(args))

    def fail() -> None:
        raise error

    calls = fake_glibc(monkeypatch, effect=fail)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    wait_for_trims()

    assert len(calls) == 1, "the trim was tried"
    assert unhandled == [], "the timer's thread ended in an exception"
    assert any(r.name == MEMTRIM_LOGGER and r.levelno == logging.WARNING for r in caplog.records), (
        "and the failure is logged"
    )
    assert keeper._held == 0

    # the keeper still schedules: a failed trim did not leave its mark set
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    wait_for_trims()
    assert len(calls) == 2


@linux_only
def test_a_send_that_fails_gives_its_slot_back_and_its_own_error_is_the_one_raised(
    monkeypatch: pytest.MonkeyPatch, keeper: submission._SlotKeeper
) -> None:
    calls = fake_glibc(monkeypatch)

    with (
        pytest.raises(KeyError, match="the send's own error"),
        submission.large_message_slot(submission.HUGE_SEND_BYTES),
    ):
        raise KeyError("the send's own error")

    assert keeper._held == 0, "the slot is back"
    assert len(trim_timers()) == 1, "and its end schedules the trim as any other"
    fire_now()
    assert len(calls) == 1


@linux_only
def test_a_trim_that_cannot_be_scheduled_does_not_fail_the_send(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No thread to be had (``RuntimeError: can't start new thread``): the slot is back, the send
    is not failed, the failure is logged, and the next idle moment tries again."""
    calls = fake_glibc(monkeypatch)

    def no_thread(self: threading.Timer) -> None:
        raise RuntimeError("can't start new thread")

    ran = []
    with monkeypatch.context() as patched:
        patched.setattr(threading.Timer, "start", no_thread)
        with submission.large_message_slot(submission.LARGE_SEND_BYTES):
            ran.append("the send")
    assert ran == ["the send"]
    assert keeper._held == 0, "the slot is back"
    assert trim_timers() == [] and calls == []
    assert any(
        r.name == submission.logger.name and r.levelno == logging.WARNING for r in caplog.records
    ), "and the failure is logged"

    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    assert len(trim_timers()) == 1, "the next idle moment tries again"
    fire_now()
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# It says what it did
# --------------------------------------------------------------------------- #


@linux_only
@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="no /proc/self/statm")
def test_the_trim_says_what_it_released_in_one_debug_line(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_glibc(monkeypatch)
    caplog.set_level(logging.DEBUG, logger=MEMTRIM_LOGGER)

    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    fire_now()

    ours = [r for r in caplog.records if r.name == MEMTRIM_LOGGER]
    assert [r.levelno for r in ours] == [logging.DEBUG], "one line, at DEBUG"
    text = ours[0].getMessage()
    assert re.search(r"resident [\d.]+ -> [\d.]+ MiB \(-?[\d.]+ MiB released\)", text), text
    assert re.search(r" in [\d.]+ ms", text), text


@linux_only
def test_at_the_services_log_level_the_trim_logs_nothing(
    monkeypatch: pytest.MonkeyPatch,
    keeper: submission._SlotKeeper,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The line is DEBUG: at INFO, the level the service runs at, a trim is silent (the control: the
    trim ran)."""
    calls = fake_glibc(monkeypatch)
    caplog.set_level(logging.INFO)
    with submission.large_message_slot(submission.LARGE_SEND_BYTES):
        pass
    fire_now()
    assert len(calls) == 1
    assert [r for r in caplog.records if r.name == MEMTRIM_LOGGER] == []


# --------------------------------------------------------------------------- #
# It works: a fresh process, the real libc
# --------------------------------------------------------------------------- #

_CHILD = r"""
import json, mmap, sys, threading
from pyexchangeserver.smtp import submission

MiB = 1 << 20


def resident() -> int:
    with open("/proc/self/statm", "rb") as statm:
        return int(statm.read().split()[1]) * mmap.PAGESIZE


# A freed block that glibc had mapped raises its mmap threshold to the block's size: from then on
# blocks of that size come from the heap, and the heap keeps them when they are freed. That is the
# state of the server after its first large message.
primer = bytearray(2 * MiB)
del primer
blocks = [bytearray(MiB) for _ in range(65)]
pin = blocks.pop()  # above the others: the heap's top cannot give them back by itself
allocated = resident()
del blocks
freed = resident()  # 64 MiB of free blocks, still resident
with submission.large_message_slot(submission.LARGE_SEND_BYTES):
    pass  # the slot's end schedules the trim
for thread in threading.enumerate():
    if thread.name == "malloc-trim":
        thread.join(30)  # (the production delay: a second)
trimmed = resident()
sys.stdout.write(json.dumps({"allocated": allocated, "freed": freed, "trimmed": trimmed}))
del pin
"""


@linux_only
@needs_glibc_and_proc
def test_ending_a_slot_gives_the_freed_blocks_back_to_the_system() -> None:
    """In a fresh process under glibc's default settings (no ``MALLOC_*`` variable), 64 MiB in
    blocks of 1 MiB are allocated and freed, and stay resident (the precondition: it is what the
    trim is for). Ending a large-message slot then drops the resident size by most of it, once the
    trim has run."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MALLOC_") and k != "LD_PRELOAD"}
    done = subprocess.run(
        [sys.executable, "-c", _CHILD], capture_output=True, text=True, check=False, env=env
    )
    assert done.returncode == 0, done.stderr[-2000:]
    found = json.loads(done.stdout)
    allocated, freed, trimmed = found["allocated"], found["freed"], found["trimmed"]

    assert allocated - freed < 8 * MiB, (
        "the setup failed: freeing the blocks already gave back "
        f"{(allocated - freed) / MiB:.1f} MiB"
    )
    dropped = (freed - trimmed) / MiB
    assert dropped >= 48, (
        f"ending a slot gave back {dropped:.1f} MiB of the 64 MiB that were free "
        f"(resident: {allocated / MiB:.1f} allocated, {freed / MiB:.1f} freed, "
        f"{trimmed / MiB:.1f} after the slot)"
    )
