"""The EAS sends prepare before their write transaction.

SendMail, SmartReply and SmartForward used to do everything inside the request's single write
transaction: ``BEGIN IMMEDIATE`` at the sign-in, held to the commit, with the whole message parsed,
checked, rewritten and read in between. Every other writer waited for it and gave up at the 5 s busy
timeout. Now the transport reads the facts through a
read-only session, does the work with no session at all, and the write transaction re-checks and
stores. These tests pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* that no large parse, serialization or decode runs inside a write transaction of the three
  commands, and that a request takes the write lock once (its sign-in check reads);
* that other writers (a second phone's FolderSync and SendMail, a direct write) are not held up by
  a send whose preparation is slow on purpose;
* the races: one ClientId from one device sent twice, a source deleted or changed between the
  phases, a caller whose aliases changed between them, and a large message's slot, which is held
  from before the work to after the commit and never waited for inside a transaction;
* the order of the answers (104, 103, the Source statuses, 103, 107, 120, 118, 107, 119, 166);
* the identity gate as a decision (``sendidentity``): equal to ``enforce_send_identity`` as it was,
  over a grid of Froms and Senders for four callers, and the session-free envelope sender equal to
  ``_aligned_envelope_sender`` on gated bytes.

The app is built the way ``__main__`` builds it: a read-only engine over the same database file.
Names the change adds are imported where they are used, so that each test fails by itself on the
code before it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.content.headerguard import (
    SMTP_POLICY,
    HeaderLimits,
    has_header,
    header_addresses,
    parse_bytes,
)
from pyexchangeserver.content.mime import defang_headers, header_section
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Attachment,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    UserAddress,
    add_alias,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    delete_item,
    get_delegate,
    init_schema,
    remove_alias,
    remove_attachment,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

ALICE = "alice@example.com"
ALICE_ALIAS = "a@alias.test"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
SAM = "sam@remote.example"
PASSWORD = "pw"

#: Just over 1 MiB once it is a message: a photo of this many random bytes, base64 adds a third.
PHOTO = 780_000


# --------------------------------------------------------------------------- #
# The world: a server built as __main__ builds it, over a file database
# --------------------------------------------------------------------------- #


@dataclass
class World:
    url: str
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]
    client: TestClient


def _provision(factory: sessionmaker[Session]) -> None:
    """Alice (with an alias on another domain) and Bob."""
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
        session.add(UserAddress(user_id=alice.id, address=ALICE_ALIAS))


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    url = f"sqlite+pysqlite:///{tmp_path / 'eas.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    app = build_eas_app(factory, read_factory=read_factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield World(url, engine, factory, read_engine, read_factory, client)
    finally:
        await client.close()
        read_engine.dispose()
        engine.dispose()


def _phone(world: World, device: str = "phone-1") -> EasClient:
    return EasClient(world.client, username=ALICE, password=PASSWORD, device_id=device)


# --------------------------------------------------------------------------- #
# Messages and rows
# --------------------------------------------------------------------------- #


def _compose(
    *,
    to: str | None = BOB,
    cc: str | None = CAROL,
    from_: str = ALICE,
    subject: str = "Photos",
    photos: list[tuple[str, int]] | None = None,
    stamped: bool = False,
    headers: tuple[tuple[str, str], ...] = (),
) -> bytes:
    """What a phone sends: a line of text and, if asked, photos of random bytes. To one local
    recipient (Bob) and Cc one on another server (Carol), by default."""
    message = EmailMessage()
    message["From"] = from_
    if to is not None:
        message["To"] = to
    if cc is not None:
        message["Cc"] = cc
    message["Subject"] = subject
    for name, value in headers:
        message[name] = value
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = "<phone-1@example.com>"
    message.set_content("The photos are attached.\n")
    for number, (name, size) in enumerate(photos or []):
        message.add_attachment(
            random.Random(number).randbytes(size),
            maintype="image",
            subtype="jpeg",
            filename=name,
        )
    return message.as_bytes()


def _source_mail(photos: list[tuple[str, int]] | None = None) -> bytes:
    """A message Sam sent Alice, for SmartReply and SmartForward to answer."""
    message = EmailMessage()
    message["From"] = f"Sam <{SAM}>"
    message["To"] = ALICE
    message["Cc"] = f"Dora <dora@remote.example>, {BOB}"
    message["Subject"] = "Look at these"
    message["Message-ID"] = "<source-1@remote.example>"
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message.set_content("Pictures.\n")
    for number, (name, size) in enumerate(photos or []):
        message.add_attachment(
            random.Random(100 + number).randbytes(size),
            maintype="image",
            subtype="jpeg",
            filename=name,
        )
    return message.as_bytes()


def _user(session: Session, address: str) -> User:
    user = user_by_address(session, address)
    assert user is not None, address
    return user


def _mailbox(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(
        select(Mailbox).where(Mailbox.owner_user_id == _user(session, address).id)
    )
    assert mailbox is not None
    return mailbox


def _seed(world: World, raw: bytes) -> int:
    """File ``raw`` in Alice's Inbox (as if received) and return its ServerId."""
    with session_scope(world.factory) as session:
        return deliver(session, _mailbox(session, ALICE), raw).mid


def _items(world: World, address: str, role: SpecialFolder) -> list[dict[str, Any]]:
    """The items of a folder as plain data: subject, attachment names, the raw MIME."""
    with session_scope(world.factory) as session:
        folder = folder_by_role(session, _mailbox(session, address).id, role)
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


def _outbound(world: World) -> list[OutboundMessage]:
    with session_scope(world.factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here, kept by the row: the rows are used after the session)
        return rows


def _header(raw: bytes, name: str) -> str:
    return str(parse_bytes(header_section(raw), SMTP_POLICY)[name])


def _smart_request(
    command: str,
    item_id: int | str,
    mime: bytes,
    *,
    client_id: str = "c-1",
    replace_mime: bool = False,
    save: bool = True,
) -> Element:
    request = Element("ComposeMail", command)
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "ItemId", text=str(item_id)))
    if replace_mime:
        request.add(Element("ComposeMail", "ReplaceMime"))
    if save:
        request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=mime))
    return request


def _smart(
    phone: EasClient,
    command: str,
    item_id: int | str,
    mime: bytes,
    *,
    client_id: str = "c-1",
    replace_mime: bool = False,
    save: bool = True,
) -> Any:
    request = _smart_request(
        command, item_id, mime, client_id=client_id, replace_mime=replace_mime, save=save
    )
    return phone.send(command, request)


