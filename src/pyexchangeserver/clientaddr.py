"""Do the client addresses look rewritten?

Rootless Docker's default port driver (RootlessKit's ``builtin``) makes every connection to a
published port arrive from one internal address (the container network's gateway), so SPF,
DMARC, greylisting and the login limiter all see the same "client". This module keeps the last
addresses the SMTP listeners and the web listeners saw and says so when they are all one internal
address. It keeps only addresses, in memory, for at most a few hours; loopback (the container's own
health check) is never recorded.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque

#: how many connections are remembered, and for how long
KEEP = 200
WINDOW = 6 * 3600.0
#: fewer connections than this prove nothing
MINIMUM = 10

_LOCK = threading.Lock()
_SEEN: deque[tuple[float, str, str]] = deque(maxlen=KEEP)


def record(source: str, ip: str | None, *, now: float | None = None) -> None:
    """Remember that a client connected from ``ip`` (``source``: ``smtp`` or ``web``)."""
    if not ip:
        return
    try:
        address = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return
    if address.is_loopback:
        return
    with _LOCK:
        _SEEN.append((time.time() if now is None else now, source, str(address)))


def reset() -> None:
    with _LOCK:
        _SEEN.clear()


def _recent(now: float) -> list[tuple[str, str]]:
    with _LOCK:
        return [(s, a) for t, s, a in _SEEN if now - t <= WINDOW]


def looks_rewritten(*, now: float | None = None) -> tuple[str, int] | None:
    """``(address, connections)`` when every recent connection, SMTP and web, came from one
    internal address; otherwise ``None`` (also when there are too few to tell)."""
    seen = _recent(time.time() if now is None else now)
    if len(seen) < MINIMUM:
        return None
    addresses = {a for _s, a in seen}
    if len(addresses) != 1:
        return None
    (only,) = addresses
    address = ipaddress.ip_address(only)
    if address.is_global:
        return None  # one real outside client is not a rewrite
    return only, len(seen)


def enough_to_tell(*, now: float | None = None) -> bool:
    return len(_recent(time.time() if now is None else now)) >= MINIMUM
