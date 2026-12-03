"""The corpus and the scenarios of the one-reading change (``test_one_reading.py``).

Every send path, run on a message of each shape of the corpus in a fresh database, and
what it stored and sent boiled down to a dump that does not depend on the clock, the ids or the
order the rows were made in: the wire message, the rows of every copy (item, recipients,
attachments, properties), the queue, the answer the client got and the log lines of a refusal.
The dump is digested, and the digests are what the change must leave unchanged: ``GOLDEN`` in the
test module holds the digests of the code before it, recorded by running the scenarios on it
(``PYX_GOLDEN_DIR``, see ``test_one_reading.py``).

Nothing here imports a name the change adds: the scenarios run on both versions of the server.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import random
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import imip_shapes
import mime_fixtures as mf
import tnef_builder as tb
from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import srs, submission
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    Folder,
    InboxRule,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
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
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person

ALICE = "alice@example.com"
ALICE_ALIAS = "ali@example.com"
BOB = "bob@example.com"
DORA = "dora@example.com"
CAROL = "carol@remote.example"
DAN = "dan@remote.example"
SENDER = "olivia@remote.example"
PASSWORD = "pw"  # noqa: S105 - test fixture value, not a real credential
SRS_SECRET = "item-2-07-srs-secret"  # noqa: S105 - test fixture value
SRS_DOMAIN = "example.com"
#: The moment SRS's clock reads in a scenario: a redirect's envelope sender carries the day
#: (``SRS0=<hash>=<day>=...``), so a digest recorded on 2026-10-29, the day the tables were
#: recorded, changed at midnight.
SRS_NOW = 1_793_275_200.0  # 2026-10-29T12:00:00Z

#: Argon2 is slow on purpose and every scenario seeds accounts: they share one hash of the password.
_PW_HASH = hash_password(PASSWORD)

CRLF = b"\r\n"
HEAD_NAMES = {"from", "sender", "to", "cc", "bcc", "date", "message-id", "reply-to"}


# --------------------------------------------------------------------------- #
# The shapes
# --------------------------------------------------------------------------- #


def with_envelope(
    raw: bytes,
    *,
    to: str = f"{BOB}, {CAROL}",
    cc: str | None = None,
    bcc: str | None = None,
    sender: str = ALICE,
    stamped: bool = True,
    seed: int = 1,
    extra: tuple[str, ...] = (),
) -> bytes:
    """``raw`` with the originator, recipient and stamp fields of its top-level header block
    replaced by these: the shape stays, whose it is does not (the builders of the iMIP and TNEF
    fixtures write organizers and a random Message-ID)."""
    block, sep, body = raw.partition(CRLF + CRLF)
    kept: list[bytes] = []
    skipping = False
    for line in block.split(CRLF):
        if line[:1] in (b" ", b"\t"):
            if not skipping:
                kept.append(line)
            continue
        name = line.split(b":", 1)[0].strip().lower().decode("ascii", "replace")
        skipping = name in HEAD_NAMES
        if not skipping:
            kept.append(line)
    fields = [f"From: Alice <{sender}>", f"To: {to}"]
    if cc:
        fields.append(f"Cc: {cc}")
    if bcc:
        fields.append(f"Bcc: {bcc}")
    if stamped:
        fields += [
            "Date: Wed, 14 Oct 2026 10:00:00 +0000",
            f"Message-ID: <shape-{seed}@example.com>",
        ]
    fields += list(extra)
    head = CRLF.join(f.encode() for f in fields) + CRLF
    return head + CRLF.join(kept) + sep + body


def _b64(data: bytes) -> bytes:
    return base64.encodebytes(data).replace(b"\n", CRLF)


def photos(
    count: int = 9,
    each: int = 14_000,
    *,
    seed: int = 1,
    bcc: str | None = None,
    stamped: bool = True,
    to: str = f"{BOB}, {CAROL}",
    cc: str | None = None,
    subject: str = "Photos",
    text: bytes = b"Photos attached.\r\n",
    note_type: str = "text/plain; charset=utf-8",
) -> bytes:
    rng = random.Random(seed)
    head = f"From: Alice <{ALICE}>\r\nTo: {to}\r\n"
    if cc:
        head += f"Cc: {cc}\r\n"
    if bcc:
        head += f"Bcc: {bcc}\r\n"
    head += f"Subject: {subject}\r\n"
    if stamped:
        head += (
            f"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <shape-{seed}@example.com>\r\n"
        )
    head += 'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B0"\r\n\r\n'
    body = f"--B0\r\nContent-Type: {note_type}\r\n\r\n".encode() + text
    for n in range(count):
        body += (
            "--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
            f'Content-Disposition: attachment; filename="p{n}.jpg"\r\n\r\n'
        ).encode() + _b64(rng.randbytes(each))
    return head.encode() + body + b"--B0--\r\n"


def note(*, bcc: str | None = None, stamped: bool = True) -> bytes:
    head = f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\n"
    if bcc:
        head += f"Bcc: {bcc}\r\n"
    head += "Subject: Hello\r\n"
    if stamped:
        head += "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <note-1@example.com>\r\n"
    head += "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    return (head + "Hello, Bob.\r\nA second line with café.\r\n").encode()


def html_with_inline_images() -> bytes:
    mf._boundaries = itertools.count(1)  # (the builder numbers its boundaries from a counter)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
    )
    inline = mf.binary("image/png", png, name="logo.png", disposition="inline", cid="logo")
    inline2 = mf.binary("image/png", png * 3, name="two.png", disposition="inline", cid="two")
    pdf = mf.binary(
        "application/pdf", b"%PDF-1.4\n" + b"x" * 5000, name="a.pdf", disposition="attachment"
    )
    related = mf.multipart(
        "related",
        mf.text("html", '<p>Hi <img src="cid:logo"> and <img src="cid:two"></p>'),
        inline,
        inline2,
    )
    top = mf.multipart("mixed", related, pdf)
    return with_envelope(mf.message(top, headers="Subject: Inline images\r\nMIME-Version: 1.0\r\n"))


def calendar(method: str = "REQUEST") -> bytes:
    raw = imip_shapes.outlook_mail(BOB, uid="seven-cal-1", method=method)
    return with_envelope(raw, to=f"{BOB}, {CAROL}", sender=ALICE)


def calendar_from_its_organizer(method: str = "REQUEST") -> bytes:
    """The invitation as its organizer's server sent it (what inbound mail is): its own From and
    a pinned Message-ID."""
    raw = imip_shapes.outlook_mail(BOB, uid="seven-cal-2", method=method)
    return re.sub(rb"Message-ID: <[^>]*>", b"Message-ID: <invite-pinned@outlook.example>", raw)


def winmail() -> bytes:
    stream = tb.tnef(
        tb.file_attachment("report.pdf", b"%PDF-1.4 report" * 40),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    message = EmailMessage()
    message["Subject"] = "Q3 numbers"
    message.set_content("")
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return with_envelope(message.as_bytes().replace(b"\n", CRLF).replace(b"\r\r\n", CRLF))


def one_tnef_entity() -> bytes:
    stream = tb.tnef(tb.file_attachment("report.pdf", b"%PDF-1.4 report" * 40))
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: Whole\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <whole-1@example.com>\r\n"
        'MIME-Version: 1.0\r\nContent-Type: application/ms-tnef; name="winmail.dat"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n"
    )
    return head.encode() + _b64(stream)


def long_folded_headers() -> bytes:
    people = ",\r\n ".join(f"Person Number{n} <p{n}@remote.example>" for n in range(30))
    subject = "A very long subject " + " ".join(f"word{n}" for n in range(60))
    folded = "\r\n ".join(subject[i : i + 70] for i in range(0, len(subject), 70))
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB},\r\n {people}\r\nSubject: {folded}\r\n"
        "References: <a@x> <b@x>\r\n <c@x>\r\n <d@x>\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <folded-1@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nFolded words.\r\n"
    )
    return head.encode()


def latin1_headers() -> bytes:
    return (
        b"From: Jos\xe9 <alice@example.com>\r\nTo: bob@example.com, carol@remote.example\r\n"
        b"Subject: caf\xe9 meeting\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        b"Message-ID: <latin1-1@example.com>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=iso-8859-1\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
        b"caf\xe9\r\n"
    )


def line_break_word() -> bytes:
    return (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\n"
        "Subject: =?utf-8?q?Hi=0D=0ABcc=3A_x?=\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <crlf-1@example.com>\r\n"
        "\r\nbody\r\n"
    ).encode()


def many_parts(count: int) -> bytes:
    """``count`` leaf parts in one multipart: ``count + 1`` entities."""
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: parts\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <parts-1@example.com>\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="XX"\r\n\r\n'
    )
    part = "--XX\r\nContent-Type: application/x-a; name=a.bin\r\n\r\nx\r\n"
    return (head + part * count + "--XX--\r\n").encode()


def long_part_header() -> bytes:
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: long\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <long-1@example.com>\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="XX"\r\n\r\n'
    )
    return (
        head
        + "--XX\r\nContent-Type: text/plain\r\nX-Long: "
        + "a" * 40_000
        + "\r\n\r\nbody\r\n--XX--\r\n"
    ).encode()


def lf(raw: bytes) -> bytes:
    return raw.replace(CRLF, b"\n")


def cr(raw: bytes) -> bytes:
    return raw.replace(CRLF, b"\r")


def unstamped(raw: bytes) -> bytes:
    return re.sub(rb"(Date|Message-ID): [^\r]*\r\n", b"", raw, count=2)


SHAPES: dict[str, Callable[[], bytes]] = {
    "a plain note": lambda: note(),
    "a note with a Bcc": lambda: note(bcc=DAN),
    "a note with no Date or Message-ID": lambda: note(stamped=False),
    "nine photos": lambda: photos(bcc=DAN),
    "nine photos, no Date or Message-ID": lambda: photos(stamped=False, seed=2),
    "html with inline images": html_with_inline_images,
    "a calendar request": lambda: calendar("REQUEST"),
    "a calendar cancellation": lambda: calendar("CANCEL"),
    "a calendar request from its organizer": lambda: calendar_from_its_organizer("REQUEST"),
    "a calendar cancellation from its organizer": lambda: calendar_from_its_organizer("CANCEL"),
    "a winmail.dat": winmail,
    "one TNEF entity": one_tnef_entity,
    "bare LF line ends": lambda: lf(photos(bcc=DAN, seed=3)),
    "lone CR line ends": lambda: cr(photos(bcc=DAN, seed=4, count=3)),
    "long folded headers": long_folded_headers,
    "8-bit headers": latin1_headers,
    "a word that decodes to a line break": line_break_word,
    "499 parts (500 entities)": lambda: many_parts(499),
    "500 parts (501 entities)": lambda: many_parts(500),
    "a part header over 32 KiB": long_part_header,
}

#: The shapes a client cannot be refused (the ones below it are: the structure limits).
REFUSED = {"500 parts (501 entities)", "a part header over 32 KiB"}


# --------------------------------------------------------------------------- #
# The dump
# --------------------------------------------------------------------------- #


#: Properties whose value is the moment they were written.
CLOCK_PROPERTIES = {"mail:lastverbtime", "eas:Calendar:DtStamp"}


def _sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()[:20]


def dump_world(factory: sessionmaker[Session]) -> dict[str, Any]:
    """Everything the scenario stored, without ids, change numbers, the clock and the order the
    rows were made in: per mailbox and folder, the items (columns, recipients, attachments,
    properties, the digest of the MIME) in the order of their message ids; and the queue."""
    out: dict[str, Any] = {"items": [], "queue": []}
    with session_scope(factory) as session:
        mailboxes = {m.id: m.owner.primary_address for m in session.scalars(select(Mailbox))}
        folders = {f.id: f.special_role for f in session.scalars(select(Folder))}
        for item in session.scalars(select(Item).order_by(Item.id)):
            out["items"].append(
                {
                    "mailbox": mailboxes[item.mailbox_id],
                    "folder": folders[item.folder_id],
                    **{
                        name: getattr(item, name)
                        for name in (
                            "message_class",
                            "subject",
                            "is_read",
                            "is_associated",
                            "size",
                            "internet_message_id",
                            "native_body_type",
                            "body",
                            "body_preview",
                            "internet_cpid",
                        )
                    },
                    "date_sent": item.date_sent.isoformat() if item.date_sent else None,
                    "mime": [len(item.mime_blob or b""), _sha(item.mime_blob)],
                    "recipients": [
                        [
                            int(r.recipient_type),
                            r.email_address,
                            r.display_name,
                            r.routing_type,
                            r.attendee_status,
                            r.attendee_type,
                        ]
                        for r in item.recipients
                    ],
                    "attachments": [
                        [
                            a.attach_number,
                            a.name,
                            a.content_type,
                            a.content_id,
                            a.content_location,
                            a.is_inline,
                            a.size,
                            _sha(a.content),
                        ]
                        for a in sorted(item.attachments, key=lambda a: a.attach_number)
                    ],
                    "properties": [
                        [
                            p.prop_key,
                            p.prop_type,
                            "<clock>" if p.prop_key in CLOCK_PROPERTIES else p.value_text,
                            _sha(p.value_blob),
                        ]
                        for p in sorted(
                            item.properties, key=lambda p: (p.prop_key, p.value_text or "")
                        )
                    ],
                }
            )
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            out["queue"].append(
                {
                    "mailbox": mailboxes.get(row.mailbox_id) if row.mailbox_id else None,
                    "client_id": row.client_id,
                    "from": row.envelope_from,
                    "to": json.loads(row.envelope_to) if row.envelope_to else None,
                    "state": str(row.state),
                    "mime": [len(row.mime_blob or b""), _sha(row.mime_blob)],
                }
            )
    return out


def digest(dump: dict[str, Any]) -> str:
    text = json.dumps(dump, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


# --------------------------------------------------------------------------- #
# The world of a scenario
# --------------------------------------------------------------------------- #


@dataclass
class Env:
    factory: sessionmaker[Session]
    read_factory: sessionmaker[Session]
    client: TestClient | None
    logs: list[str]


class _Capture(logging.Handler):
    def __init__(self, logs: list[str]) -> None:
        super().__init__(logging.INFO)
        self.logs = logs

    def emit(self, record: logging.LogRecord) -> None:
        message = re.sub(r" ms=\d+", " ms=N", record.getMessage())
        if re.search(r"refus|too complex|exceed", message, re.IGNORECASE):
            self.logs.append(f"{record.name}:{record.levelname}:{message}")


@contextmanager
def scenario_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, servers: bool = False
) -> Iterator[tuple[Env, list[str]]]:
    """A database with Alice (and an alias), Bob and Dora, the stamps pinned (a Date and a
    Message-ID the server mints would differ run to run, and an SRS address day to day), and the
    refusals in the log kept."""
    # (the generator draws a multipart boundary at random)
    monkeypatch.setattr(random, "randrange", lambda _n: 123456789)
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None: f"<minted@{domain}>")
    monkeypatch.setattr(
        submission, "format_datetime", lambda _moment: "Thu, 15 Oct 2026 08:00:00 +0000"
    )
    monkeypatch.setattr(srs, "time", SimpleNamespace(time=lambda: SRS_NOW))
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )
    url = f"sqlite+pysqlite:///{tmp_path / 'scenario.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, PASSWORD, display_name="Alice")
        session.add(UserAddress(user_id=alice.id, address=ALICE_ALIAS))
        create_user(session, BOB, PASSWORD, display_name="Bob")
        create_user(session, DORA, PASSWORD, display_name="Dora")
    read_engine = create_read_only_engine(url)
    read_factory = create_read_session_factory(read_engine)
    logs: list[str] = []
    handler = _Capture(logs)
    logger = logging.getLogger("pyexchangeserver")
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.INFO)
    env = Env(factory, read_factory, None, logs)
    try:
        yield env, logs
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
        read_engine.dispose()
        engine.dispose()


async def with_servers(env: Env) -> TestClient:
    app = build_eas_app(env.factory, read_factory=env.read_factory)
    add_ews_routes(app, env.factory, read_factory=env.read_factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    env.client = client
    return client


def mailbox_of(session: Session, address: str = ALICE) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def store(env: Env, raw: bytes, role: SpecialFolder, address: str = ALICE) -> Item:
    with session_scope(env.factory) as session:
        item = deliver(session, mailbox_of(session, address), raw, folder_role=role, hooks=False)
        session.flush()
        session.expunge(item)
        return item


def add_rule(env: Env, address: str, action: str, to: str) -> None:
    with session_scope(env.factory) as session:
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
# The paths
# --------------------------------------------------------------------------- #


def _status(response: WbxmlElement | None) -> str:
    if response is None:
        return "ok"
    status = response.find("Status")
    return f"status {status.text if status is not None else '?'}"


async def eas_sendmail(env: Env, raw: bytes) -> dict[str, Any]:
    client = await with_servers(env)
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    return {"answer": _status(await phone.send_mail(raw, client_id="c-1", save_to_sent=True))}


async def eas_smartreply(env: Env, raw: bytes) -> dict[str, Any]:
    client = await with_servers(env)
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    source = EmailMessage()
    source["From"] = f"Sam <{SENDER}>"
    source["To"] = ALICE
    source["Subject"] = "Look"
    source["Message-ID"] = "<source-1@remote.example>"
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    item = store(env, source.as_bytes(), SpecialFolder.INBOX)
    request = WbxmlElement("ComposeMail", "SmartReply")
    request.add(WbxmlElement("ComposeMail", "ClientId", text="c-1"))
    request.add(WbxmlElement("ComposeMail", "Source")).add(
        WbxmlElement("ComposeMail", "ItemId", text=str(item.mid))
    )
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
    return {"answer": _status(await phone.send("SmartReply", request))}


async def eas_smartforward(env: Env, raw: bytes) -> dict[str, Any]:
    client = await with_servers(env)
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    source = EmailMessage()
    source["From"] = f"Sam <{SENDER}>"
    source["To"] = ALICE
    source["Subject"] = "Look at these"
    source["Message-ID"] = "<source-2@remote.example>"
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    rng = random.Random(40)
    for n in range(4):
        source.add_attachment(
            rng.randbytes(30_000), maintype="image", subtype="jpeg", filename=f"IMG_{n:04d}.jpg"
        )
    item = store(env, source.as_bytes(), SpecialFolder.INBOX)
    request = WbxmlElement("ComposeMail", "SmartForward")
    request.add(WbxmlElement("ComposeMail", "ClientId", text="c-1"))
    request.add(WbxmlElement("ComposeMail", "Source")).add(
        WbxmlElement("ComposeMail", "ItemId", text=str(item.mid))
    )
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
    return {"answer": _status(await phone.send("SmartForward", request))}


def _create_item(raw: bytes, disposition: str, folder: str | None = None) -> str:
    saved = (
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        if folder
        else ""
    )
    return (
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}<m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(raw).decode('ascii')}</t:MimeContent>"
        "</t:Message></m:Items></m:CreateItem>"
    )


async def _ews(client: TestClient, inner: str) -> str:
    from pyexchangeserver.ews.soap import build_request_envelope

    headers = {
        "Authorization": "Basic " + base64.b64encode(f"{ALICE}:{PASSWORD}".encode()).decode(),
        "Content-Type": "text/xml",
    }
    response = await client.post(
        EWS_PATH, data=build_request_envelope(inner).encode("utf-8"), headers=headers
    )
    assert response.status == 200
    text = await response.text()
    return ",".join(re.findall(r"<m:ResponseCode>([^<]*)</m:ResponseCode>", text))


async def ews_createitem(env: Env, raw: bytes, *, disposition: str = "SendOnly") -> dict[str, Any]:
    client = await with_servers(env)
    return {"answer": await _ews(client, _create_item(raw, disposition))}


async def ews_pair(env: Env, raw: bytes) -> dict[str, Any]:
    client = await with_servers(env)
    first = await _ews(client, _create_item(raw, "SendOnly"))
    second = await _ews(client, _create_item(raw, "SaveOnly", folder="sentitems"))
    return {"answer": [first, second]}


async def ews_senditem(env: Env, raw: bytes, *, edited: bool = False) -> dict[str, Any]:
    client = await with_servers(env)
    draft = store(env, raw, SpecialFolder.DRAFTS)
    if edited:
        with session_scope(env.factory) as session:
            row = session.get(Item, draft.id)
            assert row is not None
            row.subject = "Edited since it was stored"
            session.flush()
    reference = encode_item_id(draft.mailbox_id, draft.mid)
    inner = (
        '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
        f'<t:ItemId Id="{reference}"/></m:ItemIds></m:SendItem>'
    )
    return {"answer": await _ews(client, inner)}


def smtp_session(*, auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 40000)  # ty: ignore[invalid-assignment]
    session.host_name = "client.example"
    if auth is not None:
        session.auth_data = auth
    return session


async def smtp_submission(env: Env, raw: bytes, *, port: str = "587") -> dict[str, Any]:
    handler = (
        MsaHandler(env.factory, read_factory=env.read_factory)
        if port == "587"
        else InboundHandler(env.factory, read_factory=env.read_factory)
    )
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB, CAROL]
    envelope.content = raw
    reply = await handler.handle_DATA(None, smtp_session(auth=ALICE), envelope)  # ty: ignore[invalid-argument-type]
    return {"answer": reply}


async def inbound(
    env: Env,
    raw: bytes,
    *,
    rcpts: tuple[str, ...] = (BOB,),
    rule: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    if rule is not None:
        add_rule(env, *rule)
    handler = InboundHandler(
        env.factory,
        read_factory=env.read_factory,
        config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN),
    )
    envelope = Envelope()
    envelope.mail_from = SENDER
    envelope.rcpt_tos = []
    envelope.content = raw
    session = smtp_session()
    replies = []
    for address in rcpts:
        replies.append(await handler.handle_RCPT(None, session, envelope, address, []))
    replies.append(await handler.handle_DATA(None, session, envelope))
    return {"answer": replies}


def web_draft(env: Env, raw_files: int, *, size: int = 14_000, edited: bool = False) -> Any:
    with session_scope(env.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender="",
        to=(Person("", BOB), Person("", CAROL)),
        cc=(),
        bcc=(Person("", DAN),),
        subject="Photos",
        body=drafts.clean_body("<p>Photos</p><p>café ☃</p>"),
    )
    with session_scope(env.factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    rng = random.Random(7)
    for n in range(raw_files):
        with session_scope(env.factory) as session:
            added = drafts.add_file(
                session,
                mailbox_id,
                saved.mid,
                name=f"IMG_{n:04d}.jpg",
                content_type="image/jpeg",
                content=rng.randbytes(size),
                change_number=None,
                cap=drafts.MAX_ATTACHMENTS_BYTES,
            )
        assert added.status == "ok"
    if edited:
        with session_scope(env.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == saved.mid))
            assert item is not None
            item.subject = "Photos (edited)"
            session.flush()
    return mailbox_id, user_id, data, saved.mid


def limits_argument() -> tuple[Any, ...]:
    """The header limits as the routes pass them to ``drafts.load_send`` (they are an argument of
    the version after the one-reading change only: the scenarios run on both)."""
    import inspect

    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS

    return (DEFAULT_LIMITS,) if "limits" in inspect.signature(drafts.load_send).parameters else ()


async def web_send(env: Env, files: int, *, edited: bool = False) -> dict[str, Any]:
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.smtp.submission import LargeMessageSlot

    mailbox_id, user_id, data, mid = web_draft(env, files, edited=edited)

    def send() -> str:
        with session_scope(env.read_factory) as session:
            facts = drafts.read_send(session, mailbox_id, user_id, data, mid, snapshot=False)
        slot = LargeMessageSlot()
        try:
            facts = drafts.load_send(
                env.factory, env.read_factory, mailbox_id, facts, slot, *limits_argument()
            )
            if facts.outcome is not None:
                return facts.outcome.status
            prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
            if prepared.refusal is not None:
                return f"refused: {prepared.refusal}"
            with session_scope(env.factory) as session:
                outcome = drafts.commit_web_send(
                    session, mailbox_id, user_id, data, prepared, slot=slot
                )
            return outcome.status
        finally:
            slot.release()

    return {"answer": await asyncio.to_thread(send)}


# --------------------------------------------------------------------------- #
# The matrix
# --------------------------------------------------------------------------- #

_NOTES = ("a plain note", "a note with a Bcc", "a note with no Date or Message-ID")
_PHOTOS = ("nine photos", "nine photos, no Date or Message-ID")
_ENDS = ("bare LF line ends", "lone CR line ends")
_ODD = ("long folded headers", "8-bit headers", "a word that decodes to a line break")
_CALENDAR = ("a calendar request", "a calendar cancellation")
_TNEF = ("a winmail.dat", "one TNEF entity")
_LIMITS = ("499 parts (500 entities)", "500 parts (501 entities)", "a part header over 32 KiB")
_INBOUND_CALENDAR = (
    "a calendar request from its organizer",
    "a calendar cancellation from its organizer",
)

#: path -> the shapes it is run on.
MATRIX: dict[str, tuple[str, ...]] = {
    "eas_sendmail": (
        *_NOTES,
        *_PHOTOS,
        "html with inline images",
        *_CALENDAR,
        *_TNEF,
        *_ENDS,
        *_ODD,
        *_LIMITS,
    ),
    "eas_smartreply": ("a note with a Bcc", "a note with no Date or Message-ID", *_PHOTOS),
    "eas_smartforward": ("a note with no Date or Message-ID", "a plain note"),
    "ews_sendonly": (
        *_NOTES,
        *_PHOTOS,
        "html with inline images",
        *_CALENDAR,
        *_TNEF,
        *_ENDS,
        *_ODD,
        *_LIMITS,
    ),
    "ews_sendandsave": (
        "nine photos",
        "nine photos, no Date or Message-ID",
        "a winmail.dat",
        *_ENDS,
    ),
    "ews_pair": ("nine photos", "a winmail.dat", "a note with a Bcc"),
    "ews_senditem": (
        "nine photos",
        "html with inline images",
        "a calendar request",
        "a winmail.dat",
        "bare LF line ends",
        "long folded headers",
        "a note with a Bcc",
    ),
    "ews_senditem_edited": ("nine photos",),
    "smtp_587": (
        *_NOTES,
        *_PHOTOS,
        "html with inline images",
        *_CALENDAR,
        *_TNEF,
        *_ENDS,
        *_ODD,
        *_LIMITS,
    ),
    "smtp_25": ("nine photos", "500 parts (501 entities)"),
    "inbound": (
        "a plain note",
        "nine photos",
        "html with inline images",
        *_INBOUND_CALENDAR,
        *_TNEF,
        *_ENDS,
        *_ODD,
        *_LIMITS,
    ),
    "inbound_two": ("nine photos", "a calendar request from its organizer"),
    "rule_forward": ("nine photos", "a winmail.dat", "html with inline images"),
    "rule_forward_local": ("nine photos", "a plain note"),
    "rule_forward_attachment": ("nine photos", "a plain note"),
    "rule_redirect": ("nine photos", "a plain note", "bare LF line ends"),
    "web_send": ("0 files", "3 files"),
    "web_send_edited": ("3 files",),
}

CASES = [(path, shape) for path, shapes in MATRIX.items() for shape in shapes]


async def run_case(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path on one shape, in a fresh world: the answer, the refusals logged, and the dump."""
    with scenario_world(tmp_path, monkeypatch) as (env, logs):
        raw = SHAPES[shape]() if shape in SHAPES else b""
        result: dict[str, Any]
        try:
            if path == "eas_sendmail":
                result = await eas_sendmail(env, raw)
            elif path == "eas_smartreply":
                result = await eas_smartreply(env, raw)
            elif path == "eas_smartforward":
                result = await eas_smartforward(env, raw)
            elif path == "ews_sendonly":
                result = await ews_createitem(env, raw)
            elif path == "ews_sendandsave":
                result = await ews_createitem(env, raw, disposition="SendAndSaveCopy")
            elif path == "ews_pair":
                result = await ews_pair(env, raw)
            elif path == "ews_senditem":
                result = await ews_senditem(env, raw)
            elif path == "ews_senditem_edited":
                result = await ews_senditem(env, raw, edited=True)
            elif path == "smtp_587":
                result = await smtp_submission(env, raw)
            elif path == "smtp_25":
                result = await smtp_submission(env, raw, port="25")
            elif path == "inbound":
                result = await inbound(env, raw)
            elif path == "inbound_two":
                result = await inbound(env, raw, rcpts=(BOB, DORA))
            elif path in ("rule_forward", "rule_forward_local"):
                target = DORA if path.endswith("local") else DAN
                result = await inbound(env, raw, rule=(BOB, "forward", target))
            elif path == "rule_forward_attachment":
                result = await inbound(env, raw, rule=(BOB, "forwardAsAttachment", DAN))
            elif path == "rule_redirect":
                result = await inbound(env, raw, rule=(BOB, "redirect", DAN))
            elif path.startswith("web_send"):
                result = await web_send(env, int(shape.split()[0]), edited=path.endswith("edited"))
            else:  # pragma: no cover
                raise AssertionError(path)
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {**result, "logs": sorted(logs), **dump_world(env.factory)}


