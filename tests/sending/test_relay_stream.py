"""The relay streams a large message.

The relay held up to twenty queued messages whole for a whole pass (``_load_due`` read each row's
``mime_blob`` into a ``_DueMessage``), and for each one dkimpy parsed it three times (7 MiB of
transient memory for 1 MiB of mail), aiosmtplib's ``execute_data_command`` copied it three more
times (4.7 MiB), and the final settle rewrote the stored copy inside SQLite (2 MiB). One 8 MiB
message peaked at about seven times its size. Now:

* ``_load_due`` reads no blob: it asks SQLite for each row's ``length(mime_blob)`` and the relay
  reads the message of a row when it gets to it, one at a time;
* a message of ``STREAM_BYTES`` (1 MiB, the large-send size) or more goes through the relay in
  pieces when the relay's sender and signer can take it (the product's own): read with SQLite's
  incremental blob I/O in 256 KiB pieces (each piece its own short read, so no read snapshot is held
  while the far end is slow), signed from the header block plus a body hash taken over the pieces,
  and written as DATA by a chunked writer that makes exactly the bytes aiosmtplib makes. A message
  under 1 MiB, and any message whose sender or signer is a test's own function, keeps today's path:
  the bytes are read whole, signed by ``bytes -> bytes``, and handed to a ``(from, rcpts, bytes)``
  sender;
* the final settle sets ``mime_blob = b""`` in the one UPDATE that makes the row SENT or FAILED (the
  row stays: it is the ClientId record). A bounce is built from the header block the relay read
  before it sent, so it does not need the stored copy any more.

The pins these tests keep: aiosmtplib and dkimpy are used through their internals now, so their
versions are pinned exactly, and a test fails loudly when the installed ones differ.

Names the change adds are used where they are needed (``_stream()`` imports the new module when a
test asks for it), so that each test fails by itself on the code before the change.

A queued message is now a header block in its row (``mime_head``) and a
body in the blob store (``body_id``): the relay reads it as ``StoredSource`` (the head it took with
the row, then the pieces of the body: ``blobstore.pieces``, 512 KiB each), and a row the previous
release queued (its bytes in the old column, which the backfill has not converted) as
``BlobSource``, as before. ``_load_due`` sizes a row by ``mime_len`` (or the old column's length),
the final settle writes an empty value in the new form, and a body whose row has gone survives it
until the reclaim deletes it. The tests that read a row's pieces run over both forms
(``@FORMS``: the row is queued in the new form, and ``to_legacy`` makes it the previous release's);
the rest of the file queues in the new form, which is what the code writes.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.util
import gc
import hashlib
import importlib
import json
import random
import re
import sqlite3
import ssl
import sys
import time
import tomllib
import tracemalloc
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.generator import Generator
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosmtplib
import dkim
import pytest
import pytest_asyncio
import trustme
from aiohttp.test_utils import TestClient, TestServer
from aiosmtplib.protocol import LINE_ENDINGS_REGEX, PERIOD_REGEX, SMTPProtocol
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from legacy_store_support import to_legacy
from pyexchangeserver.content.headers import header_block
from pyexchangeserver.content.mime import header_section
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.smtp import dsn as dsn_module
from pyexchangeserver.smtp import outbound as outbound_module
from pyexchangeserver.smtp import submission as submission_module
from pyexchangeserver.smtp.dsn import build_dsn
from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    direct_mx_sender,
    dkim_from_domains,
    dkim_header_list,
    make_dkim_signer,
    make_domain_dkim_signer,
    smarthost_sender,
)
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    blobstore,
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
from sending.test_relay import ARRIVED, FAILED, build_dsn_before_item_09
from sending.test_relay import _corpus as _bounce_corpus

MiB = 1024 * 1024
ALICE = "alice@example.com"
REMOTE = "carol@remote.example"
OTHER = "dave@other.example"
FROZEN_TIME = 1_700_000_000.0

linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="reads SQLite's counters from libsqlite3"
)


def _stream() -> Any:
    """The module the change adds, imported when a test needs it."""
    return importlib.import_module("pyexchangeserver.smtp.outstream")


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def _photo_message(
    size: int, *, to: str = REMOTE, subject: str = "Photos", seed: int = 1, sender: str = ALICE
) -> bytes:
    """A phone-like message of about ``size`` bytes: CRLF headers, a note, and a base64 part of
    random bytes (they do not compress, like JPEGs), 76 characters to a line."""
    head = (
        f"From: Alice <{sender}>\r\nTo: {to}\r\nSubject: {subject}\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        f"Message-ID: <m{seed}@example.com>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPhotos attached.\r\n"
        "--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
        'Content-Disposition: attachment; filename="p.jpg"\r\n\r\n'
    ).encode()
    raw = random.Random(seed).randbytes(max(0, (size - len(head) - 64) * 3 // 4))
    return head + base64.encodebytes(raw).replace(b"\n", b"\r\n") + b"--B0--\r\n"


_HEADERS = (
    b"From: Alice <alice@example.com>\r\nTo: bob@remote.example\r\nSubject: s\r\n"
    b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <c@example.com>\r\n"
)


def _has_lone_cr(data: bytes) -> bool:
    return data.count(b"\r") != data.count(b"\r\n")


def _corpus() -> dict[str, bytes]:
    """Messages of every shape a DKIM signature has to survive (the stored message of a row is
    anything its producer wrote). Keys name the case."""
    lf = lambda data: data.replace(b"\r\n", b"\n")  # noqa: E731
    rng = random.Random(11)
    lines = b"".join(
        base64.b64encode(rng.randbytes(57)) + b"\r\n" for _ in range(300)
    )  # 300 base64 lines
    return {
        "CRLF": _HEADERS + b"\r\nhello\r\nworld\r\n",
        "bare LF": lf(_HEADERS + b"\r\nhello\r\nworld\r\n"),
        "mixed line endings": _HEADERS + b"\r\nhello\nworld\r\nmore\n",
        "LF header block closed by a CRLF blank line": lf(_HEADERS) + b"\r\nbody\r\n",
        "empty body": _HEADERS + b"\r\n",
        "no trailing CRLF": _HEADERS + b"\r\nhello",
        "one trailing CRLF": _HEADERS + b"\r\nhello\r\n",
        "two trailing CRLFs": _HEADERS + b"\r\nhello\r\n\r\n",
        "a run of trailing CRLFs": _HEADERS + b"\r\nhello\r\n" + b"\r\n" * 97,
        "a run of trailing bare LFs": _HEADERS + b"\r\nhello\n\n\n\n",
        "a body of CRLFs only": _HEADERS + b"\r\n" + b"\r\n" * 12,
        "blank lines inside the body": _HEADERS + b"\r\none\r\n\r\n\r\n\r\ntwo\r\n\r\n",
        "the header block ends the message (a blank line, no body)": _HEADERS + b"\r\n",
        "the header block ends the message (no blank line)": _HEADERS,
        "the header block ends the message (no final CRLF)": _HEADERS.rstrip(b"\r\n"),
        "a blank line first (no headers)": b"\r\nhello\r\n",
        "8-bit headers": (
            b"From: Caf\xc3\xa9 <alice@example.com>\r\nTo: bob@remote.example\r\n"
            b"Subject: R\xc3\xa9sum\xc3\xa9 \xe4\xb8\xad\xe6\x96\x87\r\n"
            b"X-Note: \xe9t\xe9 latin-1\r\n"
            b"Message-ID: <8@example.com>\r\n\r\nbody \xff\xfe\r\n"
        ),
        "8-bit body": _HEADERS + b"\r\nCaf\xc3\xa9 \x80\x81\x82 \xff\r\n",
        "folded and repeated headers": (
            b"From: alice@example.com\r\nSubject: a long subject that is\r\n folded over\r\n"
            b"\ttwo lines\r\nTo: a@remote.example\r\nTo: b@remote.example\r\n"
            b"Message-ID:\r\n <f@example.com>\r\n\r\nbody\r\n"
        ),
        "periods at the start of lines": _HEADERS + b"\r\n.one\r\n..two\r\n.\r\nthree\r\n.",
        "long lines": _HEADERS + b"\r\n" + b"x" * 5000 + b"\r\n" + b"y" * 100_000 + b"\r\n",
        "base64 lines": _HEADERS + b"\r\n" + lines,
        "a lone CR in the body": _HEADERS + b"\r\nhel\rlo\r\nworld\r\n",
        "a lone CR at the very end": _HEADERS + b"\r\nhello\r\nworld\r",
        "lone CRs for line endings in the body": _HEADERS + b"\r\none\rtwo\rthree\r",
        "a CRCRLF": _HEADERS + b"\r\none\r\r\ntwo\r\n",
        "a lone CR in a header value (today's path)": (
            _HEADERS.replace(b"Subject: s", b"Subject: s\rt") + b"\r\nhello\r\n"
        ),
        "lone CRs for every line ending (today's path)": (
            _HEADERS + b"\r\nhello\r\nworld\r\n"
        ).replace(b"\r\n", b"\r"),
    }


def _in_header(name: str) -> bool:
    """Whether the corpus case has its lone CR in the header block (the stream hands those to
    today's path)."""
    return "header value" in name or "every line ending" in name


def _wire_view(mime: bytes) -> bytes:
    """``mime`` as DATA carries it, line endings made CRLF (aiosmtplib's own regex)."""
    return LINE_ENDINGS_REGEX.sub(b"\r\n", mime)


def _transform(message: bytes) -> bytes:
    """What ``SMTPProtocol.execute_data_command`` writes for ``message`` (its four lines, from the
    module's own regexes)."""
    message = LINE_ENDINGS_REGEX.sub(b"\r\n", message)
    message = PERIOD_REGEX.sub(b"..", message)
    if not message.endswith(b"\r\n"):
        message += b"\r\n"
    return message + b".\r\n"


def _unstuff(data: bytes) -> bytes:
    """What a receiver makes of the DATA bytes: the closing line gone, a doubled period undone."""
    assert data.endswith(b".\r\n"), data[-20:]
    return re.sub(rb"(?m)^\.\.", b".", data[:-3])


class MemorySource:
    """A stored message that is bytes in memory: the interface ``StreamedMessage`` reads from."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    @property
    def length(self) -> int:
        return len(self.data)

    def pieces(self, size: int = 256 * 1024) -> Iterator[bytes]:
        for start in range(0, len(self.data), size):
            yield self.data[start : start + size]


@pytest.fixture(scope="module")
def keys() -> dict[str, tuple[bytes, bytes]]:
    """Three RSA keys (PEM, and the TXT record of the public half), for three signing domains."""
    made: dict[str, tuple[bytes, bytes]] = {}
    for name in ("default", "a", "b"):
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        der = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        made[name] = (pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der))
    return made


def _dns(keys: dict[str, tuple[bytes, bytes]]) -> Callable[..., bytes]:
    records = {
        b"sel._domainkey.example.com.": keys["default"][1],
        b"sel._domainkey.a.example.": keys["a"][1],
        b"sel._domainkey.b.example.": keys["b"][1],
    }

    def lookup(name: bytes, timeout: int = 5) -> bytes:
        return records.get(name, b"")

    return lookup


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """One clock for the ``t=`` of every signature in a test, so that two signers can be equal."""
    monkeypatch.setattr(time, "time", lambda: FROZEN_TIME)


# --------------------------------------------------------------------------- #
# The far end
# --------------------------------------------------------------------------- #


@dataclass
class Got:
    """One message as the far end saw it."""

    mail: str
    rcpts: list[str]
    length: int
    sha256: str
    data: bytes | None


class _Inbox:
    """Bytes read from a connection and not yet used. A client does not wait for an answer before
    it writes its next command (aiosmtplib writes RSET straight after a message it is told to
    give up on), so the end of a message and the command after it can come in one read."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self.buffer = bytearray()

    async def fill(self) -> bool:
        chunk = await self._reader.read(65536)
        self.buffer += chunk
        return bool(chunk)

    async def readline(self) -> bytes:
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                line = bytes(self.buffer[: end + 1])
                del self.buffer[: end + 1]
                return line
            if not await self.fill():
                return b""


class RawSink:
    """An SMTP peer on loopback that records what it is sent, byte for byte: the commands, and the
    DATA exactly as it came (dot-stuffed, with its closing line) as a length and a SHA-256, and as
    the bytes when ``keep``. It says what it is told to say: SIZE, STARTTLS, a refusal for chosen
    recipients, the replies to MAIL and DATA, an early answer in the middle of the message, none
    after it; it can also stop reading for a while (``pause``) or drop the connection."""

    def __init__(
        self,
        *,
        size: int | None = None,
        tls: ssl.SSLContext | None = None,
        refuse: dict[str, str] | None = None,
        mail: str = "250 2.1.0 Ok",
        start: str = "354 Go ahead",
        done: str | None = "250 2.0.0 Ok: queued",
        early: tuple[int, str] | None = None,
        vanish_after: int | None = None,
        pause: tuple[int, float] | None = None,
        keep: bool = False,
    ) -> None:
        self.size, self.tls, self.refuse = size, tls, refuse or {}
        self.mail_reply, self.start, self.done = mail, start, done
        self.early, self.vanish_after, self.keep = early, vanish_after, keep
        self.pause = pause
        self.transcript: list[str] = []
        self.got: list[Got] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._handlers: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> RawSink:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        for task in list(self._handlers):
            task.cancel()
        with suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 5)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        self._writers.add(writer)
        secure = False
        mail_line = ""
        rcpts: list[str] = []
        inbox = _Inbox(reader)

        def say(*lines: str) -> None:
            writer.write("".join(f"{line}\r\n" for line in lines).encode())

        try:
            say("220 sink.test ESMTP")
            while True:
                raw = await inbox.readline()
                if not raw:
                    return
                text = raw.decode("ascii", "replace").rstrip("\r\n")
                self.transcript.append(text)
                verb = text.split(" ", 1)[0].upper()
                if verb in ("EHLO", "HELO"):
                    extra = [f"250-SIZE {self.size}"] if self.size is not None else []
                    if self.tls is not None and not secure:
                        extra.append("250-STARTTLS")
                    say("250-sink.test", *extra, "250 8BITMIME")
                elif verb == "STARTTLS":
                    assert self.tls is not None
                    say("220 2.0.0 Ready to start TLS")
                    await writer.drain()
                    await writer.start_tls(self.tls)
                    secure = True
                elif verb == "MAIL":
                    mail_line, rcpts = text, []
                    say(self.mail_reply)
                elif verb == "RCPT":
                    found = re.search(r"<([^>]*)>", text)
                    address = found.group(1) if found else ""
                    if address in self.refuse:
                        say(self.refuse[address])
                    else:
                        rcpts.append(address)
                        say("250 2.1.5 Ok")
                elif verb == "DATA":
                    say(self.start)
                    await writer.drain()
                    if not self.start.startswith("354"):
                        continue
                    if not await self._data(inbox, writer, mail_line, rcpts):
                        return
                elif verb == "RSET":
                    say("250 2.0.0 Ok")
                elif verb == "QUIT":
                    say("221 2.0.0 Bye")
                    await writer.drain()
                    return
                else:
                    say("500 5.5.2 what?")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()
            self._writers.discard(writer)

    async def _data(
        self,
        inbox: _Inbox,
        writer: asyncio.StreamWriter,
        mail_line: str,
        rcpts: list[str],
    ) -> bool:
        hasher, total, seen = hashlib.sha256(), 0, b""
        kept = bytearray() if self.keep else None
        answered = False
        while True:
            if not inbox.buffer and not await inbox.fill():
                return False
            chunk = bytes(inbox.buffer)
            inbox.buffer.clear()
            window = seen + chunk
            end = window.find(b"\r\n.\r\n")
            if end >= 0:  # the message ends here: what follows is the next command
                cut = end + 5 - len(seen)
                inbox.buffer += chunk[cut:]
                chunk = chunk[:cut]
            seen = window[-4:]
            hasher.update(chunk)
            total += len(chunk)
            if kept is not None:
                kept += chunk
            if self.vanish_after is not None and total >= self.vanish_after:
                return False
            if self.pause is not None and total >= self.pause[0]:
                await asyncio.sleep(self.pause[1])  # takes no more for a while: a slow far end
                self.pause = None
            if self.early is not None and not answered and total >= self.early[0]:
                writer.write(f"{self.early[1]}\r\n".encode())  # an answer before the message ends
                await writer.drain()
                answered = True
            if end >= 0:
                break
        data = bytes(kept) if kept is not None else None
        self.got.append(Got(mail_line, list(rcpts), total, hasher.hexdigest(), data))
        if self.done is None:
            await asyncio.sleep(3600)  # never answers
        elif not answered:
            writer.write(f"{self.done}\r\n".encode())
            await writer.drain()
        return True


