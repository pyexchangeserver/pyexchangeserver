"""The front door.

A request body is read into memory before a worker takes it, and EAS decodes a second copy before
the write lock, so several large sends waiting behind one could together pass
the service's memory cap. From ``HUGE_SEND_BYTES`` (16 MiB) a request now reads its body only when
no other such request is in progress: ONE turn for the process, shared by EAS, EWS and the web,
taken after the sign-in check (for the web, after the session check) and held until the response
is computed. A request that waits simply waits; it is never refused. These tests lower the
threshold (``httpguard.HUGE_REQUEST_BYTES``) to a few KB and pin:

* the order: the second request's body is read only after the first request's response is computed,
  for EAS and EWS in any pairing, and for the web (an upload, a form, and EAS beside the web);
* that a request waits on the event loop: no worker of the default executor is taken while it waits,
  and its body is not taken into memory while it does (TCP pushes back);
* that nothing else is held up: a small request, an unauthenticated one (401, body unread);
* that a request with no Content-Length counts as large, and a request with no body does not;
* that a request of unknown size (chunked, compressed) gives the turn back as soon as its body
  is in and is small -- a long poll sent so (a Ping, a GetStreamingEvents) does not hold it for its
  whole wait -- and keeps it to the end when the body turns out huge;
* that the turn is given back when the handler fails, when the client goes away mid-body, and when
  the client of a waiting request leaves;
* the pieces: the turn itself (one at a time, in order, cancellation, a new event loop), the size a
  request declares, and the default threshold.

The turns are two, as many as there are large-send slots. This file was written
for one and pins the order of one: an autouse fixture sets ``httpguard.HUGE_REQUESTS_AT_ONCE`` to 1
for every test in it, and no assertion changed. ``tests/sending/test_two_slots.py`` pins
the default, two, and a third request's wait through the transports.

Servers are run the way ``web.run_app`` runs them (an ``AppRunner`` on a real socket with
``handler_cancellation`` off) unless a test says otherwise; the clients are the protocol clients of
``src/`` or raw sockets. Names the change adds are imported where they are used, so that each test
fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import logging
import re
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp import ClientSession, FormData, web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.ping import PINGS_KEY
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.store import (
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory, WebHarness

PASSWORD = "pw"
USERS = ("alice", "bob", "carol", "dave")
#: The threshold the tests lower the front door to, and a request "just over" it.
THRESHOLD = 24_000
BIG = THRESHOLD + 2_000
#: A parked request lets go by itself after this long, so that a failing test never hangs the suite.
PARK_LIMIT = 30.0
#: How long a request that must NOT have been read is watched (it is on its way within a few ms).
GRACE = 0.3
#: The time a request that is let through is given to finish.
PATIENCE = 20.0


def _address(name: str) -> str:
    return f"{name}@example.com"


def _basic(name: str, password: str = PASSWORD) -> dict[str, str]:
    token = base64.b64encode(f"{_address(name)}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _who_from_auth(header: str | None) -> str:
    """The local part of the user an ``Authorization: Basic`` header names (``-`` for none)."""
    if not header or not header.startswith("Basic "):
        return "-"
    try:
        user = base64.b64decode(header[6:]).decode().partition(":")[0]
    except ValueError:
        return "-"
    return user.partition("@")[0] or "-"


def _who(request: web.BaseRequest) -> str:
    """The name a test gave a request: ``X-Test-Id`` (the web's), else its Basic user."""
    return request.headers.get("X-Test-Id") or _who_from_auth(request.headers.get("Authorization"))


def _message(name: str, size: int) -> bytes:
    """A plain-text message of about ``size`` bytes from ``name`` to someone on another server (it
    is queued for relay and goes nowhere)."""
    head = (
        f"From: {_address(name)}\r\nTo: far@remote.example\r\nSubject: front door\r\n"
        "Date: Mon, 26 Oct 2026 10:00:00 +0000\r\n"
        f"Message-ID: <{uuid4().hex}@example.com>\r\n"
        "Content-Type: text/plain; charset=us-ascii\r\n\r\n"
    ).encode()
    return head + (b"x" * 76 + b"\r\n") * max((size - len(head)) // 78, 1)


async def until(condition: Callable[[], bool], what: str, timeout: float = PATIENCE) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


async def must_finish(task: asyncio.Task[Any], what: str, seconds: float = 10.0) -> None:
    """``task`` is done within ``seconds`` (a request that waits for a turn it should not is a
    failure here, not a hang); an error of its own is raised."""
    done, _ = await asyncio.wait({task}, timeout=seconds)
    assert done, f"{what} was still waiting after {seconds:.0f} s"
    task.result()


@pytest.fixture(autouse=True)
def _one_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door has TWO turns; every test here was written for one,
    and pins the order of one. (``FrontDoor`` reads the number when its turns are first needed.)"""
    from pyexchangeserver import httpguard

    monkeypatch.setattr(httpguard, "HUGE_REQUESTS_AT_ONCE", 1)


# --------------------------------------------------------------------------- #
# The lab: a recorder of what the server did, and the servers
# --------------------------------------------------------------------------- #


class _AccessLines(logging.Handler):
    """The access line of a finished EAS/EWS request as an event: ``answered:<who>:<status>``. It is
    written by the middleware right after the handler has returned its response."""

    def __init__(self, lab: Lab) -> None:
        super().__init__(logging.INFO)
        self._lab = lab

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if not text.startswith(("proto=EAS", "proto=EWS")):
            return
        user = re.search(r"\buser=(\S+)", text)
        status = re.search(r"\bstatus=(\d+)", text)
        if user and status:
            self._lab.note(f"answered:{user.group(1).partition('@')[0]}:{status.group(1)}")


@dataclass
class Rig:
    """EAS and EWS on one app, served on a real loopback socket."""

    port: int
    session: ClientSession
    factory: sessionmaker[Session]
    runner: web.AppRunner
    listener: socket.socket
    engines: list[Engine]
    app: web.Application

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def eas(self, name: str, http: Any = None) -> EasClient:
        return EasClient(
            http or self.session,
            username=_address(name),
            password=PASSWORD,
            device_id=name,
            base_url=self.url,
        )

    def ews(self, name: str, http: Any = None) -> EwsClient:
        return EwsClient(
            http or self.session, username=_address(name), password=PASSWORD, base_url=self.url
        )

    def eas_path(self, command: str = "Sync") -> str:
        query = build_base64_query(
            EasQuery(command=command, device_id="raw", device_type="T", protocol_version="16.1")
        )
        return f"{EAS_PATH}?{quote(query, safe='')}"

    async def close(self) -> None:
        await self.session.close()
        await self.runner.cleanup()
        self.listener.close()
        for engine in self.engines:
            engine.dispose()


class Lab:
    """What a test needs: the threshold lowered, a fresh turn, the recorder, the servers.

    ``events`` is the server's story in order, written from the event loop and the worker threads:
    ``signed-in:<who>`` (the sign-in check passed), ``read-start:<who>`` / ``read-end:<who>`` (the
    body is taken), ``process-start:<who>`` / ``process-end:<who>`` (the handler's work, in a
    worker thread), ``parked:<who>`` and ``answered:<who>:<status>``. A request named in ``park``
    stops at ``process-start`` until ``release`` is set, with the turn (if it holds it) in hand; one
    named in ``fail`` raises there."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.events: list[str] = []
        self.release = threading.Event()
        self.park: set[str] = set()
        self.parked: set[str] = set()
        self.fail: set[str] = set()
        self.requests: dict[str, web.BaseRequest] = {}
        self._tasks: list[asyncio.Task[Any]] = []
        self._rigs: list[Rig] = []
        self._handler = _AccessLines(self)
        self._access = logging.getLogger("pyexchangeserver.access")
        self._access_level = self._access.level
        self._install(monkeypatch)

    # -- what the server did ----------------------------------------------------------------

    def note(self, event: str) -> None:
        self.events.append(event)

    def seen(self, event: str) -> bool:
        return event in self.events

    def before(self, first: str, second: str) -> bool:
        return (
            first in self.events
            and second in self.events
            and (self.events.index(first) < self.events.index(second))
        )

    def story(self) -> str:
        return " | ".join(self.events)

    def hold(self, who: str) -> None:
        if who in self.fail:
            raise RuntimeError(f"the handler of {who} failed (a test)")
        if who in self.park:
            self.parked.add(who)
            self.note(f"parked:{who}")
            self.release.wait(PARK_LIMIT)

    # -- the world --------------------------------------------------------------------------

    def _install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pyexchangeserver import httpguard
        from pyexchangeserver.eas import transport as eas_transport
        from pyexchangeserver.ews import transport as ews_transport
        from pyexchangeserver.httpguard import HttpAuthGuard
        from pyexchangeserver.web.apps.mail import drafts
        from pyexchangeserver.web.core.sessions import SessionManager

        lab = self
        # The seam, and a turn that no earlier test has left held or bound to its event loop.
        monkeypatch.setattr(httpguard, "HUGE_REQUEST_BYTES", THRESHOLD)
        monkeypatch.setattr(httpguard, "FRONT_DOOR", httpguard.FrontDoor())

        # The body being taken: aiohttp's own reader (the web's forms read through it), once per
        # request (the CSRF check's second look finds it cached), and a multipart upload. (EAS and
        # EWS read the stream themselves: see ``noting_the_read`` below.)
        original_read = web.BaseRequest.read

        async def read(request: web.BaseRequest) -> bytes:
            if request._read_bytes is not None:
                return await original_read(request)
            who = _who(request)
            lab.note(f"read-start:{who}")
            try:
                return await original_read(request)
            finally:
                lab.note(f"read-end:{who}")

        monkeypatch.setattr(web.BaseRequest, "read", read)

        # EAS and EWS take their body through the project's own read of the stream, which does not
        # go through ``BaseRequest.read`` (nothing is cached on the request, and
        # the copy aiohttp makes at the end of a read is not made): noted at the same two moments.
        def noting_the_read(module: Any) -> None:
            original_body = module.read_request_body

            async def read_request_body(request: web.BaseRequest) -> bytes:
                who = _who(request)
                lab.note(f"read-start:{who}")
                try:
                    return await original_body(request)
                finally:
                    lab.note(f"read-end:{who}")

            monkeypatch.setattr(module, "read_request_body", read_request_body)

        noting_the_read(eas_transport)
        noting_the_read(ews_transport)
        original_multipart = web.BaseRequest.multipart

        async def multipart(request: web.BaseRequest) -> Any:
            lab.note(f"read-start:{_who(request)}")
            return await original_multipart(request)

        monkeypatch.setattr(web.BaseRequest, "multipart", multipart)

        # The request objects of the credential check (what has arrived of a waiting request).
        original_turn = HttpAuthGuard.turn

        def turn(guard: HttpAuthGuard, request: web.Request, *args: Any) -> Any:
            lab.requests[_who(request)] = request
            return original_turn(guard, request, *args)

        monkeypatch.setattr(HttpAuthGuard, "turn", turn)

        # The sign-in check of EAS and EWS, and the session check of the web.
        for module in (eas_transport, ews_transport):
            original_check = module.check_credentials

            def check(
                reader: Any, cache: Any, auth_header: str | None, _original: Any = original_check
            ) -> str:
                result = _original(reader, cache, auth_header)
                lab.note(f"signed-in:{_who_from_auth(auth_header)}")
                return result

            monkeypatch.setattr(module, "check_credentials", check)
        original_load = SessionManager._load

        async def load(manager: SessionManager, request: web.Request) -> Any:
            result = await original_load(manager, request)
            if request.headers.get("X-Test-Id"):
                lab.note(f"signed-in:{_who(request)}")
            return result

        monkeypatch.setattr(SessionManager, "_load", load)

        # The handler's work: EAS and EWS in their worker thread, the web's upload in its own.
        def wrap(module: Any, name: str, auth_index: int) -> None:
            original = getattr(module, name)

            def wrapper(*args: Any, **kwargs: Any) -> Any:
                who = _who_from_auth(args[auth_index])
                lab.note(f"process-start:{who}")
                try:
                    lab.hold(who)
                    return original(*args, **kwargs)
                finally:
                    lab.note(f"process-end:{who}")

            monkeypatch.setattr(module, name, wrapper)

        wrap(eas_transport, "_process_command", 3)
        wrap(ews_transport, "_process_request", 2)
        original_add_file = drafts.add_file

        def add_file(*args: Any, **kwargs: Any) -> Any:
            who = str(kwargs["name"]).partition(".")[0]  # an upload named "A.bin" is A's
            lab.note(f"process-start:{who}")
            try:
                lab.hold(who)
                return original_add_file(*args, **kwargs)
            finally:
                lab.note(f"process-end:{who}")

        monkeypatch.setattr(drafts, "add_file", add_file)
        # A form save is parked in the first step its route runs (``read_save``,
        # which ``save_draft`` also runs first).
        original_read_save = drafts.read_save

        def read_save(*args: Any, **kwargs: Any) -> Any:
            who = "form-" + str(args[3].subject).rsplit(" ", 1)[-1]  # "front door P" is form-P's
            lab.note(f"process-start:{who}")
            try:
                lab.hold(who)
                return original_read_save(*args, **kwargs)
            finally:
                lab.note(f"process-end:{who}")

        monkeypatch.setattr(drafts, "read_save", read_save)

        self._access.setLevel(logging.INFO)
        self._access.addHandler(self._handler)

    async def serve(self, *, cancel: bool = False) -> Rig:
        """EAS and EWS (alice, bob, carol and dave), as ``__main__`` builds them. ``cancel`` is the
        runner's ``handler_cancellation``: off as ``web.run_app`` has it, on as aiohttp's test
        server has it (a handler is cancelled when its client goes away)."""
        directory = self.tmp_path / f"rig{len(self._rigs)}"
        directory.mkdir()
        url = f"sqlite+pysqlite:///{directory / 'door.db'}"
        engine = create_db_engine(url)
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            for name in USERS:
                create_user(session, _address(name), PASSWORD, display_name=name)
        read_engine = create_read_only_engine(url)
        read_factory = create_read_session_factory(read_engine)
        app = build_eas_app(factory, read_factory=read_factory)
        add_ews_routes(app, factory, read_factory=read_factory)
        runner = web.AppRunner(
            app, handler_cancellation=cancel, shutdown_timeout=1.0, access_log=None
        )
        await runner.setup()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        await web.SockSite(runner, listener).start()
        rig = Rig(
            listener.getsockname()[1],
            ClientSession(),
            factory,
            runner,
            listener,
            [read_engine, engine],
            app,
        )
        self._rigs.append(rig)
        return rig

    def spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.append(task)
        return task

    async def close(self) -> None:
        self.release.set()  # whatever a failed test left parked goes
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for rig in self._rigs:
            await rig.close()
        self._access.removeHandler(self._handler)
        self._access.setLevel(self._access_level)


@pytest_asyncio.fixture
async def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Lab]:
    """Request ``lab`` AFTER ``make_web``: it is then torn down first, and lets go of what a
    failed test left parked before the web server waits for its handlers."""
    made = Lab(tmp_path, monkeypatch)
    try:
        yield made
    finally:
        await made.close()


# --------------------------------------------------------------------------- #
# What clients send
# --------------------------------------------------------------------------- #


async def eas_send(rig: Rig, name: str, size: int = BIG, http: Any = None) -> None:
    """A real SendMail of a message of about ``size`` bytes."""
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text=uuid4().hex))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=_message(name, size)))
    assert await rig.eas(name, http).send("SendMail", request) is None