# --------------------------------------------------------------------------- #
# The last paths over 3 x the message
#
# A SmartReply's threading stamp is written by the wire message's own header edit; the message of
# an edited draft is composed with CRLF line ends, and the draft's stored MIME and files are let go
# of once they are read; the length of a winmail.dat's expansion is added up from its plan. None of
# it may change what is stored or sent: the shapes below are run on the code before the item
# (``git archive``, ``PYX_GOLDEN_DIR``, see ``test_last_paths.py``) and on the code after.
# They are not in ``CASES``: the digests of ``test_one_reading.py`` stay as recorded.
# --------------------------------------------------------------------------- #

STRANGER = "stranger@elsewhere.example"
#: The Message-ID of the note a SmartReply answers (``eas_smartreply``'s own).
SOURCE_ID = "<source-1@remote.example>"
#: A Message-ID the defang of a header block would read: an encoded word that is a CR and an LF.
ODD_SOURCE_ID = "<odd=?utf-8?q?=0D=0A?=id@remote.example>"
#: Sizes of a file around the base64 line (57 bytes in 76 characters), and around the piece the
#: composer writes at a time (1024 lines).
LINE_SIZES = (0, 1, 2, 3, 56, 57, 58, 113, 114, 115, 1823, 1824, 1825)
PIECE_SIZES = (58_367, 58_368, 58_369, 116_736)


