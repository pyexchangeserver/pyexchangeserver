"""SMTP submission prepares before its write transaction.

An authenticated message (the MSA on 587 and 465, and AUTH on port 25) used to be handled by
``submit_as`` inside one write transaction: ``BEGIN IMMEDIATE`` at its first statement, held
through the identity gate, the whole-message parses of ``submit()`` and the stores. Every other
writer waited for it and gave up at the 5 s busy timeout.
Now ``submit_as`` reads who the caller is (through the read-only engine when it is given one),
prepares the message with no session, and a short write transaction checks that the caller's
addresses are still what they were and stores the rows. The whole of it runs inside the
large-message slot. These tests pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* that nothing large runs inside a write transaction, over a real SMTP session on each of the three
  ports, and that the message is read once for its local copies, outside it;
* that other writers (a second sender, mail arriving from outside, a direct write) are not held up
  by a submission whose preparation is slow on purpose;
* the races: the caller's aliases changed between the phases (the message is gated again, with a
  line in the journal), a recipient who became local;
* the slot: taken, waiting if it must, before the first transaction and held to the end of the
  commit; never waited for inside a transaction; given back however the submission ends;
* the wiring: both handlers hand ``submit_as`` the read factory ``__main__`` builds, and the read
  goes through it (one write transaction, not two);
* the sign-in check (``SmtpAuthenticator``) and the MAIL FROM gate (``sender_authorized``), which
  only read, go through the read factory too: with another thread holding the write lock, each is
  answered at once, on 587, 465 and port 25, as ``main()`` wires them;
* that what is stored and queued is what ``submit_as`` stored and queued before (a copy of its old
  body is the reference), over messages of every shape that matters.

Names the change adds are used where they are needed, so that each test fails by itself on the code
before it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple

import aiosmtplib
import pytest
import pytest_asyncio
import trustme
from aiohttp import web
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.content.headerguard import SMTP_POLICY, parse_bytes
from pyexchangeserver.content.mime import header_section
from pyexchangeserver.smtp import auth as auth_module
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import msa as msa_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.auth import SmtpAuthenticator, submit_as
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import (
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    UserAddress,
    add_alias,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    remove_alias,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

ALICE = "alice@example.com"
ALICE_ALIAS = "ali@example.com"
BOB = "bob@example.com"
DORA = "dora@example.com"
FRANK = "frank@example.com"
CAROL = "carol@remote.example"
ERIN = "erin@remote.example"
PASSWORD = "pw"
LOGGER = "pyexchangeserver.smtp.auth"

#: Just over 1 MiB once it is a message: a photo of this many random bytes, base64 adds a third.
PHOTO = 780_000

ROLES = ("587", "465", "25")


# --------------------------------------------------------------------------- #
# The world: the three listeners, built as __main__ builds them
# --------------------------------------------------------------------------- #


@dataclass
class Database:
    url: str
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]


@dataclass
class World(Database):
    """The database and, on top of it, the three listeners."""

    ports: dict[str, int]
    client_ctx: ssl.SSLContext


def _provision(factory: sessionmaker[Session]) -> None:
    """Alice (with an alias), Bob and Dora, who lets Alice send on her behalf."""
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        session.add(UserAddress(user_id=alice.id, address=ALICE_ALIAS))
        create_user(session, BOB, PASSWORD, display_name="Bob")
        dora = create_user(session, DORA, PASSWORD, display_name="Dora")
        assert dora.mailbox is not None
        set_delegate(session, dora.mailbox, alice, can_send_on_behalf=True)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    """A file database with the write engine and the read-only engine over it, as ``__main__``
    makes them."""
    url = f"sqlite+pysqlite:///{tmp_path / 'smtp.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    read_engine = create_read_only_engine(url)
    try:
        yield Database(url, engine, factory, read_engine, create_read_session_factory(read_engine))
    finally:
        read_engine.dispose()
        engine.dispose()


@pytest_asyncio.fixture
async def world(database: Database) -> AsyncIterator[World]:
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    msa = MsaHandler(database.factory, read_factory=database.read_factory)
    mx = InboundHandler(database.factory, read_factory=database.read_factory)
    loop = asyncio.get_running_loop()
    servers = {
        "587": await loop.create_server(
            submission_smtp_factory(msa, server_ctx), host="127.0.0.1", port=0
        ),
        "465": await loop.create_server(
            implicit_tls_smtp_factory(msa), host="127.0.0.1", port=0, ssl=server_ctx
        ),
        "25": await loop.create_server(
            _inbound_smtp_factory(mx, server_ctx, SmtpAuthenticator(database.read_factory)),
            host="127.0.0.1",
            port=0,
        ),
    }
    try:
        yield World(
            database.url,
            database.engine,
            database.factory,
            database.read_engine,
            database.read_factory,
            {role: server.sockets[0].getsockname()[1] for role, server in servers.items()},
            client_ctx,
        )
    finally:
        for server in servers.values():
            server.close()
        for server in servers.values():
            await server.wait_closed()


def _client(world: World | ServedMain, role: str) -> aiosmtplib.SMTP:
    """A client for one listener: implicit TLS on the 465 role, STARTTLS on the other two."""
    port = world.ports[role]
    if role == "465":
        return aiosmtplib.SMTP(
            hostname="127.0.0.1", port=port, use_tls=True, tls_context=world.client_ctx
        )
    return aiosmtplib.SMTP(
        hostname="127.0.0.1", port=port, start_tls=True, tls_context=world.client_ctx
    )


async def _send(
    world: World,
    role: str,
    raw: bytes,
    recipients: list[str],
    *,
    user: str = ALICE,
    sender: str | None = None,
) -> None:
    """An authenticated submission: STARTTLS (or TLS from the first byte), AUTH, one message."""
    async with _client(world, role) as client:
        await client.ehlo()
        await client.auth_plain(user, PASSWORD)
        await client.sendmail(sender or user, recipients, raw)


async def _arrive(world: World, raw: bytes, recipient: str) -> None:
    """Mail from outside to port 25: no AUTH, no TLS."""
    async with aiosmtplib.SMTP(hostname="127.0.0.1", port=world.ports["25"], start_tls=False) as c:
        await c.sendmail("olivia@remote.example", [recipient], raw)


# --------------------------------------------------------------------------- #
# Messages and rows
# --------------------------------------------------------------------------- #


def _mail(
    *,
    photo: int = PHOTO,
    from_: str = ALICE,
    to: str = BOB,
    cc: str | None = CAROL,
    subject: str = "Photos",
    stamped: bool = False,
    headers: tuple[tuple[str, str], ...] = (),
) -> bytes:
    """What a desktop mail program sends: a line of text and a photo of random bytes."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    if cc is not None:
        message["Cc"] = cc
    message["Subject"] = subject
    for name, value in headers:
        message[name] = value
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = f"<{subject.replace(' ', '-').lower()}@example.com>"
    message.set_content("The photo is attached.\n")
    if photo:
        message.add_attachment(
            random.Random(3).randbytes(photo),
            maintype="image",
            subtype="jpeg",
            filename="IMG_0001.jpg",
        )
    return message.as_bytes()


