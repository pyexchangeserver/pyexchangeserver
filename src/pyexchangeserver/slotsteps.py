"""Work that waits for a large-message slot on the event loop.

A send takes one of the :data:`~pyexchangeserver.smtp.submission.MAX_LARGE_SENDS` slots before it
prepares a message of :data:`~pyexchangeserver.smtp.submission.LARGE_SEND_BYTES` or more, and may
wait for it up to :data:`~pyexchangeserver.smtp.submission.LARGE_SEND_WAIT`. Until this item the
wait was made by the thread that did the work: a worker of the default executor (the six that EAS,
EWS, the sign-ins, inbound SMTP, the MSA and the relay share on this box) or of the web's DbWork
(four). Six sends waiting held the pool, and every request behind them waited as well; and a send
whose commit runs on another worker than its preparation could not give its slot back to the ones
that waited for it. SMTP's DATA waits on the event loop since an earlier change
(:meth:`~pyexchangeserver.smtp.submission.LargeMessageSlot.take_on_the_loop`); this is the same
for every other send, whose wait lies in the middle of work that is plain synchronous code.

**The work is written as steps.** Where it must have its slot it says so:

    yield from need_slot(size)

and is a generator (:data:`Steps`) up to the function that runs it. The wait costs nothing in
the sync case: ``need_slot`` returns at once for a message under the large size and for a thread
that is inside a slot already (a send made inside another's passes, as under
``large_message_slot``). Otherwise the steps are suspended at that line, and whoever runs them
waits for the slot and runs them on:

* :func:`run_blocking` is for a caller with no event loop (a test calling a handler, a command):
  the wait is made in the calling thread, as it always was.
* :func:`start` runs the steps in a worker up to the wait and raises :class:`SlotWaitError` there,
  with the suspended steps in it (the worker function keeps its own return type: an exception is
  how it says "not yet"); :func:`run_in_workers` and :func:`run_steps` are the coroutines that
  serve a request with it: the worker returns, nothing is held (no thread, no session, no
  transaction, no lock), the wait is made on the loop, and a worker runs the rest of the steps
  inside the slot and gives it back when they end, whatever way they end and whatever became of
  the request meanwhile (a request that is cancelled cannot stop work that is running).

A request waits once: after the wait it holds the slot until its steps end, and the later
``need_slot`` calls of the same request (a second send of its batch, a rule's forward composed after
its commit) pass under it. The steps run on different threads before and after the wait, so they
hold no thread-bound state across it: no session open with a transaction, and the context
variables are the one :class:`contextvars.Context` of the request on both sides
(:func:`run_in_workers`).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Any

from .smtp import submission

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NeedSlot:
    """What steps yield where they can go no further until the request holds a large-message slot
    for a message of ``size`` bytes: whoever runs them waits for it, and runs them on."""

    size: int


#: Work that may have to wait for a slot: a generator that yields :class:`NeedSlot` (through
#: :func:`need_slot`) and returns its result.
type Steps[T] = Generator[NeedSlot, None, T]


def need_slot(size: int) -> Steps[None]:
    """``yield from need_slot(size)``: wait, if the work must, until the request holds a
    large-message slot for a message of ``size`` bytes. Nothing to wait for (it returns at once)
    when the message is under :data:`~pyexchangeserver.smtp.submission.LARGE_SEND_BYTES` and when
    the thread is inside a slot already, the request's own. The slot is held from there to the end
    of the steps, and given back by whoever runs them."""
    if size >= submission.LARGE_SEND_BYTES and not submission.inside_a_slot():
        yield NeedSlot(size)


class SlotWaitError[T](Exception):
    """Steps that stopped at a :class:`NeedSlot`, raised by :func:`start` in place of a result.
    The coroutine that served the request catches it, waits on the event loop for a slot of
    ``size`` bytes (:meth:`finish`) and has the rest of the steps run; a caller with no event loop
    waits in its own thread (:func:`run_blocking`)."""

    def __init__(self, steps: Steps[T], size: int) -> None:
        super().__init__(f"the steps wait for a large-message slot for {size} bytes")
        self._steps = steps
        self.size = size

    def run(self, slot: submission.LargeMessageSlot) -> T:
        """The rest of the steps, in this thread, which counts as inside ``slot`` while they run;
        the slot goes back when they end, however they end. The steps wait once: they cannot ask
        for another slot while they hold this one."""
        self.__traceback__ = None  # (the frames that raised this hold nothing the steps need)
        try:
            with slot.admitting():
                try:
                    self._steps.send(None)
                except StopIteration as done:
                    return done.value
            raise RuntimeError("steps asked for a second large-message slot while holding one")
        finally:
            slot.release()
            self._steps.close()

    def abandon(self) -> None:
        """Close steps that will not be run (the request was cancelled, or failed, while it waited):
        what they hold is let go of, in the thread that calls this."""
        self.__traceback__ = None
        self._steps.close()

    async def finish(self, context: contextvars.Context) -> T:
        """Wait for the slot on the event loop, with no thread held, and then run the rest of the
        steps in a worker of the default executor, in ``context`` (the request's own, the one the
        steps began in). Cancelled or timed out while it waits, it leaves no waiter and no slot and
        closes the steps. Cancelled while the worker runs, it leaves the worker to finish: the slot
        is given back by the worker when the steps end, not when the request does."""
        loop = asyncio.get_running_loop()
        slot = submission.LargeMessageSlot()
        try:
            await slot.take_on_the_loop(self.size)
        except BaseException:
            slot.release()
            loop.run_in_executor(None, functools.partial(context.run, _quietly, self.abandon))
            raise
        job = loop.run_in_executor(None, functools.partial(context.run, self.run, slot))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            job.add_done_callback(_consume)
            raise


def _quietly(call: Callable[[], object]) -> None:
    """``call()``, whose failure is logged and goes no further (it runs where nobody is waiting)."""
    try:
        call()
    except Exception:  # noqa: BLE001 - there is no one to tell
        logger.warning("steps that were abandoned did not close", exc_info=True)


def _consume(job: asyncio.Future[Any]) -> None:
    """Take the outcome of a worker whose request is gone, so that an error is not left to be
    reported by the garbage collector."""
    if not job.cancelled() and (error := job.exception()) is not None:
        logger.debug("work of a request that was cancelled failed", exc_info=error)


def start[T](steps: Steps[T]) -> T:
    """Run ``steps`` in this thread up to their end (the result) or up to the point where they need
    a slot (:class:`SlotWaitError` is raised, for the coroutine that waits for it)."""
    try:
        wanted = next(steps)
    except StopIteration as done:
        return done.value
    raise SlotWaitError(steps, wanted.size)


def run_blocking[T](steps: Steps[T]) -> T:
    """Run ``steps`` to their end in this thread, which waits in itself for a slot if they need one:
    for a caller that has no event loop, and does what has always been done (the thread waits, up
    to :data:`~pyexchangeserver.smtp.submission.LARGE_SEND_WAIT`, and then goes ahead without a
    slot)."""
    try:
        return start(steps)
    except SlotWaitError as wait:
        slot = submission.LargeMessageSlot()
        try:
            slot.take(wait.size, wait=True)
        except BaseException:
            slot.release()
            wait.abandon()
            raise
        return wait.run(slot)


async def run_in_workers[T](work: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """``work(*args, **kwargs)`` in a worker of the default executor, as ``asyncio.to_thread`` runs
    it, for work that raises :class:`SlotWaitError` (:func:`start`) where it has to wait for a slot:
    the worker is free while the wait is made here, on the loop, and a worker runs the rest of the
    work (:meth:`SlotWaitError.finish`). Both sides run in one copy of the caller's context
    variables."""
    context = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    started = threading.Event()

    def begin() -> T:
        started.set()
        return context.run(work, *args, **kwargs)

    job = loop.run_in_executor(None, begin)
    try:
        return await asyncio.shield(job)
    except SlotWaitError as wait:
        return await wait.finish(context)
    except asyncio.CancelledError:
        if not started.is_set():
            job.cancel()  # (queued behind other work: it never runs, as with ``asyncio.to_thread``)
        else:
            job.add_done_callback(functools.partial(_drop, loop, context))
        raise


def _drop(
    loop: asyncio.AbstractEventLoop, context: contextvars.Context, job: asyncio.Future[Any]
) -> None:
    """The outcome of a worker whose request was cancelled: an error is taken, and steps that
    stopped for a slot nobody will wait for are closed (by a worker, in their context)."""
    if job.cancelled():
        return
    error = job.exception()
    if isinstance(error, SlotWaitError):
        loop.run_in_executor(None, functools.partial(context.run, _quietly, error.abandon))
    else:
        _consume(job)


async def run_steps[T](make: Callable[..., Steps[T]], *args: Any, **kwargs: Any) -> T:
    """The steps ``make(*args, **kwargs)`` makes, run in workers with the wait for a slot made on
    the event loop (:func:`run_in_workers`). The steps are made in the worker, so that what they are
    given is held by the worker's frame and not by this coroutine's."""

    def begin() -> T:
        return start(make(*args, **kwargs))

    return await run_in_workers(begin)