def _status(response: Element | None) -> str | None:
    """The Status of a ComposeMail answer; None for the empty 200 of a success."""
    if response is None:
        return None
    status = response.find("Status")
    assert status is not None and status.text is not None
    return status.text


def _node(element: Element | None, *tags: str) -> Element:
    assert element is not None
    for tag in tags:
        found = element.find(tag)
        assert found is not None, f"missing <{tag}>"
        element = found
    return element


async def _add_appointment(world: World) -> tuple[str, int]:
    """The phone adds an appointment to its Calendar (a Sync Add): its folder id and ServerId."""
    phone = _phone(world)
    with session_scope(world.factory) as session:
        folder = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CALENDAR)
        assert folder is not None
        fid = str(folder.fid)
    key = _node(await phone.sync(fid, "0"), "SyncKey").text
    assert key is not None
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Planning"))
    app.add(Element("Calendar", "StartTime", text="20260713T090000Z"))
    app.add(Element("Calendar", "EndTime", text="20260713T093000Z"))
    app.add(Element("Calendar", "AllDayEvent", text="0"))
    app.add(Element("Calendar", "UID", text="uid-planning-1"))
    added = await phone.sync_add(fid, key, "ev-1", app)
    return fid, int(str(_node(added, "Responses", "Add", "ServerId").text))


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first send, right after it has prepared its wire
    bytes (``_prepare_for_transmission``): between the phases. Before the change that moment was
    inside the write transaction, where a write from ``action`` waits for the lock its own send
    holds. Yields the list of calls so far."""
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


# --------------------------------------------------------------------------- #
# 1. No large work inside a write transaction; the write lock taken once
# --------------------------------------------------------------------------- #


#: The most whole-message parses (of a megabyte) one of these sends makes: 17, 18 and 14 before the
#: change, counted at the email parser. The copies share one reading now.
MOST_WHOLE_PARSES = {"SendMail": 7, "SmartReply": 8, "SmartForward": 4}


@pytest.mark.parametrize("command", ["SendMail", "SmartReply", "SmartForward"])
async def test_a_send_runs_no_large_work_inside_a_write_transaction(
    world: World, command: str
) -> None:
    """A megabyte of photos, one local and one remote recipient and a Sent copy, through each
    command. SendMail and SmartReply carry the photos in their MIME; SmartForward's MIME is the
    phone's text only, and the server merges the source's photo into it."""
    phone = _phone(world)
    photos = [("IMG_0001.jpg", PHOTO)]
    if command == "SendMail":
        send = phone.send_mail(_compose(photos=photos), client_id="c-1", save_to_sent=True)
        shown = ["IMG_0001.jpg"]
    elif command == "SmartReply":
        mid = _seed(world, _source_mail())
        send = _smart(phone, "SmartReply", mid, _compose(photos=photos))
        shown = ["IMG_0001.jpg"]
    else:
        mid = _seed(world, _source_mail([("source.jpg", PHOTO)]))
        send = _smart(phone, "SmartForward", mid, _compose())
        shown = ["source.jpg"]

    with lock_probe() as probe:
        assert await send is None

    probe.assert_nothing_inside_lock()
    assert 0 < len(probe.whole_parses()) <= MOST_WHOLE_PARSES[command], probe.whole_parses()
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert inbox["attachments"] == sent["attachments"] == shown
    (row,) = _outbound(world)
    assert json.loads(row.envelope_to) == [CAROL] and row.client_id == "c-1"
    assert len(row.mime_blob) >= 1024 * 1024


async def test_a_smartforward_of_an_appointment_attaches_it_through_the_read_only_session(
    world: World,
) -> None:
    """The read step works out the appointment's invite.ics (``calendar_item_ics``) from the source
    item on a session that cannot write; the compute step attaches it."""
    _fid, mid = await _add_appointment(world)
    assert await _smart(_phone(world), "SmartForward", mid, _compose()) is None
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert inbox["attachments"] == sent["attachments"] == ["invite.ics"]
    assert b"SUMMARY:Planning" in inbox["mime"]


async def test_the_forwardees_form_of_a_smartforward_is_sent_and_its_retry_is_118(
    world: World,
) -> None:
    """The 16.x form (no MIME: the server composes the message) is sent, with its Sent copy and
    the appointment as invite.ics, and a retry is the same 118 as ever. In this change it was
    composed by the write transaction from the live source item (the read step left it to the
    handler); it has phases of its own, which ``test_forwardees_phases.py``
    pins: what is pinned here is what a client sees."""
    fid, mid = await _add_appointment(world)
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text="fw-1"))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "FolderId", text=fid))
    source.add(Element("ComposeMail", "ItemId", text=str(mid)))
    person = request.add(Element("ComposeMail", "Forwardees")).add(
        Element("ComposeMail", "Forwardee")
    )
    person.add(Element("ComposeMail", "Email", text=CAROL))
    body = request.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="Please come."))

    assert await _phone(world).send("SmartForward", request) is None

    (row,) = _outbound(world)
    assert json.loads(row.envelope_to) == [CAROL] and row.client_id == "fw-1"
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert sent["subject"] == "FW: Planning" and sent["attachments"] == ["invite.ics"]
    # a retry of it is the same 118 as ever
    assert _status(await _phone(world).send("SmartForward", request)) == "118"


def _checked_out(engine: Engine) -> int:
    """How many of the engine's pooled connections are in use now."""
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


