"""Mail: where the Undo of a message action is kept.

A move gives every message a NEW id, so Undo must name the new ids and the folder each one left.
Those pairs used to travel in the ``HX-Trigger`` response header (up to 500 of them, ~4.6 KB):
past the 4 KB ``proxy_buffer_size`` nginx reads response headers into, so a "select all
-> Trash" answered 502 AFTER the action was done and Undo was lost; and the client sent the pairs
back, so any signed-in page could ask Undo to put a message into any mail folder (Drafts, Sent...).

Now the pairs stay here, under a short random id per action: the header carries only the id, and an
Undo can only do what the action it undoes did. Entries are per session (one browser cannot undo
another's action), expire (:data:`TTL`, long past the five seconds the toast is on screen) and are
bounded in number, so the memory they take is bounded too. They live in the process only: a
restart forgets them, which costs a user an Undo they could not have clicked anyway.

Used from the event loop only (the handler puts and takes; the database work runs elsewhere), so no
lock.
"""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Sequence

#: How long an Undo stays valid, in seconds.
TTL = 300.0
#: Undos kept per session, and in all (the oldest go first). One entry is at most 500 pairs.
PER_SESSION = 5
TOTAL = 200

_Entry = tuple[float, tuple[tuple[int, int], ...]]


class UndoStore:
    def __init__(
        self,
        *,
        ttl: float = TTL,
        per_session: int = PER_SESSION,
        total: int = TOTAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._per_session = per_session
        self._total = total
        self._clock = clock
        #: (owner, undo id) -> (expiry, the (new mid, folder it left) pairs); oldest first.
        self._entries: OrderedDict[tuple[Hashable, str], _Entry] = OrderedDict()

    def _expire(self) -> None:
        now = self._clock()
        while self._entries:
            key, (expiry, _pairs) = next(iter(self._entries.items()))
            if expiry > now:
                break
            del self._entries[key]

    def put(self, owner: Hashable, pairs: Sequence[tuple[int, int]]) -> str:
        """Keep ``pairs`` for ``owner`` and return the id that names them ("" for none)."""
        if not pairs:
            return ""
        self._expire()
        undo_id = secrets.token_urlsafe(9)
        self._entries[(owner, undo_id)] = (self._clock() + self._ttl, tuple(pairs))
        mine = [key for key in self._entries if key[0] == owner]
        for key in mine[: max(0, len(mine) - self._per_session)]:
            del self._entries[key]
        while len(self._entries) > self._total:
            self._entries.popitem(last=False)
        return undo_id

    def get(self, owner: Hashable, undo_id: str) -> tuple[tuple[int, int], ...] | None:
        """The pairs ``undo_id`` names for ``owner``, or ``None`` (unknown, expired, another
        session's)."""
        self._expire()
        found = self._entries.get((owner, undo_id))
        return found[1] if found is not None else None

    def discard(self, owner: Hashable, undo_id: str) -> None:
        self._entries.pop((owner, undo_id), None)
