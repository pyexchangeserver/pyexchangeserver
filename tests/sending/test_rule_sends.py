"""A rule's forward, redirect or reply leaves the delivery's transaction.

A matched forward, forward-as-attachment, redirect or reply-with-template was composed and
submitted INSIDE the delivery's write transaction (``rules/engine.py`` called ``submit()``):
SQLite's one write lock was held for the whole composition, 3.6 s at 23 MiB of photos in an
earlier measurement and 20 s on a loaded box. Now the engine decides everything it always
decided, inside the transaction, and only RECORDS the send (an outbound row in the new state
``composing``, with a nullable ``compose_spec`` column saying what to compose: one additive
migration); the message is composed after the delivery commits, outside the lock, by the caller
of the delivery from the bytes it still holds, or else by the relay's next pass from the stored
message (``pendingsend.py``).
These tests pin, with the lock probe of ``tests/support/write_lock_probe.py``:

* that an inbound delivery that fires a forward, a redirect and a reply composes, parses and
  serializes nothing inside a write transaction, and starts composing after the delivery's commit;
* that what a recipient is sent is, byte for byte, what the code before this change sent
  (a digest per case, recorded when the verbatim copies of its composition were retired), over
  a corpus, whoever composes it (the delivery's caller from memory, or the relay from the
  stored message): inline and as attachment, HTML and plain, an attachment of a megabyte, a
  winmail.dat, a DKIM-signed redirect that still verifies, with an ARC seal;
* that nothing is lost: a row left ``composing`` by a stopped server is composed and sent by the
  next relay pass; one whose source item was deleted ends ``failed`` and sends nothing; a row that
  met a transient error is tried again, and failed after too many claims;
* that a row is composed ONCE: the delivery's caller and a relay pass racing for it (the claim);
* the migration: round trip, the column nullable and added without rewriting the table, existing
  rows untouched;
* that the previous release, which a rollback runs, ignores a ``composing`` row and loads one;
* the loop safety, and the lock targets with a rule action included;
* the callers that deliver: inbound SMTP, authenticated submission, an EAS and an EWS send.

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import dkim
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from pyexchangeserver.config import Config
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.rules import engine as engine_module
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp import srs, submission
from pyexchangeserver.smtp.auth import submit_as
from pyexchangeserver.smtp.inbound import InboundHandler, stamp_inbound
from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe

OWNER = "alice@example.com"  # the mailbox whose rules fire
LOCAL = "bob@example.com"  # a local mailbox: a forward target, or a sender
SENDER = "olivia@remote.example"  # who the delivered message is from
REMOTE = "dana@remote.example"  # a forward target on another server
OTHER_REMOTE = "erin@remote.example"
SRS_SECRET = "item-2-14-srs-secret"  # noqa: S105 - test fixture value, not a real credential
SRS_DOMAIN = "example.com"
AUTHSERV_ID = "mx.example.com"
PASSWORD = "pw"  # noqa: S105 - test fixture value

#: What the SMTP session says about the peer: the mail comes from outside.
FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": SENDER,
}

NOW = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
#: The day SRS stamps a redirect's envelope with (``SRS0=HHHHHHHH=TT=...``: TT is the day). The
#: digests of ``GOLDEN_SENT`` were recorded on 2026-11-07 with the clock running; a run on any
#: other day made other envelopes (the whole suite of 2026-11-08 failed the redirect cases), so it
#: is fixed to the day of the recording.
SRS_DAY = datetime(2026, 11, 7, 12, 0, 0, tzinfo=UTC)


#: Argon2 is slow on purpose and every test seeds accounts: they share one hash of the password.
_PW_HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


# --------------------------------------------------------------------------- #
# The world, the messages and the rows
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]

    def dispose(self) -> None:
        self.read_engine.dispose()
        self.engine.dispose()


def make_world(path: Path) -> World:
    """A database of its own with Alice (whose rules fire) and Bob, a write engine and the
    read-only engine ``main()`` builds beside it."""
    path.mkdir(parents=True, exist_ok=True)
    url = f"sqlite+pysqlite:///{path / 'world.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (OWNER, LOCAL):
            create_user(session, address, PASSWORD, display_name=address.split("@")[0].title())
    read_engine = create_read_only_engine(url)
    return World(engine, factory, read_engine, create_read_session_factory(read_engine))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = make_world(tmp_path / "one")
    try:
        yield made
    finally:
        made.dispose()


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def add_rule(
    world: World,
    actions: list[dict[str, Any]],
    *,
    address: str = OWNER,
    priority: int = 0,
    stop: bool = False,
    predicate: str = "",
) -> None:
    with session_scope(world.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=_mailbox(session, address).id,
                rule_id=uuid4().hex,
                display_name="rule",
                priority=priority,
                is_enabled=True,
                is_stop=stop,
                conditions_json=json.dumps(
                    {"predicate": predicate, "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps(actions),
            )
        )


def add_template(
    world: World, *, subject: str, body: str, html: bool = False, address: str = OWNER
) -> str:
    """A reply template (a hidden item of the Inbox) and the id a rule names it by."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, address)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        template = create_item(
            session,
            folder=inbox,
            subject=subject,
            is_associated=True,
            body=body,
            native_body_type=2 if html else 1,
        )
        return encode_item_id(mailbox.id, template.mid)


@dataclass(frozen=True)
class Row:
    """One outbound row as plain data."""

    id: int
    state: str
    envelope_from: str
    envelope_to: list[str]
    mime: bytes
    attempts: int
    last_error: str | None
    spec: str | None
    next_attempt_at: datetime | None
    mailbox_id: int | None


def rows(world: World) -> list[Row]:
    with session_scope(world.factory) as session:
        return [
            Row(
                r.id,
                str(r.state),
                r.envelope_from,
                json.loads(r.envelope_to),
                r.mime_blob,
                r.attempts,
                r.last_error,
                getattr(r, "compose_spec", None),
                r.next_attempt_at,
                r.mailbox_id,
            )
            for r in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def inbox(world: World, address: str) -> list[bytes]:
    """The messages in the Inbox of ``address`` (the hidden templates are not among them)."""
    with session_scope(world.factory) as session:
        folder = folder_by_role(session, _mailbox(session, address).id, SpecialFolder.INBOX)
        assert folder is not None
        found = session.scalars(
            select(Item)
            .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
            .order_by(Item.id)
        )
        return [item.mime_blob or b"" for item in found]


def plain(*, to: str = OWNER, subject: str = "Quarterly figures", extra: str = "") -> bytes:
    """A plain note from outside."""
    message = EmailMessage()
    message["From"] = f"Olivia <{SENDER}>"
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    message.set_content("The figures are below.\n" + extra)
    return message.as_bytes()


def with_attachment(size: int, *, name: str = "figures.bin", subject: str = "Photos") -> bytes:
    """A note and one file of random bytes, from outside."""
    message = EmailMessage()
    message["From"] = f"Olivia <{SENDER}>"
    message["To"] = OWNER
    message["Subject"] = subject
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    message.set_content("The file is attached.\n")
    message.add_attachment(
        random.Random(7).randbytes(size),
        maintype="application",
        subtype="octet-stream",
        filename=name,
    )
    return message.as_bytes()


def sink() -> Any:
    """A relay sender that keeps what it is given and accepts it."""

    class Sink:
        def __init__(self) -> None:
            self.sent: list[tuple[str, list[str], bytes]] = []

        async def __call__(
            self, mail_from: str, recipients: list[str], data: bytes
        ) -> dict[str, RecipientOutcome]:
            self.sent.append((mail_from, list(recipients), bytes(data)))
            return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}

    return Sink()


def relay(world: World, sender: Any, *, config: Config | None = None) -> OutboundRelay:
    extra: dict[str, Any] = {} if config is None else {"config": config}
    return OutboundRelay(
        world.factory, sender, read_factory=world.read_factory, batch_size=50, **extra
    )


def make_due(world: World, row_id: int | None = None) -> None:
    """Age the grace of the ``composing`` rows (or one) away, as ten seconds do."""
    with session_scope(world.factory) as session:
        stmt = update(OutboundMessage).where(OutboundMessage.state == "composing")
        if row_id is not None:
            stmt = stmt.where(OutboundMessage.id == row_id)
        session.execute(stmt.values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))


def deliver_without_composing(world: World, raw: bytes, *, config: Config | None = None) -> Session:
    """What a caller that has no composing step does: ``deliver`` and commit. The rules have
    recorded their sends; the returned session still notes them."""
    with session_scope(world.factory) as session:
        deliver(session, _mailbox(session, OWNER), raw, config=config)
    return session


def settle(world: World, session: Session, *, config: Config | None = None) -> None:
    from pyexchangeserver.pendingsend import compose_pending_sends

    compose_pending_sends(world.factory, session, config=config)


# --------------------------------------------------------------------------- #
# 1. Nothing is composed, parsed or serialized inside a write transaction
# --------------------------------------------------------------------------- #


def _every_action_rule(world: World) -> None:
    template = add_template(world, subject="Away", body="I am away until Monday.\n")
    add_rule(
        world,
        [
            {"forward": [REMOTE]},
            {"forwardAsAttachment": [REMOTE]},
            {"redirect": [OTHER_REMOTE]},
            {"replyWithMessage": template},
        ],
    )


