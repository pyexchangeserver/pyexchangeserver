"""EWS SendItem prepares the stored draft before its write transaction.

SendItem used to do everything inside the request's single write transaction: ``BEGIN IMMEDIATE`` at
the sign-in, held to the commit, with the draft's MIME checked against its rows (a whole parse),
recomposed from them when it was edited since (a serialization and an attachment decode), gated,
stamped, parsed again for the envelope, serialized, read for the Sent copy and stored, in between
Every other writer waited for it and gave up at the 5 s busy
timeout. Now the transport reads a plain snapshot of each draft through a read-only session, does
the work with no session at all, and the write transaction re-checks and stores. These
tests pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* that no large parse, serialization or decode runs inside a write transaction of SendItem, for a
  draft whose stored MIME is current and for one edited since (recomposed from its rows), for
  MimeContent and structured drafts, with and without the Sent copy; and that a request takes the
  write lock once;
* that other writers are not held up by a send whose preparation is slow on purpose;
* the races: the draft deleted between the phases (ErrorItemNotFound), the draft edited between them
  (the edited message is the one sent, prepared again inside the transaction, and why), the caller's
  addresses or grants changed, the saved folder deleted, a batch of several ids where some are gone,
  and the large-send slot held from before the work to after the commit and never waited for inside
  a transaction;
* the answers: one per requested id, in order, with the codes SendItem has always had; and an
  old-versus-new corpus: the same drafts sent through ``send_stored_item`` (the inline path that
  UpdateItem keeps) and through the transport leave the same rows, the same wire bytes and the same
  answers;
* the steps on their own: the facts the read step finds are plain data, the compute step needs no
  database, a handler called with nothing prepared prepares each draft itself;
* ``outgoing``'s snapshot of a stored draft (``DraftSnapshot``) and the transient item made from
  it: ``outgoing_mime`` and ``prepare_send`` of the transient item are those of the real one (a
  draft whose MIME is current, one edited since, one with an attachment added by CreateAttachment,
  a meeting draft, a signed message, a draft with no MIME at all); and the envelope of a web send
  reads a legacy-charset header block as the whole message does.

The app is built the way ``__main__`` builds it: a read-only engine over the same database file.
Names the change adds are imported where they are used, so that each test fails by itself on the
code before it.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import gc
import hashlib
import json
import logging
import random
import re
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import Engine, inspect, select
from sqlalchemy.orm import DeclarativeBase, Session, object_session, sessionmaker

from pyexchangeserver import outgoing
from pyexchangeserver.compose import attach_to_draft
from pyexchangeserver.content.headerguard import SMTP_POLICY, has_header, parse_bytes
from pyexchangeserver.content.mime import header_section, parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.access import build_access_context
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T, RequestHeader, build_request_envelope
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    add_alias,
    create_db_engine,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    delete_folder,
    init_schema,
    remove_alias,
    session_scope,
    set_delegate,
    touch_item,
    update_item,
    user_by_address,
)
from pyexchangeserver.store.service import add_attachment, delete_item, folder_by_role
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


@pytest.fixture
def plain(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """A database with the same accounts and no server: where the inline path (``send_stored_item``,
    which UpdateItem keeps) is run to compare with the transport's."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'plain.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    _provision(factory)
    try:
        yield factory
    finally:
        engine.dispose()


def _ews(world: World, user: str = ALICE) -> EwsClient:
    return EwsClient(world.client, username=user, password=PASSWORD)


# --------------------------------------------------------------------------- #
# Messages, drafts and requests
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
    """What Mail 844 saves as a draft: From / To / Cc / Subject (no Bcc header, no Date and no
    Message-ID unless asked), a line of text and the photos, of random bytes."""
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
        made_of = hashlib.sha256(repr((subject, to, cc, from_)).encode()).hexdigest()[:12]
        message["Message-ID"] = f"<draft-{made_of}@example.com>"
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


def _structured(
    photo: bytes | None = None,
    *,
    subject: str = "Structured",
    to: tuple[str, ...] = (CAROL,),
    cc: tuple[str, ...] = (BOB,),
    bcc: tuple[str, ...] = (DAN,),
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


def _send_xml(*ids: str, save: bool = True, saved: str = "") -> str:
    items = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in ids)
    return (
        f'<m:SendItem SaveItemToFolder="{"true" if save else "false"}">'
        f"<m:ItemIds>{items}</m:ItemIds>{saved}</m:SendItem>"
    )


async def _send_all(
    world: World,
    *ids: str,
    save: bool = True,
    saved: str = "",
    user: str = ALICE,
    header_xml: str = "",
) -> list[Element]:
    """A SendItem of ``ids``; its response messages, one per id."""
    response = await _ews(world, user).call(
        _send_xml(*ids, save=save, saved=saved), header_xml=header_xml
    )
    return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SendItemResponseMessage")


async def _send(world: World, item_id: str, **options: Any) -> Element:
    """A SendItem of one id; its one response message."""
    (message,) = await _send_all(world, item_id, **options)
    return message


def _code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


def _item_ids(message: Element) -> list[str]:
    return [node.get("Id", "") for node in message.iter(f"{{{NS_T}}}ItemId")]


def _request(body_xml: str) -> tuple[RequestHeader, Element]:
    from pyexchangeserver.ews.soap import parse_envelope

    return parse_envelope(build_request_envelope(body_xml).encode("utf-8"))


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


def _item(session: Session, address: str, mid: int) -> Item:
    item = session.scalar(
        select(Item).where(Item.mailbox_id == _mailbox(session, address).id, Item.mid == mid)
    )
    assert item is not None
    return item


def _ref(session: Session, address: str, mid: int) -> str:
    """The ItemId a client holds for the item."""
    return encode_item_id(_mailbox(session, address).id, mid)


def _items(
    factory: sessionmaker[Session], address: str, role: SpecialFolder
) -> list[dict[str, Any]]:
    """The items of a folder as plain data: subject, attachments, rows, flags, the raw MIME."""
    with session_scope(factory) as session:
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


