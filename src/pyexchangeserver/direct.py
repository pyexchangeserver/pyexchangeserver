"""Direct mode: no reverse proxy in front.

* :class:`HostDispatchRunner`: ONE listener serving two applications, chosen per request by the
  ``Host`` header. The web host goes to the web app, anything else (or no Host) to the protocol
  app. Each application keeps its own middlewares, routing, startup/cleanup hooks and body limit
  (``client_max_size``) because each is still set up by its own ``AppRunner``; this runner only
  chooses which one handles a request.
* :func:`acme_app`: the port-80 application. ``/.well-known/acme-challenge/<token>`` is answered
  by a :class:`~pyexchangeserver.adminops.acme.ChallengeResponder`; everything else is redirected
  to https.
* :func:`serve_direct`: starts both listeners and runs until SIGINT / SIGTERM.

aiohttp internals relied on (aiohttp 3.14; pinned by the lock file, re-checked by the tests):

1. ``AppRunner.server`` is a ``web_server.Server`` whose ``request_handler`` and
   ``request_factory`` attributes are the application's own ``_handle`` and ``_make_request``
   (what ``AppRunner`` builds). Those two attributes are read, never changed.
2. ``Server(handler, request_factory=..., **kwargs)`` is the protocol factory ``TCPSite`` accepts,
   and a request is a ``MutableMapping`` (``request[key] = ...``), which carries the choice of
   application from the request factory to the handler.
3. ``BaseRunner``'s abstract ``_make_server`` and ``_cleanup_server`` (its documented extension
   points for a custom runner) and the ``shutdown`` hook.

4. ``Server.connection_made`` / ``connection_lost`` (called by each ``RequestHandler`` as its
   connection opens and ends) are overridden by :class:`CappedServer`, which refuses a connection
   past a cap; and ``RequestHandler``'s ``keepalive_timeout`` keyword, which is the only timer on a
   connection that has sent nothing (aiohttp has no header-read timeout).

Nothing is patched.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import signal
import ssl
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from aiohttp import web
from aiohttp.abc import AbstractStreamWriter
from aiohttp.http_parser import RawRequestMessage
from aiohttp.streams import StreamReader
from aiohttp.web_protocol import RequestHandler
from aiohttp.web_request import BaseRequest
from aiohttp.web_runner import BaseRunner
from aiohttp.web_server import Server

from .adminops.acme import ChallengeResponder

log = logging.getLogger(__name__)

#: Seconds a connection may sit with no request in progress, or with half a request sent: aiohttp's
#: own default for a bare ``Server`` is 3630 (``web.run_app`` says 75), and no timer on a
#: connection that sent nothing is shorter, so an idle one lived an hour.
IDLE_TIMEOUT = 75.0
#: Seconds a client gets to finish the TLS handshake (asyncio's default is 60), as the implicit-TLS
#: mail port does: a real client takes milliseconds.
TLS_HANDSHAKE_TIMEOUT = 10.0
#: Open connections in all, over every listener of the process (about 300 KiB each with TLS: 512
#: are about 150 MiB), and per client address (IPv6 by /64). Real use is a handful of devices
#: per household, each holding a few connections. ``Config.http_max_connections`` /
#: ``http_max_connections_per_address`` tune them.
DEFAULT_MAX_CONNECTIONS = 512
DEFAULT_MAX_PER_ADDRESS = 64

ACME_RESPONDER_KEY = web.AppKey("acme_responder", ChallengeResponder)
_CHOSEN = web.RequestKey("direct_chosen", Server)  # which application serves this request


def host_name(header: str | None) -> str:
    """The lower-case host of a ``Host`` header without its port ("" when absent)."""
    if not header:
        return ""
    value = header.strip().lower()
    if value.startswith("["):  # [v6]:port
        return value[1 : value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _peer_key(transport: asyncio.BaseTransport) -> str | None:
    """The client a connection counts against: its address, an IPv6 one by /64 (a routed /64 is
    the end-site allocation, so per-address keys would be dodged for free)."""
    peer = transport.get_extra_info("peername")
    if not (isinstance(peer, tuple) and peer):
        return None
    try:
        address = ipaddress.ip_address(str(peer[0]).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


class ConnectionCap:
    """How many connections may be open at once, in all and per client address.

    One instance is shared by the listeners of a process (443 and 80), so the ceiling is the
    process's. A connection over a cap is aborted as it opens (no reply: it would cost what the
    cap protects), and its end gives nothing back."""

    def __init__(
        self, total: int = DEFAULT_MAX_CONNECTIONS, per_address: int = DEFAULT_MAX_PER_ADDRESS
    ) -> None:
        self.total, self.per_address = total, per_address
        self._open: dict[RequestHandler, str | None] = {}
        self._per_address: dict[str, int] = {}

    @property
    def open(self) -> int:
        return len(self._open)

    def admit(self, handler: RequestHandler, transport: asyncio.BaseTransport) -> bool:
        key = _peer_key(transport)
        if len(self._open) >= self.total or (
            key is not None and self._per_address.get(key, 0) >= self.per_address
        ):
            return False
        self._open[handler] = key
        if key is not None:
            self._per_address[key] = self._per_address.get(key, 0) + 1
        return True

    def release(self, handler: RequestHandler) -> None:
        if handler not in self._open:
            return  # one that was refused
        key = self._open.pop(handler)
        if key is not None:
            left = self._per_address.get(key, 0) - 1
            if left > 0:
                self._per_address[key] = left
            else:
                self._per_address.pop(key, None)


class CappedServer(Server):
    """aiohttp's ``Server`` that refuses a connection past a :class:`ConnectionCap`."""

    def __init__(self, *args: Any, cap: ConnectionCap, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cap = cap

    def connection_made(self, handler: RequestHandler, transport: asyncio.Transport) -> None:
        super().connection_made(handler, transport)  # its end is always reported, so keep it paired
        if not self._cap.admit(handler, transport):
            log.info("HTTP connection refused: too many connections")
            transport.abort()

    def connection_lost(self, handler: RequestHandler, exc: BaseException | None = None) -> None:
        self._cap.release(handler)
        super().connection_lost(handler, exc)


class TlsTCPSite(web.TCPSite):
    """aiohttp's ``TCPSite`` with a TLS handshake timeout (:data:`TLS_HANDSHAKE_TIMEOUT`); the site
    has no such setting, and ``loop.create_server`` waits 60 s for a handshake otherwise."""

    async def start(self) -> None:
        await web.BaseSite.start(self)
        server = self._runner.server
        assert server is not None
        self._server = await asyncio.get_running_loop().create_server(
            server,
            self._host,
            self._port,
            ssl=self._ssl_context,
            backlog=self._backlog,
            reuse_address=self._reuse_address,
            reuse_port=self._reuse_port,
            ssl_handshake_timeout=TLS_HANDSHAKE_TIMEOUT if self._ssl_context else None,
        )
        self._bound_port = (
            self._server.sockets[0].getsockname()[1] if self._server.sockets else self._port
        )


class CappedRunner(BaseRunner):
    """A runner for ONE application whose listener is a :class:`CappedServer`, and whose idle
    connections are let go after ``keepalive_timeout`` (see :data:`IDLE_TIMEOUT`)."""

    def __init__(
        self,
        app: web.Application,
        cap: ConnectionCap,
        *,
        shutdown_timeout: float = 60.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(shutdown_timeout=shutdown_timeout, **kwargs)
        self._cap = cap
        self._app_runner = web.AppRunner(app, shutdown_timeout=shutdown_timeout, access_log=None)

    async def _make_server(self) -> Server:
        await self._app_runner.setup()
        inner = self._app_runner.server
        assert inner is not None
        return CappedServer(
            inner.request_handler,
            request_factory=inner.request_factory,
            access_log=None,
            cap=self._cap,
            **self._kwargs,
        )

    async def shutdown(self) -> None:
        await self._app_runner.shutdown()

    async def _cleanup_server(self) -> None:
        await self._app_runner.cleanup()


class HostDispatchRunner(BaseRunner):
    """A runner for two applications behind one listener, chosen by Host."""

    def __init__(
        self,
        protocol_app: web.Application,
        web_app: web.Application,
        web_host: str,
        *,
        shutdown_timeout: float = 60.0,
        cap: ConnectionCap | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(shutdown_timeout=shutdown_timeout, **kwargs)
        self._cap = cap or ConnectionCap()
        self._web_host = web_host.strip().rstrip(".").lower()
        # access_log=None: both applications write their own access-log line (accesslog.py).
        self._protocol_runner = web.AppRunner(
            protocol_app, shutdown_timeout=shutdown_timeout, access_log=None
        )
        self._web_runner = web.AppRunner(
            web_app, shutdown_timeout=shutdown_timeout, access_log=None
        )

    async def _make_server(self) -> Server:
        # Each application starts (hooks run, router frozen) exactly as it would alone. The web
        # app first would bind nothing; the protocol app's hook binds SMTP, so it goes first, as
        # in the single-listener layout (web listener appended after it).
        await self._protocol_runner.setup()
        try:
            await self._web_runner.setup()
        except BaseException:
            await self._protocol_runner.cleanup()
            raise
        protocol, web_server = self._protocol_runner.server, self._web_runner.server
        assert protocol is not None and web_server is not None
        servers = {"protocol": protocol, "web": web_server}

        def choose(message: RawRequestMessage) -> Server:
            if host_name(message.headers.get("Host")) == self._web_host:
                return servers["web"]
            return servers["protocol"]

        def make_request(
            message: RawRequestMessage,
            payload: StreamReader,
            protocol_: RequestHandler,
            writer: AbstractStreamWriter,
            task: asyncio.Task[None],
        ) -> BaseRequest:
            server = choose(message)
            request = server.request_factory(message, payload, protocol_, writer, task)
            request[_CHOSEN] = server
            return request

        async def handle(request: BaseRequest) -> web.StreamResponse:
            server: Server = request[_CHOSEN]
            return await server.request_handler(request)

        return CappedServer(
            handle, request_factory=make_request, access_log=None, cap=self._cap, **self._kwargs
        )

    async def shutdown(self) -> None:
        await self._web_runner.shutdown()  # the web UI's streams end first
        await self._protocol_runner.shutdown()

    async def _cleanup_server(self) -> None:
        await self._web_runner.cleanup()
        await self._protocol_runner.cleanup()


def https_location(request: web.Request, https_port: int) -> str:
    """Where a plain-HTTP request goes on HTTPS. A ``Host`` without a port means the client used
    the standard port 80, so it goes to the standard 443 whatever port the server listens on
    (Docker publishes 80 and 443 on the container's 8080 and 8443). Only a client that named a
    port is sent to the listener's own HTTPS port."""
    raw = (request.headers.get("Host") or "").strip()
    host = host_name(raw) or "localhost"
    shown = f"[{host}]" if ":" in host else host
    named_port = raw.rsplit("]", 1)[-1] if raw.startswith("[") else raw
    port = https_port if ":" in named_port else 443
    suffix = "" if port == 443 else f":{port}"
    return f"https://{shown}{suffix}{request.raw_path}"


def acme_app(responder: ChallengeResponder, https_port: int = 443) -> web.Application:
    """The port-80 application: ACME answers, and a redirect to https for everything else."""

    async def redirect(request: web.Request) -> web.Response:
        if request.method not in ("GET", "HEAD"):
            return web.Response(status=405, headers={"Allow": "GET, HEAD"})
        raise web.HTTPPermanentRedirect(https_location(request, https_port))

    app = web.Application(client_max_size=1024)
    app.router.add_get("/.well-known/acme-challenge/{token}", responder.aiohttp_handler)
    app.router.add_route("*", "/{tail:.*}", redirect)
    return app


def _say_that_it_ended(task: asyncio.Task[None]) -> None:
    """A background task runs as long as the server does. One that ended by itself kept its error
    for whoever awaits it, which is the shutdown, weeks later and without a word."""
    if not task.cancelled():
        log.error(
            "a background task has ended and starts again only with the server",
            exc_info=task.exception(),
        )


async def serve_direct(
    protocol_app: web.Application,
    web_app: web.Application,
    *,
    web_host: str,
    hosts: tuple[str, ...],
    https_port: int,
    http_port: int,
    ssl_context: ssl.SSLContext,
    responder: ChallengeResponder,
    shutdown_timeout: float,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    max_per_address: int = DEFAULT_MAX_PER_ADDRESS,
    idle_timeout: float = IDLE_TIMEOUT,
    stop: asyncio.Event | None = None,
    ready: asyncio.Event | None = None,
    background: Sequence[Callable[[], Coroutine[Any, Any, None]]] = (),
) -> None:
    """Run both listeners until ``stop`` is set (default: SIGINT / SIGTERM). A bind failure
    raises, as it does for the single-listener layout. Each ``background`` coroutine function
    (the daily certificate renewal) runs as a task while the listeners do, and is cancelled with
    them."""
    loop = asyncio.get_running_loop()
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop.set)
    cap = ConnectionCap(max_connections, max_per_address)
    main = HostDispatchRunner(
        protocol_app,
        web_app,
        web_host,
        shutdown_timeout=shutdown_timeout,
        cap=cap,
        keepalive_timeout=idle_timeout,
    )
    plain = CappedRunner(
        acme_app(responder, https_port),
        cap,
        shutdown_timeout=shutdown_timeout,
        keepalive_timeout=idle_timeout,
    )
    tasks: list[asyncio.Task[None]] = []
    try:
        await main.setup()
        await plain.setup()
        for host in hosts:
            await TlsTCPSite(main, host, https_port, ssl_context=ssl_context).start()
            await web.TCPSite(plain, host, http_port).start()
        tasks = [asyncio.create_task(job()) for job in background]
        for task in tasks:
            task.add_done_callback(_say_that_it_ended)
        if ready is not None:
            ready.set()
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await plain.cleanup()
        await main.cleanup()
