"""EWS CreateItem prepares its messages before its write transaction.

CreateItem used to do everything inside the request's single write transaction: ``BEGIN IMMEDIATE``
at the sign-in, held to the commit, with every message of the request decoded, checked, gated,
stamped, parsed, serialized and read in between. Every other
writer waited for it and gave up at the 5 s busy timeout. Now the transport reads the facts through
a read-only session, does the work of each message item with no session at all, and the write
transaction re-checks and stores. These tests pin, with the lock probe of
``tests/support/write_lock_probe.py``:

* that no large parse, serialization or decode runs inside a write transaction of CreateItem, for
  the Mac's pair (a SendOnly with a megabyte of MIME and then a SaveOnly copy of it into Sent
  Items) and for a structured message with a file attachment; and that a request takes the write
  lock once (its sign-in check reads);
* that other writers (a second client's requests, a direct write) are not held up by a send whose
  preparation is slow on purpose;
* the races: the saved folder deleted between the phases, the caller's addresses changed between
  them (a send prepared again inside the transaction, and why), the large-send slot held from before
  the work to after the commit and never waited for inside a transaction;
* the answers: one per child of ``m:Items`` in the order of the request, whichever of them were
  prepared; and the identity gate as a decision (``ews.sendmime``): equal to the function as it was
  over a grid of Froms and Senders for seven callers, the pure identity equal to
  ``AccessContext.send_identity``, and the session-free envelope sender equal to
  ``resolve_envelope_sender`` on gated bytes;
* the header block read for recipients (``content.mime.parse_header_block``): the same names and
  addresses as the whole message gives, for raw Shift-JIS, GB2312 and UTF-8 headers and ASCII ones,
  at the three places that decide who receives the mail (the envelope, the From check, the Sent
  copy's Bcc rows), and a whole parse only for a block that is neither ASCII nor UTF-8.

The app is built the way ``__main__`` builds it: a read-only engine over the same database file.
Names the change adds are imported where they are used, so that each test fails by itself on the
code before it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import random
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, fromstring
from xml.sax.saxutils import escape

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
    has_header,
    header_addresses,
    parse_bytes,
)
from pyexchangeserver.content.mime import (
    HEADER_BREAKS,
    ParsedMessage,
    defang_headers,
    header_section,
    parse_message,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.access import (
    AccessContext,
    SendIdentityError,
    build_access_context,
)
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.serializers import MSG_UNSENT
from pyexchangeserver.ews.soap import NS_M, NS_T, RequestHeader, build_request_envelope
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.outbound import unsafe_envelope_address
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    add_alias,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    delete_folder,
    init_schema,
    remove_alias,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

ALICE = "alice@example.com"
ALICE_ALIAS = "a@alias.test"
BOB = "bob@example.com"
BOSS = "boss@example.com"
ASST = "asst@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
MALLORY = "mallory@example.com"
PASSWORD = "pw"

#: Just over 1 MiB once it is a message: a photo of this many random bytes, base64 adds a third.
PHOTO = 780_000

#: Argon2 is slow on purpose and every test seeds accounts: they share this one hash of "pw".
_PW_HASH = hash_password(PASSWORD)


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
    """Alice (with an alias on another domain), Bob, Mallory, and Boss with Asst as a delegate who
    may impersonate and send on his behalf."""
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        create_user(session, BOB, PASSWORD, display_name="Bob")
        create_user(session, MALLORY, PASSWORD, display_name="Mallory")
        boss = create_user(session, BOSS, PASSWORD, display_name="Boss")
        asst = create_user(session, ASST, PASSWORD, display_name="Asst")
        session.add(UserAddress(user_id=alice.id, address=ALICE_ALIAS))
        session.flush()
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=True)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    url = f"sqlite+pysqlite:///{tmp_path / 'ews.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    app = build_ews_app(factory, read_factory=read_factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield World(url, engine, factory, read_engine, read_factory, client)
    finally:
        await client.close()
        read_engine.dispose()
        engine.dispose()


def _ews(world: World, user: str = ALICE) -> EwsClient:
    return EwsClient(world.client, username=user, password=PASSWORD)


# --------------------------------------------------------------------------- #
# Messages and requests
# --------------------------------------------------------------------------- #


def _mime(
    *,
    to: str | None = CAROL,
    cc: str | None = BOB,
    bcc: str | None = None,
    from_: str | None = ALICE,
    subject: str = "Photos",
    photos: list[tuple[str, int]] | None = None,
    stamped: bool = False,
    headers: tuple[tuple[str, str], ...] = (),
) -> bytes:
    """What Mail 844 puts in t:MimeContent: From / To / Cc / Subject (no Bcc header, no Date and
    no Message-ID unless asked), a line of text and the photos, of random bytes."""
    message = EmailMessage()
    if from_ is not None:
        message["From"] = f"Alice <{from_}>" if from_ == ALICE else from_
    if to is not None:
        message["To"] = to
    if cc is not None:
        message["Cc"] = cc
    if bcc is not None:
        message["Bcc"] = bcc
    message["Subject"] = subject
    for name, value in headers:
        message[name] = value
    if stamped:
        message["Date"] = "Mon, 26 Oct 2026 10:00:00 +0000"
        message["Message-ID"] = "<mac-1@example.com>"
    message.set_content("The photos are attached.\n")
    for number, (name, size) in enumerate(photos or []):
        message.add_attachment(
            random.Random(number).randbytes(size),
            maintype="image",
            subtype="jpeg",
            filename=name,
        )
    return message.as_bytes()


def _boxes(tag: str, *addresses: str) -> str:
    inner = "".join(
        f"<t:Mailbox><t:EmailAddress>{escape(a)}</t:EmailAddress></t:Mailbox>" for a in addresses
    )
    return f"<t:{tag}>{inner}</t:{tag}>"


def _from_element(address: str) -> str:
    return (
        f"<t:From><t:Mailbox><t:Name>Alice</t:Name>"
        f"<t:EmailAddress>{escape(address)}</t:EmailAddress></t:Mailbox></t:From>"
    )


def _beside(
    *,
    to: tuple[str, ...] = (CAROL,),
    cc: tuple[str, ...] = (BOB,),
    bcc: tuple[str, ...] = (DAN,),
    from_: str = ALICE,
) -> str:
    """The structured elements Mail 844 sends after the MimeContent, in schema order."""
    return (
        _boxes("ToRecipients", *to)
        + _boxes("CcRecipients", *cc)
        + _boxes("BccRecipients", *bcc)
        + _from_element(from_)
    )


def _mime_content(mime: bytes) -> str:
    return f"<t:MimeContent>{base64.b64encode(mime).decode('ascii')}</t:MimeContent>"


def _structured(
    photo: bytes | None = None,
    *,
    subject: str = "Structured",
    to: tuple[str, ...] = (CAROL,),
    cc: tuple[str, ...] = (BOB,),
    bcc: tuple[str, ...] = (DAN,),
    from_: str | None = None,
) -> str:
    """A structured t:Message: subject, body, a file attachment, the recipient lists."""
    attachments = ""
    if photo is not None:
        attachments = (
            "<t:Attachments><t:FileAttachment><t:Name>IMG_0001.jpg</t:Name>"
            "<t:ContentType>image/jpeg</t:ContentType>"
            f"<t:Content>{base64.b64encode(photo).decode('ascii')}</t:Content>"
            "</t:FileAttachment></t:Attachments>"
        )
    return (
        f"<t:Subject>{escape(subject)}</t:Subject>"
        '<t:Body BodyType="Text">see attached</t:Body>'
        + attachments
        + _boxes("ToRecipients", *to)
        + (_boxes("CcRecipients", *cc) if cc else "")
        + (_boxes("BccRecipients", *bcc) if bcc else "")
        + (_from_element(from_) if from_ is not None else "")
    )


def _saved_in(folder: str, *, distinguished: bool = True) -> str:
    """m:SavedItemFolderId naming a distinguished folder or an opaque FolderId."""
    kind = "DistinguishedFolderId" if distinguished else "FolderId"
    return f'<m:SavedItemFolderId><t:{kind} Id="{folder}"/></m:SavedItemFolderId>'


def _impersonating(address: str) -> str:
    return (
        "<t:ExchangeImpersonation><t:ConnectingSID>"
        f"<t:PrimarySmtpAddress>{address}</t:PrimarySmtpAddress>"
        "</t:ConnectingSID></t:ExchangeImpersonation>"
    )


async def _create_all(
    world: World,
    disposition: str,
    children: str,
    *,
    saved: str = "",
    user: str = ALICE,
    header_xml: str = "",
) -> list[Element]:
    """A CreateItem carrying ``children`` (the XML of every child of m:Items); its response
    messages."""
    body = (
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}'
        f"<m:Items>{children}</m:Items></m:CreateItem>"
    )
    response = await _ews(world, user).call(body, header_xml=header_xml)
    return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")


async def _create(
    world: World,
    disposition: str,
    inner: str,
    *,
    saved: str = "",
    user: str = ALICE,
    header_xml: str = "",
) -> Element:
    """A CreateItem of one t:Message made of ``inner``; its one response message."""
    (message,) = await _create_all(
        world,
        disposition,
        f"<t:Message>{inner}</t:Message>",
        saved=saved,
        user=user,
        header_xml=header_xml,
    )
    return message


def _code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


def _item_ids(message: Element) -> list[str]:
    return [node.get("Id", "") for node in message.iter(f"{{{NS_T}}}ItemId")]


# --------------------------------------------------------------------------- #
# What was stored
# --------------------------------------------------------------------------- #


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


def _items(world: World, address: str, role: SpecialFolder) -> list[dict[str, Any]]:
    """The items of a folder as plain data: subject, attachments, rows, flags, the raw MIME."""
    with session_scope(world.factory) as session:
        folder = folder_by_role(session, _mailbox(session, address).id, role)
        assert folder is not None
        rows = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [
            {
                "subject": item.subject,
                "attachments": sorted(a.name for a in item.attachments),
                "attachment_hashes": sorted(
                    hashlib.sha256(a.content or b"").hexdigest() for a in item.attachments
                ),
                "recipients": sorted(
                    (int(r.recipient_type), r.email_address or "") for r in item.recipients
                ),
                "properties": {p.prop_key: p.value_text for p in item.properties},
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


def _count_items(world: World) -> int:
    with session_scope(world.factory) as session:
        return len(session.scalars(select(Item)).all())


def _header(raw: bytes, name: str) -> str:
    return str(parse_bytes(header_section(raw), SMTP_POLICY)[name])


def _has(raw: bytes, name: str) -> bool:
    return has_header(parse_bytes(header_section(raw), SMTP_POLICY), name)


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first CreateItem, right after its message has been
    prepared: between the phases. Yields the list of preparations so far."""
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    original = PREPARERS["CreateItem"]
    calls: list[int] = []

    def compute(facts: Any, held: ExitStack) -> object:
        result = original.compute(facts, held)
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    monkeypatch.setitem(PREPARERS, "CreateItem", Preparer(read=original.read, compute=compute))
    yield calls


