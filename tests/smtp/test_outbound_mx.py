"""Direct-to-MX outbound delivery: MX resolution + the direct_mx_sender Sender.

Mirrors the resolver-injection and loopback-aiosmtpd idioms already used in
test_smtp_pipeline.py — no live DNS, no real mail. Three layers:

1. resolve_mx unit tests against an injected fake dnspython resolver.
2. direct_mx_sender conversation tests against a loopback aiosmtpd stub.
3. End-to-end tests through the REAL OutboundRelay.process_once, proving the
   existing retry/DSN machinery renders a direct-MX verdict unchanged.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import ssl
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from pathlib import Path
from typing import Any

import dns.exception
import dns.name
import dns.rdatatype
import dns.resolver
import pytest
import pytest_asyncio
import trustme
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.smtp.mx import MxPermanentError, MxTemporaryError, resolve_mx
from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    direct_mx_sender,
    make_dkim_signer,
    smarthost_sender,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
HOST = "127.0.0.1"


# --------------------------------------------------------------------------- #
# (1) resolve_mx unit tests against an injected fake resolver.
# --------------------------------------------------------------------------- #


@dataclass
class _FakeMxRecord:
    preference: int
    exchange: dns.name.Name


class _FakeAnswer:
    """Stands in for dns.resolver.Answer: only `.rrset` is ever read."""

    def __init__(self, rrset: object) -> None:
        self.rrset = rrset


class _FakeResolver:
    """A minimal double for dns.resolver.Resolver.

    Maps rdtype -> a canned `_FakeAnswer` or an exception instance to raise;
    an rdtype with no entry answers as if the rrset were absent (mirrors
    dnspython's raise_on_no_answer=False shape).
    """

    def __init__(self, by_rdtype: dict[int, object]) -> None:
        self._by_rdtype = by_rdtype
        self.lifetime = 5.0

    def resolve(self, name: str, rdtype: int, *, raise_on_no_answer: bool = True) -> _FakeAnswer:
        outcome = self._by_rdtype.get(rdtype, _FakeAnswer(None))
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, _FakeAnswer)
        return outcome


def _name(text: str) -> dns.name.Name:
    return dns.name.from_text(text)


def test_resolve_mx_orders_ascending_by_preference() -> None:
    records = [
        _FakeMxRecord(20, _name("mx2.example.com.")),
        _FakeMxRecord(10, _name("mx1.example.com.")),
    ]
    resolver = _FakeResolver({dns.rdatatype.MX: _FakeAnswer(records)})
    assert resolve_mx("example.com", resolver=resolver) == [
        "mx1.example.com",
        "mx2.example.com",
    ]


def test_resolve_mx_returns_all_equal_preference_records() -> None:
    records = [
        _FakeMxRecord(10, _name("mxa.example.com.")),
        _FakeMxRecord(10, _name("mxb.example.com.")),
    ]
    resolver = _FakeResolver({dns.rdatatype.MX: _FakeAnswer(records)})
    hosts = resolve_mx("example.com", resolver=resolver)
    assert sorted(hosts) == ["mxa.example.com", "mxb.example.com"]


def test_resolve_mx_implicit_mx_falls_back_to_address_record() -> None:
    """RFC 5321 §5.1: no MX published, but the domain has an A record."""
    resolver = _FakeResolver(
        {
            dns.rdatatype.MX: _FakeAnswer(None),
            dns.rdatatype.A: _FakeAnswer(["1.2.3.4"]),
        }
    )
    assert resolve_mx("example.com", resolver=resolver) == ["example.com"]


def test_resolve_mx_null_mx_is_permanent() -> None:
    """RFC 7505: a single MX pointing at the root is "accepts no mail"."""
    records = [_FakeMxRecord(0, dns.name.root)]
    resolver = _FakeResolver({dns.rdatatype.MX: _FakeAnswer(records)})
    with pytest.raises(MxPermanentError) as exc_info:
        resolve_mx("example.com", resolver=resolver)
    text = str(exc_info.value)
    assert text.startswith("550")
    assert "5.1.10" in text


def test_resolve_mx_nxdomain_is_permanent() -> None:
    resolver = _FakeResolver({dns.rdatatype.MX: dns.resolver.NXDOMAIN()})
    with pytest.raises(MxPermanentError) as exc_info:
        resolve_mx("nonexistent.invalid", resolver=resolver)
    text = str(exc_info.value)
    assert text.startswith("550")
    assert "5.1.2" in text


def test_resolve_mx_no_nameservers_is_temporary() -> None:
    resolver = _FakeResolver({dns.rdatatype.MX: dns.resolver.NoNameservers()})
    with pytest.raises(MxTemporaryError) as exc_info:
        resolve_mx("example.com", resolver=resolver)
    text = str(exc_info.value)
    assert text.startswith("451")
    assert "4.4.3" in text


def test_resolve_mx_timeout_is_temporary() -> None:
    resolver = _FakeResolver({dns.rdatatype.MX: dns.exception.Timeout()})
    with pytest.raises(MxTemporaryError):
        resolve_mx("example.com", resolver=resolver)


def test_resolve_mx_empty_label_is_permanent() -> None:
    """[#13] A malformed domain (an empty label, e.g. "a..b") fails
    dns.name parsing INSIDE resolver.resolve() before any query leaves the
    resolver, raising a bare dns.name.EmptyLabel (a dns.exception.SyntaxError
    subclass) that used to escape resolve_mx uncaught, violating its
    docstring contract ("never a bare dnspython exception"). It must map to
    MxPermanentError — no retry ever fixes a malformed name."""
    resolver = _FakeResolver({dns.rdatatype.MX: dns.name.EmptyLabel()})
    with pytest.raises(MxPermanentError) as exc_info:
        resolve_mx("a..b", resolver=resolver)
    assert str(exc_info.value).startswith("550")
    assert "5.1.2" in str(exc_info.value)


def test_resolve_mx_label_too_long_is_permanent() -> None:
    """[#13] An over-long label (>63 octets) raises dns.name.LabelTooLong,
    also a dns.exception.SyntaxError subclass — same permanent mapping."""
    resolver = _FakeResolver({dns.rdatatype.MX: dns.name.LabelTooLong()})
    with pytest.raises(MxPermanentError):
        resolve_mx("x" * 64 + ".example.com", resolver=resolver)


def test_resolve_mx_malformed_domain_end_to_end_with_real_resolver() -> None:
    """[#13] End-to-end with the REAL dns.resolver.Resolver (no injected
    fake): dns.name parsing of "a..b" fails before any I/O happens, so this
    never touches the network, yet must still surface as MxPermanentError
    rather than the bare dns.name.EmptyLabel that used to escape."""
    with pytest.raises(MxPermanentError):
        resolve_mx("a..b")


def test_resolve_mx_no_mx_no_address_is_permanent() -> None:
    resolver = _FakeResolver(
        {
            dns.rdatatype.MX: _FakeAnswer(None),
            dns.rdatatype.A: _FakeAnswer(None),
            dns.rdatatype.AAAA: _FakeAnswer(None),
        }
    )
    with pytest.raises(MxPermanentError) as exc_info:
        resolve_mx("example.com", resolver=resolver)
    assert "5.1.2" in str(exc_info.value)


# --------------------------------------------------------------------------- #
# (2) direct_mx_sender conversation tests against a loopback aiosmtpd stub.
# --------------------------------------------------------------------------- #


def _outbound_message(subject: str = "Hi", to: str = "carol@remote.example") -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content("hello from alice")
    return msg.as_bytes()


class _DirectStub:
    """A loopback MX peer: records EHLO name, TLS use, and the envelope; can
    be told to refuse specific recipients with a canned SMTP reply, at RCPT TO
    or (the first recipient's) after the message."""

    def __init__(
        self,
        *,
        rcpt_codes: Mapping[str, str | bytes] | None = None,
        data_codes: Mapping[str, str | bytes] | None = None,
    ) -> None:
        self.host_names: list[str | None] = []
        self.data_over_tls: list[bool] = []
        self.messages: list[tuple[str, list[str], bytes]] = []
        self._rcpt_codes = rcpt_codes or {}
        self._data_codes = data_codes or {}

    async def handle_RCPT(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        rcpt_options: list[str],
    ) -> str | bytes:
        code = self._rcpt_codes.get(address)
        if code is not None:
            return code
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str | bytes:
        code = self._data_codes.get(envelope.rcpt_tos[0])
        if code is not None:
            return code
        self.host_names.append(session.host_name)
        self.data_over_tls.append(session.ssl is not None)
        content = envelope.original_content
        assert content is not None
        self.messages.append((envelope.mail_from or "", list(envelope.rcpt_tos), content))
        return "250 Message accepted for delivery"


@asynccontextmanager
async def _run_stub(
    stub: _DirectStub, *, tls_context: ssl.SSLContext | None = None
) -> AsyncIterator[int]:
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        lambda: SMTP(stub, tls_context=tls_context), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


def _server_tls_context() -> ssl.SSLContext:
    """An untrusted (self-signed) server cert — proves validate_certs=False."""
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", "127.0.0.1")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    leaf.configure_cert(ctx)
    return ctx


async def test_direct_mx_sender_starttls_with_untrusted_cert_and_helo() -> None:
    """Opportunistic, UNVERIFIED STARTTLS: an untrusted trustme leaf still
    succeeds (validate_certs=False) and DATA travels encrypted; the EHLO name
    presented is exactly `helo_name`."""
    stub = _DirectStub()
    async with _run_stub(stub, tls_context=_server_tls_context()) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert stub.host_names == ["mail.example.net"]
    assert stub.data_over_tls == [True]
    envelope_from, recipients, mime = stub.messages[0]
    assert envelope_from == "alice@example.com"
    assert recipients == ["carol@remote.example"]
    assert b"Subject: Hi" in mime


async def test_direct_mx_sender_delivers_cleartext_when_peer_has_no_starttls() -> None:
    """A stub that never advertises STARTTLS (no tls_context) still gets the
    message delivered, in cleartext."""
    stub = _DirectStub()
    async with _run_stub(stub) as port:  # no tls_context => STARTTLS not offered
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert stub.data_over_tls == [False]
    assert stub.messages[0][1] == ["carol@remote.example"]


async def test_direct_mx_sender_fails_over_to_the_next_mx_host() -> None:
    """A getaddrinfo failure on the first (bogus) MX host falls through to
    the second, which delivers."""
    stub = _DirectStub()
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net",
            port=port,
            resolve=lambda d: ["nonexistent.invalid.", "127.0.0.1"],
        )
        await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert len(stub.messages) == 1
    assert stub.messages[0][1] == ["carol@remote.example"]


async def test_direct_mx_sender_rcpt_refused_550_reports_permanent() -> None:
    stub = _DirectStub(rcpt_codes={"carol@remote.example": "550 5.1.1 no such user"})
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        outcomes = await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert outcomes is not None
    assert outcomes["carol@remote.example"].disposition is Disposition.PERMANENT
    assert outcomes["carol@remote.example"].code == 550


async def test_direct_mx_sender_rcpt_refused_451_reports_transient() -> None:
    stub = _DirectStub(rcpt_codes={"carol@remote.example": "451 4.7.1 greylisted"})
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        outcomes = await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert outcomes is not None
    assert outcomes["carol@remote.example"].disposition is Disposition.TRANSIENT
    assert outcomes["carol@remote.example"].code == 451


async def test_direct_mx_sender_fans_out_one_send_per_domain() -> None:
    stub = _DirectStub()
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        await send(
            "alice@example.com",
            ["carol@remote.example", "dave@other.example"],
            _outbound_message(),
        )

    assert len(stub.messages) == 2  # one conversation per recipient domain
    recipients_seen = {msg[1][0] for msg in stub.messages}
    assert recipients_seen == {"carol@remote.example", "dave@other.example"}


async def test_direct_mx_sender_domain_exception_does_not_abort_other_domains() -> None:
    """[#12] One domain's attempt raising an exception that is NEITHER an
    MxResolutionError NOR one of the aiosmtplib exceptions the host loop
    enumerates (a resolver bug, an unenumerated aiosmtplib error such as
    SMTPNotSupported, ...) must not propagate out of send() and abort the
    whole per-domain loop — it must be converted into a per-recipient
    FAILURE for only THAT domain's recipients, and processing must continue
    to (and succeed for) the other domain, whether the failing domain comes
    first or last in iteration order. This exercises the resolve_fn side of
    the per-domain safety net (as opposed to the aiosmtplib.send side, see
    test_direct_mx_sender_bare_valueerror_on_one_domain_keeps_other_domain_accepted
    below): the outer per-domain try must wrap the resolve_fn call too, not
    just the per-host send loop, or this raise escapes send() entirely."""
    stub = _DirectStub()
    async with _run_stub(stub) as port:

        def flaky_resolve(domain: str) -> list[str]:
            if domain == "bad.example":
                raise ValueError("boom: not an MxResolutionError")
            return ["127.0.0.1"]

        send = direct_mx_sender(helo_name="mail.example.net", port=port, resolve=flaky_resolve)
        # The failing domain is iterated FIRST — proves the loop keeps going
        # to the next domain rather than aborting entirely.
        outcomes = await send(
            "alice@example.com",
            ["eve@bad.example", "carol@remote.example"],
            _outbound_message(),
        )

    assert outcomes is not None  # send() did not raise
    assert outcomes["carol@remote.example"].disposition is Disposition.ACCEPTED
    assert outcomes["eve@bad.example"].disposition is Disposition.TRANSIENT
    assert len(stub.messages) == 1  # the good domain's conversation still happened
    assert stub.messages[0][1] == ["carol@remote.example"]


async def test_direct_mx_sender_bare_valueerror_on_one_domain_keeps_other_domain_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THE cross-domain safety-net fix (defect 2): aiosmtplib's
    ``SMTPProtocol.execute_command`` raises a bare ``ValueError`` (not any of
    the specific aiosmtplib exception types the per-host try/except already
    handles) when a recipient or the envelope sender contains a CR/LF -- and
    an inbox-rule forward/redirect address is stored verbatim from
    client-supplied XML, so this is reachable with a crafted address, not
    hypothetical. Before this fix that raise escaped `send` entirely and
    every outcome already recorded for domains processed earlier in the SAME
    call -- including genuinely ACCEPTED recipients -- was discarded with
    it. `remote.example` sorts/iterates first (recipients are grouped by
    domain in the order they first appear), succeeds, and `other.example`'s
    aiosmtplib.send is monkeypatched to raise; the already-accepted
    `remote.example` recipient must still come back ACCEPTED."""

    async def fake_send(
        mime: bytes, *, recipients: list[str], **kwargs: object
    ) -> tuple[dict[str, object], str]:
        if recipients == ["dave@other.example"]:
            raise ValueError("Command arg contains a prohibited control character")
        return {}, "ok"  # every recipient in `recipients` implicitly accepted

    monkeypatch.setattr("pyexchangeserver.smtp.outbound._smtp_send", fake_send)

    send = direct_mx_sender(helo_name="mail.example.net", resolve=lambda d: ["127.0.0.1"])
    outcomes = await send(
        "alice@example.com",
        ["carol@remote.example", "dave@other.example"],
        _outbound_message(),
    )

    assert outcomes is not None
    assert outcomes["carol@remote.example"].disposition is Disposition.ACCEPTED
    assert outcomes["dave@other.example"].disposition is Disposition.TRANSIENT
    assert "prohibited control character" in (outcomes["dave@other.example"].diagnostic or "")


async def test_smarthost_sender_threads_local_hostname_into_ehlo() -> None:
    """The new `local_hostname` knob on smarthost_sender actually reaches the
    wire (the two pre-existing smarthost tests prove the None default stays
    byte-identical by never passing this parameter at all)."""
    stub = _DirectStub()
    async with _run_stub(stub) as port:
        send = smarthost_sender(
            "127.0.0.1", port, start_tls=False, local_hostname="mail.example.net"
        )
        await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert stub.host_names == ["mail.example.net"]


# --------------------------------------------------------------------------- #
# (3) End-to-end through the REAL OutboundRelay.process_once.
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _inbox_of(session: Session, address: str) -> Folder:
    mailbox = session.scalar(
        select(Mailbox).join(Mailbox.owner).where(User.primary_address == address)
    )
    assert mailbox is not None
    inbox = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id,
            Folder.special_role == SpecialFolder.INBOX.value,
        )
    )
    assert inbox is not None
    return inbox


def _inbox_mimes(factory: sessionmaker[Session], address: str) -> list[bytes]:
    with session_scope(factory) as session:
        inbox = _inbox_of(session, address)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        return [item.mime_blob or b"" for item in items]


def _delivery_status_blocks(dsn_raw: bytes) -> tuple[Message, ...]:
    dsn = message_from_bytes(dsn_raw)
    part = next(p for p in dsn.walk() if p.get_content_type() == "message/delivery-status")
    payload = part.get_payload()
    assert isinstance(payload, list)
    return tuple(block for block in payload if isinstance(block, Message))


def _raise_null_mx(domain: str) -> list[str]:
    raise MxPermanentError(550, "5.1.10 recipient domain does not accept mail (null MX)")


def _raise_dns_temp(domain: str) -> list[str]:
    raise MxTemporaryError(451, "4.4.3 DNS temporary failure")


async def test_direct_mx_null_mx_fails_immediately_with_dsn(eas: Fixture) -> None:
    """A synthetic null-MX 550 verdict flows through the SAME classifier as a
    live smarthost 5xx: one attempt, FAILED, immediate DSN with the enhanced
    status lifted straight from the diagnostic."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="mx-null1")

    sender = direct_mx_sender(helo_name="mail.example.net", resolve=_raise_null_mx)
    relay = OutboundRelay(factory, sender, max_attempts=5)
    assert await relay.process_once() == 0

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED
        assert message.attempts == 1

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    _per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.1.10"


async def test_direct_mx_dns_temp_failure_requeues_without_dsn(eas: Fixture) -> None:
    """A synthetic DNS SERVFAIL/timeout 451 verdict stays QUEUED on the
    existing exponential backoff — no DSN yet."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(), client_id="mx-temp1")

    sender = direct_mx_sender(helo_name="mail.example.net", resolve=_raise_dns_temp)
    relay = OutboundRelay(factory, sender, max_attempts=5)
    assert await relay.process_once() == 0

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED
        assert message.attempts == 1
        assert message.next_attempt_at is not None
        assert message.next_attempt_at > datetime.now(UTC)
    assert _inbox_mimes(factory, "alice@example.com") == []


# --------------------------------------------------------------------------- #
# per-recipient partial outcomes: a multi-recipient send is no longer
# all-or-nothing — retry only still-pending recipients, mark SENT only once
# none remain pending, and bounce only the permanently-failed ones.
# --------------------------------------------------------------------------- #


def _queue_two_remote(
    factory: sessionmaker[Session], mailbox_id: int, recipients: list[str]
) -> None:
    """Insert a due QUEUED row with a caller-chosen recipient list (mirrors
    `_queue_raw` in test_smtp_pipeline) and a mailbox_id so a generated DSN can
    be delivered into the sender's own Inbox."""
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(recipients),
                mime_blob=_outbound_message(to=", ".join(recipients)),
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
                recipient_status=None,
            )
        )


async def test_direct_mx_sender_partial_accept_and_permanent_refusal() -> None:
    """Two recipients on the same domain -> one aiosmtplib.send conversation;
    one is accepted, the other permanently refused — the sender reports both
    outcomes instead of raising, and only the accepted recipient rode in the
    envelope handed to DATA."""
    stub = _DirectStub(rcpt_codes={"bob@remote.example": "550 5.1.1 no such user"})
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        outcomes = await send(
            "alice@example.com",
            ["alice2@remote.example", "bob@remote.example"],
            _outbound_message(),
        )

    assert outcomes is not None
    assert outcomes["alice2@remote.example"].disposition is Disposition.ACCEPTED
    assert outcomes["bob@remote.example"].disposition is Disposition.PERMANENT
    assert outcomes["bob@remote.example"].code == 550
    assert len(stub.messages) == 1
    assert stub.messages[0][1] == ["alice2@remote.example"]


async def test_relay_partial_permanent_bounces_only_failed_recipient_not_accepted(
    eas: Fixture,
) -> None:
    """THE false-NDR fix: of a row with two remote recipients, only the
    permanently-refused one is bounced — the already-accepted recipient is
    neither re-delivered to nor falsely bounced, and a second pass (the row is
    now terminal) neither re-sends nor re-bounces."""
    factory, client = eas
    good, bad = "carol@remote.example", "bob@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_two_remote(factory, mailbox_id, [good, bad])

    calls: list[list[str]] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        calls.append(list(rcpts))
        return {
            r: RecipientOutcome(Disposition.ACCEPTED)
            if r == good
            else RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user")
            for r in rcpts
        }

    relay = OutboundRelay(factory, sender)
    assert await relay.process_once() == 0  # not FULLY sent — bob failed

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED
        assert message.recipient_status is not None
        status = json.loads(message.recipient_status)
        assert status[good]["state"] == "sent"
        assert status[bad]["state"] == "failed"

    mimes = _inbox_mimes(factory, "alice@example.com")
    assert len(mimes) == 1
    blocks = _delivery_status_blocks(mimes[0])
    final_recipients = [b["Final-Recipient"] for b in blocks if b.get("Final-Recipient")]
    assert final_recipients == [f"rfc822; {bad}"]  # carol never appears

    # FAILED is terminal: a second pass finds nothing due.
    assert await relay.process_once() == 0
    assert len(calls) == 1  # carol never re-sent
    assert len(_inbox_mimes(factory, "alice@example.com")) == 1  # bob never re-bounced


async def test_relay_partial_transient_retries_only_pending_not_accepted(eas: Fixture) -> None:
    """THE duplicate-send fix: a recipient ACCEPTED on one attempt is never
    handed to the sender again on a later retry of the same row, even though
    another recipient of the same row is still pending."""
    factory, client = eas
    good, pending_then_good = "carol@remote.example", "bob@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_two_remote(factory, mailbox_id, [good, pending_then_good])

    calls: list[list[str]] = []
    responses: list[dict[str, RecipientOutcome]] = [
        {
            good: RecipientOutcome(Disposition.ACCEPTED),
            pending_then_good: RecipientOutcome(Disposition.TRANSIENT, 451, "451 4.7.1 greylisted"),
        },
        {pending_then_good: RecipientOutcome(Disposition.ACCEPTED)},
    ]

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        calls.append(list(rcpts))
        return responses.pop(0)

    relay = OutboundRelay(factory, sender, max_attempts=5)
    assert await relay.process_once() == 0  # bob still pending — not fully sent
    assert calls[0] == [good, pending_then_good]

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED
        assert message.recipient_status is not None
        status = json.loads(message.recipient_status)
        assert status[good]["state"] == "sent"
        assert status[pending_then_good]["state"] == "pending"
    assert _inbox_mimes(factory, "alice@example.com") == []

    with session_scope(factory) as session:  # collapse the backoff for pass 2
        for row in session.scalars(select(OutboundMessage)):
            row.next_attempt_at = datetime.now(UTC)

    assert await relay.process_once() == 1  # now fully sent
    assert calls[1] == [pending_then_good]  # carol NOT re-sent — the duplicate fix

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.SENT
        assert message.recipient_status is not None
        status = json.loads(message.recipient_status)
        assert status[good]["state"] == "sent"
        assert status[pending_then_good]["state"] == "sent"
    assert _inbox_mimes(factory, "alice@example.com") == []


async def test_relay_direct_mx_valueerror_on_one_domain_does_not_lose_other_domain(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE cross-domain fix end-to-end, through the REAL direct_mx_sender and
    OutboundRelay: a two-domain row where aiosmtplib.send raises a bare
    ValueError for the SECOND domain must not re-deliver to, or falsely
    bounce, the FIRST domain's already-ACCEPTED recipient. Before the fix
    that raise escaped direct_mx_sender.send entirely, so `process_once`
    caught it and `_classify_exception` applied ONE verdict (TRANSIENT) to
    BOTH pending recipients -- resending an already-accepted recipient next
    pass and, once retries ran out, falsely bouncing mail that was in fact
    delivered."""
    factory, client = eas
    good, poisoned = "carol@remote.example", "dave@other.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_two_remote(factory, mailbox_id, [good, poisoned])

    calls: list[list[str]] = []

    async def fake_send(
        mime: bytes, *, recipients: list[str], **kwargs: object
    ) -> tuple[dict[str, object], str]:
        calls.append(list(recipients))
        if recipients == [poisoned]:
            raise ValueError("Command arg contains a prohibited control character")
        return {}, "ok"

    monkeypatch.setattr("pyexchangeserver.smtp.outbound._smtp_send", fake_send)
    sender = direct_mx_sender(helo_name="mail.example.net", resolve=lambda d: ["127.0.0.1"])
    relay = OutboundRelay(factory, sender, max_attempts=5)

    assert await relay.process_once() == 0  # poisoned still pending -- not fully sent

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED
        assert message.recipient_status is not None
        status = json.loads(message.recipient_status)
        assert status[good]["state"] == "sent"
        assert status[poisoned]["state"] == "pending"
    assert _inbox_mimes(factory, "alice@example.com") == []  # no false NDR yet
    assert calls == [[good], [poisoned]]

    with session_scope(factory) as session:  # collapse the backoff for pass 2
        for row in session.scalars(select(OutboundMessage)):
            row.next_attempt_at = datetime.now(UTC)

    assert await relay.process_once() == 0  # still failing (deterministic ValueError)

    # carol (already ACCEPTED on pass 1) was never handed to the sender again.
    assert calls == [[good], [poisoned], [poisoned]]
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.recipient_status is not None
        status = json.loads(message.recipient_status)
        assert status[good]["state"] == "sent"
        assert status[poisoned]["state"] == "pending"
    assert _inbox_mimes(factory, "alice@example.com") == []  # still no false NDR


async def test_relay_dsn_carries_per_recipient_diagnostics(eas: Fixture) -> None:
    """Two permanently-refused recipients with DIFFERENT diagnostics each draw
    their OWN Status/Diagnostic-Code in the DSN's delivery-status part."""
    factory, client = eas
    bob, dave = "bob@remote.example", "dave@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_two_remote(factory, mailbox_id, [bob, dave])

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {
            bob: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user"),
            dave: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.2.2 mailbox full"),
        }

    relay = OutboundRelay(factory, sender)
    assert await relay.process_once() == 0

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    blocks = _delivery_status_blocks(dsn_raw)
    per_recipient = {b["Final-Recipient"]: b for b in blocks if b.get("Final-Recipient")}
    assert per_recipient[f"rfc822; {bob}"]["Status"] == "5.1.1"
    assert "no such user" in per_recipient[f"rfc822; {bob}"]["Diagnostic-Code"]
    assert per_recipient[f"rfc822; {dave}"]["Status"] == "5.2.2"
    assert "mailbox full" in per_recipient[f"rfc822; {dave}"]["Diagnostic-Code"]


def _queue_mail_to(factory: sessionmaker[Session], *recipients: str) -> None:
    """One waiting message from alice@ to each of ``recipients``, in this order."""
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
        for recipient in recipients:
            session.add(
                OutboundMessage(
                    mailbox_id=mailbox_id,
                    envelope_from="alice@example.com",
                    envelope_to=json.dumps([recipient]),
                    mime_blob=_outbound_message(to=recipient),
                    state=OutboundState.QUEUED,
                    next_attempt_at=datetime.now(UTC),
                )
            )


NOBODY, CAROL = "nobody@remote.example", "carol@remote.example"
#: "Mailbox disabled" as servers write it that do not speak ASCII or UTF-8, and one that does.
DISABLED = {
    "latin-1": "Bo\u00eete d\u00e9sactiv\u00e9e".encode("latin-1"),
    "gbk": "\u90ae\u7bb1\u5df2\u505c\u7528".encode("gbk"),
    "cut in a letter": "Bo\u00eete d\u00e9sactiv\u00e9".encode()[:-1],
    "utf-8": "Bo\u00eete d\u00e9sactiv\u00e9e".encode(),
}


@pytest.mark.parametrize("how", ["direct", "smarthost"])
@pytest.mark.parametrize("stage", ["rcpt_codes", "data_codes"])
@pytest.mark.parametrize("said", DISABLED)
async def test_a_refusal_that_is_not_utf8_is_bounced_and_the_queue_goes_on(
    eas: Fixture, said: str, stage: str, how: str
) -> None:
    """aiosmtplib gives the bytes of a reply that are not UTF-8 as lone surrogates, which SQLite
    does not take. The refusal was never recorded, every pass ended at its row, and nothing queued
    after it left, for anybody, also after a restart."""
    factory, _http = eas
    _queue_mail_to(factory, NOBODY, CAROL)
    refusals: Any = {stage: {NOBODY: b"550 5.2.1 " + DISABLED[said]}}
    stub = _DirectStub(**refusals)
    async with _run_stub(stub) as port:
        sender = (
            direct_mx_sender(helo_name="mail.example.com", port=port, resolve=lambda _d: [HOST])
            if how == "direct"
            else smarthost_sender(HOST, port, start_tls=False)
        )
        assert await OutboundRelay(factory, sender).process_once() == 1
    assert [rcpts for _frm, rcpts, _mime in stub.messages] == [[CAROL]]
    text = DISABLED[said].decode("utf-8", "replace")
    with session_scope(factory) as session:
        refused, sent = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        assert (refused.state, sent.state) == (OutboundState.FAILED, OutboundState.SENT)
        assert refused.last_error == f"550 5.2.1 {text}"
    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    (block,) = [b for b in _delivery_status_blocks(dsn_raw) if b.get("Final-Recipient")]
    assert (block["Final-Recipient"], block["Status"]) == (f"rfc822; {NOBODY}", "5.2.1")
    assert text in str(make_header(decode_header(block["Diagnostic-Code"])))
    human = message_from_bytes(dsn_raw).get_payload(0)
    assert isinstance(human, Message)
    shown = human.get_payload(decode=True)
    assert isinstance(shown, bytes) and f"<{NOBODY}>: 550 5.2.1 {text}" in shown.decode("utf-8")


async def test_a_deferral_that_is_not_utf8_is_tried_again(eas: Fixture) -> None:
    factory, _http = eas
    _queue_mail_to(factory, NOBODY, CAROL)
    answers: dict[str, str | bytes] = {NOBODY: "451 4.7.1 R\u00e9essayez".encode("latin-1")}
    stub = _DirectStub(rcpt_codes=answers)
    async with _run_stub(stub) as port:
        sender = direct_mx_sender(helo_name=None, port=port, resolve=lambda _domain: [HOST])
        relay = OutboundRelay(factory, sender)
        assert await relay.process_once() == 1  # carol's; the other waits for its next try
        with session_scope(factory) as session:
            row = session.scalar(select(OutboundMessage).order_by(OutboundMessage.id))
            assert row is not None and row.state == OutboundState.QUEUED and row.attempts == 1
            row.next_attempt_at = datetime.now(UTC)
        answers.clear()
        assert await relay.process_once() == 1
    assert [rcpts for _frm, rcpts, _mime in stub.messages] == [[CAROL], [NOBODY]]
    assert _inbox_mimes(factory, "alice@example.com") == []


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("550 Bo\udceete", "550 Bo\ufffdte"),
        ("550 \ud83d", "550 ?"),  # half of a pair, which stands for no byte
        ("550 Bo\u00eete \U0001f600", "550 Bo\u00eete \U0001f600"),
        (None, None),
    ],
)
def test_what_an_outcome_says_can_be_stored(given: str | None, kept: str | None) -> None:
    assert RecipientOutcome(Disposition.PERMANENT, 550, given).diagnostic == kept


