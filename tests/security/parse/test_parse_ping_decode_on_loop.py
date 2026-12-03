"""EAS Ping decodes its request on the event loop, and the multi-byte integer reader has no
length bound.

Attacker: any signed-in account (valid Basic credentials for its OWN mailbox), through BunkerWeb.
A gzip'd body (``Content-Encoding: gzip``, undone before the handler sees it) keeps the request to
a few hundred bytes.

Two halves of one finding:

* ``handle_post`` runs every ordinary command in a worker thread, and ``_process_command`` opens
  with ``decode(body)`` there. Ping takes ``run_ping`` instead, which called ``decode(body)`` ON
  THE EVENT LOOP: whatever makes a body slow to decode (below, a flood of elements) stops EAS
  push, EWS, SMTP, the web and every other client for as long as it takes.
* ``_Reader.mb_u_int32`` accepted any number of continuation bytes. Each one grows the integer by
  seven bits and shifts a bigger integer, so a run of them costs time that grows with the square
  of its length: a 136-byte gzip'd body held the loop for 1.08 s as a Ping (PARSE verifier).

Secure behaviour asserted:

* (a) while the server handles a Ping whose body is slow to decode -- a flood of elements, or a
  long run of continuation bytes -- the loop keeps running its timers (the longest gap between two
  ticks of a 5 ms timer stays under ``MAX_LOOP_GAP``). The status it gets is not asserted beyond
  "answered": refusing the body early and decoding it off the loop are both fine.
* (b) a multi-byte integer of more than five bytes, the most an unsigned 32-bit value needs, is
  refused with ``WbxmlError`` and a request carrying one with HTTP 400; one of five bytes is
  still read.
* (c) controls, which pass today and must stay green: an ordinary Ping is answered as before
  (heartbeat expiry, a waiting folder, the body-less re-issue, the validation statuses, garbage
  as 400).
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import time
from collections.abc import AsyncIterator, Callable
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.ping import MAX_HEARTBEAT
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode, encode
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

#: What a healthy loop shows: a worker thread decoding a quarter of a million elements costs it
#: 0.1 s at the very worst on a busy box (measured); decoded on the loop, the same bodies stall it
#: for 3 to 14 s.
MAX_LOOP_GAP = 0.5

#: Empty Folder elements in the flood Ping: one byte each, so 1 MB of body (a few hundred bytes
#: gzip'd) and a few seconds of decode on this box.
FLOOD_ELEMENTS = 1_000_000

#: Continuation bytes in the long-integer Ping: a run this long held the loop for seconds here.
CONTINUATION_RUN = 200_000

_PING_OPEN = bytes([0x00, 0x0D, 0x45])  # SWITCH_PAGE to the Ping page; <Ping> with content
_PING_EMPTY = encode(Element("Ping", "Ping"))[4:]  # the same page switch, then a bare <Ping/>

#: The value each integer of the header (and the opaque length) carries in ``_document``.
_INTEGERS = {"public_id": 1, "charset": 0x6A, "string_table_length": 0, "opaque_length": 3}


def _padded(value: int, length: int) -> bytes:
    """``value`` as a multi-byte integer of exactly ``length`` bytes (leading bytes carry zeros)."""
    return b"\x80" * (length - 1) + bytes([value])


def _document(place: str, length: int) -> bytes:
    """A decodable document in which the integer at ``place`` is written in ``length`` bytes."""
    written = {name: bytes([value]) for name, value in _INTEGERS.items()}
    written[place] = _padded(_INTEGERS[place], length)
    return (
        bytes([0x03])
        + written["public_id"]
        + written["charset"]
        + written["string_table_length"]
        + _PING_OPEN
        + bytes([0xC3])  # OPAQUE
        + written["opaque_length"]
        + b"abc"
        + bytes([0x01])  # END (Ping)
    )


def _flood_ping(count: int) -> bytes:
    """A Ping whose Folders element holds ``count`` empty Folder elements, one byte each."""
    one = encode(
        Element(
            "Ping",
            "Ping",
            children=[Element("Ping", "Folders", children=[Element("Ping", "Folder")])],
        )
    )
    # ... the Folder token, then END (Folders) and END (Ping)
    return one[:-3] + one[-3:-2] * count + one[-2:]


def _long_integer_ping(run: int) -> bytes:
    """A Ping behind a header whose public identifier is ``run`` continuation bytes long."""
    return bytes([0x03]) + b"\x81" + b"\x80" * run + b"\x00" + bytes([0x6A, 0x00]) + _PING_EMPTY


class _Ticker:
    """A 5 ms timer on the running loop that records the longest gap between two of its ticks."""

    def __init__(self) -> None:
        self.max_gap = 0.0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            last = now

    async def __aenter__(self) -> _Ticker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it get going
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._task is not None
        await self._task


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _url(command: str) -> str:
    query = build_base64_query(
        EasQuery(
            command=command,
            device_id="Parse7Device",
            device_type="TestClient",
            protocol_version="16.1",
        )
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _headers(*, gzipped: bool = False) -> dict[str, str]:
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    headers = {"Authorization": f"Basic {token}", "Content-Type": WBXML_CONTENT_TYPE}
    if gzipped:
        headers["Content-Encoding"] = "gzip"
    return headers


async def _post(client: TestClient, command: str, body: bytes, *, gzipped: bool = False) -> int:
    """The HTTP status the app answers ``body`` (sent as ``command``) with."""
    wire = gzip.compress(body) if gzipped else body
    response = await client.post(_url(command), data=wire, headers=_headers(gzipped=gzipped))
    await response.read()
    return response.status


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _inbox(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return str(fid)


# --------------------------------------------------------------------------- #
# (a) a Ping body that is slow to decode does not stall the loop
# --------------------------------------------------------------------------- #

_SLOW_PINGS: dict[str, Callable[[], bytes]] = {
    "flood_of_elements": lambda: _flood_ping(FLOOD_ELEMENTS),
    "long_run_of_continuation_bytes": lambda: _long_integer_ping(CONTINUATION_RUN),
}


@pytest.mark.parametrize("slow", sorted(_SLOW_PINGS))
async def test_a_ping_body_that_is_slow_to_decode_does_not_stall_the_event_loop(
    eas: Fixture, gc_quiet: None, slow: str
) -> None:
    """A signed-in account posts a few hundred gzip'd bytes that take seconds to decode as a Ping;
    the shared loop must keep ticking."""
    _factory, client = eas
    # Warm everything lazy (auth cache, DB connection, device row) with an ordinary Ping.
    assert await _post(client, "Ping", encode(Element("Ping", "Ping"))) == 200

    attack = _SLOW_PINGS[slow]()
    async with _Ticker() as ticker:
        status = await _post(client, "Ping", attack, gzipped=True)

    assert status in (200, 400), f"the Ping was not answered by the Ping path (HTTP {status})"
    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"the event loop stalled for {ticker.max_gap:.2f} s (limit {MAX_LOOP_GAP} s) while the "
        f"server decoded ONE Ping whose body is a {slow.replace('_', ' ')} ({len(attack):,} bytes, "
        f"{len(gzip.compress(attack))} gzip'd; answered {status}); every other command decodes "
        "in a worker thread"
    )


# --------------------------------------------------------------------------- #
# (b) a multi-byte integer is at most five bytes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("place", _INTEGERS)
def test_a_multi_byte_integer_of_five_bytes_is_still_read(place: str) -> None:
    tree = decode(_document(place, 5))
    assert (tree.ns, tree.tag, tree.data) == ("Ping", "Ping", b"abc")


@pytest.mark.parametrize("length", [6, 7, 64])
@pytest.mark.parametrize("place", _INTEGERS)
def test_a_multi_byte_integer_of_more_than_five_bytes_is_refused(place: str, length: int) -> None:
    """The value is small, so nothing else about the document is wrong: only its length is."""
    with pytest.raises(WbxmlError):
        decode(_document(place, length))


def test_a_long_run_of_continuation_bytes_is_refused_and_not_ground_through() -> None:
    started = time.perf_counter()
    with pytest.raises(WbxmlError):
        decode(_long_integer_ping(CONTINUATION_RUN))
    took = time.perf_counter() - started
    assert took < 0.1, f"{took:.2f} s to get through {CONTINUATION_RUN:,} continuation bytes"


@pytest.mark.parametrize("command", ["Ping", "FolderSync"])
async def test_a_request_with_an_over_long_integer_is_http_400(eas: Fixture, command: str) -> None:
    _factory, client = eas
    assert await _post(client, command, _document("public_id", 6)) == 400
    assert await _post(client, command, _document("string_table_length", 6)) == 400
    assert await _post(client, command, _long_integer_ping(CONTINUATION_RUN), gzipped=True) == 400


@pytest.mark.parametrize("command", ["Ping", "FolderSync"])
async def test_a_request_with_a_five_byte_integer_is_read_as_before(
    eas: Fixture, command: str
) -> None:
    _factory, client = eas
    assert await _post(client, command, _document("public_id", 5)) == 200


# --------------------------------------------------------------------------- #
# (c) controls: an ordinary Ping is answered exactly as before
# --------------------------------------------------------------------------- #


async def _primed(eas: Fixture) -> tuple[EasClient, str]:
    """A device that has FolderSynced and primed the (empty) inbox, and the inbox's id."""
    factory, client = eas
    eas_client = _client(client)
    fid = _inbox(factory)
    await eas_client.folder_sync("0")
    await eas_client.sync(fid, "0")
    return eas_client, fid


