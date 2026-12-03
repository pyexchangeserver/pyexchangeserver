"""One at a time per key, with a bounded queue.

The shared failure limiter (``authlimit``) checks "is this address blocked" when a sign-in ARRIVES
and records the failure only after the argon2 verification, which waits for one of two slots and
runs on a thread. Twenty guesses sent at once from one address therefore all pass the check
before the first failure is recorded, and all twenty are verified (sequentially, five would be).

:class:`Turns` makes the web sign-in's credential checks of one limiter key (one IPv4 address, one
IPv6 /64) run one after the other, so each sees the block the previous one caused. The queue is
bounded per key and in total; a request that finds it full is refused at once and never reaches
the limiter or argon2 (:class:`QueueFullError`), so a flood from one address cannot hold the
sign-in workers, and a flood from many cannot grow the table past ``total`` entries.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

#: One running check and this many behind it, per key. Five distinct wrong passwords block an
#: address, so a deeper queue would only hold requests that are refused when their turn comes.
MAX_PER_KEY = 8
#: Waiting and running checks across all keys.
MAX_TOTAL = 64


class QueueFullError(Exception):
    """Too many sign-in checks are waiting (for this key, or in all)."""


class Turns:
    """Per-key mutual exclusion over a bounded queue. Not thread-safe: one event loop only."""

    def __init__(self, *, per_key: int | None = None, total: int | None = None) -> None:
        self.per_key = MAX_PER_KEY if per_key is None else per_key
        self.total = MAX_TOTAL if total is None else total
        self._locks: dict[str, asyncio.Lock] = {}
        self._held: dict[str, int] = {}  # running + waiting, per key
        self._count = 0

    @property
    def in_use(self) -> int:
        """Checks running or waiting, all keys."""
        return self._count

    @asynccontextmanager
    async def turn(self, key: str | None) -> AsyncIterator[None]:
        """Wait for this key's turn (FIFO) and hold it for the body. A ``None`` key has no
        limiter behind it: it takes no turn, but still counts toward the total.

        Raises :class:`QueueFullError` at once, before waiting, when the queue is full."""
        if self._count >= self.total or (
            key is not None and self._held.get(key, 0) >= self.per_key
        ):
            raise QueueFullError(key or "")
        self._count += 1
        if key is None:
            try:
                yield
            finally:
                self._count -= 1
            return
        self._held[key] = self._held.get(key, 0) + 1
        lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                yield
        finally:
            self._count -= 1
            left = self._held[key] - 1
            if left:
                self._held[key] = left
            else:  # nobody is running or waiting: forget the key
                del self._held[key]
                del self._locks[key]