async def test_no_connection_is_held_while_a_send_is_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read session is closed before the work starts and the write transaction is not yet
    open: while the message is being prepared, neither engine has a connection checked out."""
    original = submission._prepare_for_transmission
    checked_out: list[tuple[int, int]] = []

    def look(raw: bytes, sender_domain: str) -> Any:
        checked_out.append((_checked_out(world.engine), _checked_out(world.read_engine)))
        return original(raw, sender_domain)

    monkeypatch.setattr(submission, "_prepare_for_transmission", look)
    assert await _phone(world).send_mail(_compose(), client_id="c-1") is None
    assert checked_out == [(0, 0)], "(write engine, read engine)"


async def test_a_send_takes_the_write_lock_once(world: World) -> None:
    """The sign-in check of the request and the look-up the send prepares from are reads: the
    request's one write transaction is the one that stores the message."""
    with lock_probe() as probe:
        assert await _phone(world).send_mail(_compose(), client_id="c-1") is None
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_without_a_read_factory_the_reads_take_the_write_lock_as_they_did(
    tmp_path: Path,
) -> None:
    """``build_eas_app(factory)`` alone is what every other test builds: the sends work, their reads
    go through the write factory."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'plain.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        phone = EasClient(client, username=ALICE, password=PASSWORD)
        assert await phone.send_mail(_compose(), client_id="c-1") is None
        with session_scope(factory) as session:
            assert len(session.scalars(select(OutboundMessage)).all()) == 1
    finally:
        await client.close()
        engine.dispose()


def test_the_sends_and_the_meeting_response_register_a_preparer_and_no_other_command_does() -> None:
    """MeetingResponse is the fourth: the REPLY that carries the
    responder's text is composed before the write transaction, as a send is. Sync is the fifth:
    the drafts it adds and changes are composed before the write transaction too
    (a Sync that carries no draft is not prepared: the preparer's ``applies`` says so)."""
    from pyexchangeserver.eas.commands import PREPARERS, REGISTRY

    assert set(PREPARERS) == {"SendMail", "SmartReply", "SmartForward", "MeetingResponse", "Sync"}
    assert set(PREPARERS) <= set(REGISTRY)


@contextmanager
def no_database() -> Iterator[None]:
    """Nothing opens a session or a connection inside the block."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the database was touched")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "__init__", refuse)
        patch.setattr(Engine, "connect", refuse)
        patch.setattr(Engine, "begin", refuse)
        yield


@pytest.mark.parametrize("command", ["SendMail", "SmartForward"])
async def test_the_compute_step_needs_no_database(world: World, command: str) -> None:
    """The facts are plain data: with the read-only session closed, the work is done with no session
    and no connection to be had, and what comes out is the message ready to be stored."""
    from pyexchangeserver.eas.commands import ReadContext
    from pyexchangeserver.eas.commands.sendmail import _compute, _Facts, _Prepared, _read
    from pyexchangeserver.eas.query import EasQuery

    mid = _seed(world, _source_mail([("source.jpg", 30_000)]))
    if command == "SendMail":
        request = Element("ComposeMail", "SendMail")
        request.add(Element("ComposeMail", "ClientId", text="c-1"))
        request.add(Element("ComposeMail", "SaveInSentItems"))
        request.add(Element("ComposeMail", "Mime", data=_compose(photos=[("a.jpg", 30_000)])))
    else:
        request = _smart_forward_request(mid)
    query = EasQuery(command=command, device_id="phone-1", device_type="Phone")
    with world.read_factory() as session:
        facts = _read(ReadContext(session, _user(session, ALICE), None, query, request), command)
    assert isinstance(facts, _Facts)

    with no_database(), ExitStack() as held:
        prepared = _compute(facts, held)

    assert isinstance(prepared, _Prepared) and prepared.status is None
    assert prepared.submission is not None
    assert prepared.submission.sender == ALICE
    assert prepared.submission.envelope_recipients == (BOB, CAROL)
    assert prepared.submission.wire_reading is not None, "a Sent copy is asked for: read in advance"
    assert (prepared.verb is None) == (command == "SendMail")


async def test_a_request_the_device_field_check_answers_is_not_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oversized device identity is Status 108, answered by the write phase as it always was:
    nothing is read or computed for it."""
    from pyexchangeserver.eas.commands import PREPARERS, Preparer

    steps: list[str] = []

    def read(_rc: object) -> None:
        steps.append("read")

    def compute(_facts: object, _held: object) -> None:
        steps.append("compute")

    monkeypatch.setitem(PREPARERS, "SendMail", Preparer(read=read, compute=compute))
    phone = _phone(world, device="d" * 35)
    response = await phone.send_mail(_compose(), client_id="c-1")
    assert _status(response) == "108"
    assert steps == []
    assert _outbound(world) == []


async def test_a_request_the_write_phase_answers_with_the_policy_key_status_is_not_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phone that presents a policy key the server never issued is told 144 and sends the
    message again after it has provisioned; preparing it now would be seconds of work (and a wait
    for a slot) for nothing."""
    from pyexchangeserver.eas.commands import PREPARERS, Preparer

    steps: list[str] = []

    def read(_rc: object) -> None:
        steps.append("read")

    def compute(_facts: object, _held: object) -> None:
        steps.append("compute")

    monkeypatch.setitem(PREPARERS, "SendMail", Preparer(read=read, compute=compute))
    phone = _phone(world)
    phone.policy_key = 12345
    assert _status(await phone.send_mail(_compose(), client_id="c-1")) == "144"
    assert steps == []
    phone.policy_key = None  # (a client that never provisions is never refused)
    assert await phone.send_mail(_compose(), client_id="c-2") is None
    assert steps == ["read"], "an ordinary request is prepared; this fake read step prepares none"


def _hold_the_write_lock(
    factory: sessionmaker[Session], started: threading.Event, release: threading.Event
) -> None:
    with session_scope(factory) as session:
        session.execute(text("SELECT 1"))  # the first statement is BEGIN IMMEDIATE
        started.set()
        release.wait(30)


async def test_the_sign_in_check_does_not_ask_for_the_write_lock(world: World) -> None:
    """Another writer holds the lock; a wrong password is still told 401 at once. Through the write
    factory it waited out the 5 s busy timeout and failed with a 500 ("database is locked")."""
    started, release = threading.Event(), threading.Event()
    holder = asyncio.create_task(
        asyncio.to_thread(_hold_the_write_lock, world.factory, started, release)
    )
    try:
        assert await asyncio.to_thread(started.wait, 20)
        stranger = EasClient(world.client, username=ALICE, password="not the password")
        began = time.monotonic()
        with pytest.raises(EasClientError) as caught:
            await stranger.folder_sync("0")
        elapsed = time.monotonic() - began
    finally:
        release.set()
        await holder
    assert caught.value.status == 401
    assert elapsed < 3.0, f"the sign-in waited {elapsed:.1f} s for the write lock"


async def test_a_login_that_fails_in_the_preparation_is_refused_without_a_write_transaction(
    world: World,
) -> None:
    """``AuthError`` out of the read phase is still the 401 the transport makes of it, and the
    write lock was never asked for."""
    import base64

    from pyexchangeserver.eas.auth import AuthCache, AuthError
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import _process_command
    from pyexchangeserver.eas.wbxml import encode

    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text="c-1"))
    request.add(Element("ComposeMail", "Mime", data=_compose()))
    token = base64.b64encode(f"{ALICE}:wrong".encode()).decode()
    query = EasQuery(command="SendMail", device_id="phone-1", device_type="Phone")
    with lock_probe() as probe, pytest.raises(AuthError):
        await asyncio.to_thread(
            _process_command,
            world.factory,
            AuthCache(),
            query,
            f"Basic {token}",
            None,
            encode(request),
            None,
            HeaderLimits(),
            world.read_factory,
        )
    assert probe.transactions == []


async def test_main_gives_the_eas_app_the_read_only_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The app ``main()`` serves, with the web UI off (the default): its sign-in check reads through
    the read-only engine, so a wrong password is told 401 while another writer holds the lock; and
    a send through it is stored, with the read-only engine in place."""
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.delenv("PYEXCHANGE_WEB_PORT", raising=False)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    app.on_startup.clear()
    engine = create_db_engine(url)
    factory = create_session_factory(engine)
    _provision(factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    started, release = threading.Event(), threading.Event()
    holder = asyncio.create_task(asyncio.to_thread(_hold_the_write_lock, factory, started, release))
    try:
        assert await asyncio.to_thread(started.wait, 20)
        began = time.monotonic()
        with pytest.raises(EasClientError) as caught:
            await EasClient(client, username=ALICE, password="wrong").folder_sync("0")
        elapsed = time.monotonic() - began
        release.set()
        await holder
        phone = EasClient(client, username=ALICE, password=PASSWORD)
        assert await phone.send_mail(_compose(), client_id="main-1") is None
        with session_scope(factory) as session:
            assert len(session.scalars(select(OutboundMessage)).all()) == 1
    finally:
        release.set()
        await holder
        await client.close()
        engine.dispose()
    assert caught.value.status == 401
    assert elapsed < 3.0, f"the sign-in waited {elapsed:.1f} s for the write lock"


# --------------------------------------------------------------------------- #
# 2. Other writers during a send whose preparation is slow
# --------------------------------------------------------------------------- #


async def test_other_writers_are_not_held_up_by_a_slow_preparation(world: World) -> None:
    """The first large parse of a megabyte SendMail sleeps 6 s (longer than the 5 s busy timeout).
    Meanwhile a second device's FolderSync and small SendMail, and a direct write from another
    thread, all succeed at once. Before the change the sleep was inside the lock and each of them
    failed after 5 s: HTTP 500, "database is locked"."""
    big = _compose(photos=[("IMG_0001.jpg", PHOTO)])
    other = _phone(world, "phone-2")

    def direct_write() -> str:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))
        return "written"

    with slow_first_large_parse(6.0) as slow:
        sending = asyncio.create_task(
            _phone(world).send_mail(big, client_id="big-1", save_to_sent=True)
        )
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            other.folder_sync("0"),
            other.send_mail(_compose(subject="small"), client_id="small-1"),
            asyncio.to_thread(direct_write),
            return_exceptions=True,
        )
        others_took = time.monotonic() - began
        still_preparing = not sending.done()
        result = await sending

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert still_preparing, "the others finished while the large send was still being prepared"
    assert result is None
    assert [item["subject"] for item in _items(world, BOB, SpecialFolder.INBOX)] == [
        "small",
        "Photos",
    ]


