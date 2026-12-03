"""SMTPUTF8 (RFC 6531) and internationalised headers (RFC 6532), end to end.

The listeners offer the extension and take internationalised addresses; the lookups agree whichever
spelling of a domain is written; a message with raw UTF-8 headers is stored and read; the relay
sends SMTPUTF8 where it is needed and offered, and fails the recipient (with a DSN) where it is not.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from email import message_from_bytes
from email.message import EmailMessage, Message
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.mailaddr import (
    canonical_address,
    domain_a_label,
    domain_u_label,
    fold_address,
    needs_smtputf8,
)
from pyexchangeserver.smtp.inbound import InboundHandler, check_spf
from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, direct_mx_sender
from pyexchangeserver.smtp.outstream import StreamedMessage
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    SpecialFolder,
    User,
    add_alias,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    normalize_alias_address,
    session_scope,
    user_by_address,
)

FIXTURE = Path(__file__).parent.parent / "fixtures" / "eai-utf8-headers.eml"


def _fixture() -> bytes:
    """The message with CRLF line ends, as mail travels (the repository stores text files LF)."""
    return FIXTURE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


# --------------------------------------------------------------------------- #
# The address spelling
# --------------------------------------------------------------------------- #


def test_domains_are_compared_as_a_labels() -> None:
    assert domain_a_label("bücher.example") == "xn--bcher-kva.example"
    assert domain_a_label("BÜCHER.Example.") == "xn--bcher-kva.example"
    assert domain_a_label("xn--bcher-kva.example") == "xn--bcher-kva.example"
    assert domain_a_label("Example.ORG") == "example.org"
    assert domain_u_label("xn--bcher-kva.example") == "bücher.example"
    with pytest.raises(ValueError):
        domain_a_label("a\u202eb.example")


def test_the_local_part_is_kept_and_only_ascii_letters_fold() -> None:
    assert canonical_address(" Jörg@Bücher.example ") == "Jörg@xn--bcher-kva.example"
    assert fold_address("JÖRG@Bücher.example") == "jÖrg@xn--bcher-kva.example"
    assert fold_address("Alice@Example.ORG") == "alice@example.org"
    assert needs_smtputf8("jörg@example.org")
    assert not needs_smtputf8("a@bücher.example", "b@example.org")


def test_alias_validation_takes_eai_and_refuses_junk() -> None:
    assert normalize_alias_address("Jörg@Bücher.example") == "jÖrg@xn--bcher-kva.example".replace(
        "Ö", "ö"
    )
    assert normalize_alias_address("алекс@Пример.test").endswith("@xn--e1afmkfd.test")
    for bad in ("jörg@", "jö rg@example.org", "jörg@exa mple.org", "a@b", "j\u0085@example.org"):
        with pytest.raises(ValueError):
            normalize_alias_address(bad)
    with pytest.raises(ValueError):
        normalize_alias_address("x" * 33 + "ö" * 20 + "@example.org")  # 64 octets, not characters


def test_lookup_agrees_in_both_spellings(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as db:
        user = create_user(db, "alex@example.org", "pw")
        add_alias(db, user, "jörg@bücher.example")
        add_alias(db, user, "plain@example.org")
    with session_scope(factory) as db:
        for spelling in (
            "jörg@bücher.example",
            "jörg@xn--bcher-kva.example",
            "JöRG@BÜCHER.example",
            "jörg@XN--BCHER-KVA.example",
        ):
            found = user_by_address(db, spelling)
            assert found is not None, spelling
            assert found.primary_address == "alex@example.org"
        assert user_by_address(db, "jorg@bücher.example") is None
        assert user_by_address(db, "Plain@Example.ORG") is not None


def test_an_eai_primary_address_is_stored_with_the_a_label(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as db:
        user = create_user(db, "алекс@пример.test", "pw")
        assert user.primary_address == "алекс@xn--e1afmkfd.test"
    with session_scope(factory) as db:
        assert user_by_address(db, "алекс@пример.test") is not None


# --------------------------------------------------------------------------- #
# The listener
# --------------------------------------------------------------------------- #


async def _talk(protocol_factory: Callable[[], SMTP], lines: list[bytes]) -> list[str]:
    """Send each of ``lines`` and collect every reply line (UTF-8). The line after ``DATA`` is the
    message, sent as it is with the closing dot added."""
    loop = asyncio.get_running_loop()
    server = await loop.create_server(protocol_factory, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    out: list[str] = []
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            out.append((await reader.readline()).decode("utf-8"))
            after_data = False
            for line in lines:
                if after_data:
                    writer.write(line + b".\r\n")
                else:
                    writer.write(line + b"\r\n")
                after_data = line == b"DATA"
                await writer.drain()
                while True:
                    reply = (await reader.readline()).decode("utf-8")
                    out.append(reply.rstrip())
                    if reply[3:4] != "-":
                        break
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()
    return out


@pytest.fixture
def handler(factory: sessionmaker[Session]) -> InboundHandler:
    with session_scope(factory) as db:
        user = create_user(db, "alex@example.org", "pw")
        add_alias(db, user, "jörg@bücher.example")
        add_alias(db, user, "алекс@пример.test")
    return InboundHandler(factory, bus=NotificationBus())


async def test_ehlo_offers_smtputf8_and_8bitmime(handler: InboundHandler) -> None:
    out = await _talk(_inbound_smtp_factory(handler, None), [b"EHLO client.example"])
    assert "250-SMTPUTF8" in out
    assert "250-8BITMIME" in out


async def test_non_ascii_addresses_are_accepted_in_either_domain_form(
    handler: InboundHandler,
) -> None:
    out = await _talk(
        _inbound_smtp_factory(handler, None),
        [
            b"EHLO client.example",
            "MAIL FROM:<héloïse@пример.test> SMTPUTF8".encode(),
            "RCPT TO:<jörg@bücher.example>".encode(),
            "RCPT TO:<jörg@xn--bcher-kva.example>".encode(),
            "RCPT TO:<алекс@пример.test>".encode(),
            "RCPT TO:<nobody@bücher.example>".encode(),
        ],
    )
    assert out[-5:-1] == ["250 OK"] * 4
    assert out[-1].startswith("550 5.1.1 <nobody@bücher.example>")


async def test_a_command_with_a_stray_byte_is_refused_not_crashed(handler: InboundHandler) -> None:
    out = await _talk(
        _inbound_smtp_factory(handler, None),
        [b"EHLO client.example", b"MAIL FROM:<a\xff@example.org>", b"MAIL FROM:<a@example.org>"],
    )
    assert out[-2].startswith("501 5.6.7")
    assert out[-1] == "250 OK"


async def test_a_message_with_utf8_headers_is_delivered_and_read(
    handler: InboundHandler, factory: sessionmaker[Session]
) -> None:
    out = await _talk(
        _inbound_smtp_factory(handler, None),
        [
            b"EHLO client.example",
            "MAIL FROM:<jörg@bücher.example> SMTPUTF8 BODY=8BITMIME".encode(),
            "RCPT TO:<алекс@xn--e1afmkfd.test>".encode(),
            b"DATA",
            _fixture(),
        ],
    )
    assert out[-1].startswith("250 "), out
    with session_scope(factory) as db:
        item = db.scalars(select(Item)).one()
        assert item.subject == "Grüße aus Zürich – 你好"
        addresses = {r.email_address for r in db.scalars(select(Recipient))}
        assert {"alex@example.org", "алекс@пример.test"} <= addresses


def test_spf_does_not_crash_on_a_non_ascii_mail_from() -> None:
    seen: dict[str, str] = {}

    def resolver(i: str, s: str, h: str) -> tuple[str, str]:
        seen["s"] = s
        return "pass", ""

    result, domain, text = check_spf(
        "203.0.113.9", "jörg@пример.test", "mx.example", resolver=resolver
    )
    assert result == "pass"
    assert domain == "xn--e1afmkfd.test"
    assert seen["s"] == "jörg@xn--e1afmkfd.test"
    assert text.startswith("spf=pass smtp.mailfrom=")


def _items(factory: sessionmaker[Session]) -> list[Item]:
    with session_scope(factory) as db:
        rows = list(db.scalars(select(Item)))
        db.expunge_all()
        return rows


# --------------------------------------------------------------------------- #
# Outbound: SMTPUTF8 where it is needed and offered, a permanent failure where it is not
# --------------------------------------------------------------------------- #


class _Peer:
    """A loopback MX that records each envelope (sender, recipients, MAIL options, message)."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, list[str], list[str], bool, bytes]] = []

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        assert envelope.original_content is not None
        self.seen.append(
            (
                envelope.mail_from or "",
                list(envelope.rcpt_tos),
                list(envelope.mail_options),
                envelope.smtp_utf8,
                envelope.original_content,
            )
        )
        return "250 Message accepted for delivery"


