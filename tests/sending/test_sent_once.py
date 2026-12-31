"""A send is made once, however often its client sends it.

A client whose send gets no answer in time sends it again. The iPhone does it with the same
ClientId, which EAS checks (Status 118). Mac Mail (EWS CreateItem) keeps the message in its Outbox
and sends it again with nothing to know it by; an SMTP client of the MSA that got no 250 after DATA
sends it again; and the server, which runs with ``handler_cancellation=False``, goes on with the
first request after its client has left, so the recipients got the message twice.

A send whose client gives no id is known by what it is (``pyexchangeserver/smtp/sendkey.py``): the
Message-ID the client wrote, a digest of the message as it sent it (every header, Date included, and
the body; the trace headers a hop adds are left out, as for the inbound check) and of the people
it goes to, per mailbox, for ``SEND_WINDOW``. The key is taken from what the client sent, before the
server stamps anything; it is looked for in the send's write transaction, under the write lock, and
recorded on the send's ``OutboundMessage`` row. A retry is answered as the first send was, and
nothing is made again: no wire message, no local delivery, no Sent copy, no rule send.

These tests pin, at every door that can make a send twice (EAS with no ClientId, EWS CreateItem
SendOnly and SendAndSaveCopy, the MSA on 587, on 465 and authenticated on port 25):

* a retry after the first send committed, and one racing it (both prepared before either commits):
  one send, one Sent copy, and the same answer; the same for a message over the 1 MiB from which a
  send takes a large-message slot; and the fault as it happens in production, a request that goes
  on after its client has left (``handler_cancellation`` off, a real socket), overtaken by its
  retry;
* a user's deliberate second send: made (a new Message-ID; the same Message-ID with another Date,
  another body, other people on the envelope);
* the two ends of the window; a retry whose first send failed: made; a message with no Message-ID:
  not recognised (the server's stamp is another one every time, so nothing in it says it is the
  same send), as the inbound check never suppresses one;
* what is not covered, and why: a message the server composes (a structured t:Message, a response
  object) carries no Message-ID of the client's; a stored draft is consumed by its send (SendItem,
  UpdateItem), so it cannot be sent twice; EAS keeps its ClientId check, and the web its compose id;
* the key itself, where it is recorded, and the migration that adds the record.

Each test says whether it fails on 6e3c896. Names the item adds are imported where they are used,
never at import, so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import socket
import sqlite3
import ssl
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import aiohttp
import aiosmtplib
import pytest
import pytest_asyncio
import sqlalchemy as sa
import trustme
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiosmtplib import SMTPException
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler, implicit_tls_smtp_factory, submission_smtp_factory
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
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
from sending.test_two_slots import (
    _leave_no_trim_behind as _leave_no_trim_behind,  # noqa: F401
)

ALICE = "alice@example.com"
BOB = "bob@example.com"
DORA = "dora@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
PASSWORD = "pw"  # noqa: S105 - test fixture value, not a real credential

#: Argon2 is slow on purpose and every test seeds accounts: they share one hash of the password.
_PW_HASH = hash_password(PASSWORD)

_ROOT = Path(__file__).resolve().parents[2]
#: The revision before this item's: the blob store (M1).
_PREVIOUS_HEAD = "2cff3f343a9d"
_SEND_KEY_REVISION = "76fd026b32a7"


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


# --------------------------------------------------------------------------- #
# The world: the EAS and EWS endpoints, and the three SMTP listeners that take a submission
# --------------------------------------------------------------------------- #


@dataclass
class Rig:
    factory: sessionmaker[Session]
    read_factory: sessionmaker[Session]
    http: Any  # (an aiohttp TestClient, or a ClientSession with the ``base_url`` of a real server)
    ports: dict[str, int]
    tls: ssl.SSLContext
    base_url: str = ""

    @property
    def eas(self) -> EasClient:
        return EasClient(
            self.http,
            username=ALICE,
            password=PASSWORD,
            device_id="phone-1",
            base_url=self.base_url,
        )

    @property
    def ews(self) -> EwsClient:
        return EwsClient(self.http, username=ALICE, password=PASSWORD, base_url=self.base_url)


@pytest_asyncio.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    """Alice (who sends), Bob and Dora (local) on a file database, EAS and EWS on one app, and the
    587, 465 and authenticated-25 listeners, built as ``__main__`` builds them."""
    url = f"sqlite+pysqlite:///{tmp_path / 'sent-once.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address, name in ((ALICE, "Alice"), (BOB, "Bob"), (DORA, "Dora")):
            create_user(session, address, PASSWORD, display_name=name)
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    app = build_eas_app(factory, read_factory=read_factory)
    add_ews_routes(app, factory, read_factory=read_factory)
    http = TestClient(TestServer(app))
    await http.start_server()

    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    msa = MsaHandler(factory, read_factory=read_factory)
    mx = InboundHandler(factory, read_factory=read_factory)
    loop = asyncio.get_running_loop()
    servers = {
        "587": await loop.create_server(
            submission_smtp_factory(msa, server_ctx), host="127.0.0.1", port=0
        ),
        "465": await loop.create_server(
            implicit_tls_smtp_factory(msa), host="127.0.0.1", port=0, ssl=server_ctx
        ),
        "25": await loop.create_server(
            _inbound_smtp_factory(mx, server_ctx, SmtpAuthenticator(read_factory)),
            host="127.0.0.1",
            port=0,
        ),
    }
    try:
        yield Rig(
            factory,
            read_factory,
            http,
            {role: server.sockets[0].getsockname()[1] for role, server in servers.items()},
            client_ctx,
        )
    finally:
        for server in servers.values():
            server.close()
        for server in servers.values():
            await server.wait_closed()
        await http.close()
        read_engine.dispose()
        engine.dispose()


@pytest_asyncio.fixture
async def served(rig: Rig) -> AsyncIterator[Rig]:
    """The rig's database served the way ``web.run_app`` serves it: EAS and EWS on a real socket,
    ``handler_cancellation`` off, so that a request goes on after its client has left (aiohttp's
    test server cancels the handler). The clients are a real ``ClientSession``'s."""
    app = build_eas_app(rig.factory, read_factory=rig.read_factory)
    add_ews_routes(app, rig.factory, read_factory=rig.read_factory)
    runner = web.AppRunner(app, handler_cancellation=False)  # what web.run_app does
    await runner.setup()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    await web.SockSite(runner, listener).start()
    session = aiohttp.ClientSession()
    try:
        yield replace(rig, http=session, base_url=f"http://127.0.0.1:{listener.getsockname()[1]}")
    finally:
        await session.close()
        await runner.cleanup()
        listener.close()


# --------------------------------------------------------------------------- #
# Messages, and what the server holds
# --------------------------------------------------------------------------- #