async def test_several_sends_at_once_all_succeed(world: World) -> None:
    """Eight sends from four devices at once, through the read-only engine and the write engine's
    one lock: each is answered, and each message is stored once."""
    phones = [_phone(world, f"phone-{n}") for n in range(4)]
    answers = await asyncio.gather(
        *(
            phone.send_mail(_compose(subject=f"s{n}-{m}"), client_id=f"c-{n}-{m}")
            for n, phone in enumerate(phones)
            for m in range(2)
        )
    )
    assert answers == [None] * 8
    assert len(_outbound(world)) == 8
    assert len(_items(world, BOB, SpecialFolder.INBOX)) == 8
    assert len(_items(world, ALICE, SpecialFolder.SENT)) == 8


# --------------------------------------------------------------------------- #
# 3. Races between the phases
# --------------------------------------------------------------------------- #


async def test_two_sends_with_one_client_id_send_once_and_the_other_is_told_118(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both are prepared before either commits (each waits for the other at the end of its
    preparation), so each found the ClientId unused; the commits are one after the other, and the
    second finds the row of the first. Before the change the second could not even start preparing
    while the first held the lock."""
    original = submission._prepare_for_transmission
    meeting = threading.Barrier(2, timeout=15)

    def meet(raw: bytes, sender_domain: str) -> Any:
        result = original(raw, sender_domain)
        meeting.wait()
        return result

    monkeypatch.setattr(submission, "_prepare_for_transmission", meet)
    phone = _phone(world)
    mime = _compose(stamped=True)
    answers = await asyncio.gather(
        phone.send_mail(mime, client_id="twice-1"), phone.send_mail(mime, client_id="twice-1")
    )

    assert sorted(_status(answer) or "sent" for answer in answers) == ["118", "sent"]
    assert len(_outbound(world)) == 1
    assert len(_items(world, BOB, SpecialFolder.INBOX)) == 1
    assert len(_items(world, ALICE, SpecialFolder.SENT)) == 1


async def test_a_source_deleted_between_the_phases_is_told_150_and_nothing_is_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = _seed(world, _source_mail([("source.jpg", 60_000)]))

    def delete_the_source() -> None:
        with session_scope(world.factory) as session:
            source = session.scalar(
                select(Item).where(Item.mailbox_id == _mailbox(session, ALICE).id, Item.mid == mid)
            )
            assert source is not None
            delete_item(session, source)

    with after_the_first_preparation(monkeypatch, delete_the_source) as calls:
        answer = await _smart(_phone(world), "SmartForward", mid, _compose())

    assert calls, "the message was prepared first"
    assert answer is not None and answer.tag == "SmartForward"
    assert _status(answer) == "150"
    assert _outbound(world) == []
    assert _items(world, BOB, SpecialFolder.INBOX) == []
    assert _items(world, ALICE, SpecialFolder.SENT) == []


async def test_a_source_changed_between_the_phases_sends_what_it_holds_at_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A SmartForward merges the source's attachments in. One of the two is removed between the
    phases: the message that goes out has the one that is left, and every copy of it. The journal
    says that the work was done again inside the transaction, and why."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.eas.commands.sendmail")
    mid = _seed(world, _source_mail([("one.jpg", 40_000), ("two.jpg", 40_000)]))

    def remove_the_second() -> None:
        with session_scope(world.factory) as session:
            two = session.scalar(select(Attachment).where(Attachment.name == "two.jpg"))
            assert two is not None
            remove_attachment(session, two)

    with after_the_first_preparation(monkeypatch, remove_the_second) as calls:
        assert await _smart(_phone(world), "SmartForward", mid, _compose()) is None

    assert len(calls) == 2, "prepared once more, in the transaction"
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EAS SmartForward is prepared again inside its transaction: the source changed "
        "since it was read"
    ]
    (row,) = _outbound(world)
    assert b"two.jpg" not in row.mime_blob and b"one.jpg" in row.mime_blob
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert inbox["attachments"] == sent["attachments"] == ["one.jpg"]
    assert inbox["mime"] == sent["mime"] == row.mime_blob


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
    send was prepared; at the commit her identity reads differently, and the message is gated again:
    what goes out is what a send made at the commit would send, and its envelope sender follows."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.eas.commands.sendmail")

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                add_alias(session, _user(session, ALICE), alias)

    with after_the_first_preparation(monkeypatch, change_the_alias) as calls:
        answer = await _phone(world).send_mail(_compose(from_=alias), client_id="c-1")

    assert answer is None
    assert len(calls) == 2, "prepared once more, in the transaction"
    assert any(
        "prepared again" in r.getMessage() and "the caller's addresses" in r.getMessage()
        for r in caplog.records
    )
    (row,) = _outbound(world)
    assert _header(row.mime_blob, "From") == from_after
    assert row.envelope_from == from_after
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    assert _header(inbox["mime"], "From") == from_after


async def test_a_from_the_caller_owns_goes_out_as_written_with_its_alias_as_the_envelope_sender(
    world: World,
) -> None:
    """SPF alignment: nothing changes for the common case: the alias stays the From, and
    the envelope sender is the alias, resolved with no database in the preparation."""
    mime = _compose(from_=f"Alice A <{ALICE_ALIAS}>", stamped=True)
    assert await _phone(world).send_mail(mime, client_id="c-1") is None
    (row,) = _outbound(world)
    assert row.envelope_from == ALICE_ALIAS
    assert _header(row.mime_blob, "From") == f"Alice A <{ALICE_ALIAS}>"


async def test_a_large_message_holds_its_slot_through_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With one slot (and the threshold lowered, so that no megabyte is needed), a send that is in
    its commit still holds it: the next large send waits for it, and gets in when the commit is
    over."""
    from pyexchangeserver.eas.commands import sendmail

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    entered: list[bytes] = []
    original_prepare = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str) -> Any:
        entered.append(raw[:200])
        return original_prepare(raw, sender_domain)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    committing, resume = threading.Event(), threading.Event()
    original_commit = sendmail.commit_submission

    def commit_when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(sendmail, "commit_submission", commit_when_told)
    first = asyncio.create_task(
        _phone(world).send_mail(_compose(photos=[("a.jpg", 40_000)]), client_id="first-1")
    )
    await _until(committing.is_set, "the first send to be in its commit")
    second = asyncio.create_task(
        _phone(world, "phone-2").send_mail(
            _compose(photos=[("b.jpg", 40_000)], subject="second"), client_id="second-1"
        )
    )
    try:
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the second send to wait for the slot",
        )
        assert len(entered) == 1, "the second send began its work beside the first's commit"
    finally:
        resume.set()
    assert await first is None and await second is None
    assert len(entered) == 2
    assert len(_outbound(world)) == 2