def test_a_delivery_that_forwards_redirects_and_replies_holds_the_lock_for_nothing_large(
    world: World,
) -> None:
    """Before the item every one of the four composed inside the delivery's transaction: the
    forward's parse and serialization, the as-attachment forward's, the redirect's header edit and
    ARC hashing, the reply, and ``submit``'s own passes over each, with the lock held."""
    _every_action_rule(world)
    handler = InboundHandler(
        world.factory, config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )

    with lock_probe() as probe:
        keys = handler._deliver([OWNER], with_attachment(1_100_000), **FROM_OUTSIDE)

    probe.assert_nothing_inside_lock()
    assert len(keys) == 1 and len(inbox(world, OWNER)) == 1
    done = rows(world)
    assert [r.state for r in done] == ["queued"] * 4
    assert [r.envelope_to for r in done] == [[REMOTE], [REMOTE], [OTHER_REMOTE], [SENDER]]
    # the probe was watching: the composition ran, after the commit
    outside = [op for op in probe.serializations() if not op.in_write_transaction]
    assert outside, "the forwards' serialization was not seen at all"


def test_the_composition_starts_after_the_deliverys_transaction_has_committed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The builders are called only once the transaction that stored the message and recorded the
    sends has ended, and with no write transaction open in their thread."""
    _every_action_rule(world)
    handler = InboundHandler(
        world.factory, config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )
    seen: list[tuple[str, float, bool]] = []

    def watching(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            seen.append((name, time.monotonic(), probe.write_transaction_open()))
            return original(*args, **kwargs)

        return wrapper

    with lock_probe() as probe:
        for name in (
            "_build_forward_inline",
            "_build_forward_as_attachment",
            "_stamp_auto_submitted",
            "_build_reply_from_template",
        ):
            monkeypatch.setattr(engine_module, name, watching(name, getattr(engine_module, name)))
        handler._deliver([OWNER], plain(), **FROM_OUTSIDE)

    assert [name for name, _, _ in seen] == [
        "_build_forward_inline",
        "_build_forward_as_attachment",
        "_stamp_auto_submitted",
        "_build_reply_from_template",
    ], "the sends are composed in the order the rule recorded them"
    delivery = probe.transactions[0]
    assert delivery.released_at is not None
    for name, at, inside in seen:
        assert not inside, f"{name} ran while its thread held a write transaction"
        assert at >= delivery.released_at, f"{name} ran before the delivery's commit"


# --------------------------------------------------------------------------- #
# 2. What a recipient is sent has not changed: byte for byte, over a corpus
# --------------------------------------------------------------------------- #

_PEM_AND_TXT: tuple[bytes, bytes] | None = None


def _rsa_key_pair() -> tuple[bytes, bytes]:
    """A test RSA key as (PEM private key, DKIM DNS TXT value); made once."""
    global _PEM_AND_TXT  # noqa: PLW0603
    if _PEM_AND_TXT is None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        public = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        _PEM_AND_TXT = (pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public))
    return _PEM_AND_TXT


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The things two runs of one send do not share: the ``Date`` and ``Message-ID`` the wire
    message is stamped with, the day in an SRS envelope, the ``t=`` of an ARC seal, and the
    boundary the standard library draws at random for a multipart message (``reseed`` makes both
    runs draw the same ones)."""
    state = random.getstate()

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return NOW

    monkeypatch.setattr(submission, "datetime", FixedDatetime)
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None, **_: f"<frozen@{domain}>")
    monkeypatch.setattr(dkim, "time", SimpleNamespace(time=lambda: float(NOW.timestamp())))
    monkeypatch.setattr(srs, "time", SimpleNamespace(time=lambda: float(SRS_DAY.timestamp())))
    try:
        yield
    finally:
        random.setstate(state)


def reseed() -> None:
    """The next boundary drawn is the one a run that has just begun would draw."""
    random.seed(20261028)


@dataclass
class Case:
    """One delivery, the rule that fires on it, and what is configured.

    ``later`` is the actions of a second rule, after the first. ``relay`` is whether the relay can
    compose what the case records: not when a later rule deletes the item (the relay composes from
    the stored message by the item's id, which is then gone: the row ends failed, as the brief
    says), where only the delivery's caller, which holds the bytes, sends what today's code sent.
    """

    raw: Callable[[], bytes]
    actions: Callable[[World], list[dict[str, Any]]]
    config: str = "srs"  # "srs", or "arc" (SRS, and a DKIM key + authserv-id: a redirect is sealed)
    later: list[dict[str, Any]] | None = None
    relay: bool = True


def _html_with_inline_image() -> bytes:
    message = EmailMessage()
    message["From"] = f"Olivia <{SENDER}>"
    message["To"] = f"Alice <{OWNER}>, Bob <{LOCAL}>"
    message["Subject"] = "Café menu ☃"
    message["Date"] = "Tue, 27 Oct 2026 09:30:00 +0100"
    message["Message-ID"] = "<menu-1@remote.example>"
    message.set_content("The menu is in HTML.\n")
    message.add_alternative(
        '<html><body><p>Café <b>menu</b></p><img src="cid:logo@remote.example"></body></html>',
        subtype="html",
    )
    html_part = next(p for p in message.iter_parts() if p.get_content_type() == "text/html")
    html_part.add_related(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
        maintype="image",
        subtype="png",
        cid="<logo@remote.example>",
        filename="logo.png",
    )
    message.add_attachment(
        b"%PDF-1.4 " + b"x" * 500,
        maintype="application",
        subtype="pdf",
        filename="résumé of the year.pdf",
    )
    return message.as_bytes()


def _utf8_8bit() -> bytes:
    return (
        f"From: Olivia <{SENDER}>\r\nTo: {OWNER}\r\nSubject: =?utf-8?q?Caf=C3=A9_na=C3=AFve?=\r\n"
        "Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <eightbit@remote.example>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\nCafé naïve, ☃ and more\r\n"
    ).encode()


