"""No send holds a thread while it waits for a large-message slot, and a
client's message with LF line ends is handed over like a draft's.

**The wait.** A large send takes one of the two large-message slots before it prepares its message,
and may wait for one for ``LARGE_SEND_WAIT`` (120 s). Until this item the wait was made by the
thread that did the work: a worker of the default executor (six on the box, shared by EAS, EWS, the
sign-ins, inbound SMTP, the MSA and the relay) or one of the web's four DbWork threads, so that a
few large sends waiting at once stopped everything else, and a send whose commit ran on another
worker than its preparation could not give its slot back to the ones that waited. Item 2-20 made
SMTP's DATA wait on the event loop; the sends are work written as steps now
(``pyexchangeserver/slotsteps.py``): where they must have a slot they ``yield from need_slot(size)``
and whoever runs them waits for it on the loop, with the worker free and no session, transaction or
lock held, and has the rest run inside the slot. These tests pin:

* the steps themselves (``slotsteps``): nothing to wait for for a small message or a thread already
  inside a slot; the wait is made in the calling thread by ``run_blocking`` and on the loop by
  ``run_in_workers``; the rest runs on a worker, inside the slot, in the request's own context;
  a failure, a cancel, a timeout of the patience leave no waiter and no slot; a request cancelled
  while the rest runs leaves the slot to the worker;
* **every site**: EAS SendMail, SmartReply, SmartForward, EWS CreateItem (a message, a forward),
  SendItem, UpdateItem's send, CreateAttachment, DeleteAttachment, the MSA and authenticated port 25
  (``submit_as``), inbound delivery, a rule's forward that needs a slot the delivery did not take,
  the relay's composing of a stored rule send, and the web's save, upload, removal and Send: with
  both slots held and the default executor made of ONE worker, the sends wait (the keeper says so
  once for each), the worker stays free (a job through the executor runs), the loop keeps serving,
  and when a slot comes free they go through;
* no deadlock and no starvation: the halves of sends that run on different workers, many waiters, a
  send parked in its commit holding a slot, a one-worker executor;
* the bound (after ``LARGE_SEND_WAIT`` the send goes ahead without a slot) and what a cancel leaves
  (no waiter, no slot, and the send that was cancelled while it waited is not made).

**A client's LF message.** Another client than Apple's writes LF line ends. EAS SendMail and EWS
CreateItem read the client's message and then its wire copy, which is CRLF and so a message of its
own: the client's reading, 0.7 x the message of decoded photos, stood in the caller's frame (and in
CreateItem's memo) through the reading of the wire copy (3.56 to 3.59 x at 8 MiB of photos). The
callers hand the message and its reading over, as the draft path does, and the preparation
lets the reading go before the wire copy is made. The Sent copy of a CreateItem SendAndSaveCopy is
the client's message and needs that reading, so its decoded files are set aside while the wire copy
is read and put back from that reading (the same photos, one set in memory). Gated in
``test_gates.py`` (``eas_sendmail_lf``, ``ews_sendonly_lf``, ``ews_sendandsave_lf``); here,
what is alive when the wire copy is read, and the files set aside and put back.

Each test says whether it fails on 7203901. Names the item adds are used where they are needed
(never at import), so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import json
import logging
import threading
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.delivery import prepare_delivery
from pyexchangeserver.smtp import auth as auth_module
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import msa as msa_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import Attachment, InboxRule, Item, session_scope
from pyexchangeserver.web.core.app import DBWORK_KEY
from pyexchangeserver.web.core.dbwork import DbWork
from sending import test_gates as gates
from sending.test_eas import world as eas_world  # noqa: F401
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_meeting_replies import env as env  # noqa: F401
from sending.test_one_reading import (
    BOB,
    CAROL,
    DAN,
    MIB,
    Rig,
    World,
    _compose_request,
    _create_item,
    _eas_post,
    _ews_post,
    forward_rule,
    inbound_message,
    photos_message,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_one_reading import world as world  # noqa: F401
from sending.test_two_slots import Crowd, Said
from sending.test_two_slots import (
    _leave_no_trim_behind as _leave_no_trim_behind,  # noqa: F401
)
from sending.test_two_slots import crowd as crowd  # noqa: F401
from sending.test_web_uploads import (
    FAR,
    content_of,
    draft_with_photos,
    form,
    post,
    remove,
    save,
    stored,
    upload,
)
from web.conftest import make_web as make_web  # noqa: F401
from web.harness import WebFactory, WebHarness
from web.mail.helpers import Mail

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")

#: The size from which a message is large in the tests below (the real one is 1 MiB: a megabyte of
#: mail per test would be slow, and the keeper only reads the number).
SMALL_LARGE = 30_000
#: How long a test waits for something that happens by itself, on a box that runs other work.
PATIENCE = 60.0
#: The reply a message that was taken in is answered with.
ACCEPTED = "250 Message accepted for delivery"
#: The messages whose size is certainly large at the real threshold: what an occupant of a slot is
#: asked for, so that it takes one however the test has lowered the threshold.
LARGE = submission.LARGE_SEND_BYTES


@pytest.fixture(autouse=True)
def _own_reading_threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test makes its own pool of the threads the end of DATA reads on, and ends it."""
    monkeypatch.setattr(auth_module, "_readers", None, raising=False)
    yield
    pool = getattr(auth_module, "_readers", None)
    if pool is not None:
        pool.shutdown(wait=True)


# --------------------------------------------------------------------------- #
# What the tests below watch
# --------------------------------------------------------------------------- #


async def until(condition: Callable[[], bool], what: str, *, timeout: float = 20.0) -> None:
    """Wait (on the loop) until ``condition()``: something that happens within milliseconds, so
    twenty seconds on a loaded box is a failure, not a slow run."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


async def running[T](awaitable: Awaitable[T]) -> T:
    """``awaitable`` as a coroutine, which ``asyncio.create_task`` takes (the gates' sends are
    awaitables)."""
    return await awaitable


def waiting_lines(said: Said) -> list[str]:
    """The lines that say a message was put to wait for a slot."""
    return [line for line in said.lines() if "waits for a large-send slot" in line]


def workers(count: int) -> ThreadPoolExecutor:
    """The default executor of this test's loop, made of ``count`` workers (the box has six): the
    jobs of ``asyncio.to_thread`` and of the transports run on them and on nothing else."""
    pool = ThreadPoolExecutor(max_workers=count, thread_name_prefix="the-worker")
    asyncio.get_running_loop().set_default_executor(pool)
    return pool


async def a_worker_is_free(timeout: float = 5.0) -> bool:
    """Whether a job through the default executor runs: with ONE worker, whether the one is free."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), timeout) == "ran"
    except TimeoutError:
        return False