def _outbound(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        for row in rows:
            _ = row.mime_blob  # (read here, kept by the row: the rows are used after the session)
        return rows


def _header(raw: bytes, name: str) -> str:
    return str(parse_bytes(header_section(raw), SMTP_POLICY)[name])


def _has(raw: bytes, name: str) -> bool:
    return has_header(parse_bytes(header_section(raw), SMTP_POLICY), name)


async def _until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def _deliver_draft(
    session: Session, address: str, mime: bytes, *, bcc: tuple[str, ...] = ()
) -> int:
    """A draft the way CreateItem SaveOnly leaves one: delivered into Drafts from its MIME (so the
    rows are the message's From / To / Cc and its attachments), with the blind recipients as rows
    only. Returns its mid."""
    item = deliver(session, _mailbox(session, address), mime, folder_role=SpecialFolder.DRAFTS)
    for blind in bcc:
        item.recipients.append(
            Recipient(recipient_type=RecipientType.BCC, email_address=blind, display_name="")
        )
    if bcc:
        touch_item(session, item)
    return item.mid


def _draft(
    world: World, mime: bytes, *, user: str = ALICE, bcc: tuple[str, ...] = (DAN,)
) -> tuple[int, str]:
    """``(mid, ItemId)`` of a stored draft in ``user``'s Drafts."""
    with session_scope(world.factory) as session:
        mid = _deliver_draft(session, user, mime, bcc=bcc)
        return mid, _ref(session, user, mid)


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first SendItem, right after its drafts have been
    prepared: between the phases. Yields the list of preparations so far."""
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    original = PREPARERS["SendItem"]
    calls: list[int] = []

    def compute(facts: Any, held: ExitStack) -> object:
        result = original.compute(facts, held)
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    monkeypatch.setitem(
        PREPARERS,
        "SendItem",
        Preparer(read=original.read, compute=compute, load=original.load),
    )
    yield calls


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
# 1. No large work inside a write transaction; the write lock taken once
# --------------------------------------------------------------------------- #

EDITED = "Edited since it was stored"


def _check_sent(world: World, *, subject: str, copy: bool) -> None:
    """What a SendItem of the megabyte draft leaves: the remote recipients (the blind one among
    them) queued, the local one delivered, nothing on the wire naming the blind one, the Sent copy
    with the blind recipient as a row, and the draft consumed."""
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [CAROL, DAN] and row.envelope_from == ALICE
    assert _header(row.mime_blob, "Subject") == subject
    assert not _has(row.mime_blob, "Bcc") and DAN.encode() not in header_section(row.mime_blob)
    assert _has(row.mime_blob, "Message-ID") and _has(row.mime_blob, "Date")
    (inbox,) = _items(world.factory, BOB, SpecialFolder.INBOX)
    assert inbox["attachments"] == ["IMG_0001.jpg"] and inbox["mime"] == row.mime_blob
    sent = _items(world.factory, ALICE, SpecialFolder.SENT)
    if copy:
        (filed,) = sent
        assert filed["attachments"] == ["IMG_0001.jpg"] and filed["mime"] == row.mime_blob
        assert (int(RecipientType.BCC), DAN) in filed["recipients"]
    else:
        assert sent == []
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []


@pytest.mark.parametrize("save", [True, False], ids=["with a copy", "no copy"])
@pytest.mark.parametrize("edited", [False, True], ids=["mime is current", "edited since"])
async def test_a_senditem_runs_no_large_work_inside_a_write_transaction(
    world: World, edited: bool, save: bool
) -> None:
    """A stored draft with a megabyte photo, To a remote address, Cc a local one and a blind
    recipient kept as a row. Before the change the check of its MIME against its rows, the recompose
    (for the one edited since), the gate, the stamp, the envelope, the wire copy and the reading of
    the copies were all inside the request's write transaction."""
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", PHOTO)]))
    if edited:
        with session_scope(world.factory) as session:
            update_item(session, _item(session, ALICE, mid), subject=EDITED)

    with lock_probe() as probe:
        message = await _send(world, ref, save=save)

    probe.assert_nothing_inside_lock()
    assert _code(message) == "NoError"
    _check_sent(world, subject=EDITED if edited else "Photos", copy=save)


async def test_a_structured_draft_is_sent_without_large_work_inside_a_write_transaction(
    world: World,
) -> None:
    """The same for a draft made of structured fields: its attachment is a row, decoded once when
    the draft was saved; the MIME composed from the fields is current."""
    photo = random.Random(7).randbytes(PHOTO)
    created = await _ews(world).call(
        '<m:CreateItem MessageDisposition="SaveOnly">'
        + _saved_in("drafts")
        + f"<m:Items><t:Message>{_structured(photo)}</t:Message></m:Items></m:CreateItem>"
    )
    (saved,) = created.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    (ref,) = _item_ids(saved)

    with lock_probe() as probe:
        message = await _send(world, ref)

    probe.assert_nothing_inside_lock()
    assert _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [CAROL, DAN] and len(row.mime_blob) >= 1024 * 1024
    wanted = hashlib.sha256(photo).hexdigest()
    (inbox,) = _items(world.factory, BOB, SpecialFolder.INBOX)
    (sent,) = _items(world.factory, ALICE, SpecialFolder.SENT)
    assert inbox["attachment_hashes"] == [wanted] and sent["attachment_hashes"] == [wanted]
    assert (int(RecipientType.BCC), DAN) in sent["recipients"]


async def test_a_draft_edited_by_updateitem_is_recomposed_and_sent_without_large_work(
    world: World,
) -> None:
    """The edit goes over EWS. (UpdateItem rewrites the MIME of a message still being composed, in
    Drafts or the Outbox, along with the rows; a draft a client keeps in a folder of its own is
    left with the MIME it was stored with and a row that moved on, which a SendItem recomposes.)"""
    client = _ews(world)
    (made,) = await client.create_folder("msgfolderroot", "Saved drafts")
    folder_id = next(made.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    photo = _mime(photos=[("IMG_0001.jpg", PHOTO)])
    (saved,) = await client.create_item("SaveOnly", mime=photo, saved_folder=folder_id)
    (ref,) = _item_ids(saved)
    (updated,) = await client.update_item(ref, {"item:Subject": EDITED})
    assert _code(updated) == "NoError"
    with session_scope(world.factory) as session:
        (item,) = session.scalars(select(Item).where(Item.subject == EDITED)).all()
        assert _header(item.mime_blob or b"", "Subject") == "Photos", "the MIME was left behind"

    with lock_probe() as probe:
        message = await _send(world, ref)

    probe.assert_nothing_inside_lock()
    assert _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert _header(row.mime_blob, "Subject") == EDITED
    assert json.loads(row.envelope_to) == [CAROL]
    (inbox,) = _items(world.factory, BOB, SpecialFolder.INBOX)
    assert inbox["attachments"] == ["IMG_0001.jpg"] and inbox["mime"] == row.mime_blob


async def test_a_senditem_takes_the_write_lock_once(world: World) -> None:
    """The sign-in check and the look-up the draft is prepared from are reads: the request's one
    write transaction is the one that stores the send."""
    _mid, ref = _draft(world, _mime())
    with lock_probe() as probe:
        message = await _send(world, ref)
    assert _code(message) == "NoError"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_a_request_with_nothing_to_prepare_takes_the_write_lock_once_as_well(
    world: World,
) -> None:
    with lock_probe() as probe:
        (message,) = await _send_all(world, "not an id")
    assert _code(message) == "ErrorItemNotFound"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_the_whole_parses_of_a_senditem_are_kept_to_a_budget(world: World) -> None:
    """Counted at the email parser for a draft of a megabyte: the check of the MIME against its
    rows, the MIME structure limit, the envelope (twice: the message and the stored MIME), the wire
    copy (its recipients, then the message to stamp), and the one reading of that copy that Bob's
    copy and the Sent copy are stored from (a parse and the walk for iMIP). A change that parses a
    message once more shows here."""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", PHOTO)]))
    with lock_probe() as probe:
        assert _code(await _send(world, ref)) == "NoError"
    assert len(probe.whole_parses()) <= MOST_WHOLE_PARSES, probe.whole_parses()


#: Whole-message parses of a megabyte one SendItem makes, counted at the email parser, with or
#: without the Sent copy and for an edited draft as for a current one (a recompose is a
#: serialization, not a parse): 10 before the change (the wire copy was read twice, once for Bob's
#: copy and once for the Sent copy), 8 now (the two share one reading).
MOST_WHOLE_PARSES = 8


# --------------------------------------------------------------------------- #
# 2. Other writers during a send whose preparation is slow
# --------------------------------------------------------------------------- #


async def test_other_writers_are_not_held_up_by_a_slow_preparation(world: World) -> None:
    """The first large parse of a SendItem of a megabyte draft sleeps 6 s (longer than the 5 s busy
    timeout). Meanwhile a second client's GetFolder and CreateItem, and a direct write from another
    thread, all succeed at once. Before the change the sleep was inside the lock and each of them
    failed after 5 s: HTTP 500, "database is locked"."""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", PHOTO)]))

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
        sending = asyncio.create_task(_send(world, ref))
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
    assert len(_outbound(world.factory)) == 1


async def test_several_sends_at_once_all_succeed(world: World) -> None:
    """Six SendItems from three users at once, through the read-only engine and the write engine's
    one lock: each is answered, and each draft is sent once."""
    users = [ALICE, BOB, MALLORY]
    refs = [
        (
            users[n % 3],
            _draft(
                world,
                _mime(from_=users[n % 3], subject=f"s{n}", to=CAROL, cc=None, bcc=None),
                user=users[n % 3],
                bcc=(),
            )[1],
        )
        for n in range(6)
    ]

    async def send(user: str, ref: str) -> str:
        return _code(await _send(world, ref, user=user))

    codes = await asyncio.gather(*(send(user, ref) for user, ref in refs))
    assert codes == ["NoError"] * 6
    assert len(_outbound(world.factory)) == 6
    for user in users:
        assert len(_items(world.factory, user, SpecialFolder.SENT)) == 2
        assert _items(world.factory, user, SpecialFolder.DRAFTS) == []


# --------------------------------------------------------------------------- #
# 3. Races between the phases
# --------------------------------------------------------------------------- #


async def test_a_draft_deleted_between_the_phases_is_told_item_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft was prepared; before the write phase another request deletes it. The write phase
    looks it up again: ErrorItemNotFound, as for a draft that was never there, and nothing is
    sent or filed."""
    mid, ref = _draft(world, _mime())

    def delete_the_draft() -> None:
        with session_scope(world.factory) as session:
            delete_item(session, _item(session, ALICE, mid))

    with after_the_first_preparation(monkeypatch, delete_the_draft) as calls:
        message = await _send(world, ref)

    assert calls == [1], "the draft was prepared first"
    assert _code(message) == "ErrorItemNotFound"
    assert message.get("ResponseClass") == "Error"
    assert _outbound(world.factory) == []
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == []
    assert _items(world.factory, BOB, SpecialFolder.INBOX) == []


@pytest.mark.parametrize("edit", ["subject", "recipient", "attachment"])
async def test_a_draft_edited_between_the_phases_sends_the_edited_one(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, edit: str
) -> None:
    """The draft was prepared as it was. Before the write phase another request edits it (a new
    subject, another recipient, a file attached): its change number moves, so the message is
    prepared again inside the transaction from the draft as it is now, and the one sent is the
    edited one. The journal says that the work was done again, and why."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.senditem")
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 40_000)]), bcc=())

    def edit_the_draft() -> None:
        with session_scope(world.factory) as session:
            item = _item(session, ALICE, mid)
            if edit == "subject":
                update_item(session, item, subject="Edited between the phases")
            elif edit == "recipient":
                item.recipients.append(
                    Recipient(
                        recipient_type=RecipientType.TO,
                        email_address=MALLORY,
                        display_name="Mallory",
                    )
                )
                touch_item(session, item)
            else:
                add_attachment(
                    session,
                    item,
                    Attachment(
                        name="added.pdf",
                        content_type="application/pdf",
                        content=b"%PDF-1.4 added",
                        size=14,
                    ),
                )

    with after_the_first_preparation(monkeypatch, edit_the_draft) as calls:
        message = await _send(world, ref)

    assert calls == [1] and _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    wire = parse_message(row.mime_blob)
    if edit == "subject":
        assert wire.subject == "Edited between the phases"
    elif edit == "recipient":
        assert MALLORY in [a.address for a in wire.to]
        assert [i["subject"] for i in _items(world.factory, MALLORY, SpecialFolder.INBOX)] == [
            "Photos"
        ]
    else:
        assert sorted(a.name for a in wire.attachments) == ["IMG_0001.jpg", "added.pdf"]
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EWS SendItem is prepared again inside its transaction: the draft changed since it was read"
    ]
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []


async def test_a_draft_that_changed_nothing_between_the_phases_is_not_prepared_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.senditem")
    _mid, ref = _draft(world, _mime())
    with after_the_first_preparation(monkeypatch, lambda: None) as calls:
        message = await _send(world, ref)
    assert _code(message) == "NoError" and calls == [1]
    assert not [r for r in caplog.records if "prepared again" in r.getMessage()]


