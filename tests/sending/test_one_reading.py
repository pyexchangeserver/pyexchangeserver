"""One reading per message, shared by every step of a send.

Before this a send still parsed the whole message four to eight times (EAS SendMail 6,
SmartReply 6, EWS CreateItem 4, the web's Send 6 at 1 MiB of photos): the header and structure
check, the "is it a message at all" look, the reading for the recipients, the envelope's own
reading in ``_prepare_for_transmission`` and the two readings of the copy that is stored
(``parse_message`` and the iMIP probes). Now a message is read ONCE (``content.reading``): by the
structure check that already walks it, which keeps what it reads; every other step takes what it
needs from that reading, and a copy that differs from the message only in its header block (the
identity gate's From and Sender, the Bcc strip, the Date and Message-ID stamps, the threading
stamp, an inbound stamp) is the same reading with that copy's own final header block. These tests
pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* the parses of every send path, at 1 MiB and 8 MiB of photos (``PATHS``), with the site of each
  in a failure; the CPU and the memory (``tracemalloc``) of each, which do not rise, and fall;
* the bytes: the rows of every copy and the wire message of every path, against what the code
  before the change stored (the digests of ``GOLDEN``, recorded by running ``one_reading_scenarios``
  on it with ``PYX_GOLDEN_DIR``), over a corpus: a plain note, nine photos, HTML with inline
  images, a calendar request and a cancel, a winmail.dat, a header edit (a Bcc, no Date, no
  Message-ID), bare LF and lone CR, a long folded header, one at the structure limits and one past
  them (the refusal);
* the reading: a copy's reading made from the first reading is the reading a fresh
  ``prepare_delivery`` of the copy's bytes makes, over a corpus and every header edit a send makes;
  and where that cannot be shown (a body whose line ends were made CRLF, a header word that was
  defanged, a change of a ``Content-*`` field) the copy is read in full, and counted;
* the refusals: the structure and limit check made by the reading is the check, with the same
  errors at the same limits, over a corpus at the limits and past them;
* the copies of a submission (point 4): a header edit of a message that is not CRLF and a stamp
  are one copy; a rule's inline forward and a SmartForward without a Date and a Message-ID each
  stay under 3 x the message; the files of a pending send are let go of once it is composed; a
  redirect and a forward as an attachment are one copy and a tree of the structure;
* the shape of one large file (36 MiB on 587, 35 MiB in the web's Send): the lines of a base64
  attachment are decoded as they arrive (``headerguard._Runs``), and the web's draft is rewritten
  from its skeleton, so neither is held as the text it is.

Names the change adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import json
import os
import random
import re
import time
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.security import hash_password
from pyexchangeserver.slotsteps import Steps
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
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
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from write_lock_probe import LockProbe, lock_probe

MIB = 1 << 20
KIB = 1 << 10
CRLF = b"\r\n"
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
DORA = "dora@example.com"
SENDER = "olivia@remote.example"
PASSWORD = "pw"  # noqa: S105 - test fixture value, not a real credential
SRS_SECRET = "item-2-07-srs-secret"  # noqa: S105 - test fixture value
SRS_DOMAIN = "example.com"

#: The two sizes of the table: MiB of photos, as the harness counts them.
SIZES = (1, 8)

#: Argon2 is slow on purpose and every test seeds accounts: they share one hash of the password.
_PW_HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


# --------------------------------------------------------------------------- #
# Where the numbers go
# --------------------------------------------------------------------------- #

#: ``PYX_PARSE_TABLE=<file>`` appends a JSON line for every path the tests below run: the path, the
#: size, the whole-message parses (each with its site), the serializations and decodes, and the
#: CPU seconds. The table of the report is made from it, before and after the change.
TABLE = os.environ.get("PYX_PARSE_TABLE")


def _site(op: Any) -> str:
    """Where a large operation ran: its call site and the two frames above it, as
    ``file:function`` (the lines of a file change with every edit). The frames of the parse layer
    itself (``content/headerguard.py``) are left out: what a table names is who asked for the
    parse."""
    frames = [re.sub(r":\d+$", "", frame) for frame in op.stack]
    outside = [frame for frame in frames if not frame.startswith("content/headerguard.py")]
    return " < ".join((outside or frames)[:3])


def record(path: str, size: int, probe: LockProbe, cpu: float) -> None:
    if not TABLE:
        return
    row = {
        "path": path,
        "size": size,
        "parses": [{"site": _site(op), "bytes": op.size} for op in probe.whole_parses()],
        "headers_only_large": [
            {"site": _site(op), "bytes": op.size} for op in probe.parses() if op.headers_only
        ],
        "serializations": [
            {"site": _site(op), "how": op.how, "bytes": op.size} for op in probe.serializations()
        ],
        "decodes": len(probe.decodes()),
        "cpu": round(cpu, 3),
    }
    with open(TABLE, "a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def photos_message(
    size: int,
    *,
    photos: int = 8,
    to: str = f"{BOB}, {CAROL}",
    cc: str | None = None,
    bcc: str | None = None,
    sender: str = ALICE,
    subject: str = "Photos",
    seed: int = 1,
    stamped: bool = True,
    html: bool = False,
) -> bytes:
    """A phone-like message of about ``size`` bytes: CRLF headers, a note and ``photos`` base64
    parts of random bytes (they do not compress, like JPEGs), 76 characters to a line. ``stamped``:
    with the Date and Message-ID a phone writes (the server then stamps nothing); ``bcc``: a Bcc
    header, which the server strips from the wire copy."""
    rng = random.Random(seed)
    head = f"From: Alice <{sender}>\r\nTo: {to}\r\n"
    if cc:
        head += f"Cc: {cc}\r\n"
    if bcc:
        head += f"Bcc: {bcc}\r\n"
    head += f"Subject: {subject}\r\n"
    if stamped:
        head += f"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <m{seed}@example.com>\r\n"
    head += 'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B0"\r\n\r\n'
    note = (
        "Content-Type: text/html; charset=utf-8\r\n\r\n<p>Photos attached.</p>\r\n"
        if html
        else "Content-Type: text/plain; charset=utf-8\r\n\r\nPhotos attached.\r\n"
    )
    head += "--B0\r\n" + note
    each = max(0, ((size - len(head)) // photos - 220) * 3 // 4)
    parts = [
        (
            "--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
            f'Content-Disposition: attachment; filename="p{n}.jpg"\r\n\r\n'
        ).encode()
        + base64.encodebytes(rng.randbytes(each)).replace(b"\n", b"\r\n")
        for n in range(photos)
    ]
    return head.encode() + b"".join(parts) + b"--B0--\r\n"


# --------------------------------------------------------------------------- #
# The world
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]


def make_world(tmp_path: Path, *, extra: tuple[str, ...] = ()) -> World:
    url = f"sqlite+pysqlite:///{tmp_path / 'one.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (ALICE, BOB, DORA, *extra):
            create_user(session, address, PASSWORD, display_name=address.split("@")[0].title())
    read_engine = create_read_only_engine(url)
    return World(engine, factory, read_engine, create_read_session_factory(read_engine))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = make_world(tmp_path)
    try:
        yield made
    finally:
        made.read_engine.dispose()
        made.engine.dispose()


def mailbox_of(session: Session, address: str = ALICE) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def store(world: World, raw: bytes, role: SpecialFolder, address: str = ALICE) -> Item:
    """``raw`` delivered into ``address``'s ``role`` folder, in its own transaction."""
    with session_scope(world.factory) as session:
        item = deliver(session, mailbox_of(session, address), raw, folder_role=role, hooks=False)
        session.flush()
        session.expunge(item)
        return item


def ews_id(world: World, item: Item) -> str:
    return encode_item_id(item.mailbox_id, item.mid)


def forward_rule(
    world: World,
    address: str = BOB,
    *,
    action: str = "forward",
    to: str = DAN,
) -> None:
    """``address``'s Inbox rule: forward (inline), ``forwardAsAttachment`` or ``redirect`` what
    arrives to ``to``."""
    with session_scope(world.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=mailbox_of(session, address).id,
                rule_id=uuid4().hex,
                display_name="rule",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{action: [to]}]),
            )
        )
        session.flush()


# --------------------------------------------------------------------------- #
# The send paths. A maker does what comes before the count (the warm-up send, the request built and
# encoded, the draft saved) and returns the send itself, a coroutine to run under the probe.
# --------------------------------------------------------------------------- #

EWS_HEADERS = {
    "Authorization": "Basic " + base64.b64encode(f"{ALICE}:{PASSWORD}".encode()).decode(),
    "Content-Type": "text/xml",
}
EAS_HEADERS = {
    "Authorization": "Basic " + base64.b64encode(f"{ALICE}:{PASSWORD}".encode()).decode(),
    "Content-Type": "application/vnd.ms-sync.wbxml",
}


@dataclass
class Rig:
    """What a path's maker is given: the world, the EAS / EWS client, the size in MiB of photos."""

    world: World
    client: TestClient | None
    mib: int
    n: int = 0

    def next_id(self) -> str:
        self.n += 1
        return f"c-{self.n}"


@dataclass
class Send:
    """A send ready to be made: ``run`` makes it; ``message`` is the length of the message the
    memory is measured against (the one the client handed over, or the one the server composed)."""

    run: Callable[[], Awaitable[None]]
    message: int


def _eas_request(command: str, request: WbxmlElement) -> tuple[str, bytes]:
    from urllib.parse import quote

    from pyexchangeserver.eas.query import EasQuery, build_base64_query
    from pyexchangeserver.eas.transport import EAS_PATH
    from pyexchangeserver.eas.wbxml import encode

    query = build_base64_query(
        EasQuery(
            command=command, device_id="phone-1", device_type="iPhone", protocol_version="16.1"
        )
    )
    return f"{EAS_PATH}?{quote(query, safe='')}", encode(request)


def _compose_request(
    command: str, raw: bytes, client_id: str, *, source: Item | None = None
) -> tuple[str, bytes]:
    request = WbxmlElement("ComposeMail", command)
    request.add(WbxmlElement("ComposeMail", "ClientId", text=client_id))
    if source is not None:
        request.add(WbxmlElement("ComposeMail", "Source")).add(
            WbxmlElement("ComposeMail", "ItemId", text=str(source.mid))
        )
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
    return _eas_request(command, request)


async def _eas_post(client: TestClient, url: str, body: bytes) -> None:
    response = await client.post(url, data=body, headers=EAS_HEADERS)
    assert response.status == 200
    assert await response.read() == b"", "the send was accepted"


def _ews_body(inner: str) -> bytes:
    from pyexchangeserver.ews.soap import build_request_envelope

    return build_request_envelope(inner).encode("utf-8")


async def _ews_post(client: TestClient, body: bytes) -> None:
    from pyexchangeserver.ews.transport import EWS_PATH

    response = await client.post(EWS_PATH, data=body, headers=EWS_HEADERS)
    assert response.status == 200
    text = await response.text()
    assert "NoError" in text, text[:400]


def _create_item(raw: bytes, disposition: str, folder: str | None = None) -> bytes:
    saved = (
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        if folder
        else ""
    )
    return _ews_body(
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}<m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(raw).decode('ascii')}</t:MimeContent>"
        "</t:Message></m:Items></m:CreateItem>"
    )


def _source_note() -> bytes:
    source = EmailMessage()
    source["From"] = f"Sam <{SENDER}>"
    source["To"] = ALICE
    source["Subject"] = "Look"
    source["Message-ID"] = "<source-1@remote.example>"
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    return source.as_bytes()


