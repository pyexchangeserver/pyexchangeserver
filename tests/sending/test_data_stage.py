"""SMTP's DATA stage reads the message into one buffer.

The copy map (N1) found the floor of ports 25, 587 and 465 in aiosmtpd's own ``smtp_DATA``,
before any project code runs: it keeps one ``bytearray`` per line (1.82 to 1.84 x the message, in
330,000 objects for a 12 MiB message of base64 lines), joins them into ``original_content`` (1.0 x),
and only then lets the lines go, so the DATA stage peaks at 2.8 to 3.0 x the message (3.9 x in the
``tracemalloc`` count of this file, which also sees the array of buffer views that ``bytes.join``
builds beside the joined message). ``DataStageSMTP`` (``smtp/datastage.py``) replaces that one
method, in the one base class every
listener derives from. It reads the same lines the same way and answers the same, but it writes
each recorded line, un-stuffed, into one growing buffer, so the stage peaks at the message and the
handler is given that buffer. These tests pin:

* **The protocol is aiosmtpd's, byte for byte.** Every stream of a corpus (the corners of
  dot-stuffing and line ends, the line-length and size limits, the order in which they trip, a
  refusal followed by a second transaction, a connection closed in the middle) and 300 seeded random
  streams are played through aiosmtpd's own ``SMTP`` and through the new class, each over a real
  loopback connection, and the two must agree on:
  - every byte the server says, and the piece of the stream after which it said it;
  - what the handler is given (``envelope.content`` and ``original_content``: value, type and
    identity), and whether the hook is called at all;
  - the envelope the reply is sent with (aiosmtpd resets it after a refusal's reply, but before a
    delivery's), and what the commands pipelined behind the terminator in the same write are
    answered.

  Each stream is written in pieces: whole, one byte at a time, cut at every place around a dotted
  line or the terminator, and in seeded random sizes. The client waits until the server has taken a
  piece before it writes the next, so a boundary of the pieces is a boundary of the server's reads,
  not a coincidence of TCP. The checks before the 354, ``HELP DATA``, the ``decode_data`` branch,
  the deprecated ``process_message`` path and a hook that raises are compared the same way.
* **The memory.** 24 MiB of base64 lines through the new reader peaks, in ``tracemalloc``, at 1.2 x
  the message at most (aiosmtpd's own: 3.9 x), hands the handler one ``bytes`` that is both
  ``content`` and ``original_content``, and lets go of the buffer at once on a refusal. A stream
  with no line ends is not held (aiosmtpd keeps every chunk of it until the first line end).
  ``BytesIO``'s ``getvalue()`` hands over its own buffer, which the design relies on.
* **No line of a message is logged** (aiosmtpd logs each at DEBUG), and a connection lost in DATA is
  logged as it was.
* **Every listener class the server builds** (25 with and without a guard and an authenticator, 587
  and 465 with and without a guard) resolves ``smtp_DATA`` to the new method.
* **The pin:** the override copies the structure of a private aiosmtpd method, so ``aiosmtpd`` is
  pinned exactly, and a test fails loudly when the installed version differs.

Names the item adds are imported where they are used, so that each test fails by itself on the code
before it. The equivalence tests compare the new code with aiosmtpd's own: they would pass with the
new name bound to aiosmtpd's class, and guard what the item must not change.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import hashlib
import io
import logging
import random
import re
import ssl
import tomllib
import tracemalloc
import warnings
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
from aiosmtpd.smtp import SMTP
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard
from pyexchangeserver.smtp.msa import MsaHandler, implicit_tls_smtp_factory, submission_smtp_factory

MIB = 1 << 20
HOST = "127.0.0.1"
HOSTNAME = "mx.test.example"

#: The end of the message, and what a client commonly writes in the same breath behind it.
END = b".\r\n"
TAIL = b"NOOP\r\nRSET\r\nMAIL FROM:<next@example.com>\r\nQUIT\r\n"
#: A second transaction pipelined behind a refusal or a delivery: RSET, a whole message, QUIT.
SECOND = (
    b"RSET\r\nMAIL FROM:<second@example.com>\r\nRCPT TO:<again@example.com>\r\nDATA\r\n"
    b"second message\r\n.\r\nQUIT\r\n"
)
#: Everything up to the 354: the client does not wait for the greeting or any reply (aiosmtpd reads
#: pipelined commands in order).
PRELUDE = (
    b"EHLO client.test\r\nMAIL FROM:<sender@example.com>\r\nRCPT TO:<rcpt@example.com>\r\nDATA\r\n"
)
BEGIN = b"354 End data with <CR><LF>.<CR><LF>"
OK = b"250 OK recorded"
#: aiosmtpd's answer to a line over its limit, which this server does not give.
TOO_LONG = b"500 Line too long"
TOO_MUCH = b"552 Error: Too much mail data"
#: Turns of the loop that the memory tests let go by after a reply, for what the reply frees.
SETTLE = 10

#: aiosmtpd 1.4.6's own line limit, which the corpus is written around: its reader holds no more.
LINE_LIMIT = 1001


class Stock(SMTP):
    """aiosmtpd's own class, and what the server is compared with. Its line limit is set beyond any
    message of these tests: that a line may be as long as the message is the server's one choice of
    its own, and with it out of the way the two must agree on everything else."""

    line_length_limit = 64 * MIB


def _new_class() -> type[SMTP]:
    """The class under test (imported here: before the item it does not exist)."""
    from pyexchangeserver.smtp.datastage import DataStageSMTP

    return DataStageSMTP


# --------------------------------------------------------------------------- #
# The harness: a server per class, a client that writes pieces and waits for the server
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Call:
    """What a handler hook was given."""

    mail_from: str | None
    rcpt_tos: tuple[str, ...]
    content_type: str
    content: bytes | str | None
    original_type: str
    original_content: bytes | None
    same_object: bool


class Recorder:
    """An aiosmtpd handler with a ``handle_DATA`` that records what it was given."""

    def __init__(self, status: str = OK.decode()) -> None:
        self.status = status
        self.calls: list[Call] = []

    async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
        self.calls.append(
            Call(
                envelope.mail_from,
                tuple(envelope.rcpt_tos),
                type(envelope.content).__name__,
                envelope.content,
                type(envelope.original_content).__name__,
                envelope.original_content,
                envelope.content is envelope.original_content,
            )
        )
        return self.status


class Raising:
    """A ``handle_DATA`` that raises."""

    def __init__(self) -> None:
        self.calls: list[Call] = []

    async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
        raise RuntimeError("boom")


class NoHook:
    """A handler with neither ``handle_DATA`` nor ``process_message``."""

    def __init__(self) -> None:
        self.calls: list[Call] = []


class _LegacyNote:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.calls: list[Call] = []

    def note(self, mail_from: str, rcpt_tos: list[str], data: bytes | str) -> str | None:
        self.calls.append(
            Call(mail_from, tuple(rcpt_tos), type(data).__name__, data, "", None, True)
        )
        return self.answer


class LegacySync(_LegacyNote):
    """The deprecated ``process_message(peer, mail_from, rcpt_tos, data)``, a plain function."""

    def process_message(
        self, peer: Any, mail_from: str, rcpt_tos: list[str], data: bytes | str
    ) -> str | None:
        return self.note(mail_from, rcpt_tos, data)


class LegacyAsync(_LegacyNote):
    """The same, a coroutine function."""

    async def process_message(
        self, peer: Any, mail_from: str, rcpt_tos: list[str], data: bytes | str
    ) -> str | None:
        return self.note(mail_from, rcpt_tos, data)


class _Probe:
    """Mixed in front of the class under test. It counts the bytes the protocol is handed and the
    bytes of the replies it has written, so that the client can tell when the server holds a piece,
    has acted on it, and has been heard; and it notes each reply with the sender the envelope had
    when the reply was pushed (aiosmtpd resets the envelope after a refusal's reply but before a
    delivery's)."""

    received = 0
    said = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.pushes: list[tuple[Any, str | None]] = []

    def data_received(self, data: bytes) -> None:
        self.received += len(data)
        super().data_received(data)  # ty: ignore[unresolved-attribute]

    async def push(self, status: Any) -> None:
        envelope = self.envelope  # ty: ignore[unresolved-attribute]
        self.pushes.append((status, envelope.mail_from if envelope is not None else None))
        await super().push(status)  # ty: ignore[unresolved-attribute]
        self.said += len(status if isinstance(status, bytes) else status.encode()) + 2


@dataclass
class Served:
    port: int
    handler: Any
    protocols: list[Any]


@asynccontextmanager
async def serve(
    cls: type[SMTP], *, handler: Any | None = None, **options: Any
) -> AsyncIterator[Served]:
    """``cls`` (with ``options`` for its constructor) listening on a loopback port of its own."""
    handler = Recorder() if handler is None else handler
    # (aiosmtpd's default, which the equivalence is about: DataStageSMTP itself offers SMTPUTF8
    # unless told not to)
    options = {"enable_SMTPUTF8": False, **options}
    protocols: list[Any] = []
    probe: Any = type("Probe", (_Probe, cls), {})

    def new() -> SMTP:
        protocol = probe(handler, hostname=HOSTNAME, ident="ESMTP", **options)
        protocols.append(protocol)
        return protocol

    server = await asyncio.get_running_loop().create_server(new, host=HOST, port=0)
    try:
        yield Served(server.sockets[0].getsockname()[1], handler, protocols)
    finally:
        server.close()
        for protocol in protocols:
            if protocol.transport is not None:
                protocol.transport.close()
        await server.wait_closed()


async def _until(condition: Callable[[], bool], what: str, timeout: float = 20.0) -> None:
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0)
    except TimeoutError:
        raise AssertionError(f"timed out waiting for {what}") from None