def _nested_message() -> bytes:
    inner = EmailMessage()
    inner["From"] = "Frank <frank@remote.example>"
    inner["To"] = "Gina <gina@remote.example>"
    inner["Subject"] = "The original"
    inner.set_content("What Frank wrote.\n")
    outer = EmailMessage()
    outer["From"] = f"Olivia <{SENDER}>"
    outer["To"] = OWNER
    outer["Subject"] = "Fwd: the original"
    outer["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    outer["Message-ID"] = "<nested@remote.example>"
    outer.set_content("See what Frank wrote.\n")
    outer.add_attachment(inner)
    return outer.as_bytes()


def _winmail_note() -> bytes:
    stream = tb.tnef(
        tb.file_attachment("report.bin", random.Random(5).randbytes(20_000)),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    message = EmailMessage()
    message["From"] = f"Olivia Outlook <{SENDER}>"
    message["To"] = OWNER
    message["Subject"] = "Q3 numbers"
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message["Message-ID"] = "<q3@remote.example>"
    message.set_content("Both files are in the winmail.dat.\n")
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return message.as_bytes()


def _dkim_signed(canon: tuple[bytes, bytes], *, return_path: bool = False) -> bytes:
    """A real dkimpy-signed message, 8-bit subject and body, as the original sender made it (what
    the server stored then carries a Return-Path of its own in front)."""
    pem, _ = _rsa_key_pair()
    header = (
        f"From: {SENDER}\r\nTo: {OWNER}\r\nSubject: Café quarterly numbers\r\n"
        "Date: Tue, 04 Aug 2026 12:00:00 +0000\r\nMessage-ID: <redirect-dkim@remote.example>\r\n"
    ).encode()
    unsigned = header + b"\r\n" + "Body with non-ASCII: café naïve\r\n".encode()
    signature = dkim.sign(
        unsigned,
        b"sel",
        b"remote.example",
        pem,
        include_headers=[b"from", b"to", b"subject", b"date", b"message-id"],
        canonicalize=canon,
    )
    stored = signature + unsigned
    return (b"Return-Path: <" + SENDER.encode() + b">\r\n" + stored) if return_path else stored


def _stamped(raw: bytes, *methods: str) -> bytes:
    """``raw`` as inbound delivery stamps it: OUR Authentication-Results on top (what ARC reads)."""
    return stamp_inbound(
        raw,
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=list(methods)
        or [f"spf=pass smtp.mailfrom={SENDER}", "dkim=pass header.d=remote.example", "dmarc=pass"],
        now=NOW,
    )


def _forward(*targets: str) -> Callable[[World], list[dict[str, Any]]]:
    return lambda _w: [{"forward": list(targets)}]


def _forward_as_attachment(*targets: str) -> Callable[[World], list[dict[str, Any]]]:
    return lambda _w: [{"forwardAsAttachment": list(targets)}]


def _redirect(*targets: str) -> Callable[[World], list[dict[str, Any]]]:
    return lambda _w: [{"redirect": list(targets)}]


def _reply(*, html: bool = False) -> Callable[[World], list[dict[str, Any]]]:
    def actions(world: World) -> list[dict[str, Any]]:
        template = add_template(
            world,
            subject="Ré: away ☃" if html else "Away",
            body="<p>Back <b>Monday</b>.</p>" if html else "I am away until Monday.\n",
            html=html,
        )
        return [{"replyWithMessage": template}]

    return actions


def _everything(world: World) -> list[dict[str, Any]]:
    template = add_template(world, subject="Away", body="Away.\n")
    return [
        {"forward": [REMOTE, LOCAL]},
        {"forwardAsAttachment": [OTHER_REMOTE]},
        {"redirect": [REMOTE]},
        {"replyWithMessage": template},
        {"categorize": ["Handled"]},
    ]


CORPUS: dict[str, Case] = {
    "forward, plain": Case(plain, _forward(REMOTE)),
    "forward, utf-8 and 8-bit": Case(_utf8_8bit, _forward(REMOTE)),
    "forward, html with an inline image and a named attachment": Case(
        _html_with_inline_image, _forward(REMOTE)
    ),
    "forward, an attached message": Case(_nested_message, _forward(REMOTE)),
    "forward, a winmail.dat": Case(_winmail_note, _forward(REMOTE)),
    "forward, an attachment of 300 KB (written with blob I/O)": Case(
        lambda: with_attachment(300_000), _forward(REMOTE)
    ),
    "forward to a local mailbox and a remote one": Case(plain, _forward(LOCAL, REMOTE)),
    "forward to a local mailbox only": Case(plain, _forward(LOCAL)),
    "forward as attachment, plain": Case(plain, _forward_as_attachment(REMOTE)),
    "forward as attachment, html": Case(_html_with_inline_image, _forward_as_attachment(REMOTE)),
    "forward as attachment, 8-bit": Case(_utf8_8bit, _forward_as_attachment(REMOTE)),
    "forward as attachment, 300 KB": Case(
        lambda: with_attachment(300_000), _forward_as_attachment(REMOTE, LOCAL)
    ),
    "redirect, plain": Case(lambda: plain(), _redirect(REMOTE)),
    "redirect, dkim relaxed/relaxed": Case(
        lambda: _dkim_signed((b"relaxed", b"relaxed"), return_path=True), _redirect(REMOTE)
    ),
    "redirect, dkim simple/simple, 8-bit": Case(
        lambda: _dkim_signed((b"simple", b"simple"), return_path=True), _redirect(REMOTE, LOCAL)
    ),
    "redirect, an Auto-Submitted: no header is replaced": Case(
        lambda: b"Auto-Submitted: no\r\n" + plain(), _redirect(REMOTE)
    ),
    "redirect, ARC-sealed": Case(
        lambda: _stamped(_dkim_signed((b"relaxed", b"relaxed"))), _redirect(REMOTE), "arc"
    ),
    "redirect, ARC-sealed, an arc=temperror verdict is sealed as fail": Case(
        lambda: _stamped(
            _dkim_signed((b"simple", b"simple")),
            f"spf=pass smtp.mailfrom={SENDER}",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            "arc=temperror",
        ),
        _redirect(REMOTE, LOCAL),
        "arc",
    ),
    "reply, plain template": Case(plain, _reply()),
    "reply, html template with a non-ASCII subject": Case(plain, _reply(html=True)),
    "reply, to a message with no Message-ID": Case(
        lambda: (
            b"From: Olivia <olivia@remote.example>\r\nTo: alice@example.com\r\n"
            b"Subject: no id\r\n\r\nhello\r\n"
        ),
        _reply(),
    ),
    "all four actions and a categorize, in one rule": Case(plain, _everything),
    "a forward, and a later rule deletes the item": Case(
        plain, _forward(REMOTE, LOCAL), later=[{"delete": True}], relay=False
    ),
    "a redirect, and a later rule moves the item to Deleted Items": Case(
        plain,
        _redirect(REMOTE),
        later=[{"move": "deleted"}],
    ),
}

#: Each case composed by the delivery's caller, and by the relay where it can.
PAIRS = [
    (name, via)
    for name, case in CORPUS.items()
    for via in ("caller", "relay")
    if via == "caller" or case.relay
]


def _add_later_rule(world: World, case: Case) -> None:
    """The case's second rule, which runs after the first (and may move or delete the item)."""
    if case.later is None:
        return
    actions = []
    for action in case.later:
        if "move" in action:  # (the folder is named by its role in the corpus)
            with session_scope(world.factory) as session:
                folder = folder_by_role(session, _mailbox(session, OWNER).id, SpecialFolder.DELETED)
                assert folder is not None
                action = {"move": folder.fid}
        actions.append(action)
    add_rule(world, actions, priority=1)


def _config_for(case: Case, tmp_path: Path) -> Config:
    if case.config == "srs":
        return Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    key = tmp_path / "dkim.pem"
    key.write_bytes(_rsa_key_pair()[0])
    return Config(
        srs_secret=SRS_SECRET,
        srs_domain=SRS_DOMAIN,
        dkim_domain="example.com",
        dkim_selector="sel",
        dkim_key_path=key,
        authserv_id=AUTHSERV_ID,
    )


@dataclass(frozen=True)
class Seen:
    """What recipients are sent: each outbound row (what the relay will send) and what was filed
    in each local Inbox."""

    outbound: list[tuple[str, str, tuple[str, ...], bytes]]
    inboxes: dict[str, list[bytes]]


def _seen(world: World) -> Seen:
    return Seen(
        [(r.state, r.envelope_from, tuple(r.envelope_to), r.mime) for r in rows(world)],
        {address: inbox(world, address) for address in (OWNER, LOCAL)},
    )


def _stable(blob: bytes) -> bytes:
    """``blob`` without what differs from one run to the next: the signature values (the test's RSA
    key is made at random once per run), the times the signers wrote, the random multipart
    boundaries and ids some builders mint."""
    blob = re.sub(rb"\bb=(?:[A-Za-z0-9+/=]|\r\n[ \t])+", b"b=SIGNATURE", blob)
    blob = re.sub(rb"\bt=\d+", b"t=TIME", blob)
    blob = re.sub(rb"=+\d{15,}==", b"=BOUNDARY==", blob)
    return re.sub(rb"[0-9a-f]{32}", b"UUID", blob)


def _digest_seen(seen: Seen) -> str:
    """A short digest of what recipients were sent (``Seen``), without the signature values."""
    outbound = [(*row[:3], _stable(row[3])) for row in seen.outbound]
    inboxes = {a: [_stable(m) for m in messages] for a, messages in seen.inboxes.items()}
    return hashlib.sha256(repr((outbound, inboxes)).encode()).hexdigest()[:24]


#: case name -> the digest of what the engine as it was (composing and submitting inside the
#: delivery's transaction) sent for it: recorded 2026-11-07 from the verbatim copy of that
#: engine, which this test used to run beside the new one; ``caller`` and ``relay`` equal it.
GOLDEN_SENT: dict[str, str] = {
    "forward, plain": "926f45fc009c85dfd8df785a",
    "forward, utf-8 and 8-bit": "527ad516c902977f607e3c5c",
    "forward, html with an inline image and a named attachment": "a0bae2fc81d7ff0e4dbbdcfc",
    "forward, an attached message": "346040d628435843a5791bee",
    "forward, a winmail.dat": "a47b9a4737b63053215ddbd0",
    "forward, an attachment of 300 KB (written with blob I/O)": "b6dcba1d9474935ac812d990",
    "forward to a local mailbox and a remote one": "6f82432e69e4015fb4e57ddc",
    "forward to a local mailbox only": "a58509a1c45717cb0a0dc905",
    "forward as attachment, plain": "63635b8b97519463cfe858c3",
    "forward as attachment, html": "2af62f078a9ac8333566e262",
    "forward as attachment, 8-bit": "a0f784242a3ca179c4b022aa",
    "forward as attachment, 300 KB": "8a6433f22c9e57cc4ede5487",
    "redirect, plain": "bee20553355a093702bc2068",
    "redirect, dkim relaxed/relaxed": "9cbf1f05207f5d6d2d366909",
    "redirect, dkim simple/simple, 8-bit": "db23321bf1fd488818561f68",
    "redirect, an Auto-Submitted: no header is replaced": "d60b8e876a6c6067ca0e35a4",
    "redirect, ARC-sealed": "a02007817eb8822082fdc072",
    "redirect, ARC-sealed, an arc=temperror verdict is sealed as fail": "de856373c61db5c2d850d3dd",
    "reply, plain template": "1ecbc32d2d8ae119acaa886a",
    "reply, html template with a non-ASCII subject": "eb61982b319d85b9bb443d51",
    "reply, to a message with no Message-ID": "e9dc51240bd7c78458608c6a",
    "all four actions and a categorize, in one rule": "e663f34f658c22dd1c3740dc",
    "a forward, and a later rule deletes the item": "73acd44d9d3da87a60e73cbd",
    "a redirect, and a later rule moves the item to Deleted Items": "2cf9cac6b6258e11983d33fc",
}


def _run_now(world: World, case: Case, raw: bytes, config: Config, *, via: str) -> Seen:
    """The delivery as it is: the sends are recorded, then composed by the delivery's caller
    (``via="caller"``) or, nobody having done it, by the relay (``via="relay"``)."""
    from pyexchangeserver.pendingsend import compose_stored_send, due_pending_ids

    add_rule(world, case.actions(world))
    _add_later_rule(world, case)
    session = deliver_without_composing(world, raw, config=config)
    assert all(r.state == "composing" for r in rows(world)), "recorded, not composed"
    reseed()
    if via == "caller":
        settle(world, session, config=config)
    else:
        make_due(world)
        for row_id in due_pending_ids(world.read_factory, 50):
            assert compose_stored_send(world.factory, world.read_factory, row_id, config=config)
    return _seen(world)


@pytest.mark.parametrize(("name", "via"), PAIRS)
def test_what_a_recipient_is_sent_is_what_the_code_before_sent(
    world: World,
    tmp_path: Path,
    frozen: None,
    name: str,
    via: str,
) -> None:
    """The delivery through the engine as it is (the sends recorded, then composed) leaves the rows,
    in their states with their envelopes and bytes, and the copies in the local Inboxes, that the
    engine as it was left composing inside the transaction (``GOLDEN_SENT``: a digest for each
    case, recorded when the verbatim copies of that engine were retired; the
    signature values and times of a DKIM or ARC case are left out of it, the test's RSA key being
    made at random). ``caller`` is the delivery's caller composing right after its commit, from
    the bytes it holds; ``relay`` is the relay's pass, composing from the stored message by the
    source item's id: both give the one digest."""
    case = CORPUS[name]
    config = _config_for(case, tmp_path)
    raw = case.raw()  # (one message: some builders mint a Message-ID)
    new = _run_now(world, case, raw, config, via=via)

    assert new.outbound, "the corpus case sends nothing: it proves nothing"
    assert _digest_seen(new) == GOLDEN_SENT[name], f"{name}: {_digest_seen(new)}"


def test_a_dkim_signed_redirect_still_verifies_and_an_arc_sealed_one_validates(
    world: World, tmp_path: Path, frozen: None
) -> None:
    """What the byte comparison is for: the original sender's signature verifies on the redirect
    as it is queued, and the ARC set is a valid chain (``cv=pass`` for a chain of one)."""
    config = _config_for(CORPUS["redirect, ARC-sealed"], tmp_path)
    _, txt = _rsa_key_pair()
    add_rule(world, [{"redirect": [REMOTE]}])
    session = deliver_without_composing(
        world, _stamped(_dkim_signed((b"simple", b"simple"), return_path=True)), config=config
    )
    settle(world, session, config=config)

    (row,) = rows(world)
    wire = row.mime
    assert wire.startswith(b"ARC-Seal:")
    assert b"Return-Path:" not in wire.split(b"\r\n\r\n")[0], (
        "the stored copy's Return-Path is dropped"
    )
    assert b"Auto-Submitted: auto-forwarded\r\n" in wire
    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)
    cv, _result, reason = dkim.arc_verify(wire, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason
    assert row.envelope_from.startswith("SRS0=") and row.envelope_from.endswith(f"@{SRS_DOMAIN}")


# --------------------------------------------------------------------------- #
# 3. Nothing is lost
# --------------------------------------------------------------------------- #


def test_a_delivery_records_its_send_as_a_composing_row_and_composes_nothing(
    world: World,
) -> None:
    """What is in the row when the delivery's transaction commits: no message, no recipient, the
    state, and the spec: the action, the resolved recipients, the source item, the template."""
    template = add_template(world, subject="Away", body="Away.\n")
    add_rule(world, [{"forward": [REMOTE, OWNER, SENDER]}, {"replyWithMessage": template}])
    deliver_without_composing(world, plain())

    forward, reply = rows(world)
    for row in (forward, reply):
        assert row.state == "composing" and row.mime == b"" and row.envelope_to == []
        assert row.attempts == 0
        assert row.next_attempt_at is not None and row.next_attempt_at > datetime.now(UTC)
    assert forward.spec is not None and reply.spec is not None
    first, second = json.loads(forward.spec), json.loads(reply.spec)
    with session_scope(world.factory) as session:
        source = session.scalar(
            select(Item.id).where(
                Item.mailbox_id == forward.mailbox_id, Item.is_associated.is_(False)
            )
        )
        template_id = session.scalar(select(Item.id).where(Item.is_associated.is_(True)))
    assert first["action"] == "forward" and first["item"] == source
    assert first["recipients"] == [REMOTE], "the owner and the original sender are dropped"
    assert second["action"] == "replyWithMessage" and second["recipients"] == [SENDER]
    assert second["template"] == template_id and second["item"] == source
    assert first["token"] != second["token"]


def test_the_sender_of_a_redirect_is_recorded_with_it(world: World) -> None:
    add_rule(world, [{"redirect": [REMOTE]}])
    deliver_without_composing(
        world, plain(), config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )

    (row,) = rows(world)
    assert row.state == "composing" and row.mime == b""
    assert row.envelope_from.startswith("SRS0=") and row.spec is not None
    assert json.loads(row.spec)["srs_from"] == row.envelope_from


async def test_a_row_left_composing_by_a_stopped_server_is_composed_and_sent_by_the_next_relay_pass(
    world: World,
) -> None:
    """The server stopped between the delivery's commit and the composing step. The row waits for
    the delivery's own caller for a grace, and then the relay composes it, from the stored message,
    and sends it in the same pass."""
    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain(subject="Quarterly figures"))
    target = sink()
    server = relay(world, target)

    assert await server.process_once() == 0, "the relay leaves a row in its grace alone"
    assert [r.state for r in rows(world)] == ["composing"] and target.sent == []

    make_due(world)
    assert await server.process_once() == 1

    ((mail_from, recipients, data),) = target.sent
    assert (mail_from, recipients) == (OWNER, [REMOTE])
    sent = message_from_bytes(data)
    assert sent["Subject"] == "FW: Quarterly figures" and sent["Auto-Submitted"] == "auto-forwarded"
    (row,) = rows(world)
    assert row.state == "sent" and row.attempts == 1 and row.mime == b""


async def test_the_relay_composes_a_redirect_with_the_same_arc_seal(
    world: World, tmp_path: Path, frozen: None
) -> None:
    """A redirect nobody composed is sealed by the relay, which has the server's config."""
    config = _config_for(CORPUS["redirect, ARC-sealed"], tmp_path)
    add_rule(world, [{"redirect": [REMOTE]}])
    deliver_without_composing(
        world, _stamped(_dkim_signed((b"relaxed", b"relaxed"))), config=config
    )
    make_due(world)
    target = sink()

    await relay(world, target, config=config).process_once()

    ((mail_from, recipients, data),) = target.sent
    assert (
        data.startswith(b"ARC-Seal:") and mail_from.startswith("SRS0=") and recipients == [REMOTE]
    )


@pytest.mark.parametrize(
    "what", ["forward", "redirect", "reply (the source item)", "reply (the template)"]
)
async def test_a_row_whose_source_is_gone_ends_failed_and_sends_nothing(
    world: World, what: str
) -> None:
    """The user deleted the message (or, for a reply, the template) after the delivery committed
    and before anyone composed the row: it ends ``failed`` with the reason, and nothing is sent."""
    template = add_template(world, subject="Away", body="Away.\n")
    action = {
        "forward": {"forward": [REMOTE]},
        "redirect": {"redirect": [REMOTE]},
    }.get(what, {"replyWithMessage": template})
    add_rule(world, [action])
    deliver_without_composing(
        world, plain(), config=Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
    )
    with session_scope(world.factory) as session:
        wanted = bool(what == "reply (the template)")
        victim = session.scalar(select(Item).where(Item.is_associated.is_(wanted)))
        assert victim is not None
        session.delete(victim)
    make_due(world)
    target = sink()

    await relay(world, target).process_once()

    (row,) = rows(world)
    assert row.state == "failed" and target.sent == []
    assert row.last_error is not None and "gone" in row.last_error
    assert row.mime == b"" and row.next_attempt_at is None


# --------------------------------------------------------------------------- #
# 4. A row is composed once
# --------------------------------------------------------------------------- #


@contextmanager
def counting_compositions() -> Iterator[list[str]]:
    """The compositions made, one entry each (the engine's ``compose_pending``)."""
    calls: list[str] = []
    original = engine_module.compose_pending
    guard = threading.Lock()

    def counted(spec: Any, held: Any) -> bytes:
        with guard:
            calls.append(spec.token)
        return original(spec, held)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine_module, "compose_pending", counted)
        yield calls