@contextmanager
def after_the_first_wire_message(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first send, right after it has made its wire bytes
    (``_prepare_for_transmission``): between the phases of a send. Before the change that moment was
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

#: The most whole-message parses (of a megabyte) the Mac's pair makes between them, counted at the
#: email parser: 12 before the change (8 for the send, 4 for the copy), 9 now (6 and 3). The copies
#: share one reading where their bytes are the same, and the gate and the stamp read the header
#: block, parsing the message whole only to change it.
MOST_WHOLE_PARSES_OF_THE_PAIR = 9


async def test_the_macs_pair_runs_no_large_work_inside_a_write_transaction(world: World) -> None:
    """Mail 844 sends a message twice: CreateItem SendOnly with the MIME (a megabyte of photo, To a
    remote address, Cc a local one, Bcc and From in elements beside it), then CreateItem SaveOnly
    of the same MIME into Sent Items. Before the change every parse, serialization and decode of
    both was inside the request's write transaction."""
    mime = _mime(photos=[("IMG_0001.jpg", PHOTO)])
    with lock_probe() as probe:
        sent = await _create(world, "SendOnly", _mime_content(mime) + _beside())
        saved = await _create(
            world, "SaveOnly", _mime_content(mime) + _beside(), saved=_saved_in("sentitems")
        )

    probe.assert_nothing_inside_lock()
    assert len(probe.whole_parses()) <= MOST_WHOLE_PARSES_OF_THE_PAIR, probe.whole_parses()
    assert _code(sent) == "NoError" and _code(saved) == "NoError"
    assert len(_item_ids(saved)) == 1, "a SaveOnly answers the saved item's id"
    # The send: the remote recipients are queued (the blind one included), the local Cc is
    # delivered, and nothing on the wire names the Bcc address.
    (row,) = _outbound(world)
    assert json.loads(row.envelope_to) == [CAROL, DAN] and row.envelope_from == ALICE
    assert not _has(row.mime_blob, "Bcc") and DAN.encode() not in header_section(row.mime_blob)
    assert _has(row.mime_blob, "Message-ID") and _has(row.mime_blob, "Date")
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    assert inbox["attachments"] == ["IMG_0001.jpg"] and inbox["mime"] == row.mime_blob
    # The copy: filed in Sent Items as the client wrote it (no stamp), a draft by MAPI's flag, with
    # the blind recipient as a row.
    (copy,) = _items(world, ALICE, SpecialFolder.SENT)
    assert copy["attachments"] == ["IMG_0001.jpg"]
    assert (int(RecipientType.BCC), DAN) in copy["recipients"]
    assert copy["properties"][MSG_UNSENT] == "1"
    assert _items(world, ALICE, SpecialFolder.DRAFTS) == []


async def test_a_structured_sendandsavecopy_with_an_attachment_runs_no_large_work_in_the_lock(
    world: World,
) -> None:
    """A structured t:Message with a megabyte t:FileAttachment, SendAndSaveCopy: the attachment is
    decoded once (before the transaction), written into the composed MIME, and adopted as the rows
    of the Sent copy from that one decoding."""
    photo = random.Random(7).randbytes(PHOTO)
    with lock_probe() as probe:
        message = await _create(world, "SendAndSaveCopy", _structured(photo))

    probe.assert_nothing_inside_lock()
    assert _code(message) == "NoError"
    assert _item_ids(message) == [], "the saved copy is filed but not handed back"
    (row,) = _outbound(world)
    assert json.loads(row.envelope_to) == [CAROL, DAN]
    assert len(row.mime_blob) >= 1024 * 1024
    wanted = hashlib.sha256(photo).hexdigest()
    (inbox,) = _items(world, BOB, SpecialFolder.INBOX)
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert inbox["attachment_hashes"] == [wanted]
    assert sent["attachments"] == ["IMG_0001.jpg"] and sent["attachment_hashes"] == [wanted]
    assert (int(RecipientType.BCC), DAN) in sent["recipients"]


async def test_a_structured_draft_save_runs_no_large_work_inside_a_write_transaction(
    world: World,
) -> None:
    """The same, saved and not sent (a client's draft with a photo): prepared like a send."""
    photo = random.Random(8).randbytes(PHOTO)
    with lock_probe() as probe:
        message = await _create(world, "SaveOnly", _structured(photo, bcc=()))

    probe.assert_nothing_inside_lock()
    assert _code(message) == "NoError" and len(_item_ids(message)) == 1
    assert _outbound(world) == []
    (draft,) = _items(world, ALICE, SpecialFolder.DRAFTS)
    assert draft["attachment_hashes"] == [hashlib.sha256(photo).hexdigest()]


async def test_a_createitem_takes_the_write_lock_once(world: World) -> None:
    """The sign-in check of the request and the look-up the messages are prepared from are reads:
    the request's one write transaction is the one that stores them."""
    with lock_probe() as probe:
        message = await _create(world, "SendAndSaveCopy", _mime_content(_mime()))
    assert _code(message) == "NoError"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_a_request_with_nothing_to_prepare_takes_the_write_lock_once_as_well(
    world: World,
) -> None:
    """A CreateItem whose children are not messages (a contact) has nothing to prepare; the sign-in
    check still reads, and the write transaction is the request's only one."""
    contact = "<t:Contact><t:GivenName>Pat</t:GivenName></t:Contact>"
    with lock_probe() as probe:
        (message,) = await _create_all(world, "SaveOnly", contact)
    assert _code(message) == "NoError"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_without_a_read_factory_the_reads_take_the_write_lock_as_they_did(
    tmp_path: Path,
) -> None:
    """``build_ews_app(factory)`` alone is what every other test builds: the sends work, their reads
    go through the write factory."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'plain.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        ews = EwsClient(client, username=ALICE, password=PASSWORD)
        (message,) = await ews.create_item("SendOnly", mime=_mime(), to=[CAROL])
        assert _code(message) == "NoError"
        with session_scope(factory) as session:
            assert len(session.scalars(select(OutboundMessage)).all()) == 1
    finally:
        await client.close()
        engine.dispose()


def test_createitem_registers_a_preparer_and_only_the_sending_operations_do() -> None:
    """(SendItem has one too: the two operations that send what a client composed. CreateAttachment
    and DeleteAttachment have one each: the two edits of a draft's files, which compose the draft
    they are sent from. UpdateItem has one: the edit of a draft's body or fields, which composes
    the draft's MIME.)"""
    from pyexchangeserver.ews.operations import REGISTRY
    from pyexchangeserver.ews.operations.base import PREPARERS

    assert set(PREPARERS) == {
        "CreateItem",
        "SendItem",
        "CreateAttachment",
        "DeleteAttachment",
        "UpdateItem",
    }
    assert set(PREPARERS) <= set(REGISTRY)


def _checked_out(engine: Engine) -> int:
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


async def test_no_connection_is_held_while_a_message_is_prepared(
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
    message = await _create(world, "SendOnly", _mime_content(_mime()))
    assert _code(message) == "NoError"
    assert checked_out == [(0, 0)], "(write engine, read engine)"


# --------------------------------------------------------------------------- #
# 2. The sign-in check reads; the read phase writes nothing
# --------------------------------------------------------------------------- #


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
        stranger = EwsClient(world.client, username=ALICE, password="not the password")
        began = time.monotonic()
        with pytest.raises(EwsClientError) as caught:
            await stranger.get_folder("inbox")
        elapsed = time.monotonic() - began
    finally:
        release.set()
        await holder
    assert caught.value.status == 401
    assert elapsed < 3.0, f"the sign-in waited {elapsed:.1f} s for the write lock"


async def test_main_gives_the_ews_app_the_read_only_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The app ``main()`` serves, with the web UI off (the default): the sign-in check of an EWS
    request reads through the read-only engine, so a wrong password is told 401 while another writer
    holds the lock; and a CreateItem through it is stored, with the read-only engine in place."""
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
        with pytest.raises(EwsClientError) as caught:
            await EwsClient(client, username=ALICE, password="wrong").get_folder("inbox")
        elapsed = time.monotonic() - began
        release.set()
        await holder
        ews = EwsClient(client, username=ALICE, password=PASSWORD)
        (message,) = await ews.create_item("SendOnly", mime=_mime(), to=[CAROL])
        assert _code(message) == "NoError"
        with session_scope(factory) as session:
            assert len(session.scalars(select(OutboundMessage)).all()) == 1
    finally:
        release.set()
        await holder
        await client.close()
        engine.dispose()
    assert caught.value.status == 401
    assert elapsed < 3.0, f"the sign-in waited {elapsed:.1f} s for the write lock"


async def test_a_denied_impersonation_is_refused_before_any_write_transaction(
    world: World,
) -> None:
    """``ImpersonationDeniedError`` out of the read phase is still the fault the transport makes of
    it (a SOAP fault, HTTP 500, ErrorImpersonateUserDenied), and the write lock was never asked
    for."""
    with lock_probe() as probe, pytest.raises(EwsClientError) as caught:
        await _create(
            world,
            "SendOnly",
            _mime_content(_mime()),
            user=ASST,
            header_xml=_impersonating(ALICE),  # Asst holds no grant on Alice
        )
    assert caught.value.status == 500 and b"ErrorImpersonateUserDenied" in caught.value.body
    assert probe.transactions == []
    assert _outbound(world) == []


async def test_a_saved_folder_made_on_demand_is_still_made_by_the_write_phase(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """``conversationhistory`` is a standard folder real clients create on first use; resolving it
    creates it. The read step reads through a session that cannot write, so it does not create it
    (and prepares nothing for the request); the write phase does, as it always did. The journal says
    nothing of a folder that was not found: it was made."""
    from pyexchangeserver.ews.folders import reset_unresolved_log

    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.folders")
    reset_unresolved_log()
    with session_scope(world.factory) as session:
        assert (
            folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CONVERSATION_HISTORY)
            is None
        )
    message = await _create(
        world,
        "SaveOnly",
        _mime_content(_mime(subject="History")),
        saved=_saved_in("conversationhistory"),
    )
    assert _code(message) == "NoError"
    (item,) = _items(world, ALICE, SpecialFolder.CONVERSATION_HISTORY)
    assert item["subject"] == "History"
    assert not [r for r in caplog.records if "distinguished folder not found" in r.getMessage()]


async def test_a_saved_folder_name_that_resolves_to_nothing_is_logged_once_with_who_asked(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The read step's first look is quiet, and the write phase reports the name as it always did:
    one line, naming the operation and the user."""
    from pyexchangeserver.ews.folders import reset_unresolved_log

    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.folders")
    reset_unresolved_log()
    message = await _create(world, "SaveOnly", _mime_content(_mime()), saved=_saved_in("voicemail"))
    assert _code(message) == "ErrorFolderNotFound"
    said = [
        r.getMessage() for r in caplog.records if "distinguished folder not found" in r.getMessage()
    ]
    assert len(said) == 1 and "name=voicemail op=CreateItem user=alice@example.com" in said[0]


# --------------------------------------------------------------------------- #
# 3. Other writers during a send whose preparation is slow
# --------------------------------------------------------------------------- #


async def test_other_writers_are_not_held_up_by_a_slow_preparation(world: World) -> None:
    """The first large parse of a megabyte SendOnly sleeps 6 s (longer than the 5 s busy timeout).
    Meanwhile a second client's GetFolder and CreateItem, and a direct write from another thread,
    all succeed at once. Before the change the sleep was inside the lock and each of them failed
    after 5 s: HTTP 500, "database is locked"."""
    big = _mime(photos=[("IMG_0001.jpg", PHOTO)])

    def direct_write() -> str:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))
        return "written"

    async def second_clients_requests() -> list[str]:
        other = _ews(world, BOB)
        (folders,) = await other.get_folder("inbox")
        (small,) = await other.create_item("SaveOnly", subject="small", body="hi", to=[CAROL])
        return [_code(folders), _code(small)]

    with slow_first_large_parse(6.0) as slow:
        sending = asyncio.create_task(_create(world, "SendOnly", _mime_content(big) + _beside()))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            second_clients_requests(), asyncio.to_thread(direct_write), return_exceptions=True
        )
        others_took = time.monotonic() - began
        still_preparing = not sending.done()
        sent = await sending

    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {others_took:.1f} s: {failed!r}"
    assert still_preparing, "the others finished while the large send was still being prepared"
    assert outcomes[0] == ["NoError", "NoError"]
    assert _code(sent) == "NoError"
    assert len(_outbound(world)) == 1