async def test_a_large_send_waits_for_its_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is taken before the transaction opens. While a large send waits for one, a second
    device's requests and a direct write go through: it holds no write lock while it waits (inside
    the transaction it would have held it for up to LARGE_SEND_WAIT, 120 s)."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    other = _phone(world, "phone-2")

    def direct_write() -> None:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))

    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(
            _phone(world).send_mail(_compose(photos=[("a.jpg", 40_000)]), client_id="c-1")
        )
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the large send to wait for the slot",
        )
        began = time.monotonic()
        await asyncio.gather(other.folder_sync("0"), asyncio.to_thread(direct_write))
        assert time.monotonic() - began < 4.0
        assert not waiting.done()
    finally:
        held.__exit__(None, None, None)
    assert await waiting is None


async def test_a_large_send_that_fails_in_its_commit_gives_its_slot_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is let go when the request ends, whatever way it ends: with one slot, the send after
    a failed one is not left waiting for it (a leaked slot would hold it for LARGE_SEND_WAIT)."""
    from pyexchangeserver.eas.commands import sendmail

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    original = sendmail.commit_submission
    calls: list[int] = []

    def fail_the_first(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the commit failed (a test)")
        return original(*args, **kwargs)

    monkeypatch.setattr(sendmail, "commit_submission", fail_the_first)
    with pytest.raises(EasClientError) as caught:
        await _phone(world).send_mail(_compose(photos=[("a.jpg", 40_000)]), client_id="fails-1")
    assert caught.value.status == 500
    assert _outbound(world) == [], "nothing of the failed send was stored"

    began = time.monotonic()
    next_send = _phone(world).send_mail(_compose(photos=[("b.jpg", 40_000)]), client_id="next-1")
    assert await next_send is None
    assert time.monotonic() - began < 3.0, "it waited for a slot that was not given back"
    assert len(_outbound(world)) == 1


# --------------------------------------------------------------------------- #
# 4. The order of the answers
# --------------------------------------------------------------------------- #


async def test_a_retried_send_is_told_118_before_the_checks_that_need_a_parse(world: World) -> None:
    """A ClientId already used: 118 whatever the retried MIME is like (no recipient: 119 would be
    next; no header field: 107). A MIME over the header limit is 120 first, even for a retry."""
    phone = _phone(world)
    assert await phone.send_mail(_compose(), client_id="used-1") is None
    nobody = _compose(to=None, cc=None)
    assert _status(await phone.send_mail(nobody, client_id="used-1")) == "118"
    assert _status(await phone.send_mail(b"no header at all\r\n", client_id="used-1")) == "118"
    oversize = _compose(headers=(("X-Pad", "x" * 300_000),))
    assert _status(await phone.send_mail(oversize, client_id="used-1")) == "120"
    assert len(_outbound(world)) == 1


async def test_a_message_that_cannot_be_sent_is_answered_in_the_order_it_always_was(
    world: World,
) -> None:
    phone = _phone(world)
    assert _status(await phone.send_mail(_compose(to=None, cc=None), client_id="a")) == "119"
    assert _status(await phone.send_mail(b"\r\n\r\nbody only\r\n", client_id="b")) == "107"
    oversize = _compose(headers=(("X-Pad", "x" * 300_000),))
    assert _status(await phone.send_mail(oversize, client_id="c")) == "120"
    assert _status(await phone.send_mail(_compose(), client_id="d" * 41)) == "103"
    assert _status(await phone.send_mail(_compose(), client_id="e", account_id="9")) == "166"
    # ... 166 is after the send: the message went, once
    assert len(_outbound(world)) == 1 and len(_items(world, BOB, SpecialFolder.INBOX)) == 1


async def test_a_deleted_source_is_told_150_before_a_used_client_id_is_told_118(
    world: World,
) -> None:
    mid = _seed(world, _source_mail())
    phone = _phone(world)
    assert await _smart(phone, "SmartReply", mid, _compose(), client_id="used-1") is None
    assert _status(await _smart(phone, "SmartReply", mid, _compose(), client_id="used-1")) == "118"
    assert (
        _status(await _smart(phone, "SmartReply", 999_999, _compose(), client_id="used-1")) == "150"
    )


async def test_a_failure_of_the_appointments_ics_comes_after_the_answers_that_precede_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SmartForward of an appointment (no ReplaceMime) works the appointment out as an invite.ics
    only once its message has passed 120, 118, 107 and 119 (and been stamped for threading). When
    that raises, a request one of those answers still gets its answer, and one that would be sent
    fails there, with nothing stored, as it always did: the read step works the ics out earlier,
    so it keeps the exception until that point. A ReplaceMime never asks for the ics."""
    from pyexchangeserver.eas.commands import sendmail

    _fid, mid = await _add_appointment(world)
    phone = _phone(world)
    assert await _smart(phone, "SmartForward", mid, _compose(), client_id="used-1") is None

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("the appointment cannot be written as iCalendar (injected by the test)")

    monkeypatch.setattr(sendmail, "calendar_item_ics", broken)
    oversize = _compose(headers=(("X-Pad", "x" * 300_000),))
    nobody, no_header = _compose(to=None, cc=None), b"\r\n\r\nbody only\r\n"
    assert _status(await _smart(phone, "SmartForward", mid, oversize, client_id="a")) == "120"
    assert (
        _status(await _smart(phone, "SmartForward", mid, _compose(), client_id="used-1")) == "118"
    )
    assert _status(await _smart(phone, "SmartForward", mid, no_header, client_id="b")) == "107"
    assert _status(await _smart(phone, "SmartForward", mid, nobody, client_id="c")) == "119"

    with pytest.raises(EasClientError) as caught:
        await _smart(phone, "SmartForward", mid, _compose(), client_id="fails-1")
    assert caught.value.status == 500
    assert [row.client_id for row in _outbound(world)] == ["used-1"], "nothing of it is stored"
    assert len(_items(world, BOB, SpecialFolder.INBOX)) == 1
    assert len(_items(world, ALICE, SpecialFolder.SENT)) == 1

    replaced = await _smart(
        phone, "SmartForward", mid, _compose(), client_id="d", replace_mime=True
    )
    assert replaced is None, "the client's MIME is the whole message: the ics is never asked for"

    # The same when the handler does all three phases itself (nothing was prepared for it).
    from pyexchangeserver.eas.commands import EasContext
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import get_or_create_device

    query = EasQuery(command="SmartForward", device_id="phone-1", device_type="Phone")

    def inline(mime: bytes, client_id: str) -> Element | None:
        request = _smart_request("SmartForward", mid, mime, client_id=client_id)
        with session_scope(world.factory) as session:
            user = _user(session, ALICE)
            device = get_or_create_device(session, user, query)
            return sendmail.handle_smart_forward(EasContext(session, user, device, query, request))

    assert _status(inline(_compose(), "used-1")) == "118"
    assert _status(inline(nobody, "e")) == "119"
    with pytest.raises(ValueError, match="injected by the test"):
        inline(_compose(), "fails-2")
    assert [row.client_id for row in _outbound(world)] == ["used-1", "d"], "and nothing more"