def mail(
    *,
    subject: str = "Plans",
    message_id: str | None = "<plans-1@example.com>",
    date: str | None = "Mon, 02 Nov 2026 09:00:00 +0000",
    to: str = BOB,
    cc: str | None = CAROL,
    body: str = "Shall we meet on Thursday?",
    extra: Sequence[tuple[str, str]] = (),
) -> bytes:
    """What a mail program sends: its Message-ID and Date written, one local recipient (Bob) and
    one on another server (Carol). ``message_id`` / ``date`` None leave the field out."""
    lines = [f"From: Alice <{ALICE}>", f"To: {to}"]
    if cc is not None:
        lines.append(f"Cc: {cc}")
    lines.append(f"Subject: {subject}")
    if message_id is not None:
        lines.append(f"Message-ID: {message_id}")
    if date is not None:
        lines.append(f"Date: {date}")
    lines.extend(f"{name}: {value}" for name, value in extra)
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", body, ""]
    return "\r\n".join(lines).encode()


def recipients_of(raw: bytes) -> list[str]:
    """The To and Cc addresses of ``raw``: what a mail program puts in RCPT TO."""
    head = raw.split(b"\r\n\r\n", 1)[0].decode()
    wanted = [
        line.split(":", 1)[1]
        for line in head.split("\r\n")
        if line.split(":", 1)[0] in ("To", "Cc")
    ]
    return [address for _name, address in getaddresses(wanted)]


def mailbox_of(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None and user.mailbox is not None
    return user.mailbox


def subjects(rig: Rig, address: str, role: SpecialFolder) -> list[str]:
    with session_scope(rig.factory) as session:
        folder = folder_by_role(session, mailbox_of(session, address).id, role)
        assert folder is not None
        found = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [item.subject or "" for item in found]


def outbound(rig: Rig) -> list[OutboundMessage]:
    with session_scope(rig.factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here: the rows are used after the session)
        return rows


class Seen(NamedTuple):
    """What the sends so far left: the rows of the queue, Bob's Inbox, Alice's Sent Items."""

    rows: int
    bob: int
    sent: int


def seen(rig: Rig) -> Seen:
    return Seen(
        len(outbound(rig)),
        len(subjects(rig, BOB, SpecialFolder.INBOX)),
        len(subjects(rig, ALICE, SpecialFolder.SENT)),
    )


def backdate(rig: Rig, age: timedelta) -> None:
    """Make every send recorded so far ``age`` old (the window is measured from the commit)."""
    with session_scope(rig.factory) as session:
        for row in session.scalars(select(OutboundMessage)):
            row.created_at = datetime.now(UTC) - age


# --------------------------------------------------------------------------- #
# The doors: each sends ``raw`` as its client does and answers in one string
# --------------------------------------------------------------------------- #

Sender = Callable[..., Coroutine[Any, Any, str]]


def status_of(answer: WbxmlElement | None) -> str:
    """The Status of a ComposeMail answer; ``sent`` for the empty 200 of a success."""
    if answer is None:
        return "sent"
    status = answer.find("Status")
    assert status is not None and status.text is not None
    return status.text


async def eas_send(rig: Rig, raw: bytes, rcpts: Sequence[str] | None = None) -> str:
    """SendMail with no ClientId (the retry has nothing but the message to be known by), a copy
    asked for in Sent Items."""
    request = WbxmlElement("ComposeMail", "SendMail")
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
    return status_of(await rig.eas.send("SendMail", request))


def answer_of(message: Element) -> str:
    """An EWS response message as the client reads it: the code, and how many items it carries."""
    code = message.findtext(f"{{{NS_M}}}ResponseCode")
    items = message.find(f"{{{NS_M}}}Items")
    return f"{code}, {len(items) if items is not None else 'no Items'} items"


def item_id_of(message: Element) -> str:
    """The ItemId of the single item an EWS response message carries."""
    node = message.find(f"{{{NS_M}}}Items/{{{NS_T}}}Message/{{{NS_T}}}ItemId")
    assert node is not None
    value = node.get("Id")
    assert value
    return value


def ews_sender(disposition: str) -> Sender:
    async def send(rig: Rig, raw: bytes, rcpts: Sequence[str] | None = None) -> str:
        (message,) = await rig.ews.create_item(disposition, mime=raw)
        return answer_of(message)

    return send


def smtp_client(rig: Rig, role: str) -> aiosmtplib.SMTP:
    if role == "465":
        return aiosmtplib.SMTP(
            hostname="127.0.0.1", port=rig.ports[role], use_tls=True, tls_context=rig.tls
        )
    return aiosmtplib.SMTP(
        hostname="127.0.0.1", port=rig.ports[role], start_tls=True, tls_context=rig.tls
    )


def smtp_sender(role: str) -> Sender:
    async def send(rig: Rig, raw: bytes, rcpts: Sequence[str] | None = None) -> str:
        people = list(rcpts) if rcpts is not None else recipients_of(raw)
        async with smtp_client(rig, role) as client:
            try:
                await client.ehlo()
                await client.auth_plain(ALICE, PASSWORD)
                _refused, reply = await client.sendmail(ALICE, people, raw)
            except asyncio.CancelledError:
                client.close()  # (a client that gives up cuts its connection; it waits for no QUIT)
                raise
        return reply

    return send


@dataclass(frozen=True)
class Door:
    """A way to submit a message: ``send`` does it, ``commit_in`` is the module whose
    ``commit_submission`` the send ends in (a test makes it fail), ``fails_with`` what the client
    sees when the server fails (an HTTP 500, an SMTP 5xx), ``copies`` the Sent copies one send
    leaves in Alice's Sent Items."""

    name: str
    send: Sender
    commit_in: str
    fails_with: type[Exception]
    copies: int


EAS = Door("eas", eas_send, "pyexchangeserver.eas.commands.sendmail", EasClientError, 1)
EWS_SEND_ONLY = Door(
    "ews-sendonly",
    ews_sender("SendOnly"),
    "pyexchangeserver.ews.operations.createitem",
    EwsClientError,
    0,
)
EWS_SEND_AND_SAVE = Door(
    "ews-sendandsave",
    ews_sender("SendAndSaveCopy"),
    "pyexchangeserver.ews.operations.createitem",
    EwsClientError,
    1,
)
SMTP_587 = Door("smtp-587", smtp_sender("587"), "pyexchangeserver.smtp.auth", SMTPException, 0)
SMTP_465 = Door("smtp-465", smtp_sender("465"), "pyexchangeserver.smtp.auth", SMTPException, 0)
SMTP_25 = Door("smtp-25", smtp_sender("25"), "pyexchangeserver.smtp.auth", SMTPException, 0)
DOORS = [EAS, EWS_SEND_ONLY, EWS_SEND_AND_SAVE, SMTP_587, SMTP_465, SMTP_25]
doors = pytest.mark.parametrize("door", DOORS, ids=lambda door: door.name)

#: The accepted answer of each kind of door, as the first send of a message gets it.
FIRST_ANSWERS = {
    "eas": "sent",
    "ews-sendonly": "NoError, 0 items",
    "ews-sendandsave": "NoError, 0 items",
    "smtp-587": "Message accepted for delivery",
    "smtp-465": "Message accepted for delivery",
    "smtp-25": "Message accepted for delivery",
}


@contextmanager
def both_prepared_before_either_commits(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each of two sends waits, at the end of its preparation (no transaction open), for the other:
    both found the message unsent when they read; their commits are one after the other."""
    original = submission._prepare_for_transmission
    meeting = threading.Barrier(2, timeout=30)

    def meet(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        result = original(raw, sender_domain, **kwargs)
        meeting.wait()
        return result

    monkeypatch.setattr(submission, "_prepare_for_transmission", meet)
    yield


@contextmanager
def the_first_commit_fails(monkeypatch: pytest.MonkeyPatch, module: str) -> Iterator[list[int]]:
    """The first ``commit_submission`` of ``module`` stores everything and then raises, so that the
    transaction rolls back with its rows (a send that failed at the very end); later ones are
    real."""
    owner = importlib.import_module(module)
    real = owner.commit_submission
    calls: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> Any:
        made = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the first commit fails (a test)")
        return made

    monkeypatch.setattr(owner, "commit_submission", flaky)
    yield calls


@contextmanager
def the_first_send_held(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[threading.Event, threading.Event]]:
    """The first send waits, at the end of its preparation (no transaction open), until the test
    lets it go on; the sends after it do not wait. ``(reached, release)``: the first is set when
    the first send is held, the test sets the second. This is the original request of a client that
    has given up, and the retry that overtakes it."""
    original = submission._prepare_for_transmission
    reached, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def hold(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        result = original(raw, sender_domain, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            reached.set()
            assert release.wait(60), "the test never let the first send go on"
        return result

    monkeypatch.setattr(submission, "_prepare_for_transmission", hold)
    try:
        yield reached, release
    finally:
        release.set()


@contextmanager
def commits_seen(monkeypatch: pytest.MonkeyPatch, module: str) -> Iterator[list[str]]:
    """What each ``commit_submission`` of ``module`` did: ``stored`` the send, or found it
    ``already`` made (named by the exception's class, so that the code before the item, which has
    none, can run this too)."""
    owner = importlib.import_module(module)
    real = owner.commit_submission
    outcomes: list[str] = []

    def watched(*args: Any, **kwargs: Any) -> Any:
        try:
            made = real(*args, **kwargs)
        except Exception as error:
            outcomes.append("already" if type(error).__name__ == "AlreadySentError" else "failed")
            raise
        outcomes.append("stored")
        return made

    monkeypatch.setattr(owner, "commit_submission", watched)
    yield outcomes


async def until(condition: Callable[[], bool], what: str, *, timeout: float = 30.0) -> None:
    """Wait on the loop until ``condition()``: something that happens within milliseconds, so thirty
    seconds on a loaded box is a failure and not a slow run."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# 1. A retry after the first send committed, and one racing it
# --------------------------------------------------------------------------- #


@doors
async def test_a_retry_after_the_first_send_committed_makes_nothing_again(
    rig: Rig, door: Door
) -> None:
    """The client got no answer and sends the very same message again: it is answered as the first
    was, and no wire message, local delivery or Sent copy is made. (Fails on 6e3c896: two rows, two
    deliveries, two Sent copies.)"""
    raw = mail()

    first = await door.send(rig, raw)
    assert first == FIRST_ANSWERS[door.name]
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)
    second = await door.send(rig, raw)

    assert second == first
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)
    (row,) = outbound(rig)
    assert json.loads(row.envelope_to) == [CAROL]  # the one relay row is the first send's