async def test_a_batch_where_one_draft_is_gone_is_answered_per_id(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two drafts and an id that names nothing: one answer each, in the order asked. The second
    draft is deleted between the phases, as the third id was never there: ErrorItemNotFound for
    both, and the first is sent all the same."""
    _first, first_ref = _draft(world, _mime(subject="first"))
    second, second_ref = _draft(world, _mime(subject="second"))

    def delete_the_second() -> None:
        with session_scope(world.factory) as session:
            delete_item(session, _item(session, ALICE, second))

    with after_the_first_preparation(monkeypatch, delete_the_second):
        messages = await _send_all(world, first_ref, second_ref, "not an id")

    assert [_code(m) for m in messages] == ["NoError", "ErrorItemNotFound", "ErrorItemNotFound"]
    assert [_header(row.mime_blob, "Subject") for row in _outbound(world.factory)] == ["first"]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == ["first"]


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
    """The draft says it is From an alias. The gate decided on the aliases Alice had when the draft
    was prepared; at the commit her identity reads differently, and the draft is gated again, inside
    the transaction: refused once the alias is gone (a message prepared as allowed must not go out)
    and sent once the alias has come (one prepared as refused must not be refused). The journal says
    that the work was done again, and why."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.senditem")
    _mid, ref = _draft(world, _mime(from_=alias), bcc=())

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                add_alias(session, _user(session, ALICE), alias)

    with after_the_first_preparation(monkeypatch, change_the_alias) as calls:
        message = await _send(world, ref)

    assert calls == [1] and _code(message) == answer
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EWS SendItem is prepared again inside its transaction: the caller's addresses changed "
        "since it was read"
    ]
    if sent_from is None:
        assert _outbound(world.factory) == []
        assert len(_items(world.factory, ALICE, SpecialFolder.DRAFTS)) == 1, "the draft is kept"
    else:
        (row,) = _outbound(world.factory)
        assert row.envelope_from == sent_from and _header(row.mime_blob, "From") == sent_from


async def test_a_grant_revoked_between_the_phases_is_gated_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asst sends a draft From Boss on his behalf; Boss revokes the grant after the draft was
    prepared: the commit sees a different identity and refuses it, which was prepared as allowed."""
    _mid, ref = _draft(world, _mime(from_=BOSS), user=ASST, bcc=())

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
        message = await _send(world, ref, user=ASST)
    assert _code(message) == "ErrorSendAsDenied"
    assert _outbound(world.factory) == []


async def test_a_saved_folder_deleted_between_the_phases_is_told_folder_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy of a send is to go into a folder the client made. It is deleted after the draft was
    prepared: the request is answered ErrorFolderNotFound at the write phase, as a folder that was
    never there is, and nothing is sent. (The draft is kept.)"""
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    mid, ref = _draft(world, _mime())

    def delete_the_folder() -> None:
        with session_scope(world.factory) as session:
            folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
            assert folder is not None
            delete_folder(session, folder)

    with after_the_first_preparation(monkeypatch, delete_the_folder) as calls:
        message = await _send(world, ref, saved=_saved_in(folder_id, distinguished=False))

    assert calls, "the draft was prepared first"
    assert _code(message) == "ErrorFolderNotFound"
    assert _outbound(world.factory) == []
    with session_scope(world.factory) as session:
        _item(session, ALICE, mid)


async def test_a_saved_folder_that_is_not_there_is_told_folder_not_found_without_a_preparation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request that will be answered ErrorFolderNotFound is not prepared: a megabyte of work,
    and a wait for a large-send slot, for nothing."""
    prepared: list[int] = []
    original = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **more: Any) -> Any:
        prepared.append(len(raw))
        return original(raw, sender_domain, **more)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    with session_scope(world.factory) as session:
        folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
        assert folder is not None
        delete_folder(session, folder)
    _mid, ref = _draft(world, _mime(photos=[("a.jpg", 50_000)]))

    message = await _send(world, ref, saved=_saved_in(folder_id, distinguished=False))
    assert _code(message) == "ErrorFolderNotFound"
    assert prepared == []


async def test_a_saved_item_folder_without_save_item_to_folder_is_refused_without_a_preparation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared: list[int] = []
    original = submission._prepare_for_transmission
    monkeypatch.setattr(
        submission,
        "_prepare_for_transmission",
        lambda raw, domain: (prepared.append(len(raw)), original(raw, domain))[1],
    )
    _mid, ref = _draft(world, _mime())
    messages = await _send_all(world, ref, ref, save=False, saved=_saved_in("sentitems"))
    assert [_code(m) for m in messages] == ["ErrorInvalidSendItemSaveSettings"] * 2
    assert prepared == []


# -- the large-send slot ----------------------------------------------------------------------


async def test_a_large_draft_holds_its_slot_through_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With one slot (and the threshold lowered, so that no megabyte is needed), a draft that is in
    its commit still holds it: the next large draft waits for it, and gets in when the commit is
    over."""
    from pyexchangeserver.ews.operations import sending

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    entered: list[bytes] = []
    original_prepare = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **more: Any) -> Any:
        entered.append(raw[:200])
        return original_prepare(raw, sender_domain, **more)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    committing, resume = threading.Event(), threading.Event()
    original_commit = sending.commit_submission

    def commit_when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(sending, "commit_submission", commit_when_told)
    _first, first_ref = _draft(world, _mime(photos=[("a.jpg", 40_000)]))
    _second, second_ref = _draft(
        world, _mime(from_=BOB, cc=None, photos=[("b.jpg", 40_000)], subject="second"), user=BOB
    )
    first = asyncio.create_task(_send(world, first_ref))
    await _until(committing.is_set, "the first draft to be in its commit")
    second = asyncio.create_task(_send(world, second_ref, user=BOB))
    try:
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the second draft to wait for the slot",
        )
        assert len(entered) == 1, "the second draft began its work beside the first's commit"
    finally:
        resume.set()
    assert _code(await first) == "NoError" and _code(await second) == "NoError"
    assert len(entered) == 2
    assert len(_outbound(world.factory)) == 2


async def test_a_large_draft_waits_for_its_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is taken before the transaction opens. While a large draft waits for one, a second
    client's requests and a direct write go through: it holds no write lock while it waits (inside
    the transaction it would have held it for up to LARGE_SEND_WAIT, 120 s)."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    other = _ews(world, BOB)
    _mid, ref = _draft(world, _mime(photos=[("a.jpg", 40_000)]))

    def direct_write() -> None:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))

    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(_send(world, ref))
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the large draft to wait for the slot",
        )
        began = time.monotonic()
        await asyncio.gather(other.get_folder("inbox"), asyncio.to_thread(direct_write))
        assert time.monotonic() - began < 4.0
        assert not waiting.done()
    finally:
        held.__exit__(None, None, None)
    assert _code(await waiting) == "NoError"


