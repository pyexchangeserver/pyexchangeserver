"""Inbound delivery prepares once per message, before its transaction.

``InboundHandler._deliver`` stamped the message and then ran ``deliver()`` for each local recipient
inside ``with self._delivery_lock, session_scope(...)``. Every recipient's copy read the whole
message again (``parse_message``, the four iMIP probes, OOF's loop guards, a winmail.dat's
expansion) with the database's one write lock held, and the delivery lock too: a megabyte of mail
held every other writer up for as long as it took to read it, and a second delivery for as long
Now the stamps (byte edits of the header block) and ONE
``prepare_delivery`` come before the transaction, inside the large-message slot, which is held until
the transaction has ended; the transaction checks for a retry and stores. These tests pin, with the
lock probe of ``tests/support/write_lock_probe.py``:

* that no large parse, serialization or decode runs inside a write transaction: a plain note, a
  mailbox with OOF on, a meeting request with a delegate who gets copies, a winmail.dat, and (over
  a real SMTP session) mail from outside. With a forward rule too: the rule's own work, which was
  once the one exception, is now composed after the commit;
* that two recipients of one message share one reading, and that the stamps and the reading come
  before the delivery lock;
* that other writers (a second delivery, a send, a direct write) are not held up by a delivery
  whose reading is slow on purpose;
* the slots: a large message takes its slot before the transaction and holds it through the
  commit, waits for it outside any transaction, takes one slot from ``HUGE_SEND_BYTES`` up as
  under it (it once ran alone), gives it back however it ends, and the rule's
  forward made inside it passes under it;
* what stays as it was: the copy and the relayed message, a pure SRS relay (read by nobody), a
  message the reading cannot handle.

Names the change adds are used where they are needed, so that each test fails by itself on the code
before it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import aiosmtplib
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.content import reading as reading_module
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import DELEGATE_COPY_KEY
from pyexchangeserver.rspamd import SpamVerdict
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.auth import submit_as
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

OWNER = "alice@example.com"
OTHER = "bob@example.com"
DELEGATE = "asst@example.com"
EXTERNAL = "olivia@remote.example"
ORGANIZER = "organizer@remote.example"
FORWARD_TO = "carol@remote.example"
SRS_SECRET = "item-08-srs-secret"
SRS_DOMAIN = "example.org"

#: What the SMTP session says about the peer.
FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": EXTERNAL,
}


# --------------------------------------------------------------------------- #
# The world, the messages and the rows
# --------------------------------------------------------------------------- #


@dataclass
class World:
    factory: sessionmaker[Session]
    handler: InboundHandler


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'inbound.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (OWNER, OTHER, DELEGATE):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
    try:
        yield World(factory, InboundHandler(factory))
    finally:
        engine.dispose()


def _deliver(
    world: World, recipients: list[str], raw: bytes, **extra: Any
) -> list[tuple[int, int]]:
    """What ``handle_DATA`` hands the worker thread: the recipients, the bytes, the peer."""
    return world.handler._deliver(recipients, raw, **{**FROM_OUTSIDE, **extra})


def _note(
    *,
    to: str = OWNER,
    size: int = 780_000,
    message_id: str = "<figures-1@remote.example>",
    headers: dict[str, str] | None = None,
) -> bytes:
    """Mail from outside: a few words and an attachment of random bytes (about 1 MiB by default)."""
    message = EmailMessage()
    message["From"] = f"Olivia <{EXTERNAL}>"
    message["To"] = to
    message["Subject"] = "Quarterly figures"
    message["Message-ID"] = message_id
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content("The figures are attached.\n")
    message.add_attachment(
        random.Random(7).randbytes(size),
        maintype="application",
        subtype="octet-stream",
        filename="figures.bin",
    )
    return message.as_bytes()


def _plain(label: str, size: int, *, to: str = OWNER, sender: str = EXTERNAL) -> bytes:
    """A message of ``size`` bytes with no MIME structure: a header and text lines. SMTP's header
    check reads nothing of a message like this, so the first large parse of it is the delivery's."""
    head = (
        f"From: Olivia <{sender}>\r\nTo: {to}\r\nSubject: {label}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <{label}@remote.example>\r\n"
        "Content-Type: text/plain; charset=us-ascii\r\n\r\n"
    ).encode("ascii")
    lines, rest = divmod(size - len(head), 78)
    return head + (b"x" * 76 + b"\r\n") * lines + b"x" * rest