@doors
async def test_a_retry_racing_the_first_makes_one_send(
    rig: Rig, door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both requests are prepared before either commits (the original goes on after its client left,
    and the retry came in meanwhile): the commits are one after the other under the write lock, and
    the second finds the first. One send, one Sent copy, the same answer twice. (Fails on 6e3c896:
    both are made.)"""
    raw = mail()

    with both_prepared_before_either_commits(monkeypatch):
        answers = await asyncio.gather(door.send(rig, raw), door.send(rig, raw))

    assert answers[0] == answers[1] == FIRST_ANSWERS[door.name]
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)


#: A body over the 1 MiB from which a send takes a large-message slot, in lines of 76.
LARGE_BODY = ("x" * 76 + "\r\n") * 14_500


@doors
async def test_a_large_message_is_known_by_its_key_too(rig: Rig, door: Door) -> None:
    """A message over 1 MiB takes a large-message slot, which every door waits for on the event
    loop and runs the rest of the send in a worker inside: the key is taken there, and
    found by the retry all the same. (Fails on 6e3c896: the retry is made.)"""
    raw = mail(body=LARGE_BODY)
    assert len(raw) > submission.LARGE_SEND_BYTES

    first = await door.send(rig, raw)
    second = await door.send(rig, raw)

    assert first == second == FIRST_ANSWERS[door.name]
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)


@doors
async def test_two_large_retries_racing_each_other_make_one_send_and_give_the_slots_back(
    rig: Rig, door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two large messages are prepared together, one in each of the two slots, and committed one
    after the other: one send; the one that stores nothing gives its slot back like the other.
    (Fails on 6e3c896: both are made.)"""
    raw = mail(body=LARGE_BODY)

    with both_prepared_before_either_commits(monkeypatch):
        answers = await asyncio.gather(door.send(rig, raw), door.send(rig, raw))

    assert answers[0] == answers[1] == FIRST_ANSWERS[door.name]
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)
    assert submission._keeper._held == 0  # noqa: SLF001 - both slots are back