async def test_a_large_draft_that_fails_in_its_commit_gives_its_slot_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is let go when the request ends, whatever way it ends: with one slot, the draft
    after a failed one is not left waiting for it (a leaked slot would hold it for
    LARGE_SEND_WAIT)."""
    from pyexchangeserver.ews.operations import sending

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    original = sending.commit_submission
    calls: list[int] = []

    def fail_the_first(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the commit failed (a test)")
        return original(*args, **kwargs)

    monkeypatch.setattr(sending, "commit_submission", fail_the_first)
    mid, ref = _draft(world, _mime(photos=[("a.jpg", 40_000)]))
    with pytest.raises(EwsClientError) as caught:
        await _send(world, ref)
    assert caught.value.status == 500
    assert _outbound(world.factory) == [], "nothing of the failed send was stored"
    with session_scope(world.factory) as session:
        _item(session, ALICE, mid)  # (the draft is still there)

    _other, other_ref = _draft(
        world, _mime(from_=BOB, cc=None, photos=[("b.jpg", 40_000)]), user=BOB, bcc=()
    )
    began = time.monotonic()
    message = await _send(world, other_ref, user=BOB)
    assert _code(message) == "NoError"
    assert time.monotonic() - began < 3.0, "it waited for a slot that was not given back"
    assert len(_outbound(world.factory)) == 1


async def test_a_request_is_sized_by_all_its_drafts_together(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Three drafts of one request are prepared together and held together until the commit, so
    they come to what the request holds in memory: three of 50 KB, with 100 KB the size from which
    a message is large, are a request that takes a slot, though none of them is large alone. (A
    request of the size from which a message once ran alone took every slot; it takes one, like any
    other.) With both slots held by someone else it waits for one."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 100_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 2)
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    refs = [
        _draft(world, _mime(photos=[(f"p{n}.jpg", 38_000)], subject=f"m{n}"), bcc=())[1]
        for n in range(3)
    ]
    held = [submission.LargeMessageSlot(), submission.LargeMessageSlot()]  # both, held elsewhere
    assert held[0].take(101_000) and held[1].take(101_001)
    try:
        request = asyncio.create_task(_send_all(world, *refs))
        await _until(
            lambda: any("waits for a large-send slot" in r.getMessage() for r in caplog.records),
            "the request to wait for a slot: its three drafts together are large",
        )
        assert not request.done()
        assert any("(all 2 are in use)" in r.getMessage() for r in caplog.records)
    finally:
        for slot in held:
            slot.release()
    assert [_code(m) for m in await request] == ["NoError"] * 3
    assert len(_outbound(world.factory)) == 3


# --------------------------------------------------------------------------- #
# 4. The answers: one per id, in order, with the codes SendItem has always had
# --------------------------------------------------------------------------- #


def _plain_item(
    session: Session,
    address: str,
    role: SpecialFolder,
    **fields: Any,
) -> str:
    """An item made straight in the store (a draft the server's own paths would not leave), in
    ``role``'s folder of ``address``'s mailbox: its ItemId."""
    mailbox = _mailbox(session, address)
    folder = folder_by_role(session, mailbox.id, role)
    assert folder is not None
    item = create_item(session, folder=folder, **fields)
    return encode_item_id(mailbox.id, item.mid)


async def test_a_mixed_batch_is_answered_one_message_per_id_in_order(world: World) -> None:
    """A good draft, an id that names nothing, a draft with nobody to send to, a contact, a draft
    From someone else, a draft whose header block is over the limit, and another good one: each is
    answered as SendItem has always answered it; the refused ones are kept, the two sent are
    consumed."""
    with session_scope(world.factory) as session:
        good = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(subject="one")))
        nobody = _ref(
            session,
            ALICE,
            _deliver_draft(session, ALICE, _mime(to=None, cc=None, subject="nobody")),
        )
        contact = _plain_item(
            session, ALICE, SpecialFolder.CONTACTS, message_class="IPM.Contact", subject="Pat"
        )
        forged = _ref(
            session,
            ALICE,
            _deliver_draft(session, ALICE, _mime(from_="eve@evil.example", subject="forged")),
        )
        oversize = _ref(
            session,
            ALICE,
            _deliver_draft(
                session, ALICE, _mime(headers=(("X-Pad", "x" * 300_000),), subject="oversize")
            ),
        )
        last = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(subject="last")))

    messages = await _send_all(world, good, "not an id", nobody, contact, forged, oversize, last)

    assert [_code(m) for m in messages] == [
        "NoError",
        "ErrorItemNotFound",
        "ErrorMissingRecipients",
        "ErrorInvalidItemForOperationSendItem",
        "ErrorSendAsDenied",
        "ErrorMessageSizeExceeded",
        "NoError",
    ]
    assert [m.get("ResponseClass") for m in messages] == ["Success"] + ["Error"] * 5 + ["Success"]
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world.factory)] == ["one", "last"]
    assert sorted(i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.DRAFTS)) == [
        "forged",
        "nobody",
        "oversize",
    ]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == [
        "one",
        "last",
    ]


async def test_the_same_id_twice_sends_once_and_is_not_found_the_second_time(
    world: World,
) -> None:
    """The first sends and consumes the draft; the second names an item that is gone."""
    _mid, ref = _draft(world, _mime())
    messages = await _send_all(world, ref, ref)
    assert [_code(m) for m in messages] == ["NoError", "ErrorItemNotFound"]
    assert len(_outbound(world.factory)) == 1


async def test_the_same_refused_id_twice_is_refused_twice(world: World) -> None:
    """A draft that is refused is not consumed, so naming it again meets the same refusal."""
    with session_scope(world.factory) as session:
        nobody = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(to=None, cc=None)))
    messages = await _send_all(world, nobody, nobody)
    assert [_code(m) for m in messages] == ["ErrorMissingRecipients"] * 2
    assert _outbound(world.factory) == []


async def test_a_request_naming_one_big_draft_many_times_prepares_it_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that names the same big draft a hundred times costs what naming it once does: the
    draft is read and prepared once, the first id sends it and the rest are ErrorItemNotFound
    (before the change the later ids were a cheap not-found, and must stay one)."""
    prepared: list[int] = []
    original = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **more: Any) -> Any:
        prepared.append(len(raw))
        return original(raw, sender_domain, **more)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 50_000)]))
    messages = await _send_all(world, *[ref] * 100)
    assert [_code(m) for m in messages] == ["NoError"] + ["ErrorItemNotFound"] * 99
    assert len(prepared) == 1


async def test_a_request_prepares_only_so_many_drafts_together(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request may name as many drafts as the mailbox holds, each as large as the server takes;
    read and prepared all at once they would be many times what one send costs. The drafts are
    prepared together up to a bound (the first always, a later one only if it fits); the others are
    prepared one at a time inside the transaction, when their turn comes, and every one is
    answered, sent and filed as if all had been prepared in advance."""
    from pyexchangeserver.ews.operations import senditem
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    monkeypatch.setattr(senditem, "PREPARED_TOGETHER_BYTES", 130_000)
    refs = [
        _draft(world, _mime(photos=[(f"p{n}.jpg", 40_000)], subject=f"m{n}", cc=None), bcc=())[1]
        for n in range(4)
    ]
    original = PREPARERS["SendItem"]
    results: list[Any] = []

    def compute(facts: Any, held: ExitStack) -> object:
        results.append(original.compute(facts, held))
        return results[-1]

    monkeypatch.setitem(
        PREPARERS,
        "SendItem",
        Preparer(read=original.read, compute=compute, load=original.load),
    )

    messages = await _send_all(world, *refs)

    assert [_code(m) for m in messages] == ["NoError"] * 4
    (prepared,) = results
    assert len(prepared.ready) == 2, "two of the four are ~55 KB: a third would pass 130 KB"
    assert [_header(row.mime_blob, "Subject") for row in _outbound(world.factory)] == [
        "m0",
        "m1",
        "m2",
        "m3",
    ]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == [
        "m0",
        "m1",
        "m2",
        "m3",
    ]
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []


async def test_a_draft_left_for_the_transaction_is_delivered_to_a_local_recipient_without_a_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No Sent copy asked for, so no reading of the wire message is made in advance for a draft
    prepared inside the transaction; the commit reads it, once, for the local recipient's copy."""
    from pyexchangeserver.ews.operations import senditem

    monkeypatch.setattr(senditem, "PREPARED_TOGETHER_BYTES", 1)
    refs = [
        _draft(world, _mime(subject=f"m{n}", to=BOB, cc=None, photos=[("p.jpg", 20_000)]), bcc=())[
            1
        ]
        for n in range(2)
    ]
    messages = await _send_all(world, *refs, save=False)
    assert [_code(m) for m in messages] == ["NoError"] * 2
    assert [i["subject"] for i in _items(world.factory, BOB, SpecialFolder.INBOX)] == ["m0", "m1"]
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == []
    assert [json.loads(row.envelope_to) for row in _outbound(world.factory)] == [[], []]


async def test_the_first_draft_is_prepared_however_large_it_is(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.ews.operations import senditem

    monkeypatch.setattr(senditem, "PREPARED_TOGETHER_BYTES", 1_000)
    _mid, ref = _draft(world, _mime(photos=[("p.jpg", 40_000)]), bcc=())
    facts = _read_facts(world, _send_xml(ref))
    assert [d.snapshot.mid for d in facts.drafts] == [_mid]


async def test_a_request_with_a_copy_into_a_folder_made_on_demand_is_sent_inline(
    world: World,
) -> None:
    """``conversationhistory`` is a standard folder real clients create on first use. The read step
    cannot make it (its session only reads), so it prepares nothing; the write phase makes the
    folder and sends the draft itself, with the copy in the new folder, as it always did."""
    with session_scope(world.factory) as session:
        assert (
            folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CONVERSATION_HISTORY)
            is None
        )
    _mid, ref = _draft(world, _mime(photos=[("a.jpg", 20_000)]))
    assert _read_facts(world, _send_xml(ref, saved=_saved_in("conversationhistory"))) is None

    message = await _send(world, ref, saved=_saved_in("conversationhistory"))

    assert _code(message) == "NoError"
    (copy,) = _items(world.factory, ALICE, SpecialFolder.CONVERSATION_HISTORY)
    assert copy["attachments"] == ["a.jpg"] and (int(RecipientType.BCC), DAN) in copy["recipients"]
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == []
    assert len(_outbound(world.factory)) == 1


async def test_a_sendonbehalf_copy_goes_to_the_represented_owners_sent_items(
    world: World,
) -> None:
    """Asst sends a draft From Boss: the wire says From Boss, Sender Asst, and the Sent copy is
    filed in BOSS's Sent Items (the represented owner's), not Asst's."""
    _mid, ref = _draft(world, _mime(from_=BOSS), user=ASST, bcc=())
    message = await _send(world, ref, user=ASST)
    assert _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert _header(row.mime_blob, "From") == BOSS and _header(row.mime_blob, "Sender") == ASST
    assert len(_items(world.factory, BOSS, SpecialFolder.SENT)) == 1
    assert _items(world.factory, ASST, SpecialFolder.SENT) == []


async def test_an_impersonated_send_files_the_copy_in_the_impersonated_mailbox(
    world: World,
) -> None:
    """Asst, acting as Boss (ExchangeImpersonation), sends a draft in Boss's mailbox: sent from Boss
    with no Sender, the copy in Boss's Sent Items."""
    _mid, ref = _draft(world, _mime(from_=BOSS), user=BOSS, bcc=())
    message = await _send(world, ref, user=ASST, header_xml=_impersonating(BOSS))
    assert _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert row.envelope_from == BOSS and not _has(row.mime_blob, "Sender")
    assert len(_items(world.factory, BOSS, SpecialFolder.SENT)) == 1
    assert _items(world.factory, BOSS, SpecialFolder.DRAFTS) == []


# --------------------------------------------------------------------------- #
# 5. The steps on their own: the facts are plain data, the work needs no database
# --------------------------------------------------------------------------- #


def _read_facts(world: World, body_xml: str, *, user: str = ALICE, load: bool = True) -> Any:
    """What the transport hands the compute step: the read step's facts, and (``load``) the drafts
    read by the load step (the read step only weighs them)."""
    from pyexchangeserver.ews.operations import senditem
    from pyexchangeserver.ews.operations.base import EwsReadContext

    header, request = _request(body_xml)
    with world.read_factory() as session:
        principal = _user(session, user)
        access = build_access_context(session, principal, _mailbox(session, user), header)
        rc = EwsReadContext(session, principal, access, request, header, None)
        facts = senditem._read_step(rc)
        assert not session.new and not session.dirty and not session.deleted
    if facts is not None and load:
        with ExitStack() as held:  # (a request this small takes no slot)
            facts = senditem._load_step(facts, world.read_factory, held)
    return facts


def test_senditem_registers_its_two_steps_as_a_preparer() -> None:
    from pyexchangeserver.ews.operations import REGISTRY, senditem
    from pyexchangeserver.ews.operations.base import PREPARERS

    assert "SendItem" in PREPARERS and REGISTRY["SendItem"] is senditem.handle_send_item
    assert PREPARERS["SendItem"].read is senditem._read_step
    assert PREPARERS["SendItem"].compute is senditem._compute_step


async def test_the_read_step_keeps_each_distinct_draft_once_as_plain_data(world: World) -> None:
    from pyexchangeserver.ews.operations import senditem

    with session_scope(world.factory) as session:
        first = _deliver_draft(session, ALICE, _mime(subject="a"), bcc=(DAN,))
        second = _deliver_draft(session, ALICE, _mime(subject="b", to=BOB, cc=None))
        refs = [_ref(session, ALICE, first), _ref(session, ALICE, second)]
    facts = _read_facts(world, _send_xml(refs[0], "not an id", refs[1], refs[0], save=False))
    assert isinstance(facts, senditem._Facts)
    assert [d.snapshot.mid for d in facts.drafts] == [first, second]
    assert [d.snapshot.subject for d in facts.drafts] == ["a", "b"]
    assert [d.local for d in facts.drafts] == [True, True], "Bob is local in both"
    assert facts.save_copy is False and facts.saved_folder_id is None
    assert all(isinstance(d.snapshot, outgoing.DraftSnapshot) for d in facts.drafts)


async def test_the_read_step_guesses_a_local_recipient_from_the_rows_and_the_header_block(
    world: World,
) -> None:
    with session_scope(world.factory) as session:
        remote = _ref(
            session,
            ALICE,
            _deliver_draft(session, ALICE, _mime(subject="remote", to=CAROL, cc=None), bcc=(DAN,)),
        )
        row_only = _ref(
            session,
            ALICE,
            _deliver_draft(session, ALICE, _mime(subject="rows", to=CAROL, cc=None), bcc=(BOB,)),
        )
        header_only = _ref(
            session,
            ALICE,
            _deliver_draft(
                session, ALICE, _mime(subject="header", to=CAROL, cc=None, bcc=MALLORY), bcc=()
            ),
        )
    facts = _read_facts(world, _send_xml(remote, row_only, header_only, save=False))
    assert [(d.snapshot.subject, d.local) for d in facts.drafts] == [
        ("remote", False),
        ("rows", True),
        ("header", True),
    ]
    facts = _read_facts(world, _send_xml(remote, save=True))
    assert [d.local for d in facts.drafts] == [True], "a Sent copy is to be stored: read in advance"


async def test_the_read_step_leaves_to_the_handler_what_it_answers_itself(world: World) -> None:
    """A request the write phase answers by itself has nothing prepared: a saved folder with
    SaveItemToFolder false, a saved folder that does not resolve, ids that name nothing, no ids."""
    _mid, ref = _draft(world, _mime())
    nothing = [
        _send_xml(ref, save=False, saved=_saved_in("sentitems")),
        _send_xml(ref, saved="<m:SavedItemFolderId/>"),
        _send_xml(ref, saved=_saved_in("conversationhistory")),
        _send_xml("not an id"),
        _send_xml(),
    ]
    for body in nothing:
        assert _read_facts(world, body) is None, body


async def test_the_read_step_names_the_saved_folder_by_its_id(world: World) -> None:
    _mid, ref = _draft(world, _mime())
    facts = _read_facts(world, _send_xml(ref, saved=_saved_in("drafts")))
    with session_scope(world.factory) as session:
        drafts = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.DRAFTS)
        assert drafts is not None
        assert facts.saved_folder_id == drafts.id