async def test_several_requests_at_once_all_succeed(world: World) -> None:
    """Six CreateItems from three users at once, through the read-only engine and the write
    engine's one lock: each is answered, and each message is stored once."""
    users = [ALICE, BOB, MALLORY]

    async def send(number: int, user: str) -> str:
        message = await _create(
            world,
            "SendAndSaveCopy",
            _structured(subject=f"s{number}", to=(CAROL,), cc=(), bcc=()),
            user=user,
        )
        return _code(message)

    codes = await asyncio.gather(*(send(n, users[n % 3]) for n in range(6)))
    assert codes == ["NoError"] * 6
    assert len(_outbound(world)) == 6
    assert _count_items(world) == 6  # the six Sent copies


# --------------------------------------------------------------------------- #
# 4. Races between the phases
# --------------------------------------------------------------------------- #


async def test_a_saved_folder_deleted_between_the_phases_is_told_folder_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy of a send is to go into a folder the client made. It is deleted after the message
    was prepared: the request is answered ErrorFolderNotFound at the write phase, as a folder that
    was never there is, and nothing is sent or stored."""
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")

    def delete_the_folder() -> None:
        with session_scope(world.factory) as session:
            folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
            assert folder is not None
            delete_folder(session, folder)

    with after_the_first_wire_message(monkeypatch, delete_the_folder) as calls:
        message = await _create(
            world,
            "SendAndSaveCopy",
            _mime_content(_mime()),
            saved=_saved_in(folder_id, distinguished=False),
        )

    assert calls, "the message was prepared first"
    assert _code(message) == "ErrorFolderNotFound"
    assert _outbound(world) == []
    assert _items(world, BOB, SpecialFolder.INBOX) == []


async def test_a_write_permission_revoked_between_the_phases_is_told_folder_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mallory saves into a folder of Boss's that Boss shared with her as an Author: the write
    check ``resolve_saved_folder`` makes (``Right.WRITE`` through the folder's ACL) is made again at
    the write phase, so a permission taken back after the message was prepared draws
    ErrorFolderNotFound, and nothing is stored in Boss's mailbox."""
    from pyexchangeserver.ews.folders import encode_folder_id
    from pyexchangeserver.store.permissions import set_folder_permission

    with session_scope(world.factory) as session:
        boss = _mailbox(session, BOSS)
        drafts = folder_by_role(session, boss.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        set_folder_permission(session, drafts, "Author", MALLORY)
        shared = _saved_in(encode_folder_id(boss.id, drafts.fid), distinguished=False)

    first = await _create(
        world, "SaveOnly", _mime_content(_mime(subject="shared")), saved=shared, user=MALLORY
    )
    assert _code(first) == "NoError"
    assert [i["subject"] for i in _items(world, BOSS, SpecialFolder.DRAFTS)] == ["shared"]

    def take_it_back() -> None:
        with session_scope(world.factory) as session:
            folder = folder_by_role(session, _mailbox(session, BOSS).id, SpecialFolder.DRAFTS)
            assert folder is not None
            set_folder_permission(session, folder, "None", MALLORY)

    with after_the_first_preparation(monkeypatch, take_it_back) as calls:
        second = await _create(
            world, "SaveOnly", _mime_content(_mime(subject="again")), saved=shared, user=MALLORY
        )
    assert calls == [1]
    assert _code(second) == "ErrorFolderNotFound"
    assert [i["subject"] for i in _items(world, BOSS, SpecialFolder.DRAFTS)] == ["shared"]


async def test_a_saved_folder_made_again_between_the_phases_is_prepared_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The message was prepared for the Journal folder the read step found. It is deleted before
    the write phase, which makes the standard folder again (a new folder, another id): the folder
    the request names is not the one the message was prepared for, so it is prepared again, inside
    the transaction, and the journal says so. Nothing in a preparation is known to depend on the
    folder; the answer and the item are what a message made at the commit would have."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")

    def make_it_again() -> None:
        with session_scope(world.factory) as session:
            folder = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.JOURNAL)
            assert folder is not None
            delete_folder(session, folder)

    with after_the_first_preparation(monkeypatch, make_it_again) as calls:
        message = await _create(
            world,
            "SaveOnly",
            _mime_content(_mime(subject="Journalled")),
            saved=_saved_in("journal"),
        )

    assert calls == [1]
    assert _code(message) == "NoError"
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EWS CreateItem is prepared again inside its transaction: the saved folder changed since "
        "it was read"
    ]
    (item,) = _items(world, ALICE, SpecialFolder.JOURNAL)
    assert item["subject"] == "Journalled"


async def test_a_saved_folder_that_is_not_there_is_told_folder_not_found_without_a_preparation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request that will be answered ErrorFolderNotFound is not prepared: a megabyte of work,
    and a wait for a large-send slot, for nothing."""
    prepared: list[int] = []
    original = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str) -> Any:
        prepared.append(len(raw))
        return original(raw, sender_domain)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    with session_scope(world.factory) as session:
        folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
        assert folder is not None
        delete_folder(session, folder)

    message = await _create(
        world,
        "SendOnly",
        _mime_content(_mime(photos=[("a.jpg", 50_000)])),
        saved=_saved_in(folder_id, distinguished=False),
    )
    assert _code(message) == "ErrorFolderNotFound"
    assert prepared == []


@pytest.mark.parametrize(
    ("alias", "change", "answer", "sent_from"),
    [
        pytest.param(ALICE_ALIAS, "removed", "ErrorSendAsDenied", None, id="an alias removed"),
        pytest.param("late@alias.test", "added", "NoError", "late@alias.test", id="an alias added"),
    ],
)
async def test_a_callers_aliases_changed_between_the_phases_are_gated_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    alias: str,
    change: str,
    answer: str,
    sent_from: str | None,
) -> None:
    """The message says it is From an alias. The gate decided on the aliases Alice had when the
    message was prepared; at the commit her identity reads differently, and the message is gated
    again, inside the transaction: it is refused once the alias is gone (a message prepared as
    allowed must not go out) and sent once the alias has come (a message prepared as refused must
    not be refused). The journal says that the work was done again, and why."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                add_alias(session, _user(session, ALICE), alias)

    with after_the_first_preparation(monkeypatch, change_the_alias) as calls:
        message = await _create(world, "SendOnly", _mime_content(_mime(from_=alias)), user=ALICE)

    assert calls == [1]
    assert _code(message) == answer
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EWS CreateItem is prepared again inside its transaction: the caller's addresses "
        "changed since it was read"
    ]
    if sent_from is None:
        assert _outbound(world) == []
    else:
        (row,) = _outbound(world)
        assert row.envelope_from == sent_from and _header(row.mime_blob, "From") == sent_from