def _plain(label: str, size: int, *, sender: str = ALICE, to: str = BOB) -> bytes:
    """A message of ``size`` bytes with no MIME structure (a header and text lines): SMTP's header
    check reads none of it, so the first large parse of it is the submission's."""
    head = (
        f"From: {sender}\r\nTo: {to}\r\nSubject: {label}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <{label}@example.com>\r\n"
        "Content-Type: text/plain; charset=us-ascii\r\n\r\n"
    ).encode("ascii")
    lines, rest = divmod(size - len(head), 78)
    return head + (b"x" * 76 + b"\r\n") * lines + b"x" * rest


def _outbound(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here, kept by the row: the rows are used after the session)
        return rows


def _items(
    factory: sessionmaker[Session], address: str, role: SpecialFolder = SpecialFolder.INBOX
) -> list[dict[str, Any]]:
    """The items of a folder as plain data: subject, attachment names, the raw MIME."""
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        rows = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [
            {
                "subject": item.subject,
                "attachments": sorted(a.name for a in item.attachments),
                "mime": item.mime_blob or b"",
            }
            for item in rows
        ]


def _header(raw: bytes, name: str) -> str:
    return str(parse_bytes(header_section(raw), SMTP_POLICY)[name])


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# 1. No large work inside a write transaction
# --------------------------------------------------------------------------- #


@contextmanager
def watching_readings(
    monkeypatch: pytest.MonkeyPatch, write_transaction_open: Callable[[], bool]
) -> Iterator[list[bool]]:
    """Each reading of a message for a copy (``submission.prepare_delivery``) as whether a write
    transaction was open when it began."""
    original = submission.prepare_delivery
    readings: list[bool] = []

    def watched(raw: bytes, **kwargs: Any) -> Any:
        readings.append(write_transaction_open())
        return original(raw, **kwargs)

    monkeypatch.setattr(submission, "prepare_delivery", watched)
    yield readings


