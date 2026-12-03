"""The relay reads without the write lock, and a bounce reads only headers.

The outbound relay took the database's one write lock for work that only reads. ``_load_due`` read
up to twenty queued messages (a megabyte each is ordinary, a message of photos is several) inside a
``BEGIN IMMEDIATE`` transaction, and ``_generate_dsn`` read the failed row, parsed the WHOLE
original (``build_dsn``: tens of milliseconds per MiB) to look at its headers and its top-level
content type, and delivered the report, all inside one write transaction: every other writer waited
for it, and gave up after its 5 s timeout. Now:

* ``OutboundRelay(..., read_factory=...)`` reads its due rows through the read-only engine
  (``None`` reads through the write factory, as before);
* a bounce is read on the read factory, built outside any transaction from the original's header
  block alone (:func:`~pyexchangeserver.content.mime.header_section`), and delivered in a short
  write transaction, after the settlement and in that order, as before;
* ``main()`` hands the relay the read factory it builds for EAS, the web and the SMTP handlers.

These tests pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* that ``_load_due`` begins no write transaction, is answered while another writer holds the lock,
  and finds what the write factory would;
* that the report built from the header block is, byte for byte, the one built from the whole
  message, for a corpus of originals (and that it reads, and attaches, nothing but headers);
* that a bounce of a megabyte runs nothing large inside a write transaction, is read and built
  without the lock and with no connection checked out, and that writers meanwhile are not held up;
* that a row settled by another pass meanwhile is neither settled nor bounced twice, and that a
  row which goes while its report is built gets no report (what the one transaction did before);
* that ``main()`` wires the relay with the read-only factory.

Names the change adds (``read_factory=``) are used where they are needed, so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import asyncio
import functools
import json
import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.generator import Generator
from email.message import EmailMessage, Message
from email.mime.multipart import MIMEMultipart
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.content import reading as reading_module
from pyexchangeserver.content.headerguard import COMPAT32_POLICY, parse_bytes
from pyexchangeserver.content.mime import header_section
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.smtp import dsn as dsn_module
from pyexchangeserver.smtp import outbound as outbound_module
from pyexchangeserver.smtp.auth import submit_as
from pyexchangeserver.smtp.dsn import build_dsn
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    UserAddress,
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
from write_lock_probe import LockProbe, lock_probe, slow_first_large_parse

ALICE = "alice@example.com"
BOB = "bob@example.com"
REMOTE = "carol@remote.example"
NOBODY = "x@remote.example"

#: Two failed recipients, one of them listed twice under two spellings (one failure, as always).
FAILED: list[tuple[str, str | None]] = [
    (NOBODY, "550 5.1.1 no such user"),
    ("Y@remote.example", None),
    ("y@remote.example", "550 duplicate spelling"),
]
ARRIVED = datetime(2026, 10, 26, 9, 0, 5, tzinfo=UTC)
NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# The world, the messages and the rows
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """A database of its own with two users, a write engine, and the read-only engine ``main()``
    builds beside it (the relay's ``read_factory``)."""
    url = f"sqlite+pysqlite:///{tmp_path / 'relay.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (ALICE, BOB):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
    read_engine = create_read_only_engine(url)
    try:
        yield World(engine, factory, read_engine, create_read_session_factory(read_engine))
    finally:
        read_engine.dispose()
        engine.dispose()


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _original(size: int = 780_000, *, subject: str = "Quarterly numbers") -> bytes:
    """A note and an attachment of random bytes, as a client sends it (about 1 MiB by default)."""
    message = EmailMessage()
    message["From"] = f"Alice <{ALICE}>"
    message["To"] = NOBODY
    message["Subject"] = subject
    message["Date"] = "Wed, 14 Oct 2026 10:00:00 +0000"
    message["Message-ID"] = "<orig-1@example.com>"
    message.set_content("The figures are attached.\n")
    message.add_attachment(
        random.Random(7).randbytes(size),
        maintype="application",
        subtype="octet-stream",
        filename="figures.bin",
    )
    raw = message.as_bytes()
    assert size < 700_000 or len(raw) >= 1_000_000
    return raw


def _queue(
    factory: sessionmaker[Session],
    recipients: list[str],
    mime: bytes,
    *,
    owner: str | None = ALICE,
    state: OutboundState = OutboundState.QUEUED,
    next_attempt_at: datetime | None = None,
    recipient_status: str | None = None,
) -> int:
    with session_scope(factory) as session:
        row = OutboundMessage(
            mailbox_id=None if owner is None else _mailbox(session, owner).id,
            envelope_from=owner or "",
            envelope_to=json.dumps(recipients),
            mime_blob=mime,
            state=state,
            next_attempt_at=next_attempt_at or datetime.now(UTC),
            recipient_status=recipient_status,
        )
        session.add(row)
        session.flush()
        return row.id


@dataclass(frozen=True)
class Row:
    state: OutboundState
    attempts: int
    status: dict[str, Any]
    last_error: str | None
    created_at: datetime


def _row(factory: sessionmaker[Session], row_id: int) -> Row:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        return Row(
            row.state,
            row.attempts,
            json.loads(row.recipient_status) if row.recipient_status else {},
            row.last_error,
            row.created_at,
        )


def _inbox(factory: sessionmaker[Session], address: str = ALICE) -> list[bytes]:
    """The MIME of each item in the Inbox of ``address``, oldest first."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert folder is not None
        items = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [item.mime_blob or b"" for item in items]


def _inbox_key(factory: sessionmaker[Session], address: str = ALICE) -> tuple[int, int]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert folder is not None
        return mailbox.id, folder.fid


async def refuse(
    _envelope_from: str, recipients: list[str], _mime: bytes
) -> dict[str, RecipientOutcome]:
    return {
        r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user")
        for r in recipients
    }


async def accept(
    _envelope_from: str, recipients: list[str], _mime: bytes
) -> dict[str, RecipientOutcome]:
    return {r: RecipientOutcome(Disposition.ACCEPTED, 250) for r in recipients}


def _relay(world: World, sender: Any = refuse, **kwargs: Any) -> OutboundRelay:
    """The relay as ``main()`` builds it: the write factory and the read-only one."""
    return OutboundRelay(world.factory, sender, read_factory=world.read_factory, **kwargs)


def _phases(probe: LockProbe) -> list[str]:
    """The function that began each write transaction, in order."""
    return [txn.site.split(":")[1] for txn in probe.transactions]


@contextmanager
def a_writer_holding_the_lock(factory: sessionmaker[Session]) -> Iterator[None]:
    """For the length of the block a thread of this process holds the database's one write lock, as
    a long write does."""
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        with session_scope(factory) as session:
            session.execute(text("SELECT 1"))  # the first statement is BEGIN IMMEDIATE
            started.set()
            release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert started.wait(20), "the other writer never took the lock"
        yield
    finally:
        release.set()
        holder.join(30)


class Background:
    """``function()`` run on a thread of its own, with what it returned or raised kept."""

    def __init__(self, function: Callable[[], Any]) -> None:
        self.result: Any = None
        self.error: BaseException | None = None
        self._function = function
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.result = self._function()
        except BaseException as exc:  # noqa: BLE001 - kept for the test to look at
            self.error = exc

    def alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float = 30.0) -> Any:
        self._thread.join(timeout)
        assert not self._thread.is_alive(), "the thread did not finish"
        if self.error is not None:
            raise self.error
        return self.result


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# The report, frozen, and what it was before the change
# --------------------------------------------------------------------------- #


@pytest.fixture
def frozen_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything in a report that is not made of the original or the failure: the clock, the
    Message-ID and the MIME boundary (random), so that two reports of one failure can be equal."""
    monkeypatch.setattr(dsn_module, "datetime", SimpleNamespace(now=lambda tz=None: NOW))
    monkeypatch.setattr(dsn_module, "make_msgid", lambda domain=None, **_kw: f"<report@{domain}>")
    monkeypatch.setattr(
        Generator, "_make_boundary", classmethod(lambda cls, text=None: "=" * 15 + "REPORT==")
    )


def build_dsn_before_item_09(
    original_mime: bytes,
    *,
    sender: str,
    failed: list[tuple[str, str | None]],
    arrival: datetime | None = None,
) -> bytes | None:
    """``smtp.dsn.build_dsn`` as it was before the header-block read, to show that its bytes did not
    change.

    The body is the function as it stood in ``smtp/dsn.py``, on the same helpers, copied as it
    was. It differs from today's in the one line that matters: the original is read by parsing the
    WHOLE message (a MIME tree built for every part), where today's reads the header block. Delete
    it the day the report's format is changed on purpose.
    """
    # the module's helpers and its clock, by the names the body uses
    _decoded, _diag_line = dsn_module._decoded, dsn_module._diag_line
    _original_headers, _recipient_line = dsn_module._original_headers, dsn_module._recipient_line
    _status_code, _text_part = dsn_module._status_code, dsn_module._text_part
    datetime, make_msgid = dsn_module.datetime, dsn_module.make_msgid
    original = parse_bytes(original_mime, COMPAT32_POLICY)
    if original.get_content_type() == "multipart/report":
        return None
    auto_submitted = original.get("Auto-Submitted")
    if auto_submitted is not None and auto_submitted.strip().lower() != "no":
        return None

    # One entry per mailbox: recipients that differ only in case are one failure, not two.
    first: dict[str, tuple[str, str | None]] = {}
    for recipient, diag in failed:
        first.setdefault(recipient.casefold(), (recipient, diag))
    failed = list(first.values())

    sender = _recipient_line(sender)  # it is printed in headers below
    domain = sender.split("@", 1)[1] if "@" in sender else "localhost"
    now = datetime.now(UTC)

    report = MIMEMultipart("report", report_type="delivery-status")
    report["Subject"] = "Undelivered Mail Returned to Sender"
    report["From"] = f"Mail Delivery System <MAILER-DAEMON@{domain}>"
    report["To"] = sender
    report["Date"] = format_datetime(now)
    report["Message-ID"] = make_msgid(domain=domain)
    # [RFC 3834] §5: mark the notification auto-generated so nothing answers it.
    report["Auto-Submitted"] = "auto-replied"
    # Null reverse-path semantics ([RFC 3464] §2): delivery is local-only, so
    # the empty envelope sender is expressed as the Return-Path header.
    report["Return-Path"] = "<>"
    original_id = original.get("Message-ID")
    if original_id:
        report["In-Reply-To"] = original_id  # thread the NDR under the original

    # Part 1 -- for the person: what failed, to whom, why, and which message it was.
    lines = [
        "This is the mail system at " + domain + ".",
        "",
        "Your message could not be delivered to the following recipients:",
        "",
        *(f"    <{_recipient_line(recipient)}>: {_diag_line(diag)}" for recipient, diag in failed),
        "",
    ]
    subject, sent = _decoded(original.get("Subject")), _decoded(original.get("Date"))
    if subject or sent:
        lines.append("The message that failed:")
        if subject:
            lines.append(f"    Subject: {subject}")
        if sent:
            lines.append(f"    Date: {sent}")
        lines.append("")
    lines += [
        "The message has been given up on and was NOT re-sent.",
        "Its headers are attached below, with a machine-readable account",
        "of what happened to each recipient.",
    ]
    report.attach(_text_part("\n".join(lines) + "\n"))

    # Part 2 -- message/delivery-status: a per-message fields block, then one block per
    # failed recipient ([RFC 3464] §2.1) -- the stdlib generator serializes a
    # list-of-Message payload as blank-line-separated header groups.
    status_part = Message()
    status_part["Content-Type"] = "message/delivery-status"
    per_message = Message()
    per_message["Reporting-MTA"] = f"dns; {domain}"
    if arrival is not None:
        per_message["Arrival-Date"] = format_datetime(arrival)
    blocks: list[Message | str] = [per_message]
    for recipient, diag in failed:
        line = _diag_line(diag)
        per_recipient = Message()
        per_recipient["Final-Recipient"] = f"rfc822; {_recipient_line(recipient)}"
        per_recipient["Action"] = "failed"
        per_recipient["Status"] = _status_code(diag)
        per_recipient["Diagnostic-Code"] = f"smtp; {line}"
        per_recipient["Last-Attempt-Date"] = format_datetime(now)
        blocks.append(per_recipient)
    status_part.set_payload(blocks)
    report.attach(status_part)

    # Part 3 -- the original's headers (the body is not returned, [RFC 3462] section 2).
    report.attach(_original_headers(original_mime))
    return report.as_bytes()


def _plain_original() -> bytes:
    return (
        b"From: alice@example.com\r\nTo: x@remote.example, y@remote.example\r\n"
        b"Subject: Quarterly numbers\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        b"Message-ID: <orig@example.com>\r\n\r\nSECRET BODY TEXT\r\n"
    )


def _report_original() -> bytes:
    """What a mail system sends back when it cannot deliver: a ``multipart/report``."""
    return (
        b"From: Mail Delivery System <MAILER-DAEMON@remote.example>\r\nTo: alice@example.com\r\n"
        b"Subject: Undelivered Mail Returned to Sender\r\nMessage-ID: <r1@remote.example>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="B1"\r\n\r\n'
        b"--B1\r\nContent-Type: text/plain\r\n\r\nfailed\r\n"
        b"--B1\r\nContent-Type: message/delivery-status\r\n\r\n"
        b"Reporting-MTA: dns; remote.example\r\n\r\n"
        b"Final-Recipient: rfc822; z@remote.example\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n"
        b"--B1--\r\n"
    )


@functools.cache
def _corpus() -> dict[str, tuple[bytes, bool]]:
    """Originals of every shape the report meets, each with whether it must draw NO report."""
    plain = _plain_original()
    base = (
        b"From: alice@example.com\r\nTo: x@remote.example\r\nSubject: Hello\r\n"
        b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <c1@example.com>\r\n"
    )
    return {
        "plain": (plain, False),
        "multipart with an attachment": (_original(60_000), False),
        "a megabyte, multipart": (_original(), False),
        "an out-of-office reply (Auto-Submitted: auto-replied)": (
            base + b"Auto-Submitted: auto-replied\r\n\r\nI am away.\r\n",
            True,
        ),
        "Auto-Submitted: no is an ordinary message": (
            base + b"Auto-Submitted: no\r\n\r\nhello\r\n",
            False,
        ),
        "a multipart/report (a bounce of a bounce)": (_report_original(), True),
        "a multipart/mixed carrying a report (the top level decides)": (
            base
            + b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="M1"\r\n\r\n'
            + b"--M1\r\nContent-Type: text/plain\r\n\r\nlook at this bounce\r\n"
            + b'--M1\r\nContent-Type: multipart/report; report-type=delivery-status; boundary="B1"'
            + b"\r\nAuto-Submitted: auto-generated\r\n\r\n--B1\r\nContent-Type: text/plain\r\n\r\n"
            + b"x\r\n--B1--\r\n--M1--\r\n",
            False,
        ),
        "8-bit headers (raw UTF-8 and Latin-1 bytes)": (
            b"From: Caf\xc3\xa9 Owner <alice@example.com>\r\nTo: x@remote.example\r\n"
            b"Subject: R\xc3\xa9sum\xc3\xa9 \xe2\x80\x93 Q3 \xe4\xb8\xad\xe6\x96\x87\r\n"
            b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <8bit@example.com>\r\n"
            b"X-Note: \xe9t\xe9 latin-1\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\nCaf\xc3\xa9 body\r\n",
            False,
        ),
        "RFC 2047 words in the subject": (
            base.replace(b"Hello", b"=?utf-8?q?Caf=C3=A9_menu?= =?iso-8859-1?q?na=EFve?=")
            + b"\r\nbody\r\n",
            False,
        ),
        "bare LF line endings": (plain.replace(b"\r\n", b"\n"), False),
        "lone CR line endings": (plain.replace(b"\r\n", b"\r"), False),
        "headers only, no blank line": (base, False),
        "a CRLF header block closed by a bare LF": (base + b"\nbody\r\n", False),
        "folded headers": (
            b"From: alice@example.com\r\nSubject: a long subject that is\r\n folded over\r\n"
            b"\ttwo lines\r\nMessage-ID:\r\n <folded@example.com>\r\n\r\nbody\r\n",
            False,
        ),
        "no Subject, Date or Message-ID": (b"From: alice@example.com\r\n\r\nbody\r\n", False),
        "a line that is no header ends the header block": (
            base + b"this is no header\r\nSubject: too late\r\n\r\nbody\r\n",
            False,
        ),
        "body lines that look like headers": (
            base
            + b"\r\nSubject: not this one\r\nAuto-Submitted: auto-generated\r\n"
            + b"Content-Type: multipart/report\r\n\r\nMessage-ID: <nor-this@example.com>\r\n",
            False,
        ),
        "an empty message": (b"", False),
    }


# --------------------------------------------------------------------------- #
# 1. The relay's due rows are read without the write lock
# --------------------------------------------------------------------------- #


def test_load_due_begins_no_write_transaction(world: World) -> None:
    """A megabyte queued, the relay's look at the queue is a read: no ``BEGIN IMMEDIATE``. (It
    held the write lock while it read the message, and for every row of the batch.)"""
    original = _original()
    _queue(world.factory, [NOBODY], original)

    with lock_probe() as probe:
        due = _relay(world)._load_due()

    assert probe.transactions == [], f"write transaction(s) begun by {_phases(probe)}"
    (message,) = due
    # (The queue carries each message's length and the relay reads the
    # message itself when it reaches it. This line pinned ``message.mime == original``.)
    assert message.size == len(original) and message.pending == [NOBODY]
    assert message.mailbox_id is not None


def test_load_due_is_answered_while_another_writer_holds_the_write_lock(world: World) -> None:
    """With the write lock held by someone else for as long as the test wants, the relay reads its
    queue at once (it waited out the 5 s busy timeout and failed)."""
    _queue(world.factory, [NOBODY], _original(2_000))
    relay = _relay(world)

    with a_writer_holding_the_lock(world.factory):
        began = time.monotonic()
        due = relay._load_due()
        took = time.monotonic() - began

    assert len(due) == 1
    assert took < 3.0, f"the queue was read after {took:.1f} s"


def test_without_a_read_factory_the_queue_is_read_through_the_write_factory(world: World) -> None:
    """``None`` keeps the old behaviour: the one factory, the one write transaction (tests and
    callers that build a relay as before)."""
    _queue(world.factory, [NOBODY], _original(2_000))

    with lock_probe() as probe:
        due = OutboundRelay(world.factory, accept)._load_due()

    assert len(due) == 1
    assert _phases(probe) == ["_load_due"]


def test_both_factories_find_the_same_rows_in_the_same_order(world: World) -> None:
    """The batch is what it was: queued rows with a recipient still pending and a retry time that
    has come, oldest first, whichever factory reads it."""
    soon, later = datetime.now(UTC), datetime.now(UTC).replace(year=2099)
    pending = json.dumps({NOBODY: {"state": "sent", "code": 250, "diag": None}})
    ids = [
        _queue(world.factory, [NOBODY], _original(1_000, subject="first")),
        _queue(world.factory, [NOBODY], _original(1_000, subject="not yet"), next_attempt_at=later),
        _queue(world.factory, [NOBODY, REMOTE], _original(1_000), recipient_status=pending),
        _queue(world.factory, [NOBODY], _original(1_000), state=OutboundState.SENT),
        _queue(world.factory, [NOBODY], _original(1_000), owner=None, next_attempt_at=soon),
    ]

    by_read = _relay(world)._load_due()
    by_write = OutboundRelay(world.factory, accept)._load_due()

    assert by_read == by_write
    assert [message.id for message in by_read] == [ids[0], ids[2], ids[4]]
    assert [message.pending for message in by_read] == [[NOBODY], [REMOTE], [NOBODY]]


async def test_a_pass_that_delivers_writes_only_its_settlement(world: World) -> None:
    """Over a megabyte accepted by the far end: the one write transaction of the pass is the
    settlement (the queue was read, and the message sent, outside any)."""
    row_id = _queue(world.factory, [NOBODY], _original())

    with lock_probe() as probe:
        assert await _relay(world, accept).process_once() == 1

    probe.assert_nothing_inside_lock()
    assert _phases(probe) == ["_settle"]
    assert _row(world.factory, row_id).state == OutboundState.SENT


async def test_a_message_queued_while_the_relay_waits_is_found_at_once_on_the_read_engine(
    world: World,
) -> None:
    """The producer's commit wakes the relay (through the write factory); the relay then reads
    its queue through another engine and must see that commit: the woken pass finds the row, not
    the next tick, 60 s on."""
    sent: list[list[str]] = []

    async def record(
        envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        sent.append(list(recipients))
        return await accept(envelope_from, recipients, mime)

    working = asyncio.create_task(_relay(world, record).run(60.0))
    try:
        await asyncio.sleep(0.1)  # the first pass has found the queue empty
        await asyncio.to_thread(_queue, world.factory, [NOBODY], _original(2_000))
        await _until(lambda: bool(sent), "the woken relay to send", timeout=10)
    finally:
        working.cancel()
        await asyncio.gather(working, return_exceptions=True)
    assert sent == [[NOBODY]]


async def test_a_pass_over_an_empty_queue_takes_no_write_lock(world: World) -> None:
    """The relay looks every 15 s (and at every wake): with nothing due, that is a read and
    nothing else, where it was a write transaction each time."""
    _queue(world.factory, [NOBODY], _original(2_000), state=OutboundState.SENT)

    with lock_probe() as probe:
        assert await _relay(world, accept).process_once() == 0

    assert probe.transactions == [], f"write transaction(s) begun by {_phases(probe)}"


# --------------------------------------------------------------------------- #
# 2. A bounce reads only the original's headers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", list(_corpus()))
def test_the_report_is_byte_for_byte_what_the_whole_message_gave(
    case: str, frozen_report: None
) -> None:
    """For each original: the report built from the header block is the one the whole parse made
    (the same bytes, or no report for the same reason), whatever the line endings, the folding and
    the 8-bit bytes in the headers."""
    original, suppressed = _corpus()[case]

    now = build_dsn(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)
    before = build_dsn_before_item_09(original, sender=ALICE, failed=FAILED, arrival=ARRIVED)

    assert (now is None) == suppressed, "suppressed or not, as the failed message calls for"
    assert now == before


def test_the_report_parses_only_the_header_block_of_the_original() -> None:
    """A megabyte of original: the one parse is of the header block, header-only, and what the
    report attaches is that block. (The whole message was parsed, a MIME tree built for each part,
    to read four headers and the top-level content type.)"""
    original = _original()
    block = header_section(original)

    with lock_probe(threshold=1) as probe:
        report = build_dsn(original, sender=ALICE, failed=FAILED[:1], arrival=ARRIVED)

    assert report is not None
    assert [(op.size, op.headers_only) for op in probe.parses()] == [(len(block), True)]
    assert max((op.size for op in probe.decodes()), default=0) < 16_000, "an attachment was decoded"
    assert max(op.size for op in probe.serializations()) < 16_000
    # the report carries the headers (their subject, the multipart boundary line) and no body
    assert b"Subject: Quarterly numbers" in report and b"multipart/mixed" in report
    assert b"The figures are attached" not in report and b"figures.bin" not in report
    assert len(report) < 20_000


def test_only_the_headers_and_the_top_level_content_type_are_read(frozen_report: None) -> None:
    """A header-looking line in the body is not a header; a report nested inside a message does
    not make the message a report; the top level does."""
    spoof = (
        b"From: alice@example.com\r\nSubject: real subject\r\nMessage-ID: <real@example.com>\r\n"
        b"\r\nSubject: body subject\r\nAuto-Submitted: auto-generated\r\n"
        b"Content-Type: multipart/report\r\nMessage-ID: <body@example.com>\r\n"
    )
    report = build_dsn(spoof, sender=ALICE, failed=FAILED[:1])
    assert report is not None, "a line in the body suppressed the report"
    assert b"In-Reply-To: <real@example.com>" in report
    assert b"real subject" in report and b"body subject" not in report

    top_level = b"From: a@example.com\r\nContent-Type: multipart/report; boundary=B\r\n\r\n" + (
        b"x" * 400_000
    )
    assert build_dsn(top_level, sender=ALICE, failed=FAILED[:1]) is None


# --------------------------------------------------------------------------- #
# 3. A bounce in the relay: read, built, delivered
# --------------------------------------------------------------------------- #


async def test_a_bounce_of_a_megabyte_runs_nothing_large_inside_a_write_transaction(
    world: World, frozen_report: None
) -> None:
    """A megabyte refused by the far end. The pass reads it, parses nothing of it whole, and its
    write transactions are the settlement and then the delivery of the report, as before. The
    report is the one the whole parse made, delivered into the sender's Inbox, and its sender's
    waiting Ping is told."""
    original = _original()
    row_id = _queue(world.factory, [NOBODY], original)
    bus, inbox = NotificationBus(), _inbox_key(world.factory)

    with lock_probe() as probe, bus.subscribe([inbox]) as woken:
        assert await _relay(world, bus=bus).process_once() == 0
        assert await woken.wait(0.5), "the sender's Inbox was not announced"

    probe.assert_nothing_inside_lock()
    probe.assert_whole_parses(0)
    assert _phases(probe) == ["_settle", "_generate_dsn"]
    row = _row(world.factory, row_id)
    assert row.state == OutboundState.FAILED
    (report,) = _inbox(world.factory)
    expected = build_dsn_before_item_09(
        original,
        sender=ALICE,
        failed=[(NOBODY, "550 5.1.1 no such user")],
        arrival=row.created_at,
    )
    assert report == expected


def test_a_bounce_is_read_and_built_without_the_write_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With another writer holding the lock, the bounce is read and built at once; only storing it
    waits for the lock. (All of it waited, the reading and the whole parse included, and then
    held the lock for the parse.)"""
    row_id = _queue(world.factory, [NOBODY], _original(2_000))
    built = threading.Event()
    build = outbound_module.build_dsn

    def watching(*args: Any, **kwargs: Any) -> bytes | None:
        built.set()
        return build(*args, **kwargs)

    monkeypatch.setattr(outbound_module, "build_dsn", watching)
    relay = _relay(world)

    with a_writer_holding_the_lock(world.factory):
        storing = Background(lambda: relay._generate_dsn(row_id, [(NOBODY, "550 no")]))
        assert built.wait(3), "the report was not even built while another writer held the lock"
        assert storing.alive(), "it has to wait for the lock to be stored"
    keys = storing.join()

    assert keys == [_inbox_key(world.factory)]
    assert len(_inbox(world.factory)) == 1


def test_a_bounce_is_read_on_the_read_engine_and_built_with_nothing_checked_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row's bytes come through the read-only engine, and while the report is built neither
    engine has a connection out: no transaction of either kind is open, and so no read snapshot
    is held through the build (it would stop every checkpoint)."""
    row_id = _queue(world.factory, [NOBODY], _original(2_000))
    statements: dict[str, list[str]] = {"read": [], "write": []}

    def listen(label: str, engine: Engine) -> None:
        def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
            statements[label].append(statement)

        event.listen(engine, "before_cursor_execute", record)

    listen("read", world.read_engine)
    listen("write", world.engine)
    checked_out: dict[str, int] = {}
    build = outbound_module.build_dsn

    def watching(*args: Any, **kwargs: Any) -> bytes | None:
        for label, engine in (("read", world.read_engine), ("write", world.engine)):
            assert isinstance(engine.pool, QueuePool)
            checked_out[label] = engine.pool.checkedout()
            statements[label].append("-- the report is built --")
        return build(*args, **kwargs)

    monkeypatch.setattr(outbound_module, "build_dsn", watching)

    keys = _relay(world)._generate_dsn(row_id, [(NOBODY, "550 no")])

    assert keys == [_inbox_key(world.factory)]
    assert checked_out == {"read": 0, "write": 0}, "a connection was out while the report was built"
    before = {
        label: seen[: seen.index("-- the report is built --")] for label, seen in statements.items()
    }
    # (The queued message is read as its header block, ``mime_head``, and its body, a row
    # of ``blob_data``; the old column of a row of the previous release's form is the other name)
    queued_bytes = ("outbound_message.mime_head", "outbound_message.mime_blob")

    def reads_the_queued_message(statement: str) -> bool:
        return any(column in statement for column in queued_bytes)

    assert any(reads_the_queued_message(s) for s in before["read"]), "not read here"
    assert any("blob_data" in statement for statement in before["read"]), "its body: not read here"
    assert before["write"] == [], "the write engine was used before the report was built"
    assert not any(reads_the_queued_message(s) for s in statements["write"])


def test_the_reports_own_reading_is_made_before_its_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report is read for delivery (the parse, the iMIP probes, OOF's guards) once it is built,
    with no transaction open: the write transaction only stores what that reading made. (``deliver``
    read it inside the transaction, as it did every message.)"""
    row_id = _queue(world.factory, [NOBODY], _original(2_000))
    inbox = _inbox_key(world.factory)
    open_when_read: list[bool] = []
    read = reading_module.read_tree  # (the reading of a message: ``parse_message`` is one)

    def watching(raw: bytes, *args: Any, **kwargs: Any) -> Any:
        open_when_read.append(probe.write_transaction_open())
        return read(raw, *args, **kwargs)

    monkeypatch.setattr(reading_module, "read_tree", watching)

    with lock_probe() as probe:
        keys = _relay(world)._generate_dsn(row_id, [(NOBODY, "550 no")])

    assert keys == [inbox] and len(_inbox(world.factory)) == 1
    assert open_when_read == [False], "(write transaction open, at each reading of the report)"
    assert _phases(probe) == ["_generate_dsn"], "one write transaction, to store it"


@pytest.mark.parametrize(
    "case", ["the row is gone", "the row has no mailbox", "the failed message is automatic"]
)
def test_a_bounce_that_has_no_report_to_make_is_quiet(world: World, case: str) -> None:
    """The cases where nothing is delivered, and nothing raised (as in the one transaction)."""
    if case == "the row is gone":
        row_id = _queue(world.factory, [NOBODY], _original(2_000)) + 1000
    elif case == "the row has no mailbox":
        row_id = _queue(world.factory, [NOBODY], _original(2_000), owner=None)
    else:
        auto = b"From: a@example.com\r\nAuto-Submitted: auto-replied\r\n\r\nI am away.\r\n"
        row_id = _queue(world.factory, [NOBODY], auto)

    assert _relay(world)._generate_dsn(row_id, [(NOBODY, "550 no")]) == []

    assert _inbox(world.factory) == []


# --------------------------------------------------------------------------- #
# 4. Other writers during a bounce
# --------------------------------------------------------------------------- #


def _other_writers(world: World) -> list[Callable[[], str]]:
    """A delivery, a send and a direct write, each for a thread of its own: three writers that
    need the database's one write lock and give up after its 5 s timeout."""

    def direct_write() -> str:
        with session_scope(world.factory) as session:
            user = user_by_address(session, BOB)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address="robert@example.com"))
        return "written"

    def small_delivery() -> str:
        note = b"From: o@remote.example\r\nTo: bob@example.com\r\nSubject: hi\r\n\r\nhello\r\n"
        with session_scope(world.factory) as session:
            deliver(session, _mailbox(session, BOB), note)
        return "delivered"

    def small_send() -> str:
        note = b"From: bob@example.com\r\nTo: carol@remote.example\r\nSubject: hi\r\n\r\nhello\r\n"
        submit_as(world.factory, BOB, note, [REMOTE])
        return "sent"

    return [direct_write, small_delivery, small_send]


async def test_other_writers_are_not_held_up_by_the_bounce_of_a_big_message(world: World) -> None:
    """The first large whole-message parse sleeps 6 s (longer than the 5 s busy timeout). A
    megabyte is refused and bounced; meanwhile a delivery, a send and a direct write, from other
    threads, all succeed. The sleep was the bounce's parse of the original, inside the lock: the
    writers failed after 5 s ("database is locked"). Now nothing parses the original whole."""
    _queue(world.factory, [NOBODY], _original())

    with slow_first_large_parse(6.0) as slow:
        relaying = asyncio.create_task(_relay(world).process_once())
        await _until(lambda: slow.fired or relaying.done(), "the pass to read the original whole")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            *(asyncio.to_thread(writer) for writer in _other_writers(world)),
            return_exceptions=True,
        )
        others_took = time.monotonic() - began
        await relaying

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert not slow.fired, "the original was parsed whole"
    assert len(_inbox(world.factory)) == 1 and len(_inbox(world.factory, BOB)) == 1