# --------------------------------------------------------------------------- #
# (3.5) give-up policy: queue lifetime (the real bound, RFC 5321 §4.5.4.1),
# not attempt count, decides when a still-failing message finally gives up.
# See OutboundRelay's class docstring for the full reasoning; these tests
# prove the OLD ~1-hour/5-attempt cutoff no longer fires on its own and the
# NEW lifetime cutoff does, without either regressing the immediate-5xx or
# never-regress-an-accepted-recipient properties.
# --------------------------------------------------------------------------- #


def _queue_with_age(
    factory: sessionmaker[Session],
    mailbox_id: int,
    recipients: list[str],
    *,
    attempts: int = 0,
    created_at: datetime | None = None,
) -> None:
    """Like `_queue_two_remote`, but with caller-chosen `attempts`/`created_at`
    so a give-up-bound test doesn't have to actually run 200 attempts or wait
    out a real multi-day queue lifetime -- it fast-forwards the row directly
    to "already past the old 1-hour/5-attempt point" or "already past the new
    lifetime bound"."""
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(recipients),
                mime_blob=_outbound_message(to=", ".join(recipients)),
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
                recipient_status=None,
                attempts=attempts,
                created_at=created_at if created_at is not None else datetime.now(UTC),
            )
        )


async def test_transient_failures_stay_queued_well_past_old_hour_and_five_attempts(
    eas: Fixture,
) -> None:
    """THE defect fix, most directly: a row already 10 attempts in (double the
    OLD max_attempts=5 default) and still fresh (well under the 5-day queue
    lifetime) must stay QUEUED, not FAILED, on a transient outcome -- with the
    relay built the way production builds it (no override of either bound)."""
    factory, client = eas
    recipient = "carol@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_with_age(factory, mailbox_id, [recipient], attempts=10, created_at=datetime.now(UTC))

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {
            r: RecipientOutcome(Disposition.TRANSIENT, 451, "451 4.7.1 greylisted") for r in rcpts
        }

    relay = OutboundRelay(factory, sender)  # production defaults: no override
    assert await relay.process_once() == 0

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED  # NOT failed -- the old bug bounced here
        assert message.attempts == 11
        assert message.next_attempt_at is not None
        assert message.next_attempt_at > datetime.now(UTC)
    assert _inbox_mimes(factory, "alice@example.com") == []  # no premature DSN