async def the_loop_keeps_serving(window: float = 0.4, limit: float = 0.25) -> float:
    """The longest the loop was kept from a 10 ms tick over ``window`` seconds."""
    worst = 0.0
    end = time.monotonic() + window
    while time.monotonic() < end:
        tick = time.monotonic()
        await asyncio.sleep(0.01)
        worst = max(worst, time.monotonic() - tick - 0.01)
    assert worst < limit, f"the loop was kept {worst:.2f} s from a 10 ms tick"
    return worst


def nobody_waits(crowd: Crowd) -> bool:  # noqa: F811
    """No coroutine is registered with the keeper, and no thread waits on its condition."""
    keeper = crowd.keeper
    with keeper._changed:  # noqa: SLF001
        return not keeper._loop_waiters  # noqa: SLF001


# --------------------------------------------------------------------------- #
# The steps (pyexchangeserver/slotsteps.py)
# --------------------------------------------------------------------------- #


def staged(
    events: list[str], size: int, *, fail: bool = False, park: threading.Event | None = None
):  # noqa: ANN201
    """Steps of two stages around a wait for a slot of ``size`` bytes. (Fails on 7203901: there are
    no steps.)"""
    from pyexchangeserver.slotsteps import need_slot

    def steps():  # noqa: ANN202
        events.append(f"A:{threading.current_thread().name}:{submission.inside_a_slot()}")
        yield from need_slot(size)
        events.append(f"B:{threading.current_thread().name}:{submission.inside_a_slot()}")
        if park is not None:
            assert park.wait(PATIENCE), "the test never let the steps go on"
        if fail:
            raise RuntimeError("stage B failed (a test)")
        yield from need_slot(size)  # (a second ask of the same request passes under its slot)
        return "done"

    return steps()


def test_a_message_under_the_large_size_and_a_thread_inside_a_slot_have_nothing_to_wait_for(
    crowd: Crowd,  # noqa: F811
) -> None:
    """``need_slot`` yields only for a large message asked for by a thread that is not inside a
    slot: steps run by ``start`` end with their result for a small message, and for a large one when
    the thread is inside a slot (a send made under another's passes). (Fails on 7203901: there is
    no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import SlotWaitError, start

    events: list[str] = []
    assert start(staged(events, LARGE - 1)) == "done"
    with submission.large_message_slot(LARGE):
        assert start(staged(events, LARGE)) == "done"
    assert crowd.keeper._held == 0  # noqa: SLF001
    with pytest.raises(SlotWaitError) as waiting:
        start(staged(events, LARGE))
    assert waiting.value.size == LARGE
    waiting.value.abandon()
    assert crowd.said.lines() == []


def test_a_caller_with_no_loop_waits_in_its_own_thread_and_the_rest_runs_inside_the_slot(
    crowd: Crowd,  # noqa: F811
) -> None:
    """``run_blocking``: the thread takes the slot itself (waiting up to the patience, as it always
    did), the rest of the steps runs in the same thread inside the slot, and the slot is given back
    when they end. (Fails on 7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import run_blocking

    held = crowd.enter(LARGE + 1)
    second = crowd.enter(LARGE + 2)
    events: list[str] = []
    out: list[str] = []
    runner = threading.Thread(
        target=lambda: out.append(run_blocking(staged(events, LARGE))), name="runner"
    )
    runner.start()
    assert crowd.said.wait_for("waits for a large-send slot")
    assert events == ["A:runner:False"], "the rest waits for the slot"
    held.release()
    runner.join(PATIENCE)
    assert out == ["done"]
    assert events == ["A:runner:False", "B:runner:True"]
    second.finish()
    assert crowd.keeper._held == 0  # noqa: SLF001


async def test_the_wait_is_made_on_the_loop_with_no_worker_held_and_the_rest_runs_on_a_worker(
    crowd: Crowd,  # noqa: F811
) -> None:
    """``run_steps`` with a default executor of ONE worker, both slots held: the steps run their
    first stage in that worker and return it; the wait is the loop's (the keeper says so once, a job
    through the executor runs, the loop is served); when a slot comes free the second stage runs on
    a worker, inside the slot, and the slot is given back when the steps end. (Fails on 7203901:
    there is no ``slotsteps``; a wait there holds the worker.)"""
    from pyexchangeserver.slotsteps import run_steps

    workers(1)
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)
    events: list[str] = []
    task = asyncio.create_task(run_steps(staged, events, LARGE))
    await until(lambda: len(waiting_lines(crowd.said)) == 1, "the steps to wait")
    assert await a_worker_is_free()
    await the_loop_keeps_serving()
    assert not task.done() and events == ["A:the-worker_0:False"]
    first.release()
    assert await asyncio.wait_for(task, PATIENCE) == "done"
    assert events[1] == "B:the-worker_0:True", events
    second.finish()
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001
    assert crowd.said.lines(logging.WARNING) == []