async def test_other_writers_get_through_while_a_report_is_being_built(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However long the build takes (a huge header block, a loaded box), nobody waits for it: the
    pass is parked in the build until a delivery, a send and a direct write have each gone
    through. (The build was inside the write transaction: all three failed after 5 s.)"""
    _queue(world.factory, [NOBODY], _original(2_000))
    building, writers_done = threading.Event(), threading.Event()
    build = outbound_module.build_dsn

    def parked_build(*args: Any, **kwargs: Any) -> bytes | None:
        building.set()
        writers_done.wait(15)
        return build(*args, **kwargs)

    monkeypatch.setattr(outbound_module, "build_dsn", parked_build)

    relaying = asyncio.create_task(_relay(world).process_once())
    await _until(building.is_set, "the pass to reach the build")
    began = time.monotonic()
    try:
        outcomes = await asyncio.gather(
            *(asyncio.to_thread(writer) for writer in _other_writers(world)),
            return_exceptions=True,
        )
    finally:
        writers_done.set()
    others_took = time.monotonic() - began
    await relaying

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert len(_inbox(world.factory)) == 1 and len(_inbox(world.factory, BOB)) == 1


# --------------------------------------------------------------------------- #
# 5. Rows that change under the relay
# --------------------------------------------------------------------------- #


async def test_a_row_settled_by_another_pass_meanwhile_is_neither_settled_nor_bounced_twice(
    world: World,
) -> None:
    """Two passes over one row: the first has read it (the recipient is pending) and is at the far
    end when the second runs to the end, refuses the recipient and bounces it. When the first gets
    its verdict, the recipient is already FAILED: its settlement leaves the row as the second made
    it (the first verdict stays, the second's is not merged) and no second report is made. The
    guard is the settlement's own, inside its write transaction; reading through the read-only
    engine does not touch it."""
    row_id = _queue(world.factory, [NOBODY], _original(2_000))
    parked, release = asyncio.Event(), asyncio.Event()

    async def late_refusal(
        _envelope_from: str, recipients: list[str], _mime: bytes
    ) -> dict[str, RecipientOutcome]:
        parked.set()
        await release.wait()
        return {
            r: RecipientOutcome(Disposition.PERMANENT, 554, "554 5.7.1 a second verdict")
            for r in recipients
        }

    stale = asyncio.create_task(_relay(world, late_refusal).process_once())
    await asyncio.wait_for(parked.wait(), 20)  # it has read the row: the recipient is pending
    assert await _relay(world).process_once() == 0  # refused, settled, bounced
    settled = _row(world.factory, row_id)
    assert settled.state == OutboundState.FAILED and len(_inbox(world.factory)) == 1

    release.set()
    assert await stale == 0

    after = _row(world.factory, row_id)
    assert after.state == OutboundState.FAILED
    assert after.status == settled.status
    assert after.status[NOBODY] == {
        "state": "failed",
        "code": 550,
        "diag": "550 5.1.1 no such user",
    }
    assert after.last_error == "550 5.1.1 no such user"
    assert len(_inbox(world.factory)) == 1, "the failure was bounced twice"


def test_a_row_that_goes_while_its_report_is_built_gets_no_report(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report is built between the read and the write, with no transaction open. If the row
    is deleted in that window the report is not delivered: the answer the one transaction gave
    when the row was gone before it began, which the write transaction now asks again."""
    row_id = _queue(world.factory, [NOBODY], _original(2_000))
    build = outbound_module.build_dsn

    def deleting(*args: Any, **kwargs: Any) -> bytes | None:
        with session_scope(world.factory) as session:  # another writer, in the window
            row = session.get(OutboundMessage, row_id)
            assert row is not None
            session.delete(row)
        return build(*args, **kwargs)

    monkeypatch.setattr(outbound_module, "build_dsn", deleting)

    assert _relay(world)._generate_dsn(row_id, [(NOBODY, "550 no")]) == []

    assert _inbox(world.factory) == []
    with session_scope(world.factory) as session:
        assert session.get(OutboundMessage, row_id) is None


# --------------------------------------------------------------------------- #
# 6. main() wires it
# --------------------------------------------------------------------------- #


@pytest.mark.filterwarnings("ignore::aiohttp.web_app.NotAppKeyWarning")  # main()'s own _app[...]
async def test_main_gives_the_relay_the_one_read_only_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``main()`` builds the read-only engine once, for EAS, the web, the SMTP handlers and the
    relay: the factory the relay gets is the SMTP handlers' own, and its sessions cannot write."""
    for name in ("TLS_CERT", "TLS_KEY", "WEB_PORT", "SMARTHOST"):
        monkeypatch.delenv(f"PYEXCHANGE_{name}", raising=False)
    for name, value in {
        "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'main.db'}",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "0",
    }.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    made: dict[str, dict[str, Any]] = {}

    class SpyInbound(InboundHandler):
        def __init__(self, factory: sessionmaker[Session], **kwargs: Any) -> None:
            made["inbound"] = kwargs
            super().__init__(factory, **kwargs)

    class SpyRelay(OutboundRelay):
        def __init__(self, factory: sessionmaker[Session], sender: Any, **kwargs: Any) -> None:
            made["relay"] = kwargs
            super().__init__(factory, sender, **kwargs)

    monkeypatch.setattr(server_main, "InboundHandler", SpyInbound)
    monkeypatch.setattr(server_main, "OutboundRelay", SpyRelay)
    captured: list[Any] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    try:
        await app.on_startup[-1](app)  # the SMTP hook of main(): it starts the relay
        reader = made["relay"].get("read_factory")
        assert reader is not None, "the relay was built without the read-only factory"
        assert reader is made["inbound"]["read_factory"]
        with reader() as session, pytest.raises(OperationalError, match="readonly"):
            session.execute(text("CREATE TABLE written_by_the_relay (x INTEGER)"))
    finally:
        for callback in app.on_cleanup:
            await callback(app)