async def test_transient_failures_fail_and_bounce_once_queue_lifetime_expires(
    eas: Fixture,
) -> None:
    """Once the QUEUE LIFETIME (not the attempt count) has genuinely elapsed,
    a still-transiently-failing message IS finally FAILED and bounced -- with
    the honest 'delivery time expired' diagnostic, 5.4.7 (the fallback text
    used when the last attempt carried no per-recipient diagnostic of its
    own; a real diagnostic, when one exists, still wins -- see
    test_relay_dsn_carries_per_recipient_diagnostics)."""
    factory, client = eas
    recipient = "carol@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    old_enough = datetime.now(UTC) - timedelta(hours=2)
    _queue_with_age(factory, mailbox_id, [recipient], attempts=1, created_at=old_enough)

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {r: RecipientOutcome(Disposition.TRANSIENT, None, None) for r in rcpts}

    # A short max_queue_age so the test doesn't need to wait out the real
    # 5-day default -- the mechanism is identical, only the threshold differs.
    relay = OutboundRelay(factory, sender, max_queue_age=timedelta(hours=1))
    assert await relay.process_once() == 0

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED
        assert message.attempts == 2  # NOT 200 -- the lifetime bound fired, not the attempt one

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    _per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.4.7"
    assert "delivery time expired" in per_recipient["Diagnostic-Code"]

    # FAILED is terminal: a second pass attempts nothing and adds no 2nd DSN.
    assert await relay.process_once() == 0
    assert len(_inbox_mimes(factory, "alice@example.com")) == 1