def _meeting_request(*, to: str = OWNER) -> bytes:
    """About 1 MiB meeting REQUEST from its organizer (the notes are the megabyte)."""
    organizer = Party(email=ORGANIZER, name="Carol Organizer")
    guests = [Party(email=to, partstat="NEEDS-ACTION")]
    vcalendar = build_vcalendar(
        uid="big-meeting-1",
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary="Planning",
        organizer=organizer,
        attendees=guests,
        method="REQUEST",
    )
    raw = build_meeting_email(
        organizer=organizer,
        attendees=guests,
        subject="Planning",
        vcalendar=vcalendar,
        method="REQUEST",
        body="Notes for the planning meeting, a line of them.\n" * 22_000,
    )
    assert len(raw) >= 1_000_000
    return raw


def _winmail_note(*, to: str = OWNER) -> bytes:
    """What Outlook sends, about 1 MiB: a note, and a winmail.dat with a large file and a small."""
    stream = tb.tnef(
        tb.file_attachment("report.bin", random.Random(5).randbytes(800_000)),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    message = EmailMessage()
    message["From"] = f"Olivia Outlook <{EXTERNAL}>"
    message["To"] = to
    message["Subject"] = "Q3 numbers"
    message["Message-ID"] = "<q3@remote.example>"
    message.set_content("Both files are in the winmail.dat.\n")
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    raw = message.as_bytes()
    assert len(raw) >= 1_000_000
    return raw


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _oof_on(world: World, address: str = OWNER) -> None:
    with session_scope(world.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        session.add(
            OofSettings(
                user_id=user.id,
                state=OofState.ENABLED,
                internal_reply="Away (internal).",
                external_reply="Away (external).",
                internal_enabled=True,
                internal_body_type="TEXT",
                external_body_type="TEXT",
                external_audience="all",
                activation_id=1,
            )
        )


def _grant_copies(world: World, owner: str, *delegates: str) -> None:
    """``delegates`` receive copies of ``owner``'s meeting messages; the owner keeps hers."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, owner)
        for address in delegates:
            grantee = user_by_address(session, address)
            assert grantee is not None
            set_delegate(session, mailbox, grantee, receive_copies_of_meeting_messages=True)
        mailbox.deliver_meeting_requests = "DelegatesAndMe"


def _add_forward_rule(world: World, address: str = OWNER) -> None:
    with session_scope(world.factory) as session:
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


def _items(world: World, address: str, role: SpecialFolder = SpecialFolder.INBOX) -> list[dict]:
    """The items of a folder as plain data."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, address)
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        rows = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [
            {
                "subject": item.subject,
                "message_class": item.message_class,
                "attachments": sorted(a.name for a in item.attachments),
                "properties": {p.prop_key for p in item.properties},
                "mime": item.mime_blob or b"",
            }
            for item in rows
        ]


def _inbox_key(world: World, address: str) -> tuple[int, int]:
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, address)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert folder is not None
        return mailbox.id, folder.fid


def _outbound(world: World) -> list[OutboundMessage]:
    with session_scope(world.factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here, kept by the row: the rows are used after the session)
        return rows


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# 1. No large work inside a write transaction
# --------------------------------------------------------------------------- #

CASES = (
    "a plain note",
    "a mailbox with OOF switched on",
    "a delegate who receives meeting copies",
    "a winmail.dat",
)


@pytest.mark.parametrize("case", CASES)
def test_a_megabyte_of_inbound_mail_runs_nothing_large_inside_a_write_transaction(
    world: World, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the change every one of these read the whole message under the lock: the parse, the
    four iMIP probes, OOF's guards, a winmail.dat's expansion, and again for each delegate."""
    if case == "a mailbox with OOF switched on":
        _oof_on(world)
        monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
        monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)
        world.handler = InboundHandler(world.factory, config=Config(inbound_auth_enabled=True))
        raw = _note()
    elif case == "a delegate who receives meeting copies":
        _grant_copies(world, OWNER, DELEGATE)
        raw = _meeting_request()
    elif case == "a winmail.dat":
        raw = _winmail_note()
    else:
        raw = _note()

    with lock_probe() as probe:
        keys = _deliver(world, [OWNER], raw)

    probe.assert_nothing_inside_lock()
    # the delivery did what the case is about
    (mine,) = _items(world, OWNER)
    assert mine["mime"].endswith(raw), "the message is stored as received, behind its Return-Path"
    assert _inbox_key(world, OWNER) in keys
    if case == "a mailbox with OOF switched on":
        (reply,) = _outbound(world)
        assert json.loads(reply.envelope_to) == [EXTERNAL]
    elif case == "a delegate who receives meeting copies":
        (theirs,) = _items(world, DELEGATE)
        assert mine["message_class"] == theirs["message_class"] == "IPM.Schedule.Meeting.Request"
        assert DELEGATE_COPY_KEY in theirs["properties"]
        assert DELEGATE_COPY_KEY not in mine["properties"]
        assert _inbox_key(world, DELEGATE) in keys, "the delegate's copy wakes the delegate"
        assert _outbound(world) == []
    elif case == "a winmail.dat":
        assert {"report.bin", "figures.csv"} <= set(mine["attachments"])


def test_with_a_forward_rule_nothing_large_runs_inside_a_write_transaction_either(
    world: World,
) -> None:
    """A rule's forward composed and submitted inside the delivery's transaction until it
    was moved out: that was once the one exception, and this test excused the rule's
    own work (``exclude_sites="rules/engine.py"``). The forward is now recorded in the transaction
    and composed after its commit, so nothing is excused: nothing large runs inside a write
    transaction, the forward's work included."""
    _add_forward_rule(world)

    with lock_probe() as probe:
        keys = _deliver(world, [OWNER], _note())

    probe.assert_nothing_inside_lock()
    (forwarded,) = _outbound(world)
    assert json.loads(forwarded.envelope_to) == [FORWARD_TO]
    assert len(_items(world, OWNER)) == 1
    assert keys == [_inbox_key(world, OWNER)]


async def test_mail_from_outside_over_smtp_runs_nothing_large_inside_a_write_transaction(
    world: World,
) -> None:
    """The same through the listener, the way mail arrives: DATA, then the worker thread."""
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(world.handler, None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port) as client:
            with lock_probe() as probe:
                await client.sendmail(EXTERNAL, [OWNER, OTHER], _note())
    finally:
        server.close()
        await server.wait_closed()

    probe.assert_nothing_inside_lock()
    assert len(_items(world, OWNER)) == len(_items(world, OTHER)) == 1


# --------------------------------------------------------------------------- #
# 2. One preparation per message, before the lock
# --------------------------------------------------------------------------- #


def test_two_recipients_of_one_message_get_one_preparation(world: World) -> None:
    """The message used to be read once for each recipient (4 whole-message parses for two
    mailboxes where one takes 2)."""
    with lock_probe() as probe:
        _deliver(world, [OWNER], _note(message_id="<one@remote.example>"))
    one = len(probe.whole_parses())
    with lock_probe() as probe:
        keys = _deliver(world, [OWNER, OTHER], _note(to=f"{OWNER}, {OTHER}"))
    two = len(probe.whole_parses())

    assert 1 <= one <= 2, probe.whole_parses()
    assert two == one, f"{two} whole-message parses for two recipients, {one} for one"
    assert keys == [_inbox_key(world, OWNER), _inbox_key(world, OTHER)]
    assert len(_items(world, OWNER)) == 2 and len(_items(world, OTHER)) == 1


def test_the_stamps_and_the_reading_come_before_the_delivery_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stamps are byte edits of the header block and the reading is the message's alone, so
    neither waits for, or holds up, another delivery: they run with the delivery lock free and no
    write transaction open."""
    seen: dict[str, list[tuple[bool, bool]]] = {}
    handler = world.handler

    def watching(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            seen.setdefault(name, []).append(
                (handler._delivery_lock.locked(), probe.write_transaction_open())
            )
            return original(*args, **kwargs)

        return wrapper

    with lock_probe() as probe:
        for module, name, key in (
            (inbound_module, "stamp_return_path", "return path"),
            (inbound_module, "stamp_spam_headers", "spam headers"),
            (reading_module, "read_tree", "reading"),
        ):
            monkeypatch.setattr(module, name, watching(key, getattr(module, name)))
        _deliver(world, [OWNER, OTHER], _note(), spam=SpamVerdict("add header", 7.5, 6.0))

    assert seen == {
        "spam headers": [(False, False)],
        "return path": [(False, False)],
        "reading": [(False, False)],
    }, "(delivery lock held, write transaction open) at each call"


def test_the_duplicate_check_still_runs_under_the_delivery_lock_in_the_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What stays in the transaction: the check for a retry (of each recipient) runs with the
    delivery lock taken and the write transaction open, so a retry that arrives while the first
    copy is still being filed finds it there."""
    seen: list[tuple[bool, bool]] = []
    original = inbound_module.already_delivered
    handler = world.handler

    def watching(*args: Any, **kwargs: Any) -> bool:
        seen.append((handler._delivery_lock.locked(), probe.write_transaction_open()))
        return original(*args, **kwargs)

    with lock_probe() as probe:
        monkeypatch.setattr(inbound_module, "already_delivered", watching)
        _deliver(world, [OWNER, OTHER], _note(size=2_000))

    assert seen == [(True, True), (True, True)], "(delivery lock held, write transaction open)"


def test_the_copy_in_junk_and_the_relayed_message_are_what_they_were(world: World) -> None:
    """The local copy is stamped (Return-Path on top, then the spam verdict) and filed in Junk; the
    SRS relay of the same message is the bytes as they arrived, with neither."""
    config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    handler = InboundHandler(world.factory, config=config)
    wrapped = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET)
    srs_recipient = f"{wrapped.split('@', 1)[0]}@{SRS_DOMAIN}"
    bounce = _plain("bounce", 2_000, to=OWNER)

    keys = handler._deliver(
        [OWNER, srs_recipient],
        bounce,
        mail_from="",
        peer_ip="203.0.113.9",
        helo="relay.remote.example",
        spam=SpamVerdict("add header", 7.5, 6.0),
    )

    (junk,) = _items(world, OWNER, SpecialFolder.JUNK)
    assert junk["mime"] == (
        b"Return-Path: <>\r\n"
        b'X-Spam-Status: Yes, score=7.50 required=6.00 action="add header"\r\n'
        b"X-Spam-Score: 7.50\r\n" + bounce
    )
    assert _items(world, OWNER) == []
    (relayed,) = _outbound(world)
    assert relayed.mailbox_id is None and json.loads(relayed.envelope_to) == ["orig@ext.example"]
    assert relayed.mime_blob == bounce
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, OWNER)
        junk_folder = folder_by_role(session, mailbox.id, SpecialFolder.JUNK)
        assert junk_folder is not None
        assert keys == [(mailbox.id, junk_folder.fid)]