@doors
async def test_the_original_that_goes_on_after_its_client_left_adds_nothing_to_the_retry(
    served: Rig, door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fault as it happens: the client gives up on a send that is held in its preparation, its
    connection is gone, the server (``handler_cancellation`` off for EAS and EWS) goes on with the
    request all the same, and the retry comes in meanwhile and is made. When the original goes on
    to its commit it finds the retry's send. One send in the end, from the retry; the original
    stored nothing. (Fails on 6e3c896: the original is stored too.)"""
    raw = mail()

    with (
        the_first_send_held(monkeypatch) as (reached, release),
        commits_seen(monkeypatch, door.commit_in) as commits,
    ):
        original = asyncio.create_task(door.send(served, raw))
        await until(reached.is_set, "the original to be held in its preparation")
        original.cancel()  # (the client gives up: its connection closes)
        with pytest.raises(asyncio.CancelledError):
            await original

        retry = await door.send(served, raw)
        assert retry == FIRST_ANSWERS[door.name]
        assert seen(served) == Seen(rows=1, bob=1, sent=door.copies)
        release.set()
        await until(lambda: len(commits) == 2, "the original to reach its commit")

    assert commits == ["stored", "already"]
    assert seen(served) == Seen(rows=1, bob=1, sent=door.copies)


@doors
async def test_a_retry_fires_no_rule_of_the_recipient_again(rig: Rig, door: Door) -> None:
    """Bob's rule forwards what he is sent to Dan. The retry delivers nothing to Bob, so the rule
    fires once: the queue holds the send (to Carol) and the one forward. (Fails on 6e3c896: the
    retry is delivered, the rule fires again, and the queue holds four rows.)"""
    with session_scope(rig.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=mailbox_of(session, BOB).id,
                rule_id=uuid4().hex,
                display_name="forward",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": [DAN]}]),
            )
        )
    raw = mail()

    await door.send(rig, raw)
    assert len(outbound(rig)) == 2, "the send and the forward of Bob's rule"
    await door.send(rig, raw)

    assert len(outbound(rig)) == 2


# --------------------------------------------------------------------------- #
# 2. A user's deliberate second send is made
# --------------------------------------------------------------------------- #

#: What a second message may differ in, from the first, and still be a send of its own.
SECOND_SENDS: dict[str, dict[str, Any]] = {
    "a new Message-ID": {"message_id": "<plans-2@example.com>"},
    "the same Message-ID, another Date": {"date": "Mon, 02 Nov 2026 09:01:00 +0000"},
    "the same Message-ID, another body": {"body": "Shall we meet on Friday?"},
    "the same Message-ID, another subject": {"subject": "Plans (again)"},
    "the same Message-ID, other people": {"cc": "erin@remote.example"},
    "the same Message-ID, one more person": {"to": f"{BOB}, {DORA}"},
    "the same Message-ID, another header": {"extra": [("X-Priority", "1")]},
}


@doors
@pytest.mark.parametrize("variation", list(SECOND_SENDS))
async def test_a_deliberate_second_send_is_made(rig: Rig, door: Door, variation: str) -> None:
    """A user who sends again sends a message of their own: a new compose has a new Message-ID (and
    a new Date); and even a client that kept the Message-ID writes another Date, or another word,
    or other people, and the key (which has the Date, every header and the body, and the
    recipients) is another. (Passes on 6e3c896: everything is made. It guards the key.)"""
    await door.send(rig, mail())
    again = mail(**SECOND_SENDS[variation])

    answer = await door.send(rig, again)

    assert answer == FIRST_ANSWERS[door.name]
    assert seen(rig).rows == 2, "the second message was made"


@pytest.mark.parametrize("door", [SMTP_587, SMTP_465, SMTP_25], ids=lambda door: door.name)
async def test_the_same_message_to_other_people_on_the_envelope_is_made(
    rig: Rig, door: Door
) -> None:
    """An MTA that submits one message to several people and is told to try some of them later
    sends the same bytes again, with only the people it deferred: that is a send of its own. The
    envelope (RCPT TO, where a blind copy lives) is part of the key; the same people again, in
    another order, are a retry. (Fails on 6e3c896 at its last step: the retry is made.)"""
    raw = mail()
    await door.send(rig, raw, rcpts=[BOB, CAROL])

    await door.send(rig, raw, rcpts=[DORA])  # (the same bytes, the people it had deferred)
    assert seen(rig).rows == 2
    await door.send(rig, raw, rcpts=[CAROL, BOB])  # (the same people, in another order: a retry)

    assert seen(rig).rows == 2


# --------------------------------------------------------------------------- #
# 3. The ends of the window
# --------------------------------------------------------------------------- #


@doors
async def test_the_window_has_two_ends(rig: Rig, door: Door) -> None:
    """A retry inside ``SEND_WINDOW`` of the first send is recognised; one after it is a send of its
    own (a message dug out of an Outbox long after is a deliberate act). Event ordering, not the
    clock: the first send's row is made older. (Fails on 6e3c896: there is no window, and the
    retry inside it is made.)"""
    from pyexchangeserver.smtp.sendkey import SEND_WINDOW

    raw = mail()
    await door.send(rig, raw)

    backdate(rig, SEND_WINDOW - timedelta(minutes=5))
    await door.send(rig, raw)
    assert seen(rig).rows == 1, "inside the window: the same send"

    backdate(rig, SEND_WINDOW + timedelta(minutes=5))
    await door.send(rig, raw)
    assert seen(rig).rows == 2, "outside it: a send of its own"


# --------------------------------------------------------------------------- #
# 4. A retry whose first send failed is made
# --------------------------------------------------------------------------- #


@doors
async def test_a_retry_whose_first_send_failed_is_made(
    rig: Rig, door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first send stores its rows and then fails: its transaction rolls back with them, the
    record of the send with the rest, so the client's retry is the send. (Passes on 6e3c896: nothing
    recorded a send there. It guards the record being a part of the send's transaction.)"""
    raw = mail()

    with the_first_commit_fails(monkeypatch, door.commit_in) as calls:
        with pytest.raises(door.fails_with):
            await door.send(rig, raw)
        assert calls, "the first send reached its commit"
        assert seen(rig) == Seen(rows=0, bob=0, sent=0), "nothing of the failed send is left"
        again = await door.send(rig, raw)

    assert again == FIRST_ANSWERS[door.name]
    assert seen(rig) == Seen(rows=1, bob=1, sent=door.copies)


# --------------------------------------------------------------------------- #
# 5. A message with no Message-ID
# --------------------------------------------------------------------------- #


@doors
@pytest.mark.parametrize("blank", ["absent", "empty"])
async def test_a_message_with_no_message_id_is_not_recognised(
    rig: Rig, door: Door, blank: str
) -> None:
    """Nothing in the bytes the client sent says that a second copy is the same send: the
    Message-ID the server stamps on a message that has none is another one every time, and a guess
    from the content alone would swallow a deliberate second send of a short note. So both are made,
    as before, and the inbound check never suppresses a message with no Message-ID either. An
    empty ``Message-ID:`` field is an absent one. (Passes on 6e3c896. It pins the
    decision.)"""
    extra = [("Message-ID", "")] if blank == "empty" else []
    raw = mail(message_id=None, date=None, extra=extra)

    first = await door.send(rig, raw)
    second = await door.send(rig, raw)

    assert first == second == FIRST_ANSWERS[door.name]
    assert seen(rig).rows == 2


# --------------------------------------------------------------------------- #
# 6. EAS: the ClientId check is what it was
# --------------------------------------------------------------------------- #


async def test_eas_with_a_client_id_is_checked_by_it_and_is_told_118(rig: Rig) -> None:
    """A phone that gives its ClientId is recognised by it, as before (Status 118), whatever the
    message. (Passes on 6e3c896.)"""
    raw = mail()
    assert await rig.eas.send_mail(raw, client_id="phone-1-a") is None

    answer = await rig.eas.send_mail(raw, client_id="phone-1-a")

    assert status_of(answer) == "118"
    assert seen(rig).rows == 1
    # ... and a different ClientId is a different send, though the message is the same: the phone
    # says so (the key is for a client that says nothing)
    assert await rig.eas.send_mail(raw, client_id="phone-1-b") is None
    assert seen(rig).rows == 2


async def test_eas_with_a_client_id_records_no_key(rig: Rig) -> None:
    """The key is for a send whose client gives no id: the row of one that gives a ClientId is the
    ClientId's record, and holds no Message-ID or digest (the work of taking one is not done).
    (Fails on 6e3c896: the row has no such columns.)"""
    await rig.eas.send_mail(mail(), client_id="phone-1-a")

    (row,) = outbound(rig)

    assert row.client_id == "phone-1-a"
    assert row.internet_message_id is None and row.send_digest is None