def mixed(raw: bytes) -> bytes:
    """``raw`` (CRLF throughout) with its line ends changed in turn: CRLF, bare LF, lone CR."""
    ends = [CRLF, b"\n", b"\r"]
    lines = raw.split(CRLF)
    return b"".join(line + ends[n % 3] for n, line in enumerate(lines[:-1])) + lines[-1]


def _reply(*, stamped: bool = False, **kw: Any) -> bytes:
    """A phone's reply: three photos, a Bcc, and (unless ``stamped``) no Date or Message-ID."""
    return with_envelope(photos(count=3, each=9_000, seed=5), bcc=DAN, stamped=stamped, **kw)


#: client MIME of a SmartReply by name: the gate's cases, the threading stamp's, every line end.
REPLY_SHAPES: dict[str, Callable[[], bytes]] = {
    "a reply, plain": lambda: _reply(),
    "a reply that is stamped already": lambda: _reply(stamped=True),
    "a reply from a stranger": lambda: _reply(sender=STRANGER),
    "a reply from an alias": lambda: _reply(sender=ALICE_ALIAS),
    "a reply with a Sender that is not the caller's": lambda: _reply(
        extra=("Sender: Mallory <mallory@elsewhere.example>",)
    ),
    "a reply with the caller's own Sender": lambda: _reply(extra=(f"Sender: Alice <{ALICE}>",)),
    "a reply with In-Reply-To already": lambda: _reply(
        extra=("In-Reply-To: <earlier@remote.example>",)
    ),
    "a reply with References already": lambda: _reply(
        extra=("References: <earlier@remote.example>",)
    ),
    "a reply with a Resent-Bcc": lambda: _reply(extra=("Resent-Bcc: erin@remote.example",)),
    "a reply with a Date and no Message-ID": lambda: _reply(
        extra=("Date: Wed, 14 Oct 2026 10:00:00 +0000",)
    ),
    "a reply with a Message-ID and no Date": lambda: _reply(
        extra=("Message-ID: <own@example.com>",)
    ),
    "a reply, bare LF": lambda: lf(_reply()),
    "a reply, lone CR": lambda: cr(_reply()),
    "a reply, mixed line ends": lambda: mixed(_reply()),
    "a reply with long folded headers": long_folded_headers,
    "a reply with long folded headers, unstamped": lambda: unstamped(long_folded_headers()),
    "a reply with 8-bit headers": latin1_headers,
    "a reply with a word that decodes to a line break": line_break_word,
    "a reply of text only": lambda: with_envelope(note(), bcc=DAN, stamped=False),
    "a reply with html and inline images": lambda: with_envelope(
        html_with_inline_images(), bcc=DAN, stamped=False
    ),
    "a reply that is a winmail.dat": lambda: with_envelope(winmail(), bcc=DAN, stamped=False),
    "a reply to a source whose Message-ID holds an encoded word": lambda: _reply(),
    "a reply to a source with no Message-ID": lambda: _reply(),
}
#: The Message-ID of the note a SmartReply answers, where it is not :data:`SOURCE_ID`.
REPLY_SOURCES: dict[str, str | None] = {
    "a reply to a source whose Message-ID holds an encoded word": ODD_SOURCE_ID,
    "a reply to a source with no Message-ID": None,
}


