"""One mail with two text/html parts freezes the whole server for seconds.

Attackers: (2) a hostile external sender who mails any local address on port 25 -- no
credentials -- and (3) any signed-in account, whose own send/save paths run the same parse.

Attack: a multipart message with two ``text/html`` parts, the second one ``<head`` repeated. Every
body parse (``parse_message``, which ``deliver`` and every EAS / EWS / SMTP-submission save and send
path call) joins the HTML parts: ``_join_html`` -> ``_body_inner`` runs ``_BODY_OPEN.search`` and
``_DOCUMENT_FRAME.sub`` over the second part. Each ``<head`` is a start from which
``<head\\b.*?</head\\s*>`` scans to the end of the part (there is no ``</head>``), so the cost grows
with the SQUARE of the part's size, and the regex engine holds the GIL for the whole call: nothing
else in the process runs -- the event loop that serves EAS, EWS, the web client and SMTP included.
50 KB of ``<head`` costs about two seconds here; 80 KB about five; the SMTP DATA limit
(aiosmtpd's 32 MiB default, nothing caps a text part's size) allows a part hundreds of times larger,
at hundreds of times the seconds.

Secure behaviour asserted: a part of this size is joined in a fraction of a second of CPU, and
meanwhile another thread (a 5 ms ticker; for the mail routes the event loop's own 5 ms timer) is
never starved for more than a fraction of a second. Whether the mail is then accepted or refused is
not asserted: either answer is fine, a freeze is not.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import aiosmtplib
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

#: ``<head`` x 10 000 = a 50 KB second part: about 2 s of GIL-held regex time on this box (4x for
#: every doubling), a few milliseconds once the join is linear.
UNITS = 10_000

#: How much more CPU a mail four times the size may cost: 4x when the join is linear, 16x when it
#: is quadratic. A ratio (not a number of seconds) is the claim, so a slower or coarser-clocked
#: machine (Windows' CPU clock ticks every ~15 ms) cannot fail it; 8 sits between the two.
MAX_GROWTH = 8
GROWTH_FACTOR = 4

#: The longest a 5 ms timer, on another thread or on the event loop, may go without running.
#: A healthy process shows a few dozen ms at the worst while a worker thread parses.
MAX_GAP = 0.3

VICTIM = "victim@example.com"
MALLORY = "mallory@example.com"


def _hostile_mail(sender: str, recipient: str, units: int = UNITS) -> bytes:
    """Two text/html parts; the second is ``<head`` x UNITS, base64 so that no SMTP line is long."""
    second = base64.encodebytes(("<head" * units).encode("ascii")).replace(b"\n", b"\r\n")
    return (
        (
            f"From: {sender}\r\nTo: {recipient}\r\nSubject: hello\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
            "--B\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>hi</p>\r\n"
            "--B\r\nContent-Type: text/html; charset=utf-8\r\n"
            "Content-Transfer-Encoding: base64\r\n\r\n"
        ).encode("ascii")
        + second
        + b"\r\n--B--\r\n"
    )


class _LoopTicker:
    """A 5 ms timer on the running event loop that records the longest gap between two ticks."""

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

    async def __aenter__(self) -> _LoopTicker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it get going
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._task is not None
        await self._task


def _parse_cpu(raw: bytes) -> float:
    """Best-of-three CPU seconds of one ``parse_message``, each averaged over about 0.1 s of calls
    (a CPU clock that ticks every 15 ms reads a 1 ms parse as 0)."""
    best = float("inf")
    for _ in range(3):
        calls = 0
        wall = time.perf_counter()
        started = time.thread_time()
        while True:
            parse_message(raw)
            calls += 1
            if time.perf_counter() - wall >= 0.1:
                break
        best = min(best, (time.thread_time() - started) / calls)
    return max(best, 1e-9)


def test_content1_parse_message_joins_two_html_parts_in_linear_time(gc_quiet: None) -> None:
    """The parse itself: CPU time of ``parse_message``, and whether another thread keeps running."""
    raw = _hostile_mail("a@example.net", VICTIM)
    gaps: list[float] = []
    stop = threading.Event()

    def tick() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = threading.Thread(target=tick)
    ticker.start()
    time.sleep(0.05)  # let it get going
    try:
        parsed = parse_message(raw)
    finally:
        time.sleep(0.02)
        stop.set()
        ticker.join()
    assert parsed.body_html is not None
    starved = max(gaps)
    problems = []
    small, large = _parse_cpu(raw), _parse_cpu(_hostile_mail("a@example.net", VICTIM, 4 * UNITS))
    if large >= MAX_GROWTH * small:
        problems.append(
            f"parse_message took {small:.3f} s of CPU for a {5 * UNITS // 1000} KB second "
            f"text/html part and {large:.3f} s for {GROWTH_FACTOR}x that "
            f"({large / small:.1f}x; linear is {GROWTH_FACTOR}x, limit {MAX_GROWTH}x: "
            "it grows with the square of the size)"
        )
    if starved >= MAX_GAP:
        problems.append(
            f"a 5 ms ticker thread was starved for {starved:.2f} s (limit {MAX_GAP} s): "
            "the regex holds the GIL"
        )
    assert not problems, "; ".join(problems)


@pytest_asyncio.fixture
async def inbound_port(tmp_path: Path) -> AsyncIterator[tuple[int, sessionmaker[Session]]]:
    """The MX listener exactly as ``__main__`` builds it (aiosmtpd defaults: 32 MiB per message)."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'inbound.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, VICTIM, "pw")
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        _inbound_smtp_factory(InboundHandler(factory), None), host="127.0.0.1", port=0
    )
    try:
        yield server.sockets[0].getsockname()[1], factory
    finally:
        server.close()
        await server.wait_closed()
        engine.dispose()