async def _settle() -> None:
    for _ in range(SETTLE):
        await asyncio.sleep(0)


async def _quiet(conn: Conn, protocol: Any) -> None:
    """Until the server holds every byte the client has written, has acted on all of it (its reader
    is waiting for more, or the session is over), and the client has heard everything it said. It
    waits for those events, not for a number of turns of the loop, so the moment of each reply (in
    pieces) does not depend on the box's load."""
    sent = conn.sent
    await _until(
        lambda: protocol.received >= sent or conn.ended.is_set(), "the server to take a piece"
    )
    reader = protocol._reader
    await _until(
        lambda: reader._waiter is not None or protocol._handler_coroutine.done(),
        "the server to wait for more",
    )
    await _until(
        lambda: len(conn.heard) >= protocol.said or conn.ended.is_set(),
        "the client to hear the replies",
    )


class Conn:
    """A client connection that keeps everything the server says."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.heard = bytearray()
        self.ended = asyncio.Event()
        self.sent = 0
        self._pump = asyncio.create_task(self._listen(reader))

    @classmethod
    async def open(cls, served: Served) -> tuple[Conn, Any]:
        """A connection, and the protocol object the server made for it (once it has its
        transport)."""
        before = len(served.protocols)
        reader, writer = await asyncio.open_connection(HOST, served.port)
        conn = cls(reader, writer)
        await _until(lambda: len(served.protocols) > before, "the server to accept")
        protocol = served.protocols[-1]
        await _until(lambda: protocol.transport is not None, "the server's connection_made")
        return conn, protocol

    async def _listen(self, reader: asyncio.StreamReader) -> None:
        try:
            while chunk := await reader.read(65536):
                self.heard.extend(chunk)
        except OSError:
            pass
        finally:
            self.ended.set()

    async def say(self, data: bytes | memoryview) -> None:
        self.writer.write(data)
        self.sent += len(data)
        await self.writer.drain()

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()
        await self._pump


@dataclass
class Outcome:
    """Everything one session leaves that the two classes must agree on."""

    transcript: bytes
    #: ``len(transcript)`` after each piece had been written, the server had acted on all of it and
    #: the client had heard what it said: the moment of each reply, in pieces.
    arrivals: list[int]
    calls: list[Call]
    pushes: list[tuple[Any, str | None]]
    lost_in_data: int = 0
    records: list[logging.LogRecord] = field(default_factory=list, compare=False, repr=False)


@contextmanager
def _mail_log(level: int = logging.INFO) -> Iterator[list[logging.LogRecord]]:
    """The records of aiosmtpd's own logger from ``level`` up (DEBUG is a record per DATA line)."""
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("mail.log")
    handler, was, propagated = Collect(level), logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False  # not to the root's handlers: pytest keeps every record it is shown
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(was)
        logger.propagate = propagated


async def play(
    served: Served,
    pieces: Sequence[bytes],
    *,
    hang_up: bool = False,
    log_level: int = logging.INFO,
) -> Outcome:
    """One session: the pieces written in order, the next written only when the server has taken
    and acted on the last (``_quiet``); then either the server ends it (a QUIT) or the client hangs
    up."""
    with _mail_log(log_level) as records:
        conn, protocol = await Conn.open(served)
        arrivals: list[int] = []
        for piece in pieces:
            if conn.ended.is_set():
                break  # the server hung up: what it said so far is what is compared
            try:
                await conn.say(piece)
            except OSError:
                break
            await _quiet(conn, protocol)
            arrivals.append(len(conn.heard))
        if hang_up:
            conn.writer.close()
            task = protocol._handler_coroutine
            await asyncio.wait({task}, timeout=20)
            assert task.done(), "the session did not end when the client hung up"
            await _settle()
        else:
            try:
                async with asyncio.timeout(20):
                    await conn.ended.wait()
            except TimeoutError:
                raise AssertionError(
                    f"the server did not end the session; it said {bytes(conn.heard)!r}"
                ) from None
        await conn.close()
    calls = list(served.handler.calls)
    served.handler.calls.clear()
    return Outcome(
        bytes(conn.heard),
        arrivals,
        calls,
        list(protocol.pushes),
        sum(1 for r in records if r.getMessage() == "Connection lost during DATA"),
        records,
    )


def split(data: bytes, cuts: Sequence[int]) -> list[bytes]:
    """``data`` cut at the offsets ``cuts`` (each strictly inside it)."""
    bounds = [0, *sorted(set(cuts)), len(data)]
    return [data[a:b] for a, b in zip(bounds, bounds[1:], strict=False) if a != b]


# --------------------------------------------------------------------------- #
# The corpus
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Case:
    """One stream. ``payload`` is what follows the 354: the message lines and the terminator."""

    name: str
    payload: bytes
    tail: bytes = TAIL
    #: ``data_size_limit`` of the server (``None``: aiosmtpd's own default of 32 MiB).
    limit: int | None = None
    #: The client hangs up after the payload instead of ending with a QUIT.
    hang_up: bool = False
    options: dict[str, Any] = field(default_factory=dict)
    #: A reply the stock class must give (a guard against both classes being wrong alike).
    reply: bytes = OK
    #: What the handler must be given, one entry per call (``None``: not checked).
    calls: tuple[bytes, ...] | None = None


def _line(total: int, start: bytes = b"") -> bytes:
    """One line of ``total`` bytes including its CRLF."""
    return start + b"a" * (total - 2 - len(start)) + b"\r\n"


def _row(fill: bytes = b"a") -> bytes:
    """A line of base64's width: 76 bytes and the CRLF."""
    return fill * 76 + b"\r\n"


BODY = b"Subject: x\r\n\r\nbody\r\n"