@pytest.mark.parametrize("role", ROLES)
async def test_a_large_submission_runs_nothing_large_inside_a_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """A megabyte of photo, one local recipient, one remote and one only on the envelope (a blind
    copy), through each listener. The wire copy is read once, for Bob's copy, before the
    transaction: before the change it was read inside it, and so was everything else."""
    with (
        lock_probe() as probe,
        watching_readings(monkeypatch, probe.write_transaction_open) as read,
    ):
        await _send(world, role, _mail(), [BOB, CAROL, ERIN])

    probe.assert_nothing_inside_lock()
    assert read == [False], "(a write transaction open) at each reading of the wire copy"
    (row,) = _outbound(world.factory)
    assert row.envelope_from == ALICE and json.loads(row.envelope_to) == [CAROL, ERIN]
    assert len(row.mime_blob) >= 1024 * 1024
    (copy,) = _items(world.factory, BOB)
    assert copy["attachments"] == ["IMG_0001.jpg"]
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == [], "an SMTP client keeps its own"


async def test_a_submission_to_remote_recipients_only_reads_no_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is stored for a message that is only relayed, so it is not read for a copy."""
    with (
        lock_probe() as probe,
        watching_readings(monkeypatch, probe.write_transaction_open) as read,
    ):
        await _send(world, "587", _mail(to=CAROL, cc=None), [CAROL, ERIN])

    probe.assert_nothing_inside_lock()
    assert read == []
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [CAROL, ERIN]


def test_without_a_read_factory_submit_as_reads_through_the_write_factory(
    database: Database,
) -> None:
    """``submit_as(factory, ...)`` alone is what every caller did: the look-up takes the write lock
    for a moment and is over before the message is prepared, so the preparation is still outside
    the transaction that stores. With the read-only engine the look-up takes no write lock."""
    with lock_probe() as probe:
        submit_as(database.factory, ALICE, _mail(), [BOB, CAROL])
    probe.assert_nothing_inside_lock()
    assert len(probe.transactions) == 2, "the look-up, then the commit"

    with lock_probe() as probe:
        submit_as(
            database.factory,
            ALICE,
            _mail(subject="again"),
            [BOB, CAROL],
            read_factory=database.read_factory,
        )
    probe.assert_nothing_inside_lock()
    assert len(probe.transactions) == 1, "only the commit asks for the write lock"
    assert len(_outbound(database.factory)) == 2 and len(_items(database.factory, BOB)) == 2


def _checked_out(engine: Engine) -> int:
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


async def test_no_connection_is_held_while_a_submission_is_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read session is closed before the work starts and the write transaction is not yet open:
    while the message is prepared neither engine has a connection checked out (a read snapshot held
    through a long parse would stop every checkpoint)."""
    original = submission._prepare_for_transmission
    checked_out: list[tuple[int, int]] = []

    def look(raw: bytes, sender_domain: str) -> Any:
        checked_out.append((_checked_out(world.engine), _checked_out(world.read_engine)))
        return original(raw, sender_domain)

    monkeypatch.setattr(submission, "_prepare_for_transmission", look)
    await asyncio.to_thread(
        submit_as, world.factory, ALICE, _mail(), [BOB, CAROL], read_factory=world.read_factory
    )
    assert checked_out == [(0, 0)], "(write engine, read engine)"


# --------------------------------------------------------------------------- #
# 2. Other writers during a slow preparation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("role", ["587", "25"])
async def test_other_writers_are_not_held_up_by_a_slow_submission(world: World, role: str) -> None:
    """The first large parse of a megabyte submission sleeps 6 s (longer than the 5 s busy timeout).
    Meanwhile a second user's send (sign-in, MAIL FROM and DATA each write), mail arriving from
    outside and a direct write from another thread all succeed at once. Before the change the sleep
    was inside the lock and each of them failed after 5 s ("database is locked")."""

    def direct_write() -> str:
        with session_scope(world.factory) as session:
            user = user_by_address(session, BOB)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address="robert@example.com"))
        return "written"

    with slow_first_large_parse(6.0) as slow:
        sending = asyncio.create_task(_send(world, role, _plain("big", 1_100_000), [BOB, CAROL]))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            _send(world, "587", _plain("small", 2_000, sender=DORA), [CAROL], user=DORA),
            _arrive(world, _plain("outside", 2_000, sender="olivia@remote.example"), DORA),
            asyncio.to_thread(direct_write),
            return_exceptions=True,
        )
        others_took = time.monotonic() - began
        still_preparing = not sending.done()
        await sending

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert still_preparing, "the others finished only after the large submission had been prepared"
    assert len(_items(world.factory, BOB)) == 1 and len(_items(world.factory, DORA)) == 1
    assert len(_outbound(world.factory)) == 2