def test_the_caller_that_claimed_a_row_keeps_it_from_the_relay(world: World) -> None:
    """The caller claims (the lease runs ten minutes), and while it composes the relay finds no due
    row, even once the grace is long past."""
    from pyexchangeserver.pendingsend import compose_stored_send, due_pending_ids

    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    make_due(world)
    inside, resume = threading.Event(), threading.Event()
    original = engine_module.compose_pending
    calls: list[int] = []

    def parked(spec: Any, held: Any) -> bytes:
        calls.append(1)
        inside.set()
        assert resume.wait(30)
        return original(spec, held)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine_module, "compose_pending", parked)
        composing = threading.Thread(target=settle, args=(world, session), daemon=True)
        composing.start()
        assert inside.wait(30), "the caller never began composing"
        (claimed,) = rows(world)
        assert claimed.state == "composing" and claimed.attempts == 1
        assert claimed.next_attempt_at is not None and claimed.next_attempt_at > datetime.now(UTC)
        assert due_pending_ids(world.read_factory, 50) == [], "a live claim is not due"
        assert compose_stored_send(world.factory, world.read_factory, claimed.id) is False
        resume.set()
        composing.join(30)

    assert len(calls) == 1
    (done,) = rows(world)
    assert done.state == "queued" and done.attempts == 0, "the row is the relay's now"


def test_a_delivery_claims_every_send_it_recorded_before_it_composes_the_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Composing a large message takes seconds, and the relay finds a row due when its grace (ten
    seconds) has passed: a caller that claimed a row only when it came to compose it would meet the
    relay composing it beside it, from the stored message. So the caller claims them all first, and
    gives each its own turn after: while the first is composed the others are claimed, and each one
    the caller has filled is the relay's."""
    template = add_template(world, subject="Away", body="Away.\n")
    add_rule(
        world,
        [{"forward": [REMOTE]}, {"forwardAsAttachment": [REMOTE]}, {"replyWithMessage": template}],
    )
    session = deliver_without_composing(world, plain())
    seen: list[list[tuple[str, int]]] = []
    original = engine_module.compose_pending

    def watching(spec: Any, held: Any) -> bytes:
        seen.append([(r.state, r.attempts) for r in rows(world)])
        return original(spec, held)

    monkeypatch.setattr(engine_module, "compose_pending", watching)
    settle(world, session)

    assert seen == [
        [("composing", 1), ("composing", 1), ("composing", 1)],
        [("queued", 0), ("composing", 1), ("composing", 1)],
        [("queued", 0), ("queued", 0), ("composing", 1)],
    ]


def test_a_relay_pass_that_claimed_a_row_keeps_it_from_the_caller(world: World) -> None:
    """The relay was first (the row was due: the caller was slow, or gone): when the caller comes
    to compose from memory it finds the row claimed and composes nothing."""
    from pyexchangeserver.pendingsend import compose_stored_send

    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    make_due(world)
    (row,) = rows(world)
    inside, resume = threading.Event(), threading.Event()
    original = engine_module.compose_pending
    calls: list[int] = []

    def parked(spec: Any, held: Any) -> bytes:
        calls.append(1)
        inside.set()
        assert resume.wait(30)
        return original(spec, held)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine_module, "compose_pending", parked)
        composing = threading.Thread(
            target=compose_stored_send,
            args=(world.factory, world.read_factory, row.id),
            daemon=True,
        )
        composing.start()
        assert inside.wait(30)
        settle(world, session)  # the caller arrives while the relay composes
        assert len(calls) == 1, "the caller composed a row the relay had claimed"
        resume.set()
        composing.join(30)

    assert len(calls) == 1
    (done,) = rows(world)
    assert done.state == "queued"