@pytest.fixture(scope="module")
def tls_pair() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """(the far end's context, a client context that trusts it): a certificate for 127.0.0.1."""
    ca = trustme.CA()
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server)
    client = ssl.create_default_context()
    ca.configure_trust(client)
    return server, client


# --------------------------------------------------------------------------- #
# The database, the rows, the relay
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    url = f"sqlite+pysqlite:///{tmp_path / 'relay.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
    read_engine = create_read_only_engine(url)
    try:
        yield World(engine, factory, read_engine, create_read_session_factory(read_engine))
    finally:
        read_engine.dispose()
        engine.dispose()


def _mailbox_id(session: Session, address: str = ALICE) -> int:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox.id


def _queue(
    factory: sessionmaker[Session],
    recipients: list[str],
    mime: bytes,
    *,
    owner: str | None = ALICE,
    state: OutboundState = OutboundState.QUEUED,
    recipient_status: str | None = None,
    form: str = "new",
) -> int:
    """Queue ``mime`` for ``recipients``; the id of the row. ``form="legacy"`` leaves the database
    in the form of the previous release (every message, file and queued row in the old columns):
    the rows the relay finds waiting when the new code starts."""
    with session_scope(factory) as session:
        row = OutboundMessage(
            mailbox_id=None if owner is None else _mailbox_id(session, owner),
            envelope_from=owner or "",
            envelope_to=json.dumps(recipients),
            mime_blob=mime,
            state=state,
            next_attempt_at=datetime.now(UTC),
            recipient_status=recipient_status,
        )
        session.add(row)
        session.flush()
        row_id = row.id
    if form == "legacy":
        to_legacy(factory)
    return row_id


#: A test that reads a queued row runs on a row in the blob store's form and on one in the previous
#: release's (``_queue(..., form=form)``).
FORMS = pytest.mark.parametrize("form", ["new", "legacy"])


def _source(world: World, row_id: int, *, read: bool = True) -> Any:
    """The reader the relay makes of the stored message of ``row_id`` (``OutboundRelay._source``,
    chosen by the row's form): ``StoredSource`` for a row in the blob store's form, ``BlobSource``
    for the previous release's. ``read``: through the read-only engine (as ``main()`` builds the
    relay) or through the write engine."""
    relay = _relay(world, accept, read=read)
    with session_scope(world.factory) as session:
        size = session.scalar(
            select(OutboundMessage.mime_blob.size_sql()).where(OutboundMessage.id == row_id)
        )
    message = outbound_module._DueMessage(
        id=row_id, sender=ALICE, pending=[REMOTE], attempts=0, mailbox_id=None, size=size or 0
    )
    engine = relay._blob_engine()
    assert engine is not None
    source = relay._source(engine, message)
    assert source is not None
    return source


@dataclass(frozen=True)
class Row:
    state: OutboundState
    attempts: int
    status: dict[str, Any]
    blob_length: int


def _row(factory: sessionmaker[Session], row_id: int) -> Row:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        length = session.scalar(
            select(OutboundMessage.mime_blob.size_sql()).where(OutboundMessage.id == row_id)
        )
        return Row(
            row.state,
            row.attempts,
            json.loads(row.recipient_status) if row.recipient_status else {},
            length or 0,
        )


def _inbox(factory: sessionmaker[Session], address: str = ALICE) -> list[bytes]:
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, _mailbox_id(session, address))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert folder is not None
        items = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [item.mime_blob or b"" for item in items]


def _relay(
    world: World, sender: Any, signer: Any = None, *, read: bool = True, **kwargs: Any
) -> OutboundRelay:
    """The relay as ``main()`` builds it (the write factory and the read-only one), or with the
    write factory alone (``read=False``), as most tests build it."""
    return OutboundRelay(
        world.factory,
        sender,
        dkim_signer=signer,
        read_factory=world.read_factory if read else None,
        **kwargs,
    )


def _smarthost(sink: RawSink, *, client_tls: ssl.SSLContext | None = None) -> Any:
    """The product's own smarthost sender, to the sink (STARTTLS when ``client_tls``)."""
    return smarthost_sender(
        "127.0.0.1",
        sink.port,
        start_tls=client_tls is not None,
        tls_context=client_tls,
        local_hostname="relay.test",
    )


async def accept(_from: str, recipients: list[str], _mime: bytes) -> dict[str, RecipientOutcome]:
    return {r: RecipientOutcome(Disposition.ACCEPTED, 250) for r in recipients}


async def refuse(_from: str, recipients: list[str], _mime: bytes) -> dict[str, RecipientOutcome]:
    return {
        r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user")
        for r in recipients
    }


async def defer(_from: str, recipients: list[str], _mime: bytes) -> dict[str, RecipientOutcome]:
    return {r: RecipientOutcome(Disposition.TRANSIENT, 451, "451 4.7.1 later") for r in recipients}


# --------------------------------------------------------------------------- #
# Memory: Python's allocations and SQLite's own
# --------------------------------------------------------------------------- #


@dataclass
class Peak:
    python: int = 0
    sqlite: int = 0

    @property
    def total(self) -> int:
        return self.python + self.sqlite


def _libsqlite() -> Any:
    """SQLite's allocation counters (the ``sqlite3`` module links the same library, which
    ``tracemalloc`` cannot see into). A Python that has SQLite built in (not the system's shared
    library) has counters this cannot reach: the tests that need them are skipped there."""
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("sqlite3") or "libsqlite3.so.0")
        lib.sqlite3_libversion.restype = ctypes.c_char_p
        same = lib.sqlite3_libversion().decode() == sqlite3.sqlite_version
    except (OSError, AttributeError):
        same = False
    if not same:
        pytest.skip("the sqlite3 module is not linked to the system's libsqlite3")
    lib.sqlite3_memory_used.restype = ctypes.c_int64
    lib.sqlite3_memory_highwater.restype = ctypes.c_int64
    lib.sqlite3_memory_highwater.argtypes = [ctypes.c_int]
    return lib


@contextmanager
def measured() -> Iterator[Peak]:
    """How far Python's allocations (``tracemalloc``) and SQLite's (its high-water mark) rose above
    what was allocated at the start, at their peaks, while the block ran."""
    lib = _libsqlite()
    gc.collect()
    tracemalloc.start(1)
    peak = Peak()
    try:
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        lib.sqlite3_memory_highwater(1)
        used = lib.sqlite3_memory_used()
        try:
            yield peak
        finally:
            peak.python = tracemalloc.get_traced_memory()[1] - base
            peak.sqlite = lib.sqlite3_memory_highwater(0) - used
    finally:
        tracemalloc.stop()


# --------------------------------------------------------------------------- #
# 1. The chunked DATA writer makes aiosmtplib's bytes
# --------------------------------------------------------------------------- #

_ALPHABET = [
    b"\r",
    b"\n",
    b"\r\n",
    b".",
    b"..",
    b"a",
    b"bc",
    b"\n.",
    b"\r.",
    b".\r\n",
    b"\r\r\n",
    b"\n\r",
    b" ",
    b"line",
]
_EDGES = [
    b"",
    b"\r",
    b"\n",
    b"\r\n",
    b".",
    b".\r",
    b"\r.",
    b"a\r",
    b"a\r\n",
    b"a\n.",
    b"\r\r",
    b"\r\n.\r\n",
    b".\r\n.",
    b"a\r.\r.b",
    b"abc\r\n.def\r\n",
    b"\n\n.\n.",
    b"x\r\r\ny",
]


def _written(pieces: Iterable[bytes], encoder: Any) -> bytes:
    return b"".join([*(encoder.feed(piece) for piece in pieces), encoder.finish()])


def _cut(data: bytes, rng: random.Random) -> list[bytes]:
    """``data`` in pieces cut at random places: one byte at a time, or a few pieces, or many."""
    style = rng.choice(["bytes", "few", "many"])
    room = max(0, len(data) - 1)
    if style == "bytes":
        cuts = list(range(1, len(data)))
    else:
        cuts = (
            sorted(rng.sample(range(1, len(data)), min(room, rng.randint(1, 12)))) if room else []
        )
    bounds = [0, *cuts, len(data)]
    return [data[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]


def test_the_chunked_writer_makes_aiosmtplibs_bytes_for_random_messages() -> None:
    """Six thousand messages built of the pieces that matter (CR, LF, CRLF, periods, a period
    after a line end), each cut at random places, one byte at a time included: the writer's pieces
    joined are what ``execute_data_command``'s four lines make of the whole message."""
    stream = _stream()
    rng = random.Random(2026)
    for _ in range(6000):
        message = b"".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 45)))
        pieces = _cut(message, rng)
        assert _written(pieces, stream.WireEncoder()) == _transform(message), (message, pieces)


@pytest.mark.parametrize("message", _EDGES, ids=[repr(m) for m in _EDGES])
@pytest.mark.parametrize("size", [1, 2, 3, 1000])
def test_the_chunked_writer_on_the_edges_whatever_the_piece_size(message: bytes, size: int) -> None:
    """A lone CR at the end of a piece waits for the next one; a period at the start of a line is
    doubled across a piece boundary too; an empty message is a blank line and the end."""
    pieces = [message[i : i + size] for i in range(0, len(message), size)]
    assert _written(pieces, _stream().WireEncoder()) == _transform(message)


