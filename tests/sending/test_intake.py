"""A request lets go of every copy of the message it no longer needs.

The copy map of the large-message work found the first and the last copy of every EAS and EWS send
at the front door: aiohttp's ``read()`` builds a ``bytearray`` and then ``bytes(body)`` (2.0 x the
body at the end of the read) and caches the result in ``request._read_bytes``, which the local
``request`` of ``RequestHandler.start()`` keeps across the keep-alive wait; the handler's local
``body``, the worker thread's own argument and the access record held the same bytes; the WBXML
``Mime`` is a slice of the body, a copy of the message made while the body is still alive; and EWS
carries the message base64-encoded inside the XML (1.33 x), where the parsed tree keeps the text for
the whole request, ``b64decode`` copies it to ASCII bytes (1.33 x) before it decodes, and the body
is held beside all of it. Intake lets go of each as soon as it has been turned into what the request
works on. These tests pin, with ``tracemalloc`` at an 8 MiB message (the request is built before the
count starts, so the in-process client's own copy is not counted):

* the read: ``read_request_body`` peaks at the body (it was 2.0 x), leaves no cached copy on the
  request, and answers exactly as aiohttp's ``read()`` does, 413 and the caps included;
* EAS SendMail: once the request is decoded one copy of the message is alive (the ``Mime`` the
  command works on), not two; after the response nothing of the body is left behind the request,
  the access record or the handler;
* EWS CreateItem (the Mac's MIME with the elements beside it): once the XML is parsed only the text
  (1.33 x) is alive, and once it is decoded one copy of the message and no text; after the response
  nothing is left; the decode answers every kind of bad base64 as ``b64decode`` did; a message
  prepared again inside its transaction (the commit finds a fact changed) is not decoded again from
  a text that is gone, and is gated again on the decoded MIME as it was. The Mac's message has no
  Date and no Message-ID, so the message it goes on as is a new one (the stamp); its body is the
  decoded MIME's, and the decoded MIME is then kept as its header block alone, not as a second whole
  copy of the message through the heaviest work of the send (and whole again where the stamp changed
  the body, as it does for bare-LF line ends);
* capture mode still records the request body (and only for the mailboxes it records): the access
  record keeps the body for it and for nothing else, and lets go of it once the exchange has been
  handed to the writer.

Names the change adds are imported where they are used, so that each test fails by itself on the
code before it. The equivalence tests compare the new code with aiohttp's own and with the standard
library's decoder: they pass before the change as well, and guard what it must not change.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import gc
import json
import random
import sys
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote
from xml.etree.ElementTree import Element as XmlElement
from xml.etree.ElementTree import fromstring
from xml.sax.saxutils import escape

import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from aiohttp.web_protocol import RequestPayloadError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import accesslog
from pyexchangeserver.accesslog import AccessRecord, ClientClosedRequestError, read_request_body
from pyexchangeserver.config import Config
from pyexchangeserver.eas import transport as eas_transport
from pyexchangeserver.eas.commands import PREPARERS as EAS_PREPARERS
from pyexchangeserver.eas.commands import Preparer as EasPreparer
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.ews.access import build_access_context
from pyexchangeserver.ews.operations import createitem
from pyexchangeserver.ews.operations.base import PREPARERS, EwsReadContext, Preparer
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope, parse_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    add_alias,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    remove_alias,
    session_scope,
    user_by_address,
)
from pyexchangeserver.trafficcapture import TrafficCapture, install_capture

MIB = 1 << 20
#: The message of the memory tests: 8 MiB once it is MIME (a photo of random bytes, a third more as
#: base64), as the spec's quick stand-in for the harness's 45 MiB of photos.
MESSAGE_BYTES = 8 * MIB

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
PASSWORD = "pw"

#: Argon2 is slow on purpose: every world seeds accounts, and they share this one hash of "pw".
_PW_HASH = hash_password(PASSWORD)

#: One copy of the message, with room for the small objects a request carries (headers, the tree,
#: the parser's buffers). A second whole copy is 1.0 more, so the bound tells one from two.
ONE_COPY = 1.25
#: The XML text of a MimeContent (a third more than the message) with the same room.
TEXT_ONLY = 1.6


# --------------------------------------------------------------------------- #
# Measuring: tracemalloc, with what the test itself built before the count counted out
# --------------------------------------------------------------------------- #


class Memory:
    """``tracemalloc`` started once the test's own copies exist: what it reads is what the server
    made (the worker threads' allocations are traced too)."""

    def __init__(self) -> None:
        gc.collect()
        tracemalloc.start()
        self.base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()

    def alive(self) -> int:
        return tracemalloc.get_traced_memory()[0] - self.base

    def peak(self) -> int:
        return tracemalloc.get_traced_memory()[1] - self.base

    def stop(self) -> None:
        tracemalloc.stop()


def _times(measured: int | float, message: int) -> str:
    return f"{measured / message:.2f} x the message"


# --------------------------------------------------------------------------- #
# A server as __main__ serves it: EAS and EWS on one app, a read-only engine, a spy for the request
# --------------------------------------------------------------------------- #


@dataclass
class Seen:
    """What the spy middleware saw of one request when its handler returned: the request and the
    access record (the objects aiohttp keeps across the keep-alive wait), and how many bytes of
    body the record held then (never the body itself, which would be a reference of the test's)."""

    request: web.Request
    record: AccessRecord | None
    held: int | None


@dataclass
class World:
    client: TestClient
    app: web.Application
    factory: sessionmaker[Session]
    seen: list[Seen]
    directory: Path
    capture: TrafficCapture | None


def _provision(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")


@asynccontextmanager
async def serving(tmp_path: Path, *, capture: tuple[str, ...] = ()) -> AsyncIterator[World]:
    """The app ``__main__`` builds for EAS and EWS, over a file database, with a spy middleware
    inside the access log's (it sees the record before the log line and the capture hand-off).
    ``capture`` lists the mailboxes traffic capture records."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
        )
        url = f"sqlite+pysqlite:///{tmp_path / 'intake.db'}"
        engine = create_db_engine(url)
        init_schema(engine)
        factory = create_session_factory(engine)
        _provision(factory)
        read_engine = create_read_only_engine(url)
        read_factory = create_read_session_factory(read_engine)
        app = build_eas_app(factory, read_factory=read_factory)
        add_ews_routes(app, factory, read_factory=read_factory)
        directory = tmp_path / "captures"
        installed = None
        if capture:
            installed = install_capture(
                app, Config(capture_mailboxes=frozenset(capture), capture_dir=directory)
            )
            assert installed is not None
        seen: list[Seen] = []

        @web.middleware
        async def spy(
            request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
        ) -> web.StreamResponse:
            try:
                return await handler(request)
            finally:
                record = request.get(accesslog._RECORD_KEY)
                held = getattr(record, "request_body", None)
                seen.append(Seen(request, record, len(held) if held is not None else None))
                held = None

        app.middlewares.append(spy)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            yield World(client, app, factory, seen, directory, installed)
        finally:
            await client.close()
            read_engine.dispose()
            engine.dispose()


# --------------------------------------------------------------------------- #
# The requests, built before the count starts
# --------------------------------------------------------------------------- #


def _photo_mime(
    total: int,
    *,
    from_: str = ALICE,
    to: str = CAROL,
    cc: str | None = None,
    seed: int = 1,
    stamped: bool = True,
    crlf: bool = False,
) -> bytes:
    """A phone's or the Mac's message of about ``total`` bytes: From / To (/ Cc) / Subject, a line
    of text and one photo of random bytes (base64 adds a third, so the photo is three quarters).

    ``stamped``: with a Date and a Message-ID, as a phone sends it (the server then changes no
    header); without, as Mail 844 sends it (the server writes both, and the message it goes on as
    is a new serialization of the one decoded). ``crlf``: line ends as they are on the wire; the
    standard library's default is a bare LF, which a serialization for the wire changes to CRLF
    (and the body with it)."""
    message = EmailMessage()
    message["From"] = f"Sender <{from_}>"
    message["To"] = to
    if cc is not None:
        message["Cc"] = cc
    message["Subject"] = "Photos"
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = f"<intake-{seed}@example.com>"
    message.set_content("The photo is attached.\n")
    message.add_attachment(
        random.Random(seed).randbytes(total * 3 // 4),
        maintype="image",
        subtype="jpeg",
        filename="IMG_0001.jpg",
    )
    return message.as_bytes(policy=policy.SMTP) if crlf else message.as_bytes()


def _basic(user: str = ALICE, password: str = PASSWORD) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def eas_query(command: str = "SendMail", device_id: str = "phone-1") -> EasQuery:
    return EasQuery(
        command=command, device_id=device_id, device_type="iPhone", protocol_version="16.1"
    )


def eas_send_request(mime: bytes, client_id: str = "c-1") -> tuple[str, bytes]:
    """An EAS SendMail as the iPhone sends it: the URL and the WBXML body (ClientId, Mime)."""
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    request.add(Element("ComposeMail", "Mime", data=mime))
    query = build_base64_query(eas_query())
    return f"{EAS_PATH}?{quote(query, safe='')}", encode(request)


def _boxes(tag: str, *addresses: str) -> str:
    inner = "".join(
        f"<t:Mailbox><t:EmailAddress>{escape(a)}</t:EmailAddress></t:Mailbox>" for a in addresses
    )
    return f"<t:{tag}>{inner}</t:{tag}>"


def _beside() -> str:
    """The elements Mail sends after the MimeContent (the blind recipient ONLY there, and the
    From), as the Mac's pair of requests carries them."""
    return (
        _boxes("ToRecipients", CAROL)
        + _boxes("BccRecipients", DAN)
        + f"<t:From><t:Mailbox><t:EmailAddress>{ALICE}</t:EmailAddress></t:Mailbox></t:From>"
    )


def ews_create_body(mime_text: str, *, disposition: str = "SendOnly", beside: str = "") -> str:
    """The m:CreateItem of one t:Message whose t:MimeContent holds ``mime_text`` (already base64,
    or whatever the test wants the server to make of it), with ``beside`` after it."""
    return (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:Message>'
        f"<t:MimeContent>{mime_text}</t:MimeContent>{beside}"
        "</t:Message></m:Items></m:CreateItem>"
    )


def ews_create_request(mime_text: str, *, beside: str | None = None) -> bytes:
    """The whole SOAP request of a CreateItem SendOnly, as the Mac sends it (the elements beside
    the MIME unless ``beside`` says what else)."""
    body = ews_create_body(mime_text, beside=_beside() if beside is None else beside)
    return build_request_envelope(body).encode("utf-8")


def _code(response: XmlElement) -> str:
    node = next(response.iter(f"{{{NS_M}}}ResponseCode"), None)
    assert node is not None and node.text is not None
    return node.text


async def _post_eas(world: World, url: str, payload: bytes, user: str = ALICE) -> int:
    response = await world.client.post(
        url, data=payload, headers={**_basic(user), "Content-Type": WBXML_CONTENT_TYPE}
    )
    await response.read()
    return response.status


async def _post_ews(world: World, payload: bytes, user: str = ALICE) -> XmlElement:
    response = await world.client.post(
        EWS_PATH, data=payload, headers={**_basic(user), "Content-Type": "text/xml"}
    )
    text = await response.text()
    assert response.status == 200, text[:200]
    return fromstring(text)


# --------------------------------------------------------------------------- #
# The measurements (the tests below assert on them; a script prints them as a table)
# --------------------------------------------------------------------------- #


@dataclass
class Intake:
    """What one request held at the points that matter, in bytes above what the test held before:
    what was alive at each point, the most that had been alive by then, and what was alive after
    the response."""

    message: int
    points: dict[str, int]
    peaks: dict[str, int]
    after_response: int
    seen: Seen | None


async def measure_eas_send(tmp_path: Path, message_bytes: int = MESSAGE_BYTES) -> Intake:
    """One EAS SendMail of ``message_bytes``: what is alive when the command's preparation starts
    (the request is decoded, the body has nothing more to do) and after the response."""
    mime = _photo_mime(message_bytes)
    url, payload = eas_send_request(mime)
    points: dict[str, int] = {}
    peaks: dict[str, int] = {}
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            memory = Memory()
            try:
                original = eas_transport._prepare
                send = EAS_PREPARERS["SendMail"]

                def decoded(*args: Any, **kwargs: Any) -> object:
                    points["decoded"], peaks["decoded"] = memory.alive(), memory.peak()
                    return original(*args, **kwargs)

                def compute(facts: Any, held: ExitStack) -> object:
                    points["read"], peaks["read"] = memory.alive(), memory.peak()
                    return send.compute(facts, held)

                patch.setattr(eas_transport, "_prepare", decoded)
                patch.setitem(
                    EAS_PREPARERS, "SendMail", EasPreparer(read=send.read, compute=compute)
                )
                assert await _post_eas(world, url, payload) == 200
                gc.collect()
                after = memory.alive()
            finally:
                memory.stop()
        seen = next((s for s in world.seen if s.request.path == EAS_PATH), None)
        return Intake(len(mime), points, peaks, after, seen)


async def measure_ews_create(tmp_path: Path, message_bytes: int = MESSAGE_BYTES) -> Intake:
    """One EWS CreateItem SendOnly of the Mac's MIME (and the elements beside it): what is alive
    when the XML has been parsed (the read step starts), when the read step is over, and when the
    message has been decoded (its header block is about to be checked), and after the response."""
    mime = _photo_mime(message_bytes, seed=2, stamped=False, crlf=True)
    payload = ews_create_request(base64.b64encode(mime).decode("ascii"))
    points: dict[str, int] = {}
    peaks: dict[str, int] = {}
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            memory = Memory()
            try:
                original = PREPARERS["CreateItem"]
                original_check = createitem._check_header_block

                def read(rc: Any) -> Any:
                    points["parsed"], peaks["parsed"] = memory.alive(), memory.peak()
                    return original.read(rc)

                def compute(facts: Any, held: ExitStack) -> object:
                    points["read"], peaks["read"] = memory.alive(), memory.peak()
                    return original.compute(facts, held)

                def check(config: Any, raw: bytes) -> None:
                    if "decoded" not in points:
                        points["decoded"], peaks["decoded"] = memory.alive(), memory.peak()
                    original_check(config, raw)

                patch.setitem(PREPARERS, "CreateItem", Preparer(read=read, compute=compute))
                # (the header block is checked first now: the structure
                # is checked as the message is read, a step after)
                patch.setattr(createitem, "_check_header_block", check)
                answer = await _post_ews(world, payload)
                assert _code(answer) == "NoError"
                gc.collect()
                after = memory.alive()
            finally:
                memory.stop()
        seen = next((s for s in world.seen if s.request.path.lower() == EWS_PATH.lower()), None)
        return Intake(len(mime), points, peaks, after, seen)


def _large_values(owner: object, minimum: int = 64 * 1024) -> list[str]:
    """The attributes of ``owner`` (its ``__dict__`` or its slots) that hold a buffer of at least
    ``minimum`` bytes: whatever they are called."""
    names = (
        list(vars(owner)) if hasattr(owner, "__dict__") else list(getattr(owner, "__slots__", ()))
    )
    return [
        name
        for name in names
        if isinstance(value := getattr(owner, name, None), bytes | bytearray | memoryview)
        and len(value) >= minimum
    ]


def _left_behind(seen: Seen | None) -> list[str]:
    """What the request (and the stream it reads), the access record and everything the request
    keeps in its own mapping still hold of the body: aiohttp's ``read()`` cache, the record's
    field, and any other attribute that holds a buffer of 64 KiB or more."""
    assert seen is not None, "the spy saw no request"
    left = [f"the request's {name}" for name in _large_values(seen.request)]
    left += [f"the request's stream's {name}" for name in _large_values(seen.request.content)]
    for key, value in list(seen.request.items()):
        left += [f"{type(value).__name__} {key!s} {name}" for name in _large_values(value)]
    if seen.record is not None:
        left += [f"the access record's {name}" for name in _large_values(seen.record)]
    return left


# --------------------------------------------------------------------------- #
# 1. The read: once, held once, and the same answers as aiohttp's
# --------------------------------------------------------------------------- #


def _stream(loop: asyncio.AbstractEventLoop) -> StreamReader:
    """A request body stream as a connection feeds it (its protocol is a stand-in that is
    connected and can be told to pause and resume the reading)."""
    return StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)


def _chunks(size: int, piece: int, seed: int = 0) -> list[bytes]:
    data = random.Random(seed).randbytes(size)
    return [data[start : start + piece] for start in range(0, size, piece)]


async def _feed(payload: StreamReader, chunks: list[bytes]) -> None:
    """The chunks as a connection delivers them, a turn of the event loop apart (the reader has
    taken each before the next arrives), then the end of the body."""
    for chunk in chunks:
        payload.feed_data(chunk)
        await asyncio.sleep(0)
    payload.feed_eof()


def _request(payload: StreamReader, limit: int) -> web.Request:
    return make_mocked_request("POST", "/x", payload=payload, client_max_size=limit)


async def test_the_read_peaks_at_the_body_not_at_twice_the_body() -> None:
    """aiohttp's read() grows a bytearray and then copies it into bytes: 2.0 x the body at the end
    of the read. One buffer, handed over as it is, costs the body (and the buffer's room to
    grow)."""
    chunks = _chunks(MESSAGE_BYTES, 64 * 1024)
    loop = asyncio.get_running_loop()
    payload = _stream(loop)
    request = _request(payload, 64 * MIB)
    feeder = asyncio.ensure_future(_feed(payload, chunks))
    memory = Memory()
    try:
        body = await read_request_body(request)
        peak = memory.peak()
    finally:
        memory.stop()
    await feeder
    assert len(body) == MESSAGE_BYTES and body == b"".join(chunks)
    assert peak <= 1.2 * MESSAGE_BYTES, f"the read peaked at {_times(peak, MESSAGE_BYTES)}"


async def test_the_read_leaves_no_cached_copy_on_the_request() -> None:
    """The request outlives its response (aiohttp's ``start()`` keeps it across the keep-alive
    wait), so a body cached on it is held for as long as the connection waits."""
    size = 4 * MIB
    chunks = _chunks(size, 64 * 1024, seed=1)
    loop = asyncio.get_running_loop()
    payload = _stream(loop)
    request = _request(payload, 64 * MIB)
    feeder = asyncio.ensure_future(_feed(payload, chunks))
    memory = Memory()
    try:
        body = await read_request_body(request)
        await feeder
        assert getattr(request, "_read_bytes", None) is None
        del body
        gc.collect()
        alive = memory.alive()
    finally:
        memory.stop()
    assert alive <= 0.1 * size, f"the request still holds {_times(alive, size)}"


@pytest.mark.parametrize("limit", [0, 1000, 1 << 16], ids=["no cap", "1000", "64 KiB"])
@pytest.mark.parametrize("size", [0, 1, 999, 1000, 1001, 1 << 16, (1 << 16) + 1, 3 * (1 << 16) + 7])
@pytest.mark.parametrize("piece", [4096, 1 << 20], ids=["pieces", "one piece"])
async def test_the_read_answers_as_aiohttps_read_does(limit: int, size: int, piece: int) -> None:
    """The same bytes, and for a body over the cap the same refusal (413, and its text), whether
    the body arrives in many pieces or in one: ``client_max_size`` of 0 is no cap."""
    loop = asyncio.get_running_loop()

    async def run(read: Callable[[web.Request], Awaitable[bytes]]) -> tuple[Any, ...]:
        payload = _stream(loop)
        request = _request(payload, limit)
        feeder = asyncio.ensure_future(_feed(payload, _chunks(size, piece, seed=size)))
        try:
            return ("ok", await read(request))
        except web.HTTPException as exc:
            return ("refused", exc.status, exc.text, type(exc))
        finally:
            await feeder

    old = await run(lambda request: request.read())
    new = await run(read_request_body)
    assert new == old
    over_the_cap = bool(limit) and size > limit
    assert (new[0] == "refused") == over_the_cap
    if over_the_cap:
        assert new[1] == 413


async def test_a_body_that_is_cut_off_is_a_hang_up_and_one_that_cannot_be_decoded_a_400() -> None:
    """The failures of the stream read are told as before (``request_body_errors``)."""
    loop = asyncio.get_running_loop()
    payload = _stream(loop)
    payload.feed_data(b"half a body")
    payload.set_exception(ConnectionResetError("Connection lost"))
    with pytest.raises(ClientClosedRequestError):
        await read_request_body(_request(payload, 1 << 20))

    payload = _stream(loop)
    payload.set_exception(RequestPayloadError("corrupt gzip"))
    with pytest.raises(web.HTTPBadRequest):
        await read_request_body(_request(payload, 1 << 20))


# --------------------------------------------------------------------------- #
# 2. The body is handed to the worker thread in one place that can be emptied
# --------------------------------------------------------------------------- #


def test_a_request_body_is_handed_over_once_and_the_holder_keeps_nothing() -> None:
    from pyexchangeserver.accesslog import RequestBody

    data = random.Random(5).randbytes(1000)
    body = RequestBody(data)
    assert body.size == 1000
    refs = sys.getrefcount(data)
    taken = body.take()
    assert taken is data and body.size == 1000
    del taken
    assert sys.getrefcount(data) == refs - 1, "the holder let go of what it handed over"
    with pytest.raises(RuntimeError):
        body.take()


async def test_the_worker_thread_lets_go_of_the_body_it_was_given(tmp_path: Path) -> None:
    """``_process_command`` decodes the body it is handed and keeps no reference to it: the holder
    is empty, and the thread's own argument and local are gone, before the command starts."""
    from pyexchangeserver.accesslog import RequestBody
    from pyexchangeserver.eas.auth import AuthCache

    _url, payload = eas_send_request(_photo_mime(64 * 1024, from_=BOB), "c-thread")
    body = RequestBody(payload)
    seen: list[int] = []
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            original = eas_transport._prepare

            def spy(*args: Any, **kwargs: Any) -> object:
                seen.append(sys.getrefcount(payload))
                return original(*args, **kwargs)

            patch.setattr(eas_transport, "_prepare", spy)
            await asyncio.to_thread(
                eas_transport._process_command,
                world.factory,
                AuthCache(),
                eas_query(),
                _basic(BOB)["Authorization"],
                None,
                body,
            )
    # (the test's own `payload` and the call's argument are all that is left once the body has been
    # decoded: the holder, the thread's argument and its local are not)
    assert seen == [2], "something still held the request body when the command started"
    assert sys.getrefcount(payload) == 2


# --------------------------------------------------------------------------- #
# 3. EAS SendMail: one copy of the message once the request is decoded; none after the response
# --------------------------------------------------------------------------- #


async def test_eas_once_the_request_is_decoded_one_copy_of_the_message_is_alive(
    tmp_path: Path,
) -> None:
    measured = await measure_eas_send(tmp_path)
    decoded = measured.points["decoded"]
    assert decoded <= ONE_COPY * measured.message, (
        f"the request was decoded and {_times(decoded, measured.message)} was alive: the body "
        "(aiohttp's cache, the handler's local, the access record) and the Mime slice, not one"
    )
    read = measured.points["read"]
    assert read <= ONE_COPY * measured.message, (
        f"the read step was over and {_times(read, measured.message)} was alive: the command "
        "was given a copy of the message, not the Mime"
    )


async def test_eas_after_the_response_nothing_of_the_body_is_left(tmp_path: Path) -> None:
    measured = await measure_eas_send(tmp_path, 4 * MIB)
    left = _left_behind(measured.seen)
    assert not left, left
    assert measured.after_response <= 0.3 * measured.message, (
        f"after the response {_times(measured.after_response, measured.message)} was still alive"
    )


# --------------------------------------------------------------------------- #
# 4. EWS CreateItem: the text, the decode and the body
# --------------------------------------------------------------------------- #


async def test_ews_once_the_xml_is_parsed_only_its_text_is_alive(tmp_path: Path) -> None:
    measured = await measure_ews_create(tmp_path)
    parsed = measured.points["parsed"]
    assert parsed <= TEXT_ONLY * measured.message, (
        f"the XML was parsed and {_times(parsed, measured.message)} was alive: the request body "
        "(1.33 x) was still held beside the text (1.33 x)"
    )
    read = measured.points["read"]
    assert read <= TEXT_ONLY * measured.message, (
        f"the read step was over and {_times(read, measured.message)} was alive"
    )


async def test_ews_once_the_message_is_decoded_one_copy_and_no_text_is_alive(
    tmp_path: Path,
) -> None:
    measured = await measure_ews_create(tmp_path)
    decoded = measured.points["decoded"]
    assert decoded <= ONE_COPY * measured.message, (
        f"the MIME was decoded and {_times(decoded, measured.message)} was alive: the message "
        "(1.0 x) with the text of the element (1.33 x) or the request body (1.33 x) beside it"
    )


async def test_ews_after_the_response_nothing_of_the_body_is_left(tmp_path: Path) -> None:
    measured = await measure_ews_create(tmp_path, 4 * MIB)
    left = _left_behind(measured.seen)
    assert not left, left
    assert measured.after_response <= 0.3 * measured.message, (
        f"after the response {_times(measured.after_response, measured.message)} was still alive"
    )


async def test_the_text_of_the_element_goes_once_the_message_has_been_decoded(
    tmp_path: Path,
) -> None:
    """The compute step decodes the MimeContent and lets go of its text: the element no longer
    holds 1.33 x the message, and the message is what the change was made of."""
    mime = _photo_mime(64 * 1024)
    text = base64.b64encode(mime).decode("ascii")
    body = ews_create_body(text, beside=_beside())
    async with serving(tmp_path) as world:
        header, request = parse_envelope(build_request_envelope(body).encode("utf-8"))
        content = next(request.iter(f"{{{NS_T}}}MimeContent"))
        assert content.text == text
        with world.factory() as session:
            user = user_by_address(session, ALICE)
            assert user is not None
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            access = build_access_context(session, user, mailbox, header)
            facts = createitem._read_step(
                EwsReadContext(session, user, access, request, header, None)
            )
    assert facts is not None
    with ExitStack() as held:
        prepared = createitem._compute(facts, held)
    ready = prepared.items[0]
    assert ready.refusal is None and ready.raw == mime
    assert content.text is None, "the element still holds the base64 text of the message"


# --------------------------------------------------------------------------- #
# 5. The decode answers as b64decode did
# --------------------------------------------------------------------------- #


def _decode_old(text: str) -> tuple[Any, ...]:
    try:
        return ("ok", base64.b64decode(text))
    except ValueError as exc:
        return ("invalid", type(exc).__name__, str(exc))


def _decode_new(text: str) -> tuple[Any, ...]:
    try:
        return ("ok", binascii.a2b_base64(text))
    except ValueError as exc:
        return ("invalid", type(exc).__name__, str(exc))


def test_a2b_base64_of_the_text_answers_as_b64decode_of_it_over_a_corpus() -> None:
    """``binascii.a2b_base64`` takes the ``str`` (no ASCII copy of 1.33 x the message first) and
    gives, for the standard library's decoder, the same bytes and the same refusal (type and
    message) for good and bad input alike: padding, whitespace, bytes outside the alphabet,
    text after the padding, non-ASCII characters."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    rng = random.Random(11)
    cases = [
        "", "=", "==", "====", "A", "AA", "AAA", "AAAA", "AA==", "AAA=", "AAAAA", "AAAAAA",
        "QQ==QUJD", "QQ=", "Q===", "QUJD\r\nREVG\n", " Q U J D ", "QUJD\x00REVG", "QUJD\u00e9REVG",
        "\u00e9", "QUJD-_", "QUJD=REVG", "QQ==\n", "QUI=\nQUJD", "====QUJD", "QUJD====",
        "\ud800", "QUJD\U0001f600", "QUJD\ufeff", "QUJD\u2028REVG", "   ", "\n\n",
    ]  # fmt: skip
    for _ in range(3000):
        pool = alphabet + "=" * 4 + " \r\n\t-_.\x00\x7f\x80\u00e9"
        cases.append("".join(rng.choice(pool) for _ in range(rng.randrange(0, 40))))
    for _ in range(300):
        text = base64.b64encode(rng.randbytes(rng.randrange(0, 60))).decode()
        at = rng.randrange(0, len(text) + 1)
        cases.append(text[:at] + rng.choice(["=", "==", " ", "\n", "!", "\u00e9", "A"]) + text[at:])
    different = [text for text in cases if _decode_old(text) != _decode_new(text)]
    assert different == []


_VALID = _photo_mime(2048, seed=9)
_VALID_TEXT = base64.b64encode(_VALID).decode("ascii")
_BAD_BASE64 = "ErrorMimeContentInvalidBase64String"
_NON_ASCII_TEXT = _VALID_TEXT[:100] + "\u00e9" + _VALID_TEXT[100:]


def _wrapped(text: str, width: int, joiner: str) -> str:
    return joiner.join(text[i : i + width] for i in range(0, len(text), width))


#: Each: what t:MimeContent holds, how ``b64decode`` takes it ("message": it decodes to the
#: message; "bad": it is refused as base64; "other": it decodes to something that is no message),
#: and what the server answers (the same as before the change).
_ANSWERS = [
    pytest.param(_VALID_TEXT, "message", "NoError", id="valid"),
    pytest.param(_wrapped(_VALID_TEXT, 76, "\n"), "message", "NoError", id="76-column lines"),
    pytest.param(_wrapped(_VALID_TEXT, 40, " "), "message", "NoError", id="spaces"),
    pytest.param(_wrapped(_VALID_TEXT, 64, "&#10;"), "message", "NoError", id="references"),
    pytest.param(_VALID_TEXT + "!!!!", "message", "NoError", id="characters outside the alphabet"),
    pytest.param(_VALID_TEXT[:-1], "bad", _BAD_BASE64, id="one character short"),
    pytest.param("A", "bad", _BAD_BASE64, id="one character"),
    pytest.param("AAAAA", "bad", _BAD_BASE64, id="five characters"),
    pytest.param("QQ=", "bad", _BAD_BASE64, id="padding short"),
    pytest.param(_NON_ASCII_TEXT, "bad", _BAD_BASE64, id="non-ASCII"),
    pytest.param("", "other", "ErrorMimeContentInvalid", id="empty"),
    pytest.param("   ", "other", "ErrorMimeContentInvalid", id="blank"),
    pytest.param("QQ==QUJD", "other", "ErrorMimeContentInvalid", id="text after the padding"),
    pytest.param("QUJD", "other", "ErrorMimeContentInvalid", id="decodes, and is no message"),
]  # fmt: skip


@pytest.mark.parametrize(("text", "kind", "code"), _ANSWERS)
async def test_every_kind_of_mime_content_is_answered_as_it_was(
    tmp_path: Path, text: str, kind: str, code: str
) -> None:
    """The refusal of invalid base64 (``ErrorMimeContentInvalidBase64String``) and of content that
    decodes to no message (``ErrorMimeContentInvalid``) stand for every shape of text: whitespace,
    padding, bytes outside the alphabet, text after the padding. (Each case says how ``b64decode``
    takes it, which is what the handler gave before the change.)"""
    as_read = fromstring(f"<a>{text}</a>").text or ""  # the text as the XML parser gives it
    old = _decode_old(as_read)
    if kind == "message":
        assert old == ("ok", _VALID)
    elif kind == "bad":
        assert old[0] == "invalid"
    else:
        assert old[0] == "ok" and old[1] != _VALID
    async with serving(tmp_path) as world:
        answer = await _post_ews(world, ews_create_request(text))
    assert _code(answer) == code


# --------------------------------------------------------------------------- #
# 6. A message prepared again inside its transaction is not decoded again from a text that is gone
# --------------------------------------------------------------------------- #


async def test_a_message_prepared_again_inside_its_transaction_is_not_decoded_again(
    tmp_path: Path,
) -> None:
    """The caller's aliases change between the phases, so the commit prepares the message once
    more (it did before the change as well). The element's text went when the message was decoded,
    so the second preparation takes the first one's decode: the MIME is decoded and checked once,
    and the gate, run again on it, sends the message from the alias that has come."""
    alias = "late@alias.test"
    mime = _photo_mime(32 * 1024, from_=alias)
    payload = ews_create_request(base64.b64encode(mime).decode("ascii"), beside="")
    decoded: list[int] = []
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            original = PREPARERS["CreateItem"]
            parsable = createitem._is_parsable_mime

            def counting(raw: bytes) -> bool:
                decoded.append(len(raw))
                return parsable(raw)

            def compute(facts: Any, held: ExitStack) -> object:
                result = original.compute(facts, held)
                with session_scope(world.factory) as session:
                    user = user_by_address(session, ALICE)
                    assert user is not None
                    add_alias(session, user, alias)  # between the phases
                return result

            patch.setattr(createitem, "_is_parsable_mime", counting)
            patch.setitem(PREPARERS, "CreateItem", Preparer(read=original.read, compute=compute))
            answer = await _post_ews(world, payload)
    assert _code(answer) == "NoError"
    assert decoded == [len(mime)], "the MIME was decoded and checked more than once"


def _stamped_for_the_wire(raw: bytes) -> bytes:
    """What the send's stamp makes of a message with no Date and no Message-ID."""
    from pyexchangeserver.smtp.submission import stamp_for_sender

    return stamp_for_sender(raw, ALICE)


@pytest.mark.parametrize(
    ("raw", "start"),
    [
        (b"A: 1\r\nB: 2\r\n\r\nbody", 14),
        (b"A: 1\nB: 2\n\nbody", 11),
        (b"A: 1\r\n\r\nbody\n\nmore", 8),
        (b"A: 1\n\nbody\r\n\r\nmore", 6),
        (b"A: 1\nB: 2", 9),
        (b"", 0),
        (b"\n\nbody", 2),
    ],
)
def test_the_body_of_a_message_starts_after_its_first_blank_line(raw: bytes, start: int) -> None:
    assert createitem._body_start(raw) == start


def test_a_decode_shares_its_body_with_the_message_the_item_goes_on_as() -> None:
    """The Mac's message has no Date and no Message-ID, so the message it goes on as is a new one
    (the stamp writes both). Its body is the decoded MIME's, byte for byte, so the decoded MIME is
    kept as its header block and the final message, and rebuilt (exactly) only if the message is
    prepared again."""
    raw = _photo_mime(300 * 1024, stamped=False, crlf=True)
    final = _stamped_for_the_wire(raw)
    assert final is not raw and final != raw
    memo = createitem._Mime()
    memo.done, memo.raw = True, raw
    memo.settle(final)
    assert memo.raw is None, "the decoded MIME was kept whole beside the message it went on as"
    assert memo.head is not None and len(memo.head) < 2048
    rebuilt = memo.decoded()
    assert rebuilt == raw and rebuilt is not raw


def test_a_decode_whose_body_the_stamp_changed_is_kept_whole() -> None:
    """A message with bare-LF line ends is written for the wire with CRLF, body included: the body
    is not the decoded MIME's, so the decoded MIME is what a second preparation starts from."""
    raw = _photo_mime(300 * 1024, stamped=False, crlf=False)
    final = _stamped_for_the_wire(raw)
    assert final != raw
    memo = createitem._Mime()
    memo.done, memo.raw = True, raw
    memo.settle(final)
    assert memo.raw is raw and memo.decoded() is raw


def test_whatever_the_item_went_on_as_the_decode_is_given_back_exactly_over_a_corpus() -> None:
    """The decoded MIME must come back byte for byte, whichever way it was kept (whole, or as its
    header block and the final message): random messages (header lines of both line ends, a
    blank line or none, bodies holding blank lines of their own, 8-bit bytes) and every kind of
    final message: the very bytes, another header block over the same body, a body that is not
    the same (cut, extended, one byte changed, line ends changed), no body at all, and unrelated
    bytes."""
    rng = random.Random(23)

    def message() -> bytes:
        newline = rng.choice([b"\r\n", b"\n"])
        head = newline.join(
            b"X-%d: %s" % (n, bytes(rng.randrange(32, 127) for _ in range(rng.randrange(0, 30))))
            for n in range(rng.randrange(0, 6))
        )
        body = bytes(rng.choice(b"ab\r\n \xff") for _ in range(rng.randrange(0, 200)))
        gap = rng.choice([newline * 2, newline * 2, b"", newline])
        return head + gap + body

    shared = whole = 0
    for _ in range(600):
        raw = message()
        start = createitem._body_start(raw)
        body = raw[start:]
        other = message()
        finals = [
            raw,
            b"Date: x\r\nMessage-ID: <y>\r\n" + raw[:start].rstrip(b"\r\n") + b"\r\n\r\n" + body,
            raw[:start] + body[: len(body) // 2],
            raw[:start] + body + b"tail",
            raw[:start] + body.replace(b"\n", b"\r\n"),
            raw[:start] + (bytes([body[0] ^ 1]) + body[1:] if body else b"x"),
            raw[:start].rstrip(b"\r\n") + b"\r\n",
            other,
            b"",
        ]
        for final in finals:
            memo = createitem._Mime()
            memo.done, memo.raw = True, raw
            memo.settle(final)
            assert memo.decoded() == raw, (raw, final)
            if memo.raw is None:
                shared += 1
            else:
                whole += 1
                assert memo.raw is raw
            memo.let_go()
    assert shared > 500 and whole > 500, (shared, whole)  # both ways of keeping it were exercised


def test_a_decode_that_the_item_went_on_as_is_kept_once_and_can_be_let_go() -> None:
    raw = _photo_mime(64 * 1024)
    memo = createitem._Mime()
    memo.done, memo.raw = True, raw
    memo.settle(raw)  # nothing changed: the very bytes
    assert memo.raw is raw and memo.decoded() is raw
    memo.let_go()
    assert memo.raw is None and memo.head is None and memo.final is None
    with pytest.raises(AssertionError):
        createitem._mime_content(_mime_element(""), None, memo)


def _mime_element(text: str) -> XmlElement:
    element = XmlElement(f"{{{NS_T}}}MimeContent")
    element.text = text
    return element


async def test_a_message_the_server_stamps_is_alive_once_while_its_submission_is_prepared(
    tmp_path: Path,
) -> None:
    """The Mac's message (no Date, no Message-ID, CRLF) goes on as a new message once stamped. Where
    the submission is prepared (the heaviest work of the send) one copy of it is alive, not the
    decoded MIME beside the stamped one."""
    mime = _photo_mime(MESSAGE_BYTES, stamped=False, crlf=True, seed=3)
    payload = ews_create_request(base64.b64encode(mime).decode("ascii"))
    points: dict[str, int] = {}
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            memory = Memory()
            try:
                original = createitem.prepare_submission

                def spy(raw: bytes, **kwargs: Any) -> Any:
                    points["submission"] = memory.alive()
                    return original(raw, **kwargs)

                patch.setattr(createitem, "prepare_submission", spy)
                assert _code(await _post_ews(world, payload)) == "NoError"
            finally:
                memory.stop()
    # (what the one reading of the message holds beside it now: the
    # decoded photos, which every copy is stored from. A second copy of the message, or the decoded
    # MIME beside the stamped one, would be 1.0 x more than this.)
    from pyexchangeserver.content.mime import parse_message

    reading = sum(len(a.content) for a in parse_message(mime).attachments)
    assert points["submission"] <= ONE_COPY * len(mime) + reading, (
        f"the submission was prepared and {_times(points['submission'], len(mime))} was alive"
    )


async def _alive_when_the_message_is_stored(tmp_path: Path, mime: bytes) -> int:
    """What is alive when the commit starts to store the one message of a CreateItem."""
    payload = ews_create_request(base64.b64encode(mime).decode("ascii"))
    points: dict[str, int] = {}
    async with serving(tmp_path) as world:
        with pytest.MonkeyPatch.context() as patch:
            memory = Memory()
            try:
                original = createitem._store

                def spy(*args: Any, **kwargs: Any) -> str:
                    points["store"] = memory.alive()
                    return original(*args, **kwargs)

                patch.setattr(createitem, "_store", spy)
                assert _code(await _post_ews(world, payload)) == "NoError"
            finally:
                memory.stop()
    return points["store"]


async def test_the_decode_is_let_go_of_before_the_commit_when_nothing_changed(
    tmp_path: Path,
) -> None:
    """A message whose body the stamp changes keeps its decoded MIME whole, for a second
    preparation. Once the write phase has found that nothing changed there is none, and the commit
    starts with no more alive than for a message that shares its body (4 MiB each)."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    shared = await _alive_when_the_message_is_stored(
        tmp_path / "a", _photo_mime(4 * MIB, stamped=False, crlf=True, seed=4)
    )
    whole = await _alive_when_the_message_is_stored(
        tmp_path / "b", _photo_mime(4 * MIB, stamped=False, crlf=False, seed=5)
    )
    assert whole - shared <= 0.3 * 4 * MIB, (
        f"the commit began with {_times(whole - shared, 4 * MIB)} more alive for the message "
        "whose decode is kept whole"
    )


@pytest.mark.parametrize("crlf", [True, False], ids=["CRLF: the body is shared", "LF: kept whole"])
async def test_a_stamped_message_prepared_again_is_gated_again_on_what_was_decoded(
    tmp_path: Path, crlf: bool
) -> None:
    """The message is From an alias, which Alice has when it is prepared; it is gone when the commit
    looks, so the commit prepares the message again and the gate refuses it. That second preparation
    starts from the decoded MIME as it was (its From, which is what the gate decides on), rebuilt
    from the header block and the message that was stamped, or kept whole. The MIME is decoded
    and checked once."""
    alias = "gone@alias.test"
    mime = _photo_mime(64 * 1024, from_=alias, stamped=False, crlf=crlf)
    payload = ews_create_request(base64.b64encode(mime).decode("ascii"), beside="")
    decoded: list[int] = []
    async with serving(tmp_path) as world:
        with session_scope(world.factory) as session:
            user = user_by_address(session, ALICE)
            assert user is not None
            add_alias(session, user, alias)
        with pytest.MonkeyPatch.context() as patch:
            original = PREPARERS["CreateItem"]
            parsable = createitem._is_parsable_mime

            def counting(raw: bytes) -> bool:
                decoded.append(len(raw))
                return parsable(raw)

            def compute(facts: Any, held: ExitStack) -> object:
                result = original.compute(facts, held)
                with session_scope(world.factory) as session:
                    remove_alias(session, alias)  # between the phases
                return result

            patch.setattr(createitem, "_is_parsable_mime", counting)
            patch.setitem(PREPARERS, "CreateItem", Preparer(read=original.read, compute=compute))
            answer = await _post_ews(world, payload)
        with session_scope(world.factory) as session:
            queued = session.scalar(select(func.count()).select_from(OutboundMessage))
    assert _code(answer) == "ErrorSendAsDenied"
    assert queued == 0
    assert decoded == [len(mime)], "the MIME was decoded and checked more than once"


# --------------------------------------------------------------------------- #
# 7. Capture mode still records the request body, and only for the mailboxes it records
# --------------------------------------------------------------------------- #


def _records(world: World) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for path in sorted(world.directory.glob("*.jsonl")):
        lines += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return lines


async def _written(world: World) -> None:
    assert world.capture is not None
    await asyncio.to_thread(world.capture.flush)


async def test_capture_mode_records_the_eas_request_body_it_always_recorded(
    tmp_path: Path,
) -> None:
    url, payload = eas_send_request(_photo_mime(512 * 1024))
    async with serving(tmp_path, capture=(ALICE,)) as world:
        assert await _post_eas(world, url, payload) == 200
        await _written(world)
        (record,) = _records(world)
        assert record["mailbox"] == ALICE and record["proto"] == "EAS" and record["status"] == 200
        assert record["request"]["size"] == len(payload)
        assert base64.b64decode(record["request"]["wbxml_b64"]) == payload
        (seen,) = [s for s in world.seen if s.request.path == EAS_PATH]
        assert seen.held == len(payload), "the record held the body for the capture"


async def test_capture_mode_records_the_ews_request_body_it_always_recorded(
    tmp_path: Path,
) -> None:
    payload = ews_create_request(base64.b64encode(_photo_mime(256 * 1024)).decode("ascii"))
    async with serving(tmp_path, capture=(ALICE,)) as world:
        assert _code(await _post_ews(world, payload)) == "NoError"
        await _written(world)
        (record,) = _records(world)
        assert record["mailbox"] == ALICE and record["proto"] == "EWS"
        assert record["request"]["size"] == len(payload)
        assert record["request"]["text"].encode("utf-8") == payload
        (seen,) = [s for s in world.seen if s.request.path.lower() == EWS_PATH.lower()]
        assert seen.held == len(payload)


async def test_capture_mode_still_reports_the_whole_size_of_a_body_it_cuts(tmp_path: Path) -> None:
    """A body over the capture's cap is stored cut and not decoded, and its ``size`` is the whole
    of it."""
    url, payload = eas_send_request(_photo_mime(3 * MIB))
    async with serving(tmp_path, capture=(ALICE,)) as world:
        assert await _post_eas(world, url, payload) == 200
        await _written(world)
        (record,) = _records(world)
        assert record["request"]["size"] == len(payload)
        assert record["request"].get("truncated") is True


async def test_the_access_record_holds_the_body_only_for_a_mailbox_capture_records(
    tmp_path: Path,
) -> None:
    """Bob is not a capture mailbox: his request is read, answered and logged, and the record never
    held his body (nothing but capture reads it). Alice's did."""
    url, bob_payload = eas_send_request(_photo_mime(128 * 1024, from_=BOB), "c-bob")
    _url, alice_payload = eas_send_request(_photo_mime(128 * 1024), "c-alice")
    async with serving(tmp_path, capture=(ALICE,)) as world:
        assert await _post_eas(world, url, bob_payload, user=BOB) == 200
        assert await _post_eas(world, url, alice_payload) == 200
        await _written(world)
        held = [s.held for s in world.seen if s.request.path == EAS_PATH]
        assert held[0] is None, "the access record held a body no capture reads"
        assert held[1] == len(alice_payload)
        assert [r["mailbox"] for r in _records(world)] == [ALICE]


async def test_the_access_record_lets_go_of_the_body_once_the_exchange_is_with_the_writer(
    tmp_path: Path,
) -> None:
    """The snapshot handed to the capture writer carries its own reference, so the record (which
    lives as long as the request, across the keep-alive wait) need not."""
    url, payload = eas_send_request(_photo_mime(128 * 1024))
    async with serving(tmp_path, capture=(ALICE,)) as world:
        assert await _post_eas(world, url, payload) == 200
        await _written(world)
        (seen,) = [s for s in world.seen if s.request.path == EAS_PATH]
        assert seen.record is not None and seen.record.request_body is None
        assert [r["request"]["size"] for r in _records(world)] == [len(payload)]


# --------------------------------------------------------------------------- #
# 8. What the WBXML decode keeps: the slice, never the body
# --------------------------------------------------------------------------- #


def test_the_decoded_mime_is_a_bytes_of_its_own_that_does_not_hold_the_body() -> None:
    """``Mime`` is the one copy of the message once the body is dropped: plain ``bytes`` (everything
    downstream reads bytes: the header block, the parser, the stored row), not a view of the body
    (the body would then be the copy, and a ``memoryview`` is not a ``bytes``), and ``decode``
    keeps no reference to the body it was given."""
    mime = _photo_mime(256 * 1024)
    _url, payload = eas_send_request(mime)
    refs = sys.getrefcount(payload)
    tree = decode(payload)
    mime_element = tree.find("Mime")
    assert mime_element is not None
    assert type(mime_element.data) is bytes and mime_element.data == mime
    assert mime_element.data is not payload
    assert sys.getrefcount(payload) == refs, "the tree holds a reference to the body"
    # whatever happens to the body's memory afterwards
    scrambled = bytearray(payload)
    scrambled[:] = b"\x00" * len(scrambled)
    assert mime_element.data == mime