@pytest.mark.parametrize("round_", range(6))
def test_the_caller_and_a_relay_pass_racing_for_one_row_compose_it_once(
    world: World, round_: int
) -> None:
    """Many rows, each claimed by a thread of the caller and a thread of the relay released at the
    same moment: every row is composed exactly once, filled once, and its local recipient gets one
    copy."""
    from pyexchangeserver.pendingsend import compose_stored_send

    add_rule(world, [{"forward": [LOCAL, REMOTE]}])
    sessions = [deliver_without_composing(world, plain(subject=f"n{n}")) for n in range(4)]
    make_due(world)
    ids = [r.id for r in rows(world)]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def caller(session: Session) -> None:
        try:
            barrier.wait(10)
            settle(world, session)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def the_relay(row_id: int) -> None:
        try:
            barrier.wait(10)
            compose_stored_send(world.factory, world.read_factory, row_id)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with counting_compositions() as calls:
        for session, row_id in zip(sessions, ids, strict=True):
            threads = [
                threading.Thread(target=caller, args=(session,)),
                threading.Thread(target=the_relay, args=(row_id,)),
            ]
            barrier.reset()
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)

    assert not errors, errors
    assert len(calls) == len(set(calls)) == 4, "a row was composed twice"
    done = rows(world)
    assert [r.state for r in done] == ["queued"] * 4 and all(
        r.envelope_to == [REMOTE] for r in done
    )
    assert len(inbox(world, LOCAL)) == 4, "a local recipient got a copy twice (or none)"


def test_a_claimer_that_lost_its_lease_fills_nothing(world: World) -> None:
    """A composition that outlived its lease: the relay took the row over and finished it. The first
    claimer's work is wasted and it fills nothing, so nothing is sent or delivered twice."""
    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [LOCAL, REMOTE]}])
    session = deliver_without_composing(world, plain())
    inside, resume = threading.Event(), threading.Event()
    original = engine_module.compose_pending
    first: list[int] = []

    def slow_first(spec: Any, held: Any) -> bytes:
        if not first:
            first.append(1)
            inside.set()
            assert resume.wait(30)
        return original(spec, held)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine_module, "compose_pending", slow_first)
        slow = threading.Thread(target=settle, args=(world, session), daemon=True)
        slow.start()
        assert inside.wait(30)
        (claimed,) = rows(world)
        assert claimed.attempts == 1
        with session_scope(world.factory) as db:  # the lease runs out
            db.execute(
                update(OutboundMessage).values(
                    next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)
                )
            )
        assert pendingsend.compose_stored_send(world.factory, world.read_factory, claimed.id)
        (taken,) = rows(world)
        assert taken.state == "queued" and taken.envelope_to == [REMOTE]
        resume.set()
        slow.join(30)

    (done,) = rows(world)
    assert done.state == "queued" and done.attempts == 0
    assert len(inbox(world, LOCAL)) == 1, "the local recipient got the forward once"


def test_a_stale_record_cannot_claim_a_row_that_reused_the_id_of_a_rolled_back_one(
    world: World,
) -> None:
    """The rules pass of a delivery recorded a row and the delivery then rolled back; SQLite hands
    the id out again to a send another delivery recorded. A caller that still holds the first
    record must not compose the second: the spec it carries has a token of its own."""
    from pyexchangeserver import pendingsend
    from pyexchangeserver.pendingsend import ComposeSpec, HeldFacts, PendingAction, PendingSend

    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    (row,) = rows(world)
    stale = PendingSend(
        row.id,
        ComposeSpec(PendingAction.FORWARD, (OTHER_REMOTE,), 1, uuid4().hex),
        HeldFacts(OWNER, b"From: x\r\n\r\nWRONG MESSAGE\r\n"),
    )
    pendingsend.take_pending_sends(session)  # (the delivery's own record is not the one tried)
    pendingsend.note_pending_sends(session, [stale])

    with counting_compositions() as calls:
        pendingsend.compose_pending_sends(world.factory, session)

    assert calls == [], "the stale record composed the other delivery's row"
    assert [r.state for r in rows(world)] == ["composing"]
    assert rows(world)[0].attempts == 0, "…or even claimed it"


# --------------------------------------------------------------------------- #
# 5. Failures
# --------------------------------------------------------------------------- #


def test_a_message_that_cannot_be_composed_fails_its_row_and_not_the_delivery(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The builders raise. Before the item that rolled back the whole rules pass of the delivery,
    the other actions with it. Now the delivery has committed: its other rule actions stand, this
    send is failed with the reason in ``last_error``, and the caller is not told."""
    add_rule(world, [{"categorize": ["Handled"]}, {"forward": [REMOTE]}])

    def broken(*_args: Any) -> bytes:
        raise ValueError("a header the builder cannot write")

    monkeypatch.setattr(engine_module, "_build_forward_inline", broken)
    handler = InboundHandler(world.factory)

    keys = handler._deliver([OWNER], plain(), **FROM_OUTSIDE)

    assert len(keys) == 1 and len(inbox(world, OWNER)) == 1
    (row,) = rows(world)
    assert row.state == "failed" and row.last_error == "composing failed (ValueError)"
    with session_scope(world.factory) as session:
        item = session.scalar(select(Item).where(Item.is_associated.is_(False)))
        assert item is not None and any(p.prop_key for p in item.properties), "categorize stood"


def test_a_busy_database_is_retried_and_failed_after_too_many_claims(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient error (the database is busy) lets go of the claim for a later pass; each claim
    is counted, and the fifth failed one ends the row."""
    from sqlalchemy.exc import OperationalError

    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain())

    def busy(*_args: Any) -> bytes:
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(engine_module, "compose_pending", busy)
    (row,) = rows(world)
    for attempt in range(1, pendingsend.MAX_ATTEMPTS + 1):
        make_due(world)
        assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)
        (now,) = rows(world)
        if attempt < pendingsend.MAX_ATTEMPTS:
            assert now.state == "composing" and now.attempts == attempt
            assert now.next_attempt_at is not None and now.next_attempt_at > datetime.now(UTC)
            assert now.last_error == "composing met OperationalError"
    assert now.state == "failed" and "gave up after 5 attempts" in (now.last_error or "")


def test_a_failure_of_the_callers_step_leaves_the_row_for_the_relay(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The delivery has committed: whatever goes wrong in the caller's composing step (here the
    database is busy at its claim) is logged and never raised into the delivery, and the row, which
    nobody claimed, is the relay's after the grace."""
    from sqlalchemy.exc import OperationalError

    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    real_claim = pendingsend._claim

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(pendingsend, "_claim", busy)
    with caplog.at_level(logging.ERROR, logger="pyexchangeserver.pendingsend"):
        settle(world, session)  # raises nothing
    assert "the relay will find it" in caplog.text

    (row,) = rows(world)
    assert row.state == "composing" and row.attempts == 0
    monkeypatch.setattr(pendingsend, "_claim", real_claim)
    make_due(world)
    assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)
    assert [r.state for r in rows(world)] == ["queued"]


