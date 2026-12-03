"""An in-process fake rspamd for the content-spam-filtering tests.

One aiohttp server plays both of rspamd's HTTP faces -- the normal worker's ``/checkv2`` and the
controller's ``/learnspam`` / ``/learnham`` -- and records every request, so a test asserts on what
the mail server sent (headers, body) as well as on what it did with the answer. The answer is
chosen per request body: ``marks`` maps a byte marker found in the message to an action (the real
GTUBE string would do the same job against real rspamd), everything else gets ``default``.

    async with FakeRspamd() as fake:
        fake.marks[b"BUY-NOW"] = ("add header", 7.4)
        client = RspamdClient(fake.url, password="learn-pass")
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from types import TracebackType
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict

from pyexchangeserver.rspamd import RspamdClient


@dataclass
class Recorded:
    """One request the fake saw."""

    path: str
    headers: CIMultiDict[str]
    body: bytes


class FakeRspamd:
    def __init__(self) -> None:
        self.requests: list[Recorded] = []
        #: The answer for a message no mark matches: ``(action, score)``.
        self.default: tuple[str, float] = ("no action", 0.3)
        #: ``marker in message body`` -> ``(action, score)``; the first matching mark wins.
        self.marks: dict[bytes, tuple[str, float]] = {}
        #: HTTP status of ``/checkv2`` replies (anything but 200 is a failure to the client).
        self.status = 200
        #: Overrides the JSON reply entirely when set (a malformed body, an unknown action ...).
        self.raw: bytes | None = None
        #: ``messages.smtp_message`` of the reply (the text rspamd wants a deferral answered with);
        #: ``None`` = the reply has no ``messages`` at all.
        self.message: str | None = None
        #: Seconds ``/checkv2`` waits before answering (to provoke a client timeout).
        self.delay = 0.0
        #: HTTP status of the learn endpoints.
        self.learn_status = 200
        #: While set and not yet ``set()``, a learn request is recorded and then held -- proof a
        #: client answer does not wait for the learning.
        self.learn_gate: asyncio.Event | None = None
        self._server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/checkv2", self._check)
        app.router.add_post("/learnspam", self._learn)
        app.router.add_post("/learnham", self._learn)
        return app

    # -- lifecycle ----------------------------------------------------------------------------

    async def __aenter__(self) -> FakeRspamd:
        await self._server.start_server()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def stop(self) -> None:
        """Stop answering (idempotent): later requests are refused at the connection."""
        await self._server.close()

    @property
    def url(self) -> str:
        """The base URL both endpoints answer on."""
        return str(self._server.make_url("")).rstrip("/")

    def client(self, **kwargs: Any) -> RspamdClient:
        """A client of this fake for BOTH faces. Always build clients through this: a client given
        only ``url`` derives its controller at port 11334 of the same host, which on a box that
        runs a real rspamd is the real controller."""
        return RspamdClient(self.url, controller_url=self.url, **kwargs)

    # -- what the tests read ------------------------------------------------------------------

    def calls(self, path: str) -> list[Recorded]:
        return [r for r in self.requests if r.path == path]

    @property
    def checks(self) -> list[Recorded]:
        return self.calls("/checkv2")

    @property
    def learned_spam(self) -> list[Recorded]:
        return self.calls("/learnspam")

    @property
    def learned_ham(self) -> list[Recorded]:
        return self.calls("/learnham")

    # -- handlers -----------------------------------------------------------------------------

    async def _record(self, request: web.Request) -> bytes:
        body = await request.read()
        self.requests.append(Recorded(request.path, request.headers.copy(), body))
        return body

    async def _check(self, request: web.Request) -> web.Response:
        body = await self._record(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.raw is not None:
            return web.Response(body=self.raw, status=self.status)
        action, score = self.default
        for marker, verdict in self.marks.items():
            if marker in body:
                action, score = verdict
                break
        reply: dict[str, Any] = {
            "is_skipped": False,
            "score": score,
            "required_score": 15.0,
            "action": action,
            "symbols": {},
            "message-id": "fake",
        }
        if self.message is not None:
            reply["messages"] = {"smtp_message": self.message}
        return web.Response(
            text=json.dumps(reply), status=self.status, content_type="application/json"
        )

    async def _learn(self, request: web.Request) -> web.Response:
        await self._record(request)
        if self.learn_gate is not None:
            await self.learn_gate.wait()
        return web.json_response({"success": self.learn_status < 300}, status=self.learn_status)