async def test_permanent_failure_still_bounces_immediately_with_production_defaults(
    eas: Fixture,
) -> None:
    """A PERMANENT (5xx) verdict must still FAIL that recipient on first sight
    -- neither give-up bound is even consulted -- proven against the relay's
    actual production defaults (no max_attempts/max_queue_age override), so a
    5xx never waits out 200 attempts or 5 days."""
    factory, client = eas
    recipient = "carol@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    _queue_with_age(factory, mailbox_id, [recipient])  # attempts=0, created_at=now

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return {
            r: RecipientOutcome(Disposition.PERMANENT, 550, "550 5.1.1 no such user") for r in rcpts
        }

    relay = OutboundRelay(factory, sender)  # production defaults
    assert await relay.process_once() == 0

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.FAILED
        assert message.attempts == 1  # one attempt, not 200 and not 5 days

    (dsn_raw,) = _inbox_mimes(factory, "alice@example.com")
    _per_message, per_recipient = _delivery_status_blocks(dsn_raw)
    assert per_recipient["Status"] == "5.1.1"


async def test_recipient_accepted_on_late_retry_past_old_bound_is_never_bounced(
    eas: Fixture,
) -> None:
    """A recipient accepted on a retry that lands well past the OLD
    ~1-hour/5-attempt point (6 attempts in, 2 hours old) rides through to
    SENT rather than being bounced out from under it -- proving the fix
    doesn't just delay the false bounce, it actually lets a late-but-good
    delivery through, per the module's never-falsely-bounce-an-accepted-
    recipient guarantee."""
    factory, client = eas
    recipient = "carol@remote.example"
    with session_scope(factory) as session:
        mailbox_id = _inbox_of(session, "alice@example.com").mailbox_id
    past_old_bound = datetime.now(UTC) - timedelta(hours=2)
    _queue_with_age(factory, mailbox_id, [recipient], attempts=6, created_at=past_old_bound)

    responses: list[dict[str, RecipientOutcome]] = [
        {recipient: RecipientOutcome(Disposition.TRANSIENT, 451, "451 4.7.1 greylisted")},
        {recipient: RecipientOutcome(Disposition.ACCEPTED)},
    ]

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        return responses.pop(0)

    relay = OutboundRelay(factory, sender)  # production defaults
    assert await relay.process_once() == 0  # still transient -- stays queued, not bounced
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.QUEUED

    with session_scope(factory) as session:  # collapse the backoff for the next pass
        for row in session.scalars(select(OutboundMessage)):
            row.next_attempt_at = datetime.now(UTC)

    assert await relay.process_once() == 1  # accepted this time -- fully sent
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert message.state == OutboundState.SENT
    assert _inbox_mimes(factory, "alice@example.com") == []  # never bounced