def test_a_transient_error_is_forgotten_when_the_row_is_composed_at_last(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first claim met a busy database and left its reason in ``last_error``; the second one
    composes the row, which is filled as a new row would be: no error, no count of claims."""
    from sqlalchemy.exc import OperationalError

    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain())
    (row,) = rows(world)
    original = engine_module.compose_pending
    failures = [True]

    def once_busy(spec: Any, held: Any) -> bytes:
        if failures:
            failures.pop()
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))
        return original(spec, held)

    monkeypatch.setattr(engine_module, "compose_pending", once_busy)
    make_due(world)
    assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)
    (waiting,) = rows(world)
    assert waiting.state == "composing" and waiting.last_error == "composing met OperationalError"

    make_due(world)
    assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)

    (done,) = rows(world)
    assert (done.state, done.attempts, done.last_error) == ("queued", 0, None)


def test_a_row_claimed_too_often_is_failed_without_composing(world: World) -> None:
    """A claim that crashed the process every time leaves no error to read: the count of claims is
    what ends it."""
    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain())
    (row,) = rows(world)
    with session_scope(world.factory) as session:
        session.execute(update(OutboundMessage).values(attempts=pendingsend.MAX_ATTEMPTS))
    make_due(world)

    with counting_compositions() as calls:
        assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)

    assert calls == []
    (done,) = rows(world)
    assert done.state == "failed" and "gave up" in (done.last_error or "")


def test_a_compose_spec_nobody_can_read_fails_its_row(world: World) -> None:
    from pyexchangeserver import pendingsend

    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain())
    (row,) = rows(world)
    with session_scope(world.factory) as session:
        session.execute(update(OutboundMessage).values(compose_spec="{not json"))
    make_due(world)

    assert pendingsend.compose_stored_send(world.factory, world.read_factory, row.id)

    (done,) = rows(world)
    assert done.state == "failed" and "compose_spec" in (done.last_error or "")


# --------------------------------------------------------------------------- #
# 6. Loop safety
# --------------------------------------------------------------------------- #


def test_a_local_targets_own_rules_do_not_fire_on_the_forward(world: World) -> None:
    """Alice forwards to Bob, whose own rule forwards everything to Dana. The forward is delivered
    to Bob with ``hooks=False``: it lands in his Inbox and sets off nothing."""
    add_rule(world, [{"forward": [LOCAL]}])
    add_rule(world, [{"forward": [REMOTE]}], address=LOCAL)
    handler = InboundHandler(world.factory)

    handler._deliver([OWNER], plain(), **FROM_OUTSIDE)

    (row,) = rows(world)
    assert row.state == "sent" and row.envelope_to == [] and row.mailbox_id is not None
    (copy,) = inbox(world, LOCAL)
    assert b"Auto-Submitted: auto-forwarded" in copy
    assert [r.envelope_to for r in rows(world)] == [[]], "Bob's rule made no send"
    with session_scope(world.factory) as session:
        left = session.scalars(
            select(OutboundMessage).where(OutboundMessage.state == "composing")
        ).all()
        assert left == [], "Bob's rule recorded nothing"


def test_a_rules_pass_that_fails_records_no_send_and_leaves_the_delivery_alone(
    world: World,
) -> None:
    """The rules run in a savepoint of their own: when a later action raises (a move to a folder
    that is gone), everything the pass did is rolled back, the forward it had recorded with it, and
    nothing is left for anyone to compose; the delivery itself stands. That is what the forward did
    when it was submitted inside the savepoint, and still is."""
    from pyexchangeserver.pendingsend import take_pending_sends

    add_rule(world, [{"forward": [REMOTE]}])
    add_rule(world, [{"move": 987_654}], priority=1)  # no folder has this fid

    session = deliver_without_composing(world, plain())

    assert rows(world) == []
    assert take_pending_sends(session) == [], "a send that is not there was left to be composed"
    assert len(inbox(world, OWNER)) == 1


def test_a_forward_of_an_auto_generated_message_is_still_not_made(world: World) -> None:
    """The guard is a decision made in the transaction, as ever: no row is recorded."""
    add_rule(world, [{"forward": [REMOTE]}])
    raw = b"Auto-Submitted: auto-generated\r\n" + plain()

    deliver_without_composing(world, raw)

    assert rows(world) == []


@pytest.mark.parametrize(
    ("header", "generated"),
    [
        (b"", False),
        (b"Auto-Submitted: no\r\n", False),
        (b"Auto-Submitted: No \r\n", False),
        (b"Auto-Submitted: auto-replied\r\n", True),
        (b"Auto-Submitted: auto-generated; owner=x\r\n", True),
        (b"Return-Path: <>\r\n", True),
        (b"Return-Path:  <>  \r\n", True),
        (b"Return-Path: <a@b.example>\r\n", False),
        (b"Auto-Submitted:\r\n auto-generated\r\n", True),
        (b"X-Auto-Submitted: auto-generated\r\n", False),
        (b"Content-Type: multipart/report; report-type=delivery-status; boundary=x\r\n", True),
        (b"Content-Type: multipart/mixed; boundary=x\r\n", False),
        (b"Content-Type: text/plain\r\n", False),
        (b"\r\n", False),
    ],
)
def test_the_auto_generated_guard_reads_the_header_block_and_decides_as_it_did(
    header: bytes, generated: bool
) -> None:
    """``_is_auto_generated`` runs inside the delivery's transaction and reads only the header block
    now; it gives the answer of the whole-message parse it replaced, over the shapes it looks at
    (the answers are written out: the copy of the old guard was retired)."""
    raw = header + b"From: a@b.example\r\nSubject: x\r\n\r\n" + b"body line\r\n" * 50
    assert engine_module._is_auto_generated(raw) is generated
    folded = (
        header + b"Subject: y\r\n\r\n" + b"--x\r\nContent-Type: text/plain\r\n\r\nhi\r\n--x--\r\n"
    )
    assert engine_module._is_auto_generated(folded) is generated


def test_the_auto_generated_guard_parses_nothing_but_the_header_block_of_a_large_message() -> None:
    """The guard runs in the delivery's write transaction: it read the whole message (a megabyte
    of attachment decoded for three headers) and now reads the block of headers."""
    raw = with_attachment(1_100_000)

    with lock_probe() as probe:
        assert engine_module._is_auto_generated(raw) is False

    assert probe.operations == [], [op.describe() for op in probe.operations]


def test_the_replys_guard_uses_the_readings_answer_and_not_the_whole_message(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply asks the autoresponder guards, whose last one reads the calendar part (a whole
    parse): delivery has the answer from its one reading and hands it over, so the transaction
    reads nothing."""
    template = add_template(world, subject="Away", body="Away.\n")
    add_rule(world, [{"replyWithMessage": template}])
    asked: list[int] = []
    original = engine_module._suppresses_auto_reply
    monkeypatch.setattr(
        engine_module, "_suppresses_auto_reply", lambda raw: asked.append(len(raw)) or original(raw)
    )

    deliver_without_composing(world, plain())

    assert asked == [], "the guard chain read the message again inside the transaction"
    (row,) = rows(world)
    assert row.state == "composing"


def test_a_meeting_request_is_still_answered_by_the_calendar_and_not_by_a_reply(
    world: World,
) -> None:
    """Guard (7) of the autoresponder chain, now taken from the delivery's reading: an iMIP message
    that files as plain mail is not replied to."""
    organizer = Party(email=SENDER, name="Olivia")
    guests = [Party(email=OWNER, partstat="NEEDS-ACTION")]
    vcalendar = build_vcalendar(
        uid="uid-2-14",
        dtstamp="20261028T090000Z",
        dtstart="20261101T150000Z",
        dtend="20261101T160000Z",
        summary="Planning",
        organizer=organizer,
        attendees=guests,
        method="REQUEST",
    )
    # from somebody who is not its organizer: it files as an ordinary note, calendar part and all
    stranger = build_meeting_email(
        organizer=Party(email="stranger@remote.example", name="S"),
        attendees=guests,
        subject="Planning",
        vcalendar=vcalendar,
        method="REQUEST",
        body="Please come.\n",
    )
    template = add_template(world, subject="Away", body="Away.\n")
    add_rule(world, [{"replyWithMessage": template}])

    deliver_without_composing(world, stranger)

    assert rows(world) == []


# --------------------------------------------------------------------------- #
# 7. The lock targets, with a rule action included
# --------------------------------------------------------------------------- #

TEN_MIB = 10 * 1024 * 1024


def _what_the_deliverys_transaction_held(world: World, raw: bytes) -> tuple[list[str], list[bool]]:
    """``(inside, building)`` of one inbound delivery: the large operations (parses, serializations,
    decodes, hashes) that ran while its thread held the write lock, and, for each call of a builder
    of the sends the rules fired, whether its thread held the lock at that moment (none with no
    rule)."""
    building: list[bool] = []
    handler = InboundHandler(world.factory)
    with lock_probe() as probe, pytest.MonkeyPatch.context() as patch:
        for name in ("_build_forward_inline", "_build_forward_as_attachment"):
            original = getattr(engine_module, name)

            def asked(*args: Any, _original: Callable[..., Any] = original) -> bytes:
                building.append(probe.write_transaction_open())
                return _original(*args)

            patch.setattr(engine_module, name, asked)
        handler._deliver([OWNER], raw, **FROM_OUTSIDE)
    return [f"{op.kind} {op.how}" for op in probe.inside_lock()], building


def test_the_deliverys_write_transaction_of_10_mib_with_a_forward_rule_is_no_longer_than_without(
    tmp_path: Path,
) -> None:
    """The lock target, rule actions included. A delivery of 10 MiB without a rule and one
    with a forward rule, in worlds of their own: the transaction with the rule holds the write
    lock for no more work than the one without, the INSERT of the row aside.

    This was a comparison of the two transactions' clock times, with an allowance for the load, and
    it could not be both: a clock on a shared box measures the box. Even their CPU times, measured
    while it ran, differ between two runs of the same delivery by about 25 ms, which is what the
    builders of a forward of this size take (35 to 60 ms), so no bound on them tells the one from
    the other. What the lock probe sees needs no clock: the large operations that ran while the
    thread held the lock (the rule's transaction has the same as the plain one: none of the
    composition's), and whether the builder of the forward ran with the lock held (it ran, after
    the commit). Both fail, on every run, for a transaction that composes the send again."""
    inside: dict[bool, list[str]] = {}
    for forward in (False, True):
        world = make_world(tmp_path / ("rule" if forward else "plain"))
        try:
            if forward:
                add_rule(world, [{"forward": [REMOTE]}])
            raw = with_attachment(TEN_MIB - 20_000)
            inside[forward], building = _what_the_deliverys_transaction_held(world, raw)
            del raw
            if forward:
                assert [r.state for r in rows(world)] == ["queued"]
                assert building == [False], "the forward was built (once), and not under the lock"
            else:
                assert building == []
        finally:
            world.dispose()

    assert sorted(inside[True]) == sorted(inside[False]), (
        "the transaction with the rule ran large operations the one without did not: "
        f"{inside[True]} against {inside[False]}"
    )


# --------------------------------------------------------------------------- #
# 8. The migration
# --------------------------------------------------------------------------- #

_ROOT = Path(__file__).resolve().parents[2]
_PREVIOUS_HEAD = "b4e91c7d2a35"
_COMPOSE_SPEC_REV = "b68654b2bed6"


