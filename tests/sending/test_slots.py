"""Nothing waits for a large-message slot inside a write transaction.

A converted send takes its large-message slot BEFORE its write transaction and holds it through
the commit, so the callers of ``submit()`` that were left were the ones that send from INSIDE a
transaction: UpdateItem's sending dispositions, which stayed inline; and one more that composed and
submitted inside the transaction, EWS CreateItem's ``ReplyToItem`` / ``ForwardItem``. (The rule
actions that send, which were the first of these, are composed after the delivery's commit now:
they wait for their slot like any converted send, outside the transaction. The tests of sections 1
and 4 below say how. EAS SmartForward of a calendar item in its ``Forwardees`` form was one of
these until it was made a send of three phases: it waits for its slot outside the transaction like
the others, and its test is
``test_forwardees_phases.py::test_a_large_body_waits_for_its_slot_outside_any_write_
transaction``. UpdateItem's sending dispositions and the response objects were the last: they wait
for their slot outside their transactions, and their tests are
``test_ews_phases.py::test_a_large_update_waits_for_its_slot_outside_any_write_transaction``
and ``::test_a_large_response_waits_for_its_slot_outside_any_write_transaction``.)
``submit()`` used to wait for its slot, as every caller was inside its transaction: with the slots
taken by others it held the database's one write lock for up to ``LARGE_SEND_WAIT`` (120 s), and
every other writer gave up at its 5 s busy timeout. It also made one hazard of the interim real: a
converted send holds its slot while it waits for the write lock, a delivery that forwards a large
message holds that lock while it waits for a slot, and neither can give way. The send failed with
"database is locked" after the busy timeout.

Now ``submit()`` takes a slot only when one is free at once, and otherwise goes ahead without one,
logging the size. These tests pin:

* that a rule's forward, with every slot taken by others, waits for its slot after the delivery's
  commit and not inside the transaction (it was made inside it, and went ahead without a slot,
  before the rule actions were moved out);
* that a converted path (EAS SendMail, EWS CreateItem SendOnly) still WAITS for its slot while
  every slot is taken, and does so outside any write transaction (these passed before that change
  as well: they guard what it must not change);
* that the interim hazard is gone: a converted large send that holds its slot while it waits for
  the write lock, and a delivery that holds that lock whose rule's forward needs a slot (inside its
  transaction once, and so waiting for the slot with the lock held; after its
  commit now), both complete;
* ``submit()`` itself, with every slot taken.

The slot tests use sizes, not megabytes (the keeper only reads the number): the threshold is
lowered to 30 KB. Names the change adds are used where they are needed, so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session

from inprocess_server import Account, InProcessServer
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.auth import submit_as
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe

OWNER = "alice@example.com"
OTHER = "bob@example.com"
EXTERNAL = "olivia@remote.example"
REMOTE = "carol@remote.example"
FORWARD_TO = "dan@remote.example"
PASSWORD = "pw"

#: The size from which a message is large in these tests (the production threshold is 1 MiB).
LARGE = 30_000
#: How long a step that must not wait for a slot may take. The wait it would otherwise make lasts
#: ``LARGE_SEND_WAIT``, which the tests set to 30 s: a failing test says so after this long.
PATIENCE = 10.0
#: A slot held for a test lets go by itself after this long, so that a failing test never hangs.
HOLD_LIMIT = 60.0

#: What the delivery's peer says (the mail comes from outside).
FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": EXTERNAL,
}

#: Argon2 is slow on purpose and every test seeds accounts: they share this one hash of "pw".
_PW_HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


@pytest.fixture
def slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Large messages from 30 KB, two slots (as in production), a keeper of its own (nothing an
    earlier test left held is in the way) and a wait that a failing test does not sit through for
    two minutes."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", LARGE)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 2)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 30.0)
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())


@pytest_asyncio.fixture
async def server(tmp_path: Path, slots: None) -> AsyncIterator[InProcessServer]:
    """EAS, EWS and the store as ``__main__`` builds them, with Alice and Bob."""
    accounts = [Account(OWNER, PASSWORD), Account(OTHER, PASSWORD)]
    async with InProcessServer(tmp_path / "server", accounts) as running:
        yield running


# --------------------------------------------------------------------------- #
# Messages, rows and the log
# --------------------------------------------------------------------------- #


def _wide_note(chars: int = 12_000) -> bytes:
    """Mail from outside for Alice: 8-bit UTF-8 text in ONE long line, 24 KB in all, so that it is
    under the 30 KB mark. Forwarding it re-encodes the text as base64 (a text part keeps lines of
    78 characters at most), which makes the forward a third larger than the message: over the
    mark."""
    head = (
        f"From: Olivia <{EXTERNAL}>\r\nTo: {OWNER}\r\nSubject: Figures in one line\r\n"
        "Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <wide@remote.example>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\n"
    ).encode("ascii")
    raw = head + ("é" * chars).encode("utf-8") + b"\r\n"
    assert len(raw) < LARGE
    return raw


def _mail(*, size: int, sender: str = OTHER, subject: str = "Photos") -> bytes:
    """A message of at least ``size`` bytes, to Carol (on another server): a line of text and a
    file of random bytes."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = REMOTE
    message["Subject"] = subject
    message.set_content("The file is attached.\n")
    message.add_attachment(
        random.Random(1).randbytes(size * 3 // 4 + 100),
        maintype="application",
        subtype="octet-stream",
        filename="file.bin",
    )
    raw = message.as_bytes()
    assert len(raw) >= size
    return raw


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _add_forward_rule(server: InProcessServer, address: str = OWNER) -> None:
    with session_scope(server.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=_mailbox(session, address).id,
                rule_id=uuid4().hex,
                display_name="forward everything",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": [FORWARD_TO]}]),
            )
        )