async def ews_send(rig: Rig, name: str, size: int = BIG, http: Any = None) -> None:
    """A real CreateItem SendOnly of a message of about ``size`` bytes."""
    (answer,) = await rig.ews(name, http).create_item("SendOnly", mime=_message(name, size))
    assert answer.get("ResponseClass") == "Success"


async def eas_small(rig: Rig, name: str, http: Any = None) -> None:
    assert (await rig.eas(name, http).folder_sync()).tag == "FolderSync"


async def ews_small(rig: Rig, name: str, http: Any = None) -> None:
    (answer,) = await rig.ews(name, http).get_folder("inbox")
    assert answer.get("ResponseClass") == "Success"


SENDS = {"eas": eas_send, "ews": ews_send}
SMALLS = {"eas": eas_small, "ews": ews_small}


class ChunkedHttp:
    """The client of ``EasClient`` / ``EwsClient`` that sends every body chunked (no Length)."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def post(self, url: str, *, data: bytes, headers: dict[str, str]) -> Any:
        async def pieces() -> AsyncIterator[bytes]:
            for start in range(0, len(data), 4096):
                yield data[start : start + 4096]

        return await self._session.post(url, data=pieces(), headers=headers)


class GzipHttp:
    """The client that compresses every body: its Content-Length is the compressed size."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def post(self, url: str, *, data: bytes, headers: dict[str, str]) -> Any:
        return await self._session.post(
            url, data=gzip.compress(data), headers={**headers, "Content-Encoding": "gzip"}
        )


