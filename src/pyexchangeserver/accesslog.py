"""Per-request access log for the EAS, EWS and Autodiscover endpoints.

The reverse proxy in front of the service logs only paths, so field diagnosis of
Apple clients (which EAS command, which EWS operation, which error code) was
blind. One INFO line per request is written to the dedicated logger
``pyexchangeserver.access`` by an aiohttp middleware:

``proto=EAS user=a@x.example cmd=Sync device_type=iPhone device_id=ABC ver=16.1
ua=Apple-iPhone/2201 status=200 ms=37 in=312 out=1840`` (one line, shown wrapped).

When ``PYEXCHANGE_TRUSTED_PROXIES`` is configured an ``ip=`` field follows ``user``: the
client address derived behind the reverse proxy (``httpguard.client_ip``). It is absent
otherwise -- without a trusted proxy the only address available is the proxy's own, which
says nothing -- and on a request answered before the credential check (a 400 on a bad
query).

* **EAS** adds ``cmd``, ``device_type``, ``device_id`` and ``ver``
  (MS-ASProtocolVersion); **EWS** adds ``op`` (the SOAP Body's child element
  name(s)), ``ver`` (RequestServerVersion) and, when any response message is
  ``ResponseClass="Error"``, ``err`` (its distinct ResponseCodes, at most 5);
  **AUTOD** (Autodiscover) adds nothing protocol-specific.
* ``user`` is the authenticated mailbox, or ``-`` when the request never
  authenticated (the attempted username is deliberately NOT recorded).
* A long-poll (EAS Ping, EWS GetStreamingEvents) is logged when it ENDS, because
  the middleware writes the line once the handler returns.
* The line is written from a ``finally``, so a handler that raises, or answers
  400/401/413/501, still produces exactly one line.
* A client that hangs up before its request body has fully arrived is not a server error: nothing
  can be answered and nothing was processed (the handlers read the whole body before they act on
  it). The line says ``status=499`` (nginx's "client closed request"; ``in`` is then the bytes
  that DID arrive), no traceback is logged, and the response aiohttp is handed is never delivered
  (:func:`read_request_body`, :class:`ClientClosedRequestError`).

The web UI (``pyexchangeserver.web``) has its own middleware, :func:`web_access_log_middleware`:
``proto=WEB method=GET route=/mail/message/{id}/body user=- status=200 ms=12 out=1840``, with the
matched route PATTERN (never the path values or the query string) and an ``ip=`` field behind
the trusted proxies. The EAS/EWS/Autodiscover lines above are not affected by it.

Handlers feed the middleware through a small :class:`AccessRecord` stashed on the
request (:func:`access_record`) instead of threading values through their callers.

Never logged: the Authorization header, passwords, or request/response bodies.
Every wire-sourced value goes through :func:`sanitize` (CR/LF/NEL and every other
control character stripped, whitespace folded to ``_``, length-capped), so a
crafted header or SOAP element cannot forge a second log line. One line per
request only; nothing per item inside a request is ever logged here.

The same middleware feeds *capture mode* (``trafficcapture.py``): when the app carries a
:class:`~pyexchangeserver.trafficcapture.TrafficCapture` and the request authenticated as one of
its designated test mailboxes, a snapshot of the exchange is handed to the capture writer thread
once the handler is done. Without one, the cost is a single ``app.get``.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import typing
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from aiohttp import web
from aiohttp.web_protocol import RequestPayloadError

from .trafficcapture import (
    CAPTURE_KEY,
    MAX_BODY_BYTES,
    REQUEST_HEADER_ALLOW,
    RESPONSE_HEADER_ALLOW,
    Exchange,
    TrafficCapture,
    pick_headers,
)

if typing.TYPE_CHECKING:
    from .httpguard import HttpAuthGuard

#: The dedicated logger. It sits under ``pyexchangeserver`` so
#: ``PYEXCHANGE_LOG_LEVEL`` governs it, and can be silenced on its own.
access_log = logging.getLogger("pyexchangeserver.access")

#: Longest wire-sourced value kept in a line (User-Agent has its own cap).
VALUE_LIMIT = 64
UA_LIMIT = 80
#: Cap on listed EWS operation names / distinct error codes.
MAX_LISTED = 5

#: Lower-cased request path -> protocol label. These mirror ``EAS_PATH``
#: (eas/transport.py), ``EWS_PATH`` (ews/transport.py) and the Autodiscover routes
#: (autodiscover/pox.py); tests/server/test_access_log.py fails if they drift. Matching
#: is case-insensitive because the EWS and Autodiscover routes are.
_PROTO_BY_PATH = {
    "/microsoft-server-activesync": "EAS",
    "/ews/exchange.asmx": "EWS",
    "/autodiscover/autodiscover.xml": "AUTOD",
    "/autodiscover/autodiscover.json": "AUTOD",
}


#: Status logged when the handler was cancelled (the client went away and the
#: server cancelled the task) -- nginx's "client closed request" convention.
STATUS_CLIENT_CLOSED = 499


class ClientClosedRequestError(ConnectionError):
    """The client went away before its request body had fully arrived.

    There is nobody to answer. Raised by :func:`read_request_body` (and by
    :func:`request_body_errors` around any other read of the request stream); the access-log
    middleware turns it into a quiet ``status=499`` line instead of the HTTP 500 and the ERROR
    traceback aiohttp makes of a bare ``ConnectionResetError: Connection lost``.
    """


@contextmanager
def request_body_errors() -> Iterator[None]:
    """Read the request stream inside this block and let a failed read say what it means.

    * The connection broke before the body was complete (``ConnectionResetError`` from aiohttp's
      payload stream, or the socket's own ``OSError``): :class:`ClientClosedRequestError`.
      Nothing the handler would have done with the body has started, so nothing is half-applied.
    * The body arrived but cannot be decoded (a corrupt ``Content-Encoding: gzip``): the client's
      mistake, ``400``, not a server error.
    """
    try:
        yield
    except OSError as exc:
        raise ClientClosedRequestError("the client closed the connection mid-request") from exc
    except RequestPayloadError as exc:
        raise web.HTTPBadRequest(text="the request body could not be decoded") from exc


async def read_request_body(request: web.Request) -> bytes:
    """The request's whole body, read once and cached nowhere; a hang-up and a fault are told
    apart (:func:`request_body_errors`).

    ``await request.read()`` grows a ``bytearray`` and copies it into ``bytes`` (twice the body in
    memory at the end of the read) and keeps the result on the request, which aiohttp's connection
    handler holds across the keep-alive wait (75 s for EAS and EWS): a body held for as long as the
    connection waits. So the stream is read here, into ONE buffer that is handed over as it is
    (``BytesIO.getvalue`` makes no copy), and nothing is cached. The cap, the 413 and every failure
    of the stream are what ``request.read()`` makes of them: ``client_max_size`` is the largest
    body (0: no cap), the body that passes it is refused as soon as the chunk that carries it past
    is in, and a hang-up or a body that cannot be decoded raise as they always did. The stream
    can be read once: a second call finds it empty (no handler reads a body twice).
    """
    payload = request.content
    limit = request.client_max_size
    if limit:
        # What aiohttp's own read() does first: take the body in chunks as large as the cap
        # allows, not in many pause-and-resume cycles of the connection (older aiohttp has no
        # such call, and its read() makes none).
        widen = getattr(payload, "set_read_chunk_size", None)
        if widen is not None:
            widen(limit)
    buffer = io.BytesIO()
    size = 0
    with request_body_errors():
        while chunk := await payload.readany():
            size += len(chunk)
            if limit and size > limit:
                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
            buffer.write(chunk)
    return buffer.getvalue()


class RequestBody:
    """A request body on its way to the worker thread that decodes it, kept in ONE place that can
    be emptied.

    ``asyncio.to_thread`` keeps every argument of the call alive for as long as the call runs, so
    the function that is handed the bytes cannot let go of them however early it is done with
    them. It is handed this instead and :meth:`take` s the bytes out: the holder keeps nothing,
    and the bytes live only as long as the function's own local does (it ``del`` s it once the body
    is decoded or parsed). The handler's coroutine holds this, which is empty by then.
    """

    __slots__ = ("_data", "size")

    def __init__(self, data: bytes) -> None:
        self._data: bytes | None = data
        #: The length of the body, which outlives the bytes (the front door and the log read it).
        self.size = len(data)

    def peek(self) -> bytes:
        """The bytes, still held here (what capture mode's record keeps a reference to)."""
        if self._data is None:
            raise RuntimeError("the request body was already taken")
        return self._data

    def take(self) -> bytes:
        """The bytes, handed over: this holder keeps no reference to them from now on."""
        data, self._data = self._data, None
        if data is None:
            raise RuntimeError("the request body was already taken")
        return data


def keep_request_body(request: web.Request, record: AccessRecord, body: RequestBody) -> None:
    """Let the access record hold the request body when, and only when, capture mode will record it.

    The record lives as long as the request, which aiohttp keeps across the keep-alive wait, and
    nothing reads a body from it but capture mode: the log line's ``in`` is the request's own
    byte count, never the body. Both handlers read the body after the sign-in check, so
    ``record.user`` says whose request this is; the body is kept for a mailbox capture mode
    records and for no one else. :func:`access_log_middleware` lets go of it once the exchange has
    been handed to the capture writer, which has its own reference."""
    capture = request.app.get(CAPTURE_KEY)
    if capture is not None and capture.wants(record.user):
        record.request_body = body.peek()


# CR, LF, NEL, LS, PS: removed outright (the forge-a-log-line characters).
_NEWLINES = str.maketrans("", "", "\r\n\x85\u2028\u2029")

# `<m:... ResponseClass="Error" ...>[<m:MessageText>..</m:MessageText>]<m:ResponseCode>X`
# -- every EWS response builder emits the code right after the class attribute
# (MessageText, when present, comes first). Errors only: a Success/Warning
# message's code is never collected.
_ERROR_CODE = re.compile(
    r'ResponseClass="Error"[^>]*>(?:<m:MessageText>[^<]*</m:MessageText>)?'
    r"<m:ResponseCode>(\w+)</m:ResponseCode>"
)
#: A response with thousands of identical error messages is not scanned to the end.
_MAX_ERROR_SCAN = 200


def sanitize(value: object, limit: int = VALUE_LIMIT) -> str:
    """A wire-sourced value made safe for a ``key=value`` log line.

    CR, LF, NEL (and U+2028/2029) are removed, every other control or
    non-printable character is dropped, whitespace becomes ``_`` and the result
    is cut to ``limit`` characters. ``None`` and an empty result are ``-``.
    """
    if value is None:
        return "-"
    text = str(value)[: limit * 4].translate(_NEWLINES)
    text = "".join("_" if ch.isspace() else ch for ch in text if ch.isprintable() or ch.isspace())
    return text[:limit] or "-"


def error_codes_from_envelope(xml: str, limit: int = MAX_LISTED) -> list[str]:
    """Distinct ``ResponseCode`` values of the ``ResponseClass="Error"`` messages in an
    EWS response envelope, in first-seen order, at most ``limit``."""
    codes: list[str] = []
    for scanned, match in enumerate(_ERROR_CODE.finditer(xml)):
        code = match.group(1)
        if code not in codes:
            codes.append(code)
            if len(codes) >= limit:
                break
        if scanned >= _MAX_ERROR_SCAN:
            break
    return codes


@dataclass(slots=True)
class StreamTee:
    """The chunks of a streamed response kept for capture mode (at most ``MAX_BODY_BYTES``)."""

    chunks: list[bytes] = field(default_factory=list)
    size: int = 0  # every byte written, kept or not
    kept: int = 0


@dataclass(slots=True)
class AccessRecord:
    """What the handlers learned about one request; the middleware renders it."""

    proto: str
    user: str | None = None
    #: The client address behind the trusted proxy (set by ``HttpAuthGuard``), else ``None``.
    ip: str | None = None
    cmd: str | None = None
    device_type: str | None = None
    device_id: str | None = None
    ver: str | None = None
    ops: list[str] = field(default_factory=list)
    error_codes: list[str] = field(default_factory=list)
    #: The request body once the handler has read it (a reference, not a copy), for capture mode to
    #: record: the EAS and EWS handlers set it only for a mailbox capture records
    #: (:func:`keep_request_body`), and a handler that reads the stream itself (Autodiscover, a body
    #: of at most 64 KiB) has no other way to hand it to the middleware. Never logged, and let go
    #: of by the middleware once the exchange has been handed to the capture writer.
    request_body: bytes | None = None
    #: Capture mode only: the chunks of a streamed response (see :func:`note_stream_chunk`).
    stream: StreamTee | None = None
    stream_declined: bool = False

    def add_errors(self, codes: Iterable[str]) -> None:
        """Remember EWS error ResponseCodes (distinct, capped)."""
        for code in codes:
            if code not in self.error_codes and len(self.error_codes) < MAX_LISTED:
                self.error_codes.append(code)

    def add_error(self, code: str) -> None:
        self.add_errors((code,))


#: aiohttp's request-mapping key for the per-request :class:`AccessRecord`. Newer
#: aiohttp wants a typed ``RequestKey`` (a plain str key draws a warning); the
#: project's floor (``aiohttp>=3.10``) predates it, hence the fallback.
_RECORD_KEY: Any = (
    web.RequestKey("pyexchangeserver.access_record", AccessRecord)
    if hasattr(web, "RequestKey")
    else "pyexchangeserver.access_record"
)


def access_record(request: web.Request) -> AccessRecord:
    """The request's :class:`AccessRecord`, for a handler to fill in.

    Without the middleware installed (a handler driven directly) this returns a
    detached record, so handlers never need to care.
    """
    record = request.get(_RECORD_KEY)
    return record if isinstance(record, AccessRecord) else AccessRecord(proto="-")


def note_stream_chunk(request: web.Request, data: bytes) -> None:
    """Remember one chunk of a streamed response for capture mode.

    Called by a streaming handler after each successful ``write``. A no-op unless the app has
    capture mode on AND the request authenticated as a capture mailbox (decided once, on the
    first chunk), so an ordinary stream pays one ``app.get`` per chunk.
    """
    capture = request.app.get(CAPTURE_KEY)
    if capture is None:
        return
    record = access_record(request)
    if record.stream is None:
        if record.stream_declined:
            return
        if not capture.wants(record.user):
            record.stream_declined = True
            return
        record.stream = StreamTee()
    tee = record.stream
    tee.size += len(data)
    if tee.kept < MAX_BODY_BYTES:
        piece = bytes(data[: MAX_BODY_BYTES - tee.kept])
        tee.chunks.append(piece)
        tee.kept += len(piece)


def _response_bytes(response: web.StreamResponse) -> int:
    """Body bytes of the response (before any transport compression)."""
    if isinstance(response, web.Response):
        body = response.body
        return len(body) if isinstance(body, bytes | bytearray | memoryview) else 0
    return response.body_length  # a finished StreamResponse (GetStreamingEvents)


def _format(
    record: AccessRecord, request: web.Request, status: int, started: float, out: int
) -> str:
    fields: list[tuple[str, str]] = [("proto", record.proto), ("user", sanitize(record.user))]
    if record.ip is not None:
        fields.append(("ip", sanitize(record.ip)))
    if record.proto == "EAS":
        fields += [
            ("cmd", sanitize(record.cmd)),
            ("device_type", sanitize(record.device_type)),
            ("device_id", sanitize(record.device_id)),
            ("ver", sanitize(record.ver)),
        ]
    elif record.proto == "EWS":
        ops = ",".join(sanitize(op) for op in record.ops[:MAX_LISTED])
        fields += [("op", ops or "-"), ("ver", sanitize(record.ver))]
        if record.error_codes:
            fields.append(("err", ",".join(sanitize(c) for c in record.error_codes)))
    declared = request.content_length
    # A request the client abandoned reports what actually arrived, not what it promised.
    received = (
        declared
        if declared is not None and status != STATUS_CLIENT_CLOSED
        else request.content.total_bytes
    )
    fields += [
        ("ua", sanitize(request.headers.get("User-Agent"), UA_LIMIT)),
        ("status", str(status)),
        ("ms", str(round((time.monotonic() - started) * 1000))),
        ("in", str(received)),
        ("out", str(out)),
    ]
    return " ".join(f"{key}={value}" for key, value in fields)


@web.middleware
async def access_log_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Write one ``pyexchangeserver.access`` INFO line per EAS/EWS/Autodiscover request."""
    proto = _PROTO_BY_PATH.get(request.path.lower())
    if proto is None:
        return await handler(request)
    record = AccessRecord(proto=proto)
    request[_RECORD_KEY] = record
    capture = request.app.get(CAPTURE_KEY)
    started_at = datetime.now(UTC) if capture is not None else None
    started = time.monotonic()
    status = 500  # what aiohttp answers if the handler raises something unexpected
    out = 0
    response: web.StreamResponse | None = None
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        status = exc.status
        response = exc  # an HTTPException is itself the response
        raise
    except ClientClosedRequestError:
        # The client hung up mid-request: there is nobody to answer. Hand aiohttp a response so it
        # does not log a handler fault; writing it to the dead transport fails quietly there.
        status = STATUS_CLIENT_CLOSED
        response = web.Response(status=status)
        return response
    except asyncio.CancelledError:
        status = STATUS_CLIENT_CLOSED
        raise
    else:
        status = response.status
        out = _response_bytes(response)
        return response
    finally:
        _emit(record, request, status, started, out)
        if capture is not None and started_at is not None:
            _capture(capture, record, request, response, status, started, started_at)
        # The request outlives its response (aiohttp keeps it across the keep-alive wait): what the
        # exchange took of the body is the capture writer's now, not the record's.
        record.request_body = None


def _emit(
    record: AccessRecord, request: web.Request, status: int, started: float, out: int
) -> None:
    """Render and log the line; a logging fault must never fail the request."""
    if not access_log.isEnabledFor(logging.INFO):
        return
    try:
        access_log.info("%s", _format(record, request, status, started, out))
    except Exception:  # noqa: BLE001 - observability must not turn into a 500
        access_log.warning("access log line could not be built", exc_info=True)


def _capture(
    capture: TrafficCapture,
    record: AccessRecord,
    request: web.Request,
    response: web.StreamResponse | None,
    status: int,
    started: float,
    started_at: datetime,
) -> None:
    """Snapshot the exchange for capture mode; a fault here must never fail the request.

    Only a request that authenticated as a capture mailbox and was not finally refused (a 401 --
    e.g. credentials that changed mid-request -- is never recorded). The snapshot is a handful
    of references; decoding, redaction and file I/O happen on the capture writer thread.
    """
    user = record.user
    if status == 401 or user is None or not capture.wants(user):
        return
    if status == STATUS_CLIENT_CLOSED and record.request_body is None:
        return  # a request whose body never arrived: nothing to record or to replay
    try:
        request_body = record.request_body
        response_body: bytes | None = None
        response_size = 0
        streamed = False
        if isinstance(response, web.Response):
            body = response.body
            if isinstance(body, bytes | bytearray | memoryview):
                response_body = bytes(body) if not isinstance(body, bytes) else body
                response_size = len(response_body)
        elif response is not None or record.stream is not None:
            # A streamed response (also one the client cut off: whatever was written is kept).
            streamed = True
            tee = record.stream
            if tee is not None:
                response_body = b"".join(tee.chunks)
                response_size = tee.size
        capture.submit(
            Exchange(
                mailbox=user,
                started_at=started_at,
                duration_ms=round((time.monotonic() - started) * 1000),
                proto=record.proto,
                method=request.method,
                path=request.path,
                query=request.rel_url.raw_query_string,
                status=status,
                user_agent=request.headers.get("User-Agent"),
                cmd=record.cmd,
                device_id=record.device_id,
                device_type=record.device_type,
                ver=record.ver,
                ops=list(record.ops),
                error_codes=list(record.error_codes),
                request_headers=pick_headers(request.headers, REQUEST_HEADER_ALLOW),
                response_headers=pick_headers(
                    response.headers if response is not None else {}, RESPONSE_HEADER_ALLOW
                ),
                request_body=request_body,
                request_size=len(request_body) if request_body is not None else 0,
                response_body=response_body,
                response_size=response_size,
                streamed=streamed,
            )
        )
    except Exception:  # noqa: BLE001 - observability must not turn into a 500
        access_log.warning("traffic capture snapshot failed", exc_info=True)


def route_pattern(request: web.Request) -> str:
    """The pattern of the route that matched (``/mail/message/{id}/body``), never the request's
    own path: path values are user data (ids, search terms, file names). ``-`` when no route
    matched (a 404/405: the path is whatever the client typed)."""
    resource = request.match_info.route.resource
    return resource.canonical if resource is not None else "-"


def web_access_log_middleware(guard: HttpAuthGuard | None = None) -> Any:
    """A middleware writing one ``pyexchangeserver.access`` line per web UI request.

    ``proto=WEB method=GET route=/mail/message/{id}/body user=- ip=203.0.113.9 status=200
    ms=12 out=1840``. The ``route`` is the matched route's pattern (:func:`route_pattern`);
    the path values, the query string and the headers never reach the line. ``user`` is
    whatever the handlers put on the request's :class:`AccessRecord` (``-`` until sign-in
    exists); ``ip`` is the client address behind the trusted proxies (``guard``) and is absent
    without one, as for EAS/EWS. Written from a ``finally``: a handler that raises still
    produces its line. The EAS/EWS/Autodiscover lines are untouched.
    """

    @web.middleware
    async def middleware(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        record = AccessRecord(proto="WEB")
        request[_RECORD_KEY] = record
        if guard is not None:
            record.ip = guard.client_address(request)
        started = time.monotonic()
        status = 500
        out = 0
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            status = exc.status
            raise
        except asyncio.CancelledError:
            status = STATUS_CLIENT_CLOSED
            raise
        else:
            status = response.status
            out = _response_bytes(response)
            return response
        finally:
            _emit_web(record, request, status, started, out)

    return middleware


def _emit_web(
    record: AccessRecord, request: web.Request, status: int, started: float, out: int
) -> None:
    if not access_log.isEnabledFor(logging.INFO):
        return
    try:
        fields = [
            ("proto", "WEB"),
            ("method", sanitize(request.method)),
            ("route", sanitize(route_pattern(request), 128)),
            ("user", sanitize(record.user)),
        ]
        if record.ip is not None:
            fields.append(("ip", sanitize(record.ip)))
        fields += [
            ("status", str(status)),
            ("ms", str(round((time.monotonic() - started) * 1000))),
            ("out", str(out)),
        ]
        access_log.info("%s", " ".join(f"{key}={value}" for key, value in fields))
    except Exception:  # noqa: BLE001 - observability must not turn into a 500
        access_log.warning("access log line could not be built", exc_info=True)


def install_access_log(app: web.Application) -> None:
    """Add the access-log middleware to ``app`` (idempotent).

    Called by every builder that serves one of the three endpoints, so the app
    ``__main__`` serves (EAS with Autodiscover and EWS mounted on it) and each
    standalone test app are covered exactly once.
    """
    if access_log_middleware not in app.middlewares:
        app.middlewares.append(access_log_middleware)