def _outbound(server: InProcessServer) -> list[OutboundMessage]:
    with session_scope(server.factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here, kept by the row: the rows are used after the session)
        return rows


def _subjects(server: InProcessServer, address: str, role: SpecialFolder) -> list[str]:
    with session_scope(server.factory) as session:
        folder = folder_by_role(session, _mailbox(session, address).id, role)
        assert folder is not None
        rows = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [row.subject or "" for row in rows]


def _direct_write(server: InProcessServer) -> None:
    """Another writer: a row added by a thread of its own, which needs the write lock. It is an
    address of Alice's, not of Bob's who sends in the tests that use it: a change to the sender's
    own addresses would make a prepared send prepare again in its transaction."""
    with session_scope(server.factory) as session:
        user = user_by_address(session, OWNER)
        assert user is not None
        session.add(UserAddress(user_id=user.id, address="ally@example.com"))


def _keeper_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the slot keeper said, in the order it said it."""
    return [r.getMessage() for r in caplog.records if r.name == submission.logger.name]


def _without_a_slot(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines that say a send went ahead without a slot because none was free."""
    return [line for line in _keeper_lines(caplog) if "found no free large-send slot" in line]


def _waits(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines that say a send waits for a slot."""
    return [line for line in _keeper_lines(caplog) if "waits for a large-send slot" in line]


def _size_in(line: str) -> int:
    found = re.match(r"a send of (\d+) bytes", line)
    assert found, line
    return int(found.group(1))


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# Who holds what
# --------------------------------------------------------------------------- #


class HeldSlots:
    """Large-message slots that other threads hold until they are told to let go: what a long send
    in progress looks like to the one that comes after it. ``HeldSlots(2)`` is every slot."""

    def __init__(self, count: int = 2) -> None:
        size = submission.LARGE_SEND_BYTES + 1_000
        self._release = [threading.Event() for _ in range(count)]
        self._held = [threading.Event() for _ in range(count)]
        self._threads = [
            threading.Thread(target=self._hold, args=(n, size), daemon=True, name=f"holder-{n}")
            for n in range(count)
        ]

    def _hold(self, n: int, size: int) -> None:
        with submission.large_message_slot(size):
            self._held[n].set()
            self._release[n].wait(HOLD_LIMIT)

    def __enter__(self) -> HeldSlots:
        for thread, held in zip(self._threads, self._held, strict=True):
            thread.start()  # (one at a time: each finds a free slot at once)
            assert held.wait(10), "a holder did not get its slot"
        return self

    def release(self, n: int) -> None:
        """Let the n-th holder go (its slot is free again)."""
        self._release[n].set()

    def __exit__(self, *exc: object) -> None:
        for released in self._release:
            released.set()
        for thread in self._threads:
            thread.join(30)


class Parked:
    """Holds a delivery in the middle of its transaction until the test lets it go: ``inside`` is
    set when it has got there, with the delivery lock and the write lock both taken (the duplicate
    check is the first thing the transaction does for a recipient). ``thread`` is the delivery's."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.inside = threading.Event()
        self.resume = threading.Event()
        self.thread = 0
        self._calls = 0
        original = inbound_module.already_delivered

        def park(*args: Any, **kwargs: Any) -> bool:
            self._calls += 1
            if self._calls == 1:
                self.thread = threading.get_ident()
                self.inside.set()
                assert self.resume.wait(HOLD_LIMIT), "the test never let the delivery go"
            return original(*args, **kwargs)

        monkeypatch.setattr(inbound_module, "already_delivered", park)


@contextmanager
def write_lock_requests(*, not_by: int) -> Iterator[threading.Event]:
    """Set when a thread other than ``not_by`` has executed ``BEGIN IMMEDIATE``, that is, has asked
    SQLite for the write lock (it is waiting for it, or has it)."""
    asked = threading.Event()

    def before(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        if statement == "BEGIN IMMEDIATE" and threading.get_ident() != not_by:
            asked.set()

    event.listen(Engine, "before_cursor_execute", before)
    try:
        yield asked
    finally:
        event.remove(Engine, "before_cursor_execute", before)


class Asks(NamedTuple):
    """What the keeper was asked since the watch began: ``taken`` is set when it gave a slot, and
    ``may_wait`` is, for each ask in order, whether the asker was willing to wait."""

    taken: threading.Event
    may_wait: list[bool]


def _watch_keeper(monkeypatch: pytest.MonkeyPatch) -> Asks:
    keeper = submission._keeper
    asks = Asks(threading.Event(), [])
    take = keeper.take
    take_on_the_loop = keeper.take_on_the_loop

    def watched_take(size: int, *, wait: bool) -> bool:
        asks.may_wait.append(wait)
        held = take(size, wait=wait)
        if held:
            asks.taken.set()
        return held

    async def watched_take_on_the_loop(size: int) -> bool:
        # (the transports wait for their slot on the event loop,
        # which is the same ask, made waiting, by a coroutine)
        asks.may_wait.append(True)
        held = await take_on_the_loop(size)
        if held:
            asks.taken.set()
        return held

    monkeypatch.setattr(keeper, "take", watched_take)
    monkeypatch.setattr(keeper, "take_on_the_loop", watched_take_on_the_loop)
    return asks


# --------------------------------------------------------------------------- #
# 1. A rule's forward, inside the delivery's transaction
# --------------------------------------------------------------------------- #


async def test_a_rule_forward_made_after_a_delivery_waits_for_its_slot_outside_the_transaction(
    server: InProcessServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Every slot is taken by other threads. A message from outside, under the large size, is
    delivered to Alice, whose rule forwards it: the forward is a large message (the text is
    re-encoded). It used to be made inside the delivery's transaction, so it could
    not wait for a slot there and went ahead without one. Now the delivery has committed (the
    message is in Alice's Inbox, another writer goes through) and the forward waits for its slot
    with no write transaction open, as every converted send does; when a slot is free it takes it
    and is queued. Nothing goes ahead without a slot."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    _add_forward_rule(server)
    raw = _wide_note()
    handler = InboundHandler(server.factory)

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with HeldSlots(2) as held, lock_probe() as probe:
            delivering = pool.submit(handler._deliver, [OWNER], raw, **FROM_OUTSIDE)
            await _until(lambda: bool(_waits(caplog)), "the forward to wait for a slot", 20)
            assert not delivering.done(), "the forward did not wait for the slot"
            assert _subjects(server, OWNER, SpecialFolder.INBOX) == ["Figures in one line"], (
                "the message is delivered, and committed, before the forward waits"
            )
            assert _outbound(server)[0].mime_blob == b"" and len(_outbound(server)) == 1
            assert not any(txn.released_at is None for txn in probe.transactions), (
                "a write transaction is open while the forward waits for its slot"
            )
            began = time.monotonic()
            await asyncio.to_thread(_direct_write, server)  # another writer is not held up
            assert time.monotonic() - began < 4.0
            held.release(0)  # a slot is free: the forward takes it
            keys = await asyncio.wait_for(asyncio.wrap_future(delivering), 60)
    finally:
        pool.shutdown(wait=True)

    assert len(keys) == 1
    (forwarded,) = _outbound(server)
    assert json.loads(forwarded.envelope_to) == [FORWARD_TO] and forwarded.state == "queued"
    assert len(forwarded.mime_blob) >= LARGE, "the forward is a large send"
    assert _without_a_slot(caplog) == [], "it waited for its slot: it did not skip it"
    (line,) = _waits(caplog)
    assert _size_in(line) >= LARGE and not any(
        a in line for a in (OWNER, EXTERNAL, FORWARD_TO, "Figures")
    ), "size only"
    assert any("got a large-send slot after" in line for line in _keeper_lines(caplog))


# --------------------------------------------------------------------------- #
# 2. UpdateItem with a sending disposition, and the response objects: no message is submitted
#    whole inside a transaction any more
# --------------------------------------------------------------------------- #
#
# UpdateItem's sending dispositions and EWS CreateItem's ReplyToItem / ReplyAllToItem / ForwardItem
# were the last sends that composed and submitted inside the request's write transaction: with every
# slot taken by others they went ahead WITHOUT one (nothing may wait for a slot there). They have
# the three phases now, and wait for their slot outside any transaction like the converted sends:
# ``test_ews_phases.py`` holds the tests of that (the slot waited for, with
# another writer going through meanwhile, held through the commit, and given back when the send
# fails). The two tests that pinned the old form, ``test_update_item_sending_a_large_draft_goes_
# ahead_without_a_slot`` and ``test_the_other_sends_composed_inside_a_transaction_go_ahead_without_
# a_slot``, are those, replaced; no production code calls ``submit()`` any more. (What a send
# prepares again inside its transaction, because a fact changed, still goes ahead without a slot
# when none is free, and the meeting invitations an organizer's change fans out are still composed
# inside theirs: known limitations, not changed here.)


def _response_code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


# --------------------------------------------------------------------------- #
# 3. The converted paths still wait, outside any write transaction
# --------------------------------------------------------------------------- #


async def _eas_send_mail(server: InProcessServer, raw: bytes, client_id: str = "c-1") -> None:
    phone = EasClient(server.http(), username=OTHER, password=PASSWORD, device_id="phone-1")
    assert await phone.send_mail(raw, client_id=client_id, save_to_sent=False) is None


async def _ews_create_item_send_only(
    server: InProcessServer, raw: bytes, client_id: str = "c-1"
) -> None:
    del client_id  # (CreateItem has none)
    ews = EwsClient(server.http(), username=OTHER, password=PASSWORD)
    (message,) = await ews.create_item("SendOnly", mime=raw)
    assert message.get("ResponseClass") == "Success"


PATHS: dict[str, Callable[..., Coroutine[Any, Any, None]]] = {
    "EAS SendMail": _eas_send_mail,
    "EWS CreateItem SendOnly": _ews_create_item_send_only,
}


@pytest.mark.parametrize("path", list(PATHS))
async def test_a_converted_send_still_waits_for_its_slot_outside_any_write_transaction(
    server: InProcessServer, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    """The item changes what ``submit()`` does inside a transaction, not what the converted paths
    do before theirs: with every slot taken a large send waits for one, in its worker thread, and
    has not begun a write transaction while it waits (another writer is not held up, nor is a
    small send, which needs no slot), then takes the first slot that comes free and completes."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    raw = _mail(size=LARGE + 10_000, subject="big")
    small = _mail(size=2_000, subject="small")

    with HeldSlots(2) as held, lock_probe() as probe:
        sending = asyncio.create_task(PATHS[path](server, raw, "big"))
        await _until(lambda: bool(_waits(caplog)), "the large send to wait for a slot", 15)
        assert not sending.done()
        assert probe.transactions == [], "the send began a write transaction while it waited"
        began = time.monotonic()
        await asyncio.to_thread(_direct_write, server)
        await asyncio.wait_for(PATHS[path](server, small, "small"), 10)
        assert time.monotonic() - began < 8.0, "another writer was held up by the waiting send"
        assert not sending.done()

        held.release(0)  # one slot is free: the send takes it
        await asyncio.wait_for(sending, 30)

    queued = _outbound(server)
    assert [json.loads(row.envelope_to) for row in queued] == [[REMOTE], [REMOTE]]
    assert sorted(len(row.mime_blob) >= LARGE for row in queued) == [False, True]
    assert _without_a_slot(caplog) == [], "a converted send waits for its slot: it does not skip it"
    assert any("got a large-send slot after" in line for line in _keeper_lines(caplog))


# --------------------------------------------------------------------------- #
# 4. The interim hazard
# --------------------------------------------------------------------------- #


async def _eas_large_send(server: InProcessServer) -> None:
    await _eas_send_mail(server, _mail(size=LARGE + 10_000))


async def _smtp_large_submission(server: InProcessServer) -> None:
    content = _mail(size=LARGE + 10_000)
    await asyncio.to_thread(submit_as, server.factory, OTHER, content, [REMOTE])


SENDS: dict[str, Callable[[InProcessServer], Coroutine[Any, Any, None]]] = {
    "EAS SendMail": _eas_large_send,
    "SMTP submission": _smtp_large_submission,
}


@pytest.mark.parametrize("path", list(SENDS))
async def test_a_large_send_holding_its_slot_and_a_forward_needing_one_both_complete(
    server: InProcessServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
) -> None:
    """The one slot there is is taken by a converted large send, which then asks for the write lock
    (its transaction opens after its slot is taken). The write lock is held by a delivery, in its
    transaction, whose rule forwards a message of the same size: a send that needs a slot.

    The forward used to be made inside that transaction and waited for the slot
    while it held the lock, and the send waited for the lock while it held the slot: it gave up
    after the 5 s busy timeout ("database is locked", HTTP 500 over EAS); the forward was then made
    to go ahead without a slot, to avoid it. Now the delivery commits and lets the lock go, the send
    gets it and completes, and the forward (composed after the commit, with no lock held) takes the
    slot once the send has given it back: both complete, nobody went ahead without a slot or waited
    inside a transaction, and it cannot lock up whichever of them is first."""
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    _add_forward_rule(server)
    parked = Parked(monkeypatch)
    asks = _watch_keeper(monkeypatch)
    handler = InboundHandler(server.factory)

    delivering = asyncio.create_task(
        asyncio.to_thread(handler._deliver, [OWNER], _wide_note(), **FROM_OUTSIDE)
    )
    try:
        await _until(parked.inside.is_set, "the delivery to be inside its transaction", 20)
        with write_lock_requests(not_by=parked.thread) as asked:
            sending = asyncio.create_task(SENDS[path](server))
            await _until(asked.is_set, "the send to ask for the write lock", 20)
        assert asks.taken.is_set(), "the send holds the only slot while it waits for the lock"
        await asyncio.sleep(0.3)  # (it is inside SQLite's busy wait now)
        assert not sending.done() and not delivering.done()
    finally:
        # the delivery goes on: it commits, and its rule's forward needs a slot
        parked.resume.set()

    try:
        keys = await asyncio.wait_for(delivering, 60)
        await asyncio.wait_for(sending, 60)
    except Exception as exc:  # noqa: BLE001 - say what the item is about, whatever the failure was
        pytest.fail(
            "the large send that held the slot failed while it waited for the write lock, or the "
            f"forward that needed a slot did not complete: {exc!r}"
        )

    assert len(keys) == 1
    rows = {tuple(json.loads(row.envelope_to)): row for row in _outbound(server)}
    assert set(rows) == {(FORWARD_TO,), (REMOTE,)}, "the forward and the send are both queued"
    assert _subjects(server, OWNER, SpecialFolder.INBOX) == ["Figures in one line"]
    assert _without_a_slot(caplog) == [], "nothing went ahead without a slot"
    assert asks.may_wait == [True, True], "the send and the forward both ask for their slot waiting"


# --------------------------------------------------------------------------- #
# 5. submit() itself
# --------------------------------------------------------------------------- #


async def test_submit_with_every_slot_taken_goes_ahead_at_once_and_logs_the_size(
    server: InProcessServer, caplog: pytest.LogCaptureFixture
) -> None:
    """``submit()`` is what is called inside a transaction: with every slot taken by others a large
    message is still submitted, at once, and the one line the keeper says holds its size and
    nothing of the message."""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    raw = _mail(size=LARGE + 5_000, subject="Secret subject")

    def send() -> None:
        with session_scope(server.factory) as session:
            submission.submit(session, _mailbox(session, OTHER), raw, save_to_sent=False)

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with HeldSlots(2):
            sending = pool.submit(send)
            finished = bool(wait([sending], timeout=PATIENCE).done)
        sending.result(timeout=60)
    finally:
        pool.shutdown(wait=True)

    assert finished, f"submit() waited for a slot: {_waits(caplog)}"
    (queued,) = _outbound(server)
    assert json.loads(queued.envelope_to) == [REMOTE]
    (line,) = _without_a_slot(caplog)
    assert _size_in(line) == len(raw) and "all 2 are in use" in line
    assert "Secret subject" not in line and REMOTE not in line