def _alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlembicConfig:
    # env.py reads the URL from Config.from_env(): point the whole app at a temporary database.
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    cfg = AlembicConfig(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    return cfg


def test_the_compose_spec_revision_chains_off_the_previous_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One revision, chained directly off the head before it (``tests/store/test_migrations.py``
    pins
    which revision is the head: this item's, until a later one is added)."""
    script = ScriptDirectory.from_config(_alembic_config(tmp_path / "head.db", monkeypatch))
    assert script.get_revision(_COMPOSE_SPEC_REV).down_revision == _PREVIOUS_HEAD
    assert _COMPOSE_SPEC_REV in {r.revision for r in script.walk_revisions()}


def test_the_migration_adds_a_nullable_column_and_leaves_every_row_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrade, downgrade, upgrade: the new column is nullable, nothing else of the table changes,
    existing rows (a sent one with its message, a queued one) are untouched, and the downgrade
    takes the column away again with the rows."""
    db_path = tmp_path / "compose_spec.db"
    cfg = _alembic_config(db_path, monkeypatch)
    command.upgrade(cfg, _PREVIOUS_HEAD)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        before_columns = [c["name"] for c in sa.inspect(engine).get_columns("outbound_message")]
        assert "compose_spec" not in before_columns
        with engine.begin() as conn:
            for state, blob in (("sent", b""), ("queued", b"From: a@b\r\n\r\nbody")):
                conn.execute(
                    sa.text(
                        "INSERT INTO outbound_message (envelope_from, envelope_to, state, "
                        "attempts, created_at, mime_blob) VALUES "
                        "('a@example.com', '[\"x@y.example\"]', "
                        ":state, 2, '2026-10-01 00:00:00', :blob)"
                    ),
                    {"state": state, "blob": blob},
                )
        with engine.connect() as conn:
            snapshot = conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id")).all()

        command.upgrade(cfg, _COMPOSE_SPEC_REV)

        columns = {c["name"]: c for c in sa.inspect(engine).get_columns("outbound_message")}
        assert list(columns) == [*before_columns, "compose_spec"]
        assert columns["compose_spec"]["nullable"] is True
        assert str(columns["compose_spec"]["type"]) == "TEXT"
        with engine.connect() as conn:
            after = conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id")).all()
            assert conn.execute(
                sa.text("SELECT compose_spec FROM outbound_message")
            ).scalars().all() == [
                None,
                None,
            ]
        assert [tuple(r)[: len(before_columns)] for r in after] == [tuple(r) for r in snapshot]

        command.downgrade(cfg, _PREVIOUS_HEAD)
        assert [
            c["name"] for c in sa.inspect(engine).get_columns("outbound_message")
        ] == before_columns
        with engine.connect() as conn:
            assert [
                tuple(r)
                for r in conn.execute(sa.text("SELECT * FROM outbound_message ORDER BY id"))
            ] == [tuple(r) for r in snapshot]
        command.upgrade(cfg, "head")
        assert "compose_spec" in {
            c["name"] for c in sa.inspect(engine).get_columns("outbound_message")
        }
    finally:
        engine.dispose()


def test_the_migration_is_one_add_column_and_does_not_recreate_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pyx-deploy`` migrates while the previous release still serves, and the table holds every
    message ever sent: the revision must be ``ALTER TABLE ... ADD COLUMN`` and not a copy of the
    table through a temporary one (the SQL Alembic emits for it is what is pinned)."""
    import io

    cfg = _alembic_config(tmp_path / "offline.db", monkeypatch)
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{_PREVIOUS_HEAD}:{_COMPOSE_SPEC_REV}", sql=True)
    sql = " ".join(cfg.output_buffer.getvalue().split())

    assert "ALTER TABLE outbound_message ADD COLUMN compose_spec TEXT" in sql
    assert (
        "CREATE TABLE" not in sql
        and "DROP TABLE" not in sql
        and "INSERT INTO" not in sql.replace("INSERT INTO alembic_version", "")
    )
    assert f"UPDATE alembic_version SET version_num='{_COMPOSE_SPEC_REV}'" in sql


# --------------------------------------------------------------------------- #
# 9. The previous release
# --------------------------------------------------------------------------- #


def test_the_previous_release_ignores_a_composing_row_and_reads_what_it_always_read(
    tmp_path: Path,
) -> None:
    """A failed deploy or a rollback runs the release before this item, on a database that has the
    new column and may hold ``composing`` rows. Its model has no ``compose_spec``; here is that
    model, its relay's query (``_load_due``, verbatim) and its other reads and writes of a row,
    against the new schema: the query finds only the queued row, a composing row loads (its state
    is a plain string, no enum is built from it), and an INSERT without the column works."""
    from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, Text, func
    from sqlalchemy.orm import declarative_base, deferred

    old_base = declarative_base()

    class OldOutbound(old_base):  # type: ignore[valid-type, misc]
        """``OutboundMessage`` as the previous release maps it (the table's columns but one)."""

        __tablename__ = "outbound_message"
        id = Column(Integer, primary_key=True)
        mailbox_id = Column(Integer, nullable=True)
        client_id = Column(String(64), nullable=True)
        device_id = Column(Integer, nullable=True)
        envelope_from = Column(String(320), nullable=False)
        envelope_to = Column(Text, nullable=False)
        state = Column(String(16), default="queued")
        attempts = Column(Integer, default=0)
        next_attempt_at = Column(DateTime, nullable=True)
        last_error = Column(Text, nullable=True)
        recipient_status = Column(Text, nullable=True)
        created_at = Column(DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None))
        mime_blob = deferred(Column(LargeBinary, nullable=False))

    world = make_world(tmp_path / "old")
    try:
        add_rule(world, [{"forward": [REMOTE]}])
        deliver_without_composing(world, plain())  # a composing row, made by this release
        with session_scope(world.factory) as session:
            queued = OutboundMessage(
                mailbox_id=None,
                envelope_from="",
                envelope_to='["x@y.example"]',
                mime_blob=b"hello",
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=5),
            )
            session.add(queued)
            session.flush()
            queued_id = queued.id
        now = datetime.now(UTC).replace(tzinfo=None)  # (the old model's columns hold naive UTC)
        with session_scope(world.factory) as session:
            # the previous release's ``OutboundRelay._load_due``, verbatim
            found = session.execute(
                select(OldOutbound, func.length(OldOutbound.mime_blob))
                .where(
                    OldOutbound.state == "queued",
                    (OldOutbound.next_attempt_at.is_(None)) | (OldOutbound.next_attempt_at <= now),
                )
                .order_by(OldOutbound.id)
                .limit(20)
            ).all()
            assert [row.id for row, _ in found] == [queued_id], "only the queued row is due"
            # a composing row is a row like any other to everything else
            composing = session.scalar(select(OldOutbound).where(OldOutbound.state == "composing"))
            assert composing is not None and composing.state == "composing"
            assert composing.envelope_to == "[]" and composing.attempts == 0
            assert session.get(OldOutbound, composing.id) is composing
            # its ClientId lookup (EAS: device and client id) never matches a rule's row
            assert (
                session.scalar(
                    select(OldOutbound).where(
                        OldOutbound.device_id == 1, OldOutbound.client_id == "c-1"
                    )
                )
                is None
            )
            session.add(
                OldOutbound(
                    envelope_from="a@example.com",
                    envelope_to="[]",
                    state="sent",
                    mime_blob=b"",
                    next_attempt_at=now,
                )
            )  # an INSERT that names no compose_spec: NULL
        with session_scope(world.factory) as session:
            still = session.scalars(
                select(OutboundMessage).where(OutboundMessage.state == "composing")
            ).all()
            assert [r.state for r in still] == ["composing"], "the old release left it as it was"
            fresh = session.scalars(
                select(OutboundMessage).where(OutboundMessage.state == "sent")
            ).all()
            assert [r.compose_spec for r in fresh] == [None]
    finally:
        world.dispose()


async def test_the_previous_releases_relay_never_composes_and_leaves_the_row_waiting(
    world: World,
) -> None:
    """The relay of this release with the composing step taken away is the previous release's
    relay (its pass is ``_load_due`` and the rest): it relays the queued row and leaves the
    composing one where it was. The row waits for the release that composes it, which composes it
    at once (the claim is then free: nobody has it)."""
    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, plain())
    make_due(world)
    target = sink()
    server = relay(world, target)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server, "_compose_pending", _no_composing)
        assert await server.process_once() == 0

    assert target.sent == [] and [r.state for r in rows(world)] == ["composing"]
    assert await server.process_once() == 1
    assert [r.state for r in rows(world)] == ["sent"] and len(target.sent) == 1


async def _no_composing() -> None:
    return None


# --------------------------------------------------------------------------- #
# 10. The relay hears of a row that is queued by its fill
# --------------------------------------------------------------------------- #