def _corpus() -> list[Case]:
    cases: list[Case] = [
        Case("empty", END, calls=(b"",)),
        Case("stuffed_first_line", b"..\r\n" + END, calls=(b".\r\n",)),
        Case("dot_and_text_first", b".hidden\r\n" + END, calls=(b"hidden\r\n",)),
        Case(
            "dotted_lines",
            b".a\r\n..b\r\n...c\r\nx.\r\n" + END,
            calls=(b"a\r\n.b\r\n..c\r\nx.\r\n",),
        ),
        Case("crlf_dot_dot_crlf", b"x\r\n..\r\ny\r\n" + END, calls=(b"x\r\n.\r\ny\r\n",)),
        Case("dot_dot_only", b"..\r\n..\r\n" + END, calls=(b".\r\n.\r\n",)),
        Case("lone_cr", b"a\rb\r\n" + END, calls=(b"a\rb\r\n",)),
        Case("cr_before_crlf", b"a\r\r\n" + END, calls=(b"a\r\r\n",)),
        Case("cr_dot_crlf", b"a\r.\r\n" + END, calls=(b"a\r.\r\n",)),
        Case("bare_lf", b"a\nb\r\n" + END, calls=(b"a\nb\r\n",)),
        Case("lf_dot_crlf", b"x\n.\r\n" + END, calls=(b"x\n.\r\n",)),
        Case("lf_dot_crlf_first", b"\n.\r\n" + END, calls=(b"\n.\r\n",)),
        Case("lf_dot_dot_crlf", b"x\n..\r\n" + END, calls=(b"x\n..\r\n",)),
        Case("text_then_dot_text", BODY + b".x\r\n" + END, calls=(BODY + b"x\r\n",)),
        Case(
            "nul_and_8bit",
            b"a\x00b\r\n\x80\xff\xfe\r\n" + bytes(range(256)) + b"\r\n" + END,
            calls=(b"a\x00b\r\n\x80\xff\xfe\r\n" + bytes(range(256)) + b"\r\n",),
        ),
        Case("nul_line_dotted", b".\x00\r\n.\xff\r\n" + END, calls=(b"\x00\r\n\xff\r\n",)),
    ]
    # Lines of 999 to 1005 bytes including the CRLF: the reader raises at a separator beyond 1001
    # bytes of line, and from there on a line comes in pieces.
    for total in range(999, 1006):
        cases.append(
            Case(
                f"line_{total}",
                _line(total) + b"after\r\n" + END,
                calls=(_line(total) + b"after\r\n",),
            )
        )
        # A dot of the text where a piece may begin: no dot to take away, and not the end.
        cases.append(
            Case(
                f"dot_at_{total}_in_a_long_line",
                b"a" * total + b".dot" + _line(1500) + END,
                calls=(b"a" * total + b".dot" + _line(1500),),
            )
        )
        cases.append(
            Case(
                f"dot_at_{total}_ends_a_long_line",
                b"a" * total + b".\r\n" + BODY + END,
                calls=(b"a" * total + b".\r\n" + BODY,),
            )
        )
    for total in range(1000, 1005):
        # A stuffed line: the dot counts towards the length, and is not part of the content.
        cases.append(
            Case(
                f"stuffed_line_{total}",
                _line(total, b".") + END,
                calls=(_line(total, b".")[1:],),
            )
        )
    cases += [
        Case("line_far_over_the_limit", _line(5000) + END, calls=(_line(5000),)),
        Case("line_100000", _line(100_000) + END, calls=(_line(100_000),)),
        Case("stuffed_line_far_over", _line(5000, b"..") + END, calls=(_line(5000, b"..")[1:],)),
        Case(
            "line_over_the_limit_then_lines",
            _line(3000) + BODY + END,
            calls=(_line(3000) + BODY,),
        ),
        Case(
            "line_over_the_limit_ends_in_a_dot",
            b"a" * 3000 + b".\r\n" + END,
            calls=(b"a" * 3000 + b".\r\n",),
        ),
        Case(
            "line_over_the_limit_dot_is_not_the_end",
            b"a" * 1500 + b".\r\n" + BODY + END,
            calls=(b"a" * 1500 + b".\r\n" + BODY,),
        ),
        Case(
            "line_over_the_limit_then_a_dot_line",
            _line(2000) + b".x\r\n" + END,
            calls=(_line(2000) + b"x\r\n",),
        ),
        Case(
            "lone_crs_in_a_long_line",
            b"a" * 1000 + b"\r" * 5 + b"b" * 1000 + b"\r\r\n" + END,
            calls=(b"a" * 1000 + b"\r" * 5 + b"b" * 1000 + b"\r\r\n",),
        ),
        # The size limit counts the stuffed bytes of every line, CRLF included, and not the
        # terminator: exactly at the limit is delivered, one byte over is refused.
        Case(
            "at_the_size_limit",
            _row() * 2 + b"b" * 42 + b"\r\n" + END,
            limit=200,
            calls=(_row() * 2 + b"b" * 42 + b"\r\n",),
        ),
        Case(
            "one_byte_over_the_size_limit",
            _row() * 2 + b"b" * 43 + b"\r\n" + END,
            limit=200,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "stuffed_at_the_size_limit",
            b".." + b"a" * 96 + b"\r\n" + END,
            limit=100,
            calls=(b"." + b"a" * 96 + b"\r\n",),
        ),
        Case(
            "stuffed_one_over_the_size_limit",
            b".." + b"a" * 97 + b"\r\n" + END,
            limit=100,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case("size_limit_of_one", b"ab\r\n" + END, limit=1, reply=TOO_MUCH, calls=()),
        Case("size_limit_met_by_the_empty_message", END, limit=1, calls=(b"",)),
        # A long line counts towards the size limit like any other.
        Case(
            "long_line_then_too_much",
            _line(1500) + _row() * 8 + END,
            limit=1600,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "too_much_then_a_long_line",
            _row() * 3 + _line(1500) + END,
            limit=100,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "line_of_1002_then_too_much",
            _line(1002) + _row() * 30 + END,
            limit=2000,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "too_much_then_a_line_of_1003",
            _row() * 2 + _line(1003) + END,
            limit=100,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "long_line_over_the_size_limit",
            _line(1500) + END,
            limit=1499,
            reply=TOO_MUCH,
            calls=(),
        ),
        Case(
            "long_line_at_the_size_limit",
            _line(1500) + END,
            limit=1500,
            calls=(_line(1500),),
        ),
        Case(
            "line_of_1003_over_the_size_limit",
            _line(1003) + END,
            limit=1002,
            reply=TOO_MUCH,
            calls=(),
        ),
        # A refusal is followed by RSET and a second transaction that goes through.
        Case(
            "second_transaction_after_552",
            _row() * 2 + END,
            limit=100,
            tail=SECOND,
            reply=TOO_MUCH,
            calls=(b"second message\r\n",),
        ),
        Case(
            "second_transaction_after_a_long_line",
            _line(2000) + END,
            tail=SECOND,
            calls=(_line(2000), b"second message\r\n"),
        ),
        Case(
            "second_transaction_after_a_line_of_1003",
            _line(1003) + END,
            tail=SECOND,
            calls=(_line(1003), b"second message\r\n"),
        ),
        Case(
            "second_transaction_after_a_delivery",
            BODY + END,
            tail=SECOND,
            calls=(BODY, b"second message\r\n"),
        ),
        # Commands written in the same breath as the terminator.
        Case("pipelined_quit", BODY + END, tail=b"QUIT\r\n", calls=(BODY,)),
        Case("pipelined_rset_quit", BODY + END, tail=b"RSET\r\nQUIT\r\n", calls=(BODY,)),
        Case(
            "pipelined_mail_straight_after",
            BODY + END,
            tail=b"MAIL FROM:<n@example.com>\r\nRCPT TO:<m@example.com>\r\nDATA\r\n"
            b"second\r\n.\r\nQUIT\r\n",
            calls=(BODY, b"second\r\n"),
        ),
        Case("pipelined_data_without_rcpt", BODY + END, tail=b"DATA\r\nQUIT\r\n", calls=(BODY,)),
        Case(
            "pipelined_after_the_empty_message",
            END,
            tail=b"RSET\r\nNOOP\r\nQUIT\r\n",
            calls=(b"",),
        ),
        Case(
            "the_terminator_in_a_long_stream",
            b"".join(_row(bytes([97 + i % 26])) for i in range(300)) + END,
            calls=(b"".join(_row(bytes([97 + i % 26])) for i in range(300)),),
        ),
        # A connection closed in the middle: no reply, no hook call.
        Case("hang_up_in_a_line", BODY + b"partial", tail=b"", hang_up=True, reply=BEGIN, calls=()),
        Case("hang_up_at_a_line_end", BODY, tail=b"", hang_up=True, reply=BEGIN, calls=()),
        Case("hang_up_at_once", b"", tail=b"", hang_up=True, reply=BEGIN, calls=()),
        Case("hang_up_after_a_dot", BODY + b".", tail=b"", hang_up=True, reply=BEGIN, calls=()),
        Case(
            "hang_up_in_the_terminator",
            BODY + b".\r",
            tail=b"",
            hang_up=True,
            reply=BEGIN,
            calls=(),
        ),
        Case(
            "hang_up_in_a_long_line",
            BODY + b"a" * 5000,
            tail=b"",
            hang_up=True,
            reply=BEGIN,
            calls=(),
        ),
        Case(
            "hang_up_in_a_refusal_in_progress",
            _row() * 5,
            tail=b"",
            limit=100,
            hang_up=True,
            reply=BEGIN,
            calls=(),
        ),
        Case(
            "hang_up_in_a_long_line_after_its_dot",
            b"a" * 1500 + b".\r",
            tail=b"",
            hang_up=True,
            reply=BEGIN,
            calls=(),
        ),
    ]
    return cases


CORPUS = _corpus()


def _interesting_cuts(stream: bytes) -> list[int]:
    """The offsets in ``stream`` (the payload and what follows it) at which a piece boundary
    matters: around every dot that starts a line (a stuffed line or the terminator) or ends one
    (the dot that is NOT a terminator when a long line is pending), around every line close to the
    limit, and around the end of the stream. The boundary may fall before the dot, after it, inside
    the CRLF, or after it."""
    dots = {m.start() for m in re.finditer(rb"\.\r\n", stream)}
    dots |= {m.start() + 2 for m in re.finditer(rb"\r\n\.", stream)}
    if stream.startswith(b"."):
        dots.add(0)
    cuts: set[int] = set()
    for dot in dots:
        cuts.update(range(dot - 3, dot + 5))
    previous = 0
    for m in re.finditer(rb"\r\n", stream):
        if m.end() - previous >= 990:
            cuts.update(range(previous + 996, previous + 1007))
            cuts.update(range(m.end() - 3, m.end() + 2))
        previous = m.end()
    cuts.update(range(len(stream) - 4, len(stream)))
    return sorted(c for c in cuts if 0 < c < len(stream))


def _random_cuts(
    rng: random.Random, length: int, sizes: Sequence[int], at_most: int = 400
) -> list[int]:
    cuts: list[int] = []
    at = 0
    while len(cuts) < at_most:
        at += rng.choice(sizes)
        if at >= length:
            break
        cuts.append(at)
    return cuts


def _plans(
    name: str, stream: bytes, most_cuts: int = 64, bytewise_to: int = 400
) -> list[tuple[str, list[int]]]:
    """The ways a stream is cut into pieces (offsets into ``stream``): whole; one byte at a time (a
    stream longer than ``bytewise_to`` bytes: in tiny pieces); at most ``most_cuts`` single cuts at
    the places that matter; and three seeded random cuttings."""
    rng = random.Random(name)
    plans: list[tuple[str, list[int]]] = [("whole", [])]
    if len(stream) <= bytewise_to:
        plans.append(("byte by byte", list(range(1, len(stream)))))
    else:
        plans.append(("tiny pieces", _random_cuts(rng, len(stream), (1, 2, 3, 4), 150)))
    cuts = _interesting_cuts(stream)
    if len(cuts) > most_cuts:
        cuts = sorted(rng.sample(cuts, most_cuts))
    plans += [(f"cut at {k}", [k]) for k in cuts]
    sizes = (1, 2, 3, 7, 40, 130, 999, 2000, 9000)
    plans += [(f"random {i}", _random_cuts(rng, len(stream), sizes)) for i in range(3)]
    return plans


def _options(case: Case) -> dict[str, Any]:
    options = dict(case.options)
    if case.limit is not None:
        options["data_size_limit"] = case.limit
    return options


async def _compare(
    case: Case,
    *,
    handler: Callable[[], Any] = Recorder,
    expect: bool = True,
    thorough: bool = True,
) -> None:
    """Play ``case`` through aiosmtpd's ``SMTP`` and through the new class, in every plan, and fail
    on the first difference."""
    stream = case.payload + case.tail
    options = _options(case)
    async with (
        serve(Stock, handler=handler(), **options) as stock,
        serve(_new_class(), handler=handler(), **options) as new,
    ):
        for plan, cuts in _plans(case.name, stream, *((64, 400) if thorough else (8, 120))):
            pieces = [PRELUDE, *split(stream, cuts)]
            wanted = await play(stock, pieces, hang_up=case.hang_up)
            got = await play(new, pieces, hang_up=case.hang_up)
            assert TOO_LONG not in got.transcript
            assert got == wanted, (
                f"{case.name}, {plan}: the new class differs from aiosmtpd's\n"
                f"aiosmtpd said {wanted.transcript!r}\nnew class said {got.transcript!r}"
            )
            if expect and plan == "whole":
                assert case.reply in wanted.transcript, (
                    f"{case.name}: aiosmtpd did not say {case.reply!r}: {wanted.transcript!r}"
                )
                if case.calls is not None:
                    assert [c.content for c in wanted.calls] == list(case.calls)
                if case.hang_up:
                    assert wanted.lost_in_data == 1 and not wanted.calls


@pytest.mark.parametrize("case", CORPUS, ids=[c.name for c in CORPUS])
async def test_the_corpus_is_answered_as_aiosmtpd_answers_it(case: Case) -> None:
    await _compare(case)


#: The ``decode_data`` branch (and ``enable_SMTPUTF8``, which picks the decoding) over the corpus
#: that matters to it: pure ASCII, 8-bit bytes, NUL, dots, refusals.
_DECODE_NAMES = {
    "empty",
    "dotted_lines",
    "lone_cr",
    "nul_and_8bit",
    "nul_line_dotted",
    "line_1002",
    "line_far_over_the_limit",
    "at_the_size_limit",
    "one_byte_over_the_size_limit",
    "second_transaction_after_552",
    "second_transaction_after_a_delivery",
    "pipelined_mail_straight_after",
    "hang_up_in_a_line",
}
_OPTIONS = [
    {"decode_data": True},
    {"decode_data": True, "enable_SMTPUTF8": True},
    {"enable_SMTPUTF8": True},
]


@pytest.mark.parametrize("options", _OPTIONS, ids=lambda o: "+".join(sorted(o)))
@pytest.mark.parametrize(
    "case", [c for c in CORPUS if c.name in _DECODE_NAMES], ids=lambda c: c.name
)
async def test_the_decode_data_branch_is_answered_as_aiosmtpd_answers_it(
    case: Case, options: dict[str, Any]
) -> None:
    # The corpus's expectations are for bytes; here the two classes are only compared.
    variant = Case(
        case.name,
        case.payload,
        case.tail,
        case.limit,
        case.hang_up,
        options,
        case.reply,
        case.calls,
    )
    await _compare(variant, expect=False, thorough=False)


async def test_decode_data_gives_the_handler_text_or_refuses_8_bit() -> None:
    """The branch itself, against known answers: ASCII is decoded; 8-bit bytes without SMTPUTF8
    are refused with 500 and the envelope is NOT reset (aiosmtpd's own, kept); with SMTPUTF8 they
    are decoded with surrogateescape, which gives the original bytes back."""
    ascii_case = [PRELUDE, BODY + END + b"QUIT\r\n"]
    eight_bit = [PRELUDE, b"caf\xe9 \xff\r\n" + END + b"MAIL FROM:<again@example.com>\r\nQUIT\r\n"]
    for cls in (SMTP, _new_class()):
        async with serve(cls, decode_data=True) as served:
            first = await play(served, ascii_case)
            assert [(c.content_type, c.content) for c in first.calls] == [("str", BODY.decode())]
            assert first.calls[0].original_type == "bytes"
            assert first.calls[0].original_content == BODY
            assert not first.calls[0].same_object
            second = await play(served, eight_bit)
            assert not second.calls
            assert b"500 Error: strict ASCII mode" in second.transcript
            assert b"503 Error: nested MAIL command" in second.transcript  # not reset
        async with serve(cls, decode_data=True, enable_SMTPUTF8=True) as served:
            third = await play(served, eight_bit)
            (call,) = third.calls
            assert isinstance(call.content, str)
            assert call.content.encode("utf-8", errors="surrogateescape") == b"caf\xe9 \xff\r\n"
            assert call.original_content == b"caf\xe9 \xff\r\n"


# --------------------------------------------------------------------------- #
# The checks before the 354, HELP DATA, the hook, and when the replies are sent
# --------------------------------------------------------------------------- #

_EHLO = b"EHLO c.test\r\n"
_MAIL = b"MAIL FROM:<a@example.com>\r\n"
_RCPT = b"RCPT TO:<b@example.com>\r\n"


@dataclass(frozen=True)
class Check:
    script: bytes
    expect: tuple[bytes, ...]
    options: dict[str, Any] = field(default_factory=dict)


_CHECKS: dict[str, Check] = {
    "no_helo": Check(b"DATA\r\nQUIT\r\n", (b"503 Error: send HELO first",)),
    "no_helo_with_auth_required": Check(
        b"DATA\r\nQUIT\r\n", (b"503 Error: send HELO first",), {"auth_required": True}
    ),
    "auth_needed": Check(
        _EHLO + b"DATA\r\nQUIT\r\n",
        (b"530 5.7.0 Authentication required",),
        {"auth_required": True},
    ),
    "auth_needed_before_no_rcpt": Check(
        _EHLO + _MAIL + b"DATA\r\nQUIT\r\n",
        (b"530 5.7.0 Authentication required",),
        {"auth_required": True},
    ),
    "no_mail": Check(_EHLO + b"DATA\r\nQUIT\r\n", (b"503 Error: need RCPT command",)),
    "no_rcpt": Check(_EHLO + _MAIL + b"DATA\r\nQUIT\r\n", (b"503 Error: need RCPT command",)),
    "no_rcpt_before_the_argument": Check(
        _EHLO + _MAIL + b"DATA now\r\nQUIT\r\n", (b"503 Error: need RCPT command",)
    ),
    "argument": Check(_EHLO + _MAIL + _RCPT + b"DATA now\r\nQUIT\r\n", (b"501 Syntax: DATA",)),
    "argument_then_data": Check(
        _EHLO + _MAIL + _RCPT + b"DATA now\r\nDATA\r\nbody\r\n.\r\nQUIT\r\n",
        (b"501 Syntax: DATA", BEGIN, OK),
    ),
    "helo": Check(
        b"HELO c.test\r\n" + _MAIL + _RCPT + b"DATA\r\nbody\r\n.\r\nQUIT\r\n", (BEGIN, OK)
    ),
    "data_twice": Check(
        _EHLO + _MAIL + _RCPT + b"DATA\r\none\r\n.\r\nDATA\r\nQUIT\r\n",
        (OK, b"503 Error: need RCPT command"),
    ),
    "help_data": Check(_EHLO + b"HELP DATA\r\nHELP\r\nQUIT\r\n", (b"250 Syntax: DATA", b" DATA ")),
    "help_data_before_ehlo": Check(b"HELP DATA\r\nQUIT\r\n", (b"250 Syntax: DATA",)),
    "lowercase_data": Check(_EHLO + _MAIL + _RCPT + b"data\r\nbody\r\n.\r\nQUIT\r\n", (BEGIN, OK)),
    "data_with_a_trailing_space": Check(
        _EHLO + _MAIL + _RCPT + b"DATA \r\nbody\r\n.\r\nQUIT\r\n", (BEGIN, OK)
    ),
}


@pytest.mark.parametrize("name", list(_CHECKS))
async def test_the_checks_before_the_354_answer_as_aiosmtpd_answers_them(name: str) -> None:
    check = _CHECKS[name]
    async with (
        serve(SMTP, **check.options) as stock,
        serve(_new_class(), **check.options) as new,
    ):
        for cuts in ([], list(range(1, len(check.script)))):
            pieces = split(check.script, cuts)
            wanted = await play(stock, pieces)
            got = await play(new, pieces)
            assert got == wanted, (
                f"{name}: aiosmtpd said {wanted.transcript!r}, the new class {got.transcript!r}"
            )
            for text in check.expect:
                assert text in wanted.transcript, (text, wanted.transcript)


def _handlers() -> dict[str, tuple[Callable[[], Any], dict[str, Any]]]:
    """Handlers (and the server options they are tried with)."""
    text = {"decode_data": True}
    return {
        "handle_DATA": (Recorder, {}),
        "handle_DATA_text": (Recorder, text),
        "handle_DATA_answers_with_its_own_status": (lambda: Recorder("451 4.7.1 later"), {}),
        "handle_DATA_raises": (Raising, {}),
        "no_hook": (NoHook, {}),
        "process_message": (lambda: LegacySync(None), {}),
        "process_message_text": (lambda: LegacySync(None), text),
        "process_message_answers": (lambda: LegacySync("250 legacy"), {}),
        "process_message_coroutine": (lambda: LegacyAsync(None), {}),
        "process_message_coroutine_text": (lambda: LegacyAsync(None), text),
    }


@pytest.mark.parametrize("name", list(_handlers()))
async def test_the_hook_is_called_and_the_envelope_reset_as_aiosmtpd_does(name: str) -> None:
    """The hook is called with the envelope, the envelope is reset after it (and not at all when it
    raised), and its answer, or ``250 OK``, is what the client is told; the deprecated
    ``process_message`` is called with the content (text with ``decode_data``) and warns."""
    make, options = _handlers()[name]
    case = Case(
        "hook", BODY + END, tail=b"MAIL FROM:<n@example.com>\r\nNOOP\r\nQUIT\r\n", options=options
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        await _compare(case, handler=make, expect=False)
    async with serve(_new_class(), handler=make(), **options) as served:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            outcome = await play(
                served, [PRELUDE, BODY + END + b"MAIL FROM:<n@example.com>\r\nQUIT\r\n"]
            )
    given: bytes | str = BODY.decode() if options else BODY
    if name == "handle_DATA_raises":
        assert b"500 Error: (RuntimeError) boom" in outcome.transcript
        assert b"503 Error: nested MAIL command" in outcome.transcript  # the envelope was not reset
    elif name == "no_hook":
        assert b"250 OK\r\n" in outcome.transcript
    elif name.startswith("process_message"):
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)
        assert [c.content for c in outcome.calls] == [given]
        if name == "process_message_answers":
            assert b"250 legacy" in outcome.transcript
    else:
        assert [c.content for c in outcome.calls] == [given]
        if name.endswith("status"):
            assert b"451 4.7.1 later" in outcome.transcript


async def test_the_envelope_is_reset_before_a_delivery_replies_and_after_a_refusal_replies() -> (
    None
):
    """aiosmtpd resets the envelope before it pushes a delivery's reply, and after it pushes a
    refusal's. The probe notes the sender the envelope had at each push."""
    delivered = [PRELUDE, BODY + END + b"QUIT\r\n"]
    refused = [PRELUDE, _line(2000) + END + b"QUIT\r\n"]
    for cls in (SMTP, _new_class()):
        async with serve(cls, data_size_limit=1000) as served:
            good = await play(served, delivered)
            bad = await play(served, refused)
        reply = [p for p in good.pushes if p[0] == OK.decode()]
        assert reply == [(OK.decode(), None)], cls
        refusal = [p for p in bad.pushes if str(p[0]).startswith("5")]
        assert [sender for _reply, sender in refusal] == ["sender@example.com"], cls
        if cls is not SMTP:  # (aiosmtpd's own refuses the long line first)
            assert refusal[0][0] == TOO_MUCH.decode()


@pytest.mark.parametrize(
    ("first", "limit", "reply"),
    [(_row() * 3, 100, TOO_MUCH), (_line(5000), 4000, TOO_MUCH)],
    ids=["too many lines", "a long line"],
)
async def test_the_replies_are_sent_when_aiosmtpd_sends_them(
    first: bytes, limit: int | None, reply: bytes
) -> None:
    """The 354 at once, and a refusal only after the terminator, however much has been read by
    then (the client has to be able to finish the message before it is told no)."""
    pieces = [PRELUDE, first, _line(5000), _row() * 3, b"more\r\n", END, b"QUIT\r\n"]
    options = {} if limit is None else {"data_size_limit": limit}
    for cls in (Stock, _new_class()):
        async with serve(cls, **options) as served:
            outcome = await play(served, pieces)
        began, *middle, after_end, after_quit = outcome.arrivals
        assert BEGIN in outcome.transcript[:began], cls
        assert middle == [began] * len(middle), "a refusal was sent before the terminator"
        assert outcome.transcript[began:after_end].startswith(reply + b"\r\n"), cls
        assert after_end < after_quit


# --------------------------------------------------------------------------- #
# Seeded random streams
# --------------------------------------------------------------------------- #

_TOKENS = [
    b".",
    b"..",
    b"\r",
    b"\n",
    b"\r\n",
    b"\r\n.",
    b"\r\n..",
    b"\n.",
    b"\r.",
    b"a",
    b"bc",
    b"line",
    b" ",
    b"\x00",
    b"\xff",
    b".\r",
    b"\r\r\n",
]
_RUNS = (996, 997, 998, 999, 1000, 1001, 1002, 1003, 1004, 1005, 2100)


def _random_stream(rng: random.Random) -> Case:
    """A random message that ends with a terminator and has no other (one in nine hangs up instead):
    tokens that make the corners of dot-stuffing and line ends, runs of the lengths that the limits
    care about, and a size limit that is sometimes small."""
    parts: list[bytes] = []
    for _ in range(rng.randint(0, 40)):
        kind = rng.random()
        if kind < 0.45:
            parts.append(rng.choice(_TOKENS))
        elif kind < 0.55:
            parts.append(b"x" * rng.choice(_RUNS))
        elif kind < 0.65:
            parts.append(bytes(rng.randrange(256) for _ in range(rng.randint(1, 12))))
        elif kind < 0.8:
            parts.append(b"\r\n")
        else:
            parts.append(rng.choice([b"\r\n.", b"\r\n..", b"..", b"."]))
    body = b"".join(parts)
    hang_up = rng.random() < 0.11
    if not hang_up and body and not body.endswith(b"\r\n"):
        body += b"\r\n"
    # Never a terminator in the middle (what is written behind one is read as commands).
    while body.startswith(b".\r\n") or b"\r\n.\r\n" in body:
        if body.startswith(b".\r\n"):
            body = b"." + body
        else:
            body = body.replace(b"\r\n.\r\n", b"\r\n..\r\n")
    limit = None if rng.random() < 0.6 else rng.randint(1, 3000)
    return Case(
        f"random-{rng.random():.6f}",
        body if hang_up else body + END,
        tail=b"" if hang_up else rng.choice([TAIL, b"QUIT\r\n", SECOND]),
        limit=limit,
        hang_up=hang_up,
    )


@pytest.mark.parametrize("batch", range(10))
async def test_random_streams_are_answered_as_aiosmtpd_answers_them(batch: int) -> None:
    """300 streams in ten batches, each seeded: a failure names its seed and plan."""
    for i in range(30):
        seed = batch * 1000 + i
        case = _random_stream(random.Random(seed))
        try:
            await _compare(case, expect=False, thorough=False)
        except AssertionError as error:
            raise AssertionError(f"seed {seed}: {error}") from None


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #

#: One copy of the message, with room for BytesIO's growth (it over-allocates by an eighth until
#: ``getvalue()`` cuts it) and the reader's own buffers. aiosmtpd's per-line buffers are 2.8 to 3.0.
BOUND = 1.2


def _big_message(size: int) -> tuple[bytes, bytes]:
    """A message of base64 lines (76 bytes and a CRLF, as MIME makes them) of about ``size`` bytes,
    with a dotted line in its header: as it goes on the wire, and as the server must hand it over.
    """
    raw = random.Random(7).randbytes(size * 3 // 4)
    encoded = base64.b64encode(raw)
    body = b"\r\n".join(encoded[i : i + 76] for i in range(0, len(encoded), 76)) + b"\r\n"
    head = b"Subject: big\r\nContent-Type: text/plain\r\n\r\n"
    return head + b"..dotted line\r\n" + body, head + b".dotted line\r\n" + body


@dataclass
class Peak:
    #: How far Python's allocations rose, at their peak, from the 354 to the reply.
    peak: int
    #: What was allocated when the server had acted on the first ``mid`` bytes of the message.
    mid: int
    #: What was still allocated after the reply.
    held: int
    transcript: bytes


async def _stage_peak(
    cls: type[SMTP],
    stream: bytes,
    *,
    reply: bytes = OK,
    expected: bytes | None = None,
    mid: int = 0,
    options: dict[str, Any] | None = None,
) -> Peak:
    """The peak of ``tracemalloc`` over the DATA stage of ``stream`` (a message and no terminator),
    what is allocated once the server has acted on its first ``mid`` bytes, and what is held after
    the reply. Everything the test itself builds (the message and its terminator) exists before the
    count starts, and is written from a ``memoryview``, so the in-process client's own copy is not
    counted."""
    payload = stream + END
    seen: dict[str, Any] = {}

    class Measure:
        calls: list[Call] = []

        async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
            content = envelope.content
            seen["one object"] = content is envelope.original_content
            seen["type"] = type(content)
            seen["length"] = len(content)
            seen["sha256"] = hashlib.sha256(content).digest()
            return OK.decode()

    async with serve(cls, handler=Measure(), **(options or {})) as served:
        conn, protocol = await Conn.open(served)
        await conn.say(PRELUDE)
        await _until(lambda: BEGIN in conn.heard, "the 354")
        gc.collect()
        tracemalloc.start(1)
        try:
            tracemalloc.reset_peak()
            base = tracemalloc.get_traced_memory()[0]
            view = memoryview(payload)
            start = middle = 0
            for stop in [mid, len(view)] if mid else [len(view)]:
                for at in range(start, stop, 64 * 1024):
                    await conn.say(view[at : min(at + 64 * 1024, stop)])
                start = stop
                if mid and stop == mid:
                    await _quiet(conn, protocol)
                    await _settle()
                    middle = tracemalloc.get_traced_memory()[0] - base
            await _until(lambda: reply in conn.heard, f"{reply!r}")
            await _settle()
            held = tracemalloc.get_traced_memory()[0] - base
            peak = tracemalloc.get_traced_memory()[1] - base
        finally:
            tracemalloc.stop()
        transcript = bytes(conn.heard)
        await conn.close()
    if expected is not None:
        assert seen["one object"] and seen["type"] is bytes
        assert seen["length"] == len(expected)
        assert seen["sha256"] == hashlib.sha256(expected).digest(), "not the message"
    return Peak(peak, middle, held, transcript)


async def test_a_24_mib_message_peaks_at_the_message_in_the_data_stage() -> None:
    wire, content = _big_message(24 * MIB)
    peak = await _stage_peak(_new_class(), wire, expected=content)
    multiple = peak.peak / len(content)
    assert multiple <= BOUND, f"the DATA stage peaked at {multiple:.2f} x the message"
    assert peak.held <= 0.01 * len(content), "something of the message is held after the reply"


async def test_aiosmtpds_own_data_stage_is_the_control_that_the_measure_can_fail() -> None:
    """The same measure on aiosmtpd's ``smtp_DATA`` reads 3.9 x (the copy map's N1: 1.8 x of lines,
    the joined message, and the buffer views of the join): the one thing the item replaces. If a
    later aiosmtpd made this cheap, the override would be unneeded."""
    wire, content = _big_message(8 * MIB)
    peak = await _stage_peak(SMTP, wire, expected=content)
    multiple = peak.peak / len(content)
    assert multiple > 2.5, f"aiosmtpd's DATA stage peaked at only {multiple:.2f} x the message"


@pytest.mark.parametrize("kind", ["by its lines", "by a long line", "inside a long line"])
async def test_a_refused_message_is_let_go_at_once_and_not_held(kind: str) -> None:
    """On TOO_MUCH the buffer is let go at once ("discard data immediately"), and what follows is
    read and counted, not kept. Measured when the refusal has tripped, with the rest of the message
    still to come (nothing of the buffer is left), at the stage's peak (about the part that was
    kept, not the message) and after the reply (nothing is left)."""
    wire, _ = _big_message(12 * MIB)
    kept = wire[: wire.index(b"\r\n", 4 * MIB) + 2]  # whole lines, a little over 4 MiB
    if kind == "by its lines":
        stream, limit, mid = wire, 4 * MIB, len(kept)
    elif kind == "by a long line":
        stream, limit = kept + _line(3000) + wire[len(kept) :], len(kept) + 2000
        mid = len(kept) + 3000
    else:
        stream, limit, mid = _line(6 * MIB) + wire, 4 * MIB, 5 * MIB
    bound = 1.25 * limit + MIB
    options = {"data_size_limit": limit}
    peak = await _stage_peak(_new_class(), stream, reply=TOO_MUCH, mid=mid, options=options)
    assert peak.mid <= MIB // 4, f"{peak.mid / MIB:.2f} MiB of a refused message is still held"
    assert peak.peak <= bound, f"the stage peaked at {peak.peak / MIB:.2f} MiB"
    assert peak.held <= MIB // 2, "something of the refused message is still held"


async def test_a_stream_with_no_line_ends_is_held_under_the_size_limit_alone() -> None:
    """aiosmtpd keeps every chunk of a line that has not ended until it does (a buffer that the size
    limit does not bound). Here the size limit bounds a line like a message."""
    stream = b"x" * (8 * MIB) + b"\r\n"
    limit = {"data_size_limit": MIB}
    peak = await _stage_peak(_new_class(), stream, reply=TOO_MUCH, options=limit)
    assert peak.peak <= 0.3 * len(stream), f"held {peak.peak / len(stream):.2f} x a refused stream"
    peak = await _stage_peak(_new_class(), stream, expected=stream)
    assert peak.peak <= BOUND * len(stream), "a long line is held more than once"


class _Counting:
    """A memory budget with room for ``room`` bytes that notes what is held of it."""

    def __init__(self, room: int) -> None:
        self.room, self.held, self.most = room, 0, 0

    def reserve(self, size: int) -> bool:
        if self.held + size > self.room:
            return False
        self.held += size
        self.most = max(self.most, self.held)
        return True

    def release(self, size: int) -> None:
        self.held -= size

    def timeout(self) -> float | None:
        return None


@pytest.mark.parametrize("room", [32 * MIB, 2 * MIB])
async def test_a_long_line_is_counted_by_the_memory_budget(room: int) -> None:
    """A piece of a line may be larger than one step of the budget."""
    budget = _Counting(room)
    budgeted = type("Budgeted", (_new_class(),), {"data_budget": budget})
    stream = _line(3 * MIB)
    async with serve(budgeted) as served:
        outcome = await play(served, [PRELUDE, stream + END + b"QUIT\r\n"])
    if room > len(stream):
        assert [c.content for c in outcome.calls] == [stream]
        assert budget.most >= len(stream)
    else:
        assert b"451 4.3.2 Too much mail is arriving at once" in outcome.transcript
        assert not outcome.calls
    assert budget.held == 0


async def test_a_message_refused_after_data_leaves_a_line_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reply tells the client alone. Who wrote, to how many and why; nothing of the message."""
    stream = [PRELUDE, b"Subject: private words\r\n\r\n" + _line(2000) + END + b"QUIT\r\n"]
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.datastage"):
        async with serve(_new_class(), data_size_limit=1000) as served:
            await play(served, stream)
    (record,) = [r for r in caplog.records if r.name == "pyexchangeserver.smtp.datastage"]
    text = record.getMessage()
    assert "message refused (DATA): from='sender@example.com' rcpts=1 size=2026: 552" in text
    assert "private" not in text


async def test_a_message_refused_for_the_size_it_declares_leaves_a_line_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A mail server says how large the message is (RFC 1870) and is refused before it sends any of
    it. Each is a mail that did not arrive."""
    commands = [
        b"EHLO client.example\r\n",
        b"MAIL FROM:<sender@example.com> BODY=8BITMIME SIZE=1001\r\n",
        b"MAIL FROM:<other@example.com> size=99999999999\r\n",
        b"MAIL FROM:<sender@example.com> SIZE=1000\r\n",
        b"QUIT\r\n",
    ]
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.datastage"):
        async with serve(_new_class(), data_size_limit=1000) as served:
            outcome = await play(served, commands)
    assert outcome.transcript.count(b"552 Error: message size exceeds") == 2
    records = [r for r in caplog.records if r.name == "pyexchangeserver.smtp.datastage"]
    first, second = (r.getMessage() for r in records)
    assert "message refused (MAIL FROM): from='sender@example.com' size=1001: 552" in first
    assert "message refused (MAIL FROM): from='other@example.com' size=99999999999: 552" in second


def test_bytesio_getvalue_hands_over_its_own_buffer() -> None:
    """The reader relies on it: ``getvalue()`` cuts the buffer to its length in place and returns
    it, with no copy of the message (the copy would be a second 1.0 x at the end of every message).
    """
    line = b"x" * 76 + b"\r\n"
    written = len(line) * (16 * MIB // len(line))
    gc.collect()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        buffer = io.BytesIO()
        for _ in range(16 * MIB // len(line)):
            buffer.write(line)
        assert tracemalloc.get_traced_memory()[0] - base >= written
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        value = buffer.getvalue()
        assert tracemalloc.get_traced_memory()[1] - before < 0.01 * written, "getvalue() copied"
        assert buffer.getvalue() is value
        del buffer
        assert tracemalloc.get_traced_memory()[0] - base < 1.01 * written
        assert len(value) == written
    finally:
        tracemalloc.stop()


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


async def test_no_line_of_a_message_is_logged_and_a_lost_connection_still_is() -> None:
    """aiosmtpd logs each DATA line at DEBUG (``DATA readline: ...``): a message's content does not
    belong in a log. A connection lost in DATA is logged as before, to aiosmtpd's own logger."""
    marker = "SECRET-LINE-OF-A-MESSAGE"
    message = [PRELUDE, b"Subject: x\r\n\r\n" + marker.encode() + b"\r\n.\r\nQUIT\r\n"]
    cut_short = [PRELUDE, b"Subject: x\r\n\r\n" + marker.encode() + b"\r\npartial"]
    kept: dict[str, list[logging.LogRecord]] = {}
    for label, cls in (("aiosmtpd", SMTP), ("new", _new_class())):
        async with serve(cls) as served:
            delivered = await play(served, message, log_level=logging.DEBUG)
            lost = await play(served, cut_short, hang_up=True, log_level=logging.DEBUG)
        assert lost.lost_in_data == 1, label
        kept[label] = delivered.records + lost.records
    assert any(marker in r.getMessage() for r in kept["aiosmtpd"]), "the control logs no line"
    for record in kept["new"]:
        assert marker not in record.getMessage() and marker not in str(record.args), record
    assert any(r.getMessage() == "Connection lost during DATA" for r in kept["new"])
    assert {r.name for r in kept["new"] if "DATA" in r.getMessage()} == {"mail.log"}


# --------------------------------------------------------------------------- #
# The listeners
# --------------------------------------------------------------------------- #


async def test_every_listener_class_the_server_builds_uses_the_new_data_stage(
    factory: sessionmaker[Session],
) -> None:
    from pyexchangeserver.smtp.datastage import DataStageSMTP

    new = DataStageSMTP.__dict__["smtp_DATA"]
    assert new is not SMTP.smtp_DATA
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    guard = SmtpGuard()
    mx, guarded_mx = InboundHandler(factory), InboundHandler(factory, guard=guard)
    msa, guarded_msa = MsaHandler(factory), MsaHandler(factory, guard=guard)
    authenticator = SmtpAuthenticator(factory)
    name = HOSTNAME
    built = {
        "25, no guard, no authenticator": _inbound_smtp_factory(mx, None, hostname=name)(),
        "25, no guard, a TLS context": _inbound_smtp_factory(mx, tls, hostname=name)(),
        "25, no guard, authenticator": _inbound_smtp_factory(
            mx, tls, authenticator, hostname=name
        )(),
        "25, guarded": _inbound_smtp_factory(guarded_mx, tls, authenticator, hostname=name)(),
        "25, guarded, no authenticator": _inbound_smtp_factory(guarded_mx, None, hostname=name)(),
        "587": submission_smtp_factory(msa, tls, hostname=name)(),
        "587, guarded": submission_smtp_factory(guarded_msa, tls, hostname=name)(),
        "465": implicit_tls_smtp_factory(msa, hostname=name)(),
        "465, guarded": implicit_tls_smtp_factory(guarded_msa, hostname=name)(),
    }
    for label, protocol in built.items():
        assert isinstance(protocol, DataStageSMTP), label
        assert type(protocol).smtp_DATA is new, label
        # What aiosmtpd dispatches the DATA command to (built from `dir(self)` at construction).
        assert protocol._smtp_methods["DATA"].__func__ is new, label
        assert protocol._smtp_methods["DATA"].__smtp_syntax__ == "DATA", label
    assert not any(type(p).smtp_DATA is SMTP.smtp_DATA for p in built.values())


@pytest.mark.parametrize("guarded", [False, True], ids=["no guard", "guard"])
@pytest.mark.parametrize("role", ["25", "587", "465"])
async def test_a_session_on_each_real_listener_reaches_the_new_data_stage(
    factory: sessionmaker[Session], role: str, guarded: bool
) -> None:
    """Built by the server's own factories: on 587 and 465 an unauthenticated ``DATA`` is refused
    530 before the 354 (the AUTH check of ``smtp_DATA``), on 25 it is refused for want of a
    recipient (503) after ``HELP DATA`` has answered from the new method's own help text."""
    guard = SmtpGuard() if guarded else None
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if role == "25":
        make = _inbound_smtp_factory(InboundHandler(factory, guard=guard), None, hostname=HOSTNAME)
    elif role == "587":
        make = submission_smtp_factory(MsaHandler(factory, guard=guard), tls, hostname=HOSTNAME)
    else:
        make = implicit_tls_smtp_factory(MsaHandler(factory, guard=guard), hostname=HOSTNAME)
    server = await asyncio.get_running_loop().create_server(make, host=HOST, port=0)
    try:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection(HOST, port)
        writer.write(b"EHLO c.test\r\nHELP DATA\r\nDATA\r\nQUIT\r\n")
        await writer.drain()
        async with asyncio.timeout(20):
            said = await reader.read()
        writer.close()
    finally:
        server.close()
        await server.wait_closed()
    if role == "25":
        assert b"250 Syntax: DATA" in said and b"503 Error: need RCPT command" in said
    else:
        assert b"530 5.7.0 Authentication required" in said and BEGIN not in said


# --------------------------------------------------------------------------- #
# The pin: the override copies the structure of a private aiosmtpd method
# --------------------------------------------------------------------------- #

_ROOT = Path(__file__).resolve().parents[2]
_PIN = "1.4.6"


def test_the_installed_version_is_the_one_the_override_was_written_for() -> None:
    """``smtp_DATA`` here copies the structure of aiosmtpd's, and uses its private pieces
    (``_reader``, ``_writer``, ``_handle_hooks``, ``_decode_data``, ``_set_post_data_state``,
    ``_call_handler_hook``, ``_DataState``). A different version may have changed any of them, so
    this fails, loudly, until someone has read the new version's ``smtp_DATA`` against
    ``smtp/datastage.py`` (the equivalence tests in this file pass or fail on the facts) and changed
    the pin in pyproject.toml, uv.lock and here, together."""
    installed = metadata.version("aiosmtpd")
    assert installed == _PIN, (
        f"aiosmtpd {installed} is installed but the DATA stage was written against {_PIN}: re-read "
        "the version's smtp_DATA against smtp/datastage.py before changing the pin"
    )


def test_pyproject_and_the_lock_pin_aiosmtpd_exactly() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pins = {
        re.split(r"[\[=<>~! ]", dep, maxsplit=1)[0].lower(): dep.replace(" ", "")
        for dep in project["project"]["dependencies"]
    }
    assert pins["aiosmtpd"] == f"aiosmtpd=={_PIN}"
    lock = tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {p["name"]: p["version"] for p in lock["package"]}
    assert versions["aiosmtpd"] == _PIN
    (ours,) = [p for p in lock["package"] if p["name"] == "pyexchangeserver"]
    wanted = {d["name"]: d["specifier"] for d in ours["metadata"]["requires-dist"]}
    assert wanted["aiosmtpd"] == f"=={_PIN}"


async def test_the_private_pieces_the_override_uses_exist() -> None:
    from aiosmtpd import smtp as aiosmtpd_smtp

    for name in ("NOMINAL", "TOO_MUCH"):
        assert hasattr(aiosmtpd_smtp._DataState, name), f"aiosmtpd's _DataState has no {name}"
    async with serve(_new_class()) as served:
        conn, protocol = await Conn.open(served)
        for name in (
            "_reader",
            "_writer",
            "_handle_hooks",
            "_decode_data",
            "data_size_limit",
            "line_length_limit",
            "envelope",
            "transport",
            "event_handler",
            "check_helo_needed",
            "check_auth_needed",
            "_set_post_data_state",
            "_call_handler_hook",
            "push",
        ):
            assert hasattr(protocol, name), f"aiosmtpd's SMTP has no {name}"
        assert protocol.line_length_limit == LINE_LIMIT
        assert protocol._reader._limit == LINE_LIMIT
        await conn.close()
