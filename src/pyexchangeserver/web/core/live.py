"""``GET /live``: one Server-Sent Events stream per browser tab.

What a stream says
    ``event: watermark`` once, at the start: the mailbox's current watermark
    (:func:`~pyexchangeserver.store.current_watermark`). Then ``event: changed`` with the new
    watermark whenever the mailbox changed (from any front end: the post-commit wake-up the
    :class:`~pyexchangeserver.eas.notify.NotificationBus` carries), at most one per
    :data:`THROTTLE_SECONDS`, leading and trailing (the first change after a quiet spell goes out
    at once; changes inside the window are folded into one event when it ends). A comment line
    every :data:`HEARTBEAT_SECONDS` keeps proxies from closing a quiet stream (nginx's default read
    timeout is 60 s). ``event: superseded`` precedes the end of a stream that a newer one of the
    same session, or of the same user's other sessions, pushed out (the page then polls instead
    of reconnecting).

Order of work
    The bus subscription is opened FIRST, the watermark is read after it: a commit between the two
    has already set the subscription's event, so the first wait returns at once and the client is
    told. The loop checks ``bus.closing`` (and its own shutdown flag, set by the web app's
    ``on_shutdown`` hook) before every wait: ``NotificationBus.shutdown`` wakes waiters only once.

Limits
    A 6th stream of one session ends that session's oldest, and an 11th of one USER (all their
    sessions together) ends that user's oldest: a user with forty sessions cannot take the
    global slots. Over ``PYEXCHANGE_WEB_MAX_STREAMS`` (all sessions) a new stream is refused with
    ``503`` and ``Retry-After``; the page then polls.
    A stream also ends when its session does (sign-out, password change, inactive user, expiry),
    noticed within :data:`SESSION_CHECK_SECONDS`; the client's next connect gets ``401`` and
    stops reconnecting (the session gate answers a visitor without a session with a redirect to
    the sign-in page; :func:`signed_out_is_401` turns that into the ``401`` for this route, which
    ``EventSource``-style clients can tell from a page).

The route is registered with ``allow_head=False``: HEAD must not open a stream.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aiohttp import web

from ...eas.notify import NotificationBus, Subscription
from ...store import current_watermark, mailbox_changed_key
from .components.shell import LIVE_PATH
from .dbwork import DbWork
from .security import apply_security_headers
from .sessions import SessionInfo, load_session, session_of, session_problem

logger = logging.getLogger(__name__)

#: Streams one session may hold; opening one more ends the oldest.
MAX_STREAMS_PER_SESSION = 5
#: Streams one user may hold across all their sessions; opening one more ends the user's oldest.
MAX_STREAMS_PER_USER = 10
#: A comment line when nothing else was sent for this long.
HEARTBEAT_SECONDS = 25.0
#: At most one ``changed`` event per this many seconds.
THROTTLE_SECONDS = 3.0
#: How often a stream re-checks that its session is still good.
SESSION_CHECK_SECONDS = 15.0
#: ``Retry-After`` of the 503 for a stream over the global cap.
RETRY_AFTER_SECONDS = 60

STOP_SUPERSEDED = "superseded"
STOP_SHUTDOWN = "shutdown"


@dataclass(eq=False)
class _Stream:
    """One open stream: what the registry and the eviction rule need to know about it."""

    id_hash: str
    user_id: int
    #: Admission order, for "the user's oldest" across sessions.
    serial: int
    subscription: Subscription
    stop_reason: str | None = field(default=None)

    def stop(self, reason: str) -> None:
        """Ask the stream to end (the first reason wins) and wake it from its wait."""
        if self.stop_reason is None:
            self.stop_reason = reason
        self.subscription.interrupt()


def _frame(event: str, data: str) -> bytes:
    return f"event: {event}\ndata: {data}\n\n".encode()


HEARTBEAT_FRAME = b": heartbeat\n\n"


class LiveStreams:
    """The registry of open streams and the handler of ``/live``.

    The timings are constructor arguments so tests can run them in tenths of a second; production
    uses the module constants.
    """

    def __init__(
        self,
        dbwork: DbWork,
        bus: NotificationBus,
        *,
        max_streams: int,
        per_session: int = MAX_STREAMS_PER_SESSION,
        per_user: int = MAX_STREAMS_PER_USER,
        heartbeat: float = HEARTBEAT_SECONDS,
        throttle: float = THROTTLE_SECONDS,
        session_check: float = SESSION_CHECK_SECONDS,
    ) -> None:
        self.dbwork = dbwork
        self.bus = bus
        self.max_streams = max_streams
        self.per_session = per_session
        self.per_user = per_user
        self.heartbeat = heartbeat
        self.throttle = throttle
        self.session_check = session_check
        self._by_session: dict[str, list[_Stream]] = {}
        self._serial = 0
        self._closing = False

    # -- registry --------------------------------------------------------------------------

    @property
    def open_streams(self) -> int:
        return sum(len(streams) for streams in self._by_session.values())

    def streams_of(self, id_hash: str) -> int:
        return len(self._by_session.get(id_hash, ()))

    def streams_of_user(self, user_id: int) -> int:
        return sum(
            1 for streams in self._by_session.values() for s in streams if s.user_id == user_id
        )

    def _admit(self, id_hash: str, user_id: int, mailbox_id: int) -> _Stream | None:
        """Register a new stream, ending the session's oldest when it already holds the limit and
        the user's oldest when the user does; ``None`` when the global cap is reached (nothing is
        ended then)."""
        streams = self._by_session.setdefault(id_hash, [])
        ending: list[_Stream] = []
        if len(streams) >= self.per_session:
            ending.append(streams[0])
        mine = [s for held in self._by_session.values() for s in held if s.user_id == user_id]
        if len(mine) - len(ending) >= self.per_user:
            older = [s for s in mine if s not in ending]
            if older:
                ending.append(min(older, key=lambda s: s.serial))
        if self.open_streams - len(ending) >= self.max_streams:
            if not streams:
                del self._by_session[id_hash]
            return None
        for oldest in ending:
            self._release(oldest)
            oldest.stop(STOP_SUPERSEDED)
        self._serial += 1
        stream = _Stream(
            id_hash, user_id, self._serial, self.bus.subscribe([mailbox_changed_key(mailbox_id)])
        )
        self._by_session.setdefault(id_hash, []).append(stream)
        return stream

    def _release(self, stream: _Stream) -> None:
        streams = self._by_session.get(stream.id_hash)
        if streams is None:
            return
        if stream in streams:
            streams.remove(stream)
        if not streams:
            del self._by_session[stream.id_hash]

    async def shutdown(self, _app: web.Application | None = None) -> None:
        """End every stream now and refuse new ones (the web app's ``on_shutdown`` hook)."""
        self._closing = True
        for streams in list(self._by_session.values()):
            for stream in list(streams):
                stream.stop(STOP_SHUTDOWN)

    # -- the handler -----------------------------------------------------------------------

    async def handle(self, request: web.Request) -> web.StreamResponse:
        info = session_of(request)
        if info.mailbox_id is None:
            raise web.HTTPNotFound
        stream = (
            None
            if self._closing or self.bus.closing
            else self._admit(info.id_hash, info.user_id, info.mailbox_id)
        )
        if stream is None:
            return web.Response(
                status=503,
                text="Live updates are not available right now.",
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )
        # The headers go out with ``prepare``, before any middleware sees the response.
        apply_security_headers(response)
        try:
            await response.prepare(request)
            await self._serve(response, stream, info, info.mailbox_id)
            await response.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass  # the tab went away
        finally:
            self._release(stream)
        return response

    async def _serve(
        self, response: web.StreamResponse, stream: _Stream, info: SessionInfo, mailbox_id: int
    ) -> None:
        loop = asyncio.get_running_loop()
        key = info.id_hash
        with stream.subscription:  # opened BEFORE the watermark is read
            sent = await self.dbwork.read(current_watermark, mailbox_id, key=key)
            await response.write(_frame("watermark", str(sent)))
            now = loop.time()
            last_write = now
            last_changed = now - self.throttle  # the first change goes out at once
            next_check = now + self.session_check
            pending = False
            while True:
                if self._stopping(stream):
                    break
                now = loop.time()
                due = [last_write + self.heartbeat, next_check]
                if pending:
                    due.append(last_changed + self.throttle)
                woke = await stream.subscription.wait(max(min(due) - now, 0.0))
                if self._stopping(stream):
                    break
                now = loop.time()
                pending = pending or woke
                if pending and now - last_changed >= self.throttle:
                    pending = False
                    latest = await self.dbwork.read(current_watermark, mailbox_id, key=key)
                    if latest != sent:
                        sent = latest
                        await response.write(_frame("changed", str(latest)))
                        last_changed = last_write = loop.time()
                if now >= next_check:
                    next_check = now + self.session_check
                    if not await self._session_is_good(key):
                        break
                if now - last_write >= self.heartbeat:
                    await response.write(HEARTBEAT_FRAME)
                    last_write = loop.time()
            if stream.stop_reason == STOP_SUPERSEDED:
                await response.write(_frame(STOP_SUPERSEDED, ""))

    def _stopping(self, stream: _Stream) -> bool:
        return stream.stop_reason is not None or self._closing or self.bus.closing

    async def _session_is_good(self, id_hash: str) -> bool:
        info = await self.dbwork.read(load_session, id_hash, key=id_hash)
        return info is not None and session_problem(info, datetime.now(UTC)) is None


@web.middleware
async def signed_out_is_401(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """For ``/live`` only: a visitor without a session gets ``401``, not the gate's redirect to
    the sign-in page, so a stream client can tell "signed out, stop" from "try again"."""
    response = await handler(request)
    resource = request.match_info.route.resource
    if (
        resource is not None
        and resource.canonical == LIVE_PATH
        and response.status == 303
        and not response.prepared
    ):
        response.set_status(401)
        response.headers.pop("Location", None)
    return response