async def test_an_ordinary_ping_expires_with_status_1_after_its_heartbeat(eas: Fixture) -> None:
    eas_client, fid = await _primed(eas)
    started = time.monotonic()
    response = await eas_client.ping((fid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "1"
    assert time.monotonic() - started >= 0.9  # it was held for its heartbeat, not answered at once


async def test_an_ordinary_ping_reports_a_folder_with_waiting_mail(eas: Fixture) -> None:
    factory, _ = eas
    eas_client, fid = await _primed(eas)
    message = EmailMessage()
    message["From"] = "bob@example.net"
    message["To"] = "alice@example.com"
    message["Subject"] = "waiting"
    message.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, message.as_bytes())

    response = await eas_client.ping((fid, "Email"), heartbeat=15)

    assert _text(response, "Status") == "2"
    folders = response.find("Folders")
    assert folders is not None and [f.text for f in folders.children] == [fid]


async def test_a_body_less_ping_reissues_the_cached_one(eas: Fixture) -> None:
    eas_client, fid = await _primed(eas)
    first = await eas_client.ping((fid, "Email"), heartbeat=1)
    assert _text(first, "Status") == "1"

    again = await eas_client.send("Ping", None)  # [MS-ASCMD] S11_TC08: parameters from the cache

    assert again is not None
    assert _text(again, "Status") == "1"


async def test_ping_validation_statuses_are_unchanged(eas: Fixture) -> None:
    eas_client, fid = await _primed(eas)

    empty = await eas_client.send("Ping", Element("Ping", "Ping"))
    assert empty is not None and _text(empty, "Status") == "4"  # S11_TC02

    too_high = await eas_client.ping((fid, "Email"), heartbeat=MAX_HEARTBEAT + 1)
    assert _text(too_high, "Status") == "5"  # S11_TC07
    assert _text(too_high, "HeartbeatInterval") == str(MAX_HEARTBEAT)


async def test_a_ping_that_is_not_wbxml_is_still_http_400(eas: Fixture) -> None:
    _factory, client = eas
    assert await _post(client, "Ping", b"this is not wbxml") == 400
    assert await _post(client, "Ping", encode(Element("Ping", "Ping"))[:-1]) == 400  # truncated