# --------------------------------------------------------------------------- #
# 3. Races between the phases
# --------------------------------------------------------------------------- #


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first submission, right after it has prepared its
    wire bytes: between the phases. Before the change that moment was inside the write transaction,
    where a write from ``action`` waits for the lock its own submission holds. Yields the list of
    preparations so far."""
    original = submission._prepare_for_transmission
    calls: list[int] = []

    def wrapper(raw: bytes, sender_domain: str) -> Any:
        result = original(raw, sender_domain)
        calls.append(len(raw))
        if len(calls) == 1:
            action()
        return result

    monkeypatch.setattr(submission, "_prepare_for_transmission", wrapper)
    yield calls


@pytest.mark.parametrize(
    ("alias", "change", "from_after"),
    [
        pytest.param(ALICE_ALIAS, "removed", ALICE, id="an alias removed"),
        pytest.param("late@alias.test", "added", "late@alias.test", id="an alias added"),
    ],
)
async def test_a_callers_aliases_changed_between_the_phases_are_gated_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    alias: str,
    change: str,
    from_after: str,
) -> None:
    """The message says it is From an alias. The gate decided on the aliases Alice had when the
    message was prepared; at the commit her identity reads differently, and the message is gated
    again: what is stored is what a submission made at the commit would store, and its envelope
    sender follows. The journal says that the work was done again inside the transaction, and
    why."""
    caplog.set_level(logging.INFO, logger=LOGGER)

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                user = user_by_address(session, ALICE)
                assert user is not None
                add_alias(session, user, alias)

    with after_the_first_preparation(monkeypatch, change_the_alias) as calls:
        await _send(world, "587", _mail(from_=alias, stamped=True), [BOB, CAROL], sender=ALICE)

    assert len(calls) == 2, "prepared once more, in the transaction"
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "SMTP submission is prepared again inside its transaction: the caller's addresses "
        "changed since they were read"
    ]
    (row,) = _outbound(world.factory)
    assert _header(row.mime_blob, "From") == from_after
    assert row.envelope_from == from_after
    (copy,) = _items(world.factory, BOB)
    assert copy["mime"] == row.mime_blob


async def test_a_recipient_who_became_local_between_the_phases_is_delivered_to(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which recipients are local is worked out at the commit, from the database as it stands: a
    mailbox made after the message was prepared (for no copy, as nobody was local) gets it, and
    nothing is queued for relay."""

    def create_frank() -> None:
        with session_scope(world.factory) as session:
            create_user(session, FRANK, PASSWORD)

    raw = _mail(to=FRANK, cc=None, photo=50_000, stamped=True)
    with after_the_first_preparation(monkeypatch, create_frank) as calls:
        await _send(world, "587", raw, [FRANK])

    assert len(calls) == 1
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [] and row.state == OutboundState.SENT
    # (the row of a send with nobody to relay to is the ClientId record and holds no second copy of
    # the message, which was this test's stand-in for the wire bytes)
    assert row.mime_blob == b""
    (copy,) = _items(world.factory, FRANK)
    assert copy["mime"] == submission.prepare_submission(raw, sender=ALICE).wire_mime


def test_an_address_that_resolves_to_nobody_is_the_same_error_as_ever(database: Database) -> None:
    """The submitter is looked up first, in the read and again in the write; the error is the
    LookupError ``submit_as`` always raised (the SMTP server answers 500), and nothing is stored."""
    with pytest.raises(LookupError, match="has no mailbox"):
        submit_as(
            database.factory,
            "ghost@example.com",
            _mail(),
            [BOB],
            read_factory=database.read_factory,
        )
    assert _outbound(database.factory) == [] and _items(database.factory, BOB) == []


# --------------------------------------------------------------------------- #
# 4. The large-message slot
# --------------------------------------------------------------------------- #


class SlotTake(NamedTuple):
    at: float
    size: int
    wait: bool


@dataclass
class SlotTimeline:
    """Every slot taken and given back since it was made, on the monotonic clock the lock probe
    uses for its write transactions."""

    takes: list[SlotTake]
    gives: list[float]


def _watch_slots(monkeypatch: pytest.MonkeyPatch) -> SlotTimeline:
    keeper = submission._keeper
    timeline = SlotTimeline([], [])
    take, give_back = keeper.take, keeper.give_back

    def watched_take(size: int, *, wait: bool) -> bool:
        timeline.takes.append(SlotTake(time.monotonic(), size, wait))
        return take(size, wait=wait)

    def watched_give_back() -> None:
        timeline.gives.append(time.monotonic())
        give_back()

    monkeypatch.setattr(keeper, "take", watched_take)
    monkeypatch.setattr(keeper, "give_back", watched_give_back)
    return timeline