def _forward(*, stamped: bool = False, **kw: Any) -> bytes:
    """What a phone sends for a SmartForward: its own header block and the quoted text."""
    return with_envelope(note(stamped=False), bcc=DAN, stamped=stamped, **kw)


FORWARD_SHAPES: dict[str, Callable[[], bytes]] = {
    "a forward from a stranger": lambda: _forward(sender=STRANGER),
    "a forward from an alias": lambda: _forward(sender=ALICE_ALIAS),
    "a forward with References already": lambda: _forward(
        extra=("References: <earlier@remote.example>",)
    ),
    "a forward, bare LF": lambda: lf(_forward()),
    "a forward that is stamped already": lambda: _forward(stamped=True),
}


def _draft_note(body: bytes, *, subtype: str = "plain") -> bytes:
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: Draft\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <draft-1@example.com>\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: text/{subtype}; charset=utf-8\r\n\r\n"
    )
    return head.encode() + body


#: A draft as the stored message of an EWS SendItem that is edited since: what its rows say is what
#: is composed. The shapes name the bodies and files the composer has to write.
DRAFT_SHAPES: dict[str, Callable[[], bytes]] = {
    "a body with every kind of line break": lambda: _draft_note(
        b"one\r\n\r\ntwo\nthree\rfour\r\n\nfive\r\r\nsix\r\n"
    ),
    "an html body with line breaks": lambda: _draft_note(
        b"<p>one</p>\r\n<p>two</p>\r<p>three</p>\n<p>caf\xc3\xa9</p>\r\n", subtype="html"
    ),
    "a body of many lines": lambda: _draft_note(
        b"".join(b"line %d of the body, long enough to matter\r\n" % n for n in range(4_000))
    ),
    "a draft with html, inline images and a Bcc": lambda: with_envelope(
        html_with_inline_images(), bcc=DAN
    ),
    "a draft from an alias": lambda: with_envelope(photos(count=3, each=9_000), sender=ALICE_ALIAS),
    **{
        f"three photos of {size} bytes": (
            lambda size=size: photos(count=3, each=size, seed=size % 97 + 1, bcc=DAN)
        )
        for size in (*LINE_SIZES, *PIECE_SIZES)
    },
}


def _tnef_stream() -> bytes:
    return tb.tnef(
        tb.file_attachment("report.pdf", b"%PDF-1.4 report" * 40),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )


def _sized(sizes: tuple[int, ...], prefix: str = "f") -> bytes:
    rng = random.Random(11)
    return tb.tnef(*(tb.file_attachment(f"{prefix}{n}.bin", rng.randbytes(n)) for n in sizes))


def tnef_mail(
    stream: bytes,
    *,
    text: str = "Plain words.",
    attached: tuple[tuple[str, bytes], ...] = (),
    tnef_parts: int = 1,
    nested: bool = False,
) -> bytes:
    """An inbound message from Outlook: ``text``, the files in ``attached``, and ``tnef_parts``
    winmail.dat parts (``nested``: in an inner multipart)."""
    if nested:
        mf._boundaries = itertools.count(1)  # (the builder numbers its boundaries from a counter)
        winmails = [
            mf.binary("application/ms-tnef", stream, name="winmail.dat", disposition="attachment")
            for _ in range(tnef_parts)
        ]
        top = mf.multipart(
            "mixed",
            mf.text("plain", text),
            mf.multipart("mixed", mf.text("plain", "inner"), *winmails),
        )
        return with_envelope(
            mf.message(top, headers="Subject: Q3 numbers\r\nMIME-Version: 1.0\r\n")
        )
    message = EmailMessage()
    message["Subject"] = "Q3 numbers"
    message.set_content(text)
    for name, data in attached:
        message.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    for _ in range(tnef_parts):
        message.add_attachment(
            stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
        )
    return with_envelope(message.as_bytes().replace(b"\n", CRLF).replace(b"\r\r\n", CRLF))


def tnef_whole(stream: bytes) -> bytes:
    """A message that is one winmail.dat entity."""
    head = (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: Whole\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <whole-1@example.com>\r\n"
        'MIME-Version: 1.0\r\nContent-Type: application/ms-tnef; name="winmail.dat"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n"
    )
    return head.encode() + _b64(stream)


_EMBEDDED = tb.raw_attachment(
    tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
)
_BODY_PROPS = [
    tb.prop_binary(tb.PR_BODY_HTML, b"<p>Hello <b>rich</b> world</p>"),
    tb.prop_unicode(tb.PR_BODY, "Hello rich world"),
]
TNEF_NAMES = ("Zoë ü.pdf", "日本語 report.txt", "a b.pdf", 'q"uote.pdf', "n" * 100 + ".bin")

