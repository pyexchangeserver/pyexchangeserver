"""``submit()`` in two halves, and the large-message slots.

``prepare_submission`` does what ``submit()`` did before it touched the database (the wire bytes,
the envelope, the Bcc rows, the one reading of the wire copy) and needs no session;
``commit_submission`` stores what was prepared. ``submit()`` is both inside the caller's
transaction, as before. The slots gain a way to ask for a slot without waiting (and had, once,
a tier for a message of ``HUGE_SEND_BYTES`` or more, which ran alone: that is gone, and the tests
that pinned it now pin the message taking one slot like any other). These tests pin:

* that ``submit()`` files what it always filed (a copy of the old body is the reference), and reads
  the whole message at most four times where it read it seven times: the two parses of
  ``_prepare_for_transmission`` and the two of the one reading of the wire copy (``parse_message``
  and ``read_calendar``), no longer the envelope sender's and no longer one reading per
  copy;
* that ``prepare_submission`` runs with no database and ``commit_submission`` then reads,
  serializes and decodes nothing (the lock probe, ``tests/support/write_lock_probe.py``); that a
  send which stores no copy of the message (every recipient remote, no Sent copy) does not read the
  wire copy at all, and fails on a message the reading cannot handle only where it always failed;
* the slot keeper: the slots, ``wait=False``, the bounded wait and nesting (and, formerly,
  that a message which had to run alone was neither overtaken nor left holding the others
  off when it gave up; ``tests/sending/test_two_slots.py`` pins the rule that replaced it).

The slot tests use sizes, not megabytes: the keeper only reads the number. The in-suite test
(``tests/security/dos/test_dos_large_sends_in_flight.py``) pins the bound the paths keep: each
takes its slot before its transaction, and ``submit()``, called inside one, never waits for one.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import random
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, fields, is_dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from pyexchangeserver.content import reading as reading_module
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import PreparedDelivery, deliver, file_sent_copy, prepare_delivery
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.outbound import unique_addresses
from pyexchangeserver.smtp.sendkey import SendKey, fingerprint_of
from pyexchangeserver.store import (
    Device,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.blobstore import Mime
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe

ALICE = "alice@example.com"
ALICE_ALIAS = "a@example.net"
BOB = "bob@example.com"
BOB_ALIAS = "robert@example.com"
CARL = "carl@example.com"
CAROL = "carol@remote.example"

MIB = 1024 * 1024
#: The thresholds of the slots, written out: ``test_the_sizes_and_counts_of_the_slots`` pins the
#: module's own.
LARGE = MIB
HUGE = 16 * MIB
#: A thread parked inside a slot lets go by itself after this long, so a failed test never hangs.
PARK_LIMIT = 30.0


# --------------------------------------------------------------------------- #
# Messages and rows
# --------------------------------------------------------------------------- #


def _mail(
    *,
    attachment: int = 780_000,
    stamped: bool = False,
    from_: str = f"Alice <{ALICE}>",
    to: str = BOB,
    bcc: str | None = CAROL,
    sender: str | None = None,
    tnef: bool = False,
) -> bytes:
    """A phone's message from Alice: a line of text and one photo of random bytes (base64 adds a
    third, so the default is just over 1 MiB). ``stamped`` gives it a Date and a Message-ID, so
    that its wire bytes are the same on every run; without them the send mints both. ``bcc`` is a
    blind recipient, who is on the envelope and on the Sent copy but not on the wire. ``tnef`` adds
    an Outlook winmail.dat, which the recipient's copy unwraps and the Sent copy does not."""
    message = EmailMessage()
    message["From"] = from_
    if sender is not None:
        message["Sender"] = sender
    message["To"] = f"Bob <{to}>"
    if bcc is not None:
        message["Bcc"] = f"Carol <{bcc}>"
    message["Subject"] = "Photos"
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = "<photos-1@example.com>"
    message.set_content("The photos are attached.\n")
    message.add_attachment(
        random.Random(3).randbytes(attachment),
        maintype="image",
        subtype="jpeg",
        filename="IMG_0001.jpg",
    )
    if tnef:
        stream = tb.tnef(
            tb.file_attachment("Quarterly report.pdf", b"%PDF-1.4 pretend " + bytes(range(256))),
            tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
        )
        message.add_attachment(
            stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
        )
    return message.as_bytes()


def _invite() -> bytes:
    """Alice invites Bob to a meeting: a meeting request, which files as one in his Inbox (and puts
    a tentative appointment on his calendar) and in her Sent Items. Dated and numbered already."""
    organizer = Party(email=ALICE, name="Alice")
    guests = [Party(email=BOB, name="Bob", partstat="NEEDS-ACTION")]
    vcalendar = build_vcalendar(
        uid="invite-1@example.com",
        dtstamp="20261026T090000Z",
        dtstart="20261102T150000Z",
        dtend="20261102T160000Z",
        summary="Planning",
        organizer=organizer,
        attendees=guests,
        method="REQUEST",
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=guests,
        subject="Planning",
        vcalendar=vcalendar,
        method="REQUEST",
    )


def _bad_invite(to: str) -> bytes:
    """A message whose calendar part has a line with no name (``:x``): the input on which the iMIP
    reading raised an IndexError, so that a delivery of it failed and a send that delivers no copy
    of it did not. the reading skips such a line now, so the failure is injected:
    :func:`test_a_message_the_reading_cannot_handle_fails_where_it_always_failed` makes the reading
    of THIS message (it is told by its Message-ID) raise."""
    return (
        f"From: Alice <{ALICE}>\r\nTo: <{to}>\r\nSubject: Planning\r\n"
        "Date: Mon, 26 Oct 2026 10:00:00 +0000\r\nMessage-ID: <bad-1@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/calendar; method=REQUEST\r\n\r\n"
        "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\n:x\r\nEND:VCALENDAR\r\n"
    ).encode()


def _user(session: Session, address: str) -> User:
    user = user_by_address(session, address)
    assert user is not None
    return user