def test_a_pure_srs_relay_reads_nothing_and_takes_no_slot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bounce for an SRS address is stored and relayed as it arrived, never filed: nothing reads
    it and, however large it is, it holds no slot."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    handler = InboundHandler(
        world.factory, config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )
    wrapped = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET)
    srs_recipient = f"{wrapped.split('@', 1)[0]}@{SRS_DOMAIN}"
    reads: list[int] = []
    takes: list[int] = []
    read = reading_module.read_tree  # (the reading of a message: ``parse_message`` is one)
    monkeypatch.setattr(
        reading_module,
        "read_tree",
        lambda raw, *a, **k: reads.append(len(raw)) or read(raw, *a, **k),
    )
    take = submission._keeper.take
    monkeypatch.setattr(
        submission._keeper,
        "take",
        lambda size, **kw: takes.append(size) or take(size, **kw),
    )

    keys = handler._deliver([srs_recipient], _plain("bounce", 60_000), mail_from="")

    assert keys == [] and len(_outbound(world)) == 1
    assert reads == [] and takes == []


# --------------------------------------------------------------------------- #
# 3. Other writers during a slow reading
# --------------------------------------------------------------------------- #


async def test_other_writers_are_not_held_up_by_a_slow_reading(world: World) -> None:
    """The first large parse of a megabyte of mail sleeps 6 s (longer than the 5 s busy timeout).
    Meanwhile a second delivery, a send (authenticated SMTP) and a direct write from another thread
    all succeed at once. Before the change the sleep was inside the lock: the second delivery waited
    on the delivery lock for the whole sleep, and the writers failed after 5 s ("database is
    locked")."""
    big = _plain("big", 1_100_000)

    def direct_write() -> str:
        with session_scope(world.factory) as session:
            user = user_by_address(session, OTHER)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address="robert@example.com"))
        return "written"

    def small_send() -> str:
        submit_as(
            world.factory,
            OTHER,
            _plain("hello", 2_000, to=FORWARD_TO, sender=OTHER),
            [FORWARD_TO],
        )
        return "sent"

    with slow_first_large_parse(6.0) as slow:
        delivering = asyncio.create_task(asyncio.to_thread(_deliver, world, [OWNER], big))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            asyncio.to_thread(_deliver, world, [OTHER], _plain("small", 2_000, to=OTHER)),
            asyncio.to_thread(small_send),
            asyncio.to_thread(direct_write),
            return_exceptions=True,
        )
        others_took = time.monotonic() - began
        still_reading = not delivering.done()
        await delivering

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert still_reading, "the others finished only after the large delivery had been read"
    assert len(_items(world, OWNER)) == 1 and len(_items(world, OTHER)) == 1