async def test_a_grant_revoked_between_the_phases_is_gated_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asst sends a message From Boss on his behalf; Boss revokes the grant after the message was
    prepared: the commit sees a different identity and refuses the message, which was prepared as
    allowed."""

    def revoke() -> None:
        with session_scope(world.factory) as session:
            set_delegate(
                session,
                _mailbox(session, BOSS),
                _user(session, ASST),
                can_impersonate=True,
                can_send_on_behalf=False,
            )

    with after_the_first_preparation(monkeypatch, revoke):
        message = await _create(world, "SendOnly", _mime_content(_mime(from_=BOSS)), user=ASST)
    assert _code(message) == "ErrorSendAsDenied"
    assert _outbound(world) == []


async def test_a_message_prepared_for_a_caller_who_changed_nothing_is_not_prepared_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    with after_the_first_preparation(monkeypatch, lambda: None) as calls:
        message = await _create(world, "SendAndSaveCopy", _mime_content(_mime()) + _beside())
    assert _code(message) == "NoError" and calls == [1]
    assert not [r for r in caplog.records if "prepared again" in r.getMessage()]


async def test_a_large_message_holds_its_slot_through_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With one slot (and the threshold lowered, so that no megabyte is needed), a message that is
    in its commit still holds it: the next large message waits for it, and gets in when the commit
    is over."""
    from pyexchangeserver.ews.operations import createitem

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
    original_commit = createitem.commit_submission

    def commit_when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(createitem, "commit_submission", commit_when_told)
    first = asyncio.create_task(
        _create(world, "SendOnly", _mime_content(_mime(photos=[("a.jpg", 40_000)])))
    )
    await _until(committing.is_set, "the first message to be in its commit")
    second = asyncio.create_task(
        _create(
            world,
            "SendOnly",
            _mime_content(_mime(from_=BOB, cc=None, photos=[("b.jpg", 40_000)], subject="second")),
            user=BOB,
        )
    )
    try:
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the second message to wait for the slot",
        )
        assert len(entered) == 1, "the second message began its work beside the first's commit"
    finally:
        resume.set()
    assert _code(await first) == "NoError" and _code(await second) == "NoError"
    assert len(entered) == 2
    assert len(_outbound(world)) == 2


async def test_a_large_message_waits_for_its_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is taken before the transaction opens. While a large message waits for one, a second
    client's requests and a direct write go through: it holds no write lock while it waits (inside
    the transaction it would have held it for up to LARGE_SEND_WAIT, 120 s)."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    other = _ews(world, BOB)

    def direct_write() -> None:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))

    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(
            _create(world, "SendOnly", _mime_content(_mime(photos=[("a.jpg", 40_000)])))
        )
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the large message to wait for the slot",
        )
        began = time.monotonic()
        await asyncio.gather(other.get_folder("inbox"), asyncio.to_thread(direct_write))
        assert time.monotonic() - began < 4.0
        assert not waiting.done()
    finally:
        held.__exit__(None, None, None)
    assert _code(await waiting) == "NoError"


async def test_a_large_message_that_fails_in_its_commit_gives_its_slot_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is let go when the request ends, whatever way it ends: with one slot, the message
    after a failed one is not left waiting for it (a leaked slot would hold it for
    LARGE_SEND_WAIT)."""
    from pyexchangeserver.ews.operations import createitem

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    original = createitem.commit_submission
    calls: list[int] = []

    def fail_the_first(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the commit failed (a test)")
        return original(*args, **kwargs)

    monkeypatch.setattr(createitem, "commit_submission", fail_the_first)
    with pytest.raises(EwsClientError) as caught:
        await _create(world, "SendOnly", _mime_content(_mime(photos=[("a.jpg", 40_000)])))
    assert caught.value.status == 500
    assert _outbound(world) == [], "nothing of the failed send was stored"

    began = time.monotonic()
    message = await _create(
        world,
        "SendOnly",
        _mime_content(_mime(from_=BOB, cc=None, photos=[("b.jpg", 40_000)])),
        user=BOB,
    )
    assert _code(message) == "NoError"
    assert time.monotonic() - began < 3.0, "it waited for a slot that was not given back"
    assert len(_outbound(world)) == 1


async def test_a_request_is_sized_by_all_its_messages_together(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Three messages of one request are prepared together and held together until the commit, so
    they come to what the request holds in memory: three of 50 KB, with 100 KB the size from which a
    message is large, are a request that takes a slot, though none of them is large alone. (A
    request of the size from which a message once ran alone took every slot; it takes one, like any
    other.) With both slots held by someone else it waits for one."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 100_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 2)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    children = "".join(
        f"<t:Message>{_mime_content(_mime(photos=[(f'p{n}.jpg', 38_000)], subject=f'm{n}'))}"
        "</t:Message>"
        for n in range(3)
    )
    held = [submission.LargeMessageSlot(), submission.LargeMessageSlot()]  # both, held elsewhere
    assert held[0].take(101_000) and held[1].take(101_001)
    try:
        request = asyncio.create_task(_create_all(world, "SendOnly", children))
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the request to wait for a slot: its three messages together are large",
        )
        assert not request.done()
        assert any("(all 2 are in use)" in r.getMessage() for r in caplog.records)
    finally:
        for slot in held:
            slot.release()
    assert [_code(m) for m in await request] == ["NoError"] * 3
    assert len(_outbound(world)) == 3


# --------------------------------------------------------------------------- #
# 5. The answers: one per child, in order, whichever were prepared
# --------------------------------------------------------------------------- #

BAD_BASE64 = "<t:Message><t:MimeContent>abcde</t:MimeContent></t:Message>"
NOT_A_MESSAGE = (
    f"<t:Message><t:MimeContent>{base64.b64encode(b'   ').decode()}</t:MimeContent></t:Message>"
)
CONTACT = "<t:Contact><t:GivenName>Pat</t:GivenName></t:Contact>"
BAD_IMPORTANCE = (
    "<t:Message><t:Subject>x</t:Subject><t:Importance>Urgent</t:Importance></t:Message>"
)
READ_ONLY_FIELD = "<t:Message><t:Subject>x</t:Subject><t:Size>12</t:Size></t:Message>"
CHANGED_TYPE = "<t:Message><t:ItemClass>IPM.Contact</t:ItemClass></t:Message>"


def _msg(mime: bytes, beside: str = "") -> str:
    return f"<t:Message>{_mime_content(mime)}{beside}</t:Message>"


async def test_a_mixed_batch_is_answered_one_message_per_child_in_order_for_a_save(
    world: World,
) -> None:
    """The prepared children are found by their position among ALL the children of m:Items: the
    ones that are not messages, and the ones refused, keep the answers they always had, and every
    message is stored as itself."""
    oversize = _mime(headers=(("X-Pad", "x" * 300_000),))
    children = [
        _msg(_mime(subject="first")),  # 0: stored
        BAD_BASE64,  # 1
        CONTACT,  # 2: a PIM item
        _msg(_mime(subject="second")),  # 3: stored
        NOT_A_MESSAGE,  # 4
        CHANGED_TYPE,  # 5
        BAD_IMPORTANCE,  # 6
        _msg(oversize),  # 7: over the header limit
        READ_ONLY_FIELD,  # 8
        _msg(_mime(subject="third")),  # 9: stored
    ]
    messages = await _create_all(world, "SaveOnly", "".join(children))
    assert [_code(m) for m in messages] == [
        "NoError",
        "ErrorMimeContentInvalidBase64String",
        "NoError",
        "NoError",
        "ErrorMimeContentInvalid",
        "ErrorObjectTypeChanged",
        "ErrorInvalidValueForProperty",
        "ErrorMessageSizeExceeded",
        "ErrorInvalidPropertySet",
        "NoError",
    ]
    assert [len(_item_ids(m)) for m in messages] == [1, 0, 1, 1, 0, 0, 0, 0, 0, 1]
    drafts = _items(world, ALICE, SpecialFolder.DRAFTS)
    assert [d["subject"] for d in drafts] == ["first", "second", "third"]
    contacts = _items(world, ALICE, SpecialFolder.CONTACTS)
    assert len(contacts) == 1


async def test_a_mixed_batch_is_answered_one_message_per_child_in_order_for_a_send(
    world: World,
) -> None:
    """The same for SendOnly: a forged From, a message with nobody to send to, a header word that
    decodes to a line break, each at its position; the good ones are sent in request order."""
    nobody = _mime(to=None, cc=None)
    forged = _mime(from_=MALLORY)
    children = [
        _msg(_mime(subject="one")),  # 0: sent
        _msg(forged),  # 1: ErrorSendAsDenied
        _msg(nobody),  # 2: ErrorInvalidRecipients
        CONTACT,  # 3
        _msg(_mime(subject="two"), _beside(to=(CAROL,), cc=(), bcc=(DAN,))),  # 4: sent
        _msg(_mime(subject="three"), _from_element(MALLORY)),  # 5: t:From beside, denied
        BAD_BASE64,  # 6
        _msg(_mime(subject="four", to=None, cc=None), _boxes("BccRecipients", DAN)),  # 7: sent
    ]
    messages = await _create_all(world, "SendOnly", "".join(children))
    assert [_code(m) for m in messages] == [
        "NoError",
        "ErrorSendAsDenied",
        "ErrorInvalidRecipients",
        "NoError",
        "NoError",
        "ErrorSendAsDenied",
        "ErrorMimeContentInvalidBase64String",
        "NoError",
    ]
    rows = _outbound(world)
    assert [_header(r.mime_blob, "Subject") for r in rows] == ["one", "two", "four"]
    assert [json.loads(r.envelope_to) for r in rows] == [[CAROL], [CAROL, DAN], [DAN]]
    assert len(_items(world, ALICE, SpecialFolder.CONTACTS)) == 1


async def test_a_response_object_between_two_messages_keeps_its_place(world: World) -> None:
    """A ReplyToItem is built and sent inside the write transaction as ever; the messages around it
    were prepared before it. The answers and the Sent copies come in the order of the request."""
    original = EmailMessage()
    original["From"] = f"Bob <{BOB}>"
    original["To"] = ALICE
    original["Subject"] = "Budget"
    original["Message-ID"] = "<budget@example.com>"
    original.set_content("numbers")
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, ALICE)
        item_id = encode_item_id(mailbox.id, deliver(session, mailbox, original.as_bytes()).mid)
    reply = f'<t:ReplyToItem><t:ReferenceItemId Id="{item_id}"/></t:ReplyToItem>'

    messages = await _create_all(
        world,
        "SendAndSaveCopy",
        _msg(_mime(subject="first")) + reply + _msg(_mime(subject="second")),
    )

    assert [_code(m) for m in messages] == ["NoError"] * 3
    sent = _items(world, ALICE, SpecialFolder.SENT)
    assert [i["subject"] for i in sent] == ["first", "RE: Budget", "second"]
    # What the outbound rows' Subjects said of the three messages, the Sent copies (the wire
    # messages) say too, in the order of the request. The reply is a row as well: it went to Bob,
    # here, so none is queued, and its row is the record of the send with no copy of the message,
    # which Bob's Inbox and the Sent copy hold.
    assert [_header(i["mime"], "Subject") for i in sent] == ["first", "RE: Budget", "second"]
    rows = _outbound(world)
    assert [_header(r.mime_blob, "Subject") if r.mime_blob else None for r in rows] == [
        "first",
        None,
        "second",
    ]
    assert (rows[1].envelope_to, rows[1].mime_blob) == ("[]", b"")


async def test_an_error_answers_a_message_whose_preparation_raised_nothing_is_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message the server cannot read at all (here: the reading is made to fail) is a 500, as it
    always was, and the request's other messages are not stored either: one transaction."""
    from pyexchangeserver.ews.operations import createitem

    original = createitem.prepare_delivery
    calls: list[int] = []

    def fail_the_second(raw: bytes, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("the reading failed (injected by the test)")
        return original(raw, **kwargs)

    monkeypatch.setattr(createitem, "prepare_delivery", fail_the_second)
    children = _msg(_mime(subject="a")) + _msg(_mime(subject="b"))
    with pytest.raises(EwsClientError) as caught:
        await _create_all(world, "SaveOnly", children)
    assert caught.value.status == 500
    assert _count_items(world) == 0, "nothing of the failed request was stored"


async def test_a_t_from_the_caller_may_not_assert_is_refused_for_a_structured_save_too(
    world: World,
) -> None:
    """The structured compose path asks the identity gate for its From even when the message is only
    saved (a draft): ErrorSendAsDenied, as it always did."""
    message = await _create(world, "SaveOnly", _structured(from_=MALLORY))
    assert _code(message) == "ErrorSendAsDenied"
    assert _count_items(world) == 0


# --------------------------------------------------------------------------- #
# 6. Who a message is from: the callers, through the wire
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Case:
    user: str
    impersonate: str | None
    from_: str | None
    answer: str
    sent_from: str | None  # the From header of the wire message
    sender: str | None  # its Sender header
    envelope_from: str | None
    copy_in: str | None  # whose Sent Items hold the copy


CASES = {
    "own address": Case(ALICE, None, ALICE, "NoError", ALICE, None, ALICE, ALICE),
    "own alias": Case(ALICE, None, ALICE_ALIAS, "NoError", ALICE_ALIAS, None, ALICE_ALIAS, ALICE),
    "no From": Case(ALICE, None, None, "NoError", ALICE, None, ALICE, ALICE),
    "another account": Case(ALICE, None, MALLORY, "ErrorSendAsDenied", None, None, None, None),
    "on behalf of the boss": Case(ASST, None, BOSS, "NoError", BOSS, ASST, ASST, BOSS),
    "impersonating the boss": Case(ASST, BOSS, BOSS, "NoError", BOSS, None, BOSS, BOSS),
    "impersonating, another From": Case(ASST, BOSS, MALLORY, "NoError", BOSS, None, BOSS, BOSS),
}


@pytest.mark.parametrize("structured", [False, True], ids=["MimeContent", "structured"])
@pytest.mark.parametrize("case", CASES)
async def test_a_message_is_sent_from_who_the_gate_says(
    world: World, case: str, structured: bool
) -> None:
    want = CASES[case]
    if structured:
        inner = _structured(from_=want.from_, cc=(), bcc=())
    else:
        inner = _mime_content(
            _mime(from_=want.from_, cc=None, subject="Who")
            if want.from_
            else _mime(from_=None, cc=None)
        )
    header_xml = _impersonating(want.impersonate) if want.impersonate else ""

    message = await _create(world, "SendAndSaveCopy", inner, user=want.user, header_xml=header_xml)

    assert _code(message) == want.answer
    if want.sent_from is None:
        assert _outbound(world) == []
        return
    (row,) = _outbound(world)
    assert row.envelope_from == want.envelope_from
    assert want.sent_from in _header(row.mime_blob, "From")
    if want.sender is None:
        assert not has_header(parse_bytes(header_section(row.mime_blob), SMTP_POLICY), "Sender")
    else:
        assert header_addresses(
            parse_bytes(header_section(row.mime_blob), SMTP_POLICY), "Sender"
        ) == [want.sender]
    assert want.copy_in is not None
    (copy,) = _items(world, want.copy_in, SpecialFolder.SENT)
    assert want.sent_from in _header(copy["mime"], "From")


# --------------------------------------------------------------------------- #
# 7. The steps on their own: the facts are plain data, the work needs no database
# --------------------------------------------------------------------------- #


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


def _request(body_xml: str) -> tuple[RequestHeader, Element]:
    from pyexchangeserver.ews.soap import parse_envelope

    return parse_envelope(build_request_envelope(body_xml).encode("utf-8"))


def _read_facts(world: World, body_xml: str, *, user: str = ALICE) -> Any:
    from pyexchangeserver.ews.operations import createitem
    from pyexchangeserver.ews.operations.base import EwsReadContext

    header, request = _request(body_xml)
    with world.read_factory() as session:
        principal = _user(session, user)
        access = build_access_context(session, principal, _mailbox(session, user), header)
        rc = EwsReadContext(session, principal, access, request, header, None)
        facts = createitem._read_step(rc)
        assert not session.new and not session.dirty and not session.deleted
    return facts


def _create_body(disposition: str, children: str, saved: str = "") -> str:
    return (
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}'
        f"<m:Items>{children}</m:Items></m:CreateItem>"
    )


