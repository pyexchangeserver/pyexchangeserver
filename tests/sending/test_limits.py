"""The size limits the owner approved.

The limits were kept down because a send peaked at 20 to 30 times its size and held the write
lock the whole time. A large send is cheap now, and the owner raised two of them:

* **the web**: 25 -> 35 MiB of attachments in all (``drafts.MAX_ATTACHMENTS_BYTES``). The refusals
  are what they were, at the new number: ``413 {"error": "That file is too big."}`` at the stream,
  ``invalid`` ("The attachments are too big.") at the write. The request body cap an upload meets
  (``PYEXCHANGE_WEB_MAX_BODY``, 64 MiB, and a megabyte for the framing) was never below what one
  upload of the largest file needs, so it does not move.
* **SMTP 587 and 465**: aiosmtpd's ``data_size_limit`` (its default 2**25 until now) is 48 MiB on
  the submission listeners, the STARTTLS and the implicit-TLS classes, guarded or not, and the EHLO
  ``SIZE`` follows. **Port 25** (internet mail, and the scanner's authenticated submission: one
  listener, one limit) keeps 32 MiB. EAS and EWS keep their 64 MiB and are not touched.

and one thing the larger message needs, the DATA timeout. aiosmtpd arms its
session timeout (300 s) when a command is read and never again while DATA is read, so a whole
message had to arrive within five minutes of the DATA command: 48 MiB wants 1.3 Mbit/s, and a phone
on a slow uplink was cut off mid-message. ``DataStageSMTP`` now re-arms it as bytes arrive, so it is
an idle timeout there (the same 300 s with nothing received) and nothing else about the session's
timeouts changes. A client that stops sending mid-DATA used to be cut 300 s after the DATA command,
and is now cut 300 s after its last byte; either way with no reply, as aiosmtpd cuts an idle client
(it logs "connection timeout" and the DATA reader "Connection lost during DATA").

These tests pin:

* the web: a draft takes files up to 35 MiB in all (one file of exactly that, then a byte more;
  files whose sizes add up to it) and refuses the byte over, at the stream (413) and at the write
  (invalid), and the forward's text says "35 MB";
* SMTP: each listener ``main()`` binds says its SIZE and refuses a MAIL FROM that declares a byte
  more; each class the server builds carries its limit; a message of exactly the limit is accepted
  and one byte more is refused (``552 Error: Too much mail data``, aiosmtpd's text) on 587, on 465
  and on 25, unauthenticated and authenticated; a real 48 MiB submission is accepted and queued on
  465 and on 587;
* the DATA timeout: a message sent slowly (pieces with pauses, the whole longer than the timeout,
  each pause shorter) is accepted, on the bare class and over STARTTLS and implicit TLS; a client
  that stops mid-DATA is cut a timeout after its LAST byte, silently, as an idle one is; the timer
  is re-armed by the bytes of a message and by nothing else;
* the memory of that 48 MiB submission on 587: ``tracemalloc``'s peak, the request built before the
  count starts, is at most 3 x the message (the target for a send).

Timing, and why it holds on a box at load 6 to 11 on 2 vCPUs. The tests with a clock run with the
cyclic collector off (``gc_quiet``): a full collection of a suite-sized heap took up to 4 s on this
box and would stall the one event loop that holds both client and server. Every lower bound is
"a cut cannot come sooner than the timeout after the last byte it follows", measured from the
client's own clock before it wrote that byte, so slowness can only make it truer. Every upper
bound is a generous wait (20 s over the timeout) for something that must happen, not a speed
claim. The only margin that load can eat is that of the slow-message tests: each pause (1 s) is a
quarter of the timeout (4 s), so the event loop would have to stand still for 3 s to cut a client
that is sending.

Names the item adds are used where they are needed (nothing is imported from the new code at the
top), so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import base64
import email
import gc
import logging
import os
import random
import re
import socket
import ssl
import threading
import time
import tracemalloc
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import trustme
from aiohttp import FormData, web
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.datastage import DataStageSMTP
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.limits import SmtpGuard
from pyexchangeserver.smtp.msa import (
    ImplicitTLSListener,
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.store import (
    Attachment,
    Item,
    OutboundMessage,
    add_attachment,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftOutcome
from pyexchangeserver.web.core.bodyguard import UPLOAD_OVERHEAD_BYTES, BodyLimits
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory, WebHarness, dev_config
from web.mail.helpers import Mail

MIB = 1024 * 1024
#: The limits, as the owner approved them, written out here and not imported: a test that
#: read them from the code would agree with whatever the code said.
WEB_LIMIT = 35 * MIB
MX_LIMIT = 32 * MIB
MSA_LIMIT = 48 * MIB

HOST = "127.0.0.1"
HOSTNAME = "mx.test.example"
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
OLIVIA = "olivia@remote.example"
PASSWORD = "pw"
END = b".\r\n"
#: What aiosmtpd says to a message over the limit (after the terminator), and to a MAIL FROM that
#: declares one.
TOO_MUCH = "552 Error: Too much mail data"
TOO_BIG_DECLARED = "552 Error: message size exceeds fixed maximum message size"
BEGIN = "354 End data with <CR><LF>.<CR><LF>"

CID = "0123456789abcdef0123456789abcdef"
FAR = "far@example.invalid"


@pytest.fixture(autouse=True)
def _let_the_allocator_trim_run() -> Iterator[None]:
    """A large send or compose takes a large-message slot, and the slot that goes back with none
    left schedules the allocator trim a second later, in a daemon thread (``malloc-trim``, item
    2-05b). Nothing here counts threads or log records, but a timer that outlives its test fires in
    the next one (a trim walks every arena of the allocator while that test's clocks run): this
    lets it fire (it is not cancelled: that would leave the keeper believing a trim is still
    scheduled). The bound is 15 s for a timer of 1 s."""
    yield
    deadline = time.monotonic() + 15
    while any(t.name == "malloc-trim" for t in threading.enumerate()):
        assert time.monotonic() < deadline, "a trim timer did not fire"
        time.sleep(0.05)


# --------------------------------------------------------------------------- #
# The web: 35 MiB of attachments
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def mail_web(make_web: WebFactory):  # noqa: ANN201, F811
    """``(harness, mail)``: a signed-in user (alice) with a mailbox to fill."""
    harness = await make_web()
    return harness, Mail(harness)


def content_of(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


async def post(harness: WebHarness, path: str, data: Any = None) -> Any:
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=data,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )


def save_form(**fields: Any) -> list[tuple[str, str]]:
    """What compose.js posts to save: lists become repeated fields."""
    pairs: list[tuple[str, str]] = []
    base = {"compose_id": CID, "from": "", "subject": "", "body": "<div>hi</div>"}
    base.update(fields)
    for key, value in base.items():
        if isinstance(value, list | tuple):
            pairs += [(key, v) for v in value]
        elif value is not None:
            pairs.append((key, str(value)))
    return pairs


async def save(harness: WebHarness, **fields: Any) -> dict[str, Any]:
    response = await post(harness, "/mail/compose/save", save_form(**fields))
    assert response.status == 200, await response.text()
    return await response.json()


def upload_form(mid: int, cn: int | None, name: str, content: bytes) -> FormData:
    body = FormData(quote_fields=False)
    body.add_field("compose_id", CID)
    body.add_field("mid", str(mid))
    if cn is not None:
        body.add_field("cn", str(cn))
    body.add_field("file", content, filename=name, content_type="application/octet-stream")
    return body


async def upload(
    harness: WebHarness, mid: int, cn: int | None, name: str, content: bytes
) -> tuple[int, dict[str, Any]]:
    """``(status, answer)`` of an upload, as the page makes it (``cn`` None: the page sent none)."""
    response = await post(harness, "/mail/compose/attach", upload_form(mid, cn, name, content))
    return response.status, await response.json()


def stored_files(mail: Mail, mid: int) -> list[tuple[int, str, int, int]]:
    """``(number, name, size, bytes held)`` of every file of a draft, as the database has them."""
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        rows = session.execute(
            select(Attachment.attach_number, Attachment.content.size_sql()).where(
                Attachment.item_id == item.id
            )
        )
        held = {row[0]: row[1] for row in rows}
        return sorted(
            (a.attach_number, a.name, a.size or 0, held[a.attach_number]) for a in item.attachments
        )


def change_number(mail: Mail, mid: int) -> int:
    with session_scope(mail.harness.factory) as session:
        return mail.item(session, mid).change_number


def test_the_limit_is_35_mib_and_no_body_cap_is_below_what_one_upload_of_it_needs() -> None:
    """The attachment limit is 35 MiB; the smaller of it and the upload limit still rules. The
    request body cap an upload of the largest file meets: now ``PYEXCHANGE_WEB_MAX_BODY`` 64 MiB
    plus a megabyte for the framing (65 MiB, the body guard's cap on the declared length), and
    a reverse proxy's request size limit of 100 MiB in front of it. It must be at
    least the file and the multipart framing around it (about 36 MiB): it is, so nothing moves.
    (aiohttp's own ``client_max_size``, the 24 MiB of a form, does not bind a streamed upload: the
    tests below upload 35 MiB in one request.)"""
    config = dev_config()
    assert drafts.MAX_ATTACHMENTS_BYTES == WEB_LIMIT == 36_700_160
    assert drafts.attachments_cap(None) == WEB_LIMIT
    assert drafts.attachments_cap(config) == WEB_LIMIT
    assert drafts.attachments_cap(dev_config(web_max_body_bytes=20 * MIB)) == 20 * MIB

    writer = upload_form(2**31, 2**31, "a-long-name-for-a-photo-" * 8 + ".jpg", b"x")()
    assert writer.size is not None
    framing = writer.size - 1
    limits = BodyLimits.for_config(config)
    assert config.web_max_body_bytes == 64 * MIB
    assert limits.upload_bytes == 65 * MIB
    assert framing < UPLOAD_OVERHEAD_BYTES, "the allowance for the framing is a megabyte"
    assert limits.upload_bytes >= WEB_LIMIT + framing, "the body cap is below one upload of 35 MiB"


async def test_a_file_of_35_mib_is_taken_whole_the_next_byte_is_refused_and_the_draft_is_sent(
    mail_web,  # noqa: ANN001
) -> None:
    """One request of 35 MiB (more than the 24 MiB a form may be): the file is stored whole, the
    draft is full, and a file of one byte more is a 413 before anything is composed or written.
    The draft then goes: its message is the 35 MiB in base64 lines (47.9 MiB, a hundred kilobytes
    under the 48 MiB the submission ports take) and is queued for its remote recipient, whole."""
    harness, mail = mail_web
    saved = await save(harness, to=[FAR], subject="Photos")
    mid = saved["mid"]

    status, answer = await upload(
        harness, mid, saved["cn"], "all.bin", content_of("all", WEB_LIMIT)
    )
    assert status == 200, answer
    assert [(a["name"], a["size"]) for a in answer["attachments"]] == [("all.bin", WEB_LIMIT)]
    assert stored_files(mail, mid) == [(0, "all.bin", WEB_LIMIT, WEB_LIMIT)]

    before = change_number(mail, mid)
    status, refused = await upload(harness, mid, answer["cn"], "one.bin", b"x")
    assert (status, refused) == (413, {"error": "That file is too big."})
    assert stored_files(mail, mid) == [(0, "all.bin", WEB_LIMIT, WEB_LIMIT)]
    assert change_number(mail, mid) == before, "a refused upload changed the draft"

    sent = await post(
        harness,
        "/mail/compose/send",
        save_form(mid=mid, cn=answer["cn"], to=[FAR], subject="Photos"),
    )
    assert sent.status == 200 and (await sent.json()).get("sent") is True
    with session_scope(harness.factory) as session:
        wire = [size or 0 for size in session.scalars(select(OutboundMessage.mime_blob.size_sql()))]
    assert len(wire) == 1 and WEB_LIMIT * 4 // 3 < wire[0] < MSA_LIMIT, wire


async def test_a_file_a_byte_over_35_mib_is_refused_at_the_stream_and_nothing_is_stored(
    mail_web,  # noqa: ANN001
) -> None:
    harness, mail = mail_web
    saved = await save(harness, to=[FAR], subject="Photos")
    mid = saved["mid"]
    before = change_number(mail, mid)
    with harness.read_factory() as session:
        room = drafts.attachments_room(
            session, mail.mailbox_id, mid, harness.config.web_max_body_bytes
        )
    assert room == WEB_LIMIT, "an empty draft has room for 35 MiB, not a byte more"

    status, refused = await upload(
        harness, mid, saved["cn"], "over.bin", content_of("over", WEB_LIMIT + 1)
    )

    assert (status, refused) == (413, {"error": "That file is too big."})
    assert stored_files(mail, mid) == []
    assert change_number(mail, mid) == before


def hold_files(mail: Mail, mid: int, declared: int) -> None:
    """A file in the draft that counts ``declared`` bytes (``attachments_total`` adds the size
    column up) without holding them: the cheap way to a draft at the limit."""
    with session_scope(mail.harness.factory) as session:
        add_attachment(
            session,
            mail.item(session, mid),
            Attachment(
                name="held.bin",
                content_type="application/octet-stream",
                is_inline=False,
                size=declared,
                content=b"held",
            ),
        )


async def test_files_up_to_35_mib_in_all_are_taken_and_the_byte_over_is_refused_at_the_stream(
    mail_web,  # noqa: ANN001
) -> None:
    """The limit is on the total: a draft that holds 35 MiB less ten bytes has room for ten."""
    harness, mail = mail_web
    saved = await save(harness, to=[FAR], subject="Photos")
    mid = saved["mid"]
    hold_files(mail, mid, WEB_LIMIT - 10)
    with harness.read_factory() as session:
        room = drafts.attachments_room(
            session, mail.mailbox_id, mid, harness.config.web_max_body_bytes
        )
    assert room == 10

    status, refused = await upload(harness, mid, None, "eleven.bin", b"e" * 11)
    assert (status, refused) == (413, {"error": "That file is too big."})
    status, answer = await upload(harness, mid, None, "ten.bin", b"t" * 10)
    assert status == 200, answer
    assert sum(a["size"] for a in answer["attachments"]) == WEB_LIMIT
    status, refused = await upload(harness, mid, None, "last.bin", b"l")
    assert (status, refused) == (413, {"error": "That file is too big."})
    assert [name for _, name, _, _ in stored_files(mail, mid)] == ["held.bin", "ten.bin"]


async def test_the_byte_over_35_mib_is_refused_at_the_write_with_the_answer_it_always_gave(
    mail_web,  # noqa: ANN001
) -> None:
    """The write checks again, and it decides (the stream's check and the read step's are the same
    arithmetic on rows that may have moved): ten bytes fit a draft that holds 35 MiB less ten,
    eleven are ``invalid``, as is anything for a full draft."""
    harness, mail = mail_web
    saved = await save(harness, to=[FAR], subject="Photos")
    mid = saved["mid"]
    hold_files(mail, mid, WEB_LIMIT - 10)
    cap = harness.config.web_max_body_bytes

    with harness.read_factory() as session:
        too_big = drafts.read_upload(
            session, mail.mailbox_id, mid, size=11, change_number=None, cap=cap
        )
        fits = drafts.read_upload(
            session, mail.mailbox_id, mid, size=10, change_number=None, cap=cap
        )
    invalid = DraftOutcome("invalid", mid, change_number(mail, mid), "The attachments are too big.")
    assert too_big.outcome == invalid and too_big.snapshot is None
    assert fits.outcome is None and fits.snapshot is not None

    with session_scope(harness.factory) as session:
        refused = drafts.add_file(
            session,
            mail.mailbox_id,
            mid,
            name="eleven.bin",
            content_type="application/octet-stream",
            content=b"e" * 11,
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    assert refused == invalid
    assert [name for _, name, _, _ in stored_files(mail, mid)] == ["held.bin"]

    with session_scope(harness.factory) as session:
        taken = drafts.add_file(
            session,
            mail.mailbox_id,
            mid,
            name="ten.bin",
            content_type="application/octet-stream",
            content=b"t" * 10,
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    assert taken.status == "ok"
    with session_scope(harness.factory) as session:  # (a session of its own: the rows as stored)
        full = drafts.add_file(
            session,
            mail.mailbox_id,
            mid,
            name="last.bin",
            content_type="application/octet-stream",
            content=b"l",
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    assert full.status == "invalid" and full.error == "The attachments are too big."


async def test_a_forward_is_held_to_35_mib_and_its_note_says_so(
    mail_web,  # noqa: ANN001
) -> None:
    """The text that states the limit is made from it: three files of 15 MiB, a forward takes two
    (30 MiB) and says that one did not fit and what a message can carry."""
    harness, mail = mail_web
    mid = mail.deliver(
        subject="Photos",
        attachments=[(f"{n}.bin", "application/octet-stream", b"o") for n in range(3)],
    )
    with session_scope(harness.factory) as session:
        for file in session.scalars(
            select(Attachment).join(Item).where(Item.mailbox_id == mail.mailbox_id, Item.mid == mid)
        ):
            file.size = 15 * MIB

    saved = await post(
        harness,
        "/mail/compose/save",
        save_form(to=[FAR], subject="Fwd: Photos", forward=mid, forward_keep="0,1,2"),
    )
    result = await saved.json()

    assert saved.status == 200, result
    assert result["note"] == "1 attachment does not fit: a message can carry 35 MB of attachments."
    assert [a["name"] for a in result["attachments"]] == ["0.bin", "1.bin"]


# --------------------------------------------------------------------------- #
# SMTP: a raw client, the listeners, messages of an exact size
# --------------------------------------------------------------------------- #


def client_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@dataclass
class Reply:
    code: int
    lines: list[str]


class Wire:
    """A raw SMTP client: replies read line by line, and a message written from a memoryview, so
    that the client holds no copy of its own (the count of the memory test is the server's)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        #: Every line the server said, to see what it did NOT say.
        self.heard = bytearray()
        self.sent = 0
        self.first_ehlo: Reply | None = None

    @classmethod
    async def open(cls, port: int, *, tls: bool = False) -> Wire:
        reader, writer = await asyncio.open_connection(
            HOST, port, ssl=client_context() if tls else None, server_hostname=HOST if tls else None
        )
        wire = cls(reader, writer)
        greeting = await wire.reply()
        assert greeting.code == 220, greeting
        return wire

    async def reply(self, patience: float = 30.0) -> Reply:
        """The server's next reply (``code`` 0: it ended the connection instead)."""
        lines: list[str] = []
        async with asyncio.timeout(patience):
            while True:
                try:
                    raw = await self.reader.readline()
                except ConnectionError:  # the server reset the connection: it has ended it
                    return Reply(0, lines)
                if not raw:
                    return Reply(0, lines)
                self.heard += raw
                text = raw.decode("ascii", "replace").rstrip("\r\n")
                lines.append(text)
                if text[3:4] != "-":
                    return Reply(int(text[:3]) if text[:3].isdigit() else -1, lines)

    async def write(self, data: bytes | memoryview) -> None:
        self.writer.write(data)
        self.sent += len(data)
        await self.writer.drain()

    async def say(self, line: str, patience: float = 30.0) -> Reply:
        await self.write(line.encode("ascii") + b"\r\n")
        return await self.reply(patience)

    async def starttls(self) -> None:
        reply = await self.say("STARTTLS")
        assert reply.code == 220, reply
        await self.writer.start_tls(client_context(), server_hostname=HOST)

    async def auth_plain(self, user: str, password: str) -> Reply:
        token = base64.b64encode(b"\0" + user.encode() + b"\0" + password.encode()).decode()
        return await self.say(f"AUTH PLAIN {token}", patience=60.0)

    async def envelope(self, sender: str, recipients: list[str]) -> None:
        reply = await self.say(f"MAIL FROM:<{sender}>")
        assert reply.code == 250, reply
        for recipient in recipients:
            reply = await self.say(f"RCPT TO:<{recipient}>")
            assert reply.code == 250, reply

    async def data(
        self, payload: bytes, *, patience: float = 240.0, chunk: int = 64 * 1024
    ) -> Reply:
        """DATA, the payload (the message and its terminator) in pieces, and the reply to it."""
        begin = await self.say("DATA")
        assert begin.lines == [BEGIN], begin
        view = memoryview(payload)
        for at in range(0, len(view), chunk):
            await self.write(view[at : at + chunk])
        return await self.reply(patience)

    async def until_closed(self, patience: float) -> bytes:
        """What the server says before it ends the connection (a reset counts as the end)."""
        async with asyncio.timeout(patience):
            try:
                return await self.reader.read()
            except ConnectionError:
                return b""

    async def close(self) -> None:
        self.writer.close()
        with suppress(Exception):
            async with asyncio.timeout(5):
                await self.writer.wait_closed()


def size_of(ehlo: Reply) -> int | None:
    """The number after ``SIZE`` in an EHLO answer."""
    for line in ehlo.lines:
        found = re.fullmatch(r"250[- ]SIZE (\d+)", line)
        if found:
            return int(found.group(1))
    return None


async def open_session(port: int, role: str, *, authenticated: bool) -> Wire:
    """A connection to a listener, as a client uses it: TLS from the first byte on 465, STARTTLS
    and AUTH on 587, and on 25 either the plain MX session or STARTTLS and AUTH (the scanner)."""
    wire = await Wire.open(port, tls=role == "465")
    ehlo = await wire.say("EHLO client.test")
    assert ehlo.code == 250, ehlo
    wire.first_ehlo = ehlo
    if role != "465" and (authenticated or role == "587"):
        await wire.starttls()
        ehlo = await wire.say("EHLO client.test")
        assert ehlo.code == 250, ehlo
    if authenticated:
        reply = await wire.auth_plain(ALICE, PASSWORD)
        assert reply.code == 235, reply
    return wire


def plain(size: int, *, line: int = 990) -> bytes:
    """A message of exactly ``size`` bytes: lines of ``line`` bytes with their CRLF, none starting
    with a dot. The DATA stage counts bytes; the stub handlers below read no header."""
    block = b"x" * (line - 2) + b"\r\n"
    whole, rest = divmod(size, line)
    if rest == 1:  # a line needs two bytes for its CRLF: the last whole line takes the extra byte
        whole, tail = whole - 1, b"x" * (line - 1) + b"\r\n"
    elif rest:
        tail = b"x" * (rest - 2) + b"\r\n"
    else:
        tail = b""
    message = block * whole + tail
    assert len(message) == size
    return message


#: A phone's photo, the largest of the harness's messages (photos of
#: random bytes, at most 5 MiB each): a message of megabytes is several parts, not one.
PHOTO = 5_000_000


def photo_mail(size: int, *, sender: str, to: str, photo: int | None = None) -> bytes:
    """A multipart message of exactly ``size`` bytes: a line of text and photos of random bytes in
    base64 lines of 76 characters, as a mail program writes them. ``photo`` is the most raw bytes
    one photo has (the rest goes in the next); ``None`` makes one photo of all there is room for."""

    def opening(text: str) -> bytes:
        return (
            f"From: {sender}\r\nTo: {to}\r\nSubject: Photos\r\n"
            "Date: Mon, 26 Oct 2026 08:00:00 +0000\r\n"
            f"Message-ID: <photos-{size}@example.com>\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/mixed; boundary="PHOTOS"\r\n\r\n'
            "--PHOTOS\r\nContent-Type: text/plain; charset=us-ascii\r\n\r\n"
            f"{text}\r\n"
        ).encode("ascii")

    def part(n: int) -> bytes:
        return (
            "--PHOTOS\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
            f'Content-Disposition: attachment; filename="IMG_{n:04d}.jpg"\r\n\r\n'
        ).encode("ascii")

    def encoded_size(chars: int) -> int:
        return chars + 2 * -(-chars // 76)  # the characters and a CRLF after each line

    tail = b"--PHOTOS--\r\n"
    text = "The photos are attached."
    room = size - len(opening(text)) - len(tail)
    most = photo // 3 * 4 if photo else room  # the characters of the base64 of the largest photo
    photos: list[int] = []  # the characters of each photo
    while True:
        available = room - len(part(len(photos)))
        chars = max(0, min(most, available * 76 // 78)) // 4 * 4
        while chars + 4 <= most and encoded_size(chars + 4) <= available:
            chars += 4
        while chars > 0 and encoded_size(chars) > available:
            chars -= 4
        if chars <= 0:
            break
        photos.append(chars)
        room -= len(part(len(photos) - 1)) + encoded_size(chars)
    rng = random.Random(size)
    pieces = [opening(text + " " * room)]  # (what is left, under a part's header: spaces)
    for n, chars in enumerate(photos):
        encoded = base64.b64encode(rng.randbytes(chars // 4 * 3))
        lines = b"\r\n".join(encoded[i : i + 76] for i in range(0, chars, 76))
        pieces += [part(n), lines, b"\r\n"]
    pieces.append(tail)
    message = b"".join(pieces)
    assert len(message) == size
    return message


@dataclass
class Seen:
    """What a stub handler was given at the end of DATA."""

    size: int
    identity: object
    recipients: list[str]


class StubMsa(MsaHandler):
    """The MSA's real hooks (sign-in, MAIL FROM gate, RCPT), with the delivery left out: it notes
    what DATA gave it and says 250."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: list[Seen] = []

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        content = envelope.content
        assert content is not None
        self.seen.append(Seen(len(content), session.auth_data, list(envelope.rcpt_tos)))
        return "250 OK stored"


class StubMx(InboundHandler):
    """The same for port 25."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: list[Seen] = []

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        content = envelope.content
        assert content is not None
        self.seen.append(Seen(len(content), session.auth_data, list(envelope.rcpt_tos)))
        return "250 OK stored"


@dataclass
class Rig:
    """Port 25, 587 and 465 as ``main()`` builds them (the real factories, the real
    ``ImplicitTLSListener``), over a temporary database with alice and bob."""

    ports: dict[str, int]
    factory: sessionmaker[Session]
    msa: Any
    mx: Any
    #: Every protocol object a listener made, in order: the server's side of each connection.
    protocols: list[SMTP] = field(default_factory=list)
    wires: list[Wire] = field(default_factory=list)

    async def session(self, role: str, *, authenticated: bool = True) -> Wire:
        wire = await open_session(self.ports[role], role, authenticated=authenticated)
        self.wires.append(wire)
        return wire


@asynccontextmanager
async def listeners(
    tmp_path: Path, *, guarded: bool = False, stub: bool = True
) -> AsyncIterator[Rig]:
    """The three listeners on loopback ports, with the guard (the rate limits) on or off, and the
    stub handlers (``stub``) or the real ones."""
    url = f"sqlite+pysqlite:///{tmp_path / 'limits.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    ca = trustme.CA()
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", HOST).configure_cert(server_context)

    guard = SmtpGuard() if guarded else None
    msa = (StubMsa if stub else MsaHandler)(factory, read_factory=read_factory, guard=guard)
    mx = (StubMx if stub else InboundHandler)(factory, read_factory=read_factory, guard=guard)
    protocols: list[SMTP] = []

    def noting(make: Callable[[], SMTP]) -> Callable[[], SMTP]:
        def new() -> SMTP:
            protocol = make()
            protocols.append(protocol)
            return protocol

        return new

    smtps = ImplicitTLSListener(msa, server_context, hostname=HOSTNAME)
    smtps.new_smtp = noting(smtps.new_smtp)
    loop = asyncio.get_running_loop()
    servers = {
        "25": await loop.create_server(
            noting(
                _inbound_smtp_factory(
                    mx, server_context, SmtpAuthenticator(read_factory), hostname=HOSTNAME
                )
            ),
            host=HOST,
            port=0,
        ),
        "587": await loop.create_server(
            noting(submission_smtp_factory(msa, server_context, hostname=HOSTNAME)),
            host=HOST,
            port=0,
        ),
        "465": await loop.create_server(smtps, host=HOST, port=0),
    }
    rig = Rig(
        {role: server.sockets[0].getsockname()[1] for role, server in servers.items()},
        factory,
        msa,
        mx,
        protocols,
    )
    try:
        yield rig
    finally:
        for wire in rig.wires:
            await wire.close()
        for server in servers.values():
            server.close()
        for server in servers.values():
            with suppress(TimeoutError):
                async with asyncio.timeout(10):
                    await server.wait_closed()
        read_engine.dispose()
        engine.dispose()


def free_ports(count: int) -> list[int]:
    socks = [socket.socket() for _ in range(count)]
    try:
        for sock in socks:
            sock.bind((HOST, 0))
        return [sock.getsockname()[1] for sock in socks]
    finally:
        for sock in socks:
            sock.close()


@dataclass
class Main:
    ports: dict[str, int]
    factory: sessionmaker[Session]


@asynccontextmanager
async def served_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, limits: bool
) -> AsyncIterator[Main]:
    """The listeners ``main()`` really binds on 25, 587 and 465 (``web.run_app`` captured, the
    start-up hooks run by an ``AppRunner``: nothing re-implemented)."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", HOST)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    leaf.private_key_and_cert_chain_pem.write_to_path(str(cert))
    leaf.private_key_pem.write_to_path(str(key))
    port_25, port_587, port_465 = free_ports(3)
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    settings = {
        "DATABASE_URL": url,
        "TLS_CERT": str(cert),
        "TLS_KEY": str(key),
        "HELO_NAME": HOSTNAME,
        "SMTP_HOST": HOST,
        "SMTP_PORT": str(port_25),
        "SMTP_MX_AUTH": "1",  # the scanner submits on 25 in the authenticated size checks
        "MSA_HOST": HOST,
        "MSA_SUBMISSION_PORT": str(port_587),
        "MSA_SMTPS_PORT": str(port_465),
        **({} if limits else {"SMTP_LIMITS": "0"}),
    }
    for name, value in settings.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    runner = web.AppRunner(app)
    await runner.setup()  # runs the start-up hooks: the SMTP and MSA binds
    engine = create_db_engine(url)
    try:
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            create_user(session, ALICE, PASSWORD, display_name="Alice")
            create_user(session, BOB, PASSWORD, display_name="Bob")
        yield Main({"25": port_25, "587": port_587, "465": port_465}, factory)
    finally:
        await runner.cleanup()
        engine.dispose()


# --------------------------------------------------------------------------- #
# SMTP: the limit of each listener
# --------------------------------------------------------------------------- #


def test_a_message_of_an_exact_size_is_made_of_whole_lines_of_the_wire() -> None:
    """The builders of this file: the size is exact for every remainder, and the lines are CRLF
    lines under aiosmtpd's 1001 (no dot first, no line over the limit)."""
    for size in (MIB - 1, MIB, MIB + 1, MIB + 2, 40_000 + 989, 40_000 + 990, 40_000 + 991):
        message = plain(size)
        assert len(message) == size and message.endswith(b"\r\n")
        lines = message.split(b"\r\n")[:-1]
        assert all(len(line) + 2 <= 1001 and not line.startswith(b".") for line in lines)
    # a message of photos: the size is exact for every remainder, one part when no limit is given,
    # and parts of at most the photo's size, each of them base64 that decodes, when it is
    for size, photo, parts in ((MIB, None, 1), (MIB + 3, None, 1), (16 * MIB + 5, PHOTO, 3)):
        mail = photo_mail(size, sender=ALICE, to=CAROL, photo=photo)
        assert len(mail) == size
        parsed = email.message_from_bytes(mail)
        photos = [p for p in parsed.walk() if p.get_content_type() == "image/jpeg"]
        sizes = [len(p.get_payload(decode=True)) for p in photos]
        assert len(photos) == parts and max(sizes) <= (photo or size), sizes
        assert sum(sizes) * 4 // 3 > size * 0.95, "the photos fill the message"


async def test_every_listener_class_the_server_builds_carries_its_limit(
    factory: sessionmaker[Session],
) -> None:
    """The four 587 / 465 classes (STARTTLS and implicit TLS, guarded or not) have 48 MiB, port 25
    in each of its builds (with and without an authenticator, guarded or not) keeps 32 MiB, and
    every class gets its DATA stage, with the timer, from the one base class."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    authenticator = SmtpAuthenticator(factory)
    built: dict[str, tuple[SMTP, int]] = {}
    for guard, note in ((None, ""), (SmtpGuard(), ", guarded")):
        mx, msa = InboundHandler(factory, guard=guard), MsaHandler(factory, guard=guard)
        built[f"25{note}, authenticator"] = (
            _inbound_smtp_factory(mx, tls, authenticator, hostname=HOSTNAME)(),
            MX_LIMIT,
        )
        built[f"25{note}, no authenticator"] = (
            _inbound_smtp_factory(mx, None, hostname=HOSTNAME)(),
            MX_LIMIT,
        )
        built[f"587{note}"] = (submission_smtp_factory(msa, tls, hostname=HOSTNAME)(), MSA_LIMIT)
        built[f"465{note}"] = (implicit_tls_smtp_factory(msa, hostname=HOSTNAME)(), MSA_LIMIT)

    assert {type(protocol).__name__ for protocol, _ in built.values()} == {
        "DataStageSMTP",
        "ThreadedAuthSMTP",
        "GuardedSMTP",
        "QuietSMTP",
        "_ImplicitTLSSMTP",
        "_ImplicitTLSGuardedSMTP",
    }, "this test no longer covers every class the server builds"
    for label, (protocol, limit) in built.items():
        assert isinstance(protocol, DataStageSMTP), label
        assert protocol.data_size_limit == limit, f"{label}: {protocol.data_size_limit}"
        # (the timer is the base class's, not re-done or shadowed by any of the classes built on it)
        assert type(protocol).data_received is DataStageSMTP.data_received, label
    assert "data_received" in vars(DataStageSMTP)


@pytest.mark.parametrize("limits", [True, False], ids=["limits on", "limits off"])
async def test_each_listener_main_binds_says_its_size_and_holds_a_declared_size_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: bool
) -> None:
    """Against the listeners ``main()`` really binds: the EHLO of each says its SIZE (before and
    after STARTTLS; port 25 for an unauthenticated session and for the scanner's authenticated
    one alike), a MAIL FROM that declares exactly that is taken and one that declares a byte more
    is refused with aiosmtpd's text."""
    async with served_main(tmp_path, monkeypatch, limits=limits) as served:
        wires: list[Wire] = []
        try:
            for role, authenticated, limit in (
                ("25", False, MX_LIMIT),
                ("25", True, MX_LIMIT),
                ("587", True, MSA_LIMIT),
                ("465", True, MSA_LIMIT),
            ):
                where = f"{role}{', authenticated' if authenticated else ''}"
                wire = await open_session(served.ports[role], role, authenticated=authenticated)
                wires.append(wire)
                assert wire.first_ehlo is not None
                assert size_of(wire.first_ehlo) == limit, f"{where}: {wire.first_ehlo.lines}"
                ehlo = await wire.say("EHLO client.test")
                assert size_of(ehlo) == limit, f"{where}: {ehlo.lines}"
                sender = ALICE if authenticated else OLIVIA
                taken = await wire.say(f"MAIL FROM:<{sender}> SIZE={limit}")
                assert taken.code == 250, f"{where}: {taken}"
                assert (await wire.say("RSET")).code == 250
                refused = await wire.say(f"MAIL FROM:<{sender}> SIZE={limit + 1}")
                assert refused.lines == [TOO_BIG_DECLARED], f"{where}: {refused}"
        finally:
            for wire in wires:
                await wire.close()


BOUNDARIES = [
    pytest.param("587", True, False, MSA_LIMIT, id="587, STARTTLS, no guard"),
    pytest.param("465", True, True, MSA_LIMIT, id="465, implicit TLS, guarded"),
    pytest.param("25", False, True, MX_LIMIT, id="25, unauthenticated, guarded"),
    pytest.param("25", True, False, MX_LIMIT, id="25, authenticated (the scanner), no guard"),
]


@pytest.mark.parametrize(("role", "authenticated", "guarded", "limit"), BOUNDARIES)
async def test_a_message_of_the_limit_is_taken_and_one_byte_more_is_refused(
    tmp_path: Path, role: str, authenticated: bool, guarded: bool, limit: int
) -> None:
    """The byte count at the boundary, over a real session: a message of exactly the limit is
    taken (the handler is given every byte), the next one, of one byte more, is read to its end
    and refused ``552 Error: Too much mail data`` (it never reaches the handler), and the
    connection is still good. Port 25 refuses at 32 MiB, authenticated or not, where 587 and 465
    take 48."""
    async with listeners(tmp_path, guarded=guarded) as rig:
        wire = await rig.session(role, authenticated=authenticated)
        sender, recipients = (ALICE, [CAROL]) if authenticated else (OLIVIA, [BOB])
        replies = []
        for size in (limit, limit + 1):
            await wire.envelope(sender, recipients)
            replies.append(await wire.data(plain(size) + END))
        assert [r.lines for r in replies] == [["250 OK stored"], [TOO_MUCH]], replies
        handler = rig.mx if role == "25" else rig.msa
        assert [seen.size for seen in handler.seen] == [limit]
        assert (await wire.say("NOOP")).code == 250


@pytest.mark.parametrize(
    ("role", "guarded"),
    [pytest.param("587", True, id="587, guarded"), pytest.param("465", False, id="465, no guard")],
)
async def test_a_48_mib_message_is_accepted_on_the_submission_ports_and_queued_whole(
    tmp_path: Path, role: str, guarded: bool
) -> None:
    """The real handler, not a stub: the identity gate, the preparation and the commit take a
    message of exactly 48 MiB (seven photos of 5 MB and part of an eighth) and queue it for its
    remote recipient."""
    async with listeners(tmp_path, guarded=guarded, stub=False) as rig:
        wire = await rig.session(role)
        message = photo_mail(MSA_LIMIT, sender=ALICE, to=CAROL, photo=PHOTO)
        await wire.envelope(ALICE, [CAROL])
        reply = await wire.data(message + END)
        assert reply.lines == ["250 Message accepted for delivery"], reply
        with session_scope(rig.factory) as session:
            queued = [
                size or 0 for size in session.scalars(select(OutboundMessage.mime_blob.size_sql()))
            ]
        assert len(queued) == 1
        assert MSA_LIMIT - 1024 <= queued[0] <= MSA_LIMIT + 4096, queued


async def test_a_48_mib_submission_on_587_stays_within_the_stage_2_memory_target(
    tmp_path: Path,
) -> None:
    """The largest message 587 now takes, through the real listener and handler, to a local and a
    remote recipient: ``tracemalloc``'s peak above what was allocated when the count started (the
    message, its terminator and the session already exist; the client writes from a memoryview) is
    at most 3 x the message, the target for a send. The message is made
    as the harness makes one: photos of at most 5 MB, here seven and
    part of an eighth."""
    async with listeners(tmp_path, guarded=True, stub=False) as rig:
        message = photo_mail(MSA_LIMIT, sender=ALICE, to=f"{BOB}, {CAROL}", photo=PHOTO)
        payload = message + END
        wire = await rig.session("587")
        await wire.envelope(ALICE, [BOB, CAROL])
        gc.collect()
        tracemalloc.start(1)
        try:
            tracemalloc.reset_peak()
            base = tracemalloc.get_traced_memory()[0]
            reply = await wire.data(payload)
            peak = tracemalloc.get_traced_memory()[1] - base
        finally:
            tracemalloc.stop()
        multiple = peak / len(message)
        print(
            f"\n48 MiB submission on 587: peak {peak / MIB:.1f} MiB = {multiple:.2f} x the message"
        )
        assert reply.lines == ["250 Message accepted for delivery"], reply
        assert multiple <= 3.0, f"the peak was {multiple:.2f} x the message (the target is 3 x)"


# --------------------------------------------------------------------------- #
# The DATA timeout: an idle timeout while a message is read
# --------------------------------------------------------------------------- #


class Recorder:
    """An aiosmtpd handler that keeps what DATA hands it; ``hold``, when set, keeps the hook
    waiting (the message is complete and the session is in the handler's hands)."""

    def __init__(self) -> None:
        self.contents: list[bytes] = []
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        assert isinstance(envelope.content, bytes)
        self.contents.append(envelope.content)
        self.entered.set()
        if self.hold is not None:
            await self.hold.wait()
        return "250 OK recorded"


@asynccontextmanager
async def bare_server(
    cls: type[SMTP], handler: Recorder, **options: Any
) -> AsyncIterator[tuple[int, list[SMTP]]]:
    """``cls`` listening on a loopback port of its own: ``(port, each connection's protocol)``."""
    protocols: list[SMTP] = []

    def new() -> SMTP:
        protocol = cls(handler, hostname=HOSTNAME, ident="ESMTP", **options)
        protocols.append(protocol)
        return protocol

    server = await asyncio.get_running_loop().create_server(new, host=HOST, port=0)
    try:
        yield server.sockets[0].getsockname()[1], protocols
    finally:
        server.close()
        for protocol in protocols:
            if protocol.transport is not None:
                protocol.transport.close()
        with suppress(TimeoutError):
            async with asyncio.timeout(10):
                await server.wait_closed()


async def begin(wire: Wire) -> float:
    """EHLO, MAIL, RCPT and DATA on a bare server; the loop's time just before DATA was written
    (the server re-arms its timer only after it has read the command, so a cut cannot be sooner
    than the timeout after this)."""
    for line in (
        "EHLO client.test",
        "MAIL FROM:<sender@example.com>",
        "RCPT TO:<rcpt@example.com>",
    ):
        reply = await wire.say(line)
        assert reply.code == 250, reply
    started = asyncio.get_running_loop().time()
    reply = await wire.say("DATA")
    assert reply.lines == [BEGIN], reply
    return started


def piece(n: int) -> bytes:
    """Three lines of the message, different for each ``n``."""
    return (f"{n:04d} ".encode() + b"y" * 70 + b"\r\n") * 3


@contextmanager
def mail_log() -> Iterator[list[logging.LogRecord]]:
    """The INFO records of aiosmtpd's own logger (``mail.log``), where the idle timeout and the
    lost DATA connection are logged."""
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("mail.log")
    handler, was, propagated = Collect(logging.INFO), logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(was)
        logger.propagate = propagated


#: The timeout the timing tests give the server, and the pause between the pieces of a slow message.
#: The pause is a quarter of the timeout (see the module docstring for the margin).
TIMEOUT = 4.0
PAUSE = 1.0


async def trickle(wire: Wire, count: int) -> list[float]:
    """``count`` pieces, a pause after each; the loop's time before each was written. A server that
    has cut the connection ends it early (the pieces after the cut are not written)."""
    times: list[float] = []
    for n in range(count):
        times.append(asyncio.get_running_loop().time())
        try:
            await wire.write(piece(n))
        except OSError:
            break
        await asyncio.sleep(PAUSE)
    return times


async def slow_message(wire: Wire, count: int = 6) -> tuple[Reply, float]:
    """A message sent as ``count`` pieces a pause apart and then its terminator: the reply to it,
    and how long the sending took."""
    started = asyncio.get_running_loop().time()
    await trickle(wire, count)
    with suppress(OSError):
        await wire.write(END)
    reply = await wire.reply(patience=TIMEOUT + 20)
    return reply, asyncio.get_running_loop().time() - started


async def test_a_message_sent_slowly_is_accepted_however_long_it_takes_in_all(
    gc_quiet: None,
) -> None:
    """Six pieces a second apart (the whole takes six seconds) to a server that waits four: each
    pause is far shorter than the timeout, the whole is longer, and the message is accepted whole.
    Before the item the timer ran from the DATA command and cut it at four seconds."""
    handler = Recorder()
    async with bare_server(DataStageSMTP, handler, timeout=TIMEOUT) as (port, _protocols):
        wire = await Wire.open(port)
        try:
            await begin(wire)
            reply, took = await slow_message(wire)
        finally:
            await wire.close()
    assert took > TIMEOUT, "the premise: the whole took longer than the timeout"
    assert reply.lines == ["250 OK recorded"], f"cut or refused after {took:.1f} s: {reply}"
    assert handler.contents == [b"".join(piece(n) for n in range(6))]


@pytest.mark.parametrize("role", ["587", "465"])
async def test_a_message_sent_slowly_is_accepted_on_the_submission_listeners(
    tmp_path: Path, role: str, gc_quiet: None
) -> None:
    """The same over the real listener, STARTTLS and implicit TLS, signed in (the timeout is
    given to the connection just before its DATA command, once the sign-in is behind it)."""
    async with listeners(tmp_path, guarded=True) as rig:
        wire = await rig.session(role)
        await wire.envelope(ALICE, [CAROL])
        rig.protocols[-1]._timeout_duration = TIMEOUT  # noqa: SLF001 - the test shortens it
        assert (await wire.say("DATA")).lines == [BEGIN]
        reply, took = await slow_message(wire)
        assert took > TIMEOUT
        assert reply.lines == ["250 OK stored"], f"cut or refused after {took:.1f} s: {reply}"
        assert [seen.size for seen in rig.msa.seen] == [6 * len(piece(0))]


@pytest.mark.parametrize("cls", [SMTP, DataStageSMTP], ids=["aiosmtpd", "DataStageSMTP"])
async def test_a_client_that_sends_nothing_after_data_is_cut_as_aiosmtpd_cuts_an_idle_one(
    cls: type[SMTP], gc_quiet: None
) -> None:
    """The control: nothing sent after the DATA command, and aiosmtpd's own class and ours do the
    same. The server closes the connection a timeout after the command, says nothing (the last
    thing the client heard is the 354), and logs ``connection timeout`` and, from the DATA reader,
    ``Connection lost during DATA``. A client that sent nothing has no last byte, so this holds
    before the item and after."""
    timeout = 2.0
    handler = Recorder()
    with mail_log() as records:
        async with bare_server(cls, handler, timeout=timeout) as (port, _protocols):
            wire = await Wire.open(port)
            try:
                started = await begin(wire)
                rest = await wire.until_closed(timeout + 20)
                cut = asyncio.get_running_loop().time() - started
            finally:
                await wire.close()
    assert rest == b"", "the server said something before it closed"
    assert bytes(wire.heard).rstrip().endswith(BEGIN.encode()), bytes(wire.heard)[-80:]
    assert cut >= timeout - 0.05, f"cut after {cut:.2f} s, sooner than the {timeout} s timeout"
    messages = [r.getMessage() for r in records]
    assert sum(m.endswith("connection timeout") for m in messages) == 1, messages
    assert messages.count("Connection lost during DATA") == 1, messages
    assert handler.contents == []


async def test_a_client_that_stops_mid_data_is_cut_a_timeout_after_its_last_byte(
    gc_quiet: None,
) -> None:
    """Three pieces a second apart (the last at two seconds), then silence, to a server that waits
    three: the cut comes three seconds after the LAST piece, not after the DATA command (before the
    item it came at three seconds, one second after the last piece). It is silent, as aiosmtpd's is
    for an idle client, and logged the same.

    Margin: the lower bound is measured from the client's clock before it wrote the last piece, so
    the server's timer (armed when it received it) cannot fire sooner, whatever the load; 0.05 s is
    the clock's own slack. The wait for the cut is 20 s beyond the timeout."""
    timeout = 3.0
    handler = Recorder()
    with mail_log() as records:
        async with bare_server(DataStageSMTP, handler, timeout=timeout) as (port, _protocols):
            wire = await Wire.open(port)
            try:
                await begin(wire)
                pieces = await trickle(wire, 3)
                last = pieces[-1]
                assert len(pieces) == 3, "the server cut the connection while it was being sent to"
                rest = await wire.until_closed(timeout + 20)
                cut = asyncio.get_running_loop().time() - last
            finally:
                await wire.close()
    assert rest == b"", "the server said something before it closed"
    assert bytes(wire.heard).rstrip().endswith(BEGIN.encode()), bytes(wire.heard)[-80:]
    assert cut >= timeout - 0.05, f"cut {cut:.2f} s after the last byte, sooner than {timeout} s"
    messages = [r.getMessage() for r in records]
    assert sum(m.endswith("connection timeout") for m in messages) == 1, messages
    assert messages.count("Connection lost during DATA") == 1, messages
    assert handler.contents == []


@dataclass
class Ledger:
    """What the server's protocol object did, by the phase the client says it is in."""

    phase: str = "connect"
    received: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    rearmed: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    taken: int = 0


def counting(ledger: Ledger) -> type[DataStageSMTP]:
    class Counting(DataStageSMTP):
        def data_received(self, data: bytes) -> None:
            ledger.received[ledger.phase] += 1
            ledger.taken += len(data)
            super().data_received(data)

        def _reset_timeout(self, duration: float | None = None) -> None:
            ledger.rearmed[ledger.phase] += 1
            super()._reset_timeout(duration)

    return Counting


async def took(wire: Wire, ledger: Ledger) -> None:
    """Until the server's protocol has been handed every byte the client has written."""
    deadline = time.monotonic() + 20
    while ledger.taken < wire.sent:
        assert time.monotonic() < deadline, "the server did not take what was written"
        await asyncio.sleep(0.005)


async def test_the_timer_is_re_armed_by_the_bytes_of_a_message_and_by_nothing_else_new() -> None:
    """Counted, not timed: each time the protocol is handed bytes while DATA is being read, it
    re-arms the timer once; the bytes of half a command, and the bytes that arrive while the
    handler is working on the finished message, re-arm nothing (aiosmtpd re-arms at a complete
    command, as before)."""
    ledger = Ledger()
    handler = Recorder()
    async with bare_server(counting(ledger), handler) as (port, _protocols):
        wire = await Wire.open(port)
        try:
            ledger.phase = "commands"
            await begin(wire)

            ledger.phase = "message"
            for n in range(4):
                await wire.write(piece(n))
                await took(wire, ledger)
            handler.hold = asyncio.Event()
            await wire.write(END)
            async with asyncio.timeout(20):
                await handler.entered.wait()

            ledger.phase = "hook"  # the message is complete and the handler is working on it
            await wire.write(b"NO")
            await took(wire, ledger)
            handler.hold.set()
            assert (await wire.reply()).lines == ["250 OK recorded"]

            ledger.phase = "complete"  # "NO" + "OP": a complete command, aiosmtpd's own re-arm
            await wire.write(b"OP\r\n")
            assert (await wire.reply()).code == 250
            ledger.phase = "partial"
            await wire.write(b"NO")
            await took(wire, ledger)
        finally:
            await wire.close()

    assert ledger.received["message"] >= 5, "the pieces and the terminator were handed over"
    assert ledger.rearmed["message"] == ledger.received["message"], ledger.rearmed
    assert ledger.received["hook"] >= 1 and ledger.rearmed["hook"] == 0, ledger.rearmed
    assert ledger.rearmed["complete"] >= 1, "aiosmtpd re-arms at a complete command"
    assert ledger.received["partial"] >= 1 and ledger.rearmed["partial"] == 0, ledger.rearmed
    assert handler.contents == [b"".join(piece(n) for n in range(4))]


async def test_the_private_pieces_the_timer_uses_exist() -> None:
    """The re-arm uses aiosmtpd's ``_reset_timeout`` and ``_timeout_duration``, so it is one more
    reason the version is pinned exactly (``tests/sending/test_data_stage.py``)."""
    assert callable(SMTP._reset_timeout)  # noqa: SLF001
    probe = SMTP(object(), timeout=7.0)
    assert probe._timeout_duration == 7.0  # noqa: SLF001
