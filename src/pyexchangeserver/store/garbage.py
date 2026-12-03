"""The deferred reclaim on the server's side: when it runs, and how it is hurried.

A blob whose last reference goes stays in the file as garbage (``refs = 0``) and is deleted after
the commit that made it, in batches (``blobstore.reclaim``): nothing a send, an upload, a settle, a
delete or an Empty Trash zeroes a message's pages inside its own commit. This module is the
schedule, which the relay's loop, ``main()`` and the tests run:

* :class:`Reclaimer` -- **a pass**: a look at the garbage with the read-only engine (an idle pass
  never asks for the write lock), and when there is some, the batches, each its own write
  transaction on the write factory, off the event loop, with a pause between them that lets another
  writer in. A pass that fails is logged and the next goes on; a stop ends one at a batch boundary.
  The relay runs one after its sends at every pass of its loop (15 s), each for 30 s at the most:
  a backlog is taken a pass at a time, and mail waits for the end of a pass and not of the backlog.
* :func:`add_garbage_waker` -- **the kick**: a commit that made more than :data:`KICK_BYTES` of
  garbage calls the waker, after the commit; the relay registers its ``wake``, which runs a pass at
  once. How a commit knows without asking the database about every commit: only a flush that
  deleted a row of the three tables that refer to a blob (``item``, ``attachment``,
  ``outbound_message``), or changed the reference column of one, can have freed a blob, so only
  that flush asks (once, with a query bounded to ``blobstore._KICK_LOOK`` blobs, on the partial
  index of the garbage); a read, an insert, a flag, a move asks nothing. What the kick does not
  see, a bulk DELETE by SQL (``empty-mailbox`` runs in its own process) or a count taken to zero by
  an administrator, waits for the next pass of the loop: the kick is for the latency of the common
  case, and the loop is what makes the reclaim certain.
* :func:`reclaim_at_startup` -- **the start-up pass**, in ``main()`` before anything takes mail:
  what a crash or a stop left goes first. It has a time budget, so that a backlog (a rollback with
  ``--keep-blobs``, a reclaimer that was down for weeks) cannot hold the server back; the loop's
  passes take the rest.

**The log lines carry counts and bytes** and nothing of a message (no id, no name): ``reclaim: 3
blobs (61,572,096 bytes) deleted in 1 batch``. A blob that is counted at zero and referred to (the
count is wrong; a pass skips it, never deletes it) is said once, again when the number changes and
once an hour while it lasts; the monitor reads the same blobs from the database
(``deployment/ops/pyxops/checks.py``) and alerts at once.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import types
import weakref
from collections.abc import Callable
from typing import Any, Final

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from . import blobstore
from .blobstore import Reclaimed
from .database import session_scope
from .models import Attachment, Item, OutboundMessage

logger = logging.getLogger(__name__)

#: A commit that made more garbage than this hurries the reclaim (the relay's ``wake``).
KICK_BYTES: Final = 1024 * 1024

#: How long the pass at start-up may work before the relay's loop is left to go on with it.
STARTUP_BUDGET_SECONDS: Final = 30.0

#: How long a pass of the relay's loop may work before the loop goes back to its sends: a backlog
#: (a rollback with ``--keep-blobs``, a reclaimer that was down for weeks) is taken a pass at a
#: time, and mail waits for the end of a pass, not of the backlog.
PASS_BUDGET_SECONDS: Final = 30.0

#: How long the same count of skipped blobs is not said again.
SKIPPED_REPEAT_SECONDS: Final = 3600.0

#: A batch that held the write lock for longer than this (it is meant to hold it about half a
#: second) is said, in seconds: the box is slow, and the bounds are to be looked at.
SLOW_BATCH_SECONDS: Final = 1.0


def plural(n: int, noun: str) -> str:
    """``1 blob``, ``2 blobs``, ``3 batches``: a count with its noun."""
    ending = "" if n == 1 else "es" if noun.endswith("ch") else "s"
    return f"{n:,} {noun}{ending}"


def _waiting_on(stop: threading.Event | None) -> Callable[[float], None]:
    """What a run sleeps with between two batches: a wait on ``stop``, which a stop ends at once."""
    if stop is None:
        return time.sleep

    def wait(seconds: float) -> None:
        stop.wait(seconds)

    return wait


# --------------------------------------------------------------------------- #
# The kick
# --------------------------------------------------------------------------- #

#: The column of each table that refers to a blob.
_REFERENCE: Final = {Item: "mime_body_id", Attachment: "blob_id", OutboundMessage: "body_id"}

_KICK = "pyexchange_garbage_kick"
_ATTR = "_pyexchange_garbage_wakers"


class _Method:
    """A bound method held by a weak reference to its object (``weakref.WeakMethod`` without its
    callback, which can fail when the method and its owner are collected together)."""

    def __init__(self, method: types.MethodType) -> None:
        self.owner = weakref.ref(method.__self__)
        self.function = method.__func__

    def __call__(self) -> Callable[[], None] | None:
        owner = self.owner()
        return None if owner is None else types.MethodType(self.function, owner)


class _Wakers:
    """The callbacks to run after a commit that made garbage. A bound method (the relay's ``wake``)
    is held weakly: the relay owns its factory and so this object, never the other way round."""

    def __init__(self) -> None:
        self.refs: list[Callable[[], Callable[[], None] | None]] = []

    def add(self, callback: Callable[[], None]) -> None:
        if isinstance(callback, types.MethodType):
            self.refs.append(_Method(callback))
        else:
            self.refs.append(lambda: callback)

    def live(self) -> list[Callable[[], None]]:
        alive: list[Callable[[], None]] = []
        kept: list[Callable[[], Callable[[], None] | None]] = []
        for ref in self.refs:
            callback = ref()
            if callback is not None:
                alive.append(callback)
                kept.append(ref)
        self.refs[:] = kept
        return alive


def _may_have_freed(session: Session) -> bool:
    """Whether the flush that has just run deleted a row that refers to a blob, or changed the
    reference of one: the only ways a flush can take a count to zero. Cheap: it looks at the rows
    of the flush."""
    for obj in session.deleted:
        column = _REFERENCE.get(type(obj))
        # (a row whose reference is loaded and empty refers to nothing; one not loaded may)
        if column is not None and obj.__dict__.get(column, True) is not None:
            return True
    for obj in session.dirty:
        column = _REFERENCE.get(type(obj))
        if column is not None and sa_inspect(obj).attrs[column].history.has_changes():
            return True
    return False


def _after_flush(session: Session, _context: object) -> None:
    if session.info.get(_KICK) or not _may_have_freed(session):
        return
    try:
        # in the transaction of the flush, which sees its own deletes: the garbage there is now
        if blobstore.reclaimable_bytes(session, up_to=KICK_BYTES) >= KICK_BYTES:
            session.info[_KICK] = True
    except Exception:  # noqa: BLE001 - a kick is a hurry, never a reason to fail a commit
        logger.debug("the look for garbage after a flush failed", exc_info=True)


def add_garbage_waker(factory: sessionmaker[Session], callback: Callable[[], None]) -> None:
    """Call ``callback()`` after every commit through ``factory`` that made more than
    :data:`KICK_BYTES` of garbage, on the committing thread, once the commit has happened (a
    rollback and a nested transaction's release call nothing). Safe to call twice for a factory:
    the hooks are put on it once."""
    wakers: _Wakers | None = getattr(factory, _ATTR, None)
    if wakers is None:
        wakers = _Wakers()
        setattr(factory, _ATTR, wakers)  # noqa: B010 - state lives on the factory itself
        known = wakers

        def after_commit(session: Session) -> None:
            if session.in_nested_transaction():
                return
            if session.info.pop(_KICK, None):
                for waker in known.live():
                    try:
                        waker()
                    except Exception:  # noqa: BLE001 - the commit already happened
                        logger.exception("garbage waker %r failed", waker)

        def after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
            if transaction.parent is None:
                session.info.pop(_KICK, None)

        event.listen(factory, "after_flush", _after_flush)
        event.listen(factory, "after_commit", after_commit)
        event.listen(factory, "after_transaction_end", after_transaction_end)
    wakers.add(callback)


# --------------------------------------------------------------------------- #
# The pass
# --------------------------------------------------------------------------- #


class Reclaimer:
    """The server's reclaim: its passes, and what they say.

    ``factory`` is the write factory (the batches), ``read_factory`` the read-only one the look at
    the garbage uses (the write factory when there is none: a tool or a test). The bounds are the
    item's (``blobstore.RECLAIM_*``); a test gives smaller ones, a clock and a sleep of its own.
    """

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        read_factory: sessionmaker[Session] | None = None,
        max_bytes: int = blobstore.RECLAIM_BATCH_BYTES,
        max_blobs: int = blobstore.RECLAIM_BATCH_BLOBS,
        max_seconds: float | None = blobstore.RECLAIM_BATCH_SECONDS,
        pause: float = blobstore.RECLAIM_PAUSE_SECONDS,
        pass_budget: float | None = PASS_BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._factory = factory
        self._reader = read_factory if read_factory is not None else factory
        self._max_bytes = max_bytes
        self._max_blobs = max_blobs
        self._max_seconds = max_seconds
        self._pause = pause
        self._pass_budget = pass_budget
        self._clock = clock
        self._sleep = sleep
        self._skipped_said = 0
        self._skipped_said_at = float("-inf")

    def pass_now(
        self,
        stop: threading.Event | None = None,
        *,
        budget: float | None = None,
        when: str = "",
    ) -> Reclaimed | None:
        """One pass, on this thread: a look at the garbage (read only), and, when a pass would
        delete something, the batches. ``None`` when there was nothing to delete. ``stop`` ends the
        batches at a boundary (the pause between two is a wait on it, so it ends at once);
        ``budget`` is the seconds the batches may take in all."""
        with session_scope(self._reader) as session:
            state = blobstore.garbage_state(session)
        self._say_skipped(state.skipped)
        if not state.blobs:
            return None
        result = blobstore.reclaim(
            self._factory,
            max_bytes=self._max_bytes,
            max_blobs=self._max_blobs,
            max_seconds=self._max_seconds,
            pause=self._pause,
            sleep=self._sleep or _waiting_on(stop),
            stop=stop.is_set if stop is not None else None,
            budget=budget,
            clock=self._clock,
        )
        self._say(result, when)
        return result

    async def run_pass(self) -> Reclaimed | None:
        """One pass off the event loop, for the relay's loop: it never raises (a pass that fails is
        logged and the loop goes on), and it works for :data:`PASS_BUDGET_SECONDS` at the most (what
        is left waits for the next). If the loop is cancelled (shutdown) the pass is told to stop,
        and ends at the batch it is in or the next boundary; it is not waited for here."""
        stop = threading.Event()
        try:
            return await asyncio.to_thread(self.pass_now, stop, budget=self._pass_budget)
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            logger.exception("reclaim: the pass failed: %s: %s", type(exc).__name__, exc)
            return None

    # ------------------------------------------------------------------ what a pass says
    def _say(self, result: Reclaimed, when: str) -> None:
        name = f"reclaim {when}" if when else "reclaim"
        if result.blobs:
            more = "; stopped before the end, the loop's passes go on" if result.unfinished else ""
            logger.info(
                "%s: %s (%s bytes) deleted in %s%s",
                name,
                plural(result.blobs, "blob"),
                f"{result.bytes:,}",
                plural(result.batches, "batch"),
                more,
            )
        if result.held > SLOW_BATCH_SECONDS:
            logger.warning(
                "%s: a batch held the write lock for %.1f s (it is meant to hold it about half a "
                "second)",
                name,
                result.held,
            )

    def _say_skipped(self, count: int) -> None:
        """Blobs counted at zero that a row refers to, as the look at the start of a pass counted
        them: said when there are some and the number is not the one last said (or an hour has
        passed), never at every pass."""
        now = self._clock()
        if count == 0:
            self._skipped_said = 0
        elif count != self._skipped_said or now - self._skipped_said_at >= SKIPPED_REPEAT_SECONDS:
            self._skipped_said, self._skipped_said_at = count, now
            logger.warning(
                "reclaim: %s counted at no reference but referred to by a row, left alone (a wrong "
                "count: run pyexchange-admin repair-blobs)",
                plural(count, "blob"),
            )


def reclaim_at_startup(
    factory: sessionmaker[Session],
    *,
    budget: float | None = STARTUP_BUDGET_SECONDS,
    **options: Any,
) -> Reclaimed | None:
    """The pass before the server takes mail (``main()``): on the calling thread, at most
    ``budget`` seconds of batches; a failure is logged and the server starts all the same. The
    options are :class:`Reclaimer`'s."""
    try:
        return Reclaimer(factory, **options).pass_now(budget=budget, when="at start-up")
    except Exception as exc:  # noqa: BLE001 - the server must start
        logger.exception(
            "reclaim at start-up failed: %s: %s; the relay's passes will go on",
            type(exc).__name__,
            exc,
        )
        return None