async def test_the_compute_step_needs_no_database(world: World) -> None:
    """The facts are plain data: with the read-only session closed, the work is done with no session
    and no connection to be had, and what comes out is the send made ready to be stored."""
    from pyexchangeserver.ews.operations import senditem

    mid, ref = _draft(world, _mime(photos=[("a.jpg", 30_000)]))
    facts = _read_facts(world, _send_xml(ref))
    assert isinstance(facts, senditem._Facts)

    with no_database(), ExitStack() as held:
        prepared = senditem._compute(facts, held)

    ready = prepared.ready[mid]
    assert ready.draft.refusal is None and ready.draft.submission is not None
    assert ready.draft.submission.sender == ALICE
    assert ready.draft.submission.envelope_recipients == (CAROL, BOB, DAN)
    assert ready.draft.submission.wire_reading is not None
    assert ready.draft.head.startswith(b"From: Alice <alice@example.com>")
    assert ready.draft.blind == ((DAN, ""),)
    assert ready.change_number == facts.drafts[0].snapshot.change_number


async def test_a_refused_draft_is_prepared_to_the_code_it_is_refused_with(world: World) -> None:
    from pyexchangeserver.ews.operations import senditem

    with session_scope(world.factory) as session:
        nobody = _deliver_draft(session, ALICE, _mime(to=None, cc=None))
        refs = [_ref(session, ALICE, nobody)]
    facts = _read_facts(world, _send_xml(*refs))
    with no_database(), ExitStack() as held:
        prepared = senditem._compute(facts, held)
    assert prepared.ready[nobody].draft.refusal == "ErrorMissingRecipients"
    assert prepared.ready[nobody].draft.submission is None


async def test_a_handler_called_with_nothing_prepared_prepares_each_draft_itself(
    world: World,
) -> None:
    """The handler called as a test calls it (no transport, so nothing prepared) reads, computes and
    stores each draft itself, in the caller's transaction, when its turn comes: the same path, with
    the same answers and rows. (This is also what the transport leaves to it for a request its read
    step does not prepare.)"""
    from pyexchangeserver.ews.operations import EwsContext, senditem

    with session_scope(world.factory) as session:
        one = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(subject="one")))
        nobody = _ref(
            session,
            ALICE,
            _deliver_draft(session, ALICE, _mime(to=None, cc=None, subject="nobody")),
        )
        two = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(subject="two")))
    header, request = _request(_send_xml(one, "not an id", nobody, two))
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
        answer = senditem.handle_send_item(ctx)

    from xml.etree.ElementTree import fromstring

    wrapped = fromstring(f'<r xmlns:m="{NS_M}" xmlns:t="{NS_T}">{answer}</r>')
    codes = [_code(m) for m in wrapped.iter(f"{{{NS_M}}}SendItemResponseMessage")]
    assert codes == ["NoError", "ErrorItemNotFound", "ErrorMissingRecipients", "NoError"]
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world.factory)] == ["one", "two"]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == [
        "one",
        "two",
    ]
    assert [i["subject"] for i in _items(world.factory, BOB, SpecialFolder.INBOX)] == ["one", "two"]