def _one_small_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """One slot, which a few tens of KiB fill, so that no megabyte is needed."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)


@pytest.mark.parametrize("read_only", [True, False], ids=["read-only engine", "write factory"])
async def test_a_large_submission_takes_its_slot_before_any_transaction_and_holds_it_to_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, read_only: bool
) -> None:
    """The whole of ``submit_as`` is inside the slot: taken, waiting if it must, before the read,
    and given back after the commit has returned. Nothing waits for a slot inside a transaction."""
    _one_small_slot(monkeypatch)
    timeline = _watch_slots(monkeypatch)
    keywords: dict[str, Any] = {"read_factory": world.read_factory} if read_only else {}

    with lock_probe() as probe:
        await asyncio.to_thread(
            submit_as, world.factory, ALICE, _plain("held", 60_000), [BOB, CAROL], **keywords
        )

    assert len(timeline.takes) == 1, f"{len(timeline.takes)} slots taken: it should be one"
    (take,) = timeline.takes
    first, last = probe.transactions[0], probe.transactions[-1]
    assert take.wait is True
    assert take.at <= first.acquired_at, "the slot was taken inside a write transaction"
    assert last.released_at is not None and timeline.gives
    assert timeline.gives[0] >= last.released_at, "…and given back before the commit had returned"


async def test_a_large_submission_waits_for_its_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the one slot held by someone else, a large submission waits for it before it opens any
    transaction: another writer goes through meanwhile (inside one it would have held the write
    lock for up to ``LARGE_SEND_WAIT``, 120 s)."""
    _one_small_slot(monkeypatch)
    caplog.set_level(logging.INFO, logger=submission.logger.name)

    def direct_write() -> None:
        with session_scope(world.factory) as session:
            user = user_by_address(session, BOB)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address="robert@example.com"))

    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        with lock_probe() as probe:
            waiting = asyncio.create_task(
                asyncio.to_thread(
                    submit_as,
                    world.factory,
                    ALICE,
                    _plain("waiting", 60_000),
                    [BOB, CAROL],
                )
            )
            await _until(
                lambda: any(
                    "waits for a large-send slot" in r.getMessage() for r in caplog.records
                ),
                "the large submission to wait for the slot",
                timeout=10,
            )
            began = time.monotonic()
            await asyncio.to_thread(direct_write)
            assert time.monotonic() - began < 4.0, "the write waited for the submission's lock"
            assert not waiting.done()
            assert len(probe.transactions) == 1, "the waiting submission has begun no transaction"
    finally:
        held.__exit__(None, None, None)
    await waiting
    assert len(_outbound(world.factory)) == 1


async def test_the_slot_is_given_back_however_the_submission_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sent, refused for its submitter, or failed while it is stored: the one slot is free again
    each time (a leaked slot would hold the next large submission for ``LARGE_SEND_WAIT``)."""
    _one_small_slot(monkeypatch)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    timeline = _watch_slots(monkeypatch)

    def run(identity: str, label: str) -> None:
        submit_as(
            world.factory,
            identity,
            _plain(label, 60_000, to=BOB),
            [BOB],
            read_factory=world.read_factory,
        )

    run(ALICE, "sent")
    with pytest.raises(LookupError):
        run("ghost@example.com", "ghost")
    original = auth_module.commit_submission

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the commit failed (a test)")

    monkeypatch.setattr(auth_module, "commit_submission", fail)
    with pytest.raises(RuntimeError, match="the commit failed"):
        run(ALICE, "fails")
    monkeypatch.setattr(auth_module, "commit_submission", original)

    began = time.monotonic()
    run(ALICE, "next")
    assert time.monotonic() - began < 3.0, "the next large submission waited for a leaked slot"
    assert len(timeline.takes) == 4 and len(timeline.gives) == 4
    assert len(_outbound(world.factory)) == 2
    assert len(_items(world.factory, BOB)) == 2, "the failed submission left nothing behind"


# --------------------------------------------------------------------------- #
# 5. The wiring
# --------------------------------------------------------------------------- #


async def test_both_handlers_give_submit_as_the_read_factory(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, object]] = []
    # (the handlers run the steps of ``submit_as`` now: the wait for a
    # large-message slot is made on the event loop, between its steps)
    real = msa_module.submit_as_steps

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(("read_factory", kwargs.get("read_factory")))
        return real(*args, **kwargs)

    monkeypatch.setattr(msa_module, "submit_as_steps", spy)
    monkeypatch.setattr(inbound_module, "submit_as_steps", spy)
    for role in ROLES:
        await _send(world, role, _plain(f"via-{role}", 2_000), [CAROL])
    assert seen == [("read_factory", world.read_factory)] * 3
    assert len(_outbound(world.factory)) == 3


@dataclass
class ServedMain:
    """``main()``'s SMTP listeners, running: what it built them with and where they listen."""

    factory: sessionmaker[Session]
    made: dict[str, dict[str, Any]]
    ports: dict[str, int]
    client_ctx: ssl.SSLContext