@pytest.mark.parametrize("structured", [False, True], ids=["MimeContent", "structured"])
async def test_the_compute_step_needs_no_database(world: World, structured: bool) -> None:
    """The facts are plain data: with the read-only session closed, the work is done with no session
    and no connection to be had, and what comes out is the message ready to be stored."""
    from pyexchangeserver.ews.operations import createitem

    photo = random.Random(3).randbytes(30_000)
    if structured:
        children = f"<t:Message>{_structured(photo)}</t:Message>"
    else:
        children = _msg(_mime(photos=[("a.jpg", 30_000)]), _beside())
    facts = _read_facts(world, _create_body("SendAndSaveCopy", children))
    assert isinstance(facts, createitem._Facts)
    assert [item.position for item in facts.items] == [0]
    assert facts.items[0].local, "Bob is a local recipient: the wire copy is read in advance"

    with no_database(), ExitStack() as held:
        prepared = createitem._compute(facts, held)

    message = prepared.items[0]
    assert message.refusal is None and message.submission is not None
    assert message.submission.sender == ALICE
    assert message.submission.envelope_recipients == (CAROL, BOB, DAN)
    assert message.submission.wire_reading is not None
    assert message.reading is not None
    assert (message.attachments is None) == (not structured)


async def test_a_handler_called_with_nothing_prepared_prepares_each_message_itself(
    world: World,
) -> None:
    """The handler called as a test calls it (no transport, so nothing prepared) reads, computes and
    stores each message itself, in the caller's transaction, when its turn comes: the same path,
    with the same answers and rows. (This is also what the transport leaves to it for a request
    its read step does not prepare.)"""
    from pyexchangeserver.ews.operations import EwsContext, createitem

    children = (
        _msg(_mime(subject="one"))
        + BAD_BASE64
        + f"<t:Message>{_structured(subject='two', bcc=())}</t:Message>"
    )
    header, request = _request(_create_body("SendAndSaveCopy", children))
    with session_scope(world.factory) as session:
        user = _user(session, ALICE)
        access = build_access_context(session, user, _mailbox(session, ALICE), header)
        ctx = EwsContext(
            session=session,
            user=user,
            mailbox=access.effective_mailbox,
            access=access,
            request=request,
            header=header,
        )
        assert ctx.prepared is None
        answer = createitem.handle_create_item(ctx)

    wrapped = fromstring(f'<r xmlns:m="{NS_M}" xmlns:t="{NS_T}">{answer}</r>')
    codes = [_code(m) for m in wrapped.iter(f"{{{NS_M}}}CreateItemResponseMessage")]
    assert codes == ["NoError", "ErrorMimeContentInvalidBase64String", "NoError"]
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world)] == ["one", "two"]
    assert [i["subject"] for i in _items(world, ALICE, SpecialFolder.SENT)] == ["one", "two"]
    assert [i["subject"] for i in _items(world, BOB, SpecialFolder.INBOX)] == ["one", "two"]