# --------------------------------------------------------------------------- #
# 4b. The facts the read step copies
# --------------------------------------------------------------------------- #


def _smart_forward_request(mid: int, *, replace_mime: bool = False) -> Element:
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text="c-1"))
    request.add(Element("ComposeMail", "Source")).add(
        Element("ComposeMail", "ItemId", text=str(mid))
    )
    if replace_mime:
        request.add(Element("ComposeMail", "ReplaceMime"))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=_compose()))
    return request


@pytest.mark.parametrize("replace_mime", [False, True])
async def test_the_read_step_copies_the_sources_attachments_as_rows_no_session_ever_saw(
    world: World, replace_mime: bool
) -> None:
    """A SmartForward that merges the source in is handed its attachments as plain rows: not
    persistent, not pending in the read-only session, with the bytes and the columns
    ``append_attachments`` reads. A ReplaceMime reads none."""
    from sqlalchemy import inspect

    from pyexchangeserver.eas.commands import ReadContext
    from pyexchangeserver.eas.commands.sendmail import _Facts, _read
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.sendidentity import read_caller_identity

    mid = _seed(world, _source_mail([("one.jpg", 30_000), ("two.jpg", 20_000)]))
    query = EasQuery(command="SmartForward", device_id="phone-1", device_type="Phone")
    with world.read_factory() as session:
        request = _smart_forward_request(mid, replace_mime=replace_mime)
        rc = ReadContext(session, _user(session, ALICE), None, query, request)
        facts = _read(rc, "SmartForward")
        assert isinstance(facts, _Facts) and facts.source is not None
        assert facts.identity == read_caller_identity(session, _user(session, ALICE))
        assert facts.client_used is False and facts.save is True and facts.client_id == "c-1"
        rows = facts.source.attachments
        if replace_mime:
            assert rows == ()
        else:
            assert [(r.name, len(r.content or b""), r.attach_number) for r in rows] == [
                ("one.jpg", 30_000, 0),
                ("two.jpg", 20_000, 1),
            ]
            assert all(inspect(r).transient and r not in session for r in rows)
            assert all(r.content_type == "image/jpeg" and not r.is_inline for r in rows)
        assert not session.new and not session.dirty and not session.deleted
        assert (facts.source.mid, facts.source.message_class) == (mid, "IPM.Note")
        assert facts.source.internet_message_id == "<source-1@remote.example>"