@asynccontextmanager
async def serving_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[ServedMain]:
    """``main()``'s app with the hook that starts its SMTP listeners run for real: the port-25 role,
    the submission role and the implicit-TLS role, each on a loopback port the OS chose, over a
    database of its own with the users of :func:`_provision`. ``factory`` is a write factory the
    test makes on that database; ``made`` the keywords the two handlers were built with."""
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", "127.0.0.1")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    leaf.cert_chain_pems[0].write_to_path(cert)
    leaf.private_key_pem.write_to_path(key)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    for name, value in {
        "DATABASE_URL": url,
        "TLS_CERT": str(cert),
        "TLS_KEY": str(key),
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "0",
        "SMTP_MX_AUTH": "1",  # exercise the optional port-25 sign-in and its MAIL FROM gate
        "MSA_HOST": "127.0.0.1",
        "MSA_SUBMISSION_PORT": "0",
        "MSA_SMTPS_PORT": "0",
    }.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.delenv("PYEXCHANGE_WEB_PORT", raising=False)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)

    made: dict[str, dict[str, Any]] = {}

    class SpyInbound(InboundHandler):
        def __init__(self, factory: sessionmaker[Session], **kwargs: Any) -> None:
            made["inbound"] = kwargs
            super().__init__(factory, **kwargs)

    class SpyMsa(MsaHandler):
        def __init__(self, factory: sessionmaker[Session], **kwargs: Any) -> None:
            made["msa"] = kwargs
            super().__init__(factory, **kwargs)

    monkeypatch.setattr(server_main, "InboundHandler", SpyInbound)
    monkeypatch.setattr(server_main, "MsaHandler", SpyMsa)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    engine = create_db_engine(url)  # main() has made the schema
    factory = create_session_factory(engine)
    _provision(factory)
    try:
        await app.on_startup[-1](app)  # the SMTP hook of main()
        yield ServedMain(
            factory,
            made,
            {
                "25": app["smtp_servers"][0].sockets[0].getsockname()[1],
                "587": app["msa_submission_servers"][0].sockets[0].getsockname()[1],
                "465": app["msa_smtps_servers"][0].sockets[0].getsockname()[1],
            },
            client_ctx,
        )
    finally:
        for callback in app.on_cleanup:
            await callback(app)
        engine.dispose()


@pytest.mark.filterwarnings("ignore::aiohttp.web_app.NotAppKeyWarning")  # main()'s own _app[...]
async def test_main_gives_both_handlers_the_one_read_only_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``main()`` builds the read-only engine once, for EAS, the web and the two SMTP handlers: the
    factory both handlers get makes sessions that cannot write."""
    async with serving_main(monkeypatch, tmp_path) as served:
        reader = served.made["msa"]["read_factory"]
        assert reader is not None and served.made["inbound"]["read_factory"] is reader
        with reader() as session, pytest.raises(OperationalError, match="readonly"):
            session.execute(text("CREATE TABLE written_by_a_reader (x INTEGER)"))


# --------------------------------------------------------------------------- #
# 6. The sign-in and the MAIL FROM gate read through the read factory
# --------------------------------------------------------------------------- #


def _hold_the_write_lock(
    factory: sessionmaker[Session], started: threading.Event, release: threading.Event
) -> None:
    with session_scope(factory) as session:
        session.execute(text("SELECT 1"))  # the first statement is BEGIN IMMEDIATE
        started.set()
        release.wait(30)


@asynccontextmanager
async def another_writer_holds_the_lock(factory: sessionmaker[Session]) -> AsyncIterator[None]:
    """For the length of the block a thread of this process holds the database's one write lock, as
    a long write does (a rule's forward during a delivery, before it was moved out of the
    transaction)."""
    started, release = threading.Event(), threading.Event()
    holder = asyncio.create_task(asyncio.to_thread(_hold_the_write_lock, factory, started, release))
    try:
        assert await asyncio.to_thread(started.wait, 20), "the other writer never took the lock"
        yield
    finally:
        release.set()
        await holder


@pytest.mark.parametrize(
    ("role", "login", "password", "code"),
    [
        pytest.param("587", ALICE, "not the password", 535, id="a wrong password on 587"),
        pytest.param("587", "ghost@example.com", PASSWORD, 535, id="an unknown user on 587"),
        pytest.param("587", ALICE, PASSWORD, 235, id="the right password on 587"),
        pytest.param("25", ALICE, PASSWORD, 235, id="the right password on port 25"),
    ],
)
async def test_sign_in_is_answered_while_another_writer_holds_the_write_lock(
    world: World, role: str, login: str, password: str, code: int
) -> None:
    """The check of a password only reads (a wrong password and an unknown user are checked as
    well, without a write). Through the write factory its first statement asked for the write
    lock and waited out the 5 s busy timeout: whenever a long write was in progress a client's
    sign-in was answered with a 500, a refusal included (not a 535)."""
    async with another_writer_holds_the_lock(world.factory):
        began = time.monotonic()
        async with _client(world, role) as client:
            await client.ehlo()
            if code == 235:
                assert (await client.auth_plain(login, password)).code == 235
            else:
                with pytest.raises(aiosmtplib.SMTPAuthenticationError) as refused:
                    await client.auth_plain(login, password)
                assert refused.value.code == code
        took = time.monotonic() - began
    assert took < 3.0, f"the sign-in waited {took:.1f} s for the write lock"


@pytest.mark.parametrize(
    ("role", "address", "code"),
    [
        pytest.param("587", ALICE_ALIAS, 250, id="an owned address on 587 is accepted"),
        pytest.param("25", ALICE_ALIAS, 250, id="an owned address on port 25 is accepted"),
        pytest.param("587", BOB, 553, id="someone else's address on 587 is refused"),
    ],
)
async def test_mail_from_is_answered_while_another_writer_holds_the_write_lock(
    world: World, role: str, address: str, code: int
) -> None:
    """The gate on the envelope sender (RFC 6409 section 6.1) only reads two users. It waited for
    the write lock like the sign-in before it, and was answered with a 500 after 5 s. The client
    signs in first, with no other writer about, so that this is the gate's own wait."""
    async with _client(world, role) as client:
        await client.ehlo()
        await client.auth_plain(ALICE, PASSWORD)
        async with another_writer_holds_the_lock(world.factory):
            began = time.monotonic()
            if code == 250:
                assert (await client.mail(address)).code == 250
            else:
                with pytest.raises(aiosmtplib.SMTPSenderRefused) as refused:
                    await client.mail(address)
                assert refused.value.code == code
            took = time.monotonic() - began
    assert took < 3.0, f"MAIL FROM waited {took:.1f} s for the write lock"