# --------------------------------------------------------------------------- #
# (4) config: PYEXCHANGE_HELO_NAME.
# --------------------------------------------------------------------------- #


def test_config_reads_helo_name_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_HELO_NAME", "mail.example.org")
    config = Config.from_env()
    assert config.helo_name == "mail.example.org"


def test_config_helo_name_default_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_HELO_NAME", raising=False)
    config = Config.from_env()
    assert config.helo_name is None


def test_config_reads_outbound_source_ip_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_OUTBOUND_SOURCE_IP", "203.0.113.25")
    config = Config.from_env()
    assert config.outbound_source_ip == "203.0.113.25"


def test_config_outbound_source_ip_default_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_OUTBOUND_SOURCE_IP", raising=False)
    config = Config.from_env()
    assert config.outbound_source_ip is None


# --------------------------------------------------------------------------- #
# (5) direct_mx_sender: source_ip binds the local socket (aiosmtplib source_address).
# --------------------------------------------------------------------------- #


async def test_direct_mx_sender_binds_source_address_and_still_delivers() -> None:
    """Binding local 127.0.0.1 to a 127.0.0.1 destination still delivers —
    proves source_ip is threaded through without breaking delivery."""
    stub = _DirectStub()
    async with _run_stub(stub) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net",
            port=port,
            source_ip="127.0.0.1",
            resolve=lambda d: ["127.0.0.1"],
        )
        outcomes = await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert outcomes is not None
    assert outcomes["carol@remote.example"].disposition is Disposition.ACCEPTED
    assert stub.messages[0][1] == ["carol@remote.example"]