async def raw_post(
    port: int, path: str, headers: dict[str, str], sent: bytes = b""
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """The head of a POST and the first ``sent`` bytes of its body, on a connection of its own."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    head = ["POST " + path + " HTTP/1.1", "Host: front-door.test"]
    head += [f"{name}: {value}" for name, value in headers.items()]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + sent)
    await writer.drain()
    return reader, writer


async def status_of(reader: asyncio.StreamReader, timeout: float = 5.0) -> int:
    """The status of the answer on a connection (a server that is still waiting is a timeout)."""
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    return int(raw.split(b" ", 2)[1])


def port_of(client: TestClient) -> int:
    """The loopback port a test client's server listens on."""
    server = client.server
    assert isinstance(server, TestServer) and server.port is not None
    return server.port


def queued(rig: Rig) -> int:
    """Messages waiting for relay: one per real send that went through."""
    with session_scope(rig.factory) as session:
        return session.scalar(select(func.count()).select_from(OutboundMessage)) or 0


def inbox_fid(rig: Rig, name: str) -> str:
    """The folder id of ``name``'s Inbox (what a Ping watches)."""
    with session_scope(rig.factory) as session:
        user = user_by_address(session, _address(name))
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert folder is not None
        return str(folder.fid)


async def open_chunked_stream(rig: Rig, name: str) -> Any:
    """Subscribe (streaming) and open a 30-minute GetStreamingEvents connection whose small request
    is sent chunked. Returns once the headers are in: the long poll is open."""
    subscribed = await rig.ews(name).call(
        "<m:Subscribe>"
        '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest>"
        "</m:Subscribe>"
    )
    node = next(e for e in subscribed.iter() if e.tag.rsplit("}", 1)[-1] == "SubscriptionId")
    body = build_request_envelope(
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{node.text}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>30</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    response = await ChunkedHttp(rig.session).post(
        rig.url + EWS_PATH,
        data=body.encode("utf-8"),
        headers={**_basic(name), "Content-Type": "text/xml"},
    )
    assert response.status == 200
    return response


def loop_executor(workers: int) -> ThreadPoolExecutor:
    """Make the running loop's default executor a small one (the box's has six)."""
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="door")
    asyncio.get_running_loop().set_default_executor(pool)
    return pool


# --------------------------------------------------------------------------- #
# 1. The order: the second request is read after the first is answered
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("first", "second"),
    [("eas", "eas"), ("ews", "ews"), ("eas", "ews"), ("ews", "eas")],
    ids=["eas-eas", "ews-ews", "eas-ews", "ews-eas"],
)
async def test_the_second_large_request_is_read_only_after_the_first_is_answered(
    lab: Lab, first: str, second: str
) -> None:
    rig = await lab.serve()
    lab.park = {"alice"}
    a = lab.spawn(SENDS[first](rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked in its handler")
    b = lab.spawn(SENDS[second](rig, "bob"))
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)

    assert not lab.seen("read-start:bob"), (
        "the second large request took its body while the first was in progress: " + lab.story()
    )
    assert not a.done() and not b.done()

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(a, b), PATIENCE)
    # The body is read only after the first handler has returned its response (the access line is
    # written by the middleware at that moment), and nothing was dropped on the way.
    assert lab.before("process-end:alice", "read-start:bob"), lab.story()
    assert lab.before("answered:alice:200", "read-start:bob"), lab.story()
    assert queued(rig) == 2


async def test_waiting_requests_are_let_in_in_the_order_they_came(lab: Lab) -> None:
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    second = lab.spawn(ews_send(rig, "bob"))
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)
    third = lab.spawn(eas_send(rig, "carol"))
    await until(lambda: lab.seen("signed-in:carol"), "the third request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob") and not lab.seen("read-start:carol"), lab.story()

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, second, third), PATIENCE)
    reads = [event for event in lab.events if event.startswith("read-start:")]
    assert reads == ["read-start:alice", "read-start:bob", "read-start:carol"], lab.story()
    assert lab.before("answered:bob:200", "read-start:carol"), lab.story()
    assert queued(rig) == 3


