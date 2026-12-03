"""Hand the audit log's anchors to the root helper.

:func:`install` sets the sink :mod:`~pyexchangeserver.adminops.audit` calls after the transaction
of an audit row has committed. The call must never slow or fail that commit, so it only puts the
row's ``(id, hash)`` on a small bounded queue; a daemon thread sends each to the helper's
``audit-anchor`` verb. A full queue, a helper that is not there and a helper that refuses are
dropped with a warning (at most one a minute): an anchor is best effort, and each later anchor's
hash covers every row before it.

:func:`fetch` reads the anchors back (``audit-anchors``) for :func:`audit.verify`.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Callable

from . import audit
from .helperclient import DEFAULT_SOCKET, HelperClient, HelperError

log = logging.getLogger(__name__)

QUEUE_SIZE = 256
WARN_EVERY_S = 60.0


class AnchorSender:
    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET,
        *,
        send: Callable[[int, str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.socket_path = socket_path
        self._send = send or self._send_to_helper
        self._clock = clock
        self._queue: queue.Queue[tuple[int, str] | None] = queue.Queue(QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_warning = float("-inf")
        self.dropped = 0

    def submit(self, row_id: int, row_hash: str) -> None:
        """Queue one anchor; never blocks, never raises."""
        self._start()
        try:
            self._queue.put_nowait((row_id, row_hash))
        except queue.Full:
            self.dropped += 1
            self._warn("the audit anchor queue is full; an anchor was dropped")

    def _start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="audit-anchor", daemon=True)
                self._thread.start()

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                self._send(*item)
            except Exception as exc:  # noqa: BLE001 - best effort
                self.dropped += 1
                self._warn(f"an audit anchor was not delivered ({type(exc).__name__})")

    def _send_to_helper(self, row_id: int, row_hash: str) -> None:
        asyncio.run(HelperClient(self.socket_path).audit_anchor(row_id, row_hash))

    def _warn(self, text: str) -> None:
        now = self._clock()
        if now - self._last_warning >= WARN_EVERY_S:
            self._last_warning = now
            log.warning(text)

    def close(self) -> None:
        """Send what is queued, then stop the thread (tests, a clean exit)."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            self._queue.put(None)
            thread.join(5.0)


def install(socket_path: str = DEFAULT_SOCKET) -> AnchorSender:
    """Anchor every committed audit row from now on, through the helper at ``socket_path``."""
    sender = AnchorSender(socket_path)
    audit.set_anchor_sink(sender.submit)
    return sender


async def fetch(client: HelperClient) -> list[audit.Anchor] | None:
    """The anchors the helper holds, or ``None`` when it cannot be asked (then only the chain can
    be checked, and the panel must say so)."""
    try:
        return await client.audit_anchors()
    except HelperError:
        return None