async def test_content1_one_inbound_mail_does_not_freeze_the_event_loop(
    inbound_port: tuple[int, sessionmaker[Session]], gc_quiet: None
) -> None:
    """Attacker 2: an anonymous sender mails a local address (port 25); the loop keeps ticking."""
    port, _factory = inbound_port
    raw = _hostile_mail("mallory@evil.example", VICTIM)
    started = time.perf_counter()
    async with (
        _LoopTicker() as ticker,
        aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False) as client,
    ):
        # a refusal is as good as an acceptance: only the freeze is the bug
        with contextlib.suppress(aiosmtplib.SMTPResponseException):
            await client.sendmail("mallory@evil.example", [VICTIM], raw)
    elapsed = time.perf_counter() - started
    assert ticker.max_gap < MAX_GAP, (
        f"one {len(raw) // 1000} KB mail from an anonymous sender froze the event loop (EAS, EWS, "
        f"web, SMTP) for {ticker.max_gap:.2f} s (limit {MAX_GAP} s); the whole SMTP transaction "
        f"took {elapsed:.2f} s"
    )


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[EwsClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, MALLORY, "pw")  # the attacker's own account
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield EwsClient(http, username=MALLORY, password="pw")
    finally:
        await http.close()
        engine.dispose()


async def test_content1_one_ews_save_does_not_freeze_the_event_loop(
    ews: EwsClient, gc_quiet: None
) -> None:
    """Attacker 3: a signed-in account saves a draft (MimeContent); the loop must keep ticking."""
    raw = _hostile_mail(MALLORY, VICTIM)
    # (a first request pays for the password hash and lazy set-up: ~0.1 s on the loop, not the bug)
    await ews.create_item("SaveOnly", subject="warm-up", body="hi", to=[VICTIM])
    started = time.perf_counter()
    async with _LoopTicker() as ticker:
        await ews.create_item("SaveOnly", mime=raw)  # the answer is not asserted
    elapsed = time.perf_counter() - started
    assert ticker.max_gap < MAX_GAP, (
        f"one EWS CreateItem of a {len(raw) // 1000} KB message froze the event loop for "
        f"{ticker.max_gap:.2f} s (limit {MAX_GAP} s); the request took {elapsed:.2f} s"
    )