async def test_a_guess_that_fails_does_not_fail_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether a recipient is local is only a guess, made from the header block in the read step. A
    header block that cannot be read there fails nothing: the message is read in advance, as for
    any other doubt, and the compute step reads the message as it always did. (Here only the guess
    is made to fail.)"""
    from pyexchangeserver.ews.operations import createitem

    original = createitem._header_recipients

    def fails_on_the_header_block(raw: bytes) -> list[str]:
        if len(raw) < 5_000:  # the head the read step looks at; the compute step reads it whole
            raise RuntimeError("the header block cannot be read (injected by the test)")
        return original(raw)

    monkeypatch.setattr(createitem, "_header_recipients", fails_on_the_header_block)
    mime = _mime(photos=[("a.jpg", 50_000)])
    facts = _read_facts(world, _create_body("SendOnly", _msg(mime)))
    assert facts.items[0].local, "when in doubt, the wire copy is read in advance"
    message = await _create(world, "SendOnly", _mime_content(mime))
    assert _code(message) == "NoError"
    assert len(_outbound(world)) == 1


async def test_the_read_step_leaves_to_the_handler_what_it_answers_itself(world: World) -> None:
    """A request the write phase answers by itself has nothing prepared: an invalid disposition or
    invitation value, a saved folder that does not resolve, and one with no message in it."""
    nothing = [
        _create_body("Frobnicate", _msg(_mime())),
        _create_body("SaveOnly", _msg(_mime()), "<m:SavedItemFolderId/>"),
        _create_body("SaveOnly", _msg(_mime()), _saved_in("conversationhistory")),
        _create_body("SaveOnly", CONTACT),
        _create_body("SaveOnly", ""),
    ]
    for body in nothing:
        assert _read_facts(world, body) is None, body
    invitations = _create_body("SaveOnly", _msg(_mime())).replace(
        "<m:CreateItem ", '<m:CreateItem SendMeetingInvitations="Bogus" '
    )
    assert _read_facts(world, invitations) is None


async def test_the_read_step_keeps_the_messages_by_position_and_nothing_else(
    world: World,
) -> None:
    from pyexchangeserver.ews.operations import createitem

    children = CONTACT + _msg(_mime(subject="a")) + BAD_IMPORTANCE + _msg(_mime(subject="b"))
    facts = _read_facts(world, _create_body("SaveOnly", children))
    assert isinstance(facts, createitem._Facts)
    assert [item.position for item in facts.items] == [1, 3]
    assert facts.disposition == "SaveOnly" and facts.saved_folder_id is None
    assert [item.local for item in facts.items] == [False, False], "a save needs no wire copy"


async def test_the_read_step_names_the_saved_folder_by_its_id(world: World) -> None:
    from pyexchangeserver.ews.operations import createitem

    facts = _read_facts(world, _create_body("SaveOnly", _msg(_mime()), _saved_in("sentitems")))
    assert isinstance(facts, createitem._Facts)
    with session_scope(world.factory) as session:
        sent = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.SENT)
        assert sent is not None
        assert facts.saved_folder_id == sent.id


async def test_the_send_identity_is_plain_data_that_changes_with_the_aliases(
    world: World,
) -> None:
    from pyexchangeserver.ews.access import EwsSendIdentity, read_send_identity

    header = RequestHeader()
    with world.factory() as session:
        alice = _user(session, ALICE)
        access = build_access_context(session, alice, _mailbox(session, ALICE), header)
        first = read_send_identity(access)
        assert isinstance(first, EwsSendIdentity) and not first.impersonating
        assert read_send_identity(access) == first
        add_alias(session, alice, "new@alias.test")
        session.flush()
        assert read_send_identity(access) != first
        remove_alias(session, "new@alias.test")
        session.flush()
        assert read_send_identity(access) == first
        asst = _user(session, ASST)
        impersonated = build_access_context(
            session, asst, _mailbox(session, ASST), RequestHeader(impersonated_address=BOSS)
        )
        acting = read_send_identity(impersonated)
        assert acting.impersonating and acting.owner.primary_address == BOSS
        assert acting != read_send_identity(
            build_access_context(session, asst, _mailbox(session, ASST), header)
        )
        session.rollback()


# --------------------------------------------------------------------------- #
# 8. The identity gate as a decision: the same answers as before
# --------------------------------------------------------------------------- #

FRANK = "frank@example.com"
STRANGER = "stranger@elsewhere.example"
#: A header that the reader cannot vouch for (long, junk after the address): it reads as nobody.
PADDING = " " * 600


def _gate_world(session: Session) -> dict[str, User]:
    """Alice (an alias; Dave lets her send on his behalf), Dave (an alias), Frank (a delegate record
    for Alice that is no send grant), Gina (an alias that is Bob's primary address), Bob (an alias
    stored in mixed case), Asst (may impersonate Boss and send on his behalf), Eve (may impersonate
    Frank only)."""
    users = {
        name: create_user(session, address, PASSWORD, display_name=name)
        for name, address in {
            "alice": ALICE,
            "bob": BOB,
            "dave": "dave@example.com",
            "frank": FRANK,
            "gina": "gina@example.com",
            "boss": BOSS,
            "asst": ASST,
            "eve": "eve@example.com",
        }.items()
    }
    session.flush()
    session.add_all(
        [
            UserAddress(user_id=users["alice"].id, address=ALICE_ALIAS),
            UserAddress(user_id=users["dave"].id, address="d@dave.test"),
            UserAddress(user_id=users["bob"].id, address="Robert@Example.COM"),
            UserAddress(user_id=users["gina"].id, address=BOB),  # shadowed by Bob's primary address
        ]
    )
    session.flush()
    for grantor, grantee, kwargs in [
        ("dave", "alice", {"can_send_on_behalf": True}),
        ("frank", "alice", {"can_send_on_behalf": False}),
        ("alice", "dave", {"can_send_on_behalf": True}),
        ("boss", "asst", {"can_impersonate": True, "can_send_on_behalf": True}),
        ("frank", "eve", {"can_impersonate": True, "can_send_on_behalf": False}),
    ]:
        mailbox = users[grantor].mailbox
        assert mailbox is not None
        set_delegate(session, mailbox, users[grantee], **kwargs)
    return users


#: (caller, address impersonated or None): the contexts the grid is run for.
CALLERS: list[tuple[str, str | None]] = [
    ("alice", None),
    ("dave", None),
    ("gina", None),
    ("bob", None),
    ("asst", None),
    ("asst", BOSS),
    ("eve", FRANK),
]

FROMS: list[str | None] = [
    ALICE,
    f"Alice Example <{ALICE}>",
    "ALICE@Example.COM",
    ALICE_ALIAS,
    "A@ALIAS.TEST",
    f"Alice As Alias <{ALICE_ALIAS}>",
    "dave@example.com",
    "Dave <DAVE@example.com>",
    "d@dave.test",
    FRANK,
    BOB,
    "robert@example.com",
    BOSS,
    f"The Boss <{BOSS}>",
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
    "dave@example.com",
    BOSS,
    ASST,
    BOB,
    f"{ALICE}, {BOB}",
    f"<{ALICE}>junk.test{PADDING}",
    "",
]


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


def _old_enforce_send_identity(access: AccessContext, raw: bytes) -> bytes:
    """``ews.sendmime.enforce_send_identity`` as it was before this change, copied: the
    reference the split gate is held to."""
    from pyexchangeserver.content.headerguard import UNREADABLE_ADDRESS

    raw = defang_headers(raw)
    message = parse_bytes(raw, SMTP_POLICY)
    from_addresses = header_addresses(message, "From")
    unreadable_from = UNREADABLE_ADDRESS in from_addresses
    readable_from = [address for address in from_addresses if address != UNREADABLE_ADDRESS]
    if len(readable_from) > 1 or (readable_from and unreadable_from):
        raise SendIdentityError(", ".join(readable_from))
    requested_from = readable_from[0] if readable_from else None
    from_address, sender_address = access.send_identity(requested_from)

    existing_from = requested_from
    existing_sender = header_addresses(message, "Sender")
    from_unchanged = (
        existing_from is not None
        and not unreadable_from
        and existing_from.casefold() == from_address.casefold()
    )
    if sender_address is None:
        sender_unchanged = not has_header(message, "Sender")
    else:
        sender_unchanged = (
            len(existing_sender) == 1 and existing_sender[0].casefold() == sender_address.casefold()
        )
    if from_unchanged and sender_unchanged:
        return raw
    if not from_unchanged:
        del message["From"]
        message["From"] = from_address
    if not sender_unchanged:
        del message["Sender"]
        if sender_address is not None:
            message["Sender"] = sender_address
    return message.as_bytes()


def _outcome(call: Callable[..., Any], *args: Any) -> tuple[str, Any]:
    try:
        return "ok", call(*args)
    except SendIdentityError as exc:
        return "denied", str(exc)


def _access_for(
    session: Session, users: dict[str, User], caller: str, impersonate: str | None
) -> AccessContext:
    user = users[caller]
    assert user.mailbox is not None
    return build_access_context(
        session, user, user.mailbox, RequestHeader(impersonated_address=impersonate)
    )


def test_the_gate_decides_as_enforce_send_identity_did_over_a_grid(session: Session) -> None:
    """Every From and Sender above, for seven contexts (a caller, or a caller impersonating
    somebody), byte for byte and refusal for refusal: the function as it was against the split gate
    (``enforce_send_identity`` now, and ``gate_send_identity`` from an identity read once), and the
    envelope sender of the gated bytes against ``resolve_envelope_sender``."""
    from pyexchangeserver.ews.access import read_send_identity
    from pyexchangeserver.ews.sendmime import (
        enforce_send_identity,
        envelope_sender,
        gate_send_identity,
    )

    users = _gate_world(session)
    compared = 0
    counts = {"unchanged": 0, "rewritten": 0, "denied": 0, "sender_forced": 0}
    for caller, impersonate in CALLERS:
        access = _access_for(session, users, caller, impersonate)
        identity = read_send_identity(access)
        for from_, sender, extra in itertools.product(FROMS, SENDERS, (False, True)):
            if extra and (from_ is None or sender is not None):
                continue  # (a second From field, on top of the first, with no Sender to confuse)
            raw = _gate_message(from_, sender, extra)
            where = f"{caller}/{impersonate}, From {str(from_)[:40]!r}, Sender {str(sender)[:40]!r}"
            expected = _outcome(_old_enforce_send_identity, access, raw)

            assert _outcome(enforce_send_identity, access, raw) == expected, where
            assert _outcome(gate_send_identity, identity, raw) == expected, where
            compared += 1
            if expected[0] == "denied":
                counts["denied"] += 1
                continue
            gated = expected[1]
            counts["unchanged"] += gated == defang_headers(raw)
            counts["rewritten"] += gated != defang_headers(raw)
            counts["sender_forced"] += has_header(
                parse_bytes(header_section(gated), SMTP_POLICY), "Sender"
            )
            sender_now = submission.resolve_envelope_sender(
                session, access.effective_mailbox, gated
            )
            assert envelope_sender(identity, gated) == sender_now, where
    shown = f"{compared=} {counts=}"
    assert compared > 900 and all(count > 20 for count in counts.values()), shown
    print(shown)


REQUESTED: list[str | None] = [
    None,
    "",
    ALICE,
    "ALICE@Example.COM",
    ALICE_ALIAS,
    f"Alice Example <{ALICE}>",
    '"Alice, A" <a@alias.test>',
    "dave@example.com",
    "D@DAVE.TEST",
    FRANK,
    BOB,
    "robert@example.com",
    BOSS,
    STRANGER,
    f"{ALICE}, {BOB}",
    f"Team: {ALICE};",
    "a@example.net\r\nBcc: x@evil.example",
    "alice@example.com\x00",
    "=?utf-8?q?alice=40example=2Ecom?= <ceo@bank.com>",
]


def test_the_identity_decides_as_access_send_identity_does(session: Session) -> None:
    """``EwsSendIdentity.send_identity`` is ``AccessContext.send_identity`` with the look-ups done:
    the same (From, Sender) for every address a client may ask for, and the same refusals."""
    from pyexchangeserver.ews.access import read_send_identity

    users = _gate_world(session)
    for caller, impersonate in CALLERS:
        access = _access_for(session, users, caller, impersonate)
        identity = read_send_identity(access)
        for requested in REQUESTED:
            where = f"{caller}/{impersonate}, {requested!r}"
            assert _outcome(identity.send_identity, requested) == _outcome(
                access.send_identity, requested
            ), where


def _old_stamp_date_and_message_id(session: Session, mailbox: Mailbox, raw_mime: bytes) -> bytes:
    """``smtp.submission.stamp_date_and_message_id`` as it was before this change, copied (with
    ``_stamp_missing_headers``, which was later replaced, written out in it).

    One difference, made since (a Date or a Message-ID with
    nothing in it "is treated as absent and stamped as an absent one is"): a field of that name
    that has nothing in it is deleted before the stamp is set. The function before raised
    ``ValueError`` ("There may be at most 1 Date headers"), a 500 at every door."""
    sender = submission.resolve_envelope_sender(session, mailbox, raw_mime)
    message = parse_bytes(raw_mime, SMTP_POLICY)
    stamped = False
    if not message["date"]:
        del message["Date"]  # (a Date with nothing in it is no Date)
        message["Date"] = submission.format_datetime(datetime.now(UTC))
        stamped = True
    if not message["message-id"]:
        del message["Message-ID"]
        message["Message-ID"] = submission.make_msgid(domain=submission._sender_domain(sender))
        stamped = True
    if not stamped:
        return raw_mime
    return message.as_bytes()


def _stamped(call: Callable[..., bytes], *args: Any) -> tuple[str, Any]:
    try:
        return "ok", call(*args)
    except ValueError as exc:  # (a field that cannot be written is the same answer in both)
        return "error", str(exc)


def test_the_stamp_without_a_session_stamps_as_stamp_date_and_message_id_did(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the clock and the Message-ID made fixed, the bytes are the same as the function made
    before the change, for a message with neither header, either of them or both, LF and CRLF, and a
    Bcc (which a stamp leaves alone), and a Date or a Message-ID with nothing in it (which is no
    field: the stamp replaces it, where the function as it was raised);
    and the answer is the same where it is an error."""
    users = _gate_world(session)
    mailbox = users["alice"].mailbox
    assert mailbox is not None
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None, **_kw: f"<fixed@{domain}>")
    monkeypatch.setattr(
        submission, "format_datetime", lambda _moment: "Mon, 26 Oct 2026 10:00:00 +0000"
    )
    date, mid = "Date: Mon, 01 Jan 2026 00:00:00 +0000", "Message-ID: <had@example.com>"
    shapes = [
        [],
        [date],
        [mid],
        [date, mid],
        ["Bcc: x@y.example"],
        ["Bcc: x@y.example", date, mid],
        ["Date:"],  # present but empty: stamped as absent, and replaced
        ["Message-ID:"],
    ]
    for lines, eol in itertools.product(shapes, ("\r\n", "\n")):
        raw = eol.join(
            [f"From: {ALICE}", "To: z@z.test", "Subject: s", *lines, "", "body", ""]
        ).encode()
        sender = submission.resolve_envelope_sender(session, mailbox, raw)
        expected = _stamped(_old_stamp_date_and_message_id, session, mailbox, raw)
        assert _stamped(submission.stamp_for_sender, raw, sender) == expected, (lines, eol)
        assert _stamped(submission.stamp_date_and_message_id, session, mailbox, raw) == expected
        if date in lines and mid in lines:
            assert expected[1] is raw
            assert submission.stamp_for_sender(raw, sender) is raw, "nothing to stamp"