async def test_direct_mx_sender_passes_source_address_to_aiosmtplib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    async def fake_send(*args: object, **kwargs: object) -> tuple[dict[str, object], str]:
        recorded["source_address"] = kwargs.get("source_address")
        return {}, "ok"

    monkeypatch.setattr("pyexchangeserver.smtp.outbound._smtp_send", fake_send)

    send = direct_mx_sender(
        helo_name="mail.example.net",
        source_ip="203.0.113.9",
        resolve=lambda d: ["127.0.0.1"],
    )
    await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert recorded["source_address"] == ("203.0.113.9", 0)


async def test_direct_mx_sender_passes_none_source_address_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    async def fake_send(*args: object, **kwargs: object) -> tuple[dict[str, object], str]:
        recorded["source_address"] = kwargs.get("source_address")
        return {}, "ok"

    monkeypatch.setattr("pyexchangeserver.smtp.outbound._smtp_send", fake_send)

    send = direct_mx_sender(
        helo_name="mail.example.net",
        resolve=lambda d: ["127.0.0.1"],
    )
    await send("alice@example.com", ["carol@remote.example"], _outbound_message())

    assert recorded["source_address"] is None


# --------------------------------------------------------------------------- #
# (6) defect 1: a DKIM signing failure must FAIL only its own message, not
# stall process_once's whole batch -- and _load_due's batch composition must
# be deterministic (id-ascending), not incidental.
# --------------------------------------------------------------------------- #