#: A message with a winmail.dat, by name: the parts the expansion replaces, the body the TNEF
#: supplies, the part that stays, files of every size, names that need encoding, both line ends.
WINMAIL_SHAPES: dict[str, Callable[[], bytes]] = {
    "a winmail.dat among other parts": lambda: tnef_mail(
        _tnef_stream(), attached=(("a.pdf", b"%PDF-1.4 a" * 30),)
    ),
    "a winmail.dat that supplies an html body": lambda: tnef_mail(
        tb.tnef(tb.file_attachment("a.txt", b"A"), message_props=_BODY_PROPS), text=""
    ),
    "a winmail.dat that supplies an rtf body": lambda: tnef_mail(
        tb.tnef(
            tb.file_attachment("a.txt", b"A"),
            message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
        ),
        text="",
    ),
    "a winmail.dat with a part that stays": lambda: tnef_mail(
        tb.tnef(tb.file_attachment("a.txt", b"A"), _EMBEDDED)
    ),
    "a winmail.dat with a body and a part that stays": lambda: tnef_mail(
        tb.tnef(tb.file_attachment("a.txt", b"A"), _EMBEDDED, message_props=_BODY_PROPS), text=""
    ),
    "two winmail.dat parts": lambda: tnef_mail(_tnef_stream(), tnef_parts=2),
    "a winmail.dat in an inner multipart": lambda: tnef_mail(_tnef_stream(), nested=True),
    "a winmail.dat of files around the base64 line": lambda: tnef_mail(_sized(LINE_SIZES)),
    "a winmail.dat of files around the composer's piece": lambda: tnef_mail(_sized(PIECE_SIZES)),
    "a winmail.dat with names that need encoding": lambda: tnef_mail(
        tb.tnef(
            *(
                tb.file_attachment(name, b"x" * (7 + n), short_name=f"FILE{n}~1.BIN")
                for n, name in enumerate(TNEF_NAMES)
            )
        )
    ),
    "a winmail.dat with typed files": lambda: tnef_mail(
        tb.tnef(
            tb.file_attachment("a.txt", b"plain text\n", mime_tag="text/plain"),
            tb.file_attachment("b.html", b"<p>x</p>", mime_tag="text/html"),
            tb.file_attachment("c.eml", b"Subject: x\r\n\r\nbody\r\n", mime_tag="message/rfc822"),
            tb.file_attachment("d.png", b"\x89PNG" * 30, mime_tag="image/png"),
        )
    ),
    "a bare LF message with a winmail.dat": lambda: lf(tnef_mail(_tnef_stream())),
    "a message that is one winmail.dat": lambda: tnef_whole(_tnef_stream()),
    "a message that is one winmail.dat that stays": lambda: tnef_whole(
        tb.tnef(tb.file_attachment("a.txt", b"A"), _EMBEDDED)
    ),
    "a message that is one winmail.dat with a body": lambda: tnef_whole(
        tb.tnef(tb.file_attachment("a.txt", b"A"), message_props=_BODY_PROPS)
    ),
    "a message that is one winmail.dat of several files": lambda: tnef_whole(
        _sized(LINE_SIZES[3:10], "w")
    ),
    "a message that is one winmail.dat, bare LF": lambda: lf(
        tnef_whole(tb.tnef(tb.file_attachment("a.txt", b"A"), _EMBEDDED))
    ),
}

SHAPES_218: dict[str, Callable[[], bytes]] = {
    **REPLY_SHAPES,
    **FORWARD_SHAPES,
    **DRAFT_SHAPES,
    **WINMAIL_SHAPES,
}


async def eas_smartreply_to(env: Env, raw: bytes, source_id: str | None) -> dict[str, Any]:
    """:func:`eas_smartreply` with the Message-ID of the note it answers chosen (None: it has
    none)."""
    client = await with_servers(env)
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    source = EmailMessage()
    source["From"] = f"Sam <{SENDER}>"
    source["To"] = ALICE
    source["Subject"] = "Look"
    if source_id is not None:
        source["Message-ID"] = source_id
    source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    source.set_content("Pictures.\n")
    item = store(env, source.as_bytes(), SpecialFolder.INBOX)
    request = WbxmlElement("ComposeMail", "SmartReply")
    request.add(WbxmlElement("ComposeMail", "ClientId", text="c-1"))
    request.add(WbxmlElement("ComposeMail", "Source")).add(
        WbxmlElement("ComposeMail", "ItemId", text=str(item.mid))
    )
    request.add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    request.add(WbxmlElement("ComposeMail", "Mime", data=raw))
    return {"answer": _status(await phone.send("SmartReply", request))}


#: How the draft of an edited web Send is made, by name: the sizes of its files, its body, whether
#: it has a Bcc, and the address it is sent from (the page's choice; "" is the account's own).
WEB_DRAFTS: dict[str, dict[str, Any]] = {
    "no files": {"sizes": ()},
    "files of 14000 bytes": {"sizes": (14_000,) * 3},
    "an html body with line breaks": {
        "sizes": (9_000,),
        "body": "<p>one</p>\r\n<p>two</p>\r<p>three</p>\n<p>café ☃</p>\r\n",
    },
    "a body of many paragraphs": {
        "sizes": (9_000,),
        "body": "".join(f"<p>paragraph {n} of the body</p>\n" for n in range(2_000)),
    },
    "no Bcc": {"sizes": (9_000,) * 2, "bcc": False},
    "an alias From": {"sizes": (9_000,) * 2, "sender": ALICE_ALIAS},
    **{
        f"files of {size} bytes": {"sizes": (size,) * 3}
        for size in (*LINE_SIZES[1:], *PIECE_SIZES)
        if size not in (0,)
    },
}


def web_draft_of(env: Env, spec: dict[str, Any], *, edited: bool) -> Any:
    """:func:`web_draft` for a draft named in :data:`WEB_DRAFTS`."""
    with session_scope(env.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender=spec.get("sender", ""),
        to=(Person("", BOB), Person("", CAROL)),
        cc=(),
        bcc=(Person("", DAN),) if spec.get("bcc", True) else (),
        subject="Photos",
        body=drafts.clean_body(spec.get("body", "<p>Photos</p><p>café ☃</p>")),
    )
    with session_scope(env.factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    rng = random.Random(7)
    for n, size in enumerate(spec["sizes"]):
        with session_scope(env.factory) as session:
            added = drafts.add_file(
                session,
                mailbox_id,
                saved.mid,
                name=f"IMG_{n:04d}.jpg",
                content_type="image/jpeg",
                content=rng.randbytes(size),
                change_number=None,
                cap=drafts.MAX_ATTACHMENTS_BYTES,
            )
        assert added.status == "ok"
    if edited:
        with session_scope(env.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == saved.mid))
            assert item is not None
            item.subject = "Photos (edited)"
            session.flush()
    return mailbox_id, user_id, data, saved.mid


async def web_send_named(env: Env, name: str) -> dict[str, Any]:
    """The edited web Send of the draft :data:`WEB_DRAFTS` names (:func:`web_send`'s steps)."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.smtp.submission import LargeMessageSlot

    mailbox_id, user_id, data, mid = web_draft_of(env, WEB_DRAFTS[name], edited=True)

    def send() -> str:
        with session_scope(env.read_factory) as session:
            facts = drafts.read_send(session, mailbox_id, user_id, data, mid, snapshot=False)
        slot = LargeMessageSlot()
        try:
            facts = drafts.load_send(
                env.factory, env.read_factory, mailbox_id, facts, slot, *limits_argument()
            )
            if facts.outcome is not None:
                return facts.outcome.status
            prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
            if prepared.refusal is not None:
                return f"refused: {prepared.refusal}"
            with session_scope(env.factory) as session:
                outcome = drafts.commit_web_send(
                    session, mailbox_id, user_id, data, prepared, slot=slot
                )
            return outcome.status
        finally:
            slot.release()

    return {"answer": await asyncio.to_thread(send)}


def dump_served(factory: sessionmaker[Session]) -> list[Any]:
    """What a client that reads the MIME is served of each item that carries a TNEF expansion
    record: its subject, the length and digest of :func:`~pyexchangeserver.compose.served_mime`
    and the size :func:`~pyexchangeserver.compose.served_size` says, in the order of the items."""
    from pyexchangeserver import compose

    out: list[Any] = []
    with session_scope(factory) as session:
        for item in session.scalars(select(Item).order_by(Item.id)):
            if any(p.prop_key == compose.TNEF_MARKER for p in item.properties):
                served = compose.served_mime(item)
                out.append(
                    [item.subject, len(served or b""), _sha(served), compose.served_size(item)]
                )
    return out


#: path -> the shapes of this item it is run on (``path`` names are those of :data:`MATRIX`).
MATRIX_218: dict[str, tuple[str, ...]] = {
    "eas_smartreply": tuple(REPLY_SHAPES),
    "eas_smartforward": tuple(FORWARD_SHAPES),
    "ews_senditem_edited": (
        "a plain note",
        "a note with a Bcc",
        "html with inline images",
        "bare LF line ends",
        "lone CR line ends",
        "long folded headers",
        "8-bit headers",
        "a winmail.dat",
        *DRAFT_SHAPES,
    ),
    "web_send_edited": tuple(WEB_DRAFTS),
    "inbound": tuple(WINMAIL_SHAPES),
    "eas_sendmail": (
        "a winmail.dat among other parts",
        "a message that is one winmail.dat that stays",
        "a winmail.dat that supplies an html body",
    ),
}

CASES_218 = [(path, shape) for path, shapes in MATRIX_218.items() for shape in shapes]


async def run_case_218(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path of :data:`MATRIX_218` on one shape, in a fresh world: what :func:`run_case` makes,
    and for a received copy with a TNEF expansion what a client is served of it."""
    with scenario_world(tmp_path, monkeypatch) as (env, logs):
        raw = (SHAPES_218 | SHAPES)[shape]() if shape in SHAPES_218 or shape in SHAPES else b""
        result: dict[str, Any]
        try:
            if path == "eas_smartreply":
                result = await eas_smartreply_to(env, raw, REPLY_SOURCES.get(shape, SOURCE_ID))
            elif path == "eas_smartforward":
                result = await eas_smartforward(env, raw)
            elif path == "ews_senditem_edited":
                result = await ews_senditem(env, raw, edited=True)
            elif path == "web_send_edited":
                result = await web_send_named(env, shape)
            elif path == "inbound":
                result = await inbound(env, raw)
            elif path == "eas_sendmail":
                result = await eas_sendmail(env, raw)
            else:  # pragma: no cover
                raise AssertionError(path)
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {
            **result,
            "logs": sorted(logs),
            **dump_world(env.factory),
            "served": dump_served(env.factory),
        }