def test_the_relay_is_woken_when_a_composing_row_is_queued(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fill is an UPDATE, not an INSERT: the relay must be woken by it, as it is by every row
    that is queued, or the forward would wait for the next pass."""
    woken: list[str] = []
    monkeypatch.setattr(OutboundRelay, "wake", lambda self: woken.append("wake"))
    server = relay(world, sink())  # (held: the factory knows its relay only weakly)
    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    woken.clear()

    settle(world, session)

    assert [r.state for r in rows(world)] == ["queued"]
    assert woken, "the relay was not woken by the fill"
    del server


def test_a_row_the_relay_settles_back_to_queued_does_not_wake_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.smtp.outbound import _was_composing_now_queued

    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain())
    settle(world, session)
    flagged: list[bool] = []
    with session_scope(world.factory) as db:
        row = db.scalar(select(OutboundMessage))
        assert row is not None
        row.state = OutboundState.QUEUED
        row.attempts = 1
        flagged.append(_was_composing_now_queued(row))
    assert flagged == [False]


# --------------------------------------------------------------------------- #
# 11. Slots
# --------------------------------------------------------------------------- #


def _small_slots(monkeypatch: pytest.MonkeyPatch, *, slots: int = 2) -> None:
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", slots)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 20.0)
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())


def _watch_slots(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, bool, float, int]]:
    """Every slot asked for: the size, whether the asker would wait, when, and the asking thread."""
    taken: list[tuple[int, bool, float, int]] = []
    keeper = submission._keeper
    take = keeper.take
    take_on_the_loop = keeper.take_on_the_loop

    def watched(size: int, *, wait: bool) -> bool:
        taken.append((size, wait, time.monotonic(), threading.get_ident()))
        return take(size, wait=wait)

    async def watched_on_the_loop(size: int) -> bool:
        # (the relay waits for the slot of a row on the event loop:
        # the same ask, waiting, made by a coroutine)
        taken.append((size, True, time.monotonic(), threading.get_ident()))
        return await take_on_the_loop(size)

    monkeypatch.setattr(keeper, "take", watched)
    monkeypatch.setattr(keeper, "take_on_the_loop", watched_on_the_loop)
    return taken


def test_the_forward_made_after_a_large_delivery_runs_under_the_slot_the_delivery_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller composes in the thread that holds the delivery's slot, so it takes none of its
    own (it would wait for the very slot its delivery holds)."""
    _small_slots(monkeypatch, slots=1)
    taken = _watch_slots(monkeypatch)
    add_rule(world, [{"forward": [REMOTE]}])
    handler = InboundHandler(world.factory)

    began = time.monotonic()
    handler._deliver([OWNER], with_attachment(60_000), **FROM_OUTSIDE)

    assert time.monotonic() - began < 10
    assert len(taken) == 1 and taken[0][1] is True, "only the delivery's own slot, waiting"
    assert [r.state for r in rows(world)] == ["queued"]


def test_a_row_the_relay_composes_waits_for_a_slot_outside_any_write_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the one slot taken by others, a large row that the relay composes waits for it, in its
    worker thread, holding no write transaction (another writer goes through meanwhile), and
    completes once the slot is free: composing never waits for a slot inside a transaction."""
    from pyexchangeserver.pendingsend import compose_stored_send

    _small_slots(monkeypatch, slots=1)
    taken = _watch_slots(monkeypatch)
    add_rule(world, [{"forward": [REMOTE]}])
    deliver_without_composing(world, with_attachment(60_000))
    make_due(world)
    (row,) = rows(world)
    holder_in, holder_out = threading.Event(), threading.Event()

    def hold() -> None:
        with submission.large_message_slot(31_000):
            holder_in.set()
            holder_out.wait(30)

    holding = threading.Thread(target=hold, daemon=True)
    holding.start()
    assert holder_in.wait(10)
    taken.clear()
    with lock_probe() as probe:
        composing = threading.Thread(
            target=compose_stored_send,
            args=(world.factory, world.read_factory, row.id),
            daemon=True,
        )
        composing.start()
        deadline = time.monotonic() + 15
        while not taken and time.monotonic() < deadline:
            time.sleep(0.01)
        assert taken, "the composing never asked for a slot"
        time.sleep(0.3)
        assert composing.is_alive(), "it did not wait for the slot"
        assert composing.ident is not None and not probe.write_transaction_open(composing.ident)
        began = time.monotonic()
        add_rule(world, [], address=LOCAL)  # another writer
        assert time.monotonic() - began < 4.0, "another writer was held up by the waiting send"
        holder_out.set()
        composing.join(30)

    holding.join(30)
    assert not composing.is_alive() and taken[0][1] is True and taken[0][3] == composing.ident
    (done,) = rows(world)
    assert done.state == "queued" and done.envelope_to == [REMOTE]


async def test_the_relay_takes_a_slot_for_a_large_row_before_its_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the relay composes takes its large-message slot, waiting, before the transaction that
    fills it, sized from the stored message's SQL length."""
    _small_slots(monkeypatch)
    taken = _watch_slots(monkeypatch)
    add_rule(world, [{"forward": [REMOTE]}])
    raw = with_attachment(60_000)
    deliver_without_composing(world, raw)
    make_due(world)

    with lock_probe() as probe:
        await relay(world, sink()).process_once()

    ((size, wait, at, _),) = taken
    # (sized from the stored message's length, which SQL answers without reading it, and a third
    # more for an inline forward, which re-encodes what it carries)
    assert wait is True and size == len(raw) + len(raw) // 3
    fill = probe.transactions[-1]
    assert at <= fill.acquired_at, "the slot was taken inside the fill's transaction"


# --------------------------------------------------------------------------- #
# 12. The callers that deliver
# --------------------------------------------------------------------------- #


def test_an_authenticated_submission_to_a_local_recipient_composes_its_forward_after_its_commit(
    world: World,
) -> None:
    """Bob sends over authenticated SMTP to Alice, whose rule forwards: ``submit_as`` composes the
    forward after the send's commit, nothing large inside any transaction."""
    add_rule(world, [{"forward": [REMOTE]}])
    raw = with_attachment(1_100_000)
    raw = raw.replace(f"From: Olivia <{SENDER}>".encode(), f"From: {LOCAL}".encode(), 1)

    with lock_probe() as probe:
        submit_as(world.factory, LOCAL, raw, [OWNER], read_factory=world.read_factory)

    probe.assert_nothing_inside_lock()
    done = rows(world)
    # (the forward's row is recorded by the local delivery, before the send's own is made)
    assert [(r.state, r.envelope_to) for r in done] == [("queued", [REMOTE]), ("sent", [])]
    assert len(inbox(world, OWNER)) == 1


async def test_an_eas_send_to_a_local_recipient_composes_the_recipients_forward_after_its_commit(
    tmp_path: Path,
) -> None:
    from inprocess_server import Account, InProcessServer
    from pyexchangeserver.eas.client import EasClient

    async with InProcessServer(
        tmp_path / "eas", [Account(OWNER, PASSWORD), Account(LOCAL, PASSWORD)]
    ) as server:
        wrapped = World(server.engine, server.factory, server._read_engine, server.read_factory)
        add_rule(wrapped, [{"forward": [REMOTE]}])
        raw = with_attachment(1_100_000)
        raw = raw.replace(f"From: Olivia <{SENDER}>".encode(), f"From: {LOCAL}".encode(), 1)
        phone = EasClient(server.http(), username=LOCAL, password=PASSWORD, device_id="phone-1")

        with lock_probe() as probe:
            assert await phone.send_mail(raw, client_id="c-1", save_to_sent=False) is None

        probe.assert_nothing_inside_lock()
        done = rows(wrapped)
        assert [r.envelope_to for r in done] == [[REMOTE], []]
        assert [r.state for r in done] == ["queued", "sent"]


async def test_an_ews_send_to_a_local_recipient_composes_the_recipients_forward_after_its_commit(
    tmp_path: Path,
) -> None:
    from inprocess_server import Account, InProcessServer
    from pyexchangeserver.ews.client import EwsClient

    async with InProcessServer(
        tmp_path / "ews", [Account(OWNER, PASSWORD), Account(LOCAL, PASSWORD)]
    ) as server:
        wrapped = World(server.engine, server.factory, server._read_engine, server.read_factory)
        add_rule(wrapped, [{"forward": [REMOTE]}])
        raw = with_attachment(1_100_000)
        raw = raw.replace(f"From: Olivia <{SENDER}>".encode(), f"From: {LOCAL}".encode(), 1)
        ews = EwsClient(server.http(), username=LOCAL, password=PASSWORD)

        with lock_probe() as probe:
            (message,) = await ews.create_item("SendOnly", mime=raw)

        assert message.get("ResponseClass") == "Success"
        probe.assert_nothing_inside_lock()
        done = rows(wrapped)
        assert [r.envelope_to for r in done] == [[REMOTE], []]
        assert [r.state for r in done] == ["queued", "sent"]


def test_inbound_smtp_of_a_retry_composes_nothing_a_second_time(world: World) -> None:
    """A retry of a delivered message is found a duplicate: no rule runs, no row is recorded, and
    nothing is composed (the first delivery's row is composed once)."""
    add_rule(world, [{"forward": [REMOTE]}])
    handler = InboundHandler(world.factory)
    raw = plain()

    with counting_compositions() as calls:
        assert handler._deliver([OWNER], raw, **FROM_OUTSIDE)
        assert handler._deliver([OWNER], raw, **FROM_OUTSIDE) == []

    assert len(calls) == 1 and [r.state for r in rows(world)] == ["queued"]


# --------------------------------------------------------------------------- #
# 13. The rest of the family of callers, and the admin tool
# --------------------------------------------------------------------------- #


def test_the_admin_tool_removes_a_stale_composing_row_with_the_queued_ones(world: World) -> None:
    """``empty-mailbox`` removes the mailbox's stale QUEUED sends; a composing one is a send not yet
    taken and goes with them (the item it forwards is removed too). The row is made with plain SQL,
    which needs no name this item adds."""
    from pyexchangeserver.admin.empty_mailbox import empty_mailbox, plan_empty

    mailbox_id = _mailbox_id(world, OWNER)
    with session_scope(world.factory) as session:
        for state in ("composing", "queued", "sent"):
            session.execute(
                sa.text(
                    "INSERT INTO outbound_message (mailbox_id, envelope_from, envelope_to, state, "
                    "attempts, created_at, mime_blob) VALUES (:mailbox, 'a@example.com', '[]', "
                    ":state, 0, '2026-09-01 00:00:00', x'')"
                ),
                {"mailbox": mailbox_id, "state": state},
            )
    cutoff = NOW

    with session_scope(world.factory) as session:
        plan = plan_empty(session, mailbox_id, cutoff)
        assert plan.queued_outbound == 2, "the queued one and the composing one"
    result = empty_mailbox(world.factory, mailbox_id, cutoff)

    assert result.removed_outbound == 2
    assert [r.state for r in rows(world)] == ["sent"], "a settled send is the ClientId record: kept"


def _mailbox_id(world: World, address: str) -> int:
    with session_scope(world.factory) as session:
        return _mailbox(session, address).id


def test_a_logged_line_of_the_composing_step_names_no_address_or_subject(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="pyexchangeserver.pendingsend")
    add_rule(world, [{"forward": [REMOTE]}])
    session = deliver_without_composing(world, plain(subject="Secret subject"))

    settle(world, session)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "composed after its delivery" in text
    assert not any(word in text for word in (REMOTE, OWNER, SENDER, "Secret subject"))