@pytest.mark.parametrize(
    "read_only", [True, False], ids=["read-only factory", "write factory only"]
)
async def test_the_handlers_read_their_sign_in_and_mail_from_through_the_read_factory_given(
    database: Database, read_only: bool
) -> None:
    """Given a read factory the MSA's authenticator and both handlers' MAIL FROM gates take no
    write transaction; given none they take one each, as they always did."""
    keywords: dict[str, Any] = {"read_factory": database.read_factory} if read_only else {}
    msa = MsaHandler(database.factory, **keywords)
    mx = InboundHandler(database.factory, **keywords)
    smtp = SMTP(msa)
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 4242)  # ty: ignore[invalid-assignment]
    session.auth_data = ALICE

    with lock_probe() as probe:
        signed_in = await asyncio.to_thread(
            msa.authenticate,
            smtp,
            session,
            Envelope(),
            "LOGIN",
            LoginPassword(ALICE.encode(), PASSWORD.encode()),
        )
        msa_answer = await msa.handle_MAIL(smtp, session, Envelope(), ALICE_ALIAS, [])
        mx_answer = await mx.handle_MAIL(smtp, session, Envelope(), ALICE_ALIAS, [])

    assert signed_in.success and msa_answer == mx_answer == "250 OK"
    assert len(probe.transactions) == (0 if read_only else 3), (
        "(the sign-in, then each handler's MAIL FROM) write transactions begun"
    )


@pytest.mark.filterwarnings("ignore::aiohttp.web_app.NotAppKeyWarning")  # main()'s own _app[...]
@pytest.mark.parametrize("role", ROLES)
async def test_main_builds_listeners_that_sign_in_and_gate_mail_from_without_the_write_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str
) -> None:
    """Each listener as ``main()`` wires it, with another thread holding the write lock of its
    database: the sign-in and MAIL FROM are answered at once. On the port-25 role the authenticator
    is one ``main()`` builds and the MAIL FROM gate is the MX handler's; on the two submission
    roles both are the MSA's own."""
    async with (
        serving_main(monkeypatch, tmp_path) as served,
        another_writer_holds_the_lock(served.factory),
    ):
        began = time.monotonic()
        async with _client(served, role) as client:
            await client.ehlo()
            assert (await client.auth_plain(ALICE, PASSWORD)).code == 235
            assert (await client.mail(ALICE_ALIAS)).code == 250
        took = time.monotonic() - began
    assert took < 3.0, f"the sign-in and MAIL FROM waited {took:.1f} s for the write lock"


# --------------------------------------------------------------------------- #
# 7. What is stored and queued is what it was
# --------------------------------------------------------------------------- #


def _before_the_item(
    factory: sessionmaker[Session], identity: str, content: bytes, rcpts: list[str]
) -> None:
    """``submit_as`` as it was before the change: the look-up, the identity gate and ``submit()`` in
    one transaction."""
    with session_scope(factory) as db:
        user = user_by_address(db, identity)
        if user is None or user.mailbox is None:
            raise LookupError(f"authenticated user {identity!r} has no mailbox")
        wire = submission.enforce_send_identity(db, user, content)
        submission.submit(db, user.mailbox, wire, recipients=rcpts, save_to_sent=False)