@asynccontextmanager
async def _peer(*, utf8: bool) -> AsyncIterator[tuple[_Peer, int]]:
    peer = _Peer()
    server = await asyncio.get_running_loop().create_server(
        lambda: SMTP(peer, enable_SMTPUTF8=utf8), host="127.0.0.1", port=0
    )
    try:
        yield peer, server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


def _mx(port: int):  # noqa: ANN202
    return direct_mx_sender(
        helo_name="mail.example.net", port=port, resolve=lambda domain: ["127.0.0.1"]
    )


def _ascii_message() -> bytes:
    msg = EmailMessage()
    msg["From"] = "alex@example.org"
    msg["To"] = "carol@remote.example"
    msg["Subject"] = "Hi"
    msg.set_content("hello")
    return msg.as_bytes()


EAI_MESSAGE = _fixture()


class _MemorySource:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.length = len(data)

    def header_block(self) -> bytes | None:
        return None

    def pieces(self, size: int | None = None) -> Iterator[bytes]:
        step = size or 4096
        for start in range(0, len(self._data), step):
            yield self._data[start : start + step]


@pytest.mark.parametrize("streamed", [False, True])
async def test_an_eai_envelope_is_sent_with_smtputf8_when_offered(streamed: bool) -> None:
    mime = EAI_MESSAGE
    body: bytes | StreamedMessage = StreamedMessage(b"", _MemorySource(mime)) if streamed else mime
    async with _peer(utf8=True) as (peer, port):
        outcomes = await _mx(port)("jörg@bücher.example", ["алекс@пример.test"], body)
    assert outcomes["алекс@пример.test"].disposition is Disposition.ACCEPTED
    sender, rcpts, options, utf8, content = peer.seen[0]
    assert (sender, rcpts) == ("jörg@xn--bcher-kva.example", ["алекс@xn--e1afmkfd.test"])
    assert utf8 is True and "BODY=8BITMIME" in options
    assert content.startswith(b"From: ")
    assert "Grüße".encode() in content  # the UTF-8 headers arrive as they are, no encoded words