def _rsa_pem() -> bytes:
    """A test-only RSA private key, PEM-encoded, for a REAL make_dkim_signer."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )


async def test_process_once_signing_failure_on_one_row_does_not_stall_other_rows(
    eas: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """THE queue-stall fix (defect 1): before this, the DKIM signer call sat
    OUTSIDE process_once's per-message try/except, so a raise there unwound
    process_once ENTIRELY -- the poison row was never `_settle`d (attempts
    never incremented, state stayed QUEUED) and no OTHER already-due row in
    the same batch was even attempted; `_load_due` had no ordering, so the
    SAME poison row was picked up first again next tick, forever. Two rows
    are queued -- one whose signer call raises, one ordinary -- and a single
    process_once() call must still fully send the ordinary one; the poison
    row must FAIL on its one attempt (permanent, not transient: retrying
    would just re-run the same deterministic signer over the same bytes and
    fail identically) and bounce exactly once to its own sender, and a
    logged diagnostic must name the message."""
    factory, client = eas
    await _client(client).send_mail(_outbound_message(subject="poison"), client_id="poison1")
    await _client(client).send_mail(_outbound_message(subject="fine"), client_id="fine1")

    def signer(mime: bytes) -> bytes:
        if b"Subject: poison" in mime:
            raise TypeError("endswith first arg must be str or a tuple of str, not bytes")
        return mime

    calls: list[bytes] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        calls.append(mime)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender, dkim_signer=signer, max_attempts=5)
    assert await relay.process_once() == 1  # only "fine" fully sent this pass

    assert len(calls) == 1  # the sender WAS reached for the other row in the SAME batch
    assert b"Subject: fine" in calls[0]
    assert "DKIM signing failed" in caplog.text
    assert "id=1" in caplog.text or "id=2" in caplog.text  # names the poisoned row

    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        assert len(rows) == 2
        poison, fine = rows
        assert poison.state == OutboundState.FAILED  # one attempt -- not requeued
        assert poison.attempts == 1
        assert poison.last_error is not None and "signing failed" in poison.last_error
        assert fine.state == OutboundState.SENT

    mimes = _inbox_mimes(factory, "alice@example.com")
    assert len(mimes) == 1  # exactly one DSN, for the poisoned message
    blocks = _delivery_status_blocks(mimes[0])
    assert any("carol@remote.example" in (b.get("Final-Recipient") or "") for b in blocks)

    # FAILED is terminal: a second pass must not keep retrying the poison row.
    assert await relay.process_once() == 0
    assert len(calls) == 1
    assert len(_inbox_mimes(factory, "alice@example.com")) == 1  # not bounced again


async def test_process_once_relays_an_srs_relay_row_unsigned_whatever_its_body(
    eas: Fixture,
) -> None:
    """The REAL, remotely-reachable input: smtp/inbound.py's SRS relay branch
    queues an OutboundMessage with mailbox_id=None whose mime_blob is the
    inbound DATA verbatim -- so whoever holds a valid SRS bounce address
    chooses its bytes, an EMPTY body included. That row used to be DKIM-signed
    and dkim.sign(b'') raises a bare TypeError, the audit's confirmed stall,
    which the signing guard above turned into a permanent failure on one
    attempt. The relay no longer signs such a row at all (our key must not
    vouch for bytes somebody else chose), so the same row now goes out as it
    is: the signer is never asked, the sender gets the stored bytes, the row
    is SENT on one attempt, NO DSN is generated (mailbox_id is None), and
    nothing stalls or is retried."""
    factory, client = eas
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=None,
                envelope_from="",
                envelope_to=json.dumps(["bounce-target@remote.example"]),
                mime_blob=b"",  # dkim.sign(b'') -> TypeError, if it were signed
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )

    def must_not_be_asked(mime: bytes) -> bytes:
        raise AssertionError("a relay row must not be signed")

    sent: list[tuple[str, list[str], bytes]] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        sent.append((frm, rcpts, mime))
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender, dkim_signer=must_not_be_asked, max_attempts=5)
    assert await relay.process_once() == 1  # fully sent

    assert sent == [("", ["bounce-target@remote.example"], b"")]
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None
        assert row.state == OutboundState.SENT
        assert row.attempts == 1

    assert _inbox_mimes(factory, "alice@example.com") == []  # no DSN: mailbox_id is None
    assert await relay.process_once() == 0  # the row left the queue -- not retried
    assert len(sent) == 1


def _queue_row(factory: sessionmaker[Session], mailbox_id: int | None, subject: str) -> bytes:
    """Queue one row for carol@remote.example and return its stored bytes. ``mailbox_id`` None is
    a relay row (a bounce passed on for a third party), anything else a user's own message."""
    mime = (
        f"From: Finance <lead@example.com>\r\nTo: carol@remote.example\r\n"
        f"Subject: {subject}\r\nMessage-ID: <{subject}@probe.example>\r\n\r\nbody\r\n"
    ).encode()
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="" if mailbox_id is None else "alice@example.com",
                envelope_to=json.dumps(["carol@remote.example"]),
                mime_blob=mime,
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )
    return mime