# --------------------------------------------------------------------------- #
# 4. The large-message slots
# --------------------------------------------------------------------------- #


class SlotTake(NamedTuple):
    at: float
    size: int
    wait: bool


@dataclass
class SlotTimeline:
    """Every slot taken and given back since it was made, with the monotonic clock the lock probe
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


def _small_slots(
    monkeypatch: pytest.MonkeyPatch, *, slots: int = 1, huge: int | None = None
) -> None:
    """Slots that a few tens of KiB fill, so that no megabyte is needed. ``huge`` lowers the size
    from which a message is huge (it only matters to the front door and to SendItem; the
    keeper does not read it)."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", slots)
    if huge is not None:
        monkeypatch.setattr(submission, "HUGE_SEND_BYTES", huge)


class Parked:
    """Holds a delivery in the middle of its transaction until the test lets it go: ``inside`` is
    set when it has got there. The duplicate check is the first thing the transaction does for a
    recipient, with the delivery lock and the write lock both taken."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.inside = threading.Event()
        self.resume = threading.Event()
        self._calls = 0
        original = inbound_module.already_delivered

        def park(*args: Any, **kwargs: Any) -> bool:
            self._calls += 1
            if self._calls == 1:
                self.inside.set()
                assert self.resume.wait(30), "the test never let the delivery go"
            return original(*args, **kwargs)

        monkeypatch.setattr(inbound_module, "already_delivered", park)


def test_a_large_message_takes_its_slot_before_the_transaction_and_holds_it_to_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is taken, waiting if it must, before the transaction begins, and given back after
    the commit has returned: nothing ever waits for a slot inside a write transaction."""
    _small_slots(monkeypatch)
    timeline = _watch_slots(monkeypatch)

    with lock_probe() as probe:
        _deliver(world, [OWNER, OTHER], _note(size=60_000))

    assert len(timeline.takes) == 1, (
        f"{len(timeline.takes)} slots taken: it should be one, for the message, "
        "however many recipients"
    )
    (take,) = timeline.takes
    (txn,) = probe.transactions
    assert take.wait is True
    assert take.at <= txn.acquired_at, "the slot was taken inside the write transaction"
    assert txn.released_at is not None and timeline.gives
    assert timeline.gives[0] >= txn.released_at, "…and given back before the commit had returned"