class _Recorder(asyncio.Transport):
    """A transport that keeps what is written to it."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[bytes] = []

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.writes.append(bytes(data))

    def is_closing(self) -> bool:
        return False

    def close(self) -> None:
        return None


async def _aiosmtplib_writes(message: bytes) -> bytes:
    """What the real ``SMTPProtocol.execute_data_command`` writes after ``DATA`` for ``message``."""
    protocol = SMTPProtocol(loop=asyncio.get_running_loop())
    transport = _Recorder()
    protocol.connection_made(transport)
    task = asyncio.ensure_future(protocol.execute_data_command(message, timeout=5))

    async def until(count: int) -> None:
        for _ in range(500):
            if len(transport.writes) >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"aiosmtplib wrote {len(transport.writes)} time(s), not {count}")

    await until(1)
    assert transport.writes[0] == b"DATA\r\n"
    protocol.data_received(b"354 go\r\n")
    await until(2)
    protocol.data_received(b"250 ok\r\n")
    await task
    return b"".join(transport.writes[1:])


async def test_the_chunked_writer_makes_what_the_real_execute_data_command_writes() -> None:
    """The same, against the real method (not a copy of its lines): a transport that records."""
    stream = _stream()
    rng = random.Random(7)
    for message in [
        *_EDGES,
        *(b"".join(rng.choice(_ALPHABET) for _ in range(30)) for _ in range(800)),
    ]:
        assert _written(_cut(message, rng), stream.WireEncoder()) == await _aiosmtplib_writes(
            message
        )


def test_a_piece_that_needs_no_change_is_written_as_it_is() -> None:
    """The common case (CRLF lines, none starting with a period) costs no copy at all."""
    piece = b"line one of a base64 part\r\nline two\r\n" * 5000
    encoder = _stream().WireEncoder()
    assert encoder.feed(piece) is piece


# --------------------------------------------------------------------------- #
# 2. DKIM from the header block and a body hash over the pieces
# --------------------------------------------------------------------------- #


def _signers(keys: dict[str, tuple[bytes, bytes]]) -> dict[str, Any]:
    single = make_dkim_signer("example.com", "sel", keys["default"][0])
    own = make_dkim_signer("a.example", "sel", keys["a"][0])
    parent = make_dkim_signer("b.example", "sel", keys["b"][0])
    return {
        "single key": single,
        "per-domain": make_domain_dkim_signer({"a.example": own, "b.example": parent}, single),
        "per-domain, no default": make_domain_dkim_signer({"a.example": own}, None),
    }


def _front(signer: Any, mime: bytes) -> bytes:
    """What the whole-message signer puts in front of ``mime`` (nothing if it leaves it as is)."""
    signed = signer(mime)
    assert signed.endswith(mime)
    return signed[: len(signed) - len(mime)]


def _streamed_front(signer: Any, mime: bytes, size: int) -> bytes | None:
    stream = _stream().WireStream.read(MemorySource(mime).pieces(size))
    if stream is None:
        return None
    try:
        return signer.sign_stream(stream)
    finally:
        stream.close()


_FROM_VARIANTS = {
    "From a domain with its own key": (b"alice@example.com", b"x@a.example"),
    "From a subdomain of a keyed domain": (b"alice@example.com", b"x@mail.b.example"),
    "From two domains": (b"alice@example.com", b"x@nokey.example, y@a.example"),
}


def _signing_corpus() -> dict[str, bytes]:
    corpus = _corpus()
    for name, (old, new) in _FROM_VARIANTS.items():
        corpus[name] = _HEADERS.replace(old, new) + b"\r\nhello\r\nworld\r\n"
    return corpus


@pytest.mark.parametrize("piece", [1, 7, 4099, 256 * 1024])
@pytest.mark.parametrize("name", list(_signing_corpus()))
def test_the_streamed_signature_is_what_dkim_sign_makes(
    name: str, piece: int, keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """For each message and each signer (one key; a key per From domain with the primary as the
    default; a key per domain and no default, which leaves other domains unsigned), the signature
    made from the header block and a body hash over pieces of ``piece`` bytes is, byte for byte,
    the one the whole-message signer makes (clock frozen): both sign the body as the wire carries
    it, so a message with a lone CR in its body has the same signature on either path. For a
    message without one that is ``dkim.sign`` of the stored bytes. A lone CR in the header block
    takes the whole-message path (the stream hands it over)."""
    mime = _signing_corpus()[name]
    for label, signer in _signers(keys).items():
        got = _streamed_front(signer, mime, piece)
        if _in_header(name):
            assert got is None, f"{label}: a lone CR in the headers must not be streamed"
            continue
        assert got is not None, label
        assert got == _front(signer, mime), f"{label}: not what the whole-message signer makes"
        assert got == _front(signer, _wire_view(mime)), label
        if not _has_lone_cr(mime):
            assert got == _front(signer, mime), f"{label}: not dkim.sign(whole)"
        if label == "per-domain, no default" and b"a.example" not in mime:
            assert got == b"", "a domain with no key is left unsigned"


@pytest.mark.parametrize("signer_name", ["single key", "per-domain"])
@pytest.mark.parametrize("name", [n for n in _signing_corpus() if not _in_header(n)])
def test_the_streamed_message_verifies_as_the_far_end_receives_it(
    name: str, signer_name: str, keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """Signed in pieces, written as DATA in pieces, un-stuffed as a receiver does: dkimpy verifies
    it (the lone-CR cases included; a message with no From, or with only headers, as well), for
    the one-key signer and the one with a key per From domain."""
    stream_module = _stream()
    mime = _signing_corpus()[name]
    signer = _signers(keys)[signer_name]
    front = _streamed_front(signer, mime, 64)
    assert front
    message = stream_module.StreamedMessage(front, MemorySource(mime))
    received = _unstuff(b"".join(message.wire_pieces(64)))
    assert received.startswith(b"DKIM-Signature:")
    assert dkim.verify(received, dnsfunc=_dns(keys))


def _reference_header_list(mime: bytes) -> list[bytes]:
    """The ``h=`` list of ``mime`` from dkimpy alone, read from the whole message."""
    headers, _body = dkim.rfc822_parse(mime)
    signed = [h.lower() for h, _v in headers if h.lower() in outbound_module.DKIM_SIGNED_HEADERS]
    return [*signed, b"from"]


def _dkimpys_front(mime: bytes, pem: bytes) -> bytes:
    """``dkim.sign`` of the stored bytes, as the relay signed every message before it streamed:
    the reference the signers are held to (the key, selector and domain of the tests)."""
    return dkim.sign(
        mime, b"sel", b"example.com", pem, include_headers=_reference_header_list(mime)
    )


def _dkimpys_own(mime: bytes, pem: bytes) -> bytes:
    return _dkimpys_front(mime, pem) + mime


def _lone_cr_in_body(mime: bytes) -> bool:
    blank = re.search(rb"(?:\A|\n)\r?\n", mime)
    return _has_lone_cr(mime[blank.end() :] if blank else b"")


def test_dkimpy_hashes_a_lone_cr_that_the_wire_turns_into_a_crlf(
    keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """The measurement behind signing what goes on the wire (of dkimpy and aiosmtplib, not of the
    product). dkimpy keeps a lone CR in the body it hashes; aiosmtplib makes it a CRLF on the wire;
    so ``dkim.sign`` of the stored bytes (a) verifies on the bytes as stored and (b) does NOT verify
    on the bytes the far end receives. That is what the relay's signature did, for every size of
    message, before the signers were made to sign the body as the wire carries it."""
    for name in ("a lone CR in the body", "a lone CR at the very end", "a CRCRLF"):
        plain = _dkimpys_own(_corpus()[name], keys["default"][0])
        assert dkim.verify(plain, dnsfunc=_dns(keys)), f"{name}: (a) the stored bytes"
        received = _unstuff(_transform(plain))
        assert not dkim.verify(received, dnsfunc=_dns(keys)), f"{name}: (b) as received"


@pytest.mark.parametrize("signer_name", ["single key", "per-domain"])
@pytest.mark.parametrize("name", [n for n in _signing_corpus() if not _in_header(n)])
def test_a_message_under_a_megabyte_is_signed_as_the_far_end_receives_it(
    name: str, signer_name: str, keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """The whole-message signer (what a message under 1 MiB, and any message handed to a test's
    own sender, goes through) signs the body as DATA will carry it, as the streamed one does: the
    message that leaves is the one stored, and after aiosmtplib has made its lone CRs CRLFs, which
    is what the far end receives, the signature verifies. (A lone CR in the body, at its end, as a
    line end: the signature of the stored bytes did not verify.)"""
    mime = _signing_corpus()[name]
    signed = _signers(keys)[signer_name](mime)
    assert signed.endswith(mime), "the message goes out as it is stored"
    assert dkim.verify(_unstuff(_transform(signed)), dnsfunc=_dns(keys))


@pytest.mark.parametrize("name", list(_signing_corpus()))
def test_the_whole_message_signature_is_dkimpys_own_unless_the_body_has_a_lone_cr(
    name: str, keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """For every message but one with a lone CR in its body, the whole-message signer's output is
    byte for byte what ``dkim.sign`` of the stored bytes gave (a CRLF message, a bare-LF one, 8-bit
    headers, a header block that ends the message, ...; a lone CR in the HEADER block as well: it
    is signed as stored, as it always was). A lone CR in the body is signed as the wire has it."""
    mime = _signing_corpus()[name]
    pem = keys["default"][0]
    got = make_dkim_signer("example.com", "sel", pem)(mime)
    if _lone_cr_in_body(mime) and not _in_header(name):
        assert got != _dkimpys_own(mime, pem)
        assert got == _dkimpys_front(_wire_view(mime), pem) + mime
    else:
        assert got == _dkimpys_own(mime, pem)


async def test_a_small_message_with_a_lone_cr_goes_out_signed_as_the_wire_carries_it(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the relay and the product's own sender: a message of a few hundred bytes with a lone
    CR in its body (so by the whole-message path, never streamed) reaches the far end with a
    signature that verifies."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _corpus()["a lone CR in the body"]
    _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert streamed == []
    assert dkim.verify(_unstuff(sink.got[0].data or b""), dnsfunc=_dns(keys))


def test_a_lone_cr_in_the_header_block_is_signed_as_stored_on_both_paths(
    keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """A header with a lone CR is another message on the wire, whatever is signed: the stored bytes
    are signed as they always were, by the whole-message signer, and the stream hands the message
    to it (it is not streamed)."""
    pem = keys["default"][0]
    for name in (
        "a lone CR in a header value (today's path)",
        "lone CRs for every line ending (today's path)",
    ):
        mime = _corpus()[name]
        assert make_dkim_signer("example.com", "sel", pem)(mime) == _dkimpys_own(mime, pem)
        assert _stream().WireStream.read(MemorySource(mime).pieces(64)) is None


def test_a_header_block_over_the_limit_is_not_streamed() -> None:
    """The stream reads the header block until its blank line, up to a limit (the product's own
    ``DEFAULT_MAX_HEADER_BYTES``); a block that does not end by then, or ends later, leaves the
    message to today's path."""
    from pyexchangeserver.content.headerguard import DEFAULT_MAX_HEADER_BYTES

    read = _stream().WireStream.read
    padding = b"X-Pad: " + b"p" * 200 + b"\r\n"
    fits = _HEADERS + padding * 800 + b"\r\nbody\r\n"
    long = _HEADERS + padding * 1400 + b"\r\nbody\r\n"
    assert len(fits) < DEFAULT_MAX_HEADER_BYTES < len(long)
    assert read(MemorySource(fits).pieces(4096)) is not None
    assert read(MemorySource(long).pieces(4096)) is None
    no_blank_line = _HEADERS + padding * 1400
    assert read(MemorySource(no_blank_line).pieces(4096)) is None


