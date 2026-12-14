"""Keeping the first open after a quiet period as fast as the next one.

On a small host the server's memory is partly in swap and its database pages out of the page cache
after hours of nobody using the web UI, and the first page then pays for reading all of it back
(measured on a 1 vCPU, 350 MiB-for-the-container simulation with an 8,500-message Inbox: about 1.5 s
cold against 0.1-0.2 s warm; the time is page faults spread over the code, the heap and the SQLite
pages, not one slow query). A cheap periodic read of exactly what the page reads keeps them
resident.

Every ``PYEXCHANGE_WEB_WARM_INTERVAL`` seconds (and once, soon after the application starts) the
task takes the users with a live session (at most :data:`PER_TICK`, the most recently seen first)
and hands each to the *warmers* of the apps (``apps.app_warmers``: the mail app reads and renders
the Inbox page). A warmer only reads, through the same :class:`~.dbwork.DbWork` calls a page makes,
and throws the result away.

What it never does: write, touch a session's ``last_seen_at``, wake a live stream or notify
anything, log above DEBUG, or add load while the web's database threads are busy (a round that
finds any call in flight is skipped and the next interval tries again).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...store import WebSession
from .dbwork import DbWork
from .sessions import SessionInfo, load_session, session_problem

logger = logging.getLogger(__name__)

#: A warmer reads (and renders) what one app's landing page reads for the user of the session.
Warmer = Callable[[SessionInfo], Awaitable[None]]

#: Users warmed per round: the box this is for has a handful of them, and a round must stay short.
PER_TICK = 3
#: A session not seen for this long is not a person about to open the page.
WINDOW = timedelta(days=7)
#: Rows of the session table looked at per round (several sessions may belong to one user).
SCAN_LIMIT = 50
#: Seconds after the application starts before the first round (the listener is up by then and
#: whatever starts with it has settled).
FIRST_DELAY = 5.0
#: The database key of this task's calls: its own share of each session-free key's in-flight limit.
KEY = "keep-warm"


def live_targets(
    session: Session, now: datetime, *, limit: int = PER_TICK
) -> tuple[SessionInfo, ...]:
    """The sessions to warm for: valid right now, seen within :data:`WINDOW`, one per user, the
    most recently seen first. Reads only (``load_session`` is what the session gate calls)."""
    ids = session.scalars(
        select(WebSession.id_hash)
        .where(WebSession.expires_at > now, WebSession.last_seen_at > now - WINDOW)
        .order_by(WebSession.last_seen_at.desc())
        .limit(SCAN_LIMIT)
    ).all()
    found: dict[int, SessionInfo] = {}
    for id_hash in ids:
        if len(found) >= limit:
            break
        info = load_session(session, id_hash)
        if info is None or info.mailbox_id is None or info.user_id in found:
            continue
        if session_problem(info, now) is None:
            found[info.user_id] = info
    return tuple(found.values())


class KeepWarm:
    """The round (:meth:`tick`) and the loop around it (:meth:`run`)."""

    def __init__(
        self,
        dbwork: DbWork,
        warmers: Sequence[Warmer],
        *,
        interval: float,
        first_delay: float = FIRST_DELAY,
        per_tick: int = PER_TICK,
    ) -> None:
        self._dbwork = dbwork
        self._warmers = tuple(warmers)
        self._interval = interval
        self._first_delay = first_delay
        self._per_tick = per_tick

    async def tick(self) -> int:
        """One round; the number of users warmed (0 when skipped because the database threads
        were busy). Never raises (apart from cancellation)."""
        if self._dbwork.in_flight:
            logger.debug("keep-warm: skipped, the web's database threads are busy")
            return 0
        started, cpu = time.perf_counter(), time.process_time()
        warmed = 0
        try:
            targets = await self._dbwork.read(
                live_targets, datetime.now(UTC), limit=self._per_tick, key=KEY
            )
            for info in targets:
                for warmer in self._warmers:
                    try:
                        await warmer(info)
                    except Exception:
                        logger.debug("keep-warm: a warmer failed", exc_info=True)
                warmed += 1
        except Exception:
            logger.debug("keep-warm: the round failed", exc_info=True)
        logger.debug(
            "keep-warm: %d user(s), %.0f ms wall, %.0f ms process CPU",
            warmed,
            (time.perf_counter() - started) * 1000,
            (time.process_time() - cpu) * 1000,
        )
        return warmed

    async def run(self) -> None:
        await asyncio.sleep(self._first_delay)
        while True:
            await self.tick()
            await asyncio.sleep(self._interval)


def keep_warm_context(
    dbwork: DbWork,
    warmers: Sequence[Warmer],
    *,
    interval: float,
    first_delay: float | None = None,
) -> Callable[[web.Application], AsyncIterator[None]]:
    """An ``app.cleanup_ctx`` entry: the loop starts with the application and is cancelled (and
    awaited) when it stops, before the database threads close. ``interval`` 0 starts nothing."""

    async def context(_app: web.Application) -> AsyncIterator[None]:
        task = None
        if interval > 0 and warmers:
            keep = KeepWarm(
                dbwork,
                warmers,
                interval=interval,
                first_delay=FIRST_DELAY if first_delay is None else first_delay,
            )
            task = asyncio.get_running_loop().create_task(keep.run(), name="web-keep-warm")
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return context