async def test_a_wait_is_logged_by_size_only(lab: Lab, caplog: pytest.LogCaptureFixture) -> None:
    """The log says that a request waits and for how long, and never who it is (as the large-send
    slots do): no address, no password, no subject is in a line."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.httpguard")
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    second = lab.spawn(ews_send(rig, "bob"))
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)
    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), PATIENCE)

    said = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.httpguard"]
    assert len(said) == 2, said
    assert "waits for the front-door turn" in said[0] and " bytes " in said[0]
    assert "got the front-door turn after" in said[1]
    assert not any(
        word in line for line in said for word in ("alice", "bob", "example.com", PASSWORD)
    )


async def test_a_waiting_request_does_not_take_its_body_into_memory(lab: Lab) -> None:
    """The bodies of requests that wait are not held. What the server has taken
    of a waiting request's body stays at what the connection's flow control lets in (about 128 KiB),
    though its client has 8 MiB to send; TCP pushes back on the client."""
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    body = b"\x00" * (8 * 1024 * 1024)
    second = lab.spawn(
        rig.session.post(
            rig.url + rig.eas_path(),
            data=body,
            headers={**_basic("bob"), "Content-Type": "application/vnd.ms-sync.wbxml"},
        )
    )
    await until(lambda: "bob" in lab.requests, "the second request to arrive")
    await asyncio.sleep(1.0)  # the client sends as much as the connection takes in this time

    taken = lab.requests["bob"].content.total_bytes
    assert taken < 1024 * 1024, f"{taken} bytes of a waiting request's body were taken in"
    assert not lab.seen("read-start:bob"), lab.story()

    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)
    answer = await asyncio.wait_for(second, PATIENCE)
    assert answer.status == 400  # not WBXML: the handler's own verdict, after the body was read
    assert lab.requests["bob"].content.total_bytes == len(body)


# --------------------------------------------------------------------------- #
# 2. Nothing else waits
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("large", ["eas", "ews"])
@pytest.mark.parametrize("small", ["eas", "ews"])
async def test_a_small_request_is_not_delayed_by_a_large_one_in_progress(
    lab: Lab, large: str, small: str
) -> None:
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(SENDS[large](rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the large request to be parked")

    await asyncio.wait_for(SMALLS[small](rig, "carol"), 10)  # a wait would be a timeout

    assert lab.seen("answered:carol:200") and not lab.seen("process-end:alice"), lab.story()
    assert not lab.release.is_set() and not first.done(), "it finished with the large one held"
    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)


async def test_the_size_from_which_a_request_waits_is_the_threshold(lab: Lab) -> None:
    """One byte under goes straight on; the threshold itself waits (the body is 16 MiB or more)."""
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    headers = {**_basic("bob"), "Content-Type": "application/vnd.ms-sync.wbxml"}

    under = await asyncio.wait_for(
        rig.session.post(rig.url + rig.eas_path(), data=b"\x00" * (THRESHOLD - 1), headers=headers),
        10,
    )
    assert under.status == 400 and lab.seen("read-end:bob"), lab.story()  # read, and refused

    exact = lab.spawn(
        rig.session.post(
            rig.url + rig.eas_path(),
            data=b"\x00" * THRESHOLD,
            headers={**_basic("carol"), "Content-Type": "application/vnd.ms-sync.wbxml"},
        )
    )
    await until(lambda: lab.seen("signed-in:carol"), "the request of exactly the threshold")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:carol"), lab.story()

    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)
    assert (await asyncio.wait_for(exact, PATIENCE)).status == 400
    assert lab.before("process-end:alice", "read-start:carol")


@pytest.mark.parametrize("endpoint", ["eas", "ews"])
@pytest.mark.parametrize("credentials", ["none", "wrong"])
async def test_an_unauthenticated_large_request_is_refused_at_once_with_its_body_unread(
    lab: Lab, endpoint: str, credentials: str
) -> None:
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")

    # A large body is announced and a few bytes follow: a server that read it would wait for more.
    headers = {"Content-Length": str(50 * THRESHOLD)}
    if credentials == "wrong":
        headers.update(_basic("mallory", "nope"))
    path = rig.eas_path() if endpoint == "eas" else EWS_PATH
    reader, writer = await raw_post(rig.port, path, headers, sent=b"<partial")
    try:
        assert await status_of(reader) == 401  # at once: not after the first request's turn
    finally:
        writer.close()

    assert not lab.release.is_set() and not first.done()
    reads = [event for event in lab.events if event.startswith("read-start:")]
    assert reads == ["read-start:alice"], f"an unauthenticated request was read: {lab.story()}"
    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)


# --------------------------------------------------------------------------- #
# 3. A request without a Content-Length counts as large; one without a body does not
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("endpoint", ["eas", "ews"])
async def test_a_request_with_no_content_length_counts_as_large(lab: Lab, endpoint: str) -> None:
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")

    # A small request, sent chunked: nothing says how long its body is, so it waits as a large one.
    chunked = lab.spawn(SMALLS[endpoint](rig, "bob", ChunkedHttp(rig.session)))
    await until(lambda: lab.seen("signed-in:bob"), "the chunked request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob"), lab.story()
    assert not chunked.done()

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, chunked), PATIENCE)
    assert lab.before("answered:alice:200", "read-start:bob"), lab.story()


async def test_a_request_with_no_body_at_all_is_not_large(lab: Lab) -> None:
    """No Content-Length and no Transfer-Encoding is a request with no body: there is nothing to
    wait for (a long-poll that sent none must not take the turn for its whole heartbeat)."""
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")

    reader, writer = await raw_post(rig.port, rig.eas_path("FolderSync"), _basic("carol"))
    try:
        await status_of(reader)  # whatever the handler makes of an empty request: it answers
    finally:
        writer.close()

    assert lab.seen("read-end:carol"), "the request with no body was not even read: " + lab.story()
    assert not lab.release.is_set() and not first.done()
    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)


async def test_a_compressed_request_waits_whatever_its_content_length(lab: Lab) -> None:
    """The Content-Length of a gzip body is its compressed size, and it is inflated as it is read:
    nothing says how large it is, so it counts as large."""
    rig = await lab.serve()
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")

    packed = lab.spawn(ews_small(rig, "bob", GzipHttp(rig.session)))
    await until(lambda: lab.seen("signed-in:bob"), "the compressed request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob"), lab.story()

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, packed), PATIENCE)


# --------------------------------------------------------------------------- #
# 4. The turn is always given back
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("failing", ["eas", "ews"])
async def test_the_turn_is_given_back_when_the_handler_fails(lab: Lab, failing: str) -> None:
    rig = await lab.serve()
    lab.fail = {"alice"}
    error = EasClientError if failing == "eas" else EwsClientError
    with pytest.raises(error) as caught:
        await SENDS[failing](rig, "alice")
    assert caught.value.status == 500, lab.story()

    # Nothing is holding the turn: the next large request goes straight through.
    await asyncio.wait_for(SENDS["ews" if failing == "eas" else "eas"](rig, "bob"), PATIENCE)
    assert lab.before("read-end:alice", "read-start:bob"), lab.story()
    assert queued(rig) == 1


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
@pytest.mark.parametrize("endpoint", ["eas", "ews"])
async def test_the_turn_is_given_back_when_the_client_goes_away_mid_body(
    lab: Lab, endpoint: str, chunked: bool
) -> None:
    rig = await lab.serve()
    path = rig.eas_path() if endpoint == "eas" else EWS_PATH
    headers = {**_basic("bob")}
    if chunked:
        headers["Transfer-Encoding"] = "chunked"
        sent = b"%x\r\n" % (4 * THRESHOLD) + b"x" * 1000
    else:
        headers["Content-Length"] = str(4 * THRESHOLD)
        sent = b"x" * 1000
    _reader, writer = await raw_post(rig.port, path, headers, sent=sent)
    await until(lambda: lab.seen("read-start:bob"), "the server to start on the body")
    writer.close()
    await until(lambda: lab.seen("answered:bob:499"), "the server to see the client go")

    # The abandoned request held the turn while it read: a large request now goes straight through.
    await asyncio.wait_for(SENDS[endpoint](rig, "carol"), PATIENCE)
    assert lab.before("answered:bob:499", "read-start:carol"), lab.story()


@pytest.mark.parametrize("cancel", [False, True], ids=["kept", "cancelled"])
async def test_a_waiting_request_whose_client_leaves_does_not_hold_up_the_ones_behind(
    lab: Lab, cancel: bool
) -> None:
    """Whether the server cancels a handler whose client has gone (aiohttp's test server does) or
    lets it run (``web.run_app`` does, and the request then fails reading its body), the request
    behind it still gets its turn."""
    rig = await lab.serve(cancel=cancel)
    lab.park = {"alice"}
    first = lab.spawn(eas_send(rig, "alice"))
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    headers = {**_basic("bob"), "Content-Length": str(2 * THRESHOLD)}
    _reader, writer = await raw_post(rig.port, rig.eas_path(), headers, sent=b"x" * 100)
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)
    third = lab.spawn(ews_send(rig, "carol"))
    await until(lambda: lab.seen("signed-in:carol"), "the third request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob") and not lab.seen("read-start:carol"), lab.story()

    writer.close()  # bob leaves while he waits
    await asyncio.sleep(GRACE)
    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, third), PATIENCE)
    assert lab.before("process-end:alice", "read-start:carol"), lab.story()
    assert not lab.seen("process-start:bob"), "the abandoned request was processed: " + lab.story()
    assert queued(rig) == 2


# --------------------------------------------------------------------------- #
# 4b. A body of unknown size gives the turn back once it is in, if it is small
# --------------------------------------------------------------------------- #


async def test_a_chunked_small_ping_does_not_hold_the_turn_while_it_waits(lab: Lab) -> None:
    """A Ping sent chunked counts as large until its body is in. The body is a few dozen bytes,
    and the Ping then waits up to its heartbeat: it must not hold the turn for that, or every huge
    send would wait behind a request that holds no body."""
    rig = await lab.serve()
    fid = inbox_fid(rig, "alice")
    await rig.eas("alice").folder_sync()  # a Ping needs the folder hierarchy of its device
    ping = lab.spawn(
        rig.eas("alice", ChunkedHttp(rig.session)).ping((fid, "Email"), heartbeat=3000)
    )
    await until(lambda: len(rig.app[PINGS_KEY]) == 1, "the Ping to be held")
    assert lab.requests["alice"].content_length is None, "the Ping was not sent chunked"

    send = lab.spawn(eas_send(rig, "bob"))
    await must_finish(send, "a huge SendMail behind a held chunked Ping")
    assert not ping.done(), "the Ping ended: it was not held while the send went through"
    assert lab.seen("answered:bob:200")


async def test_a_chunked_small_get_streaming_events_does_not_hold_the_turn_while_it_streams(
    lab: Lab,
) -> None:
    rig = await lab.serve()
    stream = await open_chunked_stream(rig, "alice")  # the long poll is open (30 minutes)
    try:
        assert lab.requests["alice"].content_length is None, "the request was not sent chunked"

        send = lab.spawn(ews_send(rig, "bob"))
        await must_finish(send, "a huge CreateItem behind an open chunked stream")
        assert not stream.content.at_eof(), "the stream ended: it was not open during the send"
    finally:
        stream.close()


@pytest.mark.parametrize("kind", ["eas", "ews"])
@pytest.mark.parametrize("how", ["chunked", "gzip"])
async def test_a_small_body_of_unknown_size_gives_the_turn_back_after_its_read(
    lab: Lab, kind: str, how: str
) -> None:
    """The long polls above are one case of this: a request that waited for the turn only because
    nothing said how large it would be, and whose body is small once it is in, goes on without it
    (here it is parked in its handler, as a Ping is in its wait). The request behind it need not
    wait for its response."""
    rig = await lab.serve()
    lab.park = {"alice"}
    http = ChunkedHttp(rig.session) if how == "chunked" else GzipHttp(rig.session)
    first = lab.spawn(SMALLS[kind](rig, "alice", http))
    await until(lambda: "alice" in lab.parked, "the small request to be parked in its handler")
    if how == "chunked":
        assert lab.requests["alice"].content_length is None
    else:
        assert lab.requests["alice"].headers.get("Content-Encoding") == "gzip"

    send = lab.spawn(eas_send(rig, "bob"))
    await must_finish(send, "a huge SendMail behind a small request of unknown size")
    assert lab.seen("answered:bob:200") and not lab.seen("process-end:alice"), lab.story()
    assert not first.done()
    lab.release.set()
    await asyncio.wait_for(first, PATIENCE)


@pytest.mark.parametrize("kind", ["eas", "ews"])
@pytest.mark.parametrize("how", ["chunked", "gzip"])
async def test_a_body_of_unknown_size_that_turns_out_huge_keeps_the_turn_to_the_end(
    lab: Lab, kind: str, how: str
) -> None:
    """The size was not declared, and the body is large once it is in (a gzip body of repeated
    text inflates about a hundredfold): it is a huge request like any other and holds the turn
    until its response is computed."""
    rig = await lab.serve()
    lab.park = {"alice"}
    http = ChunkedHttp(rig.session) if how == "chunked" else GzipHttp(rig.session)
    first = lab.spawn(SENDS[kind](rig, "alice", http=http))
    await until(lambda: "alice" in lab.parked, "the huge request to be parked in its handler")
    second = lab.spawn(ews_send(rig, "bob"))
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob"), lab.story()

    lab.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), PATIENCE)
    assert lab.before("answered:alice:200", "read-start:bob"), lab.story()
    assert queued(rig) == 2


# --------------------------------------------------------------------------- #
# 5. The wait is on the event loop
# --------------------------------------------------------------------------- #


async def test_no_executor_worker_is_taken_by_a_request_that_waits(lab: Lab) -> None:
    """The default executor has three workers here (six on the box, shared by every EAS and EWS
    request, their sign-in checks and inbound mail). The first request parks in one. Three large
    requests wait behind it; were each to wait in a worker, a small request would find none free."""
    pool = loop_executor(3)
    try:
        rig = await lab.serve()
        lab.park = {"alice"}
        first = lab.spawn(eas_send(rig, "alice"))
        await until(lambda: "alice" in lab.parked, "the first request to be parked")
        waiting = [lab.spawn(ews_send(rig, name)) for name in ("bob", "carol", "dave")]
        for name in ("bob", "carol", "dave"):
            await until(lambda name=name: lab.seen(f"signed-in:{name}"), f"{name} to sign in")
        await asyncio.sleep(GRACE)
        assert not any(lab.seen(f"read-start:{name}") for name in ("bob", "carol", "dave"))

        await asyncio.wait_for(eas_small(rig, "dave"), 10)  # needs a worker, twice

        assert not first.done() and not any(task.done() for task in waiting)
        lab.release.set()
        await asyncio.wait_for(asyncio.gather(first, *waiting), PATIENCE)
        assert queued(rig) == 4
    finally:
        lab.release.set()
        pool.shutdown(wait=False)


# --------------------------------------------------------------------------- #
# 6. The default
# --------------------------------------------------------------------------- #


def test_the_front_door_waits_from_the_size_a_message_is_huge_at() -> None:
    """The size rule is unchanged by the two turns (a huge message no longer runs alone, and
    the door still holds a body of its size). The default number of turns is pinned, with the slots'
    count, in ``tests/sending/test_two_slots.py``."""
    from pyexchangeserver import httpguard
    from pyexchangeserver.smtp import submission

    assert httpguard.HUGE_REQUEST_BYTES == submission.HUGE_SEND_BYTES == 16 * 1024 * 1024


async def test_a_body_of_16_mib_waits_at_the_real_threshold(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the transports, at the real size (the lowered threshold put back): two bodies of
    16 MiB, the second is not read until the first has been answered. (The bodies are not WBXML:
    both are answered 400.)"""
    from pyexchangeserver import httpguard
    from pyexchangeserver.smtp import submission

    monkeypatch.setattr(httpguard, "HUGE_REQUEST_BYTES", submission.HUGE_SEND_BYTES)
    rig = await lab.serve()
    lab.park = {"alice"}
    body = b"\x00" * submission.HUGE_SEND_BYTES
    headers = {"Content-Type": "application/vnd.ms-sync.wbxml"}
    first = lab.spawn(
        rig.session.post(
            rig.url + rig.eas_path(), data=body, headers={**headers, **_basic("alice")}
        )
    )
    await until(lambda: "alice" in lab.parked, "the first request to be parked")
    second = lab.spawn(
        rig.session.post(rig.url + rig.eas_path(), data=body, headers={**headers, **_basic("bob")})
    )
    await until(lambda: lab.seen("signed-in:bob"), "the second request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob"), lab.story()

    lab.release.set()
    assert (await asyncio.wait_for(first, PATIENCE)).status == 400
    assert (await asyncio.wait_for(second, PATIENCE)).status == 400
    assert lab.before("process-end:alice", "read-start:bob"), lab.story()


# --------------------------------------------------------------------------- #
# 7. The web: after its session check, before its body is read
# --------------------------------------------------------------------------- #

CIDS = {"A": "a" * 32, "B": "b" * 32, "C": "c" * 32, "P": "d" * 32}


async def _web_draft(harness: WebHarness, token: str, tag: str) -> tuple[int, int]:
    """A saved draft for compose id ``tag``: its ``mid`` and ``cn``."""
    response = await harness.client.post(
        "/mail/compose/save",
        data=[
            ("compose_id", CIDS[tag]),
            ("subject", f"front door {tag}"),
            ("body", "<div>hi</div>"),
            ("to", "far@example.invalid"),
        ],
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
    )
    assert response.status == 200
    saved = await response.json()
    return saved["mid"], saved["cn"]


async def _web_upload(
    harness: WebHarness, token: str, tag: str, draft: tuple[int, int], size: int = BIG
) -> int:
    """An upload of a file of ``size`` bytes named ``<tag>.bin`` to a draft; the status."""
    mid, cn = draft
    form = FormData()
    form.add_field("compose_id", CIDS[tag])
    form.add_field("mid", str(mid))
    form.add_field("cn", str(cn))
    form.add_field("file", b"y" * size, filename=f"{tag}.bin", content_type="application/x-bin")
    response = await harness.client.post(
        "/mail/compose/attach",
        data=form,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, "X-Test-Id": tag},
    )
    return response.status