async def test_a_guess_that_fails_does_not_fail_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether a recipient is local is only a guess, made from the header block in the read step. A
    header block that cannot be read there fails nothing: the draft is read in advance, as for any
    other doubt. (Here only the guess is made to fail.)"""
    from pyexchangeserver.ews.operations import senditem

    original = senditem.parse_message

    def fails_on_the_header_block(raw: bytes) -> Any:
        if len(raw) < 5_000:  # the block the read step looks at; the compute step parses it whole
            raise RuntimeError("the header block cannot be read (injected by the test)")
        return original(raw)

    _mid, ref = _draft(world, _mime(to=CAROL, cc=None, photos=[("a.jpg", 50_000)]), bcc=())
    assert not _read_facts(world, _send_xml(ref, save=False)).drafts[0].local, "nobody here"
    monkeypatch.setattr(senditem, "parse_message", fails_on_the_header_block)
    facts = _read_facts(world, _send_xml(ref, save=False))
    assert facts.drafts[0].local, "when in doubt, the wire copy is read in advance"
    assert _code(await _send(world, ref, save=False)) == "NoError"
    assert len(_outbound(world.factory)) == 1


# --------------------------------------------------------------------------- #
# 6. outgoing: the snapshot of a stored draft, and the item made from it
# --------------------------------------------------------------------------- #


@contextmanager
def same_boundaries(seed: int = 4242) -> Iterator[None]:
    """The random multipart boundary of a composed message is drawn at serialization: seeded, two
    compositions of the same rows are the same bytes."""
    state = random.getstate()
    random.seed(seed)
    try:
        yield
    finally:
        random.setstate(state)


def _both(session: Session, address: str, mid: int, *, relay_meetings: bool) -> tuple[Any, Any]:
    """``outgoing_mime`` of the real item and of the transient item made from its snapshot."""
    mailbox = _mailbox(session, address)
    item = _item(session, address, mid)
    snapshot = outgoing.read_draft_snapshot(session, item)
    transient = outgoing.draft_from_snapshot(snapshot)
    with same_boundaries():
        real = outgoing.outgoing_mime(mailbox, item, relay_meetings=relay_meetings)
    with same_boundaries():
        copy = outgoing.outgoing_mime(
            transient.folder.mailbox, transient, relay_meetings=relay_meetings
        )
    return real, copy


MEETING = (
    b"From: alice@example.com\r\nTo: carol@remote.example\r\nSubject: Sync\r\n"
    b"Date: Mon, 26 Oct 2026 10:00:00 +0000\r\nMessage-ID: <sync-1@example.com>\r\n"
    b'Content-Type: text/calendar; method=REQUEST; charset="utf-8"\r\n\r\n'
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nEND:VCALENDAR\r\n"
)
SIGNED = (
    b"From: Alice <alice@example.com>\r\nTo: carol@remote.example\r\nSubject: Signed\r\n"
    b"Message-ID: <signed-1@example.com>\r\n"
    b'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; '
    b'micalg=sha-256; boundary="SIG"\r\n\r\n'
    b"--SIG\r\nContent-Type: text/plain\r\n\r\nsigned body\r\n"
    b"--SIG\r\nContent-Type: application/pkcs7-signature; name=smime.p7s\r\n"
    b"Content-Transfer-Encoding: base64\r\n\r\nAAAA\r\n--SIG--\r\n"
)


def _stored_cases(session: Session) -> dict[str, int]:
    """The drafts of Alice the snapshot must be equivalent for, by what makes each of them
    different: the mid of each."""
    cases: dict[str, int] = {}
    cases["current"] = _deliver_draft(
        session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]), bcc=(DAN,)
    )
    stale = _deliver_draft(
        session,
        ALICE,
        _mime(
            stamped=True,
            photos=[("a.jpg", 20_000)],
            headers=(
                ("X-Uniform-Type-Identifier", "com.apple.mail-draft"),
                ("In-Reply-To", "<orig@example.net>"),
                ("References", "<a@example.net> <orig@example.net>"),
                ("Importance", "high"),
            ),
        ),
        bcc=(DAN,),
    )
    update_item(session, _item(session, ALICE, stale), subject="Edited, so recomposed")
    cases["edited since"] = stale
    # an attachment CreateAttachment added after the MIME was stored, a subject edited as well
    added = _deliver_draft(session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]))
    add_attachment(
        session,
        _item(session, ALICE, added),
        Attachment(
            name="added.pdf",
            content_type="application/pdf",
            content_id="cid-1",
            content_location="http://example.com/added.pdf",
            is_inline=True,
            content=b"%PDF-1.4 added",
            size=14,
        ),
    )
    update_item(session, _item(session, ALICE, added), subject="Added a file")
    cases["attachment added"] = added
    # ... and one attached the way CreateAttachment does it (the MIME is rewritten with the file),
    # then edited, so that the rows are what is composed
    attached = _deliver_draft(session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]))
    attach_to_draft(
        session,
        _mailbox(session, ALICE),
        _item(session, ALICE, attached),
        Attachment(name="c.pdf", content_type="application/pdf", content=b"%PDF-1.4 c", size=10),
        touch="if_refreshed",
    )
    update_item(session, _item(session, ALICE, attached), subject="Attached, then edited")
    cases["attached over EWS"] = attached
    cases["meeting"] = _plain_mid(
        session,
        message_class="IPM.Schedule.Meeting.Request",
        subject="Sync",
        mime_blob=MEETING,
        attachments=[Attachment(name="invite.ics", content_type="text/calendar", content=b"x")],
        recipients=[Recipient(recipient_type=RecipientType.TO, email_address=CAROL)],
    )
    signed = _deliver_draft(session, ALICE, SIGNED)
    add_attachment(
        session,
        _item(session, ALICE, signed),
        Attachment(name="extra.pdf", content_type="application/pdf", content=b"%PDF", size=4),
    )
    cases["signed"] = signed
    cases["no mime"] = _plain_mid(
        session,
        subject="Gr\u00fc\u00dfe from the rows",
        body="<p>rows</p>",
        native_body_type=2,
        recipients=[
            Recipient(recipient_type=RecipientType.ORIG, email_address=ALICE, display_name="A"),
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=CAROL,
                display_name="Zo\u00eb, M\u00fcller",
            ),
            Recipient(recipient_type=RecipientType.BCC, email_address=DAN),
        ],
        attachments=[Attachment(name="r.bin", content_type="application/x-r", content=b"\x00\x01")],
        properties=[
            ItemProperty(prop_key="ews:msg:Importance", prop_type=0x1F, value_text="High"),
            ItemProperty(
                prop_key="ews:msg:IsReadReceiptRequested", prop_type=0x1F, value_text="true"
            ),
        ],
    )
    cases["contact"] = _plain_mid(session, message_class="IPM.Contact", subject="Pat")
    return cases


def _plain_mid(session: Session, **fields: Any) -> int:
    mailbox = _mailbox(session, ALICE)
    folder = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
    assert folder is not None
    return create_item(session, folder=folder, **fields).mid


@pytest.mark.parametrize("relay_meetings", [True, False], ids=["EWS", "web"])
@pytest.mark.parametrize(
    "case",
    [
        "current",
        "edited since",
        "attachment added",
        "attached over EWS",
        "meeting",
        "signed",
        "no mime",
        "contact",
    ],
)
def test_the_transient_item_gives_the_same_bytes_as_the_stored_one(
    plain: sessionmaker[Session], case: str, relay_meetings: bool
) -> None:
    """``outgoing_mime`` of the change made from the snapshot is that of the stored item: a draft
    whose MIME is current (relayed as stored), one edited since (recomposed from its rows), one
    with a file added by CreateAttachment (the rows past the MIME's own), a meeting draft (relayed
    as it is with ``relay_meetings``, unsendable without), a signed message (never recomposed),
    one with no MIME at all and a contact."""
    with session_scope(plain) as session:
        mid = _stored_cases(session)[case]
    with session_scope(plain) as session:
        real, copy = _both(session, ALICE, mid, relay_meetings=relay_meetings)
    assert copy == real
    if case == "contact" or (case == "meeting" and not relay_meetings):
        assert real is None
    else:
        assert real is not None
    if case == "edited since":
        assert real is not None and b"Edited, so recomposed" in real
    if real is not None and case in ("current", "signed", "meeting"):
        with session_scope(plain) as session:
            assert real == _item(session, ALICE, mid).mime_blob, "relayed exactly as stored"


@pytest.mark.parametrize(
    "case",
    [
        "current",
        "edited since",
        "attachment added",
        "attached over EWS",
        "meeting",
        "signed",
        "no mime",
    ],
)
def test_prepare_send_of_the_transient_item_is_that_of_the_stored_one(
    plain: sessionmaker[Session], case: str
) -> None:
    """The whole of steps 1-4 (the bytes, the header limits, the gate, the envelope) on the item
    made from the snapshot: the same bytes, the same envelope, the same meeting flag."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS

    with session_scope(plain) as session:
        mid = _stored_cases(session)[case]
    results = []
    with session_scope(plain) as session:
        mailbox = _mailbox(session, ALICE)
        item = _item(session, ALICE, mid)
        transient = outgoing.draft_from_snapshot(outgoing.read_draft_snapshot(session, item))
        for target_mailbox, target in ((mailbox, item), (transient.folder.mailbox, transient)):
            with same_boundaries():
                prepared = outgoing.prepare_send(
                    target_mailbox,
                    target,
                    header_limits=DEFAULT_LIMITS,
                    identity_gate=lambda raw: raw,
                    relay_meetings=True,
                    header_only=False,
                )
            results.append((prepared.take_raw(), prepared.recipients, prepared.meeting))
    assert results[0] == results[1]


def test_the_snapshot_is_plain_data_with_everything_a_send_reads(
    plain: sessionmaker[Session],
) -> None:
    with session_scope(plain) as session:
        mid = _deliver_draft(
            session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]), bcc=(DAN,)
        )
        add_attachment(
            session,
            _item(session, ALICE, mid),
            Attachment(
                name="b.pdf",
                content_type="application/pdf",
                content_id="c",
                content=b"%PDF",
                size=4,
            ),
        )
        session.add(
            ItemProperty(
                item_id=_item(session, ALICE, mid).id,
                prop_key="ews:msg:Importance",
                prop_type=0x1F,
                value_text="High",
            )
        )
    with session_scope(plain) as session:
        item = _item(session, ALICE, mid)
        snapshot = outgoing.read_draft_snapshot(session, item)
        expected = (item.id, item.mid, item.change_number, item.mime_blob, item.body)
    # The session is closed: nothing in the snapshot is a lazy attribute of it.
    assert isinstance(snapshot, outgoing.DraftSnapshot)
    assert (
        snapshot.item_id,
        snapshot.mid,
        snapshot.change_number,
        snapshot.mime_blob,
        snapshot.body,
    ) == expected
    assert snapshot.message_class == "IPM.Note" and snapshot.folder_role == "drafts"
    assert snapshot.owner_address == ALICE
    assert snapshot.mime_blob is not None and snapshot.body
    assert [(r.recipient_type, r.email_address) for r in snapshot.recipients] == [
        (int(RecipientType.ORIG), ALICE),
        (int(RecipientType.TO), CAROL),
        (int(RecipientType.CC), BOB),
        (int(RecipientType.BCC), DAN),
    ]
    assert [a.name for a in snapshot.attachments] == ["a.jpg", "b.pdf"]
    assert all(a.content for a in snapshot.attachments), "the deferred content was loaded"
    assert [a.attach_number for a in snapshot.attachments] == [0, 1]
    assert [(p.prop_key, p.value_text) for p in snapshot.properties] == [
        ("ews:msg:Importance", "High")
    ]

    def walk(value: object) -> Iterator[object]:
        yield value
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            for field in dataclasses.fields(value):
                yield from walk(getattr(value, field.name))
        elif isinstance(value, tuple):
            for entry in value:
                yield from walk(entry)

    for part in walk(snapshot):
        assert not isinstance(part, DeclarativeBase), "an ORM object in the snapshot"
        assert (
            part is None
            or isinstance(part, str | int | bool | bytes | tuple)
            or (dataclasses.is_dataclass(part))
        ), type(part)
    hash(snapshot)  # (immutable all the way down)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.subject = "changed"  # ty: ignore[invalid-assignment]