def _alice_mailbox_id(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw")
        assert user.mailbox is not None
        return user.mailbox.id


def test_load_due_carries_the_mailbox_id(factory: sessionmaker[Session]) -> None:
    """The relay has to know which rows are a user's own message and which are a
    bounce passed on for a third party (no mailbox)."""
    mailbox_id = _alice_mailbox_id(factory)
    _queue_row(factory, mailbox_id, "mine")
    _queue_row(factory, None, "passed-on")

    async def unused(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        raise AssertionError("must not be called")

    due = OutboundRelay(factory, unused)._load_due()

    assert [m.mailbox_id for m in due] == [mailbox_id, None]


async def test_a_relay_row_goes_out_unsigned_and_a_users_message_is_signed(
    factory: sessionmaker[Session],
) -> None:
    """A message the SRS branch relays for a third party was written by someone
    else, so our DKIM key must not vouch for it (the sender chose its From, which can be our own
    domain). A user's message from the same queue is still signed."""
    mailbox_id = _alice_mailbox_id(factory)
    mine = _queue_row(factory, mailbox_id, "mine")
    passed_on = _queue_row(factory, None, "passed-on")
    signer = make_dkim_signer("example.com", "sel", _rsa_pem())
    sent: dict[str, bytes] = {}

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        sent["mine" if b"Subject: mine" in mime else "passed-on"] = mime
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender, dkim_signer=signer)
    assert await relay.process_once() == 2

    assert sent["passed-on"] == passed_on  # exactly the bytes that were queued
    assert b"DKIM-Signature" not in sent["passed-on"]
    assert sent["mine"].startswith(b"DKIM-Signature:")
    assert sent["mine"].endswith(mine)


async def test_a_rule_redirect_goes_out_unsigned_like_any_third_party_bytes(
    factory: sessionmaker[Session],
) -> None:
    """A redirect carries an outside sender's message byte for byte (its From may
    be of our own domain) under an SRS envelope sender, with the rule owner's mailbox. Our key
    must not vouch for it, as for a relayed bounce; the ARC seal speaks for the hop."""
    mailbox_id = _alice_mailbox_id(factory)
    mime = _queue_row(factory, mailbox_id, "redirected")
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None
        row.envelope_from = "SRS0=abcd=ZZ=remote.example=bob@example.com"
    signer = make_dkim_signer("example.com", "sel", _rsa_pem())
    sent: list[bytes] = []

    async def sender(frm: str, rcpts: list[str], body: bytes) -> dict[str, RecipientOutcome]:
        sent.append(body)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender, dkim_signer=signer)
    assert await relay.process_once() == 1
    assert sent == [mime]


async def test_a_settle_that_fails_after_the_send_is_retried_and_does_not_send_again(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sender had answered when the write failed, and the next pass sent the
    same message again, every pass until the write worked."""
    mailbox_id = _alice_mailbox_id(factory)
    _queue_row(factory, mailbox_id, "once")
    calls: list[list[str]] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        calls.append(rcpts)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender)
    real_settle = relay._settle
    failures = [2]

    def flaky(message_id: int, outcomes: dict[str, RecipientOutcome]) -> Any:
        if failures[0]:
            failures[0] -= 1
            raise OSError("database or disk is full")
        return real_settle(message_id, outcomes)

    monkeypatch.setattr(relay, "_settle", flaky)
    assert await relay.process_once() == 0
    assert await relay.process_once() == 0
    assert await relay.process_once() == 1  # the settle went through at last
    assert await relay.process_once() == 0
    assert len(calls) == 1
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None and row.state == OutboundState.SENT


@pytest.mark.parametrize(
    ("trouble", "behind_it"),
    [
        (OSError("database or disk is full"), []),
        (OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked")), []),
        (ValueError("this row cannot be written"), [CAROL]),
    ],
    ids=["disk full", "locked", "the row's own"],
)
async def test_only_trouble_of_the_database_keeps_the_rows_behind_it_waiting(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch, trouble: Exception, behind_it: list[str]
) -> None:
    """A row that can never be settled held up everybody's mail for good."""
    factory, _http = eas
    _queue_mail_to(factory, NOBODY, CAROL)
    asked: list[str] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        asked.extend(rcpts)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender)
    real_settle = relay._settle
    broken = [True]

    def settle(message_id: int, outcomes: dict[str, RecipientOutcome]) -> Any:
        if NOBODY in outcomes and broken[0]:
            raise trouble
        return real_settle(message_id, outcomes)

    monkeypatch.setattr(relay, "_settle", settle)
    for _ in range(3):
        await relay.process_once()
    assert asked == [NOBODY, *behind_it], "and nobody is sent the same message again"
    broken[0] = False
    await relay.process_once()
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage.state)).all()
    assert rows == [OutboundState.SENT] * 2 and asked == [NOBODY, CAROL]


async def test_a_recipient_spelled_as_u_label_and_a_label_is_sent_once_and_settles(
    factory: sessionmaker[Session],
) -> None:
    """Both spellings of one mailbox collapse for the sender, and the verdict
    maps back to both; it used to raise a KeyError after the send, so the row stayed due."""
    mailbox_id = _alice_mailbox_id(factory)
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(["a@b\u00fccher.example", "a@xn--bcher-kva.example"]),
                mime_blob=b"From: alice@example.com\r\nSubject: x\r\n\r\nbody\r\n",
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )
    calls: list[list[str]] = []

    async def sender(frm: str, rcpts: list[str], mime: bytes) -> dict[str, RecipientOutcome]:
        calls.append(rcpts)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in rcpts}

    relay = OutboundRelay(factory, sender)
    assert await relay.process_once() == 1
    assert len(calls) == 1 and len(calls[0]) == 1
    assert await relay.process_once() == 0


def test_load_due_orders_by_id_regardless_of_insertion_order(tmp_path: Path) -> None:
    """`_load_due` must return a DETERMINISTIC order (ascending id) rather
    than whatever order the backend happens to hand rows back in absent an
    ORDER BY -- SQLite, for a plain table scan, tends to hand back rowid
    order, which is exactly why a poison row parked at the head of the table
    used to be retried first on every tick, forever (see the signing-failure
    tests above). Insert three due rows with explicit, OUT-OF-ORDER primary
    keys and prove _load_due always hands them back id-ascending."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'load_due_order.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    now = datetime.now(UTC)
    with session_scope(factory) as session:
        for row_id, recipient in (
            (30, "c@remote.example"),
            (10, "a@remote.example"),
            (20, "b@remote.example"),
        ):
            session.add(
                OutboundMessage(
                    id=row_id,
                    mailbox_id=None,
                    envelope_from="",
                    envelope_to=json.dumps([recipient]),
                    mime_blob=b"hi",
                    state=OutboundState.QUEUED,
                    next_attempt_at=now,
                )
            )

    async def _unused_sender(
        frm: str, rcpts: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        raise AssertionError("must not be called")

    relay = OutboundRelay(factory, _unused_sender)
    due = relay._load_due()

    assert [m.id for m in due] == [10, 20, 30]