def test_the_reply_state_is_worked_out_from_plain_facts() -> None:
    from pyexchangeserver import replystate
    from pyexchangeserver.eas.commands.sendmail import _answer_verb

    sam, dora, bob = SAM, "dora@remote.example", BOB
    source = [(0, f" {sam.upper()} "), (1, ALICE), (2, dora), (2, bob)]  # ORIG, TO, CC, CC
    own = frozenset({ALICE, ALICE_ALIAS})
    only_the_sender = frozenset({sam})
    also_dora = frozenset({sam, dora})
    assert _answer_verb("SmartReply", source, only_the_sender, own) == replystate.REPLY_TO_SENDER
    assert _answer_verb("SmartReply", source, also_dora, own) == replystate.REPLY_TO_ALL
    assert _answer_verb("SmartReply", source, frozenset({ALICE}), own) == replystate.REPLY_TO_SENDER
    assert _answer_verb("SmartForward", source, also_dora, own) == replystate.FORWARD
    assert _answer_verb("SmartReply", [], also_dora, own) == replystate.REPLY_TO_SENDER


# --------------------------------------------------------------------------- #
# 5. The identity gate as a decision over facts
# --------------------------------------------------------------------------- #

DAVE = "dave@example.com"
DAVE_ALIAS = "d@dave.test"
FRANK = "frank@example.com"
GINA = "gina@example.com"
STRANGER = "stranger@elsewhere.example"
#: A header that the reader cannot vouch for (long, junk after the address): it reads as nobody.
PADDING = " " * 600


def _gate_world(session: Session) -> None:
    """Alice (the caller of most cases) with an alias; Dave, who lets Alice send on his behalf
    (and has an alias); Frank, whose delegate record for Alice is not a send grant; Gina, with
    nothing to do with anybody, whose alias is an address that is Bob's primary address; Bob, whose
    alias was stored in mixed case. Alice also lets Dave send on her behalf."""
    alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
    bob = create_user(session, BOB, PASSWORD, display_name="Bob")
    dave = create_user(session, DAVE, PASSWORD, display_name="Dave")
    frank = create_user(session, FRANK, PASSWORD, display_name="Frank")
    gina = create_user(session, GINA, PASSWORD, display_name="Gina")
    session.add_all(
        [
            UserAddress(user_id=alice.id, address=ALICE_ALIAS),
            UserAddress(user_id=dave.id, address=DAVE_ALIAS),
            UserAddress(user_id=bob.id, address="Robert@Example.COM"),
            UserAddress(user_id=gina.id, address=BOB),  # shadowed: user_by_address finds Bob first
        ]
    )
    session.flush()
    assert alice.mailbox and dave.mailbox and frank.mailbox
    set_delegate(session, dave.mailbox, alice, can_send_on_behalf=True)
    set_delegate(session, frank.mailbox, alice, can_send_on_behalf=False)
    set_delegate(session, alice.mailbox, dave, can_send_on_behalf=True)


#: The From headers: an address as the caller (or somebody else) might write it, then the shapes.
FROMS: list[str | None] = [
    ALICE,
    f"Alice Example <{ALICE}>",
    "ALICE@Example.COM",
    ALICE_ALIAS,
    "A@ALIAS.TEST",
    f"Alice As Alias <{ALICE_ALIAS}>",
    DAVE,
    f"Dave <{DAVE.upper()}>",
    DAVE_ALIAS,
    FRANK,
    GINA,
    BOB,
    "robert@example.com",
    STRANGER,
    f"{ALICE}, {BOB}",
    f"Team: {ALICE}, {BOB};",
    f"<{ALICE}>junk.test{PADDING}",
    "",
    None,
]
SENDERS: list[str | None] = [
    None,
    ALICE,
    ALICE_ALIAS,
    DAVE,
    BOB,
    GINA,
    f"{ALICE}, {BOB}",
    f"<{ALICE}>junk.test{PADDING}",
    "",
]
CALLERS = [ALICE, DAVE, GINA, BOB]