def test_the_signer_reads_the_header_block_only_for_its_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``dkim_header_list`` and ``dkim_from_domains`` each parsed the whole message (a list of
    every line of it); they hand dkimpy the header block, to its blank line, and no more."""
    big = _photo_message(2 * MiB)
    block = big[: big.index(b"\r\n\r\n") + 4]
    seen: list[int] = []
    real = dkim.rfc822_parse

    def spy(message: bytes) -> Any:
        seen.append(len(message))
        return real(message)

    monkeypatch.setattr(dkim, "rfc822_parse", spy)
    assert dkim_header_list(big) == dkim_header_list(block)
    assert dkim_from_domains(big) == ["example.com"]
    assert seen and max(seen) <= len(block), (
        f"parsed {max(seen)} bytes for a {len(block)}-byte block"
    )


@pytest.mark.parametrize("name", list(_signing_corpus()))
def test_the_header_lists_are_what_the_whole_message_gave(name: str) -> None:
    """Cutting the message at its header block changes no answer (nor what a malformed block
    raises), for every shape of message."""
    mime = _signing_corpus()[name]
    headers, _body = dkim.rfc822_parse(mime)
    signed = [h.lower() for h, _v in headers if h.lower() in outbound_module.DKIM_SIGNED_HEADERS]
    assert dkim_header_list(mime) == [*signed, b"from"]
    values = [v.decode("utf-8", "replace") for h, v in headers if h.lower() == b"from"]
    from email.utils import getaddresses

    wanted: list[str] = []
    for _display, address in getaddresses(values):
        domain = address.rpartition("@")[2].strip().lower().rstrip(".")
        if "@" in address and domain and domain not in wanted:
            wanted.append(domain)
    assert dkim_from_domains(mime) == wanted[: outbound_module.MAX_DKIM_FROM_DOMAINS]
    bad = b"no colon here\r\nSubject: s\r\n\r\nbody\r\n"
    with pytest.raises(dkim.MessageFormatError):
        dkim_header_list(bad)
    assert dkim_from_domains(bad) == []


# --------------------------------------------------------------------------- #
# 3. The stored message, read in pieces
# --------------------------------------------------------------------------- #


def _all_pieces(source: Any) -> list[bytes]:
    return list(source.pieces())


@FORMS
async def test_the_pieces_of_a_stored_message_are_its_bytes(world: World, form: str) -> None:
    """A row of the previous release is read in pieces of 256 KiB, as it always was. A row in the
    blob store's form is its header block as the first piece and the pieces of its body, of
    ``RELAY_PIECE_BYTES`` (512 KiB: a blob handle opened for each piece walks the blob from its
    start, so the cost of a read grows with the square of the pieces, and a larger piece is cheaper;
    the relay's memory grows by about two pieces, and the tests ask for an eighth of a message)."""
    mime = _photo_message(2_600_000)
    row_id = _queue(world.factory, [REMOTE], mime, form=form)
    for read in (True, False):
        source = _source(world, row_id, read=read)
        pieces = await asyncio.to_thread(_all_pieces, source)
        assert b"".join(pieces) == mime
        if form == "legacy":
            assert isinstance(source, _stream().BlobSource)
            assert [len(p) for p in pieces[:-1]] == [256 * 1024] * (len(pieces) - 1)
            assert 0 < len(pieces[-1]) <= 256 * 1024
        else:
            piece = _stream().RELAY_PIECE_BYTES
            assert isinstance(source, _stream().StoredSource)
            assert pieces[0] == mime[: mime.index(b"\r\n\r\n") + 4], "the header block, first"
            assert [len(p) for p in pieces[1:-1]] == [piece] * (len(pieces) - 2)
            assert 0 < len(pieces[-1]) <= piece and len(pieces) > 3
        assert b"".join(source.pieces(1000)) == mime


@FORMS
def test_no_read_snapshot_is_held_between_two_pieces(world: World, form: str) -> None:
    """A message is sent as slowly as the far end takes it. Between two pieces the stream holds
    a connection but no read transaction, so a checkpoint is never kept from finishing (a snapshot
    held through a slow send would stop every checkpoint, Litestream's included)."""
    mime = _photo_message(2_600_000)
    row_id = _queue(world.factory, [REMOTE], mime, form=form)
    pieces = _source(world, row_id).pieces()
    # (the header block of a row in the new form is a piece of the row's own: no connection yet)
    first = b"".join(next(pieces) for _ in range(1 if form == "legacy" else 2))  # parked
    _queue(world.factory, [OTHER], b"x" * 10_000)  # a writer commits meanwhile
    raw = world.engine.raw_connection()
    try:
        connection = raw.driver_connection
        assert connection is not None
        busy, _log, _checkpointed = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        raw.close()
    assert busy == 0, "a checkpoint could not finish while the stream was between two pieces"
    assert first + b"".join(pieces) == mime


@FORMS
def test_a_stored_message_that_goes_while_it_is_read_is_an_error(world: World, form: str) -> None:
    """A message of the previous release goes with its row. A body in the blob store outlives its
    row (the delete only counts it as garbage), so it goes when the reclaim has deleted it."""
    mime = _photo_message(2_600_000)
    row_id = _queue(world.factory, [REMOTE], mime, form=form)
    pieces = _source(world, row_id).pieces()
    for _ in range(1 if form == "legacy" else 2):  # (a new row's header block is not a read)
        next(pieces)
    with session_scope(world.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        session.delete(row)
    if form == "new":
        assert blobstore.reclaim(world.factory).blobs >= 1
    with pytest.raises(Exception, match="rowid|changed|gone"):
        list(pieces)


def test_the_body_of_a_deleted_row_is_read_to_the_end_until_it_is_reclaimed(world: World) -> None:
    """The other half of the above: the relay that is sending a message whose row an administrator
    has just emptied (``empty-mailbox``) finishes sending the bytes it began, which are still in the
    store; the reclaim that follows is what takes them away."""
    mime = _photo_message(2_600_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    pieces = _source(world, row_id).pieces()
    first = [next(pieces), next(pieces)]
    with session_scope(world.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        session.delete(row)
    assert b"".join([*first, *pieces]) == mime
    assert blobstore.reclaim(world.factory).blobs >= 1


@FORMS
def test_the_head_of_a_stored_message_is_what_a_report_returns_of_it(
    world: World, form: str
) -> None:
    """``head()`` is the message up to and including its first blank line (CRLF CRLF or LF LF,
    whichever comes first), so that the report built from it is the one the whole message gives."""
    from pyexchangeserver.content.mime import header_section

    mime = _photo_message(900 * 1024)
    source = _source(world, _queue(world.factory, [REMOTE], mime, form=form))
    head = source.head()
    assert head is not None and head == mime[: mime.index(b"\r\n\r\n") + 4]
    block, sep, _rest = header_block(mime)
    assert head == block + sep
    assert header_section(head) == header_section(mime)
    plain = b"From: a@example.com\nSubject: x\n\n" + b"y" * 400_000  # bare LF
    lf = _source(world, _queue(world.factory, [REMOTE], plain, form=form))
    assert lf.head() == b"From: a@example.com\nSubject: x\n\n"
    blank_later = b"From: a@example.com\r\n" + b"X-Pad: " + b"p" * 300_000 + b"\r\n\r\nbody"
    long = _source(world, _queue(world.factory, [REMOTE], blank_later, form=form))
    assert long.head() is None, "a header block over the limit has no head: today's path"


# --------------------------------------------------------------------------- #
# 4. The relay reads one message at a time, and a large one in pieces
# --------------------------------------------------------------------------- #


def _spy_on_streaming(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Count the messages the product's senders write by the chunked writer."""
    sent: list[Any] = []
    real = outbound_module.send_streamed  # (absent before the change: the test fails here)

    async def spy(client: Any, sender: str, recipients: Any, message: Any) -> Any:
        sent.append(message)
        return await real(client, sender, recipients, message)

    monkeypatch.setattr(outbound_module, "send_streamed", spy)
    return sent


@FORMS
def test_load_due_loads_no_blob(world: World, form: str) -> None:
    """The batch is up to twenty rows, and each row's message was read into it (a second SELECT
    for each, 1 MiB of SQLite's memory and 1 MiB of Python's each, held for the whole pass). Now
    the SELECT asks only for the message's length: ``mime_len`` of a row in the blob store's form
    (the length of its old column for one of the previous release's), and no header block, no body
    and no old column's bytes."""
    mimes = [_photo_message(3 * MiB, seed=i) for i in range(3)]
    for mime in mimes:
        _queue(world.factory, [REMOTE], mime, form=form)
    statements: list[str] = []
    for engine in (world.engine, world.read_engine):
        event.listen(
            engine, "before_cursor_execute", lambda _c, _cur, stmt, *_rest: statements.append(stmt)
        )

    due = _relay(world, accept)._load_due()

    mentions = [s for s in statements if "mime_blob" in s]
    assert all(
        "mime_blob" not in re.sub(r"length\(outbound_message\.mime_blob\)", "", s, flags=re.I)
        for s in mentions
    ), f"the message itself was selected: {mentions}"
    assert not [s for s in statements if "mime_head" in s or "blob_data" in s], statements
    assert [message.size for message in due] == [len(mime) for mime in mimes]


@linux_only
def test_load_due_holds_no_message_in_memory(world: World) -> None:
    """Counting nine megabytes of queued mail takes a fraction of one of memory, Python's and
    SQLite's together."""
    mimes = [_photo_message(3 * MiB, seed=i) for i in range(3)]
    for mime in mimes:
        _queue(world.factory, [REMOTE], mime)

    with measured() as peak:
        _relay(world, accept)._load_due()

    queued = sum(len(mime) for mime in mimes)
    assert peak.total < MiB, f"{peak.total} bytes held while {queued} bytes were counted"


def test_the_batch_is_what_it_was_without_the_messages(world: World) -> None:
    """Which rows are due, in what order, with what pending, mailbox and attempts: unchanged."""
    pending = json.dumps({REMOTE: {"state": "sent", "code": 250, "diag": None}})
    first = _queue(world.factory, [REMOTE], b"one")
    _queue(world.factory, [REMOTE], b"done", state=OutboundState.SENT)
    both = _queue(world.factory, [REMOTE, OTHER], b"two", recipient_status=pending)
    relayed = _queue(world.factory, [REMOTE], b"three", owner=None)

    for read in (True, False):
        due = _relay(world, accept, read=read)._load_due()
        assert [(m.id, m.pending, m.size) for m in due] == [
            (first, [REMOTE], 3),
            (both, [OTHER], 3),
            (relayed, [REMOTE], 5),
        ]
        assert [m.mailbox_id is None for m in due] == [False, False, True]


async def test_a_custom_sender_and_signer_still_get_bytes_for_a_large_message(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The streaming path is for the product's own signer and sender. A test's own function, which
    takes the whole message as bytes, is handed the whole message as bytes at any size: the batch
    is read one message at a time, not streamed."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_300_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    got: list[Any] = []

    async def record(
        frm: str, recipients: list[str], payload: bytes
    ) -> dict[str, RecipientOutcome]:
        got.append((frm, recipients, payload))
        return await accept(frm, recipients, payload)

    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    assert await _relay(world, record, signer).process_once() == 1  # custom sender, product signer

    ((frm, recipients, payload),) = got
    assert (frm, recipients) == (ALICE, [REMOTE])
    assert type(payload) is bytes and payload.startswith(b"DKIM-Signature:")
    assert payload.endswith(mime)
    assert streamed == []

    async with RawSink(keep=False) as sink:  # custom signer, product sender
        row_two = _queue(world.factory, [REMOTE], mime)

        def own_signer(data: bytes) -> bytes:
            return b"X-Signed: by the test\r\n" + data

        assert await _relay(world, _smarthost(sink), own_signer).process_once() == 1
    assert (
        sink.got[0].sha256
        == hashlib.sha256(_transform(b"X-Signed: by the test\r\n" + mime)).hexdigest()
    )
    assert streamed == []
    assert _row(world.factory, row_id).blob_length == 0 == _row(world.factory, row_two).blob_length


def test_the_streaming_size_is_the_large_send_size() -> None:
    """The relay streams from the size at which a send takes a large-send slot (it cannot import
    ``submission``, which imports it)."""
    assert outbound_module.STREAM_BYTES == submission_module.LARGE_SEND_BYTES == MiB


def _exact_message(size: int) -> bytes:
    """A message of exactly ``size`` bytes: headers, a blank line, one long line."""
    return _HEADERS + b"\r\n" + b"a" * (size - len(_HEADERS) - 2)


@pytest.mark.parametrize("size", [MiB - 1, MiB])
async def test_a_message_of_a_megabyte_or_more_is_streamed_and_less_is_not(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    streamed = _spy_on_streaming(monkeypatch)
    mime = _exact_message(size)
    assert len(mime) == size
    _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink() as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert len(streamed) == (1 if size >= MiB else 0)
    assert len(sink.got) == 1


async def test_the_direct_mx_sender_streams_a_conversation_for_each_domain(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One conversation per recipient domain, each reading the stored message afresh; the timeout
    the sender was built with is the one the writer keeps."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE, OTHER], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(keep=True) as sink:
        sender = direct_mx_sender(
            helo_name="relay.test", port=sink.port, timeout=7.0, resolve=lambda _d: ["127.0.0.1"]
        )
        assert await _relay(world, sender, signer).process_once() == 1
    assert len(streamed) == 2 and len(sink.got) == 2
    assert [g.rcpts for g in sink.got] == [[REMOTE], [OTHER]]
    assert sink.got[0].sha256 == sink.got[1].sha256
    assert all(dkim.verify(_unstuff(g.data or b""), dnsfunc=_dns(keys)) for g in sink.got)
    assert _row(world.factory, row_id).blob_length == 0


async def test_a_big_message_is_streamed_without_a_read_factory_too(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most tests build a relay with the one factory; its engine serves the pieces."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer, read=False).process_once() == 1
    assert len(streamed) == 1
    assert dkim.verify(_unstuff(sink.got[0].data or b""), dnsfunc=_dns(keys))
    assert _row(world.factory, row_id).blob_length == 0


async def test_a_relayed_bounce_is_streamed_unsigned(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message the SRS branch relays for a third party goes out as it came, whatever its size
    and the signer."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_200_000)
    _queue(world.factory, [REMOTE], mime, owner=None)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink() as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert len(streamed) == 1 and streamed[0].signature == b""
    assert sink.got[0].sha256 == hashlib.sha256(_transform(mime)).hexdigest()
    assert sink.got[0].mail.startswith("MAIL FROM:<>")


async def test_a_header_block_over_the_limit_goes_by_today_s_path(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    streamed = _spy_on_streaming(monkeypatch)
    padding = b"X-Pad: " + b"p" * 200 + b"\r\n"
    mime = _photo_message(1_200_000)
    mime = mime.replace(b"MIME-Version: 1.0\r\n", b"MIME-Version: 1.0\r\n" + padding * 1400, 1)
    _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert streamed == []
    assert dkim.verify(_unstuff(sink.got[0].data or b""), dnsfunc=_dns(keys))


async def test_a_message_that_cannot_be_signed_is_that_messages_verdict_when_big_too(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """dkimpy refuses a header block that has a line which is no header: the row FAILS on its one
    attempt (never sent unsigned) and is bounced, as a small message is."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = b"this line is no header\r\n" + _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink() as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 0
    assert sink.got == [] and streamed == []
    row = _row(world.factory, row_id)
    assert (row.state, row.attempts) == (OutboundState.FAILED, 1)
    assert len(_inbox(world.factory)) == 1, "the sender was not told"


# ---- what each pass holds -------------------------------------------------------------------


@linux_only
@pytest.mark.parametrize(
    ("count", "size", "tls"),
    [(1, 8 * MiB, False), (3, 6 * MiB, False), (1, 8 * MiB, True)],
    ids=["one of 8 MiB", "three of 6 MiB", "one of 8 MiB over STARTTLS"],
)
async def test_the_relay_holds_a_fraction_of_a_message(
    world: World,
    keys: dict[str, tuple[bytes, bytes]],
    tls_pair: tuple[ssl.SSLContext, ssl.SSLContext],
    frozen_clock: None,
    count: int,
    size: int,
    tls: bool,
) -> None:
    """One message of 8 MiB peaked at about seven times its size in the relay (the signer's parses,
    aiosmtplib's copies, the stored copy twice), and three due messages were held together for the
    whole pass. Now a pass holds pieces: Python's peak and SQLite's high-water together stay under
    half of one message, which is what makes two of the largest sends and the relay fit beside
    each other. The sink got what the whole-message path would have sent."""
    mimes = [_photo_message(size, seed=n, subject=f"photos {n}") for n in range(count)]
    for mime in mimes:
        _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    server_ctx, client_ctx = tls_pair
    async with RawSink(tls=server_ctx if tls else None) as sink:
        relay = _relay(world, _smarthost(sink, client_tls=client_ctx if tls else None), signer)
        with measured() as peak:
            assert await relay.process_once() == count
    assert peak.total < size / 2, (
        f"peak {peak.total / size:.2f} x the message (Python {peak.python / size:.2f}, "
        f"SQLite {peak.sqlite / size:.2f})"
    )
    assert [g.sha256 for g in sink.got] == [
        hashlib.sha256(_transform(signer(mime))).hexdigest() for mime in mimes
    ]


@linux_only
async def test_a_slow_far_end_holds_the_message_back_in_the_database_not_in_memory(
    world: World, keys: dict[str, tuple[bytes, bytes]]
) -> None:
    """The far end stops taking data for a second and a half in the middle of a 24 MiB message.
    The writer waits after each piece for the transport to take it, so the pieces do not pile up
    in the transport's buffer: Python's peak is that of a fast far end, a few hundred KiB, not a
    message."""
    size = 24 * MiB
    mime = _photo_message(size)
    row_id = _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(pause=(2 * MiB, 1.5)) as sink:
        relay = _relay(world, _smarthost(sink), signer)
        with measured() as peak:
            assert await relay.process_once() == 1
    assert peak.total < size / 8, f"{peak.total / size:.3f} x the message"
    assert sink.got[0].length > size
    assert _row(world.factory, row_id).blob_length == 0


# ---- the same bytes -------------------------------------------------------------------------


def _text_message(lf: bool, *, periods: bool) -> bytes:
    """About 1.2 MiB of text lines (some start with a period), LF or CRLF."""
    rng = random.Random(5)
    lines = [
        (b"." if periods and rng.random() < 0.3 else b"") + rng.randbytes(40).hex().encode()
        for _ in range(15_000)
    ]
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {REMOTE}\r\nSubject: text\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <t@example.com>\r\n\r\n"
    ).encode()
    text = head + b"\r\n".join(lines) + b"\r\n"
    return text.replace(b"\r\n", b"\n") if lf else text


def _noisy_message() -> bytes:
    """About 1.2 MiB of lines ended every way there is (CRLF, LF, a lone CR, a doubled CR), some
    starting with a period: what no producer should write and a relay must still carry."""
    rng = random.Random(9)
    ends = [b"\r\n", b"\n", b"\r", b"\r\r\n", b"\n\r"]
    body = b"".join(
        (b"." if rng.random() < 0.2 else b"") + rng.randbytes(25).hex().encode() + rng.choice(ends)
        for _ in range(24_000)
    )
    return _HEADERS + b"\r\n" + body


@pytest.mark.parametrize("tls", [False, True], ids=["plain", "STARTTLS"])
@pytest.mark.parametrize(
    ("kind", "signed"),
    [
        ("photos", True),
        ("text, LF endings, periods", True),
        ("text, CRLF endings, periods", True),
        ("lines ended every way", False),
    ],
)
async def test_the_far_end_gets_the_bytes_the_old_path_sends(
    world: World,
    keys: dict[str, tuple[bytes, bytes]],
    tls_pair: tuple[ssl.SSLContext, ssl.SSLContext],
    frozen_clock: None,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    signed: bool,
    tls: bool,
) -> None:
    """The SHA-256 of what the far end receives, DATA and closing line included, and the commands
    that came before it (MAIL with the size aiosmtplib would give it), are the same from the
    relay's streaming path as from aiosmtplib's ``sendmail`` of the whole signed message, plain
    and over STARTTLS. (A message with lone CRs is not signed: its signature would differ by
    design, see the test of the lone CR.)"""
    streamed = _spy_on_streaming(monkeypatch)
    mime = {
        "photos": lambda: _photo_message(1_300_000),
        "text, LF endings, periods": lambda: _text_message(True, periods=True),
        "text, CRLF endings, periods": lambda: _text_message(False, periods=True),
        "lines ended every way": _noisy_message,
    }[kind]()
    assert len(mime) >= MiB
    signer = make_dkim_signer("example.com", "sel", keys["default"][0]) if signed else None
    wire_message = signer(mime) if signer else mime
    server_ctx, client_ctx = tls_pair
    tls_for_sink = server_ctx if tls else None

    async with RawSink(size=10**8, tls=tls_for_sink) as old:
        classic = aiosmtplib.SMTP(
            hostname="127.0.0.1",
            port=old.port,
            local_hostname="relay.test",
            start_tls=tls,
            tls_context=client_ctx if tls else None,
        )
        async with classic:
            await classic.sendmail(ALICE, [REMOTE], wire_message)

    row_id = _queue(world.factory, [REMOTE], mime)
    async with RawSink(size=10**8, tls=tls_for_sink) as new:
        sender = _smarthost(new, client_tls=client_ctx if tls else None)
        assert await _relay(world, sender, signer).process_once() == 1

    assert len(streamed) == 1
    assert (new.got[0].length, new.got[0].sha256) == (old.got[0].length, old.got[0].sha256)
    assert new.got[0].mail == old.got[0].mail and f"size={len(wire_message)}" in new.got[0].mail
    assert new.transcript == old.transcript
    assert _row(world.factory, row_id).blob_length == 0


# ---- the log line ---------------------------------------------------------------------------


async def test_a_streamed_message_logs_the_line_a_whole_one_does(
    world: World,
    keys: dict[str, tuple[bytes, bytes]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_log_attempt`` took the whole payload to read the DKIM-Signature off its front. The line
    of a streamed message is made from the signature alone: the same fields, no content."""
    streamed = _spy_on_streaming(monkeypatch)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    lines: dict[str, str] = {}
    for label, size in (("whole", 60_000), ("streamed", 1_200_000)):
        _queue(world.factory, [REMOTE], _photo_message(size, subject="Top secret subject"))
        caplog.clear()
        async with RawSink() as sink:
            relay = _relay(world, _smarthost(sink), signer)
            with caplog.at_level("INFO", logger="pyexchangeserver"):
                assert await relay.process_once() == 1
        (record,) = [r for r in caplog.records if r.getMessage().startswith("outbound:")]
        lines[label] = re.sub(r" id=\d+| ms=\d+| ip=\S+| mx=\S+", "", record.getMessage())
    assert len(streamed) == 1
    assert lines["whole"] == lines["streamed"]
    assert "dkim=d=example.com/s=sel" in lines["streamed"]
    for private in ("secret", "carol", "alice", "Photos"):
        assert private not in lines["streamed"]


async def test_each_domains_key_signs_its_streamed_message(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The box signs with a key per From domain (``make_domain_dkim_signer``): through the relay and
    the streaming sender, each message leaves signed by its own domain's key and verifies as the far
    end receives it."""
    streamed = _spy_on_streaming(monkeypatch)
    signer = _signers(keys)["per-domain"]
    senders = {
        "example.com": ALICE,
        "a.example": "x@a.example",
        "mail.b.example": "x@mail.b.example",
    }
    for domain, address in senders.items():
        _queue(world.factory, [REMOTE], _photo_message(1_200_000, sender=address, subject=domain))
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 3
    assert len(streamed) == 3
    signed_by = []
    for got in sink.got:
        received = _unstuff(got.data or b"")
        assert dkim.verify(received, dnsfunc=_dns(keys))
        found = re.search(rb"[;\s]d=([^;\s]+)", received[:600])
        assert found is not None
        signed_by.append(found.group(1))
    assert signed_by == [b"example.com", b"a.example", b"b.example"]


# --------------------------------------------------------------------------- #
# 5. The envelope: what sendmail does, the streamed writer does
# --------------------------------------------------------------------------- #


@dataclass
class Run:
    outcome: Any
    transcript: list[str]
    got: list[tuple[str, list[str], int, str]]
    seconds: float = 0.0


def _outcome(result: Any) -> Any:
    if isinstance(result, BaseException):
        if isinstance(result, aiosmtplib.SMTPRecipientsRefused):
            refused = [(e.code, e.message, e.recipient) for e in result.recipients]
            return ("raised", type(result).__name__, refused)
        return ("raised", type(result).__name__, tuple(result.args))
    errors, message = result
    return ("ok", {r: (resp.code, resp.message) for r, resp in errors.items()}, message)


async def _converse(
    path: str,
    message: bytes,
    recipients: list[str],
    sink_args: dict[str, Any],
    *,
    tls: tuple[ssl.SSLContext, ssl.SSLContext] | None = None,
    timeout: float = 10.0,
    signature: bytes = b"",
) -> Run:
    """One conversation with a fresh sink: aiosmtplib's own ``sendmail`` of ``signature + message``
    (``old``), or the streamed writer's of the same bytes (``new``)."""
    began = time.monotonic()
    async with RawSink(tls=tls[0] if tls else None, **sink_args) as sink:
        client = aiosmtplib.SMTP(
            hostname="127.0.0.1",
            port=sink.port,
            local_hostname="relay.test",
            timeout=timeout,
            start_tls=tls is not None,
            tls_context=tls[1] if tls else None,
        )
        result: Any
        try:
            async with client:
                if path == "old":
                    result = await client.sendmail(ALICE, recipients, signature + message)
                else:
                    stream = _stream()
                    streamed = stream.StreamedMessage(signature, MemorySource(message))
                    result = await stream.send_streamed(client, ALICE, recipients, streamed)
        except Exception as exc:  # noqa: BLE001 - the outcome to compare
            result = exc
    return Run(
        _outcome(result),
        sink.transcript,
        [(g.mail, g.rcpts, g.length, g.sha256) for g in sink.got],
        time.monotonic() - began,
    )


_BIG_MESSAGE = _photo_message(1_100_000)

_SCENARIOS: dict[str, dict[str, Any]] = {
    "accepted, SIZE advertised": {"sink": {"size": 10**8}},
    "accepted, no SIZE": {"sink": {}},
    "accepted, a signature in front": {"sink": {"size": 10**8}, "signature": b"X-Sig: 1\r\n"},
    "one of two recipients refused": {
        "sink": {"refuse": {"x@remote.example": "550 5.1.1 no such user"}},
        "rcpts": [REMOTE, "x@remote.example"],
    },
    "one of two recipients deferred": {
        "sink": {"refuse": {OTHER: "451 4.7.1 greylisted"}},
        "rcpts": [REMOTE, OTHER],
    },
    "every recipient refused": {
        "sink": {"refuse": {REMOTE: "550 5.1.1 no such user", OTHER: "554 5.7.1 blocked"}},
        "rcpts": [REMOTE, OTHER],
    },
    "the sender refused": {"sink": {"mail": "550 5.7.1 sender blocked"}},
    "a 4xx in place of the go-ahead": {"sink": {"start": "451 4.3.0 try later"}},
    "a 5xx in place of the go-ahead": {"sink": {"start": "554 5.3.0 no"}},
    "a 4xx after the message": {"sink": {"done": "451 4.7.1 greylisted"}},
    "a 5xx after the message": {"sink": {"done": "554 5.7.1 spam"}},
    "an early 552 in the middle of the message": {"sink": {"early": (200_000, "552 5.3.4 big")}},
    "no answer after the message (a timeout)": {"sink": {"done": None}, "timeout": 0.5},
}


@pytest.mark.parametrize("tls", [False, True], ids=["plain", "STARTTLS"])
@pytest.mark.parametrize("name", list(_SCENARIOS))
async def test_the_streamed_writer_does_what_sendmail_does(
    name: str, tls: bool, tls_pair: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    """The same conversation, twice, against a sink that records every command and the exact DATA:
    aiosmtplib's ``sendmail`` and the streamed writer. What each returns or raises, the commands
    the far end saw (MAIL with the size when SIZE is advertised, one RCPT each, DATA, RSET after a
    refusal, QUIT or not), and the bytes it got, are equal."""
    scenario = _SCENARIOS[name]
    args: dict[str, Any] = {
        "message": _BIG_MESSAGE,
        "recipients": scenario.get("rcpts", [REMOTE]),
        "sink_args": scenario["sink"],
        "tls": tls_pair if tls else None,
        "timeout": scenario.get("timeout", 10.0),
        "signature": scenario.get("signature", b""),
    }
    old = await _converse("old", **args)
    new = await _converse("new", **args)

    assert new.outcome == old.outcome
    assert new.transcript == old.transcript
    assert new.got == old.got
    kind = old.outcome[1] if old.outcome[0] == "raised" else "ok"
    if "SIZE advertised" in name or "signature" in name:
        size = len(args["signature"]) + len(_BIG_MESSAGE)
        assert any(
            c.startswith("MAIL FROM:") and c.endswith(f"size={size}") for c in new.transcript
        )
    if "no SIZE" in name:
        assert not any("size=" in c for c in new.transcript)
    if name == "every recipient refused":
        assert kind == "SMTPRecipientsRefused" and "DATA" not in new.transcript
        assert "RSET" in new.transcript and new.got == []
    if name == "one of two recipients refused":
        assert old.outcome[1] == {"x@remote.example": (550, "5.1.1 no such user")}
        assert len(new.got) == 1 and new.got[0][1] == [REMOTE]
    if "in place of the go-ahead" in name:
        assert kind == "SMTPDataError" and new.got == []
        assert new.transcript[-3:] == ["DATA", "RSET", "QUIT"]
    if name in ("a 4xx after the message", "a 5xx after the message"):
        assert kind == "SMTPDataError" and "RSET" in new.transcript and len(new.got) == 1
    if name == "the sender refused":
        assert kind == "SMTPSenderRefused" and "RSET" in new.transcript
        assert not any(c.startswith("RCPT") for c in new.transcript)
    if "early 552" in name:
        assert old.outcome[:2] == ("raised", "SMTPDataError") and old.outcome[2][0] == 552
    if "timeout" in name:
        assert kind == "SMTPReadTimeoutError"
        assert new.seconds < 5 and old.seconds < 5, (new.seconds, old.seconds)
        assert "RSET" not in new.transcript and "QUIT" not in new.transcript


async def test_a_far_end_that_vanishes_in_the_middle_is_a_disconnect() -> None:
    """As ``sendmail`` finds it: the connection is lost, the exception is aiosmtplib's, and the
    far end never had a complete message."""
    old = await _converse("old", _BIG_MESSAGE, [REMOTE], {"vanish_after": 300_000})
    new = await _converse("new", _BIG_MESSAGE, [REMOTE], {"vanish_after": 300_000})
    assert old.outcome[:2] == new.outcome[:2] == ("raised", "SMTPServerDisconnected")
    assert old.got == new.got == []


async def test_a_peer_that_stops_taking_data_times_out_and_the_connection_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a write buffer the far end does not drain (flow control holds ``_drain_helper``), the
    writer gives up after the client's timeout, as the one-write path did (its wait for the reply
    was that long), and drops the connection: a half-written message must not meet a QUIT."""

    async def stuck(_self: SMTPProtocol) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(SMTPProtocol, "_drain_helper", stuck)
    stream = _stream()
    began = time.monotonic()
    async with RawSink() as sink:
        client = aiosmtplib.SMTP(
            hostname="127.0.0.1", port=sink.port, local_hostname="relay.test", timeout=0.5
        )
        async with client:
            streamed = stream.StreamedMessage(b"", MemorySource(b"x" * 600_000))
            with pytest.raises(aiosmtplib.SMTPTimeoutError):
                await stream.send_streamed(client, ALICE, [REMOTE], streamed)
            assert not client.is_connected
    assert time.monotonic() - began < 5
    assert sink.got == [] and "QUIT" not in sink.transcript


async def test_a_message_that_cannot_be_read_to_the_end_leaves_no_message_at_the_far_end() -> None:
    """The stored message is read after DATA has begun. A read that fails in the middle closes
    the connection (the far end drops an unfinished message) instead of ending it with a
    terminator, and the error is the caller's."""

    class Breaking(MemorySource):
        def pieces(self, size: int = 256 * 1024) -> Iterator[bytes]:
            for n, piece in enumerate(super().pieces(100_000)):
                if n == 2:
                    raise sqlite3.OperationalError("disk I/O error")
                yield piece

    stream = _stream()
    async with RawSink() as sink:
        client = aiosmtplib.SMTP(
            hostname="127.0.0.1", port=sink.port, local_hostname="relay.test", timeout=5
        )
        async with client:
            streamed = stream.StreamedMessage(b"", Breaking(b"y" * 500_000))
            with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
                await stream.send_streamed(client, ALICE, [REMOTE], streamed)
            assert not client.is_connected
        await asyncio.sleep(0.05)
    assert sink.got == [] and "QUIT" not in sink.transcript


async def test_the_pieces_are_read_off_the_event_loop() -> None:
    """Reading a piece (a blob read, the line-ending pass) is blocking work: it runs on a worker
    thread, so the listeners that share the loop keep answering while a big message goes out."""
    import threading

    threads: set[int] = set()

    class Watching(MemorySource):
        def pieces(self, size: int = 256 * 1024) -> Iterator[bytes]:
            for piece in super().pieces(50_000):
                threads.add(threading.get_ident())
                yield piece

    stream = _stream()
    async with RawSink() as sink:
        client = aiosmtplib.SMTP(hostname="127.0.0.1", port=sink.port, timeout=5)
        async with client:
            streamed = stream.StreamedMessage(b"", Watching(b"z" * 300_000))
            await stream.send_streamed(client, ALICE, [REMOTE], streamed)
    assert threads and threading.get_ident() not in threads
    assert len(sink.got) == 1


class Counting:
    """A message of ``count`` pieces of ``size`` bytes (the first has ``head`` in front of it) that
    keeps each piece it hands out, to ask at the start of the next read who else has it.

    ``stray`` is what it found: ``(piece, holders)`` for a piece held by something besides this
    list at the moment the next one is read. The memory of a pass is the pieces alive at once, and
    this is what says how many that is: a piece the reader has used but still holds, or that a
    finished future still has as its result, is alive beside the one being read."""

    def __init__(self, count: int, size: int, head: bytes = b"") -> None:
        self.count, self.size, self.head = count, size, head
        self.made: list[bytes] = []
        self.stray: list[tuple[int, int]] = []

    @property
    def length(self) -> int:
        return len(self.head) + self.count * self.size

    @staticmethod
    def _holders(made: list[bytes], index: int) -> int:
        """References to ``made[index]`` besides the list's (and this very expression's)."""
        return sys.getrefcount(made[index]) - 2

    def pieces(self, size: int = 0) -> Iterator[bytes]:
        for n in range(self.count):
            for index in range(len(self.made)):
                if holders := self._holders(self.made, index):
                    self.stray.append((index, holders))
            piece = (self.head if n == 0 else b"") + bytes([65 + n]) * self.size  # a fresh object
            self.made.append(piece)
            yield piece
            del piece


def test_the_counting_source_sees_a_piece_that_someone_still_holds() -> None:
    """The instrument of the two tests below: a consumer that keeps the last piece is seen."""
    source = Counting(4, 1000)
    kept = []
    for piece in source.pieces():
        kept.append(piece)
    assert len(source.stray) == 3 + 2 + 1  # at each read, every piece before it
    source = Counting(4, 1000)
    for piece in source.pieces():
        del piece
    assert source.stray == []


async def test_the_writer_holds_no_piece_while_it_reads_the_next() -> None:
    """The writer reads a piece, writes it, waits for the transport, and only then reads the next:
    nothing it has used is alive then, neither in its own variables, nor in the generator that made
    the wire bytes, nor in the finished future of the thread that read it (``asyncio.to_thread``
    keeps its result until the future is collected: a third piece of 512 KiB beside the one being
    written and the one being read, in about one pass of four, until the piece was handed over
    in a list instead). A pass holds one piece, and a piece of 512 KiB is a fifth of what the
    three-message test below has to spare."""
    stream = _stream()
    source = Counting(10, 200_000)
    async with RawSink() as sink:
        client = aiosmtplib.SMTP(hostname="127.0.0.1", port=sink.port, timeout=5)
        async with client:
            await stream.send_streamed(client, ALICE, [REMOTE], stream.StreamedMessage(b"", source))
    assert len(sink.got) == 1 and len(source.made) == 10
    assert source.stray == []


def test_the_signer_holds_no_piece_while_it_reads_the_next(
    keys: dict[str, tuple[bytes, bytes]],
) -> None:
    """The same for the pass that hashes the body for the signature."""
    stream_module = _stream()
    head = _HEADERS + b"\r\n"
    source = Counting(10, 200_000, head=head)
    signer: Any = make_dkim_signer("example.com", "sel", keys["default"][0])
    stream = stream_module.WireStream.read(source.pieces())
    assert stream is not None
    try:
        assert signer.sign_stream(stream)
    finally:
        stream.close()
    assert len(source.made) == 10
    assert source.stray == []


# --------------------------------------------------------------------------- #
# 6. The stored copy is let go of at the final settle
# --------------------------------------------------------------------------- #


def _updates(engine: Engine) -> list[str]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().upper().startswith("UPDATE OUTBOUND_MESSAGE"):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen


@pytest.fixture
def frozen_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report with nothing in it that is not made of the original and the failure: the clock,
    the Message-ID and the MIME boundary (random), so that two reports can be equal."""
    now = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(dsn_module, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(dsn_module, "make_msgid", lambda domain=None, **_kw: f"<report@{domain}>")
    monkeypatch.setattr(
        Generator, "_make_boundary", classmethod(lambda cls, text=None: "=" * 15 + "REPORT==")
    )


async def test_the_final_settle_lets_go_of_the_copy_in_the_one_update(world: World) -> None:
    """Every recipient settled: the UPDATE that makes the row SENT is the one that sets the stored
    copy to nothing (a second UPDATE would be a second rewrite of the row, and the first one,
    without it, rewrote the whole message: 5.4 s of the write lock for 61 MiB under contention)."""
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    updates = _updates(world.engine)

    assert await _relay(world, accept).process_once() == 1

    # ("the stored copy" is the header block, the reference to the body and the length,
    # and the old column's empty value: all four are set in this one UPDATE)
    assert len(updates) == 1, updates
    assert all(column in updates[0] for column in ("mime_head", "body_id", "mime_len", "mime_blob"))
    row = _row(world.factory, row_id)
    assert (row.state, row.attempts, row.blob_length) == (OutboundState.SENT, 1, 0)


@linux_only
def test_the_final_settle_does_not_rewrite_the_message_inside_sqlite(world: World) -> None:
    """SQLite rebuilt the whole row to change a column of it: a blob read and a new record, twice
    the message in its memory. The final settle changes the blob itself to nothing, which costs
    none of that."""
    size = 8 * MiB
    row_id = _queue(world.factory, [REMOTE], _photo_message(size))
    relay = _relay(world, accept)
    ok = {REMOTE: RecipientOutcome(Disposition.ACCEPTED, 250)}

    with measured() as peak:
        result = relay._settle(row_id, ok)

    assert result.fully_sent
    assert peak.sqlite < size / 8, f"SQLite held {peak.sqlite / size:.2f} x the message"
    assert _row(world.factory, row_id).blob_length == 0


async def test_an_interim_settle_keeps_the_copy_and_the_last_lets_go_of_it(world: World) -> None:
    """One recipient accepted and one deferred: the row stays QUEUED with its message, and its
    UPDATE leaves the message alone; the pass that finishes it lets the copy go."""
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE, OTHER], mime)
    updates = _updates(world.engine)
    sent_to: list[list[str]] = []

    async def split(frm: str, recipients: list[str], payload: bytes) -> dict[str, RecipientOutcome]:
        sent_to.append(list(recipients))
        first = len(sent_to) == 1
        return {
            r: RecipientOutcome(Disposition.TRANSIENT, 451, "451 4.7.1 later")
            if first and r == OTHER
            else RecipientOutcome(Disposition.ACCEPTED, 250)
            for r in recipients
        }

    relay = _relay(world, split)
    assert await relay.process_once() == 0
    row = _row(world.factory, row_id)
    assert (row.state, row.blob_length) == (OutboundState.QUEUED, len(mime))
    assert row.status[REMOTE]["state"] == "sent" and row.status[OTHER]["state"] == "pending"
    assert len(updates) == 1, updates
    assert not any(
        column in updates[0] for column in ("mime_head", "body_id", "mime_len", "mime_blob")
    ), updates

    with session_scope(world.factory) as session:  # the retry is due
        queued = session.get(OutboundMessage, row_id)
        assert queued is not None
        queued.next_attempt_at = datetime.now(UTC)
    before_second_pass = len(updates)  # (the test's own UPDATE is already counted)
    assert await relay.process_once() == 1
    assert sent_to == [[REMOTE, OTHER], [OTHER]]
    row = _row(world.factory, row_id)
    assert (row.state, row.blob_length) == (OutboundState.SENT, 0)
    second_pass = updates[before_second_pass:]
    assert len(second_pass) == 1, updates
    assert all(c in second_pass[0] for c in ("mime_head", "body_id", "mime_len", "mime_blob"))


async def test_a_deferred_message_is_sent_again_whole(
    world: World, keys: dict[str, tuple[bytes, bytes]], frozen_clock: None
) -> None:
    """A retry reads the copy the interim settle kept: the second attempt of a large message gets
    to the far end byte for byte as the first would have."""
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(done="451 4.7.1 greylisted") as first:
        assert await _relay(world, _smarthost(first), signer).process_once() == 0
    assert _row(world.factory, row_id).blob_length == len(mime)
    with session_scope(world.factory) as session:
        queued = session.get(OutboundMessage, row_id)
        assert queued is not None
        queued.next_attempt_at = datetime.now(UTC)
    async with RawSink() as second:
        assert await _relay(world, _smarthost(second), signer).process_once() == 1
    assert second.got[0].sha256 == first.got[0].sha256
    assert _row(world.factory, row_id).blob_length == 0


@pytest.mark.parametrize(
    "case", ["a small message", "a large message, a custom sender", "a large message, streamed"]
)
async def test_a_bounce_is_the_report_of_the_original_though_the_copy_is_let_go(
    world: World, frozen_report: None, case: str
) -> None:
    """The row is FAILED and its copy is gone by the time the report is delivered, yet the report
    is the one built from the original (its headers attached, its subject quoted): the relay read
    the header block before it sent, and the report is built from that."""
    mime = _photo_message(60_000 if case == "a small message" else 1_300_000, subject="Q3 numbers")
    row_id = _queue(world.factory, [REMOTE], mime)
    if case == "a large message, streamed":
        async with RawSink(refuse={REMOTE: "550 5.1.1 no such user"}) as sink:
            assert await _relay(world, _smarthost(sink)).process_once() == 0
        assert sink.got == [] and any(c.startswith("RCPT") for c in sink.transcript)
    else:
        assert await _relay(world, refuse).process_once() == 0

    row = _row(world.factory, row_id)
    assert (row.state, row.blob_length) == (OutboundState.FAILED, 0)
    with session_scope(world.factory) as session:
        stored = session.get(OutboundMessage, row_id)
        assert stored is not None
        created = stored.created_at
    (report,) = _inbox(world.factory)
    expected = build_dsn(
        mime,
        sender=ALICE,
        failed=[(REMOTE, "550 5.1.1 no such user")],
        arrival=created,
    )
    assert report == expected
    assert b"Subject: Q3 numbers" in report and b"Content-Type: multipart/mixed" in report


@FORMS
@pytest.mark.parametrize("case", list(_bounce_corpus()))
def test_a_bounce_built_from_the_head_is_byte_for_byte_the_one_built_from_the_message(
    world: World, frozen_report: None, case: str, form: str
) -> None:
    """A streamed message's report is built from the source's ``head()`` (the message through its
    first blank line), not from the whole stored message. For each original of the bounce corpus,
    stored as a row, the report built from its head is, byte for byte, the report built from the
    whole message and the one the whole-message reference gives (the whole message parsed): plain,
    multipart, 8-bit headers, RFC 2047 words, bare LF, lone CRs, headers only, a CRLF header block
    closed by a bare LF, folded headers, no Subject/Date/Message-ID, a line that is no header, body
    lines that look like headers, an empty message; and the same suppressions. (The
    ``head()`` of a row in the blob store's form is read from the header block the row holds, which
    is cut at dkimpy's blank line, and from the body when that is not the block ``header_block``
    reads: a bare LF followed by a CRLF.)"""
    original, suppressed = _bounce_corpus()[case]
    row_id = _queue(world.factory, [REMOTE], original, form=form)
    head = _source(world, row_id).head()
    assert head is not None, f"{case}: no head, so its bounce needs the whole-message path"
    assert original.startswith(head)

    through_head = build_dsn(head, sender=ALICE, failed=FAILED, arrival=ARRIVED)
    whole = build_dsn(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)
    reference = build_dsn_before_item_09(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)

    assert (whole is None) == suppressed
    assert through_head == whole == reference


@FORMS
def test_a_header_block_closed_by_a_bare_lf_gives_the_same_report_through_the_head(
    world: World, frozen_report: None, form: str
) -> None:
    """The bounce reading kept ``_original_headers`` on the full bytes because what ``header_block``
    cuts of a header block closed by a bare LF is not what ``header_section`` makes of it:
    ``header_section`` ends the block before the line end's LF and adds a CRLF CRLF of its own, so a
    stray CR is in what it returns. Two such shapes, each as a row. The head is cut exactly where
    ``header_block`` cuts, through the bare LF that closes the block, so ``header_block`` and
    ``header_section`` of it are the whole message's and the report is the same:

    * the bounce corpus's own case, a CRLF header block closed by a bare LF;
    * a bare-LF header block closed by a CRLF and a bare LF (``LF CRLF LF``), where handing the
      report ``header_section``'s cut instead (the report's third part, the attached headers,
      comes out different) is the mistake the head must not make.
    """
    shapes = {
        "the bounce corpus's case": _bounce_corpus()["a CRLF header block closed by a bare LF"][0],
        "LF CRLF LF": b"From: alice@example.com\nSubject: Hello\n\r\n\nbody\r\n",
    }
    reports = {}
    for name, original in shapes.items():
        row_id = _queue(world.factory, [REMOTE], original, form=form)
        head = _source(world, row_id).head()
        assert head is not None

        block, separator, rest = header_block(head)
        assert (block, separator) == header_block(original)[:2] and rest == b""
        assert original.startswith(head) and head.endswith(b"\n"), name
        assert header_section(head) == header_section(original), name
        assert b"\r\r\n" in header_section(original), f"{name}: the stray CR of this shape"
        whole = build_dsn(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)
        reference = build_dsn_before_item_09(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)
        assert build_dsn(head, sender=ALICE, failed=FAILED, arrival=ARRIVED) == whole == reference
        reports[name] = (original, whole)

    original, whole = reports["LF CRLF LF"]
    other_cut = build_dsn(header_section(original), sender=ALICE, failed=FAILED, arrival=ARRIVED)
    assert other_cut != whole, "header_section's cut would have changed the attached headers"


_BOUNCE_LINES = [
    b"From: Alice <alice@example.com>",
    b"To: x@remote.example, y@remote.example",
    b"Subject: Quarterly numbers",
    b"Subject: R\xc3\xa9sum\xc3\xa9",
    b"Subject: =?utf-8?q?Caf=C3=A9_menu?=",
    b"Date: Wed, 14 Oct 2026 10:00:00 +0000",
    b"Message-ID: <r@example.com>",
    b"MIME-Version: 1.0",
    b"Content-Type: text/plain; charset=utf-8",
    b'Content-Type: multipart/mixed; boundary="B1"',
    b"Content-Type: multipart/report; report-type=delivery-status; boundary=B",
    b"X-Note: \xe9t\xe9",
    b"Auto-Submitted: no",
    b"Auto-Submitted: auto-replied",
    b" a folded continuation",
    b"\tanother",
    b"this is no header",
    b"",
]
_BOUNCE_BLANKS = [b"\r\n\r\n", b"\n\n", b"\r\n\n", b"\n\r\n", b"\r\n", b""]
_BOUNCE_BODIES = [
    b"text",
    b"\r\n",
    b"\n\n",
    b"\r\n\r\n",
    b"\r",
    b"Subject: in the body\r\n",
    b"Auto-Submitted: auto-generated\n",
    b"Content-Type: multipart/report\n",
]


def _random_original(rng: random.Random) -> bytes:
    """A message with a header block of random lines ended every way, closed (or not) by every kind
    of blank line, and a body that holds more of them and lines that look like headers."""
    ends = [b"\r\n"] * 5 + [b"\n"] * 3 + [b"\r"]
    head = b"".join(rng.choice(_BOUNCE_LINES) + rng.choice(ends) for _ in range(rng.randint(0, 9)))
    body = b"".join(rng.choice(_BOUNCE_BODIES) for _ in range(rng.randint(0, 12)))
    return head + rng.choice(_BOUNCE_BLANKS) + body


@FORMS
def test_a_bounce_from_the_head_is_the_bounce_from_the_message_for_random_originals(
    world: World, frozen_report: None, form: str
) -> None:
    """The corpus above is eighteen shapes. Here are four hundred more, built of header lines
    ended by CRLF, LF or a lone CR, closed by any blank line (or none), with the same blank lines
    and header-looking lines later in the body: the head is the message through the FIRST blank
    line (the one ``header_block`` and ``header_section`` both find), and the report built from it
    is the report built from the whole message. A message with no blank line has the whole message
    for its head."""
    rng = random.Random(2026_10_27)
    originals = [_random_original(rng) for _ in range(400)]
    ids = [_queue(world.factory, [REMOTE], original) for original in originals]
    if form == "legacy":
        to_legacy(world.factory)
    shapes = set()
    for original, row_id in zip(originals, ids, strict=True):
        head = _source(world, row_id).head()
        block, separator, _rest = header_block(original)
        assert head == (block + separator if separator else original)
        through_head = build_dsn(head, sender=ALICE, failed=FAILED, arrival=ARRIVED)
        assert through_head == build_dsn(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)
        shapes.add((separator, through_head is None))
    assert len(shapes) >= 6, "the generator should reach several kinds of closing and suppression"


@FORMS
@pytest.mark.parametrize("case", list(_bounce_corpus()))
async def test_the_relay_bounces_every_shape_of_original_from_its_head(
    world: World, frozen_report: None, monkeypatch: pytest.MonkeyPatch, case: str, form: str
) -> None:
    """The same corpus through the relay itself, every message made to go in pieces (the size from
    which a message streams is lowered to one byte): the far end refuses it after the message, the
    row is FAILED and its copy let go, and the report in the sender's Inbox is the one the
    whole-message reference makes of the whole original (nothing for the originals that must draw
    none). The empty message is no size at all: it takes the whole-message path."""
    original, suppressed = _bounce_corpus()[case]
    streamed = _spy_on_streaming(monkeypatch)
    monkeypatch.setattr(outbound_module, "STREAM_BYTES", 1)
    row_id = _queue(world.factory, [REMOTE], original, form=form)
    async with RawSink(done="554 5.7.1 spam") as sink:
        assert await _relay(world, _smarthost(sink)).process_once() == 0
    assert len(streamed) == (1 if original else 0)
    assert len(sink.got) == 1
    assert sink.got[0].sha256 == hashlib.sha256(_transform(original)).hexdigest()

    row = _row(world.factory, row_id)
    assert (row.state, row.blob_length) == (OutboundState.FAILED, 0)
    with session_scope(world.factory) as session:
        stored = session.get(OutboundMessage, row_id)
        assert stored is not None
        created = stored.created_at
    expected = build_dsn_before_item_09(
        original, sender=ALICE, failed=[(REMOTE, "554 5.7.1 spam")], arrival=created
    )
    assert (expected is None) == suppressed
    assert _inbox(world.factory) == ([] if suppressed else [expected])


@FORMS
async def test_a_message_with_no_head_is_bounced_from_the_whole_message(
    world: World, frozen_report: None, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """The one kind of message the head cannot stand for: its header block is longer than the limit
    (or has no blank line in that much), so ``head()`` is ``None``. The relay then reads the whole
    message, sends it by today's path, and builds the report from it. (Such a message is
    stored with an empty header block and its whole self for a body.)"""
    streamed = _spy_on_streaming(monkeypatch)
    padding = b"X-Pad: " + b"p" * 200 + b"\r\n"
    mime = _photo_message(1_200_000, subject="Q3 numbers")
    mime = mime.replace(b"MIME-Version: 1.0\r\n", b"MIME-Version: 1.0\r\n" + padding * 1400, 1)
    row_id = _queue(world.factory, [REMOTE], mime, form=form)
    source = _source(world, row_id)
    assert source.head() is None

    async with RawSink(done="554 5.7.1 spam") as sink:
        assert await _relay(world, _smarthost(sink)).process_once() == 0

    assert streamed == [] and len(sink.got) == 1
    with session_scope(world.factory) as session:
        stored = session.get(OutboundMessage, row_id)
        assert stored is not None
        created = stored.created_at
    expected = build_dsn_before_item_09(
        mime, sender=ALICE, failed=[(REMOTE, "554 5.7.1 spam")], arrival=created
    )
    assert _inbox(world.factory) == [expected]
    assert _row(world.factory, row_id).blob_length == 0


async def test_the_report_of_a_message_the_signer_refused_still_has_the_original_headers(
    world: World, keys: dict[str, tuple[bytes, bytes]], frozen_report: None
) -> None:
    """The path where the relay never got to send: the report is built from what was read."""
    mime = b"this line is no header\r\n" + _photo_message(1_200_000, subject="Q3 numbers")
    row_id = _queue(world.factory, [REMOTE], mime)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    assert await _relay(world, accept, signer).process_once() == 0  # whole path: custom sender
    assert _row(world.factory, row_id).blob_length == 0
    (report,) = _inbox(world.factory)
    assert b"signing failed" in report
    assert b"Message-ID: <m1@example.com>" in report, "the original's headers are attached"


# --------------------------------------------------------------------------- #
# 7. The ClientId record stays
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
@pytest.mark.parametrize("size", [40_000, 1_300_000], ids=["small", "large"])
async def test_a_clientid_retry_still_answers_118_once_the_copy_is_let_go(
    eas: tuple[sessionmaker[Session], TestClient], size: int
) -> None:
    """The iPhone's retry of a send it never heard an answer to: once the relay has sent the
    message and let go of its copy, the row is still the ClientId record, so the retry is told
    MessagePreviouslySent and nothing is queued or sent again."""
    factory, client = eas
    phone = EasClient(client, username=ALICE, password="pw")
    mime = _photo_message(size)
    assert await phone.send_mail(mime, client_id="retry-1") is None
    relay = OutboundRelay(factory, accept)
    assert await relay.process_once() == 1
    with session_scope(factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        row_id = row.id
    assert _row(factory, row_id).blob_length == 0
    assert _row(factory, row_id).state == OutboundState.SENT

    again = await phone.send_mail(mime, client_id="retry-1")

    assert again is not None
    status = again.find("Status")
    assert status is not None and status.text == "118"
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1
    assert await relay.process_once() == 0


# --------------------------------------------------------------------------- #
# 8. The code reaches into aiosmtplib and dkimpy: their versions are pinned
# --------------------------------------------------------------------------- #

_ROOT = Path(__file__).resolve().parents[2]
_PINS = {"aiosmtplib": "5.1.2", "dkimpy": "1.1.8"}


@pytest.mark.parametrize("package", list(_PINS))
def test_the_installed_version_is_the_one_the_code_was_written_for(package: str) -> None:
    """The chunked DATA writer uses aiosmtplib's private pieces (``SMTPProtocol._command_lock``,
    ``write``, ``_drain_helper``, ``read_response``; ``SMTP._ehlo_or_helo_if_needed`` and
    ``_send_recipients``) and reproduces ``sendmail`` and ``execute_data_command``; the streamed
    signature uses dkimpy's ``DKIM.gen_header``, ``HASH_ALGORITHMS``, ``CanonicalizationPolicy`` and
    ``rfc822_parse`` and reproduces ``DKIM.sign``. A different version may have changed any of
    them, so this fails, loudly, until someone has read the new version against
    ``smtp/outstream.py`` and ``smtp/outbound.py`` (the byte-identity tests in this file pass or
    fail on the facts) and changed the pin in pyproject.toml, uv.lock and here, together."""
    installed = metadata.version(package)
    assert installed == _PINS[package], (
        f"{package} {installed} is installed but the streaming relay was written against "
        f"{_PINS[package]}: re-read the version's smtp.py/protocol.py or __init__.py against "
        "smtp/outstream.py and smtp/outbound.py before changing the pin"
    )


def test_pyproject_and_the_lock_pin_both_exactly() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pins = {
        re.split(r"[\[=<>~! ]", dep, maxsplit=1)[0].lower(): dep.replace(" ", "")
        for dep in project["project"]["dependencies"]
    }
    assert pins["aiosmtplib"] == "aiosmtplib==5.1.2"
    assert pins["dkimpy"] == "dkimpy[ARC]==1.1.8"
    lock = tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {p["name"]: p["version"] for p in lock["package"]}
    assert versions["aiosmtplib"] == "5.1.2" and versions["dkimpy"] == "1.1.8"
    (ours,) = [p for p in lock["package"] if p["name"] == "pyexchangeserver"]
    wanted = {d["name"]: d["specifier"] for d in ours["metadata"]["requires-dist"]}
    assert wanted["aiosmtplib"] == "==5.1.2" and wanted["dkimpy"] == "==1.1.8"


def test_the_private_pieces_the_streamed_writer_uses_exist() -> None:
    protocol = SMTPProtocol(loop=asyncio.new_event_loop())
    for name in ("_command_lock", "write", "_drain_helper", "read_response"):
        assert hasattr(protocol, name), f"aiosmtplib's SMTPProtocol has no {name}"
    client = aiosmtplib.SMTP()
    for name in ("_ehlo_or_helo_if_needed", "_send_recipients", "protocol", "timeout", "close"):
        assert hasattr(client, name), f"aiosmtplib's SMTP has no {name}"
    for name in ("DKIM", "HASH_ALGORITHMS", "CanonicalizationPolicy", "rfc822_parse"):
        assert hasattr(dkim, name), f"dkimpy has no {name}"
    assert hasattr(dkim.DKIM, "gen_header")
    protocol._loop.close()


# --------------------------------------------------------------------------- #
# 9. A message that goes while the relay has it, and the unread
# --------------------------------------------------------------------------- #


async def test_a_row_deleted_between_the_queue_and_the_read_is_skipped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue is read first and each message when the relay reaches it, so a row can go in
    between (``pyexchange-admin empty-mailbox`` removes queued rows): nothing is sent for it,
    nothing is settled, and the next row is still relayed."""
    gone = _queue(world.factory, [REMOTE], _photo_message(60_000, subject="gone"))
    kept = _queue(world.factory, [REMOTE], _photo_message(60_000, subject="kept"))
    relay = _relay(world, accept)
    real = relay._load_due

    def load_then_delete() -> Any:
        due = real()
        with session_scope(world.factory) as session:
            row = session.get(OutboundMessage, gone)
            assert row is not None
            session.delete(row)
        return due

    monkeypatch.setattr(relay, "_load_due", load_then_delete)

    assert await relay.process_once() == 1
    assert _row(world.factory, kept).state == OutboundState.SENT


async def test_a_stored_message_the_database_cannot_give_is_a_deferral_not_a_failure(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The message is read when the relay reaches it, so reading is something that can fail at that
    moment. It is trouble with this attempt: the recipients are deferred (the row stays queued, with
    its message), nothing is sent, nobody is told the message failed, no SQL or row content is put
    in the row's error, and the next pass sends it."""
    mime = _photo_message(60_000)
    row_id = _queue(world.factory, [REMOTE], mime)
    relay = _relay(world, accept)
    real = relay._read_blob

    def broken(row: int) -> bytes | None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(relay, "_read_blob", broken)
    with caplog.at_level("ERROR", logger="pyexchangeserver"):
        assert await relay.process_once() == 0
    row = _row(world.factory, row_id)
    assert (row.state, row.attempts, row.blob_length) == (OutboundState.QUEUED, 1, len(mime))
    assert _inbox(world.factory) == []
    with session_scope(world.factory) as session:
        stored = session.get(OutboundMessage, row_id)
        assert stored is not None
        assert stored.last_error == "could not read the stored message (OperationalError)"
        stored.next_attempt_at = datetime.now(UTC)  # due again
    assert "could not read the stored message of id=" in caplog.text

    monkeypatch.setattr(relay, "_read_blob", real)
    assert await relay.process_once() == 1
    assert _row(world.factory, row_id).state == OutboundState.SENT


@FORMS
async def test_a_message_that_goes_unreadable_while_it_is_signed_is_deferred_too(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """A database error while the pieces are read for the signature is not dkimpy's verdict (a
    signing failure fails the message for good and bounces it): the attempt is deferred."""
    stream = _stream()
    mime = _photo_message(1_200_000)
    row_id = _queue(world.factory, [REMOTE], mime, form=form)
    reader = stream.StoredSource if form == "new" else stream.BlobSource
    real = reader.pieces
    calls = []

    def flaky(self: Any, size: int | None = None) -> Iterator[bytes]:
        calls.append(size)
        if len(calls) == 1:  # the look at the head
            return real(self, size)
        return _failing_pieces()

    monkeypatch.setattr(reader, "pieces", flaky)
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink() as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 0
    row = _row(world.factory, row_id)
    assert (row.state, row.attempts, row.blob_length) == (OutboundState.QUEUED, 1, len(mime))
    assert sink.got == [] and _inbox(world.factory) == []


def _failing_pieces() -> Iterator[bytes]:
    raise sqlite3.OperationalError("disk I/O error")
    yield b""


@FORMS
async def test_a_message_that_cannot_be_read_in_pieces_is_read_whole(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """An engine whose connections cannot do blob I/O (not SQLite's), or any trouble with the first
    look at the head, is not a reason to defer the message: the row is read whole, as it was."""
    stream = _stream()
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_200_000)
    _queue(world.factory, [REMOTE], mime, form=form)
    reader = stream.StoredSource if form == "new" else stream.BlobSource
    monkeypatch.setattr(reader, "pieces", lambda self, size=None: _failing_pieces())
    signer = make_dkim_signer("example.com", "sel", keys["default"][0])
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert streamed == []
    assert dkim.verify(_unstuff(sink.got[0].data or b""), dnsfunc=_dns(keys))


async def test_a_signer_that_cannot_sign_in_pieces_is_given_the_whole_message(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-domain signer made of a test's own functions has ``sign_stream`` (it is the domain
    signer's) but the signer it picks has none: the relay finds that out when the head has been
    read, and reads the message whole for it. The far end gets what the function made."""
    streamed = _spy_on_streaming(monkeypatch)
    mime = _photo_message(1_200_000)
    _queue(world.factory, [REMOTE], mime)

    def own(data: bytes) -> bytes:
        return b"X-Signed: by a function\r\n" + data

    signer = make_domain_dkim_signer({"example.com": own}, None)
    async with RawSink() as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert streamed == []
    expected = hashlib.sha256(_transform(b"X-Signed: by a function\r\n" + mime)).hexdigest()
    assert sink.got[0].sha256 == expected


async def test_a_message_the_products_own_submit_queued_goes_out_streamed_and_verifies(
    world: World, keys: dict[str, tuple[bytes, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end from the producer's side: ``submit_as`` (the SMTP submission path) stamps,
    gates and queues a message of photos as it always did; the relay reads that row in pieces,
    signs it with the key of its From domain, and the far end receives a message that verifies,
    whose row has let go of its copy."""
    from pyexchangeserver.smtp.auth import submit_as

    streamed = _spy_on_streaming(monkeypatch)
    raw = _photo_message(1_300_000).replace(b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n", b"")
    submit_as(world.factory, ALICE, raw, [REMOTE])
    signer = _signers(keys)["per-domain"]
    async with RawSink(keep=True) as sink:
        assert await _relay(world, _smarthost(sink), signer).process_once() == 1
    assert len(streamed) == 1
    received = _unstuff(sink.got[0].data or b"")
    assert received.startswith(b"DKIM-Signature:") and b"\r\nDate: " in received  # stamped
    assert dkim.verify(received, dnsfunc=_dns(keys))
    with session_scope(world.factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        row_id = row.id
    assert _row(world.factory, row_id).blob_length == 0