async def test_both_stages_run_in_the_context_of_the_request(
    crowd: Crowd,  # noqa: F811
) -> None:
    """A context variable set in the first stage is the one the second stage sees, and a token made
    in the first resets in the second (``folder_lookup_context`` is such a pair: set around a
    handler, reset when it ends). (Fails on 7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import need_slot, run_steps

    variable: contextvars.ContextVar[str] = contextvars.ContextVar("request", default="none")
    seen: list[str] = []
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)

    def steps():  # noqa: ANN202
        token = variable.set("mine")
        try:
            yield from need_slot(LARGE)
            seen.append(variable.get())
        finally:
            variable.reset(token)
        return "ok"

    task = asyncio.create_task(run_steps(steps))
    await until(lambda: len(waiting_lines(crowd.said)) == 1, "the steps to wait")
    first.release()
    assert await asyncio.wait_for(task, PATIENCE) == "ok"
    assert seen == ["mine"] and variable.get() == "none"
    second.finish()


async def test_a_failure_of_the_rest_is_raised_and_gives_the_slot_back(
    crowd: Crowd,  # noqa: F811
) -> None:
    """The second stage fails: the request gets the error, and the slot is back. (Fails on 7203901:
    there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import run_steps

    events: list[str] = []
    with pytest.raises(RuntimeError, match="stage B failed"):
        await asyncio.wait_for(run_steps(staged, events, LARGE, fail=True), PATIENCE)
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


async def test_a_request_cancelled_while_it_waits_leaves_no_waiter_and_no_slot_and_closes_its_steps(
    crowd: Crowd,  # noqa: F811
) -> None:
    """Cancelled in the wait: the keeper keeps no waiter, no slot is taken or left, and the steps
    that never went on are closed (what they hold is let go of: their ``finally`` runs). (Fails on
    7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import need_slot, run_steps

    closed: list[str] = []
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)

    def steps():  # noqa: ANN202
        try:
            yield from need_slot(LARGE)
            return "went on"
        finally:
            closed.append("closed")

    task = asyncio.create_task(run_steps(steps))
    await until(lambda: len(waiting_lines(crowd.said)) == 1, "the steps to wait")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await until(lambda: closed == ["closed"], "the steps to be closed")
    assert nobody_waits(crowd) and crowd.keeper._held == 2  # noqa: SLF001
    first.finish()
    second.finish()
    assert crowd.keeper._held == 0  # noqa: SLF001
    assert crowd.said.lines(logging.WARNING) == []


async def test_a_request_cancelled_while_the_rest_runs_leaves_the_slot_to_the_worker(
    crowd: Crowd,  # noqa: F811
) -> None:
    """Cancelled while the second stage runs: the worker cannot be stopped, so the slot stays
    taken until the steps end, and is given back by the worker then (not by the request, which has
    gone). (Fails on 7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import run_steps

    events: list[str] = []
    park = threading.Event()
    task = asyncio.create_task(run_steps(staged, events, LARGE, park=park))
    try:
        await until(lambda: any(e.startswith("B:") for e in events), "the second stage to begin")
        assert crowd.keeper._held == 1  # noqa: SLF001
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        assert crowd.keeper._held == 1, "the slot went with the request, past the worker"  # noqa: SLF001
    finally:
        park.set()
    await until(lambda: crowd.keeper._held == 0, "the worker to give the slot back")  # noqa: SLF001


async def test_a_request_cancelled_before_a_worker_took_its_first_stage_leaves_nothing(
    crowd: Crowd,  # noqa: F811
) -> None:
    """The only worker is busy, the request is cancelled while its first stage queues: the stage
    never runs and nothing was taken. (Fails on 7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import run_steps

    pool = workers(1)
    busy = threading.Event()
    pool.submit(busy.wait, PATIENCE)
    events: list[str] = []
    task = asyncio.create_task(run_steps(staged, events, LARGE))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    busy.set()
    assert await a_worker_is_free()
    assert events == [] and crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


async def test_after_the_patience_the_steps_go_on_without_a_slot_and_give_none_back(
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound: a wait longer than ``LARGE_SEND_WAIT`` is over, the steps go on without a slot
    (delayed, never refused), the keeper warns once by size, and what the two that held the slots
    hold is untouched. (Fails on 7203901: there is no ``slotsteps``.)"""
    from pyexchangeserver.slotsteps import run_steps

    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.4)
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)
    events: list[str] = []
    began = time.monotonic()
    assert await asyncio.wait_for(run_steps(staged, events, LARGE), PATIENCE) == "done"
    assert time.monotonic() - began >= 0.4
    (warning,) = crowd.said.lines(logging.WARNING)
    assert warning.startswith(f"a send of {LARGE} bytes got no large-send slot in ")
    assert warning.endswith("; sending it without one")
    assert events[1].startswith("B:") and events[1].endswith(":True"), "inside, as all go ahead"
    assert crowd.keeper._held == 2, "it gave back no slot it did not hold"  # noqa: SLF001
    first.finish()
    second.finish()


async def test_a_coroutine_waits_for_a_slot_even_where_the_loops_thread_counts_as_inside_one(
    crowd: Crowd,  # noqa: F811
) -> None:
    """``LargeMessageSlot.take_on_the_loop`` does not ask whether the calling thread is inside a
    slot (a rule's forward under its delivery's must not wait for it; a coroutine is no such
    send): a test that enters ``large_message_slot`` on the loop's own thread, as the older tests
    do to hold a slot, is waited for all the same. (Fails on 7203901: it answers at once.)"""
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)
    handle = submission.LargeMessageSlot()
    with submission.large_message_slot(LARGE):  # (the loop's thread is inside a slot now)
        assert submission.inside_a_slot()
        task = asyncio.create_task(handle.take_on_the_loop(LARGE))
        await asyncio.sleep(0.1)
        assert not task.done(), "it did not wait"
        first.release()
        assert await asyncio.wait_for(task, PATIENCE) is True
    assert handle.taken
    handle.release()
    second.finish()


def test_a_handle_says_whether_it_has_taken_its_slot(crowd: Crowd) -> None:  # noqa: F811
    """``LargeMessageSlot.taken``: False for a handle that has not asked and for one that asked for
    a small message; True once it asked for a large one, whether it holds the slot or went ahead
    without. (Fails on 7203901: there is no ``taken``.)"""
    handle = submission.LargeMessageSlot()
    assert handle.taken is False
    assert handle.take(LARGE - 1) is False and handle.taken is False
    assert handle.take(LARGE) is True and handle.taken is True
    handle.release()


# --------------------------------------------------------------------------- #
# Every site: a large send waits for its slot without a thread
# --------------------------------------------------------------------------- #

#: The sends that are requests to EAS or EWS, by the name of the path that makes them (the maker of
#: ``test_one_reading`` / ``test_gates``). Between them they reach the sites of
#: EAS (SendMail, SmartReply, SmartForward: sendmail.py's compute step), EWS CreateItem (its load
#: and compute steps: a message, and a ForwardItem, which loads the message it answers), SendItem
#: (its load step) and UpdateItem's sending dispositions (``sending._send_between_transactions``).
HTTP_WAITS = (
    "eas_sendmail",
    "eas_smartreply",
    "eas_smartforward",
    "ews_sendonly",
    "ews_sendandsave",
    "ews_senditem",
    "ews_update_sendonly",
    "ews_forward_sendonly",
)