def test_the_stamp_reads_and_changes_a_header_block_and_parses_nothing() -> None:
    """The stamp parsed a message whole, and wrote it, only to add a header to it; now
    it adds the header to the header block (the body keeps its bytes)."""
    big = _mime(photos=[("IMG_0001.jpg", PHOTO)], stamped=True)
    with lock_probe() as probe:
        assert submission.stamp_for_sender(big, ALICE) is big
    probe.assert_whole_parses(0)
    assert probe.serializations() == []

    unstamped = _mime(photos=[("IMG_0001.jpg", PHOTO)])
    with lock_probe() as probe:
        out = submission.stamp_for_sender(unstamped, ALICE)
    probe.assert_whole_parses(0)
    assert probe.serializations() == []
    assert _header(out, "Message-ID").endswith("@example.com>")


def test_a_message_that_passes_the_gate_is_not_parsed_whole(session: Session) -> None:
    """The gate read the whole message to learn two headers; a megabyte of photos was decoded for
    them. Now the header block is read, and a header that has to change is changed on the header
    block: the message is never parsed whole, nor written from a tree."""
    from pyexchangeserver.ews.access import read_send_identity
    from pyexchangeserver.ews.sendmime import gate_send_identity

    users = _gate_world(session)
    identity = read_send_identity(_access_for(session, users, "alice", None))
    big = _mime(photos=[("IMG_0001.jpg", PHOTO)], stamped=True)
    with lock_probe() as probe, no_database():
        assert gate_send_identity(identity, big) == big
    probe.assert_whole_parses(0)
    assert probe.decodes() == [] and probe.serializations() == []

    stranger = _mime(photos=[("IMG_0001.jpg", PHOTO)], from_=STRANGER, stamped=True)
    with lock_probe() as probe, no_database(), pytest.raises(SendIdentityError):
        gate_send_identity(identity, stranger)
    probe.assert_whole_parses(0)  # (refused: nothing to write)

    asst = read_send_identity(_access_for(session, users, "asst", BOSS))
    with lock_probe() as probe, no_database():
        out = gate_send_identity(asst, big)  # impersonating: Alice's From becomes the Boss's
    probe.assert_whole_parses(0)
    assert probe.serializations() == []
    assert BOSS in _header(out, "From")


# --------------------------------------------------------------------------- #
# 9. Raw 8-bit headers: the header block is read as the whole message reads it
# --------------------------------------------------------------------------- #
#
# A header block that holds raw 8-bit bytes which are not valid UTF-8 (a legacy Shift-JIS or GB2312
# mailer) is decoded with the charset of the message's first text entity -- and in a multipart
# message that entity is in the body, outside the block. Read from the block alone, the same bytes
# are decoded as GB18030 or Windows-1252 and the addresses that come out can differ: Shift-JIS
# "表" is the bytes 95 5C, and read as Windows-1252 its second byte is a backslash that escapes the
# quote ending the name, so two recipients become one piece of junk. These addresses make the
# envelope, the Bcc rows of a Sent copy and the decision whether a MIME has a From.


def _sj(text: str) -> bytes:
    return text.encode("shift_jis")


#: Three single-byte half-width katakana: an odd number of high bytes, which GB18030 refuses, so a
#: block that holds them (and is no UTF-8) falls through to Windows-1252 when read without the
#: charset of the body.
_KANA = _sj("\uff71\uff72\uff73")


def _sj_list(n: int) -> bytes:
    """Three recipients with raw Shift-JIS names: the first ends in katakana, the second in
    表 (95 5C: a backslash when read as Windows-1252), the third is a plain name."""
    return b'"%b" <c%d@example.jp>, "%b" <a%d@example.jp>, "%b" <b%d@example.jp>' % (
        _KANA,
        n,
        _sj("\u8868"),
        n,
        _sj("\u9234\u6728"),
        n,
    )


@dataclass(frozen=True)
class Legacy:
    """A message whose header lines are raw bytes, with a text part that declares ``charset``.
    ``differs``: the header block read alone gives other names or addresses than the whole."""

    charset: str
    text: str
    headers: tuple[tuple[str, bytes], ...]
    multipart: bool = True
    differs: bool = False

    def build(self, *, photo: int = 50, from_: bytes | None = None) -> bytes:
        base = EmailMessage(policy=policy.default.clone(linesep="\r\n"))
        base.set_content(self.text, charset=self.charset)
        if self.multipart:
            base.add_attachment(
                random.Random(9).randbytes(photo),
                maintype="application",
                subtype="octet-stream",
                filename="a.bin",
            )
        headers = [
            (name, from_ if name == "From" and from_ is not None else v) for name, v in self.headers
        ]
        lines = b"".join(name.encode("ascii") + b": " + value + b"\r\n" for name, value in headers)
        return lines + base.as_bytes()