_MINTED = re.compile(rb"(?im)^(Date|Message-ID):[^\r\n]*(\r?\n[ \t][^\r\n]*)*\r?\n")


def _dump(factory: sessionmaker[Session], *, minted: bool) -> dict[str, Any]:
    """Everything a submission leaves behind, as plain data: the relay queue and every folder of the
    three mailboxes, without ids, change numbers or clocks. ``minted``: the messages were sent
    without a Date or a Message-ID, which the server made up (and so are left out here)."""

    def blob(raw: bytes | None) -> bytes:
        return _MINTED.sub(b"", raw or b"") if minted else raw or b""

    out: dict[str, Any] = {
        "outbound": [
            (r.envelope_from, r.envelope_to, str(r.state), blob(r.mime_blob))
            for r in _outbound(factory)
        ]
    }
    with session_scope(factory) as session:
        for address in (ALICE, BOB, DORA):
            user = user_by_address(session, address)
            assert user is not None
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            items = session.scalars(
                select(Item).where(Item.mailbox_id == mailbox.id).order_by(Item.id)
            ).all()
            out[address] = [
                (
                    item.folder.special_role,
                    item.subject,
                    item.message_class,
                    item.size if not minted else None,
                    sorted((int(r.recipient_type), r.email_address) for r in item.recipients),
                    sorted((a.name, a.content_type, a.size) for a in item.attachments),
                    blob(item.mime_blob),
                )
                for item in items
            ]
    return out


def _small_mail(**kwargs: Any) -> bytes:
    return _mail(photo=20_000, **kwargs)


#: name -> (message, envelope recipients, minted). Each is sent by Alice.
SHAPES: dict[str, tuple[bytes, list[str], bool]] = {
    "a photo to a local and a remote recipient": (_small_mail(stamped=True), [BOB, CAROL], False),
    "a blind copy only on the envelope": (
        _small_mail(stamped=True, cc=None),
        [BOB, ERIN, CAROL],
        False,
    ),
    "a Bcc header": (
        _small_mail(stamped=True, headers=(("Bcc", ERIN),)),
        [BOB, ERIN, CAROL],
        False,
    ),
    "no Date and no Message-ID": (_small_mail(), [BOB, CAROL], True),
    "from her alias": (
        _small_mail(from_=f"Ali <{ALICE_ALIAS}>", stamped=True),
        [BOB, CAROL],
        False,
    ),
    "from someone she does not own": (
        _small_mail(from_="boss@remote.example", stamped=True),
        [BOB, CAROL],
        False,
    ),
    "from a mailbox she may send on behalf of": (
        _small_mail(from_=DORA, stamped=True),
        [BOB, DORA, CAROL],
        False,
    ),
    "a forged Sender": (
        _small_mail(stamped=True, headers=(("Sender", "forger@remote.example"),)),
        [BOB, CAROL],
        False,
    ),
    "the same mailbox under two spellings": (
        _small_mail(stamped=True),
        [BOB, "BOB@example.com", CAROL, "Carol@Remote.example"],
        False,
    ),
    "an encoded word that decodes to a line break": (
        _small_mail(stamped=True, subject="=?utf-8?q?two=0D=0Alines?="),
        [BOB, CAROL],
        False,
    ),
    "local recipients only": (_small_mail(stamped=True, cc=None), [BOB, DORA], False),
    "remote recipients only": (_small_mail(stamped=True, to=CAROL, cc=None), [CAROL, ERIN], False),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_submit_as_stores_and_queues_what_it_did_before(
    tmp_path: Path, database: Database, shape: str
) -> None:
    """The same message through the old body and the new function, each into a database of its own
    with the same three users: the same rows, the same bytes on the wire."""
    raw, recipients, minted = SHAPES[shape]
    reference_engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reference.db'}")
    init_schema(reference_engine)
    reference = create_session_factory(reference_engine)
    _provision(reference)
    try:
        _before_the_item(reference, ALICE, raw, recipients)
        submit_as(database.factory, ALICE, raw, recipients, read_factory=database.read_factory)
        assert _dump(database.factory, minted=minted) == _dump(reference, minted=minted)
        assert _outbound(database.factory), "something was queued or sent"
    finally:
        reference_engine.dispose()


def test_a_user_looked_up_by_her_alias_submits_as_herself(database: Database) -> None:
    """``identity`` is whatever address resolves to the submitter, an alias in any case included."""
    submit_as(database.factory, ALICE_ALIAS.upper(), _mail(stamped=True), [BOB])
    (row,) = _outbound(database.factory)
    assert row.envelope_from == ALICE