async def test_the_snapshot_is_read_through_a_read_only_session(world: World) -> None:
    """The read step's session can only read: the snapshot loads the deferred columns (the MIME, the
    body and each attachment's content) through it, and nothing is written."""
    mid, _ref_ = _draft(world, _mime(photos=[("a.jpg", 40_000)]))
    with world.read_factory() as session:
        snapshot = outgoing.read_draft_snapshot(session, _item(session, ALICE, mid))
        assert not session.new and not session.dirty and not session.deleted
    assert snapshot.mime_blob and snapshot.attachments[0].content


def test_the_transient_item_belongs_to_no_session_and_shares_the_bytes(
    plain: sessionmaker[Session],
) -> None:
    with session_scope(plain) as session:
        mid = _stored_cases(session)["edited since"]
    with session_scope(plain) as session:
        snapshot = outgoing.read_draft_snapshot(session, _item(session, ALICE, mid))
    with no_database():
        transient = outgoing.draft_from_snapshot(snapshot)
        # The same objects a snapshot holds, not copies of them.
        assert transient.mime_blob is snapshot.mime_blob
        assert transient.attachments[0].content is snapshot.attachments[0].content
        mailbox = transient.folder.mailbox
        assert mailbox.owner.primary_address == ALICE
        assert transient.folder.special_role == "drafts"
        assert (transient.id, transient.mid, transient.change_number) == (
            snapshot.item_id,
            snapshot.mid,
            snapshot.change_number,
        )
        everything = [
            transient,
            transient.folder,
            mailbox,
            mailbox.owner,
            *transient.recipients,
            *transient.attachments,
            *transient.properties,
        ]
        for part in everything:
            assert object_session(part) is None, type(part).__name__
            assert inspect(part).transient, type(part).__name__
    assert isinstance(transient, Item)


def test_the_transient_item_is_freed_when_the_last_reference_goes(
    plain: sessionmaker[Session],
) -> None:
    """Nothing in the graph points back up, so it holds no reference cycle: the megabytes it holds
    (the MIME, each file) are freed at once and not whenever the cyclic collector next runs."""
    with session_scope(plain) as session:
        mid = _stored_cases(session)["edited since"]
    with session_scope(plain) as session:
        snapshot = outgoing.read_draft_snapshot(session, _item(session, ALICE, mid))
    gc.collect()
    gc.disable()
    try:
        transient = outgoing.draft_from_snapshot(snapshot)
        mailbox = transient.folder.mailbox
        parts = [
            transient,
            transient.folder,
            mailbox,
            mailbox.owner,
            *transient.recipients,
            *transient.attachments,
            *transient.properties,
        ]
        refs = [weakref.ref(part) for part in parts]
        del transient, mailbox, parts
        assert [ref for ref in refs if ref() is not None] == []
    finally:
        gc.enable()


def test_a_transient_item_works_with_the_composers_unchanged(plain: sessionmaker[Session]) -> None:
    """The existing compose code reads the transient item as it reads a stored one."""
    from pyexchangeserver import compose

    with session_scope(plain) as session:
        cases = _stored_cases(session)
    with session_scope(plain) as session:
        for name in ("current", "edited since", "signed", "meeting", "contact"):
            item = _item(session, ALICE, cases[name])
            transient = outgoing.draft_from_snapshot(outgoing.read_draft_snapshot(session, item))
            assert compose.is_mail_note(transient) == compose.is_mail_note(item), name
            assert compose.can_recompose(transient) == compose.can_recompose(item), name
            assert compose.blob_is_current(transient) == compose.blob_is_current(item), name
            assert compose.is_unsent_note(transient) == compose.is_unsent_note(item), name
            assert compose.message_importance(transient) == compose.message_importance(item), name


def test_the_snapshot_sizes_the_message_for_its_slot(plain: sessionmaker[Session]) -> None:
    """About how large the message will be: the stored MIME, or the rows when they are more (a file
    added to a draft after its MIME was stored is in the message that goes out)."""
    with session_scope(plain) as session:
        small = _deliver_draft(session, ALICE, _mime(stamped=True))
        big = _deliver_draft(session, ALICE, _mime(stamped=True))
        add_attachment(
            session,
            _item(session, ALICE, big),
            Attachment(name="big.bin", content_type="application/x-big", content=bytes(90_000)),
        )
    with session_scope(plain) as session:
        small_item = _item(session, ALICE, small)
        big_item = _item(session, ALICE, big)
        small_snapshot = outgoing.read_draft_snapshot(session, small_item)
        big_snapshot = outgoing.read_draft_snapshot(session, big_item)
        assert small_snapshot.wire_size == len(small_item.mime_blob or b"")
        assert big_snapshot.wire_size >= 90_000 * 4 // 3 > len(big_item.mime_blob or b"")


# -- the envelope of a web send ----------------------------------------------------------------


def _sj(text: str) -> bytes:
    return text.encode("shift_jis")


def _legacy_message() -> bytes:
    """A message whose header lines are raw Shift-JIS and whose text part says so: the To list names
    three recipients, the second ending in 表 (95 5C: a backslash when read as Windows-1252, which
    escapes the quote that ends the name), so read from the header block alone it is two recipients
    and a piece of junk."""
    kana = _sj("ｱｲｳ")
    names = b'"%b" <c1@example.jp>, "%b" <a1@example.jp>, "%b" <b1@example.jp>' % (
        kana,
        _sj("表"),
        _sj("鈴木"),
    )
    base = EmailMessage(policy=policy.default.clone(linesep="\r\n"))
    base.set_content("こんにちは\n", charset="shift_jis")
    base.add_attachment(
        random.Random(9).randbytes(50),
        maintype="application",
        subtype="octet-stream",
        filename="a.bin",
    )
    lines = b"From: " + _sj("田中") + b" <sender@example.jp>\r\n" + b"To: " + names + b"\r\n"
    return lines + base.as_bytes()


def test_the_envelope_of_a_web_send_reads_a_legacy_header_block_as_the_whole_message_does() -> None:
    """``envelope_addresses(..., header_only=True)`` (the web's Send) read ``parse_message(
    header_section(raw))``, the defect ``parse_header_block`` exists for: a draft whose stored MIME
    has raw legacy-charset headers got a junk envelope. It now reads the header block the way the
    whole message is read (the block alone only where it is ASCII or UTF-8)."""
    raw = _legacy_message()
    item = Item(mime_blob=raw, recipients=[])
    whole = outgoing.envelope_addresses(item, raw, header_only=False)
    assert whole == ["c1@example.jp", "a1@example.jp", "b1@example.jp"]
    assert outgoing.envelope_addresses(item, raw, header_only=True) == whole


def test_the_envelope_of_a_web_send_still_reads_only_the_header_block_when_it_can() -> None:
    """The point of ``header_only``: a megabyte message is not parsed whole (every attachment
    decoded) for its recipients when its header block is ASCII or UTF-8."""
    raw = _mime(photos=[("p.jpg", PHOTO)], bcc="z@x.example")
    item = Item(
        mime_blob=raw,
        recipients=[
            Recipient(recipient_type=RecipientType.BCC, email_address=DAN, display_name="")
        ],
    )
    with lock_probe() as probe:
        found = outgoing.envelope_addresses(item, raw, header_only=True)
    assert found == [CAROL, BOB, "z@x.example", DAN]
    probe.assert_whole_parses(0)


# --------------------------------------------------------------------------- #
# 7. Old versus new: the same drafts, sent inline and through the transport
# --------------------------------------------------------------------------- #

#: A Date, a Message-ID and the random boundary of a composed message are made at the time of the
#: send: the wire bytes of two runs differ in those alone.
_MASKS = (
    (re.compile(r"(?im)^Date:.*$"), "Date: <date>"),
    (re.compile(r"(?im)^Message-ID: <\d+\.\d+\.\d+@"), "Message-ID: <stamped@"),
    (re.compile(r"={5,}\d{10,}=="), "=BOUNDARY="),
)


def _mask(raw: bytes) -> str:
    text = raw.decode("latin-1")
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def _stable(prop: ItemProperty) -> str | None:
    """A property's value, but for the ones made up at the time of the send (the UID of the meeting
    that the Sent copy of a meeting request becomes)."""
    return "<made up>" if prop.prop_key == "eas:Calendar:UID" else prop.value_text


def _outcome(factory: sessionmaker[Session]) -> list[Any]:
    """Everything a client could see of the sends: the queue and every item of every mailbox, as
    plain data (the times and the sizes the server makes at the time of the send left out)."""
    found: list[Any] = []
    with session_scope(factory) as session:
        owners = {m.id: m.owner.primary_address for m in session.scalars(select(Mailbox))}
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            assert row.mailbox_id is not None
            found.append(
                (
                    "outbound",
                    owners[row.mailbox_id],
                    row.envelope_from,
                    row.envelope_to,
                    str(row.state),
                    row.client_id,
                    _mask(row.mime_blob),
                )
            )
        for item in session.scalars(select(Item).order_by(Item.id)):
            folder = session.get(Folder, item.folder_id)
            assert folder is not None
            stamped = re.sub(r"^<\d+\.\d+\.\d+@", "<stamped@", item.internet_message_id or "")
            found.append(
                (
                    "item",
                    owners[item.mailbox_id],
                    folder.special_role or folder.display_name,
                    item.message_class,
                    item.subject,
                    item.is_read,
                    item.native_body_type,
                    item.body,
                    stamped,
                    sorted(
                        (int(r.recipient_type), r.email_address, r.display_name)
                        for r in item.recipients
                    ),
                    [
                        (
                            a.attach_number,
                            a.name,
                            a.content_type,
                            a.content_id,
                            a.content_location,
                            a.is_inline,
                            a.size,
                            hashlib.sha256(a.content or b"").hexdigest(),
                        )
                        for a in sorted(item.attachments, key=lambda a: a.attach_number)
                    ],
                    {p.prop_key: _stable(p) for p in item.properties},
                    _mask(item.mime_blob or b""),
                )
            )
    return found