LEGACY = {
    "shift_jis, names ending in a backslash byte": Legacy(
        "shift_jis",
        "\u3053\u3093\u306b\u3061\u306f\n",
        (
            ("From", b'"' + _KANA + _sj("\u8868") + b'" <sender@example.jp>'),
            ("To", _sj_list(1)),
            ("Cc", _sj_list(2)),
            ("Bcc", _sj_list(3)),
            ("Reply-To", b"" + _sj("\u7530\u4e2d") + b" <reply@example.jp>"),
            ("Subject", b"re: " + _sj("\u4f1a\u8b70")),
        ),
        differs=True,
    ),
    "shift_jis, plain names": Legacy(
        "shift_jis",
        "\u3053\u3093\u306b\u3061\u306f\n",
        (
            ("From", _sj("\u7530\u4e2d") + b" <sender@example.jp>"),
            (
                "To",
                _sj("\u7530\u4e2d")
                + b" <a1@example.jp>, "
                + _sj("\u9234\u6728")
                + b" <b1@example.jp>",
            ),
            ("Cc", _sj("\u5c71\u7530") + b" <a2@example.jp>"),
            ("Bcc", _sj("\u4f50\u85e4") + b" <a3@example.jp>"),
        ),
        differs=True,
    ),
    "shift_jis, only the Bcc is raw": Legacy(
        "shift_jis",
        "\u3053\u3093\u306b\u3061\u306f\n",
        (
            ("From", b"Alice <alice@example.com>"),
            ("To", b"t1@example.org"),
            ("Date", b"Mon, 26 Oct 2026 10:00:00 +0000"),
            ("Message-ID", b"<legacy-bcc@example.com>"),
            ("Bcc", _sj_list(3)),
        ),
        differs=True,
    ),
    "gb2312": Legacy(
        "gb2312",
        "\u4f60\u597d\n",
        (
            ("From", "\u5f20\u4e09".encode("gb2312") + b" <sender@example.cn>"),
            (
                "To",
                "\u5f20\u4e09".encode("gb2312")
                + b" <z1@example.cn>, "
                + "\u674e\u56db".encode("gb2312")
                + b" <l1@example.cn>",
            ),
            ("Cc", "\u738b\u4e94".encode("gb2312") + b" <w2@example.cn>"),
            ("Bcc", "\u8d75\u516d".encode("gb2312") + b" <z3@example.cn>"),
        ),
    ),
    "raw utf-8": Legacy(
        "utf-8",
        "gr\u00fc\u00dfe\n",
        (
            ("From", "J\u00f6rg M\u00fcller <sender@example.de>".encode()),
            ("To", "J\u00f6rg M\u00fcller <j1@example.de>, \u674e\u56db <l1@example.cn>".encode()),
            ("Cc", "\u0141ukasz <l2@example.pl>".encode()),
            ("Bcc", "\u00c5se <a3@example.se>".encode()),
        ),
    ),
    "raw utf-8 beside a text part that says shift_jis": Legacy(
        "shift_jis",
        "\u3053\u3093\u306b\u3061\u306f\n",
        (
            ("From", "J\u00f6rg M\u00fcller <sender@example.de>".encode()),
            ("To", "J\u00f6rg M\u00fcller <j1@example.de>".encode()),
            ("Bcc", "\u00c5se <a3@example.se>".encode()),
        ),
    ),
    "ascii": Legacy(
        "utf-8",
        "plain\n",
        (
            ("From", b"Alice <sender@example.com>"),
            ("To", b"a1@example.com, B <b1@example.com>"),
            ("Cc", b"c2@example.com"),
            ("Bcc", b"d3@example.com"),
        ),
    ),
    "shift_jis, one part": Legacy(
        "shift_jis",
        "\u3053\u3093\u306b\u3061\u306f\n",
        (
            ("From", _sj("\u7530\u4e2d") + b" <sender@example.jp>"),
            ("To", _sj_list(1)),
            ("Bcc", _sj_list(3)),
        ),
        multipart=False,
    ),
}


def _fields(parsed: ParsedMessage) -> dict[str, Any]:
    """What a reading of the headers says: the names and addresses of every address field."""

    def pair(person: Any) -> tuple[str, str] | None:
        return (person.name, person.address) if person is not None else None

    return {
        "subject": parsed.subject,
        "sender": pair(parsed.sender),
        "actual_sender": pair(parsed.actual_sender),
        "to": [pair(a) for a in parsed.to],
        "cc": [pair(a) for a in parsed.cc],
        "bcc": [pair(a) for a in parsed.bcc],
        "reply_to": [pair(a) for a in parsed.reply_to],
    }


def _whole_header_recipients(raw: bytes) -> list[str]:
    """The To / Cc / Bcc addresses of the message as ``_header_recipients`` read them when it parsed
    the whole message."""
    parsed = parse_message(raw)
    return [
        a.address
        for a in (parsed.to + parsed.cc + parsed.bcc)
        if a.address and not HEADER_BREAKS.search(a.address)
    ]


def _whole_blind_rows(raw: bytes) -> list[tuple[str, str]]:
    """The Bcc rows of the message as the whole message names them (one row per mailbox, an address
    that could not travel in one SMTP command left out)."""
    seen: set[str] = set()
    rows: list[tuple[str, str]] = []
    for person in parse_message(raw).bcc:
        key = person.address.casefold()
        if key in seen or unsafe_envelope_address(person.address):
            continue
        seen.add(key)
        rows.append((person.address, person.name))
    return rows


@pytest.mark.parametrize("case", LEGACY)
def test_the_header_block_helper_reads_the_headers_as_the_whole_message_does(case: str) -> None:
    """Every field of the headers, for a message in Shift-JIS, GB2312, raw UTF-8 or ASCII: the same
    as ``parse_message`` of the whole. The Shift-JIS cases are the reason for the helper: read from
    the header block alone (``parse_message(header_section(raw))``) they give other names, and a
    list of recipients that is one piece of junk where the whole message names three."""
    from pyexchangeserver.content.mime import parse_header_block

    legacy = LEGACY[case]
    raw = legacy.build()
    whole = _fields(parse_message(raw))
    assert _fields(parse_header_block(raw)) == whole
    block_alone = _fields(parse_message(header_section(raw)))
    assert (block_alone != whole) == legacy.differs, "the header block alone reads it differently"
    if case.startswith("shift_jis, names ending"):
        assert len(whole["to"]) == 3 and len(block_alone["to"]) == 2
        assert ("", "c1@example.jp") not in block_alone["to"]  # (the junk is not even an address)


@pytest.mark.parametrize("case", LEGACY)
def test_the_envelope_and_the_blind_rows_are_those_of_the_whole_message(case: str) -> None:
    """The header addresses an envelope is made of (``_header_recipients``) and the Bcc rows of a
    Sent copy (``_blind_rows``, and so ``prepare_submission``) are what the whole message names."""
    from pyexchangeserver.ews.operations import createitem

    raw = LEGACY[case].build()
    assert createitem._header_recipients(raw) == _whole_header_recipients(raw)
    assert submission._blind_rows(raw) == _whole_blind_rows(raw)


def test_the_blind_rows_of_a_submission_are_those_of_the_whole_message() -> None:
    """``prepare_submission`` (EAS, SMTP, the web) keeps the Bcc people of the client's message on
    its Sent copy as rows: the three the whole message names, not a name and a piece of junk."""
    raw = LEGACY["shift_jis, only the Bcc is raw"].build()
    prepared = submission.prepare_submission(raw, sender=ALICE, read_wire_copy=False)
    assert [address for address, _name in prepared.blind] == [
        "c3@example.jp",
        "a3@example.jp",
        "b3@example.jp",
    ]
    assert list(prepared.blind) == _whole_blind_rows(raw)
    assert not _has(prepared.wire_mime, "Bcc"), "blind means blind"


@pytest.mark.parametrize(
    "case", ["ascii", "raw utf-8", "shift_jis, names ending in a backslash byte"]
)
def test_only_a_block_that_is_neither_ascii_nor_utf8_costs_a_whole_parse(case: str) -> None:
    """Read from the header block when it is ASCII or valid UTF-8 (``_readable_headers`` tries
    UTF-8 first, so no charset of the body plays a part): a megabyte message is not parsed whole
    for its recipients. Any other block is read with the whole message, as ``parse_message`` does.
    """
    from pyexchangeserver.content.mime import parse_header_block
    from pyexchangeserver.ews.operations import createitem

    raw = LEGACY[case].build(photo=PHOTO)
    assert len(raw) > 1024 * 1024
    with lock_probe() as probe:
        parse_header_block(raw)
        createitem._header_recipients(raw)
        submission._blind_rows(raw)
    if case.startswith("shift_jis"):
        assert len(probe.whole_parses()) == 3, "one whole parse per reading: the rare, legacy case"
    else:
        probe.assert_whole_parses(0)
        assert probe.decodes() == []


async def test_a_shift_jis_header_block_is_sent_to_who_the_message_names(world: World) -> None:
    """A MIME whose Bcc is raw Shift-JIS ending in a name that reads as a backslash, with the
    recipient elements beside it (Mail 844's shape, which makes the envelope the union of the two):
    the envelope holds the addresses the message names (the three blind ones among them) and the
    element's, not the piece of junk the header block alone gives; the Sent copy's blind
    recipients are those three."""
    raw = LEGACY["shift_jis, only the Bcc is raw"].build(photo=40_000)
    named = _whole_header_recipients(raw)
    assert named == ["t1@example.org", "c3@example.jp", "a3@example.jp", "b3@example.jp"]

    message = await _create(
        world, "SendAndSaveCopy", _mime_content(raw) + _boxes("ToRecipients", CAROL)
    )

    assert _code(message) == "NoError"
    (row,) = _outbound(world)
    assert json.loads(row.envelope_to) == [*named, CAROL]
    assert not _has(row.mime_blob, "Bcc")
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    blind = [address for kind, address in sent["recipients"] if kind == int(RecipientType.BCC)]
    assert sorted(blind) == ["a3@example.jp", "b3@example.jp", "c3@example.jp"]


def test_a_corpus_of_header_recipients_is_read_from_the_header_block_as_from_the_message() -> None:
    """``_header_recipients`` reads the envelope's header addresses from the header block: the same
    list the whole message gives, for folded, repeated, encoded and group addresses and for raw
    Shift-JIS, GB2312 and UTF-8 ones."""
    from pyexchangeserver.ews.operations import createitem

    corpus = [
        b"To: a@x.example, B <b@x.example>\r\nCc: c@x.example\r\nBcc: d@x.example\r\n\r\nbody\r\n",
        b"To: a@x.example,\r\n b@x.example\r\nTo: c@x.example\r\n\r\nbody\r\n",
        b"To: =?utf-8?q?J=C3=B6rg?= <j@x.example>\r\n\r\nbody\r\n",
        b"To: undisclosed-recipients:;\r\nCc: g: a@x.example, b@x.example;\r\n\r\nbody\r\n",
        b"To: a@x.example\nCc: b@x.example\n\nbody\n",
        b"Subject: none\r\n\r\nbody\r\n",
        b"To: =?utf-8?q?x=0D=0AB=3A_y?= <e@x.example>\r\n\r\nbody\r\n",
        _mime(photos=[("p.jpg", 20_000)], bcc="z@x.example"),
        *(legacy.build() for legacy in LEGACY.values()),
    ]
    for raw in corpus:
        assert createitem._header_recipients(raw) == _whole_header_recipients(raw), raw[:60]


def test_the_size_of_a_message_is_judged_from_the_text_of_the_request() -> None:
    from pyexchangeserver.ews.operations import createitem

    photo = random.Random(5).randbytes(90_000)
    mime = _mime(photos=[("p.jpg", 90_000)])
    (message,) = fromstring(f'<r xmlns:t="{NS_T}"><t:Message>{_mime_content(mime)}</t:Message></r>')
    assert abs(createitem._wire_size(message, structured=False) - len(mime)) <= 3
    (message,) = fromstring(f'<r xmlns:t="{NS_T}"><t:Message>{_structured(photo)}</t:Message></r>')
    size = createitem._wire_size(message, structured=True)
    assert 120_000 <= size <= 140_000, "the attachment as it is written into the message"