def _users(session: Session) -> None:
    """Alice (with a device, id 1, and an alias on another domain) and Bob (with an alias)."""
    alice = create_user(session, ALICE, "pw", display_name="Alice")
    bob = create_user(session, BOB, "pw", display_name="Bob")
    session.add_all(
        [
            UserAddress(user_id=alice.id, address=ALICE_ALIAS),
            UserAddress(user_id=bob.id, address=BOB_ALIAS),
            Device(user_id=alice.id, device_id="phone-1"),
        ]
    )
    session.flush()


def _mailbox(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(
        select(Mailbox).where(Mailbox.owner_user_id == _user(session, address).id)
    )
    assert mailbox is not None
    return mailbox


def _items(session: Session, address: str, role: SpecialFolder) -> list[Item]:
    folder = folder_by_role(session, _mailbox(session, address).id, role)
    assert folder is not None
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


def _header(raw: bytes, name: str) -> str:
    value = BytesHeaderParser().parsebytes(raw[: raw.find(b"\r\n\r\n")]).get(name)
    assert value is not None, name
    return str(value)


def _blind(item: Item) -> list[tuple[str, str]]:
    return [
        (r.email_address, r.display_name)
        for r in item.recipients
        if r.recipient_type == RecipientType.BCC
    ]


def _rows(item: Item) -> dict[str, Any]:
    """What a delivery wrote for ``item``: its columns and child rows, but not its ids, change
    numbers or what is read from the clock (they belong to the mailbox and the moment)."""
    names = [
        "message_class",
        "subject",
        "is_read",
        "size",
        "date_sent",
        "internet_message_id",
        "conversation_id",
        "native_body_type",
        "body",
        "body_preview",
        "mime_blob",
    ]
    return {
        **{name: getattr(item, name) for name in names},
        "recipients": [
            (int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients
        ],
        "attachments": [
            (
                a.attach_number,
                a.name,
                a.content_type,
                a.size,
                hashlib.sha256(a.content or b"").hexdigest(),
            )
            for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ],
        "properties": [
            (p.prop_key, p.prop_type, p.value_text, p.value_blob)
            for p in sorted(item.properties, key=lambda p: p.prop_key)
        ],
    }


def _snapshot(factory: sessionmaker[Session]) -> dict[str, Any]:
    """Every row a send leaves, for both mailboxes and the outbound queue."""
    with session_scope(factory) as session:
        shot: dict[str, Any] = {}
        for address in (ALICE, BOB):
            for role in (SpecialFolder.INBOX, SpecialFolder.SENT, SpecialFolder.DRAFTS):
                shot[f"{address}/{role.value}"] = [
                    _rows(item) for item in _items(session, address, role)
                ]
        for address in (ALICE, BOB):  # a placed appointment carries the clock; its kind is enough
            shot[f"{address}/calendar"] = [
                (item.message_class, item.subject)
                for item in _items(session, address, SpecialFolder.CALENDAR)
            ]
        shot["outbound"] = [
            (
                row.client_id,
                row.device_id,
                row.envelope_from,
                row.envelope_to,
                row.state,
                row.attempts,
                row.last_error,
                row.recipient_status,
                row.mime_blob,
            )
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]
        return shot


def _old_submit(
    session: Session,
    mailbox: Mailbox,
    raw_mime: bytes,
    *,
    client_id: str | None = None,
    device_id: int | None = None,
    save_to_sent: bool = True,
    recipients: list[str] | None = None,
    local_delivery_hooks: bool = True,
    envelope_from: str | None = None,
) -> OutboundMessage:
    """``submit()`` as it was before the two halves (without its slot), written out from the helpers
    it was made of, which are all still there: the reference the new ``submit()`` is held to.

    One thing is changed since, on purpose: a send with no remote
    recipient stores ``b""`` in its outbound row (the row stays, it is the ClientId record) and not
    a second copy of the message, which the recipients' copies and the Sent copy hold."""
    if envelope_from is not None:
        sender = envelope_from
    else:
        sender = (
            submission._aligned_envelope_sender(session, mailbox, raw_mime)
            or mailbox.owner.primary_address
        )
    wire_mime, header_recipients = submission._prepare_for_transmission(
        raw_mime, submission._sender_domain(sender)
    )
    envelope_recipients = unique_addresses(
        submission._smtp_safe(header_recipients if recipients is None else recipients)
    )
    remote: list[str] = []
    delivered: set[int] = set()
    for address in envelope_recipients:
        target = submission._local_mailbox(session, address)
        if target is None:
            remote.append(address)
        elif target.id not in delivered:
            delivered.add(target.id)
            deliver(session, target, wire_mime, hooks=local_delivery_hooks)
    message = OutboundMessage(
        mailbox_id=mailbox.id,
        client_id=client_id,
        device_id=device_id,
        envelope_from=sender,
        envelope_to=json.dumps(remote),
        mime_blob=wire_mime if remote else b"",
        state=OutboundState.QUEUED if remote else OutboundState.SENT,
        next_attempt_at=datetime.now(UTC),
    )
    session.add(message)
    session.flush()
    if save_to_sent:
        file_sent_copy(session, mailbox, wire_mime, blind=submission._blind_rows(raw_mime))
    return message


@pytest.fixture
def reference(tmp_path: Path) -> sessionmaker[Session]:
    """A second database, for the old ``submit()`` to write the rows the new one is compared to."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reference.db'}")
    init_schema(engine)
    return create_session_factory(engine)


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


# --------------------------------------------------------------------------- #
# submit(): the same rows, fewer reads
# --------------------------------------------------------------------------- #

#: The shapes of a send and the keywords of ``submit()``, one way each. Both databases get the same
#: device (id 1). A message is dated and numbered, so that the wire bytes are the same on every run.
EQUIVALENCE_CASES = [
    pytest.param({}, {}, id="defaults"),
    pytest.param({}, {"client_id": "c-1", "device_id": 1}, id="a client id and a device"),
    pytest.param({}, {"save_to_sent": False}, id="no Sent copy"),
    pytest.param(
        {}, {"recipients": [CAROL, "BOB@example.com", BOB_ALIAS, BOB]}, id="the envelope's list"
    ),
    pytest.param(
        {},
        {"envelope_from": "srs0=ab=cd=remote.example=carol@example.com"},
        id="an explicit sender",
    ),
    pytest.param({}, {"local_delivery_hooks": False}, id="no hooks on the local copy"),
    pytest.param({"bcc": None}, {}, id="every recipient local"),
    pytest.param({"to": ALICE, "bcc": None}, {}, id="a send to herself"),
    pytest.param({"tnef": True}, {}, id="a winmail.dat"),
    pytest.param({"invite": True}, {}, id="a meeting request"),
    pytest.param({"attachment": 780_000}, {"client_id": "c-1", "device_id": 1}, id="a megabyte"),
]


@pytest.mark.parametrize(("shape", "keywords"), EQUIVALENCE_CASES)
def test_submit_files_what_it_always_filed(
    factory: sessionmaker[Session],
    reference: sessionmaker[Session],
    shape: dict[str, Any],
    keywords: dict[str, Any],
) -> None:
    """Every row (the recipient's Inbox copy, the Sent copy and its Bcc rows, the outbound row)
    equals what the old ``submit()`` wrote for the same message in a database of its own. It
    passes before the change as well: the proof that the rewrite changed nothing a client sees.
    The winmail.dat and the meeting request are the shapes in which the recipient's copy and the
    Sent copy, made from one reading, are read differently."""
    shape = {"attachment": 60_000, **shape}
    raw = _invite() if shape.pop("invite", False) else _mail(stamped=True, **shape)
    for database in (factory, reference):
        with session_scope(database) as session:
            _users(session)
    with session_scope(factory) as session:
        submission.submit(session, _mailbox(session, ALICE), raw, **keywords)
    with session_scope(reference) as session:
        _old_submit(session, _mailbox(session, ALICE), raw, **keywords)

    assert _snapshot(factory) == _snapshot(reference)


def test_submit_of_a_megabyte_message_files_what_a_send_files(
    factory: sessionmaker[Session],
) -> None:
    """The expectations the existing send tests hold, spelled out for a message of 1 MiB with one
    local recipient, a blind one on another server, and a Sent copy."""
    raw = _mail(stamped=True)
    assert len(raw) >= LARGE
    with session_scope(factory) as session:
        _users(session)
    with session_scope(factory) as session:
        outbound = submission.submit(
            session, _mailbox(session, ALICE), raw, client_id="c-1", device_id=1
        )
        row = (outbound.state, outbound.envelope_from, outbound.envelope_to, outbound.client_id)
        wire = outbound.mime_blob

    expected, _ = submission._prepare_for_transmission(raw, "example.com")
    assert wire == expected
    assert b"Bcc" not in wire[: wire.find(b"\r\n\r\n")], "the blind recipient is off the wire"
    assert row == (OutboundState.QUEUED, ALICE, json.dumps([CAROL]), "c-1")
    with session_scope(factory) as session:
        (inbox,) = _items(session, BOB, SpecialFolder.INBOX)
        assert inbox.mime_blob == wire and not inbox.is_read
        assert [(r.recipient_type, r.email_address) for r in inbox.recipients] == [
            (RecipientType.ORIG, ALICE),
            (RecipientType.TO, BOB),
        ]
        (sent,) = _items(session, ALICE, SpecialFolder.SENT)
        assert sent.mime_blob == wire and sent.is_read
        assert _blind(sent) == [(CAROL, "Carol")]
        assert _blind(inbox) == []
        assert [a.name for a in sent.attachments] == [a.name for a in inbox.attachments]
        assert [a.name for a in sent.attachments] == ["IMG_0001.jpg"]
        assert sent.internet_message_id == inbox.internet_message_id == "<photos-1@example.com>"
        assert _items(session, ALICE, SpecialFolder.INBOX) == []
        assert _items(session, BOB, SpecialFolder.SENT) == []


def test_submit_reads_the_whole_message_at_most_four_times(
    factory: sessionmaker[Session],
) -> None:
    """Counted on the code before the change: seven whole-message parses (the envelope sender's, the
    two of ``_prepare_for_transmission``, and ``parse_message`` plus ``read_calendar`` for each of
    the two copies), one serialization and three attachment decodes. Now: the two of
    ``_prepare_for_transmission`` and the two of the one reading both copies are made from."""
    raw = _mail()
    with session_scope(factory) as session:
        _users(session)

    with lock_probe() as probe, session_scope(factory) as session:
        submission.submit(session, _mailbox(session, ALICE), raw)

    parses = probe.whole_parses()
    assert len(parses) <= 4, f"{len(parses)} whole-message parses:\n" + "\n".join(
        f"  - {op.describe()}" for op in parses
    )
    assert len(probe.decodes()) <= 2, [op.describe() for op in probe.decodes()]
    with session_scope(factory) as session:
        assert len(_items(session, BOB, SpecialFolder.INBOX)) == 1
        assert len(_items(session, ALICE, SpecialFolder.SENT)) == 1


# --------------------------------------------------------------------------- #
# The envelope sender is read from the header block
# --------------------------------------------------------------------------- #


def test_the_envelope_sender_is_read_from_the_header_block(
    factory: sessionmaker[Session],
) -> None:
    """From and Sender are in the header block: a megabyte message is not parsed whole for them."""
    own = _mail()
    aliased = _mail(from_=ALICE_ALIAS)
    on_behalf = _mail(sender=BOB)
    with session_scope(factory) as session:
        _users(session)

    with lock_probe() as probe, session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        assert submission._aligned_envelope_sender(session, mailbox, own) == ALICE
        assert submission._aligned_envelope_sender(session, mailbox, aliased) == ALICE_ALIAS
        assert submission._aligned_envelope_sender(session, mailbox, on_behalf) is None
    assert probe.whole_parses() == []


def test_stamping_a_message_parses_nothing_whole(factory: sessionmaker[Session]) -> None:
    """``stamp_date_and_message_id`` reads the header block and adds its headers to it: it once
    parsed the whole message to add them (its sender look-up was a second parse), and now it
    changes the header block alone (the body keeps its bytes)."""
    raw = _mail()
    with session_scope(factory) as session:
        _users(session)

    with lock_probe() as probe, session_scope(factory) as session:
        stamped = submission.stamp_date_and_message_id(session, _mailbox(session, ALICE), raw)

    probe.assert_whole_parses(0)
    assert probe.serializations() == []
    assert _header(stamped, "Message-ID").endswith("@example.com>")
    assert _header(stamped, "Date")


def test_the_envelope_sender_is_resolved_in_one_place(factory: sessionmaker[Session]) -> None:
    """An explicit sender wins outright; else the message's own From when the owner owns it; else
    the owner's primary address (a stranger's From, or send-on-behalf)."""
    with session_scope(factory) as session:
        _users(session)
        create_user(session, CARL, "pw")
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)

        def resolve(raw: bytes, envelope_from: str | None = None) -> str:
            return submission.resolve_envelope_sender(
                session, mailbox, raw, envelope_from=envelope_from
            )

        small = functools.partial(_mail, attachment=2_000, bcc=None)
        assert resolve(small(from_=ALICE_ALIAS)) == ALICE_ALIAS
        assert resolve(small(from_=BOB)) == ALICE, "Bob's From is not Alice's to assert"
        assert resolve(small(from_=ALICE, sender=CARL)) == ALICE, "send-on-behalf: the primary"
        assert resolve(small(from_=ALICE_ALIAS), "srs0=x@example.com") == "srs0=x@example.com"


# --------------------------------------------------------------------------- #
# prepare_submission and commit_submission
# --------------------------------------------------------------------------- #


def test_prepare_submission_needs_no_database_and_commit_reads_nothing(
    factory: sessionmaker[Session],
) -> None:
    raw = _mail()  # no Date, no Message-ID, and a Bcc: the wire bytes are not the client's
    with session_scope(factory) as session:
        _users(session)

    with lock_probe() as prepare_probe, no_database():
        prepared = submission.prepare_submission(raw, sender=ALICE)

    assert prepare_probe.transactions == [], "preparing began a write transaction"
    assert len(prepare_probe.whole_parses()) <= 4
    assert prepared.sender == ALICE
    assert prepared.wire_mime != raw
    head = prepared.wire_mime[: prepared.wire_mime.find(b"\r\n\r\n")]
    assert b"Bcc" not in head and CAROL.encode() not in head
    assert _header(prepared.wire_mime, "Message-ID").endswith("@example.com>")
    assert _header(prepared.wire_mime, "Date")
    assert prepared.envelope_recipients == (BOB, CAROL)
    assert prepared.blind == ((CAROL, "Carol"),)
    assert isinstance(prepared.wire_reading, PreparedDelivery)
    assert prepared.wire_reading.raw is prepared.wire_mime
    assert prepared.wire_reading.parsed.internet_message_id == _header(
        prepared.wire_mime, "Message-ID"
    )

    with lock_probe() as commit_probe, session_scope(factory) as session:
        outbound = submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, client_id="c-1", device_id=1
        )
        # This pinned that the row held the very bytes prepared (an object, no copy). A copy of
        # 256 KiB or more is written into the blob store and the row lets go of it (the blob store,
        # and the row accessor): what it holds is what the database reads back, equal bytes and no
        # object.
        assert not OutboundMessage.mime_blob.held(outbound)
        assert outbound.mime_blob == prepared.wire_mime

    assert len(commit_probe.transactions) == 1, "the probe saw the commit's write transaction"
    commit_probe.assert_nothing_inside_lock()
    assert commit_probe.operations == [], [op.describe() for op in commit_probe.operations]
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert queued.mime_blob == prepared.wire_mime
        assert (queued.envelope_from, queued.envelope_to) == (ALICE, json.dumps([CAROL]))
        assert (queued.state, queued.client_id, queued.device_id) == (
            OutboundState.QUEUED,
            "c-1",
            1,
        )
        (inbox,) = _items(session, BOB, SpecialFolder.INBOX)
        (sent,) = _items(session, ALICE, SpecialFolder.SENT)
        assert inbox.mime_blob == sent.mime_blob == prepared.wire_mime
        assert inbox.internet_message_id == sent.internet_message_id
        assert inbox.internet_message_id == _header(prepared.wire_mime, "Message-ID")
        assert _blind(sent) == [(CAROL, "Carol")]
        assert _blind(inbox) == []


def test_a_prepared_submission_is_plain_data() -> None:
    raw = _mail(attachment=2_000, stamped=True)
    # (a send whose client gave no id carries its key: two strings)
    prepared = submission.prepare_submission(raw, sender=ALICE, fingerprint=fingerprint_of(raw))

    assert is_dataclass(prepared)
    assert prepared.send_key is not None
    with pytest.raises(FrozenInstanceError):
        prepared.sender = BOB  # ty: ignore[invalid-assignment]
    for field in fields(prepared):
        value = getattr(prepared, field.name)
        assert not hasattr(value, "_sa_instance_state"), f"{field.name} is an ORM object"
        # (``wire`` is the wire message cut and hashed before the transaction:
        # bytes and their digest, one immutable value, nothing of a session)
        assert isinstance(value, bytes | str | tuple | PreparedDelivery | SendKey | Mime), (
            field.name
        )


def test_the_local_remote_split_is_worked_out_again_at_commit(
    factory: sessionmaker[Session],
) -> None:
    """A recipient who was remote when the message was prepared and is local when it is stored
    gets the message in the Inbox, not by relay (the commit re-checks
    what may have changed in between)."""
    raw = _mail(attachment=2_000)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")  # Bob is nobody yet

    prepared = submission.prepare_submission(raw, sender=ALICE)
    assert prepared.envelope_recipients == (BOB, CAROL)

    with session_scope(factory) as session:
        create_user(session, BOB, "pw")  # ... and then he is
    with session_scope(factory) as session:
        outbound = submission.commit_submission(session, _mailbox(session, ALICE), prepared)
        assert json.loads(outbound.envelope_to) == [CAROL]
        assert outbound.state == OutboundState.QUEUED
    with session_scope(factory) as session:
        assert len(_items(session, BOB, SpecialFolder.INBOX)) == 1


def test_commit_stores_the_one_reading_for_every_copy(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: list[tuple[PreparedDelivery, dict[str, Any]]] = []
    filed: list[tuple[bytes, dict[str, Any]]] = []
    real_store, real_file = submission.store_delivery, submission.file_sent_copy

    def store(session: Session, mailbox: Mailbox, prepared: PreparedDelivery, **kw: Any) -> Item:
        stored.append((prepared, kw))
        return real_store(session, mailbox, prepared, **kw)

    def file(session: Session, mailbox: Mailbox, message: bytes, **kw: Any) -> Item:
        filed.append((message, kw))
        return real_file(session, mailbox, message, **kw)

    monkeypatch.setattr(submission, "store_delivery", store)
    monkeypatch.setattr(submission, "file_sent_copy", file)
    with session_scope(factory) as session:
        _users(session)
    prepared = submission.prepare_submission(_mail(attachment=2_000), sender=ALICE)
    with session_scope(factory) as session:
        submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, local_delivery_hooks=False
        )

    assert [(reading is prepared.wire_reading, kw) for reading, kw in stored] == [
        (True, {"hooks": False})
    ]
    ((message, kw),) = filed
    assert message is prepared.wire_mime
    assert kw["prepared"] is prepared.wire_reading
    assert tuple(kw["blind"]) == prepared.blind


def test_commit_without_a_sent_copy_files_none(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        _users(session)
    prepared = submission.prepare_submission(_mail(attachment=2_000), sender=ALICE)
    with session_scope(factory) as session:
        submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, save_to_sent=False
        )
    with session_scope(factory) as session:
        assert _items(session, ALICE, SpecialFolder.SENT) == []
        assert len(_items(session, BOB, SpecialFolder.INBOX)) == 1


def test_a_send_that_stores_no_copy_does_not_read_the_message(
    factory: sessionmaker[Session],
) -> None:
    """Every recipient remote and no Sent copy: nothing is stored from the message, so nothing
    reads it again. Counted on the code before the change: three whole-message parses (the envelope
    sender's and the two of ``_prepare_for_transmission``), which an eager reading of the wire
    copy would have made four."""
    raw = _mail(to=CAROL, bcc=None)
    with session_scope(factory) as session:
        _users(session)

    with lock_probe() as probe, session_scope(factory) as session:
        outbound = submission.submit(session, _mailbox(session, ALICE), raw, save_to_sent=False)
        assert (outbound.state, json.loads(outbound.envelope_to)) == (OutboundState.QUEUED, [CAROL])

    parses = probe.whole_parses()
    assert len(parses) <= 2, f"{len(parses)} whole-message parses:\n" + "\n".join(
        f"  - {op.describe()}" for op in parses
    )


def test_a_message_the_reading_cannot_handle_fails_where_it_always_failed(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reading of one message raises. A send to a remote recipient never read the message and
    still succeeds; a send that delivers a copy fails, as ``deliver`` always did, and leaves
    nothing behind.

    The input that made the reading raise for real, a calendar line with no name, was fixed (the
    line is skipped now), so the failure is injected: the iMIP answers of the reading
    (``reading.read_calendar_parts``, which ``prepare_delivery`` asks; it was once
    ``delivery.read_calendar``, a parse of its own) raise for the calendar part of
    :func:`_bad_invite` and are the original for every other.
    """
    original = reading_module.read_calendar_parts

    def read_calendar_parts(texts: Any, automatic: bool, memo: Any = None) -> Any:
        if any(":x\r\n" in text for text, _method in texts):  # the nameless line of _bad_invite
            raise IndexError("the reading of this message fails (injected by the test)")
        return original(texts, automatic, memo)

    monkeypatch.setattr(reading_module, "read_calendar_parts", read_calendar_parts)
    remote, local = _bad_invite(CAROL), _bad_invite(BOB)
    with session_scope(factory) as session:
        _users(session)
    with pytest.raises(IndexError):
        prepare_delivery(remote)  # the premise
    assert prepare_delivery(_invite()).request is not None, "any other message is read as ever"

    with session_scope(factory) as session:
        outbound = submission.submit(session, _mailbox(session, ALICE), remote, save_to_sent=False)
        assert json.loads(outbound.envelope_to) == [CAROL]
    prepared = submission.prepare_submission(remote, sender=ALICE)  # it does not fail either
    assert prepared.wire_reading is None
    with session_scope(factory) as session:
        submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, save_to_sent=False
        )

    with pytest.raises(IndexError), session_scope(factory) as session:
        submission.submit(session, _mailbox(session, ALICE), local, save_to_sent=False)
    prepared = submission.prepare_submission(local, sender=ALICE)
    with pytest.raises(IndexError), session_scope(factory) as session:
        submission.commit_submission(session, _mailbox(session, ALICE), prepared)
    with session_scope(factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 2, "only the remote ones"
        assert _items(session, BOB, SpecialFolder.INBOX) == []


def test_a_submission_not_read_in_advance_is_read_once_at_commit(
    factory: sessionmaker[Session], reference: sessionmaker[Session]
) -> None:
    """The commit of a submission prepared with ``read_wire_copy=False`` makes the one reading
    both copies are stored from (one whole-message parse, which made
    ``parse_message`` and the iMIP probes one parse: two before it, not the four of a reading per
    copy), and stores what a submission prepared with its reading does."""
    raw = _mail(attachment=60_000, stamped=True)
    for database in (factory, reference):
        with session_scope(database) as session:
            _users(session)
    in_advance = submission.prepare_submission(raw, sender=ALICE)
    later = submission.prepare_submission(raw, sender=ALICE, read_wire_copy=False)
    assert in_advance.wire_reading is not None and later.wire_reading is None
    assert in_advance.wire_mime == later.wire_mime

    with session_scope(factory) as session:
        submission.commit_submission(session, _mailbox(session, ALICE), in_advance)
    with lock_probe(threshold=20_000) as probe, session_scope(reference) as session:
        submission.commit_submission(session, _mailbox(session, ALICE), later)

    assert _snapshot(factory) == _snapshot(reference)
    assert len(probe.whole_parses()) == 1, [op.describe() for op in probe.whole_parses()]


def test_commit_of_a_remote_only_send_without_a_reading_reads_nothing(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        _users(session)
    with lock_probe() as prepare_probe:
        prepared = submission.prepare_submission(
            _mail(to=CAROL, bcc=None), sender=ALICE, read_wire_copy=False
        )
    # (the envelope is read from the header block now: the one whole
    # reading of _prepare_for_transmission that this pinned is gone)
    assert len(prepare_probe.whole_parses()) == 0, "nothing: the header block is all it reads"

    with lock_probe() as commit_probe, session_scope(factory) as session:
        submission.commit_submission(
            session, _mailbox(session, ALICE), prepared, save_to_sent=False
        )
    assert commit_probe.operations == []


def test_submit_takes_its_slot_without_waiting(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``submit()`` is what a caller calls inside its write transaction (a rule's forward made
    while a message is delivered, UpdateItem's send), so it asks for its slot without waiting
    a slot only if one is free at once. This was ``wait=True`` while the converted
    paths still called it inside their transactions; now each of them takes its slot, waiting,
    before its transaction. The test in
    ``tests/security/dos/test_dos_large_sends_in_flight.py`` pins that side."""
    asked: list[tuple[int, bool]] = []
    real = submission.large_message_slot

    @contextmanager
    def spy(size: int, *, wait: bool = True) -> Iterator[None]:
        asked.append((size, wait))
        with real(size, wait=wait):
            yield

    monkeypatch.setattr(submission, "large_message_slot", spy)
    raw = _mail(attachment=2_000, stamped=True)
    with session_scope(factory) as session:
        _users(session)
    with session_scope(factory) as session:
        submission.submit(session, _mailbox(session, ALICE), raw)

    assert asked == [(len(raw), False)]


# --------------------------------------------------------------------------- #
# The slot keeper
# --------------------------------------------------------------------------- #


class SlotLog(logging.Handler):
    """What the keeper said (``submission.logger``), with a way to wait for a line."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._records: list[logging.LogRecord] = []
        self._changed = threading.Condition()

    def emit(self, record: logging.LogRecord) -> None:
        with self._changed:
            self._records.append(record)
            self._changed.notify_all()

    def lines(self, level: int | None = None) -> list[str]:
        with self._changed:
            return [r.getMessage() for r in self._records if level in (None, r.levelno)]

    def said(self, text: str) -> bool:
        with self._changed:
            return any(text in r.getMessage() for r in self._records)

    def wait_for(self, text: str, timeout: float = 10.0) -> bool:
        with self._changed:
            return self._changed.wait_for(
                lambda: any(text in r.getMessage() for r in self._records), timeout
            )

    def found_no_free_slot(self, size: int) -> bool:
        """Whether the message of ``size`` bytes (sizes differ) was told no slot was free."""
        return any(
            x.startswith(f"a send of {size} bytes found no free large-send slot")
            for x in self.lines(logging.INFO)
        )


def waits(size: int) -> str:
    """The line a message of ``size`` bytes logs when it is put to wait."""
    return f"a send of {size} bytes waits for a large-send slot"


class Occupant:
    """A thread asking for a slot for a message of ``size`` bytes; once inside it stays until it
    is released."""

    def __init__(self, size: int, *, wait: bool = True) -> None:
        self.size = size
        self.wait = wait
        self.entered = threading.Event()
        self.left = threading.Event()
        self.error: BaseException | None = None
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"occupant-{size}", daemon=True)

    def start(self) -> Occupant:
        self._thread.start()
        return self

    def _run(self) -> None:
        try:
            with submission.large_message_slot(self.size, wait=self.wait):
                self.entered.set()
                self._release.wait(PARK_LIMIT)
        except BaseException as error:  # noqa: BLE001 - the test reads it
            self.error = error
        finally:
            self.left.set()

    def release(self) -> None:
        self._release.set()

    def finish(self) -> None:
        self.release()
        assert self.left.wait(10), f"the occupant of {self.size} bytes did not leave"
        assert self.error is None, self.error


class Slots:
    """The occupants of one test, and the log of the keeper."""

    def __init__(self, log: SlotLog) -> None:
        self.log = log
        self._crowd: list[Occupant] = []

    def occupy(self, size: int, *, wait: bool = True) -> Occupant:
        """Start a thread that asks for a slot; do not wait for the answer."""
        occupant = Occupant(size, wait=wait).start()
        self._crowd.append(occupant)
        return occupant

    def enter(self, size: int, *, wait: bool = True) -> Occupant:
        """A message that gets in at once (with a slot, or without one when it may not wait): not
        one that waited out its wait and went ahead."""
        occupant = self.occupy(size, wait=wait)
        deadline = time.monotonic() + 10
        while not occupant.entered.is_set():
            assert not self.log.said(waits(size)), f"the message of {size} bytes had to wait"
            assert time.monotonic() < deadline, f"the message of {size} bytes was not let in"
            time.sleep(0.002)
        assert not self.log.said(waits(size)), f"the message of {size} bytes had to wait"
        return occupant

    def held_off(self, size: int) -> Occupant:
        """A message that is put to wait: it says so, and is not inside."""
        occupant = self.occupy(size)
        assert self.log.wait_for(waits(size)), f"the message of {size} bytes did not wait"
        assert not occupant.entered.is_set(), f"the message of {size} bytes got in"
        return occupant

    def dismiss(self) -> None:
        for occupant in self._crowd:
            occupant.release()
        for occupant in self._crowd:
            occupant.left.wait(10)


@pytest.fixture
def slots(monkeypatch: pytest.MonkeyPatch) -> Iterator[Slots]:
    """A keeper of its own (nothing another test left parked is in the way), with the log of what
    it says, and no wait that outlasts a failing test by long."""
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    log = SlotLog()
    logger = submission.logger
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(log)
    crowd = Slots(log)
    try:
        yield crowd
    finally:
        crowd.dismiss()
        logger.removeHandler(log)
        logger.setLevel(level)


def test_the_sizes_and_counts_of_the_slots() -> None:
    assert submission.LARGE_SEND_BYTES == LARGE
    assert submission.HUGE_SEND_BYTES == HUGE
    assert submission.MAX_LARGE_SENDS == 2
    assert submission.LARGE_SEND_WAIT == 120.0


def test_a_message_under_the_large_size_takes_no_slot(slots: Slots) -> None:
    slots.enter(LARGE)
    slots.enter(LARGE + 1)  # both slots taken
    for size, wait in ((LARGE - 1, True), (LARGE - 1, False), (0, True)):
        with submission.large_message_slot(size, wait=wait):
            pass  # at once: a wait here would be the 5 s of the fixture
    assert slots.log.lines() == []


def test_two_messages_under_the_huge_size_share_the_slots(slots: Slots) -> None:
    first = slots.enter(LARGE)
    slots.enter(HUGE - 1)  # the biggest that is not huge: in beside the first
    third = slots.held_off(LARGE + 7)
    first.release()
    assert third.entered.wait(5)


def test_a_huge_message_takes_a_free_slot_beside_a_large_one(slots: Slots) -> None:
    """It once waited for the large one to go and held the others off while it
    ran. Now it is one message among the others, with one slot."""
    first = slots.enter(LARGE)
    huge = slots.enter(HUGE)  # in beside the large one at once

    later = slots.held_off(LARGE + 1)  # both slots are held now
    first.release()
    assert later.entered.wait(5), "it takes the slot the large one gave back"
    huge.release()


def test_two_huge_messages_run_together(slots: Slots) -> None:
    first = slots.enter(HUGE)
    slots.enter(HUGE + 1)  # in beside the first: it did not wait for it
    third = slots.held_off(HUGE + 2)
    first.release()
    assert third.entered.wait(5)


def test_a_waiting_huge_message_gets_the_first_slot_that_comes_free(slots: Slots) -> None:
    """Both slots are held. A huge message waits for one, as any message does: it is not kept
    waiting for the other one as well, which a message that had to run alone was."""
    first = slots.enter(LARGE)
    slots.enter(LARGE + 1)
    huge = slots.held_off(HUGE)
    first.release()
    assert huge.entered.wait(5)


def test_a_huge_message_that_gives_up_takes_nothing_from_the_ones_that_wait(
    slots: Slots, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 1.5)
    first = slots.enter(LARGE)  # stays for good
    slots.enter(LARGE + 1)  # and so does this one
    huge = slots.held_off(HUGE)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 20.0)  # the next one's wait is long
    late = slots.held_off(LARGE + 3)

    assert huge.entered.wait(10), "it went ahead without a slot after its wait"
    assert any(
        f"a send of {HUGE} bytes got no large-send slot" in line
        for line in slots.log.lines(logging.WARNING)
    )
    huge.finish()  # it held no slot, and gives none back
    assert not late.entered.wait(0.3), "no slot is free: the one that gave up took none"
    first.release()
    assert late.entered.wait(5)
    assert any(
        f"a send of {LARGE + 3} bytes got a large-send slot after" in line
        for line in slots.log.lines(logging.INFO)
    )


def test_wait_false_goes_ahead_without_a_slot_at_once(slots: Slots) -> None:
    slots.enter(LARGE)
    slots.enter(LARGE + 1)

    started = time.monotonic()
    with submission.large_message_slot(LARGE + 2, wait=False):
        pass
    assert time.monotonic() - started < 2.0, "it waited"

    assert slots.log.found_no_free_slot(LARGE + 2)
    assert slots.log.lines(logging.WARNING) == []


def test_wait_false_takes_a_slot_that_is_free_and_gives_back_only_that(slots: Slots) -> None:
    first = slots.enter(LARGE, wait=False)
    slots.enter(LARGE + 1, wait=False)
    third = slots.enter(LARGE + 2, wait=False)  # no slot to be had: it goes ahead without one
    assert not slots.log.found_no_free_slot(LARGE)
    assert not slots.log.found_no_free_slot(LARGE + 1)
    assert slots.log.found_no_free_slot(LARGE + 2)

    waiter = slots.held_off(LARGE + 3)  # a message that does wait finds both slots taken
    third.finish()  # leaving without a slot gives none back
    assert not waiter.entered.wait(0.2)
    first.release()
    assert waiter.entered.wait(5)


def test_wait_false_for_a_huge_message_needs_one_slot_free(slots: Slots) -> None:
    """It once needed every slot to be free; now one is enough, as for any
    message."""
    held = slots.enter(LARGE)
    huge = slots.enter(HUGE, wait=False)  # a slot is free: it takes it
    assert not slots.log.found_no_free_slot(HUGE)
    slots.enter(LARGE + 2, wait=False)  # both are taken: it goes ahead without one
    assert slots.log.found_no_free_slot(LARGE + 2)
    huge.finish()
    held.finish()

    slots.enter(HUGE + 1, wait=False)  # nothing is held: it has a slot
    slots.enter(HUGE + 2, wait=False)  # ... and so has this one
    assert not slots.log.found_no_free_slot(HUGE + 1)
    assert not slots.log.found_no_free_slot(HUGE + 2)
    slots.enter(LARGE + 4, wait=False)  # ... and this one has none
    assert slots.log.found_no_free_slot(LARGE + 4)


def test_a_wait_ends_and_the_log_says_so(slots: Slots, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.5)
    slots.enter(LARGE)
    slots.enter(LARGE + 1)

    started = time.monotonic()
    with submission.large_message_slot(LARGE + 2):
        waited = time.monotonic() - started
    assert waited >= 0.5

    assert any(waits(LARGE + 2) in x for x in slots.log.lines(logging.INFO))
    (warning,) = slots.log.lines(logging.WARNING)
    assert warning.startswith(f"a send of {LARGE + 2} bytes got no large-send slot in ")
    assert warning.endswith("; sending it without one")


def test_a_huge_message_gives_up_after_the_wait_too(
    slots: Slots, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 0.5)
    slots.enter(LARGE)
    slots.enter(LARGE + 1)  # (one slot is enough for it to get in)

    with submission.large_message_slot(HUGE):
        pass

    (warning,) = slots.log.lines(logging.WARNING)
    assert f"a send of {HUGE} bytes got no large-send slot" in warning


def test_a_wait_that_succeeds_says_how_long_it_was(slots: Slots) -> None:
    first = slots.enter(LARGE)
    slots.enter(LARGE + 1)
    third = slots.held_off(LARGE + 2)
    first.release()
    assert third.entered.wait(5)
    assert any(
        x.startswith(f"a send of {LARGE + 2} bytes got a large-send slot after ")
        for x in slots.log.lines(logging.INFO)
    )


def test_a_thread_inside_a_slot_passes_through(slots: Slots) -> None:
    """A rule forward made while a message is being delivered is part of that send: it would wait
    for the slot it sits in. It does not, whatever its size, and does not give the slot back."""
    slots.enter(LARGE)
    with submission.large_message_slot(LARGE + 1):  # the second slot
        started = time.monotonic()
        for size in (LARGE + 2, HUGE, HUGE + 1):
            for wait in (True, False):
                with submission.large_message_slot(size, wait=wait):
                    pass
        assert time.monotonic() - started < 2.0, "a nested send waited"
        assert slots.log.lines() == []

        third = slots.held_off(LARGE + 3)  # the outer slot is still held
    assert third.entered.wait(5)


def test_a_thread_inside_a_huge_message_passes_through_too(slots: Slots) -> None:
    slots.enter(LARGE)  # the other slot
    with submission.large_message_slot(HUGE):
        with submission.large_message_slot(HUGE + 1), submission.large_message_slot(LARGE):
            pass
        waiter = slots.held_off(LARGE + 5)  # the huge message still has its slot
    assert waiter.entered.wait(5)


@pytest.mark.parametrize("size", [LARGE, HUGE], ids=["large", "huge"])
def test_a_slot_is_given_back_when_the_send_fails(slots: Slots, size: int) -> None:
    for _ in range(3):
        with (
            pytest.raises(RuntimeError, match="the send failed"),
            submission.large_message_slot(size),
        ):
            raise RuntimeError("the send failed")

    first = slots.enter(LARGE)
    second = slots.enter(LARGE + 1)  # both slots are free
    first.finish()
    second.finish()
    slots.enter(HUGE + 2)  # and a huge message gets in


def test_a_thread_is_no_longer_inside_once_its_slot_is_given_back(slots: Slots) -> None:
    with submission.large_message_slot(LARGE):
        pass
    slots.enter(LARGE + 1)
    slots.enter(LARGE + 2)

    with submission.large_message_slot(LARGE + 3, wait=False):  # not "inside": it finds no slot
        pass
    assert slots.log.found_no_free_slot(LARGE + 3)


def test_the_slots_hold_their_limits_under_load(
    slots: Slots, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many threads ask at once for slots of every size: never more than two large messages
    inside, huge or not (a huge one counts as one: it once needed every slot),
    and every one of them gets through."""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 60.0)
    guard = threading.Lock()
    inside = {"large": 0, "huge": 0}
    broken: list[str] = []
    finished: list[int] = []

    def work(size: int) -> None:
        if size < LARGE:
            with submission.large_message_slot(size):
                pass
        else:
            kind = "huge" if size >= HUGE else "large"
            with submission.large_message_slot(size):
                with guard:
                    inside[kind] += 1
                    if inside["huge"] + inside["large"] > submission.MAX_LARGE_SENDS:
                        broken.append(f"{kind} {size}: {dict(inside)}")
                time.sleep(0.001)
                with guard:
                    inside[kind] -= 1
        with guard:
            finished.append(size)

    sizes = [0, LARGE - 1, LARGE, LARGE + 5, HUGE - 1, HUGE, HUGE + 9]
    rng = random.Random(11)
    threads = [
        threading.Thread(target=functools.partial(work, rng.choice(sizes)), daemon=True)
        for _ in range(60)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert broken == []
    assert len(finished) == len(threads)
    assert not [t for t in threads if t.is_alive()]


def test_a_submit_of_a_huge_message_holds_one_slot(
    factory: sessionmaker[Session], slots: Slots, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size ``submit()`` hands the keeper is the message's, and a huge message holds ONE slot
    (it once held them all): with the huge size lowered to this message's, a
    large one that cannot wait finds the other slot free while the ``submit()`` is under way, and a
    second finds none."""
    raw = _mail(stamped=True)
    assert len(raw) >= LARGE
    monkeypatch.setattr(submission, "HUGE_SEND_BYTES", len(raw))
    with session_scope(factory) as session:
        _users(session)
    inside, release = threading.Event(), threading.Event()
    real = submission._prepare_for_transmission

    def parked(message: bytes, sender_domain: str) -> tuple[bytes, list[str]]:
        inside.set()
        assert release.wait(PARK_LIMIT)
        return real(message, sender_domain)

    monkeypatch.setattr(submission, "_prepare_for_transmission", parked)

    def send() -> None:
        with session_scope(factory) as session:
            submission.submit(session, _mailbox(session, ALICE), raw)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert inside.wait(10), "the send did not start"
        slots.enter(LARGE + 7, wait=False)  # a large message that cannot wait: the other slot
        assert not slots.log.found_no_free_slot(LARGE + 7)
        slots.enter(LARGE + 8, wait=False)  # and a second: none is left
        assert slots.log.found_no_free_slot(LARGE + 8)
    finally:
        release.set()
        sender.join(30)
    assert not sender.is_alive()
    with session_scope(factory) as session:
        assert len(_items(session, BOB, SpecialFolder.INBOX)) == 1