@pytest.mark.parametrize("streamed", [False, True])
async def test_utf8_headers_alone_need_smtputf8(streamed: bool) -> None:
    mime = EAI_MESSAGE
    body: bytes | StreamedMessage = StreamedMessage(b"", _MemorySource(mime)) if streamed else mime
    async with _peer(utf8=True) as (peer, port):
        await _mx(port)("alex@example.org", ["carol@remote.example"], body)
    assert peer.seen[0][3] is True


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_hop_without_smtputf8_fails_the_recipients_for_good(streamed: bool) -> None:
    mime = EAI_MESSAGE
    body: bytes | StreamedMessage = StreamedMessage(b"", _MemorySource(mime)) if streamed else mime
    async with _peer(utf8=False) as (peer, port):
        outcomes = await _mx(port)(
            "alex@example.org", ["carol@remote.example", "dave@other.example"], body
        )
    assert peer.seen == []
    assert {o.disposition for o in outcomes.values()} == {Disposition.PERMANENT}
    assert all("5.6.7" in (o.diagnostic or "") for o in outcomes.values())


async def test_a_domain_that_is_only_an_idn_goes_as_its_a_label_without_smtputf8() -> None:
    async with _peer(utf8=False) as (peer, port):
        outcomes = await _mx(port)("alex@example.org", ["carol@bücher.example"], _ascii_message())
    assert outcomes["carol@bücher.example"].disposition is Disposition.ACCEPTED
    assert peer.seen[0][1] == ["carol@xn--bcher-kva.example"]
    assert peer.seen[0][3] is False


async def test_ascii_mail_is_sent_as_before() -> None:
    async with _peer(utf8=True) as (peer, port):
        await _mx(port)("alex@example.org", ["carol@remote.example"], _ascii_message())
    _sender, _rcpts, options, utf8, _content = peer.seen[0]
    assert utf8 is False
    assert [o.split("=")[0] for o in options] == ["SIZE"]


# --------------------------------------------------------------------------- #
# From a client: EAS SendMail to an internationalised address, relayed, and the failure's DSN
# --------------------------------------------------------------------------- #

Fixture_ = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture_]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, "alex@example.org", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _eas_message() -> bytes:
    return (
        "From: Alex Example <alex@example.org>\r\n"
        "To: Алекс Пример <алекс@пример.test>\r\n"
        "Subject: Grüße 你好\r\n"
        "Message-ID: <eai-eas-1@example.org>\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\n"
        "Hällo\r\n"
    ).encode()