# --------------------------------------------------------------------------- #
# The send paths the copy map did not measure
#
# EWS ReplyToItem / ForwardItem read the References of the message they answer from the header
# block of its stored MIME and let go of the message they composed before that message is marked
# answered; UpdateItem's sending dispositions send an edited draft the way SendItem does; the web
# marks the original of a reply or a forward after it has let go of what it sent; the Forwardees
# form of EAS SmartForward lets go of the message it composed before it sends it. None of it may
# change what is stored or sent: the shapes below are run on the code before the item
# (``git archive``, ``PYX_GOLDEN_DIR``, see ``test_untested_paths.py``) and on the code
# after. They are not in ``CASES`` or ``CASES_218``: the digests of those stay as recorded.
# --------------------------------------------------------------------------- #

ERIN = "erin@remote.example"
#: A property row's type for text (``fieldmaps.PT_UNICODE``).
PT_TEXT = 0x1F
#: What a client sets as a message's References (``compose.MSG_REFERENCES``).
CLIENT_REFERENCES = "ews:msg:References"


def inbound_of(raw: bytes, *, stamped: bool = True) -> bytes:
    """``raw`` as a message that came to Alice from outside (from Olivia, to Alice)."""
    return with_envelope(raw, to=ALICE, sender=SENDER, stamped=stamped, seed=19)


def references_note(
    *, folded: bool = True, in_reply_to: bool = True, message_id: bool = True
) -> bytes:
    """A note that answers an answer: the thread it is in is in its References."""
    head = f"From: Olivia <{SENDER}>\r\nTo: {ALICE}\r\nCc: {BOB}\r\nSubject: Re: Planning\r\n"
    head += "Date: Mon, 12 Oct 2026 09:00:00 +0000\r\n"
    if message_id:
        head += "Message-ID: <third@remote.example>\r\n"
    if in_reply_to:
        head += "In-Reply-To: <second@remote.example>\r\n"
    if folded:
        head += "References: <first@remote.example>\r\n <second@remote.example>\r\n"
    else:
        head += "References: <first@remote.example> <second@remote.example>\r\n"
    head += "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSee below.\r\n"
    return head.encode()