def test_the_rules_forward_runs_under_the_slot_the_delivery_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The forward is recorded in the transaction and composed just after its commit, where it was
    composed inside it by ``submit()``. It is made by the thread that holds the delivery's slot, so
    it passes: it takes no slot of its own (it would have to wait for the very slot its delivery
    holds) and the one slot is enough. The delivery's transaction is the first; the forward's claim
    and its fill are two short ones after it."""
    _small_slots(monkeypatch)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)  # a wait would show, not hang
    _add_forward_rule(world)
    timeline = _watch_slots(monkeypatch)

    with lock_probe() as probe:
        began = time.monotonic()
        _deliver(world, [OWNER], _note(size=60_000))
        took = time.monotonic() - began

    (take,) = timeline.takes
    txn = probe.transactions[0]
    assert take.at <= txn.acquired_at, (
        "the only slot is the delivery's, taken before the transaction"
    )
    assert took < 3.0
    (forwarded,) = _outbound(world)
    assert json.loads(forwarded.envelope_to) == [FORWARD_TO]


async def test_a_large_message_waits_for_its_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the one slot held by someone else, a large message waits for it before it takes the
    delivery lock or the write lock: other writers, and a small message, go through meanwhile."""
    _small_slots(monkeypatch)
    caplog.set_level(logging.INFO, logger=submission.logger.name)

    def direct_write() -> None:
        with session_scope(world.factory) as session:
            user = user_by_address(session, OTHER)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address="robert@example.com"))

    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        with lock_probe() as probe:
            waiting = asyncio.create_task(asyncio.to_thread(_deliver, world, [OWNER], _note()))
            await _until(
                lambda: any(
                    "waits for a large-send slot" in r.getMessage() for r in caplog.records
                ),
                "the large message to wait for the slot",
                timeout=10,
            )
            began = time.monotonic()
            small = await asyncio.to_thread(
                _deliver, world, [OTHER], _plain("small", 2_000, to=OTHER)
            )
            await asyncio.to_thread(direct_write)
            assert time.monotonic() - began < 4.0, "they waited for the large message's lock"
            assert not waiting.done()
            assert len(probe.transactions) == 2, "the waiting message has begun no transaction"
    finally:
        held.__exit__(None, None, None)
    assert await waiting
    assert small and len(_items(world, OTHER)) == 1
    assert len(_items(world, OWNER)) == 1