@dataclass(frozen=True)
class Case:
    """One send to run both ways: ``seed`` makes the drafts (in either database, identically) and
    gives the ItemIds to send, in order."""

    name: str
    seed: Callable[[Session], list[str]]
    user: str = ALICE
    impersonate: str | None = None
    save: bool = True
    saved: str | None = None


def _one(
    address: str, mime: bytes, *, bcc: tuple[str, ...] = (DAN,)
) -> Callable[[Session], list[str]]:
    def seed(session: Session) -> list[str]:
        return [_ref(session, address, _deliver_draft(session, address, mime, bcc=bcc))]

    return seed


def _seed_stale(session: Session) -> list[str]:
    mid = _deliver_draft(
        session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]), bcc=(DAN,)
    )
    item = _item(session, ALICE, mid)
    item.recipients.append(
        Recipient(recipient_type=RecipientType.CC, email_address=MALLORY, display_name="Mallory")
    )
    update_item(session, item, subject="Stale blob, new subject")
    return [_ref(session, ALICE, mid)]


def _seed_rows_only(session: Session) -> list[str]:
    return [
        _ref(
            session,
            ALICE,
            _plain_mid(
                session,
                subject="Rows only",
                body="composed from the rows",
                native_body_type=1,
                recipients=[
                    Recipient(recipient_type=RecipientType.ORIG, email_address=ALICE),
                    Recipient(recipient_type=RecipientType.TO, email_address=CAROL),
                    Recipient(recipient_type=RecipientType.CC, email_address=BOB),
                    Recipient(recipient_type=RecipientType.BCC, email_address=DAN),
                ],
            ),
        )
    ]


def _seed_added_file(session: Session) -> list[str]:
    mid = _deliver_draft(session, ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)]))
    add_attachment(
        session,
        _item(session, ALICE, mid),
        Attachment(name="added.pdf", content_type="application/pdf", content=b"%PDF-1.4", size=8),
    )
    return [_ref(session, ALICE, mid)]


def _seed_meeting(from_: str = ALICE) -> Callable[[Session], list[str]]:
    def seed(session: Session) -> list[str]:
        raw = MEETING.replace(b"From: alice@example.com", f"From: {from_}".encode())
        return [
            _ref(
                session,
                ALICE,
                _plain_mid(
                    session,
                    message_class="IPM.Schedule.Meeting.Request",
                    subject="Sync",
                    mime_blob=raw,
                    recipients=[Recipient(recipient_type=RecipientType.TO, email_address=CAROL)],
                ),
            )
        ]

    return seed


def _seed_signed(session: Session) -> list[str]:
    mid = _deliver_draft(session, ALICE, SIGNED)
    add_attachment(
        session,
        _item(session, ALICE, mid),
        Attachment(name="extra.pdf", content_type="application/pdf", content=b"%PDF", size=4),
    )
    return [_ref(session, ALICE, mid)]


def _seed_contact(session: Session) -> list[str]:
    return [
        _ref(
            session,
            ALICE,
            _plain_mid(session, message_class="IPM.Contact", subject="Pat"),
        )
    ]


def _seed_batch(session: Session) -> list[str]:
    first = _ref(session, ALICE, _deliver_draft(session, ALICE, _mime(stamped=True, subject="b1")))
    nobody = _ref(
        session,
        ALICE,
        _deliver_draft(session, ALICE, _mime(stamped=True, to=None, cc=None, subject="b2")),
    )
    last = _ref(
        session, ALICE, _deliver_draft(session, ALICE, _mime(stamped=True, subject="b3", to=BOB))
    )
    return [first, "not an id", nobody, last, first]


CASES = [
    Case(
        "a Mac draft with a blind recipient",
        _one(ALICE, _mime(stamped=True, photos=[("a.jpg", 20_000)])),
    ),
    Case("the same without a stamp", _one(ALICE, _mime(photos=[("a.jpg", 20_000)]))),
    Case("no copy asked for", _one(ALICE, _mime(stamped=True)), save=False),
    Case("local recipients only", _one(ALICE, _mime(stamped=True, to=BOB, cc=MALLORY), bcc=())),
    Case(
        "local recipients only, no copy",
        _one(ALICE, _mime(stamped=True, to=BOB, cc=None), bcc=()),
        save=False,
    ),
    Case("a Bcc header only in the stored MIME", _one(ALICE, _mime(stamped=True, bcc=DAN), bcc=())),
    Case("edited since (a stale MIME)", _seed_stale),
    Case("no MIME at all", _seed_rows_only),
    Case("a file added after the MIME", _seed_added_file),
    Case("a meeting request, relayed as it is", _seed_meeting()),
    Case("a meeting request From someone else", _seed_meeting("eve@evil.example")),
    Case("a signed message", _seed_signed),
    Case("From an alias", _one(ALICE, _mime(stamped=True, from_=ALICE_ALIAS))),
    Case("From someone else", _one(ALICE, _mime(stamped=True, from_="eve@evil.example"))),
    Case("nobody to send to", _one(ALICE, _mime(stamped=True, to=None, cc=None), bcc=())),
    Case("a contact", _seed_contact),
    Case(
        "a header block over the limit",
        _one(ALICE, _mime(stamped=True, headers=(("X-Pad", "x" * 300_000),))),
    ),
    Case("on behalf of the boss", _one(ASST, _mime(stamped=True, from_=BOSS), bcc=()), user=ASST),
    Case(
        "as the boss",
        _one(BOSS, _mime(stamped=True, from_=BOSS), bcc=()),
        user=ASST,
        impersonate=BOSS,
    ),
    Case("the copy in a named folder", _one(ALICE, _mime(stamped=True)), saved="drafts"),
    Case("a batch", _seed_batch),
]


#: case name -> the digest of the answers and of ``_outcome`` after the drafts are sent through the
#: inline path: ``send_stored_item`` in one transaction, which UpdateItem used. Recorded
#: from a verbatim copy of the old ``send_stored_item``
#: (since retired), which this file ran beside a SendItem
#: request on a twin database; the request's answers and ``_outcome`` are the same. Those of the
#: drafts that have a Date and are sent were recorded again when such a draft got the time it is
#: sent for its Date.
GOLDEN_INLINE: dict[str, str] = {
    "a Mac draft with a blind recipient": "3e058035f1d4c700c5afccd3",
    "the same without a stamp": "0213c5ea8ac111ae3e43e6d4",
    "no copy asked for": "f5937e6df3c89f9e840d0c97",
    "local recipients only": "defda4e64c78170541521363",
    "local recipients only, no copy": "102171741dd29ce6ccb76853",
    "a Bcc header only in the stored MIME": "4ec75f7959747f63b2f89b7a",
    "edited since (a stale MIME)": "5d2edd9e9752d4229d3ae3c6",
    "no MIME at all": "ec5323d28f4fe61b1d80f07a",
    "a file added after the MIME": "a40254b2478dd01da7af98e3",
    "a meeting request, relayed as it is": "84d21429d4d90cee38a8b7c2",
    "a meeting request From someone else": "7cef9c7faf03406092960596",
    "a signed message": "1cfcf280e5937956d1cf1596",
    "From an alias": "55718537277689157f10bfee",  # (the alias address changed in the input)
    "From someone else": "c132941dcf929edfe7c080ee",
    "nobody to send to": "6abf049f81b6fb4032c51845",
    "a contact": "c18ad10a43cbcf950fb03942",
    "a header block over the limit": "fef1d1c2d67bb2cc5b1cc1ea",
    "on behalf of the boss": "8aa24e0aa5217936a9169577",
    "as the boss": "014537c3d9399c4847b2be8f",
    "the copy in a named folder": "375da53089c3cf4a37045650",
    "a batch": "9837d2d23ba7af12cbfda699",
}


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_a_senditem_leaves_what_the_inline_send_leaves(world: World, case: Case) -> None:
    """The drafts sent through a SendItem request leave the answers, the queue, the wire bytes, the
    Sent copies, the copies for the local recipients and the drafts left over that
    ``send_stored_item`` in a transaction (UpdateItem's path as it was before it was prepared) left:
    ``GOLDEN_INLINE``, a digest of them for each case, recorded from that path. Only the time of
    the send, and what is made from it (a Date, a stamped Message-ID, a boundary), differ, and are
    left out of ``_outcome``."""
    with session_scope(world.factory) as session:
        ids = case.seed(session)

    messages = await _send_all(
        world,
        *ids,
        save=case.save,
        saved=_saved_in(case.saved) if case.saved else "",
        user=case.user,
        header_xml=_impersonating(case.impersonate) if case.impersonate else "",
    )

    seen = ([_code(m) for m in messages], _outcome(world.factory))
    assert hashlib.sha256(repr(seen).encode()).hexdigest()[:24] == GOLDEN_INLINE[case.name]