async def test_eas_retry_of_an_invalid_account_send_is_answered_166_as_the_first_was(
    rig: Rig,
) -> None:
    """A SendMail for an account that is not the user's is sent all the same and answered 166
    ([MS-ASCMD] R724); its retry, nothing made again, is answered 166 too. (Fails on 6e3c896: the
    retry is made.)"""
    request = WbxmlElement("ComposeMail", "SendMail")
    request.add(WbxmlElement("ComposeMail", "AccountId", text="9"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=mail()))

    first = status_of(await rig.eas.send("SendMail", request))
    second = status_of(await rig.eas.send("SendMail", request))

    assert first == second == "166"
    assert seen(rig).rows == 1


async def test_a_smart_reply_without_a_client_id_is_made_once_and_marks_its_source_once(
    rig: Rig,
) -> None:
    """The retry of a SmartReply with no ClientId makes no second reply, and does not mark the
    source answered a second time (a Change for the phone for nothing). (Fails on 6e3c896.)"""
    with session_scope(rig.factory) as session:
        source = deliver(
            session,
            mailbox_of(session, ALICE),
            b"From: Sam <sam@remote.example>\r\nTo: alice@example.com\r\nSubject: Question\r\n"
            b"Message-ID: <question-1@remote.example>\r\nDate: Mon, 02 Nov 2026 08:00:00 +0000\r\n"
            b"\r\nWhen?\r\n",
        )
        mid = source.mid

    def request() -> WbxmlElement:
        reply = WbxmlElement("ComposeMail", "SmartReply")
        origin = reply.add(WbxmlElement("ComposeMail", "Source"))
        origin.add(WbxmlElement("ComposeMail", "ItemId", text=str(mid)))
        reply.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
        raw = mail(to="sam@remote.example", cc=None, subject="RE: Question")
        reply.add(WbxmlElement("ComposeMail", "Mime", data=raw))
        return reply

    def change_number() -> int:
        with session_scope(rig.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            return item.change_number

    assert status_of(await rig.eas.send("SmartReply", request())) == "sent"
    marked = change_number()
    assert status_of(await rig.eas.send("SmartReply", request())) == "sent"

    assert seen(rig).rows == 1
    assert len(subjects(rig, ALICE, SpecialFolder.SENT)) == 1
    assert change_number() == marked


async def test_a_smart_forward_that_merges_the_sources_files_is_known_by_what_the_phone_sent(
    rig: Rig,
) -> None:
    """SmartForward attaches the source's files to the phone's MIME, in a multipart whose boundary
    is another at every try: the key is taken from what the phone sent, before the merge, so the
    retry of a forward is recognised all the same. (Fails on 6e3c896: the retry is made.)"""
    source = (
        b"From: Sam <sam@remote.example>\r\nTo: alice@example.com\r\nSubject: Report\r\n"
        b"Message-ID: <report-1@remote.example>\r\nDate: Mon, 02 Nov 2026 08:00:00 +0000\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XYZ\r\n\r\n"
        b"--XYZ\r\nContent-Type: text/plain\r\n\r\nThe numbers.\r\n"
        b"--XYZ\r\nContent-Type: application/pdf; name=numbers.pdf\r\n"
        b"Content-Disposition: attachment; filename=numbers.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n--XYZ--\r\n"
    )
    with session_scope(rig.factory) as session:
        mid = deliver(session, mailbox_of(session, ALICE), source).mid

    def request() -> WbxmlElement:
        forward = WbxmlElement("ComposeMail", "SmartForward")
        origin = forward.add(WbxmlElement("ComposeMail", "Source"))
        origin.add(WbxmlElement("ComposeMail", "ItemId", text=str(mid)))
        forward.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
        raw = mail(to="dan@remote.example", cc=None, subject="FW: Report", body="See below.")
        forward.add(WbxmlElement("ComposeMail", "Mime", data=raw))
        return forward

    assert status_of(await rig.eas.send("SmartForward", request())) == "sent"
    (first,) = outbound(rig)
    assert b"numbers.pdf" in first.mime_blob, "the source's file was merged into the forward"
    assert status_of(await rig.eas.send("SmartForward", request())) == "sent"

    assert seen(rig).rows == 1
    assert len(subjects(rig, ALICE, SpecialFolder.SENT)) == 1


# --------------------------------------------------------------------------- #
# 7. EWS: Mac Mail's pair, a blind copy, and what is not covered
# --------------------------------------------------------------------------- #


async def test_macs_send_and_its_copy_after_a_retry_leave_one_send_and_one_copy(rig: Rig) -> None:
    """Mail sends CreateItem SendOnly and then files the same MIME with CreateItem SaveOnly in Sent
    Items. The first SendOnly got no answer, so Mail sent it again; then it filed the copy
    once. One send, one copy. (Fails on 6e3c896: two sends.)"""
    raw = mail()
    c = rig.ews

    (first,) = await c.create_item("SendOnly", mime=raw)
    (retry,) = await c.create_item("SendOnly", mime=raw)
    (filed,) = await c.create_item("SaveOnly", mime=raw, saved_folder="sentitems")

    assert answer_of(first) == answer_of(retry) == "NoError, 0 items"
    assert filed.findtext(f"{{{NS_M}}}ResponseCode") == "NoError"
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)


async def test_a_blind_recipient_beside_the_mime_is_part_of_the_send(rig: Rig) -> None:
    """Mail puts its blind recipients only in t:BccRecipients, beside a MIME with no Bcc header. The
    retry carries them again: the same send. A retry that names another blind recipient is not the
    same send, though the MIME is the same bytes. (Fails on 6e3c896: the retry is made.)"""
    raw = mail()
    c = rig.ews

    await c.create_item("SendOnly", mime=raw, bcc=[DAN])
    await c.create_item("SendOnly", mime=raw, bcc=[DAN])
    assert len(outbound(rig)) == 1
    await c.create_item("SendOnly", mime=raw, bcc=["erin@remote.example"])

    assert len(outbound(rig)) == 2


async def test_a_structured_message_has_no_id_of_the_clients_and_is_made_again(rig: Rig) -> None:
    """A t:Message described by its fields (no t:MimeContent) is composed by the server, which
    stamps the Message-ID: the client gave none. Two identical requests are two sends, as before.
    (Passes on 6e3c896. It pins the limit: a client that wants this recognised writes a MIME.)"""
    c = rig.ews

    await c.create_item("SendOnly", subject="Plans", body="Shall we meet?", to=[CAROL])
    await c.create_item("SendOnly", subject="Plans", body="Shall we meet?", to=[CAROL])

    assert len(outbound(rig)) == 2


