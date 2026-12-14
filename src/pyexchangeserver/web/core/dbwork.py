"""The only way a web handler touches the store.

``await dbwork.read(fn, *args, key=...)`` runs ``fn(session, *args)`` on the READ-ONLY engine
(``create_read_only_engine(url)``): a deferred ``BEGIN``, ``PRAGMA query_only=ON``, never
the write lock. ``await dbwork.write(fn, *args, key=...)`` runs it inside
:func:`pyexchangeserver.store.session_scope` on the writing engine: ``BEGIN IMMEDIATE``, commit at
the end, then the store's post-commit wake-ups reach the phone's Ping, the Mac's streaming
notifications, the outbound queue and the web's own live streams. Write functions read first and
keep the transaction short.

Both run on the web's OWN thread pool (``max_workers=4``), never the event loop's default
executor, which EAS and EWS use (6 threads on this box): a slow web page cannot starve the phone's
sync. ``key`` (the session id once sessions exist; a connection or user key until then) limits
one browser to :data:`PER_KEY_LIMIT` calls in flight, so a runaway page cannot occupy the pool:
the limit is BELOW the pool size, so one session (or all the anonymous sign-in work, which shares
the key ``"signin"``) leaves threads for everybody else.

Besides these and ``compute`` (``fn(*args)`` with no session, for CPU work), ``await
dbwork.settle(fn, *args, key=...)`` runs ``fn(factory, read_factory, *args)`` for a step that makes
SHORT transactions of its own between long stretches of work that run with none open: the rule
sends a Send's commit recorded are composed that way once the write has returned, and a
Send, a save, an upload and a removal take their large-message slot (waiting for it if they
must, on the event loop before the call) before they read the draft they compose, in a read of
their own.
``compute`` hands no session and so cannot claim a row, read, or fill one; ``read`` and ``write``
would hold a session across the waiting or the composition (a write one would hold the write lock
for it, which is what those items removed). It is not a way round them: a step that one ``read``,
``write`` or ``compute`` can do is one of those.

**Return values must not be ORM objects.** A session is closed when ``fn`` returns, and an ORM
object that leaves it is detached and half-loaded (lazy attributes fail later, on the event loop,
away from the thread that owns the connection). Return frozen dataclasses of plain Python values
(``str``, ``int``, ``bool``, aware ``datetime``, ``date``, tuples). A result that is, or directly
holds, a mapped instance raises ``TypeError``.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Callable, Hashable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from ...pendingsend import (
    PendingSend,
    compose_after_commit,
    compose_sends,
    slot_size_of,
    take_pending_sends,
)
from ...store import session_scope

if TYPE_CHECKING:
    from ...smtp.submission import LargeMessageSlot

logger = logging.getLogger(__name__)

#: Threads in the web's executor.
MAX_WORKERS = 4
#: Calls in flight per key. Half the pool: with a limit equal to :data:`MAX_WORKERS` one session
#: (or the sign-in key) could hold every thread and starve all other users.
PER_KEY_LIMIT = 2


def _reject_orm_objects(result: object) -> None:
    held: list[object]
    if isinstance(result, dict):
        held = [*result.keys(), *result.values()]
    elif isinstance(result, list | tuple | set | frozenset):
        held = list(result)
    else:
        held = [result]
    for value in held:
        if isinstance(value, DeclarativeBase):
            raise TypeError(
                f"a store function returned an ORM object ({type(value).__name__}); "
                "return plain dataclasses instead"
            )


def _compose_sends(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    sends: Sequence[PendingSend],
) -> None:
    """:meth:`DbWork.settle`'s step for the sends a write recorded: each is claimed, composed and
    filled in short transactions of its own
    (:func:`~pyexchangeserver.pendingsend.compose_sends`)."""
    compose_sends(factory, sends, reader=read_factory)


class DbWork:
    """``read``/``write`` over the web's executor, with a per-key in-flight limit."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        read_factory: sessionmaker[Session],
        *,
        max_workers: int = MAX_WORKERS,
        per_key_limit: int = PER_KEY_LIMIT,
    ) -> None:
        self._factory = factory
        self._read_factory = read_factory
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="web-db")
        self._per_key_limit = per_key_limit
        self._in_flight = 0
        # Held weakly: a key nobody awaits on any more takes its semaphore with it.
        self._semaphores: weakref.WeakValueDictionary[Hashable, asyncio.Semaphore] = (
            weakref.WeakValueDictionary()
        )

    def _semaphore(self, key: Hashable) -> asyncio.Semaphore:
        semaphore = self._semaphores.get(key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._per_key_limit)
            self._semaphores[key] = semaphore
        return semaphore

    @property
    def in_flight(self) -> int:
        """Calls waiting for a place or running now (the keep-warm task stays out of the way of
        any)."""
        return self._in_flight

    async def _run(self, key: Hashable, call: Callable[[], Any]) -> Any:
        self._in_flight += 1
        try:
            async with self._semaphore(key):
                result = await asyncio.get_running_loop().run_in_executor(self._executor, call)
        finally:
            self._in_flight -= 1
        _reject_orm_objects(result)
        return result

    async def read[T](
        self, fn: Callable[..., T], *args: Any, key: Hashable = None, **kwargs: Any
    ) -> T:
        """``fn(session, *args, **kwargs)`` on a read-only session (closed, never committed)."""

        def call() -> T:
            with self._read_factory() as session:
                return fn(session, *args, **kwargs)

        return await self._run(key, call)

    async def write[T](
        self, fn: Callable[..., T], *args: Any, key: Hashable = None, **kwargs: Any
    ) -> T:
        """``fn(session, *args, **kwargs)`` in a ``session_scope`` (commit on return).

        The sends the transaction recorded and its function left on the session -- a meeting's
        REQUEST or CANCEL, which the calendar's saves and deletes decide on, an OOF reply -- are
        composed once it has committed, here, before this returns: the
        function's transaction decides and records, and holds the write lock for that and no more.
        A function that takes its own sends off the session to compose them itself (the web's Send,
        :func:`~pyexchangeserver.pendingsend.take_pending_sends`) leaves none. A send that cannot be
        composed here is logged and left to the relay; the answer is the function's."""

        def call() -> tuple[T, list[PendingSend]]:
            with session_scope(self._factory) as session:
                compose_after_commit(session)
                result = fn(session, *args, **kwargs)
            return result, take_pending_sends(session)

        result, sends = await self._run(key, call)
        _reject_orm_objects(result)
        if sends:
            await self._compose(sends, key)
        return result

    async def _compose(self, sends: Sequence[PendingSend], key: Hashable) -> None:
        """Compose and queue the sends a write recorded: the large-message slot they need first,
        waited for on the event loop with no thread of this executor held, then
        :func:`~pyexchangeserver.pendingsend.compose_sends` on the executor, which counts as inside
        the slot. Never raises: the write has committed."""
        from ...smtp.submission import LargeMessageSlot  # (imported with its one use)

        slot = LargeMessageSlot()
        try:
            await slot.take_on_the_loop(slot_size_of(sends))
            await self.settle(_compose_sends, sends, key=key, slot=slot)
        except Exception:
            logger.exception(
                "a web write committed, but the sends it recorded were not composed; "
                "the relay will find them"
            )
        finally:
            slot.release()

    async def compute[T](self, fn: Callable[..., T], *args: Any, key: Hashable = None) -> T:
        """``fn(*args)`` on the web's executor with no database session: CPU-heavy work (argon2)
        that must not run on the event loop, under the same per-key in-flight limit."""
        return await self._run(key, lambda: fn(*args))

    async def settle[T](
        self,
        fn: Callable[..., T],
        *args: Any,
        key: Hashable = None,
        slot: LargeMessageSlot | None = None,
    ) -> T:
        """``fn(factory, read_factory, *args)`` on the web's executor, under the same per-key
        in-flight limit, for a step that opens its own short transactions on the two session
        factories (``factory`` writes, ``read_factory`` is the read-only engine's) and holds none
        while it does long work: no session is open when ``fn`` starts, none when it returns, and
        none across any stretch of work. A Send's composing of its recorded rule sends is one: claim
        a row (a short write), compose (CPU, with no session), read what the envelope needs, fill
        the row (a short write). The drafts' steps that need a large-message slot before they read
        the draft are the others (``drafts.load_send``, ``plan_saved``, ``plan_uploaded``,
        ``plan_removed``): read the draft (a short read), compose (CPU), inside the slot.

        ``slot`` is that slot, which the caller has waited for **on the event loop** before it asked
        for the call (:meth:`~pyexchangeserver.smtp.submission.LargeMessageSlot.take_on_the_loop`):
        a wait for a slot is never made in one of the four threads of
        this executor, nor with a per-key place taken. The thread counts as inside the slot while
        ``fn`` runs, so what ``fn`` asks the keeper for passes under it; the caller gives it back
        when the call returns."""
        if slot is None:
            return await self._run(key, lambda: fn(self._factory, self._read_factory, *args))

        def inside() -> T:
            with slot.admitting():
                return fn(self._factory, self._read_factory, *args)

        return await self._run(key, inside)

    async def close(self) -> None:
        """Wait for the running calls and stop the threads (off the event loop)."""
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: self._executor.shutdown(wait=True, cancel_futures=True)
        )