async def _web_big_form(harness: WebHarness, token: str, tag: str) -> int:
    """A save of a draft whose body makes the urlencoded form just over the threshold."""
    response = await harness.client.post(
        "/mail/compose/save",
        data=[
            ("compose_id", CIDS[tag]),
            ("subject", f"front door {tag}"),
            ("body", "<div>" + "x" * BIG + "</div>"),
            ("to", "far@example.invalid"),
        ],
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, "X-Test-Id": tag},
    )
    return response.status


async def _web_chunked_form(harness: WebHarness, token: str, tag: str) -> int:
    """A small save of a draft, sent chunked; the handler parks it as ``form-<tag>``."""

    async def pieces() -> AsyncIterator[bytes]:
        yield (
            f"compose_id={CIDS[tag]}&subject=front+door+{tag}&body=%3Cdiv%3Ex%3C%2Fdiv%3E"
        ).encode()

    response = await harness.client.post(
        "/mail/compose/save",
        data=pieces(),
        headers={
            "Origin": ORIGIN,
            "X-CSRF-Token": token,
            "X-Test-Id": tag,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    return response.status


async def _web_parked_upload(
    lab: Lab, harness: WebHarness, token: str
) -> tuple[asyncio.Task[Any], tuple[int, int]]:
    """Upload ``A`` is parked in its handler, with the turn in hand; also a draft for ``B``."""
    first_draft = await _web_draft(harness, token, "A")
    other_draft = await _web_draft(harness, token, "B")
    lab.park = {"A"}
    first = lab.spawn(_web_upload(harness, token, "A", first_draft))
    await until(lambda: "A" in lab.parked, "the first upload to be parked")
    return first, other_draft


async def test_a_second_large_web_upload_is_read_only_after_the_first_is_answered(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first, other_draft = await _web_parked_upload(lab, harness, token)
    second = lab.spawn(_web_upload(harness, token, "B", other_draft))
    await until(lambda: lab.seen("signed-in:B"), "the second upload's session check")
    await asyncio.sleep(GRACE)

    assert not lab.seen("read-start:B"), (
        "the second large upload took its body while the first was in progress: " + lab.story()
    )
    assert not first.done() and not second.done()

    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200
    assert await asyncio.wait_for(second, PATIENCE) == 200
    assert lab.before("process-end:A", "read-start:B"), lab.story()


async def test_a_large_web_form_waits_for_the_turn_too(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    """The urlencoded forms are read by the body guard, before the CSRF check: the turn is taken
    before that read."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first, _other = await _web_parked_upload(lab, harness, token)
    second = lab.spawn(_web_big_form(harness, token, "C"))
    await until(lambda: lab.seen("signed-in:C"), "the form's session check")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:C"), lab.story()

    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200
    assert await asyncio.wait_for(second, PATIENCE) == 200
    assert lab.before("process-end:A", "read-start:C"), lab.story()


async def test_a_large_request_to_eas_waits_for_a_large_web_upload_and_the_other_way(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    """EAS, EWS and the web share ONE turn."""
    harness = await make_web()
    rig = await lab.serve()
    token = await harness.csrf_token(harness.client)
    first, other_draft = await _web_parked_upload(lab, harness, token)
    eas = lab.spawn(eas_send(rig, "bob"))
    await until(lambda: lab.seen("signed-in:bob"), "the EAS request to sign in")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:bob"), lab.story()

    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200
    await asyncio.wait_for(eas, PATIENCE)
    assert lab.before("process-end:A", "read-start:bob"), lab.story()

    # ... and the other way: an EAS request in progress holds up a web upload.
    lab.release.clear()
    lab.events.clear()
    lab.parked.clear()
    lab.park = {"carol"}
    held = lab.spawn(eas_send(rig, "carol"))
    await until(lambda: "carol" in lab.parked, "the EAS request to be parked")
    upload = lab.spawn(_web_upload(harness, token, "B", other_draft))
    await until(lambda: lab.seen("signed-in:B"), "the upload's session check")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:B"), lab.story()
    lab.release.set()
    await asyncio.wait_for(held, PATIENCE)
    assert await asyncio.wait_for(upload, PATIENCE) == 200
    assert lab.before("process-end:carol", "read-start:B"), lab.story()


async def test_a_small_web_request_is_not_delayed_by_a_large_one_in_progress(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first, _other = await _web_parked_upload(lab, harness, token)

    page = await asyncio.wait_for(harness.client.get("/mail/compose"), 10)
    assert page.status == 200
    small = await asyncio.wait_for(
        harness.client.post(
            "/mail/compose/save",
            data=[("compose_id", CIDS["C"]), ("subject", "small"), ("body", "<div>x</div>")],
            headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        ),
        10,
    )
    assert small.status == 200
    assert not first.done() and not lab.release.is_set()
    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200


async def test_an_anonymous_large_web_upload_is_refused_at_once_with_its_body_unread(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    """The session check comes first: a visitor without a session is sent to the sign-in page
    whatever the turn is doing, and nothing of the body is taken."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first, _other = await _web_parked_upload(lab, harness, token)

    boundary = "frontdoor"
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(50 * THRESHOLD),
        "Origin": ORIGIN,
        "X-CSRF-Token": token,
        "X-Test-Id": "anonymous",
    }
    reader, writer = await raw_post(
        port_of(harness.client),
        "/mail/compose/attach",
        headers,
        sent=f"--{boundary}\r\n".encode(),
    )
    try:
        assert await status_of(reader) == 303  # to the sign-in page, at once
    finally:
        writer.close()

    assert not lab.seen("read-start:anonymous"), lab.story()
    assert not first.done() and not lab.release.is_set()
    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200


async def test_a_web_form_with_no_content_length_counts_as_large(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first, _other = await _web_parked_upload(lab, harness, token)

    async def pieces() -> AsyncIterator[bytes]:
        yield b"compose_id=" + CIDS["C"].encode() + b"&subject=chunked&body=%3Cdiv%3Ex%3C%2Fdiv%3E"

    second = lab.spawn(
        harness.client.post(
            "/mail/compose/save",
            data=pieces(),
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": token,
                "X-Test-Id": "C",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
    )
    await until(lambda: lab.seen("signed-in:C"), "the chunked form's session check")
    await asyncio.sleep(GRACE)
    assert not lab.seen("read-start:C"), lab.story()

    lab.release.set()
    assert await asyncio.wait_for(first, PATIENCE) == 200
    assert (await asyncio.wait_for(second, PATIENCE)).status == 200
    assert lab.before("process-end:A", "read-start:C"), lab.story()


async def test_a_small_chunked_web_form_gives_the_turn_back_after_its_read(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    """The body guard reads a form before the CSRF check and the handler: a chunked one that is
    small once read goes on without the turn, here parked in its handler, and a huge upload behind
    it does not wait for its response."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    draft = await _web_draft(harness, token, "B")
    lab.park = {"form-P"}
    form = lab.spawn(_web_chunked_form(harness, token, "P"))
    await until(lambda: "form-P" in lab.parked, "the chunked form to be parked in its handler")

    upload = lab.spawn(_web_upload(harness, token, "B", draft))
    await must_finish(upload, "a huge upload behind a small chunked form")
    assert await upload == 200
    assert not form.done() and not lab.seen("process-end:form-P"), lab.story()
    lab.release.set()
    assert await asyncio.wait_for(form, PATIENCE) == 200


async def test_the_turn_is_given_back_when_a_web_handler_fails(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    first_draft = await _web_draft(harness, token, "A")
    other_draft = await _web_draft(harness, token, "B")
    lab.fail = {"A"}
    assert await _web_upload(harness, token, "A", first_draft) == 500

    # Nothing is holding the turn: the next large upload goes straight through.
    assert await asyncio.wait_for(_web_upload(harness, token, "B", other_draft), PATIENCE) == 200
    assert lab.before("process-end:A", "read-start:B"), lab.story()


async def test_the_turn_is_given_back_when_a_web_client_goes_away_mid_body(
    make_web: WebFactory,  # noqa: F811
    lab: Lab,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    draft = await _web_draft(harness, token, "B")
    cookies = harness.client.session.cookie_jar.filter_cookies(harness.client.make_url("/"))
    boundary = "frontdoor"
    headers = {
        "Cookie": f"{harness.names.session}={cookies[harness.names.session].value}",
        "Origin": ORIGIN,
        "X-CSRF-Token": token,
        "X-Test-Id": "H",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(4 * THRESHOLD),
    }
    sent = f'--{boundary}\r\nContent-Disposition: form-data; name="compose_id"\r\n\r\n'.encode()
    _reader, writer = await raw_post(
        port_of(harness.client), "/mail/compose/attach", headers, sent=sent
    )
    await until(lambda: lab.seen("read-start:H"), "the server to start on the body")
    writer.close()
    await asyncio.sleep(GRACE)

    assert await asyncio.wait_for(_web_upload(harness, token, "B", draft), PATIENCE) == 200
    assert lab.before("read-start:H", "read-start:B"), lab.story()


# --------------------------------------------------------------------------- #
# 8. The pieces
# --------------------------------------------------------------------------- #


async def test_the_turn_is_one_at_a_time_and_first_come_first_served() -> None:
    from pyexchangeserver.httpguard import FrontDoor

    door = FrontDoor()
    order: list[str] = []
    gate = asyncio.Event()

    async def run(name: str) -> None:
        async with door.turn(None):
            order.append(f"in:{name}")
            if name == "a":
                await gate.wait()
            order.append(f"out:{name}")

    tasks = [asyncio.create_task(run(name)) for name in "abc"]
    await asyncio.sleep(0.05)
    assert order == ["in:a"] and door.in_progress and door.waiting == 2

    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order == ["in:a", "out:a", "in:b", "out:b", "in:c", "out:c"]
    assert not door.in_progress and door.waiting == 0


async def test_a_waiter_that_is_cancelled_gives_up_its_place_and_not_the_turn() -> None:
    from pyexchangeserver.httpguard import FrontDoor

    door = FrontDoor()
    order: list[str] = []
    gate = asyncio.Event()

    async def run(name: str) -> None:
        async with door.turn(None):
            order.append(name)
            await gate.wait()

    holder, middle, last = (asyncio.create_task(run(name)) for name in ("holder", "middle", "last"))
    await asyncio.sleep(0.05)
    assert door.waiting == 2
    middle.cancel()  # the one in front of "last" gives up while it waits
    await asyncio.sleep(0.05)
    assert door.waiting == 1 and order == ["holder"]

    gate.set()
    await asyncio.wait_for(asyncio.gather(holder, last), 5)
    assert order == ["holder", "last"] and not door.in_progress
    assert middle.cancelled()


async def test_the_turn_is_given_back_whatever_ends_the_work() -> None:
    from pyexchangeserver.httpguard import FrontDoor

    door = FrontDoor()
    with pytest.raises(RuntimeError, match="boom"):
        async with door.turn(None):
            raise RuntimeError("boom")
    assert not door.in_progress

    started = asyncio.Event()

    async def hold() -> None:
        async with door.turn(None):
            started.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(hold())
    await started.wait()
    assert door.in_progress
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not door.in_progress
    async with door.turn(None):
        assert door.in_progress


def test_a_new_event_loop_can_use_the_turn_too() -> None:
    """The turn is the process's and a process has one loop; a test run has one per test. An asyncio
    lock that has had to make a request wait is bound to that loop for good: the next loop must
    not find the turn broken."""
    from pyexchangeserver.httpguard import FrontDoor

    door = FrontDoor()

    async def contended() -> None:
        gate = asyncio.Event()

        async def hold() -> None:
            async with door.turn(None):
                await gate.wait()

        first = asyncio.create_task(hold())
        await asyncio.sleep(0.01)
        second = asyncio.create_task(hold())  # waits: the lock is now bound to this loop
        await asyncio.sleep(0.01)
        assert door.waiting == 1
        gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

    asyncio.run(contended())
    asyncio.run(contended())


async def test_the_size_a_request_declares() -> None:
    from pyexchangeserver.httpguard import declared_body_size

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text=str(declared_body_size(request)))

    app = web.Application()
    app.router.add_post("/size", handler)
    client = TestClient(TestServer(app))
    await client.start_server()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"abc"

    try:

        async def declared(**kwargs: Any) -> str:
            return await (await client.post("/size", **kwargs)).text()

        assert await declared(data=b"x" * 10) == "10"  # the Content-Length
        assert await declared(data=b"") == "0"  # none to read
        assert await declared(data=chunks()) == "None"  # unknown: counts as large
        packed = {"Content-Encoding": "gzip"}
        assert await declared(data=gzip.compress(b"x" * 10), headers=packed) == "None"
        assert await declared(data=b"x" * 10, headers={"Content-Encoding": "identity"}) == "10"
        reader, writer = await raw_post(  # no Content-Length and no Transfer-Encoding: no body
            port_of(client), "/size", {"Connection": "close"}
        )
        try:
            raw = await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
        assert raw.rstrip().endswith(b"0")
    finally:
        await client.close()


async def test_the_turn_goes_back_once_the_body_is_in_if_its_size_was_not_declared() -> None:
    from pyexchangeserver.httpguard import HUGE_REQUEST_BYTES, FrontDoor

    door = FrontDoor()
    async with door.turn(None) as turn:  # the size was not declared
        assert door.in_progress and turn.held
        turn.body_read(HUGE_REQUEST_BYTES - 1)  # and the body is small
        assert not door.in_progress and not turn.held
    assert not door.in_progress

    async with door.turn(None) as turn:
        turn.body_read(HUGE_REQUEST_BYTES)  # huge: the turn stays to the end
        assert door.in_progress and turn.held
    assert not door.in_progress

    async with door.turn(HUGE_REQUEST_BYTES) as turn:  # a declared huge body, whatever is read
        turn.body_read(1)
        assert door.in_progress and turn.held
    assert not door.in_progress


async def test_the_turn_is_released_exactly_once() -> None:
    """The early release, a second one and the end of the ``async with`` give the turn back once:
    the second and third must not free the hold of the request that got the turn after the first."""
    from pyexchangeserver.httpguard import FrontDoor

    door = FrontDoor()
    order: list[str] = []
    queued_up = asyncio.Event()
    second_may_leave = asyncio.Event()

    async def first() -> None:
        async with door.turn(None) as turn:
            order.append("first-in")
            await queued_up.wait()
            turn.body_read(1)  # the release: the second request gets the turn
            await asyncio.sleep(0.05)
            turn.body_read(1)  # again: nothing
            turn.release()  # and again: nothing, and nothing raised
            order.append("first-released")
        order.append("first-out")  # the end of the async with: not a release either

    async def other(name: str) -> None:
        async with door.turn(None):
            order.append(f"{name}-in")
            if name == "second":
                await second_may_leave.wait()
            order.append(f"{name}-out")

    tasks = [asyncio.create_task(first())]
    await asyncio.sleep(0.02)
    tasks += [asyncio.create_task(other("second")), asyncio.create_task(other("third"))]
    await asyncio.sleep(0.05)
    assert door.waiting == 2
    queued_up.set()
    await asyncio.sleep(0.3)
    # The second holds the turn; the third still waits, though the first has released three times.
    assert order == ["first-in", "second-in", "first-released", "first-out"], order
    assert door.in_progress and door.waiting == 1

    second_may_leave.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order[4:] == ["second-out", "third-in", "third-out"], order
    assert not door.in_progress and door.waiting == 0


@pytest.mark.parametrize(
    ("how", "huge", "held_at_first", "held_after"),
    [
        ("declared", False, False, False),  # known small: no turn, an inert handle
        ("declared", True, True, True),  # declared huge: the turn to the end
        ("chunked", False, True, False),  # unknown, small once in: given back at once
        ("chunked", True, True, True),  # unknown, huge once in: the turn to the end
        ("gzip", False, True, False),  # unknown (compressed), inflates small: given back
        ("gzip", True, True, True),  # unknown, inflates huge: the turn to the end
    ],
)
async def test_the_handle_of_a_real_request(
    monkeypatch: pytest.MonkeyPatch, how: str, huge: bool, held_at_first: bool, held_after: bool
) -> None:
    from pyexchangeserver import httpguard

    monkeypatch.setattr(httpguard, "HUGE_REQUEST_BYTES", 100)
    monkeypatch.setattr(httpguard, "FRONT_DOOR", httpguard.FrontDoor())

    async def handler(request: web.Request) -> web.Response:
        async with httpguard.huge_request_turn(request) as turn:
            body = await request.read()
            first = turn.held
            turn.body_read(len(body))
            return web.json_response(
                {"first": first, "after": turn.held, "door": httpguard.FRONT_DOOR.in_progress}
            )

    app = web.Application()
    app.router.add_post("/size", handler)
    client = TestClient(TestServer(app))
    await client.start_server()

    async def pieces() -> AsyncIterator[bytes]:
        yield b"x" * (200 if huge else 10)

    try:
        text = b"x" * (200 if huge else 10)
        if how == "declared":
            response = await client.post("/size", data=text)
        elif how == "chunked":
            response = await client.post("/size", data=pieces())
        else:
            response = await client.post(
                "/size", data=gzip.compress(text), headers={"Content-Encoding": "gzip"}
            )
        assert await response.json() == {
            "first": held_at_first,
            "after": held_after,
            "door": held_after,
        }
    finally:
        await client.close()