async def test_a_response_object_has_no_id_of_the_clients_and_is_made_again(rig: Rig) -> None:
    """ReplyToItem is composed by the server from the message it answers; the client gave no
    Message-ID, and an identical second request cannot be told from a user who answers twice. Two
    requests are two replies, as before. (Passes on 6e3c896. It pins the limit.)"""
    with session_scope(rig.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        original = deliver(
            session,
            mailbox,
            b"From: Sam <sam@remote.example>\r\nTo: alice@example.com\r\nSubject: Budget\r\n"
            b"Message-ID: <budget-1@remote.example>\r\nDate: Mon, 02 Nov 2026 08:00:00 +0000\r\n"
            b"\r\nPlease review.\r\n",
        )
        original_id = encode_item_id(mailbox.id, original.mid)

    async def reply() -> str:
        response = await rig.ews.call(
            '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:ReplyToItem>'
            '<t:NewBodyContent BodyType="Text">Looks good.</t:NewBodyContent>'
            f"<t:ReferenceItemId Id={quoteattr(original_id)}/></t:ReplyToItem></m:Items>"
            "</m:CreateItem>"
        )
        (message,) = response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage"
        )
        return answer_of(message)

    assert await reply() == await reply() == "NoError, 0 items"

    assert len(outbound(rig)) == 2


async def test_a_stored_draft_is_consumed_by_its_send_so_a_second_send_item_finds_nothing(
    rig: Rig,
) -> None:
    """SendItem, UpdateItem's sending dispositions: the send and the deletion of the draft are one
    transaction, so the retry finds no draft (ErrorItemNotFound) and sends nothing. They cannot make
    a send twice; they are not given the key. (Passes on 6e3c896. It pins that.)"""
    c = rig.ews
    (saved,) = await c.create_item("SaveOnly", mime=mail(), saved_folder="drafts")
    draft_id = item_id_of(saved)

    (first,) = await c.send_item(draft_id, save_to_sent=True)
    (retry,) = await c.send_item(draft_id, save_to_sent=True)

    assert first.findtext(f"{{{NS_M}}}ResponseCode") == "NoError"
    assert retry.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorItemNotFound"
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)