@pytest.mark.parametrize("path", HTTP_WAITS)
@big_body
async def test_a_large_send_waits_for_its_slot_without_occupying_a_worker(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both slots are held, the default executor has ONE worker, and three large sends are made
    through the real servers: each waits (the keeper says so once for each), a job through the
    executor runs while they do (the worker is not theirs), the loop is served, and when the slots
    come free all three are answered and nothing is left behind. (Fails on 7203901: the first send
    holds the worker for as long as it waits, and the others queue behind it.)"""
    rig = await rig_for(path, 1)
    # (a SmartForward's maker warms up under a ClientId of its own: a second call would repeat it)
    count = 1 if path == "eas_smartforward" else 3
    sends = [await gates.GATED[path](rig) for _ in range(count)]
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)  # (after the warm-ups)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    workers(1)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    tasks = [asyncio.create_task(running(send.run())) for send in sends]
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "a send to wait", timeout=10)
        assert await a_worker_is_free(), (
            "a send that waits for a slot holds a worker of the executor"
        )
        await until(
            lambda: len(waiting_lines(crowd.said)) == count, "every send to wait", timeout=10
        )
        await the_loop_keeps_serving()
        assert not any(task.done() for task in tasks)
        assert crowd.keeper._held == 2  # noqa: SLF001
        first.release()
        second.release()
        await asyncio.wait_for(asyncio.gather(*tasks), PATIENCE)
    finally:
        for task in tasks:
            task.cancel()
    first.finish()
    second.finish()
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001
    assert any("got a large-send slot after" in line for line in crowd.said.lines())


def message_for(seed: int) -> bytes:
    """A message of 60 KB of photos to Bob, from outside."""
    return inbound_message(60_000, seed=seed)


@pytest.mark.parametrize("door_name", ["msa", "mx_auth", "mx"])
@big_body
async def test_a_submission_or_delivery_waits_for_its_own_slot_without_occupying_a_worker(
    door_name: str,
    world: World,  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MSA and authenticated port 25 (``submit_as``), and port 25 from outside (the delivery):
    the reading at the end of DATA is not what waits here (that is the slot test's): the
    threshold is the real one while the message is read and is lowered once it has been, so the
    wait is the one of the submission or the delivery, after the reading, the DNS and the stamps.
    With both slots held and one worker, it waits on the loop (the worker runs a job), and goes
    through when a slot comes free.
    (Fails on 7203901: the submission and the delivery hold the worker while they wait.)"""
    from sending.test_data_slot import Door

    door = Door(world, door_name)

    def lowering(real: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def read(*args: Any, **kwargs: Any) -> Any:
            result = await real(*args, **kwargs)
            monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
            return result

        return read

    monkeypatch.setattr(msa_module, "read_and_check", lowering(msa_module.read_and_check))
    monkeypatch.setattr(inbound_module, "read_and_check", lowering(inbound_module.read_and_check))
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    envelope, session = await door.open(message_for(5))
    workers(1)
    first, second = crowd.enter(LARGE + 1), crowd.enter(LARGE + 2)
    task = asyncio.create_task(door.data(envelope, session))
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the message to wait", timeout=10)
        assert await a_worker_is_free(), "the message holds a worker of the executor while it waits"
        await the_loop_keeps_serving()
        assert not task.done()
        first.release()
        assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
    finally:
        task.cancel()
    second.finish()
    first.finish()
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


def queued_to(world: World, address: str) -> int:
    """How many outbound messages are addressed to ``address``."""
    from sqlalchemy import select

    from pyexchangeserver.store import OutboundMessage, session_scope

    with session_scope(world.factory) as session:
        return sum(
            address in (row.envelope_to or "") for row in session.scalars(select(OutboundMessage))
        )


@big_body
async def test_a_rules_forward_that_needs_a_slot_its_delivery_did_not_take_waits_on_the_loop(
    world: World,  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message of 60 KB is small where the threshold is 70 KB, and the inline forward a rule makes
    of it is a third longer (80 KB): the delivery takes no slot and the forward needs one, which it
    waits for after the delivery's commit (``pendingsend``). Both slots held and one worker: it
    waits on the loop, the worker is free, and when a slot comes free the forward is composed and
    queued. (Fails on 7203901: the composing holds the worker while it waits.)"""
    from sending.test_data_slot import Door

    forward_rule(world, BOB, action="forward", to=DAN)
    door = Door(world, "mx")
    envelope, session = await door.open(message_for(6))
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 70_000)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    workers(1)
    first, second = crowd.enter(70_001), crowd.enter(70_002)
    task = asyncio.create_task(door.data(envelope, session))
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the forward to wait", timeout=10)
        assert await a_worker_is_free(), "the forward holds a worker of the executor while it waits"
        assert not task.done() and queued_to(world, DAN) == 0
        first.release()
        assert await asyncio.wait_for(task, PATIENCE) == ACCEPTED
    finally:
        task.cancel()
    first.finish()
    second.finish()
    assert queued_to(world, DAN) == 1
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@big_body
async def test_the_relay_composes_a_stored_rule_send_after_a_wait_on_the_loop(
    tmp_path,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule send nobody composed (a stopped server) is composed by the relay from the stored
    message, which needs a slot if it is large: the relay's pass waits for it on the loop (a worker
    is free meanwhile), and the row is filled when a slot comes free. (Fails on 7203901: the relay's
    worker waits.)"""
    from pyexchangeserver.pendingsend import compose_stored_send_steps
    from pyexchangeserver.slotsteps import run_steps
    from sending.test_rule_sends import (
        REMOTE,
        add_rule,
        deliver_without_composing,
        make_due,
        make_world,
        rows,
        with_attachment,
    )

    world = make_world(tmp_path / "relay")
    try:
        add_rule(world, [{"forward": [REMOTE]}])
        deliver_without_composing(world, with_attachment(60_000))
        make_due(world)
        (row,) = rows(world)
        assert row.state == "composing"
        monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
        monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
        workers(1)
        first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
        task = asyncio.create_task(
            run_steps(compose_stored_send_steps, world.factory, world.read_factory, row.id)
        )
        try:
            await until(lambda: bool(waiting_lines(crowd.said)), "the relay to wait", timeout=10)
            assert await a_worker_is_free(), "the relay's composing holds a worker while it waits"
            assert not task.done()
            first.release()
            assert await asyncio.wait_for(task, PATIENCE) is True
        finally:
            task.cancel()
        first.finish()
        second.finish()
        (done,) = rows(world)
        assert done.state == "queued"
        assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001
    finally:
        world.dispose()


# --------------------------------------------------------------------------- #
# No deadlock and no starvation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", ["eas_sendmail", "ews_sendonly", "ews_update_sendonly"])
@big_body
async def test_no_deadlock_when_the_halves_of_the_sends_that_hold_the_slots_run_on_other_workers(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two sends hold the slots: each took its slot on one worker (its preparation) and gives it
    back on another (its commit): handles handed from thread to thread. The default executor has TWO
    workers and six large sends wait. If a wait took a worker, two of the sends would hold both and
    the commits that give the slots back could never run until the patience ran out (5 s here, 120 s
    in production). Now they run at once and every send goes through. (Fails on 7203901: the waits
    hold both workers and the releases queue behind them.)"""
    rig = await rig_for(path, 1)
    sends = [await gates.GATED[path](rig) for _ in range(6)]
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    workers(2)
    handles = [submission.LargeMessageSlot(), submission.LargeMessageSlot()]
    for size, handle in zip((SMALL_LARGE + 1, SMALL_LARGE + 2), handles, strict=True):
        assert await asyncio.to_thread(handle.take, size), "the preparation took its slot"
    tasks = [asyncio.create_task(running(send.run())) for send in sends]
    try:
        await until(
            lambda: len(waiting_lines(crowd.said)) == 6, "all six sends to wait", timeout=15
        )
        assert not any(task.done() for task in tasks)
        began = time.monotonic()
        await asyncio.wait_for(
            asyncio.gather(*(asyncio.to_thread(handle.release) for handle in handles)), 4
        )
        assert time.monotonic() - began < 2.0, "the commits waited for a worker"
        await asyncio.wait_for(asyncio.gather(*tasks), PATIENCE)
    finally:
        for handle in handles:
            handle.release()
        for task in tasks:
            task.cancel()
    assert crowd.said.lines(logging.WARNING) == [], "somebody ran out of patience"
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@big_body
async def test_many_waiting_sends_leave_the_loop_free_and_never_more_than_the_slots_prepare(
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty-four large SendMails wait while both slots are held: the loop answers at once, a small
    send through the same server is answered, a job through the executor runs; then the slots are
    given back and all twenty-four go through, never more than ``MAX_LARGE_SENDS`` of them preparing
    at once. (Fails on 7203901: only as many as there are workers wait, the rest queue behind them,
    and the small send is not answered while they do.)"""
    rig = await rig_for("eas_sendmail", 1)
    client = rig.client
    assert client is not None
    requests = [
        _compose_request(
            "SendMail", photos_message(45_000, photos=1, to=CAROL, seed=100 + n), f"many-{n}"
        )
        for n in range(24)
    ]
    small = _compose_request("SendMail", photos_message(12_000, photos=1, seed=999), "small-1")
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    inside = {"now": 0, "most": 0}
    guard = threading.Lock()
    real = submission._prepare_for_transmission  # noqa: SLF001

    def counted(*args: Any, **kwargs: Any) -> Any:
        with guard:
            inside["now"] += 1
            inside["most"] = max(inside["most"], inside["now"])
        try:
            time.sleep(0.01)
            return real(*args, **kwargs)
        finally:
            with guard:
                inside["now"] -= 1

    monkeypatch.setattr(submission, "_prepare_for_transmission", counted)
    workers(2)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    tasks: list[asyncio.Task[None]] = []
    try:
        for number, (url, body) in enumerate(requests, 1):
            # (one after the other: the sign-in checks of a flood past ``SIGNIN_THREADS`` in flight
            # are answered 503 at once, and the twenty-four are twenty-four sends that waited, not
            # twenty-four sign-ins at the same moment; each is on its wait when the next comes)
            tasks.append(asyncio.create_task(_eas_post(client, url, body)))
            await until(
                lambda number=number: len(waiting_lines(crowd.said)) == number,
                f"{number} to wait",
                timeout=30,
            )
        await the_loop_keeps_serving()
        assert await a_worker_is_free()
        await asyncio.wait_for(_eas_post(client, *small), 20)
        assert not any(task.done() for task in tasks)
        first.release()
        second.release()
        await asyncio.wait_for(asyncio.gather(*tasks), 5 * PATIENCE)
    finally:
        for task in tasks:
            task.cancel()
    assert inside["most"] <= submission.MAX_LARGE_SENDS, inside
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@big_body
async def test_a_send_parked_in_its_commit_holds_its_slot_and_the_others_wait_on_the_loop(
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one slot, an EAS send is parked inside its commit (it holds the slot, a worker and the
    write lock); three large sends wait on the loop for the slot: no worker is theirs (the second of
    the two workers runs a job), none begins its work beside the first's commit; when the first
    commit goes on all four are answered. (Fails on 7203901: the waits hold the second worker.)"""
    from pyexchangeserver.eas.commands import sendmail

    rig = await rig_for("eas_sendmail", 1)
    sends = [await gates.GATED["eas_sendmail"](rig) for _ in range(4)]
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    committing, resume = threading.Event(), threading.Event()
    real_commit = sendmail.commit_submission
    entered: list[int] = []
    real_prepare = submission._prepare_for_transmission  # noqa: SLF001

    def noting(*args: Any, **kwargs: Any) -> Any:
        entered.append(1)
        return real_prepare(*args, **kwargs)

    def parked(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(PATIENCE), "the test never let the commit go"
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", noting)
    monkeypatch.setattr(sendmail, "commit_submission", parked)
    workers(2)
    tasks = [asyncio.create_task(running(sends[0].run()))]
    try:
        await until(committing.is_set, "the first send to be in its commit", timeout=20)
        monkeypatch.setattr(sendmail, "commit_submission", real_commit)
        tasks += [asyncio.create_task(running(send.run())) for send in sends[1:]]
        await until(lambda: len(waiting_lines(crowd.said)) == 3, "three sends to wait", timeout=20)
        assert await a_worker_is_free(), "a waiting send holds the second worker"
        assert len(entered) == 1, "a send began its work beside the first's commit"
    finally:
        resume.set()
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), PATIENCE)
    finally:
        for task in tasks:
            task.cancel()
    assert len(entered) == 4
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


# --------------------------------------------------------------------------- #
# The bound, and what a cancel leaves
# --------------------------------------------------------------------------- #


def outbound_count(world: World) -> int:
    from sqlalchemy import func, select

    from pyexchangeserver.store import OutboundMessage, session_scope

    with session_scope(world.factory) as session:
        return int(session.scalar(select(func.count()).select_from(OutboundMessage)) or 0)


@pytest.mark.parametrize(
    "path", ["eas_sendmail", "ews_sendonly", "ews_senditem", "ews_update_sendonly"]
)
@big_body
async def test_after_the_patience_a_large_send_goes_ahead_without_a_slot(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound stays: a send that waits longer than ``LARGE_SEND_WAIT`` goes ahead without a slot
    (delayed, never refused or lost), the keeper warns once by size with the words it always used,
    and it gives back no slot it did not hold (the two that hold them are still in). (Passes on
    7203901: the bound is what it was, and this is the guard of the change.)"""
    rig = await rig_for(path, 1)
    send = await gates.GATED[path](rig)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.5)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    began = time.monotonic()
    await asyncio.wait_for(send.run(), PATIENCE)
    assert time.monotonic() - began >= 0.5
    warnings = crowd.said.lines(logging.WARNING)
    assert len(warnings) == 1 and warnings[0].endswith("; sending it without one"), warnings
    assert "got no large-send slot in" in warnings[0]
    assert crowd.keeper._held == 2, "it gave back a slot it did not hold"  # noqa: SLF001
    first.finish()
    second.finish()


@pytest.mark.parametrize("path", ["eas_sendmail", "ews_sendonly"])
@big_body
async def test_a_request_whose_client_leaves_while_it_waits_leaves_no_waiter_and_is_not_made(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client of a waiting send goes away (the test server cancels the handler, as the
    ``run_app`` of a deployment with handler cancellation does): the waiter is gone from the keeper,
    no slot is taken or left, and when the slots come free the send that was cancelled is not made
    (it used to wait on in a worker and be made after its client had given up). (Fails on 7203901:
    the worker that waited makes the send.)"""
    rig = await rig_for(path, 1)
    sends = [await gates.GATED[path](rig) for _ in range(2)]
    before = outbound_count(rig.world)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    gone = asyncio.create_task(running(sends[0].run()))
    await until(lambda: len(waiting_lines(crowd.said)) == 1, "the send to wait", timeout=10)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    await until(lambda: nobody_waits(crowd), "the server to forget the waiter", timeout=10)
    assert crowd.keeper._held == 2  # noqa: SLF001
    first.release()
    second.release()
    first.finish()
    second.finish()
    await asyncio.sleep(1.0)  # (a send that was still waiting would have been made by now)
    assert outbound_count(rig.world) == before, "the send of the client that left was made"
    await asyncio.wait_for(sends[1].run(), PATIENCE)  # (and the next one goes through)
    assert outbound_count(rig.world) == before + 1
    assert crowd.keeper._held == 0  # noqa: SLF001


# --------------------------------------------------------------------------- #
# The sites the paths above do not reach: attachments, meeting replies, the Forwardees form
# --------------------------------------------------------------------------- #


@big_body
async def test_a_request_that_changes_the_files_of_a_large_draft_waits_without_a_worker(
    tmp_path,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EWS CreateAttachment and DeleteAttachment (their load steps): two requests on two drafts of
    80 KB, with both slots held and one worker. Both wait on the loop (the worker runs a job, the
    loop is served), neither has begun a write transaction, and when a slot comes free they are
    answered. (Fails on 7203901: the first holds the worker for as long as it waits.)"""
    from sending.test_ews_attachments import blob_of, codes, file_xml, playing

    async with playing(tmp_path, monkeypatch) as rig:
        adding_to, removing_from = rig.photos(3, 20_000, seed=31), rig.photos(3, 20_000, seed=32)
        monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
        monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
        workers(1)
        first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
        adding = asyncio.create_task(rig.create(adding_to, file_xml("a.bin", blob_of("a", 10_000))))
        removing = asyncio.create_task(rig.delete(removing_from.file(0)))
        tasks = [adding, removing]
        try:
            await until(lambda: bool(waiting_lines(crowd.said)), "a request to wait", timeout=10)
            assert await a_worker_is_free(), "a request that waits holds a worker"
            await until(lambda: len(waiting_lines(crowd.said)) == 2, "both to wait", timeout=10)
            await the_loop_keeps_serving()
            assert not any(task.done() for task in tasks)
            first.release()
            second.release()
            answers = await asyncio.wait_for(asyncio.gather(*tasks), PATIENCE)
        finally:
            for task in tasks:
                task.cancel()
        assert [codes(answer) for answer in answers] == [["NoError"], ["NoError"]]
    first.finish()
    second.finish()
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@pytest.mark.parametrize("via", ["eas", "ews"])
@big_body
async def test_a_large_meeting_reply_waits_for_its_slot_without_occupying_a_worker(
    via: str,
    env,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The REPLY of an answer to a meeting, with a comment of 40 000 characters: EAS MeetingResponse
    (its compute step) and EWS CreateItem's answer. Both slots held, one worker: it waits on the
    loop, and is answered when a slot comes free. (Fails on 7203901: the wait holds the worker.)"""
    from sending.test_meeting_replies import _answer, _invite, _long

    item = _invite(env)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    workers(1)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(_answer(env, via, item, _long(40_000)))
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the reply to wait", timeout=10)
        assert await a_worker_is_free(), "the reply holds a worker while it waits"
        await the_loop_keeps_serving()
        assert not task.done()
        first.release()
        assert await asyncio.wait_for(task, PATIENCE) == "ok"
    finally:
        task.cancel()
    first.finish()
    second.finish()
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@big_body
async def test_a_forwardees_comment_waits_for_its_slot_without_occupying_a_worker(
    eas_world,  # noqa: ANN001, F811
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EAS SmartForward in the Forwardees form with a comment of 40 000 characters (its compute
    step, sized by the Body): both slots held, one worker. (Fails on 7203901: the wait holds the
    worker.)"""
    from sending.test_forwardees_phases import PROSE, an_appointment, forward, repeat

    appointment = await an_appointment(eas_world)
    comment = repeat(PROSE, 40_000)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    workers(1)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(forward(appointment, comment))
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the form to wait", timeout=10)
        assert await a_worker_is_free(), "the form holds a worker while it waits"
        await the_loop_keeps_serving()
        assert not task.done()
        first.release()
        assert await asyncio.wait_for(task, PATIENCE) is None
    finally:
        task.cancel()
    first.finish()
    second.finish()
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


def test_every_preparer_of_the_transports_weighs_its_request() -> None:
    """The slot of a request is waited for by ``Preparer.weigh``, on the loop: a preparer without
    one would wait in its worker. Every operation and command the servers register has it. (Fails on
    7203901: there is no ``weigh``.)"""
    from pyexchangeserver.eas.commands import PREPARERS as EAS_PREPARERS
    from pyexchangeserver.ews.operations import PREPARERS as EWS_PREPARERS

    assert sorted(EAS_PREPARERS) == [
        "MeetingResponse",
        "SendMail",
        "SmartForward",
        "SmartReply",
        "Sync",  # (the drafts it adds and changes)
    ]
    assert sorted(EWS_PREPARERS) == [
        "CreateAttachment",
        "CreateItem",
        "DeleteAttachment",
        "SendItem",
        "UpdateItem",  # (the draft it edits)
    ]
    for name, preparer in {**EAS_PREPARERS, **EWS_PREPARERS}.items():
        assert preparer.weigh is not None, name


def test_updateitem_is_registered_as_steps_for_its_wait_after_the_edit() -> None:
    """UpdateItem's sending dispositions wait for the draft's slot after the edit is committed, in
    the middle of the handler: the transport runs the handler as steps. (Fails on 7203901: there are
    no steps.)"""
    from pyexchangeserver.ews.operations import REGISTRY, STEPPED, updateitem

    assert STEPPED["UpdateItem"] is updateitem._update_item_steps  # noqa: SLF001
    assert REGISTRY["UpdateItem"] is updateitem.handle_update_item


# --------------------------------------------------------------------------- #
# The web: the routes wait on the loop, and the four threads of DbWork are not theirs
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def mail_web(make_web: WebFactory):  # noqa: ANN201, F811
    """``(harness, mail)``: a signed-in user (alice) with a mailbox to fill."""
    harness = await make_web()
    return harness, Mail(harness)


def one_dbwork_thread(harness: WebHarness) -> DbWork:
    """The web's DbWork with ONE thread (the box has four): the jobs of every page run on it."""
    dbwork = harness.app[DBWORK_KEY]
    dbwork._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="web-db")  # noqa: SLF001
    return dbwork


async def a_dbwork_thread_is_free(harness: WebHarness, timeout: float = 5.0) -> bool:
    """Whether a job through the web's DbWork runs."""
    try:
        return (
            await asyncio.wait_for(
                harness.app[DBWORK_KEY].compute(lambda: "ran", key="probe"), timeout
            )
            == "ran"
        )
    except TimeoutError:
        return False


@pytest.mark.parametrize("action", ["upload", "remove", "save", "send"])
@big_body
async def test_a_large_web_request_waits_for_its_slot_without_occupying_a_dbwork_thread(
    action: str,
    mail_web,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page's upload, removal, save of an edit and Send, on a draft of 53 KB: with both slots
    held and ONE thread in DbWork, each waits on the loop (the keeper says so once), a job through
    DbWork runs, and it is answered when a slot comes free. (Fails on 7203901: the step that waits
    holds the thread.)"""
    harness, _mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)
    token = await harness.csrf_token(harness.client)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    one_dbwork_thread(harness)
    requests: dict[str, Callable[[], Awaitable[tuple[int, Any]]]] = {
        "upload": lambda: upload(
            harness, mid, cn, "two.bin", content_of("two", 40_000), token=token
        ),
        "remove": lambda: remove(harness, mid, 0, cn, token=token),
        "save": lambda: answered(
            post(
                harness,
                "/mail/compose/save",
                form(to=[FAR], subject="Edited", mid=mid, cn=cn),
                token=token,
            )
        ),
        "send": lambda: answered(
            post(
                harness,
                "/mail/compose/send",
                form(to=[FAR], subject="Photos", mid=mid, cn=cn),
                token=token,
            )
        ),
    }
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(running(requests[action]()))
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the request to wait", timeout=10)
        assert await a_dbwork_thread_is_free(harness), "the request holds a thread of DbWork"
        await the_loop_keeps_serving()
        assert not task.done()
        first.release()
        status, answer = await asyncio.wait_for(task, PATIENCE)
    finally:
        task.cancel()
    first.finish()
    second.finish()
    assert status == 200, answer
    assert crowd.said.lines(logging.WARNING) == []
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


async def answered(response: Awaitable[Any]) -> tuple[int, Any]:
    """``(status, json)`` of a response of the page."""
    made = await response
    return made.status, await made.json()


@big_body
async def test_a_web_upload_whose_browser_leaves_while_it_waits_leaves_no_waiter_and_is_not_made(
    mail_web,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browser of a waiting upload goes away (the test server cancels the handler, as the
    ``run_app`` of a deployment with handler cancellation does): the keeper keeps no waiter, no slot
    is taken or left, the DbWork thread is free at once, and when the slots come free the file is
    not stored. (Fails on 7203901: the DbWork thread that waited stays held until a slot comes
    free, and composes the draft for a browser that has gone.)"""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)
    token = await harness.csrf_token(harness.client)
    before = stored(mail, mid)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    one_dbwork_thread(harness)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(
        running(upload(harness, mid, cn, "two.bin", content_of("two", 40_000), token=token))
    )
    await until(lambda: bool(waiting_lines(crowd.said)), "the upload to wait", timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await a_dbwork_thread_is_free(harness), (
        "the thread still waits for the browser that left"
    )
    await until(lambda: nobody_waits(crowd), "the server to forget the waiter", timeout=10)
    assert crowd.keeper._held == 2  # noqa: SLF001
    first.release()
    second.release()
    first.finish()
    second.finish()
    await asyncio.sleep(1.0)  # (an upload that was still waiting would have been made by now)
    assert stored(mail, mid) == before, "the upload of the browser that left was made"
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


@big_body
async def test_the_rule_sends_a_web_send_recorded_wait_on_the_loop_too(
    mail_web,  # noqa: ANN001
    crowd: Crowd,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Send under the large size holds no slot, and the inline forward a rule of its recipient
    makes of it is a third longer and may need one: the route takes it for the Send's handle on the
    loop (``compose_routes._compose_recorded``), so the step on DbWork finds its thread inside the
    slot and waits for nothing. Both slots held, one DbWork thread: the Send waits after its commit
    with the thread free, and the forward is queued when a slot comes free. (Fails on 7203901: the
    composing waits in the DbWork thread.)"""
    harness, _mail = mail_web
    bob = harness.add_user("bob@example.invalid")
    with session_scope(harness.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=bob.mailbox_id,
                rule_id=uuid4().hex,
                display_name="rule",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": ["elsewhere@example.invalid"]}]),
            )
        )
    saved = await save(harness, to=["bob@example.invalid"], subject="Almost large")
    status, answer = await upload(
        harness, saved["mid"], saved["cn"], "p.bin", content_of("p", 18_000)
    )
    assert status == 200, answer
    token = await harness.csrf_token(harness.client)
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", PATIENCE)
    one_dbwork_thread(harness)
    first, second = crowd.enter(SMALL_LARGE + 1), crowd.enter(SMALL_LARGE + 2)
    task = asyncio.create_task(
        answered(
            post(
                harness,
                "/mail/compose/send",
                form(
                    to=["bob@example.invalid"],
                    subject="Almost large",
                    mid=saved["mid"],
                    cn=answer["cn"],
                ),
                token=token,
            )
        )
    )
    try:
        await until(lambda: bool(waiting_lines(crowd.said)), "the forward to wait", timeout=15)
        assert await a_dbwork_thread_is_free(harness), "the composing holds a thread of DbWork"
        assert not task.done()
        first.release()
        status, answer = await asyncio.wait_for(task, PATIENCE)
    finally:
        task.cancel()
    first.finish()
    second.finish()
    assert (status, answer) == (200, {"ok": True, "sent": True})
    assert crowd.keeper._held == 0 and nobody_waits(crowd)  # noqa: SLF001


# --------------------------------------------------------------------------- #
# A client's message with LF line ends: what is alive when its wire copy is read
# --------------------------------------------------------------------------- #
# (The peaks themselves are gated in ``test_gates.py``, as 2-20's drafts are: the paths
# ``eas_sendmail_lf``, ``ews_sendonly_lf`` and ``ews_sendandsave_lf`` of its ``EXTRA_PATHS``.)


@pytest.mark.parametrize("path", ["eas_sendmail_lf", "ews_sendonly_lf"])
@big_body
async def test_when_the_wire_copy_of_a_clients_lf_message_is_read_its_reading_is_gone(
    path: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EAS SendMail and EWS CreateItem (SendOnly) of a message of 8 MiB of photos with LF line ends:
    the wire copy (CRLF, the Bcc header gone) cannot be read from the client's reading, so it is
    read in full; when that read begins, what Python holds above the start of the request is the
    client's message (the Mime of the request's tree, the decoded MimeContent: 1.0 x) and the wire
    copy (1.0 x), at most 2.3 x the message, where the client's reading (the decoded photos, 0.7 x)
    was alive as well, 2.7 x. (Fails on 7203901.)"""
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
    large = [(size, alive) for size, alive in seen if size >= MIB]
    assert len(large) == 2, f"two reads, the client's message and the wire copy: {seen}"
    (client, _), (wire, alive) = large
    assert wire > client, "the second read is the CRLF wire copy"
    assert alive <= 2.3 * wire, f"{alive / wire:.2f} x the message alive when the copy was read"


def lf_message_with_a_text_file() -> bytes:
    """A client's message with LF line ends: a note, two photos (base64), and a text file whose
    decoded bytes are LF where the message is LF and CRLF where its wire copy is; with a Bcc
    header, which the wire copy loses (so the Sent copy is another message than the wire copy)."""
    crlf = photos_message(300 * 1024, photos=2, bcc=DAN, seed=5)
    closing = b"--B0--\r\n"
    assert crlf.endswith(closing)
    text = (
        b"--B0\r\nContent-Type: text/plain; name=notes.txt\r\n"
        b'Content-Disposition: attachment; filename="notes.txt"\r\n\r\n'
    ) + b"a line of the log\r\n" * 8000
    return (crlf[: -len(closing)] + text + closing).replace(b"\r\n", b"\n")


def test_the_files_of_a_clients_lf_message_are_set_aside_and_put_back_from_its_wire_copy() -> None:
    """The Sent copy of a SendAndSaveCopy keeps the client's message, and the others are its wire
    copy (CRLF): two readings of the same photos. The files of the first are set aside while the
    wire copy is read, and each gets the very bytes the wire copy's reading holds of the same file
    (a text file, whose line ends the wire copy changed, gets its own back from a reading of the
    message in full). Every file has the bytes it had. (Fails on 7203901: there is no set-aside.)"""
    from pyexchangeserver.ews.operations import createitem

    raw = lf_message_with_a_text_file()
    reading = MessageReading.of(raw)
    expected = {f.name: bytes(f.content) for f in reading.parsed.attachments}
    assert sorted(expected) == ["notes.txt", "p0.jpg", "p1.jpg"]
    copy, _ = createitem._copy_reading(raw, None, reading)  # noqa: SLF001
    aside = createitem._set_aside(copy, reading)  # noqa: SLF001
    assert aside is not None
    assert [f.content for f in copy.parsed.attachments] == [b""] * 3, "the files are set aside"

    wire = prepare_delivery(raw.replace(b"\n", b"\r\n"))
    aside.put_back(wire, raw)

    got = {f.name: f.content for f in copy.parsed.attachments}
    assert got == expected, "every file has the bytes it had"
    theirs = {f.name: f.content for f in wire.parsed.attachments}
    for name in ("p0.jpg", "p1.jpg"):
        assert got[name] is theirs[name], f"{name} is the wire copy's own bytes: one set in memory"
    assert b"\r\n" not in got["notes.txt"] and b"\r\n" in theirs["notes.txt"]


def test_files_put_back_without_a_wire_reading_are_read_again_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No wire copy was read (nobody it is stored for was found when the message was prepared): the
    files come back from one reading of the message in full, the same bytes. (Fails on 7203901.)"""
    from pyexchangeserver.ews.operations import createitem

    raw = lf_message_with_a_text_file()
    reading = MessageReading.of(raw)
    expected = {f.name: bytes(f.content) for f in reading.parsed.attachments}
    copy, _ = createitem._copy_reading(raw, None, reading)  # noqa: SLF001
    aside = createitem._set_aside(copy, reading)  # noqa: SLF001
    assert aside is not None
    reads: list[int] = []
    real = MessageReading.__dict__["of"].__func__

    def counting(cls: type[MessageReading], data: bytes, **kwargs: Any) -> MessageReading:
        reads.append(len(data))
        return real(cls, data, **kwargs)

    monkeypatch.setattr(MessageReading, "of", classmethod(counting))
    aside.put_back(None, raw)
    assert reads == [len(raw)], "one reading in full"
    assert {f.name: bytes(f.content) for f in copy.parsed.attachments} == expected


def test_nothing_is_set_aside_where_it_would_save_nothing() -> None:
    """A message whose files are all small, and a copy that holds files of its own (it was read in
    full, not from the client's reading): the readings are left as they are. (Fails on 7203901.)"""
    from pyexchangeserver.ews.operations import createitem

    small = photos_message(20_000, photos=2, seed=6).replace(b"\r\n", b"\n")
    reading = MessageReading.of(small)
    copy, _ = createitem._copy_reading(small, None, reading)  # noqa: SLF001
    assert createitem._set_aside(copy, reading) is None  # noqa: SLF001
    assert all(f.content for f in reading.parsed.attachments)

    raw = lf_message_with_a_text_file()
    reading = MessageReading.of(raw)
    elsewhere = prepare_delivery(raw)  # (its own reading: its files are its own)
    assert createitem._set_aside(elsewhere, reading) is None  # noqa: SLF001
    assert all(f.content for f in reading.parsed.attachments)


@big_body
async def test_the_copies_of_a_clients_lf_message_hold_their_own_files(
    rig_for: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
) -> None:
    """CreateItem SendAndSaveCopy of an LF message with photos and a text file: the Sent copy is the
    client's message (LF) and Bob's copy the wire message (CRLF); the files of each are those of
    its own bytes, the text file with the line ends of its message. (Passes on 7203901 as well: it
    pins what the files that are set aside and put back must not change.)"""
    rig = await rig_for("ews_sendonly", 1)
    client = rig.client
    assert client is not None
    raw = lf_message_with_a_text_file()
    await _ews_post(client, _create_item(raw, "SendAndSaveCopy"))
    line_ends: list[bool] = []
    with session_scope(rig.world.factory) as session:
        stored = session.scalars(
            select(Item).where(Item.id.in_(select(Attachment.item_id))).order_by(Item.id)
        ).all()
        for item in stored:
            files = session.scalars(
                select(Attachment)
                .where(Attachment.item_id == item.id)
                .order_by(Attachment.attach_number)
            ).all()
            mime = item.mime_blob
            assert mime is not None
            expected = [(a.name, a.content) for a in parse_message(mime).attachments]
            assert [(a.name, a.content) for a in files] == expected
            line_ends.append(b"\r\n" in mime)
    assert set(line_ends) == {False, True}, "the Sent copy is LF as sent, a recipient's CRLF"