def exact_block_note(block_length: int, *, body: int = 300_000) -> bytes:
    """A message of about ``body`` bytes whose header block (the blank line that ends it
    included) is exactly ``block_length`` bytes: padding fields first, then the References, so that
    reading them means reading the block to its end, in more than one step when it is long. A
    message that large is stored with SQLite's blob I/O, which reads a header block 64 KiB at a
    time."""
    start = (
        f"From: Olivia <{SENDER}>\r\nTo: {ALICE}\r\nSubject: Padded\r\n"
        "Date: Mon, 12 Oct 2026 09:00:00 +0000\r\nMessage-ID: <padded@remote.example>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
    )
    end = "References: <r1@remote.example>\r\n <r2@remote.example>\r\n\r\n"
    fill = block_length - len(start) - len(end)
    fields = ""
    n = 0
    while fill > 0:
        name = f"X-Fill-{n}: "
        value = min(1000, fill - len(name) - 2) if fill > 1030 else fill - len(name) - 2
        fields += name + "f" * value + "\r\n"
        fill -= len(name) + value + 2
        n += 1
    head = start + fields + end
    assert len(head) == block_length, (len(head), block_length)
    text = ("A" * 74 + "\r\n") * (body // 76)
    return (head + text).encode()


def large_photos(**kw: Any) -> bytes:
    """Nine photos of 40 000 bytes: a message of about 480 KiB, over the size from which a message
    is stored (and read) with blob I/O."""
    return photos(count=9, each=40_000, **kw)


def _client_references(env: Env, item: Item) -> None:
    """A References that a client set on the message (what ``message_references`` answers first)."""
    with session_scope(env.factory) as session:
        row = session.get(Item, item.id)
        assert row is not None
        row.properties.append(
            ItemProperty(
                prop_key=CLIENT_REFERENCES,
                prop_type=PT_TEXT,
                value_text="<client-1@remote.example>\r\n <client-2@remote.example>",
            )
        )
        session.flush()


#: The messages a reply or a forward answers, by name: what arrives in Alice's Inbox.
SOURCES_219: dict[str, Callable[[], bytes]] = {
    "a plain note": lambda: inbound_of(note()),
    "a note with References, folded": references_note,
    "a note with References on one line": lambda: references_note(folded=False),
    "a note with References and no In-Reply-To": lambda: references_note(in_reply_to=False),
    "a note with no Message-ID": lambda: references_note(message_id=False),
    "a note whose References a client set": lambda: inbound_of(note()),
    "nine small photos": lambda: inbound_of(photos(bcc=DAN)),
    "nine large photos": lambda: inbound_of(large_photos(seed=2)),
    "nine large photos with References": lambda: with_envelope(
        large_photos(seed=3),
        to=ALICE,
        sender=SENDER,
        extra=("References: <p1@remote.example> <p2@remote.example>", "In-Reply-To: <p2@x>"),
    ),
    "html with inline images": lambda: inbound_of(html_with_inline_images()),
    "a calendar request": lambda: calendar_from_its_organizer("REQUEST"),
    "a winmail.dat": lambda: inbound_of(winmail()),
    "bare LF line ends": lambda: inbound_of(lf(photos(count=3, seed=3))),
    "lone CR line ends": lambda: inbound_of(cr(photos(count=3, seed=4))),
    "long folded headers": lambda: unstamped_to_alice(long_folded_headers()),
    "8-bit headers": lambda: unstamped_to_alice(latin1_headers()),
    "a word that decodes to a line break": line_break_word,
    "a header block of 65536 bytes": lambda: exact_block_note(65_536),
    "a header block of 65537 bytes": lambda: exact_block_note(65_537),
    "a header block of 65539 bytes": lambda: exact_block_note(65_539),
    "a header block of 140000 bytes": lambda: exact_block_note(140_000),
}
#: What is done to a source's row after it is stored, by name.
SOURCE_ROWS_219: dict[str, Callable[[Env, Item], None]] = {
    "a note whose References a client set": _client_references,
}


def unstamped_to_alice(raw: bytes) -> bytes:
    """``raw`` as it is, to Alice (the shapes that carry 8-bit or folded headers are not rewritten
    by ``with_envelope``: it would change the very thing they are)."""
    return raw.replace(f"To: {BOB},".encode(), f"To: {ALICE},".encode(), 1).replace(
        b"To: bob@example.com, carol@remote.example", f"To: {ALICE}".encode(), 1
    )


def respond_xml(
    element: str,
    item_id: str,
    disposition: str,
    *,
    to: tuple[str, ...] = (),
    sender: str | None = None,
    whole_body: str | None = None,
) -> str:
    """A CreateItem of a response object: ``element`` is ReplyToItem, ReplyAllToItem or ForwardItem.
    The recipients are the ones the answer implies unless ``to`` names some; ``sender`` is the
    address the answer is asked to come from; ``whole_body`` is the answer's whole body."""
    recipients = (
        "<t:ToRecipients>"
        + "".join(f"<t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox>" for a in to)
        + "</t:ToRecipients>"
        if to
        else ""
    )
    sent_from = (
        f"<t:From><t:Mailbox><t:EmailAddress>{sender}</t:EmailAddress></t:Mailbox></t:From>"
        if sender
        else ""
    )
    body = (
        f'<t:Body BodyType="Text">{whole_body}</t:Body>'
        if whole_body is not None
        else '<t:NewBodyContent BodyType="Text">Thanks, more below.</t:NewBodyContent>'
    )
    return (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:{element}>'
        f"{recipients}{sent_from}{body}"
        f'<t:ReferenceItemId Id="{item_id}"/></t:{element}></m:Items></m:CreateItem>'
    )


#: path -> (the response object, the disposition, who it is sent to, the From it asks for).
RESPONSES_219: dict[str, tuple[str, str, tuple[str, ...], str | None]] = {
    "ews_reply_sendonly": ("ReplyToItem", "SendOnly", (), None),
    "ews_reply_saved": ("ReplyToItem", "SendAndSaveCopy", (), None),
    "ews_reply_saveonly": ("ReplyToItem", "SaveOnly", (), None),
    "ews_reply_saved_alias": ("ReplyToItem", "SendAndSaveCopy", (), ALICE_ALIAS),
    "ews_replyall_saved": ("ReplyAllToItem", "SendAndSaveCopy", (), None),
    "ews_forward_sendonly": ("ForwardItem", "SendOnly", (CAROL,), None),
    "ews_forward_saved": ("ForwardItem", "SendAndSaveCopy", (CAROL,), None),
    "ews_forward_saveonly": ("ForwardItem", "SaveOnly", (CAROL,), None),
    "ews_forward_local_saved": ("ForwardItem", "SendAndSaveCopy", (BOB, CAROL), None),
}


async def ews_respond(env: Env, raw: bytes, path: str, shape: str) -> dict[str, Any]:
    """A reply or a forward of the message ``raw`` that is in Alice's Inbox."""
    element, disposition, to, sender = RESPONSES_219[path]
    client = await with_servers(env)
    source = store(env, raw, SpecialFolder.INBOX)
    if shape in SOURCE_ROWS_219:
        SOURCE_ROWS_219[shape](env, source)
    reference = encode_item_id(source.mailbox_id, source.mid)
    inner = respond_xml(element, reference, disposition, to=to, sender=sender)
    return {"answer": await _ews(client, inner)}


# -- UpdateItem with a sending disposition -------------------------------------------------------


def _bcc_rows(*addresses: str) -> Callable[[Env, Item], None]:
    """Blind recipients the draft holds as rows (a draft made by CreateItem has them)."""

    def add(env: Env, item: Item) -> None:
        with session_scope(env.factory) as session:
            row = session.get(Item, item.id)
            assert row is not None
            for address in addresses:
                row.recipients.append(
                    Recipient(
                        recipient_type=RecipientType.BCC,
                        email_address=address,
                        display_name=address.split("@")[0].title(),
                    )
                )
            session.flush()

    return add


def _signed_draft() -> bytes:
    return (
        f"From: Alice <{ALICE}>\r\nTo: {BOB}, {CAROL}\r\nSubject: A signed draft\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <signed-1@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: multipart/signed; "
        'protocol="application/pkcs7-signature"; micalg=sha-256; boundary="sig"\r\n\r\n'
        "--sig\r\nContent-Type: text/plain\r\n\r\n"
        "The signed text\r\n--sig\r\nContent-Type: application/pkcs7-signature; "
        'name="smime.p7s"\r\nContent-Transfer-Encoding: base64\r\n\r\nAAAAAAAA\r\n--sig--\r\n'
    ).encode()


def _without_recipients() -> bytes:
    return (
        f"From: Alice <{ALICE}>\r\nSubject: Nobody\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <nobody-1@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nNo one.\r\n"
    ).encode()


def _over_the_header_limit() -> bytes:
    pad = "".join(f"X-Pad-{n}: {'x' * 900}\r\n" for n in range(330))
    return note(bcc=DAN).replace(b"Subject: Hello\r\n", b"Subject: Hello\r\n" + pad.encode())


#: The drafts an UpdateItem edits and sends, by name: the draft as it is stored in Drafts, and what
#: is done to its row after it is stored.
DRAFTS_219: dict[str, tuple[Callable[[], bytes], Callable[[Env, Item], None] | None]] = {
    "a plain note": (note, None),
    "a note with no Date or Message-ID": (lambda: note(stamped=False), None),
    "a note with a Bcc header": (lambda: note(bcc=DAN), None),
    "a note with a Bcc header and a Bcc row": (lambda: note(bcc=DAN), _bcc_rows(DAN, ERIN)),
    "nine small photos with a Bcc header": (lambda: photos(bcc=DAN), None),
    "nine large photos with a Bcc header": (lambda: large_photos(bcc=DAN), None),
    "nine large photos with a Bcc row": (lambda: large_photos(seed=5), _bcc_rows(DAN)),
    "nine large photos, no Date or Message-ID": (
        lambda: large_photos(stamped=False, seed=2, bcc=DAN),
        None,
    ),
    "html with inline images": (html_with_inline_images, None),
    "an alias From and Bcc rows": (
        lambda: with_envelope(photos(count=3, each=9_000), sender=ALICE_ALIAS),
        _bcc_rows(DAN, ERIN),
    ),
    "an alias From and a large message": (
        lambda: with_envelope(large_photos(seed=6), sender=ALICE_ALIAS, bcc=DAN),
        _bcc_rows(ERIN),
    ),
    "bare LF line ends": (lambda: lf(photos(bcc=DAN, seed=3)), None),
    "lone CR line ends": (lambda: cr(photos(bcc=DAN, seed=4, count=3)), None),
    "long folded headers": (long_folded_headers, None),
    "8-bit headers": (latin1_headers, None),
    "a word that decodes to a line break": (line_break_word, None),
    "a winmail.dat": (winmail, None),
    "a calendar request": (lambda: calendar("REQUEST"), None),
    "a signed message": (_signed_draft, None),
    "From someone else": (
        lambda: note().replace(f"From: Alice <{ALICE}>".encode(), b"From: Eve <eve@evil.example>"),
        None,
    ),
    "nobody to send to": (_without_recipients, None),
    "a header block over the limit": (_over_the_header_limit, None),
    **{
        f"three photos of {size} bytes": (
            lambda size=size: photos(count=3, each=size, seed=size % 97 + 1, bcc=DAN),
            None,
        )
        for size in (0, 1, 56, 57, 58, 1824, 58_368, 58_369)
    },
}

#: What the UpdateItem changes: ``subject`` and ``body`` change what the MIME carries (the draft's
#: MIME is composed again from its rows), ``flag`` does not, ``bcc`` adds a blind recipient.
UPDATES_219 = ("subject", "body", "flag", "bcc")
_UPDATE_DIRECTIVES = {
    "subject": (
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
        "<t:Message><t:Subject>Final subject</t:Subject></t:Message></t:SetItemField>"
    ),
    "body": (
        '<t:SetItemField><t:FieldURI FieldURI="item:Body"/>'
        '<t:Message><t:Body BodyType="HTML">&lt;p&gt;New words, caf&#233;&lt;/p&gt;</t:Body>'
        "</t:Message></t:SetItemField>"
    ),
    "flag": (
        '<t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
        "<t:Message><t:IsRead>true</t:IsRead></t:Message></t:SetItemField>"
    ),
    "bcc": (
        '<t:SetItemField><t:FieldURI FieldURI="message:BccRecipients"/><t:Message>'
        f"<t:BccRecipients><t:Mailbox><t:EmailAddress>{ERIN}</t:EmailAddress></t:Mailbox>"
        "</t:BccRecipients></t:Message></t:SetItemField>"
    ),
}


#: The updates that name the folder the Sent copy is filed in, and the folder they name.
_UPDATE_FOLDERS = {
    "subject, saved in Drafts": '<t:DistinguishedFolderId Id="drafts"/>',
    "subject, saved in a missing folder": '<t:FolderId Id="AAAAAAAA"/>',
}


def update_xml(item_id: str, disposition: str, kind: str) -> str:
    """An UpdateItem of the draft that makes the change ``kind`` and sends it as ``disposition``."""
    saved = (
        f"<m:SavedItemFolderId>{_UPDATE_FOLDERS[kind]}</m:SavedItemFolderId>"
        if kind in _UPDATE_FOLDERS
        else ""
    )
    directive = _UPDATE_DIRECTIVES["subject" if kind in _UPDATE_FOLDERS else kind]
    return (
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="{disposition}">'
        f"{saved}"
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item_id}"/><t:Updates>'
        f"{directive}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


#: path -> the disposition an UpdateItem sends with.
UPDATE_PATHS_219 = {"ews_update_sendonly": "SendOnly", "ews_update_saved": "SendAndSaveCopy"}


async def ews_update_send(env: Env, raw: bytes, path: str, shape: str) -> dict[str, Any]:
    """The draft ``raw`` (``shape`` is ``"<draft> / <update>"``), stored in Drafts, edited and sent
    by one UpdateItem."""
    name, _, kind = shape.rpartition(" / ")
    client = await with_servers(env)
    draft = store(env, raw, SpecialFolder.DRAFTS)
    after = DRAFTS_219[name][1]
    if after is not None:
        after(env, draft)
    reference = encode_item_id(draft.mailbox_id, draft.mid)
    return {"answer": await _ews(client, update_xml(reference, UPDATE_PATHS_219[path], kind))}


# -- EAS SmartForward, the Forwardees form -------------------------------------------------------


def comment_of(n: int, line: str = "Please come to the planning meeting, café.\n") -> str:
    return (line * (n // len(line) + 1))[:n]


def comment_of_bytes(n: int, line: str = "Please come to the planning meeting.\n") -> str:
    """A comment that is exactly ``n`` bytes in UTF-8 and that the server's conversion to plain text
    leaves as it is (the cap on a Forwardees comment is on that text's
    length in bytes). ``line`` is ASCII, so a character is a byte; the text neither starts nor ends
    in white space (it would be stripped), and no line ends in a space or follows an empty one."""
    text = (line * (n // len(line) + 1))[:n]
    return text[:-1] + "x" if text[-1:].isspace() else text


#: The comments a Forwardees forward carries, by name: ``(Type of the Body, the comment)``.
COMMENTS_219: dict[str, tuple[str, str]] = {
    "a short comment": ("1", "Please come to the planning meeting.\n"),
    "a comment with accents": ("1", "Réunion à 9 h, café offert ☃\nÀ bientôt\n"),
    "no comment": ("1", ""),
    "a comment of spaces": ("1", "   \n  \r\n "),
    "a comment of every kind of line break": ("1", "one\r\ntwo\rthree\nfour\r\n\r\n\nfive  \r\r\n"),
    "a comment with lines over 78 characters": ("1", ("word " * 40 + "\n") * 5),
    "a comment with a line over 998 characters": ("1", "x" * 2000 + "\ntail\n"),
    "a comment of 300 KiB": ("1", comment_of(300 * 1024)),
    "a comment of 300 KiB of plain ASCII": ("1", comment_of(300 * 1024, "Plain words here.\n")),
    "an HTML comment": ("2", "<html><body><p>Hello <b>all</b></p><p>caf&#233;</p></body></html>"),
    "a comment with a line that starts like a boundary": ("1", "--x\n--y--\nFrom here\n"),
}
#: The forwards that are not a comment: a Body of a Type the server cannot read, or the forms it
#: refuses (their statuses come before anything is composed).
FORWARDEES_OTHER_219 = (
    "two forwardees",
    "a forwardee with a name",
    "a body of another type",
    "a request with a Mime",
    "a source that is not a calendar item",
    "a retry of the same ClientId",
    "an account that is not the primary one",
)


def forwardees_request(
    fid: str,
    mid: str,
    client_id: str,
    comment: str | None,
    *,
    kind: str = "1",
    people: tuple[tuple[str, str], ...] = (("", CAROL),),
) -> WbxmlElement:
    request = WbxmlElement("ComposeMail", "SmartForward")
    request.add(WbxmlElement("ComposeMail", "ClientId", text=client_id))
    source = request.add(WbxmlElement("ComposeMail", "Source"))
    source.add(WbxmlElement("ComposeMail", "FolderId", text=fid))
    source.add(WbxmlElement("ComposeMail", "ItemId", text=mid))
    forwardees = request.add(WbxmlElement("ComposeMail", "Forwardees"))
    for name, address in people:
        person = forwardees.add(WbxmlElement("ComposeMail", "Forwardee"))
        person.add(WbxmlElement("ComposeMail", "Email", text=address))
        if name:
            person.add(WbxmlElement("ComposeMail", "Name", text=name))
    if comment is not None:
        body = request.add(WbxmlElement("AirSyncBase", "Body"))
        body.add(WbxmlElement("AirSyncBase", "Type", text=kind))
        body.add(WbxmlElement("AirSyncBase", "Data", text=comment))
    return request


async def calendar_item(env: Env, phone: EasClient, *, photos_count: int = 0) -> tuple[str, str]:
    """An appointment in Alice's Calendar, added the way a phone adds one: ``(folder id,
    ServerId)``."""
    with session_scope(env.factory) as session:
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox_of(session, ALICE).id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert folder is not None
        fid = str(folder.fid)
    key = (await phone.sync(fid, "0")).find("SyncKey")
    assert key is not None and key.text
    application = WbxmlElement("AirSync", "ApplicationData")
    application.add(WbxmlElement("Calendar", "Subject", text="Planning"))
    application.add(WbxmlElement("Calendar", "StartTime", text="20261113T090000Z"))
    application.add(WbxmlElement("Calendar", "EndTime", text="20261113T093000Z"))
    application.add(WbxmlElement("Calendar", "AllDayEvent", text="0"))
    application.add(WbxmlElement("Calendar", "UID", text="forwardees-19-uid"))
    added = await phone.sync_add(fid, key.text, "ev-19", application)
    server_id = added.find("Responses")
    assert server_id is not None
    found = server_id.find("Add")
    assert found is not None
    mid_el = found.find("ServerId")
    assert mid_el is not None and mid_el.text
    return fid, mid_el.text


async def eas_forwardees(env: Env, path: str, shape: str) -> dict[str, Any]:
    """A Forwardees forward of an appointment, with the comment (or the request) ``shape`` names."""
    client = await with_servers(env)
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    fid, mid = await calendar_item(env, phone)
    answers: list[str] = []
    if shape in COMMENTS_219:
        kind, comment = COMMENTS_219[shape]
        request = forwardees_request(fid, mid, "fw-1", comment, kind=kind)
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "two forwardees":
        request = forwardees_request(
            fid, mid, "fw-1", "To you both.\n", people=(("Carol C", CAROL), ("", DAN))
        )
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "a forwardee with a name":
        request = forwardees_request(fid, mid, "fw-1", "Hi.\n", people=(('Zoë, "Q" Ünder', CAROL),))
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "a body of another type":
        request = forwardees_request(fid, mid, "fw-1", "x", kind="4")
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "a request with a Mime":
        request = forwardees_request(fid, mid, "fw-1", "x")
        request.add(WbxmlElement("ComposeMail", "Mime", data=b"From: a@b\r\n\r\nx"))
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "a source that is not a calendar item":
        item = store(env, note(), SpecialFolder.INBOX)
        request = forwardees_request(fid, str(item.mid), "fw-1", "x")
        answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "a retry of the same ClientId":
        for _ in range(2):
            request = forwardees_request(fid, mid, "fw-1", "Once only.\n")
            answers.append(_status(await phone.send("SmartForward", request)))
    elif shape == "an account that is not the primary one":
        request = forwardees_request(fid, mid, "fw-1", "Other account.\n")
        request.add(WbxmlElement("ComposeMail", "AccountId", text="not-the-primary"))
        answers.append(_status(await phone.send("SmartForward", request)))
    else:  # pragma: no cover
        raise AssertionError(shape)
    return {"answer": answers}


# -- The web's Send of a reply or a forward ------------------------------------------------------


async def web_answer(env: Env, raw: bytes, path: str, shape: str) -> dict[str, Any]:
    """The web's Send of a reply to (``web_reply``) or a forward of (``web_forward``, which takes
    the original's files along) the message ``raw`` that is in Alice's Inbox, with the steps of
    the route: the draft is saved first, then read, loaded, prepared and committed."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.smtp.submission import LargeMessageSlot

    forward = path == "web_forward"
    original = store(env, raw, SpecialFolder.INBOX)
    if shape in SOURCE_ROWS_219:
        SOURCE_ROWS_219[shape](env, original)
    with session_scope(env.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
        row = session.get(Item, original.id)
        assert row is not None
        files = tuple(sorted(a.attach_number for a in row.attachments if not a.is_inline))
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender="",
        to=(Person("", CAROL if forward else SENDER),),
        cc=(),
        bcc=(Person("", DAN),),
        subject="Fwd: Photos" if forward else "Re: Photos",
        body=drafts.clean_body("<p>Thanks</p><p>café ☃</p>"),
        in_reply_to="" if forward else "<third@remote.example>",
        references="" if forward else "<first@remote.example> <third@remote.example>",
        source=f"{104 if forward else 102}:{original.mid}",
        forward_from=original.mid if forward else None,
        forward_keep=files if forward else (),
    )
    with session_scope(env.factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None, saved
    mid = saved.mid

    def send() -> str:
        with session_scope(env.read_factory) as session:
            facts = drafts.read_send(session, mailbox_id, user_id, data, mid, snapshot=False)
        slot = LargeMessageSlot()
        try:
            facts = drafts.load_send(
                env.factory, env.read_factory, mailbox_id, facts, slot, *limits_argument()
            )
            if facts.outcome is not None:
                return facts.outcome.status
            prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
            if prepared.refusal is not None:
                return f"refused: {prepared.refusal}"
            with session_scope(env.factory) as session:
                outcome = drafts.commit_web_send(
                    session, mailbox_id, user_id, data, prepared, slot=slot
                )
            return outcome.status
        finally:
            slot.release()

    return {"answer": await asyncio.to_thread(send)}


# -- The matrix ----------------------------------------------------------------------------------

_MAIN_SOURCES = tuple(SOURCES_219)
_FEW_SOURCES = (
    "a plain note",
    "a note with References, folded",
    "nine large photos with References",
    "html with inline images",
    "a header block of 65537 bytes",
)

MATRIX_219: dict[str, tuple[str, ...]] = {
    "ews_reply_sendonly": _MAIN_SOURCES,
    "ews_reply_saved": _MAIN_SOURCES,
    "ews_forward_sendonly": _MAIN_SOURCES,
    "ews_forward_saved": _MAIN_SOURCES,
    "ews_reply_saveonly": _FEW_SOURCES,
    "ews_reply_saved_alias": _FEW_SOURCES,
    "ews_replyall_saved": _FEW_SOURCES,
    "ews_forward_saveonly": _FEW_SOURCES,
    "ews_forward_local_saved": _FEW_SOURCES,
    **{
        path: (
            *(f"{name} / subject" for name in DRAFTS_219),
            "a plain note / body",
            "a note with a Bcc header / body",
            "nine large photos with a Bcc header / body",
            "an alias From and Bcc rows / body",
            "a plain note / flag",
            "a note with a Bcc header / flag",
            "a note with a Bcc header and a Bcc row / flag",
            "nine large photos with a Bcc header / flag",
            "bare LF line ends / flag",
            "a signed message / flag",
            "a calendar request / flag",
            "From someone else / flag",
            "a plain note / bcc",
            "a note with a Bcc header and a Bcc row / bcc",
            "nine small photos with a Bcc header / bcc",
            "an alias From and Bcc rows / bcc",
            "a plain note / subject, saved in Drafts",
            "nine large photos with a Bcc header / subject, saved in Drafts",
            "a plain note / subject, saved in a missing folder",
        )
        for path in UPDATE_PATHS_219
    },
    "eas_forwardees": (*COMMENTS_219, *FORWARDEES_OTHER_219),
    **dict.fromkeys(
        ("web_reply", "web_forward"),
        (
            "a plain note",
            "a note with References, folded",
            "a note whose References a client set",
            "nine small photos",
            "nine large photos",
            "nine large photos with References",
            "html with inline images",
            "a header block of 65537 bytes",
        ),
    ),
}

CASES_219 = [(path, shape) for path, shapes in MATRIX_219.items() for shape in shapes]


async def run_case_219(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path of :data:`MATRIX_219` on one shape, in a fresh world: what :func:`run_case_218`
    makes."""
    # (the invite a Forwardees forward carries is stamped with the moment it is made)
    monkeypatch.setattr("pyexchangeserver.meetings._now_compact", lambda: "20261015T080000Z")
    with scenario_world(tmp_path, monkeypatch) as (env, logs):
        result: dict[str, Any]
        try:
            if path in RESPONSES_219:
                result = await ews_respond(env, SOURCES_219[shape](), path, shape)
            elif path in UPDATE_PATHS_219:
                name = shape.rpartition(" / ")[0]
                result = await ews_update_send(env, DRAFTS_219[name][0](), path, shape)
            elif path == "eas_forwardees":
                result = await eas_forwardees(env, path, shape)
            elif path in ("web_reply", "web_forward"):
                result = await web_answer(env, SOURCES_219[shape](), path, shape)
            else:  # pragma: no cover
                raise AssertionError(path)
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {**result, "logs": sorted(logs), **dump_world(env.factory)}