async def test_two_send_items_of_one_draft_at_once_send_it_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both are prepared before either commits; the first to commit sends and deletes the draft,
    the other finds it gone. (Passes on 6e3c896. It pins that the draft is the identity.)"""
    c = rig.ews
    (saved,) = await c.create_item("SaveOnly", mime=mail(), saved_folder="drafts")
    draft_id = item_id_of(saved)

    with both_prepared_before_either_commits(monkeypatch):
        answers = await asyncio.gather(
            c.send_item(draft_id, save_to_sent=True), c.send_item(draft_id, save_to_sent=True)
        )

    codes = sorted(a[0].findtext(f"{{{NS_M}}}ResponseCode") or "" for a in answers)
    assert codes == ["ErrorItemNotFound", "NoError"]
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)


async def test_an_update_item_that_sends_a_draft_is_not_repeated_by_its_retry(rig: Rig) -> None:
    """UpdateItem with MessageDisposition SendAndSaveCopy sends the draft it has just edited and
    consumes it; the same request again finds no draft. (Passes on 6e3c896.)"""
    c = rig.ews
    (saved,) = await c.create_item("SaveOnly", mime=mail(), saved_folder="drafts")
    draft_id = item_id_of(saved)

    async def update() -> str:
        response = await c.call(
            '<m:UpdateItem ConflictResolution="AlwaysOverwrite" '
            'MessageDisposition="SendAndSaveCopy">'
            f"<m:ItemChanges><t:ItemChange><t:ItemId Id={quoteattr(draft_id)}/><t:Updates>"
            '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/><t:Message>'
            f"<t:Subject>{escape('Plans, edited')}</t:Subject></t:Message></t:SetItemField>"
            "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
        )
        (message,) = response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage"
        )
        return message.findtext(f"{{{NS_M}}}ResponseCode") or ""

    assert await update() == "NoError"
    assert await update() == "ErrorItemNotFound"
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)


# --------------------------------------------------------------------------- #
# 8. The MSA: the three ports, and a blind copy that lives in RCPT TO
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("door", [SMTP_587, SMTP_465, SMTP_25], ids=lambda door: door.name)
async def test_a_retry_of_a_submission_with_a_blind_recipient_only_in_rcpt_to_is_recognised(
    rig: Rig, door: Door
) -> None:
    """A mail program puts its blind recipients only in RCPT TO. The retry has the same envelope:
    the same send. (Fails on 6e3c896.)"""
    raw = mail()
    people = [BOB, CAROL, DAN]

    first = await door.send(rig, raw, rcpts=people)
    second = await door.send(rig, raw, rcpts=people)

    assert first == second
    (row,) = outbound(rig)
    assert sorted(json.loads(row.envelope_to)) == sorted([CAROL, DAN])


# --------------------------------------------------------------------------- #
# 9. The key
# --------------------------------------------------------------------------- #


def test_the_fingerprint_is_the_clients_message_id_and_a_digest_of_the_message_it_sent() -> None:
    """The Message-ID as the client wrote it, and a digest that takes every header (the Date among
    them) and the body, byte for byte, apart from the trace headers a hop adds. (Fails on 6e3c896:
    there is no ``sendkey``.)"""
    from pyexchangeserver.smtp.sendkey import fingerprint_of

    base = fingerprint_of(mail())
    assert base is not None and base.message_id == "<plans-1@example.com>"

    same = fingerprint_of(mail(extra=[("Received", "from relay by mx.example; Mon, 02 Nov 2026")]))
    assert same == base, "a trace header is not the message"
    assert same is not None
    for variation in SECOND_SENDS.values():
        other = fingerprint_of(mail(**variation))
        assert other is not None and other != base, variation
    other = fingerprint_of(mail().replace(b"\r\n", b"\n"))
    assert other is not None and other != base, "other line ends are other bytes"


@pytest.mark.parametrize(
    "raw",
    [
        mail(message_id=None),
        mail(message_id=None, extra=[("Message-ID", "")]),
        mail(message_id=None, extra=[("Message-ID", "  ")]),
        b"Subject: no message id\r\n\r\nbody\r\n",
        b"no header at all, a body\r\n",
        b"",
    ],
)
def test_a_message_with_no_readable_message_id_has_no_fingerprint(raw: bytes) -> None:
    """Nothing to know it by: no fingerprint, and no key. (Fails on 6e3c896: there is no
    ``sendkey``.)"""
    from pyexchangeserver.smtp.sendkey import fingerprint_of

    assert fingerprint_of(raw) is None


def test_the_key_is_of_the_people_it_goes_to_however_they_are_spelled_and_ordered() -> None:
    """One key for one set of mailboxes: the order and the case of the addresses do not matter, a
    person more or less does. (Fails on 6e3c896: there is no ``sendkey``.)"""
    from pyexchangeserver.smtp.sendkey import fingerprint_of, key_of

    fingerprint = fingerprint_of(mail())
    assert fingerprint is not None
    key = key_of(fingerprint, [BOB, CAROL])

    assert key_of(fingerprint, [CAROL, BOB.upper()]) == key
    assert key_of(fingerprint, [CAROL, BOB, BOB]) == key
    assert key_of(fingerprint, [CAROL]) != key
    assert key_of(fingerprint, [BOB, CAROL, DAN]) != key
    assert key.message_id == "<plans-1@example.com>"
    assert len(key.digest) == 64 and int(key.digest, 16) >= 0


def test_the_fingerprint_hashes_the_message_where_it_lies() -> None:
    """A message of megabytes is hashed, not copied: what it allocates is a header block's worth.
    (Fails on 6e3c896: there is no ``sendkey``.)"""
    from pyexchangeserver.smtp.sendkey import fingerprint_of

    big = mail(body="x" * (6 * 1024 * 1024))
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        fingerprint = fingerprint_of(big)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert fingerprint is not None
    assert peak < 512 * 1024, f"{peak} bytes allocated to hash {len(big)}"


def prepared(raw: bytes, *, keyed: bool = True, rcpts: Sequence[str] = (BOB, CAROL)) -> Any:
    from pyexchangeserver.smtp.sendkey import fingerprint_of

    return submission.prepare_submission(
        raw,
        sender=ALICE,
        recipients=list(rcpts),
        read_wire_copy=True,
        fingerprint=fingerprint_of(raw) if keyed else None,
    )


def test_commit_submission_makes_a_keyed_send_once_and_a_send_with_no_key_every_time(
    rig: Rig,
) -> None:
    """The check and the record are in ``commit_submission``: the second commit of a keyed send
    raises ``AlreadySentError`` before it stores anything (no row, no delivery, no copy), and the
    transaction is as it was; a send with no key (a rule's, a meeting's) is made every time.
    (Fails on 6e3c896: ``fingerprint`` is not a keyword.)"""
    from pyexchangeserver.smtp.sendkey import AlreadySentError

    with session_scope(rig.factory) as session:
        alice = mailbox_of(session, ALICE)
        made = submission.commit_submission(session, alice, prepared(mail()), save_to_sent=True)
        assert made.state == OutboundState.QUEUED
        with pytest.raises(AlreadySentError) as refused:
            submission.commit_submission(session, alice, prepared(mail()), save_to_sent=True)
        assert refused.value.earlier == made.id
        assert refused.value.key.message_id == "<plans-1@example.com>"
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)

    with session_scope(rig.factory) as session:
        alice = mailbox_of(session, ALICE)
        for _ in range(2):
            raw = mail(message_id="<rule-1@example.com>")
            submission.commit_submission(
                session, alice, prepared(raw, keyed=False), save_to_sent=False
            )
    assert seen(rig).rows == 3


def test_the_record_is_on_the_row_a_send_leaves_even_to_local_recipients_only(rig: Rig) -> None:
    """Every send leaves an ``OutboundMessage`` row (it is the ClientId's record too), in the state
    SENT with no message when there is nothing to relay; the key is on it. (Fails on 6e3c896: the
    row has no key.)"""
    with session_scope(rig.factory) as session:
        alice = mailbox_of(session, ALICE)
        raw = mail(cc=None)
        made = submission.commit_submission(
            session, alice, prepared(raw, rcpts=[BOB]), save_to_sent=False
        )
        assert made.state == OutboundState.SENT and made.mime_blob == b""
        assert made.internet_message_id == "<plans-1@example.com>"
        assert made.send_digest is not None and len(made.send_digest) == 64


def test_what_counts_as_a_previous_send(rig: Rig) -> None:
    """The same mailbox, the same key, a row that is not FAILED, no older than the window; to the
    second. A send the relay gave up on (FAILED, with a report to the sender) does not stand in the
    way of the user sending it again; another mailbox's send is not this one's. (Fails on 6e3c896:
    there is no ``sendkey``.)"""
    from pyexchangeserver.smtp.sendkey import SEND_WINDOW, fingerprint_of, key_of, previous_send

    fingerprint = fingerprint_of(mail())
    assert fingerprint is not None
    key = key_of(fingerprint, [BOB, CAROL])
    moment = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    with session_scope(rig.factory) as session:
        alice, bob = mailbox_of(session, ALICE), mailbox_of(session, BOB)
        made = submission.commit_submission(session, alice, prepared(mail()), save_to_sent=False)
        made.created_at = moment
        session.flush()

        assert previous_send(session, alice, key, now=moment) == made.id
        assert previous_send(session, alice, key, now=moment + SEND_WINDOW) == made.id, "its last"
        after = moment + SEND_WINDOW + timedelta(microseconds=1)
        assert previous_send(session, alice, key, now=after) is None, "one microsecond later"
        assert previous_send(session, bob, key, now=moment) is None, "another mailbox"
        other = key_of(fingerprint, [BOB])
        assert previous_send(session, alice, other, now=moment) is None, "another set of people"
        made.state = OutboundState.FAILED
        session.flush()
        assert previous_send(session, alice, key, now=moment) is None, "a send that failed"
        made.state = OutboundState.QUEUED
        session.flush()
        assert previous_send(session, alice, key, now=moment) == made.id, "one still queued"


@pytest.mark.parametrize(
    ("field", "recorded_before"),
    [
        ("<1$2$@jones@example.com>", "<1$2$@jones>"),
        ("<1@example.com> (sent by hand)", "<1@example.com> (sent by hand)"),
    ],
)
def test_a_retry_of_a_send_an_earlier_version_recorded_is_the_same_send(
    rig: Rig, field: str, recorded_before: str
) -> None:
    """A mail program that got no answer sends again after the server was updated. Versions up to
    0.1.7 recorded what the standard library makes of the Message-ID (Outlook's with two ``@``
    signs cut at the second): the key of the retry is found under that too."""
    from pyexchangeserver.smtp.sendkey import AlreadySentError

    with session_scope(rig.factory) as session:
        alice = mailbox_of(session, ALICE)
        raw = mail(message_id=field)
        made = submission.commit_submission(session, alice, prepared(raw), save_to_sent=True)
        assert made.internet_message_id == field.partition(" ")[0]
        made.internet_message_id = recorded_before
        session.flush()
        with pytest.raises(AlreadySentError) as refused:
            submission.commit_submission(session, alice, prepared(raw), save_to_sent=True)
        assert refused.value.earlier == made.id
    assert seen(rig) == Seen(rows=1, bob=1, sent=1)


# --------------------------------------------------------------------------- #
# 10. The migration that adds the record
# --------------------------------------------------------------------------- #


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlembicConfig:
    # env.py reads the URL from Config.from_env(): point the whole app at a temporary database.
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def _new_revision(cfg: AlembicConfig) -> str:
    # The send-key revision itself: later revisions come after it, so it is
    # named and no longer the current head.
    script = ScriptDirectory.from_config(cfg)
    head = _SEND_KEY_REVISION
    assert script.get_revision(head).down_revision == _PREVIOUS_HEAD
    return head


def _table_shape(path: Path, table: str) -> dict[str, Any]:
    engine = sa.create_engine(f"sqlite+pysqlite:///{path}")
    try:
        inspector = sa.inspect(engine)
        with engine.connect() as conn:
            triggers = sorted(
                conn.execute(
                    sa.text("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=:t"),
                    {"t": table},
                ).scalars()
            )
        return {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"]) for c in inspector.get_columns(table)
            ],
            "indexes": sorted(i["name"] or "" for i in inspector.get_indexes(table)),
            "triggers": triggers,
        }
    finally:
        engine.dispose()


def test_the_revision_chains_off_the_blob_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One revision, chained directly off M1 (``tests/store/test_migrations.py`` pins which is the
    head).
    (Fails on 6e3c896: there is none.)"""
    _new_revision(_alembic_config(tmp_path / "head.db", monkeypatch))


def test_the_migration_is_two_add_columns_and_an_index_and_leaves_every_row_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pyx-deploy`` migrates while the previous release still serves, and the table holds every
    message ever sent: the revision is ``ALTER TABLE ... ADD COLUMN`` twice (nullable, no default,
    nothing rewritten) and a partial index, never a copy of the table. The rows the previous
    release wrote keep every column they had and get no key (it never recorded one); the downgrade
    takes the two columns and the index away and leaves the blob store's triggers and indexes of
    the table (a table copy would have dropped them). (Fails on 6e3c896: there is no revision.)"""
    db_path = tmp_path / "send_key.db"
    cfg = _alembic_config(db_path, monkeypatch)
    revision = _new_revision(cfg)
    command.upgrade(cfg, _PREVIOUS_HEAD)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        before = _table_shape(db_path, "outbound_message")
        with engine.begin() as conn:
            for state, blob in (("sent", b""), ("queued", b"From: a@b\r\n\r\nbody")):
                conn.execute(
                    sa.text(
                        "INSERT INTO outbound_message (envelope_from, envelope_to, state, "
                        "attempts, created_at, mime_blob) VALUES ('a@example.com', "
                        "'[\"x@y.example\"]', :state, 2, '2026-10-01 00:00:00', :blob)"
                    ),
                    {"state": state, "blob": blob},
                )
        with engine.connect() as conn:
            snapshot = [
                tuple(r)
                for r in conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id"))
            ]

        command.upgrade(cfg, revision)

        after = _table_shape(db_path, "outbound_message")
        assert [c[0] for c in after["columns"]] == [
            *[c[0] for c in before["columns"]],
            "internet_message_id",
            "send_digest",
        ]
        columns = {c[0]: c for c in after["columns"]}
        assert columns["internet_message_id"][2] is True and columns["send_digest"][2] is True
        assert after["indexes"] == sorted([*before["indexes"], "ix_outbound_send_key"])
        assert after["triggers"] == before["triggers"]
        with engine.connect() as conn:
            now = [
                tuple(r)
                for r in conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id"))
            ]
            keys = conn.execute(
                sa.text("SELECT internet_message_id, send_digest FROM outbound_message")
            ).all()
        assert [row[: len(snapshot[0])] for row in now] == snapshot
        assert [tuple(k) for k in keys] == [(None, None), (None, None)]
        # ... and once the new release has recorded a key, the downgrade takes that with the
        # columns and leaves the rest of the row as it was
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE outbound_message SET internet_message_id = '<k@example.com>', "
                    "send_digest = :digest WHERE id = 1"
                ),
                {"digest": "ab" * 32},
            )

        command.downgrade(cfg, _PREVIOUS_HEAD)
        assert _table_shape(db_path, "outbound_message") == before
        with engine.connect() as conn:
            assert [
                tuple(r)
                for r in conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id"))
            ] == snapshot
        command.upgrade(cfg, revision)
        assert _table_shape(db_path, "outbound_message") == after
    finally:
        engine.dispose()


def test_the_migration_does_not_recreate_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQL Alembic emits for the upgrade, and for the downgrade, is what is pinned: no
    ``CREATE TABLE``, ``DROP TABLE`` or ``INSERT`` of rows (a copy of ``outbound_message`` would
    drop the triggers that keep the blob store's counts). (Fails on 6e3c896: there is no
    revision.)"""
    cfg = _alembic_config(tmp_path / "offline.db", monkeypatch)
    revision = _new_revision(cfg)
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{_PREVIOUS_HEAD}:{revision}", sql=True)
    up = " ".join(cfg.output_buffer.getvalue().split())
    cfg.output_buffer = io.StringIO()
    command.downgrade(cfg, f"{revision}:{_PREVIOUS_HEAD}", sql=True)
    down = " ".join(cfg.output_buffer.getvalue().split())

    assert "ALTER TABLE outbound_message ADD COLUMN internet_message_id VARCHAR(998)" in up
    assert "ALTER TABLE outbound_message ADD COLUMN send_digest VARCHAR(64)" in up
    assert (
        "CREATE INDEX ix_outbound_send_key ON outbound_message (mailbox_id, internet_message_id)"
        in up
    )
    assert "WHERE internet_message_id IS NOT NULL" in up
    assert "DROP INDEX ix_outbound_send_key" in down
    assert "ALTER TABLE outbound_message DROP COLUMN send_digest" in down
    assert "ALTER TABLE outbound_message DROP COLUMN internet_message_id" in down
    for sql in (up, down):
        stripped = sql.replace("INSERT INTO alembic_version", "")
        assert (
            "CREATE TABLE" not in sql and "DROP TABLE" not in sql and "INSERT INTO" not in stripped
        )


def test_a_fresh_database_has_the_record_whichever_way_it_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``create_all`` (the tests, a new install) and ``alembic upgrade head`` make the same table:
    the model and the revision say the same (``tests/store/test_migrations.py`` runs ``alembic
    check``
    too). (Fails on 6e3c896: there is no record.)"""
    migrated = tmp_path / "migrated.db"
    command.upgrade(_alembic_config(migrated, monkeypatch), "head")
    created = tmp_path / "created.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{created}")
    try:
        init_schema(engine)
    finally:
        engine.dispose()

    a, b = _table_shape(migrated, "outbound_message"), _table_shape(created, "outbound_message")
    assert {c[0] for c in a["columns"]} == {c[0] for c in b["columns"]}
    assert "internet_message_id" in {c[0] for c in a["columns"]}
    assert a["indexes"] == b["indexes"] and "ix_outbound_send_key" in a["indexes"]


def test_a_row_the_previous_release_writes_on_the_migrated_file_has_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback runs the previous release on the migrated file. It names the columns it reads and
    writes, so a row it inserts with its own statement works, and the new release reads it as a
    send that has no key. (Fails on 6e3c896: there is no revision.)"""
    db_path = tmp_path / "rollback.db"
    cfg = _alembic_config(db_path, monkeypatch)
    revision = _new_revision(cfg)
    command.upgrade(cfg, revision)

    with closing(sqlite3.connect(db_path)) as con:
        con.execute(
            "INSERT INTO outbound_message (envelope_from, envelope_to, state, attempts, "
            "created_at, mime_blob) VALUES ('a@example.com', '[]', 'sent', 0, "
            "'2026-10-01 00:00:00', x'')"
        )
        con.commit()
        found = con.execute(
            "SELECT internet_message_id, send_digest FROM outbound_message"
        ).fetchall()
    assert found == [(None, None)]