async def test_a_message_of_huge_size_takes_one_slot_like_any_other(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """From ``HUGE_SEND_BYTES`` a delivery's reading holds ONE slot, as a send's work does (it once
    held every slot): a large message that comes while it is inside its transaction takes the other
    slot at once, and waits for the delivery lock it holds, not for a slot."""
    _small_slots(monkeypatch, slots=2, huge=100_000)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    parked = Parked(monkeypatch)
    timeline = _watch_slots(monkeypatch)

    tasks: list[asyncio.Task[list[tuple[int, int]]]] = []
    try:
        tasks.append(
            asyncio.create_task(asyncio.to_thread(_deliver, world, [OWNER], _note(size=100_000)))
        )
        assert await asyncio.to_thread(parked.inside.wait, 20), "the first delivery never started"
        second = asyncio.create_task(
            asyncio.to_thread(
                _deliver, world, [OTHER], _note(to=OTHER, size=40_000, message_id="<two@x.example>")
            )
        )
        tasks.append(second)
        await _until(
            lambda: len(timeline.takes) == 2,
            "the second message to take the other slot",
            timeout=10,
        )
        await asyncio.sleep(0.3)  # (room for a wait for a slot to be logged, if it were one)
        assert not second.done(), "it is held up by the delivery lock of the first, which is parked"
        assert not any("large-send slot" in r.getMessage() for r in caplog.records), (
            "the second message waited for a slot, or went ahead without one"
        )
    finally:
        parked.resume.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert timeline.takes[0].wait and timeline.takes[1].wait
    assert len(_items(world, OWNER)) == len(_items(world, OTHER)) == 1


def test_the_slot_is_given_back_however_the_delivery_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delivered, found to be a retry, or failed: the one slot is free again each time (a leaked
    slot would hold the next large message for ``LARGE_SEND_WAIT``)."""
    _small_slots(monkeypatch)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    timeline = _watch_slots(monkeypatch)
    raw = _note(size=60_000)

    assert _deliver(world, [OWNER], raw)  # delivered
    assert _deliver(world, [OWNER], raw) == []  # a retry: found, nothing filed
    failing = _note(size=60_000, message_id="<fails@remote.example>")
    original = reading_module.read_tree  # (the reading of a message)

    def broken(raw_mime: bytes, *args: Any, **kwargs: Any) -> Any:
        if b"<fails@remote.example>" in raw_mime:
            raise IndexError("the reading failed (a test)")
        return original(raw_mime, *args, **kwargs)

    monkeypatch.setattr(reading_module, "read_tree", broken)
    with pytest.raises(IndexError):
        _deliver(world, [OWNER], failing)
    monkeypatch.setattr(reading_module, "read_tree", original)

    began = time.monotonic()
    assert _deliver(world, [OWNER], _note(size=60_000, message_id="<next@remote.example>"))
    assert time.monotonic() - began < 3.0, "the next large message waited for a slot that leaked"
    assert len(timeline.takes) == 4 and len(timeline.gives) == 4
    assert len(_items(world, OWNER)) == 2


# --------------------------------------------------------------------------- #
# 5. What stays as it was
# --------------------------------------------------------------------------- #


def test_a_message_the_reading_cannot_handle_fails_where_it_always_failed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message ``deliver()`` cannot read failed the whole delivery (one transaction for every
    recipient, so none got it) and still does, now before the transaction opens; a message that
    needs no reading (an SRS relay) never met the failure and does not now."""
    original = reading_module.read_tree  # (the reading of a message)

    def broken(raw_mime: bytes, *args: Any, **kwargs: Any) -> Any:
        if b"<fails@remote.example>" in raw_mime:
            raise IndexError("the reading failed (a test)")
        return original(raw_mime, *args, **kwargs)

    monkeypatch.setattr(reading_module, "read_tree", broken)
    failing = _plain("fails", 3_000)

    with pytest.raises(IndexError):
        _deliver(world, [OWNER, OTHER], failing)
    assert _items(world, OWNER) == [] and _items(world, OTHER) == []
    assert _outbound(world) == []

    handler = InboundHandler(
        world.factory, config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )
    wrapped = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET)
    srs_recipient = f"{wrapped.split('@', 1)[0]}@{SRS_DOMAIN}"
    assert handler._deliver([srs_recipient], failing, mail_from="") == []
    assert len(_outbound(world)) == 1


def test_a_retry_files_nothing_and_wakes_nobody_and_runs_no_rule_twice(world: World) -> None:
    """The duplicate check is still the transaction's first step for each recipient."""
    _add_forward_rule(world)
    raw = _note(size=60_000)

    first = _deliver(world, [OWNER, OTHER], raw)
    again = _deliver(world, [OWNER, OTHER], raw)

    assert len(first) == 2 and again == []
    assert len(_items(world, OWNER)) == len(_items(world, OTHER)) == 1
    assert len(_outbound(world)) == 1, "forwarded once"