def _gate_message(from_: str | None, sender: str | None, extra_from: bool = False) -> bytes:
    lines = []
    if from_ is not None:
        lines.append(f"From: {from_}")
    if extra_from:
        lines.append(f"From: {STRANGER}")
    if sender is not None:
        lines.append(f"Sender: {sender}")
    lines += ["To: z@z.test", "Subject: gate", "Date: Mon, 26 Oct 2026 10:00:00 +0000"]
    return ("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode()


def _old_enforce_send_identity(
    session: Session, caller: User, raw: bytes
) -> tuple[bytes, tuple[str | None, str | None, bool]]:
    """``smtp.submission.enforce_send_identity`` as it was before this change, copied (the decision
    is also returned): the reference the new gate is held to."""
    raw = defang_headers(raw)
    message = parse_bytes(raw, SMTP_POLICY)
    from_addresses = header_addresses(message, "From")
    from_user = user_by_address(session, from_addresses[0]) if len(from_addresses) == 1 else None
    owns_from = from_user is not None and from_user.id == caller.id
    on_behalf = False
    if from_user is not None and not owns_from and from_user.mailbox is not None:
        grant = get_delegate(session, from_user.mailbox.id, caller.id)
        on_behalf = grant is not None and grant.can_send_on_behalf

    sender_addresses = header_addresses(message, "Sender")
    sender_user = (
        user_by_address(session, sender_addresses[0]) if len(sender_addresses) == 1 else None
    )
    sender_is_caller = sender_user is not None and sender_user.id == caller.id

    new_from = None if owns_from or on_behalf else caller.primary_address
    new_sender = caller.primary_address if on_behalf and not sender_is_caller else None
    drop_sender = has_header(message, "Sender") and not sender_is_caller
    decision = (new_from, new_sender, drop_sender)
    if new_from is None and new_sender is None and not drop_sender:
        return raw, decision
    if new_from is not None:
        del message["From"]
        message["From"] = new_from
    if new_sender is not None or drop_sender:
        del message["Sender"]
        if new_sender is not None:
            message["Sender"] = new_sender
    return message.as_bytes(), decision


def test_the_gate_decides_as_enforce_send_identity_did_over_a_grid(session: Session) -> None:
    """Every From and Sender above, for four callers, byte for byte: the old function's output and
    decision against the new gate's (``enforce_send_identity`` now, and ``gate_send_identity`` from
    a ``CallerIdentity`` read once), and the envelope sender of the gated bytes against
    ``_aligned_envelope_sender``. The grid has the caller's own primary and an alias in another
    case, a grantor with and without the send grant, another local user, an unknown address, an
    alias that another user's primary address shadows, no From, two From mailboxes (in one field,
    in two, as a group), and a Sender that is the caller / someone else / several / unreadable."""
    from pyexchangeserver.sendidentity import (
        aligned_envelope_sender,
        decide_send_identity,
        gate_send_identity,
        read_caller_identity,
        read_identity_headers,
    )

    _gate_world(session)
    compared = 0
    unchanged = rewritten = on_behalf_of = 0
    for address in CALLERS:
        caller = _user(session, address)
        identity = read_caller_identity(session, caller)
        mailbox = _mailbox(session, address)
        for from_, sender, extra in itertools.product(FROMS, SENDERS, (False, True)):
            if extra and (from_ is None or sender is not None):
                continue  # (a second From field, on top of the first, with no Sender to confuse)
            raw = _gate_message(from_, sender, extra)
            expected, decision = _old_enforce_send_identity(session, caller, raw)
            where = f"caller {address}, From {str(from_)[:40]!r}, Sender {str(sender)[:40]!r}"

            assert submission.enforce_send_identity(session, caller, raw) == expected, where
            assert gate_send_identity(identity, raw) == expected, where
            headers = read_identity_headers(defang_headers(raw))
            new = decide_send_identity(identity, headers)
            assert (new.new_from, new.new_sender, new.drop_sender) == decision, where
            old_sender = (
                submission._aligned_envelope_sender(session, mailbox, expected)
                or mailbox.owner.primary_address
            )
            assert aligned_envelope_sender(identity, expected) == old_sender, where
            compared += 1
            unchanged += expected == defang_headers(raw)
            rewritten += decision[0] is not None
            on_behalf_of += decision[1] is not None
    # the grid reaches each outcome (passes untouched, From rewritten, Sender forced) many times
    counts = f"{compared=} {unchanged=} {rewritten=} {on_behalf_of=}"
    assert compared > 700 and unchanged > 20 and rewritten > 100 and on_behalf_of > 10, counts
    print(counts)


def test_the_identity_is_what_user_by_address_resolves(session: Session) -> None:
    from pyexchangeserver.sendidentity import CallerIdentity, read_caller_identity

    _gate_world(session)
    alice = _user(session, ALICE)
    identity = read_caller_identity(session, alice)
    assert isinstance(identity, CallerIdentity)
    assert identity.user_id == alice.id and identity.primary_address == ALICE
    assert identity.owned == {ALICE, ALICE_ALIAS}
    # Dave's addresses (he has given Alice the grant), mapped to his primary address; not Frank's
    # (a delegate record without the send grant), not Gina's or Bob's (nothing)
    assert dict(identity.on_behalf) == {DAVE: DAVE, DAVE_ALIAS: DAVE}
    assert identity.owns("Alice@EXAMPLE.com") and identity.owns(ALICE_ALIAS.upper())
    assert identity.on_behalf_of(DAVE_ALIAS.upper()) == DAVE
    assert identity.on_behalf_of(FRANK) is None and identity.on_behalf_of(ALICE) is None
    for address in [*identity.owned, *dict(identity.on_behalf)]:
        assert user_by_address(session, address) is not None

    gina = read_caller_identity(session, _user(session, GINA))
    assert gina.owned == {GINA}, "an alias that is another user's primary address is not hers"
    assert user_by_address(session, BOB) is not None and _user(session, BOB).primary_address == BOB
    bob = read_caller_identity(session, _user(session, BOB))
    assert bob.owned == {BOB, "robert@example.com"}, "stored in mixed case, matched case-folded"


def test_two_readings_of_one_caller_are_equal_until_the_gate_would_decide_differently(
    session: Session,
) -> None:
    """The commit compares the identity it reads with the one the decision was made on."""
    from pyexchangeserver.sendidentity import read_caller_identity

    _gate_world(session)
    alice = _user(session, ALICE)
    first = read_caller_identity(session, alice)
    assert read_caller_identity(session, alice) == first
    assert hash(first) == hash(read_caller_identity(session, alice))

    add_alias(session, alice, "new@alias.test")
    after_alias = read_caller_identity(session, alice)
    assert after_alias != first and "new@alias.test" in after_alias.owned
    remove_alias(session, "new@alias.test")
    assert read_caller_identity(session, alice) == first

    dave = _user(session, DAVE)
    assert dave.mailbox is not None
    set_delegate(session, dave.mailbox, alice, can_send_on_behalf=False)
    assert read_caller_identity(session, alice) != first, "a revoked grant"
    set_delegate(session, dave.mailbox, alice, can_send_on_behalf=True)
    add_alias(session, dave, "d2@dave.test")
    assert read_caller_identity(session, alice) != first, "a grantor's new address"


def test_a_message_that_passes_the_gate_is_not_parsed_whole(session: Session) -> None:
    """The gate read the whole message to learn two headers; a megabyte of photos was decoded for
    them. Now the header block is read, and a header that has to change is changed on the header
    block: the message is never parsed whole, nor written from a tree."""
    _gate_world(session)
    alice = _user(session, ALICE)
    big = _compose(photos=[("IMG_0001.jpg", PHOTO)], stamped=True)
    with lock_probe() as probe:
        assert submission.enforce_send_identity(session, alice, big) == big
    probe.assert_whole_parses(0)
    assert probe.decodes() == [] and probe.serializations() == []

    stranger = _compose(photos=[("IMG_0001.jpg", PHOTO)], from_=STRANGER, stamped=True)
    with lock_probe() as probe:
        out = submission.enforce_send_identity(session, alice, stranger)
    probe.assert_whole_parses(0)
    assert probe.serializations() == []
    assert _header(out, "From") == ALICE