async def test_eas_sendmail_to_an_eai_address_reaches_the_relay(eas: Fixture_) -> None:
    factory, client = eas
    await EasClient(client, username="alex@example.org", password="pw").send_mail(
        _eas_message(), client_id="eai1"
    )
    with session_scope(factory) as db:
        row = db.scalars(select(OutboundMessage)).one()
        assert json.loads(row.envelope_to) == ["алекс@xn--e1afmkfd.test"] or json.loads(
            row.envelope_to
        ) == ["алекс@пример.test"]
    async with _peer(utf8=True) as (peer, port):
        relay = OutboundRelay(factory, _mx(port), max_attempts=5)
        await relay.process_once()
    sender, rcpts, _options, utf8, content = peer.seen[0]
    assert utf8 is True
    assert sender == "alex@example.org"
    assert rcpts == ["алекс@xn--e1afmkfd.test"]
    assert "Subject: Grüße 你好".encode() in content
    with session_scope(factory) as db:
        assert db.scalars(select(OutboundMessage)).one().state == OutboundState.SENT


async def test_a_hop_without_smtputf8_bounces_with_a_dsn_that_says_why(eas: Fixture_) -> None:
    factory, client = eas
    await EasClient(client, username="alex@example.org", password="pw").send_mail(
        _eas_message(), client_id="eai2"
    )
    async with _peer(utf8=False) as (peer, port):
        relay = OutboundRelay(factory, _mx(port), max_attempts=5)
        await relay.process_once()
    assert peer.seen == []
    with session_scope(factory) as db:
        assert db.scalars(select(OutboundMessage)).one().state == OutboundState.FAILED
        mailbox = db.scalar(
            select(Mailbox).join(Mailbox.owner).where(User.primary_address == "alex@example.org")
        )
        assert mailbox is not None
        inbox = db.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        (item,) = db.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        dsn: Message = message_from_bytes(item.mime_blob or b"")
    status = next(p for p in dsn.walk() if p.get_content_type() == "message/delivery-status")
    payload = status.get_payload()
    assert isinstance(payload, list)
    per_recipient = [block for block in payload if isinstance(block, Message)][-1]
    assert per_recipient["Action"] == "failed"
    assert per_recipient["Status"] == "5.6.7"
    assert "SMTPUTF8" in per_recipient["Diagnostic-Code"]


# --------------------------------------------------------------------------- #
# DKIM over raw UTF-8 headers (RFC 6532), per-domain keys named by the A-label
# --------------------------------------------------------------------------- #


def _dkim_keys() -> tuple[bytes, bytes]:
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


def test_dkim_signs_and_verifies_a_message_with_utf8_headers() -> None:
    import dkim

    from pyexchangeserver.smtp.outbound import (
        dkim_from_domains,
        make_dkim_signer,
        make_domain_dkim_signer,
    )

    pem, txt = _dkim_keys()
    assert dkim_from_domains(EAI_MESSAGE) == ["xn--bcher-kva.example"]
    signer = make_domain_dkim_signer(
        {"xn--bcher-kva.example": make_dkim_signer("xn--bcher-kva.example", "sel", pem)}
    )
    signed = signer(EAI_MESSAGE)
    assert b"d=xn--bcher-kva.example" in signed.split(b"\r\n\r\n")[0]
    assert dkim.verify(signed, dnsfunc=lambda name, timeout=5: txt)
    # a changed UTF-8 subject breaks it
    tampered = signed.replace("Zürich".encode(), b"Zurich")
    assert not dkim.verify(tampered, dnsfunc=lambda name, timeout=5: txt)


# --------------------------------------------------------------------------- #
# Submission (587 and 465): offered, and a send from and to internationalised addresses
# --------------------------------------------------------------------------- #

from .test_smtp_msa import Msa, _client, _outbound, msa  # noqa: E402, F401


@pytest.mark.parametrize("implicit", [False, True])
async def test_submission_offers_smtputf8_and_takes_an_eai_send(msa: Msa, implicit: bool) -> None:  # noqa: F811
    with session_scope(msa.factory) as db:
        user = db.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert user is not None
        add_alias(db, user, "jörg@bücher.example")
    raw = (
        "From: Jörg <jörg@bücher.example>\r\nTo: Алекс <алекс@пример.test>\r\n"
        "Subject: Grüße\r\nMessage-ID: <eai-msa@example.com>\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\nHi\r\n"
    ).encode()
    async with _client(msa, implicit=implicit) as client:
        await client.ehlo()
        assert client.supports_extension("smtputf8")
        assert client.supports_extension("8bitmime")
        await client.login("alice@example.com", "pw")
        await client.sendmail(
            "jörg@bücher.example", ["алекс@пример.test"], raw, mail_options=["SMTPUTF8"]
        )
    (queued,) = _outbound(msa)
    assert queued.envelope_from == "jörg@bücher.example"
    assert "Subject: Grüße".encode() in queued.mime_blob