def smartforward_source(world: World, size: int, *, seed: int = 40) -> Item:
    """A message with photos in Alice's Inbox: what a SmartForward attaches."""
    source = EmailMessage()
    source["From"] = f"Sam <{SENDER}>"
    source["To"] = ALICE
    source["Subject"] = "Look at these"
    source["Message-ID"] = "<source-2@remote.example>"
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    rng = random.Random(seed)
    for n in range(8):
        source.add_attachment(
            rng.randbytes(size // 8),
            maintype="image",
            subtype="jpeg",
            filename=f"IMG_{n:04d}.jpg",
        )
    return store(world, source.as_bytes(), SpecialFolder.INBOX)


def smartforward_mime(*, stamped: bool = True) -> bytes:
    """What a phone sends for a SmartForward: its own header block and the quoted text."""
    head = (
        b"From: Alice <alice@example.com>\r\nTo: bob@example.com\r\nCc: carol@remote.example\r\n"
        b"Subject: FW: Look at these\r\nMIME-Version: 1.0\r\n"
    )
    if stamped:
        head += b"Date: Mon, 26 Oct 2026 10:00:00 +0000\r\nMessage-ID: <phone-1@example.com>\r\n"
    return (
        head
        + b'Content-Type: text/plain; charset="utf-8"\r\nContent-Transfer-Encoding: 8bit\r\n'
        + "\r\nSee below, café.\r\n\r\n> original line\r\n".encode()
    )


def _smtp_session(*, auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 40000)  # ty: ignore[invalid-assignment]
    session.host_name = "client.example"
    if auth is not None:
        session.auth_data = auth
    return session


def inbound_message(
    size: int, *, to: str = BOB, seed: int = 3, calendar: bool = False, winmail: bool = False
) -> bytes:
    raw = photos_message(size, to=to, sender=SENDER, seed=seed)
    if calendar:
        invite = (
            "--B0\r\nContent-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n"
            "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:seven-1\r\nDTSTAMP:20261014T100000Z\r\nDTSTART:20261020T110000Z\r\n"
            f"DTEND:20261020T113000Z\r\nSUMMARY:Planning\r\nORGANIZER:mailto:{SENDER}\r\n"
            f"ATTENDEE:mailto:{BOB}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n--B0--\r\n"
        )
        raw = raw.replace(b"--B0--\r\n", invite.encode())
    if winmail:
        import tnef_builder as tb

        stream = tb.tnef(
            tb.file_attachment("report.pdf", b"%PDF-1.4 report"),
            tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
        )
        encoded = base64.encodebytes(stream).replace(b"\n", b"\r\n")
        raw = raw.replace(
            b"--B0--\r\n",
            b"--B0\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b'Content-Disposition: attachment; filename="winmail.dat"\r\n\r\n'
            + encoded
            + b"--B0--\r\n",
        )
    return raw


def _web_draft(
    world: World,
    mib: int,
    *,
    seed: int = 7,
    edited: bool = False,
    files: int = 8,
    each: int | None = None,
) -> tuple[Any, ...]:
    """A web draft with ``mib`` MiB of photos (``files`` of them, or ``files`` of ``each`` bytes),
    saved and uploaded through the page's own writes: ``(mailbox id, user id, DraftData, mid)``."""
    with session_scope(world.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
    data = DraftData(
        compose_id=uuid4().hex,
        sender="",
        to=(Person("", BOB), Person("", CAROL)),
        cc=(),
        bcc=(Person("", DAN),),
        subject="Photos",
        body=drafts.clean_body("<p>Photos</p>"),
    )
    with session_scope(world.factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    rng = random.Random(seed)
    each = each if each is not None else mib * MIB // files * 3 // 4
    for n in range(files):
        with session_scope(world.factory) as session:
            added = drafts.add_file(
                session,
                mailbox_id,
                saved.mid,
                name=f"IMG_{n:04d}.jpg",
                content_type="image/jpeg",
                content=rng.randbytes(each),
                change_number=None,
                cap=drafts.MAX_ATTACHMENTS_BYTES,
            )
        assert added.status == "ok"
    if edited:
        with session_scope(world.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == saved.mid))
            assert item is not None
            item.subject = "Photos (edited)"  # the rows moved on: the MIME is composed again
            session.flush()
    return mailbox_id, user_id, data, saved.mid


def _web_send_now(world: World, draft: tuple[Any, ...]) -> None:
    """The route's Send for a draft that is saved already, with its phases in the route's order:
    the read (the draft weighed), the load (the slot, then the draft), the compute, the write."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.smtp.submission import LargeMessageSlot

    mailbox_id, user_id, data, mid = draft
    with session_scope(world.read_factory) as session:
        facts = drafts.read_send(session, mailbox_id, user_id, data, mid, snapshot=False)
    assert facts.outcome is None
    slot = LargeMessageSlot()
    try:
        facts = drafts.load_send(
            world.factory, world.read_factory, mailbox_id, facts, slot, *sc.limits_argument()
        )
        assert facts.outcome is None
        prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
        del facts
        assert prepared.refusal is None, prepared.refusal
        with session_scope(world.factory) as session:
            outcome = drafts.commit_web_send(
                session, mailbox_id, user_id, data, prepared, slot=slot
            )
        assert outcome.status == "sent", outcome
    finally:
        slot.release()


Maker = Callable[[Rig], Awaitable[Send]]


async def make_eas_sendmail(rig: Rig, *, stamped: bool = True, bcc: str | None = DAN) -> Send:
    client = rig.client
    assert client is not None
    warm = photos_message(300 * KIB, photos=2, seed=9)
    await _eas_post(client, *_compose_request("SendMail", warm, rig.next_id()))
    raw = photos_message(rig.mib * MIB, bcc=bcc, stamped=stamped, seed=2)
    url, body = _compose_request("SendMail", raw, rig.next_id())
    return Send(lambda: _eas_post(client, url, body), len(raw))


async def make_eas_smartreply(rig: Rig) -> Send:
    client = rig.client
    assert client is not None
    source = store(rig.world, _source_note(), SpecialFolder.INBOX)
    warm = photos_message(300 * KIB, photos=2, seed=9, stamped=False)
    await _eas_post(client, *_compose_request("SmartReply", warm, rig.next_id(), source=source))
    raw = photos_message(rig.mib * MIB, bcc=DAN, stamped=False, seed=2)
    url, body = _compose_request("SmartReply", raw, rig.next_id(), source=source)
    return Send(lambda: _eas_post(client, url, body), len(raw))


async def make_eas_smartforward(rig: Rig, *, stamped: bool = False) -> Send:
    client = rig.client
    assert client is not None
    warm = smartforward_source(rig.world, 300 * KIB)
    await _eas_post(
        client,
        *_compose_request("SmartForward", smartforward_mime(stamped=stamped), "w", source=warm),
    )
    source = smartforward_source(rig.world, rig.mib * MIB, seed=41)
    url, body = _compose_request(
        "SmartForward", smartforward_mime(stamped=stamped), rig.next_id(), source=source
    )
    # the merged message: the client's text and the source's photos as base64
    merged = rig.mib * MIB * 4 // 3
    return Send(lambda: _eas_post(client, url, body), merged)


async def make_ews_createitem(rig: Rig, disposition: str) -> Send:
    client = rig.client
    assert client is not None
    await _ews_post(client, _create_item(photos_message(300 * KIB, photos=2, seed=9), disposition))
    raw = photos_message(rig.mib * MIB, bcc=DAN, seed=2)
    body = _create_item(raw, disposition)
    return Send(lambda: _ews_post(client, body), len(raw))


async def make_ews_pair(rig: Rig) -> Send:
    """The Mac sends twice: CreateItem SendOnly, then a SaveOnly copy of the same MIME
    into Sent Items."""
    client = rig.client
    assert client is not None
    warm = photos_message(300 * KIB, photos=2, seed=9)
    await _ews_post(client, _create_item(warm, "SendOnly"))
    await _ews_post(client, _create_item(warm, "SaveOnly", folder="sentitems"))
    raw = photos_message(rig.mib * MIB, seed=2)
    first, second = _create_item(raw, "SendOnly"), _create_item(raw, "SaveOnly", "sentitems")

    async def run() -> None:
        await _ews_post(client, first)
        await _ews_post(client, second)

    return Send(run, len(raw))


async def make_ews_senditem(rig: Rig, *, edited: bool = False) -> Send:
    client = rig.client
    assert client is not None

    def request(raw: bytes) -> bytes:
        draft = store(rig.world, raw, SpecialFolder.DRAFTS)
        if edited:
            with session_scope(rig.world.factory) as session:
                row = session.get(Item, draft.id)
                assert row is not None
                row.subject = "Photos (edited)"  # the rows moved on: the MIME is composed again
                session.flush()
        return _ews_body(
            '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
            f'<t:ItemId Id="{ews_id(rig.world, draft)}"/></m:ItemIds></m:SendItem>'
        )

    await _ews_post(client, request(photos_message(300 * KIB, photos=2, seed=9)))
    raw = photos_message(rig.mib * MIB, seed=2)
    body = request(raw)
    return Send(lambda: _ews_post(client, body), len(raw))


async def _smtp_send(world: World, port: str, raw: bytes) -> None:
    handler = (
        MsaHandler(world.factory, read_factory=world.read_factory)
        if port == "587"
        else InboundHandler(world.factory, read_factory=world.read_factory)
    )
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB, CAROL]
    envelope.content = raw
    reply = await handler.handle_DATA(None, _smtp_session(auth=ALICE), envelope)  # ty: ignore[invalid-argument-type]
    assert reply == "250 Message accepted for delivery", reply


async def make_smtp(rig: Rig, port: str) -> Send:
    await _smtp_send(rig.world, port, photos_message(300 * KIB, photos=2, seed=9))
    raw = photos_message(rig.mib * MIB, bcc=DAN, seed=2)
    return Send(lambda: _smtp_send(rig.world, port, raw), len(raw))


async def _inbound_send(world: World, raw: bytes, rcpts: tuple[str, ...]) -> None:
    handler = InboundHandler(
        world.factory,
        read_factory=world.read_factory,
        config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN),
    )
    envelope = Envelope()
    envelope.mail_from = SENDER
    envelope.rcpt_tos = []
    envelope.content = raw
    session = _smtp_session()
    for address in rcpts:
        assert await handler.handle_RCPT(None, session, envelope, address, []) == "250 OK"
    reply = await handler.handle_DATA(None, session, envelope)
    assert reply == "250 Message accepted for delivery", reply


async def make_inbound(
    rig: Rig,
    *,
    rcpts: tuple[str, ...] = (BOB,),
    calendar: bool = False,
    winmail: bool = False,
    rule: tuple[str, str] | None = None,
) -> Send:
    if rule is not None:
        forward_rule(rig.world, BOB, action=rule[0], to=rule[1])
    to = ", ".join(rcpts)
    warm = inbound_message(300 * KIB, to=to, calendar=calendar, winmail=winmail)
    await _inbound_send(rig.world, warm, rcpts)
    raw = inbound_message(rig.mib * MIB, to=to, seed=4, calendar=calendar, winmail=winmail)
    return Send(lambda: _inbound_send(rig.world, raw, rcpts), len(raw))


async def make_web_send(rig: Rig, *, edited: bool = False) -> Send:
    _web_send_now(rig.world, _web_draft(rig.world, 1, seed=1, edited=edited))
    draft = _web_draft(rig.world, rig.mib, seed=2, edited=edited)
    wire = rig.mib * MIB + rig.mib * MIB // 3
    return Send(lambda: asyncio.to_thread(_web_send_now, rig.world, draft), wire)


#: path -> (its maker, the whole-message parses it makes now, and why when that is not one).
PATHS: dict[str, tuple[Maker, int]] = {
    "eas_sendmail": (make_eas_sendmail, 1),
    "eas_sendmail_unstamped": (lambda rig: make_eas_sendmail(rig, stamped=False, bcc=None), 1),
    "eas_smartreply": (make_eas_smartreply, 1),
    "eas_smartforward": (make_eas_smartforward, 1),
    "ews_sendonly": (lambda rig: make_ews_createitem(rig, "SendOnly"), 1),
    "ews_sendandsave": (lambda rig: make_ews_createitem(rig, "SendAndSaveCopy"), 1),
    # two requests, two messages: the send, and the copy filed into Sent Items
    "ews_mac_pair": (make_ews_pair, 2),
    "ews_senditem": (make_ews_senditem, 1),
    # the stored MIME is read to tell that it moved on; what is composed from the rows is a new
    # message, read once
    "ews_senditem_edited": (lambda rig: make_ews_senditem(rig, edited=True), 2),
    "smtp_587": (lambda rig: make_smtp(rig, "587"), 1),
    "smtp_25": (lambda rig: make_smtp(rig, "25"), 1),
    "inbound_1": (make_inbound, 1),
    "inbound_2": (lambda rig: make_inbound(rig, rcpts=(BOB, DORA)), 1),
    "inbound_calendar": (lambda rig: make_inbound(rig, calendar=True), 1),
    "inbound_winmail": (lambda rig: make_inbound(rig, winmail=True), 1),
    "rule_forward_remote": (lambda rig: make_inbound(rig, rule=("forward", DAN)), 1),
    # the delivery's reading, and the forward's (a new message: Dora's copy is stored from it)
    "rule_forward_local": (lambda rig: make_inbound(rig, rule=("forward", DORA)), 2),
    # the delivery's reading, and the builder's parse of the original, which it nests
    "rule_forward_attachment": (
        lambda rig: make_inbound(rig, rule=("forwardAsAttachment", DAN)),
        2,
    ),
    "rule_redirect": (lambda rig: make_inbound(rig, rule=("redirect", DAN)), 1),
    "web_send": (make_web_send, 1),
    # the stored MIME is read to tell that it moved on; what is composed from the rows is a new
    # message, read once (the plain-text part and the wire message are made of its skeleton)
    "web_send_edited": (lambda rig: make_web_send(rig, edited=True), 2),
}


# --------------------------------------------------------------------------- #
# Running a path under the probe, and under tracemalloc
# --------------------------------------------------------------------------- #


async def counted(
    name: str, size: int, run: Callable[[], Awaitable[None]]
) -> tuple[LockProbe, float]:
    """``run()`` under the lock probe: its large operations, and the CPU seconds it took (the
    process's, every thread; the box's other work does not count)."""
    gc.collect()
    cpu = time.process_time()
    with lock_probe() as probe:
        await run()
    used = time.process_time() - cpu
    record(name, size, probe, used)
    return probe, used


async def peak_of(run: Callable[[], Awaitable[None]]) -> int:
    """The most Python memory ``run()`` held above what was held before it, in every thread."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        await run()
        return tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()


def _parse_report(probe: LockProbe) -> str:
    return "\n".join(f"  - {op.describe()}" for op in probe.whole_parses()) or "  (none)"


# --------------------------------------------------------------------------- #
# The table: every path at 1 MiB and 8 MiB of photos
# --------------------------------------------------------------------------- #

HTTP_PATHS = {
    "eas_sendmail",
    "eas_sendmail_unstamped",
    "eas_smartreply",
    "eas_smartforward",
    "ews_sendonly",
    "ews_sendandsave",
    "ews_mac_pair",
    "ews_senditem",
    "ews_senditem_edited",
}


@pytest_asyncio.fixture
async def rig_for(tmp_path: Path) -> AsyncIterator[Callable[[str, int], Awaitable[Rig]]]:
    """``await rig_for(path, mib)``: the world of that path (EAS and EWS served for the paths that
    are requests to them), disposed at the end."""
    made: list[tuple[World, TestClient | None]] = []

    async def build(path: str, mib: int) -> Rig:
        world = make_world(tmp_path / f"w{len(made)}" if made else tmp_path)
        client = None
        if path in HTTP_PATHS:
            app = build_eas_app(world.factory, read_factory=world.read_factory)
            add_ews_routes(app, world.factory, read_factory=world.read_factory)
            client = TestClient(TestServer(app))
            await client.start_server()
        made.append((world, client))
        return Rig(world, client, mib)

    yield build
    for world, client in made:
        if client is not None:
            await client.close()
        world.read_engine.dispose()
        world.engine.dispose()


@pytest.mark.parametrize("mib", SIZES)
@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_send_reads_its_message_once(
    path: str, mib: int, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """Each path of the change's point 1 under the lock probe: the whole-message parses it makes
    (the header block is free), with the site of each in the failure. The rows go to
    ``PYX_PARSE_TABLE`` for the report."""
    maker, expected = PATHS[path]
    rig = await rig_for(path, mib)
    send = await maker(rig)
    probe, _ = await counted(path, mib, send.run)
    probe.assert_whole_parses(expected)


def record_peak(path: str, mib: int, peak: int, message: int) -> None:
    if TABLE:
        row = {"path": path, "size": mib, "peak": peak, "message": message}
        with open(TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps({"peaks": row}) + "\n")


#: The Python memory each path held above its start at 8 MiB of photos, in multiples of its
#: message, on the code before the change (``tracemalloc``, the request built before the
#: count starts, every thread counted).
PEAK_BEFORE: dict[str, float] = {
    "eas_sendmail": 3.91,
    "eas_sendmail_unstamped": 3.91,
    "eas_smartreply": 4.91,
    "eas_smartforward": 3.24,
    "ews_sendonly": 3.17,
    "ews_sendandsave": 3.93,
    "ews_mac_pair": 2.77,
    "ews_senditem": 2.89,
    "ews_senditem_edited": 4.97,
    "smtp_587": 2.15,
    "smtp_25": 2.15,
    "inbound_1": 2.12,
    "inbound_2": 2.12,
    "inbound_calendar": 2.12,
    "inbound_winmail": 3.92,
    "rule_forward_remote": 3.79,
    "rule_forward_local": 3.89,
    "rule_forward_attachment": 5.14,
    "rule_redirect": 4.04,
    "web_send": 3.23,
    "web_send_edited": 4.55,
}


@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_send_does_not_hold_more_memory_than_it_did(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    maker, _ = PATHS[path]
    rig = await rig_for(path, 8)
    send = await maker(rig)
    peak = await peak_of(send.run)
    record_peak(path, 8, peak, send.message)
    if PEAK_BEFORE:
        before = PEAK_BEFORE[path]
        now = peak / send.message
        assert now <= before + 0.05, f"{now:.2f} x the message (before: {before:.2f} x)"


# --------------------------------------------------------------------------- #
# The bytes: what is stored and sent is what the code before the change stored and sent
# --------------------------------------------------------------------------- #

import one_reading_scenarios as sc  # noqa: E402

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on the code
#: before the change (a checkout of it), it is how ``GOLDEN`` below was made; run on any
#: version, it gives the dumps to compare when a digest differs.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: (path, shape) -> the digest of the dump of the code before the change. Those of ``ews_senditem``
#: were recorded again when a draft got the time it is sent for its Date: that field (and
#: ``date_sent``, and the blank line after the headers of a message that had none) is all that
#: differs in the dumps.
GOLDEN: dict[tuple[str, str], str] = {
    ("eas_sendmail", "499 parts (500 entities)"): "ae8809b62801e805c51cbd53",
    ("eas_sendmail", "500 parts (501 entities)"): "b342ce25901634b7d30cdc25",
    ("eas_sendmail", "8-bit headers"): "2e20cee39baaf235173755d0",
    ("eas_sendmail", "a calendar cancellation"): "1943d66145ebfb27ad3ed42d",
    ("eas_sendmail", "a calendar request"): "1943d66145ebfb27ad3ed42d",
    ("eas_sendmail", "a note with a Bcc"): "11b1964f96dd836aa3f4b79c",
    ("eas_sendmail", "a note with no Date or Message-ID"): "cba87f04759ba531873154db",
    ("eas_sendmail", "a part header over 32 KiB"): "328162d40727f0e3485cf71e",
    ("eas_sendmail", "a plain note"): "9518d971b2dc99577417f483",
    ("eas_sendmail", "a winmail.dat"): "50debe0f9836d905de039383",
    ("eas_sendmail", "a word that decodes to a line break"): "14fbcfe61f67d35c12f03cc7",
    ("eas_sendmail", "bare LF line ends"): "8ea10b79c80429ea4523c84d",
    ("eas_sendmail", "html with inline images"): "4db0fe4cacc6b6ecc7b10be9",
    ("eas_sendmail", "lone CR line ends"): "84c0f5f75997580dda71d1da",
    ("eas_sendmail", "long folded headers"): "c71720a3a03d6131e34b7c10",
    ("eas_sendmail", "nine photos"): "2f884a56d0cbe3f131bdb642",
    ("eas_sendmail", "nine photos, no Date or Message-ID"): "17242a1fc2aebe2179b61468",
    ("eas_sendmail", "one TNEF entity"): "ed69f4d66ffbede6d9c8af5e",
    ("eas_smartforward", "a note with no Date or Message-ID"): "cf20025c306a9a856f1fea22",
    ("eas_smartforward", "a plain note"): "6279defc9e2e5743d6ececae",
    ("eas_smartreply", "a note with a Bcc"): "22d9b08e548c1fb58a3c1d7f",
    ("eas_smartreply", "a note with no Date or Message-ID"): "2c96d47771a88843de83d852",
    ("eas_smartreply", "nine photos"): "e2ef3f36dec81538450bda22",
    ("eas_smartreply", "nine photos, no Date or Message-ID"): "87edd223c74ec589a514443c",
    ("ews_pair", "a note with a Bcc"): "0a27ca84ad278019fa9619f3",
    ("ews_pair", "a winmail.dat"): "24b068590553c11e8109832e",
    ("ews_pair", "nine photos"): "244bef4fedc8f64a535f7170",
    ("ews_sendandsave", "a winmail.dat"): "f77a285739c2eeda1d6c6fbb",
    ("ews_sendandsave", "bare LF line ends"): "fd56b7488a95a21d5f0f9cdb",
    # (This digest and the inbound one below were re-recorded: the message is
    # one whose every line end is a lone CR, and the copy that is stored has the line ends of its
    # header blocks written CRLF, 23 bytes more (9 in the message's own block, 14 in its parts').
    # Everything else the dump holds, the wire message, the queue, the rows and the answers, is
    # what it was: the other paths of this shape are unchanged.)
    ("ews_sendandsave", "lone CR line ends"): "514d47d4e8ddb7bc994f1cd5",
    ("ews_sendandsave", "nine photos"): "d5b6f2246cc63a60b6b42fa1",
    ("ews_sendandsave", "nine photos, no Date or Message-ID"): "9ad3f026bb309a16cd3176ff",
    ("ews_senditem", "a calendar request"): "a677959e5e8340983e557bf8",
    ("ews_senditem", "a note with a Bcc"): "1a46e6a100dbd7704fada2b9",
    ("ews_senditem", "a winmail.dat"): "2211eb561ad47b3f6f0eb025",
    ("ews_senditem", "bare LF line ends"): "8c925181245eec951d74e280",
    ("ews_senditem", "html with inline images"): "884be1c27a3e7f6f7163ab1f",
    ("ews_senditem", "long folded headers"): "5637ded6a4c116297a631c2d",
    ("ews_senditem", "nine photos"): "80546471b0fc7507426a93e8",
    ("ews_senditem_edited", "nine photos"): "f31287f905a0effe18911202",
    ("ews_sendonly", "499 parts (500 entities)"): "b696198cfbe73f6a200b7ae3",
    ("ews_sendonly", "500 parts (501 entities)"): "d551792f33bfc04fa22291ec",
    ("ews_sendonly", "8-bit headers"): "21a7fe764b3c1f659d38f57a",
    ("ews_sendonly", "a calendar cancellation"): "69ab22ca5780c4c698372b6b",
    ("ews_sendonly", "a calendar request"): "69ab22ca5780c4c698372b6b",
    ("ews_sendonly", "a note with a Bcc"): "7a017971a6831a7d0e4b7a9d",
    ("ews_sendonly", "a note with no Date or Message-ID"): "813916447e1aa952898120d8",
    ("ews_sendonly", "a part header over 32 KiB"): "839ccc588979b3f3c0c9052a",
    ("ews_sendonly", "a plain note"): "29a67d766acc111782a5ed3a",
    ("ews_sendonly", "a winmail.dat"): "69c7585e032922c8e3eaf08e",
    ("ews_sendonly", "a word that decodes to a line break"): "2d16cf4077263d5e74afedf2",
    ("ews_sendonly", "bare LF line ends"): "719c8da696b88baf6df01be3",
    ("ews_sendonly", "html with inline images"): "629799296c59f8f679fcf9fa",
    ("ews_sendonly", "lone CR line ends"): "2be05074bd905c2f637c866b",
    ("ews_sendonly", "long folded headers"): "4fce7aa508b648975c4da74a",
    ("ews_sendonly", "nine photos"): "691a4872e36bc09f65bf876b",
    ("ews_sendonly", "nine photos, no Date or Message-ID"): "3f5746edb79c9ab8f5acf65d",
    ("ews_sendonly", "one TNEF entity"): "71f4a27975c3b83a141ddcad",
    ("inbound", "499 parts (500 entities)"): "0ab9f854208813a9264ea3d1",
    ("inbound", "500 parts (501 entities)"): "b1399b2e2d7623efd021f9d6",
    ("inbound", "8-bit headers"): "870b2cb076fcfbefa4ef4a5a",
    ("inbound", "a calendar cancellation from its organizer"): "4f0819ac1da9bec8c3f66813",
    ("inbound", "a calendar request from its organizer"): "1c83c5038295c455b357efac",
    ("inbound", "a part header over 32 KiB"): "b874e015709c19181f299197",
    ("inbound", "a plain note"): "e5e3a974b593704598de8377",
    ("inbound", "a winmail.dat"): "d86c6d32f9f87d36839a9e67",
    ("inbound", "a word that decodes to a line break"): "ad849080a9001aa36623e1e9",
    ("inbound", "bare LF line ends"): "951f22cf9d51509d2fc3ba66",
    ("inbound", "html with inline images"): "b308a11a5bb3c6bafe8040fa",
    ("inbound", "lone CR line ends"): "b48d17105e6af516dd9aea9d",  # (see ews_sendandsave above)
    ("inbound", "long folded headers"): "4b14a39ec691cd2cdd8bd01d",
    ("inbound", "nine photos"): "1b77286eec85afde0dfa3855",
    ("inbound", "one TNEF entity"): "ffdf82ca4bab26d87066cfbf",
    ("inbound_two", "a calendar request from its organizer"): "0158cc58c4343ad4b90bdd2f",
    ("inbound_two", "nine photos"): "0ea3e721dbc4c2e39aa81fe7",
    ("rule_forward", "a winmail.dat"): "69e487cc9dcbd50243bdfff8",
    ("rule_forward", "html with inline images"): "070dad2a1dd5e89c984f27e4",
    ("rule_forward", "nine photos"): "4e2a6ab445af7cc5b4c1a333",
    ("rule_forward_attachment", "a plain note"): "5d932b79ab358a7dfc2eaebf",
    ("rule_forward_attachment", "nine photos"): "a363b449b3d3bbcf1e4253dc",
    ("rule_forward_local", "a plain note"): "587765a2604f6427b418ffb4",
    ("rule_forward_local", "nine photos"): "9e1750e35e111432b8730a96",
    ("rule_redirect", "a plain note"): "9a87bd5748522f16d8b4e286",
    ("rule_redirect", "bare LF line ends"): "aed365fcc29f6258dcb9b5c3",
    ("rule_redirect", "nine photos"): "4f8df9c9522992732943238a",
    ("smtp_25", "500 parts (501 entities)"): "31367643afff2034bfbc977c",
    ("smtp_25", "nine photos"): "e219445f8ea37433aca48614",
    ("smtp_587", "499 parts (500 entities)"): "19879384321d26735c08bc78",
    ("smtp_587", "500 parts (501 entities)"): "1d6832f9b190c5a4000e8661",
    ("smtp_587", "8-bit headers"): "97b379286e5c03dc846612a6",
    ("smtp_587", "a calendar cancellation"): "36402c0037924d77ff7413bc",
    ("smtp_587", "a calendar request"): "36402c0037924d77ff7413bc",
    ("smtp_587", "a note with a Bcc"): "bfe56014b7a1ab65c1933d05",
    ("smtp_587", "a note with no Date or Message-ID"): "b65335737baae6497c35c233",
    ("smtp_587", "a part header over 32 KiB"): "7a5941061400cb50cabf59c6",
    ("smtp_587", "a plain note"): "bfe56014b7a1ab65c1933d05",
    ("smtp_587", "a winmail.dat"): "5bb6bb405d5f0191a38508c3",
    ("smtp_587", "a word that decodes to a line break"): "30088390c09960a41e615b0a",
    ("smtp_587", "bare LF line ends"): "3bd6d3789614c281ec544aef",
    ("smtp_587", "html with inline images"): "32ef8647f1a71ac3a4a9d9f2",
    ("smtp_587", "lone CR line ends"): "f65de8ca20887e4e8eaf32d1",
    ("smtp_587", "long folded headers"): "031f26676ec0b4252290267d",
    ("smtp_587", "nine photos"): "e219445f8ea37433aca48614",
    ("smtp_587", "nine photos, no Date or Message-ID"): "edb7a90166eb0fe38504645e",
    ("smtp_587", "one TNEF entity"): "a52882ef9c73b4b0b803787c",
    ("web_send", "0 files"): "b063831e69979515ba2446b4",
    ("web_send", "3 files"): "b2f3dda449b461b9c39162be",
    ("web_send_edited", "3 files"): "f5843bc71ed529b401233203",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@pytest.mark.parametrize(("path", "shape"), sc.CASES, ids=[f"{p}: {s}" for p, s in sc.CASES])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path on every shape of the corpus: the wire message and the queue, the rows of every
    copy (item, recipients, attachments, properties), the answer the client got and the refusals
    logged, digested (``one_reading_scenarios.dump_world``). A shape the server refuses (past the
    structure limits) is refused with the same words."""
    result = await sc.run_case(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN, "the digests of the code before the change have not been recorded"
    assert digest == GOLDEN[(path, shape)], f"{path} / {shape}: {digest}"


# --------------------------------------------------------------------------- #
# Point 4: the copies of the submission (where a 3 x was missed)
# --------------------------------------------------------------------------- #

FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": SENDER,
}


def composing_of_a_rule_forward(world: World, raw: bytes) -> dict[str, Any]:
    """Deliver ``raw`` to Bob, whose rule forwards it, and report what the delivery's caller does
    when it composes the send the rule recorded: the traced memory above the start of the delivery
    when the composing began (``held``: what the pending send holds), its ``peak``, and, for a
    recipient with a mailbox here, what was alive when the wire copy was handed to be read
    (``alive``, with the length of that copy, ``wire``)."""
    from pyexchangeserver import pendingsend
    from pyexchangeserver.smtp import submission

    seen: dict[str, Any] = {}
    # (the composing is steps: the delivery runs `compose_pending_sends_steps`
    # after its commit, and this watches them from their first step to their end)
    compose = pendingsend.compose_pending_sends_steps
    read = submission.prepare_delivery

    def composing(*args: Any, **kwargs: Any) -> Steps[None]:
        gc.collect()
        seen["held"] = tracemalloc.get_traced_memory()[0] - seen["base"]
        tracemalloc.reset_peak()
        yield from compose(*args, **kwargs)
        seen["peak"] = tracemalloc.get_traced_memory()[1] - seen["base"]

    def reading(wire: bytes, *args: Any, **kwargs: Any) -> Any:
        gc.collect()
        seen["alive"] = tracemalloc.get_traced_memory()[0] - seen["base"]
        seen["wire"] = len(wire)
        return read(wire, *args, **kwargs)

    handler = InboundHandler(world.factory, read_factory=world.read_factory)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pendingsend, "compose_pending_sends_steps", composing)
        patch.setattr(submission, "prepare_delivery", reading)
        gc.collect()
        tracemalloc.start(1)
        try:
            seen["base"] = tracemalloc.get_traced_memory()[0]
            handler._deliver([BOB], raw, **FROM_OUTSIDE)
        finally:
            tracemalloc.stop()
    return seen


@pytest.mark.parametrize(
    ("action", "to", "which"),
    [
        ("forward", DAN, "an inline forward to a remote recipient"),
        ("forward", DORA, "an inline forward to a local one"),
        ("forwardAsAttachment", DAN, "a forward as an attachment"),
    ],
    ids=["inline-remote", "inline-local", "as-attachment"],
)
def test_the_composing_step_of_a_rules_forward_peaks_under_three_times_the_message(
    world: World, action: str, to: str, which: str
) -> None:
    """The composing step of a rule's forward of 8 MiB of photos (``compose_sends``, in the
    delivery's thread): the builder's message, the files it carries, the stamp and, for a local
    recipient, the reading of the wire copy. An inline forward peaked at 3.9 x the message here (the
    builder's message 1.05 x, the envelope's parse 1 x, the stamp and the CRLF copy of the LF-ended
    forward 2 x, the files 0.85 x); the envelope's parse is the reading's now, the line ends and the
    stamp are ONE copy, and the files are let go of once the forward is composed. A forward as an
    attachment nested the original in a tree that held it as text and wrote it out (5.2 x); its
    attachments are tokens in the tree now. The delivery's bytes are built before the count
    starts."""
    forward_rule(world, BOB, action=action, to=to)
    raw = inbound_message(8 * MIB, to=BOB, seed=4)
    seen = composing_of_a_rule_forward(world, raw)
    assert "peak" in seen, "the delivery composed nothing"
    assert seen["peak"] <= 3.0 * len(raw), (
        f"{which}: {seen['peak'] / len(raw):.2f} x the message (before: 3.9-5.2 x)"
    )


def test_the_files_of_an_inline_forward_are_let_go_of_once_it_is_composed(world: World) -> None:
    """The pending send holds the message's decoded files (0.85 x the message) for the builder, and
    after it nothing reads them: they were alive through the stamp, the reading and the commit (a
    forward of 8 MiB came to ``prepare_submission`` with 1.85 x its length alive: the message and
    the files). Now the message is what is alive."""
    forward_rule(world, BOB, action="forward", to=DORA)
    raw = inbound_message(8 * MIB, to=BOB, seed=4)
    seen = composing_of_a_rule_forward(world, raw)
    assert seen["held"] >= 0.5 * len(raw), "the pending send holds the files while it is composed"
    assert "alive" in seen, "the wire copy of a send to a local recipient is read in advance"
    assert seen["alive"] <= 1.2 * seen["wire"], (
        f"{seen['alive'] / seen['wire']:.2f} x the wire message was alive (before: 1.85 x)"
    )


def test_a_pending_send_gives_its_facts_up_once() -> None:
    """Whoever composes a recorded send takes the facts the builders read, and nothing else holds
    them afterwards: the send forgets them, and asks for them a second time is a mistake."""
    from pyexchangeserver.pendingsend import ComposeSpec, HeldFacts, PendingAction, PendingSend

    held = HeldFacts(BOB, b"From: x\r\n\r\nbody\r\n")
    send = PendingSend(1, ComposeSpec(PendingAction.FORWARD, (DAN,), 1, "token"), held)
    assert send.take_held() is held
    assert send.held is None
    with pytest.raises(ValueError, match="taken already"):
        send.take_held()


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_smartforward_with_no_date_or_message_id_peaks_under_three_times_the_message(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """A SmartForward of a source with 8 MiB of photos whose client MIME has no Date and no
    Message-ID: the server stamps the merged message, a second copy of it beside the first, and the
    envelope read it once more (3.14 x the merged message). The envelope is the reading's now, the
    merged message is let go of once the stamped copy exists, and the copy is read beside nothing
    but itself. The request is built before the count starts."""
    rig = await rig_for("eas_smartforward", 8)
    send = await make_eas_smartforward(rig, stamped=False)
    peak = await peak_of(send.run)
    assert peak <= 3.0 * send.message, (
        f"{peak / send.message:.2f} x the merged message (before: 3.24 x)"
    )


def stamped_lf_message(size: int) -> tuple[bytes, list[tuple[str, str]]]:
    """A message of ``size`` bytes with bare-LF line ends that has no Date and no Message-ID, and
    the two fields a stamp adds to it."""
    raw = photos_message(size, stamped=False, seed=6).replace(CRLF, b"\n")
    return raw, [
        ("Date", "Wed, 14 Oct 2026 10:00:00 +0000"),
        ("Message-ID", "<stamp-1@example.com>"),
    ]


def test_a_stamp_on_a_message_with_bare_lf_ends_is_one_copy_of_it() -> None:
    """Making the line ends CRLF and writing the stamp behind a new header block were two copies of
    the message (2.0 x above it at the peak: the CRLF copy, and the join of the new block and the
    body); the body is made CRLF in the pass that copies it behind the block, into a buffer of the
    size the message will be: 1.0 x and a piece. The bytes are the bytes the two copies made."""
    from pyexchangeserver.content.headeredit import crlf_endings, edit_headers

    raw, stamps = stamped_lf_message(8 * MIB)
    expected = edit_headers(crlf_endings(raw), add=stamps)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        got = edit_headers(raw, add=stamps)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert got == expected
    assert peak <= 1.25 * len(got), f"{peak / len(got):.2f} x the message (before: 2.0 x)"


def _eol(style: str, rng: random.Random) -> bytes:
    """A line end of a message whose line ends are ``style``: bare LF, lone CR, or a mix."""
    if style == "lf":
        return b"\n"
    if style == "cr":
        return b"\r"
    return rng.choice([b"\r\n", b"\n", b"\r", b"\n"])


def test_a_header_edit_in_pieces_is_the_header_edit_of_the_message_made_crlf_whole() -> None:
    """The message is made CRLF a piece at a time as it is copied behind the new header block. The
    result is what it was when the whole message was made CRLF first and then copied (the first
    piece is the whole message, and the join is the old one), whatever the line ends are (CRLF,
    bare LF, lone CR, a mix, a CR ending a piece), where the header block ends in the first piece
    or later, and how the pieces fall: the pieces are tiny here, so that every place a piece can
    end is met. (Offline, the same corpus and 9000 cases more gave the bytes the code before the
    change gave.)"""
    from pyexchangeserver.content import headeredit
    from pyexchangeserver.content.headeredit import edit_headers

    def edited(message: bytes, remove: Any, add: Any, *, first: int, piece: int) -> bytes:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(headeredit, "_FIRST_HEAD_BYTES", first)
            patch.setattr(headeredit, "_PIECE_BYTES", piece)
            return edit_headers(message, remove=remove, add=add)

    rng = random.Random(11)
    heads = [
        b"From: Alice <alice@example.com>",
        b"To: bob@example.net, Carol <carol@example.net>",
        b"Cc: dan@example.net",
        b"Bcc: eve@example.net",
        b"Subject: a long one that is folded\r\n over two lines for the test",
        b"Subject: folded with LF only\n and a tab\n\tcontinuation",
        b"MIME-Version: 1.0",
        b"Content-Type: text/plain; charset=utf-8",
        b"Resent-Bcc: frank@example.net",
    ]
    edits: list[tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = [
        ((), ()),
        ((), (("Date", "Mon, 26 Oct 2026 08:00:00 +0000"),)),
        (("Bcc", "Resent-Bcc"), ()),
        (
            ("Bcc",),
            (("Message-ID", "<new@example.org>"), ("Date", "Mon, 26 Oct 2026 08:00:00 +0000")),
        ),
    ]
    for _ in range(600):
        style = rng.choice(["lf", "cr", "mixed", "mixed", "lf"])
        block = b"".join(
            h.replace(b"\r\n", b"\n").replace(b"\n", _eol(style, rng)) + _eol(style, rng)
            for h in rng.sample(heads, rng.randint(2, 6))
        )
        body = b"".join(
            bytes(rng.choice(b"ABCDEFabcdef0123+/") for _ in range(rng.choice([0, 3, 40, 76])))
            + _eol(style, rng)
            for _ in range(rng.choice([0, 1, 20, 90]))
        )
        if rng.random() < 0.3:
            body = body.rstrip(b"\r\n")
        if rng.random() < 0.1:
            body += b"\r"
        message = block + _eol(style, rng) + body
        remove, add = rng.choice(edits)
        whole = edited(message, remove, add, first=1 << 40, piece=1 << 40)
        assert edited(message, remove, add, first=16, piece=7) == whole
        assert edited(message, remove, add, first=100, piece=64) == whole


# --------------------------------------------------------------------------- #
# The reading: a copy's reading is the reading of its bytes
# --------------------------------------------------------------------------- #


def _stamped(raw: bytes) -> bytes:
    from pyexchangeserver.content.headeredit import edit_headers

    return edit_headers(
        raw,
        remove=["Date", "Message-ID"],
        add=[("Date", "Wed, 14 Oct 2026 10:00:00 +0000"), ("Message-ID", "<stamp-1@example.com>")],
    )


def _blind_stripped(raw: bytes) -> bytes:
    from pyexchangeserver.content.headeredit import edit_headers

    return edit_headers(raw, remove=["Bcc", "Resent-Bcc"])


def _gated(raw: bytes) -> bytes:
    from pyexchangeserver.content.headeredit import edit_headers

    return edit_headers(
        raw,
        remove=["From", "Sender"],
        add=[("From", "Alice <alice@example.com>"), ("Sender", "alice@example.com")],
    )


def _threaded(raw: bytes) -> bytes:
    from pyexchangeserver.content.headeredit import edit_headers

    return edit_headers(
        raw,
        remove=["In-Reply-To", "References"],
        add=[("In-Reply-To", "<parent-1@example.com>"), ("References", "<parent-1@example.com>")],
    )


def _traced(raw: bytes) -> bytes:
    """What an inbound delivery puts in front of the message it stores."""
    return (
        b"Received: from relay.remote.example by mail.example.com;"
        b" Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        b"Authentication-Results: mail.example.com; spf=pass\r\n"
        b"Return-Path: <olivia@remote.example>\r\n"
    ) + raw


def _retyped(raw: bytes) -> bytes:
    """A change of a ``Content-*`` field: not a change of the header block alone."""
    from pyexchangeserver.content.headeredit import edit_headers

    return edit_headers(
        raw, remove=["Content-Type"], add=[("Content-Type", "application/x-retyped")]
    )


#: The header changes a send makes to a message (the identity gate, the Bcc strip, the stamps, the
#: threading stamp, an inbound delivery's trace headers) and, last, one that is not such a change.
COPY_EDITS: dict[str, Callable[[bytes], bytes]] = {
    "the identity gate": _gated,
    "the Bcc strip": _blind_stripped,
    "the Date and Message-ID stamps": _stamped,
    "the threading stamp": _threaded,
    "an inbound delivery's trace headers": _traced,
    "a change of Content-Type": _retyped,
}


def _corpus_for_copies() -> dict[str, bytes]:
    from sending.test_delivery_reading import CORPUS

    shapes = {name: make() for name, make in sc.SHAPES.items() if "parts" not in name}
    return {**CORPUS, **{f"shape: {name}": raw for name, raw in shapes.items()}}


COPY_CORPUS = _corpus_for_copies()


@contextmanager
def counting_reads() -> Iterator[list[int]]:
    """The reads (``read_tree``) made inside the block, by size."""
    from pyexchangeserver.content import reading as reading_module

    sizes: list[int] = []
    real = reading_module.read_tree

    def counting(raw: bytes, **kwargs: Any) -> Any:
        sizes.append(len(raw))
        return real(raw, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reading_module, "read_tree", counting)
        yield sizes


def _body_is_not_crlf(raw: bytes) -> bool:
    from pyexchangeserver.content.headerguard import body_offset

    body = raw[body_offset(raw) :]
    return body.count(b"\n") != body.count(CRLF) or body.count(b"\r") != body.count(CRLF)


#: The messages of the corpus whose header words decode to a line break (a copy is made of them
#: with the words defanged, and is not the message that was read with another header block).
DEFANGED = {
    "an encoded word that decodes to a line break",
    "shape: a word that decodes to a line break",
}


@pytest.mark.parametrize("edit", list(COPY_EDITS))
def test_the_reading_of_a_copy_is_the_reading_of_its_bytes(edit: str) -> None:
    """A copy of a message that differs from it in its header block (what each send path changes)
    is read from the first reading and the copy's own header block, and that is what a fresh
    ``prepare_delivery`` of the copy's bytes makes: the message (every header field, the bodies, the
    attachments), the iMIP answers, OOF's loop guard, and the received note with the files a
    winmail.dat holds. Where the copy cannot be shown to be that message with another header block
    it is read in full, and is counted: over this corpus that is a body whose line ends are not
    CRLF where the edit makes them CRLF (every edit but an inbound delivery's trace headers), a
    header word that decodes to a line break (the copy is made of the defanged words), and a change
    of a ``Content-*`` field, and nothing else."""
    from pyexchangeserver.content.reading import MessageReading
    from pyexchangeserver.delivery import prepare_delivery

    make = COPY_EDITS[edit]
    fell_back: set[str] = set()
    for name, raw in COPY_CORPUS.items():
        first = MessageReading.of(raw)
        copy = make(raw)
        fresh = prepare_delivery(copy)
        with counting_reads() as reads:
            shared = prepare_delivery(copy, reading=first)
        assert shared == fresh, f"{name}: the shared reading is not the fresh one"
        assert len(reads) <= 1
        if reads:
            fell_back.add(name)
    body_changes = {name for name, raw in COPY_CORPUS.items() if _body_is_not_crlf(raw)}
    expected = {
        "a change of Content-Type": set(COPY_CORPUS),
        "an inbound delivery's trace headers": DEFANGED,
    }.get(edit, body_changes | DEFANGED)
    assert fell_back == expected, (
        f"{edit}: read in full: {sorted(fell_back - expected)}; "
        f"shared where it should not be: {sorted(expected - fell_back)}"
    )


# --------------------------------------------------------------------------- #
# The check on the way: the same refusals at the same limits
# --------------------------------------------------------------------------- #


def nested_parts(depth: int) -> bytes:
    """``depth`` multiparts inside one another, a text part at the bottom."""
    inner = b"Content-Type: text/plain\r\n\r\nbottom\r\n"
    for level in range(depth):
        boundary = f"L{level}".encode()
        inner = (
            b'Content-Type: multipart/mixed; boundary="'
            + boundary
            + b'"\r\n\r\n--'
            + boundary
            + b"\r\n"
            + inner
            + b"\r\n--"
            + boundary
            + b"--\r\n"
        )
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n" + inner
        if depth
        else inner
    )


def part_with_fields(count: int, *, size: int = 20) -> bytes:
    """One part that has ``count`` header fields of ``size`` bytes each."""
    fields = b"".join(b"X-F%d: %s\r\n" % (n, b"v" * size) for n in range(count))
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="XX"\r\n\r\n--XX\r\n'
        + fields
        + b"Content-Type: text/plain\r\n\r\nbody\r\n--XX--\r\n"
    )


REFUSAL_SHAPES: dict[str, bytes] = {
    **{name: make() for name, make in sc.SHAPES.items()},
    "250 parts": sc.many_parts(250),
    "a message that is one text part": sc.note(),
    "nested 3": nested_parts(3),
    "nested 30": nested_parts(30),
    "nested 150": nested_parts(150),
    "nested 400": nested_parts(400),
    "nested 1200": nested_parts(1200),
    "a part with 20 fields": part_with_fields(20),
    "a part with 130 fields": part_with_fields(130),
    "a part with 3 fields of 5 KiB": part_with_fields(3, size=5000),
    "a part with a field of 40 KiB": part_with_fields(1, size=40_000),
    "a part with 70 fields of 4 KiB": part_with_fields(70, size=4000),
    "a forwarded message with 5 parts": (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="O"\r\n\r\n--O\r\n'
        b"Content-Type: message/rfc822\r\n\r\n" + sc.many_parts(5) + b"\r\n--O--\r\n"
    ),
}


def refusal_limits() -> dict[str, Any]:
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS, HeaderLimits

    return {
        "the defaults": DEFAULT_LIMITS,
        "5 entities": HeaderLimits(max_parts=5),
        "2 entities, 6 fields": HeaderLimits(max_parts=2, max_fields=6),
        "a small block": HeaderLimits(max_bytes=300, max_field_bytes=120, max_fields=8),
        "20 fields a part": HeaderLimits(max_fields=20),
        "a field of 4 KiB": HeaderLimits(max_field_bytes=4096),
        "no limits": HeaderLimits(max_bytes=0, max_field_bytes=0, max_fields=0, max_parts=0),
        "more entities than a reading keeps": HeaderLimits(max_parts=600),
        "no entity limit": HeaderLimits(max_parts=0),
    }


def what_was_refused(call: Callable[[], object]) -> tuple[Any, ...] | None:
    from pyexchangeserver.content.headerguard import MessageLimitError

    try:
        call()
    except MessageLimitError as refused:
        return (type(refused).__name__, refused.args, str(refused))
    return None


@pytest.mark.parametrize("limits_name", list(refusal_limits()))
def test_the_reading_refuses_what_the_check_refuses_at_the_same_limits(limits_name: str) -> None:
    """The structure check made on the way (``MessageReading.of(raw, limits=...)``) raises what
    ``limits.check(raw)`` raises, with the same sizes and words, and no more: over the corpus of
    shapes (one at the entity limit and one past it, a part header past its limits, parts nested to
    where the parser gives out) at limits that refuse some and not others. A message that passes is
    read as ``parse_message`` reads it."""
    from pyexchangeserver.content.mime import parse_message
    from pyexchangeserver.content.reading import MessageReading

    limits = refusal_limits()[limits_name]
    refused = passed = 0
    for name, raw in REFUSAL_SHAPES.items():
        by_check = what_was_refused(partial(limits.check, raw))
        by_reading = what_was_refused(partial(MessageReading.of, raw, limits=limits))
        assert by_reading == by_check, (
            f"{name}: the check says {by_check}, the reading {by_reading}"
        )
        if by_check is None:
            passed += 1
            assert MessageReading.of(raw, limits=limits).parsed == parse_message(raw), name
        else:
            refused += 1
    if limits_name in ("the defaults", "5 entities", "2 entities, 6 fields", "a small block"):
        assert refused and passed, "the corpus has shapes on both sides of these limits"


# --------------------------------------------------------------------------- #
# Where the reading cannot be shared: counted, and said
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("shape", ["bare LF line ends", "lone CR line ends", "CRLF line ends"])
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_a_message_whose_line_ends_are_not_crlf_is_read_a_second_time_and_it_is_said(
    shape: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A wire message has CRLF line ends: a message with bare-LF line ends is not the message the
    wire copy is, with another header block (its body is not the same bytes), so the wire copy
    cannot be read from the first reading and is read in full: two whole-message parses on 587 (the
    check and the copy), where a CRLF message is read once. The second read is logged at INFO, with
    sizes only. A message with lone-CR line ends has no blank line that ``header_section`` finds
    (it looks for LF LF and CRLF CRLF), so the header blocks of its envelope are read from the whole
    message, as they were before the change (8 whole parses then, 6 now)."""
    import logging

    raw = photos_message(1 * MIB, bcc=DAN, seed=2)
    if shape == "bare LF line ends":
        raw = raw.replace(CRLF, b"\n")
    elif shape == "lone CR line ends":
        raw = raw.replace(CRLF, b"\r")
    world = make_world(tmp_path)
    try:
        await _smtp_send(world, "587", photos_message(300 * KIB, photos=2, seed=9))
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="pyexchangeserver.content.reading"):
            probe, _ = await counted("smtp_587", 1, lambda: _smtp_send(world, "587", raw))
    finally:
        world.read_engine.dispose()
        world.engine.dispose()
    said = [r.getMessage() for r in caplog.records if "is read again" in r.getMessage()]
    if shape == "CRLF line ends":
        probe.assert_whole_parses(1)
        assert said == []
    elif shape == "bare LF line ends":
        probe.assert_whole_parses(2)
        assert len(said) == 1 and re.fullmatch(r"a message of \d+ bytes is read again.*", said[0])
        assert "@" not in said[0], "no address in the log"
    else:
        assert len(probe.whole_parses()) <= 6, _parse_report(probe)


#: The CPU seconds each path used at 8 MiB of photos on the code before the change (the
#: process's, every thread, the request built before the count starts, one run on this box, which
#: was busy: an idle box runs the same code in 60 to 80 % of them).
CPU_BEFORE: dict[str, float] = {
    "eas_sendmail": 1.06,
    "eas_sendmail_unstamped": 1.14,
    "eas_smartreply": 1.17,
    "eas_smartforward": 0.89,
    "ews_sendonly": 0.74,
    "ews_sendandsave": 1.09,
    "ews_mac_pair": 1.29,
    "ews_senditem": 1.30,
    "ews_senditem_edited": 1.45,
    "smtp_587": 0.76,
    "smtp_25": 0.72,
    "inbound_1": 0.51,
    "inbound_2": 0.62,
    "inbound_calendar": 0.52,
    "inbound_winmail": 0.71,
    "rule_forward_remote": 0.74,
    "rule_forward_local": 1.01,
    "rule_forward_attachment": 1.31,
    "rule_redirect": 0.73,
    "web_send": 1.32,
    "web_send_edited": 1.50,
}


@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_send_uses_less_cpu_than_it_did(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """The CPU of each path at 8 MiB of photos is no more than 90 % of what the code before the
    change used, as recorded (``CPU_BEFORE``): a guard, which an idle box lets the code before the
    change pass as well. What tells the code of the change from the code before it is the next test,
    which measures both in one run, and the parse counts above (measured the same session on both
    trees: the sum of the 21 paths' CPU at 8 MiB fell to 55 %)."""
    maker, _ = PATHS[path]
    rig = await rig_for(path, 8)
    send = await maker(rig)
    _, cpu = await counted(path, 8, send.run)
    assert cpu <= 0.9 * CPU_BEFORE[path], f"{cpu:.2f} s (before: {CPU_BEFORE[path]:.2f} s)"


# --------------------------------------------------------------------------- #
# A large base64 leaf is decoded where its lines arrive (point 4, the shape of one large file)
# --------------------------------------------------------------------------- #


def base64_text(data: bytes, width: int, eol: str) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    return "".join(encoded[at : at + width] + eol for at in range(0, len(encoded), width))


def leaf_of(rng: random.Random, depth: int = 0) -> str:
    """One entity of a generated message: a base64 leaf of any width, line end and size (some with
    lines before its runs and a tail after them, valid and not, some damaged), a text part with a
    base64 block pasted into it, a base64 calendar, a forwarded message or a multipart holding more
    of them."""
    width = rng.choice([76, 76, 76, 72, 64, 68, 60, 100, 8, 4])
    eol = rng.choice(["\r\n", "\r\n", "\r\n", "\n", "\r"])
    lines = rng.choice([0, 1, 5, 31, 32, 33, 60, 200, 900])
    data = rng.randbytes(max(0, lines * (width // 4) * 3 - rng.choice([0, 0, 1, 2, 7, 30])))
    kind = rng.random()
    if kind < 0.55:
        body = base64_text(data, width, eol)
        if rng.random() < 0.3:
            head = rng.choice(["", "AB\r\n", "ABCDEFGH\r\n", "A\r\n", " \r\n", "AB=\r\n"])
            tail = rng.choice(["", "A", "AB", "ABC", "ABCD", "AB==", "A===", "=", " ", "AB CD"])
            body = head + body + tail
        if rng.random() < 0.15 and body:
            at = rng.randrange(len(body))
            body = body[:at] + rng.choice([" ", "-", "=", "\t", "é", "\r\n"]) + body[at:]
        if rng.random() < 0.3:
            body = body.rstrip("\r\n")
        cte = rng.choice(["base64", "base64", "base64", "BASE64", "7bit"])
        return (
            "Content-Type: application/octet-stream; name=f.bin\r\n"
            f"Content-Transfer-Encoding: {cte}\r\nContent-Disposition: attachment\r\n\r\n{body}"
        )
    if kind < 0.7:
        body = "Hello,\r\n" + base64_text(data, width, eol) + "bye\r\n"
        return f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}"
    if kind < 0.78:
        body = base64_text(data, width, eol)
        return (
            "Content-Type: text/calendar; method=REQUEST\r\n"
            f"Content-Transfer-Encoding: base64\r\n\r\n{body}"
        )
    if kind < 0.88 and depth < 2:
        inner = leaf_of(rng, depth + 1)
        return (
            "Content-Type: message/rfc822\r\n\r\nFrom: x@example.com\r\nSubject: inner\r\n"
            f"MIME-Version: 1.0\r\n{inner}"
        )
    if kind < 0.95 and depth < 2:
        boundary = f"IN{depth}{rng.randint(0, 99)}"
        parts = "".join(f"--{boundary}\r\n{leaf_of(rng, depth + 1)}\r\n" for _ in range(2))
        pre = rng.choice(["", "preamble\r\n", base64_text(rng.randbytes(2500), 76, "\r\n")])
        post = rng.choice(["", "epilogue\r\n", base64_text(rng.randbytes(2500), 76, "\r\n")])
        close = f"--{boundary}--\r\n" if rng.random() < 0.9 else ""
        return (
            f'Content-Type: multipart/mixed; boundary="{boundary}"\r\n\r\n{pre}{parts}{close}{post}'
        )
    return "Content-Type: text/plain\r\n\r\nplain\r\n"


def generated_message(rng: random.Random) -> bytes:
    head = "From: a@example.com\r\nTo: b@example.com\r\nSubject: fuzz\r\nMIME-Version: 1.0\r\n"
    if rng.random() < 0.12:
        return (head + leaf_of(rng)).encode("utf-8", "surrogateescape")
    pre = rng.choice(["", "preamble\r\n", base64_text(rng.randbytes(3000), 76, "\r\n")])
    parts = "".join(f"--OUTER\r\n{leaf_of(rng)}\r\n" for _ in range(rng.randint(1, 5)))
    close = "--OUTER--\r\n" if rng.random() < 0.9 else ""
    post = rng.choice(["", "tail\r\n", base64_text(rng.randbytes(3000), 76, "\r\n")])
    raw = (
        f'{head}Content-Type: multipart/mixed; boundary="OUTER"\r\n\r\n{pre}{parts}{close}{post}'
    ).encode("utf-8", "surrogateescape")
    return raw.replace(b"\r\n", b"\n") if rng.random() < 0.3 else raw


@contextmanager
def runs_taken(on: bool) -> Iterator[None]:
    from pyexchangeserver.content import headerguard

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard, "RUNS_ENABLED", on)
        yield


def read_as_message(raw: bytes) -> Any:
    from pyexchangeserver.content.mime import parse_message

    try:
        return ("read", parse_message(raw))
    except Exception as exc:  # noqa: BLE001 - the same error is the same reading
        return ("raised", type(exc).__name__)


def test_the_runs_of_base64_lines_change_nothing_a_reading_makes_of_a_message() -> None:
    """A message is read the same with runs of base64 lines taken out of the stream as it arrives
    (``headerguard._Runs``) and without: every field, body and attachment, and the same error where
    the standard library meets one, over messages of every width and line end, leaves of every
    kind (a calendar, a forwarded message, a text part with a block pasted into it, a preamble and
    an epilogue that hold runs), and damaged ones. (Offline the same generator ran over 6000
    more messages.)"""
    from pyexchangeserver.content import headerguard

    rng = random.Random(21)
    taken = 0
    real = headerguard._Runs.add

    def counting(self: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal taken
        taken += 1
        return real(self, *args, **kwargs)

    for _ in range(50):
        raw = generated_message(rng)
        with runs_taken(False):
            plain = read_as_message(raw)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(headerguard._Runs, "add", counting)
            with runs_taken(True):
                shared = read_as_message(raw)
        assert shared == plain, f"a message of {len(raw)} bytes is read differently"
    # (31 runs of base64 lines once, 29 now: a part that is no text and is no base64
    # keeps its lines as a run of text lines, and the corpus has one such part, of 7bit lines that
    # look like base64, which was two runs of base64 lines)
    assert taken > 27, "the corpus has runs in it"


def test_a_run_that_is_left_in_a_message_is_a_mistake_and_the_message_is_read_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If a run's token is still in the text of a message when the parse is over (the lines could
    not be given back), the message is read again without runs, as it always was, and the reading
    is the reading: a mistake in the runs cannot become a damaged attachment."""
    import logging

    from pyexchangeserver.content import headerguard

    rng = random.Random(5)
    text = "Content-Type: text/plain; charset=utf-8\r\n\r\nHello,\r\n"
    text += base64_text(rng.randbytes(60 * 57), 76, "\r\n") + "bye\r\n"
    raw = (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="OUTER"\r\n\r\n'
        f"--OUTER\r\n{text}\r\n--OUTER\r\nContent-Type: application/octet-stream\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n"
        + base64_text(rng.randbytes(100_000), 76, "\r\n")
        + "--OUTER--\r\n"
    ).encode()
    with runs_taken(False):
        expected = read_as_message(raw)
    with pytest.MonkeyPatch.context() as patch:
        # the text part is not given its lines back
        patch.setattr(headerguard.LeanMessage, "_with_lines", lambda self, text: text)
        with caplog.at_level(logging.WARNING, logger="pyexchangeserver.content.headerguard"):
            got = read_as_message(raw)
    assert got == expected
    assert any("read whole" in record.getMessage() for record in caplog.records)


def test_a_mark_that_is_in_the_message_is_not_used() -> None:
    """The mark that stands for a run is random for each parse, and a message that holds it is
    parsed without runs: nothing in a message can be taken for a run."""
    from pyexchangeserver.content import headerguard
    from pyexchangeserver.content.headerguard import DecodedMessage

    raw = b"X" * 70_000
    assert headerguard._Runs.for_message(raw, DecodedMessage) is not None
    assert headerguard._Runs.for_message(raw, EmailMessage) is None, "only a lean parse"
    assert headerguard._Runs.for_message(b"X" * 100, DecodedMessage) is None, "only a large message"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard.secrets, "token_hex", lambda _n: "ab" * 8)
        fixed = b"\x00pyx-" + b"ab" * 8 + b"-"
        assert headerguard._Runs.for_message(b"Y" * 70_000, DecodedMessage) is not None
        assert headerguard._Runs.for_message(b"Y" * 70_000 + fixed, DecodedMessage) is None


@pytest.mark.parametrize(("lines", "taken"), [(31, 0), (32, 1)])
def test_a_run_is_thirty_two_lines_or_more(lines: int, taken: int) -> None:
    """Fewer lines than a run is are kept as lines: a small attachment is read as it always was."""
    from pyexchangeserver.content import headerguard
    from pyexchangeserver.content.reading import MessageReading

    rng = random.Random(8)
    data = rng.randbytes(lines * 57)
    filler = "".join(f"Line {n}\r\n" for n in range(9000))

    def message(pad: int) -> tuple[bytes, int]:
        head = (
            "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
            f"--B\r\nContent-Type: text/plain\r\n\r\n{filler}{'x' * pad}\r\n--B\r\n"
            "Content-Type: application/octet-stream; name=a.bin\r\n"
            "Content-Transfer-Encoding: base64\r\n\r\n"
        ).encode()
        tail = (base64_text(data, 76, "\r\n") + "--B--\r\n").encode()
        return head + tail, len(head)

    # (the leaf's lines start where a piece of the stream starts: a run is made of the lines of ONE
    # piece, 64 KiB, so a leaf that straddles two is two shorter runs)
    pad = (-message(0)[1]) % (64 * 1024)
    raw, start = message(pad)
    assert start % (64 * 1024) == 0 and len(raw) >= 64 * 1024
    count = 0
    real = headerguard._Runs.add

    def counting(self: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal count
        count += 1
        return real(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard._Runs, "add", counting)
        reading = MessageReading.of(raw)
    assert count == taken
    assert [a.content for a in reading.parsed.attachments] == [data]


def test_one_large_file_is_read_in_about_its_own_size() -> None:
    """A message of ONE large part (a 36 MiB file at 48 MiB) was held 3.6 x its size at the peak of
    its reading: a line object for each of 650 thousand lines (twice their characters), the joined
    text, and the copies the decode made. Its lines are decoded where they arrive now, and the
    peak is the bytes of the file and a piece: 1.5 x the message, and what the reading keeps is the
    file."""
    from pyexchangeserver.content.reading import MessageReading

    raw = photos_message(48 * MIB, photos=1, seed=2)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        reading = MessageReading.of(raw)
        peak = tracemalloc.get_traced_memory()[1] - base
        kept = tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()
    (attachment,) = reading.parsed.attachments
    assert len(attachment.content) == 36 * MIB - 12 or len(attachment.content) > 35 * MIB
    assert peak <= 1.7 * len(raw), f"{peak / len(raw):.2f} x the message (before: 3.64 x)"
    assert kept <= 0.8 * len(raw), f"{kept / len(raw):.2f} x the message kept"


# --------------------------------------------------------------------------- #
# The web's finalize: a draft's attachments are not held as text while it is rewritten
# --------------------------------------------------------------------------- #


def web_draft_mime(rng: random.Random, kind: str) -> bytes:
    """What the stored MIME of a draft that webmail sends can be: a text note, an HTML body alone or
    beside a plain one, with inline images, with files of any size, in any line ends."""
    message = EmailMessage()
    message["From"] = "Alice <alice@example.com>"
    message["To"] = "bob@example.com, carol@remote.example"
    message["Subject"] = "Draft " + kind
    if rng.random() < 0.2:
        message["Date"] = "Tue, 27 Oct 2026 08:00:00 +0000"
    html = "<p>Hello <b>Bob</b></p><p>café</p>"
    if kind == "text":
        message.set_content("plain words\n")
    elif kind == "html":
        message.set_content("plain\n")
        message.add_alternative(html, subtype="html")
    else:
        message.set_content(html, subtype="html")
        if kind == "related":
            image = rng.randbytes(rng.choice([300, 90_000]))
            message.add_related(image, maintype="image", subtype="png", cid="<c1>")
    if kind != "text" and rng.random() < 0.8:
        for n in range(rng.choice([1, 2, 5])):
            size = rng.choice([100, 5_000, 70_000, 300_000, 1_200_000])
            message.add_attachment(
                rng.randbytes(size),
                maintype=rng.choice(["image", "application"]),
                subtype=rng.choice(["jpeg", "pdf", "octet-stream"]),
                filename=f"f{n}.bin",
            )
    raw = message.as_bytes()
    if rng.random() < 0.5:
        raw = raw.replace(b"\n", b"\r\n")
    if rng.random() < 0.1:
        raw = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r")
    return raw


def test_a_draft_is_finalized_to_the_bytes_the_whole_tree_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wire message of a web draft (the plain-text part, the compose Message-ID and the Date
    the send stamps) is the same bytes as when the whole message was parsed into a tree that held
    every attachment as text and written out again (``one_reading_before.finalize_for_send``, then
    the stamp the send made; retired: the 40 messages together are held to
    ``GOLDEN_FINALIZED``, a digest recorded from it): over drafts of every shape, with files up to
    1.2 MiB (the runs of
    base64 lines are taken out of the tree from 64 KiB), CRLF, LF and lone-CR line ends. (Offline,
    the same corpus ran over 180 more.)

    A draft that has its plain text beside its HTML already (a phone wrote it) was given a second
    one, inside the ``multipart/alternative`` it had. It keeps its shape: the header block gets the
    two fields, and nothing else of it changes but the line ends."""
    from pyexchangeserver.smtp import submission

    now = "Mon, 26 Oct 2026 10:00:00 +0000"
    monkeypatch.setattr(submission, "format_datetime", lambda _moment: now)
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None, **_kw: f"<stamp@{domain}>")
    rng = random.Random(31)
    taken = kept = 0
    wires: list[bytes] = []
    from pyexchangeserver.content import headerguard

    real = headerguard._Runs.add

    def counting(self: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal taken
        taken += 1
        return real(self, *args, **kwargs)

    monkeypatch.setattr(headerguard._Runs, "add", counting)
    for case in range(40):
        kind = rng.choice(["text", "html", "html-only", "related", "html-only"])
        random.seed(-1 - case)  # (the boundaries the draft has)
        raw = web_draft_mime(rng, kind)
        random.seed(case)  # (the boundary the generator draws)
        got = submission.stamp_for_sender(
            drafts.finalize_for_send(raw, "<web-id@example.com>"), "alice@example.com"
        )
        if kind != "html":
            wires.append(got)
            continue
        head, _, body = b"\r\n".join(raw.splitlines()).partition(b"\r\n\r\n")
        dated = b"" if b"\r\nDate: " in head else b"\r\nDate: " + now.encode()
        stamped = head + b"\r\nMessage-ID: <web-id@example.com>" + dated
        assert got == stamped + b"\r\n\r\n" + body + b"\r\n"
        kept += 1
    assert _sha(b"\0".join(wires)) == GOLDEN_FINALIZED
    assert taken and kept, "the corpus has runs in it, and drafts that have their plain text"


@pytest.mark.parametrize(("files", "each", "bound"), [(8, MIB * 3 // 4, 2.0), (1, 35 * MIB, 2.0)])
def test_finalizing_a_draft_holds_the_message_it_makes_and_the_runs_and_no_tree(
    files: int, each: int, bound: float
) -> None:
    """The tree of a draft of 8 MiB of photos (or of one 35 MiB file) was its text, a copy of it,
    and then the message written out: 3.1 x the draft (3.8 x for the one file) above its bytes.
    Now the tree is the structure, and what is held is the runs (0.75 x) and the message made
    (1.0 x): under 2 x."""
    rng = random.Random(3)
    message = EmailMessage()
    message["From"] = "alice@example.com"
    message["To"] = "bob@example.com"
    message["Subject"] = "Photos"
    message.set_content("<p>Photos</p>", subtype="html")
    for n in range(files):
        message.add_attachment(
            rng.randbytes(each - 4096 * (files == 1)),
            maintype="image",
            subtype="jpeg",
            filename=f"p{n}.jpg",
        )
    raw = message.as_bytes().replace(b"\n", b"\r\n")
    drafts.finalize_for_send(raw, "<warm@example.com>")  # (imports, caches)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        wire = drafts.finalize_for_send(raw, "<id@example.com>")
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert len(wire) > len(raw) * 0.99
    assert peak <= bound * len(raw), f"{peak / len(raw):.2f} x the draft (before: 3.1-3.8 x)"


def test_the_wire_message_a_draft_is_written_as_is_read_from_the_skeleton_it_was_written_from() -> (
    None
):
    """With the skeleton of its stored MIME, a draft is not parsed again to be finalized, and the
    wire message is not parsed to be read: the tree is made of the skeleton, the wire message is
    written from it, and the reading of that message (the one every copy is stored from) is read
    from the skeleton as it was written. It is the reading a read of the wire message makes: the
    message, its attachments, the iMIP answers, what a copy is shown to be the same message by."""
    from pyexchangeserver.content.reading import MessageReading
    from pyexchangeserver.outgoing import Finalized

    rng = random.Random(14)
    seen = 0
    for _ in range(12):
        raw = web_draft_mime(rng, rng.choice(["html", "html-only", "related"]))
        if len(raw) < 300_000:
            raw += b""  # (small drafts have no runs: the bytes alone come back)
        stored = MessageReading.of(raw, keep=True)
        skeleton = stored.take_skeleton()
        if skeleton is None:
            continue
        with lock_probe() as probe:
            done = drafts.finalize_from_skeleton(raw, "<web-id@example.com>", skeleton)
        assert isinstance(done, Finalized) and done.reading is not None
        assert [op for op in probe.whole_parses() if op.size > 0.5 * len(raw)] == [], (
            "the draft is not parsed again: " + _parse_report(probe)
        )
        fresh = MessageReading.of(done.wire)
        assert done.reading.parsed == fresh.parsed
        assert done.reading._facts == fresh._facts
        assert done.reading.automatic == fresh.automatic
        assert done.reading.calendar() == fresh.calendar()
        seen += 1
    assert seen >= 5, "the corpus has drafts with runs in it"


def signed_draft_mime(rng: random.Random) -> bytes:
    """A draft that was signed where it was written: what is signed, and the signature after it."""
    content = web_draft_mime(rng, "html")
    crlf = b"\r\n".join(content.splitlines())
    fields, _, body = crlf.partition(b"\r\n\r\n")
    ours = b"\r\n".join(x for x in fields.split(b"\r\n") if x.startswith((b"Content-", b" ")))
    lines = [
        b"From: Alice <alice@example.com>",
        b"To: bob@example.com",
        b"Subject: Signed",
        b"MIME-Version: 1.0",
        b'Content-Type: multipart/signed; protocol="application/pkcs7-signature";',
        b' micalg=sha-256; boundary="=_signed"',
        b"",
        b"--=_signed",
        ours,
        b"",
        body,
        b"--=_signed",
        b'Content-Type: application/pkcs7-signature; name="smime.p7s"',
        b"Content-Transfer-Encoding: base64",
        b"",
        b"MIIB",
        b"--=_signed--",
        b"",
    ]
    return b"\r\n".join(lines)


@pytest.mark.parametrize("kind", ["text", "html", "signed"])
def test_a_draft_that_keeps_its_shape_is_written_from_its_skeleton_to_the_same_bytes(
    kind: str,
) -> None:
    """A draft that gets no plain text (it is text, or has one, or was signed) is its own bytes
    behind the new header block, also where they are put together from its skeleton and the message
    itself is not held any more. What was signed is there to the byte."""
    from pyexchangeserver.content.reading import MessageReading
    from pyexchangeserver.outgoing import Finalized

    rng = random.Random(23)
    given = {"message_id": "<web-id@example.com>", "date": "Mon, 26 Oct 2026 10:00:00 +0000"}
    seen = 0
    for _ in range(14):
        raw = signed_draft_mime(rng) if kind == "signed" else web_draft_mime(rng, kind)
        if kind == "text":  # (a text draft of the corpus has no files)
            message = EmailMessage()
            message["From"], message["Subject"] = "alice@example.com", "Photos"
            message.set_content("Here they are.\n")
            photo = rng.randbytes(rng.choice([90_000, 400_000]))
            message.add_attachment(photo, maintype="image", subtype="jpeg", filename="a.jpg")
            raw = message.as_bytes()
        skeleton = MessageReading.of(raw, keep=True).take_skeleton()
        if skeleton is None:
            continue
        held = [raw]
        with lock_probe() as probe:
            done = drafts.finalize_held(held, skeleton=skeleton, **given)
        assert isinstance(done, Finalized) and done.reading is not None and held == []
        assert [op for op in probe.whole_parses() if op.size > 0.5 * len(raw)] == []
        assert done.wire == drafts.finalize_for_send(raw, **given)
        _, _, body = b"\r\n".join(raw.splitlines()).partition(b"\r\n\r\n")
        assert done.wire.endswith(b"\r\n\r\n" + body + b"\r\n")
        fresh = MessageReading.of(done.wire)
        assert done.reading.parsed == fresh.parsed and done.reading._facts == fresh._facts
        assert done.reading.automatic == fresh.automatic
        assert done.reading.calendar() == fresh.calendar()
        seen += 1
    assert seen >= 5, "the corpus has drafts with runs in it"


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_one_large_file_on_587_peaks_under_three_times_the_message(tmp_path: Path) -> None:
    """The shape of a message of ONE large part (a 36 MiB file, 48 MiB on the wire)
    submitted on 587 peaked at 4.65 x the message, with 4 whole parses (the check, the envelope,
    two for the copy). It is read once, a piece of its lines at a time, and stamped once: 1.7 x."""
    world = make_world(tmp_path)
    try:
        await _smtp_send(world, "587", photos_message(300 * KIB, photos=2, seed=9))
        raw = photos_message(48 * MIB, photos=1, bcc=DAN, seed=2)
        with lock_probe() as probe:
            peak = await peak_of(lambda: _smtp_send(world, "587", raw))
    finally:
        world.read_engine.dispose()
        world.engine.dispose()
    probe.assert_whole_parses(1)
    assert peak <= 3.0 * len(raw), f"{peak / len(raw):.2f} x the message (before: 4.65 x)"


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_one_large_file_in_the_web_send_peaks_under_three_times_the_message(
    tmp_path: Path,
) -> None:
    """The web's Send of one 35 MiB file (the most a draft holds): the stored MIME is read once, for
    the decision and the check, and the plain-text part, the wire message and the reading of it are
    made of its skeleton: 2.8 x the message (the stored MIME, the file's bytes and the wire
    message), where the three parses and the tree that held the file as text came to 4.9 x."""
    world = make_world(tmp_path)
    try:
        _web_send_now(world, _web_draft(world, 1, seed=1))
        draft = _web_draft(world, 0, seed=2, files=1, each=35 * MIB - 4096)
        message = 35 * MIB * 4 // 3
        gc.collect()
        with lock_probe() as probe:
            peak = await peak_of(lambda: asyncio.to_thread(_web_send_now, world, draft))
    finally:
        world.read_engine.dispose()
        world.engine.dispose()
    probe.assert_whole_parses(1)
    assert peak <= 3.0 * message, f"{peak / message:.2f} x the message (before: 4.9 x)"


# --------------------------------------------------------------------------- #
# A redirect is one copy of the message
# --------------------------------------------------------------------------- #


def redirect_candidates(rng: random.Random, count: int) -> Iterator[bytes]:
    """Messages with a header block of every kind a redirect meets: Return-Path and Auto-Submitted
    groups first, last, folded, twice, or all there is; line ends of every kind; no blank line; a
    body that looks like a header block."""
    names = [
        b"Return-Path: <a@example.com>",
        b"RETURN-PATH: <b@example.com>",
        b"Auto-Submitted: auto-generated",
        b"auto-submitted: no",
        b"Received: from x by y;\r\n\tTue, 27 Oct 2026 08:00:00 +0000",
        b"Subject: a folded\r\n subject",
        b"From: a@example.com",
        b"X-Other: 1",
        b" a stray continuation",
        b"Return-Path-Not: kept",
    ]
    for _ in range(count):
        style = rng.choice(["crlf", "crlf", "lf", "mixed"])

        def eol(style: str = style) -> bytes:
            return {"crlf": b"\r\n", "lf": b"\n"}.get(style) or rng.choice([b"\r\n", b"\n"])

        block = b""
        for name in rng.sample(names, rng.randint(0, 6)):
            text = name.replace(b"\r\n", b"\n").replace(b"\n", eol())
            block += text + eol()
        sep = rng.choice([eol(), eol(), eol(), b"", b"\r\n", b"\n"])
        body = rng.choice(
            [
                b"",
                b"hello\r\n",
                b"Auto-Submitted: yes\r\nBody\r\n\r\nmore",
                b"\r\n\r\nx",
                b"Return-Path: <z>\n\n",
            ]
        )
        yield block + sep + body


def test_a_redirect_is_the_steps_one_after_the_other_made_in_one_copy() -> None:
    """``_stamp_auto_submitted(raw, also_drop=(b"return-path",))`` is the Return-Path dropped and
    then the Auto-Submitted stamped (``one_reading_before.redirect_message``, retired:
    the 6000 results together are held to ``GOLDEN_REDIRECTS``, a digest recorded from it),
    to the byte, over header blocks of every kind (and the steps one after the other where the
    second step reads a
    block the first made differently from the one it had). (Offline, 200 thousand more.)"""
    from pyexchangeserver.rules.engine import _stamp_auto_submitted

    rng = random.Random(77)
    made = [
        _stamp_auto_submitted(raw, also_drop=(b"return-path",))
        for raw in redirect_candidates(rng, 6000)
    ]
    assert _sha(b"\0".join(made)) == GOLDEN_REDIRECTS


def test_a_redirect_of_8_mib_peaks_at_the_message_it_makes() -> None:
    """The Return-Path strip copied the message three times, the Auto-Submitted strip three more and
    the stamp a seventh, one after the other; now it is one: 1.0 x above the held message."""
    from pyexchangeserver.rules.engine import _stamp_auto_submitted

    raw = photos_message(8 * MIB, stamped=True, seed=3)
    raw = b"Return-Path: <olivia@remote.example>\r\n" + raw
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        out = _stamp_auto_submitted(raw, also_drop=(b"return-path",))
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert out.startswith(b"Auto-Submitted: auto-forwarded\r\nFrom:")
    assert peak <= 1.1 * len(raw), f"{peak / len(raw):.2f} x the message (before: 4.0 x)"


def test_one_reading_costs_a_fraction_of_the_six_reads_it_replaces() -> None:
    """The CPU of the reads EAS SendMail made of its message (the structure check, the look for a
    header field, ``parse_message`` three times and ``read_calendar``: six parses of the whole
    message) against the one reading that replaces them, measured in this run on the same message:
    at 8 MiB of photos 0.39 s and 0.06 s here. (The reads are the very functions the code before the
    change called, as they are now: that they are already faster than they were, the lean tree and
    the runs of base64 lines, only makes the comparison smaller than it was.)"""
    from pyexchangeserver.content.headerguard import (
        COMPAT32_POLICY,
        DEFAULT_LIMITS,
        parse_bytes,
    )
    from pyexchangeserver.content.imip import read_calendar
    from pyexchangeserver.content.mime import parse_message
    from pyexchangeserver.content.reading import MessageReading

    raw = photos_message(8 * MIB, bcc=DAN, seed=2)

    def six_reads() -> None:
        DEFAULT_LIMITS.check(raw)
        parse_bytes(raw, COMPAT32_POLICY).keys()
        for _ in range(3):
            parse_message(raw)
        read_calendar(raw)

    def one_reading() -> None:
        MessageReading.of(raw, limits=DEFAULT_LIMITS)

    def best(call: Callable[[], None]) -> float:
        times = []
        for _ in range(3):
            gc.collect()
            started = time.process_time()
            call()
            times.append(time.process_time() - started)
        return min(times)

    old, new = best(six_reads), best(one_reading)
    assert new <= 0.35 * old, f"one reading {new:.3f} s, the six reads {old:.3f} s"


# --------------------------------------------------------------------------- #
# Where the attachments cannot be put back: the message is made whole, as it was
# --------------------------------------------------------------------------- #


#: Digests (SHA-256, 24 hex) of what ``one_reading_before`` (retired)
#: made: the stamped wire messages of the finalize test (of the 40, those that are given their plain
#: text or have no HTML), the 6000 redirects, and the draft of the whole-rewrite test with its
#: boundaries made one.
GOLDEN_FINALIZED = "481523da5dfded009dc8aec6"
GOLDEN_REDIRECTS = "ba27480e3873f7ebb5e91fcc"
GOLDEN_WHOLE = "98dc5eb33157f4c9e34307a0"


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()[:24]


def _without_boundaries(message: bytes) -> bytes:
    """``message`` with the multipart boundaries the generator drew (``===============123==``)
    made one."""
    return re.sub(rb"=+\d{15,}==", b"=BOUNDARY==", message)


def test_a_draft_whose_attachments_cannot_be_put_back_is_rewritten_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If the attachments cannot be put back into what the skeleton tree wrote (it cannot happen:
    a token that was taken twice, a length that was counted wrong), the draft is parsed whole and
    written as it always was, with a warning, and the wire message is the same bytes."""
    import logging

    from pyexchangeserver.content import headerguard
    from pyexchangeserver.smtp import submission

    monkeypatch.setattr(
        submission, "format_datetime", lambda _moment: "Mon, 26 Oct 2026 10:00:00 +0000"
    )
    message = EmailMessage()
    message["From"] = "Alice <alice@example.com>"
    message["To"] = "bob@example.com"
    message["Subject"] = "A draft"
    message.set_content("<p>Hello <b>Bob</b></p>", subtype="html")
    for n in range(2):
        message.add_attachment(
            random.Random(n).randbytes(200_000),
            maintype="image",
            subtype="jpeg",
            filename=f"p{n}.jpg",
        )
    raw = message.as_bytes().replace(b"\n", b"\r\n")
    assert len(raw) > 100_000

    def broken(self: Any, written: bytes, linesep: bytes) -> bytes:
        raise headerguard.RunsError("a token was taken twice")

    monkeypatch.setattr(headerguard._Runs, "fill", broken)
    random.seed(7)
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.web.apps.mail.drafts"):
        got = drafts.finalize_for_send(raw, "<web-id@example.com>")
    stamped = submission.stamp_for_sender(got, "alice@example.com")
    # (the generator draws a boundary each time it writes a multipart: the second try draws another)
    # (the wire message the whole tree wrote before the one reading, recorded once)
    assert _sha(_without_boundaries(stamped)) == GOLDEN_WHOLE
    assert any("rewritten whole" in record.getMessage() for record in caplog.records)


def test_a_wire_message_that_cannot_be_read_from_its_skeleton_is_read_whole() -> None:
    """The reading of the wire message is a bonus of the skeleton: where it cannot be made from it,
    none is made, and the wire message is read where a reading is needed, as it was."""
    from pyexchangeserver.content import reading as reading_module
    from pyexchangeserver.content.headerguard import RunsError
    from pyexchangeserver.content.reading import MessageReading

    rng = random.Random(14)
    raw = web_draft_mime(rng, "related")
    stored = MessageReading.of(raw, keep=True)
    skeleton = stored.take_skeleton()
    assert skeleton is not None

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RunsError("a token was taken twice")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reading_module, "read_skeleton", broken)
        assert MessageReading.of_skeleton(skeleton, skeleton.text, raw) is None


def test_a_forward_as_an_attachment_whose_original_cannot_be_put_back_is_parsed_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from pyexchangeserver.content import headerguard
    from pyexchangeserver.rules import engine

    owner = cast("Mailbox", SimpleNamespace(owner=SimpleNamespace(primary_address=BOB)))
    item = cast("Item", SimpleNamespace(subject="Original", attachments=()))
    raw = photos_message(400 * KIB, photos=2, seed=3)
    random.seed(9)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard, "RUNS_ENABLED", False)
        expected = engine._build_forward_as_attachment(owner, item, raw, [DAN])

    def broken(self: Any, written: bytes, linesep: bytes) -> bytes:
        raise headerguard.RunsError("a token was taken twice")

    monkeypatch.setattr(headerguard._Runs, "fill", broken)
    random.seed(9)
    got = engine._build_forward_as_attachment(owner, item, raw, [DAN])
    assert _without_boundaries(got) == _without_boundaries(expected)


CONTENT_TYPES = {
    "plain": 'multipart/mixed; boundary="XX"',
    "upper case": 'MULTIPART/MIXED; BOUNDARY="XX"',
    "folded": 'multipart/mixed;\r\n boundary="XX"',
    "unquoted": "multipart/mixed; boundary=XX",
    "spaces around the equal sign": 'multipart/mixed ; boundary = "XX"',
    "an RFC 2231 boundary": "multipart/mixed; boundary*=us-ascii''XX",
    "an RFC 2231 boundary in two parts": "multipart/mixed; boundary*0=X; boundary*1=X",
    "single quotes (not a quote)": "multipart/mixed; boundary='XX'",
}
#: The spellings the standard library's two header readers disagree on: ``compat32`` (what the
#: structure check used) does not find the boundary, and ``policy.default`` (what every reader of
#: the server reads a message with, and what the reading is made with) does.
CONTENT_TYPES_THE_READERS_DISAGREE_ON = {
    "a comment after the parameters": 'multipart/mixed; boundary="XX" (a comment)',
    "a comment between them": 'multipart/mixed; (c) boundary="XX"',
    "a comment in the value": "multipart/mixed; boundary=(c)XX",
    "an encoded word as the boundary": 'multipart/mixed; boundary="=?us-ascii?q?XX?="',
}


def message_of_parts(content_type: str, parts: int = 6) -> bytes:
    body = "".join("--XX\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(parts))
    return (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: {content_type}\r\n\r\n{body}--XX--\r\n"
    ).encode()


@pytest.mark.parametrize("name", list(CONTENT_TYPES))
def test_the_check_on_the_way_counts_the_entities_the_check_before_it_counted(name: str) -> None:
    """The check made as the message is read counts the entities the parser builds, with the policy
    the readers read with (``policy.default``), where the check before it counted them with
    ``compat32``. For every spelling of a ``Content-Type`` the two agree on, they count alike."""
    from pyexchangeserver.content.headerguard import HeaderLimits
    from pyexchangeserver.content.reading import MessageReading

    limits = HeaderLimits(max_parts=3)
    raw = message_of_parts(CONTENT_TYPES[name])
    by_check = what_was_refused(partial(limits.check, raw))
    assert by_check == what_was_refused(partial(MessageReading.of, raw, limits=limits))
    assert (by_check is not None) == (name != "single quotes (not a quote)"), (
        "the message is over the limit unless its boundary is not read"
    )


@pytest.mark.parametrize("name", list(CONTENT_TYPES_THE_READERS_DISAGREE_ON))
def test_a_boundary_that_only_the_readers_of_the_server_find_is_counted_by_the_check_on_the_way(
    name: str,
) -> None:
    """A comment among the parameters of a ``Content-Type``, or an encoded word for its boundary,
    hides the boundary from ``compat32``, so the entities behind it were not counted by the check
    before the change and were read by every reader of the server (which bound them at the same
    limit, cutting the tree short). The check made as the message is read counts them: such a
    message is over the limit, as the readers read it. The only difference there is between the
    two checks; nothing a well-formed message holds is counted differently."""
    from pyexchangeserver.content.headerguard import HeaderLimits
    from pyexchangeserver.content.reading import MessageReading

    limits = HeaderLimits(max_parts=3)
    raw = message_of_parts(CONTENT_TYPES_THE_READERS_DISAGREE_ON[name])
    assert what_was_refused(partial(limits.check, raw)) is None, "compat32 finds no boundary"
    refused = what_was_refused(partial(MessageReading.of, raw, limits=limits))
    assert refused is not None and refused[0] == "MimePartsLimitError"
    assert "4 exceeds the limit of 3" in refused[2]
