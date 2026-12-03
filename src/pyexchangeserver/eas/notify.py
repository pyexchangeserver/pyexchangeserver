"""In-process change-notification bus for EAS Ping / hanging Sync / EWS streaming.

Ping holds an HTTP request open until a monitored folder changes. Waiters
subscribe to ``(mailbox_id, folder_fid)`` keys and await an asyncio event; a
mutation fires the matching waiters. Two things fire them:

* inbound SMTP delivery, which calls :meth:`notify` for the folder it filed into;
* every committed store transaction, through :meth:`publish` -- the hook registered with
  :func:`~pyexchangeserver.store.add_commit_listener` by the EAS application -- which fires
  :func:`~pyexchangeserver.store.mailbox_changed_key`, so an edit made over EWS or another
  phone wakes the waiters at once instead of at their safety poll.

``notify`` must run on the event-loop thread; mutations that run in a thread executor use
``notify_threadsafe`` / ``publish``. Single-process only (the deployment constraint).

A waiter that must not lose a wake-up between "I checked" and "I am waiting" opens a
:meth:`NotificationBus.subscribe` subscription FIRST, then checks, then waits on it: a commit that
lands after the subscription is open sets its event, so the next wait returns at once.

On service shutdown :meth:`NotificationBus.shutdown` wakes every current waiter once
and flags the bus ``closing``, so a long-poll (Ping) can answer and end instead of
holding the process up until its heartbeat expires.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterable
from types import TracebackType

from aiohttp import web

Key = tuple[int, int]  # (mailbox_id, folder_fid)


class Subscription:
    """An open subscription to a set of keys; see :meth:`NotificationBus.subscribe`.

    Use as a context manager on the event-loop thread. :meth:`wait` returns True when a key
    fired since the last return (or since the subscription opened), False on timeout.
    """

    def __init__(self, bus: NotificationBus, keys: Iterable[Key]) -> None:
        self._bus = bus
        self._keys = list(keys)
        self._event = asyncio.Event()

    def open(self) -> Subscription:
        """Start receiving wake-ups (event-loop thread). ``with`` calls this."""
        self._bus._loop = asyncio.get_running_loop()  # noqa: SLF001 - the bus owns its state
        for key in self._keys:
            self._bus._subscribe(key, self._event)  # noqa: SLF001
        return self

    def close(self) -> None:
        """Stop receiving them. Safe to call twice."""
        for key in self._keys:
            self._bus._unsubscribe(key, self._event)  # noqa: SLF001

    def __enter__(self) -> Subscription:
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def interrupt(self) -> None:
        """Make the current (or next) :meth:`wait` return True, as if a key had fired -- for a
        waiter that has to be told something other than "a key fired" (a Ping that a newer Ping
        of the same device has superseded). Event-loop thread."""
        self._event.set()

    async def wait(self, timeout: float) -> bool:
        """Wait until a key fires or ``timeout`` elapses, consuming the wake-up.

        The flag is cleared before returning, so a commit that lands after the caller's next
        check sets it again and the following wait returns immediately.
        """
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except TimeoutError:
            return False
        self._event.clear()
        return True


class NotificationBus:
    def __init__(self) -> None:
        self._waiters: dict[Key, set[asyncio.Event]] = {}
        self._closing = False
        #: The loop the waiters run on, learned when one subscribes (only a waiter needs waking,
        #: so a bus nobody ever subscribed to has nothing to schedule on).
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def closing(self) -> bool:
        """True once :meth:`shutdown` has run: long-polls should answer and end."""
        return self._closing

    def shutdown(self) -> None:
        """Flag the bus closing and wake every current waiter (event-loop thread).

        The wake is one-shot and indistinguishable from a notification to
        :meth:`wait` -- callers that must stop (Ping) check :attr:`closing`
        afterwards; any other waiter just re-checks once.
        """
        self._closing = True
        for waiters in list(self._waiters.values()):
            for event in list(waiters):
                event.set()

    def _subscribe(self, key: Key, event: asyncio.Event) -> None:
        self._waiters.setdefault(key, set()).add(event)

    def _unsubscribe(self, key: Key, event: asyncio.Event) -> None:
        waiters = self._waiters.get(key)
        if waiters is not None:
            waiters.discard(event)
            if not waiters:
                self._waiters.pop(key, None)

    def subscribe(self, keys: Iterable[Key]) -> Subscription:
        """A subscription to ``keys`` (a context manager; it opens on ``with``)."""
        return Subscription(self, keys)

    def notify(self, key: Key) -> None:
        """Wake every waiter on ``key`` (call on the event-loop thread)."""
        for event in list(self._waiters.get(key, ())):
            event.set()

    def notify_threadsafe(self, loop: asyncio.AbstractEventLoop, key: Key) -> None:
        """Schedule :meth:`notify` on the loop from another thread."""
        loop.call_soon_threadsafe(self.notify, key)

    def publish(self, keys: Iterable[Key]) -> None:
        """Wake the waiters on ``keys`` from ANY thread (typically the committing one), cheaply.

        With nobody waiting this is a dict-emptiness test; otherwise one
        ``call_soon_threadsafe`` for the whole batch. Never raises: a closed loop (shutdown)
        has no waiters left to wake.
        """
        loop = self._loop
        if loop is None or not self._waiters:
            return
        batch = tuple(keys)
        with contextlib.suppress(RuntimeError):  # the loop is closed
            loop.call_soon_threadsafe(self._notify_all, batch)

    def _notify_all(self, keys: tuple[Key, ...]) -> None:
        for key in keys:
            self.notify(key)

    async def wait(self, keys: Iterable[Key], timeout: float) -> bool:
        """Wait until any of ``keys`` fires or ``timeout`` elapses.

        Returns True if woken by a notification, False on timeout. A notification that arrives
        before the call is not remembered; use :meth:`subscribe` when that matters.
        """
        with self.subscribe(keys) as subscription:
            return await subscription.wait(timeout)


#: The bus the EAS application owns, for the other protocols mounted on the same application
#: (EWS streaming wakes on it too).
BUS_KEY: web.AppKey[NotificationBus] = web.AppKey("notification_bus", NotificationBus)
